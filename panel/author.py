"""author.py — 「这条素材是谁做的」的唯一词汇表与纯判据（卡 t_d00fe8e4）。

为什么单开一个模块
------------------
`accepted 素材必须有 author` 这条规则原本只活在测试的断言里，于是它在**入库路径上
不成立**：B 站单条导入既不写 `assets.author`，bvid 也不进 `up_videos`，展示层的兜底
又写死了一个真实 UP 主名字，结果 4 条「百万剪辑狮」被静默并进「火兰朋克」的专柜
（专柜显示 80，真值 76）。软规则要靠人记住，硬规则要靠代码挡住 —— 判据写在这里，
`panel/db.py`（展示兜底）、`panel/importer.py`（解析/登记）、`scripts/ingest.py`
（入库闸）、`scripts/backfill_author.py`（存量补齐）共用同一份，谁也不能自己发明口径。

本模块**不打网络、不连库、零第三方依赖**，所以能被任何入口 import（面板、worker、
子进程 ingest、一次性脚本、pytest）。
"""
from __future__ import annotations

import re
from typing import Any

#: 解析不到创作者时**唯一**允许的中性桶名。绝不允许复用任何真实博主的名字。
#: 历史事故：这里曾是 `'火兰朋克'`（「有 bvid 就是本站 UP 主」的旧假设）。单博主时代
#: 它无害；多博主 + 单条导入之后，它把每一支解析失败的片子都并进那个真人的专柜，
#: 既污染计数又让用户以为素材没收录 —— 是数据 Integrity 地雷，不是兜底。
AUTHOR_UNRESOLVED_LABEL = "未识别博主"

#: 全部中性桶名：展示层可以用它判「这一组不是真人」，写库时禁止把任何真人名字当兜底。
AUTHOR_PLACEHOLDER_LABELS = (AUTHOR_UNRESOLVED_LABEL, "未知YouTube频道", "未知来源")

#: 「拿不到作者」的统一原因前缀。`assets.reject_reason` 与
#: `batch_job_items.error_reason` 都以它开头 —— 于是一条素材被哪个闸拦住
#: 可以直接 grep，不用翻日志猜。
AUTHOR_UNRESOLVED = "author_unresolved"

#: 作者声明键，顺序与 `schema/006` 触发器 `fn_assets_bvid` 里的
#: `coalesce(rights->>'author', rights->>'up_name', rights->>'uploader')` **完全一致**。
#: 判据不一致的话：Python 以为有作者、库里触发器算出来是空，闸就形同虚设。
AUTHOR_RIGHTS_KEYS = ("author", "up_name", "uploader")

#: 「平台可识别素材」的判据：有 bvid，或 origin_url 落在 B 站/YouTube 域名。
#: 只有这类素材**结构上应该**能拿到作者。本地上传（local_upload / local_scan）没有
#: 这个字段 —— 它要不要进博主专柜是产品口径（卡 t_d00fe8e4 交 chief/用户拍板），
#: 不许在这一层替用户决定，所以闸对它不生效。
PLATFORM_URL_RE = re.compile(r"bilibili\.com|b23\.tv|youtube\.com|youtu\.be", re.IGNORECASE)

BV_RE = re.compile(r"^(BV[0-9A-Za-z]{10})$")


class AuthorUnresolved(RuntimeError):
    """拿不到创作者。**必须**让调用方拒绝落库，不许兜底成任何真人名字。"""


def is_placeholder_author(name: Any) -> bool:
    """这串是不是中性桶名（而不是某个真实博主）。"""
    return str(name or "").strip() in AUTHOR_PLACEHOLDER_LABELS


def is_real_author(name: Any) -> bool:
    """能不能当「真人作者」用：非空、不是占位符、不是纯空格。"""
    value = str(name or "").strip()
    return bool(value) and not is_placeholder_author(value)


def is_platform_asset(bvid: Any, origin_url: Any) -> bool:
    """这条素材是不是「平台来的、所以理应查得到作者」。"""
    bv = str(bvid or "").strip()
    if bv:
        return True
    return bool(PLATFORM_URL_RE.search(str(origin_url or "")))


def declared_author_from_rights(rights: Any) -> str:
    """只读 `rights` 的声明作者；空串/纯空格按「没有」处理（与触发器同判据）。"""
    if not isinstance(rights, dict):
        return ""
    for key in AUTHOR_RIGHTS_KEYS:
        value = str(rights.get(key) or "").strip()
        if value:
            return value
    return ""


def up_video_owner(cur: Any, bvid: Any) -> dict[str, Any] | None:
    """从 `up_videos` 取这支片子的博主真值（**不打网络**）；没有真名字就返回 None。

    `up_videos` 是抓取阶段的正本：批量导入（kind=mid）枚举时就写好了，单条导入由
    `owner_meta_for_bvid` 解析后补登记。命中就用它，绝不再打一次接口。
    只收一个 cursor 参数，所以本模块依然零依赖 —— 子进程 ingest 也能直接用。
    """
    bv = str(bvid or "").strip()
    if not bv:
        return None
    cur.execute(
        "SELECT bvid, up_mid, up_name, title, "
        "       EXTRACT(epoch FROM pubdate)::bigint AS pubdate, duration_sec, origin_url "
        "  FROM up_videos WHERE bvid = %s", (bv,))
    row = cur.fetchone()
    if not row:
        return None
    rec = dict(row) if isinstance(row, dict) else dict(
        zip(("bvid", "up_mid", "up_name", "title", "pubdate", "duration_sec", "origin_url"), row))
    name = str(rec.get("up_name") or "").strip()
    if not is_real_author(name):
        return None
    return {
        "bvid": str(rec.get("bvid") or bv),
        "up_mid": int(rec.get("up_mid") or 0),
        "up_name": name,
        "title": str(rec.get("title") or ""),
        "pubdate": int(rec.get("pubdate") or 0),
        "duration_sec": int(rec.get("duration_sec") or 0),
        "origin_url": str(rec.get("origin_url") or ""),
    }


def platform_author(cur: Any, rights: Any, bvid: Any) -> str:
    """这条素材**现在**能不能拿到作者：rights 声明 → up_videos 真值；拿不到返回空串。

    入库闸与存量回填共用这一个判据。这里绝不猜名字、也绝不返回任何兜底真人名字 ——
    展示层的兜底在 `panel/db.py::_AUTHOR_EXPR`，那里只允许本模块的中性桶名。
    """
    return declared_author_from_rights(rights) or (up_video_owner(cur, bvid) or {}).get("up_name", "")


def missing_author_reason(cur: Any, *, bvid: Any, origin_url: Any, rights: Any,
                          stored_author: Any = None) -> str:
    """入库闸的**唯一**判据：返回 `''`（放行）或一条以 `author_unresolved` 开头的拒绝原因。

    为什么只抽出一个函数而不是散落各处：这条规则今天只活在测试断言里，于是它在
    **入库路径上不成立**（卡 t_d00fe8e4 实测 4 条 accepted 无 author）。判据写成函数、
    被 `scripts/ingest.py` 的两道（闸前 + 落库后复核）和测试共用，才不会出现
    「测试以为有闸、代码里其实没闸」的分叉。

    参数
      cur            只用来读 `up_videos`（批量导入 lane 的作者就是从这里来的）
      stored_author  落库后复核时传库里的真值；闸前留 None，走 rights/up_videos 声明
    本地上传（既没 bvid 也没平台链接）**不受这条约束** —— 它结构上没有作者字段，
    「无作者的本地素材要不要进博主专柜」是产品口径，不由这个函数替用户决定。
    """
    if not is_platform_asset(bvid, origin_url):
        return ""
    if stored_author is not None:
        got = str(stored_author or "").strip()
        if is_real_author(got):
            return ""
        return (f"{AUTHOR_UNRESOLVED}: 落库后复核 assets.author 为空"
                f"（bvid={bvid or '(无)'} / origin_url={origin_url or '(无)'}）—— "
                f"说明这条是从 author 闸之外落进来的，拒收")
    got = platform_author(cur, rights, bvid)
    if is_real_author(got):
        return ""
    return (f"{AUTHOR_UNRESOLVED}: 平台素材 bvid={bvid or '(无)'} "
            f"origin_url={origin_url or '(无)'} 拿不到作者 —— rights 里没有 author/up_name/"
            f"uploader，up_videos 也没有该 bvid 的记录；拒绝 accepted，"
            f"请先跑 scripts/backfill_author.py 或在导入时解析 /x/web-interface/view 补作者")


def parse_bili_view(payload: Any, *, expect_bvid: str = "") -> dict[str, Any]:
    """把 `/x/web-interface/view` 的响应压成落库需要的最小元数据。**纯函数，不打网络。**

    只认真值：`data.owner.name` / `data.owner.mid` / `data.title` 任一缺失就
    `AuthorUnresolved`。绝不猜、绝不吃调用方给的兜底名 —— 猜一次的代价是把 A 的片子
    挂到 B 的专柜下，而且用户在按博主视图里根本看不出来。

    实测（2026-10-30，卡 t_d00fe8e4）该接口**无需登录态、无需 wbi 签名**即返回
    `code=0`，所以这里不涉及任何 cookie/凭据。
    """
    if not isinstance(payload, dict):
        raise AuthorUnresolved(f"view 响应不是 JSON 对象: {type(payload).__name__}")
    code = payload.get("code")
    if code != 0:
        raise AuthorUnresolved(
            f"bilibili view code={code} message={str(payload.get('message') or '')[:80]!r}")
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        raise AuthorUnresolved("bilibili view 的 data 不是对象")
    owner = data.get("owner") or {}
    if not isinstance(owner, dict):
        raise AuthorUnresolved("bilibili view 的 data.owner 不是对象")

    name = str(owner.get("name") or "").strip()
    raw_mid = owner.get("mid")
    bvid = str(data.get("bvid") or "").strip()

    if expect_bvid and bvid and bvid != expect_bvid:
        # 接口给的是另一支片子。串片很隐蔽：库里 bvid 对、内容错，拆镜/打标全跑错片。
        raise AuthorUnresolved(f"bilibili view 返回 bvid={bvid} ≠ {expect_bvid}（拒绝串片）")
    if expect_bvid and not bvid:
        bvid = expect_bvid
    if not name:
        raise AuthorUnresolved("bilibili view 缺 data.owner.name")
    if raw_mid is None or str(raw_mid).strip() == "":
        raise AuthorUnresolved("bilibili view 缺 data.owner.mid（登记 up_videos 需要它）")
    try:
        mid = int(str(raw_mid))
    except ValueError:
        raise AuthorUnresolved(f"bilibili view 的 owner.mid 非法: {raw_mid!r}") from None
    if mid <= 0:
        raise AuthorUnresolved(f"bilibili view 的 owner.mid 非正: {mid}")
    title = str(data.get("title") or "").strip()
    if not title:
        raise AuthorUnresolved("bilibili view 缺 data.title")

    return {
        "bvid": bvid,
        "title": title,
        "up_mid": mid,
        "up_name": name,
        "duration_sec": int(data.get("duration") or 0),
        "pubdate": int(data.get("pubdate") or 0),
        "origin_url": f"https://www.bilibili.com/video/{bvid}" if bvid else "",
        # 封面：view 接口的 data.pic，与标题同一次响应（0 额外请求）。
        # 这里只取原值，http→https 的归一统一在落库侧做（panel/covers.py）。
        "cover_url": str(data.get("pic") or "").strip(),
    }


def ingest_rights_from_owner(meta: Any) -> dict[str, Any]:
    """博主真值 → 入库 `--rights` 载荷（`author`/`up_name`/`uploader`/`up_mid` 全填上）。

    为什么四个键都写：`schema/006` 的触发器按 `author → up_name → uploader` 顺序取，
    而 `schema/019` 的存量回填与 `scripts/backfill_author.py` 各自读不同键；写全四个
    是「一处生成、处处一致」，比让每个下游各自猜键名便宜。
    `up_mid` 存成字符串：触发器做的是 `rights->>'up_mid'` 的 text→bigint 显式 cast，
    JSON 里的数字走 `->>` 也一样出字符串，但空串会让 cast 抛异常（被触发器的
    EXCEPTION 块吞成 NULL）—— 所以我们只在有值时才写这个键。
    """
    if not isinstance(meta, dict):
        raise AuthorUnresolved(f"owner meta 不是 dict: {type(meta).__name__}")
    name = str(meta.get("up_name") or "").strip()
    if not is_real_author(name):
        raise AuthorUnresolved("拒绝拼 rights：没有真作者名（不许落一条无作者的 accepted）")
    rights: dict[str, Any] = {
        "status": str(meta.get("status") or "personal_research"),
        "author": name,
        "up_name": name,
        "uploader": name,
    }
    bvid = str(meta.get("bvid") or "").strip()
    if bvid:
        rights["bvid"] = bvid
    mid = meta.get("up_mid")
    if mid is not None and str(mid).strip():
        try:
            mid_i = int(str(mid))
        except ValueError:
            raise AuthorUnresolved(f"up_mid 非法: {mid!r}") from None
        if mid_i > 0:
            rights["up_mid"] = str(mid_i)
    return rights
