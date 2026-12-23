"""cutter.py — 时间线切刀物理操作（原生长边关键帧截取与文件管理）

契约：
1. 原 shot 在 split_sec 处一分为二；
2. 后续镜头 keyframe/thumb 文件按 idx 顺移；
3. 新镜头（split_sec -> end_sec）按**锚点口径**截取原生长边关键帧（满血，不缩放）与 160p 缩略图
   （锚点缺省 = 入点，与批量拆镜同源；`INSP_KEYFRAME_ANCHOR=mid` 可切回历史中点口径）；
4. 保证即使无原片文件（测试环境），也优雅降级不崩溃；
5. 支持相邻镜头物理合并（merge_next），删除后续图片并向前顺移（shift down）。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from . import config, db
from . import keyframes as KF

logger = logging.getLogger(__name__)

#: 关键帧长边：0 = 原生（与 scene_worker / reextract_keyframes 同源，见 panel/keyframes.py）。
#: 每次切镜现读，避免长跑进程吃 import 时的旧快照。
KEYFRAME_LONG_SIDE = KF.configured_long_side()
THUMB_LONG_SIDE = KF.THUMB_LONG_SIDE


def extract_single_keyframe(
    src_video: str | Path,
    target_kf: str | Path,
    target_thumb: str | Path,
    time_sec: float,
) -> bool:
    """用 ffmpeg 截取指定时间点的原生长边关键帧与 160p 缩略图。"""
    src = Path(src_video)
    if not src.is_file():
        return False

    kf = Path(target_kf)
    th = Path(target_thumb)
    kf.parent.mkdir(parents=True, exist_ok=True)
    th.parent.mkdir(parents=True, exist_ok=True)

    kscale = KF.scale_filter()
    tscale = KF.thumb_filter()
    fc = f"[0:v]split=2[a][b];[a]{kscale}[k];[b]{tscale}[t]"

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, float(time_sec)):.3f}",
        "-i", str(src),
        "-filter_complex", fc,
        "-map", "[k]", "-frames:v", "1", "-q:v", "4", "-y", str(kf),
        "-map", "[t]", "-frames:v", "1", "-q:v", "5", "-y", str(th),
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return p.returncode == 0 and kf.is_file() and kf.stat().st_size > 0
    except Exception as exc:  # noqa: BLE001
        logger.warning("ffmpeg extract single keyframe failed: %s", exc)
        return False


def shift_image_files(root: Path, asset_id: int, split_idx: int) -> int:
    """当在 split_idx 处插入新镜头时，将 >= split_idx 的现有图片文件名倒序 +1。"""
    adir = root / str(asset_id)
    if not adir.is_dir():
        return 0

    items: list[tuple[int, Path]] = []
    for f in adir.glob("*.jpg"):
        if f.stem.isdigit():
            idx = int(f.stem)
            if idx >= split_idx:
                items.append((idx, f))

    # 倒序移动
    items.sort(key=lambda x: x[0], reverse=True)
    moved = 0
    for idx, f in items:
        target = adir / f"{idx + 1}.jpg"
        try:
            f.rename(target)
            moved += 1
        except OSError as e:
            logger.warning("Failed to shift image %s -> %s: %s", f, target, e)
    return moved


def shift_image_files_down(root: Path, asset_id: int, removed_idx: int) -> int:
    """当在 removed_idx 处删除镜头时，将 > removed_idx 的现有图片文件名升序 -1。"""
    adir = root / str(asset_id)
    if not adir.is_dir():
        return 0

    items: list[tuple[int, Path]] = []
    for f in adir.glob("*.jpg"):
        if f.stem.isdigit():
            idx = int(f.stem)
            if idx > removed_idx:
                items.append((idx, f))

    # 升序移动：小的先移，避免覆盖目标
    items.sort(key=lambda x: x[0], reverse=False)
    moved = 0
    for idx, f in items:
        target = adir / f"{idx - 1}.jpg"
        try:
            f.rename(target)
            moved += 1
        except OSError as e:
            logger.warning("Failed to shift image down %s -> %s: %s", f, target, e)
    return moved


def execute_split_cut(shot_id: int, split_sec: float, anchor: str | None = None) -> dict[str, Any]:
    """执行切刀完整流程：数据库事务 + 物理文件顺移 + 原生长边关键帧抽取。

    `anchor` 缺省走 `config.keyframe_anchor()`（in|mid，缺省 in）：切出来的新镜头
    与批量拆镜用同一套锚点口径，否则「切的这一刀」和「重跑全库」出两种帧。
    """
    res = db.split_shot(shot_id, split_sec)
    if not res:
        raise ValueError(f"Shot id={shot_id} 不存在")

    asset_id = res["asset_id"]
    new_shot = res["new_shot"]
    orig_shot = res["shot"]
    new_idx = int(new_shot["idx"])

    # 1. 顺移文件（>= new_idx 的文件整体 +1）
    shift_image_files(config.KEYFRAME_ROOT, asset_id, new_idx)
    shift_image_files(config.THUMB_ROOT, asset_id, new_idx)

    # 2. 计算新镜头取帧时刻（锚点与批量拆镜同源：缺省入点 = start_sec）
    #    卡 t_d701d644：**关键帧守入点不动**，只有缩略图允许向后探（防封面变黑）。
    start = float(new_shot["start_sec"])
    end = float(new_shot["end_sec"])
    raw_path = db.get_asset_raw_path(asset_id)
    anchor_sec = KF.anchor_time(
        start, end, config.validate_keyframe_anchor(anchor or config.keyframe_anchor()))

    target_kf = config.KEYFRAME_ROOT / str(asset_id) / f"{new_idx}.jpg"
    target_th = config.THUMB_ROOT / str(asset_id) / f"{new_idx}.jpg"

    extracted = False
    if raw_path and Path(raw_path).is_file():
        extracted = extract_single_keyframe(raw_path, target_kf, target_th, anchor_sec)
        if extracted and target_th.is_file():
            # 缩略图防黑探测：入点不合格就往后探（可越过本镜镜尾，上限 N 秒）。
            # 合格线 = 0.6 × 该素材全片中位 YAVG（卡 t_6559316d，自适应）；
            # 关键帧不动，仍守入点。
            baseline, baseline_src = KF.cached_median_luma(raw_path)
            choice = KF.ensure_visible_thumb(raw_path, target_th, anchor_sec,
                                             baseline_luma=baseline, fallback_best=True)
            if choice.reason in ("shifted", "no_visible"):
                logger.info("cut shot=%s 缩略图 %s：入点 %.3fs → %.3fs "
                            "(range %s→%s, yavg %s, 中位 %s/%s, 门槛 %s)",
                            new_shot["shot_id"], choice.reason, choice.anchor_time,
                            choice.time, choice.entry_range, choice.written_range,
                            choice.written_yavg, choice.baseline_yavg, baseline_src,
                            choice.min_yavg)

    # 3. 回填新镜头的 keyframe_path / thumb_path
    kf_str = str(target_kf) if target_kf.is_file() else None
    th_str = str(target_th) if target_th.is_file() else None

    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE shots
               SET keyframe_path = %(kf)s,
                   thumb_path = %(th)s
             WHERE shot_id = %(sid)s
            RETURNING shot_id, asset_id, idx, start_sec, end_sec, dur_sec,
                      keyframe_path, thumb_path, schema_version
            """,
            {"kf": kf_str, "th": th_str, "sid": int(new_shot["shot_id"])},
        )
        row = cur.fetchone()
        conn.commit()
        if row:
            res["new_shot"] = dict(row)

    res["keyframe_extracted"] = extracted
    res["target_keyframe"] = str(target_kf)
    return res


def execute_merge_next(shot_id: int) -> dict[str, Any]:
    """执行相邻镜头物理合并：数据库扩展时码 + 记录历史 + 物理文件清理与向前顺移。"""
    res = db.merge_next_shot(shot_id)
    if not res:
        raise ValueError(f"Shot id={shot_id} 不存在")

    asset_id = int(res["asset_id"])
    merged_idx = int(res["merged_idx"])

    # 1. 物理删除被合并掉的 next_shot 对应的 keyframe / thumb
    for root in (config.KEYFRAME_ROOT, config.THUMB_ROOT):
        target_img = root / str(asset_id) / f"{merged_idx}.jpg"
        if target_img.is_file():
            try:
                target_img.unlink()
            except OSError as exc:
                logger.warning("Failed to delete merged image %s: %s", target_img, exc)

    # 2. 顺移后续图片文件（> merged_idx 的图片文件名升序 -1）
    shift_image_files_down(config.KEYFRAME_ROOT, asset_id, merged_idx)
    shift_image_files_down(config.THUMB_ROOT, asset_id, merged_idx)

    return res
