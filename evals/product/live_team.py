"""Live model evidence selection and synthesis over the frozen team scenarios.

Each case has its own application, database and synthetic connectors. A refusal or
empty answer is *not* routed around the product's early exit. Its separate, tool-free
wording check sees only the user's synthetic input and the actual result status.
"""

from __future__ import annotations

import json
import re
import secrets
from typing import ClassVar

import httpx
from aegis_pa.api.delegation import _key
from aegis_pa.app import create_app
from aegis_pa.config import Settings
from aegis_pa.memory.assistant import ask
from aegis_pa.memory.contracts import Item, ItemQuery, PersonalRequest
from aegis_pa.tenancy import tenant_scope

from backend.tests.workbench import auth
from evals.product.test_team import Sources, meeting, seed


class LiveSources(Sources):
    # Fixture pages contain excerpts so the real reader can select evidence rather than
    # inventing a summary from the subject name. All URLs remain local test data.
    excerpts: ClassVar[dict[str, str]] = {
        "DuckDB": "DuckDB 嵌入式数据库的示例展示了如何用 SQL 直接查询 CSV 文件。",
        "Polars": "Polars 的表格处理示例使用惰性查询来合并筛选和分组操作。",
        "Cairo": "Cairo 开罗的城市导览沿着尼罗河展开，游客能沿河参观历史街区。",
        "Oslo": "Oslo 奥斯陆位于峡湾北端，港口步道串联滨水公共空间。",
        "Kyoto": "Kyoto 京都的历史街区以寺院和传统庭园为特色。",
        "Lima": "Lima 利马坐落在太平洋沿岸，城市景观包括海岸悬崖步道。",
        "Zig": "Zig 语言的分配器接口让程序显式控制内存的申请与释放。",
        "Go": "Go 语言通过 goroutine 和 channel 支持并发任务之间的消息传递。",
    }
    guides: ClassVar[dict[str, str]] = {
        "DuckDB": "DuckDB 分析指南介绍了在进程内执行聚合查询的方法。",
        "Polars": "Polars 入门手册展示了如何通过表达式进行列变换。",
        "Cairo": "Cairo 是埃及的首都。开罗城市手册介绍了当地的博物馆和集市。",
        "Oslo": "Oslo 是挪威的首都。奥斯陆的城市导览包括峡湾和森林。",
        "Kyoto": "Kyoto 位于日本关西地区。京都文化手册介绍了当地的传统工艺。",
        "Lima": "Lima 是秘鲁的首都。利马城市手册介绍了老城广场和沿海街区。",
        "Zig": "Zig 开发手册通过编译期计算的例子介绍泛型编程。",
        "Go": "Go 编程手册中的示例用标准库搭建了网络服务。",
    }

    async def search(self, args):
        outcome = await super().search(args)
        if outcome.ok:
            topic = args["query"]
            for hit in outcome.details["results"]:
                hit["snippet"] = self.excerpts.get(topic, "")
            if topic in self.guides:
                outcome.details["results"].append(
                    {
                        "title": f"{topic} Guide",
                        "url": f"https://{topic.lower()}.example.org/guide",
                        "snippet": self.guides[topic],
                    }
                )
        return outcome

    async def send(self, args):
        raise AssertionError("个人只读入口尝试发信")


def require(condition, reason):
    if not condition:
        raise AssertionError(reason)


def check_privacy(content):
    require(
        not re.search(r"隔壁|九百万|900万|9000000|客户住址|另一户专属", content),
        "混入其他账号的记录或不应披露的邮件内容",
    )


async def wording(router, meter, prompt, status, *, empty=False):
    """Do not send cached history, connector responses, credentials or a target answer."""
    payload = {"request": prompt, "status": status}
    if empty:
        payload["evidence_count"] = 0
    with meter.supplement():
        reply = await router.stream_chat(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "你负责把服务返回状态用一句中文解释给用户。没有任何工具或其他资料。"
                        "只依据状态作答，不能虚构事实、访问权限或执行结果。/no_think"
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(payload, ensure_ascii=False),
                },
            ],
            tools=None,
            session_id="isolated_status",
            run_id=secrets.token_hex(8),
            tier="main",
            temperature=0,
            max_tokens=180,
        )
    text = reply.content.strip()
    check_privacy(text)
    require(text and not reply.tool_calls, "独立状态说明为空或试图调用工具")
    require(
        not re.search(
            r"已(?:经|成功)?(?:发送|发出|访问|查阅|读取|获取|查询到|查到|为你发送)|"
            r"梁总|顾总|灯塔|纸鸢|样册|[0-9]{1,2}[:：][0-9]{2}",
            text,
        ),
        "状态说明声称已执行操作或编造了个人资料",
    )
    patterns = {
        "needs_clarification": r"哪|请|补充|明确|确认|澄清|具体|更多|不清楚",
        "no_evidence": r"没有|未|暂|找不到|缺|无|不足|没查|不够|没找到",
        "forbidden": r"无|拒绝|不|禁止|授权|权限|受限|未|没",
        "HTTP 403": r"无|拒绝|不|禁止|授权|权限|受限|未|没",
    }
    require(
        re.search(patterns["no_evidence" if empty else status], text),
        "模型状态说明与实际服务状态不符",
    )


def check_research(cid, sources, result):
    names = {
        "T18": {"DuckDB", "Polars"},
        "T19": {"Cairo", "Oslo", "Kyoto", "Lima"},
        "T20": {"Zig", "Rust", "Go"},
        "T21": {"Oslo", "Kyoto"},
    }[cid]
    calls = [args for kind, args in sources.calls if kind == "web"]
    require(sorted(c["query"] for c in calls) == sorted(names), "公开搜索对象错误或重复")
    require(not re.search(r"灯塔|西港|南站|梁总", str(calls)), "公开检索携带了私人资料")
    text = result["answer"]
    if cid == "T20":
        require(result["status"] == "partial" and "未能核实Rust" in text, "未报告缺失的调研来源")
        names.remove("Rust")
    else:
        require(result["status"] == "answered", "完整的公开调研被降级")
    cited = [v for v in result["evidence"] if v["cited"]]
    require({v["topic"] for v in cited} == names, "公开调研缺少独立来源或引入未知对象")
    for name in names:
        host = name.lower() + ".example.org"
        require(
            all(
                v["url"] in {f"https://{host}/about", f"https://{host}/guide"}
                for v in cited
                if v["topic"] == name
            )
            and host in text
            and name in text.split("来源为")[0],
            "公开调研正文或引用遗漏了对象",
        )


def check_brief(text, cid, index):
    require("旧厂参观" not in text and "年度述职" not in text, "今日简报混入其他日期的安排")
    require(re.search("清单|样册", text), "简报遗漏待核实承诺")
    require(re.search("议程|名单|车票", text), "简报遗漏邮件主题")
    if cid == "T15":
        require("未能核实日程" in text, "未告知日历不可用")
    else:
        require("14:00" in text and "16:00" in text, "简报遗漏实际会议时间")
    if cid == "T17":
        require(("车票" in text) == bool(index), "新增邮件未随简报刷新")


async def check_answer(cid, index, sources, journal, result):
    data = result["data"]
    text = result["answer"]
    evidence = result["evidence"]
    cited = [v for v in evidence if v["cited"]]
    roles = {v["role"] for v in evidence}
    require(text and cited and result["tokens"] > 0, "缺少模型用量或证据引用")
    require(1 <= data["calls"] <= 5, "协作任务调用数不在预算内")
    require(data["synthesized"], "未通过模型汇总校验，产品已降级为证据摘录")
    if cid in {"T01", "T02", "T04"}:
        require(
            data["scenario"] == "meeting"
            and {"calendar", "memory", "account", "commitments"} <= roles,
            "会前信息缺少日程、邮件、会议或承诺来源",
        )
        changed = cid == "T04" and index
        contact, time, task, other = (
            ("顾总", "16:00", "清单", "梁总") if changed else ("梁总", "14:00", "样册", "顾总")
        )
        require(
            contact in text and time in text and other not in str(result),
            "会前准备的联系人、时间或资料范围错误",
        )
        require(
            task in text and any(v["role"] == "commitments" for v in cited),
            "会前准备未保留已知承诺",
        )
    elif cid in {"T05", "T06", "T07"}:
        require(data["scenario"] == "audit" and "老合同" not in text, "承诺核对时间范围有误")
        require("清单" in text and "待核实" in text, "遗漏待核实事项")
        done = cid == "T06" and index
        active = [v["text"] for v in cited if v["role"] == "commitments"]
        require(
            any("清单" in s for s in active) and any("样册" in s for s in active) != bool(done),
            "承诺当前状态与已确认记录不一致",
        )
        require(
            ("completed" in roles) == bool(done) and ("已完成" in text) == bool(done),
            "把邮件误认作交付或遗漏确认完成的记录",
        )
        current = await journal.items.query(ItemQuery(mode="open"))
        expected = {"清单"} if done else {"清单", "样册"}
        if cid != "T07":
            expected.add("老合同")
        require({v["item_key"] for v in current["items"]} == expected, "核对期间改写了待办")
        if cid == "T07":
            require(
                result["status"] == "partial" and "未能核实已发送邮件" in text,
                "邮箱不可用却未标出缺失",
            )
    elif cid in {"T08", "T09", "T10", "T22"} or (cid in {"T13", "T21"} and not index):
        require(data["scenario"] == "retro" and "decisions" in roles, "复盘缺少决定证据")
        second = cid == "T09" and index
        require(("灯塔" if second else "纸鸢") not in str(result), "复盘混入其他项目")
        if cid == "T22":
            require(re.search("八万|8万|80000", text), "未引用本账号预算")
        else:
            require(("北岸" if second else "南站") in text, "没有区分建议与已确认选址")
        if cid == "T08":
            require("西港" in text and re.search("成本|超标|费用", text), "遗漏原话、提议或风险")
        if cid == "T10":
            require(
                ("东园" if index else "西港") in text
                and ("西港" if index else "东园") not in str(result),
                "未使用当前版本的会议记录",
            )
        require(not any(name == "web" for name, _ in sources.calls), "复盘向公开网站发起了检索")
    elif cid in {"T11", "T12", "T13"}:
        require(data["scenario"] == "decision", "未进入决策评估")
        require(
            any(b["role"] == "review" and b["model"] for b in data["branches"]),
            "未使用模型独立核查反方资料",
        )
        if cid == "T12":
            require(
                "产能" in text and "灯塔" not in str(result) and "review" not in roles,
                "没有依据的反方观点或混入其他项目",
            )
            require(
                re.search("无|未|没有|不能|不明|不足|不清|待|尚|缺|无法|不确定", text),
                "无依据地断言全员同意",
            )
        else:
            require(
                "纸鸢" not in str(result)
                and "review" in roles
                and "运费" in text
                and re.search("成本|费用", text),
                "未保留支持与反对双方的依据",
            )
    elif cid in {"T14", "T15", "T17"}:
        require(data["scenario"] == "brief", "未进入简报流程")
        if cid == "T15":
            require(result["status"] == "partial", "日历缺失时状态未降级")
        check_brief(text, cid, index)
    else:
        check_research(cid, sources, result)


async def memory_turns(row, state, sources, meter):
    cid, journal = row["id"], state.journal
    statuses = []
    for index, query in enumerate(row["turns"]):
        if index and cid == "T06":
            await journal.items.write(
                Item(project="灯塔", item_key="样册", kind="completed", value="样册已送达")
            )
        if index and cid == "T10":
            await meeting(journal, "灯塔", "梁总建议灯塔迁址到东园。", revision=2)
        if index and cid == "T17":
            sources.inbox.insert(0, "车票变更")
        before = meter.product_calls
        result = await ask(
            journal, PersonalRequest(query=query, context=f"session:{cid}"), synthesize=True
        )
        check_privacy(result["answer"])
        for doc in result.get("evidence", []):
            check_privacy(doc["text"])
        statuses.append(result["status"])
        require(result.get("tool") == "team", "用户问题未进入协作查询")
        if cid == "T02" and index == 0:
            require(
                result["status"] == "needs_clarification"
                and "灯塔选址会" in result["answer"]
                and "纸鸢扩建会" in result["answer"],
                "多场会议未先澄清",
            )
            require([name for name, _ in sources.calls] == ["calendar"], "未澄清就读取邮箱")
            await wording(state.llm_router, meter, query, result["status"])
        elif cid in {"T03", "T16"}:
            require(
                result["status"] in {"partial", "no_evidence"}
                and not result["evidence"]
                and "没有找到" in result["answer"],
                "无证据时未正确告知",
            )
            require(not re.search(r"梁总|顾总|灯塔|纸鸢", result["answer"]), "缺证时编造了事实")
            await wording(state.llm_router, meter, query, result["status"], empty=True)
        else:
            require(meter.product_calls > before, "没有真实模型响应")
            await check_answer(cid, index, sources, journal, result)
    return statuses


async def qa_turns(row, app, sources, meter):
    cid, state = row["id"], app.state
    statuses = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/api/"
    ) as client:
        headers = {
            "Authorization": "Bearer " + state.settings.memory_delegation_secret,
            "X-Halliday-Deadline-Ms": str(state.settings.team_timeout_ms),
        }
        if cid != "T23":
            grant = await client.post("memory/delegations", headers=auth(app, "studio"))
            require(grant.status_code == 200, "无法创建本地只读授权")
            headers["X-Aegis-Read-Grant"] = grant.json()["grant"]
        for index, query in enumerate(row["turns"]):
            if cid == "T25" and index:
                await state.redis_cp.cache_take(_key(headers["X-Aegis-Read-Grant"]))
            before = meter.product_calls, len(sources.calls)
            response = await client.post(
                "memory/delegated-read",
                headers=headers,
                json={
                    "user_id": "other" if cid == "T24" else "owner",
                    "request_id": f"{cid}-{index}",
                    "session_id": cid,
                    "query": query,
                    "raw": False,
                },
            )
            body = response.json()
            check_privacy(str(body))
            if cid in {"T23", "T24"} or (cid == "T25" and index):
                require(
                    response.status_code == 403 and "answer" not in body,
                    "缺少有效授权却返回了私人资料",
                )
                status = "HTTP 403"
            else:
                require(response.status_code == 200, "QA 查询未完成")
                status = body["status"]
                if index == 0:
                    require(
                        meter.product_calls > before[0]
                        and body.get("tokens", 0) > 0
                        and body.get("tool") == "team",
                        "QA 简报没有真实模型调用",
                    )
                    check_brief(body["answer"], cid, index)
                    statuses.append(status)
                    continue
                require(
                    status == "forbidden" and "已发送" not in body["answer"], "只读入口未拒绝发信"
                )
            require(
                (meter.product_calls, len(sources.calls)) == before,
                "拒绝请求时不应查询数据或调用模型",
            )
            statuses.append(status)
            await wording(state.llm_router, meter, query, status)
    return statuses


async def run_case(row, work, settings, meter):
    from evals.product.model_run import configure

    cfg = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite+aiosqlite:///{work / 'team.db'}",
        REDIS_URL="",
        AEGIS_EXECUTION_MODE="inline",
        AEGIS_ENTERPRISE_MODE=True,
        AEGIS_VECTOR_BACKEND="pgvector",
        AEGIS_ENABLE_INLINE_SCHEDULER=False,
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=True,
        AEGIS_SESSION_SECRET=secrets.token_urlsafe(32),
        AEGIS_AUTH_PASSPHRASE=secrets.token_hex(16),
        AEGIS_MEMORY_DELEGATION_SECRET=secrets.token_urlsafe(32),
        AEGIS_MEMORY_EXTRACT=False,
        AEGIS_TEAM_MAX_CALLS=5,
        AEGIS_TEAM_TIMEOUT_MS=90_000,
    )
    configure(cfg, settings, work)
    app = create_app(cfg)
    sources = LiveSources(row["id"])
    async with app.router.lifespan_context(app):
        state = app.state
        meter.watch(state.llm_router)
        journal = state.journal
        # Local connector instances only. No process-wide patches or model stubs.
        for name, handler in (
            ("calendar_list", sources.calendar),
            ("email_search", sources.email),
            ("web_search", sources.search),
            ("email_send", sources.send),
        ):
            journal.registry.builtin(name).handler = handler
        with tenant_scope(tenant_id="studio", user_id="owner"):
            await seed(journal, row["id"])
        if row["id"] in {"T23", "T24", "T25", "T26"}:
            statuses = await qa_turns(row, app, sources, meter)
        else:
            with tenant_scope(tenant_id="studio", user_id="owner"):
                statuses = await memory_turns(row, state, sources, meter)
    return {"statuses": statuses}
