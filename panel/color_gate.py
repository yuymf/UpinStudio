"""color_gate.py — 色相命名的**唯一口径**（Python 侧），与 schema/027 的 SQL 函数一一对应。

为什么单独一个模块
------------------
同一套阈值散落在「抽色器」和「SQL 生成列」两处时，漂移是必然的：改了一边，库里的
`hue_bucket` 与抽色器算出来的值就会不一致，而这种不一致在数据量大的时候几乎没人发现
（两个都"看起来正常"）。所以阈值只在这里写一次，schema/027 的 `shot_hue_bucket()` /
`shot_key_hue_bucket()` 用同一组数字，`tests/test_hue_bucket_t_a9df15b4.py` 做
跨实现网格比对 —— 任何一边改了，测试立刻红。

v1 为什么错
-----------
v1 用 HSV `S = (max-min)/max` 判"有没有颜色"。S 是**比例量**：`#1a1410` 的 chroma
只有 10/255（肉眼是黑），S 却算到 0.38，轻松过 0.18 的闸；再加上 v1 在候选里取
"饱和度最高"，argmax 就系统性地选中了**暗部阴影**。全库实测 45.5% 的 `key_hex` 绝对
色度 ≤ 20 —— 这些色相全是噪声，于是灰片被命名成 red/orange/yellow。

v2 的判据全部用**绝对量**：色度跨了多少个 0–255 级，明度落在哪一段。这两个量与人眼
的判断单调对应，不随明度漂移。
"""
from __future__ import annotations

#: 12 档桶名，顺序即色轮顺序（红在 0°，每 30° 一档）。
BUCKETS: tuple[str, ...] = (
    "red", "orange", "yellow", "yellow-green", "green", "spring-green",
    "cyan", "azure", "blue", "violet", "magenta", "rose",
)

# --------------------------------------------------------------------------- #
# 阈值（与 schema/027 保持一致 —— 改这里必须同步改 027 并跑跨实现测试）
# --------------------------------------------------------------------------- #
#: 主色/显著色的最小绝对色度：`max(R,G,B) - min(R,G,B)`。
#: 25/255 ≈ 色域跨度的 10% —— "人眼能看出这是哪个颜色"的下限。
#: 低于它的色相只是噪声（v1 的病根），进 neutral 不参与命名。
#:
#: 为什么最终定在 25（这条经过三轮实测才定，别凭直觉改）：
#:   | 闸门 | 有色行数 | 占全库 | 抽样目视命名正确率 |
#:   |  25  |  41,119  | 23.8% | **23/24 = 95.8%**（全量随机抽 24 镜）|
#:   |  40  |  21,845  | 12.6% | 6/7（只抽 7 格，样本太小）|
#:   争议带（chroma 26–40）单独抽 24 镜：**21/24 = 87.5% 说得过去**。
#:   → 收紧到 40 会用丢掉 12.5% 的库换 4.2 个百分点的精度，不划算。
#:   ⚠ 教训：中途先用 8 格抽样得出过「25 只有 5/8 相符」的结论，那是小样本噪声，
#:     由此把闸门改成了 40；后来 24 格复验推翻了它。**抽样结论低于 ~20 格不要动常量。**
#: 覆盖率 23.8% + neutral 76.2% 是这类素材（大量实拍灰调镜头）的真实分布，
#: 灰底上有一点色的检索能力由 `key_hue_bucket` 承担（见 schema/027 的注释）。
CHROMA_NEUTRAL = 25
#: 显著色（key）的最小色度，比主色闸更严：40/255 ≈ 16%。
#: key 要承担"这一镜的招牌颜色"的语义，只留下明显有饱和度的色块。
KEY_CHROMA_MIN = 40
#: 主色的明度闸：过黑（V<31）与过白（V>247）都没有可辨色相。
V_LO_NEUTRAL = 31
V_HI_NEUTRAL = 247
#: 显著色的明度闸，略微收紧（暗到 V<40 或亮到 V>245 的颜色不可靠）。
V_LO_KEY = 40
V_HI_KEY = 245
#: 显著色候选的最小面积占比（与 extract_palette.KEY_MIN_WEIGHT 同值）。
KEY_MIN_WEIGHT = 0.08
#: 桶的半宽：桶 i 覆盖 `[30i-15, 30i+15)`，即**桶名居中**在它的代表色相上。
#: v1 用的是 `floor(hue/30)`，桶 i 覆盖 `[30i, 30i+30)`，整体偏移半档：
#: 色相 24°（肤色/暖棕，实际是橙）落进 'red'，色相 210°（青蓝）落进 'azure'。
BUCKET_HALF_WIDTH = 15.0


def hex_to_rgb(hexv: str) -> tuple[int, int, int] | None:
    """`#rrggbb` → (r, g, b)；格式不对返回 None（不抛，交给闸判 neutral）。"""
    if not isinstance(hexv, str) or len(hexv) != 7 or hexv[0] != "#":
        return None
    try:
        return int(hexv[1:3], 16), int(hexv[3:5], 16), int(hexv[5:7], 16)
    except ValueError:
        return None


def chroma_of(hexv: str) -> int | None:
    rgb = hex_to_rgb(hexv)
    return None if rgb is None else max(rgb) - min(rgb)


def vmax_of(hexv: str) -> int | None:
    rgb = hex_to_rgb(hexv)
    return None if rgb is None else max(rgb)


def vmin_of(hexv: str) -> int | None:
    rgb = hex_to_rgb(hexv)
    return None if rgb is None else min(rgb)


def hue_of(hexv: str) -> float | None:
    """`#rrggbb` → HSV 色相 0–360；无彩返回 None。纯算术，与 cv2 结果一致到 0.1°。"""
    rgb = hex_to_rgb(hexv)
    if rgb is None:
        return None
    r, g, b = rgb
    hi, lo = max(rgb), min(rgb)
    if hi == lo:
        return None
    span = hi - lo
    if hi == r:
        h = 60.0 * ((g - b) / span)
    elif hi == g:
        h = 60.0 * ((b - r) / span + 2)
    else:
        h = 60.0 * ((r - g) / span + 4)
    return h % 360.0


def bucket_of_hue(hue: float | None) -> str | None:
    """色相 → 桶名（桶名居中）。None 进 'neutral'。"""
    if hue is None:
        return "neutral"
    idx = int((hue + BUCKET_HALF_WIDTH) % 360.0 // 30.0)
    return BUCKETS[min(11, max(0, idx))]


def _gated_bucket(hue: float | None, hexv: str | None,
                  chroma_min: int, v_lo: int, v_hi: int) -> str | None:
    """共同闸门：没有色相 / 没有色值 → neutral；色度或明度不合格 → neutral。"""
    if hexv is None or hue is None:
        return "neutral"
    chroma = chroma_of(hexv)
    vmax = vmax_of(hexv)
    vmin = vmin_of(hexv)
    if chroma is None or vmax is None or vmin is None:
        return "neutral"
    if chroma <= chroma_min or vmax < v_lo or vmin > v_hi:
        return "neutral"
    return bucket_of_hue(hue)


def hue_bucket(hue: float | None, hexv: str | None) -> str | None:
    """面积主色 → 桶名。对应 SQL `shot_hue_bucket(dominant_hue, dominant_hex)`。"""
    return _gated_bucket(hue, hexv, CHROMA_NEUTRAL, V_LO_NEUTRAL, V_HI_NEUTRAL)


def key_hue_bucket(hue: float | None, hexv: str | None) -> str | None:
    """显著色 → 桶名。对应 SQL `shot_key_hue_bucket(key_hue, key_hex)`。"""
    return _gated_bucket(hue, hexv, KEY_CHROMA_MIN, V_LO_KEY, V_HI_KEY)


def is_chromatic(hexv: str | None, chroma_min: int = CHROMA_NEUTRAL,
                 v_lo: int = V_LO_NEUTRAL, v_hi: int = V_HI_NEUTRAL) -> bool:
    """这个颜色值能否参与色相命名（抽色器写 hue 列时用）。

    ⚠ 边界必须是**严格大于** `chroma_min`：SQL 闸门写的是 `chroma <= 25 → neutral`，
    即"正好 25 也算灰"。若这里写成 `>=`，抽色器会在 chroma == 40 的 key 上写出
    `key_hue`，而 `key_hue_bucket` 同时判 neutral —— 库里出现"有色相却 neutral"的
    自相矛盾行（本卡实测踩过：全库 75k 行）。两边必须是同一个开闭区间。
    """
    if hexv is None:
        return False
    chroma, vmax, vmin = chroma_of(hexv), vmax_of(hexv), vmin_of(hexv)
    if chroma is None or vmax is None or vmin is None:
        return False
    return chroma > chroma_min and vmax >= v_lo and vmin <= v_hi
