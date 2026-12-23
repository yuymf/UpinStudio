#!/usr/bin/env python3
"""
media_fingerprint.py — 内容感知指纹：判定「同一支片的不同画质副本」

为什么需要：sha256 只能挡住同一份字节；同一支片的 1080p/480p 副本字节完全不同，
但内容是同一支片。入库时若不识别，会重复拆镜、重复打标、污染对标检索与指纹统计。

指纹构成（全部只读、不写任何数据目录）：
  1. dHash（difference hash, 64 bit）：在片长 3%/15%/30%/50%/70%/85%/97% 七处各取一帧，
     灰度缩放 9x8 后比较相邻像素亮度。**对分辨率缩放稳健**（1080p 与 480p 同帧
     实测 Hamming 0~3/64），且比 aHash 更抗亮度整体偏移。
  2. 音频 RMS 包络：前 90s 解码成 8kHz 单声道，每秒一个 RMS 值。
     ⚠️ 仅作诊断信号，**不作为判定门禁** —— 实测纯音（440/880/1760Hz）包络完全相同，
     它无法区分不同音轨；不同内容靠 dHash 已能拉开（实测 40/64 vs 同源 0~3/64）。

判定规则（全部满足才算同源）：
  * |duration_a - duration_b| <= 0.1s
  * 有效样本 >= 3 个（抽帧失败太多则放弃判定，宁可漏判不误判）
  * 逐帧 Hamming <= 10 的样本占比 >= 80%
  * 平均 Hamming <= 8
标定证据见 tests/test_p0.py 的 TestContentDedupe（正样本 0~3，负样本 ~40）。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

FP_VERSION = 1

SAMPLE_POSITIONS = (0.03, 0.15, 0.30, 0.50, 0.70, 0.85, 0.97)
DHASH_W, DHASH_H = 9, 8
MIN_VALID_SAMPLES = 3

DURATION_TOLERANCE_SEC = 0.1
HASH_MAX_PER_SAMPLE = 10      # 单帧允许的最大 Hamming（64 bit 中）
HASH_MEAN_MAX = 8.0           # 平均 Hamming 上限
HASH_MATCH_MIN_RATIO = 0.80   # 达标样本占比下限

AUDIO_ENV_SECONDS = 90
AUDIO_SR = 8000


# --------------------------------------------------------------------------- 抽帧
def _opencv_available() -> bool:
    """cv2 + numpy 是否真的装得上（Lite 依赖集没有它们，见卡 t_bf04dc18）。

    判定一次就缓存：build() 每支片调一次，不该每帧都试 import。
    """
    global _OPENCV_OK
    if _OPENCV_OK is None:
        try:
            import cv2   # noqa: F401
            import numpy  # noqa: F401
            _OPENCV_OK = True
        except ImportError:
            _OPENCV_OK = False
    return _OPENCV_OK


_OPENCV_OK: bool | None = None


def _frame_gray(path: Path, t: float):
    """取 t 秒处一帧，返回灰度 ndarray；失败返回 None。"""
    import cv2
    import numpy as np

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
           "-ss", f"{max(0.0, t):.3f}", "-i", str(path),
           "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=120)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if p.returncode != 0 or not p.stdout:
        return None
    return cv2.imdecode(np.frombuffer(p.stdout, np.uint8), cv2.IMREAD_GRAYSCALE)


def dhash(gray) -> int:
    """9x8 灰度 → 64 bit difference hash（左邻比右邻）。"""
    import cv2

    small = cv2.resize(gray, (DHASH_W, DHASH_H), interpolation=cv2.INTER_AREA)
    v = 0
    for bit in (small[:, 1:] > small[:, :-1]).flatten():
        v = (v << 1) | int(bit)
    return v


def audio_envelope(path: Path, seconds: int = AUDIO_ENV_SECONDS, sr: int = AUDIO_SR) -> list[float] | None:
    """前 seconds 秒的每秒 RMS（归一化到 0..1）。无声/无音轨返回 None。

    缺 numpy（Lite 依赖集）同样返回 None —— 与 build() 的降级语义一致：
    内容级判定不可用就是不可用，不抛穿到入库主链路。
    """
    try:
        import numpy as np
    except ImportError:
        return None

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path),
           "-t", str(seconds), "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=300)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if p.returncode != 0 or not p.stdout:
        return None
    x = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    n = len(x) // sr
    if n == 0:
        return None
    env = np.array([float(np.sqrt((x[i * sr:(i + 1) * sr] ** 2).mean())) for i in range(n)])
    peak = float(env.max()) or 1.0
    return [round(float(v) / peak, 4) for v in env]


# --------------------------------------------------------------------------- 构建
def build(path: Path, duration_sec: float) -> dict | None:
    """构建内容指纹。抽帧成功样本不足 MIN_VALID_SAMPLES 时返回 None（放弃判定）。

    **Lite（无 cv2/numpy）同样返回 None** —— 语义统一为「内容级去重不可用」：
    字节级 sha256 去重照常，content_fp 列如实留 NULL，绝不拿假指纹凑判定。
    """
    if not _opencv_available():
        return None
    hashes: list[str | None] = []
    d = float(duration_sec or 0)
    if d <= 0:
        return None
    for pos in SAMPLE_POSITIONS:
        t = min(max(0.0, d * pos), max(0.0, d - 0.05))
        gray = _frame_gray(path, t)
        hashes.append(None if gray is None else format(dhash(gray), "016x"))

    valid = sum(1 for h in hashes if h)
    if valid < MIN_VALID_SAMPLES:
        return None

    return {
        "v": FP_VERSION,
        "duration_sec": round(d, 3),
        "dhash": hashes,
        "audio_env": audio_envelope(path),
    }


# --------------------------------------------------------------------------- 比对
def _hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def compare(fp_a: dict | None, fp_b: dict | None,
            dur_a: float | None = None, dur_b: float | None = None) -> dict:
    """返回比对明细（always 带 same_source 布尔）。缺指纹 → same_source=False。"""
    detail = {
        "same_source": False,
        "duration_delta": None,
        "valid_samples": 0,
        "hamming": [],
        "hamming_mean": None,
        "hamming_max": None,
        "match_ratio": None,
        "audio_mae": None,
        "reason": None,
    }
    if not fp_a or not fp_b:
        detail["reason"] = "missing_fingerprint"
        return detail

    da = dur_a if dur_a is not None else fp_a.get("duration_sec")
    db = dur_b if dur_b is not None else fp_b.get("duration_sec")
    if da is None or db is None:
        detail["reason"] = "missing_duration"
        return detail
    delta = abs(float(da) - float(db))
    detail["duration_delta"] = round(delta, 3)
    if delta > DURATION_TOLERANCE_SEC:
        detail["reason"] = f"duration_delta {delta:.3f}s > {DURATION_TOLERANCE_SEC}s"
        return detail

    pairs = [(x, y) for x, y in zip(fp_a.get("dhash") or [], fp_b.get("dhash") or []) if x and y]
    detail["valid_samples"] = len(pairs)
    if len(pairs) < MIN_VALID_SAMPLES:
        detail["reason"] = f"valid_samples {len(pairs)} < {MIN_VALID_SAMPLES}"
        return detail

    hs = [_hamming(x, y) for x, y in pairs]
    detail["hamming"] = hs
    detail["hamming_mean"] = round(sum(hs) / len(hs), 2)
    detail["hamming_max"] = max(hs)
    ratio = sum(1 for h in hs if h <= HASH_MAX_PER_SAMPLE) / len(hs)
    detail["match_ratio"] = round(ratio, 3)

    ea, eb = fp_a.get("audio_env"), fp_b.get("audio_env")
    if ea and eb:
        n = min(len(ea), len(eb))
        detail["audio_mae"] = round(sum(abs(ea[i] - eb[i]) for i in range(n)) / n, 4)

    if ratio < HASH_MATCH_MIN_RATIO:
        detail["reason"] = f"match_ratio {ratio:.2f} < {HASH_MATCH_MIN_RATIO}"
        return detail
    if detail["hamming_mean"] > HASH_MEAN_MAX:
        detail["reason"] = f"hamming_mean {detail['hamming_mean']} > {HASH_MEAN_MAX}"
        return detail

    detail["same_source"] = True
    return detail


def dumps(fp: dict | None) -> str | None:
    return None if fp is None else json.dumps(fp, ensure_ascii=False, separators=(",", ":"))


def loads(raw) -> dict | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None
