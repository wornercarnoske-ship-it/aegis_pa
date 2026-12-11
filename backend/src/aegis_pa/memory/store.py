from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import delete, desc, select, text

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import MemoryItemRecord
from aegis_pa.harness.safety import TurnTaintState, scrub_pii_for_memory
from aegis_pa.llm.embeddings import LocalEmbeddingService, cosine_similarity
from aegis_pa.llm.router import LLMRouter
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec
from aegis_pa.tenancy import TenantContext, get_tenant_context, tenant_scope

logger = logging.getLogger(__name__)

# Markers indicating text came from prior memory recall (Recall Self-Amplification Guard)
_RECALL_LOOP_MARKERS = (
    "[MEMORY.md]",
    "[Memory Recall]",
    "[Earlier conversation summary]",
    "历史记忆检索结果",
    "已记住到长期记忆",
)


def _canonical_hash(text_val: str) -> str:
    norm = re.sub(r"\s+", " ", text_val.strip().lower())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def _tokenize_bm25(text_val: str) -> list[str]:
    norm = text_val.lower()
    tokens: list[str] = []
    for chunk in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+", norm):
        if re.match(r"^[a-z0-9_]+$", chunk):
            tokens.append(chunk)
        else:
            for i in range(len(chunk)):
                tokens.append(chunk[i])
                if i + 1 < len(chunk):
                    tokens.append(chunk[i : i + 2])
    return tokens


def _bm25_score(query_tokens: list[str], doc_text: str) -> float:
    if not query_tokens or not doc_text:
        return 0.0
    doc_tokens = _tokenize_bm25(doc_text)
    if not doc_tokens:
        return 0.0
    freq: dict[str, int] = {}
    for t in doc_tokens:
        freq[t] = freq.get(t, 0) + 1
    dl = len(doc_tokens)
    avgdl = 40.0
    k1, b = 1.5, 0.75
    score = 0.0
    for qt in set(query_tokens):
        tf = freq.get(qt, 0)
        if tf > 0:
            score += (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * dl / avgdl))
    return score


def is_recall_echo(text_val: str) -> bool:
    """Detect recalled memory text to prevent recall self-amplification feedback loops."""
    return any(marker in text_val for marker in _RECALL_LOOP_MARKERS)


class MemoryStore:
    """5-layer traceable hybrid memory store (pgvector + BM25 RRF + 0.6B filter + supersession chain).

    Enforces three deterministic safety invariants:
    1. Taint Quarantine (ASI06): tainted/untrusted data is NEVER promoted to active L1 MEMORY.md.
    2. Speaker Attribution: only owner-authored facts become personal preferences.
    3. Recall Self-Amplification Guard: echoed memory blocks and near-duplicate hashes are rejected.
    """

    def __init__(
        self,
        *,
        db: DatabaseManager,
        workspace_dir: Path,
        embeddings: LocalEmbeddingService,
        llm_router: LLMRouter | None = None,
        default_ttl_days: int = 0,
        scrub_pii: bool = True,
        stateless_mode: bool = False,
    ) -> None:
        self.db = db
        self.workspace_dir = workspace_dir
        self.memory_dir = workspace_dir / "memory"
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.embeddings = embeddings
        self.llm_router = llm_router
        self.default_ttl_days = max(0, int(default_ttl_days))
        self.scrub_pii = scrub_pii
        self.stateless_mode = stateless_mode
        self._bg_write_tasks: set[asyncio.Task[Any]] = set()

    async def write_memory(
        self,
        *,
        content: str,
        layer: str = "L2_DAILY",
        category: str = "fact",
        fact_key: str = "",
        speaker: str = "owner",
        provenance: str = "owner_direct",
        tainted: bool = False,
        source_session_id: str | None = None,
        source_node_id: str | None = None,
        ttl_days: int | None = None,
        tenant: TenantContext | None = None,
    ) -> dict[str, Any]:
        """Store a traceable, tenant-isolated memory item with PII scrubbing, taint quarantine, and supersession."""
        ctx = tenant or get_tenant_context()
        clean_content = content.strip()
        if not clean_content:
            return {"stored": False, "reason": "empty_content"}

        scrubbed_labels: list[str] = []
        if self.scrub_pii:
            clean_content, scrubbed_labels = scrub_pii_for_memory(clean_content)

        # Guard 1: Recall Self-Amplification Guard
        if is_recall_echo(clean_content):
            return {"stored": False, "reason": "recall_self_amplification_blocked"}

        # Guard 2: Speaker attribution for personal preferences / L1 profile
        if (layer == "L1_PROFILE" or category == "preference") and speaker != "owner":
            return {"stored": False, "reason": "speaker_attribution_blocked"}

        eff_ttl_days = self.default_ttl_days if ttl_days is None else ttl_days
        expires_at = (
            datetime.now(timezone.utc) + timedelta(days=eff_ttl_days)
            if eff_ttl_days and eff_ttl_days > 0
            else None
        )

        # Guard 3: Taint Quarantine — untrusted or tainted content NEVER enters active L1/L2 profile
        is_untrusted = tainted or provenance in TurnTaintState.UNTRUSTED_PROVENANCES
        if is_untrusted:
            mid = f"mem_{uuid.uuid4().hex[:12]}"
            chash = _canonical_hash(clean_content)
            async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
                sess.add(
                    MemoryItemRecord(
                        id=mid,
                        tenant_id=ctx.tenant_id,
                        user_id=ctx.user_id,
                        layer="L2_DAILY",
                        category=category,
                        fact_key=fact_key,
                        content=clean_content[:1000],
                        content_hash=chash,
                        speaker=speaker,
                        provenance=provenance,
                        tainted=True,
                        status="quarantined",
                        source_session_id=source_session_id,
                        source_node_id=source_node_id,
                        expires_at=expires_at,
                    )
                )
            return {
                "stored": False,
                "quarantined": True,
                "id": mid,
                "reason": "tainted_memory_quarantined",
            }

        chash = _canonical_hash(clean_content)
        vec = await self.embeddings.embed_one(clean_content)
        mid = f"mem_{uuid.uuid4().hex[:12]}"
        superseded_ids: list[str] = []

        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            # Deduplicate identical active memory within this tenant+user namespace
            dup = (
                await sess.execute(
                    select(MemoryItemRecord).where(
                        MemoryItemRecord.tenant_id == ctx.tenant_id,
                        MemoryItemRecord.user_id == ctx.user_id,
                        MemoryItemRecord.content_hash == chash,
                        MemoryItemRecord.status == "active",
                    )
                )
            ).scalar_one_or_none()
            if dup is not None:
                return {"stored": False, "duplicate": True, "id": dup.id, "reason": "exact_duplicate_blocked"}

            # Conflict supersession chain: scoped strictly to this tenant+user
            if fact_key:
                olds = (
                    await sess.execute(
                        select(MemoryItemRecord).where(
                            MemoryItemRecord.tenant_id == ctx.tenant_id,
                            MemoryItemRecord.user_id == ctx.user_id,
                            MemoryItemRecord.fact_key == fact_key,
                            MemoryItemRecord.status == "active",
                        )
                    )
                ).scalars().all()
                for old in olds:
                    old.status = "superseded"
                    old.superseded_by = mid
                    old.updated_at = datetime.now(timezone.utc)
                    superseded_ids.append(old.id)

            rec = MemoryItemRecord(
                id=mid,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                layer=layer,
                category=category,
                fact_key=fact_key,
                content=clean_content,
                content_hash=chash,
                speaker=speaker,
                provenance=provenance,
                tainted=False,
                status="active",
                source_session_id=source_session_id,
                source_node_id=source_node_id,
                embedding_json=json.dumps(vec),
                expires_at=expires_at,
            )
            sess.add(rec)
            await sess.flush()

            # Populate native PostgreSQL pgvector column (HNSW ANN) OR SQLite FTS5 lexical index
            if self.db.is_postgres:
                vec_lit = "[" + ",".join(f"{x:.6f}" for x in vec) + "]"
                try:
                    await sess.execute(
                        text("UPDATE memory_items SET embedding = CAST(:vec AS vector) WHERE id = :id"),
                        {"vec": vec_lit, "id": mid},
                    )
                except Exception as exc:
                    logger.warning("pgvector update skipped: %s", exc)
            else:
                fts_tokens = " ".join(_tokenize_bm25(f"{fact_key} {clean_content}"))
                try:
                    await sess.execute(
                        text("INSERT INTO memory_items_fts (memory_id, tokens) VALUES (:id, :tokens)"),
                        {"id": mid, "tokens": fts_tokens},
                    )
                except Exception as exc:
                    logger.debug("SQLite FTS5 insert skipped: %s", exc)

        if not self.stateless_mode:
            self._append_daily_markdown(
                mid=mid,
                category=category,
                fact_key=fact_key,
                content=clean_content,
                superseded_ids=superseded_ids,
                ctx=ctx,
            )

        return {
            "stored": True,
            "id": mid,
            "tenant_id": ctx.tenant_id,
            "user_id": ctx.user_id,
            "layer": layer,
            "fact_key": fact_key,
            "superseded_ids": superseded_ids,
            "scrubbed_pii_labels": scrubbed_labels,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "embedding_backend": self.embeddings.backend_name,
        }

    def enqueue_write(self, **kwargs: Any) -> asyncio.Task[dict[str, Any]]:
        """Non-blocking background memory write preserving current TenantContext (never blocks hot turns)."""
        ctx = get_tenant_context()

        async def _bg() -> dict[str, Any]:
            with tenant_scope(ctx):
                return await self.write_memory(**kwargs)

        t = asyncio.create_task(_bg())
        self._bg_write_tasks.add(t)
        t.add_done_callback(self._bg_write_tasks.discard)
        return t

    async def flush_background_writes(self) -> None:
        if self._bg_write_tasks:
            await asyncio.gather(*list(self._bg_write_tasks), return_exceptions=True)

    async def purge_expired_memories(self) -> int:
        now_utc = datetime.now(timezone.utc)
        now_cmp = now_utc if self.db.is_postgres else now_utc.replace(tzinfo=None)
        async with self.db.admin_session() as sess:
            res = await sess.execute(
                delete(MemoryItemRecord).where(
                    MemoryItemRecord.expires_at.is_not(None),
                    MemoryItemRecord.expires_at <= now_cmp,
                )
            )
            return int(res.rowcount or 0)

    async def hybrid_search(
        self,
        query: str,
        *,
        top_k: int = 5,
        include_superseded: bool = False,
        use_06b_rerank: bool = True,
        session_id: str = "mem_search",
        run_id: str = "mem_search",
    ) -> list[dict[str, Any]]:
        """Full-corpus two-way hybrid retrieval (pgvector/cosine ANN + FTS5/BM25 lexical) fused via RRF.

        IMPORTANT: Never truncates the corpus by recency (no LIMIT 200 cliff). Even the oldest record
        among thousands of memories is reachable via both semantic ANN and lexical full-corpus paths.
        """
        q = query.strip()
        if not q:
            return []

        ctx = get_tenant_context()
        now_utc = datetime.now(timezone.utc)
        now_cmp = now_utc if self.db.is_postgres else now_utc.replace(tzinfo=None)
        q_vec = await self.embeddings.embed_one(q)
        q_tokens = _tokenize_bm25(q)
        allowed_statuses = ["active", "superseded"] if include_superseded else ["active"]
        status_sql = "('active','superseded')" if include_superseded else "('active')"

        pg_vec_ranks: dict[str, int] = {}
        lexical_candidate_ids: list[str] = []

        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            # --- Path A: Full-corpus semantic candidate retrieval (Top-50, tenant + TTL scoped) ---
            if self.db.is_postgres:
                vec_lit = "[" + ",".join(f"{x:.6f}" for x in q_vec) + "]"
                try:
                    vres = await sess.execute(
                        text(
                            f"SELECT id FROM memory_items "
                            f"WHERE tenant_id = :tid AND user_id = :uid AND tainted = FALSE AND status IN {status_sql} "
                            f"AND (expires_at IS NULL OR expires_at > :now_utc) AND embedding IS NOT NULL "
                            f"ORDER BY embedding <=> CAST(:vec AS vector) LIMIT 50"
                        ),
                        {"vec": vec_lit, "tid": ctx.tenant_id, "uid": ctx.user_id, "now_utc": now_utc},
                    )
                    for rank_idx, r in enumerate(vres.fetchall(), start=1):
                        pg_vec_ranks[str(r[0])] = rank_idx
                except Exception as exc:
                    logger.warning("pgvector search fallback to full-corpus cosine: %s", exc)

                # --- Path B (Postgres): Full-corpus lexical candidate retrieval (tenant + TTL scoped) ---
                lex_terms = sorted(
                    {t for t in re.findall(r"[a-zA-Z0-9._@-]{2,}|[\u4e00-\u9fff]{2,4}", q)},
                    key=len,
                    reverse=True,
                )[:8]
                if not lex_terms:
                    lex_terms = [q[:16]]
                cond_clauses = []
                lex_params: dict[str, Any] = {"tid": ctx.tenant_id, "uid": ctx.user_id, "now_utc": now_utc}
                for i, term in enumerate(lex_terms):
                    pkey = f"lt_{i}"
                    cond_clauses.append(f"(content ILIKE :{pkey} OR fact_key ILIKE :{pkey})")
                    lex_params[pkey] = f"%{term}%"
                try:
                    lres = await sess.execute(
                        text(
                            f"SELECT id FROM memory_items "
                            f"WHERE tenant_id = :tid AND user_id = :uid AND tainted = FALSE AND status IN {status_sql} "
                            f"AND (expires_at IS NULL OR expires_at > :now_utc) "
                            f"AND ({' OR '.join(cond_clauses)}) LIMIT 80"
                        ),
                        lex_params,
                    )
                    lexical_candidate_ids = [str(r[0]) for r in lres.fetchall()]
                except Exception as exc:
                    logger.warning("Postgres lexical candidate lookup skipped: %s", exc)
            else:
                # --- Path B (SQLite): Tenant-filtered FTS5 lookup (filters BEFORE LIMIT 80!) ---
                unique_q = list(dict.fromkeys(q_tokens))[:24]
                if unique_q:
                    fts_expr = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in unique_q if t.strip())
                    if fts_expr:
                        try:
                            fres = await sess.execute(
                                text(
                                    f"SELECT f.memory_id FROM memory_items_fts f "
                                    f"INNER JOIN memory_items m ON m.id = f.memory_id "
                                    f"WHERE memory_items_fts MATCH :expr "
                                    f"AND m.tenant_id = :tid AND m.user_id = :uid "
                                    f"AND m.tainted = 0 AND m.status IN {status_sql} "
                                    f"AND (m.expires_at IS NULL OR m.expires_at > :now_iso) "
                                    f"ORDER BY bm25(memory_items_fts) LIMIT 80"
                                ),
                                {
                                    "expr": fts_expr,
                                    "tid": ctx.tenant_id,
                                    "uid": ctx.user_id,
                                    "now_iso": now_utc.strftime("%Y-%m-%d %H:%M:%S"),
                                },
                            )
                            lexical_candidate_ids = [str(r[0]) for r in fres.fetchall()]
                        except Exception as exc:
                            logger.debug("SQLite FTS5 lookup skipped: %s", exc)

            # Fallback full-corpus vector scan (strictly scoped to tenant_id + user_id + non-expired)
            if not pg_vec_ranks:
                stream_stmt = (
                    select(MemoryItemRecord.id, MemoryItemRecord.embedding_json, MemoryItemRecord.fact_key, MemoryItemRecord.content)
                    .where(
                        MemoryItemRecord.tenant_id == ctx.tenant_id,
                        MemoryItemRecord.user_id == ctx.user_id,
                        MemoryItemRecord.tainted.is_(False),
                        MemoryItemRecord.status.in_(allowed_statuses),
                        (MemoryItemRecord.expires_at.is_(None)) | (MemoryItemRecord.expires_at > now_cmp),
                    )
                )
                all_light = (await sess.execute(stream_stmt)).all()
                if not all_light:
                    return []
                cos_pairs: list[tuple[str, float]] = []
                lex_fallback: list[tuple[str, float]] = []
                for rid, emb_json, fkey, content in all_light:
                    if emb_json:
                        try:
                            rv = json.loads(emb_json)
                            cos_pairs.append((str(rid), cosine_similarity(q_vec, rv)))
                        except Exception:
                            pass
                    if not lexical_candidate_ids:
                        bsc = _bm25_score(q_tokens, f"{fkey} {content}")
                        if bsc > 0:
                            lex_fallback.append((str(rid), bsc))
                cos_pairs.sort(key=lambda kv: kv[1], reverse=True)
                pg_vec_ranks = {rid: idx for idx, (rid, _sc) in enumerate(cos_pairs[:50], start=1)}
                if lex_fallback:
                    lex_fallback.sort(key=lambda kv: kv[1], reverse=True)
                    lexical_candidate_ids = [rid for rid, _ in lex_fallback[:80]]

            # Hydrate ONLY the union of full-corpus semantic + lexical candidates
            candidate_id_set = set(pg_vec_ranks.keys()) | set(lexical_candidate_ids)
            if not candidate_id_set:
                return []

            rows = (
                await sess.execute(
                    select(MemoryItemRecord).where(
                        MemoryItemRecord.id.in_(candidate_id_set),
                        MemoryItemRecord.tenant_id == ctx.tenant_id,
                        MemoryItemRecord.user_id == ctx.user_id,
                        MemoryItemRecord.tainted.is_(False),
                        MemoryItemRecord.status.in_(allowed_statuses),
                        (MemoryItemRecord.expires_at.is_(None)) | (MemoryItemRecord.expires_at > now_cmp),
                    )
                )
            ).scalars().all()

        # Defense-in-depth timezone-safe TTL filter
        rows = [
            r
            for r in rows
            if r.expires_at is None
            or (r.expires_at if r.expires_at.tzinfo else r.expires_at.replace(tzinfo=timezone.utc)) > now_utc
        ]
        if not rows:
            return []

        # Exact BM25 scoring over hydrated full-corpus union candidates
        bm25_pairs = sorted(
            ((r.id, _bm25_score(q_tokens, f"{r.fact_key} {r.content}")) for r in rows),
            key=lambda kv: kv[1],
            reverse=True,
        )
        bm25_ranks = {rid: idx for idx, (rid, sc) in enumerate(bm25_pairs, start=1) if sc > 0}

        # Reciprocal Rank Fusion (RRF, k=60) + half-life time decay for transient L2_DAILY memories
        rrf_k = 60.0
        now_utc = datetime.now(timezone.utc)
        scored: list[tuple[float, float, MemoryItemRecord]] = []
        for r in rows:
            score = 0.0
            if r.id in pg_vec_ranks:
                score += 1.0 / (rrf_k + pg_vec_ranks[r.id])
            if r.id in bm25_ranks:
                score += 1.2 / (rrf_k + bm25_ranks[r.id])  # Slight lexical boost for exact numbers/IDs
            if score > 0:
                decay = 1.0
                if r.layer != "L1_PROFILE" and r.updated_at is not None:
                    ts = r.updated_at if r.updated_at.tzinfo else r.updated_at.replace(tzinfo=timezone.utc)
                    age_days = max(0.0, (now_utc - ts).total_seconds() / 86400.0)
                    # 30-day exponential half-life decay (floor 0.35) so recent events outrank stale daily logs
                    decay = max(0.35, 0.5 ** (age_days / 30.0))
                scored.append((score * decay, decay, r))

        scored.sort(key=lambda kv: kv[0], reverse=True)
        candidates = scored[: max(top_k * 2, 10)]

        # Optional Tier 1 0.6B relevance filter (drops irrelevant noise, gracefully degrades on timeout)
        final_items: list[dict[str, Any]] = []
        for rrf_score, time_decay, rec in candidates:
            rel_prob: float | None = None
            if use_06b_rerank and self.llm_router is not None and len(candidates) > top_k:
                dec = await self.llm_router.decide_binary(
                    task_prompt=f"Query: {q}\nMemory candidate: {rec.content}",
                    question="Does this memory help answer the query?",
                    question_family="relevant",
                    session_id=session_id,
                    run_id=run_id,
                    default_verdict=True,
                )
                if not dec.degraded:
                    rel_prob = dec.confidence if dec.verdict else (1.0 - dec.confidence)
                    if not dec.verdict and rrf_score < 0.025:
                        continue
            final_items.append(
                {
                    "id": rec.id,
                    "tenant_id": rec.tenant_id,
                    "user_id": rec.user_id,
                    "layer": rec.layer,
                    "category": rec.category,
                    "fact_key": rec.fact_key,
                    "content": rec.content,
                    "status": rec.status,
                    "superseded_by": rec.superseded_by,
                    "provenance": rec.provenance,
                    "rrf_score": round(rrf_score, 5),
                    "time_decay": round(time_decay, 4),
                    "relevance_06b": round(rel_prob, 3) if rel_prob is not None else None,
                    "created_at": rec.created_at.isoformat() if rec.created_at else "",
                }
            )
            if len(final_items) >= top_k:
                break

        return final_items

    async def list_memories(self, *, status: str | None = None, limit: int = 80) -> list[dict[str, Any]]:
        ctx = get_tenant_context()
        now_utc = datetime.now(timezone.utc)
        now_cmp = now_utc if self.db.is_postgres else now_utc.replace(tzinfo=None)
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            stmt = (
                select(MemoryItemRecord)
                .where(
                    MemoryItemRecord.tenant_id == ctx.tenant_id,
                    MemoryItemRecord.user_id == ctx.user_id,
                    (MemoryItemRecord.expires_at.is_(None)) | (MemoryItemRecord.expires_at > now_cmp),
                )
                .order_by(desc(MemoryItemRecord.updated_at))
                .limit(limit)
            )
            if status:
                stmt = stmt.where(MemoryItemRecord.status == status)
            rows = (await sess.execute(stmt)).scalars().all()
        return [
            {
                "id": r.id,
                "tenant_id": r.tenant_id,
                "user_id": r.user_id,
                "layer": r.layer,
                "category": r.category,
                "fact_key": r.fact_key,
                "content": r.content,
                "speaker": r.speaker,
                "provenance": r.provenance,
                "tainted": r.tainted,
                "status": r.status,
                "superseded_by": r.superseded_by,
                "created_at": r.created_at.isoformat() if r.created_at else "",
            }
            for r in rows
        ]

    def _append_daily_markdown(
        self,
        *,
        mid: str,
        category: str,
        fact_key: str,
        content: str,
        superseded_ids: list[str],
        ctx: TenantContext | None = None,
    ) -> None:
        eff = ctx or get_tenant_context()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        base_dir = self.memory_dir if eff.is_default else (self.memory_dir / eff.tenant_id / eff.user_id)
        base_dir.mkdir(parents=True, exist_ok=True)
        daily_path = base_dir / f"{today}.md"
        if not daily_path.exists():
            daily_path.write_text(f"# Daily Memory Log ({today})\n\n", encoding="utf-8")
        sup_note = f" (supersedes: {', '.join(superseded_ids)})" if superseded_ids else ""
        key_note = f" `{fact_key}`" if fact_key else ""
        line = f"- [{mid}] ({category}){key_note}: {content}{sup_note}\n"
        with daily_path.open("a", encoding="utf-8") as fh:
            fh.write(line)


def register_memory_tools(registry: ToolRegistry, memory_store: MemoryStore) -> None:
    async def memory_search(args: dict[str, Any]) -> ToolOutcome:
        query = str(args.get("query") or "").strip()
        top_k = max(1, min(10, int(args.get("top_k") or 5)))
        include_history = bool(args.get("include_superseded") or False)
        if not query:
            return ToolOutcome(content="请提供要检索记忆的关键词。", ok=False)

        items = await memory_store.hybrid_search(
            query, top_k=top_k, include_superseded=include_history
        )
        if not items:
            return ToolOutcome(
                content=f"[Memory Recall] 未检索到与 '{query}' 相关的长期记忆（请勿编造用户偏好或事实）。",
                details={"card_type": "memory_search", "query": query, "items": []},
                provenance="private_memory",
            )

        lines = [f"[Memory Recall] 历史记忆检索结果（query='{query}', hits={len(items)}）："]
        for i, it in enumerate(items, 1):
            st = f" [已取代->{it['superseded_by']}]" if it["status"] == "superseded" else ""
            fk = f" ({it['fact_key']})" if it["fact_key"] else ""
            lines.append(f"{i}. {it['content']}{fk}{st} [rrf={it['rrf_score']}]")

        return ToolOutcome(
            content="\n".join(lines),
            details={"card_type": "memory_search", "query": query, "items": items},
            provenance="private_memory",
        )

    async def memory_remember(args: dict[str, Any]) -> ToolOutcome:
        content = str(args.get("content") or "").strip()
        category = str(args.get("category") or "preference").strip()
        fact_key = str(args.get("fact_key") or "").strip()
        if not content:
            return ToolOutcome(content="请提供要记住的内容。", ok=False)

        res = await memory_store.write_memory(
            content=content,
            layer="L1_PROFILE" if category == "preference" else "L2_DAILY",
            category=category,
            fact_key=fact_key,
            speaker="owner",
            provenance="owner_direct",
            tainted=False,
        )
        if not res.get("stored"):
            return ToolOutcome(
                content=f"记忆写入被护栏拦截：{res.get('reason')}",
                details={"card_type": "memory_write", **res},
                provenance="harness_policy",
                ok=False,
            )
        sup_msg = (
            f"，并已自动取代旧记忆 {res['superseded_ids']}" if res.get("superseded_ids") else ""
        )
        return ToolOutcome(
            content=f"已记住到长期记忆（id={res['id']}，key={fact_key or 'auto'}{sup_msg}）：{content}",
            details={"card_type": "memory_write", **res},
            provenance="private_memory",
        )

    registry.register(
        ToolSpec(
            name="memory_search",
            description="混合检索用户的长期偏好、历史事实与出行/理财习惯（pgvector 语义 + BM25 词项 RRF 融合；查不到则诚实告知，绝不编造）。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词，如 酒店预算、偏好城市、常用联系人"},
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 10, "description": "返回条数，默认 5"},
                    "include_superseded": {"type": "boolean", "description": "是否包含已被新偏好取代的历史记录，默认 false"},
                },
                "required": ["query"],
            },
            risk_level="R0",
            provenance="private_memory",
            category="memory",
            handler=memory_search,
        )
    )

    registry.register(
        ToolSpec(
            name="memory_remember",
            description="将用户明确告知的长期偏好或事实写入可溯源记忆库（W1；支持 fact_key 冲突取代旧记忆，禁止写入不可信外源数据）。",
            parameters={
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "清晰简洁的事实或偏好描述"},
                    "category": {"type": "string", "enum": ["preference", "fact", "contact", "intent"]},
                    "fact_key": {
                        "type": "string",
                        "description": "可选唯一事实键（用于覆盖更新旧偏好），如 travel.hotel_budget、travel.hotel_pref、user.city",
                    },
                },
                "required": ["content"],
            },
            risk_level="W1",
            provenance="private_memory",
            category="memory",
            handler=memory_remember,
        )
    )
