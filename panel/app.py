"""FastAPI 应用：inspiration-hub 只读 Web 面板。

路由面刻意极小，**全部是 GET**：

| 路由 | 用途 |
|---|---|
| `/`                  | 资产列表页（含统计条与筛选；显示权威标题 + 一级/二级分类） |
| `/shots`             | 镜头网格页（按资产/质量/运动强度/景别/机位/时长/打标筛选，分页）；`?fragment=cards、items、filters` 返回局部 HTML |
| `/api/assets`        | 资产列表 JSON |
| `/api/shots`         | 镜头列表 JSON（分页，支持同一套筛选） |
| `/api/search`        | 关键词检索 JSON（`?q=` + 分类精确筛；给 agent 与面板共用） |
| `/api/stats`         | 统计 JSON |
| `/api/sfx-external/search` | 外部音效检索 JSON（FSD50K 元数据索引进 51,197 条，外链跳 freesound；`?q=`／`labels=`／`license=`／`split=`，limit 默认 24、上限 100） |
| `/api/sfx-external/facets` | 外部音效分面 JSON（labels 前 N / license / split 计数） |
| `/api/sfx-external/stats`  | 外部音效水位 JSON（总数 + 许可分布） |
| `POST /api/import/upload`  | **本地导入**：multipart `files[]`（+ `source?` / `rights?`）→ `202 {job_id,total_items}`（卡 t_51818b68） |
| `POST /api/import/scan`    | **本地导入**：`{path, recursive}` 扫描服务端目录（只允许 `INSP_INCOMING_DIR` 子树）→ `202 {job_id,total_items}` |
| `GET /api/import/jobs/{id}` | 本地导入进度 `{id,status,total_items,done,failed,skipped,error_reason}`（只读、无副作用） |
| `/api/capabilities`  | 能力表 `{ingest,tagging,ai_tagging,preview_worker,whisper,bgm,local_upload,server_scan,gpu,edition,supervisor}`（Lite 版 UI 降级的唯一依据，全部来自真实探测；`ai_tagging`/`preview_worker` 供前端区分「Lite 只做本地预览处理，不做 AI」） |
| `/api/system/info`   | 系统信息（账户页/设置页数据源）：版本 / 构建 / 运行时 / DB 体积 / 磁盘 / 目录 / 行数；**取不到的字段为 null 并列在 `unavailable`**（卡 t_3facc3f3） |
| `/api/session`       | 当前会话（单密码模式）：`auth_mode` / `identity` / `login_at` / `ip` / `session_expires_in`；`login_at` 取自签名令牌的签发时间，旧 cookie 无此字段则为 null（卡 t_3facc3f3） |
| `/health`            | 健康检查 JSON（Homepage siteMonitor 用） |
| `/login`             | 单密码登录页（GET 表单 / POST 提交；**仅当设了 `INSP_LOGIN_PASSWORD`**，否则 404） |
| `POST /logout`       | 登出（清会话 cookie；同上，未启用鉴权时 404） |
| `/thumbs/<id>/<n>.jpg`    | 缩略图（长边 160，网格用） |
| `/keyframes/<id>/<n>.jpg` | 关键帧（**原生长边**，不缩放；放大/给 agent 做仿色参考） |
| `/design-shots/<filename>.jpg` | 网站设计逆向截图（文件名白名单 + 落点断言，防目录穿越） |
| `/static/<name>`     | 仅 `panel/static/` 下的 `.js` / `.css`（同源脚本与样式） |

**鉴权**：设了 `INSP_LOGIN_PASSWORD` 才启用单密码登录（`/login` + `POST /logout`，实现见
`panel/auth.py`）；未设置时中间件整段透传，行为与历史一字不差。
**写路由一律在白名单里显式登记**（唯一正本：`tests/write_routes.py::WRITE_ROUTES`；
`tests/test_web_panel.py` 与 `tests/test_panel_ui.py` 两道守卫都从它 import，
`tests/test_write_routes_single_source.py` 负责拦住「再抄一份」的分叉，卡 t_80165640）：
新增写端点必须去正本登记，否则那条「其余路由只能是 GET/HEAD」的断言会红 —— 这是刻意的，
防止写端点偷偷长出来。
**不发起任何外部网络请求**：页面 CSS 全内联，无 CDN / 无字体 / 无追踪像素；脚本只来自本站 `/static/`。
"""

from __future__ import annotations

import datetime as _dt
import html
import json
import math
import os
import subprocess
import re
import time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs, quote, urlencode

import jinja2
import markupsafe
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware

from . import auth, ci_status, config, db, media, paths, timecode
from . import embedding
from . import importer
from . import job_queue
from . import local_import
from . import search as search_layer
from . import sfx_external
from . import supervisor
# 素材面/隔离位策略正本。别名 `shelf` 是**必需的**，不是风格问题（见上：同名查询参数会遮蔽模块）。
from . import usability as shelf
from . import system_info
from . import tagging
from . import bgm as bgm_module
from . import cutter as cutter_module
from . import design_service
from . import fingerprint as fingerprint_module
from . import gen_api
from . import page_routes
from . import detectors
from . import adjudication as adj
from . import pipeline as pipeline_module

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"

#: 质量状态取值与中文名：**正本在 `panel/usability.py`**（那里同时是库层 CHECK 的词表，
#: 并由 tests/test_usability_gate_t_3bdcc58c.py 与 `pg_constraint` 双向比对）。
#: 面板以前自己抄了一份列表 + 一份中文名，加一个状态就要改两处，漏一处就是
#: 「库里有这个状态、界面上那一档永远 0 条而且没人知道为什么」。
QUALITY_OPTIONS = list(shelf.QUALITY_STATUSES)
BAND_OPTIONS = ["strong", "subtle", "still", "unverified"]

#: `db.list_assets()` 里仅供页面使用的键，`/api/assets` 不输出
_ASSET_PAGE_ONLY_KEYS = frozenset({"local_path", "poster_idx"})

#: 资产质量状态中文名（来自词表正本；未知取值原样显示，不硬编假标签）
QUALITY_LABELS: dict[str, str] = dict(shelf.QUALITY_LABELS)

#: `/shots?fragment=` 允许的局部渲染；其余取值按整页处理
FRAGMENTS = ("cards", "items", "filters")

#: 无限滚动：整页按页（`db.PAGE_SIZE_DEFAULT`），片段按条数
CARDS_FRAGMENT_LIMIT = 48
ITEMS_FRAGMENT_LIMIT = 24

#: 资产「全部画册」每页卡片数（与 db.ASSET_PAGE_SIZE 对齐）
ASSETS_PAGE_SIZE = db.ASSET_PAGE_SIZE

#: 书架专柜每页卡片数（卡 t_5694992a）。17 个博主当前一页放得下（不渲染分页条），
#: 但专柜数量会随收录增长 —— 分页上限现在就钉住，专柜爆量时 277KB 的教训不再重演。
SHELF_PAGE_SIZE = 48

#: `/audio` 每页卡片数（BGM 曲目与本地音效共用一套页大小）。
#: 48 能被 2/3/4/6 列整除，`auto-fill minmax(380px,1fr)` 的末页不留怪缝。
AUDIO_PAGE_SIZE = 48

#: 视图 tab 子路由白名单（URL 契约：/assets/<view>、/shots/<view>）
ASSET_VIEWS: tuple[str, ...] = ("author", "all", "category", "platform", "mine")
SHOT_VIEWS: tuple[str, ...] = ("author", "all", "category", "platform", "favorite", "mine")

#: 视图 tab 的人类可读名（浏览器标签页 title 用）
ASSET_VIEW_LABELS = {
    "author": "按博主专柜",
    "all": "全部画册",
    "category": "按种类专柜",
    "platform": "按平台专柜",
    "mine": "我的素材",
}
SHOT_VIEW_LABELS = {
    "author": "按博主",
    "all": "全部镜头",
    "category": "按种类",
    "platform": "按平台",
    "favorite": "我的收藏",
    "mine": "我的素材",
}

#: `/static/` 允许的后缀 → Content-Type（PNG 供灵感台 IP 头像/favicon 使用）
_STATIC_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
}

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        # style-src 的 `'self'` 是**必需**的，不是宽松（卡 t_5694992a）：
        # 页面 chrome 的 200KB CSS 已从 base.html 内联改成外链
        # `/static/theme.css`（内联让首页 277KB 且完全不可缓存）。CSP 的
        # style-src 一旦出现就**完全接管**样式来源：只写 'unsafe-inline' 时
        # 同源外链样式表会被浏览器直接拒收（这正是本仓历史上全部 CSS 内联的
        # 原因）。`'self' 'unsafe-inline'` = 同源样式表 + 模板内联样式都不变红。
        # script-src 保持只 'self'（不许内联脚本、不许 eval），未放松。
        "default-src 'none'; img-src 'self' data: https:; media-src 'self' https: data:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self' https:; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
}


# --------------------------------------------------------------------------- #
# Jinja 环境
# --------------------------------------------------------------------------- #

def _fmt_dur(value: Any) -> str:
    if value is None:
        return "—"
    seconds = float(value)
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, rest = divmod(seconds, 60)
    return f"{int(minutes)}:{rest:04.1f}"


def _fmt_ts(value: Any) -> str:
    if not isinstance(value, _dt.datetime):
        return "—"
    return value.strftime("%m-%d %H:%M")


def fmt_tc(seconds: Any) -> str:
    """秒 → 时间码 `MM:SS.mmm`；≥ 1 小时为 `HH:MM:SS.mmm`；`None` / 非法值为 `--:--.---`。"""
    placeholder = "--:--.---"
    if seconds is None or isinstance(seconds, bool):
        return placeholder
    try:
        value = seconds if isinstance(seconds, Decimal) else Decimal(str(seconds))
        total_ms = int((value * 1000).to_integral_value(rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, OverflowError):
        return placeholder
    total_ms = max(0, total_ms)
    total_sec, ms = divmod(total_ms, 1000)
    total_min, sec = divmod(total_sec, 60)
    hours, minutes = divmod(total_min, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{sec:02d}.{ms:03d}"
    return f"{minutes:02d}:{sec:02d}.{ms:03d}"


def fmt_tc_range(start: Any, end: Any) -> str:
    """`00:12.480 – 00:16.320`（en dash，两侧各一个空格）。"""
    return f"{fmt_tc(start)} – {fmt_tc(end)}"


def _fmt_num(value: Any) -> str:
    """千分位整数：`15859 → 15,859`。非数字原样转字符串，`None` 为 `—`。"""
    if value is None:
        return "—"
    try:
        return f"{int(round(float(value))):,}"
    except (TypeError, ValueError, OverflowError):
        return str(value)


def _highlight(text: Any, query: str | None) -> markupsafe.Markup:
    """对搜索关键词在文本中进行安全高亮（<mark class="hl">）。非关键词部分严格转义防注入。"""
    if not text:
        return markupsafe.Markup("")
    raw_str = str(text)
    if not query or not str(query).strip():
        return markupsafe.Markup(html.escape(raw_str))
    words = [re.escape(w) for w in str(query).strip().split() if w.strip()]
    if not words:
        return markupsafe.Markup(html.escape(raw_str))
    pattern = re.compile(f"({'|'.join(words)})", re.IGNORECASE)
    parts = pattern.split(raw_str)
    out = []
    for i, part in enumerate(parts):
        if not part:
            continue
        if i % 2 == 1:
            out.append(f'<mark class="hl">{html.escape(part)}</mark>')
        else:
            out.append(html.escape(part))
    return markupsafe.Markup("".join(out))


def build_env(templates_dir: Path | None = None) -> jinja2.Environment:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(templates_dir or TEMPLATES_DIR)),
        autoescape=jinja2.select_autoescape(["html"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["dur"] = _fmt_dur
    env.filters["ts"] = _fmt_ts
    env.filters["num"] = _fmt_num
    env.filters["tc"] = fmt_tc
    env.filters["hl"] = _highlight
    return env


ENV = build_env()


def _static_asset_versions() -> dict[str, str]:
    """用 panel/static/*.js 的 mtime（精确到秒）作为缓存击穿查询参数。

    文件改动后 mtime 变 → HTML 引用 `?v=` 变 → 浏览器不会再吃旧 JS。
    读失败时退回面板版本号，保证模板永远能渲染。
    """
    out: dict[str, str] = {}
    for name in ("app.js", "theme.js", "theme.css"):
        key = name.replace(".", "_")
        path = STATIC_DIR / name
        try:
            out[key] = str(int(path.stat().st_mtime))
        except OSError:
            out[key] = config.VERSION
    return out


def render(template: str, **context: Any) -> str:
    context.setdefault("version", config.VERSION)
    context.setdefault("asset_v", _static_asset_versions())
    return ENV.get_template(template).render(**context)


# --------------------------------------------------------------------------- #
# 参数与序列化辅助
# --------------------------------------------------------------------------- #

def parse_tagged(raw: str | None) -> bool | None:
    """`yes` / `no` / 其他（None）。"""
    if raw is None:
        return None
    value = raw.strip().lower()
    if value in {"yes", "1", "true", "on"}:
        return True
    if value in {"no", "0", "false", "off"}:
        return False
    return None


def parse_int(raw: Any) -> int | None:
    try:
        if raw is None or raw == "":
            return None
        return int(raw)
    except (TypeError, ValueError):
        return None


#: shot_scale / camera / direction 取值的合法形状（词表值形如 `medium-close`、`push-in`、中文词项，外加 `__untagged__`）
_TAG_VALUE_RE = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fff][A-Za-z0-9_.\-\u4e00-\u9fff]{0,47}$")

#: 语义字段最大长度（超过即丢弃）
_SEM_MAX_LEN = 600


#: rhythm 缺数据时的展示回退：motion_band（全量覆盖）→ 节奏档。
#: 这是规则推断不是打标真值；tagger 词表 v3.1 落 rhythm 后真值自动优先。
RHYTHM_BAND_FALLBACK: dict[str, str] = {
    "strong": "快切",
    "subtle": "匀速",
    "still": "静帧",
    "unverified": "",
}

#: `taxonomies` 读不到时的退避（秒），避免每个镜头都等一次连接超时
_LABELS_BACKOFF_SEC = 30.0
_labels_retry_at = 0.0


def _labels() -> dict[tuple[str, str], str]:
    """中文词表；读库失败时退回空表（调用方用原值兜底），短时间内不再重试。"""
    global _labels_retry_at
    if time.monotonic() < _labels_retry_at:
        return {}
    try:
        return db.taxonomy_labels()
    except Exception:  # noqa: BLE001
        _labels_retry_at = time.monotonic() + _LABELS_BACKOFF_SEC
        return {}


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (_dt.datetime, _dt.date)):
        return value.isoformat()
    if isinstance(value, _dt.timedelta):
        return value.total_seconds()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def _asset_name(row: dict[str, Any], asset_id: int) -> str:
    """资产展示名：权威标题 > 文件名 > 「资产 #id」。

    用户原话：「目前只在每一张图片下面把视频的标题放到里面了」——但那串是
    `UPCOLLECT-<bvid>.mp4` 之类的文件名，不是标题。现在优先用 `assets.title`
    （来自 up_videos / batch_job_items），镜头卡片下面显示的就是真正的视频标题。
    """
    title = row.get("asset_title") or row.get("title")
    if isinstance(title, str) and len(title.strip()) >= 4:
        return title.strip()
    local_path = row.get("local_path")
    if isinstance(local_path, str) and local_path.strip():
        name = local_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if name:
            return name
    return f"资产 #{asset_id}"


def _clean_sem(raw: Any, *, collapse_newlines: bool = False) -> str | None:
    """清洗单条语义标注：去首尾空白；画面文字内嵌换行塌缩为单空格；空串或超过 600 字符丢弃。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if collapse_newlines:
        text = re.sub(r"[\r\n]+", " ", text).strip()
    if not text or len(text) > _SEM_MAX_LEN:
        return None
    return text


def shot_json(
    row: dict[str, Any], labels: dict[tuple[str, str], str] | None = None
) -> dict[str, Any]:
    """镜头行 → JSON（顺序固定，便于人眼扫读）。

    前 14 个键是 v0.1 的既有键（不改名不删除）；其后是 v0.2 为画幅墙追加的展示字段。
    `labels` 是 `{(kind, value): 中文}`，缺省时读词表缓存（读不到则用原值）。
    """
    asset_id = int(row["asset_id"])
    idx = int(row["idx"])
    if labels is None:
        labels = _labels()
    band = row.get("motion_band")
    camera = row.get("camera")
    scale = row.get("shot_scale")
    frame_desc = _clean_sem(row.get("frame_desc"))
    subject = _clean_sem(row.get("subject"))
    mood = _clean_sem(row.get("mood"))
    color_tone = _clean_sem(row.get("color_tone"))
    onscreen_text = _clean_sem(row.get("onscreen_text"), collapse_newlines=True)
    rhythm = _clean_sem(row.get("rhythm"))
    rhythm_note = _clean_sem(row.get("rhythm_note"))
    # rhythm 全库暂无 tagger 产出（词表 v3 无该维度，tags->>'rhythm' 0 条）。
    # 展示层用全量覆盖的 motion_band 推导「节奏档」回退；tagger v3.1 落了
    # rhythm 数据后真值自动优先，本表即让位。unverified 不猜，留空。
    if rhythm:
        rhythm_label = db.RHYTHM_LABELS.get(rhythm, rhythm)
    else:
        rhythm_label = RHYTHM_BAND_FALLBACK.get(band or "", "")
    # 分类：镜头级 tags 优先（混发视频能覆盖资产级），没有就用资产级
    subject_class = row.get("subject_class") or row.get("asset_subject_class")
    subject_subclass = row.get("subject_subclass") or row.get("asset_subject_subclass")
    media_type = row.get("media_type") or row.get("asset_media_type")
    local_path = row.get("local_path")
    local_abs = local_path if isinstance(local_path, str) and local_path != "" else None
    keyframe_abs = os.fspath(config.KEYFRAME_ROOT / str(asset_id) / f"{idx}.jpg")
    return {
        "shot_id": int(row["shot_id"]),
        "asset_id": asset_id,
        "idx": idx,
        "dur_sec": _jsonable(row.get("dur_sec")),
        "start_sec": _jsonable(row.get("start_sec")),
        "end_sec": _jsonable(row.get("end_sec")),
        "motion_band": band,
        "motion_value": _jsonable(row.get("motion_value")),
        "camera": camera,
        "shot_scale": scale,
        "quality_status": row.get("quality_status"),
        "reject_reason": row.get("reject_reason"),
        "reject_code": shelf.reason_code(row.get("reject_reason")),
        "tagged": bool(camera),
        "thumb_url": paths.thumb_url(asset_id, idx),
        "keyframe_url": paths.keyframe_url(asset_id, idx),
        "is_favorite": bool(row.get("is_favorite")),
        "favorited_at": _jsonable(row.get("favorited_at")),
        "fps": _jsonable(row.get("fps")),
        # ---- v0.2 展示字段
        "tc_in": fmt_tc(row.get("start_sec")),
        "tc_out": fmt_tc(row.get("end_sec")),
        "tc_range": fmt_tc_range(row.get("start_sec"), row.get("end_sec")),
        "asset_name": _asset_name(row, asset_id),
        "band_label": db.MOTION_BAND_LABELS.get(band or "unverified", band or "未验证"),
        "scale_label": labels.get(("shot_scale", scale), scale) if scale else "",
        "camera_label": labels.get(("camera", camera), camera) if camera else "",
        # 声称固定机位（static）但实测运动强（strong）：运镜门里的 WARN 情形，给人复核
        "motion_warning": camera == "static" and band == "strong",
        "dur_label": _fmt_dur(row.get("dur_sec")),
        "frame_desc": frame_desc,
        "subject": subject,
        "mood": mood,
        "color_tone": color_tone,
        "onscreen_text": onscreen_text,
        "rhythm": rhythm,
        "rhythm_label": rhythm_label,
        # ---- 色调（schema/027）：`hue_bucket` 是整镜色调（面积主色派生，灰片一律
        # neutral）；`key_hue_bucket` 是显著色（灰底上那块显眼的色）；`color_presence`
        # 是色板里色度>40 的面积占比，用来区分「整体彩色」与「灰底一点色」。
        "dominant_hex": row.get("dominant_hex"),
        "key_hex": row.get("key_hex"),
        "hue_bucket": row.get("hue_bucket"),
        "key_hue_bucket": row.get("key_hue_bucket"),
        "color_presence": _jsonable(row.get("color_presence")),
        "rhythm_note": rhythm_note,
        "local_abs": local_abs,
        "keyframe_abs": keyframe_abs,
        # ---- v0.3 分类与检索增强字段：
        "subject_class": subject_class,
        "subject_label": labels.get(("subject_class", subject_class), subject_class) if subject_class else "",
        "subject_subclass": subject_subclass,
        "subclass_label": (labels.get(("subject_subclass", subject_subclass), subject_subclass)
                           if subject_subclass else ""),
        "media_type": media_type,
        "media_label": labels.get(("media_type", media_type), media_type) if media_type else "",
        "description": _clean_sem(row.get("description") or row.get("frame_desc")),
        "frame": frame_desc,
        "source_video": local_abs,
        "keyframe": paths.keyframe_url(asset_id, idx),
        "thumb": paths.thumb_url(asset_id, idx),
        "title": row.get("title") or row.get("asset_title") or _asset_name(row, asset_id),
        "bvid": row.get("bvid"),
        "author": row.get("author") or "未知博主",
        "platform": (
            "bilibili"
            if (row.get("bvid") or "bilibili" in (row.get("origin_url") or ""))
            else ("youtube" if "youtube" in (row.get("origin_url") or "") or "youtu.be" in (row.get("origin_url") or "") else "local")
        ),
        "has_person": row.get("has_person"),
        "face_count": row.get("face_count"),
        "usability": row.get("usability"),
        # ---- 逐镜头双通道提示词（JoyCaption 摄影稠密反推 + ShareGPT4Video 时序动力学）
        "prompt_image": row.get("prompt_image") or (row.get("tags") or {}).get("prompt_image") if isinstance(row.get("tags"), dict) else row.get("prompt_image"),
        "prompt_video": row.get("prompt_video") or (row.get("tags") or {}).get("prompt_video") if isinstance(row.get("tags"), dict) else row.get("prompt_video"),
    }


# --------------------------------------------------------------------------- #
# 筛选状态与 URL（db 层不拼 URL，全部在这里）
# --------------------------------------------------------------------------- #

def _collect_filters(
    asset_id: Any = None,
    quality_status: Any = None,
    motion_band: Any = None,
    tagged: Any = None,
    shot_scale: list[str] | None = None,
    camera: list[str] | None = None,
    dur_min: Any = None,
    dur_max: Any = None,
    tag_state: Any = None,
    direction: list[str] | None = None,
    q: Any = None,
    sort: Any = None,
    subject_class: list[str] | None = None,
    subject_subclass: list[str] | None = None,
    media_type: list[str] | None = None,
    mood: list[str] | None = None,
    mood_primary: list[str] | None = None,
    usability: list[str] | None = None,
    hue_bucket: list[str] | None = None,
    view: str | None = None,
    shelf: str | None = None,
    author: str | None = None,
    platform: str | None = None,
    is_favorite: Any = None,
    usable_only: Any = None,
    show_rejected: Any = None,
    search_mode: str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """原始查询参数 → 规整后的筛选字典（键同 `db.list_shots`）。非法值一律降级为不过滤。"""

    raw_mode = str(search_mode or mode or "keyword").strip().lower()
    clean_search_mode = raw_mode if raw_mode in ("keyword", "semantic", "hybrid") else "keyword"

    def tag_values(values: list[str] | None) -> list[str]:
        return [v.strip() for v in (values or []) if _TAG_VALUE_RE.match(v.strip())]

    state = tag_state.strip().lower() if isinstance(tag_state, str) else None
    author_clean = author.strip() if isinstance(author, str) and author.strip() else None
    platform_clean = platform.strip().lower() if isinstance(platform, str) and platform.strip() else None
    # 视图模式：未指定时默认为 author（按博主专柜）。
    # 当带 asset_id 或 q 搜索时，自动保持 all 镜头墙视图。
    if view and isinstance(view, str) and view.strip().lower() in (
            "category", "author", "platform", "favorite", "all", "mine"):
        view_clean = view.strip().lower()
    elif parse_int(asset_id) is not None or (isinstance(q, str) and q.strip()):
        view_clean = "all"
    else:
        view_clean = "author"
    shelf_clean = shelf.strip() if isinstance(shelf, str) and shelf.strip() else None

    # 书架下钻自动联动过滤
    sub_classes = tag_values(subject_class)
    if view_clean == "category" and shelf_clean and not sub_classes:
        sub_classes = [shelf_clean]
    if view_clean == "author" and shelf_clean and not author_clean:
        author_clean = shelf_clean
    if view_clean == "platform" and shelf_clean and not platform_clean:
        platform_clean = shelf_clean

    is_fav_bool = None
    if is_favorite is not None:
        if isinstance(is_favorite, str):
            is_fav_bool = is_favorite.strip().lower() in ("true", "1", "yes")
        elif isinstance(is_favorite, bool):
            is_fav_bool = is_favorite
    if view_clean == "favorite" and is_fav_bool is None:
        is_fav_bool = True

    f = db.normalize_filters(
        asset_id=parse_int(asset_id),
        quality_status=quality_status or None,
        motion_band=motion_band or None,
        tagged=parse_tagged(tagged),
        shot_scale=tag_values(shot_scale),
        camera=tag_values(camera),
        direction=tag_values(direction),
        subject_class=sub_classes,
        subject_subclass=tag_values(subject_subclass),
        media_type=tag_values(media_type),
        mood=tag_values(mood),
        mood_primary=tag_values(mood_primary),
        usability=tag_values(usability),
        # 桶名白名单的校验在 `db.normalize_filters` 里做（`_clean_hue_bucket`），
        # 这里原样透传：非法桶名会被丢弃而不是变成空结果。
        hue_bucket=hue_bucket,
        dur_min=dur_min,
        dur_max=dur_max,
        tag_state=state,
        q=q,
        sort=sort,
        view=view_clean,
        author=author_clean,
        platform=platform_clean,
        is_favorite=is_fav_bool,
        # 素材面开关：None = 没传 → 由服务端决定默认（卡 t_fd79a057 起默认 OFF = 全库）。
        # 传了就必须落到字典里，`?usable_only=1` 之后切视图/翻页要靠它保持档位。
        usable_only=usable_only,
        show_rejected=show_rejected,
    )
    f["cabinet"] = "mine" if view_clean == "mine" else None
    if f["dur_min"] is not None and f["dur_max"] is not None and f["dur_min"] > f["dur_max"]:
        f["dur_min"], f["dur_max"] = f["dur_max"], f["dur_min"]
    f["view"] = view_clean
    f["shelf"] = shelf_clean
    f["search_mode"] = clean_search_mode
    return f


def _is_filtered(f: dict[str, Any]) -> bool:
    """有没有「人主动收窄过」。三个有语义默认值的布尔必须豁免。

    `False not in (None, [], "")` 是成立的 —— 所以把 `include_generated`（缺省 False，
    卡 t_2096011b 带进来的既有缺陷）或素材面开关算进来，会让这个函数**永远返回 True**，
    于是页面上「已筛选」的样式/清空按钮在默认态就一直挂着。
    """
    exempt = {"sort", "view", "cabinet", "include_generated",
              shelf.PARAM_USABLE, shelf.PARAM_SHOW_REJECTED,
              "search_mode", "mode"}
    return any(
        k not in exempt and v not in (None, [], "")
        for k, v in f.items()
    )


def _with(f: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """复制筛选字典并改几个键（列表也复制，避免串改原值）。"""
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in f.items()}
    out.update(changes)
    return out


def _num_text(value: float) -> str:
    return f"{value:g}"


def _url_filters(f: dict[str, Any]) -> dict[str, Any]:
    """筛选字典 → URL 参数（固定顺序；空值不出现；`tagged` 回写成 yes/no）。

    URL 契约：`view` 不再是 query 参数，它承载在子路由路径里
    （`/shots/<view>`、`/assets/<view>`）——这里刻意不输出 view。
    """
    params: dict[str, Any] = {}
    if f.get("shelf"):
        params["shelf"] = f["shelf"]
    if f.get("author"):
        params["author"] = f["author"]
    if f.get("platform"):
        params["platform"] = f["platform"]
    if f.get("q"):
        params["q"] = f["q"]
    if f.get("sort") and f["sort"] != "relevance":
        params["sort"] = f["sort"]
    if f["asset_id"] is not None:
        params["asset_id"] = f["asset_id"]
    if f["quality_status"]:
        params["quality_status"] = f["quality_status"]
    if f["motion_band"]:
        params["motion_band"] = f["motion_band"]
    if f["tagged"] is not None:
        params["tagged"] = "yes" if f["tagged"] else "no"
    if f["shot_scale"]:
        params["shot_scale"] = list(f["shot_scale"])
    if f["camera"]:
        params["camera"] = list(f["camera"])
    if f["direction"]:
        params["direction"] = list(f["direction"])
    if f.get("subject_class"):
        params["subject_class"] = list(f["subject_class"])
    if f.get("subject_subclass"):
        params["subject_subclass"] = list(f["subject_subclass"])
    if f.get("media_type"):
        params["media_type"] = list(f["media_type"])
    if f.get("mood"):
        params["mood"] = list(f["mood"])
    if f.get("mood_primary"):
        params["mood_primary"] = list(f["mood_primary"])
    if f.get("usability"):
        params["usability"] = list(f["usability"])
    if f.get("hue_bucket"):
        # 色相桶进 URL：翻页/排序/切视图时筛选不能掉。多值用重复参数
        # （`hue_bucket=red&hue_bucket=blue`），与前端 chip 的写法一致。
        params["hue_bucket"] = list(f["hue_bucket"])
    if f["dur_min"] is not None:
        params["dur_min"] = _num_text(f["dur_min"])
    if f["dur_max"] is not None:
        params["dur_max"] = _num_text(f["dur_max"])
    if f["tag_state"]:
        params["tag_state"] = f["tag_state"]
    # ── 素材面两个开关：**只在偏离默认时才进 URL**（卡 t_3bdcc58c / t_fd79a057）─────
    # 默认档（全库、隔离位隐藏）就是产品默认，写进 URL 只会让链接变长且难分享；
    # 一旦用户显式改动，参数必须进 URL 并**在切视图/翻页/排序时被带下去** ——
    # 这条是「显式只看可用可分享可复现」的实现层证据（漏一个键就是翻页后偷偷回到默认）。
    #
    # 卡 t_fd79a057 翻档后：默认 = 全库 ⇒ 「只看可用」要带 `usable_only=1`；
    # 反过来 `INSP_USABLE_GATE=1` 的部署里默认是 ON，那时「看全库」才带 `usable_only=0`。
    # 判据是「当前档位 != 服务端默认档」，不是写死某个值 —— 否则 env 退路一开，
    # 每个链接都会拖着一个等于默认值的键。
    #
    # ⚠ 必须过 `normalize_toggle` 再判，不能直接 `if f[...]`：这里的 f 有两个来源，
    # 面板请求走 `db.normalize_filters()`（已经是 bool），而 `_decorate_facets()` 造切换
    # 链接时是 `_with(f, usable_only="1")` 直接把**原始查询参数**塞进来。字符串 "0" 是
    # truthy —— 直接判真就会把「看全库」的链接生成成 `/shots/all`（实测踩过：点一下
    # 确实回到了全库数字，但链接里没有参数，用户复制/分享/翻页立刻丢档位）。
    gate_default = shelf.gate_default_on()
    usable_on = shelf.normalize_toggle(f.get(shelf.PARAM_USABLE), default=gate_default)
    if usable_on != gate_default:
        params[shelf.PARAM_USABLE] = "1" if usable_on else "0"
    if shelf.normalize_toggle(f.get(shelf.PARAM_SHOW_REJECTED), default=False):
        params[shelf.PARAM_SHOW_REJECTED] = "1"
    if f.get("search_mode") and f["search_mode"] != "keyword":
        params["search_mode"] = f["search_mode"]
    return params


def _active_chips(f: dict[str, Any], labels: dict[tuple[str, str], str]) -> list[dict[str, str]]:
    """生成已选条件芯片列表（用于在页面顶部显示带 × 的可移除标签）。"""
    chips: list[dict[str, str]] = []
    if f.get("q"):
        chips.append({
            "key": "q",
            "value": f["q"],
            "label": markupsafe.Markup("搜索: &quot;") + markupsafe.escape(f["q"]) + markupsafe.Markup("&quot;"),
        })
    if f.get("author") and (f.get("view") != "author" or not f.get("shelf")):
        chips.append({"key": "author", "value": f["author"], "label": f"博主: {f['author']}"})
    if f.get("platform") and (f.get("view") != "platform" or not f.get("shelf")):
        p_label = {"bilibili": "B站", "youtube": "YouTube", "local": "本地/其它"}.get(f["platform"], f["platform"])
        chips.append({"key": "platform", "value": f["platform"], "label": f"平台: {p_label}"})
    if f.get("motion_band"):
        band_name = db.MOTION_BAND_LABELS.get(f["motion_band"], f["motion_band"])
        chips.append({"key": "motion_band", "value": f["motion_band"], "label": f"运动: {band_name}"})
    if f.get("dur_min") is not None or f.get("dur_max") is not None:
        lo = f"{f['dur_min']:g}" if f.get("dur_min") is not None else "0"
        hi = f"{f['dur_max']:g}" if f.get("dur_max") is not None else "20"
        chips.append({"key": "dur", "value": f"{lo},{hi}", "label": f"时长: {lo}–{hi}s"})
    for v in f.get("shot_scale") or []:
        lbl = "未打标" if v == db.UNTAGGED else labels.get(("shot_scale", v), v)
        chips.append({"key": "shot_scale", "value": v, "label": f"景别: {lbl}"})
    for v in f.get("camera") or []:
        lbl = "未打标" if v == db.UNTAGGED else labels.get(("camera", v), v)
        chips.append({"key": "camera", "value": v, "label": f"机位: {lbl}"})
    for v in f.get("direction") or []:
        lbl = "未打标" if v == db.UNTAGGED else (labels.get(("subject_class", v)) or labels.get(("direction", v), v))
        chips.append({"key": "direction", "value": v, "label": f"方向: {lbl}"})
    for v in f.get("subject_class") or []:
        if f.get("view") == "category" and f.get("shelf") == v:
            continue  # 面包屑已显示专柜名，避免冗余
        lbl = labels.get(("subject_class", v), v)
        chips.append({"key": "subject_class", "value": v, "label": f"方向: {lbl}"})
    for v in f.get("subject_subclass") or []:
        lbl = labels.get(("subject_subclass", v), v)
        chips.append({"key": "subject_subclass", "value": v, "label": f"子类: {lbl}"})
    for v in f.get("mood") or []:
        chips.append({"key": "mood", "value": v, "label": f"情绪: {v}"})
    for v in f.get("mood_primary") or []:
        lbl = "未打标" if v == db.UNTAGGED else labels.get(("mood_primary", v), v)
        chips.append({"key": "mood_primary", "value": v, "label": f"主情绪: {lbl}"})
    for v in f.get("usability") or []:
        lbl = "未打标" if v == db.UNTAGGED else labels.get(("usability", v), v)
        chips.append({"key": "usability", "value": v, "label": f"可用性: {lbl}"})
    if f.get("tag_state"):
        chips.append({
            "key": "tag_state",
            "value": f["tag_state"],
            "label": "打标: 已打标" if f["tag_state"] == "any" else "打标: 未打标",
        })
    if f.get("asset_id") is not None:
        chips.append({"key": "asset_id", "value": str(f["asset_id"]), "label": f"资产 #{f['asset_id']}"})
    if f.get("sort") and f["sort"] != "relevance":
        chips.append({"key": "sort", "value": f["sort"], "label": f"排序: {db.SORT_LABELS.get(f['sort'], f['sort'])}"})
    return chips


def _query_string(f: dict[str, Any]) -> str:
    return urlencode(_url_filters(f), doseq=True)


def _shots_url(f: dict[str, Any]) -> str:
    """镜头页地址：视图在路径里（/shots/<view>），query 只放筛选项。"""
    qs = _query_string(f)
    base = view_path("shots", f.get("view"))
    return f"{base}?{qs}" if qs else base


def _toggle(values: list[str], value: str) -> list[str]:
    return [v for v in values if v != value] if value in values else [*values, value]


def _recompute_band_shares(bands: list[dict[str, Any]]) -> None:
    """按四档自身计数重算占比（不含「全部」），四档之和为 100。"""
    band_total = sum(max(0, int(item.get("count") or 0)) for item in bands)
    if band_total <= 0:
        for item in bands:
            item["share"] = 0.0
        return
    shares = [round(max(0, int(item.get("count") or 0)) * 100.0 / band_total, 1) for item in bands]
    diff = round(100.0 - sum(shares), 1)
    if diff and shares:
        max_idx = max(range(len(bands)), key=lambda i: int(bands[i].get("count") or 0))
        shares[max_idx] = round(shares[max_idx] + diff, 1)
    for item, share in zip(bands, shares):
        item["share"] = share


def _decorate_facets(facets: dict[str, Any], f: dict[str, Any]) -> dict[str, Any]:
    """给 `db.facets()` 的结果补上 URL（点一下 = 在当前筛选上切换这一项，`page` 归 1）。"""
    facets["motion_all_url"] = _shots_url(_with(f, motion_band=None))
    # ── 素材面闸门与隔离位的两个切换链接（卡 t_3bdcc58c / t_fd79a057）───────────
    # 切换链接必须是**当前筛选之上**的切换，而不是回首页：否则用户切档
    # 就把自己筛出来的条件弄丢了，那就不是「无损可逆」。
    # 默认档 = 全库 ⇒ `all_shots_url` 不带参数（`usable_only=0` 在默认 OFF 下等于默认值，
    # `_url_filters` 会把它吃掉）；`usable_url` 显式带 `usable_only=1`。
    facets[shelf.PARAM_USABLE] = shelf.normalize_toggle(
        f.get(shelf.PARAM_USABLE), default=shelf.gate_default_on())
    facets[shelf.PARAM_SHOW_REJECTED] = bool(f.get(shelf.PARAM_SHOW_REJECTED))
    facets["usable_url"] = _shots_url(_with(f, **{shelf.PARAM_USABLE: "1"}))
    facets["all_shots_url"] = _shots_url(_with(f, **{shelf.PARAM_USABLE: "0"}))
    facets["show_rejected_url"] = _shots_url(_with(f, **{shelf.PARAM_SHOW_REJECTED: "1"}))
    facets["hide_rejected_url"] = _shots_url(_with(f, **{shelf.PARAM_SHOW_REJECTED: None}))
    facets["keyword_mode_url"] = _shots_url(_with(f, search_mode="keyword", mode=None))
    facets["semantic_mode_url"] = _shots_url(_with(f, search_mode="semantic", mode=None))
    facets["gate"] = shelf.shelf_status()
    _recompute_band_shares(facets["motion_bands"])
    for item in facets["motion_bands"]:
        target = None if item["active"] else item["value"]
        item["url"] = _shots_url(_with(f, motion_band=target))
    for key, facet_key in (
        ("shot_scale", "shot_scales"),
        ("camera", "cameras"),
        ("direction", "directions"),
        ("usability", "usabilities"),
        ("mood_primary", "moods_primary"),
    ):
        for item in facets.get(facet_key) or []:
            item["url"] = _shots_url(_with(f, **{key: _toggle(f[key], item["value"])}))
    for item in facets["tag_states"]:
        item["url"] = _shots_url(_with(f, tag_state=item["value"] or None))
    for item in facets["assets"]:
        target = None if item["active"] else item["value"]
        item["url"] = _shots_url(_with(f, asset_id=target))
    facets["scale_selected_n"] = len(f["shot_scale"])
    facets["camera_selected_n"] = len(f["camera"])
    facets["direction_selected_n"] = len(f["direction"])
    facets["usability_selected_n"] = len(f.get("usability") or [])
    facets["mood_primary_selected_n"] = len(f.get("mood_primary") or [])
    return facets


def _filters_context(f: dict[str, Any]) -> dict[str, Any]:
    """模板用的筛选回显。既有键（asset_id / quality_status / motion_band / tagged）保持字符串。"""
    return {
        "q": f.get("q") or "",
        "sort": f.get("sort") or "relevance",
        "view": f.get("view") or "author",
        "shelf": f.get("shelf") or "",
        "author": f.get("author") or "",
        "platform": f.get("platform") or "",
        "asset_id": str(f["asset_id"]) if f["asset_id"] is not None else "",
        "quality_status": f["quality_status"] or "",
        "motion_band": f["motion_band"] or "",
        "tagged": "" if f["tagged"] is None else ("yes" if f["tagged"] else "no"),
        "shot_scale": list(f["shot_scale"]),
        "camera": list(f["camera"]),
        "direction": list(f["direction"]),
        "subject_class": list(f.get("subject_class") or []),
        "subject_subclass": list(f.get("subject_subclass") or []),
        "media_type": list(f.get("media_type") or []),
        "mood": list(f.get("mood") or []),
        "mood_primary": list(f.get("mood_primary") or []),
        "usability": list(f.get("usability") or []),
        "tag_state": f["tag_state"] or "",
        # 素材面档位回显。模板读这两个键必须带 `is defined` 兜底（面板 .py 不热加载，
        # 只改模板会跑到「新模板 + 旧 handler」的中间态上渲染出空值）。
        "usable_only": bool(f.get(shelf.PARAM_USABLE, shelf.gate_default_on())),
        "show_rejected": bool(f.get(shelf.PARAM_SHOW_REJECTED, False)),
        "search_mode": f.get("search_mode") or "keyword",
        # 滑块无筛选时回到全范围（0 – 20 秒）
        "dur_min": _num_text(f["dur_min"]) if f["dur_min"] is not None else "0",
        "dur_max": _num_text(f["dur_max"]) if f["dur_max"] is not None else "20",
        "scale_label": "景别",
        "camera_label": "机位",
        "direction_label": "内容方向",
        "asset_label": f"资产 #{f['asset_id']}" if f["asset_id"] is not None else "全部资产",
    }


def _page_urls(base: str, filters: dict[str, Any], page: int, pages: int) -> tuple[str | None, str | None]:
    def build(target: int) -> str:
        params = {k: v for k, v in filters.items() if v not in (None, "", [])}
        params["page"] = target
        return f"{base}?{urlencode(params, doseq=True)}"

    prev_url = build(page - 1) if page > 1 else None
    next_url = build(page + 1) if page < pages else None
    return prev_url, next_url


def _audio_pager_urls(
    query: dict[str, Any], key: str, page: int, pages: int
) -> tuple[str | None, str | None]:
    """/audio 的服务端分页链接（零 JS：模板直出 <a href>）。

    `key` 是本次要翻的页码参数名（`page` 管 BGM、`sfx_page` 管本地音效），
    其余 query 参数原样保留 —— 两个页码互不干扰，翻 BGM 不会把 sfx_page 弄丢。
    首/末页返回 None，模板据此渲染 aria-disabled 的 <span>（无 href 的死链）。
    """

    def build(target: int) -> str:
        params = {k: v for k, v in query.items() if k != key and v not in (None, "")}
        params[key] = str(target)
        return f"/audio?{urlencode(params)}"

    prev_url = build(page - 1) if page > 1 else None
    next_url = build(page + 1) if page < pages else None
    return prev_url, next_url


def view_path(kind: str, view: str | None) -> str:
    """视图 tab 的子路由绝对路径（URL 契约：/assets/<view>、/shots/<view>）。

    kind 只能是 "assets" / "shots"；非法 view 回落到该 kind 的默认视图（author）。
    只产出路径，query 由调用方自行拼接。
    """
    allowed = ASSET_VIEWS if kind == "assets" else SHOT_VIEWS
    v = (view or "").strip().lower()
    return f"/{kind}/{v if v in allowed else 'author'}"


def _assets_url(
    quality_status: str, motion_band: str, tagged: str, view: str = "all", q: str = ""
) -> str:
    """资产页筛选地址（空值不出现）；view 走子路由路径，不再进 query。

    `q` 必须跟着走（卡 t_51d0eaf2）：先搜索、再点质量/运动/打标档位时，
    丢掉 q 等于把用户刚敲的关键词静默清空 —— 页面看起来「筛选生效了」，
    其实换成了另一套结果集。
    """
    params = {
        k: v
        for k, v in (
            ("q", q),
            ("quality_status", quality_status),
            ("motion_band", motion_band),
            ("tagged", tagged),
        )
        if v
    }
    base = view_path("assets", view)
    return f"{base}?{urlencode(params)}" if params else base


def _assets_facets(stats: dict[str, Any], current: dict[str, str]) -> dict[str, Any]:
    """资产页筛选栏的分面：质量 / 运动强度 / 打标状态。点一下 = 切换该维度，其余维度保持。"""

    def url(**changes: str) -> str:
        merged = {**current, **changes}
        return _assets_url(
            merged["quality_status"],
            merged["motion_band"],
            merged["tagged"],
            view=merged.get("view") or "all",
            q=merged.get("q") or "",
        )

    # 质量状态：固定顺序，库里出现的未知状态追加在后面
    quality_counts = {r["status"]: int(r["count"]) for r in stats.get("quality_status", [])}
    statuses = [*QUALITY_OPTIONS, *(k for k in quality_counts if k not in QUALITY_OPTIONS)]
    quality = [
        {
            "value": "",
            "label": "全部",
            "count": sum(quality_counts.values()),
            "active": not current["quality_status"],
            "url": url(quality_status=""),
        }
    ]
    for value in statuses:
        active = current["quality_status"] == value
        quality.append(
            {
                "value": value,
                "label": QUALITY_LABELS.get(value, value),
                "count": quality_counts.get(value, 0),
                "active": active,
                "url": url(quality_status="" if active else value),
            }
        )

    # 运动强度：形状同镜头页
    band_counts = {r["band"]: int(r["count"]) for r in stats.get("motion_bands", [])}
    motion_total = sum(band_counts.get(v, 0) for v in db.MOTION_BAND_LABELS)
    motion_bands = []
    for value, label in db.MOTION_BAND_LABELS.items():
        count = band_counts.get(value, 0)
        active = current["motion_band"] == value
        motion_bands.append(
            {
                "value": value,
                "label": label,
                "count": count,
                "share": 0.0,
                "active": active,
                "url": url(motion_band="" if active else value),
            }
        )
    _recompute_band_shares(motion_bands)

    # 打标状态（camera 语义，与 `tagged` 参数一致）
    total_shots = int(stats.get("total_shots") or 0)
    camera_tagged = int(stats.get("camera_tagged") or 0)
    tagged = [
        ("", "全部", total_shots),
        ("yes", "已打标", camera_tagged),
        ("no", "未打标", total_shots - camera_tagged),
    ]
    return {
        "quality": quality,
        "motion_total": motion_total,
        "motion_all_url": url(motion_band=""),
        "motion_bands": motion_bands,
        "tagged": [
            {
                "value": value,
                "label": label,
                "count": count,
                "active": current["tagged"] == value,
                "url": url(tagged=value),
            }
            for value, label, count in tagged
        ],
    }


def _enrich_asset(row: dict[str, Any]) -> dict[str, Any]:
    """资产行补上展示字段：标题 / 语义打标百分比 / 质量中文名 / 分类中文名。

    标题优先用 `assets.title`（来自 up_videos / batch_job_items 的权威标题）——
    这正是用户说的「语义信息没有地方看」的修复：面板上直接看到视频标题与内容方向，
    而不是一串 `UPCOLLECT-<bvid>.mp4`。
    """
    local_path = row.get("local_path")
    name = Path(str(local_path)).name if local_path else ""
    shot_count = int(row.get("shot_count") or 0)
    scale_tagged = int(row.get("scale_tagged") or 0)
    status = row.get("quality_status")
    labels = _labels()
    subj = row.get("subject_class")
    subj_sub = row.get("subject_subclass")
    media = row.get("media_type")
    title = row.get("title")

    # 流水线阶段状态与进度快照
    p_cache = row.get("pipeline_status")
    pipeline_cache: dict[str, Any] = p_cache if isinstance(p_cache, dict) else {}
    b_info = row.get("bgm_info")
    bgm_info: dict[str, Any] = b_info if isinstance(b_info, dict) else {}
    semantic_count = int(row.get("semantic_tagged") or 0)
    camera_count = int(row.get("camera_tagged") or 0)

    scene_cut_status = "done" if shot_count > 0 else "pending"
    # 字幕徽章只能由「有没有真实 transcript」决定。历史实现把 `semantic_count > 0`
    # （VLM 画面描述打标）也算成字幕就绪 —— 那是另一条流水线，结果是 #1326 这种
    # 「无字幕却显示已就绪」的假绿灯。语义打标进度有它自己的徽章，不要串台。
    sub_cached = str(pipeline_cache.get("subtitles") or "")
    if row.get("has_transcript"):
        subtitles_status = "done"
    elif sub_cached == "no_speech":
        # 终态：Whisper 已判定本片无人声对白。必须如实显示「无对白」，
        # 既不能显示「已就绪」（假绿灯），也不能显示「待生成」（永远排队）。
        subtitles_status = "no_speech"
    elif sub_cached in ("transcribing", "pending", "none", "error"):
        subtitles_status = sub_cached
    else:
        subtitles_status = "pending"

    bgm_status = str(pipeline_cache.get("bgm") or bgm_info.get("status") or "").strip().lower()
    if bgm_status in ("done", "pending", "none", "no_match"):
        bgm_final = "none" if bgm_status == "no_match" else bgm_status
    elif bgm_info.get("title"):
        bgm_final = "done"
    elif bgm_info.get("status") == "no_match":
        bgm_final = "none"
    elif bgm_info.get("error"):
        bgm_final = "none"
    else:
        bgm_final = "pending"

    # schema v3：卡片徽章跟 HUD 同源，走 semantic（VLM）而非 camera（CV 光流）
    tag_pct = round(semantic_count * 100.0 / max(shot_count, 1), 1)
    cam_pct = round(camera_count * 100.0 / max(shot_count, 1), 1)

    pipeline_summary = {
        "scene_cut": scene_cut_status,
        "subtitles": subtitles_status,
        "bgm": bgm_final,
        "bgm_info": bgm_info,
        "tagging": {
            "key": "semantic",
            "label": "语义打标 (VLM)",
            "tagged": semantic_count,
            "total": shot_count,
            "pct": tag_pct,
            "text": f"语义 {semantic_count}/{shot_count} · {tag_pct:.0f}%",
        },
        "camera": {
            "key": "camera",
            "label": "运镜识别 (CV)",
            "tagged": camera_count,
            "total": shot_count,
            "pct": cam_pct,
            "text": f"运镜 {camera_count}/{shot_count} · {cam_pct:.0f}%",
        },
    }

    return {
        **row,
        # 展示标题：权威标题 > 文件名（文件名只是兜底，不冒充语义标题）
        "display_title": (title or name or f"资产 #{row.get('id')}"),
        "local_name": name or f"资产 #{row.get('id')}",
        "scale_pct": scale_tagged * 100 // max(shot_count, 1),
        "quality_label": QUALITY_LABELS.get(status, status or ""),
        "subject_label": labels.get(("subject_class", subj), subj) if subj else "",
        "subclass_label": labels.get(("subject_subclass", subj_sub), subj_sub) if subj_sub else "",
        "media_label": labels.get(("media_type", media), media) if media else "",
        "pipeline": pipeline_summary,
        "bgm_info": bgm_info,
    }


_ERROR_TEMPLATE = """\
{% extends "base.html" %}
{% block content %}
<section class="error" role="alert">
  <h1 class="error-title">{{ heading }}</h1>
  <p class="error-text">{{ message }}</p>
  <p class="error-code">状态码 {{ status_code }}</p>
  <p class="error-actions">
    <a class="btn" href="{{ retry_url }}">重试</a>
    <a class="btn-link" href="/">返回资产列表</a>
  </p>
</section>
{% endblock %}
"""

_ERROR_HEADINGS = {404: "没有找到这个页面", 503: "数据没有读出来"}


def _error_page(message: str, status_code: int, retry_url: str = "/") -> HTMLResponse:
    """用 `base.html` 渲染的错误页（深 / 浅色随主题）。渲染本身失败时退回最小纯文本页。"""
    try:
        body = ENV.from_string(_ERROR_TEMPLATE).render(
            title=f"出错了（{status_code}）",
            nav="",
            stats=None,
            version=config.VERSION,
            asset_v=_static_asset_versions(),
            heading=_ERROR_HEADINGS.get(status_code, "页面出错了"),
            message=message,
            status_code=status_code,
            retry_url=retry_url,
        )
    except Exception:  # noqa: BLE001 - 错误页自己不能再抛
        body = (
            "<!doctype html><meta charset='utf-8'>"
            f"<title>{status_code}</title><h1>{status_code}</h1><p>{html.escape(message)}</p>"
            "<p><a href='/'>返回资产列表</a></p>"
        )
    return HTMLResponse(body, status_code=status_code)


def _self_url(request: Request) -> str:
    """当前请求的站内相对地址（给错误页「重试」用）。"""
    query = request.url.query
    return f"{request.url.path}?{query}" if query else request.url.path


# --------------------------------------------------------------------------- #
# 应用
# --------------------------------------------------------------------------- #

app = FastAPI(
    title=f"{config.PRODUCT_NAME} · 只读面板",
    version=config.VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# --------------------------------------------------------------------------- #
# 账户页 / 设置页（卡 t_3336ea07）
#
# 只做「模板渲染」的注册，视图函数与模板契约都在 `panel/page_routes.py` 里：
# 页面骨架由模板出，数据由前端 fetch `/api/session|system/info|capabilities|stats|
# tagging/status|import/queue`。未登录 302 由下面的 `_auth_gate` 统一处理。
# --------------------------------------------------------------------------- #
page_routes.register(app, render=render, static_dir=STATIC_DIR)

# --------------------------------------------------------------------------- #
# 复刻闭环（卡 t_2096011b）：bundle 导出 / 生成产物登记 / 像素级裁判 / 人审回灌。
# 视图与业务闸都在 `panel/gen_api.py` + `panel/gen_service.py` 里，app.py 只出一次
# 注册 —— 本卡有 10 个端点，堆进这个已经 4500 行、且三张卡在并发改的文件里只会
# 放大冲突面。写端点全部登记进 `tests/test_web_panel.py::WRITE_ROUTES`。
# --------------------------------------------------------------------------- #
gen_api.register(app)

# --------------------------------------------------------------------------- #
# 拆镜检测器档位（卡 t_66bac6c6）：设置页选全局默认 + 单片页单条覆盖。
# 能力探测 / 落盘 / 路由全在 `panel/detectors.py`，app.py 只出一次注册。
# 写端点（`/api/detectors/global`、`/api/detectors/assets/{id}`）已登记进
# `tests/write_routes.py::WRITE_ROUTES`。
# --------------------------------------------------------------------------- #
detectors.register(app)


# --------------------------------------------------------------------------- #
# 单密码鉴权（实现见 `panel/auth.py`）
#
# 注册顺序有讲究：本中间件**先**注册、`_add_security_headers` **后**注册。
# Starlette 里后注册的在外层，所以 302 / 401 / 429 这些「没走到路由就返回」的响应
# 同样带上安全响应头（含 CSP）—— 登录页不能比业务页少一层防护。
#
# 未设 `INSP_LOGIN_PASSWORD` 时整个中间件直接透传：本地开发与现有生产行为不变。
# --------------------------------------------------------------------------- #

#: 登录页模板。**纯内联**：无外链、无脚本，CSP `style-src 'unsafe-inline'` 已覆盖。
_LOGIN_TEMPLATE = """<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · UpinStudio</title>
<style>
:root{color-scheme:dark}
:root[data-theme="light"]{color-scheme:light}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0d1117;color:#e6edf3;
font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
.card{width:min(92vw,360px);padding:28px 26px;background:#161b22;border:1px solid #30363d;border-radius:14px}
h1{margin:0 0 6px;font-size:17px;font-weight:600}
.hint{margin:0 0 18px;color:#8b949e;font-size:12.5px}
label{display:block;margin-bottom:6px;color:#8b949e;font-size:12.5px}
input[type=password]{width:100%;padding:10px 12px;border-radius:8px;border:1px solid #30363d;
background:#0d1117;color:#e6edf3;font-size:14px}
input[type=password]:focus{outline:none;border-color:#388bfd}
button{margin-top:16px;width:100%;padding:10px;border:0;border-radius:8px;background:#238636;
color:#fff;font-size:14px;cursor:pointer}
button:hover{background:#2ea043}
.err{margin:0 0 14px;padding:8px 10px;border-radius:8px;background:#3d1418;border:1px solid #6e2730;
color:#ff9b9b;font-size:12.5px}
@media (prefers-color-scheme:light){
:root:not([data-theme="dark"]){color-scheme:light}
:root:not([data-theme="dark"]) body{background:#f6f8fa;color:#1f2328}
:root:not([data-theme="dark"]) .card{background:#ffffff;border-color:#d0d7de}
:root:not([data-theme="dark"]) .hint,:root:not([data-theme="dark"]) label{color:#656d76}
:root:not([data-theme="dark"]) input[type=password]{background:#ffffff;border-color:#d0d7de;color:#1f2328}
:root:not([data-theme="dark"]) .err{background:#ffebe9;border-color:#ff8182;color:#cf222e}
}
:root[data-theme="light"] body{background:#f6f8fa;color:#1f2328}
:root[data-theme="light"] .card{background:#ffffff;border-color:#d0d7de}
:root[data-theme="light"] .hint,:root[data-theme="light"] label{color:#656d76}
:root[data-theme="light"] input[type=password]{background:#ffffff;border-color:#d0d7de;color:#1f2328}
:root[data-theme="light"] .err{background:#ffebe9;border-color:#ff8182;color:#cf222e}
</style></head>
<body><main class="card">
<h1>UpinStudio</h1>
<p class="hint">请输入访问口令</p>
__ERROR__
<form method="post" action="/login">
<input type="hidden" name="next" value="__NEXT__">
<label for="pw">口令</label>
<input id="pw" name="password" type="password" autocomplete="current-password" autofocus required>
<button type="submit">进入</button>
</form>
</main></body></html>
"""

#: 登录表单体上限（字节）。口令表单不可能超过几十字节，超出直接当空表单 ——
#: 不让一个巨大的 body 在 `await request.body()` 里把内存吃掉。
_LOGIN_BODY_LIMIT = 4096


def _login_html(error: str = "", next_target: str = "/") -> str:
    """渲染登录页。错误文案与跳转目标都做 HTML 转义（防反射 XSS）。"""
    err_block = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return (
        _LOGIN_TEMPLATE.replace("__ERROR__", err_block).replace(
            "__NEXT__", html.escape(auth.safe_next(next_target), quote=True)
        )
    )


async def _login_form(request: Request) -> dict[str, str]:
    """解析 urlencoded 表单体。**不用** `request.form()`：那需要 python-multipart，
    而登录表单固定 `application/x-www-form-urlencoded`，`parse_qs` 足够且零依赖。"""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > _LOGIN_BODY_LIMIT:
        return {}
    raw = await request.body()
    if len(raw) > _LOGIN_BODY_LIMIT:
        return {}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    return {k: v[0] for k, v in parse_qs(text, keep_blank_values=True).items()}


def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    """种会话 cookie。

    `Secure` 按**请求 scheme** 给：tailnet 内是明文 http，硬写 `Secure` 浏览器会拒收，
    等于把自己锁在门外；反代给了 TLS（`--proxy-headers` 后 `request.url.scheme` 是 https）
    就自动带上。`SameSite=Lax` 大写：Cookie 属性名值大小写不敏感，但实测回执里
    按规范写法呈现更好核对。
    """
    response.set_cookie(
        auth.COOKIE_NAME,
        token,
        max_age=auth.session_ttl(),
        path="/",
        httponly=True,
        samesite="Lax",  # type: ignore[arg-type]  # 运行时只校验小写形式
        secure=request.url.scheme == "https",
    )


def _auth_disabled_page() -> HTMLResponse:
    """未启用鉴权时 `/login`、`/logout` 的响应：404（路由等于不存在）。"""
    return _error_page(
        "鉴权未启用：服务端没有设置 INSP_LOGIN_PASSWORD，本机不需要登录。", 404, "/"
    )


def _throttled_page(wait: int, next_target: str) -> HTMLResponse:
    """封禁期响应：429 + `Retry-After`（脚本与人都能读到还要等多久）。"""
    response = HTMLResponse(
        _login_html(f"尝试过于频繁，请 {wait} 秒后再试。", next_target), status_code=429
    )
    response.headers["Retry-After"] = str(wait)
    return response


@app.middleware("http")
async def _auth_gate(request: Request, call_next):
    """拦截所有非白名单路径。未启用鉴权时整段透传（零行为变化）。"""
    if not auth.enabled():
        return await call_next(request)
    path = request.url.path
    if auth.is_public_path(path):
        return await call_next(request)
    if auth.verify_token(request.cookies.get(auth.COOKIE_NAME)):
        return await call_next(request)
    if auth.is_api_path(path):
        # API 给 401 JSON：fetch 跟随 302 只会拿到一整页 HTML，前端只能报「解析失败」。
        # `no-store`：鉴权状态不能被中间层/浏览器缓存住（刚登出的人不该看到缓存里的 200）。
        return JSONResponse(
            {"error": "unauthorized", "login": "/login"},
            status_code=401,
            headers={"Cache-Control": "no-store"},
        )
    target = f"/login?next={quote(path, safe='/')}"
    if request.url.query:
        target += f"%3F{quote(request.url.query, safe='')}"
    return RedirectResponse(target, status_code=302)


@app.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_form(request: Request, next: str = "/") -> Response:
    """登录页。已登录直接跳回目标页（幂等，刷新不会重复登录）。"""
    if not auth.enabled():
        return _auth_disabled_page()
    target = auth.safe_next(next)
    if auth.verify_token(request.cookies.get(auth.COOKIE_NAME)):
        return RedirectResponse(target, status_code=303)
    return HTMLResponse(_login_html("", target))


@app.post("/login", include_in_schema=False)
async def login_submit(request: Request) -> Response:
    """提交口令。成功种 cookie 并 303 回目标页；失败 401；超阈值 429。"""
    if not auth.enabled():
        return _auth_disabled_page()
    ip = auth.client_ip(request)
    form = await _login_form(request)
    target = auth.safe_next(form.get("next"))
    wait = auth.THROTTLE.retry_after(ip)
    if wait:
        return _throttled_page(wait, target)
    if auth.check_password(form.get("password", "")):
        auth.THROTTLE.reset(ip)
        response = RedirectResponse(target, status_code=303)
        _set_session_cookie(response, request, auth.make_token())
        return response
    count = auth.THROTTLE.register_failure(ip)
    wait = auth.THROTTLE.retry_after(ip)
    if wait:
        return _throttled_page(wait, target)
    remaining = max(0, auth.MAX_CONSECUTIVE_FAILURES - count)
    return HTMLResponse(
        _login_html(f"口令不正确，还可再试 {remaining} 次。", target), status_code=401
    )


@app.post("/logout", include_in_schema=False)
def logout() -> Response:
    """登出：清 cookie 回登录页。放行不需要会话（清一个不存在的 cookie 无害）。"""
    if not auth.enabled():
        return _auth_disabled_page()
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return response


@app.middleware("http")
async def _add_security_headers(request: Request, call_next):
    response: Response = await call_next(request)
    for key, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    return response


#: 启用 GZip 中间的响应体下限（字节）。低于它的响应不值得压（头开销 + CPU）。
#: 278KB 内联 CSS 时代首页 277KB 无压缩直吐；theme.css 外链化后首屏 HTML ~50KB，
#: 书架页整页（含专柜下钻列表）仍可能超 100KB，>1KB 才压是 Starlette 文档的建议下限。
GZIP_MINIMUM_SIZE = 1024

app.add_middleware(GZipMiddleware, minimum_size=GZIP_MINIMUM_SIZE)


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    return Response(status_code=204)


@app.api_route("/health", methods=["GET", "HEAD"])
def health() -> JSONResponse:
    payload: dict[str, Any] = {
        "status": "ok",
        "service": "inspiration-panel",
        "version": config.VERSION,
        "time": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
    }
    # 旧 env 名守卫（卡 t_84163a33）：旧前缀与宿主侧 `INSP_IN_*` 已硬切成唯一前缀
    # `INSP_`，旧名不再被任何读取路径识别。最坏的失效形态是**安静**（运维改了 `.env`
    # 却毫无效果），所以这里把它抬成 `degraded` 并逐条给出新名。
    #
    # 为什么不干脆返回 503：compose 的 panel healthcheck 与 worker 的 `depends_on:
    # service_healthy` 会因此把整条栈判成不健康 —— 一个命名问题的影响面不该是「全站起不来」。
    # 大声 = ERROR 日志 + degraded + 明确的新名指路，而不是把服务判死。
    if config.LEGACY_ENV:
        payload["status"] = "degraded"
        payload["env_legacy"] = config.LEGACY_ENV
        payload["env_legacy_error"] = (
            f"{len(config.LEGACY_ENV)} 个已废弃环境变量名已不再生效，"
            "请按 env_legacy[].new_name 改用新名后重启"
            "（迁移：python scripts/migrate_env_names.py）"
        )
    # 打标常驻化的观测面（t_5598f6c1）。**读文件 + 探一次 systemctl，不查库** ——
    # 进度数由打标进程每批写进心跳，面板只做展示，绝不把 10 万行的 count(*) 压给 DB。
    # 心跳缺失/损坏一律降级成 None（见 panel/tagging.py 纪律 2），不让观测面自己变故障源。
    try:
        payload["tagging"] = tagging.status_payload()
    except Exception as exc:  # noqa: BLE001 - 只暴露类型，绝不回显内部信息
        payload["tagging"] = {"source": "error", "error": type(exc).__name__}
    # CI 结果的可观测面（卡 t_08119859 · B3）：夜间全量跑完写 var/ci/last_run.json，
    # 这里只读那一份 —— 不重算、不猜、不在面板里另立一套默认值（两处口径必然漂移）。
    # 读不到也要带齐四个契约字段，且状态诚实：从没跑过就是 never_run。
    try:
        payload["ci"] = ci_status.payload()
    except Exception as exc:  # noqa: BLE001 - 观测面自己绝不当故障源（同 tagging 的纪律）
        payload["ci"] = ci_status.error_payload(type(exc).__name__)
    try:
        payload.update(db.health())
    except Exception as exc:  # noqa: BLE001 - 只暴露异常类型，绝不回显连接串
        payload["status"] = "degraded"
        payload["db"] = "error"
        payload["error"] = type(exc).__name__
        return JSONResponse(payload, status_code=503)
    return JSONResponse(payload)


def _view_redirect(request: Request, kind: str, allowed: tuple[str, ...], default: str) -> Response:
    """旧入口 → 子路由：`/`、`/?view=X`、`/shots`、`/shots?view=X` 一律 308。

    - 合法 view（或未给 view）→ `/<kind>/<view>`；
    - 非法 view → 404（走 `_error_page()`，不静默回退到默认视图、也不 500）；
    - 除 `view` 以外的 query 原样保留（q / shelf / quality_status / motion_band /
      tagged / page / asset_id / sort / limit / offset / fragment …），多值参数保持原序。
    """
    raw = request.query_params.get("view")
    view = (raw or "").strip().lower()
    if view and view not in allowed:
        return _error_page(f"没有这个视图：{html.escape(str(raw))}", 404, f"/{kind}/{default}")
    target_view = view or default
    rest = [(k, v) for k, v in request.query_params.multi_items() if k != "view"]
    query = urlencode(rest, doseq=False) if rest else ""
    target = f"/{kind}/{target_view}" + (f"?{query}" if query else "")
    return RedirectResponse(target, status_code=308)

@app.get("/", include_in_schema=False)
def assets_root(request: Request) -> Response:
    """素材台根路径遗留入口：308 到 `/assets/<view>`（未指定视图时按博主专柜）。"""
    return _view_redirect(request, "assets", ASSET_VIEWS, "author")

@app.get("/shots", include_in_schema=False)
def shots_root(request: Request) -> Response:
    """`/shots` 遗留入口：308 到 `/shots/<view>`（未指定视图时按博主）。"""
    return _view_redirect(request, "shots", SHOT_VIEWS, "author")


@app.get("/assets/{view}", response_class=HTMLResponse)
def assets_page(
    request: Request,
    view: str = "author",
    quality_status: str | None = None,
    motion_band: str | None = None,
    tagged: str | None = None,
    shelf: str | None = None,
    author: str | None = None,
    q: str | None = None,
    page: str | None = None,
) -> HTMLResponse:
    view_raw = (view or "").strip().lower()
    if view_raw not in ASSET_VIEWS:
        # URL 契约：非法 view → 404（不许 500、不许静默回退到默认视图）
        return _error_page(f"没有这个画册视图：{html.escape(view_raw or view)}", 404, "/assets/author")
    tagged_flag = parse_tagged(tagged)
    # 回写成规范的 yes/no；非法值视为不过滤
    tagged_value = "" if tagged_flag is None else ("yes" if tagged_flag else "no")
    view_clean = view_raw
    shelf_clean = shelf.strip() if isinstance(shelf, str) and shelf.strip() else None
    # `?author=<博主名>` 是「按博主看全部素材」的语义入口（工作台页头的博主链接指到这里）。
    # 它与 `?shelf=` 的下钻是同一件事，只是键名叫得直白些：博主视图下把 author 折叠进 shelf，
    # 走的还是同一条 `db.list_assets_for_shelf` 取数路径，不新增查询分支。
    # 非 author 视图传 author 一律忽略（别的专柜维度里没有「博主」这个键）。
    author_clean = author.strip() if isinstance(author, str) and author.strip() else None
    if view_clean == "author" and not shelf_clean and author_clean:
        shelf_clean = author_clean
    q_clean = q.strip() if isinstance(q, str) and q.strip() else None

    bookshelf_items: list[dict[str, Any]] = []
    shelf_assets: list[dict[str, Any]] = []
    shelf_detail: dict[str, Any] | None = None
    fingerprint_data: dict[str, Any] | None = None
    assets: list[dict[str, Any]] = []
    # 进模板 context 的「真实命中总数」（卡 t_0bd49278）：两条视图分支各算各的，
    # 未命中的那条保持 None —— 模板用 `is defined and is not none` 判分支，
    # 拿不到就退到页内精确数，绝不拿 pages*PAGE_SIZE 推算（禁编数字）。
    total: int | None = None          # view=all：过滤后真实命中资产数
    total_shelves: int | None = None  # 书架视图：过滤后真实命中专柜数
    page_num = 1
    pages = 1
    prev_url: str | None = None
    next_url: str | None = None
    view_counts = db.bookshelf_counts()
    try:
        stats = db.stats()
        # 默认博主书架不渲染画册卡片，禁止全量 list_assets() 扫 10 万行 shots。
        if view_clean in ("all", "mine"):
            cabinet = "mine" if view_clean == "mine" else None
            total = db.count_assets(
                quality_status=quality_status or None,
                motion_band=motion_band or None,
                tagged=tagged_flag,
                q=q_clean,
                cabinet=cabinet,
            )
            page_size = ASSETS_PAGE_SIZE
            pages = max(1, math.ceil(total / page_size) if total else 1)
            page_num = min(max(1, parse_int(page) or 1), pages)
            start = (page_num - 1) * page_size
            assets = db.list_assets(
                quality_status=quality_status or None,
                motion_band=motion_band or None,
                tagged=tagged_flag,
                q=q_clean,
                limit=page_size,
                offset=start,
                cabinet=cabinet,
            )
            page_filters = {
                k: v
                for k, v in (
                    # q 进 page_filters：`_page_urls` 生成的 prev/next 必须保留关键词，
                    # 否则翻到第 2 页就悄悄退回全库（卡 t_51d0eaf2）。
                    ("q", q_clean or ""),
                    ("quality_status", quality_status or ""),
                    ("motion_band", motion_band or ""),
                    ("tagged", tagged_value),
                )
                if v
            }
            prev_url, next_url = _page_urls(f"/assets/{view_clean}", page_filters, page_num, pages)
        else:
            raw_items = db.get_bookshelf_data(view_clean, q=q_clean)
            # 书架专柜分页（卡 t_5694992a）：17 个博主现在不分页也放得下，但专柜
            # （尤其 platform=3 桶、category 未来扩类目）会一直长；`page` 参数让
            # 卡片网格按 SHELF_PAGE_SIZE 切片，翻页复用 _page_urls 的 URL 契约。
            total_shelves = len(raw_items)
            shelf_pages = max(1, math.ceil(total_shelves / SHELF_PAGE_SIZE) if total_shelves else 1)
            shelf_page_num = min(max(1, parse_int(page) or 1), shelf_pages)
            shelf_start = (shelf_page_num - 1) * SHELF_PAGE_SIZE
            shelf_page_items = raw_items[shelf_start:shelf_start + SHELF_PAGE_SIZE]
            for item in shelf_page_items:
                item_copy = dict(item)
                item_copy["previews"] = [
                    {
                        **p,
                        "thumb_url": paths.thumb_url(p["asset_id"], p["idx"]),
                        "keyframe_url": paths.keyframe_url(p["asset_id"], p["idx"]),
                    }
                    for p in item.get("previews", [])
                ]
                bookshelf_items.append(item_copy)
            if shelf_pages > 1:
                prev_url, next_url = _page_urls(
                    f"/assets/{view_clean}",
                    {"q": q_clean} if q_clean else {},
                    shelf_page_num, shelf_pages,
                )
                page_num, pages = shelf_page_num, shelf_pages
            # 专柜下钻：博主/种类/平台 → **该专柜的整片书架**（不再跳镜头层）
            if shelf_clean:
                shelf_detail = next((i for i in bookshelf_items if i["key"] == shelf_clean), None)
                shelf_assets = [
                    _enrich_asset(a)
                    for a in db.list_assets_for_shelf(view_clean, shelf_clean, q=q_clean)
                ]
                if shelf_detail is None:
                    labels = _labels()
                    if view_clean == "category":
                        label = labels.get(("subject_class", shelf_clean), shelf_clean)
                    elif view_clean == "platform":
                        label = {"bilibili": "B站", "youtube": "YouTube", "local": "本地/其它"}.get(
                            shelf_clean, shelf_clean
                        )
                    else:
                        label = shelf_clean
                    shelf_detail = {
                        "key": shelf_clean,
                        "label": label,
                        "asset_count": len(shelf_assets),
                        "shot_count": sum(a["shot_count"] for a in shelf_assets),
                        "previews": [],
                        "subclasses": [],
                    }
                elif q_clean:
                    # 带 q 时卡片数来自过滤后的清单，而专柜统计来自整片书架 ——
                    # 模板的「N 支视频 · M 镜」就会自相矛盾（96 支旁边写 96 支的镜数）。
                    # 口径统一到「这一页看到的集合」：与页头/卡片同源（卡 t_51d0eaf2）。
                    shelf_detail = {
                        **shelf_detail,
                        "asset_count": len(shelf_assets),
                        "shot_count": sum(a["shot_count"] for a in shelf_assets),
                    }
    except Exception as exc:  # noqa: BLE001
        return _error_page(f"数据库读取失败（{type(exc).__name__}）", 503, _self_url(request))

    # 博主专柜「拉片报告」：纯统计指纹（零新算力，卡 t_b0a39439）。
    # 取数失败只影响这一块面板（整块不渲染），绝不让整页 503。
    if shelf_clean and view_clean == "author":
        try:
            fingerprint_data = fingerprint_module.shelf_fingerprint(view_clean, shelf_clean)
        except Exception:  # noqa: BLE001
            fingerprint_data = None

    return HTMLResponse(
        render(
            "assets.html",
            title=f"视频画册 · {ASSET_VIEW_LABELS.get(view_clean, '按博主专柜')}",
            nav="assets",
            stats=stats,
            assets=[_enrich_asset(a) for a in assets],
            view=view_clean,
            shelf=shelf_clean,
            shelf_assets=shelf_assets,
            shelf_detail=shelf_detail,
            shelf_base="/assets/",
            q=q_clean,
            fp=fingerprint_data,
            bookshelf_items=bookshelf_items,
            view_counts=view_counts,
            page=page_num,
            pages=pages,
            total=total,
            total_shelves=total_shelves,
            prev_url=prev_url,
            next_url=next_url,
            facets=_assets_facets(
                stats,
                {
                    "q": q_clean or "",
                    "quality_status": quality_status or "",
                    "motion_band": motion_band or "",
                    "tagged": tagged_value,
                    "view": view_clean,
                },
            ),
            quality_options=QUALITY_OPTIONS,
            band_options=BAND_OPTIONS,
            filters={
                "quality_status": quality_status or "",
                "motion_band": motion_band or "",
                "tagged": tagged or "",
                "view": view_clean,
                "shelf": shelf_clean or "",
                "q": q_clean or "",
            },
        )
    )


@app.get("/api/author/fingerprint.md")
def api_author_fingerprint_md(view: str = "author", key: str = "") -> Response:
    """博主专柜「拉片报告」纯文本版下载（Obsidian 友好）。

    与页面面板同源同算（`panel.fingerprint`），不读 `f_rhythm`（覆盖率 0，已判死）。
    """
    author = (key or "").strip()
    if not author:
        return JSONResponse({"error": "missing_key"}, status_code=400)
    try:
        fp = fingerprint_module.shelf_fingerprint((view or "author").strip().lower(), author)
    except ValueError as exc:
        return JSONResponse({"error": "bad_view", "detail": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_error", "detail": type(exc).__name__}, status_code=500)
    if fp is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    body = fingerprint_module.render_markdown(fp)
    filename = f"拉片报告-{author}.md"
    return Response(
        content=body,
        media_type="text/markdown; charset=utf-8",
        headers={
            # ASCII 兜底 + RFC 5987（中文名）双写：老客户端拿兜底名，现代浏览器拿中文名
            "Content-Disposition": (
                'attachment; filename="author-fingerprint.md"; '
                f"filename*=UTF-8''{quote(filename)}"
            ),
        },
    )


@app.get("/shots/{view}", response_class=HTMLResponse)
def shots_page(
    request: Request,
    view: str = "author",
    q: str | None = None,
    sort: str | None = None,
    shelf: str | None = None,
    author: str | None = None,
    platform: str | None = None,
    asset_id: str | None = None,
    quality_status: str | None = None,
    motion_band: str | None = None,
    tagged: str | None = None,
    shot_scale: list[str] | None = Query(default=None),
    camera: list[str] | None = Query(default=None),
    direction: list[str] | None = Query(default=None),
    subject_class: list[str] | None = Query(default=None),
    subject_subclass: list[str] | None = Query(default=None),
    media_type: list[str] | None = Query(default=None),
    mood: list[str] | None = Query(default=None),
    mood_primary: list[str] | None = Query(default=None),
    usability: list[str] | None = Query(default=None),
    hue_bucket: list[str] | None = Query(default=None),
    dur_min: str | None = None,
    dur_max: str | None = None,
    tag_state: str | None = None,
    page: str | None = None,
    fragment: str | None = None,
    limit: str | None = None,
    offset: str | None = None,
    is_favorite: str | None = None,
    usable_only: str | None = None,
    show_rejected: str | None = None,
    search_mode: str | None = None,
    mode: str | None = None,
) -> HTMLResponse:
    t0 = time.perf_counter()
    view_raw = (view or "").strip().lower()
    if view_raw not in SHOT_VIEWS:
        # URL 契约：非法 view → 404（不许 500、不许静默回退到默认视图）
        return _error_page(f"没有这个镜头视图：{html.escape(view_raw or view)}", 404, "/shots/author")
    f = _collect_filters(
        asset_id=asset_id,
        quality_status=quality_status,
        motion_band=motion_band,
        tagged=tagged,
        shot_scale=shot_scale,
        camera=camera,
        dur_min=dur_min,
        dur_max=dur_max,
        tag_state=tag_state,
        direction=direction,
        q=q,
        sort=sort,
        subject_class=subject_class,
        subject_subclass=subject_subclass,
        media_type=media_type,
        mood=mood,
        mood_primary=mood_primary,
        usability=usability,
        hue_bucket=hue_bucket,
        view=view,
        shelf=shelf,
        author=author,
        platform=platform,
        is_favorite=is_favorite,
        # 素材面档位（卡 t_3bdcc58c / t_fd79a057）。**默认 OFF 由服务端决定**
        # （`panel/usability.py`），这里不传 = 用默认（全库）；
        # `?usable_only=1` = 只看可用，`?show_rejected=1` = 看隔离位。
        # 绝不在前端「记住」默认值：那样 API 直连与面板看到的是两个数据集。
        usable_only=usable_only,
        show_rejected=show_rejected,
        search_mode=search_mode,
        mode=mode,
    )
    frag = fragment.strip().lower() if fragment and fragment.strip().lower() in FRAGMENTS else None
    retry_url = _self_url(request)

    # 分页：整页按页（每页 db.PAGE_SIZE_DEFAULT）；cards 按页 + limit；items 按 offset + limit。
    limit_int = parse_int(limit)
    if frag is None:
        page_size = db.PAGE_SIZE_DEFAULT
    elif frag == "cards":
        page_size = limit_int if limit_int and limit_int > 0 else CARDS_FRAGMENT_LIMIT
    else:
        page_size = limit_int if limit_int and limit_int > 0 else ITEMS_FRAGMENT_LIMIT
    page_size = min(page_size, db.PAGE_SIZE_MAX)
    page_num = max(1, parse_int(page) or 1)

    facets: dict[str, Any] | None = None
    stats: dict[str, Any] | None = None
    total: int | None = None
    rows: list[dict[str, Any]] = []

    req_mode = f.get("search_mode") or "keyword"
    use_search_layer = bool(req_mode in ("semantic", "hybrid") and (f.get("q") or "").strip())
    actual_mode = "keyword"
    sem_attempted = False
    sem_state = "off"
    sem_error: str | None = None
    sem_distinct: int | None = None
    # 语义通道贡献条数（卡 t_af2aa9a1）：None = 本次没走语义分支。
    sem_hits: int | None = None

    try:
        if frag != "items":
            stats = db.stats()
        # 分面顺带算出「当前筛选命中总数」：`db.facets()` 的 SQL 里本来就有一条
        # 「所有维度都生效」的分支（返回 key `total`），一次扫描同时拿到分面 + 总数，
        # 页面就不必再为 count_shots 付一次整表扫描。
        # 整页 / cards：facets（或 count）与 list_shots **并发**跑（卡 t_ddb9171b）——
        # 两条都只读、互不依赖第 1 页的 offset；串行时墙钟 = 两者之和（建筑 70+114）。
        # 分面只在 None / filters 两个分片里算；cards / items 仍走 count_shots。
        need_facets = frag in (None, "filters")
        need_list = frag != "filters"
        if frag == "items":
            speculative_start = max(0, parse_int(offset) or 0)
        else:
            speculative_start = (page_num - 1) * page_size

        def _load_facets() -> dict[str, Any]:
            return _decorate_facets(db.facets(**f), f)

        def _load_list(off: int) -> list[dict[str, Any]]:
            return db.list_shots(**f, limit=page_size, offset=off)

        def _load_search(off: int) -> dict[str, Any]:
            search_params = {
                "q": f["q"],
                "sort": f.get("sort") or "relevance",
                "limit": page_size,
                "offset": off,
                "subject_class": f.get("subject_class"),
                "subject_subclass": f.get("subject_subclass"),
                "media_type": f.get("media_type"),
                "shot_scale": f.get("shot_scale"),
                "camera": f.get("camera"),
                "motion_band": f.get("motion_band"),
                "dur_min": f.get("dur_min"),
                "dur_max": f.get("dur_max"),
                "asset_id": f.get("asset_id"),
                "usable_only": f.get("usable_only"),
                "search_mode": req_mode,
            }
            return search_layer.search_page(**search_params)

        if use_search_layer:
            # 语义/混合模式：复用 panel/search.py 已有的 search_page 核心召回与 RRF 排序能力
            if need_facets and need_list:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_f = pool.submit(_load_facets)
                    fut_s = pool.submit(_load_search, speculative_start)
                    try:
                        facets = fut_f.result()
                    except Exception:  # noqa: BLE001
                        facets = None
                    search_res = fut_s.result()
            elif need_facets:
                try:
                    facets = _load_facets()
                except Exception as exc:  # noqa: BLE001
                    if frag == "filters":
                        return _error_page(f"数据库读取失败（{type(exc).__name__}）", 503, retry_url)
                    facets = None
                search_res = _load_search(speculative_start)
            else:
                search_res = _load_search(speculative_start)

            rows = search_res.get("items") or []
            total = search_res.get("total")
            if facets is not None and total is not None:
                facets["total"] = total

            actual_mode = search_res.get("search_mode") or "keyword"
            sem_attempted = bool(search_res.get("semantic_attempted"))
            sem_state = search_res.get("semantic_state") or ("ok" if sem_attempted else "off")
            sem_error = search_res.get("semantic_error")
            sem_distinct = search_res.get("semantic_distinct")
            sem_hits = search_res.get("semantic_hits")
        elif need_facets and need_list:
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_f = pool.submit(_load_facets)
                fut_l = pool.submit(_load_list, speculative_start)
                try:
                    facets = fut_f.result()
                except Exception:  # noqa: BLE001 - 整页分面失败时退回 count_shots，卡片照出
                    facets = None
                rows = fut_l.result()
            if facets is not None:
                total = facets.get("total")
            if total is None:
                total = db.count_shots(**f)
        elif need_facets:
            try:
                facets = _load_facets()
            except Exception as exc:  # noqa: BLE001
                if frag == "filters":
                    return _error_page(f"数据库读取失败（{type(exc).__name__}）", 503, retry_url)
                facets = None
            total = facets.get("total") if facets is not None else db.count_shots(**f)
        else:
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_c = pool.submit(lambda: db.count_shots(**f))
                fut_l = pool.submit(_load_list, speculative_start)
                total = fut_c.result()
                rows = fut_l.result()

        pages = max(1, math.ceil(int(total or 0) / page_size))
        if frag == "items":
            start = speculative_start
            page_num = start // page_size + 1
        else:
            page_num = min(page_num, pages)
            start = (page_num - 1) * page_size
            if need_list and start != speculative_start:
                if use_search_layer:
                    search_res = _load_search(start)
                    rows = search_res.get("items") or []
                else:
                    rows = _load_list(start)
    except Exception as exc:  # noqa: BLE001
        return _error_page(f"数据库读取失败（{type(exc).__name__}）", 503, retry_url)

    labels = _labels()
    shots = []
    for row in rows:
        sj = shot_json(row, labels)
        if "match_kind" in row:
            sj["match_kind"] = row["match_kind"]
            sj["match"] = row["match_kind"]
        if "score" in row:
            sj["score"] = row["score"]
        shots.append(sj)
    next_offset = start + len(shots)

    bookshelf_items: list[dict[str, Any]] = []
    shelf_detail: dict[str, Any] | None = None
    view_clean = f.get("view") or "all"
    shelf_clean = f.get("shelf")

    if view_clean != "all":
        try:
            raw_items = db.get_bookshelf_data(view_clean, q=f.get("q"))
            bookshelf_items = []
            for item in raw_items:
                item_copy = dict(item)
                item_copy["previews"] = [
                    {
                        **p,
                        "thumb_url": paths.thumb_url(p["asset_id"], p["idx"]),
                        "keyframe_url": paths.keyframe_url(p["asset_id"], p["idx"]),
                    }
                    for p in item.get("previews", [])
                ]
                bookshelf_items.append(item_copy)
        except Exception:
            bookshelf_items = []

        if shelf_clean:
            shelf_detail = next((item for item in bookshelf_items if item["key"] == shelf_clean), None)
            if not shelf_detail:
                label_map = {
                    "category": labels.get(("subject_class", shelf_clean), shelf_clean),
                    "author": shelf_clean,
                    "platform": {"bilibili": "B站", "youtube": "YouTube", "local": "本地/其它"}.get(shelf_clean, shelf_clean),
                }
                shelf_detail = {
                    "key": shelf_clean,
                    "label": label_map.get(view_clean, shelf_clean),
                    "asset_count": 0,
                    "shot_count": total,
                    "previews": [],
                    "subclasses": [],
                }

    prev_url, next_url = _page_urls(view_path("shots", view_clean), _url_filters(f), page_num, pages)
    took_ms = round((time.perf_counter() - t0) * 1000, 1)

    # 检索模式自述（卡 t_496e9e00 缺陷 C）：**这一页**走的是 `db.list_shots()` 的字面命中，
    # 不是 `/api/search` 的语义召回 —— 所以这里如实报 `keyword`，而不是去读开关。
    # 旧形态让前端读 `/api/settings/semantic` 自己拼，开关一开就无条件宣称「语义模式」，
    # 用户看到的模式与真实执行路径完全脱钩（正是缺陷 C 的前端半边）。
    try:
        sem_on = bool(embedding.SEMANTIC_SEARCH_WIRED and embedding.semantic_enabled())
    except Exception:  # noqa: BLE001 - 模式提示是附加信息，不许把页面带崩
        sem_on = False

    badge_map = {
        "hybrid": "混合",
        "semantic": "语义",
        "keyword": "关键词",
    }
    badge = badge_map.get(actual_mode, "关键词")

    if actual_mode == "hybrid":
        label = "混合检索模式 · 关键词+语义RRF融合"
        note = "本页采用关键词与语义向量 RRF 混合打分排序"
    elif actual_mode == "semantic":
        label = "语义检索模式 · 向量余弦距离召回"
        note = "本页按语义向量余弦相似度召回"
    else:
        if req_mode in ("semantic", "hybrid") and (f.get("q") or "").strip():
            # 请求了语义/混合但实际降级或回退为关键词
            label = f"关键词模式 · 语义回退（{sem_error or '未命中语义向量'}）"
            note = sem_error or "语义召回失败或未开启，已回退为关键词匹配"
        else:
            label = "关键词模式 · 字面匹配" if sem_on else "关键词模式 · 语义检索未开启"
            note = "本页按字面命中（db.list_shots）" if sem_on else "语义检索关着：结果只按字面命中"

    search_meta = {
        "mode": actual_mode,
        "search_mode": actual_mode,
        "state": actual_mode,
        "semantic_configured": sem_on,
        "semantic_state": sem_state,
        "badge": badge,
        "label": label,
        "note": note,
    }
    if sem_error:
        search_meta["semantic_error"] = sem_error
    if sem_distinct is not None:
        search_meta["semantic_distinct"] = sem_distinct
    if sem_hits is not None:
        search_meta["semantic_hits"] = sem_hits

    context: dict[str, Any] = {
        "title": f"分镜镜头 · {SHOT_VIEW_LABELS.get(view_clean, '按博主')}",
        "nav": "shots",
        "stats": stats,
        "shots": shots,
        "total": total,
        "took_ms": took_ms,
        "q": f.get("q") or "",
        "search_meta": search_meta,
        "search_mode": actual_mode,
        "sort": f.get("sort") or "relevance",
        "view": view_clean,
        "shelf": shelf_clean,
        "bookshelf_items": bookshelf_items,
        "shelf_detail": shelf_detail,
        "view_counts": db.bookshelf_counts(),
        "active_chips": _active_chips(f, labels),
        "total_all": stats["total_shots"] if stats else None,
        "filtered": _is_filtered(f),
        "page": page_num,
        "pages": pages,
        "page_size": page_size,
        "offset": next_offset,
        "limit": page_size,
        "has_more": next_offset < int(total or 0),
        "query_string": _query_string(f),
        "prev_url": prev_url,
        "next_url": next_url,
        "quality_options": QUALITY_OPTIONS,
        "band_options": BAND_OPTIONS,
        "filters": _filters_context(f),
        "facets": facets,
    }

    try:
        if frag == "filters":
            body = render("_filters.html", **context)
        elif frag == "cards":
            body = render("_cards.html", items_only=False, **context)
        elif frag == "items":
            body = render("_cards.html", items_only=True, **context)
        else:
            body = render("shots.html", **context)
    except jinja2.TemplateError as exc:
        return _error_page(f"页面渲染失败（{type(exc).__name__}）", 500, retry_url)

    response = HTMLResponse(body)
    if frag == "items":
        response.headers["X-Shots-Total"] = str(total)
        response.headers["X-Shots-Next-Offset"] = str(next_offset)
    return response


@app.get("/api/assets")
def api_assets(
    quality_status: str | None = None,
    motion_band: str | None = None,
    tagged: str | None = None,
) -> JSONResponse:
    try:
        rows = db.list_assets(
            quality_status=quality_status or None,
            motion_band=motion_band or None,
            tagged=parse_tagged(tagged),
        )
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_unavailable", "detail": type(exc).__name__}, status_code=503)

    # `local_path` / `poster_idx` 只给页面用，不进 JSON 契约（也不外露本地路径）
    items = [
        {k: _jsonable(v) for k, v in row.items() if k not in _ASSET_PAGE_ONLY_KEYS}
        for row in rows
    ]
    return JSONResponse({"count": len(items), "items": items})


@app.get("/api/assets/{asset_id}")
def api_asset_get(asset_id: str) -> JSONResponse:
    """获取指定资产的完整信息及多阶段流水线状态（Pipeline Status）。"""
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的资产 ID: {asset_id}"}, status_code=400)
    try:
        detail = db.get_asset_detail(aid)
        if not detail:
            return JSONResponse({"error": "not_found", "detail": f"未找到资产 #{aid}"}, status_code=404)
        return JSONResponse({"ok": True, "asset": detail})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "server_error", "detail": str(exc)}, status_code=500)


@app.post("/api/assets/{asset_id}/bgm")
async def api_asset_recognize_bgm(asset_id: str) -> JSONResponse:
    """对指定资产运行 BGM 听歌识曲并落库。"""
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的资产 ID: {asset_id}"}, status_code=400)
    try:
        raw_path = db.get_asset_raw_path(aid)
        if not raw_path or not Path(raw_path).is_file():
            return JSONResponse({"error": "raw_missing", "detail": f"资产 #{aid} 原片文件不存在"}, status_code=404)
        asset = db.get_asset(aid) or {}
        dur = float(asset.get("duration_sec") or 0.0)
        res = await bgm_module.recognize_asset_bgm_async(raw_path, duration_sec=dur)
        db.update_asset_bgm_info(aid, res)
        return JSONResponse({"ok": True, "asset_id": aid, "bgm_info": res})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "server_error", "detail": str(exc)}, status_code=500)



@app.get("/api/shots")
def api_shots(
    asset_id: str | None = None,
    quality_status: str | None = None,
    motion_band: str | None = None,
    tagged: str | None = None,
    shot_scale: list[str] | None = Query(default=None),
    camera: list[str] | None = Query(default=None),
    # 内容方向三列：`db.count_shots/_where` 一直支持，但 HTTP 层漏了这三个参数 ——
    # 传了会被**静默忽略**（`/api/shots?subject_class=game` 返回全库 172,959 而不是 18,754），
    # 比报错更坏：调用方会以为「库里没有这个维度」。与 `/shots/all` 页面对齐。
    subject_class: list[str] | None = Query(default=None),
    subject_subclass: list[str] | None = Query(default=None),
    media_type: list[str] | None = Query(default=None),
    direction: list[str] | None = Query(default=None),
    mood_primary: list[str] | None = Query(default=None),
    usability: list[str] | None = Query(default=None),
    hue_bucket: list[str] | None = Query(default=None),
    dur_min: str | None = None,
    dur_max: str | None = None,
    tag_state: str | None = None,
    author: str | None = None,
    platform: str | None = None,
    is_favorite: str | None = None,
    usable_only: str | None = None,
    show_rejected: str | None = None,
    limit: str | None = None,
    offset: str | None = None,
) -> JSONResponse:
    f = _collect_filters(
        asset_id=asset_id, quality_status=quality_status, motion_band=motion_band,
        tagged=tagged, shot_scale=shot_scale, camera=camera,
        dur_min=dur_min, dur_max=dur_max, tag_state=tag_state, direction=direction,
        subject_class=subject_class, subject_subclass=subject_subclass,
        media_type=media_type,
        mood_primary=mood_primary, usability=usability, hue_bucket=hue_bucket,
        author=author, platform=platform, is_favorite=is_favorite,
        usable_only=usable_only, show_rejected=show_rejected,
    )
    limit_int = parse_int(limit)
    offset_int = parse_int(offset)
    try:
        total = db.count_shots(**f)
        rows = db.list_shots(**f, limit=limit_int, offset=offset_int)
        # 「可用 / 全库」两个计数：**复用 facets 的同一次扫描**，不另写一条 count SQL
        # （面板首屏本来就要算 facets，两处各算必然出现「页头 8.1 万、API 8.3 万」）。
        # 必须自带兜底：这一对数字是**附加呈现**，缺了只是少一句说明，绝不能把整条
        # `/api/shots` 变成 503（实测踩过：facets 桩里没有 shelf 键 → KeyError → 503，
        # 主数据 items 明明算得出来）。兜底也只降级为 `None`，不许合成假数字。
        shelf_pair = None
        try:
            fac = db.facets(**f)
            u, a = fac.get("usable_count"), fac.get("all_count")
            if u is not None and a is not None:
                shelf_pair = {"usable": int(u), "all": int(a),
                              "effective": int(u) if f[shelf.PARAM_USABLE] else int(a)}
        except Exception:  # noqa: BLE001
            shelf_pair = None
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_unavailable", "detail": type(exc).__name__}, status_code=503)

    labels = _labels()
    items = [shot_json(row, labels) for row in rows]
    payload = {
        "total": total,
        "count": len(items),
        "limit": limit_int or db.PAGE_SIZE_DEFAULT,
        "offset": offset_int or 0,
        # 档位自述 + 双计数：调用方必须能看出这份结果是不是「只看可用」筛过的。
        # 没有这两个字段，数出 8 万条会被当成「库里有 8 万条」。
        "usable_only": f[shelf.PARAM_USABLE],
        "show_rejected": f[shelf.PARAM_SHOW_REJECTED],
        "shelf": shelf_pair,
        "items": items,
    }
    return JSONResponse(payload)


@app.get("/api/stats")
def api_stats() -> JSONResponse:
    try:
        payload = db.stats()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_unavailable", "detail": type(exc).__name__}, status_code=503)
    # 打标进度同样是「读心跳、不查库」—— 与 /health 共用 panel/tagging.py 一份实现，
    # 免得两处字段名/口径分叉（用户会拿 /api/stats 做图表，字段一改就是静默错）。
    try:
        payload["tagging"] = tagging.status_payload()
    except Exception as exc:  # noqa: BLE001
        payload["tagging"] = {"source": "error", "error": type(exc).__name__}
    return JSONResponse(payload)


@app.get("/api/taxonomies")
def api_taxonomies(kind: str | None = Query(default=None)) -> JSONResponse:
    """词表 JSON（只读）。`?kind=usability` 单查一个 kind；不传返回全部。

    前端筛选弹层与 E2E 验收都以这里为对照源——模板不许硬编码词表值。
    """
    try:
        labels = db.taxonomy_labels()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_unavailable", "detail": type(exc).__name__}, status_code=503)
    kinds: dict[str, list[dict[str, str]]] = {}
    for (k, v), label_zh in sorted(labels.items()):
        if kind and k != kind:
            continue
        kinds.setdefault(k, []).append({"value": v, "label": label_zh})
    return JSONResponse({"ok": True, "kinds": kinds})


@app.get("/api/search")
def api_search(
    q: str = "",
    limit: str | None = None,
    offset: str | None = None,
    subject_class: list[str] | str | None = Query(default=None),
    subject_subclass: list[str] | str | None = Query(default=None),
    media_type: list[str] | str | None = Query(default=None),
    camera: list[str] | str | None = Query(default=None),
    shot_scale: list[str] | str | None = Query(default=None),
    motion_band: list[str] | str | None = Query(default=None),
    dur_min: str | None = None,
    dur_max: str | None = None,
    has_tag: str | None = None,
    asset_id: str | None = None,
    sort: str | None = None,
    cursor: str | None = None,
    fuzzy: str | None = None,
    usable_only: str | None = None,
    with_shelf: str | None = None,
    # 检索模式（卡 t_af2aa9a1）：`/api/search` 原来**没有**这个参数 —— 传了也被 FastAPI
    # 静默丢掉，于是 `?search_mode=semantic` 走的是默认路径（语义开跑但等权 RRF），
    # 报出来的 mode 是 `hybrid`。用户的「语义搜索」诉求与真实排序完全脱钩。
    search_mode: str | None = None,
    mode: str | None = None,
) -> JSONResponse:
    """关键词检索（给 agent 与面板共用）。**实现在 `panel/search.py`**，这里只做 HTTP 适配。

    契约与既有 `/api/*` 一样：**只读 GET、无副作用、失败统一 503 + `error` 字段**。

    | 参数 | 说明 |
    |---|---|
    | `q` | 关键词，空白切词、**词间 AND**、字段间 OR |
    | `subject_class` / `subject_subclass` / `media_type` / `shot_scale` / `camera` / `motion_band` | 多值（重复参数或逗号分隔），**同维 OR、跨维 AND** |
    | `dur_min` / `dur_max` | 时长区间（秒） |
    | `has_tag` | `yes` / `no`（是否已语义打标） |
    | `asset_id` | 限定某条资产 |
    | `sort` | `relevance`（默认）/ `dur_asc` / `dur_desc` / `motion_desc` / `newest` |
    | `limit` / `offset` | 分页；`limit` 默认 60、上限 240 |
    | `cursor` | keyset 游标（上一页返回的 `next_cursor`），深翻页用它而不是大 `offset` |
    | `fuzzy` | `1` 时额外接受 pg_trgm 模糊匹配（英文/长词容错，中文短词收益很小） |

    响应带 `total`（= `total_count`）、`took_ms`、`next_cursor`，每条命中带 `score`。
    ⚠️ 空关键词且无任何筛选条件时返回 400：不做全库 dump，避免被当成导出接口。
    """
    want = (q or "").strip()
    raw_params = dict(
        q=want, limit=limit, offset=offset, cursor=cursor, fuzzy=fuzzy,
        subject_class=subject_class, subject_subclass=subject_subclass,
        media_type=media_type, camera=camera, shot_scale=shot_scale,
        motion_band=motion_band, dur_min=dur_min, dur_max=dur_max,
        has_tag=has_tag, asset_id=asset_id, sort=sort,
        # 检索层默认档与面板同一个开关（卡 t_3bdcc58c / t_fd79a057：默认值必须在服务端
        # 生效，否则 agent 直连 API 与面板看到的是两个数据集，「结果数」永远对不上）。
        # 卡 t_fd79a057 起默认 = 全库（不滤口播）；`usable_only=1` 只看可用；
        # `with_shelf=1` 额外返回「可用 / 全库」双计数。
        usable_only=usable_only, with_shelf=with_shelf,
        # 检索模式透传（卡 t_af2aa9a1）：`search_mode` 是正名，`mode` 是别名。
        # 取值校验在 `search.normalize_params()` 里（只认 keyword|semantic|hybrid，
        # 其它值退化成 None = 缺省档：语义照跑、按等权 RRF 融合，与面板 `/shots` 同一份口径）。
        search_mode=search_mode, mode=mode,
    )
    if search_layer.is_empty(search_layer.normalize_params(**raw_params)):
        return JSONResponse(
            {"error": "bad_request",
             "detail": "q or one of subject_class/subject_subclass/media_type/camera/"
                       "shot_scale/motion_band/dur_min/dur_max/has_tag/asset_id is required"},
            status_code=400,
        )
    try:
        page = search_layer.search_page(**raw_params)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_unavailable", "detail": type(exc).__name__},
                            status_code=503)

    rows = page["items"]
    total = page["total"]
    took_ms = page["took_ms"]
    labels = _labels()
    # 卡 t_ad876545：真实模式由检索层 page["search_mode"] 透传（hybrid/semantic/keyword）
    mode = page.get("search_mode") or embedding.search_mode()
    semantic_configured = embedding.semantic_enabled()
    items = []
    for row in rows:
        item = shot_json(row, labels)
        # 检索结果额外带资产级分类 + 标题 + 绝对路径（agent 拿这一条就够引用，不必再查一次）
        item["title"] = row.get("title") or row.get("asset_title") or item["asset_name"]
        item["bvid"] = row.get("bvid")
        item["keyframe"] = item["keyframe_url"]
        item["thumb"] = item["thumb_url"]
        item["source_video"] = item["local_abs"]
        item["frame"] = item.get("frame_desc")
        item["description"] = item.get("description") or item.get("frame_desc")
        item["score"] = row.get("score", 1.0)
        item["asset_subject_class"] = row.get("asset_subject_class")
        item["asset_subject_subclass"] = row.get("asset_subject_subclass")
        item["asset_media_type"] = row.get("asset_media_type")
        item["mood"] = row.get("mood")
        item["color_tone"] = row.get("color_tone")
        # 命中来源：透传 match_kind（`hybrid` / `semantic` / `keyword`）
        item["match"] = row.get("match_kind") or mode
        item["match_kind"] = row.get("match_kind") or mode
        items.append(item)

    return JSONResponse({
        "total": total,
        "total_count": total,
        "took_ms": took_ms,
        "query": want,
        "search_mode": mode,
        # ── 语义分支如实自述（卡 t_496e9e00 缺陷 C）─────────────────────────────
        # `search_mode` 是「结果怎么来的」；下面三个字段是「语义那一路怎么了」。
        # 前端据此显示一行提示（「语义模型加载中」「语义检索暂不可用，已回退关键词」），
        # agent 据此判断要不要重试 —— 静默降级在这里被彻底消灭。
        "semantic_attempted": bool(page.get("semantic_attempted")),
        "semantic_state": page.get("semantic_state") or "off",
        "semantic_error": page.get("semantic_error"),
        # 语义通道本次**真的**贡献了多少条（卡 t_af2aa9a1 第 3 项）。0 ⇒ state=empty。
        # 没有这个数就只能靠「语义模式却全是关键词结果」猜，那正是本卡要消灭的静默。
        "semantic_hits": page.get("semantic_hits"),
        # 语义候选集里不同距离值的个数（1 = 全并列，排序无意义；卡 t_496e9e00 缺陷 B）
        "semantic_distinct": page.get("semantic_distinct"),
        # `total` 数的是什么（卡 t_6ede0705 缺陷 1）：语义模式下它是「候选集内**可返回**
        # 的行数」（受 cand_limit 约束，但一直翻页能消费完），与关键词命中数**不是**一回事
        # —— 改前 `q=低沉的悲伤氛围` 的 total 被关键词口径数成 0，页头「0 个结果」而
        # 同页铺满语义卡。agent 拿 total 做判断前必须先看这个字段。
        "total_scope": page.get("total_scope") or "keyword",
        "semantic_configured": semantic_configured,
        # 语义检索**实际**用的模型名（卡 t_203d84b1 #6）：`shot_embeddings` 同一 shot
        # 可挂多种 model 的向量，召回必须按 model 过滤，否则不同语义空间的向量会混进结果。
        # 这里把「过滤用的那个 model」如实报出来，验收才不用靠猜。
        "semantic_model": embedding.resolved_model() if semantic_configured else "",
        # 档位自述（卡 t_3bdcc58c / t_fd79a057）：`usable_only` 是**本次请求实际生效**的
        # 档位，不是开关状态。默认档是 OFF（看全库），此时 `total` 就是全库口径的命中数。
        "usable_only": page.get(shelf.PARAM_USABLE, shelf.gate_default_on()),
        "shelf": page.get("shelf"),
        "count": len(items),
        "limit": page["limit"],
        "offset": page["offset"],
        "sort": page["sort"],
        "fuzzy": page["fuzzy"],
        # keyset 分页：把上一页最后一行的游标原样带回，比 offset 深翻页快一个量级
        "next_cursor": page["next_cursor"],
        "items": items,
    })


# --------------------------------------------------------------------------- #
# 静态资源（只服务 panel/static/ 下的 .js / .css）
# --------------------------------------------------------------------------- #

@app.get("/static/{name}")
def static_file(name: str) -> Response:
    media_type = _STATIC_TYPES.get(Path(name).suffix.lower())
    if media_type is None:
        return JSONResponse({"error": "not_found", "detail": "only .js and .css are served"}, status_code=404)
    try:
        path = paths.safe_child(STATIC_DIR, name)
    except paths.UnsafePath as exc:
        return JSONResponse({"error": "unsafe_path", "detail": str(exc)}, status_code=400)
    if not path.is_file():
        return JSONResponse({"error": "not_found", "detail": "static file missing"}, status_code=404)
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


# --------------------------------------------------------------------------- #
# 图片（路径穿越防护）
# --------------------------------------------------------------------------- #

def _serve_image(resolver, asset_id: str, name: str) -> Response:
    try:
        path = resolver(asset_id, name)
    except paths.UnsafePath as exc:
        return JSONResponse({"error": "unsafe_path", "detail": str(exc)}, status_code=400)
    except paths.MissingFile:
        return JSONResponse({"error": "not_found", "detail": "image missing on disk"}, status_code=404)
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


@app.get("/thumbs/{asset_id}/{name}")
def thumb(asset_id: str, name: str) -> Response:
    return _serve_image(paths.resolve_thumb, asset_id, name)


@app.get("/keyframes/{asset_id}/{name}")
def keyframe(asset_id: str, name: str) -> Response:
    return _serve_image(paths.resolve_keyframe, asset_id, name)


@app.get("/thumbs/{rest:path}")
def thumbs_rejected(rest: str) -> JSONResponse:
    """兜底：任何不符合 `/thumbs/<digits>/<digits>.jpg` 的请求都在这里被拒。"""
    return JSONResponse(
        {
            "error": "unsafe_path",
            "detail": "thumbnail path must be /thumbs/<asset_id>/<idx>.jpg with numeric parts",
        },
        status_code=404,
    )


@app.get("/keyframes/{rest:path}")
def keyframes_rejected(rest: str) -> JSONResponse:
    return JSONResponse(
        {
            "error": "unsafe_path",
            "detail": "keyframe path must be /keyframes/<asset_id>/<idx>.jpg with numeric parts",
        },
        status_code=404,
    )


# --------------------------------------------------------------------------- #
# 设计逆向截图（/design-shots/<filename>.jpg）
#
# 截图由 design_service 写进 DESIGN_SNAPSHOT_DIR，文件名形如
# `design_https_stripe_com_1792813521.jpg`（自带时间戳）。这里只做两件事：
# 形状白名单 + 落点断言，然后 FileResponse 直出。**不用 StaticFiles 裸挂目录**：
# 那样会连目录列表一起暴露，也没有任何过滤面。
# --------------------------------------------------------------------------- #

#: 截图文件名白名单：只允许字母/数字/下划线/点/连字符，且必须是 .jpg
_DESIGN_SHOT_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*\.jpg$")


@app.get("/design-shots/{filename}")
def design_shot(filename: str) -> Response:
    """只读直出设计逆向截图（带长缓存，文件名内含时间戳）。"""
    if not _DESIGN_SHOT_NAME.match(filename or ""):
        return JSONResponse(
            {"error": "unsafe_path", "detail": "filename must be <name>.jpg with [A-Za-z0-9_.-]"},
            status_code=404,
        )
    try:
        path = paths.safe_child(design_service.DESIGN_SNAPSHOT_DIR, filename)
    except paths.UnsafePath as exc:
        # 形状合法但解析后跑出快照目录（符号链接绕过）——按不存在处理，不泄漏路径
        return JSONResponse({"error": "unsafe_path", "detail": str(exc)}, status_code=404)
    if not path.is_file():
        return JSONResponse({"error": "not_found", "detail": "design snapshot missing on disk"}, status_code=404)
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={
            # 文件名带时间戳 → 内容不可变，可放心长缓存
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/design-shots/{rest:path}")
def design_shots_rejected(rest: str) -> JSONResponse:
    """兜底：带斜杠的路径（含 `..` / 编码穿越）一律 404，绝不落到文件系统。"""
    return JSONResponse(
        {"error": "unsafe_path", "detail": "design shot path must be /design-shots/<filename>.jpg"},
        status_code=404,
    )


# --------------------------------------------------------------------------- #
# 原片流：热层直读本地 / 冷层经 AList 代理（支持 Range 拖动）
# --------------------------------------------------------------------------- #

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _parse_range(header: str, size: int | None) -> tuple[int, int] | None:
    """解析单区间 `Range`。

    返回 `(start, end_inclusive)`；`None` 表示按整片返回（无 Range 或 size 未知）；
    非法/越界抛 `ValueError`（由调用方回 416，别让 ffmpeg/浏览器拿到半截数据）。
    """
    m = _RANGE_RE.match((header or "").strip())
    if not m:
        raise ValueError("unsupported range")
    start_s, end_s = m.group(1), m.group(2)
    if size is None or size <= 0:
        if not start_s and not end_s:
            raise ValueError("empty range")
        return None  # 大小未知：忽略 Range，退回整片（远端 size 缺失的罕见情形）
    if not start_s:  # `bytes=-N`：最后 N 字节
        n = int(end_s or 0)
        if n <= 0:
            raise ValueError("empty suffix range")
        start = max(0, size - n)
        end = size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    if start >= size or end < start:
        raise ValueError("range out of bounds")
    return start, min(end, size - 1)


@app.api_route("/media/{asset_id}", methods=["GET", "HEAD"])
def media_stream(asset_id: str, request: Request) -> Response:
    """原片字节流（`<video>` 播放 / 拖动）。

    为什么不让前端直连 AList `/dav`：那需要把 WebDAV 凭据交给浏览器，而且面板同源策略
    与缓存头都会失效。这里由面板代理：热层直接读本地文件，冷层用 `rclone cat
    --offset/--count` 按 Range 取字节，**不整片落地**，所以拖动进度条不会等整段下载。
    """
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的资产 ID: {asset_id}"},
                            status_code=400)
    try:
        handle = media.resolve_asset(aid)
    except media.MediaUnavailable as exc:
        return JSONResponse({"error": "media_unavailable", "detail": str(exc)}, status_code=404)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_error", "detail": type(exc).__name__}, status_code=503)

    size: int | None
    if handle.has_local and handle.local_path is not None:
        size = handle.local_path.stat().st_size
    else:
        size = handle.remote_size

    range_header = request.headers.get("range")
    try:
        span = _parse_range(range_header, size) if range_header else None
    except ValueError:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size or 0}"})

    headers = {"Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff"}
    if span is None:
        status = 200
        start, length = 0, size
    else:
        start, end = span
        length = end - start + 1
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if length is not None:
        headers["Content-Length"] = str(length)

    if request.method == "HEAD":
        # 播放器/监控探活只关心元信息；不要把整段字节流推给 HEAD 请求
        return Response(status_code=status, headers=headers, media_type="video/mp4")

    return StreamingResponse(
        handle.open_stream(start, length), status_code=status, media_type="video/mp4",
        headers=headers,
    )


# --------------------------------------------------------------------------- #
# 核心增强控制与写操作 API（安全删除 / 守护控制 / 导入排队 / 收藏切换）
# --------------------------------------------------------------------------- #

@app.post("/api/assets/{asset_id}/quality")
async def api_asset_quality(asset_id: str, request: Request) -> JSONResponse:
    """人工裁决一条资产的素材面状态（卡 t_3bdcc58c）。**只有可见性，没有删除**。

    入参（JSON）：`{"quality_status": "rejected|accepted|pending_review|…",
                   "reject_reason": "commercial" | "commercial: 命中 12 次" | null}`

    三条硬约束（都是「不许破坏性删除」这条铁律的实现层形态）：
      1. 取值受控：`quality_status` 与 `reject_reason` 的词表正本是库层 CHECK +
         `panel/usability.py`，这里在落库前再验一次，非法值 400（自由文本进不了库，
         免得「这条是广告」「ad」「广告!!!」三种写法各判一档）；
      2. **只改两个列**，`shots` 行、原片文件、截帧文件一律不动 —— 撤销就是再 POST 一次
         `accepted`，历史可逆；
      3. 没有 DELETE 路由：要「删」就 reject，数据留在库里（`?show_rejected=1` 随时看回）。
    """
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的资产 ID: {asset_id}"},
                            status_code=400)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad_request",
                             "detail": "需要 JSON 对象：{quality_status, reject_reason?}"},
                            status_code=400)
    status = body.get("quality_status")
    reason = body.get("reject_reason")
    if not isinstance(status, str) or not status:
        return JSONResponse({"error": "bad_request",
                             "detail": f"quality_status 必填，受控取值：{QUALITY_OPTIONS}"},
                            status_code=400)
    if reason is not None and not isinstance(reason, str):
        return JSONResponse({"error": "bad_request",
                             "detail": "reject_reason 需要字符串或 null"}, status_code=400)

    try:
        out = db.set_asset_quality(aid, status.strip(), reason.strip() if reason else None)
    except (shelf.BadQualityStatus, shelf.BadRejectReason) as exc:
        # 受控词表拦下：把「合法取值」原样回给调用方，前端能直接提示，不用猜
        return JSONResponse({"error": "uncontrolled_value", "detail": str(exc),
                             "quality_status_options": QUALITY_OPTIONS,
                             "reject_reason_codes": list(shelf.REJECT_REASON_CODES)},
                            status_code=400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_error", "detail": type(exc).__name__}, status_code=500)
    if out is None:
        return JSONResponse({"error": "not_found", "detail": f"未找到资产 #{aid}"}, status_code=404)
    return JSONResponse({"ok": True, **out})


@app.get("/api/adjudication")
def api_adjudication_queue() -> JSONResponse:
    """广告裁决队列的 JSON 形态（卡 t_44be9bc4）。

    页面（`/adjudication`）与接口读的是**同一个** `adjudication.queue()`，所以
    「已裁决 N / 104」这类数字只有一个真源，不会页面一个数、接口另一个数。
    """
    try:
        data = adj.queue()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_error", "detail": type(exc).__name__}, status_code=500)
    rows = [
        {
            "asset_id": r["asset_id"],
            "title": r["title"],
            "tier": r["tier"],
            "hits": r["hits"],
            "title_hits": r["title_hits"],
            "density_per_1k": r["density_per_1k"],
            "terms": [[t, c] for t, c in r["terms"]],
            "located_sec": r["located_sec"],
            "first_sec": r["first_sec"],
            "last_sec": r["last_sec"],
            "located_share_pct": r["located_share_pct"],
            "duration_sec": r["duration_sec"],
            "state": r["state"],
            "state_label": r["state_label"],
            "adjudicated": r["adjudicated"],
        }
        for r in data["rows"]
    ]
    return JSONResponse({"ok": True, "summary": data["summary"], "rows": rows})


#: 裁决页三个动作 → 账本受控取值（`undo` = 撤销 = 删账本 + 把因商业判掉的放回主库）
ADJ_ACTIONS: dict[str, str | None] = {
    "reject": "commercial",
    "allow": "not_commercial",
    "undo": None,
}


@app.post("/api/adjudication/{asset_id}")
async def api_adjudication_decide(asset_id: str, request: Request) -> JSONResponse:
    """对一条商业信号候选下人工裁决（卡 t_44be9bc4 ②）。

    入参（JSON）：`{"action": "reject" | "allow" | "undo"}`

    语义（与 `panel/adjudication.py` 的账本口径一一对应）：
      * `reject` → 账本记 `commercial`，资产 `quality_status=rejected`
        （`reject_reason='commercial: 人工裁决'`），立刻从默认检索面消失；
      * `allow`  → 账本记 `not_commercial`，资产回 `accepted`（含把机器前置挂起的那条放出来）；
      * `undo`   → 删账本；若资产正因商业被判掉，一并回 `accepted`。

    **三条路径都不删资产行、不删镜头、不碰原片文件**（用户铁律：禁破坏性删除）。
    响应里带 `summary`（进度），前端据此即时刷新「已裁决 N / 104」而不用二次请求。
    """
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的资产 ID: {asset_id}"},
                            status_code=400)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad_request",
                             "detail": "需要 JSON 对象：{action: reject|allow|undo}"},
                            status_code=400)
    action = body.get("action")
    if not isinstance(action, str) or action.strip().lower() not in ADJ_ACTIONS:
        return JSONResponse({"error": "bad_request",
                             "detail": f"action 受控取值：{sorted(ADJ_ACTIONS)}",
                             "actions": sorted(ADJ_ACTIONS)}, status_code=400)
    action = action.strip().lower()

    try:
        out = adj.set_decision(aid, ADJ_ACTIONS[action])
    except adj.BadDecision as exc:
        return JSONResponse({"error": "uncontrolled_value", "detail": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_error", "detail": type(exc).__name__}, status_code=500)
    if out is None:
        detail = (f"未找到资产 #{aid}" if action == "undo"
                  else f"资产 #{aid} 不在当前商业信号候选里（裁决页只处理候选，不是任意改状态的后门）")
        return JSONResponse({"error": "not_found", "detail": detail}, status_code=404)

    try:
        summary = adj.queue()["summary"]
    except Exception:  # noqa: BLE001
        summary = None
    return JSONResponse({"ok": True, "action": action, **out, "summary": summary})


@app.post("/api/shots/{shot_id}/favorite")
def api_toggle_favorite(shot_id: str) -> JSONResponse:
    """Toggle 镜头收藏状态（is_favorite: true/false）。"""
    sid = parse_int(shot_id)
    if sid is None or sid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的镜头 ID: {shot_id}"}, status_code=400)
    try:
        updated = db.toggle_favorite(sid)
        if not updated:
            return JSONResponse({"error": "not_found", "detail": f"未找到 shot_id={sid} 的记录"}, status_code=404)
        return JSONResponse({"ok": True, "shot_id": sid, "is_favorite": updated["is_favorite"], "favorited_at": _jsonable(updated.get("favorited_at"))})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_error", "detail": type(exc).__name__}, status_code=500)


@app.post("/api/shots/{shot_id}/split")
async def api_split_shot(shot_id: str, request: Request) -> JSONResponse:
    """时间线切刀分割接口与自动入池协议（Split Cut API）。

    入参：
      split_sec: 分割时间点（必须在当前镜头的 start_sec 与 end_sec 之间）
    """
    sid = parse_int(shot_id)
    if sid is None or sid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的镜头 ID: {shot_id}"}, status_code=400)

    split_sec = None
    try:
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            body = await request.json()
            split_sec = body.get("split_sec")
        else:
            split_sec = request.query_params.get("split_sec")
    except Exception:
        split_sec = None

    if split_sec is None:
        return JSONResponse({"error": "invalid_argument", "detail": "必须提供 split_sec 参数"}, status_code=400)

    try:
        split_val = float(split_sec)
    except (TypeError, ValueError):
        return JSONResponse({"error": "invalid_argument", "detail": f"非法的 split_sec 数值: {split_sec}"}, status_code=400)

    try:
        res = cutter_module.execute_split_cut(sid, split_val)
        return JSONResponse({
            "ok": True,
            "message": "切镜成功！新镜头已自动排入后台 AI 打标池",
            **_jsonable(res),
        })
    except ValueError as ve:
        return JSONResponse({"error": "invalid_split_range", "detail": str(ve)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        return JSONResponse({"error": "server_error", "detail": f"{type(exc).__name__}: {exc}"}, status_code=500)


@app.post("/api/shots/{shot_id}/merge_next")
def api_merge_next_shot(shot_id: str) -> JSONResponse:
    """时间线相邻合并接口（Merge Next Shot API）。
    
    支持将当前 shot 与紧邻的下一个 shot 物理合并（恢复为一个镜头），
    并在数据库中记录合并历史 merge_history，实现剪辑可逆。
    """
    sid = parse_int(shot_id)
    if sid is None or sid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的镜头 ID: {shot_id}"}, status_code=400)

    try:
        res = cutter_module.execute_merge_next(sid)
        return JSONResponse({
            "ok": True,
            "message": "镜头合并成功！时间线已动态刷新",
            **_jsonable(res),
        })
    except ValueError as ve:
        return JSONResponse({"error": "cannot_merge", "detail": str(ve)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        return JSONResponse({"error": "server_error", "detail": f"{type(exc).__name__}: {exc}"}, status_code=500)


@app.delete("/api/shots/{shot_id}")
@app.post("/api/shots/{shot_id}/delete")
def api_delete_shot(shot_id: str) -> JSONResponse:
    """安全删除指定镜头记录，并物理删除 keyframes/ 和 thumbs/ 下对应的图片。"""
    sid = parse_int(shot_id)
    if sid is None or sid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的镜头 ID: {shot_id}"}, status_code=400)
    try:
        shot = db.get_shot(sid)
        if not shot:
            return JSONResponse({"error": "not_found", "detail": f"镜头 shot_id={sid} 不存在"}, status_code=404)

        deleted = db.delete_shot(sid)
        if not deleted:
            return JSONResponse({"error": "delete_failed", "detail": f"删除 shot_id={sid} 失败"}, status_code=500)

        # 物理清理关键帧与缩略图
        aid = deleted["asset_id"]
        idx = deleted["idx"]
        purged_files = []
        for root in (config.KEYFRAME_ROOT, config.THUMB_ROOT):
            img_path = root / str(aid) / f"{idx}.jpg"
            if img_path.is_file():
                try:
                    img_path.unlink(missing_ok=True)
                    purged_files.append(str(img_path))
                except OSError:
                    pass

        return JSONResponse({"ok": True, "deleted_shot_id": sid, "asset_id": aid, "idx": idx, "purged_files": purged_files})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "server_error", "detail": str(exc)}, status_code=500)


@app.delete("/api/assets/{asset_id}")
@app.post("/api/assets/{asset_id}/delete")
def api_delete_asset(asset_id: str, delete_source: str = "false", purge_files: str = "false") -> JSONResponse:
    """删除资产主记录，级联删除下属所有 shots，清理关键帧/缩略图目录，按参数物理删除原片。"""
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的资产 ID: {asset_id}"}, status_code=400)
    del_source = (
        delete_source.strip().lower() in ("true", "1", "yes")
        or purge_files.strip().lower() in ("true", "1", "yes")
    )
    try:
        asset = db.get_asset(aid)
        if not asset:
            return JSONResponse({"error": "not_found", "detail": f"资产 asset_id={aid} 不存在"}, status_code=404)

        local_path = asset.get("local_path")
        deleted = db.delete_asset(aid)
        if not deleted:
            return JSONResponse({"error": "delete_failed", "detail": f"删除 asset_id={aid} 失败"}, status_code=500)

        import shutil
        purged_dirs = []
        for root in (config.KEYFRAME_ROOT, config.THUMB_ROOT):
            adir = root / str(aid)
            if adir.is_dir():
                shutil.rmtree(adir, ignore_errors=True)
                purged_dirs.append(str(adir))

        source_deleted = False
        source_path = None
        if del_source and local_path:
            p = Path(local_path)
            if p.is_file():
                try:
                    p.unlink(missing_ok=True)
                    source_deleted = True
                    source_path = str(p)
                except OSError:
                    pass

        return JSONResponse({
            "ok": True,
            "deleted_asset_id": aid,
            "purged_dirs": purged_dirs,
            "source_deleted": source_deleted,
            "source_path": source_path,
        })
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "server_error", "detail": str(exc)}, status_code=500)


# --------------------------------------------------------------------------- #
# 打标进度统一口径（顶栏胶囊条 + 中间总览条同源，杜绝两个数字打架）
# --------------------------------------------------------------------------- #

#: 单轮打标最长运行时间（秒）：3600s 保证排队再多也能跑满一轮再退出。
TAGGING_MAX_SECONDS = 3600

#: 进度块缓存 TTL。/api/tagging/status 被前端每 8s 轮询一次，
#: 每次都 count(*) 10 万行会把只读连接池和打标 UPDATE 顶在一起，所以缓存 60s。
_PROGRESS_TTL_SEC = 60.0
_PROGRESS_CACHE: dict[str, Any] = {"at": 0.0, "data": None}


def _progress_block() -> dict[str, Any]:
    """两个口径的进度细分：运镜识别 (CV / camera) 与语义打标 (VLM / semantic)。

    唯一数据源是 `db.stats()` —— 与页面中间总览条同一条 SQL，
    所以胶囊条与总览条永远显示同一组数字，不会再出现 4.6% / 12.1% 并存。
    """
    # 缓存下沉到 db.stats()（15s 快照），这里直接取 —— 保证页面与接口同一份数字。
    if True:
        s = db.stats()
        cached = {
            "total": int(s["total_shots"]),
            "camera": {
                "key": "camera",
                "label": "运镜识别 (CV)",
                "tagged": int(s["camera_tagged"]),
                "pct": float(s["camera_tagged_pct"]),
            },
            "semantic": {
                "key": "semantic",
                "label": "语义打标 (VLM)",
                "tagged": int(s["desc_tagged"]),
                "pct": float(s["desc_tagged_pct"]),
            },
            "primary": "semantic",   # 真完成度看语义长描述（= schema_version 水位）
        }
        pass
    return dict(cached)


# --------------------------------------------------------------------------- #
# 整片拉片工作台（/videos/{id} + 字幕/时间线导出）
# --------------------------------------------------------------------------- #

def _workbench_asset_view(wb: dict[str, Any], labels: dict[tuple[str, str], str]) -> dict[str, Any]:
    """工作台页头需要的整片展示字段。"""
    a = wb["asset"]
    local_name = Path(a["local_path"]).name if a.get("local_path") else ""
    subject = a.get("subject_class") or ""
    poster_idx = 0 if a.get("shot_count") else None
    up_name = (a.get("up_name") or "").strip()
    # 「这一组作者」是不是真人：中性桶名（未识别博主 / 未知YouTube频道 / 未知来源）
    # 是 `_AUTHOR_EXPR` 的兜底产物，点进去只会落在一个伪专柜上 —— 那种情况下
    # 页头的博主保持纯文本，不给假链接（判据与入库闸同一份：panel/author.py）。
    up_is_real = bool(up_name) and up_name not in db.AUTHOR_PLACEHOLDER_LABELS
    # 时码有理帧率随页面下发：前端 fmtSmpte 用它算帧号，与后端 EDL/CSV 同一真源
    # （panel/timecode.py）。fps 缺失时两侧都落到 DEFAULT_FPS=25，不各编一个默认值。
    fps_num, fps_den = timecode.rational_fps(a.get("fps"))
    return {
        "id": a["id"],
        "title": a.get("title") or "",
        "display_title": a.get("title") or local_name or f"资产 #{a['id']}",
        "up_name": up_name,
        "up_name_is_real": up_is_real,
        "source": a.get("source") or "",
        "bvid": a.get("bvid") or "",
        "duration_sec": a.get("duration_sec") or 0,
        "duration_text": _fmt_dur(a.get("duration_sec")),
        "width": a.get("width"),
        "height": a.get("height"),
        "fps": a.get("fps") or 0,
        "fps_num": fps_num,
        "fps_den": fps_den,
        "quality_status": a.get("quality_status") or "",
        "quality_label": QUALITY_LABELS.get(a.get("quality_status"), a.get("quality_status") or ""),
        "ingested_text": _fmt_ts(a.get("ingested_at")),
        "shot_count": int(a.get("shot_count") or 0),
        "poster_idx": poster_idx,
        "poster_url": paths.keyframe_url(a["id"], poster_idx) if poster_idx is not None else "",
        "subject_label": labels.get(("subject_class", subject), subject),
        "subclass_label": "",
        "local_path": a.get("local_path") or "",
        "storage_tier": a.get("storage_tier") or "local",
        "remote_path": a.get("remote_path") or "",
        "media_url": f"/media/{a['id']}",
        "dav_url": media.dav_url(a["remote_path"]) if a.get("remote_path") else "",
        "semantic_tagged": int(a.get("semantic_cues") or 0),
    }


def _workbench_shot_cards(
    rows: list[dict[str, Any]], labels: dict[tuple[str, str], str], limit: int = 24
) -> list[dict[str, Any]]:
    """胶片条用的镜头卡片（不复用 shot_json：工作台只取少量列，避免整行拼装）。"""
    cards: list[dict[str, Any]] = []
    for row in rows[:limit]:
        aid = int(row["asset_id"])
        idx = int(row["idx"])
        band = row.get("motion_band")
        scale = row.get("shot_scale")
        camera = row.get("camera")
        text = _clean_sem(row.get("description")) or _clean_sem(row.get("frame_desc")) or ""
        cards.append(
            {
                "shot_id": int(row["shot_id"]),
                "idx": idx,
                "start_sec": _jsonable(row.get("start_sec")),
                "end_sec": _jsonable(row.get("end_sec")),
                "dur_sec": _jsonable(row.get("dur_sec")),
                "thumb_url": paths.thumb_url(aid, idx),
                "keyframe_url": paths.keyframe_url(aid, idx),
                "tc_range": fmt_tc_range(row.get("start_sec"), row.get("end_sec")),
                "dur_text": _fmt_dur(row.get("dur_sec")),
                "scale_label": labels.get(("shot_scale", scale), scale) if scale else "",
                "camera_label": labels.get(("camera", camera), camera) if camera else "",
                "motion_band": band or "unverified",
                "band_label": db.MOTION_BAND_LABELS.get(band or "unverified", "未验证"),
                "description": text,
                "is_favorite": bool(row.get("is_favorite")),
                "prompt_image": row.get("prompt_image") or (row.get("tags") or {}).get("prompt_image") if isinstance(row.get("tags"), dict) else row.get("prompt_image"),
                "prompt_video": row.get("prompt_video") or (row.get("tags") or {}).get("prompt_video") if isinstance(row.get("tags"), dict) else row.get("prompt_video"),
            }
        )
    return cards


def _workbench_context(aid: int) -> dict[str, Any] | None:
    """把 db 层聚合结果翻译成模板上下文（含中文标签与返回链接）。"""
    wb = db.asset_workbench(aid)
    if not wb:
        return None
    labels = _labels()
    for item in wb.get("scales") or []:
        item["label"] = labels.get(("shot_scale", item["key"]), item["key"])
    for item in wb.get("camera") or []:
        item["label"] = labels.get(("camera", item["key"]), item["key"])
    asset = _workbench_asset_view(wb, labels)
    up = asset["up_name"]
    wb_view = {k: v for k, v in wb.items() if not k.startswith("_")}
    # 注入流水线状态与真实 BGM 卡片
    wb_view["pipeline"] = db.get_asset_pipeline_status(aid) or {}
    asset_row = db.get_asset(aid) or {}
    bgm_info = asset_row.get("bgm_info") if isinstance(asset_row.get("bgm_info"), dict) else {}
    wb_view["bgm_info"] = bgm_info or {}
    # asset 已经单独整理成 JSON 安全的展示对象（含 datetime/Decimal），这里不再重复下发
    wb_view.pop("asset", None)
    return {
        "asset": asset,
        "wb": wb_view,
        "shots": _workbench_shot_cards(wb["_rows"], labels, limit=1000),
        "total": wb["shot_count"],
        "back_url": f"/assets/author?shelf={quote(up)}" if up else "/assets/author",
        "back_label": up or "视频画册",
    }


# --- 外链唯一出口 ---------------------------------------------------------- #
# 模板与 static/*.js 里**不许**出现任何 scheme 字面量：`tests/test_panel_ui.py` 的
# `test_templates_stay_offline`（扫 panel/templates/*.html）与
# `test_static_assets_reference_no_external_origin`（扫 panel/static/*.js）都是
# assertNotIn / re.search，没有豁免机制。所以「点 BV 号去 B 站」不能写
# `href="https://www.bilibili.com/..."`，改成站内相对路径 + 这里 302。
# 顺带把外链收敛成一处白名单：BV 号必须匹配 `BV[0-9A-Za-z]{10}`，否则 400 ——
# 不允许这个路由变成任意跳转器。
_BVID_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")
_BILIBILI_VIDEO_URL = "https://www.bilibili.com/video/{bvid}"


@app.get("/out/bilibili/{bvid}")
def out_bilibili(bvid: str) -> Response:
    """BV 号 → B 站视频页（302，新标签打开由调用方 `target=_blank` 决定）。"""
    clean = (bvid or "").strip()
    if not _BVID_RE.match(clean):
        return JSONResponse({"error": "bad_bvid"}, status_code=400)
    return RedirectResponse(_BILIBILI_VIDEO_URL.format(bvid=clean), status_code=302)


def _download(text: str, filename: str, media_type: str) -> Response:
    return Response(
        content=text,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/videos/{asset_id}", response_class=HTMLResponse)
def video_workbench_page(request: Request, asset_id: str) -> HTMLResponse:
    """整片拉片工作台：元数据 / 字幕 / 节奏 / 调色 / 达芬奇时间线导出。"""
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return _error_page("无效的资产 ID", 404, "/")
    try:
        ctx = _workbench_context(aid)
        stats = db.stats()
    except Exception as exc:  # noqa: BLE001
        return _error_page(f"数据库读取失败（{type(exc).__name__}）", 503, "/")
    if ctx is None:
        return _error_page(f"没有找到资产 #{aid}", 404, "/")
    return HTMLResponse(
        render(
            "video_workbench.html",
            title="拉片工作台",
            nav="assets",
            stats=stats,
            **ctx,
        )
    )


@app.get("/api/assets/{asset_id}/workbench")
def api_asset_workbench(asset_id: str) -> JSONResponse:
    """整片工作台聚合 JSON（E2E 与外部 agent 用）。"""
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return JSONResponse({"error": "invalid_id"}, status_code=400)
    try:
        ctx = _workbench_context(aid)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_error", "detail": type(exc).__name__}, status_code=500)
    if ctx is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return JSONResponse({"ok": True, **ctx})


@app.get("/api/assets/{asset_id}/subtitles.srt")
def api_asset_srt(asset_id: str) -> Response:
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return JSONResponse({"error": "invalid_id"}, status_code=400)
    try:
        body = db.render_srt(aid)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_error", "detail": type(exc).__name__}, status_code=500)
    if body is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return _download(body, f"asset-{aid}.srt", "application/x-subrip; charset=utf-8")


@app.get("/api/assets/{asset_id}/timeline.edl")
def api_asset_edl(asset_id: str) -> Response:
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return JSONResponse({"error": "invalid_id"}, status_code=400)
    try:
        body = db.render_edl(aid)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_error", "detail": type(exc).__name__}, status_code=500)
    if body is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return _download(body, f"asset-{aid}.edl", "text/plain; charset=utf-8")


@app.get("/api/assets/{asset_id}/timeline.csv")
def api_asset_timeline_csv(asset_id: str) -> Response:
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return JSONResponse({"error": "invalid_id"}, status_code=400)
    try:
        body = db.render_timeline_csv(aid)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_error", "detail": type(exc).__name__}, status_code=500)
    if body is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return _download(body, f"asset-{aid}.csv", "text/csv; charset=utf-8")


@app.post("/api/tagging/start")
def api_tagging_start() -> JSONResponse:
    """脱钩启动后台打标守护引擎。"""
    try:
        res = tagging.start_tagger(max_seconds=TAGGING_MAX_SECONDS)
        res["max_seconds"] = TAGGING_MAX_SECONDS
        return JSONResponse(res)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "start_failed", "detail": str(exc)}, status_code=500)


@app.post("/api/tagging/stop")
def api_tagging_stop() -> JSONResponse:
    """优雅终止后台打标守护进程。"""
    try:
        res = tagging.stop_tagger()
        return JSONResponse(res)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "stop_failed", "detail": str(exc)}, status_code=500)


@app.get("/api/tagging/status")
def api_tagging_status() -> JSONResponse:
    """获取打标运行状态、速率及 ETA（含统一口径的进度细分）。"""
    try:
        payload = tagging.status_payload()
        payload["max_seconds"] = TAGGING_MAX_SECONDS
        try:
            payload["progress"] = _progress_block()
        except Exception as exc:  # noqa: BLE001 - 进度拿不到不影响运行态展示
            payload["progress"] = {"error": type(exc).__name__}
        return JSONResponse(payload)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "status_failed", "detail": str(exc)}, status_code=500)


@app.post("/api/import/preview")
async def api_import_preview(request: Request) -> JSONResponse:
    """预览博主待导入视频列表（POST /api/import/preview）。

    入参：{ "url": "...", "since": "2025-10-24", "limit": 50 }
    """
    raw_url = None
    since = None
    limit = 50
    try:
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            body = await request.json()
            raw_url = body.get("url") or body.get("mid")
            since = body.get("since")
            limit = int(body.get("limit") or 50)
        else:
            q = request.query_params
            raw_url = q.get("url") or q.get("mid")
            since = q.get("since")
            if "limit" in q:
                limit = int(q.get("limit") or 50)
    except Exception:
        raw_url = None

    if not raw_url:
        return JSONResponse({"error": "invalid_argument", "detail": "必须提供 url 或 mid 参数"}, status_code=400)

    try:
        target = importer.parse_import_target(str(raw_url))
        res = importer.preview_import_target(target, since=since, limit=limit)
        return JSONResponse(_jsonable(res))
    except ValueError as exc:
        return JSONResponse({"error": "invalid_target", "detail": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "preview_failed", "detail": str(exc)}, status_code=500)


@app.post("/api/import")
async def api_import(request: Request) -> JSONResponse:
    """支持 url / bvid / mid 排队导入，支持 selected_bvids 选定条目模式。"""
    raw_target = None
    # 初始值只是占位：只有 since_given 为真才会把它交给 create_import_job；
    # 缺省口径由 importer 在调用时现算（别在这里快照日期，卡 t_2e6f8a9d）。
    since: str | None = None
    since_given = False
    selected_bvids: list[str] | None = None
    try:
        # 支持 JSON body 与 query 参数
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            body = await request.json()
            raw_target = body.get("url") or body.get("bvid") or body.get("mid")
            if "since" in body:
                since_given = True
                since = None if body.get("since") is None else str(body.get("since") or "")
            if "selected_bvids" in body and isinstance(body.get("selected_bvids"), list):
                selected_bvids = [str(x) for x in body["selected_bvids"]]
        else:
            q = request.query_params
            raw_target = q.get("url") or q.get("bvid") or q.get("mid")
            if "since" in q:
                since_given = True
                since = None if q.get("since") in ("", "null") else q.get("since")
    except Exception:
        raw_target = None

    if not raw_target:
        return JSONResponse({"error": "invalid_argument", "detail": "必须提供 url, bvid 或 mid 参数"}, status_code=400)

    try:
        target = importer.parse_import_target(str(raw_target))
        job_info = (importer.create_import_job(target, since=since, selected_bvids=selected_bvids) if since_given
                    else importer.create_import_job(target, selected_bvids=selected_bvids))
        return JSONResponse({"ok": True, **job_info})
    except ValueError as exc:
        return JSONResponse({"error": "invalid_target", "detail": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "import_failed", "detail": str(exc)}, status_code=500)


@app.get("/api/import/queue")
@app.get("/api/import/status")
def api_import_status(job_id: str | None = None) -> JSONResponse:
    """查询导入排队进度。"""
    jid = parse_int(job_id) if job_id else None
    try:
        res = importer.get_job_status(jid)
        if "error" in res and res["error"] == "not_found":
            return JSONResponse(res, status_code=404)
        return JSONResponse(_jsonable(res))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "status_failed", "detail": str(exc)}, status_code=500)


# --------------------------------------------------------------------------- #
# 本地素材导入（自托管 P1，卡 t_51818b68）
#
# **只写队列、不跑任务**：本地文件落 `batch_jobs` / `batch_job_items`，消费者由后续卡
# （控制面 queue 化）实现，认领 SQL 见 `panel/local_import.py::CLAIM_JOB_SQL`。
#
# 异常→HTTP 映射集中在一处（`_import_error`），四种失败面各自可分辨：
#   越界/穿越/参数不合法 → 400；目录不存在 → 404；文件太大 → 413；类型不收 → 415。
# 复制与扫描都走 `run_in_threadpool`：8GB 的盘对盘复制不能占着事件循环，
# 否则整个面板（含 /health 与所有页面）在复制期间全部卡死。
# --------------------------------------------------------------------------- #


def _import_error(exc: Exception) -> JSONResponse:
    """把 `panel/local_import.py` 的异常类型映射成 HTTP 语义（顺序：越具体越前）。"""
    if isinstance(exc, local_import.TooLarge):
        return JSONResponse({"error": "too_large", "detail": str(exc)}, status_code=413)
    if isinstance(exc, local_import.UnsupportedMedia):
        return JSONResponse({"error": "unsupported_media", "detail": str(exc)}, status_code=415)
    if isinstance(exc, local_import.NotFoundInput):
        return JSONResponse({"error": "not_found", "detail": str(exc)}, status_code=404)
    if isinstance(exc, local_import.UnsafeInput):
        return JSONResponse({"error": "invalid_input", "detail": str(exc)}, status_code=400)
    return JSONResponse({"error": "import_failed", "detail": str(exc)}, status_code=500)


@app.post("/api/import/upload")
async def api_import_upload(request: Request) -> JSONResponse:
    """本地文件上传 → 落 `INSP_INCOMING_DIR` + 建 pending job。

    只收视频（`mp4/mov/mkv/webm/avi/m4v`）；文件名一律先过 `sanitize_filename()`
    （`../../evil.mp4` → `evil.mp4`，落点再由 `paths.safe_child()` 断言一次）。
    返回体在契约 `{job_id,total_items}` 之外带 `queued/skipped/rejected`：
    被拒的文件必须让用户看到原因，不允许「上传 5 个成功 3 个」这种沉默丢数据。
    """
    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" not in content_type:
        return JSONResponse(
            {"error": "invalid_content_type",
             "detail": "需要 multipart/form-data，文件字段名为 files[]"},
            status_code=400)
    # 早拒：Content-Length 已经超过「单文件上限 × 允许文件数」时不必把整包收进临时文件
    declared = parse_int(request.headers.get("content-length"))
    ceiling = local_import.max_file_bytes() * local_import.max_files()
    if declared is not None and declared > ceiling:
        return JSONResponse(
            {"error": "too_large",
             "detail": f"请求体 {declared} 字节超过上限 {ceiling} 字节"
                       f"（单文件 {local_import.max_file_bytes()} × {local_import.max_files()} 个）"},
            status_code=413)
    try:
        form = await request.form(max_files=local_import.max_files(), max_fields=20)
    except Exception as exc:  # noqa: BLE001 - multipart 坏包/超文件数都在这里
        return JSONResponse({"error": "invalid_multipart", "detail": str(exc)},
                            status_code=400)
    try:
        parts = list(form.getlist("files[]")) or list(form.getlist("files"))
        raw_source = form.get("source")
        raw_rights = form.get("rights")
        result = await run_in_threadpool(
            local_import.save_uploads, parts,
            source=raw_source if isinstance(raw_source, str) else None,
            rights=raw_rights if isinstance(raw_rights, str) else None,
        )
    except Exception as exc:  # noqa: BLE001
        return _import_error(exc)
    finally:
        close = getattr(form, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001 - 关临时文件失败不影响已落盘结果
                pass
    return JSONResponse(result, status_code=202)


def _as_bool(value: Any, default: bool) -> bool | None:
    """宽松布尔：接受 true/false、1/0、"true"/"false"/"1"/"0"；看不懂返回 None（→400）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"1", "true", "yes", "on"}:
            return True
        if token in {"0", "false", "no", "off", ""}:
            return False
    return None


@app.post("/api/import/scan")
async def api_import_scan(request: Request) -> JSONResponse:
    """扫描服务端目录（**只允许 `INSP_INCOMING_DIR` 子树**）→ 建 pending job。

    越界（`/etc`、`../../etc`、指向外部的符号链接）一律 400 并把解析后的真实路径
    写进 detail —— 运维一眼能分清「有人试图穿越」和「路径写错了」。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return JSONResponse(
            {"error": "invalid_body",
             "detail": '需要 JSON: {"path": "<INSP_INCOMING_DIR 子树>", "recursive": true}'},
            status_code=400)
    raw_path = body.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return JSONResponse({"error": "invalid_path", "detail": "path 必须是非空字符串"},
                            status_code=400)
    recursive = _as_bool(body.get("recursive"), True)
    if recursive is None:
        return JSONResponse({"error": "invalid_recursive",
                             "detail": "recursive 必须是布尔值（true/false）"},
                            status_code=400)
    try:
        result = await run_in_threadpool(local_import.scan, raw_path, recursive)
    except Exception as exc:  # noqa: BLE001
        return _import_error(exc)
    return JSONResponse(result, status_code=202)


@app.get("/api/import/jobs/{job_id}")
def api_local_import_job(job_id: str) -> JSONResponse:
    """本地导入进度（前端 1.2s 轮询）：只读、无副作用，绝不触发 watchdog/spawn。"""
    jid = parse_int(job_id)
    if jid is None or jid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的任务 ID: {job_id}"},
                            status_code=400)
    try:
        res = local_import.job_status(jid)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "status_failed", "detail": str(exc)}, status_code=500)
    if res is None:
        return JSONResponse({"error": "not_found", "detail": f"任务 job_id={jid} 不存在"},
                            status_code=404)
    return JSONResponse(res)


@app.get("/api/system/info")
def api_system_info() -> JSONResponse:
    """系统信息（账户页 / 设置页的真实数据源；卡 t_3facc3f3）。

    只读：不写任何东西、不建表、不发起外部请求。**取不到的字段一律 null 并列在
    `unavailable`**，绝不编造。`Cache-Control: no-store` —— uptime / 磁盘剩余每秒都在变，
    被中间层缓存住就是给人看假数据。
    """
    payload = system_info.snapshot()
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.get("/api/session")
def api_session(request: Request) -> JSONResponse:
    """当前会话（单密码模式）：我是谁 / 什么时候登录的 / 从哪来 / 会话还剩多久。

    `login_at` 取自**签名令牌里的签发时间**（`auth.make_token()` 写入），所以是登录那一刻
    的真实时间；旧格式 cookie（`v1.`，没有签发时间）如实返回 null，**不拿当前时间冒充**。
    未启用鉴权时没有「登录」这回事，`auth_mode` 报 `none`、`login_at` 为 null。
    """
    claims = auth.read_token(request.cookies.get(auth.COOKIE_NAME))
    headers = {"Cache-Control": "no-store"}
    if claims is None and auth.enabled():
        # 中间件已经拦过一次，这里是纵深防御：路由自己也不给未登录的人任何东西
        return JSONResponse(
            {"error": "unauthorized", "login": "/login"}, status_code=401, headers=headers
        )
    if claims is None:
        payload: dict[str, Any] = {
            "auth_mode": "none",
            "identity": "owner",
            "login_at": None,
            "ip": auth.client_ip(request),
            "session_expires_in": None,
        }
        return JSONResponse(payload, headers=headers)
    now = time.time()
    payload = {
        "auth_mode": "single-password",
        "identity": "owner",
        "login_at": int(claims.issued_at) if claims.issued_at is not None else None,
        "ip": auth.client_ip(request),
        "session_expires_in": max(0, int(claims.expires_at - now)),
    }
    return JSONResponse(payload, headers=headers)


@app.get("/api/capabilities")
def api_capabilities(fresh: str | None = None) -> JSONResponse:
    """能力表（Lite 版 UI 降级的唯一依据）。每项都来自 env 开关 + 运行时探测，
    **没有任何一项写死 true**。`?fresh=1` 清探测缓存（运维改完 env 想立刻看结果时用）。

    卡 `t_10a51f8f` 增 `semantic` 段：语义检索总开关 + 三 provider 可用性 +
    双水位进度。**关掉时 `mode="keyword"` 并给出人话 `reason`** —— 前端必须能明确
    告诉用户「现在是关键词模式」，不许静默降级。
    """
    fresh_flag = str(fresh or "").strip().lower() in {"1", "true", "yes"}
    try:
        caps = local_import.capabilities(fresh=fresh_flag)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "capabilities_failed", "detail": str(exc)},
                            status_code=500)
    try:
        caps["semantic"] = embedding.capabilities(fresh=fresh_flag)
    except Exception as exc:  # noqa: BLE001
        # 能力探测失败不许把整个能力表打成 500：前端拿到的应是「语义不可用 + 原因」
        caps["semantic"] = {
            "enabled": False, "requested_enabled": False, "mode": "keyword",
            "available": False, "reason": f"能力探测失败：{type(exc).__name__}: {exc}",
            "active_provider": None, "image_embedding": False, "providers": {},
            "progress": {}, "settings_source": "default", "updated_at": None,
        }
    return JSONResponse(caps)


@app.get("/api/settings/semantic")
def api_settings_semantic() -> JSONResponse:
    """语义检索设置（设置页读取）。只读，无副作用。"""
    try:
        settings = embedding.read_settings()
        state = embedding.capabilities()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "settings_unavailable",
                             "detail": f"{type(exc).__name__}: {exc}"}, status_code=503)
    return JSONResponse({"settings": settings, "semantic": state})


@app.post("/api/settings/semantic")
async def api_settings_semantic_save(request: Request) -> JSONResponse:
    """写语义检索设置（**唯一的开关写入口**）。

    请求体：`{"enabled": bool?, "provider": "local|openai|ollama"?, "model": str?}`
    返回：写后的设置 + 新的能力表（前端据此原地刷新，不用再拉一次）。
    """
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_request", "detail": "请求体必须是 JSON"},
                            status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "bad_request", "detail": "请求体必须是对象"},
                            status_code=400)
    enabled = payload.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        return JSONResponse({"error": "bad_request", "detail": "enabled 必须是布尔值"},
                            status_code=400)
    provider_name = payload.get("provider")
    model = payload.get("model")
    try:
        embedding.save_settings(
            enabled=enabled,
            provider_name=(str(provider_name) if provider_name else None),
            model=(str(model) if model else None),
        )
    except embedding.EmbeddingError as exc:
        return JSONResponse({"error": "invalid_setting", "detail": str(exc)},
                            status_code=400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "save_failed",
                             "detail": f"{type(exc).__name__}: {exc}"}, status_code=503)
    return JSONResponse({"ok": True, "settings": embedding.read_settings(),
                         "semantic": embedding.capabilities()})


@app.get("/api/embedding/cost")
def api_embedding_cost(kind: str = embedding.KIND_IMAGE,
                       provider_name: str | None = None,
                       model: str | None = None,
                       sample: str | None = None) -> JSONResponse:
    """成本预估（用户要求「跑之前先看到预计几分钟、多少 MB」）。

    `ms/条` 是**现场微基准**（真图真模型算 N 条取均值），不是拍脑袋的常数。
    微基准要跑模型，所以这个端点比别的慢（local 首次含加载）；前端应当异步调用。
    """
    if kind not in embedding.KINDS:
        return JSONResponse({"error": "bad_request",
                             "detail": f"kind 只能是 {'/'.join(embedding.KINDS)}"},
                            status_code=400)
    try:
        sample_n = max(1, min(64, int(sample))) if sample else 8
    except ValueError:
        sample_n = 8
    try:
        est = embedding.cost_estimate(kind, provider_name=provider_name, model=model,
                                      sample=sample_n)
    except embedding.EmbeddingError as exc:
        return JSONResponse({"error": "provider_unavailable", "detail": str(exc),
                             "kind": kind}, status_code=503)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "estimate_failed",
                             "detail": f"{type(exc).__name__}: {exc}"}, status_code=503)
    return JSONResponse(est)


@app.post("/api/embedding/test-connection")
async def api_embedding_test_connection(request: Request) -> JSONResponse:
    """设置页「测试连接」：真跑一次最小 embedding，返回真实延迟与维度。

    失败返回 `{ok: false, reason: <人话>}` 且 **HTTP 200** —— 这是「探测结果」不是
    「服务错误」，前端要能把它渲染成一行红字而不是一个错误页。
    """
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    name = None
    if isinstance(payload, dict) and payload.get("provider"):
        name = str(payload["provider"])
    try:
        prov = embedding.provider(name, fresh=True)
    except embedding.EmbeddingError as exc:
        return JSONResponse({"ok": False, "provider": name, "reason": str(exc)})
    result = await run_in_threadpool(prov.probe)
    return JSONResponse(result)


@app.post("/api/embedding/enqueue")
async def api_embedding_enqueue(request: Request) -> JSONResponse:
    """把向量化作业写进 `batch_jobs` 队列（开关打开后由 worker 消费）。

    请求体：`{"kind": "image"|"text"|"all", "force": bool?}`
    返回每个 kind 的 `job_id`（已有同 kind 的 pending/running job 时复用，不重复排队）。
    """
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    kind = str((payload or {}).get("kind") or "all")
    force = bool((payload or {}).get("force"))
    kinds = list(embedding.KINDS) if kind == "all" else [kind]
    out: dict[str, Any] = {}
    for k in kinds:
        if k not in embedding.KINDS:
            return JSONResponse({"error": "bad_request",
                                 "detail": f"kind 只能是 all/{'/'.join(embedding.KINDS)}"},
                                status_code=400)
        try:
            out[k] = embedding.enqueue(k, force=force)
        except embedding.EmbeddingError as exc:
            return JSONResponse({"error": "provider_unavailable", "detail": str(exc),
                                 "kind": k}, status_code=503)
    return JSONResponse({"ok": True, "jobs": out,
                         "semantic": embedding.capabilities()})


#: `/api/import/jobs/{id}/retry` 里「这条 job 现在不可重试」的错误码 → 409（卡 t_a3a71ba0）。
#: 缺 target / 参数不合法 / 向量化作业都属于「状态冲突」，不是服务端故障，也不许回 200。
_RETRY_CONFLICT_ERRORS = frozenset({"not_running", "missing_target", "invalid_target",
                                    "not_supported"})


@app.post("/api/import/jobs/{job_id}/retry")
def api_import_retry(job_id: int) -> JSONResponse:
    """重试导入任务中失败/取消的条目并重新排队。

    错误 → HTTP 码是**契约**（卡 t_a3a71ba0）：以前只有 not_found / not_running 有
    非 200 码，其余一律 200，前端 `postJobAction()` 只能靠 body.error 兜，用户看到的
    是「重试失败：…」这种半生不熟的行内提示；而 `missing_target` / `not_supported`
    本质都是「这条 job 不可重试」，属于状态冲突，必须 409。
    """
    try:
        res = importer.retry_import_job(job_id)
        err = res.get("error") if isinstance(res, dict) else None
        if err == "not_found":
            return JSONResponse(res, status_code=404)
        if err in _RETRY_CONFLICT_ERRORS:
            # 状态机互斥：running 再 retry、缺 target、向量化作业（无条目可重排）
            # 都不是成功，是 409
            return JSONResponse(res, status_code=409)
        return JSONResponse(res)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "retry_failed", "detail": str(exc)}, status_code=500)


@app.post("/api/import/jobs/{job_id}/cancel")
def api_import_cancel(job_id: int) -> JSONResponse:
    """取消进行中的导入任务。"""
    try:
        res = importer.cancel_import_job(job_id)
        if "error" in res and res["error"] == "not_found":
            return JSONResponse(res, status_code=404)
        if "error" in res and res["error"] == "not_running":
            # 终态 job 不存在「取消成功」这回事
            return JSONResponse(res, status_code=409)
        return JSONResponse(res)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "cancel_failed", "detail": str(exc)}, status_code=500)


@app.get("/api/import/jobs/{job_id}/log")
def api_import_job_log(job_id: int, lines: int = 80) -> JSONResponse:
    """读取导入任务的 worker 日志尾部（已清洗成可读行，凭据一律打码）。

    面板「详情 → 任务日志」的数据源。只回真实落盘日志；文件不存在就如实说，
    绝不编造「正在下载」之类的假进度。
    """
    try:
        return JSONResponse(importer.read_job_log(job_id, lines=lines))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "log_read_failed", "detail": str(exc)}, status_code=500)


@app.post("/api/import/items/{item_id}/priority")
async def api_import_item_priority(item_id: int, request: Request) -> JSONResponse:
    """插队 / 取消插队：把单条待下载视频置顶（priority=100）或恢复默认（0）。

    body 可选 `{"priority": 100|0}`，缺省 = 插队。真实生效链路：
    写 batch_job_items.priority → worker 每取下一条都按 `priority DESC, id` 重读库
    （scripts/batch_ingest.py::iter_pending_live），下一条就是它。
    """
    priority = importer.PRIORITY_JUMP
    try:
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            body = await request.json()
            if isinstance(body, dict) and "priority" in body:
                priority = int(body.get("priority") or 0)
    except Exception:  # noqa: BLE001 - body 坏了就用默认插队，不因此 500
        priority = importer.PRIORITY_JUMP
    try:
        res = importer.set_item_priority(item_id, priority)
        if res.get("error") == "not_found":
            return JSONResponse(res, status_code=404)
        if res.get("error") == "not_jumpable":
            return JSONResponse(res, status_code=409)
        return JSONResponse(res)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "priority_failed", "detail": str(exc)}, status_code=500)



@app.post("/api/assets/{asset_id}/prioritize")
def api_asset_prioritize(asset_id: str) -> JSONResponse:
    """用户在前台一键将指定视频资产提权至 P0 优先级打标队列。"""
    aid = parse_int(asset_id)
    if aid is None or aid <= 0:
        return JSONResponse({"error": "invalid_id", "detail": f"无效的资产 ID: {asset_id}"}, status_code=400)
    try:
        ok = db.prioritize_asset_tagging(aid, priority=100)
        if not ok:
            return JSONResponse({"error": "not_found", "detail": f"未找到资产 #{aid}"}, status_code=404)
        return JSONResponse({"ok": True, "asset_id": aid, "message": "该视频已成功提权至 P0 队列，后台正在优先为当前视频打标！"})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "server_error", "detail": str(exc)}, status_code=500)



from fastapi.responses import FileResponse
from panel import audio_preview, audio_service, design_service, lyrics

@app.get("/audio", response_class=HTMLResponse)
def page_audio(request: Request) -> HTMLResponse:
    """声音与 BGM 灵感货架专柜页面（含真实音频直链、音效专区与 Openverse 检索）。

    分页契约（历史欠账修复：曾写死「只取最新 50 条」且零分页，836 条曲目里 786 条永远看不到）：
    - `?page=N`   管 BGM 曲目，`?sfx_page=N` 管本地音效，两个独立页码互不影响；
    - 每页 `AUDIO_PAGE_SIZE` 条；页码非法/越界一律 clamp 到 `[1, pages]`，不 404、不 500；
    - 头部胶囊的数字一律来自 `count(*)`（全库口径），绝不用当前页条数冒充总量。
    """
    st = db.stats()
    # 原样保留 URL 上的 query（分页链接要带上其他参数），只取单值即可
    query: dict[str, Any] = dict(request.query_params)
    with db.connect() as conn:
        with conn.cursor() as cur:
            # 诚实计数：全库总量走 count(*)，不是 len(当前页)
            cur.execute("SELECT count(*) AS n FROM audio_tracks")
            total_tracks = int((cur.fetchone() or {}).get("n") or 0)
            cur.execute("SELECT count(*) AS n FROM sfx_library")
            total_sfx = int((cur.fetchone() or {}).get("n") or 0)
            # 「有官方试听」的全库口径：与 audio_preview.preview_payload 的 has_preview 同条件
            # （preview_status='ok' 且 preview_url 非空），保证胶囊与卡片徽章同源
            cur.execute(
                "SELECT count(*) AS n FROM audio_tracks "
                "WHERE preview_status = 'ok' AND preview_url IS NOT NULL AND preview_url <> ''"
            )
            preview_count = int((cur.fetchone() or {}).get("n") or 0)

            pages = max(1, math.ceil(total_tracks / AUDIO_PAGE_SIZE))
            page_num = min(max(1, parse_int(query.get("page")) or 1), pages)
            sfx_pages = max(1, math.ceil(total_sfx / AUDIO_PAGE_SIZE))
            sfx_page_num = min(max(1, parse_int(query.get("sfx_page")) or 1), sfx_pages)

            # 连带来源素材标题：卡片上要显示「BGM 出现在哪个视频」，而不是裸 id
            cur.execute(
                """
                SELECT t.*, a.title AS asset_title, a.bvid AS asset_bvid,
                       a.duration_sec AS asset_duration_sec
                  FROM audio_tracks t
                  LEFT JOIN assets a ON a.id = t.asset_id
                 ORDER BY t.id DESC LIMIT %s OFFSET %s
                """,
                (AUDIO_PAGE_SIZE, (page_num - 1) * AUDIO_PAGE_SIZE),
            )
            tracks = cur.fetchall()
            cur.execute(
                "SELECT * FROM sfx_library ORDER BY id ASC LIMIT %s OFFSET %s",
                (AUDIO_PAGE_SIZE, (sfx_page_num - 1) * AUDIO_PAGE_SIZE),
            )
            sfx_list = cur.fetchall()
    prev_url, next_url = _audio_pager_urls(query, "page", page_num, pages)
    sfx_prev_url, sfx_next_url = _audio_pager_urls(query, "sfx_page", sfx_page_num, sfx_pages)
    # 呈现层收口：每条曲目的播放/下载目标、徽章文案、全曲按钮是否出现，
    # 全部由 preview_payload 依真实数据决定，模板只渲染（UI 不撒谎的唯一入口）
    for t in tracks:
        t.update(audio_preview.preview_payload(t))
    # 外部音效索引（FSD50K / freesound 深链，卡 t_cb56aa88）：数据由后端注入，
    # 模板由 seika 的前端卡消费 —— 本卡不动 panel/templates、panel/static。
    # 表缺失或 DB 抖动**不许把 BGM 页一起打 500**：降级成 None + 错误名，
    # 页面照常 200（当前模板未引用这两个变量，注入只是为了后续卡有数可用）。
    try:
        sfx_ext_stats: dict[str, Any] | None = sfx_external.stats()
        sfx_ext_facets: dict[str, Any] | None = sfx_external.facets(top_labels=24)
        sfx_ext_error: str | None = None
    except Exception as exc:  # noqa: BLE001
        sfx_ext_stats, sfx_ext_facets, sfx_ext_error = None, None, type(exc).__name__
    return HTMLResponse(
        render(
            "audio.html",
            title="声音与BGM",
            nav="audio",
            stats=st,
            tracks=tracks,
            sfx_list=sfx_list,
            # 诚实计数（全库口径）：模板胶囊只准用这三个数，禁用 tracks|length / sfx_list|length
            total_tracks=total_tracks,
            total_sfx=total_sfx,
            preview_count=preview_count,
            # BGM 分页
            page_num=page_num,
            pages=pages,
            prev_url=prev_url,
            next_url=next_url,
            # 本地音效分页（独立页码）
            sfx_page_num=sfx_page_num,
            sfx_pages=sfx_pages,
            sfx_prev_url=sfx_prev_url,
            sfx_next_url=sfx_next_url,
            # 外部音效（FSD50K 元数据索引）—— 与 /api/sfx-external/{stats,facets} 同源同值
            sfx_external_stats=sfx_ext_stats,
            sfx_external_facets=sfx_ext_facets,
            sfx_external_error=sfx_ext_error,
        )
    )


@app.get("/api/audio/{track_id}/lyric")
def api_audio_lyric_download(track_id: int, format: str = "lrc"):
    """下载歌词：默认原始 LRC（带时间轴），`format=txt` 给无时间码纯文本。

    只回真实落库的歌词文本；没有歌词就 404 并说明原因，绝不回空文件。
    """
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, title, artist, lyric_status, lyric_lrc, lyric_tlyric, lyric_source
              FROM audio_tracks WHERE id = %s
            """,
            (track_id,),
        )
        row = cur.fetchone()
    if not row:
        return JSONResponse({"error": "not_found", "detail": "曲目不存在"}, status_code=404)
    text = (row.get("lyric_lrc") or "").strip()
    if row.get("lyric_status") != "ok" or not text:
        return JSONResponse(
            {"error": "no_lyric", "detail": row.get("lyric_status") or "pending",
             "hint": "网易云/酷狗/QQ 三家曲库均未取到该曲歌词"},
            status_code=404,
        )
    if (format or "lrc").lower() == "txt":
        text = lyrics.plain_text(text)
        filename = lyrics.lrc_filename(row["title"], row["artist"], track_id).replace(".lrc", ".txt")
        media_type = "text/plain; charset=utf-8"
    else:
        filename = lyrics.lrc_filename(row["title"], row["artist"], track_id)
        media_type = "text/plain; charset=utf-8"
    return Response(
        content=text,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{quote(filename)}"'},
    )


@app.get("/api/audio/{track_id}/preview")
def api_audio_preview_stream(track_id: int):
    """官方 30s 试听（面板代理，干净音源，不含对白）。"""
    path = audio_service.get_track_preview_path(track_id)
    if not path or not os.path.exists(path):
        return JSONResponse(
            {"error": "not_found", "detail": "该曲目暂无官方试听音源，请用原片抽段试听"},
            status_code=404,
        )
    return FileResponse(path, media_type="audio/mp4")


@app.get("/api/audio/{track_id}/download-preview")
def api_audio_preview_download(track_id: int):
    """下载官方 30s 试听（m4a，可直接拖进达芬奇）。"""
    path = audio_service.get_track_preview_path(track_id)
    if not path or not os.path.exists(path):
        return JSONResponse(
            {"error": "not_found", "detail": "该曲目暂无官方试听音源"},
            status_code=404,
        )
    meta = audio_service.get_track_meta(track_id) or {}
    filename = audio_preview.safe_filename(
        meta.get("title"), meta.get("artist"), suffix="30s-preview.m4a"
    )
    return FileResponse(path, filename=filename, media_type="audio/mp4")


@app.get("/api/audio/{track_id}/download-full")
def api_audio_full_download(track_id: int):
    """下载已真实取得的全曲文件；没有就明确 404，绝不用试听冒充。"""
    path = audio_service.get_track_full_path(track_id)
    if not path:
        return JSONResponse(
            {
                "error": "no_full_track",
                "detail": "未取得该曲全曲文件，仅 30s 官方试听可直下",
            },
            status_code=404,
        )
    meta = audio_service.get_track_meta(track_id) or {}
    filename = audio_preview.safe_filename(
        meta.get("title"), meta.get("artist"), suffix="full.m4a"
    )
    return FileResponse(path, filename=filename, media_type="audio/mp4")


@app.get("/api/audio/{track_id}/stream")
def api_audio_stream(track_id: int):
    """回落路径：从原片抽 90s 音频（含对白/音效，非干净音源）。"""
    path = audio_service.get_track_audio_path(track_id)
    if not path or not os.path.exists(path):
        return JSONResponse({"error": "not_found", "detail": "音频暂不可用"}, status_code=404)
    return FileResponse(path, media_type="audio/mpeg")


@app.get("/api/audio/{track_id}/download")
def api_audio_download(track_id: int):
    """下载原片抽段 MP3（文件名如实标注含对白，不冒充全曲）。"""
    path = audio_service.get_track_audio_path(track_id)
    if not path or not os.path.exists(path):
        return JSONResponse({"error": "not_found", "detail": "音频暂不可用"}, status_code=404)
    meta = audio_service.get_track_meta(track_id) or {}
    filename = audio_preview.safe_filename(
        meta.get("title"), meta.get("artist"), suffix="clip-from-source.mp3"
    )
    return FileResponse(path, filename=filename, media_type="audio/mpeg")


@app.get("/api/sfx/{sfx_id}/stream")
def api_sfx_stream(sfx_id: int):
    """真实流式播放本地音效。"""
    path = audio_service.get_sfx_path(sfx_id)
    if not path or not os.path.exists(path):
        return JSONResponse({"error": "not_found", "detail": "音效文件不存在"}, status_code=404)
    media_type = "audio/wav" if path.endswith(".wav") else "audio/mpeg"
    return FileResponse(path, media_type=media_type)


@app.get("/api/sfx/{sfx_id}/download")
def api_sfx_download(sfx_id: int):
    """真实下载本地 WAV/MP3 音效拖到达芬奇。"""
    path = audio_service.get_sfx_path(sfx_id)
    if not path or not os.path.exists(path):
        return JSONResponse({"error": "not_found", "detail": "音效文件不存在"}, status_code=404)
    filename = os.path.basename(path)
    return FileResponse(path, filename=filename, media_type="application/octet-stream")


@app.get("/api/openverse/search")
def api_openverse_search(q: str = "whoosh", page: int = 1, page_size: int = 8, license: str | None = None):
    """搜索 Openverse 全球无版权音效，带重试、超时与完整状态透出。"""
    res = audio_service.search_openverse_sfx(q, page_size=page_size, page=page, license_type=license)
    if not res.get("ok"):
        return JSONResponse(res, status_code=502)
    return JSONResponse(res)


# --------------------------------------------------------------------------- #
# 外部音效索引（FSD50K 元数据，卡 t_cb56aa88）
#
# 数据层在 `panel/sfx_external.py`（t_5127618f 交付）：51,197 行元数据、不持有音频文件，
# 每条只有 freesound 深链。上游约 4.2% 已被作者删除，所以每条都带
# `dead_link_fallback`（站内按标题搜索页），前端在外跳 404 时退到它。
#
# 三个端点**全部只读**：走 `panel.db.connect()` 的会话级 `default_transaction_read_only=on`，
# 物理层面写不进去（不是靠「记得别写」的约定）。
# 失败口径与既有 `/api/*` 一致：参数非法 → 400，DB 不可用 → 503（不回显 DSN / 堆栈）。
# --------------------------------------------------------------------------- #
def _sfx_external_query(
    q: str,
    labels: list[str] | None,
    license: list[str] | None,
    split: str | None,
) -> dict[str, Any]:
    """把 HTTP 参数归成 sfx_external 的筛选参数（多值摊平 + 空串归 None）。"""
    return {
        "keyword": q,
        "labels": sfx_external.split_multi(labels),
        "license": sfx_external.split_multi(license),
        "split": (split or "").strip() or None,
    }


@app.get("/api/sfx-external/search")
def api_sfx_external_search(
    q: str = "",
    labels: list[str] | None = Query(default=None),
    license: list[str] | None = Query(default=None),
    split: str | None = None,
    order: str | None = None,
    limit: str | None = None,
    offset: str | None = None,
) -> JSONResponse:
    """外部音效检索（只读）。返回 {total, count, limit, offset, items, used_index_hint}。

    | 参数 | 说明 |
    |---|---|
    | `q` | 全文（`search_blob ILIKE`，<3 字符走不了 trgm 索引，响应里 `used_index_hint=false` 如实标出） |
    | `labels` | 多值（重复参数或逗号分隔），`labels @> ARRAY[...]` 走 GIN —— **语义是「全部包含」，同维多选是收窄不是并集**（数据层 t_5127618f 的口径，`@>` 才能吃 GIN；若前端要 OR，属数据层决策不是本卡能私改的） |
    | `license` | 多值（同维 OR），未知值 400 |
    | `split` | `dev` / `eval` |
    | `order` | `relevance`（默认）/ `title` / `license` |
    | `limit` / `offset` | 默认 24、上限 100；总数用窗口函数随页返回，不额外扫表 |

    每条 item 带 `is_external` / `redistributable=false` / `dead_link_fallback`。
    """
    params = _sfx_external_query(q, labels, license, split)
    try:
        payload = sfx_external.search(
            **params,
            order=(order or "relevance").strip() or "relevance",
            limit=sfx_external.clamp_api_limit(limit),
            offset=parse_int(offset) or 0,
        )
    except ValueError as exc:
        return JSONResponse({"error": "invalid_param", "detail": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_unavailable", "detail": type(exc).__name__}, status_code=503)
    return JSONResponse({"count": len(payload["items"]), **payload})


@app.get("/api/sfx-external/facets")
def api_sfx_external_facets(
    q: str = "",
    labels: list[str] | None = Query(default=None),
    license: list[str] | None = Query(default=None),
    split: str | None = None,
    top_labels: str | None = None,
) -> JSONResponse:
    """外部音效分面（只读）：labels 前 N 计数 + license 计数 + split 计数 + 当前总数。

    分面跟着筛选条件走（否则用户会以为筛选没生效）：`total` = license 各组之和。
    `top_labels` 默认 24、上限 100。
    """
    params = _sfx_external_query(q, labels, license, split)
    top = sfx_external.clamp_api_limit(top_labels) if top_labels else 24
    try:
        payload = sfx_external.facets(**params, top_labels=top)
    except ValueError as exc:
        return JSONResponse({"error": "invalid_param", "detail": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_unavailable", "detail": type(exc).__name__}, status_code=503)
    return JSONResponse(payload)


@app.get("/api/sfx-external/stats")
def api_sfx_external_stats() -> JSONResponse:
    """外部音效水位（只读）：总数 + 许可分布 + 上传者数 + 派生标签数。"""
    try:
        payload = sfx_external.stats()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": "db_unavailable", "detail": type(exc).__name__}, status_code=503)
    return JSONResponse(payload)


#: 设计卡片列表：按站点去重后再取最新 N 条。
#: 直接 `LIMIT 50` 会先按 id 取 50 行（历史重复行会挤掉别的站点），
#: 所以内层 DISTINCT ON 去重、外层再按 id 倒序截断。
_DESIGN_LIST_SQL = """
SELECT * FROM (
    SELECT DISTINCT ON (COALESCE(source_url, preview_url)) *
      FROM visual_designs
     ORDER BY COALESCE(source_url, preview_url), id DESC
) AS deduped
ORDER BY id DESC
LIMIT %s
"""


@app.get("/design", response_class=HTMLResponse)
def page_design(request: Request) -> HTMLResponse:
    """视觉与设计灵感专柜页面。"""
    st = db.stats()
    with db.connect() as conn:
        with conn.cursor() as cur:
            cur.execute(_DESIGN_LIST_SQL, (50,))
            designs = cur.fetchall()
    for d in designs:
        # 采不到排版时库里存的是 NULL；这里只在呈现层兜「未采集」，
        # 不让 Jinja 把 None 渲染成字符串 "None"（DB 里仍是 NULL，不伪造数据）
        if not d.get("typography_note"):
            d["typography_note"] = "未采集"
        # tags 现在是对象（labels + design_tokens + 提示词），模板按列表迭代，
        # 故在呈现层抽出 labels —— design.html 的结构与配色一行都不动
        tags = d.get("tags")
        if isinstance(tags, dict):
            d["tags"] = tags.get("labels") or []
            d["design_tokens"] = tags.get("design_tokens")
            d["prompt_image"] = tags.get("prompt_image")
            d["prompt_code"] = tags.get("prompt_code")
            d["style_positioning"] = tags.get("style_positioning")
            d["extract_status"] = tags.get("extract_status")
            llm_meta = (tags.get("design_tokens") or {}).get("llm")
            d["prompt_error"] = (
                llm_meta.get("error") if isinstance(llm_meta, dict) else None
            )
            dt = d.get("design_tokens") or {}
            d["screenshots"] = dt.get("screenshots") if isinstance(dt, dict) else None
            d["tech_stack"] = dt.get("tech_stack") if isinstance(dt, dict) else None
            d["replication_doc"] = dt.get("replication_doc") if isinstance(dt, dict) else None
            d["doc_error"] = dt.get("doc_error") if isinstance(dt, dict) else None
            d["css_variables"] = design_service.build_css_variables(
                (dt.get("palette") if isinstance(dt, dict) else None)
            )
        elif not isinstance(tags, list):
            d["tags"] = []
    return HTMLResponse(
        render(
            "design.html",
            title="设计与视觉",
            nav="design",
            stats=st,
            designs=designs,
        )
    )


#: 已落库的复刻提示词：给 /design 页面加载时补渲染 ⚡ 框 + 复制按钮用。
_DESIGN_PROMPTS_SQL = """
SELECT id, title, source_url, preview_url,
       tags->>'style_positioning' AS style_positioning,
       tags->>'prompt_image'      AS prompt_image,
       tags->>'prompt_code'       AS prompt_code,
       tags->>'extract_status'    AS extract_status,
       tags->'design_tokens'->'llm'->>'error' AS prompt_error,
       tags->'design_tokens'      AS design_tokens
  FROM visual_designs
 WHERE tags ? 'design_tokens'
 ORDER BY id DESC
 LIMIT %s
"""


@app.get("/api/design/prompts")
def api_design_prompts(limit: int = 50):
    """返回已落库的结构化设计 token 与两段复刻提示词（页面加载时补渲染用）。"""
    limit = max(1, min(int(limit or 50), 200))
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(_DESIGN_PROMPTS_SQL, (limit,))
        rows = cur.fetchall()
    items = []
    for row in rows:
        item = dict(row)
        tokens = item.get("design_tokens") or {}
        item["design_tokens"] = tokens
        item["evidence"] = tokens.get("evidence") if isinstance(tokens, dict) else None
        # r2 增量字段：旧键一个不丢，前端按存在渲染
        if isinstance(tokens, dict):
            item["screenshots"] = tokens.get("screenshots")
            item["tech_stack"] = tokens.get("tech_stack")
            item["replication_doc"] = tokens.get("replication_doc")
            item["doc_error"] = tokens.get("doc_error")
            item["css_variables"] = design_service.build_css_variables(tokens.get("palette"))
        items.append(item)
    return JSONResponse({"ok": True, "count": len(items), "items": items})


@app.post("/api/design/inspect")
async def api_design_inspect(request: Request):
    """独立逆向提取网站设计语言与复刻提示词（异步 Job 模式，严禁伪造数据）。"""
    body = await request.json()
    url = body.get("url")
    if not url:
        return JSONResponse({"error": "missing_url"}, status_code=400)
    job_id = design_service.start_inspect_job(url)
    return JSONResponse({"ok": True, "job_id": job_id, "status": "pending"}, status_code=202)


@app.get("/api/design/inspect/{job_id}")
def api_design_inspect_status(job_id: str):
    """轮询设计逆向任务进度与真实提取结果。"""
    job = design_service.get_inspect_job(job_id)
    if not job:
        return JSONResponse({"error": "not_found", "message": f"任务 {job_id} 不存在"}, status_code=404)
    return JSONResponse(job)


@app.patch("/api/design/{design_id}")
async def api_design_patch(design_id: int, request: Request):
    """编辑设计卡片标题或标签。"""
    body = await request.json()
    title = body.get("title")
    tags = body.get("tags")
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, title, preview_url, palette_colors, typography_note, tags FROM visual_designs WHERE id = %s", (design_id,))
        row = cur.fetchone()
        if not row:
            return JSONResponse({"error": "not_found", "detail": f"未找到设计卡片 #{design_id}"}, status_code=404)
        
        sets = []
        vals = []
        if title is not None:
            sets.append("title = %s")
            vals.append(title)
            row["title"] = title
        if tags is not None:
            # tags 现在是对象：改标签只替换 labels，绝不把 design_tokens / 提示词冲掉
            existing = row.get("tags")
            if isinstance(existing, dict):
                payload = dict(existing)
                payload["labels"] = tags if isinstance(tags, list) else payload.get("labels", [])
            else:
                payload = {"labels": tags if isinstance(tags, list) else []}
            sets.append("tags = %s::jsonb")
            vals.append(json.dumps(payload))
            row["tags"] = payload
        if sets:
            vals.append(design_id)
            cur.execute(f"UPDATE visual_designs SET {', '.join(sets)} WHERE id = %s", vals)
            conn.commit()
    return JSONResponse({"ok": True, "design": row})


@app.delete("/api/design/{design_id}")
def api_design_delete(design_id: int):
    """整卡删除设计原型：write_connect 真删行，不存在如实 404，不做假成功。"""
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, preview_url FROM visual_designs WHERE id = %s", (design_id,))
        row = cur.fetchone()
        if not row:
            return JSONResponse({"error": "not_found", "detail": f"未找到设计卡片 #{design_id}"}, status_code=404)
        cur.execute("DELETE FROM visual_designs WHERE id = %s", (design_id,))
        conn.commit()
    # 行已真实删除；截图快照文件顺带清理，清不掉不影响删除结果
    preview = (row.get("preview_url") or "").strip()
    if preview.startswith("/design-shots/"):
        try:
            snapshot = paths.safe_child(design_service.DESIGN_SNAPSHOT_DIR, preview.split("/design-shots/", 1)[1])
            snapshot.unlink(missing_ok=True)
        except Exception:
            pass
    return JSONResponse({"ok": True, "deleted_id": design_id})


@app.post("/api/design/{design_id}/regenerate-doc")
def api_design_regenerate_doc(design_id: int):
    """用已落库 tokens 重新调 LLM 补文档（不重新截图、不覆盖色卡）。"""
    result = design_service.regenerate_design_doc(int(design_id))
    status = 200 if result.get("ok") else (404 if result.get("error") == "not_found" else 422)
    return JSONResponse(result, status_code=status)


@app.delete("/api/design/{design_id}/colors/{color_hex}")
def api_design_delete_color(design_id: int, color_hex: str):
    """从设计卡片中删除单个指定色卡（hex 不带 #）。"""
    hex_target = color_hex.strip().upper()
    if not hex_target.startswith("#"):
        hex_target = "#" + hex_target
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, palette_colors FROM visual_designs WHERE id = %s", (design_id,))
        row = cur.fetchone()
        if not row:
            return JSONResponse({"error": "not_found", "detail": f"未找到设计卡片 #{design_id}"}, status_code=404)
        raw_colors = row.get("palette_colors") or []
        new_colors = [c for c in raw_colors if c.upper() != hex_target]
        cur.execute("UPDATE visual_designs SET palette_colors = %s::jsonb WHERE id = %s",
                    (json.dumps(new_colors), design_id))
        conn.commit()
    return JSONResponse({"ok": True, "colors": new_colors})


# -----------------------------------------------------------------------------
# 契约 A: 流水线控制 API (POST 幂等控制，返回 {"ok":true,"task":{...}})
# 路径：POST /api/pipeline/{tagging|whisper|bgm}/{pause|resume}，BGM 额外 /start
# -----------------------------------------------------------------------------
_PIPELINE_UNITS = {
    "whisper": "inspiration-whisper.service",
    "bgm": "inspiration-bgm.service",
}
_WHISPER_LOG_DIR = Path(__file__).resolve().parent.parent / "var" / "logs"


def _systemd_is_active(unit: str) -> tuple[bool | None, str]:
    """回读 systemctl --user is-active。返回 `(是否 active, 原始输出)`，不丢异常。

    三态：`True` / `False` / **`None`（读不到）**。非 systemd 部署
    （`INSP_SUPERVISOR=queue|none`）一律 `None` —— 容器里没有 systemd，
    「不知道」和「停了」必须分开，否则面板会把「这个部署根本没有 unit」显示成
    「服务已暂停」，用户点「恢复」又什么都发生不了。
    """
    if supervisor.mode() != supervisor.MODE_SYSTEMD:
        return None, f"supervisor={supervisor.mode()}"
    try:
        r = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True, text=True, timeout=5,
        )
    except Exception as exc:  # noqa: BLE001 — 雷达/控制不能因 systemd 缺席而 500
        return None, str(exc)
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    if out == "active":
        return True, out
    if out in {"inactive", "failed", "activating", "deactivating", "unknown"}:
        return False, out
    # 空输出（单元不存在 / systemctl 读不到）→ 未知，不是 False
    return None, out or err or f"returncode={r.returncode}"


def _exclusive_actions(key: str, status: str, pending: int) -> dict[str, str]:
    """状态机互斥：running→pause；paused→resume；idle+有 pending→start；否则 {}。
    whisper 没有 /start 路由，idle+pending 降级为 resume。"""
    if status == "running":
        return {"pause": f"/api/pipeline/{key}/pause"}
    if status == "paused":
        return {"resume": f"/api/pipeline/{key}/resume"}
    if status == "idle" and pending > 0:
        if key == "whisper":
            return {"resume": f"/api/pipeline/{key}/resume"}
        return {"start": f"/api/pipeline/{key}/start"}
    return {}


def _format_eta_seconds(seconds: int) -> str:
    if seconds <= 0:
        return "已完成"
    if seconds < 60:
        return f"约 {seconds}s"
    if seconds < 3600:
        return f"约 {seconds // 60}m"
    hours = seconds / 3600.0
    return f"约 {hours:.1f}h" if hours < 10 else f"约 {hours:.0f}h"


def _recent_whisper_avg_elapsed_s() -> float | None:
    """从最近一份 whisper-backfill jsonl 取成功记录平均耗时；读不到就 None，不编造数字。"""
    try:
        logs = sorted(
            _WHISPER_LOG_DIR.glob("whisper-backfill-*.jsonl"),
            key=lambda p: p.stat().st_mtime,
        )
        if not logs:
            return None
        elapsed: list[float] = []
        with logs[-1].open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get("ok") and rec.get("elapsed_s"):
                    elapsed.append(float(rec["elapsed_s"]))
        if not elapsed:
            return None
        sample = elapsed[-30:]
        return sum(sample) / len(sample)
    except Exception:
        return None


def _eta_for_progress(done: int, total: int, avg_elapsed: float | None) -> tuple[str, int, str]:
    """done>=total → 已完成/0；未满用真实吞吐；算不出来 —。禁止硬编码时长。"""
    if total > 0 and done >= total:
        speed = f"{avg_elapsed:.0f}s/条" if avg_elapsed else "—"
        return "已完成", 0, speed
    if avg_elapsed and avg_elapsed > 0 and total > done:
        eta_seconds = int(max(0, total - done) * avg_elapsed)
        return _format_eta_seconds(eta_seconds), eta_seconds, f"{avg_elapsed:.0f}s/条"
    return "—", 0, "—"


def _task_status_from_unit(is_active: bool | None, pending: int) -> str:
    """unit 状态 → 任务状态。`None`（读不到）→ `unknown`，绝不塌成 paused。

    「unknown」与「paused」的区别是产品语义：paused 意味着「它在，只是停着，你可以恢复」；
    unknown 意味着「这个部署没有这个进程的观测面」（容器 / 无 systemd）。
    把 unknown 显示成 paused，用户点「恢复」只会得到一句 systemd 报错。
    """
    if is_active is None:
        return "unknown"
    if is_active and pending > 0:
        return "running"
    if (not is_active) and pending > 0:
        return "paused"
    return "idle"


def _build_task_status(key: str) -> dict[str, Any]:
    """计算并组装单个子任务当前状态与动态可用 actions"""
    if key == "tagging":
        st = db.stats()
        tag_st = tagging.status_payload()
        total_shots = st.get("total_shots", 0)
        is_run = tag_st.get("is_running", False)
        if is_run:
            status = "running"
        elif supervisor.mode() != supervisor.MODE_SYSTEMD:
            # 非 systemd 部署：除了「lock pid 还在」没有别的观测面。不知道就说不知道 ——
            # 报 paused 会让用户点「恢复」，而在容器里面板根本没有拉起进程的权限。
            status = "unknown"
        else:
            status = "paused"
        semantic_tagged = int(st.get("desc_tagged") or 0)
        semantic_pct = float(st.get("desc_tagged_pct") or 0.0)
        speed_val = tag_st.get("speed_shots_per_hour")
        speed_str = f"{float(speed_val):.0f} 镜/h" if speed_val is not None else "—"
        pending = max(0, int(total_shots) - semantic_tagged)
        eta, eta_seconds = tag_st.get("eta_formatted") or "—", int(float(tag_st.get("eta_hours") or 0.0) * 3600)
        if total_shots > 0 and semantic_tagged >= total_shots:
            eta, eta_seconds = "已完成", 0
        return {
            "key": "tagging",
            "label": "语义打标 (VLM)",
            "status": status,
            "progress_pct": semantic_pct,
            "done": semantic_tagged,
            "total": total_shots,
            "pending": pending,
            "current_item": tag_st.get("detail") or "打标守护进程运行中",
            "eta": eta,
            "eta_seconds": eta_seconds,
            "speed": speed_str,
            "actions": _exclusive_actions("tagging", status, pending),
        }

    if key == "whisper":
        # 终态口径（卡 t_239c861d）：`done`（有真实对白）与 `no_speech`（已判定无人声对白）
        # 都是**不会再动的终态**，取自 `panel.pipeline.SUBTITLE_TERMINAL_STATES`。
        #
        # 历史 bug：进度只认 `subtitles = 'done'`，于是已判 `no_speech` 的片子永远留在
        # 「待办」里 —— 线上实测 782 条 accepted / 780 条 done / 2 条 no_speech（#421、#1326），
        # HUD 卡在 99.7% 且 `current_asset` 永远指着 #421（一条不会再动的片子），
        # 用户看到的就是「明明没在排队，一直显示排队」。
        #
        # 三个数字必须分开给，不许互相冒充：
        #   done       = 终态总数（done + no_speech）→ 进度/待办口径，pct 能到 100
        #   transcribed= 真转写出 SRT 的条数（HUD 文案「780 已转写」）
        #   no_speech  = 已判定无人声的条数（HUD 文案「2 无人声对白」）
        whisper_terminal_count = 0
        whisper_transcribed_count = 0
        whisper_no_speech_count = 0
        whisper_total_count = 0
        whisper_current_asset = "转写队列就绪"
        pending_count = 0
        try:
            with db.connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT count(*) FILTER (
                               WHERE pipeline_status->>'subtitles' = ANY(%(terminal_states)s::text[])
                           ) AS cnt,
                           count(*) FILTER (
                               WHERE pipeline_status->>'subtitles' = %(done)s
                           ) AS transcribed,
                           count(*) FILTER (
                               WHERE pipeline_status->>'subtitles' = %(no_speech)s
                           ) AS no_speech
                      FROM assets
                     WHERE quality_status = 'accepted'
                    """,
                    {
                        "terminal_states": list(pipeline_module.SUBTITLE_TERMINAL_STATES),
                        "done": pipeline_module.SUBTITLE_DONE,
                        "no_speech": pipeline_module.SUBTITLE_NO_SPEECH,
                    },
                )
                counted = cur.fetchone() or {}
                whisper_terminal_count = int(counted.get("cnt") or 0)
                whisper_no_speech_count = int(counted.get("no_speech") or 0)
                transcribed_raw = counted.get("transcribed")
                whisper_transcribed_count = (
                    int(transcribed_raw) if transcribed_raw is not None
                    else max(0, whisper_terminal_count - whisper_no_speech_count)
                )
                cur.execute("SELECT count(*) as cnt FROM assets WHERE quality_status = 'accepted'")
                whisper_total_count = int((cur.fetchone() or {}).get("cnt") or 0)
                # 当前在处理的素材：必须跳过两个终态，否则会一直指着一条不会再动的片子
                cur.execute(
                    """
                    SELECT id, title, local_path
                      FROM assets
                     WHERE COALESCE(pipeline_status->>'subtitles', '') <> ALL(%(terminal_states)s::text[])
                       AND quality_status = 'accepted'
                     ORDER BY COALESCE(tag_priority, 0) DESC, id ASC
                     LIMIT 1
                    """,
                    {"terminal_states": list(pipeline_module.SUBTITLE_TERMINAL_STATES)},
                )
                pending_row = cur.fetchone()
                if pending_row:
                    p_name = pending_row.get("title") or (
                        os.path.basename(pending_row.get("local_path") or "")
                        if pending_row.get("local_path") else f"#{pending_row['id']}"
                    )
                    whisper_current_asset = f"#{pending_row['id']} {p_name[:36]}"
            pending_count = max(0, whisper_total_count - whisper_terminal_count)
        except Exception as exc:
            whisper_current_asset = f"转写状态: {exc}"

        is_active, _ = _systemd_is_active(_PIPELINE_UNITS["whisper"])
        whisper_status = _task_status_from_unit(is_active, pending_count)
        whisper_pct = (
            round(whisper_terminal_count * 100.0 / whisper_total_count, 1)
            if whisper_total_count else 0.0
        )
        eta, eta_seconds, speed = _eta_for_progress(
            whisper_terminal_count, whisper_total_count, _recent_whisper_avg_elapsed_s(),
        )
        return {
            "key": "whisper",
            "label": "Whisper 音轨与对白转写",
            "status": whisper_status,
            "progress_pct": whisper_pct,
            # done = 终态总数（进度口径）；transcribed/no_speech 是给文案的诚实拆解
            "done": whisper_terminal_count,
            "transcribed": whisper_transcribed_count,
            "no_speech": whisper_no_speech_count,
            "total": whisper_total_count,
            "pending": pending_count,
            "current_item": whisper_current_asset,
            "eta": eta,
            "eta_seconds": eta_seconds,
            "speed": speed,
            "actions": _exclusive_actions("whisper", whisper_status, pending_count),
        }

    if key == "bgm":
        # attempted = bgm_info 已落（含 no_match）；matched = track_count>0；
        # done = attempted（兼容旧前端）。命中与覆盖率分家，查询失败如实报 error。
        attempted = matched = no_match = total_assets = 0
        current_track = "尚未命中商业曲"
        pending = 0
        try:
            with db.connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        count(*) FILTER (
                            WHERE bgm_info IS NOT NULL AND bgm_info != '{}'::jsonb
                        ) AS attempted,
                        count(*) FILTER (
                            WHERE coalesce((bgm_info->>'track_count')::int, 0) > 0
                        ) AS matched,
                        count(*) FILTER (
                            WHERE bgm_info->>'status' = 'no_match'
                        ) AS no_match,
                        count(*) AS total
                      FROM assets
                     WHERE quality_status = 'accepted'
                    """
                )
                row = cur.fetchone() or {}
                attempted = int(row.get("attempted") or 0)
                matched = int(row.get("matched") or 0)
                no_match = int(row.get("no_match") or 0)
                total_assets = int(row.get("total") or 0)
                if matched > 0:
                    cur.execute(
                        """
                        SELECT title, artist FROM audio_tracks
                         ORDER BY recognized_at DESC, id DESC LIMIT 1
                        """
                    )
                    last = cur.fetchone()
                    if last:
                        track = " - ".join(x for x in (last.get("artist"), last.get("title")) if x)
                        current_track = f"最近命中：{track}" if track else "尚未命中商业曲"
                else:
                    current_track = "尚未命中商业曲"

            is_active, _ = _systemd_is_active(_PIPELINE_UNITS["bgm"])
            pending = max(0, total_assets - attempted)
            bgm_status = _task_status_from_unit(is_active, pending)
        except Exception as exc:
            bgm_status = "error"
            current_track = f"识别库状态: {exc}"
            pending = 0

        hit_rate_pct = round(matched * 100.0 / attempted, 1) if attempted else 0.0
        eta, eta_seconds, _ = _eta_for_progress(attempted, total_assets, None)
        return {
            "key": "bgm",
            "label": "BGM 听歌识曲与音频库",
            "status": bgm_status,
            "progress_pct": round(attempted * 100.0 / total_assets, 1) if total_assets else 0.0,
            "done": attempted,
            "total": total_assets,
            "pending": pending,
            "current_item": current_track,
            "eta": eta,
            "eta_seconds": eta_seconds,
            "speed": "实时声学指纹",
            "actions": _exclusive_actions("bgm", bgm_status, pending),
            "attempted": attempted,
            "matched": matched,
            "no_match": no_match,
            "hit_rate_pct": hit_rate_pct,
        }
    if key == "design":
        # 视觉设计逆向提取任务状态
        try:
            active_jobs = [j for j in design_service._JOBS.values() if j.get("status") in ("running", "pending")]
            done_jobs = [j for j in design_service._JOBS.values() if j.get("status") in ("done", "completed")]
            total_jobs = len(design_service._JOBS)
            if active_jobs:
                curr = active_jobs[-1]
                stage_label = curr.get("stage_label") or "正在逆向提取…"
                url = curr.get("url") or ""
                domain = url.split("://")[-1].split("/")[0] if url else ""
                return {
                    "key": "design",
                    "label": "视觉设计逆向 (27B)",
                    "status": "running",
                    "progress_pct": curr.get("progress_pct", 30),
                    "done": len(done_jobs),
                    "total": max(1, total_jobs),
                    "current_item": f"{stage_label} ({domain})" if domain else stage_label,
                    "eta": "约 2-3 分钟",
                    "eta_seconds": 150,
                    "speed": "Playwright+27B",
                    "actions": [],
                }
            return {
                "key": "design",
                "label": "视觉设计逆向 (27B)",
                "status": "idle",
                "progress_pct": 100 if done_jobs else 0,
                "done": len(done_jobs),
                "total": max(1, total_jobs),
                "current_item": "逆向分析引擎待命中",
                "eta": "就绪",
                "eta_seconds": 0,
                "speed": "—",
                "actions": [],
            }
        except Exception as exc:
            return {
                "key": "design",
                "label": "视觉设计逆向 (27B)",
                "status": "error",
                "progress_pct": 0,
                "done": 0,
                "total": 1,
                "current_item": f"状态异常: {exc}",
                "eta": "—",
                "eta_seconds": 0,
                "speed": "—",
                "actions": [],
            }

    raise ValueError(f"Unknown task key: {key}")


#: `batch_jobs.summary.target.kind` → 面板上的产品口径名称（不暴露 import_mid 这类内部分支名）
_IMPORT_KIND_LABELS = {
    "mid": "博主空间",
    "bvid": "单个视频",
    "url": "视频链接",
    "youtube_channel": "YouTube 频道",
    "youtube_video": "YouTube 视频",
    "youtube_unknown": "YouTube 链接",
}


def _import_kind_label(target: Any, up_name: str | None) -> str:
    kind = ""
    if isinstance(target, dict) and target.get("kind"):
        kind = str(target.get("kind"))
    elif up_name and str(up_name).startswith("import_"):
        kind = str(up_name)[len("import_"):]
    return _IMPORT_KIND_LABELS.get(kind, "素材")


def _build_import_task() -> dict[str, Any]:
    """「视频导入」阶段：把正在跑的 batch_jobs 聚合成产品口径的一条任务。

    只读、两次查询（运行中的 job 汇总 + 正在下载的那一条标题）；没有在跑的 job
    就返回 idle，绝不拿历史 job 冒充「正在导入」。
    """
    task: dict[str, Any] = {
        "key": "import",
        "label": "视频导入",
        "status": "idle",
        "progress_pct": 0.0,
        "done": 0,
        "total": 0,
        "pending": 0,
        "current_item": "暂无导入任务",
        "eta": "",
        "eta_seconds": 0,
        "speed": "",
        "actions": {},
        "ingested": 0,
        "failed": 0,
        "skipped": 0,
        "kind_label": "素材",
        "job_ids": [],
        "started_at": None,
        "is_active": False,
        "is_complete": False,
    }
    try:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT j.id, j.up_name, j.total_items, j.started_at, j.summary,
                       count(i.id) AS item_count,
                       count(i.id) FILTER (WHERE i.status = 'pending') AS pending,
                       count(i.id) FILTER (WHERE i.status = 'downloading') AS downloading,
                       count(i.id) FILTER (WHERE i.status = 'ingested') AS ingested,
                       count(i.id) FILTER (WHERE i.status = 'failed') AS failed,
                       count(i.id) FILTER (WHERE i.status = 'skipped') AS skipped
                  FROM batch_jobs j
             LEFT JOIN batch_job_items i ON i.job_id = j.id
                 WHERE j.status = 'running'
                   -- 卡 t_10a51f8f：向量化作业也躺在 batch_jobs 里（up_mid=0 哨兵），
                   -- 它不是「视频导入」。不过滤的话用户会看到一个假的导入进度条。
                   AND COALESCE(j.summary->>'kind', '') <> 'embedding'
              GROUP BY j.id
              ORDER BY j.id ASC
                """
            )
            rows = cur.fetchall() or []
            if not rows:
                return task
            job_ids = [int(r["id"]) for r in rows]
            cur.execute(
                """
                SELECT job_id, title, status
                  FROM batch_job_items
                 WHERE job_id = ANY(%s::bigint[])
                   AND status IN ('downloading', 'downloaded', 'pending')
              ORDER BY (status = 'downloading') DESC, (status = 'downloaded') DESC, id ASC
                 LIMIT 1
                """,
                (job_ids,),
            )
            current_row = cur.fetchone()
    except Exception as exc:  # noqa: BLE001
        task["status"] = "error"
        task["current_item"] = f"导入队列读取失败：{exc}"
        return task

    total = sum(int(r["item_count"] or 0) for r in rows)
    pending = sum(int(r["pending"] or 0) for r in rows)
    ingested = sum(int(r["ingested"] or 0) for r in rows)
    failed = sum(int(r["failed"] or 0) for r in rows)
    skipped = sum(int(r["skipped"] or 0) for r in rows)
    started = [r["started_at"] for r in rows if r.get("started_at")]
    started_at = min(started) if started else None

    settled = max(0, total - pending)
    progress_pct = round(settled * 100.0 / total, 1) if total else 0.0

    eta_seconds = 0
    speed = ""
    if started_at is not None and settled > 0 and pending > 0:
        try:
            now = _dt.datetime.now(started_at.tzinfo)
            elapsed = max(1.0, (now - started_at).total_seconds())
            per_item = elapsed / settled
            eta_seconds = int(pending * per_item)
            per_hour = settled * 3600.0 / elapsed
            if per_hour >= 1:
                speed = f"约 {per_hour:.0f} 个/时"
        except Exception:  # noqa: BLE001
            eta_seconds, speed = 0, ""
    elif total and pending == 0:
        eta_seconds = 0

    kind_label = _import_kind_label((rows[0].get("summary") or {}).get("target")
                                    if isinstance(rows[0].get("summary"), dict) else None,
                                    rows[0].get("up_name"))
    if current_row and current_row.get("title"):
        title = str(current_row["title"]).strip()
        if len(title) > 30:
            title = title[:30] + "…"
        prefix = "下载中" if current_row.get("status") == "downloading" else "排队中"
        current_item = f"{prefix} · {title}"
    elif pending:
        current_item = f"{kind_label} · 还有 {pending} 个视频待收录"
    else:
        current_item = f"{kind_label} · 全部下载完成"

    return {
        **task,
        "status": "running" if pending > 0 else "idle",
        "progress_pct": progress_pct,
        "done": max(settled, ingested),
        "total": total,
        "pending": pending,
        "current_item": current_item,
        "eta": _format_eta_seconds(eta_seconds) if eta_seconds > 0 else "",
        "eta_seconds": eta_seconds,
        "speed": speed,
        "ingested": ingested,
        "failed": failed,
        "skipped": skipped,
        "kind_label": kind_label,
        "job_ids": job_ids,
        "started_at": started_at.isoformat() if started_at else None,
        "is_active": pending > 0,
        "is_complete": bool(total > 0 and pending == 0),
    }


def _build_last_run() -> dict[str, Any] | None:
    """最近一次收工的导入批次战绩（视频 / 镜头 / 跳过 / 失败），给「全部完成」态用。

    没有任何已完成批次时返回 None —— 前端据此显示「暂无任务」，不编造战绩。
    """
    row = None
    real_shots: int | None = None
    try:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM (
                    SELECT id, up_name, total_items, started_at, finished_at, summary,
                           (SELECT count(*) FROM batch_job_items i
                             WHERE i.job_id = batch_jobs.id AND i.status IN ('ingested', 'scenes_done', 'tagged')) AS ingested,
                           (SELECT count(*) FROM batch_job_items i
                             WHERE i.job_id = batch_jobs.id AND i.status = 'skipped') AS skipped,
                           (SELECT count(*) FROM batch_job_items i
                             WHERE i.job_id = batch_jobs.id AND i.status = 'failed') AS failed,
                           (SELECT count(*) FROM batch_job_items i
                             WHERE i.job_id = batch_jobs.id) AS item_count
                      FROM batch_jobs
                     WHERE status = 'done' AND finished_at IS NOT NULL
                  ORDER BY finished_at DESC
                     LIMIT 40
                ) recent
                -- 「上一批战绩」要能说明问题：优先最近一次真收了片子的批次，
                -- 全是「跳过 / 已存在」的空批次不该冒充战绩
                ORDER BY (ingested > 0) DESC, finished_at DESC
                 LIMIT 1
                """
            )
            row = cur.fetchone()
            if row and row.get("id"):
                try:
                    cur.execute(
                        """
                        SELECT count(*) AS shot_count
                          FROM shots s
                          JOIN batch_job_items i ON s.asset_id = i.asset_id
                         WHERE i.job_id = %s
                        """,
                        (int(row["id"]),),
                    )
                    shot_row = cur.fetchone()
                    if shot_row and shot_row.get("shot_count") is not None:
                        real_shots = int(shot_row["shot_count"])
                except Exception:  # noqa: BLE001
                    real_shots = None
    except Exception:  # noqa: BLE001
        return None
    if not row:
        return None

    summary = row.get("summary") if isinstance(row.get("summary"), dict) else {}
    counts = summary.get("counts") if isinstance(summary.get("counts"), dict) else {}
    videos = int(counts.get("ingested") or row.get("ingested") or 0)
    shots = real_shots if real_shots is not None else (
        int(summary["scenes"]) if isinstance(summary.get("scenes"), (int, float)) else None
    )
    finished_at = row.get("finished_at")
    started_at = row.get("started_at")
    took = None
    if finished_at and started_at:
        try:
            took = max(0, int((finished_at - started_at).total_seconds()))
        except Exception:  # noqa: BLE001
            took = None
    kind_label = _import_kind_label(
        summary.get("target") if isinstance(summary.get("target"), dict) else None,
        row.get("up_name"),
    )
    return {
        "job_id": int(row["id"]),
        "kind_label": kind_label,
        "videos": videos,
        "shots": shots,
        "skipped": int(row.get("skipped") or 0),
        "failed": int(counts.get("failed") or row.get("failed") or 0),
        "items": int(row.get("item_count") or 0),
        "finished_at": finished_at.isoformat() if finished_at else None,
        "took_seconds": took,
    }


@app.post("/api/pipeline/tagging/{action}")
def api_pipeline_tagging_action(action: str) -> JSONResponse:
    """控制打标守护引擎 (pause / resume)。

    **不许谎报**：`start_tagger`/`stop_tagger` 都做了 systemd 回读校验，这里必须
    把它们的 `ok:false` 原样透出。旧实现丢弃返回值、无条件 `{"ok": True}`，
    于是「deactivating 窗口内 resume」显示成功而服务根本没起来。
    """
    if action not in ("pause", "resume"):
        return JSONResponse({"ok": False, "error": "invalid_action", "detail": "仅支持 pause 或 resume"}, status_code=400)

    # 非 systemd 部署（容器）：暂停 = 写 stop 请求标志（202 + degraded），恢复 = 明确 503。
    # 这里必须先于 start/stop_tagger 判，否则「恢复」会拿到一句 systemd 报错而不是
    # 可编程识别的 `supervisor_unavailable`。
    if supervisor.mode() != supervisor.MODE_SYSTEMD:
        if action == "pause":
            res = tagging.stop_tagger()
            if not isinstance(res, dict) or not res.get("ok"):
                return JSONResponse(
                    {"ok": False, "error": (res or {}).get("error") or "stop_request_failed",
                     "detail": (res or {}).get("message") or "写 stop 请求标志失败",
                     "action": action, "unit": tagging.TAGGER_UNIT}, status_code=500)
            task = _build_task_status("tagging")
            task["status"] = "stopping"
            return JSONResponse(
                {"ok": True, "degraded": True, "stop_requested": True, "status": "stopping",
                 "detail": res.get("message"), "action": action,
                 "supervisor": supervisor.mode(), "task": task, "control": res},
                status_code=202,
            )
        return JSONResponse(
            {"ok": False, "error": "supervisor_unavailable",
             "detail": (f"当前部署（INSP_SUPERVISOR={supervisor.mode()}）不允许面板拉起打标进程；"
                        "打标由独立容器/服务的重启策略守护"),
             "action": action, "unit": tagging.TAGGER_UNIT, "supervisor": supervisor.mode()},
            status_code=503,
        )

    try:
        if action == "pause":
            res = tagging.stop_tagger()
        else:
            res = tagging.start_tagger(max_seconds=TAGGING_MAX_SECONDS)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": "tagging_control_failed", "detail": str(exc)}, status_code=500)

    if not isinstance(res, dict) or not res.get("ok", False):
        res = res if isinstance(res, dict) else {}
        return JSONResponse({
            "ok": False,
            "error": res.get("error") or "tagging_control_failed",
            "detail": res.get("message") or res.get("detail") or "打标控制未生效",
            "action": action,
            "unit": res.get("unit"),
            "state": res.get("state"),
        })

    task = _build_task_status("tagging")
    # 状态只跟回读结果走：resume 只有回读到 active 才会走到这里，故 running 有据可依；
    # pause 若处于 deactivating（当前批次收尾）如实标 paused + unit_state=deactivating。
    confirmed = res.get("status")
    if confirmed == "running":
        task["status"] = "running"
    elif confirmed in ("paused", "stopping", "inactive"):
        task["status"] = "paused"
    task["unit_state"] = res.get("state")
    return JSONResponse({"ok": True, "status": task.get("status"), "task": task, "control": res})


def _pipeline_unit_action(key: str, action: str) -> JSONResponse:
    """systemd 启停：先回读，无状态变化 → 409；returncode 非 0 → 失败；成功后再回读 is-active。
    绝不强制把 status 写成 running/paused。

    非 systemd 部署（`INSP_SUPERVISOR=queue|none`）：
      * `pause` → 写 stop 请求标志（202，`degraded=true`），**不调 systemctl**；
      * `resume`/`start` → 503 `supervisor_unavailable`（明确错误码，不是崩溃）。
        面板无权在容器里凭空拉起常驻进程 —— 那是 compose 的 restart 策略的职责。
    """
    unit = _PIPELINE_UNITS[key]
    if supervisor.mode() != supervisor.MODE_SYSTEMD:
        if action == "pause":
            flag = supervisor.request_stop(key, reason=f"{key} pause from panel")
            task = _build_task_status(key)
            task["status"] = "stopping"
            return JSONResponse(
                {
                    "ok": bool(flag.get("ok")),
                    "degraded": True,
                    "stop_requested": bool(flag.get("ok")),
                    "error": None if flag.get("ok") else "stop_request_failed",
                    "detail": (f"已写入 {key} 的 stop 请求标志，进程会在当前单元收尾后退出"
                               if flag.get("ok") else f"写 stop 请求失败：{flag.get('error')}"),
                    "action": action,
                    "unit": unit,
                    "supervisor": supervisor.mode(),
                    "task": task,
                    "control": flag,
                },
                status_code=202 if flag.get("ok") else 500,
            )
        return JSONResponse(
            {
                "ok": False,
                "error": "supervisor_unavailable",
                "detail": (f"当前部署（INSP_SUPERVISOR={supervisor.mode()}）不允许面板拉起常驻进程；"
                           f"{key} 由独立容器/服务的重启策略守护"),
                "action": action,
                "unit": unit,
                "supervisor": supervisor.mode(),
            },
            status_code=503,
        )

    want_active = action != "pause"
    before_active, before_out = _systemd_is_active(unit)
    if before_active is None:
        # 读不到状态就不要盲发 start/stop（可能把正在跑的服务当成没跑）
        return JSONResponse(
            {"ok": False, "error": "state_unknown", "detail": before_out or "is-active 无输出",
             "action": action, "unit": unit, "state": "unknown"},
            status_code=503,
        )
    if before_active == want_active:
        return JSONResponse(
            {
                "ok": False,
                "error": "no_state_change",
                "detail": f"{unit} already {'active' if before_active else before_out or 'inactive'}; {action} is a no-op",
                "action": action,
                "unit": unit,
                "state": "active" if before_active else (before_out or "inactive"),
            },
            status_code=409,
        )

    cmd_action = "stop" if action == "pause" else "start"
    try:
        r = subprocess.run(
            ["systemctl", "--user", cmd_action, unit],
            capture_output=True, text=True, timeout=10,
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": "systemctl_failed", "detail": str(exc)}, status_code=500)

    detail = ((r.stdout or "") + (r.stderr or "")).strip() or f"returncode={r.returncode}"
    if r.returncode != 0:
        return JSONResponse(
            {"ok": False, "error": "systemctl_failed", "detail": detail, "action": action, "unit": unit},
            status_code=500,
        )

    after_active, after_out = _systemd_is_active(unit)
    if after_active != want_active:
        return JSONResponse(
            {
                "ok": False,
                "error": "no_state_change",
                "detail": detail or after_out or f"is-active={after_out}",
                "action": action,
                "unit": unit,
                "state": after_out,
            },
            status_code=409,
        )

    task = _build_task_status(key)
    return JSONResponse({"ok": True, "status": task["status"], "task": task})


@app.post("/api/pipeline/whisper/{action}")
def api_pipeline_whisper_action(action: str) -> JSONResponse:
    """控制 Whisper 语音转写后台服务 (pause / resume)。状态跟 systemd 回读走，不伪造。"""
    if action not in ("pause", "resume"):
        return JSONResponse({"ok": False, "error": "invalid_action", "detail": "仅支持 pause 或 resume"}, status_code=400)
    return _pipeline_unit_action("whisper", action)


@app.post("/api/pipeline/bgm/{action}")
def api_pipeline_bgm_action(action: str) -> JSONResponse:
    """控制 BGM 听歌识曲后台服务 (start / pause / resume)，真启停 systemd worker。"""
    if action not in ("start", "pause", "resume"):
        return JSONResponse({"ok": False, "error": "invalid_action", "detail": "仅支持 start, pause 或 resume"}, status_code=400)
    return _pipeline_unit_action("bgm", action)


@app.get("/api/pipeline/radar")
def api_pipeline_radar():
    """右上角流水线提醒的数据接口。

    产品口径：一次返回「哪几件事在跑 / 各自到哪了 / 刚收工了什么」。
    - `tasks`：所有阶段（含视频导入），带 `pending` 与 `is_complete`，前端只把
      「还有活」或「出错」的阶段铺成卡片，做完的不占版面；
    - `summary`：状态机（working / done / idle）+ 还剩多久 + 上次收工战绩。
    旧字段（tagger / whisper / bgm / active_processes）保持兼容。
    """
    task_import = _build_import_task()
    task_tagging = _build_task_status("tagging")
    task_whisper = _build_task_status("whisper")
    task_bgm = _build_task_status("bgm")
    task_design = _build_task_status("design")

    tasks = [task_import, task_tagging, task_whisper, task_bgm]
    # design 只有真在跑或跑过才出现（否则只是噪音）
    if task_design["status"] == "running" or task_design["total"] > 1:
        tasks.append(task_design)

    for t in tasks:
        total = int(t.get("total") or 0)
        done = int(t.get("done") or 0)
        pending = int(t.get("pending") if t.get("pending") is not None else max(0, total - done))
        t["pending"] = pending
        # 完成口径：有总量且不剩活。注意 tagging 守护进程常驻 → status=running 但可能已无待办
        t["is_complete"] = bool(total > 0 and pending == 0)
        t["is_active"] = bool(t.get("status") == "running" and pending > 0)

    active = [t for t in tasks if t["is_active"]]
    errors = [t for t in tasks if t.get("status") == "error"]
    completed = [t for t in tasks if t["is_complete"]]
    last_run = _build_last_run()

    remain_seconds = max([int(t.get("eta_seconds") or 0) for t in active] or [0])
    if len(active) > 1 and task_import["is_active"]:
        # 导入是链路最上游，其余阶段等它喂料 → 整条链路的时间由最慢的一段决定
        remain_seconds = max(remain_seconds, int(task_import.get("eta_seconds") or 0))

    if active:
        state = "working"
    elif last_run:
        state = "done"
    else:
        state = "idle"

    whisper_info = {
        "status": task_whisper["status"],
        "current_asset": task_whisper["current_item"],
        "eta": task_whisper["eta"],
        # done_count = 终态数（done + no_speech，进度口径）；transcribed/no_speech 是拆解，
        # 让「780 已转写 · 2 无人声对白」这种诚实文案有数据可用（卡 t_239c861d）。
        "done_count": task_whisper["done"],
        "transcribed_count": task_whisper.get("transcribed", task_whisper["done"]),
        "no_speech_count": task_whisper.get("no_speech", 0),
        "total_count": task_whisper["total"],
        "pct": task_whisper["progress_pct"],
    }

    tagger_info = {
        "status": task_tagging["status"],
        "current_video": task_tagging["current_item"],
        "shots_tagged": f"{task_tagging['done']:,} / {task_tagging['total']:,}",
        "pct": f"{task_tagging['progress_pct']}%",
        "pct_num": task_tagging["progress_pct"],
        "eta": task_tagging["eta"],
        "speed": task_tagging["speed"],
    }

    bgm_info = {
        "status": task_bgm["status"],
        "recognized_count": task_bgm["done"],
        "current_track": task_bgm["current_item"],
        "eta": task_bgm["eta"],
    }

    active_procs = sum(1 for t in tasks if t["status"] == "running")

    return JSONResponse({
        "ok": True,
        "state": state,
        "tagger": tagger_info,
        "whisper": whisper_info,
        "bgm": bgm_info,
        "active_processes": active_procs,
        "summary": {
            "state": state,
            "active_count": len(active),
            "active_keys": [t["key"] for t in active],
            "completed_keys": [t["key"] for t in completed],
            "error_count": len(errors),
            "remain_seconds": remain_seconds,
            "last_run": last_run,
        },
        "tasks": tasks,
    })
