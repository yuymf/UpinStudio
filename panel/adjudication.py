"""广告人工裁决队列（卡 t_44be9bc4）：取数 + 裁决写入。

**为什么单独一个模块**：`panel/commercial.py` 是判据正本（纯函数、无 DB 依赖，被
`scripts/review_commercial_signals.py` 与收录期拦截共用）；本模块是**裁决页的取数口
与写路径**，只做三件事：

1. 用同一份判据（`commercial.scan()`）扫全库得到候选行 —— 判据不许抄第二份；
2. 把人工裁决账本（`asset_adjudications`，schema/037）与资产实时隔离位
   （`assets.quality_status` / `reject_reason`）合进每一行；
3. 裁决写入：是广告 = 隔离位 + 账本；放行 = 只写账本（资产留在主库）；
   撤销 = 删账本 + 把「因商业被判掉」的资产放回主库。**任何路径都不删资产行、
   不碰原片文件**（用户铁律：禁破坏性删除）。

**进度口径（`已裁决 N / 104`）**：只算「人已经点过」的 ——
`adjudications.decision IS NOT NULL` 或「资产被 rejected 且 reason code 是商业类」。
`pending_review`（收录期机器前置挂起）**不算**已裁决：那是等人判的，不是判完了。

**为什么扫描不落盘成表**：判据读 `assets.transcript_text/srt` 三列，786 条素材的
纯正则扫描是毫秒级；把它物化成表就多一份会漂的副本（父卡的 CSV 是**证据快照**，
不是运行时数据源）。这里 60 秒 TTL 缓存只为同一页面连点时的重复扫描，写路径会
主动失效缓存，不牺牲正确性。
"""

from __future__ import annotations

import time
from typing import Any

from . import commercial, db, usability

#: 账本里允许的人工裁决取值（与 schema/037 的 CHECK 逐字相同）
DECISIONS: tuple[str, ...] = ("commercial", "not_commercial", "hold")

#: 候选行的扫描缓存（只缓存「判据结果」，不缓存裁决状态：后者每请求现读）
_CACHE: dict[str, Any] = {"at": 0.0, "rows": None}
CACHE_TTL = 60.0

#: 商业类 reject code：这两种都算「人/机器因商业原因把它隔离了」
COMMERCIAL_CODES: tuple[str, ...] = ("commercial", "sponsor_segment")

#: 每行状态 → 界面文案（裁决页与 API 共用，别在模板里再抄一份）
#: 键是**界面状态**，不是账本受控取值：`commercial`/`not_commercial`/`hold` 是库里的
#: 字段值，直接当前端键会让页面把英文枚举显示给用户
#: （实测踩过：判完广告状态标变成了字面串 `commercial`）。
STATE_LABELS: dict[str, str] = {
    "pending": "待裁决",
    "rejected": "已隔离",
    "allowed": "已放行",
    "held": "暂缓",
    "machine_hold": "前置挂起",
}

#: 账本受控取值 → 界面状态键（单向映射；反向不成立：隔离位还有历史来源）
DECISION_STATE: dict[str, str] = {
    "commercial": "rejected",
    "not_commercial": "allowed",
    "hold": "held",
}


class BadDecision(ValueError):
    """账本写入词表外的取值。应用层先拦（400），库层 CHECK 是第二道。"""


def validate_decision(decision: str) -> str:
    value = (decision or "").strip().lower()
    if value not in DECISIONS:
        raise BadDecision(
            f"decision={decision!r} 不在受控取值里（可用：{', '.join(DECISIONS)}）"
        )
    return value


def invalidate_cache() -> None:
    _CACHE["at"] = 0.0
    _CACHE["rows"] = None


def _scan_sql() -> str:
    """候选扫描的取数 SQL。只读三列文本 + 元信息，零新算力。"""
    return """
        select a.id, a.title, a.source, a.bvid, a.origin_url, a.duration_sec,
               a.transcript_text, a.transcript_srt,
               (select count(*) from shots s where s.asset_id = a.id) as shot_count
          from assets a
         order by a.id
    """


def _base_rows() -> list[dict[str, Any]]:
    """全库扫描 → 候选（判据正本 `commercial.scan`）。带 TTL 缓存。"""
    now = time.time()
    cached = _CACHE.get("rows")
    if cached is not None and now - float(_CACHE.get("at") or 0.0) < CACHE_TTL:
        return cached
    out: list[dict[str, Any]] = []
    for a in db._fetch_all(_scan_sql()):
        text = a.get("transcript_text") or ""
        title = (a.get("title") or "").strip()
        if not text.strip() and not title:
            continue
        res = commercial.scan(text, srt=a.get("transcript_srt"), title=title)
        if res["tier"] == "clear":
            continue
        duration = a.get("duration_sec")
        located = res["located_sec"] or 0.0
        share = round(located * 100.0 / float(duration), 1) if duration else None
        out.append({
            "asset_id": int(a["id"]),
            "title": title or "(无标题)",
            "source": a.get("source") or "",
            "bvid": a.get("bvid") or "",
            "url": a.get("origin_url") or "",
            "duration_sec": float(duration) if duration is not None else None,
            "shot_count": int(a.get("shot_count") or 0),
            "hits": int(res["hits"]),
            "title_hits": int(res["title_hits"]),
            "density_per_1k": float(res["density_per_1k"]),
            "terms": list(res["terms_json"]),          # [(词, 词频), ...]
            "located_sec": float(located),
            "located_cues": int(res["located_cues"]),
            "first_sec": res["first_sec"],
            "last_sec": res["last_sec"],
            "srt_parsed": bool(res["srt_parsed"]),
            "transcript_chars": int(res["transcript_chars"]),
            "tier": res["tier"],
            # 可疑度排序键：strong 优先，再按密度、命中数、可定位秒数降序
            "suspicion": (0 if res["tier"] == "strong" else 1,
                          -float(res["density_per_1k"]), -int(res["hits"]),
                          -float(located), int(a["id"])),
            "located_share_pct": share,
        })
    _CACHE["rows"] = out
    _CACHE["at"] = now
    return out


def _live_state() -> dict[int, dict[str, Any]]:
    """每个资产当前的隔离位与人工裁决（一次查询拿全，不做 N+1）。"""
    rows = db._fetch_all(
        """
        select a.id,
               a.quality_status,
               a.reject_reason,
               d.decision as adjudication,
               d.decided_at
          from assets a
          left join asset_adjudications d on d.asset_id = a.id
        """
    )
    return {int(r["id"]): dict(r) for r in rows}


def row_state(quality_status: str | None, reject_reason: str | None,
              adjudication: str | None) -> tuple[str, bool]:
    """一行候选 → (状态键, 是否已裁决)。

    口径（与模块 docstring 一致，改这里等于改进度条）：
      * 账本有值 → 直接按账本（commercial=已隔离 / not_commercial=已放行 / hold=暂缓）；
      * 资产 rejected 且 reason code 属商业类 → 已隔离（父卡脚本/接口判掉的，历史也认）；
      * 资产 pending_review 且商业码 → 前置挂起（机器挂的，**不算**人已裁决）；
      * 其它 → 待裁决。
    """
    code = usability.reason_code(reject_reason)
    if adjudication in DECISION_STATE:
        return DECISION_STATE[adjudication], True
    if quality_status == "rejected" and code in COMMERCIAL_CODES:
        return "rejected", True
    if quality_status == "pending_review" and code in COMMERCIAL_CODES:
        return "machine_hold", False
    return "pending", False


def queue() -> dict[str, Any]:
    """裁决页/接口的完整数据：候选行（按可疑度排序）+ 进度汇总。"""
    state = _live_state()
    rows: list[dict[str, Any]] = []
    for base in _base_rows():
        live = state.get(base["asset_id"]) or {}
        status = live.get("quality_status")
        reason = live.get("reject_reason")
        adj = live.get("adjudication")
        state_key, adjudicated = row_state(status, reason, adj)
        row = dict(base)
        row.update({
            "quality_status": status,
            "reject_reason": reason,
            "adjudication": adj,
            "decided_at": live.get("decided_at"),
            "state": state_key,
            "state_label": STATE_LABELS.get(state_key, state_key),
            "adjudicated": adjudicated,
        })
        rows.append(row)
    rows.sort(key=lambda r: r["suspicion"])
    total = len(rows)
    adjudicated = sum(1 for r in rows if r["adjudicated"])
    summary = {
        "total": total,
        "adjudicated": adjudicated,
        "pending": total - adjudicated,
        "rejected": sum(1 for r in rows if r["state"] == "rejected"),
        "allowed": sum(1 for r in rows if r["state"] == "allowed"),
        "held": sum(1 for r in rows if r["state"] == "held"),
        "machine_hold": sum(1 for r in rows if r["state"] == "machine_hold"),
    }
    return {"rows": rows, "summary": summary}


def _candidate_ids() -> set[int]:
    return {int(r["asset_id"]) for r in _base_rows()}


def set_decision(asset_id: int, decision: str | None) -> dict[str, Any] | None:
    """写入/撤销一条人工裁决。返回该资产最新状态；资产不存在 → None。

    `decision=None` = 撤销：删账本；若资产正因商业被判掉，同时放回主库
    （rejected→accepted）。**不动 shots、不动文件、不删资产行。**
    """
    aid = int(asset_id)
    if decision is None:
        with db.write_connect() as conn, conn.cursor() as cur:
            cur.execute("select id, quality_status, reject_reason from assets where id = %(id)s",
                        {"id": aid})
            row = cur.fetchone()
            if row is None:
                conn.rollback()
                return None
            cur.execute("delete from asset_adjudications where asset_id = %(id)s", {"id": aid})
            restored = False
            if (row["quality_status"] == "rejected"
                    and usability.reason_code(row["reject_reason"]) in COMMERCIAL_CODES):
                cur.execute(
                    """update assets set quality_status = 'accepted', reject_reason = null
                        where id = %(id)s""",
                    {"id": aid},
                )
                restored = True
            conn.commit()
        invalidate_cache()
        live = _live_state().get(aid) or {}
        state_key, adjudicated = row_state(live.get("quality_status"),
                                           live.get("reject_reason"), None)
        return {"asset_id": aid, "decision": None, "restored": restored, "changed": True,
                "state": state_key, "state_label": STATE_LABELS.get(state_key, state_key),
                "adjudicated": adjudicated}

    value = validate_decision(decision)
    if aid not in _candidate_ids():
        # 只允许对**当前候选**裁决：裁决页不是「任意资产改状态」的后门
        return None
    if value == "commercial":
        out = db.set_asset_quality(
            aid, "rejected",
            usability.compose_reject_reason("commercial", "人工裁决"),
        )
        if out is None:
            return None
    elif value == "not_commercial":
        # 放行 = 回主库（含把机器前置挂起的那条放出来）；已 accepted 的幂等不动
        with db.write_connect() as conn, conn.cursor() as cur:
            cur.execute("select quality_status from assets where id = %(id)s", {"id": aid})
            row = cur.fetchone()
            if row is None:
                conn.rollback()
                return None
            if row["quality_status"] in ("rejected", "pending_review"):
                cur.execute(
                    """update assets set quality_status = 'accepted', reject_reason = null
                        where id = %(id)s""",
                    {"id": aid},
                )
            conn.commit()
    # 账本 upsert（commercial / not_commercial / hold 都留痕，供进度与撤销）
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            insert into asset_adjudications (asset_id, decision, decided_at)
            values (%(id)s, %(d)s, now())
            on conflict (asset_id) do update
               set decision = excluded.decision, decided_at = excluded.decided_at
            """,
            {"id": aid, "d": value},
        )
        conn.commit()
    invalidate_cache()
    state = _live_state().get(aid) or {}
    state_key, adjudicated = row_state(state.get("quality_status"),
                                       state.get("reject_reason"), value)
    return {
        "asset_id": aid,
        "decision": value,
        "quality_status": state.get("quality_status"),
        "reject_reason": state.get("reject_reason"),
        "state": state_key,
        "state_label": STATE_LABELS.get(state_key, state_key),
        "adjudicated": adjudicated,
        "changed": True,
    }
