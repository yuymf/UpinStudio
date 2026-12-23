#!/usr/bin/env python3
"""worker 容器 healthcheck：心跳文件「够新」且「状态不是明确失败」。

为什么查 mtime 而不是 `pgrep`：worker 可能活着但卡死（网络/模型挂住），进程在、
心跳不动才是真故障信号。反过来，worker 崩了但容器还在 restart backoff 时，
心跳自然变旧 → 也判 unhealthy。

退出码：0 = healthy；1 = unhealthy（stdout 打原因，docker inspect 里能看见）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

#: 明确失败的状态：即便文件刚刚写过也不算健康
FAILED_STATUSES = {
    "error",
    "missing_dependency",
    "missing_config",
    "missing_model",
    "missing_network",
    "systemd_unavailable",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", required=True)
    ap.add_argument("--max-age", type=int, default=900, help="心跳最长允许陈旧多少秒")
    args = ap.parse_args()

    path = Path(args.path)
    if not path.is_file():
        print(f"unhealthy: 心跳文件不存在 {path}")
        return 1

    age = time.time() - path.stat().st_mtime
    if age > args.max_age:
        print(f"unhealthy: 心跳已陈旧 {age:.0f}s > {args.max_age}s（{path}）")
        return 1

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"unhealthy: 心跳不可读/不是 JSON（{type(exc).__name__}）")
        return 1

    status = str(payload.get("status") or "")
    if status in FAILED_STATUSES:
        print(f"unhealthy: status={status} detail={payload.get('detail', '')}")
        return 1

    print(f"healthy: status={status or 'unknown'} age={age:.0f}s pid={payload.get('pid')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
