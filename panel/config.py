"""面板配置：版本号、数据库连接串、数据根。

凭据只从环境变量或仓库根的 `.env`（chmod 600）读取，**永不打印、永不进日志、永不进前端**。
本模块的 `database_url()` 只在返回时使用，调用方不得把结果写进日志或异常信息。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from pathlib import Path

from . import env_names

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env"

#: 面板对外版本号（`/health` 暴露，用于 Homepage 站点监控确认部署版本）
VERSION = "0.4.0"

#: 产品显示名（唯一来源）。用户看得见的字一律用它；机器标识（目录 `inspiration-hub`、
#: 包名 `panel`、静态资源名 `hub-avatar-*`）一律不动 —— 但 env 前缀已硬切到唯一前缀
#: `INSP_`（卡 t_84163a33），旧名由 `panel/env_names.py` 一份表负责识别与告警。
#: 模板里写字面量、`tests/test_subroute_urls_t_e25f0454.py` 从这里读期望值 ——
#: 两边一旦漂移，那条守卫就会红，不会再出现「改了 UI、测试还在断言旧名」的漏改。
#: 与 `README.md` 的 H1、`CHANGELOG.md` 最新段落的一致由
#: `tests/test_repo_version_contract.py` 守着（版本契约）。
PRODUCT_NAME = "UpinStudio"

# --------------------------------------------------------------------------- #
# 启动守卫：旧 env 名必须大声失败，不许静默失效（卡 t_84163a33）
#
# 背景：旧前缀与宿主侧 `INSP_IN_*` 已硬切到唯一前缀 `INSP_`（映射表只有一份，
# 在 `panel/env_names.py`）。硬切的意思是「旧名不再被任何读取路径识别」，所以最坏的
# 失效形态不是崩溃，而是**安静**：运维在 `.env` 里改了旧前缀的口令变量，服务照常起、
# 口令没生效，没人知道。
#
# 因此这里只做三件事，不做兼容读：
#   1. import 时就把检测到的旧名以 ERROR 打到日志（journald / worker 日志都看得见）；
#   2. 把结果挂成 `config.LEGACY_ENV`，`/health` 原样暴露并把 status 降成 `degraded`；
#   3. 顺带扫仓库根 `.env` —— **没有任何代码把 `.env` 灌进 `os.environ`**
#      （`parse_env_file` 只被 `database_url()` 用来取 DATABASE_URL/PG*），所以在
#      `.env` 里写 `INSP_*` 除了 DSN 那几项本来就无效。旧名出现在 `.env` 里更要报，
#      因为那说明有人以为它有效。
#
# 报告体**绝不含值**：旧名里可能有口令。
# 本模块不出现旧前缀的字面量 —— 那个常量只在 `panel/env_names.py` 存在一处。
# --------------------------------------------------------------------------- #


def legacy_env_scan(
    environ: dict[str, str] | None = None, env_file: Path | None = None
) -> list[dict[str, str]]:
    """返回当前仍在生效的旧 env 名：`[{"name", "new_name", "source"}]`。

    `source` 是 `"environ"` 或 `".env"`，便于运维知道去哪儿删。
    参数只为测试可注入；生产调用不传即可。
    """
    env = os.environ if environ is None else environ
    path = ENV_FILE if env_file is None else env_file

    found: dict[str, dict[str, str]] = {}
    for entry in env_names.legacy_env_report(env):
        found[entry["name"]] = {**entry, "source": "environ"}
    if path.is_file():
        for entry in env_names.legacy_env_report(parse_env_file(path)):
            # 同名以 environ 为准（真正生效的那一份）
            found.setdefault(entry["name"], {**entry, "source": path.name})
    return sorted(found.values(), key=lambda item: item["name"])


#: import 时算一次。进程活着期间 env 不会自己变，重复扫描没有意义。
#: ⚠️ 真正的赋值与报错在**本模块末尾** —— `legacy_env_scan()` 要用 `parse_env_file()`，
#: 而它定义在下面，在这里调用会 NameError。

# --------------------------------------------------------------------------- #
# 路径外置（自托管：别人把素材台装到自己的盘上）
#
# 分三层，每层都能单独用 env 覆盖：
#   1. 挂载点  DATA_MOUNT   —— 数据盘根（原片、mediago、vault 都在它下面）
#   2. 数据树  DATA_ROOT    —— 素材台自有子树（关键帧/缩略图/字幕/指纹/缓存）
#   3. 具体目录 KEYFRAME_ROOT 等 —— 需要单独挪某个目录时才用
#
# **缺省值必须等于历史硬编码值**：不设任何 env 时，所有路径与改造前逐字节一致
# （`tests/test_path_externalization_t_68d7d124.py` 有断言钉住这一条）。
# 反过来说，只要设了 `INSP_DATA_ROOT=/tmp/fake`，整棵素材树就跟着走，
# 不需要再逐个设 KEYFRAME/THUMB/... —— 这是「装走」的最小配置面。
# --------------------------------------------------------------------------- #

def image_flavor(environ: dict[str, str] | None = None) -> str:
    """镜像形态：`lite` / `full`。其它值（含空、旧名）一律回落 `full`。

    为什么是函数而不是只留模块级常量：Lite/Full 能力矩阵（embedding 默认开关、
    `/api/capabilities.edition`）必须在**调用时**读到当前 env —— 测试会在 import
    之后改 `os.environ`，import 时钉死就会让「Lite 默认关」那组断言变成假绿。
    旧前缀拼 IMAGE_FLAVOR 故意不认：硬切后读它 = 静默回落，正是本卡要灭的。
    """
    env = os.environ if environ is None else environ
    raw = (env.get("INSP_IMAGE_FLAVOR") or "").strip().lower()
    if raw in {"lite", "full"}:
        return raw
    return "full"


#: 数据盘挂载点
DATA_MOUNT = Path(os.environ.get("INSP_DATA_MOUNT", "/mnt/data"))

#: 素材台自有数据树（默认 `/mnt/data/upinstudio`）。
#:
#: 升级兼容：旧版本把数据放在 `/mnt/data/inspiration`。未显式设 `INSP_DATA_ROOT`
#: 时按「新目录优先、只有旧目录存在则沿用旧目录」选，老实例升级后不会突然指空。
_DATA_ROOT_NEW = DATA_MOUNT / "upinstudio"
_DATA_ROOT_OLD = DATA_MOUNT / "inspiration"
_DEFAULT_DATA_ROOT = (
    _DATA_ROOT_NEW
    if _DATA_ROOT_NEW.exists() or not _DATA_ROOT_OLD.exists()
    else _DATA_ROOT_OLD
)
DATA_ROOT = Path(os.environ.get("INSP_DATA_ROOT", str(_DEFAULT_DATA_ROOT)))

#: 旧 / 新数据根的**显式**取值，供迁移脚本 `scripts/migrate_data_root.py` 用。
#: 别拿 `DATA_ROOT` 代替 `DATA_ROOT_NEW`：`DATA_ROOT` 是「自动判定后的生效根」，
#: 在尚未迁移的机器上它等于**旧**根，拿它当迁移目标会得到 old == new（脚本直接空转）。
#: 卡 t_a06fd5b0：`/mnt/data` 字面量只许出现在本文件，所以迁移脚本必须从这里取。
DATA_ROOT_OLD = _DATA_ROOT_OLD
DATA_ROOT_NEW = _DATA_ROOT_NEW

#: 可选：Obsidian/笔记根（Lite 不用，仅 Full 的可选外挂路径）
VAULT_ROOT = Path(os.environ.get("INSP_VAULT_ROOT", str(DATA_ROOT / "vault")))

#: MediaGo 下载器工作目录（`data/config.json` 的 apiKey + `downloads/`）
MEDIAGO_ROOT = Path(os.environ.get("INSP_MEDIAGO_ROOT", str(DATA_MOUNT / "mediago")))

#: 关键帧根（原生长边 jpg，单镜大图 / 给 agent 仿色）
KEYFRAME_ROOT = Path(
    os.environ.get("INSP_KEYFRAME_ROOT", str(DATA_ROOT / "keyframes"))
)

#: 缩略图根（长边 160，网格用）
THUMB_ROOT = Path(os.environ.get("INSP_THUMB_ROOT", str(DATA_ROOT / "thumbs")))

#: 原片落点（ingest 归档目标）
RAW_ROOT = Path(os.environ.get("INSP_RAW_ROOT", str(DATA_ROOT / "raw")))

#: 字幕（whisper 产出 .srt）
SUBTITLE_ROOT = Path(
    os.environ.get("INSP_SUBTITLE_DIR", str(DATA_ROOT / "subtitles"))
)

#: 节奏指纹（rhythm_fingerprint 产出 json）
FINGERPRINT_ROOT = Path(
    os.environ.get("INSP_FINGERPRINT_ROOT", str(DATA_ROOT / "fingerprints"))
)

#: 音频试听缓存（audio_service / audio_preview 共用一块盘）
AUDIO_CACHE_ROOT = Path(
    os.environ.get("INSP_AUDIO_CACHE", str(DATA_ROOT / "audio_cache"))
)

#: 网站设计逆向截图落点
DESIGN_SNAPSHOT_ROOT = Path(
    os.environ.get("INSP_DESIGN_SNAPSHOTS", str(DATA_ROOT / "design_snapshots"))
)

#: 本地导入上传落点（P1 导入 API 用；本卡只登记不消费）
INCOMING_DIR = Path(
    os.environ.get("INSP_INCOMING_DIR", str(DATA_MOUNT / "incoming"))
)

#: YouTube cookies 落点（`INSP_YOUTUBE_COOKIES` / `INSP_YT_COOKIES`
#: 仍是更高优先级的运行期覆盖，见 `panel/importer.py::youtube_cookies_path`）
YOUTUBE_COOKIES_DEFAULT = Path(
    os.environ.get(
        "INSP_YOUTUBE_COOKIES_DEFAULT",
        str(DATA_ROOT / "secrets" / "youtube-cookies.txt"),
    )
)

#: MediaGo 的 API key 配置文件
MEDIAGO_CONFIG = Path(
    os.environ.get("INSP_MEDIAGO_CONFIG", str(MEDIAGO_ROOT / "data" / "config.json"))
)

#: MediaGo HTTP API 根（**宿主级下载器**，容器里 127.0.0.1 指向容器自己）
#:
#: 默认值与历史硬编码逐字节一致（裸机零回归）；容器部署必须显式指到宿主，
#: 例如 `INSP_MEDIAGO_BASE=http://host.docker.internal:8899`。
#: 为什么它必须可配：其它宿主依赖（AList / 酷狗 / 网易云 / embedding 端点）全都
#: 读 env 带默认值，只有这一处写死 127.0.0.1 —— 于是 Docker 版里 B站/YouTube
#: 收录 100% 连不上自己的下载器（卡 t_63a80d03）。
MEDIAGO_BASE = os.environ.get(
    "INSP_MEDIAGO_BASE", "http://127.0.0.1:8899"
).rstrip("/")

#: MediaGo 下载落点（batch_ingest 扫描 + 去重）
MEDIAGO_DOWNLOADS = Path(
    os.environ.get("INSP_MEDIAGO_DOWNLOADS", str(MEDIAGO_ROOT / "downloads"))
)

#: BBDown 登录态文件（enumerate_up 抓 UP 主投稿用）
MEDIAGO_BBDOWN_COOKIE = Path(
    os.environ.get("INSP_BBDOWN_COOKIE", str(MEDIAGO_ROOT / "BBDown.data"))
)

#: UP 主对标报告落点（可选输出目录）
VAULT_REPORT_DIR = Path(
    os.environ.get(
        "INSP_VAULT_REPORTS", str(DATA_ROOT / "reports" / "benchmark")
    )
)

#: 连接超时（秒）。面板是浏览用途，宁可快速失败也不挂住请求。
CONNECT_TIMEOUT = int(os.environ.get("INSP_PANEL_DB_TIMEOUT", "5"))

# --------------------------------------------------------------------------- #
# 存储分层（冷层 = 夸克网盘，经 AList WebDAV）
#
# 为什么走 AList 而不是各网盘 SDK：AList 是自托管的统一网关，默认取本机回环
# （http://127.0.0.1:5244，用 INSP_ALIST_DAV 指向你自己的实例），
# WebDAV 端点支持断点续传、Range 读与 size 校验，凭据也只存在 rclone.conf 一处，
# 面板代码里不出现任何网盘 token。
# --------------------------------------------------------------------------- #

#: rclone remote 名（未配置时为空，需用户自己设 `INSP_ALIST_REMOTE`）
ALIST_REMOTE = os.environ.get("INSP_ALIST_REMOTE", "")

#: AList WebDAV 根（仅用于生成对外的 /dav 直链；播放本身走面板代理）
ALIST_DAV_BASE = os.environ.get(
    "INSP_ALIST_DAV", "http://127.0.0.1:5244/dav"
)

#: AList 逻辑路径里的挂载点（未配置时为空，需用户自己设 `INSP_ALIST_MOUNT`）
ALIST_MOUNT = os.environ.get("INSP_ALIST_MOUNT", "")


def _alist_dav_credentials() -> tuple[str, str]:
    """AList WebDAV 的 basic auth 凭据。

    优先读环境变量；否则从 `~/.config/rclone/rclone.conf` 的 `ALIST_REMOTE` 段解析
    （`user = ...` / `pass = ...`）。凭据只在这一处落地，**面板代码与响应体里永不出现明文**。
    """
    user = os.environ.get("INSP_ALIST_DAV_USER", "").strip()
    pwd = os.environ.get("INSP_ALIST_DAV_PASS", "").strip()
    if user and pwd:
        return user, pwd
    conf = Path(os.environ.get("RCLONE_CONFIG", Path.home() / ".config/rclone/rclone.conf"))
    try:
        text = conf.read_text(encoding="utf-8")
    except OSError:
        return user, pwd
    section: dict[str, str] = {}
    in_section = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            in_section = s[1:-1].strip() == ALIST_REMOTE
            continue
        if not in_section or "=" not in s or s.startswith("#"):
            continue
        k, v = s.split("=", 1)
        section[k.strip()] = v.strip()
    user = user or section.get("user", "")
    pwd = pwd or section.get("pass", "")
    # rclone.conf 里的 `pass` 是 rclone 自己的「混淆」编码（不是明文，也不是 base64），
    # 直接拿去当 basic auth 口令必然 401。交给 rclone 自己解，失败就退回原值。
    if pwd and not os.environ.get("INSP_ALIST_DAV_PASS"):
        try:
            out = subprocess.run(
                ["rclone", "reveal", pwd], capture_output=True, text=True, timeout=10
            )
            if out.returncode == 0 and out.stdout.strip():
                pwd = out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return user, pwd


#: AList WebDAV 的 basic auth 凭据缓存（**惰性求值**：导入 config 不应有副作用）
_ALIST_CREDS: tuple[str, str] | None = None


def alist_dav_credentials() -> tuple[str, str]:
    """返回 `(user, pass)`，首次调用才读 rclone.conf / 跑 `rclone reveal`。

    为什么惰性：`scripts/` 下 30 多个跑批脚本现在都 `from panel import config` 取路径，
    导入即解析凭据会让每个进程启动多一次子进程（还可能卡在 rclone 上）。惰性后
    `import panel.config` 纯读 os.environ，零 I/O、零子进程。
    """
    global _ALIST_CREDS
    if _ALIST_CREDS is None:
        _ALIST_CREDS = _alist_dav_credentials()
    return _ALIST_CREDS


def __getattr__(name: str) -> str:
    """PEP 562：`config.ALIST_DAV_USER` / `config.ALIST_DAV_PASS` 保持原访问方式。

    `monkeypatch.setattr(config, "ALIST_DAV_USER", ...)` 仍然生效（实例属性优先于
    `__getattr__`），既有测试不受影响。
    """
    if name == "ALIST_DAV_USER":
        return alist_dav_credentials()[0]
    if name == "ALIST_DAV_PASS":
        return alist_dav_credentials()[1]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

#: 冷存根目录（相对 rclone remote，不含挂载点）。**只允许在这个子树里写/删**。
REMOTE_VIDEO_ROOT = os.environ.get("INSP_REMOTE_VIDEO_ROOT", "素材/视频")

#: 远端原片的本地缓存（remote 资产按需落地：ffmpeg / whisper / 拆镜要逐帧读）
REMOTE_CACHE_ROOT = Path(
    os.environ.get("INSP_REMOTE_CACHE", str(DATA_ROOT / "remote_cache"))
)

#: 缓存上限（字节，默认 20 GiB）。超限按最久未访问淘汰——冷层资产不该把本地盘吃满。
REMOTE_CACHE_MAX_BYTES = int(
    os.environ.get("INSP_REMOTE_CACHE_MAX_BYTES", str(20 * 1024**3))
)

#: 上传后抽样校验的字节数（前 1MB sha256 + 全量 size）
REMOTE_VERIFY_SAMPLE_BYTES = int(
    os.environ.get("INSP_REMOTE_VERIFY_SAMPLE_BYTES", str(1024 * 1024))
)

#: 本地原片允许被 prune 的根目录白名单。**不在白名单内的文件永不删除**。
PRUNE_ALLOWED_ROOTS = tuple(
    Path(p)
    for p in os.environ.get(
        "INSP_PRUNE_ROOTS", f"{RAW_ROOT},{MEDIAGO_DOWNLOADS}"
    ).split(",")
    if p.strip()
)


def parse_env_file(path: Path) -> dict[str, str]:
    """极简 dotenv 解析：`KEY=VALUE`，支持 `export ` 前缀与成对引号。不展开变量。"""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def runtime_python() -> str:
    """跑子进程用的解释器路径（面板 kick worker / 起打标进程都走这里）。

    裸机部署：`<repo>/.venv/bin/python`（历史行为，逐字节一致）。
    容器部署：镜像里**没有** `.venv`（依赖装在 /usr/local），写死的 venv 路径会让
    面板 kick 出的作业直接 FileNotFoundError —— 于是 Docker 版的「B站 mid 收录」
    「开始打标」两个按钮必然失败（卡 t_63a80d03）。所以这里退回到当前解释器。

    覆盖入口：`INSP_PYTHON=/path/to/python`（想把 worker 钉到另一个
    带重依赖的解释器时用，例如 embed venv）。
    """
    explicit = os.environ.get("INSP_PYTHON", "").strip()
    if explicit:
        return explicit
    venv_python = REPO_ROOT / ".venv" / "bin" / "python"
    if venv_python.exists():
        return str(venv_python)
    return sys.executable


def database_url() -> str:
    """返回 libpq 连接串。优先环境变量，其次 `.env`，最后按 PG* 分项拼装。

    失败时抛 RuntimeError，**消息里不含任何凭据片段**。
    """
    url = os.environ.get("DATABASE_URL")
    if url:
        return url

    env = parse_env_file(ENV_FILE)
    url = env.get("DATABASE_URL")
    if url:
        return url

    merged = {**env, **{k: v for k, v in os.environ.items() if k.startswith("PG")}}
    host = merged.get("PGHOST")
    database = merged.get("PGDATABASE")
    user = merged.get("PGUSER")
    pg_secret = merged.get("PGPASSWORD")
    port = merged.get("PGPORT", "5432")
    if host and database and user and pg_secret:
        return f"postgresql://{user}:{pg_secret}@{host}:{port}/{database}"
    raise RuntimeError(
        "no database configuration: set DATABASE_URL or PGHOST/PGDATABASE/PGUSER/PGPASSWORD "
        f"(looked for {ENV_FILE.name} in repo root)"
    )


# --------------------------------------------------------------------------- #
# 向量化（embedding）—— 卡 t_10a51f8f
#
# 为什么这些值是模块级常量而不是「运行时读一遍 env」：
#   * 面板/worker 是两个进程，两边必须看到**同一份**默认值；
#   * 测试要能 monkeypatch（`config.EMBEDDING_PROVIDER = "openai"`）；
#   * 所有缺省值都必须能在**不设任何 env** 时工作（自托管开箱即用）。
#
# `EMBEDDING_PYTHON` 是本机 GPU 那条路的**解释器**：panel 跑在 `.venv`（无 torch），
# 真正算向量的是带 torch 的那个 venv。不写死路径，缺省自动探测 `var/venvs/embed`。
# --------------------------------------------------------------------------- #

#: 默认 provider：`local` / `openai` / `ollama`
EMBEDDING_PROVIDER = os.environ.get("INSP_EMBEDDING_PROVIDER", "local")

#: 本机 GPU 模型（768 维）。选型对比见 var/evidence/t_10a51f8f/model_selection.md
#:
#: 默认选 **Chinese-CLIP ViT-L/14**（中文原生）：200 镜 × 6 条中文查询的对比里，它与
#: SigLIP2 在统计噪声内接近（tag-recall@10 0.367 vs 0.333），但「宏大广角」这类中文
#: 语义查询明显更好（目视 6/10 vs 2/10），且更快（57.7ms vs 73.9ms/张）。
#: 备选 `google/siglip2-base-patch16-224` 在人脸/特写类略优，换模型只改这一个 env，
#: 两套向量按主键 `(shot_id, kind, model)` 并存可 A/B。
EMBEDDING_LOCAL_MODEL = os.environ.get(
    "INSP_EMBEDDING_LOCAL_MODEL", "OFA-Sys/chinese-clip-vit-large-patch14")

#: `auto` / `cuda:0` / `cuda:1` / `cpu`
EMBEDDING_LOCAL_DEVICE = os.environ.get("INSP_EMBEDDING_LOCAL_DEVICE", "auto")

#: 单批张数。实测（Chinese-CLIP ViT-L/14, A6000, 224px）：batch=8 激活占 4.4GB、
#: batch=16 占 8.3GB（权重固定 1.9GB）。默认 8：吞吐只差约 10%，显存峰值少一半。
EMBEDDING_LOCAL_BATCH = int(os.environ.get("INSP_EMBEDDING_LOCAL_BATCH", "8"))

#: 加载前要求的空闲显存（MB）。低于它就退避，绝不 OOM 把别人的 GPU 作业弄挂。
#: 7000 = 权重 1938 + batch=8 激活 4392 + 余量（实测见 evidence/vram_batch.log）。
EMBEDDING_LOCAL_MIN_FREE_MB = int(
    os.environ.get("INSP_EMBEDDING_LOCAL_MIN_FREE_MB", "7000"))

#: 真正跑 local provider 的解释器（带 torch/transformers）。缺省探测 var/venvs/embed。
EMBEDDING_PYTHON = os.environ.get("INSP_EMBEDDING_PYTHON") or str(
    REPO_ROOT / "var" / "venvs" / "embed" / "bin" / "python")

#: 常驻 query 编码进程的空闲退出秒数（卡 t_203d84b1 #5）。0 = 常驻不退出。
#: 为什么要有它：面板进程没有 torch，query 编码只能靠子进程；一次性子进程实测
#: 8.0s/次（每次重新 import torch + 加载 1.9GB 模型）。常驻进程把加载摊销成一次，
#: 但**常驻不放显存**等于长期占着 tagger / ComfyUI 要用的卡 —— 空闲 1 小时自动退出
#: （实测该进程占 ~2.5GB；本机 A6000 46GB 上跑着 tagger 23GB + ComfyUI 10GB 仍有余量，
#: 所以宁可长一点，让一次工作会话里的搜索都走热路径）。
EMBEDDING_QUERY_IDLE_SEC = float(os.environ.get("INSP_EMBEDDING_QUERY_IDLE_SEC", "3600"))

#: query 向量缓存 TTL（秒）。翻页 / 重复搜索带同一个 q，命中即 0ms。0 = 不缓存。
EMBEDDING_QUERY_CACHE_TTL = float(os.environ.get("INSP_EMBEDDING_QUERY_CACHE_TTL", "600"))

#: 等一条 query 编码结果的超时（首条含模型加载，给足；超时即回退一次性子进程）。
EMBEDDING_QUERY_TIMEOUT = float(os.environ.get("INSP_EMBEDDING_QUERY_TIMEOUT", "120"))

#: query 编码加载前要求的空闲显存（MB）。**与 `EMBEDDING_LOCAL_MIN_FREE_MB=7000` 分开**：
#: 那条线算的是 batch=8 图像编码（激活 4392MB），而单条文本编码只需要权重 1938 + 少量激活。
#: 用 7000 卡 query 编码会让「语义检索」在显存稍紧时整条降级成关键词 —— 而实际它只需要 ~2.5GB。
EMBEDDING_QUERY_MIN_FREE_MB = int(
    os.environ.get("INSP_EMBEDDING_QUERY_MIN_FREE_MB", "3000"))

#: OpenAI 兼容端点（LM Studio 缺省 1234 / vLLM 常见 8000）
EMBEDDING_OPENAI_BASE_URL = os.environ.get(
    "INSP_EMBEDDING_OPENAI_BASE_URL", "http://127.0.0.1:1234/v1")
#: 密钥只从 env 读，**永不进日志/响应体**（/api/capabilities 里只报 has_key 布尔）
EMBEDDING_OPENAI_KEY = os.environ.get("INSP_EMBEDDING_OPENAI_KEY", "")
EMBEDDING_OPENAI_MODEL = os.environ.get(
    "INSP_EMBEDDING_OPENAI_MODEL", "text-embedding-nomic-embed-text-v1.5")
EMBEDDING_OPENAI_DIMS = int(os.environ.get("INSP_EMBEDDING_OPENAI_DIMS", "768"))
#: 端点是否支持多模态 embedding（收 image_url 输入）。默认 False —— 猜错会得到
#: 「维度看着对、语义全错」的向量，宁可如实报「不能以图搜镜」。
EMBEDDING_OPENAI_MULTIMODAL = (
    os.environ.get("INSP_EMBEDDING_OPENAI_MULTIMODAL", "").strip().lower()
    in {"1", "true", "yes", "on"})
#: 是否在请求里带 `dimensions`（官方 OpenAI 支持；多数兼容实现不认，默认不带）
EMBEDDING_OPENAI_SEND_DIMENSIONS = (
    os.environ.get("INSP_EMBEDDING_OPENAI_SEND_DIMENSIONS", "").strip().lower()
    in {"1", "true", "yes", "on"})

EMBEDDING_OLLAMA_BASE_URL = os.environ.get(
    "INSP_EMBEDDING_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
EMBEDDING_OLLAMA_MODEL = os.environ.get(
    "INSP_EMBEDDING_OLLAMA_MODEL", "nomic-embed-text")

#: 远程 provider 的 HTTP 超时（秒）
EMBEDDING_HTTP_TIMEOUT = float(os.environ.get("INSP_EMBEDDING_TIMEOUT", "60"))

#: worker 心跳（面板读它算「活着但没干活」）
EMBEDDING_HEARTBEAT_PATH = Path(os.environ.get(
    "INSP_EMBEDDING_HEARTBEAT", str(REPO_ROOT / "var" / "embedding_heartbeat.json")))

#: worker 单例锁（与打标锁分开：两个作业可以并存，但同类作业不许双跑）
EMBEDDING_LOCK_PATH = Path(os.environ.get(
    "INSP_EMBEDDING_LOCK", str(REPO_ROOT / "var" / "embedding.lock")))

# --------------------------------------------------------------------------- 拆镜口径
# 卡 t_d984248b：防抖帧数 / 关键帧锚点 / 碎镜下限三处口径都必须可配（env + CLI），
# 不许硬编码 —— 单测要能覆盖默认值与显式传参，回退也要一条命令能切回历史口径。
#
# 历史口径（本卡之前）：
#   * min_scene_len 没传给 PySceneDetect ⇒ 吃它默认 15 帧（0.5s@30fps），快切被吞；
#   * 关键帧取镜头中点。
# 新口径默认：5 帧 / 入点 / 0.2s 碎镜下限。
#: PySceneDetect detect-adaptive 的 min_scene_len 缺省值（帧）
SCENE_MIN_SCENE_LEN_DEFAULT = 5
#: 关键帧锚点缺省值：'in' = 镜头入点；'mid' = 中点（历史口径）
KEYFRAME_ANCHOR_DEFAULT = "in"
#: 合法锚点集合
KEYFRAME_ANCHORS = ("in", "mid")
#: 碎镜下限缺省值（秒）：短于它的镜头并入相邻镜；0 = 不合并（历史口径）
MIN_SHOT_SEC_DEFAULT = 0.2


def validate_min_scene_len(value) -> int:
    """校验 min_scene_len（帧）。必须 >= 1 —— 0/负数在 PySceneDetect 里没有语义。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"min_scene_len 必须是整数帧数，收到 {value!r}") from None
    if n < 1:
        raise ValueError(f"min_scene_len 必须 >= 1 帧，收到 {n}")
    return n


def validate_keyframe_anchor(value) -> str:
    """校验关键帧锚点。只认 KEYFRAME_ANCHORS，其余一律报错（不静默回退）。"""
    anchor = str(value or "").strip().lower()
    if anchor not in KEYFRAME_ANCHORS:
        raise ValueError(
            f"keyframe_anchor 只接受 {'/'.join(KEYFRAME_ANCHORS)}，收到 {value!r}")
    return anchor


def validate_min_shot_sec(value) -> float:
    """校验碎镜下限（秒）。0 = 关闭合并；负数无意义。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"min_shot_sec 必须是秒数，收到 {value!r}") from None
    if v < 0:
        raise ValueError(f"min_shot_sec 不能为负，收到 {v}")
    return v


def scene_min_scene_len() -> int:
    """生效的 min_scene_len（帧）：env `INSP_SCENE_MIN_LEN` → 缺省 5。

    每次调用现读 env（不是 import 时快照）：长跑 worker 与测试覆盖都要能立刻生效。
    """
    raw = (os.environ.get("INSP_SCENE_MIN_LEN") or "").strip()
    return validate_min_scene_len(raw) if raw else SCENE_MIN_SCENE_LEN_DEFAULT


def keyframe_anchor() -> str:
    """生效的关键帧锚点：env `INSP_KEYFRAME_ANCHOR`（in|mid）→ 缺省 in。"""
    raw = (os.environ.get("INSP_KEYFRAME_ANCHOR") or "").strip()
    return validate_keyframe_anchor(raw) if raw else KEYFRAME_ANCHOR_DEFAULT


def min_shot_sec() -> float:
    """生效的碎镜下限（秒）：env `INSP_MIN_SHOT_SEC` → 缺省 0.2；0 = 不合并。"""
    raw = (os.environ.get("INSP_MIN_SHOT_SEC") or "").strip()
    return validate_min_shot_sec(raw) if raw else MIN_SHOT_SEC_DEFAULT


# --------------------------------------------------------------------------- 拆镜检测器
# 卡 t_91dd2e21：`detect-adaptive` 在**照片轮播 / 渐变转场**类素材上严重失效 ——
# asset 2106（274s 照片轮播）只切出 6 段、最长 187s，肉眼是 90+ 张照片。
# 加 TransNetV2 分支（自己的 onnxruntime 推理，绕开 PySceneDetect 0.7.2 自带的
# `TransNetV2Detector`：它喂 uint8 给要 float 的模型，直接 InvalidArgument）。
#
# **默认仍是 adaptive**。这个开关只用于「单条资产重试 / 样本对照」，
# 存量重拆是另一个决策 —— 不许因为加了分支就悄悄换掉生产口径。
SCENE_DETECTOR_ADAPTIVE = "adaptive"
SCENE_DETECTOR_TRANSNET = "transnet"
#: 卡 t_47b42a37：同一个 ONNX 还有第二个输出 `535`（many_hot = 渐变转场），
#: `transnet` 只读了 `534`（one_hot = 硬切）。`transnet_grad` = 双 head 并集：
#: 534 的单帧尖峰 → 硬切；535 的**连续高值段** → 渐变转场（记录区间起止 = 转场宽度）。
#: 单独一个 detector 名（不改 `transnet` 的语义）：存量 92 段 transnet 结果、缓存键、
#: `shots.detector` 都不受影响，双 head 是显式 opt-in。
SCENE_DETECTOR_TRANSNET_GRAD = "transnet_grad"
#: 卡 t_47b42a37 通道 C：CLIP 语义嵌入。「同构图只调色/换主体」这一类像素差本来就小，
#: 任何帧差/突变模型都测不到，只有语义空间分得开（实测 1-cos 边界/内部 32.6×）。
#: 它是**独立通道**（不强依赖 534），可以单独出切点，也可以和 transnet_grad 做 ensemble。
SCENE_DETECTOR_CLIP = "clip"
#: 卡 t_31860d38 通道 D：OmniShotCut（Shot-Query Transformer）。它同时给硬切、渐变/擦除/
#: 推移类转场**和转场类型标签**，是六档里唯一带 `labels` 能力的一条腿。
#: 依赖重（torch + torchvision + CUDA），必须跑在隔离 venv 里，见 `omni_python()`。
SCENE_DETECTOR_OMNI = "omni"
#: 卡 t_31860d38：ensemble 不是「并集」，是**投票**（父卡定的取舍）：
#: transnet_grad 的边界优先；CLIP 的边界只有在「离最近基边界 > 2×采样间隔」
#: 且「该片不属于静态循环类」时才采纳。详见 `scripts/scene_worker.py::ensemble_merge_cuts`。
SCENE_DETECTOR_ENSEMBLE = "ensemble"
#: 合法检测器集合（多一个就多一条判定分支）
SCENE_DETECTORS = (SCENE_DETECTOR_ADAPTIVE, SCENE_DETECTOR_TRANSNET,
                   SCENE_DETECTOR_TRANSNET_GRAD, SCENE_DETECTOR_CLIP,
                   SCENE_DETECTOR_OMNI, SCENE_DETECTOR_ENSEMBLE)
SCENE_DETECTOR_DEFAULT = SCENE_DETECTOR_ADAPTIVE

#: TransNetV2 ONNX 权重位置。**模型不进 git**（31 MB 二进制），走数据盘绝对路径。
TRANSNET_MODEL_DEFAULT = "/mnt/data/models/transnetv2/transnetv2.onnx"
#: 切点阈值，**logit 域**（不是 sigmoid 后的概率）。
#:
#: 官方代码 threshold=0.5 是对 `sigmoid(logits)` 说的；这个量化版把 logit 动态范围
#: 压扁了（背景 ≈ 0.0001、切点 ≈ 0.952），sigmoid 之后背景 ≈ 0.5000、切点 ≈ 0.7272，
#: 用 0.5 等于整片都算切点。实测 asset 2106 的 logit 分位 p50=0.0001 / p90=0.019 /
#: p99=0.952 ⇒ 0.2 正好卡在噪声与切点之间。
TRANSNET_LOGIT_THRESHOLD_DEFAULT = 0.2


def validate_scene_detector(value) -> str:
    """校验检测器名。只认 SCENE_DETECTORS，其余一律报错（不静默回退到 adaptive）。"""
    name = str(value or "").strip().lower()
    if name not in SCENE_DETECTORS:
        raise ValueError(
            f"scene_detector 只接受 {'/'.join(SCENE_DETECTORS)}，收到 {value!r}")
    return name


def scene_detector() -> str:
    """**env 层**的检测器：`INSP_SCENE_DETECTOR` → 缺省 adaptive（存量口径不变）。

    注意：这不是「生效档位」。真正的运行时真源是 `panel/detectors.py::effective_for(asset_id)`
    （设置页全局默认 + 单条覆盖；卡 t_66bac6c6）。`scene_worker` 的优先级是
    CLI > 本 env > 设置页 > 出厂默认，见 `scripts/scene_worker.py::detector_for_asset`。
    """
    raw = (os.environ.get("INSP_SCENE_DETECTOR") or "").strip()
    return validate_scene_detector(raw) if raw else SCENE_DETECTOR_DEFAULT


def validate_transnet_logit_threshold(value) -> float:
    """校验 TransNetV2 切点阈值（logit 域）。

    必须 > 0：阈值 0 意味着「每一帧都过线」，等于把整片切成单帧 —— 那不是配置，
    是关掉检测器（要关就该别选 transnet）。上界只挡明显的单位错误（把概率 0.2
    写成 20 或 200 时立刻报错，而不是等跑完发现 0 段）。
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"transnet 阈值必须是数值，收到 {value!r}") from None
    if not (v > 0):
        raise ValueError(f"transnet 阈值必须 > 0（logit 域），收到 {v}")
    if v > 100:
        raise ValueError(f"transnet 阈值量纲不对（logit 域，实测切点 ≈0.95），收到 {v}")
    return v


def transnet_logit_threshold() -> float:
    """生效的 TransNetV2 切点阈值：env `INSP_TRANSNET_THRESHOLD` → 缺省 0.2（logit）。"""
    raw = (os.environ.get("INSP_TRANSNET_THRESHOLD") or "").strip()
    return validate_transnet_logit_threshold(raw) if raw else TRANSNET_LOGIT_THRESHOLD_DEFAULT


def transnet_model_path() -> str:
    """生效的 TransNetV2 权重路径：env `INSP_TRANSNET_MODEL` → 缺省数据盘绝对路径。"""
    raw = (os.environ.get("INSP_TRANSNET_MODEL") or "").strip()
    return raw or TRANSNET_MODEL_DEFAULT


# --------------------------------------------------------------------------- 渐变 head（535）
# 卡 t_47b42a37：`535`（many_hot）与 `534` 同一套 logit 语义（都被量化版压扁），
# 但它对渐变的响应是**连续高值段**而不是单帧尖峰。两个旋钮：
#   * 阈值：段内每帧都要过线（logit 域）；
#   * 最短帧数：短于此的 535 段是硬切回波（实测硬切只有 1-2 帧），不当渐变。
#
# 缺省值来自真实素材实测（`scripts/bench_scene_grad_widths_t_47b42a37.py`
# + `tests/artifacts/t_47b42a37/heads_*.json`），不是拍脑袋：
#   | 素材                        | 535 段宽@0.2 | 534 段内是否响 |
#   | 1s 叠化（合成）              | 23 帧       | 响（5 帧）      |
#   | 2s 叠化（合成）              | 25 帧       | 不响（0.197 不过线）|
#   | 751 同构图明暗渐变           | 9-23 帧     | 不响（≈0.03）   |
#   | 755 fade-to-black            | 36 帧       | 不响（≈0.03）   |
#   | 2106 照片轮播（91 个硬切）   | 7-16 帧     | **全响**（0.8-0.99）|
#   | 2136 / 755 硬切              | 1 帧        | 响              |
# 阈值取 0.2：0.5 会漏掉 2s 叠化（峰值 0.4242）与 751/755 的弱渐变（0.22-0.49）；
# 最短帧数取 8：751 的真渐变最短 9 帧，而「同一渐变被切成两半」的碎段是 4-5 帧。
TRANSNET_GRAD_THRESHOLD_DEFAULT = 0.2
TRANSNET_GRAD_MIN_FRAMES_DEFAULT = 8


def validate_transnet_grad_threshold(value) -> float:
    """校验渐变 head 阈值（logit 域）。0 会把每一帧都算成渐变区间。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"transnet_grad 阈值必须是数值，收到 {value!r}") from None
    if not (v > 0):
        raise ValueError(f"transnet_grad 阈值必须 > 0（logit 域），收到 {v}")
    if v > 100:
        raise ValueError(f"transnet_grad 阈值量纲不对（logit 域，实测渐变峰值 ≈0.55-1.0），"
                         f"收到 {v}")
    return v


def transnet_grad_threshold() -> float:
    """生效的渐变 head 阈值：env `INSP_TRANSNET_GRAD_THRESHOLD` → 缺省 0.5（logit）。"""
    raw = (os.environ.get("INSP_TRANSNET_GRAD_THRESHOLD") or "").strip()
    return (validate_transnet_grad_threshold(raw) if raw
            else TRANSNET_GRAD_THRESHOLD_DEFAULT)


def validate_transnet_grad_min_frames(value) -> int:
    """校验「连续多少帧过线才算渐变」。

    必须 >= 2：1 帧过线是硬切尖峰的同义词（535 在硬切上也是 2 帧），
    把它当渐变等于把每一刀都标成转场。上界只挡量纲错误（写成秒数）。
    """
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"transnet_grad 最短渐变帧数必须是整数，收到 {value!r}") from None
    if v < 2:
        raise ValueError(f"transnet_grad 最短渐变帧数必须 >= 2，收到 {v}")
    if v > 1000:
        raise ValueError(f"transnet_grad 最短渐变帧数量纲不对（单位是帧，实测叠化 9-48 帧），"
                         f"收到 {v}")
    return v


def transnet_grad_min_frames() -> int:
    """生效的最短渐变帧数：env `INSP_TRANSNET_GRAD_MIN_FRAMES` → 缺省 5。"""
    raw = (os.environ.get("INSP_TRANSNET_GRAD_MIN_FRAMES") or "").strip()
    return (validate_transnet_grad_min_frames(raw) if raw
            else TRANSNET_GRAD_MIN_FRAMES_DEFAULT)


# --------------------------------------------------------------------------- CLIP 语义通道
# 卡 t_47b42a37 通道 C。三个旋钮 + 一个解释器路径：
#   * 采样间隔（帧）：越稀越快、边界越糙。实测本地 30fps 素材：
#     - 照片轮播每张 ≥1s，间隔 6 帧（0.2s）足够，边界误差 ≤0.1s；
#     - 实拍快剪（755）间隔 6 帧时有 1 个边界落在两个真切点之间（见证据包），
#       所以「快剪」这类素材应当用 transnet_grad，或把间隔调到 2-3；
#   * 距离阈值（1-cos）：标定见 evidence（同片内部 p99 vs 跨片边界 min）。
#: 采样间隔（帧）。6 = 30fps 下每 0.2s 一帧：照片轮播够用，且比逐帧快 6 倍
#:
#: **已知限制（实测，不承诺）**：
#:   * 定位精度受间隔限制：真实切点落在 (k-1)·interval 与 k·interval 之间，最坏误差 1 个间隔
#:     （6 帧 = 0.2s）。实拍快剪要更准就把 INSP_CLIP_SAMPLE_INTERVAL 调到 2-3（代价线性）。
#:   * 静态循环类素材（873）会把循环动画的相位变化当语义变化：实测切 33 段（真值 1 段）。
#:     这类素材应当用 transnet / transnet_grad，或等 ensemble 档做通道投票。
#:   * 实拍快剪（755）召回低于 transnet（14 vs 24 段）：CLIP 是**补充通道**，不是替代品。
CLIP_SAMPLE_INTERVAL_DEFAULT = 6
#: 相邻采样帧 1-cos 距离的**绝对下限**。0.01 来自真实素材标定
#: （`scripts/bench_clip_rules_t_47b42a37.py` + `tests/artifacts/t_47b42a37/clip_rule_eval.json`）：
#: 同构图只调色的 7 个边界距离 0.016–0.077，同片内部 max 0.0009；
#: 0.02 会漏掉最弱的那一刀（0.0161），0.01 全中且不引入新的误检（相对基线把误检挡住了）。
CLIP_DISTANCE_THRESHOLD_DEFAULT = 0.01
#: 跑 CLIP 的解释器：生产 .venv 没有 torch，必须用带 torch 的隔离 venv（同 embedding 那条腿）
CLIP_PYTHON_DEFAULT = str(REPO_ROOT / "var" / "venvs" / "embed" / "bin" / "python")
#: CLIP 权重目录（1.6 GB，不进 git）：env → 本机 HF 缓存快照
CLIP_MODEL_DIR_ENV = "INSP_CLIP_MODEL_DIR"
CLIP_HF_CACHE_NAME = "models--OFA-Sys--chinese-clip-vit-large-patch14"


def validate_clip_sample_interval(value) -> int:
    """采样间隔（帧）：>=1。1 = 逐帧（最准也最慢，240s 30fps 在 CPU 上 ≈18 分钟）。"""
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"CLIP 采样间隔必须是整数帧，收到 {value!r}") from None
    if v < 1:
        raise ValueError(f"CLIP 采样间隔必须 >= 1 帧，收到 {v}")
    if v > 300:
        raise ValueError(f"CLIP 采样间隔过大（单位是帧，实测照片轮播 5-10 帧就够），收到 {v}")
    return v


def clip_sample_interval() -> int:
    raw = (os.environ.get("INSP_CLIP_SAMPLE_INTERVAL") or "").strip()
    return (validate_clip_sample_interval(raw) if raw
            else CLIP_SAMPLE_INTERVAL_DEFAULT)


def validate_clip_distance_threshold(value) -> float:
    """1-cos 阈值：必须在 (0, 2) 内。0 = 每一对相邻采样都算切点（等于关掉检测）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"CLIP 距离阈值必须是数值，收到 {value!r}") from None
    if not (0 < v < 2):
        raise ValueError(f"CLIP 距离阈值必须在 (0, 2)（1-cos 域），收到 {v}")
    return v


def clip_distance_threshold() -> float:
    raw = (os.environ.get("INSP_CLIP_DISTANCE_THRESHOLD") or "").strip()
    return (validate_clip_distance_threshold(raw) if raw
            else CLIP_DISTANCE_THRESHOLD_DEFAULT)


#: 相对基线倍数：切点还要 ≥ 该倍数 × 邻域中位距离。1 = 关闭相对判据（只比绝对下限）。
#:
#: 为什么缺省 6：语义距离的绝对值跟素材自己的运动量走 —— 实测固定阈值 0.02 下，
#: 755（手持运镜）中位 0.0246 > 阈值 ⇒ 切出 82 刀（每 1.5s 一刀）；乘 6 的相对判据切出 13 刀，
#: 而 2106（照片轮播）仍是 92 刀 / 0 误检，同构图调色素材 7/7 全中（见 clip_rule_eval.json）。
CLIP_BASELINE_MULT_DEFAULT = 6.0


def validate_clip_baseline_mult(value) -> float:
    """相对基线倍数：>=1（1 = 关闭）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"CLIP 基线倍数必须是数值，收到 {value!r}") from None
    if v < 1.0:
        raise ValueError(f"CLIP 基线倍数必须 >= 1（1 = 只用绝对阈值），收到 {v}")
    if v > 100:
        raise ValueError(f"CLIP 基线倍数过大（实测 4 足够，>10 基本只留极强切点），收到 {v}")
    return v


def clip_baseline_mult() -> float:
    raw = (os.environ.get("INSP_CLIP_BASELINE_MULT") or "").strip()
    return (validate_clip_baseline_mult(raw) if raw else CLIP_BASELINE_MULT_DEFAULT)


def clip_python() -> str:
    """跑 CLIP 的解释器：env `INSP_CLIP_PYTHON` → `var/venvs/embed/bin/python`。"""
    raw = (os.environ.get("INSP_CLIP_PYTHON") or "").strip()
    return raw or CLIP_PYTHON_DEFAULT


def clip_model_dir() -> str:
    """CLIP 权重目录：env `INSP_CLIP_MODEL_DIR` → 本机 HF 缓存快照（找不到返回候选路径）。"""
    raw = (os.environ.get(CLIP_MODEL_DIR_ENV) or "").strip()
    if raw:
        return raw
    snaps = (Path.home() / ".cache" / "huggingface" / "hub" / CLIP_HF_CACHE_NAME / "snapshots")
    try:
        dirs = sorted(p for p in snaps.iterdir() if p.is_dir())
    except OSError:
        return str(snaps)
    local = [p for p in dirs if p.name == "local"]
    return str((local or dirs or [snaps])[0])


# --------------------------------------------------------------------------- omni（OmniShotCut）
# 卡 t_47b42a37 通道 D 的前置：权重路径与 env 口径先收进 config（路径字面量只许在这里）。
# 真正的推理分支在第 3 阶段接（`scripts/omni_worker.py` + 独立 venv）。
OMNI_MODEL_ENV = "INSP_OMNI_MODEL"
OMNI_MODEL_PATH_DEFAULT = str(DATA_MOUNT / "models" / "omnishotcut" / "OmniShotCut_ckpt.pth")


def omni_model_path() -> str:
    """`omni` 权重路径：env `INSP_OMNI_MODEL` → 数据盘缺省位置。"""
    raw = (os.environ.get(OMNI_MODEL_ENV) or "").strip()
    return raw or OMNI_MODEL_PATH_DEFAULT


# --------------------------------------------------------------------------- omni 运行时
# 卡 t_31860d38。三个运行时约束（解释器 / 设备 / 显存门槛），全部可 env 覆盖：
#
# * **解释器**：生产 `.venv` 没有 torch（面板/拆镜都在里面跑），omni 必须走隔离 venv。
#   缺省直接复用 CLIP 那条腿的 `var/venvs/embed`：实测补装 `torchvision==0.29.1+cu126`
#   +`opencv-python-headless`+`ffmpeg-python` 三件就够（`torchvision 0.29.2` 是 cu13 构建，
#   `import torchvision` 直接 `operator torchvision::nms does not exist` —— 别升）。
#   想彻底分开就建 `var/venvs/omni` 再用 `INSP_OMNI_PYTHON` 指过去。
OMNI_PYTHON_ENV = "INSP_OMNI_PYTHON"
OMNI_PYTHON_DEFAULT = str(REPO_ROOT / "var" / "venvs" / "embed" / "bin" / "python")
#: 上游源码目录：仓内 vendor（`vendor/OmniShotCut/omnishotcut` + 我们的 `device_engine.py`）。
#: 不进 site-packages —— 也就没有「pip 一升级就把 device 适配冲掉」这种事；
#: 升级靠 `MANIFEST.sha256` 比对，见 `vendor/OmniShotCut/PROVENANCE.md`。
OMNI_VENDOR_DIR_ENV = "INSP_OMNI_VENDOR_DIR"
OMNI_VENDOR_DIR_DEFAULT = str(REPO_ROOT / "vendor" / "OmniShotCut")
#: 推理设备。`auto` = 空闲显存最多的那张卡（本机 GPU1 常被 ComfyUI 占）；`cpu` 是显式降级；
#: `cuda:N` 点名。**auto 不会静默退 CPU**：omni 档的产品语义就是「要 GPU」，
#: 静默退化会让设置页的实测速度撒谎。
OMNI_DEVICE_DEFAULT = "auto"
OMNI_DEVICES = ("auto", "cpu", "cuda:0", "cuda:1")
#: 空闲显存门槛（MiB）。模型本体 201MB，但激活/中间带 + 别人的作业要留余量：
#: 实测 755（127s/3821 帧）峰值增量 ≈1.1GB，6000 是保守值 —— 贴着边跑迟早 OOM，
#: 宁可提前判不可用（设置页显示「显存不足」），也不要跑到一半把整批资产判失败。
OMNI_MIN_FREE_MIB_DEFAULT = 6000
#: 相邻窗口重叠帧数（上游缺省 10）。越小越快、边界越容易落在窗口缝上。
OMNI_OVERLAP_DEFAULT = 10
#: 子进程超时（秒）：本机实测 ≈15× 实时，3600s 足够覆盖 40 分钟素材。
OMNI_TIMEOUT_SEC_DEFAULT = 3600


def omni_python() -> str:
    """跑 omni 的解释器：env `INSP_OMNI_PYTHON` → `var/venvs/embed/bin/python`。"""
    raw = (os.environ.get(OMNI_PYTHON_ENV) or "").strip()
    return raw or OMNI_PYTHON_DEFAULT


def omni_vendor_dir() -> str:
    """上游源码目录：env `INSP_OMNI_VENDOR_DIR` → 仓内 `vendor/OmniShotCut`。"""
    raw = (os.environ.get(OMNI_VENDOR_DIR_ENV) or "").strip()
    return raw or OMNI_VENDOR_DIR_DEFAULT


def validate_omni_device(value) -> str:
    """设备名：auto / cpu / cuda:N（N 是 0-15，别把 `cuda:0` 写成 `0`）。"""
    name = str(value or "").strip().lower()
    if not name:
        return OMNI_DEVICE_DEFAULT
    if re.fullmatch(r"cuda:\d{1,2}", name):
        return name
    if name in OMNI_DEVICES:
        return name
    raise ValueError(f"omni 设备只接受 auto/cpu/cuda:N，收到 {value!r}")


def omni_device() -> str:
    """生效的 omni 设备：env `INSP_OMNI_DEVICE` → auto。"""
    raw = (os.environ.get("INSP_OMNI_DEVICE") or "").strip()
    return validate_omni_device(raw) if raw else OMNI_DEVICE_DEFAULT


def validate_omni_min_free_mib(value) -> int:
    """显存门槛（MiB）：0 = 不检查（只在明确知道没别人抢卡时用），上限挡量纲错误。"""
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"omni 显存门槛必须是整数 MiB，收到 {value!r}") from None
    if v < 0:
        raise ValueError(f"omni 显存门槛必须 >= 0，收到 {v}")
    if v > 100000:
        raise ValueError(f"omni 显存门槛量纲不对（单位 MiB，本机单卡 46GB），收到 {v}")
    return v


def omni_min_free_mib() -> int:
    """生效的显存门槛：env `INSP_OMNI_MIN_FREE_MIB` → 6000。"""
    raw = (os.environ.get("INSP_OMNI_MIN_FREE_MIB") or "").strip()
    return (validate_omni_min_free_mib(raw) if raw else OMNI_MIN_FREE_MIB_DEFAULT)


def validate_omni_overlap(value) -> int:
    """窗口重叠帧数：0 <= overlap < 窗口长度（模型固定 100 帧一窗）。"""
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"omni 窗口重叠必须是整数帧，收到 {value!r}") from None
    if v < 0:
        raise ValueError(f"omni 窗口重叠必须 >= 0，收到 {v}")
    if v >= 100:
        raise ValueError(f"omni 窗口重叠必须 < 100（窗口长度固定 100 帧），收到 {v}")
    return v


def omni_overlap() -> int:
    """生效的窗口重叠帧数：env `INSP_OMNI_OVERLAP` → 10。"""
    raw = (os.environ.get("INSP_OMNI_OVERLAP") or "").strip()
    return validate_omni_overlap(raw) if raw else OMNI_OVERLAP_DEFAULT


def validate_omni_timeout(value) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"omni 超时必须是整数秒，收到 {value!r}") from None
    if v < 30:
        raise ValueError(f"omni 超时至少 30s，收到 {v}")
    return v


def omni_timeout_sec() -> int:
    """生效的子进程超时：env `INSP_OMNI_TIMEOUT_SEC` → 3600。"""
    raw = (os.environ.get("INSP_OMNI_TIMEOUT_SEC") or "").strip()
    return validate_omni_timeout(raw) if raw else OMNI_TIMEOUT_SEC_DEFAULT


# --------------------------------------------------------------------------- ensemble 投票
# 卡 t_31860d38。规则（父卡定，数值来自真实素材实测，见
# `tests/artifacts/t_31860d38/ensemble_calibration.json`）：
#
#   1. **基通道 = transnet_grad**（它的硬切召回最高：2106 92 段/真值 ~92）。
#   2. **CLIP 的边界是"补刀"不是"平票"**：只有离最近的基边界 > gap_mult × CLIP 采样间隔
#      才采纳 —— CLIP 定位精度就是采样间隔量级（30fps/间隔 6 帧 = 0.2s），
#      2 倍是"这一刀是同一个切点被两通道各报了一次"的安全距离。
#   3. **静态循环类素材整片关掉 CLIP 补刀**：873（循环动画）CLIP 切 32 段（真值 1 段），
#      因为它的相邻采样距离中位数 1e-5、95.7% 的采样 <0.002 —— 循环相位变化在语义空间里
#      就是"换了个画面"。判据就是这两个数：`p50 < 0.0005` 且 `frac(<0.002) >= 0.9`。
#      实测分离度：873 = 1e-5 / 0.957；2106（照片轮播）= 0.002 / 0.50；751 = 0.007 / 0.15；
#      755 = 0.0246 / 0.057 —— 0.9 的门槛把 873 与其余三条拉开一个数量级。
#   4. omni **不作为投票成员**（只在 `omni` 档单独跑）：它和 transnet_grad 的硬切高度重叠
#      （2106：91 vs 92 段），额外价值是转场类型标签，而它在连续运镜上会误切
#      （实测 pan 合成素材 8s 内切了 1 刀，transnet_grad 不切）—— 拉进投票只会平白引入新误检。
ENSEMBLE_BASE_CHANNEL = SCENE_DETECTOR_TRANSNET_GRAD
#: CLIP 补刀的最小间隔 = 该倍数 × CLIP 采样间隔（帧）。2.0 = 30fps/间隔6 时 0.4s。
ENSEMBLE_CLIP_GAP_MULT_DEFAULT = 2.0
#: 静态循环类判据（两条同时成立才算）：相邻采样距离中位数上限 / 极近采样占比下限。
ENSEMBLE_STATIC_LOOP_P50_DEFAULT = 0.0005
ENSEMBLE_STATIC_LOOP_TINY_DIST_DEFAULT = 0.002
ENSEMBLE_STATIC_LOOP_TINY_FRAC_DEFAULT = 0.9
#: 判静态循环至少要这么多个采样（短片/极短素材统计量不可靠，一律不判）。
ENSEMBLE_STATIC_LOOP_MIN_SAMPLES = 20
#: 渐变型素材判据（卡 t_31860d38 **实测补的**，父卡建议规则里没有）：
#: 基通道报的转场里 gradual 占比 ≥ 该值 **且** 转场数 ≥ 下限 ⇒ 整片关掉 CLIP 补刀。
#:
#: 为什么必须有这条：751（同构图明暗渐变）基通道报 10 个转场**全是 gradual**，
#: 按父卡规则 CLIP 的 12 刀会被采纳 ⇒ 23 段（真值 11 段）；人工抽帧判读确认那 12 刀
#: 全是同镜头内云雾/光效漂移（`tests/artifacts/t_31860d38/montage_751_ensemble_clip.jpg`）。
#: 判据用基通道的转场形态分布而不是 CLIP 绝对距离 —— 两边数值重叠（751 误检 0.023–0.180
#: vs recolor_carousel 真边界 0.016–0.077），阈值分不开。
#:
#: 实测分布：751 = 10/10（1.0）抑制；755 = 1/24（0.04）放行；2106 = 0/85（0.0）放行；
#: 2136 / recolor_carousel = 0 或全 hard 放行。0.8 把 751 与其余全部隔开。
ENSEMBLE_GRADUAL_RATIO_DEFAULT = 0.8
#: 转场数少于此值不判渐变型（2 个转场里 2 个渐变可能只是巧合）。
ENSEMBLE_GRADUAL_MIN_TRANSITIONS = 4
#: **投票规则版本**（卡 t_31860d38）。改 `ensemble_merge_cuts` 的任何判据（新增抑制规则、
#: 把 near_base 从「比切点」改成「比转场带」）都必须 +1：它进 `params_hash` 与
#: `detect_meta.json`，否则改完规则再跑会命中旧产物 —— 表现为「代码明明改了、段数一字不变」，
#: 是本仓反复踩过的那种假绿（t_91dd2e21 的 detector 冒领缓存同源）。
#: 1 = 初版（near_base + static_loop）；2 = 加 gradual_material + near_base 改按转场带。
ENSEMBLE_RULE_VERSION = 2


def validate_ensemble_gradual_ratio(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"渐变型素材占比门槛必须是数值，收到 {value!r}") from None
    if not (0 < v <= 1):
        raise ValueError(f"渐变型素材占比门槛必须在 (0,1]，收到 {v}")
    return v


def ensemble_gradual_ratio() -> float:
    """生效的渐变型素材占比门槛：env `INSP_ENSEMBLE_GRADUAL_RATIO` → 0.8。"""
    raw = (os.environ.get("INSP_ENSEMBLE_GRADUAL_RATIO") or "").strip()
    return validate_ensemble_gradual_ratio(raw) if raw else ENSEMBLE_GRADUAL_RATIO_DEFAULT


def validate_ensemble_clip_gap_mult(value) -> float:
    """CLIP 补刀最小间隔（×采样间隔）：>=1（1 = 采样间隔本身），上限挡量纲错误。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"ensemble 的 CLIP 间隔倍数必须是数值，收到 {value!r}") from None
    if v < 1.0:
        raise ValueError(f"ensemble 的 CLIP 间隔倍数必须 >= 1，收到 {v}")
    if v > 50:
        raise ValueError(f"ensemble 的 CLIP 间隔倍数过大（实测 2 够用），收到 {v}")
    return v


def ensemble_clip_gap_mult() -> float:
    """生效的 CLIP 补刀最小间隔倍数：env `INSP_ENSEMBLE_CLIP_GAP_MULT` → 2.0。"""
    raw = (os.environ.get("INSP_ENSEMBLE_CLIP_GAP_MULT") or "").strip()
    return (validate_ensemble_clip_gap_mult(raw) if raw
            else ENSEMBLE_CLIP_GAP_MULT_DEFAULT)


def validate_ensemble_static_loop_p50(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"静态循环 p50 门槛必须是数值，收到 {value!r}") from None
    if not (0 <= v < 1):
        raise ValueError(f"静态循环 p50 门槛必须在 [0,1)（1-cos 距离），收到 {v}")
    return v


def ensemble_static_loop_p50() -> float:
    """生效的静态循环 p50 门槛：env `INSP_ENSEMBLE_STATIC_LOOP_P50` → 0.0005。"""
    raw = (os.environ.get("INSP_ENSEMBLE_STATIC_LOOP_P50") or "").strip()
    return (validate_ensemble_static_loop_p50(raw) if raw
            else ENSEMBLE_STATIC_LOOP_P50_DEFAULT)


def validate_ensemble_static_loop_tiny_frac(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"静态循环极近占比门槛必须是数值，收到 {value!r}") from None
    if not (0 < v <= 1):
        raise ValueError(f"静态循环极近占比门槛必须在 (0,1]，收到 {v}")
    return v


def ensemble_static_loop_tiny_frac() -> float:
    """生效的极近采样占比门槛：env `INSP_ENSEMBLE_STATIC_LOOP_TINY_FRAC` → 0.9。"""
    raw = (os.environ.get("INSP_ENSEMBLE_STATIC_LOOP_TINY_FRAC") or "").strip()
    return (validate_ensemble_static_loop_tiny_frac(raw) if raw
            else ENSEMBLE_STATIC_LOOP_TINY_FRAC_DEFAULT)


def validate_ensemble_static_loop_tiny_dist(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"极近采样距离门槛必须是数值，收到 {value!r}") from None
    if not (0 < v < 1):
        raise ValueError(f"极近采样距离门槛必须在 (0,1)（1-cos 距离），收到 {v}")
    return v


def ensemble_static_loop_tiny_dist() -> float:
    """生效的「极近采样」距离门槛：env `INSP_ENSEMBLE_STATIC_LOOP_TINY_DIST` → 0.002。"""
    raw = (os.environ.get("INSP_ENSEMBLE_STATIC_LOOP_TINY_DIST") or "").strip()
    return (validate_ensemble_static_loop_tiny_dist(raw) if raw
            else ENSEMBLE_STATIC_LOOP_TINY_DIST_DEFAULT)


# --------------------------------------------------------------------------- 封面防黑探测
# 卡 t_d701d644：锚点从「中点」改成「入点」后，镜头入点常常正好落在淡入/黑场帧上，
# 于是封面（`thumbs/<id>/0.jpg` = 首镜缩略图）成片变黑：本地 416 资产里 <1KB 的从
# 85 涨到 185、signalstats 近黑的从 30 涨到 122。
#
# 口径（chief 2026-11-04 定）：
# * **只修缩略图**。`keyframes/<id>/<i>.jpg` 是时间轴预览与剪辑的取帧依据，必须守
#   `shots.start_sec`，一帧都不许挪 —— 挪了就等于偷偷改锚点契约。
# * 缩略图可以**越过本镜中点、越过镜尾**往后探，上限是「入点 + N 秒」（不是帧数：
#   30fps 下 10 帧只有 0.33s，实测远不够 —— asset 706 要探到 3s 才见到画面）。
# * 探满上限仍全黑 → 保留入点帧并在回执里列名单，绝不为了凑指标去取别处的画面。
#
# N 与阈值都必须可配（env + CLI）：不同片源的黑场长度差一个数量级（舞台淡入 3 帧 vs
# 片头黑场 90 帧）。
#: 向后探测的最大时长（秒）；0 = 关闭探测（退回纯入点口径）
#:
#: 卡 t_6559316d：10s 太短 —— asset 892 的首个合格帧在入点 +37.5s（源片 YAVG 中位
#: 117.8，20.7s 那个暗帧只是选错了）。窗口必须按「素材自己的亮度基线」定，而基线是
#: 全片属性，所以窗口只能给足；真正卡住质量的不是窗口长度，是下面那条自适应判据。
BLACK_PROBE_SEC_DEFAULT = 60.0
#: 近黑判据：signalstats 的 Y 动态范围 `YMAX - YMIN` 小于它就算近黑
BLACK_RANGE_DEFAULT = 20.0
#: 「画面铺开了」的亮度门槛：signalstats 的 YHIGH（90 分位亮度）要 >= 它。
#: 0 = 关闭该规则（退回「第一个非黑帧」）。
#:
#: 为什么需要它：只看 `YMAX-YMIN` 会被「黑底 + 一小块亮 logo」骗过（源帧 range=148、
#: 缩到 160px 只剩 18）；淡入的第 1 帧也能刚过 20，封面仍是一层灰雾。YHIGH 是
#: 「90% 的像素有多亮」，下采样几乎不改变分位数 ⇒ 能同时预测缩略图（同 blackdetect 思路）。
#:
#: **封面链路已不再用它**（卡 t_6559316d）：固定门槛 40 对「亮片配暗封面」太松
#: （实测 13 个封面 YAVG 11–20 全部过关却仍是黑的），封面改用下面那条**自适应**
#: 判据。这个旋钮保留给关键帧巡检 / 历史口径对比（关键帧只读，不参与换帧）。
BLACK_VISIBLE_LUMA_DEFAULT = 40.0
#: 封面自适应亮度：合格线 = `ratio × 该素材全片中位 YAVG`（卡 t_6559316d）。
#:
#: 为什么不用固定数字：固定阈值必然二选一失败 —— 定高了误伤真暗调素材（实测 asset 724
#: 全片中位只有 30.7），定低了放过暗封面（892 中位 117.8，封面 18.5）。跟素材自己的
#: 基线比，暗调片的门槛自动降到 18.4，亮片的门槛自动抬到 70.7。
#: 0 = 关闭（退回「range + YHIGH」的旧口径）。
COVER_MEDIAN_RATIO_DEFAULT = 0.6
#: 算中位亮度时全片等距采多少帧（奇数/偶数都行，取中位）。24 帧实测对 892/724/707/603
#: 与逐帧全量的中位差 < 4%（见 var/evidence/t_6559316d/calib_median.py）。
COVER_MEDIAN_SAMPLES_DEFAULT = 24
#: 封面判据的**绝对项**（卡 t_3a8ead3e）：`range >= 100` **且** `YHIGH >= 80` 时，
#: 这张图物理上不可能是黑图 ⇒ 推翻下面的自适应亮度线（**只**推翻相对项；
#: `range < INSP_THUMB_BLACK_RANGE` 与 `YHIGH < INSP_THUMB_BLACK_VISIBLE_LUMA`
#: 两条绝对判断不受影响）。
#:
#: 为什么需要它：相对项（0.6×中位亮度）只在「跟素材自己比」的尺度上工作，对
#: 「一支整体很亮的片里的暗调实拍帧」必然敏感 —— 实测 asset 517 全片中位 171.147
#: （门槛 102.688），封面 YAVG 60.93 被判黑；可同一张封面 range=230、YHIGH=138，
#: 视觉是清晰的 DJ 打碟画面（不是黑图）。缺的是「这张图本身可见不可见」的绝对下限。
#:
#: 为什么门槛是 100/80：YHIGH 是 90 分位亮度，≥80 意味着至少 10% 的像素亮于 80/255，
#: 再加 range ≥ 100 的动态范围，就是「有高光也有影调层次」。`t_9e707739` 那批 34 个
#: 历史真黑封面原件实测 YHIGH 最大只有 33（var/evidence/t_3a8ead3e/gate_historical_blacks.json），
#: 一个都过不了这两条 ⇒ 绝对项不会把黑图放进来。
#: 0 = 关闭绝对项（退回纯相对判据）。
COVER_ABS_RANGE_DEFAULT = 100.0
COVER_ABS_YHIGH_DEFAULT = 80.0



def validate_black_probe_sec(value) -> float:
    """校验探测时长（秒）。必须 >= 0（0 = 关闭）；负数没有语义，不静默回退。"""
    try:
        sec = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"black_probe_sec 必须是秒数（浮点），收到 {value!r}") from None
    if sec < 0:
        raise ValueError(f"black_probe_sec 不能为负，收到 {sec}")
    return sec


def validate_black_range(value) -> float:
    """校验近黑动态范围阈值。必须 >= 0（0 = 只把「完全单色」当黑）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"black_range 必须是数值（YMAX-YMIN），收到 {value!r}") from None
    if v < 0:
        raise ValueError(f"black_range 不能为负，收到 {v}")
    return v


def validate_black_visible_luma(value) -> float:
    """校验「画面铺开了」的亮度门槛。必须在 [0, 255]（0 = 关闭该规则）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"black_visible_luma 必须是 0~255 的亮度值，收到 {value!r}") from None
    if not 0.0 <= v <= 255.0:
        raise ValueError(f"black_visible_luma 必须在 0~255 之间，收到 {v}")
    return v


def thumb_black_visible_luma() -> float:
    """生效的亮度门槛：env `INSP_THUMB_BLACK_VISIBLE_LUMA` → 缺省 40。"""
    raw = (os.environ.get("INSP_THUMB_BLACK_VISIBLE_LUMA") or "").strip()
    return validate_black_visible_luma(raw) if raw else BLACK_VISIBLE_LUMA_DEFAULT


def thumb_black_probe_sec() -> float:
    """生效的探测时长：env `INSP_THUMB_BLACK_PROBE_SEC` → 缺省 10 秒。"""
    raw = (os.environ.get("INSP_THUMB_BLACK_PROBE_SEC") or "").strip()
    return validate_black_probe_sec(raw) if raw else BLACK_PROBE_SEC_DEFAULT


def thumb_black_range() -> float:
    """生效的近黑阈值：env `INSP_THUMB_BLACK_RANGE` → 缺省 20。"""
    raw = (os.environ.get("INSP_THUMB_BLACK_RANGE") or "").strip()
    return validate_black_range(raw) if raw else BLACK_RANGE_DEFAULT


def validate_cover_median_ratio(value) -> float:
    """校验「封面亮度合格线 = ratio × 全片中位 YAVG」的倍率。

    允许 0（关闭）到 1.0（不低于该素材自己的中位亮度）。> 1 没有语义 —— 那要求封面
    比全片中位还亮，属于「挑最亮的帧」而不是「别选黑帧」；不静默夹断，直接报错。
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"cover_median_ratio 必须是数值，收到 {value!r}") from None
    if not 0.0 <= v <= 1.0:
        raise ValueError(f"cover_median_ratio 必须在 0~1 之间，收到 {v}")
    return v


def validate_cover_median_samples(value) -> int:
    """校验中位亮度的采样帧数。至少 3 帧才有「中位」可言；上限 240 防病态配置。"""
    try:
        v = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"cover_median_samples 必须是整数，收到 {value!r}") from None
    if not 3 <= v <= 240:
        raise ValueError(f"cover_median_samples 必须在 3~240 之间，收到 {v}")
    return v


def thumb_cover_median_ratio() -> float:
    """生效的封面自适应亮度倍率：env `INSP_THUMB_COVER_MEDIAN_RATIO` → 缺省 0.6。"""
    raw = (os.environ.get("INSP_THUMB_COVER_MEDIAN_RATIO") or "").strip()
    return validate_cover_median_ratio(raw) if raw else COVER_MEDIAN_RATIO_DEFAULT


def thumb_cover_median_samples() -> int:
    """生效的中位亮度采样帧数：env `INSP_THUMB_COVER_MEDIAN_SAMPLES` → 缺省 24。"""
    raw = (os.environ.get("INSP_THUMB_COVER_MEDIAN_SAMPLES") or "").strip()
    return validate_cover_median_samples(raw) if raw else COVER_MEDIAN_SAMPLES_DEFAULT


def validate_cover_abs_range(value) -> float:
    """校验绝对项的动态范围下限。必须在 [0, 255]（0 = 关闭绝对项）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"cover_abs_range 必须是数值（YMAX-YMIN），收到 {value!r}") from None
    if not 0.0 <= v <= 255.0:
        raise ValueError(f"cover_abs_range 必须在 0~255 之间，收到 {v}")
    return v


def validate_cover_abs_yhigh(value) -> float:
    """校验绝对项的高光下限（YHIGH）。必须在 [0, 255]（0 = 关闭绝对项）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"cover_abs_yhigh 必须是 0~255 的亮度值，收到 {value!r}") from None
    if not 0.0 <= v <= 255.0:
        raise ValueError(f"cover_abs_yhigh 必须在 0~255 之间，收到 {v}")
    return v


def thumb_cover_abs_range() -> float:
    """生效的绝对项动态范围：env `INSP_THUMB_COVER_ABS_RANGE` → 缺省 100。"""
    raw = (os.environ.get("INSP_THUMB_COVER_ABS_RANGE") or "").strip()
    return validate_cover_abs_range(raw) if raw else COVER_ABS_RANGE_DEFAULT


def thumb_cover_abs_yhigh() -> float:
    """生效的绝对项高光下限：env `INSP_THUMB_COVER_ABS_YHIGH` → 缺省 80。"""
    raw = (os.environ.get("INSP_THUMB_COVER_ABS_YHIGH") or "").strip()
    return validate_cover_abs_yhigh(raw) if raw else COVER_ABS_YHIGH_DEFAULT



# 启动守卫落地处（说明见上面 `legacy_env_scan` 一节）。
# 放在模块末尾是因为它依赖 `parse_env_file()`；效果不变 —— import 本模块即完成检测与报错。
# --------------------------------------------------------------------------- #

#: 当前进程仍设置着的旧 env 名（含仓库根 `.env` 里的那些）。空 = 干净。
LEGACY_ENV: list[dict[str, str]] = legacy_env_scan()

if LEGACY_ENV:
    _legacy_lines = "\n".join(
        f"    - {item['name']}  →  {item['new_name']}（来源：{item['source']}）"
        for item in LEGACY_ENV
    )
    logging.getLogger("panel.config").error(
        "检测到已废弃的环境变量名 %d 个：旧前缀已硬切为唯一前缀 `INSP_`"
        "（映射表见 panel/env_names.py），下列变量**已不再生效**，"
        "请按新名重设后重启：\n%s\n"
        "迁移命令：`python scripts/migrate_env_names.py`（默认 dry-run，加 --apply 才写，"
        "改前自动备份 .bak-<ts>）",
        len(LEGACY_ENV),
        _legacy_lines,
    )
