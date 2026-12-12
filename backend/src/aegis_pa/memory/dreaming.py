from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import desc, select

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import MemoryItemRecord, SessionNodeRecord
from aegis_pa.harness.safety import TurnTaintState
from aegis_pa.infra.artifact_store import DatabaseArtifactStore
from aegis_pa.llm.router import LLMRouter
from aegis_pa.tenancy import get_tenant_context
from aegis_pa.memory.store import MemoryStore, is_recall_echo
from aegis_pa.runtime.context_projector import ContextProjector

logger = logging.getLogger(__name__)

# Deterministic preference extractors (0 LLM tax, 100% traceable, exact numbers preserved)
_PREF_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "travel.hotel_budget",
        "preference",
        re.compile(r"(?:酒店|住宿).{0,16}(?:预算|封顶|不超过|以内|上限)\s*(?:为|是|改到|降到|提高到)?\s*(\d{2,5})\s*元?"),
    ),
    (
        "travel.hotel_brand",
        "preference",
        re.compile(r"(?:以前|平时|喜欢|偏好|现在)(?:住|选)\s*(万豪|希尔顿|亚朵|全季|桔子水晶|汉庭|洲际|凯悦|丽思卡尔顿)"),
    ),
    (
        "user.city",
        "preference",
        re.compile(r"(?:我|目前|现在)(?:常驻|住在|搬到|定居在)\s*(北京|上海|深圳|广州|杭州|成都|南京|武汉|西安|香港|东京|新加坡)"),
    ),
    (
        "travel.room_pref",
        "preference",
        re.compile(r"(?:偏好|喜欢|要求)(?:住)?(大床房|双床房|无烟房|不抽烟|延迟退房|可带宠物|安静楼层)"),
    ),
    (
        "finance.watchlist",
        "preference",
        re.compile(r"(?:关注|自选股|持仓)(?:股票)?(?:有|是|加入)?\s*([A-Z]{2,5}|\d{6}|茅台|腾讯|苹果|英伟达|特斯拉)"),
    ),
]


class DreamingEngine:
    """Three-stage offline memory consolidation engine (Light -> REM -> Deep).

    Enforces:
    - Taint exclusion: tainted turns/nodes NEVER promote into L1 MEMORY.md.
    - Speaker attribution: only role=='user' & provenance=='owner_direct' nodes are eligible.
    - Recall self-amplification guard: echoed recall text is skipped.
    - Conflict supersession: newer owner preferences supersede older memories on the same fact_key.
    - Optimistic content-hash lock when updating workspace/MEMORY.md + audit Diff in workspace/DREAMS.md.
    """

    def __init__(
        self,
        *,
        db: DatabaseManager,
        memory_store: MemoryStore,
        projector: ContextProjector,
        workspace_dir: Path,
        llm_router: LLMRouter | None = None,
    ) -> None:
        self.db = db
        self.memory_store = memory_store
        self.projector = projector
        self.workspace_dir = workspace_dir
        self.llm_router = llm_router
        self.artifacts = projector.artifact_store or DatabaseArtifactStore(db, local_fallback_dir=workspace_dir)
        self._legacy_files = projector.artifact_store is None and not memory_store.stateless_mode

    async def _save_document(self, key: str, text: str, previous: str | None) -> bool:
        expected = hashlib.sha256(previous.encode()).hexdigest() if previous is not None else ""
        saved, _ = await self.artifacts.put_text(key, text, expected_sha256=expected)
        if saved and self._legacy_files and get_tenant_context().is_default:
            (self.workspace_dir / key).write_text(text, encoding="utf-8")
        return saved

    async def run_consolidation(
        self,
        *,
        lookback_nodes: int = 120,
        use_llm_extractor: bool = True,
    ) -> dict[str, Any]:
        """Run Light -> REM -> Deep offline consolidation and return audit summary."""
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        ctx = get_tenant_context()
        # ---- Stage 1: LIGHT (scan recent nodes, apply taint + speaker + recall-echo guards) ----
        async with self.db.session() as sess:
            nodes = (
                await sess.execute(
                    select(SessionNodeRecord)
                    .where(SessionNodeRecord.tenant_id == ctx.tenant_id, SessionNodeRecord.user_id == ctx.user_id)
                    .order_by(desc(SessionNodeRecord.created_at))
                    .limit(lookback_nodes)
                )
            ).scalars().all()
        # Process chronologically oldest -> newest so newer preferences naturally supersede older ones!
        nodes = list(reversed(nodes))

        # Track tainted sessions/turns to block untrusted influence
        tainted_node_ids = {n.id for n in nodes if n.tainted or n.provenance in TurnTaintState.UNTRUSTED_PROVENANCES}

        candidates: list[dict[str, Any]] = []
        clean_owner_nodes: list[SessionNodeRecord] = []
        blocked_tainted = 0
        blocked_echo = 0
        blocked_speaker = 0

        for n in nodes:
            txt = (n.content or "").strip()
            if not txt:
                continue
            if n.id in tainted_node_ids:
                blocked_tainted += 1
                continue
            if n.role != "user" or n.provenance != "owner_direct":
                blocked_speaker += 1
                continue
            if is_recall_echo(txt):
                blocked_echo += 1
                continue

            clean_owner_nodes.append(n)
            for fact_key, category, pat in _PREF_RULES:
                if pat.search(txt):
                    # Extract concise sentence containing the matched preference
                    snippet = self._extract_sentence(txt, pat)
                    candidates.append(
                        {
                            "fact_key": fact_key,
                            "category": category,
                            "layer": "L1_PROFILE",
                            "content": snippet,
                            "session_id": n.session_id,
                            "node_id": n.id,
                            "extractor": "regex",
                        }
                    )

        # Optional Slow-Track: Zero-tool LLM long-tail fact extractor (ONLY fed clean owner_direct untainted turns!)
        llm_extracted_count = 0
        if use_llm_extractor and self.llm_router is not None and clean_owner_nodes:
            llm_cands = await self._extract_longtail_with_llm(clean_owner_nodes[-20:])
            llm_extracted_count = len(llm_cands)
            candidates.extend(llm_cands)

        # ---- Stage 2: REM (write candidates through MemoryStore supersession & dedupe) ----
        promoted: list[dict[str, Any]] = []
        superseded_pairs: list[tuple[str, str]] = []
        duplicates_skipped = 0

        for cand in candidates:
            res = await self.memory_store.write_memory(
                content=cand["content"],
                layer=str(cand.get("layer") or "L1_PROFILE"),
                category=cand["category"],
                fact_key=cand["fact_key"],
                speaker="owner",
                provenance="owner_direct",
                tainted=False,
                source_session_id=cand["session_id"],
                source_node_id=cand["node_id"],
            )
            if res.get("stored"):
                promoted.append({"id": res["id"], **cand})
                for old_id in res.get("superseded_ids") or []:
                    superseded_pairs.append((old_id, res["id"]))
            elif res.get("duplicate"):
                duplicates_skipped += 1

        # ---- Stage 3: DEEP (optimistic content-hash merge into MEMORY.md + write DREAMS.md audit) ----
        memory_md_updated = await self._deep_merge_memory_md()
        if memory_md_updated:
            self.projector.invalidate_profile_cache()

        summary = {
            "timestamp": now_str,
            "scanned_nodes": len(nodes),
            "promoted_count": len(promoted),
            "llm_extracted_count": llm_extracted_count,
            "superseded_count": len(superseded_pairs),
            "duplicates_skipped": duplicates_skipped,
            "blocked_tainted": blocked_tainted,
            "blocked_recall_echo": blocked_echo,
            "blocked_non_owner": blocked_speaker,
            "memory_md_updated": memory_md_updated,
            "promoted": promoted,
            "superseded_pairs": superseded_pairs,
        }
        await self._append_dreams_audit(summary)
        return summary

    async def _extract_longtail_with_llm(self, owner_nodes: list[SessionNodeRecord]) -> list[dict[str, Any]]:
        """Zero-tool structured extractor for long-tail personal facts (allergies, contacts, seats, tax IDs)."""
        assert self.llm_router is not None
        lines = [f"[{i}] (node={n.id}) {(n.content or '').strip()[:260]}" for i, n in enumerate(owner_nodes, 1)]
        prompt = (
            "以下是用户本人直接发送的干净消息（按时间从旧到新）。请仅提取明确陈述的长期个人事实或偏好"
            "（如饮食过敏、常旅客卡号、座位偏好、开票税号、常用联系人、长期项目约束），不要编造，不要提取临时闲聊。\n"
            "只输出纯 JSON 数组，每项格式："
            '{"fact_key":"domain.key","category":"preference|fact|contact","layer":"L1_PROFILE|L2_DAILY","content":"简明事实","node_index":1}\n'
            "如果没有值得长期记住的新事实，输出 []。\n\n"
            + "\n".join(lines)
        )
        try:
            resp = await self.llm_router.stream_chat(
                messages=[
                    {"role": "system", "content": "You are a zero-tool strict JSON memory fact extractor."},
                    {"role": "user", "content": prompt},
                ],
                tools=None,
                session_id="dreaming_extractor",
                run_id=f"dream_{int(datetime.now(timezone.utc).timestamp())}",
                tier="main",
                temperature=0.0,
                max_tokens=500,
            )
            raw = resp.content.strip()
            m = re.search(r"\[[\s\S]*\]", raw)
            if not m:
                return []
            parsed = json.loads(m.group(0))
            if not isinstance(parsed, list):
                return []
        except Exception as exc:
            logger.warning("Dreaming LLM long-tail extractor skipped: %s", exc)
            return []

        out: list[dict[str, Any]] = []
        for item in parsed[:12]:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()[:180]
            if not content or is_recall_echo(content):
                continue
            fk = re.sub(r"[^a-zA-Z0-9._-]", "", str(item.get("fact_key") or ""))[:64]
            cat = str(item.get("category") or "fact")
            if cat not in ("preference", "fact", "contact", "intent"):
                cat = "fact"
            layer = str(item.get("layer") or "L1_PROFILE")
            if layer not in ("L1_PROFILE", "L2_DAILY"):
                layer = "L1_PROFILE"
            idx = int(item.get("node_index") or len(owner_nodes)) - 1
            src = owner_nodes[max(0, min(len(owner_nodes) - 1, idx))]
            out.append(
                {
                    "fact_key": fk,
                    "category": cat,
                    "layer": layer,
                    "content": content,
                    "session_id": src.session_id,
                    "node_id": src.id,
                    "extractor": "llm_structured",
                }
            )
        return out

    async def _deep_merge_memory_md(self) -> bool:
        """Merge active untainted L1_PROFILE memories into MEMORY.md using optimistic SHA256 content lock."""
        ctx = get_tenant_context()
        async with self.db.session() as sess:
            active_l1 = (
                await sess.execute(
                    select(MemoryItemRecord)
                    .where(
                        MemoryItemRecord.tenant_id == ctx.tenant_id,
                        MemoryItemRecord.user_id == ctx.user_id,
                        MemoryItemRecord.layer == "L1_PROFILE",
                        MemoryItemRecord.status == "active",
                        MemoryItemRecord.tainted.is_(False),
                        MemoryItemRecord.speaker == "owner",
                    )
                    .order_by(MemoryItemRecord.fact_key.asc(), desc(MemoryItemRecord.updated_at))
                )
            ).scalars().all()

        if not active_l1:
            return False

        previous = await self.artifacts.get_text("MEMORY.md")
        existing_text = previous or "# MEMORY.md\n"

        marker_start = "<!-- AEGIS_DREAMING_L1_START -->"
        marker_end = "<!-- AEGIS_DREAMING_L1_END -->"

        l1_lines = [marker_start, "## 离线巩固核心偏好（由 Dreaming 自动维护，冲突已按最新取代）"]
        for rec in active_l1:
            fk = f"`{rec.fact_key}` " if rec.fact_key else ""
            l1_lines.append(f"- {fk}{rec.content}")
        l1_lines.append(marker_end)
        block = "\n".join(l1_lines)

        if marker_start in existing_text and marker_end in existing_text:
            updated_text = re.sub(
                rf"{re.escape(marker_start)}[\s\S]*?{re.escape(marker_end)}",
                lambda _: block,
                existing_text,
            )
        else:
            updated_text = existing_text.rstrip() + "\n\n" + block + "\n"

        if updated_text == existing_text:
            return False

        return await self._save_document("MEMORY.md", updated_text, previous)

    async def _append_dreams_audit(self, summary: dict[str, Any]) -> None:
        lines = [
            f"## {summary['timestamp']}",
            f"- 扫描节点：{summary['scanned_nodes']} | 新晋升：{summary['promoted_count']} | "
            f"冲突取代：{summary['superseded_count']} | 拦截污点：{summary['blocked_tainted']} | "
            f"阻断回忆自激：{summary['blocked_recall_echo']}",
        ]
        for p in summary["promoted"]:
            lines.append(f"  - `[+]` `{p['fact_key']}`: {p['content']}")
        for old_id, new_id in summary["superseded_pairs"]:
            lines.append(f"  - `[~]` 取代链：`{old_id}` -> `{new_id}`")
        lines.append("")
        for _ in range(4):
            previous = await self.artifacts.get_text("DREAMS.md")
            audit = (previous or "# DREAMS.md\n\n") + "\n".join(lines) + "\n"
            if await self._save_document("DREAMS.md", audit, previous):
                return
        raise RuntimeError("画像审计记录并发更新，请重试")

    @staticmethod
    def _extract_sentence(text_val: str, pat: re.Pattern[str]) -> str:
        for seg in re.split(r"[。！？\n;；，,]+", text_val):
            seg = seg.strip()
            if seg and pat.search(seg):
                return seg[:160]
        return text_val[:160]
