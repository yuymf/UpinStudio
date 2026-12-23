#!/usr/bin/env python3
"""容器启动器：先把 FastAPI 应用 import 进来，再交给 uvicorn 跑。

为什么不用 `uvicorn panel.app:app` 一行起
------------------------------------------------
1. **Lite 镜像刻意不装 cv2 / numpy / playwright**，而 `panel/app.py` 顶层
   `from . import design_service`，`design_service.py` 顶层 `import cv2` 等。
   lloyd 那张卡（6 行 try/except 守卫）落地前，Lite 直接 import 必炸。
   这里在 import 失败时注入「不可用」占位模块，把 `LiteFeatureMissing` 映射成
   **503 + 明确文案**（不是 500），让 Lite 老实说「设计逆向只在 Full」。
2. 一旦守卫落地，`from panel import app` 会一次成功，**占位模块不会被注入**
   （见 `_import_app` 的顺序），本文件无需改动。
3. 需要给已创建好的 app 对象挂异常处理器（`app.add_exception_handler`），
   uvicorn CLI 拿不到这个机会。

单 worker 进程：面板的导入任务 / 设计 job 状态都在进程内存里，多 worker 会各看各的。
"""

from __future__ import annotations

import os
import re
import sys
import types

import uvicorn
from fastapi.responses import JSONResponse


class LiteFeatureMissing(RuntimeError):
    """Lite 镜像里访问了 Full-only 的能力（cv2 / numpy / playwright）。"""

    def __init__(self, module: str, attr: str = "") -> None:
        self.module = module
        self.attr = attr
        target = f"{module}.{attr}" if attr else module
        super().__init__(
            f"{target} 只在 Full 镜像提供（Lite 不装 cv2 / numpy / playwright）；"
            f"设计逆向相关路由在 Lite 返回 503。改用 docker-compose.full.yml 获得该能力。"
        )


class _Unavailable:
    """占位可调用对象：被调用/被取属性时抛 LiteFeatureMissing。"""

    def __init__(self, module: str, attr: str = "") -> None:
        self._module = module
        self._attr = attr

    def __call__(self, *args: object, **kwargs: object) -> None:
        raise LiteFeatureMissing(self._module, self._attr)

    def __getattr__(self, item: str) -> "_Unavailable":
        raise LiteFeatureMissing(self._module, self._attr or item)

    def __iter__(self):  # noqa: D401 - 让 `for x in np.array(...)` 也明确报错
        raise LiteFeatureMissing(self._module, self._attr)

    def __repr__(self) -> str:
        return f"<unavailable {self._module}.{self._attr}>"


def _stub_module(name: str) -> types.ModuleType:
    """造一个「任何属性访问都抛 LiteFeatureMissing」的假模块（PEP 562）。"""
    mod = types.ModuleType(name)

    def _module_getattr(attr: str) -> object:
        # FastAPI / pydantic 序列化对象时会做 isinstance(val, (int, np.integer)) 这类反射检查。
        # 如果直接抛异常，会导致所有带非原生类型的 JSONResponse 变成 500。
        # 为这些类型检查返回一个虚拟类（永不匹配任何实例），只有真正调用或实例化时才抛异常。
        if name == "numpy" and attr in {
            "integer", "floating", "ndarray", "number", "bool_", "generic",
            "int64", "int32", "float64", "float32"
        }:
            class _FakeNumpyType:
                def __init__(self, *args, **kwargs):
                    raise LiteFeatureMissing(name, attr)

            _FakeNumpyType.__name__ = attr
            _FakeNumpyType.__qualname__ = f"numpy.{attr}"
            return _FakeNumpyType
        raise LiteFeatureMissing(name, attr)

    mod.__getattr__ = _module_getattr  # type: ignore[attr-defined]
    return mod


def _install_stubs() -> None:
    """注入 cv2 / numpy / playwright 占位模块（只在真包确实缺失时调用）。"""
    for name in ("cv2", "numpy"):
        sys.modules[name] = _stub_module(name)

    pw = _stub_module("playwright")
    sync_api = types.ModuleType("playwright.sync_api")
    # 必须是个真属性：design_service 用 `from playwright.sync_api import sync_playwright`
    sync_api.sync_playwright = _Unavailable("playwright.sync_api", "sync_playwright")  # type: ignore[attr-defined]
    pw.sync_api = sync_api  # type: ignore[attr-defined]
    sys.modules["playwright"] = pw
    sys.modules["playwright.sync_api"] = sync_api


def _drop_partial_panel_modules() -> None:
    """清掉上一次失败的半成品 import（否则重试拿到的是残缺模块）。"""
    for key in [k for k in sys.modules if k == "panel" or k.startswith("panel.")]:
        sys.modules.pop(key, None)


def _import_app():
    try:
        from panel import app as panel_app  # noqa: PLC0415

        return panel_app.app, False
    except ModuleNotFoundError as exc:
        missing = (exc.name or "").split(".")[0]
        if missing not in {"cv2", "numpy", "playwright"}:
            raise
        if os.environ.get("INSP_LITE_STUBS", "1") != "1":
            raise
        print(
            f"[panel_launch] 本镜像没有 {missing}（Lite）→ 注入占位模块，"
            f"设计逆向相关路由将返回 503",
            file=sys.stderr,
            flush=True,
        )
        _drop_partial_panel_modules()
        _install_stubs()
        from panel import app as panel_app  # noqa: PLC0415

        return panel_app.app, True


def _install_lite_handler(app) -> None:
    @app.exception_handler(LiteFeatureMissing)
    async def _lite_feature_missing(request, exc: LiteFeatureMissing):  # noqa: ANN001
        return JSONResponse(
            {
                "ok": False,
                "error": "feature_not_available_in_lite",
                "detail": str(exc),
                "image_flavor": os.environ.get("INSP_IMAGE_FLAVOR", "lite"),
                "path": str(request.url.path),
            },
            status_code=503,
        )

    # 设计逆向的**写**入口必须在进线程池之前就挡住：`/api/design/inspect` 是
    # 异步 job（先 202 再在后台线程里调 playwright），只靠异常处理器会变成
    # 「202 已受理，随后 job 内部失败」—— 对调用方是误导。这里直接 503。
    # 只挡真正需要 cv2/playwright 的动作；GET /design 页面与 job 状态查询照常可用。
    blocked = re.compile(r"^/api/design/(inspect|.+/(regenerate-doc|reanalyze))$")

    @app.middleware("http")
    async def _lite_block_full_only(request, call_next):  # noqa: ANN001
        if request.method not in {"GET", "HEAD", "OPTIONS"} and blocked.match(
            request.url.path
        ):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "feature_not_available_in_lite",
                    "detail": "设计逆向（playwright 截图 + cv2 取色）只在 Full 镜像提供",
                    "image_flavor": "lite",
                    "path": str(request.url.path),
                },
                status_code=503,
            )
        return await call_next(request)


def main() -> None:
    app, stubbed = _import_app()
    if stubbed:
        _install_lite_handler(app)

    host = os.environ.get("INSP_HOST", "0.0.0.0")
    port = int(os.environ.get("INSP_PORT", "3920"))
    print(
        f"[panel_launch] flavor={os.environ.get('INSP_IMAGE_FLAVOR', '?')} "
        f"stubs={'yes' if stubbed else 'no'} listening on {host}:{port}",
        flush=True,
    )
    # 单进程：面板的 job 状态在内存里（见模块 docstring）
    uvicorn.run(
        app,
        host=host,
        port=port,
        workers=1,
        log_level=os.environ.get("INSP_LOG_LEVEL", "info"),
        proxy_headers=True,
        forwarded_allow_ips="*",
        server_header=False,
    )


if __name__ == "__main__":
    main()
