#!/usr/bin/env python3
"""
vendor/reelbench — 从 reelbench-skills 移植的运动量算术 + 受控词表 + 运镜门。

这是本仓自研代码（Python 重写），算法与词表移植自
https://github.com/eternityspring/reelbench-skills（Apache-2.0）。
归属、移植清单与差异见 NOTICE；许可证见 LICENSE。
"""
from . import gates, motion, taxonomy  # noqa: F401

__all__ = ["gates", "motion", "taxonomy"]
__version__ = "1.0.0"
