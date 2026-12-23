"""监管者（supervisor）三态开关 —— 面板对「谁来把任务跑起来」的唯一判断点。

为什么要有这个模块
------------------
自托管之前，面板默认这台机器上有 systemd：`systemd-run` 起 transient unit、`systemctl
is-active` 看状态、`systemctl stop` 取消任务。进了容器这三件事全都不成立，而散落在
`app.py` / `importer.py` / `tagging.py` 里的 77 处调用不可能各自判一次 —— 判 77 次就是
77 个口径，必然有一处漏判，表现为容器里某个按钮 500。

所以判断集中在这里，三态：

| 值 | 谁把任务跑起来 | 面板能做什么 |
|---|---|---|
| `systemd`（默认，生产） | 面板用 `systemd-run` 起 kicker，kicker 认领队列 | 全功能 |
| `queue` | 外部常驻 worker（容器）轮询 `batch_jobs` | 只入队，不 spawn |
| `none` | 没有人（本机不跑） | 只入队 + 明确错误码，能力表降级 |

**未知取值一律按 `systemd` 处理并打 warning**：拼错成 `INSP_SUPERVISOR=system` 时
静默变成「不跑」比「照旧跑」危险得多（用户会看到任务永远 pending 却没有任何报错）。

三条纪律
--------
1. **绝不抛异常**：这是观测/降级路径，不是业务路径。任何探测失败都退化成「未知」（None），
   由调用方决定怎么展示，绝不让 `/health` 或页面渲染因为 systemd 缺席而 500。
2. **未知 ≠ 已停**：`is_active=None` 表示「读不到」，不是「停了」。把两者混为一谈，
   面板会把「容器里没有 systemd」显示成「打标已暂停」，用户点「恢复」又什么都没发生。
3. **stop 请求用文件标志，不用信号**：容器里面板与 worker 是两个 PID namespace，
   `os.kill` 打不到对方；写一个带时间戳的 JSON 标志，worker 自己轮询收尾才是唯一可靠路径。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

#: 环境变量名（与 docs/self-host-env-and-auth.md 同源）
SUPERVISOR_ENV = "INSP_SUPERVISOR"

#: 三态合法值
MODE_SYSTEMD = "systemd"
MODE_QUEUE = "queue"
MODE_NONE = "none"
MODES = (MODE_SYSTEMD, MODE_QUEUE, MODE_NONE)

#: 缺省值 = 生产历史行为（面板用 systemd-run 起 worker）
DEFAULT_MODE = MODE_SYSTEMD

#: stop 请求标志的默认落点（`INSP_STOP_REQUEST_DIR` 可整体挪走，测试用临时目录）
STOP_REQUEST_DIR = Path(os.environ.get(
    "INSP_STOP_REQUEST_DIR", str(REPO_ROOT / "var" / "stop_requests")))

_WARNED: set[str] = set()


def stop_request_dir() -> Path:
    """当前生效的 stop 请求目录。**每次调用都读 env**。

    为什么不在 import 时定死：面板是长进程，改 env 要能立刻生效（测试也靠这个注入临时目录）。
    模块级 `STOP_REQUEST_DIR` 只作为缺省值保留。
    """
    raw = (os.environ.get("INSP_STOP_REQUEST_DIR") or "").strip()
    return Path(raw) if raw else STOP_REQUEST_DIR


def mode() -> str:
    """返回生效的监管者模式（`systemd` / `queue` / `none`）。

    非法值 → `systemd` + 一次 warning（见模块头：拼错时「照旧跑」比「静默不跑」安全）。
    """
    raw = (os.environ.get(SUPERVISOR_ENV) or "").strip().lower()
    if not raw:
        return DEFAULT_MODE
    if raw in MODES:
        return raw
    if raw not in _WARNED:
        _WARNED.add(raw)
        print(f"WARN: {SUPERVISOR_ENV}={raw!r} 不是合法值 {MODES}，按 {DEFAULT_MODE} 处理",
              flush=True)
    return DEFAULT_MODE


def reset_warning_cache() -> None:
    """测试用：清掉「已警告过」缓存，便于断言 warning 只打一次。"""
    _WARNED.clear()


def can_spawn() -> bool:
    """面板能不能自己拉起进程（systemd-run / Popen）。

    `queue` 与 `none` 都不行：前者由外部 worker 消费，后者本机根本不跑。
    """
    return mode() == MODE_SYSTEMD


def consumes_queue() -> bool:
    """本部署是否有人消费 `batch_jobs` 队列（决定 `ingest` 能力是否为 true）。"""
    return mode() != MODE_NONE


def describe() -> dict[str, Any]:
    """给 `/api/capabilities` 与回执用的小字典（可 JSON 序列化）。"""
    m = mode()
    return {
        "mode": m,
        "can_spawn": m == MODE_SYSTEMD,
        "consumes_queue": m != MODE_NONE,
    }


# --------------------------------------------------------------------------- #
# stop 请求标志（容器里唯一能跨 PID namespace 的「暂停」通道）
# --------------------------------------------------------------------------- #

def stop_request_path(key: str) -> Path:
    """`key` ∈ {tagger, whisper, bgm, …}；一个 key 一个文件，互不干扰。"""
    safe = "".join(ch for ch in str(key) if ch.isalnum() or ch in "-_") or "unknown"
    return stop_request_dir() / f"{safe}.json"


def request_stop(key: str, *, reason: str = "paused from panel") -> dict[str, Any]:
    """写 stop 请求标志。**幂等**：重复写只更新时间戳（不是错误）。

    返回写成功的标志内容；写失败（只读文件系统等）返回 `{"ok": False, ...}` 而不是抛异常
    —— 面板的「暂停」按钮不能因为目录不可写而 500。
    """
    path = stop_request_path(key)
    payload = {"key": key, "requested_at": time.time(), "reason": str(reason)[:200]}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "path": str(path)}
    return {"ok": True, "path": str(path), **payload}


def read_stop_request(key: str) -> dict[str, Any] | None:
    """读 stop 请求（不存在/损坏 → None，观测面不许自己炸）。"""
    try:
        data = json.loads(stop_request_path(key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def clear_stop_request(key: str) -> bool:
    """清掉标志（worker 收尾后自己调，或「恢复」时清）。返回是否真的删掉了文件。"""
    try:
        stop_request_path(key).unlink()
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# 心跳读数（面板唯一的「活着吗」依据）
# --------------------------------------------------------------------------- #

def heartbeat_age(path: Path) -> float | None:
    """心跳文件的年龄（秒）；不存在/读不到 → None。"""
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


def heartbeat_state(path: Path, *, stale_after: float = 600.0) -> str:
    """把心跳年龄压成三态：`active`（新鲜）/ `stale`（太旧）/ `unknown`（没有心跳）。

    `unknown` 与 `stale` 必须分开：刚部署还没跑过第一轮是 unknown，跑过然后死了才是 stale。
    """
    age = heartbeat_age(path)
    if age is None:
        return "unknown"
    return "active" if age <= stale_after else "stale"
