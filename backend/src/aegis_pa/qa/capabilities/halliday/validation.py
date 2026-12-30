# ②只检查入口，此时还没有选择类别。原位置：service/router.py；保留原分支和失败行为。

# 拒绝空白的产品问题，避免浪费一次模型回答。
def check(params, request):
    return [] if params.question.strip() else ['question_empty']
