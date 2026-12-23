#!/usr/bin/env python3
"""面板容器 HEALTHCHECK：打 /health，2xx 才算健康。

为什么不用 curl：镜像里省掉 curl（每个包都要钱，标准库 urllib 够用）。
`/health` 在 DB 掉线时返回 503 → 这里跟着 unhealthy，正是想要的行为。
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request

PORT = os.environ.get("INSP_PORT", "3920")
URL = f"http://127.0.0.1:{PORT}/health"

try:
    with urllib.request.urlopen(URL, timeout=4) as resp:
        if 200 <= resp.status < 300:
            print(f"healthy: {resp.status}")
            sys.exit(0)
        print(f"unhealthy: HTTP {resp.status}")
        sys.exit(1)
except urllib.error.HTTPError as exc:
    print(f"unhealthy: HTTP {exc.code}")
    sys.exit(1)
except Exception as exc:  # noqa: BLE001 - 连不上就是不健康
    print(f"unhealthy: {type(exc).__name__}: {exc}")
    sys.exit(1)
