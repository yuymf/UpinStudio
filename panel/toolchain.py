"""外部可执行文件解析 —— 探针与执行体的唯一真源（卡 t_615cc733）。

## 为什么要有这个模块

`local_import._probe_remote_import()` 原先探的是 `importlib.util.find_spec("yt_dlp")`
（**Python 包**），而真实执行体 `scripts/youtube_fetcher.py` 是 `subprocess` 调
**yt-dlp 二进制**。两者口径不一致会双向出错：

* 本机形态（实测）：宿主机装了 `~/.local/bin/yt-dlp`（2026.10.21），但 `.venv` 里没有
  `yt_dlp` 包 → 能力表报 `ingest=false`（假红灯），而采集链路其实是通的。
* 反向更危险：探针说 true、执行体找不到 → 用户点了「按博主收录」才发现跑不起来（假绿灯）。

所以解析规则只写一份：**谁要用 yt-dlp，谁就调 `resolve_ytdlp_bin()`** ——
能力探针（`panel/local_import.py::_probe_remote_import`）与执行体
（`scripts/youtube_fetcher.py`）共用它，任何一侧改规则都同时改到另一侧。

## 为什么不放进 local_import.py / paths.py

* `local_import` 是面板侧模块，import 链带进 `db`（psycopg）与 `supervisor`；
  `scripts/youtube_fetcher.py` 是被 `systemd-run` 单独拉起的脚本（`sys.path[0]=scripts/`），
  让它反向依赖面板的重量级模块，等于给采集腿加一条无谓的耦合。
* `paths.py` 的职责是「缩略图 / 关键帧落点的路径穿越防护」，塞进可执行文件解析会把
  两份互不相干的策略混在一处。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

#: 显式指定 yt-dlp 可执行文件的 env（优先级最高，两个方向都由它决定）。
YTDLP_BIN_ENV = "INSP_YTDLP_BIN"

#: 程序名（PATH 兜底时用）
YTDLP_PROGRAM = "yt-dlp"

def _home_ytdlp() -> str:
    """`~/.local/bin/yt-dlp`（按当前 HOME 现算，不缓存）。"""
    try:
        home = Path("~").expanduser()
    except (KeyError, RuntimeError):  # 极端环境（HOME 未设且 pwd 查不到）
        return ""
    return str(home / ".local" / "bin" / YTDLP_PROGRAM)


#: 历史默认落点 —— `scripts/youtube_fetcher.py` 早期硬编码的那条路径。
#:
#: 保留它作为 `$HOME` 之外的兜底：老部署可能以别的 HOME 起（systemd 单元可覆盖 HOME，
#: 容器里更是常见），只要这台机器上真的有这个文件，就不该因为 HOME 变了而突然
#: 「找不到 yt-dlp」—— 那正是这张卡要修的假红灯的另一副面孔。
#:
#: **兜底可以配置化，但不许变成空**：`scripts/youtube_fetcher.py` 里是
#: `resolve_ytdlp_bin() or LEGACY_YTDLP_BIN`，拿到的若是 `""`，报错会退化成一条
#: 莫名其妙的空命令（`No such file or directory: ''`），比假红灯更难查。
#: 优先级：显式 env（给 HOME 被 systemd 覆盖的部署留手）→ 当前 HOME 现算的
#: `~/.local/bin/yt-dlp`。后者保证「未配置时永远不是空串」，同时不写死任何人家目录
#: （仓卫生守卫 `tests/test_repo_hygiene.py` 禁止出现绝对家目录）。
LEGACY_YTDLP_BIN = (
    (os.environ.get("INSP_YTDLP_LEGACY_BIN") or "").strip() or _home_ytdlp()
)


def resolve_ytdlp_bin() -> str | None:
    """按「env → ~/.local/bin → 历史默认落点 → PATH」解析 yt-dlp 可执行文件。

    返回**字符串路径**，都没找到时返回 `None`。这里只做「解析」，不做「能不能跑」的
    判定 —— 那条判定属于调用方的 `--version` 探测（`_probe_remote_import`）：

    * 候选只按 `os.path.isfile()` 判存在，**不查 `X_OK` 权限位**。这样「文件在但被
      `chmod -x` / 二进制坏了」会如实返回该路径，由探测判成不可用，而不是静默滑到
      下一个候选、把「默认安装坏了」掩盖成「用别处那个也能跑」。真实故障要暴露。
    * 显式 env 一旦给了值就**只认它**，不回落到别的候选：运维指错了路径必须看得见。
    """
    explicit = (os.environ.get(YTDLP_BIN_ENV) or "").strip()
    if explicit:
        return explicit

    for candidate in (_home_ytdlp(), LEGACY_YTDLP_BIN):
        if candidate and os.path.isfile(candidate):
            return candidate

    return shutil.which(YTDLP_PROGRAM) or None
