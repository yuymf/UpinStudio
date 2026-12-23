#!/usr/bin/env python3
"""
ingest.py — 素材入库：ffprobe 元数据 + sha256 内容哈希去重 + 质检门禁 + 原文归档

质检门禁（任一命中即 quality_status=rejected，写 reject_reason，不生成 shots）：
  1. ffprobe_failed     ffprobe 解析失败 / 无视频流 / 时长不可解析
  2. duration_too_short 时长 < 0.5s
  3. all_black          blackdetect 判定的黑场总时长 >= 95% 片长
  4. no_audio_stream    无音轨 —— 语义是「拦下载失败产物」：**source=local
     （自托管上传/扫描）默认豁免**（卡 t_bf04dc18：Lite 用户的无声录屏必须能
     切镜浏览），可用 INSP_REJECT_NO_AUDIO=0/1 显式覆盖。

去重（两级）：
  1. 字节级：sha256(整文件) 命中 assets.content_hash → 不新增行，输出 duplicate。
  2. 内容级：duration ±0.1s + 首/中/尾 7 帧 dHash 同源判定（media_fingerprint.py）。
     同一支片的多个画质副本 sha256 不同，但内容同源 →
       · 保留最高分辨率（width*height）者为 accepted；
       · 其余写 quality_status='duplicate' + superseded_by=<保留者 id>，文件保留可追溯；
       · 低分辨率先入库、高清后到时，会把先入库的那行降级为 duplicate 并改指向新行。

归档：通过者（accepted / duplicate）原文复制到 RAW_ROOT/YYMMDD-事件/<source>/<原名>
      被拒素材不归档（local_path 记原始路径），避免把垃圾写进素材库。

数据根：默认 /mnt/data/upinstudio，可用环境变量 INSP_DATA_ROOT 覆盖
        （测试必须指向临时目录，禁止写生产数据目录）。

用法：
  .venv/bin/python scripts/ingest.py <文件或目录> [--source mediago] [--event 261019-B站]
  .venv/bin/python scripts/ingest.py "$INSP_MEDIAGO_ROOT/downloads" --source mediago --json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT))

from panel import config  # noqa: E402
# author 判据的唯一来源是 panel/author.py（零依赖模块，子进程 ingest 也能安全 import）。
# 各入库路径不许再自己写一份「有没有作者」的判断 —— 判据分叉的那一刻，闸就形同虚设。
from panel.author import (  # noqa: E402
    AUTHOR_UNRESOLVED,
    missing_author_reason,
)
import media_fingerprint as fp_mod  # noqa: E402

DATA_ROOT = config.DATA_ROOT
RAW_ROOT = config.RAW_ROOT
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".flv", ".ts", ".mpg", ".mpeg"}

MIN_DURATION_SEC = 0.5
BLACK_RATIO_REJECT = 0.95
BLACK_MIN_DURATION = 0.5   # blackdetect 最短黑场，避免闪黑误判


# --------------------------------------------------------------------------- env / db
def read_env(path: Path = ENV_PATH) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def connect(dsn: str | None):
    import psycopg
    if dsn:
        return psycopg.connect(dsn)
    # **env 优先于 .env**（卡 t_113f2dfb）：容器里 worker 用 `DATABASE_URL` 指定数据库，
    # 而仓内 `.env` 可能还指着宿主机那套 —— 反过来读会让容器里的入库写进另一个库
    # （实测踩过：探针给 env 指了临时库，ingest 仍然写了生产库 779 行）。
    # `panel/config.database_url()` 一直是这个优先级，两处现在一致。
    url = os.environ.get("DATABASE_URL") or read_env().get("DATABASE_URL")
    if not url:
        raise SystemExit(f"FATAL: 没有 DSN。请先跑 scripts/setup_db.py（{ENV_PATH} 不存在或缺少 DATABASE_URL）")
    return psycopg.connect(url)


# --------------------------------------------------------------------------- probe
class ProbeError(RuntimeError):
    pass


def _frac(value: str | None) -> float | None:
    """'30000/1001' -> 29.97"""
    if not value:
        return None
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else None
        return float(value)
    except (ValueError, ZeroDivisionError):
        return None


def probe(path: Path) -> dict:
    """ffprobe 取元数据。失败抛 ProbeError（含 stderr 摘要，供 reject_reason）。

    注意 `errors="replace"`：B 站片的 metadata tag 里经常带 GBK/坏字节，strict utf-8 会让
    `text=True` 的解码本身抛 UnicodeDecodeError —— 表现为「什么都对但入库失败」的玄学 bug
    （实测某些 B 站片的 metadata tag 带 GBK/坏字节）。元数据是给人看的，坏字节用 U+FFFD 换掉即可。
    """
    cmd = ["ffprobe", "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", str(path)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=180)
    except subprocess.TimeoutExpired as exc:
        raise ProbeError("ffprobe timeout >180s") from exc
    except OSError as exc:
        raise ProbeError(f"ffprobe not runnable: {exc}") from exc

    if p.returncode != 0:
        msg = (p.stderr or "").strip().splitlines()
        raise ProbeError("ffprobe rc=%d: %s" % (p.returncode, (msg[-1] if msg else "unknown")[:300]))
    try:
        data = json.loads(p.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ProbeError(f"ffprobe json unparsable: {exc}") from exc

    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    # 关键：mp4 常带 attached_pic（封面图，codec=mjpeg）也是 codec_type=video，
    # 必须排除，否则宽高/fps 会取到封面而不是正片。
    videos = [s for s in streams
              if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    if not videos:
        videos = [s for s in streams if s.get("codec_type") == "video"]
    if not videos:
        raise ProbeError("no video stream")
    v = videos[0]
    audios = [s for s in streams if s.get("codec_type") == "audio"]

    duration = None
    for cand in (fmt.get("duration"), v.get("duration")):
        try:
            duration = float(cand)
        except (TypeError, ValueError):
            continue
        if duration and duration > 0:
            break
        duration = None
    if duration is None:
        raise ProbeError("duration unparsable (format.duration / stream.duration both missing)")

    return {
        "duration_sec": round(duration, 3),
        "width": int(v.get("width") or 0) or None,
        "height": int(v.get("height") or 0) or None,
        "fps": _frac(v.get("r_frame_rate")),
        "codec": v.get("codec_name"),
        "audio_streams": len(audios),
        "video_streams": len(videos),
    }


def black_ratio(path: Path, duration: float) -> tuple[float, int]:
    """跑 blackdetect（降采样提速），返回 (黑场总时长/片长, 黑场段数)。"""
    if duration <= 0:
        return 1.0, 0
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-an",
           "-vf", f"scale=160:-2,blackdetect=d={BLACK_MIN_DURATION}:pix_th=0.10",
           "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=1800)
    except (subprocess.TimeoutExpired, OSError):
        # 黑场检测失败不当作"坏片"，交给其它门禁；宁可放过也不误杀
        return 0.0, 0
    durs = [float(x) for x in re.findall(r"black_duration:\s*([0-9.]+)", p.stderr or "")]
    total = sum(durs)
    return min(1.0, total / duration), len(durs)


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


# --------------------------------------------------------------------------- gate
def reject_no_audio(source: str | None) -> bool:
    """无音轨要不要拒 —— 门禁语义是「拦下载失败产物」，不是「不许有无声素材」。

    - `INSP_REJECT_NO_AUDIO=0/1` 显式覆盖（最高优先级）；
    - 未设时：`local`（自托管上传/扫描，用户自己的录屏、默片很常见）**不拒**；
      其它来源（mediago/bilibili/youtube…）保持历史行为（拒）。
    """
    raw = (os.environ.get("INSP_REJECT_NO_AUDIO") or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    return str(source or "").lower() != "local"


def quality_gate(path: Path, source: str | None = None) -> tuple[dict | None, str | None]:
    """返回 (meta, reject_reason)。reject_reason 为 None 表示通过。"""
    try:
        meta = probe(path)
    except ProbeError as exc:
        return None, f"ffprobe_failed: {exc}"

    if meta["duration_sec"] < MIN_DURATION_SEC:
        return meta, f"duration_too_short: {meta['duration_sec']:.3f}s < {MIN_DURATION_SEC}s"

    ratio, segs = black_ratio(path, meta["duration_sec"])
    if ratio >= BLACK_RATIO_REJECT:
        return meta, f"all_black: {ratio * 100:.1f}% black (>= {BLACK_RATIO_REJECT * 100:.0f}%, {segs} segment(s))"

    if meta["audio_streams"] < 1 and reject_no_audio(source):
        return meta, "no_audio_stream"

    return meta, None


# --------------------------------------------------------------------------- archive
def event_dir_name(event: str | None, when: datetime) -> str:
    """事件名 → YYMMDD-事件；未给 → unknown-YYYYMMDD"""
    if not event:
        return f"unknown-{when:%Y%m%d}"
    e = event.strip()
    if re.match(r"^\d{6}-", e):
        return e
    if re.match(r"^\d{8}-", e):
        return e[:6] + "-" + e[7:]
    return f"{when:%y%m%d}-{e}"


def archive(src: Path, event: str | None, source: str, when: datetime) -> Path:
    dest_dir = RAW_ROOT / event_dir_name(event, when) / source
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    if dest.exists() and dest.stat().st_size == src.stat().st_size:
        return dest
    shutil.copy2(src, dest)
    return dest


# --------------------------------------------------------------------------- db ops
INSERT_SQL = """
INSERT INTO assets (source, source_ref, origin_url, local_path, content_hash,
                    duration_sec, width, height, fps, codec, audio_streams,
                    rights, quality_status, reject_reason, superseded_by, content_fp)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s::jsonb)
ON CONFLICT (content_hash) DO NOTHING
RETURNING id
"""


def _resolution(meta: dict) -> int:
    """分辨率比较键：像素总数。缺失按 0（最低优先）。"""
    return int(meta.get("width") or 0) * int(meta.get("height") or 0)


def find_same_source(cur, meta: dict, fp: dict | None) -> tuple[int, dict, dict] | None:
    """在 accepted 素材里找内容同源者。返回 (asset_id, 其 meta, 比对明细) 或 None。

    只和 accepted 比：duplicate 已经指向某个保留者，rejected 内容不可用。
    """
    if not fp:
        return None
    dur = meta.get("duration_sec")
    if dur is None:
        return None
    cur.execute("""
        SELECT id, width, height, duration_sec, content_fp
          FROM assets
         WHERE quality_status = 'accepted'
           AND duration_sec IS NOT NULL
           AND abs(duration_sec - %s) <= %s
         ORDER BY id
    """, (dur, fp_mod.DURATION_TOLERANCE_SEC))
    best = None
    for aid, w, h, d, raw_fp in cur.fetchall():
        other = {"width": w, "height": h, "duration_sec": float(d) if d is not None else None}
        detail = fp_mod.compare(fp, fp_mod.loads(raw_fp), dur, other["duration_sec"])
        if detail["same_source"]:
            # 多个同源候选（理论上不该有）时取分辨率最高者，保证「保留最高分辨率」不变式
            if best is None or _resolution(other) > _resolution(best[1]):
                best = (aid, other, detail)
    return best


def _archive_or_path(path: Path, event: str | None, source: str, when: datetime,
                     archive_raw: bool) -> Path:
    return archive(path, event, source, when) if archive_raw else path.resolve()


def _display(s: str) -> str:
    """把含 surrogateescape 坏字节的路径变成「可入库、可打印」的 UTF-8 串。

    为什么要它：psycopg / json / stdout 都不接受 lone surrogate。素材名带 GBK 坏字节时，
    不修的话入库直接抛 UnicodeEncodeError（实测事故），修完只是显示成 U+FFFD，
    磁盘上的真实文件名一个字都不动。
    """
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return os.fsencode(s).decode("utf-8", "replace")


# ---- 第三级去重：业务级（同一 bvid 只允许一个 accepted 资产）-------------------
BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")


def bvid_of(origin_url: str | None, rights: dict | None) -> str | None:
    """从 rights.bvid 或 origin_url 里取 bvid。"""
    if rights and rights.get("bvid"):
        return str(rights["bvid"])
    m = BVID_RE.search(origin_url or "")
    return m.group(1) if m else None


def find_accepted_by_bvid(cur, bvid: str) -> int | None:
    """按 bvid 找已 accepted 的资产 id。

    为什么需要这一级：字节级（sha256）和内容级（dHash 指纹）都可能漏判 ——
    实测同一支片被重复入库成 asset 12/13（两次下载的文件字节不同，
    指纹比对在容差边界上判成「不同源」）。但业务事实是确定的：
    **一个 bvid 在素材库里只应有一个 accepted 资产**，重复下载必须直接认领已有资产，
    而不是再插一行（重复行会让下游拆镜/打标把同一支片算两遍）。
    """
    cur.execute("""
        SELECT id FROM assets
         WHERE quality_status = 'accepted'
           AND (rights->>'bvid' = %s OR origin_url LIKE %s)
         ORDER BY id LIMIT 1
    """, (bvid, f"%{bvid}%"))
    row = cur.fetchone()
    return row[0] if row else None


def ingest_one(cur, path: Path, *, source: str, event: str | None, origin_url: str | None,
               source_ref: str | None, rights: dict, when: datetime, archive_raw: bool) -> dict:
    digest = sha256_file(path)

    cur.execute("SELECT id, quality_status FROM assets WHERE content_hash = %s", (digest,))
    row = cur.fetchone()
    if row:
        return {"file": _display(path.name), "status": "duplicate", "duplicate_kind": "content_hash",
                "asset_id": row[0], "existing_quality": row[1], "content_hash": digest}

    # 业务级去重：同一 bvid 已 accepted 过 → 直接认领，不再插新行
    bvid = bvid_of(origin_url, rights)
    if bvid:
        keeper_id = find_accepted_by_bvid(cur, bvid)
        if keeper_id:
            return {"file": _display(path.name), "status": "duplicate", "duplicate_kind": "same_bvid",
                    "asset_id": keeper_id, "bvid": bvid, "content_hash": digest}

    meta, reason = quality_gate(path, source=source)

    if reason:
        local_path = _display(str(path.resolve()))
        cur.execute(INSERT_SQL, (
            source, source_ref, origin_url, local_path, digest,
            (meta or {}).get("duration_sec"), (meta or {}).get("width"), (meta or {}).get("height"),
            (meta or {}).get("fps"), (meta or {}).get("codec"), (meta or {}).get("audio_streams") or 0,
            json.dumps(rights, ensure_ascii=False), "rejected", reason, None, None,
        ))
        new_id = cur.fetchone()[0]
        return {"file": _display(path.name), "status": "rejected", "asset_id": new_id,
                "reason": reason, "content_hash": digest,
                "duration_sec": (meta or {}).get("duration_sec")}

    # reason 为 None ⇒ quality_gate 必然返回了 meta（见 quality_gate 的返回契约）。
    # 显式断言让类型系统也认这条不变式，避免下游到处写 `meta or {}` 掩盖真实缺陷。
    assert meta is not None, "quality_gate 契约破坏：reason=None 但 meta=None"

    # ---- 卡 t_d00fe8e4：author 闸 —— 平台可识别的素材绝不许以「无作者」形态入库 ----
    # 失败模式（先列再挡）：
    #   * B 站单条导入没解析博主 → rights 里没有 author，bvid 也不在 up_videos，
    #     于是落一条 author=NULL 的 accepted；展示层的兜底要么把它并进某个真实 UP
    #     主的专柜（旧行为，实测 4 条「百万剪辑狮」被并进「火兰朋克」），要么让它
    #     在按博主视图里彻底看不见（新中性桶）。两种都不该发生 —— 所以在这里拒。
    #   * rights 里 author 写成空串/纯空格 → 触发器 `nullif(btrim(...))` 判空，
    #     效果和没写一样，所以这里同样按「没有」处理。
    # 判据只对**平台可识别行**（有 bvid，或 origin_url 指向 B 站/YouTube）生效：
    # 本地上传结构上没有作者字段，「无作者的本地素材要不要进博主专柜」是产品口径
    # （已交 chief/用户拍板，见卡 t_d00fe8e4），不在这里替用户决定。
    # 判据本身在 `panel/author.py::missing_author_reason` —— 只有一份，测试打的就是它。
    author_reason = missing_author_reason(cur, bvid=bvid, origin_url=origin_url, rights=rights)
    if author_reason:
        local_path = _display(str(path.resolve()))
        cur.execute(INSERT_SQL, (
            source, source_ref, origin_url, local_path, digest,
            meta["duration_sec"], meta["width"], meta["height"], meta["fps"],
            meta["codec"], meta["audio_streams"] or 0,
            json.dumps(rights, ensure_ascii=False), "rejected", author_reason, None, None,
        ))
        rejected_id = cur.fetchone()[0]
        return {"file": _display(path.name), "status": "rejected", "asset_id": rejected_id,
                "reason": author_reason, "content_hash": digest,
                "duration_sec": meta["duration_sec"]}

    # ---- 内容级去重：同源多画质 ----
    fp = fp_mod.build(path, meta["duration_sec"])
    keeper = find_same_source(cur, meta, fp)
    fp_json = fp_mod.dumps(fp)

    if keeper and _resolution(meta) <= _resolution(keeper[1]):
        # 新文件分辨率不高于已有保留者 → 新文件记为 duplicate，指向保留者
        keeper_id, keeper_meta, detail = keeper
        dest = _archive_or_path(path, event, source, when, archive_raw)
        cur.execute(INSERT_SQL, (
            source, source_ref, origin_url, _display(str(dest)), digest,
            meta["duration_sec"], meta["width"], meta["height"], meta["fps"], meta["codec"],
            meta["audio_streams"], json.dumps(rights, ensure_ascii=False),
            "duplicate", None, keeper_id, fp_json,
        ))
        new_id = cur.fetchone()[0]
        if new_id is None:      # ON CONFLICT DO NOTHING 命中：并发插入同一 content_hash
            raise RuntimeError("并发入库冲突：content_hash 已被另一进程写入，请重跑该文件")
        return {"file": _display(path.name), "status": "duplicate", "duplicate_kind": "same_source_lower_res",
                "asset_id": new_id, "superseded_by": keeper_id,
                "kept_resolution": f"{keeper_meta.get('width')}x{keeper_meta.get('height')}",
                "this_resolution": f"{meta['width']}x{meta['height']}",
                "match": detail, "content_hash": digest, "local_path": _display(str(dest)), **meta}

    # ---- 入库为 accepted（可能是首个，也可能是更高分辨率替换旧的）----
    dest = _archive_or_path(path, event, source, when, archive_raw)
    cur.execute(INSERT_SQL, (
        source, source_ref, origin_url, _display(str(dest)), digest,
        meta["duration_sec"], meta["width"], meta["height"], meta["fps"], meta["codec"],
        meta["audio_streams"], json.dumps(rights, ensure_ascii=False),
        "accepted", None, None, fp_json,
    ))
    new_id = cur.fetchone()[0]

    if new_id is None:          # ON CONFLICT DO NOTHING 命中：并发插入同一 content_hash
        raise RuntimeError("并发入库冲突：content_hash 已被另一进程写入，请重跑该文件")

    # ---- 复核：以库里真值（触发器算完的 assets.author）为最终判据 ----
    # 和上面那道闸不是重复劳动：上面看的是「调用方声明了什么」，这里看的是「库里剩下
    # 什么」。rights 拼错键名、触发器语义变更、别的卡新加入库路径绕过闸 —— 三种情况
    # 都会在这里变成 rejected，而不是留一条安静的无主 accepted 去污染博主专柜。
    # 必须放在 supersede 之前：一旦把旧的低分辨行改指向这条，再判它 rejected 就留下
    # 一排指向被拒行的 duplicate。
    cur.execute("SELECT author FROM assets WHERE id = %s", (new_id,))
    _author_row = cur.fetchone()
    verify_reason = missing_author_reason(
        cur, bvid=bvid, origin_url=origin_url, rights=rights,
        stored_author=(_author_row[0] if _author_row else ""))
    if verify_reason:
        cur.execute("UPDATE assets SET quality_status = 'rejected', reject_reason = %s "
                    "WHERE id = %s", (verify_reason, new_id))
        return {"file": _display(path.name), "status": "rejected", "asset_id": new_id,
                "reason": verify_reason, "content_hash": digest,
                "duration_sec": meta["duration_sec"], "verify": "post_insert_author"}

    superseded: list[int] = []
    if keeper:
        # 高清后到：旧的低分辨率行降级为 duplicate 并改指向新行；
        # 原本挂在旧行下的 duplicate 一并改指向，避免出现二级指向。
        old_id = keeper[0]
        cur.execute("UPDATE assets SET quality_status='duplicate', superseded_by=%s WHERE id=%s",
                    (new_id, old_id))
        cur.execute("UPDATE assets SET superseded_by=%s WHERE superseded_by=%s", (new_id, old_id))
        superseded = [old_id]

    result = {"file": _display(path.name), "status": "accepted", "asset_id": new_id,
              "content_hash": digest, "local_path": _display(str(dest)), **meta}
    if keeper:
        result["supersedes"] = superseded
        result["match"] = keeper[2]
        result["upgraded_from"] = f"{keeper[1].get('width')}x{keeper[1].get('height')}"
    return result


def expand(targets: list[str]) -> list[Path]:
    files: list[Path] = []
    for t in targets:
        p = Path(t).expanduser()
        if p.is_dir():
            files.extend(sorted(x for x in p.rglob("*") if x.is_file() and x.suffix.lower() in VIDEO_EXTS))
        elif p.is_file():
            files.append(p)
        else:
            print(f"WARN: 路径不存在，跳过: {t}", file=sys.stderr)
    return files


def tolerant_stdout() -> None:
    """让 stdout/stderr 能写含 `surrogateescape` 的路径（坏字节文件名）。

    实测事故：素材名带 GBK 坏字节时，`print(json.dumps(...))` 直接抛
    UnicodeEncodeError —— ffmpeg 那一端已经容错了，却死在最后一步输出上。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass


def build_parser() -> argparse.ArgumentParser:
    """ingest 的 argv 契约。

    单独抽出来是为了让「argv 拼得对不对」可以在测试里用**同一份 parser** 断言，
    不必起子进程、不必连库 —— 事故（job 739 item 1201：`--source-ref -6rouh9k0gQ`
    被当成选项）就是因为契约只存在于调用方脑子里。
    """
    ap = argparse.ArgumentParser(description="素材入库 + 质检门禁 + 内容哈希去重")
    ap.add_argument("targets", nargs="+", help="本地文件或目录")
    ap.add_argument("--source", default="manual", help="来源标识（默认 manual）")
    ap.add_argument("--source-ref", default=None, help="上游系统内 ID")
    ap.add_argument("--origin-url", default=None, help="原始页面/直链")
    ap.add_argument("--event", default=None, help="事件名 → 归档到 YYMMDD-事件/；不给则 unknown-YYYYMMDD/")
    ap.add_argument("--rights", default=None, help='版权信息 JSON，默认 {"status":"unknown"}')
    ap.add_argument("--no-archive", action="store_true", help="不复制原文（仅登记）")
    ap.add_argument("--dsn", default=None, help="覆盖 DATABASE_URL（测试用）")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON 摘要")
    return ap


def main() -> int:
    tolerant_stdout()
    ap = build_parser()
    args = ap.parse_args()

    files = expand(args.targets)
    if not files:
        print("FATAL: 没有找到可入库的视频文件", file=sys.stderr)
        return 2

    rights = json.loads(args.rights) if args.rights else {"status": "unknown"}
    when = datetime.now()
    results: list[dict] = []

    with connect(args.dsn) as conn:
        with conn.cursor() as cur:
            for f in files:
                t0 = time.time()
                r: dict
                try:
                    r = ingest_one(cur, f, source=args.source, event=args.event,
                                   origin_url=args.origin_url, source_ref=args.source_ref,
                                   rights=rights, when=when, archive_raw=not args.no_archive)
                    conn.commit()
                except Exception as exc:              # 单文件失败不拖垮整批
                    conn.rollback()
                    r = {"file": f.name, "status": "error", "error": f"{type(exc).__name__}: {exc}"}
                r["elapsed_sec"] = round(time.time() - t0, 2)
                results.append(r)
                if not args.json:
                    if r["status"] == "accepted":
                        extra = ""
                        if r.get("supersedes"):
                            extra = f" SUPERSEDES={r['supersedes']}({r.get('upgraded_from')})"
                        print(f"[accepted ] id={r['asset_id']:<4} {r['file'][:60]:<60} "
                              f"{r['duration_sec']}s {r['width']}x{r['height']} fps={r['fps']} "
                              f"audio={r['audio_streams']} hash={r['content_hash'][:12]}{extra}")
                    elif r["status"] == "rejected":
                        print(f"[rejected ] id={r['asset_id']:<4} {r['file'][:60]:<60} "
                              f"reason={r['reason']}")
                    elif r["status"] == "duplicate":
                        if r.get("duplicate_kind") == "same_source_lower_res":
                            m: dict = r.get("match") or {}
                            print(f"[duplicate]        {r['file'][:60]:<60} "
                                  f"same_source_of={r['superseded_by']} "
                                  f"{r['this_resolution']}<={r['kept_resolution']} "
                                  f"hamming_mean={m.get('hamming_mean')} "
                                  f"dur_delta={m.get('duration_delta')}")
                        else:
                            print(f"[duplicate]        {r['file'][:60]:<60} "
                                  f"existing_id={r['asset_id']} quality={r.get('existing_quality')}")
                    else:
                        print(f"[error    ]        {r['file'][:60]:<60} {r['error']}")

    summary = {
        "files_seen": len(files),
        "accepted": sum(1 for r in results if r["status"] == "accepted"),
        "rejected": sum(1 for r in results if r["status"] == "rejected"),
        "duplicate": sum(1 for r in results if r["status"] == "duplicate"),
        "duplicate_same_source": sum(1 for r in results
                                     if r.get("duplicate_kind") == "same_source_lower_res"),
        "superseded_existing": sum(len(r.get("supersedes") or []) for r in results),
        "error": sum(1 for r in results if r["status"] == "error"),
        "reject_reasons": {r["file"]: r["reason"] for r in results if r["status"] == "rejected"},
        "results": results,
    }
    # stats 快照增量刷新（卡 t_5694992a）：资产落库后水位必须跟上；独立短事务 + 安全兜底，
    # 失败只让水位滞后（下一次导入/面板 fresh 读会修正），绝不让整批导入按失败收尾。
    if any(r["status"] in ("accepted", "duplicate") for r in results):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        try:
            from panel import stats_refresh  # noqa: PLC0415
            if stats_refresh.refresh_stats_safe() is None:
                summary["stats_refresh"] = "failed (滞后)"
        except Exception as exc:  # noqa: BLE001 — 同上：滞后可容忍
            summary["stats_refresh"] = f"failed: {type(exc).__name__}"
    with connect(args.dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM assets")
            summary["assets_rows_total"] = cur.fetchone()[0]
            # 终态口径：一批里「先低清后高清」会让 accepted 计数与实际终态不一致，
            # 因此额外给出按 quality_status 的落库终态，验收以它为准。
            cur.execute("SELECT quality_status, count(*) FROM assets GROUP BY 1 ORDER BY 1")
            summary["final_state"] = {k: v for k, v in cur.fetchall()}

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"\n== summary: seen={summary['files_seen']} accepted={summary['accepted']} "
              f"rejected={summary['rejected']} duplicate={summary['duplicate']} "
              f"(same_source={summary['duplicate_same_source']}) "
              f"superseded_existing={summary['superseded_existing']} "
              f"error={summary['error']}  assets_rows_total={summary['assets_rows_total']}")
        print(f"== final_state: {summary['final_state']}")
    return 0 if summary["error"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
