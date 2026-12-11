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
from aegis_pa.runtime.tools import ToolRegistry
from aegis_pa.security.google_oauth import GoogleOAuthManager


def register_all_connectors(
    registry: ToolRegistry,
    *,
    settings: Settings,
    db: DatabaseManager,
    redis_cp: RedisControlPlane,
    google_oauth: GoogleOAuthManager,
    q_llm: QuarantineExtractor,
) -> None:
    register_weather_time_tools(registry, redis_cp)
    register_finance_tools(registry, settings, redis_cp)
    register_web_research_tools(registry, settings, redis_cp)
    register_email_tools(registry, settings=settings, db=db, google_oauth=google_oauth, q_llm=q_llm)
    register_calendar_tools(registry, settings=settings, db=db, google_oauth=google_oauth)
    register_travel_hotel_tools(registry, settings=settings, redis_cp=redis_cp, q_llm=q_llm)


# Backwards-compatible alias for M1 callers
def register_m1_connectors(
    registry: ToolRegistry,
    settings: Settings,
    redis_cp: RedisControlPlane,
) -> None:
    register_weather_time_tools(registry, redis_cp)
    register_finance_tools(registry, settings, redis_cp)
    register_web_research_tools(registry, settings, redis_cp)
