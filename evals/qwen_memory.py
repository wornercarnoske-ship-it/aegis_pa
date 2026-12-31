"""Live acceptance runner. Uses only PA's Qwen endpoints and disposable account stores."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "backend/tests"))
from aegis_pa.config import Settings
from aegis_pa.intent import decide
from aegis_pa.qa.service.model_gateway import TurnBindings, bindings
from aegis_pa.tenancy import tenant_scope
from workbench import auth, workbench

MODEL = "qwen4-35b-a3b"
observed = ContextVar("observed")


def dataset(name):
    return [
        json.loads(s)
        for s in (ROOT / f"{name}.jsonl").read_text().splitlines()
        if s.strip()
    ]


def sandbox(path):
    settings = Settings()
    assert all(
        getattr(settings, "model_" + tier + "_name") == MODEL
        for tier in ("main", "fast")
    )
    return workbench(
        path,
        **{
            f"MODEL_{tier}_{key}".upper(): getattr(settings, f"model_{tier}_{key}")
            for tier in ("main", "fast")
            for key in ("name", "provider", "base_url", "api_key")
        },
    )


async def intent(h, c, case):
    token = bindings.set(TurnBindings(h.llm_router, h.redis_cp, case["id"]))
    try:
        plan = await decide(
            case["text"],
            context={
                "pending": {"kind": case.get("pending", "")},
                "recent_turns": [],
                "active_tasks": [],
            },
            allow_direct=False,
        )
        sel = plan.get("selection")
        got = (
            plan.get("capability")
            or plan.get("mode")
            or getattr(sel, "intent", None)
            or plan["kind"]
        )
        if "payment_checkout" in (plan.get("blocked_domains") or ()):
            got = "payment"
        return got, got == case["route"]
    finally:
        bindings.reset(token)


async def memory(h, c, case):
    from datetime import UTC, datetime

    from aegis_pa.connectors.travel_hotel import hotel_cache_key
    from aegis_pa.memory.markdown_memory import INDEX, USER
    from aegis_pa.memory.notes import Notes

    store = h.memory_store.artifacts
    for amount, requirement in ((None, ""), (800, ""), (None, "明天"), (800, "明天")):
        await h.redis_cp.cache_set(
            hotel_cache_key("上海", max_price_cny=amount, requirements=requirement),
            {
                "content": "上海酒店",
                "details": {
                    "city": "上海",
                    "hotels": [
                        {"name": "浦东宾馆", "price_cny_est": "690元"},
                        {"name": "外滩酒店", "price_cny_est": "790元"},
                        {"name": "花园宾馆", "price_cny_est": "890元"},
                    ],
                },
            },
            ttl_seconds=600,
        )
    conversations = {}
    for i, step in enumerate(case["steps"], 1):
        answer = ""
        if step.get("say"):
            key = case["id"] + "_" + str(i)
            entry = step.get("entry", "main")
            url = "/api/main/message" if entry == "main" else "/api/assistant/" + entry
            payload = (
                {"message_id": key, "content": step["say"]}
                if entry == "main"
                else {
                    "turn_id": key,
                    "text": step["say"],
                    "timezone": "Asia/Shanghai",
                    "source": "glasses",
                }
            )
            count = len(observed.get())
            r = await c.post(url, json=payload)
            if not r.is_success:
                return f"{i}: HTTP {r.status_code}", False
            if entry == "stream":
                frames = [
                    json.loads(line[6:])
                    for line in r.text.splitlines()
                    if line.startswith("data: ")
                ]
                if sum(bool(f.get("is_final")) for f in frames) != 1:
                    return f"{i}: invalid stream", False
                body = frames[-1]
            else:
                body = r.json()
            if body.get("error_code") or not len(observed.get()) > count:
                return f"{i}: {body.get('error_code') or 'model missing'}", False
            answer = body.get("content") or body.get("text", "")
            if step.get("repeat"):
                count = len(observed.get())
                again = await c.post(url, json=payload)
                if (
                    len(observed.get()) != count
                    or not again.is_success
                    or not again.json().get("idempotent_replay")
                ):
                    return f"{i}: replay", False
        if step.get("meeting"):
            r = await c.post(
                "/api/memory/sources/pages",
                json={
                    "session_id": "evaluation",
                    "revision": 1,
                    "title": "量产评审",
                    "started_at": datetime.now(UTC).isoformat(),
                    "summary": "生产准备",
                    "open_items": ["供应商单价未定"],
                    "decisions": ["试产推迟一天", "下周五复评"],
                    "items": [
                        {
                            "speaker": "Self",
                            "start_ms": 10,
                            "end_ms": 3000,
                            "text": "试产推迟一天。下周五复评。",
                            "utterance_key": "one",
                        }
                    ],
                },
            )
            assert r.is_success
        if step.get("utter"):
            chat = step.get("conversation", i)
            if chat not in conversations:
                conversations[chat] = (
                    (await h.tree_store.create_session(session_kind="chat"))["id"],
                    None,
                )
            sid, parent = conversations[chat]
            node = await h.tree_store.append_node(
                session_id=sid,
                parent_id=parent,
                role="user",
                node_type="user",
                provenance="owner_direct",
                content=step["utter"],
            )
            conversations[chat] = (sid, node["id"])
        if "dream" in step:
            result = await h.dreaming.run_consolidation()
            if result["status"] != "ok" or result["candidate_count"] != step["dream"]:
                return (
                    f"{i}: dream {result['status']} count {result['candidate_count']}",
                    False,
                )
        rows = await h.journal.profiles.list(history=True)
        candidates = [p for p in rows if p["status"] == "candidate"]
        if step.get("confirm") or step.get("dismiss"):
            for p in candidates:
                if step.get("confirm"):
                    await h.journal.profiles.confirm(p["id"])
                else:
                    await h.journal.profiles.forget(p["id"])
        if step.get("bookmark"):
            notes = Notes(h.db, journal=h.journal)
            entries = (await notes.list(category="bookmark"))["items"]
            if (
                not entries
                or step["bookmark"]
                not in (await notes.get(entries[0]["id"]))["content"]
            ):
                return f"{i}: bookmark", False
        docs = await store.get_texts((USER, INDEX))
        profile = docs.get(USER, "")
        index = docs.get(INDEX, "")
        details = " ".join(
            (await store.get_texts(tuple(await store.list_keys("memory/")))).values()
        )
        if DEBUG:
            print(i, answer[:130], profile[:200], index[:160], flush=True)
        for k, val in dict(
            profile=profile,
            index=index,
            detail=details,
            has=answer,
            candidates=" ".join(p["value"] for p in candidates),
            absent_candidates=" ".join(p["value"] for p in candidates),
            absent=profile + index + details,
            absent_profile=profile,
            **{"not": answer},
        ).items():
            for want in step.get(k, []):
                if (want.casefold() in val.casefold()) == (
                    k in ("absent", "absent_candidates", "absent_profile", "not")
                ):
                    return f"{i}: {k} {want}", False
    return f"{len(case['steps'])} steps", True


async def run(args):
    global DEBUG
    DEBUG = args.debug
    logging.disable(logging.CRITICAL)
    results = []
    with tempfile.TemporaryDirectory(prefix="pa-qwen-eval-") as tmp:
        app = sandbox(Path(tmp))
        async with app.router.lifespan_context(app):
            h = app.state
            cache_read = h.redis_cp.cache_get

            async def cached(k):
                item = await cache_read(k)
                if "hotel:v2:" in k and item is None:
                    if DEBUG:
                        print("cache miss", k, flush=True)
                    raise AssertionError("Unseeded synthetic hotel")
                return item

            h.redis_cp.cache_get = cached
            original = h.llm_router.stream_chat
            calls = []

            async def checked(**kwargs):
                out = await original(**kwargs)
                calls.append(out.model)
                observed.get().append(out.model)
                if args.debug:
                    print("MODEL", out.content[:300], flush=True)
                if out.model != MODEL:
                    raise AssertionError("unexpected model")
                return out

            h.llm_router.stream_chat = checked
            sem = asyncio.Semaphore(args.concurrency)

            async def one(suite, case, turn):
                async with sem:
                    name = f"live-{suite}-{case['id']}-{turn}"
                    with tenant_scope(tenant_id=name, user_id="owner"):
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app),
                            base_url="http://127.0.0.1:8000",
                            headers=auth(app, name),
                        ) as c:
                            observed.set([])
                            start = time.monotonic()
                            try:
                                actual, ok = await (
                                    intent if suite == "intent" else memory
                                )(h, c, case)
                            except Exception as ex:
                                actual, ok = type(ex).__name__, False
                                if args.debug:
                                    import traceback

                                    for f in traceback.extract_tb(ex.__traceback__)[
                                        -5:
                                    ]:
                                        print(Path(f.filename).name, f.lineno, f.name)
                            ok = bool(
                                ok
                                and observed.get()
                                and all(m == MODEL for m in observed.get())
                            )
                            row = dict(
                                round=turn,
                                calls=len(observed.get()),
                                suite=suite,
                                id=case["id"],
                                ok=ok,
                                actual=actual,
                                ms=round((time.monotonic() - start) * 1000),
                            )
                            results.append(row)
                            print(json.dumps(row, ensure_ascii=False), flush=True)

            for turn in range(1, args.rounds + 1):
                for suite in (
                    ["intent", "memory"] if args.suite == "all" else [args.suite]
                ):
                    await asyncio.gather(
                        *(
                            one(suite, c, turn)
                            for c in dataset(
                                "intent_memory"
                                if suite == "intent"
                                else "personal_memory_live"
                            )
                            if not args.ids or c["id"] in args.ids.split(",")
                        )
                    )
    report = dict(
        model=MODEL,
        calls=len(calls),
        passed=sum(r["ok"] for r in results),
        total=len(results),
        results=results,
    )
    print({k: v for k, v in report.items() if k != "results"})
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        )
    return bool(results and calls and all(r["ok"] for r in results))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--suite", choices=["intent", "memory", "all"], default="intent")
    p.add_argument("--rounds", type=int, default=1)
    p.add_argument("--concurrency", type=int, default=2)
    p.add_argument("--ids")
    p.add_argument("--out")
    p.add_argument("--debug", action="store_true")
    args = p.parse_args()
    if args.rounds < 1 or args.concurrency < 1:
        p.error("rounds and concurrency must be positive")
    sys.exit(0 if asyncio.run(run(args)) else 1)
