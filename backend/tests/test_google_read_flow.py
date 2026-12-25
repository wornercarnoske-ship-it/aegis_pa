import asyncio
import json
import os
import secrets
from datetime import UTC, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select
from workbench import workbench

from aegis_pa.connectors.calendar_client import _calendar_sources, _merge_events, _parse_iso_dt
from aegis_pa.connectors.sandbox_seed import _next_wednesday, seed_local_sandbox_data
from aegis_pa.db.models import (
    ActionExecutionRecord,
    ConnectorGrantRecord,
    LocalCalendarEventRecord,
    LocalEmailRecord,
    SessionNodeRecord,
)
from aegis_pa.harness.safety import UNVERIFIED_ANSWER, public_payload
from aegis_pa.llm.router import LLMResponse, ToolCallItem
from aegis_pa.runtime.answer_step import accept_answer
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.run_state import ActiveRunController, RunState, TurnState
from aegis_pa.runtime.tool_step import ToolStep
from aegis_pa.security.google_oauth import (
    SCOPE_CAL_READ,
    SCOPE_GMAIL_COMPOSE,
    SCOPE_GMAIL_READ,
    SCOPE_PRESETS,
    partition_scopes,
    required_capability,
)
from aegis_pa.tenancy import scoped_key


async def opened(h, prompt):
    session = await h.tree_store.create_session("只读回归")
    run = RunState(
        ActiveRunController(secrets.token_hex(10), session["id"]),
        h.tree_store,
        h.redis_cp,
        session,
        None,
        None,
        120000,
        Deadline.start(120000),
        None,
        None,
        [],
    )
    turn = TurnState(prompt, None, [])
    await h.runtime._open_turn(run, turn)
    return run, turn, ToolStep(h.tool_registry, h.runtime.hooks, h.runtime.hitl_manager, None)


def call(name, args, *, deferred=False):
    if deferred:
        name, args = "call_deferred_tool", {"tool_name": name, "arguments": args}
    return ToolCallItem(secrets.token_hex(8), name, json.dumps(args, ensure_ascii=False))


async def test_private_receipts_minimized_before_history_sse_and_answer(tmp_path):
    app = workbench(tmp_path, os.getenv("AEGIS_TEST_REDIS_URL", ""))
    async with app.router.lifespan_context(app):
        h = app.state
        await seed_local_sandbox_data(h.db)
        run, turn, step = await opened(
            h, "查邮箱里的 MU5101，最多返回 1 封，只回答是否找到，不展示发件人或正文。"
        )
        async with h.db.session() as db:
            mail = await db.scalar(
                select(LocalEmailRecord).where(LocalEmailRecord.subject.contains("MU5101"))
            )
            private = [mail.sender, mail.subject, mail.id, mail.thread_id, mail.body_text[:15]]
        response = LLMResponse(tool_calls=[call("email_search", {"query": "MU5101"})])
        await step.execute(run, turn, response)
        assert turn.taint.has_private_data and turn.read_facts[0].count == 1
        assert (
            await accept_answer(
                run,
                turn,
                LLMResponse(content=mail.subject),
                hooks=h.runtime.hooks,
                router=h.llm_router,
            )
            == "completed"
        )
        assert run.evidence["method"] == "structured_read" and run.evidence["status"] == "supported"
        assert run.answer["content"] == "已找到匹配邮件。"
        history = await h.tree_store.get_full_tree(run.session_id)
        assert history["nodes"][-2]["details"]["count"] == 1
        events = []
        async with asyncio.timeout(5):
            async for _, event, data in h.redis_cp.read_events(run.session_id, last_id="0-0"):
                events.append((event, data))
                if event == "token_delta":
                    break
        assert any(name == "tool_result" for name, _ in events)
        for output in [history, events, turn.snippets]:
            rendered = json.dumps(output, ensure_ascii=False)
            assert all(value and value not in rendered for value in private)
        assert not await h.artifact_store.list_keys("spill/")
        async with h.db.session() as db:
            assert not await db.scalar(
                select(ActionExecutionRecord).filter_by(session_id=run.session_id)
            )


async def test_counts_require_complete_evidence_and_handle_pagination(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        await seed_local_sandbox_data(h.db)
        prompt = "收件箱和日历只返回数量，不展示主题。"
        run, turn, step = await opened(h, prompt)
        date = str((_next_wednesday() + timedelta(days=40)).date())
        await step.execute(
            run,
            turn,
            LLMResponse(
                tool_calls=[
                    call("email_search", {"max_results": 1}),
                    call("calendar_list", {"start_date": date, "end_date": date}),
                ]
            ),
        )
        await accept_answer(
            run,
            turn,
            LLMResponse(content="错误的计数 99"),
            hooks=h.runtime.hooks,
            router=h.llm_router,
        )
        assert run.answer["content"] == "匹配邮件 至少1 封，日历 0 条。"
        assert run.evidence["status"] == "supported"
        run, turn, step = await opened(h, prompt)
        await step.execute(
            run, turn, LLMResponse(tool_calls=[call("email_search", {"query": "MU5101"})])
        )
        await accept_answer(
            run, turn, LLMResponse(content="日历 0 条"), hooks=h.runtime.hooks, router=h.llm_router
        )
        assert run.evidence["status"] == "unverified"
        assert "核实" in run.answer["content"] and "日历 0" not in run.answer["content"]
        assert not any(snippet in run.answer["content"] for snippet in turn.snippets)


async def test_duplicate_conflict_query_and_recovery_are_turn_local(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        await seed_local_sandbox_data(h.db)
        run, turn, step = await opened(h, "只查询日历，确认下午的时间冲突。")
        start = _next_wednesday() + timedelta(hours=15)
        end = start + timedelta(minutes=30)
        args = {"start_time": start.isoformat(), "end_time": end.isoformat()}
        equivalent = {
            "end_time": end.astimezone(UTC).isoformat(),
            "start_time": start.astimezone(UTC).isoformat(),
            "calendar_scope": "visible",
        }
        await step.execute(
            run,
            turn,
            LLMResponse(
                tool_calls=[
                    call("calendar_check_conflicts", args, deferred=True),
                    call("calendar_check_conflicts", equivalent),
                ]
            ),
        )
        await step.execute(
            run, turn, LLMResponse(tool_calls=[call("calendar_check_conflicts", args)])
        )
        path = await h.tree_store.get_branch_path(run.session_id)
        assert len([node for node in path if node["role"] == "user"]) == 1
        assert path[-1]["role"] == "system" and path[-1]["node_type"] == "system_note"
        assert path[-1]["provenance"] == "harness_recovery"
        assert [n["details"]["has_conflict"] for n in path if n["role"] == "tool"] == [True]
        assert len(path[1]["tool_calls"]) == 1
        view, _ = h.projector.project(
            session_id=run.session_id, branch_nodes=path, tools_schema=turn.tools
        )
        assert path[-1]["content"] in view[-1]["content"] and turn.prompt in view[-1]["content"]
        assert not any(m["content"] == path[-1]["content"] for m in view)
        page = await h.history_pages.tree(run.session_id, 20, view="nodes")
        assert path[-1]["id"] not in {n["id"] for n in page["nodes"]}
        # Another interval in the same turn must still execute.
        moved = {
            "start_time": (start + timedelta(hours=1)).isoformat(),
            "end_time": (end + timedelta(hours=1)).isoformat(),
        }
        await step.execute(
            run, turn, LLMResponse(tool_calls=[call("calendar_check_conflicts", moved)])
        )
        path = await h.tree_store.get_branch_path(run.session_id)
        assert path[-1]["details"]["has_conflict"] is False
        fresh = TurnState(turn.prompt, None, [])
        await h.runtime._open_turn(run, fresh)
        await step.execute(
            run, fresh, LLMResponse(tool_calls=[call("calendar_check_conflicts", args)])
        )
        assert (
            len(
                [
                    n
                    for n in await h.tree_store.get_branch_path(run.session_id)
                    if n["role"] == "tool"
                ]
            )
            == 3
        )


async def test_failed_calendar_read_is_not_deduplicated(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        run, turn, step = await opened(app.state, "核对日程")
        for _ in range(2):
            await step.execute(
                run,
                turn,
                LLMResponse(
                    tool_calls=[
                        call(
                            "calendar_check_conflicts",
                            {"start_time": "invalid", "end_time": "invalid"},
                        )
                    ]
                ),
            )
        assert not turn.completed_reads
        path = await run.tree.get_branch_path(run.session_id)
        assert [n["meta"]["ok"] for n in path if n["role"] == "tool"] == [False, False]


async def test_oauth_consent_bound_to_request_and_legacy_drive_scopes_blocked(tmp_path):
    app = workbench(tmp_path, os.getenv("AEGIS_TEST_REDIS_URL", ""))
    async with app.router.lifespan_context(app):
        h = app.state
        oauth = h.google_oauth
        oauth.settings.google_oauth_client_id = secrets.token_urlsafe()
        oauth.settings.google_oauth_client_secret = secrets.token_urlsafe()
        drive = [
            "https://www.googleapis.com/auth/drive." + x
            for x in ("file", "readonly", "metadata.readonly")
        ]
        pk = scoped_key("google")
        async with h.db.session() as db:
            db.add(
                ConnectorGrantRecord(
                    provider=pk,
                    tenant_id="default",
                    user_id="default",
                    account_email="owner@example.org",
                    granted_scopes_json=json.dumps([SCOPE_GMAIL_READ, *drive]),
                    status="CONNECTED",
                    encrypted_token_blob=oauth.vault.encrypt_json(
                        pk, {"refresh_token": secrets.token_urlsafe()}
                    ),
                )
            )
        status = await oauth.get_status()
        assert status.granted_scopes == [SCOPE_GMAIL_READ] and set(status.excluded_scopes) == set(
            drive
        )
        assert status.capabilities["gmail_read"] and not status.capabilities["gmail_write"]
        first = await oauth.start_authorization(preset="read")
        inc = await oauth.start_authorization(preset="calendar_write", incremental=True)
        for data, expected in [
            (first, set(SCOPE_PRESETS["read"])),
            (inc, set(SCOPE_PRESETS["calendar_write"]) | {SCOPE_GMAIL_READ}),
        ]:
            params = parse_qs(urlsplit(data["auth_url"]).query)
            assert params["include_granted_scopes"] == ["false"]
            assert set(params["scope"][0].split()) == expected
            owner, verifier, scopes = await oauth._take_consent(data["state"])
            assert owner == status.owner and verifier and set(scopes) == expected
            with pytest.raises(ValueError):
                await oauth._take_consent(data["state"])
        allowed, excluded = partition_scopes(
            [
                SCOPE_CAL_READ,
                SCOPE_GMAIL_COMPOSE,
                "https://www.googleapis.com/auth/userinfo.email",
                *drive,
            ],
            SCOPE_PRESETS["read"],
        )
        assert allowed == sorted([SCOPE_CAL_READ, "email"])
        assert set(excluded) == set(drive) | {SCOPE_GMAIL_COMPOSE}
        for path in (
            "drive/v3/files",
            "calendar/v3/../drive/v3/files",
            "calendar/v3/calendars/x%2Fevents/events",
        ):
            with pytest.raises(PermissionError):
                await oauth.request_google_api("GET", "https://www.googleapis.com/" + path)
        assert not oauth._access_token_cache
        assert (
            required_capability(
                "GET", "https://www.googleapis.com/calendar/v3/calendars/a%40b/events"
            )
            == "calendar_read"
        )


def test_calendar_source_selection_and_cross_calendar_merge():
    owned = {"id": "main", "primary": True, "accessRole": "owner"}
    team = {"id": "team", "selected": True, "accessRole": "reader"}
    optional = {"id": "other", "selected": False, "accessRole": "writer"}
    sources = [team, optional, owned, team, {"id": "unreadable", "accessRole": "freeBusyReader"}]
    assert _calendar_sources(sources, "visible") == [owned, team]
    assert _calendar_sources(sources, "all") == [owned, team, optional]
    assert _calendar_sources(sources, "primary") == [owned]
    with pytest.raises(ValueError):
        _calendar_sources([team], "visible")
    start = _parse_iso_dt("2026-12-23")
    end = start + timedelta(days=2)
    base = {
        "id": "primary-event",
        "iCalUID": "series",
        "start": {"date": "2026-12-23"},
        "end": {"date": "2026-12-24"},
        "transparency": "transparent",
    }
    other = {
        **base,
        "id": "secondary-event",
        "organizer": {"email": "team@example.org"},
        "transparency": "opaque",
    }
    next_day = {
        **other,
        "start": {"date": "2026-12-24"},
        "end": {"date": "2026-12-25"},
        "attendees": [{"self": True, "responseStatus": "declined"}],
    }
    zone = "Asia/Shanghai"
    items = _merge_events(
        [
            [(base, zone)],
            [
                (other, zone),
                (next_day, zone),
                ({**base, "id": "gone", "status": "cancelled"}, zone),
            ],
        ],
        "me@example.org",
        start,
        end,
    )
    assert len(items) == 2 and items[0]["busy"] and not items[1]["busy"]
    assert items[0]["external_organizer"] and items[0]["all_day"]
    assert items[1]["start"] == "2026-12-24T00:00:00+08:00"


async def test_calendar_list_and_conflicts_cover_secondary_calendar(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        start = _next_wednesday() + timedelta(days=35, hours=9)
        end = start + timedelta(minutes=30)
        async with h.db.session() as db:
            db.add(
                LocalCalendarEventRecord(
                    id=secrets.token_hex(12),
                    calendar_id="team",
                    summary="项目例会",
                    start_iso=start.isoformat(),
                    end_iso=end.isoformat(),
                )
            )
        run, turn, step = await opened(h, "查看日历并核对冲突")
        for scope in ("visible", "primary"):
            await step.execute(
                run,
                turn,
                LLMResponse(
                    tool_calls=[
                        call(
                            "calendar_list",
                            {
                                "start_date": str(start.date()),
                                "end_date": str(start.date()),
                                "calendar_scope": scope,
                            },
                        ),
                        call(
                            "calendar_check_conflicts",
                            {
                                "start_time": start.isoformat(),
                                "end_time": end.isoformat(),
                                "calendar_scope": scope,
                            },
                            deferred=True,
                        ),
                    ]
                ),
            )
            path = await run.tree.get_branch_path(run.session_id)
            events, conflict = (n["details"] for n in path[-2:])
            assert len(events["events"]) == int(scope == "visible")
            assert [e["summary"] for e in events["events"]] == (
                ["项目例会"] if scope == "visible" else []
            )
            assert conflict["has_conflict"] == (scope == "visible")
            assert events["calendar_count"] == (2 if scope == "visible" else 1)


async def test_previous_diagnostics_are_safe_to_replay_without_editing_original(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        tree = h.tree_store
        sid = (await tree.create_session())["id"]
        note = await tree.append_node(
            session_id=sid,
            parent_id=None,
            node_type="user",
            role="user",
            provenance="harness_recovery",
            content="内部纠正",
        )
        legacy = "以下为已取得的工具记录，尚无法核实完整结论。\n[email_search] 私人内容"
        answer = await tree.append_node(
            session_id=sid,
            parent_id=note["id"],
            node_type="assistant",
            role="assistant",
            content=legacy,
            provenance="assistant",
            meta={"evidence": {"status": "unverified"}},
        )
        path = await tree.get_branch_path(sid)
        assert path[0]["role"] == "system" and path[1]["content"] == UNVERIFIED_ANSWER
        assert public_payload({"delta": legacy})["delta"] == UNVERIFIED_ANSWER
        page = await h.history_pages.tree(sid, 20, view="both")
        assert "私人内容" not in json.dumps(page, ensure_ascii=False, default=str)
        assert [n["id"] for n in page["nodes"]] == [answer["id"]]
        async with h.db.session() as db:
            assert (await db.get(SessionNodeRecord, answer["id"])).content == legacy
            assert (await db.get(SessionNodeRecord, note["id"])).role == "user"


async def test_resume_uses_only_committed_receipts_and_public_owner_references(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        assert (
            h.settings.enable_local_mail_cal_sandbox
            and not (await h.google_oauth.get_status()).connected
        )
        run, turn, step = await opened(h, "把 CA1234 写入日历")
        start = _next_wednesday() + timedelta(days=7, hours=9)
        args = {
            "summary": "CA1234 私人活动 MU9999",
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
        }
        response = LLMResponse(tool_calls=[call("calendar_create_event", args, deferred=True)])
        assert await step.execute(run, turn, response) == "awaiting_approval"
        assert not await h.runtime._confirmed_actions(run)
        approval = run.approvals[0]["action_id"]
        action = await h.hitl_manager.approve_and_execute(approval)
        assert action["status"] == "SUCCEEDED"
        run.head = (await h.tree_store.get_session(run.session_id))["active_head_id"]
        resumed = TurnState(None, None, [])
        await h.runtime._open_turn(run, resumed)
        assert resumed.confirmed_actions == ["已创建日程（CA1234）"]
        assert (await h.hitl_manager.undo_action(approval))["status"] == "UNDONE"
        assert not await h.runtime._confirmed_actions(run)
