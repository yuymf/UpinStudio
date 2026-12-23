#!/usr/bin/env python3
"""batch_worker.py — `batch_jobs` 队列的消费者（控制面 queue 化，卡 t_113f2dfb）。

它取代了「面板按任务类型 spawn 一个 systemd unit」的老模型：

    面板 ──写──> batch_jobs(status='pending')
    batch_worker ──SKIP LOCKED 认领──> 执行 ──心跳──> 回写 status/progress/error_reason

两种跑法：

    # 常驻（容器里由 compose 的 restart 策略守护）
    python scripts/batch_worker.py --watch

    # 一次性（生产默认下由面板 systemd-run 起来的 kicker；跑完队列就退出）
    python scripts/batch_worker.py --job-id 123 --once

三种作业类型的分派：

| job 特征 | 执行方式 |
|---|---|
| `summary.target` 存在（B 站 / YouTube） | 子进程跑 `scripts/batch_ingest.py`（下载→入库→拆镜，语义完全不动） |
| `summary.kind` ∈ {local_upload, local_scan} | 逐条目跑 `scripts/ingest.py` + `scripts/scene_worker.py` |
| 其它 | 立刻落 failed（`unknown_job_kind`），绝不挂在 running |

三条纪律（对应卡面的三条硬要求）：

1. **认领一次只执行一次**：认领走 `job_queue.claim_job()`（SKIP LOCKED + 认领令牌），
   每个条目边界都复查令牌；失去令牌（被 retry / 被回收 / 被取消）立刻停手。
2. **心跳证明活着**：后台线程每 `--heartbeat-interval` 秒写一次 `heartbeat_at`（DB now()）。
   长任务（下载几十分钟）期间面板看到的是「心跳在动」，而不是「任务卡了」。
3. **取消靠状态位，不靠信号**：面板 `UPDATE status='cancelled'`，本进程在条目边界看到就收尾；
   远程作业的子进程由取消轮询线程 SIGTERM。**不需要 `systemctl stop`。**

退出码语义：
    0 = 队列已空 / 指定 job 已跑完（含「被别人抢走」）
    1 = 至少一个 job 落到 failed（调度器可据此告警）
    2 = 启动参数/环境错误
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
# worker 以脚本方式（systemd-run / 容器 entrypoint，cwd 可能不是仓库根）启动时，
# sys.path[0] 是 scripts/，仓库根不在路径里 —— 少了这行 `from panel... import` 直接
# ModuleNotFoundError，而且只在真实拉起时暴露（pytest 里根目录永远在 path）。
sys.path.insert(0, str(ROOT))

from panel import config, job_queue, local_import, stats_refresh, supervisor  # noqa: E402
from panel.local_import import path_from_origin_url  # noqa: E402

VENV_PY = ROOT / ".venv" / "bin" / "python"
INGEST = ROOT / "scripts" / "ingest.py"
SCENE = ROOT / "scripts" / "scene_worker.py"


def script_python() -> str:
    """子进程解释器：仓内 venv 优先（生产历史行为），否则用当前解释器。

    Lite/Full 容器没有 `.venv/`（依赖装在系统 site-packages），硬编码 VENV_PY
    会让 ingest/scene 子进程 FileNotFoundError（卡 t_bf04dc18 验收 3：
    「容器内确实无 cv2/GPU 的前提下完成全部」也要求 worker 在容器里真能跑）。
    """
    if VENV_PY.exists():
        return str(VENV_PY)
    return sys.executable
#: 日志目录。面板的 `/api/import/jobs/{id}/log` 读的是 `var/logs/import_job_<id>.log`
#: （`importer.job_log_path`），**默认必须一致**；`INSP_WORKER_LOG_DIR` 只给测试用
#: （避免单测把仓库 var/ 塞满）。
LOG_DIR = Path(os.environ.get("INSP_WORKER_LOG_DIR", str(ROOT / "var" / "logs")))

#: 本地条目单步超时（秒）
INGEST_TIMEOUT = int(os.environ.get("INSP_WORKER_INGEST_TIMEOUT", "1800"))
SCENE_TIMEOUT = int(os.environ.get("INSP_WORKER_SCENE_TIMEOUT", "3600"))

#: 等 `scene_worker` 单实例锁的最长秒数（卡 t_d70fa768）。
#:
#: 队列模型允许同时跑多个 batch_worker（测试就是 2 个进程 × 5 个 job）。scene_worker
#: 为保证「两个进程不同时 DELETE/INSERT shots」持一把全局 flock，抢不到就 rc=3 退出。
#: 旧行为把 rc=3 直接当成「拆镜失败」→ 条目 failed → job failed → worker 退 1，
#: 于是并发 worker 越多、假失败越多。锁是**瞬时**资源（一个条目几秒到几分钟），
#: 正确语义是排队等，而不是判失败：这里给足等待预算，超时才真的算失败。
SCENE_LOCK_WAIT = float(os.environ.get("INSP_WORKER_SCENE_LOCK_WAIT", "900"))

#: 远程作业（batch_ingest）子进程在取消后等待收尾的秒数
TERMINATE_GRACE_SEC = 15.0


# --------------------------------------------------------------------------- #
# 日志
# --------------------------------------------------------------------------- #

class JobLog:
    """把 worker 与子进程的输出都写进 `var/logs/import_job_<id>.log`。

    面板的 `/api/import/jobs/{id}/log` 读的就是这个文件（`importer.job_log_path`），
    所以 worker 必须写同一处 —— 换路径等于让用户点「日志」看到空白。
    """

    def __init__(self, job_id: int) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.path = LOG_DIR / f"import_job_{job_id}.log"
        self._fh = open(self.path, "a", encoding="utf-8")

    @property
    def fh(self) -> Any:
        """给子进程直接复用（`stdout=`），保证父子输出落同一个文件、顺序不乱。"""
        return self._fh

    def write(self, text: str) -> None:
        line = f"[{datetime.now().isoformat(timespec='seconds')}] {text}"
        print(line, flush=True)
        self._fh.write(line + "\n")
        self._fh.flush()

    def close(self) -> None:
        try:
            self._fh.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# 心跳
# --------------------------------------------------------------------------- #

class Heartbeat:
    """后台心跳线程。`stop()` 之后线程最多再写一次就退出。"""

    def __init__(self, job_id: int, worker_id: str, interval: float) -> None:
        self.job_id = job_id
        self.worker_id = worker_id
        self.interval = max(0.5, float(interval))
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"hb-{job_id}", daemon=True)
        self.lost = False

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            if not job_queue.heartbeat(self.job_id, self.worker_id):
                # 心跳写不进去 = 令牌已失效（被回收/被取消）。置标志让主循环尽快收尾，
                # 但**不在这里改状态**：状态由主循环按 should_stop() 的结论处理。
                self.lost = True
                return

    def start(self) -> "Heartbeat":
        # 立刻写一次：面板轮询要能马上看到「已认领且在动」
        job_queue.heartbeat(self.job_id, self.worker_id)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def __enter__(self) -> "Heartbeat":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()


# --------------------------------------------------------------------------- #
# 本地导入（file:// 条目）：真跑 ingest + scene_worker
# --------------------------------------------------------------------------- #

def _mask_cmd(cmd: list[str]) -> list[str]:
    """日志里把 `--dsn=postgresql://user:pass@host/db` 的凭据段打码。

    为什么必须做：worker 的日志文件就是面板 `/api/import/jobs/{id}/log` 的内容来源，
    把连接串原样写进去 = 数据库口令进了可下载的日志（历史 _scrub_secrets 只清洗显示层，
    落盘那份仍然是明文）。这里在**写之前**就不留。
    """
    out = []
    for part in cmd:
        if part.startswith("--dsn="):
            out.append("--dsn=<masked>")
        else:
            out.append(part)
    return out


def _run_step(cmd: list[str], *, timeout: int, log: JobLog) -> subprocess.CompletedProcess:
    log.write("RUN " + " ".join(_mask_cmd(cmd)))
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                          cwd=str(ROOT), env=env)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if out:
        log.write("  stdout: " + out[-2000:].replace("\n", " | "))
    if err:
        log.write("  stderr: " + err[-2000:].replace("\n", " | "))
    return proc


def _parse_json_summary(text: str) -> dict[str, Any] | None:
    """从子进程 stdout 里取最后一个 JSON 对象（ingest/scene 的 --json 输出）。

    为什么是「最后一个」：ingest 会先打人读日志再打 JSON；直接 `json.loads(整段)` 必炸。
    """
    text = (text or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    while start != -1:
        chunk = text[start:]
        # 从最外层大括号往前收，找能解析的最大片段
        for end in range(len(chunk), 0, -1):
            if chunk[end - 1] != "}":
                continue
            try:
                data = json.loads(chunk[:end])
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
        start = text.find("{", start + 1)
    return None


_ASSET_SOURCE_RE = re.compile(r"^[a-z0-9_-]{1,60}$")


def _safe_asset_source(raw: Any) -> str:
    """`summary.asset_source` → 能安全拼进 argv 的来源标记；不合格一律回落 `local`。

    这个值来自 DB 里的一行（面板写的），但它会变成 `ingest.py --source=<值>` 的一个
    argv 片段。白名单收成一串小写字母/数字/下划线/连字符，等于从形状上就排除了
    空格、换行、`=` 前缀这些会改变参数解析的写法 —— 不把解析风险交给数据层。
    """
    s = str(raw or "").strip().lower()
    return s if _ASSET_SOURCE_RE.match(s) else "local"


def _ingest_one(path: Path, item: dict[str, Any], rights: dict[str, Any],
                dsn: str, log: JobLog,
                asset_source: str = "local") -> tuple[bool, int | None, str]:
    """跑 ingest.py。返回 (成功?, asset_id, 失败原因)。

    `asset_source`（卡 t_2096011b）：写进 `assets.source` 的来源标记。以前这里
    写死 `--source=local`，于是「生成产物回灌」和「本地上传」在库里长得一模一样，
    检索面没法把生成内容筛出去。现在由 job 的 `summary.asset_source` 决定，
    没设就是老行为（`local`），对既有本地导入零影响。
    """
    if not path.is_file():
        return False, None, f"file_missing: {path}"
    status = str(rights.get("status") or "").strip().lower()
    if status == "owned":
        from panel.author import declared_author_from_rights
        if not declared_author_from_rights(rights):
            # 未声明作者时用中性占位 `local`，不用任何真人/个人用户名
            rights = {**rights, "author": "local"}
    cmd = [
        script_python(), str(INGEST), str(path),
        f"--source={asset_source}",
        f"--source-ref={item['bvid']}",
        f"--origin-url={item.get('origin_url') or ''}",
        f"--rights={json.dumps(rights, ensure_ascii=False)}",
        f"--dsn={dsn}",
        "--json",
    ]
    if status == "owned":
        cmd.append("--no-archive")
    try:
        proc = _run_step(cmd, timeout=INGEST_TIMEOUT, log=log)
    except subprocess.TimeoutExpired:
        return False, None, f"ingest_timeout: {INGEST_TIMEOUT}s"
    summary = _parse_json_summary(proc.stdout or "")
    results = (summary or {}).get("results") or []
    first = results[0] if results and isinstance(results[0], dict) else {}
    status = str(first.get("status") or "")
    asset_id = first.get("asset_id")
    if proc.returncode != 0:
        reason = first.get("error") or (proc.stderr or "").strip()[-300:] or f"ingest rc={proc.returncode}"
        return False, asset_id if isinstance(asset_id, int) else None, f"ingest_failed: {reason}"
    if status in ("accepted", "duplicate", "superseded"):
        if isinstance(asset_id, int):
            return True, asset_id, ""
        return False, None, "ingest_no_asset_id"
    if status == "rejected":
        return False, None, f"rejected: {first.get('reject_reason') or '质检未通过'}"
    return False, None, f"ingest_unexpected_status: {status or 'empty'}"


def _scene_one(asset_id: int, dsn: str, log: JobLog) -> tuple[bool, str]:
    """跑 scene_worker。`--lock-wait` 必须给：并发 worker 抢同一把 flock 是常态，
    排队等而不是判失败（见 SCENE_LOCK_WAIT 的说明）。"""
    cmd = [script_python(), str(SCENE), "--asset-id", str(asset_id), f"--dsn={dsn}", "--json",
           f"--lock-wait={SCENE_LOCK_WAIT:g}"]
    try:
        proc = _run_step(cmd, timeout=SCENE_TIMEOUT, log=log)
    except subprocess.TimeoutExpired:
        return False, f"scene_timeout: {SCENE_TIMEOUT}s"
    if proc.returncode == 3:
        # 等了 SCENE_LOCK_WAIT 秒还是抢不到锁 —— 真失败（有别的 scene_worker 在长跑），
        # 但原因必须写清楚，别让面板上只看到「拆镜失败」。
        return False, (f"scene_lock_busy: 等待 {SCENE_LOCK_WAIT:g}s 仍被另一个 scene_worker 占住"
                       f"（{Path(SCENE).name} 单实例锁）")
    if proc.returncode != 0:
        return False, (proc.stderr or "").strip()[-300:] or f"scene rc={proc.returncode}"
    return True, ""


def _cleanup_drop_file(path: Path, log: JobLog) -> None:
    """本地导入**终态成功**后清理投递区副本（卡 t_bf04dc18#4 的收尾半句）。

    - 只删 `<incoming>/.uploads/` 里的文件（`is_upload_drop` 判定）；
    - 扫描来源是用户自己的目录，**绝对不许动**；
    - 原片此刻已在 RAW_ROOT 归档（ingest 是复制不是移动），删副本不毁数据；
    - 删失败只打日志——清理是卫生问题，不是正确性问题，不能因此把条目判 failed。
    """
    if not local_import.is_upload_drop(path):
        return
    try:
        path.unlink(missing_ok=True)
        log.write(f"  投递区副本已清理: {path.name}")
    except OSError as exc:
        log.write(f"  WARN 投递区副本清理失败（不判失败）: {exc}")


def _normalize_rights(raw: Any) -> dict[str, Any]:
    """`summary.rights` → ingest 要的 JSON 对象。

    写侧（`local_import.create_job`）存的是**表单原文字符串**（可能是 `personal_research`，
    也可能是一段 JSON），不是 dict。直接 `json.dumps("personal_research")` 会得到
    `"personal_research"`（合法 JSON 但不是对象），ingest 的 rights 处理只接受对象。
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        try:
            parsed = json.loads(text)
        except ValueError:
            return {"status": text[:100]}
        return parsed if isinstance(parsed, dict) else {"status": text[:100]}
    return {"status": "unknown"}


def run_local_job(job: dict[str, Any], worker_id: str, *, dsn: str, max_items: int | None,
                  log: JobLog, heartbeat_interval: float) -> bool:
    """逐条目处理本地导入作业。返回是否落到了终态（False = 被取消/失去令牌，别写状态）。"""
    job_id = int(job["id"])
    summary = job.get("summary") or {}
    rights = _normalize_rights(summary.get("rights"))
    asset_source = _safe_asset_source(summary.get("asset_source"))
    reset = job_queue.reset_stale_items(job_id)
    if reset:
        log.write(f"断点续跑：{reset} 条在途条目回 pending")

    processed = 0
    while True:
        stop, why = job_queue.should_stop(job_id, worker_id)
        if stop:
            log.write(f"停止执行（{why}）")
            return False
        if max_items is not None and processed >= max_items:
            log.write(f"达到 --max-items={max_items}，本轮停止（job 留在 running，下次续跑）")
            return False
        item = job_queue.claim_item(job_id)
        if item is None:
            break
        processed += 1
        item_id = int(item["id"])
        origin = item.get("origin_url") or ""
        log.write(f"[{processed}] 条目 {item_id} bvid={item.get('bvid')} 开始")
        try:
            path = path_from_origin_url(origin)
        except ValueError as exc:
            job_queue.update_item(item_id, "failed", error_reason=f"bad_origin_url: {exc}")
            log.write(f"  FAILED 非法 origin_url: {exc}")
            continue
        ok, asset_id, reason = _ingest_one(path, item, rights, dsn, log,
                                            asset_source=asset_source)
        if not ok or asset_id is None:
            job_queue.update_item(item_id, "failed", error_reason=reason[:500])
            log.write(f"  FAILED {reason}")
            continue
        job_queue.update_item(item_id, "ingested", asset_id=int(asset_id))
        log.write(f"  入库完成 asset_id={asset_id}")
        _cleanup_drop_file(path, log)
        scene_ok, scene_reason = _scene_one(int(asset_id), dsn, log)
        if scene_ok:
            job_queue.update_item(item_id, "scenes_done")
            log.write("  拆镜完成")
        else:
            # 入库成功、拆镜失败：条目算失败（资产还在，可单条重跑），job 落 partially_done
            job_queue.update_item(item_id, "failed", error_reason=f"scene_worker: {scene_reason}"[:500])
            log.write(f"  FAILED 拆镜: {scene_reason}")
        # stats 快照增量刷新（卡 t_5694992a）：资产数变了，水位必须跟上。
        # 失败只让水位滞后到下一次刷新，绝不让条目失败。
        if stats_refresh.refresh_stats_safe() is None:
            log.write("  WARN: stats 快照刷新失败（水位滞后）")

    return job_queue.finalize_from_items(job_id, worker_id)


# --------------------------------------------------------------------------- #
# 远程作业（B 站 / YouTube）：子进程跑 batch_ingest，取消时 SIGTERM
# --------------------------------------------------------------------------- #

def run_remote_job(job: dict[str, Any], worker_id: str, *, log: JobLog,
                   heartbeat_interval: float) -> bool:
    """跑 batch_ingest 子进程。终态通常由 batch_ingest 自己写，这里只兜底。"""
    from panel import importer  # 延迟导入：importer 反向依赖本模块不存在的路径，避免循环

    job_id = int(job["id"])
    target = (job.get("summary") or {}).get("target") or {}
    try:
        cmd = importer.build_worker_cmd(job_id, target)
    except ValueError as exc:
        job_queue.finish_job(job_id, worker_id, "failed", error_reason=f"invalid_target: {exc}")
        log.write(f"FAILED invalid_target: {exc}")
        return True

    log.write("RUN " + " ".join(cmd))
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(cmd, stdout=log.fh, stderr=subprocess.STDOUT,
                            cwd=str(ROOT), env=env, start_new_session=True)

    cancelled = False
    while proc.poll() is None:
        time.sleep(1.0)
        stop, why = job_queue.should_stop(job_id, worker_id)
        if stop:
            if why == "cancelled":
                cancelled = True
            log.write(f"子进程收尾：{why}")
            _terminate(proc, log)
            break

    rc = proc.wait()
    log.write(f"batch_ingest 退出 rc={rc}")
    if cancelled:
        # 面板已经把行改成 cancelled，这里不能（也不需要）再写状态
        return False
    st = job_queue.job_state(job_id)
    if st and st["status"] == "running" and st.get("worker_id") == worker_id:
        if rc == 0:
            job_queue.finalize_from_items(job_id, worker_id)
        else:
            job_queue.finish_job(job_id, worker_id, "failed",
                                 error_reason=f"batch_ingest 退出 rc={rc} 且未落终态")
        return True
    return False


def _terminate(proc: subprocess.Popen, log: JobLog) -> None:
    """先 SIGTERM 整个进程组，等 grace，再 SIGKILL。"""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=TERMINATE_GRACE_SEC)
        log.write("子进程已优雅退出")
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        log.write(f"子进程 {TERMINATE_GRACE_SEC:g}s 未退出，已 SIGKILL")


# --------------------------------------------------------------------------- #
# 分派
# --------------------------------------------------------------------------- #

def execute_job(job: dict[str, Any], worker_id: str, *, max_items: int | None,
                heartbeat_interval: float) -> bool:
    """按作业类型分派。返回是否已落到终态。"""
    job_id = int(job["id"])
    summary = job.get("summary") or {}
    if not isinstance(summary, dict):
        summary = {}
    log = JobLog(job_id)
    log.write(f"worker={worker_id} 认领 job {job_id}（kind={summary.get('kind')!r}, "
              f"attempts={job.get('attempts')}）")
    dsn = config.database_url()
    try:
        with Heartbeat(job_id, worker_id, heartbeat_interval) as hb:
            if summary.get("target"):
                done = run_remote_job(job, worker_id, log=log, heartbeat_interval=heartbeat_interval)
            elif str(summary.get("kind") or "") in ("local_upload", "local_scan"):
                done = run_local_job(job, worker_id, dsn=dsn, max_items=max_items,
                                     log=log, heartbeat_interval=heartbeat_interval)
            else:
                reason = f"unknown_job_kind: kind={summary.get('kind')!r} target={bool(summary.get('target'))}"
                job_queue.finish_job(job_id, worker_id, "failed", error_reason=reason)
                log.write(f"FAILED {reason}")
                done = True
            if hb.lost and not done:
                log.write("心跳失效（令牌已被回收/取消），停止执行")
            return done
    finally:
        log.close()


# --------------------------------------------------------------------------- #
# 主循环
# --------------------------------------------------------------------------- #

def _worker_id(explicit: str | None) -> str:
    if explicit:
        return explicit
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


def _install_sigterm() -> None:
    def _handler(signum: int, frame: Any) -> None:  # noqa: ARG001
        raise SystemExit(143)
    signal.signal(signal.SIGTERM, _handler)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="batch_jobs 队列消费者（认领/心跳/回收/取消）")
    ap.add_argument("--job-id", type=int, default=None,
                    help="只认领这一个 job（面板 kick 用）；不给则按队列顺序认领")
    ap.add_argument("--once", action="store_true", help="队列清空即退出（缺省行为）")
    ap.add_argument("--watch", action="store_true", help="常驻轮询（容器里用）")
    ap.add_argument("--poll-interval", type=float, default=5.0, help="队列空时轮询间隔（秒）")
    ap.add_argument("--heartbeat-interval", type=float, default=10.0, help="心跳间隔（秒）")
    ap.add_argument("--stale-after", type=int, default=job_queue.STALE_AFTER_SEC,
                    help="心跳超时（秒），超过即视为僵尸行并回收")
    ap.add_argument("--max-attempts", type=int, default=job_queue.MAX_ATTEMPTS,
                    help="认领次数上限，达到后回收直接判 failed")
    ap.add_argument("--max-items", type=int, default=None,
                    help="本轮最多处理多少个条目（调试/限流用；默认不限）")
    ap.add_argument("--worker-id", default=None, help="认领令牌（缺省 hostname:pid:rand）")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _install_sigterm()
    worker_id = _worker_id(args.worker_id)
    print(f"batch_worker 启动 worker_id={worker_id} supervisor={supervisor.mode()} "
          f"once={not args.watch} job_id={args.job_id}", flush=True)

    if args.stale_after <= 0:
        print("FATAL: --stale-after 必须 > 0", file=sys.stderr)
        return 2
    try:
        config.database_url()
    except RuntimeError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 2

    reclaimed = job_queue.reclaim_stale(older_than_sec=args.stale_after,
                                        max_attempts=args.max_attempts)
    for row in reclaimed:
        print(f"回收僵尸 job {row['id']}（attempts={row['attempts']} → {row['status']}）",
              flush=True)

    failures = 0
    while True:
        job = job_queue.claim_job(worker_id, job_id=args.job_id)
        if job is None:
            if args.job_id:
                print(f"job {args.job_id} 没有可认领（pending 中不存在，可能已被别的 worker 拿走）",
                      flush=True)
            if not args.watch:
                break
            time.sleep(max(0.5, args.poll_interval))
            continue
        try:
            execute_job(job, worker_id, max_items=args.max_items,
                        heartbeat_interval=args.heartbeat_interval)
        except Exception as exc:  # noqa: BLE001 - 单 job 异常不能拖死整个 worker
            failures += 1
            reason = f"worker 崩溃: {type(exc).__name__}: {exc}"
            print(f"ERROR job {job['id']}: {reason}", file=sys.stderr, flush=True)
            job_queue.finish_job(int(job["id"]), worker_id, "failed", error_reason=reason)
        st = job_queue.job_state(int(job["id"]))
        if st and st["status"] == "failed":
            failures += 1
        if args.job_id:
            # 定向认领只跑一条，绝不继续抢别的 job（面板 kick 的语义）
            break
        if not args.watch:
            continue
    return 1 if failures else 0


if __name__ == "__main__":  # pragma: no cover - 手工/容器入口
    sys.exit(main())
