"""缩略图 / 关键帧路径解析 —— 路径穿越防护。

设计要点（为什么这么写）：

1. **路由层不接受任意路径**。面板只暴露 `/thumbs/<asset_id>/<name>.jpg`，
   两段都必须是纯数字，从根上消除「用户控制相对路径」这类输入。
2. **即使形状合法也再校验一次**。拼好路径后 `resolve()`（跟随符号链接）再断言仍在
   数据根之内 —— 防的是「数据根下某个子目录被换成指向 /etc 的符号链接」这种绕过。
3. **区分「非法」与「不存在」**：`UnsafePath` → HTTP 400，`MissingFile` → HTTP 404，
   便于运维从日志区分攻击尝试与数据缺口。
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from . import config

#: 只接受十进制数字（长度上限 10，避免超长输入）
_NUMERIC = re.compile(r"^[0-9]{1,10}$")

#: 允许的图片后缀（小写比较）
_ALLOWED_SUFFIX = ".jpg"


class UnsafePath(ValueError):
    """请求的路径形状/落点不合法（穿越、绝对路径、非法后缀、非数字 id）。"""


class MissingFile(FileNotFoundError):
    """形状合法但目标文件不存在。"""


def is_numeric(token: str) -> bool:
    return bool(_NUMERIC.match(token or ""))


def _reject_part(part: str) -> None:
    if not part:
        raise UnsafePath("empty path segment")
    if part in {".", ".."}:
        raise UnsafePath(f"dot segment rejected: {part!r}")
    if "/" in part or "\\" in part:
        raise UnsafePath("separator in path segment")
    if "\x00" in part:
        raise UnsafePath("NUL byte in path segment")
    if part.startswith("~"):
        raise UnsafePath("home expansion rejected")


def safe_child(root: Path, *parts: str) -> Path:
    """返回 `root/parts...`，并保证解析后仍落在 `root` 之内。

    任何 `..`、分隔符、NUL、`~` 前缀或逃逸出 root 的结果都抛 `UnsafePath`。
    """
    root_resolved = Path(root).resolve()
    for part in parts:
        _reject_part(part)
    candidate = root_resolved.joinpath(*parts).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise UnsafePath(f"path escapes data root: {candidate}")
    return candidate


def _image_name(name: str) -> str:
    """校验 `<digits>.jpg` 并返回规范化文件名。"""
    if not name:
        raise UnsafePath("empty file name")
    if "/" in name or "\\" in name or "\x00" in name:
        raise UnsafePath("separator in file name")
    if name in {".", ".."}:
        raise UnsafePath("dot name rejected")
    suffix = Path(name).suffix.lower()
    if suffix != _ALLOWED_SUFFIX:
        raise UnsafePath(f"only {_ALLOWED_SUFFIX} is served, got {suffix or '<none>'!r}")
    stem = name[: -len(_ALLOWED_SUFFIX)]
    if not is_numeric(stem):
        raise UnsafePath(f"non-numeric image stem: {stem!r}")
    return f"{stem}{_ALLOWED_SUFFIX}"


def resolve_thumb(asset_id: str, name: str, root: Path | None = None) -> Path:
    """解析缩略图路径（网格用小图）。"""
    return _resolve(config.THUMB_ROOT if root is None else root, asset_id, name)


def resolve_keyframe(asset_id: str, name: str, root: Path | None = None) -> Path:
    """解析关键帧路径（单镜大图）。"""
    return _resolve(config.KEYFRAME_ROOT if root is None else root, asset_id, name)


def _resolve(root: Path, asset_id: str, name: str) -> Path:
    asset_token = (asset_id or "").strip()
    if not is_numeric(asset_token):
        raise UnsafePath(f"non-numeric asset id: {asset_token!r}")
    filename = _image_name(name)
    path = safe_child(root, asset_token, filename)
    if not path.is_file():
        raise MissingFile(str(path))
    return path


def thumb_url(asset_id: int, idx: int) -> str:
    """网格缩略图 URL（模板用）。"""
    return f"/thumbs/{int(asset_id)}/{int(idx)}.jpg"


def keyframe_url(asset_id: int, idx: int) -> str:
    """单镜关键帧 URL（模板用）。

    带 `?v=<mtime>`：关键帧会被「存量重抽」原地换成更大尺寸的图（1280 → 1920/3840），
    URL 不变的话浏览器会拿 `max-age=3600` 的旧图继续显示 —— 用户看到的是「明明说升级了
    怎么还是 1280」。把文件 mtime 拼进 URL，图一变 URL 就变，缓存天然失效。
    """
    url = f"/keyframes/{int(asset_id)}/{int(idx)}.jpg"
    version = _keyframe_version(asset_id, idx)
    return f"{url}?v={version}" if version else url


#: 关键帧 mtime 记忆（同一请求里同一张图被多处取用时只 stat 一次）
_VERSION_TTL = 2.0
_version_cache: dict[tuple[int, int], tuple[float, str]] = {}


def _keyframe_version(asset_id: int, idx: int) -> str:
    key = (int(asset_id), int(idx))
    now = time.monotonic()
    hit = _version_cache.get(key)
    if hit and now - hit[0] < _VERSION_TTL:
        return hit[1]
    path = config.KEYFRAME_ROOT / str(int(asset_id)) / f"{int(idx)}.jpg"
    try:
        version = str(int(path.stat().st_mtime))
    except OSError:
        version = ""
    _version_cache[key] = (now, version)
    return version
