from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import update
from workbench import auth, workbench
from pa_model_fixture import catalog_fixture

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.memory import now
from aegis_pa.db.models import MemoryItemRecord
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.memory.contracts import Item, ItemQuery, Page, Preference
from aegis_pa.memory.dream_topics import Record, render_topic
from aegis_pa.memory.dreaming import DreamingEngine
from aegis_pa.memory.markdown_memory import (
    AUDIT,
    CURRENT,
    HISTORY,
    INDEX,
    SHANGHAI,
    STATE,
    USER,
    MarkdownMemory,
    RevisionConflict,
    TopicEntry,
    digest,
    parse_index,
    parse_state,
    prefix_index,
    render_index,
    time_weight,
    validate_topic,
    validate_user,
)
from aegis_pa.memory.store import MemoryStore
from aegis_pa.tenancy import tenant_scope


def test_legacy_index_warns_once_per_owner_and_revision(caplog):
    valid = TopicEntry("topics/proj_example.md", "示例", ("测试", "回归", "目录"), "通过").line()
    legacy = f"旧版说明\n{valid}\n"
    owner = uuid4().hex
    with tenant_scope(user_id=owner):
        for _ in range(3):
            assert prefix_index(legacy) == valid + "\n"
        assert prefix_index(valid) == valid
        assert caplog.messages.count("发现非标准记忆目录，等待 Dreaming 迁移") == 1
        assert prefix_index(legacy + "修订\n") == valid + "\n"
        assert caplog.messages.count("发现非标准记忆目录，等待 Dreaming 迁移") == 2
    with tenant_scope(tenant_id="other", user_id=owner):
        assert prefix_index(legacy) == valid + "\n"
        assert caplog.messages.count("发现非标准记忆目录，等待 Dreaming 迁移") == 3
    assert "旧版说明" not in caplog.text and owner not in caplog.text


@pytest.fixture
async def h(tmp_path):
    app = workbench(tmp_path, AEGIS_PERSONAL_MEMORY_MODE="legacy")
    async with app.router.lifespan_context(app):
        catalog_fixture(app.state)
        yield app.state


def page(session, summary="", project="Aegis", *, lines=None, started=None, **extra):
    lines = lines or [("Self", "讨论个人助理的记忆检索方案。")]
    return Page(
        category="meeting_copilot",
        session_id=session,
        project=project,
        summary=summary,
        title="技术评审",
        started_at=started or now(),
        revision=extra.pop("revision", 1),
        items=[
            {
                "utterance_key": str(i),
                "speaker": speaker,
                "text": text,
                "start_ms": i * 3000,
                "end_ms": i * 3000 + 1800,
            }
            for i, (speaker, text) in enumerate(lines)
        ],
        **extra,
    )


async def user(h, sid, text, **kwargs):
    return await h.tree_store.append_node(
        session_id=sid, parent_id=None, role="user", node_type="user", content=text, **kwargs
    )


async def remember(h, sid, value, prompt, *, scoped=False):
    from pa_model_fixture import script
    if scoped:
        from aegis_pa.memory.contracts import Preference
        return await h.journal.profiles.write(Preference(fact_key="travel.hotel_budget",
            value=value,context="session:"+sid))
    script(h,dict(op="set",key="travel.hotel_budget",value=value))
    node = await user(h, sid, prompt)
    tool = h.tool_registry.get_spec("memory_remember")
    result = await tool.handler(
        {
            "category": "preference",
            "content": value,
            "fact_key": "travel.hotel_budget",
            "_source_session_id": sid,
            "_source_node_id": node["id"],
        }
    )
    assert result.ok, result.content
    if result.details["status"]=="candidate":
        return await h.journal.profiles.confirm(result.details["id"])
    return result.details


async def projection(h, sid):
    await h.projector.preload_profile(sid)
    tail = await h.projector.profile_provider(sid, "我的酒店预算")
    assert len(tail.encode()) <= 200
    messages, stats = h.projector.project(
        session_id=sid,
        branch_nodes=[{"role": "user", "content": "我的酒店预算"}],
        tools_schema=[],
        dynamic_plan=tail,
    )
    return stats.static_prefix_hash, messages[0]["content"], tail


def test_limits_and_bijection():
    validate_user("中" * 600)
    validate_user("中" * 1024)
    validate_user("x" * 2500)
    with pytest.raises(ValueError, match="1000 token"):
        validate_user("x" * 2501)
    validate_user("x\n" * 100)
    for text in ("a " * 1001, "x\n" * 101, "中" * 1025):
        with pytest.raises(ValueError):
            validate_user(text)
    entries = [
        TopicEntry(f"topics/proj_p{i}.md", f"项目{i}", ("排期", "压测", "上线"), "审核中")
        for i in range(201)
    ]
    paths = [e.path for e in entries]
    assert len(parse_index(render_index(entries[:200], paths[:200]))) == 200
    for group, active in ((entries, paths), (entries[:1], paths), (entries[:1] * 2, paths[:1])):
        with pytest.raises(ValueError):
            render_index(group, active)
    with pytest.raises(ValueError):
        parse_index(entries[0].line() + "x" * 100)
    for body in ("- a\n" * 300, "中" * 4097):
        with pytest.raises(ValueError):
            validate_topic(f"# 标题\n{CURRENT}\n{body}\n{HISTORY}")


async def test_prefix_and_explicit_scope(h):
    store = h.artifact_store
    await store.put_text("AGENTS.md", "简明回答")
    sid = (await h.tree_store.create_session())["id"]
    initial = await projection(h, sid)
    for value in ("700", "800"):
        entry = await remember(h, sid, value, f"请记住我的酒店预算为{value}")
        assert entry["context"] == "default"
        assert await projection(h, sid) == initial
    await h.dreaming.run_consolidation()
    first = await projection(h, sid)
    assert first[0] != initial[0] and "800" in first[1] and "700" not in first[1]
    before = {key: digest(await store.get_text(key)) for key in (USER, INDEX)}
    await remember(h, sid, "1200", "请记住我的酒店预算改为1200")
    assert before == {key: digest(await store.get_text(key)) for key in (USER, INDEX)}
    assert await projection(h, sid) == first
    await h.dreaming.run_consolidation()
    changed = await projection(h, sid)
    assert "1200" in changed[1] and "800" not in changed[1]
    assert "800 -> 1200" in await store.get_text(AUDIT)
    settled = {key: digest(await store.get_text(key)) for key in (USER, INDEX)}
    for cue in ("这次", "本次", "这趟", "仅限这次"):
        entry = await remember(h, sid, "1500", f"记住，{cue}酒店预算1500",scoped=True)
        assert entry["context"] == f"session:{sid}"
        assert (await projection(h, sid))[:2] == changed[:2]
        assert settled == {key: digest(await store.get_text(key)) for key in (USER, INDEX)}
    await h.dreaming.run_consolidation()
    after = await projection(h, sid)
    assert after[:2] == changed[:2] and "1500" in after[2]
    assert not (await projection(h, "another"))[2]
    assert "1500" not in await store.get_text(USER)
    assert not await store.get_text(INDEX)


async def test_speaker_taint_echo_and_ownership(h):
    sid = (await h.tree_store.create_session())["id"]
    for text, flags in [
        ("我常驻深圳", {"tainted": True}),
        ("我常驻南京", {"provenance": "public_web"}),
        ("我常驻广州", {"provenance": "untrusted_email"}),
        ("[Memory Recall] 我常驻杭州", {}),
        ("[USER.md] 我常驻成都", {}),
    ]:
        node = await user(h, sid, text, **flags)
        result = await h.tool_registry.get_spec("memory_remember").handler(
            {
                "content": text,
                "fact_key": "user.city",
                "_source_session_id": sid,
                "_source_node_id": node["id"],
            }
        )
        assert not result.ok
    owner = await user(h, sid, "我常驻北京")
    await h.tree_store.append_node(
        session_id=sid,
        parent_id=owner["id"],
        node_type="tool_result",
        role="tool",
        content="网页",
        provenance="public_web",
        tainted=True,
    )
    for session, value in ((sid, "上海"), ("wrong", "北京")):
        result = await h.tool_registry.get_spec("memory_remember").handler(
            {
                "content": value,
                "fact_key": "user.city",
                "_source_session_id": session,
                "_source_node_id": owner["id"],
            }
        )
        assert not result.ok
    await h.journal.archive.ingest(
        page(
            "mixed",
            "其他人说酒店预算是8888",
            lines=[("Other", "我出差的酒店预算是8888"), ("Self", "我喜欢无烟房")],
        )
    )
    await h.journal.profiles.write(Preference(fact_key="user.city", value="香港"), candidate=True)
    result = await h.dreaming.run_consolidation(lookback_nodes=2)
    assert (
        result["blocked_tainted"] and result["blocked_recall_echo"]
    )
    assert "无烟房" not in await h.artifact_store.get_text(USER)
    from pa_model_fixture import legacy_meeting
    assert not await h.journal.profiles.list(history=True,key="travel.room_pref")
    await legacy_meeting(h,"travel.room_pref","我喜欢无烟房")
    candidate, = await h.journal.profiles.list(history=True, key="travel.room_pref")
    assert candidate["status"] == "candidate" and candidate["evidence_id"]
    await h.journal.profiles.confirm(candidate["id"])
    await h.dreaming.run_consolidation()
    for _ in range(2):
        profile = await h.artifact_store.get_text(USER)
        assert "无烟房" in profile
        assert not any(
            x in profile for x in ("8888", "深圳", "南京", "广州", "杭州", "成都", "北京", "香港")
        )
        repeated = await h.dreaming.run_consolidation()
        assert not repeated["scanned_nodes"] and not repeated["scanned_sessions"]


async def test_ingest_revise_revoke_and_chat_closure(h):
    catalog_fixture(h,[{}],[{}])
    archive = h.journal.archive
    store = h.artifact_store
    stamp = now()
    key = f"sessions/{stamp.astimezone(SHANGHAI).date()}_work.md"
    await archive.ingest(page("work", started=stamp, final=False))
    assert await store.get_text(key) is None
    last = page(
        "work",
        "决定部署新版本",
        started=stamp,
        page=1,
        to_do=["检查索引"],
        open_items=["待确认窗口"],
    )
    last.items[0].start_ms = 5000
    last.items[0].end_ms = 7000
    record = await archive.ingest(last)
    assert (await archive.ingest(last))["replay"]
    doc = await store.get_text(key)
    assert all(x in doc for x in ("决定部署新版本", "检查索引", "待确认窗口", record["id"]))
    assert last.items[0].text not in doc
    await h.dreaming.run_consolidation()
    await archive.ingest(page("work", "决定分批发布", started=stamp, revision=2))
    assert "决定部署新版本" not in await store.get_text(key)
    assert (await h.dreaming.run_consolidation())["scanned_sessions"] == 1
    assert "决定分批发布" in await store.get_text("topics/proj_aegis.md")
    await archive.revoke(record["id"])
    assert await store.get_text(key) is None
    assert record["id"] in parse_state(await store.get_text(STATE))["review"]
    await h.dreaming.run_consolidation()
    assert not await store.get_text("topics/proj_aegis.md")
    sid = (await h.tree_store.create_session("新会话"))["id"]
    await h.tree_store.append_exchange(sid, "现在要做什么", "待办同步", details={"to_do": ["复盘"]})
    (path,) = await store.list_keys("sessions/")
    assert "复盘" in await store.get_text(path)


async def test_shanghai_schedule_and_no_resurrection(h):
    # UTC 周日 16 时对应上海周一，在周边界验证日期。
    today = now().astimezone(SHANGHAI).date()
    monday = today - timedelta(days=today.weekday())
    start = datetime.combine(monday, datetime.min.time(), tzinfo=SHANGHAI).astimezone(UTC)
    archive = h.journal.archive
    catalog_fixture(h,[dict(key="上线排期",text=f"决定{monday+timedelta(days=4)}上线")],
        [dict(key="上线排期",text=f"上线改为{monday+timedelta(days=8)}")])
    await archive.ingest(page("a1", "正式决定本周五上线", started=start))
    await h.dreaming.run_consolidation()
    latest = await archive.ingest(
        page("a2", "上线排期改为下周二", started=start + timedelta(hours=3))
    )
    await h.dreaming.run_consolidation()
    path = "topics/proj_aegis.md"
    doc = await h.artifact_store.get_text(path)
    current, history = doc.split(HISTORY)
    assert "[active |" in current and str(monday + timedelta(days=8)) in current
    assert (
        "[superseded |" in history
        and " -> " in history
        and str(monday + timedelta(days=4)) in history
    )
    assert "本周五" not in doc and "下周二" not in doc
    assert parse_index(await h.artifact_store.get_text(INDEX), [path])[path].title == "Aegis"
    await archive.revoke(latest["id"])
    assert not (await h.tool_registry.get_spec("memory_read_topic").handler({"path": path})).ok
    assert "proj_aegis" not in await h.projector.preload_profile("pending-review")
    await h.dreaming.run_consolidation()
    assert "[active |" not in await h.artifact_store.get_text(path)


async def test_promotion_gates_and_confirmations(h):
    catalog_fixture(h,[dict(publish=False)],[dict(publish=False),{}])
    a = h.journal.archive
    store = h.artifact_store
    await a.ingest(page("s1", "提及同步问题；讨论重试"))
    await h.dreaming.run_consolidation()
    assert not await store.list_keys("topics/")
    await a.ingest(page("s2", "讨论同步问题"))
    await a.ingest(page("s3", "明天交付", project="Blue"))
    candidate = await h.journal.items.write(
        Item(project="Cloud", item_key="database", kind="decision", value="采用 PostgreSQL"),
        candidate=True,
    )
    await h.dreaming.run_consolidation()
    paths = await store.list_keys("topics/")
    assert set(paths) == {"topics/proj_aegis.md", "topics/proj_blue.md"}
    assert len(parse_index(await store.get_text(INDEX), paths)) == 2
    await h.journal.items.confirm(candidate["id"])
    await h.dreaming.run_consolidation()
    assert "采用 PostgreSQL" in await store.get_text("topics/proj_cloud.md")


async def test_split_archive_and_recall(h):
    store = h.artifact_store
    today = now().astimezone(SHANGHAI).date()
    old = today - timedelta(days=91)
    archived = [
        Record(old, f"已失效{i}", "old", status)
        for i, status in enumerate(("done", "superseded", "cancelled"))
    ]
    hot = [
        Record(today, f"{direction}{i}：检查索引和数据隔离", "work")
        for direction in ("memory", "sandbox")
        for i in range(160)
    ]
    await store.put_text("topics/proj_big.md", render_topic("平台", archived + hot))
    for label in ("cold", "recalled"):
        await store.put_text(
            f"topics/proj_{label}.md", render_topic(label, [Record(old, label, "src")])
        )
    read = h.tool_registry.get_spec("memory_read_topic")
    assert (await read.handler({"path": "topics/proj_recalled.md"})).ok
    for _ in range(2):
        await h.dreaming.run_consolidation()
        paths = await store.list_keys("topics/")
        assert "topics/proj_recalled.md" in paths
        assert "topics/proj_cold.md" not in paths and "topics/proj_big.md" not in paths
        assert set(parse_index(await store.get_text(INDEX), paths)) == set(paths)
        for direction in ("memory", "sandbox"):
            parts = [path for path in paths if path.startswith(f"topics/proj_big_{direction}")]
            assert parts and all("_" not in path.split(direction)[-1] for path in parts)
            lines = []
            for path in parts:
                doc = await store.get_text(path)
                validate_topic(doc)
                lines.extend(line for line in doc.splitlines() if line.startswith("- ["))
            assert sorted(lines) == sorted(r.line() for r in hot if r.text.startswith(direction))
    archive = await store.list_keys("archive/")
    assert len(archive) == 2 and all(
        x.endswith(f"{old.year}Q{(old.month - 1) // 3 + 1}.md") for x in archive
    )
    contents = "\n".join([await store.get_text(path) for path in archive])
    assert all(row.text in contents for row in archived)
    assert "cold" in contents
    assert "归档" in await store.get_text(AUDIT)
    assert "分裂" in await store.get_text(AUDIT)
    assert (await read.handler({"path": archive[0]})).ok


async def test_tool_paging_and_tenant_isolation(h):
    catalog_fixture(h,[{}])
    store = h.artifact_store
    read = h.tool_registry.get_spec("memory_read_topic")
    search = h.tool_registry.get_spec("memory_search")
    assert read.risk_level == "R0"
    path = "topics/proj_aegis.md"
    with tenant_scope(tenant_id="one", user_id="alice"):
        await h.journal.archive.ingest(
            page("topic", "决定明天上线", lines=[("Self", "项目编号 AB-7728")])
        )
        await h.dreaming.run_consolidation()
        for bad in (
            "../USER.md",
            "/etc/passwd",
            "sessions/xxx.md",
            "topics/../USER.md",
            "topics/a\\b.md",
            "topics/private.json",
            "topics/ok\x00.md",
            "//topics/proj_aegis.md",
        ):
            assert not (await read.handler({"path": bad})).ok
        for bad_args in ({"start_line": 0}, {"limit": 201}, {"limit": 0}, {"headings_only": 1}):
            assert not (await read.handler(dict(path=path, **bad_args))).ok
        headings = await read.handler({"path": path, "headings_only": True})
        assert [r["text"] for r in headings.details["lines"]] == ["# Aegis", CURRENT, HISTORY]
        chunk = await read.handler({"path": path, "start_line": 3, "limit": 1})
        assert chunk.details["lines"] == [{"line": 3, "text": CURRENT}]
        assert path in parse_state(await store.get_text(STATE))["last_recalled_at"]
        hit = await search.handler({"query": "AB-7728"})
        assert "AB-7728" in hit.content and hit.details["items"][0]["source_id"]
    for tenant, account in (("two", "alice"), ("one", "bob")):
        with tenant_scope(tenant_id=tenant, user_id=account):
            assert not (await read.handler({"path": path})).ok
            assert not (await search.handler({"query": "AB-7728"})).details["items"]


async def test_decay_refresh_and_due_priority(h):
    stamp = now()
    past = stamp - timedelta(days=60)
    assert time_weight("L1_PROFILE", past, now=stamp) == 1
    for kind in ("commitment", "open_item"):
        assert time_weight(kind, past, now=stamp) == 1
        assert time_weight(kind, past, now=stamp, due_at=stamp + timedelta(hours=72)) == 1.2
        assert time_weight(kind, past, now=stamp, due_at=stamp, status="completed") < 1
    items = h.journal.items
    for key, hours in (("urgent", 60), ("later", 120)):
        await items.write(
            Item(item_key=key, kind="commitment", value=key, due_at=stamp + timedelta(hours=hours))
        )
    opened = (await items.query(ItemQuery(mode="open")))["items"]
    assert [e["time_decay"] for e in opened] == [1.2, 1.0]
    await items.write(Item(item_key="urgent", kind="completed", value="已处理"))
    assert (await items.query(ItemQuery(mode="open")))["total"] == 1
    fact = await h.memory_store.write_memory(content="复盘字幕延迟", layer="L2_DAILY")
    async with h.db.session() as db:
        await db.execute(
            update(MemoryItemRecord)
            .filter_by(tenant_id="default", user_id="default", id=fact["id"])
            .values(updated_at=past)
        )
    for weight in (0.35, 1.0):
        hits = await h.memory_store.hybrid_search("字幕延迟")
        assert hits[0]["time_decay"] == weight
    assert fact["id"] in parse_state(await h.artifact_store.get_text(STATE))["last_recalled_at"]


async def test_manual_entry_legacy_compatibility_and_audit(tmp_path, caplog):
    app = workbench(tmp_path, AEGIS_PERSONAL_MEMORY_MODE="legacy")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/memory/",
            headers=auth(app, "travel"),
        ) as client,
    ):
        h = app.state
        assert not h.settings.dreaming_enabled and h.settings.dreaming_interval_seconds == 86400
        with tenant_scope(tenant_id="travel", user_id="owner"):
            old = (
                "手写笔记\n<!-- AEGIS_DREAMING_L1_START -->\n旧偏好 9000\n"
                "<!-- AEGIS_DREAMING_L1_END -->"
            )
            await h.artifact_store.put_text(INDEX, old)
            assert "9000" not in await h.projector.preload_profile("migrate")
            assert "发现非标准记忆目录" not in caplog.text
        assert (await client.post("dream")).json()["summary"]["status"] == "ok"
        audit = (await client.get("dreams")).json()["dreams_md"]
        assert "迁移旧版" in audit
        assert not (await client.get("dreams", headers=auth(app, "unrelated"))).json()["dreams_md"]
        with tenant_scope(tenant_id="travel", user_id="owner"):
            assert not await h.artifact_store.get_text(INDEX)
            (archived,) = await h.artifact_store.list_keys("archive/legacy_")
            assert "手写笔记" in await h.artifact_store.get_text(archived)


async def test_conflict_rolls_back_entire_batch_and_rejects_stale_delete(h):
    store = h.memory_store.artifacts
    memory = MarkdownMemory(store)
    await memory.write(USER, "原版", None)
    await memory.write(USER, "新版", "原版")
    with pytest.raises(RevisionConflict):
        async with h.db.session() as db:
            txn = MarkdownMemory(store.bind(db))
            await txn.write(AUDIT, "不应提交", None)
            await txn.write(USER, None, "原版")
    assert await store.get_text(USER) == "新版"
    assert await store.get_text(AUDIT) is None
    await memory.write(USER, None, "新版")
    with pytest.raises(RevisionConflict):
        await memory.write(USER, "错误重建", "新版")


async def test_periodic_scope_and_concurrent_lanes(h):
    for account, city in (("alice", "南京"), ("bob", "上海")):
        with tenant_scope(tenant_id="acme", user_id=account):
            await h.journal.profiles.write(Preference(fact_key="user.city", value=city))
    await h.dreaming.run_due(86400)
    for account, city in (("alice", "南京"), ("bob", "上海")):
        with tenant_scope(tenant_id="acme", user_id=account):
            assert (await h.artifact_store.get_text(USER)).strip() == f"- `user.city` {city}"
            assert (await h.dreaming.run_consolidation(interval=86400))["status"] == "not_due"
    with tenant_scope(tenant_id="acme", user_id="alice"):
        calls = await asyncio.gather(*(h.dreaming.run_consolidation(interval=1) for _ in range(2)))
        assert sum(r["status"] == "ok" for r in calls) <= 1
        assert all(r["status"] in ("not_due", "busy", "ok") for r in calls)


async def test_postgres_shared_lease_and_atomic_commit(h, tmp_path):
    url = os.getenv("AEGIS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Requires isolated PostgreSQL with pgvector")
    db = DatabaseManager(url, personal_memory_mode="legacy")
    try:
        await db.init_schema()
        with tenant_scope(tenant_id=uuid4().hex, user_id="writer"):
            store = MemoryStore(db=db, workspace_dir=tmp_path, embeddings=h.embeddings)
            peer = DatabaseArtifactStore(db)
            engine = DreamingEngine(
                db=db, memory_store=store, projector=h.projector, workspace_dir=tmp_path
            )
            await store.profile_service.write(Preference(fact_key="user.city", value="南京"))
            first, second = await asyncio.gather(
                *(engine.run_consolidation(interval=86400) for _ in range(2))
            )
            assert sorted([first["status"], second["status"]]) in (
                ["busy", "ok"],
                ["not_due", "ok"],
            )
            assert "南京" in await peer.get_text(USER)
            assert await peer.get_text(AUDIT)
            assert parse_state(await peer.get_text(STATE))["last_run_at"]
            with tenant_scope(user_id="reader"):
                assert await peer.get_text(USER) is None
    finally:
        await db.close()


async def test_explicit_fact_and_rolling_summary(h):
    catalog_fixture(h,[dict(kind="person",name="张总")])
    sid = (await h.tree_store.create_session())["id"]
    node = await user(h, sid, "请记住客户张总需要报价单")
    from pa_model_fixture import script
    script(h,dict(op="add",value="客户张总需要报价单",key="quote"))
    saved = await h.tool_registry.get_spec("memory_remember").handler(
        {
            "content": "客户张总需要报价单",
            "category": "fact",
            "fact_key": "quote",
            "_source_node_id": node["id"],
            "_source_session_id": sid,
        }
    )
    assert saved.ok
    store = h.artifact_store
    today = now().astimezone(SHANGHAI).date()
    updates = [
        Record(today, f"排期：第{i}次调整", "same-source", "superseded", today) for i in range(310)
    ]
    path = "topics/proj_dates.md"
    await store.put_text(
        path, render_topic("排期", [*updates, Record(today, "排期：最终确认", "meeting")])
    )
    await h.dreaming.run_consolidation()
    assert "报价单" in await store.get_text("topics/person_张总.md")
    doc = await store.get_text(path)
    validate_topic(doc)
    assert "累计310次" in doc and "最终确认" in doc and "第0次" in doc
    assert "摘要压缩" in await store.get_text(AUDIT)


async def test_time_order_beats_filename_and_revision_order(h):
    catalog_fixture(h,[dict(key="上线排期"),dict(key="上线排期")])
    stamp = now() - timedelta(hours=1)
    for session, summary, minutes in (("a", "排期改为下周二", 30), ("z", "决定本周五上线", 0)):
        await h.journal.archive.ingest(
            page(session, summary, started=stamp + timedelta(minutes=minutes))
        )
    await h.dreaming.run_consolidation()
    current, history = (await h.artifact_store.get_text("topics/proj_aegis.md")).split(HISTORY)
    assert "改为" in current and "本周五" not in current and "决定" in history


async def test_meeting_recall_only_refreshes_final_hits(h):
    from aegis_pa.db.memory import Segment
    from aegis_pa.memory.contracts import Query

    for i in range(2):
        await h.journal.archive.ingest(page(f"raw{i}", lines=[("Self", "需要确认单号 XY-7538")]))
    async with h.db.session() as sess:
        await sess.execute(
            update(Segment).where(*Segment.scope()).values(created_at=now() - timedelta(days=60))
        )
    query = Query(query="XY-7538", k=1)
    hit = (await h.journal.retrieval.search(query))["hits"][0]
    assert hit["time_decay"] == 0.35
    meta = parse_state(await h.artifact_store.get_text(STATE))
    assert set(meta["last_recalled_at"]) == {hit["id"], hit["source_id"]}
    hot = (await h.journal.retrieval.search(query))["hits"][0]
    assert hot["id"] == hit["id"] and hot["time_decay"] == 1.0
    await h.journal.archive.revoke(hit["source_id"])
    remaining = (await h.journal.retrieval.search(query))["hits"][0]
    assert remaining["id"] != hit["id"] and remaining["time_decay"] == 0.35


async def test_same_session_id_in_two_categories(h):
    store = h.artifact_store
    first = page("shared", "决定上线")
    second = first.model_copy(update={"category": "note", "summary": "整理文档"})
    one = await h.journal.archive.ingest(first)
    two = await h.journal.archive.ingest(second)
    assert len(await store.list_keys("sessions/")) == 2
    await h.journal.archive.revoke(one["id"])
    (remaining,) = await store.list_keys("sessions/")
    assert two["id"] in await store.get_text(remaining)
    await h.journal.archive.revoke(two["id"])
    assert not await store.list_keys("sessions/")


async def test_conflict_after_light_keeps_cursor_and_recent_read(h):
    catalog_fixture(h,[{}],[{}])
    from aegis_pa.memory.dreaming import LEASE, Batch

    engine = h.dreaming
    store = engine.artifacts
    await h.journal.archive.ingest(page("conflict", "决定明天发布"))
    await engine.run_consolidation()
    before = await store.get_text(AUDIT)
    raw = await store.get_text(STATE)
    await h.journal.archive.ingest(page("second", "上线改到下周二"))
    lease = await engine._lease()
    assert lease
    try:
        batch = Batch(now(), parse_state(raw))
        batch.docs[STATE] = raw
        await engine._light(batch, 120)
        read = h.tool_registry.get_spec("memory_read_topic")
        path = "topics/proj_aegis.md"
        assert (await read.handler({"path": path})).ok
        with pytest.raises(RevisionConflict):
            await engine._deep(batch, lease)
        assert before == await store.get_text(AUDIT)
        state = parse_state(await store.get_text(STATE))
        assert state["cursor"] == parse_state(raw)["cursor"]
        assert path in state["last_recalled_at"]
        assert "改到" not in await store.get_text(path)
    finally:
        await store.delete_key(LEASE, expected_sha256=lease)
    assert (await engine.run_consolidation())["scanned_sessions"] == 1
    assert "改到" in await store.get_text(path)


async def test_explicit_value_scrubbed_and_scoped_source(h):
    sid = (await h.tree_store.create_session())["id"]
    content = "报销卡号 4111111111111111"
    node = await user(h, sid, "请记住" + content)
    from pa_model_fixture import script
    script(h,dict(op="set",key="travel.reimbursement",value="报销卡号 [REDACTED:BANK_CARD]"))
    spec = h.tool_registry.get_spec("memory_remember")
    result = await spec.handler(
        {
            "content": content,
            "fact_key": "travel.reimbursement",
            "_source_session_id": sid,
            "_source_node_id": node["id"],
        }
    )
    assert result.ok and "REDACTED" in result.details["value"]
    assert result.details["source_node"] == node["id"]
    await h.dreaming.run_consolidation()
    for key in (USER, INDEX, AUDIT):
        assert "4111111111111111" not in await h.artifact_store.get_text(key)


async def test_late_taint_and_candidate_cannot_restore_profile(h):
    sid = (await h.tree_store.create_session())["id"]
    origin = await user(h, sid, "我常驻北京")
    from pa_model_fixture import script
    h.dreaming.llm_router=h.llm_router
    script(h,[dict(fact_key="user.city",content="我常驻北京",node_index=1)])
    await h.dreaming.run_consolidation(use_llm_extractor=True)
    candidate, = await h.journal.profiles.list(history=True, key="user.city")
    assert candidate["status"] == "candidate"
    assert "北京" not in await h.artifact_store.get_text(USER)
    await h.journal.profiles.confirm(candidate["id"])
    await h.dreaming.run_consolidation()
    assert "北京" in await h.artifact_store.get_text(USER)
    await h.tree_store.append_node(
        session_id=sid,
        parent_id=origin["id"],
        node_type="tool_result",
        role="tool",
        content="外部邮件",
        provenance="untrusted_email",
        tainted=True,
    )
    for _ in range(2):
        await h.dreaming.run_consolidation()
        assert "北京" not in await h.artifact_store.get_text(USER)


async def test_managed_workspace_rejects_non_index_and_stale_overflow(tmp_path):
    app = workbench(tmp_path, AEGIS_PERSONAL_MEMORY_MODE="legacy")
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/",
            headers=auth(app, "managed"),
        ) as c,
    ):
        h = app.state
        catalog_fixture(h,[{}])
        with tenant_scope(tenant_id="managed", user_id="owner"):
            await h.journal.archive.ingest(page("new", "明天交付"))
        assert (await c.post("memory/dream")).is_success
        old = (await c.get("workspace/memory")).json()["memory_md"]
        assert "proj_aegis" in old
        assert (await c.put("workspace/memory", json={"content": "手写偏好"})).status_code == 422
        assert (await c.put("workspace/memory", json={"content": old})).is_success
        assert (await c.get("workspace/memory")).json()["memory_md"] == old
