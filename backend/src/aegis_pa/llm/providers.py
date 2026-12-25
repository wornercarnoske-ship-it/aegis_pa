from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import AsyncExitStack
from abc import ABC, abstractmethod
from typing import Any, Awaitable, Callable

import httpx

from aegis_pa.harness.observability import traced_span


class BaseLLMProvider(ABC):
    """Pluggable LLM vendor wire-protocol adapter (OpenAI-compatible / Anthropic / Gemini / custom)."""

    name: str = "base"

    @abstractmethod
    async def stream_chat(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        model_name: str,
        api_key: str,
        tier: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
        on_token: Callable[[str], Awaitable[None]] | None,
        on_reasoning: Callable[[str], Awaitable[None]] | None,
        cancel_event: asyncio.Event | None,
    ) -> dict[str, Any]:
        """Execute streaming chat completion and return normalized dict for LLMResponse assembly."""
        raise NotImplementedError


class OpenAICompatibleProvider(BaseLLMProvider):
    """OpenAI-compatible /v1/chat/completions SSE adapter (Qwen, DeepSeek w/ reasoning_content, OpenAI, vLLM)."""

    name = "openai"

    async def stream_chat(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        model_name: str,
        api_key: str,
        tier: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
        on_token: Callable[[str], Awaitable[None]] | None,
        on_reasoning: Callable[[str], Awaitable[None]] | None,
        cancel_event: asyncio.Event | None,
        on_tool_delta: Callable[[], None] | None = None,
        response_schema: dict[str, Any] | None = None,
        json_mode: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if response_schema:
            schema = dict(response_schema)
            if schema.get("type") == "object" and "properties" in schema:
                schema.setdefault("additionalProperties", False)
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "task_result", "schema": schema, "strict": True},
            }
        elif json_mode:
            payload["response_format"] = {"type": "json_object"}
        if (json_mode or tier == "fast") and model_name.lower().startswith("qwen"):
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        t0 = time.perf_counter()
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tc_acc: dict[int, dict[str, str]] = {}
        finish_reason = "stop"
        prompt_tokens = 0
        completion_tokens = 0
        cached_tokens = 0
        actual_model = model_name

        with traced_span("llm.stream_chat", {"llm.provider": self.name, "llm.tier": tier, "llm.model": model_name}):
            async with AsyncExitStack() as streams:
                url = f"{base_url.rstrip('/')}/chat/completions"
                resp = await streams.enter_async_context(
                    client.stream("POST", url, headers=headers, json=payload)
                )
                if response_schema and resp.status_code in (400, 422):
                    # Older compatible endpoints accept JSON objects only. The
                    # caller still validates the exact schema and all evidence.
                    await resp.aclose()
                    payload["response_format"] = {"type": "json_object"}
                    resp = await streams.enter_async_context(
                        client.stream("POST", url, headers=headers, json=payload)
                    )
                if resp.is_error:
                    await resp.aread()
                resp.raise_for_status()
                async for raw_line in resp.aiter_lines():
                    if cancel_event is not None and cancel_event.is_set():
                        finish_reason = "cancelled"
                        break
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if chunk.get("model"):
                        actual_model = str(chunk["model"])
                    u = chunk.get("usage")
                    if isinstance(u, dict):
                        prompt_tokens = int(u.get("prompt_tokens") or prompt_tokens)
                        completion_tokens = int(u.get("completion_tokens") or completion_tokens)
                        details = u.get("prompt_tokens_details") or {}
                        if isinstance(details, dict) and details.get("cached_tokens"):
                            cached_tokens = int(details["cached_tokens"])
                        elif u.get("prompt_cache_hit_tokens"):
                            cached_tokens = int(u["prompt_cache_hit_tokens"])

                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    c0 = choices[0]
                    if c0.get("finish_reason"):
                        finish_reason = str(c0["finish_reason"])
                    delta = c0.get("delta") or {}
                    rc = delta.get("reasoning_content")
                    if rc:
                        reasoning_parts.append(str(rc))
                        if on_reasoning:
                            await on_reasoning(str(rc))
                    txt = delta.get("content")
                    if txt:
                        content_parts.append(str(txt))
                        if on_token:
                            await on_token(str(txt))
                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index", 0))
                        slot = tc_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                        if tc.get("id"):
                            slot["id"] = str(tc["id"])
                        fn = tc.get("function") or {}
                        if on_tool_delta and (tc.get("id") or fn.get("name") or fn.get("arguments")):
                            # A tool-only stream can have no text or reasoning tokens.
                            on_tool_delta()
                            on_tool_delta = None
                        if fn.get("name"):
                            slot["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            slot["arguments"] += str(fn["arguments"])

        tool_calls = [
            {
                "id": slot["id"] or f"call_{i}",
                "name": slot["name"],
                "arguments": slot["arguments"] or "{}",
            }
            for i, slot in sorted(tc_acc.items())
            if slot["name"]
        ]
        return {
            "content": "".join(content_parts),
            "reasoning_content": "".join(reasoning_parts),
            "tool_calls": tool_calls,
            "finish_reason": finish_reason,
            "model": actual_model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cached_tokens": cached_tokens,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
        }


class AnthropicMessagesProvider(BaseLLMProvider):
    """Native Anthropic Messages API (/v1/messages) SSE adapter with ephemeral prompt caching & tool_use."""

    name = "anthropic"

    @staticmethod
    def _convert_request(
        *,
        model_name: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        system_blocks: list[dict[str, Any]] = []
        anth_messages: list[dict[str, Any]] = []

        for m in messages:
            role = m.get("role", "user")
            content = str(m.get("content") or "")
            if role == "system":
                if content.strip():
                    system_blocks.append({"type": "text", "text": content})
            elif role == "user":
                anth_messages.append({"role": "user", "content": content})
            elif role == "assistant":
                blocks: list[dict[str, Any]] = []
                if content:
                    blocks.append({"type": "text", "text": content})
                for tc in m.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        parsed_in = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    except Exception:
                        parsed_in = {}
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": str(tc.get("id") or f"toolu_{uuid.uuid4().hex[:8]}"),
                            "name": str(fn.get("name") or ""),
                            "input": parsed_in,
                        }
                    )
                anth_messages.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            elif role == "tool":
                tr_block = {
                    "type": "tool_result",
                    "tool_use_id": str(m.get("tool_call_id") or ""),
                    "content": content,
                }
                if anth_messages and anth_messages[-1]["role"] == "user" and isinstance(anth_messages[-1]["content"], list):
                    anth_messages[-1]["content"].append(tr_block)
                else:
                    anth_messages.append({"role": "user", "content": [tr_block]})

        if system_blocks:
            # Mark static system prefix for Anthropic KV prompt caching!
            system_blocks[-1]["cache_control"] = {"type": "ephemeral"}

        payload: dict[str, Any] = {
            "model": model_name,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": anth_messages,
            "stream": True,
        }
        if system_blocks:
            payload["system"] = system_blocks
        if tools:
            anth_tools = []
            for t in tools:
                fn = t.get("function") or {}
                anth_tools.append(
                    {
                        "name": fn.get("name", ""),
                        "description": fn.get("description", ""),
                        "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
                    }
                )
            if anth_tools:
                anth_tools[-1]["cache_control"] = {"type": "ephemeral"}
                payload["tools"] = anth_tools
        return payload

    async def stream_chat(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        model_name: str,
        api_key: str,
        tier: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
        on_token: Callable[[str], Awaitable[None]] | None,
        on_reasoning: Callable[[str], Awaitable[None]] | None,
        cancel_event: asyncio.Event | None,
    ) -> dict[str, Any]:
        payload = self._convert_request(
            model_name=model_name,
            messages=messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "x-api-key": api_key,
        }
        endpoint = base_url.rstrip("/")
        if not endpoint.endswith("/messages"):
            endpoint = f"{endpoint}/messages" if endpoint.endswith("/v1") else f"{endpoint}/v1/messages"

        t0 = time.perf_counter()
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_blocks: dict[int, dict[str, str]] = {}
        finish_reason = "stop"
        prompt_tokens = 0
        completion_tokens = 0
        cached_tokens = 0
        actual_model = model_name

        with traced_span("llm.stream_chat", {"llm.provider": self.name, "llm.tier": tier, "llm.model": model_name}):
            async with client.stream("POST", endpoint, headers=headers, json=payload) as resp:
                if resp.is_error:
                    await resp.aread()
                resp.raise_for_status()
                async for raw_line in resp.aiter_lines():
                    if cancel_event is not None and cancel_event.is_set():
                        finish_reason = "cancelled"
                        break
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    try:
                        evt = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    etype = evt.get("type")
                    if etype == "message_start":
                        msg = evt.get("message") or {}
                        if msg.get("model"):
                            actual_model = str(msg["model"])
                        u = msg.get("usage") or {}
                        prompt_tokens += int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
                        cached_tokens += int(u.get("cache_read_input_tokens") or 0)
                    elif etype == "content_block_start":
                        idx = int(evt.get("index", 0))
                        cb = evt.get("content_block") or {}
                        if cb.get("type") == "tool_use":
                            init_in = cb.get("input")
                            init_str = json.dumps(init_in, ensure_ascii=False) if isinstance(init_in, dict) and init_in else ""
                            tool_blocks[idx] = {
                                "id": str(cb.get("id") or f"toolu_{idx}"),
                                "name": str(cb.get("name") or ""),
                                "arguments": init_str,
                            }
                    elif etype == "content_block_delta":
                        idx = int(evt.get("index", 0))
                        delta = evt.get("delta") or {}
                        dtype = delta.get("type")
                        if dtype == "text_delta" and delta.get("text"):
                            txt = str(delta["text"])
                            content_parts.append(txt)
                            if on_token:
                                await on_token(txt)
                        elif dtype == "thinking_delta" and delta.get("thinking"):
                            th = str(delta["thinking"])
                            reasoning_parts.append(th)
                            if on_reasoning:
                                await on_reasoning(th)
                        elif dtype == "input_json_delta" and idx in tool_blocks:
                            tool_blocks[idx]["arguments"] += str(delta.get("partial_json") or "")
                    elif etype == "message_delta":
                        sr = (evt.get("delta") or {}).get("stop_reason")
                        if sr == "tool_use":
                            finish_reason = "tool_calls"
                        elif sr == "max_tokens":
                            finish_reason = "length"
                        elif sr:
                            finish_reason = "stop"
                        u = evt.get("usage") or {}
                        if u.get("output_tokens"):
                            completion_tokens = int(u["output_tokens"])

        tool_calls = [
            {"id": b["id"], "name": b["name"], "arguments": b["arguments"] or "{}"}
            for _, b in sorted(tool_blocks.items())
            if b["name"]
        ]
        return {
            "content": "".join(content_parts),
            "reasoning_content": "".join(reasoning_parts),
            "tool_calls": tool_calls,
            "finish_reason": finish_reason,
            "model": actual_model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cached_tokens": cached_tokens,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
        }


class GeminiProvider(BaseLLMProvider):
    """Native Google Gemini REST adapter (/v1beta/models/{model}:generateContent) with function calling & thought parts."""

    name = "gemini"

    @staticmethod
    def _convert_request(
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        sys_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []
        id_to_name: dict[str, str] = {}

        for m in messages:
            role = m.get("role", "user")
            text_val = str(m.get("content") or "")
            if role == "system":
                if text_val.strip():
                    sys_parts.append({"text": text_val})
            elif role == "user":
                contents.append({"role": "user", "parts": [{"text": text_val}]})
            elif role == "assistant":
                parts: list[dict[str, Any]] = []
                if text_val:
                    parts.append({"text": text_val})
                for tc in m.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    tname = str(fn.get("name") or "")
                    tid = str(tc.get("id") or "")
                    if tid and tname:
                        id_to_name[tid] = tname
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        parsed = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    except Exception:
                        parsed = {}
                    parts.append({"functionCall": {"name": tname, "args": parsed}})
                contents.append({"role": "model", "parts": parts or [{"text": ""}]})
            elif role == "tool":
                tname = id_to_name.get(str(m.get("tool_call_id") or ""), "tool")
                fr_part = {"functionResponse": {"name": tname, "response": {"content": text_val}}}
                if contents and contents[-1]["role"] == "user":
                    contents[-1]["parts"].append(fr_part)
                else:
                    contents.append({"role": "user", "parts": [fr_part]})

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
        }
        if sys_parts:
            payload["systemInstruction"] = {"parts": sys_parts}
        if tools:
            decls = []
            for t in tools:
                fn = t.get("function") or {}
                decls.append(
                    {
                        "name": fn.get("name", ""),
                        "description": fn.get("description", ""),
                        "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
                    }
                )
            if decls:
                payload["tools"] = [{"functionDeclarations": decls}]
        return payload

    async def stream_chat(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        model_name: str,
        api_key: str,
        tier: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
        on_token: Callable[[str], Awaitable[None]] | None,
        on_reasoning: Callable[[str], Awaitable[None]] | None,
        cancel_event: asyncio.Event | None,
    ) -> dict[str, Any]:
        payload = self._convert_request(
            messages=messages, tools=tools, temperature=temperature, max_tokens=max_tokens
        )
        root = base_url.rstrip("/")
        url = f"{root}/models/{model_name}:generateContent"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["x-goog-api-key"] = api_key

        t0 = time.perf_counter()
        with traced_span("llm.stream_chat", {"llm.provider": self.name, "llm.tier": tier, "llm.model": model_name}):
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            body = resp.json()

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: list[dict[str, str]] = []
        finish_reason = "stop"

        cands = body.get("candidates") or []
        if cands:
            c0 = cands[0]
            fr = str(c0.get("finishReason") or "STOP").upper()
            if fr == "MAX_TOKENS":
                finish_reason = "length"
            parts = ((c0.get("content") or {}).get("parts")) or []
            for idx, p in enumerate(parts):
                if p.get("thought") is True and p.get("text"):
                    th = str(p["text"])
                    reasoning_parts.append(th)
                    if on_reasoning:
                        await on_reasoning(th)
                elif "text" in p and p.get("text"):
                    txt = str(p["text"])
                    content_parts.append(txt)
                    if on_token:
                        await on_token(txt)
                elif isinstance(p.get("functionCall"), dict):
                    fc = p["functionCall"]
                    tool_calls.append(
                        {
                            "id": f"gem_call_{idx}_{uuid.uuid4().hex[:6]}",
                            "name": str(fc.get("name") or ""),
                            "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                        }
                    )
        if tool_calls and finish_reason != "length":
            finish_reason = "tool_calls"

        um = body.get("usageMetadata") or {}
        return {
            "content": "".join(content_parts),
            "reasoning_content": "".join(reasoning_parts),
            "tool_calls": tool_calls,
            "finish_reason": finish_reason,
            "model": model_name,
            "prompt_tokens": int(um.get("promptTokenCount") or 0),
            "completion_tokens": int(um.get("candidatesTokenCount") or 0),
            "cached_tokens": int(um.get("cachedContentTokenCount") or 0),
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
        }


class ProviderRegistry:
    """Extensible registry mapping logical provider names to wire-protocol adapters."""

    def __init__(self) -> None:
        self._providers: dict[str, BaseLLMProvider] = {}
        self.register(OpenAICompatibleProvider())
        self.register(AnthropicMessagesProvider())
        self.register(GeminiProvider())

    def register(self, provider: BaseLLMProvider) -> None:
        self._providers[provider.name.lower()] = provider

    def get(self, name: str) -> BaseLLMProvider:
        key = (name or "openai").lower()
        if key not in self._providers:
            raise KeyError(f"Unknown LLM provider '{name}'. Available: {sorted(self._providers)}")
        return self._providers[key]

    @property
    def names(self) -> list[str]:
        return sorted(self._providers.keys())
