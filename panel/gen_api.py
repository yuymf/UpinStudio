"""gen_api.py — 复刻闭环的面板路由（卡 t_2096011b）。

为什么单独一个模块：`panel/app.py` 已经 4500 行且多张卡并发在改，本卡有 10 个新端点，
全塞进去会让冲突面成倍增长。注册方式与 `panel/page_routes.py` 同源（`register(app)`），
路由面与鉴权仍然由 app.py 统一掌握。

契约（写端点全部要进 `tests/test_web_panel.py::WRITE_ROUTES` 白名单）
--------------------------------------------------------------------
```
POST /api/shots/{shot_id}/bundle        {"target_model": "h3"}            → zip
POST /api/bundle/export                 {"shot_ids":[…], "target_model"}  → zip
GET  /api/gen/jobs                      ?shot_id&target_model&status&limit
GET  /api/gen/jobs/{job_id}
POST /api/gen/jobs                      {"shot_id","target_model","seed?","engine?",
                                          "output_path?"}                 → 201 job
POST /api/gen/jobs/{job_id}/output      {"output_path","seed?","engine?"} → job（登记产物）
POST /api/gen/jobs/{job_id}/judge       ?frame_index=0                    → verdict + 账本计数
POST /api/gen/jobs/{job_id}/promote     {"reviewed_by": "…"}              → 队列 job / 409 未审
GET  /api/gen/fidelity                  ?target_model&kind                → 命中率行
GET  /api/gen/assets                    ?media_type=generated             → 生成产物资产清单
```

三条闸
------
* `target_model` 是 **bundle 的必填参数**：缺失/不在闭集 → 400 并列出合法值。
  这是「模型绑定」落在数据上的唯一位置，不能靠默认值糊过去。
* `output_path` 必须落在 `DATA_ROOT/gen/<job_id>/` 之内 → 否则 400（穿越闸门）。
* `promote` 缺 `reviewed_by` → 409。DB 里还有一条 CHECK 兜住绕过应用层的写法。
"""
from __future__ import annotations

import json
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from . import db, gen_judge, gen_service

Renderer = Callable[..., Any]


def _json_error(code: str, detail: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": code, "detail": detail}, status_code=status)


async def _body(request: Request) -> dict[str, Any] | None:
    """请求体 → dict。不是 JSON 对象就返回 None（调用方给 400，绝不猜成 `{}`）。"""
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001 —— 空体/坏 JSON 都是「客户端错误」，不是服务端异常
        return None
    return data if isinstance(data, dict) else None


def _zip_response(name: str, data: bytes) -> Response:
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


def _model_from(body: dict[str, Any] | None, request: Request) -> str | None:
    """`target_model` 只认调用方给的：body 优先，其次 query。缺了就是缺了。"""
    if body and body.get("target_model"):
        return str(body["target_model"]).strip().lower()
    q = request.query_params.get("target_model")
    return str(q).strip().lower() if q else None


def register(app: FastAPI) -> None:
    """把本卡的路由挂到 app 上（与 `page_routes.register` 同一种注册形状）。"""

    # ------------------------------------------------------------------ A. bundle
    @app.post("/api/shots/{shot_id}/bundle", response_model=None)
    async def api_shot_bundle(shot_id: int, request: Request) -> Response:
        """单镜 bundle：zip(first_frame.jpg + prompt.json + README.txt)。"""
        body = await _body(request)
        model = _model_from(body, request)
        if not model:
            return _json_error(
                "target_model_required",
                f"bundle 必须指定 target_model：{list(gen_service.TARGET_MODELS)}")
        try:
            name, data = await run_in_threadpool(
                gen_service.build_bundle, [shot_id], model)
        except gen_service.BundleError as exc:
            detail = str(exc)
            status = 404 if "不存在" in detail and "库里没有" in detail else 400
            return _json_error("bundle_failed", detail, status)
        return _zip_response(name, data)

    @app.post("/api/bundle/export", response_model=None)
    async def api_bundle_export(request: Request) -> Response:
        """批量 bundle：一个 zip，每镜一个目录。"""
        body = await _body(request)
        if body is None:
            return _json_error(
                "invalid_body",
                '需要 JSON: {"shot_ids": [1,2,3], "target_model": "h3"}')
        ids = body.get("shot_ids")
        if not isinstance(ids, list) or not ids:
            return _json_error("invalid_shot_ids", "shot_ids 必须是非空数组")
        model = _model_from(body, request)
        if not model:
            return _json_error(
                "target_model_required",
                f"bundle 必须指定 target_model：{list(gen_service.TARGET_MODELS)}")
        try:
            name, data = await run_in_threadpool(gen_service.build_bundle, ids, model)
        except gen_service.BundleError as exc:
            return _json_error("bundle_failed", str(exc))
        return _zip_response(name, data)

    # ------------------------------------------------------------------ B. gen_jobs
    @app.get("/api/gen/jobs")
    async def api_gen_jobs(request: Request) -> JSONResponse:
        q = request.query_params
        try:
            rows = await run_in_threadpool(
                gen_service.list_jobs,
                shot_id=int(q["shot_id"]) if q.get("shot_id") else None,
                target_model=q.get("target_model") or None,
                status=q.get("status") or None,
                limit=int(q.get("limit") or 50))
        except ValueError as exc:
            return _json_error("invalid_query", str(exc))
        return JSONResponse({"jobs": rows, "summary": gen_service.job_summary(rows)})

    @app.get("/api/gen/jobs/{job_id}")
    async def api_gen_job(job_id: int) -> JSONResponse:
        try:
            return JSONResponse(await run_in_threadpool(gen_service.get_job, job_id))
        except gen_service.GenJobNotFound as exc:
            return _json_error("not_found", str(exc), 404)

    @app.post("/api/gen/jobs")
    async def api_gen_job_create(request: Request) -> JSONResponse:
        body = await _body(request)
        if body is None:
            return _json_error(
                "invalid_body",
                '需要 JSON: {"shot_id": 123, "target_model": "h3", "seed": 7, '
                '"engine": "comfyui", "output_path": "gen/<job>/out.mp4"}')
        sid = body.get("shot_id")
        if isinstance(sid, bool) or not isinstance(sid, int):
            return _json_error("invalid_shot_id", "shot_id 必须是整数")
        model = body.get("target_model")
        if not isinstance(model, str) or not model.strip():
            return _json_error(
                "target_model_required",
                f"target_model 必填：{list(gen_service.TARGET_MODELS)}")
        seed = body.get("seed")
        if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
            return _json_error("invalid_seed", "seed 必须是整数")
        out = body.get("output_path")
        if out is not None and not isinstance(out, str):
            return _json_error("invalid_output_path", "output_path 必须是字符串")
        try:
            job = await run_in_threadpool(
                gen_service.create_job, sid, model.strip().lower(),
                seed=seed, engine=body.get("engine"), output_path=out)
        except (gen_service.BundleError, gen_service.GenJobNotFound) as exc:
            return _json_error("gen_job_failed", str(exc),
                               404 if "不存在" in str(exc) else 400)
        return JSONResponse(job, status_code=201)

    @app.post("/api/gen/jobs/{job_id}/output")
    async def api_gen_job_output(job_id: int, request: Request) -> JSONResponse:
        """产物已经在 `gen/<job_id>/` 里了 —— 把它登记回来（状态 → rendered）。"""
        body = await _body(request)
        if body is None:
            return _json_error("invalid_body", '需要 JSON: {"output_path": "…"}')
        out = body.get("output_path")
        if not isinstance(out, str) or not out.strip():
            return _json_error("invalid_output_path", "output_path 必须是非空字符串")
        try:
            job = await run_in_threadpool(
                gen_service.register_output, job_id, out.strip(),
                seed=body.get("seed") if isinstance(body.get("seed"), int) else None,
                engine=body.get("engine"))
        except gen_service.GenJobNotFound as exc:
            return _json_error("not_found", str(exc), 404)
        except (gen_service.UnsafeOutputPath, gen_service.BundleError) as exc:
            return _json_error("unsafe_output_path", str(exc))
        return JSONResponse(job)

    # ------------------------------------------------------------------ C. 裁判
    @app.post("/api/gen/jobs/{job_id}/judge")
    async def api_gen_job_judge(job_id: int, request: Request) -> JSONResponse:
        """跑像素级实测并与 `prompt_snapshot` 的意图对账，然后重算命中率账本。"""
        frame_index = request.query_params.get("frame_index")
        try:
            fi = int(frame_index) if frame_index else 0
        except ValueError:
            return _json_error("invalid_frame_index", "frame_index 必须是整数")
        try:
            out = await run_in_threadpool(gen_service.judge_job, job_id, frame_index=fi)
        except gen_service.GenJobNotFound as exc:
            return _json_error("not_found", str(exc), 404)
        except gen_service.BundleError as exc:
            return _json_error("judge_failed", str(exc))
        return JSONResponse(out)

    @app.get("/api/gen/fidelity")
    async def api_gen_fidelity(request: Request) -> JSONResponse:
        q = request.query_params
        model = q.get("target_model") or None
        if model and model not in gen_service.TARGET_MODELS:
            return _json_error("invalid_target_model",
                               f"target_model 必须是 {list(gen_service.TARGET_MODELS)} 之一")
        rows = await run_in_threadpool(
            gen_service.fidelity_rows, target_model=model, kind=q.get("kind") or None)
        return JSONResponse({
            "rows": rows,
            "judge_version": gen_judge.JUDGE_VERSION,
            "target_models": list(gen_service.TARGET_MODELS),
            "note": "n = 可测判决数（hit=null 的测不出一维不计入），命中率 = hit/n。"
                    "账本由 gen_jobs.verdict 全量重算，不是增量累加。",
        })

    # ------------------------------------------------------------------ B'. 回灌
    @app.post("/api/gen/jobs/{job_id}/promote")
    async def api_gen_job_promote(job_id: int, request: Request) -> JSONResponse:
        """人审通过后回灌：复制进 incoming/ 并走现有 local_import 队列。"""
        body = await _body(request)
        if body is None:
            return _json_error("invalid_body", '需要 JSON: {"reviewed_by": "<审核人>"}')
        who = body.get("reviewed_by")
        if not isinstance(who, str) or not who.strip():
            return _json_error(
                "review_required",
                "未经人审不得成片：promote 必须带非空 reviewed_by", 409)
        try:
            out = await run_in_threadpool(gen_service.promote, job_id, who.strip())
        except gen_service.GenJobNotFound as exc:
            return _json_error("not_found", str(exc), 404)
        except gen_service.ReviewRequired as exc:
            return _json_error("review_required", str(exc), 409)
        except (gen_service.BundleError, gen_service.UnsafeOutputPath) as exc:
            return _json_error("promote_failed", str(exc))
        return JSONResponse(out)

    @app.get("/api/gen/assets")
    async def api_gen_assets(request: Request) -> JSONResponse:
        """生成产物的**显式**资产面：只有带 `media_type=generated` 才返回东西。

        这条路由的存在意义就是把「默认不进检索面」做成可证伪的：同一条 SQL、同一个
        `db.list_assets()`，差别只有 `include_generated` 一个参数 —— 于是「不筛就查不到」
        不是前端藏起来，而是数据层根本没取。
        """
        mt = request.query_params.get("media_type") or ""
        wanted = {v.strip().lower() for v in mt.replace(";", ",").split(",") if v.strip()}
        if gen_service.GENERATED_MEDIA_TYPE not in wanted:
            return JSONResponse({
                "assets": [], "total": 0, "included_generated": False,
                "note": "默认检索面不含生成产物；要看得显式带 ?media_type=generated",
            })
        rows = await run_in_threadpool(gen_service.list_generated_assets)
        return JSONResponse({"assets": rows, "total": len(rows),
                             "included_generated": True})
