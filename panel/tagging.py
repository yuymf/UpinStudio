"""打标状态的可观测面 —— 面板 `/health` 与 `/api/stats` 的 `tagging` 块。

为什么要单独一个模块（t_5598f6c1）
-----------------------------------
`/health` 的价值是「一眼看出活着还是死了」。打标改成 timer 唤醒之后，
「服务在跑」和「活干成了」是两件事：

  * timer active 但每分钟都在 `skipped_locked`（上一轮没退出）→ 看起来绿，实际零进展；
  * timer inactive 但心跳很新 → 刚被手工停掉，是正常停机不是故障；
  * 进程死了而 timer 还在 → `last_success_at` 会一直停在老时间戳，这才是真故障。

所以 `tagging` 块必须同时给三个维度：**心跳内容**（最近一轮干了什么）、
**心跳年龄**（多久没动）、**timer 状态**（守护还在不在）。

三条实现纪律
------------
1. **不查库算进度**。`coverage_pct` / `tagged` / `total` 全部来自心跳文件 ——
   打标进程自己每批写一次。面板每被 Homepage 探一次就去 `count(*) FROM shots`（10 万行）
   会把只读连接池和打标的 UPDATE 顶在一起。这是卡片明确要求，也是本模块只读文件的理由。
2. **读不到就是「未开始」，不是 500**。心跳文件不存在（刚部署）、半写（正在替换）、
   字段缺失（旧版格式）一律降级成 `None` 并让 `stale=True`，绝不让观测面自己变成故障源。
3. **timer 状态用 `systemctl --user is-active`，失败当「未知」**。测试环境 / 容器里没有
   systemd，此时 `timer_active=None` 而不是 `False` —— 「不知道」和「停了」不能混。

自托管（卡 t_113f2dfb）之后多一条纪律：
4. **`INSP_SUPERVISOR=none` 时本模块一次 systemd 都不碰**。
   - 状态：只读心跳文件 + lock pid，`timer_active=None`；
   - 启动：返回 `supervisor_unavailable`（打日志，不抛）；
   - 停止：写 `var/stop_requests/tagger.json` 标志（worker 自己轮询收尾），
     不 `systemctl stop`、不 `os.kill`（容器里 PID namespace 不同，信号打不到）。
   `systemd`（默认）/`queue` 两种模式的行为与历史完全一致 —— 生产不设这个 env 时零变化。
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from . import config, supervisor  # noqa: E402  （只依赖 stdlib + os.environ，无循环导入）

#: 单例锁默认路径（仓内 var/，与心跳文件同口径）
LOCK_PATH = Path(os.environ.get("INSP_TAG_LOCK",
                                REPO_ROOT / "var" / "tag.lock"))

#: 心跳文件默认位置（与 `scripts/tag_runtime.HEARTBEAT_PATH` 同一处，可用环境变量重定向供测试）
HEARTBEAT_PATH = Path(os.environ.get("INSP_TAG_HEARTBEAT",
                                     REPO_ROOT / "var" / "tag_heartbeat.json"))

#: timer 单元名（`scripts/systemd/inspiration-tag.timer`）
TIMER_UNIT = os.environ.get("INSP_TAG_TIMER_UNIT", "inspiration-tag.timer")

#: 超过这个秒数没刷新 → 判定「卡住了」（卡片要求 10 分钟）
STALE_AFTER_SEC = 600

_TIMER_STATUS: dict[str, Any] = {"last_action": None, "error": None}

#: stop 请求标志的 key（`var/stop_requests/tagger.json`）
STOP_REQUEST_KEY = "tagger"


def _systemd_allowed() -> bool:
    """本部署能不能碰 systemd。**所有 systemd 调用点的唯一闸门**。

    `INSP_SUPERVISOR=systemd`（默认）→ True；`queue` / `none` → False。
    容器里没有 dbus/systemd，任何一个漏判的调用点都会变成一次 500 或一次 FileNotFoundError，
    所以除了各入口显式判断，`_systemctl()` 里还有一道兜底（见下）。
    """
    return supervisor.mode() == supervisor.MODE_SYSTEMD


def start_timer(unit: str = TIMER_UNIT, *, timeout: float = 5.0) -> bool:
    """通过 systemctl --user start <TIMER_UNIT> 控制打标 timer。若不可用则优雅降级。"""
    if not _systemd_allowed():
        _TIMER_STATUS.update({"last_action": "start",
                              "error": f"supervisor={supervisor.mode()}"})
        return False
    try:
        res = subprocess.run(["systemctl", "--user", "start", unit],
                             capture_output=True, text=True, timeout=timeout)
        if res.returncode == 0:
            _TIMER_STATUS.update({"last_action": "start", "error": None})
            return True
        err = (res.stderr or "").strip() or f"exit {res.returncode}"
        _TIMER_STATUS.update({"last_action": "start", "error": err})
        try:
            start_tagger()
        except Exception:
            pass
        return False
    except (OSError, subprocess.SubprocessError) as exc:
        _TIMER_STATUS.update({"last_action": "start", "error": str(exc)})
        try:
            start_tagger()
        except Exception:
            pass
        return False


def stop_timer(unit: str = TIMER_UNIT, *, timeout: float = 5.0) -> bool:
    """通过 systemctl --user stop <TIMER_UNIT> 控制打标 timer。若不可用则优雅降级。"""
    if not _systemd_allowed():
        # 非 systemd 部署：停 = 写 stop 请求标志（worker 自己轮询收尾），不碰 systemd
        res = supervisor.request_stop(STOP_REQUEST_KEY, reason="stop_timer")
        _TIMER_STATUS.update({"last_action": "stop", "error": None if res.get("ok") else res.get("error")})
        return bool(res.get("ok"))
    try:
        res = subprocess.run(["systemctl", "--user", "stop", unit],
                             capture_output=True, text=True, timeout=timeout)
        if res.returncode == 0:
            _TIMER_STATUS.update({"last_action": "stop", "error": None})
            return True
        err = (res.stderr or "").strip() or f"exit {res.returncode}"
        _TIMER_STATUS.update({"last_action": "stop", "error": err})
        try:
            stop_tagger()
        except Exception:
            pass
        return False
    except (OSError, subprocess.SubprocessError) as exc:
        _TIMER_STATUS.update({"last_action": "stop", "error": str(exc)})
        try:
            stop_tagger()
        except Exception:
            pass
        return False


def _read_json(path: Path) -> dict[str, Any] | None:
    """读 JSON；任何异常都返回 None（观测面不许自己炸）。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def timer_active(unit: str = TIMER_UNIT, *, timeout: float = 3.0) -> bool | None:
    """timer 是否 active。`systemctl` 不可用 / 超时 → `None`（未知，不是 False）。

    非 systemd 部署（`INSP_SUPERVISOR=queue|none`）→ 恒 `None`：
    没有 timer 这个对象，硬报 `False` 会让面板显示「打标已暂停」（用户点恢复又无事发生）。
    """
    if not _systemd_allowed():
        return None
    try:
        res = subprocess.run(["systemctl", "--user", "is-active", unit],
                             capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    state = (res.stdout or "").strip()
    if state == "active":
        return True
    if state in {"inactive", "failed", "activating", "deactivating"}:
        return False
    # `unknown` / 空（单元不存在）→ 未知
    return None


def heartbeat_age_sec(path: Path = HEARTBEAT_PATH) -> float | None:
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


#: 打标守护的 transient unit 名（systemd-run 起，独立 cgroup）
TAGGER_UNIT = os.environ.get("INSP_TAG_UNIT", "inspiration-tagger")

#: 打标引擎脚本名。grid_tagger_v3 是生产引擎（宫格拼图，字段与 v2 完全一致）；
#: backfill_v2 保留为单图回退引擎。两者都算「打标进程」。
TAGGER_MARKERS = ("grid_tagger_v3", "backfill_v2")

#: 可注入的 `shutil.which`（测试里替换掉，避免依赖宿主是否装了 systemd）
_which = shutil.which


def _systemctl(argv: list[str], *, timeout: float = 10.0) -> subprocess.CompletedProcess:
    """执行一条 systemctl 命令。**唯一的 systemctl 出口**，测试靠替换它注入假实现。

    兜底闸门：非 systemd 部署（`queue`/`none`）直接返回「命令不存在」的假结果
    （rc=127），绝不真的去 subprocess。各入口已有显式判断，这一道是防「将来新增调用点
    忘了判」——漏判的后果是容器里每次 /health 抛 FileNotFoundError。
    """
    if not _systemd_allowed():
        return subprocess.CompletedProcess(
            args=argv, returncode=127, stdout="",
            stderr=f"systemctl disabled (INSP_SUPERVISOR={supervisor.mode()})")
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def _tagger_state_from_heartbeat() -> dict[str, Any]:
    """非 systemd 部署下用「心跳 + lock pid」代替 `systemctl show`。

    三态口径与 systemd 侧保持一致：`active`（心跳新鲜）/ `inactive`（心跳存在但超时）/
    `unknown`（没有心跳文件 = 从没跑过，不是「停了」）。
    """
    state = supervisor.heartbeat_state(HEARTBEAT_PATH, stale_after=STALE_AFTER_SEC)
    pid = get_running_tagger_pid()
    active_state = {"active": "active", "stale": "inactive"}.get(state, "unknown")
    return {
        "active_state": active_state,
        "sub_state": f"heartbeat-{state}",
        "main_pid": int(pid or 0),
        "source": "heartbeat",
        "heartbeat_age_sec": supervisor.heartbeat_age(HEARTBEAT_PATH),
    }


def tagger_unit_state(unit: str = TAGGER_UNIT, *, timeout: float = 5.0) -> dict[str, Any]:
    """回读 unit 真实状态：`active_state` / `sub_state` / `main_pid`。

    为什么必须回读：`systemctl start` 对处于 `deactivating` 的 unit 会返回 0
    却什么都不做（stop job 还在排队）。命令退出码只代表「命令被接受」，
    不代表「服务起来了」——判成功只能看这里读到的 `ActiveState`。

    读不到时返回 `unknown`（未知 ≠ 已停），绝不伪造 `inactive`。

    非 systemd 部署（`queue`/`none`）：没有 unit 可查，改用**心跳文件 + lock pid**
    （`source="heartbeat"`）。心跳新鲜 → `active`；有心跳文件但太旧 → `inactive`；
    连文件都没有 → `unknown`（刚部署，不是「停了」）。
    """
    if not _systemd_allowed():
        return _tagger_state_from_heartbeat()
    try:
        res = _systemctl(
            ["systemctl", "--user", "show", "-p", "ActiveState",
             "-p", "SubState", "-p", "MainPID", unit],
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return {"active_state": "unknown", "sub_state": "unknown", "main_pid": 0}
    if res.returncode != 0:
        return {"active_state": "unknown", "sub_state": "unknown", "main_pid": 0}

    fields: dict[str, str] = {}
    for line in (res.stdout or "").splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            fields[key.strip()] = value.strip()
    pid_raw = fields.get("MainPID", "") or "0"
    return {
        "active_state": fields.get("ActiveState") or "unknown",
        "sub_state": fields.get("SubState") or "unknown",
        "main_pid": int(pid_raw) if pid_raw.isdigit() else 0,
    }


#: start 的回读上限（秒）。pause 后 `deactivating` 要跑完当前批次，实测约 60s，
#: 留一倍余量到 120s；可用环境变量覆盖（测试压到毫秒级）。
START_WAIT_TIMEOUT = float(os.environ.get("INSP_TAG_START_TIMEOUT", "120"))

#: stop 的回读上限（秒）。stop 只等「不再是 active」，进入 deactivating 就算成功（报 stopping），
#: 所以这个上限很短——不能把 Web 请求挂在当前批次的收尾上。
STOP_WAIT_TIMEOUT = float(os.environ.get("INSP_TAG_STOP_TIMEOUT", "30"))

#: 回读轮询间隔（秒）
POLL_INTERVAL = float(os.environ.get("INSP_TAG_POLL_INTERVAL", "1.0"))

#: 总预算内最多补发几次 start。systemd 对 `deactivating` 的 unit 发的 start 会被排队的
#: stop job 吃掉，收敛到 failed 后必须补一次；3 次足够覆盖「stop job 收尾 + 补发」两轮。
MAX_START_ATTEMPTS = 3

#: `systemctl start/stop` 的提交窗口（秒）。**必须短**：这两个动词对本 unit 是同步阻塞的
#: ——stop 要等当前批次落库（TimeoutStopSec=180），start 在 deactivating 时会排队等
#: stop job 完成。把 timeout 设成 15s 会让 Web 请求白等并抛 TimeoutExpired；
#: 设成 5s 后超时只代表「命令还在跑、job 已提交」，判据交给回读。
SYSTEMCTL_SUBMIT_TIMEOUT = 5.0


def _submit_systemctl(
    run: Callable[..., Any],
    argv: list[str],
    *,
    timeout: float = SYSTEMCTL_SUBMIT_TIMEOUT,
) -> tuple[bool, str]:
    """提交一条 systemctl 命令，返回 `(是否被接受, 错误文本)`。

    **超时不算失败**：`systemctl start/stop` 对本 unit 是同步阻塞的（见上面常量注释）。
    `TimeoutExpired` 只说明「命令还在 systemd 侧执行」，job 已经提交；服务到底起没起
    一律由 `probe` 回读决定 —— 这正是本卡要修的那类「命令成功 ≠ 服务生效」。
    """
    try:
        res = run(argv, timeout=timeout)
    except subprocess.TimeoutExpired:
        return True, ""
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    rc = getattr(res, "returncode", 0)
    if rc != 0:
        err = (getattr(res, "stderr", "") or getattr(res, "stdout", "") or "").strip()[:400]
        return False, err or f"exit {rc}"
    return True, ""


def _start_resident_unit(
    unit: str,
    *,
    probe: Callable[..., dict[str, Any]],
    run: Callable[..., Any],
    wait_timeout: float,
    poll_interval: float,
    live_pid: int | None = None,
) -> dict[str, Any]:
    """启动常驻 unit 并**回读校验**它真的 active 了。

    为什么不能只看 systemctl 退出码
    --------------------------------
    `systemctl --user start` 对一个正在 `deactivating` 的 unit 会**返回 0 但什么都不做**
    （已有 stop job 在排队）。旧实现据此返回 ok:true，用户点「暂停」后立刻点「恢复」，
    界面显示成功、打标实际停摆 —— 这是本卡要钉死的谎报。

    判成功的唯一依据：回读 `ActiveState == active` 且 `MainPID > 0`。
    `deactivating` 就等它收敛（当前批次要跑完）；收敛到 `failed`/`inactive` 说明这次
    start 被排队中的 stop job 吃掉了，补发一次再校验。总预算 `wait_timeout` 用完仍非
    active 就如实返回 ok:false + 真实状态。
    """
    started_at = time.monotonic()
    deadline = started_at + wait_timeout

    initial = probe(unit)
    last_state = initial.get("active_state") or "unknown"
    last_pid = int(initial.get("main_pid") or 0)

    # 只有「unit 真的 active」时 pid 存活才算 already_running。
    # deactivating 窗口内 lock pid 也还活着（正在退出），旧实现会误判成功。
    if last_state == "active" and live_pid:
        return {
            "ok": True, "already_running": True, "pid": live_pid, "unit": unit,
            "status": "running", "state": "active",
            "message": f"打标进程已在运行 (PID: {live_pid})",
        }

    # 残留 failed 会挡住 start（start-limit），先清掉；清不掉也无所谓，start 会报错透出。
    _submit_systemctl(run, ["systemctl", "--user", "reset-failed", unit])

    attempts = 0
    while attempts < MAX_START_ATTEMPTS:
        attempts += 1
        accepted, err = _submit_systemctl(run, ["systemctl", "--user", "start", unit])
        if not accepted:
            return {
                "ok": False, "error": f"systemctl start failed: {err}",
                "unit": unit, "state": last_state, "pid": last_pid,
                "message": f"systemctl start 失败：{err}",
            }

        while True:
            st = probe(unit)
            last_state = st.get("active_state") or "unknown"
            last_pid = int(st.get("main_pid") or 0)
            if last_state == "active" and last_pid > 0:
                return {
                    "ok": True, "started": True, "pid": last_pid, "unit": unit,
                    "status": "running", "state": "active",
                    "waited_sec": round(time.monotonic() - started_at, 1),
                    "message": f"常驻打标服务已 active（unit: {unit}，PID: {last_pid}）",
                }
            now = time.monotonic()
            if now >= deadline:
                break
            # 已收敛到终态却仍非 active → 这次 start 没生效，跳出内层补发
            if last_state in {"failed", "inactive"}:
                break
            time.sleep(min(poll_interval, max(0.0, deadline - now)))

        if time.monotonic() >= deadline:
            break

    return {
        "ok": False,
        "error": f"unit still {last_state} after {wait_timeout:g}s",
        "unit": unit, "state": last_state, "pid": last_pid,
        "message": (f"打标服务未能在 {wait_timeout:g}s 内进入 active"
                    f"（当前 {last_state}，MainPID={last_pid}）"),
    }


def is_process_running(pid: int, marker: str | tuple[str, ...] = TAGGER_MARKERS) -> bool:
    """确认指定 pid 是否活跃并且 cmdline 中包含 marker（防 PID 漂移误杀/误判）。

    `marker` 可以是单个字符串或候选元组 —— 引擎换名后这里必须跟着认，
    否则面板会「进程明明在跑却显示已暂停」（t_0a0c6455 的教训）。
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
        markers = (marker,) if isinstance(marker, str) else tuple(marker)
        return any(m in cmdline for m in markers)
    except OSError:
        return True  # 没权限或读取瞬间可能存在，降级为活着


def get_running_tagger_pid(lock_path: Path | None = None) -> int | None:
    """读取 lock 文件中的 PID 并校验是否仍在运行。"""
    lp = Path(lock_path) if lock_path else LOCK_PATH
    if not lp.exists():
        return None
    try:
        content = lp.read_text(encoding="utf-8").strip()
        if not content:
            return None
        parts = content.split()
        if parts and parts[0].isdigit():
            pid = int(parts[0])
            if is_process_running(pid):
                return pid
    except Exception:
        return None
    return None


def format_eta(eta_hours: float | None) -> str | None:
    """格式化剩余时间，例如 2.25 小时 → '2小时15分'。"""
    if eta_hours is None or eta_hours < 0 or math.isinf(eta_hours) or math.isnan(eta_hours):
        return None
    total_minutes = int(round(eta_hours * 60))
    if total_minutes <= 0:
        return "即将完成"
    hours = total_minutes // 60
    minutes = total_minutes % 60
    if hours > 0 and minutes > 0:
        return f"{hours}小时{minutes}分"
    if hours > 0:
        return f"{hours}小时"
    return f"{minutes}分钟"


def status_payload(*, path: Path | None = None, stale_after: float = STALE_AFTER_SEC,
                   unit: str = TIMER_UNIT, probe_timer: bool = True,
                   lock_path: Path | None = None) -> dict[str, Any]:
    """组装 `/health`、`/api/stats` 与 `/api/tagging/status` 共用的 `tagging` 块。"""
    hb_path = Path(path) if path else HEARTBEAT_PATH
    hb = _read_json(hb_path)
    age = heartbeat_age_sec(hb_path)
    is_stale = age is None or age > stale_after
    tagger_pid = get_running_tagger_pid(lock_path)
    is_running = tagger_pid is not None

    payload: dict[str, Any] = {
        "coverage_pct": None,
        "tagged": None,
        "total": None,
        "remaining": None,
        "is_running": is_running,
        "pid": tagger_pid,
        "speed_shots_per_hour": None,
        "eta_hours": None,
        "eta_formatted": None,
        "last_success_at": None,
        "last_run_status": None,
        "heartbeat_age_sec": None if age is None else round(age, 1),
        "stale": is_stale,
        "timer_active": timer_active(unit) if probe_timer else None,
        "schema_version_target": None,
        "source": "missing",
        "stale_notice": None,
    }

    if hb:
        tagged = hb.get("tagged")
        total = hb.get("total")
        remaining = max(0, total - tagged) if (total is not None and tagged is not None) else None
        speed = hb.get("shots_per_hour")
        eta_h = hb.get("eta_hours")

        payload.update({
            "coverage_pct": hb.get("coverage_pct"),
            "tagged": tagged,
            "total": total,
            "remaining": remaining,
            "speed_shots_per_hour": speed,
            "eta_hours": eta_h,
            "eta_formatted": format_eta(eta_h),
            "last_success_at": hb.get("last_success_at"),
            "last_run_status": hb.get("status"),
            "schema_version_target": hb.get("schema_version_target"),
            "updated_at": hb.get("updated_at"),
            "written": hb.get("written"),
            "detail": hb.get("detail"),
            "source": "heartbeat",
        })

    # 心跳过期时**不许**把它最后一次的文案当成现状播出去（卡 t_34e708f8）。
    # 实测踩过：拆镜重跑把 91,561 镜的 schema_version 打回 0，而心跳停在 27 小时前、
    # 文案还是「跑完/无待打标」，面板照原样显示 ⇒ 人以为流水线空闲，实际全库待打。
    # 这里只改**措辞**、不查库（本模块「不查库算进度」的纪律见文件头第 1 条）：
    # 把「最后一次记录」与「现在」分开说，别让过期文案冒充现状。
    if is_stale:
        if hb:
            stopped_at = hb.get("updated_at") or "未知时间"
            last = hb.get("detail") or "无记录"
            payload["detail"] = (f"心跳已过期：停在 {stopped_at}，"
                                 f"最后一次记录是「{last}」，当前状态未知（不是「空闲」）")
            payload["stale_notice"] = f"心跳停在 {stopped_at}"
        else:
            payload["detail"] = "从未有打标心跳（心跳文件不存在），当前状态未知"
            payload["stale_notice"] = "无心跳文件"
    return payload


def start_tagger(
    *,
    grid: int = 4,
    batch: int = 64,
    parallel: int = 16,
    max_seconds: int = 3600,
    lock_path: Path | None = None,
    heartbeat_path: Path | None = None,
    ledger_path: Path | None = None,
    probe: Callable[..., dict[str, Any]] | None = None,
    run: Callable[..., Any] | None = None,
    wait_timeout: float | None = None,
    poll_interval: float | None = None,
) -> dict[str, Any]:
    """脱钩启动打标守护进程（setsid + flock 文件锁保护）。"""
    lp = Path(lock_path) if lock_path else LOCK_PATH
    hp = Path(heartbeat_path) if heartbeat_path else HEARTBEAT_PATH
    ledger = Path(ledger_path) if ledger_path else (REPO_ROOT / "var" / "logs" / "tag_loop_ledger.jsonl")
    run = run or _systemctl
    probe = probe or tagger_unit_state

    # 0. 非 systemd 部署：**面板不 spawn 常驻进程**（卡 t_113f2dfb 第 4 条）。
    #    容器里 tagger 是独立服务（compose 的 restart 策略守护），面板只负责显示状态与
    #    写 stop 请求。这里返回明确错误码而不是抛异常 —— 「启动」按钮不该把面板打 500。
    if not _systemd_allowed():
        return {
            "ok": False,
            "error": "supervisor_unavailable",
            "unit": TAGGER_UNIT,
            "state": _tagger_state_from_heartbeat()["active_state"],
            "message": (f"当前部署（INSP_SUPERVISOR={supervisor.mode()}）不负责启动打标进程；"
                        "打标由独立容器/服务按重启策略守护，面板只读心跳"),
        }

    # 1. 检查是否已经在跑。
    # 注意：**只有没有 systemd 时**才能靠 lock pid 判「已在跑」。有 systemd 时 lock pid
    # 在 `deactivating` 窗口内仍然存活（进程正在退出当前批次），据此早退就是谎报
    # ok:true —— 这正是本卡的事故形态。有 unit 时一律交给回读校验。
    running_pid = get_running_tagger_pid(lp)
    if running_pid and not _which("systemctl"):
        return {"ok": True, "already_running": True, "pid": running_pid, "message": f"打标进程已在运行 (PID: {running_pid})"}

    # 2. 构建后台命令
    # 解释器走 config.runtime_python()：容器里没有 `.venv`、快照树里 `.venv` 是软链，
    # 写死 `REPO_ROOT/.venv/bin/python` 会拼出与 `sys.executable` 不一致的解释器（簇 D）。
    venv_python = config.runtime_python()
    script = REPO_ROOT / "scripts" / "grid_tagger_v3.py"
    log_file = REPO_ROOT / "var" / "logs" / "daemon_tagger.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(venv_python),
        str(script),
        "--write",
        "--grid", str(grid),
        "--batch", str(batch),
        "--parallel", str(parallel),
        "--long-side", "480",
        "--max-seconds", str(max_seconds),
        "--max-psi-avg10", "40",
        "--schema-version", "2",
        "--lock-file", str(lp),
        "--heartbeat", str(hp),
        "--gpu-guard",
        "--tag-gpu-index", "0",
        "--gpu-busy-mb", "35000",
        "--ledger", str(ledger),
    ]

    # 脱离 Web 进程启动：**必须换 cgroup**，光 setsid 不够。
    #
    # 实测两次踩坑：
    #   ① os.fork() 的子进程留在 uvicorn 的 cgroup/进程组里，面板重启就一起被收掉；
    #   ② subprocess(start_new_session=True) 只换 session，**systemd 按
    #      control-group 杀整个 cgroup**，面板一 restart 打标进程照样没了。
    # 正解：用 `systemd-run --user --unit <name>` 起一个**独立的 transient unit**，
    # 它有自己的 cgroup，与面板彻底解耦 —— 这才是「不随页面关闭/面板重启而关闭」。
    # 没有 systemd 的环境（容器/测试）降级成 Popen + start_new_session。
    import shutil
    import subprocess

    unit = TAGGER_UNIT

    # 优先检查是否存在已安装的常驻 unit（如 ~/.config/systemd/user/inspiration-tagger.service）
    # 存在时直接由 systemctl 控制，避免 systemd-run 尝试建立同名 transient unit 时报 Unit already exists 错误。
    if _which("systemctl"):
        cat_res = run(["systemctl", "--user", "cat", unit], timeout=5)
        if cat_res.returncode == 0:
            # 常驻 unit 存在：启动 + **回读校验**。systemctl 退出码 0 不等于服务起来了
            # （deactivating 窗口内的 start 会被排队的 stop job 吃掉）。
            return _start_resident_unit(
                unit,
                probe=probe,
                run=run,
                wait_timeout=START_WAIT_TIMEOUT if wait_timeout is None else float(wait_timeout),
                poll_interval=POLL_INTERVAL if poll_interval is None else float(poll_interval),
                live_pid=running_pid,
            )
        # 没有常驻 unit（transient 形态）：lock pid 存活即视为已在跑，避免
        # systemd-run 报 "Unit already exists"
        if running_pid:
            return {"ok": True, "already_running": True, "pid": running_pid, "unit": unit,
                    "message": f"打标进程已在运行 (PID: {running_pid})"}

    log_path = str(log_file)
    shell_cmd = "exec " + " ".join(_shquote(c) for c in cmd) + f" >> {_shquote(log_path)} 2>&1"

    if shutil.which("systemd-run"):
        subprocess.run(["systemctl", "--user", "reset-failed", unit],
                       capture_output=True, timeout=10)
        run_cmd = [
            "systemd-run", "--user",
            "--unit", unit,
            "--collect",
            "--description", "inspiration-hub 语义打标守护（宫格引擎）",
            f"--working-directory={REPO_ROOT}",
            "--property=TimeoutStopSec=600",
            "--property=KillSignal=SIGTERM",
            "--property=Nice=5",
            "--", "/bin/bash", "-c", shell_cmd,
        ]
        res = subprocess.run(run_cmd, capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            return {"ok": False, "error": "systemd_run_failed",
                    "message": (res.stderr or res.stdout or "").strip()[:400]}
    else:
        try:
            log = log_file.open("ab")
        except OSError:
            log = subprocess.DEVNULL
        try:
            subprocess.Popen(cmd, cwd=str(REPO_ROOT), stdin=subprocess.DEVNULL,
                             stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True, close_fds=True,
                             env=os.environ.copy())
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": type(exc).__name__, "message": f"启动失败：{exc}"}
        finally:
            if hasattr(log, "close"):
                log.close()

    # 等锁文件落定，再回读真实 worker pid（脚本自己会把 pid 写进 lock）
    worker_pid = None
    for _ in range(30):
        time.sleep(0.1)
        worker_pid = get_running_tagger_pid(lp)
        if worker_pid:
            break

    return {
        "ok": True,
        "started": True,
        "pid": worker_pid,
        "unit": unit,
        "message": f"打标守护进程已启动（unit: {unit}，PID: {worker_pid or '启动中'}）",
    }


def _shquote(s: str) -> str:
    import shlex
    return shlex.quote(str(s))


def stop_tagger(
    *,
    lock_path: Path | None = None,
    probe: Callable[..., dict[str, Any]] | None = None,
    run: Callable[..., Any] | None = None,
    wait_timeout: float | None = None,
    poll_interval: float | None = None,
) -> dict[str, Any]:
    """优雅发送 SIGTERM 给打标进程，当前批次落库后安全退出。"""
    lp = Path(lock_path) if lock_path else LOCK_PATH
    run = run or _systemctl
    probe = probe or tagger_unit_state

    # 0. 非 systemd 部署：写 stop 请求标志（唯一能跨 PID namespace 的「暂停」通道）。
    #    **不发信号**：容器里面板的 PID 命名空间看不到 tagger 进程，os.kill 只会误伤
    #    同号的其他进程或抛 ProcessLookupError。
    if not _systemd_allowed():
        flag = supervisor.request_stop(STOP_REQUEST_KEY, reason="stop_tagger from panel")
        if not flag.get("ok"):
            return {"ok": False, "error": "stop_request_failed", "unit": TAGGER_UNIT,
                    "message": f"写 stop 请求标志失败：{flag.get('error')}"}
        return {"ok": True, "stopped": False, "status": "stopping", "unit": TAGGER_UNIT,
                "state": _tagger_state_from_heartbeat()["active_state"],
                "stop_requested": True,
                "message": ("已写入 stop 请求标志，打标进程会在当前批次收尾后退出"
                            f"（{flag.get('path')}）")}

    # 优先按 systemd unit 停（systemd 会把 SIGTERM 交给主进程，等它落库再退）。
    # 覆盖常驻 unit 与 transient unit 两种形态：只要 unit 处于 active 就用 systemctl stop，
    # 注意常驻 unit 配了 Restart=always，stop 是唯一不会自愈拉起的停止方式。
    try:
        if _which("systemctl"):
            wait = STOP_WAIT_TIMEOUT if wait_timeout is None else float(wait_timeout)
            interval = POLL_INTERVAL if poll_interval is None else float(poll_interval)
            st = probe(TAGGER_UNIT)
            state = st.get("active_state") or "unknown"

            # 已经在停：如实报 stopping（不是 active，但也没停完）
            if state == "deactivating":
                return {"ok": True, "stopped": False, "status": "stopping",
                        "unit": TAGGER_UNIT, "state": state,
                        "message": f"打标服务正在停止（{TAGGER_UNIT}，当前批次落库中）"}
            if state in {"inactive", "failed"}:
                return {"ok": True, "already_stopped": True, "status": "inactive",
                        "unit": TAGGER_UNIT, "state": state,
                        "message": "打标服务未在运行"}
            if state == "active":
                accepted, err = _submit_systemctl(run, ["systemctl", "--user", "stop", TAGGER_UNIT])
                if not accepted:
                    return {"ok": False, "error": f"systemctl stop failed: {err}",
                            "unit": TAGGER_UNIT, "state": state,
                            "message": f"systemctl stop 失败：{err}"}

                # **回读校验**：stop 返回 0 也不等于已经停下（stop job 可能还在排队）。
                deadline = time.monotonic() + wait
                while True:
                    st2 = probe(TAGGER_UNIT)
                    state2 = st2.get("active_state") or "unknown"
                    if state2 == "deactivating":
                        return {"ok": True, "stopped": False, "status": "stopping",
                                "unit": TAGGER_UNIT, "state": state2,
                                "message": f"打标服务正在停止（{TAGGER_UNIT}，当前批次落库中）"}
                    if state2 in {"inactive", "failed"}:
                        return {"ok": True, "stopped": True, "status": "inactive",
                                "unit": TAGGER_UNIT, "state": state2,
                                "message": f"已停止打标守护 unit（{TAGGER_UNIT}）"}
                    now = time.monotonic()
                    if now >= deadline:
                        break
                    time.sleep(min(interval, max(0.0, deadline - now)))

                return {"ok": False, "error": f"unit still active after {wait:g}s",
                        "unit": TAGGER_UNIT, "state": "active",
                        "message": f"已发 stop 但 {wait:g}s 后 unit 仍 active，打标未真正停下"}
            # state == unknown（unit 不存在 / systemctl 读不到）→ 落到按 pid 发信号
    except Exception:  # noqa: BLE001 - 降级到按 pid 发信号
        pass

    pid = get_running_tagger_pid(lp)
    if not pid:
        return {"ok": True, "already_stopped": True, "message": "打标进程未在运行"}

    try:
        import signal
        os.kill(pid, signal.SIGTERM)
        return {"ok": True, "stopped": True, "pid": pid, "message": f"已向打标进程 (PID: {pid}) 发送优雅终止信号 SIGTERM"}
    except ProcessLookupError:
        return {"ok": True, "already_stopped": True, "message": "进程已退出"}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__, "message": str(exc)}



if __name__ == "__main__":   # pragma: no cover - 手工自查
    print(json.dumps(status_payload(), ensure_ascii=False, indent=2))
