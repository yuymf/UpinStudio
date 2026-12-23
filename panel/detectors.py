"""拆镜检测器档位：元信息 + 运行时能力探测 + 全局默认 / 单条覆盖（卡 t_66bac6c6）

这一层存在的三个理由
--------------------

1. **「哪个档位现在能用」是运行时事实，不是常量。** `omni` 需要 CUDA 且要吃得下显存：
   ComfyUI 把 GPU1 占满时它会掉线。前端硬编码「omni 可用」必然说谎，所以可用性只在
   服务端探测（`probe()`），接口把 `available` / `reason` 一起下发，前端只负责照实画。

2. **默认档位必须落盘。** 用户切一次档就要对之后所有导入/重拆生效；存前端 state 一刷新
   就没了。这里用单文件 JSON（`var/detector-settings.json`，可被 `INSP_DETECTOR_SETTINGS`
   覆盖）原子写：面板是单进程，读写都在本模块内，不需要为一行设置动 schema。
   数据面同源：`read_global()` / `effective_for()` 供 cutter / scene worker 直接调用，
   后端与页面看到的是同一份值（避免「设置页说 transnet、实际跑 adaptive」这种最难查的分叉）。

3. **档位差异只用一份元信息表达。** 名称/一句话/能力/限制/依赖都在 `SPECS`，模板与 JS
   都不许各写一份：写在模板里就会随页面漂移，写在 JS 里接口一改就假。

速度口径（卡片硬规则）
----------------------
**只认实测**。`speed.measured` 为真的数字才敢用等宽字体当「实测值」展示；没测过的档位
一律 `text=None` → 前端写「未实测」。契约表里那些「8.2× 实时 / 59 帧/s」是**设计标称**，
后端还没有该档在本机的实测记录，所以**这一版不展示成数字**（宁可空着，也不编一个好看的）。

探测缓存：15s。GPU 占用会随 ComfyUI 起落变化，缓存太久会让「刚腾出显存」的用户看到旧结论。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from . import config

# --------------------------------------------------------------------------- #
# 档位元信息（唯一真源）
# --------------------------------------------------------------------------- #

#: 能力标签（4 个短标签 = 一排点；不做长句解释，档位差异靠这一排说话）
CAP_LABELS: tuple[tuple[str, str], ...] = (
    ("hard_cut", "硬切"),
    ("dissolve", "渐变"),
    ("semantic", "语义"),
    ("labels", "标签"),
)

#: 档位表。`deps` / `limits` 是给「选之前就该知道的代价」，不是技术炫技。
SPECS: tuple[dict[str, Any], ...] = (
    {
        "key": "adaptive",
        "name": "标准",
        "builtin_default": True,
        "tagline": "帧差，只切硬切",
        "caps": {"hard_cut": True, "dissolve": False, "semantic": False, "labels": False},
        "limits": ("检不到渐变转场",),
        "deps": "无",
        # 定性而非数字：帧差是最快的那一档，这是结构性质，不是某次实测值
        "speed": {"text": "最快", "measured": False, "qualitative": True},
    },
    {
        "key": "transnet",
        "name": "硬切增强",
        "tagline": "3D CNN，只读硬切 head",
        "caps": {"hard_cut": True, "dissolve": False, "semantic": False, "labels": False},
        "limits": ("检不到渐变转场",),
        "deps": "onnxruntime CPU",
        # 实测（卡 t_47b42a37）：1057s 素材 / 184.9s = 5.7× 实时（含 ffprobe 与解码，
        # CPUExecutionProvider，5 条真实素材：2106/751/873/755/2136）
        "speed": {"text": "5.7× 实时", "measured": True, "qualitative": False},
    },
    {
        "key": "transnet_grad",
        "name": "硬切+渐变",
        "tagline": "双 head，渐变单独出",
        "caps": {"hard_cut": True, "dissolve": True, "semantic": False, "labels": False},
        "limits": ("照片轮播召回略低于硬切增强",),
        "deps": "onnxruntime CPU",
        # 实测（卡 t_47b42a37）：1057s / 186.6s = 5.7× 实时 —— 两个 head 是**一次 forward**，
        # 只比单 head 慢 0.9%（分两次跑才会翻倍）
        "speed": {"text": "5.7× 实时", "measured": True, "qualitative": False},
    },
    {
        "key": "clip",
        "name": "语义",
        "tagline": "CLIP 嵌入，解同构图调色",
        "caps": {"hard_cut": False, "dissolve": False, "semantic": True, "labels": False},
        "limits": ("需抽样，快剪定位偏糙",),
        "deps": "torch + 1.6GB 权重",
        # 实测（卡 t_47b42a37）：934s 素材（2106/751/873/755）/ 196.2s = 4.8× 实时，
        # 采样间隔 6 帧、A6000（GPU0）。含解码 + 隔离 venv 子进程启动与模型加载。
        "speed": {"text": "4.8× 实时", "measured": True, "qualitative": False},
    },
    {
        "key": "omni",
        "name": "最强",
        "tagline": "Shot-Query，带转场类型标签",
        "caps": {"hard_cut": True, "dissolve": True, "semantic": True, "labels": True},
        "limits": ("1s 以内叠化定位偏糙", "需 CUDA，显存不足会拒绝跑"),
        "deps": "torch + CUDA",
        # 实测（卡 t_31860d38）：1057s 素材（2106/751/873/755/2136）/ 74.2s = 14.3× 实时，
        # 隔离 venv + CUDA（含解码与模型加载）。单条：755 127s/3821 帧 8.8s、2106 274s/8222 帧 20.2s。
        "speed": {"text": "14.3× 实时", "measured": True, "qualitative": False},
    },
    {
        "key": "ensemble",
        "name": "多通道合并",
        "tagline": "transnet_grad 打底 + CLIP 补刀",
        "caps": {"hard_cut": True, "dissolve": True, "semantic": True, "labels": False},
        "limits": ("两条子通道串行，最慢", "实拍手持快剪会轻微过切"),
        "deps": "onnxruntime + 隔离 venv(torch)",
        # 实测（卡 t_31860d38）：1057s 素材 / 364.4s = 2.9× 实时 —— 两条子通道串行，
        # 所以慢于任一单通道（transnet_grad 5.2× / clip 6.2×）。
        "speed": {"text": "2.9× 实时", "measured": True, "qualitative": False},
    },
)

DETECTOR_KEYS: tuple[str, ...] = tuple(s["key"] for s in SPECS)
#: 档位 key → 人话名（错误信息里给用户看的那份）
SPEC_NAMES: dict[str, str] = {s["key"]: s["name"] for s in SPECS}

#: `ensemble` 至少要两条子通道有货才谈得上「合并」
ENSEMBLE_MIN_CHANNELS = 2
#: 卡 t_31860d38（**追加约束**）：ensemble 的语义是「transnet_grad 打底 + CLIP 有条件补刀」，
#: 所以这两条必须同时可用 —— 只按「≥2 条子通道可用」放行会造出「transnet+omni 也能叫
#: ensemble」的假档位：那条路径下基通道缺席，实际行为与宣传的投票规则不一致。
ENSEMBLE_REQUIRED_CHANNELS = ("transnet_grad", "clip")

#: `omni` 推理需要的**空闲**显存下限（MiB）。模型 201MB + 激活/中间带 ≈ 4GB 余量。
#: 取 6000 是保守值：贴着边跑会 OOM，宁可提前判不可用，也不要跑到一半把 worker 打崩。
#: 卡 t_31860d38：真正的生效值在 `config.omni_min_free_mib()`（可 env 覆盖），这里只是缺省。
OMNI_MIN_FREE_MIB = config.OMNI_MIN_FREE_MIB_DEFAULT

#: 探测结果缓存秒数（ComfyUI 起落会让 omni 在可用/不可用之间翻转）
PROBE_TTL_SEC = 15.0

#: 默认落盘路径；测试用 `INSP_DETECTOR_SETTINGS` 指到临时文件，绝不污染生产设置
_SETTINGS_ENV = "INSP_DETECTOR_SETTINGS"
_DEFAULT_SETTINGS_PATH = config.REPO_ROOT / "var" / "detector-settings.json"

#: `omni` 权重缺省位置（与环境变量同名口径：模型不进 git，走数据盘）
#: 真源在 `panel.config.omni_model_path()`（路径字面量只许出现在 config 里）
OMNI_MODEL_ENV = config.OMNI_MODEL_ENV
OMNI_MODEL_DEFAULT = config.OMNI_MODEL_PATH_DEFAULT

#: `clip` 权重目录候选（先认 env，再认本机 HF 缓存）
CLIP_DIR_ENV = "INSP_CLIP_MODEL_DIR"
CLIP_HF_CACHE_NAME = "models--OFA-Sys--chinese-clip-vit-large-patch14"


class DetectorError(ValueError):
    """档位名非法 / 当前不可用 / 存储不可写 —— 一律 4xx，不静默回退到 adaptive。"""


# --------------------------------------------------------------------------- #
# 运行时探测
# --------------------------------------------------------------------------- #


def _has_module(name: str) -> bool:
    """只查「装没装」，**不 import**：import torch 会拉 2GB 依赖，页面打开就超时。"""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _path_exists(raw: str) -> bool:
    try:
        return bool(raw) and Path(raw).expanduser().exists()
    except OSError:
        return False


def omni_model_path() -> str:
    raw = (os.environ.get(OMNI_MODEL_ENV) or "").strip()
    return raw or OMNI_MODEL_DEFAULT


def clip_model_dir() -> str:
    """CLIP 权重目录：env → 本机 HF 缓存。两处都没有就返回空串（= 权重未就位）。"""
    raw = (os.environ.get(CLIP_DIR_ENV) or "").strip()
    if raw:
        return raw
    cache = Path.home() / ".cache" / "huggingface" / "hub" / CLIP_HF_CACHE_NAME
    return str(cache)


_GPU_QUERY = ["nvidia-smi", "--query-gpu=index,memory.free,memory.total",
              "--format=csv,noheader,nounits"]


def gpu_state() -> dict[str, Any]:
    """读 GPU 空闲显存。拿不到就如实说拿不到（不猜「应该有卡」）。"""
    try:
        proc = subprocess.run(_GPU_QUERY, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "gpus": []}
    if proc.returncode != 0:
        return {"ok": False, "error": (proc.stderr or "").strip()[:200] or "nvidia-smi 非零退出",
                "gpus": []}
    gpus: list[dict[str, int]] = []
    for line in proc.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3 or not all(re.fullmatch(r"-?\d+", p or "") for p in parts[:3]):
            continue
        gpus.append({"index": int(parts[0]), "free_mib": int(parts[1]), "total_mib": int(parts[2])})
    return {"ok": True, "error": None, "gpus": gpus}


def _registered() -> tuple[str, ...]:
    """后端 `config.SCENE_DETECTORS` 里已经接线的档位（**唯一判据**：代码支持等于能跑）。"""
    return tuple(getattr(config, "SCENE_DETECTORS", ()) or ())


def _probe_uncached() -> dict[str, Any]:
    started = time.monotonic()
    registered = _registered()
    gpu = gpu_state()
    free_mib = max((g["free_mib"] for g in gpu["gpus"]), default=0)
    has_ort = _has_module("onnxruntime")
    has_torch = _has_module("torch")
    transnet_weights = _path_exists(config.transnet_model_path())
    omni_weights = _path_exists(omni_model_path())
    clip_dir = clip_model_dir()
    clip_weights = _path_exists(clip_dir)
    # CUDA 可用 = 有卡（nvidia-smi 报出来）**且** torch 在这个 venv 里。缺一半都不算。
    cuda_ready = bool(gpu["ok"] and gpu["gpus"]) and has_torch
    # 卡 t_31860d38：omni 的 torch **不在面板进程里**（隔离 venv），所以它的 CUDA 判据是
    # 「机器有卡」+「隔离解释器在位」，而不是面板 .venv 里的 torch。
    omni_py = config.omni_python()
    omni_py_ok = _path_exists(omni_py)
    omni_vendor = config.omni_vendor_dir()
    omni_vendor_ok = _path_exists(str(Path(omni_vendor) / "device_engine.py")) \
        and _path_exists(str(Path(omni_vendor) / "omnishotcut"))
    cuda_present = bool(gpu["ok"] and gpu["gpus"])
    omni_min_free = config.omni_min_free_mib()

    runtime = {
        "registered": list(registered),
        "onnxruntime": has_ort,
        "torch": has_torch,
        "cuda_ready": cuda_ready,
        "cuda_present": cuda_present,
        "gpu": gpu,
        "transnet_weights": transnet_weights,
        "omni_weights": omni_weights,
        "omni_model": omni_model_path(),
        "omni_python": omni_py,
        "omni_python_ok": omni_py_ok,
        "omni_vendor_dir": omni_vendor,
        "omni_vendor_ok": omni_vendor_ok,
        "omni_cuda_ready": cuda_present and omni_py_ok,
        "clip_weights": clip_weights,
        "clip_dir": clip_dir,
        "clip_python": config.clip_python(),
        "clip_python_ok": _path_exists(config.clip_python()),
        "omni_min_free_mib": omni_min_free,
    }

    def state(key: str) -> tuple[bool, str | None]:
        """(available, reason)。reason 是**给用户看的人话**，不带卡号与路径。"""
        if key == "adaptive":
            # 帧差零依赖：scenedetect 是硬装依赖，缺了面板本来就起不来
            return True, None
        if key == "transnet":
            if not transnet_weights:
                return False, "模型权重未就位"
            if not has_ort:
                return False, "onnxruntime 未安装"
            if "transnet" not in registered:
                return False, "后端分支未接线"
            return True, None
        if key == "transnet_grad":
            # 渐变 head 与硬切 head 同源，依赖一致；差别只在后端是否把 535 读出来
            if not transnet_weights:
                return False, "模型权重未就位"
            if not has_ort:
                return False, "onnxruntime 未安装"
            if key not in registered:
                return False, "渐变 head 未接线"
            return True, None
        if key == "clip":
            # 依赖跑在**隔离 venv**（生产 .venv 没有 torch，CLIP 编码走子进程）。
            # 所以这里判「解释器在不在 + 权重在不在」，不是判面板进程里的 torch。
            clip_py = config.clip_python()
            if not clip_weights:
                return False, "模型权重未就位"
            if not _path_exists(clip_py):
                return False, "推理环境未就位（缺隔离 venv）"
            if key not in registered:
                return False, "后端分支未接线"
            return True, None
        if key == "omni":
            # 卡 t_31860d38：推理跑在**隔离 venv**（生产 .venv 没有 torch），所以判据是
            # 「解释器 + vendor + 权重 + 机器有卡 + 空闲显存」，不是面板进程里的 torch。
            if not omni_weights:
                return False, "模型权重未就位"
            if not omni_vendor_ok:
                return False, "推理代码未就位（缺 vendor/OmniShotCut）"
            if not omni_py_ok:
                return False, "推理环境未就位（缺隔离 venv）"
            if not cuda_present:
                # 卡片点名的两种原因之一：没有可用的 CUDA 推理环境
                return False, "需要 CUDA GPU，当前不可用"
            if free_mib < omni_min_free:
                # 另一种：卡在、但显存被别人吃掉了（典型是 ComfyUI）
                return False, "显存不足（ComfyUI 占用中）"
            if key not in registered:
                return False, "后端分支未接线"
            return True, None
        if key == "ensemble":
            # 追加约束（卡 t_31860d38）：ensemble = transnet_grad 打底 + CLIP 补刀，
            # 这两条缺任何一条，档位的真实行为就和它的名字/说明不符。
            missing = [k for k in ENSEMBLE_REQUIRED_CHANNELS if not state(k)[0]]
            if missing:
                names = "/".join(SPEC_NAMES.get(k, k) for k in missing)
                return False, f"缺少必需子通道：{names}"
            subs = [k for k in DETECTOR_KEYS if k != "ensemble" and state(k)[0]]
            if len(subs) < ENSEMBLE_MIN_CHANNELS:
                return False, f"可用子通道不足（当前 {len(subs)} 条）"
            if key not in registered:
                return False, "后端分支未接线"
            return True, None
        return False, "未知档位"

    detectors: list[dict[str, Any]] = []
    for spec in SPECS:
        available, reason = state(spec["key"])
        detectors.append({
            "key": spec["key"],
            "name": spec["name"],
            "builtin_default": bool(spec.get("builtin_default")),
            "tagline": spec["tagline"],
            "caps": [{"key": cap_key, "label": label, "on": bool(spec["caps"].get(cap_key))}
                     for cap_key, label in CAP_LABELS],
            "speed": dict(spec["speed"]),
            "limits": list(spec["limits"]),
            "deps": spec["deps"],
            "available": available,
            "reason": reason,
        })

    return {
        "detectors": detectors,
        "runtime": runtime,
        "probe_ms": round((time.monotonic() - started) * 1000.0, 1),
    }


_probe_lock = threading.Lock()
_probe_cache: tuple[float, dict[str, Any]] | None = None


def probe(force: bool = False) -> dict[str, Any]:
    """能力探测（带 TTL 缓存）。返回的 dict 是**新副本**，调用方改了不会污染缓存。"""
    global _probe_cache
    now = time.monotonic()
    with _probe_lock:
        if not force and _probe_cache and (now - _probe_cache[0]) < PROBE_TTL_SEC:
            return json.loads(json.dumps(_probe_cache[1]))
    fresh = _probe_uncached()
    with _probe_lock:
        _probe_cache = (time.monotonic(), fresh)
    return json.loads(json.dumps(fresh))


def detector_meta(key: str) -> dict[str, Any]:
    for spec in SPECS:
        if spec["key"] == key:
            return spec
    raise DetectorError(f"不认识的档位 {key!r}，可选：{'/'.join(DETECTOR_KEYS)}")


# --------------------------------------------------------------------------- #
# 落盘：全局默认 + 单条覆盖
# --------------------------------------------------------------------------- #


def settings_path() -> Path:
    raw = (os.environ.get(_SETTINGS_ENV) or "").strip()
    return Path(raw).expanduser() if raw else _DEFAULT_SETTINGS_PATH


_store_lock = threading.Lock()
_EMPTY_STORE: dict[str, Any] = {"version": 1, "global": None, "assets": {}}


def _read_store() -> dict[str, Any]:
    path = settings_path()
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return json.loads(json.dumps(_EMPTY_STORE))
    if not isinstance(data, dict):
        return json.loads(json.dumps(_EMPTY_STORE))
    data.setdefault("version", 1)
    data.setdefault("assets", {})
    if not isinstance(data.get("assets"), dict):
        data["assets"] = {}
    return data


def _write_store(data: dict[str, Any]) -> None:
    """原子写：临时文件 + `os.replace`。半截 JSON 等于把设置读坏，读坏就会静默回落默认档。"""
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(payload + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def read_global() -> dict[str, Any]:
    """全局默认档位 `{value, source, updated_at}`。没存过 → 出厂默认 adaptive。"""
    store = _read_store()
    entry = store.get("global") or {}
    value = entry.get("value")
    if isinstance(value, str) and value in DETECTOR_KEYS:
        return {"value": value, "source": "file", "updated_at": entry.get("updated_at")}
    return {"value": config.SCENE_DETECTOR_DEFAULT, "source": "default", "updated_at": None}


def save_global(value: str | None) -> dict[str, Any]:
    """写全局默认。**不可用档位一律拒收**：允许存进去，下一次拆镜就会用坏档跑，比报错更糟。"""
    key = str(value or "").strip().lower()
    detector_meta(key)  # 名字不对直接 DetectorError
    state = {d["key"]: d for d in probe()["detectors"]}[key]
    if not state["available"]:
        raise DetectorError(f"{state['name']} 当前不可用：{state['reason']}")
    with _store_lock:
        store = _read_store()
        store["global"] = {"value": key, "updated_at": _now_iso()}
        _write_store(store)
    return read_global()


def override_for(asset_id: int | str) -> dict[str, Any] | None:
    """单条覆盖 `{value, updated_at}`；没设过 → None（= 继承全局）。"""
    store = _read_store()
    entry = (store.get("assets") or {}).get(str(asset_id))
    if isinstance(entry, dict) and isinstance(entry.get("value"), str) \
            and entry["value"] in DETECTOR_KEYS:
        return {"value": entry["value"], "updated_at": entry.get("updated_at")}
    return None


def save_override(asset_id: int | str, value: str | None) -> dict[str, Any] | None:
    """写 / 清除单条覆盖（`value=None` 或空串 = 清除，回到继承全局）。"""
    key = str(value or "").strip().lower()
    with _store_lock:
        store = _read_store()
        assets = store.setdefault("assets", {})
        if not key:
            assets.pop(str(asset_id), None)
            _write_store(store)
            return None
        detector_meta(key)
        state = {d["key"]: d for d in probe()["detectors"]}[key]
        if not state["available"]:
            raise DetectorError(f"{state['name']} 当前不可用：{state['reason']}")
        assets[str(asset_id)] = {"value": key, "updated_at": _now_iso()}
        _write_store(store)
    return override_for(asset_id)


def effective_for(asset_id: int | str | None = None) -> str:
    """生效档位：单条覆盖 > 全局默认。cutter / scene worker 取档位只准走这里。"""
    if asset_id is not None:
        ov = override_for(asset_id)
        if ov:
            return ov["value"]
    return read_global()["value"]


def _usage(asset_id: int | str) -> dict[str, Any]:
    """本条镜头的 `shots.detector` 分布 —— 「这条用的是哪个档位」的**事实**来源。

    读不到库不算致命：面板其余部分照常，这里如实回 `ok=False`（页面写「未实测」，
    不许拿默认档冒充事实）。
    """
    from . import db  # 延迟导入：本模块会被模板/测试直接 import，别在导入期连库

    try:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT detector, COUNT(*) AS shots FROM shots WHERE asset_id = %s GROUP BY detector"
                " ORDER BY shots DESC", (asset_id,))
            rows = cur.fetchall()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}", "rows": []}
    return {"ok": True, "error": None,
            "rows": [{"detector": r["detector"], "shots": int(r["shots"])} for r in rows]}


def asset_state(asset_id: int | str) -> dict[str, Any]:
    global_ = read_global()
    ov = override_for(asset_id)
    return {
        "asset_id": str(asset_id),
        "global": global_["value"],
        "override": ov["value"] if ov else None,
        "effective": ov["value"] if ov else global_["value"],
        "updated_at": ov["updated_at"] if ov else None,
        "usage": _usage(asset_id),
    }


# --------------------------------------------------------------------------- #
# HTTP 路由（由 app.py 的 `detectors.register(app)` 挂上）
# --------------------------------------------------------------------------- #


def _payload() -> dict[str, Any]:
    probed = probe()
    return {
        "ok": True,
        "generated_at": _now_iso(),
        "probe_ms": probed["probe_ms"],
        "global": read_global(),
        "detectors": probed["detectors"],
        "runtime": probed["runtime"],
        "cap_labels": [{"key": k, "label": v} for k, v in CAP_LABELS],
    }


def register(app) -> None:
    """挂载 4 个路由。写端点已登记在 `tests/write_routes.py::WRITE_ROUTES`（守卫要求）。"""

    @app.get("/api/detectors", include_in_schema=False)
    def api_detectors() -> JSONResponse:
        return JSONResponse(_payload(), headers={"Cache-Control": "no-store"})

    @app.post("/api/detectors/global", include_in_schema=False)
    async def api_detectors_global(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        value = (body or {}).get("value") if isinstance(body, dict) else None
        try:
            saved = save_global(value)
        except DetectorError as exc:
            return JSONResponse({"ok": False, "error": "detector_rejected", "detail": str(exc)},
                                status_code=409)
        payload = _payload()
        payload["global"] = saved
        return JSONResponse(payload)

    @app.get("/api/detectors/assets/{asset_id}", include_in_schema=False)
    def api_detector_asset(asset_id: str) -> JSONResponse:
        if not asset_id.isdigit():
            return JSONResponse({"ok": False, "error": "invalid_asset_id"}, status_code=400)
        return JSONResponse({"ok": True, **asset_state(asset_id)},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/detectors/assets/{asset_id}", include_in_schema=False)
    async def api_detector_asset_save(asset_id: str, request: Request) -> JSONResponse:
        if not asset_id.isdigit():
            return JSONResponse({"ok": False, "error": "invalid_asset_id"}, status_code=400)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        value = (body or {}).get("value") if isinstance(body, dict) else None
        try:
            save_override(asset_id, value)
        except DetectorError as exc:
            return JSONResponse({"ok": False, "error": "detector_rejected", "detail": str(exc)},
                                status_code=409)
        return JSONResponse({"ok": True, **asset_state(asset_id)})
