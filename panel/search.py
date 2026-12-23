"""检索层：`search_shots()` / `count_search()` / `search_page()`。

统一入口给三处用：面板的 `/api/search`、agent 的 `scripts/search_cli.py`、测试。
三者行为必须一致，所以**只有这一个实现**，别在 app / CLI 里各拼一遍 SQL。

## 为什么单独一个模块，而不是塞进 `panel/db.py`

`db.py` 已经承载资产/镜头/分面三套查询，而且此刻有并行会话在改它（面板搜索 UI 卡
t_4f83b136 与打标卡 t_88ea86de 都会碰 `normalize_filters` / `_where`）。
检索这一层是**新增的横切能力**，独立成文件可以把冲突面压到零，也让它能被单独测试。
本模块只从 `db` 借三样东西：`connect()`（只读连接）、`taxonomy_labels()`（词表缓存）、
`SEMANTIC_TAG_KEYS` / `MOTION_BAND_LABELS`（既有口径常量）。

## 关键词召回为什么是 ILIKE 而不是 pg_trgm（实测，2026-10-21）

| 形状 | 计划 | 耗时 | 地铁 / 电竞 / 游戏 命中 |
|---|---|---|---|
| `col ILIKE '%w%'` | Seq Scan | 20–35 ms | 3 / 1034 / 865 |
| `col % 'w'`（similarity） | Bitmap Index Scan | 0.5–9 ms | 0 / 21 / 13 |
| `'w' <% col`（word_similarity） | Bitmap Index Scan | 0.5–4.6 ms | 1 / 226 / 290 |

中文 2 字词的 trigram 集合与长描述几乎不重叠，`similarity` 卡在 0.3 阈值下 →
**trgm 当召回会静默漏结果**（「地铁」漏 3/3，「特写」漏 215/215）。宁可 20 ms 也不要
「搜不到还以为库里没有」，所以主召回用 `strpos(lower(col), lower(token)) > 0`
（等价 ILIKE 但**没有通配符转义面**：`%` / `_` / `\\` 都当普通字符）。
trgm 只在两处出现：`fuzzy=1` 时作为可选召回档（走 GIN 索引），以及相关度打分里的
`word_similarity()`（只在候选行上算，不进 WHERE）。

## 相关度怎么算（可解释，不做玄学）

每个词取「命中的最重字段」权重，跨词求和：

    score = Σ_token ( greatest(字段权重 × 命中, 受控字段命中权重) + 0.4 × word_similarity )

字段权重：title 3.0 > subject 2.5 > frame/description 2.0 > mood/onscreen_text 1.5 >
color_tone 1.2 > rhythm_note 1.0 > 受控值（分类/景别/运镜/运动档）1.5。
「受控值命中」是加分项，**不是硬过滤**——敲「特写」既会召回文字里写着特写的镜头，
也会召回 shot_scale=close 的镜头，但不会声称「这个镜头的文本里有特写两个字」。

## 同义词 / 概念层（schema/030，卡 t_18406740）

字面子串召回的天花板：用户敲「下雨」只拿到 45 条，而库里「雨」有 1721 条（2.6%）。
所以加了一层**表驱动**的概念展开：

    search_synonyms(term, canonical, weight, direction, source, enabled, note, created_at)

* 一个 term 只属于一个 canonical（`unique(term)`）⇒ 展开结果确定、可审计；
* `direction='both'` 双向（雨 ↔ 下雨），`'forward'` 单向（运镜 → 摇镜/推镜，反向不展开）；
* **代码里不硬编码任何词对**，表内容随时可增删 —— 检索层每次查询都重新读表
  （`_synonym_rows()` 不做进程内缓存），改完立刻生效，不用改代码、不用重启、不用清缓存；
* 展开**只在本模块**做（`_token_parts()`）：面板 `/shots/{view}?q=` 已经走
  `q_where/q_score`，所以面板与 `/api/search` 自动一致，`db.py` 里不许再写第二份；
* 组内 OR、组间仍 AND；**已被「词表别名 / 受控值」解析掉的 token 不再展开**
  （否则同一行会被两种口径重复计数，且「同簇 total 互等」这条不变量会破）。

## n-gram 表达式索引（schema/031/031b）

展开把 WHERE 从「1 个 strpos」变成「N 个 OR」——雨簇 7 词实测 count 一条就从 77 ms 涨到
150–175 ms，`/api/search` 还要再取页，直接打穿 <200 ms 目标。所以同批上候选集预过滤：

    CREATE INDEX ... USING gin (insp_ngram_tsv(f_search_text))   -- 字 + 双字 n-gram

* **不是**给 `shots` 加 STORED tsvector 列：行宽 5.5 KB 已经是上一轮变慢的根因；
* `insp_ngram_query(token)` 生成同构 tsquery，只当**预过滤**用（可能多召回、绝不漏召回），
  score 与最终判定仍在 `f_search_text` 上算；
* 预过滤写成 `(strpos(…) or strpos(…)) and insp_ngram_tsv(...) @@ …` ——
  strpos 在前是为了短路：计划走顺序扫描时不会逐行构建 tsvector（实测 230 µs/行，
  全表 40 s，那才是真正的坑）。
* 引擎可一键回退：`INSP_SEARCH_ENGINE=ngram|strpos`（默认 ngram）、
  `INSP_SEARCH_SYNONYMS=0|1`（默认 1）。两条路径都保留、都有等价性单测。

## 预过滤只在「候选集小」时才加（卡 t_254c6a82）

位图扫描要为每个候选行**随机回表 + 重算** `insp_ngram_tsv()`，所以它的成本随候选集线性涨；
纯 `strpos` 走并行顺序扫描，整张 325 MB 的 heap 固定 ~50–100 ms。实测分界 ≈ 2,500 行候选
（`人` 41,051 候选 → 预过滤 1779 ms，比不预过滤的 62.8 ms 慢 **28 倍**；
`地铁` 447 候选 → 13.1 ms，比 51.8 ms 快 4 倍）。所以先**有界地数一次候选集**
（`limit 2501` 早停，0.4–9 ms），再决定加不加这一臂：见 `PREFILTER_CANDIDATE_MAX`。

⚠ 丢掉的永远是**预过滤（planner 提示）**，不是 `strpos`（判定）。预过滤是 strpos 的超集，
`(strpos AND ngram) ≡ strpos` ⇒ 去掉它逐行结果不变。反过来「只留 ngram 丢 strpos」会
**改变结果集**：实测最坏的词 `夜景城市` 从 10 条漂到 1,167 条（+11570%），
所以那条路明确不走（数字与理由：`var/evidence/t_254c6a82/PLAN.md`）。

## 一次扫描同时拿「共 N 条」与本页（卡 t_254c6a82）

慢档词原来 `count(*)` 432 ms + `LIMIT` 取页 443 ms 各扫一遍。`search_page_merged()`
用 `count(*) over ()` 把它们并成一趟（窗口在 `limit` 之前求值 ⇒ 数的是整个结果集）。
实测 建筑 105.5 → **70.2 ms**、雨 88.6 → **43.6 ms**、无此词xyz 37.5 → **6.6 ms**。
带游标、或「受控等值臂主导且没有位图约束」的大结果集（`强运镜` 117,456 行：单扫描
160.6 ms vs 两趟并发 109.5 ms）退回两条查询并发。`INSP_SEARCH_MERGED_COUNT=0` 整条退回。
"""

from __future__ import annotations

import base64
import binascii
import concurrent.futures
import json
import logging
import math
import os
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import db, embedding, usability

logger = logging.getLogger(__name__)

#: 单页上限。面板无限滚动按 60 一页取，agent 一般要 5–20。
SEARCH_LIMIT_DEFAULT = 60
SEARCH_LIMIT_MAX = 240

#: 关键词上限：词数 / 单词长度（防「把整篇文章粘进搜索框」变成全表 LIKE）
MAX_TOKENS = 8
MAX_TOKEN_LEN = 64

#: 排序取值（与面板 UI 的下拉一一对应）
SORT_OPTIONS = ("relevance", "dur_asc", "dur_desc", "motion_desc", "newest")

SORT_LABELS: dict[str, str] = {
    "relevance": "相关度",
    "dur_asc": "时长短→长",
    "dur_desc": "时长长→短",
    "motion_desc": "运动量从大到小",
    "newest": "最新入库",
}

#: 排序键：sort → (表达式, 是否降序, 回填 cursor 时的 SQL 类型)
#: `score` 是 SELECT 里的别名，keyset 判据里会展开成同一个表达式（见 `_score_sql`）。
SORT_KEYS: dict[str, tuple[str, bool, str]] = {
    "relevance": ("score", True, "double precision"),
    "dur_asc": ("v.dur_sec", False, "numeric"),
    "dur_desc": ("v.dur_sec", True, "numeric"),
    # coalesce 掉 NULL：motion_value 有 NULL（未实测运动量的镜头），
    # 带 NULL 的 keyset 判据要额外处理 NULLS LAST，不值得，直接把 NULL 压到最低。
    "motion_desc": ("coalesce(v.motion_value, -1)", True, "double precision"),
    "newest": ("v.ingested_at", True, "timestamptz"),
}

#: 关键词召回/打分的**唯一文本源**：`shots.f_search_text`。
#:
#: 它是 schema/021 的 STORED 生成列 —— 把下面 7 个 tags 键拼成一列（191 B/行）。
#: 为什么不再逐字段读 `tags->>'x'`（卡 t_e2ab3c1b，2026-10-28 实测）：
#:   * `shots` 已涨到 1040 MB / 5.5 KB 行宽（tags 308 MB + prompt_* 三列 300 MB），
#:     7 个 jsonb 键逐行 detoast ⇒ 单次 count 逻辑读 4.27M buffers ≈ 32.6 GB、2121 ms；
#:   * 换成这一列后 count 165 ms / 取页 100 ms（`q=雨`、`q=强运镜` 同量级）。
#: 召回等价性（不是「差不多」）：f_search_text 拼的正是这 7 个键，且
#: `tags ? 'audio'` / `tags ? 'rhythm_note'` 在 172,959 行里**一次都没出现过**（实测 = 0），
#: 所以换列前后逐词 total 完全相同 —— 由 tests/test_search_layer.py 的
#: `TestRecallEquivalence` 用「同一个 REPEATABLE READ 快照里新旧两套 WHERE 对比」钉住。
TEXT_COLUMN = "f_search_text"

#: 一档：镜头级文本命中
TEXT_WEIGHT = 2.0
#: 二档：受控值命中（词表中文名 / 英文 value 精确落到字段上时）
CONTROLLED_WEIGHT = 1.5
#: 三档：兜底（fuzzy 档的额外命中）
FUZZY_WEIGHT = 1.0
#: 四档：标题命中。**只做召回、不做排序**。
#: 旧值是 4.0（最高档），而标题是**资产级**信息：一条素材标题里带「雨」，它的
#: 几百个镜头全部拿 4.0，再按 `shot_id asc` 排 → 搜「雨」top60 只有 1 个素材、
#: 60 张卡是同一条视频（实测）。压到 0.8（低于任何镜头级命中）后，标题命中
#: 只剩「这条素材能被搜到」这一个作用，排序由镜头自己的文本决定。
TITLE_WEIGHT = 0.8
#: 素材内序号衰减：同一条素材的镜头每往后一个 idx 减 0.01（最多减 40 个 = 0.4）。
#: 两条硬约束：
#:   1. 衰减上限 0.4 **必须小于最小档距 0.5** ⇒ 衰减永远不能把低档顶到高档之上；
#:   2. 但它足以把「同档同分」的镜头打散 —— 「强运镜」117,456 镜同属 1.5 档，
#:      加了衰减后 top60 = 60 个不同素材（实测；不加则是 1 个素材的连续镜头）。
DECAY_PER_IDX = 0.01
DECAY_MAX_IDX = 40

#: 每页同素材上限（卡 t_e2ab3c1b 要求 2–3 条）。衰减已经把同素材打散，
#: 这个上限是**兜底保证**：无论排序怎么变，一页里同一条素材最多 3 张卡。
#: 只在「按相关度」且**没有指定 asset_id** 时生效（看单条素材时不该被截断）。
MAX_PER_ASSET_PER_PAGE = 3
#: 取页时为了做「同素材上限」要多读几倍行（上限过滤会丢掉一部分行）。
#: 4 倍足够：实测 8 个验收词在 60 行窗口里同素材最多 2–3 条。
PER_ASSET_SCAN_FACTOR = 4

#: 检索查询的并行度（`max_parallel_workers_per_gather`，仅本会话 `SET LOCAL`）。
#:
#: 默认 2 在 64 核机器上是浪费：检索的 count 与取页各要全表扫一遍 1 GB 的 shots，
#: 这两个查询是**纯扫描 + 过滤**，加 worker 几乎线性加速。实测（`q=强运镜`，11.7 万命中）：
#:
#: | workers | count | 取页 |
#: |---|---|---|
#: | 2（默认） | 125–138 ms | 180–187 ms |
#: | 4 | 79–95 ms | 133–143 ms |
#: | 6 | 56–58 ms | 80–82 ms |
#:
#: 取 4：把「count ∥ 取页」压到 ~150 ms，同时不给并发请求留太少 worker
#: （每个查询最多 5 个进程，PG 的 `max_parallel_workers` 还会兜总量）。
SEARCH_PARALLEL_WORKERS = 4
#: 实际生效点在 `db.READ_ONLY_OPTIONS`（libpq `-c max_parallel_workers_per_gather=4`），
#: 见那里的注释；这里保留常量与实测表，改值要两边一起改。

# --------------------------------------------------------------------------- #
# 两个一键回退开关（schema/030 同义词层、schema/031 n-gram 索引）
#
# 生产要退的时候不该改代码、不该改 SQL，只改 env 重启即可 —— 这是给线上留的退路。
# 默认值 = 新能力全开（ngram + 同义词），因为两条路径都有等价性单测钉住。
# --------------------------------------------------------------------------- #

#: `INSP_SEARCH_ENGINE=ngram|strpos`（默认 ngram）
#:   ngram  —— 关键词召回额外加一个 `insp_ngram_tsv(f_search_text) @@ tsquery` 预过滤，
#:             走 schema/031b 的 GIN 表达式索引（候选集位图 → 只在候选行上算 strpos/score）；
#:   strpos —— 老路径，纯 `strpos()` 全表过滤，不碰任何函数/索引。
#: 两条路径的**召回必须逐词完全相等**（预过滤只允许「多召回」再被 strpos 收口），
#: 由 tests/test_search_layer.py 的同快照等价性用例钉住。
SEARCH_ENGINE_ENV = "INSP_SEARCH_ENGINE"
SEARCH_ENGINES = ("ngram", "strpos")
DEFAULT_SEARCH_ENGINE = "ngram"

#: `INSP_SEARCH_SYNONYMS=0|1`（默认 1）。关掉 = 回到纯字面匹配（基线口径）。
SEARCH_SYNONYMS_ENV = "INSP_SEARCH_SYNONYMS"
DEFAULT_SEARCH_SYNONYMS = True

#: `INSP_SEARCH_MERGED_COUNT=0|1`（默认 1）。
#:   1 —— `search_page()` 先试「一次扫描同时拿 total 与本页」（见 `search_page_merged`）；
#:   0 —— 退回「count ∥ 取页」两条查询各扫一遍的老形状。
#: 这条开关是给线上的退路：窗口函数 `count(*) over ()` 改了 total 的**来源**
#: （虽然实测逐词相等），出问题时要能一键切回原来那条独立的 `count(*)`。
MERGED_COUNT_ENV = "INSP_SEARCH_MERGED_COUNT"
DEFAULT_MERGED_COUNT = True

#: `INSP_SEARCH_SEMANTIC_WAIT_MS`（默认 1200）。语义 query 编码的**等待预算**。
#:
#: 为什么要有预算（卡 t_496e9e00 缺陷 A/C）：panel 进程没有 torch，query 编码靠子进程。
#: 常驻 sidecar 把「每次重新加载 1.9GB 模型」摊销成一次，但它空闲会退出
#: （`INSP_EMBEDDING_QUERY_IDLE_SEC`），于是空闲后的**第一条**查询仍要付一次加载（实测 8.0s）。
#: 用户要的不是「慢但正确」，而是「别静默卡 8 秒」：预算用尽就立刻用关键词出结果，
#: 同时把 `semantic_warming=True` 如实报给前端；加载在后台继续跑完，向量进 TTL 缓存，
#: 下一次查询命中即 0ms。
#:
#: 1.2s 的取法：正常一次 query 编码（模型已常驻）实测 30–120ms，SQL 召回 ~100–300ms；
#: 1.2s 已经是「明显异常」的界，同时短到用户不会以为页面卡死。设 0 = 不等（永远先用
#: 关键词出结果，后台预热）；设很大 = 退回「静默等加载」的旧行为。
SEMANTIC_WAIT_ENV = "INSP_SEARCH_SEMANTIC_WAIT_MS"
DEFAULT_SEMANTIC_WAIT_SEC = 1.2

#: 语义分支「真的跑过但降级了」时的三种状态（`search_page()` 的 `semantic_state`）。
SEMANTIC_STATE_OK = "ok"            # 语义召回参与了本次结果
SEMANTIC_STATE_WARMING = "warming"  # 模型还在加载，本次按关键词出结果（会自愈）
SEMANTIC_STATE_ERROR = "error"      # 编码/召回真的失败，本次按关键词出结果（要人看）
SEMANTIC_STATE_DEGENERATE = "degenerate"  # 召回跑了，但候选集全并列（向量塌缩），排序无意义
#: 召回跑了、一条也没进结果（卡 t_af2aa9a1 第 3 项）。与 `ok` 的区别是**贡献数**：
#: 实测 `q=猫&shot_scale=close` 时语义 top-200 全是远景、被分面全筛掉，语义通道贡献 0 条，
#: 而旧代码仍报 `ok` —— 用户看到「语义模式」却全是关键词结果，没有一个字段说得出真相。
SEMANTIC_STATE_EMPTY = "empty"

#: 语义召回时给 HNSW 传的参数（`_rows(settings=…)`，事务内生效）。
#:
#: `hnsw.iterative_scan = relaxed_order`（pgvector ≥ 0.8）解决的是**后置过滤把扫描配额吃空**
#: 这一类「静默返回 0 条」。实测（卡 t_af2aa9a1，生产库）：
#:   * 17.7 万行被 `--force` 全量重写后，HNSW 里堆着旧版本；`ef_search=40` 的候选配额被
#:     这些失效条目吃满 ⇒ `ORDER BY embedding <=> qvec LIMIT 10` **返回 0 行**（`q=猫`、
#:     `q=城市夜景`；而 `q=猫在窗边` 正常）。关掉 index scan 用顺扫就有 10 行 ⇒ 不是数据问题，
#:     是索引扫描的配额问题。
#:   * 同一现象也会发生在本卡的**分面下推**上：`WHERE shot_scale=close` 是后置过滤，
#:     分面越selective，配额越容易被吃空 ⇒ 语义通道静默贡献 0 条。
#: `relaxed_order` 让 pgvector 在配额用尽后继续往下走，直到凑够 LIMIT。
#: 排序不受影响：`sem_hits` 用 `row_number() OVER (ORDER BY c.dist …)` 自己重排，
#: 语义模式又把 `1 - dist` 当排序键 —— 检索到的集合才是关键，遍历顺序无所谓。
#: 配套的索引卫生（重建后跑一次 `VACUUM (ANALYZE) shot_embeddings`）见报告：
#: 实测 VACUUM 80s 后同一批查询不靠这个 GUC 也正常，但**不能指望每次都有人记得跑**。
_SEM_SETTINGS: dict[str, str] = {"hnsw.iterative_scan": "relaxed_order"}


def merged_count_enabled() -> bool:
    """单扫描 total 是否生效（非法值一律当默认）。"""
    raw = os.environ.get(MERGED_COUNT_ENV)
    if raw is None:
        return DEFAULT_MERGED_COUNT
    return (raw or "").strip().lower() not in ("0", "false", "no", "off")


def semantic_wait_budget() -> float:
    """语义 query 编码的等待预算（秒）。非法值一律当默认，绝不因为 env 写错就 500。"""
    raw = os.environ.get(SEMANTIC_WAIT_ENV)
    if raw is None:
        return DEFAULT_SEMANTIC_WAIT_SEC
    try:
        sec = float(str(raw).strip()) / 1000.0
    except (TypeError, ValueError):
        return DEFAULT_SEMANTIC_WAIT_SEC
    return sec if sec >= 0 else DEFAULT_SEMANTIC_WAIT_SEC


def resolved_embed_model() -> str:
    """本次语义召回**实际**在用的模型名。空串 = 不知道在哪个语义空间里比。

    `shot_embeddings` 的 PK 是 `(shot_id, kind, model)`，同一 shot 可以挂多种模型的向量；
    拿空串当过滤条件等于「所有模型都算」，而不同模型的向量不在同一语义空间，距离没有意义。

    正本是 `embedding.resolved_model()`（卡 t_203d84b1：设置里显式 model > provider 缺省，
    **永不返回空串**）。这里做一层 `getattr` 兜底：`panel/search.py` 与 `panel/embedding.py`
    由两张卡并行改，检索侧不该因为「那个函数还没落」就整条 ImportError/AttributeError。
    老版本 embedding 没有它时退回设置里的 model —— 空串时宁可不做语义，也不混算。
    """
    fn = getattr(embedding, "resolved_model", None)
    if callable(fn):
        try:
            return str(fn() or "").strip()
        except Exception as exc:  # noqa: BLE001 - 解析失败 ⇒ 不做语义，而不是 500
            logger.warning("解析 embedding 模型名失败：%s", exc)
            return ""
    try:
        return str((embedding.read_settings().get("model") or "")).strip()
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------- #
# 语义 query 向量的**有界等待**（卡 t_496e9e00 缺陷 A/C）
# --------------------------------------------------------------------------- #
#: 单飞通道：同一时刻同一个 q 只有一个编码在飞。
#: 为什么必须单飞：模型加载要 ~8s，一次页面刷新会并发打 2–3 条检索（分面 / items 分片），
#: 没有单飞就会同时起多个加载；兜底的一次性子进程路径更是每次起一个 1.9GB 模型。
_SEM_LOCK = threading.Lock()
_SEM_INFLIGHT: dict[str, "concurrent.futures.Future[list[float]]"] = {}
_SEM_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="sem-qvec")


def _forget_inflight(text: str, fut: "concurrent.futures.Future[list[float]]") -> None:
    """编码结束后把自己从单飞表里摘掉（在 worker 线程里跑，别持锁做重活）。"""
    with _SEM_LOCK:
        if _SEM_INFLIGHT.get(text) is fut:
            _SEM_INFLIGHT.pop(text, None)


def reset_semantic_inflight() -> None:
    """清单飞表（测试用；也用于「设置里换了模型」之后让旧 q 重新编码）。"""
    with _SEM_LOCK:
        _SEM_INFLIGHT.clear()


def query_vector_bounded(text: str, budget: float | None = None
                         ) -> tuple[list[float] | None, str, str]:
    """在预算内取 query 向量。返回 `(向量, 状态, 人话原因)`。

    状态见 `SEMANTIC_STATE_*`。**三种状态都必须能被调用方区分**，这是本卡的核心：
    旧代码把「编码失败」和「候选为空」都吞成一句 `except Exception: pass`，
    用户看到 0 条结果却没有任何提示（缺陷 C）。

    超时**不是失败**：编码线程继续跑完，向量落进 `embedding` 的 TTL 缓存，
    下一次查询命中即 0ms —— 所以 `warming` 会自愈，`error` 不会。
    """
    budget = semantic_wait_budget() if budget is None else max(0.0, float(budget))
    created = False
    with _SEM_LOCK:
        fut = _SEM_INFLIGHT.get(text)
        if fut is None:
            fut = _SEM_POOL.submit(embedding.embed_query, text)
            _SEM_INFLIGHT[text] = fut
            created = True
    if created:
        # 回调必须**在锁外**注册：future 若已就绪，`add_done_callback` 会当场在本线程执行，
        # 而 `_forget_inflight` 要拿同一把非重入锁 —— 持锁注册就是自锁。
        fut.add_done_callback(lambda f, t=text: _forget_inflight(t, f))
    try:
        vec = fut.result(timeout=budget)
    except concurrent.futures.TimeoutError:
        return None, SEMANTIC_STATE_WARMING, (
            f"语义模型正在加载（首次查询要加载约 2GB 模型，已等 {budget:.1f}s），"
            "本次结果按关键词返回；加载完成后自动恢复语义召回")
    except Exception as exc:  # noqa: BLE001 - 失败要**报**出去，不许吞
        return None, SEMANTIC_STATE_ERROR, (
            f"query 向量算不出来（{type(exc).__name__}: {exc}），已回退关键词")
    if not vec:
        return None, SEMANTIC_STATE_ERROR, "query 向量为空，已回退关键词"
    if len(vec) != embedding.DIMS:
        return None, SEMANTIC_STATE_ERROR, (
            f"query 向量 {len(vec)} 维 ≠ 库内 {embedding.DIMS} 维，已回退关键词")
    return vec, SEMANTIC_STATE_OK, ""

#: n-gram 函数名（schema/031）。查询侧只认这两个名字，改函数要换版本号重建索引。
NGRAM_TSV_FN = "insp_ngram_tsv"
NGRAM_QUERY_FN = "insp_ngram_query"

#: 同义词表名（schema/030）。表不存在（未迁移 / 已回滚）时检索退化成纯字面匹配。
SYNONYM_TABLE = "search_synonyms"

#: 同义词命中的打分倍率（表里 weight 列缺省值）。固定 0.85，不做成可调参数：
#: 连续权重最后会变成没人调得动的玄学。作用只有一个 —— 精确命中（2.0）排在
#: 纯同义词命中（1.7）之前，召回完全不受影响。
SYNONYM_WEIGHT = 0.85

# --------------------------------------------------------------------------- #
# 预过滤的「候选集闸门」（卡 t_254c6a82）
#
# 031 那批预埋把慢档定位清楚了，但也暴露了一个反直觉的事实：**预过滤对大命中词是净亏损**。
# `GIN 位图 → Bitmap Heap Scan` 要为每个候选行随机回表并**重算** `insp_ngram_tsv()`
# （表达式索引的 recheck 语义就是重算表达式），而纯 `strpos` 走并行顺序扫描，
# 整张 325 MB 的 heap 扫完只要 50–100 ms。实测（`var/evidence/t_254c6a82/`）：
#
# | 词 | ngram 候选集 | 带预过滤 count | 纯 strpos count |
# |---|---|---|---|
# | 人 | 41,051 | 1779 ms | **62.8 ms** |
# | 天 | 17,151 | 779.7 ms | **57.4 ms** |
# | 角色 | 14,416 | 360.9 ms | **84.7 ms** |
# | 建筑 | 9,127 | 434.8 ms | **51.2 ms** |
# | 城市 | 7,807 | 314.6 ms | **67.6 ms** |
# | 夜景 | 5,306 | 197.0 ms | **83.3 ms** |
# | 大海 | 1,702 | **27.0 ms** | 76.7 ms |
# | 雨 | 1,254 | **65.0 ms** | 101.5 ms |
# | 地铁 | 447 | **13.1 ms** | 51.8 ms |
# | 赛博朋克 | 38 | **6.9 ms** | 49.3 ms |
# | 无此词xyz | 0 | **6.2 ms** | 93.3 ms |
#
# 分界就在 **候选集 ≈ 2,500 行**： Below 它，一次位图比整表扫便宜；Above 它，
# 「随机回表 + 逐行重算 tsvector」比顺序扫全表还贵 —— 于是「建筑 435 ms」这种税。
#
# 所以这里不拿词长当启发式（1 字照样能炸：`人` = 41,051 候选 → 1779 ms），
# 而是**有界地数一次候选集**：`limit 2501` 让位图扫描早停，实测 0.4–9 ms。
# 数出来 >阈值就丢掉预过滤 —— **丢的是 planner 的提示，不是判定**：
# 预过滤是 strpos 的超集（`(strpos AND ngram) ≡ strpos`），去掉它结果集逐行不变。
# 反过来「丢 strpos 只留 ngram」是**改变结果集**的，实测漂移最高 +11540%
# （`夜景城市` 10 → 1,164），本卡明确不做，理由与数字见
# `var/evidence/t_254c6a82/PLAN.md` 与 tests/test_search_slowpath_t_254c6a82.py。
# --------------------------------------------------------------------------- #

#: 候选集闸门：超过这个行数就不再用 n-gram 位图当预过滤。
PREFILTER_CANDIDATE_MAX = 2500
#: 探针只需要知道「有没有超过闸门」，所以数到 +1 就停（早停 = 便宜）。
PREFILTER_PROBE_ROWS = PREFILTER_CANDIDATE_MAX + 1

#: `INSP_SEARCH_PF_PROBE=0` → 永不探针，永远带预过滤（= 卡 t_18406740 上线后的行为）。
PF_PROBE_ENV = "INSP_SEARCH_PF_PROBE"
DEFAULT_PF_PROBE = True

#: 候选集大小的进程内缓存（TTL 秒）。为什么敢缓存：缓存的**只有「要不要预过滤」这个
#: 计划提示**，与结果集无关；表一直在被 tagger 写，TTL 到期自然重测。
#: 实测候选集随入库量漂移很慢（千级 → 万级要几天），10 分钟的陈旧度最多让一个词
#: 多走一遍位图，代价是几十毫秒，不是错。
PF_PROBE_TTL_SEC = 600.0
PF_PROBE_CACHE_MAX = 4096
_PF_PROBE_CACHE: dict[str, tuple[float, int]] = {}


def pf_probe_enabled() -> bool:
    """候选集闸门是否生效（非法值一律当默认，绝不因为 env 写错就 500）。"""
    raw = (os.environ.get(PF_PROBE_ENV) or "").strip().lower()
    if not raw:
        return DEFAULT_PF_PROBE
    return raw not in ("0", "false", "no", "off")


def _ngram_candidate_count(tsquery: str) -> int | None:
    """有界地数一次 n-gram 候选集（数到 `PREFILTER_PROBE_ROWS` 就停）。`None` = 数不了。

    探针对着 **`shots` 基表**数，不是 `v_shots_searchable`：视图会 JOIN assets 排除
    rejected/duplicate，那是个额外的哈希连接，会把「便宜的选择器」搞贵。
    基表候选 ≥ 视图候选，所以这个数是**保守的**（只会更倾向丢掉预过滤，而丢掉预过滤
    不会错，只会慢一点点 —— 慢的上界就是全表并行扫的 ~100 ms）。
    """
    key = tsquery
    now = time.monotonic()
    cached = _PF_PROBE_CACHE.get(key)
    if cached is not None and now - cached[0] < PF_PROBE_TTL_SEC:
        return cached[1]
    try:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(f"select count(*) as n from (select 1 as one from shots"
                        f" where {NGRAM_TSV_FN}({TEXT_COLUMN}) @@ %(q)s::tsquery"
                        " limit %(cap)s) t",
                        {"q": key, "cap": PREFILTER_PROBE_ROWS})
            n = int(cur.fetchone()["n"])
            conn.commit()
    except Exception:  # noqa: BLE001 - 数不了就当没这个信息，保留预过滤（= 原行为）
        return None
    if len(_PF_PROBE_CACHE) >= PF_PROBE_CACHE_MAX:
        _PF_PROBE_CACHE.clear()
    _PF_PROBE_CACHE[key] = (now, n)
    return n


def _prefilter_worth_it(tsquery: str) -> bool:
    """这条词的预过滤划不划算。探针失败/关掉时返回 `True`（保持既有行为，不引入新变量）。

    ⚠ 这里**故意不裸奔**：闸门只是一个计划提示，它出的任何错都不该把检索打成 500。
    所以 `_ngram_candidate_count` 内部已经吞掉连接异常，这里再兜一层「意外 ⇒ 当没这个信息」。
    """
    if not pf_probe_enabled():
        return True
    try:
        n = _ngram_candidate_count(tsquery)
    except Exception:  # noqa: BLE001 - 闸门挂了不许带崩检索
        return True
    if n is None:
        return True
    return n <= PREFILTER_CANDIDATE_MAX


def reset_pf_probe_cache() -> None:
    """清候选集缓存（测试与运维手动重测用）。"""
    _PF_PROBE_CACHE.clear()


def pf_probe_cache() -> dict[str, tuple[float, int]]:
    """当前缓存的候选集读数（只读视图，给测试与排查看「这次到底探针数到了什么」）。"""
    return dict(_PF_PROBE_CACHE)



def search_engine() -> str:
    """当前引擎档（非法值一律当默认，绝不因为 env 写错就 500）。"""
    raw = os.environ.get(SEARCH_ENGINE_ENV, "")
    value = (raw or "").strip().lower()
    return value if value in SEARCH_ENGINES else DEFAULT_SEARCH_ENGINE


def synonyms_enabled() -> bool:
    """同义词展开是否开启（`0/false/no/off` 关，其余开）。"""
    raw = os.environ.get(SEARCH_SYNONYMS_ENV)
    if raw is None:
        return DEFAULT_SEARCH_SYNONYMS
    return (raw or "").strip().lower() not in ("0", "false", "no", "off")


#: 词表 kind → 镜头级 tags 里的字段名
#:
#: `usability` 的口径：`shots.tags` 里同时存在 `usability`（代码裁决后的最终值，
#: `shot_attrs.judge_usability()` 写的，schema/008）与 `usability_llm`（模型原始提议，
#: 只做审计）。实测覆盖 `usability` 156,125 镜 / `usability_llm` 156,191 镜，差 66 行
#: （0.04%）；但那 66 行里带的是 `text-heavy` / `transition` 两个**不在词表**的值，
#: 等值匹配永远命中不了，所以**有效受控覆盖反而是 `usability` 更高** —— 选它。
#: 同理 `place` / `action` / `mood_primary` 都只有这一个键，没有二义。
CONTROLLED_TAG_KEYS: dict[str, str] = {
    "subject_class": "subject_class",
    "subject_subclass": "subject_subclass",
    "media_type": "media_type",
    "shot_scale": "shot_scale",
    "camera": "camera",
    "category": "category",
    "rhythm": "rhythm",
    # 2026-10-28（t_499193b9）补接线：这四个维度在库里一直有值（15.6 万镜），
    # 只是没进映射表 → 敲「干净可用 / 室内 / 走 / 平静」受控贡献恒 0，只剩文本碰运气。
    "usability": "usability",
    "place": "place",
    "action": "action",
    "mood_primary": "mood_primary",
}

#: 受控值落到**哪个列**上读。列名以 `f_` 开头的是 schema/021 / 029 的 STORED 生成列
#: （窄列、不 detoast）；`motion_band` 本来就是普通列。
#:
#: 这张表就是「检索 WHERE 里不许出现 `tags->>` 逐行取值」的落点（卡 t_e2ab3c1b → t_135cd9d1）。
#: 词表 **11 个 kind 现在全部落到窄列**：`category` / `rhythm` / `place` / `action`
#: 曾因没有生成列而回退 `tags->>`，让 count 从 ~77 ms 涨到 342–490 ms
#: （逐行 detoast 5.5 KB 行宽）。schema/029 补齐 4 个 STORED 生成列后，
#: 8 个慢档词实测 P50 全部 < 200 ms（证据见 var/evidence/t_135cd9d1/）。
#:
#: 下面这个校验是**物理闸门**：以后再加 kind 却忘了配套迁移时，模块一 import
#: 就抛错（而不是悄悄把 3.5 倍的延迟带回生产）。
def _narrow_only(kind: str, expr: str) -> str:
    """受控列必须是窄列（生成列或普通列）；回退 jsonb 取值一律拒绝。"""
    if "tags->>" in expr or "tags ->" in expr:
        raise RuntimeError(
            f"CONTROLLED_COLUMNS[{kind!r}] 回退到 jsonb 取值（{expr!r}）："
            "受控维度必须走窄列，加新 kind 请同批提 schema 迁移建 STORED 生成列"
            "（参考 schema/029），否则 count 会从 ~77 ms 退化到 350+ ms。"
        )
    return expr


#: 列表达式（**不含别名前缀**，`_controlled_clause()` 会拼上 `v.` / `s.`）。
CONTROLLED_COLUMNS: dict[str, str] = {
    kind: _narrow_only(kind, expr)
    for kind, expr in {
        "subject_class": "f_subject_class",
        "subject_subclass": "f_subject_subclass",
        "media_type": "f_media_type",
        "shot_scale": "f_shot_scale",
        "camera": "f_camera",
        "usability": "f_usability",
        "mood_primary": "f_mood_primary",
        "motion_band": "motion_band",
        "category": "f_category",
        "rhythm": "f_rhythm",
        "place": "f_place",
        "action": "f_action",
    }.items()
}

#: 这三个维度在资产级也有一份（混发视频里镜头级可覆盖，没有就退到资产级）
_ASSET_LEVEL_KINDS: dict[str, str] = {
    "subject_class": "a2.subject_class",
    "subject_subclass": "a2.subject_subclass",
    "media_type": "a2.media_type",
}

_FROM = "from v_shots_searchable v"

#: 隔离位在**子查询**里的写法。取值正本仍是 `usability.QUARANTINE_STATUSES`：
#: 视图 `v_shots_searchable` 已经物理排除了这三个状态，`_asset_ids()` 里的这一条
#: 是「别让标题/资产级命中绕过视图」的第二道，两处必须同一份取值，否则
#: 以后加一个隔离状态就会只补一处（漏那处的结果就是隔离内容从标题臂漏回来）。
_QUARANTINE_SQL_LIST = ", ".join("'" + s + "'" for s in usability.QUARANTINE_STATUSES)

#: `has_tag` 的口径与 db.SEMANTIC_TAG_KEYS 一致（一处定义，不重复判断）。
#: 读生成列 `f_semantic_tagged` 而不是 `tags ?| keys`：后者要逐行 detoast jsonb
#: （实测 17 万行 ~0.65 s），生成列是布尔窄列。两者同源，drift 由
#: tests/test_panel_facets_perf_t_783b8b87.py 守。
_HAS_ANY_SEMANTIC = "coalesce(v.f_semantic_tagged, false)"


# --------------------------------------------------------------------------- #
# 参数规整
# --------------------------------------------------------------------------- #

def _clean_multi(raw: Any) -> list[str]:
    """`None` / 单个字符串（支持逗号分隔） / 序列 → 去空去重列表。非法元素丢弃。

    与 `db._clean_multi` 同口径，但本模块不依赖它的内部实现（并行会话正在改它）。
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        items: list[Any] = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        items = []
        for item in raw:
            if isinstance(item, str):
                items.extend(item.split(","))
            else:
                items.append(item)
    else:
        items = [raw]
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        value = item.strip()
        if not value or len(value) > db._MULTI_MAX_LEN or "\x00" in value or value in out:
            continue
        out.append(value)
        if len(out) >= db._MULTI_MAX_ITEMS:
            break
    return out


def _clean_seconds(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool) or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def tokens_of(q: Any) -> list[str]:
    """查询串 → 词列表（空白切分，去重保序，超长/超量截断）。

    词间是 **AND**（`地铁 强运镜` = 既要地铁、又要强运镜）。当成一个整串去 ILIKE
    永远零命中，agent 会以为库里没有这类素材（`scripts/lookup.py` 的注释里踩过）。
    """
    if not isinstance(q, str):
        return []
    out: list[str] = []
    for raw in q.split():
        token = raw.strip()
        if not token or len(token) > MAX_TOKEN_LEN or "\x00" in token:
            continue
        if token not in out:
            out.append(token)
        if len(out) >= MAX_TOKENS:
            break
    return out


def normalize_params(**raw: Any) -> dict[str, Any]:
    """任意来源的检索参数 → 规整形状。非法值一律降级为「不过滤」，绝不抛错。"""
    asset_id = raw.get("asset_id")
    if isinstance(asset_id, bool) or not isinstance(asset_id, (int, str)):
        asset_id = None
    else:
        try:
            asset_id = int(asset_id)
        except (TypeError, ValueError):
            asset_id = None

    has_tag = raw.get("has_tag")
    if isinstance(has_tag, str):
        has_tag = has_tag.strip().lower()
    has_tag = has_tag if has_tag in ("yes", "no") else None

    sort = raw.get("sort")
    sort = sort.strip().lower() if isinstance(sort, str) else ""
    if sort not in SORT_OPTIONS:
        sort = "relevance"

    limit = raw.get("limit")
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = SEARCH_LIMIT_DEFAULT
    if limit <= 0:
        limit = SEARCH_LIMIT_DEFAULT
    limit = min(limit, SEARCH_LIMIT_MAX)

    offset = raw.get("offset")
    try:
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        offset = 0

    fuzzy = raw.get("fuzzy")
    fuzzy = fuzzy in (True, 1, "1", "true", "yes", "on")

    return {
        "q": (raw.get("q") or "").strip() if isinstance(raw.get("q"), str) else "",
        "tokens": tokens_of(raw.get("q")),
        "subject_class": _clean_multi(raw.get("subject_class")),
        "subject_subclass": _clean_multi(raw.get("subject_subclass")),
        "media_type": _clean_multi(raw.get("media_type")),
        "shot_scale": _clean_multi(raw.get("shot_scale")),
        "camera": _clean_multi(raw.get("camera")),
        "motion_band": _clean_multi(raw.get("motion_band")),
        "dur_min": _clean_seconds(raw.get("dur_min")),
        "dur_max": _clean_seconds(raw.get("dur_max")),
        "has_tag": has_tag,
        "asset_id": asset_id,
        "sort": sort,
        "limit": limit,
        "offset": offset,
        "fuzzy": fuzzy,
        "cursor": raw.get("cursor") if isinstance(raw.get("cursor"), str) else None,
        # 素材面闸门（卡 t_3bdcc58c / t_fd79a057）：默认 OFF = 看全库（不滤口播）。
        # 与 `db.normalize_filters` 用同一个 `usability.normalize_toggle`，所以「面板默认」
        # 与「API 默认」是同一份代码决定的，不会一处开一处关。要看过滤后的素材 =
        # 显式 `usable_only=1`（可分享、可复现）。
        usability.PARAM_USABLE: usability.normalize_toggle(raw.get(usability.PARAM_USABLE)),
        # 检索模式偏好：keyword / semantic / hybrid（缺省跟随系统或全能 RRF）
        "search_mode": (
            str(raw.get("search_mode") or raw.get("mode") or "").strip().lower()
            if (raw.get("search_mode") or raw.get("mode")) in ("keyword", "semantic", "hybrid")
            else None
        ),
        # 要不要把「库级两个计数」一起算出来（见 `count_shelf()`）。默认 False：
        # `/api/search` 的 <200ms 门禁（卡 t_254c6a82 的单扫描优化）不能因为
        # 一个可选字段被默认牺牲掉。
        "with_shelf": raw.get("with_shelf") in (True, 1, "1", "true", "yes", "on"),
    }


def is_empty(f: dict[str, Any]) -> bool:
    """一个筛选条件都没有 —— 拒绝这种查询（否则就是全库导出接口）。"""
    return not any((
        f["tokens"], f["subject_class"], f["subject_subclass"], f["media_type"],
        f["shot_scale"], f["camera"], f["motion_band"], f["has_tag"] is not None,
        f["asset_id"] is not None, f["dur_min"] is not None, f["dur_max"] is not None,
    ))


# --------------------------------------------------------------------------- #
# 词表 → 受控字段
# --------------------------------------------------------------------------- #

def _reverse_labels(labels: dict[tuple[str, str], str]) -> dict[str, list[tuple[str, str]]]:
    """`{(kind, value): label_zh}` → `{中文名或value: [(kind, value), ...]}`。

    双向都能查：敲「特写」走中文名，敲 `close` 走 value。同名冲突（如 subject_class
    与 category 都有「空镜」类）时保留全部，查询侧 OR 起来——宁可多召回也不要漏。
    """
    out: dict[str, list[tuple[str, str]]] = {}
    for (kind, value), label in labels.items():
        if kind not in CONTROLLED_TAG_KEYS:
            continue
        for key in {label, value}:
            if not key:
                continue
            pairs = out.setdefault(key, [])
            if (kind, value) not in pairs:
                pairs.append((kind, value))
    # 运动档的中文名不在 taxonomies 里（它是代码算的实测档，不是词表值）
    for value, label in db.MOTION_BAND_LABELS.items():
        for key in {label, value}:
            pairs = out.setdefault(key, [])
            if ("motion_band", value) not in pairs:
                pairs.append(("motion_band", value))
    return out


def _labels_or_empty() -> dict[str, list[tuple[str, str]]]:
    try:
        return _reverse_labels(db.taxonomy_labels())
    except Exception:  # noqa: BLE001 - 词表读不到就只做文本匹配，不拖垮检索
        return {}


# --------------------------------------------------------------------------- #
# 同义词 / 概念层（schema/030）
# --------------------------------------------------------------------------- #

def _synonym_rows() -> list[dict[str, Any]]:
    """读同义词表（**每次都读，不做进程内缓存**）。

    为什么不缓存：表是纯配置，用户/运维随时可能加一个词对。缓存会让「改完不生效」
    变成一个需要重启才能解释的悬案。表只有几十行 + 一条部分索引，单次 ~0.3 ms，
    每次检索多读一次的代价远小于「改了没生效」的代价。
    """
    try:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(f"select term, concept, expand_as_query, weight, kind"
                        f" from {SYNONYM_TABLE} where enabled order by concept, term")
            rows = [dict(r) for r in cur.fetchall()]
            conn.commit()
        return rows
    except Exception:  # noqa: BLE001 - 表不存在（未迁移/已回滚）→ 退化成纯字面匹配
        return []


#: 只有这两类 kind 参与组内 OR。`hypernym`（上位词）一旦进 OR 会「组爆炸」
#: （「雨」→「天气」→ 十几万行），`typo` 应该走模糊档而不是同义展开。
EXPANDABLE_KINDS = ("synonym", "abbreviation")

#: 零宽字符：复制粘贴来的词经常带，肉眼看不见但会让 term 永远匹配不上。
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)


def normalize_term(value: Any) -> str:
    """词条归一：去零宽 + NFKC（全角→半角）+ 折叠空白。

    **只用于「查同义词表」这一步**，不用于 `strpos` 的参数：归一化过的词去匹配原文
    会改变召回（全角「ＡＩ」和半角「AI」在文本里是不同的字节串），那就不是「零漂移」了。
    """
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value.translate(_ZERO_WIDTH))
    return " ".join(text.split())


def build_synonym_groups(rows: list[dict[str, Any]]) -> dict[str, tuple[tuple[str, float], ...]]:
    """表行 → `{归一化 term: ((term, weight), …)}`（纯函数，单测直接喂假数据）。

    展开规则（`expand_as_query` 的全部语义都在这里）：

    * `expand_as_query = true`  —— 本词被查询时展开到整个概念（组内 OR）；
    * `expand_as_query = false` —— 本词被查询时**不展开**，只有它自己。

    单向就是这么表达的（单向是「词」的属性，不是「词对」的属性）：

        运镜=true, 摇镜/推镜/镜头运动=false
            敲「运镜」→ 运镜 | 摇镜 | 推镜 | 镜头运动   （泛词正向展开）
            敲「摇镜」→ 摇镜                            （具体词不反向带上泛词）

    组内按 `(-weight, term)` 排序，且**原词恒 1.0**：`case` 短路时先撞原词命中
    （2.0），再撞同义词命中（0.85 × 2.0 = 1.7）—— 精确命中永远排在纯同义词命中之前。
    排序稳定 ⇒ 同一份数据两次查询拼出来的 SQL 逐字节相同（可缓存、可比对）。
    """
    by_concept: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        term = normalize_term(row.get("term"))
        concept = str(row.get("concept") or "").strip()
        if not term or not concept:
            continue
        kind = str(row.get("kind") or "synonym").strip().lower()
        if kind not in EXPANDABLE_KINDS:
            continue
        try:
            weight = float(row.get("weight") or SYNONYM_WEIGHT)
        except (TypeError, ValueError):
            weight = SYNONYM_WEIGHT
        if not (0 < weight <= 1):
            weight = SYNONYM_WEIGHT
        expand = row.get("expand_as_query")
        by_concept.setdefault(concept, []).append({
            "term": term,
            "weight": weight,
            "expand": True if expand is None else bool(expand),
        })

    groups: dict[str, tuple[tuple[str, float], ...]] = {}
    for members in by_concept.values():
        for member in members:
            # 原词恒 1.0；同义词用各自 weight。不展开的词只留自己。
            group: dict[str, float] = {member["term"]: 1.0}
            if member["expand"]:
                for other in members:
                    group.setdefault(other["term"], other["weight"])
            groups[member["term"]] = tuple(
                sorted(group.items(), key=lambda kv: (-kv[1], kv[0])))
    return groups


def _synonym_groups() -> dict[str, tuple[tuple[str, float], ...]]:
    """当前生效的展开表（开关关掉时恒为空 → 纯字面匹配）。"""
    if not synonyms_enabled():
        return {}
    return build_synonym_groups(_synonym_rows())


#: tsquery 只取决于 token 文本（纯函数结果），可以安全缓存；
#: 同义词表的内容不在缓存里（见 `_synonym_rows()` 的注释），改表立刻生效。
_NGRAM_TSQUERY_CACHE: dict[tuple[str, ...], str] = {}
_NGRAM_TSQUERY_CACHE_MAX = 4096


def _ngram_tsquery(terms: tuple[str, ...]) -> str | None:
    """一组词 → OR 起来的 tsquery 文本；`None` = 不能做预过滤（调用方必须跳过）。

    **任何一个词拿不到 gram 就必须整体放弃预过滤**，不能只丢掉那一个：
    预过滤是和「整组 strpos 的 OR」做 AND 的，少一个词的约束就会把「只命中那个词」
    的行筛掉 —— 那是假阴性（漏召回），比慢严重得多。
    """
    key = tuple(terms)
    cached = _NGRAM_TSQUERY_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(f"select {NGRAM_QUERY_FN}(t.term)::text as q"
                        " from unnest(%(terms)s::text[]) as t(term)",
                        {"terms": list(key)})
            rows = cur.fetchall()
            conn.commit()
    except Exception:  # noqa: BLE001 - 函数不存在（031 未应用）→ 退化成纯 strpos
        return None
    if len(rows) != len(key):
        return None
    parts: list[str] = []
    for row in rows:
        query = str(row["q"] or "").strip()
        if not query:
            return None
        # 每个词的 tsquery 单独括起来：`|` 与 `&` 的优先级在 tsquery 里是 & 更高，
        # 括号是显式的，不靠优先级记忆（`a & b | c` 才是 (a&b)|c，但别赌）。
        parts.append(f"({query})")
    out = " | ".join(parts)
    if len(_NGRAM_TSQUERY_CACHE) >= _NGRAM_TSQUERY_CACHE_MAX:
        _NGRAM_TSQUERY_CACHE.clear()
    _NGRAM_TSQUERY_CACHE[key] = out
    return out



# --------------------------------------------------------------------------- #
# WHERE / 打分
# --------------------------------------------------------------------------- #

def _needs_lower(token: str) -> bool:
    """token 里是否含**有大小写**的字符（中文/数字/标点都没有）。

    只影响「列要不要 lower()」，不影响「词要不要 lower()」—— 词一律 lower。
    """
    return not (token == token.lower() == token.upper())


def _substr(expr: str, param: str, token: str | None = None) -> str:
    """子串命中：`strpos(lower(expr), lower(token)) > 0`。

    等价于 `expr ILIKE '%token%'`，但**不需要转义通配符**：搜索框里输入 `100%`
    不会变成「匹配一切」，`a_b` 也不会匹配 `axb`。

    **词里没有任何有大小写的字符时，列不套 `lower()`**（卡 t_e2ab3c1b 实测）：
    `lower()` 要在 191 B 的文本列上逐行跑，`q=雨` 的 count 178 ms → **99 ms**、
    `q=强运镜` 取页 173 ms → **108 ms**。正确性：词里没有可大小写折叠的字符，
    列被 lower 与否不会改变「这个子串在不在」—— 所以两种写法对这类词**恒等价**
    （CJK 检索的绝大多数情形）。词里带字母（`rain` / `Rain` / `Д`）时仍两边都 lower，
    保持大小写不敏感。
    """
    if token is not None and not _needs_lower(token):
        return f"strpos(coalesce({expr}, ''), %({param})s) > 0"
    return f"strpos(lower(coalesce({expr}, '')), lower(%({param})s)) > 0"


def _text_hit(param: str, token: str, alias: str = "v") -> str:
    """镜头级文本命中 —— 唯一文本源是 `f_search_text`（见 `TEXT_COLUMN`）。"""
    return _substr(f"{alias}.{TEXT_COLUMN}", param, token)


def _title_hit(params: str | list[str], alias: str = "v") -> str:
    """标题命中 —— 用 InitPlan 而不是逐行 `strpos(a.title, …)`。

    标题在 `assets`（778 行）上，而筛选主体是 `shots`（17 万行）。写成
    `strpos(v.title, …)` 时 PostgreSQL 只能把它放进 **Join Filter**，等于对 17 万行
    逐行取一次 title（实测把 count 从 100 ms 拖到 433 ms）。
    改成「先把命中标题的 asset_id 收成一个数组（只算 778 行），再对 shots 做
    `= any(array)`」，判断成本降到一次哈希/数组包含。

    同义簇传一组词：**一次** InitPlan 里做 OR，而不是每个词各起一个子查询
    （雨簇 7 词 = 7 次扫 assets，白花 6 次）。
    """
    names = [params] if isinstance(params, str) else list(params)
    cond = " or ".join(
        f"strpos(lower(coalesce(a2.title, '')), lower(%({p})s)) > 0" for p in names)
    return _asset_ids(cond, alias)


def _asset_ids(cond: str, alias: str = "v") -> str:
    """`{alias}.asset_id = any(array(select … from assets where …))`。

    这是让整个 WHERE 只引用 `shots` 的关键：一旦条件里出现 `assets.xxx`，PostgreSQL
    就没法把条件下推进 `shots` 的顺序扫描，只能留成 Join Filter（实测 10 万行上
    从 63 ms 变成 166 ms）。资产只有 778 行，先算成一个 id 数组，成本可以忽略。

    `cond` **必须整体加括号**：同义簇的标题条件是 `A or B or C`，不加括号会变成
    `quality_status not in (…) and A or B or C` —— `and` 优先级高于 `or`，
    于是 rejected/duplicate 的素材能靠 B/C 混进来（`test_excludes_rejected_and_duplicate`
    会红）。单术语时代这个 bug 藏着，簇展开后必现。
    """
    return (f"{alias}.asset_id = any(array(select a2.id from assets a2 "
            f"where a2.quality_status not in ({_QUARANTINE_SQL_LIST}) "
            f"and ({cond})))")


def _controlled_clause(kind: str, param: str, alias: str = "v") -> str:
    """受控值命中：镜头级窄列等值，或资产级列等值（走 `_asset_ids` 的 InitPlan）。

    列来源见 `CONTROLLED_COLUMNS`：11 个 kind 全部读窄列（生成列或 motion_band），
    不存在任何 `tags->>` 回退（schema/029 补齐了最后 4 个）。
    """
    shot_side = f"{alias}.{CONTROLLED_COLUMNS[kind]} = %({param})s"
    asset_col = _ASSET_LEVEL_KINDS.get(kind)
    if not asset_col:
        return f"({shot_side})"
    return f"({shot_side} or {_asset_ids(f'{asset_col} = %({param})s', alias)})"


def _tag_any(expr: str, values: list[str], param: str) -> str:
    """受控字段多选：命中任一值，或（含 `__untagged__` 时）该字段为空。"""
    parts = []
    real = [v for v in values if v != db.UNTAGGED]
    if real:
        parts.append(f"{expr} = any(%({param})s::text[])")
    if db.UNTAGGED in values:
        parts.append(f"{expr} is null")
    return "(" + " or ".join(parts) + ")"


def _tokens(f: dict[str, Any]) -> list[str]:
    """兼容两种入参：检索层的规整结果（有 `tokens`）与面板的 `normalize_filters`
    结果（只有 `q`）。面板那边不重复实现切词 —— 切词规则也只有这一份。"""
    tokens = f.get("tokens")
    if isinstance(tokens, list):
        return tokens
    return tokens_of(f.get("q"))


def _token_parts(f: dict[str, Any], alias: str = "v") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """每个词的片段：同义展开后的文本命中 / 预过滤 / 标题命中 / 受控值命中。

    一个词只查一次词表、只生成一次 SQL 片段，`q_where()`（召回）与 `_score_sql()`
    （排序）共用同一份 —— 这是「面板与 API 语义合一」的物理保证：
    两边的关键词子句由同一个函数拼出来，不可能漂。

    ## 同义展开（schema/030）

    逐 token 展开，**已被「词表别名 / 受控值」解析掉的 token 不再展开**：
    `特写` 已经落到 `shot_scale=close` 上，再按同义词簇展开会把同一批行按两种口径
    重复计入（而且簇里其它成员会把 total 拉成和「特写」本身不等的数）。

    ## 预过滤（schema/031）

    `engine == 'ngram'` 时给文本分支加 `insp_ngram_tsv(f_search_text) @@ tsquery`。
    它只缩候选集、不改语义：外面仍套着 `strpos()` 的 OR，最终判定与打分都在
    `f_search_text` 上做。函数/索引不在（031 未应用或已回滚）时 `_ngram_tsquery()`
    返回 None，这里就自动退化成纯 strpos —— 不报错、不漏召回，只是慢一点。
    """
    parts: list[dict[str, Any]] = []
    params: dict[str, Any] = {}
    tokens = _tokens(f)
    if not tokens:
        return parts, params
    labels = _labels_or_empty()
    groups = _synonym_groups()
    engine = search_engine()
    for i, token in enumerate(tokens):
        param = f"t{i}"
        params[param] = token
        controlled: list[str] = []
        for j, (kind, value) in enumerate(labels.get(token, [])):
            if kind not in CONTROLLED_COLUMNS:
                continue
            pname = f"c{i}_{j}"
            params[pname] = value
            controlled.append(_controlled_clause(kind, pname, alias))

        # 词表优先：解析到受控字段的词不再展开（见上面的 docstring）。
        # 原词**永远排在第一个、权重恒 1.0**（raw token 不做归一化，保证 strpos 零漂移）；
        # 同义词按表里的 weight 跟在后面，`case` 短路时精确命中先拿到 2.0。
        key = normalize_term(token)
        group = () if controlled else groups.get(key, ())
        terms: list[dict[str, Any]] = [{"term": token, "weight": 1.0}]
        for term, weight in group:
            if normalize_term(term) == key:
                continue
            terms.append({"term": term, "weight": weight})

        text_terms: list[dict[str, Any]] = []
        for k, item in enumerate(terms):
            pname = f"s{i}_{k}"
            params[pname] = item["term"]
            text_terms.append({
                "param": pname,
                "term": item["term"],
                "weight": item["weight"],
                "sql": _text_hit(pname, item["term"], alias),
            })

        prefilter = None
        # 受控词（已被词表别名解析到等值字段）**不加**预过滤 —— 实测数据说话：
        #   强运镜 117,456：ngram 98.8 ms（Bitmap）vs strpos 45.3 ms（Parallel）
        #   特写    31,110：ngram 136.3 ms          vs strpos 52.2 ms
        #   游戏    20,505：ngram 82.2 ms           vs strpos 65.5 ms
        #   室内    56,801：ngram 85.1 ms           vs strpos 54.1 ms
        # 原因：受控词的结果集由那条**等值臂**主导（强运镜 117,456 全是 motion_band=strong），
        # 文本臂只是附加项；给 BitmapOr 再加一条 GIN 臂，会把 68% 命中率的结果集
        # 拖成随机 I/O 的 Bitmap Heap Scan，比并行顺序扫描还慢。
        # 反过来，纯文本词（雨簇 / 地铁 强运镜 / 零命中词）预过滤收益巨大：
        #   雨 55.9 vs 101.5 ms、地铁 强运镜 16.2 vs 51.3 ms、无此词xyz 1.5 vs 90.3 ms。
        if engine == "ngram" and not controlled:
            tsquery = _ngram_tsquery(tuple(t["term"] for t in text_terms))
            # 候选集闸门（卡 t_254c6a82）：候选集大到盖不过「并行全表扫 strpos」时，
            # 这条预过滤就**不加**。丢掉它不改变结果集 —— 预过滤是 strpos 的超集，
            # `(strpos AND ngram) ≡ strpos`；改变的只有执行计划。
            if tsquery and _prefilter_worth_it(tsquery):
                pname = f"nq{i}"
                params[pname] = tsquery
                prefilter = f"{NGRAM_TSV_FN}({alias}.{TEXT_COLUMN}) @@ %({pname})s::tsquery"

        parts.append({
            "param": param,
            "token": token,
            "terms": text_terms,
            "text": "(" + " or ".join(t["sql"] for t in text_terms) + ")",
            "prefilter": prefilter,
            "title": _title_hit([t["param"] for t in text_terms], alias),
            "controlled": controlled,
        })
    return parts, params


def _clauses_from_parts(parts: list[dict[str, Any]], fuzzy: bool,
                        alias: str = "v") -> list[str]:
    """每词一条 OR 子句（词间 AND）。OR 内**按成本从低到高**排：
    受控值等值 → 标题 InitPlan（数组包含）→ 文本 strpos（唯一必须逐行算的）。
    实测 `q=强运镜`（11.7 万镜命中受控值）count 168 ms → 112 ms。

    文本分支里 `strpos` 写在**前**、n-gram 预过滤写在**后**，两个作用：
      1. 走顺序扫描时 strpos 先短路，不会逐行构建 tsvector
         （实测 `insp_ngram_tsv()` 230 µs/行 ⇒ 全表 40 s，那才是真正的坑）；
      2. 走位图时计划照样用得上索引 —— 索引可用性看的是「表达式匹配」，
         与它在 AND 里排第几无关。
    """
    clauses: list[str] = []
    for p in parts:
        ors = list(p["controlled"])
        ors.append(p["title"])
        text = p["text"]
        if p.get("prefilter"):
            text = f"({text} and {p['prefilter']})"
        ors.append(text)
        if fuzzy:
            # 模糊档：只对**资产标题**额外接受 pg_trgm 的 `%`（778 行，走索引）。
            # 不再对 tags 字段做 `%`：那要逐行 detoast 5.5 KB 行宽，实测 1.87 s，
            # 且库里 `shots` 上根本没有 trgm GIN 索引（`scripts/build_search_indexes.py`
            # 从未在线上跑过），所谓「走索引」一直是空话。
            ors.append(_asset_ids(f"a2.title %% %({p['param']})s", alias))
        clauses.append("(" + " or ".join(ors) + ")")
    return clauses


def q_where(f: dict[str, Any], alias: str = "v") -> tuple[list[str], dict[str, Any]]:
    """关键词召回子句 + 绑定参数。**关键词语义的唯一实现**。

    `/api/search`（本模块）与面板 `/shots/<view>?q=`（`db._where()` 调这里）都用它，
    所以「同词同 total」不是靠对拍，而是结构上只有一个来源。
    `alias` 让同一份 SQL 同时适配检索层的视图别名 `v` 与面板的 `s`。
    """
    parts, params = _token_parts(f, alias)
    return _clauses_from_parts(parts, bool(f.get("fuzzy")), alias), params


def q_score(f: dict[str, Any], alias: str = "v") -> str:
    """相关度表达式（对外）。面板 `/shots/<view>?q=` 的排序也调它，
    所以面板与 `/api/search` 的**排序**与召回都出自同一份实现。"""
    parts, _params = _token_parts(f, alias)
    return _score_sql(f, parts, alias)


def _score_sql(f: dict[str, Any], parts: list[dict[str, Any]], alias: str = "v") -> str:
    """相关度表达式（`score` 别名）。无关键词时恒为 0.0。

    **为什么用 `case` 而不是 `greatest`**：`greatest(a,b,c)` 会把每个分支都算一遍，
    而 `case when … then …` 短路 —— 命中高档就不再算低档。实测 10 万行上
    `greatest` 版打分 202 ms，`case` 版约 1/3（见 README §15.5）。
    **档位**：镜头级文本 2.0 > 受控值 1.5 > 兜底 1.0 > 标题 0.8（标题只做召回，
    见 `TITLE_WEIGHT`）。档距最小 0.5，衰减上限 0.4，所以衰减不会跨档。
    **为什么没有 word_similarity**：它单独就要 370 ms/10 万行（实测），换来的只是
    同档内的小数排序；相关度用「命中的最重档」这一档就够解释，也够稳定。
    """
    if not parts:
        return "0.0::double precision"
    per_token: list[str] = []
    for p in parts:
        # 同义簇：每个成员一条 `when`，按权重降序（组内已排序）→ 短路先撞高分档。
        # weight=1.0 时乘出来还是 2.0，与展开前逐字节相同（默认数据零行为变化）。
        branches = [
            f"when {t['sql']} then {round(TEXT_WEIGHT * t['weight'], 6)}::double precision"
            for t in p["terms"]
        ]
        if p["controlled"]:
            branches.append("when (" + " or ".join(p["controlled"]) + ") then "
                            f"{CONTROLLED_WEIGHT}::double precision")
        branches.append(f"when {p['title']} then {TITLE_WEIGHT}::double precision")
        per_token.append("(case " + " ".join(branches)
                         + f" else {FUZZY_WEIGHT}::double precision end)")
    total = "(" + " + ".join(per_token) + ")"
    # 素材内序号衰减：float8（`0.01` 不写 cast 会退化成 numeric，实测慢 10–15%）
    return (f"({total} - least(coalesce({alias}.idx, 0), {DECAY_MAX_IDX})"
            f"::double precision * {DECAY_PER_IDX}::double precision)")


def _build_parts(f: dict[str, Any]) -> tuple[list[str], dict[str, Any], str, list[dict[str, Any]]]:
    """→ (where 子句列表, 绑定参数, score 表达式, 逐词片段)。

    第 4 项 `parts` 是给路由用的：拼成子句字符串之后，「这条查询有没有受控等值臂 /
    有没有位图候选集约束」就看不出来了，而那两条恰好决定「单扫描带 total」划不划算
    （卡 t_254c6a82，见 `_merged_usable()`）。
    """
    params: dict[str, Any] = {
        "semantic_keys": list(db.SEMANTIC_TAG_KEYS),
    }
    clauses: list[str] = []

    # ---- 关键词：词间 AND（子句由 `_clauses_from_parts` 生成，与面板同一份）
    parts: list[dict[str, Any]] = []
    if f["tokens"]:
        parts, qparams = _token_parts(f, "v")
        params.update(qparams)
        clauses.extend(_clauses_from_parts(parts, f["fuzzy"], "v"))

    # ---- 结构化过滤：同维 OR、跨维 AND
    # 维度列一律读生成列（`f_*`）：这几条原来读 `v.tags->>'x'`，逐行 detoast
    # 5.5 KB 行宽；生成列是窄列，语义相同（同一份 tags 的投影）。
    for key, expr in (
        ("subject_class", "v.f_subject_class"),
        ("subject_subclass", "v.f_subject_subclass"),
        ("media_type", "v.f_media_type"),
    ):
        if f[key]:
            asset_col = _ASSET_LEVEL_KINDS[key]
            real = [v for v in f[key] if v != db.UNTAGGED]
            dim_parts = []
            if real:
                # 资产级同样走 InitPlan 数组，保持整个 WHERE 只引用 shots
                dim_parts.append(f"({expr} = any(%({key})s::text[])"
                                 f" or {_asset_ids(f'{asset_col} = any(%({key})s::text[])')})")
            if db.UNTAGGED in f[key]:
                dim_parts.append(f"({expr} is null and not "
                                 f"{_asset_ids(f'{asset_col} is not null')})")
            params[key] = real
            clauses.append("(" + " or ".join(dim_parts) + ")")
    if f["shot_scale"]:
        params["shot_scale"] = [v for v in f["shot_scale"] if v != db.UNTAGGED]
        clauses.append(_tag_any("v.f_shot_scale", f["shot_scale"], "shot_scale"))
    if f["camera"]:
        params["camera"] = [v for v in f["camera"] if v != db.UNTAGGED]
        clauses.append(_tag_any("v.f_camera", f["camera"], "camera"))
    if f["motion_band"]:
        params["motion_band"] = [v for v in f["motion_band"] if v != db.UNTAGGED]
        clauses.append(_tag_any("v.motion_band", f["motion_band"], "motion_band"))
    if f["dur_min"] is not None:
        params["dur_min"] = f["dur_min"]
        clauses.append("v.dur_sec >= %(dur_min)s::double precision")
    if f["dur_max"] is not None:
        params["dur_max"] = f["dur_max"]
        clauses.append("v.dur_sec <= %(dur_max)s::double precision")
    if f["has_tag"] is not None:
        clauses.append(_HAS_ANY_SEMANTIC if f["has_tag"] == "yes" else f"not {_HAS_ANY_SEMANTIC}")
    if f["asset_id"] is not None:
        params["asset_id"] = f["asset_id"]
        clauses.append("v.asset_id = %(asset_id)s::bigint")

    # ---- 「可用素材」闸门（卡 t_3bdcc58c）：与面板 `db._where()` 同一个函数产出
    # 谓词正本在 `panel/usability.py::gate_clause()`，这里只是把它拼进检索层的 WHERE。
    # 视图 `v_shots_searchable` 已经物理排除了隔离位（rejected/duplicate/pending_review），
    # 所以检索层不需要再拼一遍隔离子句 —— 那是「只有一处定义」的另一半。
    # 闸门默认 OFF（卡 t_fd79a057）：不带参数时 agent 与面板看到同一个「全库」数据集。
    if f.get(usability.PARAM_USABLE, usability.gate_default_on()):
        clauses.append(usability.gate_clause("v"))

    return clauses, params, _score_sql(f, parts), parts


def _build(f: dict[str, Any]) -> tuple[list[str], dict[str, Any], str]:
    """→ (where 子句列表, 绑定参数, score 表达式)。count 与 list 共用同一份，保证 total 对得上。

    这是对外形状（`db.py` / `scripts/lookup.py` / 测试都在按三元组用它）；
    需要 `parts` 的内部调用方走 `_build_parts()`。
    """
    clauses, params, score_sql, _parts = _build_parts(f)
    return clauses, params, score_sql


def _order_sql(f: dict[str, Any], score_sql: str) -> str:
    """ORDER BY。tiebreak 一律 `shot_id asc`：shot_id 唯一 ⇒ 全序 ⇒ keyset 分页不会漏/重。"""
    sort = f["sort"]
    if sort == "relevance" and not f["tokens"]:
        # 相关度全 0 时「相关度排序」等于随机；退化成最新入库更有用（并在文档里写明）
        sort = "newest"
    expr, desc, _cast = SORT_KEYS[sort]
    expr = score_sql if expr == "score" else expr
    return f"order by {expr} {'desc' if desc else 'asc'}, v.shot_id asc"


def _effective_sort(f: dict[str, Any]) -> str:
    if f["sort"] == "relevance" and not f["tokens"]:
        return "newest"
    return f["sort"]


# --------------------------------------------------------------------------- #
# keyset 游标
# --------------------------------------------------------------------------- #

def encode_cursor(sort: str, key: Any, shot_id: int, *,
                  path: str | None = None, consumed: int | None = None) -> str:
    """把 (排序键, shot_id) 编成不透明游标。客户端不该解析它。

    `path` / `consumed` 是**续页契约**（卡 t_b2ec86ca 第二根因）：
      * `path` —— 这一页是哪条检索路径产出的（`keyword` / `rrf`）。两条路径的排序键
        不在同一个取值空间（keyword 的 `score` 是关键词分 2.0/1.5…，RRF 的 `ord_score`
        是 0.0x 的融合分），**sort 名字相同但键不可互换**。旧游标只写 sort，于是
        「第 1 页在模型 warming 时走 keyword、第 2 页模型就绪后走 RRF」这种翻转会
        让 `ord_score < 2.0` 对所有行成立 ⇒ 第 2 页 == 第 1 页（实测 overlap=[1028]，
        全量跑里被前置语义用例预热模型后才复现 —— 这就是「只在全量红」的机制）。
      * `consumed` —— 截至本页**已发给客户端的行数**（`offset + count`）。路径不可复现
        时用它退 offset 续页，而不是退回 0（退回 0 就是整页重叠）。
    """
    if hasattr(key, "isoformat"):
        key = key.isoformat()
    elif isinstance(key, (int, float)) and not isinstance(key, bool):
        key = float(key)
    else:
        key = str(key) if key is not None else None
    payload: dict[str, Any] = {"s": sort, "k": key, "i": int(shot_id)}
    if path:
        payload["p"] = str(path)
    if consumed is not None:
        payload["n"] = max(0, int(consumed))
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


#: 游标里记录的检索路径取值（见 `encode_cursor` 的 `path`）。
CURSOR_PATH_KEYWORD = "keyword"
CURSOR_PATH_RRF = "rrf"


def decode_cursor_meta(raw: str | None, sort: str) -> dict[str, Any] | None:
    """解析游标，返回 `{key, shot_id, path, consumed}`；解不出来 → `None`。

    与 `decode_cursor()` 的区别只在于**多带回两个续页契约字段**，校验一字未放宽：
    形状不对 / sort 不匹配 / 键为空，仍然一律 `None`。
    """
    if not raw:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
        if not isinstance(data, dict):
            return None
        if data.get("s") != sort or data.get("k") is None:
            return None
        path = data.get("p")
        path = path if path in (CURSOR_PATH_KEYWORD, CURSOR_PATH_RRF) else None
        consumed = data.get("n")
        try:
            consumed = max(0, int(consumed)) if consumed is not None else None
        except (TypeError, ValueError):
            consumed = None
        return {"key": data["k"], "shot_id": int(data["i"]),
                "path": path, "consumed": consumed}
    except (ValueError, TypeError, KeyError, binascii.Error, UnicodeDecodeError):
        return None


def decode_cursor(raw: str | None, sort: str) -> tuple[Any, int] | None:
    """解析游标。形状不对 / 排序不匹配 / 键为空 → `None`（调用方退回 offset，不报错）。"""
    meta = decode_cursor_meta(raw, sort)
    if not meta:
        return None
    return meta["key"], meta["shot_id"]


def _cursor_clause(f: dict[str, Any], score_sql: str,
                   params: dict[str, Any],
                   stats_out: dict[str, Any] | None = None) -> str | None:
    """带游标时追加 keyset 条件。**解码失败不许静默**（卡 t_b2ec86ca）。

    解码用的 sort 与 `encode_cursor` 写入时同源（都取 `_effective_sort(f)`）；
    解析不出来时把真因写进 `stats_out["cursor_rejected"]` —— 旧代码在这里
    直接 `return None`，于是「游标失效」在外表现成「第 2 页 == 第 1 页」，
    排查时只能看到「分页重叠」这个二级症状。

    **路径不同就不许续页**（第二根因，硬约束）：游标里记着产出它的路径。本函数走的是
    关键词路径，若游标是 RRF 页产出的，两边的键不在同一取值空间（`ord_score≈0.0x` vs
    `score=2.0`）。这种情形**不可能用 keyset 正确续页**：
      * 拿 `ord_score` 去比关键词分 ⇒ 条件恒真 ⇒ 整页重复（实测 overlap=[1028]）；
      * 拿「已消费行数」退 offset ⇒ 换了排序后窗口里仍会撞（实测 2/5）。
    而「结果集已经换了」这件事本身也不该被伪装成正常翻页。所以这里返回 `false`：
    **本页 0 行**，同时写 `cursor_rejected` 说明「检索路径变了，请从第一页重新检索」。
    宁可给一个明确的空页 + 信号，也不给一页可能重复的数据。
    """
    if not f.get("cursor"):
        # 没有游标 = 第一页，不是「失效」：不许报 cursor_rejected（否则信号变噪音）
        return None
    effective_sort = _effective_sort(f)
    meta = decode_cursor_meta(f["cursor"], effective_sort)
    if not meta:
        if stats_out is not None:
            stats_out["cursor_rejected"] = (
                f"游标解析失败或排序不匹配（期望 sort={effective_sort}），"
                "已退回 offset 分页；这不是正常翻页路径")
        return None
    if meta["path"] not in (None, CURSOR_PATH_KEYWORD):
        # 游标来自另一条检索路径（RRF）的排序键，不可比、也不可复现 ⇒ 停止续页。
        if stats_out is not None:
            stats_out["cursor_rejected"] = (
                f"游标产自另一条检索路径（path={meta['path']}，本页走 keyword），"
                "排序键不可比，本次不续页 —— 请从第一页重新检索")
            stats_out["cursor_path_mismatch"] = True
        return "false"
    key, shot_id = meta["key"], meta["shot_id"]
    expr, desc, cast = SORT_KEYS[effective_sort]
    expr = score_sql if expr == "score" else expr
    params["ck"] = key
    params["ci"] = shot_id
    cmp = "<" if desc else ">"
    return (f"({expr} {cmp} %(ck)s::{cast}"
            f" or ({expr} = %(ck)s::{cast} and v.shot_id > %(ci)s::bigint))")


# --------------------------------------------------------------------------- #
# 对外接口
# --------------------------------------------------------------------------- #

_SELECT = """
select v.shot_id,
       v.asset_id,
       v.idx,
       v.start_sec,
       v.end_sec,
       v.dur_sec,
       v.motion_band,
       v.motion_value,
       v.tags->>'camera'           as camera,
       v.tags->>'shot_scale'       as shot_scale,
       v.tags->>'frame'            as frame_desc,
       v.tags->>'subject'          as subject,
       v.tags->>'mood'             as mood,
       v.tags->>'color_tone'       as color_tone,
       v.tags->>'onscreen_text'    as onscreen_text,
       v.tags->>'description'      as description,
       v.tags->>'rhythm'           as rhythm,
       v.tags->>'rhythm_note'      as rhythm_note,
       v.tags->>'subject_class'    as subject_class,
       v.tags->>'subject_subclass' as subject_subclass,
       v.tags->>'media_type'       as media_type,
       v.title,
       v.bvid,
       v.asset_subject_class,
       v.asset_subject_subclass,
       v.asset_media_type,
       v.quality_status,
       v.local_path,
       v.ingested_at,
       ({score}) as score
"""


def _cap_active(f: dict[str, Any]) -> bool:
    """同素材每页上限是否生效。

    只在「按相关度 + 有关键词 + 没指定 asset_id + 第一页」时生效：
      * 其它排序（时长/运动量/最新）本来就该按那个维度全序展示，不该被截断；
      * 指定 `asset_id` 时用户就是在看这一条素材，截断是错的；
      * `offset > 0` 时**不截断**：截断会让「第 N 页 = 第 (N-1)*limit 行起」这个
        offset 契约失真（一页少几行，下一页就重叠）。深翻页请用 `cursor`
        （keyset 游标从最后一**发出**的行续，天然没有这个问题，见 `search_page`）。
    """
    return (bool(f["tokens"]) and _effective_sort(f) == "relevance"
            and f["asset_id"] is None and not f["cursor"] and f["offset"] == 0)


def _page_sql(f: dict[str, Any], *, with_total: bool = False, built: tuple | None = None,
              stats_out: dict[str, Any] | None = None
              ) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """拼「一次扫描取一页」的 SQL。`search_shots()` 与合并路径共用这一份实现。

    `built` = 调用方已经算好的 `_build_parts()` 结果。`search_page()` 一次拼装后
    两条路径共用它 —— 同一次检索里把同义词表读三遍是可测量的浪费（单次 ≈ 10 ms）。

    ## 为什么是两段式（`with hits as materialized (…)`）

    `_SELECT` 要取 13 个 `tags->>'x'` 做卡片展示，每个都要 detoast 5.5 KB 的行。
    如果宽行直接参与排序，PostgreSQL 必须为**每一条候选**（「强运镜」= 11.7 万条）
    物化这 13 个字段 → 实测 2.8–3.1 s。所以先只按窄列（`f_search_text` / `f_*` /
    `motion_band` / `idx`）算出「这一页是哪 60 个 shot_id + 排序键」，再回表取 60 行宽数据
    （60 次主键 index scan ≈ 5 ms）。实测「强运镜」取页 5.7 s → **0.11 s**。

    `materialized` 是必须的：不加的话优化器会把 CTE 拉平，宽行又回到排序里。

    ## `with_total=True`：窗口函数顺带把「共 N 条」也数出来（卡 t_254c6a82）

    `count(*) over ()` 在 `order by … limit` **之前**求值 ⇒ 它是整个结果集的规模
    （含 `offset` 跳过的行），不是这一页的行数。于是 total 与本页同一份 WHERE、
    **同一次扫描、同一个事务**：
      * 少一遍扫描：`建筑` count 432 ms + list 443 ms 的两趟 → 一趟；
      * 「共 N 条」与页内容不会再因为 tagger 在两次查询之间写库而对不上。
    实测与 `count_search()` 逐词相等（15 词全等，见 `var/evidence/t_254c6a82/`），
    并由 `tests/test_search_slowpath_t_254c6a82.py` 钉住。
    """
    clauses, params, score_sql, parts = built if built is not None else _build_parts(f)
    clauses = list(clauses)          # 游标子句要往里追加，不许污染调用方的列表
    params = dict(params)
    sort = _effective_sort(f)
    expr, desc, _cast = SORT_KEYS[sort]
    key_sql = score_sql if expr == "score" else expr
    direction = "desc" if desc else "asc"

    cursor_sql = _cursor_clause(f, score_sql, params, stats_out)
    if cursor_sql:
        clauses.append(cursor_sql)
    where = ("where " + " and ".join(clauses)) if clauses else ""

    cap = _cap_active(f)
    # 上限过滤会丢掉一些行，所以多读几倍；不启用上限时正好读一页。
    params["scan"] = f["limit"] * PER_ASSET_SCAN_FACTOR if cap else f["limit"]
    # 游标跨路径（键不可比）时 `_cursor_clause` 会把「已消费行数」放进
    # `_consumed_offset`：这时从那里续页，绝不退回 0（退回 0 = 整页重叠，卡 t_b2ec86ca）。
    params["offset"] = params.pop("_consumed_offset", f["offset"])
    if stats_out is not None:
        # 本页**实际**用的 offset：`search_page` 用它算「已消费行数」写进下一枚游标。
        stats_out["effective_offset"] = int(params["offset"])
    params["cap"] = MAX_PER_ASSET_PER_PAGE
    params["limit_rows"] = f["limit"]

    inner = ", count(*) over () as total" if with_total else ""
    carry = ", total" if with_total else ""
    sel = _SELECT.format(score=score_sql).rstrip("\n")
    if "match_kind" in (f.get("_extra_cols") or ()):
        sel += ",\n       h.match_kind as match_kind"
    sel += ",\n       h.total as total" if with_total else ""

    if cap:
        extra_select = ", 'keyword'::text as match_kind" if "match_kind" in (f.get("_extra_cols") or ()) else ""
        hits = (f"with hits as materialized (select v.shot_id, v.asset_id, ({key_sql}) as k{inner}{extra_select} "
                f"{_FROM} {where} order by k {direction}, v.shot_id asc "
                "limit %(scan)s offset %(offset)s), "
                f"ranked as (select shot_id, k{carry}{extra_select} from ("
                f"select shot_id, k{carry}{extra_select}, row_number() over ("
                "partition by asset_id order by k desc, shot_id asc) as rn from hits"
                ") t where rn <= %(cap)s)")
        tail = "limit %(limit_rows)s"
        sql = (f"{hits} {sel}\n from ranked h "
               "join v_shots_searchable v on v.shot_id = h.shot_id "
               f"order by h.k {direction}, h.shot_id asc {tail}")
    else:
        extra_select = ", 'keyword'::text as match_kind" if "match_kind" in (f.get("_extra_cols") or ()) else ""
        hits = (f"with hits as materialized (select v.shot_id, ({key_sql}) as k{inner}{extra_select} "
                f"{_FROM} {where} order by k {direction}, v.shot_id asc "
                "limit %(scan)s offset %(offset)s)")
        tail = ""
        sql = (f"{hits} {sel}\n from hits h "
               "join v_shots_searchable v on v.shot_id = h.shot_id "
               f"order by h.k {direction}, h.shot_id asc {tail}")
    return sql, params, parts


def _rows(sql: str, params: dict[str, Any], *,
          settings: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """跑一条只读取页 SQL。读完立刻 commit（本连接是 default_transaction_read_only=on，
    commit 是空操作，但能把「idle in transaction」这个坑从结构上关掉——被它咬过一次）。

    `settings` 是**本次事务内的 USERSET 参数**（`set_config(..., is_local=true)`）：
    语义检索要给 HNSW 传 `hnsw.iterative_scan = relaxed_order`（见 `_SEM_SETTINGS`）。
    用 `set_config` 而不是拼 `SET LOCAL <name> = <value>`：名字/值都走参数化，且事务结束
    自动失效，不会泄给同一连接上的下一条查询（连接不复用，但别靠这个前提）。

    **老 pgvector 上不许把检索带崩**：`hnsw.iterative_scan` 是 pgvector 0.8 才有的参数，
    在更老的库上 `set_config` 会抛 `unrecognized configuration parameter`。这里逐条 try：
    设不上就回滚掉这条 SET 继续跑主查询 —— 退回「不传参」的旧行为，而不是让整条语义召回
    变成 error。宁可少一层加固，不许检索 500。
    """
    with db.connect() as conn, conn.cursor() as cur:
        for name, value in (settings or {}).items():
            try:
                cur.execute("SELECT set_config(%s, %s, true)", (name, value))
            except Exception as exc:  # noqa: BLE001 - 参数不存在 ⇒ 跳过这条加固
                logger.warning("检索参数 %s 设不上（%s），按默认行为继续", name, exc)
                conn.rollback()
        cur.execute(sql, params)
        rows = cur.fetchall()
        conn.commit()
    return [dict(r) for r in rows]


def _scalar_count(sql: str, params: dict[str, Any]) -> int:
    """跑一条 `select count(*)` 并取标量。"""
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        conn.commit()
    return int(row["n"] or 0)


def search_shots(**raw: Any) -> list[dict[str, Any]]:
    """检索镜头。返回行的键名与 `/api/shots` 的 `shot_json()` 对齐，并多一个 `score`。"""
    f = normalize_params(**raw)
    sql, params, _parts = _page_sql(f)
    return _rows(sql, params)


def _count_sql(f: dict[str, Any], built: tuple | None = None
               ) -> tuple[str, dict[str, Any]]:
    """`select count(*)` 的 SQL。**不带 cursor**：`total` 是整个结果集的规模，
    不是「翻页后还剩多少」—— 带上游标会让第 2 页的 total 比第 1 页小（实测 39536 → 39531），
    面板上的「共 N 个结果」就会随着滚动一直变。
    """
    g = dict(f)
    g["cursor"] = None
    clauses, params, _score, _parts = built if built is not None else _build_parts(g)
    where = ("where " + " and ".join(clauses)) if clauses else ""
    return f"select count(*) as n {_FROM} {where}", dict(params)


def count_search(**raw: Any) -> int:
    """命中总数（面板「共 N 个结果」）。与 `search_shots` 共用 `_build`，口径不会漂。"""
    return _scalar_count(*_count_sql(normalize_params(**raw)))


def _shelf_sql(f: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """一条扫描同时数出「可用」与「全库」的 SQL（卡 t_3bdcc58c）。

    形状上的两个要点：

    1. **闸门不进这条的 WHERE**，而是进 `count(*) filter (where …)`。
       闸门在 WHERE 里时，被砍掉的行根本不存在于扫描结果，`filter` 数不出它们 ——
       那就只能扫两遍（一遍 ON、一遍 OFF）才能凑出两个数。
    2. 其余筛选（关键词 / 受控值 / 时长 / asset_id）与 `_count_sql` 完全同源，
       所以 `shelf.all >= shelf.usable >= 本页 total 的实际口径`，页面上三个数
       永远能互相对账（展示端与统计端同一份 SQL）。
    """
    g = dict(f)
    g["cursor"] = None
    g[usability.PARAM_USABLE] = False          # 闸门改由 FILTER 承担
    clauses, params, _score, _parts = _build_parts(g)
    where = ("where " + " and ".join(clauses)) if clauses else ""
    sql = (f"select count(*) as all_n,\n"
           f"       count(*) filter (where {usability.gate_clause('v')}) as usable_n\n"
           f"{_FROM} {where}")
    return sql, dict(params)


def count_shelf(**raw: Any) -> dict[str, Any]:
    """「可用 X / 全库 Y」两个计数（同一次扫描），外加当前闸门档位。

    与 `db.facets()` 的 shelf 分支同一条谓词、同一个 `usability.gate_clause()`；
    两条路径只是为了让「面板首屏」与「agent 直连」都不必为对方的形状付额外一次扫描。
    """
    f = normalize_params(**raw)
    sql, params = _shelf_sql(f)
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone() or {}
        conn.commit()
    all_n = int(row.get("all_n") or 0)
    usable_n = int(row.get("usable_n") or 0)
    on = bool(f[usability.PARAM_USABLE])
    return {
        "usable": usable_n,
        "all": all_n,
        # 当前档位下检索真正用的总数：ON 时可等于可用数，OFF 时等于全库数。
        "effective": usable_n if on else all_n,
        usability.PARAM_USABLE: on,
        "usable_only_env_default": usability.gate_default_on(),
    }


# --------------------------------------------------------------------------- #
# 「无主体纯黑空镜」降权（卡 t_6ede0705 缺陷 2）
# --------------------------------------------------------------------------- #
#: 语义召回里对**无主体纯黑空镜**降权的幅度。为什么是常数惩罚而不是过滤：
#:   * 过滤会把这类镜头从库里「删掉」——「黑场转场」类查询就再也搜不到它们；
#:   * 惩罚只是排序上的先验：「同等语义距离下，有内容的镜头优先」。
#:
#: 幅度怎么定的（实测，`var/evidence/t_6ede0705/probe_blank.log`，生产库 17.7 万条）：
#:   `q=低沉的悲伤氛围` 的候选集里空镜距离 0.439~0.521，有内容行 0.439~0.530 —— 二者
#:   在同一「并列带」里交织，空镜挤进 top-20 的 11 席。惩罚 0.06 时 top-20 剩 1 条空镜，
#:   0.08 起为 0；而 0.20 对其它 4 条验收查询的 top-20 一条不动（那些查询的候选集里
#:   空镜本来就排在 20 名之外）。取 **0.10**：够把并列带里的空镜压到有内容行之后，
#:   又不至于压过任何真实距离差（`1 - dist` 的相邻差普遍 > 0.1 的查询不受影响）。
SEMANTIC_BLANK_PENALTY = 0.10

#: 「无主体纯黑空镜」的**主体取值**（数据派生，不是查询词）。库内 549 条命中，
#: 其中 513 条描述自述「全黑/无光/没有任何可见」。字卡类主体（字幕/章节标题/Logo…）
#: **不在**表内：它们在黑底上有可见文字，是内容，不许当空镜压下去。
BLANK_SCREEN_SUBJECTS: tuple[str, ...] = (
    "无", "黑屏", "黑场", "黑色背景", "黑暗", "纯黑画面",
)

#: 描述里「没有可见内容」的自述（与主体词表**同时**成立才算空镜）。
BLANK_SCREEN_DESC_RE = r"(全黑|纯黑|黑场|黑屏|没有任何可见)"

#: 主色取值：纯黑系（同样与主体词表同时成立）。
BLANK_SCREEN_COLOR_TONES: tuple[str, ...] = ("纯黑", "黑色", "黑")

#: 「查询本身就在要空镜/转场素材」的词表 —— 命中即**豁免**降权（不是过滤、不是硬编码某条查询）。
#: 依据：降权的前提是「无主体黑场对这条查询没有信息量」，而 `黑场转场 / 纯黑背景 / 空镜`
#: 这类查询要的正是空镜本身。实测（`var/evidence/t_6ede0705/probe_quality.log`）：
#: `q=纯黑背景` 的 top-20 里 19/20 是空镜 —— 无豁免时惩罚会把它们全部压到 20 名之外，
#: 也就是「想找黑场素材的人反而搜不到黑场」。词表只放**多字名词**（不含单字「黑」）：
#: 「黑夜街道 / 阴暗氛围」这类内容查询不许被误豁免。
BLANK_QUERY_TERMS: tuple[str, ...] = (
    "黑场", "黑屏", "黑底", "黑幕", "黑背景", "黑画面", "纯黑", "全黑",
    "暗场", "空镜", "转场", "过渡",
)


def query_wants_blank_screen(q: str) -> bool:
    """这条查询是不是在**点名**要空镜/转场素材（决定要不要对空镜降权）。"""
    text = (q or "").strip().lower()
    return any(term in text for term in BLANK_QUERY_TERMS)


def blank_screen_sql(alias: str = "v") -> str:
    """「无主体纯黑空镜」的 SQL 布尔表达式（**只用于排序标记，不进任何 WHERE**）。

    两条腿（缺一不可，否则误伤）：

    1. 主体是「无 / 黑屏 / 黑场 / 黑色背景 / 黑暗 / 纯黑画面」—— 黑底上的**字卡**
       （字幕、章节标题、Logo）主体名是那些字，不会命中；
    2. 描述或主色自述「全黑 / 无光 / 没有任何可见 / 纯黑」—— 保证判的是**画面全黑**，
       而不是「主体名为『黑暗』但画面里有人」这类边缘情况（库内 549 条主体命中、
       513 条同时满足第 2 条）。

    写成函数而不是两处手抄：本表达式只在这一处定义，`kw_hits` 与 `sem_hits` 共用。
    """
    subjects = ", ".join("'" + s.replace("'", "''") + "'" for s in BLANK_SCREEN_SUBJECTS)
    tones = ", ".join("'" + t.replace("'", "''") + "'" for t in BLANK_SCREEN_COLOR_TONES)
    return (
        f"(coalesce({alias}.f_subject, '') IN ({subjects})"
        f" AND (coalesce({alias}.tags->>'description', '') ~ '{BLANK_SCREEN_DESC_RE}'"
        f" OR coalesce({alias}.tags->>'color_tone', '') IN ({tones})))"
    )


def _rrf_cands_and_page(f: dict[str, Any], built: tuple, qvec: list[float], model: str,
                        *, rrf_k: float = 60.0, cand_limit: int = 200,
                        error_out: dict[str, str] | None = None,
                        stats_out: dict[str, Any] | None = None
                        ) -> tuple[list[dict[str, Any]], int | None, str] | None:
    """执行关键词召回 + 向量召回的融合排序。

    返回 (items, total, effective_mode)；若融合条件不满足或执行降级则返回 None。

    两种融合语义（卡 t_af2aa9a1 第 4 项）：

    * `search_mode=hybrid`：**RRF 等权融合**（`1/(k+kw_rank) + 1/(k+sem_rank)`），一字未动。
    * `search_mode=semantic`：**按语义距离主导排序**。语义行全部排在关键词补充召回之前，
      语义行之间按 `1 - dist` 排（dist 是 cosine 距离，越小越像）。旧形态是等权 RRF，
      实测 q=猫 时关键词行与语义行 6:4 交替 —— 用户点「语义搜索」，看到一半关键词结果、
      另一半是噪声（extreme-wide 远景），模式名与真实排序完全脱钩。

    语义候选集的**结构化过滤下推**（卡 t_af2aa9a1 第 3 项）：`sem_cands` 原来在**全局**
    top-200 上算距离、之后才 join `v_shots_searchable` 过滤，于是
    `q=猫&shot_scale=close` 的语义通道贡献 0 条（top-200 全是远景，全被 close 筛掉），
    而 `semantic_state` 仍报 ok。现在过滤（含 usability 闸门与可见性）直接进 CTE，
    与关键词路径同一套约束。

    `error_out` 是**出参**（卡 t_496e9e00 缺陷 C）：`None` 返回值原来有两种含义
    ——「候选集为空」与「SQL 抛了异常」，调用方分不清，于是两者都静默回退关键词。
    现在把原因写进 `error_out["reason"]`，调用方据此给用户一句人话。

    `stats_out` 额外带回 `semantic_hits`（本次语义通道**真的**贡献了多少条）与
    `distinct_dists` —— 语义通道 0 条时调用方必须如实报 empty，不许报 ok。
    """
    clauses, params, score_sql, _parts = built
    # 结构化过滤子句：排除纯关键词 token，保留分面/受控/usability_gate
    struct_f = dict(f)
    struct_f["tokens"] = []
    struct_clauses, struct_params, _, _ = _build_parts(struct_f)

    # 语义距离主导排序（仅 search_mode=semantic；hybrid 保持 RRF 等权）
    semantic_primary = (f.get("search_mode") == "semantic")

    all_params = dict(params)
    all_params.update(struct_params)
    all_params["qvec"] = "[" + ",".join(f"{x:.7g}" for x in qvec) + "]"
    all_params["embed_model"] = model
    all_params["rrf_k"] = float(rrf_k)
    all_params["cand_limit"] = int(cand_limit)
    all_params["limit"] = f["limit"]
    all_params["offset"] = f["offset"]
    all_params["semantic_primary"] = bool(semantic_primary)
    # 空镜降权只在「查询没在点名要空镜」时生效（豁免理由见 BLANK_QUERY_TERMS）。
    all_params["blank_penalty"] = (
        0.0 if query_wants_blank_screen(f.get("q") or "") else float(SEMANTIC_BLANK_PENALTY))

    kw_where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    # 结构化过滤在 sem_cands 里是**追加**条件（CTE 自己的 WHERE 已存在 kind/model）
    struct_and = (" AND " + " AND ".join(struct_clauses)) if struct_clauses else ""

    cursor_clause = ""
    cursor_rejected: str | None = None
    page_offset = int(f["offset"])
    if f.get("cursor"):
        # 卡 t_b2ec86ca：解码用的 sort 必须与 `encode_cursor` 写入时**同源**
        # （两者都取 `_effective_sort(f)`）。原来这里硬编码 "relevance"，
        # 而 encode 侧在 `tokens` 为空时把 relevance 降级成 newest ⇒ 解码不匹配 ⇒
        # `decode_cursor` 返回 None ⇒ 静默退回 offset=0 ⇒ 第 2 页 == 第 1 页
        # （表现为「keyset 分页出现重复行」，实测整页 5 条全重复）。
        effective_sort = _effective_sort(f)
        meta = decode_cursor_meta(f["cursor"], effective_sort)
        if meta and meta["path"] not in (None, CURSOR_PATH_RRF):
            # 第二根因（卡 t_b2ec86ca）：游标产自**关键词**路径，键是 `score`
            # （2.0/1.5…），而本页走 RRF，键是 `ord_score`（0.0x）。sort 名字相同
            # 但键不可比：`ord_score < 2.0` 对所有行恒真 ⇒ 第 2 页 == 第 1 页。
            # 实测（生产库，模型预热后 p1 keyword / p2 hybrid）overlap=[1028]。
            # 这种情形按**已消费行数**续页（不是退回 0），并把事实写进信号。
            cursor_rejected = (f"游标产自另一条检索路径（path={meta['path']}，本页走 RRF），"
                               "排序键不可比，已按已消费行数退回 offset 分页")
            if meta["consumed"] is not None:
                page_offset = int(meta["consumed"])
            meta = None
        if meta:
            key, shot_id = meta["key"], meta["shot_id"]
            all_params["ck"] = float(key)
            all_params["ci"] = int(shot_id)
            # 游标比的是**实际排序键** `ord_score`（hybrid 下它等于 rrf_score，语义模式下
            # 它是 1-dist / 关键词补充行的负分）。比 rrf_score 会让第二页把语义行漏掉。
            cursor_clause = ("WHERE (f.ord_score < %(ck)s::double precision"
                             " OR (f.ord_score = %(ck)s::double precision"
                             " AND f.shot_id > %(ci)s::bigint))")
        elif not cursor_rejected:
            # 游标解析不出来时**不许静默退回 offset**（卡 t_b2ec86ca 第 3 条）：
            # 静默退 offset 会把「游标失效」伪装成「分页重叠」，排查时看不见真因。
            # 记一条可观测信号（`stats_out["cursor_rejected"]`），调用方据此自述。
            cursor_rejected = (f"游标解析失败或排序不匹配（期望 sort={effective_sort}），"
                              "已退回 offset 分页；这不是正常翻页路径")
    # 跨路径续页：从游标里的「已消费行数」继续（`page_offset` 默认等于 f["offset"]）
    all_params["offset"] = page_offset
    if stats_out is not None:
        # 本页**实际**用的 offset（跨路径续页时 ≠ f["offset"]）：`search_page` 用它算
        # 「已消费行数」写进下一枚游标。
        stats_out["effective_offset"] = int(page_offset)

    blank_expr = blank_screen_sql("v") if semantic_primary else "false"
    # CTE 段单独存一份：整页查询与「翻到末尾之后」的精确计数共用同一份融合逻辑
    # （`fused` 是对外可返回结果集的**全部**，所以数它 = 数可翻页的行数）。
    cte_sql = f"""
    WITH kw_hits AS (
        SELECT v.shot_id,
               ({score_sql}) AS kw_score,
               row_number() OVER (ORDER BY ({score_sql}) DESC, v.shot_id ASC) AS kw_rank,
               {blank_expr} AS blank_screen
          FROM v_shots_searchable v
         {kw_where}
         ORDER BY ({score_sql}) DESC, v.shot_id ASC
         LIMIT %(cand_limit)s
    ),
    sem_cands AS MATERIALIZED (
        SELECT e.shot_id,
               (e.embedding <=> %(qvec)s::vector) AS dist
          FROM shot_embeddings e
          JOIN v_shots_searchable v ON v.shot_id = e.shot_id
         WHERE e.kind = 'text'
           AND e.model = %(embed_model)s
         {struct_and}
         ORDER BY e.embedding <=> %(qvec)s::vector ASC
         LIMIT %(cand_limit)s
    ),
    sem_hits AS (
        SELECT c.shot_id,
           c.dist,
           {blank_expr} AS blank_screen,
           row_number() OVER (ORDER BY c.dist ASC, c.shot_id ASC) AS sem_rank
      FROM sem_cands c
      -- 空镜标记要在**候选集截断之后**算：放进 sem_cands 的 WHERE 会变成过滤
      -- （候选集被砍 → semantic_hits 跟着变），放进它的投影则会牵连 HNSW 扫描的计划。
      JOIN v_shots_searchable v ON v.shot_id = c.shot_id
    ),
    fused AS (
        SELECT COALESCE(k.shot_id, s.shot_id) AS shot_id,
               COALESCE(1.0 / (%(rrf_k)s + k.kw_rank), 0.0) +
               COALESCE(1.0 / (%(rrf_k)s + s.sem_rank), 0.0) AS rrf_score,
               CASE
                   -- 语义主导：语义行 = 1 - dist ∈ [-1, 1]（dist ∈ [0,2]，越小越像）
                   -- 无主体纯黑空镜再减 `blank_penalty`（卡 t_6ede0705 缺陷 2）：
                   -- 同一并列带里，有内容的镜头优先。查询自己在要空镜/转场素材时
                   -- 这个惩罚为 0（`query_wants_blank_screen()`，见 BLANK_QUERY_TERMS）。
                   WHEN %(semantic_primary)s AND s.shot_id IS NOT NULL
                       THEN 1.0 - LEAST(s.dist, 2.0) -
                            (CASE WHEN coalesce(s.blank_screen, false)
                                  THEN %(blank_penalty)s::double precision
                                  ELSE 0.0 END)
                   -- 关键词补充召回：恒低于任何语义行（(-1.0164, -1.0]），按 kw_rank 递减
                   WHEN %(semantic_primary)s
                       THEN -1.0 - 1.0 / (%(rrf_k)s + k.kw_rank)
                   -- hybrid：等权 RRF（旧行为，一字未动）
                   ELSE COALESCE(1.0 / (%(rrf_k)s + k.kw_rank), 0.0) +
                        COALESCE(1.0 / (%(rrf_k)s + s.sem_rank), 0.0)
               END AS ord_score,
               count(*) OVER () AS rrf_total,
               count(*) FILTER (WHERE s.shot_id IS NOT NULL) OVER () AS sem_hits_total,
               CASE
                   WHEN k.shot_id IS NOT NULL AND s.shot_id IS NOT NULL THEN 'hybrid'
                   WHEN s.shot_id IS NOT NULL THEN 'semantic'
                   ELSE 'keyword'
               END AS match_kind,
               k.kw_score,
               s.dist AS sem_dist,
               k.kw_rank,
               s.sem_rank,
               coalesce(k.blank_screen, s.blank_screen, false) AS blank_screen
          FROM kw_hits k
          FULL OUTER JOIN sem_hits s ON k.shot_id = s.shot_id
    )
    """

    sql = cte_sql + f""",
    paged AS (
        SELECT f.*
          FROM fused f
         {cursor_clause}
         ORDER BY f.ord_score DESC, f.shot_id ASC
         LIMIT %(limit)s OFFSET %(offset)s
    )
    SELECT v.shot_id,
           v.asset_id,
           v.idx,
           v.start_sec,
           v.end_sec,
           v.dur_sec,
           v.motion_band,
           v.motion_value,
           v.tags->>'camera'           AS camera,
           v.tags->>'shot_scale'       AS shot_scale,
           v.tags->>'frame'            AS frame_desc,
           v.tags->>'subject'          AS subject,
           v.tags->>'mood'             AS mood,
           v.tags->>'color_tone'       AS color_tone,
           v.tags->>'onscreen_text'    AS onscreen_text,
           v.tags->>'description'      AS description,
           v.tags->>'rhythm'           AS rhythm,
           v.tags->>'rhythm_note'      AS rhythm_note,
           v.tags->>'subject_class'    AS subject_class,
           v.tags->>'subject_subclass' AS subject_subclass,
           v.tags->>'media_type'       AS media_type,
           v.title,
           v.bvid,
           v.asset_subject_class,
           v.asset_subject_subclass,
           v.asset_media_type,
           v.quality_status,
           v.local_path,
           v.ingested_at,
           p.ord_score                 AS score,
           p.rrf_score                 AS rrf_score,
           p.match_kind,
           p.kw_score,
           p.sem_dist,
           p.kw_rank,
           p.sem_rank,
           p.rrf_total,
           p.sem_hits_total,
           (SELECT count(DISTINCT round(c2.dist::numeric, 6)) FROM sem_cands c2) AS sem_distinct
      FROM paged p
      JOIN v_shots_searchable v ON v.shot_id = p.shot_id
     ORDER BY p.ord_score DESC, p.shot_id ASC;
    """
    try:
        rows = _rows(sql, all_params, settings=_SEM_SETTINGS)
    except Exception as exc:  # noqa: BLE001
        if error_out is not None:
            error_out["reason"] = f"{type(exc).__name__}: {exc}"
        return None

    if not rows and f["offset"] == 0 and not f.get("cursor"):
        # 候选集为空，降级交由普通查询兜底
        if error_out is not None:
            error_out["reason"] = "语义候选集为空（该 q 在向量索引里没有命中）"
            # 与「SQL 炸了」区分开（卡 t_af2aa9a1）：空候选集是**事实**，不是故障。
            # 调用方据此报 semantic_state='empty' + semantic_hits=0，而不是 error。
            error_out["empty"] = "1"
        return None

    total: int | None = int(rows[0]["rrf_total"]) if rows else (0 if not f["offset"] else None)
    # ── 语义模式的 total 口径（卡 t_6ede0705 缺陷 1）──────────────────────────────
    # `semantic_primary` 下对外可返回的结果集**就是 `fused`**（语义候选 ≤ cand_limit
    # 并上关键词补充召回 ≤ cand_limit），所以 `rrf_total` 一字不差地等于「翻页能消费完的
    # 行数」。旧代码在这里无差别地拿 `_count_sql(f, built)` 重数 —— 那是**关键词 WHERE**，
    # 于是纯语义查询（`q=低沉的悲伤氛围`）被数成 0 条、`q=黄昏云海` 被数成 2 条，页头
    # 「0 个结果」与同页 120 张语义卡互相矛盾，`pages = ceil(total/page_size)` 还把分页
    # 压成 1 页（用户翻不到第 2 页）。
    # 现在的分工：
    #   * 语义模式：total = `rrf_total`（候选集内的可返回行数，如实受 cand_limit 约束）；
    #   * keyword / hybrid：饱和时照旧用同一条关键词 WHERE 精确重数（t_fd79a057 的行为，
    #     `q=强运镜` 报 119,354 而不是 200 —— 那条线的结果集确实能扫全库）。
    if total is None and semantic_primary:
        # 翻到末尾之后（offset 超出 fused 行数）：页里没有行就取不到 `count(*) over ()`。
        # 这时**不许**退回搜索引擎的关键词计数（那正是本缺陷），按同一份 CTE 数一次 fused。
        try:
            total = _scalar_count(
                cte_sql + "\n    SELECT count(*) AS n FROM fused f",
                {k: v for k, v in all_params.items()
                 if k not in ("limit", "offset", "ck", "ci")})
        except Exception as exc:  # noqa: BLE001 - 只影响页头数字，不许把检索带崩
            if error_out is not None:
                error_out.setdefault("total_error", f"{type(exc).__name__}: {exc}")
    if total is not None and total >= cand_limit and not semantic_primary:
        try:
            total = _scalar_count(*_count_sql(f, built))
            if stats_out is not None:
                stats_out["candidates_capped"] = True
        except Exception as exc:  # noqa: BLE001 - 精确计数失败只影响展示，不许把检索带崩
            if error_out is not None:
                error_out.setdefault("total_error", f"{type(exc).__name__}: {exc}")
    if stats_out is not None:
        # 自述：这个 total 数的是**什么**。调用方/agent 不许把「语义候选集里的可返回行数」
        # 当成库里的全部（技能规则 22：对外标注必须是实际发生的路径）。
        stats_out["total_scope"] = "semantic_candidates" if semantic_primary else "keyword"
        if cursor_rejected:
            # 游标失效不许静默（卡 t_b2ec86ca 第 3 条）：把真因带出去，别让
            # 「分页重叠」成为唯一可见症状。
            stats_out["cursor_rejected"] = cursor_rejected
    if stats_out is not None and rows:
        # 语义候选集里**不同距离值**的个数（卡 t_496e9e00 缺陷 B 的观测面）：
        # =1 意味着 200 个候选全是并列，排序退化成 shot_id 序 —— 那不是「排序不好」，
        # 是向量本身塌缩（库内 176,450 条文本向量只有 68 个不同值）。
        # 只报数、不设阈值、不改结果：有阈值就要调参，而「恰好只有 1 个距离」是无歧义的。
        stats_out["distinct_dists"] = int(rows[0].get("sem_distinct") or 0)
        # 本次语义通道**真的**贡献了多少条（卡 t_af2aa9a1 第 3 项）：fused 里
        # `sem_rank IS NOT NULL` 的行数。0 = 语义一路被结构化过滤全部筛掉或索引没命中 ——
        # 调用方必须据此把 semantic_state 报成 empty，而不是继续报 ok。
        stats_out["semantic_hits"] = int(rows[0].get("sem_hits_total") or 0)
    for r in rows:
        r.pop("rrf_total", None)
        r.pop("sem_hits_total", None)
        r.pop("sem_distinct", None)

    # 判定模式：如果有 hybrid 或 semantic 则标明
    has_hybrid = any(r.get("match_kind") == "hybrid" for r in rows)
    has_sem = any(r.get("match_kind") == "semantic" for r in rows)
    eff_mode = "hybrid" if has_hybrid else ("semantic" if has_sem else "keyword")
    return rows, total, eff_mode


def _merged_page(f: dict[str, Any], built: tuple,
                 stats_out: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], int | None]:
    """一趟扫描同时取回「这一页」与「共 N 条」。见 `search_page_merged()` 的判据。"""
    if not _merged_usable(f, built[3]):
        return [], None
    sql, params, _parts = _page_sql(f, with_total=True, built=built, stats_out=stats_out)
    rows = _rows(sql, params)
    total: int | None = int(rows[0]["total"]) if rows else (0 if not f["offset"] else None)
    for row in rows:
        row.pop("total", None)
    return rows, total


def search_page_merged(**raw: Any) -> tuple[list[dict[str, Any]], int | None]:
    """**一次扫描**同时拿「这一页」与「共 N 条」（卡 t_254c6a82 的第一项要求）。

    今天的行为是 `count_search()` ∥ `search_shots()` 两条查询各扫一遍：慢档词
    （建筑 432 ms + 443 ms）同一套 strpos recheck 付两次。合并成
    `count(*) over ()` 一趟之后（实测同快照、`limit=24`）：

    | 词 | 两趟（现行） | 单扫描（本函数） |
    |---|---|---|
    | 建筑 | 105.5 ms | **70.2 ms** |
    | 人物 | 135.3 | **95.7** |
    | 城市 | 125.8 | **86.4** |
    | 人物 强运镜 | 128.0 | **88.1** |
    | 雨 | 88.6 | **43.6** |
    | 无此词xyz | 37.5 | **6.6** |

    **什么时候不给合并**（返回 `(items, None)` 让调用方退回两趟）：

    1. **带 cursor** —— 游标页的窗口只数到「还剩多少」，而 `total` 必须是整个结果集；
    2. **受控等值臂主导且没有任何位图候选集约束** —— 这种形状的结果集动辄十万行，
       窗口要在 leader 侧物化全部行再排序。实测 `强运镜`（117,456 行）：
       单扫描 160.6 ms vs 两趟并发 109.5 ms（**+51 ms**）。这种时候「两条腿并发」
       比「少扫一遍」值钱，所以退回 `search_page()` 原来的并发形状；
       而 `特写`(−15.6) / `游戏`(−25.2) / `地铁 强运镜`(−31.1，因为有位图臂约束)
       都在小结果集上，合并更快。
    3. `INSP_SEARCH_MERGED_COUNT=0` —— 整条路径的回退开关。

    `total=None` 只在「页里没有行但可能有行被 offset 跳过」时出现：那种情况下窗口
    一行都没发出来，数不出总数，交给调用方用 `count_search()` 补一次（稀有路径：
    翻到结果末尾之后）。
    """
    f = normalize_params(**raw)
    return _merged_page(f, _build_parts(f))


def _merged_usable(f: dict[str, Any], parts: list[dict[str, Any]]) -> bool:
    """这次查询该不该走单扫描（`search_page_merged()` 的三条否决理由）。"""
    if not merged_count_enabled():
        return False
    if f["cursor"]:
        return False
    if not f["tokens"]:
        # 纯结构化筛选（没有关键词）不合并：本卡的慢档是关键词检索，而筛掉的形状里
        # 「时长 2–8 s」实测 92,067 行 → 单扫描 114.8 ms vs 并发 71.5 ms（+43 ms）。
        # 带关键词的最坏形状要么有候选集闸门兜着，要么就是下面那条受控规则管着。
        return False
    controlled = any(p["controlled"] for p in parts)
    constrained = any(p.get("prefilter") for p in parts)
    if controlled and not constrained:
        # 受控等值臂主导、且没有任何位图候选集约束 ⇒ 结果集可能十万级（强运镜 117,456：
        # 单扫描 160.6 ms vs 并发 109.5 ms）。这种形状「两条腿并发」比「少扫一遍」值钱。
        return False
    return True



def search_page(**raw: Any) -> dict[str, Any]:
    """一次检索 = 一个 total + 一页数据 + 一个 next_cursor。HTTP 层与 CLI 都调这个。

    **默认一趟扫描**：`search_page_merged()` 用 `count(*) over ()` 在同一次扫描里
    既数总数又取本页（卡 t_254c6a82）。它被否掉时（带游标 / 受控等值臂主导的大结果集 /
    `INSP_SEARCH_MERGED_COUNT=0`）退回原来的形状：

    **两条查询并发跑**：count 与取页各要扫一遍 10 万行，串行就是两倍等待
    （实测 游戏 67+155=222 ms，并发后 160 ms）。两者互相独立、都只读，
    并发不改变结果，只是把等待叠起来；连接数也和串行时一样（各一条）。
    """
    started = time.perf_counter()
    f = normalize_params(**raw)
    built = _build_parts(f)          # 一次拼装，两条路径共用（同义词表只读一遍）

    # 尝试 RRF 语义/混合检索
    items: list[dict[str, Any]] = []
    total: int | None = None
    search_mode_res: str = "keyword"
    is_hybrid_or_semantic = False
    # 语义分支的**如实自述**（卡 t_496e9e00 缺陷 C）：这三种状态必须能被调用方与用户区分，
    # 旧代码把它们都压成「回退关键词 + 什么都不说」。
    semantic_attempted = False
    semantic_state: str = SEMANTIC_STATE_OK
    semantic_error: str | None = None
    semantic_distinct: int | None = None
    # 本次语义通道**真的**贡献了多少条（卡 t_af2aa9a1）：0 时不许报 ok。
    semantic_hits: int | None = None
    # `total` 数的是什么口径（卡 t_6ede0705）：语义模式数的是「候选集内可返回行数」，
    # 不是关键词命中数、更不是全库规模。调用方据此写人话，不许混为一谈。
    total_scope: str = "keyword"
    # 游标失效的可观测信号（卡 t_b2ec86ca）：两条路径（RRF / keyword）各自往里写，
    # 最后统一透出到返回值。None = 本次没有游标或游标正常解析。
    cursor_rejected: str | None = None
    kw_stats: dict[str, Any] = {}
    #: RRF 路径的 stats 出参（`_rrf_cands_and_page` 往里写 cursor_rejected 等）。
    #: 提到函数作用域而不是 `if` 分支内部：`_rrf_cands_and_page` 返回 None（空候选集/
    #: SQL 异常）时游标失效信号仍要能带出去，否则「游标被拒」又会变成静默。
    rrf_stats: dict[str, Any] = {}

    req_search_mode = f.get("search_mode")
    allow_semantic = req_search_mode != "keyword"
    # 续页必须**钉死游标产出时那条路径**（卡 t_b2ec86ca 第二根因）。
    # 为什么：keyword 页的排序键是 `score`（2.0/1.5…），RRF 页的排序键是 `ord_score`
    # （0.0x）—— sort 名字都叫 relevance，但键不可比。若第 1 页在模型 warming 时走
    # keyword、第 2 页模型就绪后走 RRF，`ord_score < 2.0` 对所有行恒真 ⇒ 第 2 页 == 第 1 页
    # （实测 overlap=[1028]，全量跑被前置语义用例预热后才复现 —— 这就是 flaky 的真身）。
    # 反过来「按已消费行数退 offset」也不够：换了排序后 offset 窗口里仍会撞（实测 2/5）。
    # 所以游标里记了 path，续页就沿用它 —— 这是**硬约束**，不是概率分支：
    #   * path=keyword ⇒ 强制关键词路径（纯 DB、可复现，无信号噪音）
    #   * path=rrf     ⇒ 见下面的「跨路径停机」分支
    cursor_meta = (decode_cursor_meta(f["cursor"], _effective_sort(f))
                   if f.get("cursor") else None)
    if cursor_meta and cursor_meta["path"] == CURSOR_PATH_KEYWORD:
        allow_semantic = False
    # 反向（path=rrf 但本次跑不成 RRF：语义关掉 / 模型没就绪 / 不是 relevance 排序）：
    # RRF 的键不可复现，换路径续页一定错（实测退 offset 仍撞 2/5）⇒ 明确停机，
    # 返回空页 + cursor_rejected，绝不返回一页可能重复的数据。
    cursor_path_blocked = False
    if cursor_meta and cursor_meta["path"] == CURSOR_PATH_RRF:
        rrf_expected = (allow_semantic and embedding.SEMANTIC_SEARCH_WIRED
                        and f["q"] and _effective_sort(f) == "relevance"
                        and embedding.semantic_enabled())
        if not rrf_expected:
            cursor_path_blocked = True
            cursor_rejected = (
                "游标产自语义/混合检索路径（path=rrf），本次检索路径已变（语义不可用或"
                "排序不同），排序键不可比 —— 本次不续页，请从第一页重新检索")
            items = []
            total = None
            kw_stats["cursor_path_mismatch"] = True

    if (not cursor_path_blocked and allow_semantic
            and embedding.SEMANTIC_SEARCH_WIRED and embedding.semantic_enabled()
            and f["q"] and _effective_sort(f) == "relevance"):
        semantic_attempted = True
        try:
            qvec, sem_state, sem_reason = query_vector_bounded(f["q"])
            if qvec is None or sem_state != SEMANTIC_STATE_OK:
                semantic_state = sem_state
                semantic_error = sem_reason
            else:
                # 模型名必须**非空**（卡 t_203d84b1 #6）：`shot_embeddings` 的 PK 是
                # `(shot_id, kind, model)`，同一 shot 允许挂多种 model 的向量，而
                # `embedding_settings.model` 在生产是 NULL —— 原来拿 `or ""` 当过滤条件，
                # 空串被写成了「不过滤」，于是 chinese-clip 的 query 向量去和 nomic / siglip2
                # 的向量算余弦距离（不同模型不在同一语义空间，这个距离没有意义；实测 5 个
                # 查询混进 8 条异种向量）。空模型名 ⇒ 不知道在哪个语义空间里比 ⇒ 宁可不做语义。
                embed_model = resolved_embed_model()
                if not embed_model:
                    semantic_state = SEMANTIC_STATE_ERROR
                    semantic_error = ("解析不出当前 embedding 模型名（设置里 provider/model "
                                      "都为空），已回退关键词")
                else:
                    rrf_err: dict[str, str] = {}
                    rrf_res = _rrf_cands_and_page(f, built, qvec, embed_model,
                                                  error_out=rrf_err, stats_out=rrf_stats)
                    if rrf_res is not None:
                        items, total, search_mode_res = rrf_res
                        if req_search_mode in ("semantic", "hybrid"):
                            search_mode_res = req_search_mode
                        is_hybrid_or_semantic = True
                        semantic_distinct = rrf_stats.get("distinct_dists")
                        semantic_hits = rrf_stats.get("semantic_hits")
                        total_scope = rrf_stats.get("total_scope") or "keyword"
                        if semantic_hits == 0:
                            # 语义一路**一条都没进结果**（卡 t_af2aa9a1 第 3 项）：
                            # 结构化筛选把语义候选全筛掉了，或者该模型的向量还没算完。
                            # 这时结果全来自关键词，模式名不许再挂「语义」—— 旧代码
                            # 在这里报 ok，用户点「语义搜索」看到一页关键词结果却没有任何
                            # 字段说得出来（实测 q=猫&shot_scale=close 语义贡献 0 条）。
                            semantic_state = SEMANTIC_STATE_EMPTY
                            semantic_error = (
                                "语义通道本次贡献 0 条（结构化筛选后没有语义候选命中，"
                                "或该模型的文本向量还没算完），本次结果全部来自关键词匹配")
                            search_mode_res = "keyword"
                        elif semantic_distinct == 1:
                            # 候选集里所有距离**完全相等** ⇒ 排序退化成 shot_id 序。
                            # 这不是「排序调优」，是向量塌缩（卡 t_496e9e00 缺陷 B）：
                            # 库内 176,450 条文本向量只有 68 个不同值。如实标出来，
                            # 用户/agent 才知道「这批结果不是按语义相似度排的」。
                            semantic_state = SEMANTIC_STATE_DEGENERATE
                            semantic_error = (
                                "语义向量退化：候选集里所有镜头的距离完全相同（向量塌缩），"
                                "本次排序等同任意顺序，不代表语义相似度")
                    else:
                        if rrf_err.get("empty"):
                            # 空候选集 ≠ 故障（卡 t_af2aa9a1）：语义通道这次一条也没给出，
                            # 如实报 empty + 0 条，结果全部来自关键词（可能也是 0 条）。
                            semantic_state = SEMANTIC_STATE_EMPTY
                            semantic_hits = 0
                            semantic_error = (
                                "语义候选集为空（该 q 在语义索引里没有命中，或该模型的文本向量"
                                "还没算完），本次结果全部来自关键词匹配")
                        else:
                            semantic_state = SEMANTIC_STATE_ERROR
                            semantic_error = (f"语义召回失败（{rrf_err.get('reason') or '未知原因'}），"
                                              "已回退关键词")
        except Exception as exc:  # noqa: BLE001 - 兜底也要**报**，不许静默
            semantic_state = SEMANTIC_STATE_ERROR
            semantic_error = f"语义检索异常（{type(exc).__name__}: {exc}），已回退关键词"
            items = []
            total = None
            is_hybrid_or_semantic = False

    if not is_hybrid_or_semantic:
        if cursor_path_blocked:
            # 跨路径停机（path=rrf 但本次跑不成 RRF）：**不跑任何查询**。
            # 跑关键词路径会把「换了结果集」伪装成一页正常数据；这里给明确的空页 + 信号。
            items, total = [], 0
        else:
            f["_extra_cols"] = ("match_kind",)
            items, total = _merged_page(f, built, stats_out=kw_stats)

    # 「可用 X / 全库 Y」两个计数是**可选**的（`with_shelf=True`）：算它要把闸门从
    # count 的 WHERE 挪进 FILTER，等于多一遍扫描 —— 那正是卡 t_254c6a82 用
    # `count(*) over ()` 省掉的那一遍。所以默认不付，显式要才付。
    shelf_fut = None
    shelf_pool = None
    if f.get("with_shelf"):
        from concurrent.futures import ThreadPoolExecutor as _Pool
        shelf_pool = _Pool(max_workers=1)
        shelf_sql, shelf_params = _shelf_sql(f)
        shelf_fut = shelf_pool.submit(_rows, shelf_sql, shelf_params)
    if total is None and not cursor_path_blocked:
        items_sql, items_params = _page_sql(f, built=built, stats_out=kw_stats)[:2]
        count_sql, count_params = _count_sql(f, built)
        with ThreadPoolExecutor(max_workers=2) as pool:
            items_future = pool.submit(_rows, items_sql, items_params)
            total_future = pool.submit(_scalar_count, count_sql, count_params)
            items = items_future.result()
            total = total_future.result()
    elif total is None:
        total = 0
    took_ms = round((time.perf_counter() - started) * 1000, 1)

    # 「已消费行数」= 本页实际 offset + 本页行数（卡 t_b2ec86ca 第二根因）。
    # 写进下一枚游标：同路径续页靠 keyset，跨路径时它是唯一能说明「已经发出多少行」的事实。
    effective_offset = int(kw_stats.get("effective_offset")
                           or rrf_stats.get("effective_offset")
                           or f["offset"])
    page_consumed = effective_offset + len(items)

    next_cursor = None
    if items:
        last = items[-1]
        sort = _effective_sort(f)
        key_expr, _desc, _cast = SORT_KEYS[sort]
        if sort == "relevance":
            key = last.get("score")
        elif sort == "dur_asc" or sort == "dur_desc":
            key = last.get("dur_sec")
        elif sort == "motion_desc":
            key = last.get("motion_value")
        else:
            key = last.get("ingested_at")
        if key is not None:
            # 游标必须记住**产出它的路径**与**已消费行数**（卡 t_b2ec86ca 第二根因）：
            #   * path —— keyword 页的键是 `score`（2.0/1.5…），RRF 页的键是 `ord_score`
            #     （0.0x）。两者 sort 名相同但不可比，续页若换了路径就会整页重复；
            #   * consumed —— 路径不可复现时从这里续页，绝不退回 offset=0。
            # 续页语义与「当前这次请求」无关，只与「已经发出多少行」有关，所以这里取
            # `本页 offset + 本页行数`（offset 已按游标跨路径的续页点算过）。
            next_cursor = encode_cursor(
                sort, key, int(last["shot_id"]),
                path=(CURSOR_PATH_RRF if is_hybrid_or_semantic else CURSOR_PATH_KEYWORD),
                consumed=int(page_consumed),
            )

    shelf: dict[str, Any] | None = None
    if shelf_fut is not None:
        try:
            row = (shelf_fut.result() or [{}])[0]
            all_n = int(row.get("all_n") or 0)
            usable_n = int(row.get("usable_n") or 0)
            shelf = {"usable": usable_n, "all": all_n,
                     usability.PARAM_USABLE: bool(f[usability.PARAM_USABLE])}
        except Exception:  # noqa: BLE001 - 计数是附加信息，绝不能把整次检索带崩
            shelf = None
        finally:
            if shelf_pool is not None:
                shelf_pool.shutdown(wait=False)

    for item in items:
        if "match_kind" not in item:
            item["match_kind"] = "keyword"

    # 游标失效信号统一在这里取（卡 t_b2ec86ca）：两条路径（RRF 的 stats_out / keyword 的
    # kw_stats）都可能在**拼 SQL 时**才写入，读取必须晚于全部拼装与执行。
    cursor_rejected = (cursor_rejected
                       or rrf_stats.get("cursor_rejected")
                       or kw_stats.get("cursor_rejected"))

    return {
        "query": f["q"],
        "tokens": f["tokens"],
        "sort": _effective_sort(f),
        "fuzzy": f["fuzzy"],
        "limit": f["limit"],
        "offset": f["offset"],
        "total": total,
        # 卡片要求「返回里必须带 total_count」，与 total 同值，两个名字都给
        "total_count": total,
        "search_mode": search_mode_res if is_hybrid_or_semantic else "keyword",
        # ── 语义分支的如实自述（卡 t_496e9e00 缺陷 C）─────────────────────────
        # `search_mode` 只说「这次结果是怎么来的」；下面三个字段说「语义那一路怎么了」。
        # 缺了它们，用户看到 0 条结果时分不清「库里没有」与「语义坏了」。
        #   semantic_attempted —— 本次是否尝试了语义召回（q + 开关 + relevance 排序）
        #   semantic_state     —— ok / warming（加载中，会自愈）/ error（真的坏了）
        #   semantic_error     —— 人话原因，UI 直接贴在结果页上
        "semantic_attempted": semantic_attempted,
        "semantic_state": semantic_state if semantic_attempted else "off",
        "semantic_error": semantic_error,
        # 语义通道本次**真的**贡献了多少条（卡 t_af2aa9a1 第 3 项）。0 ⇒ state=empty，
        # search_mode 退回 keyword。调用方不必再靠「语义模式却全是关键词结果」猜。
        "semantic_hits": semantic_hits,
        # 语义候选集里不同距离值的个数（1 = 全并列 ⇒ 排序无意义，缺陷 B 的观测面）
        "semantic_distinct": semantic_distinct,
        # `total` 的口径（卡 t_6ede0705）：`semantic_candidates` = 语义候选集内的可返回
        # 行数（受 cand_limit 约束，翻页能消费完）；`keyword` = 关键词命中数。
        "total_scope": total_scope,
        # 游标失效的可观测信号（卡 t_b2ec86ca 第 3 条）：非 None 表示本次带了 cursor
        # 但解不出来（排序不匹配/形状坏），已退回 offset 分页。正常翻页恒为 None。
        # 缺这个字段，「游标失效」只能从「第 2 页 == 第 1 页」反推，排查时看不见真因。
        "cursor_rejected": cursor_rejected,
        # 闸门自述：调用方必须能看出这份结果是「只看可用」还是「全库」。
        # 不带这个字段的话，agent 数出 3 万条会以为「素材库就这么点」——
        # 那正是本卡要消灭的误解（服务端标注必须反映实际执行路径）。
        usability.PARAM_USABLE: bool(f[usability.PARAM_USABLE]),
        "shelf": shelf,
        "count": len(items),
        "took_ms": took_ms,
        "next_cursor": next_cursor,
        "items": items,
    }
