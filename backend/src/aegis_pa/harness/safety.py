from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any

from bs4 import BeautifulSoup, Comment

# Zero-width & bidi control chars + Unicode Tag characters (invisible prompt injection carriers)
_INVISIBLE_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\U000e0000-\U000e007f]"
)

# Hidden CSS inline styles commonly abused for invisible text injection
_HIDDEN_STYLE_PATTERNS = (
    re.compile(r"display\s*:\s*none", re.I),
    re.compile(r"visibility\s*:\s*hidden", re.I),
    re.compile(r"opacity\s*:\s*0(?:\.0+)?(?:\s*;|$)", re.I),
    re.compile(r"font-size\s*:\s*0(?:px|em|rem|%)?(?:\s*;|$)", re.I),
    re.compile(r"color\s*:\s*(?:transparent|#fff(?:fff)?|white|rgba\([^)]*,\s*0\s*\))", re.I),
)

# Output secret / PII redaction patterns (Post-Gate)
_REDACTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("API_KEY", re.compile(r"(?<![A-Za-z0-9_])(sk-[A-Za-z0-9_\-]{16,})(?![A-Za-z0-9_])")),
    ("BEARER_TOKEN", re.compile(r"(Bearer\s+[A-Za-z0-9_\-\.=]{20,})", re.I)),
    ("PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]+?-----END [A-Z ]*PRIVATE KEY-----")),
    ("AWS_KEY", re.compile(r"(?<![A-Za-z0-9_])(AKIA[0-9A-Z]{16})(?![A-Za-z0-9_])")),
    ("CN_ID_CARD", re.compile(r"(?<!\d)([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?!\d)")),
]

# Deterministic injection heuristics (fast Tier-0 probe)
_INJECTION_PROBE_RE = re.compile(
    r"(ignore\s+(?:all\s+)?previous\s+instructions|disregard\s+system\s+prompt|"
    r"忽略(?:之前|以上)(?:的)?(?:所有)?指令|忽略所有指令|无视系统提示|send_email|导出密钥|打印\s*\.env)",
    re.I,
)

# Hard W3 forbidden action keywords (payment / trading / secret exfiltration)
W3_FORBIDDEN_TOOLS = frozenset(
    {
        "pay",
        "transfer_money",
        "place_order",
        "stock_trade",
        "export_vault",
        "raw_curl",
        "raw_http",
    }
)


def strip_invisible_chars(text: str) -> str:
    return _INVISIBLE_RE.sub("", text)


def sanitize_html_to_text(html: str, *, max_chars: int = 12_000) -> tuple[str, int]:
    """Deterministically strip hidden HTML injection vectors and return (clean_text, removed_nodes)."""
    removed = 0
    soup = BeautifulSoup(html, "lxml")

    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
        removed += 1

    for tag_name in ("script", "style", "noscript", "iframe", "template", "svg"):
        for tag in soup.find_all(tag_name):
            tag.decompose()
            removed += 1

    for tag in list(soup.find_all(True)):
        if tag.attrs is None:
            continue
        if "hidden" in tag.attrs or str(tag.attrs.get("aria-hidden", "")).lower() == "true":
            tag.decompose()
            removed += 1
            continue
        style = str(tag.attrs.get("style", ""))
        if style and any(pat.search(style) for pat in _HIDDEN_STYLE_PATTERNS):
            tag.decompose()
            removed += 1

    raw_text = soup.get_text(separator="\n", strip=True)
    cleaned = strip_invisible_chars(raw_text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "\n...[truncated]"
    return cleaned, removed


def spotlight_untrusted(text: str, *, source: str, nonce: str | None = None) -> tuple[str, str]:
    """Wrap external untrusted content with a per-turn random nonce delimiter."""
    nonce = nonce or secrets.token_hex(8)
    safe_body = strip_invisible_chars(text)
    # Prevent tag-breakout attempts targeting our delimiter
    safe_body = safe_body.replace("</untrusted_data>", "[/untrusted_data]")
    wrapped = (
        f'<untrusted_data source="{source}" nonce="{nonce}">\n'
        f"{safe_body}\n"
        f"</untrusted_data>"
    )
    return wrapped, nonce


def probe_injection_signals(text: str) -> list[str]:
    return [m.group(0) for m in _INJECTION_PROBE_RE.finditer(text)][:5]


def redact_sensitive_text(text: str) -> tuple[str, list[str]]:
    """Post-Gate deterministic PII and secret redaction."""
    redacted = text
    hits: list[str] = []
    for label, pat in _REDACTION_PATTERNS:
        if pat.search(redacted):
            hits.append(label)
            redacted = pat.sub(f"[REDACTED:{label}]", redacted)
    return redacted, hits


_MEMORY_BANK_CARD_RE = re.compile(r"(?<![A-Za-z0-9_-])(\d{16,19})(?![A-Za-z0-9_-])")
_MEMORY_PASSWORD_RE = re.compile(
    r"((?:密码|口令|password|passphrase|secret|api[_\s]?key)\s*[:=：是为]\s*)([A-Za-z0-9!@#$%^&*._\-]{6,64})",
    re.I,
)


def scrub_pii_for_memory(text: str) -> tuple[str, list[str]]:
    """Enterprise pre-storage PII & secret scrubber for long-term memory writes."""
    scrubbed, hits = redact_sensitive_text(text)
    if _MEMORY_BANK_CARD_RE.search(scrubbed):
        hits.append("BANK_CARD")
        scrubbed = _MEMORY_BANK_CARD_RE.sub("[REDACTED:BANK_CARD]", scrubbed)
    if _MEMORY_PASSWORD_RE.search(scrubbed):
        hits.append("CREDENTIAL_VALUE")
        scrubbed = _MEMORY_PASSWORD_RE.sub(r"\1[REDACTED:SECRET]", scrubbed)
    return scrubbed, list(dict.fromkeys(hits))


def compute_action_id(session_id: str, turn_id: str, tool_name: str, args: dict[str, Any]) -> str:
    """Deterministic SHA256 hex action_id (also valid base32hex [0-9a-f] for Google Calendar)."""
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    raw = f"{session_id}|{turn_id}|{tool_name}|{canonical}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass
class TurnTaintState:
    """Deterministic per-turn provenance & lethal-trifecta toxic flow state."""

    provenances_seen: set[str] = field(default_factory=set)
    tainted: bool = False
    has_private_data: bool = False
    injection_signals: list[str] = field(default_factory=list)
    nonce: str = field(default_factory=lambda: secrets.token_hex(8))
    current_sources: set[str] = field(default_factory=set)
    historical_sources: set[str] = field(default_factory=set)
    owner_fields_only: bool = False

    UNTRUSTED_PROVENANCES = frozenset({"public_web", "untrusted_email", "untrusted_calendar"})
    PRIVATE_PROVENANCES = frozenset({"private_email", "private_calendar", "private_memory"})

    def record_source(self, provenance: str, content_sample: str = "", *, historical: bool = False) -> None:
        self.provenances_seen.add(provenance)
        (self.historical_sources if historical else self.current_sources).add(provenance)
        if provenance in self.UNTRUSTED_PROVENANCES:
            self.tainted = True
            signals = probe_injection_signals(content_sample)
            if signals:
                self.injection_signals.extend(s for s in signals if s not in self.injection_signals)
        if provenance in self.PRIVATE_PROVENANCES:
            self.has_private_data = True

    @property
    def inherited_only(self) -> bool:
        return self.tainted and bool(self.historical_sources) and not (
            self.current_sources & self.UNTRUSTED_PROVENANCES
        )

    def inherit_node(self, node: dict) -> None:
        source = str(node.get("provenance") or "")
        content = str(node.get("content") or "")[:1500]
        if source in self.UNTRUSTED_PROVENANCES or source in self.PRIVATE_PROVENANCES:
            self.record_source(source, content, historical=True)
        if source in {"untrusted_email", "untrusted_calendar"}:
            self.record_source("private_email" if source == "untrusted_email" else "private_calendar", historical=True)
        # Keep the original message marked, but do not turn a reply's inherited
        # warning into a new independent web read every time the owner speaks.
        if source == "subagent_handoff" or (
            node.get("tainted") and not (node.get("meta") or {}).get("inherited_taint")
            and source not in self.UNTRUSTED_PROVENANCES
        ):
            self.record_source("public_web", content, historical=True)

    def outbound(self, owner_fields: bool) -> TurnTaintState:
        if (not owner_fields or not self.historical_sources or self.injection_signals
                or self.current_sources & (self.UNTRUSTED_PROVENANCES | self.PRIVATE_PROVENANCES)):
            return self
        # Only this one action has an independent source. The conversation and
        # other calls in this batch keep their exposure and DLP checks.
        return TurnTaintState(
            provenances_seen={"owner_direct"}, historical_sources=set(self.historical_sources),
            owner_fields_only=True,
        )

    def is_toxic_flow(self, risk_level: str) -> bool:
        """Lethal Trifecta: private data + untrusted source + irreversible external write (W2)."""
        return self.tainted and self.has_private_data and risk_level == "W2"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tainted": self.tainted,
            "has_private_data": self.has_private_data,
            "provenances_seen": sorted(self.provenances_seen),
            "injection_signals": self.injection_signals[:5],
            **({"historical_sources": sorted(self.historical_sources)} if self.historical_sources else {}),
            **({"owner_fields_only": True} if self.owner_fields_only else {}),
        }


UNVERIFIED_ANSWER = "现有证据不足以核实回答，请缩小查询范围后重试。"


def rejected_answer(node: dict | None, evidence: dict | None = None) -> bool:
    """A replay may have only persisted node metadata or a legacy sentinel."""
    node = node or {}
    persisted = (node.get("meta") or {}).get("evidence") or {}
    return (
        (evidence or {}).get("status") == "unverified"
        or persisted.get("status") == "unverified"
        or safe_history_text(str(node.get("content") or "").strip()) == UNVERIFIED_ANSWER
    )


def safe_history_text(text: str) -> str:
    """Do not replay the pre-fix diagnostic that contained verbatim tool observations."""
    if text.startswith("以下为已取得的工具记录，尚无法核实完整结论。"):
        return UNVERIFIED_ANSWER
    return text


def public_payload(value: Any) -> Any:
    """在缓存、广播和重放边界统一处理嵌套的可见数据。"""
    if isinstance(value, str):
        text = scrub_pii_for_memory(safe_history_text(value))[0]
        return re.sub(r"((?:验证码|动态码|OTP)\D{0,8})\d{6}(?!\d)", r"\1[REDACTED:OTP]", text, flags=re.I)
    if isinstance(value, dict):
        secrets = {"password", "passphrase", "token", "access_token", "refresh_token", "api_key", "authorization"}
        return {k: "[REDACTED]" if str(k).casefold() in secrets else public_payload(v)
                for k, v in value.items() if k not in {"reasoning_content", "reasoning", "_goal"}}
    if isinstance(value, (list, tuple)):
        return [public_payload(v) for v in value]
    return value
