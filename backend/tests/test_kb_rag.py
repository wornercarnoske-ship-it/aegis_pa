import json
import subprocess
import sys

import pytest
from sqlalchemy import event
from workbench import workbench

from aegis_pa.harness.safety import TurnTaintState
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.llm.router import ToolCallItem
from aegis_pa.memory.knowledge_base import FAQ_PATH, MODES, KnowledgeBaseIndex
from aegis_pa.runtime.capabilities import CapabilityRegistry


@pytest.mark.parametrize("mode", MODES)
async def test_search_modes_and_acl(mode):
    encoder = LocalEmbeddingService()
    try:
        index = KnowledgeBaseIndex(encoder)
        assert len(index.docs) == 36
        query = "X-Halliday-Deadline-Ms 超时预算预留多少毫秒"
        support = await index.search(query, mode=mode, acl_role="internal_support")
        assert "pa-deadline" in [hit["doc_id"] for hit in support["hits"]]
        public = await index.search(query, mode=mode, acl_role="public")
        assert all(hit["acl_role"] == "public" for hit in public["hits"])
        assert "pa-deadline" not in json.dumps(public)
        with pytest.raises(ValueError):
            await index.search(query, acl_role="admin")
        result = await index.search("DigiWindow 眼镜与指环防水 IP54", mode=mode)
        assert result["hits"][0]["doc_id"] == "dw-water"
        assert result["mode"] == mode
        assert result["embedding_space"] == ("none" if mode == "lexical" else encoder.backend_name)
        assert result["rerank_method"] == (
            "local_lexical_boost" if mode == "hybrid_rerank" else "none"
        )
        missing = await index.search("Kindle 电子书导出 PDF", mode=mode)
        assert missing["hits"] == [] and missing["message"] == "知识库未收录"
        for code in ("无线充电板支持 Qi2 协议吗？", "如何解决眼镜充电 E-532 故障码？"):
            assert not (await index.search(code, mode=mode))["hits"]
        for unknown in (
            "无线充电板支持 Qi2 吗？",
            "支持 Qi2 无线充电吗？",
            "支持 Qi2 的无线充电板吗？",
            "充电板支持 Ｑｉ２ 吗？",
            "错误码 E-532 是什么意思？",
        ):
            assert (await index.search(unknown, mode=mode))["hits"] == []
        known = await index.search("眼镜的 IP54 标准能防水吗？", mode=mode)
        assert known["hits"] and all("ip54" in index.codes[h["doc_id"]] for h in known["hits"])
        strict = await index.search(query, mode=mode, min_score=1.1)
        assert strict["hits"] == [] and strict["message"] == "知识库未收录"
    finally:
        encoder.close()


async def test_deferred_tool_reads_only_public_faq(tmp_path):
    app = workbench(tmp_path)
    async with app.router.lifespan_context(app):
        registry = app.state.tool_registry
        CapabilityRegistry(registry).validate_builtin_tools()
        definition = await registry.get_spec("tool_search").handler({"query": "kb_search"})
        assert "kb_search" in definition.details["unlocked_tools"]
        spec = registry.get_spec("kb_search")
        assert (spec.risk_level, spec.provenance, spec.exposure) == ("R0", "public_kb", "deferred")
        override = await spec.handler({"query": "DLP_OTP_CODE", "acl_role": "internal_support"})
        assert not override.ok and "pa-dlp" not in override.content

        statements = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement.casefold())

        # 对真实引擎监听 SQL，确认代理执行没有接触个人记忆的任何表。
        engine = app.state.db.engine.sync_engine
        event.listen(engine, "before_cursor_execute", capture)
        taint = TurnTaintState()
        try:
            args = {"tool_name": "kb_search", "arguments": {"query": "DigiWindow 指环 IP54 防水"}}
            prepared = registry.prepare_batch(
                tool_calls=[ToolCallItem("kb", "call_deferred_tool", json.dumps(args))],
                session_id="public",
                turn_id="lookup",
                taint_state=taint,
            )
            (result,) = await registry.execute_and_finalize(prepared=prepared, taint_state=taint)
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert result.ok and result.provenance == "public_kb"
        assert not taint.has_private_data and not taint.tainted
        assert "public_kb" in taint.provenances_seen
        assert not any(
            name in sql
            for name in ("memory_items", "pa_segments", "pa_sources")
            for sql in statements
        )
        public = {
            row["doc_id"]: row
            for row in json.loads(FAQ_PATH.read_text())
            if row["acl_role"] == "public"
        }
        assert "dw-water" in result.content
        for hit in result.details["hits"]:
            assert hit["answer"] == public[hit["doc_id"]]["answer"]


def test_ablation_end_to_end(tmp_path):
    output = tmp_path / "ablation.json"
    process = subprocess.run(
        [sys.executable, "evals/kb_rag_ablation.py", "--output", str(output)],
        check=True,
        capture_output=True,
        text=True,
    )
    report = json.loads(output.read_text())
    assert report["questions"] == 36 and 4 <= report["reject_questions"] <= 6
    assert [row["mode"] for row in report["results"]] == list(MODES)
    for row in report["results"]:
        assert len(report["details"][row["mode"]]) == 36
        assert row["mode"] in process.stdout and row["avg_latency_ms"] > 0
        assert row["embedding_space"] in process.stdout and row["rerank_method"] in process.stdout
        for key in ("Recall@1", "Recall@5", "MRR@5", "NDCG@5", "RejectAccuracy"):
            assert 0 <= row[key] <= 1
        if "deterministic-ngram-fallback" in row["embedding_space"]:
            assert report["warning"] in process.stdout
