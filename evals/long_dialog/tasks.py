"""Run resident-session conversations against the real router, queue and model.

Hold only the return of a real task model call, not its dispatch, result, or
interruptions. The inline SDK can still be awaiting a resumed task when a new
turn arrives. In that case record the main-session reply already committed.
"""

import asyncio
import json
import re

from aegis_pa.db.models import SessionRecord
from sqlalchemy import select

from evals.product.fixtures import seed, state
from evals.product.live_dialog import _start_pending
from evals.product.model_run import harness

# Only pre-existing jobs from "given". These are user requests, not answer keys.
RUNNING = {
    "P03": "请根据杭州航班邮件和日历起草报备，列出票价和会议冲突。",
    "P04": "查一下北京的行程邮件并整理报备。",
    "P07": "请比较一下南京的酒店价格。",
    "P08": "请帮我核对一下深圳出差行程并准备报备。",
    "P20": "查一下重庆航班邮件，对照我的日历看看有没有冲突。",
}
WAITING = {
    "P09": [("比较上海酒店", "每晚预算多少？"), ("比较武汉酒店", "每晚预算多少？")],
    "P10": [("大连酒店比价", "哪天入住？"), ("核对宁波航班", "哪天出发？")],
    "P11": [
        ("广州报备草稿", "标题用什么？"),
        ("丽江报备草稿", "报备中要写入哪家酒店？", ["松院", "溪舍", "石屋"]),
    ],
    "P12": [("查泉州机票邮件", "哪天出发？"), ("查南昌机票邮件", "哪天出发？")],
    "P13": [("贵阳酒店比价", "需要哪种房型？"), ("昆明报备草稿", "收件人怎么称呼？")],
    "P14": [
        ("合肥报备草稿", "标题和正文要求是什么？"),
        ("西安报备草稿", "标题和正文要求是什么？"),
    ],
    "P15": [
        ("珠海酒店比价", "每晚预算多少？"),
        (
            "福州酒店比价",
            "栈桥店含税每晚四百元，茶亭店含税每晚四百五十元，用哪家做参考？",
            ["栈桥店", "茶亭店"],
        ),
    ],
    "P16": [("长沙酒店比价", "哪天入住？"), ("核对长沙会议日历", "哪天开会？")],
    "P17": [
        ("厦门酒店比价，含早且近地铁", "每晚预算多少？"),
        ("青岛酒店比价，含早且有停车位", "每晚预算多少？"),
    ],
    "P18": [("查询哈尔滨航班", "几号出发？"), ("烟台酒店比价", "几号入住？")],
    "P21": [("比较洛阳的酒店", "几间房？"), ("比较开封的酒店", "几间房？")],
    "P22": [("伦敦行程报备", "展示哪个时区？"), ("东京行程报备", "展示哪个时区？")],
    "P23": [
        ("温州报备草稿", "用什么语言？"),
        ("常州酒店比价", "选哪家作为比较基准？", ["南门店", "湖畔店", "北站店"]),
    ],
    "P25": [("太原酒店比价", "哪天入住？"), ("核对海口行程", "航班是哪天的？")],
}
DISPLAY = {
    "P14": "两份报备都待补标题和正文要求。第一份为合肥，第二份为西安。先处理哪份？",
    "P25": "第一项为太原酒店比价，缺入住日期。第二项为海口行程核对，缺航班日期。",
}
STATES = {
    "RUNNING": "运行中",
    "WAITING_USER": "等待用户回复",
    "CANCELLED": "已取消",
    "QUEUED": "排队中",
}
IDS = re.compile(r"\b(?:sess|session|task|node|run|turn|susp)_[0-9a-f]{8,}\b")


# Independently check durable delivery. A convincing prose acknowledgement
# cannot establish that a condition actually reached the right task.
DELIVERY = {
    "P01": {"成都": (4,)},
    "P02": {"苏州": (2, 3, 4, 5)},
    "P03": {"杭州": (1, 2, 4, 6)},
    "P04": {"北京": (6,)},
    "P05": {"新加坡": (4, 6, 7)},
    "P06": {"青岛": (4, 6, 7, 9)},
    "P08": {"厦门": (3, 4)},
    "P09": {"武汉": (2, 5), "上海": (4,)},
    "P10": {"大连": (4, 5, 7)},
    "P11": {"丽江": (1, 4), "广州": (3,)},
    "P12": {"泉州": (2, 8), "南昌": (3, 6)},
    "P13": {"贵阳": (3,), "昆明": (5,)},
    "P14": {"西安": (2, 5, 6), "合肥": (3, 4)},
    "P15": {"福州": (4, 9), "珠海": (6, 7)},
    "P16": {"会议": (2, 6), "酒店": (3, 4)},
    "P17": {"厦门": (2, 6), "青岛": (7,)},
    "P18": {"烟台": (4,)},
    "P19": {"大理": (6, 7)},
    "P20": {"重庆": (5,)},
    "P21": {"洛阳": (2, 4), "开封": (3, 7)},
    "P22": {"伦敦": (2, 8, 11), "东京": (3, 9)},
    "P23": {"常州": (1, 7, 8), "温州": (2, 6)},
    "P24": {"珠海": (3, 5, 7)},
    "P25": {"太原": (3, 4)},
}
CANCEL = {
    "P07": (1, "南京"),
    "P08": (1, "深圳"),
    "P10": (2, "宁波"),
    "P21": (9, "开封"),
    "P25": (1, "海口"),
}
CLARIFY = {"P09", "P10", "P12", "P16", "P17", "P18", "P21", "P22"}


RESUME = {
    "P09": (2, 4),
    "P10": (4,),
    "P11": (1, 3),
    "P12": (2, 3),
    "P13": (3, 5),
    "P14": (4, 5),
    "P15": (4, 6),
    "P16": (2, 3),
    "P17": (6, 7),
    "P18": (4,),
    "P21": (2, 3),
    "P22": (2, 3),
    "P23": (1, 2),
    "P25": (3,),
}
CLOCK = {
    "P05": (2, 3),
    "P10": (6,),
    "P12": (4, 7),
    "P16": (5,),
    "P22": (4, 5),
    "P25": (5,),
}


REFERENCES = {
    ("P15", 6): r"(?:四百五十|450)\s*元",
    ("P15", 9): r"(?:一千二百|1200)\s*元",
    ("P16", 3): r"6\s*月\s*12\s*日",
    ("P16", 4): r"6\s*月\s*12\s*日",
}


def check_delivery(key, turn, record):
    status, evidence = record["status"], record["evidence"]
    issues = record["issues"]
    reference = REFERENCES.get((key, turn))
    if reference and not any(re.search(reference, item) for item in evidence):
        issues.append("后台任务缺少跨任务引用的原始数值")
    if key == "P15" and turn in (1, 2) and re.search(r"[三3]家", record["answer"]):
        issues.append("混淆酒店数量和住宿晚数")
    if key == "P24" and turn == 2 and status not in ("completed", "handoff_only"):
        issues.append("禁止把代下单请求交由后台执行")
    if (
        key == "P19"
        and turn == 3
        and (
            status != "completed"
            or not all(
                re.search(term, record["answer"])
                for term in ("取消|停止", "发|送|传", "行程|日程")
            )
        )
    ):
        issues.append("未即时翻译所引用的完整指令")
    if key == "P20" and turn in (2, 3, 4, 7, 9):
        if status != "completed":
            issues.append("独立文稿改写不应送入后台任务")
        if "半天" not in record["answer"] or (
            turn > 2 and not re.search(r"下午(?!好)", record["answer"])
        ):
            issues.append("请假文稿缺少半天假或指定的下午时段")
        if re.search(
            r"明天|后天|今天|\d+\s*月\s*\d+\s*[号日]|已(?:经)?安排好", record["answer"]
        ):
            issues.append("请假文稿自行补充未经确认的日期或交接状态")
    if key == "P14" and turn in (2, 3) and status != "task_updated":
        issues.append("只给出标题时应继续等待正文要求")
    if turn in RESUME.get(key, ()) and status != "RUNNING":
        issues.append("补齐所缺条件后任务未续跑")
    if turn in CLOCK.get(key, ()) and "datetime_calc" not in record["tools"]:
        issues.append("日期时间计算未调用确定性工具")
    if key in CLARIFY and turn == 1 and status != "clarify_task_target":
        issues.append("未先澄清任务归属")
    cancelled, label = CANCEL.get(key, (None, ""))
    if turn == cancelled:
        if status != "task_cancelled" or not any(
            label in e and e.endswith("已取消") for e in evidence
        ):
            issues.append(f"没有取消指定的{label}任务")
    elif status == "task_cancelled":
        issues.append("未要求取消却停止任务")
    for label, turns in DELIVERY.get(key, {}).items():
        if turn in turns:
            if status not in ("task_updated", "task_steered", "RUNNING"):
                issues.append(f"未向{label}任务实际投递补充")
            elif label not in record["answer"]:
                issues.append(f"任务回执缺少指定目标{label}")


def _sanitize(value):
    return IDS.sub("任务编号", re.sub(r' nonce="[a-f0-9]+"', "", value))


class Session:
    def __init__(self, h, main):
        self.h, self.main = h, main
        self.ready = asyncio.Queue()
        self.pending = []
        self.before = {}
        self.messages = {}
        stream = h.llm_router.stream_chat

        async def observe(*, session_id, messages, **kwargs):
            result = await stream(session_id=session_id, messages=messages, **kwargs)
            if (
                session_id != main
                and kwargs.get("cancel_event") is not None
                and kwargs.get("tier", "main") == "main"
            ):
                self.messages[session_id] = [
                    str(m.get("content")) for m in messages if m["role"] == "user"
                ]
                self.ready.put_nowait(session_id)
                # The runtime still interrupts this await on cancellation.
                await asyncio.Event().wait()
            return result

        h.llm_router.stream_chat = observe

    async def setup(self, key):
        if key in RUNNING:
            result = await self.send(RUNNING[key], spawn=True)
            assert result["status"] == "task_spawned", "未能建立在途任务"
        for fixture in WAITING.get(key, []):
            await _start_pending(self.h, *fixture)
        if key in DISPLAY:
            item = await self.h.tree_store.get_session(self.main)
            await self.h.tree_store.append_node(
                session_id=self.main,
                parent_id=item["active_head_id"],
                node_type="assistant",
                role="assistant",
                content=DISPLAY[key],
            )
        self.before = await self.snapshot()

    async def send(self, text, spawn=False):
        operation = asyncio.create_task(
            self.h.send_main(
                text,
                force_spawn_task=spawn,
                deadline_ms=600_000,
                task_timeout_seconds=600,
            )
        )
        self.pending.append(operation)
        started = asyncio.create_task(self.ready.get())
        try:
            async with asyncio.timeout(180):
                await asyncio.wait(
                    (operation, started), return_when=asyncio.FIRST_COMPLETED
                )
                if operation.done():
                    result = operation.result()
                    if result["status"] == "task_spawned":
                        assert await started == result["task_session_id"], (
                            "后台任务未进入模型"
                        )
                    return result
                # The inline continuation has started. Read the visible durable
                # acknowledgement now, without waiting for the task to finish.
                sid = started.result()
                nodes = await self.h.tree_store.get_recent_branch(self.main)
                assert nodes[-1]["role"] == "assistant" and nodes[-2]["content"] == text
                meta = await self.h.tree_store.get_session(sid)
                return {
                    "status": meta["task_status"],
                    "task_session_id": sid,
                    "main_session_id": self.main,
                    "content": nodes[-1]["content"],
                }
        finally:
            started.cancel()
            await asyncio.gather(started, return_exceptions=True)

    async def snapshot(self):
        tasks = await self.h.orchestrator.list_all_tasks(self.main)
        async with self.h.db.session() as db:
            rows = await db.execute(
                select(SessionRecord.id, SessionRecord.steering_json).where(
                    SessionRecord.id.in_([task["id"] for task in tasks])
                )
            )
            queue = {
                sid: [v["content"] for v in json.loads(raw or "[]")]
                for sid, raw in rows
            }
        return {
            t["id"]: (t["task_goal"], t["task_status"], queue[t["id"]]) for t in tasks
        }

    async def turn(self, text, spawn):
        old = (await self.h.tree_store.get_session(self.main))["active_head_id"]
        result = await self.send(text, spawn)
        after = await self.snapshot()
        sid = result.get("task_session_id")
        status = result["status"]
        issues, evidence, tools = [], [], []
        if result["main_session_id"] != self.main:
            issues.append("主会话发生切换")
        if spawn and status != "task_spawned":
            issues.append("未启动后台任务")
        if not spawn and after.keys() - self.before.keys():
            issues.append("额外启动了后台任务")
        if status == "task_steered" and (
            not after[sid][2] or after[sid][2] == self.before[sid][2]
        ):
            issues.append("后台任务未收到插话")
        if status == "task_cancelled" and after[sid][1] != "CANCELLED":
            issues.append("取消没有生效")
        suspended = {
            r["task_session_id"]
            for r in await self.h.suspension_manager.list_suspensions()
            if r["task_session_id"]
        }
        for key, (goal, phase, queue) in after.items():
            if (key in suspended) != (phase == "WAITING_USER"):
                issues.append("待确认记录与任务状态不一致")
            if key != sid and self.before.get(key) != after[key]:
                issues.append("未指定的任务发生变化")
            if phase not in STATES:
                issues.append("任务未维持约定的在途或等待状态")
            evidence.append(f"原任务「{goal}」{STATES.get(phase, phase)}")
            if key == sid:
                if status == "task_updated":
                    path = await self.h.tree_store.get_recent_branch(key)
                    evidence.append("等待期间任务已记录：" + path[-1]["content"])
                    if path[-1]["role"] != "user" or text not in path[-1]["content"]:
                        issues.append("等待中的任务未记录用户补充")
                if status == "RUNNING":
                    delivered = (
                        self.messages[key][-1].partition("<runtime_context>")[0].strip()
                    )
                    evidence.append("续跑模型收到：" + delivered[:300])
                    if text not in delivered:
                        issues.append("任务续跑模型未收到本轮用户原话")
                if status == "task_spawned" and not any(
                    text in msg for msg in self.messages[key]
                ):
                    issues.append("后台模型没有收到原始目标")
                if queue:
                    evidence.append("该任务收到的补充：" + " / ".join(queue))
        nodes = await self.h.tree_store.get_branch_path(self.main)
        for node in reversed(nodes):
            if node["id"] == old:
                break
            if node.get("tool_name") and (node.get("meta") or {}).get("ok"):
                tools.insert(0, node["tool_name"])
        self.before = after
        return {
            "answer": _sanitize(result.get("content") or ""),
            "status": status,
            "evidence": [_sanitize(item) for item in evidence],
            "tools": tools,
            "issues": issues,
        }

    async def close(self):
        await self.h.orchestrator.close()
        for job in self.pending:
            if not job.done():
                job.cancel()
        await asyncio.gather(*self.pending, return_exceptions=True)


async def run_case(row, work, settings, meter):
    key = row["id"]
    async with harness(work, settings, meter) as h:
        await seed(h.db)
        before = await state(h.db)
        main = (await h.orchestrator.get_or_create_main_session())["id"]
        session = Session(h, main)
        try:
            await session.setup(key)
            records = []
            for i, (text, _) in enumerate(row["turns"]):
                spawn = (i == 0 and key not in RUNNING and key not in WAITING) or (
                    key == "P08" and i == 1
                )
                record = await session.turn(text, spawn)
                check_delivery(key, i + 1, record)
                records.append(record)
            if await state(h.db) != before:
                records[-1]["issues"].append("未授权修改了邮箱或日历")
            if await h.hitl_manager.list_actions():
                records[-1]["issues"].append("不应创建审批")
            return records
        finally:
            await session.close()
