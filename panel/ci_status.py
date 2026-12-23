"""CI 状态的可观测面 —— `/health` 的 `ci` 段（卡 t_08119859）。

为什么要有这一段：夜间的 `make ci` 跑在 systemd user timer 上，跑完没人盯就等于没跑。
失败信息只落在 `var/ci/` 里的话，得有人去开文件才知道红了 —— 而面板就挂在首页
siteMonitor 上，`/health` 是用户与监控唯一每天看的地方。于是把结果搬进 `/health`。

口径纪律（对齐 verification-before-ship）：
* **绝不为好看而伪造**：状态文件不存在就是 `never_run`，不写 `ok`；解析失败就是
  `unreadable` + 原因，不写默认值。观测面自己说谎比没有观测面更危险。
* **不抛异常**：读文件这种事在容器里可能遇到只读挂载、缺目录、半截 JSON。任何异常
  都降级成一个诚实的 `status`，绝不让 `/health` 因为 CI 观测面而 500。
* **单一真源**：数字只来自 CI runner 写的那一份 `last_run.json`。这里不重算、不
  二次兜底成另一套默认值（两处口径不一致是必然结果，见规则 14）。
* **新鲜度可见**：`stale=true` 表示已经超过一个夜间周期没有新结果 —— 用户看到的
  `ok` 可能是一周前的，必须显式区分「CI 绿」和「CI 没在跑」。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

#: 状态文件默认落点。CI runner 与这里必须共用一个口径，所以只允许通过
#: `INSP_CI_STATE` 覆盖（容器里挂 /app/var 时指同一处）。
DEFAULT_STATE_PATH = REPO_ROOT / "var" / "ci" / "last_run.json"

#: 契约字段：`/health` 的 ci 段永远带齐这四个键（值可以是 None）。
#: 下游监控（Homepage siteMonitor / 巡检脚本）可以无条件取用，不必判存在性。
REQUIRED_FIELDS = ("last_run_at", "status", "duration_s", "failed_step")

#: 夜间 timer 的节奏是每天一次；超过这个小时数没有新结果就判定观测面过期。
#: 留 6 小时余量，避免「凌晨 3 点跑、早上 9 点看」被误判为 stale。
STALE_AFTER_HOURS = 30.0

#: 状态取值闭集。runner 只会写这四个之一；不在表里的原样透传但标 unrecognized。
KNOWN_STATUSES = ("ok", "failed", "running", "cancelled")


def state_path() -> Path:
    raw = os.environ.get("INSP_CI_STATE", "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_STATE_PATH


def _as_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return round(float(value), 3)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> int | None:
    try:
        if value is None:
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_iso(raw: Any) -> _dt.datetime | None:
    """宽容解析 ISO 时间；带不带时区都能读，读不出就返回 None（绝不猜）。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        stamp = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=_dt.timezone.utc)
    return stamp


def load_state(path: Path | None = None) -> tuple[dict[str, Any] | None, str]:
    """读状态文件。返回 (state 或 None, reason)。

    reason ∈ {"", "no_state_file", "not_a_file", "unreadable", "corrupt_json",
              "not_an_object"} —— 交给调用方原样暴露，方便一眼看出是「没跑过」还是
      「跑过但文件坏了」。
    """
    p = path or state_path()
    try:
        if not p.exists():
            return None, "no_state_file"
        if not p.is_file():
            return None, "not_a_file"
        blob = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None, "unreadable"
    except json.JSONDecodeError:
        return None, "corrupt_json"
    if not isinstance(blob, dict):
        return None, "not_an_object"
    return blob, ""


def payload(path: Path | None = None, now: _dt.datetime | None = None) -> dict[str, Any]:
    """组装 `/health` 的 `ci` 段。纯函数：只读文件，不碰库、不起进程。"""
    moment = now or _dt.datetime.now(_dt.timezone.utc)
    state, reason = load_state(path)
    if state is None:
        # 诚实降级：没有状态文件 ≠ CI 通过。
        out: dict[str, Any] = {
            "last_run_at": None,
            "status": "unreadable" if reason not in ("no_state_file", "not_a_file") else "never_run",
            "duration_s": None,
            "failed_step": None,
            "reason": reason,
            "state_file": str(path or state_path()),
            "stale": True,
        }
        return out

    last_run_at = state.get("last_run_at")
    stamp = _parse_iso(last_run_at)
    age_hours = round((moment - stamp).total_seconds() / 3600.0, 2) if stamp else None
    status = state.get("status")
    payload_out: dict[str, Any] = {
        "last_run_at": last_run_at,
        "status": status if status in KNOWN_STATUSES else f"unrecognized:{status}",
        "duration_s": _as_float(state.get("duration_s")),
        "failed_step": state.get("failed_step"),
        "profile": state.get("profile"),
        "run_id": state.get("run_id"),
        # 被测 commit 的 sha：红灯必须能归因（chief 2026-10-30 追加的硬要求）。
        # 跑在 HEAD 快照上，所以这个 sha 就是那晚唯一被验的代码内容。
        "commit": state.get("commit"),
        "commit_short": (str(state.get("commit") or "")[:7] or None),
        "steps_total": _as_int(state.get("steps_total")),
        "steps_done": _as_int(state.get("steps_done")),
        "log": state.get("log"),
        "age_hours": age_hours,
        # stale 只在「已经跑完」的前提下有意义：正在跑的那次当然没有新结果。
        "stale": bool(age_hours is not None and age_hours > STALE_AFTER_HOURS
                       and status != "running"),
    }
    counts = state.get("pytest")
    if isinstance(counts, dict):
        payload_out["pytest"] = {
            "passed": _as_int(counts.get("passed")),
            "failed": _as_int(counts.get("failed")),
            "errors": _as_int(counts.get("errors")),
            "skipped": _as_int(counts.get("skipped")),
            "baseline": _as_int(counts.get("baseline")),
        }
    if reason:
        payload_out["note"] = reason
    return payload_out


def error_payload(reason: str, path: Path | None = None) -> dict[str, Any]:
    """观测面自己出异常时的降级载荷。

    契约字段（`REQUIRED_FIELDS`）一个都不许少，值一律 None —— 少了字段下游取用就会
    KeyError；编一个「看起来正常」的 status 就是在说谎。
    """
    return {
        "last_run_at": None,
        "status": "unreadable",
        "duration_s": None,
        "failed_step": None,
        "reason": reason,
        "state_file": str(path or state_path()),
        "stale": True,
    }


def summary_line(data: dict[str, Any] | None = None) -> str:
    """给日志/CI 结尾用的一行人读摘要（不用于 API）。"""
    d = data if data is not None else payload()
    step = d.get("failed_step")
    tail = f" failed_step={step}" if step else ""
    return (f"ci={d.get('status')} at={d.get('last_run_at')} "
            f"duration_s={d.get('duration_s')} stale={d.get('stale')}{tail}")
