"""lyrics.py — BGM 歌词（LRC）多源回填：网易云 → 酷狗 → QQ 音乐。

为什么复用 Folia 的三个 API 容器
--------------------------------
`folia-major`（本机 1.2.0 栈）已经把 NeteaseCloudMusicApi / KuGouMusicApi /
QQMusicApi 跑成常驻容器，且它们各自带歌词端点。再引入第三方歌词 SDK 只会
多一套鉴权、多一处失效面。因此这里的纪律是：

* **只读这三家的公开接口**，凭据一律不落库、不进日志；
* 三家按「版权覆盖 + 歌词质量」排序：网易云（LRC + 官方翻译）→ 酷狗（decode=1
  直接给明文 LRC）→ QQ（多数曲目要登录态，作末位兜底）；
* **匹配宁缺毋滥**：歌名/歌手相似度不达阈值就记 no_match，绝不把同名不同曲的
  歌词贴上去。错配歌词比没有歌词更糟——用户会拿它做字幕。

数据落库列见 schema/018_audio_lyrics.sql。
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

logger = logging.getLogger("lyrics")

#: Folia 三个音乐 API 的宿主回环入口（compose.override.yaml 只绑 127.0.0.1）
NETEASE_BASE = os.environ.get("INSP_LYRIC_NETEASE", "http://127.0.0.1:13081").rstrip("/")
KUGOU_BASE = os.environ.get("INSP_LYRIC_KUGOU", "http://127.0.0.1:13082").rstrip("/")
QQ_BASE = os.environ.get("INSP_LYRIC_QQ", "http://127.0.0.1:13083").rstrip("/")

#: 单次 HTTP 超时（秒）。三家都在本机回环，8s 足够；超时即记 error 让 worker 重试
HTTP_TIMEOUT = float(os.environ.get("INSP_LYRIC_TIMEOUT", "8"))

#: 歌名相似度下限（低于此值哪怕是唯一搜索结果也不认）
TITLE_MIN_SIM = 0.62

#: 歌手相似度下限（允许歌手缺失，但一旦给了歌手就必须达到）
ARTIST_MIN_SIM = 0.32

#: 判定「纯音乐」的常见标记（曲库对无词曲目的固定文案）
_INSTRUMENTAL_MARKERS = ("纯音乐", "此歌曲为没有填词的纯音乐", "instrumental")

#: 曲名里需要剥掉的噪声后缀（(Live) / [Remastered] / feat. xxx 等）
_NOISE_RE = re.compile(
    r"[\(\（\[\【][^\)\）\]\】]{0,24}(live|remix|version|版|伴奏|remaster|feat|demo|cover|翻唱)[^\)\）\]\】]{0,24}[\)\）\]\】]",
    re.IGNORECASE,
)
_FEAT_RE = re.compile(r"\s*(feat\.?|ft\.?|&)\s+.*$", re.IGNORECASE)


def _http_json(url: str, *, method: str = "GET", data: bytes | None = None,
               headers: dict[str, str] | None = None, retries: int = 2) -> Any:
    """最小 HTTP 客户端：只处理 JSON，失败重试，异常向上抛（由调用方决定降级）。"""
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, method=method,
                                         headers=headers or {})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001 — 网络层统一重试
            last_exc = exc
            logger.info("lyric http failed (%s/%s): %s", attempt + 1, retries + 1, type(exc).__name__)
    raise last_exc  # type: ignore[misc]


def _get(path: str, base: str, **params: Any) -> Any:
    url = f"{base}{path}?{urllib.parse.urlencode(params)}"
    return _http_json(url)


def normalize(text: str) -> str:
    """归一化曲名/歌手：全半角统一、去括号噪声、去标点、小写、压缩空白。"""
    s = unicodedata.normalize("NFKC", text or "").strip()
    s = _NOISE_RE.sub(" ", s)
    s = _FEAT_RE.sub("", s)
    s = re.sub(r"[^\w\u4e00-\u9fff]+", " ", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def similarity(a: str, b: str) -> float:
    a_n, b_n = normalize(a), normalize(b)
    if not a_n or not b_n:
        return 0.0
    if a_n == b_n:
        return 1.0
    # 包含关系（「小城夏天」vs「小城夏天 (Live)」）直接给高分
    if a_n in b_n or b_n in a_n:
        return 0.92
    return difflib.SequenceMatcher(None, a_n, b_n).ratio()


def score_candidate(title: str, artist: str, cand_title: str, cand_artist: str) -> float:
    """综合打分：歌名权重 0.72，歌手 0.28；歌手缺失时只看歌名。"""
    t = similarity(title, cand_title)
    if not (cand_artist or "").strip():
        return t
    a = similarity(artist, cand_artist)
    return 0.72 * t + 0.28 * a


def _accept(title: str, artist: str, cand_title: str, cand_artist: str) -> tuple[bool, float]:
    """硬门禁：歌名必须过线；给了歌手就必须同时过歌手线（防同名不同曲）。"""
    t = similarity(title, cand_title)
    if t < TITLE_MIN_SIM:
        return False, 0.72 * t
    if (cand_artist or "").strip() and (artist or "").strip():
        a = similarity(artist, cand_artist)
        if a < ARTIST_MIN_SIM:
            return False, 0.72 * t + 0.28 * a
        return True, 0.72 * t + 0.28 * a
    return True, 0.72 * t + 0.28 * (0.5 if not (cand_artist or "").strip() else 0.0)


def _clean_lrc(text: str) -> str:
    """统一换行/去 BOM；不做任何时间码改写。"""
    t = (text or "").replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    return t.strip("\n")


def _looks_instrumental(lrc: str) -> bool:
    if not lrc.strip():
        return False
    body = re.sub(r"^\[[^\]]*\]\s*$", "", lrc, flags=re.MULTILINE)
    body = re.sub(r"\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]", "", body).strip()
    low = body.lower()
    if len(body) <= 40 and any(m in low for m in _INSTRUMENTAL_MARKERS):
        return True
    return not re.search(r"\[\d{1,2}:\d{2}", lrc)


# --------------------------------------------------------------------------- #
# Provider 1：网易云（LRC + 官方翻译）
# --------------------------------------------------------------------------- #
def _netease(title: str, artist: str) -> dict[str, Any] | None:
    data = _get("/search", NETEASE_BASE, keywords=f"{title} {artist}".strip(), limit=8, type=1)
    songs = ((data or {}).get("result") or {}).get("songs") or []
    best, best_score = None, 0.0
    for s in songs:
        c_title = s.get("name") or ""
        c_artist = "/".join(a.get("name", "") for a in (s.get("artists") or []))
        ok, sc = _accept(title, artist, c_title, c_artist)
        if ok and sc > best_score:
            best, best_score = s, sc
    if not best:
        return None
    sid = best.get("id")
    ly = _get("/lyric", NETEASE_BASE, id=sid, lv=-1, tv=-1)
    lrc = _clean_lrc(((ly or {}).get("lrc") or {}).get("lyric") or "")
    tlyric = _clean_lrc(((ly or {}).get("tlyric") or {}).get("lyric") or "")
    if not lrc:
        return None
    return {
        "source": "netease", "source_id": str(sid),
        "title": best.get("name") or "", "artist": "/".join(a.get("name", "") for a in (best.get("artists") or [])),
        "lrc": lrc, "tlyric": tlyric or None, "score": round(best_score, 3),
        "cover_url": ((best.get("album") or {}).get("picUrl") or ""),
        "duration_ms": best.get("duration"),
    }


# --------------------------------------------------------------------------- #
# Provider 2：酷狗（search/song → search/lyric → lyric?decode=1&fmt=lrc）
# --------------------------------------------------------------------------- #
def _kugou(title: str, artist: str) -> dict[str, Any] | None:
    data = _get("/search/song", KUGOU_BASE, keyword=f"{title} {artist}".strip(), limit=8)
    lists = ((data or {}).get("data") or {}).get("lists") or []
    best, best_score = None, 0.0
    for s in lists:
        c_title = s.get("SongName") or s.get("OriSongName") or ""
        c_artist = s.get("SingerName") or ""
        ok, sc = _accept(title, artist, c_title, c_artist)
        if ok and sc > best_score:
            best, best_score = s, sc
    if not best:
        return None
    cand = _get("/search/lyric", KUGOU_BASE, hash=best.get("FileHash") or "")
    cands = (cand or {}).get("candidates") or []
    if not cands:
        return None
    c = cands[0]
    ly = _get("/lyric", KUGOU_BASE, id=c.get("id"), accesskey=c.get("accesskey"),
              decode=1, fmt="lrc")
    lrc = _clean_lrc((ly or {}).get("decodeContent") or "")
    if not lrc:
        return None
    return {
        "source": "kugou", "source_id": str(c.get("id") or ""),
        "title": best.get("SongName") or best.get("OriSongName") or "",
        "artist": best.get("SingerName") or "",
        "lrc": lrc, "tlyric": None, "score": round(best_score, 3),
        "cover_url": "", "duration_ms": int(best.get("Duration") or 0) * 1000,
    }


# --------------------------------------------------------------------------- #
# Provider 3：QQ 音乐（getLyric/:songmid；多数曲目要登录态，末位兜底）
# --------------------------------------------------------------------------- #
def _qq(title: str, artist: str) -> dict[str, Any] | None:
    data = _get("/search", QQ_BASE, keyword=f"{title} {artist}".strip(), limit=8)
    items = (data or {}).get("items") or []
    best, best_score = None, 0.0
    for s in items:
        c_title = s.get("title") or s.get("name") or ""
        singers = s.get("singer") or []
        c_artist = "/".join(x.get("name", "") for x in singers if isinstance(x, dict))
        ok, sc = _accept(title, artist, c_title, c_artist)
        if ok and sc > best_score:
            best, best_score = s, sc
    if not best:
        return None
    mid = best.get("mid") or best.get("songmid")
    if not mid:
        return None
    ly = _get("/getLyric", QQ_BASE, songmid=mid, isFormat=1)
    resp = (ly or {}).get("response") or {}
    lrc = _clean_lrc(resp.get("lyric") or "")
    if not lrc or (ly or {}).get("response", {}).get("retcode") not in (0, None):
        return None
    trans = _clean_lrc(resp.get("trans") or "")
    return {
        "source": "qq", "source_id": str(mid),
        "title": best.get("title") or best.get("name") or "",
        "artist": "/".join(x.get("name", "") for x in (best.get("singer") or []) if isinstance(x, dict)),
        "lrc": lrc, "tlyric": trans or None, "score": round(best_score, 3),
        "cover_url": "", "duration_ms": best.get("interval"),
    }


PROVIDERS: tuple[tuple[str, Callable[[str, str], dict[str, Any] | None]], ...] = (
    ("netease", _netease),
    ("kugou", _kugou),
    ("qq", _qq),
)


def fetch_lyric(title: str, artist: str) -> dict[str, Any]:
    """按 provider 顺序取歌词，返回事实化结论。

    status:
      ok            拿到带时间轴歌词
      instrumental  曲目存在但为纯音乐（曲库明确标注 / 无任何时间码）
      no_match      三家曲库都没找到达标匹配
      error         三家全部网络失败（可重试）
    """
    if not (title or "").strip():
        return {"status": "no_match", "error": "empty_title"}

    errors: list[str] = []
    for name, fn in PROVIDERS:
        try:
            hit = fn(title, artist)
        except Exception as exc:  # noqa: BLE001 — 单家失败降级到下一家
            errors.append(f"{name}:{type(exc).__name__}")
            logger.info("provider %s failed for %s - %s: %s", name, title, artist, exc)
            continue
        if not hit:
            continue
        if _looks_instrumental(hit["lrc"]):
            return {**hit, "status": "instrumental"}
        return {**hit, "status": "ok"}

    if errors and len(errors) == len(PROVIDERS):
        return {"status": "error", "error": ";".join(errors)}
    return {"status": "no_match", "error": ";".join(errors) or None}


def lrc_filename(title: str, artist: str, track_id: int | None = None) -> str:
    """生成安全的 .lrc 文件名：`歌手 - 歌名.lrc`（去掉路径分隔符）。"""
    def _safe(s: str) -> str:
        s = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", s or "").strip()
        return re.sub(r"\s+", " ", s)[:80]

    name = f"{_safe(artist)} - {_safe(title)}".strip(" -")
    if not name:
        name = f"track-{track_id or 0}"
    return f"{name}.lrc"


def plain_text(lrc: str) -> str:
    """把 LRC 还原成无时间码的纯歌词文本（给字幕/文案复用）。"""
    lines = []
    for raw in _clean_lrc(lrc).split("\n"):
        line = re.sub(r"\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]", "", raw).strip()
        if not line or re.match(r"^\[[a-zA-Z]+:.*\]$", line):
            continue
        lines.append(line)
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 落库
# --------------------------------------------------------------------------- #
def save_track_lyric(track_id: int, *, dry_run: bool = False) -> dict[str, Any]:
    """给单条 audio_tracks 回填歌词并写库，返回该条结论（供脚本/worker 复用）。"""
    from panel.db import connect, write_connect

    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, title, artist, lyric_attempts FROM audio_tracks WHERE id = %s",
                    (track_id,))
        row = cur.fetchone()
    if not row:
        return {"status": "error", "error": "track_not_found", "track_id": track_id}

    result = fetch_lyric(row["title"] or "", row["artist"] or "")
    payload = {
        "track_id": track_id,
        "status": result["status"],
        "source": result.get("source"),
        "source_id": result.get("source_id"),
        "lrc": result.get("lrc"),
        "tlyric": result.get("tlyric"),
        "title": result.get("title"),
        "artist": result.get("artist"),
        "score": result.get("score"),
        "error": result.get("error"),
    }
    if dry_run:
        return payload

    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE audio_tracks
               SET lyric_status     = %(status)s,
                   lyric_source     = %(source)s,
                   lyric_source_id  = %(source_id)s,
                   lyric_lrc        = %(lrc)s,
                   lyric_tlyric     = %(tlyric)s,
                   lyric_title      = %(title)s,
                   lyric_artist     = %(artist)s,
                   lyric_score      = %(score)s,
                   lyric_error      = %(error)s,
                   lyric_attempts   = lyric_attempts + 1,
                   lyric_fetched_at = now()
             WHERE id = %(track_id)s
            """,
            payload,
        )
        conn.commit()
    return payload
