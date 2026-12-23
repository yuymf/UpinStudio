"""media.py — 原片的统一解析层（热层本地 / 冷层夸克经 AList）。

## 为什么需要这一层

改造前全站只有一条假设：`assets.local_path` 是一个**本地绝对路径**，直接 `open()` 就能读。
原片一旦上传冷存、删掉本地副本，这条假设就崩了 —— whisper / BGM 识曲 / 工作台播放 /
EDL 导出 / 拆镜会全部 404，而且报错五花八门（`FileNotFoundError`、ffmpeg
`No such file or directory`、`video_file_missing`），排障时根本看不出是「冷存」造成的。

所以规定：**任何要读原片字节的地方，只许调用 `resolve_media()`**，禁止再拼 `local_path`。
返回的 `MediaHandle` 把「在哪一层、怎么读、读完怎么释放」封装起来：

* 热层（`storage_tier='local'` 或本地还留着热副本）→ `materialize()` 直接给本地路径，零网络；
* 冷层（`storage_tier='remote'`）→ `materialize()` 走 AList WebDAV（rclone）落到缓存目录，
  断点重下 + flock 去重 + LRU 上限；`open_stream()` 走 `rclone cat --offset/--count`
  直接吐 Range 字节，给面板 `/media/{id}` 做拖动播放，不用整片落地。

## 为什么不直接在 panel 里调 AList HTTP API

1. 凭据只有一份（`~/.config/rclone/rclone.conf` 里的 webdav remote），面板代码里不出现 token；
2. rclone 自带重试、断点续传、限速与 size 校验，比手写 HTTP 客户端可靠；
3. `rclone cat --offset/--count` 实测 1MB 取数 0.4s，做 Range 播放够用。

## 语义边界

* `storage_tier='remote'` 但 `remote_verified_at IS NULL` → 视为**未校验**，拒绝读取（宁可不播，
  也不要把一个可能损坏的远端文件当成原片喂给 whisper / 拆镜）；
* `storage_tier='purged'`（本地已清 + 远端不可用）→ 抛 `MediaUnavailable`，带人话原因；
* 本地文件缺失但远端已校验（例如上传成功、DB 更新后进程被杀）→ 自动回落远端，不 404。
"""

from __future__ import annotations

import datetime as _dt
import fcntl
import hashlib
import os
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping
from urllib.parse import quote

from . import config

#: 读字节时的默认分块（1 MiB）
STREAM_CHUNK = 1024 * 1024

#: rclone 单次调用超时（秒）。冷层取数是网络操作，给足；但必须有时限，不能挂死面板。
RCLONE_TIMEOUT = int(os.environ.get("INSP_RCLONE_TIMEOUT", "600"))


class MediaUnavailable(RuntimeError):
    """原片在本地与远端都取不到（或远端未校验）。"""

    def __init__(self, message: str, *, asset_id: int | None = None, tier: str | None = None):
        super().__init__(message)
        self.asset_id = asset_id
        self.tier = tier


class RemoteError(RuntimeError):
    """rclone / AList 调用失败（网络、鉴权、文件不存在等）。"""


# --------------------------------------------------------------------------- #
# 路径换算
# --------------------------------------------------------------------------- #


def remote_rel(remote_path: str) -> str:
    """AList 逻辑路径 → rclone remote 相对路径。

    `/夸克网盘/素材/视频/a.mp4` → `素材/视频/a.mp4`
    已经是相对路径（`素材/视频/a.mp4`）则原样返回。挂载点名不参与 rclone 寻址。
    """
    p = (remote_path or "").strip()
    if not p:
        raise ValueError("empty remote path")
    mount = config.ALIST_MOUNT.rstrip("/")
    if mount and p == mount:
        return ""
    if mount and p.startswith(mount + "/"):
        return p[len(mount) + 1 :]
    return p.lstrip("/")


def remote_abs(rel: str) -> str:
    """rclone 相对路径 → AList 逻辑路径（落库用，人工在 AList 界面可直接定位）。"""
    mount = config.ALIST_MOUNT.rstrip("/")
    return f"{mount}/{remote_rel(rel)}" if mount else "/" + remote_rel(rel)


def dav_url(remote_path: str) -> str:
    """AList `/dav` 直链（**不含凭据**，每段单独转义，中文目录名可直接粘进浏览器）。

    注意 1：`/dav/` 的根下是**存储挂载点**（`夸克网盘`、`magpie`…），所以 URL 必须带
    `config.ALIST_MOUNT` 这一段 —— 少了它就是 404（踩过一次：rclone 的 remote 根
    已经含挂载点，容易把 `remote_rel` 的结果直接拼到 `/dav` 后面）。

    注意 2：这个字符串会进 `/api/assets/{id}/workbench` 的 JSON 与页面，
    **绝不能内嵌 `user:pass@`** —— 那等于把 WebDAV 口令发给每一个能打开面板的浏览器、
    agent 上下文和日志采集器。需要带鉴权的直链时用 `dav_url_with_auth()`（服务端专用）。
    """
    p = remote_abs(remote_path)  # /夸克网盘/素材/视频/...
    quoted = "/".join(quote(part) for part in p.split("/") if part)
    return f"{config.ALIST_DAV_BASE.rstrip('/')}/{quoted}"


def dav_url_with_auth(remote_path: str) -> str:
    """带 basic auth 的 `/dav` 直链，**仅供服务端/运维 curl 使用**。

    禁止出现在任何 HTTP 响应体、日志或前端。凭据缺失时退化成 `dav_url()`。
    """
    base = dav_url(remote_path)
    user, pwd = config.ALIST_DAV_USER, config.ALIST_DAV_PASS
    if not (user and pwd):
        return base
    scheme, _, rest = base.partition("://")
    if not rest:
        return base
    auth = f"{quote(user, safe='')}:{quote(pwd, safe='')}"
    return f"{scheme}://{auth}@{rest}"


def dav_auth_header() -> dict[str, str]:
    """`/dav` 请求头（供面板内代理下载用；不在 URL 里暴露凭据）。"""
    user, pwd = config.ALIST_DAV_USER, config.ALIST_DAV_PASS
    if not (user and pwd):
        return {}
    import base64

    token = base64.b64encode(f"{user}:{pwd}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _remote_target(rel: str) -> str:
    """rclone 目标串：`quark:素材/视频/a.mp4`。"""
    return f"{config.ALIST_REMOTE}:{remote_rel(rel)}"


# --------------------------------------------------------------------------- #
# 缓存（冷层按需落地）
# --------------------------------------------------------------------------- #

_CACHE_LOCK = threading.Lock()


def cache_path_for(asset_id: int, remote_path: str) -> Path:
    """缓存文件落点：`<cache>/<asset_id>/<basename>`（按资产分目录，便于整目录清理）。"""
    name = Path(remote_rel(remote_path)).name or f"asset-{asset_id}.mp4"
    return Path(config.REMOTE_CACHE_ROOT) / str(int(asset_id)) / name


def prune_cache(max_bytes: int | None = None, *, keep: Path | None = None) -> list[Path]:
    """按「最久未使用」把缓存压回上限以内。返回被删掉的文件。

    用 mtime 而不是 atime 当 LRU 依据：Linux 默认 relatime，atime 更新不可靠；
    `materialize()` 每次命中都会 `os.utime` 刷新 mtime，等价于「用过」。
    """
    root = Path(config.REMOTE_CACHE_ROOT)
    if not root.is_dir():
        return []
    limit = config.REMOTE_CACHE_MAX_BYTES if max_bytes is None else int(max_bytes)
    files: list[tuple[float, int, Path]] = []
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix == ".lock":
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, p))
    total = sum(size for _, size, _ in files)
    if total <= limit:
        return []
    removed: list[Path] = []
    keep_resolved = keep.resolve() if keep else None
    for _, size, p in sorted(files):  # 最旧的先走
        if keep_resolved is not None and p.resolve() == keep_resolved:
            continue
        try:
            p.unlink()
            removed.append(p)
            total -= size
        except OSError:
            continue
        if total <= limit:
            break
    return removed


@contextmanager
def _flock(path: Path):
    """同资产并发落地/上传的互斥（跨进程）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


# --------------------------------------------------------------------------- #
# MediaHandle
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class MediaHandle:
    """一条资产的媒体句柄。字段全部来自 `assets` 行，不持有连接。"""

    asset_id: int
    tier: str
    local_path: Path | None = None
    remote_path: str | None = None
    remote_size: int | None = None
    remote_verified_at: _dt.datetime | None = None

    # ---- 判定 ---------------------------------------------------------- #

    @property
    def has_local(self) -> bool:
        return self.local_path is not None and self.local_path.is_file()

    @property
    def has_remote(self) -> bool:
        return bool(self.remote_path) and self.remote_verified_at is not None

    @property
    def effective_tier(self) -> str:
        """实际读数据的层：本地还在就是 local（零网络），否则 remote。"""
        return "local" if self.has_local else "remote"

    @property
    def remote_rel(self) -> str | None:
        return remote_rel(self.remote_path) if self.remote_path else None

    @property
    def dav_url(self) -> str | None:
        return dav_url(self.remote_path) if self.remote_path else None

    # ---- 读 ------------------------------------------------------------ #

    def materialize(self, *, timeout: int | None = None) -> Path:
        """保证本地有一份可读文件并返回路径（本地热副本优先，其次远端落地）。"""
        if self.has_local:
            assert self.local_path is not None
            try:
                os.utime(self.local_path)  # LRU 标记
            except OSError:
                pass
            return self.local_path

        if not self.remote_path:
            raise MediaUnavailable(
                f"资产 #{self.asset_id} 既无本地原片也无远端路径（tier={self.tier}）",
                asset_id=self.asset_id, tier=self.tier,
            )
        if self.remote_verified_at is None:
            raise MediaUnavailable(
                f"资产 #{self.asset_id} 的远端副本未通过校验（remote_verified_at 为空），"
                f"拒绝把它当成原片使用",
                asset_id=self.asset_id, tier=self.tier,
            )

        dest = cache_path_for(self.asset_id, self.remote_path)
        with _flock(dest.with_suffix(dest.suffix + ".lock")):
            if dest.is_file():
                size = dest.stat().st_size
                if self.remote_size is None or size == int(self.remote_size):
                    os.utime(dest)
                    return dest
                dest.unlink(missing_ok=True)  # 残缺缓存，重下

            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".part")
            tmp.unlink(missing_ok=True)
            cmd = [
                "rclone", "copyto", _remote_target(self.remote_path), str(tmp),
                "--stats-one-line", "--stats", "30s",
            ]
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout or RCLONE_TIMEOUT,
            )
            if proc.returncode != 0 or not tmp.is_file():
                tmp.unlink(missing_ok=True)
                raise RemoteError(
                    f"rclone 下载资产 #{self.asset_id} 失败 rc={proc.returncode}: "
                    f"{(proc.stderr or '').strip()[:300]}"
                )
            if self.remote_size is not None and tmp.stat().st_size != int(self.remote_size):
                got = tmp.stat().st_size
                tmp.unlink(missing_ok=True)
                raise RemoteError(
                    f"资产 #{self.asset_id} 落地大小不符：期望 {self.remote_size} 实得 {got}"
                )
            os.replace(tmp, dest)
            os.utime(dest)
        prune_cache(keep=dest)
        return dest

    def open_stream(self, offset: int = 0, length: int | None = None) -> Iterator[bytes]:
        """按 Range 吐字节（本地直接读文件，远端走 `rclone cat --offset/--count`）。"""
        if self.has_local:
            assert self.local_path is not None
            with open(self.local_path, "rb") as fh:
                fh.seek(max(0, int(offset)))
                remaining = length
                while True:
                    want = STREAM_CHUNK if remaining is None else min(STREAM_CHUNK, remaining)
                    if want <= 0:
                        return
                    chunk = fh.read(want)
                    if not chunk:
                        return
                    if remaining is not None:
                        remaining -= len(chunk)
                    yield chunk
            return

        if not self.remote_path:
            raise MediaUnavailable(
                f"资产 #{self.asset_id} 无任何可读副本", asset_id=self.asset_id, tier=self.tier
            )
        cmd = ["rclone", "cat", _remote_target(self.remote_path), "--offset", str(max(0, int(offset)))]
        if length is not None:
            cmd += ["--count", str(max(0, int(length)))]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        finished = False
        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(STREAM_CHUNK)
                if not chunk:
                    break
                yield chunk
            finished = True
        finally:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:  # pragma: no cover - 只在 rclone 卡死时
                proc.kill()
        if finished:
            err = b""
            try:
                if proc.stderr is not None:
                    err = proc.stderr.read() or b""
            except Exception:  # noqa: BLE001
                pass
            if proc.returncode not in (0, None):
                raise RemoteError(
                    f"rclone cat 资产 #{self.asset_id} 失败 rc={proc.returncode}: "
                    f"{err.decode('utf-8', 'replace')[:300]}"
                )

    # ---- 展示 ---------------------------------------------------------- #

    def describe(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "tier": self.tier,
            "effective_tier": self.effective_tier,
            "has_local": self.has_local,
            "remote_path": self.remote_path,
            "remote_size": self.remote_size,
            "remote_verified_at": (
                self.remote_verified_at.isoformat() if self.remote_verified_at else None
            ),
            "dav_url": self.dav_url,
        }


# --------------------------------------------------------------------------- #
# 解析入口
# --------------------------------------------------------------------------- #


def resolve_media(row: Mapping[str, Any] | Any) -> MediaHandle:
    """`assets` 行 → `MediaHandle`。

    入参接受 dict 行（psycopg dict_row）或任何支持 `.get` 的映射；不查库、不联网。
    """
    if row is None:
        raise MediaUnavailable("asset row is None")
    asset_id_raw = row.get("id") if hasattr(row, "get") else None
    if asset_id_raw is None:
        asset_id_raw = row.get("asset_id") if hasattr(row, "get") else None
    if asset_id_raw is None:
        raise MediaUnavailable("asset row 缺少 id")
    asset_id = int(asset_id_raw)

    tier = (row.get("storage_tier") or "local") if hasattr(row, "get") else "local"
    local_raw = row.get("local_path") if hasattr(row, "get") else None
    remote_path = row.get("remote_path") if hasattr(row, "get") else None
    remote_size = row.get("remote_size") if hasattr(row, "get") else None
    verified = row.get("remote_verified_at") if hasattr(row, "get") else None

    local = Path(str(local_raw)) if local_raw else None
    if local is not None and not local.is_file():
        local = None

    handle = MediaHandle(
        asset_id=asset_id,
        tier=str(tier),
        local_path=local,
        remote_path=str(remote_path) if remote_path else None,
        remote_size=int(remote_size) if remote_size is not None else None,
        remote_verified_at=verified if isinstance(verified, _dt.datetime) else None,
    )

    if handle.has_local or handle.has_remote:
        return handle

    if handle.tier == "purged":
        raise MediaUnavailable(
            f"资产 #{asset_id} 已被标记为 purged（本地已清且远端不可用），需重新上传后校验",
            asset_id=asset_id, tier="purged",
        )
    if handle.remote_path and handle.remote_verified_at is None:
        raise MediaUnavailable(
            f"资产 #{asset_id} 远端副本未校验（remote_verified_at 为空），拒绝使用",
            asset_id=asset_id, tier=handle.tier,
        )
    raise MediaUnavailable(
        f"资产 #{asset_id} 原片缺失：local_path 不存在且没有可用的远端副本（tier={tier}）",
        asset_id=asset_id, tier=str(tier),
    )


def resolve_asset(asset_id: int) -> MediaHandle:
    """按 id 查库并解析（读取路径的唯一推荐入口）。"""
    from . import db  # 延迟导入：db 反过来要用本模块，避免循环

    row = db.get_asset(int(asset_id))
    if not row:
        raise MediaUnavailable(f"资产 #{asset_id} 不存在", asset_id=int(asset_id))
    return resolve_media(row)


def local_source(asset_id: int, *, timeout: int | None = None) -> Path:
    """脚本用便捷入口：拿到一条可被 ffmpeg / whisper 直接读的本地路径。"""
    return resolve_asset(asset_id).materialize(timeout=timeout)


def sha256_head(path: Path | str, nbytes: int) -> str:
    """前 nbytes 的 sha256（上传校验用；小于 nbytes 的文件即全量哈希）。"""
    h = hashlib.sha256()
    remaining = int(nbytes)
    with open(path, "rb") as fh:
        while remaining > 0:
            chunk = fh.read(min(STREAM_CHUNK, remaining))
            if not chunk:
                break
            h.update(chunk)
            remaining -= len(chunk)
    return h.hexdigest()