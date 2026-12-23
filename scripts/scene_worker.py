#!/usr/bin/env python3
"""
scene_worker.py — 拆镜 worker：PySceneDetect detect-adaptive → OTIO → shots 表 + 关键帧 + 节奏指纹

对每个 quality_status='accepted' 的 asset：
  1. scenedetect -i <片> detect-adaptive save-otio list-scenes -s stats.csv
     （detect-adaptive = 两遍法，对镜头运动更稳；直出 OTIO Timeline.1）
  2. 解析 OTIO 的 clip.source_range → (start_sec, end_sec)
  3. 从 stats.csv 的 content_val 取切点帧的值 → confidence = min(1, content_val/100)
     （注：这是 detector 的切点强度，不是概率；P1 换 TransNetV2 才有真概率）
  4. 每镜抽中帧：<KEYFRAME_ROOT>/<asset_id>/<idx>.jpg（原生长边，满血）
                <THUMB_ROOT>/<asset_id>/<idx>.jpg（长边 160）
                （默认 /mnt/data/upinstudio/{keyframes,thumbs}，env INSP_DATA_ROOT 整棵挪走）
  5. rhythm_fingerprint.py 出指纹 → <FINGERPRINT_ROOT>/<asset_id>.json（默认 /mnt/data/upinstudio/fingerprints）

幂等：同一 asset 重跑会先删旧 shots 再整批写入，shot 边界以本次 detector 结果为准。

检测器（卡 t_91dd2e21 / t_47b42a37）：
  * `adaptive`（缺省，零变化）—— PySceneDetect `detect-adaptive`，两遍法；
  * `transnet`（opt-in）—— TransNetV2 ONNX 自推理，走 100 帧滑窗 + logit 阈值，
    只读 `534`(one_hot) = 硬切；专治照片轮播（adaptive 在这类片上切不开）；
  * `transnet_grad`（opt-in）—— 同一模型**多读 `535`**(many_hot)：534 的单帧尖峰是硬切，
    535 的连续高值段是渐变转场（区间起止即转场宽度，落进 `tags.transition`）。
    实测 2s 叠化 534 完全漏检、535 有 9 帧响应。
  三种边界都写进 `shots.detector`，库里能区分谁算的；跨检测器重拆不继承旧标签。

用法：
  .venv/bin/python scripts/scene_worker.py --asset-id 1
  .venv/bin/python scripts/scene_worker.py --all
  .venv/bin/python scripts/scene_worker.py --all --skip-keyframes --json
  .venv/bin/python scripts/scene_worker.py --asset-id 2106 --detector transnet --dry-run
  .venv/bin/python scripts/scene_worker.py --asset-id 751 --detector transnet_grad --dry-run
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import multiprocessing as mp
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from vendor.reelbench import motion as RBM  # noqa: E402  （运动量必须代码实测，见 vendor/reelbench/NOTICE）
from panel import config  # noqa: E402
from panel import media  # noqa: E402  （原片可能在冷层：统一走 resolve_media 落地）
from panel import keyframes as KF  # noqa: E402  （关键帧尺寸口径唯一真源）

from panel import shot_inherit as SH  # noqa: E402  （重跑拆镜的衍生数据继承，卡 t_34e708f8）
from panel import frame_similarity as FS  # noqa: E402  （继承前的画面闸，卡 t_34e708f8）

ENV_PATH = ROOT / ".env"
VENV_PY = ROOT / ".venv" / "bin" / "python"
SCENEDETECT = ROOT / ".venv" / "bin" / "scenedetect"
RHYTHM = ROOT / "scripts" / "rhythm_fingerprint.py"


class ToolMissing(RuntimeError):
    """Lite 镜像缺系统工具（ffmpeg/ffprobe）时给一句人话，而不是 traceback。

    打包侧（Dockerfile.lite）负责装 ffmpeg；代码侧只保证「缺什么、怎么补」说得清。
    """


def script_python() -> str:
    """子进程解释器：仓内 venv 优先（生产历史行为），否则用当前解释器。

    Lite/Full 容器里没有 `.venv/`（依赖装在系统 site-packages，PYTHONPATH=/app），
    硬编码 VENV_PY 会让节奏指纹这一步 FileNotFoundError。`sys.executable` 在容器里
    就是 `/usr/local/bin/python`，在生产里 venv 存在时仍然走 venv —— 两边都不变。
    """
    return str(VENV_PY) if VENV_PY.exists() else sys.executable


def scenedetect_bin() -> str | None:
    """scenedetect CLI 的真实路径；Lite（无 venv、无 PySceneDetect）返回 None。"""
    if SCENEDETECT.exists():
        return str(SCENEDETECT)
    found = shutil.which("scenedetect")
    return found


def require_tools(*names: str) -> None:
    """系统工具存在性检查：缺了就抛 ToolMissing（人话 + 修复指引），不放任 traceback。"""
    missing = [n for n in names if shutil.which(n) is None]
    if missing:
        raise ToolMissing(
            f"缺系统工具 {'、'.join(missing)}（Lite 镜像需要 ffmpeg/ffprobe；"
            f"docker-compose 部署请确认镜像已装，或宿主机安装后重试）")

WORK_ROOT = config.DATA_ROOT
KEYFRAME_ROOT = WORK_ROOT / "keyframes"
THUMB_ROOT = WORK_ROOT / "thumbs"
FINGERPRINT_ROOT = WORK_ROOT / "fingerprints"
SCRATCH_ROOT = WORK_ROOT / "work"

#: ffmpeg 兜底腿的行内标记（与满血链路的 'adaptive' 区分，库里如实记录谁算的边界）
DETECTOR_FFMPEG = "ffmpeg-scene"
_PTS_RE = re.compile(r"pts_time:([0-9.]+)")
_SCENE_SCORE = re.compile(r"lavfi\.scene_score=([0-9.]+)")

#: 关键帧长边。**0 = 原生长边（满血，不缩放）** —— 用户要拿关键帧做仿色 /
#: 构图参考，任何缩放都是不可逆的信息损失（历史口径是 320 → 1280，两轮都是
#: 「缩得比源片小」，等于把原画的信息丢掉再让 agent 猜）。
#: 口径真源在 `panel/keyframes.py`，切镜（cutter）与存量重抽（reextract_keyframes）
#: 都调同一处，三处不会再分叉。
#: 测试用 INSP_KEYFRAME_LONG_SIDE=<正数> 覆盖，避免往生产目录写大图。
KEYFRAME_LONG_SIDE = KF.configured_long_side()
#: 网格缩略图长边。只给人眼扫的，保持小（省带宽、加载快），**不要**跟着关键帧放大。
THUMB_LONG_SIDE = KF.THUMB_LONG_SIDE
DETECTOR = "adaptive"
#: TransNetV2 分支的 detector 名（写进 `shots.detector`，与 adaptive 区分开）
DETECTOR_TRANSNET = config.SCENE_DETECTOR_TRANSNET
#: 双 head 分支（534 硬切 + 535 渐变），卡 t_47b42a37。单列一个名字而不是改
#: `transnet` 的语义：存量 transnet 结果（2106 的 92 段）与它的缓存键都得原样有效。
DETECTOR_TRANSNET_GRAD = config.SCENE_DETECTOR_TRANSNET_GRAD
#: CLIP 语义通道（卡 t_47b42a37 通道 C）：解「同构图只调色/换主体」的盲区
DETECTOR_CLIP = config.SCENE_DETECTOR_CLIP
TRANSNET_DETECTORS = (DETECTOR_TRANSNET, DETECTOR_TRANSNET_GRAD)

#: TransNetV2 输入几何（模型固定吃 [1,100,27,48,3] float32，**0-255 不归一化**）
TRANS_FRAMES = 100          # 一个窗口 100 帧
TRANS_STRIDE = 50           # 步长 50（重叠 50）
TRANS_SIZE = (48, 27)       # (w, h)
#: 单帧 head 的输出名。ONNX 里两个 head 直接以 id 命名：534 = one_hot（硬切）、
#: 535 = many_hot（渐变转场）。名字是模型自带的，别按「第几个输出」猜。
TRANS_HEAD_ONE_HOT = "534"
TRANS_HEAD_MANY_HOT = "535"


def _settings_detector(asset_id=None) -> str | None:
    """设置页落盘的档位（`panel/detectors.py` 是唯一真源）：全局默认 > 单条覆盖。

    读不到就返回 None（= 用 config 缺省）。**绝不让设置文件/依赖问题把拆镜打崩**：
    配置文件半截、panel 模块 import 失败，都只该退化成出厂默认，而不是让 400 个资产
    的批次集体失败。
    """
    try:
        from panel import detectors as D
        return D.effective_for(asset_id)
    except Exception:                      # noqa: BLE001 - 设置层故障不许拖死拆镜
        return None


def detector_for_asset(asset_id, params: dict) -> str:
    """单条资产的生效档位：CLI/env 显式指定 > 设置页（单条覆盖 > 全局）> 本次缺省。

    为什么不在 main() 里一次定死：设置页支持「单条资产覆盖」，一条重拆要能跟全局不同；
    而 CLI/env 是排障/对照用的强指定，必须压过设置页。
    """
    if params.get("detector_source") in ("cli", "env"):
        return params["detector"]
    chosen = _settings_detector(asset_id)
    if chosen:
        return config.validate_scene_detector(chosen)
    return params["detector"]

# --------------------------------------------------------------------------- 拆镜口径
# 卡 t_d984248b：三处口径（防抖帧数 / 关键帧锚点 / 碎镜下限）都走 config + CLI，
# 不许硬编码 —— 单测要覆盖默认值、显式传参、非法值报错，回退要一条命令能切回。


def resolve_params(min_scene_len=None, anchor=None, min_shot_sec=None,
                   black_probe_sec=None, black_range=None,
                   black_visible_luma=None, cover_median_ratio=None,
                   cover_median_samples=None, detector=None,
                   transnet_threshold=None, transnet_grad_threshold=None,
                   transnet_grad_min_frames=None, clip_sample_interval=None,
                   clip_distance_threshold=None, clip_baseline_mult=None,
                   clip_device=None,
                   omni_device=None, omni_min_free_mib=None, omni_overlap=None,
                   ensemble_gap_mult=None,
                   asset_id=None) -> dict:
    """把 CLI 覆盖项落到「生效参数」上（None = 用 config/env 缺省）。

    非法值一律抛 ValueError（argparse 里也注册了同一套校验器，两层都要拦：
    脚本内调用方走这里，命令行走 argparse，不静默回退）。

    档位优先级（卡 t_47b42a37，与设置页 `panel/detectors.py` 同一份真源）：
    **CLI > env `INSP_SCENE_DETECTOR` > 设置页（全局默认/单条覆盖）> 出厂 adaptive**。
    只有传了 `asset_id` 才会去读设置页 —— 这样单元测试/裸调用不会因为
    「本机存过一个全局档位」而改变缺省语义（缺省永远是 adaptive）。
    """
    if detector is not None:
        det, src = config.validate_scene_detector(detector), "cli"
    else:
        env_raw = (os.environ.get("INSP_SCENE_DETECTOR") or "").strip()
        if env_raw:
            det, src = config.validate_scene_detector(env_raw), "env"
        else:
            chosen = _settings_detector(asset_id) if asset_id is not None else None
            if chosen:
                det, src = config.validate_scene_detector(chosen), "settings"
            else:
                det, src = config.SCENE_DETECTOR_DEFAULT, "default"
    return {
        "min_scene_len": config.validate_min_scene_len(
            config.scene_min_scene_len() if min_scene_len is None else min_scene_len),
        "anchor": config.validate_keyframe_anchor(
            config.keyframe_anchor() if anchor is None else anchor),
        "min_shot_sec": config.validate_min_shot_sec(
            config.min_shot_sec() if min_shot_sec is None else min_shot_sec),
        "black_probe_sec": config.validate_black_probe_sec(
            config.thumb_black_probe_sec()
            if black_probe_sec is None else black_probe_sec),
        "black_range": config.validate_black_range(
            config.thumb_black_range() if black_range is None else black_range),
        "black_visible_luma": config.validate_black_visible_luma(
            config.thumb_black_visible_luma()
            if black_visible_luma is None else black_visible_luma),
        # 卡 t_6559316d：封面合格线 = ratio × 该素材全片中位 YAVG（自适应，不是常数）。
        "cover_median_ratio": config.validate_cover_median_ratio(
            config.thumb_cover_median_ratio()
            if cover_median_ratio is None else cover_median_ratio),
        "cover_median_samples": config.validate_cover_median_samples(
            config.thumb_cover_median_samples()
            if cover_median_samples is None else cover_median_samples),
        # 卡 t_91dd2e21：检测器与 TransNetV2 阈值。缺省 adaptive ⇒ 存量路径一字不变；
        # 阈值只在选 transnet 时才参与缓存/指纹（改 adaptive 的 hash 会让全库断点作废）。
        "detector": det,
        #: 档位从哪来（cli/env/settings/default）—— 排障时一眼看出「为什么跑了这一档」
        "detector_source": src,
        "transnet_threshold": config.validate_transnet_logit_threshold(
            config.transnet_logit_threshold()
            if transnet_threshold is None else transnet_threshold),
        # 卡 t_47b42a37：渐变 head 的两个旋钮（只在 transnet_grad 分支参与指纹）。
        "transnet_grad_threshold": config.validate_transnet_grad_threshold(
            config.transnet_grad_threshold()
            if transnet_grad_threshold is None else transnet_grad_threshold),
        "transnet_grad_min_frames": config.validate_transnet_grad_min_frames(
            config.transnet_grad_min_frames()
            if transnet_grad_min_frames is None else transnet_grad_min_frames),
        # 卡 t_47b42a37 通道 C：CLIP 采样间隔/距离阈值（只在 clip 分支参与指纹）。
        "clip_sample_interval": config.validate_clip_sample_interval(
            config.clip_sample_interval()
            if clip_sample_interval is None else clip_sample_interval),
        "clip_distance_threshold": config.validate_clip_distance_threshold(
            config.clip_distance_threshold()
            if clip_distance_threshold is None else clip_distance_threshold),
        "clip_baseline_mult": config.validate_clip_baseline_mult(
            config.clip_baseline_mult()
            if clip_baseline_mult is None else clip_baseline_mult),
        # 卡 t_31860d38：omni 运行时旋钮（设备/显存门槛/窗口重叠）与 ensemble 投票门槛。
        # 都只在对应分支参与指纹/缓存判据，不影响 adaptive 与已有档位的 hash。
        # `clip_device` 顺手接线：`--clip-device` 这个开关上一版定义了却没往下传
        # （CLI 传 cpu 时子进程仍旧 auto 选卡），这里一并修掉。
        "clip_device": str(clip_device or "auto"),
        "omni_device": config.validate_omni_device(
            config.omni_device() if omni_device is None else omni_device),
        "omni_min_free_mib": config.validate_omni_min_free_mib(
            config.omni_min_free_mib()
            if omni_min_free_mib is None else omni_min_free_mib),
        "omni_overlap": config.validate_omni_overlap(
            config.omni_overlap() if omni_overlap is None else omni_overlap),
        "ensemble_gap_mult": config.validate_ensemble_clip_gap_mult(
            config.ensemble_clip_gap_mult()
            if ensemble_gap_mult is None else ensemble_gap_mult),
    }


def params_hash(params: dict, detector: str | None = None) -> str:
    """口径指纹：参数一变，缓存/断点判据就自动失效（不靠人记得清缓存）。

    `detector` 缺省取 `params["detector"]`（再退模块常量）：检测器必须进指纹 ——
    adaptive 与 transnet 算出的边界完全不同，共用一个 hash 就等于让两条腿互相冒领缓存。
    """
    det = detector or params.get("detector") or DETECTOR
    payload = {
        "min_scene_len": int(params["min_scene_len"]),
        "anchor": params["anchor"],
        "min_shot_sec": round(float(params["min_shot_sec"]), 6),
        # 缩略图防黑探测也算口径：N / 阈值不同 ⇒ 取到的是不同的帧，断点不能复用。
        "black_probe_sec": round(float(params.get("black_probe_sec", 0.0)), 3),
        "black_range": round(float(params.get("black_range", 0.0)), 6),
        "black_visible_luma": round(float(params.get("black_visible_luma", 0.0)), 1),
        # 自适应亮度倍率/采样数也进指纹：0.6 → 0.7 会挑出另一批帧，旧断点不能复用。
        "cover_median_ratio": round(float(params.get("cover_median_ratio", 0.0)), 4),
        "cover_median_samples": int(params.get("cover_median_samples", 0)),
        "detector": det,
        "keyframe_long_side": int(KEYFRAME_LONG_SIDE),
        "thumb_long_side": int(THUMB_LONG_SIDE),
    }
    if det in TRANSNET_DETECTORS:
        # 只在 transnet 分支加这两项：adaptive 的 hash 必须与加分支之前逐位相同，
        # 否则全库 journal 断点与 detect_meta 缓存会在升级瞬间集体失效。
        payload["transnet_threshold"] = round(
            float(params.get("transnet_threshold", config.transnet_logit_threshold())), 6)
        payload["transnet_model"] = config.transnet_model_path()
        if det == DETECTOR_TRANSNET_GRAD:
            # 渐变 head 的旋钮换了就是另一套边界（阈值 0.5→0.35 会改变转场宽度与切点）。
            payload["transnet_grad_threshold"] = round(
                float(params.get("transnet_grad_threshold",
                                 config.transnet_grad_threshold())), 6)
            payload["transnet_grad_min_frames"] = int(
                params.get("transnet_grad_min_frames",
                           config.transnet_grad_min_frames()))
            payload["transnet_grad_heads"] = [TRANS_HEAD_ONE_HOT, TRANS_HEAD_MANY_HOT]
    elif det == DETECTOR_CLIP:
        # CLIP 是独立通道：阈值/采样间隔/权重目录换了就是另一套边界。
        payload["clip_distance_threshold"] = round(
            float(params.get("clip_distance_threshold", config.clip_distance_threshold())), 6)
        payload["clip_sample_interval"] = int(
            params.get("clip_sample_interval", config.clip_sample_interval()))
        payload["clip_baseline_mult"] = round(
            float(params.get("clip_baseline_mult", config.clip_baseline_mult())), 4)
        payload["clip_model"] = config.clip_model_dir()
    elif det == DETECTOR_OMNI:
        # omni：权重与窗口重叠进指纹（设备不进 —— 换卡不该让断点作废，
        # 同一条片 GPU0/GPU1 的差异只在 1-2 帧浮点舍入）。
        payload["omni_model"] = config.omni_model_path()
        payload["omni_overlap"] = int(params.get("omni_overlap", config.omni_overlap()))
    elif det == DETECTOR_ENSEMBLE:
        # ensemble：两条子通道的旋钮 + 投票门槛全都进指纹。门槛改一条就是另一套边界
        # （例如把静态循环判据关掉，873 会从 1 段变回 32 段）。
        payload["ensemble_base"] = config.ENSEMBLE_BASE_CHANNEL
        payload["transnet_threshold"] = round(
            float(params.get("transnet_threshold", config.transnet_logit_threshold())), 6)
        payload["transnet_grad_threshold"] = round(
            float(params.get("transnet_grad_threshold", config.transnet_grad_threshold())), 6)
        payload["transnet_grad_min_frames"] = int(
            params.get("transnet_grad_min_frames", config.transnet_grad_min_frames()))
        payload["clip_distance_threshold"] = round(
            float(params.get("clip_distance_threshold", config.clip_distance_threshold())), 6)
        payload["clip_sample_interval"] = int(
            params.get("clip_sample_interval", config.clip_sample_interval()))
        payload["clip_baseline_mult"] = round(
            float(params.get("clip_baseline_mult", config.clip_baseline_mult())), 4)
        payload["clip_model"] = config.clip_model_dir()
        payload["ensemble_gap_mult"] = round(
            float(params.get("ensemble_gap_mult", config.ensemble_clip_gap_mult())), 4)
        payload["ensemble_static_loop"] = [
            config.ensemble_static_loop_p50(),
            config.ensemble_static_loop_tiny_dist(),
            config.ensemble_static_loop_tiny_frac(),
        ]
        payload["ensemble_gradual_ratio"] = config.ensemble_gradual_ratio()
        payload["ensemble_rule_version"] = int(config.ENSEMBLE_RULE_VERSION)
    else:
        payload["scenedetect"] = scenedetect_version()
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def scenedetect_version() -> str:
    """PySceneDetect 版本（进缓存判据：换版本可能换切点）。探不到 → 'unknown'。"""
    global _SD_VERSION
    if _SD_VERSION is not None:
        return _SD_VERSION
    try:
        from importlib.metadata import version
        _SD_VERSION = version("pyscenedetect")
    except Exception:  # noqa: BLE001 - 版本探不到不该让拆镜失败
        _SD_VERSION = "unknown"
    return _SD_VERSION


_SD_VERSION: str | None = None


def merge_short_shots(shots: list[tuple[float, float]],
                      min_sec: float) -> list[tuple[float, float]]:
    """碎镜下限：短于 `min_sec` 的镜头并入**前一镜**（首镜则并入后一镜）。

    为什么不「丢弃」：丢一条就少一段画面，时间轴会出现空洞（下游按 start/end
    拼时间线的功能会静默错位）。并入后区间仍然首尾相接、总覆盖不变。
    为什么不是「一刀切掉尾部」：并入保留全部画面，只是不再单独成镜。

    `min_sec <= 0` 原样返回（历史口径）。末镜过短时并回前一镜，保证「除整支
    素材本身短于 min_sec 外，没有镜头短于 min_sec」。
    """
    limit = float(min_sec or 0.0)
    if limit <= 0 or not shots:
        return list(shots)
    out: list[tuple[float, float]] = []
    for st, en in shots:
        if out and (out[-1][1] - out[-1][0]) < limit:
            out[-1] = (out[-1][0], en)      # 前一镜太短（含首镜）→ 把本镜并进去
        else:
            out.append((st, en))
    if len(out) >= 2 and (out[-1][1] - out[-1][0]) < limit:
        st, en = out.pop()                   # 末镜太短 → 并回前一镜
        out[-1] = (out[-1][0], en)
    return out


def shot_duration_stats(durations: list[float]) -> dict:
    """时长分布（p1/p10/p50/p90/max + <0.2s/<0.5s 计数）。给 dry-run 决策用。"""
    vals = sorted(float(d) for d in durations)
    if not vals:
        return {"n": 0}
    def pct(p: float) -> float:
        idx = min(len(vals) - 1, max(0, int(round(p / 100.0 * (len(vals) - 1)))))
        return round(vals[idx], 3)
    return {
        "n": len(vals),
        "p1": pct(1), "p10": pct(10), "p50": pct(50), "p90": pct(90),
        "max": round(vals[-1], 3),
        "lt_0_2": sum(1 for v in vals if v < 0.2),
        "lt_0_5": sum(1 for v in vals if v < 0.5),
        "mean": round(statistics.fmean(vals), 3),
    }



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
    # env 优先于 .env（同 scripts/ingest.py::connect，卡 t_113f2dfb）：容器里用
    # DATABASE_URL 指定库，仓内 .env 可能是宿主机那套。
    url = os.environ.get("DATABASE_URL") or read_env().get("DATABASE_URL")
    if not url:
        raise SystemExit(f"FATAL: 没有 DSN。请先跑 scripts/setup_db.py")
    return psycopg.connect(url)


def close_read_txn(conn) -> None:
    """把只读事务收掉，**再**去做几分钟的 ffmpeg / scenedetect。

    事故背景：`process_asset` 原来是「SELECT assets → 拆镜（分钟级）→ INSERT shots」
    一条事务走到底，那条事务对 assets/shots 持 AccessShareLock 长达数分钟。
    实测后果：任何 DDL（ALTER TABLE / CREATE INDEX）在这几分钟里拿不到 ACCESS EXCLUSIVE，
    在锁队列里排队；而 PG 的锁队列是公平的，一个 DDL 排队就把后面所有查询（含面板
    `/api/stats`）一起堵死。修法就是把读和写拆成两个事务，读完成即交卷。
    """
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001 - 连接已断时无所谓，后面会自己抛
        pass


def subprocess_env() -> dict[str, str]:
    """P0 全链路是 CPU 任务；仍按机队约定钉住 GPU0，避免将来引入 GPU detector 时误占 ComfyUI 的 GPU1。"""
    env = dict(os.environ)
    env.setdefault("CUDA_VISIBLE_DEVICES", "0")
    return env


# --------------------------------------------------------------------------- detect
def run_detect(src: Path, workdir: Path, scene_bin: str | None = None,
               min_scene_len: int | None = None) -> tuple[Path, Path]:
    """跑 PySceneDetect，返回 (otio_path, stats_csv_path)。

    AV1 坑：YouTube 现在默认发 av01，本机 opencv 后端走硬件 AV1 解码会 0 帧
    （scenedetect rc=0 但 "Failed to read any frames"），于是「没有产出 .otio」。
    因此 opencv 拿不到 .otio 时，若 PyAV 可用就用 `-b pyav`（软解）重试一次。

    防抖坑（卡 t_d984248b）：不传 `-m` 就吃 PySceneDetect 默认 `min_scene_len=15`
    （0.5s@30fps），0.2–0.5s 的快切被整段吞掉。现在显式传，缺省 5 帧。
    """
    workdir.mkdir(parents=True, exist_ok=True)
    stats = workdir / "stats.csv"
    bin_ = scene_bin or scenedetect_bin()
    if bin_ is None:
        raise ToolMissing("scenedetect 不存在（Lite 应走 run_detect_ffmpeg 兜底腿）")
    msl = config.validate_min_scene_len(
        config.scene_min_scene_len() if min_scene_len is None else min_scene_len)

    def _run(backend: str | None) -> subprocess.CompletedProcess:
        cmd = [bin_]
        if backend:
            cmd += ["-b", backend]
        cmd += [
            "-i", str(src),
            "-s", str(stats),
            "detect-adaptive",
            "-m", str(msl),                 # ← 防抖帧数：5 帧 @30fps ≈ 0.167s
            "save-otio", "-o", str(workdir),
            "list-scenes", "--skip-cuts", "-q", "-o", str(workdir),
        ]
        t0 = time.time()
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=3600, env=subprocess_env())
        p._elapsed = time.time() - t0  # type: ignore[attr-defined]
        return p

    def _pick() -> Path | None:
        otios = sorted(workdir.glob("*.otio"), key=lambda x: x.stat().st_mtime, reverse=True)
        return otios[0] if otios else None

    p = _run(None)
    otio = _pick()
    if otio is None:
        if p.returncode != 0:
            tail = "\n".join((p.stderr or p.stdout or "").strip().splitlines()[-6:])
            print(f"    opencv 后端失败 rc={p.returncode}: {tail}")
        try:
            import av as _av  # noqa: F401
            have_pyav = True
        except Exception:
            have_pyav = False
        if not have_pyav:
            if p.returncode != 0:
                raise RuntimeError(f"scenedetect failed rc={p.returncode}: "
                                   f"{(p.stderr or p.stdout or '')[-300:]}")
            raise RuntimeError("scenedetect 没有产出 .otio")
        print("    改用 PyAV 软解后端重试（AV1/VP9 视频在 opencv 后端会 0 帧）")
        p2 = _run("pyav")
        otio = _pick()
        if otio is None:
            tail = "\n".join((p2.stderr or p2.stdout or "").strip().splitlines()[-6:])
            raise RuntimeError(f"scenedetect(pyav) 仍无 .otio rc={p2.returncode}:\n{tail}")
        p = p2

    elapsed = getattr(p, "_elapsed", 0.0)
    fps_line = [ln for ln in (p.stderr or "").splitlines() if "FPS" in ln or "Detected" in ln]
    print(f"    scenedetect: {elapsed:.1f}s  {' | '.join(fps_line[-2:])}")
    return otio, stats


# --------------------------------------------------------------------------- detect cache
def _src_signature(src: Path) -> dict:
    st = src.stat()
    return {"size": int(st.st_size), "mtime": round(float(st.st_mtime), 3)}


def detect_cache_meta(src: Path, min_scene_len: int, detector: str = DETECTOR,
                      transnet_threshold: float | None = None,
                      transnet_grad_threshold: float | None = None,
                      transnet_grad_min_frames: int | None = None,
                      clip_sample_interval: int | None = None,
                      clip_distance_threshold: float | None = None,
                      omni_overlap: int | None = None,
                      ensemble_gap_mult: float | None = None) -> dict:
    """缓存判据：源片（size+mtime）+ 防抖帧数 + detector + 版本/阈值。

    任何一项变了缓存即失效 —— 不靠「我记清缓存」，靠判据自己失效。

    卡 t_91dd2e21：`detector` 与 `transnet_threshold` 必须进判据。两条腿的产物都落在
    `<cache>/<asset_id>/` 同一个目录（OTIO + stats.csv），不区分就会让 transnet 命中
    adaptive 的缓存 —— 表现为「换了检测器但段数一字不变」，最难查的那种假绿。
    卡 t_47b42a37：`transnet_grad` 与 `transnet` 共用 534 阈值但**多读 535**，
    所以它的 meta 还要带渐变阈值/最短帧数 —— 否则调了渐变旋钮仍命中旧产物。
    adaptive 分支**不加任何新键**：存量 detect_meta.json 必须继续逐字命中。
    卡 t_31860d38：`omni` 带权重路径 + 窗口重叠；`ensemble` 带两条子通道的全套旋钮
    与投票门槛（改门槛就是另一套边界，不能让旧产物冒充）。
    """
    meta = {
        "min_scene_len": int(min_scene_len),
        "detector": detector,
        **_src_signature(src),
    }
    if detector in TRANSNET_DETECTORS:
        meta["transnet_threshold"] = round(
            float(config.transnet_logit_threshold()
                  if transnet_threshold is None else transnet_threshold), 6)
        if detector == DETECTOR_TRANSNET_GRAD:
            meta["transnet_heads"] = [TRANS_HEAD_ONE_HOT, TRANS_HEAD_MANY_HOT]
            meta["transnet_grad_threshold"] = round(
                float(config.transnet_grad_threshold()
                      if transnet_grad_threshold is None else transnet_grad_threshold), 6)
            meta["transnet_grad_min_frames"] = int(
                config.transnet_grad_min_frames()
                if transnet_grad_min_frames is None else transnet_grad_min_frames)
        else:
            meta["transnet_head"] = TRANS_HEAD_ONE_HOT
    elif detector == DETECTOR_CLIP:
        meta["clip_distance_threshold"] = round(
            float(config.clip_distance_threshold()
                  if clip_distance_threshold is None else clip_distance_threshold), 6)
        meta["clip_sample_interval"] = int(
            config.clip_sample_interval()
            if clip_sample_interval is None else clip_sample_interval)
        meta["clip_baseline_mult"] = round(float(config.clip_baseline_mult()), 4)
        meta["clip_model"] = config.clip_model_dir()
    elif detector == DETECTOR_OMNI:
        # 设备**不进**判据：同一条片在 GPU0/GPU1 上结果一致（实测差异只在 1-2 帧的浮点
        # 舍入），把设备写进去会让缓存在换卡时无谓失效。模型/重叠变了才是另一套边界。
        meta["omni_model"] = config.omni_model_path()
        meta["omni_overlap"] = int(config.omni_overlap()
                                   if omni_overlap is None else omni_overlap)
    elif detector == DETECTOR_ENSEMBLE:
        meta["ensemble_base"] = config.ENSEMBLE_BASE_CHANNEL
        meta["transnet_threshold"] = round(
            float(config.transnet_logit_threshold()
                  if transnet_threshold is None else transnet_threshold), 6)
        meta["transnet_grad_threshold"] = round(
            float(config.transnet_grad_threshold()
                  if transnet_grad_threshold is None else transnet_grad_threshold), 6)
        meta["transnet_grad_min_frames"] = int(
            config.transnet_grad_min_frames()
            if transnet_grad_min_frames is None else transnet_grad_min_frames)
        meta["clip_sample_interval"] = int(
            config.clip_sample_interval()
            if clip_sample_interval is None else clip_sample_interval)
        meta["clip_distance_threshold"] = round(
            float(config.clip_distance_threshold()
                  if clip_distance_threshold is None else clip_distance_threshold), 6)
        meta["clip_baseline_mult"] = round(float(config.clip_baseline_mult()), 4)
        meta["clip_model"] = config.clip_model_dir()
        meta["ensemble_gap_mult"] = round(
            float(config.ensemble_clip_gap_mult()
                  if ensemble_gap_mult is None else ensemble_gap_mult), 4)
        meta["ensemble_static_loop"] = [
            config.ensemble_static_loop_p50(),
            config.ensemble_static_loop_tiny_dist(),
            config.ensemble_static_loop_tiny_frac(),
        ]
        meta["ensemble_gradual_ratio"] = config.ensemble_gradual_ratio()
        meta["ensemble_rule_version"] = int(config.ENSEMBLE_RULE_VERSION)
    else:
        meta["scenedetect"] = scenedetect_version()
    return meta


def pick_otio(workdir: Path) -> Path | None:
    otios = sorted(workdir.glob("*.otio"), key=lambda x: x.stat().st_mtime, reverse=True)
    return otios[0] if otios else None


def detect_kwargs(params: dict) -> dict:
    """`resolve_params` → `detect_asset` 的传参映射（新增旋钮只改这一处）。

    为什么单列：`detect_only`（dry-run）与 `process_asset`（正式跑）**必须传同一套旋钮**，
    否则「dry-run 说 92 段、正式跑却是 38 段」这种口径分叉会静默存在 —— 而且两者共用
    同一份产物缓存，不同参数还会互相冒领缓存。
    """
    return {
        "transnet_threshold": params.get("transnet_threshold"),
        "transnet_grad_threshold": params.get("transnet_grad_threshold"),
        "transnet_grad_min_frames": params.get("transnet_grad_min_frames"),
        "clip_sample_interval": params.get("clip_sample_interval"),
        "clip_distance_threshold": params.get("clip_distance_threshold"),
        "clip_baseline_mult": params.get("clip_baseline_mult"),
        "clip_device": params.get("clip_device") or "auto",
        "omni_device": params.get("omni_device"),
        "omni_min_free_mib": params.get("omni_min_free_mib"),
        "omni_overlap": params.get("omni_overlap"),
        "ensemble_gap_mult": params.get("ensemble_gap_mult"),
    }


def detect_asset(src: Path, asset_id: int, *, min_scene_len: int,
                 cache_root: Path | None = None, detector: str = DETECTOR,
                 transnet_threshold: float | None = None,
                 transnet_model: str | None = None,
                 transnet_grad_threshold: float | None = None,
                 transnet_grad_min_frames: int | None = None,
                 clip_sample_interval: int | None = None,
                 clip_distance_threshold: float | None = None,
                 clip_baseline_mult: float | None = None,
                 clip_device: str = "auto",
                 omni_device: str | None = None,
                 omni_min_free_mib: int | None = None,
                 omni_overlap: int | None = None,
                 ensemble_gap_mult: float | None = None) -> dict:
    """切点检测（产物级缓存）：返回 {otio, stats, shots, fps, detector, scores, transitions, cached}。

    缓存落在 `cache_root/<asset_id>/`（OTIO + stats.csv + detect_meta.json）。
    命中缓存 = 直接 parse 已有 OTIO，**不重跑检测** —— 全库重跑最大的
    成本就是这一步（189 小时素材 ≈ 160 CPU·小时），dry-run 与正式跑共用同一份产物。

    卡 t_91dd2e21：`detector` 决定走哪条腿（缺省 adaptive = 存量行为一字不变），
    缓存判据里带 detector/阈值，两条腿的产物不会互相冒领。
    卡 t_47b42a37：`transnet_grad` 额外产出 `transitions`（渐变区间：起止帧/秒/峰值），
    它和 OTIO 一起缓存（`scene_transitions.json`）；缓存命中时必须一起读回，
    否则「重跑一次转场标签全丢」——那种丢失在镜头表上看不出来。
    """
    detector = config.validate_scene_detector(detector)
    workdir = (Path(cache_root) / str(asset_id)) if cache_root else (SCRATCH_ROOT / str(asset_id))
    is_transnet = detector in TRANSNET_DETECTORS
    is_clip = detector == DETECTOR_CLIP
    grad = detector == DETECTOR_TRANSNET_GRAD
    is_omni = detector == DETECTOR_OMNI
    is_ensemble = detector == DETECTOR_ENSEMBLE
    # 这三种档位都会产出转场表（ensemble 是 grad + clip 的合并结果）
    uses_transitions = grad or is_omni or is_ensemble
    uses_scores = is_transnet or is_clip or is_omni or is_ensemble
    if cache_root:
        meta_p = workdir / "detect_meta.json"
        want = detect_cache_meta(src, min_scene_len, detector, transnet_threshold,
                                 transnet_grad_threshold, transnet_grad_min_frames,
                                 clip_sample_interval, clip_distance_threshold,
                                 omni_overlap=omni_overlap,
                                 ensemble_gap_mult=ensemble_gap_mult)
        if meta_p.is_file():
            try:
                have = json.loads(meta_p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                have = None
            otio = pick_otio(workdir)
            stats = (workdir / "scene_scores.json" if uses_scores
                     else workdir / "stats.csv")
            if have == want and otio is not None and stats.is_file():
                shots, fps = parse_otio(otio)
                if shots:
                    scores = (load_scene_scores(stats) if uses_scores else None)
                    if uses_scores and not scores:
                        scores = None
                    return {"otio": otio, "stats": stats, "shots": shots, "fps": fps,
                            "detector": detector, "scores": scores,
                            "transitions": (load_transitions(workdir) if uses_transitions else []),
                            "cached": True}
    if is_omni:
        otio_path, scores_json, fps, trans_json = run_detect_omni(
            src, workdir, min_scene_len=min_scene_len, device=omni_device,
            min_free_mib=omni_min_free_mib, overlap=omni_overlap)
        shots, _ = parse_otio(otio_path)
        out = {"otio": otio_path, "stats": scores_json, "shots": shots, "fps": fps,
               "detector": DETECTOR_OMNI, "scores": load_scene_scores(scores_json),
               "transitions": load_transitions(workdir), "cached": False,
               "transitions_path": str(trans_json)}
    elif is_ensemble:
        otio_path, scores_json, fps, trans_json = run_detect_ensemble(
            src, workdir, min_scene_len=min_scene_len,
            transnet_threshold=transnet_threshold, transnet_model=transnet_model,
            transnet_grad_threshold=transnet_grad_threshold,
            transnet_grad_min_frames=transnet_grad_min_frames,
            clip_sample_interval=clip_sample_interval,
            clip_distance_threshold=clip_distance_threshold,
            clip_baseline_mult=clip_baseline_mult, clip_device=clip_device,
            gap_mult=ensemble_gap_mult)
        shots, _ = parse_otio(otio_path)
        out = {"otio": otio_path, "stats": scores_json, "shots": shots, "fps": fps,
               "detector": DETECTOR_ENSEMBLE, "scores": load_scene_scores(scores_json),
               "transitions": load_transitions(workdir), "cached": False,
               "transitions_path": str(trans_json)}
    elif grad:
        otio_path, scores_json, fps, trans_json = run_detect_transnet_grad(
            src, workdir, min_scene_len=min_scene_len,
            threshold=transnet_threshold, model_path=transnet_model,
            grad_threshold=transnet_grad_threshold,
            min_grad_frames=transnet_grad_min_frames)
        shots, _ = parse_otio(otio_path)
        out = {"otio": otio_path, "stats": scores_json, "shots": shots, "fps": fps,
               "detector": DETECTOR_TRANSNET_GRAD,
               "scores": load_scene_scores(scores_json),
               "transitions": load_transitions(workdir), "cached": False,
               "transitions_path": str(trans_json)}
    elif detector == DETECTOR_TRANSNET:
        otio_path, scores_json, fps = run_detect_transnet(
            src, workdir, min_scene_len=min_scene_len,
            threshold=transnet_threshold, model_path=transnet_model)
        shots, _ = parse_otio(otio_path)
        out = {"otio": otio_path, "stats": scores_json, "shots": shots, "fps": fps,
               "detector": DETECTOR_TRANSNET, "scores": load_scene_scores(scores_json),
               "transitions": [], "cached": False}
    elif is_clip:
        otio_path, scores_json, fps = run_detect_clip(
            src, workdir, min_scene_len=min_scene_len,
            threshold=clip_distance_threshold, sample_interval=clip_sample_interval,
            baseline_mult=clip_baseline_mult, device=clip_device)
        shots, _ = parse_otio(otio_path)
        out = {"otio": otio_path, "stats": scores_json, "shots": shots, "fps": fps,
               "detector": DETECTOR_CLIP, "scores": load_scene_scores(scores_json),
               "transitions": [], "cached": False}
    elif scenedetect_bin():
        scene_bin = scenedetect_bin()
        otio_path, stats_csv = run_detect(src, workdir, scene_bin, min_scene_len=min_scene_len)
        shots, fps = parse_otio(otio_path)
        out = {"otio": otio_path, "stats": stats_csv, "shots": shots, "fps": fps,
               "detector": DETECTOR, "scores": None, "transitions": [], "cached": False}
    else:
        # Lite 腿：镜像里没有 PySceneDetect（它要 numpy+opencv）。纯 ffmpeg 场景检测兜底。
        print("    scenedetect 不在（Lite 依赖集）→ 用 ffmpeg scene-detect 兜底腿")
        otio_path, scores_json, fps = run_detect_ffmpeg(src, workdir)
        shots, _ = parse_otio(otio_path)
        out = {"otio": otio_path, "stats": scores_json, "shots": shots, "fps": fps,
               "detector": DETECTOR_FFMPEG, "scores": load_scene_scores(scores_json),
               "transitions": [], "cached": False}
    if cache_root:
        (workdir / "detect_meta.json").write_text(
            json.dumps(detect_cache_meta(src, min_scene_len, detector, transnet_threshold,
                                         transnet_grad_threshold, transnet_grad_min_frames,
                                         clip_sample_interval, clip_distance_threshold,
                                         omni_overlap=omni_overlap,
                                         ensemble_gap_mult=ensemble_gap_mult),
                       ensure_ascii=False) + "\n",
            encoding="utf-8")
    return out


def synthesize_otio(clips: list[tuple[float, float]], fps: float, path: Path) -> Path:
    """把 (start,end) 秒列表合成最小 OTIO Timeline.1（Lite 兜底腿用）。

    为什么合成而不是跳过：`parse_otio` 与 `rhythm_fingerprint.from_otio` 读的
    就是这个结构。Lite 没有 PySceneDetect（它要 numpy+opencv），但切镜产物必须
    和满血链路同形 —— 下游（镜头行、节奏指纹）不必知道是谁算的边界。
    帧号取整（value=round(t*fps), rate=fps），与 scenedetect 的整数帧语义一致。
    """
    def _rt(v: float) -> dict:
        fr = int(round(v * fps))
        return {"OTIO_SCHEMA": "RationalTime.1", "value": fr, "rate": fps}

    timeline = {
        "OTIO_SCHEMA": "Timeline.1",
        "global_start_time": {"value": 0, "rate": fps},
        "tracks": {
            "OTIO_SCHEMA": "TrackSet.1",
            "children": [{
                "OTIO_SCHEMA": "Track.1",
                "kind": "Video",
                "name": "VideoTrack",
                "children": [
                    {
                        "OTIO_SCHEMA": "Clip.1",
                        "name": f"shot{i}",
                        "source_range": {
                            "OTIO_SCHEMA": "Range.1",
                            "start_time": _rt(st),
                            "duration": _rt(en - st),
                        },
                    }
                    for i, (st, en) in enumerate(clips)
                ],
            }],
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(timeline, ensure_ascii=False), encoding="utf-8")
    return path


def run_detect_ffmpeg(src: Path, workdir: Path) -> tuple[Path, Path, float]:
    """Lite 兜底切镜腿：纯 ffmpeg `select='gt(scene,X)'` 找切点（零 Python 重依赖）。

    - 切点与置信度都来自 ffmpeg 实测（signalstats/scene score），**不经过模型**；
    - scene score 就是 confidence（0..1，实测值；缺失给 NULL，绝不编 0.5）；
    - 产出与 scenedetect 同形的 OTIO（synthesize_otio），并返回 fps。
    """
    require_tools("ffmpeg", "ffprobe")
    meta = RBM.probe(src)
    fps = float(meta["fps"] or 30.0)
    duration = float(meta["duration_sec"] or 0.0)
    if duration <= 0:
        raise RuntimeError(f"{src.name} 时长不可解析（ffprobe 返回 0），无法兜底切镜")
    workdir.mkdir(parents=True, exist_ok=True)
    out = _run_ffmpeg_text(
        "ffmpeg",
        ["-v", "error", "-i", str(src), "-an",
         "-vf", "scale=320:-2,select='gt(scene,0.3)',metadata=print:file=-",
         "-f", "null", "-"],
    )
    cuts: list[tuple[float, float]] = []   # (t, scene_score)
    pending_t: float | None = None
    for line in out.splitlines():
        mt = _PTS_RE.search(line)
        if mt:
            pending_t = float(mt.group(1))
            continue
        ms = _SCENE_SCORE.search(line)
        if ms and pending_t is not None:
            cuts.append((pending_t, float(ms.group(1))))
            pending_t = None
    bounds = [0.0]
    scores: dict[float, float] = {}
    last = 0.0
    for t, s in cuts:
        if t - last >= 0.2 and t < duration - 0.05:   # 太近的切点合并，防 <0.2s 碎片镜
            bounds.append(round(t, 3))
            scores[round(t, 3)] = s
            last = t
    bounds.append(duration)
    clips = [(a, b) for a, b in zip(bounds, bounds[1:]) if b - a > 0.05]
    if not clips:
        clips = [(0.0, duration)]
    otio = synthesize_otio(clips, fps, workdir / f"{src.stem}.otio")
    scores_csv = workdir / "scene_scores.json"
    scores_csv.write_text(json.dumps({str(k): v for k, v in scores.items()}), encoding="utf-8")
    return otio, scores_csv, fps


# --------------------------------------------------------------------------- detect: TransNetV2
# 卡 t_91dd2e21。为什么自己写推理：PySceneDetect 0.7.2 自带的 `TransNetV2Detector`
# 把 uint8 喂给要 float 的模型（InvalidArgument），且 CLI 没注册 `detect-transnetv2`；
# 修 site-packages 等于把补丁藏在部署里，升级即丢。这里走 onnxruntime 原生 API。
_TRANS_SESSION: dict = {}


def _transnet_session(model_path: str | None = None):
    """加载并复用 ONNX 会话（进程内）。返回 (sess, input_name, one_hot_output_name)。

    provider **只给 CPUExecutionProvider**：双 A6000 上 GPU1 被 ComfyUI 占着，
    拆镜是后台批任务，抢 GPU 会打断用户在跑的出图。
    """
    path = model_path or config.transnet_model_path()
    if _TRANS_SESSION.get("path") == path and _TRANS_SESSION.get("sess") is not None:
        s = _TRANS_SESSION
        return s["sess"], s["in"], s["out"]
    if not Path(path).is_file():
        raise ToolMissing(
            f"TransNetV2 权重不在 {path}（模型 31MB 不进 git：放数据盘或用 "
            f"INSP_TRANSNET_MODEL 指定）")
    try:
        import onnxruntime as ort
    except Exception as exc:                       # noqa: BLE001 - 缺依赖要说人话
        raise ToolMissing(f"缺 onnxruntime（仓内 .venv 里应有）：{exc}") from exc
    sess = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
    in_name = sess.get_inputs()[0].name
    names = [o.name for o in sess.get_outputs()]
    out_name = TRANS_HEAD_ONE_HOT if TRANS_HEAD_ONE_HOT in names else names[0]
    _TRANS_SESSION.update({"path": path, "sess": sess, "in": in_name, "out": out_name})
    return sess, in_name, out_name


def _iter_frames_cv2(src: Path):
    """opencv 逐帧读 → (27,48,3) uint8。BGR 直喂（与已验证的参考实现同口径）。"""
    import cv2
    cap = cv2.VideoCapture(str(src))
    if not cap.isOpened():
        raise RuntimeError(f"opencv 打不开 {src.name}")
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            yield cv2.resize(frame, TRANS_SIZE, interpolation=cv2.INTER_AREA)
    finally:
        cap.release()


def _iter_frames_pyav(src: Path):
    """PyAV 软解逐帧读（AV1/VP9 在 opencv 硬件后端会 0 帧）。"""
    import av
    import cv2
    with av.open(str(src)) as container:
        for frame in container.decode(container.streams.video[0]):
            yield cv2.resize(frame.to_ndarray(format="bgr24"), TRANS_SIZE,
                             interpolation=cv2.INTER_AREA)


def iter_transnet_frames(src: Path, backend: str | None = None):
    """逐帧产 (27,48,3) uint8。backend=None 时先 opencv，**零帧自动切 PyAV**。

    AV1 坑与 scenedetect 同一根（YouTube 现在默认发 av01，本机 opencv 走硬件 AV1
    解码读到 0 帧且 rc=0）。这里不能把 0 帧当「没有切点」静默交付 1 个镜头 ——
    那正是本次要修的失败模式。
    """
    if backend == "pyav":
        yield from _iter_frames_pyav(src)
        return
    if backend == "cv2":
        yield from _iter_frames_cv2(src)
        return
    try:
        import cv2  # noqa: F401
    except Exception:                              # noqa: BLE001 - Lite 无 opencv
        yield from _iter_frames_pyav(src)
        return
    got = 0
    for f in _iter_frames_cv2(src):
        got += 1
        yield f
    if got == 0:
        print("    opencv 读到 0 帧（AV1/VP9 常见）→ 改用 PyAV 软解重试")
        yield from _iter_frames_pyav(src)


def _transnet_window(sess, in_name: str, out_name: str, win: list):
    """一个 100 帧窗口 → 100 个单帧 logit。

    输入**保持 0-255，不除以 255**：官方 forward 里自己做 `x.div_(255.)`，
    外面再除一次等于把画面压成灰片（实测直接切不出任何东西）。
    """
    import numpy as np
    x = np.stack(win)[None].astype(np.float32)
    out = sess.run([out_name], {in_name: x})[0]
    return np.asarray(out).reshape(-1)


def _transnet_window_multi(sess, in_name: str, out_names, win: list) -> dict[str, list]:
    """一个窗口 → 多个 head 的逐帧 logit（**一次 forward**，两个 head 是同一张图的两条出口）。

    为什么必须一次 forward：534/535 来自同一个 logits 张量，分两次跑等于把推理
    成本翻倍（8.2× 实时会掉到 4×），而且两遍的输入如果被 pad 处理得不一样，
    两个 head 的帧号会错位。
    """
    import numpy as np
    x = np.stack(win)[None].astype(np.float32)
    outs = sess.run(list(out_names), {in_name: x})
    return {name: np.asarray(o).reshape(-1).tolist() for name, o in zip(out_names, outs)}


def _transnet_sliding(frames, head_names, predict) -> dict[str, list[float]]:
    """滑窗推理骨架：100 帧窗口 / 步长 50 / 重叠 50，返回每个 head 的逐帧序列。

    首窗全收；后续窗只收**新增的 50 帧**（重叠部分上一窗已收，重复收会把同一帧
    算成两个不同时刻的切点）。尾部不足 100 帧用最后一帧 pad 补齐，只取「还没预测过
    的那几帧」—— pad 帧的预测必须丢掉，不许它们冒充镜头边界。

    返回长度恒等于真实帧数：多收/漏收都会让切点帧号与时间轴错位，
    而错位的镜头表看起来完全正常（只是边界整体偏移），是最难查的一类错。
    """
    buf: list = []
    pending = 0                      # buf 里还没被预测过的帧数
    preds: dict[str, list[float]] = {n: [] for n in head_names}
    first = True
    for f in frames:
        buf.append(f)
        pending += 1
        if len(buf) == TRANS_FRAMES:
            p = predict(buf)
            # 首窗全收；之后只收重叠之后的 50 帧
            for n in head_names:
                vals = [float(v) for v in p[n]]
                preds[n].extend(vals if first else vals[TRANS_STRIDE:])
            first = False
            buf = buf[TRANS_STRIDE:]
            pending = 0              # 剩下的窗口内容都已经在这窗里预测过
    if pending > 0:
        pad = buf + [buf[-1]] * (TRANS_FRAMES - len(buf))
        p = predict(pad)
        # 只有 buf 尾部 pending 帧是新的（`p[:len(buf)]` 对应 buf 里的帧）
        for n in head_names:
            vals = [float(v) for v in p[n]]
            preds[n].extend(vals[len(buf) - pending:len(buf)])
    return preds


def transnet_logits(sess, in_name: str, out_name: str, frames) -> list[float]:
    """单 head 滑窗推理（534 = 硬切）。保留原签名：存量调用与测试都用它。"""
    return _transnet_sliding(
        frames, [out_name],
        lambda win: {out_name: _transnet_window(sess, in_name, out_name, win)})[out_name]


def transnet_logits_dual(sess, in_name: str, one_hot: str, many_hot: str,
                         frames) -> dict[str, list[float]]:
    """双 head 滑窗推理：{one_hot: [...], many_hot: [...]}，一次 forward 出两个 head。"""
    names = (one_hot, many_hot)
    return _transnet_sliding(
        frames, list(names),
        lambda win: _transnet_window_multi(sess, in_name, names, win))


def transnet_cut_frames(logits, *, threshold: float, min_scene_len: int) -> list[int]:
    """logit 序列 → 切点帧号（上升沿 + 最小镜头长度过滤）。

    **判阈值用原始 logit，绝不先 sigmoid**：这个量化版把动态范围压扁了
    （背景 ≈ 0.0001 / 切点 ≈ 0.95），sigmoid 之后背景 ≈ 0.5000、切点 ≈ 0.7272 ——
    用标准 0.5 阈值等于全片每一帧都算切点。官方那套 0.5 是对 sigmoid 输出说的，
    照抄到 logit 域就是「整片切碎」。
    """
    hot = [float(v) > threshold for v in logits]
    cuts: list[int] = []
    last = -10 ** 9
    for i in range(1, len(hot)):
        if hot[i] and not hot[i - 1] and (i - last) >= int(min_scene_len):
            cuts.append(i)
            last = i
    return cuts


def transnet_threshold_runs(values, *, threshold: float) -> list[tuple[int, int]]:
    """连续 over-threshold 的**闭区间**列表 `[(start_idx, end_idx), ...]`。

    这就是 535 的「区间形态」：渐变转场 = 一段连续高值；硬切 = 1-2 帧尖峰。
    只给形态，不做判定 —— 判定在 `classify_transitions`（好测、好反向对照）。
    """
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for i, v in enumerate(values):
        hot = float(v) > threshold
        if hot and start is None:
            start = i
        elif not hot and start is not None:
            runs.append((start, i - 1))
            start = None
    if start is not None:
        runs.append((start, len(values) - 1))
    return runs


def classify_transitions(one_hot, many_hot, *, threshold: float, grad_threshold: float,
                         min_grad_frames: int, min_scene_len: int) -> dict:
    """双 head → 三类结果（卡 t_47b42a37 的核心判定，**规则写死在这里，别处不许再写一套**）。

    规则（每条都有实测依据，见 `tests/artifacts/t_47b42a37/` 的跑批 JSON 与
    `scripts/bench_scene_grad_widths_t_47b42a37.py` 的段宽分布）：

      1. `534`（one_hot）的上升沿 → **硬切**，沿用 `transnet_cut_frames`（含 min_scene_len 防抖）。
      2. `535`（many_hot）的连续高值段 **且 534 在该段内一帧都不响** → **渐变转场**：
         这是模型互补的真正含义 —— 534 看见的是「像素突变」，535 看见的是「渐变过程」；
         534 盲（整段无尖峰）而 535 有连续响应，就是 534 永远测不到的那类转场
         （实测：751 同构图明暗渐变 535 峰值 0.22-0.48 / 534 ≈0.03；755 fade-to-black
         535 0.43 / 534 0.03；2s 叠化 535 0.42 / 534 0.197 不过线）。
      3. 535 的短段（< min_grad_frames）不产生切点：硬切在 535 上也有 2 帧回波，
         当成渐变会让每一刀都变成「转场」。
      4. **534 与 535 同时响的段不标渐变**（`echoes` 只做信息保留）：照片轮播上
         每个硬切都会在 535 上激起 7-16 帧连续响应（实测 2106 的 91 段全部如此），
         把它标成 0.3-0.5s 渐变是可见的错误（人眼一看就是硬切）。这类段按硬切处理，
         但把 535 的区间记进 `echoes`（1s 叠化就落在这里：534 有 5 帧尖峰、535 有 23 帧响应）。
      5. 落在渐变区间（±1 帧）内的 534 硬切被**吸收**：老实现把一次叠化切成 3-4 段，
         这条是防过切的兜底（正常形态下第 2 条已保证不会同时命中，留着守边界情况）。
      6. 并集再过一次 `min_scene_len`：语义与 `transnet_cut_frames` 的防抖一致。

    返回 `{"hard_cuts", "gradual", "echoes", "boundaries", "absorbed"}`。
    """
    min_len = int(min_scene_len)
    hard_raw = transnet_cut_frames(one_hot, threshold=threshold, min_scene_len=min_len)
    runs = transnet_threshold_runs(many_hot, threshold=grad_threshold)
    gradual: list[dict] = []
    echoes: list[dict] = []
    for a, b in runs:
        width = b - a + 1
        if width < int(min_grad_frames):
            continue          # 规则 3：短尖峰不是渐变
        seg = many_hot[a:b + 1]
        peak = round(min(1.0, max(0.0, max(float(v) for v in seg))), 4)
        one_hot_hot = [i for i in range(a, b + 1) if float(one_hot[i]) > threshold]
        rec = {"start_frame": int(a), "end_frame": int(b), "width_frames": int(width),
               "peak": peak}
        if one_hot_hot:
            # 规则 4：534 也在响 ⇒ 硬切（把 534 在该段内的第一帧作为切点），
            # 区间只作为「过渡响应」记录下来，不改变切点类型。
            rec["cut_frame"] = int(one_hot_hot[0])
            rec["one_hot_frames"] = len(one_hot_hot)
            echoes.append(rec)
            continue
        rec["cut_frame"] = int((a + b + 1) // 2)     # 渐变中点（闭区间向上取整）
        gradual.append(rec)
    # 规则 5：渐变区间吸收 534 的同一次转场回波（±1 帧）
    spans = [(g["start_frame"] - 1, g["end_frame"] + 1) for g in gradual]
    hard_cuts = [c for c in hard_raw if not any(lo <= c <= hi for lo, hi in spans)]
    absorbed = len(hard_raw) - len(hard_cuts)
    # 规则 6：并集再防抖
    union = sorted(set(hard_cuts) | {g["cut_frame"] for g in gradual})
    boundaries: list[int] = []
    for b in union:
        if not boundaries or (b - boundaries[-1]) >= min_len:
            boundaries.append(b)
    return {"hard_cuts": hard_cuts, "gradual": gradual, "echoes": echoes,
            "boundaries": boundaries, "absorbed": absorbed}


def transnet_confidence(logits, idx: int) -> float:
    """切点强度 = 该帧 logit 实测值（裁到 0..1，不 sigmoid、不编造）。"""
    return round(min(1.0, max(0.0, float(logits[idx]))), 4)


TRANSITIONS_FILE = "scene_transitions.json"


def save_transitions(workdir: Path, transitions: list[dict]) -> Path:
    """渐变区间落盘（与 OTIO/score 同目录，靠 detect_meta 一起失效）。"""
    path = Path(workdir) / TRANSITIONS_FILE
    path.write_text(json.dumps(transitions, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path


def load_transitions(workdir: Path) -> list[dict]:
    """读回渐变区间。文件缺失/坏掉 → 空表（**不许**因此让拆镜失败）。"""
    try:
        raw = json.loads((Path(workdir) / TRANSITIONS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return raw if isinstance(raw, list) else []


#: 落进 `shots.tags.transition` 的字段（区间起止 = 转场宽度；帧号也留着便于复核）
#: 卡 t_31860d38 追加 `channels` / `label`：ensemble 要如实记录「这一刀是谁投的」，
#: omni 要记录上游给的转场类型（Dissolve/Wipes/…）。**只在该字段有值时落库**，
#: 所以 transnet_grad 单跑时的 tags 形状一字不变（存量断言继续有效）。
TRANSITION_TAG_FIELDS = ("kind", "start_sec", "end_sec", "width_frames", "peak",
                         "channels", "label")


def transition_tags_by_start(transitions: list[dict],
                            ndigits: int = 3) -> dict[float, dict]:
    """渐变区间 → {镜头入点秒: tags.transition 载荷}。

    键取 `cut_sec`（渐变区间中点 = 新镜头的入点），并按 `ndigits` 取整：
    OTIO 是「帧号 ↔ 秒」往返取整的，直接 == 会在 25fps 上偶发 miss。
    """
    out: dict[float, dict] = {}
    for tr in transitions or []:
        raw = tr.get("cut_sec")
        if raw is None:
            continue
        try:
            cut = round(float(raw), ndigits)
        except (TypeError, ValueError):
            continue
        out[cut] = {k: tr.get(k) for k in TRANSITION_TAG_FIELDS if tr.get(k) is not None}
    return out


def _transnet_session_heads(sess) -> tuple[str, str | None]:
    """从会话里按**名字**取两个 head：('534', '535')。缺 535 → (one_hot, None)。

    名字是模型自带的（int 被转成字符串），别按「第几个输出」猜 —— 猜反了就是
    「读渐变当硬切」，段数会翻好几倍而每一段看起来都像真的。
    """
    try:
        names = [o.name for o in sess.get_outputs()]
    except Exception:            # noqa: BLE001 - 假会话（测试）没有 get_outputs
        return TRANS_HEAD_ONE_HOT, TRANS_HEAD_MANY_HOT
    one_hot = TRANS_HEAD_ONE_HOT if TRANS_HEAD_ONE_HOT in names else names[0]
    many_hot = TRANS_HEAD_MANY_HOT if TRANS_HEAD_MANY_HOT in names else None
    return one_hot, many_hot


def run_detect_transnet(src: Path, workdir: Path, *, min_scene_len: int,
                        threshold: float | None = None,
                        model_path: str | None = None) -> tuple[Path, Path, float]:
    """TransNetV2 切点检测腿：返回 (otio, scores_json, fps)。

    产物与 ffmpeg 兜底腿同形（合成 OTIO + `start_sec → 强度` 的 JSON），下游
    （镜头行、节奏指纹）不必知道是谁算的边界；强度是**切点帧 logit 的实测值**。
    """
    require_tools("ffprobe")
    thr = config.validate_transnet_logit_threshold(
        config.transnet_logit_threshold() if threshold is None else threshold)
    meta = RBM.probe(src)
    fps = float(meta["fps"] or 30.0)
    duration = float(meta["duration_sec"] or 0.0)
    if duration <= 0:
        raise RuntimeError(f"{src.name} 时长不可解析（ffprobe 返回 0），无法切镜")
    sess, in_name, out_name = _transnet_session(model_path)
    t0 = time.time()
    logits = transnet_logits(sess, in_name, out_name, iter_transnet_frames(src))
    infer_sec = time.time() - t0
    if not logits:
        raise RuntimeError(f"{src.name} 一帧都没读到（opencv/PyAV 两条腿都失败）")
    cuts = transnet_cut_frames(logits, threshold=thr, min_scene_len=int(min_scene_len))
    bounds = [0] + cuts + [len(logits)]
    clips = [(a / fps, b / fps) for a, b in zip(bounds, bounds[1:]) if b > a]
    if not clips:
        clips = [(0.0, duration)]
    workdir.mkdir(parents=True, exist_ok=True)
    otio = synthesize_otio(clips, fps, workdir / f"{src.stem}.otio")
    scores = {round(i / fps, 3): transnet_confidence(logits, i) for i in cuts}
    scores_json = workdir / "scene_scores.json"
    scores_json.write_text(json.dumps({str(k): v for k, v in scores.items()}),
                           encoding="utf-8")
    print(f"    transnet: {infer_sec:.1f}s  frames={len(logits)}  cuts={len(cuts)}  "
          f"threshold={thr}(logit)  fps={fps:.2f}  head={out_name}")
    return otio, scores_json, fps


def run_detect_transnet_grad(src: Path, workdir: Path, *, min_scene_len: int,
                             threshold: float | None = None,
                             model_path: str | None = None,
                             grad_threshold: float | None = None,
                             min_grad_frames: int | None = None
                             ) -> tuple[Path, Path, float, Path]:
    """双 head 切点检测腿（534 硬切 ∪ 535 渐变）：返回 (otio, scores_json, fps, transitions_json)。

    与 `run_detect_transnet` 的差别只有一处：多读 `535` 并按区间形态分类
    （规则全在 `classify_transitions`，这里只做 IO 与落盘）。
    产物形状与单 head 腿一致（同形 OTIO + 同形 scores），**多一个** `scene_transitions.json`，
    下游不必知道是谁算的边界。
    """
    require_tools("ffprobe")
    thr = config.validate_transnet_logit_threshold(
        config.transnet_logit_threshold() if threshold is None else threshold)
    gthr = config.validate_transnet_grad_threshold(
        config.transnet_grad_threshold() if grad_threshold is None else grad_threshold)
    mgf = config.validate_transnet_grad_min_frames(
        config.transnet_grad_min_frames() if min_grad_frames is None else min_grad_frames)
    meta = RBM.probe(src)
    fps = float(meta["fps"] or 30.0)
    duration = float(meta["duration_sec"] or 0.0)
    if duration <= 0:
        raise RuntimeError(f"{src.name} 时长不可解析（ffprobe 返回 0），无法切镜")
    sess, in_name, _one = _transnet_session(model_path)
    one_hot, many_hot = _transnet_session_heads(sess)
    if not many_hot:
        raise ToolMissing(
            "TransNetV2 模型只有单 head 输出（找不到 535/many_hot），"
            "transnet_grad 需要双 head 权重：请检查 INSP_TRANSNET_MODEL 指向的是官方 "
            "transnetv2.onnx（输出 '534' 与 '535'）")
    t0 = time.time()
    logits = transnet_logits_dual(sess, in_name, one_hot, many_hot,
                                  iter_transnet_frames(src))
    infer_sec = time.time() - t0
    oh, mh = logits[one_hot], logits[many_hot]
    if not oh:
        raise RuntimeError(f"{src.name} 一帧都没读到（opencv/PyAV 两条腿都失败）")
    plan = classify_transitions(oh, mh, threshold=thr, grad_threshold=gthr,
                               min_grad_frames=mgf, min_scene_len=int(min_scene_len))
    boundaries = plan["boundaries"]
    bounds = [0] + boundaries + [len(oh)]
    clips = [(a / fps, b / fps) for a, b in zip(bounds, bounds[1:]) if b > a]
    if not clips:
        clips = [(0.0, duration)]
    workdir.mkdir(parents=True, exist_ok=True)
    otio = synthesize_otio(clips, fps, workdir / f"{src.stem}.otio")
    # 置信度：硬切 = 534 该帧 logit；渐变边界 = 535 区间峰值（两者都是实测值，不加工）
    conf: dict[int, float] = {c: transnet_confidence(oh, c) for c in plan["hard_cuts"]}
    transitions: list[dict] = []
    for g in plan["gradual"]:
        conf[g["cut_frame"]] = g["peak"]
        transitions.append({
            "kind": "gradual",
            "head": many_hot,
            "start_frame": g["start_frame"], "end_frame": g["end_frame"],
            "width_frames": g["width_frames"], "cut_frame": g["cut_frame"],
            "start_sec": round(g["start_frame"] / fps, 3),
            "end_sec": round((g["end_frame"] + 1) / fps, 3),
            "cut_sec": round(g["cut_frame"] / fps, 3),
            "peak": g["peak"],
        })
    # 534/535 同时响的段：切点仍按硬切，但把 535 的过渡区间留档（1s 叠化落这里）
    for e in plan["echoes"]:
        transitions.append({
            "kind": "hard",
            "head": many_hot,
            "start_frame": e["start_frame"], "end_frame": e["end_frame"],
            "width_frames": e["width_frames"], "cut_frame": e["cut_frame"],
            "start_sec": round(e["start_frame"] / fps, 3),
            "end_sec": round((e["end_frame"] + 1) / fps, 3),
            "cut_sec": round(e["cut_frame"] / fps, 3),
            "peak": e["peak"],
            "one_hot_frames": e["one_hot_frames"],
        })
    scores = {round(b / fps, 3): conf.get(b, transnet_confidence(oh, b)) for b in boundaries}
    scores_json = workdir / "scene_scores.json"
    scores_json.write_text(json.dumps({str(k): v for k, v in scores.items()}),
                           encoding="utf-8")
    trans_json = save_transitions(workdir, transitions)
    print(f"    transnet_grad: {infer_sec:.1f}s  frames={len(oh)}  "
          f"hard={len(plan['hard_cuts'])}(+absorbed {plan['absorbed']})  "
          f"gradual={len(plan['gradual'])}  echoes535={len(plan['echoes'])}  "
          f"cuts={len(boundaries)}  thr={thr}/{gthr}(logit) "
          f"min_grad_frames={mgf}  fps={fps:.2f}  heads={one_hot}+{many_hot}")
    return otio, scores_json, fps, trans_json


# --------------------------------------------------------------------------- detect: CLIP 语义通道
# 卡 t_47b42a37 通道 C。为什么单独一条腿：像素差类检测器（adaptive/transnet 534）对
# 「同构图、只调色/换主体」结构性失明（实测 TransNetV2 max 0.0249 ≈ 背景噪声），
# 而 CLIP 语义空间里这类边界是内部的 32.6×（实测）。它测的不是「画面变了」而是
# 「语义换了」，所以**不能**和 534 混成一个分数，只能各自出边界再取并集。
#
# 依赖隔离：生产 .venv 没有 torch。父进程（本文件所在 venv）负责解码视频、导出采样帧
# （它有 cv2/PyAV），子进程 `scripts/clip_embed_worker.py` 在 `var/venvs/embed` 里只做编码。
CLIP_FRAME_LONG_SIDE = 224
CLIP_FRAMES_SUBDIR = "clip_frames"


def _save_clip_frame(frame, path: Path) -> None:
    """把一帧缩到长边 224 存 JPEG（CLIP 预处理器会再缩到 224，先缩省 IO）。"""
    import cv2
    h, w = frame.shape[:2]
    scale = CLIP_FRAME_LONG_SIDE / float(max(h, w))
    if scale < 1.0:
        frame = cv2.resize(frame, (max(1, int(w * scale)), max(1, int(h * scale))),
                           interpolation=cv2.INTER_AREA)
    cv2.imwrite(str(path), frame, [int(cv2.IMWRITE_JPEG_QUALITY), 88])


def extract_clip_frames(src: Path, outdir: Path, interval: int) -> int:
    """每 `interval` 帧导一张 JPEG（**按帧序号精确采样**），返回导出张数。

    为什么不用 ffmpeg `select='not(mod(n,k))'`：VFR 源上 filter 看到的帧序与
    `probe` 报的 fps 不一定一致，切点会整体漂；这里按解码器给的帧序号取，
    第 k 张 = 第 k*interval 帧，时间轴映射是确定的（t = k*interval/fps）。

    AV1 坑与 transnet 那条腿同源：opencv 硬件后端读 0 帧 → 自动切 PyAV。
    """
    outdir = Path(outdir)
    if outdir.exists():
        shutil.rmtree(outdir, ignore_errors=True)
    outdir.mkdir(parents=True, exist_ok=True)
    step = max(1, int(interval))
    saved = 0

    def _drain(frames) -> int:
        nonlocal saved
        for i, frame in enumerate(frames):
            if i % step == 0:
                _save_clip_frame(frame, outdir / f"{i // step:06d}.jpg")
                saved += 1
        return saved

    try:
        import cv2
    except Exception:                       # noqa: BLE001 - Lite 无 opencv → 直接走 PyAV
        cv2 = None
    if cv2 is not None:
        cap = cv2.VideoCapture(str(src))
        if not cap.isOpened():
            raise RuntimeError(f"opencv 打不开 {src.name}")
        try:
            def _frames():
                while True:
                    ok, frame = cap.read()
                    if not ok:
                        break
                    yield frame
            _drain(_frames())
        finally:
            cap.release()
    if saved == 0:
        print("    opencv 读到 0 帧（AV1/VP9 常见）→ 改用 PyAV 软解重试")
        import av
        with av.open(str(src)) as container:
            _drain(f.to_ndarray(format="bgr24")
                   for f in container.decode(container.streams.video[0]))
    if saved == 0:
        raise RuntimeError(f"{src.name} 一帧都读不到（opencv/PyAV 两条腿都失败）")
    return saved


def run_clip_embeddings(frames_dir: Path, out_json: Path, *, device: str = "auto",
                        timeout: int = 3600) -> dict:
    """在隔离 venv 里跑 CLIP 编码子进程，返回它的 JSON（n/dists/device/ms_per_frame）。

    失败一律转成**人话异常**（缺解释器 / 缺 torch / 权重不在 / OOM），
    绝不返回空距离表 —— 空表等于「整片一镜」，会被下游当成正常结果。
    """
    py = config.clip_python()
    if not Path(py).is_file():
        raise ToolMissing(
            f"CLIP 解释器不在 {py}（生产 .venv 没有 torch，CLIP 必须跑在隔离 venv 里；"
            f"用 INSP_CLIP_PYTHON 指定，或缺省建 var/venvs/embed）")
    script = Path(__file__).resolve().parent / "clip_embed_worker.py"
    cmd = [py, str(script), "--frames-dir", str(frames_dir), "--out", str(out_json),
           "--device", device]
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", str(Path(__file__).resolve().parent.parent))
    # 与拆镜主链路同一条机队约定：后台任务钉 GPU0，别去挤 ComfyUI 用的 GPU1。
    env.setdefault("CUDA_VISIBLE_DEVICES", "0")
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, env=env)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"CLIP 编码超时（{timeout}s）：{exc}") from exc
    if p.returncode != 0 or not Path(out_json).is_file():
        detail = ""
        for line in (p.stdout or "").splitlines():
            if line.strip().startswith("{"):
                detail = line.strip()
                break
        tail = (detail or (p.stderr or "").strip().splitlines()[-1:][0]
                if (p.stderr or "").strip() else "")
        raise RuntimeError(f"CLIP 编码失败 rc={p.returncode}: {tail or p.stdout[-300:]}")
    return json.loads(Path(out_json).read_text(encoding="utf-8"))


def clip_boundaries(dists: list, *, threshold: float, interval: int,
                    total_frames: int, min_scene_len: int,
                    baseline_mult: float = 1.0,
                    baseline_window: int = 30) -> list[dict]:
    """相邻采样距离 → 切点列表 `[{frame, sec, dist, kind, width_frames}]`。

    两条判据（`baseline_mult > 1` 时才启用第二条）：
      1. **绝对下限** `d >= threshold`；
      2. **相对基线** `d >= baseline_mult × 邻域中位数`（邻域 = ±baseline_window 个采样，约 ±6s）。
    为什么需要第二条：语义距离的绝对值跟素材自己的运动量走 —— 实测同一阈值 0.02 下，
    755（实拍手持）p50=0.0246（固定阈值会把整片切碎 82 刀），而 751（慢动画）p50=0.0071。
    语义切点是**相对本片基线的离群值**，不是绝对距离。

    连续命中（相邻采样都过线）= 一次渐变过渡：整段合并成**一个**切点（取段中点），
    `kind="gradual"`，`width_frames` 记段宽 —— 否则一次 1s 叠化会被切成 10 刀
    （实测 CLIP 在叠化期间每个采样都过线）。
    """
    base_hits: list[int] = []
    for k, d in enumerate(dists):
        if k == 0 or d is None:
            continue
        if float(d) < threshold:
            continue
        if baseline_mult > 1.0:
            lo, hi = max(0, k - baseline_window), min(len(dists), k + baseline_window + 1)
            neigh = [float(dists[i]) for i in range(lo, hi)
                     if i != k and dists[i] is not None]
            if neigh:
                neigh.sort()
                med = neigh[len(neigh) // 2]
                if float(d) < baseline_mult * max(med, 1e-6):
                    continue
        base_hits.append(k)
    marks: list[dict] = []
    last = -10 ** 9
    for run in _group_runs(base_hits):
        center_k = (run[0] + run[-1] + 1) // 2
        frame = center_k * int(interval)
        if frame >= max(1, int(total_frames)):
            continue
        if (frame - last) < int(min_scene_len):
            continue
        peak = max(float(dists[k]) for k in run)
        marks.append({
            "frame": frame,
            "sec": frame,            # 调用方按 fps 换算；这里保留帧号做唯一判据
            "dist": round(peak, 6),
            "kind": "gradual" if len(run) > 1 else "hard",
            "width_frames": len(run) * int(interval),
        })
        last = frame
    return marks


def _group_runs(idx: list[int]) -> list[list[int]]:
    """把**连续**命中的采样点并成段（间隔 >1 个采样才算两刀）。"""
    runs: list[list[int]] = []
    for k in idx:
        if runs and k == runs[-1][-1] + 1:
            runs[-1].append(k)
        else:
            runs.append([k])
    return runs


def run_detect_clip(src: Path, workdir: Path, *, min_scene_len: int,
                    threshold: float | None = None,
                    sample_interval: int | None = None,
                    baseline_mult: float | None = None,
                    device: str = "auto") -> tuple[Path, Path, float]:
    """CLIP 语义通道：返回 (otio, scores_json, fps)。

    产物形状与其它腿一致（合成 OTIO + `start_sec → 距离` 的 JSON），距离表**原样落盘**
    （`clip_dists.json`，含 device/ms_per_frame/采样间隔），便于标定与复现。
    """
    require_tools("ffprobe")
    thr = config.validate_clip_distance_threshold(
        config.clip_distance_threshold() if threshold is None else threshold)
    interval = config.validate_clip_sample_interval(
        config.clip_sample_interval() if sample_interval is None else sample_interval)
    bmult = config.validate_clip_baseline_mult(
        config.clip_baseline_mult() if baseline_mult is None else baseline_mult)
    meta = RBM.probe(src)
    fps = float(meta["fps"] or 30.0)
    duration = float(meta["duration_sec"] or 0.0)
    if duration <= 0:
        raise RuntimeError(f"{src.name} 时长不可解析（ffprobe 返回 0），无法切镜")
    workdir.mkdir(parents=True, exist_ok=True)
    frames_dir = workdir / CLIP_FRAMES_SUBDIR
    t0 = time.time()
    n = extract_clip_frames(src, frames_dir, interval)
    decode_sec = time.time() - t0
    t1 = time.time()
    info = run_clip_embeddings(frames_dir, workdir / "clip_embeddings.json", device=device)
    encode_sec = time.time() - t1
    dists = info.get("dists") or []
    if len(dists) != n:
        raise RuntimeError(f"CLIP 距离表与采样帧数不一致：{len(dists)} vs {n}（不许静默截断）")
    total_frames = int(round(duration * fps))
    marks = clip_boundaries(dists, threshold=thr, interval=interval,
                            total_frames=total_frames, min_scene_len=int(min_scene_len),
                            baseline_mult=bmult)
    cuts = [m["frame"] for m in marks]
    bounds = [0] + cuts + [total_frames]
    clips = [(a / fps, b / fps) for a, b in zip(bounds, bounds[1:]) if b > a]
    if not clips:
        clips = [(0.0, duration)]
    otio = synthesize_otio(clips, fps, workdir / f"{src.stem}.otio")
    scores = {round(m["frame"] / fps, 3): round(min(1.0, m["dist"]), 4) for m in marks}
    scores_json = workdir / "scene_scores.json"
    scores_json.write_text(json.dumps({str(k): v for k, v in scores.items()}),
                           encoding="utf-8")
    (workdir / "clip_dists.json").write_text(json.dumps({
        "interval": interval, "fps": fps, "threshold": thr,
        "baseline_mult": config.clip_baseline_mult(),
        "samples": n, "frames_total": total_frames,
        "device": info.get("device"), "model": info.get("model"),
        "ms_per_frame": info.get("ms_per_frame"),
        "decode_sec": round(decode_sec, 2), "encode_sec": round(encode_sec, 2),
        "marks": [{**m, "sec": round(m["frame"] / fps, 3)} for m in marks],
        "dists": dists,
    }, ensure_ascii=False), encoding="utf-8")
    print(f"    clip: decode={decode_sec:.1f}s encode={encode_sec:.1f}s  samples={n} "
          f"interval={interval}  cuts={len(cuts)}  thr={thr}(1-cos) "
          f"baseline×{config.clip_baseline_mult():g}  "
          f"device={info.get('device')}  fps={fps:.2f}")
    return otio, scores_json, fps


# --------------------------------------------------------------------------- 通道 D：OmniShotCut
# 卡 t_31860d38。上游 OmniShotCut（Shot-Query Transformer）是六档里唯一同时给
# 「硬切 + 渐变/擦除/推移 + **转场类型标签**」的模型，也是唯一需要 CUDA 的通道。
#
# 三个结构性事实决定了这里的写法：
#   1. **依赖重**（torch + torchvision + opencv + ffmpeg-python）⇒ 跑在隔离 venv 里，
#      父进程只解析 JSON（同 CLIP 那条腿的隔离范式，生产 .venv 零新增）。
#   2. **上游把设备写死 CUDA**（engine.py:66 / :266）⇒ 我们不改 site-packages、也不改
#      vendor 里的上游副本，device 适配放在 `vendor/OmniShotCut/device_engine.py`。
#   3. **上游输出的是「段」不是「切点」**：一段非 general 的段 = 一次转场（Dissolve/Wipes/
#      Fade/Push/Zoom…），它的宽度就是转场宽度。所以镜头表 = general 段，转场带取中点做切点。
DETECTOR_OMNI = config.SCENE_DETECTOR_OMNI
#: ensemble 档（transnet_grad 为基 + CLIP 补刀投票，规则见 config 里 ENSEMBLE_* 注释）
DETECTOR_ENSEMBLE = config.SCENE_DETECTOR_ENSEMBLE
#: 上游 intra 标签 id（`omnishotcut/label_correspondence.py::unique_intra_label_mapping`）
OMNI_INTRA_GENERAL = 0
OMNI_INTRA_PADDING = 8
#: 上游 intra 标签 → 我们落库的 kind（人话，与 transnet_grad 的 hard/gradual 同域）
OMNI_TRANSITION_KINDS = {
    "Dissolve": "dissolve",
    "Fade": "fade",
    "Wipes": "wipe",
    "Push": "push",
    "Slide": "slide",
    "Zoom": "zoom",
    "Doorway": "doorway",
    "Sudden_Jump": "jump",
}
OMNI_WORKER = "omni_shotcut_worker.py"
OMNI_META_FILE = "omni_meta.json"
ENSEMBLE_META_FILE = "ensemble_meta.json"
ENSEMBLE_BASE_SUBDIR = "ensemble_base"
ENSEMBLE_CLIP_SUBDIR = "ensemble_clip"


def run_omni_inference(src: Path, out_json: Path, *, device=None, min_free_mib=None,
                       overlap=None, model_path=None, timeout=None,
                       python: str | None = None) -> dict:
    """在隔离 venv 里跑 OmniShotCut 子进程，返回它的 JSON（ranges/labels/耗时）。

    失败一律转**人话异常**（缺解释器/缺权重/CUDA 不可用/显存不足/OOM/解码失败），
    并且把子进程的结构化错误分类原样带出来 —— 绝不返回空区间表
    （空表 = 「整片一镜」，会被下游当成正常结果，是最坏的静默失败）。
    """
    py = python or config.omni_python()
    if not Path(py).is_file():
        raise ToolMissing(
            f"omni 解释器不在 {py}（生产 .venv 没有 torch；缺省复用 var/venvs/embed，"
            f"或用 INSP_OMNI_PYTHON 指到带 torch 的隔离 venv）")
    vendor = Path(config.omni_vendor_dir())
    if not (vendor / "device_engine.py").is_file():
        raise ToolMissing(f"OmniShotCut vendor 目录不完整（缺 device_engine.py）：{vendor}")
    weights = model_path or config.omni_model_path()
    if not Path(weights).is_file():
        raise ToolMissing(f"OmniShotCut 权重不在 {weights}（用 INSP_OMNI_MODEL 指定）")
    script = Path(__file__).resolve().parent / OMNI_WORKER
    cmd = [py, str(script), "--video", str(src), "--out", str(out_json),
           "--model", str(weights), "--vendor-dir", str(vendor),
           "--device", config.validate_omni_device(device or config.omni_device()),
           "--min-free-mib", str(config.validate_omni_min_free_mib(
               config.omni_min_free_mib() if min_free_mib is None else min_free_mib)),
           "--overlap", str(config.validate_omni_overlap(
               config.omni_overlap() if overlap is None else overlap))]
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", str(Path(__file__).resolve().parent.parent))
    # **不钉 CUDA_VISIBLE_DEVICES**：子进程按空闲显存自己挑卡（GPU1 常被 ComfyUI 占着），
    # 钉死某张卡会让「另一张空着却判不可用」变成常态。
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=(timeout or config.omni_timeout_sec()),
                           env=env)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"omni 推理超时（{timeout or config.omni_timeout_sec()}s）：{exc}") from exc
    if p.returncode != 0 or not Path(out_json).is_file():
        kind, detail = "unknown", ""
        for line in (p.stdout or "").splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    payload = json.loads(line)
                except ValueError:
                    continue
                if payload.get("error"):
                    kind, detail = str(payload["error"]), str(payload.get("detail") or "")
                    break
        tail = ""
        if not detail:
            stderr = (p.stderr or "").strip().splitlines()
            tail = stderr[-1] if stderr else (p.stdout or "")[-300:]
        raise RuntimeError(
            f"omni 推理失败 rc={p.returncode} [{kind}]: {detail or tail}"
            f"{'  ← 显存被别人占着时请等它腾出来，或用 --omni-device cpu 降级' if kind.startswith('cuda') else ''}")
    return json.loads(Path(out_json).read_text(encoding="utf-8"))


def _merge_frame_shots(shots: list[list[int]], min_frames: int) -> list[list[int]]:
    """把短于 `min_frames` 的段并入前一段（帧域；区间仍首尾相接）。"""
    out: list[list[int]] = []
    for s, e in shots:
        if e <= s:
            continue
        if out and ((e - s) < int(min_frames) or (out[-1][1] - out[-1][0]) < int(min_frames)):
            out[-1][1] = e
        else:
            out.append([s, e])
    if len(out) >= 2 and (out[0][1] - out[0][0]) < int(min_frames):
        out[1][0] = out[0][0]
        out.pop(0)
    return out


def omni_shots_from_segments(payload: dict, *, fps: float, min_scene_len: int,
                             total_frames: int | None = None) -> tuple[list[list[int]], list[dict]]:
    """上游段表 → (镜头区间[帧], 转场表)。

    规则（实测支撑见 `tests/artifacts/t_31860d38/omni_fixtures.json`）：
      * `general` 段 = 干净镜头；
      * 两个 general 段之间夹着的非 general 段 = **一次转场**，其宽度就是转场宽度，
        切点取转场带中点（与 transnet_grad 的渐变切点口径一致，镜头表首尾相接）；
      * `Padding` 段是模型对**尾部补黑区**的预测，直接丢；
      * 首段之前 / 末段之后的空档并进相邻镜头（片头淡入不是「切点」）；
      * 短于 `min_scene_len` 帧的碎片并进前一段（21 段 30s 素材里实测过 3 帧碎段）。
    """
    total = int(total_frames or payload.get("frames") or 0)
    ranges = payload.get("ranges") or []
    intra = payload.get("intra") or []
    labels = payload.get("intra_labels") or []
    segs: list[dict] = []
    for k, rng in enumerate(ranges):
        try:
            s, e = int(rng[0]), int(rng[1])
        except (TypeError, IndexError, ValueError):
            continue
        if e <= s:
            continue
        lbl_id = int(intra[k]) if k < len(intra) else OMNI_INTRA_GENERAL
        if lbl_id == OMNI_INTRA_PADDING:
            continue
        segs.append({"start": s, "end": min(e, total) if total else e, "intra": lbl_id,
                     "label": labels[k] if k < len(labels) else str(lbl_id)})
    if not segs:
        return ([[0, total or 0]] if total else []), []
    general = [s for s in segs if s["intra"] == OMNI_INTRA_GENERAL]
    if not general:
        # 整片都是转场段（极少见）：退化成单镜，别编造切点
        return [[0, total]], []
    shots = [[g["start"], g["end"]] for g in general]
    transitions: list[dict] = []
    for k in range(len(general) - 1):
        gap_start, gap_end = general[k]["end"], general[k + 1]["start"]
        if gap_end <= gap_start:
            continue
        band = [s for s in segs
                if s["intra"] != OMNI_INTRA_GENERAL
                and s["start"] >= gap_start and s["end"] <= gap_end]
        lbl = max(band, key=lambda s: s["end"] - s["start"])["label"] if band else None
        cut = (gap_start + gap_end) // 2
        shots[k][1] = cut
        shots[k + 1][0] = cut
        transitions.append({
            "kind": OMNI_TRANSITION_KINDS.get(str(lbl), "transition"),
            "label": lbl,
            "source": "omni",
            "channels": ["omni"],
            "start_frame": gap_start, "end_frame": gap_end - 1,
            "width_frames": gap_end - gap_start, "cut_frame": cut,
            "start_sec": round(gap_start / fps, 3), "end_sec": round(gap_end / fps, 3),
            "cut_sec": round(cut / fps, 3),
            # 上游只给 argmax，不暴露逐切点概率：宁可留 null，也不编一个置信度
            "peak": None,
        })
    if total:
        shots[0][0] = 0
        shots[-1][1] = total
    merged = _merge_frame_shots(shots, int(min_scene_len))
    # 被并进前一段的碎段，它的转场已经不是边界了 —— 一起丢掉，否则 tags.transition
    # 会挂到「不存在的切点」上（镜头表上看不出来，前端也不会报错）
    boundaries = {int(s) for s, _e in merged[1:]}
    transitions = [t for t in transitions if int(t["cut_frame"]) in boundaries]
    return merged, transitions


def preflight_omni(params: dict) -> str | None:
    """omni 开跑前预检（返回人话错误；None = 可以跑）。

    四件事一次查完，顺序按「越早越便宜」：解释器 → vendor → 权重 → 显卡/显存。
    显存取 `nvidia-smi` 的**空闲**值（不是总量）：本机 GPU1 常被 ComfyUI 吃掉 10-30GB，
    「总显存 46GB」这种结论会让第一次 OOM 发生在第 N 条资产上。
    """
    py = config.omni_python()
    if not Path(py).is_file():
        return (f"omni 解释器不在 {py}（生产 .venv 没有 torch；缺省复用 var/venvs/embed，"
                f"或用 INSP_OMNI_PYTHON 指到带 torch 的隔离 venv）")
    vendor = Path(config.omni_vendor_dir())
    if not (vendor / "device_engine.py").is_file() or not (vendor / "omnishotcut").is_dir():
        return f"OmniShotCut vendor 目录不完整（缺 device_engine.py 或 omnishotcut/）：{vendor}"
    weights = config.omni_model_path()
    if not Path(weights).is_file():
        return f"OmniShotCut 权重不在 {weights}（用 INSP_OMNI_MODEL 指定）"
    device = config.validate_omni_device(params.get("omni_device") or config.omni_device())
    if device == "cpu":
        return None
    need = config.validate_omni_min_free_mib(
        config.omni_min_free_mib() if params.get("omni_min_free_mib") is None
        else params["omni_min_free_mib"])
    try:
        from panel import detectors as _D  # 复用同一份 nvidia-smi 解析，不各写一套
        gpu = _D.gpu_state()
    except Exception as exc:                       # noqa: BLE001
        return f"读不到 GPU 状态（{type(exc).__name__}: {exc}）；要纯 CPU 跑请显式 --omni-device cpu"
    if not gpu.get("ok") or not gpu.get("gpus"):
        return (f"nvidia-smi 拿不到 GPU（{gpu.get('error') or '无输出'}）；"
                f"要纯 CPU 跑请显式 --omni-device cpu")
    if device.startswith("cuda:"):
        idx = int(device.split(":")[1])
        cand = [g for g in gpu["gpus"] if g["index"] == idx]
        if not cand:
            return f"{device} 不存在：机器上只有 {[g['index'] for g in gpu['gpus']]} 号卡"
        free = cand[0]["free_mib"]
    else:
        free = max(g["free_mib"] for g in gpu["gpus"])
    if need and free < need:
        return (f"omni 需要 ≥{need}MiB 空闲显存，当前最多 {free}MiB"
                f"（典型原因：ComfyUI 占用；等它腾出来，或显式 --omni-device cpu 降级）")
    return None


def preflight_ensemble(params: dict) -> str | None:
    """ensemble 开跑前预检：基通道（transnet_grad 双 head）与 CLIP 缺一不可。"""
    try:
        sess, _in, _one = _transnet_session()
        _oh, many = _transnet_session_heads(sess)
    except ToolMissing as exc:
        return f"ensemble 基通道不可用：{exc}"
    if not many:
        return (f"ensemble 基通道需要 TransNetV2 双 head（534 + 535），"
                f"当前 {config.transnet_model_path()} 只有单 head")
    py = config.clip_python()
    if not Path(py).is_file():
        return f"ensemble 的 CLIP 通道解释器不在 {py}（用 INSP_CLIP_PYTHON 指定）"
    if not Path(config.clip_model_dir()).is_dir():
        return f"ensemble 的 CLIP 权重目录不在 {config.clip_model_dir()}"
    return None


def run_detect_omni(src: Path, workdir: Path, *, min_scene_len: int,
                    device=None, min_free_mib=None, overlap=None,
                    model_path=None) -> tuple[Path, Path, float, Path]:
    """OmniShotCut 通道：返回 (otio, scores_json, fps, transitions_json)。

    产物与其它腿同形（合成 OTIO + 同形 scores/transition 文件），另写 `omni_meta.json`
    （设备/耗时/标签分布）便于复核。**速度与标签都是实测值，不加工。**
    """
    require_tools("ffprobe")
    meta = RBM.probe(src)
    fps = float(meta["fps"] or 30.0)
    duration = float(meta["duration_sec"] or 0.0)
    if duration <= 0:
        raise RuntimeError(f"{src.name} 时长不可解析（ffprobe 返回 0），无法切镜")
    workdir.mkdir(parents=True, exist_ok=True)
    total_frames = int(round(duration * fps))
    t0 = time.time()
    payload = run_omni_inference(src, workdir / "omni_out.json", device=device,
                                 min_free_mib=min_free_mib, overlap=overlap,
                                 model_path=model_path)
    infer_wall = time.time() - t0
    shots, transitions = omni_shots_from_segments(payload, fps=fps,
                                                  min_scene_len=min_scene_len,
                                                  total_frames=total_frames)
    if not shots:
        raise RuntimeError(f"omni 没有产出任何镜头（{src.name}）：拒绝用整片单镜冒充结果")
    clips = [(s / fps, e / fps) for s, e in shots if e > s]
    otio = synthesize_otio(clips, fps, workdir / f"{src.stem}.otio")
    # 置信度：上游不暴露逐切点概率 ⇒ 空表（`shots.confidence` 落 NULL，不编数字）
    scores_json = workdir / "scene_scores.json"
    scores_json.write_text("{}", encoding="utf-8")
    trans_json = save_transitions(workdir, transitions)
    (workdir / OMNI_META_FILE).write_text(json.dumps({
        "device": payload.get("device"), "frames": payload.get("frames"),
        "overlap": payload.get("overlap"), "load_sec": payload.get("load_sec"),
        "infer_sec": payload.get("infer_sec"), "wall_sec": round(infer_wall, 2),
        "segments_raw": len(payload.get("ranges") or []), "shots": len(clips),
        "transitions": len(transitions),
        "labels": {k: (payload.get("intra_labels") or []).count(k)
                   for k in sorted(set(payload.get("intra_labels") or []))},
        "torch": payload.get("torch"), "model": payload.get("model"),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"    omni: infer={infer_wall:.1f}s device={payload.get('device')} "
          f"frames={payload.get('frames')} segs_raw={len(payload.get('ranges') or [])} "
          f"shots={len(clips)} transitions={len(transitions)} fps={fps:.2f}")
    return otio, scores_json, fps, trans_json


# --------------------------------------------------------------------------- ensemble
# 卡 t_31860d38。**不是并集，是投票**（父卡定的取舍，别改）：
#   * 基通道 = transnet_grad（硬切召回最高：2106 92 段）；
#   * CLIP 只在「离最近基边界 > 2×采样间隔」且「素材不是静态循环类」时补刀；
#   * omni 不参与投票（与 transnet_grad 高度重叠、且在连续运镜上会误切，见 config 注释）。
# 为什么不用「多数票」：三个通道的系统性误检方向不同（CLIP 在静态循环/实拍上过切/欠切、
# omni 在运镜上误切、transnet 在照片轮播上欠切 2136:41→33），要求两票会把 CLIP 唯一的
# 增量（同构图调色）也一起投掉。


def clip_dist_summary(dists: list) -> dict:
    """相邻采样 1-cos 距离的分位数 + 「极近采样」占比（静态循环判据的原始统计量）。"""
    vals = sorted(float(d) for d in (dists or []) if d is not None)
    if not vals:
        return {"n": 0}

    def pct(p: float) -> float:
        return round(vals[min(len(vals) - 1, int(p * len(vals)))], 6)

    tiny = config.ensemble_static_loop_tiny_dist()
    return {"n": len(vals), "p50": pct(0.5), "p90": pct(0.9), "p99": pct(0.99),
            "max": round(vals[-1], 6),
            "tiny_dist": tiny,
            "tiny_frac": round(sum(1 for v in vals if v < tiny) / len(vals), 4)}


def is_static_loop(summary: dict) -> bool:
    """静态循环类素材判定：**中位距离极低** 且 **绝大多数采样几乎无变化**。

    实测（`tests/artifacts/t_31860d38/ensemble_calibration.json`）：
      873（循环动画）p50=1e-5    tiny_frac=0.957  → True
      2106（照片轮播）p50=0.002  tiny_frac=0.500  → False
      751（慢动画）  p50=0.0071 tiny_frac=0.148  → False
      755（实拍）    p50=0.0246 tiny_frac=0.057  → False
    两条判据缺一不可：只看 p50 会把「长镜头静态构图」也算进来（那种片 CLIP 本来也不出刀）；
    只看 tiny_frac 对「大量静止 + 少量真切」的照片轮播（0.50）不敏感。
    """
    if int(summary.get("n") or 0) < int(config.ENSEMBLE_STATIC_LOOP_MIN_SAMPLES):
        return False
    return (float(summary.get("p50") or 0.0) < config.ensemble_static_loop_p50()
            and float(summary.get("tiny_frac") or 0.0)
            >= config.ensemble_static_loop_tiny_frac())


def ensemble_merge_cuts(base_cuts: list[int], clip_marks: list[dict], *,
                        interval: int, gap_mult: float, static_loop: bool,
                        total_frames: int, min_scene_len: int,
                        gradual_ratio: float | None = None,
                        base_transition_count: int = 0,
                        base_bands: list[tuple[int, int]] | None = None) -> dict:
    """基边界 + CLIP 补刀 → 最终切点表（帧）+ 每一次采纳/丢弃的理由（可审计）。

    返回 `{"cuts": [...], "accepted": [...], "rejected": [...], "gap_frames": N,
           "static_loop": bool, "gradual_material": bool}`。
    `rejected` 里每条都带 reason，回执和 `ensemble_meta.json` 直接用它解释
    「为什么少了一刀/多了一刀」。

    四条抑制规则（每条都有实测反例支撑，见 `config.ENSEMBLE_*` 与
    `tests/artifacts/t_31860d38/ensemble_calibration.json`）：
      1. `out_of_range`：0 与总帧数不是合法切点；
      2. `static_loop`：静态循环素材（873）整片关掉 CLIP；
      3. `gradual_material`：**渐变型素材**（基通道转场里 gradual 占绝大多数，751）
         整片关掉 CLIP —— 见下方 `is_gradual_material` 的注释，这条是本卡实测补的，
         父卡的建议规则里没有，缺了它 751 会从 11 段变 23 段；
      4. `near_base`：离最近基边界 ≤ gap_frames 的是同一个切点被两通道各报一次。

    `near_base` 的距离是到最近的**转场带**（`base_bands`，闭区间），不是到切点：
    渐变边界的切点取带中点，带内任何位置都算「同一个边界」。
    实测依据：2106 的基切点 4661 带 4657–4666、CLIP 报 4674（差 13 帧 > 12 帧门槛），
    只比切点会误采纳这一刀（人工抽帧确认是同镜头，见 `montage_2106_ensemble_clip.jpg`）；
    按带到带算只差 8 帧，正确丢弃。
    """
    gap_frames = max(1, int(round(float(gap_mult) * max(1, int(interval)))))
    cuts = sorted({int(c) for c in base_cuts if 0 < int(c) < int(total_frames)})
    gradual_material = is_gradual_material(gradual_ratio, base_transition_count)
    bands = [(int(s), int(e)) for s, e in (base_bands or []) if int(e) >= int(s)]

    def _band_gap(frame: int) -> int:
        """到最近基边界的距离：转场带内 → 0；否则到最近带端 / 最近切点的较小值。"""
        best = min((abs(frame - c) for c in cuts), default=10 ** 9)
        for s, e in bands:
            if s <= frame <= e:
                return 0
            best = min(best, s - frame if frame < s else frame - e)
        return best

    accepted: list[dict] = []
    rejected: list[dict] = []
    for mark in clip_marks or []:
        try:
            frame = int(mark.get("frame"))
        except (TypeError, ValueError):
            continue
        if frame <= 0 or frame >= int(total_frames):
            rejected.append({"frame": frame, "reason": "out_of_range"})
            continue
        if static_loop:
            rejected.append({"frame": frame, "reason": "static_loop",
                             "dist": mark.get("dist")})
            continue
        if gradual_material:
            rejected.append({"frame": frame, "reason": "gradual_material",
                             "dist": mark.get("dist")})
            continue
        gap = _band_gap(frame)
        if gap <= gap_frames:
            rejected.append({"frame": frame, "reason": "near_base", "gap_frames": gap,
                             "dist": mark.get("dist")})
            continue
        cuts.append(frame)
        cuts.sort()
        accepted.append({"frame": frame, "dist": mark.get("dist"),
                         "kind": mark.get("kind"), "gap_frames": gap})
    # 碎镜下限：与 transnet_cut_frames 同一口径（按帧间隔丢近邻）
    final: list[int] = []
    for c in sorted(set(cuts)):
        if final and c - final[-1] < int(min_scene_len):
            continue
        final.append(c)
    return {"cuts": final, "accepted": accepted, "rejected": rejected,
            "gap_frames": gap_frames, "static_loop": bool(static_loop),
            "gradual_material": gradual_material}


def is_gradual_material(gradual_ratio: float | None, transition_count: int) -> bool:
    """「渐变型素材」判定：基通道报的转场里 gradual 占绝大多数。

    为什么需要这一条（**本卡实测补的，父卡建议规则里没有**）
    ----------------------------------------------------
    751（「Eve Album Smile Teaser」）整片就是同构图明暗渐变：基通道 transnet_grad 报
    10 个转场、**全部是 gradual**（9–23 帧宽的渐变带）。按父卡规则（只有 near_base +
    静态循环两条抑制），CLIP 在这条片上报的 16 刀里 12 刀被采纳 → 23 段，而真值是 11 段。
    人工抽帧判读（`tests/artifacts/t_31860d38/montage_751_ensemble_clip.jpg`）确认那 12 刀
    **全部是同镜头内云雾/光效漂移**，没有一刀是真切点 —— 因为「整片都在渐变」的素材，
    语义空间本来就是连续变化的，CLIP 的相邻距离必然一路上报。

    判据本身用基通道的**转场形态分布**，不用 CLIP 的绝对距离（实测两边数值重叠：
    751 误检 0.023–0.180 vs recolor_carousel 真边界 0.016–0.077，无法用阈值分开）：
      * 751：10/10 gradual（1.0）→ 抑制；
      * 755：1/24 gradual（0.04）→ 放行；
      * 2106：85/85 hard（0.0）→ 放行；
      * 2136：0 转场 → 放行（`recolor_carousel` 也是 2 个 hard → 放行，CLIP 的增量保住）。

    `transition_count < ENSEMBLE_GRADUAL_MIN_TRANSITIONS` 时不判（2 个转场里 2 个渐变
    可能只是巧合，统计量不可靠）。
    """
    if gradual_ratio is None:
        return False
    if int(transition_count) < int(config.ENSEMBLE_GRADUAL_MIN_TRANSITIONS):
        return False
    return float(gradual_ratio) >= config.ensemble_gradual_ratio()


def run_detect_ensemble(src: Path, workdir: Path, *, min_scene_len: int,
                        transnet_threshold=None, transnet_model=None,
                        transnet_grad_threshold=None, transnet_grad_min_frames=None,
                        clip_sample_interval=None, clip_distance_threshold=None,
                        clip_baseline_mult=None, clip_device: str = "auto",
                        gap_mult=None) -> tuple[Path, Path, float, Path]:
    """ensemble 档：transnet_grad 打底 + CLIP 有条件补刀。返回 (otio, scores, fps, transitions)。

    产物形状与其它腿一致，另写 `ensemble_meta.json` 记录每个 CLIP 候选的采纳/丢弃理由。
    子通道各写自己的子目录（`ensemble_base/`、`ensemble_clip/`）：它们的 OTIO/scores
    同名，混在一个目录里会互相覆盖，表现为「换了档位但边界没变」这种最难查的假绿。
    """
    workdir = Path(workdir)
    base_dir = workdir / ENSEMBLE_BASE_SUBDIR
    clip_dir = workdir / ENSEMBLE_CLIP_SUBDIR
    req = config.validate_clip_sample_interval(
        config.clip_sample_interval() if clip_sample_interval is None else clip_sample_interval)
    t0 = time.time()
    base_otio, _base_scores_json, fps, _base_tr = run_detect_transnet_grad(
        src, base_dir, min_scene_len=min_scene_len, threshold=transnet_threshold,
        model_path=transnet_model, grad_threshold=transnet_grad_threshold,
        min_grad_frames=transnet_grad_min_frames)
    base_shots, _ = parse_otio(base_otio)
    base_transitions = load_transitions(base_dir)
    for tr in base_transitions:
        tr.setdefault("channels", ["transnet_grad"])
    base_sec = time.time() - t0

    t1 = time.time()
    clip_otio, _clip_scores_json, _clip_fps = run_detect_clip(
        src, clip_dir, min_scene_len=min_scene_len, threshold=clip_distance_threshold,
        sample_interval=req, baseline_mult=clip_baseline_mult, device=clip_device)
    clip_sec = time.time() - t1
    clip_meta = json.loads((clip_dir / "clip_dists.json").read_text(encoding="utf-8"))
    clip_marks = clip_meta.get("marks") or []
    summary = clip_dist_summary(clip_meta.get("dists") or [])
    static_loop = is_static_loop(summary)

    total_frames = int(clip_meta.get("frames_total") or round(
        float(RBM.probe(src)["duration_sec"] or 0.0) * fps))
    base_cuts = [int(round(st * fps)) for st, _en in base_shots[1:]]
    # 渐变型素材判据的输入：基通道转场里 gradual 占多少（见 is_gradual_material 注释）
    base_kinds = [str(t.get("kind") or "") for t in base_transitions]
    gradual_ratio = (sum(1 for k in base_kinds if k == "gradual") / len(base_kinds)
                     if base_kinds else None)
    base_bands = [(int(t["start_frame"]), int(t["end_frame"])) for t in base_transitions
                  if t.get("start_frame") is not None and t.get("end_frame") is not None]
    merged = ensemble_merge_cuts(
        base_cuts, clip_marks, interval=req,
        gap_mult=(config.ensemble_clip_gap_mult() if gap_mult is None else gap_mult),
        static_loop=static_loop, total_frames=total_frames,
        min_scene_len=int(min_scene_len), gradual_ratio=gradual_ratio,
        base_transition_count=len(base_kinds), base_bands=base_bands)

    bounds = [0] + [c for c in merged["cuts"] if 0 < c < total_frames] + [total_frames]
    clips = [(a / fps, b / fps) for a, b in zip(bounds, bounds[1:]) if b > a]
    if not clips:
        clips = [(0.0, total_frames / fps)]
    workdir.mkdir(parents=True, exist_ok=True)
    otio = synthesize_otio(clips, fps, workdir / f"{src.stem}.otio")
    # 置信度：基边界用 534/535 的实测 logit；CLIP 补刀用该切点的实测 1-cos 距离
    base_conf = load_scene_scores(_base_scores_json)
    scores: dict[float, float] = dict(base_conf)
    transitions = list(base_transitions)
    for acc in merged["accepted"]:
        sec = round(acc["frame"] / fps, 3)
        kind = "gradual" if acc.get("kind") == "gradual" else "hard"
        scores[sec] = round(float(acc.get("dist") or 0.0), 4)
        transitions.append({
            "kind": kind, "source": "clip", "channels": ["clip"],
            "cut_frame": acc["frame"], "cut_sec": sec,
            "start_frame": acc["frame"], "end_frame": acc["frame"],
            "width_frames": int(req), "start_sec": sec, "end_sec": sec,
            "peak": round(float(acc.get("dist") or 0.0), 6),
            "dist": round(float(acc.get("dist") or 0.0), 6),
        })
    scores_json = workdir / "scene_scores.json"
    scores_json.write_text(json.dumps({str(k): v for k, v in scores.items()},
                                      ensure_ascii=False), encoding="utf-8")
    transitions.sort(key=lambda t: float(t.get("cut_sec") or 0.0))
    trans_json = save_transitions(workdir, transitions)
    (workdir / ENSEMBLE_META_FILE).write_text(json.dumps({
        "base_channel": config.ENSEMBLE_BASE_CHANNEL,
        "base_cuts": base_cuts, "base_shots": len(base_shots),
        "clip_marks": [{"frame": m.get("frame"), "dist": m.get("dist"),
                        "kind": m.get("kind")} for m in clip_marks],
        "clip_summary": summary, "static_loop": static_loop,
        "gradual_ratio": None if gradual_ratio is None else round(gradual_ratio, 4),
        "gradual_material": merged["gradual_material"],
        "base_transitions": len(base_kinds),
        "gap_frames": merged["gap_frames"], "interval": int(req),
        "gap_mult": float(config.ensemble_clip_gap_mult() if gap_mult is None else gap_mult),
        "accepted": merged["accepted"], "rejected": merged["rejected"],
        "final_cuts": merged["cuts"], "shots": len(clips),
        "seconds": {"base": round(base_sec, 1), "clip": round(clip_sec, 1)},
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"    ensemble: base={len(base_shots)}段/{base_sec:.1f}s "
          f"clip={len(clip_marks)}候选/{clip_sec:.1f}s → 采纳 {len(merged['accepted'])} "
          f"（丢弃 near_base {sum(1 for r in merged['rejected'] if r['reason'] == 'near_base')}"
          f" / static_loop {sum(1 for r in merged['rejected'] if r['reason'] == 'static_loop')}"
          f"，static_loop={static_loop}）→ {len(clips)} 段")
    return otio, scores_json, fps, trans_json


def load_scene_scores(scores_json: Path) -> dict[float, float]:
    """兜底腿的置信度表：start_sec -> scene score（0..1，实测）。文件缺失 → 空表。"""
    try:
        raw = json.loads(scores_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {float(k): float(v) for k, v in raw.items()}


def _run_ffmpeg_text(bin_name: str, args: list[str]) -> str:
    """跑 ffmpeg 并取 stdout。缺二进制 → ToolMissing（人话）；失败 → RuntimeError 带尾部日志。"""
    try:
        p = subprocess.run([bin_name, *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=3600,
                           env=subprocess_env())
    except FileNotFoundError as exc:
        raise ToolMissing(f"缺系统工具 {bin_name}（Lite 镜像需要 ffmpeg/ffprobe）") from exc
    if p.returncode != 0:
        tail = "\n".join((p.stderr or "").strip().splitlines()[-4:])
        raise RuntimeError(f"{bin_name} 失败 rc={p.returncode}: {tail}")
    return p.stdout or ""


def _sec(rt: dict | None) -> float:
    if not rt:
        return 0.0
    return float(rt.get("value", 0)) / float(rt.get("rate", 1) or 1)


def parse_otio(path: Path) -> tuple[list[tuple[float, float]], float]:
    """返回 ([(start, end), ...] 按时间排序, fps)"""
    d = json.loads(path.read_text(encoding="utf-8"))
    fps = float((d.get("global_start_time") or {}).get("rate") or 30.0)
    clips: list[tuple[float, float]] = []
    for track in (d.get("tracks") or {}).get("children") or []:
        kind = track.get("kind")
        name = str(track.get("name", "")).lower()
        if kind != "Video" and not name.startswith("video"):
            continue
        for c in track.get("children") or []:
            sr = c.get("source_range") or {}
            st = _sec(sr.get("start_time"))
            du = _sec(sr.get("duration"))
            if du <= 0:
                continue
            clips.append((round(st, 3), round(st + du, 3)))
    clips.sort(key=lambda x: x[0])
    return clips, fps


def load_content_val(stats_csv: Path) -> dict[int, float]:
    """frame_number -> content_val（切点强度 0..~100+）"""
    import csv
    out: dict[int, float] = {}
    if not stats_csv.exists():
        return out
    with stats_csv.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                out[int(row["Frame Number"])] = float(row.get("content_val") or 0.0)
            except (KeyError, TypeError, ValueError):
                continue
    return out


def confidence_for(start_sec: float, fps: float, vals: dict[int, float]) -> float | None:
    if not vals:
        return None
    frame = int(round(start_sec * fps))
    # 切点可能落在 ±1 帧，取邻域最大值更稳
    cand = [vals[f] for f in (frame - 1, frame, frame + 1) if f in vals]
    if not cand:
        return None
    return round(min(1.0, max(cand) / 100.0), 4)


# --------------------------------------------------------------------------- keyframes
def extract_frames(src: Path, asset_id: int, shots: list[tuple[float, float]],
                   duration: float, enabled: bool, *, anchor: str | None = None,
                   kf_dir: Path | None = None, th_dir: Path | None = None,
                   stored_kf_dir: Path | None = None,
                   stored_th_dir: Path | None = None,
                   probe_sec: float | None = None,
                   black_range: float | None = None,
                   visible_luma: float | None = None,
                   cover_median_ratio: float | None = None,
                   cover_median_samples: int | None = None,
                   ) -> tuple[list[str | None], list[str | None]]:
    """逐镜抽关键帧 + 缩略图。

    * `anchor`：'in' 取镜头入点（= start_sec），'mid' 取中点（历史口径）。
      缺省走 `config.keyframe_anchor()`，全库统一口径。
    * `probe_sec` / `black_range`：**缩略图**防黑探测的 N（秒）与近黑阈值
      （卡 t_d701d644）。缺省走 config/env；0 = 关闭探测（退回纯入点口径）。
    * `kf_dir` / `th_dir`：**写到哪**（可指向 staging 目录，末尾按资产原子换入）。
    * `stored_kf_dir` / `stored_th_dir`：**库里记哪**。两者分开是为了「先写到新目录、
      再换入正式路径」，库里记的永远是正式路径（面板/切刀读的都是它）。

    口径（chief 2026-11-04 定，A1）：
    * **关键帧永远守入点**，一帧都不许挪 —— 它是时间轴预览与剪辑的取帧依据；
    * **缩略图**入点近黑就向后探，上限「入点 + N 秒」，可越过本镜中点与镜尾；
    * **拆镜时间轴不动**：库里 `shots.start_sec` 仍是切点，实际取帧时刻只落日志。
    """
    anchor = config.validate_keyframe_anchor(
        config.keyframe_anchor() if anchor is None else anchor)
    psec = (config.thumb_black_probe_sec() if probe_sec is None
            else config.validate_black_probe_sec(probe_sec))
    thr = (config.thumb_black_range() if black_range is None
           else config.validate_black_range(black_range))
    luma = (config.thumb_black_visible_luma() if visible_luma is None
            else config.validate_black_visible_luma(visible_luma))
    # 卡 t_6559316d：封面合格线 = ratio × 该素材全片中位 YAVG。中位是**全片属性**，
    # 一支片只算一次（`cached_median_luma` 落 json 缓存，冷层重跑时直接命中）。
    ratio = (config.thumb_cover_median_ratio() if cover_median_ratio is None
             else config.validate_cover_median_ratio(cover_median_ratio))
    samples = (config.thumb_cover_median_samples() if cover_median_samples is None
               else config.validate_cover_median_samples(cover_median_samples))
    write_kf = Path(kf_dir) if kf_dir else KEYFRAME_ROOT / str(asset_id)
    write_th = Path(th_dir) if th_dir else THUMB_ROOT / str(asset_id)
    rec_kf = Path(stored_kf_dir) if stored_kf_dir else write_kf
    rec_th = Path(stored_th_dir) if stored_th_dir else write_th
    if not enabled:
        return [None] * len(shots), [None] * len(shots)
    require_tools("ffmpeg")
    baseline, baseline_src = ((None, "probe_disabled") if psec <= 0 else
                              (KF.cached_median_luma(src, samples=samples)
                               if ratio > 0 else (None, "disabled")))
    if ratio > 0 and psec > 0:
        print(f"    封面亮度基线: 中位 YAVG={baseline}（{baseline_src}）"
              f" ⇒ 门槛 {None if not baseline else round(ratio * baseline, 1)}"
              f"（{ratio}×中位）")
    write_kf.mkdir(parents=True, exist_ok=True)
    write_th.mkdir(parents=True, exist_ok=True)

    k_paths: list[str | None] = []
    t_paths: list[str | None] = []
    counts = {"entry_ok": 0, "shifted": 0, "no_visible": 0,
              "probe_disabled": 0, "probe_failed": 0, "thumb_missing": 0}
    #: 原生模式（KEYFRAME_LONG_SIDE=0）下 kscale 是 `null`：直通，不缩放。
    kscale = KF.scale_filter(KEYFRAME_LONG_SIDE)
    tscale = KF.thumb_filter()
    fc = f"[0:v]split=2[a][b];[a]{kscale}[k];[b]{tscale}[t]"

    for i, (st, en) in enumerate(shots):
        # 关键帧取帧时刻：永远 = 锚点（入点），不参与防黑探测。
        t = KF.anchor_time(st, en, anchor, duration)
        kf = write_kf / f"{i}.jpg"
        th = write_th / f"{i}.jpg"
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-ss", f"{t:.3f}", "-i", str(src),
            "-filter_complex", fc,
            "-map", "[k]", "-frames:v", "1", "-q:v", "4", "-y", str(kf),
            "-map", "[t]", "-frames:v", "1", "-q:v", "5", "-y", str(th),
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120, env=subprocess_env())
        ok = p.returncode == 0 and kf.exists() and kf.stat().st_size > 0
        k_paths.append(str(rec_kf / f"{i}.jpg") if ok else None)
        thumb_ok = ok and th.exists() and th.stat().st_size > 0
        if thumb_ok:
            # 缩略图：入点不合格就向后探（可越过镜尾），关键帧不动。
            choice = KF.ensure_visible_thumb(src, th, t, probe_sec=psec,
                                             min_range=thr, visible_luma=luma,
                                             duration=duration,
                                             baseline_luma=baseline,
                                             median_ratio=ratio,
                                             fallback_best=True)
            counts[choice.reason] = counts.get(choice.reason, 0) + 1
            if choice.reason == "shifted":
                print(f"    thumb[{i}] shifted: 入点 {choice.anchor_time:.3f}s → "
                      f"{choice.time:.3f}s (+{choice.offset_sec:.3f}s) "
                      f"range {choice.entry_range}→{choice.written_range} "
                      f"yavg {choice.written_yavg}（门槛 {choice.min_yavg}）")
            elif choice.reason == "no_visible":
                print(f"    thumb[{i}] no_visible: 60s 内无合格帧，取窗口最亮 "
                      f"YAVG={choice.written_yavg or choice.best_yavg} "
                      f"@ {choice.time:.3f}s（中位 {choice.baseline_yavg}，"
                      f"门槛 {choice.min_yavg}）")
        t_paths.append(str(rec_th / f"{i}.jpg") if thumb_ok else None)
        if (i + 1) % 100 == 0:
            print(f"    keyframes: {i + 1}/{len(shots)}")
    print(f"    缩略图防黑探测(N={psec}s, 阈值={thr}): "
          f"entry_ok={counts['entry_ok']} shifted={counts['shifted']} "
          f"no_visible={counts['no_visible']} probe_failed={counts['probe_failed']} "
          f"probe_disabled={counts['probe_disabled']}")
    return k_paths, t_paths


# --------------------------------------------------------------------------- fingerprint
def build_fingerprint(otio_path: Path, asset_id: int, src: Path) -> Path | None:
    """节奏指纹（纯 stdlib 的 rhythm_fingerprint.py）。

    Lite 定位：指纹是「锦上添花」—— 解释器/脚本缺失或运行失败时**只警告并返回 None**，
    镜头与关键帧这些可浏览产物不受牵连；库里如实留 NULL，不伪造。
    """
    FINGERPRINT_ROOT.mkdir(parents=True, exist_ok=True)
    out = FINGERPRINT_ROOT / f"{asset_id}.json"
    try:
        p = subprocess.run(
            [script_python(), str(RHYTHM), str(otio_path), "-o", str(out)],
            capture_output=True, text=True, timeout=300, env=subprocess_env(),
        )
    except (FileNotFoundError, OSError) as exc:
        print(f"    fingerprint: 跳过（无法启动解释器: {exc}）", file=sys.stderr)
        return None
    if p.returncode != 0:
        print(f"    fingerprint: 跳过（rc={p.returncode}: {(p.stderr or '')[-200:]}）",
              file=sys.stderr)
        return None
    fp = json.loads(out.read_text(encoding="utf-8"))
    # 统一别名：卡片验收口径用 asl_mean，工具原生字段是 asl_mean_sec，两个都留
    fp["asl_mean"] = fp.get("asl_mean_sec")
    fp["asset_id"] = asset_id
    fp["source_file"] = str(src)
    fp["otio"] = str(otio_path)
    out.write_text(json.dumps(fp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


# --------------------------------------------------------------------------- motion
def measure_motion(src: Path, shots: list[tuple[float, float]]) -> list[tuple[float | None, str]]:
    """对整片跑一遍逐帧差分，再按镜头区间取中位数 → [(motion_value, motion_band), ...]

    红线：运动量是 ffmpeg 算的，**不经过模型**。模型只判运镜类型，然后由
    vendor/reelbench/gates.py 拿这个实测值对账。

    实测不了（缺阈值标定文件 / ffmpeg 解码失败）时返回 (None, 'unverified')：
    库层语义就是「没测不许当 static 用」，绝不用假值凑数。
    """
    try:
        thresholds = RBM.load_thresholds()
    except RBM.MotionError as exc:
        print(f"    motion: 跳过（{exc}）→ 全部镜头记 unverified", file=sys.stderr)
        return [(None, RBM.BAND_UNVERIFIED)] * len(shots)
    try:
        t0 = time.time()
        track = RBM.motion_track(src, float(thresholds["hz"]))
    except RBM.MotionError as exc:
        print(f"    motion: 实测失败（{exc}）→ 全部镜头记 unverified", file=sys.stderr)
        return [(None, RBM.BAND_UNVERIFIED)] * len(shots)
    out: list[tuple[float | None, str]] = []
    for st, en in shots:
        value = RBM.median_motion(track, st, en)
        out.append((value, RBM.band_of(value, en - st, thresholds)))
    print(f"    motion: {len(track)} 采样点 @ {thresholds['hz']}Hz  "
          f"still_max={thresholds['still_max']} strong_min={thresholds['strong_min']}  "
          f"({time.time() - t0:.1f}s)")
    return out


def band_counts(bands: list[str]) -> dict:
    """分档计数（固定键序，便于贴进验收日志）。"""
    out = {b: 0 for b in RBM.BANDS}
    for b in bands:
        out[b] = out.get(b, 0) + 1
    return out


def _source_path(asset_id: int, local_path: str | None) -> Path | None:
    """原片路径解析：本地有就直接用，冷层（已搬去夸克）则从 AList 落地到缓存。

    拆镜/运动量要逐帧读视频字节流，必须拿到真实本地文件；冷层资产由
    `media.resolve_media` 负责按需落地（带 flock 去重与缓存上限），本函数只做兜底判定。
    """
    if local_path and Path(local_path).is_file():
        return Path(local_path)
    try:
        return media.local_source(asset_id)
    except media.MediaUnavailable:
        return None


def refresh_motion(conn, asset_id: int) -> dict:
    """只重算运动量（不重拆镜、不重抽帧）。给存量镜头补 motion_value/motion_band 用。"""
    with conn.cursor() as cur:
        cur.execute("SELECT local_path, quality_status FROM assets WHERE id = %s", (asset_id,))
        row = cur.fetchone()
        if not row:
            raise SystemExit(f"asset {asset_id} 不存在")
        local_path, quality = row
        if quality not in ("accepted", "duplicate"):
            conn.rollback()
            return {"asset_id": asset_id, "status": "skipped", "reason": f"quality_status={quality}"}
        cur.execute("SELECT idx, start_sec, end_sec FROM shots WHERE asset_id = %s ORDER BY idx",
                    (asset_id,))
        rows = cur.fetchall()
    # 读完立刻交卷：下面的 ffmpeg 逐帧差分要跑几十秒到几分钟，不能占着事务
    close_read_txn(conn)
    if not rows:
        return {"asset_id": asset_id, "status": "skipped", "reason": "没有镜头"}

    src = _source_path(asset_id, local_path)
    if src is None:
        return {"asset_id": asset_id, "status": "error", "reason": f"原片不可用: {local_path}"}

    t0 = time.time()
    thresholds = RBM.load_thresholds()
    track = RBM.motion_track(src, float(thresholds["hz"]))
    updates = []
    for idx, st, en in rows:
        value = RBM.median_motion(track, float(st), float(en))
        band = RBM.band_of(value, float(en) - float(st), thresholds)
        updates.append((value, band, asset_id, idx))
    with conn.cursor() as cur:
        cur.executemany("UPDATE shots SET motion_value = %s, motion_band = %s "
                        "WHERE asset_id = %s AND idx = %s", updates)
    conn.commit()
    return {
        "asset_id": asset_id,
        "status": "ok",
        "shots": len(updates),
        "motion_bands": band_counts([u[1] for u in updates]),
        "elapsed_sec": round(time.time() - t0, 1),
    }


# --------------------------------------------------------------------------- main work
INSERT_SQL_COLUMNS = (
    "asset_id", "idx", "start_sec", "end_sec", "keyframe_path", "thumb_path",
    "detector", "confidence", "tags", "motion_value", "motion_band",
) + SH.INHERIT_COLUMNS
# jsonb 列要显式 cast（psycopg 传的是 json.dumps 出来的字符串）
_JSONB_COLUMNS = {"tags", "dominant_colors"}
INSERT_SQL = (
    "INSERT INTO shots (" + ", ".join(INSERT_SQL_COLUMNS) + ")\nVALUES ("
    + ", ".join("%s::jsonb" if c in _JSONB_COLUMNS else "%s" for c in INSERT_SQL_COLUMNS)
    + ")"
)


def _sql_value(col: str, value):
    """把 Python 值转成 COPY 用的参数值（jsonb 列转 JSON 字符串）。"""
    if col in _JSONB_COLUMNS and value is not None and not isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, default=str)
    return value


def fetch_old_shot_rows(conn, asset_id: int) -> list[dict]:
    """读出本资产**当前**的镜头行（含衍生数据），供继承用。

    必须在 `DELETE FROM shots` 之前调用 —— 旧行一删，衍生数据就没有第二个副本了。
    """
    cols = ", ".join(SH.INHERIT_COLUMNS)
    with conn.cursor() as cur:
        cur.execute(f"SELECT shot_id, idx, start_sec, end_sec, tags, keyframe_path, detector, {cols} "
                    f"FROM shots WHERE asset_id = %s ORDER BY idx", (asset_id,))
        names = [d.name for d in cur.description]
        rows = [dict(zip(names, r)) for r in cur.fetchall()]
    return rows


def can_inherit(old_rows: list[dict], detector: str) -> bool:
    """跨检测器**不继承**（卡 t_91dd2e21 实测教训）。

    不同算法算出的边界不是同一个坐标系：2106 从 adaptive 的 6 段重拆成 transnet 的 92 段后，
    每段都按「时间重叠」命中某个旧镜，于是 92 张不同的照片全继承了旧镜中点那一帧的 AI 标签
    （实测 92/92 都写着「女子手持黄色花朵…」），而且 `schema_version` 一起被继承成 2 ⇒
    打标器再也不会重打它们。搬错的标签比空标签更害人，所以这条边界必须由代码挡。
    """
    if not old_rows:
        return False
    return not ({r.get("detector") for r in old_rows} - {detector})


#: 与「描述画面内容」无关、只描述时间轴的 tags 键。锚点换过时这些照搬不误。
ANCHOR_AGNOSTIC_TAG_KEYS = SH.TIMELINE_TAG_KEYS


def anchor_changed(old_rows: list[dict]) -> bool:
    """旧镜的衍生数据是不是照**另一帧**写的（卡：重切后描述不对）。

    判据是 keyframe 文件的 mtime 与 `tagged_at` 的先后：标签写完之后关键帧文件又被重抽过
    ⇒ 标签描述的那一帧已经不在盘上了。只看**事实**（文件被改过），不猜口径 ——
    避免「口径没变但帧被重抽」漏判。

    为什么必须挡：换锚点（mid→in）重切时新镜区间常常与旧镜**完全相同**（`match_shots`
    判 exact），而画面闸只挂在 overlap 分支上 ⇒ 标签整行原样搬到一帧完全不同的画面上，
    `schema_version` 一起搬成 2 ⇒ 打标器永不重打。实测 836 个重切资产、189,128 条命中。
    """
    for row in old_rows:
        kf = row.get("keyframe_path")
        tagged_at = row.get("tagged_at")
        if not kf or tagged_at is None:
            continue
        try:
            mtime = Path(kf).stat().st_mtime
        except OSError:
            continue
        if mtime > tagged_at.timestamp() + 1:
            return True
    return False


def asset_meta_columns(conn, asset_id: int) -> dict:
    """读资产的分类元数据（subject_class / subject_subclass / media_type）。

    **必须容忍列不存在**：这三列来自 schema/006_data_layer.sql，而迁移是另一张卡的事，
    可能还没落库。硬 SELECT 它们会让拆镜整体失败（实测报 `UndefinedColumn: column
    "subject_class" does not exist`，3+ 条视频的拆镜白跑）。分类只是「镜头 tags 的继承值」，
    列不在就退化成空分类继续拆镜 —— 拆镜本身与分类无关，不该被它拖死。
    """
    base = {"local_path": None, "duration_sec": None, "quality_status": None,
            "subject_class": None, "subject_subclass": None, "media_type": None}
    with conn.cursor() as cur:
        try:
            cur.execute("SELECT local_path, duration_sec, quality_status, "
                        "subject_class, subject_subclass, media_type "
                        "FROM assets WHERE id = %s", (asset_id,))
            row = cur.fetchone()
        except Exception:      # UndefinedColumn → 006 未迁移，退回基础列
            conn.rollback()
            cur.execute("SELECT local_path, duration_sec, quality_status "
                        "FROM assets WHERE id = %s", (asset_id,))
            row = cur.fetchone()
            if row:
                row = tuple(row) + (None, None, None)
    if not row:
        return {}
    return dict(zip(base.keys(), row))


# --------------------------------------------------------------------------- 产物换入
def swap_asset_dirs(asset_id: int, staged: Path, final: Path,
                    backup: Path) -> Path | None:
    """把 `staged/<id>` 换入 `final/<id>`，旧目录 mv 到 `backup/<id>`（同盘 rename，秒级）。

    为什么要换入而不是原地覆写：
    * 原地覆写会把旧文件按 inode 覆盖掉 —— 任何硬链接快照（`cp -al`）会被一起改写，
      那份「备份」等于假的；
    * 换入是 rename，旧目录整体留着，回滚就是再 rename 回来（不重抽 22GB）。
    为什么按资产换、不整库换：面板 :3920 在线，整库换会让没跑到的资产瞬间 404。
    按资产换的窗口只有两次 rename 之间（微秒级），且新目录里的文件在换入前已全部落盘。
    返回旧目录被挪到的备份路径（None = 该资产原本没有目录）。
    """
    src = Path(staged) / str(asset_id)
    dst = Path(final) / str(asset_id)
    if not src.is_dir():
        return None
    Path(final).mkdir(parents=True, exist_ok=True)
    saved: Path | None = None
    if dst.exists():
        Path(backup).mkdir(parents=True, exist_ok=True)
        saved = Path(backup) / str(asset_id)
        if saved.exists():   # 上一轮已备份过 → 加时间戳，绝不覆盖上一份
            saved = Path(backup) / f"{asset_id}.{int(time.time())}"
        dst.rename(saved)
    src.rename(dst)
    return saved


def restore_asset_dirs(asset_id: int, final: Path, saved: Path | None) -> None:
    """换入后 DB 写失败 → 把旧目录换回来（不留「新文件 + 旧镜头」的错位）。"""
    dst = Path(final) / str(asset_id)
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    if saved and Path(saved).exists():
        Path(saved).rename(dst)


# --------------------------------------------------------------------------- journal
def journal_default_path() -> Path:
    return WORK_ROOT / "work" / "scene_journal.jsonl"


def journal_load(path: Path) -> dict[int, dict]:
    """读断点 journal（同一资产以最后一条为准）。坏行跳过，不因为一行脏数据整轮不跑。"""
    out: dict[int, dict] = {}
    p = Path(path)
    if not p.is_file():
        return out
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        try:
            out[int(rec["asset_id"])] = rec
        except (KeyError, TypeError, ValueError):
            continue
    return out


def journal_append(path: Path, rec: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def journal_entry_ok(conn, asset_id: int, rec: dict, p_hash: str) -> bool:
    """断点判据**钉在产出物上**：库里的镜头数 / 非空关键帧数 / 首末关键帧文件在盘上。

    只看「已出队」或「journal 写过一行」是不够的：跑到一半被杀时 journal 可能已写、
    DB 却回滚了。这里三项全对才算这个资产完成。
    """
    if rec.get("params_hash") != p_hash or rec.get("status") != "ok":
        return False
    try:
        want_shots = int(rec.get("shots", -1))
        want_kf = int(rec.get("keyframes", -1))
    except (TypeError, ValueError):
        return False
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*), count(keyframe_path), min(keyframe_path), max(keyframe_path) "
            "FROM shots WHERE asset_id = %s", (asset_id,))
        n, nkf, first, last = cur.fetchone()
    conn.rollback()          # 只读判定，立刻交卷（别把事务挂到下一个资产）
    if int(n) != want_shots or int(nkf) != want_kf:
        return False
    return all(Path(p).is_file() for p in (first, last) if p)


# --------------------------------------------------------------------------- 单实例锁
#: 抢锁轮询步长（秒）。只用于 `wait_sec > 0` 的等待路径。
LOCK_POLL_INTERVAL_SEC = 0.2


def acquire_single_instance_lock(path: Path, wait_sec: float = 0.0):
    """flock 单实例锁。拿到返回文件句柄（调用方持有到进程退出），拿不到返回 None。

    `wait_sec`（卡 t_d70fa768）：0 = 立刻失败（人工 CLI 的既有语义：有人在跑就报错退出）；
    >0 = 最多等这么久再放弃。队列模式下必须等待 —— `batch_worker` 允许同时跑多个进程，
    抢不到锁就退出会被上游当成「拆镜失败」，把条目判 failed（实测 5 job × 2 worker 必红）。
    等待期间**始终**只持一把锁（非阻塞轮询），绝不出现两个 scene_worker 同时写库。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fh = p.open("a+")
    deadline = time.monotonic() + max(0.0, float(wait_sec or 0.0))
    while True:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= deadline:
                fh.close()
                return None
            time.sleep(LOCK_POLL_INTERVAL_SEC)
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()} {datetime.now(timezone.utc).isoformat()}\n")
    fh.flush()
    return fh


def process_asset(conn, asset_id: int, *, skip_keyframes: bool = False,
                  skip_motion: bool = False, params: dict | None = None,
                  detect_cache: Path | None = None, staging: Path | None = None,
                  backup: Path | None = None, inherit: bool = True) -> dict:
    params = params or resolve_params()
    meta = asset_meta_columns(conn, asset_id)
    if not meta:
        raise SystemExit(f"asset {asset_id} 不存在")
    local_path = meta["local_path"]
    duration = meta["duration_sec"]
    quality = meta["quality_status"]
    subj, subj_sub, media = meta["subject_class"], meta["subject_subclass"], meta["media_type"]
    if quality != "accepted":
        conn.rollback()
        return {"asset_id": asset_id, "status": "skipped", "reason": f"quality_status={quality}"}
    src = _source_path(asset_id, local_path)
    if src is None:
        conn.rollback()
        return {"asset_id": asset_id, "status": "error", "reason": f"原片不可用: {local_path}"}

    # 读完立刻交卷：下面 scenedetect / 抽帧 / 运动量是三段分钟级子进程，
    # 一条事务从上持到下会把 DDL 和面板查询一起堵死（见 close_read_txn 的事故说明）。
    close_read_txn(conn)

    t0 = time.time()
    want_detector = detector_for_asset(asset_id, params)
    print(f"[asset {asset_id}] {src.name}  ({float(duration or 0):.1f}s)  "
          f"detector={want_detector}({params.get('detector_source')}) "
          f"min_scene_len={params['min_scene_len']} anchor={params['anchor']} "
          f"min_shot_sec={params['min_shot_sec']} "
          f"thumb_probe_sec={params.get('black_probe_sec')} "
          f"black_range={params.get('black_range')}")
    det = detect_asset(src, asset_id, min_scene_len=int(params["min_scene_len"]),
                       cache_root=detect_cache,
                       detector=want_detector,
                       **detect_kwargs(params))
    otio_path, stats_csv = det["otio"], det["stats"]
    raw_shots: list[tuple[float, float]] = det["shots"]
    fps = det["fps"]
    detector = det["detector"]
    scores: dict[float, float] | None = det["scores"]
    transitions: list[dict] = det.get("transitions") or []
    vals = load_content_val(stats_csv) if scores is None else {}
    if det["cached"]:
        print("    切点命中缓存（OTIO/stats 已存在且口径一致，不重跑 scenedetect）")
    if not raw_shots:
        return {"asset_id": asset_id, "status": "error", "reason": "OTIO 解析出 0 个镜头"}

    # 碎镜下限：短于 min_shot_sec 的镜头并入前一镜（区间仍首尾相接，总覆盖不变）
    shots = merge_short_shots(raw_shots, params["min_shot_sec"])

    # 继承旧镜的衍生数据（AI 标签/人脸/色卡/提示词/可用性/收藏）。
    # 必须在这里读：下面一步是 DELETE FROM shots，旧行删掉就再没有副本了。
    old_rows: list[dict] = []
    matches = None
    #: 关键帧被重抽过 ⇒ 旧标签描述的是另一帧，只能继承时间轴与用户意志
    frame_replaced = False
    if inherit:
        old_rows = fetch_old_shot_rows(conn, asset_id)
        if old_rows and not can_inherit(old_rows, detector):
            print("    不继承：旧镜 detector="
                  f"{sorted({str(r.get('detector')) for r in old_rows})} ≠ 本次 {detector}"
                  "（边界不同源，搬过去的标签描述的是另一段画面）")
            old_rows = []
        if old_rows:
            # 画面闸的盲区就在这里：换锚点（mid→in）时新镜区间常与旧镜完全相同，
            # match_shots 判 exact，而画面闸只挂在 overlap 分支 ⇒ 标签整行搬错帧。
            # 所以按「关键帧文件是否晚于 tagged_at」这条**事实**整体降级继承范围。
            # 无 staging 时抽帧会**原地覆盖**旧关键帧（判据在覆盖之前求值，看不出来），
            # 那种跑法下旧标签同样不可能描述新帧 ⇒ 一律降级，不赌。
            frame_replaced = anchor_changed(old_rows) or (not skip_keyframes and staging is None)
            if frame_replaced:
                reason = ("关键帧在打标之后被重抽过" if anchor_changed(old_rows)
                          else "本次原地重抽关键帧（未配 --staging-root）")
                print(f"    只继承时间轴：{reason}"
                      "（tags.frame/description/semantic_tags、色卡、人脸、prompt 全部作废，"
                      "schema_version 归 0 等重打）")
            matches = SH.match_shots(
                [(st, en) for st, en in shots],
                [(r["start_sec"], r["end_sec"]) for r in old_rows],
                min_overlap=params.get("inherit_min_overlap", SH.DEFAULT_MIN_OVERLAP))
            n_hit = sum(1 for m in matches if m is not None)
            print(f"    继承：旧镜 {len(old_rows)} 条 → 新镜 {len(shots)} 条，"
                  f"命中 {n_hit}（exact {sum(1 for m in matches if m and m.kind == 'exact')}"
                  f" / overlap {sum(1 for m in matches if m and m.kind == 'overlap')}）")
        close_read_txn(conn)

    # 一致性自检：镜头应首尾相接（容忍 0.1s 漂移），否则记 warn 但不阻断
    gaps = []
    for (s1, e1), (s2, e2) in zip(shots, shots[1:]):
        if abs(e1 - s2) > 0.1:
            gaps.append({"prev_end": e1, "next_start": s2})

    # 关键帧：写到 staging（若配了），库里记正式路径；抽完再按资产换入
    final_kf_dir = KEYFRAME_ROOT / str(asset_id)
    final_th_dir = THUMB_ROOT / str(asset_id)
    if staging and not skip_keyframes:
        write_kf_dir = Path(staging) / "keyframes" / str(asset_id)
        write_th_dir = Path(staging) / "thumbs" / str(asset_id)
    else:
        write_kf_dir, write_th_dir = final_kf_dir, final_th_dir
    k_paths, t_paths = extract_frames(
        src, asset_id, shots, float(duration or 0), not skip_keyframes,
        anchor=params["anchor"], kf_dir=write_kf_dir, th_dir=write_th_dir,
        stored_kf_dir=final_kf_dir, stored_th_dir=final_th_dir,
        probe_sec=params.get("black_probe_sec"),
        black_range=params.get("black_range"),
        visible_luma=params.get("black_visible_luma"),
        cover_median_ratio=params.get("cover_median_ratio"),
        cover_median_samples=params.get("cover_median_samples"))

    motion = ([(None, RBM.BAND_UNVERIFIED)] * len(shots) if skip_motion
              else measure_motion(src, shots))

    rows = []
    # 渐变转场按「镜头入点」挂到该镜头的 tags.transition（卡 t_47b42a37）：
    # 区间起止就是转场宽度，前端/拉片报告可以据此显示「这里是 1.6s 叠化」。
    transitions_by_start = transition_tags_by_start(transitions)
    inherited = {"exact": 0, "overlap": 0, "below_threshold": 0, "unmatched": 0,
                 "with_data": 0, "matched_without_data": 0,
                 "visual_reject": 0, "visual_unchecked": 0, "timeline_only": 0}
    # 画面闸只在「新关键帧还写在 staging」时有效：没有 staging 时抽帧会原地覆盖旧关键帧，
    # 拿自己跟自己比必然判「同场景」，那是假绿。
    visual_guard = (not skip_keyframes) and Path(write_kf_dir) != Path(final_kf_dir)
    for i, (st, en) in enumerate(shots):
        if scores is not None:
            s = scores.get(round(st, 3))
            conf = round(min(1.0, s), 4) if s is not None else None
        else:
            conf = confidence_for(st, fps, vals)
        tags: dict = {"fps": fps, "dur_sec": round(en - st, 3)}
        tr = transitions_by_start.get(round(st, 3))
        if tr:
            # channels（谁投的这一刀）/ label（omni 的转场类型）只在有值时出现，
            # 保证 transnet_grad 单跑的 tags 形状不变。
            tags["transition"] = {k: tr[k] for k in TRANSITION_TAG_FIELDS if k in tr}
        # 分类从资产继承（镜头级可被 annotate/tag 覆盖，覆盖时写 subject_class_note）
        if subj:
            tags["subject_class"] = subj
        if subj_sub:
            tags["subject_subclass"] = subj_sub
        if media:
            tags["media_type"] = media
        row = {
            "asset_id": asset_id, "idx": i, "start_sec": st, "end_sec": en,
            "keyframe_path": k_paths[i], "thumb_path": t_paths[i],
            "detector": detector, "confidence": conf, "tags": tags,
            "motion_value": motion[i][0], "motion_band": motion[i][1],
            # 未继承时的落库缺省（is_favorite / schema_version 是 NOT NULL）
            "is_favorite": False, "schema_version": 0,
        }
        match = matches[i] if matches else None
        if matches is None:
            pass                       # --no-inherit：不统计，也不搬
        elif match is not None:
            old_row = old_rows[match.old_index]
            keep = True
            # 画面闸：exact 也要过。换锚点后 exact 的区间可以完全相同而画面完全换掉，
            # 只拦 overlap 等于给「整行搬错帧」开了一条主路（实测 189,128 条命中里
            # 139,978 是 exact）。
            if visual_guard:
                verdict = FS.looks_same_scene(old_row.get("keyframe_path"),
                                              Path(write_kf_dir) / f"{i}.jpg")
                if verdict is False:
                    keep = False
                    inherited["visual_reject"] += 1
                elif verdict is None:
                    inherited["visual_unchecked"] += 1
            if not keep:
                pass                   # 画面明显不是同一场：留空让管线重打
            elif frame_replaced:
                # 帧被重抽过：只搬时间轴与用户意志，描述类一律留空等重打
                inherited[match.kind] += 1
                inherited["timeline_only"] += 1
                row = SH.inherit_timeline_only(row, old_row)
            elif SH.carries_data(old_row):
                inherited[match.kind] += 1
                inherited["with_data"] += 1
                row = SH.inherit_row(row, old_row)
            else:
                inherited[match.kind] += 1
                inherited["matched_without_data"] += 1
        else:
            inherited["unmatched"] += 1
        rows.append(tuple(_sql_value(col, row.get(col)) for col in INSERT_SQL_COLUMNS))

    # 换入（rename，秒级）→ 写库；写库失败就把旧目录换回来，不留错位状态
    swapped: list[tuple[Path, Path | None]] = []
    if staging and not skip_keyframes:
        if backup is None:
            raise SystemExit("配了 --staging-root 就必须配 --backup-root："
                             "换入前旧目录要挪到备份根，否则没有回退入口")
        for staged_root, final_root, bak in (
            (Path(staging) / "keyframes", KEYFRAME_ROOT, Path(backup) / "keyframes"),
            (Path(staging) / "thumbs", THUMB_ROOT, Path(backup) / "thumbs"),
        ):
            saved = swap_asset_dirs(asset_id, staged_root, final_root, bak)
            swapped.append((final_root, saved))
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM shots WHERE asset_id = %s", (asset_id,))
            cur.executemany(INSERT_SQL, rows)
        conn.commit()
    except Exception:
        conn.rollback()
        for final_root, saved in swapped:
            restore_asset_dirs(asset_id, final_root, saved)
        raise

    fp_path = build_fingerprint(otio_path, asset_id, src)

    result = {
        "asset_id": asset_id,
        "status": "ok",
        "shots": len(rows),
        "shots_raw": len(raw_shots),
        "merged": len(raw_shots) - len(rows),
        "params": params,
        # 单条档位可能来自设置页覆盖：journal 的断点判据必须是**本条**的指纹，
        # 用 run 级 p_hash 会让「这条换了档」被当成已完成而跳过。
        "params_hash": params_hash({**params, "detector": detector}, detector),
        "detector": detector,
        "fps": fps,
        "duration_sec": float(duration or 0),
        "keyframes": sum(1 for x in k_paths if x),
        "thumbs": sum(1 for x in t_paths if x),
        "confidence_filled": sum(1 for r in rows if r[7] is not None),
        "motion_bands": band_counts([m[1] for m in motion]),
        "inherited": inherited if matches is not None else None,
        "gaps": len(gaps),
        "otio": str(otio_path),
        "fingerprint": str(fp_path) if fp_path else None,
        "elapsed_sec": round(time.time() - t0, 1),
    }
    print(f"    shots={result['shots']} keyframes={result['keyframes']} "
          f"conf_filled={result['confidence_filled']} bands={result['motion_bands']} "
          f"gaps={result['gaps']} fp={fp_path.name if fp_path else '跳过'} "
          f"({result['elapsed_sec']}s)")
    return result


# --------------------------------------------------------------------------- dry-run
def detect_only(asset_id: int, local_path: str | None, duration: float, *,
                params: dict, detect_cache: Path | None = None) -> dict:
    """只跑切点检测 + 碎镜合并，不抽帧、不写库（dry-run 用）。

    产物（OTIO/stats + detect_meta.json）落在 detect_cache 里，正式跑直接命中，
    不白跑第二遍 —— 全库 189 小时素材的检测约 160 CPU·小时，跑两遍是不可接受的。
    """
    src = _source_path(asset_id, local_path)
    if src is None:
        return {"asset_id": asset_id, "status": "error", "reason": f"原片不可用: {local_path}"}
    t0 = time.time()
    det = detect_asset(src, asset_id, min_scene_len=int(params["min_scene_len"]),
                       cache_root=detect_cache,
                       detector=detector_for_asset(asset_id, params),
                       **detect_kwargs(params))
    raw = det["shots"]
    merged = merge_short_shots(raw, params["min_shot_sec"])
    transitions = det.get("transitions") or []
    return {
        "asset_id": asset_id, "status": "ok",
        "duration_sec": round(float(duration or 0), 3),
        "fps": det["fps"], "cached": det["cached"], "detector": det["detector"],
        "shots_raw": len(raw), "shots": len(merged), "merged": len(raw) - len(merged),
        "durations_raw": [round(en - st, 3) for st, en in raw],
        "durations": [round(en - st, 3) for st, en in merged],
        "transitions": len(transitions),
        "transition_widths_sec": [round(float(t.get("width_frames") or 0) / float(det["fps"]), 3)
                                  for t in transitions],
        "elapsed_sec": round(time.time() - t0, 1),
    }


def summarize_dry_run(results: list[dict], params: dict, p_hash: str) -> dict:
    ok = [r for r in results if r.get("status") == "ok"]
    err = [r for r in results if r.get("status") != "ok"]
    raw = [d for r in ok for d in r["durations_raw"]]
    merged = [d for r in ok for d in r["durations"]]
    video_sec = sum(float(r.get("duration_sec") or 0) for r in ok)
    hours = video_sec / 3600.0
    dist_raw = shot_duration_stats(raw)
    dist_merged = shot_duration_stats(merged)
    def per_hour(n: int) -> float:
        return round(n / hours, 1) if hours > 0 else 0.0
    return {
        "params": params, "params_hash": p_hash,
        "assets": len(results), "ok": len(ok), "error": len(err),
        "video_hours": round(hours, 2),
        "shots_raw_total": len(raw), "shots_merged_total": len(merged),
        # 渐变转场计数：transnet_grad 才非零，别的档位恒为 0（dry-run 对照要用）
        "transitions_total": sum(int(r.get("transitions") or 0) for r in ok),
        "dist_raw": dist_raw, "dist_merged": dist_merged,
        # 每视频小时的产出速率：抽样跑时用它外推全库（报告里必须标明是外推还是实测）
        "per_hour": {
            "shots_raw": per_hour(len(raw)),
            "shots_merged": per_hour(len(merged)),
            "lt_0_2_merged": per_hour(dist_merged.get("lt_0_2", 0)),
            "lt_0_5_merged": per_hour(dist_merged.get("lt_0_5", 0)),
        },
        "errors": [{"asset_id": r.get("asset_id"), "reason": r.get("reason")} for r in err],
    }


# --------------------------------------------------------------------------- 多进程
_W: dict = {}


def _worker_init(cfg: dict) -> None:
    """子进程初始化（spawn）：只存配置，DB 连接按需在子进程里新建。

    用 spawn 而不是 fork：父进程那条 psycopg 连接不会被 fork 进子进程，
    避免「子进程 GC 时把父进程的连接一起弄死」这类幽灵故障。
    """
    _W.clear()
    _W.update(cfg)
    _W["conn"] = None


def _worker_conn():
    if _W.get("conn") is None:
        _W["conn"] = connect(_W.get("dsn"))
    return _W["conn"]


def _cache_path(key: str) -> Path | None:
    raw = _W.get(key)
    return Path(raw) if raw else None


def _worker_process(asset_id: int) -> dict:
    conn = _worker_conn()
    try:
        return process_asset(conn, asset_id, params=_W["params"],
                             detect_cache=_cache_path("cache"),
                             staging=_cache_path("staging"),
                             backup=_cache_path("backup"),
                             inherit=_W.get("inherit", True))
    except BaseException as exc:      # noqa: BLE001 - 单个资产失败不许拖垮整批
        try:
            conn.rollback()
        except Exception:             # noqa: BLE001
            pass
        return {"asset_id": asset_id, "status": "error",
                "reason": f"{type(exc).__name__}: {exc}"}


def _worker_detect(job: tuple) -> dict:
    asset_id, local_path, duration = job
    try:
        return detect_only(asset_id, local_path, duration, params=_W["params"],
                           detect_cache=_cache_path("cache"))
    except BaseException as exc:      # noqa: BLE001
        return {"asset_id": asset_id, "status": "error",
                "reason": f"{type(exc).__name__}: {exc}"}


def _journal_record(result: dict, p_hash: str) -> dict:
    return {
        "asset_id": result.get("asset_id"),
        "status": result.get("status"),
        "shots": result.get("shots"),
        "keyframes": result.get("keyframes"),
        "thumbs": result.get("thumbs"),
        "params_hash": p_hash,
        "params": result.get("params"),
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _log_progress(result: dict, idx: int, total: int) -> None:
    print(f"[{idx}/{total}] asset {result.get('asset_id')} {result.get('status')} "
          f"shots={result.get('shots')} kf={result.get('keyframes')} "
          f"{result.get('reason') or ''}", flush=True)


def run_dry_run(args, params: dict, p_hash: str) -> int:
    cache = Path(args.detect_cache) if args.detect_cache else None
    with connect(args.dsn) as conn:
        with conn.cursor() as cur:
            if args.all:
                cur.execute("SELECT id, local_path, duration_sec "
                            "FROM assets_accepted ORDER BY id")
            else:
                cur.execute("SELECT id, local_path, duration_sec FROM assets "
                            "WHERE id = ANY(%s) ORDER BY id", (list(args.asset_id or []),))
            jobs = [tuple(r) for r in cur.fetchall()]
        close_read_txn(conn)
    if args.limit:
        jobs = jobs[: args.limit]
    if not jobs:
        print("没有待处理的素材", file=sys.stderr)
        return 2

    cfg = {"params": params, "cache": str(cache) if cache else None, "dry_run": True}
    results: list[dict] = []
    t0 = time.time()
    if args.workers > 1 and len(jobs) > 1:
        ctx = mp.get_context("spawn")
        with ProcessPoolExecutor(max_workers=args.workers, mp_context=ctx,
                                 initializer=_worker_init, initargs=(cfg,)) as ex:
            futures = {ex.submit(_worker_detect, job): job[0] for job in jobs}
            for i, fut in enumerate(as_completed(futures), 1):
                r = fut.result()
                results.append(r)
                print(f"[{i}/{len(jobs)}] asset {r.get('asset_id')} {r.get('status')} "
                      f"shots_raw={r.get('shots_raw')} merged={r.get('shots')} "
                      f"dur={r.get('duration_sec')}s t={r.get('elapsed_sec')}s "
                      f"cached={r.get('cached')} {r.get('reason') or ''}", flush=True)
    else:
        _worker_init(cfg)
        for i, job in enumerate(jobs, 1):
            r = _worker_detect(job)
            results.append(r)
            _log_progress(r, i, len(jobs))

    summary = summarize_dry_run(results, params, p_hash)
    summary["elapsed_sec"] = round(time.time() - t0, 1)
    if len(results) <= 60:
        summary["per_asset"] = [
            {k: r.get(k) for k in ("asset_id", "status", "fps", "duration_sec",
                                   "shots_raw", "shots", "merged", "cached", "detector")}
            for r in results]
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"\n[params] detector={params.get('detector', DETECTOR)} "
              f"min_scene_len={params['min_scene_len']} "
              f"anchor={params['anchor']} min_shot_sec={params['min_shot_sec']} "
              f"thumb_probe_sec={params.get('black_probe_sec')} "
              f"black_range={params.get('black_range')} hash={p_hash}")
        print(f"[范围] {summary['assets']} 个资产 / {summary['video_hours']} 小时素材 "
              f"(ok={summary['ok']} error={summary['error']})  用时 {summary['elapsed_sec']}s")
        print(f"[镜头] 原始 {summary['shots_raw_total']} → 合并后 {summary['shots_merged_total']}")
        for label, dist in (("原始", summary["dist_raw"]), ("合并后", summary["dist_merged"])):
            print(f"[时长分布·{label}] n={dist['n']} p1={dist['p1']} p10={dist['p10']} "
                  f"p50={dist['p50']} p90={dist['p90']} max={dist['max']} "
                  f"<0.2s={dist['lt_0_2']} <0.5s={dist['lt_0_5']}")
        print(f"[每视频小时] {summary['per_hour']}")
        for e in summary["errors"]:
            print(f"[error] asset {e['asset_id']}: {e['reason']}", file=sys.stderr)
    return 0 if summary["error"] == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="拆镜 worker：PySceneDetect → shots + 关键帧 + 指纹")
    ap.add_argument("--asset-id", type=int, nargs="+", action="extend", default=None,
                    help="指定 asset id（可给多个：--asset-id 1684 2039，也可重复给）")
    ap.add_argument("--all", action="store_true", help="处理所有 accepted 素材")
    ap.add_argument("--limit", type=int, default=None, help="--all 时最多处理几个")
    ap.add_argument("--skip-keyframes", action="store_true", help="只拆镜不抽帧（快速验证）")
    ap.add_argument("--skip-motion", action="store_true",
                    help="不跑运动量实测（**会让 motion_band 全部 unverified**，仅用于调试）")
    ap.add_argument("--motion-only", action="store_true",
                    help="只重算已有镜头的 motion_value/motion_band，不重拆镜、不重抽帧")
    ap.add_argument("--dsn", default=None, help="覆盖 DATABASE_URL（测试用）")
    ap.add_argument("--json", action="store_true")
    # ---- 拆镜口径（卡 t_d984248b）：三处都可 CLI 覆盖，缺省取 config/env ----
    ap.add_argument("--min-scene-len", type=int, default=None,
                    help="detect-adaptive 的 min_scene_len（帧）；缺省 5（env INSP_SCENE_MIN_LEN）")
    # ---- 检测器（卡 t_91dd2e21）：缺省 adaptive，transnet 是 opt-in
    ap.add_argument("--detector", choices=config.SCENE_DETECTORS, default=None,
                    help="切点检测器：adaptive（缺省，PySceneDetect）/ transnet（TransNetV2 "
                         "单 head：硬切）/ transnet_grad（TransNetV2 双 head：硬切 + 渐变）/ "
                         "clip（CLIP 语义通道）/ omni（OmniShotCut：硬切+转场+类型标签，需 CUDA）/ "
                         "ensemble（transnet_grad 打底 + CLIP 有条件补刀）；"
                         "env INSP_SCENE_DETECTOR")
    ap.add_argument("--transnet-threshold", type=float, default=None,
                    help="TransNetV2 切点阈值，**logit 域**（不同 sigmoid 概率）；"
                         "缺省 0.2（env INSP_TRANSNET_THRESHOLD）。官方 0.5 是对 sigmoid "
                         "输出说的，量化版 logit 被压扁，照抄会整片切碎")
    ap.add_argument("--transnet-grad-threshold", type=float, default=None,
                    help="渐变 head（535）阈值，logit 域；段内每帧都过线才算渐变区间；"
                         "缺省 0.5（env INSP_TRANSNET_GRAD_THRESHOLD）")
    ap.add_argument("--transnet-grad-min-frames", type=int, default=None,
                    help="连续多少帧过线才算渐变转场；短于此的是硬切回波（实测硬切 2 帧、"
                         "2s 叠化 9 帧）；缺省 5（env INSP_TRANSNET_GRAD_MIN_FRAMES）")
    ap.add_argument("--clip-sample-interval", type=int, default=None,
                    help="CLIP 语义通道的采样间隔（帧）：每 N 帧取一张算嵌入；"
                         "缺省 6（30fps ≈0.2s）（env INSP_CLIP_SAMPLE_INTERVAL）")
    ap.add_argument("--clip-distance-threshold", type=float, default=None,
                    help="CLIP 相邻采样 1-cos 距离阈值；缺省 0.02（env INSP_CLIP_DISTANCE_THRESHOLD）")
    ap.add_argument("--clip-device", default="auto",
                    help="CLIP 推理设备：auto（选空闲显存最多的卡）/ cuda:N / cpu")
    ap.add_argument("--clip-baseline-mult", type=float, default=None,
                    help="CLIP 切点还要 ≥ 该倍数 × 邻域中位距离（1=只用绝对阈值）；"
                         "缺省 4（env INSP_CLIP_BASELINE_MULT）")
    # ---- OmniShotCut（卡 t_31860d38）：设备/显存门槛/窗口重叠
    ap.add_argument("--omni-device", default=None,
                    help="omni 推理设备：auto（选空闲显存最多的卡）/ cpu（显式降级）/ cuda:N"
                         "（env INSP_OMNI_DEVICE）")
    ap.add_argument("--omni-min-free-mib", type=int, default=None,
                    help="omni 的 GPU 空闲显存门槛（MiB）：低于它就明确报错而不是硬上；"
                         "缺省 6000（env INSP_OMNI_MIN_FREE_MIB）")
    ap.add_argument("--omni-overlap", type=int, default=None,
                    help="omni 相邻窗口重叠帧数；缺省 10（env INSP_OMNI_OVERLAP）")
    ap.add_argument("--ensemble-clip-gap-mult", type=float, default=None,
                    help="ensemble 采纳 CLIP 边界的最小间隔 = 该倍数 × CLIP 采样间隔"
                         "（缺省 2.0，env INSP_ENSEMBLE_CLIP_GAP_MULT）")
    ap.add_argument("--keyframe-anchor", choices=config.KEYFRAME_ANCHORS, default=None,
                    help="关键帧锚点：in=镜头入点（缺省）/ mid=中点（历史口径）")
    ap.add_argument("--min-shot-sec", type=float, default=None,
                    help="碎镜下限（秒）：短于此的镜头并入前一镜；0=不合并；缺省 0.2")
    # ---- 缩略图防黑探测（卡 t_d701d644）：探测时长（秒）与近黑阈值 ----
    # 只管 thumbs（封面）；keyframes 永远守入点，不受这两个旋钮影响。
    ap.add_argument("--black-probe-sec", type=float, default=None,
                    help="缩略图入点不合格时向后探测的最大秒数（可越过镜尾）；0=关闭探测；"
                         "缺省 60（env INSP_THUMB_BLACK_PROBE_SEC）")
    ap.add_argument("--black-range", type=float, default=None,
                    help="近黑判据：signalstats 的 YMAX-YMIN 小于它算近黑；"
                         "缺省 20（env INSP_THUMB_BLACK_RANGE）")
    ap.add_argument("--black-visible-luma", type=float, default=None,
                    help="「画面铺开了」的亮度门槛：signalstats 的 YHIGH（90 分位亮度）"
                         "要 >= 它；缺省 40，0=关闭（退回「第一个非黑帧」）"
                         "（env INSP_THUMB_BLACK_VISIBLE_LUMA）")
    ap.add_argument("--cover-median-ratio", type=float, default=None,
                    help="封面自适应亮度：合格线 = 该倍率 × 素材全片中位 YAVG（缺省 0.6，"
                         "0=关闭，退回 range+YHIGH 旧口径）（env INSP_THUMB_COVER_MEDIAN_RATIO）")
    ap.add_argument("--cover-median-samples", type=int, default=None,
                    help="算全片中位 YAVG 时等距采多少帧（缺省 24）"
                         "（env INSP_THUMB_COVER_MEDIAN_SAMPLES）")
    ap.add_argument("--detect-cache", default=None,
                    help="切点产物缓存目录（dry-run 与正式跑共用，命中则不重跑 scenedetect）")
    ap.add_argument("--staging-root", default=None,
                    help="关键帧先写到这个根，抽完按资产 rename 换入（避免面板 404）")
    ap.add_argument("--backup-root", default=None,
                    help="换入前把旧目录挪到这里（回退入口；配 staging 时必填）")
    ap.add_argument("--journal", default=None,
                    help="断点 journal 路径（缺省 <DATA_ROOT>/work/scene_journal.jsonl）")
    ap.add_argument("--resume", action="store_true",
                    help="按 journal + 产出物校验跳过已完成资产（可中断可续跑）")
    ap.add_argument("--no-inherit", action="store_true",
                    help="不继承旧镜的衍生数据（默认继承；只给 A/B 对照用，生产别开）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只跑切点检测并输出时长分布，不写库、不抽帧、不跑运动量")
    ap.add_argument("--workers", type=int, default=1, help="并发进程数（每进程一条 DB 连接）")
    ap.add_argument("--lock-file", default=None, help="单实例锁文件（缺省 <DATA_ROOT>/work/scene_worker.lock）")
    ap.add_argument("--lock-wait", type=float, default=0.0,
                    help="抢单实例锁最多等待秒数（0=立刻失败，人工 CLI 语义；"
                         "batch_worker 会传值，避免并发 worker 把条目判失败）")
    ap.add_argument("--no-lock", action="store_true", help="不抢单实例锁（仅单测/调试）")
    args = ap.parse_args()

    if not args.asset_id and not args.all:
        ap.error("需要 --asset-id 或 --all")
    try:
        params = resolve_params(args.min_scene_len, args.keyframe_anchor, args.min_shot_sec,
                                args.black_probe_sec, args.black_range,
                                args.black_visible_luma, args.cover_median_ratio,
                                args.cover_median_samples,
                                detector=args.detector,
                                transnet_threshold=args.transnet_threshold,
                                transnet_grad_threshold=args.transnet_grad_threshold,
                                transnet_grad_min_frames=args.transnet_grad_min_frames,
                                clip_sample_interval=args.clip_sample_interval,
                                clip_distance_threshold=args.clip_distance_threshold,
                                clip_baseline_mult=args.clip_baseline_mult,
                                clip_device=args.clip_device,
                                omni_device=args.omni_device,
                                omni_min_free_mib=args.omni_min_free_mib,
                                omni_overlap=args.omni_overlap,
                                ensemble_gap_mult=args.ensemble_clip_gap_mult)
    except ValueError as exc:
        ap.error(str(exc))
    if args.staging_root and not args.backup_root:
        ap.error("--staging-root 必须配 --backup-root（换入前旧目录要挪到备份根）")
    p_hash = params_hash(params)
    if params["detector"] in TRANSNET_DETECTORS or params["detector"] == DETECTOR_ENSEMBLE:
        # 启动即校权重与依赖：别让 400 个资产的批次跑到第一条才发现模型不在盘上。
        try:
            sess, _in, _one = _transnet_session()
            if params["detector"] in (DETECTOR_TRANSNET_GRAD, DETECTOR_ENSEMBLE):
                _oh, many = _transnet_session_heads(sess)
                if not many:
                    raise ToolMissing(
                        f"{params['detector']} 需要双 head 权重（输出 534 + 535），"
                        f"当前 {config.transnet_model_path()} 只有单 head")
        except ToolMissing as exc:
            ap.error(str(exc))
    if params["detector"] in (DETECTOR_CLIP, DETECTOR_ENSEMBLE):
        # 同样是「开跑前先验」：解释器/权重不在就别让一批资产白跑。
        py = config.clip_python()
        if not Path(py).is_file():
            ap.error(f"CLIP 解释器不在 {py}（用 INSP_CLIP_PYTHON 指定带 torch 的 venv）")
        if not Path(config.clip_model_dir()).is_dir():
            ap.error(f"CLIP 权重目录不在 {config.clip_model_dir()}（用 INSP_CLIP_MODEL_DIR 指定）")
    if params["detector"] == DETECTOR_OMNI:
        # omni 的预检覆盖「解释器 / vendor / 权重 / 显卡」，任一不在就当场报错：
        # 跑到第 300 条才发现显存不够的代价是一整批资产判失败。
        err = preflight_omni(params)
        if err:
            ap.error(err)
    elif params["detector"] == DETECTOR_ENSEMBLE:
        err = preflight_ensemble(params)
        if err:
            ap.error(err)

    lock = None
    # 单实例锁覆盖**所有会写库的跑法**（--all 与 --asset-id 都算）：
    # 全量跑是用 `--asset-id <416 个>` 精确限定范围的（避开 remote 层的失效 local_path），
    # 若只在 --all 上锁，重投的 worker 会绕开 flock 并发跑第二份，两个进程同时
    # DELETE/INSERT 同一批 shots。dry-run 只读不写，不抢锁。
    if not args.dry_run and not args.no_lock:
        lock_path = Path(args.lock_file) if args.lock_file else (WORK_ROOT / "work" / "scene_worker.lock")
        lock = acquire_single_instance_lock(lock_path, wait_sec=args.lock_wait)
        if lock is None:
            waited = f"（已等待 {args.lock_wait:g}s）" if args.lock_wait else ""
            print(f"已有另一个 scene_worker 在跑（{lock_path} 被 flock 占住）{waited}→ 退出，"
                  f"不并发跑两份", file=sys.stderr)
            return 3

    if args.dry_run:
        return run_dry_run(args, params, p_hash)

    detect_cache = Path(args.detect_cache) if args.detect_cache else None
    staging = Path(args.staging_root) if args.staging_root else None
    backup = Path(args.backup_root) if args.backup_root else None
    journal_path = Path(args.journal) if args.journal else journal_default_path()

    results: list[dict] = []
    with connect(args.dsn) as conn:
        if args.all:
            with conn.cursor() as cur:
                # 走视图而不是自己写 WHERE：accepted 的边界只在一处定义（schema 里）
                cur.execute("SELECT id FROM assets_accepted ORDER BY id")
                ids = [r[0] for r in cur.fetchall()]
            if args.limit:
                ids = ids[: args.limit]
        else:
            ids = list(args.asset_id or [])
        close_read_txn(conn)
        if not ids:
            print("没有待处理的 accepted 素材", file=sys.stderr)
            return 2

        if args.resume:
            done = journal_load(journal_path)
            pending = []
            for aid in ids:
                rec = done.get(aid)
                # 断点判据用**本条**档位的指纹（设置页单条覆盖会让同一批里两条不同档）
                aid_hash = params_hash({**params, "detector": detector_for_asset(aid, params)},
                                       detector_for_asset(aid, params))
                if rec and journal_entry_ok(conn, aid, rec, aid_hash):
                    continue
                pending.append(aid)
            print(f"[resume] journal={journal_path} 已完成 {len(ids) - len(pending)}/{len(ids)}，"
                  f"待跑 {len(pending)}", flush=True)
            ids = pending
            if not ids:
                print("[resume] 全部资产都已完成（产出物校验通过），无需重跑")
                return 0

        if args.workers > 1 and len(ids) > 1 and not args.motion_only:
            cfg = {"dsn": args.dsn, "params": params,
                   "cache": str(detect_cache) if detect_cache else None,
                   "staging": str(staging) if staging else None,
                   "backup": str(backup) if backup else None, "dry_run": False,
                   "inherit": not args.no_inherit}
            ctx = mp.get_context("spawn")
            with ProcessPoolExecutor(max_workers=args.workers, mp_context=ctx,
                                     initializer=_worker_init, initargs=(cfg,)) as ex:
                futures = {ex.submit(_worker_process, aid): aid for aid in ids}
                for i, fut in enumerate(as_completed(futures), 1):
                    r = fut.result()
                    results.append(r)
                    if r.get("status") == "ok":
                        journal_append(journal_path, _journal_record(r, r.get("params_hash") or p_hash))
                    _log_progress(r, i, len(ids))
        else:
            for i, aid in enumerate(ids, 1):
                try:
                    if args.motion_only:
                        r = refresh_motion(conn, aid)
                    else:
                        r = process_asset(conn, aid, skip_keyframes=args.skip_keyframes,
                                          skip_motion=args.skip_motion, params=params,
                                          detect_cache=detect_cache, staging=staging,
                                          backup=backup, inherit=not args.no_inherit)
                except Exception as exc:      # noqa: BLE001 - 单资产失败不阻塞全量
                    conn.rollback()
                    r = {"asset_id": aid, "status": "error",
                         "reason": f"{type(exc).__name__}: {exc}"}
                results.append(r)
                if r.get("status") == "ok":
                    journal_append(journal_path, _journal_record(r, r.get("params_hash") or p_hash))
                _log_progress(r, i, len(ids))

    summary = {
        "assets": len(results),
        "ok": sum(1 for r in results if r.get("status") == "ok"),
        "skipped": sum(1 for r in results if r.get("status") == "skipped"),
        "error": sum(1 for r in results if r.get("status") == "error"),
        "params": params,
        "params_hash": p_hash,
        "results": results,
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"\n[done] assets={summary['assets']} ok={summary['ok']} "
              f"skipped={summary['skipped']} error={summary['error']} "
              f"params={params} hash={p_hash}")
        for r in results:
            if r.get("status") == "error":
                print(f"[error] asset {r.get('asset_id')}: {r.get('reason')}", file=sys.stderr)
    return 0 if summary["error"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
