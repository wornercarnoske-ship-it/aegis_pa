"""Structured Qwen4 decisions shared by PA tools and background maintenance."""

from __future__ import annotations

import asyncio
import json
from typing import TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from aegis_pa.memory.common import ident
from aegis_pa.qa.service.model_gateway import bindings, remaining_budget_ms


class ModelUnavailable(RuntimeError):
    pass


class Output(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


T = TypeVar("T", bound=Output)


async def decide_json(
    router, scene: str, system: str, data: dict, contract: type[T], *, limit=512
) -> T:
    """Do not dispatch a partial result, fall back to a heuristic or expose provider text."""
    turn = bindings.get()
    run_id = turn.turn_id if turn else f"{scene}_{ident()[:16]}"
    messages = [
        {"role": "system", "content": system + "\nReturn a single JSON object. No commentary."},
        {
            "role": "user",
            "content": json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str),
        },
    ]
    for _ in range(2):
        try:
            async with asyncio.timeout(min(45, max(0, remaining_budget_ms() - 250) / 1000)):
                out = await router.stream_chat(
                    messages=messages,
                    session_id=run_id,
                    run_id=run_id,
                    tier="main",
                    temperature=0.0,
                    json_mode=True,
                    max_tokens=limit,
                )
            if turn:
                turn.tokens += out.usage.prompt_tokens + out.usage.completion_tokens
                turn.estimated |= out.prompt_estimated
            return contract.model_validate_json(out.content)
        except ValidationError as exc:
            errors = [(e["loc"], e["type"]) for e in exc.errors(include_input=False)[:3]]
            messages.append(
                {
                    "role": "system",
                    "content": f"Invalid fields: {errors}. Return only the documented JSON fields.",
                }
            )
        except (TimeoutError, httpx.HTTPError, RuntimeError) as exc:
            raise ModelUnavailable(scene) from exc
    raise ModelUnavailable(scene)
