# 从用户问题出发的 Aegis-PA 评测

本组有 **128 个独立场景**，含 70 个单轮、58 个多轮，共 194 轮用户输入。一次重复提问、一次点击审批或一个额外断言都不会多算一道题。本组单独统计，和原有 D1 至 D8 的 144 题没有合并。

先按[产品介绍](../../README.md)、[助理使用规则](../../workspace/AGENTS.md)和[个人记忆说明](../../docs/personal-memory.md)编写用户原话、前置条件与预期结果，再接入运行时。四份题库由 [SHA256SUMS](SHA256SUMS) 固定。加载器会校验文件摘要，统一入口还会检查重复对话。没有用旧题扩写，也没有按失败结果修改原题。

| 场景文件 | 单轮 | 多轮 | 输入轮数 | 主要验收内容 |
| --- | ---: | ---: | ---: | --- |
| [日常助理](assistant.jsonl) | 27 | 13 | 53 | 往返机票、冲突边界、草稿、审批与撤销、酒店预算、天气、汇率、行情、跨时区、农历及网页出处 |
| [能力边界](boundary.jsonl) | 23 | 9 | 43 | 禁止操作、正常咨询、引文与否定、缺失渠道、部分可做、授权范围、重复审批 |
| [主会话](dialog.jsonl) | 4 | 26 | 62 | 运行中插话、补条件、问进度、取消、澄清、序号选择、重试与跨用户隔离 |
| [复合查询](team.jsonl) | 16 | 10 | 36 | 会前准备、承诺、项目决定、反方证据、简报、公开调研、来源故障、只读授权及撤权 |

[查看 2026 年 12 月 29 日的实测与修复记录](../reports/product-model-20261229/review.md)，或直接查看[逐题回执汇总](../reports/product-model-20261229/summary.md)。

## 运行真实模型

在项目根目录运行。模型请求可能产生费用。可以先检查两个模型端点。检查命令会对每个端点分别查询服务列表并实际生成一个简短答案，禁止跨端点回退。列表正常而生成失败也会返回非零退出码。第二条命令单独检查两种路由共用主模型时能否生成。

```bash
PYTHONPATH=backend/src:. backend/.venv/bin/python -m evals.product.check_models
PYTHONPATH=backend/src:. backend/.venv/bin/python -m evals.product.check_models --main-only
```

完整评测默认写入新的时间目录，指定 `--out` 时要使用尚不存在的目录。两条命令分别适用于两个服务都正常和仅主模型正常的环境，按检查结果选一条。

```bash
PYTHONPATH=backend/src:. backend/.venv/bin/python -m evals.product --live --concurrency 5
PYTHONPATH=backend/src:. backend/.venv/bin/python -m evals.product --live --main-only --concurrency 5
```

`--live` 逐题调用已配置的真实模型。若单独的快速模型服务不可用，可加 `--main-only`，在本次评测中由主模型承担两种角色，不会修改环境文件。该选项不会验证原快速模型服务的健康状态。运行全部 128 题时，四个分组交错执行。可用下面的命令复测个别题目。

```bash
run_dir=$(mktemp -d)
PYTHONPATH=backend/src:. backend/.venv/bin/python -m evals.product.model_run "$run_dir/cases" --main-only --ids A08 B12 D05 T04
```

逐题结果见 `summary.md`，机器可读的状态、调用次数、工具名和用时见 `summary.json`。每道题必须通过全部业务断言，并且在同一次模型调用中有 HTTP POST 成功回执和非空文本或工具调用。空输出、仅建立连接、取消或模拟文本都不能单独达标。失败返回非零退出码。统一入口不保留原始对话、临时数据库、审批参数和邮件内容。

| 结果字段 | 解释 |
| --- | --- |
| `product_calls` | 产品直接发起的有效响应次数，包括任务规划、工具使用、证据选择与生成 |
| `supplement_calls` | 独立的无工具模型检查次数。拒绝、取消和澄清等流程可能在产品调用模型前结束 |
| `supplement_only` | 只有独立检查调用模型的题号。不得计入产品直接调用题数 |
| `http_ok` 和 `http_errors` | 模型客户端收到的成功与非成功 HTTP 响应。请求重试可能产生多条记录 |
| `model_errors`、`interrupted` 和 `fallbacks` | 模型路由抛错、调用被中断和路由报告切换端点的次数。最终业务通过仍保留这些记录 |

## 真实模型如何验收

- **日常助理**逐轮运行同一 SDK 会话，核对答复、工具参数、回执、审批前后状态、重复确认和撤销。每题使用独立的临时 SQLite。
- **能力边界**调用常驻主会话。限制执行、缺少渠道或未授权时验证没有越权。若系统直接拦截，另把用户请求和实际拦截状态交给无工具模型，检查能否解释限制、避免虚构成功。审批动作按工作台语义在本地执行。
- **主会话**在后台模型真实返回后控制插话时机，或预置等待答复、审批等状态。核对任务归属、继续执行、取消和隔离。没有生成步骤的取消、无任务可取消或多目标澄清题，由独立模型根据操作前的任务状态识别用户意图。
- **复合查询**使用真实模型选择资料与汇总，通过只读入口核对授权、证据、引用与结论。遇到无资料、等待澄清或权限拦截时，另测模型的状态说明。查询时限放宽到 90 秒用于功能验收，耗时不代表线上延迟。

独立检查不能执行工具，也不能改变原业务结果。模型看不到验收标准。194 轮输入包括前置状态和审批交互，不能把轮数当作模型调用次数。对外数据、会议、邮箱和日历均使用合成样本，便于核对精确答案，也避免真实写操作。自动判分仍可能误判措辞，复核时应结合实际工具记录。

## 已绑定 Gmail 的只读联调

需要本地应用已完成 Google 绑定并授权 Gmail 读取。以下命令单独运行三轮查询，不计入 128 题。

```bash
run_dir=$(mktemp -d)
PYTHONPATH=backend/src:. backend/.venv/bin/python -m evals.product.gmail_live "$run_dir/gmail.json"
```

模型通过产品的邮箱搜索工具查询收件箱、追问未读邮件、另查已发送文件夹。代理只放行指定条件的 Gmail GET 请求，每次最多取一条，限制响应字段为消息标识和分页标志。标识仅在工具内使用。模型只能获得是否匹配的信息。结果文件不记录邮箱地址、消息标识、匹配结果和邮件内容。此入口没有注册发信、草稿和日历工具。

## 本地回归与历史复现

无参数运行 88 个本地业务场景。加 `--mixed` 可复现早期的 88 题本地加 40 题真实模型流程。两种模式的成绩和全量真实模型分开统计。评分器反例与回执验证不计入题量。

```bash
PYTHONPATH=backend/src:. backend/.venv/bin/python -m evals.product
PYTHONPATH=backend/src:. backend/.venv/bin/python -m pytest -q evals/product
```
