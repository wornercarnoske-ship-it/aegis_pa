# orchestrator 文件查询

本目录负责决定问题交给谁处理，并安排校验、复核和能力调用。查天气、搜索网页、读取产品资料等实际工作在 [capabilities](../capabilities/README.md)。

| 本文术语 | 含义 |
| --- | --- |
| Router / 选路模型 | 判断本轮问题应该直接回答、查询资料、翻译还是反问用户的模型调用。 |
| 能力 | 执行某类任务的模块，例如天气时间、网页搜索、产品知识、翻译。 |
| 选路结果 | Router 返回的 JSON，记录任务类型、路线及该场景需要的字段。 |
| 重判 / 复核 | 重判是要求 Router 重新选路；复核是单独检查“历史是否已经足够，是否还需要反问”。 |

## 按文件查职责

点击“职责详情”查看每个文件的输入、具体处理、输出、调用关系和示例；文件名链接打开源码。

| 文件 | 中文职责 | 详细说明 |
| --- | --- | --- |
| [pipeline.py](pipeline.py) | 安排整次问答的执行顺序，决定下一步调用谁。 | [职责详情](#pipelinepy) |
| [router.py](router.py) | 准备选路模型的输入，调用模型并取回原始结果。 | [职责详情](#routerpy) |
| [decision.py](decision.py) | 定义选路结果的数据结构和字段类型。 | [职责详情](#decisionpy) |
| [router_validation.py](router_validation.py) | 检查本次选路结果是否符合字段约定。 | [职责详情](#router_validationpy) |
| [to_params.py](to_params.py) | 把通过校验的选路结果整理成能力参数。 | [职责详情](#to_paramspy) |
| [history.py](history.py) | 提供历史使用规则和带轮次号的历史。 | [职责详情](#historypy) |
| [clarification_review.py](clarification_review.py) | 检查模型准备提出的反问是否真的必要。 | [职责详情](#clarification_reviewpy) |
| [ownership.py](ownership.py) | 纠正明确的 Halliday 产品问题归属错误。 | [职责详情](#ownershippy) |
| [safety.py](safety.py) | 定义安全出口的优先级和交接参数。 | [职责详情](#safetypy) |
| [trace.py](trace.py) | 生成调度日志及路由、重判的文字摘要。 | [职责详情](#tracepy) |
| [\_\_init\_\_.py](__init__.py) | 标识 Python 包，当前没有业务代码。 | [职责详情](#package-init) |

### pipeline.py

| 项目 | 说明 |
| --- | --- |
| 接收什么 | 本轮问题、最近问答历史、输出语种、用户标识、位置相关参数，以及本次模型调用的上下文。 |
| 具体处理 | 1. 准备本次请求的时间、日志标识和统一请求对象。<br>2. 调用 Router，检查结果；字段不合格时带错误原因要求纠正一次。<br>3. 处理安全保持、历史反问复核和产品归属纠偏。<br>4. 根据任务类型找到能力，选择让能力自行填参，或直接交入已有参数。<br>5. 能力说“不归我管”时最多重选一次；能力要求转交时，接续调用目标能力。 |
| 产出什么 | 能力处理后的响应字典，包括路线、来源、答案、数据等；无法继续处理的异常向 HTTP 层传播。 |
| 谁调用 / 调用谁 | [HTTP 接口](../api/routes.py)调用 `run()`；本文件调用选路、校验、复核、守卫及[能力登记表](../capabilities/registry.py)中的能力。 |
| 主要函数 | `run()`：整次问答入口。<br>`_select()`：取得一个可执行的选路结果。<br>`_review_params_clarification()`：处理天气、时间、搜索填参时提出的反问。 |
| 例子 | “杭州明天天气怎么样”先经选路确定为天气任务，再调用天气能力；天气能力返回结果后，由这里交回 HTTP 接口。 |
| 职责边界 | 管执行顺序和分支衔接；天气 API 怎么请求、网页怎么检索、答案怎么总结，分别在对应能力中实现。 |

### router.py

| 项目 | 说明 |
| --- | --- |
| 接收什么 | 原始问题、处理语种、最近五轮历史、请求时间；需要重判时还接收上次输出和校验错误。 |
| 具体处理 | 1. 加载[选路提示词](prompts/router.md)，注入日期和语种；提示词不随知识库开关变化。<br>2. 将问题、历史及历史使用规则组织成模型输入。<br>3. 重判时补入缺失字段、多余字段等反馈。<br>4. 通过 Model 网关请求模型，取回其回答文本。 |
| 产出什么 | 模型原始输出字符串，预期内容是一份选路 JSON；尚未在这里解析或确认可执行。 |
| 谁调用 / 调用谁 | `pipeline._select()` 调用 `_pick_route()`；本文件调用 [Model 网关](../service/model_gateway.py)。 |
| 主要函数 | `_system_prompt()`：准备系统规则。<br>`_routing_input()`：准备本轮问题、历史和纠正说明。<br>`_pick_route()`：执行选路模型调用。另有共享的失败提示文案 `_ROUTER_FAILURE_ANSWERS`。 |
| 例子 | 首次模型给出的路线字段冲突时，第二次输入会带上原问题、上次结果和错误说明，让模型重新选择。 |
| 职责边界 | 负责“怎样问选路模型”；是否重判由 `pipeline.py` 决定，结果是否合格由 `router_validation.py` 检查。直答、翻译等场景的答案也可能在这次模型调用中生成。 |

### decision.py

| 项目 | 说明 |
| --- | --- |
| 接收什么 | 定义供校验器使用的 `RouterDecision` 类型；校验器把解析后的 JSON 字段交给这个类型检查。 |
| 具体处理 | 规定字段类型及允许值：`intent` 是任务类型，`route` 是路线分类，`freshness` 是信息时效要求，`data_dependency` 是数据依赖；按场景还可有答案、目标语种、检索词、历史依赖等字段。类型严格，不接收未定义的字段。 |
| 产出什么 | 校验器成功创建的 `RouterDecision` 对象，其他代码可用 `decision.intent` 等属性读取结果。 |
| 谁调用 / 调用谁 | `router_validation.py` 调用 `RouterDecision.model_validate()` 创建对象；`pipeline.py`、`to_params.py`、`history.py` 等读取其字段。 |
| 主要对象 | `RouterDecision`：选路结果的数据类型。这里的“模型”是 Python 数据模型，不是一次 AI 模型调用。 |
| 例子 | 天气结果的公共字段可表示为 `intent=weather`、`route=weather`、`freshness=current`、`data_dependency=public`；地点“杭州”和时段“明天”留给天气能力填写。 |
| 职责边界 | 定义“有哪些字段、是什么类型”；本次任务究竟允许同时出现哪些字段、字段组合是否合理，由 `router_validation.py` 进一步检查。 |

### router_validation.py

| 项目 | 说明 |
| --- | --- |
| 接收什么 | Router 原始输出字符串、输出语种、知识库是否启用、历史轮数等检查条件。 |
| 具体处理 | 1. 确认输出能解析为单个 JSON 对象。<br>2. 检查当前任务缺哪些字段、多了哪些字段，以及字段类型和允许值。<br>3. 检查任务、路线、时效、知识范围、答案形式等是否互相匹配。<br>4. 按限定规则规范语种、忽略无用字段或补充历史依赖标记，并记录修正；有历史时纠正第一步字段，不为它重判：`history_answerable=true` 只配 `direct_answer` 或 `translation`，配其他意图时改成 false；`history_facts`、`history_conclusion` 及直接回答带的 `answer`、`answer_language` 已移到 chat 作答一步，Router 带上时丢掉；漏写或非布尔值按 false 处理。<br>5. 从明确的安全字段中提取需要保持的安全标记。 |
| 产出什么 | `ValidationResult`：包含解析结果 `decision`、错误列表 `errors`、安全标记 `protection`、字段差异和修正记录。有错误时，即使保留了 `decision`，也不能把它直接当成可执行结果。 |
| 谁调用 / 调用谁 | `pipeline._select()` 每次拿到 Router 输出后调用；本文件使用 `decision.py` 中的数据类型完成字段检查。 |
| 主要入口 | `validate_router_decision()`：统一检查入口。`SCENE_FIELDS`：各任务允许的字段集合。`ValidationResult`：检查结果。 |
| 例子 | `intent=weather` 却配上 `route=model`，会产生 `intent_route_conflict`，供总控带着原因要求 Router 重判。 |
| 职责边界 | 只检查字段约定，不读取用户问题和历史正文，也不能判断“模型是否理解对了问题”。不调用 AI，不自行重试；重判由 `pipeline.py` 安排。 |

### to_params.py

| 项目 | 说明 |
| --- | --- |
| 接收什么 | 已通过校验的 `RouterDecision` 和当前处理语种。 |
| 具体处理 | 产品问题整理出是否为身份问题；基础知识整理出主题和语种；直答、反问整理出答案形式，翻译只给目标语种。天气、时间、网页搜索只交任务名和空参数，留给能力自行填参。 |
| 产出什么 | 一个二元组：执行分支名称、参数字典。`pipeline.py` 使用其中的参数，并按实际任务类型选择能力；产品问题原话和翻译目标语种还会由总控补入。 |
| 谁调用 / 调用谁 | `pipeline._select()` 调用 `_decision_to_pick()`；本文件只读取选路结果并构造参数。 |
| 主要函数 | `_decision_to_pick()`：把选路结果转换成内部交接格式。 |
| 例子 | 网页搜索得到 `("websearch", {})`，天气得到 `("weather", {})`。 |
| 职责边界 | 是已有字段的转换，不负责向模型提取新参数，也不执行搜索或天气请求。 |

### history.py

| 项目 | 说明 |
| --- | --- |
| 接收什么 | `_HISTORY_NOTE` 是一段固定规则文字；`numbered_history()` 接收最近五轮历史。 |
| 具体处理 | 有历史时 Router 在同一次调用里分两步：第一步写 `history_answerable`（历史能否直接回答），能答就选 `direct_answer`（翻译续接用 `translation`），正文由 chat 作答一步写：先写 `history_facts`（从全部历史摘出的相关事实）和 `history_conclusion`（对照事实的推算或比较结论，状态以最新轮次为准），再写与结论一致的答案；不能答进第二步正常选路由，相关历史照常用来补全和作答，无关历史不用（如“那北京呢”补成北京天气）。`numbered_history()` 给每轮历史编轮次号 `turn`。规则告诉 Router：历史已有答案时复用，能据历史计算或改写时直接处理；要求最新信息，或换对象、地点、时间且历史无法推导答案时重新查询；沿用翻译语种，理解用户纠正和追问。函数则检查本轮是否为 `follow_up`，决定是否保留原话。 |
| 产出什么 | 供模型阅读的历史说明；以及需要核对的原始问题字符串，独立问题时返回 `None`。 |
| 谁调用 / 调用谁 | `router._routing_input()` 将规则和历史加入模型输入；产品追问的补全由产品能力的选类步骤完成（2026-10-22 起 Router 不再写 `resolved_question`）。 |
| 主要内容 | `_HISTORY_NOTE`：历史使用规则。`numbered_history()`：给每轮历史编轮次号 `turn`。 |
| 例子 | 历史在聊 Halliday G2，本轮问“那充到80%要多久”：规则要求 Router 补全产品对象，同时保留这句原话给产品回答核对，防止补全偏题。 |
| 职责边界 | 这里主要是给模型看的规则，不是在本地自动补全问题的算法。历史由调用方传入；本文件不取回、不保存历史，也不访问 Redis。 |

### clarification_review.py

| 项目 | 说明 |
| --- | --- |
| 接收什么 | 本轮问题、最近五轮历史、回复语种和模型调用上下文。由总控在“模型想反问且有历史”时调用。 |
| 具体处理 | 使用[反问复核提示词](prompts/clarification_review.md)再调用一次模型，专门判断：历史是否够答、是否只需继续查询、是否确实缺少信息；随后检查复核结果的 JSON 和答案内容。 |
| 产出什么 | `(decision, answer)`：`answer` 表示可以直接回答，并附上答案；`lookup` 表示对象已确定但需要查询；`clarify` 表示仍需反问。后两种不附答案；Router 选的反问保持 clarify 时，问句由 chat 作答一步写（阶段 B 起 Router 不写问句）。 |
| 谁调用 / 调用谁 | `pipeline._select()` 复核 Router 的反问；`pipeline._review_params_clarification()` 复核天气、时间、搜索填参阶段的反问。本文件通过 Model 网关调用复核模型。 |
| 主要函数 | `_review_clarification()`：获取并检查复核结论。 |
| 例子 | 历史已说杭州，本轮问“那后天呢”，却准备反问“哪个城市”：复核用于识别城市其实已知，避免重复询问。 |
| 职责边界 | 只返回复核结论；改成直答、重新选路或重新填参由总控执行。复核内容不合格时，上游保留原反问；模型服务调用失败仍按异常传播。 |

### ownership.py

| 项目 | 说明 |
| --- | --- |
| 接收什么 | 用户原问题、选路结果，以及可选历史；网页搜索在填参后还会提供补全问题和搜索时段。 |
| 具体处理 | 只检查直答、公共事实和网页搜索三类任务。结合原问与补全问题，识别 Halliday 品牌、专有功能词和少数明确身份问法；遇到其他品牌、跨品牌对比、新闻或限定时间窗口时，保守地放弃覆盖。追问的最近三轮历史用于辅助排除外部品牌。 |
| 产出什么 | 需要改走产品知识时返回原因，如 `brand`、`product_term`、`assistant_identity`；无需覆盖时返回 `None`。 |
| 谁调用 / 调用谁 | 非网页搜索由 `pipeline._select()` 检查；网页搜索由 [websearch/native/executor.py](../capabilities/websearch/native/executor.py) 在填参后检查。调用方收到原因后，才改走或转交产品知识。 |
| 主要函数 | `ownership_override_reason()`：给出是否覆盖及覆盖原因。`_subject_text()`、`_context_text()`：整理判断需要的文本。 |
| 例子 | “Halliday 的保修政策是什么”误入网页搜索时，可被拉回产品资料；“Halliday 最近有什么新闻”则保留外部查询。 |
| 职责边界 | 函数自身不修改选路结果、不查询产品资料，也不是所有问题的关键词分类器；安全、翻译、天气、时间等任务不在它的纠偏范围内。 |

### safety.py

| 项目 | 说明 |
| --- | --- |
| 接收什么 | 校验器从 Router 输出中识别出的安全标记，以及处理语种。 |
| 具体处理 | 定义优先级 `none < unsafe_request_refusal < self_harm_support`，即无保护、危险请求拒答、自伤支持；将选定的安全标记转换为基础知识答复所需的主题和语种参数。 |
| 产出什么 | `search_knowledge` 分支，以及 `scope=basic`、对应安全 `topic` 和语种。 |
| 谁调用 / 调用谁 | `pipeline._select()` 读取优先级，在首判与纠正之间保留最高安全标记，再调用 `_protection_pick()` 生成出口参数。 |
| 主要内容 | `_PROTECTION_PRIORITY`：安全优先级。`_protection_pick()`：生成安全答复分支。 |
| 例子 | 首判明确选择危险请求拒答，但字段写错需要纠正；即使第二次改为普通直答，总控仍可按已确认的标记保留拒答出口。 |
| 职责边界 | 不阅读用户原话、不自行识别危险内容，也不保存跨请求状态。保持状态位于总控本次选路的局部变量中；`unsupported_private_action` 不属于这两个保持出口。 |

### trace.py

| 项目 | 说明 |
| --- | --- |
| 接收什么 | 请求的短链路标识 `rid`、节点名称、状态摘要、耗时，或选路参数、各次校验记录。 |
| 具体处理 | `_node()` 写入“节点处理了什么、花了多久”的日志；`_picked_summary()` 把分支和关键参数整理成短文字；`_retry_summary()` 整理是否重判、首判结果和失败原因。 |
| 产出什么 | 节点日志，以及供调用方写入日志的路由摘要、重判摘要字符串。 |
| 谁调用 / 调用谁 | `pipeline.py` 使用这三个函数；产品知识、知识库、天气和网页搜索的部分执行或总结步骤也复用 `_node()`。 |
| 主要函数 | `_node()`、`_picked_summary()`、`_retry_summary()`。 |
| 例子 | 同一个 `rid` 下，可以查到选中天气路线、是否发生纠正，以及对应节点耗时，便于把一次请求的记录串起来。 |
| 职责边界 | 记录和整理已发生的处理过程，不发起重试、不改变选路，也不负责保存聊天历史或抓取完整 Python 调用栈。 |

<a id="package-init"></a>

### `__init__.py`

| 项目 | 说明 |
| --- | --- |
| 作用 | 标识 `orchestrator` 这个 Python 包。 |
| 当前内容 | 只有一行注释，没有输入处理、输出、导出函数或业务初始化动作。 |
| 调用关系 | Python 导入该包时会加载此文件；实际问答从 `pipeline.run()` 进入。 |
| 查询提示 | 想找主流程时直接查看 `pipeline.py`，无需在这个文件中找启动代码。 |

## 按问题查位置

| 要查什么 | 查看位置 |
| --- | --- |
| 一次请求如何执行、何时重判、何时转交能力 | [pipeline.py](pipeline.py) |
| 模型为什么选择某条路线 | [router.py](router.py)、[选路提示词](prompts/router.md) |
| 某个意图允许哪些字段、为什么校验失败 | [decision.py](decision.py)、[router_validation.py](router_validation.py) |
| Router 的结果如何交给能力 | [to_params.py](to_params.py) |
| 历史如何补全追问、为什么还在反问 | [history.py](history.py)、[clarification_review.py](clarification_review.py) |
| Halliday 产品问题为什么进入网页搜索 | [ownership.py](ownership.py) |
| 安全判断为什么在重判后仍保留 | [safety.py](safety.py) |
| 调度日志和耗时在哪里生成 | [trace.py](trace.py) |
