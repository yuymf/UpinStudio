"""时码唯一真源：有理帧率 → 真实帧号 → 非 drop-frame SMPTE 时码。

## 为什么必须集中一份

29.97 的真实帧率是 ``30000/1001``（≈29.97002997），既不是 ``29.97`` 也不是 ``30``。
``N/1.001`` 这一族制式（23.976 / 29.97 / 59.94 / 19.98）只能靠分数表达，
用 float 会被两个坑同时咬：

1. **帧号漂移**：按 ``29.97`` 而不是 ``30000/1001`` 算帧号，每 1000 秒差 0.03 帧。
2. **口径混用**（真正的硬伤）：旧实现 ``panel/db.py::_edl_tc`` 与
   ``panel/static/app.js::fmtSmpte`` 各写一遍，前端按 ``round(fps) = 30`` 算帧号，
   后端按 ``round(fps) = 30`` 算「每秒几格」——同一秒在监视器 HUD 和 EDL 里是两个
   不同时码（资产 2008 尾部差 288 帧 / 9.6 秒），而且前端算出的帧号
   288277 在 30000/1001 的片源里根本不存在（ffprobe 实测该片只有 287995 帧）。

## 口径（本模块 = 唯一真源）

::

    frame      = round(sec * num / den)      # 真实帧号，唯一带时间的量
    per_second = round(num / den)            # 29.97→30 / 23.976→24 / 59.94→60
    ss, ff     = frame // per_second, frame % per_second

``per_second`` 是**标签**格数，``frame`` 是**影片**帧数，两者混用就是旧实现错的地方。
这也解释了「非 drop-frame 时码比墙上时钟慢」：29.97 的标签每秒只有 30 格，
实际每秒 29.97002997 帧 ⇒ 标签每 1000 秒比墙上时钟慢约 10 秒。**这是 NDF 的定义，
不是 bug**；要让标签等于墙上时钟只能用 drop-frame（分号时码），按卡面决策本模块
不提供，留给单独一张卡。

前端只有一份镜像实现（``panel/static/app.js::fmtSmpte``），逐字符一致性由
``tests/test_timecode.py`` 用 node 加载真实 JS 源码做对照，任何一侧改了表或算法都会红。
"""

from __future__ import annotations

import math
from typing import Any

#: 有理帧率表。键 = fps 保留三位小数（库里的 ``numeric(…,4)`` 取出后是
#: ``Decimal('29.9700')``，``round(29.9700, 3) == 29.97``）。
#: 只收真实存在的 ``N/1.001`` 制式；整数帧率（24/25/30/50/60…）走通用分支。
RATIONAL_FPS: dict[float, tuple[int, int]] = {
    round(19.98, 3): (20000, 1001),
    round(23.976, 3): (24000, 1001),
    round(29.97, 3): (30000, 1001),
    round(59.94, 3): (60000, 1001),
}

#: fps 缺失 / 非正 / 非有限值时的兜底帧率（历史口径，别改：EDL 下游是达芬奇，
#: 一个资产没 fps 也不能把导出整条搞崩）。
DEFAULT_FPS = 25.0


def _round_half_up(value: float) -> int:
    """四舍五入（.5 向上）。

    不能用内建 ``round()``：它是银行家舍入（``round(2.5) == 2``），
    而前端 ``Math.floor(x + 0.5)`` 给 3 —— 直接用会让前后端在 .5 帧上算出两个答案。
    """
    return int(math.floor(value + 0.5))


def rational_fps(fps: Any) -> tuple[int, int]:
    """返回 ``(num, den)``：查表命中用分数，否则按整数帧率。"""
    try:
        value = float(fps)
    except (TypeError, ValueError):
        value = DEFAULT_FPS
    if not math.isfinite(value) or value <= 0:
        value = DEFAULT_FPS
    hit = RATIONAL_FPS.get(round(value, 3))
    if hit is not None:
        return hit
    return _round_half_up(value), 1


def frame_of(seconds: Any, fps: Any) -> int:
    """真实帧号：``round(sec * num / den)``；None / 负数一律归 0。"""
    num, den = rational_fps(fps)
    return max(0, _round_half_up(float(seconds or 0) * num / den))


def frames_per_label_second(fps: Any) -> int:
    """时码标签每秒的格数（29.97 → 30）。与 :func:`frame_of` 是两件事，别混用。"""
    num, den = rational_fps(fps)
    return _round_half_up(num / den)


def tc_of(seconds: Any, fps: Any) -> str:
    """非 drop-frame SMPTE 时码 ``HH:MM:SS:FF``（CMX3600 EDL / 监视器 HUD 共用）。"""
    total_frames = frame_of(seconds, fps)
    per_second = frames_per_label_second(fps)
    frames = total_frames % per_second
    total_seconds = total_frames // per_second
    hours, rem = divmod(total_seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}:{frames:02d}"


def seconds_of_tc(tc: str, fps: Any) -> float:
    """:func:`tc_of` 的逆运算，用于「时码换算回秒」往返校验（只认非 drop-frame）。"""
    parts = str(tc).strip().split(":")
    if len(parts) != 4:
        raise ValueError(f"不是 HH:MM:SS:FF 时码：{tc!r}")
    hours, minutes, secs, frames = (int(p) for p in parts)
    num, den = rational_fps(fps)
    per_second = frames_per_label_second(fps)
    total_frames = ((hours * 60 + minutes) * 60 + secs) * per_second + frames
    return total_frames * den / num
