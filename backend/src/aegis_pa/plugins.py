from __future__ import annotations

import importlib
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.runtime.hooks import HookRegistry
from aegis_pa.runtime.tools import ToolRegistry

logger = logging.getLogger(__name__)


@dataclass
class PluginContext:
    """Dependency container passed into AgentPlugin.register() for clean decoupled extension."""

    settings: Settings
    db: DatabaseManager
    redis_cp: RedisControlPlane
    tool_registry: ToolRegistry
    hook_registry: HookRegistry
    extras: dict[str, Any] = field(default_factory=dict)


class AgentPlugin(ABC):
    """Composable plugin interface allowing Aegis Harness to power any domain Agent (PA, Coding, DevOps, Data)."""

    name: str = "unnamed_plugin"
    version: str = "1.0.0"
    description: str = ""

    @abstractmethod
    def register(self, ctx: PluginContext) -> None:
        """Register domain tools, lifecycle hooks, or services onto the harness."""
        raise NotImplementedError


class PluginRegistry:
    """Declarative & dynamic plugin loader replacing hardcoded monolithic connector wiring."""

    def __init__(self) -> None:
        self._plugins: dict[str, AgentPlugin] = {}
        self._applied: set[str] = set()

    def register(self, plugin: AgentPlugin) -> None:
        if plugin.name in self._plugins:
            raise ValueError(f"Duplicate plugin name: {plugin.name}")
        self._plugins[plugin.name] = plugin

    def load_module_plugin(self, dotted_path: str) -> AgentPlugin:
        """Dynamically import a plugin class or factory via 'pkg.module:ClassName'."""
        mod_path, _, attr = dotted_path.partition(":")
        if not mod_path or not attr:
            raise ValueError(f"Plugin path must be 'module.path:ClassName', got '{dotted_path}'")
        mod = importlib.import_module(mod_path)
        obj = getattr(mod, attr)
        inst = obj() if isinstance(obj, type) else obj
        if not isinstance(inst, AgentPlugin):
            raise TypeError(f"Loaded object '{dotted_path}' is not an AgentPlugin")
        self.register(inst)
        return inst

    def apply_all(self, ctx: PluginContext) -> list[str]:
        loaded: list[str] = []
        for name, plugin in self._plugins.items():
            if name in self._applied:
                continue
            plugin.register(ctx)
            self._applied.add(name)
            loaded.append(name)
            logger.debug("Registered AgentPlugin '%s' v%s", plugin.name, plugin.version)
        return loaded

    def list_plugins(self) -> list[dict[str, str]]:
        return [
            {
                "name": p.name,
                "version": p.version,
                "description": p.description,
                "applied": str(p.name in self._applied),
            }
            for p in self._plugins.values()
        ]
