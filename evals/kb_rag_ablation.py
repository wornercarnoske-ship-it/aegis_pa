from __future__ import annotations

import argparse
import asyncio
import json
import math
import time
import uuid
from pathlib import Path
from statistics import fmean

from aegis_pa.config import get_settings
from aegis_pa.llm.embeddings import LocalEmbeddingService
from aegis_pa.memory.knowledge_base import ACCESS, MODES, KnowledgeBaseIndex

HERE = Path(__file__).resolve().parent
DATASET = HERE / "datasets/kb_rag_benchmark.jsonl"
OUTPUT = HERE / "kb_rag_ablation_latest.json"
COLUMNS = (
    "mode",
    "Recall@1",
    "Recall@5",
    "MRR@5",
    "NDCG@5",
    "RejectAccuracy",
    "avg_latency_ms",
    "embedding_space",
    "rerank_method",
)


def metrics(records: list[dict]) -> dict:
    recall1, recall5, rr, ndcg, rejected = [], [], [], [], []
    for row in records:
        expected = set(row["expected_doc_ids"])
        found = row["retrieved_doc_ids"][:5]
        if not expected:
            rejected.append(not found)
            continue
        ranks = [i for i, key in enumerate(found, 1) if key in expected]
        recall1.append(int(1 in ranks) / len(expected))
        recall5.append(len(ranks) / len(expected))
        rr.append(1 / ranks[0] if ranks else 0)
        ideal = sum(1 / math.log2(i + 1) for i in range(1, min(5, len(expected)) + 1))
        ndcg.append(sum(1 / math.log2(i + 1) for i in ranks) / ideal)
    return {
        "Recall@1": fmean(recall1),
        "Recall@5": fmean(recall5),
        "MRR@5": fmean(rr),
        "NDCG@5": fmean(ndcg),
        "RejectAccuracy": fmean(rejected),
        "avg_latency_ms": fmean(r["latency_ms"] for r in records),
        "embedding_space": ",".join(sorted({r["embedding_space"] for r in records})),
        "rerank_method": ",".join(sorted({r["rerank_method"] for r in records})),
    }


async def evaluate(index: KnowledgeBaseIndex, *, vector_backend_name: str = "pgvector") -> dict:
    cases = [
        json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines()
    ]
    for case in cases:
        allowed = ACCESS[case.get("acl_role", "public")]
        if any(
            index.docs[k]["acl_role"] not in allowed for k in case["expected_doc_ids"]
        ):
            raise ValueError("Inaccessible expected FAQ")
    # 各权限域预建一次文档向量，计时包括每次查询的编码和精排，不含模型加载。
    for role in sorted({q.get("acl_role", "public") for q in cases}):
        await index.search("Halliday", mode="vector", acl_role=role)

    results, details = [], {}
    print(" | ".join(COLUMNS))
    for mode in MODES:
        records = []
        for case in cases:
            start = time.perf_counter()
            result = await index.search(
                case["query"],
                mode=mode,
                acl_role=case.get("acl_role", "public"),
                limit=5,
            )
            elapsed = (time.perf_counter() - start) * 1000
            records.append(
                {
                    **case,
                    "retrieved_doc_ids": [hit["doc_id"] for hit in result["hits"]],
                    "latency_ms": elapsed,
                    "top_score": result["top_score"],
                    "embedding_space": result["embedding_space"],
                    "rerank_method": result["rerank_method"],
                }
            )
        row = {"mode": mode, **metrics(records)}
        results.append(row)
        details[mode] = records
        print(
            " | ".join(
                f"{row[k]:.4f}" if isinstance(row[k], float) else row[k]
                for k in COLUMNS
            )
        )
    report = {
        "vector_backend": vector_backend_name,
        "questions": len(cases),
        "reject_questions": sum(not q["expected_doc_ids"] for q in cases),
        "latency_scope": "warm index, query encoding and ranking included",
        "results": results,
        "details": details,
    }
    if any("deterministic-ngram-fallback" in row["embedding_space"] for row in results):
        report["warning"] = (
            "注意：使用了 deterministic-ngram-fallback，不能视为语义模型评测。"
        )
        print(report["warning"])
    return report


async def main(output: Path, vector_backend_name: str) -> None:
    cfg = get_settings()
    embeddings = LocalEmbeddingService(
        cache_dir=cfg.embeddings_cache_dir,
        remote_url=cfg.embeddings_remote_url,
        remote_api_key=cfg.embeddings_remote_api_key,
        remote_model=cfg.embeddings_model_name,
    )
    vector_backend = None
    if vector_backend_name == "milvus":
        from aegis_pa.memory.milvus_backend import MilvusVectorBackend

        # Never seed the gateway or worker collections from an evaluation process.
        run_id = uuid.uuid4().hex
        vector_backend = MilvusVectorBackend(
            uri=cfg.milvus_uri,
            token=cfg.milvus_token,
            memory_collection=f"eval_mem_{run_id}",
            kb_collection=f"eval_kb_{run_id}",
        )
    try:
        if vector_backend is not None:
            await vector_backend.ensure_ready()
        report = await evaluate(
            KnowledgeBaseIndex(embeddings, cfg, vector_backend=vector_backend),
            vector_backend_name=vector_backend_name,
        )
    finally:
        if vector_backend is not None:
            try:
                client = vector_backend._get_client()
                for name in (f"eval_mem_{run_id}", f"eval_kb_{run_id}"):
                    if client.has_collection(name):
                        client.drop_collection(name)
            finally:
                vector_backend.close()
        embeddings.close()
    output.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--vector-backend", choices=("pgvector", "milvus"), default="pgvector")
    args = parser.parse_args()
    asyncio.run(main(args.output, args.vector_backend))
