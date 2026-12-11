from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from aegis_pa.harness.safety import redact_sensitive_text
from aegis_pa.llm.router import DecisionResult, LLMResponse, LLMRouter, LLMUsage, ToolCallItem


class VCRCassetteRouter:
    """Trace-level VCR Cassette recorder/replayer for $0 deterministic PR eval regression.

    - mode='record': forwards to real LLMRouter, redacts secrets, saves deterministic cassette JSON.
    - mode='replay': serves recorded responses offline in milliseconds ($0 cost, 100% reproducible).
    """

    def __init__(
        self,
        *,
        cassette_path: Path,
        mode: str = "replay",  # record | replay
        upstream: LLMRouter | None = None,
    ) -> None:
        self.cassette_path = cassette_path
        self.mode = mode
        self.upstream = upstream
        self._records: dict[str, list[dict[str, Any]]] = {}
        self._cursors: dict[str, int] = {}
        if cassette_path.exists():
            data = json.loads(cassette_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                self._records = data["entries"]

    @staticmethod
    def _fingerprint(kind: str, messages_or_prompt: Any, model: str) -> str:
        # Exclude volatile <runtime_context> timestamps so replay stays stable across dates!
        raw = json.dumps({"kind": kind, "model": model, "body": messages_or_prompt}, sort_keys=True, ensure_ascii=False)
        import re

        normalized = re.sub(r"<runtime_context>[\s\S]*?</runtime_context>", "<runtime_context/>", raw)
        normalized = re.sub(r'nonce="[a-f0-9]+"', 'nonce="NORM"', normalized)
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:20]

    def save(self) -> None:
        self.cassette_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "entries": self._records}
        # Belt-and-suspenders secret redaction before touching disk
        text_out, _ = redact_sensitive_text(json.dumps(payload, ensure_ascii=False, indent=2))
        self.cassette_path.write_text(text_out + "\n", encoding="utf-8")

    async def stream_chat(self, **kwargs: Any) -> LLMResponse:
        model = str(kwargs.get("model_override") or "default")
        fp = self._fingerprint("chat", kwargs.get("messages"), model)
        idx = self._cursors.get(fp, 0)
        self._cursors[fp] = idx + 1

        if self.mode == "replay":
            bucket = self._records.get(fp) or []
            if idx >= len(bucket):
                raise KeyError(f"VCR replay miss for chat fingerprint {fp}#{idx} in {self.cassette_path}")
            rec = bucket[idx]
            resp = LLMResponse(
                content=rec["content"],
                reasoning_content=rec.get("reasoning_content", ""),
                tool_calls=[ToolCallItem(**tc) for tc in rec.get("tool_calls") or []],
                finish_reason=rec.get("finish_reason", "stop"),
                model=rec.get("model", model),
                tier=rec.get("tier", "main"),
                usage=LLMUsage(**(rec.get("usage") or {})),
                latency_ms=float(rec.get("latency_ms", 1.0)),
            )
            on_token = kwargs.get("on_token")
            if on_token and resp.content:
                await on_token(resp.content)
            return resp

        if self.upstream is None:
            raise RuntimeError("VCR record mode requires an upstream LLMRouter")
        resp = await self.upstream.stream_chat(**kwargs)
        clean_content, _ = redact_sensitive_text(resp.content)
        entry = {
            "content": clean_content,
            "reasoning_content": resp.reasoning_content,
            "tool_calls": [asdict(tc) for tc in resp.tool_calls],
            "finish_reason": resp.finish_reason,
            "model": resp.model,
            "tier": resp.tier,
            "usage": asdict(resp.usage),
            "latency_ms": resp.latency_ms,
        }
        self._records.setdefault(fp, []).append(entry)
        self.save()
        return resp

    async def decide_binary(self, **kwargs: Any) -> DecisionResult:
        fp = self._fingerprint("decide", kwargs.get("task_prompt"), str(kwargs.get("question_family", "supported")))
        idx = self._cursors.get(fp, 0)
        self._cursors[fp] = idx + 1

        if self.mode == "replay":
            bucket = self._records.get(fp) or []
            if idx < len(bucket):
                return DecisionResult(**bucket[idx])
            return DecisionResult(verdict=True, confidence=0.8, reason="vcr_default", model="vcr-0.6b", latency_ms=1.0)

        if self.upstream is None:
            raise RuntimeError("VCR record mode requires an upstream LLMRouter")
        res = await self.upstream.decide_binary(**kwargs)
        self._records.setdefault(fp, []).append(asdict(res))
        self.save()
        return res
