from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from aegis_pa.llm.router import LLMRouter
from aegis_pa.runtime.session_tree import SessionTreeStore

logger = logging.getLogger(__name__)

# Critical deterministic entity anchor patterns that must NEVER vanish across compaction
_ANCHOR_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("flight", re.compile(r"\b(?:MU|CA|CZ|HU|FM|HO|ZH|3U|9C|SC|NH|JL|UA|AA|DL)\d{3,4}\b")),
    ("order_id", re.compile(r"\b[A-Z]{2,8}-\d{4,12}(?:-\d{2,8})?\b")),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("stock_cn", re.compile(r"\b(?:60\d{4}|00\d{4}|30\d{4})\b")),
    ("amount", re.compile(r"(?:¥|\$|CNY|USD|RMB)\s*\d+(?:[.,]\d+)?|\d+(?:\.\d+)?\s*(?:元|美元|日元)")),
    ("date", re.compile(r"\b20\d{2}-\d{2}-\d{2}\b")),
]


# Early user constraint markers that must survive rolling multi-compaction long conversations
_CONSTRAINT_RE = re.compile(
    r"(?:预算|封顶|不超过|以内|上限|过敏|严禁|禁止|必须|不能|不要|只选|偏好|要求|截止|deadline|must|never|forbid)",
    re.I,
)


def extract_user_constraints(nodes: list[dict[str, Any]], *, max_items: int = 10) -> list[str]:
    """Deterministically extract early and ongoing user hard constraints across ALL pre-cut nodes."""
    seen: set[str] = set()
    out: list[str] = []
    for n in nodes:
        if n.get("role") != "user" or n.get("provenance") not in ("owner_direct", "", None):
            continue
        txt = str(n.get("content") or "")
        for seg in re.split(r"[。！？\n;；]+", txt):
            seg = seg.strip()
            if seg and len(seg) >= 4 and _CONSTRAINT_RE.search(seg):
                norm = seg[:100]
                if norm not in seen:
                    seen.add(norm)
                    out.append(norm)
                    if len(out) >= max_items:
                        return out
    return out


def extract_entity_anchors(nodes: list[dict[str, Any]], *, max_anchors: int = 24) -> list[str]:
    """Deterministically extract critical entity anchors (flights, order IDs, emails, dates, amounts)."""
    seen: set[str] = set()
    anchors: list[str] = []
    for n in nodes:
        txt = str(n.get("content") or "")
        if not txt:
            continue
        for _label, pat in _ANCHOR_PATTERNS:
            for m in pat.finditer(txt):
                val = m.group(0).strip()
                if val and val not in seen:
                    seen.add(val)
                    anchors.append(val)
                    if len(anchors) >= max_anchors:
                        return anchors
    return anchors


@dataclass
class CompactionOutcome:
    committed: bool
    compaction_node_id: str | None = None
    cut_node_id: str = ""
    mode: str = "skipped"  # llm_structured | deterministic_fallback | cas_conflict | skipped
    anchors_total: int = 0
    anchors_preserved: int = 0
    anchors_repaired: list[str] = field(default_factory=list)
    source_chars: int = 0
    summary_chars: int = 0

    def to_dict(self) -> dict[str, Any]:
        ratio = round(1.0 - (self.summary_chars / self.source_chars), 4) if self.source_chars > 0 else 0.0
        return {
            "committed": self.committed,
            "compaction_node_id": self.compaction_node_id,
            "cut_node_id": self.cut_node_id,
            "mode": self.mode,
            "anchors_total": self.anchors_total,
            "anchors_preserved": self.anchors_preserved,
            "anchors_repaired": self.anchors_repaired,
            "source_chars": self.source_chars,
            "summary_chars": self.summary_chars,
            "compression_ratio": max(0.0, ratio),
        }


class StructuredCompactor:
    """Zero-tool structured LLM compactor with deterministic entity-anchor fidelity verification and CAS commit."""

    def __init__(self, *, tree_store: SessionTreeStore, llm_router: LLMRouter | None = None) -> None:
        self.tree_store = tree_store
        self.llm_router = llm_router

    async def compact(
        self,
        *,
        session_id: str,
        current_head: str | None,
        safe_cut_node_id: str,
        branch_path: list[dict[str, Any]],
        run_id: str,
    ) -> CompactionOutcome:
        if not current_head:
            return CompactionOutcome(committed=False, cut_node_id=safe_cut_node_id)

        sess = await self.tree_store.get_session(session_id)
        if not sess:
            return CompactionOutcome(committed=False, cut_node_id=safe_cut_node_id)

        expected_version = int(sess.get("compaction_version", 0))
        older_nodes: list[dict[str, Any]] = []
        for n in branch_path:
            older_nodes.append(n)
            if n["id"] == safe_cut_node_id:
                break
        if not older_nodes or older_nodes[-1]["id"] != safe_cut_node_id:
            return CompactionOutcome(committed=False, cut_node_id=safe_cut_node_id)

        source_chars = sum(len(str(n.get("content") or "")) for n in older_nodes)
        # Rolling recursive compaction: carry forward prior compaction summary + ALL pre-cut anchors & early constraints!
        prior_compaction = ""
        for n in older_nodes:
            if n.get("node_type") == "compaction" and str(n.get("content") or "").strip():
                prior_compaction = str(n.get("content")).strip()

        anchors = extract_entity_anchors(older_nodes)
        constraints = extract_user_constraints(older_nodes)

        transcript_lines: list[str] = []
        for n in older_nodes:
            if n.get("node_type") == "compaction":
                continue
            role = n.get("role", "user")
            tname = f"({n.get('tool_name')})" if n.get("tool_name") else ""
            body = str(n.get("content") or "").strip()[:450]
            if body:
                transcript_lines.append(f"[{role}{tname}] {body}")

        # Preserve BOTH head (early goals) AND tail (recent turns) instead of slicing off Turn 1!
        joined_transcript = "\n".join(transcript_lines)
        if len(joined_transcript) > 6000:
            transcript = (
                joined_transcript[:2200]
                + "\n... [middle turns summarized via anchors & constraints] ...\n"
                + joined_transcript[-3600:]
            )
        else:
            transcript = joined_transcript

        mode = "deterministic_fallback"
        summary_text = ""

        if self.llm_router is not None:
            try:
                user_sections = []
                if prior_compaction:
                    user_sections.append(f"上一轮已封存历史摘要（必须继承保留其中未失效约束与单号）：\n{prior_compaction[:1800]}")
                user_sections.append(f"必须原样保留的实体锚点：{', '.join(anchors) if anchors else '无'}")
                if constraints:
                    user_sections.append("必须保留的用户硬性约束：\n- " + "\n- ".join(constraints))
                user_sections.append(f"待压缩历史对话：\n{transcript}")

                resp = await self.llm_router.stream_chat(
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "You are a zero-tool rolling conversation compactor. Merge prior sealed summaries "
                                "and earlier turns into concise Chinese structured slots:\n"
                                "[目标与意图]\n[硬性约束]\n[关键实体与单号]\n[已完成与待办]\n"
                                "CRITICAL: Preserve every flight number, order ID, stock ticker, email address, "
                                "date, price figure, and early user constraint verbatim. Do not invent facts."
                            ),
                        },
                        {"role": "user", "content": "\n\n".join(user_sections)},
                    ],
                    tools=None,
                    session_id=session_id,
                    run_id=f"{run_id}_compact",
                    tier="main",
                    temperature=0.0,
                    max_tokens=800,
                )
                if resp.content and resp.content.strip():
                    summary_text = resp.content.strip()
                    mode = "llm_structured"
            except Exception as exc:
                logger.warning("Structured LLM compaction degraded to deterministic fallback: %s", exc)

        if not summary_text:
            summary_text = self._deterministic_summary(older_nodes, anchors, constraints, prior_compaction)
            mode = "deterministic_fallback"

        # Deterministic Entity Anchor & Early Constraint Fidelity Verification & Repair
        repaired: list[str] = []
        for anc in anchors:
            if anc not in summary_text:
                repaired.append(anc)
        missing_constraints = [c for c in constraints if c not in summary_text]
        if repaired:
            summary_text = summary_text.rstrip() + "\n[锚点保真补充] " + ", ".join(repaired)
        if missing_constraints:
            summary_text = summary_text.rstrip() + "\n[早期约束保真] " + "；".join(missing_constraints)

        preserved_count = sum(1 for anc in anchors if anc in summary_text)

        committed = await self.tree_store.cas_commit_compaction(
            session_id=session_id,
            expected_version=expected_version,
            parent_id=current_head,
            summary_text=summary_text,
            cut_node_id=safe_cut_node_id,
        )
        if not committed:
            return CompactionOutcome(
                committed=False,
                cut_node_id=safe_cut_node_id,
                mode="cas_conflict",
                anchors_total=len(anchors),
                anchors_preserved=preserved_count,
                anchors_repaired=repaired,
                source_chars=source_chars,
                summary_chars=len(summary_text),
            )

        return CompactionOutcome(
            committed=True,
            compaction_node_id=str(committed["id"]),
            cut_node_id=safe_cut_node_id,
            mode=mode,
            anchors_total=len(anchors),
            anchors_preserved=preserved_count,
            anchors_repaired=repaired,
            source_chars=source_chars,
            summary_chars=len(summary_text),
        )

    @staticmethod
    def _deterministic_summary(
        older_nodes: list[dict[str, Any]],
        anchors: list[str],
        constraints: list[str] | None = None,
        prior_compaction: str = "",
    ) -> str:
        goals = [str(n.get("content") or "").strip()[:140] for n in older_nodes if n.get("role") == "user"]
        conclusions = [
            str(n.get("content") or "").strip()[:160]
            for n in older_nodes
            if n.get("role") == "assistant" and str(n.get("content") or "").strip()
        ]
        parts = []
        if prior_compaction:
            parts.append(f"[继承历史摘要] {prior_compaction[:600]}")
        parts.append("[目标与意图] " + ("；".join(goals[:3]) if goals else "常规任务"))
        if constraints:
            parts.append("[硬性约束] " + "；".join(constraints))
        parts.append("[关键实体与单号] " + (", ".join(anchors) if anchors else "无"))
        parts.append("[已完成与待办] " + ("；".join(conclusions[-3:]) if conclusions else "已执行工具查询"))
        return "\n".join(parts)
