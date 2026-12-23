#!/usr/bin/env python3
"""worker 心跳：写 `/app/var/<name>_heartbeat.json`（沿用 tag_heartbeat.json 的字段形状）。

两种用法
--------
一次性（启动 / 退出时打点）：
    worker_heartbeat.py --path /app/var/tagger_heartbeat.json --status starting --detail "launch"
循环（worker 自己不写心跳的：whisper / bgm）：
    worker_heartbeat.py --path ... --status running --pid 123 --loop 30

为什么要有循环模式：healthcheck 查的是**文件 mtime**。worker 自己不写心跳时，
容器活着但心跳永远停在启动那一刻 → 15 分钟后必然 unhealthy。循环写保证
「进程活着 = mtime 新鲜」；worker 真死了，循环也停，mtime 自然变旧。

原子写（tmp + rename）：读方永远看不到半截 JSON。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def write(path: Path, status: str, detail: str, pid: int, worker: str, extra: dict | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": 1,
        "updated_at": _now_iso(),
        "pid": pid,
        "status": status,
        "detail": detail,
        "worker": worker,
        "image_flavor": os.environ.get("INSP_IMAGE_FLAVOR", ""),
    }
    if extra:
        payload.update(extra)
    tmp = path.with_suffix(path.suffix + ".tmp")
    # 心跳是尽力而为的观测面：卷不可写/被塞满时只打一行 WARN，绝不让它把 worker
    # 的退出码和日志搞脏（实测：uid 不匹配时会抛 PermissionError 的 traceback）。
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        print(
            f"[worker_heartbeat] WARN: 心跳写不进去 {path}: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="write worker heartbeat json")
    ap.add_argument("--path", required=True)
    ap.add_argument("--status", default="ok")
    ap.add_argument("--detail", default="")
    ap.add_argument("--pid", type=int, default=0)
    ap.add_argument("--worker", default="")
    ap.add_argument("--loop", type=float, default=0.0, help="每 N 秒重写一次（0 = 只写一次）")
    args = ap.parse_args()

    path = Path(args.path)
    worker = args.worker or path.name.replace("_heartbeat.json", "")

    if args.loop <= 0:
        write(path, args.status, args.detail, args.pid, worker)
        return 0

    try:
        while True:
            write(path, args.status, args.detail, args.pid, worker)
            if args.pid > 0 and not _pid_alive(args.pid):
                return 0
            time.sleep(args.loop)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
