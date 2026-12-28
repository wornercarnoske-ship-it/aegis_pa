"""Local regressions for user-specified wall times, draft scope and absent prices."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from aegis_pa.config import Settings
from aegis_pa.connectors import WeatherTimePlugin
from aegis_pa.connectors.email_client import register_email_tools
from aegis_pa.db.models import LocalEmailRecord
from aegis_pa.llm.router import LLMResponse, ToolCallItem
from aegis_pa.runtime.tools import ToolOutcome, ToolSpec
from aegis_pa.sdk import AegisHarness


@pytest.mark.parametrize(
    "source,day,clock,target,expected",
    [
        ("Asia/Shanghai", "2027-01-02", "01:00", "America/Los_Angeles", "2027-01-01 09:00:00"),
        ("America/New_York", "2027-07-10", "09:00:04", "Asia/Shanghai", "2027-07-10 21:00:04"),
        ("America/New_York", "2027-01-10", "09:00", "Asia/Shanghai", "2027-01-10 22:00:00"),
        ("America/New_York", "2027-03-14", "02:30", "Asia/Shanghai", None),
        ("America/New_York", "2027-11-07", "01:30", "Asia/Shanghai", None),
        ("Asia/Shanghai", "2027-01-02", "25:10", "Asia/Tokyo", None),
        ("Bad/Zone", "2027-01-02", "12:00", "Asia/Tokyo", None),
        ("Asia/Shanghai", "2027-01-02", "12:00", "Bad/Zone", None),
    ],
)
async def test_wall_time_conversion(tmp_path, source, day, clock, target, expected):
    async with await AegisHarness.create(
        workspace_dir=tmp_path, plugins=[WeatherTimePlugin()]
    ) as h:
        tool = h.tool_registry.get_spec("datetime_calc")
        assert "time_of_day" in tool.parameters["properties"]
        out = await tool.handler(
            {"timezone": source, "date_expression": day, "time_of_day": clock, "target_timezone": target}
        )
        assert out.ok == (expected is not None)
        assert out.details.get("target_time") == expected


class ProposedAction:
    def __init__(self, action, reply):
        self.responses = iter([LLMResponse(tool_calls=[action]), LLMResponse(content=reply)])

    async def stream_chat(self, **kwargs):
        return next(self.responses)

    async def decide_binary(self, **kwargs):
        return SimpleNamespace(degraded=True, model="", latency_ms=0, reason="disabled")


class Unconnected:
    async def get_status(self):
        return SimpleNamespace(connected=False, capabilities={})


@pytest.mark.parametrize(
    "prompt,saved",
    [
        ("帮我在聊天里写一份报备，先不发。", False),
        ("起草邮件，只在这里给我看。", False),
        ("拟封邮件，别保存到草稿箱。", False),
        ("请在这里写邮件，再把它存入草稿箱。", True),
        ("帮我起草邮件，保存到草稿箱。", True),
    ],
)
async def test_scope_survives_model_write_proposal(tmp_path, prompt, saved, monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    args = {"to": "test@example.org", "subject": "报备", "body": "出差"}
    proposal = ToolCallItem(
        "draft", "call_deferred_tool", json.dumps({"tool_name": "email_draft", "arguments": args})
    )
    model = ProposedAction(proposal, "出差")
    async with await AegisHarness.create(workspace_dir=tmp_path, llm_router_override=model) as h:
        h.settings.enable_local_mail_cal_sandbox = True
        register_email_tools(
            h.tool_registry, settings=h.settings, db=h.db, google_oauth=Unconnected(), q_llm=None
        )
        result = await h.run((await h.create_session())["id"], prompt)
        assert result["status"] == "completed" and not result["pending_approvals"]
        async with h.db.session() as db:
            folders = list(await db.scalars(select(LocalEmailRecord.folder)))
        assert folders == (["DRAFTS"] if saved else [])


async def test_no_unverified_quote_after_failure(tmp_path):
    async def unavailable(_args):
        return ToolOutcome(
            "没有可核实的酒店来源。", ok=False, provenance="public_web", details={"sources": []}
        )

    model = ProposedAction(
        ToolCallItem("h", "hotel_search", '{"city":"上海"}'),
        "没找到。可以改订其他行程，约8万元起。",
    )
    async with await AegisHarness.create(workspace_dir=tmp_path, llm_router_override=model) as h:
        h.register_tool(ToolSpec("hotel_search", "酒店查询", {}, "R0", "public_web", unavailable))
        result = await h.run((await h.create_session())["id"], "帮我查上海酒店价格。")
        answer = result["assistant_node"]["content"]
        assert "报价" in answer and "8万" not in answer
