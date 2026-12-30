"""有来源的网页证据打包与模型输出合同；不发网络或模型请求。"""

from dataclasses import dataclass
import ipaddress
import json
import re
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aegis_pa.qa.service.model_gateway import ModelContentError

SOURCE_CHARS = 3000
TOTAL_CHARS = 12000


def normalized(text: str) -> str:
    return " ".join(text.split())


def canonical_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        # 不删除 query，也不把不同路径当成同一篇文章。
        host = (parts.hostname or "").lower()
        if ":" in host:
            host = f"[{host}]"
        authority = host + (f":{parts.port}" if parts.port else "")
        if parts.username is not None:
            authority = parts.netloc
        return urlunsplit((parts.scheme.lower(), authority, parts.path.rstrip("/"), parts.query, ""))
    except ValueError:
        return url


def safe_extract_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme not in {"http", "https"} or not host or parts.username is not None
                or parts.password is not None or host == "localhost" or host.endswith(".localhost")
                or "." not in host and ":" not in host):
            return False
        _ = parts.port
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return not host.endswith((".local", ".internal"))
    except ValueError:
        return False


def _blocks(text: str) -> list[str]:
    """保留标题、前置条件和表格上下文；长段只在完整句边界拆分。"""
    blocks = []
    for chunk in re.split(r"<chunk\s+\d+>", text, flags=re.I):
        heading, previous = "", []
        for paragraph in re.split(r"\n\s*\n", chunk.strip()):
            paragraph = paragraph.strip()
            if not paragraph:
                continue
            if re.fullmatch(r"#{1,6}\s+[^\n]+", paragraph):
                heading = paragraph
                previous = []
                continue
            context = "\n\n".join(dict.fromkeys(p for p in (heading, *previous) if p))
            units = [paragraph]
            if len(paragraph) > SOURCE_CHARS and "|" not in paragraph:
                sentences = re.split(r"(?<=[。！？.!?])\s+|(?<=[。！？])", paragraph)
                units = []
                current = ""
                for sentence in filter(None, sentences):
                    if len(current) + len(sentence) + 1 > 1800:
                        if current:
                            units.append(current)
                        current = sentence
                    else:
                        current = (current + " " + sentence).strip()
                if current:
                    units.append(current)
                # 长段的第一句可能声明型号或测试条件，后面的数字不能脱离它。
                if sentences and len(sentences[0]) <= 400:
                    context = "\n\n".join(filter(None, (context, sentences[0])))
            for unit in units:
                block = "\n\n".join(dict.fromkeys(p for p in (context, unit) if p))
                if block not in blocks:
                    blocks.append(block)
            # shortcut: 无结构正文只携带最近两段短前文；仍丢型号或条件的真实案例需升级段落分组。
            previous = [*previous[-1:], paragraph] if len(paragraph) <= 400 else []
        if heading and not blocks:
            blocks.append(heading)
    return blocks


class EvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_id: str = Field(min_length=1, max_length=20)
    block_id: str = Field(pattern=r"^P[1-9]\d*$", max_length=20)


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=TOTAL_CHARS)
    evidence: list[EvidenceRef] = Field(min_length=1, max_length=20)


class EvidenceReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["answer", "extract", "search"]
    claims: list[Claim] = Field(max_length=50)
    missing: list[str] = Field(max_length=50)
    limitation: str = Field(max_length=TOTAL_CHARS)
    extract_source_ids: list[str] = Field(max_length=3)
    search_query: str | None = Field(max_length=400)


@dataclass(frozen=True)
class EvidencePack:
    results: list[dict]
    archive: list[dict]
    omitted: int
    added: bool


def pack_evidence(results: list[dict], *, previous: list[dict] = (),
                  review: EvidenceReview | None = None) -> EvidencePack:
    archive = [{**row, "blocks": list(row["blocks"]), "raw_snippets": list(row["raw_snippets"])} for row in previous]
    by_url = {canonical_url(row["url"]): row for row in archive}
    fresh = []
    dropped = 0
    for item in results:
        url = str(item.get("url") or "")
        try:
            host = urlsplit(url).hostname
        except ValueError:
            dropped += 1
            continue
        if len(url) > 2048:
            dropped += 1
            continue
        key = canonical_url(url)
        if not key:
            continue
        row = by_url.get(key)
        if row is None:
            row = {"source_id": f"S{len(archive) + 1}", "url": url,
                   "title": str(item.get("title") or "")[:400],
                   "source": str(item.get("source") or host or "")[:200],
                   "published_date": str(item["published_date"])[:100] if item.get("published_date") else None,
                   "score": item.get("score") if type(item.get("score")) in (int, float) and 0 <= item["score"] <= 1 else None,
                   "blocks": [], "raw_snippets": []}
            archive.append(row)
            by_url[key] = row
        raw = str(item.get("snippet") or "")
        if raw and raw not in row["raw_snippets"]:
            row["raw_snippets"].append(raw)
        for block in _blocks(raw):
            if block not in row["blocks"]:
                row["blocks"].append(block)
                fresh.append((row["source_id"], block))
    selected = {row["source_id"]: [] for row in archive}
    all_blocks = [(row["source_id"], block) for row in archive for block in row["blocks"]]
    support = []
    if review:
        by_id = {row["source_id"]: row for row in archive}
        for claim in review.claims:
            for ref in claim.evidence:
                row = by_id[ref.source_id]
                support.append((ref.source_id, row["blocks"][int(ref.block_id[1:]) - 1]))
    # 首轮每个来源先一段；第二轮先保留被采用的支持单元，再放新资料。
    first = [(row["source_id"], row["blocks"][0]) for row in archive if row["blocks"]]
    priority = support + fresh + all_blocks if previous else first + all_blocks
    used, seen = 0, set()
    for sid, block in priority:
        if (sid, block) in seen:
            continue
        seen.add((sid, block))
        source_size = sum(len(b) for b in selected[sid]) + max(0, len(selected[sid]) - 1) * 2
        separator = 2 if selected[sid] else 0
        size = len(block) + separator
        if source_size + size <= SOURCE_CHARS and used + size <= TOTAL_CHARS:
            selected[sid].append(block)
            used += size
    packed = []
    for row in archive:
        block_ids = {block: f"P{index}" for index, block in enumerate(row["blocks"], 1)}
        chosen = selected[row["source_id"]]
        packed.append({k: v for k, v in row.items() if k not in {"blocks", "raw_snippets"}} |
                      {"snippet": "\n\n".join(chosen),
                       "evidence_blocks": [{"block_id": block_ids[block], "text": block} for block in chosen]})
    omitted = dropped + len(all_blocks) - sum(len(blocks) for blocks in selected.values())
    return EvidencePack(packed, archive, omitted, bool(fresh))


# 正文里只有程序内部才用的来源/段落编号，例如 S1、P3、S2-P4。
_INTERNAL_ID = re.compile(r"(?<![A-Za-z0-9_.-])(?:S[1-9]\d*(?:[-/]P[1-9]\d*)?|P[1-9]\d*)(?![A-Za-z0-9_.-])")


def validate_review(raw: str, results: list[dict], *, phase: str, query: str,
                    allow_extract: bool, must_search: bool = False, salvage: bool = False) -> EvidenceReview:
    """校验模型的作答JSON。

    salvage：已经纠正过一次仍不合格时的兜底——删掉坏句子（出处对不上、结构坏、带内部编号），
    非法的补查动作改成直接回答，剩下的好句子照常交付，不再让整题报错。
    只有JSON本身解析不了、字段结构坏到无法挽救时才报错。
    """
    def unique_fields(fields):
        value = {}
        for key, item in fields:
            if key in value:
                raise ValueError("重复JSON字段")
            value[key] = item
        return value
    sources = {row["source_id"]: row for row in results}
    names = " ".join([query, *(str(row.get(key) or "") for row in results for key in ("title", "snippet"))])
    # 网页原文里本来就有的编号（如型号 P20）不算泄漏内部编号。
    model_names = set(_INTERNAL_ID.findall(names))

    def leaks(text):
        return any(sid not in model_names for sid in _INTERNAL_ID.findall(text))

    def cited(claim):
        # 这句话标的出处，必须是本轮真的交给模型的那一段。
        return all(ref.source_id in sources and any(block["block_id"] == ref.block_id
                                                    for block in sources[ref.source_id]["evidence_blocks"])
                   for ref in claim.evidence)

    def action_problem(review):
        if phase == "final" and review.action != "answer" or must_search and review.action != "search":
            return "阶段动作不合法"
        if review.action == "extract":
            ids = review.extract_source_ids
            if (not allow_extract or not 1 <= len(ids) <= 3 or len(set(ids)) != len(ids)
                    or review.search_query is not None
                    or any(sid not in sources or not safe_extract_url(sources[sid]["url"]) for sid in ids)):
                return "读页目标不合法"
        elif review.action == "search":
            if (review.extract_source_ids or not review.search_query or not review.search_query.strip()
                    or normalized(review.search_query) == normalized(query)):
                return "补搜检索句不合法"
        elif review.extract_source_ids or review.search_query is not None:
            return "最终答案不能携带补查参数"
        return None

    try:
        value = json.loads(raw, object_pairs_hook=unique_fields)
        if isinstance(value, dict):
            if value.get("action") == "answer":
                # 直接回答不执行补查；这里不改动事实句及其证据引用。
                value["extract_source_ids"], value["search_query"] = [], None
            elif value.get("action") == "search":
                value.setdefault("extract_source_ids", [])
            elif value.get("action") == "extract":
                value.setdefault("search_query", None)
            # 模型常把输入里的字段（如 required_entity_terms、omitted_blocks）抄进输出：直接忽略，
            # 不为此打回重写、浪费唯一的纠正机会。
            value = {key: item for key, item in value.items() if key in EvidenceReview.model_fields}
            if salvage:
                # 兜底：漏写的缺项和兜底句按空处理。
                value.setdefault("missing", [])
                value.setdefault("limitation", "")
            if salvage and isinstance(value.get("claims"), list):
                # 兜底：结构坏的句子（如没标出处、多了字段）单独丢掉，不连累其他句子。
                kept = []
                for claim in value["claims"]:
                    try:
                        kept.append(Claim.model_validate(claim).model_dump())
                    except ValidationError:
                        continue
                value["claims"] = kept
        review = EvidenceReview.model_validate(value)
        if salvage:
            claims = [claim for claim in review.claims
                      if claim.text.strip() and cited(claim) and not leaks(claim.text)]
            review = review.model_copy(update={
                "claims": claims, "missing": [item for item in review.missing if item.strip()],
                "limitation": "" if leaks(review.limitation) else review.limitation})
            if action_problem(review):
                review = review.model_copy(update={"action": "answer", "extract_source_ids": [], "search_query": None})
            return review
        if any(leaks(text) for text in [*(claim.text for claim in review.claims), review.limitation]):
            raise ValueError("正文出现内部来源或段落编号")
        # 直接回答时，没有事实句就必须有兜底句；补搜或读页时还没有答案，两者都可以为空。
        if (review.action == "answer" and not review.claims and not review.limitation.strip()
                or any(not item.strip() for item in review.missing)):
            raise ValueError("缺项说明不合法")
        for claim in review.claims:
            if not claim.text.strip():
                raise ValueError("事实句为空")
            if not cited(claim):
                raise ValueError("引用编号不在本轮实际证据中")
        if problem := action_problem(review):
            raise ValueError(problem)
        return review
    except (ValidationError, ValueError, TypeError) as exc:
        detail = "; ".join(f"{error['loc']}: {error['msg']}" for error in exc.errors(include_input=False)[:5]) \
            if isinstance(exc, ValidationError) else str(exc)
        raise ModelContentError(f"网页证据作答合同不合法：{detail[:800]}") from exc


def compose_answer(review: EvidenceReview) -> str:
    sentences = [claim.text.strip() for claim in review.claims]
    if not sentences:
        return review.limitation.strip()
    answer = sentences[0]
    if len(sentences) > 1:
        answer += "\n\n" + "\n".join(f"- {text}" for text in sentences[1:])
    return answer
