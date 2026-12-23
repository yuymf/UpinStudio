# vendor/reelbench —— 移植说明

这个目录是**自研代码**，不是上游项目的依赖副本。算法与受控词表移植自
[reelbench-skills](https://github.com/eternityspring/reelbench-skills)
（Apache-2.0，commit `0d2743ade386195caeb6d156da2810cdf6e35a03`）。

- 完整归属、移植清单、刻意不移植的部分、与原版的差异 → 见 [NOTICE](NOTICE)
- 上游许可证逐字节副本 → [LICENSE](LICENSE)
- 模块：
  - `taxonomy.py` 受控词表（景别/类别/运镜/节奏/转场）+ 空话词表 + 校验函数
  - `motion.py` ffprobe 探测、ffmpeg 切点检测、逐帧差分曲线、区间中位数、分档
  - `gates.py` 运镜实测对账门、枚举校验、节奏曲线三条提示

## 一条铁律

**运动量、时长、切点一律由 ffmpeg/代码实测，模型只做语义判断。**
本目录里没有任何一行代码把数值判断交给模型；反过来，任何想「让模型估一下运动量」
的改动都应该被拒绝。

## 快速自检

```bash
.venv/bin/python -c "from vendor.reelbench import motion; print(motion.probe('/path/to.mp4'))"
```
