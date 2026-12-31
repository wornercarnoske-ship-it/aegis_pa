"""Model history must respect the same private turns as context projection."""

from pathlib import Path

import pytest
from sqlalchemy import text

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.memory import Profile
from aegis_pa.runtime.history_tools import HistoryRecallService
from aegis_pa.runtime.session_tree import SessionTreeStore
from aegis_pa.tenancy import TenantContext, tenant_scope


@pytest.fixture
async def history(tmp_path: Path):
    db = DatabaseManager(f"sqlite+aiosqlite:///{tmp_path / 'history.db'}")
    try:
        await db.init_schema()
        tree = SessionTreeStore(db, tmp_path, stateless_mode=True)
        yield tree, HistoryRecallService(db)
    finally:
        await db.close()


@pytest.mark.parametrize("fts", [True, False])
async def test_direct_memory_excluded_before_search_and_history_windows(history, fts):
    tree, recall = history
    sid = (await tree.create_session())["id"]

    async def append(parent, role, content, **extra):
        return await tree.append_node(
            session_id=sid, parent_id=parent, node_type=role, role=role, content=content, **extra
        )

    question = await append(None, "user", "记住会议暗号 hiddenword")
    # Another user turn in the same dialogue can arrive before the response.
    public = await append(question["id"], "user", "什么是蓝牙 openword")
    answer = await append(
        public["id"],
        "assistant",
        "已记录 hiddenword",
        details={"private_memory": True},
        meta={"voice_reply": question["id"]},
    )
    reply = await append(
        answer["id"],
        "assistant",
        "蓝牙是一种短距离通信技术",
        meta={"voice_reply": public["id"]},
    )
    private = await append(reply["id"], "assistant", "hiddenword", provenance="private_memory")
    if not fts:
        async with tree.db.session() as session:
            await session.execute(text("DELETE FROM session_nodes_fts"))

    assert not (await recall.search(query="hiddenword"))["matches"]
    # A partial Chinese phrase can match the FTS index, but not a lexical scan.
    partial = await recall.search(query="蓝牙通信")
    assert bool(partial["matches"]) is fts
    visible = await recall.search(query="openword", limit=1)
    assert [item["node_id"] for item in visible["matches"]] == [public["id"]]
    for hidden in (question, answer, private):
        assert not (await recall.read(node_id=hidden["id"]))["found"]

    for read in (await recall.read(session_id=sid), await recall.read(node_id=public["id"])):
        assert [item["node_id"] for item in read["nodes"]] == [public["id"], reply["id"]]
    # The privacy filter belongs to model recall, not the owner's conversation log.
    assert len(await tree.get_branch_path(sid)) == 5


@pytest.mark.parametrize("status", ["forgotten", "dismissed", "superseded"])
async def test_profile_retraction_masks_tool_chain_and_reply_but_not_next_turn(history, status):
    tree, recall = history
    owner = TenantContext(tenant_id="test", user_id="profileowner")
    with tenant_scope(owner):
        sid = (await tree.create_session())["id"]
        nodes = []
        for role, content in (
            ("user", "我的旧偏好 obsoleteitem"),
            ("assistant", "正在处理 obsoleteitem"),
            ("tool", "处理中"),
            ("assistant", "已处理 obsoleteitem"),
            ("user", "后续问题"),
            ("assistant", "正常回复"),
        ):
            nodes.append(
                await tree.append_node(
                    session_id=sid,
                    parent_id=nodes[-1]["id"] if nodes else None,
                    node_type=role,
                    role=role,
                    content=content,
                )
            )
        assert (await recall.search(query="obsoleteitem"))["matches"]
        async with tree.db.session() as session:
            for key, source in (("user.city", nodes[0]["id"]), ("user.nickname", None)):
                session.add(
                    Profile(
                        tenant_id=owner.tenant_id,
                        user_id=owner.user_id,
                        id=key,
                        fact_key=key,
                        context="default",
                        value="",
                        origin="user",
                        source_node=source,
                        status=status,
                    )
                )

    # The service can be called with an explicit owner outside the original scope.
    assert not (await recall.search(query="obsoleteitem", tenant=owner))["matches"]
    assert not (await recall.read(node_id=nodes[3]["id"], tenant=owner))["found"]
    read = await recall.read(node_id=nodes[-1]["id"], before=8, tenant=owner)
    assert [r["node_id"] for r in read["nodes"]] == [r["id"] for r in nodes[-2:]]
    assert not (await recall.read(session_id=sid))["found"]
