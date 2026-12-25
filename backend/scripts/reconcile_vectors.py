from __future__ import annotations

import argparse
import asyncio
import json

from aegis_pa.config import Settings
from aegis_pa.db.engine import DatabaseManager
from aegis_pa.memory.vector_backend import create_vector_backend
from aegis_pa.memory.vector_sync import reconcile_orphans
from aegis_pa.tenancy import tenant_scope


async def main():
    parser = argparse.ArgumentParser(
        description="按用户双向核对 Milvus 与 PostgreSQL 的向量记录，默认仅统计。"
    )
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--user-id", required=True)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="删除已核实的孤立向量，并标记缺失或版本不符的向量等待 Worker 重建",
    )
    args = parser.parse_args()
    settings = Settings()
    if settings.aegis_vector_backend != "milvus" or not settings.database_url.startswith(
        "postgresql"
    ):
        parser.error("需要配置 PostgreSQL 和 Milvus")
    db = DatabaseManager(
        settings.database_url,
        enable_pgvector=False,
        enable_rls=settings.aegis_db_enable_rls,
        rls_role=settings.aegis_db_rls_role,
    )
    backend = create_vector_backend(settings, db)
    try:
        with tenant_scope(tenant_id=args.tenant_id, user_id=args.user_id):
            result = await reconcile_orphans(db, backend, apply=args.apply)
            print(json.dumps(result))
    finally:
        backend.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
