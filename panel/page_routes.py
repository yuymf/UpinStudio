"""账户页 `/account` 与设置页 `/settings`（卡 t_3336ea07）

为什么单独一个模块而不是继续往 `panel/app.py` 里堆：

* `app.py` 已 3000+ 行、且多张卡并发在改它，新增 40 行渲染代码只会增加冲突面；
* 这两页本身**没有服务端业务逻辑**——模板只出骨架（加载骨架 / 空槽 / 隐藏的退出登录），
  真数据一律由 `panel/static/system-pages.js` 去 fetch `/api/*`。所以路由层只剩
  「渲染哪个模板 + 套上页头统计」两件事。

契约（与卡片一致）：

* 未登录时不做任何判断——`app.py` 的 `_auth_gate` 中间件在路由之前就把非白名单路径
  302 到 `/login?next=<原路径>`，因此这里不需要也不该重复鉴权逻辑；
* 模板热更新即可生效（Jinja `FileSystemLoader` 每次渲染读盘），不需要重启面板；
* 页面里出现的每个数字都由前端从接口取，路由层不注入任何业务统计，避免
  「模板里硬编码一个看似合理的数字」。
"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

#: 本模块负责的页面 id → 模板文件名（也是 `<body data-page>` 的取值）
PAGES: dict[str, str] = {
    "account": "account.html",
    "settings": "settings.html",
    "adjudication": "adjudication.html",
}

#: 渲染函数签名（由 app.py 传入 `render`，避免循环 import）
Renderer = Callable[..., str]


def _header_stats() -> dict[str, Any] | None:
    """页头 Tab 上的素材/镜头计数。

    读不到（库不可达等）就返回 None——base.html 里 `{% if stats %}` 会让计数整体不渲染，
    页面本身照常出骨架与失败提示。**绝不填 0**：0 是一个会骗人的「真实数字」。
    """
    from . import db  # 局部 import：避免 app → page_routes → app 的环

    try:
        return db.stats()
    except Exception:  # noqa: BLE001 - 页头计数不该让整页 500
        return None


def _page_asset_version(static_dir: Any, filename: str = "system-pages.js") -> str:
    """静态 JS 缓存击穿参数（按 mtime）。"""
    try:
        return str(int((static_dir / filename).stat().st_mtime))
    except OSError:
        return "1"


def register(app: FastAPI, *, render: Renderer, static_dir: Any) -> None:
    """把单页挂上去。由 `app.py` 在创建 `app` 之后调用一次。"""

    def _page(page_id: str) -> Callable[[Request], Any]:
        template = PAGES[page_id]

        def view(request: Request) -> Any:
            title_map = {"account": "账户", "settings": "设置", "adjudication": "广告裁决队列"}
            ctx: dict[str, Any] = {
                "title": title_map.get(page_id, page_id),
                "nav": page_id,
                "stats": _header_stats(),
            }
            if page_id == "adjudication":
                from . import adjudication as adj_mod
                data = adj_mod.queue()
                ctx.update({
                    "rows": data["rows"],
                    "summary": data["summary"],
                    "page_v": _page_asset_version(static_dir, "adjudication.js"),
                })
            else:
                ctx["page_v"] = _page_asset_version(static_dir, "system-pages.js")

            body = render(
                template,
                **ctx,
            )
            return HTMLResponse(
                body,
                # 会话/能力/版本都是实时态：页面本身不许被中间层缓存住
                headers={"Cache-Control": "no-store"},
            )

        return view

    for page_id in PAGES:
        view = _page(page_id)
        view.__name__ = f"{page_id}_page"
        view.__doc__ = f"{PAGES[page_id]} 页面（骨架 + 前端取数）"
        app.get(f"/{page_id}", response_class=HTMLResponse, include_in_schema=False)(view)
