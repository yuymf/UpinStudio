"""prompt_template.py — 技法版 prompt 的确定性拼装（卡 t_23ac7311）。

要解决什么
----------
库里 82% 的镜头已经有 `prompt_image` / `prompt_video`，但那是 VLM 每次现写的
通用句：同一镜重跑两遍措辞就不一样，也没法回答"这个镜头用了哪些技法"。
而素材台的用法是「看到好镜头 → 照着复现」：用户要的是**把这一镜的技法说清楚、
可以复制走**的一段文字。

所以这一层只做一件事：`景别 + 运镜 + 主色/光线 + 情绪` → 固定顺序、固定措辞的
技法版 prompt。措辞不是硬编码在这一层，而是查 `cinematic_techniques` 表
（`kind` + `code` 两个键），这一层只负责**顺序、取舍和确定性**。

三条硬约束
----------
1. **确定性**：`build_prompts()` 是纯函数 —— 同一份输入行任意次调用逐字节相同。
   不取时间、不用随机数、不依赖 dict 迭代顺序（键名写死，片段按 code 查表）。
   验收里那条「同一镜连续生成两次完全一致」的断言守的就是这条。
2. **不编**：缺哪个字段就少哪一行，并把 code 记进 `missing`。没有运镜就不写运镜，
   不要用"电影感运镜"这种话糊过去 —— 假技法比没有技法更坏（用户会照着去复现）。
3. **原句不丢**：技法版写进 `prompt_image_tpl` / `prompt_video_tpl` 两列，
   VLM 原句继续留在 `prompt_image` / `prompt_video` 里当 fallback。两张文本并存，
   谁都不覆盖谁（schema/024）。

用法
----
    from panel import prompt_template as PT
    frags = PT.load_fragments()                 # 一次性拉全字典（按 kind 分桶）
    out = PT.build_prompts(shot_row, frags)     # shot_row 见下
    out["prompt_image"], out["prompt_video"], out["codes"], out["missing"]

`shot_row` 需要这些键（缺了也能跑，只是对应行会缺席）：
    tags(jsonb dict) / dominant_colors / dominant_hex / key_hex / hue_bucket /
    saturation / brightness / dur_sec
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

#: 模板版本 —— 换拼装规则就换这个串，写进 `shots.prompt_tpl_version` 便于回溯
TEMPLATE_VERSION = "tpl_v1"

#: 参与拼装的字典域（editing 不参与：库里没有对应列，剪法是人工按技法查措辞）
FRAGMENT_KINDS = ("shot_scale", "camera", "lighting", "mood")

# --------------------------------------------------------------------------- #
# 渲染输入的唯一声明点（卡 t_ac759aac）
# --------------------------------------------------------------------------- #
#: `build_prompts()` 从 `tags` 里读的键。**加一个就要同步 schema/037 的生成列**，
#: 否则「这个键变了但水位没变」，存量文本会静默说谎（本卡修的就是这件事）。
INPUT_TAG_KEYS = ("shot_scale", "camera", "mood_primary", "color_tone")

#: `build_prompts()` 从 `shots` 读的标量列。同上，必须与 037 的表达式同集合。
INPUT_COLUMNS = ("brightness", "saturation", "dominant_hex", "key_hex",
                 "hue_bucket", "key_hue_bucket", "dur_sec")

#: 标签键 → 技法字典 `kind` 的取码映射。**不同名的只有 mood_primary → mood**，
#: 这层不对称写在这里而不是藏在 SQL 或某句 join 里：谁按同名去查「词表∩字典」，
#: 就会以为字典里没有 mood（实测：那种查法只剩 1 个 mood 值，用例直接失去牙）。
#: `color_tone` 不在这里 —— 它不查字典，是 `infer_lighting()` 的输入。
FRAGMENT_TAG_KEYS = {"shot_scale": "shot_scale", "camera": "camera",
                     "mood_primary": "mood"}

#: 其中三列自己是 STORED 生成列，而 **PG 禁止生成列引用另一根生成列** ⇒ 037 的指纹
#: 表达式只能写它们的**正本底料**。这里把这层映射声明出来，测试就拿它去库里逐条核对
#: （`test_signature_covers_exactly_the_render_inputs`）；没有这张映射表，映射就只活在
#: 一个 SQL 文件的注释里，改 `hue_bucket` 定义的人不会知道指纹跟着要动。
INPUT_COLUMN_PROJECTIONS = {
    "dur_sec": "(end_sec - start_sec)",
    "hue_bucket": "shot_hue_bucket(dominant_hue, dominant_hex)",
    "key_hue_bucket": "shot_key_hue_bucket(key_hue, key_hex)",
}

#: 行标签（顺序即输出顺序，写死在这里而不是靠 dict 顺序）
_LABEL_FRAMING = "Framing"
_LABEL_CAMERA = "Camera"
_LABEL_LIGHT = "Light"
_LABEL_COLOR = "Color"
_LABEL_MOOD = "Mood"
_LABEL_DURATION = "Duration"

#: 饱和度分档（HSV 的 S 均值，0–1）：只用来给"高/中/低饱和"一个稳定措辞
SAT_LOW = 0.20
SAT_HIGH = 0.45

_LOAD_SQL = """
    SELECT kind, code, name_zh, name_en, prompt_fragment, prompt_fragment_zh
      FROM cinematic_techniques
     WHERE kind = ANY(%(kinds)s)
     ORDER BY kind, code
"""


def load_fragments(conn=None) -> dict[str, dict[str, dict[str, Any]]]:
    """把技法字典读成 `{kind: {code: row}}`。传连接就复用，不传自己开只读连接。"""
    from panel.db import connect as _connect  # 延迟导入：本模块要能脱离 DB 单测

    own = conn is None
    c = _connect() if own else conn
    try:
        with c.cursor() as cur:
            cur.execute(_LOAD_SQL, {"kinds": list(FRAGMENT_KINDS)})
            rows = cur.fetchall()
    finally:
        if own:
            c.close()
    out: dict[str, dict[str, dict]] = {k: {} for k in FRAGMENT_KINDS}
    for r in rows:
        out.setdefault(r["kind"], {})[r["code"]] = dict(r)
    return out


# --------------------------------------------------------------------------- #
# 渲染水位：「什么变了就必须重算」的口径（卡 t_ac759aac）
# --------------------------------------------------------------------------- #
#: 待重算谓词（**唯一正本**，刷新脚本 / 测试 / 以后的面板体检都引用这里，不留第二份写法）。
#: 为什么必须带 `tpl_inputs_sig IS NULL`：sig 是生成列，正常永不为空，一旦为空只可能是
#: 「037 还没应用 / 该列被别的分支改成了普通列」—— 那种情况下把行判为**旧**才是安全方向。
PENDING_WHERE = (
    "(s.tpl_inputs_sig IS NULL"
    " OR s.tpl_rendered_key IS DISTINCT FROM (s.tpl_inputs_sig || '@' || %(run_fp)s))"
)

# 渲染输入的字段清单见 INPUT_TAG_KEYS / INPUT_COLUMNS —— 与 schema/037 生成列表达式
# 必须同一集合；测试 `test_input_fields_are_the_signature_columns` 用行为法双向钉住。
def input_fields() -> tuple[str, ...]:
    """build_prompts 消费的全部行内输入，形如 `tags.camera` / `brightness`。"""
    return tuple(f"tags.{k}" for k in INPUT_TAG_KEYS) + INPUT_COLUMNS


def builder_source_sha(path: str | Path | None = None) -> str:
    """本模块源码的 sha256 前 12 位。

    为什么进水位：`TEMPLATE_VERSION` 靠人记得升 —— 这次事故的本质就是「人改了输入、
    没改版本号」。源码哈希把这个「记得」换成「不可能不知道」：拼装规则改一个字，
    `run_fp` 就变，全库自动判旧。宁可多做一次幂等重刷，不可漏做。
    """
    p = Path(path) if path else Path(__file__).resolve()
    return hashlib.sha256(p.read_bytes()).hexdigest()[:12]


def dict_fingerprint(fragments: Mapping[str, Any] | None = None, conn=None) -> str:
    """技法字典的 sha256 前 12 位（`_LOAD_SQL` 的**全行全列**，按 kind/code 排序）。

    为什么全列而不是只 `prompt_fragment`：本函数是失效判据，**过度敏感是安全的**
    （多做一次重刷），**不够敏感是错的**（改了措辞却没人重刷）。字典改一个逗号
    就应该全库重算 —— 这正是 024 文件头自己承认的那句「字典改一个字就会让所有行的
    值过期」，只是当时没有任何机制兑现它。
    """
    if fragments is None:
        fragments = load_fragments(conn)
    canonical = json.dumps(
        {kind: {code: {k: _canon(v) for k, v in sorted(row.items())}
                 for code, row in sorted(bucket.items())}
         for kind, bucket in sorted(fragments.items())},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _canon(value: Any) -> Any:
    """把 DB 值收成可确定序列化的形式（Decimal/日期 → str；None 保留）。"""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)


def render_fingerprint(fragments: Mapping[str, Any] | None = None, conn=None,
                       source_sha: str | None = None) -> str:
    """一次渲染的 `run_fp`：`<模板版本>+<源码sha>+<字典sha>`。

    不含时间、不含随机 —— 同一棵树 + 同一份字典，任意两次跑出同一个串，
    所以「刷过了」这件事在库里是**可比对**的，而不是「我记得跑过」。
    """
    return (f"{TEMPLATE_VERSION}+{source_sha or builder_source_sha()}"
            f"+{dict_fingerprint(fragments, conn)}")


def rendered_key(inputs_sig: str | None, run_fp: str) -> str | None:
    """写进 `shots.tpl_rendered_key` 的复合键：`<行输入指纹>@<run_fp>`。

    `inputs_sig` 一律取**库算好的那一列**（生成列），Python 侧绝不自己重算行指纹 ——
    两套实现迟早漂移，而漂错的代价正是本卡修的那种谎。
    """
    if not inputs_sig:
        return None
    return f"{inputs_sig}@{run_fp}"


# --------------------------------------------------------------------------- #
# 光线推断（仓库里没有 lighting 列，只能从既有字段推；规则写死且有序）
# --------------------------------------------------------------------------- #
def infer_lighting(shot: Mapping[str, Any]) -> str:
    """按固定优先级把 `color_tone` / `brightness` 映射到一个 lighting code。

    顺序就是优先级，改动等于改数据口径 —— 改这里要跟着重跑
    `scripts/fill_prompt_templates.py`，所以规则写得越少越好。
    """
    tags = shot.get("tags") or {}
    tone = str(tags.get("color_tone") or "")
    bright = shot.get("brightness")
    bright = float(bright) if bright is not None else None

    if "逆光" in tone or "剪影" in tone:
        return "silhouette-backlight"
    if "霓虹" in tone or "灯牌" in tone:
        return "neon-practical"
    if bright is not None and bright <= 0.30:
        return "low-key"
    if bright is not None and bright >= 0.70:
        return "high-key"
    if "暖" in tone:
        return "warm-key"
    if "冷" in tone or "蓝" in tone:
        return "cool-ambient"
    return "soft-diffused"


def _sat_word(sat: Any) -> str | None:
    """饱和度 → 固定措辞；没有数值就不给这一档（不猜）。"""
    if sat is None:
        return None
    v = float(sat)
    if v < SAT_LOW:
        return "low-saturation"
    if v < SAT_HIGH:
        return "mid-saturation"
    return "high-saturation"


def _color_line(shot: Mapping[str, Any]) -> str | None:
    """主色行：整镜色调桶 + 显著色点缀 + 饱和档。数据不全就少说，不编。

    口径要点（tuple 027 之后）：`hue_bucket` 是**整镜色调**，由面积主色派生 ——
    画面整体是灰的，它就是 `neutral`；`key_hue_bucket` 才是"画面里最显眼的那块
    颜色"。两者分开写，不再把一个字段当两个用：否则"60% 灰墙 + 20% 红棚"会被写成
    `palette anchored in red`，跟人第一眼的印象正好相反（本卡要修的就是这个）。
    """
    bucket = shot.get("hue_bucket")
    key_bucket = shot.get("key_hue_bucket")
    key_hex = shot.get("key_hex")
    dom_hex = shot.get("dominant_hex")
    if not key_hex and not dom_hex:
        return None
    parts: list[str] = []
    if dom_hex and bucket and bucket != "neutral":
        parts.append(f"overall tone {bucket} ({dom_hex})")
    elif dom_hex:
        parts.append(f"near-neutral overall tone ({dom_hex})")
    if key_hex and key_bucket and key_bucket != "neutral" and key_hex != dom_hex:
        parts.append(f"colour accent {key_bucket} {key_hex}")
    sat_word = _sat_word(shot.get("saturation"))
    if sat_word:
        parts.append(sat_word)
    return ", ".join(parts) + "."


def _dur_text(dur: Any) -> str | None:
    if dur is None:
        return None
    try:
        return f"{float(dur):.2f} s"
    except (TypeError, ValueError):
        return None


def _frag(fragments: Mapping[str, Any], kind: str, code: Any) -> str | None:
    if not code:
        return None
    row = (fragments.get(kind) or {}).get(str(code))
    return row["prompt_fragment"] if row else None


# --------------------------------------------------------------------------- #
# 拼装
# --------------------------------------------------------------------------- #
def build_prompts(shot: Mapping[str, Any],
                  fragments: Mapping[str, Any]) -> dict[str, Any]:
    """一行镜头 → {'prompt_image', 'prompt_video', 'codes', 'missing', 'version'}。

    纯函数：输出只取决于入参与字典内容，不含时间/随机/数据库状态。
    """
    tags = shot.get("tags") or {}
    # `lighting` 没有标签列，是从 color_tone/brightness 推出来的；其余按
    # FRAGMENT_TAG_KEYS 取码 —— 映射只写在这一处（纯函数性质不变：输出只取决于入参）
    codes: dict[str, Any] = {"lighting": infer_lighting(shot)}
    for _tag_key, _kind in FRAGMENT_TAG_KEYS.items():
        codes[_kind] = tags.get(_tag_key)
    missing: list[str] = []
    lines_img: list[str] = []
    lines_vid: list[str] = []

    framing = _frag(fragments, "shot_scale", codes["shot_scale"])
    if framing:
        lines_img.append(f"[{_LABEL_FRAMING}] {framing}")
    else:
        missing.append("shot_scale")

    camera = _frag(fragments, "camera", codes["camera"])
    if camera:
        lines_vid.append(f"[{_LABEL_CAMERA}] {camera}")
    else:
        missing.append("camera")

    light = _frag(fragments, "lighting", codes["lighting"])
    if light:
        lines_img.append(f"[{_LABEL_LIGHT}] {light}")
        lines_vid.append(f"[{_LABEL_LIGHT}] {light}")
    else:
        missing.append("lighting")

    color = _color_line(shot)
    if color:
        lines_img.append(f"[{_LABEL_COLOR}] {color}")
        lines_vid.append(f"[{_LABEL_COLOR}] {color}")
    else:
        missing.append("palette")

    mood = _frag(fragments, "mood", codes["mood"])
    if mood:
        lines_img.append(f"[{_LABEL_MOOD}] {mood}")
        lines_vid.append(f"[{_LABEL_MOOD}] {mood}")
    else:
        missing.append("mood")

    dur = _dur_text(shot.get("dur_sec"))
    if dur:
        lines_vid.append(f"[{_LABEL_DURATION}] {dur}")

    return {
        "version": TEMPLATE_VERSION,
        "codes": codes,
        "missing": missing,
        "prompt_image": "\n".join(lines_img),
        "prompt_video": "\n".join(lines_vid),
    }


def render_for_shot(shot_id: int, conn=None, fragments=None) -> dict[str, Any]:
    """按 shot_id 现算一次（CLI / 面板预览用；批量刷新走 fill_prompt_templates.py）。"""
    from panel.db import connect as _connect

    own = conn is None
    c = _connect() if own else conn
    try:
        with c.cursor() as cur:
            cur.execute("""
                SELECT shot_id, asset_id, idx, dur_sec, tags, brightness, saturation,
                       dominant_colors, dominant_hex, key_hex, hue_bucket, key_hue_bucket
                  FROM shots WHERE shot_id = %(sid)s""", {"sid": int(shot_id)})
            row = cur.fetchone()
        frags = fragments if fragments is not None else load_fragments(c)
    finally:
        if own:
            c.close()
    if not row:
        raise LookupError(f"shot {shot_id} 不存在")
    out = build_prompts(row, frags)
    out["shot_id"] = int(shot_id)
    return out
