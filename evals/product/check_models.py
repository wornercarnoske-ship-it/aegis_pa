"""Check real generation separately from model listings. No mailbox or persistent state."""

import argparse
import asyncio
import json
import logging
import tempfile
from pathlib import Path

from aegis_pa.config import Settings

from evals.product.model_run import Meter, harness, use_main


async def probe(tier, settings):
    meter = Meter()
    result = {"tier": tier, "listed": None, "passed": False}
    with tempfile.TemporaryDirectory() as tmp:
        async with harness(Path(tmp), settings, meter) as h:
            router = h.llm_router
            base, model, key = router._endpoint_for_tier(tier)
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            try:
                resp = await router._client.get(
                    base.rstrip("/") + "/models", headers=headers, timeout=5
                )
                result["listing_status"] = resp.status_code
                if resp.is_success:
                    result["listed"] = any(
                        isinstance(item, dict) and item.get("id") == model
                        for item in resp.json().get("data", [])
                    )
            except Exception as exc:  # noqa: BLE001 - listing is optional, still try generation
                result["listing_error"] = type(exc).__name__
            try:
                async with asyncio.timeout(40):
                    reply = await router.stream_chat(
                        tier=tier,
                        session_id="eval-check",
                        run_id="eval-check-" + tier,
                        messages=[{"role": "user", "content": "7+6 等于几？只返回数字。/no_think"}],
                        tools=None,
                        max_tokens=128,
                        temperature=0,
                        model_override=model,
                        allow_main_fallback=False,
                    )
                result["passed"] = (
                    meter.product_calls == 1
                    and reply.tier == tier
                    and not reply.fallback_used
                    and reply.content.strip() == "13"
                )
            except Exception as exc:  # noqa: BLE001 - never include upstream URLs or raw messages
                result["error"] = type(exc.__cause__ or exc).__name__
            result["generation_2xx"] = meter.http_ok
            result["generation_errors"] = meter.http_errors
    return result


async def check(main_only):
    settings = Settings()
    if main_only:
        use_main(settings)
    return {
        "main_only": main_only,
        "checks": await asyncio.gather(*(probe(tier, settings) for tier in ("main", "fast"))),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--main-only", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        data = asyncio.run(check(args.main_only))
    except Exception as exc:  # noqa: BLE001 - configuration errors could expose secrets
        raise SystemExit(type(exc).__name__) from None
    print(json.dumps(data, ensure_ascii=False, indent=2))
    raise SystemExit(0 if all(r["passed"] for r in data["checks"]) else 1)
