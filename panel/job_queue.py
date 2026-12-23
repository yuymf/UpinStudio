"""`batch_jobs` 队列的**认领 / 心跳 / 回收 / 终态守卫** —— 消费侧的唯一实现。

写侧（谁把任务塞进队列）在 `panel/local_import.py` 与 `panel/importer.py`；
本模块只管「队列里的行怎么被安全地拿走、怎么证明还活着、死了怎么回收」。

## 认领协议（卡面钉死的形状）

```sql
UPDATE batch_jobs SET status='running', started_at=now()
 WHERE id = (SELECT id FROM batch_jobs
              WHERE status='pending'
           ORDER BY priority DESC, created_at ASC, id ASC
                 FOR UPDATE SKIP LOCKED
              LIMIT 1)
RETURNING id, up_name, total_items, summary
```

`FOR UPDATE SKIP LOCKED` 是**唯一**能保证「多 worker 不抢同一行」的东西：
没有它，两个 worker 会在同一行上排队，第一个 commit 后第二个读到的是**旧快照里的
pending**（READ COMMITTED 下 `UPDATE ... WHERE id=(SELECT ...)` 会重新求值子查询，
但若子查询在语句开始时就锁住同一行，第二个 worker 会阻塞后拿到同一 id 再改一次）。
`SKIP LOCKED` 让它直接跳过被锁的行，去找下一条。

SQL 常量不在这里重抄一遍：直接复用 `panel/local_import.py::CLAIM_JOB_SQL` /
`CLAIM_ITEM_SQL`（父卡 t_51818b68 定的单一口径），两处各抄一份必然漂移。

## 三条不变量

1. **认领即写令牌**：认领事务里同时写 `worker_id` + `heartbeat_at` + `attempts+1`。
   之后 worker 的每一次写入都带 `WHERE status='running' AND worker_id=%s` 守卫 ——
   这是「retry 之后老 worker 把终态改回去」的唯一拦法。
2. **心跳用 DB 的 now()**：worker 与面板可能在不同机器/不同时区，用 worker 本地时间写
   `heartbeat_at` 会让回收判定随时钟漂移。
3. **回收只认心跳，不认进程**：worker 被 kill -9 / 主机重启时进程表里什么都看不到，
   而心跳列一定停在死前那一刻。`reclaim_stale()` 是「僵尸行」的唯一出口。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from . import db
from .local_import import CLAIM_ITEM_SQL, CLAIM_JOB_SQL

logger = logging.getLogger(__name__)

#: 心跳超时缺省值（秒）。卡面要求「如 >10 分钟」，与打标心跳的 STALE_AFTER_SEC 同口径。
STALE_AFTER_SEC = 600

#: 被认领次数上限：达到后回收直接判 failed（毒任务不再无限循环）
MAX_ATTEMPTS = 3

#: 终态（这些状态的行不会再被认领，也不再需要心跳）
TERMINAL_STATUSES = frozenset({"done", "partially_done", "failed", "cancelled"})

#: 条目级终态（用于判断 job 是否可以收尾）
ITEM_TERMINAL = frozenset({"ingested", "scenes_done", "tagged", "failed", "skipped"})


# --------------------------------------------------------------------------- #
# 认领
# --------------------------------------------------------------------------- #

#: 认领后补写令牌（与 CLAIM_JOB_SQL 同一事务，认领即持有）
_CLAIM_TOKEN_SQL = """
UPDATE batch_jobs
   SET worker_id = %s, heartbeat_at = now(), attempts = attempts + 1
 WHERE id = %s
RETURNING id, up_mid, up_name, total_items, summary, priority, attempts, created_at
""".strip()

#: 定向认领（面板 kick 指定 job_id 时用）：同样带 SKIP LOCKED，抢不到就返回空
_CLAIM_JOB_BY_ID_SQL = """
UPDATE batch_jobs
   SET status = 'running', started_at = now()
 WHERE id = (
       SELECT id FROM batch_jobs
        WHERE id = %s AND status = 'pending'
              FOR UPDATE SKIP LOCKED
        LIMIT 1)
RETURNING id, up_name, total_items, summary
""".strip()

#: 按 `summary.kind` 定向认领（卡 t_10a51f8f：向量化 worker 只认领自己的 job）。
#:
#: **为什么必须过滤**：`batch_jobs` 里同时躺着 B 站/本地导入 job 与 embedding job。
#: 不过滤的话 embedding worker 会抢走一条导入 job 并把它写 done —— 用户眼里的
#: 「视频导入」任务凭空消失，而下载从来没发生。反向同理：导入 worker 也不该领 embedding。
_CLAIM_JOB_BY_KIND_SQL = """
UPDATE batch_jobs
   SET status = 'running', started_at = now()
 WHERE id = (
       SELECT id FROM batch_jobs
        WHERE status = 'pending' AND summary->>'kind' = %s
     ORDER BY priority DESC, created_at ASC, id ASC
         FOR UPDATE SKIP LOCKED
        LIMIT 1)
RETURNING id, up_name, total_items, summary
""".strip()


def claim_job(worker_id: str, *, job_id: int | None = None,
              kind: str | None = None) -> dict[str, Any] | None:
    """认领一个 pending job。没有可认领的行 → None（不是异常）。

    `job_id` 给了就只认领那一条（面板 kick 的定向路径）；`kind` 给了就只认领
    `summary->>'kind'` 等于它的那类作业（embedding worker 用，别抢导入 job）；
    都不给就按 `priority DESC, created_at ASC, id ASC` 取队首。三条路径都用 SKIP LOCKED。
    """
    if not worker_id:
        raise ValueError("claim_job 需要 worker_id（认领令牌不能为空）")
    if job_id:
        sql, params = _CLAIM_JOB_BY_ID_SQL, (job_id,)
    elif kind:
        sql, params = _CLAIM_JOB_BY_KIND_SQL, (kind,)
    else:
        sql, params = CLAIM_JOB_SQL, ()
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        if not row:
            conn.rollback()
            return None
        cur.execute(_CLAIM_TOKEN_SQL, (worker_id, int(row["id"])))
        claimed = cur.fetchone() or dict(row)
        conn.commit()
    out = dict(claimed)
    out["worker_id"] = worker_id
    return out


def claim_item(job_id: int) -> dict[str, Any] | None:
    """认领该 job 的下一个 pending 条目（`priority DESC, id ASC`，SKIP LOCKED）。

    认领即置 `downloading`：这是「在途」标记，worker 崩掉后 `reset_stale_items()` 靠它
    把半截条目放回 pending。不置位的话，被杀在 ffmpeg 中途的条目会永远停在 pending 之外
    的某个中间态（历史 job 就丢过片）。
    """
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(CLAIM_ITEM_SQL, (job_id,))
        item = cur.fetchone()
        if not item:
            conn.rollback()
            return None
        cur.execute(
            "UPDATE batch_job_items SET status='downloading', updated_at=now() WHERE id=%s",
            (int(item["id"]),),
        )
        conn.commit()
    return dict(item)


# --------------------------------------------------------------------------- #
# 心跳 / 状态 / 令牌
# --------------------------------------------------------------------------- #

def heartbeat(job_id: int, worker_id: str) -> bool:
    """写一次心跳。返回是否命中（False = 令牌已失效，调用方应停止执行）。"""
    try:
        with db.write_connect() as conn, conn.cursor() as cur:
            cur.execute(
                """UPDATE batch_jobs SET heartbeat_at = now()
                    WHERE id = %s AND worker_id = %s AND status = 'running'""",
                (job_id, worker_id),
            )
            hit = cur.rowcount > 0
            conn.commit()
        return hit
    except Exception as exc:  # noqa: BLE001 - 心跳失败不能打断执行
        logger.warning("heartbeat job=%s worker=%s 失败: %s", job_id, worker_id, exc)
        return False


def job_state(job_id: int) -> dict[str, Any] | None:
    """读 job 的队列相关字段（面板渲染 / worker 判取消都走这里）。"""
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT id, status, worker_id, attempts, started_at, finished_at,
                      heartbeat_at, total_items,
                      EXTRACT(epoch FROM (now() - heartbeat_at))::bigint AS heartbeat_age_sec
                 FROM batch_jobs WHERE id = %s""",
            (job_id,),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def owns(job_id: int, worker_id: str) -> bool:
    """令牌是否仍然有效（`running` 且 `worker_id` 是我）。"""
    st = job_state(job_id)
    return bool(st and st["status"] == "running" and st.get("worker_id") == worker_id)


def should_stop(job_id: int, worker_id: str) -> tuple[bool, str]:
    """worker 在每个条目边界问一次：还要不要继续？

    返回 `(停止?, 原因)`。原因取值：`cancelled` / `lost_ownership` / `gone` / `""`。
    「失去令牌」既覆盖 retry（面板把行改回 pending 并清空 worker_id），也覆盖被别的
    worker 回收后重新认领 —— 两种情况老 worker 都必须立刻停手，否则就是双跑。
    """
    st = job_state(job_id)
    if not st:
        return True, "gone"
    if st["status"] == "cancelled":
        return True, "cancelled"
    if st["status"] != "running":
        return True, "lost_ownership"
    if st.get("worker_id") not in (None, worker_id):
        return True, "lost_ownership"
    return False, ""


# --------------------------------------------------------------------------- #
# 终态写入（带令牌守卫）
# --------------------------------------------------------------------------- #

def finish_job(
    job_id: int,
    worker_id: str,
    status: str,
    *,
    error_reason: str | None = None,
    summary_patch: dict[str, Any] | None = None,
) -> bool:
    """把 job 落终态。**只有仍由我持有、且仍在 running 时才写**。

    返回 False 说明「不归我写」（已被取消 / 已被回收 / 别人接手）：调用方只需打日志，
    绝不能重试写入 —— 覆盖面板刚写的 cancelled 是本卡要消灭的典型幽灵写入。
    """
    if status not in TERMINAL_STATUSES:
        raise ValueError(f"finish_job 只接受终态 {sorted(TERMINAL_STATUSES)}，收到 {status!r}")
    patch = {k: v for k, v in (summary_patch or {}).items()}
    if error_reason:
        patch["error_reason"] = str(error_reason)[:500]
    sets = ["status = %s", "finished_at = now()", "heartbeat_at = now()"]
    params: list[Any] = [status]
    if patch:
        sets.append("summary = COALESCE(summary, '{}'::jsonb) || %s::jsonb")
        params.append(json.dumps(patch, ensure_ascii=False))
    params.extend([job_id, worker_id])
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            f"""UPDATE batch_jobs SET {', '.join(sets)}
                 WHERE id = %s AND worker_id = %s AND status = 'running'""",
            params,
        )
        ok = cur.rowcount > 0
        conn.commit()
    return ok


#: 条目状态 → 该状态要顺带写的时间戳列（**SQL 侧 now()**，不让调用方传字符串）
_ITEM_STATUS_STAMP = {
    "downloaded": "downloaded_at",
    "ingested": "ingested_at",
    "scenes_done": "scenes_done_at",
    "tagged": "tagged_at",
}


def update_item(item_id: int, status: str, **fields: Any) -> None:
    """写条目状态（`status` + 白名单列）。白名单而不是拼字符串：调用方传进来的是
    业务代码，不是 SQL 片段。时间戳列由状态自动带出，调用方不用管。
    """
    allowed = {"error_reason", "asset_id", "retry_count", "priority"}
    sets = ["status = %s", "updated_at = now()"]
    params: list[Any] = [status]
    stamp = _ITEM_STATUS_STAMP.get(status)
    if stamp:
        sets.append(f"{stamp} = now()")
    for key, value in fields.items():
        if key not in allowed:
            raise ValueError(f"update_item 不认识的列 {key!r}（白名单 {sorted(allowed)}）")
        sets.append(f"{key} = %s")
        params.append(value)
    params.append(item_id)
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE batch_job_items SET {', '.join(sets)} WHERE id = %s", params)
        conn.commit()


def item_counts(job_id: int) -> dict[str, int]:
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, count(*) AS n FROM batch_job_items WHERE job_id = %s GROUP BY status",
            (job_id,),
        )
        return {str(r["status"]): int(r["n"]) for r in cur.fetchall()}


def finalize_from_items(job_id: int, worker_id: str) -> bool:
    """条目都处理完了：按计数落终态（全失败→failed，有失败→partially_done，否则 done）。

    0 条目也走这里 → `done`（不能留 running；父卡已在建 job 时把「全 skipped」直接写 done，
    这条只是兜住 worker 侧漏网）。
    """
    counts = item_counts(job_id)
    failed = counts.get("failed", 0)
    done = sum(counts.get(s, 0) for s in ("ingested", "scenes_done", "tagged", "skipped"))
    if failed and done == 0:
        status = "failed"
        reason = f"全部 {failed} 个条目失败"
    elif failed:
        status = "partially_done"
        reason = f"{failed} 个条目失败（其余 {done} 个完成）"
    else:
        status = "done"
        reason = None
    return finish_job(job_id, worker_id, status, error_reason=reason,
                      summary_patch={"counts": counts})


# --------------------------------------------------------------------------- #
# 僵尸回收
# --------------------------------------------------------------------------- #

#: 心跳超时（含「从未写过心跳」的老行：用 started_at 兜底）
_RECLAIM_SQL = """
UPDATE batch_jobs
   SET status = CASE WHEN attempts >= %(max_attempts)s THEN 'failed' ELSE 'pending' END,
       worker_id = NULL,
       heartbeat_at = NULL,
       finished_at = CASE WHEN attempts >= %(max_attempts)s THEN now() ELSE NULL END,
       summary = CASE WHEN attempts >= %(max_attempts)s
                      THEN COALESCE(summary, '{}'::jsonb) || jsonb_build_object(
                             'error_reason', %(reason)s::text)
                      ELSE COALESCE(summary, '{}'::jsonb) || jsonb_build_object(
                             'reclaimed_at', now()::text,
                             'reclaim_reason', %(reason)s::text)
                 END
 WHERE status = 'running'
   AND (%(kind)s::text IS NULL OR summary->>'kind' = %(kind)s)
   AND COALESCE(heartbeat_at, started_at, now()) < now() - make_interval(secs => %(age)s)
RETURNING id, attempts, status
""".strip()


def reclaim_stale(*, older_than_sec: int = STALE_AFTER_SEC,
                  max_attempts: int = MAX_ATTEMPTS,
                  kind: str | None = None) -> list[dict[str, Any]]:
    """把心跳超时的 running 行回收（→ pending，超过重试上限 → failed）。

    回收顺带把该 job 卡在 `downloading` 的条目放回 `pending`：那条是「worker 正在处理」
    的在途标记，worker 已死就不会再有人推进它。

    `kind` 给定时只回收 `summary->>'kind'` 等于它的行（卡 t_203d84b1 #3）：embedding
    worker 启动时自愈，**不该替导入 worker 做决定** —— 它把导入 job 的 running 行放回
    pending，两边的重试计数与原因就互相污染了。
    """
    reason = f"worker 心跳超时（>{older_than_sec}s），已回收"
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(_RECLAIM_SQL, {"age": int(older_than_sec),
                                   "max_attempts": int(max_attempts),
                                   "kind": kind,
                                   "reason": reason})
        rows = [dict(r) for r in cur.fetchall()]
        if rows:
            ids = [int(r["id"]) for r in rows]
            cur.execute(
                """UPDATE batch_job_items SET status='pending', updated_at=now()
                    WHERE job_id = ANY(%s) AND status = 'downloading'""",
                (ids,),
            )
        conn.commit()
    for row in rows:
        logger.warning("回收僵尸 job %s（attempts=%s → %s）",
                       row["id"], row["attempts"], row["status"])
    return rows


#: 面板侧 watchdog：心跳超时的 running 行直接判 failed（与 worker 侧回收成 pending 不同）
_FAIL_STALE_SQL = """
UPDATE batch_jobs
   SET status = 'failed',
       finished_at = now(),
       summary = COALESCE(summary, '{}'::jsonb) || jsonb_build_object(
                     'error_reason', %(reason)s::text)
 WHERE status = 'running'
   AND COALESCE(heartbeat_at, started_at, now()) < now() - make_interval(secs => %(age)s)
RETURNING id, attempts
""".strip()


def fail_stale(*, older_than_sec: int = STALE_AFTER_SEC,
               prefix: str = "watchdog") -> list[dict[str, Any]]:
    """面板侧判定：心跳超时的 running 行 → failed（带原因）。

    和 `reclaim_stale()` 的区别是**语义**而不是 SQL：
      * `reclaim_stale()` 是 worker 启动时的自愈（→ pending，让下一个 worker 重跑）；
      * `fail_stale()` 是面板的告警面（→ failed，让用户/前端看到「这条死了」而不是
        「一直在排队」）。历史 watchdog 就是这个口径（超过 N 分钟无进展即 failed），
        保留它才不会让「卡死任务」在面板里显示成排队中。
    """
    reason = f"{prefix}: worker 心跳超时（>{older_than_sec}s 无心跳），判定已死"
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(_FAIL_STALE_SQL, {"age": int(older_than_sec), "reason": reason})
        rows = [dict(r) for r in cur.fetchall()]
        conn.commit()
    for row in rows:
        logger.warning("watchdog 判定 job %s failed（心跳超时）", row["id"])
    return rows


def reset_stale_items(job_id: int) -> int:
    """单个 job 内的在途条目回 pending（worker 认领后、开跑前调一次，断点续跑）。"""
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE batch_job_items SET status='pending', updated_at=now()
                WHERE job_id = %s AND status = 'downloading'""",
            (job_id,),
        )
        n = cur.rowcount
        conn.commit()
    return n


# --------------------------------------------------------------------------- #
# 观测面（面板渲染用；只读、不碰 systemd）
# --------------------------------------------------------------------------- #

def queue_depth() -> dict[str, int]:
    """队列水位：各状态行数。面板用它渲染「排队中 N / 运行中 M」。"""
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT status, count(*) AS n FROM batch_jobs GROUP BY status")
        return {str(r["status"]): int(r["n"]) for r in cur.fetchall()}


def worker_snapshot(*, limit: int = 20) -> dict[str, Any]:
    """当前有哪些 worker 在跑、心跳多久没动。

    `alive=False` 且 `heartbeat_age_sec > stale_after` 就是「worker 死了但还没被回收」，
    面板据此提示「等待回收」，而不是把任务显示成「正在跑」。
    """
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT id, status, worker_id, attempts,
                      EXTRACT(epoch FROM (now() - heartbeat_at))::bigint AS heartbeat_age_sec
                 FROM batch_jobs
                WHERE status = 'running'
             ORDER BY heartbeat_at DESC NULLS LAST, id DESC
                LIMIT %s""",
            (int(limit),),
        )
        rows = [dict(r) for r in cur.fetchall()]
    for row in rows:
        age = row.get("heartbeat_age_sec")
        row["alive"] = age is not None and int(age) <= STALE_AFTER_SEC
    return {"running": rows, "depth": queue_depth()}
