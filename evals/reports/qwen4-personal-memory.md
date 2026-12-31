# PA 个人记忆与意图识别评测

本地隔离工作台使用真实的 `qwen4-35b-a3b`。评测逐次核对模型名，每题必须收到模型响应。意图题直接走语义路由，关闭本地快捷回答。记忆场景通过工作台、统一问答和流式接口或后台整理流程执行，并检查实际文档、候选状态和业务结果。

| 题集 | 独立样本 | 已完成轮次 | 通过次数 |
| --- | ---: | ---: | ---: |
| [意图识别](../intent_memory.jsonl) | 36 | 3 | 108/108 |
| [个人记忆](../personal_memory_live.jsonl) 首批 | 13 | 3 | 39/39 |
| 同一会话更正居住城市，编号 `correction` | 1 | 2 | 2/2 |

[首批三轮明细](qwen4-personal-memory.json)包含 333 次模型响应。[新增场景两轮明细](qwen4-memory-correction.json)包含 8 次模型响应。重复运行检查稳定性，不能当作新增独立样本。此前调试时有两次付款请求进入通用拒绝，均未执行，细化路由提示后首批三轮通过。

题目使用合成数据。每轮隔离用户，使用临时 SQLite 文档库和内存缓存。酒店报价及会议材料为预置样例，未测真实 MF 服务、酒店供应商或眼镜设备。提示词根据这批样本迭代过，结果只表示在这些题上的回归表现。

## 复跑

在 PA 仓库中使用已配置的 Qwen4 端点执行以下命令。当前完整题集包含新增场景，每轮共 50 题。

```sh
backend/.venv/bin/python evals/qwen_memory.py --suite all --rounds 3 --concurrency 1 --out /tmp/pa-qwen4.json
```

离线回归使用预设模型响应验证权限、冲突、来源校验、存储和重试行为，单独运行 `backend/.venv/bin/python evals/run_personal_memory.py --rounds 3`。
