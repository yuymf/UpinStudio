"""系统信息快照 —— 账户页 / 设置页的真实数据源（卡 t_3facc3f3）。

设计约束，一条都不许松：

1. **每一项都来自真实来源**：环境变量 / 构建产物 / `.git` / 进程自身 / DB / `disk_usage`。
   取不到就是 `None` 并记进 `unavailable[]`，**绝不编造一个「看起来合理」的值**
   （`git_commit` 编错了，用户排障时会照着错的 commit 去找代码）。
2. **只读**：不写文件、不建表、不改 env、不碰任何写入路径。
3. **不泄露凭据**：`db_size_bytes` 只回整数，库名/用户名/连接串一律不出现在响应里。
4. **降级不抛**：单个字段取不到（DB 挂了、盘没挂上、`.git` 不在）只让那个字段变 null，
   接口仍然 200 —— 设置页半屏能看，比整页 500 有用。

`STARTED_AT` 在模块加载时取一次：uvicorn 每个 worker 进程各加载一次，所以
`uptime_seconds` 是「本进程活了多久」，不是「服务首次部署时间」。多 worker 部署时
各 worker 差几秒，这是诚实的值；要真实部署时间必须注入 `BUILD_TIME`。
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from . import config, db, local_import

#: 本进程启动时刻（模块加载 ≈ 进程启动）。所有 uptime 以此为准。
STARTED_AT: float = time.time()

#: 构建信息候选文件（容器里是 `/app/BUILD_INFO`，宿主机部署放在仓根）。
BUILD_INFO_PATHS: tuple[Path, ...] = (Path("/app/BUILD_INFO"), config.REPO_ROOT / "BUILD_INFO")

#: `BUILD_INFO` 里认这几个键（JSON 与 `k=v` 两种写法都收）
_COMMIT_KEYS = ("git_commit", "commit", "sha", "BUILD_COMMIT", "GIT_COMMIT")
_BUILD_TIME_KEYS = ("build_time", "built_at", "time", "BUILD_TIME", "BUILT_AT")

#: 完整 git sha 长度（短 sha 不被当成 commit：无法与 `git rev-parse` 核对）
_GIT_SHA_LEN = 40


# --------------------------------------------------------------------------- #
# 构建信息：env → BUILD_INFO → .git
# --------------------------------------------------------------------------- #

def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _read_build_info() -> dict[str, str]:
    """读 `BUILD_INFO`（JSON 或 `k=v` 行）。文件不存在/读不动/格式怪 → 空 dict。"""
    merged: dict[str, str] = {}
    for path in BUILD_INFO_PATHS:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        stripped = text.strip()
        if not stripped:
            continue
        # 先按 JSON 试；不是 JSON 就按 `k=v` 逐行读
        try:
            loaded = json.loads(stripped)
        except ValueError:
            loaded = None
        if isinstance(loaded, dict):
            for key, value in loaded.items():
                if isinstance(value, (str, int, float)) and str(value).strip():
                    merged.setdefault(str(key), str(value).strip())
        else:
            for raw in stripped.splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                value = value.strip().strip("\"'")
                if key.strip() and value:
                    merged.setdefault(key.strip(), value)
    return merged


def _first_key(mapping: dict[str, str], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = (mapping.get(key) or "").strip()
        if value:
            return value
    return None


def _resolve_gitdir(dot_git: Path) -> Path | None:
    """`.git` 可能是目录，也可能是指向真实 gitdir 的文本文件（worktree / submodule）。"""
    try:
        if dot_git.is_dir():
            return dot_git
        if dot_git.is_file():
            text = dot_git.read_text(encoding="utf-8").strip()
            if text.startswith("gitdir:"):
                target = Path(text[len("gitdir:") :].strip())
                if not target.is_absolute():
                    target = (dot_git.parent / target).resolve()
                if target.is_dir():
                    return target
    except OSError:
        return None
    return None


def _git_dir() -> Path | None:
    """从仓根向上找 `.git`（最多 10 层；**不越过 `$HOME`，也不进隐藏目录**）。

    为什么向上找：本仓把素材台放在 `apps/creative/inspiration-hub/` 子目录里，真正的
    `.git` 在祖先目录；只看 `REPO_ROOT/.git` 会让宿主机部署永远拿不到 commit。

    为什么设边界：向上找很容易认错仓库（实测把素材台解到某个 dotfiles 备份仓下面时，会认领到
    dotfiles / 备份仓的 commit）。**报一个错的 commit 比报 null 更坏** —— 用户会照着错的
    sha 去查代码。所以隐藏目录一律不认，`$HOME` 之上不看；找不到就 null。
    """
    home = Path.home()
    current = config.REPO_ROOT
    for _ in range(10):
        if current != home and current.name.startswith("."):
            return None
        found = _resolve_gitdir(current / ".git")
        if found is not None:
            return found
        if current == home or current.parent == current:
            return None
        current = current.parent
    return None


def _git_commit() -> str | None:
    """从 `.git` 解析当前 HEAD 指向的完整 sha。解析不出来 → None（不猜）。

    三种形状都要认：松散 ref（`refs/heads/x` 文件）、packed-refs、以及 HEAD 直接是 sha
    （detached HEAD —— 构建机与 CI 镜像里很常见）。
    """
    git_dir = _git_dir()
    if git_dir is None:
        return None
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not head:
        return None
    if head.startswith("ref:"):
        ref = head[len("ref:") :].strip()
        ref_file = git_dir / ref
        try:
            sha = ref_file.read_text(encoding="utf-8").strip()
        except OSError:
            sha = ""
        if not sha:
            # packed-refs 兜底：`<sha> refs/heads/x`
            try:
                packed = (git_dir / "packed-refs").read_text(encoding="utf-8")
            except OSError:
                return None
            for line in packed.splitlines():
                line = line.strip()
                if not line or line.startswith("#") or line.startswith("^"):
                    continue
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    sha = parts[0]
                    break
        candidate = sha
    else:
        candidate = head
    candidate = candidate.strip().lower()
    if len(candidate) != _GIT_SHA_LEN or any(c not in "0123456789abcdef" for c in candidate):
        return None
    return candidate


def git_commit() -> str | None:
    """优先 env `BUILD_COMMIT`，其次 `BUILD_INFO`，最后仓根 `.git`。都取不到 → None。

    容器镜像里通常没有 `.git`，运维也没注入 `BUILD_COMMIT` —— 那种情况下这个字段就该是
    null（前端显示「未注入」），不许拿别的版本号凑数。
    """
    env_value = _env("BUILD_COMMIT")
    if env_value:
        return env_value
    from_file = _first_key(_read_build_info(), _COMMIT_KEYS)
    if from_file:
        return from_file
    return _git_commit()


def build_time() -> str | None:
    """构建时间：env `BUILD_TIME` → `BUILD_INFO`。`.git` 推不出构建时间，所以没有就 null。"""
    env_value = _env("BUILD_TIME")
    if env_value:
        return env_value
    return _first_key(_read_build_info(), _BUILD_TIME_KEYS)


# --------------------------------------------------------------------------- #
# 运行时探针（每个都可能失败，调用方统一降级）
# --------------------------------------------------------------------------- #

def edition() -> str | None:
    """`lite` / `full` —— 与 `/api/capabilities` 同源，避免两处口径分叉。"""
    value = local_import.capabilities().get("edition")
    return str(value) if value else None


def containerized() -> bool:
    """是否跑在容器里（决定路径是否只是容器内视角）。"""
    if _env("INSP_CONTAINER").lower() in {"1", "true", "yes"}:
        return True
    return Path("/.dockerenv").exists()


def disk_usage() -> tuple[int, int] | None:
    """数据盘 `(total, free)` 字节数。盘没挂上 → None（不拿别的分区的数字冒充）。"""
    usage = shutil.disk_usage(config.DATA_MOUNT)
    return int(usage.total), int(usage.free)


def counters() -> dict[str, int]:
    """`{db_size_bytes, assets, shots}` —— 一条 SQL 拿齐，见 `db.system_counters()`。"""
    row = db.system_counters()
    return {
        "db_size_bytes": row["db_size_bytes"],
        "assets": row["total_assets"],
        "shots": row["total_shots"],
    }


def _abspath(path: Path) -> str:
    """绝对路径（配置给相对路径时按当前工作目录解析，不让前端拿到非绝对路径）。"""
    return str(path if path.is_absolute() else path.resolve())


# --------------------------------------------------------------------------- #
# 快照
# --------------------------------------------------------------------------- #

def _try(getter: Callable[[], Any]) -> tuple[bool, Any]:
    """安全取数：`(是否取到, 值)`。抛异常/取到 None 都算「没取到」。

    **降级契约**：任何取数失败只影响这一个字段，绝不让接口 500。
    """
    try:
        value = getter()
    except Exception:  # noqa: BLE001 - 上面那句就是理由
        return False, None
    if value is None:
        return False, None
    return True, value


def snapshot(now: float | None = None) -> dict[str, Any]:
    """组装 `/api/system/info` 的响应体。

    `unavailable` 里列的是**本进程此刻取不到真实值**的字段名；调用方（前端）对这些字段
    必须显示「未提供」而不是参与任何计算。
    """
    current = time.time() if now is None else now
    payload: dict[str, Any] = {}
    unavailable: list[str] = []

    def put(key: str, getter: Callable[[], Any]) -> Any:
        ok, value = _try(getter)
        payload[key] = value if ok else None
        if not ok:
            unavailable.append(key)
        return value if ok else None

    put("version", lambda: config.VERSION or None)
    put("git_commit", git_commit)
    put("build_time", build_time)
    put("edition", edition)
    put("python", platform.python_version)
    payload["started_at"] = STARTED_AT
    payload["uptime_seconds"] = max(0, int(current - STARTED_AT))

    # 一条 SQL 同时给库体积与两张表行数：只查一次，口径必然一致
    ok_db, row = _try(counters)
    payload["db_size_bytes"] = row["db_size_bytes"] if ok_db else None
    payload["counts"] = (
        {"assets": row["assets"], "shots": row["shots"]} if ok_db else None
    )
    if not ok_db:
        unavailable.extend(["db_size_bytes", "counts"])

    disk = _try(disk_usage)[1]
    if disk is None:
        payload["disk_total_bytes"] = None
        payload["disk_free_bytes"] = None
        unavailable.extend(["disk_total_bytes", "disk_free_bytes"])
    else:
        payload["disk_total_bytes"], payload["disk_free_bytes"] = disk

    # 路径是自托管用户自己机器上的目录，显示出来是合理的（不是凭据）
    put("data_dir", lambda: _abspath(config.DATA_ROOT))
    put("incoming_dir", lambda: _abspath(config.INCOMING_DIR))

    in_container = _try(containerized)[1] is True
    payload["container"] = in_container
    payload["note"] = (
        "data_dir / incoming_dir 是容器内路径；宿主机真实路径取决于挂载配置"
        if in_container
        else None
    )
    payload["unavailable"] = sorted(unavailable)
    return payload
