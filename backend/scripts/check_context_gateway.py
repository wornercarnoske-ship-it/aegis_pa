from __future__ import annotations

import asyncio
import json
import re
import tempfile
from pathlib import Path

# 此独立验收程序需要 aiohttp，仅绑定回环地址。
from aiohttp import ClientSession, web

from aegis_pa.app import create_app
from aegis_pa.config import Settings


async def verify(directory: Path):
    cfg = Settings(DATABASE_URL=f"sqlite+aiosqlite:///{directory}/gateway.db",
                   REDIS_URL="", AEGIS_EXECUTION_MODE="inline",
                   AEGIS_ENABLE_INLINE_SCHEDULER=False)
    cfg.workspace_dir = directory
    cfg.mcp_lock_path = directory / "lock.json"
    upstream = cfg.model_main_base_url.rstrip("/")
    if not re.fullmatch(r"http://[a-zA-Z0-9.:-]+(/[a-zA-Z0-9_/-]+)?", upstream):
        raise ValueError("该本地验收脚本仅接受不含凭据的 HTTP 模型根地址")
    statuses = []
    gateway = web.Application(client_max_size=54000)

    async def forward(request):
        try:
            payload = await request.read()
        except web.HTTPRequestEntityTooLarge as exc:
            statuses.append(str(exc.status))
            raise
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() in {"authorization", "content-type", "x-halliday-deadline-ms"}}
        async with ClientSession() as client, client.post(
            upstream + "/chat/completions", data=payload, headers=headers, allow_redirects=False
        ) as response:
            statuses.append(str(response.status))
            return web.Response(body=await response.read(), status=response.status,
                                headers={"Content-Type": response.headers["Content-Type"]})

    gateway.router.add_post("/chat/completions", forward)
    runner = web.AppRunner(gateway, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        cfg.model_main_base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        cfg.model_main_pool_json = ""
        cfg.model_fast_base_url = cfg.model_main_base_url
        app = create_app(cfg)
        async with app.router.lifespan_context(app):
            h = app.state
            tree = h.tree_store
            sid = (await tree.create_session("长材料回查"))["id"]
            first = await tree.append_node(session_id=sid, parent_id=None, role="user",
                node_type="user", content="预算必须低于700元，保留航班 MU5101。\n" + "A" * 68000)
            result = await h.runtime.run_turn(session_id=sid, user_message="只回答前面记录的航班号。")
            path = await tree.get_branch_path(sid)
            assert path[0]["id"] == first["id"] and len(path[0]["content"]) > 68000
            assert result["status"] == "completed", result["status"]
            assert "MU5101" in result["assistant_node"]["content"]
            assert sum(n["node_type"] == "compaction" for n in path) == 1
            assert "700" in (await tree.get_context_path(sid))[0]["content"]
            replay_codes = list(statuses)
            before = await tree.get_session(sid)
            checks = []
            for tools, prompt, limit in [
                (None, "详细解释如何确定下周的日期，至少写一百字。", 1),
                ([h.tool_registry.get_spec("datetime_calc").to_openai_schema()],
                 "请调用 datetime_calc 工具查询今天的农历日期，只输出工具调用。", 500),
            ]:
                actual = await h.llm_router.stream_chat(
                    messages=[{"role":"user", "content":prompt}], tools=tools, tier="main",
                    run_id="verify", session_id=sid, max_tokens=limit, temperature=0,
                )
                assert (actual.finish_reason == "length" if not tools else bool(actual.tool_calls))
                sealed = await h.runtime.compactor.seal(
                    response=actual, session_id=sid, current_head=before["active_head_id"],
                    expected_version=before["compaction_version"], safe_cut_node_id=first["id"],
                    older_nodes=path[:1], anchors=[], constraints=[], obsolete=set(),
                    stale_values=set(), source_chars=len(first["content"]), prior_compaction="",
                )
                assert not sealed.committed and sealed.mode == "aborted_invalid"
                after = await tree.get_session(sid)
                assert before["compaction_version"] == after["compaction_version"]
                assert before["active_head_id"] == after["active_head_id"]
                assert path == await tree.get_branch_path(sid)
                checks.append(actual.finish_reason)
        print(json.dumps({"http": replay_codes, "nodes_after_retry": len(path), "outcome": result["status"],
                          "rejected_summaries":checks}))
        assert [code for code in replay_codes if code in {"413", "200"}] == ["413", "413", "200", "200"]
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        asyncio.run(verify(Path(root)))
