"""A model choice never grants the authorization checked by the PA."""

from __future__ import annotations

import pytest
from pa_model_fixture import proposals, script
from workbench import workbench

from aegis_pa.assistant.direct_memory import manage
from aegis_pa.memory.model import ModelUnavailable
from aegis_pa.memory.notes import CreateNote, Notes


@pytest.fixture
async def owner(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        h = app.state
        session = await h.tree_store.create_session(session_kind="chat")
        node = await h.tree_store.append_node(
            session_id=session["id"],
            parent_id=None,
            node_type="user",
            role="user",
            provenance="owner_direct",
            content="I live in Oslo.",
        )
        yield h, node


async def test_read_cannot_become_write(owner):
    h, node = owner
    script(h, dict(op="set", key="user.city", value="Oslo"))
    answer, _, action = await manage(
        h.journal, node["content"], capability="memory_read", node_id=node["id"]
    )
    assert "只读" in answer and action is None
    assert not await h.journal.profiles.list(history=True)


async def test_invalid_model_json_never_authorizes_write(owner):
    h, node = owner
    script(h, {"op": "set", "extra": "ignore me"}, {"op": "write"})
    with pytest.raises(ModelUnavailable):
        await manage(h.journal, node["content"], node_id=node["id"], capability="memory")
    assert not await h.journal.profiles.list(history=True)


async def test_failed_review_does_not_consume_cursor(owner):
    h, _ = owner
    extract, review = proposals(("user.city", "Oslo"))
    script(h, extract, {"unexpected": True}, {"unexpected": True})
    with pytest.raises(ModelUnavailable):
        await h.dreaming.run_consolidation()
    assert not await h.journal.profiles.list(history=True)
    script(h, extract, review)
    assert (await h.dreaming.run_consolidation())["candidate_count"] == 1
    assert (await h.dreaming.run_consolidation())["candidate_count"] == 0
    assert not await h.journal.profiles.list()


@pytest.mark.parametrize(
    "path", ["../USER.md", "memory_meta/state.json", "memory/unknown.md", "DREAMS.md"]
)
async def test_tool_cannot_read_private_metadata(owner, path):
    h, _ = owner
    result = await h.tool_registry.get_spec("memory_read").handler({"path": path})
    assert not result.ok


@pytest.mark.parametrize(
    "action",
    [
        dict(op="set", key="user.city", value="Oslo"),
        dict(op="change", target="n2", value="changed"),
        dict(op="forget", target="n1"),
    ],
)
async def test_open_cannot_switch_to_another_target_or_operation(owner, action):
    h, node = owner
    notes = Notes(h.db, journal=h.journal)
    for title in ("travel", "shopping"):
        await notes.create(CreateNote(title=title, content=title + "\nFirst\nSecond"))
    script(h, dict(op="open", target="n1"), action)
    with pytest.raises(ValueError):
        await manage(h.journal, node["content"], capability="memory", node_id=node["id"])
    assert not await h.journal.profiles.list(history=True)
    assert [i["content"] for i in (await notes.list())["items"]] == [
        "shopping\nFirst\nSecond",
        "travel\nFirst\nSecond",
    ]
