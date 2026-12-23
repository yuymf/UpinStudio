"""只读数据访问层。

**只读是物理约束，不是口头约定**：每次连接都带
`options=-c default_transaction_read_only=on`，任何 INSERT/UPDATE/DELETE/DDL 都会被
PostgreSQL 直接拒绝（`psycopg.errors.ReadOnlySqlTransaction`）。
`tests/test_web_panel.py` 有一条单测拿真实连接去 INSERT 并断言被拒。

本模块只做 SELECT；不建表、不建索引、不写任何东西。
"""

from __future__ import annotations

import math
import threading
import time
import json
import datetime
from decimal import Decimal
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import psycopg
from psycopg.rows import dict_row

from . import config, media, timecode, usability

#: 会话级只读开关（libpq `options`）+ 并行度上限。
#:
#: 并行度：默认 `max_parallel_workers_per_gather=2`，而本机 64 核 —— 检索/分面这类
#: 「全表扫 shots（1 GB）」的查询加 worker 几乎线性加速（实测 `q=强运镜` 11.7 万命中：
#: workers 2→4 时 count 130→85 ms、取页 185→135 ms，见 panel/search.py 的
#: `SEARCH_PARALLEL_WORKERS`）。这是**上限**不是要求：小查询的 planner 照旧选串行。
READ_ONLY_OPTIONS = ("-c default_transaction_read_only=on"
                     " -c max_parallel_workers_per_gather=4")

#: 单页镜头数上限（防一次拉爆 2067 行）
PAGE_SIZE_DEFAULT = 120
PAGE_SIZE_MAX = 240

#: 资产「全部画册」每页卡片数（24 支支持 2/3/4 列整除网格，且整页 HTML < 240KB 达成秒开）
ASSET_PAGE_SIZE = 24

#: 生成产物的来源标记（`assets.source`）与它在 `media_type` 筛选里的伪取值（卡 t_2096011b）。
#: 为什么标记落在 `assets.source` 而不是 `media_type`：后者是**受控词表**，
#: `shots.tags.media_type` 上有 trigger 校验（schema/003），写 `generated` 会被库直接拒；
#: 而且把 AI 产物塞进「经典镜头/电影剧照/录屏」这套人类素材分类维度本身就是错口径。
#: 这里是最早的定义点（`_TOTALS_SQL` 之前），统计/检索/清单四处子句全部插值同一个常量，
#: 不存在「改了标记名但某处还在排 'generated'」的半截改动。`panel/gen_service.py`
#: 直接引用本常量。
GENERATED_SOURCE = "generated"
GENERATED_MEDIA_TYPE = "generated"

#: 本人原片专柜（ADR-owned-cabinet）的唯一状态键。默认检索面排除 owned；
#: `cabinet=mine` / `view=mine` 反转成只看 owned。不另起库、不改表形状。
OWNED_STATUS = "owned"
_OWNED_EXCLUDE_SQL = f"coalesce(a.rights->>'status','') is distinct from '{OWNED_STATUS}'"


def owned_status_sql(alias: str = "a") -> str:
    return f"coalesce({alias}.rights->>'status','')"


def connect() -> psycopg.Connection:
    """建立只读连接。调用方必须 `with` 管理生命周期。"""
    return psycopg.connect(
        config.database_url(),
        options=READ_ONLY_OPTIONS,
        row_factory=dict_row,
        connect_timeout=config.CONNECT_TIMEOUT,
        application_name="inspiration-panel",
    )


def write_connect() -> psycopg.Connection:
    """建立可写连接（用于安全删除、收藏 toggle、导入任务登记）。
    
    短事务即时 commit，杜绝锁表；调用方必须 `with` 管理生命周期。
    """
    return psycopg.connect(
        config.database_url(),
        row_factory=dict_row,
        connect_timeout=config.CONNECT_TIMEOUT,
        application_name="inspiration-panel-write",
    )


def _fetch_all(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params or {})
        return cur.fetchall()


def _fetch_one(sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params or {})
        row = cur.fetchone()
        return row or {}


# --------------------------------------------------------------------------- #
# 统计
# --------------------------------------------------------------------------- #

_HAS_ANY_SEMANTIC = "coalesce(s.f_semantic_tagged, false)"

#: 「已打标」判定读 `shots.f_semantic_tagged`（schema/021 的 STORED 生成列）：口径与
#: `SEMANTIC_TAG_KEYS` 同源，随 tags 写入自动重算。直接判定 `tags ?| keys` 要逐行
#: detoast + 解析 jsonb（实测 118k 行 ~0.65s/次），生成列是布尔窄列（~10ms）。
#: 生成列的定义与 `SEMANTIC_TAG_KEYS` 是否一致由 tests/test_panel_facets_perf_t_783b8b87.py 守。

#: 资产计数走独立小表；shots 10 万行只扫一次，用 FILTER 并行聚合四个条件。
#: 旧写法是 4 条独立 `count(*) from shots where tags ? ...`，每次 Seq Scan ~0.65s，合计 ~2.6s。
#:
#: 卡 t_3bdcc58c 加两条**同一次扫描**的 FILTER 列（不许多一次扫描，也不许在别处再算一遍）：
#:   * `visible_shots` = 非隔离位资产（rejected/duplicate/pending_review）的镜头数；
#:   * `usable_shots`  = 其中再过一遍「可用素材」闸门的数。
#: 页头那句「可用 X / 全库 Y」就是从这两列出的，与 `db.facets()` 的 shelf 分支同源
#: —— 数字一旦有两处算法就必然互斥（展示层与统计层必须同一份 SQL）。
_TOTALS_SQL = f"""
select
    ac.total_assets,
    ac.accepted_assets,
    ac.quarantine_assets,
    sc.total_shots,
    sc.visible_shots,
    sc.usable_shots,
    sc.camera_tagged,
    sc.scale_tagged,
    sc.desc_tagged,
    sc.semantic_tagged
from (
    select
        count(*) as total_assets,
        count(*) filter (where quality_status = 'accepted') as accepted_assets,
        count(*) filter (where {usability.quarantine_clause('assets')}) as quarantine_assets
    from assets
    -- 生成产物不计入库水位（卡 t_2096011b）：`source=GENERATED_SOURCE` 的行是 AI 产物，
    -- 与库内人类素材不同源。混进来的话每跑一次生成，统计条的总量就变一次 ——
    -- 「这类镜头长什么样」的参照系必须是稳定的。取值插值自 `GENERATED_SOURCE`，
    -- 改名不会留下「代码改了、SQL 还在排旧串」的半截状态。
    where source is distinct from '{GENERATED_SOURCE}'
) ac
cross join (
    select
        count(*) as total_shots,
        count(*) filter (where not {usability.quarantine_clause('a')}) as visible_shots,
        count(*) filter (where not {usability.quarantine_clause('a')}
                              and {usability.gate_clause('s')}) as usable_shots,
        count(*) filter (where s.tags ? 'camera') as camera_tagged,
        count(*) filter (where s.tags ? 'shot_scale') as scale_tagged,
        count(*) filter (where s.tags ? 'description') as desc_tagged,
        count(*) filter (where {_HAS_ANY_SEMANTIC}) as semantic_tagged
    from shots s
    -- `quarantine_clause('a')` 需要 assets 别名；与 `_FROM_SHOTS` 同形（inner join，
    -- shots.asset_id 有 FK ON DELETE CASCADE ⇒ 不存在孤儿行，total_shots 不因此变化）。
    -- 上游 c255cd5 的这行来自逃生快照里的另一张卡，单提 cherry-pick 不带它 ——
    -- 少了它就是 `missing FROM-clause entry for table "a"`（实测踩过）。
    join assets a on a.id = s.asset_id
    where a.source is distinct from '{GENERATED_SOURCE}'
) sc
"""

#: `_TOTALS_SQL` 的 10 个水位列名（顺序无关）。`insp_stats_snapshot.payload` 的
#: 键集必须与它完全一致（schema/042 的 `insp_refresh_stats()` 与
#: tests/test_perf_stats_snapshot_t_5694992a.py 双向守卫）。
_TOTALS_KEYS = (
    "total_assets", "accepted_assets", "quarantine_assets",
    "total_shots", "visible_shots", "usable_shots",
    "camera_tagged", "scale_tagged", "desc_tagged", "semantic_tagged",
)

#: 读物化快照行的 SQL 正本。为什么不用 psycopg 事务写路径刷新：本模块连接是
#: 只读物理约束；刷新只能由写路径（`_refresh_snapshot()` / scripts/*）调用
#: schema/042 的 `insp_refresh_stats()`。
#: `age_sec` 是快照年龄（秒），读路径用它判断要不要踢一次后台重算。
_SNAPSHOT_SQL = (
    "select payload, extract(epoch from (now() - refreshed_at))::float8 as age_sec "
    "from insp_stats_snapshot where id = 1"
)

_BANDS_SQL = f"""
select coalesce(s.motion_band, '(未标注)') as band, count(*) as n
from shots s
join assets a on a.id = s.asset_id
where a.source is distinct from '{GENERATED_SOURCE}'
group by 1
order by n desc, band
"""

_QUALITY_SQL = f"""
select quality_status, count(*) as n
from assets
where source is distinct from '{GENERATED_SOURCE}'
group by 1
order by n desc, quality_status
"""


#: `stats()` 结果缓存 TTL（秒）。
#:
#: 为什么要缓存：shots 10 万行单次 FILTER 聚合仍要 ~0.7s；页面与 `/api/tagging/status`
#: （每 8s 轮询）各查一次时，两处会落在不同时间点上 —— 实测胶囊条 5,842 而总览条 5,906
#: （差一整批 64），用户看到的就是「数字对不上」。缓存让两条路径读**同一份快照**。
#: tagging 轮询会把缓存维持在热路径，首页 TTFB 不再被这 0.7s 卡住。
_STATS_TTL_SEC = 15.0
_STATS_CACHE: dict[str, Any] = {"at": 0.0, "data": None}

#: 物化水位行（`insp_stats_snapshot`）的过期阈值（秒）：超过它就**后台**重算一次。
#: 与 `_STATS_TTL_SEC` 取同一个数，于是「水位最多滞后约两拍 + 一次重算(~1.1s)」，
#: 与改造前的 15s 阻塞式 TTL 同一量级 —— 区别是重算不再挡住任何请求。
_SNAPSHOT_TTL_SEC = _STATS_TTL_SEC

#: 后台重算的单飞锁：并发请求同时发现快照过期时，只让一个线程去扫 2.6GB。
_SNAPSHOT_REFRESH_LOCK = threading.Lock()


def stats(*, fresh: bool = False) -> dict[str, Any]:
    """统计条数据：总量 / 打标比例 / motion_band 与 quality_status 分布。

    15s 内复用同一份快照（见 `_STATS_TTL_SEC` 的说明）；`fresh=True` 强制重查。

    水位 10 数字读 `insp_stats_snapshot` 物化行（卡 t_5694992a）：原 `_TOTALS_SQL`
    对 shots 全表 Seq Scan ~0.9s，是首页 TTFB 的最大成分；物化行读 ~10ms。

    三条读取路径，语义各不相同：
      * 进程内缓存命中（<15s）→ 直接返回；
      * `fresh=True` → **现算**（`insp_refresh_stats()` 一次扫描，既拿真值也把快照
        写回），守住「fresh 就是这一刻库里的数」这条既有契约；
      * 其余情况 → 读快照；快照过期只**踢一次后台重算**，本请求立刻返回旧值
        （stale-while-revalidate），绝不为了刷新水位卡住用户请求。
    快照行缺失（旧库未跑 042 / 一次性库）→ 回退原 `_TOTALS_SQL`，绝不让页面 503。
    """
    import time as _t
    cached = _STATS_CACHE["data"]
    if not fresh and cached is not None and (_t.time() - float(_STATS_CACHE["at"])) < _STATS_TTL_SEC:
        return dict(cached)
    result = _stats_uncached(fresh=fresh)
    _STATS_CACHE.update({"at": _t.time(), "data": result})
    return dict(result)


#: stats 快照刷新的**唯一实现**（卡 t_5694992a）：一次扫描，返回刚算出的 10 个数字。
#: 刷新 SQL 的正本在 schema/042 的 `insp_refresh_stats()`，这里只负责开写连接、
#: 调用它、清进程内缓存。042 未应用 / 只读副本 → 返回 None（调用方回退）。
def _refresh_snapshot() -> dict[str, Any] | None:
    try:
        with write_connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT insp_refresh_stats()")
            row = cur.fetchone()
    except psycopg.Error:
        return None
    invalidate_stats_cache()
    payload = row.get("insp_refresh_stats") if isinstance(row, dict) else None
    if not isinstance(payload, dict):
        return None
    out = {k: int(payload[k]) for k in _TOTALS_KEYS if k in payload}
    return out if set(out) == set(_TOTALS_KEYS) else None


def _refresh_snapshot_in_background() -> None:
    """过期快照的后台重算（单飞 + 全失败兜底）。**绝不阻塞请求线程。**"""
    def work() -> None:
        try:
            _refresh_snapshot()
        except Exception:  # noqa: BLE001 - 后台线程里的任何异常都不许冒泡
            pass
        finally:
            _SNAPSHOT_REFRESH_LOCK.release()

    if not _SNAPSHOT_REFRESH_LOCK.acquire(blocking=False):
        return  # 已经有一只在跑，不排第二只
    threading.Thread(target=work, name="insp-stats-refresh", daemon=True).start()


#: stats 快照的同步刷新（写函数收尾用）。失败只让水位滞后，绝不让用户动作报错。
def _refresh_stats_quiet() -> None:
    _refresh_snapshot()


def invalidate_stats_cache() -> None:
    """清空 stats 进程内 TTL 缓存（写路径刷新快照后调用，让面板立即看到新水位）。"""
    _STATS_CACHE.update({"at": 0.0, "data": None})


def _stats_totals_from_snapshot() -> dict[str, Any] | None:
    """读物化水位行；读不到（无表/无行/类型异常）返回 None，由调用方回退。"""
    row = _snapshot_row()
    return None if row is None else row[0]


def _snapshot_row() -> tuple[dict[str, Any], float] | None:
    """`(payload, 年龄秒)`；没有可用快照返回 None。"""
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute(_SNAPSHOT_SQL)
            row = cur.fetchone()
    except psycopg.Error:
        return None
    payload = (row or {}).get("payload")
    if not isinstance(payload, dict):
        return None
    out = {k: int(payload[k]) for k in _TOTALS_KEYS if k in payload}
    if set(out) != set(_TOTALS_KEYS):
        return None
    age = float((row or {}).get("age_sec") or 0.0)
    return out, age


def _stats_totals(*, fresh: bool = False) -> dict[str, Any]:
    """水位 10 个数字的三条来源，按新鲜度要求选：

    * `fresh=True`  → `insp_refresh_stats()` 现算（一次扫描，既拿这一刻的真值，
      也把快照写回）；042 未应用时回退 `_TOTALS_SQL`。**不读快照** —— fresh 的
      契约就是「这一刻库里的数」，读缓存值会让 `stats(fresh=True)` 说谎。
    * 普通读 → 快照行；过期只踢后台重算，本请求立刻返回（stale-while-revalidate）。
    * 没有快照行（旧库/一次性库）→ 同步 `_TOTALS_SQL`。
    """
    if not fresh:
        hit = _snapshot_row()
        if hit is not None:
            payload, age = hit
            if age > _SNAPSHOT_TTL_SEC:
                _refresh_snapshot_in_background()
            return payload
    refreshed = _refresh_snapshot()
    if refreshed is not None:
        return refreshed
    return dict(_fetch_one(_TOTALS_SQL))


def _stats_uncached(*, fresh: bool = False) -> dict[str, Any]:
    totals = _stats_totals(fresh=fresh)
    bands = _fetch_all(_BANDS_SQL)
    quality = _fetch_all(_QUALITY_SQL)
    total_shots = int(totals.get("total_shots") or 0)
    camera_tagged = int(totals.get("camera_tagged") or 0)
    scale_tagged = int(totals.get("scale_tagged") or 0)
    desc_tagged = int(totals.get("desc_tagged") or 0)
    semantic_tagged = int(totals.get("semantic_tagged") or 0)

    return {
        "total_assets": int(totals.get("total_assets") or 0),
        "accepted_assets": int(totals.get("accepted_assets") or 0),
        # 隔离位有多少条（rejected/duplicate/pending_review）。默认检索面看不到它们，
        # 所以这个数只能从水位条出，否则「素材去哪了」永远只能靠猜。
        "quarantine_assets": int(totals.get("quarantine_assets") or 0),
        "total_shots": total_shots,
        "visible_shots": int(totals.get("visible_shots") or 0),
        # 「可用素材」闸门的可用镜数（卡 t_3bdcc58c）。谓词只有 `usability.gate_clause()`
        # 一份实现，这里与 db.facets() 的 shelf 分支、/api/search 都是同一句 SQL。
        "usable_shots": int(totals.get("usable_shots") or 0),
        "camera_tagged": camera_tagged,
        "scale_tagged": scale_tagged,
        "desc_tagged": desc_tagged,
        "semantic_tagged": semantic_tagged,
        "camera_tagged_pct": round(camera_tagged * 100.0 / total_shots, 1) if total_shots else 0.0,
        "scale_tagged_pct": round(scale_tagged * 100.0 / total_shots, 1) if total_shots else 0.0,
        "desc_tagged_pct": round(desc_tagged * 100.0 / total_shots, 1) if total_shots else 0.0,
        "semantic_tagged_pct": (
            round(semantic_tagged * 100.0 / total_shots, 1) if total_shots else 0.0
        ),
        "motion_bands": [{"band": r["band"], "count": int(r["n"])} for r in bands],
        "quality_status": [
            {"status": r["quality_status"], "count": int(r["n"])} for r in quality
        ],
    }


# --------------------------------------------------------------------------- #
# 资产列表
# --------------------------------------------------------------------------- #

#: 中性桶名与「拿不到作者」的原因前缀只有一份定义，在 `panel/author.py`。
#: 这里 re-export 是为了让 `from panel.db import AUTHOR_UNRESOLVED_LABEL` 这类既有用法
#: 继续成立；展示层的兜底表达式 `_AUTHOR_EXPR` 直接用它们。
from .author import (  # noqa: F401
    AUTHOR_PLACEHOLDER_LABELS,
    AUTHOR_UNRESOLVED,
    AUTHOR_UNRESOLVED_LABEL,
)

#: 跨平台博主（author）唯一口径：显式 `assets.author`（触发器 + 入库闸保证写入）→
#: B 站 `up_videos.up_name` → **中性**平台桶。
#: 任何按博主聚合/筛选/排序的 SQL 都必须用它，禁止再各写一遍 `coalesce(u.up_name, <真人名字>)`
#: —— 历史事故（卡 t_d00fe8e4，2026-10-30 实测）：这里曾写死 `'火兰朋克'` 作为「有 bvid
#: 就是本站 UP 主」的兜底，B 站单条导入既不写 author、bvid 又不在 up_videos，于是 4 条素材
#: 被**静默并进别人的专柜**（显示 80 / 真值 76）：用户以为没收录，实际是挂错了人。
#: 兜底只能落在中性标签上 —— 看得见、可数、不会污染任何真人的计数。
#: 注意：本模块 SQL 走 pyformat 参数，字面量 % 必须写成 %%。
#: 位置说明（卡 t_51d0eaf2）：这个块原来定义在几千行之后，关键词谓词 `_ASSET_Q_PREDICATE`
#: 要在模块加载期就把它拼进 `_ASSET_FILTER`，所以整体上移到资产列表小节之前。
_AUTHOR_EXPR = (
    "coalesce(a.author, u.up_name, case "
    "when a.origin_url ilike '%%youtube%%' or a.origin_url ilike '%%youtu.be%%' then '未知YouTube频道' "
    f"when a.bvid is not null then '{AUTHOR_UNRESOLVED_LABEL}' "
    "else '未知来源' end)"
)

#: `_AUTHOR_EXPR` 的公开别名：任何按博主聚合/筛选/取片的 SQL（以及测试）都必须用它，
#: 不许手抄 coalesce 链 —— 抄一次就多一个可能写死真人名字的兜底（卡 t_d00fe8e4 的根因）。
AUTHOR_EXPR = _AUTHOR_EXPR

#: `_AUTHOR_EXPR` 依赖 `left join up_videos u on u.bvid = a.bvid`（`up_videos.bvid` 是
#: UNIQUE，所以这条 join 不会放大行数）。凡是拿它做筛选的资产查询都要带上这一句。
_AUTHOR_JOIN = "left join up_videos u on u.bvid = a.bvid"

#: LIKE 的转义字符。Postgres 缺省就是 `\`，但显式写 `escape` 让口径不依赖会话设置
#: （`standard_conforming_strings` 一变，裸反斜杠字面量的含义就变）。
LIKE_ESCAPE = "\\"

#: 关键词参数的绑定名。所有用到 q 的 SQL 片段都从这一个名字取模式串。
Q_LIKE_PARAM = "q_like"


def escape_like(q: Any) -> str | None:
    """`q` → 字面量 LIKE 模式（两侧 `%`，通配符逐字转义）；空串/非字符串 → None（= 不过滤）。

    历史缺陷（卡 t_51d0eaf2）：书架层把用户输入裸拼成 `'%' || q || '%'`，敲一个 `%`
    就命中全库、敲 `_` 命中任意单字 —— 「搜索」变成了「随机抽样」，而且看起来像正常工作。
    转义顺序必须是**先反斜杠**再 `%` / `_`：反过来会把刚加进去的转义符再转一遍。
    """
    if not isinstance(q, str):
        return None
    cleaned = q.strip()
    if not cleaned:
        return None
    escaped = cleaned.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _like_clause(column: str) -> str:
    """`column` 按字面量做「包含」匹配（大小写不敏感）的 SQL 片段。

    唯一实现：资产清单 / 资产计数 / 专柜下钻 / 书架专柜名 四处共用，禁止再手拼 `%q%`。
    """
    return f"{column} ilike %({Q_LIKE_PARAM})s escape '{LIKE_ESCAPE}'"


#: 资产层 q 命中口径（唯一实现，卡 t_51d0eaf2）——命中任一即算命中：
#:   ① 标题  ② 博主（`_AUTHOR_EXPR`，跨平台唯一口径）  ③ 中文分类名（一级/二级词表 label_zh）
#:   ④ BV 号。
#: 为什么不是 `s.f_search_text`：那一列是**镜头级**语义文本，用它筛资产会让搜「游戏」命中
#: 十几个不相干的专柜（实测 category 视图 14 个专柜一个不少），用户永远点不到自己要的那个。
#: 镜头级关键词召回在 `/shots/*` 与 `/api/search`（`panel/search.py::q_where`），不是这里。
_ASSET_Q_PREDICATE = "(" + " or ".join(
    [
        _like_clause("a.title"),
        _like_clause(_AUTHOR_EXPR),
        "a.subject_class = any(array("
        "select t.value from taxonomies t "
        f"where t.kind = 'subject_class' and {_like_clause('t.label_zh')}))",
        "a.subject_subclass = any(array("
        "select t.value from taxonomies t "
        f"where t.kind = 'subject_subclass' and {_like_clause('t.label_zh')}))",
        _like_clause("a.bvid"),
    ]
) + ")"


def _asset_q_clause() -> str:
    """`_ASSET_Q_PREDICATE` 的「没传 q 就短路」外壳（`q_like` 为 NULL ⇒ 整条为真）。"""
    return f"(%({Q_LIKE_PARAM})s::text is null or {_ASSET_Q_PREDICATE})"


#: 书架网格的**兜底**谓词：资产级四路之外，再认镜头级文本命中（`shots.f_search_text`）。
#:
#: 为什么网格比资产清单多这一条：网格回答的是「这个专柜里有没有能用的镜头」，
#: 主题词（如「黑神话」）在库里只存在于镜头标签/描述里，标题根本没有 —— 不认它，
#: 用户在书架层搜主题词会得到「没有匹配的专柜」，明明库里有 83 个相关镜头。
#: 资产清单（`count_assets` / `list_assets`）不认这条，是因为按「哪一支片命中」计数时
#: 镜头级文本会把 882 支片放大成「到处都命中」（卡 t_51d0eaf2 的原始症状）。
#: 两级口径的边界写在各自函数上，不靠调用方记。
#: ⚠ 兜底态不把这段谓词直接塞进书架 SQL：那三条 SQL 都 `join shots`（20 万行），
#: 谓词会被逐行求值（实测 category 书架 q='%' 0.57s，其中绝大部分是逐行 ILIKE）。
#: 先用 `_shelf_fallback_asset_ids()` 算成 id 数组，三条 SQL 只做 `a.id = any(数组)`。
_SHELF_FALLBACK_PREDICATE = (
    "(" + _ASSET_Q_PREDICATE
    + " or a.id in (select sq.asset_id from shots sq"
      f" where {_like_clause('sq.f_search_text')}))"
)


def _shelf_fallback_asset_ids(cur, q_like: str) -> list[int]:
    """书架网格兜底态命中的资产 id（`_SHELF_FALLBACK_PREDICATE` 的一次性求解）。

    返回数组后，三条书架 SQL（counts / previews / subclasses）共用同一份 id 集合 ——
    「专柜卡片上的 N 支」与「被抽中的封面」因此结构上不可能来自两个集合。
    """
    cur.execute(
        f"""
        select a.id
          from assets a
          {_AUTHOR_JOIN}
         where {_SHELF_FALLBACK_PREDICATE}
           and {_OWNED_EXCLUDE_SQL}
         order by a.id
        """,
        {Q_LIKE_PARAM: q_like},
    )
    return [int(r["id"]) for r in cur.fetchall()]


#: 资产列表 WHERE。**count 与 list 共用这一个片段**（卡 t_51d0eaf2 的硬要求）：
#: 页头数字与卡片数必须同源，各写一遍迟早漂。
_ASSET_FILTER = f"""
    where (%(quality_status)s::text is null or a.quality_status = %(quality_status)s::text)
      and (%(motion_band)s::text is null or exists (
              select 1 from shots s2
               where s2.asset_id = a.id and s2.motion_band = %(motion_band)s::text))
      and (%(tagged)s::boolean is null or exists (
              select 1 from shots s3
               where s3.asset_id = a.id and (s3.tags ? 'camera') = %(tagged)s::boolean))
      -- 关键词 q（卡 t_51d0eaf2）：`q_like` 为 NULL 时整条短路，与「不传 q」逐字节等价。
      and {_asset_q_clause()}
      -- 生成产物默认不进画册/清单（卡 t_2096011b）：只有显式 `include_generated`
      -- （= 显式筛 `media_type=generated`）才放行。`coalesce(...,false)` 让缺省
      -- 与「没传参数」两种写法都落到「排除」这一边 —— 默认必须是不污染的那一侧。
      -- 标记落 `assets.source` 而不是 `media_type`：后者是受控词表 + trigger 校验。
      and (coalesce(%(include_generated)s::boolean, false)
           or a.source is distinct from '{GENERATED_SOURCE}')
      -- 本人原片专柜（ADR-owned-cabinet）：默认墙排除 owned，`cabinet=mine` 只看 owned。
      and ((coalesce(%(cabinet_mine)s::boolean, false)
            and {owned_status_sql("a")} = '{OWNED_STATUS}')
           or (not coalesce(%(cabinet_mine)s::boolean, false)
               and {_OWNED_EXCLUDE_SQL}))
"""

_ASSETS_SELECT = """
select a.id,
       a.source,
       a.source_ref,
       a.duration_sec,
       a.width,
       a.height,
       a.fps,
       a.quality_status,
       a.reject_reason,
       a.ingested_at,
       a.local_path,
       a.title,
       a.bvid,
       a.subject_class,
       a.subject_subclass,
       a.media_type,
       a.bgm_info,
       coalesce(a.pipeline_status, '{}'::jsonb) as pipeline_status,
       a.transcript_text IS NOT NULL AND a.transcript_text <> ''  as has_transcript,
       min(s.idx)                                          as poster_idx,
       count(s.shot_id)                                    as shot_count,
       count(s.shot_id) filter (where s.tags ? 'camera')    as camera_tagged,
       count(s.shot_id) filter (where s.tags ? 'shot_scale') as scale_tagged,
       count(s.shot_id) filter (where s.tags ? 'description') as semantic_tagged
"""

_ASSETS_SQL = f"""
{_ASSETS_SELECT}
from assets a
left join shots s on s.asset_id = a.id
{_AUTHOR_JOIN}
{_ASSET_FILTER}
group by a.id
order by a.id
"""

#: 先按筛选切出本页资产 id，再只聚合这些行的 shots——避免 10 万行 jsonb FILTER 全表扫。
_ASSETS_PAGE_SQL = f"""
with page as (
    select a.id
    from assets a
    {_AUTHOR_JOIN}
    {_ASSET_FILTER}
    order by a.id
    limit %(limit)s offset %(offset)s
)
{_ASSETS_SELECT}
from page p
join assets a on a.id = p.id
left join shots s on s.asset_id = a.id
group by a.id
order by a.id
"""

_ASSETS_COUNT_SQL = f"""
select count(*) as n
from assets a
{_AUTHOR_JOIN}
{_ASSET_FILTER}
"""


def _normalize_asset_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            **row,
            "poster_idx": int(row["poster_idx"]) if row.get("poster_idx") is not None else None,
            "shot_count": int(row["shot_count"] or 0),
            "camera_tagged": int(row["camera_tagged"] or 0),
            "scale_tagged": int(row["scale_tagged"] or 0),
            "semantic_tagged": int(row["semantic_tagged"] or 0),
            "bgm_info": row.get("bgm_info") if isinstance(row.get("bgm_info"), dict) else {},
            "pipeline_status": row.get("pipeline_status") if isinstance(row.get("pipeline_status"), dict) else {},
        }
        for row in rows
    ]


def count_assets(
    quality_status: str | None = None,
    motion_band: str | None = None,
    tagged: bool | None = None,
    *,
    q: str | None = None,
    include_generated: bool = False,
    cabinet: str | None = None,
) -> int:
    """符合筛选条件的资产总数（不含 shots 聚合，毫秒级）。

    `include_generated=False`（缺省）时 `assets.source='generated'` 的生成产物不计入
    —— 总数与清单必须同源，否则会出现「列表 0 条、计数 3 条」这种自相矛盾的页头。
    `q` 与 `list_assets(q=…)` **共用** `_ASSET_FILTER`（同一 where、同一参数集），
    所以页头数字恒等于该筛选下的清单条数（卡 t_51d0eaf2）。
    """
    row = _fetch_one(
        _ASSETS_COUNT_SQL,
        {"quality_status": quality_status, "motion_band": motion_band, "tagged": tagged,
         Q_LIKE_PARAM: escape_like(q),
         "include_generated": bool(include_generated),
         "cabinet_mine": cabinet == "mine"},
    )
    return int(row.get("n") or 0)


def list_assets(
    quality_status: str | None = None,
    motion_band: str | None = None,
    tagged: bool | None = None,
    *,
    q: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
    include_generated: bool = False,
    cabinet: str | None = None,
) -> list[dict[str, Any]]:
    """资产清单（每行带镜头数与打标数）。筛选条件为空即不过滤。

    `q`：标题 / 博主 / 中文分类名 / BV 号任一命中即算命中（口径见 `_ASSET_Q_PREDICATE`）；
    空白串与不传 q 完全等价。
    `limit` 给定时走分页 SQL（只聚合本页资产的 shots）；缺省保持全量，给 `/api/assets` 用。
    `include_generated`（卡 t_2096011b）：缺省 **False** —— 生成产物（`assets.source=
    'generated'`）不进默认检索面，只有显式筛 `media_type=generated` 的调用方才看得到。
    """
    params: dict[str, Any] = {
        "quality_status": quality_status,
        "motion_band": motion_band,
        "tagged": tagged,
        Q_LIKE_PARAM: escape_like(q),
        "include_generated": bool(include_generated),
        "cabinet_mine": cabinet == "mine",
    }
    if limit is not None:
        size = max(1, min(int(limit), PAGE_SIZE_MAX))
        start = 0 if not offset or int(offset) < 0 else int(offset)
        rows = _fetch_all(_ASSETS_PAGE_SQL, {**params, "limit": size, "offset": start})
    else:
        rows = _fetch_all(_ASSETS_SQL, params)
    return _normalize_asset_rows(rows)


# --------------------------------------------------------------------------- #
# 镜头列表
# --------------------------------------------------------------------------- #

#: shot_scale / camera / direction 筛选里表示「没有该标签」的特殊取值
UNTAGGED = "__untagged__"

#: 色相桶的闭集（schema/027）。顺序即色轮顺序，前端「色调」筛选条的 chip 顺序同此。
#: 这是**唯一**的桶名白名单：`?hue_bucket=xxx` 里出现白名单外的值一律当没传
#: （不像其它标签那样能自由扩展 —— 桶名是生成列里的数组常量，写错就是空结果）。
HUE_BUCKETS: tuple[str, ...] = (
    "red", "orange", "yellow", "yellow-green", "green", "spring-green",
    "cyan", "azure", "blue", "violet", "magenta", "rose", "neutral",
)


def _clean_hue_bucket(raw: Any) -> list[str] | None:
    """`hue_bucket` 多选参数 → 去重保序的合法桶名列表；非法值丢弃，全非法则不过滤。

    支持逗号分隔（`?hue_bucket=red,orange`）与重复参数（`?hue_bucket=red&hue_bucket=blue`）
    两种形态 —— 面板的 chip 走后者，agent 手搓 URL 常走前者。
    """
    if raw is None:
        return None
    items: list[str] = []
    raw_list = raw if isinstance(raw, (list, tuple)) else [raw]
    for chunk in raw_list:
        if not isinstance(chunk, str):
            continue
        items.extend(part.strip().lower() for part in chunk.split(","))
    picked = [v for v in dict.fromkeys(items) if v in HUE_BUCKETS]
    return picked or None

#: 内容方向（content direction）打标任务的集成点：真实键名落地后只需改这一处字符串
DIRECTION_TAG_KEY = "direction"

#: 内容方向在 `taxonomies` 表中可能使用的 kind 名称（按优先级依次查找）
DIRECTION_TAXONOMY_KINDS: tuple[str, ...] = ("direction", "content_direction", "topic")

#: 运动强度档（固定顺序）与中文名
MOTION_BAND_LABELS: dict[str, str] = {
    "strong": "强运镜",
    "subtle": "微动",
    "still": "静止",
    "unverified": "未验证",
}

#: 排序选项与中文名
SORT_OPTIONS = ("relevance", "dur_asc", "dur_desc", "motion_desc", "newest")
SORT_LABELS: dict[str, str] = {
    "relevance": "相关度",
    "dur_asc": "时长升序",
    "dur_desc": "时长降序",
    "motion_desc": "运动量降序",
    "newest": "最新",
}

#: 一个镜头只要有其中任一键，就算已打标；这是「已打标/未打标」筛选与统计的唯一口径，不要在别处再写一遍判断。
SEMANTIC_TAG_KEYS = ("shot_scale", "subject", "mood", "color_tone", "frame", "category", "camera")

#: 节奏档与中文名（未知取值原样透传）
RHYTHM_LABELS: dict[str, str] = {
    "hook": "钩子",
    "setup": "铺垫",
    "turn": "转折",
    "build": "推进",
    "breath": "呼吸",
    "close": "收尾",
}

#: `tag_state` 允许的取值（其余一律视为不过滤）
TAG_STATES = ("any", "none")

#: 时长直方图：0-2,2-4,…,18-20 共 10 个等宽桶，外加 20+ 一个开口桶
DUR_BUCKET_WIDTH = 2
DUR_BUCKET_COUNT = 11

#: 多值参数的防御上限（条数 / 单值长度）
_MULTI_MAX_ITEMS = 32
_MULTI_MAX_LEN = 64


def _clean_multi(raw: Any) -> list[str]:
    """`None` / 单个字符串（支持逗号分隔） / 字符串序列 → 去空去重的列表（保序）。非法元素直接丢弃。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw_items = [p.strip() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, (list, tuple, set)):
        raw_items = []
        for x in raw:
            if isinstance(x, str) and "," in x:
                raw_items.extend([p.strip() for p in x.split(",") if p.strip()])
            else:
                raw_items.append(x)
    else:
        raw_items = [raw]

    out: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            continue
        value = item.strip()
        if not value or len(value) > _MULTI_MAX_LEN or "\x00" in value or value in out:
            continue
        out.append(value)
        if len(out) >= _MULTI_MAX_ITEMS:
            break
    return out


def _clean_seconds(raw: Any) -> float | None:
    """时长秒数：必须是有限的非负数，否则视为不过滤。"""
    if raw is None or isinstance(raw, bool) or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def normalize_filters(**raw: Any) -> dict[str, Any]:
    """把任意来源的筛选参数规整成统一形状；非法值降级为「不过滤」，绝不抛错。

    未识别的键（如 `limit` / `offset`）被忽略，所以调用方可以直接 `**filters`。
    """
    asset_id = raw.get("asset_id")
    if isinstance(asset_id, bool) or not isinstance(asset_id, int):
        asset_id = None
    tagged = raw.get("tagged")
    tag_state = raw.get("tag_state")
    q_val = raw.get("q")
    q = q_val.strip() if isinstance(q_val, str) and q_val.strip() else None
    sort_val = raw.get("sort")
    sort = (
        sort_val.strip().lower()
        if isinstance(sort_val, str) and sort_val.strip().lower() in SORT_LABELS
        else "relevance"
    )
    author_val = raw.get("author")
    author = author_val.strip() if isinstance(author_val, str) and author_val.strip() else None
    platform_val = raw.get("platform")
    platform = platform_val.strip().lower() if isinstance(platform_val, str) and platform_val.strip() else None
    is_fav = raw.get("is_favorite")
    if is_fav is not None:
        if isinstance(is_fav, str):
            is_fav = is_fav.strip().lower() in ("true", "1", "yes")
        elif not isinstance(is_fav, bool):
            is_fav = None
    cabinet = raw.get("cabinet")
    if not isinstance(cabinet, str) or cabinet.strip().lower() != "mine":
        cabinet = raw.get("view")
    cabinet = "mine" if isinstance(cabinet, str) and cabinet.strip().lower() == "mine" else None
    view = raw.get("view")
    view = view.strip().lower() if isinstance(view, str) else None
    return {
        "q": q,
        "sort": sort,
        "author": author,
        "platform": platform,
        "is_favorite": is_fav,
        "asset_id": asset_id,
        "quality_status": raw.get("quality_status") or None,
        "motion_band": raw.get("motion_band") or None,
        "tagged": tagged if isinstance(tagged, bool) else None,
        "shot_scale": _clean_multi(raw.get("shot_scale")),
        "camera": _clean_multi(raw.get("camera")),
        "direction": _clean_multi(raw.get("direction")),
        "subject_class": _clean_multi(raw.get("subject_class")),
        "subject_subclass": _clean_multi(raw.get("subject_subclass")),
        "media_type": _clean_multi(raw.get("media_type")),
        # 生成产物放行开关（卡 t_2096011b）：只有显式传 True 或 media_type 里含
        # `generated` 时，`_where()` 才不再默认排除 `assets.source='generated'`。
        "include_generated": raw.get("include_generated") in (True, "true", "1", "yes"),
        "mood": _clean_multi(raw.get("mood")),
        "mood_primary": _clean_multi(raw.get("mood_primary")),
        "usability": _clean_multi(raw.get("usability")),
        "hue_bucket": _clean_hue_bucket(raw.get("hue_bucket")),
        "dur_min": _clean_seconds(raw.get("dur_min")),
        "dur_max": _clean_seconds(raw.get("dur_max")),
        "tag_state": tag_state if tag_state in TAG_STATES else None,
        "cabinet": cabinet,
        # `view` 仍进字典：面板用它决定书架 vs 清单；`_is_default_facets_filter` 会豁免。
        "view": view,
        # ── 素材面两个开关（卡 t_3bdcc58c / t_fd79a057）─────────────────────────
        # `usable_only`：默认 **False**（卡 t_fd79a057 翻档：默认看全库，不滤口播）。
        #   默认值落在服务端规整层，所以 URL 直连、agent CLI、面板首屏拿到的是同一个
        #   数据集；要看「只看可用」必须显式传 `?usable_only=1`（可分享、可复现，
        #   不是前端记在内存里的偏好）。`INSP_USABLE_GATE=1` 可把缺省档拨回 ON。
        # `show_rejected`：默认 False = 隔离位（rejected/duplicate/pending_review）
        #   不进检索面与分面；传 1 原样回来。**没有删除路径**。
        "usable_only": usability.normalize_toggle(raw.get(usability.PARAM_USABLE)),
        "show_rejected": usability.normalize_toggle(
            raw.get(usability.PARAM_SHOW_REJECTED), default=False),
    }


#: `tags` 里被反复取用的键 → schema/021 的 STORED 生成列。
#: 为什么不直接 `tags->>'x'`：每行都要 detoast + 解析 jsonb，118k 行单列就是 ~850ms，
#: 分面要取 6 列 ⇒ 5s 起。生成列是窄 text 列，整表扫一遍 ~10ms。
#: 新键（打标管线以后加的维度）没有生成列也不报错，`_tag_expr()` 回退到 jsonb 取值。
_TAG_EXPR: dict[str, str] = {
    "shot_scale": "s.f_shot_scale",
    "camera": "s.f_camera",
    DIRECTION_TAG_KEY: "s.f_direction",
    "usability": "s.f_usability",
    "mood_primary": "s.f_mood_primary",
    "mood": "s.f_mood",
    "subject": "s.f_subject",
    "frame": "s.f_frame",
    "subject_class": "s.f_subject_class",
    "subject_subclass": "s.f_subject_subclass",
    "media_type": "s.f_media_type",
}


def _tag_expr(key: str, tag_param: str | None = None) -> str:
    """`tags` 某个键的取值表达式：有生成列用生成列，否则回退 `s.tags->>%(param)s`。"""
    col = _TAG_EXPR.get(key)
    if col:
        return col
    return f"s.tags->>%({tag_param})s" if tag_param else f"s.tags->>'{key}'"


def _tag_clause(key: str, selected: list[str], tag_param: str | None = None) -> str:
    """shot_scale / camera / direction 的多选子句：命中任一取值，或（含 `__untagged__` 时）没有该标签。"""
    parts: list[str] = []
    values = [v for v in selected if v != UNTAGGED]
    expr = _tag_expr(key, tag_param)
    if values:
        parts.append(f"{expr} = any(%({key})s::text[])")
    if UNTAGGED in selected:
        parts.append(f"{expr} is null")
    return "(" + " or ".join(parts) + ")"


def _where(f: dict[str, Any], exclude: Iterable[str] = (), extra: Iterable[str] = ()) -> str:
    """由规整后的筛选拼 WHERE。只拼固定 SQL 片段，所有取值都走绑定参数。

    `exclude` 里的维度不参与（分面计数要「排除自身筛选」）：
    asset_id / motion_band / shot_scale / camera / direction / duration / tag_state / q。
    `quality_status` 与 `tagged`（camera 语义）是旧参数，不是分面维度，始终生效。
    `extra` 是调用方追加的固定 SQL 子句。
    """
    skip = set(exclude)
    clauses: list[str] = list(extra)
    if f.get("q") and "q" not in skip:
        # 关键词语义**只有一个实现**：`panel/search.py::q_where()`（卡 t_e2ab3c1b）。
        # 面板与 `/api/search` 因此天然「同词同 total」，不靠对拍维护。
        # 旧写法是 `s.f_search_text ILIKE '%整串%' or s.asset_id = any(资产命中数组)`：
        #   * 不分词 —— 「地铁 强运镜」当整串找，永远 0 命中；
        #   * 不认词表 —— 「强运镜」找不到 motion_band=strong 的 11.7 万镜（面板 0 结果）；
        #   * ILIKE 通配符面 —— 搜 `100%` 会变成「匹配一切」。
        # 现在统一成 search.py 的「分词 AND + 字段 OR + 词表别名 + strpos 无通配符」。
        from . import search as search_layer  # 局部导入：search.py 顶层 import db（环形）
        q_clauses, _q_params = search_layer.q_where(f, alias="s")
        clauses.extend(q_clauses)
    if f.get("author") and "author" not in skip:
        clauses.append(f"{_AUTHOR_EXPR} = %(author)s")
    if f.get("platform") and "platform" not in skip:
        clauses.append("""(case
            when a.origin_url ilike '%%bilibili%%' or a.origin_url ilike '%%b23.tv%%' or a.bvid is not null then 'bilibili'
            when a.origin_url ilike '%%youtube%%' or a.origin_url ilike '%%youtu.be%%' then 'youtube'
            else 'local'
        end) = %(platform)s""")
    if f.get("subject_class") and "subject_class" not in skip:
        clauses.append("(a.subject_class = any(%(subject_class)s::text[]) or s.f_subject_class = any(%(subject_class)s::text[]))")
    if f.get("subject_subclass") and "subject_subclass" not in skip:
        clauses.append("(a.subject_subclass = any(%(subject_subclass)s::text[]) or s.f_subject_subclass = any(%(subject_subclass)s::text[]))")
    if f.get("media_type") and "media_type" not in skip:
        # `media_type=generated` 是**伪取值**（卡 t_2096011b）：真正的标记在
        # `assets.source='generated'`。为什么不打在 media_type 上 —— 那是受控词表，
        # `shots.tags.media_type` 有 trigger 校验，写 `generated` 会被库直接拒；
        # 而把 AI 产物混进「经典镜头/电影剧照/录屏」这套人类素材的分类维度里，
        # 本身就是错的口径。用户语义不变：显式筛 `generated` 才看得到生成内容。
        selected = f["media_type"]
        want_generated = GENERATED_MEDIA_TYPE in selected
        real_values = [v for v in selected if v != GENERATED_MEDIA_TYPE]
        if want_generated and real_values:
            clauses.append(
                "(a.media_type = any(%(media_type)s::text[]) "
                " or s.f_media_type = any(%(media_type)s::text[]) "
                " or a.source = %(generated_source)s::text)"
            )
        elif want_generated:
            clauses.append("a.source = %(generated_source)s::text")
        elif real_values:
            clauses.append("(a.media_type = any(%(media_type)s::text[]) or s.f_media_type = any(%(media_type)s::text[]))")
    if "media_type" not in skip and not f.get("include_generated") \
            and GENERATED_MEDIA_TYPE not in (f.get("media_type") or []):
        # 默认排除生成产物。写在 `_where` 里而不是各调用方各滤一次：列表、计数、
        # 分面的 global_where 都走这同一个函数，所以「筛出来 0 条」与「分面显示 0」
        # 天然是同一个口径（规则：展示端与统计端必须同源）。
        clauses.append("a.source is distinct from %(generated_source)s::text")
    # ADR-owned-cabinet：列表/计数/分面共用同一条专柜谓词。mine 是反转（只看 owned），
    # 其它所有入口（含未传 cabinet）都排除 owned；NULL rights 也落在默认墙这一侧。
    owned_expr = owned_status_sql("a")
    if f.get("cabinet") == "mine":
        clauses.append(f"{owned_expr} = %(owned_status)s")
    else:
        clauses.append(f"{owned_expr} is distinct from %(owned_status)s")
    # ── 素材面两条默认口径（卡 t_3bdcc58c）────────────────────────────────────
    # 都放在 `_where()` 里而不是各端各写一遍：列表 / 计数 / 分面的 global_where
    # 共用这一个函数，所以「面板筛出来的数」与「分面显示的数」结构上不可能漂。
    if f.get(usability.PARAM_SHOW_REJECTED):
        # 显式看隔离位 = 用户就是来翻被挂起/被判掉的资产的，一条隔离子句都不加。
        # 文件与行一个都没删（本卡禁破坏性删除），这里只是可见性开关。
        pass
    elif not f.get("quality_status"):
        # 没显式指定质量状态时，默认只看非隔离资产。
        # 反过来若 `?quality_status=rejected`，那条等值子句就是入口，必须让路 ——
        # 否则「已拒」那一档永远筛出 0 条，隔离位就成了看不见也撤不掉的黑洞。
        clauses.append(usability.visible_clause("a"))
    if (f.get(usability.PARAM_USABLE) and usability.PARAM_USABLE not in skip
            and f.get("cabinet") != "mine"):
        # 「可用素材」闸门：排除口播脸（has_face ∩ subject/reaction）与贴片字卡
        # （product / text-card）。谓词正本在 `panel/usability.py::gate_clause()`，
        # 检索层（别名 v）与面板（别名 s）拼出来的是同一句。零新算力：只读已落库窄列。
        clauses.append(usability.gate_clause("s"))
    if f.get("mood") and "mood" not in skip:
        clauses.append("s.f_mood = any(%(mood)s::text[])")
    if f.get("mood_primary") and "mood_primary" not in skip:
        clauses.append(_tag_clause("mood_primary", f["mood_primary"]))
    if f.get("usability") and "usability" not in skip:
        clauses.append(_tag_clause("usability", f["usability"]))
    if f.get("hue_bucket") and "hue_bucket" not in skip:
        # 色相桶是普通列（schema/027 的 STORED 生成列），不是 tags 里的键，
        # 所以直接做等值数组命中；`s.hue_bucket` 上有 idx_shots_hue_bucket 索引。
        clauses.append("s.hue_bucket = any(%(hue_bucket)s::text[])")
    if f["asset_id"] is not None and "asset_id" not in skip:
        clauses.append("s.asset_id = %(asset_id)s::bigint")
    if f["quality_status"] is not None:
        clauses.append("a.quality_status = %(quality_status)s::text")
    if f["motion_band"] is not None and "motion_band" not in skip:
        clauses.append("s.motion_band = %(motion_band)s::text")
    if f.get("is_favorite") is not None and "is_favorite" not in skip:
        clauses.append("coalesce(s.is_favorite, false) = true" if f["is_favorite"] else "coalesce(s.is_favorite, false) = false")
    if f["tagged"] is not None:
        clauses.append("(s.tags ? 'camera') = %(tagged)s::boolean")
    if f["shot_scale"] and "shot_scale" not in skip:
        clauses.append(_tag_clause("shot_scale", f["shot_scale"]))
    if f["camera"] and "camera" not in skip:
        clauses.append(_tag_clause("camera", f["camera"]))
    if f["direction"] and "direction" not in skip:
        clauses.append(f"({_tag_clause('direction', f['direction'], tag_param='direction_key')} or a.subject_class = any(%(direction)s::text[]))")
    if "duration" not in skip:
        if f["dur_min"] is not None:
            clauses.append("s.dur_sec >= %(dur_min)s::double precision")
        if f["dur_max"] is not None:
            clauses.append("s.dur_sec <= %(dur_max)s::double precision")
    if f["tag_state"] is not None and "tag_state" not in skip:
        has_any_semantic = _HAS_ANY_SEMANTIC
        clauses.append(
            has_any_semantic if f["tag_state"] == "any" else f"not {has_any_semantic}"
        )
    return ("where " + " and ".join(clauses)) if clauses else ""


def _params(f: dict[str, Any]) -> dict[str, Any]:
    params = dict(f)
    params["shot_scale"] = [v for v in f.get("shot_scale", []) if v != UNTAGGED]
    params["camera"] = [v for v in f.get("camera", []) if v != UNTAGGED]
    params["direction"] = [v for v in f.get("direction", []) if v != UNTAGGED]
    params["subject_class"] = [v for v in f.get("subject_class", []) if v != UNTAGGED]
    params["subject_subclass"] = [v for v in f.get("subject_subclass", []) if v != UNTAGGED]
    params["media_type"] = [v for v in f.get("media_type", []) if v not in (UNTAGGED, GENERATED_MEDIA_TYPE)]
    params["generated_source"] = GENERATED_SOURCE
    params["owned_status"] = OWNED_STATUS
    params["mood"] = [v for v in f.get("mood", []) if v != UNTAGGED]
    params["mood_primary"] = [v for v in f.get("mood_primary", []) if v != UNTAGGED]
    params["usability"] = [v for v in f.get("usability", []) if v != UNTAGGED]
    params["direction_key"] = DIRECTION_TAG_KEY
    params["semantic_keys"] = list(SEMANTIC_TAG_KEYS)
    if f.get("author"):
        params["author"] = f["author"]
    if f.get("platform"):
        params["platform"] = f["platform"]
    if f.get("q"):
        # 关键词参数（`t0…` / `c0_0…`）由 search.py 的同一个函数产出 —— `_where()` 与
        # `_params()` 都调它，所以「谁用 _where 谁就有对应参数」不会漏。
        # 代价是每个请求多查一次词表（taxonomies ~160 行，实测 <2 ms）。
        from . import search as search_layer  # 局部导入：search.py 顶层 import db（环形）
        _clauses, q_params = search_layer.q_where(f, alias="s")
        params.update(q_params)
    return params


_SHOTS_SELECT = f"""
select s.shot_id,
       s.asset_id,
       s.idx,
       s.start_sec,
       s.end_sec,
       s.dur_sec,
       s.motion_band,
       s.motion_value,
       s.tagged_at,
       coalesce(s.is_favorite, false) as is_favorite,
       s.favorited_at,
       s.tags->>'fps'           as fps,
       s.tags->>'camera'        as camera,
       s.tags->>'shot_scale'    as shot_scale,
       s.tags->>'frame'         as frame_desc,
       s.tags->>'subject'       as subject,
       s.tags->>'mood'          as mood,
       s.tags->>'color_tone'    as color_tone,
       s.tags->>'onscreen_text' as onscreen_text,
       s.tags->>'rhythm'        as rhythm,
       s.tags->>'rhythm_note'   as rhythm_note,
       s.tags->>'description'   as description,
       s.tags->>'subject_class'    as subject_class,
       s.tags->>'subject_subclass' as subject_subclass,
       s.tags->>'media_type'       as media_type,
       s.tags->>'has_person'       as has_person,
       s.tags->>'face_count'       as face_count,
       s.tags->>'usability'        as usability,
       s.tags->>'action'           as action,
       s.prompt_image,
       s.prompt_video,
       s.schema_version,
       s.dominant_hex,
       s.dominant_hue,
       s.key_hex,
       s.hue_bucket,
       s.key_hue_bucket,
       s.color_presence,
       a.title                  as asset_title,
       a.title,
       a.subject_class          as asset_subject_class,
       a.subject_subclass       as asset_subject_subclass,
       a.media_type             as asset_media_type,
       a.bvid,
       a.quality_status,
       a.local_path,
       {_AUTHOR_EXPR} as author
from shots s
join assets a on a.id = s.asset_id
left join up_videos u on u.bvid = a.bvid
"""

_FROM_SHOTS = """
from shots s
join assets a on a.id = s.asset_id
left join up_videos u on u.bvid = a.bvid
"""


def _clamp_page(limit: int | None, offset: int | None) -> tuple[int, int]:
    size = PAGE_SIZE_DEFAULT if not limit or limit <= 0 else min(int(limit), PAGE_SIZE_MAX)
    start = 0 if not offset or offset < 0 else int(offset)
    return size, start


def count_shots(
    asset_id: int | None = None,
    quality_status: str | None = None,
    motion_band: str | None = None,
    tagged: bool | None = None,
    *,
    q: str | None = None,
    sort: str | None = None,
    shot_scale: list[str] | None = None,
    camera: list[str] | None = None,
    direction: list[str] | None = None,
    subject_class: list[str] | None = None,
    subject_subclass: list[str] | None = None,
    media_type: list[str] | None = None,
    mood: list[str] | None = None,
    mood_primary: list[str] | None = None,
    usability: list[str] | None = None,
    hue_bucket: list[str] | None = None,
    dur_min: float | None = None,
    dur_max: float | None = None,
    tag_state: str | None = None,
    author: str | None = None,
    platform: str | None = None,
    is_favorite: bool | None = None,
    **extra: Any,
) -> int:
    f = normalize_filters(
        asset_id=asset_id, quality_status=quality_status, motion_band=motion_band,
        tagged=tagged, q=q, sort=sort,
        shot_scale=shot_scale, camera=camera, direction=direction,
        subject_class=subject_class, subject_subclass=subject_subclass,
        media_type=media_type, mood=mood,
        mood_primary=mood_primary, usability=usability, hue_bucket=hue_bucket,
        dur_min=dur_min, dur_max=dur_max, tag_state=tag_state,
        author=author, platform=platform, is_favorite=is_favorite,
        # `**extra` 必须转发。这里原本把它丢了：面板是 `db.count_shots(**f)` 调的，
        # 于是 `f` 里凡是签名没列出的键都会**静默失效**（实测：`usable_only='0'`
        # 传进来被丢掉，「看全库」与「只看可用」数出同一个数）。守卫见
        # `tests/test_usability_gate_t_3bdcc58c.py::test_extra_filter_keys_are_forwarded`。
        **extra,
    )
    row = _fetch_one(f"select count(*) as n {_FROM_SHOTS} {_where(f)}", _params(f))
    return int(row.get("n") or 0)


def list_shots(
    asset_id: int | None = None,
    quality_status: str | None = None,
    motion_band: str | None = None,
    tagged: bool | None = None,
    limit: int | None = None,
    offset: int | None = None,
    *,
    q: str | None = None,
    sort: str | None = None,
    shot_scale: list[str] | None = None,
    camera: list[str] | None = None,
    direction: list[str] | None = None,
    subject_class: list[str] | None = None,
    subject_subclass: list[str] | None = None,
    media_type: list[str] | None = None,
    mood: list[str] | None = None,
    mood_primary: list[str] | None = None,
    usability: list[str] | None = None,
    hue_bucket: list[str] | None = None,
    dur_min: float | None = None,
    dur_max: float | None = None,
    tag_state: str | None = None,
    author: str | None = None,
    platform: str | None = None,
    is_favorite: bool | None = None,
    **extra: Any,
) -> list[dict[str, Any]]:
    f = normalize_filters(
        asset_id=asset_id, quality_status=quality_status, motion_band=motion_band,
        tagged=tagged, q=q, sort=sort,
        shot_scale=shot_scale, camera=camera, direction=direction,
        subject_class=subject_class, subject_subclass=subject_subclass,
        media_type=media_type, mood=mood,
        mood_primary=mood_primary, usability=usability, hue_bucket=hue_bucket,
        dur_min=dur_min, dur_max=dur_max, tag_state=tag_state,
        author=author, platform=platform, is_favorite=is_favorite,
        **extra,   # 同 count_shots：不转发就会静默吞掉面板传来的素材面开关
    )
    size, start = _clamp_page(limit, offset)
    sort_val = f.get("sort") or "relevance"

    # 「按相关度 + 有关键词」走检索层同一份 score（卡 t_e2ab3c1b）：
    # 面板与 `/api/search` 不仅 total 相同，**排序也相同** —— 同一个 `q_score()`。
    # 旧写法是面板自己的 `case when a.title ILIKE '%整串%' then 1 … end, s.asset_id, s.idx`：
    #   * 整串 ILIKE → 多词查询恒 0 命中；
    #   * 标题命中排第 1 档 + 按 asset_id 聚簇 → 一条素材的连续镜头霸屏整页。
    if sort_val == "relevance" and f.get("q"):
        from . import search as search_layer  # 局部导入：search.py 顶层 import db（环形）
        score_sql = search_layer.q_score(f, alias="s")
        rows = _fetch_all(
            f"""
            with matched as (
                select s.shot_id, ({score_sql}) as score
                {_FROM_SHOTS}
                {_where(f)}
            ),
            paged as (
                select shot_id, score from matched
                order by score desc, shot_id asc
                limit %(limit)s offset %(offset)s
            )
            {_SHOTS_SELECT}
            join paged p on p.shot_id = s.shot_id
            order by p.score desc, s.shot_id asc
            """,
            {**_params(f), "limit": size, "offset": start},
        )
        return [dict(row) for row in rows]

    if sort_val == "dur_asc":
        order_sql = "order by s.dur_sec asc, s.asset_id, s.idx"
    elif sort_val == "dur_desc":
        order_sql = "order by s.dur_sec desc, s.asset_id, s.idx"
    elif sort_val == "motion_desc":
        order_sql = "order by coalesce(s.motion_value, 0) desc, s.asset_id, s.idx"
    elif sort_val == "newest":
        order_sql = "order by s.shot_id desc"
    else:
        # 无关键词的相关度 = 全 0，等价于「按素材聚簇展示」（旧行为）
        order_sql = "order by s.asset_id, s.idx"

    rows = _fetch_all(
        f"""
        with matched as (
            select s.shot_id, s.asset_id, s.idx, s.dur_sec, s.motion_value,
                   s.f_subject, s.f_frame, a.title, {_AUTHOR_EXPR} as author
            {_FROM_SHOTS}
            {_where(f)}
        ),
        paged as (
            select shot_id from matched
            {order_sql.replace('s.f_subject', 'f_subject').replace('s.f_frame', 'f_frame').replace('a.title', 'title').replace(f'{_AUTHOR_EXPR}', 'author').replace('s.dur_sec', 'dur_sec').replace('s.motion_value', 'motion_value').replace('s.asset_id', 'asset_id').replace('s.idx', 'idx').replace('s.shot_id', 'shot_id')}
            limit %(limit)s offset %(offset)s
        )
        {_SHOTS_SELECT}
        join paged on paged.shot_id = s.shot_id
        {order_sql}
        """,
        {**_params(f), "limit": size, "offset": start},
    )
    return [dict(row) for row in rows]


# --------------------------------------------------------------------------- #
# 检索（/api/search）：给 agent 与面板共用的关键词检索
# --------------------------------------------------------------------------- #

#: 检索命中上限（防一次拉爆整库；调用方可下调不能上调）
SEARCH_LIMIT_DEFAULT = 20
SEARCH_LIMIT_MAX = 100

_SEARCH_SELECT = """
select s.shot_id,
       s.asset_id,
       s.idx,
       s.start_sec,
       s.end_sec,
       s.dur_sec,
       s.motion_band,
       s.motion_value,
       coalesce(s.is_favorite, false) as is_favorite,
       s.tags->>'camera'           as camera,
       s.tags->>'shot_scale'       as shot_scale,
       s.tags->>'mood'             as mood,
       s.tags->>'color_tone'       as color_tone,
       s.tags->>'subject_class'    as subject_class,
       s.tags->>'subject_subclass' as subject_subclass,
       s.tags->>'media_type'       as media_type,
       s.dominant_hex,
       s.key_hex,
       s.hue_bucket,
       s.key_hue_bucket,
       s.color_presence,
       a.title,
       a.subject_class             as asset_subject_class,
       a.subject_subclass          as asset_subject_subclass,
       a.media_type                as asset_media_type,
       a.bvid,
       a.quality_status,
       a.local_path
  from shots s
  join assets a on a.id = s.asset_id
 where a.quality_status in ('accepted', 'duplicate')
"""

#: 关键词在这些文本列里找。分类字段同时按 value 与 label_zh 匹配，
#: 所以用户敲「电竞」或「esports」都能命中。
#:
#: 顺序有意义：`OR` 从左到右短路求值，把命中率最高、单行最便宜的一列放最前。
#: `s.f_search_text` 是 schema/021 的生成列（7 个 tags 键拼好的一列）：旧写法是
#: 7 个 `tags->>'x' ILIKE`，每行都要 detoast + 解析 jsonb —— 实测 q='雨' 的
#: `count_search_shots` 4.3s、分面 45s，其中绝大部分是这 7 次 jsonb 解析。
#: 拼成一列后只剩 1 次 ILIKE（窄 text 列，整表并行扫 ~0.3s）。
#: ⚠ 卡 t_51d0eaf2 后这里**不再有**任何调用方：资产层 q 口径走 `_ASSET_Q_PREDICATE`
#: （标题/博主/中文分类/BV 号，不含镜头文本），镜头层关键词走 `panel/search.py::q_where`。
#: 保留这份清单只为说明 `f_search_text` 的存在理由；别再拿它拼第二条口径。
_SEARCH_TEXT_COLUMNS = (
    "s.f_search_text",
    "a.title",
    "a.subject_class",
    "a.subject_subclass",
)


def search_shots(
    q: str = "",
    *,
    limit: int | None = None,
    offset: int | None = None,
    subject_class: Any = None,
    subject_subclass: Any = None,
    media_type: Any = None,
    camera: Any = None,
    shot_scale: Any = None,
    motion_band: Any = None,
    dur_min: Any = None,
    dur_max: Any = None,
    has_tag: Any = None,
    asset_id: Any = None,
    sort: str | None = None,
    author: Any = None,
    platform: Any = None,
) -> list[dict[str, Any]]:
    """关键词检索：`q` 在标题/语义文本/分类里 LIKE，受控字段可再精确筛一层。

    只读、有上限、无副作用。返回行的键名与 `/api/shots` 的 `shot_json()` 对齐，
    agent 端只需认一套字段。
    """
    size = SEARCH_LIMIT_DEFAULT if not limit or limit <= 0 else min(int(limit), SEARCH_LIMIT_MAX)
    start = max(0, int(offset or 0))
    tagged_val = None
    tag_state_val = None
    if has_tag:
        ht = str(has_tag).strip().lower()
        if ht in ("yes", "true", "1"):
            tagged_val = True
            tag_state_val = "any"
        elif ht in ("no", "false", "0"):
            tagged_val = False
            tag_state_val = "none"

    return list_shots(
        q=q,
        subject_class=subject_class,
        subject_subclass=subject_subclass,
        media_type=media_type,
        camera=camera,
        shot_scale=shot_scale,
        motion_band=motion_band,
        dur_min=dur_min,
        dur_max=dur_max,
        tagged=tagged_val,
        tag_state=tag_state_val,
        asset_id=asset_id,
        sort=sort,
        author=author,
        platform=platform,
        limit=size,
        offset=start,
    )


def count_search_shots(
    q: str = "",
    *,
    subject_class: Any = None,
    subject_subclass: Any = None,
    media_type: Any = None,
    camera: Any = None,
    shot_scale: Any = None,
    motion_band: Any = None,
    dur_min: Any = None,
    dur_max: Any = None,
    has_tag: Any = None,
    asset_id: Any = None,
    author: Any = None,
    platform: Any = None,
    **kwargs: Any,
) -> int:
    tagged_val = None
    tag_state_val = None
    if has_tag:
        ht = str(has_tag).strip().lower()
        if ht in ("yes", "true", "1"):
            tagged_val = True
            tag_state_val = "any"
        elif ht in ("no", "false", "0"):
            tagged_val = False
            tag_state_val = "none"

    return count_shots(
        q=q,
        subject_class=subject_class,
        subject_subclass=subject_subclass,
        media_type=media_type,
        camera=camera,
        shot_scale=shot_scale,
        motion_band=motion_band,
        dur_min=dur_min,
        dur_max=dur_max,
        tagged=tagged_val,
        tag_state=tag_state_val,
        asset_id=asset_id,
        author=author,
        platform=platform,
    )


# --------------------------------------------------------------------------- #
# 词表中文名
# --------------------------------------------------------------------------- #

@lru_cache(maxsize=1)
def taxonomy_labels() -> dict[tuple[str, str], str]:
    """`{(kind, value): label_zh}`，读 `taxonomies` 表，进程内缓存（词表基本不变）。

    读库失败会抛异常（`lru_cache` 不缓存异常，下次调用会重试）。返回的字典是共享缓存，
    调用方不得修改。
    """
    rows = _fetch_all("select kind, value, label_zh from taxonomies")
    return {(r["kind"], r["value"]): r["label_zh"] for r in rows}


def taxonomy_values(kind: str) -> list[str]:
    """某个 kind 的词表全量值（value 升序，确定性顺序）。

    筛选弹层用词表全量渲染（库内 0 计数的值也要出现），词表升版后新值立刻可选。
    读库失败抛异常，由调用方退避——不让分面查询挂掉。
    """
    rows = _fetch_all(
        "select value from taxonomies where kind = %(kind)s order by value",
        {"kind": kind},
    )
    return [r["value"] for r in rows]


# --------------------------------------------------------------------------- #
# 分面计数
# --------------------------------------------------------------------------- #

_FACETS_TTL_SEC = 300.0
#: `data` 的形状是 `{shelf_key: {"at": ts, "result": 快照}}`，而不是单个快照。
#: 为什么不整个换掉结构：`tests/test_job_queue_t_113f2dfb.py` 靠
#: `_FACETS_CACHE["data"] = None` 清缓存（测试间污染那条），保留外层键名它就照旧生效。
#: 为什么要按开关分键：闸门 ON/OFF、show_rejected ON/OFF 是**不同的结果集**，
#: 共用一格缓存会把「关闸门」的数发给「开闸门」的请求 —— 那是数字互斥，不是慢。
_FACETS_CACHE: dict[str, Any] = {"at": 0.0, "data": None}

#: 素材面两个开关（会改结果集，必须进缓存键）
_SHELF_KEYS: tuple[str, ...] = (usability.PARAM_USABLE, usability.PARAM_SHOW_REJECTED, "cabinet")


def _shelf_cache_key(f: dict[str, Any]) -> str:
    return "|".join("1" if f.get(k) else "0" for k in _SHELF_KEYS)


def _is_default_facets_filter(f: dict[str, Any]) -> bool:
    """判断筛选参数是否为全量默认条件（无任何收窄条件）。

    无参请求占分面查询的 95% 以上，命中默认条件时走轻量 TTL 缓存。
    """
    for k, v in f.items():
        # `include_generated` 不参与「是否默认条件」的判断：它的缺省值 False 是一个
        # **有语义的布尔**（默认排除生成产物），不是「没筛」。把它算进来会让
        # `_is_default_facets_filter()` 永远返回 False，分面缓存整块失效（95% 的
        # 请求都走这条缓存）。`tagged` 不一样 —— 它的 False 是「只看没打标的」，
        # 所以只豁免这一个键，不放宽成「False 一律当没筛」。
        # 同一个道理豁免 `usable_only`（缺省 True = 产品默认档，不是「有筛选」）与
        # `show_rejected`（缺省 False）。两者的取值差异由 `_shelf_cache_key()` 分键，
        # 不会因为豁免就共用同一份快照。
        if k in ("sort", "view", "include_generated", *(_SHELF_KEYS)):
            continue
        if v not in (None, [], ""):
            return False
    return True


#: 分面维度（= `_where(exclude=...)` 认的键）。`_facets_query()` 一次扫描按这些维度出分支。
_FACET_DIMS: tuple[str, ...] = (
    "motion_band",
    "shot_scale",
    "camera",
    "direction",
    "usability",
    "mood_primary",
    "duration",
    "tag_state",
    "asset_id",
)

#: 分面维度 → `normalize_filters()` 里对应的筛选键（duration 拆成上下界两个键）。
_DIM_FILTER_KEYS: dict[str, tuple[str, ...]] = {
    "motion_band": ("motion_band",),
    "shot_scale": ("shot_scale",),
    "camera": ("camera",),
    "direction": ("direction",),
    "usability": ("usability",),
    "mood_primary": ("mood_primary",),
    "duration": ("dur_min", "dur_max"),
    "tag_state": ("tag_state",),
    "asset_id": ("asset_id",),
}


def _dim_clause(f: dict[str, Any], dim: str) -> str:
    """单个分面维度的筛选子句（空串 = 该维度未筛）。

    **刻意复用 `_where()`**：分面「排除自身筛选」的口径必须与列表/计数查询同源，
    否则会出现「分面说 12 条、点进去 11 条」。做法是把该维度的键单独喂给
    `normalize_filters()`，再取 `_where()` 里那段子句原文。
    """
    keys = _DIM_FILTER_KEYS[dim]
    if not any(f.get(k) not in (None, [], "") for k in keys):
        return ""
    sub = {k: f.get(k) for k in keys}
    # 素材面两个开关必须**原样带进**子筛选：子字典是新起的，`normalize_filters()`
    # 会给 `usable_only` 填默认值 True —— 不带的话，用户显式 `?usable_only=0` 看全库时，
    # 分面某一维的分支仍会被闸门砍一遍，于是「列表 17.4 万、分面 8.1 万」（实测过的坑）。
    for shelf_key in _SHELF_KEYS:
        sub[shelf_key] = f.get(shelf_key)
    # `exclude=PARAM_USABLE`：闸门由 `_facets_query()` 里的分支子句统一管
    # （`shelf_usable` 恒吃闸门、`shelf_all` 恒豁免、其余维跟随开关），
    # 混进维度子句就没法只豁免「全库」那一支了。
    where = _where(normalize_filters(**sub), exclude=(usability.PARAM_USABLE,))
    return where[len("where "):] if where else ""


def _facets_query(f: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """分面计数的**唯一** SQL：一次 shots 扫描算出全部分面（返回 `(sql, params)`）。

    为什么拼成一条：每个维度统计时都要「排除它自己的筛选」，最直白的写法是每个维度
    一条 `select … group by 1 where <其余筛选>`；9 个维度 = 9 次整表扫，带 q 时每次
    还要把 7 个 jsonb 键解析一遍 —— 实测 `db.facets(q='雨')` 45s（11 条独立聚合）。

    曾经用 `WITH base AS MATERIALIZED` + 9 个 `UNION ALL` 分支共享一次扫描，
    但**物化 CTE 禁止并行**：被多次引用的 CTE 必须在 leader 里物化，172k 行只能
    单进程扫。实测 `q=夜景` 的 base 物化 361 ms，而同一个 WHERE 的 `count(*)`
    走 4 worker Parallel Seq Scan 只要 89 ms（卡 t_ddb9171b）。

    现在改成顶层 `GROUP BY` + `CROSS JOIN LATERAL (values (维度, 取值)…)`：
    没有 CTE ⇒ planner 可以选并行扫描；「排除自身筛选」改写成
    `(k.dim = '<维度>' OR <该维度的 _dim_clause>)`。子句原文仍然来自
    `_dim_clause()` → `_where()`，口径与列表/计数同源，不另写一份筛选逻辑。

    `tags->>'x'` 也不再出现在任何 WHERE 里。
    """
    params = _params(f)
    params["w"] = DUR_BUCKET_WIDTH
    params["last"] = DUR_BUCKET_COUNT - 1

    flags = {dim: _dim_clause(f, dim) for dim in _FACET_DIMS}
    # 时长桶：仍然按 DUR_BUCKET_WIDTH 等宽分，最后一桶开口（Python 侧 hi 为 None）。
    duration_val = (
        "greatest(0, least(floor(s.dur_sec / %(w)s::int)::int, %(last)s::int))::text"
    )
    vals_sql = ",\n  ".join((
        "('motion_band', s.motion_band::text)",
        "('shot_scale', s.f_shot_scale::text)",
        "('camera', s.f_camera::text)",
        "('direction', s.f_direction::text)",
        "('usability', s.f_usability::text)",
        "('mood_primary', s.f_mood_primary::text)",
        "('asset_id', s.asset_id::text)",
        f"('duration', {duration_val})",
        # 命中总数 = 「所有维度筛选都生效」的那一支：它等价于 count_shots(同一个 f)。
        # 页面本来就既要分面又要总数，一次扫描把两个都拿到，省掉一次整表扫描。
        "('total', null::text)",
        # 打标状态三口径（与旧 lateral values ('all', total), ('any', tagged) 同源）。
        "('tag_state', 'all')",
        "('tag_state', 'any')",
        "('tag_state', 'none')",
        # ── 素材面两个数（卡 t_3bdcc58c）：同一次扫描，零额外扫描 ──────────────
        # 页头要显示「可用 X / 全库 Y」并让用户一键还原。这两支与上面所有维度共用
        # 同一次 shots 扫描；`shelf_usable` 恒吃闸门谓词、`shelf_all` 恒豁免，
        # 于是「开着闸门也能看见被砍掉了多少」，而不是只报一个孤零零的数。
        "('shelf_usable', null::text)",
        "('shelf_all', null::text)",
    ))

    clauses: list[str] = []
    # 闸门不进 global_where（进就没法只豁免 `shelf_all` 那一支），由下面两条分支子句管。
    global_where = _where(f, exclude=(*_FACET_DIMS, usability.PARAM_USABLE))
    if global_where:
        clauses.append(
            global_where[len("where "):] if global_where.startswith("where ") else global_where
        )
    gate = usability.gate_clause("s")
    follow = gate if f[usability.PARAM_USABLE] else "true"
    # 1) `shelf_usable` 那一支：无论开关怎么拨，都必须是「闸门 ON」的口径。
    clauses.append(f"(k.dim <> 'shelf_usable' or {gate})")
    # 2) 其余每一支（含 total 与各分面维）：跟随当前开关；`shelf_all` 永远豁免。
    clauses.append(f"(k.dim = 'shelf_all' or k.dim = 'shelf_usable' or {follow})")
    for dim, clause in flags.items():
        if clause:
            # 只豁免「它自己那一维」；total 行没有任何 k.dim = 'total' 豁免，所以吃全部分面筛选。
            clauses.append(f"((k.dim = '{dim}') or {clause})")
    # duration 分支：dur_sec 为空的行没有桶（与旧 UNION 分支同一口径）。
    clauses.append("(k.dim <> 'duration' or s.dur_sec is not null)")
    # tag_state 的 any / none 口径（all 不加额外谓词）。
    clauses.append(f"(k.dim <> 'tag_state' or k.val <> 'any' or {_HAS_ANY_SEMANTIC})")
    clauses.append(f"(k.dim <> 'tag_state' or k.val <> 'none' or not {_HAS_ANY_SEMANTIC})")
    where_sql = ("where " + "\n  and ".join(clauses)) if clauses else ""

    sql = (
        "select k.dim as dim, k.val::text as val, count(*) as n,\n"
        "       min(case when k.dim = 'duration' then s.dur_sec end) as lo,\n"
        "       max(case when k.dim = 'duration' then s.dur_sec end) as hi\n"
        f"{_FROM_SHOTS}"
        f"cross join lateral (values\n  {vals_sql}\n) as k(dim, val)\n"
        f"{where_sql}\n"
        "group by 1, 2"
    )
    return sql, params


def _tag_items(
    kind: str | tuple[str, ...],
    selected: list[str],
    counts: dict[str | None, int],
    labels: dict[tuple[str, str], str],
    *,
    taxonomy_values: list[str] | None = None,
) -> list[dict[str, Any]]:
    """一个标签维度的分面条目：计数由 `_facets_query()` 一次扫描算好，这里只排版。

    `__untagged__` 永远排最后。`taxonomy_values`：词表全量值（按词表序），给了就
    **始终渲染全部词表值**——库内 0 计数的值也显示（count=0），保证「词表升版后新值
    立刻能在筛选弹层里选」，而不是等打标跑到才冒出来。
    """
    kinds = (kind,) if isinstance(kind, str) else kind
    selected_set = set(selected)

    if taxonomy_values is not None:
        # 稳定排序：计数降序，同计数保持词表序；0 计数的词表值垫底但不缺席
        values = sorted(
            [v for v in taxonomy_values if v != UNTAGGED],
            key=lambda v: -counts.get(v, 0),
        )
        values += [v for v in selected if v != UNTAGGED and v not in set(taxonomy_values)]
    else:
        values = [v for v in counts if v is not None]
        values += [v for v in selected if v != UNTAGGED and v not in counts]
        values.sort(key=lambda v: (-counts.get(v, 0), v))

    def _label_for(val: str) -> str:
        for k in kinds:
            if (k, val) in labels:
                return labels[(k, val)]
        return val

    items = [
        {
            "value": v,
            "label": _label_for(v),
            "count": counts.get(v, 0),
            "active": v in selected_set,
        }
        for v in values
    ]
    items.append(
        {
            "value": UNTAGGED,
            "label": "未打标",
            "count": counts.get(None, 0),
            "active": UNTAGGED in selected_set,
        }
    )
    return items


def facets(*, fresh: bool = False, **filters: Any) -> dict[str, Any]:
    """分面计数。每个维度统计时**排除它自己的筛选**，让用户看到「选别的会剩多少」。

    入参与 `list_shots` 的筛选参数同名（`asset_id` / `quality_status` / `motion_band` /
    `tagged` / `shot_scale` / `camera` / `direction` / `usability` / `mood_primary` /
    `dur_min` / `dur_max` / `tag_state`），
    非法值降级为不过滤，未识别的键被忽略。返回的键名固定（见 docs/panel-redesign-v0.2.md §6.2）；
    **不含 URL**——URL 由 app 层生成，db 层不拼 URL。

    时长直方图：11 个桶（0-2,…,18-20,20+，最后一桶 `hi` 为 `None`），`pct` 相对
    最高的那个桶（最高 = 100），便于直接当柱高。

    对于无收窄条件的默认筛选（占首屏 >95% 请求），使用 `_FACETS_CACHE`（默认 30s TTL）缓存，
    避免每次全表多次扫描消耗数秒。
    """
    import copy as _copy
    import time as _t

    f = normalize_filters(**filters)
    is_default = _is_default_facets_filter(f)
    key = _shelf_cache_key(f)

    if not fresh and is_default:
        entries = _FACETS_CACHE.get("data")
        hit = entries.get(key) if isinstance(entries, dict) else None
        if isinstance(hit, dict) and (_t.time() - float(hit.get("at", 0.0))) < _FACETS_TTL_SEC:
            return _copy.deepcopy(hit["result"])

    result = _facets_uncached(f)
    if is_default:
        entries = _FACETS_CACHE.get("data")
        if not isinstance(entries, dict):
            entries = {}
        entries[key] = {"at": _t.time(), "result": _copy.deepcopy(result)}
        _FACETS_CACHE.update({"at": _t.time(), "data": entries})
    return result


def _facets_uncached(f: dict[str, Any]) -> dict[str, Any]:
    try:
        labels = taxonomy_labels()
    except Exception:  # noqa: BLE001 - 词表读不到就退回原值，不拖垮分面
        labels = {}
    # usability / mood_primary 弹层按词表全量渲染；词表读不到时退回「仅库内出现过的值」
    try:
        usab_values = taxonomy_values("usability")
    except Exception:  # noqa: BLE001
        usab_values = None
    try:
        mood_values = taxonomy_values("mood_primary")
    except Exception:  # noqa: BLE001
        mood_values = None

    # 一次扫描算出全部分面（见 `_facets_query()` 的说明）。
    sql, params = _facets_query(f)
    with connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        facet_rows = cur.fetchall()

    # 按维度拆开：value 分支 → counts[维度][取值]；duration 分支额外带 min/max。
    counts: dict[str, dict[Any, int]] = {dim: {} for dim in _FACET_DIMS}
    dur_rows: dict[int, Any] = {}
    total_matched = 0
    # 素材面两个数（`_facets_query()` 的 shelf_usable / shelf_all 分支）。
    # 与 `total` 一样是「一次扫描顺带出来的列」，不是第二次查询。
    shelf_matched: dict[str, int] = {"usable": 0, "all": 0}
    for r in facet_rows:
        dim, val = r["dim"], r["val"]
        if dim == "total":
            total_matched = int(r["n"])
            continue
        if dim == "shelf_usable":
            shelf_matched["usable"] = int(r["n"])
            continue
        if dim == "shelf_all":
            shelf_matched["all"] = int(r["n"])
            continue
        if dim == "duration":
            if val is not None:
                dur_rows[int(val)] = r
            continue
        counts[dim][int(val) if dim == "asset_id" else val] = int(r["n"])

    # 运动强度
    band_counts = counts["motion_band"]
    motion_total = sum(band_counts.values())
    band_total = sum(band_counts.get(v, 0) for v in MOTION_BAND_LABELS)
    motion_bands = [
        {
            "value": value,
            "label": label,
            "count": band_counts.get(value, 0),
            "share": round(band_counts.get(value, 0) * 100.0 / band_total, 1)
            if band_total
            else 0.0,
            "active": f["motion_band"] == value,
        }
        for value, label in MOTION_BAND_LABELS.items()
    ]

    # 景别 / 机位 / 内容方向
    shot_scales = _tag_items("shot_scale", f["shot_scale"], counts["shot_scale"], labels)
    cameras = _tag_items("camera", f["camera"], counts["camera"], labels)
    directions = _tag_items(
        DIRECTION_TAXONOMY_KINDS, f["direction"], counts["direction"], labels
    )

    # 可用性 / 主情绪（v3 词表）：弹层按词表全量渲染，0 计数值也在
    usabilities = _tag_items(
        "usability", f["usability"], counts["usability"], labels,
        taxonomy_values=usab_values,
    )
    moods_primary = _tag_items(
        "mood_primary", f["mood_primary"], counts["mood_primary"], labels,
        taxonomy_values=mood_values,
    )

    # 时长直方图（分支已排除时长自身筛选，且只要 dur_sec 非空的行）
    last = DUR_BUCKET_COUNT - 1
    peak = max((int(r["n"]) for r in dur_rows.values()), default=0)
    dur_lo, dur_hi = f["dur_min"], f["dur_max"]
    buckets = []
    for i in range(DUR_BUCKET_COUNT):
        lo = i * DUR_BUCKET_WIDTH
        hi = lo + DUR_BUCKET_WIDTH if i < last else None
        n = int(dur_rows[i]["n"]) if i in dur_rows else 0
        in_range = (dur_hi is None or lo <= dur_hi) and (
            dur_lo is None or hi is None or hi > dur_lo
        )
        buckets.append(
            {
                "lo": lo,
                "hi": hi,
                "count": n,
                "pct": round(n * 100.0 / peak, 1) if peak else 0.0,
                "in_range": in_range,
            }
        )
    mins = [float(r["lo"]) for r in dur_rows.values() if r["lo"] is not None]
    maxs = [float(r["hi"]) for r in dur_rows.values() if r["hi"] is not None]
    durations = {
        "buckets": buckets,
        "min": round(min(mins), 2) if mins else None,
        "max": round(max(maxs), 2) if maxs else None,
    }

    # 打标状态（以 SEMANTIC_TAG_KEYS 任一键存在为准；分支已排除 tag_state 自身筛选）
    ts_counts = counts["tag_state"]
    total = int(ts_counts.get("all", 0))
    tagged_n = int(ts_counts.get("any", 0))
    untagged_n = int(ts_counts.get("none", total - tagged_n))
    tag_states = [
        {"value": "", "label": "全部", "count": total, "active": f["tag_state"] is None},
        {"value": "any", "label": "已打标", "count": tagged_n, "active": f["tag_state"] == "any"},
        {
            "value": "none",
            "label": "未打标",
            "count": untagged_n,
            "active": f["tag_state"] == "none",
        },
    ]

    # 资产
    asset_counts = counts["asset_id"]
    asset_ids = set(asset_counts)
    if f["asset_id"] is not None:
        asset_ids.add(f["asset_id"])
    assets = [
        {
            "value": aid,
            "label": f"#{aid} · {asset_counts.get(aid, 0)} 镜",
            "count": asset_counts.get(aid, 0),
            "active": f["asset_id"] == aid,
        }
        for aid in sorted(asset_ids)
    ]

    return {
        "total": total_matched,
        # ── 素材面（卡 t_3bdcc58c）：页头「可用 X / 全库 Y」与一键还原的口径正本 ──
        # usable = 闸门 ON 时的命中数；all = 同一份筛选去掉闸门的命中数。
        # 两者与 `total` 出自**同一次扫描**（见 `_facets_query()`），所以页面上
        # 「共 N 条」与这两个数永远不可能互斥。开关关掉时 usable == all == total。
        "usable_count": shelf_matched["usable"],
        "all_count": shelf_matched["all"],
        "usable_only": bool(f[usability.PARAM_USABLE]),
        "show_rejected": bool(f[usability.PARAM_SHOW_REJECTED]),
        "motion_total": motion_total,
        "motion_bands": motion_bands,
        "shot_scales": shot_scales,
        "cameras": cameras,
        "directions": directions,
        "direction": directions,
        "usabilities": usabilities,
        "moods_primary": moods_primary,
        "durations": durations,
        "tag_states": tag_states,
        "assets": assets,
    }


# --------------------------------------------------------------------------- #
# 书架聚合数据（Bookshelf Data）
# --------------------------------------------------------------------------- #

_BOOKSHELF_TTL_SEC = 15.0
_BOOKSHELF_COUNTS_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
_BOOKSHELF_DATA_CACHE: dict[str, Any] = {}  # view -> {at, data}


def bookshelf_counts() -> dict[str, int]:
    """返回各类书架专柜的数量统计（用于切换条选项卡徽章）。"""
    cached = _BOOKSHELF_COUNTS_CACHE["data"]
    if cached is not None and (time.time() - float(_BOOKSHELF_COUNTS_CACHE["at"])) < _BOOKSHELF_TTL_SEC:
        return dict(cached)
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute(
                "select count(distinct subject_class) as n from assets a "
                f"where subject_class is not null and {_OWNED_EXCLUDE_SQL}"
            )
            cat_n = int((cur.fetchone() or {}).get("n") or 0)
            cur.execute(
                f"""
                select count(distinct {_AUTHOR_EXPR}) as n
                from assets a
                left join up_videos u on u.bvid = a.bvid
                where a.quality_status = 'accepted'
                  and {_OWNED_EXCLUDE_SQL}
                """
            )
            author_n = int((cur.fetchone() or {}).get("n") or 1)
            # 走 idx_shots_is_favorite 部分索引；`coalesce(is_favorite, false)` 会禁用索引、扫 10 万行。
            cur.execute(
                "select count(*) as n from shots s "
                f"join assets a on a.id = s.asset_id where s.is_favorite = true "
                f"and {_OWNED_EXCLUDE_SQL}"
            )
            fav_n = int((cur.fetchone() or {}).get("n") or 0)
            result = {
                "category": max(cat_n, 10),
                "author": max(author_n, 1),
                "platform": 3,
                "favorite": fav_n,
            }
            _BOOKSHELF_COUNTS_CACHE.update({"at": time.time(), "data": result})
            return dict(result)
    except Exception:
        return {"category": 10, "author": 1, "platform": 3, "favorite": 0}


def _bookshelf_cache_get(view: str) -> list[dict[str, Any]] | None:
    cached = _BOOKSHELF_DATA_CACHE.get(view)
    if cached is not None and (time.time() - float(cached["at"])) < _BOOKSHELF_TTL_SEC:
        return list(cached["data"])
    return None


def _bookshelf_cache_put(view: str, data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    _BOOKSHELF_DATA_CACHE[view] = {"at": time.time(), "data": data}
    return data


def _bookshelf_author_fast() -> list[dict[str, Any]]:
    """无搜索的按博主书架：asset 级聚合 + LATERAL 预览，避免 10 万行窗口函数。

    预览取数走「逐 asset 取最新 4 镜 → 组内窗口留前 4」（卡 t_5694992a）：
    旧写法 `order by shot_id desc limit 4` 配 `asset_id = any(数组)` 谓词只有
    shots_pkey 能用，每组倒序白扫 ~5.6 万行（实测 1.07s，首页第二慢点）；
    `idx_shots_asset_shot_desc` 让每资产 0.008ms 取到 4 条，整段 ~11ms。
    语义等价性：某组 top-4 ⊆ 该组所有 asset 各自 top-4 的并集
    （POC 03 对 17 个博主逐组比对一致）。没有镜头的资产不出预览，与旧写法一致。
    """
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            f"""
            with asset_author as (
                select a.id as asset_id, {_AUTHOR_EXPR} as author
                from assets a
                left join up_videos u on u.bvid = a.bvid
                where {_OWNED_EXCLUDE_SQL}
            ),
            shot_counts as (
                select asset_id, count(*) as n_shots
                from shots
                group by asset_id
            )
            select aa.author as key, aa.author as label,
                   count(aa.asset_id) as asset_count,
                   coalesce(sum(sc.n_shots), 0)::bigint as shot_count
            from asset_author aa
            join shot_counts sc on sc.asset_id = aa.asset_id
            group by aa.author
            order by shot_count desc
            """
        )
        authors = cur.fetchall()
        cur.execute(
            f"""
            with asset_author as (
                select a.id as asset_id, {_AUTHOR_EXPR} as grp
                from assets a
                left join up_videos u on u.bvid = a.bvid
                where {_OWNED_EXCLUDE_SQL}
            ),
            per_asset as (
                select aa.grp, p.shot_id, p.asset_id, p.idx
                from asset_author aa
                cross join lateral (
                    select s.shot_id, s.asset_id, s.idx
                    from shots s
                    where s.asset_id = aa.asset_id
                    order by s.shot_id desc
                    limit 4
                ) p
            ),
            ranked as (
                select grp, shot_id, asset_id, idx,
                       row_number() over (partition by grp order by shot_id desc) as rn
                from per_asset
            )
            select shot_id, asset_id, idx, grp
            from ranked
            where rn <= 4
            """
        )
        prev_map: dict[str, list[dict[str, Any]]] = {}
        for r in cur.fetchall():
            prev_map.setdefault(r["grp"], []).append({
                "shot_id": int(r["shot_id"]),
                "asset_id": int(r["asset_id"]),
                "idx": int(r["idx"]),
            })
    return [
        {
            "key": a["key"],
            "label": a["label"],
            "asset_count": int(a["asset_count"]),
            "shot_count": int(a["shot_count"]),
            "previews": prev_map.get(a["key"], []),
            "subclasses": [],
        }
        for a in authors
    ]


#: 平台桶的唯一实现（key / 中文 label）。原来这段 CASE 在 5 处手抄（counts、previews、
#: 窗口分区、下钻谓词），改一处忘一处就是「书架 2 个专柜、下钻 3 个」这类静默漂移。
#: 注意：本模块 SQL 走 pyformat 参数，字面量 % 必须写成 %% —— 与 `_AUTHOR_EXPR` 同理。
_PLATFORM_KEY_EXPR = (
    "(case when a.origin_url ilike '%%bilibili%%' or a.origin_url ilike '%%b23.tv%%' "
    "or a.bvid is not null then 'bilibili' "
    "when a.origin_url ilike '%%youtube%%' or a.origin_url ilike '%%youtu.be%%' then 'youtube' "
    "else 'local' end)"
)

#: 平台桶 key → 中文 label（`_PLATFORM_KEY_EXPR` 的配套投影）。
_PLATFORM_LABEL_ON_KEY = (
    "(case platform_key when 'bilibili' then 'B站' when 'youtube' then 'YouTube' "
    "else '本地/其它' end)"
)


def _shelf_identity_hit(cur, v: str, q_like: str | None) -> bool:
    """身份层有没有任何专柜命中 q（`get_bookshelf_data` 用它选过滤模式）。

    为什么需要这一次预检：书架层的 q 命中「专柜身份」优先 —— 但博主网格里没有哪个博主
    会叫「游戏」，此时若继续用身份过滤，用户在默认的博主 tab 搜主题词会得到一片空白，
    而库里明明有 68 支游戏素材。所以口径写成两步（**同一套规则，三个视图共用**）：

      ① 身份层有命中 → 只留身份命中的专柜（`q=游戏` → 只剩 game，`q=YouTube` → 只剩 youtube）；
      ② 身份层零命中 → 退回资产级四路命中，按「哪些专柜里有片子命中」出网格
         （`q=游戏` 在博主 tab → 那些有游戏素材的博主专柜）。

    判据要求资产有镜头（`exists shots`），与网格本身的 `join shots` 同集合，
    否则「身份命中了一条没拆镜的资产」会让 ① 空转成 0 个专柜。
    """
    if not q_like:
        return False
    if v == "category":
        sql = f"""
            select 1
              from assets a
              {_AUTHOR_JOIN}
              left join taxonomies t on t.kind = 'subject_class' and t.value = a.subject_class
             where ({_like_clause("coalesce(a.subject_class, 'other')")}
                    or {_like_clause("coalesce(t.label_zh, a.subject_class, '其它')")})
               and {_OWNED_EXCLUDE_SQL}
               and exists (select 1 from shots s where s.asset_id = a.id)
             limit 1
        """
    elif v == "author":
        sql = f"""
            select 1
              from assets a
              {_AUTHOR_JOIN}
             where {_like_clause(_AUTHOR_EXPR)}
               and {_OWNED_EXCLUDE_SQL}
               and exists (select 1 from shots s where s.asset_id = a.id)
             limit 1
        """
    elif v == "platform":
        sql = f"""
            select 1
              from (select {_PLATFORM_KEY_EXPR} as platform_key
                    from assets a {_AUTHOR_JOIN} where {_OWNED_EXCLUDE_SQL}) p
             where ({_like_clause("platform_key")} or {_like_clause(_PLATFORM_LABEL_ON_KEY)})
             limit 1
        """
    else:
        return False
    cur.execute(sql, {Q_LIKE_PARAM: q_like})
    return cur.fetchone() is not None


def get_bookshelf_data(view: str, q: str | None = None) -> list[dict[str, Any]]:
    """针对书架视图的聚合数据：支持 category / author / platform。

    当 view == 'category' 时：
      聚合每个 subject_class 的 key, label, asset_count, shot_count, previews, subclasses
    当 view == 'author' 时：
      聚合每个博主的 key, label, asset_count, shot_count, previews
    当 view == 'platform' 时：
      聚合每个平台的 key, label, asset_count, shot_count, previews

    ## q 在这一层过滤的是「专柜」，不是「资产」（卡 t_51d0eaf2）

    书架层的单元是专柜，所以优先级是：**先按「专柜身份」命中**（`key` 或中文 `label`
    包含 q：category → 分类键 / 词表中文名；author → 博主名；platform → bilibili/youtube/
    local 或 B站/YouTube/本地其它）；**身份层一个都没命中时**才退回「专柜里有没有匹配的
    素材」——资产级四路命中（标题 / 博主 / 中文分类 / BV 号）**外加**镜头级文本
    （`_SHELF_FALLBACK_PREDICATE`，主题词大多只存在于镜头标签里）。

    为什么不能一路用资产级谓词：网格会退化成「该专柜里有任意一支片命中就留下」。
    实测（2026-11-06，882 支资产）`/assets/category?q=游戏` 返回全部 14 个专柜 ——
    镜头级 `s.f_search_text` 里「游戏」到处都是；`/assets/platform?q=YouTube` 留下 2 个
    （有 6 支 B 站片的标题里写着 YouTube）。而 `q=影视飓风` 看起来「正常」只是因为这个
    词恰好只出现在一个博主名下，不是口径对。

    为什么还要留资产级兜底：博主网格里没有哪个博主叫「游戏」，身份过滤在默认 tab 上
    会把 68 支游戏素材变成一片空白。`_shelf_identity_hit()` 预检一次决定走哪条，
    规则本身仍是同一句（见该函数）。

    counts 与 previews **必须同一条 where**：否则卡片上的「N 支」与被抽中的封面来自两个
    不同集合，点进去看到的又是第三个。
    """
    v = (view or "all").strip().lower()
    if v in ("all", ""):
        return []

    q_like = escape_like(q)
    if not q_like:
        hit = _bookshelf_cache_get(v)
        if hit is not None:
            return hit
        if v == "author":
            return _bookshelf_cache_put(v, _bookshelf_author_fast())
    params: dict[str, Any] = {Q_LIKE_PARAM: q_like}

    def shelf_where(key_expr: str, label_expr: str, *, owned: bool = False) -> str:
        """专柜身份命中片段（`key` 或 `label` 按字面量包含 q）。

        `key_expr` / `label_expr` 由各视图提供 —— 这是「唯一口径」在各视图上的投影，
        不是各视图各写一套：判定条件只有这一处。
        """
        if not q_like:
            return ""
        owned_clause = f" and {_OWNED_EXCLUDE_SQL}" if owned else ""
        return (f"where ({_like_clause(key_expr)} or {_like_clause(label_expr)})"
                f"{owned_clause}")

    with connect() as conn, conn.cursor() as cur:
        identity_hit = _shelf_identity_hit(cur, v, q_like)
        fallback_ids: list[int] | None = None
        if q_like and not identity_hit:
            fallback_ids = _shelf_fallback_asset_ids(cur, q_like)
            params["q_asset_ids"] = fallback_ids

        def where_for(key_expr: str, label_expr: str) -> str:
            """本次该用哪条 where：身份命中 → 身份过滤；否则 → 兜底命中的资产 id 集合。"""
            if not q_like:
                return f"where {_OWNED_EXCLUDE_SQL}"
            if identity_hit:
                return shelf_where(key_expr, label_expr, owned=True)
            return f"where a.id = any(%(q_asset_ids)s::bigint[]) and {_OWNED_EXCLUDE_SQL}"

        if v == "category":
            # 专柜身份：分类键 + 词表中文名（`游戏` ↔ `game`）。二级分类不进身份 ——
            # 「游戏实况」属于 game 专柜内部的结构，不是另一个专柜。
            cat_key_expr = "coalesce(a.subject_class, 'other')"
            cat_label_expr = "coalesce(t.label_zh, a.subject_class, '其它')"
            cat_where = where_for(cat_key_expr, cat_label_expr)
            sql_counts = f"""
                select {cat_key_expr} as key,
                       {cat_label_expr} as label,
                       count(distinct a.id) as asset_count,
                       count(s.shot_id) as shot_count
                from assets a
                join shots s on s.asset_id = a.id
                left join up_videos u on u.bvid = a.bvid
                left join taxonomies t on t.kind = 'subject_class' and t.value = a.subject_class
                {cat_where}
                group by 1, 2
                order by shot_count desc
            """
            cur.execute(sql_counts, params)
            cats = cur.fetchall()

            sql_previews = f"""
                with ranked as (
                    select s.shot_id, s.asset_id, s.idx, {cat_key_expr} as grp,
                           row_number() over (partition by {cat_key_expr} order by s.shot_id desc) as rn
                    from shots s
                    join assets a on a.id = s.asset_id
                    left join up_videos u on u.bvid = a.bvid
                    left join taxonomies t on t.kind = 'subject_class' and t.value = a.subject_class
                    {cat_where}
                )
                select shot_id, asset_id, idx, grp
                from ranked
                where rn <= 4
            """
            cur.execute(sql_previews, params)
            prev_rows = cur.fetchall()
            prev_map: dict[str, list[dict[str, Any]]] = {}
            for r in prev_rows:
                prev_map.setdefault(r["grp"], []).append({
                    "shot_id": int(r["shot_id"]),
                    "asset_id": int(r["asset_id"]),
                    "idx": int(r["idx"]),
                })

            # 二级分类只对活下来的专柜取（按 key 集合过滤，而不是再读一遍身份条件）：
            # 否则 `t` 在这里是 subject_subclass 的词表，身份条件会按二级中文名重算，
            # 与 counts 的口径悄悄分叉。
            sub_map: dict[str, list[dict[str, Any]]] = {}
            cat_keys = [c["key"] for c in cats]
            if cat_keys:
                # 兜底态下 counts 只数「命中的资产」，二级分类也必须是同一批 ——
                # 否则卡片写「3 支」，点开专柜里的二级分布却是整类目的几百支。
                sub_q_filter = (
                    "\n                      and a.id = any(%(q_asset_ids)s::bigint[])"
                    if fallback_ids is not None else ""
                )
                sql_sub = f"""
                    select coalesce(a.subject_class, 'other') as cat_key,
                           coalesce(a.subject_subclass, 'default') as sub_key,
                           coalesce(t.label_zh, a.subject_subclass, '其它') as sub_label,
                           count(distinct a.id) as asset_count,
                           count(s.shot_id) as shot_count
                    from assets a
                    join shots s on s.asset_id = a.id
                    left join up_videos u on u.bvid = a.bvid
                    left join taxonomies t on t.kind = 'subject_subclass' and t.value = a.subject_subclass
                    where {cat_key_expr} = any(%(cat_keys)s::text[])
                      and {_OWNED_EXCLUDE_SQL}{sub_q_filter}
                    group by 1, 2, 3
                    order by 1, shot_count desc
                """
                cur.execute(sql_sub, {**params, "cat_keys": cat_keys})
                for r in cur.fetchall():
                    sub_map.setdefault(r["cat_key"], []).append({
                        "key": r["sub_key"],
                        "label": r["sub_label"],
                        "asset_count": int(r["asset_count"]),
                        "shot_count": int(r["shot_count"]),
                    })

            out = []
            for c in cats:
                k = c["key"]
                out.append({
                    "key": k,
                    "label": c["label"],
                    "asset_count": int(c["asset_count"]),
                    "shot_count": int(c["shot_count"]),
                    "previews": prev_map.get(k, []),
                    "subclasses": sub_map.get(k, []),
                })
            return out if q_like else _bookshelf_cache_put(v, out)

        elif v == "author":
            # 博主专柜的身份就是博主名本身（key 与 label 同源）。
            author_where = where_for(_AUTHOR_EXPR, _AUTHOR_EXPR)
            sql_counts = f"""
                select {_AUTHOR_EXPR} as key,
                       {_AUTHOR_EXPR} as label,
                       count(distinct a.id) as asset_count,
                       count(s.shot_id) as shot_count
                from assets a
                join shots s on s.asset_id = a.id
                left join up_videos u on u.bvid = a.bvid
                {author_where}
                group by 1, 2
                order by shot_count desc
            """
            cur.execute(sql_counts, params)
            authors = cur.fetchall()

            sql_previews = f"""
                with ranked as (
                    select s.shot_id, s.asset_id, s.idx, {_AUTHOR_EXPR} as grp,
                           row_number() over (partition by {_AUTHOR_EXPR} order by s.shot_id desc) as rn
                    from shots s
                    join assets a on a.id = s.asset_id
                    left join up_videos u on u.bvid = a.bvid
                    {author_where}
                )
                select shot_id, asset_id, idx, grp
                from ranked
                where rn <= 4
            """
            cur.execute(sql_previews, params)
            prev_rows = cur.fetchall()
            prev_map = {}
            for r in prev_rows:
                prev_map.setdefault(r["grp"], []).append({
                    "shot_id": int(r["shot_id"]),
                    "asset_id": int(r["asset_id"]),
                    "idx": int(r["idx"]),
                })

            out = []
            for a in authors:
                k = a["key"]
                out.append({
                    "key": k,
                    "label": a["label"],
                    "asset_count": int(a["asset_count"]),
                    "shot_count": int(a["shot_count"]),
                    "previews": prev_map.get(k, []),
                    "subclasses": [],
                })
            return out if q_like else _bookshelf_cache_put(v, out)

        elif v == "platform":
            # 平台桶的 key/label 都是 CTE 里算出来的列，所以两条 where 落在不同层：
            # 身份过滤套在 `labeled` 外层；资产级兜底必须留在 `plat` CTE 里（`a`/`u` 在那儿）。
            plat_where = shelf_where("platform_key", "platform_label") if identity_hit else ""
            plat_inner_where = (
                f"where {_OWNED_EXCLUDE_SQL}" if fallback_ids is None
                else f"where a.id = any(%(q_asset_ids)s::bigint[]) and {_OWNED_EXCLUDE_SQL}"
            )
            sql_counts = f"""
                with plat as (
                    select a.id as asset_id, s.shot_id, s.idx,
                           {_PLATFORM_KEY_EXPR} as platform_key
                    from assets a
                    join shots s on s.asset_id = a.id
                    left join up_videos u on u.bvid = a.bvid
                    {plat_inner_where}
                ),
                labeled as (
                    select asset_id, shot_id, idx, platform_key,
                           {_PLATFORM_LABEL_ON_KEY} as platform_label
                    from plat
                )
                select platform_key as key,
                       platform_label as label,
                       count(distinct asset_id) as asset_count,
                       count(shot_id) as shot_count
                from labeled
                {plat_where}
                group by 1, 2
                order by shot_count desc
            """
            cur.execute(sql_counts, params)
            plats = cur.fetchall()

            sql_previews = f"""
                with plat as (
                    select s.shot_id, s.asset_id, s.idx,
                           {_PLATFORM_KEY_EXPR} as platform_key
                    from shots s
                    join assets a on a.id = s.asset_id
                    left join up_videos u on u.bvid = a.bvid
                    {plat_inner_where}
                ),
                labeled as (
                    select shot_id, asset_id, idx, platform_key,
                           {_PLATFORM_LABEL_ON_KEY} as platform_label
                    from plat
                ),
                ranked as (
                    select shot_id, asset_id, idx, platform_key as grp,
                           row_number() over (partition by platform_key order by shot_id desc) as rn
                    from labeled
                    {plat_where}
                )
                select shot_id, asset_id, idx, grp
                from ranked
                where rn <= 4
            """
            cur.execute(sql_previews, params)
            prev_rows = cur.fetchall()
            prev_map = {}
            for r in prev_rows:
                prev_map.setdefault(r["grp"], []).append({
                    "shot_id": int(r["shot_id"]),
                    "asset_id": int(r["asset_id"]),
                    "idx": int(r["idx"]),
                })

            out = []
            plat_dict = {p["key"]: p for p in plats}
            standard_plats = [
                ("bilibili", "B站"),
                ("youtube", "YouTube"),
                ("local", "本地/其它"),
            ]
            for pk, plabel in standard_plats:
                if pk in plat_dict:
                    p = plat_dict[pk]
                    out.append({
                        "key": pk,
                        "label": plabel,
                        "asset_count": int(p["asset_count"]),
                        "shot_count": int(p["shot_count"]),
                        "previews": prev_map.get(pk, []),
                        "subclasses": [],
                    })
                elif not q_like:
                    out.append({
                        "key": pk,
                        "label": plabel,
                        "asset_count": 0,
                        "shot_count": 0,
                        "previews": [],
                        "subclasses": [],
                    })
            for p in plats:
                if p["key"] not in dict(standard_plats):
                    out.append({
                        "key": p["key"],
                        "label": p["label"],
                        "asset_count": int(p["asset_count"]),
                        "shot_count": int(p["shot_count"]),
                        "previews": prev_map.get(p["key"], []),
                        "subclasses": [],
                    })
            return out if q_like else _bookshelf_cache_put(v, out)

    return []


# --------------------------------------------------------------------------- #
# 健康检查
# --------------------------------------------------------------------------- #

# 口径说明（卡 t_2096011b，避免下一个人「顺手统一」成第三种口径）：
# 这里的 `total_assets` / `total_shots` 是**物理行数水位**（Homepage siteMonitor 与
# `/api/system/info` 用），刻意不过滤 `source='generated'` —— 运维要看的正是
# 「库里到底躺了多少行」。用户-facing 的统计条走 `stats()`，那边默认排除生成产物
# （见 `_TOTALS_SQL` 的注释）。两个数字天然差着生成产物那一截，各自标清了用途，
# 不是「两处口径互斥」。
_HEALTH_SQL = """
select (select count(*) from assets) as total_assets,
       (select count(*) from shots)  as total_shots
"""


def health() -> dict[str, Any]:
    """DB 连通性 + 关键表行数。抛异常即视为不健康。"""
    started = time.perf_counter()
    row = _fetch_one(_HEALTH_SQL)
    return {
        "db": "ok",
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        "total_assets": int(row.get("total_assets") or 0),
        "total_shots": int(row.get("total_shots") or 0),
    }


#: 库体积 + 两张表行数：**一条语句**，只回数字。
#:
#: 刻意不在 SQL 里泄露任何库名/用户名/连接串：`pg_database_size(current_database())`
#: 的输入由服务端自己给，响应体里只有整数（`/api/system/info` 直接透出这几个数）。
_SYSTEM_COUNTERS_SQL = """
select pg_database_size(current_database())     as db_size_bytes,
       (select count(*) from assets)             as total_assets,
       (select count(*) from shots)              as total_shots
"""


def system_counters() -> dict[str, int]:
    """库体积 + 资产/镜头行数（一次往返）。抛异常由调用方降级为 null。"""
    row = _fetch_one(_SYSTEM_COUNTERS_SQL)
    return {
        "db_size_bytes": int(row.get("db_size_bytes") or 0),
        "total_assets": int(row.get("total_assets") or 0),
        "total_shots": int(row.get("total_shots") or 0),
    }


# --------------------------------------------------------------------------- #
# 拉片工作台（整片级聚合：/videos/{id} 与 /api/assets/{id}/workbench）
# --------------------------------------------------------------------------- #

#: 节奏档中文名（与打标 schema 的 rhythm 取值对齐；未收录的原样透传）
WORKBENCH_RHYTHM_LABELS: dict[str, str] = {
    "hook": "钩子",
    "setup": "铺垫",
    "turn": "转折",
    "build": "推进",
    "beat": "节拍点",
    "payoff": "回报",
    "breath": "呼吸",
    "close": "收尾",
}

#: 色彩基调 → 调色方案/LUT 建议。命中规则 = 词频最高的 color_tone 里含任一关键词。
#: 这是**规则推断**不是 LUT 实测：面板没有音频/色彩科学分析轨，所以只给方向性建议。
_LUT_RULES: tuple[dict[str, Any], ...] = (
    {
        "keys": ("黑白", "灰", "mono", "silver"),
        "name": "B&W Neutral",
        "family": "黑白 · 中性灰阶",
        "contrast": "中高对比",
        "temp": "中性",
        "saturation": "0%",
        "look": "Kodak Tri-X 400 颗粒",
    },
    {
        "keys": ("暗绿", "绿色", "青绿", "冷绿"),
        "name": "Teal Shadow",
        "family": "青绿 · 冷暗部",
        "contrast": "中高对比",
        "temp": "偏冷 -300K",
        "saturation": "中",
        "look": "Kodak 2383 打印胶片",
    },
    {
        "keys": ("暖黄", "暖", "金", "夕阳", "orange"),
        "name": "Golden Hour",
        "family": "暖黄 · 高光偏金",
        "contrast": "中对比",
        "temp": "偏暖 +400K",
        "saturation": "中高",
        "look": "Kodak Portra 400 高光滚降",
    },
    {
        "keys": ("冷白", "冷色调", "冷", "蓝"),
        "name": "Cool Daylight",
        "family": "冷白 · 清透",
        "contrast": "中低对比",
        "temp": "偏冷 -500K",
        "saturation": "低",
        "look": "Fuji Eterna 500T",
    },
    {
        "keys": ("暗调", "黑", "低调", "night"),
        "name": "Low Key Noir",
        "family": "低调 · 深黑",
        "contrast": "高对比",
        "temp": "偏冷 -200K",
        "saturation": "低",
        "look": "Bleach Bypass 漂白",
    },
)

_LUT_DEFAULT: dict[str, Any] = {
    "name": "Neutral Rec.709",
    "family": "中性 · 待定调",
    "contrast": "中对比",
    "temp": "中性",
    "saturation": "中",
    "look": "Rec.709 直出",
}


def _pct(part: float, whole: float) -> float:
    return round(part * 100.0 / whole, 1) if whole else 0.0


def _dist(
    rows: list[dict[str, Any]],
    key: str,
    labels: dict[str, str] | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """对某一标签列做词频统计（跳过空值），返回 count/pct 降序列表。"""
    counts: Counter[str] = Counter()
    for row in rows:
        raw = row.get(key)
        if raw is None:
            continue
        value = str(raw).strip()
        if value:
            counts[value] += 1
    total = sum(counts.values())
    return [
        {
            "key": value,
            "label": (labels or {}).get(value, value),
            "count": count,
            "pct": _pct(count, total),
        }
        for value, count in counts.most_common(limit)
    ]


def asset_shot_rows(asset_id: int) -> list[dict[str, Any]]:
    """整片全部镜头（按 idx 升序），只取工作台需要的列。"""
    return _fetch_all(
        """
        select s.shot_id,
               s.asset_id,
               s.idx,
               s.start_sec,
               s.end_sec,
               s.dur_sec,
               s.motion_band,
               s.motion_value,
               coalesce(s.is_favorite, false) as is_favorite,
               s.prompt_image,
               s.prompt_video,
               s.tags->>'shot_scale'  as shot_scale,
               s.tags->>'camera'      as camera,
               s.tags->>'mood'        as mood,
               s.tags->>'color_tone'  as color_tone,
               s.tags->>'rhythm'      as rhythm,
               s.tags->>'frame'       as frame_desc,
               s.tags->>'description' as description
          from shots s
         where s.asset_id = %(id)s
         order by s.idx
        """,
        {"id": asset_id},
    )


def asset_meta(asset_id: int) -> dict[str, Any] | None:
    """整片元数据（含博主名与各类计数），不存在返回 None。"""
    return _fetch_one(
        f"""
        select a.*,
               {_AUTHOR_EXPR} as up_name,
               (select count(*) from shots s where s.asset_id = a.id) as shot_count,
               (select count(*) from shots s
                 where s.asset_id = a.id and s.tags ? 'description') as semantic_cues,
               (select count(*) from shots s
                 where s.asset_id = a.id and coalesce(s.is_favorite, false)) as favorite_count
          from assets a
          left join up_videos u on u.bvid = a.bvid
         where a.id = %(id)s
        """,
        {"id": asset_id},
    )


def _srt_tc(seconds: float) -> str:
    total_ms = max(0, int(round(float(seconds or 0) * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _edl_tc(seconds: float, fps: float) -> str:
    """CMX3600 EDL 时码（非 drop-frame）。

    唯一真源是 `panel/timecode.py`：EDL、CSV、监视器 HUD 必须同一口径，
    各写一份就一定会在 29.97 这种 N/1.001 制式上分叉（本卡之前 HUD 与 EDL
    对同一秒差 288 帧 / 9.6 秒）。这里只做转发，不再自己算。
    """
    return timecode.tc_of(seconds, fps)


def asset_workbench(asset_id: int) -> dict[str, Any] | None:
    """整片拉片工作台的聚合数据。

    只读库、不做音频/色彩科学分析：节奏与调色都是**基于已打标签的规则推断**，
    返回体里显式标注 basis/note，避免前端把推断当成实测结论。
    """
    meta = asset_meta(asset_id)
    if meta is None or meta.get("id") is None:
        return None
    rows = asset_shot_rows(asset_id)

    durations = [float(r["dur_sec"]) for r in rows if r.get("dur_sec") is not None]
    asl = round(sum(durations) / len(durations), 2) if durations else 0.0
    cut_per_min = round(60.0 / asl, 1) if asl > 0 else 0.0
    semantic_cues = sum(1 for r in rows if (r.get("description") or r.get("frame_desc")))
    fps = float(meta.get("fps") or 0) or 25.0

    subtitle_lines: list[dict[str, Any]] = []
    transcript_srt = meta.get("transcript_srt")
    wb_pipeline = meta.get("pipeline_status") if isinstance(meta.get("pipeline_status"), dict) else {}
    if transcript_srt and transcript_srt.strip():
        subtitles_status = "done"
    elif wb_pipeline.get("subtitles") == "no_speech":
        # 终态：已判定本片无人声对白。绝不能折叠成 pending（那会让 UI 永远显示
        # 「排队中」），也不能折叠成 done（那又造一次「显示就绪但其实没字幕」）。
        subtitles_status = "no_speech"
    else:
        subtitles_status = "pending"
    if transcript_srt and transcript_srt.strip():
        from . import subtitles as sub_mod
        # 全量传入模板（几百句 DOM 可接受），展示层用固定高度滚动容器消化
        subtitle_lines = sub_mod.parse_srt_content(transcript_srt)
    if subtitles_status == "done":
        subtitles_message = f"Whisper 语音转写已完成（共 {len(subtitle_lines)} 句）"
    elif subtitles_status == "no_speech":
        subtitles_message = "本片无人声对白（Whisper 已判定无语音，不是转写失败）"
    else:
        subtitles_message = "Whisper 语音转写排队中（稍后生成真实对白）"

    colors = _dist(rows, "color_tone", limit=8)
    color_tagged_count = sum(1 for r in rows if r.get("color_tone"))
    lut = dict(_LUT_DEFAULT)
    if colors and color_tagged_count > 0:
        haystack = " ".join(c["key"] for c in colors[:4])
        for rule in _LUT_RULES:
            if any(key.lower() in haystack.lower() for key in rule["keys"]):
                lut = {k: v for k, v in rule.items() if k != "keys"}
                lut["reason"] = f"词频最高色彩基调：{' / '.join(c['key'] for c in colors[:3])}"
                break
        lut["status"] = "generated"
        lut["basis"] = f"基于 {color_tagged_count} 处镜头色彩倾向聚类"
    else:
        lut["status"] = "default"
        lut["basis"] = "Rec.709 中性占位（等待全片打标）"
        lut.setdefault("reason", "该片语义色彩基调尚未生成，先按 Rec.709 中性起手")

    moods = _dist(rows, "mood", limit=6)
    scales = _dist(rows, "shot_scale", limit=6)
    camera = _dist(rows, "camera", limit=6)
    rhythm = _dist(rows, "rhythm", labels=WORKBENCH_RHYTHM_LABELS, limit=8)
    motion = _dist(rows, "motion_band", labels=MOTION_BAND_LABELS, limit=4)

    top_color = colors[0]["key"] if colors else "natural ambient"
    top_mood = moods[0]["key"] if moods else "cinematic"
    subj_cls = meta.get("subject_class") or "documentary"
    top_cam = camera[0]["key"] if camera else "tracking shot"
    top_scale = scales[0]["key"] if scales else "wide angle"

    # 1. 仿色生图提示词 (Prompt Image: 面向 FLUX.1 / Midjourney v6+ / SDXL，遵循 JoyCaption 稠密摄影语法)
    prompt_image = (
        f"A cinematic {top_scale} photograph, {top_mood} atmosphere, {subj_cls} aesthetic. "
        f"{top_color} color palette with {lut.get('look', 'Kodak 2383 look')}, {lut.get('contrast', 'medium contrast')}, {lut.get('temp', 'balanced color temp')}. "
        "Captured on 35mm film lens, shallow depth of field with soft bokeh, realistic tactile texture, volumetric lighting, 8k resolution, 16:9."
    )

    # 2. 视频生成动力学提示词 (Prompt Video: 面向 可灵 Kling / Runway Gen-3 / Sora，遵循四维时序运镜与物理动力学)
    prompt_video = (
        f"[Camera Motion]: Dynamic {top_cam}, smooth continuous motion tracking the subject, cinematic camera control. "
        f"[Scene Dynamics]: {top_scale} view, natural fluid motion with subtle environmental physics, particles moving in wind, authentic physics simulation. "
        f"[Lighting & Mood]: Consistent {top_color} lighting transitioning across frames, {top_mood} mood, cinematic film grade, no morphing, hyper-realistic, 60fps."
    )

    lut["prompt"] = prompt_image
    lut["prompt_image"] = prompt_image
    lut["prompt_video"] = prompt_video

    return {
        "asset": {
            "id": int(meta["id"]),
            "title": meta.get("title") or "",
            "up_name": meta.get("up_name") or "",
            "source": meta.get("source") or "",
            "bvid": meta.get("bvid") or "",
            "duration_sec": float(meta.get("duration_sec") or 0),
            "width": meta.get("width"),
            "height": meta.get("height"),
            "fps": round(fps, 3),
            "quality_status": meta.get("quality_status") or "",
            "ingested_at": meta.get("ingested_at"),
            "local_path": meta.get("local_path") or "",
            "storage_tier": meta.get("storage_tier") or "local",
            "remote_path": meta.get("remote_path") or "",
            "remote_size": int(meta["remote_size"]) if meta.get("remote_size") is not None else None,
            "remote_verified_at": meta.get("remote_verified_at"),
            "subject_class": meta.get("subject_class") or "",
            "shot_count": int(meta.get("shot_count") or 0),
            "semantic_cues": int(meta.get("semantic_cues") or 0),
            "favorite_count": int(meta.get("favorite_count") or 0),
        },
        "shot_count": len(rows),
        "asl_sec": asl,
        "cut_per_min": cut_per_min,
        "semantic_cues": semantic_cues,
        "favorite_count": int(meta.get("favorite_count") or 0),
        "rhythm": rhythm,
        "motion": motion,
        "colors": colors,
        "moods": moods,
        "scales": scales,
        "camera": camera,
        "subtitle_lines": subtitle_lines,
        "subtitles_status": subtitles_status,
        "subtitles_message": subtitles_message,
        "lut": lut,
        "beat": {
            "basis": "镜头切点 + 节奏标签",
            "cut_per_min": cut_per_min,
            "asl_sec": asl,
            "note": "节奏由镜头切点与节奏标签推断；音频轨 BPM 分析未接入",
        },
        "_rows": rows,
        "_fps": fps,
    }


def render_srt(asset_id: int) -> str | None:
    """整片真实字幕轨（SRT）。

    铁律：严禁将视觉画面描述（description）或生图提示词塞进字幕轨冒充台词！
    若该资产尚未转写真实的 Whisper 对白字幕（transcript_srt），返回 None；
    只有真正完成 Whisper 转写并落库后，才返回权威的时码对白 SRT。
    """
    row = _fetch_one("SELECT transcript_srt FROM assets WHERE id = %(id)s", {"id": asset_id})
    if not row or not row.get("transcript_srt"):
        return None
    return str(row["transcript_srt"]).strip()


def render_edl(asset_id: int) -> str | None:
    """达芬奇可导入的 CMX3600 EDL（每个镜头一个 CUT，源时间码 = 整片时间线）。"""
    wb = asset_workbench(asset_id)
    if wb is None:
        return None
    fps = wb["_fps"]
    title = (wb["asset"]["title"] or f"asset-{asset_id}").replace("\n", " ")[:60]
    clip_src = wb["asset"].get("local_path") or wb["asset"].get("remote_path") or ""
    clip = Path(str(clip_src)).name or f"asset-{asset_id}.mp4"
    out = [
        f"TITLE: {title}",
        "FCM: NON-DROP FRAME",
        "",
    ]
    for i, row in enumerate(wb["_rows"], start=1):
        start = _edl_tc(row["start_sec"] or 0, fps)
        end = _edl_tc(row["end_sec"] or 0, fps)
        out.append(f"{i:03d}  AX       V     C        {start} {end} {start} {end}")
        out.append(f"* FROM CLIP NAME: {clip}")
        label = (row.get("shot_scale") or row.get("camera") or "").strip()
        if label:
            out.append(f"* COMMENT: {label}")
        out.append("")
    return "\n".join(out)


def render_timeline_csv(asset_id: int) -> str | None:
    """切点 CSV（镜头序号/时间码/时长/景别/机位/运动强度/收藏）。"""
    wb = asset_workbench(asset_id)
    if wb is None:
        return None
    fps = wb["_fps"]
    rows = ["idx,start_tc,end_tc,dur_sec,shot_scale,camera,motion,favorite"]
    for row in wb["_rows"]:
        rows.append(
            ",".join(
                [
                    str(int(row["idx"])),
                    _edl_tc(row["start_sec"] or 0, fps),
                    _edl_tc(row["end_sec"] or 0, fps),
                    f"{float(row['dur_sec'] or 0):.3f}",
                    (row.get("shot_scale") or "").replace(",", " "),
                    (row.get("camera") or "").replace(",", " "),
                    (row.get("motion_band") or ""),
                    "1" if row.get("is_favorite") else "0",
                ]
            )
        )
    return "\n".join(rows) + "\n"


def list_assets_for_shelf(view: str, key: str, q: str | None = None) -> list[dict[str, Any]]:
    """按专柜取整片清单：author=博主名 / category=种类 / platform=平台桶。

    `q`（卡 t_51d0eaf2）在本层是**资产级**过滤（标题 / 博主 / 中文分类 / BV 号），
    与 `count_assets` / `list_assets` 共用 `_ASSET_Q_PREDICATE`；它只做 AND，
    所以「先下钻到专柜、再在专柜里搜」永远不会跑出专柜范围。
    """
    v = (view or "").strip().lower()
    if v == "author":
        pred = f"{_AUTHOR_EXPR} = %(key)s"
    elif v == "category":
        pred = "coalesce(a.subject_class, 'other') = %(key)s"
    elif v == "platform":
        pred = f"{_PLATFORM_KEY_EXPR} = %(key)s"
    else:
        return []

    rows = _fetch_all(
        f"""
        select a.id,
               a.source,
               a.source_ref,
               a.duration_sec,
               a.width,
               a.height,
               a.fps,
               a.quality_status,
               a.reject_reason,
               a.ingested_at,
               a.local_path,
               a.title,
               a.bvid,
               a.subject_class,
               a.subject_subclass,
               a.media_type,
               a.bgm_info,
               coalesce(a.pipeline_status, '{{}}'::jsonb) as pipeline_status,
               a.transcript_text is not null and a.transcript_text <> '' as has_transcript,
               {_AUTHOR_EXPR} as up_name,
               min(s.idx) as poster_idx,
               count(s.shot_id) as shot_count,
               count(s.shot_id) filter (where s.tags ? 'camera') as camera_tagged,
               count(s.shot_id) filter (where s.tags ? 'shot_scale') as scale_tagged,
               count(s.shot_id) filter (where s.tags ? 'description') as semantic_tagged
          from assets a
          left join shots s on s.asset_id = a.id
          left join up_videos u on u.bvid = a.bvid
         where ({pred}) and {_asset_q_clause()} and {_OWNED_EXCLUDE_SQL}
         group by a.id, u.up_name
        having count(s.shot_id) > 0
         order by a.id
        """,
        {"key": key, Q_LIKE_PARAM: escape_like(q)},
    )
    return [
        {
            **row,
            "poster_idx": int(row["poster_idx"]) if row.get("poster_idx") is not None else None,
            "shot_count": int(row["shot_count"] or 0),
            "camera_tagged": int(row["camera_tagged"] or 0),
            "scale_tagged": int(row["scale_tagged"] or 0),
            "semantic_tagged": int(row["semantic_tagged"] or 0),
            "bgm_info": row.get("bgm_info") if isinstance(row.get("bgm_info"), dict) else {},
            "pipeline_status": row.get("pipeline_status") if isinstance(row.get("pipeline_status"), dict) else {},
        }
        for row in rows
    ]


# --------------------------------------------------------------------------- #
# 核心写操作（短事务即时 commit，杜绝锁表）
# --------------------------------------------------------------------------- #

def get_shot(shot_id: int) -> dict[str, Any] | None:
    return _fetch_one(f"{_SHOTS_SELECT} WHERE s.shot_id = %(id)s", {"id": shot_id})


def get_asset(asset_id: int) -> dict[str, Any] | None:
    return _fetch_one("SELECT * FROM assets WHERE id = %(id)s", {"id": asset_id})


def toggle_favorite(shot_id: int) -> dict[str, Any] | None:
    """Toggle shot 收藏状态，返回最新状态。"""
    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE shots
            SET is_favorite = NOT coalesce(is_favorite, false),
                favorited_at = CASE WHEN NOT coalesce(is_favorite, false) THEN now() ELSE NULL END
            WHERE shot_id = %(id)s
            RETURNING shot_id, asset_id, idx, is_favorite, favorited_at
            """,
            {"id": shot_id},
        )
        row = cur.fetchone()
        conn.commit()
        return dict(row) if row else None


def delete_shot(shot_id: int) -> dict[str, Any] | None:
    """从数据库删除单镜头记录（短事务）。返回被删除镜头的元数据。"""
    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM shots
            WHERE shot_id = %(id)s
            RETURNING shot_id, asset_id, idx
            """,
            {"id": shot_id},
        )
        row = cur.fetchone()
        conn.commit()
    _refresh_stats_quiet()
    return dict(row) if row else None


def delete_asset(asset_id: int) -> dict[str, Any] | None:
    """从数据库删除资产记录（级联删除下属 shots，短事务）。返回被删除资产的信息。"""
    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM assets
            WHERE id = %(id)s
            RETURNING id, local_path, bvid, quality_status
            """,
            {"id": asset_id},
        )
        row = cur.fetchone()
        conn.commit()
    _refresh_stats_quiet()
    return dict(row) if row else None


# --------------------------------------------------------------------------- #
# reject 隔离位（卡 t_3bdcc58c）：**只改状态，一行不删、一个文件不动**
# --------------------------------------------------------------------------- #


def set_asset_quality(asset_id: int, status: str,
                      reason: str | None = None) -> dict[str, Any] | None:
    """把一条资产放到/移出隔离位。取值先过 `panel/usability` 的词表，库层 CHECK 是第二道。

    契约（写给调用方，也写给未来的自己）：

    * **没有删除路径**：本函数只 UPDATE `quality_status` / `reject_reason` 两列，
      不碰 `assets` 行本身、不碰 `shots`、更不碰磁盘原片（用户铁律：禁破坏性删除）。
    * `status='rejected'` 必须带受控 reason（`commercial` = 整条广告）；
      `status='pending_review'` 可带（前置拦截挂起时写 code）也可不带；
      其它状态带 reason 一律 `BadRejectReason`。
    * 幂等：目标状态与现状相同直接返回现状（`changed=False`），重复点同一个按钮
      不会写出第二条痕迹，也不会因为「没变更」被当成失败。
    * `duplicate` 不接受：那个状态由 `superseded_by` 强绑定（schema/002），
      手改会把画质副本的指向关系拆坏。要动它请走去重链路。
    """
    value = usability.validate_quality_status(status)
    if value == "duplicate":
        raise usability.BadQualityStatus(
            "duplicate 由内容去重链路写入并带 superseded_by，不能手工设置（见 schema/002）"
        )
    text = usability.validate_reject_reason(reason, value)

    with write_connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT quality_status, reject_reason FROM assets WHERE id = %(id)s",
                    {"id": asset_id})
        before = cur.fetchone()
        if before is None:
            conn.rollback()
            return None
        if before["quality_status"] == value and (before["reject_reason"] or None) == text:
            conn.rollback()
            return {"asset_id": asset_id, "quality_status": value,
                    "reject_reason": text, "changed": False,
                    "was": before["quality_status"]}
        cur.execute(
            """
            UPDATE assets
               SET quality_status = %(status)s,
                   reject_reason  = %(reason)s
             WHERE id = %(id)s
            RETURNING id, quality_status, reject_reason
            """,
            {"id": asset_id, "status": value, "reason": text},
        )
        row = cur.fetchone()
        conn.commit()
    _refresh_stats_quiet()
    out = dict(row) if row else {}
    out["changed"] = True
    out["was"] = before["quality_status"]
    out.setdefault("asset_id", asset_id)
    return out


def list_quarantine(status: str | None = None) -> list[dict[str, Any]]:
    """隔离位清单（人工裁决队列的取数口）。`status=None` = 三种隔离状态全给。

    只读，按 id 稳定排序；带 shots 数与 reject_reason，供面板/CSV 直接列。
    默认检索面不含这些行（视图 + `db._where()` 两处同口径），所以这个函数
    是**唯一**的、显式的可见通道。
    """
    statuses = [usability.validate_quality_status(status)] if status else list(
        usability.QUARANTINE_STATUSES)
    return _fetch_all(
        """
        select a.id,
               a.source,
               a.title,
               a.bvid,
               a.origin_url,
               a.quality_status,
               a.reject_reason,
               a.ingested_at,
               a.duration_sec,
               count(s.shot_id) as shot_count
          from assets a
          left join shots s on s.asset_id = a.id
         where a.quality_status = any(%(statuses)s::text[])
         group by a.id
         order by a.id
        """,
        {"statuses": statuses},
    )


# --------------------------------------------------------------------------- #
# 流水线状态 / 资产详情 / BGM / 切刀（服务化重构 t_fb02acc9）
# --------------------------------------------------------------------------- #

#: 仅供页面使用、不进 `/api/assets/{id}` JSON 契约的键（不外露本地路径）
_ASSET_PAGE_ONLY_KEYS = frozenset({"local_path", "poster_idx"})


def _jsonable(value: Any) -> Any:
    """把 Decimal / datetime / Path 等 psycopg 原生类型转成 JSON 可序列化值。"""
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return value.total_seconds()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


#: 「前方等待」认作**未完成**的 batch_job_items 状态（schema/005_pipeline.sql 的真值集合）。
#:
#: 注意：旧实现里写的 `'cutting'` 在 CHECK 约束里根本不存在（合法值是
#: pending/downloading/downloaded/ingested/scening/scenes_done/tagged/failed/skipped），
#: 那个分支从未命中过任何行 —— 属于死值，这里一并收敛成真实状态集。
QUEUE_UNFINISHED_STATUSES: tuple[str, ...] = (
    "pending", "downloading", "downloaded", "ingested", "scening",
)

#: job 仍在排队/执行中的状态；其余（done/partially_done/failed/cancelled）都算终态，
#: 终态 job 里残留的 pending 是历史僵尸行，**不该**污染任何素材的「前方等待」。
QUEUE_OPEN_JOB_STATUSES: tuple[str, ...] = ("pending", "running")

_SQL_UNFINISHED = ", ".join(f"'{s}'" for s in QUEUE_UNFINISHED_STATUSES)
_SQL_OPEN_JOBS = ", ".join(f"'{s}'" for s in QUEUE_OPEN_JOB_STATUSES)

#: 素材 → 所属 job → 同 job 内排在它前面且未完成的条目数。
#:
#: 口径（卡 t_5b1e8efb）：
#:   * 归属：优先 `batch_job_items.asset_id = 素材 id`（真正把它入库的那条），
#:     退而用 `assets.bvid` 对齐（历史行 asset_id 可能没回填）；
#:   * 排序键与 worker 取条一致：`priority DESC, id ASC`（schema/020、scripts/batch_ingest.py）；
#:   * 未完成 = QUEUE_UNFINISHED_STATUSES ∪ 还能重试的 failed（`retry_count < max_retries`，
#:     worker 的 iter_pending_live 会把它们重新捞起来，所以确实排在前面）；
#:   * 所属 job 已是终态 → 直接 0（残留 pending 不排队，进僵尸行治理清单）。
_QUEUE_POSITION_SQL = f"""
with me as (
    select i.id, i.job_id, i.priority, j.status as job_status
      from batch_job_items i
      join batch_jobs j on j.id = i.job_id
     where i.asset_id = %(id)s
        or (i.bvid is not null
            and i.bvid = (select a.bvid from assets a where a.id = %(id)s))
     order by coalesce(i.asset_id = %(id)s, false) desc,
              (j.status in ({_SQL_OPEN_JOBS})) desc,
              (i.status <> 'skipped') desc,
              i.id desc
     limit 1
)
select me.job_id,
       me.job_status,
       case when me.job_status in ({_SQL_OPEN_JOBS}) then (
            select count(*)
              from batch_job_items p
             where p.job_id = me.job_id
               and (p.status in ({_SQL_UNFINISHED})
                    or (p.status = 'failed' and p.retry_count < p.max_retries))
               and (p.priority > me.priority
                    or (p.priority = me.priority and p.id < me.id))
       ) else 0 end as ahead_count
  from me
"""


def _queue_watermark(
    *, job_status: str | None, ahead_count: int, job_id: int | None = None
) -> dict[str, Any]:
    """把「job 归属 + 同 job 相对位置」翻译成水位文案（纯函数，可脱离库单测）。

    三种互斥状态，语义各不相同，不许互相顶替：

      no_job     素材不属于任何 batch job（本地拖拽上传 / 目录扫描入库）
                 → 中性文案；不显示 0 人排队，更不显示别人任务的数字
      settled    所属 job 已终态（done/partially_done/failed/cancelled）
                 → 0 + 无排队文案（残留 pending 不排队，另由僵尸行治理处理）
      ahead>0    同一 job 内排在它前面的未完成条目数
    """
    status = (job_status or "").strip()
    n = max(int(ahead_count or 0), 0)
    if not status:
        state = "no_job"
        text = "自动处理 · 无排产队列"
        n = 0
    elif status not in QUEUE_OPEN_JOB_STATUSES:
        state = "settled"
        text = "当前无排队视频"
        n = 0
    elif n > 0:
        state = "queued"
        text = f"排队中 · 前方等待 {n} 支视频"
    else:
        state = "next_up"
        text = "当前无排队视频"
    return {
        "pending_count": n,
        "text": text,
        "state": state,
        "job_id": int(job_id) if job_id is not None else None,
        "job_status": status or None,
    }


def get_asset_pipeline_status(asset_id: int) -> dict[str, Any] | None:
    """聚合整片多阶段流水线状态（只读一次查询，无副作用）。

    返回：
      scene_cut:        done / pending（是否已有镜头切点）
      subtitles:        done / pending（是否已有可导出的字幕语义）
      bgm:              done / pending / none
      tagging_progress: {tagged, total, pct, text}
      prompts:          {image, video} 覆盖率
    """
    row = _fetch_one(
        """
        select a.id,
               a.duration_sec,
               a.bgm_info,
               a.transcript_srt,
               coalesce(a.pipeline_status, '{}'::jsonb) as pipeline_status,
               (select count(*) from shots s where s.asset_id = a.id) as shot_count,
               (select count(*) from shots s
                 where s.asset_id = a.id
                   and coalesce(s.tags ? 'description', false)) as semantic_count,
               (select count(*) from shots s
                 where s.asset_id = a.id and s.schema_version >= 2) as tagged_count,
               (select count(*) from shots s
                 where s.asset_id = a.id and s.prompt_image is not null and s.prompt_image <> '') as prompt_image_count,
               (select count(*) from shots s
                 where s.asset_id = a.id and s.prompt_video is not null and s.prompt_video <> '') as prompt_video_count
          from assets a
         where a.id = %(id)s
        """,
        {"id": asset_id},
    )
    if not row or row.get("id") is None:
        return None

    shot_count = int(row.get("shot_count") or 0)
    semantic_count = int(row.get("semantic_count") or 0)
    tagged_count = int(row.get("tagged_count") or 0)
    prompt_image_count = int(row.get("prompt_image_count") or 0)
    prompt_video_count = int(row.get("prompt_video_count") or 0)

    bgm_info = row.get("bgm_info") or {}
    if not isinstance(bgm_info, dict):
        bgm_info = {}

    # scene_cut：有镜头即 done
    scene_cut = "done" if shot_count > 0 else "pending"

    # subtitles：基于真实 Whisper transcript_srt 判断
    t_srt = row.get("transcript_srt")
    p_status = row.get("pipeline_status") if isinstance(row.get("pipeline_status"), dict) else {}
    if t_srt and str(t_srt).strip():
        subtitles = "done"
    elif isinstance(p_status, dict) and p_status.get("subtitles") in (
        "transcribing", "pending", "none", "error", "no_speech",
    ):
        # no_speech 是终态（已判定无人声对白），必须原样透出：落到 else 的 pending
        # 会让 UI 永远显示「排队中」，又是一次「看起来在处理其实永远不会好」。
        subtitles = str(p_status.get("subtitles"))
    else:
        subtitles = "pending"

    # 真实字幕句数：从上面已经取到的 transcript_srt 解析（**不新增任何查询/扫描**）。
    # 历史 bug（卡 t_2dbaaa0e）：模板把 `semantic_count`（有语义描述的镜头数）当句数，
    # asset #1080 因此显示「已就绪 · 55 句」而实际有 331 句。两个量互不相干，绝不复用。
    from . import subtitles as sub_mod  # 延迟导入：subtitles 反向依赖 db

    subtitle_cue_count = sub_mod.count_srt_cues(t_srt if isinstance(t_srt, str) else None)

    # bgm：优先看缓存状态，再看识别结果里有没有歌名
    bgm_status = str(bgm_info.get("status") or "").strip().lower()
    if bgm_status in ("done", "pending", "none"):
        bgm = bgm_status
    elif bgm_info.get("title"):
        bgm = "done"
    elif bgm_info.get("error"):
        bgm = "none"
    else:
        bgm = "pending"

    pct = round(tagged_count * 100.0 / shot_count, 1) if shot_count else 0.0
    tagging_progress = {
        "tagged": tagged_count,
        "total": shot_count,
        "pct": pct,
        "text": f"{tagged_count}/{shot_count} 镜 · {pct:.1f}%",
    }

    # 排队水位观测：**按 job 相对位置**算「前方等待」，不是全库计数（卡 t_5b1e8efb）
    q_row = _fetch_one(_QUEUE_POSITION_SQL, {"id": asset_id}) or {}
    queue_watermark = _queue_watermark(
        job_status=q_row.get("job_status"),
        ahead_count=int(q_row.get("ahead_count") or 0),
        job_id=q_row.get("job_id"),
    )

    return {
        "asset_id": int(row["id"]),
        "duration_sec": _jsonable(row.get("duration_sec")),
        "scene_cut": scene_cut,
        "subtitles": subtitles,
        # 真实字幕句数（SRT 块数），字幕徽章唯一允许引用的句数来源
        "subtitle_cue_count": subtitle_cue_count,
        "bgm": bgm,
        "bgm_info": bgm_info,
        "tagging_progress": tagging_progress,
        "queue_watermark": queue_watermark,
        "prompts": {
            "image": {"done": prompt_image_count, "total": shot_count},
            "video": {"done": prompt_video_count, "total": shot_count},
        },
        "shot_count": shot_count,
        "semantic_count": semantic_count,
    }


def get_asset_detail(asset_id: int) -> dict[str, Any] | None:
    """`/api/assets/{id}` 资产详情 + 完整流水线状态。"""
    asset = get_asset(asset_id)
    if not asset:
        return None
    pipeline = get_asset_pipeline_status(asset_id)
    meta = asset_meta(asset_id) or {}
    item = {k: _jsonable(v) for k, v in asset.items() if k not in _ASSET_PAGE_ONLY_KEYS}
    item["shot_count"] = int(meta.get("shot_count") or 0)
    item["up_name"] = meta.get("up_name") or ""
    item["favorite_count"] = int(meta.get("favorite_count") or 0)
    item["pipeline"] = pipeline or {}
    item["bgm_info"] = (asset.get("bgm_info") if isinstance(asset.get("bgm_info"), dict) else {}) or {}
    return item


def update_asset_bgm_info(asset_id: int, info: dict[str, Any]) -> dict[str, Any] | None:
    """写入 BGM 识别结果并同步刷新 pipeline_status.bgm（短事务即时 commit）。"""
    status = str((info or {}).get("status") or "").strip().lower() or "none"
    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE assets
               SET bgm_info = %(info)s::jsonb,
                   pipeline_status = jsonb_set(
                       coalesce(pipeline_status, '{}'::jsonb),
                       '{bgm}',
                       to_jsonb(%(status)s::text),
                       true
                   )
             WHERE id = %(id)s
            RETURNING id, bgm_info, pipeline_status
            """,
            {"id": asset_id, "info": json.dumps(info or {}, ensure_ascii=False), "status": status},
        )
        row = cur.fetchone()
        conn.commit()
        return dict(row) if row else None


def update_asset_pipeline_status(asset_id: int, patch: dict[str, Any]) -> dict[str, Any] | None:
    """增量更新 pipeline_status 快照缓存。"""
    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE assets
               SET pipeline_status = coalesce(pipeline_status, '{}'::jsonb) || %(patch)s::jsonb
             WHERE id = %(id)s
            RETURNING id, pipeline_status
            """,
            {"id": asset_id, "patch": json.dumps(patch or {}, ensure_ascii=False)},
        )
        row = cur.fetchone()
        conn.commit()
        return dict(row) if row else None


def get_asset_raw_path(asset_id: int) -> str | None:
    """原片的可读本地路径（**唯一推荐入口**）。

    热层（本地还有原片）直接返回本地路径；冷层（`storage_tier='remote'`，本地已回收）
    会经 AList WebDAV 把原片落地到缓存目录再返回 —— 调用方（whisper / BGM / 拆镜 /
    工作台导出）拿到的永远是一条能 `open()` 的真路径，不需要知道存储分层。

    失败语义：资产不存在或两处都没有副本 → None；网络/远端故障 → 抛
    `media.RemoteError`（区别于「视频本身没有」，便于上层给出不同提示）。
    """
    row = _fetch_one("SELECT * FROM assets WHERE id = %(id)s", {"id": asset_id})
    if not row:
        return None
    try:
        return str(media.resolve_media(row).materialize())
    except media.MediaUnavailable:
        return None


def split_shot(shot_id: int, split_sec: float) -> dict[str, Any] | None:
    """时间线切刀：把一个 shot 在 split_sec 处一分为二（短事务，无表锁）。

    事务内容：
      1. 校验 split_sec 严格落在 (start_sec, end_sec) 内；
      2. 原 shot 的 end_sec 缩短为 split_sec（dur_sec 为生成列自动更新）；
      3. 后续镜头 idx 整体 +1（倒序更新，避免 UNIQUE(asset_id, idx) 冲突）；
      4. 插入新 shot（split_sec -> 原 end_sec），schema_version = 0 等待后台补标；
      5. 关键帧/缩略图文件同步顺移，新镜头关键帧由调用方抽帧后回填。

    返回 {shot, new_shot, asset_id, split_sec}；参数非法/不存在返回 None 或抛 ValueError。
    """
    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT shot_id, asset_id, idx, start_sec, end_sec, keyframe_path, thumb_path,
                   tags, detector, confidence, motion_value, motion_band
              FROM shots
             WHERE shot_id = %(id)s
             FOR UPDATE
            """,
            {"id": shot_id},
        )
        orig = cur.fetchone()
        if not orig:
            conn.rollback()
            return None

        start = float(orig["start_sec"])
        end = float(orig["end_sec"])
        split = float(split_sec)
        if not (start < split < end):
            conn.rollback()
            raise ValueError(f"split_sec={split:.3f} 必须严格落在 ({start:.3f}, {end:.3f}) 之间")

        asset_id = int(orig["asset_id"])
        orig_idx = int(orig["idx"])

        # 后续镜头 idx 整体 +1（倒序更新避免唯一键冲突）
        cur.execute(
            """
            SELECT shot_id, idx FROM shots
             WHERE asset_id = %(aid)s AND idx > %(idx)s
             ORDER BY idx DESC
            """,
            {"aid": asset_id, "idx": orig_idx},
        )
        followers = cur.fetchall()
        for f in followers:
            cur.execute(
                "UPDATE shots SET idx = %(new_idx)s WHERE shot_id = %(sid)s",
                {"new_idx": int(f["idx"]) + 1, "sid": int(f["shot_id"])},
            )

        # 原 shot 截断
        cur.execute(
            """
            UPDATE shots
               SET end_sec = %(split)s
             WHERE shot_id = %(sid)s
            RETURNING shot_id, asset_id, idx, start_sec, end_sec, dur_sec, keyframe_path, thumb_path
            """,
            {"split": split, "sid": shot_id},
        )
        updated = cur.fetchone()

        # 原 shot 的 tags
        orig_tags = orig.get("tags") if isinstance(orig.get("tags"), dict) else {}
        new_tags = {}
        # 若原 shot 拥有 rhythm，继承 rhythm 标签以满足 shots_validate_rhythm_coverage 触发器
        if orig_tags.get("rhythm"):
            new_tags["rhythm"] = orig_tags["rhythm"]
        if orig_tags.get("camera"):
            new_tags["camera"] = orig_tags["camera"]
        if orig_tags.get("shot_scale"):
            new_tags["shot_scale"] = orig_tags["shot_scale"]

        # 新 shot：schema_version = 0（等待后台守护引擎按水位自然捞出补标）
        cur.execute(
            """
            INSERT INTO shots (asset_id, idx, start_sec, end_sec, detector, confidence,
                               tags, schema_version)
            VALUES (%(aid)s, %(idx)s, %(start)s, %(end)s, %(detector)s, %(confidence)s,
                    %(tags)s::jsonb, 0)
            RETURNING shot_id, asset_id, idx, start_sec, end_sec, dur_sec, schema_version
            """,
            {
                "aid": asset_id,
                "idx": orig_idx + 1,
                "start": split,
                "end": end,
                "detector": orig.get("detector") or "manual_split",
                "confidence": orig.get("confidence"),
                "tags": json.dumps(new_tags, ensure_ascii=False),
            },
        )
        new_shot = cur.fetchone()
        conn.commit()

        _refresh_stats_quiet()
        return {
            "asset_id": asset_id,
            "split_sec": split,
            "shot": dict(updated) if updated else None,
            "new_shot": dict(new_shot) if new_shot else None,
            "shifted_shots": len(followers),
        }


def update_shot_prompt(shot_id: int, prompt_image: str | None, prompt_video: str | None) -> bool:
    """回填单镜双通道提示词（短事务）。"""
    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE shots
               SET prompt_image = %(pi)s,
                   prompt_video = %(pv)s
             WHERE shot_id = %(sid)s
            """,
            {"pi": prompt_image, "pv": prompt_video, "sid": shot_id},
        )
        conn.commit()
        return cur.rowcount > 0


def merge_next_shot(shot_id: int) -> dict[str, Any] | None:
    """时间线相邻镜头物理合并（短事务，无表锁）。

    逻辑：
      1. 查找当前 shot（必须存在）；
      2. 查找同一 asset 下的紧邻下一镜头 next_shot（idx = orig.idx + 1）；
         若不存在下一镜，抛出 ValueError("当前镜头已是该视频最后一镜，无相邻下一镜头可合并")；
      3. 记录合并历史 merge_history：包含被合并掉的 next_shot 元数据，实现剪辑可逆；
      4. 扩展当前 shot：end_sec = next_shot.end_sec（dur_sec 为生成列自动更新），
         并将 merge_history 追加到当前 shot；
      5. 物理删除 next_shot；
      6. 后续镜头 idx 整体 -1（升序更新，避免 UNIQUE 冲突）；
      7. 返回合并后的详细元数据供后续物理图片清理与移动。
    """
    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT shot_id, asset_id, idx, start_sec, end_sec, tags, merge_history
              FROM shots
             WHERE shot_id = %(sid)s
             FOR UPDATE
            """,
            {"sid": shot_id},
        )
        curr = cur.fetchone()
        if not curr:
            conn.rollback()
            return None

        asset_id = int(curr["asset_id"])
        curr_idx = int(curr["idx"])

        cur.execute(
            """
            SELECT shot_id, asset_id, idx, start_sec, end_sec, tags, keyframe_path, thumb_path,
                   detector, confidence, motion_value, motion_band, prompt_image, prompt_video
              FROM shots
             WHERE asset_id = %(aid)s AND idx = %(next_idx)s
             FOR UPDATE
            """,
            {"aid": asset_id, "next_idx": curr_idx + 1},
        )
        nxt = cur.fetchone()
        if not nxt:
            conn.rollback()
            raise ValueError(f"镜头 shot_id={shot_id} 已是该资产最后一镜 (idx={curr_idx})，无相邻下一镜头可合并")

        next_shot_id = int(nxt["shot_id"])
        new_end_sec = float(nxt["end_sec"])

        # 整理合并历史记录（可逆留痕）
        history_entry = {
            "merged_shot_id": next_shot_id,
            "orig_start_sec": float(nxt["start_sec"]),
            "orig_end_sec": float(nxt["end_sec"]),
            "tags": nxt.get("tags") or {},
            "prompt_image": nxt.get("prompt_image"),
            "prompt_video": nxt.get("prompt_video"),
            "merged_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        raw_history = curr.get("merge_history")
        histories: list[dict[str, Any]] = raw_history if isinstance(raw_history, list) else []
        histories.append(history_entry)

        # 1. 扩展当前镜头时码与合并历史
        cur.execute(
            """
            UPDATE shots
               SET end_sec = %(end)s,
                   merge_history = %(hist)s::jsonb
             WHERE shot_id = %(sid)s
            RETURNING shot_id, asset_id, idx, start_sec, end_sec, dur_sec, merge_history
            """,
            {
                "end": new_end_sec,
                "hist": json.dumps(histories, ensure_ascii=False),
                "sid": shot_id,
            },
        )
        updated_curr = cur.fetchone()

        # 2. 删除 next_shot
        cur.execute("DELETE FROM shots WHERE shot_id = %(nid)s", {"nid": next_shot_id})

        # 3. 将后续镜头 idx 整体 -1（升序更新避免唯一键冲突）
        cur.execute(
            """
            SELECT shot_id, idx FROM shots
             WHERE asset_id = %(aid)s AND idx > %(merged_idx)s
             ORDER BY idx ASC
            """,
            {"aid": asset_id, "merged_idx": curr_idx + 1},
        )
        followers = cur.fetchall()
        for f in followers:
            cur.execute(
                "UPDATE shots SET idx = %(new_idx)s WHERE shot_id = %(sid)s",
                {"new_idx": int(f["idx"]) - 1, "sid": int(f["shot_id"])},
            )

        conn.commit()

        _refresh_stats_quiet()
        return {
            "asset_id": asset_id,
            "shot_id": shot_id,
            "merged_shot_id": next_shot_id,
            "merged_idx": curr_idx + 1,
            "shot": dict(updated_curr) if updated_curr else None,
            "shifted_shots": len(followers),
        }
def prioritize_asset_tagging(asset_id: int, priority: int = 100) -> bool:
    """将指定资产提权至 P0 优先级队列，使后台打标引擎立即优先处理该视频镜头。"""
    with write_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE assets SET tag_priority = %(priority)s WHERE id = %(aid)s RETURNING id",
                {"priority": priority, "aid": asset_id}
            )
            row = cur.fetchone()
            conn.commit()
            return row is not None
