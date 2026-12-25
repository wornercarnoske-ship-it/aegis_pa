from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.parse import urlsplit

import httpx


def main():
    parser = argparse.ArgumentParser(
        description="按用户身份导入 Orch 授权会话。重试可重放同一版本。"
    )
    parser.add_argument("--url", required=True)
    args = parser.parse_args()
    url = urlsplit(args.url)
    if (
        not url.hostname
        or url.username
        or url.query
        or url.fragment
        or not (
            url.scheme == "https"
            or (url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1"))
        )
    ):
        parser.error("Expected HTTPS or loopback")
    with httpx.Client(
        base_url=args.url.rstrip("/") + "/api/memory/",
        timeout=45,
        trust_env=False,
        headers={"Authorization": "Bearer " + os.environ["AEGIS_IMPORT_TOKEN"]},
    ) as client:
        while raw := sys.stdin.buffer.readline(262145):
            if len(raw) > 262144:
                raise ValueError("输入超过页面字节上限")
            obj = json.loads(raw)
            r = client.post("sources/import", json=obj)
            r.raise_for_status()
            result = r.json()
            print(
                json.dumps(
                    {
                        "id": result["id"],
                        "next_page": result["next_page"],
                        "status": result["status"],
                    }
                )
            )


if __name__ == "__main__":
    main()
