"""Application-wide defaults and per-turn access to Aegis connector credentials."""

from contextlib import contextmanager
from contextvars import ContextVar

from .settings import Settings, settings as defaults

_current = ContextVar("assistant_qa_settings", default=defaults)


class SettingsView:
    provider_order = Settings.provider_order
    answerer_order = Settings.answerer_order

    def __getattr__(self, name):
        return getattr(_current.get(), name)

settings = SettingsView()


@contextmanager
def connector_settings(app):
    overrides = {}
    for name in ("TAVILY_API_KEY", "BRAVE_API_KEY", "GOOGLE_API_KEY", "GOOGLE_CX", "PERPLEXITY_API_KEY"):
        if not getattr(defaults, name) and (value := getattr(app, name.lower(), None)):
            overrides[name] = value
    if ("WEBSEARCH_ANSWERERS" not in defaults.model_fields_set
            and (defaults.PERPLEXITY_API_KEY or overrides.get("PERPLEXITY_API_KEY"))):
        overrides["WEBSEARCH_ANSWERERS"] = "perplexity,native"
    token = _current.set(defaults.model_copy(update=overrides))
    try:
        yield
    finally:
        _current.reset(token)
