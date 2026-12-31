"""隔离数据库中的个人画像和跨语种回归，见 docs/pa-semantic-acceptance.md。"""

from datetime import timedelta

import pytest
from pa_model_fixture import catalog_fixture, proposals, script
from sqlalchemy import select, update
from test_markdown_memory import page, user
from workbench import workbench

from aegis_pa.db.memory import Profile, Segment, now
from aegis_pa.db.models import MemoryItemRecord
from aegis_pa.llm.embeddings import _deterministic_ngram_embed
from aegis_pa.memory.common import Conflict, terms
from aegis_pa.memory.contracts import Preference, Query
from aegis_pa.memory.markdown_memory import USER
from aegis_pa.tenancy import tenant_scope


@pytest.fixture
async def h(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        yield app.state


@pytest.fixture
async def legacy_h(tmp_path):
    app = workbench(tmp_path, AEGIS_PERSONAL_MEMORY_MODE="legacy")
    async with app.router.lifespan_context(app):
        yield app.state


async def say(h, message):
    sid = (await h.tree_store.create_session())["id"]
    return sid, await user(h, sid, message)


@pytest.mark.parametrize(
    ("key", "value", "utterance"),
    [
        ("travel.room_pref", "大床房", "替客户订酒店，客户喜欢双床房"),
        ("travel.room_pref", "大床房", "请长期记住我的客户喜欢双床房"),
        ("user.city", "上海", "如果我住在北京，出差就方便了"),
    ],
)
async def test_M01_M02_unchanged_owner(h, key, value, utterance):
    profiles = h.journal.profiles
    initial = await profiles.write(Preference(fact_key=key, value=value))
    script(h, *proposals())
    await say(h, utterance)
    await h.dreaming.run_consolidation()
    assert await profiles.list(history=True) == [initial]
    assert value in await h.artifact_store.get_text(USER)


@pytest.mark.parametrize(
    "utterance",
    [
        "我不喜欢大床房",
        "我以前喜欢大床房",
        "我喜欢大床房吗",
        "如果我住在北京，出差就方便了",
        "替客户订酒店，客户喜欢双床房",
    ],
)
async def test_M03_no_positive_inference(h, utterance):
    script(h, *proposals())
    await say(h, utterance)
    await h.dreaming.run_consolidation()
    assert not await h.journal.profiles.list(history=True)
    assert not await h.journal.profiles.effective()


async def test_M04_scoped_trip(h):
    from aegis_pa.assistant.direct_memory import manage
    from aegis_pa.memory.notes import Notes

    text = "记住，这趟酒店预算800元"
    sid, n = await say(h, text)
    script(h, dict(op="add", value="这趟酒店预算800元"))
    await manage(h.journal, text, node_id=n["id"], capability="memory")
    await h.dreaming.run_consolidation()
    assert "800" in (await Notes(h.db).list())["items"][0]["content"]
    assert not await h.journal.profiles.effective()
    assert "800" not in await h.projector.preload_profile(sid)


async def test_M05_explicit_and_idempotent(legacy_h):
    h = legacy_h
    catalog_fixture(h)
    key = "travel.hotel_budget"
    await h.journal.profiles.write(Preference(fact_key=key, value="700"))
    _, node = await say(h, "请长期记住我的酒店预算为800元")
    old = await h.journal.profiles.write(
        Preference(fact_key=key, value="800"), source_node=node["id"]
    )
    assert old["status"] == "candidate"
    await h.journal.profiles.confirm(old["id"])
    for _ in range(2):
        await h.dreaming.run_consolidation()
        (current,) = await h.journal.profiles.list()
        assert current["fact_key"] == key and "800" in current["value"]
        assert current["source_node"] == node["id"]
        assert len(await h.journal.profiles.list(history=True)) == 2


async def test_M06_stale_candidate(h):
    profiles = h.journal.profiles
    key = "user.city"
    await profiles.write(Preference(fact_key=key, value="上海"))
    script(h, *proposals(("user.city", "深圳")))
    await say(h, "我常驻深圳")
    await h.dreaming.run_consolidation()
    assert (await profiles.list())[0]["value"] == "上海"
    (old,) = [p for p in await profiles.list(history=True) if p["status"] == "candidate"]
    latest = await profiles.write(Preference(fact_key=key, value="广州"))
    with pytest.raises(Conflict):
        await profiles.confirm(old["id"])
    assert await profiles.list() == [latest]


async def test_M07_forget_prevents_reimport(h):
    profiles = h.journal.profiles
    sid, _ = await say(h, "酒店预算")
    script(h, *proposals())
    saved = await profiles.write(Preference(fact_key="travel.hotel_budget", value="731元"))
    await h.dreaming.run_consolidation()
    await profiles.forget(saved["id"])
    assert "731" not in await h.projector.preload_profile(sid)
    await h.dreaming.run_consolidation()
    h.projector.invalidate_tenant_profile()
    assert "731" not in await h.projector.preload_profile(sid)
    assert not await h.memory_store.hybrid_search("酒店预算")
    assert not await profiles.list(history=True)


async def test_M08_tool_and_meeting_protect_full_utterance(legacy_h):
    h = legacy_h
    catalog_fixture(h)
    text = "帮客户订酒店，客户喜欢双床房"
    sid, node = await say(h, text)
    tool = h.tool_registry.get_spec("memory_remember")
    script(h, dict(op="skip"))
    out = await tool.handler(
        {
            "content": "喜欢双床房",
            "fact_key": "travel.room_pref",
            "_source_session_id": sid,
            "_source_node_id": node["id"],
        }
    )
    assert not out.ok
    await h.journal.archive.ingest(
        page("meeting1", lines=[("Self", text), ("Self", "我喜欢无烟房")])
    )
    await h.artifact_store.put_text(USER, "手写内容\n")
    assert h.dreaming.start_periodic(h.settings) is None
    await h.dreaming.run_due(1)
    assert not await h.journal.profiles.list()
    assert not await h.journal.profiles.list(history=True)
    assert "无烟房" not in await h.artifact_store.get_text(USER)


@pytest.mark.parametrize("token", ["汉字", "ひらがな", "서울", "مرحبا", "Москве"])
async def test_L01_multilingual_without_vectors(h, token):
    assert terms(token) and any(_deterministic_ngram_embed(token))
    await h.journal.archive.ingest(page("words", lines=[("Self", f"今日议题 {token}")]))
    result = await h.journal.retrieval.search(Query(query=token, rerank=False))
    assert result["semantic"] == 0 and result["lexical"] == 1
    assert token in result["hits"][0]["excerpt"]


async def test_L02_canonical_original_evidence(h):
    raw = "CAFE\u0301"
    assert terms(raw) == terms("café")
    await h.journal.archive.ingest(page("accent", lines=[("Self", raw)]))
    result = await h.journal.retrieval.search(Query(query="café", rerank=False))
    assert raw in result["hits"][0]["excerpt"]


@pytest.mark.parametrize("code", ["MTG-001", "G2", "PXA-21-AB"])
async def test_L03_no_partial_code(h, code):
    await h.journal.archive.ingest(page("wrong", lines=[("Self", code + "2")]))
    query = Query(query=code, rerank=False)
    assert not (await h.journal.retrieval.search(query))["hits"]
    await h.journal.archive.ingest(page("correct", lines=[("Self", code)]))
    assert [x["excerpt"] for x in (await h.journal.retrieval.search(query))["hits"]] == [code]


async def test_L04_empty_and_single(h, monkeypatch):
    await h.journal.archive.ingest(page("single", lines=[("Self", "王")]))
    assert (await h.journal.retrieval.search(Query(query="王")))["hits"]

    def forbidden(*args, **kwargs):
        pytest.fail("空词查询不应接触数据库或编码器")

    with monkeypatch.context() as m:
        m.setattr(h.journal.db, "session", forbidden)
        m.setattr(h.journal.encoder, "embed_with_space", forbidden)
        for empty in ("!!!", "——", "__"):
            assert not (await h.journal.retrieval.search(Query(query=empty)))["hits"]
            assert not await h.memory_store.hybrid_search(empty)
        assert not await h.memory_store.hybrid_search("   ")


async def test_L06_scope_revocation_expiry(h):
    first = None
    for id_ in ("ownerA", "ownerB"):
        with tenant_scope(user_id=id_):
            result = await h.journal.archive.ingest(
                page("same", lines=[("Self", "同名文档" + id_)])
            )
            if id_ == "ownerB":
                await h.journal.archive.revoke(result["id"])
                await h.memory_store.write_memory(
                    content="同名文档", layer="L2_DAILY", category="fact"
                )
                async with h.journal.db.session() as db:
                    await db.execute(
                        update(MemoryItemRecord)
                        .where(MemoryItemRecord.user_id == id_)
                        .values(expires_at=now() - timedelta(days=1))
                    )
                assert not await h.memory_store.hybrid_search("同名文档")
                with pytest.raises(KeyError):
                    await h.journal.archive.evidence(first)
            else:
                (hit,) = (await h.journal.retrieval.search(Query(query="同名文档")))["hits"]
                first = hit["id"]
    with tenant_scope(user_id="ownerA"):
        assert (await h.journal.archive.evidence(first))["id"] == first


async def test_L05_same_queries_three_paths(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).parents[2]))
    from evals.memory_retrieval import evaluate

    report = await evaluate(samples=6)
    for group in report["languages"].values():
        assert group["empty_rate"] == 0
        for mode in ("lexical", "vector", "hybrid_rrf"):
            assert group[mode]["Recall@5"] == group[mode]["MRR@5"] == 1


async def test_L07_rebuild_catches_changes_and_rollback(h):
    from aegis_pa.memory.maintenance import preview_terms, switch_terms

    archive, manager = h.journal.archive, h.journal.db
    old = await archive.ingest(page("gone", lines=[("Self", "取消项目")]))
    await archive.ingest(page("edit", lines=[("Self", "大阪项目")]))
    await archive.ingest(page("untouched", lines=[("Self", "перевод")]))
    await h.memory_store.write_memory(content="경비", category="fact")
    async with manager.session() as db:
        await db.execute(update(Segment).values(terms="deprecated"))
        await db.execute(update(MemoryItemRecord).values(search_terms="deprecated"))
    shadow = await preview_terms(manager)
    assert shadow.summary == {"term_version": 2, "visible": 4, "changed": 4}
    with tenant_scope(user_id="other"), pytest.raises(PermissionError):
        await switch_terms(manager, shadow)
    await archive.revoke(old["id"])
    await archive.ingest(page("edit", revision=2, lines=[("Self", "札幌项目")]))
    await archive.ingest(page("new", lines=[("Self", "广州项目")]))
    switched = await switch_terms(manager, shadow)
    assert switched == {"visible": 4, "added": 2, "removed": 2, "changed": 2, "rollback": False}
    assert not (await preview_terms(manager)).summary["changed"]
    assert (await switch_terms(manager, shadow, rollback=True))["changed"] == 2
    async with manager.session() as db:
        current = {r.excerpt: r.terms for r in await db.scalars(select(Segment))}
    assert set(current) == {"札幌项目", "广州项目", "перевод"}
    assert current["перевод"] == "deprecated" and "札幌" in current["札幌项目"]
    assert (await switch_terms(manager, shadow))["changed"] == 2
    assert not (await switch_terms(manager, shadow))["changed"]


async def test_M08_legacy_preview_is_redacted_and_repair_is_idempotent(h):
    from aegis_pa.db.memory import owner
    from aegis_pa.memory.maintenance import review_profiles

    _, node = await say(h, "我常驻成都")
    async with h.journal.db.session() as db:
        db.add(
            Profile(
                id="unsafe",
                **owner(),
                fact_key="travel.room_pref",
                value="客户偏好大床房",
                status="active",
                origin="dreaming",
                context="default",
            )
        )
        db.add(
            Profile(
                id="safe",
                **owner(),
                fact_key="user.city",
                value="我常驻成都",
                status="active",
                origin="dreaming",
                context="default",
                source_node=node["id"],
            )
        )
    raw = "手写段落\n- `travel.room_pref` 客户偏好大床房\n- `user.city` 我常驻成都\n"
    await h.artifact_store.put_text(USER, raw)
    preview = await review_profiles(h.journal.db)
    assert not preview["applied"] and "成都" not in str(preview)
    assert {item["action"] for item in preview["revisions"]} == {"candidate", "blocked"}
    assert await h.artifact_store.get_text(USER) == raw
    assert not await h.journal.profiles.effective()
    assert "成都" not in await h.projector.preload_profile("legacy")
    assert (await review_profiles(h.journal.db, apply=True))["revisions"] == preview["revisions"]
    assert not (await review_profiles(h.journal.db, apply=True))["revisions"]
    assert await h.artifact_store.get_text(USER) == "手写段落\n"
    script(h, *proposals())
    await h.journal.profiles.confirm("safe")
    await h.dreaming.run_consolidation()
    assert "成都" in await h.artifact_store.get_text(USER)


async def test_M06_revalidate_after_source_changed(h):
    from aegis_pa.db.models import SessionNodeRecord

    script(h, *proposals(("user.city", "北京")))
    _, origin = await say(h, "我常驻北京")
    await h.dreaming.run_consolidation()
    (candidate,) = await h.journal.profiles.list(history=True)
    async with h.journal.db.session() as db:
        await db.execute(
            update(SessionNodeRecord)
            .where(SessionNodeRecord.id == origin["id"])
            .values(content="我常驻北京，是举个例子")
        )
    with pytest.raises(Conflict):
        await h.journal.profiles.confirm(candidate["id"])
    assert not await h.journal.profiles.list()


async def test_M07_meeting_revocation_removes_candidates_and_cache(legacy_h):
    h = legacy_h
    catalog_fixture(h)
    from aegis_pa.memory.maintenance import preview_terms, switch_terms

    archive, profiles = h.journal.archive, h.journal.profiles
    msg = await archive.ingest(
        page("owner", lines=[("Self", "我常驻上海"), ("Self", "我喜欢大床房")])
    )
    await h.dreaming.run_consolidation()
    # Simulate a pre-migration meeting candidate. New meetings never populate the profile.
    from pa_model_fixture import legacy_meeting

    assert not await profiles.list(history=True)
    await legacy_meeting(h, "user.city", "我常驻上海")
    await legacy_meeting(h, "travel.room_pref", "我喜欢大床房")
    (city,) = await profiles.list(history=True, key="user.city")
    (candidate,) = await profiles.list(history=True, key="travel.room_pref")
    await profiles.confirm(city["id"])
    await h.dreaming.run_consolidation()
    assert "上海" in await h.projector.preload_profile("review")
    shadow = await preview_terms(h.journal.db)
    await archive.revoke(msg["id"])
    assert not await profiles.list(history=True)
    with pytest.raises(KeyError):
        await profiles.confirm(candidate["id"])
    assert not (await switch_terms(h.journal.db, shadow))["visible"]
    await h.dreaming.run_consolidation()
    h.projector.invalidate_tenant_profile()
    assert "上海" not in await h.projector.preload_profile("review")
    assert not await h.memory_store.hybrid_search("上海")


async def test_M05_two_explicit_updates_share_batch(legacy_h):
    h = legacy_h
    catalog_fixture(h)
    for value in ("750", "830"):
        _, node = await say(h, f"请长期记住我的酒店预算为{value}元")
        p = await h.journal.profiles.write(
            Preference(fact_key="travel.hotel_budget", value=value), source_node=node["id"]
        )
        await h.journal.profiles.confirm(p["id"])
    await h.dreaming.run_consolidation()
    (active,) = await h.journal.profiles.list()
    assert active["value"] == "830"
    assert sorted(x["status"] for x in await h.journal.profiles.list(history=True)) == [
        "active",
        "superseded",
    ]


async def test_M06_late_taint_before_confirmation(h):
    script(h, *proposals(("user.city", "成都")))
    sid, origin = await say(h, "我常驻成都")
    await h.dreaming.run_consolidation()
    (pending,) = await h.journal.profiles.list(history=True)
    await h.tree_store.append_node(
        session_id=sid,
        parent_id=origin["id"],
        node_type="tool_result",
        role="tool",
        content="外部邮件",
        provenance="untrusted_email",
        tainted=True,
    )
    with pytest.raises(Conflict):
        await h.journal.profiles.confirm(pending["id"])
    assert not await h.journal.profiles.list()


async def test_handoff_recipient_and_actor_are_distinct_across_projects(h):
    from unittest.mock import AsyncMock

    from aegis_pa.memory.assistant import ask
    from aegis_pa.memory.contracts import Item, PersonalRequest

    j = h.journal
    j.router.stream_chat = AsyncMock(side_effect=AssertionError("收交方向不交由模型推断"))
    mail = j.registry.builtin("email_search").handler = AsyncMock()
    for project, name, actor, text in (
        ("远山", "审计清单", "苏宁", "整理审计清单"),
        ("河谷", "物料表", "self", "8月17日前交给苏宁"),
        ("原野", "物料表", "self", "交给顾萌"),
    ):
        await j.items.write(
            Item(project=project, item_key=name, actor=actor, kind="commitment", value=text)
        )
    request = PersonalRequest(mode="dialog", query="苏宁既要交材料，也要收材料，各是哪个项目？")
    result = await ask(j, request)
    assert result["status"] == "answered" and result["tokens"] == 0
    assert "苏宁要交远山的审计清单" in result["answer"]
    assert "苏宁要收河谷的物料表" in result["answer"]
    assert "原野" not in result["answer"]
    await j.items.write(
        Item(project="河谷", item_key="物料表", actor="self", kind="completed", value="已交给苏宁")
    )
    later = await ask(j, request)
    assert later["status"] == "partial"
    assert "苏宁要交远山的审计清单" in later["answer"] and "物料表" not in later["answer"]
    mail.assert_not_awaited()


async def test_handoff_multiple_people_or_uncertain_assignment_requires_clarification(h):
    from unittest.mock import AsyncMock

    from aegis_pa.memory.assistant import ask
    from aegis_pa.memory.contracts import Item, PersonalRequest

    j = h.journal
    await j.items.write(
        Item(project="南岭", item_key="申请表", actor="陈易", kind="commitment", value="交给林禾")
    )
    j.router.stream_chat = AsyncMock(side_effect=AssertionError("歧义时不能由模型重分配"))
    for query in ("林禾和陈易要收什么又要交什么？", "那个人要交什么又要收什么？"):
        result = await ask(j, PersonalRequest(mode="dialog", query=query))
        assert result["status"] == "needs_clarification" and "申请表" not in result["answer"]


@pytest.mark.parametrize("text", ["不要交给苏宁", "先评审，获批才交给苏宁"])
async def test_handoff_cannot_remove_conditions_from_recipient_evidence(h, text):
    from unittest.mock import AsyncMock

    from aegis_pa.memory.assistant import ask
    from aegis_pa.memory.contracts import Item, PersonalRequest

    j = h.journal
    await j.items.write(
        Item(project="湖山", item_key="图纸", actor="苏宁", kind="commitment", value="负责绘图")
    )
    await j.items.write(Item(project="桃园", item_key="试样", kind="commitment", value=text))
    j.router.stream_chat = AsyncMock()
    request = PersonalRequest(mode="dialog", query="苏宁要收什么，又要交什么？")
    result = await ask(j, request)
    assert result["status"] == "partial"
    assert "苏宁要交湖山的图纸" in result["answer"] and "试样" not in result["answer"]
    j.router.stream_chat.assert_not_awaited()
