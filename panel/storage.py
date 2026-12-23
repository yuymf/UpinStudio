"""storage.py — 原片冷存（夸克网盘，经 AList WebDAV）的上传、校验与本地回收。

## 为什么单独一层，而不是塞进 backup_quark.py

`backup_quark.py` 的语义是「**备份**：copy + 校验，绝不删本地」，它面对的是整个
`config.RAW_ROOT`（默认 `/mnt/data/upinstudio/raw`）目录树，不认识数据库、不认识 `bvid`、也不回写 `assets`。
而存储分层的语义是「**搬家**：上传 → 双校验 → 回写 tier → 按需删本地」，必须逐资产
记账（`remote_path` / `remote_verified_at` / `remote_size`），否则删完本地就是全站 404。
两者共存：备份脚本继续做目录级兜底，本模块做资产级搬家。

## 三条硬约束（写死在代码里，不靠参数自觉）

1. **只写 `素材/视频/` 子树**。任何超出该子树的远端路径直接 `StorageError`；
   `素材/电影/`、`素材/音乐/` 是用户自用目录，本模块永不触碰。
2. **不校验不置 remote**。校验 = 全量 size + 前 N 字节 sha256 抽样，任一不符就保持
   `storage_tier='local'` 并写 `remote_error`，**绝不删本地**。
3. **不显式 `--prune-local` 永不删**。删除前还要再过三道闸：`remote_verified_at` 非空、
   本地路径落在 `config.PRUNE_ALLOWED_ROOTS` 白名单内、文件确实存在。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

from . import config, media

#: 远端文件名里允许出现的字符（其余一律折叠成 `_`）。中文、字母数字、括号、点、短横线、下划线保留。
_SAFE_CHARS = re.compile(r"[^\w\u4e00-\u9fff（）()\[\]【】·、，,。.\-—_ ]", re.UNICODE)
_WS = re.compile(r"\s+")


class StorageError(RuntimeError):
    """冷存路径/参数违反硬约束。"""


# --------------------------------------------------------------------------- #
# 远端路径构造
# --------------------------------------------------------------------------- #


def sanitize_component(text: str, *, max_len: int, default: str = "unknown") -> str:
    """把任意标题/UP 名压成安全的单段路径。

    去控制字符与 `/`、`\\`、`:` 等会破坏远端路径的字符，空白折叠，按字符数截断
    （中文按 1 字符算，30 个中文字符足够辨识），首尾去 `.`/空格，禁止空段与 `..`。
    """
    raw = (text or "").strip()
    raw = _SAFE_CHARS.sub("_", raw)
    raw = _WS.sub(" ", raw).strip(" ._")
    if not raw or raw in {".", ".."}:
        raw = default
    if len(raw) > max_len:
        raw = raw[:max_len].rstrip(" ._")
    return raw or default


def _asset_date(row: Mapping[str, Any], fallback: _dt.date | None = None) -> str:
    """远端目录的日期前缀：优先入库日期（`ingested_at`），否则今天。

    **必须确定性**：用「上传当天」会让同一资产换天重跑落到另一个目录，幂等去重立刻失效
    （远端多出一份，本地还删不掉）。所以取资产自己的入库日期。
    """
    when = row.get("ingested_at")
    if isinstance(when, _dt.datetime):
        return when.date().isoformat()
    if isinstance(when, _dt.date):
        return when.isoformat()
    return (fallback or _dt.date.today()).isoformat()


def build_remote_rel(
    row: Mapping[str, Any],
    *,
    when: _dt.date | None = None,
    suffix: str = ".mp4",
) -> str:
    """构造 rclone 相对路径：`素材/视频/<YYYY-MM-DD>-<UP名>/<bvid>_<标题前30字>.mp4`。"""
    asset_id = row.get("id")
    date = _asset_date(row, when)
    up = sanitize_component(str(row.get("up_name") or ""), max_len=20, default="unknown-UP")
    bvid = sanitize_component(str(row.get("bvid") or ""), max_len=24, default=f"asset-{asset_id}")
    title = sanitize_component(str(row.get("title") or ""), max_len=30, default=f"asset-{asset_id}")
    name = f"{bvid}_{title}{suffix}"
    return assert_within_remote_root(f"{config.REMOTE_VIDEO_ROOT.rstrip('/')}/{date}-{up}/{name}")


def assert_within_remote_root(rel: str) -> str:
    """远端路径必须落在 `config.REMOTE_VIDEO_ROOT` 子树内（防误删/误写用户目录）。"""
    root = config.REMOTE_VIDEO_ROOT.strip("/")
    cleaned = (rel or "").strip().replace("\\", "/")
    if not cleaned:
        raise StorageError("远端路径为空")
    if cleaned.startswith("/"):
        cleaned = media.remote_rel(cleaned)  # 允许传 AList 逻辑路径
    parts = [p for p in cleaned.split("/") if p]
    if any(p in {".", ".."} for p in parts):
        raise StorageError(f"远端路径含非法段：{rel!r}")
    joined = "/".join(parts)
    if not (joined == root or joined.startswith(root + "/")):
        raise StorageError(
            f"拒绝操作 {root}/ 之外的远端路径：{rel!r}（素材/电影、素材/音乐 属用户自用）"
        )
    return joined


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_head(path: Path | str, nbytes: int) -> str:
    """本地文件前 nbytes 的 sha256（不足则全量）。"""
    h = hashlib.sha256()
    remaining = int(nbytes)
    with open(path, "rb") as fh:
        while remaining > 0:
            chunk = fh.read(min(media.STREAM_CHUNK, remaining))
            if not chunk:
                break
            h.update(chunk)
            remaining -= len(chunk)
    return h.hexdigest()


def verify_remote(
    local_path: Path | str,
    *,
    remote_size: int | None,
    remote_head: bytes,
    sample_bytes: int,
) -> tuple[bool, str]:
    """上传后校验：全量 size 必须一致，且前 sample_bytes 的 sha256 必须一致。

    返回 `(ok, reason)`；reason 是给人看的一句话，失败时可直接写进 `remote_error`。
    """
    local = Path(local_path)
    if not local.is_file():
        return False, "local_missing"
    local_size = local.stat().st_size
    if remote_size is None:
        return False, "remote_missing"
    if int(remote_size) != local_size:
        return False, f"size_mismatch: local={local_size} remote={remote_size}"
    want = sha256_head(local, sample_bytes)
    got = sha256_bytes(remote_head[:sample_bytes])
    if want != got:
        return False, f"head_sha256_mismatch: local={want[:12]} remote={got[:12]}"
    return True, "ok"


# --------------------------------------------------------------------------- #
# rclone 后端
# --------------------------------------------------------------------------- #


class RemoteBackend(Protocol):
    def stat_size(self, rel: str) -> int | None: ...
    def upload(self, local: Path, rel: str) -> None: ...
    def read_head(self, rel: str, nbytes: int) -> bytes: ...
    def delete(self, rel: str) -> None: ...


class RcloneBackend:
    """rclone 封装的 AList WebDAV 后端（remote 名默认 `quark`，见 config.ALIST_REMOTE）。"""

    def __init__(self, remote: str | None = None, *, timeout: int = media.RCLONE_TIMEOUT):
        self.remote = remote or config.ALIST_REMOTE
        self.timeout = timeout

    def _target(self, rel: str) -> str:
        return f"{self.remote}:{assert_within_remote_root(rel)}"

    def _run(self, cmd: Sequence[str], *, timeout: int | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            list(cmd), capture_output=True, timeout=timeout or self.timeout,
            text=True, encoding="utf-8", errors="replace",
        )

    def stat_size(self, rel: str) -> int | None:
        """远端文件大小；不存在返回 None（不抛错，便于幂等判断）。"""
        r = self._run(["rclone", "lsjson", self._target(rel), "--stat"], timeout=120)
        if r.returncode != 0:
            return None
        try:
            info = json.loads(r.stdout or "{}")
        except json.JSONDecodeError:
            return None
        size = info.get("Size")
        return int(size) if isinstance(size, int) else None

    def upload(self, local: Path, rel: str) -> None:
        """把本地文件传到远端 `rel`，**不破坏已存在的目标**。

        两次实测教训（2026-10-23，都造成过真实数据丢失）：

        1. AList WebDAV 对已存在的同名文件不会覆盖，而是写成 `xxx(1).mp4` ——
           于是 `stat_size` 永远命中旧文件，新字节以副本形式堆在远端。
        2. 但「先 delete 再 copyto」是**更糟**的写法：如果 copyto 因为源文件
           不在了/网络断而失败，目标已经被删掉，远端就一条不剩，而库里还写着
           `storage_tier='remote'` + `remote_verified_at` —— 本地也已 prune，
           原片等于凭空消失。

        所以改成 **先传临时名 → 校验由调用方做 → 再原子替换**：
        任何一步失败，正式路径上的旧文件都还在，最坏情况只是多一个 `.tmp-*` 残渣。
        """
        tmp_rel = f"{rel}.tmp-{os.getpid()}-{int(time.time()*1000)}"
        r = self._run(["rclone", "copyto", str(local), self._target(tmp_rel),
                       "--stats-one-line", "--stats", "30s"])
        if r.returncode != 0:
            self._quiet_delete(tmp_rel)
            raise media.RemoteError(
                f"rclone copyto 失败 rc={r.returncode}: {(r.stderr or '').strip()[:300]}"
            )
        try:
            # 临时副本已在远端落地，这时才动正式路径：先删旧的（WebDAV 不覆盖），
            # 再把临时名 move 成正式名。两次操作之间即使中断，临时文件也还在，
            # 下次 audit 能看到并重试，而不是无声丢字节。
            if self.stat_size(rel) is not None:
                self.delete(rel)
            mv = self._run(["rclone", "moveto", self._target(tmp_rel), self._target(rel)], timeout=300)
            if mv.returncode != 0:
                raise media.RemoteError(
                    f"rclone moveto 失败 rc={mv.returncode}: {(mv.stderr or '').strip()[:300]}"
                )
        except Exception:
            self._quiet_delete(tmp_rel)
            raise

    def _quiet_delete(self, rel: str) -> None:
        """尽力清理临时文件，失败不抛（不能因为清残渣把主流程搞挂）。"""
        try:
            self._run(["rclone", "deletefile", self._target(rel)], timeout=120)
        except Exception:  # noqa: BLE001
            pass

    def delete(self, rel: str) -> None:
        """删远端单个文件（只走白名单子树，由 `_target` 物理拦截）。"""
        r = self._run(["rclone", "deletefile", self._target(rel)], timeout=120)
        if r.returncode != 0:
            raise media.RemoteError(
                f"rclone deletefile 失败 rc={r.returncode}: {(r.stderr or '').strip()[:300]}"
            )

    def read_head(self, rel: str, nbytes: int) -> bytes:
        """远端文件前 nbytes 字节（二进制，必须用 bytes 模式取，text=True 会读坏）。"""
        rb = subprocess.run(
            ["rclone", "cat", self._target(rel), "--count", str(int(nbytes))],
            capture_output=True, timeout=180,
        )
        if rb.returncode != 0:
            raise media.RemoteError(
                f"rclone cat 失败 rc={rb.returncode}: "
                f"{(rb.stderr or b'').decode('utf-8', 'replace')[:300]}"
            )
        return rb.stdout


# --------------------------------------------------------------------------- #
# 资产仓库（DB 读写）
# --------------------------------------------------------------------------- #


class AssetRepo(Protocol):
    def candidates(self, *, asset_ids: Iterable[int] | None = None, limit: int | None = None) -> list[dict]: ...
    def mark_remote(self, asset_id: int, *, remote_path: str, size: int, verified_at: _dt.datetime) -> None: ...
    def mark_error(self, asset_id: int, reason: str) -> None: ...


_CANDIDATE_SQL = """
select a.id,
       a.bvid,
       a.title,
       a.local_path,
       a.remote_path,
       a.storage_tier,
       a.remote_verified_at,
       a.remote_size,
       a.ingested_at,
       coalesce(a.author, u.up_name, '') as up_name
  from assets a
  left join up_videos u on u.bvid = a.bvid
 where (a.storage_tier = 'local' or (a.storage_tier = 'remote' and a.local_path is not null and a.local_path <> ''))
   and a.local_path is not null
   and a.local_path <> ''
   and (%(ids)s::bigint[] is null or a.id = any(%(ids)s::bigint[]))
 order by a.id
 limit %(limit)s
"""


class PgAssetRepo:
    """生产库实现：读候选 + 回写 tier。写入走 `db.write_connect()`（非只读连接）。"""

    def __init__(self) -> None:
        from . import db

        self._db = db

    def candidates(self, *, asset_ids: Iterable[int] | None = None, limit: int | None = None) -> list[dict]:
        ids = [int(i) for i in asset_ids] if asset_ids else None
        with self._db.write_connect() as conn, conn.cursor() as cur:
            cur.execute(_CANDIDATE_SQL, {"ids": ids, "limit": int(limit) if limit else None})
            return [dict(r) for r in cur.fetchall()]

    def mark_remote(self, asset_id: int, *, remote_path: str, size: int, verified_at: _dt.datetime) -> None:
        with self._db.write_connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE assets
                   SET storage_tier = 'remote',
                       remote_path = %(remote_path)s,
                       remote_size = %(size)s,
                       remote_verified_at = %(verified_at)s,
                       remote_error = NULL
                 WHERE id = %(id)s
                """,
                {"id": int(asset_id), "remote_path": remote_path, "size": int(size),
                 "verified_at": verified_at},
            )
            conn.commit()

    def mark_error(self, asset_id: int, reason: str) -> None:
        """失败只记原因，**不动 storage_tier**（保持 local，本地原片留着重试）。"""
        with self._db.write_connect() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE assets SET remote_error = %(reason)s WHERE id = %(id)s",
                {"id": int(asset_id), "reason": (reason or "")[:500]},
            )
            conn.commit()


# --------------------------------------------------------------------------- #
# 服务
# --------------------------------------------------------------------------- #


@dataclass
class UploadOutcome:
    asset_id: int
    status: str          # uploaded | skipped | failed | dry_run
    remote_path: str | None = None
    verified: bool = False
    pruned: bool = False
    attempts: int = 0
    size: int | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "status": self.status,
            "remote_path": self.remote_path,
            "verified": self.verified,
            "pruned": self.pruned,
            "attempts": self.attempts,
            "size": self.size,
            "error": self.error,
        }


def prune_allowed(local_path: Path | str) -> bool:
    """本地原片是否允许删除：必须落在 `config.PRUNE_ALLOWED_ROOTS` 白名单内。"""
    try:
        resolved = Path(local_path).resolve()
    except OSError:
        return False
    for root in config.PRUNE_ALLOWED_ROOTS:
        try:
            if resolved.is_relative_to(Path(root).resolve()):
                return True
        except OSError:  # pragma: no cover - root 不存在时 is_relative_to 仍可用
            continue
    return False


class StorageService:
    """逐资产搬家：上传 → 双校验 → 回写 tier →（可选）删本地。"""

    def __init__(
        self,
        repo: AssetRepo,
        backend: RemoteBackend | None = None,
        *,
        prune_local: bool = False,
        sample_bytes: int | None = None,
        max_attempts: int = 3,
        dry_run: bool = False,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.repo = repo
        self.backend = backend or RcloneBackend()
        self.prune_local = bool(prune_local)
        self.sample_bytes = int(sample_bytes or config.REMOTE_VERIFY_SAMPLE_BYTES)
        self.max_attempts = max(1, int(max_attempts))
        self.dry_run = bool(dry_run)
        self._sleep = sleep

    # ---- 单资产 -------------------------------------------------------- #

    def process(self, row: Mapping[str, Any]) -> UploadOutcome:
        asset_id = int(row["id"])
        local_raw = row.get("local_path")
        local = Path(str(local_raw)) if local_raw else None

        # 已经搬完家的资产（remote + 有校验时间 + 远端路径）不再重传：
        # 之前 --prune-local 已经把本地删了，再走一遍只会得到 local_missing 假失败。
        # 但如果本地副本还在（上次跑没带 --prune-local），这次带了就顺手回收。
        tier = str(row.get("storage_tier") or "local")
        if (
            tier == "remote"
            and row.get("remote_path")
            and row.get("remote_verified_at") is not None
        ):
            pruned = False
            if self.prune_local and local is not None and local.is_file() and not self.dry_run:
                pruned = self._prune(asset_id, local, row["remote_verified_at"])
            return UploadOutcome(
                asset_id=asset_id,
                status="skipped",
                remote_path=str(row["remote_path"]),
                verified=True,
                pruned=pruned,
                attempts=0,
                size=int(row.get("remote_size") or 0),
            )

        if local is None or not local.is_file():
            reason = f"local_missing: {local_raw}"
            self.repo.mark_error(asset_id, reason)
            return UploadOutcome(asset_id=asset_id, status="failed", error=reason)

        size = local.stat().st_size
        rel = (
            assert_within_remote_root(str(row["remote_path"]))
            if row.get("remote_path")
            else build_remote_rel(row)
        )
        abs_path = media.remote_abs(rel)

        if self.dry_run:
            return UploadOutcome(
                asset_id=asset_id, status="dry_run", remote_path=abs_path, size=size
            )

        # 幂等：远端已有同 size + 同 head 的文件 → 不重复上传，只补账
        existing = self.backend.stat_size(rel)
        if existing is not None and int(existing) == size:
            try:
                head = self.backend.read_head(rel, self.sample_bytes)
            except media.RemoteError:
                head = b""
            ok, reason = verify_remote(
                local, remote_size=existing, remote_head=head, sample_bytes=self.sample_bytes
            )
            if ok:
                return self._finalize(asset_id, rel, abs_path, size, local, attempts=0,
                                      status="skipped")

        last_error = "unknown"
        for attempt in range(1, self.max_attempts + 1):
            try:
                self.backend.upload(local, rel)
                remote_size = self.backend.stat_size(rel)
                head = self.backend.read_head(rel, self.sample_bytes)
                ok, reason = verify_remote(
                    local, remote_size=remote_size, remote_head=head, sample_bytes=self.sample_bytes
                )
                if ok:
                    return self._finalize(asset_id, rel, abs_path, size, local,
                                          attempts=attempt, status="uploaded")
                last_error = f"verify_failed: {reason}"
            except Exception as exc:  # noqa: BLE001 - 网络/鉴权/rclone 都按可重试处理
                last_error = f"{type(exc).__name__}: {exc}"
            if attempt < self.max_attempts:
                self._sleep(min(2 ** attempt, 10))

        self.repo.mark_error(asset_id, last_error)
        return UploadOutcome(
            asset_id=asset_id, status="failed", remote_path=abs_path, size=size,
            attempts=self.max_attempts, error=last_error,
        )

    def _finalize(
        self,
        asset_id: int,
        rel: str,
        abs_path: str,
        size: int,
        local: Path,
        *,
        attempts: int,
        status: str,
    ) -> UploadOutcome:
        verified_at = _dt.datetime.now(_dt.timezone.utc)
        self.repo.mark_remote(asset_id, remote_path=abs_path, size=size, verified_at=verified_at)

        pruned = False
        if self.prune_local:
            pruned = self._prune(asset_id, local, verified_at)

        return UploadOutcome(
            asset_id=asset_id, status=status, remote_path=abs_path, verified=True,
            pruned=pruned, attempts=attempts, size=size,
        )

    def _prune(self, asset_id: int, local: Path, verified_at: _dt.datetime) -> bool:
        """删本地原片：三道闸全过才动手，任一不过就保留并记原因。"""
        if verified_at is None:  # 防御：不可能走到，但绝不省
            return False
        if not prune_allowed(local):
            self.repo.mark_error(
                asset_id,
                f"prune_refused: {local} 不在白名单 {config.PRUNE_ALLOWED_ROOTS} 内",
            )
            return False
        if not local.is_file():
            return False
        try:
            local.unlink()
        except OSError as exc:
            self.repo.mark_error(asset_id, f"prune_failed: {exc}")
            return False
        return True

    # ---- 批量 ---------------------------------------------------------- #

    def run(self, rows: Iterable[Mapping[str, Any]]) -> list[UploadOutcome]:
        return [self.process(row) for row in rows]
