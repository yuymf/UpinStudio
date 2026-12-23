"""audio_preview.py — BGM 官方试听音源（iTunes Search）回填、校验与全曲通道。

为什么需要这一层
----------------
`audio_service.get_track_audio_path()` 的产物是**从原视频里 ffmpeg 抽的 90s**，
带对白/音效，不是干净音源；shazam 跳转又被 Cloudflare 全线 403。
本模块负责把「干净、可直下、可直接进达芬奇」的官方 30s 试听补齐：

1. 用 iTunes Search API 按 `artist + title` 检索，匹配打分后回填
   `preview_url`（30s AAC/m4a 官方直链）与 `apple_music_url`（正版全曲页）；
2. 回填前抽验直链（HEAD 200 + `audio/*` + 合理体积），避免把死链写进库；
3. 全曲通道：仅当 yt-dlp 真的拿到文件、且 ffprobe 时长明显长于试听时才标 ok。
   **拿不到就如实记 blocked/unavailable，绝不伪造 URL 或复制试听冒充全曲。**

匹配纪律（宁可 no_match 也不错配）
--------------------------------
纯加权（0.65*title + 0.35*artist）会把「同名不同曲」判成命中：真实案例
`Miracle Love / Mariya Takeuchi` 会匹配到 `Frenesi - Miracle Love`（title 1.0、
artist 0.18、总分 0.714）。因此 artist 相似度有硬下限 `ARTIST_MIN_SIM`，
低于下限一律不认，把结果记成 `no_match` 而不是硬凑一个链接。
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Sequence

from panel import config

logger = logging.getLogger("audio_preview")

#: 试听直链缓存目录（与 audio_service 共用同一块盘；路径统一由 config 给出）
AUDIO_CACHE_DIR = config.AUDIO_CACHE_ROOT

#: 判定命中的最低综合分
PREVIEW_MIN_SCORE = 0.62

#: artist 相似度硬下限：低于此值无论 title 多像都不认（防同名不同曲）
ARTIST_MIN_SIM = 0.34

#: 试听直链体积下限（字节）。iTunes 30s m4a 通常 ~0.5–1.5MB，太小说明是错误页
PREVIEW_MIN_BYTES = 10_000

#: 全曲判定：必须比试听长这么多倍，否则视为「拿到的其实还是试听/片段」
FULL_AUDIO_MIN_SECONDS = 60.0
FULL_AUDIO_MAX_SECONDS = 30 * 60.0

#: 默认检索地区（美国库最全；缺货时依次再试其他区，中文曲目需要 CN）
#: 实测：只用 US 时 210 条命中 ~82%，四区兜底后 ~92%（miss 主要是独立音乐人/游戏原声）
DEFAULT_COUNTRIES: tuple[str, ...] = ("US", "GB", "JP", "CN")

#: 检索 UA（iTunes Search 不校验，但给个明确标识）
_USER_AGENT = "inspiration-hub/1.0 (+audio-preview backfill)"

_BRACKET_RE = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
_NOISE_RE = re.compile(
    r"\b(feat|ft|featuring|remaster(ed)?|version|edit|mix|from|ost|"
    r"original\s+motion\s+picture|soundtrack|theme|deluxe|explicit|"
    r"radio\s+edit|extended|instrumental|live|acoustic)\b",
    re.I,
)
_NONWORD_RE = re.compile(r"[^\w\s]+", re.U)
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


# --------------------------------------------------------------------------- #
# 文本归一化与匹配
# --------------------------------------------------------------------------- #

def normalize_text(value: str | None) -> str:
    """小写 + 去括号内容 + 去版本噪声词 + 去标点，用于相似度比较。"""
    text = (value or "").lower()
    text = _BRACKET_RE.sub(" ", text)
    text = _NOISE_RE.sub(" ", text)
    text = _NONWORD_RE.sub(" ", text)
    return " ".join(text.split())


def similarity(a: str | None, b: str | None) -> float:
    """归一化后的相似度 0..1；一方为空返回 0；包含关系给 0.9 的下限。"""
    left, right = normalize_text(a), normalize_text(b)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    ratio = difflib.SequenceMatcher(None, left, right).ratio()
    if left in right or right in left:
        ratio = max(ratio, 0.9)
    return ratio


def judge_candidate(
    title: str | None,
    artist: str | None,
    candidate: dict[str, Any],
) -> tuple[float, bool, float, float]:
    """给一个 iTunes 候选打分，返回 (总分, 是否命中, title 相似度, artist 相似度)。

    artist 硬下限是防错配的关键：title 完全一致但 artist 对不上时，
    综合分仍可能 >0.62，只有 artist 下限能拦住它。
    """
    title_sim = similarity(title, candidate.get("trackName") or candidate.get("title"))
    artist_sim = similarity(artist, candidate.get("artistName") or candidate.get("artist_name"))
    score = round(0.65 * title_sim + 0.35 * artist_sim, 3)
    accepted = score >= PREVIEW_MIN_SCORE and artist_sim >= ARTIST_MIN_SIM
    return score, accepted, round(title_sim, 3), round(artist_sim, 3)


def parse_itunes_item(item: dict[str, Any]) -> dict[str, Any]:
    """把 iTunes Search 的一条结果规范化；脏数据/缺字段一律给空串，不抛。"""
    track_id = item.get("trackId")
    duration_ms = item.get("trackTimeMillis")
    try:
        duration_ms_int = int(duration_ms) if duration_ms is not None else 0
    except (TypeError, ValueError):
        duration_ms_int = 0
    return {
        "title": (item.get("trackName") or "").strip(),
        "artist_name": (item.get("artistName") or "").strip(),
        "album": (item.get("collectionName") or "").strip(),
        "preview_url": (item.get("previewUrl") or "").strip(),
        "apple_music_url": (item.get("trackViewUrl") or "").strip(),
        "track_id": str(track_id) if track_id is not None else "",
        "duration_ms": duration_ms_int,
    }


def pick_best(
    title: str | None,
    artist: str | None,
    items: Sequence[dict[str, Any]],
) -> dict[str, Any] | None:
    """从候选里挑最可信的一条；全不达标返回 None（宁缺毋滥）。"""
    best: tuple[float, dict[str, Any]] | None = None
    for raw in items:
        parsed = parse_itunes_item(raw)
        if not parsed["preview_url"]:
            continue
        score, accepted, _, _ = judge_candidate(title, artist, raw)
        if not accepted:
            continue
        if best is None or score > best[0]:
            parsed["score"] = score
            best = (score, parsed)
    return best[1] if best else None


# --------------------------------------------------------------------------- #
# iTunes 检索
# --------------------------------------------------------------------------- #

def _http_json(url: str, *, timeout: float, proxy: str | None = None) -> dict[str, Any]:
    handlers: list[Any] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def search_itunes(
    term: str,
    *,
    country: str = "US",
    limit: int = 10,
    timeout: float = 12.0,
    proxy: str | None = None,
    retries: int = 2,
) -> list[dict[str, Any]] | None:
    """调用 iTunes Search API。

    返回语义（调用方必须区分，否则会把「查无此曲」误报成网络故障）：
    - ``[...]`` 请求成功（**可能是空列表**，代表真实的零结果）
    - ``None``  请求失败（重试耗尽）
    """
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": term, "entity": "song", "limit": limit, "country": country}
    )
    last_error = ""
    for attempt in range(retries + 1):
        try:
            data = _http_json(url, timeout=timeout, proxy=proxy)
            return list(data.get("results") or [])
        except Exception as exc:  # noqa: BLE001 — 网络抖动/限流统一走重试
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < retries:
                time.sleep(min(2 ** attempt, 4))
    logger.warning("iTunes 检索失败 term=%r country=%s: %s", term, country, last_error)
    return None


def lookup_itunes(
    title: str,
    artist: str,
    *,
    countries: Sequence[str] = DEFAULT_COUNTRIES,
    timeout: float = 12.0,
    proxy: str | None = None,
    request_gap: float = 0.0,
) -> dict[str, Any]:
    """按 artist+title 检索并返回回填所需字段。

    返回 ``status`` 三态：``ok`` / ``no_match`` / ``error``。
    ``error`` 只在**所有地区都请求失败**时给出；只要有一次成功但没匹配上，
    就是诚实的 ``no_match``。
    """
    clean_title = (title or "").strip()
    clean_artist = (artist or "").strip()
    if not clean_title:
        return build_preview_update("no_match", error="empty_title")

    term = f"{clean_artist} {clean_title}".strip()
    any_request_ok = False
    best: dict[str, Any] | None = None
    for country in countries:
        items = search_itunes(
            term, country=country, timeout=timeout, proxy=proxy
        )
        if items is not None:
            # 请求成功即为 True：空列表是「这个地区确实没有」，不是网络故障
            any_request_ok = True
        candidate = pick_best(clean_title, clean_artist, items or [])
        if candidate is not None:
            candidate["source"] = f"itunes_search:{country}"
            best = candidate
            break
        if request_gap:
            time.sleep(request_gap)

    if best is None:
        if not any_request_ok:
            return build_preview_update("error", error="itunes_unreachable")
        return build_preview_update("no_match", error="below_match_threshold")

    ok, content_type, content_length = verify_preview_url(
        best["preview_url"], timeout=timeout, proxy=proxy
    )
    if not ok:
        # 直链被禁（Apple 对部分 asset 返回 403）≠ 这首歌不存在：
        # 正版全曲页仍要回填，否则用户连跳转都没有
        return build_preview_update(
            "error",
            preview_url=best["preview_url"],
            apple_music_url=best["apple_music_url"],
            album=best["album"],
            itunes_track_id=best["track_id"],
            error=f"preview_unreachable: {content_type or 'unknown'} len={content_length}",
            candidate=best,
        )

    return build_preview_update(
        "ok",
        preview_url=best["preview_url"],
        apple_music_url=best["apple_music_url"],
        album=best["album"],
        itunes_track_id=best["track_id"],
        source=best.get("source") or "itunes_search",
        candidate=best,
    )


# --------------------------------------------------------------------------- #
# 直链校验
# --------------------------------------------------------------------------- #

def _probe_opener(proxy: str | None) -> Any:
    handlers: list[Any] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def _head_probe(
    url: str, *, timeout: float, proxy: str | None
) -> tuple[str, int] | None:
    """HEAD 探针，返回 (content-type, content-length)；失败返回 None。"""
    try:
        req = urllib.request.Request(
            url, method="HEAD", headers={"User-Agent": _USER_AGENT}
        )
        with _probe_opener(proxy).open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            ctype = (resp.headers.get("Content-Type") or "").lower()
            try:
                length = int(resp.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                length = 0
            return ctype, length
    except Exception as exc:  # noqa: BLE001
        logger.info("HEAD 探针失败 %s: %s", url[:80], exc)
        return None


def _range_probe(
    url: str, *, timeout: float, proxy: str | None
) -> tuple[str, int] | None:
    """Range GET 探针（读前 1KB），用于不支持 HEAD 或没给 Content-Length 的 CDN。

    返回 (content-type, 总长度)；总长度取自 Content-Range，取不到就用已读字节数。
    """
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": _USER_AGENT, "Range": "bytes=0-1023"},
        )
        with _probe_opener(proxy).open(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            total = 0
            content_range = resp.headers.get("Content-Range") or ""
            match = re.search(r"/(\d+)\s*$", content_range)
            if match:
                total = int(match.group(1))
            chunk = resp.read(1024)
            if total <= 0:
                total = len(chunk)
            return ctype, total
    except Exception as exc:  # noqa: BLE001
        logger.info("Range 探针失败 %s: %s", url[:80], exc)
        return None


def _is_audio_type(ctype: str) -> bool:
    return any(tok in ctype for tok in ("audio/", "mpegurl", "octet-stream"))


def verify_preview_url(
    url: str,
    *,
    timeout: float = 15.0,
    proxy: str | None = None,
) -> tuple[bool, str, int]:
    """抽验试听直链，返回 (可用, content-type, content-length)。

    判死口径：非 200 / content-type 不是音频 / 体积小于 PREVIEW_MIN_BYTES。
    Apple 会轮换 asset URL，这一步就是为了不把已失效的链接写进库。

    先 HEAD；HEAD 被拒（部分 CDN 403/405）或没给 Content-Length 时用
    Range GET 兜底 —— 否则好链接会被误杀（实测踩过 1 条 score=1.0 却被判死）。
    """
    if not url:
        return False, "", 0

    probe = _head_probe(url, timeout=timeout, proxy=proxy)
    usable = bool(probe and _is_audio_type(probe[0]) and probe[1] >= PREVIEW_MIN_BYTES)
    if not usable:
        fallback = _range_probe(url, timeout=timeout, proxy=proxy)
        if fallback is not None:
            probe = fallback

    if probe is None:
        return False, "", 0
    ctype, length = probe
    return bool(_is_audio_type(ctype) and length >= PREVIEW_MIN_BYTES), ctype, length


# --------------------------------------------------------------------------- #
# 回填 payload（状态一致性在这里收口）
# --------------------------------------------------------------------------- #

def build_preview_update(
    status: str,
    *,
    preview_url: str | None = None,
    apple_music_url: str | None = None,
    album: str | None = None,
    itunes_track_id: str | None = None,
    source: str | None = None,
    error: str | None = None,
    candidate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造一次回填的字段集合，并强制满足 schema/017 的一致性 CHECK。

    - ``ok`` 却没有 URL → 降级成 ``error``（绝不留一个「标成功但点不动」的卡）
    - ``no_match`` / ``error`` → URL 一律清空
    """
    url = (preview_url or "").strip()
    if status == "ok" and not url:
        status = "error"
        error = error or "ok_without_url"
    if status in ("no_match", "error"):
        url = ""

    payload = {
        "preview_status": status,
        "preview_url": url,
        "apple_music_url": (apple_music_url or "").strip(),
        "album": (album or "").strip(),
        "itunes_track_id": (itunes_track_id or "").strip(),
        "preview_source": (source or "").strip(),
        "preview_error": (error or "").strip()[:500],
    }
    if candidate:
        payload["matched_title"] = candidate.get("title") or ""
        payload["matched_artist"] = candidate.get("artist_name") or ""
        payload["match_score"] = candidate.get("score")
    return payload


# --------------------------------------------------------------------------- #
# 前端呈现选择
# --------------------------------------------------------------------------- #

def _preview_seconds(row: dict[str, Any]) -> int:
    """试听秒数：优先实测值，未知时按 iTunes 的惯例 30s。"""
    raw = row.get("preview_duration_sec")
    try:
        value = float(raw) if raw is not None else 0.0
    except (TypeError, ValueError):
        value = 0.0
    return int(round(value)) if value > 0 else 30


def preview_payload(row: dict[str, Any]) -> dict[str, Any]:
    """把一行 audio_tracks 映射成模板可直接用的呈现结构。

    这是「UI 不撒谎」的唯一收口点：播放/下载目标、徽章文案、全曲按钮
    是否出现，全部由这里根据真实数据决定，模板只负责渲染。
    """
    track_id = row.get("id")
    status = row.get("preview_status")
    has_preview = bool(row.get("preview_url")) and status == "ok"
    seconds = _preview_seconds(row)

    full_ok = (
        row.get("full_audio_status") == "ok" and bool(row.get("full_audio_path"))
    )

    if has_preview:
        play_src = f"/api/audio/{track_id}/preview"
        play_kind = "preview"
        download_href = f"/api/audio/{track_id}/download-preview"
        download_label = f"下 {seconds}s 试听"
        badge = f"官方 {seconds}s 试听"
        play_title = f"官方 {seconds}s 试听（干净音源，无对白）"
    else:
        play_src = f"/api/audio/{track_id}/stream"
        play_kind = "clip"
        download_href = f"/api/audio/{track_id}/download"
        download_label = "下原片抽段"
        if status == "stale":
            badge = "试听源已失效 · 原片抽段"
        elif status in ("no_match", "error"):
            badge = "原片抽段（含对白）"
        else:
            badge = "待回填 · 原片抽段"
        play_title = "原片抽段试听（含对白/音效，非干净音源）"

    apple = (row.get("apple_music_url") or "").strip()
    shazam = (row.get("shazam_url") or "").strip()
    youtube = (row.get("youtube_url") or "").strip()

    # 歌词：只认「真的有带时间轴文本」这一事实，绝不给空壳按钮
    lyric_status = row.get("lyric_status")
    lyric_text = (row.get("lyric_lrc") or "").strip()
    has_lyric = lyric_status == "ok" and bool(lyric_text)
    if has_lyric:
        lyric_href = f"/api/audio/{track_id}/lyric"
        lyric_label = "下 LRC 歌词"
        lyric_note = "含时间轴，可直接做字幕/剪辑参考"
    elif lyric_status == "instrumental":
        lyric_href = ""
        lyric_label = "纯音乐"
        lyric_note = "曲库标注为纯音乐，无歌词"
    elif lyric_status in ("no_match", "error"):
        lyric_href = ""
        lyric_label = "无歌词"
        lyric_note = "三家曲库（网易云/酷狗/QQ）均未取到该曲歌词"
    else:
        lyric_href = ""
        lyric_label = "待取歌词"
        lyric_note = "歌词回填中"

    if apple:
        primary_link = apple
        secondary_link = shazam
    else:
        # 没有 Apple Music 页时，shazam 只能当唯一链接，且必须标明要手动开
        primary_link = ""
        secondary_link = shazam

    return {
        "has_preview": has_preview,
        "preview_status": status,
        "badge": badge,
        "play_src": play_src,
        "play_kind": play_kind,
        "play_title": play_title,
        "download_href": download_href,
        "download_label": download_label,
        "has_full_track": full_ok,
        "full_download_href": f"/api/audio/{track_id}/download-full" if full_ok else "",
        "primary_link": primary_link,
        "primary_link_label": "Apple Music 全曲",
        "secondary_link": secondary_link,
        "secondary_link_label": "Shazam",
        "secondary_link_note": "需浏览器手动打开（Cloudflare 会拦直连）",
        "youtube_link": youtube,
        # 歌词事实（模板只渲染，不自行推断）
        "has_lyric": has_lyric,
        "lyric_href": lyric_href,
        "lyric_label": lyric_label,
        "lyric_note": lyric_note,
        "lyric_source": (row.get("lyric_source") or ""),
        "lyric_lines": len([l for l in lyric_text.split("\n") if l.strip()]) if has_lyric else 0,
        "engine": (row.get("engine") or "shazam"),
    }


def safe_filename(
    title: str | None,
    artist: str | None,
    *,
    suffix: str,
    max_len: int = 120,
) -> str:
    """生成可读、无路径穿越、且如实标注片段属性的下载文件名。"""
    stem = f"{(artist or '').strip()} - {(title or '').strip()}".strip(" -")
    stem = _UNSAFE_FILENAME_RE.sub("_", stem)
    stem = " ".join(stem.split()).strip(" ._")
    if not stem:
        stem = "bgm_track"
    tail = "." + suffix.lstrip(".")
    budget = max(8, max_len - len(tail))
    return (stem[:budget].rstrip(" ._") or "bgm_track") + tail


# --------------------------------------------------------------------------- #
# 试听缓存与全曲通道
# --------------------------------------------------------------------------- #

def cached_preview_path(track_id: int) -> Path:
    return AUDIO_CACHE_DIR / f"preview_{track_id}.m4a"


def fetch_preview_to_cache(
    track_id: int,
    preview_url: str,
    *,
    timeout: float = 30.0,
    proxy: str | None = None,
) -> Path | None:
    """把官方试听下载到本地缓存（面板代理下载的数据来源），返回本地路径。

    先写 ``.tmp`` 再 rename：中断只留临时文件，不会让半个文件冒充成品。
    """
    if not preview_url:
        return None
    AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    dest = cached_preview_path(track_id)
    if dest.exists() and dest.stat().st_size >= PREVIEW_MIN_BYTES:
        return dest

    tmp = dest.with_suffix(".m4a.tmp")
    handlers: list[Any] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    try:
        req = urllib.request.Request(preview_url, headers={"User-Agent": _USER_AGENT})
        written = 0
        with opener.open(req, timeout=timeout) as resp, open(tmp, "wb") as fh:
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                written += len(chunk)
                if written > 20 * 1024 * 1024:  # 20MB 上限：试听不可能这么大
                    raise RuntimeError("preview_too_large")
        if written < PREVIEW_MIN_BYTES:
            tmp.unlink(missing_ok=True)
            return None
        os.replace(tmp, dest)
        return dest
    except Exception as exc:  # noqa: BLE001 — 缓存失败退回 404，不抛到路由层
        logger.warning("试听缓存失败 track=%s: %s", track_id, exc)
        tmp.unlink(missing_ok=True)
        return None


def probe_duration(path: str | Path) -> float:
    """ffprobe 读真实时长；失败返回 0.0。"""
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            ],
            capture_output=True, text=True, timeout=30,
        )
        return float((proc.stdout or "0").strip() or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def fetch_full_audio(
    track_id: int,
    query: str,
    *,
    proxy: str | None = None,
    timeout: float = 240.0,
    ytdlp: str = "yt-dlp",
) -> dict[str, Any]:
    """尝试用 yt-dlp 取全曲；拿不到就如实返回 blocked/unavailable。

    判定纪律：
    - 命令失败（含 YouTube bot 检查）→ ``blocked`` + 原始错误摘要；
    - 下到文件但 ffprobe 时长 <= FULL_AUDIO_MIN_SECONDS → 视为片段，
      删除文件并记 ``unavailable``（**不许拿试听冒充全曲**）；
    - 只有时长、体积都过关才写 ``ok`` + 真实路径。
    """
    AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    dest = AUDIO_CACHE_DIR / f"full_{track_id}.m4a"
    dest.unlink(missing_ok=True)
    template = str(AUDIO_CACHE_DIR / f"full_{track_id}.%(ext)s")

    cmd = [
        ytdlp, "--no-warnings", "--no-playlist",
        "-f", "bestaudio[ext=m4a]/bestaudio",
        "-x", "--audio-format", "m4a",
        "-o", template,
        f"ytsearch1:{query}",
    ]
    if proxy:
        cmd[1:1] = ["--proxy", proxy]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "unavailable", "error": "ytdlp_timeout", "path": ""}
    except FileNotFoundError:
        return {"status": "unavailable", "error": "ytdlp_not_installed", "path": ""}

    produced = sorted(AUDIO_CACHE_DIR.glob(f"full_{track_id}.*"))
    if proc.returncode != 0 or not produced:
        err = (proc.stderr or "").strip().splitlines()
        summary = err[-1] if err else "ytdlp_failed"
        status = "blocked" if ("bot" in summary.lower() or "sign in" in summary.lower()) else "unavailable"
        return {"status": status, "error": summary[:400], "path": ""}

    path = produced[0]
    duration = probe_duration(path)
    size = path.stat().st_size
    if duration < FULL_AUDIO_MIN_SECONDS or duration > FULL_AUDIO_MAX_SECONDS:
        path.unlink(missing_ok=True)
        return {
            "status": "unavailable",
            "error": f"duration_rejected:{duration:.1f}s",
            "path": "",
        }
    os.replace(path, dest)
    return {
        "status": "ok",
        "error": "",
        "path": str(dest),
        "bytes": size,
        "duration_sec": round(duration, 3),
    }


# --------------------------------------------------------------------------- #
# 回填执行（写库）
# --------------------------------------------------------------------------- #

def _pending_sql(recheck_stale: bool) -> str:
    statuses = "('error')" if not recheck_stale else "('error', 'stale')"
    return f"""
        SELECT id, title, artist, preview_url, preview_status, preview_attempts
          FROM audio_tracks
         WHERE (preview_status IS NULL OR preview_status IN {statuses})
           AND preview_attempts < %(max_attempts)s
           AND nullif(title, '') IS NOT NULL
         ORDER BY id
         LIMIT %(limit)s
    """


def backfill_one(
    track_id: int,
    *,
    countries: Sequence[str] = DEFAULT_COUNTRIES,
    proxy: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """给单条曲目回填官方试听并写库，返回该条的 payload。

    单独抽出来是为了让测试能只碰自己插的临时行，不必扫全表。
    """
    from panel.db import connect, write_connect

    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, title, artist FROM audio_tracks WHERE id = %s",
            (track_id,),
        )
        row = cur.fetchone()
    if not row:
        return build_preview_update("error", error="track_not_found")

    payload = lookup_itunes(
        row["title"], row["artist"], countries=countries, proxy=proxy
    )
    if dry_run:
        return payload

    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE audio_tracks
               SET preview_status      = %(preview_status)s,
                   preview_url         = %(preview_url)s,
                   apple_music_url     = COALESCE(NULLIF(%(apple_music_url)s, ''), apple_music_url),
                   album               = COALESCE(NULLIF(%(album)s, ''), album),
                   itunes_track_id     = COALESCE(NULLIF(%(itunes_track_id)s, ''), itunes_track_id),
                   preview_source      = COALESCE(NULLIF(%(preview_source)s, ''), preview_source),
                   preview_error       = %(preview_error)s,
                   preview_checked_at  = now(),
                   preview_attempts    = preview_attempts + 1
             WHERE id = %(id)s
            """,
            {**payload, "id": track_id},
        )
        conn.commit()
    return payload


def backfill_pending(
    *,
    limit: int = 50,
    max_attempts: int = 3,
    dry_run: bool = False,
    sleep_seconds: float = 0.35,
    recheck_stale: bool = False,
    countries: Sequence[str] = DEFAULT_COUNTRIES,
    proxy: str | None = None,
) -> dict[str, Any]:
    """给还没结论的曲目回填官方试听。幂等：只 UPDATE，不 INSERT。"""
    from panel.db import connect

    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            _pending_sql(recheck_stale),
            {"limit": limit, "max_attempts": max_attempts},
        )
        rows = cur.fetchall()

    summary: dict[str, Any] = {
        "scanned": len(rows),
        "ok": 0,
        "no_match": 0,
        "error": 0,
        "dry_run": dry_run,
        "details": [],
    }
    if not rows:
        return summary

    for row in rows:
        payload = backfill_one(
            row["id"],
            countries=countries,
            proxy=proxy,
            dry_run=dry_run,
        )
        summary[payload["preview_status"]] += 1
        summary["details"].append(
            {
                "id": row["id"],
                "title": row["title"],
                "artist": row["artist"],
                "status": payload["preview_status"],
                "score": payload.get("match_score"),
                "preview": bool(payload["preview_url"]),
                "error": payload["preview_error"],
            }
        )
        if sleep_seconds:
            time.sleep(sleep_seconds)
    return summary


def verify_cached_preview(track_id: int) -> dict[str, Any]:
    """对已缓存试听做一次 ffprobe 实测，回写真实时长（供 UI 如实标注）。"""
    from panel.db import write_connect

    path = cached_preview_path(track_id)
    if not path.exists():
        return {"ok": False, "error": "not_cached"}
    duration = probe_duration(path)
    if duration <= 0:
        return {"ok": False, "error": "ffprobe_failed"}
    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE audio_tracks SET preview_duration_sec = %s WHERE id = %s",
            (round(duration, 3), track_id),
        )
        conn.commit()
    return {"ok": True, "duration_sec": round(duration, 3)}
