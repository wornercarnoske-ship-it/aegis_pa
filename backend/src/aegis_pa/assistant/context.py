from __future__ import annotations

import asyncio
import json
import time
import uuid

from aegis_pa.db.models import SessionNodeRecord
from aegis_pa.intent import extract_public_entities
from aegis_pa.intent import is_public_question as public_request
from aegis_pa.intent.entities import changes_location
from aegis_pa.security.vault import CredentialVaultError
from aegis_pa.tenancy import get_tenant_context

WINDOW_SECONDS = 600


def project(nodes: list[dict], now: float) -> dict:
    """Join by the initiating node, never by the arrival order of replies."""
    turns = {}
    for n in nodes:
        meta = n.get("meta") or {}
        if n.get("provenance") == "owner_direct" and meta.get("voice_turn"):
            if not 0 <= now - meta["received"] < WINDOW_SECONDS:
                continue
            turns[n["id"]] = {
                "question": n["content"] if meta["public"] else "",
                "answer": "",
                "interrupted": True,
                "pending_reply": True,
                "unclassified": bool((n.get("details") or {}).get("pending_classification")),
                "public": meta["public"],
                "owner_public": meta["public"],
                "entities": meta["entities"],
                "location_changed": meta["location_changed"]
                if "location_changed" in meta
                else changes_location(n["content"]),
                "turn_id": meta["voice_turn"],
                "received": meta["received"],
                "route": "",
                "details": {},
            }
        elif meta.get("voice_reply") in turns:
            turn = turns[meta["voice_reply"]]
            details = n.get("details") or {}
            pending = details.get("pending", {})
            if (
                meta["route"] == "hotel"
                and turn["public"]
                and meta["public"]
                and not meta["interrupted"]
            ):
                # The owner ceiling was parsed before lookup. Never learn a new
                # budget from the amount shown in a tool result or an answer.
                ceiling = details.get("owner_limit_cny")
                if type(ceiling) in (int, float) and 0 < ceiling <= 99999:
                    pending = {
                        "kind": "hotel",
                        "city": details.get("city"),
                        "max_price_cny": ceiling,
                    }
            if meta["route"] == "task_control":
                # A task selector is private control state, never public QA history.
                turn["question"] = ""
                pending = {}
                clarification = details.get("task_clarification")
                if clarification and not meta["interrupted"]:
                    pending = {
                        "kind": "task_clarification",
                        "task_clarification": clarification,
                    }
            if details.get("private_context") or details.get("private_memory"):
                turn["owner_public"] = False
                turn["question"] = ""
                turn["entities"] = {}
            turn.update(
                answer=n["content"] if meta["public"] and turn["public"] else "",
                interrupted=meta["interrupted"],
                pending_reply=False,
                public=turn["public"] and meta["public"],
                route=meta["route"],
                details={"pending": pending},
            )
            # Keep a task reference on the branch, outside of QA history. A
            # fast task may have left the active list by the next utterance.
            if (
                not meta["interrupted"]
                and meta["route"] in {"background", "mixed", "task_control"}
                and details.get("task_session_id")
            ):
                turn["task_session_id"] = details["task_session_id"]
    for turn in turns.values():
        if turn["pending_reply"] and turn.get("unclassified"):
            turn.update(question="", entities={}, public=False, owner_public=False)
    return {"turns": list(turns.values())[-5:]}


def view(snapshot: dict, now: float) -> dict:
    turns = [t for t in snapshot["turns"] if 0 <= now - t["received"] < WINDOW_SECONDS]
    history, entities, pending = [], {}, {}
    for turn in turns:
        question = turn["question"]
        current = turn["details"].get("pending", {})
        if current or pending.get("kind") not in {"memory", "memory_choice"}:
            pending = current
        if turn["route"] == "task_control":
            # Control messages are not a new topic. Never expose the title or outcome to QA.
            continue
        if turn.get("owner_public") and turn["route"] in ("background", "mixed"):
            if turn["location_changed"]:
                entities = turn["entities"]
            continue
        if not turn["public"]:
            # Don't resolve "那里" against an earlier public topic across a private turn.
            history, entities = [], {}
            continue
        if turn["location_changed"]:
            # A place in translated source material is not a travel destination.
            entities = {} if turn["route"] == "translation" else turn["entities"]
        answer = turn["answer"]
        if answer and not public_request(answer):
            answer = ""
        history.append(
            {
                "question": question,
                "answer": answer,
                "interrupted": turn["interrupted"] or not answer,
                "turn_id": turn["turn_id"],
                "route": turn["route"],
            }
        )
    return {"recent_turns": history, "entities": entities, "pending": pending}


class WorkingContext:
    """The active branch is authoritative. Cache entries belong to a single immutable head."""

    def __init__(self, state, main_id: str, turn_id: str):
        self.state = state
        self.tree = state.tree_store
        self.ctx = get_tenant_context()
        self.sid = main_id
        self.turn_id = turn_id
        self.node = None
        self.before = None
        self.snapshot = None
        self.text = ""
        self.public = False
        self.accepted_task = None
        self.submission_receipt = {}
        self.control_receipt = {}
        self.model_override = None

    def _key(self, head: str) -> str:
        return f"voice:v6:{self.ctx.namespace}:{self.sid}:{head}"

    async def _cache(self, head: str, snapshot: dict):
        key = self._key(head)
        await self.state.redis_cp.cache_set(
            key, self.state.vault.encrypt_json(key, snapshot), ttl_seconds=WINDOW_SECONDS
        )

    async def _snapshot(self, head: str | None):
        if not head:
            return {"turns": []}
        key = self._key(head)
        if cached := await self.state.redis_cp.cache_get(key):
            try:
                return self.state.vault.decrypt_json(key, cached)
            except CredentialVaultError:
                pass
        nodes = await self.tree.get_recent_branch(self.sid, head_id=head, limit=40)
        snapshot = project(nodes, time.time())
        await self._cache(head, snapshot)
        return snapshot

    async def _append(self, role: str, text: str, meta: dict, details=None):
        # Only hold the lock for the append. Neither generation nor a worker holds it.
        async with (
            self.state.redis_cp.lane_lock(self.sid, acquire_timeout=1),
            self.state.db.session() as db,
        ):
            session = await self.tree.lock_session(db, self.sid)
            if session is None:
                raise KeyError("Unknown owner")
            node = SessionNodeRecord(
                id="node_" + uuid.uuid4().hex[:12],
                tenant_id=self.ctx.tenant_id,
                user_id=self.ctx.user_id,
                session_id=self.sid,
                parent_id=session.active_head_id,
                node_type=role,
                role=role,
                content=text,
                provenance="owner_direct"
                if role == "user"
                else ("orchestrator" if meta["public"] else "private_derived"),
                meta_json=json.dumps(meta, ensure_ascii=False),
                details_json=json.dumps(details, ensure_ascii=False) if details else None,
            )
            if (
                role == "assistant"
                and self.node
                and (self.node.get("details") or {}).get("pending_classification")
            ):
                owner_node = await db.get(SessionNodeRecord, self.node["id"])
                if owner_node and owner_node.session_id == self.sid:
                    hidden = bool(meta["interrupted"] or (details or {}).get("private_memory"))
                    owner_node.details_json = json.dumps({"private_memory": hidden})
                    self.node["details"] = {"private_memory": hidden}
            await self.tree.persist_node(db, node)
            await db.flush()
            return self.tree._node_dict(node)

    async def begin(self, text: str, *, private=False, timezone=None) -> dict:
        self.text = text
        direct = getattr(getattr(self.state, "journal", None), "direct", False)
        self.public = not private and public_request(text)
        self.node = await self._append(
            "user",
            text,
            {
                "voice_turn": self.turn_id,
                "timezone": timezone,
                "public": self.public,
                "received": time.time(),
                "entities": extract_public_entities(text) if self.public else {},
                "location_changed": self.public and changes_location(text),
            },
            {"private_memory": True, "pending_classification": not private} if direct else None,
        )
        self.before = await self._snapshot(self.node["parent_id"])
        self.snapshot = {
            "turns": (self.before["turns"] + project([self.node], time.time())["turns"])[-5:]
        }
        await self._cache(self.node["id"], self.snapshot)
        # A concurrent cancellation may still be persisting a partial answer.
        if self.before["turns"] and self.before["turns"][-1]["pending_reply"]:
            previous = self.before["turns"][-1]
            until = time.monotonic() + 0.35
            while time.monotonic() < until and time.time() - previous["received"] < 60:
                await asyncio.sleep(0.04)
                latest = await self.tree.get_session(self.sid)
                if latest and latest["active_head_id"] != self.node["id"]:
                    snap = await self._snapshot(latest["active_head_id"])
                    found = next(
                        (t for t in snap["turns"] if t["turn_id"] == previous["turn_id"]), None
                    )
                    if found and not found["pending_reply"]:
                        self.before["turns"][-1] = found
                        break
        return view(self.before, time.time())

    async def finish(self, text, route, *, public=False, interrupted=False, details=None):
        if not self.node:
            return
        reply = await self._append(
            "assistant",
            text,
            {
                "voice_reply": self.node["id"],
                "voice_turn_id": self.turn_id,
                "route": route,
                "public": public and self.public,
                "interrupted": interrupted,
            },
            details,
        )
        if self.before is not None and reply["parent_id"] == self.node["id"]:
            last = project([self.node, reply], time.time())["turns"]
            await self._cache(reply["id"], {"turns": (self.before["turns"] + last)[-5:]})
