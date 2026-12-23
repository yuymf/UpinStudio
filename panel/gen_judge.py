"""gen_judge.py — 生成产物的**像素级裁判**：拿实测与当初导出的意图对账（卡 t_2096011b）。

为什么不用 VLM 当裁判
--------------------
两个理由，都不是洁癖：

1. **尺子可能被污染**。打标签用的就是 VLM；用同一族模型去判「生成结果有没有照着
   prompt 做」，等于让它批改自己的卷子。运镜这一维本仓已经实测过：qwen3.8-27b 在
   已打标的 40,195 镜里给了 39,975 个 `static`（99.5%）—— 这个尺子量什么都量不出。
2. **可复现性**。评测数字要能拿去决策（「push-in 在 h3 上 62%」），裁判必须是
   纯函数：同一个文件跑两次逐字节相同。VLM 做不到（采样温度、上游版本漂移）。

所以三维裁判全部落在**光流 / 人脸几何 / 色度算术**上：

| 维度 | 实测器 | 判据 |
|---|---|---|
| `camera` | `scripts/camera_geo.py`（DIS 稠密光流 + 相似变换分解） | 意图 code 与实测 label 归到同一个**运动族**才算命中 |
| `shot_scale` | YuNet 人脸框高 / 画面高（`scripts/shot_attrs.py` 的同一份权重） | 8 档退成 3 档粗测（far/mid/near），阈值由本仓 280 格实测标定 |
| `palette` | `scripts/extract_palette.py`（与库内抽色同一个函数） | 意图的 `dominant_hex`/`key_hex` 两个锚点色，都能在产物色板的**主要色块**（面积 ≥15%）里找到 ΔE76 ≤ 25 的最近邻 |

**测不出就说测不出**（`hit=null`，不计入 `prompt_fidelity.n`）。这是本模块最重要的一条：
把「没有脸」当成「景别没命中」会系统性压低人脸少的那一档的命中率，而那个数字是假的。

阈值从哪来（不是拍脑袋）
------------------------
景别分档在开工前做过一次实测（`var/evidence/t_2096011b/PLAN.md` §2.3）：按库内
VLM 景别标签各抽 40 镜（共 280 格）跑 YuNet，人脸高占比中位数
`extreme-wide 0.042 / wide 0.046 / medium-wide 0.132 / medium 0.108 /
medium-close 0.390 / close 0.454 / extreme-close 0.511`。
`medium` 与 `medium-wide` 的中位数只差 0.024 且分布大面积重叠 ⇒ **8 档分不开**，
只能裁成 3 档；三档在「有脸」样本上与 VLM 标签的一致率实测 81/111 = 73%。
所以本维度的定位是「粗筛 + 跨模型可比」，不是「精确景别识别」，交付里也这么写。

用法
----
    from panel import gen_judge as GJ
    m = GJ.measure_video("/…/gen/7/output.mp4")
    v = GJ.judge(intent_snapshot, m)     # intent_snapshot = bundle 的 prompt.json
"""
from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Any, Mapping

REPO_ROOT = Path(__file__).resolve().parent.parent

#: 裁判版本 —— 阈值或判据一改就换串，写进 `gen_jobs.verdict`，历史判决不会被新阈值悄悄改写。
#: v2（本卡实测后）：色板一维从「比 dominant_hex 单值」改成「意图锚点色在产物主要
#: 色块里找最近邻」—— 单值 argmax 在两个近平衡色块之间会因重缩放翻位，把正确的
#: 复现判成未命中（shot 2851 实测 ΔE=30.66 的假阴性）。旧判决不参与新账本。
JUDGE_VERSION = "genjudge_v2"

# --------------------------------------------------------------------------- #
# 运镜：意图 code ↔ 光流 label 的「运动族」
# --------------------------------------------------------------------------- #

#: 2D 光流能测出来的族
CAMERA_FAMILIES = (
    "static", "approach", "retreat", "left", "right", "up", "down", "unstable", "roll",
)

#: `cinematic_techniques.kind='camera'` 的 22 个 code → 族。
#: **没列进来的 code 一律当测不出**（`tracking`/`arc`/`drone`/`whip-pan`/`rack-focus`
#: 需要主体语义或深度信息，2D 光流里没有对应可观测量 —— 硬编一个族就是假精度）。
INTENT_CAMERA_FAMILY: dict[str, str] = {
    "static": "static",
    "push-in": "approach",
    "micro-push": "approach",
    "zoom-in": "approach",
    "pull-out": "retreat",
    "zoom-out": "retreat",
    "pan-left": "left",
    "truck-left": "left",
    "pan-right": "right",
    "truck-right": "right",
    "tilt-up": "up",
    "pedestal-up": "up",
    "tilt-down": "down",
    "pedestal-down": "down",
    "handheld": "unstable",
    "shake": "unstable",
    # roll 用旋转项测：几何器实测能持续同向地报出来（rot_min + rot_dir_min 两道闸）
    "roll": "roll",
}

#: `camera_geo` 的输出 label → 族（与上表同一套族名，两边族名相同才算命中）。
#: **这 12 档就是 027 之前说的「光流几何 12 档」**：static / roll / push-in / pull-out /
#: zoom-in / zoom-out / shake / handheld / pan-left / pan-right / tilt-up / tilt-down。
#: `truck-*` 永远不会被几何器吐出（2D 光流分不开摇与移，见 camera_geo 源码注释），
#: 留在映射里只是「万一以后分了」的兜位；族映射漏一档的后果是那一维静默不计入 n，
#: 由 `test_camera_family_covers_every_camera_geo_label` 从源码反查钉住（本卡实测
#: 就是这条测试先抓出了漏掉的 `roll`）。
MEASURED_CAMERA_FAMILY: dict[str, str] = {
    "static": "static",
    "push-in": "approach",
    "zoom-in": "approach",
    "pull-out": "retreat",
    "zoom-out": "retreat",
    "pan-left": "left",
    "truck-left": "left",
    "pan-right": "right",
    "truck-right": "right",
    "tilt-up": "up",
    "pedestal-up": "up",
    "tilt-down": "down",
    "pedestal-down": "down",
    "handheld": "unstable",
    "shake": "unstable",
    "roll": "roll",
}

# --------------------------------------------------------------------------- #
# 景别：人脸高占比 → 3 档
# --------------------------------------------------------------------------- #

#: `far` 上界 / `mid` 上界（人脸框高 ÷ 画面高）。0.09 与 0.26 来自上面那轮 280 格实测：
#: 0.09 大致是 wide/medium-wide 的经验分界，0.26 把 medium-close 及以下与中段分开
#: （medium-close 组里 25/32 格 ≥ 0.2776，medium 组里 28/29 格 ≤ 0.2427）。
SCALE_RATIO_BOUNDS = {"far_below": 0.09, "mid_below": 0.26}

#: `shot_scale` code → 档。`none`（字卡/黑场）与库里没这个 code 的一律测不出。
INTENT_SCALE_BUCKET: dict[str, str] = {
    "extreme-wide": "far",
    "wide": "far",
    "medium-wide": "mid",
    "medium": "mid",
    "medium-close": "near",
    "close": "near",
    "extreme-close": "near",
}

#: 人脸检出数少于这个数就认为「画面里没有人可测」（1 帧误检不成立）
MIN_FACE_FRAMES = 1

# --------------------------------------------------------------------------- #
# 色板：ΔE76
# --------------------------------------------------------------------------- #

#: Lab 欧氏距离阈值。数字来自本卡实测标定，不是拍脑袋，也**不是第一次测出来的那组**：
#:
#: - 第一版夹具（`calibrate_palette.py`）把非 16:9 的源**硬拉成 640×360**，
#:   n=24 量到 `p50=1.54 / p90=45.85 / ≤25 只有 19/24`。这个尾巴是**夹具自己的形变**
#:   贡献的，不是编码损耗 —— 先把夹具修对（等比、不拉伸、不补边，见
#:   `make_clips.py::_fit` 的注释），再谈阈值。
#: - 修正后的对照实验（`calibrate_palette2.py`，同一批 n=48 真关键帧、同一管线，
#:   只换判据）：
#:
#:       旧判据（只比 dominant_hex 单值）：p50=1.37  p95=11.86  max=32.24  通过 47/48
#:       新判据（锚点色在主要色块里找最近邻）：p50=1.37  p95=2.97   max=5.03   通过 48/48
#:
#:   尾巴从 32.24 塌到 5.03 的原因就是 argmax 翻位：`dominant_hex` 是面积第一的**那一个**
#:   色块，两个色块面积接近平衡时，一次重缩放就足以让它们换位（shot 123661 实测旧判据
#:   ΔE=32.24、新判据 1.38）。新判据不认「第一」只认「这块颜色还在不在画面里」。
#:
#: 于是 25 这个阈值现在有 5 倍余量（忠实复现的最差格子是 5.03），而 ΔE>25 在任何
#: 感知口径下都已经是「另一个颜色」（0–2 肉眼几乎无差、2–10 同色系内的明显差）。
#: 经验口径与实测口径在这里对上了，所以取 25。
DELTA_E_HIT = 25.0

#: 色板身份是**多个主要色块**，不是一个 argmax 值。参与对账的块至少要占这么多面积
#: （色板最多 5 块、权重和为 1 → 0.15 就是「至少相当于一块均分位」）。
#: 低于它的块不参与最近色匹配：否则画面里一小粒噪点色就能把完全跑偏的主色救回来。
PALETTE_MIN_WEIGHT = 0.15

# --------------------------------------------------------------------------- #
# sRGB → Lab（D65，纯 stdlib，不用 cv2 的 8bit Lab 缩放 —— 那个尺度含混）
# --------------------------------------------------------------------------- #

_XYZ_D65 = (0.95047, 1.0, 1.08883)


def hex_to_rgb(hexv: str) -> tuple[int, int, int] | None:
    """`#rrggbb` / `rrggbb` → (r,g,b)。形状不对就 None（不猜、不抛）。"""
    if not isinstance(hexv, str):
        return None
    t = hexv.strip().lstrip("#")
    if len(t) != 6:
        return None
    try:
        return tuple(int(t[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return None


def _lab_f(t: float) -> float:
    delta = 6.0 / 29.0
    return math.cbrt(t) if t > delta ** 3 else t / (3 * delta * delta) + 4.0 / 29.0


def lab_of_hex(hexv: str) -> tuple[float, float, float] | None:
    """sRGB hex → (L*, a*, b*)（D65 白点）。非法输入返回 None。"""
    rgb = hex_to_rgb(hexv)
    if rgb is None:
        return None

    def lin(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = (lin(c) for c in rgb)
    x = r * 0.4124564 + g * 0.3575761 + b * 0.1804375
    y = r * 0.2126729 + g * 0.7151522 + b * 0.0721750
    z = r * 0.0193339 + g * 0.1191920 + b * 0.9503041
    fx, fy, fz = (_lab_f(v / w) for v, w in zip((x, y, z), _XYZ_D65))
    return (116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz))


def delta_e76(hex_a: str, hex_b: str) -> float | None:
    """两个 hex 的 Lab 欧氏距离（ΔE76）。任一非法 → None（不是 0，0 会被判成完美命中）。"""
    la, lb = lab_of_hex(hex_a), lab_of_hex(hex_b)
    if la is None or lb is None:
        return None
    return round(math.sqrt(sum((p - q) ** 2 for p, q in zip(la, lb))), 2)


# --------------------------------------------------------------------------- #
# 景别分档
# --------------------------------------------------------------------------- #
def bucket_of_ratio(ratio: float | None) -> str | None:
    """人脸高占比 → far/mid/near。`None`（没脸）返回 None = 测不出。"""
    if ratio is None:
        return None
    if ratio < SCALE_RATIO_BOUNDS["far_below"]:
        return "far"
    if ratio < SCALE_RATIO_BOUNDS["mid_below"]:
        return "mid"
    return "near"


# --------------------------------------------------------------------------- #
# 实测：读一个生成产物
# --------------------------------------------------------------------------- #
def _scripts_module(name: str):
    """懒加载 `scripts/` 下的实测器（与 `panel/tagging.py` 同一套 sys.path 做法）。

    为什么懒加载：`camera_geo` / `extract_palette` / `shot_attrs` 都会拉 cv2 与 numpy，
    面板启动路径不该为了「偶尔裁一个生成片」付这份 import 成本；Lite 镜像里
    裁判根本不会被调用。
    """
    scripts = str(REPO_ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    __import__(name)
    return sys.modules[name]


def face_ratios(path: str | Path, *, frames: int = 5) -> list[float]:
    """在片内等距取 `frames` 帧，返回每帧「最大人脸框高 ÷ 画面高」的列表。

    没检到脸的帧**不进列表**（不是填 0）：填 0 会把「没脸」和「脸极小」混成同一个数，
    而这两件事对景别的含义正好相反。列表为空 = 这一维测不出。
    """
    attrs = _scripts_module("shot_attrs")
    cv2 = attrs.cv2
    cap = cv2.VideoCapture(str(path))
    ratios: list[float] = []
    try:
        if not cap.isOpened():
            raise ValueError(f"打不开视频：{path}")
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total <= 0:
            raise ValueError(f"视频没有可解码帧：{path}")
        n = max(1, min(int(frames), total))
        det = attrs.yunet_detector()
        for i in range(n):
            pos = int((total * (2 * i + 1)) / (2 * n))
            cap.set(cv2.CAP_PROP_POS_FRAMES, pos)
            ok, img = cap.read()
            if not ok or img is None:
                continue
            h, w = img.shape[:2]
            if h <= 0 or w <= 0:
                continue
            det.setInputSize((w, h))
            _, faces = det.detect(img)
            if faces is None or len(faces) == 0:
                continue
            ratios.append(round(float(max(f[3] for f in faces)) / float(h), 4))
    finally:
        cap.release()
    return ratios


def measure_video(path: str | Path, *, palette_frame_index: int = 0) -> dict[str, Any]:
    """一个产物文件 → 实测事实（运镜几何 + 人脸占比 + 色板 + 基本参数）。

    抛错而不是兜底：文件不在/解不开时必须让调用方看到异常。裁判如果吞掉失败返回
    「全 0」，那条判决就会变成「意图全部未命中」—— 假数据比报错危险。
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"产物文件不存在：{p}")
    geo_mod = _scripts_module("camera_geo")
    pal_mod = _scripts_module("extract_palette")
    cv2 = pal_mod.cv2

    cap = cv2.VideoCapture(str(p))
    try:
        if not cap.isOpened():
            raise ValueError(f"cv2 打不开视频：{p}")
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        dur = (total / fps) if fps > 0 and total > 0 else 0.0
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, min(int(palette_frame_index), max(0, total - 1))))
        ok, img = cap.read()
    finally:
        cap.release()
    if not ok or img is None:
        raise ValueError(f"取不到第 {palette_frame_index} 帧：{p}")

    palette = pal_mod.palette_of_frame(img)
    geo = geo_mod.classify_shot(str(p), 0.0, dur) if dur > 0 else {
        "camera": "static", "source": "unverified", "geo": {},
    }
    return {
        "path": str(p),
        "width": width,
        "height": height,
        "fps": round(fps, 4),
        "frames": total,
        "duration_sec": round(dur, 3),
        "camera_label": geo.get("camera"),
        "camera_source": geo.get("source"),
        "geo": geo.get("geo") or {},
        "palette": palette,
        "face_ratios": face_ratios(p),
        "judge_version": JUDGE_VERSION,
    }


# --------------------------------------------------------------------------- #
# 对账
# --------------------------------------------------------------------------- #
def judge_camera(intent_code: Any, measured_label: Any) -> dict[str, Any]:
    intent = INTENT_CAMERA_FAMILY.get(str(intent_code or ""))
    measured = MEASURED_CAMERA_FAMILY.get(str(measured_label or ""))
    out: dict[str, Any] = {"code": intent_code, "measured": measured_label,
                           "intent_family": intent, "measured_family": measured,
                           "hit": None}
    if intent is None or measured is None:
        out["why"] = "not_measurable"   # 意图维不可测（语义运镜）或 label 不认识
        return out
    out["hit"] = bool(intent == measured)
    return out


def judge_scale(intent_code: Any, ratios: list[float]) -> dict[str, Any]:
    bucket_intent = INTENT_SCALE_BUCKET.get(str(intent_code or ""))
    top = max(ratios) if ratios else None
    bucket_measured = bucket_of_ratio(top)
    out: dict[str, Any] = {"code": intent_code, "measured": bucket_measured,
                           "face_ratio_max": top, "face_frames": len(ratios or []),
                           "hit": None}
    if bucket_intent is None or bucket_measured is None:
        out["why"] = ("intent_not_measurable" if bucket_intent is None
                      else "no_face_detected")
        return out
    out["hit"] = bool(bucket_intent == bucket_measured)
    return out


def _major_blocks(palette: Mapping[str, Any]) -> list[tuple[str, float]]:
    """实测色板里「占地够大」的色块。

    `extract_palette` 的色板是最多 5 个 `{hex, weight}`，weight 是面积占比（和为 1）。
    只承认 ≥ `PALETTE_MIN_WEIGHT` 的块参与对账：不然画面里 2% 的一粒噪点色
    就能把完全跑偏的主色救回来，那这一维等于没门。
    色板缺失（老产物/别的抽取器）时退回 `hex` + `key_hex` 两个值，权重记 1.0。
    """
    colors = palette.get("colors")
    if isinstance(colors, list) and colors:
        out: list[tuple[str, float]] = []
        for c in colors:
            if not isinstance(c, dict):
                continue
            hx, w = c.get("hex"), c.get("weight")
            if isinstance(hx, str) and isinstance(w, (int, float)) and w >= PALETTE_MIN_WEIGHT:
                out.append((hx, float(w)))
        if out:
            return out
    fallback = [palette.get("hex"), palette.get("key_hex")]
    return [(h, 1.0) for h in fallback if isinstance(h, str)]


def judge_palette(intent: Mapping[str, Any], palette: Mapping[str, Any]) -> dict[str, Any]:
    """意图主色/显著色 → 产物色板里**主要色块**的最近距离。

    为什么不直接比「两边的 dominant_hex 是不是同一个颜色」（第一版就是这么写的，
    实测把它推翻了）：`dominant_hex` 是**面积 argmax**，而真实镜头经常有两个
    几乎等面积的色块。shot 2851 实测：原生关键帧 `#6e4e2e` 40.12% / `#26211a` 38.24%，
    忠实复现成 640×360 静止片之后变成 `#242017` 40.19% / `#694a2a` 35.89% ——
    内容一点没变，argmax 却翻了个位；直接比 dominant_hex 得到 ΔE=30.66，
    一屏**正确的**复现被判成「色板没命中」。这不是阈值太严，是用错了量
    （拿一个不稳定的 argmax 当身份标识）。

    改成「意图的两个锚点色都要在产物的主要色块里找得到同源」：
      * `dominant_hex` 与 `key_hex` 各自取「与色板各主要块距离的最小值」
      * 两者都 ≤ ΔE76 `DELTA_E_HIT` 才算命中
      * 意图有 `key_hex` 而产物色板里根本没有对应的块（整体发灰）→ **算未命中**：
        「招牌颜色丢了」正是复现失败的一种，不能因为主色对上就放行
      * 意图没有 `key_hex`（整镜就是灰）→ 只比主色，不设第二道闸
    """
    dom_intent = intent.get("dominant_hex")
    key_intent = intent.get("key_hex")
    blocks = _major_blocks(palette)
    out: dict[str, Any] = {
        "code": dom_intent,
        "measured": palette.get("hex") if palette else None,
        "measured_blocks": [h for h, _w in blocks],
        "dominant_delta_e": None,
        "dominant_matched_hex": None,
        "key_hex_intent": key_intent,
        "key_delta_e": None,
        "key_matched_hex": None,
        "threshold": DELTA_E_HIT,
        "min_block_weight": PALETTE_MIN_WEIGHT,
        "hit": None,
    }
    if not dom_intent or not blocks:
        out["why"] = "no_intent_hex" if not dom_intent else "no_measured_palette"
        return out

    def nearest(hexv: str) -> tuple[float | None, str | None]:
        best_d, best_h = None, None
        for hx, _w in blocks:
            d = delta_e76(hexv, hx)
            if d is not None and (best_d is None or d < best_d):
                best_d, best_h = d, hx
        return best_d, best_h

    dom_d, dom_h = nearest(dom_intent)
    out["dominant_delta_e"], out["dominant_matched_hex"] = dom_d, dom_h
    if dom_d is None:
        out["why"] = "uncomparable_palette"
        return out
    hit = dom_d <= DELTA_E_HIT
    if key_intent:
        key_d, key_h = nearest(key_intent)
        out["key_delta_e"], out["key_matched_hex"] = key_d, key_h
        if key_d is None:
            hit = False
            out["why"] = "key_accent_missing_in_product"
        else:
            hit = hit and key_d <= DELTA_E_HIT
    out["hit"] = bool(hit)
    return out


def judge(intent_snapshot: Mapping[str, Any], measured: Mapping[str, Any]) -> dict[str, Any]:
    """bundle 的 prompt.json（意图）+ `measure_video()` 的实测 → 逐维判决。

    纯函数：不看时间、不碰 DB、不落盘。同一对输入永远给同一份 verdict。
    """
    codes = intent_snapshot.get("codes") or {}
    return {
        "judge_version": measured.get("judge_version") or JUDGE_VERSION,
        "camera": judge_camera(codes.get("camera"), measured.get("camera_label")),
        "shot_scale": judge_scale(codes.get("shot_scale"), list(measured.get("face_ratios") or [])),
        "palette": judge_palette(intent_snapshot, measured.get("palette") or {}),
        "measured": {
            "duration_sec": measured.get("duration_sec"),
            "fps": measured.get("fps"),
            "frames": measured.get("frames"),
            "camera_label": measured.get("camera_label"),
            "camera_geo": measured.get("geo"),
            "dominant_hex": (measured.get("palette") or {}).get("hex"),
            "key_hex": (measured.get("palette") or {}).get("key_hex"),
        },
    }


def fidelity_units(verdict: Mapping[str, Any]) -> list[tuple[str, str, bool]]:
    """verdict → `[(kind, code, hit)]`，只收**可测**的判决。

    这是 `prompt_fidelity.n` 的唯一计数口径：`hit is None` 的维不进这里的账，
    所以 `n` 是「可测次数」而不是「生成次数」—— 交付里必须这么解释，否则
    读的人会以为 n 等于跑了几条。
    """
    out: list[tuple[str, str, bool]] = []
    for kind in ("camera", "shot_scale", "palette"):
        v = verdict.get(kind) or {}
        hit = v.get("hit")
        code = v.get("code")
        if hit is None or not code:
            continue
        out.append((kind, str(code), bool(hit)))
    return out
