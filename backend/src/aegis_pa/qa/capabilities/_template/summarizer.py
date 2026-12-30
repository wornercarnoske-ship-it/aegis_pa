# _template 模块；六步职责见同目录 README，原位置：设计文档中的能力模板，不注册不运行。
"""实现本能力正文与公共收尾约束，不在此重新判断能力归属。"""
from aegis_pa.qa.capabilities.base import SummaryResult


async def summarize(result, request) -> SummaryResult:
    raise NotImplementedError('先声明正文、语种、固定答案与保护规则，再登记能力')
