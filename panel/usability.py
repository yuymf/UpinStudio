"""素材面策略：「可用素材」闸门 + reject 隔离位（卡 t_3bdcc58c）。

**为什么单独一个模块**
用户原话痛点是「素材太杂了，很多都是广告。我需要的是素材博主的素材，而不是广告」。
两件事都必须在**查询层**生效，而且是**一处定义、处处相同**：

* 面板镜头墙 / 分面（`panel/db.py::_where` + `_facets_query`）
* 检索层 `/api/search`、`scripts/search_cli.py`（`panel/search.py::_build_parts`）
* 资产清单与统计条（`panel/db.py` 的 `_ASSET_FILTER` / `_TOTALS_SQL`）

同一条谓词只要抄第二份，就一定会漂成「列表 0 条、分面 3 条」或「面板过滤了、
API 没过滤」。本模块不带任何 DB 依赖（只被 `db` / `search` 引用，永不反向 import），
所以两边都能在最顶层拿它，不构成环。

**默认 OFF 是产品行为，不是前端偏好**（卡 t_fd79a057，用户 2026-11-01 拍板
「不应该默认滤掉口播」）：闸门只在用户显式要看「可用素材」时才生效。
默认值落在服务端参数规整层（`normalize_toggle`），所以 URL 直连、agent CLI、
面板首屏看到的是**同一个数据集**；打开必须是显式参数 `?usable_only=1`。
理由：访谈/口播类视频（实测 asset 2009 整片 147 镜全是口播脸）在默认 ON 下会被
滤成 0 镜，页面直接进大空状态 —— 那是把「某类视频不适用本闸门」错当成「没素材」。

**无损可逆**：闸门与隔离都只是查询层谓词。本模块不产生任何 DELETE/UPDATE 语义，
被隔离的 asset 一行不删、一个文件不动，`?show_rejected=1` 原样回来。

失败模式（动码前列的，实现即按这些反着钉）
1. 三值逻辑：`f_category IS NULL`（库内 11 镜）走 `NOT (… IN …)` 会得到 NULL，
   被 WHERE 判假 ⇒ 「未打标的镜凭空消失」。全部取值先 `coalesce(…, '')`。
2. 画质 ≠ 内容：`shots.usability` 是**画质**裁决（blurry/cluttered/…），
   与「是不是广告」不同轴，混进默认闸门会砍掉用户没要求砍的东西（见 GATE_INPUTS）。
3. 词表自由文本：`reject_reason` 现在写的是 `ffprobe_failed: <详情>` 这类
   「code: 详情」串，按全串枚举会把入库链路打死 ⇒ 只校验**冒号前的 code**。
"""

from __future__ import annotations

import os
from typing import Any, Iterable

# --------------------------------------------------------------------------- #
# 1. 「可用素材」闸门
# --------------------------------------------------------------------------- #

#: 口播脸：有人脸 + 分类是「主体/反应」。这类镜是 UP 主对着镜头说话，
#: 不是可复用的空镜/素材镜（库里 77,647 / 174,671 = 44.4%）。
TALKING_HEAD_CATEGORIES: tuple[str, ...] = ("subject", "reaction")

#: 贴片/字卡：商品镜与纯字卡镜（库里 15,716 = 9.0%）。
OVERLAY_CATEGORIES: tuple[str, ...] = ("product", "text-card")

#: 闸门读哪几列 —— **只有这两列**，且都是已落库的窄列，零新算力（不碰 VLM/GPU）。
GATE_INPUTS: tuple[str, ...] = ("has_face", "f_category")

#: 列覆盖率实测（2026-10-30 生产库 174,671 镜，见 var/evidence/t_3bdcc58c/）：
#:   has_face    100%（true 87,360 / false 87,311）
#:   f_category  100.0%（NULL 11）
#: 对照：`f_rhythm` 0 / 174,671 = 死列（不许当闸门输入、不许建 UI）。
#: 对照：`usability` 列 100% 有值（**不是死列**，卡面「整列无数据」的推测被实测推翻），
#:   但它是画质裁决，且与 `f_usability`（=`tags->>'usability'`）在 45,058 行（25.8%）
#:   不同源 —— 拿一份界面上显示 clean、列里写 blurry 的数据当默认闸门，等于把口径
#:   分歧固化成隐藏过滤器。所以**不纳入**默认谓词，画质仍走既有 usability 分面。
GATE_EXCLUDED_COLUMNS: tuple[str, ...] = ("usability", "f_usability", "f_rhythm")

#: 生产要把默认档拨回「只看可用」时不该改代码、不该改 SQL：`INSP_USABLE_GATE=1`
#: 让缺省档变回 ON，其余代码一行不动（与 `INSP_SEARCH_ENGINE` 同一种退路）。
GATE_ENV = "INSP_USABLE_GATE"

#: 显式开闸门的取值（URL 参数 `?usable_only=1`）。
_ON_VALUES = frozenset({"1", "true", "yes", "on", "usable"})

#: 显式关闸门的取值（URL 参数 `?usable_only=0`）。
_OFF_VALUES = frozenset({"0", "false", "no", "off", "all", "full"})


def gate_default_on() -> bool:
    """服务端默认值。env 没设 = **False**（默认看全库，不滤口播）；非法值也当默认，绝不抛错。

    卡 t_fd79a057：默认档从「只看可用」翻成「全库」。原默认 ON 下，整片都是口播脸的
    访谈类视频（asset 2009：147/147 镜）会被滤成 0 镜 —— 用户看到的是「没素材」而不是
    「这类片子不适用本闸门」。要看过滤后的素材必须显式 `?usable_only=1`。
    """
    raw = (os.environ.get(GATE_ENV) or "").strip().lower()
    if not raw:
        return False
    return raw in _ON_VALUES


def normalize_toggle(raw: Any, *, default: bool | None = None) -> bool:
    """任意来源（Query 字符串 / bool / int / None）→ 布尔开关。

    `None` / 没传 = 用 `default`（缺省取 `gate_default_on()`，即服务端默认 **OFF**）。
    非法值一律降级成默认，绝不 500 —— 这一条与 `db.normalize_filters` 的既有纪律一致。
    """
    if default is None:
        default = gate_default_on()
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        value = raw.strip().lower()
        if not value:
            return default
        if value in _ON_VALUES:
            return True
        if value in _OFF_VALUES:
            return False
        return default
    return default


def _quoted(values: Iterable[str]) -> str:
    """内部常量 → SQL 字面量列表。取值来自本模块常量，不是用户输入；
    仍然做单引号转义，避免以后有人往里塞带引号的词时静默拼出坏 SQL。"""
    return ", ".join("'" + str(v).replace("'", "''") + "'" for v in values)


def gate_clause(alias: str = "s") -> str:
    """「可用素材」谓词（True = 可用）。NULL 安全，见模块 docstring 失败模式 1。

    面板走 `_FROM_SHOTS`（别名 `s`/`a`），检索层走 `v_shots_searchable`（别名 `v`）。
    两边都必须调这一个函数，不许出现第二份 `has_face and …` 字面量。
    """
    a = f"{alias}." if alias else ""
    talking = (f"(coalesce({a}has_face, false) "
               f"and coalesce({a}f_category, '') in ({_quoted(TALKING_HEAD_CATEGORIES)}))")
    overlay = f"coalesce({a}f_category, '') in ({_quoted(OVERLAY_CATEGORIES)})"
    return f"not coalesce({talking} or {overlay}, false)"


def excluded_clause(alias: str = "s") -> str:
    """闸门的反面（True = 被闸门排除）。分面里「全库」那一支要豁免它，
    计数与列表仍然只有 `gate_clause` 一份口径。"""
    a = f"{alias}." if alias else ""
    talking = (f"(coalesce({a}has_face, false) "
               f"and coalesce({a}f_category, '') in ({_quoted(TALKING_HEAD_CATEGORIES)}))")
    overlay = f"coalesce({a}f_category, '') in ({_quoted(OVERLAY_CATEGORIES)})"
    return f"coalesce({talking} or {overlay}, false)"


# --------------------------------------------------------------------------- #
# 2. reject 隔离位（复用 assets.quality_status / reject_reason，不新建机制）
# --------------------------------------------------------------------------- #

#: 正常态与隔离态一张表：`pending_review` 是本卡为「收录期前置拦截」新加的受控值
#: （见 schema/036）。库层 CHECK 与这里必须逐字相同，由契约测试双向比对钉死。
QUALITY_STATUSES: tuple[str, ...] = (
    "pending", "accepted", "pending_review", "rejected", "duplicate",
)

#: 默认**不进**检索面/分面的状态（「不混主库」就是这一句）。
#: 顺序固定：清单/URL/测试都按这个顺序读，别再各排一遍。
QUARANTINE_STATUSES: tuple[str, ...] = ("rejected", "duplicate", "pending_review")

#: 允许携带 reject_reason 的状态：rejected 必须带；pending_review 可带（前置拦截
#: 挂起时把 code 写上去，人工裁决才变成 rejected）。其余状态必须 NULL。
REASON_ALLOWED_STATUSES: tuple[str, ...] = ("rejected", "pending_review")

#: `reject_reason` 的受控 code（冒号前那一段）。
#: `ffprobe_failed` / `duration_too_short` / `all_black` / `no_audio_stream` 是
#: `scripts/ingest.py` 现在就在写的四个 code（带上详情后缀）—— 一起收进词表，
#: 否则枚举一上，入库质检链路当场被自己的 CHECK 打死。
REJECT_REASON_CODES: tuple[str, ...] = (
    "commercial",            # 整条广告 / 恰饭（用户裁决位）
    "sponsor_segment",       # 片中赞助段（片段级，不是整条）
    "low_quality",           # 画质不可用
    "off_topic",             # 与素材方向无关
    "rights",                # 授权/来源问题
    "duplicate_content",     # 内容重复（非画质副本）
    "ffprobe_failed",
    "duration_too_short",
    "all_black",
    "no_audio_stream",
    # t_a06fd5b0：收录期拿不到作者（panel/author.py::AUTHOR_UNRESOLVED）。
    # 041 迁移把它同步进库层 CHECK；只改这边不迁库，词表比对门禁立刻红。
    "author_unresolved",
)

#: 中文标签（面板与 CSV 共用；未知 code 原样显示，不硬编假标签）。
REJECT_REASON_LABELS: dict[str, str] = {
    "commercial": "整条广告",
    "sponsor_segment": "赞助片段",
    "low_quality": "画质不可用",
    "off_topic": "与主题无关",
    "rights": "授权问题",
    "duplicate_content": "内容重复",
    "ffprobe_failed": "解析失败",
    "duration_too_short": "时长过短",
    "all_black": "全黑场",
    "no_audio_stream": "无音轨",
    "author_unresolved": "作者未知",
}

#: 隔离状态标签（`pending_review` 在界面上叫「待裁决」——它是等人判的，不是坏了）。
QUALITY_LABELS: dict[str, str] = {
    "pending": "待处理",
    "accepted": "可用",
    "pending_review": "待裁决",
    "rejected": "已拒",
    "duplicate": "重复",
}

#: 闸门/隔离相关的两个查询参数名（HTTP 与 CLI 同名，别在第二处起别名）。
PARAM_USABLE = "usable_only"
PARAM_SHOW_REJECTED = "show_rejected"


class BadRejectReason(ValueError):
    """写入不受控的 reject code。应用层先拦（400），库层 CHECK 是第二道。"""


class BadQualityStatus(ValueError):
    """写入词表外的 quality_status。"""


def reason_code(reason: str | None) -> str:
    """`"ffprobe_failed: no video stream"` → `"ffprobe_failed"`。None/空 → 空串。"""
    if not reason:
        return ""
    return str(reason).split(":", 1)[0].strip().lower()


def validate_quality_status(status: str) -> str:
    value = (status or "").strip().lower()
    if value not in QUALITY_STATUSES:
        raise BadQualityStatus(
            f"quality_status={status!r} 不在受控取值里（可用：{', '.join(QUALITY_STATUSES)}）"
        )
    return value


def compose_reject_reason(code: str, detail: str | None = None) -> str:
    """拼一条**必然过库层 CHECK** 的 `reject_reason`（写侧正本，与 `validate_reject_reason` 配对）。

    为什么要有这个函数：`code[: 详情]` 的形态此前散在两个地方手写（worker 里
    `f"commercial: 命中 {n}"`、脚本里另一份拼法）。分隔符多一个空格、少一个冒号，
    写侧自己看不出来，直到某天 `reject_reason like 'commercial%'` 的统计口径漂了才发现。
    """
    c = (code or "").strip().lower()
    if c not in REJECT_REASON_CODES:
        raise BadRejectReason(
            f"reject code={code!r} 不在受控词表里（可用：{', '.join(REJECT_REASON_CODES)}）"
        )
    text = (detail or "").strip().replace("\n", " ")
    return c if not text else f"{c}: {text}"


def validate_reject_reason(reason: str | None, status: str) -> str | None:
    """按「code[: 详情]」校验。返回可直接落库的字符串（或 None）。

    * `status='rejected'` 必须带 reason（库层 `assets_reject_reason_chk` 同要求）；
    * `status` 不在 `REASON_ALLOWED_STATUSES` 时 reason 必须为空；
    * code 必须命中 `REJECT_REASON_CODES` —— 自由文本一律拒，这就是「避免漂移」的落点。
    """
    value = validate_quality_status(status)
    text = (reason or "").strip()
    if value not in REASON_ALLOWED_STATUSES:
        if text:
            raise BadRejectReason(
                f"quality_status={value} 不允许携带 reject_reason（只有 "
                f"{'/'.join(REASON_ALLOWED_STATUSES)} 可以）"
            )
        return None
    code = reason_code(text)
    if code not in REJECT_REASON_CODES:
        raise BadRejectReason(
            f"reject_reason code={code!r} 不在受控词表里（可用：{', '.join(REJECT_REASON_CODES)}）；"
            "要加新取值先改 panel/usability.REJECT_REASON_CODES 再提 schema 迁移"
        )
    if value == "rejected" and not text:
        raise BadRejectReason("quality_status=rejected 必须写 reject_reason")
    return text


def quarantine_clause(alias: str = "a") -> str:
    """隔离状态谓词（True = 该资产处于隔离位）。"""
    a = f"{alias}." if alias else ""
    return f"coalesce({a}quality_status, 'pending') in ({_quoted(QUARANTINE_STATUSES)})"


def visible_clause(alias: str = "a") -> str:
    """默认检索面用：非隔离状态。"""
    return f"not {quarantine_clause(alias)}"


def shelf_status() -> dict[str, Any]:
    """给 API/前端的闸门自述（显示「可用 X / 全库 Y」时要用它说明当前是哪一档）。"""
    return {
        "param": PARAM_USABLE,
        "default_on": gate_default_on(),
        "inputs": list(GATE_INPUTS),
        "talking_head_categories": list(TALKING_HEAD_CATEGORIES),
        "overlay_categories": list(OVERLAY_CATEGORIES),
        "excluded_columns": list(GATE_EXCLUDED_COLUMNS),
        "quarantine_statuses": list(QUARANTINE_STATUSES),
    }
