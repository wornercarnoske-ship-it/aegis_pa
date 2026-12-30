"""网页搜索能力；配置加载时不提前初始化供应商。"""

__all__ = ["PROVIDERS", "web_search"]


def __getattr__(name):
    if name in __all__:
        from .native import service
        return getattr(service, name)
    raise AttributeError(name)
