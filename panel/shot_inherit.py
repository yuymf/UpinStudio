"""shot_inherit.py — 重跑拆镜时把旧镜的衍生数据继承到新镜上（卡 t_34e708f8）。

## 为什么需要

`scripts/scene_worker.py` 重跑一个资产是 `DELETE FROM shots WHERE asset_id=%s` +
整批 INSERT。`shots` 表上挂着 AI 标签、人脸、色卡、提示词、可用性、收藏，
还有外键级联的 `shot_embeddings` —— 全部随旧行一起消失。实测代价：本地层
91,561 镜的五类衍生数据被一次重跑清零，重打约 51 小时（1,800 镜/h）。

所以「继承」不是优化项：每次重跑拆镜都必须先把旧行读出来，按时间重叠搬到新行上。

## 匹配规则（两档，宁缺毋滥）

1. **精确匹配**：新旧镜 `(start_sec, end_sec)` 完全相同 → 整行衍生字段原样搬。
2. **重叠匹配**：边界变了 → 取时间重叠**最大**的旧镜，重叠 ≥ 新镜时长的
   `min_overlap`（默认 0.60）才搬。
3. 重叠不足 `min_overlap` → **不搬**，留空让管线重跑。
   搬错的标签比空标签更害人：语义搜索/人脸筛会给出错误结果，而空值至少是诚实的缺口。

## 不继承的字段（拆镜自己会重算）

`motion_value` / `motion_band`（本轮实测）、`keyframe_path` / `thumb_path` / `idx` /
`start_sec` / `end_sec` / `confidence` / `detector`，以及 `tags` 里的
`fps` / `dur_sec` / `subject_class` / `subject_subclass` / `media_type`
（这几个是拆镜时按本次检测结果写进去的，继承旧的会让镜头时长与标签打架）。
`tags` 的其余键（语义标签）全部继承。

## 一份实现

`match_shots()` / `merge_tags()` / `INHERIT_COLUMNS` 是唯一实现：
`scripts/scene_worker.py`（未来重跑）与 `scripts/recover_shot_derived.py`
（已丢失数据的回灌）都调它。别在别处再写一套匹配。
"""
from __future__ import annotations

from dataclasses import dataclass

#: 继承的 DB 列（只搬「描述画面内容」与「用户产生」的字段）
INHERIT_COLUMNS: tuple[str, ...] = (
    "model_version",
    "tagged_at",
    "schema_version",
    "has_face",
    "face_count",
    "usability",
    "sharpness_raw",
    "brightness",
    "saturation",
    "edge_density",
    "border_energy",
    "dominant_colors",
    "dominant_hex",
    "dominant_hue",
    "palette_source",
    "key_hex",
    "key_hue",
    "color_presence",
    "prompt_image",
    "prompt_video",
    "prompt_image_tpl",
    "prompt_video_tpl",
    "prompt_tpl_version",
    "tpl_rendered_key",
    "tpl_rendered_at",
    "is_favorite",
    "favorited_at",
)

#: `tags` 里由拆镜重算的键：继承时以**新值**为准，不许被旧值覆盖
RETAGGED_TAG_KEYS: tuple[str, ...] = (
    "fps",
    "dur_sec",
    "subject_class",
    "subject_subclass",
    "media_type",
)

#: 只描述「时间轴 / 用户意志」的列，与关键帧是哪一帧无关。
#: 帧被重抽过时**只搬这些**（`is_favorite` 是用户点的，不许因为重切丢掉）。
USER_COLUMNS: tuple[str, ...] = ("is_favorite", "favorited_at")

#: 只描述时间轴、不描述画面的 tags 键（帧换了也照搬）
TIMELINE_TAG_KEYS: frozenset[str] = frozenset({
    "fps", "dur_sec", "subject_class", "subject_subclass", "media_type",
    "transition", "camera_source", "camera_geo", "camera_geo_label",
    "motion_warning", "annotator", "prompt_version", "taxonomy_version",
    "schema_version", "tpl_rendered_key", "tpl_rendered_at",
    # 人工标注是用户意志，与帧无关
    "manual", "user_note", "subject_class_note",
})

#: 重叠匹配的默认门槛（占新镜时长的比例）
DEFAULT_MIN_OVERLAP = 0.60


@dataclass(frozen=True)
class Match:
    """一条新镜命中的旧镜。"""

    old_index: int
    kind: str          # "exact" | "overlap"
    ratio: float       # 交集 / 新镜时长；exact 恒为 1.0


def _q(value) -> float:
    """秒值归一到 3 位小数（DB 是 numeric(10,3)，拆镜侧是 float）。"""
    return round(float(value), 3)


def overlap_ratio(new: tuple[float, float], old: tuple[float, float]) -> float:
    """交集长度 / 新镜时长；无交集或新镜时长为 0 时返回 0。"""
    ns, ne = _q(new[0]), _q(new[1])
    os_, oe = _q(old[0]), _q(old[1])
    span = ne - ns
    if span <= 0:
        return 0.0
    inter = min(ne, oe) - max(ns, os_)
    return max(0.0, inter) / span


def match_shots(new_spans, old_spans, min_overlap: float = DEFAULT_MIN_OVERLAP):
    """给每条新镜找一条旧镜（找不到给 None）。

    - `new_spans` / `old_spans`：`[(start_sec, end_sec), ...]`
    - 返回与 `new_spans` 等长的列表，元素是 `Match` 或 `None`
    - 允许多条新镜命中同一条旧镜（一个旧镜被切成两半时，两半都继承它 ——
      它们本来描述的就是同一段画面）
    """
    result: list[Match | None] = []
    for i, span in enumerate(new_spans):
        best: Match | None = None
        for j, old in enumerate(old_spans):
            ratio = overlap_ratio(span, old)
            if ratio <= 0.0:
                continue
            if ratio == 1.0 and _q(span[0]) == _q(old[0]) and _q(span[1]) == _q(old[1]):
                best = Match(old_index=j, kind="exact", ratio=1.0)
                break                      # 精确匹配直接收工，不再找
            if best is None or ratio > best.ratio:
                best = Match(old_index=j, kind="overlap", ratio=ratio)
        if best is not None and best.kind == "overlap" and best.ratio < min_overlap:
            best = None                    # 门槛不够：宁可留空
        result.append(best)
    return result


def merge_tags(new_tags: dict | None, old_tags: dict | None) -> dict:
    """把旧 `tags` 的语义键并到新 `tags` 上；拆镜重算的键以新值为准。"""
    merged = dict(new_tags or {})
    for key, value in (old_tags or {}).items():
        if key in RETAGGED_TAG_KEYS:
            continue
        merged[key] = value
    return merged


#: 判断「旧行到底有没有东西可搬」时看的列。`schema_version`（0=从未打标）与
#: `is_favorite`（NOT NULL 布尔，恒有值）都不算内容，前者由 tagged_at 代表、后者单独判真。
_CONTENT_COLUMNS: tuple[str, ...] = tuple(
    c for c in INHERIT_COLUMNS if c not in ("schema_version", "is_favorite"))


def carries_data(row: dict) -> bool:
    """旧行是否真的有可继承的衍生数据（全空就没什么可搬，别记成「已继承」）。"""
    if row.get("tagged_at") is not None:
        return True
    if row.get("is_favorite"):
        return True
    return any(row.get(col) is not None for col in _CONTENT_COLUMNS)


def inherit_row(new_row: dict, old_row: dict) -> dict:
    """把旧行可继承的列写进新行字典（返回新字典，不改入参）。"""
    out = dict(new_row)
    for col in INHERIT_COLUMNS:
        out[col] = old_row.get(col)
    out["tags"] = merge_tags(new_row.get("tags"), old_row.get("tags"))
    return out


def inherit_timeline_only(new_row: dict, old_row: dict) -> dict:
    """关键帧被重抽过（锚点变了/帧被换）时**只搬时间轴与用户意志**。

    为什么不能整行搬：`tags.frame` / `description` / `semantic_tags` / `mood` 这些是
    VLM 看着**某一帧**写出来的；`brightness` / `dominant_hex` / `has_face` 也是从那一帧
    算出来的。帧换了还照搬，等于把 A 帧的描述挂在 B 帧的画面上 —— 界面、语义搜索、
    人脸筛全部给出错误结果，而 `schema_version` 一起被搬成 2 ⇒ 打标器永不重打，
    错的东西会一直躺在库里（实测 836 个重切资产、189,128 条命中）。

    搬的只有：`is_favorite` / `favorited_at`（用户点的）、以及 tags 里只描述时间轴的键。
    `schema_version` 一律回 0 —— 这正是「请重打」的信号。
    """
    out = dict(new_row)
    for col in USER_COLUMNS:
        out[col] = old_row.get(col)
    merged = dict(new_row.get("tags") or {})
    for key, value in (old_row.get("tags") or {}).items():
        if key in TIMELINE_TAG_KEYS and key not in RETAGGED_TAG_KEYS:
            merged[key] = value
    merged["schema_version"] = 0
    out["tags"] = merged
    out["schema_version"] = 0
    return out



def summarize(matches, old_rows) -> dict:
    """统计用：三档计数 + 各档里旧行真正带数据的条数。"""
    stats = {"exact": 0, "overlap": 0, "below_threshold": 0, "unmatched": 0,
             "with_data": 0, "matched_without_data": 0}
    for match in matches:
        if match is None:
            stats["unmatched"] += 1
            continue
        stats[match.kind] += 1
        if carries_data(old_rows[match.old_index]):
            stats["with_data"] += 1
        else:
            stats["matched_without_data"] += 1
    return stats
