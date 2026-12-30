# _template 模块；六步职责见同目录 README，原位置：设计文档中的能力模板，不注册不运行。
"""实现真实业务前禁止运行模板。"""
from aegis_pa.qa.capabilities.base import ExecutionResult


async def run(params, request) -> ExecutionResult:
    raise NotImplementedError('先实现新能力的执行与失败合同，再登记能力')
