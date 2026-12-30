# 六步能力测试使用固定请求时刻，不查询外部服务。
from datetime import datetime, timezone
import pytest
from aegis_pa.qa.capabilities.base import CapabilityRequest
from aegis_pa.qa.service.model_gateway import ModelCallContext


@pytest.fixture
def capability_request():
    return CapabilityRequest('测试问题', [], 'zh-CN', 'summary', None, False,
        datetime(2026, 10, 21, 12, tzinfo=timezone.utc), 'test-user', None, None, None,
        ModelCallContext(), 'unit-test')
