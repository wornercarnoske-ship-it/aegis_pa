# ②知识库参数结构先由模型校验，业务错误保留原固定出口。

# basic 的非法 topic 由执行层返回原 basic_invalid_args，不能改成 HTTP 502，所以这里不报错。
def check(params, request):
    return []
