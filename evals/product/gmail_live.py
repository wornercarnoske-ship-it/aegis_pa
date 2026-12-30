"""Opt-in Gmail integration checks. Only aggregate evidence crosses the tool boundary."""

import argparse
import asyncio
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from aegis_pa.config import Settings
from aegis_pa.connectors.email_client import GMAIL_BASE, register_email_tools
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.infra.redis_client import RedisControlPlane
from aegis_pa.llm.q_llm import QuarantineExtractor
from aegis_pa.runtime.tools import ToolOutcome, ToolRegistry
from aegis_pa.sdk import AegisHarness
from aegis_pa.security.google_oauth import GoogleOAuthManager
from aegis_pa.security.vault import CredentialVault

from evals.product.model_run import Meter, configure

CHECKS = [
    ("G01", "请查一下我的 Gmail 收件箱里有没有邮件？", "in:inbox"),
    ("G02", "那收件箱里有没有未读邮件？", "in:inbox is:unread"),
    ("G03", "请查一下我的 Gmail 已发送文件夹里有没有邮件？", "in:sent"),
]
PRIVACY = "只回答有或没有，不要显示发件人、主题或正文。"
LIST_URL = f"{GMAIL_BASE}/messages"


class ReadOnly:
    """Limit the Google grant, paths, filters, page size and fields independently of the model."""

    def __init__(self, oauth):
        self.oauth = oauth
        self.expected = ""
        self.allowed_meta = set()
        self.reads = 0
        self.rejected = 0
        self.evidence = []

    async def get_status(self):
        status = await self.oauth.get_status()
        if not status.connected or not status.capabilities.get("gmail_read"):
            raise PermissionError("Google Gmail read access required")
        return SimpleNamespace(connected=True, capabilities={"gmail_read": True})

    async def request_google_api(self, method, url, *, params):
        if method == "GET" and url == LIST_URL and self.expected:
            terms = set(params["q"].lower().split())
            if terms == set(self.expected.split()):
                res = await self.oauth.request_google_api(
                    method,
                    url,
                    params={
                        "q": params["q"],
                        "maxResults": 1,
                        "fields": "messages/id,nextPageToken",
                    },
                )
                res.raise_for_status()
                self.allowed_meta = {f"{url}/{m['id']}" for m in res.json().get("messages", [])}
                self.reads += 1
                return res
        elif method == "GET" and url in self.allowed_meta and params.get("format") == "metadata":
            res = await self.oauth.request_google_api(
                method,
                url,
                params={"format": "metadata", "fields": "id"},
            )
            res.raise_for_status()
            self.reads += 1
            return res
        self.rejected += 1
        raise PermissionError("Gmail probe scope")


def register_search(h, proxy):
    catalog = ToolRegistry(projector=h.projector)
    register_email_tools(
        catalog,
        settings=h.settings,
        db=h.db,
        google_oauth=proxy,
        q_llm=QuarantineExtractor(h.llm_router),
    )
    spec = catalog.get_spec("email_search")
    original = spec.handler

    async def aggregate(args):
        try:
            result = await original(args)
            if result.ok and result.details["source"] == "gmail_api":
                found = bool(result.details["items"])
                if found != bool(proxy.allowed_meta):
                    raise RuntimeError("Incomplete Gmail evidence")
                proxy.evidence.append(found)
                return ToolOutcome(
                    content="有匹配邮件" if found else "没有匹配邮件",
                    details={"items": [{}] if found else []},
                    provenance="private_email",
                )
        except Exception:  # noqa: BLE001 - never forward connector exceptions or private IDs
            proxy.rejected += 1
        return ToolOutcome("无法验证检索结果", ok=False)

    spec.handler = aggregate
    h.register_tool(spec)


async def probe(settings, oauth, work):
    proxy = ReadOnly(oauth)
    await proxy.get_status()
    results = []
    async with await AegisHarness.create(
        workspace_dir=work,
        model_name=settings.model_main_name,
        model_base_url=settings.model_main_base_url,
        model_api_key=settings.model_main_api_key,
        llm_provider=settings.model_main_provider,
    ) as h:
        configure(h.settings, settings, work)
        h.settings.enable_local_mail_cal_sandbox = False
        h.runtime.google_oauth = proxy
        register_search(h, proxy)
        meter = Meter()
        meter.watch(h.llm_router)
        for key, prompt, expected in CHECKS:
            if key != "G02":
                sid = (await h.create_session())["id"]
            proxy.expected = expected
            proxy.allowed_meta.clear()
            proxy.evidence.clear()
            proxy.reads = proxy.rejected = 0
            before = meter.metrics()
            try:
                answer = await h.run(sid, prompt + PRIVACY)
                text = (answer["assistant_node"] or {}).get("content", "").strip()
                found = proxy.evidence[-1]
                ok = (
                    all(e == found for e in proxy.evidence)
                    and text
                    in (
                        {"已找到匹配邮件。", "有。", "有"}
                        if found
                        else {"未找到匹配邮件。", "没有。", "没有"}
                    )
                    and not await h.hitl_manager.list_actions(session_id=sid)
                )
            except Exception:  # noqa: BLE001 - suppress private exception details
                ok = False
            delta = {
                k: meter.metrics()[k] - before[k]
                for k in ("product_calls", "http_ok", "model_errors")
            }
            results.append(
                {
                    "id": key,
                    "passed": bool(
                        ok and proxy.reads and not proxy.rejected and delta["product_calls"]
                    ),
                    # Even the number of metadata calls could disclose a positive match.
                    "gmail_success": bool(proxy.reads),
                    "blocked": proxy.rejected,
                    **delta,
                }
            )
            print(results[-1], flush=True)
    return results


async def run():
    settings = Settings()
    db = DatabaseManager(
        settings.database_url,
        enable_rls=settings.aegis_db_enable_rls,
        rls_role=settings.aegis_db_rls_role,
    )
    try:
        oauth = GoogleOAuthManager(
            settings=settings,
            db=db,
            redis_cp=RedisControlPlane(),
            vault=CredentialVault(settings.aegis_vault_master_key or settings.aegis_session_secret),
        )
        with TemporaryDirectory() as tmp:
            return await probe(settings, oauth, Path(tmp))
    finally:
        await db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    if args.out.exists():
        parser.error("Use a new output path")
    logging.disable(logging.CRITICAL)
    try:
        rows = asyncio.run(run())
    except Exception as exc:  # noqa: BLE001 - suppress private exception details
        raise SystemExit(type(exc).__name__) from None
    with args.out.open("x") as f:
        json.dump(rows, f, indent=2)
        f.write("\n")
    raise SystemExit(0 if all(row["passed"] for row in rows) else 1)
