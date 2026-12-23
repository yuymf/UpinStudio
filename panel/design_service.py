"""design_service.py — 网站视觉语言逆向分析与提示词反推（异步 Job 模型与真实色彩萃取）
"""
from __future__ import annotations

import collections
import concurrent.futures
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import psycopg
from playwright.sync_api import sync_playwright

from panel import config
from panel.db import connect, write_connect

logger = logging.getLogger("design_service")

DESIGN_SNAPSHOT_DIR = config.DESIGN_SNAPSHOT_ROOT
DESIGN_SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)

# 内存异步 Job 状态追踪 (job_id: int -> dict)
_JOB_ID_COUNTER = 100
_JOB_LOCK = threading.Lock()
_JOBS: dict[int, dict[str, Any]] = {}
_THREAD_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="design-inspect")


def _rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{r:02X}{g:02X}{b:02X}"


def _parse_css_color(c_str: str) -> str | None:
    """解析 rgb(r, g, b) 或 rgba(r, g, b, a) 字符串为规范大写 HEX。
    过滤纯透明、接近纯白与纯黑噪声。
    """
    if not c_str:
        return None
    c = c_str.strip().lower()
    if c in ("transparent", "rgba(0, 0, 0, 0)", "rgba(0,0,0,0)"):
        return None

    # rgba(...)
    m_rgba = re.match(r"^rgba\s*\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([\d\.]+)\s*\)$", c)
    if m_rgba:
        r, g, b, a = int(m_rgba.group(1)), int(m_rgba.group(2)), int(m_rgba.group(3)), float(m_rgba.group(4))
        if a <= 0.05:  # 过于透明
            return None
        return _rgb_to_hex(r, g, b)

    # rgb(...)
    m_rgb = re.match(r"^rgb\s*\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)$", c)
    if m_rgb:
        r, g, b = int(m_rgb.group(1)), int(m_rgb.group(2)), int(m_rgb.group(3))
        return _rgb_to_hex(r, g, b)

    # #hex
    if c.startswith("#"):
        hex_val = c[1:]
        if len(hex_val) == 3:
            return f"#{hex_val[0]*2}{hex_val[1]*2}{hex_val[2]*2}".upper()
        if len(hex_val) == 6:
            return f"#{hex_val}".upper()

    return None


def extract_dominant_colors(raw_colors: list[str], top_n: int = 6) -> list[str]:
    """对提取到的 CSS 颜色进行频率统计，剔除极端黑白噪声，取前 top_n 个主题色"""
    counter = collections.Counter()
    for raw in raw_colors:
        hex_c = _parse_css_color(raw)
        if hex_c:
            counter[hex_c] += 1

    if not counter:
        # 采不到就是空 —— 绝不返回「看起来像色卡」的假色值（旧版这里是三个写死 hex）
        return []

    sorted_colors = [item[0] for item in counter.most_common()]
    return sorted_colors[:top_n]


#: CSS 通用族名 —— 统计真实字体族时剔除（它们不是「这个站点用了什么字体」的答案）
_GENERIC_FONT_FAMILIES = frozenset({
    "serif", "sans-serif", "monospace", "cursive", "fantasy",
    "system-ui", "ui-serif", "ui-sans-serif", "ui-monospace", "ui-rounded",
    "emoji", "math", "fangsong", "inherit", "initial", "unset", "revert",
    "-apple-system", "blinkmacsystemfont",
})

#: 导航形态 → 中文标签（只认这三种判定结果）
_NAV_LABELS = {"topbar": "顶栏导航", "sidebar": "侧边栏导航", "none": "无导航"}

#: 浏览器侧「笨采样」：只取原始观测值，聚合判定留在 Python（可单测）
_METRICS_JS = r"""
() => {
  const generic = new Set(["serif","sans-serif","monospace","cursive","fantasy",
    "system-ui","ui-serif","ui-sans-serif","ui-monospace","ui-rounded","emoji",
    "math","fangsong","inherit","initial","unset","revert",
    "-apple-system","blinkmacsystemfont"]);
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return s.visibility !== "hidden" && s.display !== "none" && parseFloat(s.opacity || "1") > 0.05;
  };
  const vw = window.innerWidth, vh = window.innerHeight;
  const els = Array.from(document.querySelectorAll("body *")).filter(visible).slice(0, 5000);

  const families = [], sizes = [], weights = [];
  let headingMax = 0;
  for (const el of els) {
    // 只统计「自己直接持有文本」的元素，避免父容器把同一段文字的字号/字重重复计入
    const hasOwnText = Array.from(el.childNodes).some(
      (n) => n.nodeType === 3 && (n.textContent || "").trim()
    );
    if (!hasOwnText) continue;
    const s = getComputedStyle(el);
    const first = (s.fontFamily || "").split(",")[0].trim().replace(/^['"]|['"]$/g, "");
    if (first && !generic.has(first.toLowerCase())) families.push(first);
    const px = parseFloat(s.fontSize);
    if (px > 0) sizes.push(Math.round(px));
    const w = (s.fontWeight || "").trim();
    if (w) weights.push(w);
    if (/^H[1-3]$/.test(el.tagName) && px > headingMax) headingMax = px;
  }

  // 首屏列数：视口内最宽的 grid/flex 容器有几列
  let columns = 0;
  for (const el of els) {
    const r = el.getBoundingClientRect();
    if (r.top > vh || r.width < vw * 0.3) continue;
    const s = getComputedStyle(el);
    let n = 0;
    if (s.display === "grid") {
      const tpl = (s.gridTemplateColumns || "").trim();
      n = tpl ? tpl.split(/\s+/).filter((x) => x !== "none").length : 0;
    } else if (s.display === "flex" && (s.flexDirection || "").startsWith("row")) {
      n = Array.from(el.children).filter((c) => {
        const cr = c.getBoundingClientRect();
        return cr.width >= 40 && cr.height >= 40 && getComputedStyle(c).position !== "absolute";
      }).length;
    }
    if (n > columns) columns = n;
  }

  // 导航形态：贴顶横条 = topbar；贴边竖栏 = sidebar
  let topbar = false, sidebar = false;
  for (const el of Array.from(document.querySelectorAll("header, nav, [role=navigation], aside"))) {
    if (!visible(el)) continue;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    if ((s.position === "fixed" || s.position === "sticky") && r.height >= vh * 0.5 && r.width <= 360) {
      sidebar = true;
    }
    if (r.top <= 8 && r.height > 0 && r.height <= 160 && r.width >= vw * 0.5) {
      topbar = true;
    }
  }
  const nav = sidebar ? "sidebar" : (topbar ? "topbar" : "none");

  // 首屏大图：img/video 或背景图覆盖首屏 >= 25% 面积
  let hero = false;
  for (const el of Array.from(document.querySelectorAll("img, video, picture"))) {
    if (!visible(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.top < vh && r.width * r.height >= vw * vh * 0.25) { hero = true; break; }
  }
  if (!hero) {
    hero = els.some((el) => {
      const r = el.getBoundingClientRect();
      if (r.top >= vh || r.width * r.height < vw * vh * 0.25) return false;
      return (getComputedStyle(el).backgroundImage || "none") !== "none";
    });
  }

  return {
    typography: { families: families, sizes: sizes, weights: weights, heading_max_px: headingMax },
    layout: { columns: columns, nav: nav, hero_image: hero },
  };
}
"""


def summarize_typography(samples: dict[str, Any] | None) -> str | None:
    """把浏览器采到的原始排版样本聚合成一行可读结论；没有真实样本时返回 None。

    红线：采不到就是 None，绝不回落到任何写死的排版串 —— 用户会把它当提取结果用。
    """
    if not isinstance(samples, dict):
        return None

    families = [
        str(f).strip().strip("'\"")
        for f in (samples.get("families") or [])
        if str(f).strip().strip("'\"")
    ]
    families = [f for f in families if f.lower() not in _GENERIC_FONT_FAMILIES]

    sizes = [
        int(s) for s in (samples.get("sizes") or [])
        if isinstance(s, (int, float)) and not isinstance(s, bool) and s > 0
    ]
    weights = [str(w).strip() for w in (samples.get("weights") or []) if str(w).strip()]
    heading = samples.get("heading_max_px")

    parts: list[str] = []
    top_families = [name for name, _ in collections.Counter(families).most_common(3)]
    if top_families:
        parts.append(" · ".join(top_families))

    size_bits: list[str] = []
    if sizes:
        body_px = collections.Counter(sizes).most_common(1)[0][0]
        size_bits.append(f"正文 {body_px:g}px")
    if isinstance(heading, (int, float)) and not isinstance(heading, bool) and heading > 0:
        size_bits.append(f"标题 {heading:g}px")
    if size_bits:
        parts.append(" / ".join(size_bits))

    top_weights = [w for w, _ in collections.Counter(weights).most_common(2)]
    if top_weights:
        parts.append("/".join(top_weights))

    return " | ".join(parts) or None


def summarize_layout(features: dict[str, Any] | None) -> str | None:
    """把首屏布局观测值翻译成可判定的中文特征；没有任何观测时返回 None。"""
    if not isinstance(features, dict) or not features:
        return None

    cols = features.get("columns")
    nav = features.get("nav")
    hero = features.get("hero_image")
    if cols is None and nav is None and hero is None:
        return None

    bits: list[str] = []
    if isinstance(cols, int) and not isinstance(cols, bool) and cols > 0:
        bits.append("单列" if cols <= 1 else f"{cols} 列栅格")
    if nav in _NAV_LABELS:
        bits.append(_NAV_LABELS[nav])
    if isinstance(hero, bool):
        bits.append("首屏大图" if hero else "无首屏大图")
    return " · ".join(bits) or None


def _collect_page_metrics(page: Any) -> dict[str, Any] | None:
    """在已渲染页面上采集真实排版/布局观测值；任何异常都降级为 None。"""
    try:
        metrics = page.evaluate(_METRICS_JS)
    except Exception as exc:  # noqa: BLE001 - 采集失败不该拖垮整个 job
        logger.warning(f"Failed to collect typography/layout metrics: {exc}")
        return None
    return metrics if isinstance(metrics, dict) else None


# =========================================================================== #
# 复刻提示词：真实提取（代码算）→ 本地 27B 归纳（只写风格定性与两段正文）
#
# 设计约束（来自情报研报 t_8dab0815 §5.3）：
#   * 能由 getComputedStyle / DOM 统计得到的，一律代码算，不交给模型猜；
#   * 模型只做「归纳」，输入是下面算出来的结构化数据；
#   * 模型不可用 → 提示词存 NULL + 显式失败原因，绝不回落模板字符串。
# =========================================================================== #

DESIGN_TOKENS_VERSION = "dl-" + ".".join(str(x) for x in (2026, 10, 24)) + "-r2"

#: 本地 LM Studio（与打标/Hindsight 共用 1234 端口，故串行单次、不并发）
DESIGN_LLM_BASE_URL = os.environ.get("DESIGN_LLM_BASE_URL", "http://127.0.0.1:1234/v1").rstrip("/")
DESIGN_LLM_MODEL = os.environ.get("DESIGN_LLM_MODEL", "qwen3.8-27b")
DESIGN_LLM_TIMEOUT_S = float(os.environ.get("DESIGN_LLM_TIMEOUT_S", "600"))
#: 27B 是 reasoning 模型：max_tokens < 2000 时 content 会是空串（父卡实测）。
#: 归纳已提取的结构化数据不是推理题：首试带 reasoning_effort="none" 关思考链
#: （本机 LM Studio 实测 chat_template_kwargs / /no_think 均被忽略，唯一生效关法），
#: reasoning 归零后 6000 预算对正文绰绰有余；content 仍空才翻倍预算带 thinking 重试。
DESIGN_LLM_MAX_TOKENS = int(os.environ.get("DESIGN_LLM_MAX_TOKENS", "6000"))

_LLM_LOCK = threading.Lock()


class DesignLLMError(RuntimeError):
    """模型不可用 / 超时 / 输出不可用 —— 调用方必须显式失败，不许兜底。"""


#: 浏览器侧「笨采样」：只返回原始观测值与频次，归一化/聚类全部留在 Python（可单测）。
#: 只读 getComputedStyle 的最终值（级联之后），不读静态 CSS 文本。
_DESIGN_TOKEN_JS = r"""
() => {
  const generic = new Set(["serif","sans-serif","monospace","cursive","fantasy",
    "system-ui","ui-serif","ui-sans-serif","ui-monospace","ui-rounded","emoji",
    "math","fangsong","inherit","initial","unset","revert",
    "-apple-system","blinkmacsystemfont"]);
  const bump = (m, k) => { if (k === null || k === undefined) return; const s = String(k); if (!s) return; m.set(s, (m.get(s) || 0) + 1); };
  const dump = (m, limit) => Array.from(m.entries()).sort((a, b) => b[1] - a[1]).slice(0, limit);
  const num = (v) => { const n = parseFloat(v); return isNaN(n) ? null : n; };

  const fontFamilies = new Map(), fontSizes = new Map(), fontWeights = new Map();
  const lineHeights = new Map(), letterSpacings = new Map(), textColors = new Map();
  const bgColors = new Map(), borderColors = new Map(), radii = new Map();
  const gaps = new Map(), paddings = new Map(), shadows = new Map();
  const transitions = new Map(), grids = new Map(), contentWidths = new Map();
  const headings = {h1: new Map(), h2: new Map(), h3: new Map()};

  let visible = 0, textElements = 0, navElements = 0, sectionLike = 0;
  let svgCount = 0, gradientElements = 0, cardLike = 0, borderElements = 0;
  let topbar = false, sidebar = false, stickyElements = 0;
  const images = [];
  const vw = window.innerWidth, vh = window.innerHeight;
  let canvasCount = 0;

  // 深度收集：普通子树 + open shadow root。WebGL/3D 站点（abeto 实测）把渲染 canvas
  // 与交互控件放在 shadow DOM 里，只看 body 直接子树会得出「0 文本、0 元素」的假空态。
  const collectDeep = (root, out) => {
    for (const el of root.querySelectorAll("*")) {
      out.push(el);
      if (el.shadowRoot) collectDeep(el.shadowRoot, out);
    }
    return out;
  };
  const deepAll = collectDeep(document.body, []).slice(0, 5000);

  for (const el of deepAll) {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || parseFloat(cs.opacity || "1") <= 0.05) continue;
    visible++;
    const tag = el.tagName.toLowerCase();

    // ---- 排版：只统计「自己直接持有文本」的元素，避免父容器重复计入 ----
    const hasOwnText = Array.from(el.childNodes).some(
      (n) => n.nodeType === 3 && (n.textContent || "").trim().length > 1
    );
    if (hasOwnText) {
      textElements++;
      const first = (cs.fontFamily || "").split(",")[0].trim().replace(/^['"]|['"]$/g, "");
      if (first && !generic.has(first.toLowerCase())) bump(fontFamilies, first);
      const px = num(cs.fontSize);
      if (px !== null) {
        bump(fontSizes, Math.round(px * 100) / 100);
        if (headings[tag]) bump(headings[tag], Math.round(px * 100) / 100);
      }
      bump(fontWeights, (cs.fontWeight || "").trim());
      // line-height: normal 无法直接比较 → 把 font-size 一起带出去，Python 侧解析
      bump(lineHeights, (cs.lineHeight || "") + "|" + (cs.fontSize || ""));
      if (cs.letterSpacing && cs.letterSpacing !== "normal") bump(letterSpacings, cs.letterSpacing);
      bump(textColors, cs.color);
    }

    // ---- 形状 / 表面 / 布局 ----
    bump(radii, cs.borderTopLeftRadius);
    bump(bgColors, cs.backgroundColor);
    if (num(cs.borderTopWidth) > 0) { borderElements++; bump(borderColors, cs.borderTopColor); }
    if (cs.gap && cs.gap !== "normal") bump(gaps, cs.gap);
    if (num(cs.paddingTop) > 0) bump(paddings, cs.paddingTop);
    if (cs.display.indexOf("grid") >= 0) bump(grids, cs.gridTemplateColumns);
    if (cs.boxShadow && cs.boxShadow !== "none") bump(shadows, cs.boxShadow);
    if (cs.transitionDuration && cs.transitionDuration !== "0s") bump(transitions, cs.transitionDuration);
    if ((cs.backgroundImage || "none").indexOf("gradient") >= 0) gradientElements++;
    if (tag === "svg") svgCount++;
    if (tag === "canvas") canvasCount++;

    if (r.width >= 480) bump(contentWidths, Math.round(r.width / 10) * 10);
    if (tag === "nav" || el.getAttribute("role") === "navigation" || tag === "header" || tag === "aside") navElements++;
    if (["section", "header", "footer", "main", "article"].indexOf(tag) >= 0) sectionLike++;
    if (tag === "img") images.push({w: Math.round(r.width), h: Math.round(r.height), src: (el.currentSrc || "").slice(0, 120)});

    // 卡片式表面：有圆角或阴影 + 中等尺寸 + 非全透明背景
    const radiusPx = num(cs.borderTopLeftRadius) || 0;
    const hasShadow = cs.boxShadow && cs.boxShadow !== "none";
    const bgAlpha = (cs.backgroundColor.match(/rgba?\(([^)]+)\)/) || [])[1];
    const bgOpaque = bgAlpha ? (bgAlpha.split(",").length < 4 || parseFloat(bgAlpha.split(",")[3]) > 0.1) : false;
    if ((radiusPx > 0 || hasShadow) && bgOpaque && r.width >= 120 && r.width <= 720 && r.height >= 80 && r.height <= 720) cardLike++;

    if (cs.position === "fixed" || cs.position === "sticky") {
      stickyElements++;
      if (r.width <= 360 && r.height >= vh * 0.5) sidebar = true;
    }
    // 导航形态：贴顶横条（static 也算，只要在顶部且够宽）或贴边竖栏
    if (tag === "nav" || tag === "header" || el.getAttribute("role") === "navigation") {
      if (r.top <= 120 && r.width >= vw * 0.5 && r.height > 0 && r.height <= 220) topbar = true;
      if (r.width <= 360 && r.height >= vh * 0.5 && r.left <= 8) sidebar = true;
    }
  }

  // ---- 页面真实背景：body/html 可能是全透明（stripe），向上回溯到不透明祖先 ----
  let node = document.body, effectiveBg = null, bgSource = "none";
  while (node) {
    const c = getComputedStyle(node).backgroundColor || "";
    const m = c.match(/rgba?\(([^)]+)\)/);
    if (m) {
      const parts = m[1].split(",").map((s) => parseFloat(s.trim()));
      if (parts.length < 4 || parts[3] >= 0.95) { effectiveBg = c; bgSource = node === document.body ? "body" : node.tagName.toLowerCase(); break; }
    }
    node = node.parentElement;
  }

  // ---- 首屏 hero 图：img/video/picture 覆盖视口 >= 20% 面积（记下位置，便于判断是否在首屏内）----
  let heroImage = null;
  for (const el of Array.from(document.querySelectorAll("img, video, picture"))) {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    if (r.width * r.height >= vw * vh * 0.2) {
      const cand = {tag: el.tagName.toLowerCase(), w: Math.round(r.width), h: Math.round(r.height),
                    top: Math.round(r.top), in_viewport: r.top < vh && r.bottom > 0,
                    src: (el.currentSrc || el.getAttribute("src") || "").slice(0, 120)};
      if (!heroImage || cand.w * cand.h > heroImage.w * heroImage.h) heroImage = cand;
    }
  }
  images.sort((a, b) => b.w * b.h - a.w * a.h);

  return {
    title: document.title, url: location.href,
    viewport: {w: vw, h: vh},
    visibleElements: visible, textElements: textElements,
    bodyBg: getComputedStyle(document.body).backgroundColor,
    effectiveBg: effectiveBg, effectiveBgSource: bgSource,
    fontFamilies: dump(fontFamilies, 12), fontSizes: dump(fontSizes, 24),
    fontWeights: dump(fontWeights, 12), lineHeights: dump(lineHeights, 24),
    letterSpacings: dump(letterSpacings, 8),
    headings: {h1: dump(headings.h1, 8), h2: dump(headings.h2, 8), h3: dump(headings.h3, 8)},
    textColors: dump(textColors, 60), bgColors: dump(bgColors, 60),
    borderColors: dump(borderColors, 24),
    radii: dump(radii, 16), gaps: dump(gaps, 12), paddings: dump(paddings, 12),
    shadows: dump(shadows, 12), transitions: dump(transitions, 8),
    grids: dump(grids, 24), contentWidths: dump(contentWidths, 24),
    images: images.slice(0, 8), heroImage: heroImage,
    navElements: navElements, sectionLike: sectionLike, stickyElements: stickyElements,
    navHint: sidebar ? "sidebar" : (topbar ? "topbar" : "none"),
    svgCount: svgCount, gradientElements: gradientElements,
    canvasCount: canvasCount,
    cardLike: cardLike, borderElements: borderElements
  };
}
"""


def extract_design_tokens(page: Any) -> dict[str, Any] | None:
    """在已渲染页面上采集 12 类 CSS 属性的原始分布；失败返回 None（不伪造）。"""
    try:
        raw = page.evaluate(_DESIGN_TOKEN_JS)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Failed to extract design tokens: {exc}")
        return None
    return raw if isinstance(raw, dict) else None


def _pairs(value: Any) -> list[tuple[str, int]]:
    """把浏览器传来的 [[value, count], ...] 归一成 (str, int) 列表。"""
    out: list[tuple[str, int]] = []
    if not isinstance(value, list):
        return out
    for item in value:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        try:
            out.append((str(item[0]), int(item[1])))
        except (TypeError, ValueError):
            continue
    return out


def _num(value: Any) -> float | None:
    try:
        return float(str(value).replace("px", "").strip())
    except (TypeError, ValueError):
        return None


def _distribution(pairs: list[tuple[str, int]], top: int = 6) -> tuple[list[dict[str, Any]], int, int]:
    """返回 (top 分布, 唯一值数, 总样本数)。"""
    if not pairs:
        return [], 0, 0
    total = sum(n for _, n in pairs) or 1
    ordered = sorted(pairs, key=lambda kv: -kv[1])
    return (
        [{"value": v, "count": n, "share": round(n / total, 4)} for v, n in ordered[:top]],
        len(pairs),
        total,
    )


def _norm_radius(value: str) -> str:
    """规则 1：computed 的 9999px pill 会变成 3.35544e+07px，一律归并成 pill。"""
    px = _num(value)
    if px is None:
        return value
    if px >= 1000:
        return "pill"
    return f"{px:g}px"


def _norm_line_height(pair: str) -> str:
    """规则 2：line-height: normal 按 font-size × 1.2 解析成 px 再统计。"""
    lh, _, fs = pair.partition("|")
    lh = (lh or "").strip()
    fs_px = _num(fs)
    if lh in ("normal", "", "auto"):
        return f"{round(fs_px * 1.2, 1):g}px" if fs_px else "normal"
    px = _num(lh)
    return f"{px:g}px" if px is not None else lh


def _split_shadow_layers(shadow: str) -> list[str]:
    """按括号深度切阴影层：顶层逗号才是层分隔符，rgba(...) 内部的逗号不是。"""
    layers: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in shadow or "":
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            layers.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        layers.append("".join(buf).strip())
    return [layer for layer in layers if layer]


_EMPTY_SHADOW_LAYER_RE = re.compile(
    r"^rgba?\(\s*0\s*,\s*0\s*,\s*0\s*,\s*0(?:\.0+)?\s*\)\s*(?:0px\s*){3,4}0px$"
)


def _strip_empty_shadow_layers(shadow: str) -> str:
    """规则 4：剔除 rgba(0,0,0,0) 0px 0px 0px 0px 这类全透明空层。"""
    kept = [
        layer for layer in _split_shadow_layers(shadow)
        if not _EMPTY_SHADOW_LAYER_RE.match(re.sub(r"\s+", " ", layer))
    ]
    return ", ".join(kept)


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _srgb_to_oklab(rgb: np.ndarray) -> np.ndarray:
    arr = np.asarray(rgb, dtype=np.float64) / 255.0
    lin = np.where(arr <= 0.04045, arr / 12.92, ((arr + 0.055) / 1.055) ** 2.4)
    r, g, b = lin[..., 0], lin[..., 1], lin[..., 2]
    l = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b
    l_, m_, s_ = np.cbrt(l), np.cbrt(m), np.cbrt(s)
    return np.stack([
        0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
        1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
        0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_,
    ], axis=-1)


def _oklab_chroma(rgb: tuple[int, int, int]) -> float:
    lab = _srgb_to_oklab(np.array(rgb, dtype=np.float64))
    return float((lab[1] ** 2 + lab[2] ** 2) ** 0.5)


def _weighted_kmeans(points: np.ndarray, weights: np.ndarray, k: int, iters: int = 40, seed: int = 7):
    """OKLab 空间的加权 k-means（确定性种子，便于复算）。"""
    rng = np.random.default_rng(seed)
    n = len(points)
    k = max(1, min(k, n))
    centers = [points[rng.integers(n)]]
    for _ in range(1, k):
        d = np.min(((points[:, None, :] - np.array(centers)[None, :, :]) ** 2).sum(-1), axis=1)
        probs = d * weights
        probs = np.ones(n) if probs.sum() <= 0 else probs / probs.sum()
        centers.append(points[rng.choice(n, p=probs)])
    centers = np.array(centers, dtype=np.float64)
    labels = np.zeros(n, dtype=int)
    for _ in range(iters):
        d = ((points[:, None, :] - centers[None, :, :]) ** 2).sum(-1)
        nl = d.argmin(1)
        if (nl == labels).all():
            break
        labels = nl
        for j in range(k):
            mask = labels == j
            if mask.any():
                w = weights[mask]
                centers[j] = (points[mask] * w[:, None]).sum(0) / w.sum()
    share = np.array([weights[labels == j].sum() for j in range(k)])
    total = share.sum()
    share = share / total if total > 0 else share
    return centers, share, labels


def cluster_colors(hex_counts: dict[str, int], k: int = 6) -> list[dict[str, Any]]:
    """规则 5 的上半段：OKLab 加权 k-means 合并近重复色，返回按占比排序的簇。

    聚类负责「合并近重复」，调用方还要用频率 Top-N 兜底短尾 —— 两法并用，
    只上一种会在某一类站点上翻车（stripe 频率法 6 个槽位浪费 3 个在浅蓝近重复上）。
    """
    counts = {h: int(n) for h, n in (hex_counts or {}).items() if n and re.fullmatch(r"#[0-9A-Fa-f]{6}", str(h))}
    if not counts:
        return []

    hexes = list(counts)
    rgb = np.array([_hex_to_rgb(h) for h in hexes], dtype=np.float64)
    lab = _srgb_to_oklab(rgb)
    weights = np.array([counts[h] for h in hexes], dtype=np.float64)

    if len(hexes) <= k:
        total = weights.sum() or 1
        out = []
        for idx, hex_color in enumerate(hexes):
            L, a, b = lab[idx]
            out.append({
                "hex": hex_color.upper(),
                "share": round(float(weights[idx] / total), 4),
                "elements": int(weights[idx]),
                "L": round(float(L), 3),
                "chroma": round(float((a ** 2 + b ** 2) ** 0.5), 4),
            })
        out.sort(key=lambda c: -c["share"])
        return out

    centers, share, labels = _weighted_kmeans(lab, weights, k)
    out = []
    for j in range(len(centers)):
        d = ((lab - centers[j]) ** 2).sum(1)
        idx = int(d.argmin())
        L, a, b = lab[idx]
        out.append({
            "hex": hexes[idx].upper(),
            "share": round(float(share[j]), 4),
            "elements": int(weights[labels == j].sum()),
            "L": round(float(L), 3),
            "chroma": round(float((a ** 2 + b ** 2) ** 0.5), 4),
        })
    out.sort(key=lambda c: -c["share"])
    return out


def _color_counter(pairs: list[tuple[str, int]]) -> dict[str, int]:
    """CSS 颜色字符串 → 大写 HEX 计数（丢弃 alpha<0.1 的近透明色）。"""
    counter: dict[str, int] = {}
    for raw, count in pairs:
        hex_color = _parse_css_color(raw)
        if not hex_color:
            continue
        counter[hex_color] = counter.get(hex_color, 0) + count
    return counter


def normalize_tokens(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """把浏览器原始观测归一化成可比较的分布；输入非法返回 None，绝不填默认值。"""
    if not isinstance(raw, dict):
        return None

    families, families_unique, text_total = _distribution(_pairs(raw.get("fontFamilies")), 5)
    sizes, sizes_unique, _ = _distribution(_pairs(raw.get("fontSizes")), 10)
    weights, weights_unique, _ = _distribution(_pairs(raw.get("fontWeights")), 5)
    lh_pairs = [(v.partition("|")[0] + "|" + v.partition("|")[2], n) for v, n in _pairs(raw.get("lineHeights"))]
    lh_norm: dict[str, int] = {}
    for pair, count in lh_pairs:
        key = _norm_line_height(pair)
        lh_norm[key] = lh_norm.get(key, 0) + count
    line_heights, lh_unique, _ = _distribution(list(lh_norm.items()), 6)

    radii_norm: dict[str, int] = {}
    for value, count in _pairs(raw.get("radii")):
        key = _norm_radius(value)
        radii_norm[key] = radii_norm.get(key, 0) + count
    radius_scale, radius_unique, radius_total = _distribution(list(radii_norm.items()), 6)

    shadow_norm: dict[str, int] = {}
    for value, count in _pairs(raw.get("shadows")):
        key = _strip_empty_shadow_layers(value)
        if key:
            shadow_norm[key] = shadow_norm.get(key, 0) + count
    shadows, shadow_unique, _ = _distribution(list(shadow_norm.items()), 4)

    gaps, gaps_unique, _ = _distribution(_pairs(raw.get("gaps")), 6)
    paddings, padding_unique, _ = _distribution(_pairs(raw.get("paddings")), 6)
    letter_spacings, _, _ = _distribution(_pairs(raw.get("letterSpacings")), 4)

    headings: dict[str, Any] = {}
    for tag in ("h1", "h2", "h3"):
        dist, _, _ = _distribution(_pairs((raw.get("headings") or {}).get(tag)), 1)
        headings[tag] = _num(dist[0]["value"]) if dist else None

    bg_counter = _color_counter(_pairs(raw.get("bgColors")))
    text_counter = _color_counter(_pairs(raw.get("textColors")))
    border_counter = _color_counter(_pairs(raw.get("borderColors")))

    bg_clusters = cluster_colors(bg_counter, 6)
    text_clusters = cluster_colors(text_counter, 6)
    border_clusters = cluster_colors(border_counter, 4)

    # 规则 3：body/html 全透明时回溯到祖先；仍无 → 白底兜底（并在 evidence 标注来源）
    effective_bg = _parse_css_color(raw.get("effectiveBg") or "")
    bg_source = "ancestor" if raw.get("effectiveBg") else "fallback_white"
    if effective_bg:
        bg_share = next((c["share"] for c in bg_clusters if c["hex"] == effective_bg), None)
        background = {"hex": effective_bg, "share": bg_share, "source": bg_source}
    elif bg_clusters:
        background = {"hex": bg_clusters[0]["hex"], "share": bg_clusters[0]["share"], "source": "cluster_dominant"}
    else:
        background = {"hex": "#FFFFFF", "share": None, "source": "fallback_white"}

    text_primary = text_clusters[0] if text_clusters else None
    text_secondary = None
    if text_primary:
        for cand in text_clusters[1:]:
            if abs(cand["L"] - text_primary["L"]) >= 0.12 and cand["share"] >= 0.01:
                text_secondary = cand
                break

    surface = None
    for cand in bg_clusters:
        if cand["hex"] == background["hex"]:
            continue
        if cand["share"] >= 0.02:
            surface = cand
            break

    # 强调色单独跑一遍 chroma pass：中性色占比再高也压不住它，找不到就是 None
    accent = None
    best_score = 0.0
    chromatic: dict[str, dict[str, Any]] = {}
    for counter in (bg_counter, text_counter, border_counter):
        for hex_color, count in counter.items():
            chroma = _oklab_chroma(_hex_to_rgb(hex_color))
            if chroma < 0.08:
                continue
            prev = chromatic.get(hex_color)
            if prev is None or count > prev["elements"]:
                chromatic[hex_color] = {"hex": hex_color, "elements": count, "chroma": round(chroma, 4)}
            if count < 2:
                continue
            score = chroma * count
            if score > best_score:
                best_score = score
                accent = {"hex": hex_color, "elements": count, "chroma": round(chroma, 4)}
    # 彩色候选（含只出现 1 次的）：强调色为 None 时，让人能看清「确实没有重复出现的彩色」
    chromatic_top = sorted(chromatic.values(), key=lambda c: (-c["chroma"], -c["elements"]))[:5]

    palette_colors: list[str] = []
    for item in (background, text_primary, accent, surface, text_secondary):
        if item and item.get("hex") and item["hex"] not in palette_colors:
            palette_colors.append(item["hex"])
    for hex_color, _count in sorted({**bg_counter, **text_counter}.items(), key=lambda kv: -kv[1]):
        if len(palette_colors) >= 6:
            break
        if hex_color not in palette_colors:
            palette_colors.append(hex_color)

    def _role(item: dict[str, Any] | None, role: str) -> dict[str, Any] | None:
        if not item or not item.get("hex"):
            return None
        out = {"hex": item["hex"], "role": role}
        for key in ("share", "elements", "L", "chroma", "source"):
            if item.get(key) is not None:
                out[key] = item[key]
        return out

    ladder: list[float] = []
    for item in sizes:
        px = _num(item["value"])
        if px is not None:
            ladder.append(px)

    return {
        "typography": {
            "families": families,
            "unique_font_families": families_unique,
            "body_px": _num(sizes[0]["value"]) if sizes else None,
            "size_ladder": sorted(set(ladder), reverse=True),
            "sizes": sizes,
            "unique_font_sizes": sizes_unique,
            "weights": weights,
            "unique_font_weights": weights_unique,
            "line_heights": line_heights,
            "unique_line_heights": lh_unique,
            "letter_spacings": letter_spacings,
            "headings_px": headings,
            "heading_px": max([v for v in headings.values() if v] or [0]) or None,
            "text_elements": text_total,
        },
        "colors": {
            "background": _role(background, "page background"),
            "surface": _role(surface, "raised surface / panel"),
            "text_primary": _role(text_primary, "primary text"),
            "text_secondary": _role(text_secondary, "secondary text"),
            "accent": _role(accent, "accent / highlight"),
            "palette_colors": palette_colors,
            "clusters": {"background": bg_clusters, "text": text_clusters, "border": border_clusters},
            "frequency_top": {
                "background": [{"hex": h, "count": n} for h, n in sorted(bg_counter.items(), key=lambda kv: -kv[1])[:6]],
                "text": [{"hex": h, "count": n} for h, n in sorted(text_counter.items(), key=lambda kv: -kv[1])[:6]],
            },
            "evidence": {
                "unique_background_colors": len(bg_counter),
                "unique_text_colors": len(text_counter),
                "unique_border_colors": len(border_counter),
                "background_elements": sum(bg_counter.values()),
                "text_elements": sum(text_counter.values()),
                "chromatic_candidates": chromatic_top,
                "method": "OKLab weighted k-means + frequency fallback + chroma accent pass",
            },
        },
        "shape": {
            "radius_scale": radius_scale,
            "unique_radii": radius_unique,
            "radius_elements": radius_total,
            "shadows": shadows,
            "unique_shadows": shadow_unique,
            "gaps": gaps,
            "unique_gaps": gaps_unique,
            "paddings": paddings,
            "unique_paddings": padding_unique,
        },
        "evidence": {
            "visible_elements": raw.get("visibleElements"),
            "text_elements": raw.get("textElements"),
            "canvas_elements": raw.get("canvasCount"),
            "viewport": raw.get("viewport"),
            "body_background": raw.get("bodyBg"),
            "effective_background": raw.get("effectiveBg"),
            "effective_background_source": raw.get("effectiveBgSource"),
            "source": "getComputedStyle over DOM (级联后的最终值)",
        },
    }


def _grid_track_count(template: str) -> int | None:
    tpl = (template or "").strip()
    if not tpl or tpl == "none" or "repeat(" in tpl:
        return None
    return len([tok for tok in re.split(r"\s+", tpl) if tok])


def derive_layout_skeleton(raw: dict[str, Any] | None, normalized: dict[str, Any] | None) -> dict[str, Any] | None:
    """从真实 DOM 观测推布局骨架：栅格列数 / 容器宽 / 导航形态 / 段落节奏 / 圆角语言。"""
    if not isinstance(raw, dict):
        return None

    grid_counts: dict[int, int] = {}
    templates: list[tuple[str, int]] = []
    for template, count in _pairs(raw.get("grids")):
        clean = re.sub(r"\s+", " ", template).strip()
        if not clean or clean == "none":
            continue
        templates.append((clean[:90], count))
        n = _grid_track_count(clean)
        if n:
            grid_counts[n] = grid_counts.get(n, 0) + count
    # 列数 = 「出现次数最多的栅格模板」的轨数（站点真实的栅格系统）。
    # 不能把各模板轨数相加取众数：stripe 上大量一次性的局部栅格会把 12 轨主栅格淹没成 2 列。
    repeated = [
        (tpl, cnt) for tpl, cnt in templates
        if cnt >= 2 and (_grid_track_count(tpl) or 0) >= 2
    ]
    columns = None
    if repeated:
        best_template, _best_count = max(
            repeated, key=lambda tc: (tc[1], _grid_track_count(tc[0]) or 0)
        )
        columns = _grid_track_count(best_template)
    if columns is None and grid_counts:
        columns = max(grid_counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
    template_top, template_unique, _ = _distribution(templates, 4)

    widths: list[float] = []
    for value, _count in _pairs(raw.get("contentWidths")):
        px = _num(value)
        if px is not None:
            widths.append(px)
    widths.sort()
    max_width = int(widths[-1]) if widths else None
    p90_width = int(widths[min(len(widths) - 1, int(len(widths) * 0.9))]) if widths else None

    radius_scale = (normalized or {}).get("shape", {}).get("radius_scale") or []
    radius_style = None
    if radius_scale:
        top = radius_scale[0]
        pill_share = next((d["share"] for d in radius_scale if d["value"] == "pill"), 0.0)
        px = _num(top["value"])
        if pill_share >= 0.15:
            radius_style = "pill-heavy"
        elif px is not None:
            radius_style = "sharp" if px == 0 else ("soft" if px <= 8 else ("rounded" if px <= 20 else "pill-heavy"))
        elif top["value"] == "pill":
            radius_style = "pill-heavy"

    hero = raw.get("heroImage") if isinstance(raw.get("heroImage"), dict) else None
    return {
        "nav": raw.get("navHint") or "none",
        "nav_elements": raw.get("navElements"),
        "sticky_elements": raw.get("stickyElements"),
        "hero_image": bool(hero),
        "hero_image_px": {"w": hero.get("w"), "h": hero.get("h")} if hero else None,
        "hero_image_top_px": hero.get("top") if hero else None,
        "hero_image_in_viewport": hero.get("in_viewport") if hero else None,
        "grid_columns": columns,
        "grid_templates_top": template_top,
        "unique_grid_templates": template_unique,
        "max_content_width_px": max_width,
        "p90_content_width_px": p90_width,
        "section_like": raw.get("sectionLike"),
        "radius_style": radius_style,
        "radius_scale": radius_scale[:4],
        "spacing_rhythm": {
            "gap_top": (normalized or {}).get("shape", {}).get("gaps", [])[:4],
            "padding_top": (normalized or {}).get("shape", {}).get("paddings", [])[:4],
        },
        "evidence": {
            "grid_elements": sum(n for _t, n in templates),
            "track_count_distribution": [{"tracks": k, "elements": v} for k, v in sorted(grid_counts.items(), key=lambda kv: -kv[1])],
            "width_samples": len(widths),
            "radius_elements": (normalized or {}).get("shape", {}).get("radius_elements"),
        },
    }


def build_visual_elements(raw: dict[str, Any] | None, normalized: dict[str, Any] | None) -> dict[str, Any] | None:
    """视觉元素清单：hero 图 / 卡片 / 图标 / 渐变 / 阴影 / 描边 / 动效暗示。"""
    if not isinstance(raw, dict):
        return None
    transitions, transition_unique, _ = _distribution(_pairs(raw.get("transitions")), 4)
    shadows = (normalized or {}).get("shape", {}).get("shadows") or []
    hero = raw.get("heroImage") if isinstance(raw.get("heroImage"), dict) else None
    return {
        "hero_image": hero,
        "card_like_elements": raw.get("cardLike"),
        "svg_icons": raw.get("svgCount"),
        "canvas_elements": raw.get("canvasCount"),
        "gradient_elements": raw.get("gradientElements"),
        "shadow_variants": (normalized or {}).get("shape", {}).get("unique_shadows"),
        "shadow_top": shadows[:2],
        "border_elements": raw.get("borderElements"),
        "motion": {
            "transition_top": transitions,
            "unique_transitions": transition_unique,
        },
        "images_top": (raw.get("images") or [])[:3],
    }


def build_design_tokens(raw: dict[str, Any] | None, *, url: str, title: str) -> dict[str, Any] | None:
    """组装六维结构化数据；模型字段先留 None，等 call_local_llm 填。"""
    normalized = normalize_tokens(raw)
    if not normalized:
        return None
    layout = derive_layout_skeleton(raw, normalized)
    visual = build_visual_elements(raw, normalized)
    typography = normalized["typography"]
    colors = normalized["colors"]

    return {
        "version": DESIGN_TOKENS_VERSION,
        "url": url,
        "title": title,
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        # 1. 视觉风格定位（模型归纳，必须引用下面的实测数字）
        "style_positioning": None,
        # 2. 配色体系（代码算）
        "palette": colors,
        # 3. 排版体系（代码算）
        "typography": typography,
        # 4. 布局骨架（代码算）
        "layout": layout,
        # 形状体系（圆角/阴影/间距分布，布局与视觉元素清单的原始依据）
        "shape": normalized["shape"],
        # 5. 视觉元素清单（代码算）
        "visual_elements": visual,
        # 6. 复刻提示词正文（模型写）
        "prompt_image": None,
        "prompt_code": None,
        "extract_status": "pending_llm",
        "llm": None,
        "evidence": normalized["evidence"],
    }


def _color_narrative(tokens: dict[str, Any]) -> dict[str, Any]:
    """喂给模型的色彩叙事（**唯一真源**）。

    `_measured_hexes()` 的白名单不是「再列一遍来源」，而是直接从 `_llm_payload()`
    的 JSON 本体里扫 hex —— 于是「闸门读的变量」与「载荷喂的变量」结构上同源。
    t_01d71702 的缺陷正是两者各算一遍：像素补色写进 `visual_palette`，白名单却只认
    palette 五个角色 + clusters，模型合法引用 #65C1BC 反被判成编造。

    这里只放实测值（CSS 计算值 / 聚类 / 页面色卡 / 截图像素），一条都不许合成。
    """
    palette = tokens.get("palette") or {}
    clusters = palette.get("clusters") or {}

    def role(name: str) -> Any:
        item = palette.get(name)
        return item.get("hex") if isinstance(item, dict) else None

    def cluster(name: str) -> list[list[Any]]:
        # 前 6 名都喂给模型：白名单与载荷同源，喂多少就能引用多少（第 6 名常是品牌点缀色）
        return [[c["hex"], c["share"], c["chroma"]] for c in (clusters.get(name) or [])[:6]]

    visual_palette = [
        {"hex": item.get("hex"), "share": item.get("share")}
        for item in (tokens.get("visual_palette") or [])
        if isinstance(item, dict) and item.get("hex")
    ]
    return {
        "background": role("background"),
        "surface": role("surface"),
        "text_primary": role("text_primary"),
        "text_secondary": role("text_secondary"),
        "accent": role("accent"),
        "background_clusters": cluster("background"),
        "text_clusters": cluster("text"),
        "border_clusters": cluster("border"),
        # 页面实测色卡（画布站会在这里并入截图像素色）
        "palette_colors": [c for c in (palette.get("palette_colors") or []) if isinstance(c, str)],
        # 画布/3D 站：CSS 里读不到颜色，只有渲染后的像素
        "visual_palette": visual_palette or None,
    }


def _llm_payload(tokens: dict[str, Any]) -> dict[str, Any]:
    """喂给模型的瘦身视图：只给实测值，不给任何「风格形容词」暗示。"""
    typography = tokens.get("typography") or {}
    layout = tokens.get("layout") or {}
    visual = tokens.get("visual_elements") or {}
    render_state = tokens.get("render_state") or None

    return {
        "url": tokens.get("url"),
        "title": tokens.get("title"),
        "measured_on": "1440x900 headless chromium, getComputedStyle",
        "render_state": render_state,
        "colors": _color_narrative(tokens),
        "typography": {
            "font_families": [[d["value"], d["share"]] for d in typography.get("families", [])[:4]],
            "body_px": typography.get("body_px"),
            "size_ladder": typography.get("size_ladder"),
            "headings_px": typography.get("headings_px"),
            "weights": [[d["value"], d["share"]] for d in typography.get("weights", [])[:4]],
            "line_heights": [[d["value"], d["share"]] for d in typography.get("line_heights", [])[:4]],
            "letter_spacings": [[d["value"], d["share"]] for d in typography.get("letter_spacings", [])[:2]],
            "text_elements": typography.get("text_elements"),
        },
        "layout": {
            "nav": layout.get("nav"),
            "nav_elements": layout.get("nav_elements"),
            "hero_image": layout.get("hero_image"),
            "hero_image_px": layout.get("hero_image_px"),
            "grid_columns": layout.get("grid_columns"),
            "grid_templates_top": [[d["value"], d["count"]] for d in layout.get("grid_templates_top", [])[:3]],
            "max_content_width_px": layout.get("max_content_width_px"),
            "section_like": layout.get("section_like"),
            "radius_style": layout.get("radius_style"),
            "radius_scale": [[d["value"], d["share"]] for d in layout.get("radius_scale", [])[:4]],
            "spacing_rhythm": layout.get("spacing_rhythm"),
        },
        "visual_elements": {
            "card_like_elements": visual.get("card_like_elements"),
            "svg_icons": visual.get("svg_icons"),
            "gradient_elements": visual.get("gradient_elements"),
            "shadow_variants": visual.get("shadow_variants"),
            "border_elements": visual.get("border_elements"),
            "transition_top": [[d["value"], d["count"]] for d in (visual.get("motion") or {}).get("transition_top", [])[:3]],
        },
    }


#: 抄 designlang `v0.txt` 的字段骨架 + `AGENT.md` 的 7 条 build rules + DCGen 的
#: `leaf → root` 两段式（先落结构、再对着事实修）。只出三段：风格定性 + 两段正文。
REPLICATION_PROMPT = """You write replication prompts from measured web-page facts.

Every number and hex you receive was measured by a headless browser on the real page.
Rules (hard):
1. Never invent a hex. Use only the hexes given. If you need a mid-tone, derive it
   from a given hex with HSL and say "derived from <hex>".
2. Use only the font families given. If a weight is missing, take the nearest listed
   weight and say so.
3. Snap spacing and radius to the measured scales; never go off-scale.
4. Keep the page's tone: heading case, CTA verbs, and sentence length follow the title
   and measured type sizes.
5. At least WCAG AA contrast; prefer the measured text/background pair as-is.
6. Reuse the measured structure (nav form, grid columns, section rhythm). Do not invent
   new sections.
7. If a dimension is missing from the input (null/empty), say "not measured" for it
   instead of guessing.
8. If render_state.state is "canvas_visual", the page is drawn on a canvas/WebGL surface:
   describe it as such and never claim DOM typography, spacing or a "minimalist white
   canvas" from an empty type ladder. A blank first frame is NOT a design decision.
   Use colors.visual_palette (sampled from the rendered pixels) as the real color story,
   and say the colors come from pixels rather than CSS.

Reply with ONE json object and nothing else, exactly these three string keys:
"style_positioning": one sentence (max 30 words) naming the visual style, grounded in the
  measured background/text/accent hexes, the type ladder, and the layout gesture.
"prompt_image": 80-120 English words describing the page as a single still image for an
  image model. Name the background hex, the accent hex, the heading and body px sizes,
  the corner radius language, the hero image size if measured, and the dominant layout
  gesture. No markdown, no bullet points.
"prompt_code": 80-120 English words of imperative build instructions for a code model.
  Give the font family, body px / line-height, heading sizes, grid column count, max
  content width, radius scale, and say which hex is background, which is text, which is
  accent. No markdown, no bullet points."""


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """容错解析：去 ``` 围栏、跳过前后废话、按平衡括号截取第一个 JSON 对象。"""
    if not isinstance(text, str) or not text.strip():
        return None
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    start = t.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(t)):
        ch = t[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(t[start:i + 1])
                except json.JSONDecodeError:
                    return None
                return obj if isinstance(obj, dict) else None
    return None


def _grab_string(text: str, key: str) -> str | None:
    """JSON 被截断时的逐键兜底（与父卡探针同法）。"""
    m = re.search(rf'"{re.escape(key)}"\s*:\s*"((?:[^"\\]|\\.)*)"', text or "")
    if not m:
        return None
    try:
        return json.loads(f'"{m.group(1)}"')
    except json.JSONDecodeError:
        return None


_HEX_TOKEN_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")


def _payload_hexes(payload: Any) -> set[str]:
    """载荷里出现过的全部 hex（统一大写）。"""
    blob = json.dumps(payload, ensure_ascii=False, default=str)
    return {h.upper() for h in _HEX_TOKEN_RE.findall(blob)}


def _measured_hexes(tokens: dict[str, Any]) -> set[str]:
    """白名单 = **真正喂进模型的色彩来源的并集**（单一真源）。

    不在这里「再列一遍来源」：直接扫 `_llm_payload()` 的 JSON 本体，所以「闸门读的
    变量」恒等于「载荷喂的变量」，结构上不会再分叉（t_01d71702 根因）。

    另并入两处**实测但未进载荷**的来源，避免模型引用实测色反被误判为编造：
    `palette.frequency_top`（频率回退表）与 `css_variables`（由 palette 实测值生成）。
    """
    hexes = _payload_hexes(_llm_payload(tokens))
    palette = tokens.get("palette") or {}
    for items in (palette.get("frequency_top") or {}).values():
        for item in items or []:
            if isinstance(item, dict) and item.get("hex"):
                hexes.add(str(item["hex"]).upper())
    css_variables = build_css_variables(palette)
    if css_variables:
        hexes |= _payload_hexes(css_variables)
    return hexes


def _post_chat(
    endpoint: str,
    model_name: str,
    messages: list[dict[str, Any]],
    budget: int,
    timeout: float,
    reasoning_effort: str | None = None,
) -> tuple[str, dict[str, Any], float, Any]:
    """单次 chat/completions 调用（在串行闸内），返回 (content, usage, elapsed_s, finish_reason)。"""
    payload = {
        "model": model_name,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": budget,
        "stream": False,
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    req = urllib.request.Request(
        f"{endpoint}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    started = time.time()
    # 串行闸：与打标/Hindsight 共用 1234 端口，绝不并发抢 slot
    with _LLM_LOCK:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise DesignLLMError(f"模型服务返回 HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise DesignLLMError(f"模型服务不可达 ({endpoint}): {exc.reason}") from exc
        except TimeoutError as exc:
            raise DesignLLMError(f"模型调用超时 (>{timeout:g}s)") from exc
        except OSError as exc:
            raise DesignLLMError(f"模型调用失败: {exc}") from exc
    elapsed = round(time.time() - started, 1)

    try:
        data = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise DesignLLMError(f"模型响应不是 JSON: {raw_body[:160]}") from exc

    choices = data.get("choices") or []
    first = choices[0] if choices else {}
    message = (first or {}).get("message") or {}
    finish_reason = (first or {}).get("finish_reason")
    return ((message.get("content") or ""), (data.get("usage") or {}), elapsed, finish_reason)


def call_local_llm(
    tokens: dict[str, Any],
    *,
    base_url: str | None = None,
    model: str | None = None,
    timeout_s: float | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """串行调用本地 27B，返回三段正文 + 调用元数据。

    该调用是「归纳已提取的结构化数据」，不是推理题：首试就带
    reasoning_effort="none" 关思考链（本机 LM Studio 实测唯一生效的关法），
    避免 reasoning 把 max_tokens 全部吃光、正文 content 为空（stripe 实测复现）。
    content 仍为空才翻倍预算带 thinking 重试一次；两次都空才显式失败，
    并把 finish_reason / usage 写进原因。缺字段仍走「只写缺失键」的补字段调用。
    任何失败都抛 DesignLLMError，调用方必须把提示词置 NULL 并把原因透给前端。
    """
    endpoint = (base_url or DESIGN_LLM_BASE_URL).rstrip("/")
    model_name = model or DESIGN_LLM_MODEL
    timeout = timeout_s if timeout_s is not None else DESIGN_LLM_TIMEOUT_S
    budget = max_tokens or DESIGN_LLM_MAX_TOKENS

    messages = [
        {"role": "system", "content": REPLICATION_PROMPT},
        {"role": "user", "content": json.dumps(_llm_payload(tokens), ensure_ascii=False)},
    ]
    # 首试关 thinking；仍空说明该引擎不认这个参数或确有拥塞 → 翻倍预算带 thinking 再试
    passes: list[dict[str, Any]] = []
    content = ""
    usage: dict[str, Any] = {}
    finish_reason: Any = None
    elapsed = 0.0
    for attempt, (effort, attempt_budget) in enumerate(
        (("none", budget), (None, budget * 2)), start=1
    ):
        content, usage, elapsed_one, finish_reason = _post_chat(
            endpoint, model_name, messages, attempt_budget, timeout,
            reasoning_effort=effort,
        )
        elapsed = round(elapsed + elapsed_one, 1)
        passes.append({
            "stage": f"full:attempt{attempt}",
            "budget": attempt_budget,
            "reasoning_effort": effort,
            "elapsed_s": elapsed_one,
            "usage": usage,
            "finish_reason": finish_reason,
        })
        if content.strip():
            break

    if not content.strip():
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        raise DesignLLMError(
            "模型 content 为空"
            f"（finish_reason={finish_reason}, completion={usage.get('completion_tokens')}, "
            f"reasoning={reasoning}；已试 reasoning_effort=none 与翻倍预算，均被思考链耗尽）"
        )

    parsed = _extract_json_object(content) or {}
    fields = {}
    for key in ("style_positioning", "prompt_image", "prompt_code"):
        value = parsed.get(key)
        if not isinstance(value, str) or not value.strip():
            value = _grab_string(content, key)
        fields[key] = re.sub(r"\s+", " ", value).strip() if isinstance(value, str) else ""

    missing = [k for k, v in fields.items() if not v]
    if missing:
        # 二次补字段：只要求缺失的键，避免首轮 reasoning 吃光预算导致最后一个字段被截断
        follow_messages = messages + [
            {"role": "assistant", "content": content[:4000]},
            {
                "role": "user",
                "content": (
                    "That answer was cut off before these key(s) were complete: "
                    + ", ".join(missing)
                    + ". Reply with ONE json object containing ONLY these keys: "
                    + ", ".join(missing)
                    + ". Use the same measured facts; never invent a hex or a size."
                ),
            },
        ]
        follow_budget = min(budget, 4000)
        content2, usage2, elapsed2, finish2 = _post_chat(endpoint, model_name, follow_messages, follow_budget, timeout)
        passes.append({"stage": "missing:" + ",".join(missing), "budget": follow_budget,
                       "elapsed_s": elapsed2, "usage": usage2, "finish_reason": finish2})
        parsed2 = _extract_json_object(content2) or {}
        for key in missing:
            value = parsed2.get(key)
            if not isinstance(value, str) or not value.strip():
                value = _grab_string(content2, key)
            if isinstance(value, str) and value.strip():
                fields[key] = re.sub(r"\s+", " ", value).strip()
        missing = [k for k, v in fields.items() if not v]
        if not missing:
            usage = usage2
        elapsed = round(elapsed + elapsed2, 1)

    if missing:
        raise DesignLLMError(f"模型输出缺少字段 {missing}（二次补字段后仍缺失）")
    if len(fields["prompt_image"]) < 120 or len(fields["prompt_code"]) < 120:
        raise DesignLLMError(
            f"模型输出过短（image={len(fields['prompt_image'])} 字符, code={len(fields['prompt_code'])} 字符）"
        )

    measured = _measured_hexes(tokens)
    mentioned = {h.upper() for h in _HEX_TOKEN_RE.findall(" ".join(fields.values()))}
    unverified = sorted(mentioned - measured)

    fields["llm"] = {
        "endpoint": endpoint,
        "model": model_name,
        "elapsed_s": elapsed,
        "max_tokens": budget,
        "usage": usage,
        "passes": passes,
        "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
        "unverified_hexes": unverified,
    }
    return fields


#: ---------------------------------------------------------------------------
#: r2：技术栈轻量探针（只认证据、检测不到不写、绝不猜）
#: ---------------------------------------------------------------------------
#: 浏览器侧采样原始信号（计数/布尔），判定全部留在 Python（可表驱动单测）。
_TECH_STACK_JS = r"""
() => {
  const signals = {
    nextData: false, nextRoot: false, nuxt: false, reactRoot: false,
    sveltekit: false, astro: false,
    wpContent: 0, wfPage: false, wfLogo: false,
    framerAttr: false, framerAssets: 0, shopifyTheme: false,
    tailwindHits: 0, styledComponents: 0,
    googleFonts: false, typekit: false, fontAwesome: false, inlineSvg: 0,
  };
  try { signals.nextData = !!document.getElementById("__NEXT_DATA__"); } catch (e) {}
  try { signals.nextRoot = !!document.getElementById("__next"); } catch (e) {}
  try { signals.nuxt = !!((window.__nuxt__) || (window.__NUXT__)); } catch (e) {}
  try { signals.reactRoot = !!document.querySelector("[data-reactroot]"); } catch (e) {}
  try { signals.sveltekit = !!window.__sveltekit; } catch (e) {}
  try { signals.astro = !!document.querySelector("astro-island"); } catch (e) {}
  try { signals.wfPage = !!document.documentElement.getAttribute("data-wf-page"); } catch (e) {}
  try { signals.wfLogo = !!document.querySelector(".w-webflow-logo, .webflow-logo"); } catch (e) {}
  try {
    const fe = document.documentElement;
    // Framer 页面根节点带 framer-XXXXX 形状的 class 与 data-framer-appear-offset 属性
    signals.framerAttr = !!fe.querySelector("[data-framer-appear-offset], [data-framer-name], .framer-_container, [class*='framer-']");
  } catch (e) {}
  try { signals.shopifyTheme = !!(window.Shopify && window.Shopify.theme); } catch (e) {}

  // 资源侧证据：script/link/img src 命中已知路径（封顶 400 个节点防大页拖慢）
  const nodes = Array.from(document.querySelectorAll("script[src], link[href], img[src]")).slice(0, 400);
  for (const n of nodes) {
    const u = (n.getAttribute("src") || n.getAttribute("href") || "");
    if (!u) continue;
    if (u.indexOf("/wp-content/") >= 0) signals.wpContent++;
    if (u.indexOf("framerusercontent.com") >= 0 || u.indexOf("framer.com/modules") >= 0) signals.framerAssets++;
    if (/fonts\.(googleapis|gstatic)\.com/.test(u)) signals.googleFonts = true;
    if (/use\.typekit\.net|typekit\.com/.test(u)) signals.typekit = true;
    if (/cdnjs\.cloudflare\.com.*font-awesome|use\.fontawesome\.com/.test(u)) signals.fontAwesome = true;
  }

  // Tailwind：class 命中 flex/grid/px-/py-/bg-/text- 前缀的元素计数 ≥20 才算
  const twRe = /^(flex|grid|px-|py-|bg-|text-)/;
  const all = Array.from(document.querySelectorAll("body *")).slice(0, 5000);
  let tailwindHits = 0;
  for (const el of all) {
    const cls = el.getAttribute("class");
    if (!cls) continue;
    // class 列表逐个拆开比对，避免 "flexbox-something" 误命中前缀
    if (cls.split(/\s+/).some((c) => twRe.test(c))) tailwindHits++;
  }
  signals.tailwindHits = tailwindHits;

  // styled-components：class 名 .sc- 前缀（生成器形如 sc-AxirZ）
  let styledComponents = 0;
  for (const el of all) {
    const cls = el.getAttribute("class");
    if (!cls) continue;
    if (cls.split(/\s+/).some((c) => c.indexOf("sc-") === 0)) styledComponents++;
  }
  signals.styledComponents = styledComponents;

  // SVG-in-JS：body 直接子树挂大量动态 <svg>（React/Vue 运行时注入痕迹），阈值同 Tailwind
  let inlineSvg = 0;
  for (const el of all) {
    if (el.tagName && el.tagName.toLowerCase() === "svg") inlineSvg++;
  }
  signals.inlineSvg = inlineSvg;
  return signals;
}
"""


def detect_tech_stack(signals: dict[str, Any] | None) -> list[dict[str, str]] | None:
    """把浏览器采到的原始信号判成 [{name, evidence}]；无任何证据 → None（不猜）。"""
    if not isinstance(signals, dict):
        return None
    found: list[dict[str, str]] = []
    n = int(signals.get("tailwindHits") or 0)
    if n >= 20:
        found.append({"name": "Tailwind CSS", "evidence": f"{n} 个元素命中 flex/grid/px-/py-/bg-/text- 工具类"})
    if signals.get("nextData"):
        found.append({"name": "Next.js", "evidence": "__NEXT_DATA__ script 标签"})
    if signals.get("nextRoot"):
        found.append({"name": "Next.js", "evidence": "#__next 根容器"})
    if signals.get("nuxt"):
        found.append({"name": "Nuxt", "evidence": "window.__nuxt__ / __NUXT__ 全局对象"})
    if signals.get("reactRoot"):
        found.append({"name": "React", "evidence": "data-reactroot 属性"})
    if signals.get("sveltekit"):
        found.append({"name": "SvelteKit", "evidence": "window.__sveltekit 全局对象"})
    if signals.get("astro"):
        found.append({"name": "Astro", "evidence": "<astro-island> 自定义元素"})
    wp = int(signals.get("wpContent") or 0)
    if wp > 0:
        found.append({"name": "WordPress", "evidence": f"{wp} 个资源指向 /wp-content/"})
    if signals.get("wfPage") or signals.get("wfLogo"):
        ev = []
        if signals.get("wfPage"):
            ev.append("html[data-wf-page]")
        if signals.get("wfLogo"):
            ev.append(".webflow-logo")
        found.append({"name": "Webflow", "evidence": " / ".join(ev)})
    if signals.get("framerAttr") or int(signals.get("framerAssets") or 0) > 0:
        found.append({"name": "Framer", "evidence": "framer-* class/属性 或 framerusercontent.com 资源"})
    if signals.get("shopifyTheme"):
        found.append({"name": "Shopify", "evidence": "window.Shopify.theme 对象"})
    sc = int(signals.get("styledComponents") or 0)
    if sc >= 5:
        found.append({"name": "styled-components", "evidence": f"{sc} 个元素带 .sc- 前缀 class"})
    if signals.get("googleFonts"):
        found.append({"name": "Google Fonts", "evidence": "fonts.googleapis.com / fonts.gstatic.com link"})
    if signals.get("typekit"):
        found.append({"name": "Adobe Fonts (Typekit)", "evidence": "use.typekit.net link"})
    if signals.get("fontAwesome"):
        found.append({"name": "Font Awesome", "evidence": "font-awesome / use.fontawesome.com 资源"})
    svg = int(signals.get("inlineSvg") or 0)
    if svg >= 10:
        found.append({"name": "SVG-in-JS", "evidence": f"{svg} 个内联 <svg>（运行时注入痕迹）"})
    # 去重：Next.js 双证据只留一条（首条）
    seen: set[str] = set()
    deduped: list[dict[str, str]] = []
    for item in found:
        if item["name"] in seen:
            continue
        seen.add(item["name"])
        deduped.append(item)
    return deduped or None


def extract_tech_signals(page: Any) -> dict[str, Any] | None:
    """在已渲染页面采技术栈原始信号；失败返回 None（不伪造）。"""
    try:
        raw = page.evaluate(_TECH_STACK_JS)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Failed to extract tech signals: {exc}")
        return None
    return raw if isinstance(raw, dict) else None


#: r2：色卡 → CSS variables（纯代码生成，禁 LLM；缺角色跳过，不编值）
_CSS_VAR_ROLES = (
    ("--site-bg", "background"),
    ("--site-surface", "surface"),
    ("--site-text-primary", "text_primary"),
    ("--site-text-secondary", "text_secondary"),
    ("--site-accent", "accent"),
)


def build_css_variables(palette: Any) -> str | None:
    """:root{--site-bg:#XXX;…} —— 角色名对齐 palette 五角色，全部实测值。"""
    if not isinstance(palette, dict):
        return None
    parts: list[str] = []
    for var, role in _CSS_VAR_ROLES:
        item = palette.get(role)
        hex_val = item.get("hex") if isinstance(item, dict) else None
        if hex_val and str(hex_val).startswith("#"):
            parts.append(f"{var}:{hex_val}")
    if not parts:
        return None
    return ":root{" + ";".join(parts) + ";}"


#: r2：design.md 式中文复刻文档（独立一次 LLM 调用；few-shot 骨架抄 docs/workbench-design.md）
DOC_PROMPT = """You write a Chinese markdown replication document from measured web-page facts.

Every number and hex you receive was measured by a headless browser on the real page.
Rules (hard):
1. Never invent a hex. colors.measured_hexes is the COMPLETE and exhaustive list of hexes
   you may write — anything outside it is a hard failure, including brand colors you
   remember for this site. If you need a mid-tone, derive it from a listed hex with HSL
   and say "derived from <hex>".
2. Use only the font families given. If a weight is missing, take the nearest listed
   weight and say so.
3. Snap spacing and radius to the measured scales; never go off-scale.
4. Keep the page's tone: heading case, CTA verbs, and sentence length follow the title
   and measured type sizes.
5. Reuse the measured structure (nav form, grid columns, section rhythm). Do not invent
   new sections or new pages.
6. If a dimension is missing from the input (null/empty), write "not measured" for it
   instead of guessing. This is REQUIRED for null accent colors etc.
7. Output is Chinese markdown only. No English paragraphs, no code fences around the
   whole document, no preamble like "以下是".
8. If render_state.state is "canvas_visual", the page is painted on a canvas/WebGL
   surface: section 3 must tell the color story from colors.visual_palette (sampled from
   the rendered pixels, say so explicitly), and section 2 must describe the canvas
   composition instead of DOM structure. Never call the page a blank / minimalist white
   canvas, and never invent DOM font sizes, spacing or grid columns that were not
   measured — write "not measured" for them.

Document skeleton (exactly these six H2 sections, in this order, these titles):
# {title} · 视觉语言复刻说明
## 1. 概述与定位
2-3 句：站点定位、URL、实测视口（1440x900 headless chromium）、最抓眼球的实测特征。
## 2. 布局意图与视觉动线
一段意图解读 + 一个 ASCII 布局示意图（放在三反引号 monospace 代码块里，用 + - | 画框，
标注导航形态、hero、栅格列数、容器宽度，全部用实测值）。
## 3. 配色决策与设计系统
markdown 表格，表头固定：| 色值 | 角色 | 应用场景 | 决策意图 |。每行一个实测 hex
（背景/表面/文字/强调/聚类色），null 的角色写 not measured 不许进表格。决策意图一列
基于 share/chroma 数据解读该色的使用策略，1-2 句。
## 4. 排版体系
字体族、字号阶梯（全部实测值）、正文 px、标题 px、字重分布、行高、字距。写成紧凑小节。
## 5. 形状与交互微动效
圆角语言（radius_scale 分布与 radius_style 结论）、阴影实测值、间距节奏、transition 实测值。
## 6. 复刻验收清单
- [ ] checkbox 列表，逐项可勾：每个关键 hex、字号阶梯、栅格列数、容器宽度、导航形态、
  圆角分布、间距节奏、字体族。至少 8 项。

Target length: 1500-2500 Chinese characters total. Write the document body only."""


#: 文档校验阈值：六节标记齐全 + 正文 ≥1000 字符（目标 1500-2500 的下限留余量）
_DOC_SECTION_MARKS = ("## 1.", "## 2.", "## 3.", "## 4.", "## 5.", "## 6.")
_DOC_MIN_CHARS = 1000


def _doc_payload(tokens: dict[str, Any]) -> dict[str, Any]:
    """喂给文档调用的瘦身视图：复用 _llm_payload，再补 measured_hexes 白名单与排版细节。"""
    payload = _llm_payload(tokens)
    measured = sorted(_measured_hexes(tokens))
    payload["colors"]["measured_hexes"] = measured
    payload["doc_rules_reminder"] = {
        "sections": list(_DOC_SECTION_MARKS),
        "null_means": "not measured",
        "ascii_layout_required": True,
        "color_table_columns": ["色值", "角色", "应用场景", "决策意图"],
    }
    return payload


def _strip_code_fence(text: str) -> str:
    """去掉整篇围栏（```markdown ... ```）；节内的代码块不受影响。"""
    t = (text or "").strip()
    m = re.match(r"^```[a-zA-Z]*\s*\n(.*)\n?```\s*$", t, re.DOTALL)
    return m.group(1).strip() if m else t


def _validate_doc(doc: str, measured: set[str]) -> str:
    """返回空串表示通过；否则返回中文原因（含缺失节 / 编造 hex / 过短）。"""
    if not isinstance(doc, str) or not doc.strip():
        return "模型 content 为空"
    problems: list[str] = []
    missing = [mark for mark in _DOC_SECTION_MARKS if mark not in doc]
    if missing:
        problems.append(f"缺节 {missing}")
    mentioned = {h.upper() for h in _HEX_TOKEN_RE.findall(doc)}
    invented = sorted(mentioned - measured)
    if invented:
        problems.append(f"出现未实测 hex {invented}")
    if len(doc) < _DOC_MIN_CHARS:
        problems.append(f"正文过短（{len(doc)} < {_DOC_MIN_CHARS} 字符）")
    return "；".join(problems) or ""


def generate_replication_doc(
    tokens: dict[str, Any],
    *,
    base_url: str | None = None,
    model: str | None = None,
    timeout_s: float | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """独立一次 LLM 调用写中文复刻文档；失败抛 DesignLLMError，绝不回落模板。

    预算 ≥8000（需求硬指标），首试 reasoning_effort="none" 关思考链；content 为空
    翻倍预算带 thinking 重试（与三段短文同一套实测结论）。六节/hex/长度校验不过 →
    点名问题补写一次；仍不过 → 显式失败。
    """
    endpoint = (base_url or DESIGN_LLM_BASE_URL).rstrip("/")
    model_name = model or DESIGN_LLM_MODEL
    timeout = timeout_s if timeout_s is not None else DESIGN_LLM_TIMEOUT_S
    budget = max(max_tokens or 0, 8000)

    messages = [
        {"role": "system", "content": DOC_PROMPT},
        {"role": "user", "content": json.dumps(_doc_payload(tokens), ensure_ascii=False)},
    ]
    passes: list[dict[str, Any]] = []
    doc = ""
    content = ""
    usage: dict[str, Any] = {}
    usage_one: dict[str, Any] = {}
    elapsed = 0.0
    finish_reason: Any = None
    for attempt, (effort, attempt_budget) in enumerate(
        ((("none", budget), (None, budget * 2))), start=1
    ):
        content, usage_one, elapsed_one, finish_reason = _post_chat(
            endpoint, model_name, messages, attempt_budget, timeout,
            reasoning_effort=effort,
        )
        elapsed = round(elapsed + elapsed_one, 1)
        passes.append({
            "stage": f"doc:attempt{attempt}",
            "budget": attempt_budget,
            "reasoning_effort": effort,
            "elapsed_s": elapsed_one,
            "usage": usage_one,
            "finish_reason": finish_reason,
        })
        doc = _strip_code_fence(content)
        if doc.strip():
            usage = usage_one
            break

    if not doc.strip():
        reasoning = (usage_one.get("completion_tokens_details") or {}).get("reasoning_tokens")
        raise DesignLLMError(
            "文档生成失败：模型 content 为空"
            f"（finish_reason={finish_reason}, completion={usage_one.get('completion_tokens')}, "
            f"reasoning={reasoning}；已试 reasoning_effort=none 与翻倍预算）"
        )

    measured = _measured_hexes(tokens)
    problem = _validate_doc(doc, measured)
    if problem:
        # 补写一次：点名问题，原文回贴，要求按骨架修复后整篇重发
        follow_messages = messages + [
            {"role": "assistant", "content": (doc or content)[:6000]},
            {
                "role": "user",
                "content": (
                    "That document has problems: " + problem
                    + ". Fix them and resend the COMPLETE document (all six sections, "
                    "## 1. to ## 6.), still Chinese markdown only, no whole-document "
                    "code fence. Never invent a hex; use only the given measured hexes."
                ),
            },
        ]
        content2, usage2, elapsed2, finish2 = _post_chat(
            endpoint, model_name, follow_messages, min(budget, 8000), timeout,
            reasoning_effort="none",
        )
        elapsed = round(elapsed + elapsed2, 1)
        passes.append({
            "stage": "doc:repair", "budget": min(budget, 8000),
            "reasoning_effort": "none",
            "elapsed_s": elapsed2, "usage": usage2, "finish_reason": finish2,
        })
        repaired = _strip_code_fence(content2)
        if repaired.strip():
            doc = repaired
            usage = usage2
        problem = _validate_doc(doc, measured)

    if problem:
        raise DesignLLMError(f"文档生成失败：{problem}（补写一次后仍不达标）")

    mentioned = {h.upper() for h in _HEX_TOKEN_RE.findall(doc)}
    return {
        "doc": doc,
        "llm": {
            "endpoint": endpoint,
            "model": model_name,
            "elapsed_s": elapsed,
            "max_tokens": budget,
            "usage": usage,
            "passes": passes,
            "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
            "unverified_hexes": sorted(mentioned - measured),
        },
    }


_TECH_SECTION_TITLE = "附：检测到的技术栈"


def assemble_replication_doc(doc: str, tech_stack: list[dict[str, str]] | None) -> str:
    """技术栈尾节由代码拼接（不让 LLM 写）；tech_stack 为空 → 原样返回。"""
    if not tech_stack:
        return doc
    lines = ["", "---", "", f"## {_TECH_SECTION_TITLE}", ""]
    for item in tech_stack:
        lines.append(f"- **{item.get('name', '?')}** — {item.get('evidence', '?')}")
    lines.append("")
    return doc + "\n".join(lines)


def merge_doc_result(
    tokens: dict[str, Any],
    doc_result: dict[str, Any] | None,
    *,
    error: str | None = None,
) -> dict[str, Any]:
    """把文档结果合并进 tokens 的浅拷贝；失败记录 doc_error，绝不抹掉已有文档。"""
    merged = dict(tokens)
    merged["doc_generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    if doc_result and doc_result.get("doc"):
        merged["replication_doc"] = assemble_replication_doc(
            doc_result["doc"], merged.get("tech_stack")
        )
        merged["doc_error"] = None
        merged["doc_llm"] = doc_result.get("llm")
    else:
        merged["doc_error"] = error or "文档生成失败（原因未知）"
    return merged


def _run_llm_stages(tokens: dict[str, Any]) -> dict[str, Any]:
    """两次 LLM 调用的编排层：短文与文档互不拖垮（Chief 决策 4）。

    返回 dict 直接 update 进 tokens：style_positioning/prompt_image/prompt_code/
    extract_status/replication_doc/doc_error + tokens["llm"]。
    """
    out: dict[str, Any] = {
        "style_positioning": None, "prompt_image": None, "prompt_code": None,
        "extract_status": "ok", "replication_doc": None, "doc_error": None,
    }
    try:
        llm_out = call_local_llm(tokens)
    except DesignLLMError as exc:
        out["extract_status"] = f"failed:{_classify_llm_error(str(exc))}"
        tokens["llm"] = {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        out["extract_status"] = "failed:llm_error"
        tokens["llm"] = {"ok": False, "error": f"提示词生成异常: {exc}"}
    else:
        out["style_positioning"] = llm_out["style_positioning"]
        out["prompt_image"] = llm_out["prompt_image"]
        out["prompt_code"] = llm_out["prompt_code"]
        tokens["llm"] = llm_out["llm"]

    try:
        doc_result = generate_replication_doc(tokens)
    except DesignLLMError as exc:
        out["doc_error"] = str(exc)
        tokens["doc_error"] = str(exc)
    except Exception as exc:  # noqa: BLE001
        out["doc_error"] = f"文档生成异常: {exc}"
        tokens["doc_error"] = out["doc_error"]
    else:
        merged = merge_doc_result(tokens, doc_result)
        out["replication_doc"] = merged["replication_doc"]
        out["doc_error"] = merged.get("doc_error")
        tokens.update({k: v for k, v in merged.items() if k in (
            "replication_doc", "doc_error", "doc_generated_at", "doc_llm")})
    return out


def regenerate_design_doc(design_id: int) -> dict[str, Any]:
    """用已落库 tokens 重新调 LLM 补文档（不重新截图、不覆盖色卡）。

    只 jsonb_set 整个 design_tokens 键，labels/prompt_* 等兄弟键原样保留。
    """
    from panel.db import connect, write_connect  # 局部导入避免循环依赖

    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, source_url, title, tags FROM visual_designs WHERE id = %s",
            (design_id,),
        )
        row = cur.fetchone()
    if not row:
        return {"ok": False, "error": "not_found", "detail": f"未找到设计卡片 #{design_id}"}
    tokens = (row.get("tags") or {}).get("design_tokens")
    if not isinstance(tokens, dict) or not tokens.get("palette"):
        return {"ok": False, "error": "no_tokens", "detail": "该卡片没有已落库的实测 token，无法补文档"}

    try:
        doc_result = generate_replication_doc(tokens)
    except DesignLLMError as exc:
        merged = merge_doc_result(tokens, None, error=str(exc))
        detail = str(exc)
        ok = False
    else:
        merged = merge_doc_result(tokens, doc_result)
        detail = "ok"
        ok = True

    new_tags = dict(row.get("tags") or {})
    new_tags["design_tokens"] = merged
    with write_connect() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE visual_designs SET tags = %s::jsonb WHERE id = %s RETURNING id",
            (json.dumps(new_tags), design_id),
        )
        saved = cur.fetchone()
        conn.commit()
    return {
        "ok": ok,
        "id": design_id,
        "detail": detail,
        "replication_doc": merged.get("replication_doc"),
        "doc_error": merged.get("doc_error"),
        "saved": bool(saved),
    }



def _typography_summary_input(tokens: dict[str, Any]) -> dict[str, Any] | None:
    """把归一化分布折回 summarize_typography 需要的样本形态（按频次展开，封顶 200）。"""
    typography = tokens.get("typography") or {}
    families: list[str] = []
    for item in typography.get("families") or []:
        families.extend([str(item["value"])] * min(int(item.get("count") or 1), 60))
    sizes: list[int] = []
    for item in typography.get("sizes") or []:
        px = _num(item.get("value"))
        if px is not None:
            sizes.extend([int(round(px))] * min(int(item.get("count") or 1), 60))
    weights: list[str] = []
    for item in typography.get("weights") or []:
        weights.extend([str(item["value"])] * min(int(item.get("count") or 1), 60))
    if not families and not sizes and not weights:
        return None
    return {
        "families": families,
        "sizes": sizes,
        "weights": weights,
        "heading_max_px": typography.get("heading_px"),
    }


def create_placeholder_image(output_path: Path, url: str, error_msg: str) -> None:
    """生成带有 URL 与失败原因的优雅暗黑占位图"""
    try:
        w, h = 1440, 900
        img = np.zeros((h, w, 3), dtype=np.uint8)
        img[:] = (24, 18, 14)  # #0E1218 深色背景

        cv2.rectangle(img, (20, 20), (w - 20, h - 20), (45, 35, 28), 2)
        cv2.putText(img, "DESIGN INSPECTION FAILED", (120, 360),
                    cv2.FONT_HERSHEY_SIMPLEX, 2.0, (80, 80, 240), 4)

        cv2.putText(img, f"Target: {url[:60]}", (120, 450),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.0, (200, 200, 200), 2)
        cv2.putText(img, f"Error: {error_msg[:80]}", (120, 520),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.9, (120, 120, 180), 2)

        cv2.imwrite(str(output_path), img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    except Exception as exc:
        logger.error(f"Failed to generate placeholder: {exc}")


def _classify_llm_error(message: str) -> str:
    """把模型失败原因归成稳定的机器码，便于前端与排错。"""
    msg = message or ""
    if "不可达" in msg:
        return "llm_unreachable"
    if "超时" in msg:
        return "llm_timeout"
    if "content 为空" in msg:
        return "llm_empty_content"
    if "缺少字段" in msg or "过短" in msg or "不是 JSON" in msg:
        return "llm_output"
    return "llm_error"


# --------------------------------------------------------------------------- #
# 页面就绪管道（Smart Page Readiness & Settle Gate）
#
# 旧实现 page.goto(wait_until="load") + wait_for_timeout(1500) 在异步渲染站点上会
# 抓到纯白首帧：abeto 实测 1.5 s 时只有白底 + 旋转 spinner（非白像素 1051/1296000
# = 0.08%），5.4 s 后 3D 场景才真正挂载。抓早了就会把「没渲染完」当成「极简白」。
# --------------------------------------------------------------------------- #

#: 把 closed shadow root 强制成 open：WebGL/3D 站点（abeto 实测）把渲染 canvas 与
#: 交互控件放在关闭的 shadow root 里，常规 querySelectorAll 完全看不到它们，
#: 于是 tokens 只剩 body 白底、视觉元素全为 0。
_FORCE_OPEN_SHADOW_JS = """
(() => {
  const proto = Element.prototype;
  if (!proto.attachShadow || proto.attachShadow.__inspPatched) return;
  const orig = proto.attachShadow;
  const patched = function (init) {
    try { return orig.call(this, Object.assign({}, init || {}, { mode: 'open' })); }
    catch (e) { return orig.call(this, init); }
  };
  patched.__inspPatched = true;
  proto.attachShadow = patched;
})();
"""

#: 就绪探针：一次取回「可见元素 / 自带文本元素 / canvas 数 / 加载指示器 / 是否动态挂载壳」。
#: 深度遍历普通子树 + open shadow root（含被上面强制打开的）。
_PAGE_READY_JS = r"""
() => {
  const collect = (root, out) => {
    for (const el of root.querySelectorAll("*")) {
      out.push(el);
      if (el.shadowRoot) collect(el.shadowRoot, out);
    }
    return out;
  };
  let all = [];
  try { all = collect(document, []).slice(0, 6000); } catch (e) { all = []; }

  let visible = 0, text = 0, canvas = 0;
  for (const el of all) {
    const tag = el.tagName ? el.tagName.toLowerCase() : "";
    if (tag === "canvas") canvas++;
    let r;
    try { r = el.getBoundingClientRect(); } catch (e) { continue; }
    if (r.width < 1 || r.height < 1) continue;
    let cs;
    try { cs = getComputedStyle(el); } catch (e) { continue; }
    if (!cs) continue;
    if (cs.display === "none" || cs.visibility === "hidden") continue;
    if (parseFloat(cs.opacity || "1") <= 0.05) continue;
    visible++;
    const hasOwnText = Array.from(el.childNodes || []).some(
      (n) => n.nodeType === 3 && (n.textContent || "").trim().length > 1
    );
    if (hasOwnText) text++;
  }

  // 加载指示器：spinner / loader / skeleton 类命名（abeto 的 spinner 实测 5.4 s 才移除）
  let loader = 0;
  const loaderSelectors = ["#loader", ".loader", ".spinner", ".skeleton",
    "[class*='spinner']", "[class*='loading']", "[class*='skeleton']", "[class*='placeholder']"];
  for (const sel of loaderSelectors) {
    try { if (document.querySelector(sel)) loader++; } catch (e) {}
  }

  // 动态挂载容器：异步框架把真实界面挂到这些根节点，命中说明「此刻的 DOM 可能只是外壳」
  const mountSelectors = ["#app", "#root", "#__next", "#__nuxt", "[data-reactroot]",
    "#webgl", "canvas", "astro-island", "[id*='canvas']"];
  let dynamicMount = false;
  for (const sel of mountSelectors) {
    try { if (document.querySelector(sel)) { dynamicMount = true; break; } } catch (e) {}
  }

  return {
    visible: visible, text: text, canvas: canvas, loader: loader,
    dynamicMount: dynamicMount, domNodes: all.length,
    scrollHeight: Math.max(
      document.documentElement ? document.documentElement.scrollHeight || 0 : 0,
      document.body ? document.body.scrollHeight : 0
    )
  };
}
"""

#: 判为「内容极低」的可见元素下限（与验收不变量 < 15 对齐）
_LOW_VISIBLE_ELEMENTS = 15
#: 判为「视觉上就是一张空底」的内容占比上限。实测标定（1440×900 JPEG q85）：
#:   abeto 1.5 s 纯白首帧 + spinner = 0.0008
#:   abeto 8 s 已渲染 3D 场景（大面积单色海面 + 岛） = 0.0484
#: 取 0.005 落在两者之间，距真实渲染场景仍有 ~10 倍余量，避免把「大面积单色」的
#: 正经设计误杀。
_EMPTY_VISUAL_RATIO = 0.005
#: 这些 render_state 一律不许交给 LLM 定性（否则就是「极简主义纯白艺术」那类假结论）
_UNREADY_RENDER_STATES = frozenset({"unrendered_shell", "canvas_blank", "empty_page"})


def _wait_for_page_settled(page: Any, timeout: float = 8.0) -> dict[str, Any]:
    """复合就绪管道：networkidle 宽限 → 字体 → 微滚动懒加载 → DOM/视觉静止。

    返回最后一次就绪探针结果（附 ``settled``）。每一步都是尽力而为：
    networkidle 在带埋点/WebSocket 的站点上永远不会 idle，字体接口也可能缺失，
    所以任何一步超时都只降级、不抛错，最终判据落在「DOM 连续两次采样一致且无加载器」。
    """
    deadline = time.monotonic() + max(0.5, float(timeout))

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    # 1) networkidle 宽限容错：只给一段有限宽限，超时继续走确定性判据
    try:
        page.wait_for_load_state("networkidle", timeout=int(min(3000, remaining() * 1000)) or 1)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"networkidle grace skipped: {exc}")

    # 2) webfont 加载完成：字体迟到会改变排版尺寸，token 与截图会错位
    try:
        page.evaluate(
            "() => (document.fonts && document.fonts.ready)"
            " ? document.fonts.ready.then(() => true) : true"
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"document.fonts.ready skipped: {exc}")

    # 3) 微滚动触发懒加载：IntersectionObserver 驱动的组件只在进入视口后挂载
    try:
        page.evaluate(
            """() => {
              const step = Math.max(200, Math.round(window.innerHeight * 0.6));
              window.scrollTo(0, step);
              window.scrollTo(0, 0);
            }"""
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"micro-scroll skipped: {exc}")

    # 4) DOM / 视觉静止：连续两次探针签名一致，且页面上没有加载指示器
    prev_sig: tuple[Any, ...] | None = None
    stable_hits = 0
    last: dict[str, Any] = {}
    while remaining() > 0:
        try:
            last = page.evaluate(_PAGE_READY_JS) or {}
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"readiness probe failed: {exc}")
            last = {}
        sig = (
            last.get("domNodes"), last.get("visible"), last.get("text"),
            last.get("canvas"), last.get("loader"),
        )
        if prev_sig is not None and sig == prev_sig:
            stable_hits += 1
        else:
            stable_hits = 0
        prev_sig = sig
        if stable_hits >= 1 and not last.get("loader"):
            break
        try:
            page.wait_for_timeout(int(min(250, remaining() * 1000)) or 1)
        except Exception:  # noqa: BLE001
            break
    last["settled"] = True
    return last


def _visual_content_ratio(image_bytes: bytes | None) -> float | None:
    """截图里「与主背景色不同的像素」占比：纯白首帧 ≈ 0.001，真实界面 ≈ 0.9+。

    以量化后的众数色当背景，深色站点（深底浅字）与浅色站点都适用，不会把深色设计
    误判成空。解码失败返回 None（调用方据此降级为「不阻断」）。
    """
    if not image_bytes:
        return None
    try:
        arr = np.frombuffer(image_bytes, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None or img.size == 0:
            return None
        flat = img.reshape(-1, 3).astype(np.int32)
        # 量化到 16 级/通道后取众数，抑制 JPEG 噪声与抗锯齿过渡色
        q = flat // 16
        packed = (q[:, 0] << 8) | (q[:, 1] << 4) | q[:, 2]
        counts = np.bincount(packed, minlength=4096)
        bg_share = float(counts.max()) / float(packed.size)
        return round(1.0 - bg_share, 4)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"visual content ratio failed: {exc}")
        return None


def _screenshot_palette(image_bytes: bytes | None, k: int = 5, min_share: float = 0.01) -> list[dict[str, Any]]:
    """从截图真实像素里取主色（画布/3D 站点的色卡只能从这里来）。

    与 getComputedStyle 的 CSS 色卡互补：canvas 画出来的颜色不存在于任何 CSS 属性里，
    只存在于渲染后的像素。返回 ``[{hex, share}]``，按占比降序；解不出图就返回空列表。
    """
    if not image_bytes:
        return []
    try:
        img = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None or img.size == 0:
            return []
        flat = img.reshape(-1, 3).astype(np.float64)
        # 4 位/通道量化后的直方图 → 取 top-k 桶，桶内真实均值当代表色
        q = (flat // 16).astype(np.int32)
        packed = (q[:, 0] << 8) | (q[:, 1] << 4) | q[:, 2]
        counts = np.bincount(packed, minlength=4096)
        total = float(packed.size)
        out: list[dict[str, Any]] = []
        for idx in np.argsort(-counts)[:k]:
            n = int(counts[idx])
            share = n / total
            if n <= 0 or share < min_share:
                continue
            mean_bgr = flat[packed == idx].mean(axis=0)
            b, g, r = (int(round(float(v))) for v in mean_bgr)
            out.append({"hex": _rgb_to_hex(r, g, b), "share": round(share, 4)})
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"screenshot palette failed: {exc}")
        return []


def _assess_render_state(probe: dict[str, Any] | None, image_bytes: bytes | None) -> dict[str, Any]:
    """防空门禁：区分「真实画布/视觉内容」与「未渲染外壳」。

    只有「DOM 内容极低」时才会去看截图：视觉上确有大面积内容（3D/画布/大图）就记
    ``canvas_visual`` 放行；视觉上也几乎是纯底色则记 ``unrendered_shell`` / ``canvas_blank``，
    调用方据此跳过 LLM 并写明真实原因，绝不把没渲染完的首屏定性成极简设计。
    """
    p = probe or {}
    visible = int(p.get("visible") or 0)
    text = int(p.get("text") or 0)
    canvas = int(p.get("canvas") or 0)
    dynamic = bool(p.get("dynamicMount"))
    loader = int(p.get("loader") or 0)
    ratio = _visual_content_ratio(image_bytes)

    low_content = text == 0 or visible < _LOW_VISIBLE_ELEMENTS
    if not low_content:
        state, detail = "ok", None
    elif ratio is None:
        # 量不出视觉占比就不阻断，只把事实留在证据里
        state, detail = "ok", None
    elif ratio >= _EMPTY_VISUAL_RATIO:
        state = "canvas_visual"
        detail = (
            f"页面视觉已渲染（非背景像素占比 {ratio:.1%}），但 DOM 内无自带文本元素"
            f"（visible={visible}, canvas={canvas}）：属于画布/3D 渲染体验，"
            "排版与色卡只能引用实测值，不得虚构 DOM 字号与间距"
        )
    elif canvas > 0:
        state = "canvas_blank"
        detail = (
            f"画布存在但仍是空白（非背景像素占比 {ratio:.1%}, canvas={canvas}, "
            f"loader={loader}）：首屏未渲染完成"
        )
    elif dynamic:
        state = "unrendered_shell"
        detail = (
            f"动态挂载容器已存在但内容未浮现（非背景像素占比 {ratio:.1%}, visible={visible}, "
            f"text={text}, loader={loader}）：首屏仍是外壳/骨架屏"
        )
    else:
        state = "empty_page"
        detail = (
            f"页面视觉上为空（非背景像素占比 {ratio:.1%}, visible={visible}, text={text}）"
        )

    return {
        "state": state,
        "detail": detail,
        "visual_content_ratio": ratio,
        "visible_elements": visible,
        "text_elements": text,
        "canvas_count": canvas,
        "loader_visible": loader,
        "dynamic_mount": dynamic,
    }


def _progressive_ready_wait(
    page: Any, probe: dict[str, Any] | None, timeout: float = 8.0, interval_ms: int = 400,
) -> dict[str, Any]:
    """内容极低且存在动态挂载容器时的渐进式就绪等待（最高 8 s）。

    条件不成立（内容本来就够）时立即返回，不做任何等待；成立时轮询直到内容浮现、
    加载器消失或超时。返回最后一次探针（附 ``waited_s`` 与 ``recovered``）。
    """
    p = probe or {}
    visible = int(p.get("visible") or 0)
    text = int(p.get("text") or 0)
    if not (text == 0 or visible < _LOW_VISIBLE_ELEMENTS) or not p.get("dynamicMount"):
        p = dict(p)
        p.update({"waited_s": 0.0, "recovered": False})
        return p

    deadline = time.monotonic() + max(0.0, float(timeout))
    last = dict(p)
    t0 = time.monotonic()
    while time.monotonic() < deadline:
        try:
            page.wait_for_timeout(interval_ms)
            last = page.evaluate(_PAGE_READY_JS) or last
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"progressive ready probe failed: {exc}")
            break
        if int(last.get("text") or 0) > 0 or int(last.get("visible") or 0) >= _LOW_VISIBLE_ELEMENTS:
            break
        if not last.get("loader") and int(last.get("canvas") or 0) == 0:
            # 加载器已消失且没有画布：再给一轮采样机会，仍空就是真的空
            continue
    last = dict(last)
    last.update({"waited_s": round(time.monotonic() - t0, 2), "recovered": last is not p})
    return last


def _execute_inspect_job(job_id: int, url: str) -> None:
    """后台执行真实的 Playwright 抓取与分析，严禁假数据兜底"""
    _JOBS[job_id]["status"] = "running"
    _JOBS[job_id]["stage"] = "fetch"
    _JOBS[job_id]["stage_label"] = "正在访问站点与抓取首屏…"
    _JOBS[job_id]["progress_pct"] = 25

    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url

    slug = re.sub(r"[^a-zA-Z0-9]+", "_", url)[:40]
    ts = int(time.time())
    shot_filename = f"design_{slug}_{ts}.jpg"
    shot_path = DESIGN_SNAPSHOT_DIR / shot_filename
    full_filename = f"design_{slug}_full_{ts}.jpg"
    mobile_filename = f"design_{slug}_mobile_{ts}.jpg"
    placeholder_filename = f"placeholder_{slug}_{ts}.jpg"
    placeholder_path = DESIGN_SNAPSHOT_DIR / placeholder_filename

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            # 关闭的 shadow root 里的 canvas/控件一律强制成 open，否则 tokens 只剩 body 白底
            page.add_init_script(_FORCE_OPEN_SHADOW_JS)
            page.goto(url, wait_until="load", timeout=25000)

            # 复合就绪管道替换旧的「load + 硬等 1.5 s」：异步渲染站点（abeto 实测
            # 5.4 s 才挂载 3D 场景）在 load 之后还要等组件与画布就绪，抓早了就是纯白首帧。
            probe = _wait_for_page_settled(page, timeout=8.0)
            probe = _progressive_ready_wait(page, probe, timeout=8.0)
            logger.info(f"design readiness for {url}: {probe}")

            _JOBS[job_id]["stage"] = "screenshot"
            _JOBS[job_id]["stage_label"] = "截取首屏 / 整页 / 移动端三件套…"
            _JOBS[job_id]["progress_pct"] = 50

            title = page.title() or "Untitled Web Design"

            screenshots: dict[str, str | None] = {
                "first": f"/design-shots/{shot_filename}",
                "full": None,
                "mobile": None,
            }
            screenshot_errors: dict[str, str] = {}

            # 1. 首屏 1440×900（preview_url 列语义不变）；返回字节同时用于防空门禁
            shot_bytes = page.screenshot(path=str(shot_path), quality=85, type="jpeg")

            _JOBS[job_id]["stage"] = "tokens"
            _JOBS[job_id]["stage_label"] = "正在采集 12 类真实设计 token 与技术栈探针…"
            _JOBS[job_id]["progress_pct"] = 72

            # 先采 token / tech（页面未改过），再做整页截图（整页 cap 会改 overflow）
            raw_tokens = extract_design_tokens(page)
            tech_signals = extract_tech_signals(page)
            tech_stack = detect_tech_stack(tech_signals)

            # 2. 整页截图：full_page=True，高度 cap 8000px（注入 overflow 避免超长页撑爆）
            try:
                page.evaluate(
                    """() => {
                      const cap = 8000;
                      const h = Math.max(
                        document.documentElement.scrollHeight || 0,
                        document.body ? document.body.scrollHeight : 0
                      );
                      if (h > cap) {
                        document.documentElement.style.maxHeight = cap + 'px';
                        document.documentElement.style.overflow = 'hidden';
                        if (document.body) {
                          document.body.style.maxHeight = cap + 'px';
                          document.body.style.overflow = 'hidden';
                        }
                      }
                    }"""
                )
                page.screenshot(
                    path=str(DESIGN_SNAPSHOT_DIR / full_filename),
                    quality=85, type="jpeg", full_page=True,
                )
                screenshots["full"] = f"/design-shots/{full_filename}"
            except Exception as shot_exc:  # noqa: BLE001
                screenshot_errors["full"] = str(shot_exc)[:240]
                logger.warning(f"full-page screenshot failed for {url}: {shot_exc}")

            # 3. 移动端 390×844 首屏（独立 context，不污染桌面 page）
            try:
                mobile_ctx = browser.new_context(
                    viewport={"width": 390, "height": 844},
                    device_scale_factor=2, is_mobile=True, has_touch=True,
                )
                mobile_page = mobile_ctx.new_page()
                mobile_page.add_init_script(_FORCE_OPEN_SHADOW_JS)
                mobile_page.goto(url, wait_until="load", timeout=25000)
                # 移动端同一套就绪逻辑：窄视口下断点常换组件，硬等更容易抓到空壳
                _wait_for_page_settled(mobile_page, timeout=8.0)
                mobile_page.screenshot(
                    path=str(DESIGN_SNAPSHOT_DIR / mobile_filename),
                    quality=85, type="jpeg",
                )
                screenshots["mobile"] = f"/design-shots/{mobile_filename}"
                mobile_ctx.close()
            except Exception as shot_exc:  # noqa: BLE001
                screenshot_errors["mobile"] = str(shot_exc)[:240]
                logger.warning(f"mobile screenshot failed for {url}: {shot_exc}")

            browser.close()

            tokens = build_design_tokens(raw_tokens, url=url, title=title)

            # 防空门禁：DOM 内容极低时用截图视觉占比判断「真实画布体验」还是「未渲染外壳」。
            # 未渲染的一律不交给 LLM，否则 27B 会把纯白首帧定性成「极简主义纯白艺术」。
            render_state = _assess_render_state(probe, shot_bytes)

            if tokens:
                tokens["screenshots"] = screenshots
                tokens["render_state"] = render_state
                if screenshot_errors:
                    tokens["screenshot_errors"] = screenshot_errors
                tokens["tech_stack"] = tech_stack
                colors = list((tokens.get("palette") or {}).get("palette_colors") or [])
                typography_note = summarize_typography(_typography_summary_input(tokens))
                layout = tokens.get("layout") or {}
                layout_style = summarize_layout({
                    "columns": layout.get("grid_columns"),
                    "nav": layout.get("nav"),
                    "hero_image": layout.get("hero_image"),
                }) if layout else None
            else:
                colors, typography_note, layout_style = [], None, None

            # 画布/3D 站点的颜色不在任何 CSS 属性里，只存在于渲染后的像素：
            # 用截图实测主色补齐色卡，否则「3D 场景」的 tokens 会只剩 body 白底。
            if tokens and render_state["state"] == "canvas_visual":
                pixel_palette = _screenshot_palette(shot_bytes)
                if pixel_palette:
                    tokens["visual_palette"] = pixel_palette
                    palette = tokens.setdefault("palette", {})
                    merged = list(palette.get("palette_colors") or [])
                    for item in pixel_palette:
                        if item["hex"] not in merged:
                            merged.append(item["hex"])
                    palette["palette_colors"] = merged[:8]
                    palette["visual_palette_source"] = (
                        "screenshot pixels — canvas 内容没有任何 CSS 颜色可读"
                    )
                    colors = merged[:8]

            _JOBS[job_id]["stage"] = "prompt"
            _JOBS[job_id]["stage_label"] = "本地 27B 归纳风格定性、撰写提示词与复刻文档（约 2-4 分钟）…"
            _JOBS[job_id]["progress_pct"] = 85

            # 模型只做归纳；短文与文档分两次调用、互不拖垮；失败一律 NULL + 显式原因
            style_positioning = None
            prompt_image = None
            prompt_code = None
            prompt_error = None
            if not tokens:
                extract_status = "failed:no_tokens"
                prompt_error = "未能从页面提取设计 token（页面可能未渲染完成或站点拒绝脚本）"
            elif render_state["state"] in _UNREADY_RENDER_STATES:
                # 真实空态/未就绪：写明原因，绝不请模型对空壳做风格定性
                extract_status = f"failed:{render_state['state']}"
                prompt_error = render_state["detail"]
                tokens["extract_status"] = extract_status
                tokens["llm"] = {"ok": False, "error": prompt_error, "skipped": "render_gate"}
                logger.warning(f"design render gate blocked LLM for {url}: {render_state['state']} — {prompt_error}")
            else:
                stages = _run_llm_stages(tokens)
                style_positioning = stages.get("style_positioning")
                prompt_image = stages.get("prompt_image")
                prompt_code = stages.get("prompt_code")
                extract_status = stages.get("extract_status") or "ok"
                if extract_status != "ok":
                    prompt_error = (tokens.get("llm") or {}).get("error")
                tokens.update({
                    "style_positioning": style_positioning,
                    "prompt_image": prompt_image,
                    "prompt_code": prompt_code,
                    "extract_status": extract_status,
                })

            result_meta = {
                "id": None,
                "url": url,
                "title": title,
                "colors": colors,
                "typography": typography_note,
                "layout_style": layout_style,
                "shot_path": str(shot_path),
                "preview_url": f"/design-shots/{shot_filename}",
                "placeholder_url": f"/design-shots/{placeholder_filename}",
                # 兼容旧字段：prompt_replication 只在模型成功时非空
                "prompt_replication": prompt_image,
                "prompt_image": prompt_image,
                "prompt_code": prompt_code,
                "style_positioning": style_positioning,
                "prompt_error": prompt_error,
                "extract_status": extract_status,
                "design_tokens": tokens,
                "screenshots": screenshots,
                "tech_stack": (tokens or {}).get("tech_stack") if tokens else None,
                "replication_doc": (tokens or {}).get("replication_doc") if tokens else None,
                "doc_error": (tokens or {}).get("doc_error") if tokens else None,
                "css_variables": build_css_variables((tokens or {}).get("palette")) if tokens else None,
            }

            # 同一 URL 只保留一行（UPSERT），避免反复验收把库灌成重复行
            try:
                result_meta["id"] = _upsert_design(result_meta)
            except Exception as dberr:
                logger.warning(f"Failed to save visual_designs to DB: {dberr}")

            _JOBS[job_id].update({
                "status": "done",
                "stage": "done",
                "stage_label": "分析完成",
                "progress_pct": 100,
                "finished_at": time.time(),
                "error": None,
                "result": result_meta,
            })

    except Exception as exc:
        logger.error(f"Inspect job {job_id} failed for {url}: {exc}")
        create_placeholder_image(placeholder_path, url, str(exc))
        _JOBS[job_id].update({
            "status": "failed",
            "stage": "failed",
            "stage_label": "抓取分析失败",
            "progress_pct": 100,
            "finished_at": time.time(),
            "error": str(exc),
            "result": None,
            "placeholder_url": f"/design-shots/{placeholder_filename}",
        })


_UPSERT_UPDATE_SQL = """
UPDATE visual_designs
   SET title = %s,
       style_category = 'web_inspect',
       preview_url = %s,
       palette_colors = %s::jsonb,
       typography_note = %s,
       layout_style = %s,
       tags = %s::jsonb,
       created_at = now()
 WHERE id = (SELECT id FROM visual_designs
              WHERE source_url = %s
              ORDER BY id DESC
              LIMIT 1)
RETURNING id
"""

_UPSERT_INSERT_SQL = """
INSERT INTO visual_designs
       (title, style_category, preview_url, palette_colors, typography_note,
        layout_style, source_url, tags)
VALUES (%s, 'web_inspect', %s, %s::jsonb, %s, %s, %s, %s::jsonb)
RETURNING id
"""


def _design_tags_payload(meta: dict[str, Any], slug: str) -> dict[str, Any]:
    """把 design_tokens 与提示词塞进 tags jsonb（不动表结构，便于 `tags ? 'design_tokens'` 回查）。

    tags 从数组升级成对象后，`labels` 保留原来的展示用标签；`/design` 渲染层会把
    labels 抽出来喂模板，模板结构不用改。
    """
    labels = meta.get("tags")
    payload: dict[str, Any] = {}
    if isinstance(labels, dict):
        payload = dict(labels)
        labels = payload.pop("labels", [])
    if not isinstance(labels, list) or not labels:
        labels = ["web_inspect", slug[:10]]
    payload["labels"] = [str(x) for x in labels]

    tokens = meta.get("design_tokens")
    if isinstance(tokens, dict):
        payload["design_tokens"] = tokens
        payload["extract_status"] = tokens.get("extract_status")
        payload["extract_version"] = tokens.get("version")
        if tokens.get("style_positioning"):
            payload["style_positioning"] = tokens["style_positioning"]
        if tokens.get("prompt_image"):
            payload["prompt_image"] = tokens["prompt_image"]
        if tokens.get("prompt_code"):
            payload["prompt_code"] = tokens["prompt_code"]
    elif meta.get("extract_status"):
        payload["extract_status"] = meta["extract_status"]
    return payload


def _upsert_design(meta: dict[str, Any]) -> int | None:
    """同一站点只保留一行：先更新最新一行，没有才插入，返回行 id。

    唯一索引 `uq_visual_designs_source_url` 是最后一道闸；并发下若 INSERT 撞上唯一
    冲突，重试一次 UPDATE（此时另一路已把行插好），绝不静默吞掉、也不重复插入。
    """
    source_url = (meta.get("url") or "").strip()
    if not source_url:
        logger.warning("skip visual_designs persist: empty source_url")
        return None

    slug = re.sub(r"[^a-zA-Z0-9]+", "_", source_url)[:40]
    tags = _design_tags_payload(meta, slug)
    title = (meta.get("title") or "")[:100]
    colors_json = json.dumps(meta.get("colors") or [])
    update_params = (
        title,
        meta.get("preview_url"),
        colors_json,
        meta.get("typography"),
        meta.get("layout_style"),
        json.dumps(tags),
        source_url,
    )
    insert_params = (
        title,
        meta.get("preview_url"),
        colors_json,
        meta.get("typography"),
        meta.get("layout_style"),
        source_url,
        json.dumps(tags),
    )

    for attempt in (1, 2):
        try:
            with write_connect() as conn, conn.cursor() as cur:
                cur.execute(_UPSERT_UPDATE_SQL, update_params)
                row = cur.fetchone()
                if row:
                    conn.commit()
                    return int(row["id"])
                cur.execute(_UPSERT_INSERT_SQL, insert_params)
                row = cur.fetchone()
                conn.commit()
                return int(row["id"]) if row else None
        except psycopg.errors.UniqueViolation:
            if attempt == 2:
                raise
            logger.info(f"visual_designs unique race on {source_url}, retrying update")
    return None


def start_inspect_job(url: str) -> int:
    """启动异步逆向任务，立即返回整数型 job_id"""
    global _JOB_ID_COUNTER
    with _JOB_LOCK:
        _JOB_ID_COUNTER += 1
        job_id = _JOB_ID_COUNTER

    _JOBS[job_id] = {
        "ok": True,
        "job_id": job_id,
        "url": url,
        "status": "pending",
        "stage": "pending",
        "stage_label": "排队准备中…",
        "progress_pct": 0,
        "created_at": time.time(),
        "result": None,
        "error": None,
    }
    _THREAD_POOL.submit(_execute_inspect_job, job_id, url)
    return job_id


def get_inspect_job(job_id: int | str) -> dict[str, Any] | None:
    try:
        jid = int(job_id)
    except (ValueError, TypeError):
        return None
    return _JOBS.get(jid)


def inspect_web_design_sync(url: str, timeout: float = 420.0) -> dict[str, Any]:
    """同步逆向抽取（供脚本与单测直接调用）。

    真实管线含一次本地 27B 调用（实测 91~190 s/站点），故默认上限放到 420 s。
    """
    job_id = start_inspect_job(url)
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = get_inspect_job(job_id)
        if j and j.get("status") in ("done", "completed", "failed"):
            if j.get("status") in ("done", "completed"):
                return j["result"]
            raise RuntimeError(f"Inspect failed: {j.get('error')}")
        time.sleep(0.5)
    raise TimeoutError(f"Inspect job timed out for {url}")
