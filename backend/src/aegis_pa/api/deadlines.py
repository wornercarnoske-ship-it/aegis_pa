from __future__ import annotations

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from aegis_pa.runtime.deadline import (
    DEADLINE_HEADER, OUTCOME_HEADER, Deadline, DeadlineExceeded, deadline_scope,
)


class DeadlineMiddleware:
    def __init__(self, app: ASGIApp, default_ms: int):
        self.app = app
        self.default_ms = default_ms

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        chat = path == "/api/main/message" or (
            path.startswith("/api/sessions/") and path.endswith("/messages")
        )
        headers = Headers(scope=scope)
        values = headers.getlist(DEADLINE_HEADER)
        legacy = headers.getlist("X-Deadline-Ms") if chat else []
        if not values and not legacy and not chat and path not in {"/api/assistant/stream", "/api/assistant/turn"}:
            return await self.app(scope, receive, send)
        raw = (values or legacy or [str(self.default_ms)])[0]
        if (len(values + legacy) > 1 or not raw.isascii() or not raw.isdigit()
                or len(raw) > 6 or int(raw) > 600000 or (legacy and int(raw) < 100)):
            return await JSONResponse({"detail": "Invalid deadline"}, 400)(scope, receive, send)

        state = scope.setdefault("state", {})
        clock = state["turn_deadline"] = Deadline.start(int(raw))
        started = False

        async def reply(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                outcome = state.get("deadline_outcome")
                if outcome or message["status"] == 504:
                    outgoing = MutableHeaders(scope=message)
                    outgoing[OUTCOME_HEADER] = outcome or state.get("downstream_outcome") or clock.outcome
                    if message["status"] == 200:
                        message["status"] = 504
            await send(message)

        with deadline_scope(clock, state):
            try:
                await self.app(scope, receive, reply)
            except DeadlineExceeded as exc:
                if started:
                    raise
                await JSONResponse({"detail": "Deadline exceeded"}, 504,
                                   {OUTCOME_HEADER: exc.outcome})(scope, receive, send)
