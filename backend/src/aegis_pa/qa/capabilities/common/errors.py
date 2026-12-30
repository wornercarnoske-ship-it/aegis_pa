# common 模块；六步职责见同目录 README，原位置：service/router.py 的公共收尾、文本和语种工具。
"""把模型服务失败映射为现有质量信号。"""

from aegis_pa.qa.service.model_gateway import ModelServiceError, ModelContentError

def _model_degraded_reason(exc: ModelServiceError | ModelContentError) -> str:
    """保留内容错误、服务不可用和传输超时的既有区分。"""
    if isinstance(exc, ModelContentError):
        return "model_content_invalid"
    if exc.code == "MODEL_GATEWAY_TRANSPORT_TIMEOUT":
        return exc.code
    if exc.status_code == 503 and exc.error_type == "model_service_error":
        return "model_service_unavailable"
    return exc.error_type


model_degraded_reason = _model_degraded_reason
