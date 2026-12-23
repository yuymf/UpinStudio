"""bgm.py — BGM 听歌识曲与音频原声提取（双引擎：shazamio + 酷狗识曲）

识别策略（2026-10 重做，命中率 32% → 见 docs/bgm-recognition.md）
------------------------------------------------------------------
旧版只在固定百分比点位（15%/35%/60%/85%）盲切片，实测 295 条 no_match 里
绝大多数是**口播长视频**：采样点砸在说话段落，BGM 被人声压住，Shazam 必然失手。
现改为两级：

1. **无对白窗口采样**（优先）：拿 whisper 的 SRT，把全片切成「没有说话」的连续
   区间，取其中最长的若干段做切片。BGM 在这些窗口里最干净。实测同一批素材
   盲采样 0/5 命中，无对白窗采样 3/5 命中。
2. **双引擎交叉**：每个切片先过 shazamio（国际曲库，元数据全）；Shazam 没认出来
   的切片再过酷狗 `/audio/match`（中文曲库，抖音/B站常见 BGM 覆盖更好，
   输入是 8kHz 单声道 PCM，带 FpHit/PeakHit 置信度）。

限速纪律不变：shazam 并发恒为 1；酷狗每次请求间隔 ≥1s，避免指纹端封禁。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: 酷狗识曲入口（Folia 容器，仅回环）。留空则完全禁用第二引擎
KUGOU_MATCH_URL = os.environ.get(
    "INSP_KUGOU_MATCH_URL", "http://127.0.0.1:13082/audio/match"
).strip()

#: 酷狗识曲要求的 PCM 规格（见 folia kugou-api /audio_match.html）：8k 单声道 s16le，≤10s
KUGOU_PCM_RATE = 8000
KUGOU_PCM_SECONDS = 10.0

#: 酷狗返回结果的置信下限（FpHit：命中的指纹点数；<8 基本是胡猜）
KUGOU_MIN_FP_HIT = 8

#: 无对白窗口的最小长度（秒）。短于此的静音段不足以形成稳定指纹
SPEECH_GAP_MIN_SEC = 16.0

#: 单条资产最多取几个无对白窗口（控制总请求数，防封）
SPEECH_GAP_MAX_WINDOWS = 4

_SRT_TS = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)


def _sec_to_tc(sec: float) -> str:
    """秒数转分秒标签，如 03:20 起。"""
    s = max(0, int(round(sec)))
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d} 起"
    return f"{m:02d}:{s:02d} 起"


def compute_sample_offsets(duration_sec: float) -> list[float]:
    """根据视频时长计算多点采样时间偏移（秒）。
    
    规则：
    - 短视频（<= 30s）：在中间稳态提取 1 个切片；
    - 中等视频（<= 300s）：提取 3 个切片（15s, 35%, 70%）；
    - 长视频（> 300s，至 20~40 分钟）：
      优先锚定 15%、35%、60%、85% 关键能量节点，
      并在各能量节点间按 3~5 分钟滑动窗口补齐切片，保证全片覆盖。
    """
    dur = float(duration_sec or 0.0)
    if dur <= 30.0:
        return [max(1.0, dur / 2.0)]
    if dur <= 120.0:
        return [15.0, max(20.0, min(dur - 10.0, 60.0))]
    if dur <= 300.0:
        return [15.0, round(dur * 0.35, 1), round(dur * 0.70, 1)]

    # 1. 优先保证关键能量百分比节点
    key_nodes: list[float] = []
    for pct in (0.15, 0.35, 0.60, 0.85):
        val = round(dur * pct, 1)
        if 5.0 <= val <= dur - 5.0:
            key_nodes.append(val)

    # 2. 滑动窗口扫描补点（步长 240s 即 4 分钟）
    step = 240.0
    curr = 60.0
    candidates = list(key_nodes)
    while curr < dur - 30.0:
        # 若与已选节点距离均 >= 90s，则加入候选
        if all(abs(curr - k) >= 90.0 for k in candidates):
            candidates.append(round(curr, 1))
        curr += step

    candidates.sort()
    return candidates[:10]


def _parse_srt_spans(srt: str) -> list[tuple[float, float]]:
    """从 SRT 里解析出所有「有人声」的时间区间。"""
    spans: list[tuple[float, float]] = []
    for m in _SRT_TS.finditer(srt or ""):
        g = m.groups()
        start = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3]) / 1000.0
        end = int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7]) / 1000.0
        if end > start:
            spans.append((start, end))
    return spans


def speech_free_offsets(
    transcript_srt: str,
    duration_sec: float,
    *,
    window: float = 18.0,
    limit: int = SPEECH_GAP_MAX_WINDOWS,
) -> list[float]:
    """从 whisper 转写里找出「没有对白」的连续区间，返回切片起点（秒）。

    这是本模块最重要的修正：口播视频的 BGM 只在没人说话时才是干净声学指纹。
    无 SRT / 无足够长空档 → 返回空列表，调用方回落到盲采样（不假装有结果）。
    """
    dur = float(duration_sec or 0.0)
    spans = _parse_srt_spans(transcript_srt)
    if dur <= 0 or not spans:
        return []

    merged: list[list[float]] = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1] + 0.4:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])

    gaps: list[tuple[float, float]] = []
    cur = 0.0
    for a, b in merged:
        if a - cur >= SPEECH_GAP_MIN_SEC:
            gaps.append((cur, min(a, dur)))
        cur = max(cur, b)
    if dur - cur >= SPEECH_GAP_MIN_SEC:
        gaps.append((cur, dur))

    # 最长的空档优先：BGM 暴露时间越长，指纹越稳
    gaps.sort(key=lambda g: g[1] - g[0], reverse=True)
    offsets: list[float] = []
    for a, b in gaps[:limit]:
        length = min(window, b - a)
        if length < SPEECH_GAP_MIN_SEC:
            continue
        start = max(a + 1.0, (a + b) / 2 - length / 2)
        if start + length > dur:
            start = max(a, dur - length - 0.5)
        offsets.append(round(start, 1))
    return offsets


def _kugou_recognize_slice(video_path: str | Path, start_sec: float,
                           *, retries: int = 2) -> dict[str, Any] | None:
    """用酷狗识曲识别单个切片。返回规范化结果或 None（未命中/不可用）。"""
    if not KUGOU_MATCH_URL:
        return None

    with tempfile.TemporaryDirectory(prefix="kg_") as td:
        pcm = Path(td) / "slice.pcm"
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-ss", f"{max(0.0, float(start_sec)):.3f}",
            "-t", f"{KUGOU_PCM_SECONDS:.1f}",
            "-i", str(video_path), "-vn", "-ac", "1", "-ar", str(KUGOU_PCM_RATE),
            "-f", "s16le", "-acodec", "pcm_s16le", "-y", str(pcm),
        ]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        except Exception as exc:  # noqa: BLE001
            logger.warning("kugou pcm extract failed: %s", exc)
            return None
        if p.returncode != 0 or not pcm.is_file() or pcm.stat().st_size < 8000:
            return None
        payload = pcm.read_bytes()

    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            # t= 时间戳必须带：酷狗接口对同一 URL 会返回缓存结果
            url = f"{KUGOU_MATCH_URL}?t={int(time.time() * 1000)}"
            req = urllib.request.Request(
                url, data=payload,
                headers={"Content-Type": "application/octet-stream"},
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(1.0 + attempt)
            continue

        hits = data.get("data")
        if not isinstance(hits, list) or not hits:
            # 空 data = 未命中（不是错误）。同一 PCM 会有偶发空返回，重试一次
            time.sleep(1.0)
            continue
        best = hits[0]
        fp_hit = int(best.get("FpHit") or 0)
        peak = int(best.get("PeakHit") or 0)
        title = (best.get("songname") or "").strip()
        if not title or fp_hit < KUGOU_MIN_FP_HIT:
            time.sleep(1.0)
            continue
        return {
            "title": title,
            "artist": (best.get("singername") or "").strip(),
            "cover_url": (best.get("union_cover") or "").replace("{size}", "400"),
            "preview_url": "",
            "shazam_url": "",
            "apple_music_url": "",
            "youtube_url": "",
            "isrc": "",
            "genre": "",
            "engine": "kugou",
            "kugou_hash": best.get("hash_320") or best.get("hash_flac") or "",
            "kugou_songid": str(best.get("songid") or ""),
            "confidence": {"fp_hit": fp_hit, "peak_hit": peak,
                           "hit": int(best.get("hit") or 0)},
            "status": "done",
        }
    if last_err:
        logger.info("kugou recognize at %.1fs failed: %s", start_sec, type(last_err).__name__)
    return None


async def recognize_asset_bgm_async(
    video_path: str | Path,
    *,
    duration_sec: float = 0.0,
    sample_offsets: tuple[float, ...] | None = None,
    transcript_srt: str | None = None,
    use_kugou: bool = True,
) -> dict[str, Any]:
    """异步识别单个视频的全片 BGM 歌单（无对白窗采样 + shazam/酷狗双引擎）。"""
    from shazamio import Shazam  # 延迟导入，避免面板启动强依赖网络库

    vp = Path(video_path)
    if not vp.is_file():
        return {
            "status": "none",
            "error": "video_file_missing",
            "title": "",
            "artist": "",
            "playlist": [],
        }

    max_sec = float(duration_sec or 0.0)

    if sample_offsets is not None:
        offsets = [o for o in sample_offsets if max_sec <= 0 or o < max_sec - 2.0]
        smart_offsets: list[float] = []
    else:
        smart_offsets = speech_free_offsets(transcript_srt or "", max_sec)
        blind_offsets = compute_sample_offsets(max_sec)
        # 无对白窗优先，盲采样只作为补充，合并去重后总点数不超过 6（限速）
        offsets = []
        for o in smart_offsets + blind_offsets:
            if max_sec > 0 and o >= max_sec - 2.0:
                continue
            if all(abs(o - x) >= 15.0 for x in offsets):
                offsets.append(o)
        offsets = offsets[:6]

    if not offsets:
        offsets = [max(0.0, min(10.0, max_sec / 2.0))]

    shazam = Shazam()
    recognized: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    shazam_hits = 0
    kugou_hits = 0
    shazam_error = ""

    def _add(track: dict[str, Any], offset: float) -> None:
        key = ((track.get("title") or "").strip().lower(),
               (track.get("artist") or "").strip().lower())
        if not key[0] or key in seen:
            return
        seen.add(key)
        track["match_offset"] = offset
        track["match_tc"] = _sec_to_tc(offset)
        recognized.append(track)

    with tempfile.TemporaryDirectory(prefix="bgm_") as tmpdir:
        for offset in offsets:
            slice_path = Path(tmpdir) / f"slice_{int(offset)}.mp3"
            if not _extract_audio_slice(vp, slice_path, offset, 20.0):
                continue

            shazam_missed = True
            try:
                raw = await asyncio.wait_for(shazam.recognize(str(slice_path)), timeout=25.0)
                if isinstance(raw, dict) and raw.get("track"):
                    parsed = _parse_shazam_track(raw)
                    if parsed.get("title"):
                        parsed["engine"] = "shazam"
                        _add(parsed, offset)
                        shazam_hits += 1
                        shazam_missed = False
            except Exception as exc:  # noqa: BLE001
                shazam_error = f"{type(exc).__name__}: {exc}"
                logger.info("shazam recognize at %.1fs failed: %s", offset, exc)

            if use_kugou and shazam_missed:
                time.sleep(1.0)  # 指纹端限速
                kg = _kugou_recognize_slice(vp, offset)
                if kg:
                    _add(kg, offset)
                    kugou_hits += 1

    if recognized:
        primary = recognized[0]
        res = dict(primary)
        res["status"] = "done"
        res["bgm_playlist"] = recognized
        res["playlist"] = recognized
        res["track_count"] = len(recognized)
        res["engines"] = {
            "shazam": shazam_hits,
            "kugou": kugou_hits,
            "sampled": len(offsets),
            "speech_free_windows": len(smart_offsets),
        }
        return res

    return {
        "status": "none",
        "title": "",
        "artist": "",
        "cover_url": "",
        "preview_url": "",
        "shazam_url": "",
        "apple_music_url": "",
        "youtube_url": "",
        "bgm_playlist": [],
        "playlist": [],
        "track_count": 0,
        "engines": {"shazam": 0, "kugou": kugou_hits, "sampled": len(offsets),
                    "speech_free_windows": len(smart_offsets)},
        **({"error": "shazam_error"} if shazam_error and not KUGOU_MATCH_URL else {}),
    }


def recognize_asset_bgm(
    video_path: str | Path,
    *,
    duration_sec: float = 0.0,
    sample_offsets: tuple[float, ...] | None = None,
    transcript_srt: str | None = None,
    use_kugou: bool = True,
) -> dict[str, Any]:
    """同步包装（供 FastAPI 线程池与命令行调用）。"""
    try:
        return asyncio.run(
            recognize_asset_bgm_async(
                video_path,
                duration_sec=duration_sec,
                sample_offsets=sample_offsets,
                transcript_srt=transcript_srt,
                use_kugou=use_kugou,
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("bgm recognize failed")
        return {
            "status": "none",
            "error": type(exc).__name__,
            "title": "",
            "artist": "",
            "bgm_playlist": [],
            "playlist": [],
        }


def _extract_audio_slice(video_path: str | Path, out_path: str | Path, start_sec: float, duration: float = 20.0) -> bool:
    """用 ffmpeg 抽取指定区间的 mp3 切片。返回是否成功。"""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, float(start_sec)):.3f}",
        "-t", f"{max(1.0, float(duration)):.3f}",
        "-i", str(video_path),
        "-vn", "-acodec", "libmp3lame", "-ar", "44100", "-ac", "2",
        "-y", str(out_path),
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return p.returncode == 0 and Path(out_path).is_file() and Path(out_path).stat().st_size > 1024
    except Exception as exc:  # noqa: BLE001
        logger.warning("ffmpeg audio slice failed: %s", exc)
        return False


def _parse_shazam_track(raw: dict[str, Any]) -> dict[str, Any]:
    """把 shazamio 原始返回规范化成工作台卡片可直接消费的结构。"""
    track = raw.get("track") or {}
    title = track.get("title") or ""
    artist = track.get("subtitle") or ""

    # 封面
    cover_url = ""
    images = track.get("images") or {}
    if isinstance(images, dict):
        cover_url = images.get("coverart") or images.get("background") or ""
    elif isinstance(track.get("share") or {}, dict):
        cover_url = (track.get("share") or {}).get("image") or ""

    # 试听预览
    preview_url = ""
    for hub in track.get("hub") or []:
        if not isinstance(hub, dict):
            continue
        if hub.get("type") in ("AUDIO_PREVIEW", "APPLE_MUSIC_PREVIEW"):
            actions = hub.get("actions") or []
            if actions and isinstance(actions[0], dict):
                preview_url = actions[0].get("uri") or ""
                if preview_url:
                    break
    # 兼容 shazamio 新版返回结构
    if not preview_url:
        for action in track.get("actions") or []:
            if isinstance(action, dict) and action.get("type") == "uri" and "audio" in str(action.get("uri", "")).lower():
                preview_url = action.get("uri") or ""
                break

    # 曲库跳转链接
    shazam_url = ""
    apple_music_url = ""
    youtube_url = ""
    for section in track.get("sections") or []:
        if not isinstance(section, dict):
            continue
        for action in section.get("metadata") or []:
            if not isinstance(action, dict):
                continue
            label = str(action.get("title") or "").lower()
            href = str(action.get("text") or "")
            if not href.startswith("http"):
                continue
            if "shazam" in label or "shazam" in href:
                shazam_url = href
            elif "apple music" in label or "music.apple.com" in href:
                apple_music_url = href
            elif "youtube" in label or "youtu.be" in href or "youtube.com" in href:
                youtube_url = href

    if not shazam_url:
        key = track.get("key") or ""
        if key:
            shazam_url = f"https://www.shazam.com/track/{key}"

    genres = track.get("genres") or {}
    genre = genres.get("primary") if isinstance(genres, dict) else ""

    return {
        "title": title,
        "artist": artist,
        "cover_url": cover_url,
        "preview_url": preview_url,
        "shazam_url": shazam_url,
        "apple_music_url": apple_music_url,
        "youtube_url": youtube_url,
        "genre": genre,
        "isrc": track.get("isrc") or "",
        "status": "done" if title else "none",
    }
