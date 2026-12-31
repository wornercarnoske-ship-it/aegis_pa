from __future__ import annotations

from pathlib import Path

from aegis_pa.app import create_app
from aegis_pa.config import Settings
from aegis_pa.memory.assistant import ask
from aegis_pa.memory.contracts import (
    ItemQuery,
    Page,
    PersonalRequest,
    Preference,
    SkillRun,
    Workflow,
)
from aegis_pa.tenancy import tenant_scope


async def test_live_meeting_to_confirmed_workflow(tmp_path: Path):
    settings = Settings(
        DATABASE_URL=f"sqlite+aiosqlite:///{tmp_path / 'personal.db'}",
        REDIS_URL="",
        AEGIS_EXECUTION_MODE="inline",
        AEGIS_ENTERPRISE_MODE=False,
        AEGIS_ENABLE_INLINE_SCHEDULER=False,
        AEGIS_ENABLE_LOCAL_MAIL_CAL_SANDBOX=False,
        AEGIS_PERSONAL_MEMORY_MODE="legacy",
        AEGIS_MEMORY_EXTRACT=True,
        AEGIS_MEMORY_LLM_RERANK=True,
    )
    settings.workspace_dir = tmp_path
    settings.mcp_lock_path = tmp_path / "mcp.json"
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        h = app.state
        j = h.journal
        with tenant_scope(tenant_id="review", user_id="owner"):
            source = await j.archive.ingest(
                Page(
                    category="meeting_copilot",
                    session_id="pa-design",
                    title="个人助理的记忆系统",
                    started_at="2026-12-17T09:00:00+08:00",
                    revision=1,
                    items=[
                        {
                            "utterance_key": "topic",
                            "speaker": "Self",
                            "text": "个人助理的记忆不建议使用图，涉及到关系这块很难维护。",
                            "start_ms": 1200,
                            "end_ms": 5800,
                        },
                        {
                            "utterance_key": "tech",
                            "speaker": "Self",
                            "text": "会议决定采用 PostgreSQL 做记忆检索，不全量读取历史 ASR 时间轴。",
                            "start_ms": 102000,
                            "end_ms": 108000,
                        },
                        {
                            "utterance_key": "todo",
                            "speaker": "Self",
                            "text": "我承诺明天下午把记忆系统的设计稿发给大家。",
                            "start_ms": 201000,
                            "end_ms": 205500,
                        },
                    ],
                )
            )
            job = await j.process_one()
            assert job and not job["error"]
            await j.profiles.write(Preference(fact_key="travel.hotel_budget", value="700 元"))
            await j.profiles.write(
                Preference(fact_key="travel.hotel_budget", context="session:trip", value="900 元")
            )
            assert "900" in await j.profiles.guidance("trip", "酒店预算")
            assert "700" in await j.profiles.guidance("other", "酒店预算")
            question = await ask(
                j, PersonalRequest(query="在会议记录里，为什么不建议用图做记忆检索？")
            )
            assert "维护" in question["answer"] and question["evidence"]
            assert question["ranker"] in {"reranker", "model"}
            assert all(e["id"] for e in question["evidence"])
            current = await j.items.query(ItemQuery(mode="candidates"))
            commitment = next(e for e in current["items"] if e["kind"] == "commitment")
            assert not (await j.items.query(ItemQuery(mode="open")))["total"]
            await j.items.confirm(commitment["id"], actor="self")
            assert (await j.items.query(ItemQuery(mode="open", mine=True)))["total"] == 1
            suggestion = await j.skills.propose("每周按会议进展、决定和未完成事项整理周报")
            assert suggestion["state"] == "draft" and not suggestion["next_at"]
            version = await j.skills.draft(
                Workflow(
                    name="review",
                    description="会前准备",
                    steps=["meetings", "commitments", "draft"],
                    sections=["待办"],
                )
            )
            await j.skills.publish(version["id"])
            outcome = await j.skills.execute(
                version["id"],
                SkillRun(start="2026-12-17T00:00:00+08:00", end="2026-12-18T00:00:00+08:00"),
            )
            assert "设计稿" in outcome["results"]["draft"]
            await j.archive.revoke(source["id"])
            assert not (await j.items.query(ItemQuery(mode="open")))["total"]
            print(
                "encoder",
                h.embeddings.backend_name,
                "rerank",
                question["ranker"],
                "evidence",
                len(question["evidence"]),
                "draft",
                len(outcome["results"]["draft"]),
            )
