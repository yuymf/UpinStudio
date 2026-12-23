"""博主专柜「拉片报告」：把某个 UP 主的镜头语法压成一屏统计指纹。

**零新算力**：本模块只 SELECT `shots` 表里**已经存在**的列，不触发任何 VLM / GPU
任务，不写库，不需要重跑打标。

**`f_rhythm` 已判死，别再救它**（卡 t_b0a39439）：实测 `shots.f_rhythm` 覆盖
**0 / 173,962**（全 NULL），救它要重跑 17 万镜的 VLM 打标。因此本模块

* **不读** `f_rhythm`；
* **不为**它建 UI / 筛选器 / 空占位；
* 节奏维度一律用**可直接算**的统计量表达：切点密度（每分钟切点数）、平均镜长、
  镜长方差、长镜占比、运动量分布。

**一句话结论由规则生成，不用 LLM**：同一份数据永远得到同一句话，可复现、可单测
（见 `tests/test_author_fingerprint_t_b0a39439.py`）。

口径（全部可在 SQL 里逐位复核）：

* 切点密度 = 镜数 ÷ (总镜头时长 / 60)，即「每分钟切几个点」；
* 平均镜长 / 方差 = `avg(dur_sec)` / `var_samp(dur_sec)`；
* 长镜占比 = `dur_sec > 8` 的镜数 ÷ 镜数；
* 景别 / 运镜 / 情绪 top-3 的百分比 = 该值镜数 ÷ **该维度的有效覆盖数**
  （各维度覆盖率不同，所以每个分组单独标注覆盖率，不用全量镜数当分母）；
* 调色板色块 = `dominant_hex` 的**真实色值**。`dominant_hex` 是逐镜平均色，几乎
  连续（单 UP 主 4.8 万个不同取值），所以先按 RGB 64 级网格分「色格」，取占镜数
  最多的 6 格；每格的代表色是**该格内离格均值最近的真实 `dominant_hex`**（不是
  编出来的色卡），占比是整格占比。
"""

from __future__ import annotations

import datetime as _dt
from typing import Any

from . import db

#: 时长分桶（与卡 t_b0a39439 的数据口径一致：<2s / 2–8s / >8s）
DUR_BUCKETS: tuple[tuple[str, float, float | None], ...] = (
    ("<2s", 0.0, 2.0),
    ("2–8s", 2.0, 8.0),
    (">8s", 8.0, None),
)

#: 冷暖划分（`hue_bucket` 词表 14 值全覆盖；yellow-green 归暖、green 归冷，
#: neutral / magenta / NULL 归中性）
WARM_BUCKETS = frozenset({"red", "orange", "yellow", "rose", "yellow-green"})
COOL_BUCKETS = frozenset({"azure", "cyan", "blue", "violet", "spring-green", "green"})

#: 调色板取几块 / 色格量化步长（每通道 4 级 → 64 个色格）
PALETTE_SIZE = 6
COLOR_BIN = 64

#: 语法维度的中文名（模板与 Markdown 导出共用）
DIM_LABELS: dict[str, str] = {
    "shot_scale": "景别",
    "camera": "运镜",
    "mood_primary": "情绪",
}

#: 各维度的「无值」占位，统计时剔除
_EMPTY_VALUES = frozenset({"", "none", "None", "null"})

_MOTION_LABELS = {
    "strong": "强",
    "subtle": "轻微",
    "still": "静止",
    "unverified": "未标注",
}

#: 色格量化（SQL 片段，配合 `_BIN_SQL` 里的 `hex` 列用）
_BIN_SQL = f"""
    ('x'||substr(hex, 2, 2))::bit(8)::int / {COLOR_BIN} as br,
    ('x'||substr(hex, 4, 2))::bit(8)::int / {COLOR_BIN} as bg,
    ('x'||substr(hex, 6, 2))::bit(8)::int / {COLOR_BIN} as bb
"""


def _predicate(view: str, key: str) -> str:
    """专柜谓词：与 `db.list_assets_for_shelf()` 同口径（同一 UP 主的整片书架）。"""
    v = (view or "").strip().lower()
    if v != "author":
        raise ValueError(f"拉片报告只支持 author 专柜，收到 {view!r}")
    return f"{db.AUTHOR_EXPR} = %(key)s"


def _pct(part: float, whole: float) -> float:
    return (part / whole * 100.0) if whole else 0.0


def _dist(raw: dict[str, Any] | None) -> dict[str, int]:
    """jsonb 分布 → `{value: count}`，剔掉空值占位。"""
    out: dict[str, int] = {}
    for k, v in (raw or {}).items():
        if k in _EMPTY_VALUES:
            continue
        out[str(k)] = int(v)
    return out


def _top(dist: dict[str, int], n: int = 3) -> list[dict[str, Any]]:
    """分布 → top-N，百分比按**该维度覆盖数**算（各维度覆盖率不同）。"""
    total = sum(dist.values())
    rows = sorted(dist.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
    return [
        {"key": k, "label": k, "count": int(c), "pct": round(_pct(c, total), 1)}
        for k, c in rows
    ]


def _labels() -> dict[tuple[str, str], str]:
    try:
        return db.taxonomy_labels()
    except Exception:  # noqa: BLE001 —— 词表读失败不该让整页 503，退回原始值
        return {}


def shelf_fingerprint(view: str, key: str) -> dict[str, Any] | None:
    """取某个博主专柜的拉片指纹。无镜头时返回 None（模板据此整块不渲染）。"""
    pred = _predicate(view, key)
    params = {"key": key}

    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            with base as materialized (
                select s.dur_sec, s.motion_band, s.hue_bucket,
                       s.f_shot_scale, s.f_camera, s.f_mood_primary,
                       s.dominant_hex
                  from shots s
                  join assets a on a.id = s.asset_id
                  left join up_videos u on u.bvid = a.bvid
                 where {pred}
            ),
            dist as (
                select (select coalesce(jsonb_object_agg(k, n), '{{}}'::jsonb)
                          from (select motion_band k, count(*) n from base
                                 where motion_band is not null group by 1) t) as motion,
                       (select coalesce(jsonb_object_agg(k, n), '{{}}'::jsonb)
                          from (select hue_bucket k, count(*) n from base
                                 where hue_bucket is not null group by 1) t) as hue,
                       (select coalesce(jsonb_object_agg(k, n), '{{}}'::jsonb)
                          from (select f_shot_scale k, count(*) n from base
                                 where f_shot_scale is not null group by 1) t) as shot_scale,
                       (select coalesce(jsonb_object_agg(k, n), '{{}}'::jsonb)
                          from (select f_camera k, count(*) n from base
                                 where f_camera is not null group by 1) t) as camera,
                       (select coalesce(jsonb_object_agg(k, n), '{{}}'::jsonb)
                          from (select f_mood_primary k, count(*) n from base
                                 where f_mood_primary is not null group by 1) t) as mood
            )
            select (select count(*) from base) as n_shots,
                   (select coalesce(sum(dur_sec), 0) from base) as total_dur,
                   (select coalesce(avg(dur_sec), 0) from base) as avg_dur,
                   (select coalesce(var_samp(dur_sec), 0) from base) as var_dur,
                   (select coalesce(stddev_samp(dur_sec), 0) from base) as sd_dur,
                   (select count(*) from base where dur_sec < 2) as dur_lt2,
                   (select count(*) from base where dur_sec >= 2 and dur_sec <= 8) as dur_mid,
                   (select count(*) from base where dur_sec > 8) as dur_gt8,
                   (select count(*) from base where dur_sec is null) as dur_missing,
                   (select count(*) from base where dominant_hex is not null) as palette_covered,
                   (select count(*) from base
                     where dominant_hex ~ '^#[0-9a-f]{{6}}$') as palette_valid,
                   dist.motion, dist.hue, dist.shot_scale, dist.camera, dist.mood
              from dist
            """,
            params,
        )
        agg = cur.fetchone()
        n_shots = int(agg["n_shots"] or 0)
        if not n_shots:
            return None

        # ---- 调色板：真实色值 → RGB 64 级色格 → 每格取「离格均值最近的真实色值」----
        cur.execute(
            f"""
            with base as materialized (
                select s.dominant_hex as hex
                  from shots s
                  join assets a on a.id = s.asset_id
                  left join up_videos u on u.bvid = a.bvid
                 where {pred} and s.dominant_hex ~ '^#[0-9a-f]{{6}}$'
            ),
            binned as (
                select hex,
                       ('x'||substr(hex, 2, 2))::bit(8)::int as r,
                       ('x'||substr(hex, 4, 2))::bit(8)::int as g,
                       ('x'||substr(hex, 6, 2))::bit(8)::int as b,
                       {_BIN_SQL}
                  from base
            ),
            hexcount as (
                select br, bg, bb, hex, count(*) as n,
                       min(r) as r, min(g) as g, min(b) as b
                  from binned group by br, bg, bb, hex
            ),
            binmean as (
                select br, bg, bb, count(*) as fam_n,
                       avg(r) as mr, avg(g) as mg, avg(b) as mb
                  from binned group by br, bg, bb
            ),
            picked as (
                select distinct on (hc.br, hc.bg, hc.bb)
                       hc.br, hc.bg, hc.bb, hc.hex, hc.n, bm.fam_n,
                       (hc.r - bm.mr) * (hc.r - bm.mr)
                     + (hc.g - bm.mg) * (hc.g - bm.mg)
                     + (hc.b - bm.mb) * (hc.b - bm.mb) as dist
                  from hexcount hc
                  join binmean bm on bm.br = hc.br and bm.bg = hc.bg and bm.bb = hc.bb
                 order by hc.br, hc.bg, hc.bb, dist asc, hc.n desc, hc.hex asc
            )
            select hex, n, fam_n,
                   round(fam_n * 100.0 / (select count(*) from base), 1) as fam_pct
              from picked
             order by fam_n desc, br desc, bg desc, bb desc
             limit {PALETTE_SIZE}
            """,
            params,
        )
        swatches = [
            {
                "hex": r["hex"],
                "count": int(r["fam_n"]),
                "family_count": int(r["n"]),
                "pct": float(r["fam_pct"] or 0.0),
            }
            for r in cur.fetchall()
        ]

    total_dur = float(agg["total_dur"] or 0)
    avg_dur = float(agg["avg_dur"] or 0)
    var_dur = float(agg["var_dur"] or 0)
    sd_dur = float(agg["sd_dur"] or 0)
    dur_lt2 = int(agg["dur_lt2"] or 0)
    dur_mid = int(agg["dur_mid"] or 0)
    dur_gt8 = int(agg["dur_gt8"] or 0)
    dur_missing = int(agg["dur_missing"] or 0)
    dur_total = max(1, n_shots - dur_missing)
    cuts_per_min = (n_shots * 60.0 / total_dur) if total_dur > 0 else 0.0

    duration = [
        {"label": label, "count": cnt, "pct": round(_pct(cnt, dur_total), 1)}
        for (label, _lo, _hi), cnt in zip(DUR_BUCKETS, (dur_lt2, dur_mid, dur_gt8))
    ]

    motion = _dist(agg["motion"])
    motion_rows = _top(motion, 3)
    for r in motion_rows:
        r["label"] = _MOTION_LABELS.get(r["key"], r["key"])

    labels = _labels()
    grammar: dict[str, Any] = {}
    for dim, agg_key in (("shot_scale", "shot_scale"), ("camera", "camera"),
                         ("mood_primary", "mood")):
        dist = _dist(agg[agg_key])
        covered = sum(dist.values())
        rows = _top(dist, 3)
        for r in rows:
            r["label"] = labels.get((dim, r["key"]), r["key"])
        grammar[dim] = {
            "label": DIM_LABELS[dim],
            "covered": covered,
            "coverage_pct": round(_pct(covered, n_shots), 1),
            "rows": rows,
        }

    hue = _dist(agg["hue"])
    warm = sum(v for k, v in hue.items() if k in WARM_BUCKETS)
    cool = sum(v for k, v in hue.items() if k in COOL_BUCKETS)
    hue_total = sum(hue.values())
    neutral = hue_total - warm - cool
    warm_pct = round(_pct(warm, hue_total), 1)
    cool_pct = round(_pct(cool, hue_total), 1)
    neutral_pct = round(_pct(neutral, hue_total), 1)
    if warm_pct >= cool_pct + 8:
        tone = "暖色"
    elif cool_pct >= warm_pct + 8:
        tone = "冷色"
    else:
        tone = "中性色"
    tone_label = f"{tone}（中性占 {neutral_pct:.1f}%）" if neutral_pct >= 50 else tone

    fp: dict[str, Any] = {
        "view": view,
        "key": key,
        "author": key,
        "n_shots": n_shots,
        "total_dur_sec": round(total_dur, 1),
        "footage_min": round(total_dur / 60.0, 2),
        "cuts_per_min": round(cuts_per_min, 1),
        "avg_dur": round(avg_dur, 2),
        "var_dur": round(var_dur, 2),
        "sd_dur": round(sd_dur, 2),
        "long_ratio": round(_pct(dur_gt8, dur_total), 1),
        "duration": duration,
        "motion": {
            "rows": motion_rows,
            "covered": sum(motion.values()),
            "coverage_pct": round(_pct(sum(motion.values()), n_shots), 1),
        },
        "grammar": grammar,
        "palette": {
            "swatches": swatches,
            "covered": int(agg["palette_covered"] or 0),
            "valid": int(agg["palette_valid"] or 0),
            "coverage_pct": round(_pct(int(agg["palette_valid"] or 0), n_shots), 1),
        },
        "tone": {
            "verdict": tone,
            "label": tone_label,
            "warm_pct": warm_pct,
            "cool_pct": cool_pct,
            "neutral_pct": neutral_pct,
            "covered": hue_total,
            "coverage_pct": round(_pct(hue_total, n_shots), 1),
        },
        "generated_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        # f_rhythm 判死：这里没有、也不该有 rhythm 维度。节奏 = 上面那些统计量。
    }
    fp["conclusion"] = conclusion(fp)
    return fp


def conclusion(fp: dict[str, Any]) -> str:
    """**规则**生成一句话结论（不用 LLM，可复现、可单测）。

    句式：`<节奏>（以 <时长主力桶> 为主）的<景别 top-1>为主，<冷暖>，<运动强度>（<切点密度> 切/分）`。
    """
    cpm = float(fp.get("cuts_per_min") or 0)
    if cpm >= 30:
        pace = "极快切"
    elif cpm >= 18:
        pace = "快切"
    elif cpm >= 8:
        pace = "常规节奏"
    else:
        pace = "慢剪"

    duration = fp.get("duration") or []
    top_bucket = max(duration, key=lambda d: d["count"]) if duration else None
    bucket_label = top_bucket["label"] if top_bucket else "—"
    if bucket_label == "<2s":
        pace_word = f"{pace}（以 <2s 短镜为主）"
    elif bucket_label == ">8s":
        pace_word = f"{pace}（以 >8s 长镜为主）"
    else:
        pace_word = f"{pace}（以 2–8s 中镜为主）"

    scale_rows = (fp.get("grammar", {}).get("shot_scale", {}) or {}).get("rows") or []
    scale_label = scale_rows[0]["label"] if scale_rows else "景别未标注"

    tone = (fp.get("tone") or {}).get("verdict") or "中性色"

    motion_rows = (fp.get("motion") or {}).get("rows") or []
    motion_label = motion_rows[0]["label"] if motion_rows else "未标注"

    return f"{pace_word}的{scale_label}为主，{tone}，运动{motion_label}（{cpm:.1f} 切/分）"


def render_markdown(fp: dict[str, Any]) -> str:
    """拉片报告纯文本版（丢进 Obsidian 就能用）。"""
    lines: list[str] = []
    lines.append(f"# 拉片报告 · {fp['author']}")
    lines.append("")
    lines.append(f"> {fp['conclusion']}")
    lines.append("")
    lines.append(
        f"> 样本 {fp['n_shots']:,} 镜 · 素材 {fp['footage_min']:.2f} 分钟 · "
        f"生成于 {fp['generated_at']}"
    )
    lines.append(">")
    lines.append(
        "> 数据源：`shots` 表现成字段统计（`dur_sec` / `f_shot_scale` / `f_camera` / "
        "`f_mood_primary` / `motion_band` / `dominant_hex`），零新算力。"
    )
    lines.append("")

    lines.append("## 节奏")
    lines.append("")
    lines.append("| 指标 | 数值 |")
    lines.append("| --- | --- |")
    lines.append(f"| 切点密度 | {fp['cuts_per_min']:.1f} 切/分 |")
    lines.append(f"| 平均镜长 | {fp['avg_dur']:.2f} s |")
    lines.append(f"| 镜长方差 | {fp['var_dur']:.2f} s²（σ {fp['sd_dur']:.2f} s） |")
    lines.append(f"| 长镜（>8s）占比 | {fp['long_ratio']:.1f}% |")
    lines.append("")
    lines.append("| 时长分桶 | 占比 | 镜数 |")
    lines.append("| --- | --- | --- |")
    for d in fp["duration"]:
        lines.append(f"| {d['label']} | {d['pct']:.1f}% | {d['count']:,} |")
    lines.append("")
    lines.append("| 运动强度 | 占比 | 镜数 |")
    lines.append("| --- | --- | --- |")
    for r in (fp["motion"]["rows"] or []):
        lines.append(f"| {r['label']} | {r['pct']:.1f}% | {r['count']:,} |")
    lines.append("")

    lines.append("## 语法")
    lines.append("")
    for dim in ("shot_scale", "camera", "mood_primary"):
        g = fp["grammar"][dim]
        lines.append(f"### {g['label']}（覆盖 {g['covered']:,} 镜 · {g['coverage_pct']:.1f}%）")
        lines.append("")
        lines.append(f"| {g['label']} | 占比 | 镜数 |")
        lines.append("| --- | --- | --- |")
        for r in g["rows"]:
            lines.append(f"| {r['label']} | {r['pct']:.1f}% | {r['count']:,} |")
        lines.append("")

    lines.append("## 调色")
    lines.append("")
    lines.append(f"冷暖倾向：**{fp['tone']['label']}**")
    lines.append("")
    lines.append(
        f"暖 {fp['tone']['warm_pct']:.1f}% · 冷 {fp['tone']['cool_pct']:.1f}% · "
        f"中性 {fp['tone']['neutral_pct']:.1f}%"
    )
    lines.append("")
    lines.append("| 主色块（真实 dominant_hex） | 占比 | 镜数 |")
    lines.append("| --- | --- | --- |")
    for s in fp["palette"]["swatches"]:
        lines.append(f"| `{s['hex']}` | {s['pct']:.1f}% | {s['count']:,} |")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(
        "口径：切点密度 = 镜数 ÷ (总镜头时长/60)；平均镜长 / 方差 = `avg/var_samp(dur_sec)`；"
        "长镜 = `dur_sec > 8`；语法百分比按各维度有效覆盖数为分母；"
        "色块是 DB 里的真实 `dominant_hex`（RGB 64 级色格内离格均值最近的取值），不是近似色卡。"
    )
    lines.append("")
    return "\n".join(lines)
