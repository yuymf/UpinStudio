"""商业信号候选扫描（卡 t_3bdcc58c ③④）：**唯一一份**词表与判据。

为什么要收成一处：CSV 裁决清单（给人点选）与收录期前置拦截（新片挂起）如果是两份
关键词/两套阈值，就会出现「清单里没有、入库却被挂了」或者反过来 —— 那是最难查的
一类不一致。两边都调 `scan()`。

判据来自 chief 在生产库上的实测（卡面原文数字）：
    关键词命中 104 条 / 786 条视频；整条恰饭嫌疑只有 4 条；
    正则有意义的命中 ≈ 4/104 ⇒ 误伤率约 96%。
所以：
* **默认只出候选，不改状态**（`weak` 档）—— 判定广告只能人来做；
* 只有**密度档**（`strong`）才允许前置拦截自动挂 `pending_review`，因为它对应的
  正是那 4 条「整条就是广告」的形态，而不是 100 条误伤。
* 挂起 ≠ 删除：`quality_status='pending_review'` 一行不删、文件不动，可一键回。

零新算力：只读 `assets.transcript_text` / `transcript_srt` / `title`，纯正则。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from . import usability

#: 商业口播词表（正本）。`由.*冠名` 这类是**模式**，其余按子串命中。
#: 这份清单直接来自卡面的粗扫口径（chief 的 ad4 扫描），改词表等于改判定，
#: 必须同批改 `tests/test_usability_gate_t_3bdcc58c.py` 里的误伤反例。
PHRASES: tuple[str, ...] = (
    "本期由", "感谢金主", "广告", "赞助", "推广", "品牌方", "下单", "优惠码", "优惠券",
    "同款", "链接在", "评论区置顶", "双十一", "618", "代言", "联名", "试用装", "购买",
    "商品卡", "小黄车", "自营", "旗舰店", "促销", "折扣", "点击链接", "合作", "恰饭",
    "官方指定",
)

#: 模式项（正则），与 PHRASES 一起参与命中。只允许**有界**通配，防跨整段吞匹配。
PATTERNS: tuple[str, ...] = (r"由.{0,12}冠名",)

#: 命中次数下限：单次命中绝大多数是正常口语（「合作」一年说几十次），
#: 卡面的粗扫就是用 ≥2 得到 104 条。
MIN_HITS = 2

#: 密度档（每千字命中数）：卡面实测 >3 恰好圈出那 4 条「整条恰饭」。
STRONG_DENSITY = 3.0

#: 整条挂起的下限：密度够高且命中够密，才敢在无人确认时改状态。
STRONG_MIN_HITS = 6

_TERM_RE = re.compile("|".join([re.escape(p) for p in PHRASES] + list(PATTERNS)))
_CUE_RE = re.compile(
    r"(\d+):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d+):(\d{2}):(\d{2})[,.](\d{3})"
)


def hits(text: str | None) -> dict[str, int]:
    """逐词命中计数（含模式，模式记在 `<pattern>` 名下不计入单词榜）。"""
    if not text:
        return {}
    out: dict[str, int] = {}
    for p in PHRASES:
        n = text.count(p)
        if n:
            out[p] = n
    for pat in PATTERNS:
        n = len(re.findall(pat, text or ""))
        if n:
            out[pat] = n
    return out


def total_hits(text: str | None) -> int:
    return sum(hits(text).values())


def density(hit_total: int, chars: int) -> float:
    """每千字命中数。`chars<=0` 返回 0（除零不能靠运气）。"""
    if chars <= 0:
        return 0.0
    return round(hit_total * 1000.0 / chars, 2)


def located_seconds(srt: str | None, terms: Iterable[str] | None = None) -> dict[str, Any]:
    """把商业词落到 SRT cue 上，算「可定位的赞助秒数」+ 首尾时间码。

    只认**命中 cue 的时长之和**：这是「这段口播占了多久」，不是整片时长。
    解析不出 cue（没有 SRT / 时间轴坏了）时返回 0 秒 + `parsed=False`，
    调用方必须把它与「真的没有广告段」区分开 —— 测不出 ≠ 没有。
    """
    want = tuple(terms) if terms is not None else PHRASES
    lines = (srt or "").splitlines()
    seconds = 0.0
    stamps: list[float] = []
    parsed = False
    i = 0
    while i < len(lines):
        m = _CUE_RE.search(lines[i])
        if not m:
            i += 1
            continue
        parsed = True
        start = (int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
                 + int(m.group(4)) / 1000.0)
        end = (int(m.group(5)) * 3600 + int(m.group(6)) * 60 + int(m.group(7))
               + int(m.group(8)) / 1000.0)
        # cue 正文 = 时间码之后、直到空行 / 下一条序号或时间码为止。
        # 以前这里是 `lines[i+1:i+4]` + `i += 4`（按「每块 4 行」猜长度）：
        # 两行正文的 SRT 会把下一块的位置算错，**整条 cue 被跳过**（实测：三段里只数出
        # 一段，可定位秒数少算一半）。whisper 的输出正好经常是两行正文，
        # 而这一列是要给人判断「广告段有多长」的证据，少算就是撒谎。
        j = i + 1
        parts: list[str] = []
        while j < len(lines) and j < i + 12:
            ln = lines[j]
            if not ln.strip() or ln.strip().isdigit() or _CUE_RE.search(ln):
                break
            parts.append(ln)
            j += 1
        body = " ".join(parts)
        if any(t in body for t in want) or _TERM_RE.search(body):
            seconds += max(0.0, end - start)
            stamps.append(start)
        i = j if j > i else i + 1
    return {
        "seconds": round(seconds, 1),
        "cues": len(stamps),
        "first_sec": round(min(stamps), 1) if stamps else None,
        "last_sec": round(max(stamps), 1) if stamps else None,
        "parsed": parsed,
    }


def scan(transcript: str | None, srt: str | None = None,
         title: str | None = None) -> dict[str, Any]:
    """一条资产的商业信号（CSV 与前置拦截共用这一个出口）。"""
    text = transcript or ""
    per_term = hits(text)
    n = sum(per_term.values())
    chars = len(text)
    den = density(n, chars)
    loc = located_seconds(srt, tuple(per_term)) if per_term else {
        "seconds": 0.0, "cues": 0, "first_sec": None, "last_sec": None, "parsed": bool(srt)
    }
    title_n = total_hits(title)
    if n >= MIN_HITS and den > STRONG_DENSITY and n >= STRONG_MIN_HITS:
        tier = "strong"
    elif n >= MIN_HITS:
        tier = "weak"
    elif title_n >= MIN_HITS:
        # 标题就写着「广告/推广/联名」——片长可能很短，仍值得人看一眼
        tier = "weak"
    else:
        tier = "clear"
    terms_sorted = sorted(per_term.items(), key=lambda kv: (-kv[1], kv[0]))
    return {
        "tier": tier,
        "hits": n,
        "density_per_1k": den,
        "transcript_chars": chars,
        "terms": [f"{k}:{v}" for k, v in terms_sorted],
        "terms_json": terms_sorted,
        "title_hits": title_n,
        "located_sec": loc["seconds"],
        "located_cues": loc["cues"],
        "first_sec": loc["first_sec"],
        "last_sec": loc["last_sec"],
        "srt_parsed": loc["parsed"],
        "has_transcript": chars > 0,
        "reject_code": usability.reason_code("commercial"),
    }


def should_hold(result: dict[str, Any]) -> bool:
    """前置拦截的唯一判据：只有 strong 档才允许自动挂起。

    误伤率实测约 96%（104 命中 / 4 真恰饭），所以 weak 档**绝不**改状态；
    它进 CSV 供人点选。这条不是保守修辞，是把「不可逆的错」挡在门外。
    """
    return bool(result) and result.get("tier") == "strong"


def hold_if_strong(cur, asset_id: int) -> dict[str, Any] | None:
    """收录期前置拦截（卡 t_3bdcc58c ④）：strong 档挂 `pending_review`，其余一律不动。

    **一份实现，两个调用方**：`scripts/whisper_worker.py`（转写完成后）与
    `scripts/review_commercial_signals.py --apply-hold`（全库补挂）。写第二份的代价
    是「worker 挂了、脚本没挂」这种谁也说不清的偏差，所以这里收口成一处。

    三个性质：
      * 幂等 —— 状态不是 `accepted` 就一行都不动。人已判过的（rejected/放行）不会被
        机器改回去；同一资产重跑不重复挂、不报错。
      * 保守 —— weak 档返回 None（见 `should_hold`）。
      * 可逆 —— 只写 `quality_status`/`reject_reason` 两列；**不删行、不删文件**，
        restore 一条 UPDATE 就回 accepted（用户铁律：禁破坏性删除）。

    `cur` 由调用方提供、**本函数不 commit**：提交时机归调用方，挂起失败绝不能把
    转写事务一起滚掉（worker 里外面包了 try/except）。
    """
    cur.execute("""
        select a.id, a.title, a.transcript_text, a.transcript_srt
          from assets a
         where a.id = %(id)s and a.quality_status = 'accepted'
    """, {"id": asset_id})
    row = cur.fetchone()
    if not row:
        return None
    # `panel/db` 的两个连接（connect / write_connect）都是 `row_factory=dict_row`，
    # 但调用方也可能自带普通 cursor（脚本里 `psycopg.connect()` 默认就是 tuple）。
    # 只按一种形态取会炸成 `KeyError: 0` 或 `TypeError`，而且是在**写路径**上炸，
    # 所以这里两种都认，并且用列名而不是位置（位置法改一次 select 列表就错位）。
    if isinstance(row, dict):
        aid, title, text, srt = (row["id"], row.get("title"),
                                 row.get("transcript_text"), row.get("transcript_srt"))
    else:
        aid, title, text, srt = row[0], row[1], row[2], row[3]
    res = scan(text or "", srt=srt, title=title or "")
    if not should_hold(res):
        return None
    reason = usability.compose_reject_reason(
        "commercial", f"命中 {res['hits']} 次/千字 {res['density_per_1k']}")
    usability.validate_reject_reason(reason, "pending_review")   # 落库前再过一次词表
    cur.execute("""
        update assets
           set quality_status = 'pending_review', reject_reason = %(r)s
         where id = %(id)s and quality_status = 'accepted'
    """, {"r": reason, "id": aid})
    if cur.rowcount == 0:          # 并发下已被别人改走
        return None
    return {"asset_id": aid, "quality_status": "pending_review",
            "reject_reason": reason, "tier": res["tier"], "scan": res}
