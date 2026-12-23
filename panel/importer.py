"""importer.py — 外部视频/UP 主导入排队引擎（对接 MediaGo & batch_ingest）。

支持的提交目标：
  - B 站视频链接或 BV 号（单条模式）
  - UP 主空间链接 https://space.bilibili.com/<mid> 或纯数字 mid

执行模型（卡 t_113f2dfb 起改成「队列 + 消费者」，卡 t_cba258d3 的契约仍然成立）：
  - 面板只写 `batch_jobs(status='pending')`，**不再按任务类型 spawn**；
  - 消费者是 `scripts/batch_worker.py`（认领 → 执行 → 心跳 → 回写，见 panel/job_queue.py）；
  - `INSP_SUPERVISOR=systemd`（默认，生产）：面板入队后用 `systemd-run --user`
    起一个 **kicker**（`batch_worker.py --job-id N --once`，unit 名
    `inspiration-import-<job_id>-<ns>.service`，ns 来自 `INSP_IMPORT_UNIT_NS`，
    缺省 `prod`）。测试会话注入进程私有 ns，避免并发 pytest 抢同一个 user systemd unit
    （卡 t_9cf8e6c6）；
  - `INSP_SUPERVISOR=queue`：只入队，外部常驻 worker 消费（容器）；
  - `INSP_SUPERVISOR=none`：只入队 + 明确错误码，能力表降级；
  - 取消/重试是**纯数据库操作**（写 `cancelled` / 重新置 `pending`），不再 `systemctl stop`：
    worker 在每个条目边界复查令牌，见 `panel/job_queue.should_stop()`；
  - worker **复用面板已建的 batch_jobs 行**（--job-id），绝不允许
    「用户 job 空转、另一个 job 干活」的错位（历史 import_job_21.log）；
  - 启动失败/参数错误/崩溃必须立刻落 failed + summary.error_reason，
    不等 30 分钟 watchdog；
  - 0 条 ≠ 成功：判据在 scripts/batch_ingest.py 终态段，同样写 error_reason；
  - GET /api/import/queue 每个 job 输出 status/error_reason/actions/counts
    （契约与 @seika 前端卡 t_e31f67bf 共用）。
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Sequence

from . import config, covers, db, env_names, job_queue, paths, supervisor
from .author import (  # noqa: F401  —— re-export：判据只有一份，在 panel/author.py
    AUTHOR_PLACEHOLDER_LABELS,
    AUTHOR_RIGHTS_KEYS,
    AUTHOR_UNRESOLVED,
    AUTHOR_UNRESOLVED_LABEL,
    AuthorUnresolved,
    declared_author_from_rights,
    ingest_rights_from_owner,
    is_placeholder_author,
    is_platform_asset,
    is_real_author,
    parse_bili_view,
    platform_author,
    up_video_owner,
)

logger = logging.getLogger("importer")

REPO_ROOT = Path(__file__).resolve().parent.parent
BV_REGEX = re.compile(r"(BV[0-9A-Za-z]{10})", re.IGNORECASE)
MID_SPACE_REGEX = re.compile(r"space\.bilibili\.com/(\d+)", re.IGNORECASE)
YT_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be")
YT_CHANNEL_RE = re.compile(
    r"(?:youtube\.com)/(?:channel/(UC[\w-]{20,})|c/([\w.-]+)|@([\w.-]+)|user/([\w.-]+))",
    re.IGNORECASE,
)
YT_WATCH_RE = re.compile(
    # /shorts/<id> 也要认：频道枚举会排除 Shorts，但用户手贴单条 Shorts 链接
    # 是明确指定，不该被当成 youtube_unknown 兜底拒绝。
    r"(?:youtube\.com/watch\?[^#]*[?&]?v=|youtu\.be/|youtube\.com/shorts/)([\w-]{11})",
    re.IGNORECASE,
)
#: YouTube 视频在 `batch_job_items` 里的**唯一主键前缀**。
#:
#: 全链路只认这一个口径：频道枚举（`youtube_fetcher._item_from_row`）、worker 写条目、
#: 面板建单视频 job 都用 `YT_<video_id>`。曾经面板侧写裸 `<video_id>`、worker 侧写
#: `YT_<video_id>`，而唯一约束是 `UNIQUE (job_id, bvid)` —— 两个字符串都不相等，约束
#: 看不见冲突，于是同一个 job 里长出两条 item 指向同一个 asset（job 967/484/422/416），
#: total_items 与 counts.ingested 双双虚高一倍。
#: 为什么选带前缀这一侧：`assets.source_ref` 存的是**裸** vid，worker 里所有
#: item→vid 的换算都是 `bvid.replace("YT_", "")`，带前缀才是既有全局口径，
#: 改裸键会动到去重三层（禁区）。
YT_BVID_PREFIX = "YT_"


def youtube_item_bvid(video_id: str) -> str:
    """YouTube 视频 → `batch_job_items.bvid` 规范键（幂等：传带前缀的也原样返回）。

    全进程**唯一**的拼法，任何要写 batch_job_items 的 YouTube 路径都必须走它，
    否则同一视频会以两种字符串进同一条 job（唯一约束只认完全相等的 bvid）。
    """
    vid = str(video_id or "").strip()
    if not vid:
        raise ValueError("youtube_item_bvid: video_id 为空，拒绝拼空主键")
    if vid.startswith(YT_BVID_PREFIX):
        return vid
    return f"{YT_BVID_PREFIX}{vid}"


# ------------------------------------------------------------------ B 站单条视频元数据
# 「accepted 必须有 author」这条规则的词汇表与纯判据在 `panel/author.py`（零依赖，
# 面板 / worker / 子进程 ingest / 一次性脚本 / pytest 共用同一份）。本模块只补两件
# 面板侧的事：**打网络解析** 与 **写 up_videos**。
#
# 根因（卡 t_d00fe8e4，2026-10-30 实测）：`kind=bvid` 单条导入过去从不解析博主 ——
# 既不写 `assets.author`，bvid 也不进 `up_videos`，于是展示层兜底把 4 条「百万剪辑狮」
# 静默并进「火兰朋克」专柜（显示 80，真值 76）。现在：落库前解析，解析不到明确拒绝。
# `/x/web-interface/view` 实测无需登录态、无需 wbi 签名即返回 code=0，所以不碰任何 cookie。
BILI_API = "https://api.bilibili.com"
BILI_VIEW_PATH = "/x/web-interface/view"
BILI_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def http_json(url: str, *, timeout: float = 8.0, headers: dict[str, str] | None = None) -> dict:
    """GET 一个 JSON 接口。单独抽出来是为了让「解析」能在**不打网络**的测试里断言。

    接口下线/被风控时返回的是 HTML —— 这里明确报错，绝不返回空 dict 让下游以为
    「这个视频没有作者」，那是把故障伪装成数据。
    """
    req = urllib.request.Request(url, headers=headers or {"User-Agent": BILI_UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310（host 由本模块常量钉死 https）
        body = resp.read().decode("utf-8", errors="replace")
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        preview = body[:120].replace("\n", " ")
        raise AuthorUnresolved(f"响应不是 JSON（接口可能已下线/被风控）: {preview}") from exc
    if not isinstance(parsed, dict):
        raise AuthorUnresolved(f"响应不是 JSON 对象: {type(parsed).__name__}")
    return parsed


def resolve_bvid_meta(bvid: str, *, timeout: float = 8.0) -> dict[str, Any]:
    """bvid → 真博主 + 标题（`/x/web-interface/view`）。拿不到就抛 `AuthorUnresolved`。"""
    bv = str(bvid or "").strip()
    if not BV_REGEX.fullmatch(bv):
        raise AuthorUnresolved(f"bvid 形态非法: {bv!r}")
    url = BILI_API + BILI_VIEW_PATH + "?" + urllib.parse.urlencode({"bvid": bv})
    payload = http_json(url, timeout=timeout)
    return parse_bili_view(payload, expect_bvid=bv)


def bili_ingest_rights(meta: dict[str, Any]) -> dict[str, Any]:
    """博主真值 → 入库 `--rights` 载荷（见 `panel/author.py::ingest_rights_from_owner`）。"""
    return ingest_rights_from_owner(meta)


def upsert_up_video(cur: Any, meta: dict[str, Any]) -> str:
    """把单条导入解析到的视频登记进 `up_videos`（幂等，唯一键 bvid）。

    为什么必须写：博主专柜的 join 是 `left join up_videos u on u.bvid = a.bvid`；
    只在 `assets.author` 上补名字，`up_videos` 这条路永远是瞎的（其他按 u.up_name 聚合的
    视图同样看不到）。口径与 `scripts/enumerate_up.py::save_to_db` 完全一致。
    返回 'inserted' / 'updated'。
    """
    cur.execute("""
        INSERT INTO up_videos (up_mid, up_name, bvid, title, pubdate,
                               duration_sec, origin_url, rights, cover_url)
        VALUES (%s,%s,%s,%s,to_timestamp(%s),%s,%s,%s::jsonb,%s)
        ON CONFLICT (bvid) DO UPDATE SET
            up_mid = EXCLUDED.up_mid,
            up_name = COALESCE(NULLIF(EXCLUDED.up_name,''), up_videos.up_name),
            title = COALESCE(NULLIF(EXCLUDED.title,''), up_videos.title),
            pubdate = COALESCE(EXCLUDED.pubdate, up_videos.pubdate),
            duration_sec = CASE WHEN EXCLUDED.duration_sec > 0
                                THEN EXCLUDED.duration_sec ELSE up_videos.duration_sec END,
            origin_url = COALESCE(EXCLUDED.origin_url, up_videos.origin_url),
            -- 本次解析没带封面时保留旧值（别把已有的 https 封面抹成空）
            cover_url = COALESCE(NULLIF(EXCLUDED.cover_url,''), up_videos.cover_url),
            rights = up_videos.rights || EXCLUDED.rights,
            updated_at = now()
        RETURNING (xmax = 0) AS was_insert
    """, (int(meta["up_mid"]), meta["up_name"], meta["bvid"], meta.get("title") or "",
          int(meta.get("pubdate") or 0), int(meta.get("duration_sec") or 0),
          meta.get("origin_url") or "",
          json.dumps({"source": "bvid_view", "card": "t_d00fe8e4"}, ensure_ascii=False),
          covers.normalize_cover_url(meta.get("cover_url") or meta.get("pic"))))
    row = cur.fetchone()
    return "inserted" if row and (row[0] if not isinstance(row, dict) else row["was_insert"]) else "updated"


# ------------------------------------------------------------------ YouTube cookies
#: YouTube cookies 文件：结论 B 指定落点（见父卡 COOKIES_EXPORT.md），env 可覆盖。
#: 只认文件存在且非空，绝不扫描浏览器登录态。
YOUTUBE_COOKIES_ENV = "INSP_YOUTUBE_COOKIES"
YOUTUBE_COOKIES_ENV_ALIAS = "INSP_YT_COOKIES"
YOUTUBE_COOKIES_DEFAULT = config.YOUTUBE_COOKIES_DEFAULT

#: 面板口径的日历基准：东八区固定偏移，**不跟随进程 TZ**。
#: 前端 `sinceFromRange()` 用浏览器本地日期（`getFullYear/getMonth/getDate` 拼串，
#: 绝不用 `toISOString()`）；后端必须同一个日历日，否则容器 `TZ=UTC` 时每天
#: 00:00–08:00 会算出差一天的口径。
PANEL_TZ = datetime.timezone(datetime.timedelta(hours=8), "CST")
#: 「近一年」缺省口径的回退天数（与前端 `d.setDate(d.getDate() - 365)` 同一语义：
#: 日历日 −365，不是「减一个日历年」——闰年会差一天）。
DEFAULT_SINCE_DAYS = 365


def panel_today(now: datetime.datetime | None = None) -> datetime.date:
    """面板口径的「今天」= 东八区日历日。

    容器里 `TZ` 可能不是东八区（compose 默认给了 `Asia/Shanghai`，但不该依赖它），
    所以按显式时区换算，而不是 `date.today()`。`now` 只为测试注入。
    """
    if now is None:
        return datetime.datetime.now(PANEL_TZ).date()
    if now.tzinfo is None:
        return now.date()          # 无时区=已按面板口径给的本地时刻，不再换算
    return now.astimezone(PANEL_TZ).date()


def default_since(today: datetime.date | None = None) -> str:
    """B 站导入的缺省「近一年」口径 = 东八区今天 − 365 天（YYYY-MM-DD）。

    **必须每次调用现算**（卡 t_2e6f8a9d）：这里曾经是模块级常量
    `DEFAULT_SINCE = "2025-10-24"`，面板是常驻进程，跨年后口径仍停在上一次
    启动那天，「默认近一年」会静默变成「默认近两年」且毫无提示。
    `today` 只为测试注入，生产调用不要传。
    """
    base = today if today is not None else panel_today()
    return (base - datetime.timedelta(days=DEFAULT_SINCE_DAYS)).isoformat()

SINCE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
COOKIES_REQUIRED_REASON = (
    "cookies_required: YouTube 下载必须用户从 Mac Chrome 导出 cookies；"
    "父卡 t_f7180faa 结论 B，无 cookies 禁止入队下载"
)

#: 队列 API 契约：状态 → 当前真实可用的动作。done/pending 不给动作。
ACTIONS_BY_STATUS = {
    "running": ["cancel"],
    "failed": ["retry"],
    "partially_done": ["retry"],
    "cancelled": ["retry"],
    "done": [],
    "pending": [],
}

#: 向量化作业的 `summary.kind`。**与 `panel/embedding.py::JOB_KIND` 必须是同一个值**
#: （守卫测试 `test_queue_contract_t_a3a71ba0.py` 直接断言两者相等）——importer 不 import
#: embedding：那个模块会拉起 provider 探测链，队列视图只要读 summary 里的标记。
EMBEDDING_JOB_KIND = "embedding"

#: 向量化作业的动作表。**没有 `retry`**：embedding 作业不写 `batch_job_items`，
#: 面板里没有「失败的条目」可重排，`retry_import_job()` 对它只会返回 409
#: （卡 t_a3a71ba0：留着点了必错的按钮比没按钮更糟）。`cancel` 是真能用的：
#: `cancel_import_job()` 只写状态位，worker 在批边界看到就收尾。
EMBEDDING_ACTIONS_BY_STATUS = {
    "running": ["cancel"],
    "pending": ["cancel"],
    "failed": [],
    "partially_done": [],
    "cancelled": [],
    "done": [],
}

#: 队列 API 契约：counts 固定这五个键（实际计数）。
COUNT_KEYS = ("pending", "downloaded", "ingested", "failed", "skipped")


def _is_embedding_summary(summary: dict[str, Any] | None) -> bool:
    """这条 job 是不是向量化作业（看 `summary.kind`，与 `embedding.enqueue()` 同源）。"""
    return str((summary or {}).get("kind") or "") == EMBEDDING_JOB_KIND

#: 启动后回读存活性的窗口（秒）。worker 秒退（参数错、库连不上）也要能在
#: POST 返回前被观察到，而不是留给 30 分钟后的 watchdog。
SPAWN_LIVENESS_WAIT = 3.0

#: 判定「启动成功」所需的持续存活时长（秒）：堵住「刚 active 就秒退」的竞态。
LIVENESS_SETTLE_SEC = 1.0


#: watchdog 对刚启动 job 的宽限（秒）：小于这个年龄不做「worker 消失」判定，
#: 避免和创建流程竞态。
STARTUP_GRACE_SEC = 60


def _now_iso() -> str:
    return datetime.datetime.now().isoformat()


# --------------------------------------------------------------------------- 目标解析
def youtube_cookies_path() -> Path | None:
    """结论 B：cookies 文件必须存在且非空。env 优先，缺省用 COOKIES_EXPORT.md 的落点。

    用户按流程把文件放到 `config.YOUTUBE_COOKIES_DEFAULT`（默认
    `DATA_ROOT/secrets/youtube-cookies.txt`，仍可由 `INSP_YOUTUBE_COOKIES` /
    `INSP_YOUTUBE_COOKIES_DEFAULT` / `INSP_VAULT_ROOT` 覆盖）后，
    面板无需重启改环境变量即可识别——否则「cookies 落地但通路仍是死的」。
    """
    raw = (os.environ.get(YOUTUBE_COOKIES_ENV)
           or os.environ.get(YOUTUBE_COOKIES_ENV_ALIAS)
           or "").strip()
    p = Path(raw) if raw else YOUTUBE_COOKIES_DEFAULT
    try:
        if p.is_file() and p.stat().st_size > 0:
            return p
    except OSError:
        return None
    return None


def normalize_since(since: str | None) -> str | None:
    """since 口径：None = 用户显式要全量；字符串必须是 YYYY-MM-DD，否则 400。"""
    if since is None:
        return None
    s = str(since).strip()
    if not SINCE_RE.match(s):
        raise ValueError(f"since 必须是 YYYY-MM-DD（显式 null 才表示全量）: {since!r}")
    return s


def format_duration(seconds: Any) -> str:
    """秒数转 MM:SS 或 HH:MM:SS 字符串。"""
    try:
        total = int(float(seconds or 0))
    except (TypeError, ValueError):
        return "00:00"
    if total < 0:
        total = 0
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def format_pubdate(dt_or_ts: Any) -> tuple[str, str]:
    """转为 (pubdate_iso, pubdate_str)；pubdate_str 形如 YYYY-MM-DD。"""
    tz_cst = datetime.timezone(datetime.timedelta(hours=8))
    dt: datetime.datetime | None = None
    if isinstance(dt_or_ts, datetime.datetime):
        dt = dt_or_ts if dt_or_ts.tzinfo else dt_or_ts.replace(tzinfo=tz_cst)
    elif isinstance(dt_or_ts, (int, float)) and dt_or_ts > 0:
        dt = datetime.datetime.fromtimestamp(dt_or_ts, tz=tz_cst)
    elif isinstance(dt_or_ts, str) and dt_or_ts.strip():
        s = dt_or_ts.strip()
        # 处理 YYYYMMDD
        if len(s) == 8 and s.isdigit():
            try:
                dt = datetime.datetime.strptime(s, "%Y%m%d").replace(tzinfo=tz_cst)
            except ValueError:
                dt = None
        else:
            try:
                dt = datetime.datetime.fromisoformat(s)
                if not dt.tzinfo:
                    dt = dt.replace(tzinfo=tz_cst)
            except ValueError:
                dt = None
    if dt is None:
        return "", ""
    return dt.isoformat(), dt.strftime("%Y-%m-%d")


def local_cover_url(asset_ids: Sequence[int] | None) -> str:
    """已入库素材的封面 URL：面板本地 `/thumbs/<asset_id>/0.jpg`（首镜缩略图）。

    零外网优先：本地缩略图必然能渲染（不吃图床防盗链）。缩略图不在盘上时返回空串，
    交给调用方回退到列表接口存的 https 封面 —— 给一个必然 404 的链接只会制造
    浏览器控制台噪音。
    """
    for aid in asset_ids or ():
        try:
            paths.resolve_thumb(str(int(aid)), "0.jpg")
        except (paths.UnsafePath, paths.MissingFile):
            continue
        return paths.thumb_url(int(aid), 0)
    return ""


def preview_import_target(target: dict[str, Any], *,
                          since: str | None = None,
                          limit: int = 50) -> dict[str, Any]:
    """预览博主待导入视频列表（POST /api/import/preview 核心实现）。

    只读、无副作用：优先查库（up_videos），不足时调对应平台的枚举函数。
    返回 { ok: True, author: {...}, total_found: int, videos: [...] }。
    非法或单条视频 kind 抛 ValueError。

    `cover_url`：已入库且本地缩略图在盘上 → `/thumbs/<asset_id>/0.jpg`（零外网）；
    否则用 `up_videos.cover_url`（枚举时从列表接口 `pic` 顺手存下的 https 图床地址，
    0 额外请求）；两者都没有才是空串。**绝不为封面额外调 B 站接口。**
    """
    kind = target.get("kind")
    if kind not in ("mid", "youtube_channel"):
        raise ValueError(f"预览接口仅支持博主/频道导入目标，当前 kind={kind!r}")

    norm_since = normalize_since(since)
    lim = max(1, min(int(limit or 50), 500))
    videos_raw: list[dict[str, Any]] = []
    author_info: dict[str, Any] = {}

    if kind == "mid":
        mid = int(target.get("mid") or 0)
        if mid <= 0:
            raise ValueError("kind=mid 缺少合法 mid")
        author_name = ""
        with db.connect() as conn, conn.cursor() as cur:
            author_name = _author_name(cur, mid) or ""
            cur.execute(
                """
                SELECT bvid, title, EXTRACT(epoch FROM pubdate)::bigint AS pubdate, duration_sec, origin_url, cover_url
                  FROM up_videos
                 WHERE up_mid = %s
                   AND (%s::timestamptz IS NULL OR pubdate >= %s::timestamptz)
                 ORDER BY pubdate DESC NULLS LAST, id DESC
                 LIMIT %s
                """,
                (mid, f"{norm_since} 00:00:00+08" if norm_since else None,
                 f"{norm_since} 00:00:00+08" if norm_since else None, lim),
            )
            for r in cur.fetchall():
                videos_raw.append({
                    "bvid": r["bvid"],
                    "title": r["title"],
                    "pubdate": r["pubdate"],
                    "duration_sec": int(r["duration_sec"] or 0),
                    "origin_url": r["origin_url"],
                    "cover_url": r["cover_url"],
                })

        # 若 DB 无记录，则走既有的 enumerate_mid
        if not videos_raw:
            try:
                import sys
                scripts_dir = str(REPO_ROOT / "scripts")
                if scripts_dir not in sys.path:
                    sys.path.insert(0, scripts_dir)
                import batch_ingest as bi
                res = bi.enumerate_mid(mid, max_items=lim)
                if res.get("ok"):
                    with db.connect() as conn, conn.cursor() as cur:
                        author_name = _author_name(cur, mid) or author_name
                        cur.execute(
                            """
                            SELECT bvid, title, EXTRACT(epoch FROM pubdate)::bigint AS pubdate, duration_sec, origin_url, cover_url
                              FROM up_videos
                             WHERE up_mid = %s
                               AND (%s::timestamptz IS NULL OR pubdate >= %s::timestamptz)
                             ORDER BY pubdate DESC NULLS LAST, id DESC
                             LIMIT %s
                            """,
                            (mid, f"{norm_since} 00:00:00+08" if norm_since else None,
                             f"{norm_since} 00:00:00+08" if norm_since else None, lim),
                        )
                        for r in cur.fetchall():
                            videos_raw.append({
                                "bvid": r["bvid"],
                                "title": r["title"],
                                "pubdate": r["pubdate"],
                                "duration_sec": int(r["duration_sec"] or 0),
                                "origin_url": r["origin_url"],
                                "cover_url": r["cover_url"],
                            })
            except Exception as exc:
                logger.warning("B站枚举投稿异常（降级为空列表）: %s", exc)

        author_info = {
            "mid": mid,
            "name": author_name or f"mid_{mid}",
            "platform": "bilibili",
        }

    elif kind == "youtube_channel":
        yt_url = target.get("url") or ""
        ch_id = target.get("channel_id") or target.get("handle") or ""
        yt_author = ""
        try:
            import sys
            scripts_dir = str(REPO_ROOT / "scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import youtube_fetcher as ytf
            try:
                yt_author = ytf.resolve_channel_author(yt_url)
            except Exception:
                yt_author = str(target.get("handle") or target.get("channel_id") or "")
            items = ytf.enumerate_channel(yt_url, since=norm_since, max_items=lim)
            for it in items:
                videos_raw.append({
                    "bvid": it.get("bvid") or youtube_item_bvid(it.get("video_id") or it.get("id") or ""),
                    "video_id": it.get("video_id") or it.get("id") or "",
                    "title": it.get("title") or "",
                    "pubdate": it.get("upload_date") or "",
                    "duration_sec": int(it.get("duration_sec") or 0),
                    "origin_url": it.get("origin_url") or it.get("url") or "",
                    "cover_url": it.get("cover_url") or it.get("thumbnail") or "",
                })
        except Exception as exc:
            logger.warning("YouTube频道枚举异常: %s", exc)

        author_info = {
            "channel_id": ch_id,
            "name": yt_author or ch_id,
            "platform": "youtube",
        }

    # 查库匹配已入库素材 (assets accepted)，同时收 assets.id 供本地封面用
    # 同一 bvid 可能对应多条 asset（历史重复下载），按 id 升序保留全部候选，
    # 取封面时逐个探盘：第一个缩略图真实存在的胜出。
    ingested_assets: dict[str, list[int]] = {}
    ingested_yt_assets: dict[str, list[int]] = {}
    check_bvids = [v["bvid"] for v in videos_raw if v.get("bvid")]
    with db.connect() as conn, conn.cursor() as cur:
        if check_bvids:
            cur.execute(
                """
                SELECT bvid, id FROM assets
                 WHERE quality_status = 'accepted' AND bvid = ANY(%s::text[])
                 ORDER BY id
                """,
                (check_bvids,),
            )
            for r in cur.fetchall():
                if r["bvid"]:
                    ingested_assets.setdefault(r["bvid"], []).append(int(r["id"]))

        if kind == "youtube_channel":
            cur.execute(
                """
                SELECT source_ref, id FROM assets
                 WHERE quality_status = 'accepted' AND (source = 'youtube' OR origin_url ILIKE '%youtube%')
                 ORDER BY id
                """
            )
            for r in cur.fetchall():
                if r["source_ref"]:
                    ingested_yt_assets.setdefault(r["source_ref"], []).append(int(r["id"]))

    formatted_videos: list[dict[str, Any]] = []
    for it in videos_raw:
        bvid = it.get("bvid") or ""
        vid = it.get("video_id") or (bvid[len(YT_BVID_PREFIX):] if bvid.startswith(YT_BVID_PREFIX) else "")
        dur_sec = int(it.get("duration_sec") or 0)
        p_iso, p_str = format_pubdate(it.get("pubdate"))
        asset_ids: list[int] = []
        if bvid and bvid in ingested_assets:
            asset_ids = ingested_assets[bvid]
        elif vid and vid in ingested_yt_assets:
            asset_ids = ingested_yt_assets[vid]
        already = bool(asset_ids)
        # 封面优先级：本地首镜缩略图（已入库且文件在盘上 → 零外网、必然可渲染）
        #   → up_videos 存的图床 https 封面（列表接口 pic，与标题同一次响应，0 额外请求）
        #   → 空串（前端已有占位图标降级）
        cover = local_cover_url(asset_ids) or covers.normalize_cover_url(it.get("cover_url"))

        formatted_videos.append({
            "bvid": bvid,
            "title": it.get("title") or bvid,
            "cover_url": cover,
            "duration_sec": dur_sec,
            "duration_str": format_duration(dur_sec),
            "pubdate": p_iso,
            "pubdate_str": p_str,
            "already_ingested": already,
        })

    return {
        "ok": True,
        "author": author_info,
        "total_found": len(formatted_videos),
        "videos": formatted_videos,
    }


def parse_import_target(raw: str) -> dict[str, Any]:
    """解析导入目标：B 站 mid/BV，或 YouTube 频道/单视频。

    YouTube 不再被当成注定失败的 kind=url。非 B 站、非 YouTube 的链接仍在这里
    拒绝（ValueError → API 400），不建假 job。
    """
    token = (raw or "").strip()
    if not token:
        raise ValueError("输入参数不能为空")

    m_space = MID_SPACE_REGEX.search(token)
    if m_space:
        return {"kind": "mid", "mid": int(m_space.group(1)), "url": token}
    if token.isdigit():
        return {"kind": "mid", "mid": int(token), "url": f"https://space.bilibili.com/{token}"}

    m_bv = BV_REGEX.search(token)
    if m_bv:
        bvid = m_bv.group(1)
        return {"kind": "bvid", "bvid": bvid, "url": f"https://www.bilibili.com/video/{bvid}"}

    yt = _parse_youtube(token)
    if yt:
        return yt

    if token.startswith("http://") or token.startswith("https://"):
        return {"kind": "url", "url": token}

    raise ValueError(f"无法识别的导入目标: {token}")


def _parse_youtube(token: str) -> dict[str, Any] | None:
    lower = token.lower()
    if not any(h in lower for h in YT_HOSTS):
        return None
    m_ch = YT_CHANNEL_RE.search(token)
    if m_ch:
        channel_id = m_ch.group(1)
        handle = m_ch.group(3) or m_ch.group(2) or m_ch.group(4)
        if channel_id:
            url = f"https://www.youtube.com/channel/{channel_id}"
            return {"kind": "youtube_channel", "channel_id": channel_id, "url": url}
        handle = handle.lstrip("@")
        url = f"https://www.youtube.com/@{handle}"
        return {"kind": "youtube_channel", "handle": handle, "url": url}
    m_v = YT_WATCH_RE.search(token)
    if m_v:
        vid = m_v.group(1)
        return {
            "kind": "youtube_video",
            "video_id": vid,
            "url": f"https://www.youtube.com/watch?v={vid}",
        }
    # youtube 域名但既不是频道也不是单视频（playlist 等）——识别为频道页兜底拒绝下载
    return {"kind": "youtube_unknown", "url": token}


def _worker_summary(worker: Any) -> dict[str, Any]:
    """把 worker 启动结果压成 JSON 安全的小字典（也挡住测试里 MagicMock 之类）。

    直接把原始 dict 塞进 API 响应会在遇到不可序列化对象时 500 —— 启动结果必须
    如实、且可序列化地返回给前端。
    """
    if not isinstance(worker, dict):
        return {"ok": bool(worker)}
    out: dict[str, Any] = {}
    for key in ("ok", "runner", "unit", "pid", "alive", "exit_code",
                "already_running", "detail", "error"):
        if key in worker:
            val = worker[key]
            if isinstance(val, (str, int, float, bool)) or val is None:
                out[key] = val
    return out


# --------------------------------------------------------------------------- job 创建
#: 哨兵：区分「调用方没说 since」和「显式传了 None（要全量）」。
#: 不能用 None 当缺省——那样「没说」和「要全量」就分不开了。
_UNSET: Any = object()


def create_import_job(target: dict[str, Any], *,
                      since: str | None | object = _UNSET,
                      selected_bvids: list[str] | None = None) -> dict[str, Any]:
    """在数据库中注册 batch_jobs（和单条模式的 item），拉起 worker，返回 job 概要。

    YouTube（结论 B）：无 cookies 文件时**仍建 job**（队列可见），但立刻标 failed +
    error_reason=cookies_required，绝不 spawn 下载 worker、绝不入队真正下载。

    since 缺省口径按平台分开（2026-10-27 主管拍板）：
      * YouTube：缺省 = **全量**。面板「导入频道」不带 since 就是想收全量，
        若这里回落成近一年，全量会被静默收窄成十几条（真踩过：114 条只跑了 15 条）。
      * B 站：缺省 = **近一年**，由 `default_since()` 在**调用时**现算（东八区今天−365），
        不再是模块加载时的日期快照（卡 t_2e6f8a9d）。worker 层不再做 `SAFE_SINCE`
        钳位（卡 t_fb0359a3），调用方给什么就用什么。

    选定条目模式（卡 t_72c45719）：
      * 若 selected_bvids 存在且非空，直接将选中的视频写入 batch_job_items，
        设置 total_items = len(selected_bvids)，并在 summary 中注入 selected_mode: true。
    """
    kind = target["kind"]
    mid = target.get("mid", 0)
    url = target.get("url", "")
    bvid = target.get("bvid", "")
    yt_kinds = {"youtube_channel", "youtube_video"}
    if since is _UNSET:
        # 现算而非取模块常量：面板是常驻进程，加载时算一次的快照跨年不滚动（卡 t_2e6f8a9d）。
        since = None if kind in yt_kinds else default_since()
    # since=None 是「显式全量」，不能塌回默认近一年；非法日期在这里 ValueError → 400。
    target = {**target, "since": normalize_since(since)}

    if kind == "url" or kind == "youtube_unknown":
        raise ValueError(
            "暂不支持的链接（当前仅支持 B 站视频/UP 主空间，以及 YouTube 频道/单视频）: "
            f"{url}")
    # 建 job 之前就挡住未知 kind：否则 job 行落库、worker 起不来，留下一条永远
    # running 的幽灵任务（job 679 的形态）。白名单见 WORKER_KINDS。
    if kind not in WORKER_KINDS:
        raise ValueError(
            f"未知导入类型 kind={kind!r}（合法值: {', '.join(WORKER_KINDS)}）；拒绝建 job")

    cookies_ok = youtube_cookies_path() is not None
    block_yt = kind in yt_kinds and not cookies_ok

    # ---- 卡 t_d00fe8e4：B 站单条导入（kind=bvid）的博主解析 ----
    bvid_meta: dict[str, Any] | None = None
    bvid_resolve_error = ""
    if kind == "bvid" and bvid and not block_yt:
        try:
            bvid_meta = resolve_bvid_meta(bvid)
        except AuthorUnresolved as exc:
            bvid_resolve_error = str(exc)[:300]

    # 入队即 pending：真正开跑由 worker 认领时写 running + started_at（卡 t_113f2dfb）。
    initial_status = "failed" if block_yt else "pending"
    summary: dict[str, Any] = {"target": target}
    if block_yt:
        summary["error_reason"] = COOKIES_REQUIRED_REASON
        summary["error"] = "cookies_required"

    is_selected_mode = bool(selected_bvids and len(selected_bvids) > 0)
    if is_selected_mode and selected_bvids is not None:
        summary["selected_mode"] = True
        summary["selected_bvids"] = [str(x).strip() for x in selected_bvids if str(x).strip()]

    if kind == "bvid" and bvid:
        if bvid_meta:
            summary["author_resolution"] = {"state": "resolved",
                                            "up_name": bvid_meta["up_name"],
                                            "up_mid": bvid_meta["up_mid"]}
        else:
            summary["author_resolution"] = {"state": "pending",
                                            "reason": f"{AUTHOR_UNRESOLVED}: {bvid_resolve_error}"}

    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO batch_jobs (up_mid, up_name, status, started_at, finished_at, summary)
            VALUES (%s, %s, %s, %s, %s, %s::jsonb)
            RETURNING id
            """,
            ((bvid_meta or {}).get("up_mid") or mid, f"import_{kind}", initial_status,
             datetime.datetime.now() if block_yt else None,
             datetime.datetime.now() if block_yt else None,
             json.dumps(summary, ensure_ascii=False)),
        )
        job_id = int(cur.fetchone()["id"])

        if is_selected_mode:
            clean_bvids = summary["selected_bvids"]
            # 尝试从 up_videos 查出元数据
            meta_map: dict[str, dict[str, Any]] = {}
            if clean_bvids:
                cur.execute(
                    """
                    SELECT bvid, title, EXTRACT(epoch FROM pubdate)::bigint AS pubdate, duration_sec, origin_url
                      FROM up_videos
                     WHERE bvid = ANY(%s::text[])
                    """,
                    (clean_bvids,),
                )
                for r in cur.fetchall():
                    meta_map[r["bvid"]] = r

            for bv in clean_bvids:
                m = meta_map.get(bv) or {}
                t_title = m.get("title") or bv
                t_origin = m.get("origin_url") or (f"https://www.bilibili.com/video/{bv}" if not bv.startswith("YT_") else f"https://www.youtube.com/watch?v={bv[3:]}")
                t_dur = int(m.get("duration_sec") or 0)
                t_pub = int(m.get("pubdate") or 0)
                cur.execute(
                    """
                    INSERT INTO batch_job_items (job_id, bvid, title, pubdate, duration_sec, origin_url, status)
                    VALUES (%s, %s, %s, CASE WHEN %s > 0 THEN to_timestamp(%s) ELSE NULL END, %s, %s, 'pending')
                    ON CONFLICT (job_id, bvid) DO NOTHING
                    """,
                    (job_id, bv, t_title, t_pub, t_pub, t_dur, t_origin),
                )
            cur.execute("UPDATE batch_jobs SET total_items = %s WHERE id = %s", (len(clean_bvids), job_id))

        elif kind == "bvid" and bvid:
            cur.execute(
                """
                INSERT INTO batch_job_items (job_id, bvid, title, origin_url, status)
                VALUES (%s, %s, %s, %s, 'pending')
                ON CONFLICT (job_id, bvid) DO NOTHING
                """,
                (job_id, bvid, (bvid_meta or {}).get("title") or bvid, url),
            )
            if bvid_meta:
                # 顺手把这支片子登记进 up_videos：博主专柜的 join 走 u.up_name，
                # 只补 assets.author 的话这条路永远是瞎的（与 enumerate_up 同口径）。
                upsert_up_video(cur, bvid_meta)
            cur.execute("UPDATE batch_jobs SET total_items = 1 WHERE id = %s", (job_id,))
        elif kind == "youtube_video" and target.get("video_id"):
            vid = target["video_id"]
            item_status = "failed" if block_yt else "pending"
            cur.execute(
                """
                INSERT INTO batch_job_items (job_id, bvid, title, origin_url, status, error_reason)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (job_id, bvid) DO NOTHING
                """,
                (job_id, youtube_item_bvid(vid), vid, url, item_status,
                 COOKIES_REQUIRED_REASON if block_yt else None),
            )
            cur.execute("UPDATE batch_jobs SET total_items = 1 WHERE id = %s", (job_id,))
        conn.commit()

    if block_yt:
        return {"job_id": job_id, "kind": kind, "target": target,
                "status": "failed", "error": "cookies_required",
                "error_reason": COOKIES_REQUIRED_REASON,
                "worker": {"ok": False, "detail": "cookies_required: 未启动下载 worker"}}

    try:
        worker = start_import_worker(job_id, target)
    except ValueError as exc:
        # argv 拼不出来（kind/url 元数据坏了）：job 已落库，必须当场标 failed 并写明
        # 真因，绝不留一条「running 但没 worker」的幽灵任务。
        _mark_job_failed(job_id, f"worker 启动参数不合法: {exc}")
        return {"job_id": job_id, "kind": kind, "target": target,
                "status": "failed", "error": "invalid_target", "error_reason": str(exc),
                "worker": {"ok": False, "detail": f"invalid_target: {exc}"}}
    status = _read_job_status(job_id)
    return {"job_id": job_id, "kind": kind, "target": target,
            "status": status, "worker": _worker_summary(worker)}


def _mark_job_failed(job_id: int, reason: str) -> None:
    """把 job 标 failed + 写 error_reason（面板侧，不等 worker/watchdog）。"""
    try:
        with db.write_connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE batch_jobs
                   SET status = 'failed', finished_at = now(),
                       summary = jsonb_set(COALESCE(summary, '{}'::jsonb),
                                           '{error_reason}', %s::jsonb)
                 WHERE id = %s
                """,
                (json.dumps(str(reason)[:500], ensure_ascii=False), job_id),
            )
            conn.commit()
    except Exception:  # noqa: BLE001 - 落库失败不能掩盖原始错误
        logger.warning("标记 job %s failed 失败", job_id, exc_info=True)


def _read_job_status(job_id: int) -> str:
    try:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT status FROM batch_jobs WHERE id = %s", (job_id,))
            row = cur.fetchone()
            return row["status"] if row else "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


# --------------------------------------------------------------------------- worker 命令
#: 允许进入 worker 的 kind 白名单。白名单而不是黑名单：新增平台必须显式登记，
#: 否则漏登记会静默落进某个分支，吐出空参数（job 679 就是这么崩的）。
WORKER_KINDS = ("mid", "bvid", "youtube_channel", "youtube_video")


def build_worker_cmd(job_id: int, target: dict[str, Any]) -> list[str]:
    """拼 batch_ingest 的 argv —— 所有路径都必须带 --job-id。

    失败模式（先列再写，全部 ValueError，绝不静默兜底）：
      1. kind 不认识/缺失 → 以前会掉进最后的 bvid 兜底分支，spawn 出
         `--bvid '' --url '' --job-id N`，worker 只能报「必须提供 --mid…」，
         真因（调用方丢了 kind）被彻底掩盖 —— 这正是 job 679。
      2. kind=mid 但 mid 为空 → 以前会拼 `--mid 0`，建出一个 up_mid=0 的假 job。
      3. kind=youtube_* 但 url 为空 → 以前拼 `--youtube-url ''`，worker 判空后
         掉进 B 站分支报同一句误导性错误。

    YouTube 分支即使以后 cookies 落地，也走同一 parser；无 cookies 时根本不会
    调用本函数（create_import_job 提前 failed）。双闸：worker 自己再检查一次。
    """
    kind = (target or {}).get("kind")
    if kind not in WORKER_KINDS:
        raise ValueError(
            f"未知导入类型 kind={kind!r}（合法值: {', '.join(WORKER_KINDS)}）；"
            "拒绝静默回落到 --bvid/--url 分支，请检查 job 的 target 元数据")
    # 解释器一律走 config.runtime_python()：容器里没有 `.venv`、快照树里 `.venv` 是
    # 指向活仓的软链，写死 `REPO_ROOT/.venv/bin/python` 会在两种部署下都拼出与
    # `sys.executable` 不一致的 argv[0]（卡 t_a06fd5b0 簇 D）。`INSP_PYTHON` 显式值优先。
    venv_python = config.runtime_python()
    script = str(REPO_ROOT / "scripts" / "batch_ingest.py")
    # -u（unbuffered）：worker 的 stdout 是 append 到 var/logs/import_job_<id>.log 的文件，
    # Python 对文件是 8KB 块缓冲 —— 不加 -u 时日志会「冻结」在最后一次刷盘的位置
    # （实测 job 915 的日志停在 19:41，实际已跑到 20:55），运维 tail 日志会误判成卡死。
    py = [venv_python, "-u"]
    # 全量（since=None）时**不下发** --since：batch_ingest 缺省即不限日期。
    since_args = ["--since", target["since"]] if target.get("since") else []
    if kind == "mid":
        mid = target.get("mid")
        if not mid:
            raise ValueError(f"kind=mid 但 target 缺少 mid（job_id={job_id}）；拒绝拼出 --mid 0 的假 job")
        return [
            *py, script,
            "--mid", str(mid),
            "--job-id", str(job_id),
            *since_args,
            "--interval", "5.0",
        ]
    if kind in ("youtube_channel", "youtube_video"):
        yt_url = str(target.get("url") or "").strip()
        if not yt_url:
            raise ValueError(
                f"kind={kind} 但 target 缺少 url（job_id={job_id}）；"
                "拒绝拼出 --youtube-url '' 让 worker 误报「没给参数」")
        return [
            *py, script,
            "--youtube-url", yt_url,
            "--job-id", str(job_id),
            *since_args,
        ]
    bvid = str(target.get("bvid") or "").strip()
    url = str(target.get("url") or "").strip()
    if not bvid and not url:
        raise ValueError(
            f"kind=bvid 但 target 的 bvid/url 都是空（job_id={job_id}）；"
            "拒绝 spawn 出 `--bvid '' --url ''`（job 679 崩溃现场）")
    return [
        *py, script,
        "--bvid", bvid,
        "--url", url,
        "--job-id", str(job_id),
    ]


#: systemd transient unit 的运行者命名空间。缺省 `prod`（面板重启后仍能找回自己起的 kicker）。
#: 测试会话必须注入进程私有值（conftest setdefault `t{pid}`），否则并发 pytest 会在
#: 同一个 user systemd 里抢 `inspiration-import-<自增id>`（卡 t_9cf8e6c6 实测）。
UNIT_NS_ENV = "INSP_IMPORT_UNIT_NS"
_DEFAULT_UNIT_NS = "prod"
_UNIT_NS_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
_UNIT_STEM_RE = re.compile(
    r"^inspiration-import-(\d+)(?:-([A-Za-z0-9_-]{1,16}))?\.service$"
)


def unit_namespace() -> str:
    """本进程声称的 unit 命名空间。非法 / 空 → `prod`（稳定，可运维找回）。"""
    raw = (os.environ.get(UNIT_NS_ENV) or "").strip()
    if _UNIT_NS_RE.fullmatch(raw):
        return raw
    return _DEFAULT_UNIT_NS


def unit_name(job_id: int, ns: str | None = None) -> str:
    """本进程对 `job_id` 使用的 transient unit 名（**永远带 ns 段**）。

    无 ns 段的历史形态只由生产 ns=`prod` 通过 `owns_import_unit` 认领（兼容面板
    升级前留下的 kicker）；测试 ns 永不认领它，所以 `_stop_worker` 碰不到生产 unit。
    """
    token = ns if (ns and _UNIT_NS_RE.fullmatch(ns)) else unit_namespace()
    return f"inspiration-import-{int(job_id)}-{token}.service"


def parse_import_unit(unit: str) -> tuple[int, str] | None:
    """解析 import kicker 的 unit 名。无 ns 段的历史形态记为 ns=`prod`。"""
    m = _UNIT_STEM_RE.match((unit or "").strip())
    if not m:
        return None
    return int(m.group(1)), (m.group(2) or _DEFAULT_UNIT_NS)


def owns_import_unit(unit: str, ns: str | None = None) -> bool:
    """这个 unit 是不是本进程命名空间的。裸形态只归 `prod`。"""
    parsed = parse_import_unit(unit)
    if parsed is None:
        return False
    _jid, unit_ns = parsed
    return unit_ns == (ns if (ns and _UNIT_NS_RE.fullmatch(ns)) else unit_namespace())


def _systemctl_user(*args: str, timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True, text=True, timeout=timeout,
    )


def _unit_env_ns(unit: str) -> str | None:
    """读 unit Environment 里的命名空间标记。读不到 / 非法 → None。"""
    try:
        r = _systemctl_user("show", unit, "-p", "Environment", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    env = ""
    for line in (r.stdout or "").splitlines():
        if line.startswith("Environment="):
            env = line.split("=", 1)[1]
            break
    # systemd 把 Environment= 打成空格分隔的 KEY=VAL；值里一般不含空格。
    needle = UNIT_NS_ENV + "="
    for tok in env.split():
        if tok.startswith(needle):
            val = tok[len(needle):].strip()
            return val if _UNIT_NS_RE.fullmatch(val) else None
    return None


def _may_control_unit(unit: str) -> bool:
    """本进程能不能 stop / reset-failed 这个 unit。

    两道闸：
      1. 名字解析后的 ns 必须是本进程的（裸形态只归 prod）；
      2. 若 Environment 里写了 ns 标记，必须与本进程一致。读不到 env 时只靠第 1 道
         （历史 unit 没打标记；测试起的「别人的」unit 会故意打上不同标记）。
    """
    if not owns_import_unit(unit):
        return False
    marked = _unit_env_ns(unit)
    if marked is None:
        return True
    return marked == unit_namespace()


def unit_state(job_id: int) -> dict[str, Any]:
    """回读 transient unit 真实状态（不看自报，看 systemd 的答案）。"""
    unit = unit_name(job_id)
    st: dict[str, Any] = {"unit": unit, "found": False, "active": False,
                          "active_state": "", "sub_state": "", "main_pid": 0,
                          "exec_status": None, "result": ""}
    try:
        r = _systemctl_user("show", unit,
                            "-p", "LoadState", "-p", "ActiveState", "-p", "SubState",
                            "-p", "MainPID", "-p", "ExecMainStatus", "-p", "Result")
    except (OSError, subprocess.SubprocessError) as exc:
        st["error"] = f"{type(exc).__name__}: {exc}"
        return st
    kv: dict[str, str] = {}
    for line in (r.stdout or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    load = kv.get("LoadState", "not-found")
    st["found"] = load not in ("", "not-found")
    st["load_state"] = load
    st["active_state"] = kv.get("ActiveState", "")
    st["sub_state"] = kv.get("SubState", "")
    st["active"] = st["active_state"] == "active"
    try:
        st["main_pid"] = int(kv.get("MainPID") or 0)
    except ValueError:
        st["main_pid"] = 0
    es = kv.get("ExecMainStatus", "")
    try:
        st["exec_status"] = int(es) if es != "" else None
    except ValueError:
        st["exec_status"] = None
    st["result"] = kv.get("Result", "")
    return st


def _tail_of(path: Path, chars: int = 400) -> str:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return raw[-chars:].replace("\n", " | ").strip()


def _finalize_job_failed(job_id: int, reason: str,
                         from_statuses: tuple[str, ...] = ("running",)) -> None:
    """仅当 job 还停在 `from_statuses` 时落 failed —— 不覆盖 worker 自己写的终态。

    `from_statuses` 默认只含 `running`（历史行为）。kicker 认领失败时要连 `pending`
    一起覆盖：否则「面板起不来 worker」的 job 会永远躺在队列里，用户看到的是
    「排队中」而不是「起不来」。
    """
    allowed = tuple(dict.fromkeys([*from_statuses, "running"])) if from_statuses else ("running",)
    try:
        with db.write_connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE batch_jobs
                   SET status = 'failed', finished_at = now(),
                       summary = jsonb_set(COALESCE(summary, '{}'::jsonb),
                                           '{error_reason}', %s::jsonb)
                 WHERE id = %s AND status = ANY(%s)
                """,
                (json.dumps(str(reason)[:500], ensure_ascii=False), job_id, list(allowed)),
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("finalize job %s failed: %s", job_id, exc)


# --------------------------------------------------------------------------- worker 启动
#: 面板 kick 的 worker 入口（与 `build_worker_cmd` 区分：后者拼的是**作业执行** argv，
#: 现在只有 `scripts/batch_worker.py` 在跑远程作业时用它）
WORKER_SCRIPT = REPO_ROOT / "scripts" / "batch_worker.py"


def build_worker_kick_cmd(job_id: int) -> list[str]:
    """拼 kicker 的 argv：`batch_worker.py --job-id N --once`。

    只认领指定的那一条 job，跑完即退 —— 面板 kick 的语义是「把这条任务推起来」，
    不是「顺便把队列里别人的活也干了」。
    """
    # 同 build_worker_cmd：解释器来自 config.runtime_python()，不写死 `.venv` 路径。
    venv_python = config.runtime_python()
    # -u：日志 append 到文件，不加 -u 会块缓冲（历史 job 915 的日志「冻结」事故）
    return [venv_python, "-u", str(WORKER_SCRIPT), "--job-id", str(job_id), "--once"]


def start_import_worker(job_id: int, target: dict[str, Any]) -> dict[str, Any]:
    """把 job 推进队列：按监管者模式决定「谁来跑」。

    | 模式 | 行为 | 返回 |
    |---|---|---|
    | `systemd`（默认） | `systemd-run` 起 kicker，回读「是否真的被认领」 | `runner=systemd-run` |
    | `queue` | 什么都不起，等外部 worker 轮询认领 | `runner=queue`，`ok=True` |
    | `none` | 什么都不起，明确报错（不是崩溃） | `runner=none`，`ok=False` |

    `target` 参数保留是为了兼容既有调用方/测试签名；真正的执行参数由 worker 从
    `batch_jobs.summary.target` 自己读（队列里那一行才是唯一事实）。
    """
    mode = supervisor.mode()
    if mode == supervisor.MODE_NONE:
        detail = ("supervisor=none：本进程不 spawn 任何作业（容器内由外部 worker 消费队列）；"
                  f"job {job_id} 已入队等待消费者")
        logger.warning(detail)
        return {"ok": False, "runner": "none", "error": "supervisor_unavailable",
                "detail": detail}
    if mode == supervisor.MODE_QUEUE:
        return {"ok": True, "runner": "queue", "alive": False,
                "detail": f"已入队，等待外部 worker 认领（job {job_id}）"}

    log_dir = REPO_ROOT / "var" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"import_job_{job_id}.log"
    cmd = build_worker_kick_cmd(job_id)

    result = _spawn_worker_kick(job_id, cmd, log_file, via="systemd-run")
    if result.get("tool_failed"):
        # systemd-run 本身不可用（无 dbus 的容器等）→ 退化为脱离进程组的 Popen。
        # 注意：worker 自己秒退不算 tool_failed（那条已落过 failed），绝不能重跑一遍。
        return _spawn_worker_kick(job_id, cmd, log_file, via="popen",
                                  why=result.get("detail", ""))
    return result


def _await_claim(job_id: int, deadline: float) -> dict[str, Any] | None:
    """等「worker 真的认领了这条 job」的证据。返回 job_state 或 None（超时）。

    判据是 `worker_id` 非空（认领即写令牌）或 job 已到终态 —— **不是** unit 还活着：
    `--once` 的 worker 跑完就退，unit 消失是正常现象，拿 unit 存活当判据会把
    「跑完了」误报成「启动失败」。
    """
    while time.time() < deadline:
        st = job_queue.job_state(job_id)
        if st and (st.get("worker_id") or st.get("status") in job_queue.TERMINAL_STATUSES):
            return st
        time.sleep(0.15)
    return job_queue.job_state(job_id)


def _worker_env_file(job_id: int) -> Path | None:
    """把面板当前生效的 DSN 落成一份 0600 的 EnvironmentFile 给 kicker 用。

    为什么需要：`systemd-run --user` 起的 unit 只继承 user manager 的环境，**不会**继承
    面板进程的 `DATABASE_URL`。面板若靠 env 指定库（容器/临时实例），kicker 就会回落到
    仓内 `.env` —— 于是「面板写 A 库、worker 跑 B 库」。用 EnvironmentFile 而不是
    `--setenv=`：后者会让连接串出现在 `systemctl show -p Environment` 里（口令外泄）。
    """
    dsn = (os.environ.get("DATABASE_URL") or "").strip()
    if not dsn:
        return None
    path = REPO_ROOT / "var" / "run" / f"worker_env_{job_id}.env"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"DATABASE_URL={dsn}\n", encoding="utf-8")
        path.chmod(0o600)
    except OSError as exc:
        logger.warning("写 worker env 文件失败（kicker 将回落 .env）: %s", exc)
        return None
    return path


def _spawn_worker_kick(job_id: int, cmd: list[str], log_file: Path, *,
                       via: str, why: str = "") -> dict[str, Any]:
    """拉起 kicker 并回读「认领证据」。`via` ∈ {systemd-run, popen}。"""
    unit = unit_name(job_id)
    with open(log_file, "a", encoding="utf-8") as f:
        note = f"（{why[:200]}）" if why else ""
        f.write(f"\n[{_now_iso()}] {via} kick job {job_id}{note}: {' '.join(cmd)}\n")
        f.flush()

    proc: subprocess.Popen | None = None
    if via == "systemd-run":
        # 同名 transient unit 退出后会停在 inactive/failed，先清残留再拉新的。
        # 清之前先过归属闸：别人的同名 unit 不许 reset-failed（卡 t_9cf8e6c6）。
        if _may_control_unit(unit):
            _systemctl_user("reset-failed", unit)
        env_vars: dict[str, str] = {
            "PATH": os.environ.get("PATH", ""),
            UNIT_NS_ENV: unit_namespace(),
        }
        for k, v in os.environ.items():
            if env_names.is_forwardable(k) or k in ("BILIBILI_COOKIE",):
                env_vars[k] = v
        # 命名空间以 unit_namespace() 的归一化结果为准，覆盖非法/脏值
        env_vars[UNIT_NS_ENV] = unit_namespace()

        sd_cmd = [
            "systemd-run", "--user",
            f"--unit={unit}",
            f"--working-directory={REPO_ROOT}",
            f"--property=StandardOutput=append:{log_file}",
            "--property=StandardError=inherit",
        ]
        for k, v in env_vars.items():
            sd_cmd.insert(3, f"--setenv={k}={v}")
        env_file = _worker_env_file(job_id)
        if env_file is not None:
            sd_cmd.insert(3, f"--property=EnvironmentFile={env_file}")
        sd_cmd += cmd
        try:
            r = subprocess.run(sd_cmd, capture_output=True, text=True,
                               timeout=30, cwd=str(REPO_ROOT))
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "runner": "systemd-run", "unit": unit, "tool_failed": True,
                    "detail": f"systemd-run 无法执行: {type(exc).__name__}: {exc}"}
        if r.returncode != 0:
            err = ((r.stderr or "") + (r.stdout or "")).strip()[:400]
            st = unit_state(job_id)
            if st["active"]:
                return {"ok": True, "runner": "systemd-run", "unit": unit,
                        "already_running": True, "pid": st["main_pid"], "alive": True}
            return {"ok": False, "runner": "systemd-run", "unit": unit, "tool_failed": True,
                    "detail": f"systemd-run rc={r.returncode}: {err}"}
    else:
        try:
            # 用 with 关闭父进程这一份 fd：子进程 Popen 时已 dup，父进程留着只是泄漏
            with open(log_file, "a", encoding="utf-8") as fh:
                proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                        cwd=str(REPO_ROOT), env=os.environ.copy(),
                                        start_new_session=True)
        except OSError as exc:
            reason = f"worker kick 启动失败（popen）: {type(exc).__name__}: {exc}"
            _finalize_job_failed(job_id, reason, from_statuses=("running", "pending"))
            return {"ok": False, "runner": "popen-fallback", "detail": reason}

    # 回读认领证据：窗口内看到 worker_id / 终态 → 成功
    st = _await_claim(job_id, time.time() + SPAWN_LIVENESS_WAIT)
    if st and st.get("worker_id"):
        pid = 0
        if via == "systemd-run":
            pid = int(unit_state(job_id).get("main_pid") or 0)
        elif proc is not None:
            pid = proc.pid
        return {"ok": True, "runner": "systemd-run" if via == "systemd-run" else "popen-fallback",
                "unit": unit if via == "systemd-run" else None,
                "pid": pid, "alive": True}
    if st and st.get("status") in job_queue.TERMINAL_STATUSES:
        # 极快跑完（例如全 skipped）：worker 自己写了终态，这就是成功
        return {"ok": True, "runner": "systemd-run" if via == "systemd-run" else "popen-fallback",
                "unit": unit if via == "systemd-run" else None, "alive": False,
                "detail": f"worker 已跑完，job 终态={st['status']}"}

    # 认领不到：区分「被别的 worker 抢走」和「worker 起不来」
    if st and st.get("status") == "running":
        return {"ok": True, "runner": "systemd-run" if via == "systemd-run" else "popen-fallback",
                "unit": unit if via == "systemd-run" else None, "already_running": True,
                "alive": True}
    tail = _tail_of(log_file)
    detail = (f"kicker 在 {SPAWN_LIVENESS_WAIT:g}s 内没有认领 job {job_id}"
              f"（via={via}, status={st.get('status') if st else 'missing'}）: {tail}")
    _finalize_job_failed(job_id, detail, from_statuses=("running", "pending"))
    return {"ok": False, "runner": "systemd-run" if via == "systemd-run" else "popen-fallback",
            "unit": unit if via == "systemd-run" else None, "alive": False, "detail": detail}


def _spawn_via_systemd_run(job_id: int, cmd: list[str], log_file: Path) -> dict[str, Any]:
    unit = unit_name(job_id)
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(f"\n[{_now_iso()}] systemd-run spawn job {job_id}: {' '.join(cmd)}\n")
        f.flush()

    # 同名 transient unit 退出后会停在 inactive/failed，先清掉残留再拉新的，
    # 否则 systemd-run 会因「unit 存在」拒绝启动。归属不对就不动（卡 t_9cf8e6c6）。
    if _may_control_unit(unit):
        _systemctl_user("reset-failed", unit)

    env_vars: dict[str, str] = {
        "PATH": os.environ.get("PATH", ""),
        UNIT_NS_ENV: unit_namespace(),
    }
    for k, v in os.environ.items():
        if env_names.is_forwardable(k) or k in ("BILIBILI_COOKIE",):
            env_vars[k] = v
    env_vars[UNIT_NS_ENV] = unit_namespace()

    sd_cmd = [
        "systemd-run", "--user",
        f"--unit={unit}",
        f"--working-directory={REPO_ROOT}",
        f"--property=StandardOutput=append:{log_file}",
        "--property=StandardError=inherit",
    ]
    for k, v in env_vars.items():
        sd_cmd.insert(3, f"--setenv={k}={v}")
    sd_cmd += cmd

    try:
        r = subprocess.run(sd_cmd, capture_output=True, text=True,
                           timeout=30, cwd=str(REPO_ROOT))
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "runner": "systemd-run", "unit": unit, "tool_failed": True,
                "detail": f"systemd-run 无法执行: {type(exc).__name__}: {exc}"}

    if r.returncode != 0:
        err = ((r.stderr or "") + (r.stdout or "")).strip()[:400]
        st = unit_state(job_id)
        if st["active"]:
            # 已有 worker 在跑同一 job（重复提交/retry 竞态）：不再双开，如实回报。
            return {"ok": True, "runner": "systemd-run", "unit": unit,
                    "already_running": True, "pid": st["main_pid"], "alive": True}
        # systemd-run 自己失败（bus/transient unit 冲突等）→ 交给 Popen 兜底，
        # 由兜底路径负责落 failed（这里先不写终态，避免兜底成功后状态打架）。
        return {"ok": False, "runner": "systemd-run", "unit": unit, "tool_failed": True,
                "detail": f"systemd-run rc={r.returncode}: {err}"}

    # 回读存活性：必须看到 unit 真的活着"一段时间"，不能刚 active 就宣布成功 ——
    # 参数错/py 起不来时 unit 也会先 active 再秒退（实测 exit 127 约 0.3s 退出）。
    # 窗口内保持 active → 判定启动成功；窗口内变 inactive/failed → 用退出码 + 日志尾巴
    # 立即落 failed（不等 30 分钟 watchdog）。
    deadline = time.time() + SPAWN_LIVENESS_WAIT
    alive_since: float | None = None
    st = unit_state(job_id)
    while time.time() < deadline:
        st = unit_state(job_id)
        if st["found"] and st["active"]:
            alive_since = alive_since or time.time()
            if time.time() - alive_since >= LIVENESS_SETTLE_SEC:
                return {"ok": True, "runner": "systemd-run", "unit": unit,
                        "pid": st["main_pid"], "alive": True}
        elif st["found"] and st["active_state"] in ("inactive", "failed"):
            break          # 秒退
        else:
            alive_since = None
        time.sleep(0.15)

    if st["found"] and st["active"]:
        # 窗口用完仍在 active（慢机器）：按存活处理，watchdog 继续兜底
        return {"ok": True, "runner": "systemd-run", "unit": unit,
                "pid": st["main_pid"], "alive": True}

    code = st["exec_status"]
    result_str = st["result"] or ("unit-not-found" if not st["found"] else "unknown")
    tail = _tail_of(log_file)
    if not st["found"]:
        # 单元已消失：work 极快跑完（--collect 会立刻回收）或压根没起来。
        # 判据以 DB 终态为准 —— worker 自己写的 done/failed 才是事实，不能反过来说它没启动。
        status_now = _read_job_status(job_id)
        if status_now != "running":
            return {"ok": True, "runner": "systemd-run", "unit": unit, "alive": False,
                    "exit_code": code,
                    "detail": f"worker 已跑完，job 终态={status_now}"}
        reason = "worker 单元未注册且 job 仍 running（systemd-run 谎报成功）：立即标 failed"
        _finalize_job_failed(job_id, reason)
        return {"ok": False, "runner": "systemd-run", "unit": unit, "alive": False,
                "detail": reason}
    if code not in (0,) or result_str != "success":
        reason = f"worker 秒退 exit={code} result={result_str}: {tail}"
        _finalize_job_failed(job_id, reason)
        return {"ok": False, "runner": "systemd-run", "unit": unit, "alive": False,
                "exit_code": code, "detail": reason}
    # exit=0：worker 可能极快跑完（例如全 skipped）。它自己写了终态才算启动流程成功；
    # 仍停在 running 就是「正常退出却没落终态」，同样如实失败。
    if _read_job_status(job_id) != "running":
        return {"ok": True, "runner": "systemd-run", "unit": unit, "alive": False,
                "exit_code": 0}
    reason = f"worker 已退出（exit=0）但 job 未落终态: {tail}"
    _finalize_job_failed(job_id, reason)
    return {"ok": False, "runner": "systemd-run", "unit": unit, "alive": False,
            "exit_code": code, "detail": reason}


def _spawn_via_popen(job_id: int, cmd: list[str], log_file: Path,
                     why: str) -> dict[str, Any]:
    """systemd-run 不可用时的兜底：脱离会话/进程组的 Popen + PID 回读。"""
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(f"[{_now_iso()}] popen-fallback（{why[:200]}）: {' '.join(cmd)}\n")
        f.flush()
        try:
            p = subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT,
                                 cwd=str(REPO_ROOT), env=os.environ.copy(),
                                 start_new_session=True)
        except OSError as exc:
            reason = f"worker 启动失败（popen）: {type(exc).__name__}: {exc}"
            _finalize_job_failed(job_id, reason)
            f.write(f"[{_now_iso()}] {reason}\n")
            return {"ok": False, "runner": "popen-fallback", "detail": reason}
    time.sleep(1.0)
    ret = p.poll()
    if ret is None:
        return {"ok": True, "runner": "popen-fallback", "pid": p.pid, "alive": True}
    if ret == 0 and _read_job_status(job_id) != "running":
        # worker 秒退 exit 0 且自己写了终态（如 skipped 路径）——启动流程本身成功
        return {"ok": True, "runner": "popen-fallback", "pid": p.pid,
                "alive": False, "exit_code": 0}
    reason = f"worker 秒退 exit={ret}: {_tail_of(log_file)}"
    _finalize_job_failed(job_id, reason)
    return {"ok": False, "runner": "popen-fallback", "pid": p.pid,
            "alive": False, "exit_code": ret, "detail": reason}


def _worker_wrapper(job_id: int, cmd: list[str], log_file: Path) -> None:
    """旧执行模型（uvicorn 内线程 wait 子进程）：保留供回归测试使用。

    新路径不再用它起 worker —— daemon 线程会随 panel 重启无声杀掉任务。
    它验证的语义（exit != 0 → 立即 failed + error_reason）已并入
    _spawn_via_systemd_run 的存活性回读。
    """
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with open(log_file, "a", encoding="utf-8") as f_out:
        f_out.write(f"\n[{_now_iso()}] Starting worker for job {job_id}: {' '.join(cmd)}\n")
        f_out.flush()
        try:
            p = subprocess.Popen(cmd, stdout=f_out, stderr=subprocess.STDOUT,
                                 cwd=str(REPO_ROOT), env=os.environ.copy())
            ret = p.wait()
            f_out.write(f"\n[{_now_iso()}] Worker for job {job_id} exited with code {ret}\n")
            f_out.flush()
            with db.write_connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT status FROM batch_jobs WHERE id = %s", (job_id,))
                row = cur.fetchone()
                if row and row.get("status") == "running":
                    new_status = "done" if ret == 0 else "failed"
                    reason = f"worker process exited with code {ret}"
                    cur.execute(
                        """
                        UPDATE batch_jobs
                           SET status = %s, finished_at = now(),
                               summary = jsonb_set(COALESCE(summary, '{}'::jsonb),
                                                   '{error_reason}', %s::jsonb)
                         WHERE id = %s
                        """,
                        (new_status, json.dumps(reason, ensure_ascii=False), job_id),
                    )
                    conn.commit()
        except Exception as exc:  # noqa: BLE001
            f_out.write(f"\n[{_now_iso()}] Worker runner exception: {exc}\n")
            _finalize_job_failed(job_id, str(exc))


# --------------------------------------------------------------------------- watchdog
def run_import_watchdog(timeout_minutes: int = 30) -> int:
    """巡检 running job：心跳停摆 → 判 failed，并顺手回收 systemd 残留单元。

    **本卡（t_113f2dfb）把判据从「unit 还在不在」换成「心跳还新不新」**：

      旧：每次轮询 `systemctl --user show` 查 unit 状态 —— 容器里没有 systemd，
          一次探测就是一次异常；而且 unit 存活 ≠ 任务在推进（下载卡死时 unit 也活着）。
      新：worker 每 10s 写一次 `batch_jobs.heartbeat_at`（DB now()）。心跳超时 =
          worker 死了（被 kill / 主机重启 / 容器 OOM），一次 UPDATE 就能判定，
          与部署形态无关。

    仍然保留 systemd 分支：`_gc_finished_units()` 负责把历史 transient unit 卸载，
    只在 `INSP_SUPERVISOR=systemd` 下跑（`queue`/`none` 里没有 unit 可回收）。

    返回值语义不变：本次被判定为 failed 的 job 条数。
    """
    stale = job_queue.fail_stale(older_than_sec=max(1, int(timeout_minutes * 60)),
                                 prefix="watchdog")
    if supervisor.mode() == supervisor.MODE_SYSTEMD:
        try:
            _gc_finished_units({int(r["id"]) for r in stale})
        except Exception as exc:  # noqa: BLE001 - 清残留失败不影响主判定
            logger.warning("GC transient units error: %s", exc)
    return len(stale)


def _gc_finished_units(running_ids: set[int]) -> None:
    """终态 job 的 transient unit 不再有用，reset-failed 卸载防泄漏（best effort）。

    **systemd 模式专用**：`INSP_SUPERVISOR=queue|none` 时根本没有 transient unit，
    调用方已按模式短路（见 `run_import_watchdog`）。
    **只回收本 ns 的 unit**：生产裸名 / 别人 ns 一律不碰（卡 t_9cf8e6c6）。
    """
    try:
        r = _systemctl_user("list-units", "--all", "--no-legend", "--no-pager",
                            "inspiration-import-*")
    except (OSError, subprocess.SubprocessError):
        return
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if not parts:
            continue
        parsed = parse_import_unit(parts[0])
        if parsed is None:
            continue
        jid, _unit_ns = parsed
        if not owns_import_unit(parts[0]):
            continue
        if jid in running_ids:
            continue
        # 只回收已死的；还在跑的（状态还没同步）留给下一轮
        state = parts[3] if len(parts) >= 4 else ""
        if state in ("activating", "active", "deactivating"):
            continue
        _systemctl_user("reset-failed", parts[0], timeout=10)


# --------------------------------------------------------------------------- cancel / retry
def _stop_worker(job_id: int) -> None:
    """停掉该 job 的 transient unit 并清残留。

    **本卡起取消/重试都不再调用它**：队列化之后「停任务」= 写状态位，worker 在下一个
    条目边界自己收尾（`panel/job_queue.should_stop()`）。这样在容器里（没有 systemd）
    取消同样有效，而且不会误杀「已经改由新 worker 接手」的同一个 unit 名。

    保留它的两个理由：
      1. 运维/测试仍需要一个「立刻掐掉某个 job 的 unit」的手动工具（历史 E2E 脚本用它收尾）；
      2. `INSP_SUPERVISOR=systemd` 下清理历史遗留的 transient unit。
    `queue`/`none` 模式下直接返回 —— 没有 unit 可停，也不该去碰 systemd。
    """
    if supervisor.mode() != supervisor.MODE_SYSTEMD:
        return
    unit = unit_name(job_id)
    if not _may_control_unit(unit):
        logger.warning(
            "refuse stop %s (job=%s ns=%s)：不是本进程的 unit",
            unit, job_id, unit_namespace(),
        )
        return
    st = unit_state(job_id)
    if st["found"] and st["active"]:
        _systemctl_user("stop", unit)
        for _ in range(20):
            if not unit_state(job_id)["active"]:
                break
            time.sleep(0.25)
    _systemctl_user("reset-failed", unit)


def cancel_import_job(job_id: int) -> dict[str, Any]:
    """取消导入任务：**只写状态位**（队列化之后不再 `systemctl stop`）。

    `pending` 也算可取消：本地导入（t_51818b68）入队即 pending、等 worker 认领，
    这时用户在面板点「取消」不该拿到 409 —— 队列里还没开跑的任务是最容易取消的。

    worker 侧语义（`panel/job_queue.should_stop()`）：
      * 本地作业：每处理完 1 个条目检查一次 → 最多再跑完当前这一条就收尾；
      * 远程作业（batch_ingest）：1s 轮询一次 → SIGTERM 子进程组，等 15s 再 SIGKILL。
    两种情况都**不会**把状态改回去：终态写入带 `worker_id` + `status='running'` 守卫。
    """
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, status FROM batch_jobs WHERE id = %s", (job_id,))
        job = cur.fetchone()
        if not job:
            return {"error": "not_found", "message": f"任务 job_id={job_id} 不存在"}
        if job["status"] not in ("running", "pending"):
            return {"error": "not_running",
                    "message": f"任务 job_id={job_id} 已是终态（{job['status']}），无需取消"}

        cur.execute(
            """
            UPDATE batch_jobs
               SET status = 'cancelled', finished_at = now(),
                   summary = jsonb_set(COALESCE(summary, '{}'::jsonb),
                                       '{cancel_reason}', '"cancelled by user"')
             WHERE id = %s
            """,
            (job_id,),
        )
        cur.execute(
            """
            UPDATE batch_job_items
               SET status = 'skipped', error_reason = 'cancelled with job'
             WHERE job_id = %s AND status IN ('pending', 'downloading')
            """,
            (job_id,),
        )
        conn.commit()
    return {"ok": True, "job_id": job_id, "status": "cancelled"}


def retry_import_job(job_id: int) -> dict[str, Any]:
    """重试失败/取消的条目：重置条目 → **重新入队（pending）** → kick。

    为什么是 pending 而不是直接 running：认领是 worker 的职责，面板把行写成 running
    就等于「宣布有个 worker 在跑」，而实际上没有 —— 主机重启后任务悬空就是这么来的。
    同时清空 `worker_id`/`heartbeat_at`：老 worker（如果还在收尾）下一个条目边界会发现
    令牌变了，自行退出，绝不与新 worker 双跑。
    """
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, up_mid, up_name, summary, status FROM batch_jobs WHERE id = %s",
                    (job_id,))
        job = cur.fetchone()
        if not job:
            return {"error": "not_found", "message": f"任务 job_id={job_id} 不存在"}
        summary = job.get("summary") or {}
        if _is_embedding_summary(summary):
            # 向量化作业没有 batch_job_items，重试语义不存在（卡 t_a3a71ba0）：
            # 以前这里会掉进「解析 target」分支，对一条向量化任务回「请用 /api/import
            # 重新提交目标」——纯误导，而且 HTTP 200 让前端只能当成功处理。
            # 真正的「重来」路径是后台增量：待算的行还在库里，下一轮 enqueue 自动捡起来。
            return {"error": "not_supported", "job_id": job_id,
                    "message": ("向量化任务没有可重排的条目：待算的镜头会在下一轮向量化增量里"
                                "自动排队（每 2 分钟一轮），不需要重试")}
        if job["status"] == "running":
            return {"error": "not_running",
                    "message": f"任务 job_id={job_id} 正在运行，不能重复重试"}

        # target 必须在动 status 之前解析完：解析失败就直接返回，不留「已入队却没 worker
        # 能跑」的幽灵 job（job 679：retry 时 summary 无 target、up_mid=0，
        # 旧代码盲造 {"kind":"bvid","bvid":"","url":""} → spawn 出
        # `--bvid '' --url ''` → worker 报「必须提供 --mid…」，真因被掩盖）。
        kind = str(summary.get("kind") or "")
        target = summary.get("target") or {}
        if not target and job["up_mid"]:
            target = {"kind": "mid", "mid": job["up_mid"], "url": ""}
        if not target and kind not in ("local_upload", "local_scan"):
            return {"error": "missing_target",
                    "message": (f"任务 job_id={job_id} 的 summary 里既没有 target 元数据"
                                f"（up_mid=0，无法判定是 YouTube 还是 B 站单条），也不是本地导入"
                                f"（kind={kind!r}）；拒绝盲猜 --bvid/--url，请用 /api/import 重新提交目标")}
        # 纯校验：拼不出合法 argv 就什么都别动（不改 status、不碰队列里的行）。
        if target:
            try:
                build_worker_cmd(job_id, target)
            except ValueError as exc:
                return {"error": "invalid_target", "job_id": job_id,
                        "message": f"重试参数不合法: {exc}"}

        cur.execute(
            """
            UPDATE batch_job_items
               SET status = 'pending', retry_count = 0, error_reason = NULL,
                   updated_at = now()
             WHERE job_id = %s AND status IN ('failed', 'skipped')
            """,
            (job_id,),
        )
        # 重新入队：status=pending + 清令牌/心跳/开始时间。
        # 老 worker（若还在收尾）下一条目边界会发现 worker_id 变了 → 自行退出。
        cur.execute(
            """
            UPDATE batch_jobs
               SET status = 'pending', finished_at = NULL, started_at = NULL,
                   worker_id = NULL, heartbeat_at = NULL
             WHERE id = %s
            """,
            (job_id,),
        )
        conn.commit()

    worker = start_import_worker(job_id, target)
    status = _read_job_status(job_id)
    worker_view = _worker_summary(worker)
    return {"ok": bool(worker_view.get("ok")), "job_id": job_id, "status": status,
            "worker": worker_view,
            "message": "任务已重新入队" if worker_view.get("ok") else worker_view.get("detail", "启动失败")}


# --------------------------------------------------------------------------- 队列视图（API 契约）
def _map_counts(raw: dict[str, int]) -> dict[str, int]:
    """把 batch_job_items 的原始状态计数映射为契约的五个键。

    downloading 计入 downloaded（在途）；scenes_done/tagged 计入 ingested
    （已入库，只是又往后走了一步）。
    """
    out = {k: 0 for k in COUNT_KEYS}
    for status, n in (raw or {}).items():
        if status == "pending":
            out["pending"] += n
        elif status in ("downloading", "downloaded"):
            out["downloaded"] += n
        elif status in ("ingested", "scenes_done", "tagged"):
            out["ingested"] += n
        elif status == "failed":
            out["failed"] += n
        elif status == "skipped":
            out["skipped"] += n
    return out


# ---------------------------------------------------------------------------
# 失败原因的「可读化」层
# ---------------------------------------------------------------------------
# 面板队列里显示的 error_reason 有三个历史脏源，必须在这一层全部清掉：
#   1) BBDown 进度条残留：真实样本里出现 70 个 \b（退格符），前端渲染成空白/乱码；
#   2) yt-dlp / cookies 的 cookie jar 原文：会把 `#HttpOnly_.youtube.com TRUE ... YSC <值>`
#      整行吐进 error_reason —— 那是**凭据泄漏到聊天界面**，不只是难看；
#   3) JSON 汇总尾巴：`"elapsed_sec": 6.16 | } | ], | "assets_rows_total": 523`，
#      属于内部埋点，对人没有任何信息量。
# 处理顺序固定：控制符 → 凭据打码 → 噪音段过滤 → 取末 N 字（结论在末尾）。
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

#: cookie jar 行（Netscape 格式）：`#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t-1\tYSC\t<值>`
#: 不锚 ^：这类行经常作为 `|` 分段里的第二段出现（真实 error_reason 就是这么拼的）。
COOKIE_JAR_RE = re.compile(
    r"#?(?:HttpOnly_)?[\w.\-]*\.?(?:youtube\.com|bilibili\.com|googleapis\.com|googlevideo\.com)"
    r"\s+(?:TRUE|FALSE)\s+/\s+(?:TRUE|FALSE)\s+-?\d+"
    # Netscape 格式末尾是「名字 值」两列——只吃掉名字会漏掉真正的凭据值
    r"\s+[^\s|]+(?:\s+[^\s|]+)*",
    re.IGNORECASE,
)
#: `KEY=value` 形态的会话凭据（SESSDATA / SID / token / Authorization …）
SECRET_KV_RE = re.compile(
    r"\b(SESSDATA|bili_jct|DedeUserID__ckMd5|sid|HSID|SSID|APISID|SAPISID|"
    r"__Secure-\w+|SIDCC|YSC|authorization|cookie|token|access_token)\b"
    r"(\s*[=:]\s*)([^\s'\";|]{3,})",
    re.IGNORECASE,
)
#: 过滤后仍为空时的兜底提示（不许编原因，只承认没拿到）
NO_REASON_TEXT = "后端未记录失败原因"

#: 过程噪音段：命中即整段丢弃（前缀级别，不误伤结论句）
NOISE_SEGMENT_MARKERS = (
    "[preflight]",
    "WARNING: skipping cookie file",
    "skipping cookie file entry",
    "elapsed_sec",
    "assets_rows_total",
    "assets_rows_new",
    "final_state",
    "cookies_stat",
    '"counts"',
    '"processed"',
    "stderr=",
    "stdout=",
)

#: 错误指纹 → 人话标题 + 下一步提示。
#: 顺序有意义：越具体的放前面（先判 cookies，再判 bot gate，最后才是通用网络失败）。
ERROR_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"cookies_required|必须用户从 Mac Chrome 导出", re.I),
     "YouTube 需要登录凭据",
     "从 Mac Chrome 重新导出 cookies 后再重试（无凭据时禁止入队下载）"),
    (re.compile(r"Sign in to confirm|not a bot|confirm you.{0,3}re not a bot", re.I),
     "YouTube 判定为机器人流量",
     "重新导出 cookies；仍被拦说明是出口 IP 被 gate，需要换出口或等冷却"),
    (re.compile(r"net_http_client_execution_error|请尝试升级到最新版本|400,?\s*Bad Request", re.I),
     "B站下载器网络请求失败",
     "多为 BBDown 版本过旧或登录态失效：先升级 BBDown，再重导 BBDown.data"),
    (re.compile(r"预检未解析出任何视频流|未找到此 EP/SS|Arg_KeyNotFound", re.I),
     "没解析出可下载的视频流",
     "常见于付费/大会员/地区限制或分P失效，换个片源或登录态再试"),
    (re.compile(r"This video is unavailable|Video unavailable|内容不可用|已删除", re.I),
     "视频已不可用",
     "源站已删除 / 私享 / 地区锁，只能跳过"),
    # ⚠ 必须排在下面那条 `No space left` 之前：PG 的共享内存段报错**同时**含
    # 「No space left on device」，顺序反过来就会把一条 /dev/shm 故障写成「去清数据盘」
    # （卡 t_a3a71ba0，job 7809 实测：容器 shm 64MB，而 /mnt/data 还有 1.5T）。
    (re.compile(r"could not resize shared memory segment|PostgreSQL\.\d+", re.I),
     "数据库共享内存段不足（容器 /dev/shm 太小）",
     "这是 PostgreSQL 容器的 /dev/shm 配额不够，不是素材盘满了：给该容器的 compose 加 "
     "shm_size（如 shm_size: 256mb）后重启容器再重试"),
    (re.compile(r"No space left|磁盘空间不足|ENOSPC", re.I),
     "磁盘空间不足",
     "清理 {mount} 后重试".format(mount=config.DATA_MOUNT)),
    (re.compile(r"No such file or directory", re.I),
     "下载产物没落盘",
     "下载器报成功但文件不存在，检查 mediago 下载目录与权限"),
    (re.compile(r"必须提供 --mid|worker 崩溃|启动参数", re.I),
     "任务启动参数不完整",
     "这是入队侧参数问题，重试无用；需要重新从面板提交"),
    (re.compile(r"重试次数已达上限", re.I),
     "重试次数已达上限",
     "点重试会把该条拉回队列再跑一轮"),
    (re.compile(r"exit status|Task failed", re.I),
     "下载器异常退出",
     "看下方任务日志的最后几行定位；可先重试一次"),
)


def _strip_control(text: str) -> str:
    """去掉退格/响铃/ANSI 颜色等控制符（BBDown 进度条会吐 70 个 \\b）。"""
    return ANSI_RE.sub("", CONTROL_RE.sub("", text or ""))


def _scrub_secrets(text: str) -> str:
    """把 cookie jar 行与 `KEY=value` 凭据打码，绝不让凭据进 UI。

    只做打码，不做删除：`<已隐去凭据>` 让看日志的人知道这里原本有内容，
    而不是以为日志本来就断了一截。
    """
    kept: list[str] = []
    for line in _strip_control(text).splitlines():
        # 只替换命中的那一小段，不整行丢弃：真实 error_reason 常把 cookie 行与结论
        # 用 ` | ` 拼在同一行里，整行替换会把后面的人话结论一起吞掉。
        line = COOKIE_JAR_RE.sub("<已隐去一条 cookie 记录>", line)
        kept.append(SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}<已隐去>", line))
    return "\n".join(kept)


def _reason_segments(text: str) -> list[str]:
    """切段 + 去控制符 + 去凭据 + 丢噪音段。

    切分口径与历史一致（`|` 或换行），保证「结论在末尾」这个前提不变。
    """
    raw = _scrub_secrets(text or "").strip()
    if not raw:
        return []
    segs = [s.strip() for s in re.split(r"\s*\|\s*|\n+", raw) if s.strip()]
    kept: list[str] = []
    for seg in segs:
        if any(marker in seg for marker in NOISE_SEGMENT_MARKERS):
            continue
        # BBDown 进度条旋转帧（`/` `-` `\`）与纯 JSON 标点残渣
        if re.fullmatch(r"[/\\|_\-=]{1,3}", seg):
            continue
        if re.fullmatch(r"[\[\]{}(),:;\"]+", seg):
            continue
        # JSON 键值碎片 `"error": "FileNotFoundError: ..."` → 只留值部分，
        # 值里通常就是真正的结论，整段丢掉会丢信息。
        m = re.match(r'^"([A-Za-z_][\w\-]*)"\s*:\s*(.+)$', seg)
        if m:
            seg = m.group(2).strip().strip('",').strip()
            if not seg:
                continue
            # 只剩 `error` / `523` 这类内部枚举值，对人没有信息量
            if re.fullmatch(r"\d+|[a-z_]{1,8}", seg):
                continue
        kept.append(seg)
    return kept


def _readable_reason(text: str, limit: int = 200) -> str:
    """把长 error_reason 压成能读的句子：剥掉 [preflight] 过程噪音，保留结论。

    库内真实样本（chief 实测，len 370~476）：
        download: RuntimeError: 下载失败 status=failed Task started
        | [preflight] [时间] - 未找到此 EP/SS 对应番剧信息...
        | [preflight] 新的 aid: 115450566414247
        | BBDown wrapper: 预检未解析出任何视频流，已阻止下载。
        | Task failed: exit status 9
    可读原因全在末尾，前 200 字全是过程日志。所以：
      1. 先按 " | " / 换行切段，丢掉含 [preflight] 的段；
      2. 过滤后若 ≤limit 就整段返回（结论完整，不硬截）；
      3. 仍超长才取**末** limit 字（截断方向相反于「取前 N 字」）。
    短文案（watchdog/启动失败这类）过滤后原样保留，不吃掉主语。
    """
    raw = _scrub_secrets(text or "").strip()
    if not raw:
        return ""
    kept = _reason_segments(raw)
    core = " | ".join(kept) if kept else raw
    if len(core) <= limit:
        return core
    return core[-limit:].strip()


#: `cancel_reason` 里那些机器串 → 人话。**只翻译已知固定值**，别的一律原样显示
#: （面板自己写的是 `cancelled by user`；条目侧是 `cancelled with job`）。
CANCEL_DETAIL_HUMAN = {
    "cancelled by user": "用户在面板上手动取消了任务",
    "cancelled with job": "随任务一起取消（还没开始下载）",
}

#: 状态本身就能说清事时的兜底话术。**没有任何原因文本**时才用（卡 t_a3a71ba0）：
#: 取消/失败是库里的既成事实，照实说「任务已取消」不是编造原因；而
#: 「原因待后端提供」把一件已经确定的事说成「等后端」，用户只能干等。
STATUS_ONLY_ERROR = {
    "cancelled": ("任务已取消", "点重试可把未完成的条目重新排队"),
    "failed": ("任务失败", "看下方任务日志的最后几行定位；可先重试一次"),
    "partially_done": ("部分条目失败", "点重试可把失败的条目重新排队"),
}

#: 向量化作业的兜底 hint：它没有 retry（见 `EMBEDDING_ACTIONS_BY_STATUS`），
#: 真正的「重来」路径是后台增量，别让文案把用户引到一个点不动的按钮上。
EMBEDDING_RESUME_HINT = (
    "向量化任务不需要重试：待算的镜头会在下一轮向量化增量里自动排队（每 2 分钟一轮）"
)


def _status_only_error(status: str, *, is_embedding: bool = False) -> dict[str, str] | None:
    """没有原因文本时，用**状态本身**给人话；状态也说明不了事就返回 None。"""
    hit = STATUS_ONLY_ERROR.get(status)
    if not hit:
        return None
    title, hint = hit
    return {"title": title, "detail": "",
            "hint": EMBEDDING_RESUME_HINT if is_embedding else hint}


def humanize_error(text: str, *, status: str | None = None,
                   is_embedding: bool = False) -> dict[str, str] | None:
    """把原始 error_reason 变成 {title, detail, hint}，供面板直接显示。

    - `title` 一句话说清是什么坏了（指纹表命不中就退化成「任务失败」）；
    - `detail` 清洗后的末段原文（≤200 字，人话优先，不编造）；
    - `hint` 可执行的下一步；没有把握就不给 hint，绝不编建议。
    返回 None 表示确实没有任何原因可显示（前端如实说「后端未记录」）。
    """
    detail = _readable_reason(text)
    if not detail:
        return None
    detail = CANCEL_DETAIL_HUMAN.get(detail, detail)
    for pattern, title, hint in ERROR_PATTERNS:
        if pattern.search(detail):
            return {"title": title, "detail": detail, "hint": hint}
    # 没命中指纹：状态能说明问题就用状态话术，连状态都没有才用中性标题
    if status == "cancelled":
        return {"title": "任务已取消", "detail": detail,
                "hint": EMBEDDING_RESUME_HINT if is_embedding
                else "点重试可把未完成的条目重新排队"}
    return {"title": "任务失败", "detail": detail, "hint": ""}


def _pick_error_reason(summary: dict[str, Any],
                       first_failed_item_reason: str | None) -> str:
    """error_reason：`summary.error_reason` → `summary.cancel_reason` → 首个 failed item。

    取消写的是 `cancel_reason`（`cancel_import_job()` 的 jsonb_set），只读
    `error_reason` 会把一条「用户主动取消」显示成「后端没给原因」（卡 t_a3a71ba0）。
    一律压到可读的 ≤200 字。
    """
    summary = summary or {}
    raw = summary.get("error_reason")
    if isinstance(raw, (dict, list)):
        raw = json.dumps(raw, ensure_ascii=False)
    text = str(raw or "").strip()
    if not text:
        cancel = summary.get("cancel_reason")
        if isinstance(cancel, (dict, list)):
            cancel = json.dumps(cancel, ensure_ascii=False)
        text = str(cancel or "").strip()
    if not text:
        text = str(first_failed_item_reason or "").strip()
    return _readable_reason(text)


# ---------------------------------------------------------------------------
# 任务目标的「人话」标识
# ---------------------------------------------------------------------------
#: 内部 kind → 面板名词。前端绝不该看到 import_mid / youtube_channel 这种内部枚举
#: （历史 UI 里就出现过整列「import_youtube_video」当标题）。
KIND_LABELS = {
    "bvid": "B站视频",
    "mid": "B站博主",
    "youtube_channel": "YouTube 频道",
    "youtube_video": "YouTube 视频",
}

#: 目标 id 的键名（按 kind 取 summary.target 里的具体标识）
_TARGET_ID_KEYS = {
    "bvid": ("bvid",),
    "mid": ("mid",),
    "youtube_channel": ("channel_id", "handle", "url"),
    "youtube_video": ("video_id", "url"),
}


def _target_kind(job: dict[str, Any]) -> str:
    """从 up_name（历史写法 import_<kind>）或 summary.target.kind 反解任务类型。"""
    raw = str(job.get("up_name") or "")
    if raw.startswith("import_"):
        return raw[len("import_"):]
    kind = ((job.get("summary") or {}).get("target") or {}).get("kind")
    return str(kind or "")


def _target_view(job: dict[str, Any], author: str | None = None,
                 items: list[dict[str, Any]] | None = None) -> tuple[str, str]:
    """返回 (kicker, label)：kicker 是任务类型短语，label 是具体目标名。

    优先级：库内解析到的作者名 > summary.target 里的具体 id > 条目里的 bvid > 内部枚举原文。
    绝不再把 `import_mid` 直接当标题显示。

    `items` 是兜底用的：任务跑完后 summary 会被 worker 覆盖成计数汇总（target 丢了），
    这时只有条目表还留着「这个 job 到底在收谁的东西」——用首个条目的 bvid 顶上。
    """
    kind = _target_kind(job)
    kicker = KIND_LABELS.get(kind, "导入任务")
    if not kicker.strip() or kicker == "导入任务":
        # 老 job 的 summary.target 会被 worker 覆盖成计数汇总，kind 就丢了。
        # 两条反推线索：① 条目 bvid 带 `YT_` 前缀；② YouTube worker 必写 cookies_stat。
        summary = job.get("summary") or {}
        if "cookies_stat" in summary or "cookie_refresh_every" in summary:
            kicker = "YouTube 收录"
        for it in items or []:
            if str(it.get("bvid") or "").startswith("YT_"):
                kicker = "YouTube 收录"
                break
    name = (author or "").strip()
    if not name:
        raw_up = str(job.get("up_name") or "").strip()
        if raw_up and not raw_up.startswith("import_"):
            name = raw_up
    if name:
        return kicker, name
    target = (job.get("summary") or {}).get("target") or {}
    for key in _TARGET_ID_KEYS.get(kind, ()):
        val = str(target.get(key) or "").strip()
        if val:
            if key in ("url",) and val.startswith("http"):
                val = val.rstrip("/").rsplit("/", 1)[-1]
            return kicker, val
    mid = job.get("up_mid")
    if mid:
        return kicker, f"mid {mid}"
    for it in items or []:
        val = str(it.get("bvid") or "").strip()
        if val:
            return kicker, val
    return kicker, f"任务 #{job.get('id')}"


def _progress_block(raw_counts: dict[str, int], total: int,
                    started_at: Any, finished_at: Any,
                    status: str, now: datetime.datetime | None = None) -> dict[str, Any]:
    """进度/速率/剩余时间。

    口径（单一来源，前端不再自己算）：
      processed = ingested + skipped + failed（都是终态；downloaded 是在途，不算完成）
      pct       = processed / total
      rate      = processed / 已跑小时数
      eta       = 剩余条数 / rate
    非 running 状态不给 ETA（算出来也是假的）。
    """
    counts = _map_counts(raw_counts)
    processed = counts["ingested"] + counts["skipped"] + counts["failed"]
    total = max(int(total or 0), sum(counts.values()))
    pct = round(processed * 100.0 / total) if total else 0
    block: dict[str, Any] = {
        "mode": "items",
        "done": processed,
        "total": total,
        "pct": min(pct, 100),
        "in_flight": counts["downloaded"],
        "pending": counts["pending"],
        "failed": counts["failed"],
        "rate_per_hour": None,
        "eta_seconds": None,
        "elapsed_seconds": None,
    }
    if not started_at:
        return block
    end = finished_at or now or datetime.datetime.now(datetime.timezone.utc)
    try:
        elapsed = (end - started_at).total_seconds()
    except TypeError:  # 时区不一致（DB 给 aware，本地给 naive）——不猜，跳过速率
        return block
    if elapsed <= 0:
        return block
    block["elapsed_seconds"] = int(elapsed)
    if status == "running" and processed > 0:
        rate = processed / (elapsed / 3600.0)
        block["rate_per_hour"] = round(rate, 1)
        remaining = max(total - processed, 0)
        if rate > 0 and remaining:
            block["eta_seconds"] = int(remaining / rate * 3600)
    return block


def _as_int(value: Any, default: int = 0) -> int:
    """宽松取整：summary 里的计数可能是 None / float / 字符串（历史行不一定规整）。"""
    if value is None:
        return int(default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


#: embedding 作业的面板名词：`summary.embed_kind` → 标题里的目标名。
EMBEDDING_KIND_LABELS = {"text": "文本向量", "image": "图像向量"}

#: `_embedding_progress_block` 认的进度键。**一个都没有 ⇒ 这条 job 没报过进度**，
#: 这时宁可不画进度条，也不拿 0/N 冒充「跑了但没干成活」。
EMBEDDING_PROGRESS_KEYS = ("done", "embedded", "processed", "total", "pending")


def _embedding_progress_block(summary: dict[str, Any], total_items: Any,
                              started_at: Any, finished_at: Any,
                              status: str,
                              now: datetime.datetime | None = None) -> dict[str, Any] | None:
    """向量化作业的进度：**只认 summary**（它根本不写 `batch_job_items`）。

    worker 写的是 `done / embedded / total / pending / rate_per_hour / eta_seconds`
    （`scripts/embedding_worker.py::_progress` + `_summary_patch`）：
      * `done`     —— 库内「向量新鲜」的镜头数（水位分子）
      * `total`    —— done + pending（水位分母）
      * `embedded` —— **本轮**实际写入的条数（这条 job 自己的产出）
      * `pending`  —— 还没算的条数
    拿 items 计数算出来的必然是 0/N —— 那就是「标了完成但其实一条没干」这种假象的
    唯一来源（卡 t_a3a71ba0：job 7812 有 177771 条向量却显示 0/177771 · 0%）。
    """
    if not any(summary.get(k) is not None for k in EMBEDDING_PROGRESS_KEYS):
        return None
    embedded = _as_int(summary.get("embedded"), _as_int(summary.get("processed")))
    done = _as_int(summary.get("done"), embedded)
    total = max(_as_int(summary.get("total"), _as_int(total_items)), done)
    pending = max(_as_int(summary.get("pending"), 0), 0)
    # 向下取整而不是 round：178155/178203 四舍五入是 100%，会和同一张卡上的
    # 「待处理 48」自相矛盾。只有真的没有待处理时才配 100%。
    pct = int(done * 100.0 / total) if total else 0
    if pending == 0 and done >= total:
        pct = 100
    block: dict[str, Any] = {
        "mode": "embedding",
        "done": done,
        "total": total,
        "pct": max(0, min(pct, 100)),
        "in_flight": 0,
        "pending": pending,
        "failed": 0,
        "embedded": embedded,
        "rate_per_hour": None,
        "eta_seconds": None,
        "elapsed_seconds": None,
    }
    # 速率/ETA 只在 running 时给：收尾后 summary 里的历史速率算不出「还要多久」
    if status == "running":
        rate = summary.get("rate_per_hour")
        if isinstance(rate, (int, float)) and rate > 0:
            block["rate_per_hour"] = round(float(rate), 1)
        eta = summary.get("eta_seconds")
        if isinstance(eta, (int, float)) and eta > 0:
            block["eta_seconds"] = int(eta)
    if not started_at:
        return block
    end = finished_at or now or datetime.datetime.now(datetime.timezone.utc)
    try:
        elapsed = (end - started_at).total_seconds()
    except TypeError:  # 时区不一致（DB 给 aware，本地给 naive）——不猜
        return block
    if elapsed > 0:
        block["elapsed_seconds"] = int(elapsed)
    return block


def _embedding_target_view(summary: dict[str, Any], job: dict[str, Any]) -> tuple[str, str]:
    """向量化作业的 (kicker, label)。别让它顶着「导入任务」的名头出现在队列里。"""
    kind = str(summary.get("embed_kind") or "")
    label = (EMBEDDING_KIND_LABELS.get(kind)
             or str(job.get("up_name") or "").strip()
             or f"任务 #{job.get('id')}")
    return "向量化", label


def _actions_for(status: str, summary: dict[str, Any] | None) -> list[str]:
    """状态 + 作业类型 → 当前**真实可用**的动作（前后端唯一来源）。"""
    table = (EMBEDDING_ACTIONS_BY_STATUS if _is_embedding_summary(summary)
             else ACTIONS_BY_STATUS)
    return list(table.get(status, []))


def _item_reason(item: dict[str, Any]) -> dict[str, str] | None:
    return humanize_error(item.get("error_reason") or "", status=item.get("status"))


def _detail_items(items: list[dict[str, Any]], limit: int = 10) -> dict[str, Any]:
    """给「详情」面板用的条目切片：正在下的 1 条 + 失败 4 条 + 接下来要下的若干条。

    顺序即队列顺序（priority DESC, id ASC）；`position` 由 SQL 的窗口函数算出
    （该条在本任务**全部待下载条目**里的位次），所以点「插队」后能立刻看到 237 → 1。
    """
    downloading = [x for x in items if x.get("status") == "downloading"]
    failed = sorted([x for x in items if x.get("status") == "failed"], key=lambda x: int(x["id"]))
    pending = sorted([x for x in items if x.get("status") == "pending"],
                     key=lambda x: (-int(x.get("priority") or 0), int(x["id"])))

    picked: list[dict[str, Any]] = []
    seen: set[int] = set()

    def take(bucket: list[dict[str, Any]], cap: int) -> None:
        n = 0
        for it in bucket:
            if n >= cap or len(picked) >= limit:
                return
            iid = int(it["id"])
            if iid in seen:
                continue
            seen.add(iid)
            prio = int(it.get("priority") or 0)
            picked.append({
                "item_id": iid,
                "bvid": it.get("bvid"),
                "title": (it.get("title") or it.get("bvid") or "").strip(),
                "status": it.get("status"),
                "priority": prio,
                "bumped": prio > 0,
                "position": it.get("position"),
                "reason": _item_reason(it) if it.get("status") == "failed" else None,
            })
            n += 1

    take(downloading, 1)
    # 顺序即真实队列顺序：正在下 → 待下载（priority DESC, id）→ 失败条目（放最后，
    # 因为它们是「另一个问题」，不该挤在「接下来要下什么」中间）。
    # 插队后该行会立刻出现在「正在下」的下面，用户一眼能看到自己把它提到队首了。
    failed_cap = min(len(failed), 3)
    take(pending, max(limit - 1 - failed_cap, 3))
    take(failed, failed_cap)
    actionable = len(downloading) + len(failed) + len(pending)
    return {
        "items": picked,
        "pending_total": len(pending),
        "failed_total": len(failed),
        "hidden": max(actionable - len(picked), 0),
    }


def _job_view(job: dict[str, Any], raw_counts: dict[str, int],
              first_failed_reason: str | None,
              items: list[dict[str, Any]] | None = None,
              *,
              author: str | None = None,
              current_item: dict[str, Any] | None = None,
              now: datetime.datetime | None = None) -> dict[str, Any]:
    summary = job.get("summary") or {}
    status = job.get("status") or "unknown"
    is_embedding = _is_embedding_summary(summary)
    if is_embedding:
        kicker, label = _embedding_target_view(summary, job)
    else:
        kicker, label = _target_view(job, author, items)
    total = job.get("total_items") or sum(raw_counts.values())
    reason_text = _pick_error_reason(summary, first_failed_reason)
    if reason_text:
        error = humanize_error(reason_text, status=status, is_embedding=is_embedding)
    else:
        # 没有任何原因文本时，用**状态本身**给人话（卡 t_a3a71ba0）：cancelled 是既成
        # 事实，照实说「任务已取消」不是编造原因。前端那句「原因待后端提供」因此
        # 不再是常态文案 —— 它只留给状态也说明不了事的极端情况。
        error = _status_only_error(status, is_embedding=is_embedding)
        if error:
            reason_text = error["title"]
    counts = _map_counts(raw_counts)
    if is_embedding:
        progress = _embedding_progress_block(summary, total, job.get("started_at"),
                                             job.get("finished_at"), status, now)
    else:
        progress = _progress_block(raw_counts, total, job.get("started_at"),
                                   job.get("finished_at"), status, now)
    view: dict[str, Any] = {
        "job_id": job["id"],
        "status": status,
        # `kind`：embedding 作业与导入作业是两种口径，前端据此选文案/计数
        # （空串 = 普通导入作业，保持老契约不变）。
        "kind": EMBEDDING_JOB_KIND if is_embedding else "",
        "target_type": job.get("up_name"),
        "kicker": kicker,
        "target_label": label,
        "up_mid": job.get("up_mid"),
        "started_at": job["started_at"].isoformat() if job.get("started_at") else None,
        "finished_at": job["finished_at"].isoformat() if job.get("finished_at") else None,
        "summary": summary,
        "total_items": total,
        "item_count": sum(raw_counts.values()),
        "counts": counts,
        # 向量化作业的语义计数：**本轮写入**的向量条数（`counts` 那五个键是
        # `batch_job_items` 的状态计数，embedding 没有条目，全是 0）。
        "embedded": (progress or {}).get("embedded") if is_embedding else None,
        "progress": progress,
        "current_item": current_item,
        "error_reason": reason_text,
        "error": error,
        "actions": _actions_for(status, summary),
    }
    if items is not None:
        view["items"] = [_jsonable_item(i) for i in items]
        view["detail"] = _detail_items(items)
    return view


def get_job_status(job_id: int | None = None) -> dict[str, Any]:
    """查询导入排队进度。未指定 job_id 时返回最近 10 个 job 的概要。

    每次查询先静默跑一次 watchdog，保证「worker 已死但 job 还 running」
    在轮询到的一瞬间就被修正，而不是 30 分钟。
    """
    try:
        run_import_watchdog(timeout_minutes=30)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Watchdog trigger error: %s", exc)

    with db.connect() as conn, conn.cursor() as cur:
        if job_id is not None:
            cur.execute(
                """
                SELECT id, up_mid, up_name, total_items, status, started_at,
                       finished_at, summary
                FROM batch_jobs WHERE id = %s
                """,
                (job_id,),
            )
            job = cur.fetchone()
            if not job:
                return {"error": "not_found", "message": f"任务 job_id={job_id} 不存在"}
            cur.execute(
                """
                SELECT id, bvid, title, status, error_reason, asset_id,
                       retry_count, updated_at, priority,
                       CASE WHEN status = 'pending' THEN row_number() OVER (
                             PARTITION BY (status = 'pending')
                             ORDER BY priority DESC, id)
                       END AS position
                FROM batch_job_items WHERE job_id = %s ORDER BY id ASC
                """,
                (job_id,),
            )
            items = cur.fetchall()
            raw_counts: dict[str, int] = {}
            first_failed = None
            current_item = None
            for it in items:
                st = it.get("status") or "unknown"
                raw_counts[st] = raw_counts.get(st, 0) + 1
                if st == "failed" and first_failed is None and it.get("error_reason"):
                    first_failed = it["error_reason"]
            for it in items:  # 正在下的那一条：优先 downloading，其次最近有动作的
                if it.get("status") == "downloading":
                    current_item = {"bvid": it.get("bvid"), "title": it.get("title"),
                                    "status": "downloading"}
                    break
            if current_item is None:
                moved = [i for i in items if i.get("status") not in (None, "pending")]
                if moved:
                    last = max(moved, key=lambda i: int(i["id"]))
                    current_item = {"bvid": last.get("bvid"), "title": last.get("title"),
                                    "status": last.get("status")}
            author = _author_name(cur, job.get("up_mid"))
            return _job_view(job, raw_counts, first_failed, items=items, author=author,
                             current_item=current_item)

        cur.execute(
            """
            SELECT id, up_mid, up_name, total_items, status, started_at,
                   finished_at, summary,
                   (SELECT count(*) FROM batch_job_items
                     WHERE job_id = batch_jobs.id) AS item_count
            FROM batch_jobs ORDER BY id DESC LIMIT 10
            """
        )
        jobs = cur.fetchall()
        ids = [j["id"] for j in jobs]
        counts_by_job: dict[int, dict[str, int]] = {i: {} for i in ids}
        first_failed_by_job: dict[int, str | None] = {i: None for i in ids}
        current_by_job: dict[int, dict[str, Any]] = {}
        detail_by_job: dict[int, list[dict[str, Any]]] = {}
        first_by_job: dict[int, dict[str, Any]] = {}
        author_by_mid: dict[int, str] = {}
        if ids:
            cur.execute(
                """
                SELECT job_id, status, count(*) AS n
                FROM batch_job_items WHERE job_id = ANY(%s::bigint[])
                GROUP BY job_id, status
                """,
                (ids,),
            )
            for r in cur.fetchall():
                counts_by_job.setdefault(int(r["job_id"]), {})[r["status"]] = int(r["n"])
            cur.execute(
                """
                SELECT DISTINCT ON (job_id) job_id, error_reason
                FROM batch_job_items
                WHERE job_id = ANY(%s::bigint[]) AND status = 'failed'
                  AND error_reason IS NOT NULL
                ORDER BY job_id, id
                """,
                (ids,),
            )
            for r in cur.fetchall():
                first_failed_by_job[int(r["job_id"])] = r["error_reason"]
            # 每条任务当前真正在下的那一条（没有 downloading 就退回最近更新的一条终态）
            cur.execute(
                """
                SELECT DISTINCT ON (job_id) job_id, bvid, title, status
                FROM batch_job_items
                WHERE job_id = ANY(%s::bigint[]) AND status <> 'pending'
                ORDER BY job_id,
                         (status = 'downloading') DESC,
                         updated_at DESC NULLS LAST, id DESC
                """,
                (ids,),
            )
            for r in cur.fetchall():
                current_by_job[int(r["job_id"])] = {
                    "bvid": r["bvid"], "title": r["title"], "status": r["status"]}
            # 详情切片：一条 SQL 拿全部可操作条目 + 待下载位次（窗口函数，别在 Python 里数）
            cur.execute(
                """
                SELECT job_id, id, bvid, title, status, error_reason, priority,
                       CASE WHEN status = 'pending' THEN row_number() OVER (
                             PARTITION BY job_id, (status = 'pending')
                             ORDER BY priority DESC, id)
                       END AS position
                FROM batch_job_items
                WHERE job_id = ANY(%s::bigint[])
                  AND status IN ('pending', 'downloading', 'failed')
                ORDER BY job_id,
                         (status = 'downloading') DESC,
                         (status = 'failed') DESC,
                         priority DESC, id
                """,
                (ids,),
            )
            for r in cur.fetchall():
                detail_by_job.setdefault(int(r["job_id"]), []).append(r)
            # 首个条目：任务收的是哪支片（summary 被 worker 覆盖后唯一的身份来源）
            cur.execute(
                """
                SELECT DISTINCT ON (job_id) job_id, bvid, title, status
                FROM batch_job_items
                WHERE job_id = ANY(%s::bigint[])
                ORDER BY job_id, id
                """,
                (ids,),
            )
            for r in cur.fetchall():
                first_by_job[int(r["job_id"])] = dict(r)
            mids = sorted({int(j["up_mid"]) for j in jobs if j.get("up_mid")})
            if mids:
                cur.execute(
                    """
                    SELECT DISTINCT ON (up_mid) up_mid, up_name
                    FROM up_videos
                    WHERE up_mid = ANY(%s::bigint[]) AND coalesce(up_name, '') <> ''
                    ORDER BY up_mid, updated_at DESC NULLS LAST, id DESC
                    """,
                    (mids,),
                )
                for r in cur.fetchall():
                    author_by_mid[int(r["up_mid"])] = r["up_name"]
        return {
            "jobs": [_job_view(j, counts_by_job.get(int(j["id"]), {}),
                               first_failed_by_job.get(int(j["id"])),
                               items=(detail_by_job.get(int(j["id"]))
                                      or ([first_by_job[int(j["id"])]]
                                          if int(j["id"]) in first_by_job else [])),
                               author=author_by_mid.get(int(j.get("up_mid") or 0)),
                               current_item=current_by_job.get(int(j["id"])))
                     for j in jobs]
        }


def _author_name(cur: Any, up_mid: Any) -> str | None:
    """从 up_videos 反查 B 站博主名（面板标题要显示「小鹿Lawrence」而不是 mid）。"""
    try:
        mid = int(up_mid or 0)
    except (TypeError, ValueError):
        return None
    if mid <= 0:
        return None
    cur.execute(
        """
        SELECT up_name FROM up_videos
         WHERE up_mid = %s AND coalesce(up_name, '') <> ''
         ORDER BY updated_at DESC NULLS LAST, id DESC LIMIT 1
        """,
        (mid,),
    )
    row = cur.fetchone()
    return row["up_name"] if row else None


def _jsonable_item(item: dict[str, Any]) -> dict[str, Any]:
    out = dict(item)
    for k, v in out.items():
        if isinstance(v, datetime.datetime):
            out[k] = v.isoformat()
    return out


# ---------------------------------------------------------------------------
# 任务日志（把 worker 的原始 stdout 变成人能读的几行）
# ---------------------------------------------------------------------------
LOG_DIR = REPO_ROOT / "var" / "logs"
LOG_TAIL_BYTES = 256 * 1024
#: 单行最长字符数（超长行是 BBDown/yt-dlp 的原始日志，读不完也没有信息量）
LOG_LINE_MAX = 400
#: 纯进度噪音（yt-dlp 下载条 / BBDown 百分比重绘 / 空行）
LOG_NOISE_RE = re.compile(
    r"^\[download\]\s+\d|^\s*\d{1,3}\.\d%\s+of|ETA|^\s*$|^\s*[|\-/\\]+\s*$"
)


def job_log_path(job_id: int) -> Path:
    return LOG_DIR / f"import_job_{int(job_id)}.log"


def _log_level(text: str) -> str:
    low = text.lower()
    if "traceback" in low or "failed" in low or "error" in low or "失败" in text:
        return "error"
    if "warn" in low or "警告" in text or "跳过" in text:
        return "warn"
    if re.match(r"^\[\d+/\d+\]", text):
        return "step"
    if "完成" in text or "asset_id" in low or "入库" in text:
        return "ok"
    return "info"


def read_job_log(job_id: int, lines: int = 80) -> dict[str, Any]:
    """读 worker 日志尾部并清洗成人话行。

    清洗口径（与 error_reason 同一套底线）：
      * 控制符 / ANSI 颜色全去（BBDown 进度条会吐 \\b 重绘序列）；
      * cookie jar 行打码（日志里也出现过整行 cookie，绝不能经 API 出去）；
      * 纯进度条行（`[download] 12.3% of ...`、`ETA 00:12`）丢弃——它们刷屏且无信息；
      * 单行截到 400 字，避免一屏被一条 JSON 撑爆。
    返回最近 `lines` 条**保留下来的**行，按时间正序（最新在最后）。
    """
    path = job_log_path(job_id)
    if not path.exists():
        return {"job_id": job_id, "exists": False, "lines": [],
                "message": "该任务没有日志文件（可能尚未启动 worker）"}
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size > LOG_TAIL_BYTES:
            fh.seek(size - LOG_TAIL_BYTES)
        raw = fh.read()
    text = raw.decode("utf-8", errors="replace")
    kept: list[dict[str, str]] = []
    for line in _scrub_secrets(text).splitlines():
        line = line.strip()
        if not line or LOG_NOISE_RE.search(line):
            continue
        if line.startswith("<已隐去一条 cookie 记录"):
            continue
        kept.append({"level": _log_level(line), "text": line[:LOG_LINE_MAX]})
    return {
        "job_id": job_id,
        "exists": True,
        "path": str(path),
        "size": size,
        "updated_at": datetime.datetime.fromtimestamp(path.stat().st_mtime).isoformat(),
        "total_kept": len(kept),
        "lines": kept[-max(1, min(int(lines), 200)):],
    }


# ---------------------------------------------------------------------------
# 插队（条目级优先级）
# ---------------------------------------------------------------------------
PRIORITY_JUMP = 100


def set_item_priority(item_id: int, priority: int) -> dict[str, Any]:
    """设置单条的下载优先级；返回它在新队列里的位次（1 = 下一个就下它）。

    只允许在「还能改」的状态上操作：pending（还没下）/ failed（下回重试时插队）。
    已经 ingested/downloading/skipped 的条目改优先级没有任何意义，返回 not_jumpable，
    绝不假装成功——否则用户点完以为插队了，实际什么也没发生。
    """
    prio = PRIORITY_JUMP if int(priority) > 0 else 0
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, job_id, bvid, status FROM batch_job_items WHERE id = %s",
            (item_id,),
        )
        row = cur.fetchone()
        if not row:
            return {"error": "not_found", "message": f"条目 {item_id} 不存在"}
        if row["status"] not in ("pending", "failed"):
            return {"error": "not_jumpable",
                    "message": f"该条已处于 {row['status']}，插队不会改变任何顺序"}
        cur.execute(
            "UPDATE batch_job_items SET priority = %s WHERE id = %s",
            (prio, item_id),
        )
        cur.execute(
            """
            SELECT t.pos FROM (
                SELECT id, row_number() OVER (ORDER BY priority DESC, id) AS pos
                  FROM batch_job_items
                 WHERE job_id = %s AND status = 'pending'
            ) t WHERE t.id = %s
            """,
            (int(row["job_id"]), item_id),
        )
        pos_row = cur.fetchone()
        cur.execute(
            "SELECT count(*) AS n FROM batch_job_items WHERE job_id = %s AND status = 'pending'",
            (int(row["job_id"]),),
        )
        pending_total = int(cur.fetchone()["n"])
        conn.commit()
    position = int(pos_row["pos"]) if pos_row and pos_row["pos"] is not None else None
    return {
        "ok": True,
        "item_id": item_id,
        "job_id": int(row["job_id"]),
        "priority": prio,
        "position": position,
        "pending_total": pending_total,
        "message": (f"已插队，下一个就下它（待下载 {pending_total} 条中排第 1）" if prio
                    else "已取消插队，恢复按发布顺序下载"),
    }
