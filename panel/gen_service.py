"""gen_service.py — 复刻闭环的业务层：bundle 导出、产物登记、裁判落库、人审回灌（卡 t_2096011b）。

边界（这是本模块存在的全部理由）
--------------------------------
**面板不生成。** 生成执行器（ComfyUI / 云端 API）在面板之外：面板只做三件事 ——
把「这一镜的意图」打包成可携带的 bundle、把回来的产物登记进 `gen_jobs`、
用 `panel/gen_judge.py` 的像素级实测与意图对账，然后把命中率写成 `prompt_fidelity`。

四条硬边界，都写在代码里而不是靠自觉：

1. **产物只落 `DATA_ROOT/gen/<job_id>/`**。`register_output()` 对传入路径做
   `resolve()` + `is_relative_to(gen_root())` 断言 —— 把 `../../etc/…` 或数据根之外
   的文件登记成「生成产物」会直接 400，也就堵死了「用 gen 目录读任意文件」这条路。
2. **bundle 永不含第三方原片**。zip 里只有 `prompt.json` / `README.txt` 和**本库已有的
   关键帧 jpg 原字节**（不重编码、不缩放，尺寸口径的唯一真源是 `panel/keyframes.py`
   的「原生长边」）。测试钉的是「jpg 字节数与磁盘原图逐字节相等」。
3. **未审不得成片**。`promote()` 必须带 `reviewed_by`；schema/035 还有一条 CHECK
   拦住了绕过应用层直接 `UPDATE status='imported'` 的写法。
4. **`prompt_fidelity` 只有一个数据源**：`gen_jobs.verdict`。聚合是全量重算
   （先删后插，同一事务），不是增量累加 —— 所以重复裁判同一个 job 不会把 n 加两次。

失败模式（写码前列，逐条有测试）
--------------------------------
1. `target_model` 不校验 → 脏值进数据集。→ `Literal` 闭集 + DB DOMAIN 双闸。
2. `shot_ids` 空/重复/超长 → 空 zip 或一次拖 5000 镜。→ 去重保序 + 上限 `MAX_BUNDLE_SHOTS`。
3. 关键帧不在盘上 → 造个假图塞进 zip。→ 直接抛 `BundleError`（缺哪一镜写进 detail）。
4. 产物路径穿越 / 是符号链接逃出去。→ 上面第 1 条的落点断言（`resolve()` 后才比）。
5. 文件解不开时装作测完。→ `measure_video()` 抛错，`judge_job` 把 job 落 `failed`
   并写 `error`，**绝不写 verdict**。
6. 未经人审就回灌。→ `ReviewRequired`（HTTP 409）。
7. 回灌重复入队。→ 复用 `local_import._existing_keys()` 的双键判重（origin_url + bvid），
   命中就返回已有队列，不再插第二条。
8. 阈值/字典漂移后旧判决被重新解释。→ `verdict.judge_version` 落库，聚合时只认
   当前版本（`JUDGE_VERSION`），旧版本判决不参与 `prompt_fidelity`。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import config, db, gen_judge, paths, prompt_template

#: bundle 允许的目标模型。「正本之争」的处理方式见 schema/035 的头注释：库里是
#: 两张表各一份字面 CHECK（`CREATE DOMAIN IF NOT EXISTS` 被本机 PG 拒绝），
#: 由 `tests/test_gen_closed_loop_t_2096011b.py` 把两份 CHECK 与本元组逐字比对。
TARGET_MODELS: tuple[str, ...] = ("h3", "kling", "veo", "generic")

#: `gen_jobs.status` 的闭集（与 schema/035 的 CHECK 同源）
STATUSES: tuple[str, ...] = ("bundle", "rendered", "judged", "imported", "failed")

#: 模板版本水位（写进 prompt.json 的 tpl_version，与 shots.prompt_tpl_version 同源）
TEMPLATE_VERSION = prompt_template.TEMPLATE_VERSION

#: 一次批量导出最多几镜（防「一次拖 5000 镜」把面板内存吃穿）
MAX_BUNDLE_SHOTS = int(os.environ.get("INSP_BUNDLE_MAX_SHOTS", "200"))

#: `media_type` 筛选里代表「生成产物」的伪取值与来源标记（真标记在 `assets.source`）。
#: 正本在 `panel/db.py` —— 排除子句与这里的取值必须同一个常量，改一处就会让
#: 「默认不进检索面」静默失效（media_type 本身是受控词表 + trigger 校验，
#: 塞 `generated` 会被库拒，见 PLAN §2.2）。
GENERATED_MEDIA_TYPE = db.GENERATED_MEDIA_TYPE
GENERATED_SOURCE = db.GENERATED_SOURCE

_BVID_PREFIX = "gen:"
_JOB_ID = re.compile(r"^[0-9]{1,12}$")


class BundleError(ValueError):
    """bundle 打不出来（镜头不存在 / 关键帧缺 / 参数不合法）。→ HTTP 400/404。"""


class GenJobNotFound(LookupError):
    """`job_id` 不在 `gen_jobs` 里。→ HTTP 404。"""


class UnsafeOutputPath(BundleError):
    """登记产物路径越出 `DATA_ROOT/gen/`。→ HTTP 400。"""


class ReviewRequired(RuntimeError):
    """未经人审就想回灌成库内素材。→ HTTP 409。"""


# --------------------------------------------------------------------------- #
# gen 根
# --------------------------------------------------------------------------- #
def gen_root() -> Path:
    """产物根目录：`INSP_GEN_ROOT` > `DATA_ROOT/gen`。

    为什么不加进 `panel/config.py` 的常量表：config.py 此刻正被另外两张卡在飞改
    （并发工作树），路径在这里读一次 env 就够，而且 `gen_root()` 是函数 ——
    测试里 monkeypatch env 立刻生效，不需要重启进程。
    """
    raw = (os.environ.get("INSP_GEN_ROOT") or "").strip()
    return Path(raw).expanduser().resolve() if raw else (config.DATA_ROOT / "gen")


def job_dir(job_id: int) -> Path:
    """`gen_root()/<job_id>`，job_id 必须是纯数字（路径形状闸门）。"""
    token = str(int(job_id))
    if not _JOB_ID.match(token):
        raise UnsafeOutputPath(f"非法 job_id：{job_id!r}")
    return paths.safe_child(gen_root(), token)


def guard_output_path(raw: str | Path, job_id: int) -> Path:
    """把调用方给的产物路径钉在 `gen_root()/<job_id>/` 之内。

    先 `resolve()`（跟随符号链接）再比 `is_relative_to`：`gen/7/link -> /etc/x.mp4`
    这种「形状合法、落点跑了」的写法必须在登记时就拒掉，而不是等裁判去读。
    """
    root = gen_root()
    want = job_dir(job_id)
    p = Path(str(raw)).expanduser()
    resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise UnsafeOutputPath(f"产物必须落在 {root} 之内，收到 {resolved}")
    if not resolved.is_relative_to(want.resolve()):
        raise UnsafeOutputPath(f"job {job_id} 的产物必须落在 {want} 之内，收到 {resolved}")
    if not resolved.is_file():
        raise BundleError(f"产物文件不存在：{resolved}")
    return resolved


# --------------------------------------------------------------------------- #
# A. bundle
# --------------------------------------------------------------------------- #
_SHOT_SQL = """
    SELECT s.shot_id, s.asset_id, s.idx, s.dur_sec, s.tags, s.keyframe_path,
           s.prompt_image_tpl, s.prompt_video_tpl, s.prompt_tpl_version,
           s.dominant_hex, s.key_hex, s.hue_bucket, s.key_hue_bucket,
           s.brightness, s.saturation, s.motion_band, s.motion_value,
           a.title AS asset_title, a.local_path, a.width, a.height
      FROM shots s
      JOIN assets a ON a.id = s.asset_id
     WHERE s.shot_id = ANY(%(ids)s::bigint[])
     ORDER BY s.shot_id
"""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def keyframe_file(row: dict[str, Any]) -> Path:
    """这一镜的关键帧 jpg（**原生长边**，bundle 里不重编码、不缩放）。

    `shots.keyframe_path` 是库里的列，值可能被人工改写过 —— 所以仍要断言它落在
    `KEYFRAME_ROOT` 之内（否则 bundle 会变成「按 DB 内容读任意文件」的口子）；
    落点不合格或文件不在，就回退到约定路径 `<KEYFRAME_ROOT>/<asset_id>/<idx>.jpg`
    （两处都没有 → `BundleError`，绝不塞占位图）。
    """
    root = config.KEYFRAME_ROOT
    stored = row.get("keyframe_path")
    if stored:
        p = Path(str(stored)).expanduser()
        if p.is_file():
            rp = p.resolve()
            if rp.is_relative_to(root.resolve()):
                return rp
    try:
        return paths.resolve_keyframe(str(row["asset_id"]), f"{int(row['idx'])}.jpg")
    except (paths.UnsafePath, paths.MissingFile) as exc:
        raise BundleError(
            f"shot {row['shot_id']} 的关键帧不在盘上（{exc}）—— bundle 需要首帧，缺帧就明说") from exc


def prompt_payload(row: dict[str, Any], target_model: str,
                   fragments: dict[str, Any] | None = None) -> dict[str, Any]:
    """一行 shots → `prompt.json` 的 11 个键（卡面点名的那份）。

    **一律现算，不读 `shots.prompt_image_tpl/prompt_video_tpl` 的存量文本。**
    这不是洁癖，是本卡验收第 1 条实测出来的真缺陷：shot 2851 的存量
    `prompt_video_tpl` 里没有 `[Camera]` 行，而它的 `tags.camera='push-in'` 与
    `prompt_tpl_version='tpl_v1'` 都在 —— 版本号对得上、内容却是旧的。原因是
    `camera` 标签是 `backfill_camera_geo` 在模板刷完**之后**才写进去的，
    `prompt_tpl_version` 这种「模板版本水位」根本表示不了「输入变过」。
    照存量走，bundle 交给生成器的话就静默丢了运镜意图，而整个命中率账本
    正是拿这句话去对账的 —— 假 prompt 比缺 prompt 危险得多。
    现算与 `scripts/fill_prompt_templates.py` 用的是同一个纯函数
    （`prompt_template.build_prompts`），所以「面板导出的」与「库里刷的」同源。
    （存量文本仍然有价值：作为「措辞随输入漂移」的对照，见 EVIDENCE 的缺陷记录。）

    `codes` 写成 `{kind: code}` 映射而不是卡面示意的数组：裁判对账要按维取
    （camera 归 camera、景别归景别），数组会把 kind 丢掉。这是本卡对口径的一处
    收紧，已写进 PLAN 与 README。
    """
    if target_model not in TARGET_MODELS:
        raise BundleError(f"target_model 必须是 {TARGET_MODELS} 之一，收到 {target_model!r}")

    frags = fragments if fragments is not None else prompt_template.load_fragments()
    computed = prompt_template.build_prompts(row, frags)
    return {
        "shot_id": int(row["shot_id"]),
        "tpl_version": computed["version"],
        "prompt_image_tpl": computed["prompt_image"],
        "prompt_video_tpl": computed["prompt_video"],
        "codes": computed["codes"],
        "missing": computed["missing"],
        "dur_sec": round(float(row["dur_sec"]), 3) if row.get("dur_sec") is not None else None,
        "dominant_hex": row.get("dominant_hex"),
        "key_hex": row.get("key_hex"),
        "target_model": target_model,
    }


README_TMPL = """UpinStudio 复刻 bundle · shot {shot_id}{n_shots_hint} · 目标模型 {target_model}
==============================================================

这个压缩包里有什么（{layout}）
------------------------------
  prompt.json      这一镜的技法意图（tpl_version={tpl_version}）。
                   `codes` 是 {{kind: code}}，逐字对齐库内枚举：
                     shot_scale → 景别、camera → 运镜、lighting → 光线推断、mood → 情绪。
                   `missing` 列出**库里没有实测依据**的维度 —— 那些维度在
                   prompt 文本里就是没有这一行，不是被省略了（宁缺勿编）。
                   `dominant_hex` / `key_hex` 是这一镜的面积主色与显著色。
  first_frame.jpg  首帧关键帧，库里那张的**原字节**（原生长边，没有缩放、没有重编码）。
  README.txt       本说明。
{batch_hint}
怎么喂给生成端
--------------
1. 图生视频（推荐路径）：`first_frame.jpg` 作为首帧条件图，
   `prompt.json` 里的 `prompt_video_tpl` 整段作为视频 prompt（`prompt_image_tpl`
   给只想出一张静帧的情况）。
2. ComfyUI：把上面两样接到你现成的 workflow 的 Load Image 与 CLIP Text Encode 节点。
   本面板**不代替你编排 workflow**，也不发起任何生成请求。
3. 云端 API：`prompt_video_tpl` 当 prompt，`first_frame.jpg` 当首帧图上传。
   模型措辞差异（同样的镜头事实在不同模型上怎么说更好）请落在你自己的模板层，
   `target_model` 字段就是为这一步准备的。

生成完了怎么回来
----------------
把产物放到本机 `{gen_hint}`，然后在面板登记/裁判：

  POST /api/gen/jobs            {{"shot_id": {shot_id}, "target_model": "{target_model}",
                                 "output_path": "<gen 目录内的相对路径>", "seed": 1234,
                                 "engine": "comfyui-h3"}}
  POST /api/gen/jobs/{{job_id}}/judge

裁判跑的是与本库同一套**像素级实测器**（光流测运镜、人脸几何测景别粗档、
Lab ΔE 测色板），不调用任何 VLM。命中率账本：

  GET /api/gen/fidelity?target_model={target_model}

纪律
----
* 生成产物**默认不进检索面**：它们落在 `gen/` 与 `gen_jobs` 里，库内 17 万镜的
  分面与统计不受影响。
* 要正式入库必须**先人审**：`POST /api/gen/jobs/{{job_id}}/promote` 必须带
  `reviewed_by`，为空会被库的 CHECK 直接拒绝。未经人审不得当成片。
* 本 bundle 不含任何第三方原片，只含本库已有的单帧关键帧与由它派生的文字。
"""


def readme_text(payload: dict[str, Any], *, n_shots: int = 1) -> str:
    """人话说明。批量包只在 zip 根上放**一份** README（说清「下面每个 shot_<id>/ 都是
    独立一镜」），不逐镜复制同样的字 —— 重复文本让 zip 变大，也让人不知道该看哪份。
    """
    return README_TMPL.format(
        shot_id=payload["shot_id"], target_model=payload["target_model"],
        tpl_version=payload["tpl_version"] or "-", gen_hint=f"{gen_root()}/<job_id>/",
        n_shots_hint=f" ×{n_shots}" if n_shots > 1 else "",
        batch_hint=(f"批量包：共 {n_shots} 镜，每镜一个目录 `shot_<shot_id>/`，"
                    f"目录内容与上面的单镜结构一致。" if n_shots > 1 else ""),
        layout="prompt.json + first_frame.jpg + README.txt" if n_shots == 1
        else "shot_<id>/prompt.json + shot_<id>/first_frame.jpg + README.txt")


def _write_bundle(zf: zipfile.ZipFile, payload: dict[str, Any], jpg: Path,
                  *, prefix: str) -> None:
    zf.writestr(zipfile.ZipInfo(f"{prefix}prompt.json"),
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    info = zipfile.ZipInfo(f"{prefix}first_frame.jpg",
                           date_time=datetime.now(timezone.utc).timetuple()[:6])
    info.compress_type = zipfile.ZIP_STORED      # jpg 已经是压缩过的，二次压缩只是白费 CPU
    with jpg.open("rb") as f:
        zf.writestr(info, f.read())


def build_bundle(shot_ids: Sequence[int], target_model: str, *,
                 conn=None) -> tuple[str, bytes]:
    """若干镜 + 一个目标模型 → `(zip 文件名, zip 字节)`。

    内存口径：单镜 bundle 直接进内存（关键帧是 jpg，几 MB 量级）；批量走同一通道，
    上限由 `MAX_BUNDLE_SHOTS` 闸住。批量导出是「人拿来喂生成器」的动作，不是热路径。
    """
    ids: list[int] = []
    for raw in shot_ids or []:
        try:
            sid = int(raw)
        except (TypeError, ValueError):
            raise BundleError(f"shot_ids 里出现非整数：{raw!r}") from None
        if sid <= 0:
            raise BundleError(f"shot_id 必须是正整数：{sid}")
        if sid not in ids:
            ids.append(sid)
    if not ids:
        raise BundleError("shot_ids 为空 —— 没有要导出的镜头")
    if len(ids) > MAX_BUNDLE_SHOTS:
        raise BundleError(f"一次最多导出 {MAX_BUNDLE_SHOTS} 镜，收到 {len(ids)}")
    if target_model not in TARGET_MODELS:
        raise BundleError(f"target_model 必须是 {TARGET_MODELS} 之一，收到 {target_model!r}")

    own = conn is None
    c = db.connect() if own else conn
    try:
        with c.cursor() as cur:
            cur.execute(_SHOT_SQL, {"ids": ids})
            rows = cur.fetchall()
        found = {int(r["shot_id"]) for r in rows}
        absent = [i for i in ids if i not in found]
        if absent:
            raise BundleError(f"库里没有这些镜头：{absent}")
        frags = prompt_template.load_fragments(c)

        buf = io.BytesIO()
        payloads: list[dict[str, Any]] = []
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for row in rows:
                payload = prompt_payload(row, target_model, fragments=frags)
                jpg = keyframe_file(row)
                payloads.append(payload)
                prefix = "" if len(rows) == 1 else f"shot_{payload['shot_id']}/"
                _write_bundle(zf, payload, jpg, prefix=prefix)
            zf.writestr("README.txt", readme_text(payloads[0], n_shots=len(payloads)))
        data = buf.getvalue()
    finally:
        if own:
            c.close()

    if len(payloads) == 1:
        name = f"bundle_shot{payloads[0]['shot_id']}_{target_model}.zip"
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        name = f"bundle_{len(payloads)}shots_{target_model}_{stamp}.zip"
    return name, data


# --------------------------------------------------------------------------- #
# B. gen_jobs
# --------------------------------------------------------------------------- #
def _require_model(target_model: str) -> str:
    if target_model not in TARGET_MODELS:
        raise BundleError(f"target_model 必须是 {TARGET_MODELS} 之一，收到 {target_model!r}")
    return target_model


def create_job(shot_id: int, target_model: str, *, seed: int | None = None,
               engine: str | None = None, output_path: str | None = None,
               conn=None) -> dict[str, Any]:
    """登记一次生成任务。`output_path` 给了就直接进 `rendered`（产物已在 gen/ 里）。"""
    _require_model(target_model)
    sid = int(shot_id)
    own = conn is None
    c = db.connect() if own else conn
    try:
        with c.cursor() as cur:
            cur.execute(_SHOT_SQL, {"ids": [sid]})
            row = cur.fetchone()
        if not row:
            raise GenJobNotFound(f"shot {sid} 不存在")
        payload = prompt_payload(row, target_model,
                                 fragments=prompt_template.load_fragments(c))
    finally:
        if own:
            c.close()

    out: Path | None = None
    status = "bundle"
    if output_path:
        # 还没拿到 job_id，无法断言「在 gen/<job_id>/ 内」—— 先落一个 pending 路径，
        # 真正的闸门在 register_output() 里做（那时 job_id 已知）。
        out = Path(str(output_path)).expanduser()

    with db.write_connect() as w, w.cursor() as cur:
        cur.execute(
            """
            INSERT INTO gen_jobs (shot_id, target_model, prompt_snapshot, tpl_version,
                                  seed, engine, output_path, status)
            VALUES (%(sid)s, %(model)s, %(snap)s::jsonb, %(ver)s, %(seed)s, %(engine)s,
                    %(out)s, %(status)s)
            RETURNING job_id, created_at
            """,
            {"sid": sid, "model": target_model,
             "snap": json.dumps(payload, ensure_ascii=False, sort_keys=True),
             "ver": payload["tpl_version"], "seed": seed, "engine": engine,
             "out": str(out) if out else None, "status": status})
        rec = cur.fetchone()
        w.commit()
    return get_job(int(rec["job_id"]))


def register_output(job_id: int, output_path: str | Path, *, seed: int | None = None,
                    engine: str | None = None) -> dict[str, Any]:
    """把落在 `gen/<job_id>/` 里的产物登记回来（状态 → `rendered`）。"""
    get_job(job_id)          # 先验 job 存在（不存在 → GenJobNotFound → 404）
    p = guard_output_path(output_path, job_id)
    with db.write_connect() as w, w.cursor() as cur:
        cur.execute(
            """
            UPDATE gen_jobs
               SET output_path = %(p)s,
                   status = CASE WHEN status IN ('bundle','rendered','judged','failed')
                                 THEN 'rendered' ELSE status END,
                   seed = COALESCE(%(seed)s, seed),
                   engine = COALESCE(%(engine)s, engine)
             WHERE job_id = %(jid)s
            """,
            {"p": str(p), "seed": seed, "engine": engine, "jid": int(job_id)})
        w.commit()
    return get_job(job_id) | {"resolved_output": str(p), "sha256": _sha256_file(p)}


def get_job(job_id: int, *, conn=None) -> dict[str, Any]:
    own = conn is None
    c = db.connect() if own else conn
    try:
        with c.cursor() as cur:
            cur.execute("SELECT * FROM gen_jobs WHERE job_id = %(jid)s",
                        {"jid": int(job_id)})
            row = cur.fetchone()
    finally:
        if own:
            c.close()
    if not row:
        raise GenJobNotFound(f"gen job {job_id} 不存在")
    return _job_dict(row)


def list_jobs(*, shot_id: int | None = None, target_model: str | None = None,
              status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit), 500))
    with db.connect() as c, c.cursor() as cur:
        cur.execute(
            """
            SELECT * FROM gen_jobs
             WHERE (%(sid)s::bigint is null or shot_id = %(sid)s::bigint)
               AND (%(model)s::text is null or target_model = %(model)s::text)
               AND (%(status)s::text is null or status = %(status)s::text)
             ORDER BY job_id DESC
             LIMIT %(lim)s
            """,
            {"sid": shot_id, "model": target_model, "status": status, "lim": lim})
        rows = cur.fetchall()
    return [_job_dict(r) for r in rows]


def _job_dict(row: dict[str, Any]) -> dict[str, Any]:
    snap = row.get("prompt_snapshot")
    if isinstance(snap, str):
        snap = json.loads(snap)
    verdict = row.get("verdict")
    if isinstance(verdict, str):
        verdict = json.loads(verdict)
    out = dict(row)
    out["prompt_snapshot"] = snap or {}
    out["verdict"] = verdict
    out["codes"] = (snap or {}).get("codes")
    out["missing"] = (snap or {}).get("missing")
    out["created_at"] = str(row["created_at"]) if row.get("created_at") else None
    out["judged_at"] = str(row["judged_at"]) if row.get("judged_at") else None
    return out


# --------------------------------------------------------------------------- #
# C. 裁判
# --------------------------------------------------------------------------- #
def judge_job(job_id: int, *, frame_index: int = 0) -> dict[str, Any]:
    """跑实测 → 落 verdict → 重算命中率账本。

    失败路径**不写 verdict**：解不开/读不到就落 `failed` + 原因。把异常兜底成
    「全维未命中」会让 prompt_fidelity 凭空少掉一截命中率，那是假数据里最坏的一种。
    """
    job = get_job(job_id)
    if not job.get("output_path"):
        raise BundleError(f"gen job {job_id} 还没有产物路径，无从实测")
    try:
        # 路径闸门也在 try 内：文件不在盘上同样要落 `failed`（状态机不许停在
        # 'rendered' 假装「还能再判」，否则队列面板会一直把它当待办）。
        p = guard_output_path(job["output_path"], job_id)
        measured = gen_judge.measure_video(p, palette_frame_index=int(frame_index))
        verdict = gen_judge.judge(job["prompt_snapshot"], measured)
    except Exception as exc:  # noqa: BLE001 —— 落库要能看见原因，但不能把半成品当判决
        with db.write_connect() as w, w.cursor() as cur:
            cur.execute("UPDATE gen_jobs SET status = 'failed' WHERE job_id = %(j)s",
                        {"j": job_id})
            w.commit()
        raise BundleError(f"裁判失败（job {job_id} 已落 failed）：{exc}") from exc

    with db.write_connect() as w, w.cursor() as cur:
        cur.execute(
            """
            UPDATE gen_jobs
               SET verdict = %(v)s::jsonb, judged_at = now(),
                   status = CASE WHEN status = 'imported' THEN status ELSE 'judged' END
             WHERE job_id = %(j)s
            """,
            {"v": json.dumps(verdict, ensure_ascii=False, sort_keys=True), "j": job_id})
        w.commit()
    refreshed = refresh_fidelity()
    return get_job(job_id) | {"fidelity": refreshed}


def verdict_units(conn=None) -> list[tuple[str, str, str, bool]]:
    """`[(kind, code, target_model, hit)]` —— `prompt_fidelity` 的唯一计数来源。

    只认当前 `JUDGE_VERSION` 的判决：阈值一改，旧判决的含义就变了，继续混进账本
    等于用两把不同的尺子量同一个数（规则「展示端与告警端必须同源」在这里的落点）。
    """
    own = conn is None
    c = db.connect() if own else conn
    try:
        with c.cursor() as cur:
            cur.execute(
                """
                SELECT target_model, verdict FROM gen_jobs
                 WHERE verdict IS NOT NULL AND status IN ('judged','imported')
                 ORDER BY job_id
                """)
            rows = cur.fetchall()
    finally:
        if own:
            c.close()
    out: list[tuple[str, str, str, bool]] = []
    for r in rows:
        verdict = r["verdict"]
        if isinstance(verdict, str):
            verdict = json.loads(verdict)
        if (verdict or {}).get("judge_version") != gen_judge.JUDGE_VERSION:
            continue
        for kind, code, hit in gen_judge.fidelity_units(verdict):
            out.append((kind, code, r["target_model"], hit))
    return out


def refresh_fidelity() -> dict[str, Any]:
    """从 `gen_jobs.verdict` **全量重算** `prompt_fidelity`（单一数据源、幂等）。

    为什么全量删插而不是增量 UPDATE：n/hit 是聚合量，增量累加会在「同一 job 重判」
    「阈值改版」「判决被人工删掉」三种情况下漂成对不上账的数字。表里最多几百行
    （维度 × code × 模型），重算一遍是毫秒级，换来的是「账本永远能从明细复现」。
    """
    units = verdict_units()
    agg: dict[tuple[str, str, str], list[int]] = {}
    for kind, code, model, hit in units:
        slot = agg.setdefault((kind, code, model), [0, 0])
        slot[0] += 1
        slot[1] += 1 if hit else 0
    rows = [(k, c, m, n, h) for (k, c, m), (n, h) in sorted(agg.items())]
    with db.write_connect() as w, w.cursor() as cur:
        cur.execute("DELETE FROM prompt_fidelity")
        if rows:
            cur.executemany(
                """
                INSERT INTO prompt_fidelity (kind, code, target_model, n, hit, updated_at)
                VALUES (%s, %s, %s, %s, %s, now())
                """, rows)
        w.commit()
    return {"rows": len(rows), "units": len(units)}


def list_generated_assets(*, limit: int = 200) -> list[dict[str, Any]]:
    """显式筛出来的生成产物资产（`assets.source='generated'`）。

    不走 `db.list_assets(include_generated=True)` 再在 Python 里滤：那条 SQL 要对
    **全部**资产做 shots 聚合（782 片 × 17 万镜的 count/filter），只为拿几行生成产物
    付整表聚合的代价不划算。这里是一条只碰 `idx_assets_source` 的轻查询。
    """
    lim = max(1, min(int(limit), 1000))
    with db.connect() as c, c.cursor() as cur:
        cur.execute(
            """
            SELECT a.id, a.source, a.source_ref, a.origin_url, a.local_path,
                   a.duration_sec, a.width, a.height, a.quality_status,
                   a.reject_reason, a.ingested_at,
                   (SELECT count(*) FROM shots s WHERE s.asset_id = a.id) AS shot_count,
                   g.job_id AS from_gen_job, g.reviewed_by, g.target_model,
                   g.promoted_job_id
              FROM assets a
              LEFT JOIN gen_jobs g ON g.promoted_bvid = a.source_ref
             WHERE a.source = %(src)s
             ORDER BY a.id DESC
             LIMIT %(lim)s
            """, {"src": GENERATED_SOURCE, "lim": lim})
        rows = cur.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["ingested_at"] = str(d.get("ingested_at")) if d.get("ingested_at") else None
        d["duration_sec"] = float(d["duration_sec"]) if d.get("duration_sec") is not None else None
        out.append(d)
    return out


def fidelity_rows(*, target_model: str | None = None, kind: str | None = None) -> list[dict[str, Any]]:
    with db.connect() as c, c.cursor() as cur:
        cur.execute(
            """
            SELECT kind, code, target_model, n, hit,
                   round((hit * 100.0 / nullif(n, 0))::numeric, 1)::float8 AS hit_pct,
                   updated_at
              FROM prompt_fidelity
             WHERE (%(model)s::text is null or target_model = %(model)s::text)
               AND (%(kind)s::text is null or kind = %(kind)s::text)
             ORDER BY kind, hit * 100.0 / nullif(n, 0) DESC, code
            """,
            {"model": target_model, "kind": kind})
        rows = cur.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["updated_at"] = str(d.get("updated_at")) if d.get("updated_at") else None
        out.append(d)
    return out


# --------------------------------------------------------------------------- #
# B'. 人审回灌（走现有 local_import 通道）
# --------------------------------------------------------------------------- #
def promote(job_id: int, reviewed_by: str) -> dict[str, Any]:
    """把已审过的产物经**现有 local_import 通道**入队。

    为什么这一步必须过 `local_import`：自己 INSERT 一行 `assets` 就等于再造一条入库
    通路（判重、落点、队列状态机各一份，两处口径必然漂移）。所以这里只做三件事：
      1. 把产物复制进 `incoming/gen/`（复用 `_unique_path` 的撞名不覆盖）；
      2. `local_import.create_job(kind='local_scan', …, asset_source='generated')`
         —— 队列行、判重、`total_items` 口径全部沿用既有实现；
      3. `gen_jobs.status='imported'` + `reviewed_by`。schema/035 的 CHECK 保证
         没有 `reviewed_by` 的行根本写不进 `imported`。

    真正把它变成 `assets` 行的是 `scripts/batch_worker.py`（现有消费者），
    它会带着 `summary.asset_source='generated'` 去写 `assets.source`，
    于是 `panel/db.py` 的默认排除自动生效 —— 生成内容不会进检索面。
    """
    from . import local_import

    job = get_job(job_id)
    who = (reviewed_by or "").strip()
    if not who:
        raise ReviewRequired(
            f"gen job {job_id} 未经人审：promote 必须带非空 reviewed_by（未经人审不得成片）")
    if job["status"] == "imported" and job.get("promoted_job_id"):
        return job | {"already_imported": True}
    src = guard_output_path(job["output_path"], job_id)

    drop = local_import.ensure_incoming_dir() / "gen"
    drop.mkdir(parents=True, exist_ok=True)
    dest = local_import._unique_path(drop, src.name)
    shutil.copyfile(src, dest)

    size = dest.stat().st_size
    cand = local_import.Candidate(
        path=dest, title=dest.name,
        bvid=_BVID_PREFIX + local_import.fingerprint_content(_sha256_file(dest)),
        size=size)
    known_origins, known_bvids = local_import._existing_keys([cand.origin_url], [cand.bvid])
    if cand.bvid in known_bvids or cand.origin_url in known_origins:
        dest.unlink(missing_ok=True)
        raise BundleError(f"这个产物已经在导入队列或已入库（{dest.name}），不重复入队")

    created = local_import.create_job(
        "local_scan", [cand],
        source=f"{GENERATED_SOURCE}:gen_job={job_id}",
        rejected=[],
        asset_source=GENERATED_SOURCE)
    with db.write_connect() as w, w.cursor() as cur:
        cur.execute(
            """
            UPDATE gen_jobs
               SET reviewed_by = %(who)s,
                   promoted_job_id = %(q)s,
                   promoted_bvid = %(bvid)s,
                   status = 'imported'
             WHERE job_id = %(j)s
            """,
            {"who": who[:120], "q": int(created["job_id"]), "bvid": cand.bvid,
             "j": job_id})
        w.commit()
    return get_job(job_id) | {"import_queue": created, "promoted_file": str(dest)}


# --------------------------------------------------------------------------- #
# 只读辅助（给路由与验收脚本用）
# --------------------------------------------------------------------------- #
def target_model_check_values(conn=None) -> dict[str, list[str]]:
    """从 `pg_constraint` 读出两张表 `target_model` 的合法取值集合（契约测试用）。

    库里的 CHECK 是「字面两份」，这个函数就是把它们拉回来和
    `TARGET_MODELS` 逐字比对的读端 —— 等价于 DOMAIN 的单一定义效果，但 DDL 可读。
    返回形如 `{'gen_jobs': ['h3', ...], 'prompt_fidelity': [...]}`。
    """
    own = conn is None
    c = db.connect() if own else conn
    try:
        with c.cursor() as cur:
            cur.execute("""
                SELECT rel.relname AS tbl, pg_get_constraintdef(rc.oid) AS def
                  FROM pg_constraint rc
                  JOIN pg_class rel ON rel.oid = rc.conrelid
                  JOIN pg_attribute at ON at.attrelid = rc.conrelid
                 WHERE rc.contype = 'c'
                   AND at.attname = 'target_model'
                   AND rel.relname IN ('gen_jobs', 'prompt_fidelity')
                   AND rc.conname LIKE '%_target_model_check'
            """)
            rows = cur.fetchall()
    finally:
        if own:
            c.close()
    return {r["tbl"]: re.findall(r"'([a-z0-9_]+)'", str(r["def"])) for r in rows}


def ensure_gen_root() -> Path:
    root = gen_root()
    root.mkdir(parents=True, exist_ok=True)
    return root


def job_summary(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """按 status 汇总一屏（长任务可观测面用，数字来自同一份 rows）。"""
    counts: dict[str, int] = {}
    for r in rows:
        counts[str(r.get("status"))] = counts.get(str(r.get("status")), 0) + 1
    return {"total": sum(counts.values()), "by_status": counts}
