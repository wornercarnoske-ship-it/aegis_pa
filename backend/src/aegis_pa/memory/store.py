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
from aegis_pa.db.models import MemoryItemRecord, SessionNodeRecord
from aegis_pa.harness.safety import TurnTaintState, scrub_pii_for_memory
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.llm.embeddings import LocalEmbeddingService, cosine_similarity
from aegis_pa.llm.router import LLMRouter
from aegis_pa.memory.common import unshadowed_memory
from aegis_pa.memory.markdown_memory import (
    STATE,
    MarkdownMemory,
    parse_state,
    readable_path,
    time_weight,
)
from aegis_pa.memory.notebook import DocumentProfiles
from aegis_pa.memory.vector_backend import VectorUnavailable, vector_target
from aegis_pa.memory.vector_sync import backfill_daily, cleanup_one, queue_cleanup
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry, ToolSpec
from aegis_pa.tenancy import TenantContext, get_tenant_context, tenant_scope
from aegis_pa.text_terms import identifiers, normalized, query_terms
from aegis_pa.text_terms import terms as _tokenize_bm25

logger = logging.getLogger(__name__)

# Markers indicating text came from prior memory recall (Recall Self-Amplification Guard)
_RECALL_LOOP_MARKERS = (
    "[MEMORY.md]",
    "[USER.md]",
    "[Memory Topic]",
    "[Memory Recall]",
    "[Earlier conversation summary]",
    "历史记忆检索结果",
    "已记住到长期记忆",
)


def _canonical_hash(text_val: str) -> str:
    norm = re.sub(r"\s+", " ", text_val.strip().lower())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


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
        vector_backend=None,
    ) -> None:
        self.db = db
        self.direct = db.personal_memory_mode == "direct"
        self.vector_backend = (
            vector_backend if hasattr(vector_backend, "memory_collection") else None
        )
        self.workspace_dir = workspace_dir
        self.artifacts = DatabaseArtifactStore(db)
        self.markdown = MarkdownMemory(self.artifacts)
        self.retrieval = None
        self.embeddings = embeddings
        self.llm_router = llm_router
        self.default_ttl_days = max(0, int(default_ttl_days))
        self.scrub_pii = scrub_pii
        self.stateless_mode = stateless_mode
        from aegis_pa.memory.profiles import Profiles

        self.profile_service = (
            DocumentProfiles(db) if self.direct else Profiles(db, self.vector_backend)
        )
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
        space = vec = None
        if not self.direct:
            space, vectors = await self.embeddings.embed_with_space([clean_content])
            vec = vectors[0]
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
                return {
                    "stored": False,
                    "duplicate": True,
                    "id": dup.id,
                    "reason": "exact_duplicate_blocked",
                }

            # Conflict supersession chain: scoped strictly to this tenant+user
            if fact_key:
                olds = (
                    (
                        await sess.execute(
                            select(MemoryItemRecord).where(
                                MemoryItemRecord.tenant_id == ctx.tenant_id,
                                MemoryItemRecord.user_id == ctx.user_id,
                                MemoryItemRecord.fact_key == fact_key,
                                MemoryItemRecord.status == "active",
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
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
                search_terms=" ".join(_tokenize_bm25(f"{fact_key} {clean_content}")),
                speaker=speaker,
                provenance=provenance,
                tainted=False,
                status="active",
                source_session_id=source_session_id,
                source_node_id=source_node_id,
                embedding_json=None if self.direct or self.vector_backend else json.dumps(vec),
                pg_vector_target=(
                    vector_target(None, self.embeddings)
                    if not self.direct
                    and not self.vector_backend
                    and space == self.embeddings.space
                    else None
                ),
                expires_at=expires_at,
            )
            sess.add(rec)
            await sess.flush()

            if not self.direct and self.db.is_postgres and not self.vector_backend:
                vec_lit = "[" + ",".join(f"{x:.6f}" for x in vec) + "]"
                try:
                    await sess.execute(
                        text(
                            "UPDATE memory_items SET embedding = CAST(:vec AS vector) "
                            "WHERE id = :id AND tenant_id = :tid AND user_id = :uid"
                        ),
                        {"vec": vec_lit, "id": mid, "tid": ctx.tenant_id, "uid": ctx.user_id},
                    )
                except Exception as exc:
                    logger.warning("pgvector update skipped: %s", exc)
            if not self.db.is_postgres:
                fts_tokens = rec.search_terms
                try:
                    await sess.execute(
                        text(
                            "INSERT INTO memory_items_fts (memory_id, tokens) VALUES (:id, :tokens)"
                        ),
                        {"id": mid, "tokens": fts_tokens},
                    )
                except Exception as exc:
                    logger.debug("SQLite FTS5 insert skipped: %s", exc)

        # The committed row is the durable request for the indexer. An interrupted
        # fast path can be retried by the journal without creating another item.
        if not self.direct and self.vector_backend:
            try:
                await backfill_daily(
                    self.db,
                    self.vector_backend,
                    self.embeddings,
                    item_id=mid,
                    batch=(space, vectors),
                    tenant=ctx,
                )
            except Exception:
                logger.warning("Daily vector deferred for %s", mid, exc_info=True)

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
        ctx = get_tenant_context()
        async with self.db.session() as sess:
            removed = (
                await sess.scalars(
                    delete(MemoryItemRecord)
                    .where(
                        MemoryItemRecord.tenant_id == ctx.tenant_id,
                        MemoryItemRecord.user_id == ctx.user_id,
                        MemoryItemRecord.expires_at.is_not(None),
                        MemoryItemRecord.expires_at <= now_cmp,
                    )
                    .returning(MemoryItemRecord)
                )
            ).all()
            pending = []
            for item in removed:
                pending.extend(await queue_cleanup(sess, self.vector_backend, item, 0))
                if not self.db.is_postgres:
                    await sess.execute(
                        text("DELETE FROM memory_items_fts WHERE memory_id=:id"), {"id": item.id}
                    )
        for key in pending:
            if key:
                await cleanup_one(self.db, self.vector_backend, key=key)
        return len(removed)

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
        from aegis_pa.harness.observability import ctx_session_id
        from aegis_pa.memory.contracts import Query

        q = query.strip()
        if not _tokenize_bm25(q):
            return []
        # This is a compatibility API for the legacy indexed corpus, never
        # use direct Markdown profiles as a source for that index.
        if self.direct:
            return await self._daily_search(
                q,
                top_k=top_k,
                include_superseded=include_superseded,
                use_06b_rerank=use_06b_rerank,
                session_id=session_id,
                run_id=run_id,
            )
        context = ctx_session_id.get() if session_id == "mem_search" else session_id
        profiles = (
            [] if include_superseded else await self.profile_service.list("session:" + context)
        )
        keys = {p["fact_key"] for p in profiles}
        matches = []
        tokens = query_terms(q)
        for p in profiles:
            label = p["fact_key"]
            score = _bm25_score(tokens, p["fact_key"] + " " + label + " " + p["value"])
            if score:
                matches.append(
                    dict(
                        id=p["id"],
                        fact_key=p["fact_key"],
                        content=p["value"],
                        layer="L1_PROFILE",
                        category="preference",
                        status="active",
                        rrf_score=None,
                        profile_score=score,
                        time_decay=1.0,
                        provenance="owner_direct",
                        superseded_by=None,
                    )
                )
        codes = identifiers(q)
        if codes:
            matches = [m for m in matches if codes <= identifiers(m["content"])]
        matches.sort(key=lambda v: v["profile_score"], reverse=True)
        if matches:
            return matches[:top_k]

        hits = []
        if self.retrieval is not None and not include_superseded:
            result = await self.retrieval.search(
                Query(query=q[:2000], k=min(top_k, 6), rerank=use_06b_rerank), track=False
            )
            for hit in result["hits"]:
                hits.append(
                    {
                        **hit,
                        "content": hit["excerpt"],
                        "layer": "L2_DAILY",
                        "status": "active",
                        "fact_key": "",
                        "provenance": "private_memory",
                        "superseded_by": None,
                    }
                )
        if hits and not include_superseded and self.retrieval is not None:
            items = hits
        else:
            daily = await self._daily_search(
                q,
                top_k=top_k,
                include_superseded=include_superseded,
                use_06b_rerank=use_06b_rerank,
                session_id=session_id,
                run_id=run_id,
            )
            combined = [x for x in daily if x["fact_key"] not in keys] + hits
            combined.sort(
                key=lambda x: (normalized(q) in normalized(x["content"]), x["rrf_score"]),
                reverse=True,
            )
            items = matches + combined
        if hits:
            # 日常事实重排也可能跨过撤权时刻，返回前再次核对证据版本。
            from aegis_pa.db.memory import Segment, Source

            async with self.db.session() as db:
                visible = set(
                    await db.scalars(
                        select(Segment.id)
                        .join(
                            Source,
                            Source.id == Segment.source_id,
                        )
                        .where(
                            *Source.scope(),
                            *Segment.scope(),
                            Source.status != "revoked",
                            Segment.revision == Source.revision,
                            Segment.id.in_([h["id"] for h in hits]),
                        )
                    )
                )
            items = [i for i in items if not i.get("source_id") or i["id"] in visible]
        items = items[:top_k]
        await self.markdown.recall(
            key
            for item in items
            if item["layer"] != "L1_PROFILE"
            for key in (item["id"], item.get("source_id"))
            if key
        )
        return items

    async def _daily_search(
        self,
        query: str,
        *,
        top_k: int,
        include_superseded: bool,
        use_06b_rerank: bool,
        session_id: str,
        run_id: str,
    ) -> list[dict[str, Any]]:
        """在当前租户内融合子串、词项、向量和会话压缩摘要命中。"""
        q = query.strip()
        if not _tokenize_bm25(q):
            return []

        ctx = get_tenant_context()
        now_utc = datetime.now(timezone.utc)
        now_cmp = now_utc if self.db.is_postgres else now_utc.replace(tzinfo=None)
        q_tokens = query_terms(q)
        allowed_statuses = ["active", "superseded"] if include_superseded else ["active"]
        status_sql = "('active','superseded')" if include_superseded else "('active')"

        m, n = MemoryItemRecord, SessionNodeRecord
        base = select(m.id).where(
            m.tenant_id == ctx.tenant_id,
            m.user_id == ctx.user_id,
            m.tainted.is_(False),
            m.status.in_(allowed_statuses),
            unshadowed_memory(),
            (m.expires_at.is_(None)) | (m.expires_at > now_cmp),
        )
        async with self.db.session() as sess:
            if not await sess.scalar(base.limit(1)):
                return []
        if not self.direct:
            q_space, (q_vec,) = await self.embeddings.embed_with_space([q])
        daily_degraded = False
        vector_ranks: dict[str, int] = {}
        lexical_candidate_ids: list[str] = []

        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            # --- Path A: Full-corpus semantic candidate retrieval (Top-50, tenant + TTL scoped) ---
            if self.direct:
                use_06b_rerank = False
            elif self.vector_backend:
                try:
                    ranked = await self.vector_backend.search(
                        db=sess, base=base, space="daily:" + q_space, vector=q_vec, limit=50
                    )
                    vector_ranks = {rid: idx for idx, rid in enumerate(ranked, 1)}
                except VectorUnavailable:
                    daily_degraded = True
                    logger.warning("Daily search limited to scoped SQL evidence")
            elif self.db.is_postgres:
                vec_lit = "[" + ",".join(f"{x:.6f}" for x in q_vec) + "]"
                try:
                    vres = await sess.execute(
                        text(
                            f"SELECT id FROM memory_items "
                            f"WHERE tenant_id = :tid AND user_id = :uid AND tainted = FALSE AND status IN {status_sql} "
                            f"AND (expires_at IS NULL OR expires_at > :now_utc) AND embedding IS NOT NULL AND pg_vector_target=:target "
                            f"ORDER BY (embedding <=> CAST(:vec AS vector)) + 0 LIMIT 50"
                        ),
                        {
                            "vec": vec_lit,
                            "tid": ctx.tenant_id,
                            "uid": ctx.user_id,
                            "now_utc": now_utc,
                            "target": vector_target(None, self.embeddings),
                        },
                    )
                    for rank_idx, r in enumerate(vres.fetchall(), start=1):
                        vector_ranks[str(r[0])] = rank_idx
                except Exception as exc:
                    logger.warning("pgvector search fallback to full-corpus cosine: %s", exc)

            if self.db.is_postgres:
                # --- Path B (Postgres): Full-corpus lexical candidate retrieval (tenant + TTL scoped) ---
                lex_terms = sorted(set(q_tokens), key=lambda t: (-len(t), t))[:12]
                cond_clauses = []
                lex_params: dict[str, Any] = {
                    "tid": ctx.tenant_id,
                    "uid": ctx.user_id,
                    "now_utc": now_utc,
                }
                for i, term in enumerate(lex_terms):
                    pkey = f"lt_{i}"
                    cond_clauses.append(f"(content ILIKE :{pkey} OR fact_key ILIKE :{pkey})")
                    lex_params[pkey] = "%" + term.replace("_", r"\_") + "%"
                lex_params["words"] = " | ".join("'" + t + "'" for t in lex_terms)
                try:
                    lres = await sess.execute(
                        text(
                            f"SELECT id FROM memory_items "
                            f"WHERE tenant_id = :tid AND user_id = :uid AND tainted = FALSE AND status IN {status_sql} "
                            f"AND (expires_at IS NULL OR expires_at > :now_utc) "
                            "AND (to_tsvector('simple',search_terms) @@ to_tsquery('simple',:words) "
                            f"OR (search_terms IS NULL AND ({' OR '.join(cond_clauses)}))) "
                            "ORDER BY ts_rank_cd(to_tsvector('simple',search_terms), "
                            "to_tsquery('simple',:words)) DESC NULLS LAST, id LIMIT 80"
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
                    fts_expr = " OR ".join(
                        f'"{t.replace(chr(34), "")}"' for t in unique_q if t.strip()
                    )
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
            if not self.direct and not vector_ranks and not self.vector_backend:
                stream_stmt = select(
                    MemoryItemRecord.id,
                    MemoryItemRecord.embedding_json,
                    MemoryItemRecord.fact_key,
                    MemoryItemRecord.content,
                    MemoryItemRecord.pg_vector_target,
                ).where(
                    MemoryItemRecord.tenant_id == ctx.tenant_id,
                    MemoryItemRecord.user_id == ctx.user_id,
                    MemoryItemRecord.tainted.is_(False),
                    MemoryItemRecord.status.in_(allowed_statuses),
                    unshadowed_memory(),
                    (MemoryItemRecord.expires_at.is_(None))
                    | (MemoryItemRecord.expires_at > now_cmp),
                )
                all_light = (await sess.execute(stream_stmt)).all()
                if not all_light:
                    return []
                cos_pairs: list[tuple[str, float]] = []
                lex_fallback: list[tuple[str, float]] = []
                target = vector_target(None, self.embeddings)
                for rid, emb_json, fkey, content, stored_target in all_light:
                    if emb_json and stored_target == target and q_space == self.embeddings.space:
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
                vector_ranks = {rid: idx for idx, (rid, _sc) in enumerate(cos_pairs[:50], start=1)}
                if lex_fallback:
                    lex_fallback.sort(key=lambda kv: kv[1], reverse=True)
                    lexical_candidate_ids = [rid for rid, _ in lex_fallback[:80]]

            exact = list(
                await sess.scalars(
                    base.where(m.content.icontains(q, autoescape=True))
                    .order_by(m.updated_at.desc(), m.id)
                    .limit(30)
                )
            )
            summaries = (
                select(n.session_id)
                .where(
                    n.tenant_id == ctx.tenant_id,
                    n.user_id == ctx.user_id,
                    n.node_type == "compaction",
                    n.tainted.is_(False),
                    n.content.icontains(q, autoescape=True),
                )
                .order_by(n.created_at.desc())
                .limit(10)
            )
            nearby = list(
                await sess.scalars(
                    base.where(m.source_session_id.in_(summaries))
                    .order_by(m.updated_at.desc(), m.id)
                    .limit(30)
                )
            )
            candidate_id_set = (
                set(vector_ranks) | set(lexical_candidate_ids) | set(exact) | set(nearby)
            )
            if not candidate_id_set:
                return []

            rows = (
                (
                    await sess.execute(
                        select(MemoryItemRecord).where(
                            MemoryItemRecord.id.in_(candidate_id_set),
                            MemoryItemRecord.tenant_id == ctx.tenant_id,
                            MemoryItemRecord.user_id == ctx.user_id,
                            MemoryItemRecord.tainted.is_(False),
                            MemoryItemRecord.status.in_(allowed_statuses),
                            unshadowed_memory(),
                            (MemoryItemRecord.expires_at.is_(None))
                            | (MemoryItemRecord.expires_at > now_cmp),
                        )
                    )
                )
                .scalars()
                .all()
            )

        # Defense-in-depth timezone-safe TTL filter
        rows = [
            r
            for r in rows
            if r.expires_at is None
            or (r.expires_at if r.expires_at.tzinfo else r.expires_at.replace(tzinfo=timezone.utc))
            > now_utc
        ]
        if not rows:
            return []

        codes = identifiers(q)
        if codes:
            rows = [r for r in rows if codes <= identifiers(r.content)]
        # Exact BM25 scoring over hydrated full-corpus union candidates
        bm25_pairs = sorted(
            ((r.id, _bm25_score(q_tokens, f"{r.fact_key} {r.content}")) for r in rows),
            key=lambda kv: kv[1],
            reverse=True,
        )
        bm25_ranks = {rid: idx for idx, (rid, sc) in enumerate(bm25_pairs, start=1) if sc > 0}

        # Reciprocal Rank Fusion (RRF, k=60) + half-life time decay for transient L2_DAILY memories
        from aegis_pa.memory.retrieval import rrf_scores

        scores = rrf_scores(exact, bm25_ranks, vector_ranks, nearby)
        now_utc = datetime.now(timezone.utc)
        scored: list[tuple[float, float, MemoryItemRecord]] = []
        recalled = parse_state(await self.artifacts.get_text(STATE))["last_recalled_at"]
        for r in rows:
            score = scores[r.id]
            if score > 0:
                decay = time_weight(
                    r.layer,
                    r.updated_at,
                    now=now_utc,
                    last_recalled_at=recalled.get(r.id),
                    status=r.status,
                )
                scored.append((score * decay, decay, r))

        scored.sort(key=lambda kv: (kv[2].id in exact, kv[0]), reverse=True)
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
                    "vector_degraded": daily_degraded,
                    "relevance_06b": round(rel_prob, 3) if rel_prob is not None else None,
                    "created_at": rec.created_at.isoformat() if rec.created_at else "",
                }
            )
            if len(final_items) >= top_k:
                break

        if final_items:
            # 模型重排前后都检查权限。时间可能已跨过 TTL。
            async with self.db.session() as sess:
                visible = set(
                    await sess.scalars(
                        base.where(
                            m.id.in_([x["id"] for x in final_items]),
                            (m.expires_at.is_(None)) | (m.expires_at > datetime.now(timezone.utc)),
                        )
                    )
                )
            final_items = [x for x in final_items if x["id"] in visible]
        return final_items

    async def list_memories(
        self, *, status: str | None = None, limit: int = 80
    ) -> list[dict[str, Any]]:
        ctx = get_tenant_context()
        now_utc = datetime.now(timezone.utc)
        now_cmp = now_utc if self.db.is_postgres else now_utc.replace(tzinfo=None)
        async with self.db.session(tenant_id=ctx.tenant_id, user_id=ctx.user_id) as sess:
            stmt = (
                select(MemoryItemRecord)
                .where(
                    MemoryItemRecord.tenant_id == ctx.tenant_id,
                    MemoryItemRecord.user_id == ctx.user_id,
                    unshadowed_memory(),
                    (MemoryItemRecord.expires_at.is_(None))
                    | (MemoryItemRecord.expires_at > now_cmp),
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


def register_memory_tools(registry: ToolRegistry, memory_store: MemoryStore) -> None:
    async def memory_search(args: dict[str, Any]) -> ToolOutcome:
        query = str(args.get("query") or "").strip()
        top_k = max(1, min(10, int(args.get("top_k") or 5)))
        include_history = bool(args.get("include_superseded") or False)
        if not query:
            return ToolOutcome(content="请提供要检索记忆的关键词。", ok=False)

        revision = await memory_store.markdown.revision()
        items = await memory_store.hybrid_search(
            query, top_k=top_k, include_superseded=include_history
        )
        if revision != await memory_store.markdown.revision():
            return ToolOutcome(
                "来源已撤销或更新，请重新检索。", ok=False, provenance="private_memory"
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
            source = ""
            if it.get("source_id"):
                source = f" [{it['title']} {it['start_ms']}–{it['end_ms']} ms，证据 {it['id']}]"
            lines.append(f"{i}. {it['content']}{fk}{st}{source} [rrf={it['rrf_score']}]")

        return ToolOutcome(
            content="\n".join(lines),
            details={"card_type": "memory_search", "query": query, "items": items},
            provenance="private_memory",
        )

    async def memory_read_topic(args: dict[str, Any]) -> ToolOutcome:
        try:
            path = readable_path(args.get("path"))
        except ValueError as exc:
            return ToolOutcome(content=str(exc), ok=False)
        start = args.get("start_line", 1)
        limit = args.get("limit", 120)
        headings = args.get("headings_only", False)
        if (
            type(start) is not int
            or start < 1
            or type(limit) is not int
            or not 1 <= limit <= 200
            or type(headings) is not bool
        ):
            return ToolOutcome(content="请检查起始行、读取行数和标题选项。", ok=False)
        docs = await memory_store.artifacts.get_texts((path, STATE))
        state = parse_state(docs.get(STATE))
        doc = docs.get(path)
        if state["review"]:
            return ToolOutcome("来源已变更，专题等待复核。", ok=False, provenance="private_memory")
        if doc is None:
            return ToolOutcome(content="没有可读取的专题。", ok=False)
        lines = doc.splitlines()
        page = []
        for number, line in enumerate(lines[start - 1 :], start):
            if headings and not re.match(r"^#{1,6}\s", line):
                continue
            page.append({"line": number, "text": line})
            if len(page) == limit:
                break
        await memory_store.markdown.recall([path])
        if await memory_store.markdown.revision() != state.get("revision", 0):
            return ToolOutcome("专题的来源已变更。", ok=False, provenance="private_memory")
        body = "\n".join(f"{r['line']}. {r['text']}" for r in page)
        return ToolOutcome(
            content=f"[Memory Topic] {path}\n{body}",
            details={"path": path, "lines": page, "total_lines": len(lines)},
            provenance="private_memory",
        )

    async def memory_remember(args: dict[str, Any]) -> ToolOutcome:
        content = str(args.get("content") or "").strip()
        category = str(args.get("category") or "preference").strip()
        fact_key = str(args.get("fact_key") or "").strip()
        if not content:
            return ToolOutcome(content="请提供要记住的内容。", ok=False)

        source = args.get("_source_node_id")
        sid = args.get("_source_session_id")
        ctx = get_tenant_context()
        node = SessionNodeRecord
        if not source or not sid:
            return ToolOutcome(content="缺少用户原话，未保存。", ok=False)
        async with memory_store.db.session() as db:
            prompt = await db.scalar(
                select(node.content).where(
                    node.tenant_id == ctx.tenant_id,
                    node.user_id == ctx.user_id,
                    node.session_id == sid,
                    node.id == source,
                    node.role == "user",
                    node.provenance == "owner_direct",
                    node.tainted.is_(False),
                )
            )
        if not prompt or is_recall_echo(prompt):
            return ToolOutcome(content="未通过本人原话校验，未保存。", ok=False)
        from aegis_pa.memory.notebook import source as trusted_source

        async with memory_store.db.session() as db:
            try:
                await trusted_source(db, source)
            except ValueError:
                return ToolOutcome(content="来源不可用或含外部数据。", ok=False)
        from aegis_pa.assistant.direct_memory import PROMPT, Action
        from aegis_pa.memory.model import decide_json

        action = await decide_json(
            memory_store.llm_router,
            "personal_memory",
            PROMPT,
            dict(request=scrub_pii_for_memory(prompt)[0], records={}),
            Action,
        )
        if action.op not in {"set", "add", "budget_unit"} or not action.value:
            return ToolOutcome(content="未确认保存意愿或范围，未保存。", ok=False)
        content = action.value
        fact_key = action.key
        category = "fact" if action.op == "add" else "preference"
        if category == "preference":
            from aegis_pa.memory.contracts import Preference

            context = "default"
            try:
                entry = await memory_store.profile_service.write(
                    Preference(fact_key=fact_key, value=content, context=context),
                    source_node=source,
                )
            except ValueError:
                return ToolOutcome(content="无法核实本人偏好，未保存。", ok=False)
            # Echo the persisted, scrubbed value, including any unit the owner
            # actually supplied. The proposal and the active profile are distinct.
            value = entry["value"]
            if entry["status"] == "candidate":
                receipt = f"已将「{value}」记录为待确认偏好，尚未生效。"
            else:
                receipt = f"已保存本人偏好「{value}」。"
            return ToolOutcome(
                content=receipt,
                details={"card_type": "memory_write", "standalone": not action.also, **entry},
                provenance="private_memory",
            )
        res = await memory_store.write_memory(
            content=content,
            layer="L2_DAILY",
            category=category,
            fact_key=fact_key,
            speaker="owner",
            provenance="owner_direct",
            tainted=False,
            source_session_id=sid,
            source_node_id=source,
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
            content=f"已记住到长期记忆（id={res['id']}，key={fact_key or 'auto'}{sup_msg}）。",
            details={"card_type": "memory_write", **res},
            provenance="private_memory",
        )

    registry.direct_memory = memory_store.direct
    if memory_store.direct:
        from aegis_pa.memory.document_tools import register_reads

        register_reads(registry, memory_store)
        return
    if not memory_store.direct:
        registry.register(
            ToolSpec(
                name="memory_read_topic",
                description="从 MEMORY.md 指向的专题读取项目或人物背景。仅在用户明确回查旧资料时读取 archive/。",
                parameters={
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "topics/ 或 archive/ 下的 .md 路径",
                        },
                        "start_line": {"type": "integer", "minimum": 1, "default": 1},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 120},
                        "headings_only": {"type": "boolean", "default": False},
                    },
                    "required": ["path"],
                },
                risk_level="R0",
                provenance="private_memory",
                category="memory",
                handler=memory_read_topic,
            )
        )

        registry.register(
            ToolSpec(
                name="memory_search",
                description="混合检索用户的长期偏好、历史事实和会议原话，返回命中的会议出处（pgvector 语义 + BM25 词项 RRF 融合；查不到则诚实告知，绝不编造）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "检索关键词，如 酒店预算、偏好城市、常用联系人",
                        },
                        "top_k": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 10,
                            "description": "返回条数，默认 5",
                        },
                        "include_superseded": {
                            "type": "boolean",
                            "description": "是否包含已被新偏好取代的历史记录，默认 false",
                        },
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
                    "content": {
                        "type": "string",
                        "description": "逐字摘录本人本轮给出的事实或偏好，保留数值和单位，不补充原文没有的条件。",
                    },
                    "category": {
                        "type": "string",
                        "enum": ["preference", "fact", "contact", "intent"],
                    },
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
