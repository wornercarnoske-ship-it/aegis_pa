# _template 模块；六步职责见同目录 README，原位置：设计文档中的能力模板，不注册不运行。
"""只核对参数关系和原文证据；示例字段复制后替换。"""


def check(params, request) -> list[str]:
    return [] if params.subject.strip() else ['subject_empty']
