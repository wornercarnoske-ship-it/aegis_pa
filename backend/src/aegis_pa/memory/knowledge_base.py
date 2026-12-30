from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import unicodedata
from collections import Counter
from pathlib import Path
from statistics import fmean

from aegis_pa.config import REPO_ROOT, Settings
from aegis_pa.llm.embeddings import EMBEDDING_DIM, LocalEmbeddingService, cosine_similarity
from aegis_pa.memory.retrieval import rrf_scores
from aegis_pa.memory.vector_backend import VectorUnavailable
from aegis_pa.runtime.deadline import DeadlineClient
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec
from aegis_pa.text_terms import query_terms, terms

FAQ_PATH = REPO_ROOT / "workspace/kb/halliday_product_faq.json"
MODES = ("lexical", "vector", "hybrid_rrf", "hybrid_rerank")
ACCESS = {"public": {"public"}, "internal_support": {"public", "internal_support"}}
IDENTIFIER = re.compile(r"(?<![a-z0-9_])[a-z]+[-_]?\d+|[a-z]+(?:[-_][a-z]+)+", re.IGNORECASE)


# An exact protocol or error code needs evidence in a document visible to
# the caller. Topical similarity (for example, other charging methods) is insufficient.
REFERENCE = re.compile(
    r"(?:(?:(?:参考|关联|对应)\s*)?(?:订单|工单|运单|票据|售后单|物流单)\s*(?:编号|号码?|ID|#)|"
    r"(?<![a-z])(?:order|ticket|case|tracking)\s*(?:number|id|no\.?|#))"
    r"\s*[:#=]?\s*(?=[a-z0-9_-]*\d)[a-z0-9][a-z0-9_-]*",
    re.IGNORECASE,
)
CODE = re.compile(
    r"(?<![a-z0-9])([a-z]+)(?:\s*[-_‐‑–]\s*|\s*)(\d+(?:\.\d+)*)(?![a-z0-9])", re.IGNORECASE
)
SPEC = re.compile(
    r"\s*(?:协议|标准|错误码|故障码|protocol\b|standard\b|error code\b)", re.IGNORECASE
)


def _query_text(query: str) -> str:
    # Strip only explicitly labelled reference numbers before embedding or reranking.
    return REFERENCE.sub(" ", unicodedata.normalize("NFKC", query)).strip(" ,。()，")


def _code_match(match: re.Match[str]) -> bool:
    prefix, version = match.groups()
    gap = match.string[match.end(1) : match.start(2)]
    # Preserve ordinary English words beside quantities.
    return (
        not gap.isspace()
        or "." in version
        or len(prefix) <= 2
        or prefix.isupper()
        or bool(SPEC.match(match.string, match.end()))
    )


def _codes(text: str):
    for match in CODE.finditer(text):
        if _code_match(match):
            prefix, version = match.groups()
            yield prefix.casefold(), version, bool(SPEC.match(text, match.end()))


def _compact_codes(text: str) -> str:
    def combine(m):
        if not _code_match(m):
            return m[0]
        prefix, version = m.groups()
        return prefix + (" " if "." in version else "") + version

    return CODE.sub(combine, text)


def _text(doc: dict) -> str:
    return " ".join((doc["title"], doc["question"], doc["answer"], *doc["keywords"]))


def _bm25(query: set[str], counts: dict[str, Counter]) -> dict[str, float]:
    k1, b = 1.5, 0.75
    size = len(counts)
    average = sum(row.total() for row in counts.values()) / size
    df = Counter(term for row in counts.values() for term in row if term in query)
    idf = {term: math.log1p((size - n + 0.5) / (n + 0.5)) for term, n in df.items()}
    scores = {}
    for key, row in counts.items():
        norm = k1 * (1 - b + b * row.total() / average)
        scores[key] = sum(
            weight * row[term] * (k1 + 1) / (row[term] + norm)
            for term, weight in idf.items()
            if row[term]
        )
    return scores


def _rank(scores: dict[str, float]) -> list[str]:
    return sorted((k for k in scores if scores[k] > 0), key=lambda k: (-scores[k], k))


def _boost(query: str, words: set[str], doc: dict) -> float:
    def coverage(field: str) -> float:
        return len(words.intersection(terms(field))) / max(1, len(words))

    codes = set(IDENTIFIER.findall(query.casefold()))
    matched = codes.intersection(IDENTIFIER.findall(_text(doc).casefold()))
    return (
        0.45 * coverage(doc["title"])
        + 0.30 * coverage(doc["question"])
        + 0.15 * coverage(" ".join(doc["keywords"]))
        + 0.10 * coverage(doc["answer"])
        + 0.4 * sum(min(1, len(code) / 8) for code in matched) / max(1, len(codes))
    )


class KnowledgeBaseIndex:
    def __init__(
        self,
        embeddings: LocalEmbeddingService,
        settings: Settings | None = None,
        *,
        path: Path = FAQ_PATH,
        vector_backend=None,
    ) -> None:
        self.embeddings = embeddings
        self.settings = settings
        self.vector_backend = vector_backend
        rows = json.loads(path.read_text(encoding="utf-8"))
        self.docs = {row["doc_id"]: row for row in rows}
        self._corpus = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
        if len(rows) != len(self.docs) or any(row["acl_role"] not in ACCESS for row in rows):
            raise ValueError("Invalid FAQ identifiers or roles")
        self.codes = {
            key: {p + v for p, v, _ in _codes(unicodedata.normalize("NFKC", _text(doc)))}
            for key, doc in self.docs.items()
        }
        self.evidence_words = {
            k: set(
                re.findall(
                    r"[a-z]+|\d+(?:\.\d+)+", unicodedata.normalize("NFKC", _text(doc)).casefold()
                )
            )
            for k, doc in self.docs.items()
        }
        self.counts = {key: Counter(terms(_text(doc))) for key, doc in self.docs.items()}
        self._vectors: dict[tuple[str, str], list[list[float]]] = {}
        self._milvus_seeded: dict[str, int] = {}
        self._lock = asyncio.Lock()

    async def _encode(self, texts: list[str]) -> tuple[str, list[list[float]]]:
        space, batch = await self.embeddings.embed_with_space(texts)
        if len(batch) != len(texts) or any(
            len(v) != EMBEDDING_DIM or not all(map(math.isfinite, v)) for v in batch
        ):
            raise ValueError("Expected finite 768-dimensional embeddings")
        return space, batch

    def _storage_space(self, space: str) -> str:
        return hashlib.sha256(f"{self._corpus}:{space}".encode()).hexdigest()

    async def _vector(self, query: str, role: str, keys: list[str]) -> tuple[str, dict[str, float]]:
        if self.vector_backend is not None and hasattr(self.vector_backend, "search_kb"):
            space, (vector,) = await self._encode([query])
            async with self._lock:
                generation = await self.vector_backend.kb_generation()
                if self._milvus_seeded.get(space) != generation:
                    all_keys = list(self.docs.keys())
                    space, batch = await self._encode(
                        [query, *(_text(self.docs[k]) for k in all_keys)]
                    )
                    vector = batch[0]
                    await self.vector_backend.upsert_kb_docs(
                        [
                            {
                                "doc_id": k,
                                "acl_role": self.docs[k]["acl_role"],
                                "category": self.docs[k].get("category", ""),
                                "space": self._storage_space(space),
                                "embedding": vec,
                            }
                            for k, vec in zip(all_keys, batch[1:], strict=True)
                        ]
                    )
                    self._milvus_seeded[space] = generation
            scores = await self.vector_backend.search_kb(
                acl_roles=ACCESS[role],
                space=self._storage_space(space),
                vector=vector,
                limit=max(len(keys), 50),
            )
            return space, {k: v for k, v in scores.items() if k in keys}
        space, (vector,) = await self._encode([query])
        async with self._lock:
            if (role, space) not in self._vectors:
                # 首次建索引时将查询和文档放在同一批，防止降级或恢复时跨空间比较。
                space, batch = await self._encode([query, *(_text(self.docs[k]) for k in keys)])
                vector, self._vectors[role, space] = batch[0], batch[1:]
            rows = self._vectors[role, space]
        return space, {
            key: cosine_similarity(vector, row) for key, row in zip(keys, rows, strict=True)
        }

    async def _remote(self, query: str, keys: list[str]) -> list[str]:
        cfg = self.settings
        if cfg is None or not cfg.memory_rerank_url:
            raise ValueError("Reranker is not configured")
        headers = {}
        if cfg.memory_rerank_key:
            headers["Authorization"] = f"Bearer {cfg.memory_rerank_key}"
        async with DeadlineClient(trust_env=False, timeout=2) as client:
            response = await client.post(
                cfg.memory_rerank_url,
                headers=headers,
                json={
                    "model": cfg.memory_rerank_model,
                    "query": query,
                    "documents": [_text(self.docs[k]) for k in keys],
                    "top_n": len(keys),
                },
            )
            response.raise_for_status()
            order = [entry["index"] for entry in response.json()["results"]]
        if any(type(i) is not int for i in order) or sorted(order) != list(range(len(keys))):
            raise ValueError("Invalid reranker permutation")
        return [keys[i] for i in order]

    async def search(
        self,
        query: str,
        *,
        acl_role: str = "public",
        mode: str = "hybrid_rerank",
        limit: int = 5,
        min_score: float | None = None,
    ) -> dict:
        if mode not in MODES or not 1 <= limit <= 15:
            raise ValueError("Invalid search mode or limit")
        if acl_role not in ACCESS:
            raise ValueError("Unknown KB role")
        original = _query_text(query)
        query = _compact_codes(original)
        keys = [k for k, doc in self.docs.items() if doc["acl_role"] in ACCESS[acl_role]]
        words = set(query_terms(query))
        lexical, vector = {}, {}
        space = method = "none"
        degraded = False
        if keys and words:
            if mode != "vector":
                lexical = _bm25(words, {k: self.counts[k] for k in keys})
            if mode != "lexical":
                try:
                    space, vector = await self._vector(query, acl_role, keys)
                except VectorUnavailable:
                    if mode == "vector":
                        raise
                    degraded = True

        if mode == "lexical":
            ranked = _rank(lexical)
        elif mode == "vector":
            ranked = _rank(vector)
        else:
            fused = rrf_scores(_rank(lexical), _rank(vector))
            ranked = _rank(fused)
            if mode == "hybrid_rerank" and ranked:
                ranked = ranked[:15]
                if self.settings and self.settings.memory_rerank_url:
                    ranked = await self._remote(query, ranked)
                    method = "remote"
                else:
                    method = "local_lexical_boost"
                    ranked.sort(
                        key=lambda k: -(fused[k] * (1 + 0.25 * _boost(query, words, self.docs[k])))
                    )

        # RRF 只有名次。拒答另看 BM25 的饱和分数和余弦相似度相对可见语料均值的提升。
        baseline = max(0.0, fmean(vector.values())) if len(vector) > 1 else 0.0

        def strength(key: str) -> float:
            bm25 = lexical.get(key, 0)
            uplift = (vector.get(key, 0) - baseline) / max(1 - baseline, 1e-9)
            return max(bm25 / (bm25 + 6), uplift)

        if min_score is None:
            min_score = (
                0.16 if space.startswith("deterministic-ngram-fallback") and mode == "vector" else 0.40
            )
        for prefix, version, explicit in _codes(original):
            code = prefix + version
            evidence = {
                k
                for k in keys
                if code in self.codes[k]
                or ("." in version and {prefix, version} <= self.evidence_words[k])
            }
            if not evidence:
                ranked = []
                break
            if explicit or "." in version:
                ranked = [k for k in ranked if k in evidence]
        best = max(map(strength, ranked), default=0.0)
        hits = [
            {
                **self.docs[key],
                "score": strength(key),
                "bm25": lexical.get(key),
                "cosine": vector.get(key),
            }
            for key in ranked[:limit]
            if best >= min_score
        ]
        return {
            "mode": mode,
            "vector_degraded": degraded,
            "hits": hits,
            "message": "" if hits else "知识库未收录",
            "embedding_space": space,
            "rerank_method": method,
            "top_score": best,
        }


def register_kb_tool(
    registry: ToolRegistry,
    embeddings: LocalEmbeddingService,
    settings: Settings,
    *,
    vector_backend=None,
) -> None:
    index = KnowledgeBaseIndex(embeddings, settings, vector_backend=vector_backend)

    async def search(args: dict) -> ToolOutcome:
        # 工具只在公开域运行，模型参数不能携带或覆盖调用身份。
        query = args.get("query")
        if (
            set(args) != {"query"}
            or not isinstance(query, str)
            or not 1 <= len(query.strip()) <= 512
        ):
            return ToolOutcome(
                "仅支持 1 到 512 字的公开知识库查询。", provenance="public_kb", ok=False
            )
        result = await index.search(query, acl_role="public", limit=3)
        content = "\n".join(
            f"[{hit['doc_id']}] {hit['title']}：{hit['answer']}" for hit in result["hits"]
        )
        return ToolOutcome(content or result["message"], details=result, provenance="public_kb")

    registry.register(
        ToolSpec(
            name="kb_search",
            description="查询 Halliday 眼镜产品、售后和助理权限的公共知识库 FAQ。",
            parameters={
                "type": "object",
                "required": ["query"],
                "additionalProperties": False,
                "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 512}},
            },
            handler=search,
            risk_level="R0",
            provenance="public_kb",
            exposure="deferred",
            category="public_kb",
        )
    )
