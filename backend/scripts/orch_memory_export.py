from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC
from typing import AsyncIterator

from sqlalchemy import select, tuple_


def iso(dt):
    return (
        dt.replace(tzinfo=UTC).isoformat()
        if dt is not None and not dt.tzinfo
        else dt.isoformat()
        if dt
        else None
    )


async def export_pages(
    db,
    consumer_id: str,
    category: str,
    session_id: str,
    revision: int,
    title: str,
    project: str,
    language: str,
    catalog: bool = False,
) -> AsyncIterator[dict]:
    # Run inside the source's trusted read-only export context. Use the original encrypted ORM.
    from app.meeting_flow.models import MeetingFlowArtifact as A
    from app.session_flow.models import AiSession as S
    from app.session_flow.models import AiSessionTimeline as T

    if not consumer_id or consumer_id.lower() in ("unknown", "none", "null"):
        raise ValueError("A verified owner is required")
    scope = (S.category == category, S.session_id == session_id, S.consumer_id == consumer_id)
    source = await db.scalar(select(S).where(*scope))
    if source is None:
        raise PermissionError("Unknown session or owner")
    summary = ""
    if category == "meeting_copilot":
        summary = (
            await db.scalar(
                select(A.summary_content).where(
                    A.meeting_id == session_id,
                    A.status == "COMPLETED",
                    A.output_language == language,
                )
            )
            or ""
        )
    meta = dict(
        category=category,
        session_id=session_id,
        revision=revision,
        title=title,
        project=project,
        language=source.input_language,
        started_at=iso(source.meeting_started_at or source.create_time),
        ended_at=iso(source.meeting_ended_at),
        summary=summary[:2200],
    )
    if catalog:
        yield {**meta, "page": 0, "items": [], "final": False}
        return
    cursor = None
    pending = []
    page = 0
    used = 0
    order = (T.start_ms, T.end_ms, T.utterance_index, T.id)
    while True:
        stmt = (
            select(
                T.id, T.start_ms, T.end_ms, T.utterance_index, T.utterance_key, T.text, T.speaker
            )
            .join(S, (S.category == T.category) & (S.session_id == T.session_id))
            .where(*scope)
        )
        if cursor:
            stmt = stmt.where(tuple_(*order) > cursor)
        rows = (await db.execute(stmt.order_by(*order).limit(128))).all()
        if not rows:
            break
        for r in rows:
            cursor = (r.start_ms, r.end_ms, r.utterance_index, r.id)
            if not r.text.strip():
                continue
            item = dict(
                row_id=r.id,
                start_ms=r.start_ms,
                end_ms=r.end_ms,
                utterance_key=r.utterance_key,
                utterance_index=r.utterance_index,
                speaker=r.speaker or "",
                text=r.text,
            )
            size = len(json.dumps(item, ensure_ascii=False).encode())
            if len(item["text"]) > 12000 or size > 230000:
                raise ValueError("Phrase exceeds ingestion budget")
            if pending and (len(pending) >= 128 or used + size > 230000):
                yield {**meta, "page": page, "items": pending, "final": False}
                pending = []
                used = 0
                page += 1
            used += size
            pending.append(item)
    yield {
        **meta,
        "page": page,
        "items": pending,
        "final": bool(pending) and source.status == "ENDED",
    }


async def main():
    parser = argparse.ArgumentParser(description="从只读 Orch 环境分页导出已授权的单个会话")
    parser.add_argument("--owner", required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument(
        "--category",
        choices=("meeting_copilot", "voice_assistant", "translation"),
        default="meeting_copilot",
    )
    parser.add_argument("--revision", required=True, type=int)
    parser.add_argument("--title", required=True)
    parser.add_argument("--project", default="")
    parser.add_argument("--language", default="zh-CN")
    parser.add_argument("--catalog", action="store_true")
    args = parser.parse_args()
    if sys.stdout.isatty():
        parser.error("Use an authenticated consumer pipe, not a terminal")
    from app.infra.database import close_db, get_db_context

    try:
        async with get_db_context() as db:
            async for p in export_pages(
                db,
                args.owner,
                args.category,
                args.session,
                args.revision,
                args.title,
                args.project,
                args.language,
                args.catalog,
            ):
                print(json.dumps({"owner": args.owner, "page": p}, ensure_ascii=False), flush=True)
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
