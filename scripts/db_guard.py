#!/usr/bin/env python3
"""db_guard.py — 生产库护栏的单一正本（卡 t_7a309fca）。

背景（2026-10-30 03:36 实测事故）：worker 把自己写的删除闸门注入成 ``if False`` 后
真的对生产库名执行了整库级删除；另一条可复现路径是测试文件把
``_env("PGDATABASE", <生产库名>)`` 的**默认值**直接当维护库跳板，再裸拼删除语句。
本模块把「哪个库名可以被破坏性操作碰」收成一处，测试层（tests/db_isolation.py）
与脚本层（scripts/setup_db.py、scripts/ci/setupdb_smoke.py）都从这里取口径，
不再各写各的。

规则（编码化的「永远不要 X」，不靠 prompt 软说教）：
  1. ``PROTECTED_DB_NAMES`` 里的名字永远不许被自动删除/重置；
  2. 自动删除只认 ``inspiration_test_<UTC时间戳>_<pid>[_<tag>...]`` 的一次性形态，
     tag 段用于归因（``_t033`` / ``_t113f`` / ``_up``），首段必须是小写字母；
  3. 一切建库/删库都要落审计日志（目标库名 + 卡号 + 影响行数估计 + 动作），
     日志在 ``var/log/db_guard_audit.jsonl``（var/ 已被 gitignore），
     可用 ``INSP_DB_AUDIT`` 覆盖路径；
  4. 演练（drill）/恢复必须落在影子库上（``--db``），对受保护名的脚本级放行
     只存在于显式 ``--allow-protected``，且会写进审计 —— 不允许用源码注入
     （``if False`` 之类）代替隔离。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

#: 任何情况下都不许成为自动删除/重置目标的名字：生产库 + 历史遗留裸测试库。
PROTECTED_DB_NAMES = frozenset({"inspiration", "inspiration_test"})

#: 一次性测试库前缀。
TEST_DB_PREFIX = "inspiration_test_"

#: 一次性形态正本（**全仓唯一一份**）：``inspiration_test_<YYYYMMDDTHHMMSSZ>_<pid>[_<tag>...]``，
#: tag 首字符小写字母。
#:
#: 卡 t_e08c6b66 的教训：形态字符串必须是**可复用的常量**，不能有两份手抄的正则 ——
#: 一旦「分配器造出来的名字」和「闸门认下来的名字」不是同一集合，造出来的库就永远删不掉
#: （生产实例上实测漏了 5 个：缺 Z 的、tag 在 pid 前面的、拿卡号当前缀的）。
DISPOSABLE_PATTERN = r"^inspiration_test_(\d{8}T\d{6}Z)_(\d+)((?:_[a-z][a-z0-9]*)*)$"
DISPOSABLE_RE = re.compile(DISPOSABLE_PATTERN)

#: pytest 会话级放行（G 条）的「卡归属库」形态：``inspiration_<中段>_t<hex>``。
#: 注意 ``inspiration_t239``（缺中段）这类无法归因的名字**不放行**。
CARD_SUFFIX_RE = re.compile(r"^inspiration_[a-z0-9][a-z0-9_]*_t[0-9a-f]{3,}$")

#: PG 标识符上限（一次性库名一律裁到这个字节数以内 —— 超长名字建不出来，也匹配不上）。
MAX_IDENT_BYTES = 63

#: 分类结果（清理工具靠它决定「可删 / 告警 / 绝不许碰」）。见 ``classify_db_name()``。
CLASS_PROTECTED = "protected"                 # 生产库/历史遗留裸库名 —— 永远不碰
CLASS_DISPOSABLE = "disposable"               # 一次性形态，未过期时可自动删
CLASS_CARD_OWNED = "card-owned"               # 卡归属库（会话放行，但不是一次性）
CLASS_TEST_LIKE_UNKNOWN = "test-like-unknown" # 像测试库但正则不认 —— **必须告警**
CLASS_OTHER = "other"                         # 与测试无关的其它库

#: 「像本项目的测试库」= 以 ``inspiration_test`` 开头（含裸名）。裸名在 PROTECTED 里，
#: 所以分类时先判 protected，再判 disposable，最后才落到 unknown。
TEST_LIKE_PREFIX = "inspiration_test"


class ProtectedDBError(RuntimeError, ValueError):
    """对受保护/非一次性库名的破坏性操作被闸门拦下。

    同时继承 RuntimeError 与 ValueError：历史夹具（t_0e993692 的守卫用例）按
    ``pytest.raises(ValueError)`` 钉这条闸门，新代码按 RuntimeError 口径 —— 两边都得接得住。
    """


def is_disposable(name: str) -> bool:
    """只有 DISPOSABLE_RE 认下来的形态才允许被自动删除（与 PROTECTED 互斥）。"""
    if not name or name in PROTECTED_DB_NAMES:
        return False
    return bool(DISPOSABLE_RE.fullmatch(name))


def is_protected(name: str) -> bool:
    return name in PROTECTED_DB_NAMES


def allowed_session_dbname(name: str) -> bool:
    """conftest 级闸门：``PGDATABASE`` 被显式设置时允许的两类形态。

    - 一次性夹具库（DISPOSABLE_RE）；
    - 卡归属库（CARD_SUFFIX_RE）。
    生产名/无归属名一律 False → 调用方必须整场退出。
    """
    if is_protected(name):
        return False
    return bool(DISPOSABLE_RE.fullmatch(name) or CARD_SUFFIX_RE.fullmatch(name))


def is_test_like(name: str) -> bool:
    """「看起来是我项目的测试库」：以 ``inspiration_test`` 开头（含裸名）。

    注意它**不等于可删** —— 只用来决定「认不出来的名字要不要告警」。
    """
    return bool(name) and name.startswith(TEST_LIKE_PREFIX)


def classify_db_name(name: str) -> str:
    """把库名分成五类（清理工具的唯一判据来源，别在工具里再写一套判断）。

    * ``protected``          —— 生产库/历史遗留裸名，任何自动动作都不许碰；
    * ``disposable``         —— 一次性形态（``<前缀><UTCstamp>Z_<pid>[_tag]``）；
    * ``test-like-unknown``  —— **像测试库但正则不认**：历史泄漏就在这一类，
      清理工具必须告警而不是静默跳过（卡 t_e08c6b66）；
    * ``card-owned``         —— ``inspiration_<中段>_t<hex>``，会话可用但不是一次性；
    * ``other``              —— 与测试无关的库。
    """
    if not name:
        return CLASS_OTHER
    if is_protected(name):
        return CLASS_PROTECTED
    if is_disposable(name):
        return CLASS_DISPOSABLE
    if is_test_like(name):
        return CLASS_TEST_LIKE_UNKNOWN
    if CARD_SUFFIX_RE.fullmatch(name):
        return CLASS_CARD_OWNED
    return CLASS_OTHER


def assert_legacy_test_like(name: str, action: str = "删除历史一次性测试库") -> None:
    """显式清理「像测试库但闸门不认」的历史泄漏时必须过的第二道闸。

    它不是把 ``DISPOSABLE_RE`` 放宽（那等于把唯一的删除闸门拆掉），而是给历史泄漏一条
    **逐个点名、必须写理由、且仍然拒绝受保护名** 的通道：
      * 受保护名 → 拒；
      * 不以 ``inspiration_test`` 开头 → 拒（不是本项目的测试库，不归这个工具管）。
    """
    if is_protected(name):
        raise ProtectedDBError(
            f"拒绝{action}：{name!r} 是受保护库名（生产/历史遗留），清理工具也不许碰")
    if not is_test_like(name):
        raise ProtectedDBError(
            f"拒绝{action}：{name!r} 不是本项目的测试库（不以 {TEST_LIKE_PREFIX!r} 开头）；"
            "本工具只处理测试库残留")



# --------------------------------------------------------------------------- #
# 会话级闸门：判据是「实际生效的 DSN」，不是某一个环境变量（卡 t_526dabee）
#
# 洞在哪（2026-10-30 chief 实测）：`panel/config.py::database_url()` 的优先级是
#   1) os.environ["DATABASE_URL"] → 2) 仓库根 .env 的 DATABASE_URL → 3) PG* 分项拼装，
# 而旧闸门只看 PGDATABASE。于是 `PGDATABASE=inspiration_test_<ts>_<pid>` 能过闸，
# 实际连接却走 DATABASE_URL 指向的**生产库**（实测 current_database()=inspiration）。
#
# 真源只有一处：库名一律问 `panel.config.database_url()`，本模块**不重写**优先级。
# 下面的「来源标签」只是归属（这条 DSN 是哪个变量给的），用等值比较认领，
# 不参与取值 —— 取值永远只有 config.database_url() 一个答案。
# --------------------------------------------------------------------------- #

#: 来源标签（错误文案点名用；不含任何凭据）。
DSN_SOURCE_ENV = "环境变量 DATABASE_URL"
DSN_SOURCE_DOTENV = "仓库根 .env 的 DATABASE_URL"
DSN_SOURCE_PG = "PG* 分项（PGHOST/PGDATABASE/PGUSER/PGPASSWORD）"


def _panel_config():
    """延迟 import `panel.config`（库名真源）；拿不到返回 None。

    为什么延迟：db_guard 被 `scripts/`（setup_db.py、ci/setupdb_smoke.py）与
    `tests/` 双向导入，顶层 import panel 会把护栏绑到面板包的导入顺序上；而且
    从 `scripts/` 直接跑时 repo 根不一定在 sys.path 上。延迟 + 兜底 = 护栏本身
    不会因为面板包出问题而把「破坏性操作闸门」带崩。
    """
    root = str(REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        from panel import config as panel_config  # noqa: PLC0415 - 故意的延迟 import
    except Exception:  # noqa: BLE001 - 面板包不可用 → 调用方退回旧口径
        return None
    return panel_config


def dbname_from_dsn(dsn: str) -> str | None:
    """从 libpq DSN 里取出库名（只取库名，绝不回显口令/host）。

    两种写法都认：
      * URI：``postgresql://user:pw@host:5432/inspiration?sslmode=disable``（也认 ``?dbname=``）
      * 老式 key=value：``dbname=inspiration host=... user=...``（引号包住的也认）
    取不到库名段时返回 None —— 调用方必须当成「判不了」而不是「放行」。
    """
    if not dsn:
        return None
    s = dsn.strip()
    if "://" in s:
        try:
            parts = urllib.parse.urlsplit(s)
        except ValueError:
            return None
        name = parts.path.lstrip("/")
        if not name:
            name = (urllib.parse.parse_qs(parts.query).get("dbname") or [""])[0]
        name = urllib.parse.unquote(name).strip()
        return name or None
    m = re.search(r"(?:^|\s)dbname\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|(\S+))", s)
    if not m:
        return None
    return (m.group(1) or m.group(2) or m.group(3) or "").strip() or None


def resolve_session_dbname() -> tuple[str | None, str | None]:
    """本次会话**实际**会连的库名 + 它来自哪个变量：``(dbname, source)``。

    取值真源：`panel.config.database_url()`（与面板/worker 同一条语义）。
    source 只做归属标签，绝不参与取值 —— 它靠「解析结果与候选串等值」认领，
    所以这里没有第二份优先级实现。
    """
    cfg = _panel_config()
    url = ""
    if cfg is not None:
        try:
            url = (cfg.database_url() or "").strip()
        except RuntimeError:  # 没有任何库配置（CI 裸跑 / 无 .env）
            return None, None
        except Exception:  # noqa: BLE001 - 解析炸了 → 当「判不了」，由调用方 fail closed
            url = ""
    if url and cfg is not None:
        env_url = (os.environ.get("DATABASE_URL") or "").strip()
        if env_url and env_url == url:
            return dbname_from_dsn(url), DSN_SOURCE_ENV
        try:
            dotenv_url = (cfg.parse_env_file(cfg.ENV_FILE).get("DATABASE_URL") or "").strip()
        except Exception:  # noqa: BLE001
            dotenv_url = ""
        if dotenv_url and dotenv_url == url:
            return dbname_from_dsn(url), DSN_SOURCE_DOTENV
        return dbname_from_dsn(url), DSN_SOURCE_PG
    # 面板包不可用时的兜底：env DATABASE_URL 本来就是最高优先级，读它不算第二真源
    env_url = (os.environ.get("DATABASE_URL") or "").strip()
    if env_url:
        return dbname_from_dsn(env_url), DSN_SOURCE_ENV
    return None, None


def session_db_violation() -> str | None:
    """会话级闸门的唯一判据：返回拒绝文案（``None`` = 放行）。

    三态（卡 t_526dabee，验收逐条对得上）：

    0. 会话没有任何**显式**库配置，但 `.env` 里配了库 → **拒跑**（卡 t_a91b7b6e 收口）：
       判据仍是「实际生效的 DSN」。本机 `.env` 默认指着生产库，这一档以前放行，
       等于默认那条 `pytest tests/` 一直在拿生产库当靶子。拒跑时文案点名 `.env`。
       「真裸跑」（无 `.env`、面板包不可用、`PG*` 也没配）解析结果仍是 `None` → 放行，
       这是 t_7a309fca 明确要求的 CI 语义。
    1. 会话显式配了库 → 判据换成「实际生效的 DSN 库名」，必须过
       ``allowed_session_dbname()``。**注意优先级**：只设 ``PGDATABASE=<一次性库名>``
       但 env/.env 的 ``DATABASE_URL`` 指向生产库时，实际连的仍是生产库 → 拒跑。
       这就是本卡堵的洞，文案会点名是谁压过了谁。
    2. 显式设了 ``DATABASE_URL`` 却解析不出库名 → 拒跑（fail closed，不猜默认库名）。

    文案只出现「变量名 + 库名」，绝不出现 DSN 本体/口令/host（规则：凭据永不进聊天与日志）。
    """
    env_url = (os.environ.get("DATABASE_URL") or "").strip()
    env_pgdb = (os.environ.get("PGDATABASE") or "").strip()
    explicit = bool(env_url or env_pgdb)

    dbname, source = resolve_session_dbname()

    if not explicit:
        # 没有显式库变量**也不再默认放行**（卡 t_a91b7b6e）：判据仍是「实际生效的 DSN」。
        # 本机 .env 就指着生产库，`pytest tests/` 会静默连生产 —— 那是把测试当生产写入器。
        # 真正的裸跑（无 .env、面板包不可用、PG* 也没配）解析结果仍是 None → 放行，
        # 这是 t_7a309fca 明确要求的 CI 语义，不能误伤。
        if dbname is None:
            return None
        if allowed_session_dbname(dbname):
            return None
        return (
            f"[conftest] 拒绝进入测试会话：没有显式库变量，实际生效的库是 {dbname!r}"
            f"（来自「{source}」）。生产库不能当测试靶子 —— 请把 DATABASE_URL 指到一次性库"
            "（CI 里由 scripts/ci/alloc_sandbox.py 现建现灌；本机可用 tests/db_isolation 的"
            " alloc_db_name），或改掉 .env 里这条默认值。"
        )

    shapes = (f"一次性测试库形态（{TEST_DB_PREFIX}<UTC时间戳>_<pid>[_tag]）"
              f"，也不是卡归属形态（inspiration_<中段>_t<hex>）")

    if dbname is None:
        if env_url:
            return (
                "[conftest] 拒绝进入测试会话：显式设置的 DATABASE_URL 解析不出库名，"
                "无法确认它连的是不是生产库。请把它写成 postgresql://…/<库名> 或 "
                "unset 掉它再只留 PGDATABASE=<一次性库名>。"
            )
        # 只有 PGDATABASE 且 DSN 解析不出（无 .env / 面板包不可用）→ 旧口径原样保留
        if not allowed_session_dbname(env_pgdb):
            return (
                f"[conftest] 拒绝 PGDATABASE={env_pgdb!r}：不是{shapes}。"
                "生产库名不允许进入测试会话。"
            )
        return None

    if allowed_session_dbname(dbname):
        # 新判据（实际生效的 DSN）通过了；但**旧口径原样保留**：PGDATABASE 显式设成
        # 非放行形态时照旧拒 —— 有些脚本/夹具直接读 PGDATABASE 而不是 DSN，
        # 让生产库名出现在测试会话里本身就是隐患（边界：不改已有两类形态判定）。
        if env_pgdb and not allowed_session_dbname(env_pgdb):
            return (
                f"[conftest] 拒绝 PGDATABASE={env_pgdb!r}：不是{shapes}。"
                f"（实际生效的库 {dbname!r} 虽然放行，但 PGDATABASE 会被直接读它的"
                f"脚本/夹具当真。）生产库名不允许出现在测试会话里。"
            )
        return None

    hint = ""
    if env_pgdb and env_pgdb != dbname:
        hint = (f" 你设的 PGDATABASE={env_pgdb!r} 已被「{source}」压过、不生效 —— "
                "这正是「以为隔离了、其实连生产」的那条路。")
    return (
        f"[conftest] 拒绝进入测试会话：实际生效的库是 {dbname!r}（来自「{source}」），"
        f"既不是{shapes}。生产库名不允许进入测试会话。{hint}"
        f" 修法（二选一）：把「{source}」指向一次性库；或 unset 掉它、只留 "
        f"PGDATABASE=<一次性库名>。"
    )


def sanitise_tag(tag: str) -> str:
    """把语义后缀收成 PG 标识符安全的形态：小写、只留 [a-z0-9]、必须以字母开头。

    归因用（``_queue`` / ``_mig`` / ``_t7a``）；长度上限 12 字节，剩下的留给 63 字节裁剪。
    """
    cleaned = re.sub(r"[^a-z0-9]", "", (tag or "").lower())
    if not cleaned:
        return "x"
    if not cleaned[0].isalpha():
        cleaned = "t" + cleaned
    return cleaned[:12]


def alloc_db_name(tag: str = "", *, honour_env: bool = True,
                  stamp: str | None = None) -> str:
    """一次性库名的**唯一分配器**（脚本层与测试层都走这里；卡 t_e08c6b66）。

    形态：``inspiration_test_<UTC时间戳>Z_<pid>[_<tag>]``，产出前**当场自检**：
    不满足 ``DISPOSABLE_RE`` 或落在保护名单里 → 抛 ProtectedDBError。
    自检不是形式主义 —— 「分配器造得出来、闸门删不掉」正是这次 5 个漏库的共同根因。

    * ``honour_env=True``（默认）：``INSP_TEST_DB`` 可显式指定**会话共享**库名，
      被强设的名字同样要过闸（``INSP_TEST_DB=inspiration`` 当场拒）；
    * ``honour_env=False``：永远现造一个新名字（脚本/CI 分配专用库时用，
      ``alloc_run_db_name()`` 就是这个口径），不受环境变量影响。
    * ``tag``：带 tag 时**不读 env**（env 钉的是会话共享库，自带 schema 的模块复用它
      会和别的模块互踩）。
    * ``stamp``：只给测试注入固定时间戳用（正常路径留空 = 当前 UTC）。
    """
    forced = (os.environ.get("INSP_TEST_DB") or "").strip() if honour_env else ""
    if forced and not tag:
        assert_disposable(forced, "把 INSP_TEST_DB 认领为本次测试库")
        return forced

    ts = stamp or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    base = f"{TEST_DB_PREFIX}{ts}_{os.getpid()}"
    if len(base.encode()) > MAX_IDENT_BYTES:      # 超长名字建不出来，也匹配不上形态
        base = base[:MAX_IDENT_BYTES].rstrip("_")
    name = base
    if tag:
        room = MAX_IDENT_BYTES - len(base.encode()) - 1
        if room >= 1:
            name = f"{base}_{sanitise_tag(tag)[:room]}"
    if not DISPOSABLE_RE.fullmatch(name) or name in PROTECTED_DB_NAMES:
        raise ProtectedDBError(
            f"分配器产出的名字不符合一次性形态（闸门认不下来就等于永久泄漏）：{name!r}")
    return name


def alloc_run_db_name(tag: str = "") -> str:
    """本次运行的一次性基名：``inspiration_test_<UTCts>Z_<pid>[_<tag>]``（不读 env）。

    与 ``alloc_db_name()`` 同一份实现 —— 只是强制 ``honour_env=False``，
    让脚本/CI 永远拿到「这次运行专属」的名字，不会被环境里的共享库名带偏。
    """
    return alloc_db_name(tag, honour_env=False)


def card_id() -> str:
    """当前卡号（归因用）：dispatcher 注入的 HERMES_KANBAN_TASK 优先，其次
    INSP_CARD_ID，再退到进程号 —— 审计里绝不允许出现空归属。"""
    return (os.environ.get("HERMES_KANBAN_TASK")
            or os.environ.get("INSP_CARD_ID")
            or f"pid-{os.getpid()}")


def assert_disposable(name: str, action: str) -> None:
    """破坏性动作的前置硬闸：非一次性形态（或受保护名）直接抛 ProtectedDBError。"""
    if name in PROTECTED_DB_NAMES:
        raise ProtectedDBError(
            f"拒绝{action}：{name!r} 是受保护库名（生产/历史遗留），"
            f"本闸门只认 {TEST_DB_PREFIX}<UTC时间戳>_<pid>[_tag] 的一次性形态")
    if not is_disposable(name):
        raise ProtectedDBError(
            f"拒绝{action}：{name!r} 不是一次性测试库形态；"
            f"演练/恢复请用 {TEST_DB_PREFIX}* 影子库，或人确认后手动操作")


def audit_log_path() -> Path:
    raw = os.environ.get("INSP_DB_AUDIT", "").strip()
    return Path(raw) if raw else REPO_ROOT / "var" / "log" / "db_guard_audit.jsonl"


def audit(action: str, dbname: str, **fields) -> dict:
    """写一行审计并回显 —— 留痕是闸门的一部分，不是可选装饰。

    约定字段：action（create/drop/refuse/sweep…）、dbname、card、pid、ts。
    绝不写入任何口令/完整 DSN（规则：token 永不进日志）。
    """
    rec = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "action": action,
        "dbname": dbname,
        "card": card_id(),
        "pid": os.getpid(),
    }
    for k, v in fields.items():
        if v is not None:
            rec[k] = v
    path = audit_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as exc:  # 审计写不进 ≠ 放行；但对只读的拒绝路径只降级为 stderr 告警
        print(f"[db_guard] ⚠ 审计日志写入失败（{path}）：{type(exc).__name__}: {exc}",
              file=sys.stderr)
    print(f"[db_guard] audit action={action} db={dbname} card={rec['card']} "
          + " ".join(f"{k}={v}" for k, v in fields.items() if v is not None),
          flush=True)
    return rec
