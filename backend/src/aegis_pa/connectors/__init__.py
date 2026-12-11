from __future__ import annotations

from aegis_pa.config import Settings
from aegis_pa.connectors.calendar_client import register_calendar_tools
from aegis_pa.connectors.email_client import register_email_tools
from aegis_pa.connectors.finance import register_finance_tools
from aegis_pa.connectors.travel_hotel import register_travel_hotel_tools
from aegis_pa.connectors.weather_time import register_weather_time_tools
from aegis_pa.connectors.web_research import register_web_research_tools
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.plugins import AgentPlugin, PluginContext, PluginRegistry
from aegis_pa.runtime.hooks import create_default_hook_registry
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.security.google_oauth import GoogleOAuthManager


class WeatherTimePlugin(AgentPlugin):
    name = "weather_time"
    description = "Deterministic datetime/lunar/timezone + Open-Meteo weather forecasts"

    def register(self, ctx: PluginContext) -> None:
        register_weather_time_tools(ctx.tool_registry, ctx.redis_cp)


class FinancePlugin(AgentPlugin):
    name = "finance"
    description = "Read-only CN/US/HK stock quotes and real-time FX conversion"

    def register(self, ctx: PluginContext) -> None:
        register_finance_tools(ctx.tool_registry, ctx.settings, ctx.redis_cp)


class WebResearchPlugin(AgentPlugin):
    name = "web_research"
    description = "Multi-provider web search, news, Perplexity research, and SSRF-safe page fetcher"

    def register(self, ctx: PluginContext) -> None:
        register_web_research_tools(ctx.tool_registry, ctx.settings, ctx.redis_cp)


class EmailPlugin(AgentPlugin):
    name = "email"
    description = "Gmail OAuth / local sandbox mailbox with Q-LLM quarantine, HITL send, and crash reconciler"

    def register(self, ctx: PluginContext) -> None:
        register_email_tools(
            ctx.tool_registry,
            settings=ctx.settings,
            db=ctx.db,
            google_oauth=ctx.extras["google_oauth"],
            q_llm=ctx.extras["q_llm"],
        )


class CalendarPlugin(AgentPlugin):
    name = "calendar"
    description = "Google Calendar / local sandbox events with conflict detection, idempotent write, undo, and crash reconciler"

    def register(self, ctx: PluginContext) -> None:
        register_calendar_tools(
            ctx.tool_registry,
            settings=ctx.settings,
            db=ctx.db,
            google_oauth=ctx.extras["google_oauth"],
        )


class TravelHotelPlugin(AgentPlugin):
    name = "travel_hotel"
    description = "Read-only hotel comparison via Amap POI / web search + Q-LLM quarantine"

    def register(self, ctx: PluginContext) -> None:
        register_travel_hotel_tools(
            ctx.tool_registry,
            settings=ctx.settings,
            redis_cp=ctx.redis_cp,
            q_llm=ctx.extras["q_llm"],
        )


def build_personal_agent_plugins() -> list[AgentPlugin]:
    """Return the default Personal Agent connector plugins."""
    return [
        WeatherTimePlugin(),
        FinancePlugin(),
        WebResearchPlugin(),
        EmailPlugin(),
        CalendarPlugin(),
        TravelHotelPlugin(),
    ]


def register_all_connectors(
    registry: ToolRegistry,
    *,
    settings: Settings,
    db: DatabaseManager,
    redis_cp: RedisControlPlane,
    google_oauth: GoogleOAuthManager,
    q_llm: QuarantineExtractor,
) -> PluginRegistry:
    """Register all built-in Personal Agent connector plugins through PluginRegistry."""
    preg = PluginRegistry()
    for p in build_personal_agent_plugins():
        preg.register(p)
    ctx = PluginContext(
        settings=settings,
        db=db,
        redis_cp=redis_cp,
        tool_registry=registry,
        hook_registry=create_default_hook_registry(),
        extras={"google_oauth": google_oauth, "q_llm": q_llm},
    )
    preg.apply_all(ctx)
    return preg


# Backwards-compatible alias for M1 callers
def register_m1_connectors(
    registry: ToolRegistry,
    settings: Settings,
    redis_cp: RedisControlPlane,
) -> None:
    register_weather_time_tools(registry, redis_cp)
    register_finance_tools(registry, settings, redis_cp)
    register_web_research_tools(registry, settings, redis_cp)
