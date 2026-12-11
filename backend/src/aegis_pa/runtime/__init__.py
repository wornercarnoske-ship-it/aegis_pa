from __future__ import annotations

from typing import Any

__all__ = [
    "AgentRuntime",
    "ContextProjector",
    "ProjectionStats",
    "SessionTreeStore",
    "ToolRegistry",
    "ToolSpec",
    "ToolOutcome",
    "FinalizedToolResult",
]

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AgentRuntime": ("aegis_pa.runtime.loop", "AgentRuntime"),
    "ContextProjector": ("aegis_pa.runtime.context_projector", "ContextProjector"),
    "ProjectionStats": ("aegis_pa.runtime.context_projector", "ProjectionStats"),
    "SessionTreeStore": ("aegis_pa.runtime.session_tree", "SessionTreeStore"),
    "ToolRegistry": ("aegis_pa.runtime.tools", "ToolRegistry"),
    "ToolSpec": ("aegis_pa.runtime.tools", "ToolSpec"),
    "ToolOutcome": ("aegis_pa.runtime.tools", "ToolOutcome"),
    "FinalizedToolResult": ("aegis_pa.runtime.tools", "FinalizedToolResult"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module 'aegis_pa.runtime' has no attribute {name!r}")
    mod_name, attr_name = target
    import importlib

    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val
