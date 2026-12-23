#!/usr/bin/env python3
"""
motion.py — 用 ffmpeg 实测画面运动量（切点 / 逐帧差分曲线 / 区间中位数 / 分档）

移植自 reelbench-skills（Apache-2.0）
  上游：https://github.com/eternityspring/reelbench-skills
  文件：skills/video-shots/scripts/video-shots.mjs 的 probe / detectCuts /
        motionTrack / medianMotion
  commit：0d2743ade386195caeb6d156da2810cdf6e35a03
  上游版权：见同目录 LICENSE / NOTICE
本地改动：
  1. 按采样点的 pts_time 取值（上游按 ceil(t*hz) 取下标，fps 滤镜让第 0 个采样点
     落在 1/hz 秒，索引与时间差半拍）。
  2. 阈值改为读 config/motion_thresholds.json（本地标定），不再用上游的 1.5 / 12。
  3. 新增 unverified 档：短于 min_shot_seconds 的镜头采样点太少、中位数不稳。
  4. 新增 probe() 的 fps/宽高/aspect 字段（上游有，本仓原来只有 ingest 里一份）。

红线：这里的每一个数都是 ffmpeg 算出来的。**不要把运动量交给模型**，
也不要在没有实测的情况下给 motion_band 填值。
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
THRESHOLDS_PATH = ROOT / "config" / "motion_thresholds.json"

# 分档（数据库 shots.motion_band 的 CHECK 与这里必须一致）
BAND_STILL = "still"
BAND_SUBTLE = "subtle"
BAND_STRONG = "strong"
BAND_UNVERIFIED = "unverified"
BANDS = (BAND_STILL, BAND_SUBTLE, BAND_STRONG, BAND_UNVERIFIED)

_YAVG = re.compile(r"lavfi\.signalstats\.YAVG=([0-9.]+)")
_PTS = re.compile(r"pts_time:([0-9.]+)")


class MotionError(RuntimeError):
    pass


# ---------------------------------------------------------------- ffprobe
def probe(path: str | Path) -> dict:
    """ffprobe：时长 / 帧率 / 分辨率 / 编码 / 有没有声音。"""
    out = _run("ffprobe", [
        "-v", "error", "-print_format", "json",
        "-show_entries", "format=duration",
        "-show_entries", "stream=codec_type,codec_name,width,height,r_frame_rate",
        str(path),
    ])
    j = json.loads(out)
    streams = j.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v is None:
        raise MotionError(f"{path} 里没有视频流")
    num, den = _ratio(v.get("r_frame_rate"))
    return {
        "duration_sec": round(float((j.get("format") or {}).get("duration") or 0), 3),
        "fps": round(num / den, 4) if den else 0.0,
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "codec": v.get("codec_name") or "",
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
    }


def _ratio(text: str | None) -> tuple[float, float]:
    try:
        f = Fraction(str(text))
        return float(f.numerator), float(f.denominator)
    except (ValueError, ZeroDivisionError):
        return 0.0, 0.0


# ---------------------------------------------------------------- 切点
def detect_cuts(path: str | Path, threshold: float = 0.3) -> list[float]:
    """ffmpeg 场景检测：返回切点时刻（秒）。这是镜头边界的**唯一**来源。

    注意：本仓入库管线用 PySceneDetect（content-aware，对运动更稳），
    这个函数留给「没有 PySceneDetect 的场合」做交叉校验。
    """
    out = _run("ffmpeg", [
        "-v", "error", "-i", str(path), "-an",
        "-vf", f"scale=320:-2,select='gt(scene,{threshold})',metadata=print:file=-",
        "-f", "null", "-",
    ])
    cuts = []
    for line in out.splitlines():
        m = _PTS.search(line)
        if m:
            cuts.append(round(float(m.group(1)), 2))
    return cuts


# ---------------------------------------------------------------- 运动曲线
@dataclass(frozen=True)
class MotionTrack:
    """逐帧差分曲线：每秒 hz 个采样点，值越大画面变化越剧烈（0..~100）。"""

    hz: float
    times: tuple[float, ...]
    values: tuple[float, ...]

    def __len__(self) -> int:
        return len(self.values)

    def to_dict(self) -> dict:
        return {"hz": self.hz, "times": list(self.times), "values": list(self.values)}


def motion_track(path: str | Path, hz: float = 5.0) -> MotionTrack:
    """跑一遍整片，得到运动曲线。一次 pass，不按镜头逐段跑。"""
    out = _run("ffmpeg", [
        "-v", "error", "-i", str(path), "-an",
        "-vf", (f"fps={hz},scale=64:36,tblend=all_mode=difference,"
                "signalstats,metadata=print:file=-:key=lavfi.signalstats.YAVG"),
        "-f", "null", "-",
    ])
    times: list[float] = []
    values: list[float] = []
    pending_t: float | None = None
    for line in out.splitlines():
        m = _PTS.search(line)
        if m:
            pending_t = float(m.group(1))
            continue
        m = _YAVG.search(line)
        if m and pending_t is not None:
            times.append(round(pending_t, 4))
            values.append(round(float(m.group(1)), 4))
            pending_t = None
    if not values:
        raise MotionError(f"{path} 没解析出运动曲线（ffmpeg 输出为空）")
    return MotionTrack(hz=float(hz), times=tuple(times), values=tuple(values))


def median_motion(track: MotionTrack | None, start: float, end: float) -> float | None:
    """一段区间的运动中位数。**两端各切掉一小段**——切点那一帧的差分必然爆表，
    不剔掉的话每个镜头看起来都在动。剔除宽度按镜长自适应（0.1–0.4s），
    短镜也能拿到值（但短镜不给档，见 band_of）。
    """
    if track is None or not len(track):
        return None
    span = float(end) - float(start)
    if not span > 0:
        return None
    edge = min(0.4, max(0.1, span * 0.15))
    lo, hi = float(start) + edge, float(end) - edge
    if hi <= lo:  # 极短镜头：退化为整个区间
        lo, hi = float(start), float(end)
    slice_ = [v for t, v in zip(track.times, track.values) if lo <= t <= hi]
    if not slice_:
        # 时间窗内没有采样点（极短镜头），取时间上最近的一个采样点
        nearest = min(range(len(track.times)),
                      key=lambda i: abs(track.times[i] - (float(start) + span / 2)))
        return round(track.values[nearest], 2)
    return round(_median(slice_), 2)


def _median(xs: list[float]) -> float:
    s = sorted(xs)
    n = len(s)
    mid = n >> 1
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2.0


# ---------------------------------------------------------------- 阈值 / 分档
def load_thresholds(path: str | Path | None = None) -> dict:
    """读本地标定的阈值。

    上游用的是 1.5 / 12，但阈值与采样率强耦合（同一支片 hz=10 与 hz=5 的中位数
    比值 0.40–0.56），照抄别人的标尺等于没标定。所以这里**必须**有本仓自己的
    config/motion_thresholds.json（由 scripts/calibrate_motion.py 生成）。
    """
    p = Path(path) if path else THRESHOLDS_PATH
    if not p.exists():
        raise MotionError(
            f"缺阈值标定文件 {p}。先跑 scripts/calibrate_motion.py 在真实语料上标定；"
            "不要照抄上游的 1.5 / 12（阈值与 trackHz 强耦合）"
        )
    cfg = json.loads(p.read_text(encoding="utf-8"))
    for key in ("hz", "still_max", "strong_min", "min_shot_seconds"):
        if key not in cfg:
            raise MotionError(f"{p} 缺字段 {key}")
    if not cfg["still_max"] < cfg["strong_min"]:
        raise MotionError(f"{p}: still_max({cfg['still_max']}) 必须小于 strong_min({cfg['strong_min']})")
    return cfg


def band_of(value: float | None, duration: float, thresholds: dict) -> str:
    """实测运动量 + 镜长 → 分档。

    短于 min_shot_seconds 的镜头给 unverified：采样点太少，中位数不稳
    （实测同一镜 hz=10 得 15.15、hz=5 得 1.5），这种镜头既不许被当成
    static，也不参与运镜门。
    """
    if value is None:
        return BAND_UNVERIFIED
    if duration is None or float(duration) < float(thresholds["min_shot_seconds"]):
        return BAND_UNVERIFIED
    if value < float(thresholds["still_max"]):
        return BAND_STILL
    if value >= float(thresholds["strong_min"]):
        return BAND_STRONG
    return BAND_SUBTLE


def _run(bin_name: str, args: list[str]) -> str:
    try:
        p = subprocess.run([bin_name, *args], capture_output=True, text=True,
                           timeout=3600, errors="replace")
    except FileNotFoundError as exc:
        raise MotionError(f"找不到 {bin_name}（需要系统 ffmpeg/ffprobe）") from exc
    if p.returncode != 0:
        tail = "\n".join((p.stderr or "").strip().splitlines()[-4:])
        raise MotionError(f"{bin_name} 失败 rc={p.returncode}: {tail}")
    return p.stdout or ""


__all__ = [
    "MotionTrack", "MotionError", "probe", "detect_cuts", "motion_track",
    "median_motion", "load_thresholds", "band_of", "BANDS",
    "BAND_STILL", "BAND_SUBTLE", "BAND_STRONG", "BAND_UNVERIFIED",
]
