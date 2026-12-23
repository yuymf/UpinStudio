"""本地素材导入：upload / scan → batch_jobs 队列（自托管 P1，卡 t_51818b68）。

**这个模块只负责「把任务写进队列」，不负责跑。** 消费者（worker）由后续卡实现，
认领协议见本模块末尾 `CLAIM_JOB_SQL` / `CLAIM_ITEM_SQL` —— 消费方直接 import 常量，
不要自己再手抄一份 SQL（两处口径必然漂移）。

## 契约（首席定死，前端 t_4416ed41 已按此实现，形状不许改）

```
POST /api/import/upload     multipart/form-data: files[] / source? / rights?
  → 202 {"job_id": int, "total_items": int}
POST /api/import/scan       application/json: {"path": str, "recursive": bool}
  → 202 {"job_id": int, "total_items": int}
GET  /api/import/jobs/{job_id}
  → {"id","status","total_items","done","failed","skipped","error_reason"}
     status ∈ pending|running|done|failed|partially_done|cancelled
GET  /api/capabilities
  → {"ingest","tagging","ai_tagging","preview_worker","whisper","bgm",
     "local_upload","server_scan","gpu","edition","supervisor"}
     （卡 t_bf04dc18 扩表：全部来自 env+探测，无写死 true；前端 t_4416ed41 按
      ai_tagging/preview_worker 区分「Lite 只做本地预览处理，不做 AI」）
```

## 落库口径（复用既有状态机，不建新表）

| 列 | 本地导入写什么 |
|---|---|
| `batch_jobs.up_mid` | `0`（不是 UP 主投稿；`up_mid` 是 NOT NULL，0 是历史也在用的哨兵） |
| `batch_jobs.up_name` | `本地导入` / `本地扫描`（面板旧队列列表直接显示这一列） |
| `batch_jobs.status` | `pending`（等 worker 认领）；全部文件都已在库里时直接 `done` |
| `batch_jobs.started_at` | `NULL`（还没开跑；worker 认领时写 now()，否则耗时/ETA 口径全错） |
| `batch_jobs.summary` | `{"kind","source","rights","incoming_dir","queued","skipped","rejected"}` |
| `batch_job_items.bvid` | `local:<指纹>`（路径指纹=sha256(绝对路径+size)；上传用内容 sha256） |
| `batch_job_items.origin_url` | `file://<percent-encoded 绝对路径>`，用 `path_from_origin_url()` 还原 |
| `batch_job_items.status` | `pending`（新任务）/ `skipped`（已在库里或已在队列里，`error_reason` 写原因） |

**为什么 `summary` 里绝对不能放 `target`**：`importer.retry_import_job()` 会读
`summary.target` 去拼 `batch_ingest` 的 argv 并拉起 systemd 单元。本地导入的
target 一旦长得像 B 站/YouTube，点「重试」就会去 spawn 一个下载 worker —— 那是
最坏的静默错乱。所以本地 job 的 summary 只有 kind/source/rights，没有 target。

## 失败模式（写码前先列，每条都有对应测试）

1. 文件名穿越（`../../evil.mp4`、`/etc/x.mp4`、`C:\\x.mp4`）→ `sanitize_filename()` 取
   basename + 拒 NUL/控制符，最后再用 `paths.safe_child()` 做一次落点断言（双保险）。
2. 落盘覆盖同名文件 → `_unique_path()` 撞名加 `-1/-2/…`，绝不覆盖（覆盖会毁掉正在被
   worker 读的原片）。
3. scan 越界（`/etc`、`../../etc`、incoming 内指向外部的符号链接）→ `resolve()` 后
   `is_relative_to(incoming)`；每个文件也单独校验（目录里可以再塞符号链接）。
4. 大文件吃内存 → 1MB 分块复制，峰值内存 ≤1MB/文件；复制中按字节数硬闸，超限即
   `unlink()` 半截文件再报错（绝不把半截文件留在 incoming 里让 worker 去读）。
5. job 与 items 不一致 → 同一个事务：INSERT job → INSERT items → 回写 total_items
   = 实插行数 → commit。中途失败整体回滚，不留「有 job 没条目」的僵尸。
6. 重复入库 → 双键判重（`origin_url` + `bvid`）：已存在就建 `skipped` 条目而不是静默丢弃
   （沿用 `scripts/batch_ingest.py` 的 `skipped_exists` 语义：条目在、状态是终态、计数可见）。
7. 0 个新文件时造出永远 pending 的僵尸 job → 全 skipped 时 job 直接 `done` + `finished_at`。
8. capabilities 写死 true（Lite 版 UI 降级失效）→ 全部来自 env 开关 + 运行时探测，
   结果缓存 60s（`nvidia-smi -L` 单次 ~30ms，但不该每个请求都跑一次）。
9. 大文件复制阻塞事件循环 → 调用方（`panel/app.py`）必须走 `run_in_threadpool`。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import quote, unquote, urlparse

from . import config, db, paths, toolchain
from . import supervisor as supervisor_mod

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

#: 允许导入的视频后缀（小写比较）。与「素材台只处理视频」的产品定位一致：
#: 非视频文件一律拒收并给出明确原因，绝不静默塞进队列让 worker 去 ffprobe 崩掉。
VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"})

#: 单文件大小上限缺省 8 GiB（env `INSP_IMPORT_MAX_BYTES` 可覆盖）
DEFAULT_MAX_FILE_BYTES = 8 * 1024**3

#: 单次请求最多几个文件（防「一次拖 5000 个文件」把面板拖死）
DEFAULT_MAX_FILES = 50

#: 复制分块大小（峰值内存上限）
CHUNK_SIZE = 1024 * 1024

#: 本地条目的 bvid 前缀（消费者据此区分本地文件与 B 站/YouTube 条目）
LOCAL_BVID_PREFIX = "local:"

#: 指纹取 sha256 前 24 位十六进制（96 bit，碰撞概率可忽略且列宽友好）
FINGERPRINT_LEN = 24

#: 文件名最大字节长度（ext4/xfs 单段上限 255，留余量给 `-N` 后缀）
MAX_NAME_BYTES = 200

#: 文件名里禁止出现的控制符（含 NUL）
_CTRL = {chr(i) for i in range(0x20)} | {"\x7f"}

#: 探测结果缓存 TTL（秒）
PROBE_TTL = 60.0

#: 上传投递子目录（在 incoming 之内、扫描视野之外）。
#: `iter_videos()` 跳过点开头的条目，所以扫描**物理上看不见**这个子目录 ——
#: 「上传 → 再被扫描入队」的自我循环从源头断开（卡 t_bf04dc18 第 4 件事的方案，
#: 理由见 `upload_drop_dir()` 文档）。
UPLOAD_DROP_SUBDIR = ".uploads"

#: 队列认领 SQL（消费者直接 import，不要手抄）
CLAIM_JOB_SQL = """
UPDATE batch_jobs
   SET status = 'running', started_at = now()
 WHERE id = (
       SELECT id FROM batch_jobs
        WHERE status = 'pending'
     ORDER BY priority DESC, created_at ASC, id ASC
         FOR UPDATE SKIP LOCKED
        LIMIT 1)
RETURNING id, up_name, total_items, summary
""".strip()

#: 条目认领 SQL（沿用 schema/020 的 priority DESC, id ASC）
CLAIM_ITEM_SQL = """
SELECT id, job_id, bvid, title, origin_url, priority
  FROM batch_job_items
 WHERE job_id = %s AND status = 'pending'
 ORDER BY priority DESC, id ASC
    FOR UPDATE SKIP LOCKED
 LIMIT 1
""".strip()


class UnsafeInput(ValueError):
    """调用方给的输入不安全/不合法（文件名穿越、越界目录、类型不支持…）→ HTTP 400。"""


class TooLarge(UnsafeInput):
    """文件超过大小上限 → HTTP 413。"""


class NotFoundInput(UnsafeInput):
    """目标目录不存在 → HTTP 404（与「越界」区分开，便于运维分辨攻击与手误）。"""


class UnsupportedMedia(UnsafeInput):
    """文件类型不在白名单 → HTTP 415。"""


# --------------------------------------------------------------------------- #
# 路径与环境
# --------------------------------------------------------------------------- #


def incoming_dir() -> Path:
    """上传落点。**每次调用都读 env**：运维改 `INSP_INCOMING_DIR` 重启即生效，
    测试也能 monkeypatch 到临时目录，不需要 reload 整个 config 模块。"""
    raw = (os.environ.get("INSP_INCOMING_DIR") or "").strip()
    return Path(raw) if raw else config.INCOMING_DIR


def max_file_bytes() -> int:
    """单文件上限（字节）。非法值回落到缺省 8 GiB，绝不让坏 env 把导入功能关死。"""
    raw = (os.environ.get("INSP_IMPORT_MAX_BYTES") or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_FILE_BYTES
    except ValueError:
        return DEFAULT_MAX_FILE_BYTES
    return value if value > 0 else DEFAULT_MAX_FILE_BYTES


def max_files() -> int:
    raw = (os.environ.get("INSP_IMPORT_MAX_FILES") or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_MAX_FILES
    except ValueError:
        return DEFAULT_MAX_FILES
    return value if value > 0 else DEFAULT_MAX_FILES


def ensure_incoming_dir() -> Path:
    """确保落点存在且可写。建不出来就是环境问题（500），不假装成功。"""
    target = incoming_dir()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"上传落点不可用: {target} ({exc})") from exc
    if not os.access(target, os.W_OK | os.X_OK):
        raise RuntimeError(f"上传落点不可写: {target}")
    return target


def upload_drop_dir() -> Path:
    """上传投递落点：`<incoming>/.uploads/`（隐藏子目录）。

    为什么落**子目录**而不是 incoming 根（卡 t_bf04dc18 第 4 件事）：
      1. 实测事故 —— 上传落 incoming 根、扫描源也是 incoming，扫到刚上传的原文件
         再次入队，自我循环（`{total_items:4, queued:2}` 里那 2 就是这么来的）。
      2. 备选方案「扫描整体排除 incoming」会废掉 server_scan 的核心用法
         （NAS 用户把片子丢进 incoming 再扫）；排除「整棵 incoming」等于 Lite 里
         扫描只剩一个永远为空的目录。
      3. 隐藏子目录被 `iter_videos` 的「跳过点开头条目」规则天然过滤 ——
         循环从**文件系统层**断开，不依赖判重逻辑正确（判重仍保留，作第二道闸）。
      4. 用户目录约定不变：incoming 根及其可见子树 = 素材源；`.uploads` = 系统投递区。
    """
    drop = incoming_dir() / UPLOAD_DROP_SUBDIR
    drop.mkdir(parents=True, exist_ok=True)
    return drop


def is_upload_drop(path: Path | str) -> bool:
    """`path` 是否落在上传投递区内（worker 收尾清理用；扫描/鉴权都以此为唯一判定）。"""
    try:
        resolved = Path(path).resolve()
        drop = incoming_dir().resolve() / UPLOAD_DROP_SUBDIR
    except OSError:
        return False
    try:
        return resolved == drop or resolved.is_relative_to(drop)
    except (OSError, ValueError):
        return False


def _is_within(candidate: Path, root: Path) -> bool:
    """`candidate` 是否落在 `root` 之内（两者都必须已 resolve）。"""
    try:
        return candidate == root or candidate.is_relative_to(root)
    except (OSError, ValueError):
        return False


# --------------------------------------------------------------------------- #
# 文件名 / 路径穿越防护
# --------------------------------------------------------------------------- #


def sanitize_filename(raw: str) -> str:
    """把用户给的文件名收敛成「incoming 目录下的一个纯文件名」。

    规则（顺序有意义）：
      1. 非字符串/空 → 拒；
      2. 含 NUL 或其它控制符 → 拒（这类名字在文件系统层就会抛 ValueError，提前给人话）；
      3. 反斜杠统一成正斜杠（Windows 客户端 `..\\..\\x.mp4` 也是穿越）；
      4. 取最后一段（`../../evil.mp4` → `evil.mp4`，`/etc/passwd` → `passwd`）；
      5. `.` / `..` / 空段 → 拒（`..` 取最后一段还是 `..`）；
      6. 去掉首尾空白与开头的点（不产生隐藏文件），超长按字节截断并保留后缀。

    注意：这里**不判断后缀**——后缀白名单由调用方（`upload`/`scan`）统一判，
    这样「文件名安全」与「业务上要不要收」两件事各自独立、各自可测。
    """
    if not isinstance(raw, str) or not raw.strip():
        raise UnsafeInput("文件名不能为空")
    if any(ch in _CTRL for ch in raw):
        raise UnsafeInput("文件名含控制字符（NUL 等），拒绝")
    name = raw.replace("\\", "/").strip()
    name = name.rsplit("/", 1)[-1].strip()
    name = name.lstrip(".")
    if not name or name in {".", ".."}:
        raise UnsafeInput(f"非法文件名: {raw!r}")
    suffix = Path(name).suffix
    stem = name[: -len(suffix)] if suffix else name
    if not stem.strip():
        raise UnsafeInput(f"非法文件名: {raw!r}")
    if len(name.encode("utf-8")) > MAX_NAME_BYTES:
        budget = MAX_NAME_BYTES - len(suffix.encode("utf-8"))
        stem = stem.encode("utf-8")[: max(budget, 1)].decode("utf-8", "ignore").strip() or "video"
        name = f"{stem}{suffix}"
    return name


def _unique_path(root: Path, name: str) -> Path:
    """在 `root` 下给 `name` 找一个没被占用的落点：`a.mp4` → `a-1.mp4` → `a-2.mp4`…

    绝不覆盖已有文件：incoming 里的文件可能正被 worker 读取/归档，覆盖等于毁数据。
    """
    candidate = paths.safe_child(root, name)  # 双保险：再断言一次没逃出 root
    if not candidate.exists():
        return candidate
    suffix = candidate.suffix
    stem = candidate.name[: -len(suffix)] if suffix else candidate.name
    for i in range(1, 1000):
        alt = paths.safe_child(root, f"{stem}-{i}{suffix}")
        if not alt.exists():
            return alt
    raise RuntimeError(f"同名文件过多，无法为 {name} 找到落点")


def resolve_scan_root(raw: str) -> Path:
    """校验扫描根：必须落在 `INCOMING_DIR` 之内，返回 resolve 后的绝对路径。

    反例（全部 400）：`/etc`、`../../etc`、`..`、`/mnt/data/incoming/../..`、
    incoming 里指向外部的符号链接。相对路径按「相对 incoming」解释。
    """
    if not isinstance(raw, str) or not raw.strip():
        raise UnsafeInput("path 不能为空")
    if any(ch in _CTRL for ch in raw):
        raise UnsafeInput("path 含控制字符（NUL 等），拒绝")
    root = incoming_dir().resolve()
    given = Path(raw.strip())
    candidate = given if given.is_absolute() else (root / given)
    resolved = candidate.resolve()  # 跟随符号链接：链接指向外部就会被下面拦下
    if not _is_within(resolved, root):
        raise UnsafeInput(
            f"目录越界：{raw!r} 解析为 {resolved}，只允许 {root} 及其子目录")
    if not resolved.exists():
        raise NotFoundInput(f"目录不存在: {resolved}")
    if not resolved.is_dir():
        raise UnsafeInput(f"不是目录: {resolved}")
    if is_upload_drop(resolved):
        raise UnsafeInput(
            f"上传投递区（{UPLOAD_DROP_SUBDIR}/）不是素材源：那里的文件已在队列里，"
            f"扫描它会自我循环。要扫描请把文件放 incoming 的可见目录")
    return resolved


def origin_url_for(path: Path | str) -> str:
    """绝对路径 → `file://` URI（percent-encoded，中文/空格都安全）。"""
    return "file://" + quote(str(Path(path).resolve()), safe="/")


def path_from_origin_url(url: str) -> Path:
    """`file://` URI → 绝对路径（消费方一律走这个函数，不要自己切字符串）。"""
    parsed = urlparse(str(url))
    if parsed.scheme != "file":
        raise ValueError(f"不是 file:// URL: {url!r}")
    return Path(unquote(parsed.path))


def _fingerprint(*parts: Any) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(str(part).encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()[:FINGERPRINT_LEN]


def fingerprint_path(path: Path, size: int | None = None) -> str:
    """扫描用指纹：`sha256(绝对路径 + size)`。不读文件内容 —— 扫一个 500GB 的目录
    不该把整盘哈希一遍（产品上也不需要字节级去重，入库时会算 content_hash）。"""
    p = Path(path).resolve()
    if size is None:
        size = p.stat().st_size
    return _fingerprint("path", p, int(size))


def fingerprint_content(digest_hex: str) -> str:
    """上传用指纹：直接取流式复制时算出的 sha256（零额外 I/O）。"""
    return _fingerprint("content", digest_hex)


# --------------------------------------------------------------------------- #
# 候选条目与落库
# --------------------------------------------------------------------------- #


@dataclass
class Candidate:
    """一个待入队文件。`status='skipped'` 表示「已在库里/已在队列里」，仍建条目但计数可见。"""

    path: Path
    title: str
    bvid: str
    size: int
    status: str = "pending"
    error_reason: str | None = None

    @property
    def origin_url(self) -> str:
        return origin_url_for(self.path)


def _existing_keys(origins: Iterable[str], bvids: Iterable[str]) -> tuple[set[str], set[str]]:
    """库里已经有的（origin_url, bvid）。

    两类来源都要查：
      * `batch_job_items`：已在队列里（pending/running/终态成功）。失败的与已跳过的不算
        「已有」—— 失败要允许重新入队重试，否则一次失败就永远进不来。
      * `assets`：已入库的成品（local_path 或 origin_url 命中）。
    """
    origins = [o for o in origins if o]
    bvids = [b for b in bvids if b]
    if not origins and not bvids:
        return set(), set()
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT origin_url, bvid FROM batch_job_items
             WHERE status NOT IN ('failed', 'skipped')
               AND (origin_url = ANY(%s::text[]) OR bvid = ANY(%s::text[]))
            """,
            (origins, bvids),
        )
        item_rows = cur.fetchall()
        cur.execute(
            """
            SELECT local_path, origin_url FROM assets
             WHERE local_path = ANY(%s::text[]) OR origin_url = ANY(%s::text[])
            """,
            (origins, origins),
        )
        asset_rows = cur.fetchall()
    known_origins = {r["origin_url"] for r in item_rows if r.get("origin_url")}
    known_bvids = {r["bvid"] for r in item_rows if r.get("bvid")}
    for row in asset_rows:
        if row.get("origin_url"):
            known_origins.add(row["origin_url"])
        if row.get("local_path"):
            known_origins.add(origin_url_for(row["local_path"]))
    return known_origins, known_bvids


KIND_LABELS = {"local_upload": "本地导入", "local_scan": "本地扫描"}


def create_job(kind: str, candidates: list[Candidate], *,
               source: str | None = None,
               rights: str | None = None,
               rejected: list[dict[str, Any]] | None = None,
               asset_source: str | None = None) -> dict[str, Any]:
    """单事务写 `batch_jobs` + `batch_job_items`，返回契约里的 `{job_id,total_items}`。

    * 全部条目都 skipped（库里/队列里已有）时 job 直接 `done` + `finished_at`：
      不给消费者留一条永远 pending 的空 job。
    * `total_items` 以**实插行数**为准（不是 len(candidates)），防 ON CONFLICT 静默吞行。
    * `asset_source`（卡 t_2096011b）：写进 `summary.asset_source`，由
      `scripts/batch_worker.py` 传给 `ingest.py --source=`，最终落到 `assets.source`。
      这是「生成产物回灌」与「本地上传」唯一的区分通道 —— 队列结构、判重、状态机
      一律复用本函数，不另开一条入库路（两处口径必然漂移）。默认不设 = 老行为不变。
    """
    if kind not in KIND_LABELS:
        raise ValueError(f"未知的本地导入类型: {kind!r}")
    queued = sum(1 for c in candidates if c.status == "pending")
    skipped = len(candidates) - queued
    status = "pending" if queued else "done"
    summary: dict[str, Any] = {
        "kind": kind,
        "source": (source or "").strip()[:200] or None,
        "rights": (rights or "").strip()[:500] or None,
        "incoming_dir": str(incoming_dir()),
        "queued": queued,
        "skipped": skipped,
    }
    if asset_source:
        summary["asset_source"] = str(asset_source).strip()[:60] or None
    if rejected:
        summary["rejected"] = rejected[:50]

    with db.write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO batch_jobs (up_mid, up_name, total_items, status,
                                    started_at, finished_at, summary, priority)
            VALUES (0, %s, 0, %s, NULL, CASE WHEN %s = 'done' THEN now() ELSE NULL END,
                    %s::jsonb, 0)
            RETURNING id
            """,
            (KIND_LABELS[kind], status, status, json.dumps(summary, ensure_ascii=False)),
        )
        job_id = int(cur.fetchone()["id"])
        cur.executemany(
            """
            INSERT INTO batch_job_items (job_id, bvid, title, origin_url, status, error_reason)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (job_id, bvid) DO NOTHING
            """,
            [(job_id, c.bvid, c.title[:200], c.origin_url, c.status, c.error_reason)
             for c in candidates],
        )
        cur.execute("SELECT count(*) AS n FROM batch_job_items WHERE job_id = %s", (job_id,))
        inserted = int(cur.fetchone()["n"])
        cur.execute("UPDATE batch_jobs SET total_items = %s WHERE id = %s", (inserted, job_id))
        conn.commit()

    return {"job_id": job_id, "total_items": inserted, "queued": queued,
            "skipped": skipped, "status": status, "rejected": rejected or []}


# --------------------------------------------------------------------------- #
# upload
# --------------------------------------------------------------------------- #


def _copy_stream(src: Any, dest: Path, cap: int) -> tuple[str, int]:
    """把 `src`（文件对象）分块写到 `dest`，返回 `(sha256, size)`。

    超限 / 空文件 / 写盘失败一律先删半截文件再抛 —— incoming 里绝不留下
    「看起来像个视频、其实只有一半」的文件（worker 会拿它去 ffprobe，失败原因
    完全指不到根因）。
    """
    digest = hashlib.sha256()
    total = 0
    try:
        with dest.open("wb") as out:
            while True:
                chunk = src.read(CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    raise TooLarge(
                        f"文件超过上限 {cap} 字节（已读 {total} 字节，可用 "
                        f"INSP_IMPORT_MAX_BYTES 调整）")
                digest.update(chunk)
                out.write(chunk)
    except BaseException:
        try:
            dest.unlink()
        except OSError:
            pass
        raise
    if total == 0:
        try:
            dest.unlink()
        except OSError:
            pass
        raise UnsafeInput("空文件（0 字节），拒绝入队")
    return digest.hexdigest(), total


def save_uploads(parts: list[Any], *, source: str | None = None,
                 rights: str | None = None) -> dict[str, Any]:
    """把 multipart 里的文件逐个落盘并建 job。`parts` 是 starlette `UploadFile` 列表。

    落点在 `<incoming>/.uploads/`（投递区，扫描腿看不见 —— 卡 t_bf04dc18#4）。

    返回体在契约的 `{job_id,total_items}` 之外额外带 `queued/skipped/rejected`：
    被拒的文件必须让用户看见原因，而不是「上传了 5 个，成功 3 个」这种沉默丢数据。
    """
    if not parts:
        raise UnsafeInput("没有收到任何文件（multipart 字段名应为 files[]）")
    if len(parts) > max_files():
        raise UnsafeInput(f"一次最多 {max_files()} 个文件（本次 {len(parts)} 个）")
    incoming = upload_drop_dir()   # `<incoming>/.uploads/`：扫描腿物理看不见（卡 t_bf04dc18#4）
    cap = max_file_bytes()
    candidates: list[Candidate] = []
    rejected: list[dict[str, Any]] = []
    seen: set[str] = set()

    for part in parts:
        raw_name = getattr(part, "filename", None) or ""
        try:
            name = sanitize_filename(raw_name)
        except UnsafeInput as exc:
            rejected.append({"name": str(raw_name)[:120], "reason": str(exc), "code": "unsafe_name"})
            continue
        suffix = Path(name).suffix.lower()
        if suffix not in VIDEO_SUFFIXES:
            rejected.append({
                "name": name, "code": "unsupported_type",
                "reason": f"不支持的文件类型 {suffix or '<无后缀>'}，只收 "
                          f"{'/'.join(sorted(VIDEO_SUFFIXES))}",
            })
            continue
        dest = _unique_path(incoming, name)
        try:
            digest_hex, size = _copy_stream(getattr(part, "file", part), dest, cap)
        except TooLarge as exc:
            rejected.append({"name": name, "reason": str(exc), "code": "too_large"})
            continue
        except UnsafeInput as exc:
            rejected.append({"name": name, "reason": str(exc), "code": "empty"})
            continue
        fp = fingerprint_content(digest_hex)
        if fp in seen:
            # 同一请求里两份同内容文件：后一份不重复入队，也不在盘上留副本
            try:
                dest.unlink()
            except OSError:
                pass
            rejected.append({"name": name, "reason": "与本批另一份文件内容完全相同，已跳过",
                             "code": "duplicate_in_batch"})
            continue
        seen.add(fp)
        candidates.append(Candidate(path=dest, title=dest.name,
                                    bvid=LOCAL_BVID_PREFIX + fp, size=size))

    if not candidates:
        codes = {r["code"] for r in rejected}
        if "too_large" in codes:
            raise TooLarge("；".join(r["reason"] for r in rejected))
        if codes == {"unsupported_type"}:
            raise UnsupportedMedia("；".join(r["reason"] for r in rejected))
        raise UnsafeInput("；".join(r["reason"] for r in rejected) or "没有可导入的文件")

    # 与库里已有条目判重（同内容已入队/已入库 → 建 skipped 条目，保留可见计数）
    known_origins, known_bvids = _existing_keys([c.origin_url for c in candidates],
                                                [c.bvid for c in candidates])
    for cand in candidates:
        if cand.bvid in known_bvids or cand.origin_url in known_origins:
            cand.status = "skipped"
            cand.error_reason = "已在队列或已入库（同内容文件已存在）"
            try:
                cand.path.unlink()  # 内容已在库里，别在盘上留第二份
            except OSError:
                pass

    return create_job("local_upload", candidates, source=source, rights=rights,
                      rejected=rejected)


# --------------------------------------------------------------------------- #
# scan
# --------------------------------------------------------------------------- #


def iter_videos(root: Path, recursive: bool = True) -> Iterator[Path]:
    """列出 `root` 下的视频文件（后缀白名单，跳过隐藏项、空文件、逃出 root 的符号链接）。

    目录级 `seen` 集合防的是**符号链接环**：`incoming/a/link -> incoming` 这种回指
    父目录的链接 `is_dir()` 为真、又落在 root 之内，不记已访问就会无限递归扫下去
    （面板线程池被一个扫描任务永久占住，比报错难查得多）。
    """
    root = Path(root).resolve()
    seen: set[Path] = set()
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            current_resolved = current.resolve()
        except OSError:
            continue
        if current_resolved in seen:
            continue
        seen.add(current_resolved)
        try:
            entries = sorted(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if not _is_within(resolved, root):
                # 目录里可以再塞指向外部的符号链接：逐条也拦
                continue
            if entry.is_dir():
                if recursive:
                    stack.append(entry)
                continue
            if entry.suffix.lower() not in VIDEO_SUFFIXES:
                continue
            try:
                if entry.stat().st_size <= 0:
                    continue
            except OSError:
                continue
            yield entry


def scan(raw_path: str, recursive: bool = True) -> dict[str, Any]:
    """扫描服务端目录并建 job。越界/不存在/不是目录 → 400/404（不猜、不兜底成空任务）。"""
    root = resolve_scan_root(raw_path)
    files = list(iter_videos(root, recursive=bool(recursive)))
    candidates: list[Candidate] = []
    for path in files:
        try:
            size = path.stat().st_size
        except OSError:
            continue
        candidates.append(Candidate(path=path, title=path.name,
                                    bvid=LOCAL_BVID_PREFIX + fingerprint_path(path, size),
                                    size=size))
    if candidates:
        known_origins, known_bvids = _existing_keys([c.origin_url for c in candidates],
                                                    [c.bvid for c in candidates])
        for cand in candidates:
            if cand.bvid in known_bvids or cand.origin_url in known_origins:
                cand.status = "skipped"
                cand.error_reason = "已在队列或已入库"
    return create_job("local_scan", candidates,
                      source=str(root), rejected=[] if candidates else
                      [{"name": str(root), "reason": "目录下没有可导入的视频文件",
                        "code": "empty_scan"}])


# --------------------------------------------------------------------------- #
# 查询
# --------------------------------------------------------------------------- #

#: 已「跑完」的条目状态（downloaded 不算：文件落地但还没入库）
_DONE_ITEM_STATUSES = ("done", "ingested", "scenes_done", "tagged")


def _scrub(text: Any, limit: int = 300) -> str | None:
    if text is None:
        return None
    out = "".join(ch for ch in str(text) if ch not in _CTRL).strip()
    if not out:
        return None
    return out[:limit]


def job_status(job_id: int) -> dict[str, Any] | None:
    """`GET /api/import/jobs/{id}` 的唯一数据源。**只读、无副作用**（不触发 watchdog、
    不 spawn 任何东西）—— 前端 1.2s 轮询一次，不能每次轮询都碰 systemd。"""
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, status, total_items, started_at, finished_at, summary
              FROM batch_jobs WHERE id = %s
            """,
            (job_id,),
        )
        job = cur.fetchone()
        if not job:
            return None
        cur.execute(
            "SELECT status, count(*) AS n FROM batch_job_items WHERE job_id = %s GROUP BY status",
            (job_id,),
        )
        counts = {str(r["status"]): int(r["n"]) for r in cur.fetchall()}
        cur.execute(
            """
            SELECT error_reason FROM batch_job_items
             WHERE job_id = %s AND status = 'failed' AND error_reason IS NOT NULL
             ORDER BY id ASC LIMIT 1
            """,
            (job_id,),
        )
        first_failed = cur.fetchone()

    summary = job.get("summary") or {}
    if not isinstance(summary, dict):
        summary = {}
    total = int(job.get("total_items") or 0) or sum(counts.values())
    reason = _scrub(summary.get("error_reason")) or _scrub(
        (first_failed or {}).get("error_reason"))
    return {
        "id": int(job["id"]),
        "status": str(job["status"]),
        "total_items": total,
        "done": sum(counts.get(s, 0) for s in _DONE_ITEM_STATUSES),
        "failed": counts.get("failed", 0),
        "skipped": counts.get("skipped", 0),
        "error_reason": reason,
    }


# --------------------------------------------------------------------------- #
# capabilities（Lite 版 UI 降级的唯一依据 —— 必须真实）
# --------------------------------------------------------------------------- #


def _env_flag(name: str, default: bool = True) -> bool:
    """`0/false/no/off` → False；未设置或空 → default；其余 → True。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def supervisor() -> str:
    """任务监管者：`systemd`（历史行为）/ `queue`（外部 worker 消费）/ `none`（不跑）。

    实现在 `panel/supervisor.py`（三态 + 非法值告警 + stop 请求标志）。这里保留函数名
    是因为既有调用方/测试按这个名字引用，**口径只有一份**，不要在这里再判一次 env。
    """
    return supervisor_mod.mode()


def _probe_gpu() -> bool:
    try:
        out = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True,
                             timeout=3.0, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and "GPU" in (out.stdout or "")


def _probe_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def _probe_systemd_run() -> bool:
    return shutil.which("systemd-run") is not None


def _probe_whisper() -> bool:
    """本地 faster-whisper 模型快照是否可用（残缺下载会被 `asr` 自己判掉）。"""
    try:
        from . import asr  # 延迟导入：capabilities 被首屏调用的概率不高，别拖慢冷启动

        asr.resolve_whisper_model()
        return True
    except Exception:  # noqa: BLE001 - 探测失败一律当「不可用」，绝不假装可用
        return False


def _incoming_usable() -> bool:
    """落点存在且可读（能扫），或者其最近的已存在祖先可写（能建出来）。"""
    target = incoming_dir()
    if target.is_dir():
        return os.access(target, os.R_OK | os.X_OK)
    parent = target.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)


def _upload_drop_usable() -> bool:
    """投递区可建可写（upload 的物理前提）。"""
    try:
        drop = upload_drop_dir()
    except OSError:
        return False
    return drop.is_dir() and os.access(drop, os.W_OK | os.X_OK)


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _probe_worker_scripts() -> bool:
    """CPU 处理腿的脚本是否在本构建里（镜像没 COPY scripts/ 就是 False）。

    这条探测就是给打包侧的诚实反馈回路：Dockerfile.lite 加上
    `COPY scripts/vendor/config` 之前，Lite 的 preview_worker 必须报 false。
    """
    root = _repo_root()
    needed = ("scripts/ingest.py", "scripts/scene_worker.py",
              "scripts/batch_worker.py", "vendor/reelbench/motion.py")
    return all((root / p).is_file() for p in needed)


#: yt-dlp 版本形态（`2026.10.21` / nightly 里也含这段日期）。探针要求 stdout **第一个非空
#: 行**能匹配它：随便一个同名可执行文件返回 rc=0 但吐乱码，不该被当成「yt-dlp 可用」。
_YTDLP_VERSION_RE = re.compile(r"\b\d{4}\.\d{2}\.\d{2}\b")

#: `--version` 探测的超时（秒）。yt-dlp 正常 <200ms；卡住说明二进制坏了（NFS 愣住、
#: 动态库解析死锁），此时宁可让这次 capabilities 慢 10 秒也不能让请求永久挂住。
YTDLP_PROBE_TIMEOUT_SEC = 10.0


def _probe_remote_import() -> bool:
    """远程导入（B 站/YouTube 下载）依赖 **yt-dlp 二进制**真的能跑 —— Lite 镜像没有它。

    卡 t_615cc733 的根因：这里原先探的是 `importlib.util.find_spec("yt_dlp")`
    （Python 包），而真实执行体 `scripts/youtube_fetcher.py` 是 `subprocess` 调二进制。
    宿主机装了 `~/.local/bin/yt-dlp` 却没装那个包 → 能力表假红灯（`ingest=false`），
    而采集链路其实通着。

    现在的判定链（与执行体共用 `toolchain.resolve_ytdlp_bin()`，不许各写一套）：

    1. 解析不到可执行文件 → False
    2. `--version` 起不来（`OSError`：不存在 / 无执行权限 / 坏 ELF）→ False
    3. 超时（`TimeoutExpired`）→ False
    4. rc != 0 → False
    5. stdout 空 → False
    6. stdout 首行不是版本形态（`\\d{4}.\\d{2}.\\d{2}`）→ False

    只有「跑起来了 + 退出码 0 + 说得出自己是谁」才算可用 —— 这正是执行体接下来真能用的
    前提。Lite 镜像没有这个二进制，所以 Lite 仍然如实报 False（回归红线，不是被放宽）。
    """
    binary = toolchain.resolve_ytdlp_bin()
    if not binary:
        return False
    try:
        # stdin=DEVNULL：探针跑在 Web 进程里，绝不让子进程继承面板的 stdin
        # （一个等着读 stdin 的假二进制会把请求挂到超时）。
        proc = subprocess.run([binary, "--version"], capture_output=True,
                              timeout=YTDLP_PROBE_TIMEOUT_SEC,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):  # 含 PermissionError / TimeoutExpired
        return False
    if proc.returncode != 0:
        return False
    # 按字节收、显式 errors="replace" 解码：text=True 是严格解码，一个吐非法 UTF-8 的
    # 冒牌二进制会抛 UnicodeDecodeError 把 /api/capabilities 打成 500 —— 探测失败必须
    # 老老实实返回 False，不许把整张能力表带崩。
    stdout = (proc.stdout or b"").decode("utf-8", "replace")
    first_line = next((line.strip() for line in stdout.splitlines() if line.strip()), "")
    return bool(_YTDLP_VERSION_RE.search(first_line))


def _probe_bgm_stack() -> bool:
    """BGM 识曲要有 shazamio（识别栈），ffmpeg 只是切音频的一半 ——
    Lite 有 ffmpeg 但没识别栈，`bgm` 不许借 ffmpeg 报 true（卡 t_bf04dc18#3）。"""
    try:
        import importlib.util

        return importlib.util.find_spec("shazamio") is not None
    except (ImportError, ValueError, OSError):  # noqa: BLE001
        return False


_PROBES: dict[str, tuple[float, Any]] = {}


def _cached(key: str, fn: Any) -> Any:
    now = time.monotonic()
    hit = _PROBES.get(key)
    if hit and now - hit[0] < PROBE_TTL:
        return hit[1]
    value = fn()
    _PROBES[key] = (now, value)
    return value


def reset_probe_cache() -> None:
    """测试与「设置页改完 env 立刻想看结果」用。"""
    _PROBES.clear()


def capabilities(*, fresh: bool = False) -> dict[str, Any]:
    """按 env 与运行时探测返回真实能力。**任何一项都不许写死 true**：
    Lite 版 UI 完全靠这张表降级，写死等于把不存在的功能摆给用户点。

    口径（卡 t_bf04dc18 起，前端 t_4416ed41 / t_ca1fb93e 按此出文案）：
      * `ingest`         —— 远程导入（B 站/YouTube）有人消费：ffmpeg + 监管者 +
                            yt-dlp **二进制**真能跑（`toolchain.resolve_ytdlp_bin()` +
                            `--version`，与 `scripts/youtube_fetcher.py` 同一套解析规则）
      * `tagging`        —— 有 GPU + 监管者能 spawn（AI 打标的历史键名，保留）
      * `ai_tagging`     —— **与 tagging 同值的新名**：前端用它区分「有没有 AI 维度」；
                            Lite 恒 false（不碰 Qwen/GPU/whisper/bgm）
      * `preview_worker` —— CPU 处理腿：切镜/关键帧/缩略图/运动量实测。
                            = ffmpeg + 处理脚本在镜像里 + 队列有人消费
      * `whisper`        —— 本地 faster-whisper 模型快照完整
      * `bgm`            —— ffmpeg 在（切音频片段给识别服务）
      * `local_upload`   —— 投递区可写 **且处理腿可用**（没人消费的上传 = 永远
                            pending 的谎言，Lite supervisor=none 时如实 false）
      * `server_scan`    —— incoming 可读 **且处理腿可用**（同上）
      * `gpu`            —— nvidia-smi 探得到卡
      * `edition`        —— 构建风味字符串：`lite` / `full`（宿主机 systemd 部署算 full）
      * `supervisor`     —— `systemd` / `queue` / `none`（运维观测用）
    """
    if fresh:
        reset_probe_cache()
    gpu = bool(_cached("gpu", _probe_gpu))
    ffmpeg = bool(_cached("ffmpeg", _probe_ffmpeg))
    systemd_run = bool(_cached("systemd_run", _probe_systemd_run))
    scripts_ok = bool(_cached("worker_scripts", _probe_worker_scripts))
    yt_dlp = bool(_cached("remote_import", _probe_remote_import))
    sup = supervisor()
    supervisor_ok = sup != "none"
    spawn_ok = systemd_run if sup == "systemd" else True
    consumed = supervisor_ok and spawn_ok
    preview_worker = (_env_flag("INSP_ENABLE_PREVIEW")
                      and consumed and ffmpeg and scripts_ok)
    return {
        "ingest": _env_flag("INSP_ENABLE_INGEST") and consumed and ffmpeg and yt_dlp,
        "tagging": _env_flag("INSP_ENABLE_TAGGING") and supervisor_ok and gpu,
        "ai_tagging": _env_flag("INSP_ENABLE_TAGGING") and supervisor_ok and gpu,
        "preview_worker": preview_worker,
        "whisper": _env_flag("INSP_ENABLE_WHISPER") and bool(
            _cached("whisper", _probe_whisper)),
        "bgm": (_env_flag("INSP_ENABLE_BGM") and ffmpeg
                and bool(_cached("bgm_stack", _probe_bgm_stack))),
        "local_upload": (_env_flag("INSP_ENABLE_UPLOAD")
                         and bool(_cached("upload_drop", _upload_drop_usable))
                         and preview_worker),
        "server_scan": (_env_flag("INSP_ENABLE_SCAN")
                        and bool(_cached("incoming", _incoming_usable))
                        and preview_worker),
        "gpu": gpu,
        "edition": config.image_flavor(),
        "supervisor": sup,
    }
