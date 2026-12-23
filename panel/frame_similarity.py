"""frame_similarity.py — 两张图「是不是同一场景」的廉价判据（卡 t_34e708f8）。

## 为什么要它

继承旧镜衍生数据时，规则是「时间重叠 ≥ 新镜时长的 60%」。实测（416 个本地资产 /
91,561 新镜）这条规则覆盖 99.66% 的镜头，但**时间重叠不等于画面相同**：
旧镜里如果藏着 detector 当时漏掉的切点（正是本轮 5 帧防抖要修的东西），
新镜就只是旧镜的一段，而旧标签描述的是旧镜**中点**那一帧。

抽 20 条重叠匹配做客观比对（灰度相关 + 直方图交集，对照组是错配配对）：

```
真配对 corr mean=0.535 median=0.623   错配对 corr mean=0.085 median=0.090
真配对 直方图交集 mean=0.729          错配对 0.362
```

即「整体站得住，但有 4/20 条两张图几乎无关（corr < 0.2）」。搬过去的标签对这类新镜
是错的，而**搬错的标签比空标签更害人**（语义搜索/人脸筛会给出错误结果）。
所以给重叠匹配加一道**画面闸**：新镜入点帧与旧镜关键帧的灰度相关 < `MIN_CORR`
就不搬，留空让管线重打。

## 判据为什么用「灰度相关」而不是感知哈希/SSIM

- 只做一次 64×64 缩放 + 相关，单帧 <1ms，拆镜时 12 万镜也就多几秒；
- 阈值取**保守**的 0.20：只拦「明显不是同一场景」（实测被拦的那几条 corr ≤ 0.07），
  运镜/轻微构图差（corr 0.4–0.6）一律放行 —— 宁可少拦，不要误拦把好标签丢掉；
- 依赖 cv2，Lite 镜像没有时返回 `None`（= 判不了），调用方按「放行但计入未核」处理，
  绝不因为缺依赖就把继承整体关掉。
"""
from __future__ import annotations

from pathlib import Path

#: 低于它就认为「两张图不是同一场景」（保守阈值，实测被拦样本 corr ≤ 0.07）
MIN_CORR = 0.20

#: 缩放尺寸：64×64 足够区分「同一场景的两次取帧」与「两个不同场景」
_SIZE = 64


def frame_correlation(path_a: str | Path | None, path_b: str | Path | None) -> float | None:
    """两张图的灰度相关系数（-1..1）。读不到图或缺 cv2 时返回 None（判不了）。"""
    if not path_a or not path_b:
        return None
    pa, pb = Path(path_a), Path(path_b)
    if not pa.is_file() or not pb.is_file():
        return None
    try:
        import cv2  # 延迟导入：Lite 镜像没有 cv2，不许因此让整个模块 import 失败
        import numpy as np
    except Exception:      # noqa: BLE001 - 缺依赖就是「判不了」
        return None
    try:
        ia = cv2.imread(str(pa), cv2.IMREAD_GRAYSCALE)
        ib = cv2.imread(str(pb), cv2.IMREAD_GRAYSCALE)
    except Exception:      # noqa: BLE001
        return None
    if ia is None or ib is None:
        return None
    ia = cv2.resize(ia, (_SIZE, _SIZE), interpolation=cv2.INTER_AREA).astype("float32")
    ib = cv2.resize(ib, (_SIZE, _SIZE), interpolation=cv2.INTER_AREA).astype("float32")
    if float(ia.std()) < 1e-6 or float(ib.std()) < 1e-6:
        # 纯色帧（黑场/白场）相关系数没有意义：两张纯色图之间不该判「不同场景」
        return None
    corr = float(np.corrcoef(ia.ravel(), ib.ravel())[0, 1])
    return corr if corr == corr else None      # NaN 保护


def looks_same_scene(path_a, path_b, min_corr: float = MIN_CORR) -> bool | None:
    """True=同场景可继承；False=明显不同（别搬）；None=判不了（调用方放行并计数）。"""
    corr = frame_correlation(path_a, path_b)
    if corr is None:
        return None
    return corr >= min_corr
