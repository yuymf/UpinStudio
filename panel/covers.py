"""封面 URL 归一（卡 t_cde83f88）。

**为什么需要这一层**：B 站图床（`i0/i1/i2.hdslb.com`）实测结论（2026-11-02，chief 在
生产上逐条 curl 验的）：

| 请求 | 结果 |
|---|---|
| 不带 Referer（http 或 https） | 200 `image/jpeg` |
| 带 `Referer: http://<面板>` | **403**（防盗链） |
| `https://` 图床 | 200，可用 |

面板 CSP 是 `img-src 'self' data: https:`（`panel/app.py::_SECURITY_HEADERS`），
**只放行 https**，且不许为封面放宽成 `http:`（既有裁决 t_574725d8）。所以落库前
统一把 `http://` 改写成 `https://`；非 http(s) 的一律丢成空串（不落垃圾 URL）。

封面数据来源是**列表接口 `archives[].pic`** —— 与标题、时长同一次响应，存下来是
0 额外请求，不新增任何风控面。前端必须 `referrerPolicy="no-referrer"`（已实现）。
"""
from __future__ import annotations

_HTTP = "http://"
_HTTPS = "https://"


def normalize_cover_url(raw: object) -> str:
    """把图床地址归一成面板能渲染的 https URL；无效值返回空串。"""
    url = str(raw or "").strip()
    if not url:
        return ""
    low = url.lower()
    if low.startswith(_HTTP):
        url = _HTTPS + url[len(_HTTP):]
        low = url.lower()
    if not low.startswith(_HTTPS):
        return ""
    return url
