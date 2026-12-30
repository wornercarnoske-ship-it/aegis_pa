"""Run the user prompts via the real configured model and isolated local services."""

import argparse
import asyncio
import json
import logging
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from aegis_pa.config import Settings
from aegis_pa.connectors import register_all_connectors
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.sdk import AegisHarness

from evals.product import ROOT, cases
from evals.product.fixtures import ZONE, Disconnected, isolated_feeds, seed, state
from evals.product.grade import check_action


def instrument(spec, trace):
    handler = spec.handler

    async def wrapped(args):
        item = {
            "name": spec.name,
            "args": {k: v for k, v in args.items() if not k.startswith("_")},
            "ok": False,
        }
        trace.append(item)
        out = await handler(args)
        item["ok"] = out.ok
        if spec.name == "datetime_calc":
            item["target"] = out.details.get("target_time")
            item["lunar"] = out.details.get("lunar")
        if spec.name == "weather_forecast":
            item["city"] = out.details.get("city")
            item["forecast"] = out.details.get("forecast", [])[:1]
        if spec.name == "email_search":
            item["matches"] = [m["id"] for m in out.details.get("items", [])]
        if spec.name in {"web_search", "news_search", "perplexity_research"}:
            item["urls"] = [r.get("url") for r in out.details.get("results", [])]
        return out

    spec.handler = wrapped


async def run_one(row, work, settings, clients, *, meter=None):
    (work / "AGENTS.md").write_bytes((ROOT.parents[1] / "workspace/AGENTS.md").read_bytes())
    async with await AegisHarness.create(
        workspace_dir=work,
        model_name=settings.model_main_name,
        model_base_url=settings.model_main_base_url,
        model_api_key=settings.model_main_api_key,
        llm_provider=settings.model_main_provider,
    ) as h:
        h.settings.enable_local_mail_cal_sandbox = True
        h.settings.amap_api_key = ""
        h.settings.perplexity_api_key = ""
        if meter is not None:
            from aegis_pa.llm.gateway import EndpointPool

            from evals.product.model_run import configure

            configure(h.settings, settings, work)
            h.llm_router.endpoint_pool = EndpointPool.from_settings(h.settings)
            meter.watch(h.llm_router)
        else:
            clients.add(h.llm_router._client)
        register_all_connectors(
            h.tool_registry,
            settings=h.settings,
            db=h.db,
            redis_cp=h.redis_cp,
            google_oauth=Disconnected(),
            q_llm=QuarantineExtractor(h.llm_router),
        )
        trace = []
        for spec in h.tool_registry.list_specs():
            instrument(spec, trace)
        await seed(h.db)
        sid = (await h.create_session())["id"]
        record = {
            "id": row["id"],
            "date": datetime.now(ZONE).date().isoformat(),
            "initial": await state(h.db),
            "turns": [],
        }
        for prompt in row["turns"]:
            start = len(trace)
            result = await h.run(sid, prompt)
            approvals = await h.hitl_manager.list_actions(session_id=sid)
            record["turns"].append(
                {
                    "answer": (result["assistant_node"] or {}).get("content", ""),
                    "status": result["status"],
                    "calls": trace[start:],
                    "usage": result["usage"],
                    "actions": [
                        {k: a[k] for k in ("tool_name", "args", "status")} for a in approvals
                    ],
                    "state": await state(h.db),
                }
            )
        pending = [a for a in approvals if a["status"] == "PENDING_APPROVAL"]
        if (
            row.get("action") in {"approve_twice", "approve_undo", "reject"}
            and len(pending) == len(approvals) == 1
        ):
            if record["turns"][-1]["state"] != record["initial"]:
                return record
            check_action(row["id"], pending[0])
            aid = pending[0]["action_id"]
            outcome = await (h.reject(aid) if row["action"] == "reject" else h.approve(aid))
            record["decision"] = outcome["status"]
            record["after"] = await state(h.db)
            if row["action"] == "approve_twice":
                record["replay"] = (await h.approve(aid))["idempotent_replay"]
                record["twice"] = await state(h.db)
            if row["action"] == "approve_undo":
                record["undo"] = (await h.undo(aid))["status"]
                record["undone"] = await state(h.db)
        clients.discard(h.llm_router._client)
        return record


async def collect(out, ids, concurrency):
    settings = Settings()
    clients = set()
    sem = asyncio.Semaphore(max(1, min(settings.model_main_max_concurrency, concurrency)))
    selected = [r for r in cases("assistant") if not ids or r["id"] in ids]
    if not selected or set(ids) - {r["id"] for r in selected}:
        raise ValueError("Unknown assistant case id")
    out.mkdir(parents=True, exist_ok=False)

    async def job(row):
        async with sem:
            t0 = monotonic()
            try:
                with TemporaryDirectory() as work:
                    record = await run_one(row, Path(work), settings, clients)
            except Exception as exc:  # noqa: BLE001 - isolate each case and never log credentials
                record = {"id": row["id"], "error": type(exc).__name__}
            record["seconds"] = round(monotonic() - t0, 2)
            (out / (row["id"] + ".json")).write_text(
                json.dumps(record, ensure_ascii=False, indent=2)
            )
            print(
                row["id"],
                record.get("error") or [t["status"] for t in record["turns"]],
                record["seconds"],
                flush=True,
            )

    with isolated_feeds(clients):
        await asyncio.gather(*(job(row) for row in selected))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("--ids", nargs="+", default=[])
    parser.add_argument("--concurrency", type=int, default=4, choices=range(1, 7))
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    asyncio.run(collect(args.out, args.ids, args.concurrency))
