"""环境变量命名契约 —— 唯一前缀 `INSP_`，以及旧名 `INSPIRATION_*` 的迁移映射。

**为什么单独成一个零依赖模块**（而不是塞进 `panel/config.py`）：
`scripts/migrate_env_names.py` 要在**不加载整个面板配置**的前提下拿到同一张映射表
（`config` 会读 `.env`、算路径、探测解释器）。改名规则只能有一份真源，否则
「脚本改的名字」和「代码读的名字」会各走各的 —— 那正是这次要消灭的双前缀问题本身。

**硬切策略**（卡 t_84163a33）：`INSPIRATION_*` 不再被任何读取路径识别。设了旧名
既不会静默生效，也不会静默忽略 —— 启动守卫把它连同新名一起报出来（日志 + `/health`）。
「静默忽略」比报错危险得多：生产配置会悄悄失效而没人知道。

**12 个前缀碰撞的处理原则**（详见 README「标识符边界」一节）：

* 同一个旋钮的两层名字（宿主 compose 插值 + 容器 app 变量）→ 合并成一个名字。
* 容器侧冗余旋钮（值被挂载目标写死）→ 删除，而不是改名。
* 同名但分层语义一致的（`INSP_INCOMING_DIR`）→ 保留，并在 env 表里写明哪层用哪个值。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

#: 唯一前缀。新增变量一律用它。
PREFIX = "INSP_"

#: 已废弃的旧前缀。**只用于检测与迁移**，任何读取路径都不再认它。
LEGACY_PREFIX = "INSPIRATION_"

#: 新名不等于「机械换前缀」的例外。**唯一真源**，改这里就是改全部。
#:
#: 为什么不干脆机械替换：
#:   * `PASSWORD` 机械换前缀会得到 `INSP_PASSWORD`，与数据库口令 `INSP_PG_PASSWORD`
#:     只差三个字母，运维迟早填错一行；宿主侧本来就叫 `INSP_LOGIN_PASSWORD`，统一过去。
#:   * 宿主侧 `INSP_IN_*` 是「从容器里怎么找到宿主上的服务」这组旋钮，`_IN` 是内网缩写，
#:     去掉后与容器侧变量同名 —— 一个旋钮一个名字。
#:   * `DESIGN_LLM_*` 是既有的无前缀变量族（不在本次范围内），宿主旋钮直接并过去。
EXPLICIT_RENAMES: dict[str, str] = {
    "INSPIRATION_PASSWORD": "INSP_LOGIN_PASSWORD",
    "INSP_IN_MEDIAGO_BASE": "INSP_MEDIAGO_BASE",
    "INSP_IN_ALIST_DAV": "INSP_ALIST_DAV",
    "INSP_IN_LYRIC_NETEASE": "INSP_LYRIC_NETEASE",
    "INSP_IN_LYRIC_KUGOU": "INSP_LYRIC_KUGOU",
    "INSP_IN_LYRIC_QQ": "INSP_LYRIC_QQ",
    "INSP_IN_KUGOU_MATCH_URL": "INSP_KUGOU_MATCH_URL",
    "INSP_IN_EMBEDDING_BASE_URL": "INSP_EMBEDDING_OPENAI_BASE_URL",
    "INSP_IN_DESIGN_LLM_BASE_URL": "DESIGN_LLM_BASE_URL",
}

#: 迁移脚本与守卫共用的匹配：`KEY=` 形式的赋值（容忍 `export ` 前缀与前后空白）
ASSIGN_RE = re.compile(
    r"^(?P<lead>\s*(?:export\s+)?)(?P<key>[A-Za-z_][A-Za-z0-9_]*)(?P<sep>=)"
)

#: 绝不转发给「面板 kick 出的 worker 子进程」的变量。
#:
#: **为什么改名后必须显式列出这张表**：面板 kick worker 走 `systemd-run --setenv=K=V`
#: （见 `panel/importer.py`），旧规则是「`INSPIRATION_` 开头的全转发」。改名把自托管
#: compose 的**凭据与宿主旋钮**并进了同一个 `INSP_` 前缀，于是「按前缀全转发」这条
#: 老规则会顺手把 `INSP_PG_PASSWORD` / `INSP_LOGIN_PASSWORD` 塞进 argv ——
#: 而 argv 在 `ps` 与 `systemctl show` 里对同机所有用户可见。这是改名带来的**新**风险，
#: 不是旧代码的缺陷，所以必须在这里堵住而不是靠「大家别设」。
NEVER_FORWARD_PREFIXES: tuple[str, ...] = ("INSP_PG_",)

NEVER_FORWARD_NAMES: frozenset[str] = frozenset({
    "INSP_LOGIN_PASSWORD",   # 面板登录口令
    "INSP_SESSION_SECRET",   # 会话签名密钥
    "INSP_ALIST_DAV_PASS",   # 冷层 WebDAV 口令
    "INSP_EMBEDDING_OPENAI_KEY",
    # 代理 URL 常带 `user:pass@`，同样不能进 argv
    "INSP_HTTP_PROXY",
    "INSP_HTTPS_PROXY",
    # 只对宿主部署有意义的旋钮：转发进 worker 只会给出错误的值
    "INSP_IMAGE", "INSP_STACK_NAME", "INSP_NET_NAME", "INSP_BIND_IP",
    "INSP_PANEL_PORT", "INSP_SUBNET", "INSP_DATA_DIR", "INSP_VAR_DIR",
    "INSP_PGDATA", "INSP_UID", "INSP_GID", "INSP_REQUIRE_SYSTEMD",
})


def is_forwardable(name: str) -> bool:
    """这个变量该不该转发给面板 kick 出的 worker 子进程。

    `INSP_` 前缀是必要条件，不是充分条件 —— 见 `NEVER_FORWARD_*` 的注释。
    """
    if not name.startswith(PREFIX):
        return False
    if any(name.startswith(p) for p in NEVER_FORWARD_PREFIXES):
        return False
    return name not in NEVER_FORWARD_NAMES



def is_legacy_name(name: str) -> bool:
    """这个变量名是不是已废弃的旧名（含宿主侧 `INSP_IN_*`）。"""
    return name in EXPLICIT_RENAMES or name.startswith(LEGACY_PREFIX)


def new_name(name: str) -> str:
    """旧名 → 新名。非旧名原样返回（幂等，迁移脚本可无脑调用）。"""
    explicit = EXPLICIT_RENAMES.get(name)
    if explicit is not None:
        return explicit
    if name.startswith(LEGACY_PREFIX):
        return PREFIX + name[len(LEGACY_PREFIX) :]
    return name


def legacy_env_in(environ: Mapping[str, str] | Iterable[str]) -> list[tuple[str, str]]:
    """返回 `[(旧名, 新名)]`，只包含**当前真的存在**的旧名，按名字排序。

    参数既可以是 `os.environ` 这样的映射，也可以是名字的可迭代对象 —— 后者给
    「扫描文件里出现了哪些旧名」的迁移脚本用。
    """
    names = environ.keys() if isinstance(environ, Mapping) else environ
    pairs = {(n, new_name(n)) for n in names if is_legacy_name(n)}
    return sorted(pairs)


def legacy_env_report(environ: Mapping[str, str] | Iterable[str]) -> list[dict[str, str]]:
    """给 `/health` 与日志用的报告体：`[{"name": 旧名, "new_name": 新名}]`。

    **绝不带值** —— 旧名里可能有口令。
    """
    return [{"name": old, "new_name": new} for old, new in legacy_env_in(environ)]


def rename_assignment_line(line: str) -> tuple[str, str | None]:
    """把单行 `OLD_KEY=value` 的键名换成新名。

    返回 `(新行, 旧名或 None)`。`None` 表示这行不是需要迁移的赋值
    （注释、空行、已是新名、非赋值行）。值、引号、注释、缩进、`export` 前缀全部原样保留。
    """
    match = ASSIGN_RE.match(line)
    if match is None:
        return line, None
    key = match.group("key")
    if not is_legacy_name(key):
        return line, None
    renamed = new_name(key)
    head = match.group("lead") + renamed + match.group("sep")
    return head + line[match.end() :], key


def rewrite_env_text(text: str) -> tuple[str, list[tuple[str, str]]]:
    """改写一整份 env 文本，返回 `(新文本, [(旧名, 新名)])`。

    保持行序与行尾风格（`splitlines(keepends=True)`），不碰注释与空行。
    """
    out: list[str] = []
    changed: list[tuple[str, str]] = []
    for line in text.splitlines(keepends=True):
        new_line, old = rename_assignment_line(line)
        if old is not None:
            changed.append((old, new_name(old)))
        out.append(new_line)
    return "".join(out), changed
