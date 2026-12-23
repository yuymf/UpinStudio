"""audio_service.py — 音频流式播放、真实下载与 Openverse 音效搜索服务（支持重试、超时与完整错误透出）
"""
from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from panel import config, media
from panel.db import connect, write_connect

logger = logging.getLogger("audio_service")
AUDIO_CACHE_DIR = config.AUDIO_CACHE_ROOT
AUDIO_CACHE_DIR.mkdir(parents=True, exist_ok=True)

# --------------------------------------------------------------------------- #
# Openverse 上游检索的时间预算（卡 t_0e993692）
#
# 实测缺陷：`api.openverse.org` 挂掉时本函数老实跑满 3 次 × 25s ≈ 75s 才返回错误，
# 面板 `/api/openverse/search` 于是 55s 内一个字节都不给（curl `http=000`），网页上
# 表现为「转圈到天荒地老」。用户在等一分多钟才看到一条错误 = 界面卡死。
#
# 三个旋钮都能用 env 覆盖（无效值退回默认，绝不因脏配置把面板弄崩）：
#   INSP_OPENVERSE_BUDGET   整次检索的总时限（秒，**含全部重试**），默认 8.0
#   INSP_OPENVERSE_TIMEOUT  单次 socket 超时（秒），默认 3.5
#   INSP_OPENVERSE_RETRIES  重试次数，默认 1（= 最多 2 次尝试）。
#                                  真实网络抖动仍要有这一次重试，不许砍成 0。
# 默认值自洽：3.5 × (1+1) = 7.0 ≤ 8.0 预算。
# --------------------------------------------------------------------------- #
OPENVERSE_BUDGET_SECONDS = 8.0
OPENVERSE_TIMEOUT_SECONDS = 3.5
OPENVERSE_RETRIES = 1
#: 环境变量名 → (env 名, 模块常量名, 转换函数, 允许的最小值)
#: 预算/单次超时必须 > 0；重试次数允许 0（运维可以要「一次都不重试」的严格延迟档）
_OPENVERSE_ENV_KEYS = {
    "budget": ("INSP_OPENVERSE_BUDGET", "OPENVERSE_BUDGET_SECONDS", float, 1e-06),
    "timeout": ("INSP_OPENVERSE_TIMEOUT", "OPENVERSE_TIMEOUT_SECONDS", float, 1e-06),
    "retries": ("INSP_OPENVERSE_RETRIES", "OPENVERSE_RETRIES", int, 0),
}


def _env_number(kind: str) -> float | int:
    """读 env 覆盖值；缺失/空/脏值/越界一律退回模块常量（不抛异常）。"""
    env_name, attr, caster, minimum = _OPENVERSE_ENV_KEYS[kind]
    fallback = globals()[attr]
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        return fallback
    try:
        value = caster(raw.strip())
    except (TypeError, ValueError):
        logger.warning(f"{env_name}={raw!r} 不是合法数值，按默认 {fallback} 处理")
        return fallback
    if value < minimum:
        logger.warning(f"{env_name}={value} 低于下限 {minimum}，按默认 {fallback} 处理")
        return fallback
    return value


def get_track_audio_path(track_id: int) -> str | None:
    """获取指定 BGM 真实可播放的本地音频文件路径。
    如果尚未从原视频抽取，则通过 ffmpeg 即时抽取一段高质量音频缓存。
    """
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT t.id, t.local_cached_path,
                       a.id AS asset_id, a.local_path, a.remote_path,
                       a.storage_tier, a.remote_verified_at, a.remote_size
                  FROM audio_tracks t
                  LEFT JOIN assets a ON a.id = t.asset_id
                 WHERE t.id = %s
                """,
                (track_id,)
            )
            row = cur.fetchone()

    if not row:
        return None

    cached = row.get("local_cached_path")
    if cached and os.path.exists(cached):
        return cached

    # 原片可能在冷层（夸克，经 AList）：统一走 resolve_media 落地，禁止直接拼 local_path
    src_video = None
    if row.get("asset_id"):
        try:
            src_video = str(media.resolve_media(row).materialize())
        except media.MediaUnavailable as exc:
            logger.warning(f"Track #{track_id} 原片不可用：{exc}")
            src_video = None
    if src_video and os.path.exists(src_video):
        dest_mp3 = AUDIO_CACHE_DIR / f"track_{track_id}.mp3"
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-ss", "10", "-t", "90",  # 取 90 秒精华片段
            "-i", src_video,
            "-vn", "-acodec", "libmp3lame", "-b:a", "192k",
            "-y", str(dest_mp3)
        ]
        try:
            r = subprocess.run(cmd, timeout=60, capture_output=True)
            if r.returncode == 0 and dest_mp3.exists():
                with write_connect() as wconn:
                    with wconn.cursor() as wcur:
                        wcur.execute(
                            "UPDATE audio_tracks SET local_cached_path = %s WHERE id = %s",
                            (str(dest_mp3), track_id)
                        )
                        wconn.commit()
                return str(dest_mp3)
        except Exception as exc:
            logger.error(f"Extract audio error for track #{track_id}: {exc}")

    return None


def get_track_meta(track_id: int) -> dict[str, Any] | None:
    """曲目基础信息（下载文件名、时长标注用）。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, title, artist, preview_status, preview_url,
                   preview_duration_sec, full_audio_status, full_audio_path
              FROM audio_tracks WHERE id = %s
            """,
            (track_id,),
        )
        return cur.fetchone()


def get_track_preview_path(track_id: int) -> str | None:
    """官方 30s 试听的本地缓存路径；没有可用官方音源时返回 None。

    面板下载/播放都走这里，而不是把 Apple CDN 直链丢给浏览器：
    既能避免跨域，也能让「播过就缓存」减少重复外网请求。
    """
    from panel import audio_preview

    row = get_track_meta(track_id)
    if not row or row.get("preview_status") != "ok" or not row.get("preview_url"):
        return None

    path = audio_preview.fetch_preview_to_cache(track_id, row["preview_url"])
    if path is None:
        return None

    # 首次落地后补一次真实时长（UI 用它如实标注，而不是硬写 30s）
    if not row.get("preview_duration_sec"):
        audio_preview.verify_cached_preview(track_id)
    return str(path)


def get_track_full_path(track_id: int) -> str | None:
    """全曲文件路径；只有真实存在且状态为 ok 时才返回（绝不返回试听冒充全曲）。"""
    row = get_track_meta(track_id)
    if not row:
        return None
    if row.get("full_audio_status") != "ok":
        return None
    path = row.get("full_audio_path") or ""
    return path if path and os.path.exists(path) else None


def get_sfx_path(sfx_id: int) -> str | None:
    """获取指定音效的本地真实物理路径。"""
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT local_path FROM sfx_library WHERE id = %s", (sfx_id,))
            row = cur.fetchone()
            if row and row.get("local_path") and os.path.exists(row["local_path"]):
                return row["local_path"]
    return None


def _openverse_opener():
    """按 env 组一个 opener（代理语义与卡 t_63a80d03 逐字节一致）。

    默认值 = 本机 Clash（裸机历史行为，逐字节不变）。
    容器里 127.0.0.1 指向容器自己 → 必须显式给宿主地址（卡 t_63a80d03）；
    设为空串/`none` 表示**直连**（有公网出口的机器就不需要代理）。
    """
    proxy_url = os.environ.get("INSP_AUDIO_PROXY", "http://127.0.0.1:7897").strip()
    if proxy_url and proxy_url.lower() not in {"none", "off", "0", "-"}:
        proxy_handler = urllib.request.ProxyHandler({
            "http": proxy_url,
            "https": proxy_url,
        })
        return urllib.request.build_opener(proxy_handler)
    return urllib.request.build_opener()


def _is_timeout_error(exc: BaseException) -> bool:
    """这次失败算不算「超时/连不上」（而不是「上游回了错误页」）。

    `socket.timeout` 自 Python 3.10 起就是 `TimeoutError` 的别名，但 URLError 会把
    真正的原因藏在 `.reason` 里，所以三层都要看：异常本身、`.reason`、以及文本兜底
    （代理层抛的 `OSError: Timed out` 之类只有文本可辨）。
    """
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return True
    text = f"{type(exc).__name__}: {exc}".lower()
    return "timed out" in text or "timeout" in text or "connection refused" in text


def search_openverse_sfx(
    query: str,
    page_size: int = 8,
    page: int = 1,
    license_type: str | None = None,
    timeout: float | None = None,
    max_retries: int | None = None,
    budget_seconds: float | None = None,
) -> dict[str, Any]:
    """通过 Openverse API 检索全球无版权 CC 音效。
    特性：
    1. 严格 URL 编码（含特殊字符、空格、中文）；
    2. 支持代理重试与超时控制；
    3. 明确区分「真无结果」与「上游网络/服务失败」，禁止静默返回空数组；
    4. 支持 license 与 page 分页参数；
    5. **总时限预算**（卡 t_0e993692）：整次检索（含全部重试）不超过
       `OPENVERSE_BUDGET_SECONDS`，超预算立刻返回结构化错误，绝不让网页转圈 75s。
       预算是软上限：每次尝试的 socket 超时都被夹进「剩余预算」里，所以最坏 overshoot
       ≈ 一次尝试的收尾时间；实测见 tests/test_openverse_fastfail_t_0e993692.py。
    三个显式参数（timeout / max_retries / budget_seconds）为 None 时取 env/模块默认值，
    传了就用传的（测试与调用方可逐次覆盖）。
    """
    clean_q = (query or "").strip()
    if not clean_q:
        return {"ok": True, "results": [], "total": 0, "page": page}

    # 优先级：显式传参 > env > 模块常量（常量便于测试 patch.object）
    budget = float(budget_seconds) if budget_seconds is not None else _env_number("budget")
    per_try = float(timeout) if timeout is not None else _env_number("timeout")
    retries = int(max_retries) if max_retries is not None else int(_env_number("retries"))
    if retries < 0:
        raise ValueError(f"max_retries 不能是负数（收到 {retries}）")
    if retries > 5:
        # 预算才是硬闸门；重试次数给个上限，防误配成「预算 8s、重试 500 次」的空转
        logger.warning(f"retries={retries} 超过 5，按 5 截断（总时长由预算控制）")
        retries = 5

    params = {
        "q": clean_q,
        "page_size": str(page_size),
        "page": str(page),
    }
    if license_type:
        params["license"] = license_type

    encoded_params = urllib.parse.urlencode(params)
    url = f"https://api.openverse.org/v1/audio/?{encoded_params}"

    req = urllib.request.Request(url, headers={
        "User-Agent": "UpinStudio/1.0 (Mozilla/5.0)",
        "Accept": "application/json",
    })

    started = time.monotonic()
    attempts_made = 0
    last_error = ""
    last_kind = "upstream_timeout"

    for attempt in range(retries + 1):
        remaining = budget - (time.monotonic() - started)
        if remaining <= 0:
            # 预算耗尽 → 立刻收摊，不再起下一次尝试（哪怕一次都没成功过）
            logger.warning(
                f"Openverse '{clean_q}' 超出总时限预算 {budget:g}s"
                f"（已试 {attempts_made} 次，用时 {time.monotonic() - started:.2f}s）→ 快速失败")
            break
        attempts_made += 1
        try:
            # 单次超时 = min(配置单次, 剩余预算)：把总时长钉在预算里
            with _openverse_opener().open(req, timeout=min(per_try, remaining)) as resp:
                data = json.loads(resp.read().decode())
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                # 上游「成功返回」但形状不是 Openverse（网关 HTML 页、限流页被 200 包装、
                # 接口改版）—— 这按**失败**处理：把空数组当「真没搜到」返回给用户，
                # 就是把故障伪装成数据（本仓铁律）。
                keys = sorted(data)[:5] if isinstance(data, dict) else "-"
                raise ValueError(f"上游响应形状不对：results 不是数组（顶层键={keys}）")
            raw_results = data["results"]
            results = []
            for item in raw_results:
                results.append({
                    "id": item.get("id"),
                    "title": item.get("title") or "Untitled Sound",
                    "creator": item.get("creator") or "Openverse Artist",
                    "audio_url": item.get("url"),
                    "license": item.get("license"),
                    "duration": round(float(item.get("duration") or 0) / 1000, 1),
                    "tags": [t.get("name") for t in (item.get("tags") or [])[:4]],
                })
            return {
                "ok": True,
                "results": results,
                "result_count": data.get("result_count", len(results)),
                "page_count": data.get("page_count", 1),
                "page": page,
                "attempts": attempts_made,
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            }
        except Exception as exc:  # noqa: BLE001 - 上游形态太杂，分类后决定重试还是收摊
            last_kind = "upstream_timeout" if _is_timeout_error(exc) else "upstream_error"
            last_error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                f"Openverse request attempt {attempt + 1}/{retries + 1} failed "
                f"for '{clean_q}': {last_error}")

    # 重试/预算耗尽：明确返回错误结构，严禁静默假装「没有结果」
    elapsed_ms = round((time.monotonic() - started) * 1000)
    tail = last_error or f"未发起请求（总时限预算 {budget:g}s 已被占满）"
    return {
        "ok": False,
        "error": last_kind,
        "detail": (f"Openverse API 检索失败：{attempts_made} 次尝试 / {elapsed_ms}ms 后放弃"
                   f"（预算 {budget:g}s，单次 {per_try:g}s）；最后错误 {tail}"),
        "results": [],
        "attempts": attempts_made,
        "elapsed_ms": elapsed_ms,
        "budget_ms": round(budget * 1000),
    }

