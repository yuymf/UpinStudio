"""keyframes.py — 关键帧尺寸口径的唯一真源（「满血」= 原生长边，永不缩放）。

## 为什么要有这个模块

关键帧的尺寸口径原来散在三处：`scene_worker.KEYFRAME_LONG_SIDE`（新拆镜）、
`reextract_keyframes.TARGET_LONG_SIDE`（存量重抽）、`cutter.KEYFRAME_LONG_SIDE`
（切/并镜新帧）。三处各读一次 env，任何一处改漏，新老镜头尺寸就分叉，而且
分叉只在「刚好切了一刀」的镜头上暴露，很难发现。

现在三处统一调用本模块：

* `configured_long_side()`：`INSP_KEYFRAME_LONG_SIDE`，**0 = 原生**
  （不缩放，源片多宽关键帧就多宽）。这是生产缺省：用户要把关键帧发给 agent
  做仿色 / 构图参考，任何缩放都是不可逆的信息损失。
* `scale_filter()`：生成 ffmpeg 滤镜。原生模式返回 `null`（直通），
  这样 filter_complex 的 `split=2` 结构不用为两种模式写两套。
* `jpeg_long_side()` / `video_native_long_side()`：幂等判定用——存量关键帧
  是否已经达到「源片原生尺寸」，而不是「达到某个写死的数字」。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import statistics
import struct
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import config

#: 环境变量名（三处共用）
LONG_SIDE_ENV = "INSP_KEYFRAME_LONG_SIDE"
#: 0 = 原生长边（满血）
DEFAULT_LONG_SIDE = 0
#: 网格缩略图长边：只给人眼扫的，固定 160，**不跟着关键帧放大**。
THUMB_LONG_SIDE = 160
#: 缩略图 JPEG 质量（与 scene_worker / cutter / reextract_* 同源，改这里就是改全部）
THUMB_QUALITY = 5


def configured_long_side(default: int | None = None) -> int:
    """读当前配置的关键帧长边。0（或负数）= 原生。

    每次调用现读 env（不是 import 时快照），这样长跑进程里改配置/测试覆盖
    都能立刻生效。
    """
    raw = (os.environ.get(LONG_SIDE_ENV) or "").strip()
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_LONG_SIDE if default is None else int(default)
    return val if val >= 0 else 0


def scale_filter(long_side: int | None = None) -> str:
    """关键帧的 ffmpeg 缩放滤镜。

    原生模式返回 `null`（直通）：ffmpeg 里 `[a]null[k]` 合法，直通不改像素。
    指定正数时按「长边恰好等于该值」等比缩放（横竖片都正确）。
    """
    side = configured_long_side() if long_side is None else int(long_side)
    if side <= 0:
        return "null"
    return (f"scale=w='if(gte(iw,ih),{side},-2)'"
            f":h='if(gte(iw,ih),-2,{side})'")


def thumb_filter() -> str:
    return (f"scale=w='if(gte(iw,ih),{THUMB_LONG_SIDE},-2)'"
            f":h='if(gte(iw,ih),-2,{THUMB_LONG_SIDE})'")


# --------------------------------------------------------------------------- 关键帧锚点
# 卡 t_d984248b：锚点原来散在四处各算一遍（scene_worker 取中点、cutter 取中点、
# reextract_keyframes 取中点），改一处就分叉。统一到本函数：入点 = 镜头首帧，
# 中点 = 历史口径。入点更能代表「这一镜是什么」，也天然落在 start_sec 上，
# 与库里 shots.start_sec 逐条对得上（验收要求的关键帧时间戳一致性）。
ANCHOR_IN = "in"
ANCHOR_MID = "mid"
ANCHORS = (ANCHOR_IN, ANCHOR_MID)
#: 末帧兜底：取到片尾之后 ffmpeg 会出 0 字节，留 50ms 余量
_TAIL_MARGIN = 0.05


def anchor_time(start: float, end: float, anchor: str = ANCHOR_IN,
                duration: float | None = None) -> float:
    """镜头内取帧时刻（秒）。

    * `anchor='in'`  → 镜头入点（= shots.start_sec，验收逐条比对的就是它）
    * `anchor='mid'` → 镜头中点（历史口径）
    两者都夹到 `[0, duration-0.05]`：越界会让 ffmpeg 抽出 0 字节文件，
    表现为「这一镜没关键帧」而不是报错。
    """
    a = str(anchor or ANCHOR_IN).strip().lower()
    if a not in ANCHORS:
        raise ValueError(f"keyframe anchor 只接受 {'/'.join(ANCHORS)}，收到 {anchor!r}")
    st = float(start)
    en = float(end)
    t = st if a == ANCHOR_IN else st + (en - st) / 2.0
    if duration and float(duration) > 0:
        t = min(t, max(0.0, float(duration) - _TAIL_MARGIN))
    return max(0.0, t)


# --------------------------------------------------------------------------- 封面防黑探测
# 卡 t_d701d644：锚点改入点后，镜头入点常落在淡入/黑场帧上 ⇒ 封面（`thumbs/<id>/0.jpg`，
# 即首镜缩略图）成片变黑。
#
# **只有缩略图参与探测，关键帧永远守入点。** 这是 chief 定的口径，理由很硬：
# `keyframes/<id>/<i>.jpg` 是时间轴预览与剪辑的取帧依据，它必须与 `shots.start_sec`
# 逐条对得上；让它去「找好看的一帧」等于偷偷把锚点契约改了，而拆镜数据（`shots` 表）
# 一个字节都不许动。
#
# 判据有两层，都来自 ffmpeg `signalstats`，**都不是文件字节数**：
#
# 1. 「这张封面是不是黑的」= Y 动态范围 `YMAX - YMIN < 阈值`（卡面口径）。
# 2. 「这一帧画面是不是铺开了」= **YHIGH**（90 分位亮度）`>= 亮度门槛`。
#
# 为什么光有 (1) 不够：`YMAX - YMIN` 只看极值，一帧「黑底 + 一小块亮 logo」也能拿到
# range=148，可缩到 160px 亮部被平均掉，封面照样是黑的（实测 asset 726：源帧 range=148、
# 缩略图 range=18）。反过来淡入的第 1 帧 range 刚过 20 就停，封面是一层灰雾（实测
# asset 705/706/707/708 停在 range 21~31，人眼看仍是黑的）。YHIGH 是「90% 的像素有多亮」，
# 正好描述「画面铺开了没有」，而且**下采样几乎不改变分位数**，所以它能同时预测缩略图。
# 这也是 ffmpeg `blackdetect` 的思路（按「多少像素低于亮度阈值」判黑，不是看极值）。
#
# 生产链路是「先按入点出一张，再量这张 jpg，近黑才去探」：每镜只多一次小图 ffmpeg
# （~30ms），比每镜都解一遍源片便宜两个数量级；而 1% 的近黑镜头才付探测的钱。
_PROBE_PTS_EPS = 0.001
#: 探测窗口最多解多少帧（防病态 fps 把 metadata 输出撑爆；60s@60fps = 3600）
_PROBE_MAX_FRAMES = 4000
#: 落盘实测没过关时的重试步长（秒）：固定步长，**不按 rel 指数后退**
#  （指数后退在 rel=5.75s 时直接跳到 11.5s，越过 10s 窗口 ⇒ 只写一次就放弃）
_RETRY_STEP_SEC = 0.5
#: 一张封面最多写几次的**下限**（窗口 10s / 步长 0.5s ⇒ 实际预算 21 次）
_RETRY_MAX_MIN = 12
#: 一张封面最多写几次的**上限**（防病态窗口把写盘次数撑爆）
_RETRY_MAX_HARD = 120
#: `metadata=print` 的帧头行：`frame:12    pts:12345    pts_time:0.400000`
_FRAME_LINE = re.compile(r"^frame:(\d+)\s+pts:\S*\s+pts_time:(-?[0-9.]+)")
#: `metadata=print` 的统计行：`lavfi.signalstats.YMIN=16`
_STAT_LINE = re.compile(r"^lavfi\.signalstats\.(YMIN|YMAX|YHIGH|YAVG)=([0-9.]+)")


@dataclass(frozen=True)
class FrameChoice:
    """一次缩略图取帧决策的完整证据（落日志 / JSONL 审计用，不写库）。

    * `time`：缩略图实际取帧时刻（秒，绝对）
    * `anchor_time`：探测前的锚点时刻（= `shots.start_sec`，拆镜时间轴上的值）
    * `reason`：`entry_ok` 入点帧本身就够亮 / `shifted` 向后探测后换帧 /
      `no_visible` 探满上限仍无合格帧（`fallback_best=False` 时保留入点帧，
      `fallback_best=True` 时写窗口内 YAVG 最大的那帧）/
      `probe_disabled` N=0 关闭探测 / `probe_failed` ffmpeg 探不出（退回入点帧）/
      `thumb_missing` 缩略图不在盘上（只发生在巡检链路）
    * `offset_sec`：`time - anchor_time`，正数 = 向后偏移
    * `written_range` / `written_yhigh` / `written_yavg`：换帧后**落盘那张 jpg** 的
      实测动态范围 / 90 分位亮度 / 平均亮度（`shifted` 才有值，证明「换过帧」是量出来的）
    * `baseline_yavg` / `min_yavg`：本镜用的自适应亮度基线（该素材全片中位 YAVG）与
      由它算出的门槛（卡 t_6559316d）；基线拿不到时都是 None
    * `best_yavg`：窗口内最大的帧 YAVG（`no_visible` 时用它判断「是不是素材本身暗」）
    """

    time: float
    anchor_time: float
    reason: str
    frames_probed: int
    entry_range: float | None
    chosen_range: float | None
    offset_sec: float
    written_range: float | None = None
    written_yhigh: float | None = None
    written_yavg: float | None = None
    baseline_yavg: float | None = None
    min_yavg: float | None = None
    best_yavg: float | None = None

    @property
    def moved(self) -> bool:
        return self.reason == "shifted"

    def to_dict(self) -> dict:
        return {
            "time": round(self.time, 4),
            "anchor_time": round(self.anchor_time, 4),
            "reason": self.reason,
            "frames_probed": self.frames_probed,
            "entry_range": None if self.entry_range is None else round(self.entry_range, 2),
            "chosen_range": None if self.chosen_range is None else round(self.chosen_range, 2),
            "written_range": None if self.written_range is None else round(self.written_range, 2),
            "written_yhigh": None if self.written_yhigh is None else round(self.written_yhigh, 2),
            "written_yavg": None if self.written_yavg is None else round(self.written_yavg, 2),
            "baseline_yavg": None if self.baseline_yavg is None else round(self.baseline_yavg, 2),
            "min_yavg": None if self.min_yavg is None else round(self.min_yavg, 2),
            "best_yavg": None if self.best_yavg is None else round(self.best_yavg, 2),
            "offset_sec": round(self.offset_sec, 4),
        }


def _iter_signalstats(text: str):
    """逐帧产出 `(帧序号, pts_time, {YMIN,YMAX,YHIGH,YAVG})` —— 解析的唯一实现。"""
    cur_i: int | None = None
    cur_t: float | None = None
    cur: dict[str, float] = {}

    def flush():
        if cur_i is not None and "YMIN" in cur and "YMAX" in cur:
            return (cur_i, float(cur_t or 0.0), dict(cur))
        return None

    for line in (text or "").splitlines():
        m = _FRAME_LINE.match(line)
        if m:
            got = flush()
            if got:
                yield got
            cur_i, cur_t = int(m.group(1)), float(m.group(2))
            cur = {}
            continue
        m = _STAT_LINE.match(line)
        if m and cur_i is not None:
            cur[m.group(1)] = float(m.group(2))
    got = flush()
    if got:
        yield got


def parse_signalstats(text: str) -> list[tuple[float, float, float]]:
    """解析 `signalstats,metadata=print` 的输出 → `[(pts_time, YMIN, YMAX), ...]`。

    同时给 `frame_ranges()`（视频逐帧探测）和扫描脚本（整目录 jpg 批量实测）用，
    保证「生产判据」和「验收判据」是同一段解析代码，不会各算一套。
    """
    return [(t, st["YMIN"], st["YMAX"]) for _i, t, st in _iter_signalstats(text)]


def parse_signalstats_frames(text: str) -> list[tuple[int, float, float]]:
    """同上，但按**输出帧序号**索引 → `[(帧序号, YMIN, YMAX), ...]`。

    为什么需要这个：整目录 jpg 批量实测（`-start_number 0 -i %d.jpg`）时，
    image2 解复用器按 25fps 给 pts，`int(pts_time)` 会把第 0–24 帧全塌成 0 ——
    按时间索引会把「第 11 镜的黑帧」错记到第 0 镜头上（实测踩过：资产 689 的首镜
    纯黑 range=0 因此被漏掉，而第 11 镜被重复计两次）。目录批量只认帧序号。
    """
    return [(i, st["YMIN"], st["YMAX"]) for i, _t, st in _iter_signalstats(text)]


def parse_signalstats_full_frames(text: str) -> list[tuple[int, dict]]:
    """按帧序号索引的**完整**统计 → `[(帧序号, {YMIN,YMAX,YHIGH,YAVG}), ...]`。

    巡检脚本要用 YHIGH（「黑底亮斑」只有它看得见），而 `parse_signalstats_frames`
    只回 YMIN/YMAX。两条解析必须共用 `_iter_signalstats`，别在脚本里另写一套。
    """
    return [(i, dict(st)) for i, _t, st in _iter_signalstats(text)]


def is_black_stats(stats: dict, min_range: float, visible_luma: float = 0.0,
                   min_yavg: float = 0.0,
                   abs_range: float | None = None,
                   abs_yhigh: float | None = None) -> bool:
    """「这张图是不是黑的」——**唯一**判据。

    三条黑规则任一成立即为黑；其中**只有第三条（相对亮度线）**可以被绝对项推翻：

    * 绝对项（放行）：`range >= abs_range` **且** `YHIGH >= abs_yhigh`（缺省 100 / 80，
      env `INSP_THUMB_COVER_ABS_RANGE` / `_ABS_YHIGH`，0 = 关闭）
    * `YMAX - YMIN < min_range`（动态范围不够，画面是平的）
    * `YHIGH < visible_luma`（画面没铺开：黑底 + 一小块亮斑）
    * `YAVG < min_yavg`（整体太暗：卡 t_6559316d 的自适应亮度线）
    为什么前两条都要：`YMAX-YMIN` 只看极值，一帧「黑底 + 一小块亮 logo」也能拿到
    range=148（实测 asset 726：源帧 148、缩略图 18）；淡入灰雾停在 range 21~31
    人眼看仍是黑的（705/706/707/708）。YHIGH 是「90% 的像素有多亮」，下采样几乎
    不改变分位数，正好描述「画面铺开了没有」。

    为什么还要第三条：`YHIGH` 是**固定**门槛（40），对「亮片配暗封面」太松 —— 实测
    13 个封面 YAVG 11–20 照样过线（892 的封面 YAVG 18.5 / YHIGH 68，视觉纯黑）。
    固定数字必然二选一失败：定高了误伤真暗调素材（724 全片中位 30.7），定低了放过
    暗封面。`min_yavg` 由调用方按「该素材自己的中位亮度 × 倍率」算出来（`cover_criterion`），
    暗调片门槛自动降低，亮片门槛自动抬高。

    为什么还要第四条（绝对项放行，卡 t_3a8ead3e）：第三条是**相对**项，只在
    「跟素材自己比」的尺度上工作，对「一支很亮的片里的暗调实拍帧」必然敏感 ——
    实测 asset 517 全片中位 171.147（门槛 102.688），封面 YAVG 60.93 被判黑，可同一张
    封面 range=230、YHIGH=138，视觉是清晰的打碟画面。绝对项给的是「这张图本身可见」
    的下限：YHIGH ≥ 80（至少 10% 像素亮于 80/255）+ range ≥ 100 ⇒ 有高光也有影调层次。

    绝对项**只能推翻第三条**（相对亮度线），不能推翻前两条：`range < min_range` 与
    `YHIGH < visible_luma` 是「这张图自己是不是黑的」的绝对判断，谁都不许绕过
    （否则把 `min_range` 调高这种操作会被悄悄失效）。「黑底亮斑」和「淡入灰雾」
    因此一条都放不进来：`t_9e707739` 的 34 个历史真黑封面原件 YHIGH 最大只有 33，
    绝对项全部不触发（证据见 var/evidence/t_3a8ead3e/gate_historical_blacks.json）。

    为什么必须是**同一个函数**：卡 t_9e707739 的根因就是检测与验收各写一套 ——
    挑「哪些封面要修」只比 range，验收数「还剩几个黑」比 range+YHIGH，
    「黑底亮斑」这一类（range 高、YHIGH≈1）因此 30 个从未被重写。
    检测、替换帧校验、验收巡检一律调这里，不许再手写比较。
    """
    rng = float(stats["ymax"]) - float(stats["ymin"])
    yhigh = float(stats.get("yhigh") or 0.0)
    if rng < float(min_range):
        return True
    luma = float(visible_luma or 0.0)
    if luma > 0 and yhigh < luma:
        return True
    floor = float(min_yavg or 0.0)
    if floor > 0 and float(stats.get("yavg") or 0.0) < floor:
        a_range = (config.thumb_cover_abs_range() if abs_range is None
                   else float(abs_range))
        a_yhigh = (config.thumb_cover_abs_yhigh() if abs_yhigh is None
                   else float(abs_yhigh))
        # 相对亮度线可以被动绝对项推翻：有高光有影调层次 ⇒ 不是黑图
        if a_range > 0 and a_yhigh > 0 and rng >= a_range and yhigh >= a_yhigh:
            return False
        return True
    return False


def cover_criterion(baseline_luma: float | None,
                    ratio: float | None = None,
                    min_range: float | None = None) -> tuple[float, float]:
    """封面判据的**唯一**参数装配处 → `(min_range, min_yavg)`。

    * `min_range`：Y 动态范围下限（缺省 `INSP_THUMB_BLACK_RANGE` = 20）
    * `min_yavg`：亮度下限 = `ratio × baseline_luma`（ratio 缺省
      `INSP_THUMB_COVER_MEDIAN_RATIO` = 0.6；`baseline_luma` 是该素材全片中位 YAVG）

    `baseline_luma` 拿不到（源片不在盘 / 探测失败）或 `ratio=0` → `min_yavg=0`，
    判据退回「range + YHIGH」的历史口径（此时调用方自己决定 `visible_luma`）。
    探测脚本、生产取帧、验收巡检都调它，别再各写一份乘法。
    """
    thr = (config.thumb_black_range() if min_range is None
           else config.validate_black_range(min_range))
    r = (config.thumb_cover_median_ratio() if ratio is None
         else config.validate_cover_median_ratio(ratio))
    if not baseline_luma or float(baseline_luma) <= 0 or r <= 0:
        return float(thr), 0.0
    return float(thr), round(float(r) * float(baseline_luma), 3)


# --------------------------------------------------------------------------- 全片中位亮度
# 卡 t_6559316d：封面的合格线要跟「这支素材自己的典型亮度」比，而不是跟一个拍出来的
# 常数比。全片等距采 N 帧算 YAVG 中位 —— 中位对黑场/闪白不敏感，正好是「这支片平常
# 有多亮」。一次 ffmpeg（`fps=N/dur`）解码全片，实测 2.6–4.7s/300s 片。
#
# 结果必须缓存：冷层还有 420 个资产要跑，每个资产只该算一次。落 json 而不是加 `assets`
# 字段，理由：① 不动生产库 schema（`shots`/`assets` 都不碰，回滚只需删一个文件）；
# ② 缓存是**派生数据**，指纹（路径+字节数+mtime）一变自动失效，放进库里反而要写迁移
# 去维护失效逻辑。文件按源片绝对路径建 key，进程内再做一层 memo（19 万镜的批量里
# 不会每次 stat 一次盘）。
_MEDIAN_CACHE_NAME = "cover_median_luma.json"
_MEDIAN_MEMO: dict[str, dict] = {}
_MEDIAN_MEMO_MTIME: float | None = None
_MEDIAN_LOCK = threading.Lock()


def median_cache_path() -> Path:
    """中位亮度缓存文件（`$INSP_DATA_ROOT/cache/cover_median_luma.json`）。"""
    return Path(config.DATA_ROOT) / "cache" / _MEDIAN_CACHE_NAME


def _median_cache_load() -> dict:
    global _MEDIAN_MEMO, _MEDIAN_MEMO_MTIME
    path = median_cache_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        with _MEDIAN_LOCK:
            _MEDIAN_MEMO, _MEDIAN_MEMO_MTIME = {}, None
        return {}
    with _MEDIAN_LOCK:
        if _MEDIAN_MEMO_MTIME == mtime:
            return _MEDIAN_MEMO
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        _MEDIAN_MEMO, _MEDIAN_MEMO_MTIME = data, mtime
        return _MEDIAN_MEMO


def _median_cache_put(key: str, rec: dict) -> None:
    """写回一条缓存：重新读盘 → 合并 → 原子替换。

    多进程（拆镜 7 workers）会同时写同一个文件：读-改-写 + `os.replace` 至少保证
    文件永远是一份完整 JSON（不会读到半个对象）；并发丢一条的代价只是下次重算。
    """
    global _MEDIAN_MEMO_MTIME
    path = median_cache_path()
    with _MEDIAN_LOCK:
        try:
            cur = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            if not isinstance(cur, dict):
                cur = {}
        except (OSError, ValueError):
            cur = {}
        cur[key] = rec
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.tmp{os.getpid()}_{uuid.uuid4().hex[:8]}")
            tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            return
        _MEDIAN_MEMO.clear()
        _MEDIAN_MEMO.update(cur)
        try:
            _MEDIAN_MEMO_MTIME = path.stat().st_mtime
        except OSError:
            _MEDIAN_MEMO_MTIME = None


def _fingerprint(src: Path) -> str:
    """源片指纹：路径 + 字节数 + mtime（换片/重新下载 ⇒ 缓存自动失效）。"""
    st = src.stat()
    return hashlib.sha1(
        f"{src.resolve()}|{st.st_size}|{int(st.st_mtime)}".encode("utf-8")).hexdigest()[:16]


def video_median_luma(src: Path | str, samples: int | None = None,
                      timeout: int = 300) -> float | None:
    """全片等距采 `samples` 帧，返回 YAVG 的中位数。读不到 → None。

    采样方式：每帧一次 `-ss T -i src -frames:v 1` 快 seek（`T = dur*(i+0.5)/N`）。
    为什么不一次 `fps=N/dur` 解全片：**耗时随片长线性增长** —— 实测 9610s 的素材
    全片解码要 33s，416 支（合计 188 小时）全量要 30 分钟以上；快 seek 法在 9610s
    的片子上只要 7s，且与全片解码法算出的中位差 < 0.5（calib_median2.py 实测
    892: 119.3 vs 119.4；724: 30.9 vs 31.3；707: 46.0 vs 45.9；603: 70.9 vs 70.7）。
    也不用 `-skip_frame nokey`：只解关键帧会偏向「切点=亮画面」，724 的中位从 30.9
    被拉到 39.4，门槛跟着抬高 28%，暗调片会被误伤。
    """
    p = Path(src)
    if not p.is_file():
        return None
    n = (config.thumb_cover_median_samples() if samples is None
         else config.validate_cover_median_samples(samples))
    dur = _probe_duration(p)
    if not dur or dur <= 0:
        return None
    vals: list[float] = []
    for i in range(n):
        t = dur * (i + 0.5) / n
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
               "-ss", f"{t:.3f}", "-i", str(p), "-an", "-sn", "-dn",
               "-frames:v", "1", "-vf", "signalstats,metadata=print:file=-",
               "-f", "null", "-"]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            continue
        for _i, _t, st in _iter_signalstats(proc.stdout):
            if "YAVG" in st:
                vals.append(st["YAVG"])
                break
    if not vals:
        return None
    return round(float(statistics.median(vals)), 3)


def _probe_duration(src: Path | str, timeout: int = 120) -> float:
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", str(src)],
                           capture_output=True, text=True, timeout=timeout)
        return float((p.stdout or "").strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def cached_median_luma(src: Path | str, samples: int | None = None,
                       refresh: bool = False) -> tuple[float | None, str]:
    """带缓存的全片中位亮度 → `(median, source)`，`source` ∈ `cache` / `computed` / `missing`。

    `missing`（源片不在盘 / 解码失败）时返回 `(None, "missing")`，调用方退回旧口径。
    """
    p = Path(src)
    if not p.is_file():
        return None, "missing"
    try:
        key = _fingerprint(p)
    except OSError:
        return None, "missing"
    cache = _median_cache_load()
    rec = cache.get(str(p.resolve()))
    if (not refresh and isinstance(rec, dict) and rec.get("fingerprint") == key
            and rec.get("median") is not None):
        return float(rec["median"]), "cache"
    med = video_median_luma(p, samples=samples)
    if med is None:
        return None, "missing"
    _median_cache_put(str(p.resolve()), {
        "fingerprint": key, "median": med, "samples": int(samples or 0) or None,
        "path": str(p), "measured_at": int(time.time()),
    })
    return med, "computed"



def _signalstats(src: Path | str, input_args: list[str], output_args: list[str],
                 timeout: int) -> list[dict]:
    """跑一次 `signalstats,metadata=print`，返回 `[{t, ymin, ymax, yhigh, yavg}, ...]`。

    `input_args` 在 `-i` **之前**（`-ss` / `-t`），`output_args` 在 `-i` 之后
    （`-frames:v` 之类是输出选项，放到输入侧 ffmpeg 会直接报错）。

    探不出（原片坏 / ffmpeg 不支持）→ 空列表，**不抛异常**：取帧链路上「探测坏了」
    不该让整支资产零产出。
    """
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *input_args,
           "-i", str(src), "-an", "-sn", "-dn", *output_args,
           "-vf", "signalstats,metadata=print:file=-", "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return []
    return [{"t": t, "ymin": st["YMIN"], "ymax": st["YMAX"],
             "yhigh": st.get("YHIGH"), "yavg": st.get("YAVG")}
            for _i, t, st in _iter_signalstats(p.stdout)]


def frame_stats(src: Path | str, start_sec: float, max_sec: float,
                timeout: int = 120) -> list[dict]:
    """从 `start_sec` 起连续解出 `max_sec` 秒内的逐帧亮度统计。

    一次 ffmpeg 调用搞定，不落任何图片文件 —— 探测本身不产生中间产物。
    窗口按**秒**给（不是帧数）：卡面缺省的「10 帧」在 30fps 下只有 0.33s，实测远不够
    （asset 706 要探到 3s 才见到画面）。
    """
    span = max(0.0, float(max_sec))
    if span <= 0:
        return []
    frames = _signalstats(src,
                          ["-ss", f"{max(0.0, float(start_sec)):.3f}", "-t", f"{span:.3f}"],
                          ["-frames:v", str(_PROBE_MAX_FRAMES)], timeout)
    # 浮点累积会让最后一帧的 pts_time 比 max_sec 多出几毫秒，按 span 再截一次，
    # 保证「探 N 秒」的口径与配置逐位一致。
    return [f for f in frames if f["t"] <= span + _PROBE_PTS_EPS]


def frame_ranges(src: Path | str, start_sec: float, max_sec: float,
                 timeout: int = 120) -> list[tuple[float, float, float]]:
    """`frame_stats()` 的瘦身版：`[(相对时刻秒, YMIN, YMAX), ...]`（验收/巡检用）。"""
    return [(f["t"], f["ymin"], f["ymax"]) for f in frame_stats(src, start_sec, max_sec, timeout)]


def image_stats(path: Path | str, timeout: int = 60) -> dict | None:
    """单张图的亮度统计（含 YHIGH / YAVG）。读不到 → None。

    判「**已产出**的 jpg 是不是黑的」用它，而不是看文件字节数：字节数只是代理指标，
    低细节但正常的画面（白墙 / 纯色字幕卡 / 大光圈虚化）一样很小。
    """
    p = Path(path)
    if not p.is_file() or p.stat().st_size <= 0:
        return None
    frames = _signalstats(p, [], ["-frames:v", "1"], timeout)
    if not frames:
        return None
    f = frames[0]
    f["range"] = f["ymax"] - f["ymin"]
    return f


def image_range(path: Path | str, timeout: int = 60) -> float | None:
    """单张图的 Y 动态范围（YMAX-YMIN）。读不到 → None。"""
    st = image_stats(path, timeout)
    return None if st is None else st["range"]


def write_thumb(src: Path | str, dst: Path | str, time_sec: float, *,
                quality: int = THUMB_QUALITY, timeout: int = 120) -> bool:
    """只抽一张 160px 缩略图（原子写：临时文件 + rename，面板永远读不到半张图）。

    和「关键帧 + 缩略图一次 split 出两张」的区别：本函数**不碰关键帧**。缩略图允许
    离开入点（卡 t_d701d644 的 A1 口径），关键帧不许 —— 所以两者必须能分开写。
    """
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.stem}.tmp{os.getpid()}_{uuid.uuid4().hex[:8]}.jpg")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
           "-ss", f"{max(0.0, float(time_sec)):.3f}", "-i", str(src),
           "-vf", thumb_filter(), "-frames:v", "1", "-q:v", str(quality),
           "-y", str(tmp)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
        if p.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            tmp.unlink(missing_ok=True)
            return False
    except (OSError, subprocess.SubprocessError):
        tmp.unlink(missing_ok=True)
        return False
    tmp.replace(dst)
    return True


def choose_thumb_frame(src: Path | str, thumb_path: Path | str, start_sec: float, *,
                       probe_sec: float | None = None,
                       min_range: float | None = None,
                       visible_luma: float | None = None,
                       duration: float | None = None,
                       current_range: float | None = None,
                       entry_known_black: bool = False,
                       baseline_luma: float | None = None,
                       median_ratio: float | None = None,
                       fallback_best: bool = False,
                       rewrite: bool = True) -> FrameChoice:
    """决定「这一镜的缩略图取哪一帧」：入点帧不合格就向后探测，取第一个合格帧。

    * 窗口：`[入点, 入点 + N 秒]`，**不受本镜中点/镜尾约束**（卡 t_d701d644 的 A1
      决定）—— 5 帧防抖把片头黑场切成独立短镜时，可见帧本来就落在镜尾之后。
      N 缺省 60s（卡 t_6559316d：892 的首个合格帧在入点 +37.5s）。
    * 合格判据只有一条实现 `is_black_stats()`：
      动态范围 `>= min_range` **且** `YAVG >= min_yavg`（`= ratio × baseline_luma`），
      或者命中**绝对项**（`range >= 100` 且 `YHIGH >= 80`，卡 t_3a8ead3e ——
      「整体偏暗但细节完整」的实拍帧不该被相对亮度线误杀）。
      `baseline_luma` 是该素材全片 YAVG 中位（`cached_median_luma()`）—— 固定门槛
      对「亮片配暗封面」太松，必须跟素材自己的基线比。基线拿不到时退回
      「range + `visible_luma`（YHIGH）」的旧口径。
    * `entry_known_black=True`：调用方已实测**这张缩略图**是黑的 ⇒ 不再把入点帧当
      `entry_ok` 返回（160px 缩放会把小面积亮部平均掉：asset 726 源帧 range=148，
      缩略图只有 18）。
    * 探满上限仍没有合格帧：
      - `fallback_best=False`（缺省，历史契约）→ **保留入点帧**（`time == 入点`）；
      - `fallback_best=True`（卡 t_6559316d 的封面口径）→ 写窗口内 **YAVG 最大**的那帧，
        并在 `best_yavg` / `written_yavg` 里留下证据，供回执判断「是不是素材本身暗」。
    * `probe_sec=0` → 关闭探测，行为与改造前完全一致（可一键回退）。
    * `rewrite=True`（生产）会真的重写 `thumb_path` 并**量一次写后的 jpg**，保证
      「换过帧」是落盘实测的，不是「算对了但没接进命令行」的假绿。

    `N` / 阈值 / 亮度门槛缺省取 `panel.config` 的 env 口径
    （`INSP_THUMB_BLACK_PROBE_SEC` / `INSP_THUMB_BLACK_RANGE` /
    `INSP_THUMB_COVER_MEDIAN_RATIO` / `INSP_THUMB_BLACK_VISIBLE_LUMA`），
    CLI 传参时由调用方显式覆盖。
    """
    t0 = max(0.0, float(start_sec))
    n = (config.thumb_black_probe_sec() if probe_sec is None
         else config.validate_black_probe_sec(probe_sec))
    thr, min_yavg = cover_criterion(baseline_luma, median_ratio, min_range)
    # 有自适应基线时 YHIGH 这条固定门槛让位（卡 t_6559316d 的规格就是
    # 「YAVG >= 0.6×median 且 range >= 20」两条）；没有基线才用历史口径。
    if baseline_luma and float(baseline_luma) > 0 and min_yavg > 0:
        luma = 0.0 if visible_luma is None else config.validate_black_visible_luma(visible_luma)
    else:
        luma = (config.thumb_black_visible_luma() if visible_luma is None
                else config.validate_black_visible_luma(visible_luma))
    base = None if not baseline_luma else float(baseline_luma)
    yfloor = min_yavg or None
    cur = current_range
    if n <= 0:
        return FrameChoice(t0, t0, "probe_disabled", 0, cur, cur, 0.0,
                           baseline_yavg=base, min_yavg=yfloor)
    span = n
    if duration and float(duration) > 0:
        span = min(span, max(0.0, float(duration) - t0 - _TAIL_MARGIN))
    if span <= 0:
        return FrameChoice(t0, t0, "probe_failed", 0, cur, cur, 0.0,
                           baseline_yavg=base, min_yavg=yfloor)
    frames = frame_stats(src, t0, span)
    if not frames:
        return FrameChoice(t0, t0, "probe_failed", 0, cur, cur, 0.0,
                           baseline_yavg=base, min_yavg=yfloor)
    entry_range = frames[0]["ymax"] - frames[0]["ymin"]

    def good(f: dict) -> bool:
        return not is_black_stats(f, thr, luma, min_yavg)

    max_tries = min(_RETRY_MAX_HARD,
                    max(_RETRY_MAX_MIN, int(span / _RETRY_STEP_SEC) + 1))
    tried = 0
    next_rel = 0.0
    # `no_visible` 的契约（fallback_best=False）是「保留入点帧」，所以第一次覆写前先把
    # 原件记下来，探满上限仍不合格时写回去。否则盘上留下的是**最后一次失败的候选帧**，
    # 而回执说「保留入点帧」—— 回执与磁盘不一致（卡 t_9e707739 实测 8 个）。
    original: bytes | None = None
    if rewrite and not fallback_best:
        try:
            p = Path(thumb_path)
            original = p.read_bytes() if p.is_file() else None
        except OSError:
            original = None
    # 兜底候选：窗口内 YAVG 最大的帧（`fallback_best=True` 时探满仍不合格就写它）。
    # 循环里可能因重试预算 `break`，所以窗口最大值在循环**之后**统一算。
    best: dict | None = None
    for f in frames:
        if not good(f):
            continue
        rel = f["t"]
        rng = f["ymax"] - f["ymin"]
        if rel <= _PROBE_PTS_EPS:
            if entry_known_black:
                continue      # 已实测这张封面是黑的（缩放丢细节），入点帧不作数
            return FrameChoice(t0, t0, "entry_ok", len(frames), entry_range, rng, 0.0,
                               baseline_yavg=base, min_yavg=yfloor)
        if rel + _PROBE_PTS_EPS < next_rel:
            continue          # 上一次落盘实测没过关 ⇒ 跳过，按步长往后找
        if not rewrite:
            return FrameChoice(t0 + rel, t0, "shifted", len(frames), entry_range, rng, rel,
                               baseline_yavg=base, min_yavg=yfloor,
                               best_yavg=f.get("yavg"))
        # 换帧要**实测落盘结果**：160px 缩放 + JPEG 都可能把刚过线的画面又压黑
        # （实测 asset 726：源帧 range=148，缩略图只有 18），那就继续往后找。
        # 重试用**固定步长**：指数后退（`rel + max(step, rel)`）在 rel=5.75s 时会直接
        # 跳到 11.5s、越过窗口 ⇒ 只写一次就放弃（624/725/759/782/870 全栽在这）。
        # 预算按窗口长度算，保证整个窗口都被覆盖：固定 12 次在「临界平台」上会被耗尽
        # （实测 asset 680：前 12s 每帧源帧刚过线、落盘都不够亮，12 次全用光，
        #  永远走不到 12.7s 那个真正够亮的帧）。60s 窗口 ⇒ 上限 120 次（0.5s 步长）。
        if tried >= max_tries:
            break
        tried += 1
        next_rel = rel + _RETRY_STEP_SEC
        if not write_thumb(src, thumb_path, t0 + rel):
            continue
        st = image_stats(thumb_path)
        if st is not None and not is_black_stats(st, thr, luma, min_yavg):
            return FrameChoice(t0 + rel, t0, "shifted", len(frames), entry_range,
                               rng, rel, st["range"], st.get("yhigh"), st.get("yavg"),
                               baseline_yavg=base, min_yavg=yfloor,
                               best_yavg=f.get("yavg"))
    if frames:
        best = max(frames, key=lambda f: float(f.get("yavg") or 0.0))
    if best is not None and fallback_best:
        # 探满 60s 仍无合格帧 ⇒ 写窗口内最亮的那帧（至少别交一张纯黑），
        # 并把它的实测亮度带回去，让回执能逐条判断「是不是素材本身暗」。
        rel = float(best["t"])
        rng = best["ymax"] - best["ymin"]
        written: dict | None = None
        if rewrite and write_thumb(src, thumb_path, t0 + rel):
            written = image_stats(thumb_path)
        return FrameChoice(t0 + rel, t0, "no_visible", len(frames), entry_range, rng, rel,
                           None if written is None else written["range"],
                           None if written is None else written.get("yhigh"),
                           None if written is None else written.get("yavg"),
                           baseline_yavg=base, min_yavg=yfloor,
                           best_yavg=best.get("yavg"))
    if original is not None:
        _restore_bytes(thumb_path, original)
    return FrameChoice(t0, t0, "no_visible", len(frames), entry_range,
                       max((f["ymax"] - f["ymin"]) for f in frames), 0.0,
                       baseline_yavg=base, min_yavg=yfloor,
                       best_yavg=None if best is None else best.get("yavg"))


def _restore_bytes(dst: Path | str, data: bytes) -> bool:
    """把原件字节原子写回（`no_visible` 时恢复入点帧用）。"""
    dst = Path(dst)
    tmp = dst.with_name(f"{dst.stem}.restore{os.getpid()}_{uuid.uuid4().hex[:8]}.jpg")
    try:
        tmp.write_bytes(data)
        tmp.replace(dst)
        return True
    except OSError:
        tmp.unlink(missing_ok=True)
        return False


def ensure_visible_thumb(src: Path | str, thumb_path: Path | str, start_sec: float, *,
                         probe_sec: float | None = None,
                         min_range: float | None = None,
                         visible_luma: float | None = None,
                         duration: float | None = None,
                         current_range: float | None = None,
                         baseline_luma: float | None = None,
                         median_ratio: float | None = None,
                         fallback_best: bool = False,
                         rewrite: bool = True) -> FrameChoice:
    """「先按入点出一张，再量这张 jpg，不合格才去探」—— 生产链路唯一的入口。

    每镜只多一次小图 ffmpeg（~30ms），比每镜都解一遍源片便宜两个数量级；
    只有真的不合格的镜头才付探测的钱。

    `baseline_luma` 是该素材全片 YAVG 中位（`cached_median_luma()`）：传了它，合格线
    就是 `0.6 × median`（自适应，卡 t_6559316d）；不传则退回「range + YHIGH」旧口径。
    调用点必须显式传（有静态测试钉住）—— 漏传等于悄悄退回固定门槛。

    返回 `FrameChoice`，`reason` 语义见 `choose_thumb_frame`；另外两种：
    `thumb_missing` 缩略图不在盘上（巡检链路）、`probe_failed` 量不出来。
    **关键帧一律不参与**：它永远守入点，本函数连它的路径都不接受。

    注意 `entry_known_black=True`：走到探测这一步就说明**这张缩略图实测不合格**，
    所以入点帧不能因为「源帧够亮」而被当成合格封面（160px 缩放会把小面积亮部
    平均掉：asset 726 源帧 range=148，缩略图只有 18）。
    """
    thumb = Path(thumb_path)
    n = (config.thumb_black_probe_sec() if probe_sec is None
         else config.validate_black_probe_sec(probe_sec))
    if n <= 0:
        # 探测关闭：连「量这张 jpg」都不做 —— 回退路径必须与改造前逐位一致，
        # 而且不该为此多付每镜一次 ffmpeg 的钱。
        t0 = max(0.0, float(start_sec))
        return FrameChoice(t0, t0, "probe_disabled", 0, None, None, 0.0)
    if not thumb.is_file() or thumb.stat().st_size <= 0:
        return FrameChoice(max(0.0, float(start_sec)), max(0.0, float(start_sec)),
                           "thumb_missing", 0, None, None, 0.0)
    thr, min_yavg = cover_criterion(baseline_luma, median_ratio, min_range)
    if baseline_luma and float(baseline_luma) > 0 and min_yavg > 0:
        luma = 0.0 if visible_luma is None else config.validate_black_visible_luma(visible_luma)
    else:
        luma = (config.thumb_black_visible_luma() if visible_luma is None
                else config.validate_black_visible_luma(visible_luma))
    st = image_stats(thumb)
    if st is None:
        return FrameChoice(max(0.0, float(start_sec)), max(0.0, float(start_sec)),
                           "probe_failed", 0, None, None, 0.0)
    cur = current_range if current_range is not None else st["range"]
    if not is_black_stats(st, thr, luma, min_yavg):
        return FrameChoice(max(0.0, float(start_sec)), max(0.0, float(start_sec)),
                           "entry_ok", 0, cur, cur, 0.0,
                           baseline_yavg=None if not baseline_luma else float(baseline_luma),
                           min_yavg=min_yavg or None)
    return choose_thumb_frame(src, thumb, start_sec, probe_sec=probe_sec,
                              min_range=thr, duration=duration,
                              visible_luma=luma,
                              current_range=cur, entry_known_black=True,
                              baseline_luma=baseline_luma, median_ratio=median_ratio,
                              fallback_best=fallback_best,
                              rewrite=rewrite)



# --------------------------------------------------------------------------- JPEG 尺寸
def jpeg_size(path: Path | str) -> tuple[int, int] | None:
    """解析 JPEG 的 SOF 段拿 (width, height)。不是 JPEG / 读不到 → None。

    为什么不用 PIL：这是上万次调用级别的轻量探测，stdlib 一个函数就够，
    少一个依赖少一处失效。
    """
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"\xff\xd8":
                return None
            while True:
                b = f.read(1)
                if not b:
                    return None
                if b != b"\xff":
                    continue
                marker = f.read(1)
                while marker == b"\xff":          # 多个 0xFF 连写是合法填充
                    marker = f.read(1)
                if not marker:
                    return None
                m = marker[0]
                if m in (0xD8, 0xD9) or 0xD0 <= m <= 0xD7 or m == 0x01:
                    continue                      # 无长度字段的 marker
                raw = f.read(2)
                if len(raw) < 2:
                    return None
                seg_len = struct.unpack(">H", raw)[0]
                if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                         0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    body = f.read(5)
                    if len(body) < 5:
                        return None
                    height, width = struct.unpack(">HH", body[1:5])
                    return width, height
                f.seek(seg_len - 2, os.SEEK_CUR)
    except OSError:
        return None


def jpeg_long_side(path: Path | str) -> int:
    """文件的长边像素；拿不到尺寸按 0（视为「不达标，要重抽」）。"""
    size = jpeg_size(path)
    return max(size) if size else 0


# --------------------------------------------------------------------------- 视频原生尺寸
def video_native_size(path: Path | str) -> tuple[int, int] | None:
    """ffprobe 取视频流真实 (width, height)；失败 → None。"""
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=120,
        )
        if p.returncode != 0:
            return None
        streams = (json.loads(p.stdout or "{}") or {}).get("streams") or []
        if not streams:
            return None
        w = int(streams[0].get("width") or 0)
        h = int(streams[0].get("height") or 0)
        return (w, h) if w > 0 and h > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def video_native_long_side(path: Path | str) -> int:
    size = video_native_size(path)
    return max(size) if size else 0
