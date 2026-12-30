from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import and_, or_, select, union, update
from sqlalchemy.exc import IntegrityError

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.memory import Event, Profile, Segment, Source, now, owner, utc
from aegis_pa.db.models import MemoryItemRecord, SessionNodeRecord, TenantDocumentRecord
from aegis_pa.harness.safety import TurnTaintState
from aegis_pa.llm.router import LLMRouter
from aegis_pa.memory.archive import compact
from aegis_pa.memory.common import Conflict, clean, ident, unshadowed_memory
from aegis_pa.memory.dream_topics import Record, Topics, normalize_dates, topic_path
from aegis_pa.memory.markdown_memory import (
    AUDIT,
    INDEX,
    SHANGHAI,
    STATE,
    USER,
    MarkdownMemory,
    RevisionConflict,
    digest,
    encode_state,
    parse_index,
    parse_state,
    render_index,
    validate_user,
)
from aegis_pa.memory.preference_policy import eligible_owner, explicit_value, quoted
from aegis_pa.memory.profiles import Profiles, hidden_legacy_lines, unaudited
from aegis_pa.memory.store import TEMPORARY, MemoryStore, is_recall_echo
from aegis_pa.runtime.context_projector import ContextProjector
from aegis_pa.security.vault import CredentialVault
from aegis_pa.tenancy import tenant_scope

logger = logging.getLogger(__name__)
LEASE = "memory_meta/dream_lease.json"
AUDIT_LIMIT = 50
# Deterministic preference extractors (0 LLM tax, 100% traceable, exact numbers preserved)
_PREF_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "travel.hotel_budget",
        "preference",
        re.compile(
            r"(?:酒店|住宿).{0,16}(?:预算|封顶|不超过|以内|上限)\s*(?:为|是|改为|改成|改到|降到|提高到)?\s*(\d{2,5})\s*元?"
        ),
    ),
    (
        "travel.hotel_brand",
        "preference",
        re.compile(
            r"(?:以前|平时|喜欢|偏好|现在)(?:住|选)\s*(万豪|希尔顿|亚朵|全季|桔子水晶|汉庭|洲际|凯悦|丽思卡尔顿)"
        ),
    ),
    (
        "user.city",
        "preference",
        re.compile(
            r"(?:我|目前|现在)(?:常驻|住在|搬到|定居在)\s*(北京|上海|深圳|广州|杭州|成都|南京|武汉|西安|香港|东京|新加坡)"
        ),
    ),
    (
        "travel.room_pref",
        "preference",
        re.compile(
            r"(?:偏好|喜欢|要求)(?:住)?(大床房|双床房|无烟房|不抽烟|延迟退房|可带宠物|安静楼层)"
        ),
    ),
    (
        "finance.watchlist",
        "preference",
        re.compile(
            r"(?:关注|自选股|持仓)(?:股票)?(?:有|是|加入)?\s*([A-Z]{2,5}|\d{6}|茅台|腾讯|苹果|英伟达|特斯拉)"
        ),
    ),
]
_PREF_RULES.extend(
    [
        ("dietary.allergy", "preference", re.compile(r"(?:我|本人).{0,24}过敏")),
        (
            "communication.style",
            "preference",
            re.compile(r"(?:以后|偏好|喜欢|始终|请用).{0,20}(?:回复|回答|沟通|简洁|简短|详细)"),
        ),
    ]
)
_EXTERNAL = re.compile(
    r"来自(?:外部)?(?:邮件|网页)|(?:网页|邮件)(?:里|中)?(?:说|写|内容)|https?://", re.IGNORECASE
)
_MANAGED = re.compile(r"^- `([\w.-]+)` (.+)$", re.MULTILINE)


def eligible(text: str) -> bool:
    return bool(text.strip() and not is_recall_echo(text) and not _EXTERNAL.search(text))


def session_fields(doc: str) -> dict:
    lines = doc.splitlines()
    fields = {"title": lines[0].removeprefix("# ")}
    metadata, *sections = doc.split("\n\n## ")
    for line in metadata.splitlines():
        if line.startswith("- ") and ": " in line:
            k, value = line[2:].split(": ", 1)
            fields[k] = value
    for section in sections:
        key, _, body = section.partition("\n")
        fields[key] = body.strip()
    return fields


@dataclass
class Batch:
    stamp: datetime
    state: dict
    report: dict = field(init=False)
    changes: list[str] = field(default_factory=list)
    docs: dict = field(default_factory=dict)
    preferences: list = field(default_factory=list)
    signals: list = field(default_factory=list)
    nodes: list = field(default_factory=list)
    suggestions: list = field(default_factory=list)
    sources: dict = field(default_factory=dict)
    dirty: set[str] = field(default_factory=set)
    order: dict[str, str] = field(default_factory=dict)
    node_sessions: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        self.report = {
            "timestamp": self.stamp.isoformat(),
            "scanned_nodes": 0,
            "scanned_sessions": 0,
            "promoted_count": 0,
            "candidate_count": 0,
            "llm_extracted_count": 0,
            "superseded_count": 0,
            "duplicates_skipped": 0,
            "blocked_tainted": 0,
            "blocked_recall_echo": 0,
            "blocked_non_owner": 0,
            "memory_md_updated": False,
            "promoted": [],
            "superseded_pairs": [],
        }

    @property
    def day(self):
        return self.stamp.astimezone(SHANGHAI).date()

    def collect(self, text, when, source, session, *, project="", node=None, evidence=None):
        if not eligible(text) or TEMPORARY.search(text) or text.rstrip().endswith(("?", "？")):
            return
        day = utc(when).astimezone(SHANGHAI).date()
        self.order[source] = utc(when).isoformat()
        if node:
            self.node_sessions[node] = session
        can_propose = eligible_owner(text)
        for sentence in re.split(r"[。！？\n;；，,]+", text):
            sentence = compact(sentence)
            if not sentence or "?" in sentence or sentence.endswith(("吗", "呢")):
                continue
            matched = False
            for key, _, pattern in _PREF_RULES:
                if pattern.search(sentence):
                    matched = True
                    if not can_propose:
                        continue
                    direct = explicit_value(text, key) if node else None
                    self.preferences.append(
                        {
                            "fact_key": key,
                            "value": direct or sentence[:180],
                            "when": utc(when),
                            "source": source,
                            "source_node": node,
                            "evidence_id": evidence,
                        }
                    )
            if not matched and not evidence:
                self.signals.append(
                    {
                        "project": project,
                        "text": sentence,
                        "source": source,
                        "session": session,
                        "day": day,
                    }
                )


class DreamingEngine:
    def __init__(
        self,
        *,
        db: DatabaseManager,
        memory_store: MemoryStore,
        projector: ContextProjector,
        workspace_dir: Path,
        llm_router: LLMRouter | None = None,
        vault: CredentialVault | None = None,
    ):
        self.db = db
        self.memory_store = memory_store
        self.artifacts = memory_store.artifacts
        self.projector = projector
        self.projector.memory_artifacts = self.artifacts
        self.llm_router = llm_router
        self.vault = vault

    async def _lease(self):
        previous = await self.artifacts.get_text(LEASE)
        if previous and datetime.fromisoformat(json.loads(previous)["until"]) > now():
            return None
        payload = encode_state(
            {"token": ident(), "until": (now() + timedelta(minutes=15)).isoformat()}
        )
        saved, sha = await self.artifacts.put_text(
            LEASE,
            payload,
            content_type="application/json",
            expected_sha256=digest(previous),
        )
        return sha if saved else None

    async def run_consolidation(
        self, *, lookback_nodes: int = 120, use_llm_extractor: bool = False, interval: int = 0
    ) -> dict[str, Any]:
        stamp = now()
        batch = Batch(stamp, {})
        report = batch.report
        lease = await self._lease()
        if not lease:
            return {**report, "status": "busy"}
        try:
            raw = await self.artifacts.get_text(STATE)
            state = parse_state(raw)
            if (
                interval
                and state.get("last_run_at")
                and (stamp - datetime.fromisoformat(state["last_run_at"])).total_seconds()
                < interval
            ):
                return {**report, "status": "not_due"}
            batch.state = state
            batch.docs[STATE] = raw
            await self._light(batch, max(1, lookback_nodes))
            if use_llm_extractor and self.llm_router and batch.nodes:
                batch.suggestions = await self._extract_longtail_with_llm(batch.nodes[-20:])
                report["llm_extracted_count"] = len(batch.suggestions)
            await self._deep(batch, lease)
            lease = None
            if report["memory_md_updated"]:
                self.projector.invalidate_tenant_profile()
            return {**report, "status": "ok"}
        except (Conflict, RevisionConflict, IntegrityError) as exc:
            logger.warning("Dreaming 版本冲突，整批放弃 %s", type(exc).__name__)
            return {
                **report,
                "status": "conflict",
                "memory_md_updated": False,
                "promoted_count": 0,
                "candidate_count": 0,
                "promoted": [],
                "superseded_count": 0,
                "superseded_pairs": [],
            }
        finally:
            if lease:
                await self.artifacts.delete_key(LEASE, expected_sha256=lease)

    async def _light(self, b: Batch, size: int):
        paths = await self.artifacts.list_keys("topics/")
        keys = (USER, INDEX, AUDIT, *paths)
        snapshot = await self.artifacts.get_texts(keys)
        b.docs.update({k: snapshot.get(k) for k in keys})
        if b.docs[INDEX] is None and self.projector.artifact_store:
            b.docs["legacy_index"] = await self.projector.artifact_store.get_text(INDEX)
        cursor = b.state["cursor"]
        revisions = await self.artifacts.revisions("sessions/")
        previous = cursor.get("sessions", {})
        for path, sha in revisions.items():
            if previous.get(path) == sha and path not in b.state["review"].values():
                continue
            doc = await self.artifacts.get_text(path)
            if not doc or digest(doc) != sha:
                raise RevisionConflict(path)
            b.report["scanned_sessions"] += 1
            fields = session_fields(doc)
            if fields["category"] == "chat":
                # 答复和压缩摘要只供审阅。对话晋升只读下方本人节点。
                continue
            day = date.fromisoformat(fields["date"])
            sid = fields["source_id"]
            b.sources[sid] = path
            b.order[path] = fields.get("started_at", fields["date"])
            for name in ("summary", "to_do", "open_items"):
                text = fields.get(name, "")
                if (not text and name != "summary") or (text and not eligible(text)):
                    continue
                for part in re.split(r"[。；;]", text):
                    if not part and text:
                        continue
                    b.signals.append(
                        {
                            "project": fields["project"],
                            "text": part,
                            "source": path,
                            "session": path,
                            "day": day,
                            "title": fields["title"],
                            "todo": name != "summary",
                        }
                    )
            if self.vault and fields["category"] == "meeting_copilot":
                await self._meeting_owner(b, sid, path)
        cursor["sessions"] = revisions
        await self._owner_nodes(b, size)

    async def _meeting_owner(self, b, source_id, path):
        async with self.db.session() as db:
            source = await db.scalar(
                select(Source).where(
                    *Source.scope(), Source.id == source_id, Source.status == "ready"
                )
            )
            if not source:
                raise RevisionConflict(path)
            segments = await db.stream_scalars(
                select(Segment)
                .where(
                    *Segment.scope(),
                    Segment.source_id == source_id,
                    Segment.revision == source.revision,
                )
                .order_by(Segment.page, Segment.ordinal)
                .execution_options(yield_per=100)
            )
            async for segment in segments:
                for line in self.vault.decrypt_json(segment.id, segment.sealed)["lines"]:
                    if line["speaker"].casefold() != "self":
                        b.report["blocked_non_owner"] += 1
                        continue
                    b.collect(
                        line["text"],
                        utc(source.started_at) + timedelta(milliseconds=line["start_ms"]),
                        path,
                        path,
                        evidence=segment.id,
                    )

    async def _owner_nodes(self, b, size):
        n = SessionNodeRecord
        cursor = b.state["cursor"]
        pos = cursor.get("node")
        roots = {}
        async with self.db.session() as db:
            while True:
                stmt = select(n).filter_by(**owner()).where(n.created_at <= b.stamp)
                if pos:
                    ts = datetime.fromisoformat(pos[0])
                    stmt = stmt.where(
                        or_(n.created_at > ts, and_(n.created_at == ts, n.id > pos[1]))
                    )
                nodes = (await db.scalars(stmt.order_by(n.created_at, n.id).limit(size))).all()
                if not nodes:
                    break
                pos = [utc(nodes[-1].created_at).isoformat(), nodes[-1].id]
                cursor["node"] = pos
                b.report["scanned_nodes"] += len(nodes)
                for node in nodes:
                    root = node.id if node.role == "user" else roots.get(node.parent_id)
                    if root:
                        roots[node.id] = root
                    if node.tainted or node.provenance in TurnTaintState.UNTRUSTED_PROVENANCES:
                        # 跨整理水位到达的工具结果仍须追溯同一轮的本人节点。
                        parent = node.parent_id
                        visited = set()
                        while not root and parent and parent not in visited:
                            visited.add(parent)
                            prior = (
                                await db.execute(
                                    select(n.role, n.parent_id).where(
                                        n.tenant_id == node.tenant_id,
                                        n.user_id == node.user_id,
                                        n.session_id == node.session_id,
                                        n.id == parent,
                                    )
                                )
                            ).first()
                            if not prior:
                                break
                            if prior.role == "user":
                                root = parent
                                break
                            parent = prior.parent_id
                        if root:
                            b.dirty.add(root)
                        b.report["blocked_tainted"] += 1
                    elif node.role != "user" or node.provenance != "owner_direct":
                        b.report["blocked_non_owner"] += 1
                    elif is_recall_echo(node.content):
                        b.report["blocked_recall_echo"] += 1
                    elif eligible(node.content) and not TEMPORARY.search(node.content):
                        b.nodes.append(node)
                if len(nodes) < size:
                    break
        b.nodes = [n for n in b.nodes if n.id not in b.dirty]
        for node in b.nodes:
            b.collect(
                node.content,
                node.created_at,
                f"session_nodes/{node.id}",
                node.session_id,
                node=node.id,
            )

    async def _extract_longtail_with_llm(
        self, owner_nodes: list[SessionNodeRecord]
    ) -> list[dict[str, Any]]:
        """Zero-tool structured extractor for long-tail personal facts (allergies, contacts, seats, tax IDs)."""
        assert self.llm_router is not None
        lines = [
            f"[{i}] (node={n.id}) {(n.content or '').strip()[:260]}"
            for i, n in enumerate(owner_nodes, 1)
        ]
        prompt = (
            "以下是用户本人直接发送的干净消息（按时间从旧到新）。请仅提取明确陈述的长期个人事实或偏好"
            "（如饮食过敏、常旅客卡号、座位偏好、开票税号、常用联系人、长期项目约束），不要编造，不要提取临时闲聊。\n"
            "只输出纯 JSON 数组。content 必须逐字引用可独立判断归属的连续原文，不要补全或改写。每项格式："
            '{"fact_key":"domain.key","category":"preference|fact|contact","layer":"L1_PROFILE|L2_DAILY","content":"本人原话","node_index":1}\n'
            "如果没有值得长期记住的新事实，输出 []。\n\n" + "\n".join(lines)
        )
        try:
            resp = await self.llm_router.stream_chat(
                messages=[
                    {
                        "role": "system",
                        "content": "You are a zero-tool strict JSON memory fact extractor.",
                    },
                    {"role": "user", "content": prompt},
                ],
                tools=None,
                session_id="dreaming_extractor",
                run_id=f"dream_{int(datetime.now(UTC).timestamp())}",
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
        except Exception as exc:  # noqa: BLE001 - 可选模型失败时仍须完成规则整理
            logger.warning("可选偏好抽取失败，保留规则结果 %s", type(exc).__name__)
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
            idx = item.get("node_index")
            if type(idx) is not int or not 1 <= idx <= len(owner_nodes):
                continue
            src = owner_nodes[idx - 1]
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

    async def _profile_source(self, db, p: Profile, b):
        if not eligible(p.value) or TEMPORARY.search(p.value):
            return None
        if p.source_node:
            node = await db.scalar(select(SessionNodeRecord).filter_by(**owner(), id=p.source_node))
            if (
                not node
                or node.id in b.dirty
                or node.tainted
                or node.role != "user"
                or node.provenance != "owner_direct"
                or not eligible(node.content)
                or not eligible_owner(node.content)
                or not quoted(clean(node.content), p.value)
            ):
                return None
            b.node_sessions[node.id] = node.session_id
            return f"session_nodes/{node.id}"
        if p.evidence_id:
            if not self.vault:
                return None
            segment = await db.scalar(
                select(Segment)
                .join(Source, Source.id == Segment.source_id)
                .where(
                    *Segment.scope(),
                    *Source.scope(),
                    Segment.id == p.evidence_id,
                    Source.revision == Segment.revision,
                    Source.status == "ready",
                    Source.category == "meeting_copilot",
                )
            )
            if segment is None:
                return None
            lines = self.vault.decrypt_json(segment.id, segment.sealed)["lines"]
            matches = [line for line in lines if p.value in compact(line["text"])]
            if not matches or any(
                line["speaker"].casefold() != "self"
                or not eligible(line["text"])
                or not eligible_owner(line["text"])
                for line in matches
            ):
                return None
            return b.sources.get(segment.source_id, f"pa_segments/{segment.id}")
        # 无附加证据的 active 记录仅来自本人手动提交或确认。
        return f"pa_profile_revisions/{p.id}" if p.origin in ("user", "suggestion") else None

    async def _profiles(self, db, b):
        if b.dirty:
            await db.execute(
                update(Profile)
                .where(
                    *Profile.scope(),
                    Profile.source_node.in_(b.dirty),
                    Profile.status.in_(("active", "candidate")),
                )
                .values(status="blocked", valid_to=now())
            )
        # 对话和会议只提供候选来源，模型摘要不能代替原话。
        proposals = sorted(b.preferences, key=lambda item: item["when"])
        proposals.extend(
            dict(
                fact_key=c["fact_key"],
                value=c["content"],
                source_node=c["node_id"],
                evidence_id=None,
                model=True,
            )
            for c in b.suggestions
            if c["fact_key"]
        )
        for c in proposals:
            p = Profile(
                id=ident(),
                **owner(),
                fact_key=c["fact_key"],
                value=clean(c["value"]),
                source_node=c["source_node"],
                evidence_id=c["evidence_id"],
                context="default",
                status="candidate",
                origin="meeting" if c["evidence_id"] else "suggestion",
            )
            try:
                saved = await Profiles.record(
                    db,
                    p,
                    candidate=bool(c.get("model") or c["evidence_id"]),
                    method="model" if c.get("model") else "extraction",
                )
            except (ValueError, KeyError):
                continue
            if saved is not p:
                b.report["duplicates_skipped"] += 1
            elif saved.status == "candidate":
                b.report["candidate_count"] += 1

        profiles = (
            await db.scalars(
                select(Profile)
                .where(
                    *Profile.scope(),
                    Profile.status == "active",
                    ~unaudited(),
                    Profile.context == "default",
                    or_(Profile.valid_to.is_(None), Profile.valid_to > b.stamp),
                )
                .order_by(Profile.valid_from.desc(), Profile.id)
            )
        ).all()
        active = {p.fact_key: p for p in profiles}
        explicit = set(active)
        refs = {}
        for p in profiles:
            source = await self._profile_source(db, p, b)
            if source:
                refs[p.fact_key] = source
        vals = {key: compact(p.value) for key, p in active.items() if key in refs}
        m = MemoryItemRecord
        legacy = await db.scalars(
            select(m)
            .filter_by(
                **owner(),
                status="active",
                layer="L1_PROFILE",
                provenance="owner_direct",
                speaker="owner",
                tainted=False,
            )
            .where(unshadowed_memory(), or_(m.expires_at.is_(None), m.expires_at > b.stamp))
            .order_by(m.updated_at.desc())
        )
        for item in legacy:
            key = item.fact_key or item.id
            if (
                key not in active
                and re.fullmatch(r"[\w.-]+", key)
                and key not in vals
                and eligible(item.content)
                and not TEMPORARY.search(item.content)
            ):
                vals[key] = compact(item.content)
                refs[key] = f"memory_items/{item.id}"

        previous = b.docs[USER] or ""
        # 仅替换上轮受管值。手写段落即使使用相同 Markdown 语法，也不能整行删除。
        managed = b.state.get("managed_profile")
        if managed is None:
            # 迁移旧版时只认可数据库有据可查的行。
            keys = [key for key, _ in _MANAGED.findall(previous)]
            known = set()
            if keys:
                known = {
                    (key, compact(value))
                    for key, value in await db.execute(
                        select(Profile.fact_key, Profile.value).where(
                            *Profile.scope(),
                            Profile.context == "default",
                            Profile.fact_key.in_(keys),
                        )
                    )
                }
            managed = {
                k: digest(v)
                for k, v in _MANAGED.findall(previous)
                if (k, v) in known or vals.get(k) == v
            }
        existing = {}
        lines = []
        hidden = await hidden_legacy_lines(db, previous)
        for line in previous.splitlines():
            if line.rstrip() in hidden:
                continue
            match = _MANAGED.fullmatch(line)
            if match and managed.get(match[1]) == digest(match[2]):
                existing[match[1]] = match[2]
            else:
                lines.append(line)
        b.state["managed_profile"] = {}
        # 按显式确认、时效顺序选择热区，容量不足时保留 SQL 原记录。
        for key in sorted(
            vals,
            key=lambda k: (
                k not in explicit,
                -(
                    utc(active[k].valid_from).timestamp()
                    if k in active and active[k].valid_from
                    else 0
                ),
                k,
            ),
        ):
            value = vals[key]
            line = f"- `{key}` {value}"
            try:
                validate_user("\n".join([*lines, line, ""]))
            except ValueError:
                b.changes.append(f"超出热区，保留结构化记录 {key}（{refs[key]}）")
                continue
            lines.append(line)
            b.state["managed_profile"][key] = digest(value)
            old = existing.pop(key, None)
            if old == value:
                continue
            if key in explicit:
                p = active[key]
                prior = await db.scalar(
                    select(Profile)
                    .where(
                        *Profile.scope(),
                        Profile.fact_key == key,
                        Profile.context == "default",
                        Profile.status == "superseded",
                    )
                    .order_by(Profile.valid_to.desc())
                    .limit(1)
                )
                if prior:
                    old = old or prior.value
                    b.report["superseded_pairs"].append((prior.id, p.id))
                b.report["promoted"].append(
                    {
                        "id": p.id,
                        "fact_key": key,
                        "content": value,
                        "node_id": p.source_node,
                        "session_id": b.node_sessions.get(p.source_node),
                        "category": "preference",
                        "layer": "L1_PROFILE",
                        "extractor": "confirmed",
                    }
                )
            if old:
                b.changes.append(f"覆盖 {key} {old} -> {value}（{refs[key]}）")
                before, after = re.findall(r"\d+", old), re.findall(r"\d+", value)
                if len(before) == len(after) == 1 and (old, value) != (before[0], after[0]):
                    b.changes.append(f"{key} {before[0]} -> {after[0]}（{refs[key]}）")
            else:
                b.changes.append(f"新增 {key} {value}（{refs[key]}）")
        for key in existing:
            b.changes.append(f"撤下 {key}")
        result = "\n".join(lines) + ("\n" if lines else "")
        validate_user(result)
        return result

    async def _explicit_facts(self, db, b):
        # 非画像类 memory_remember 的本人证据也适用显式确认门控。
        m, n = MemoryItemRecord, SessionNodeRecord
        stmt = (
            select(m, n)
            .join(n, n.id == m.source_node_id)
            .where(
                m.tenant_id == owner()["tenant_id"],
                m.user_id == owner()["user_id"],
                n.tenant_id == m.tenant_id,
                n.user_id == m.user_id,
                n.session_id == m.source_session_id,
                n.role == "user",
                n.provenance == "owner_direct",
                n.tainted.is_(False),
                m.layer == "L2_DAILY",
                m.speaker == "owner",
                m.provenance == "owner_direct",
                m.status == "active",
                m.tainted.is_(False),
                m.created_at <= b.stamp,
                or_(m.expires_at.is_(None), m.expires_at > b.stamp),
            )
        )
        cursor = b.state["cursor"]
        if cursor.get("facts"):
            stmt = stmt.where(m.created_at > datetime.fromisoformat(cursor["facts"]))
        explicit = {}
        for item, node in await db.execute(stmt):
            if (
                node.id in b.dirty
                or not eligible(node.content)
                or TEMPORARY.search(node.content)
                or item.content not in clean(node.content)
            ):
                continue
            source = f"session_nodes/{node.id}"
            b.order[source] = utc(node.created_at).isoformat()
            explicit[source] = {
                "project": "",
                "text": compact(item.content),
                "session": node.session_id,
                "source": source,
                "day": utc(node.created_at).astimezone(SHANGHAI).date(),
                "confirmed_key": compact(item.fact_key or item.id),
            }
        b.signals = [s for s in b.signals if s["source"] not in explicit]
        b.signals.extend(explicit.values())
        cursor["facts"] = b.stamp.isoformat()

    async def _events(self, db, b, topics):
        cursor = b.state["cursor"]
        stmt = select(Event).where(
            *Event.scope(),
            Event.verified.is_(True),
            Event.valid_from <= b.stamp,
            Event.occurred_at <= b.stamp,
            Event.created_at <= b.stamp,
        )
        if cursor.get("events"):
            last = datetime.fromisoformat(cursor["events"])
            stmt = stmt.where(
                or_(Event.created_at > last, Event.occurred_at > last, Event.valid_from > last)
            )
        evidence = b.state.setdefault("event_sources", {})
        for event in await db.scalars(
            stmt.order_by(Event.valid_from, Event.occurred_at, Event.created_at, Event.id)
        ):
            if not eligible(event.value):
                continue
            source = f"pa_item_events/{event.id}"
            if event.evidence_id:
                sid = await db.scalar(
                    select(Segment.source_id).where(
                        *Segment.scope(), Segment.id == event.evidence_id
                    )
                )
                if not sid:
                    continue
                evidence[source] = sid
            day = utc(event.occurred_at).astimezone(SHANGHAI).date()
            value = normalize_dates(compact(event.value), day)
            if event.reason:
                value += f"（{normalize_dates(compact(event.reason), day)}）"
            if event.due_at:
                value += f" 截止 {utc(event.due_at).astimezone(SHANGHAI).date()}"
            status = {"completed": "done", "cancelled": "cancelled", "disputed": "disputed"}.get(
                event.kind, "active"
            )
            path = topic_path(event.project) if event.project else topic_path("actions", "domain")
            key = compact(event.item_key).replace("：", ":")
            if event.kind in ("proposal", "risk"):
                key = f"{event.kind} {key}"
            topics.merge(
                path,
                compact(event.project) or "决定与承诺",
                Record(day, f"{key}：{value}", source, status),
                confirmed=True,
            )
        cursor["events"] = b.stamp.isoformat()

    async def _rem(self, db, b):
        topics = Topics(b.state, b.day, b.changes)
        for path, doc in b.docs.items():
            if path.startswith("topics/"):
                if not doc:
                    raise RevisionConflict(path)
                topics.load(path, doc)
        review = b.state["review"]
        stale = set(review.values()) | {f"session_nodes/{node_id}" for node_id in b.dirty}
        for ref, sid in list(b.state.get("event_sources", {}).items()):
            if sid in review:
                stale.add(ref)
                del b.state["event_sources"][ref]
        topics.forget(stale)
        await self._explicit_facts(db, b)
        for signal in sorted(b.signals, key=lambda s: b.order[s["source"]]):
            topics.consider(**signal)
        await self._events(db, b, topics)
        user = await self._profiles(db, b)
        files, entries = topics.finish()
        index = render_index(entries, files)
        outputs = {**files, INDEX: index, USER: user}
        for key in b.docs:
            if key.startswith("topics/") and key not in files:
                outputs[key] = None
        previous = b.docs[INDEX] or b.docs.get("legacy_index")
        if previous:
            try:
                parse_index(previous)
            except ValueError:
                # 混排中的历史手写内容可追溯，但不作为可信画像注入。
                key = f"archive/legacy_{b.day.year}Q{(b.day.month - 1) // 3 + 1}.md"
                topics.archive[key].append(clean(previous))
                b.changes.append(f"迁移旧版 MEMORY.md -> {key}")
        archive_keys = set(topics.archive)
        if stale:
            archive_keys.update(await self.artifacts.bind(db).list_keys("archive/"))
        for key in sorted(archive_keys):
            raw = await self.artifacts.bind(db).get_text(key)
            b.docs[key] = raw
            kept = [
                line
                for line in (raw or "").splitlines()
                if not any(line.endswith(f"（来源：{ref}）") for ref in stale)
            ]
            extra = topics.archive[key]
            if extra:
                b.changes.append(f"归档 {len(extra)} 条 -> {key}")
            outputs[key] = "\n".join([*kept, *extra]) + "\n" if kept or extra else None
        review.clear()
        return outputs

    async def _deep(self, b: Batch, lease: str):
        async with self.db.session() as db:
            memory = MarkdownMemory(self.artifacts.bind(db))
            outputs = await self._rem(db, b)
            for key, value in outputs.items():
                if key != INDEX and value != b.docs.get(key):
                    await memory.write(key, value, b.docs.get(key))
            if outputs[INDEX] != b.docs[INDEX]:
                await memory.write(INDEX, outputs[INDEX], b.docs[INDEX])
            else:
                parse_index(outputs[INDEX], await memory.store.list_keys("topics/"))
            report = b.report
            report["promoted_count"] = len(report["promoted"])
            report["superseded_count"] = len(report["superseded_pairs"])
            report["memory_md_updated"] = any(outputs[k] != b.docs[k] for k in (USER, INDEX))
            header = (
                f"## {b.stamp.isoformat()}\n- 扫描会话 {report['scanned_sessions']}，"
                f"节点 {report['scanned_nodes']}，拦截污点 {report['blocked_tainted']}"
            )
            history = (b.docs[AUDIT] or "").split("\n## ")[1:]
            records = ["## " + section.rstrip() for section in history[-(AUDIT_LIMIT - 1) :]]
            records.append("\n".join([header, *(f"- {line}" for line in b.changes)]))
            await memory.write(
                AUDIT, "# DREAMS.md\n\n" + "\n\n".join(records) + "\n", b.docs[AUDIT]
            )
            b.state["last_run_at"] = b.stamp.isoformat()
            await memory.write(STATE, encode_state(b.state), b.docs[STATE])
            # 租约超期被接手时，旧持有者不能提交任何写入。
            if not await memory.store.delete_key(LEASE, expected_sha256=lease):
                raise RevisionConflict(LEASE)

    async def run_due(self, interval: int):
        # 控制面只枚举租户和账号，进入 tenant_scope 后再读业务内容。
        async with self.db.admin_session() as db:
            pairs = (
                await db.execute(
                    union(
                        *(
                            select(t.tenant_id, t.user_id)
                            for t in (
                                Source,
                                SessionNodeRecord,
                                Profile,
                                Event,
                                MemoryItemRecord,
                                TenantDocumentRecord,
                            )
                        )
                    )
                )
            ).all()
        for tenant_id, user_id in pairs:
            with tenant_scope(tenant_id=tenant_id, user_id=user_id):
                try:
                    await self.run_consolidation(interval=interval)
                except Exception:
                    logger.exception("租户记忆整理失败")

    def start_periodic(self, settings) -> asyncio.Task | None:
        if not settings.dreaming_enabled:
            return None
        return asyncio.create_task(
            self.run_periodic(settings.dreaming_interval_seconds), name="memory-dreaming"
        )

    async def run_periodic(self, interval: int):
        while True:
            try:
                await self.run_due(interval)
            except Exception:
                logger.exception("定期记忆整理失败")
            await asyncio.sleep(interval)
