from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from workbench import auth, workbench

from aegis_pa.api.auth import create_tenant_token
from aegis_pa.db.engine import TENANT_SCOPED_TABLES
from aegis_pa.db.memory import Note
from aegis_pa.memory.notes import CreateNote, Notes
from aegis_pa.tenancy import tenant_scope


@pytest.fixture
async def app_client(tmp_path):
    app = workbench(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://local/api/memory/",
            headers=auth(app, "alpha"),
        ) as c,
    ):
        yield app, c


async def test_personal_note_lifecycle_and_scoping(app_client):
    app, c = app_client
    assert "pa_personal_notes" in TENANT_SCOPED_TABLES
    original = "备用钥匙在鞋柜第二层。"
    draft = {"title": "钥匙位置", "content": original, "tags": ["家里", "备用"], "origin": "app-01"}
    a = await c.post("notes", json=draft)
    assert a.status_code == 200, a.text
    note = a.json()
    path = f"notes/{note['id']}"
    assert note["status"] == "active" and note["version"] == 1
    assert (await c.post("notes", json=draft)).json()["id"] == note["id"]
    assert (await c.post("notes", json=dict(draft, content="另一条"))).status_code == 409
    token = create_tenant_token(
        app.state.settings.aegis_session_secret, tenant_id="alpha", user_id="bob"
    )
    for headers in [auth(app, "beta"), {"Authorization": f"Bearer {token}"}]:
        assert (await c.get("notes", headers=headers)).json()["total"] == 0
        assert (await c.get(path, headers=headers)).status_code == 404
        assert (
            await c.patch(path, json={"version": 1, "title": "换名"}, headers=headers)
        ).status_code == 404
        assert (await c.delete(path, headers=headers)).status_code == 404
    for word in ["家里", "鞋柜", "钥匙位置", "备用 钥匙"]:
        assert (await c.get("notes", params={"q": word})).json()["total"] == 1
    for word in ["%", "_", "陌生"]:
        assert not (await c.get("notes", params={"q": word})).json()["items"]
    assert (await c.get("notes", params={"category": "parking"})).json()["total"] == 0
    assert (await c.get("notes", params={"end": "2020-01-01T00:00:00Z"})).json()["total"] == 0
    changed = await c.patch(path, json={"content": "备用钥匙移到书桌里。", "version": 1})
    assert changed.json()["version"] == 2 and changed.json()["original"] == original
    assert (await c.get("notes?q=鞋柜")).json()["total"] == 0
    assert (await c.get("notes?q=书桌")).json()["total"] == 1
    assert (await c.patch(path, json={"version": 1, "title": "过时修改"})).status_code == 409
    assert (await c.patch(path, json={"version": 2, "status": "archived"})).json()[
        "status"
    ] == "archived"
    assert (await c.get("notes")).json()["total"] == 0
    assert (await c.get("notes?status=all")).json()["total"] == 1
    assert (await c.delete(path)).status_code == 200
    assert (await c.get(path)).status_code == 404
    assert (await c.post("notes", json=draft)).status_code == 409
    assert (await c.get("notes?status=all")).json()["total"] == 0


async def test_note_expiry_and_guardrails(app_client):
    _app, c = app_client
    for bad in [
        {"content": " "},
        {"content": "不要接收这种内容", "title": "a" * 161},
        {"content": "测试", "tags": ["a" + chr(0)]},
        {"content": "测试", "user_id": "bob"},
        {"content": "测试", "expires_at": "2030-01-01T00:00:00"},
    ]:
        assert (await c.post("notes", json=bad)).status_code == 422
    expired = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    note = (await c.post("notes", json={"content": "停车场B2", "expires_at": expired})).json()
    assert note["status"] == "expired"
    assert (await c.get("notes")).json()["total"] == 0
    assert (await c.get("notes?status=expired")).json()["total"] == 1
    path = "notes/" + note["id"]
    assert (await c.patch(path, json={"version": 1, "content": "x" * 8001})).status_code == 422
    assert (await c.patch(path, json={"version": 1, "expires_at": None})).json()[
        "status"
    ] == "active"


async def test_bookmark_requires_original_authorization_and_does_not_copy(app_client):
    app, c = app_client
    p = {
        "session_id": "opaque-reference",
        "started_at": "2026-11-03T10:00:00+08:00",
        "revision": 1,
        "page": 0,
        "title": "私密会谈",
        "items": [{"utterance_key": "a", "start_ms": 1, "end_ms": 1000, "text": "仅存会议原文。"}],
    }
    source = (await c.post("sources/pages", json=p)).json()["id"]
    payload = {"source_id": source}
    assert (await c.post("notes", headers=auth(app, "beta"), json=payload)).status_code == 404
    assert (await c.post("notes", json={**payload, "content": "不许复制"})).status_code == 422
    ref = await c.post("notes", json=payload)
    path = "notes/" + ref.json()["id"]
    assert ref.json()["source_id"] == source
    assert "仅存会议原文" not in ref.text
    assert (await c.post("notes", json=payload)).json()["id"] == ref.json()["id"]
    assert (await c.get("notes?q=私密会谈")).json()["total"] == 1
    with tenant_scope(tenant_id="alpha", user_id="owner"):
        async with app.state.db.session() as db:
            note = await db.scalar(select(Note).where(*Note.scope()))
            assert note.source_id == source and not note.content and not note.original
            assert "私密" not in note.title
    assert (await c.delete("sources/" + source)).status_code == 200
    unavailable = (await c.get(path)).json()
    assert unavailable["source_id"] is None and "不可" in unavailable["title"]
    assert (await c.get("notes?q=私密会谈")).json()["total"] == 0
    assert (await c.post("notes", json=payload)).status_code == 404


async def test_voice_notes_are_model_selected_and_private(app_client, monkeypatch):
    from aegis_pa.assistant.direct_memory import Action, manage

    app, c = app_client
    response = iter(
        [
            Action(op="add", title="駐車場", value="地下2階 365番"),
            Action(op="read", targets=["n1"]),
            Action(op="read"),
        ]
    )

    async def decide(*args, **kwargs):
        return next(response)

    monkeypatch.setattr("aegis_pa.assistant.direct_memory.decide_json", decide)
    with tenant_scope(tenant_id="alpha", user_id="owner"):
        tree = app.state.tree_store
        sid = (await tree.create_session(session_kind="chat"))["id"]
        utterance = "ここを覚えて。地下2階 365番"
        node = await tree.append_node(
            session_id=sid,
            parent_id=None,
            role="user",
            node_type="user",
            provenance="owner_direct",
            content=utterance,
        )
        answer, *_ = await manage(
            app.state.journal, utterance, node_id=node["id"], capability="memory"
        )
        assert "365" in answer
        assert "365" in (await manage(app.state.journal, "Where did I park?"))[0]
    with tenant_scope(tenant_id="alpha", user_id="other"):
        assert "365" not in (await manage(app.state.journal, "Where did I park?"))[0]


async def test_decision_bookmark_references_one_revision_no_copy(app_client):

    app, c = app_client
    p = {
        "session_id": "decisions",
        "started_at": "2026-11-03T10:00:00+08:00",
        "revision": 1,
        "page": 0,
        "title": "产品评审",
        "decisions": ["新项目延期一周", "下次改成线上评审"],
        "items": [
            {"utterance_key": "a", "start_ms": 1, "end_ms": 1000, "text": "下次改成线上评审"}
        ],
    }
    source = (await c.post("sources/pages", json=p)).json()["id"]

    async def save(index, origin):
        try:
            await Notes(app.state.db, journal=app.state.journal).create(
                CreateNote(source_id=source, source_revision=1, decision_index=index)
            )
        except KeyError:
            return "未收藏"
        return "已收藏"

    with tenant_scope(tenant_id="alpha", user_id="other"):
        assert "未收藏" in await save(1, "cross")
    with tenant_scope(tenant_id="alpha", user_id="owner"):
        assert "未收藏" in await save(9, "unknown")
        assert "已收藏" in await save(1, "first")
        assert "已收藏" in await save(1, "again")
        async with app.state.db.session() as db:
            note = (await db.scalars(select(Note).where(*Note.scope()))).one()
            assert note.original == note.content == "" and note.decision_index == 1
            assert "线上" not in note.search_terms
    listed = (await c.get("notes")).json()["items"]
    assert len(listed) == 1 and "产品评审" in listed[0]["title"] and not listed[0]["content"]
    key = "notes/" + listed[0]["id"]
    request = {"source_id": source, "source_revision": 1, "decision_index": 1}
    assert (await c.post("notes", json=request)).json()["id"] == listed[0]["id"]
    assert (await c.post("notes", json={**request, "decision_index": 3})).status_code == 404
    detail = await c.get(key)
    assert detail.json()["content"] == p["decisions"][1]
    assert "no-store" in detail.headers["cache-control"]

    async def recall():
        with tenant_scope(tenant_id="alpha", user_id="owner"):
            result = await Notes(app.state.db, journal=app.state.journal).get(listed[0]["id"])
            return result["title"] + result["content"]

    answer = await recall()
    assert "产品评审" in answer and "下次改成线上评审" in answer and "延期" not in answer
    p.update(revision=2, decisions=["一项修改", "另一项修改"])
    assert (await c.post("sources/pages", json=p)).is_success
    assert (await c.post("notes", json=request)).status_code == 404
    current = (await c.get(key)).json()
    assert not current["source_id"] and not current["content"] and "不可" in current["title"]
    assert "不可" in (await c.get("notes")).json()["items"][0]["title"]
    assert "不可" in await recall()
