"""卡 t_5694992a：stats 快照刷新的**写路径**入口（一次性库/旧库上安全降级）。

正本 SQL 在 schema/042 的 `insp_refresh_stats()`；`panel.db` 自带一份
`_refresh_stats_quiet()`（模块内写函数用，避免环导入）。本模块给
scripts/* 的 worker 用 —— 它们已经 import panel，走这里能复用缓存失效逻辑。
"""
from __future__ import annotations

from typing import Any

from . import db


def refresh_stats(cur: Any) -> dict[str, int]:
    """在**调用方自己的写事务里**刷新 `insp_stats_snapshot`（卡 t_5694992a）。

    必须传调用方事务里的 cursor：快照与业务数据在**同一次 commit** 落地，
    读路径永远看到一致的一对（数据 N、水位 N），不会出现「先见数据后见水位」的窗口。

    一次性测试库 / 旧库没有 042 表 → psycopg 异常原样上抛。写路径的调用点
    都在「库是全量迁移过的」前提下工作（setup_db/migrate 会应用全部 schema/*）；
    但批量收尾处的兜底（refresh_stats_safe）允许吞掉它 —— 少一次刷新只是让
    水位滞后到下一次刷新，绝不让整批导入失败。
    """
    cur.execute("SELECT insp_refresh_stats()")
    row = cur.fetchone()
    payload = row[0] if row else None
    db.invalidate_stats_cache()
    return dict(payload or {})


def refresh_stats_safe() -> dict[str, int] | None:
    """独立短事务刷新；失败（表不存在/只读副本/瞬断）返回 None 不上抛。

    给「拿不准调用方是否已有事务」的收尾点用：宁可水位晚一拍，不许让导入
    /拆镜/打标因统计刷新失败而报错。
    """
    try:
        with db.write_connect() as conn, conn.cursor() as cur:
            return refresh_stats(cur)
    except Exception:  # noqa: BLE001 — 见 docstring：滞后可容忍，故障不可容忍
        return None
