"""panel/asr.py — 中文语音转写的**单一真源**（模型解析 + 参数 + 落盘格式）

为什么要有这个模块：
    历史上 `scripts/whisper_worker.py` 把模型写死成 `faster-whisper-base`，
    而 `panel/subtitles.py` 又走另一条 openai-whisper CLI 路径默认 `--model base`。
    两条路径各自漂移的结果是同一批素材出现两种质量的字幕。

契约（改动前先看）：
1. 模型解析顺序固定为 `large-v3-turbo → large-v3 → base`，只认本地已下载的
   CTranslate2 快照目录，**绝不**在服务里静默触发网络下载；
2. 快照必须同时具备 `model.bin` / `config.json` / `tokenizer.json` 才算可用
   （本机 `faster-whisper-medium` 就是缺 `model.bin` 的残缺下载，绝不能被选中）；
3. 转写参数集中在 `TRANSCRIBE_OPTIONS`，worker 与面板共用，任何一处单独改都会
   被 `tests/test_asr_model.py` 打红；
4. `vad_filter` 默认 False：拉片场景要保留片头口播。2026-10-29 复测（asset #1080
   740s 口播 vs asset #1326 101.9s 纯音乐）确认此结论只对**有对白**成立：口播片上
   开 VAD 会丢字（3282 → 2967 字，漏掉「有点玩」「撕了撕了」等真实语句），
   但对**无对白**片它是唯一能整片判死的信号（VAD-on 输出 0 段）。所以不做二选一：
   转写仍不用 VAD，另设 L0 独立 VAD 预检（见下方「无对白防线」）；
5. `hotwords` 注入每窗（faster-whisper ≥1.2 支持），与 `prefix` 互斥所以本模块
   永不设 `prefix`；近音专名纠错不指望 hotwords，由 `TRANSCRIPT_FIXUPS` 文本层兜底；
6. **静音段绝不能把 `hotwords` / `initial_prompt` 回吐成字幕**。事故复现（asset
   #1326）：纯音乐 101.9s 产出 4 句假字幕，第 3 句等于 hotwords 原文、末句结束于
   119.98s（超出片长 18s）。防线见 `analyze_audio` / `sanitize_segments`。
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, NamedTuple

logger = logging.getLogger(__name__)

#: (HuggingFace repo 目录名, 人读标签)，顺序即优先级
MODEL_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("models--deepdml--faster-whisper-large-v3-turbo-ct2", "large-v3-turbo"),
    ("models--Systran--faster-whisper-large-v3", "large-v3"),
    ("models--Systran--faster-whisper-base", "base"),
)

#: 一个可用的 CTranslate2 快照必须齐这三件
REQUIRED_SNAPSHOT_FILES: tuple[str, ...] = ("model.bin", "config.json", "tokenizer.json")

#: 转写参数唯一真源（worker / 面板 / 补跑脚本都从这里取）
TRANSCRIBE_OPTIONS: dict[str, Any] = {
    "beam_size": 5,
    "language": "zh",
    "task": "transcribe",
    "initial_prompt": "以下是普通话内容，请使用简体中文，并加上标点符号。",
    "condition_on_previous_text": False,
    # 拉片要保留片头口播。2026-10-29 A/B（asset #1080 740s 口播）：开 VAD 后
    # 3282 → 2967 字（90.4%），真实语句「有点玩」「撕了撕了」被整句吃掉；而无对白
    # 样本（#1326）开 VAD 直接 0 段。两面结论冲突，故转写保持 False，另用 L0
    # `analyze_audio()` 做**独立的**整片语音占比预检（0.2s/100s，几乎免费）。
    "vad_filter": False,
    # 以下三个是 faster-whisper 的库级幻觉抑制门，取值即库默认值（显式写出来，
    # 不让它们随版本漂移）。如实记录：在 #1326 这类样本上它们是**哑门**——
    # 实测 segment.no_speech_prob 恒为 0.000、avg_logprob ≈ -0.74，即使把
    # no_speech_threshold 压到 0.0（`0.0 > 0.0` 横假）仍是 4 段全出。保留它们
    # 是为了接住「低置信 + 高静音概率」的另一类幻觉，不作为无对白的唯一判据。
    #   no_speech_threshold=0.6：段级「静音概率」超过它且 avg_logprob 低于
    #     log_prob_threshold 时，库直接跳过这段；0.6 是官方默认，收紧到 0.3 会误杀
    #     轻声/气声对白。
    #   log_prob_threshold=-1.0：平均对数概率低于 -1.0（≈ 每 token 0.37）视为不可信；
    #     实测口播样本最低约 -0.9，再紧就会吃掉正常语句。
    #   compression_ratio_threshold=2.4：文本重复度（gzip 压缩比）超过 2.4 判为
    #     「复读机幻觉」并触发回退；越小越容易误杀正常重复口癖。
    "no_speech_threshold": 0.6,
    "log_prob_threshold": -1.0,
    "compression_ratio_threshold": 2.4,
    # 热词注入每一窗（faster-whisper get_prompt，超长截到 max_length//2）。
    # 2026-10-24 A/B（asset #5 40s 样本）：纠不动 Cloud→Claude（近音硬伤），但能稳定
    # Kimi/Skill/Codex 的大小写形态；专名纠错由 TRANSCRIPT_FIXUPS 兜底。
    # 副作用（#1326）：静音段会把这段原文当字幕吐出来 —— 由 L1 泄漏检测拦。
    "hotwords": "Claude Code Cursor Kimi Codex VSCode Skill Usage Model",
}

#: 文本层确定替换表：faster-whisper 对固定近音专名的已知听岔（改文本，不改 ASR）。
#: 键 = ASR 错误形态，值 = 正确写法。只收「本域语料实测必错」的映射，宁缺毋滥：
#: 生产库 50 条转写扫描（2026-10-24）确认 Cloud/CCE 出现 0 次——仅在未来同类
#: 素材出现时纠错，不会污染既有正确文本。边界用 ASCII 环视而非 \b：Python 的
#: \b 是 Unicode 感知的，中文邻字（输入Cloud）会挡住边界导致漏匹配；ASCII 环视
#: 则只避开 Cloudflare / iCloud / NextCloud 这类合法英文复合词。
TRANSCRIPT_FIXUPS: tuple[tuple[str, str], ...] = (
    (r"(?<![A-Za-z0-9])Cloud(?![A-Za-z0-9])", "Claude"),
    (r"(?<![A-Za-z0-9])CCE(?![A-Za-z0-9])", "CC"),
)

_FIXUP_CACHE: list[tuple[re.Pattern[str], str]] = [
    (re.compile(pat), repl) for pat, repl in TRANSCRIPT_FIXUPS
]


def apply_transcript_fixups(text: str) -> str:
    """对一段转写文本应用确定替换表；词边界用 ASCII 字母数字判定，中文邻字不算边界。"""
    for pat, repl in _FIXUP_CACHE:
        text = pat.sub(repl, text)
    return text


# ---------------------------------------------------------------------------
# 无对白 / 幻觉防线（asset #1326 事故复盘）
#
# 事故形态：101.9s 纯音乐片被 large-v3-turbo 编出 4 句字幕，其中一句是
# `TRANSCRIBE_OPTIONS["hotwords"]` 原文，末句结束于 119.98s（超出片长 18s）。
# 实测 segment.no_speech_prob 全为 0.000 / avg_logprob ≈ -0.74 /
# compression_ratio < 1 —— faster-whisper 自带的三个阈值在这类样本上是**哑门**
# （压到 no_speech_threshold=0.0 仍 4 段全出），所以真正的判据是「这段音频里
# 到底有没有语音」，而不是「模型对自己的幻觉有多自信」。
#
# 四层，缺一层就可能再来一次假字幕：
#   L0 analyze_audio()      silero VAD 语音占比 < 阈值 → 整片无对白，不转写（0.2s/100s）
#   L1 prompt_leak_reason() 文本与 hotwords / initial_prompt 高度重合 → 丢弃
#   L2 TRANSCRIBE_OPTIONS   库级幻觉抑制参数（纵深，非唯一防线）
#   L3 sanitize_segments()  时长钳制 + 幻觉黑名单 → 段级清洗
#   L4 清洗后 cues 为空     调用方必须落 `no_speech` 终态，**绝不写 SRT**
# ---------------------------------------------------------------------------

#: L0 门限：VAD 判定的语音时长占音频总时长比例低于此值 → 整片「无对白」。
#: 实测（large-v3-turbo + silero VAD）：#1326 纯音乐 0.00%（0.0s / 101.9s），
#: #1080 口播 94.82%（701.7s / 740.1s）。取 1% 是刻意保守：把有对白判成无对白的
#: 代价（用户彻底丢字幕）远高于漏判，1% 意味着 100s 里要出现 1s 以上人声才放行，
#: 纯音乐 / 纯环境音达不到这个量级。
NO_SPEECH_RATIO_THRESHOLD = float(os.environ.get("INSP_ASR_MIN_SPEECH_RATIO", "0.01"))

#: 短音频（< 3s）VAD 统计不稳，L0 不生效，直接转写交给其他层。
NO_SPEECH_MIN_AUDIO_SEC = 3.0

#: 段尾超出音频实际时长多少秒以内算正常抖动 → 钳到片尾（不算幻觉）
SEGMENT_OVERRUN_TOLERANCE_SEC = 0.5

#: 段尾「超出音频的那一截」占本段时长 ≥ 此比例 → 整段丢弃，否则截断到片尾。
#: 取值 0.5 的依据（生产库 222 条末句超片长的实测分布）：overrun/span 中位 0.72、
#: P90 0.97，其中 171/222 ≥ 0.5；且这些末句 64% 直接命中幻觉黑名单，其余是
#: 「优优独播剧场 / 谢谢大家 / 未经许可不得翻唱」这类同族模板。也就是说末窗时间戳
#: 越过片长时，文本基本是编的 → 整段丢。比例 < 0.5 时只截断（保住片尾真实对白，
#: 只修时间戳），避免「为了修时间戳把最后一句真话吞了」。
SEGMENT_OVERRUN_DROP_RATIO = 0.5

#: 提示词泄漏（词集合口径）：纯拉丁文段里落在 hotwords 词表中的 token 占比 ≥ 此值
PROMPT_LEAK_TOKEN_COVERAGE = 0.80

#: 提示词泄漏（整句口径）：与 initial_prompt 归一化后的相似度 ≥ 此值
PROMPT_LEAK_SEQ_RATIO = 0.60

#: 提示词泄漏（子串口径）的最小长度：短于此值的段不判「落在提示词里」。
#: 没有这道下限，任何单独一个热词（"Cursor" / "Skill"）都会被当成泄漏丢掉，
#: 而真实口播里说一句「用 Cursor 就行」是极其常见的。
PROMPT_LEAK_MIN_SUBSTRING_CHARS = 12

#: 额外黑名单文件（JSON 数组，元素 {"pattern","reason","max_chars","tail_only","exact"}），
#: 追加在 `HALLUCINATION_RULES` 之后。给运维留一个不改代码就能补规则的入口。
BLOCKLIST_FILE_ENV = "INSP_ASR_BLOCKLIST_FILE"

#: 位置闸门限：`tail_only` 规则只在该 cue 起点 ≥ 片长 90%，或它是最后 3 个 cue 之一时生效。
#: 依据（t_89e00ad4，🔴 数据误删）：旧判据是「文本含关键词 + 归一化长度 ≤ N」，完全不看位置，
#: 于是 `订阅` 这类真实口播高频词只要整句够短就被整句删掉 —— 生产库实测在 48 条片上删掉了
#: 71 句片中真实台词（#184 整片讲 RSS/订阅工具，被删 8 句；#114 74.8%「给我们个一键三连」）。
#: 而片尾静音段吐出的套话（感谢观看 / 记得订阅 / 一键三连）绝大多数落在 90% 之后或末尾几句。
TAIL_POSITION_RATIO = 0.90
TAIL_POSITION_LAST_CUES = 3


@dataclass(frozen=True)
class CuePosition:
    """一条 cue 在片中的位置，供 `tail_only` 规则判断「是不是片尾」。

    **判不了位置时一律返回 False（= 保守保留）**：宁可留一句幻觉套话，也不删一句真实台词。
    理由是两类错误的代价不对称 —— 错删真话对用户是不可逆的损失（字幕中间被挖洞，读起来
    是断的），而残留一句套话只是多一行噪声，且能事后用 exact-template 规则补删。
    因此 `duration` 未知（None）时只有「最后 N 个 cue」这条判据还可用；两条判据都判不了
    （duration 与 index/total 都缺）就不删。
    """

    start: float | None = None
    duration: float | None = None
    index: int | None = None
    total: int | None = None

    def in_tail(self) -> bool:
        if self.total is not None and self.index is not None and self.total > 0:
            if self.index >= self.total - TAIL_POSITION_LAST_CUES:
                return True
        if self.start is not None and self.duration and self.duration > 0:
            return float(self.start) >= float(self.duration) * TAIL_POSITION_RATIO
        return False


@dataclass(frozen=True)
class HallucinationRule:
    """一条幻觉形态：正则 + 归类 + 生效长度上限（0 = 不限长度）+ 生效位置。

    三个开关对应三类不同的误判风险：

    * `max_chars`：长度上限。用于「关键词本身在真实口播里也常见」的规则 ——
      `字幕由…提供` 无论多长都是幻觉模板，但 `订阅` 这种词只有整段很短才可疑。
    * `tail_only`：**位置闸**。`outro` / `copyright_notice` 两族是「真实口播里也会出现的
      通用套话」（感谢观看 / 记得订阅 / 一键三连），只有落在片尾窗口才算幻觉；片中命中
      一律保留。旧表没有这个开关，是 t_89e00ad4 误删 71 句真实台词的根因。
    * `exact`：**整串精确匹配**（归一化后全等，`pattern` 字段写模板原文）。给「固定幻觉
      模板」用：模板串可能在片子任何位置冒出来（#156 35.1% / #169 0.0%），但它不可能是一句
      真实口播 —— 所以既不该受位置闸限制，也不该用子串匹配（子串会放宽到别的句子上）。
    """

    pattern: str
    reason: str
    max_chars: int = 0
    tail_only: bool = False
    exact: bool = False


#: 固定幻觉模板（归一化后逐字相等才算命中）：YouTube 中文字幕语料里反复出现的整句。
#: 这条在**任意位置**生效 —— 实测 #156（35.1%）、#169（0.0%）都命中，它们是幻觉不是台词。
OUTRO_TEMPLATE_MINGJING = "请不吝点赞订阅转发打赏支持明镜与点点栏目"

#: 幻觉黑名单正本（唯一一张表，改这里就会同时作用于 worker / 面板 / 补跑脚本）。
#: 全部按 re.IGNORECASE 编译（中文不受影响）。
HALLUCINATION_RULES: tuple[HallucinationRule, ...] = (
    # ── 任意位置生效：字幕组署名 / 网址 / 品牌水印 / 固定模板 ────────────────────
    # 这一组是「独一无二的字符串」：真实口播里不可能有人说出「字幕志愿者 李宗盛」
    # 「优优独播剧场——YoYo Television Series Exclusive」「请不吝点赞…明镜与点点栏目」。
    # 位置闸只服务于「通用套话」，对品牌/模板串加位置闸反而会把幻觉灌回字幕：
    # 实测 86 句 watermark 命中里 43 句落在片中（3.8%~89.9%），全部是这条品牌串。
    HallucinationRule(r"字幕志愿者", "subtitle_credit"),
    HallucinationRule(r"字幕(由|提供|制作|翻译|组)", "subtitle_credit", 24),
    HallucinationRule(r"https?://|www\.", "url"),
    HallucinationRule(r"amara\.org|youtube\.com|\.tv\b", "url", 24),
    HallucinationRule(r"优优独播剧场|YoYo Television|独播剧场", "watermark", 40),
    # 固定幻觉模板：整串精确匹配（任意位置）。#156/#169 就是这一条兜住的。
    HallucinationRule(OUTRO_TEMPLATE_MINGJING, "outro_template", exact=True),
    # 同族变体（多了「试图中文字幕」「有」、或「订阅 转发」重复）：靠高特征前缀兜住。
    # 「请不吝点赞」这 5 个字在真实口播里不存在，但仍给 max_chars 兜底防长句误伤。
    HallucinationRule(r"请不吝点赞", "outro_template", 40),
    # ── 片尾窗口生效（起点 ≥ 90% 片长 或 最后 3 个 cue）────────────────────────
    # 这一组是「真实口播里也会出现的通用套话」：感谢观看 / 一键三连 / 记得订阅。
    # 片中命中一律保留（#184 讲订阅工具被删 8 句、#114 74.8%「给我们个一键三连」）。
    HallucinationRule(r"感谢(观看|收看)", "outro", 24, tail_only=True),
    HallucinationRule(r"一键三连|点赞.{0,6}(订阅|转发)|(赞|三连).{0,2}订阅", "outro", 30, tail_only=True),
    # 「订阅」不再用裸词 + 长度上限，只认**模板形**（求关注 / 记得订阅 / 订阅+关注 /
    # 整句就是一个订阅动作）。裸词规则会把「去订阅所有的内容了」「也可以订阅微博啊」
    # 这种真实台词整句删掉，正是本卡要根治的误判。
    HallucinationRule(
        r"(记得|欢迎|请|求|别忘了|不要忘记|点|点击|一键|三连|关注|赞).{0,4}订阅"
        r"|订阅(关注|一下|我们的频道|我的频道|频道|本频道)"
        r"|^(订阅|一键三连|三连|点赞|关注)$",
        "outro",
        24,
        tail_only=True,
    ),
    HallucinationRule(r"未经许可|不得翻唱|不得转载|版权所有", "copyright_notice", 30, tail_only=True),
)

_MATCH_KEEP = re.compile(r"[0-9a-z\u4e00-\u9fff]+")
_LATIN_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+#.\-]*")
_CJK = re.compile(r"[\u4e00-\u9fff]")


class _CompiledRule(NamedTuple):
    """编译后的规则：`exact` 规则用 `literal`（归一化字面量）比较，其余用 `pattern`。"""

    pattern: re.Pattern[str] | None
    literal: str | None
    reason: str
    max_chars: int
    tail_only: bool


_RULE_CACHE: dict[str, tuple[_CompiledRule, ...]] = {}


def _compiled_rules(extra_path: str = "") -> tuple[_CompiledRule, ...]:
    """编译黑名单（含可选的外部追加文件）。按路径缓存，文件改动需重启进程生效。"""
    cached = _RULE_CACHE.get(extra_path)
    if cached is not None:
        return cached

    rules = list(HALLUCINATION_RULES)
    if extra_path:
        try:
            payload = json.loads(Path(extra_path).read_text(encoding="utf-8"))
            for item in payload:
                rules.append(
                    HallucinationRule(
                        str(item["pattern"]),
                        str(item.get("reason") or "custom"),
                        int(item.get("max_chars") or 0),
                        tail_only=bool(item.get("tail_only")),
                        exact=bool(item.get("exact")),
                    )
                )
        except Exception as exc:  # noqa: BLE001 — 外部规则坏了不能拖垮转写
            logger.error("读取 ASR 幻觉黑名单扩展失败（忽略，继续用内置表）：%s：%s", extra_path, exc)

    compiled = tuple(
        _CompiledRule(
            pattern=None if r.exact else re.compile(r.pattern, re.IGNORECASE),
            literal=_normalize_for_match(r.pattern) if r.exact else None,
            reason=r.reason,
            max_chars=int(r.max_chars),
            tail_only=bool(r.tail_only),
        )
        for r in rules
    )
    _RULE_CACHE[extra_path] = compiled
    return compiled


def _normalize_for_match(text: str) -> str:
    """归一化：只留小写字母 / 数字 / 汉字，抹掉空格标点，便于子串与相似度比较。"""
    return "".join(_MATCH_KEEP.findall((text or "").lower()))


def hallucination_reason(text: str, position: CuePosition | None = None) -> str | None:
    """命中幻觉黑名单则返回归类串（`hallucination:<reason>`），否则 None。

    `position` 是**位置闸**的输入：`tail_only` 规则只在片尾窗口生效（见 `CuePosition`）。
    不传位置时 `tail_only` 规则一律不生效 —— 刻意的保守选择：判不了位置就别删真实台词。
    所有生产调用点（`sanitize_segments` / 清洗脚本 / 审计脚本）都必须传真实位置，
    否则片尾幻觉会留在库里（这是可事后补删的噪声，比错删真话轻）。
    """
    stripped = (text or "").strip()
    if not stripped:
        return "empty"
    compact = _normalize_for_match(stripped)
    in_tail = position.in_tail() if position is not None else False
    for rule in _compiled_rules(os.environ.get(BLOCKLIST_FILE_ENV, "")):
        if rule.tail_only and not in_tail:
            continue
        if rule.max_chars and len(compact) > rule.max_chars:
            continue
        if rule.literal is not None:
            if compact == rule.literal:
                return f"hallucination:{rule.reason}"
            continue
        if rule.pattern is not None and rule.pattern.search(stripped):
            return f"hallucination:{rule.reason}"
    return None


def prompt_leak_reason(
    text: str,
    *,
    hotwords: str | None = None,
    initial_prompt: str | None = None,
) -> str | None:
    """文本是否是 hotwords / initial_prompt 被原样回吐（提示词泄漏）。

    判据三条，任一命中即泄漏：
    1. 归一化后整句落在提示词内部（或其包含整段提示词）——#1326 第 3 句形态；
    2. 纯拉丁文段里 ≥80% 的 token 都在 hotwords 词表里——#1326 第 2 句形态
       （`VSCode Codex VSCode`）。带汉字的段不套这条：真实口播「这个Skill的用法」
       会命中词表但显然不是泄漏；
    3. 与 initial_prompt 的归一化相似度 ≥ 0.6。
    """
    hot = hotwords if hotwords is not None else str(TRANSCRIBE_OPTIONS.get("hotwords") or "")
    prompt = (
        initial_prompt
        if initial_prompt is not None
        else str(TRANSCRIBE_OPTIONS.get("initial_prompt") or "")
    )
    norm = _normalize_for_match(text)
    if len(norm) < 2:
        return None

    # 提示词泄漏（子串口径）：整段落在 hotwords / initial_prompt 里。加最小长度下限，
    # 否则单独一个热词（"Cursor" / "Skill"）会被当成泄漏——真实口播里说「用 Cursor 就行」
    # 是常见形态。（生产库实测：116 条 prompt_leak 命中里有相当一部分是这种单词段。）
    for label, src in (("hotwords", hot), ("initial_prompt", prompt)):
        src_norm = _normalize_for_match(src)
        if not src_norm:
            continue
        long_enough = len(norm) >= PROMPT_LEAK_MIN_SUBSTRING_CHARS
        if norm in src_norm and long_enough:
            return f"prompt_leak:{label}:substring"
        if len(src_norm) >= 6 and src_norm in norm:
            return f"prompt_leak:{label}:substring"


    tokens = [t.lower() for t in _LATIN_TOKEN.findall(text or "")]
    hot_tokens = {t.lower() for t in _LATIN_TOKEN.findall(hot)}
    if len(tokens) >= 2 and hot_tokens and not _CJK.search(text or ""):
        hit = sum(1 for t in tokens if t in hot_tokens)
        if hit / len(tokens) >= PROMPT_LEAK_TOKEN_COVERAGE:
            return "prompt_leak:hotwords:tokens"

    prompt_norm = _normalize_for_match(prompt)
    if len(norm) >= 6 and prompt_norm:
        ratio = difflib.SequenceMatcher(None, norm, prompt_norm).ratio()
        if ratio >= PROMPT_LEAK_SEQ_RATIO:
            return "prompt_leak:initial_prompt:similar"
    return None


def clamp_segment(
    start: float, end: float, duration: float | None
) -> tuple[float, float, str | None]:
    """时长钳制：返回 (start, end, 丢弃原因 or None)。

    `duration` 未知（None）时不做任何裁剪 —— 判不了就不猜。
    """
    s = max(0.0, float(start or 0.0))
    e = max(0.0, float(end or 0.0))
    if e <= s:
        return s, e, "bad_span"
    if duration is None or duration <= 0:
        return s, e, None

    dur = float(duration)
    if s >= dur - 0.05:
        return s, e, "beyond_audio_end"
    if e <= dur + SEGMENT_OVERRUN_TOLERANCE_SEC:
        return s, min(e, dur), None
    overrun = e - dur
    if overrun > max(SEGMENT_OVERRUN_TOLERANCE_SEC, (e - s) * SEGMENT_OVERRUN_DROP_RATIO):
        return s, e, "overrun_audio_end"
    return s, min(e, dur), None


@dataclass(frozen=True)
class AudioProfile:
    """整片音频画像：时长 + VAD 判定的语音时长/占比。"""

    duration: float
    speech_seconds: float
    speech_ratio: float


def analyze_audio(media_path: str | Path, *, sampling_rate: int = 16000) -> tuple[Any, AudioProfile] | None:
    """解码音频并用 silero VAD 统计语音占比（L0 判据）。

    返回 (float32 波形, AudioProfile)；任何异常返回 None。**fail-open** 是刻意的：
    VAD 跑不起来（缺 onnxruntime / 文件损坏）说明「判不了」，不能当成「没语音」
    去吞掉用户字幕。
    """
    try:
        from faster_whisper.audio import decode_audio
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        audio = decode_audio(str(media_path), sampling_rate=sampling_rate)
        duration = len(audio) / float(sampling_rate)
        stamps = get_speech_timestamps(audio, VadOptions())
        speech = sum(
            (float(s["end"]) - float(s["start"])) / float(sampling_rate) for s in stamps
        )
        return audio, AudioProfile(
            duration=duration,
            speech_seconds=speech,
            speech_ratio=(speech / duration if duration > 0 else 0.0),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("VAD 预检不可用，按「有语音」处理（fail-open）：%s", exc)
        return None


def sanitize_segments(
    raw_segments: Iterable[Any],
    duration: float | None,
    *,
    hotwords: str | None = None,
    initial_prompt: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """段级清洗（L1 + L3）：时长钳制 → 空段 → 幻觉黑名单 → 提示词泄漏。

    返回 (保留的 cues, 被丢弃的明细)。丢弃明细带 reason，便于排障与审计。

    **位置闸**：`outro` / `copyright_notice` 这类「通用套话」规则只在片尾窗口生效，
    因此必须给每条 cue 传 `CuePosition`。`index` / `total` 按**转写产出的原始段序**算
    （含稍后被删的段），这样同一条片子重放时位置口径稳定，不会因为删掉前几句
    把后面几句的「最后 3 句」身份改掉。
    """
    segments = list(raw_segments)
    total = len(segments)
    cues: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for index, seg in enumerate(segments):
        text = apply_transcript_fixups(((getattr(seg, "text", "") or "")).strip())
        start, end, span_reason = clamp_segment(
            getattr(seg, "start", 0.0), getattr(seg, "end", 0.0), duration
        )
        if span_reason:
            dropped.append({"start": start, "end": end, "text": text, "reason": span_reason})
            continue
        if not text:
            continue
        position = CuePosition(start=start, duration=duration, index=index, total=total)
        reason = hallucination_reason(text, position) or prompt_leak_reason(
            text, hotwords=hotwords, initial_prompt=initial_prompt
        )
        if reason:
            dropped.append({"start": start, "end": end, "text": text, "reason": reason})
            continue
        cues.append({"start": start, "end": end, "text": text})
    return cues, dropped


#: 素材字幕阶段的终态值：`done`（有真实对白）/ `no_speech`（判定无人声）/ 其他为过程态。
#: UI 与 db 层都按这张表解释，新增状态必须同时改 `panel/db.py` 的映射。
SUBTITLES_NO_SPEECH = "no_speech"

#: 单进程默认线程数；可用 INSP_ASR_THREADS 收紧，但不能超过物理核数
DEFAULT_CPU_THREADS = 16


def default_hub_root() -> Path:
    """HuggingFace hub 缓存根目录（跟随 HF_HUB_CACHE / HF_HOME）。"""
    explicit = os.environ.get("HF_HUB_CACHE")
    if explicit:
        return Path(explicit)
    hf_home = os.environ.get("HF_HOME")
    base = Path(hf_home) if hf_home else Path.home() / ".cache" / "huggingface"
    return base / "hub"


def resolve_cpu_threads() -> int:
    """线程数钳位：外部环境变量只能收紧，不能把机器打满。"""
    ceiling = max(1, (os.cpu_count() or 4))
    raw = os.environ.get("INSP_ASR_THREADS")
    try:
        wanted = int(raw) if raw else DEFAULT_CPU_THREADS
    except ValueError:
        wanted = DEFAULT_CPU_THREADS
    return max(1, min(wanted, ceiling))


@dataclass(frozen=True)
class ModelChoice:
    """一次解析结果：路径 + 人读标签（日志与报表都用标签说话）。"""

    path: Path
    label: str
    repo: str


@dataclass(frozen=True)
class TranscriptionResult:
    """一条素材的转写产物（cues 供上层做任意渲染）。

    `audio` / `dropped` / `no_speech_reason` 是本次事故新增的可审计面：
    调用方（worker / 面板）必须按 `cues` 是否为空决定落 `done` 还是 `no_speech`，
    并把 `no_speech_reason` 写进 `pipeline_status.no_speech_reason` 供排障。
    """

    cues: list[dict[str, Any]]
    text: str
    srt: str
    language: str
    model_label: str
    model_path: str
    audio: AudioProfile | None = None
    dropped: list[dict[str, Any]] = field(default_factory=list)
    no_speech_reason: str | None = None


def _snapshot_dir(repo_dir: Path) -> Path | None:
    """在 `<repo>/snapshots/*` 里挑第一个三件套齐全的快照目录。"""
    snapshots = repo_dir / "snapshots"
    if not snapshots.is_dir():
        return None
    for snap in sorted(snapshots.glob("*")):
        if not snap.is_dir():
            continue
        ok = True
        for name in REQUIRED_SNAPSHOT_FILES:
            f = snap / name
            if not f.is_file() or f.stat().st_size <= 0:
                ok = False
                break
        if ok:
            return snap
        logger.warning("跳过残缺 ASR 快照（缺 %s 之一）：%s", "/".join(REQUIRED_SNAPSHOT_FILES), snap)
    return None


def resolve_whisper_model(hub_root: str | Path | None = None) -> ModelChoice:
    """按 turbo → large-v3 → base 解析本地模型；全不可用直接报错。"""
    root = Path(hub_root) if hub_root is not None else default_hub_root()
    missing: list[str] = []
    for repo, label in MODEL_CANDIDATES:
        snap = _snapshot_dir(root / repo)
        if snap is not None:
            return ModelChoice(path=snap, label=label, repo=repo)
        missing.append(repo)

    raise RuntimeError(
        "本地找不到可用的 faster-whisper 模型（按优先级尝试过："
        + " → ".join(missing)
        + f"），缓存根目录 {root}。请先下载 large-v3-turbo 快照，不要在服务里静默联网下载。"
    )


_MODEL_CACHE: dict[tuple[str, str, str, int], Any] = {}
_MODEL_LOCK = threading.Lock()


def load_model(
    choice: ModelChoice | None = None,
    *,
    cpu_threads: int | None = None,
    device: str = "cpu",
    compute_type: str = "int8",
):
    """加载（并缓存）WhisperModel。默认 CPU int8，绝不抢 GPU 显存。"""
    resolved = choice or resolve_whisper_model()
    threads = int(cpu_threads) if cpu_threads else resolve_cpu_threads()
    key = (str(resolved.path), device, compute_type, threads)
    with _MODEL_LOCK:
        model = _MODEL_CACHE.get(key)
        if model is None:
            from faster_whisper import WhisperModel

            logger.info(
                "加载 ASR 模型 %s（%s，device=%s，compute_type=%s，threads=%d）",
                resolved.label, resolved.path, device, compute_type, threads,
            )
            model = WhisperModel(
                str(resolved.path), device=device, compute_type=compute_type, cpu_threads=threads
            )
            _MODEL_CACHE[key] = model
        return model


def _format_srt_time(sec: float) -> str:
    s = max(0.0, float(sec))
    m, s = divmod(s, 60.0)
    h, m = divmod(m, 60.0)
    ms = int(round((s - int(s)) * 1000))
    if ms >= 1000:  # 四舍五入进位
        ms -= 1000
        s += 1
    return f"{int(h):02d}:{int(m):02d}:{int(s):02d},{ms:03d}"


def format_srt(cues: Iterable[dict[str, Any]]) -> str:
    blocks: list[str] = []
    idx = 0
    for cue in cues:
        text = str(cue.get("text", "")).strip()
        if not text:
            continue
        idx += 1
        blocks.append(
            f"{idx}\n{_format_srt_time(cue['start'])} --> {_format_srt_time(cue['end'])}\n{text}\n"
        )
    return "\n".join(blocks)


def srt_to_text(cues: Iterable[dict[str, Any]]) -> str:
    return "\n".join(str(c.get("text", "")).strip() for c in cues if str(c.get("text", "")).strip())


def _info_duration(info: Any) -> float | None:
    """从 faster-whisper 的 TranscriptionInfo 里取时长；拿不到就返回 None（不猜）。"""
    try:
        value = float(getattr(info, "duration", 0) or 0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def transcribe_file(
    media_path: str | Path,
    *,
    model_path: str | Path | None = None,
    choice: ModelChoice | None = None,
    model: Any | None = None,
    options: dict[str, Any] | None = None,
    cpu_threads: int | None = None,
) -> TranscriptionResult:
    """转写一个音视频文件，返回 cues / 纯文本 / SRT。

    `model_path` 显式指定时优先（供调试与对比实验），否则走共享解析。
    `model` 可直接注入已加载实例（补跑脚本每个进程只加载一次）。

    流程（顺序即防线优先级）：
    1. 解码一次音频 + silero VAD 语音占比（L0）。占比低于阈值 → **不转写**，
       直接返回 cues 为空的 no_speech 结果（本片实测 0.2s 判完，省掉 11.5s 幻觉）；
    2. 用同一个波形喂 transcribe（不二次解码），跑共享参数（L2）；
    3. 段级清洗：时长钳制 + 黑名单 + 提示词泄漏（L1/L3）；
    4. 清洗后为空 → `no_speech_reason` 非空，调用方（L4）落 no_speech 终态，不写 SRT。
    """
    path = Path(media_path)
    if not path.is_file():
        raise FileNotFoundError(f"媒体文件不存在：{path}")

    if model is None:
        if model_path is not None:
            explicit = Path(model_path)
            choice = ModelChoice(path=explicit, label=explicit.name, repo="explicit")
        model = load_model(choice, cpu_threads=cpu_threads)
    resolved = choice or resolve_whisper_model()

    opts = dict(TRANSCRIBE_OPTIONS)
    if options:
        opts.update(options)

    profile: AudioProfile | None = None
    prepared = analyze_audio(path)
    if prepared is not None:
        audio, profile = prepared
        if profile.duration >= NO_SPEECH_MIN_AUDIO_SEC and profile.speech_ratio < NO_SPEECH_RATIO_THRESHOLD:
            logger.info(
                "%s 判定为无对白：VAD 语音占比 %.4f%%（%.2fs/%.2fs）< 阈值 %.2f%%，跳过转写",
                path.name, profile.speech_ratio * 100, profile.speech_seconds,
                profile.duration, NO_SPEECH_RATIO_THRESHOLD * 100,
            )
            return TranscriptionResult(
                cues=[],
                text="",
                srt="",
                language=str(opts.get("language") or ""),
                model_label=resolved.label,
                model_path=str(resolved.path),
                audio=profile,
                dropped=[],
                no_speech_reason=f"no_speech:vad_ratio={profile.speech_ratio:.4f}",
            )
        segments, info = model.transcribe(audio, **opts)
    else:
        # VAD 不可用（fail-open）：退回按路径转写，且不知道音频长度 → 不裁剪时间戳
        segments, info = model.transcribe(str(path), **opts)

    duration = profile.duration if profile is not None else _info_duration(info)
    cues, dropped = sanitize_segments(
        segments,
        duration,
        hotwords=opts.get("hotwords"),
        initial_prompt=opts.get("initial_prompt"),
    )

    no_speech_reason: str | None = None
    if not cues:
        no_speech_reason = (
            "no_speech:all_cues_filtered" if dropped else "no_speech:no_segments"
        )
        logger.info(
            "%s 清洗后无有效字幕（丢弃 %d 段：%s）",
            path.name, len(dropped), sorted({d["reason"] for d in dropped}),
        )

    return TranscriptionResult(
        cues=cues,
        text=srt_to_text(cues),
        srt=format_srt(cues),
        language=getattr(info, "language", opts.get("language", "")) or "",
        model_label=resolved.label,
        model_path=str(resolved.path),
        audio=profile,
        dropped=dropped,
        no_speech_reason=no_speech_reason,
    )


def char_error_rate(reference: str, hypothesis: str) -> float:
    """字符级 CER（Levenshtein / len(ref)），用于样本质量自检。"""
    ref = "".join(ch for ch in reference if not ch.isspace())
    hyp = "".join(ch for ch in hypothesis if not ch.isspace())
    if not ref:
        return 0.0 if not hyp else 1.0
    prev = list(range(len(hyp) + 1))
    for i, rc in enumerate(ref, start=1):
        cur = [i]
        for j, hc in enumerate(hyp, start=1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (rc != hc)))
        prev = cur
    return prev[-1] / len(ref)
