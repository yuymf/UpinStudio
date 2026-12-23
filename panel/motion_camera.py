"""motion_camera.py — 用本地光流做运镜几何分类（推/拉/摇/移/升降/固定）。

为什么不用 VLM：ShotBench 实测 24 个主流视觉模型判运镜平均准确率 <40%
（Qwen2.5-VL-7B 仅 30.2%，GPT-4o 48.3%）。运镜本质是**帧间的几何变换**，
本来就是测量问题不是语义问题——交给光流做，既准又省掉每个镜头 ~15% 的输出 token。

做法：稀疏 LK 光流 + 全局仿射拟合。
  1. 在镜头区间内等距取 K 帧；
  2. 相邻两帧用 goodFeaturesToTrack + calcOpticalFlowPyrLK 得到点对应；
  3. estimateAffinePartial2D 拟合全局相似变换（只含 缩放/旋转/平移，正好对应
     推拉、摇、移升降这几类），分解出 scale / rotation / tx / ty；
  4. 按「每秒变化率」归一到画面宽高的比例上，再用阈值分类。

为什么用稀疏 LK 而不是稠密 DIS：稠密光流在运动主体占比大（人走过镜头）时会把
主体运动混进全局估计，稀疏 LK + RANSAC 仿射拟合能把主体当外点剔掉，测出来的是
「摄影机怎么动的」而不是「画面里谁在动」。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict

import cv2
import numpy as np

# 分类阈值：单位是「每秒变化量占画面尺寸的比例」
# 依据：手持轻微抖动约 0.02/s，刻意推拉摇移一般 ≥0.06/s，取 0.04 作分界。
DEFAULT_THRESHOLDS = {
    "zoom_per_s": 0.040,     # |log 尺度变化| 每秒
    "pan_per_s": 0.055,      # 横向位移占画面宽 每秒
    "tilt_per_s": 0.055,     # 纵向位移占画面高 每秒
    "min_tracked": 12,       # 有效跟踪点少于这个数就当测不准
    "min_consistency": 0.60,  # 主方向的帧对同号占比下限（低于它算抖动，不算运镜）
}

CAMERA_LABELS = ("固定", "推", "拉", "摇", "移", "升降")


@dataclass
class CameraResult:
    camera: str
    confidence: float
    scale_per_s: float
    tx_per_s: float
    ty_per_s: float
    rot_per_s: float
    tracked_median: float
    pairs: int
    reason: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def _sample_times(start: float, end: float, k: int) -> list[float]:
    span = max(0.0, end - start)
    if span <= 0:
        return [start]
    # 落在区间内部取样，避开转场那一两帧
    margin = min(0.08 * span, 0.25)
    lo, hi = start + margin, end - margin
    if hi <= lo:
        lo, hi = start, end
    return [lo + (hi - lo) * i / (k - 1) for i in range(k)] if k > 1 else [lo]


def _grab(cap: cv2.VideoCapture, t: float):
    cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, t) * 1000.0)
    ok, frame = cap.read()
    if not ok or frame is None:
        return None
    return frame


def _pair_transform(prev, cur) -> tuple[float, float, float, float, int] | None:
    """返回 (scale, tx, ty, rot_rad, tracked) —— 都是「两帧之间」的累计量。"""
    g_prev = cv2.cvtColor(prev, cv2.COLOR_BGR2GRAY)
    g_cur = cv2.cvtColor(cur, cv2.COLOR_BGR2GRAY)
    pts = cv2.goodFeaturesToTrack(g_prev, maxCorners=400, qualityLevel=0.01,
                                  minDistance=8, blockSize=7)
    if pts is None or len(pts) < 6:
        return None
    nxt, st, _err = cv2.calcOpticalFlowPyrLK(g_prev, g_cur, pts, None)
    if nxt is None or st is None:
        return None
    ok = st.reshape(-1) == 1
    p0 = pts.reshape(-1, 2)[ok]
    p1 = nxt.reshape(-1, 2)[ok]
    if len(p0) < 6:
        return None
    m, _inliers = cv2.estimateAffinePartial2D(p0, p1, method=cv2.RANSAC,
                                              ransacReprojThreshold=3.0)
    if m is None:
        return None
    a, b = float(m[0, 0]), float(m[0, 1])
    scale = math.hypot(a, b)
    rot = math.atan2(b, a)
    return scale, float(m[0, 2]), float(m[1, 2]), rot, len(p0)


def classify_camera(video_path: str, start: float, end: float, *,
                    k: int = 9, thresholds: dict | None = None) -> CameraResult:
    """对 [start, end] 这一镜做运镜分类。视频打不开/帧太少 → 固定 + 低置信。"""
    th = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return CameraResult("固定", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, "video_unopenable")

    try:
        times = _sample_times(start, end, k)
        frames = []
        for t in times:
            f = _grab(cap, t)
            if f is not None:
                frames.append((t, f))
        if len(frames) < 3:
            return CameraResult("固定", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, "too_few_frames")

        h, w = frames[0][1].shape[:2]
        scales, txs, tys, rots, tracked, dts = [], [], [], [], [], []
        for (t0, f0), (t1, f1) in zip(frames, frames[1:]):
            dt = max(1e-3, t1 - t0)
            r = _pair_transform(f0, f1)
            if r is None:
                continue
            sc, tx, ty, rot, n = r
            scales.append(math.log(max(sc, 1e-6)) / dt)
            txs.append(tx / w / dt)
            tys.append(ty / h / dt)
            rots.append(rot / dt)
            tracked.append(n)
            dts.append(dt)
        if not scales:
            return CameraResult("固定", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, "no_trackable_pairs")

        scale_per_s = float(np.median(scales))
        tx_per_s = float(np.median(txs))
        ty_per_s = float(np.median(tys))
        rot_per_s = float(np.median(rots))
        tracked_med = float(np.median(tracked))

        if tracked_med < th["min_tracked"]:
            return CameraResult("固定", 0.2, scale_per_s, tx_per_s, ty_per_s,
                                rot_per_s, tracked_med, len(scales), "few_features")

        # 一致性闸门：真运镜是**单调**的（推就一直推），噪声/抖动是来回摆的。
        # 实测教训（真实素材 6 镜目检）：不加这道闸，0.9~1.3s 的短镜会被噪声顶过阈值，
        # 2/6 判成「摇/升降」而实际是固定镜。所以要求主方向至少 60% 的帧对同号。
        def _consistency(vals: list[float], want: float) -> float:
            if not vals:
                return 0.0
            s = 1.0 if want >= 0 else -1.0
            return sum(1 for v in vals if v * s > 0) / len(vals)

        cand_dir = {
            "推": (scales, +1), "拉": (scales, -1),
            "摇": (txs, +1 if tx_per_s >= 0 else -1),
            "升降": (tys, +1 if ty_per_s >= 0 else -1),
        }
        consistency = {k: _consistency(v, d) for k, (v, d) in cand_dir.items()}

        # 比谁「超阈值最多」：用 各分量/阈值 的比值来定主运动，避免量纲打架
        cand = {
            "推": scale_per_s / th["zoom_per_s"],
            "拉": -scale_per_s / th["zoom_per_s"],
            "摇": abs(tx_per_s) / th["pan_per_s"],
            "升降": abs(ty_per_s) / th["tilt_per_s"],
        }
        label = max(cand, key=cand.get)
        score = cand[label]
        if score >= 1.0 and consistency.get(label, 0.0) < th["min_consistency"]:
            # 过阈值但方向来回摆 → 是抖动/噪声，不是运镜
            return CameraResult("固定", round(0.4 + 0.2 * (1 - score / 2), 3),
                                round(scale_per_s, 5), round(tx_per_s, 5),
                                round(ty_per_s, 5), round(rot_per_s, 5),
                                tracked_med, len(scales),
                                f"inconsistent:{label}:{consistency.get(label, 0):.2f}")
        if score < 1.0:
            label = "固定"
            # 固定时置信度随「最接近阈值的那一项」递减
            conf = float(max(0.0, min(1.0, 1.0 - max(cand.values()))))
        else:
            # 置信度 = 超出阈值的程度，且与次大项拉开差距才给高分
            others = sorted((v for kk, v in cand.items() if kk != label), reverse=True)
            margin = score - (others[0] if others else 0.0)
            conf = float(max(0.0, min(1.0, 0.45 + 0.35 * min(score - 1.0, 1.0)
                                 + 0.2 * max(0.0, min(margin, 1.0)))))
        # 摇/移 再分一次：纯横向大位移 + 无缩放 → 摇；带缩放/斜向 → 移
        if label == "摇" and abs(ty_per_s) / th["tilt_per_s"] > 0.8:
            label = "移"
        return CameraResult(label, round(conf, 3), round(scale_per_s, 5),
                            round(tx_per_s, 5), round(ty_per_s, 5),
                            round(rot_per_s, 5), tracked_med, len(scales))
    finally:
        cap.release()
