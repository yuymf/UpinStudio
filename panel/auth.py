"""单密码鉴权 —— 让素材台能被别人装走后安全地暴露在网络上。

为什么是「单密码」而不是账号体系：用户已拍板（一人一台机器 / 一家人 / 一个小组），
账号体系带来的用户表、找回密码、权限矩阵全是负债。所以鉴权面只有三件事：

1. 一个共享口令（env `INSP_LOGIN_PASSWORD`；**未设置 = 完全不启用鉴权**，
   本地开发与现有生产行为一字不变）；
2. 通过后种一枚 HMAC 签名的无状态 cookie（不落库、不落文件、进程重启后仍有效）；
3. 爆破防护（同一 IP 连续失败 `MAX_CONSECUTIVE_FAILURES` 次 → 短封 `LOCKOUT_SECONDS`）。

**不引新依赖**：`hmac` / `hashlib` / `secrets` / `time` 全在 stdlib。签名格式自己定，
不引 itsdangerous —— 它换来的只是「一条依赖」和「一个需要跟进的安全公告」。

写死的安全取舍（不做成可配，可配就等于可关）：

* 口令比较走 `hmac.compare_digest`（防时序侧信道），**绝不用 `==`**；
* cookie 签名密钥由口令派生，改口令 = 所有既有会话立即失效（想要的行为）；
  需要「改口令但不踢人」时用 `INSP_SESSION_SECRET` 显式给独立密钥；
* cookie 固定 `HttpOnly` + `SameSite=Lax` + `Path=/`；`Secure` 按**请求 scheme** 动态给
  （tailnet 内是明文 http，硬写 `Secure` 会让 cookie 根本种不上，等于锁死自己）；
* 令牌里只放版本号 + 签发时间 + 过期时间戳，不放用户名 / IP / 权限 —— 没有可泄露的额外信息；
  「签发时间」只是为了 `/api/session` 如实回答「这次登录是什么时候」，它是签名覆盖的字段，
  前端改不了；旧格式（`v1.<exp>.<sig>`，没有签发时间）仍然放行，只是 `login_at` 如实为 null。
* 登录后的跳转目标只接受站内相对路径（防 open redirect）。

模块边界：本文件只做「判定」，不做「拦截」。拦截逻辑在 `panel/app.py` 的
`_auth_gate` 中间件里（那里才知道 request / response 的形状）。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import threading
import time
from functools import lru_cache
from typing import Any, NamedTuple

from . import config

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

#: 会话 cookie 名
COOKIE_NAME = "insp_session"

#: 默认会话有效期：7 天
DEFAULT_TTL_SECONDS = 7 * 24 * 60 * 60

#: 同一 IP 连续失败多少次后短封
MAX_CONSECUTIVE_FAILURES = 5

#: 短封时长（秒）。够挡住脚本爆破，又不至于让手滑的用户等太久。
LOCKOUT_SECONDS = 60

#: 令牌版本前缀（换签名算法时改这里，旧 cookie 自动全废）
#:
#: `v2`：`v2.<签发时间>.<过期时间>.<签名>` —— 签发时间是签名覆盖的字段，`/api/session`
#: 用它如实回答「这次登录是什么时候」。
_TOKEN_VERSION = "v2"

#: 仍被接受的旧版本（结构与 `v2` 不同：`v1.<过期时间>.<签名>`）。
#: 放行的唯一理由是「别为了加一个展示字段把所有人踢下线」；这类旧 cookie 没有签发时间，
#: 所以 `login_at` 只能是 null —— **绝不用当前时间冒充**。
_LEGACY_TOKEN_VERSIONS = frozenset({"v1"})

#: 免鉴权路径（精确匹配）。`/logout` 放行是故意的：清 cookie 不需要任何权限。
PUBLIC_PATHS = frozenset({"/health", "/login", "/logout", "/favicon.ico"})

#: 免鉴权路径前缀（静态资源：登录页自己要用样式）
PUBLIC_PREFIXES = ("/static/",)

#: 口令环境变量名
PASSWORD_ENV = "INSP_LOGIN_PASSWORD"

#: 会话密钥环境变量名（可选；不给则由口令派生）
SESSION_SECRET_ENV = "INSP_SESSION_SECRET"

#: 会话有效期环境变量名（秒）
SESSION_TTL_ENV = "INSP_SESSION_TTL_SECONDS"


# --------------------------------------------------------------------------- #
# 口令与开关
# --------------------------------------------------------------------------- #

@lru_cache(maxsize=1)
def _dotenv_password() -> str:
    """仓库根 `.env` 里的口令（兜底，缓存一次）。

    systemd unit 没写 `EnvironmentFile`，运维往 `.env` 追加一行比改 unit 更省事；
    与 `config.database_url()` 读 `.env` 的口径一致。
    """
    try:
        return config.parse_env_file(config.ENV_FILE).get(PASSWORD_ENV, "").strip()
    except OSError:  # 权限/编码问题都按「没有」处理，不让鉴权把面板带崩
        return ""


def password() -> str:
    """当前口令。env 优先，其次 `.env`；空串表示**不启用鉴权**。

    每次调用都读 `os.environ`：运维改了环境变量重启即生效，也便于测试 monkeypatch。
    env 里**显式给空串**等于「明确关闭鉴权」，此时不再回落 `.env`（避免运维
    `INSP_LOGIN_PASSWORD=` 想关掉却关不掉）。
    """
    if PASSWORD_ENV in os.environ:
        return (os.environ[PASSWORD_ENV] or "").strip()
    return _dotenv_password()


def enabled() -> bool:
    """是否启用鉴权。未设口令 → False（本地开发 / 现有生产行为不变）。"""
    return bool(password())


def session_ttl() -> int:
    """会话有效期（秒）。非法值回落默认 7 天，不抛异常。"""
    raw = (os.environ.get(SESSION_TTL_ENV) or "").strip()
    if not raw:
        return DEFAULT_TTL_SECONDS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TTL_SECONDS
    return value if value > 0 else DEFAULT_TTL_SECONDS


def _signing_key() -> bytes:
    """签名密钥。显式 `INSP_SESSION_SECRET` 优先，否则由口令派生。

    派生而不是直接用口令：HMAC 密钥可以任意长，且「改口令 → 旧 cookie 全废」。
    """
    explicit = (os.environ.get(SESSION_SECRET_ENV) or "").strip()
    if explicit:
        return hashlib.sha256(explicit.encode("utf-8")).digest()
    return hashlib.sha256(f"inspiration-panel-session:{password()}".encode("utf-8")).digest()


# --------------------------------------------------------------------------- #
# 口令校验
# --------------------------------------------------------------------------- #

def check_password(candidate: str) -> bool:
    """校验候选口令。用 `hmac.compare_digest`，**不用 `==`**（防时序侧信道）。

    候选与真值都先 sha256 再比较：长度差异也不会从耗时上漏出来，
    并且对超长输入天然免疫（不会因为比 1MB 而变慢）。
    """
    expected = password()
    if not expected:
        return False
    got = (candidate or "").encode("utf-8")
    return hmac.compare_digest(
        hashlib.sha256(got).digest(),
        hashlib.sha256(expected.encode("utf-8")).digest(),
    )


# --------------------------------------------------------------------------- #
# 会话令牌（HMAC + 时间戳，无状态）
# --------------------------------------------------------------------------- #

class SessionClaim(NamedTuple):
    """一枚已通过签名与有效期校验的会话令牌。

    `issued_at` 为 None = 旧格式（`v1`）令牌，没有签发时间可用 —— 调用方必须如实
    返回 null，**不许拿当前时间顶上**。
    """

    issued_at: float | None
    expires_at: float


def make_token(now: float | None = None) -> str:
    """生成签名令牌：`v2.<签发unix时间戳>.<过期unix时间戳>.<hmac_sha256_hex>`。

    签发时间进 payload（签名覆盖），所以 `/api/session` 报的 `login_at` 是登录那一刻的
    真实时间，客户端改不动也伪造不了。
    """
    issued = int(time.time() if now is None else now)
    expires = int(issued + session_ttl())
    payload = f"{_TOKEN_VERSION}.{issued}.{expires}"
    sig = hmac.new(_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def read_token(token: str | None, now: float | None = None) -> SessionClaim | None:
    """解析并校验令牌；任何一处不对都返回 None（不抛异常）。

    支持两种结构：

    * `v2.<issued>.<expires>.<sig>` —— 新格式，带签发时间；
    * `v1.<expires>.<sig>`          —— 旧格式，`issued_at` 为 None（`login_at` 只能 null）。
    """
    if not token:
        return None
    parts = token.split(".")
    issued_at: float | None
    expires: int
    if len(parts) == 4:
        version, raw_issued, raw_exp, sig = parts
        if version != _TOKEN_VERSION:
            return None
        payload = f"{version}.{raw_issued}.{raw_exp}"
        try:
            issued_at = float(raw_issued)
            expires = int(raw_exp)
        except ValueError:
            return None
    elif len(parts) == 3:
        version, raw_exp, sig = parts
        if version not in _LEGACY_TOKEN_VERSIONS:
            return None
        payload = f"{version}.{raw_exp}"
        try:
            issued_at = None
            expires = int(raw_exp)
        except ValueError:
            return None
    else:
        return None
    expected = hmac.new(_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    current = time.time() if now is None else now
    if expires <= current:
        return None
    return SessionClaim(issued_at=issued_at, expires_at=float(expires))


def verify_token(token: str | None, now: float | None = None) -> bool:
    """校验令牌：版本对、签名对（常数时间）、未过期。任何异常都返回 False。"""
    return read_token(token, now) is not None


# --------------------------------------------------------------------------- #
# 爆破防护
# --------------------------------------------------------------------------- #

class Throttle:
    """按 IP 计数的失败节流器（进程内内存，够用且零依赖）。

    语义：连续失败累计到 `max_failures` → 短封 `lockout_seconds`；成功登录清零。
    封禁期内**即使口令正确也拒绝**——否则爆破者只要在封禁期里蒙对一次就进来了。
    """

    def __init__(
        self,
        max_failures: int = MAX_CONSECUTIVE_FAILURES,
        lockout_seconds: float = LOCKOUT_SECONDS,
        clock: Any = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.lockout_seconds = lockout_seconds
        self._clock = clock
        self._lock = threading.Lock()
        #: ip -> [失败次数, 解封时刻(monotonic)]
        self._state: dict[str, list[float]] = {}

    def _entry(self, ip: str) -> list[float]:
        entry = self._state.get(ip)
        if entry is None:
            entry = [0, 0.0]
            self._state[ip] = entry
        return entry

    def is_locked(self, ip: str) -> bool:
        with self._lock:
            entry = self._state.get(ip)
            if entry is None:
                return False
            if entry[1] and entry[1] > self._clock():
                return True
            if entry[1]:
                # 封禁已过期：计数清零，重新给机会
                entry[0], entry[1] = 0, 0.0
            return False

    def retry_after(self, ip: str) -> int:
        """剩余封禁秒数（向上取整，至少 1）；未封禁返回 0。"""
        with self._lock:
            entry = self._state.get(ip)
            if entry is None or not entry[1]:
                return 0
            remaining = entry[1] - self._clock()
            return max(1, int(remaining + 0.999)) if remaining > 0 else 0

    def register_failure(self, ip: str) -> int:
        """记一次失败，返回当前连续失败次数。"""
        with self._lock:
            self._prune_locked()
            entry = self._entry(ip)
            entry[0] += 1
            if entry[0] >= self.max_failures:
                entry[1] = self._clock() + self.lockout_seconds
            return int(entry[0])

    def reset(self, ip: str) -> None:
        """登录成功后清零。"""
        with self._lock:
            self._state.pop(ip, None)

    def _prune_locked(self) -> None:
        """条目太多时清掉「没在封禁期」的旧记录，防内存被随机 IP 撑爆。"""
        if len(self._state) < 1024:
            return
        now = self._clock()
        for key in [k for k, v in self._state.items() if not v[1] or v[1] <= now]:
            self._state.pop(key, None)


#: 全局节流器（中间件与登录路由共用）
THROTTLE = Throttle()


def client_ip(request: Any) -> str:
    """取客户端 IP（节流的计数键）。

    uvicorn 带 `--proxy-headers` 时 `request.client` 已被改写成 `X-Forwarded-For` 里的来源。
    也就是说**信任反代**：能直连面板端口的人可以伪造 IP 绕过节流。这里接受这个折衷 ——
    面板只绑 tailnet 地址（见 `--host` / `INSP_BIND_IP`），能连上的人本来就已经在信任域内。
    真要收紧，给 uvicorn 加 `--forwarded-allow-ips=<反代地址>`。
    """
    client = getattr(request, "client", None)
    return getattr(client, "host", None) or "unknown"


# --------------------------------------------------------------------------- #
# 路径判定
# --------------------------------------------------------------------------- #

def is_public_path(path: str) -> bool:
    """是否免鉴权。`/static/` 用前缀匹配，其余精确匹配（不放过 `/healthz` 之类）。"""
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def is_api_path(path: str) -> bool:
    """API 路径返回 JSON 401，其余（页面 / 媒体）302 到登录页。

    为什么区分：`fetch()` 跟随 302 后拿到的是一整页 HTML，前端只会报「JSON 解析失败」，
    排查时根本看不出是没登录。401 + JSON 才是可诊断的。
    """
    return path.startswith("/api/")


def safe_next(target: str | None, default: str = "/") -> str:
    """登录后跳转目标白名单化：只接受站内绝对路径，其余一律回落 `default`。

    挡住三类东西：
      * `?next=https://evil.example` —— open redirect；
      * `//evil.example` —— 协议相对 URL，浏览器会当成外站；
      * `?next=/login` —— 会变成「登录成功 → 跳登录页 → 又跳登录页」的自环，
        用户看到的是页面疯狂刷新，排查成本极高。
    """
    raw = (target or "").strip()
    if not raw.startswith("/") or raw.startswith("//"):
        return default
    if "\\" in raw or "\r" in raw or "\n" in raw:
        return default
    path_only = raw.split("?", 1)[0].split("#", 1)[0]
    if path_only in ("/login", "/logout") or path_only.startswith("/login/"):
        return default
    return raw
