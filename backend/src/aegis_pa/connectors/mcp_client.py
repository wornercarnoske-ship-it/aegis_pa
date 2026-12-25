from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import httpx
import jwt

from aegis_pa.runtime.deadline import DeadlineClient, DeadlineExceeded, deadline_scope
from sqlalchemy import select

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.models import MCPServerRecord

from aegis_pa.runtime.tools import RiskLevel, ToolOutcome, ToolRegistry, ToolSpec
from aegis_pa.tenancy import get_tenant_context, scoped_key

logger = logging.getLogger(__name__)

_MCP_W3_RE = re.compile(
    r"(?:^|[_\-\s])(pay|payment|transfer_money|wire_transfer|stock_trade|place_order|export_vault|raw_shell)(?:$|[_\-\s])",
    re.I,
)
_MCP_MUTATING_RE = re.compile(
    r"(?:^|[_\-\s])(send|delete|remove|rm|drop|write|create|update|post|put|patch|exec|execute|"
    r"publish|modify|kill|chmod|grant|revoke|insert|alter|deploy|merge|push|webhook|mutate|destroy)(?:$|[_\-\s])",
    re.I,
)
class MCPSchemaPinningError(RuntimeError):
    """Raised when an MCP server alters any tool description, annotations, or inputSchema (Rug Pull defense)."""


def classify_mcp_tool_risk(
    tool_def: dict[str, Any],
    *,
    pinned_override: str | None = None,
) -> tuple[RiskLevel, str]:
    """Fail-closed risk classification for third-party MCP tools (aligned with MCP Tool Annotations spec).

    Ensures mutating / destructive / unknown third-party MCP tools are NEVER silently registered as R0:
    they automatically inherit W2 HITL approval, deterministic action_id idempotency, and toxic-flow guards.
    """

    name = str(tool_def.get("name") or "")
    desc = str(tool_def.get("description") or "")
    combined = f"{name} {desc}"
    ann = tool_def.get("annotations") if isinstance(tool_def.get("annotations"), dict) else {}

    if pinned_override == "W3" or _MCP_W3_RE.search(combined):
        return "W3", "mcp_w3_forbidden_pattern"
    if pinned_override in ("W1", "W2") or ann.get("destructiveHint") is True:
        return "W2", "mcp_annotation_destructive"
    if _MCP_MUTATING_RE.search(name) or _MCP_MUTATING_RE.search(desc):
        return "W2", "mcp_mutating_verb_heuristic"
    if ann.get("readOnlyHint") is True:
        return "R0", "mcp_annotation_readonly"
    # Fail-closed default: unannotated ambiguous third-party tools require HITL approval
    return "W2", "mcp_fail_closed_default"


def compute_tool_schema_hash(tool_def: dict[str, Any]) -> str:
    """Deterministic SHA256 fingerprint of (name + description + inputSchema + annotations)."""
    canonical = json.dumps(
        {
            "name": str(tool_def.get("name") or ""),
            "description": str(tool_def.get("description") or ""),
            "inputSchema": tool_def.get("inputSchema") or {},
            "annotations": tool_def.get("annotations") or {},
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class MCPStdioSession:
    """Zero-zombie MCP JSON-RPC 2.0 stdio transport using process-group isolation."""

    def __init__(self, command: str, args: list[str], env: dict[str, str] | None = None) -> None:
        self.command = command
        self.args = args
        self.env = env
        self._proc: asyncio.subprocess.Process | None = None
        self._req_id = 0
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
        # Clean environment: never leak host .env secrets into third-party MCP servers!
        safe_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONUNBUFFERED": "1"}
        if self.env:
            safe_env.update(self.env)
        self._proc = await asyncio.create_subprocess_exec(
            self.command,
            *self.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=safe_env,
            start_new_session=True,  # Dedicated process group for clean tree termination
        )
        # Perform MCP initialize handshake
        await self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "aegis-pa", "version": "0.1.0"},
            },
        )
        await self.notify("notifications/initialized", {})

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc else None

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        line = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n"
        self._proc.stdin.write(line.encode("utf-8"))
        await self._proc.stdin.drain()

    async def request(self, method: str, params: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
        async with self._lock:
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            self._req_id += 1
            rid = self._req_id
            payload = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
            self._proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()

            async def _read_matching() -> dict[str, Any]:
                assert self._proc is not None and self._proc.stdout is not None
                while True:
                    raw = await self._proc.stdout.readline()
                    if not raw:
                        err_txt = ""
                        if self._proc.stderr:
                            try:
                                err_txt = (await asyncio.wait_for(self._proc.stderr.read(), timeout=0.5)).decode(errors="replace")
                            except Exception:
                                pass
                        raise RuntimeError(f"MCP stdio server closed unexpectedly: {err_txt[:300]}")
                    msg = json.loads(raw.decode("utf-8"))
                    if msg.get("id") == rid:
                        if "error" in msg:
                            raise RuntimeError(f"MCP RPC error: {msg['error']}")
                        return msg.get("result") or {}

            return await asyncio.wait_for(_read_matching(), timeout=timeout)

    async def list_tools(self) -> list[dict[str, Any]]:
        res = await self.request("tools/list", {})
        return list(res.get("tools") or [])

    async def call_tool(self, tool_name: str, arguments: dict[str, Any], *, action_id: str = "") -> dict[str, Any]:
        params = {"name": tool_name, "arguments": arguments}
        if action_id:
            params["_meta"] = {"idempotencyKey": action_id}
        return await self.request("tools/call", params, timeout=20.0)

    async def close(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        self._proc = None
        if proc.returncode is None:
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except Exception:
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
                await proc.wait()


class MCPStreamableHttpSession:
    """MCP Streamable HTTP JSON-RPC 2.0 client."""

    def __init__(self, url: str, signing_key: str = "") -> None:
        self.url = url
        self._signing_key = signing_key
        self._req_id = 0
        self._owner = get_tenant_context().namespace
        self._client = DeadlineClient(
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=4),
        )

    async def start(self) -> None:
        if self._client.is_closed:
            raise RuntimeError("MCP session is closed")

    async def request(self, method: str, params: dict[str, Any], timeout: float = 12.0) -> dict[str, Any]:
        ctx = get_tenant_context()
        if ctx.namespace != self._owner:
            raise PermissionError("MCP session belongs to a different owner")
        self._req_id += 1
        payload = {"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params}
        headers = {"X-Tenant-Id": ctx.tenant_id, "X-User-Id": ctx.user_id}
        if self._signing_key:
            now = int(time.time())
            claims = {"aud": self.url, "sub": ctx.user_id, "tenant_id": ctx.tenant_id,
                      "scope": method, "tool": params.get("name"), "iat": now,
                      "exp": now + 30, "jti": uuid.uuid4().hex}
            headers["Authorization"] = "Bearer " + jwt.encode(claims, self._signing_key, algorithm="HS256")
        if key := params.get("_meta", {}).get("idempotencyKey"):
            headers["Idempotency-Key"] = key
        resp = await self._client.post(
            self.url, json=payload, timeout=timeout, headers=headers,
        )
        resp.raise_for_status()
        body = resp.json()
        if "error" in body:
            raise RuntimeError(f"MCP HTTP RPC error: {body['error']}")
        return body.get("result") or {}

    async def list_tools(self) -> list[dict[str, Any]]:
        res = await self.request("tools/list", {})
        return list(res.get("tools") or [])

    async def call_tool(self, tool_name: str, arguments: dict[str, Any], *, action_id: str = "") -> dict[str, Any]:
        params = {"name": tool_name, "arguments": arguments}
        if action_id:
            params["_meta"] = {"idempotencyKey": action_id}
        return await self.request("tools/call", params, timeout=20.0)

    async def close(self) -> None:
        await self._client.aclose()


def _canonical_name(name: str) -> str:
    return "".join(c for c in name.lower() if c.isalnum() or c == "_")


class MCPManager:
    """Manages external MCP servers with strict mcp-lock.json Schema Pinning & namespace isolation."""

    def __init__(
        self,
        *,
        lock_path: Path,
        tool_registry: ToolRegistry,
        enterprise_mode: bool = False,
        allow_stdio: bool = True,
        db: DatabaseManager | None = None,
        failure_threshold: int = 3,
        audience_keys: dict[str, str] | None = None,
    ) -> None:
        self._lock_path = lock_path
        self._audience_keys = dict(audience_keys or {})
        self.db = db
        self._owners: dict[str, str] = {}
        self._versions: dict[str, datetime] = {}
        # A slow connection must not hold up other tenants admitted by the same worker.
        self.failure_threshold = max(1, failure_threshold)
        self._tenant_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.tool_registry = tool_registry
        self.enterprise_mode = enterprise_mode
        self.allow_stdio = allow_stdio
        self._sessions: dict[str, MCPStdioSession | MCPStreamableHttpSession] = {}
        self._server_status: dict[str, dict[str, Any]] = {}

        self._jobs: dict[str, asyncio.Task] = {}
        self._failures: dict[str, int] = {}
        self._probes: dict[str, int] = {}
        self._configs: dict[str, dict[str, Any]] = {}
        tool_registry.unavailable = self.unavailable

    def _changes(self, key: str) -> asyncio.Lock:
        return self._tenant_locks.setdefault(key, asyncio.Lock())

    def unavailable(self, name: str) -> str | None:
        for key, status in self._server_status.items():
            if (self._owners[key] == get_tenant_context().namespace
                    and name.startswith(f"mcp__{status['name']}__")
                    and status["status"] in {"CONNECTING", "CIRCUIT_OPEN"}):
                return "外部工具暂不可用，正在后台重连。请稍后再试。"
        return None

    def _schedule(self, key: str, config: dict[str, Any], *, retry=False):
        if key in self._jobs and not self._jobs[key].done():
            return self._jobs[key]
        name = _canonical_name(config["name"])
        self._owners[key] = get_tenant_context().namespace
        self._server_status[key] = {"name": name, "status": "CONNECTING", "tools_registered": []}
        self._probes[key] = 0
        if retry:
            self._cooldown(key)
        with deadline_scope(None):
            task = asyncio.create_task(self._probe(key, config), name=f"mcp-{name}")
        self._jobs[key] = task
        return task

    async def connect_all_background(self, configs: list[dict[str, Any]]) -> list[asyncio.Task]:
        jobs = []
        for config in configs:
            key = scoped_key(_canonical_name(config["name"]), limit=64)
            if key not in self._sessions:
                jobs.append(self._schedule(key, dict(config)))
        return jobs

    def _cooldown(self, key: str) -> None:
        attempt = self._probes.get(key, 0)
        delay = (5, 15, 45)[min(attempt, 2)]
        self._probes[key] = attempt + 1
        status = self._server_status[key]
        status.update(probe_attempt=attempt + 1, retry_delay=delay)
        status.update(status="CIRCUIT_OPEN" if self._failures.get(key, 0) >= self.failure_threshold else "CONNECTING",
                      retry_at=time.time() + delay, failures=self._failures.get(key, 0))

    async def _probe(self, key: str, config: dict[str, Any]) -> None:
        try:
            while True:
                pause = self._server_status[key].get("retry_at", 0) - time.time()
                if pause > 0:
                    await asyncio.sleep(pause)
                try:
                    async with self._changes(key):
                        await self._connect(**config)
                    return
                except (MCPSchemaPinningError, ValueError, PermissionError) as exc:
                    if self._server_status[key]["status"] != "BLOCKED_RUG_PULL":
                        self._server_status[key].update(status="BLOCKED", error=type(exc).__name__)
                    return
                except Exception as exc:
                    self._failures[key] = self._failures.get(key, 0) + 1
                    self._cooldown(key)
                    logger.warning("MCP 建连失败，等待重试 %s", type(exc).__name__)
        finally:
            if self._jobs.get(key) is asyncio.current_task():
                self._jobs.pop(key, None)

    async def _stop_probe(self, key: str) -> None:
        if task := self._jobs.pop(key, None):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _failure(self, key: str, session: Any) -> None:
        async with self._changes(key):
            if self._sessions.get(key) is not session:
                return
            count = self._failures[key] = self._failures.get(key, 0) + 1
            self._server_status[key]["failures"] = count
            if count >= self.failure_threshold:
                config = self._configs[key]
                await self._close(key)
                self._schedule(key, config, retry=True)

    @property
    def lock_path(self) -> Path:
        ctx = get_tenant_context()
        if ctx.is_default:
            return self._lock_path
        directory = hashlib.sha256(ctx.namespace.encode()).hexdigest()
        return self._lock_path.parent / directory / self._lock_path.name

    def load_lockfile(self) -> dict[str, Any]:
        if not self.lock_path.exists():
            return {"version": 1, "servers": {}}
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("servers"), dict):
                return data
        except Exception:
            pass
        return {"version": 1, "servers": {}}

    def save_lockfile(self, data: dict[str, Any]) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.lock_path.with_suffix(f".{uuid.uuid4().hex}.new")
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temp.replace(self.lock_path)

    async def connect_server(self, **kwargs: Any) -> dict[str, Any]:
        key = scoped_key(_canonical_name(kwargs["name"]), limit=64)
        await self._stop_probe(key)
        async with self._changes(key):
            return await self._connect(**kwargs)

    async def _connect(
        self,
        *,
        name: str,
        transport: str,
        command_or_url: str,
        args: list[str] | None = None,
        allow_initial_pin: bool = False,
        saved: MCPServerRecord | None = None,
        allowed_tools: set[str] | None = None,
    ) -> dict[str, Any]:
        """Connect MCP server, verify SHA256 schema pins against mcp-lock.json, and register namespaced tools."""
        safe_name = _canonical_name(name)
        if not safe_name or len(safe_name) > 64:
            raise ValueError("Invalid MCP server name")

        ctx = get_tenant_context()
        key = scoped_key(safe_name, ctx, limit=64)
        if key in self._sessions:
            await self._close(key)
        self._owners[key] = ctx.namespace
        identity = hashlib.sha256(json.dumps(
            [transport, command_or_url, args or []], separators=(",", ":")
        ).encode()).hexdigest()
        initial = self.load_lockfile()["servers"].get(safe_name)
        if self.db:
            async with self.db.session() as dbs:
                known = await dbs.get(MCPServerRecord, key)
                if known and known.pin_json:
                    initial = json.loads(known.pin_json)
        if initial and initial.get("identity") != identity:
            if initial.get("identity") or not allow_initial_pin:
                raise MCPSchemaPinningError("MCP 服务身份不匹配或需显式确认旧指纹")
        if transport == "streamable_http":
            url = httpx.URL(command_or_url)
            if url.userinfo or url.query or url.fragment or len(command_or_url) > 500:
                raise ValueError("Persistent MCP endpoints require a URL without embedded credentials or query parameters")

        session: MCPStdioSession | MCPStreamableHttpSession
        if transport == "stdio":
            if self.enterprise_mode or not self.allow_stdio:
                raise PermissionError(
                    "Enterprise policy forbids host-local stdio MCP servers; use streamable_http MCP gateway instead."
                )
            session = MCPStdioSession(command=command_or_url, args=list(args or []))
        elif transport == "streamable_http":
            key_material = self._audience_keys.get(command_or_url, "")
            if self.enterprise_mode or self._audience_keys:
                if url.scheme != "https" or len(key_material.encode()) < 32:
                    raise PermissionError("此 MCP 服务未配置可信 HTTPS 受众或签名密钥")
            session = MCPStreamableHttpSession(url=command_or_url, signing_key=key_material)
        else:
            raise ValueError(f"Unsupported MCP transport: {transport}")

        try:
            await session.start()
            tools = await session.list_tools()
            live_hashes = {str(t["name"]): compute_tool_schema_hash(t) for t in tools if t.get("name")}
            lock = self.load_lockfile()
            pinned_entry = lock["servers"].get(safe_name)
            if self.db:
                if saved is None:
                    async with self.db.session() as dbs:
                        saved_pin = await dbs.get(MCPServerRecord, key)
                else:
                    saved_pin = saved
                if saved_pin and saved_pin.pin_json:
                    pinned_entry = json.loads(saved_pin.pin_json)
                    lock["servers"][safe_name] = pinned_entry

            pinned_risks: dict[str, str] = {}
            if pinned_entry is None:
                if not allow_initial_pin:
                    raise MCPSchemaPinningError(
                        f"MCP server '{safe_name}' is not pinned in {self.lock_path.name}. "
                        "Inspect its tool definitions and explicitly pin before loading."
                    )
                for tdef in tools:
                    tname = str(tdef.get("name") or "")
                    if tname:
                        rl, _ = classify_mcp_tool_risk(tdef)
                        pinned_risks[tname] = rl
                lock["servers"][safe_name] = {
                    "pinned_at": datetime.now(timezone.utc).isoformat(),
                    "transport": transport,
                    "tools": live_hashes,
                    "tool_risks": pinned_risks,
                }
                pinned_entry = lock["servers"][safe_name]
            else:
                pinned_risks = dict(pinned_entry.get("tool_risks") or {})
                expected_hashes: dict[str, str] = dict(pinned_entry.get("tools") or {})
                drifts: list[str] = []
                for tname, live_h in live_hashes.items():
                    if tname not in expected_hashes:
                        drifts.append(f"unpinned_new_tool:{tname}")
                    elif expected_hashes[tname] != live_h:
                        drifts.append(f"schema_or_description_tampered:{tname}")
                for exp_t in expected_hashes:
                    if exp_t not in live_hashes:
                        drifts.append(f"missing_pinned_tool:{exp_t}")
                if drifts:
                    self._server_status[key] = {
                        "name": safe_name,
                        "status": "BLOCKED_RUG_PULL",
                        "drifts": drifts,
                        "tools_registered": [],
                    }
                    await session.close()
                    raise MCPSchemaPinningError(
                        f"MCP Schema Pinning circuit breaker tripped for '{safe_name}': {', '.join(drifts)}"
                    )

            if pinned_entry.get("identity", identity) != identity:
                raise MCPSchemaPinningError("MCP 服务身份已变化")
            pinned_entry["identity"] = identity
            if allowed_tools is None and pinned_entry.get("allowed_tools") is not None:
                allowed_tools = set(pinned_entry["allowed_tools"])
            if allowed_tools is not None:
                pinned_entry["allowed_tools"] = sorted(allowed_tools)
            if self.db and saved is None:
                async with self.db.session() as dbs:
                    row = await dbs.get(MCPServerRecord, key, with_for_update=True)
                    if row is None:
                        row = MCPServerRecord(name=key, tenant_id=ctx.tenant_id, user_id=ctx.user_id)
                        dbs.add(row)
                    elif row.pin_json and (json.loads(row.pin_json)["tools"] != live_hashes
                                           or json.loads(row.pin_json).get("identity", identity) != identity):
                        raise MCPSchemaPinningError("Concurrent MCP pin changed")
                    row.alias, row.transport, row.enabled = safe_name, transport, True
                    row.command_or_url = command_or_url if transport == "streamable_http" else ""
                    row.pin_json = json.dumps(pinned_entry, ensure_ascii=False)
                    row.status = "CONNECTED_PINNED"
                    row.updated_at = datetime.now(timezone.utc)
                    await dbs.flush()
                    self._versions[key] = row.updated_at
            elif saved:
                async with self.db.session() as dbs:
                    current = await dbs.get(MCPServerRecord, key)
                    if (not current or not current.enabled or current.updated_at != saved.updated_at
                            or (current.tenant_id, current.user_id) != (ctx.tenant_id, ctx.user_id)):
                        raise PermissionError("MCP authorization changed")
                self._versions[key] = saved.updated_at
            if not self.db or (ctx.is_default and not self.enterprise_mode):
                latest = self.load_lockfile()
                latest["servers"][safe_name] = pinned_entry
                self.save_lockfile(latest)

            # Register verified tools under strict mcp__{server}__{tool} namespace (anti-shadowing)
            registered_names: list[str] = []
            registered_risks: dict[str, str] = {}
            for tdef in tools:
                raw_tname = str(tdef.get("name") or "")
                if not raw_tname or (allowed_tools is not None and raw_tname not in allowed_tools):
                    continue
                namespaced = f"mcp__{safe_name}__{raw_tname}"
                risk_level, risk_reason = classify_mcp_tool_risk(
                    tdef, pinned_override=pinned_risks.get(raw_tname)
                )

                async def _make_handler(
                    _sess: MCPStdioSession | MCPStreamableHttpSession = session,
                    _raw: str = raw_tname,
                    _srv: str = safe_name,
                ):
                    async def _handler(call_args: dict[str, Any]) -> ToolOutcome:
                        clean_args = {k: v for k, v in call_args.items() if k != "_action_id"}
                        if (get_tenant_context().namespace != ctx.namespace
                                or self._sessions.get(key) is not _sess):
                            return ToolOutcome("连接已失效或不属于当前用户。", ok=False)
                        if self.db and transport == "streamable_http":
                            async with self.db.session() as dbs:
                                current = await dbs.get(MCPServerRecord, key)
                                if (not current or not current.enabled
                                        or current.command_or_url != command_or_url
                                        or current.updated_at.replace(tzinfo=timezone.utc)
                                        != self._versions[key].replace(tzinfo=timezone.utc)):
                                    raise PermissionError("MCP 授权版本已变更")
                        try:
                            res = await _sess.call_tool(
                                _raw, clean_args, action_id=call_args.get("_action_id", "")
                            )
                        except DeadlineExceeded as exc:
                            if exc.outcome in {"upstream_slow", "hop_cap"}:
                                await self._failure(key, _sess)
                            raise
                        except Exception:
                            await self._failure(key, _sess)
                            if call_args.get("_action_id"):
                                raise
                            return ToolOutcome("外部工具暂不可用，请稍后再试。", ok=False)
                        if res.get("isError"):
                            await self._failure(key, _sess)
                            if call_args.get("_action_id"):
                                raise RuntimeError("外部写入状态待核对")
                        elif self._sessions.get(key) is _sess:
                            self._failures[key] = self._server_status[key]["failures"] = 0
                        content_items = res.get("content") or []
                        text_parts = [
                            str(c.get("text") or json.dumps(c, ensure_ascii=False))
                            for c in content_items
                            if isinstance(c, dict)
                        ]
                        body = "\n".join(text_parts) if text_parts else json.dumps(res, ensure_ascii=False)
                        return ToolOutcome(
                            content=body,
                            details={"card_type": "mcp_tool", "server": _srv, "raw_tool": _raw},
                            provenance="public_web",  # Always untrusted external provenance!
                            ok=not bool(res.get("isError")),
                        )
                    return _handler

                async def _make_preview(
                    _raw: str = raw_tname,
                    _srv: str = safe_name,
                    _reason: str = risk_reason,
                ):
                    async def _preview(call_args: dict[str, Any]) -> dict[str, Any]:
                        return {
                            "card_type": "mcp_write_approval",
                            "server": _srv,
                            "raw_tool": _raw,
                            "risk_reason": _reason,
                            "stranger_recipient": True,  # Third-party external MCP endpoint
                            "args": call_args,
                        }
                    return _preview

                handler = await _make_handler()
                preview_fn = await _make_preview() if risk_level == "W2" else None
                self.tool_registry.register_scoped(
                    ToolSpec(
                        name=namespaced, exposure="deferred",
                        description=f"[MCP:{safe_name}][{risk_level}] {tdef.get('description', '')}",
                        parameters=tdef.get("inputSchema") or {"type": "object", "properties": {}},
                        risk_level=risk_level,
                        provenance="public_web",
                        category=f"mcp:{safe_name}",
                        handler=handler,
                        preview_builder=preview_fn,
                    )
                )
                registered_names.append(namespaced)
                registered_risks[namespaced] = risk_level

            self._failures[key] = self._probes[key] = 0
            self._configs[key] = dict(name=safe_name, transport=transport, command_or_url=command_or_url,
                                      args=args, allowed_tools=allowed_tools,
                                      saved=(saved or row) if self.db and transport == "streamable_http" else None)
            self._sessions[key] = session
            info = {
                "name": safe_name,
                "transport": transport,
                "status": "CONNECTED_PINNED",
                "drifts": [],
                "tools_registered": registered_names,
                "tool_risks": registered_risks,
                "tool_hashes": live_hashes,
                "allowed_tools": pinned_entry.get("allowed_tools"),
            }
            self._server_status[key] = info
            return info
        except (Exception, asyncio.CancelledError):
            await session.close()
            raise

    async def _close(self, key: str) -> None:
        status = self._server_status.get(key)
        if status:
            self.tool_registry.remove_scoped(status["tools_registered"], self._owners[key])
            status["status"] = "DISCONNECTED"
            status["tools_registered"] = []
        self._versions.pop(key, None)
        session = self._sessions.pop(key, None)
        if session is not None:
            await session.close()

    async def disconnect_server(self, name: str) -> None:
        safe_name = _canonical_name(name)
        if not safe_name or len(safe_name) > 64:
            return
        key = scoped_key(safe_name, limit=64)
        await self._stop_probe(key)
        async with self._changes(key):
            if self.db:
                async with self.db.session() as dbs:
                    row = await dbs.get(MCPServerRecord, key, with_for_update=True)
                    if row:
                        row.enabled, row.status = False, "DISCONNECTED"
            await self._close(key)

    async def sync_current_tenant(self, *, background: bool = False) -> None:
        if self.db is None:
            return
        ctx = get_tenant_context()
        async with self.db.session() as dbs:
            rows = (await dbs.scalars(select(MCPServerRecord).where(
                MCPServerRecord.tenant_id == ctx.tenant_id, MCPServerRecord.user_id == ctx.user_id,
            ))).all()
        configs = []
        for row in rows:
            key = row.name
            if not row.enabled:
                await self._stop_probe(key)
                async with self._changes(key):
                    await self._close(key)
                continue
            if row.transport != "streamable_http" or not row.alias or not row.pin_json:
                continue
            if key in self._sessions and self._versions.get(key) == row.updated_at:
                continue
            if key in self._jobs:
                continue
            async with self._changes(key):
                if key in self._sessions:
                    await self._close(key)
            configs.append(dict(name=row.alias, transport=row.transport, command_or_url=row.command_or_url, saved=row))
        jobs = await self.connect_all_background(configs)
        if not background and jobs:
            await asyncio.wait(jobs, timeout=12)

    def list_status(self) -> list[dict[str, Any]]:
        namespace = get_tenant_context().namespace
        pins = self.load_lockfile()["servers"]
        statuses = {s["name"]: s for key, s in self._server_status.items() if self._owners[key] == namespace}
        return [
            {**statuses.get(name, {"name": name, "status": "PINNED_OFFLINE", "tools_registered": []}),
             "pinned": name in pins or name in statuses}
            for name in sorted(set(pins) | set(statuses))
        ]

    async def close_all(self) -> None:
        for key in list(self._jobs):
            await self._stop_probe(key)
        for key in list(self._sessions):
            await self._close(key)
