"""Aegis-PA: Production Agent Harness SDK & Personal Agent runtime."""

from __future__ import annotations

from typing import Any

__version__ = "0.2.0"

__all__ = [
    "__version__",
    "AegisHarness",
    "AgentPlugin",
    "PluginContext",
    "PluginRegistry",
    "HarnessHook",
    "HookRegistry",
    "ToolSpec",
    "ToolOutcome",
    "BaseLLMProvider",
    "ProviderRegistry",
    "TenantContext",
    "tenant_scope",
    "UpstreamEndpoint",
    "EndpointPool",
    "DistributedTaskBroker",
    "HarnessWorker",
]

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AegisHarness": ("aegis_pa.sdk", "AegisHarness"),
    "AgentPlugin": ("aegis_pa.plugins", "AgentPlugin"),
    "PluginContext": ("aegis_pa.plugins", "PluginContext"),
    "PluginRegistry": ("aegis_pa.plugins", "PluginRegistry"),
    "HarnessHook": ("aegis_pa.runtime.hooks", "HarnessHook"),
    "HookRegistry": ("aegis_pa.runtime.hooks", "HookRegistry"),
    "ToolSpec": ("aegis_pa.runtime.tools", "ToolSpec"),
    "ToolOutcome": ("aegis_pa.runtime.tools", "ToolOutcome"),
    "BaseLLMProvider": ("aegis_pa.llm.providers", "BaseLLMProvider"),
    "ProviderRegistry": ("aegis_pa.llm.providers", "ProviderRegistry"),
    "TenantContext": ("aegis_pa.tenancy", "TenantContext"),
    "tenant_scope": ("aegis_pa.tenancy", "tenant_scope"),
    "UpstreamEndpoint": ("aegis_pa.llm.gateway", "UpstreamEndpoint"),
    "EndpointPool": ("aegis_pa.llm.gateway", "EndpointPool"),
    "DistributedTaskBroker": ("aegis_pa.infra.worker_pool", "DistributedTaskBroker"),
    "HarnessWorker": ("aegis_pa.infra.worker_pool", "HarnessWorker"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module 'aegis_pa' has no attribute {name!r}")
    mod_name, attr_name = target
    import importlib

    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val
