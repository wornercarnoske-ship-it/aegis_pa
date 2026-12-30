"""在隔离 SQLite 副本演练画像复核和词项切换。源库只读，副本不保留。"""

import argparse
import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from aegis_pa.db.engine import DatabaseManager
from aegis_pa.db.memory import Profile, Segment, Source, now, owner
from aegis_pa.memory.maintenance import preview_terms, review_profiles, switch_terms
from aegis_pa.tenancy import tenant_scope


async def example(manager):
    async with manager.session() as db:
        db.add(
            Profile(
                id="example",
                **owner(),
                fact_key="travel.room_pref",
                value="其他人的需求",
                context="default",
                origin="dreaming",
                status="active",
            )
        )
        db.add(
            Source(
                id="meeting",
                **owner(),
                category="note",
                external_id="meeting",
                revision=1,
                title="测试",
                project="",
                language="ja",
                started_at=now(),
                summary="",
                status="ready",
                next_page=1,
            )
        )
        db.add(
            Segment(
                id="sample",
                **owner(),
                source_id="meeting",
                revision=1,
                page=0,
                ordinal=0,
                start_ms=0,
                end_ms=1,
                content_hash="example",
                sealed="",
                excerpt="かな こんにちは",
                terms="",
            )
        )


async def rehearsal(source: Path | None):
    with TemporaryDirectory() as directory:
        path = Path(directory) / "preview.db"
        if source:
            uri = source.resolve(strict=True).as_uri() + "?mode=ro"
            with (
                closing(sqlite3.connect(uri, uri=True)) as original,
                closing(sqlite3.connect(path)) as copy,
            ):
                original.backup(copy)
        manager = DatabaseManager(f"sqlite+aiosqlite:///{path}")
        try:
            await manager.init_schema()
            if not source:
                await example(manager)
            before = await preview_terms(manager)
            return {
                "scope": "sqlite-copy" if source else "synthetic",
                "profile_preview": await review_profiles(manager),
                "rehearsal": await review_profiles(manager, apply=True),
                "remaining": await review_profiles(manager),
                "terms_preview": before.summary,
                "switch": await switch_terms(manager, before),
                "post_switch": (await preview_terms(manager)).summary,
                "rollback": await switch_terms(manager, before, rollback=True),
                "post_rollback": (await preview_terms(manager)).summary,
            }
        finally:
            await manager.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--sqlite-copy", type=Path)
    parser.add_argument("--tenant", default="default")
    parser.add_argument("--user", default="default")
    options = parser.parse_args()
    with tenant_scope(tenant_id=options.tenant, user_id=options.user):
        print(json.dumps(asyncio.run(rehearsal(options.sqlite_copy)), indent=2))
