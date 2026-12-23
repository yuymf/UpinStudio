#!/usr/bin/env python3
"""等数据库就绪：优先 `pg_isready`（镜像里装了就用），否则用 psycopg 连接轮询。

为什么不用 `sleep 10`：猜出来的时间要么白等、要么不够；容器重启/慢盘时必然踩。
为什么默认走 psycopg：本镜像刻意不装 `postgresql-client`（它会拖进 perl + libicu
约 70MB），而 psycopg 本来就在依赖里，判据还更强 —— 能连上就说明
「网络通 + 鉴权对 + 库存在」，而 `pg_isready` 只看服务器是否接受连接。
装了 client 的部署（自定义镜像/宿主调试）会自动走 pg_isready 分支，行为不变。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

TIMEOUT = int(os.environ.get("INSP_DB_WAIT_SEC", "180"))
PGHOST = os.environ.get("PGHOST", "db")
PGPORT = os.environ.get("PGPORT", "5432")
PGUSER = os.environ.get("PGUSER", "inspiration")
PGDATABASE = os.environ.get("PGDATABASE", "inspiration")


def dsn() -> str:
    sys.path.insert(0, "/app")
    from panel import config  # noqa: PLC0415

    return config.database_url()


def try_pg_isready() -> bool:
    proc = subprocess.run(
        ["pg_isready", "-h", PGHOST, "-p", PGPORT, "-U", PGUSER, "-d", PGDATABASE, "-q"],
        capture_output=True,
        timeout=10,
    )
    return proc.returncode == 0


def try_psycopg(dsn_str: str) -> bool:
    import psycopg  # noqa: PLC0415

    try:
        with psycopg.connect(dsn_str, connect_timeout=3):
            return True
    except Exception:  # noqa: BLE001 - 连接期任何异常都当「还没好」
        return False


def main() -> None:
    dsn_str = dsn()
    use_pg_isready = shutil.which("pg_isready") is not None
    probe = "pg_isready" if use_pg_isready else "psycopg"
    print(
        f"[wait_db] 等 {PGHOST}:{PGPORT}/{PGDATABASE}（探测方式 {probe}，最多 {TIMEOUT}s）",
        flush=True,
    )

    deadline = time.time() + TIMEOUT
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        ok = try_pg_isready() if use_pg_isready else try_psycopg(dsn_str)
        if ok:
            print(f"[wait_db] 就绪（第 {attempt} 次探测）", flush=True)
            return
        if attempt % 10 == 0:
            print(f"[wait_db] 还没就绪，已等 {attempt}s…", flush=True)
        time.sleep(1)

    sys.exit(f"FATAL: 数据库 {TIMEOUT}s 内未就绪（{probe}）。检查 db 容器 healthcheck 与 DATABASE_URL。")


if __name__ == "__main__":
    main()
