"""向量化（embedding）：provider 三选 + 双水位 + 成本预估。

卡 `t_10a51f8f`。**本模块只做三件事**：算向量、存向量、把「还要算多少」说清楚。
检索接线（`panel/search.py`）是另一张卡的事，本模块不 import 它。

## 为什么是这三种 provider，而不是插件框架

用户拍板「provider 三选、不做插件注册机制」。三选覆盖了自托管能遇到的三种现实形态：

| provider | 形态 | 图像 | 文本 |
|---|---|---|---|
| `local` | 本机 GPU（transformers + torch，SigLIP2 / Chinese-CLIP） | ✅ | ✅ |
| `openai` | 任意 OpenAI 兼容 `POST {base}/v1/embeddings`（LM Studio / vLLM / 官方） | 仅当端点声明多模态 | ✅ |
| `ollama` | `POST {base}/api/embeddings` | ❌（ollama 没有图像 embedding 模型） | ✅ |

所以工厂就是一个字典，加第四个 provider = 加一个类 + 一行注册。`supports_images` 是
**能力位不是注释**：不支持时抛 `UnsupportedKind`，`/api/capabilities` 据此告诉前端
「这台机器现在不能以图搜镜」——绝不允许拿文本模型算图像向量然后当成功。

## 维度：物理约束在数据库里，代码只做人话前置

`shot_embeddings.embedding` 是**定长 `vector(768)`**（卡 t_2857ed17：无限长 `vector`
列上建不了 HNSW）。于是：

* 每个 provider 必须**自报 `dims`**（local 读 `config.projection_dim`，远程 provider
  用首次响应的实际长度），写库前断言 `dims == 768` 且 `len(vec) == dims`；
* 不符时抛 `DimsMismatch`，消息里直接说清「模型 X 输出 N 维，本库固定 768 维」——
  而不是让 psycopg 抛一句 `expected 768 dimensions, not 1024`。

## 双水位：候选集不是水位驱动的

水位（`embedding_watermarks`）只记「算到哪了」，**不是捞取条件**。捞取条件是
anti-join：`NOT EXISTS (select 1 from shot_embeddings where shot_id=s.shot_id and
kind=%s and model=%s)`。理由：打标晚到的镜 `shot_id` 可能比水位小，水位驱动的
`where shot_id > last` 会永远漏掉它们；anti-join 天然幂等、天然断点续跑，`--force`
只是把 anti-join 去掉。

两条水位判据**刻意不同**（卡面要求，别合成一条）：

* `image`：`keyframe_path IS NOT NULL` —— 拆镜完成即可算，不依赖 VLM；
* `text`：`tagged_at IS NOT NULL` **且**输入水位相等（038/039，卡 t_51643917 / t_ed02d7cf）——
  打标完成后才有文本可拼，而「有行」不等于「按当前输入算过」：`shots.text_inputs_sig`
  或字典措辞（`run_fp`）变了，存量向量的 `src_key` 就对不上，必须重算。
  指纹用 `text_inputs_sig`（039）而不是 tpl 的 `tpl_inputs_sig`（037）：文本载荷还吃
  direction / subject_class / subject_subclass 三个键，tpl 指纹不覆盖（那正是父卡声明的缺口）。
  只看行在不在会让文本向量在 tpl 回填后静默过期 —— 那正是 037/038 连着修的事故。
"""

from __future__ import annotations

import atexit
import codecs
import hashlib
import inspect
import json
import logging
import math
import os
import select
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import config, db

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

#: 向量维度。**这是数据库物理约束的镜像**（`shot_embeddings.embedding vector(768)`）。
#: 改这里必须同时改 schema（新开 034+ 分表），否则 DB 会拒。
DIMS = 768

#: 两种向量。image 与 text 是两个独立水位，不许合并。
KIND_IMAGE = "image"
KIND_TEXT = "text"
KINDS: tuple[str, ...] = (KIND_IMAGE, KIND_TEXT)

#: 队列里 embedding job 的 `summary.kind`（与 B 站导入 job 区分，认领时必须过滤）
JOB_KIND = "embedding"

#: job 显示名（面板旧队列列表直接显示 `batch_jobs.up_name`）
JOB_LABELS = {KIND_IMAGE: "语义向量·图像", KIND_TEXT: "语义向量·文本"}

#: 单批默认镜头数（GPU 吞吐与「心跳/取消响应」的折中：100 张 ≈ 2-4s）
BATCH_SIZE_DEFAULT = 100


# --------------------------------------------------------------------------- #
# 异常：每一条都是「人话」，因为最终会出现在设置页
# --------------------------------------------------------------------------- #
class EmbeddingError(RuntimeError):
    """向量化相关的所有可预期失败的基类。消息必须是**人话**（设置页直接显示）。"""


class ProviderUnavailable(EmbeddingError):
    """provider 不可用：依赖没装 / 服务没起 / 显存不够。"""


class DimsMismatch(EmbeddingError):
    """模型维度 ≠ 本库固定维度（768）。拒绝入库，绝不截断/补零。"""


class UnsupportedKind(EmbeddingError):
    """该 provider 不支持这种向量（如 ollama 算图像向量）。"""


class InsufficientVRAM(ProviderUnavailable):
    """显存不够（不是故障，是「现在轮不到我」）。worker 据此**安静退避**而不是判失败。"""


# --------------------------------------------------------------------------- #
# provider 抽象
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ProviderInfo:
    """provider 自报身份。`dims` 与 `model` 会写进 `shot_embeddings` 行。"""

    name: str
    model: str
    dims: int
    supports_images: bool
    supports_texts: bool
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "model": self.model,
            "dims": self.dims,
            "image": self.supports_images,
            "text": self.supports_texts,
            "detail": self.detail,
        }


class BaseProvider:
    """统一接口。**子类必须自报 dims**，不许「先算再问」。"""

    name = "base"
    #: 模型名。子类在 `__init__` 里覆盖；基类给个空串，让 `resolved_model()` /
    #: 日志能在没有子类实例时也安全取值（构造 provider 实例**不加载模型**）。
    model_name = ""

    def info(self) -> ProviderInfo:  # pragma: no cover - 抽象
        raise NotImplementedError

    def embed_images(self, paths: Sequence[str | Path]) -> list[list[float]]:
        raise UnsupportedKind(f"{self.name} 不支持图像向量")

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        raise UnsupportedKind(f"{self.name} 不支持文本向量")

    def probe(self) -> dict[str, Any]:
        """设置页「测试连接」：真实跑一次最小请求，返回延迟与维度。"""
        t0 = time.perf_counter()
        model_name = getattr(self, "model_name", "")
        try:
            info = self.info()
            vecs = self.embed_texts(["连接测试"])
            latency = round((time.perf_counter() - t0) * 1000, 1)
            got = len(vecs[0]) if vecs else 0
            if got != info.dims:
                return {"ok": False, "provider": self.name, "latency_ms": latency,
                        "reason": f"模型自报 {info.dims} 维，实测返回 {got} 维",
                        "model": info.model, "dims": got}
            return {"ok": True, "provider": self.name, "latency_ms": latency,
                    "model": info.model, "dims": got, "image": info.supports_images}
        except EmbeddingError as exc:
            # 注意：这里**不能再调 self.info()** —— 它正是刚失败的那一步（会二次抛，
            # 把「结构化失败」变成 500）。模型名从构造参数取。
            return {"ok": False, "provider": self.name,
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "reason": str(exc), "model": model_name}
        except Exception as exc:  # noqa: BLE001 - 探针不许把设置页带崩
            return {"ok": False, "provider": self.name,
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "reason": f"{type(exc).__name__}: {exc}", "model": model_name}

    def close(self) -> None:  # pragma: no cover - 释放资源
        return None

    def ping(self) -> tuple[bool, str]:
        """轻量连通性探测（不跑模型）。**默认 ok**：local provider 的可用性由 `info()` 证明。"""
        return True, ""


def _l2_normalize(vec: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if not norm:
        return [0.0] * len(vec)
    return [float(x) / norm for x in vec]


# --------------------------------------------------------------------------- #
# HTTP（只用标准库）
# --------------------------------------------------------------------------- #
#: 为什么不用 httpx/requests：worker 可能跑在**另一个解释器**（带 torch 的 embed venv），
#: 那里面装什么包不由本模块决定。`urllib.request` 是标准库，两个环境都一定有。
#: 远程 embedding 就是「POST 一个 JSON、读一个 JSON」，用不着客户端库。
def _post_json(url: str, payload: dict[str, Any], *, headers: dict[str, str] | None = None,
               timeout: float = 30.0) -> dict[str, Any]:
    import urllib.error  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 配置里的本机/自建端点
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200] if exc.fp else ""
        raise _HttpStatus(f"{url} 返回 {exc.code}：{detail}") from exc
    except urllib.error.URLError as exc:
        raise ConnectionRefusedError(str(exc.reason)) from exc
    except TimeoutError as exc:
        raise TimeoutError(f"{url} 超过 {timeout}s 没响应") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise EmbeddingError(f"{url} 返回的不是 JSON（前 200 字：{raw[:200]}）") from exc
    if not isinstance(data, dict):
        raise EmbeddingError(f"{url} 返回的 JSON 顶层不是对象（{type(data).__name__}）")
    return data


class _HttpStatus(Exception):
    """远端返回 4xx/5xx（内部用，转换成 ProviderUnavailable）。"""


def _get_json(url: str, *, headers: dict[str, str] | None = None,
              timeout: float = 10.0) -> dict[str, Any]:
    """GET 一个 JSON（只用于「这个端点到底活着吗」的轻量探测）。"""
    import urllib.error  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

    req = urllib.request.Request(url, method="GET")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 配置里的本机/自建端点
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise _HttpStatus(f"{url} 返回 {exc.code}") from exc
    except Exception as exc:  # noqa: BLE001
        raise ConnectionError(f"{url} 连不上（{type(exc).__name__}: {exc}）") from exc
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}



# --------------------------------------------------------------------------- #
# local：本机 GPU（transformers）
# --------------------------------------------------------------------------- #
class LocalProvider(BaseProvider):
    """本机 GPU 向量化。

    **惰性加载**：panel 进程（Lite 镜像）没有 torch，`import panel.embedding` 必须照常成功；
    只有真正要算向量时才 import torch/transformers 并 load 模型。

    显存让路：加载前查目标卡的空闲显存，低于 `min_free_mb` 就抛 `ProviderUnavailable`
    （退避，不 OOM）。这条不是洁癖——本机 GPU 上还跑着 LM Studio(24GB) 与 ComfyUI(10GB)，
    抢显存会把**别人的**作业弄挂。
    """

    name = "local"

    def __init__(self, model: str | None = None, *, device: str | None = None,
                 batch_size: int | None = None, min_free_mb: int | None = None) -> None:
        self.model_name = model or config.EMBEDDING_LOCAL_MODEL
        self.device_pref = device or config.EMBEDDING_LOCAL_DEVICE
        self.batch_size = int(batch_size or config.EMBEDDING_LOCAL_BATCH)
        self.min_free_mb = int(min_free_mb if min_free_mb is not None
                               else config.EMBEDDING_LOCAL_MIN_FREE_MB)
        self._model = None
        self._processor = None
        self._torch = None
        self._device = ""
        self._dims = 0

    # -- 加载 ------------------------------------------------------------- #
    def _import_stack(self):
        try:
            import torch  # noqa: PLC0415 - 惰性
            import transformers  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            raise ProviderUnavailable(
                "本机向量模型需要 torch + transformers，当前 Python 环境没装"
                f"（{type(exc).__name__}: {exc}）。Lite 镜像不含这两个依赖；"
                "请改用 openai/ollama，或装 Full 依赖：uv pip install torch transformers pillow"
            ) from exc
        return torch, transformers

    def _resolve_device(self, torch) -> str:
        pref = (self.device_pref or "auto").strip()
        if pref == "auto":
            return "cuda:0" if torch.cuda.is_available() else "cpu"
        if pref.startswith("cuda") and not torch.cuda.is_available():
            raise ProviderUnavailable(f"配置要求 {pref}，但 torch 看不到 CUDA（驱动或镜像问题）")
        return pref

    def _free_mb(self, device: str) -> int:
        """目标卡的空闲显存（MB）。取不到返回 -1（视为未知，不拦）。"""
        if not device.startswith("cuda"):
            return -1
        idx = device.split(":", 1)[1] if ":" in device else "0"
        try:
            out = subprocess.run(
                ["nvidia-smi", "--query-gpu=index,memory.free",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return -1
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and parts[0] == idx:
                try:
                    return int(float(parts[1]))
                except ValueError:
                    return -1
        return -1

    def _load(self):
        if self._model is not None:
            return
        torch, transformers = self._import_stack()
        device = self._resolve_device(torch)
        free = self._free_mb(device)
        if free >= 0 and free < self.min_free_mb:
            raise InsufficientVRAM(
                f"{device} 空闲显存 {free}MB < 需要的 {self.min_free_mb}MB，"
                "现在算向量会和别的 GPU 作业抢显存（会 OOM）。等显存空出来再跑。"
            )
        try:
            processor = transformers.AutoProcessor.from_pretrained(self.model_name)
            model = transformers.AutoModel.from_pretrained(self.model_name)
        except Exception as exc:  # noqa: BLE001
            raise ProviderUnavailable(
                f"加载本机向量模型 {self.model_name} 失败：{type(exc).__name__}: {exc}。"
                "检查模型是否已下载（HF 缓存）或名字是否拼对。"
            ) from exc
        if device.startswith("cuda"):
            model = model.to(device)
        model.eval()
        self._torch, self._processor, self._model, self._device = torch, processor, model, device
        # 维度**实测**，不读 config：SigLIP2 的 config 里没有顶层 `projection_dim`
        # （在 `text_config.projection_size`），Chinese-CLIP 才有顶层 `projection_dim`。
        # 与其猜字段名，不如跑一次真实 forward 看输出宽度 —— 这也正是「自报 dims」该有的证据。
        dims = self._measure_dims()
        if dims != DIMS:
            raise DimsMismatch(
                f"模型 {self.model_name} 输出 {dims} 维，本库 embedding 列固定 {DIMS} 维"
                f"（`shot_embeddings.embedding vector({DIMS})`）。换 768 维模型，或新开分表。"
            )
        self._dims = dims

    def _text_kwargs(self) -> dict[str, Any]:
        tok = getattr(self._processor, "tokenizer", None)
        max_len = getattr(tok, "model_max_length", 64)
        if not isinstance(max_len, int) or not (0 < max_len < 4096):
            max_len = 64
        # SigLIP 的文本塔要求定长（padding="max_length"）；Chinese-CLIP 同样接受。
        # max_length 取 min(模型上限, 64)：Chinese-CLIP 的位置编码只有 52。
        return dict(padding="max_length", truncation=True, max_length=min(max_len, 64),
                    return_tensors="pt")

    def _measure_dims(self) -> int:
        inputs = self._processor(text=["dims probe"], **self._text_kwargs())
        inputs = {k: (v.to(self._device) if hasattr(v, "to") else v)
                  for k, v in inputs.items()}
        with self._torch.inference_mode():
            feats = self._extract_text_features(self._model.get_text_features(**inputs))
        return int(feats.shape[-1])


    def info(self) -> ProviderInfo:
        # panel 进程（Lite 镜像）没有 torch：不在本进程 load 模型，而是用**将来真正
        # 跑这个 provider 的那个解释器**（`INSP_EMBEDDING_PYTHON`）探一次
        # 模型 config。这样设置页看到的能力位是运行态事实，不是「配置文件写了什么」。
        if self._model is None and not self._has_torch():
            return self._probe_info_via_python()
        self._load()
        return ProviderInfo(self.name, self.model_name, self._dims, True, True,
                            detail=f"device={self._device}")

    def probe(self) -> dict[str, Any]:
        """设置页「测试连接」：local 在**真正会跑模型的那个解释器**里探。

        panel 进程没有 torch，直接 `embed_texts` 必然报「没装 torch」—— 那不是用户的错，
        是探针跑错了地方。所以这里把探测整个丢给 `EMBEDDING_PYTHON`。

        **探针没跑成也不许回退到进程内 probe**（卡 t_3bddd551）：panel 进程内 probe 必然
        报 `No module named 'torch'`，那会把「探针跑错地方」伪装成「模型没装」——
        用户看到的是「本地 GPU 连不上」，而 GPU 完全正常。`_probe_via_subprocess()`
        永远返回结构化结果（成功或带真因的失败），没有 None 可回退。
        """
        if self._model is None and not self._has_torch():
            return self._probe_via_subprocess()
        return super().probe()

    def _probe_via_subprocess(self) -> dict[str, Any]:
        """在带 torch 的解释器里跑一次最小探测。**永远返回 dict**（成功或带真因的失败）。

        失败分类写在 `probe_error`（正常路径没有这个键）：`interpreter_missing` /
        `worker_missing` / `spawn_failed` / `timeout` / `nonzero_exit` / `no_json`。
        每一类都写「探针没跑成 + 真因」，绝不把「探针没跑起来」说成「模型没装」。
        """
        py = config.EMBEDDING_PYTHON
        worker = config.REPO_ROOT / "scripts" / "embedding_worker.py"
        t0 = time.perf_counter()

        def _fail(kind: str, reason: str, **extra: Any) -> dict[str, Any]:
            out: dict[str, Any] = {
                "ok": False, "provider": self.name,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "model": self.model_name, "reason": reason, "probe_error": kind,
            }
            out.update(extra)
            return out

        if not py or not Path(py).is_file():
            return _fail(
                "interpreter_missing",
                "本机向量模型需要 torch，但找不到带 torch 的解释器"
                f"（INSP_EMBEDDING_PYTHON={py or '未设置'} 不存在）；面板进程自己也没有 torch，"
                "没法在本进程里跑模型。装 Full 依赖后把该变量指向它的 python。")
        if not worker.is_file():
            return _fail("worker_missing", f"探针脚本不存在：{worker}（代码树不完整？）")
        try:
            res = subprocess.run([py, str(worker), "--probe-only", "--provider", "local",
                                  "--model", self.model_name, "--no-preflight"],
                                 capture_output=True, text=True,
                                 cwd=str(config.REPO_ROOT), timeout=180)
        except subprocess.TimeoutExpired:
            return _fail("timeout", "探针子进程超过 180s 没结束（模型加载卡住？）",
                         interpreter=str(py))
        except (OSError, subprocess.SubprocessError) as exc:
            return _fail("spawn_failed",
                         f"探针子进程起不来（{type(exc).__name__}: {exc}）",
                         interpreter=str(py))
        if res.returncode != 0:
            tail = ((res.stderr or "").strip() or (res.stdout or "").strip())[-300:]
            return _fail("nonzero_exit",
                         f"探针子进程失败（rc={res.returncode}）：{tail}",
                         interpreter=str(py), returncode=res.returncode)
        for line in reversed((res.stdout or "").splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict) and "ok" in data:
                data["probed_by"] = f"subprocess:{py}"
                return data
        # rc=0 却没有结果行：这就是「探针被闸掉/跑错分支」的指纹（旧行为：返回 None →
        # 调用方回退到进程内 probe → 假报「没装 torch」）。现在如实报出来。
        tail = (res.stdout or "").strip()[-300:]
        return _fail(
            "no_json",
            "探针子进程没返回结果（rc=0 但 stdout 里没有一行 {\"ok\":…} JSON）——"
            "这不是「模型没装」，是探针没跑起来。stdout 尾部：" + (tail or "(空)"),
            interpreter=str(py))

    @staticmethod
    def _has_torch() -> bool:
        import importlib.util  # noqa: PLC0415

        return importlib.util.find_spec("torch") is not None

    def _probe_info_via_python(self) -> ProviderInfo:
        py = config.EMBEDDING_PYTHON
        if not py or not Path(py).is_file():
            raise ProviderUnavailable(
                "本机向量模型需要 torch，当前解释器没有，且找不到带 torch 的解释器"
                f"（INSP_EMBEDDING_PYTHON={py or '未设置'}）。"
                "装 Full 依赖后把该变量指向它的 python。")
        code = (
            "import json,sys;"
            "from transformers import AutoConfig;"
            "c=AutoConfig.from_pretrained(sys.argv[1]);"
            "d=0;"
            "objs=[c,getattr(c,'text_config',None),getattr(c,'vision_config',None)];"
            "attrs=('projection_dim','projection_size');"
            "d=next((int(getattr(o,a)) for o in objs if o is not None for a in attrs"
            " if getattr(o,a,None)),0);"
            "print(json.dumps({'dims':d}))"
        )
        try:
            res = subprocess.run([py, "-c", code, self.model_name],
                                 capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ProviderUnavailable(
                f"用 {py} 探测模型 {self.model_name} 失败：{type(exc).__name__}: {exc}") from exc
        if res.returncode != 0:
            raise ProviderUnavailable(
                f"{py} 读不到模型 {self.model_name}：{(res.stderr or '').strip()[-300:]}")
        try:
            dims = int(json.loads(res.stdout.strip().splitlines()[-1])["dims"])
        except Exception as exc:  # noqa: BLE001
            raise ProviderUnavailable(f"探测输出无法解析：{res.stdout[:200]}") from exc
        if dims and dims != DIMS:
            raise DimsMismatch(
                f"模型 {self.model_name} 输出 {dims} 维，本库 embedding 列固定 {DIMS} 维。")
        return ProviderInfo(self.name, self.model_name, dims or DIMS, True, True,
                            detail=f"python={py}（未在本进程加载）")


    # -- 计算 ------------------------------------------------------------- #
    @staticmethod
    def _extract_text_features(out) -> Any:
        """文本塔取**原始 [CLS]**（`last_hidden_state[:, 0]`），**不取** `pooler_output`。

        为什么（卡 t_af2aa9a1 实测，6000 行无偏样本、同一份 `payload_v3`）：

        | 查询 | `pooler_output` | `[CLS]` |
        |---|---|---|
        | 猫（top20 含猫） | 3/20 | **20/20** |
        | 黄昏云海（top10 相关） | 7/10 | **10/10** |
        | 城市夜景（top20 相关） | 12/20 | **20/20** |

        `ChineseCLIPModel.get_text_features` 在 transformers 5.x 返回
        `BaseModelOutputWithPooling`，其中 `pooler_output` 是 **BERT 的 NSP pooler**
        （`tanh(dense([CLS]))`，为句对分类训练），不是 CLIP 的检索向量。拿它当文本身份，
        文本身份空间是失真的：实测「猫」到猫描述的余弦距离 0.563、到「纯黑画面，无任何
        视觉元素」却是 0.433 —— 裸物体词根本召不回物体。

        为什么用 [CLS] 而不是模型本该用的 `text_projection([CLS])`（512 维）：投影空间
        略好（19/20 vs 20/20，同一个量级），但要改 `DIMS` 与 `shot_embeddings.embedding`
        的列类型（vector(768)）+ 全量重灌，那是另一张卡的迁移；[CLS] 仍是 768 维，
        只改取形就能拿到绝大部分收益。**取形一变就必须动水位**（见 `TEXT_VECTOR_SPACE`），
        否则「换了坐标系」不会让任何一行判旧 —— 本卡修的就是这类说谎的水位。
        """
        if hasattr(out, "shape"):      # 老版本 transformers 直接返回 tensor
            return out
        hidden = getattr(out, "last_hidden_state", None)
        if hidden is not None:
            return hidden[:, 0]
        return LocalProvider._extract_features(out)

    @staticmethod
    def _extract_features(out) -> Any:
        """图像侧取形：`get_image_features` 的返回形状在 transformers 5.x 变成了
        `BaseModelOutputWithPooling`（而不是 tensor）。两种形状都认 —— 换 transformers
        大版本不该让向量化静默算错。

        文本侧**不走这里**（见 `_extract_text_features`）：图像向量当前没有检索消费者
        （`shot_embeddings(kind='image')` 只写不读），所以本卡不动它，避免「改了取形却
        没重灌图像向量」这种半新半旧的静默不一致。
        """
        if hasattr(out, "shape"):
            return out
        pooled = getattr(out, "pooler_output", None)
        if pooled is not None:
            return pooled
        raise EmbeddingError(
            f"模型的 feature 输出形状无法识别（{type(out).__name__}）："
            "既不是 tensor 也没有 pooler_output")

    def _post(self, feats) -> list[list[float]]:
        torch = self._torch
        feats = self._extract_features(feats)
        with torch.inference_mode():
            out = torch.nn.functional.normalize(feats.float(), dim=-1)
        return out.cpu().tolist()

    def embed_images(self, paths: Sequence[str | Path]) -> list[list[float]]:
        self._load()
        if not paths:
            return []
        try:
            from PIL import Image  # noqa: PLC0415 - 惰性（Pillow 只在 local 用）
        except Exception as exc:  # noqa: BLE001
            raise ProviderUnavailable(
                f"本机图像向量需要 Pillow，当前环境没装（{type(exc).__name__}）") from exc
        out: list[list[float]] = []
        for start in range(0, len(paths), self.batch_size):
            chunk = list(paths[start:start + self.batch_size])
            images = []
            for p in chunk:
                with Image.open(p) as im:
                    images.append(im.convert("RGB"))
            inputs = self._processor(images=images, return_tensors="pt")
            inputs = {k: (v.to(self._device) if hasattr(v, "to") else v)
                      for k, v in inputs.items()}
            feats = self._model.get_image_features(**inputs)
            out.extend(self._post(feats))
        return out

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        self._load()
        if not texts:
            return []
        kwargs = self._text_kwargs()
        out: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            chunk = [str(t) for t in texts[start:start + self.batch_size]]
            inputs = self._processor(text=chunk, **kwargs)
            inputs = {k: (v.to(self._device) if hasattr(v, "to") else v)
                      for k, v in inputs.items()}
            feats = self._model.get_text_features(**inputs)
            out.extend(self._post(self._extract_text_features(feats)))
        return out


# --------------------------------------------------------------------------- #
# openai：任意 OpenAI 兼容 /v1/embeddings
# --------------------------------------------------------------------------- #
class OpenAIProvider(BaseProvider):
    """任意 OpenAI 兼容端点（LM Studio / vLLM / 官方）。

    `multimodal` 必须由**配置显式声明**：OpenAI 官方的文本 embedding 端点不收图像，
    猜错会得到「维度看着对、语义全错」的向量。默认 False，图像请求直接
    `UnsupportedKind`，绝不把文本向量冒充图像向量。
    """

    name = "openai"

    def __init__(self, *, base_url: str | None = None, api_key: str | None = None,
                 model: str | None = None, dims: int | None = None,
                 multimodal: bool | None = None, timeout: float | None = None) -> None:
        self.base_url = (base_url or config.EMBEDDING_OPENAI_BASE_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else config.EMBEDDING_OPENAI_KEY
        self.model_name = model or config.EMBEDDING_OPENAI_MODEL
        self.declared_dims = int(dims if dims is not None else config.EMBEDDING_OPENAI_DIMS)
        self.multimodal = bool(config.EMBEDDING_OPENAI_MULTIMODAL if multimodal is None
                               else multimodal)
        self.timeout = float(timeout or config.EMBEDDING_HTTP_TIMEOUT)
        self._dims = 0

    def _post(self, payload: dict[str, Any]) -> list[list[float]]:
        url = f"{self.base_url}/embeddings"
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        last: Exception | None = None
        for attempt in range(2):
            try:
                data = _post_json(url, payload, headers=headers, timeout=self.timeout)
                rows = data.get("data") or []
                vecs = [list(map(float, r.get("embedding") or [])) for r in rows]
                if not vecs:
                    raise ProviderUnavailable(
                        f"{url} 返回空 embedding（响应键：{list(data)[:5]}）")
                return vecs
            except _HttpStatus as exc:
                raise ProviderUnavailable(str(exc)) from exc
            except ProviderUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001
                last = exc
                time.sleep(0.4 * (attempt + 1))
        raise ProviderUnavailable(
            f"连不上 {self.base_url}（{type(last).__name__}: {last}）。"
            "检查服务是否启动、地址/端口对不对、模型名是否存在。"
        )

    def info(self) -> ProviderInfo:
        dims = self.declared_dims or self._dims or DIMS
        return ProviderInfo(self.name, self.model_name, dims, self.multimodal, True,
                            detail=f"base_url={self.base_url}")

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        payload: dict[str, Any] = {"model": self.model_name,
                                   "input": [str(t) for t in texts]}
        if config.EMBEDDING_OPENAI_SEND_DIMENSIONS and self.declared_dims:
            payload["dimensions"] = self.declared_dims
        vecs = self._post(payload)
        if not self._dims:
            self._dims = len(vecs[0])
            self._check_dims(self._dims)
        return vecs

    def embed_images(self, paths: Sequence[str | Path]) -> list[list[float]]:
        if not self.multimodal:
            raise UnsupportedKind(
                f"openai 端点（{self.base_url} / {self.model_name}）没有声明多模态 embedding；"
                "以图搜镜请用 local provider。"
            )
        if not paths:
            return []
        items: list[dict[str, Any]] = []
        for p in paths:
            raw = Path(p).read_bytes()
            b64 = codecs.encode(raw, "base64").decode()
            items.append({"type": "image_url",
                          "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
        vecs = self._post({"model": self.model_name, "input": items})
        if not self._dims:
            self._dims = len(vecs[0])
            self._check_dims(self._dims)
        return vecs

    @staticmethod
    def _check_dims(got: int) -> None:
        if got != DIMS:
            raise DimsMismatch(
                f"端点实测输出 {got} 维，本库 embedding 列固定 {DIMS} 维。"
                "换 768 维模型（如 nomic-embed-text 768），或新开分表。"
            )

    def ping(self) -> tuple[bool, str]:
        """`GET {base}/models` —— 端点活着吗？（`info()` 只读配置，不能当「可用」的证据）"""
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            data = _get_json(f"{self.base_url}/models", headers=headers, timeout=5.0)
        except _HttpStatus as exc:
            return False, f"{exc}（检查 base_url 是否带了 /v1、密钥是否有效）"
        except Exception as exc:  # noqa: BLE001
            return False, f"连不上 {self.base_url}：{exc}"
        ids = [m.get("id") for m in (data.get("data") or []) if isinstance(m, dict)]
        if self.model_name not in ids:
            return False, (f"端点活着，但没有模型 {self.model_name!r}"
                           f"（现有：{', '.join(str(i) for i in ids[:5]) or '空'}）")
        return True, ""


# --------------------------------------------------------------------------- #
# ollama
# --------------------------------------------------------------------------- #
class OllamaProvider(BaseProvider):
    """ollama：`POST /api/embeddings`（逐条，旧版也支持）。

    **不支持图像**：ollama 的模型库没有图像 embedding 模型（llava 是生成式）。
    与其猜，不如抛 `UnsupportedKind` —— 能力位如实告诉前端。
    """

    name = "ollama"

    def __init__(self, *, base_url: str | None = None, model: str | None = None,
                 timeout: float | None = None) -> None:
        self.base_url = (base_url or config.EMBEDDING_OLLAMA_BASE_URL).rstrip("/")
        self.model_name = model or config.EMBEDDING_OLLAMA_MODEL
        self.timeout = float(timeout or config.EMBEDDING_HTTP_TIMEOUT)
        self._dims = 0

    def _embed_one(self, text: str) -> list[float]:
        url = f"{self.base_url}/api/embeddings"
        try:
            data = _post_json(url, {"model": self.model_name, "prompt": text},
                              timeout=self.timeout)
        except _HttpStatus as exc:
            raise ProviderUnavailable(
                f"{exc}（模型 {self.model_name} 是否已 pull？）") from exc
        except Exception as exc:  # noqa: BLE001
            raise ProviderUnavailable(
                f"连不上 ollama {self.base_url}（{type(exc).__name__}: {exc}）。"
                "检查 ollama 是否启动（ollama serve）、端口是否 11434。"
            ) from exc
        vec = data.get("embedding")
        if not vec:
            raise ProviderUnavailable(f"{url} 返回空 embedding（响应键：{list(data)[:5]}）")
        return list(map(float, vec))

    def info(self) -> ProviderInfo:
        return ProviderInfo(self.name, self.model_name, self._dims or DIMS, False, True,
                            detail=f"base_url={self.base_url}")

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for t in texts:
            vec = self._embed_one(str(t))
            if not self._dims:
                self._dims = len(vec)
                if self._dims != DIMS:
                    raise DimsMismatch(
                        f"ollama 模型 {self.model_name} 输出 {self._dims} 维，"
                        f"本库固定 {DIMS} 维（nomic-embed-text 是 768）。换模型或新开分表。")
            out.append(vec)
        return out

    def ping(self) -> tuple[bool, str]:
        """`GET /api/tags` —— ollama 活着吗、模型 pull 了吗？"""
        try:
            data = _get_json(f"{self.base_url}/api/tags", timeout=5.0)
        except _HttpStatus as exc:
            return False, f"{exc}（ollama 服务在跑但接口异常）"
        except Exception as exc:  # noqa: BLE001
            return False, (f"连不上 ollama {self.base_url}：{exc}"
                           "（ollama serve 起了吗？端口是 11434 吗？）")
        names = [m.get("name") or m.get("model") for m in (data.get("models") or [])
                 if isinstance(m, dict)]
        base = self.model_name.split(":")[0]
        if not any(str(n).split(":")[0] == base for n in names if n):
            return False, (f"ollama 活着，但没有模型 {self.model_name!r}"
                           f"（现有：{', '.join(str(n) for n in names[:5]) or '空'}，"
                           f"先 `ollama pull {self.model_name}`）")
        return True, ""


# --------------------------------------------------------------------------- #
# 工厂（字典，不是插件注册表）
# --------------------------------------------------------------------------- #
PROVIDER_NAMES: tuple[str, ...] = ("local", "openai", "ollama")

_CACHE: dict[str, BaseProvider] = {}

#: 能力探测缓存（provider 名字 → (monotonic, 结果)）。设置页每次刷新不该起子进程。
_PROBE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
PROBE_TTL = 60.0


#: query 向量缓存：`(provider, model, text)` → `(写入时刻, 向量)`。
#: 为什么需要它（卡 t_203d84b1 #5）：翻页 / 重复搜索会带着**同一个** q 再打一次
#: `/api/search`，而每次编码都要跑一遍模型。命中缓存 = 0ms，且与向量规模无关。
_QUERY_CACHE: "OrderedDict[tuple[str, str, str], tuple[float, list[float]]]" = OrderedDict()
QUERY_CACHE_MAX = 256


def reset_query_cache() -> None:
    """清 query 缓存与常驻编码进程（测试用；设置页改完模型也该清）。"""
    _QUERY_CACHE.clear()
    _QUERY_SERVER.close()


def _cache_get(key: tuple[str, str, str]) -> list[float] | None:
    ttl = float(config.EMBEDDING_QUERY_CACHE_TTL or 0)
    if ttl <= 0:
        return None
    hit = _QUERY_CACHE.get(key)
    if not hit:
        return None
    if time.time() - hit[0] > ttl:
        _QUERY_CACHE.pop(key, None)
        return None
    _QUERY_CACHE.move_to_end(key)
    return hit[1]


def _cache_put(key: tuple[str, str, str], vec: list[float]) -> None:
    if float(config.EMBEDDING_QUERY_CACHE_TTL or 0) <= 0 or not vec:
        return
    _QUERY_CACHE[key] = (time.time(), list(vec))
    _QUERY_CACHE.move_to_end(key)
    while len(_QUERY_CACHE) > QUERY_CACHE_MAX:
        _QUERY_CACHE.popitem(last=False)


class _WarmQueryServer:
    """常驻 query 编码子进程的客户端（卡 t_203d84b1 #5）。

    病根：panel 进程（Lite 镜像）没有 torch，`embed_query` 原来每次请求都
    `subprocess.run([EMBEDDING_PYTHON, "-c", ...])` —— **每个 query 都重新起解释器、
    重新 import torch、重新加载 1.9GB 模型**。实测 8.0s/次，与向量规模无关（100 条向量
    时也是 7.9s），用户体验上等于语义检索不可用。

    本类把「起进程 + 加载模型」摊销成**一次**：子进程
    （`scripts/query_embed_server.py`）常驻，请求走 stdin/stdout 的 JSON 行协议，
    之后每条 query 只付一次前向（实测几十毫秒）。

    三条不变量：
      1. **父死子退**：子进程读 stdin，EOF 即退出 —— panel 重启不会留孤儿进程；
      2. **空闲让卡**：子进程 `--idle-sec` 无请求就自己退出，把 ~2GB 显存还回去
         （本机还跑着 tagger / ComfyUI，常驻不放是拿别人的作业冒险）；
      3. **失败不撒谎**：起不来 / 超时 / 协议错 → 返回 None，调用方回退到原来的
         一次性子进程（行为与修复前完全一致，不会因为新路径坏掉而丢语义检索）。
    """

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._model = ""
        self._lock = threading.Lock()

    # -- 生命周期 ---------------------------------------------------------- #
    def _spawn(self, model_name: str) -> subprocess.Popen | None:
        py = config.EMBEDDING_PYTHON
        script = config.REPO_ROOT / "scripts" / "query_embed_server.py"
        if not py or not Path(py).is_file() or not script.is_file():
            return None
        try:
            proc = subprocess.Popen(
                [py, "-u", str(script), "--model", model_name,
                 "--idle-sec", str(float(config.EMBEDDING_QUERY_IDLE_SEC or 0)),
                 "--min-free-mb", str(int(config.EMBEDDING_QUERY_MIN_FREE_MB))],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                # 子进程日志走 stderr 会没人读（PIPE 写满就阻塞）⇒ 直接丢掉；
                # 它自己的错误通过 JSON 响应体回传（协议里带 error 字段）。
                stderr=subprocess.DEVNULL,
                cwd=str(config.REPO_ROOT),
            )
        except OSError as exc:
            logger.warning("常驻 query 编码进程起不来：%s", exc)
            return None
        self._proc = proc
        self._model = model_name
        return proc

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.SubprocessError:
            proc.kill()

    # -- 请求 -------------------------------------------------------------- #
    def request(self, text: str, model_name: str) -> list[float] | None:
        """要一条 query 向量；任何异常都返回 None（调用方回退一次性子进程）。"""
        with self._lock:
            proc = self._proc
            if proc is not None and (proc.poll() is not None or self._model != model_name):
                self.close()
                proc = None
            if proc is None:
                proc = self._spawn(model_name)
            if proc is None:
                return None
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write((json.dumps({"text": text, "model": model_name},
                                             ensure_ascii=False) + "\n").encode())
                proc.stdin.flush()
                line = self._readline(proc, float(config.EMBEDDING_QUERY_TIMEOUT))
            except (OSError, ValueError) as exc:
                logger.warning("常驻 query 编码进程通信失败：%s", exc)
                self.close()
                return None
            if line is None:
                self.close()
                return None
            try:
                data = json.loads(line)
            except ValueError:
                logger.warning("常驻 query 编码进程返回非 JSON：%r", line[:200])
                self.close()
                return None
            if not isinstance(data, dict) or data.get("error"):
                logger.warning("常驻 query 编码进程报错：%s",
                               (data or {}).get("error") if isinstance(data, dict) else data)
                return None
            vec = data.get("vec")
            if isinstance(vec, list) and len(vec) == DIMS:
                return [float(x) for x in vec]
            logger.warning("常驻 query 编码进程返回的向量维度不对：%s",
                           len(vec) if isinstance(vec, list) else type(vec).__name__)
            return None

    @staticmethod
    def _readline(proc: subprocess.Popen, timeout: float) -> str | None:
        """带超时读一行（首条请求含模型加载，给足 timeout）。超时返回 None。"""
        assert proc.stdout is not None
        deadline = time.monotonic() + max(1.0, timeout)
        chunks = bytearray()
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                logger.warning("常驻 query 编码进程超时（>%.0fs）", timeout)
                return None
            ready, _, _ = select.select([proc.stdout], [], [], min(remain, 5.0))
            if not ready:
                if proc.poll() is not None:
                    return None
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                return None
            chunks.extend(chunk)
            if b"\n" in chunks:
                line, _, _rest = bytes(chunks).partition(b"\n")
                return line.decode("utf-8", "replace").strip()


_QUERY_SERVER = _WarmQueryServer()
atexit.register(_QUERY_SERVER.close)


def embed_query(text: str, provider_name: str | None = None) -> list[float]:
    """生成单条查询文本的 embedding 向量（768 维）。

    三级路径（卡 t_203d84b1 #5，实测 8.0s/query → 常驻后几十毫秒）：
      1. **短 TTL 缓存**：同一个 q 在 TTL 内直接命中（翻页 / 重复搜索 0ms）；
      2. **常驻 query 编码进程**：本进程没有 torch 时（Lite 面板），模型只加载一次；
      3. **一次性子进程兜底**：常驻进程起不来时退回修复前的行为，绝不因此丢语义检索。
    """
    want = (text or "").strip()
    if not want:
        return []
    prov = provider(provider_name)
    key = (prov.name, prov.model_name, want)
    cached = _cache_get(key)
    if cached:
        return cached
    vec: list[float] = []
    if isinstance(prov, LocalProvider) and not prov._has_torch():
        vec = _QUERY_SERVER.request(want, prov.model_name) or []
        if not vec:
            vec = _embed_query_via_subprocess(want, prov.model_name)
    else:
        vecs = prov.embed_texts([want])
        vec = vecs[0] if vecs else []
    _cache_put(key, vec)
    return vec


def _embed_query_via_subprocess(text: str, model_name: str) -> list[float]:
    py = config.EMBEDDING_PYTHON
    if not py or not Path(py).is_file():
        raise ProviderUnavailable(
            "本机向量模型需要 torch，当前解释器没有，且找不到带 torch 的解释器"
            f"（INSP_EMBEDDING_PYTHON={py or '未设置'}）。"
        )
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "repo = Path(sys.argv[1]).resolve()\n"
        "if str(repo) not in sys.path:\n"
        "    sys.path.insert(0, str(repo))\n"
        "from panel import embedding\n"
        "p = embedding.LocalProvider(model=sys.argv[2])\n"
        "vecs = p.embed_texts([sys.argv[3]])\n"
        "print(json.dumps(vecs[0] if vecs else []))\n"
    )
    try:
        res = subprocess.run(
            [py, "-c", code, str(config.REPO_ROOT), model_name, text],
            capture_output=True, text=True,
            cwd=str(config.REPO_ROOT), timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProviderUnavailable(f"子进程运行 embedding 失败: {type(exc).__name__}: {exc}") from exc
    if res.returncode != 0:
        raise ProviderUnavailable(f"子进程计算向量失败: {(res.stderr or '').strip()[-300:]}")
    for line in reversed((res.stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("["):
            continue
        try:
            vec = json.loads(line)
            if isinstance(vec, list) and len(vec) == DIMS:
                return [float(x) for x in vec]
        except ValueError:
            continue
    raise ProviderUnavailable(f"子进程未返回合法 768 维向量: {(res.stdout or '')[:200]}")


def provider(name: str | None = None, *, fresh: bool = False) -> BaseProvider:
    """取 provider 实例（按名字缓存，模型加载一次）。名字不认识 → 人话报错。"""
    key = (name or config.EMBEDDING_PROVIDER or "local").strip().lower()
    if key not in PROVIDER_NAMES:
        raise ProviderUnavailable(
            f"不认识的向量 provider {key!r}，可选：{'/'.join(PROVIDER_NAMES)}")
    if fresh:
        _CACHE.pop(key, None)
    if key not in _CACHE:
        _CACHE[key] = {"local": LocalProvider, "openai": OpenAIProvider,
                       "ollama": OllamaProvider}[key]()
    return _CACHE[key]


def reset_providers() -> None:
    """测试与「设置页改完 env 立刻生效」用。"""
    for p in list(_CACHE.values()):
        try:
            p.close()
        except Exception:  # noqa: BLE001
            pass
    _CACHE.clear()
    _PROBE_CACHE.clear()
    # query 编码的常驻进程与缓存也跟着失效：换了模型/provider 还拿旧向量，
    # 就是在旧的语义空间里检索（卡 t_203d84b1 #5/#6）。
    reset_query_cache()


# --------------------------------------------------------------------------- #
# 文本载荷（受控标签拼接）—— 输入声明 + 拼装（卡 t_ed02d7cf）
# --------------------------------------------------------------------------- #
#: `build_text()` 消费的**受控标签字段**（tags 键 → `shots` 上的窄列）。这是文本载荷的
#: 唯一声明点，也是 `schema/039` 的 `shots.text_inputs_sig` 覆盖集的依据。
#: 为什么要有 039 这一条**独立于** 037 `tpl_inputs_sig` 的指纹：`tpl_inputs_sig` 只覆盖
#: `prompt_template.build_prompts()` 的**渲染**输入（景别/运镜/情绪/色调…），而文本载荷还吃
#: `direction` / `subject_class` / `subject_subclass` 三个键 —— 它们不进模板，只出现在向量载荷里。
#: 只回填这三键时 `tpl_inputs_sig` 与 `prompt_*_tpl` 都不动 ⇒ 向量会静默过期（父卡 t_51643917
#: 结案时声明的缺口）。加一个字段必须同步 039，否则水位再次说谎：
#: `tests/test_text_inputs_sig_t_ed02d7cf.py::TestSignatureParity` 拿这份声明与库里的生成列
#: 表达式做集合全等，任一边先动当场红。
TEXT_PAYLOAD_TAG_FIELDS: tuple[tuple[str, str], ...] = (
    ("shot_scale", "f_shot_scale"),
    ("camera", "f_camera"),
    ("mood_primary", "f_mood_primary"),
    ("direction", "f_direction"),
    ("subject_class", "f_subject_class"),
    ("subject_subclass", "f_subject_subclass"),
)

#: `build_text()` 消费的**内容字段**（自由文本 tags 键，无词表映射，原样进载荷）。
#: 卡 t_af2aa9a1 的正因：v2 载荷从不读这三键，「猫」这个词在 17.7 万条文本向量空间里
#: **根本不存在** ⇒ 物体/场景类查询结构上不可能召回（实测 q=猫 语义通道 0/40 相关）。
#: 顺序即 64-token 预算优先级：subject → description → frame。
#: 与受控标签分开声明，是因为它们不查词表（`labels` 里没有它们的键）、也没有对应的
#: `shots.f_*` 生成列（description 至今没有窄列，pending_rows 直接投影 `tags->>'description'`）。
TEXT_PAYLOAD_CONTENT_FIELDS: tuple[str, ...] = ("subject", "description", "frame")

#: 文本载荷消费的颜色列（列名 → 载荷里的中文前缀）。这两列已在 037 的指纹里，写在这里是为了
#: 「载荷输入」只有一处声明，而不是一半在循环里、一半散在下一段。
TEXT_PAYLOAD_COLOR_KEYS: tuple[tuple[str, str], ...] = (
    ("dominant_hex", "主色"),
    ("key_hex", "亮部主色"),
)


#: 文本载荷拼装版本（卡 t_51aee38a / t_af2aa9a1）。**改载荷顺序/字段/分隔符就必须升这个值**：
#: `run_fp` 里没有它时，改 `build_text()` 不会让任何一行的水位变旧 ⇒ 全库向量被判
#: 「新鲜」永不重算（t_51643917 修过的同一类谎）。与 `payload_source_sha()` 双保险：
#: 版本号靠人记得升，源码 sha 让「记得」变成「不可能不知道」。
#: v2 = 受控标签 + 主色前置、技法模板压末尾（64-token 预算里先保住有区分度的部分）。
#: v3 = **内容优先**（卡 t_af2aa9a1）：subject/description/frame 打头，受控标签与主色随后，
#:      **英文技法模板 `prompt_image_tpl` 彻底移出检索空间**（它是图像生成用的）。
#:      v2 的实测病：任何 query 的语义 top-N 都是 extreme-wide 远景 —— 64 token 被
#:      `[Framing] extreme wide shot: …` 吃满，而「猫」这类内容词在向量空间里不存在。
TEXT_PAYLOAD_VERSION = "payload_v3"

#: 文本**向量空间**版本（卡 t_af2aa9a1）。载荷没变但**取形**变了（文本塔从 BERT 的
#: `pooler_output` 换成原始 `[CLS]`，见 `_extract_text_features`），同一段文本算出来的
#: 向量就换了一套坐标系 —— 存量向量与新向量不可比。这种变化 `build_text` 的源码 sha
#: 是看不见的，所以必须有一个**显式**的版本段进水位的 material，否则「换了坐标系」不会
#: 让任何一行判旧：全库被判定「新鲜」、一条也不重算，而检索结果与新查询处在两个空间里
#: （本卡修的就是这类「水位说谎」）。
#: 取值规则：改文本塔取形 / 归一化 / 是否再投影 —— 任何改变向量坐标系的改动都要升它。
TEXT_VECTOR_SPACE = "cls_v1"


def _payload_text(value: Any) -> str:
    """内容字段的载荷化：压掉换行/连续空白，两端去空。非字符串一律转成字符串再压。

    为什么要压空白：`description` / `frame` 是模型自由文本，实测里有换行与全角空格；
    原样拼进去会让同一段话在 tokenizer 里多出无意义的分隔 token，白吃 64-token 预算。
    """
    if value is None:
        return ""
    return " ".join(str(value).split())


def build_text(row: dict[str, Any], labels: dict[tuple[str, str], str] | None = None) -> str:
    """一镜的文本向量载荷 = **内容优先**（subject → description → frame）+ 受控标签 + 主色。

    顺序即 64-token 预算优先级（编码器 `_text_kwargs()` 截到 64 token）。

    v2 的两个实测病（卡 t_af2aa9a1，chief 已在生产取证）：

    1. **载荷从不读 subject/description/frame** ⇒ 「猫」这个词在 17.7 万条文本向量空间里
       根本不存在，物体/场景类查询结构上不可能召回（q=猫 语义通道 top-40 相关 0 条）。
    2. **英文技法模板吃掉整份预算** ⇒ 实测 shot 61453 截断后只剩
       `extreme-wide；tilt-up；calm；主色 #2b1f1d；[Framing] extreme wide shot: …`，
       任何 query 的 top-N 都是 extreme-wide，与 query 语义无关。

    所以 v3 把**内容**放最前（描述才是「这条镜头拍的是什么」的唯一正本），
    并把 `prompt_image_tpl` 从检索载荷里**彻底移除** —— 它是给图像生成用的英文技法模板，
    不该进检索空间（`prompt_*_tpl` 列本身照旧保留，图像生成链路一字不动）。

    消费集 = `TEXT_PAYLOAD_CONTENT_FIELDS` + `TEXT_PAYLOAD_TAG_FIELDS` +
    `TEXT_PAYLOAD_COLOR_KEYS`；改动这个集合必须同步 `schema/045` 的生成列
    （`text_inputs_sig`），否则向量水位会静默失真。
    """
    labels = labels or {}
    parts: list[str] = []
    # 1) 内容优先：这三键是「拍的是什么」的正本，必须落在 64 token 之内。
    for key in TEXT_PAYLOAD_CONTENT_FIELDS:
        value = _payload_text(row.get(key))
        if value:
            parts.append(value)
    # 2) 受控标签：中文词表 + 原值（中文让中文查询有锚点，原值保留受控码便于区分）。
    for kind, key in TEXT_PAYLOAD_TAG_FIELDS:
        value = row.get(key)
        if not value:
            continue
        zh = labels.get((kind, str(value))) or ""
        parts.append(f"{zh}（{value}）" if zh else f"{value}")
    # 3) 主色（尾部；超预算时先丢的是它，不影响区分度）。
    for key, prefix in TEXT_PAYLOAD_COLOR_KEYS:
        if row.get(key):
            parts.append(f"{prefix} {row[key]}")
    return "；".join(parts)


def payload_source_sha(source: str | None = None) -> str:
    """`build_text()` 源码 + 载荷输入声明 + **向量空间版本**的 sha256 前 12 位。

    为什么连声明一起哈希：只哈希函数体会漏掉「改了 `TEXT_PAYLOAD_TAG_FIELDS` 的顺序」
    这种同样改变载荷的改动。过度敏感是安全的（多做一次幂等重刷），不够敏感是错的。
    为什么还要把 `TEXT_VECTOR_SPACE` 哈希进来：取形/投影一变，同一段文本的向量就换了
    坐标系，而 `build_text` 的源码一个字都没变 —— 不显式带上它，水位就会说谎（卡 t_af2aa9a1）。
    """
    if source is None:
        try:
            source = inspect.getsource(build_text)
        except (OSError, TypeError):  # 冻结/zip 环境取不到源码时退化成版本号
            return TEXT_PAYLOAD_VERSION
    material = "\x00".join((source, repr(TEXT_PAYLOAD_CONTENT_FIELDS),
                            repr(TEXT_PAYLOAD_TAG_FIELDS),
                            repr(TEXT_PAYLOAD_COLOR_KEYS),
                            TEXT_VECTOR_SPACE))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]


# --------------------------------------------------------------------------- #
# 文本向量输入水位（卡 t_51643917 / t_ed02d7cf）
# --------------------------------------------------------------------------- #
#: run_fp 缓存寿命（秒）。为什么要有 TTL 而不是永久缓存：技法字典在面板里可编辑，
#: 永久缓存会让「字典改了一个字」在进程存活期间不可见 —— 那正是本卡要修的静默。
#: 60s 把窗口压到一次后台 tick 的量级；缓存偏旧时判据只会**多判**待重算（幂等重刷），
#: 不会少判（少判才是错的方向）。
_RUN_FP_TTL = 60.0
_run_fp_cache: tuple[float, str] | None = None


def tpl_run_fp(*, fresh: bool = False) -> str:
    """技法模板的 run_fp = `<模板版本>+<prompt_template 源码sha>+<字典sha>`（进程内缓存）。

    正本是 `panel/prompt_template.py::render_fingerprint()` —— 与 037 刷新 tpl 时写进
    `shots.tpl_rendered_key` 的那个串**同一个函数**算出来。这里只做缓存，不另造口径：
    两套实现迟早漂移，而漂错的代价正是本卡修的那种「水位说谎」。

    **只给 tpl 闸用**：`tpl_rendered_key` 是按这个串盖的章。文本向量的水位见
    `text_run_fp()` —— 两者差一个载荷版本段（t_51aee38a）。
    """
    global _run_fp_cache
    now = time.monotonic()
    if not fresh and _run_fp_cache is not None and (now - _run_fp_cache[0]) < _RUN_FP_TTL:
        return _run_fp_cache[1]
    from . import prompt_template  # 延迟导入：本模块要能脱离字典表单测

    try:
        fp = prompt_template.render_fingerprint()
    except Exception as exc:  # noqa: BLE001
        raise EmbeddingError(
            f"算不出文本向量水位 run_fp（{type(exc).__name__}: {exc}）——"
            " 字典表不可读时**拒绝**退化成「行在不在」判据（那正是 t_51643917 修的事故）"
        ) from exc
    if not fp:
        raise EmbeddingError("render_fingerprint() 返回空串，拒绝用空水位判文本向量新鲜度")
    _run_fp_cache = (now, fp)
    return fp


def text_run_fp(*, fresh: bool = False) -> str:
    """文本**向量**的 run_fp = `<tpl run_fp>+<载荷版本>.<载荷源码sha>`（t_51aee38a）。

    为什么必须比 tpl 的串多一段：`render_fingerprint()` 只哈希 `prompt_template.py`
    自己的源码，改 `embedding.build_text()` 的拼装**不会**让它变 ⇒ 全库向量会被判
    「新鲜」，跑完看着成功、实际一条没重算（正是 t_51643917 修过的谎，换了层皮）。
    载荷段让「改了载荷」必然进入 `src_key`，anti-join 当场把 17.6 万行判旧。

    反过来也**不能**把载荷段塞进 `render_fingerprint()`：那会让 `tpl_rendered_key`
    全库失效，白刷一遍技法模板（模板一个字没变）。
    """
    return f"{tpl_run_fp(fresh=fresh)}+{TEXT_PAYLOAD_VERSION}.{payload_source_sha()}"


def reset_text_run_fp() -> None:
    """清空 run_fp 缓存（测试，以及「字典刚改完」的显式刷新用）。"""
    global _run_fp_cache
    _run_fp_cache = None


# --------------------------------------------------------------------------- #
# 存取层
# --------------------------------------------------------------------------- #
_WATERMARK_DDL_HINT = (
    "embedding_watermarks 表不存在：先跑 `python scripts/migrate.py`（schema/034_embedding_watermarks.sql）"
)


def ensure_ready() -> dict[str, Any]:
    """启动自检：pgvector + shot_embeddings + 水位表 + 文本水位列是否就位。缺失给人话与修法。

    为什么要连**列**一起查（卡 t_ed02d7cf）：代码先于迁移上线时，文本向量的每条谓词都会撞
    `column s.text_inputs_sig does not exist`，面板/worker 看到的是一句 psycopg 报错，看不出
    「少跑了一次 migrate」。这里把它变成一句能照着做的中文原因（宁可整条链路判「没就绪」，
    也不许带着错的判据跑）。
    """
    try:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT extname FROM pg_extension WHERE extname = 'vector'")
            has_vector = cur.fetchone() is not None
            cur.execute("SELECT to_regclass('public.shot_embeddings') AS t,"
                        " to_regclass('public.embedding_watermarks') AS w,"
                        " to_regclass('public.embedding_settings') AS s")
            row = cur.fetchone() or {}
            cur.execute(
                "SELECT count(*) FILTER (WHERE table_name = 'shots'"
                "                        AND column_name = 'text_inputs_sig') AS tsig,"
                "       count(*) FILTER (WHERE table_name = 'shot_embeddings'"
                "                        AND column_name = 'src_key') AS srckey,"
                "       count(*) FILTER (WHERE table_name = 'shots'"
                "                        AND column_name = 'keyframe_missing_at') AS kmissing"
                "  FROM information_schema.columns"
                " WHERE table_schema = 'public'"
                "   AND ((table_name = 'shots' AND column_name = 'text_inputs_sig')"
                "     OR (table_name = 'shots' AND column_name = 'keyframe_missing_at')"
                "     OR (table_name = 'shot_embeddings' AND column_name = 'src_key'))")
            cols = cur.fetchone() or {}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"连不上数据库（{type(exc).__name__}: {exc}）"}
    missing = []
    if not has_vector:
        missing.append("pgvector 扩展缺失（切 pgvector/pgvector:pg16 镜像，见 SELF-HOST.md §4）")
    if not row.get("t"):
        missing.append("shot_embeddings 表缺失（schema/033，卡 t_2857ed17）")
    if not row.get("w"):
        missing.append(_WATERMARK_DDL_HINT)
    if not row.get("s"):
        missing.append("embedding_settings 表缺失（schema/034）")
    if not cols.get("tsig"):
        missing.append("shots.text_inputs_sig 缺失（schema/039，卡 t_ed02d7cf）："
                       "先跑 `python scripts/migrate.py`；约 53 s 的 ACCESS EXCLUSIVE 重写，需维护窗口")
    if not cols.get("srckey"):
        missing.append("shot_embeddings.src_key 缺失（schema/038，卡 t_51643917）："
                       "先跑 `python scripts/migrate.py`")
    if not cols.get("kmissing"):
        missing.append("shots.keyframe_missing_at 缺失（schema/044，卡 t_203d84b1）："
                       "先跑 `python scripts/migrate.py`——"
                       "否则 image 候选集谓词会撞 UndefinedColumn，而不是跳过坏关键帧")
    return {"ok": not missing, "reason": "；".join(missing)}


def _pending_where(kind: str, model: str, force: bool, *,
                   run_fp: str | None = None) -> tuple[str, list[Any]]:
    """候选集谓词。**唯一一份**，捞数与计数共用，避免两处口径漂移。

    text 非 force 走**输入水位**（038 列 + 039 指纹，卡 t_51643917 / t_ed02d7cf）：向量行的
    `src_key` 必须等于本行当前的 `text_inputs_sig@run_fp`，否则判待重算。只看「行在不在」
    表示不了「输入变过」—— tpl 刷了、向量还是按旧文本算的，那种静默过期正是本卡的事故。
    sig 段用 `text_inputs_sig` 而不是 `tpl_inputs_sig`：文本载荷还吃 direction /
    subject_class / subject_subclass 三个键，037 的 tpl 指纹不覆盖它们（039 补的正是这一维）。
    image 分支一字未动：载荷是关键帧像素，判据是 `keyframe_path`，与文本输入无关。
    """
    if kind == KIND_IMAGE:
        conds = ["s.keyframe_path IS NOT NULL", "s.keyframe_path <> ''",
                 # 044（卡 t_203d84b1 #1）：worker **亲测**文件不在盘上的行不参与候选集。
                 # 只靠 Python 侧过滤的话，坏行每轮都被捞出来再丢掉：pending 永远降不到 0、
                 # 进度条永远到不了 100%，而用户看不出「为什么没算完」。文件回盘后由
                 # `recheck_missing_keyframes()` 清标记自动重算，不需要人肉把 keyframe_path 置 NULL。
                 "s.keyframe_missing_at IS NULL"]
    elif kind == KIND_TEXT:
        conds = ["s.tagged_at IS NOT NULL"]
    else:
        raise EmbeddingError(f"不认识的向量类型 {kind!r}，可选：{'/'.join(KINDS)}")
    params: list[Any] = []
    if not force:
        if kind == KIND_TEXT:
            fp = run_fp or text_run_fp()
            conds.append(
                "NOT EXISTS (SELECT 1 FROM shot_embeddings e"
                " WHERE e.shot_id = s.shot_id AND e.kind = %s AND e.model = %s"
                "   AND e.src_key IS NOT DISTINCT FROM (s.text_inputs_sig || '@' || %s))"
            )
            params.extend([kind, model, fp])
        else:
            conds.append(
                "NOT EXISTS (SELECT 1 FROM shot_embeddings e"
                " WHERE e.shot_id = s.shot_id AND e.kind = %s AND e.model = %s)"
            )
            params.extend([kind, model])
    return " AND ".join(conds), params


def pending_rows(kind: str, model: str, *, limit: int = BATCH_SIZE_DEFAULT,
                 after_shot_id: int = 0, force: bool = False) -> list[dict[str, Any]]:
    """捞下一批待算镜头。`FOR UPDATE SKIP LOCKED` 让多 worker 不抢同一镜。

    text 多一道**可算闸**（force 也一样）：`tpl_rendered_key` 必须已经等于本行期望键。
    只改标签时 `tpl_inputs_sig` 立刻变、`prompt_image_tpl` 还没重刷；此刻重算会把
    「旧模板文本 + 新标签」拼成半新半旧的载荷，再盖上**新**水位章 —— 下一轮 tpl 真刷完，
    谓词却已匹配，那条混合向量就再没人重算（以旧充新，换了个方向）。宁可等 tpl 刷完
    （`--status` 如实报 blocked），不可拿混合结果骗过水位。
    这道闸比的是 **tpl 的口径**（`tpl_rendered_key` vs `tpl_inputs_sig@run_fp`），
    与向量水位（`text_inputs_sig@run_fp`）是两件事：只改 direction/subject_class/
    subject_subclass 时 tpl 一行都不该变旧，也就不该被这道闸挡住（卡 t_ed02d7cf）。

    返回行里带 SQL 算好的 `src_key`（Python 不重算行指纹，避免两套实现漂移）。

    注意 `FOR UPDATE` 在只读连接上不允许 —— 这里必须走**可写连接**（虽然只 SELECT，
    但要行锁）。事务在返回前提交（锁只保护「被谁捞走」这一瞬间；真正去重靠主键）。
    """
    fp = text_run_fp() if kind == KIND_TEXT else None
    where, params = _pending_where(kind, model, force, run_fp=fp)
    select_extra, select_params = "NULL::text", []
    if fp:
        # tpl 闸比的是 **tpl 的口径**（`tpl_rendered_key` = `tpl_inputs_sig@<tpl run_fp>`），
        # 不是向量水位（`text_inputs_sig@<text run_fp>`，多一个载荷版本段）。混用会让
        # 全库行都被判「tpl 没刷完」⇒ ready=0、一条都算不出来（t_51aee38a）。
        where += " AND s.tpl_rendered_key IS NOT DISTINCT FROM (s.tpl_inputs_sig || '@' || %s)"
        params.append(tpl_run_fp())
        select_extra = "(s.text_inputs_sig || '@' || %s)"
        select_params.append(fp)
    sql = f"""
        SELECT s.shot_id, s.asset_id, s.keyframe_path, s.prompt_image_tpl,
               s.f_shot_scale, s.f_camera, s.f_mood_primary, s.f_direction,
               s.f_subject_class, s.f_subject_subclass,
               s.f_subject AS subject, s.tags ->> 'description' AS description,
               s.f_frame AS frame,
               s.dominant_hex, s.key_hex, s.tagged_at,
               {select_extra} AS src_key
          FROM shots s
         WHERE {where} AND s.shot_id > %s
      ORDER BY s.shot_id
         LIMIT %s
           FOR UPDATE OF s SKIP LOCKED
    """
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(sql, [*select_params, *params, int(after_shot_id), int(limit)])
        rows = [dict(r) for r in cur.fetchall()]
        conn.commit()
    return rows


def eligible_counts(kind: str, model: str) -> dict[str, int]:
    """该 kind 的「该有多少 / 已有多少（**新鲜**多少）/ 还差多少」。单一数据源。

    text 的 done 是「src_key 等于当前期望键」的**新鲜**行数，不是「有行」——
    否则过期行会同时进 done 和 pending，进度条永远到不了 100%（卡 t_51643917）。
    期望键的 sig 段是 `text_inputs_sig`（文本载荷口径，卡 t_ed02d7cf），不是 tpl 的
    `tpl_inputs_sig` —— 两处必须是同一个口径，否则 pending 与 done 互相矛盾。
    """
    where, params = _pending_where(kind, model, force=False)
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM shots s WHERE {where}", params)
        pending = int((cur.fetchone() or {"n": 0})["n"])
        if kind == KIND_TEXT:
            cur.execute(
                "SELECT count(*) AS n FROM shot_embeddings e"
                "  JOIN shots s ON s.shot_id = e.shot_id"
                " WHERE e.kind = %s AND e.model = %s"
                "   AND e.src_key IS NOT DISTINCT FROM (s.text_inputs_sig || '@' || %s)",
                (kind, model, text_run_fp()))
        else:
            cur.execute("SELECT count(*) AS n FROM shot_embeddings WHERE kind = %s AND model = %s",
                        (kind, model))
        done = int((cur.fetchone() or {"n": 0})["n"])
    return {"done": done, "pending": pending, "total": done + pending}


# --------------------------------------------------------------------------- #
# 关键帧缺失（卡 t_203d84b1 #1）
# --------------------------------------------------------------------------- #
def split_missing_keyframes(
        rows: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把一批待算行按「关键帧文件是否真的在盘上」拆成 (可算, 缺失)。

    **为什么在 Python 侧 stat，而不是 SQL**：文件系统不在数据库里，
    `keyframe_path` 有值 ≠ 文件存在。实测（t_203d84b1）：asset 10 的 6 条冷存资产
    （`storage_tier='remote'`、`local_path=''`）keyframe_path 是历史残留，
    `embed_images()` 抛 `FileNotFoundError` → 整轮 173,776 条一条没算完就死。

    「缺失」不是异常、不是失败：调用方把它记进 job summary 并打标记（044），
    让这一轮**继续算剩下的行**。
    """
    present: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for row in rows:
        path = str(row.get("keyframe_path") or "").strip()
        (present if path and os.path.exists(path) else missing).append(row)
    return present, missing


def mark_keyframes_missing(shot_ids: Iterable[int]) -> int:
    """给「文件不在盘上」的行打点（044 `shots.keyframe_missing_at`）。返回更新行数。

    打点而不是改 `keyframe_path`：后者会丢掉「这里本该有一张关键帧」这个事实，
    文件回盘后没人知道要重算（运维当时的救火手法就是置 NULL）。
    """
    ids = [int(s) for s in shot_ids if s]
    if not ids:
        return 0
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE shots SET keyframe_missing_at = now()"
            " WHERE shot_id = ANY(%s) AND keyframe_missing_at IS NULL", (ids,))
        n = cur.rowcount
        conn.commit()
    return int(n)


def recheck_missing_keyframes(limit: int = 500) -> dict[str, int]:
    """对**已打标**的行重新 stat：文件回盘就清标记（⇒ 自动重新进候选集）。

    只扫 `keyframe_missing_at IS NOT NULL` 的行（个位/十位量级，`limit` 兜底），
    不碰全表。这是「标记位不会把行永久判死」的那一半 —— 只有打点没有重检，
    标记就成了永久黑名单。
    """
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT shot_id, keyframe_path FROM shots"
                    " WHERE keyframe_missing_at IS NOT NULL"
                    " ORDER BY shot_id LIMIT %s", (int(limit),))
        rows = [dict(r) for r in cur.fetchall()]
    restored = [int(r["shot_id"]) for r in rows
                if str(r.get("keyframe_path") or "").strip()
                and os.path.exists(str(r["keyframe_path"]))]
    if restored:
        with db.write_connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE shots SET keyframe_missing_at = NULL"
                        " WHERE shot_id = ANY(%s)", (restored,))
            conn.commit()
    return {"checked": len(rows), "restored": len(restored),
            "still_missing": len(rows) - len(restored)}


def missing_keyframe_count() -> int:
    """还有多少行被标记为「关键帧缺失」（`--status` / 进度口径用）。"""
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM shots WHERE keyframe_missing_at IS NOT NULL")
        return int((cur.fetchone() or {"n": 0})["n"])


def models_with_vectors(kind: str) -> list[str]:
    """库里已经有该 kind 向量的 model 清单（`--status` 逐 model 体检用）。"""
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT DISTINCT model FROM shot_embeddings WHERE kind = %s ORDER BY model",
                    (kind,))
        return [str(r["model"]) for r in cur.fetchall()]


_TEXT_STATUS_SQL = """
    WITH x AS (
        SELECT (s.text_inputs_sig || '@' || %(run_fp)s) AS expected,
               e.shot_id IS NULL AS no_row,
               e.src_key,
               (s.tpl_rendered_key IS NOT DISTINCT FROM (s.tpl_inputs_sig || '@' || %(tpl_fp)s))
                   AS tpl_fresh
          FROM shots s
          LEFT JOIN shot_embeddings e
                 ON e.shot_id = s.shot_id AND e.kind = 'text' AND e.model = %(model)s
         WHERE s.tagged_at IS NOT NULL
    )
    SELECT count(*) AS tagged,
           count(*) FILTER (WHERE no_row) AS never,
           count(*) FILTER (WHERE NOT no_row AND src_key IS NULL) AS legacy,
           count(*) FILTER (WHERE NOT no_row AND src_key IS NOT NULL
                              AND src_key IS DISTINCT FROM expected
                              AND split_part(src_key, '@', 2) IS DISTINCT FROM %(run_fp)s)
               AS stale_by_run,
           count(*) FILTER (WHERE NOT no_row AND src_key IS NOT NULL
                              AND src_key IS DISTINCT FROM expected
                              AND split_part(src_key, '@', 2) IS NOT DISTINCT FROM %(run_fp)s)
               AS stale_by_input,
           count(*) FILTER (WHERE NOT no_row AND src_key IS NOT NULL
                              AND src_key IS DISTINCT FROM expected
                              AND NOT tpl_fresh) AS blocked,
           count(*) FILTER (WHERE src_key IS NOT DISTINCT FROM expected) AS fresh
      FROM x
"""


def text_vector_status(model: str | None = None) -> dict[str, Any]:
    """文本向量的输入水位体检（**只读**）：never / legacy / stale_by_input / stale_by_run / blocked / fresh。

    与 `_pending_where` 同一份判据语义（pending = never + legacy + stale_by_*；ready = pending
    且 tpl 新鲜），差别只是它把 pending 拆开回答「为什么 pending 不下降」。三类失效的区分：
    `never` = 从没有行；`legacy` = 有行但没有水位（038 之前的存量，无证明 ⇒ 必须重算）；
    stale 两类靠 `src_key` 的 run_fp 段 —— 段变了 = 字典/拼装代码变了，段没变而 sig 变了 =
    本行输入变了。
    """
    fp = text_run_fp()
    tpl_fp = tpl_run_fp()
    models = [model] if model else models_with_vectors(KIND_TEXT)
    out: dict[str, Any] = {"run_fp": fp, "tpl_run_fp": tpl_fp, "models": {}}
    with db.connect() as conn, conn.cursor() as cur:
        for name in models:
            cur.execute(_TEXT_STATUS_SQL, {"run_fp": fp, "tpl_fp": tpl_fp, "model": name})
            row = dict(cur.fetchone() or {})
            never = int(row.get("never") or 0)
            legacy = int(row.get("legacy") or 0)
            stale_in = int(row.get("stale_by_input") or 0)
            stale_run = int(row.get("stale_by_run") or 0)
            blocked = int(row.get("blocked") or 0)
            pending = never + legacy + stale_in + stale_run
            out["models"][name] = {
                "tagged": int(row.get("tagged") or 0),
                "never": never,
                "legacy": legacy,
                "stale_by_input": stale_in,
                "stale_by_run": stale_run,
                "fresh": int(row.get("fresh") or 0),
                "pending": pending,
                "blocked": blocked,
                "ready": pending - blocked,
            }
    return out


def store_vectors(rows: Sequence[dict[str, Any]], vectors: Sequence[Sequence[float]], *,
                  kind: str, model: str, provider_name: str, dims: int,
                  force: bool = False) -> int:
    """写向量。**维度不符直接抛 `DimsMismatch`，一条都不写**（不是跳过坏的那条）。

    幂等靠主键 `(shot_id, kind, model)`：image 非 force 下 `ON CONFLICT DO NOTHING` 保证
    「重复跑不增行」；`force=True` 时 `DO UPDATE` 只刷新同一 `(shot,kind,model)` 的
    `built_at/embedding`，**其它 model 的行原样保留**（换模型必须能 A/B 并存）。

    038 起 text 同时写 `src_key`（该行写入时的期望输入键，`pending_rows` 用 SQL 算好带回，
    Python 不重算行指纹）。text 的冲突子句**恒为 DO UPDATE**：过期行必须能就地刷新，
    `DO NOTHING` 会让「有行但 src_key 旧」的行永远刷不动 —— 那正是本卡修的死角。
    """
    if len(rows) != len(vectors):
        raise EmbeddingError(f"行数与向量数不一致：{len(rows)} vs {len(vectors)}")
    if not rows:
        return 0
    if int(dims) != DIMS:
        raise DimsMismatch(
            f"provider {provider_name} 自报 {dims} 维，本库固定 {DIMS} 维，拒绝入库。")
    for vec in vectors:
        if len(vec) != DIMS:
            raise DimsMismatch(
                f"provider {provider_name} 返回的向量实际 {len(vec)} 维 ≠ 自报 {DIMS} 维，拒绝入库。")
    if kind == KIND_TEXT:
        blank = sum(1 for r in rows if not r.get("src_key"))
        if blank:
            raise EmbeddingError(
                f"文本向量缺 src_key（{blank}/{len(rows)} 行）——拒绝写入无水位证明的向量。"
                " 行必须来自 pending_rows()（它用 SQL 算好 src_key 带回），别手工拼行。")
    refresh = force or kind == KIND_TEXT
    conflict = ("ON CONFLICT (shot_id, kind, model) DO UPDATE"
                " SET embedding = EXCLUDED.embedding, dims = EXCLUDED.dims,"
                "     src_key = EXCLUDED.src_key, built_at = now()" if refresh
                else "ON CONFLICT (shot_id, kind, model) DO NOTHING")
    payload = [
        (int(row["shot_id"]), kind, model, DIMS, _vec_literal(vec),
         row.get("src_key") if kind == KIND_TEXT else None)
        for row, vec in zip(rows, vectors)
    ]
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.executemany(
            f"""INSERT INTO shot_embeddings
                    (shot_id, kind, model, dims, embedding, src_key, built_at)
                VALUES (%s, %s, %s, %s, %s::vector, %s, now())
                {conflict}""",
            [p[:6] for p in payload],
        )
        written = cur.rowcount
        conn.commit()
    return int(written)


def _vec_literal(vec: Sequence[float]) -> str:
    """pgvector 的文本输入形态 `[0.1,0.2,…]`（走 `::vector` 转换，不依赖 pgvector-python 包）。"""
    return "[" + ",".join(f"{float(x):.7g}" for x in vec) + "]"


def _iso(value: Any) -> Any:
    """把 datetime/date 转成 ISO 字符串，其它原样返回。

    为什么必须有：`/api/capabilities` 直接 `JSONResponse(caps)`，里面 `updated_at` 与水位
    的 `built_at` 都是 datetime —— 不转就是 `TypeError: Object of type datetime is not
    JSON serializable`，整个能力表 500（**生产实测踩到**：面板重启后 /api/capabilities 直接 500）。
    """
    import datetime as _dt

    if isinstance(value, (_dt.datetime, _dt.date)):
        return value.isoformat()
    return value


def _watermark_json(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    return {k: _iso(v) for k, v in row.items()}


def watermark(kind: str, model: str) -> dict[str, Any] | None:
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT kind, model, provider, last_shot_id, built_at, updated_at"
            "  FROM embedding_watermarks WHERE kind = %s AND model = %s",
            (kind, model))
        row = cur.fetchone()
    return dict(row) if row else None


def touch_watermark(kind: str, model: str, provider_name: str, last_shot_id: int) -> None:
    """推进水位（只前进不后退）。水位是**观测与续跑锚点**，不是捞取条件。"""
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO embedding_watermarks (kind, model, provider, last_shot_id,
                                                 built_at, updated_at)
               VALUES (%s, %s, %s, %s, now(), now())
               ON CONFLICT (kind, model) DO UPDATE
                  SET provider = EXCLUDED.provider,
                      last_shot_id = GREATEST(embedding_watermarks.last_shot_id,
                                              EXCLUDED.last_shot_id),
                      built_at = now(),
                      updated_at = now()""",
            (kind, model, provider_name, int(last_shot_id)))
        conn.commit()


# --------------------------------------------------------------------------- #
# 设置（单行表；覆盖链：DB 行 > env > edition 默认）
# --------------------------------------------------------------------------- #
def _edition() -> str:
    return config.image_flavor()


def default_enabled() -> bool:
    """Full 默认开、Lite 默认关。env `INSP_ENABLE_EMBEDDING` 可覆盖默认。"""
    raw = os.environ.get("INSP_ENABLE_EMBEDDING")
    if raw is not None and raw.strip():
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return _edition() != "lite"


def read_settings() -> dict[str, Any]:
    """读设置行；表缺失/连不上时退回默认值（**观测面不许自己变成故障源**）。"""
    fallback = {"enabled": default_enabled(),
                "provider": config.EMBEDDING_PROVIDER,
                "model": None, "updated_at": None, "source": "default"}
    try:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT enabled, provider, model, updated_at FROM embedding_settings"
                        " WHERE id = 1")
            row = cur.fetchone()
    except Exception:  # noqa: BLE001
        return fallback
    if not row:
        return fallback
    return {"enabled": bool(row["enabled"]), "provider": row["provider"],
            "model": row["model"], "updated_at": _iso(row["updated_at"]), "source": "db"}


def save_settings(*, enabled: bool | None = None, provider_name: str | None = None,
                  model: str | None = None) -> dict[str, Any]:
    """写设置行（单行 upsert）。非法 provider 名字直接拒绝 —— 别把面板写成不可用状态。"""
    if provider_name is not None:
        key = provider_name.strip().lower()
        if key not in PROVIDER_NAMES:
            raise EmbeddingError(
                f"不认识的 provider {provider_name!r}，可选：{'/'.join(PROVIDER_NAMES)}")
        provider_name = key
    current = read_settings()
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO embedding_settings (id, enabled, provider, model, updated_at)
               VALUES (1, %s, %s, %s, now())
               ON CONFLICT (id) DO UPDATE
                  SET enabled = COALESCE(%s, embedding_settings.enabled),
                      provider = COALESCE(%s, embedding_settings.provider),
                      model = COALESCE(%s, embedding_settings.model),
                      updated_at = now()""",
            (current["enabled"] if enabled is None else bool(enabled),
             provider_name or current["provider"],
             model if model is not None else current["model"],
             enabled, provider_name, model))
        conn.commit()
    # 设置改完（尤其换了 model/provider）必须丢掉旧的 query 向量缓存：
    # 拿着旧模型的向量去新模型的语义空间里检索，是最难发现的那种「看着有结果、其实是噪声」。
    _QUERY_CACHE.clear()
    return read_settings()


def semantic_enabled() -> bool:
    return bool(read_settings()["enabled"])


#: 语义检索是否已经**接进** `panel/search.py`。
#: 接线落地：置为 True，让 `search_page()` 真正走向量召回与 RRF 混合排序。
SEMANTIC_SEARCH_WIRED = True


def search_mode() -> str:
    """检索**实际**模式：`semantic` / `keyword`。前端据此显示「语义命中 / 关键词命中」。

    注意与「开关状态」的区别：开关开但还没接线时，实际仍是 `keyword`（见
    `SEMANTIC_SEARCH_WIRED`）。`/api/search` 用本函数；能力表另外给 `search_wired`。
    当且仅当 SEMANTIC_SEARCH_WIRED、用户启用且环境/算力就绪时才为 semantic。
    """
    if not (SEMANTIC_SEARCH_WIRED and semantic_enabled()):
        return "keyword"
    ready = ensure_ready()
    if not ready.get("ok"):
        return "keyword"
    settings = read_settings()
    active = settings.get("provider") or config.EMBEDDING_PROVIDER
    if not provider_status(active).get("available"):
        return "keyword"
    return "semantic"


def resolved_model(provider_name: str | None = None) -> str:
    """当前语义检索**真正在用**的模型名：设置里显式指定 > provider 缺省。**永不返回空串**。

    为什么需要一个非空的正本（卡 t_203d84b1 #6）：检索 SQL 原来拿
    `settings.get("model") or ""` 当过滤条件，而空串被写成了「不过滤」
    （`AND (%(embed_model)s = '' OR model = %(embed_model)s)`）。生产
    `embedding_settings.model` 是 NULL ⇒ 过滤整条失效 ⇒ chinese-clip 的 query 向量
    会去和 nomic / siglip2 的向量算余弦距离。**不同模型的向量不在同一语义空间**，
    这个距离没有意义；实测 5 个查询混进 8 条异种向量（300 个返回位里占 2.7%）。

    「空 model = 不过滤」是个危险默认值：它把「配置没填」翻译成「所有模型都算」。
    正确语义是「空 = 跟随 provider 缺省」，而 provider 的缺省模型名是确定的。

    注意**不要**把它回填进 `embedding_settings.model`：那个字段是「用户显式覆盖」，
    写死成 local 的模型名后，用户切到 ollama/openai 时过滤条件仍钉着旧模型 ⇒
    语义检索静默返回 0 条。空 = 跟随 provider，才是能跟着 provider 切换走的语义。
    """
    settings = read_settings()
    chosen = str(settings.get("model") or "").strip()
    if chosen:
        return chosen
    name = str(provider_name or settings.get("provider")
               or config.EMBEDDING_PROVIDER or "").strip()
    try:
        # 构造 provider 实例**不加载模型**（LocalProvider 是惰性的），代价可忽略。
        return str(getattr(provider(name), "model_name", "") or "").strip()
    except Exception as exc:  # noqa: BLE001 - 检索面不许因 provider 配置坏掉而崩
        logger.warning("解析当前 embedding 模型名失败（provider=%r）：%s", name, exc)
        return ""


# --------------------------------------------------------------------------- #
# 成本预估（真实微基准，不许拍脑袋）
# --------------------------------------------------------------------------- #
#: 索引体积兜底值（字节/向量）：pgvector HNSW 默认 m=16 时，每条向量的图边开销
#: ≈ dims*4（向量本体）+ m*2*4（双向邻居指针）+ 页头/对齐 ≈ 3200B @768 维。
#: 实测校正：600 行时 pg_relation_size/行 = 9092B —— 那是**空页未填满**的假象
#: （小索引按页分配，分母太小），所以行数不足 MIN_ROWS_FOR_MEASURED 时用公式而不用实测。
INDEX_BYTES_PER_VECTOR_FALLBACK = 3200

#: 少于这么多行时，pg_relation_size/行 会被未填满的页严重高估（600 行实测 9.1KB/行 vs 3.2KB 公式值）
MIN_ROWS_FOR_MEASURED = 5000


def _index_bytes_per_vector() -> tuple[int, str]:
    """每向量索引字节数。行数够多时用实测（索引真实体积 / 行数），否则用公式常量。"""
    try:
        with db.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM shot_embeddings")
            n = int((cur.fetchone() or {"n": 0})["n"])
            if n < MIN_ROWS_FOR_MEASURED:
                return INDEX_BYTES_PER_VECTOR_FALLBACK, (
                    f"formula(hnsw m=16, {n} 行太少不足以实测)")
            cur.execute(
                """SELECT COALESCE(sum(pg_relation_size(c.oid)), 0) AS bytes
                     FROM pg_class c
                    WHERE c.relname IN ('idx_shot_embeddings_image_hnsw',
                                        'idx_shot_embeddings_text_hnsw')""")
            total = int((cur.fetchone() or {"bytes": 0})["bytes"])
    except Exception:  # noqa: BLE001
        return INDEX_BYTES_PER_VECTOR_FALLBACK, "fallback"
    if total <= 0:
        return INDEX_BYTES_PER_VECTOR_FALLBACK, "fallback"
    return int(total / n), "measured"


def micro_bench(kind: str, prov: BaseProvider, *, sample: int = 8) -> dict[str, Any]:
    """真实微基准：拿库里真实镜头算 `sample` 条，返回每张/每条毫秒。

    样本用 `pending_rows` 捞（不写库，事务结束即释放锁），**不落任何数据**。
    """
    rows = pending_rows(kind, prov.info().model, limit=max(1, int(sample)))
    if not rows:
        return {"samples": 0, "ms_per_item": None,
                "reason": "库里没有待算镜头（都算完了）"}
    t0 = time.perf_counter()
    if kind == KIND_IMAGE:
        prov.embed_images([r["keyframe_path"] for r in rows])
    else:
        labels = _safe_labels()
        prov.embed_texts([build_text(r, labels) for r in rows])
    elapsed = time.perf_counter() - t0
    return {"samples": len(rows), "ms_per_item": round(elapsed * 1000 / len(rows), 2),
            "elapsed_ms": round(elapsed * 1000, 1)}


def _safe_labels() -> dict[tuple[str, str], str]:
    try:
        return db.taxonomy_labels()
    except Exception:  # noqa: BLE001
        return {}


def _can_import_torch() -> bool:
    import importlib.util  # noqa: PLC0415

    return importlib.util.find_spec("torch") is not None


def _cost_via_subprocess(kind: str, provider_name: str | None, model: str | None,
                         sample: int) -> dict[str, Any] | None:
    """在本机 GPU 的解释器里跑微基准（panel 进程没有 torch，跑不了模型）。

    **为什么必须这样**：成本预估的 `ms/条` 只能实测。panel 跑在 Lite 解释器（无 torch），
    如果在 panel 里「测不出来就用常量」，那就是拍脑袋——用户拿到的 ETA 会是假的。
    这里把估算整个丢给 `EMBEDDING_PYTHON` 执行 `embedding_worker.py --estimate-only`，
    拿回来的每个数字都是真跑出来的。
    """
    py = config.EMBEDDING_PYTHON
    worker = config.REPO_ROOT / "scripts" / "embedding_worker.py"
    if not py or not Path(py).is_file() or not worker.is_file():
        return None
    cmd = [py, str(worker), "--estimate-only", "--kind", kind, "--sample", str(sample),
           "--no-preflight"]
    if provider_name:
        cmd += ["--provider", provider_name]
    if model:
        cmd += ["--model", model]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True,
                             cwd=str(config.REPO_ROOT), timeout=180)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    # 输出里可能混着 transformers 的告警：从后往前找第一个能解析的 JSON 对象
    for line in reversed((res.stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and "ms_per_item" in data:
            data["measured_by"] = f"subprocess:{py}"
            return data
    return None


def cost_estimate(kind: str = KIND_IMAGE, *, provider_name: str | None = None,
                  model: str | None = None, sample: int = 8) -> dict[str, Any]:
    """跑之前的预估：`N 镜 × 实测 ms/张 = 预计 X 分钟；约 Y MB 向量 + Z MB 索引`。"""
    name = (provider_name or config.EMBEDDING_PROVIDER or "local").strip().lower()
    if name == "local" and not _can_import_torch():
        ext = _cost_via_subprocess(kind, provider_name, model, sample)
        if ext is not None:
            return ext
    prov = provider(provider_name)
    info = prov.info()
    model_name = model or info.model
    counts = eligible_counts(kind, model_name)
    try:
        bench = micro_bench(kind, prov, sample=sample)
    except EmbeddingError as exc:
        bench = {"samples": 0, "ms_per_item": None, "reason": str(exc)}
    per_index, index_source = _index_bytes_per_vector()
    pending = counts["pending"]
    ms = bench.get("ms_per_item")
    vector_bytes = pending * DIMS * 4
    index_bytes = pending * per_index
    return {
        "kind": kind,
        "provider": info.name,
        "model": model_name,
        "dims": DIMS,
        "pending": pending,
        "done": counts["done"],
        "total": counts["total"],
        "ms_per_item": ms,
        "samples": bench.get("samples", 0),
        "eta_seconds": (round(pending * ms / 1000, 1) if ms else None),
        "eta_human": _human_duration(pending * ms / 1000) if ms else "未知（本次微基准没跑成）",
        "vector_mb": round(vector_bytes / 1e6, 1),
        "index_mb": round(index_bytes / 1e6, 1),
        "index_source": index_source,
        "bench_reason": bench.get("reason"),
    }


def _human_duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 90:
        return f"{seconds:.0f} 秒"
    if seconds < 5400:
        return f"{seconds / 60:.0f} 分钟"
    return f"{seconds / 3600:.1f} 小时"


# --------------------------------------------------------------------------- #
# 能力面（/api/capabilities 的 semantic 段）
# --------------------------------------------------------------------------- #
def provider_status(name: str, *, fresh: bool = False) -> dict[str, Any]:
    """单个 provider 的可用性。**探测失败不抛**，降级成 `available=false + reason`。

    结果缓存 `PROBE_TTL` 秒：`local` 的探测要起子进程读模型 config（几百 ms~数秒），
    设置页每次刷新都跑一遍不值得。`fresh=True`（`?fresh=1`）绕过缓存。
    """
    cached = _PROBE_CACHE.get(name)
    now = time.monotonic()
    if cached and not fresh and now - cached[0] < PROBE_TTL:
        return dict(cached[1])
    try:
        prov = provider(name, fresh=fresh)
        info = prov.info()
        alive, why = prov.ping()
        out = {"available": bool(alive), "model": info.model, "dims": info.dims,
               "image": info.supports_images, "text": info.supports_texts,
               "detail": info.detail, "reason": "" if alive else why}
    except EmbeddingError as exc:
        out = {"available": False, "model": None, "dims": None, "image": False,
               "text": False, "detail": "", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001
        out = {"available": False, "model": None, "dims": None, "image": False,
               "text": False, "detail": "",
               "reason": f"{type(exc).__name__}: {exc}"}
    _PROBE_CACHE[name] = (now, out)
    return dict(out)


def capabilities(*, fresh: bool = False, with_cost: bool = False) -> dict[str, Any]:
    """`/api/capabilities` 的 `semantic` 段：开关 + 三 provider + 双水位进度 + 成本。"""
    settings = read_settings()
    ready = ensure_ready()
    providers = {name: provider_status(name, fresh=fresh) for name in PROVIDER_NAMES}
    active = settings["provider"] or config.EMBEDDING_PROVIDER
    active_status = providers.get(active, {})
    # 三条都要成立才算「语义检索开着」：用户要开 + 环境就绪（pgvector/表）+ 当前 provider 可用。
    # 少了第三条会出现「开关是开的、检索却算不出向量」—— 那比关掉更糟（用户以为在搜语义）。
    enabled = (bool(settings["enabled"]) and bool(ready["ok"])
               and bool(active_status.get("available")))
    reason = "" if ready["ok"] else ready["reason"]
    if not reason and not active_status.get("available"):
        reason = f"{active} 不可用：{active_status.get('reason') or '未知原因'}"
    model = settings["model"] or active_status.get("model")
    progress = {}
    for kind in KINDS:
        try:
            counts = eligible_counts(kind, model or "")
            progress[kind] = {**counts,
                              "watermark": _watermark_json(watermark(kind, model or ""))}
        except Exception as exc:  # noqa: BLE001
            progress[kind] = {"done": 0, "pending": 0, "total": 0,
                              "watermark": None, "reason": f"{type(exc).__name__}: {exc}"}
    out: dict[str, Any] = {
        "enabled": enabled,
        "requested_enabled": bool(settings["enabled"]),
        "edition": _edition(),
        # `mode` 是**实际**检索模式（接线前恒为 keyword）；开关状态看 `requested_enabled`/`enabled`。
        "mode": search_mode(),
        "search_wired": SEMANTIC_SEARCH_WIRED,
        "available": bool(ready["ok"]) and any(p["available"] for p in providers.values()),
        "reason": reason,
        "active_provider": active,
        "image_embedding": bool(active_status.get("image")),
        "providers": providers,
        "progress": progress,
        "settings_source": settings["source"],
        "updated_at": _iso(settings.get("updated_at")),
    }
    if with_cost:
        try:
            out["cost"] = cost_estimate(KIND_IMAGE, provider_name=active, model=model)
        except Exception as exc:  # noqa: BLE001
            out["cost"] = {"error": f"{type(exc).__name__}: {exc}"}
    return out


# --------------------------------------------------------------------------- #
# 入队（复用 batch_jobs；up_mid=0 哨兵 + summary.kind，与 local_import 同口径）
# --------------------------------------------------------------------------- #
def enqueue(kind: str, *, provider_name: str | None = None, model: str | None = None,
            priority: int = 0, force: bool = False) -> dict[str, Any]:
    """把「算一批向量」写进 `batch_jobs` 队列（pending），由 worker 认领。

    去重：同一 `(kind, model)` 已经有 pending/running 的 job 时直接返回那一条 ——
    用户连点两次「开始」不该排两个队列项。

    **待算为 0 就不建 job**（卡 t_203d84b1 #2）：timer 每 2 分钟唤一次，原来每次
    都插一条空 job（实测 2 条/分钟 = 1440 行/天），把面板的作业列表淹掉、也让
    `batch_jobs` 变成日志垃圾场。`force=True` 不受限：那是「全部重算」，与待算集合无关。

    返回值里 `job_id=None` + `skipped="no_pending"` 表示「没活可干」——
    **调用方必须当成功处理**（exit 0），绝不能拿 None 去认领队列（那会抢走导入 job）。
    """
    if kind not in KINDS:
        raise EmbeddingError(f"不认识的向量类型 {kind!r}")
    prov = provider(provider_name)
    info = prov.info()
    model_name = model or info.model
    summary = {"kind": JOB_KIND, "embed_kind": kind, "provider": info.name,
               "model": model_name, "dims": DIMS, "force": bool(force)}
    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT id FROM batch_jobs
                WHERE status IN ('pending', 'running')
                  AND summary->>'kind' = %s
                  AND summary->>'embed_kind' = %s
                  AND summary->>'model' = %s
             ORDER BY id DESC LIMIT 1""",
            (JOB_KIND, kind, model_name))
        existing = cur.fetchone()
        if existing:
            conn.commit()
            return {"job_id": int(existing["id"]), "reused": True,
                    "embed_kind": kind, "model": model_name}
        counts = eligible_counts(kind, model_name)
        if not force and counts["pending"] == 0:
            # 没活可干：不插空 job（t_203d84b1 #2）。timer 每 2 分钟唤一次，
            # 插空 job = 1440 行/天的队列垃圾，面板作业列表被淹没。
            conn.commit()
            return {"job_id": None, "reused": False, "skipped": "no_pending",
                    "embed_kind": kind, "model": model_name, "pending": 0}
        cur.execute(
            """INSERT INTO batch_jobs (up_mid, up_name, total_items, status,
                                       started_at, finished_at, summary, priority)
               VALUES (0, %s, %s, 'pending', NULL, NULL, %s::jsonb, %s)
               RETURNING id""",
            (JOB_LABELS[kind], counts["pending"],
             json.dumps(summary, ensure_ascii=False), int(priority)))
        job_id = int(cur.fetchone()["id"])
        conn.commit()
    return {"job_id": job_id, "reused": False, "embed_kind": kind,
            "model": model_name, "pending": counts["pending"]}


def job_summary(job: dict[str, Any]) -> dict[str, Any]:
    """把 `batch_jobs.summary` 里的 embedding 段读成结构化字段（worker 用）。"""
    raw = job.get("summary") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    return raw if isinstance(raw, dict) else {}
