"""Cross-feature privacy guarantees at the actual PA API boundary."""

from __future__ import annotations

import secrets
from unittest.mock import AsyncMock

import pytest
import respx
from pa_model_fixture import BUDGET, add, commitments, read, script
from pa_model_fixture import detail as meeting_detail
from test_meeting_history_eval import BASE, REFERENCE, examples, send
from test_workbench_assistant import MAIN, STREAM, TURN, browser
from workbench import auth, workbench

from aegis_pa.connectors.travel_hotel import hotel_cache_key
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.memory.contracts import Filter
from aegis_pa.memory.markdown_memory import INDEX, STATE, encode_state, parse_state
from aegis_pa.tenancy import tenant_scope


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr("aegis_pa.assistant.execution._reference", lambda turn: REFERENCE)
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        browser(app) as c,
        respx.mock(assert_all_mocked=True, assert_all_called=False) as net,
    ):
        h = app.state
        c.headers.update(auth(app, "isolated"))
        h.llm_router.stream_chat = AsyncMock(side_effect=AssertionError("private data reached LLM"))
        h.embeddings.embed_with_space = AsyncMock(
            side_effect=AssertionError("unexpected embedding")
        )
        with tenant_scope(tenant_id="isolated", user_id="owner"):
            yield h, c, net
        assert h.llm_router.stream_chat.await_count > 0
        h.embeddings.embed_with_space.assert_not_awaited()


async def test_business_hotel_price_default_is_local_and_user_can_override(client):
    h, c, net = client
    script(
        h,
        *BUDGET,
        "memory",
        dict(op="confirm", unit="night"),
        "hotel",
        dict(nightly_cny=700),
        "hotel",
        *read("p1"),
        "memory",
        dict(op="forget", target="p1"),
        *read(),
    )
    cache = {
        "content": "上海酒店",
        "details": {
            "city": "上海",
            "hotels": [
                {"name": "浦东宾馆", "price_cny_est": "690元"},
                {"name": "外滩酒店", "price_cny_est": "790元"},
                {"name": "花园宾馆", "price_cny_est": "810元"},
            ],
        },
    }
    for amount in (None, 800):
        await h.redis_cp.cache_set(
            hotel_cache_key("上海", max_price_cny=amount), cache, ttl_seconds=120
        )
    result = await send(c, MAIN, "记住我以后出差酒店预算控制在 700 元以内。", 0)
    assert all(x in result for x in ("待确认", "尚未生效", "700", "每晚", "整次住宿"))
    assert not await h.journal.profiles.list()
    assert "每晚700元" in await send(c, TURN, "每晚", 1)
    q = "下周去上海出差，帮我找一家酒店"
    answer = await send(c, STREAM, q, 2)
    assert "浦东宾馆" in answer and "700" in answer and "外滩" not in answer, answer
    answer = await send(c, TURN, "这次去上海出差，帮我找一家每晚800元以内的酒店", 3)
    assert "外滩酒店" in answer and "花园" not in answer and "700" not in answer, answer
    assert "每晚700元" in await send(c, MAIN, "我的出差酒店预算是多少？", 4)
    assert "已忘掉" in await send(c, MAIN, "忘掉酒店预算", 5)
    assert "未设置" in await send(c, TURN, "我的酒店预算是多少？", 6)
    assert not net.calls


async def test_private_turns_do_not_enter_model_compression_or_topic_tools(client):
    h, c, net = client
    script(h, *add("车停在 B2 的 365 号"), *read("n1"), *commitments())
    store = DatabaseArtifactStore(h.journal.db)
    await store.put_text(INDEX, "旧文档仅供本人查看")
    await store.put_text("topics/person_old.md", "旧专题仅供本人查看")
    assert INDEX in (await c.get(BASE + "legacy")).json()["items"]
    assert "旧文档" in (await c.get(BASE + "legacy", params={"path": INDEX})).json()["content"]
    assert not h.tool_registry.get_spec("memory_read_topic")
    assert not h.tool_registry.get_spec("memory_search")
    assert "B2" in await send(c, MAIN, "记一下车停在 B2 的 365 号。", 0)
    assert "B2" in await send(c, TURN, "车停在哪儿？", 1)
    assert (await c.post(BASE + "sources/pages", json=examples()[0])).is_success
    assert "报告" in await send(c, STREAM, "刚才我答应了什么？", 2)
    sid = (await h.tree_store.get_or_create_main_session())["id"]
    assert "寄送样机" in str(await h.tree_store.get_branch_path(sid))
    path = await h.tree_store.get_context_path(sid)
    assert all(v not in str(path) for v in ("寄送样机", "测试报告", "365 号", "B2"))
    assert "旧文档" not in await h.projector.preload_profile(sid)
    assert not await store.list_keys("sessions/")
    state = parse_state(await store.get_text(STATE))
    state["review"]["expired"] = "sessions/previous.md"
    await store.put_text(STATE, encode_state(state))
    assert (await c.get(BASE + "legacy")).status_code == 409
    assert (
        await c.get(BASE + "legacy", params={"path": "topics/person_old.md"})
    ).status_code == 409
    assert not net.calls


async def test_remote_history_owner_revision_and_no_fallback(client):
    h, c, net = client
    script(h, *meeting_detail(), "meeting", dict(op="transcript", field="lines"))
    base = "https://mf.invalid/v1/history"
    secret = secrets.token_urlsafe(40)
    local = (await c.post(BASE + "sources/pages", json=examples()[0])).json()["id"]
    h.settings.meeting_history_url = base
    assert (await c.get(BASE + "meetings")).status_code == 503
    assert not net.calls
    h.settings.meeting_history_secret = secret
    scope = {"tenant_id": "isolated", "user_id": "owner"}
    record = {
        "id": "remote_7",
        "started_at": examples()[0]["started_at"],
        "revision": 3,
        "status": "ready",
        "title": "远程会议",
        "summary": "仅远程可见",
    }
    detail = {
        **scope,
        **record,
        "lines": [dict(id="a1", speaker="Other", text="重新核对。", start_ms=2300, end_ms=2600)],
        "total_lines": 1,
        "coverage": "定稿",
    }
    listing = net.get(base).respond(json={**scope, "items": [record], "total": 1})
    net.get(base + "/remote_7").respond(json=detail)
    assert "仅远程可见" in await send(c, TURN, "刚才这场会讲了什么？", 0)
    req = listing.calls.last.request
    assert (
        req.headers["X-Halliday-User-Id"] == "owner"
        and req.headers["X-Halliday-Tenant-Id"] == "isolated"
    )
    assert req.headers["authorization"] == "Bearer " + secret
    res = await c.get(BASE + "meetings/remote_7")
    assert res.json()["lines"][0]["speaker"] == "other"
    assert res.headers["Cache-Control"] == "private, no-store"
    assert (await c.get(BASE + "meetings/remote_7?revision=2")).status_code == 404
    net.get(base + "/" + local).respond(403)
    assert (await c.get(BASE + "meetings/" + local)).status_code == 404
    net.get(base + "/remote_7").respond(json={**detail, "revision": 4})
    assert "重新选择" in await send(c, TURN, "当时怎么说的？", 1)
    listing.respond(json={**scope, "user_id": "wrong", "items": [record], "total": 1})
    res = await c.get(BASE + "meetings")
    assert res.status_code in (403, 404) and "远程会议" not in res.text
    listing.respond(500)
    assert (await c.get(BASE + "meetings")).status_code == 503
    assert (await h.journal.archive.catalog(Filter()))["items"][0]["id"] == local


async def test_bound_meeting_uses_verbatim_context_without_generation(client):
    h, c, net = client
    script(h, "history", dict(quote="已决定周一发布。还没决定周二发货，只是暂定方案。"))
    cfg = h.settings
    cfg.assistant_tenant = "isolated"
    cfg.assistant_secret = secrets.token_urlsafe(32)
    cfg.assistant_meeting_url = "https://mf.invalid/live"
    cfg.assistant_meeting_read_secret = secrets.token_urlsafe(40)
    net.post(cfg.assistant_meeting_url).respond(
        json={"context": "已决定周一发布。还没决定周二发货，只是暂定方案。"}
    )
    c.headers.update(
        {
            "X-Halliday-Tenant-Id": "isolated",
            "X-Halliday-User-Id": "owner",
            "X-Halliday-Meeting-Id": "m-1",
            "Authorization": "Bearer " + cfg.assistant_secret,
        }
    )
    answer = await send(c, TURN, "这场会议决定了什么？", 0)
    assert "已决定周一发布" in answer and "还没决定" in answer
