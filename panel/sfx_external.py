"""sfx_external 只读查询模块（卡 t_5127618f）。

**边界**：本模块只做 SELECT，复用 `panel.db.connect()`（物理只读连接）。
不注册路由、不碰模板、不改 `panel/app.py` / `panel/db.py` ——
路由挂载与 UI 由 seika 的卡负责接线，本模块只提供可 import 的查询函数与 SQL 构造器。

数据前提（实测，见 schema/026_sfx_external.sql）：
- 51,197 条 FSD50K 外部索引；不持有任何音频文件，`redistributable` 恒 false；
- `external_url` = `https://freesound.org/s/<id>/`，实测 302 → 作者规范页；
  **上游存在少量已删除音效**（60 条随机抽样 59 条 200、1 条 404），
  所以 UI 侧必须把外链当作「可能失效的跳转」，不要承诺一定能播放。

检索路径（都走索引，见 schema/026 的 GIN/trgm）：
- 关键词 → `search_blob ILIKE '%kw%'`（`idx_sfx_external_search_blob`，GIN trgm）
- 标签   → `labels @> ARRAY[...]`（`idx_sfx_external_labels`，GIN）
- 许可 / 分割集 → btree

**关键词长度警告**：pg_trgm 对 < 3 字符的关键词抽不出可用 trigram，
`ILIKE '%ab%'` 会退化为顺序扫描（51k 行实测仍在百毫秒内，但不再走索引）。
本模块不阻止短词（那是产品决策），只在 `search()` 的返回值里如实标注
`used_index_hint=False`，让上层能提示「换个更具体的词」。
"""

from __future__ import annotations

from typing import Any, Iterable
from urllib.parse import urlencode

from . import db

#: 单页条数上限（与面板其它列表口径一致，防一次拉爆）
PAGE_SIZE_DEFAULT = 60
PAGE_SIZE_MAX = 240

#: `/api/sfx-external/search` 的分页口径（卡 t_cb56aa88）：默认 24（4 列网格整除），
#: 上限 100 —— 比模块的 PAGE_SIZE_MAX 更紧，因为这是外链跳转列表，不是本地文件列表。
API_LIMIT_DEFAULT = 24
API_LIMIT_MAX = 100

#: 外链 404 时的备选落点：freesound 站内按标题搜索。
#: 数据集是 2020 年快照，实测约 4.2% 原声已被作者删除（全库约 2,000 条），
#: 所以 UI 侧必须假设深链「可能失效」并留一个必然可用的搜索页兜底。
#: 只到 `?` 为止：查询串由 `urlencode` 拼，不要在这里再写一个 `q=`（会拼出 `?q=q=...`）。
FREESOUND_SEARCH_URL = "https://freesound.org/search/?"

#: 许可枚举（与 sfx_external_license_chk 同步；drift 由单测守住）
LICENSES: tuple[str, ...] = ("cc0", "cc-by-3.0", "cc-by-nc-3.0", "cc-sampling-plus-1.0")

#: 分割集枚举（与 sfx_external_split_chk 同步）
SPLITS: tuple[str, ...] = ("dev", "eval")

#: pg_trgm 能抽出可用 trigram 的最短长度
MIN_INDEXED_KEYWORD_LEN = 3

#: 返回给上层的字段（不含 search_blob：它是检索用的中间列，UI 不需要）
_SELECT_COLUMNS = """
    id, source, source_ref, title, description, uploader,
    labels, mids, labels_source, tags, license, license_url,
    split, external_url, redistributable
"""


# --------------------------------------------------------------------------- #
# SQL 构造（纯函数，不碰数据库 —— 单测直接断言 SQL 形状）
# --------------------------------------------------------------------------- #
def _escape_like(term: str) -> str:
    """转义 LIKE 通配符。

    用户输入里的 `%` / `_` 必须当字面量：不转义的话搜 `100%` 会变成
    「任意后缀」，搜 `a_b` 会匹配 `axb`，结果集悄悄变大而没人发现。
    反斜杠自身先转义，否则 `\\%` 会被拼成 `\\\\%` 再被当成转义符。
    """
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def split_multi(values: Iterable[str] | str | None) -> list[str]:
    """把 HTTP 多值参数摊平成去重列表（同时支持 `?labels=a&labels=b` 与 `?labels=a,b`）。

    去重保序：重复值会让 `labels @> ARRAY[...]` 多带一份无用元素，虽然结果不变，
    但会让 EXPLAIN 的 array 长度看着像用户真的选了两个维度的同一项。
    """
    if values is None:
        return []
    raw = [values] if isinstance(values, str) else list(values)
    out: list[str] = []
    for chunk in raw:
        for part in str(chunk or "").split(","):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out


def _normalize_licenses(license: str | Iterable[str] | None) -> list[str]:
    """把 license 参数归成去重列表；未知许可直接抛 ValueError（不静默丢弃）。

    静默丢弃是最坏的一种「筛选看起来生效」：用户选了 3 个许可，SQL 只带 1 个，
    结果集偏小却没人报错。所以这里未知值一律炸给上层（HTTP 层转 400）。
    """
    if license is None:
        return []
    raw = [license] if isinstance(license, str) else list(license)
    out: list[str] = []
    for value in raw:
        value = str(value or "").strip()
        if not value:
            continue
        if value not in LICENSES:
            raise ValueError(f"未知 license：{value!r}（允许：{LICENSES}）")
        if value not in out:
            out.append(value)
    return out


def clamp_api_limit(limit: Any) -> int:
    """API 层 limit 夹取：默认 `API_LIMIT_DEFAULT`、上限 `API_LIMIT_MAX`，非法值回落默认。"""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return API_LIMIT_DEFAULT
    return max(1, min(value, API_LIMIT_MAX))


def dead_link_fallback(title: str | None, source_ref: str | None = None) -> str:
    """外链 404 时的备选 URL：freesound 站内按标题搜索（标题缺失退化为编号）。

    必须是**一定能打开的搜索页**，不能是深链，否则兜底本身也会 404。
    `urlencode` 负责空格 → `+`、`&` / `#` / 中文的安全编码：手拼字符串会把
    `Rain & Thunder` 截成只搜 `Rain `。
    """
    term = (title or "").strip() or (source_ref or "").strip()
    return FREESOUND_SEARCH_URL + urlencode({"q": term})


def build_where(
    *,
    keyword: str | None = None,
    labels: Iterable[str] | None = None,
    license: str | Iterable[str] | None = None,
    split: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """构造 WHERE 子句（检索与分面共用同一套过滤语义），返回 (where_sql, params)。

    `license` 收单值也收多值（HTTP 多选）：
      - 单值 → `license = %(license)s`（既有调用方与单测断言的形状，不改）；
      - 多值 → `license = ANY(%(licenses)s)`（同维 OR）。
    """
    where: list[str] = []
    params: dict[str, Any] = {}

    kw = (keyword or "").strip()
    if kw:
        params["kw"] = f"%{_escape_like(kw)}%"
        where.append("search_blob ILIKE %(kw)s")

    label_list = [x for x in (labels or []) if x and x.strip()]
    if label_list:
        params["labels"] = label_list
        where.append("labels @> %(labels)s")

    license_list = _normalize_licenses(license)
    if len(license_list) == 1:
        params["license"] = license_list[0]
        where.append("license = %(license)s")
    elif license_list:
        params["licenses"] = license_list
        where.append("license = ANY(%(licenses)s)")

    if split:
        if split not in SPLITS:
            raise ValueError(f"未知 split：{split!r}（允许：{SPLITS}）")
        params["split"] = split
        where.append("split = %(split)s")

    return (("WHERE " + " AND ".join(where)) if where else ""), params


def build_search_sql(
    *,
    keyword: str | None = None,
    labels: Iterable[str] | None = None,
    license: str | Iterable[str] | None = None,
    split: str | None = None,
    order: str = "relevance",
    limit: int = PAGE_SIZE_DEFAULT,
    offset: int = 0,
) -> tuple[str, dict[str, Any]]:
    """构造检索 SQL，返回 (sql, params)。

    分页总数用 `count(*) OVER ()` 在同一次扫描里算出来 —— 不额外跑第二条
    `SELECT count(*)`，否则 51k 行要扫两遍。
    """
    where_sql, params = build_where(keyword=keyword, labels=labels, license=license, split=split)
    kw = (keyword or "").strip()

    # 排序：有检索词时按「命中字段的优先级」粗排，否则按 id。
    # 只用到窄列，避免为了排序 detoast description/tags。
    if order == "title":
        order_sql = "ORDER BY title NULLS LAST, id"
    elif order == "license":
        order_sql = "ORDER BY license, id"
    elif order == "relevance" and kw:
        params["kw_prefix"] = f"{_escape_like(kw)}%"
        order_sql = (
            "ORDER BY (title ILIKE %(kw_prefix)s) DESC, "
            "(labels::text ILIKE %(kw)s) DESC, id"
        )
    else:
        order_sql = "ORDER BY id"

    params["limit"] = max(1, min(int(limit), PAGE_SIZE_MAX))
    params["offset"] = max(0, int(offset))

    sql = f"""
        SELECT {_SELECT_COLUMNS}, count(*) OVER () AS _total
          FROM sfx_external
          {where_sql}
         {order_sql}
         LIMIT %(limit)s OFFSET %(offset)s
    """
    return sql, params


def build_facets_sqls(
    *,
    keyword: str | None = None,
    labels: Iterable[str] | None = None,
    license: str | Iterable[str] | None = None,
    split: str | None = None,
    top_labels: int = 24,
) -> dict[str, tuple[str, dict[str, Any]]]:
    """构造分面 SQL 组，返回 {license: (sql, params), split: ..., labels: ...}。

    为什么是 3 条窄查询而不是 1 条大 CTE（实测对比）：
      - 单条 CTE（base 被引用 4 次）会把 51k 行物化到 temp 再扫 4 遍，
        实测 215 ms / 406 个 temp page；
      - 3 条独立聚合各只取需要的窄列，实测 license 11 ms + split 8 ms +
        labels 46 ms ≈ 65 ms，且带筛选条件时三条都走各自的索引。
    总数不单独查：license 是 NOT NULL，4 组计数之和即总数（少一次全表扫）。
    """
    where_sql, params = build_where(keyword=keyword, labels=labels, license=license, split=split)

    label_params = dict(params)
    label_params["top_labels"] = max(1, min(int(top_labels), 100))

    return {
        "license": (
            f"SELECT license, count(*) AS n FROM sfx_external {where_sql} GROUP BY license",
            dict(params),
        ),
        "split": (
            f"SELECT split, count(*) AS n FROM sfx_external {where_sql} GROUP BY split",
            dict(params),
        ),
        "labels": (
            f"""
            SELECT lbl AS label, count(*) AS n
              FROM sfx_external, unnest(labels) AS lbl
              {where_sql}
             GROUP BY lbl
             ORDER BY n DESC, lbl
             LIMIT %(top_labels)s
            """,
            label_params,
        ),
    }


# --------------------------------------------------------------------------- #
# 执行层（只读连接）
# --------------------------------------------------------------------------- #
def _row_to_item(row: dict[str, Any]) -> dict[str, Any]:
    """把 DB 行转成上层可直接渲染的 dict（去掉内部列）。"""
    item = dict(row)
    item.pop("_total", None)
    # tags 是 jsonb → psycopg 已解析成 Python 对象（FSD50K 是字符串数组）
    if item.get("tags") is None:
        item["tags"] = []
    # labels/mids 是 text[] → psycopg 已解析成 list；NULL 归成空列表
    item["labels"] = item.get("labels") or []
    item["mids"] = item.get("mids") or []
    # 外链可能因上游删除而 404，显式标注「这是外跳，不是本地文件」
    item["is_external"] = True
    item["redistributable"] = False
    # 404 兜底：数据集是 2020 年快照，实测约 4.2% 深链已被作者删除，
    # UI 必须能在外跳失效时退到站内搜索页（这里出数据，前端只负责用）。
    item["dead_link_fallback"] = dead_link_fallback(item.get("title"), item.get("source_ref"))
    return item


def search(
    *,
    keyword: str | None = None,
    labels: Iterable[str] | None = None,
    license: str | Iterable[str] | None = None,
    split: str | None = None,
    order: str = "relevance",
    limit: int = PAGE_SIZE_DEFAULT,
    offset: int = 0,
) -> dict[str, Any]:
    """检索 sfx_external，返回 {items, total, limit, offset, used_index_hint}。"""
    sql, params = build_search_sql(
        keyword=keyword, labels=labels, license=license, split=split,
        order=order, limit=limit, offset=offset,
    )
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()

    total = rows[0]["_total"] if rows else 0
    kw = (keyword or "").strip()
    return {
        "items": [_row_to_item(r) for r in rows],
        "total": int(total),
        "limit": params["limit"],
        "offset": params["offset"],
        # 短词走不了 trgm 索引：如实上报，让上层可以提示「换个更具体的词」
        "used_index_hint": (not kw) or len(kw) >= MIN_INDEXED_KEYWORD_LEN,
    }


def facets(
    *,
    keyword: str | None = None,
    labels: Iterable[str] | None = None,
    license: str | Iterable[str] | None = None,
    split: str | None = None,
    top_labels: int = 24,
) -> dict[str, Any]:
    """返回当前筛选条件下的分面：{licenses, splits, top_labels, total}。"""
    sqls = build_facets_sqls(
        keyword=keyword, labels=labels, license=license, split=split, top_labels=top_labels
    )
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(*sqls["license"])
        licenses = cur.fetchall()
        cur.execute(*sqls["split"])
        splits = cur.fetchall()
        cur.execute(*sqls["labels"])
        top = cur.fetchall()

    return {
        "licenses": sorted(licenses, key=lambda r: (-r["n"], r["license"])),
        "splits": sorted(splits, key=lambda r: (r["split"] is None, r["split"])),
        "top_labels": [{"label": r["label"], "n": r["n"]} for r in top],
        # license NOT NULL ⇒ 各 license 计数之和即当前筛选下的总行数
        "total": int(sum(r["n"] for r in licenses)),
    }


def get(source_ref: str, source: str = "fsd50k") -> dict[str, Any] | None:
    """按 (source, source_ref) 取单条；不存在返回 None。"""
    sql = f"""
        SELECT {_SELECT_COLUMNS}
          FROM sfx_external
         WHERE source = %(source)s AND source_ref = %(source_ref)s
    """
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, {"source": source, "source_ref": str(source_ref)})
        row = cur.fetchone()
    return _row_to_item(row) if row else None


def stats() -> dict[str, Any]:
    """全表水位（供页面头部/健康检查用）。

    返回 `total` / `by_license`（许可分布，卡面要求）/ `cc0` / `uploaders` / `derived_labels`。
    两条语句共用同一连接/事务（psycopg 默认非 autocommit），所以读的是同一快照；
    许可列 NOT NULL ⇒ `by_license` 各组之和恒等于 `total`（单测断言这条不变量）。
    """
    sql = """
        SELECT count(*)                                        AS total,
               count(*) FILTER (WHERE license = 'cc0')         AS cc0,
               count(DISTINCT uploader)                        AS uploaders,
               count(*) FILTER (WHERE labels_source = 'pp_ratings') AS derived_labels
          FROM sfx_external
    """
    dist_sql = """
        SELECT license, count(*) AS n
          FROM sfx_external
         GROUP BY license
         ORDER BY n DESC, license
    """
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(sql)
        row = cur.fetchone() or {}
        cur.execute(dist_sql)
        dist = cur.fetchall()
    payload: dict[str, Any] = {k: int(v or 0) for k, v in row.items()}
    payload["by_license"] = [{"license": r["license"], "n": int(r["n"])} for r in dist]
    return payload
