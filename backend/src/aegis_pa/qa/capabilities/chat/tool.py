# 工具定义只描述能力，不注册新对外入口；调用前必须由总调度完成安全判断。
def tool_spec(capability):
    return {
        'name': capability.name,
        'description': capability.description,
        'inputSchema': capability.params_schema.model_json_schema(),
    }
