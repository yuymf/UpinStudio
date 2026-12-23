/* ==========================================================================
   UpinStudio · 构图对比板（t_ea34817f · B）
   --------------------------------------------------------------------------
   一镜一味地看，和「两三帧并排看构图」是两种工作方式。本文件只做后者：
     卡片多选 / 光箱里按 C 收录（2–9 帧）→ 并排对比 → 所见即所导的拼图 PNG。

   设计约束（写死在这里，改之前先读卡）：
     * 上限 9 帧，3×3 排布（2 帧 1×2、3–4 帧 2×2、5–9 帧 3×3；
       ≤700px 视口：2 帧竖排、3 帧以上 2 列，绝不横向溢出）。
     * 等比展示 = 只缩放不拉伸。统一高度模式下每格等高、图 contain 留边；
       原始比例模式下等宽、各按自身比例落高。
     * 「白边 / 黑边」= 卡纸色（matte）：板上每格真的铺一层卡纸，图居中 contain。
       同一种算法同时供导出 canvas 使用 —— 板子看到什么，导出的 PNG 就是什么。
       卡纸色是**用户选的拼图底色**，不随主题走，所以这里是字面值而非语义变量；
       页面 chrome（控件、文字、边框）一律仍走 --fg/--surface/--line 语义变量。
     * 主色 hex / 色相桶是「有就画、没有就不画」的字段，这里绝不臆造颜色。
     * 帧可点开原图 1:1 —— 直链沿用光箱的 keyframe_url（/keyframes/<asset>/<idx>.jpg?v=…）。
     * 光箱里也能干这件事：顶栏「加入对比」+ 快捷键 C 收录、Enter 开板（达芬奇口径：
       边切镜边攒帧，攒够了一次性并排看）。
   ========================================================================== */
(function () {
  "use strict";

  var MAX_FRAMES = 9;
  /* 卡纸厚度（px）：板上与导出各自按比例放大，视觉一致 */
  var MAT_NORMAL = 8;
  var MAT_COMPACT = 6;
  /* 导出用的卡纸厚度（像素级，按 2–8 倍分辨率放大后仍清晰） */
  var EXPORT_MAT = 14;

  var wall = document.getElementById("wall");
  var cardsSlot = document.getElementById("cards-slot");
  if (!wall && !cardsSlot) {
    return; /* 非分镜页：零副作用 */
  }

  var picked = []; /* [{shot, key, thumb, scale, band, camera, tc, file, hexKey, hexDom}] */
  var bar = null;
  var overlay = null;
  var gridEl = null;
  var alignMode = "height";
  var borderMode = "light";
  var lastTrigger = null;
  var prevOverflow = "";
  var resizeTimer = null;

  /* ------------------------------------------------------------------ */
  /* 读取 / 同步卡片状态                                                 */
  /* ------------------------------------------------------------------ */

  function snapshot(card) {
    var ds = card.dataset || {};
    return {
      shot: String(ds.shot || ""),
      key: String(ds.key || ""),
      thumb: String(ds.thumb || ""),
      scale: String(ds.scaleLabel || ""),
      band: String(ds.bandLabel || ""),
      camera: String(ds.cameraLabel || ""),
      tc: String(ds.tc || ""),
      file: String(ds.file || ""),
      hexKey: String(ds.keyHex || ""),
      hexDom: String(ds.dominantHex || "")
    };
  }

  function cardFor(shot) {
    var scope = document.getElementById("wall") || document.getElementById("cards-slot");
    if (!scope) {
      return null;
    }
    var node = scope.querySelector('article.frame[data-shot="' + shot + '"]');
    return node;
  }

  function indexOfShot(shot) {
    for (var i = 0; i < picked.length; i++) {
      if (picked[i].shot === shot) {
        return i;
      }
    }
    return -1;
  }

  function paintCard(shot) {
    var card = cardFor(shot);
    if (!card) {
      return;
    }
    var pos = indexOfShot(shot);
    var btn = card.querySelector("[data-cmp-toggle]");
    var box = card.querySelector(".frame-thumb-box");
    if (pos < 0) {
      card.classList.remove("is-cmp-sel");
      if (btn) {
        btn.classList.remove("is-on");
        btn.setAttribute("aria-pressed", "false");
        btn.setAttribute("aria-label", "加入对比板");
        btn.setAttribute("title", "加入对比板（可选 2–9 帧并排）");
      }
      var stale = box && box.querySelector(".cmp-order");
      if (stale) {
        stale.remove();
      }
      return;
    }
    card.classList.add("is-cmp-sel");
    if (btn) {
      btn.classList.add("is-on");
      btn.setAttribute("aria-pressed", "true");
      btn.setAttribute("aria-label", "移出对比板");
      btn.setAttribute("title", "移出对比板（第 " + (pos + 1) + " 帧）");
    }
    if (box) {
      var badge = box.querySelector(".cmp-order");
      if (!badge) {
        badge = document.createElement("span");
        badge.className = "cmp-order";
        box.appendChild(badge);
      }
      badge.textContent = String(pos + 1);
    }
  }

  function paintAll() {
    /* #wall 会在无刷新筛选/无限滚动时被整段换掉，所以每次都现查，不缓存节点 */
    var scope = document.getElementById("wall") || document.getElementById("cards-slot");
    if (!scope) {
      return;
    }
    var cards = scope.querySelectorAll("article.frame");
    for (var i = 0; i < cards.length; i++) {
      paintCard(String(cards[i].dataset.shot || ""));
    }
  }

  /* ------------------------------------------------------------------ */
  /* 多选                                                                */
  /* ------------------------------------------------------------------ */

  function toast(msg) {
    var el = document.getElementById("cmp-toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "cmp-toast";
      el.className = "cmp-toast";
      el.setAttribute("role", "status");
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.hidden = false;
    if (el._timer) {
      clearTimeout(el._timer);
    }
    el._timer = setTimeout(function () {
      el.hidden = true;
    }, 1800);
  }

  function togglePick(card) {
    var snap = snapshot(card);
    if (!snap.shot) {
      return;
    }
    var at = indexOfShot(snap.shot);
    if (at >= 0) {
      picked.splice(at, 1);
    } else {
      if (picked.length >= MAX_FRAMES) {
        toast("最多并排 " + MAX_FRAMES + " 帧（3×3），先移出一帧");
        return;
      }
      picked.push(snap);
    }
    paintAll();
    renderBar();
    syncLightboxEntry();
  }

  function toggleShot(shot) {
    var card = cardFor(shot);
    if (card) {
      togglePick(card);
    }
  }

  function removePick(shot) {
    var at = indexOfShot(shot);
    if (at < 0) {
      return;
    }
    picked.splice(at, 1);
    paintAll();
    renderBar();
    syncLightboxEntry();
  }

  function clearPicks() {
    picked = [];
    paintAll();
    renderBar();
    syncLightboxEntry();
  }

  function ensureBar() {
    if (bar) {
      return bar;
    }
    bar = document.createElement("div");
    bar.className = "cmp-bar";
    bar.id = "cmp-bar";
    bar.hidden = true;
    bar.innerHTML =
      '<span class="cmp-bar-count" id="cmp-bar-count"></span>' +
      '<div class="cmp-bar-thumbs" id="cmp-bar-thumbs"></div>' +
      '<button type="button" class="cmp-btn" id="cmp-bar-clear">清空</button>' +
      '<button type="button" class="cmp-btn cmp-btn-primary" id="cmp-bar-open">并排对比</button>';
    document.body.appendChild(bar);

    bar.querySelector("#cmp-bar-clear").addEventListener("click", clearPicks);
    bar.querySelector("#cmp-bar-open").addEventListener("click", openBoard);
    bar.querySelector("#cmp-bar-thumbs").addEventListener("click", function (e) {
      var del = e.target && e.target.closest ? e.target.closest("button[data-cmp-remove]") : null;
      if (del) {
        e.preventDefault();
        removePick(String(del.getAttribute("data-cmp-remove") || ""));
      }
    });
    return bar;
  }

  function renderBar() {
    ensureBar();
    if (picked.length === 0) {
      bar.hidden = true;
      return;
    }
    bar.hidden = false;
    var count = bar.querySelector("#cmp-bar-count");
    count.innerHTML = "已选 <b>" + picked.length + "</b> / " + MAX_FRAMES + " 帧";
    var thumbs = bar.querySelector("#cmp-bar-thumbs");
    thumbs.replaceChildren();
    for (var i = 0; i < picked.length; i++) {
      var cell = document.createElement("span");
      cell.className = "cmp-bar-thumb";
      var img = document.createElement("img");
      img.src = picked[i].thumb || picked[i].key || "";
      img.alt = picked[i].file || "第 " + (i + 1) + " 帧";
      img.loading = "lazy";
      cell.appendChild(img);
      var del = document.createElement("button");
      del.type = "button";
      del.setAttribute("data-cmp-remove", picked[i].shot);
      del.setAttribute("aria-label", "移出第 " + (i + 1) + " 帧");
      del.title = "移出对比板";
      cell.appendChild(del);
      thumbs.appendChild(cell);
    }
    var openBtn = bar.querySelector("#cmp-bar-open");
    openBtn.disabled = picked.length < 2;
    openBtn.textContent = "并排对比";
  }

  /* ------------------------------------------------------------------ */
  /* 对比板                                                              */
  /* ------------------------------------------------------------------ */

  function ensureOverlay() {
    if (overlay) {
      return overlay;
    }
    overlay = document.createElement("div");
    overlay.className = "cmp-overlay";
    overlay.id = "cmp-overlay";
    overlay.hidden = true;
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-modal", "true");
    overlay.setAttribute("aria-label", "构图对比板");
    overlay.innerHTML =
      '<div class="cmp-scrim" id="cmp-scrim"></div>' +
      '<div class="cmp-panel">' +
      '  <header class="cmp-head">' +
      '    <div class="cmp-title">构图对比 <span id="cmp-count"></span></div>' +
      '    <div class="cmp-controls">' +
      '      <div class="cmp-seg" role="group" aria-label="并排对齐方式">' +
      '        <button type="button" data-cmp-align="height" class="is-on" aria-pressed="true">统一高度</button>' +
      '        <button type="button" data-cmp-align="natural" aria-pressed="false">原始比例</button>' +
      "      </div>" +
      '      <div class="cmp-seg cmp-seg-matte" role="group" aria-label="卡纸底色（拼图底色，所见即所导）">' +
      '        <button type="button" data-cmp-border="light" class="is-on" aria-pressed="true" title="白卡纸：预览与导出都是白底">白边</button>' +
      '        <button type="button" data-cmp-border="dark" aria-pressed="false" title="黑卡纸：预览与导出都是黑底">黑边</button>' +
      "      </div>" +
      '      <button type="button" class="cmp-btn cmp-btn-primary" id="cmp-export">导出拼图 PNG</button>' +
      '      <button type="button" class="cmp-close" id="cmp-close" aria-label="关闭对比板（Esc）" title="关闭 (Esc)">&times;</button>' +
      "    </div>" +
      "  </header>" +
      '  <div class="cmp-grid" id="cmp-grid" data-align="height" data-border="light"></div>' +
      "</div>";
    document.body.appendChild(overlay);

    gridEl = overlay.querySelector("#cmp-grid");
    overlay.querySelector("#cmp-scrim").addEventListener("click", closeBoard);
    overlay.querySelector("#cmp-close").addEventListener("click", closeBoard);
    overlay.querySelector("#cmp-export").addEventListener("click", function () {
      exportPng().catch(function (err) {
        toast("导出失败：" + (err && err.message ? err.message : "未知错误"));
      });
    });
    overlay.querySelector(".cmp-controls").addEventListener("click", function (e) {
      var alignBtn = e.target && e.target.closest ? e.target.closest("button[data-cmp-align]") : null;
      if (alignBtn) {
        setAlign(alignBtn.getAttribute("data-cmp-align"));
        return;
      }
      var borderBtn = e.target && e.target.closest ? e.target.closest("button[data-cmp-border]") : null;
      if (borderBtn) {
        setBorder(borderBtn.getAttribute("data-cmp-border"));
      }
    });
    return overlay;
  }

  function setAlign(mode) {
    alignMode = mode === "natural" ? "natural" : "height";
    if (!overlay) {
      return;
    }
    var btns = overlay.querySelectorAll("button[data-cmp-align]");
    for (var i = 0; i < btns.length; i++) {
      var on = btns[i].getAttribute("data-cmp-align") === alignMode;
      btns[i].classList.toggle("is-on", on);
      btns[i].setAttribute("aria-pressed", on ? "true" : "false");
    }
    gridEl.setAttribute("data-align", alignMode);
    layout();
  }

  /* 白边 / 黑边 = 卡纸色。板上立刻换纸（视觉可验证），导出沿用同一个值，
     所以这里除了按钮态还必须重排一次：卡纸厚度会占掉图的可视高度。 */
  function setBorder(mode) {
    borderMode = mode === "dark" ? "dark" : "light";
    if (!overlay) {
      return;
    }
    gridEl.setAttribute("data-border", borderMode);
    var btns = overlay.querySelectorAll("button[data-cmp-border]");
    for (var i = 0; i < btns.length; i++) {
      var on = btns[i].getAttribute("data-cmp-border") === borderMode;
      btns[i].classList.toggle("is-on", on);
      btns[i].setAttribute("aria-pressed", on ? "true" : "false");
    }
    layout();
  }

  function metaNode(frame) {
    var fig = document.createElement("figcaption");
    fig.className = "cmp-meta";

    var row = document.createElement("div");
    row.className = "cmp-meta-row";
    var tags = 0;
    if (frame.scale) {
      var s = document.createElement("span");
      s.className = "cmp-tag";
      s.textContent = frame.scale;
      row.appendChild(s);
      tags++;
    }
    var motion = frame.camera || frame.band;
    if (motion) {
      var m = document.createElement("span");
      m.className = "cmp-tag";
      m.textContent = motion;
      row.appendChild(m);
      tags++;
    }
    /* 主色 hex：字段有了才画（绝不从图片里凭空猜一个颜色冒充后端数据） */
    var hex = frame.hexKey || frame.hexDom;
    if (hex) {
      var hx = document.createElement("span");
      hx.className = "cmp-hex";
      var sw = document.createElement("i");
      sw.style.setProperty("--sw", /^#[0-9a-f]{6}$/i.test(hex) ? hex : "var(--fg-faint)");
      hx.appendChild(sw);
      var code = document.createElement("span");
      code.textContent = hex;
      hx.appendChild(code);
      row.appendChild(hx);
      tags++;
    }
    if (tags === 0) {
      row.textContent = frame.tc || "—";
    }
    fig.appendChild(row);

    var sub = document.createElement("span");
    var bits = [];
    if (frame.tc) {
      bits.push(frame.tc);
    }
    if (frame.file) {
      bits.push(frame.file);
    }
    if (bits.length) {
      sub.className = "cmp-file";
      sub.textContent = bits.join(" · ");
      sub.title = bits.join(" · ");
      fig.appendChild(sub);
    }
    return fig;
  }

  function renderBoard() {
    ensureOverlay();
    var count = overlay.querySelector("#cmp-count");
    count.textContent = picked.length + " 帧";
    gridEl.replaceChildren();
    gridEl.setAttribute("data-n", String(picked.length));
    gridEl.setAttribute("data-align", alignMode);
    gridEl.setAttribute("data-border", borderMode);

    for (var i = 0; i < picked.length; i++) {
      var frame = picked[i];
      var fig = document.createElement("figure");
      fig.className = "cmp-item";
      fig.setAttribute("data-shot", frame.shot);

      var link = document.createElement("a");
      link.className = "cmp-shot";
      link.href = frame.key || frame.thumb || "#";
      link.target = "_blank";
      link.rel = "noopener";
      link.title = "在新标签打开原始像素关键帧（1:1，不缩放）";

      var img = document.createElement("img");
      img.src = frame.key || frame.thumb || "";
      img.alt = (frame.file ? frame.file + " " : "") + (frame.tc || "") + " 构图对比";
      img.decoding = "async";
      link.appendChild(img);

      var order = document.createElement("span");
      order.className = "cmp-order-idx";
      order.textContent = String(i + 1);
      order.setAttribute("aria-hidden", "true");
      link.appendChild(order);

      var zoom = document.createElement("span");
      zoom.className = "cmp-zoom";
      zoom.textContent = "原图 1:1";
      link.appendChild(zoom);

      fig.appendChild(link);
      fig.appendChild(metaNode(frame));
      gridEl.appendChild(fig);
    }
    layout();
  }

  /* 列数：2 帧 1×2 / 3–4 帧 2×2 / 5–9 帧 3×3；
     ≤700px：2 帧竖排、3 帧以上 2 列（卡上写死的移动端口径，绝不横向溢出）。 */
  function gridCols(n, compact) {
    if (compact) {
      return n === 2 ? 1 : 2;
    }
    if (n <= 2) {
      return n === 2 ? 2 : 1;
    }
    return n <= 4 ? 2 : 3;
  }

  /* 列数 + 统一高度：都在这里算，CSS 只管画。 */
  function layout() {
    if (!overlay || overlay.hidden || !gridEl) {
      return;
    }
    var n = picked.length;
    if (!n) {
      return;
    }
    var vw = window.innerWidth || document.documentElement.clientWidth || 375;
    var compact = vw <= 700;
    var cols = gridCols(n, compact);
    var rows = Math.ceil(n / cols);
    var mat = compact ? MAT_COMPACT : MAT_NORMAL;
    var rim = mat + 1; /* 卡纸 + 1px 发丝线，两侧 */
    gridEl.style.setProperty("--cmp-cols", String(cols));
    gridEl.style.setProperty("--cmp-mat", mat + "px");

    if (alignMode !== "height") {
      gridEl.style.removeProperty("--cmp-h");
      return;
    }
    var gridW = gridEl.clientWidth;
    if (!(gridW > 0)) {
      gridW = vw - 40;
    }
    var gap = 12;
    var cellW = (gridW - gap * (cols - 1)) / cols;
    var innerW = Math.max(48, cellW - 2 * rim);

    var maxAspect = 16 / 9;
    var imgs = gridEl.querySelectorAll("img");
    for (var i = 0; i < imgs.length; i++) {
      var im = imgs[i];
      if (im.naturalWidth > 0 && im.naturalHeight > 0) {
        var a = im.naturalWidth / im.naturalHeight;
        if (a > maxAspect) {
          maxAspect = a;
        }
      }
    }
    var headH = overlay.querySelector(".cmp-head") ? overlay.querySelector(".cmp-head").offsetHeight : 52;
    var availH = (window.innerHeight || 720) - headH - 18 - 34;
    /* 等比 contain：图高 H 既要被宽度卡住，也要被每行可用高度卡住 */
    var byWidth = innerW / maxAspect;
    var byHeight = availH / rows - 2 * rim - 56; /* 56px 留给图下标注（8 间隔 + 两行字）+ 行间距 */
    var imgH = Math.min(byWidth, byHeight);
    imgH = Math.max(64, Math.floor(imgH));
    gridEl.style.setProperty("--cmp-h", imgH + 2 * rim + "px");
  }

  function openBoard() {
    if (picked.length < 2) {
      toast("至少选 2 帧才能并排对比");
      return;
    }
    ensureOverlay();
    lastTrigger = bar && !bar.hidden ? bar.querySelector("#cmp-bar-open") : null;
    prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    overlay.hidden = false;
    if (bar) {
      bar.hidden = true;
    }
    renderBoard();
    var closeBtn = overlay.querySelector("#cmp-close");
    if (closeBtn) {
      try {
        closeBtn.focus({ preventScroll: true });
      } catch (_) {
        closeBtn.focus();
      }
    }
  }

  function closeBoard() {
    if (!overlay || overlay.hidden) {
      return;
    }
    overlay.hidden = true;
    document.body.style.overflow = prevOverflow;
    renderBar();
    if (lastTrigger && typeof lastTrigger.focus === "function" && document.contains(lastTrigger)) {
      try {
        lastTrigger.focus({ preventScroll: true });
      } catch (_) {
        lastTrigger.focus();
      }
    }
    lastTrigger = null;
    syncLightboxEntry();
  }

  /* ------------------------------------------------------------------ */
  /* 导出拼图 PNG（canvas 合成 · 板子上看到什么就导什么）                */
  /* ------------------------------------------------------------------ */

  /* 导出用的固定值：与板上同一套「卡纸 + contain + 图下标注」算法 */
  var EXP = {
    pad: 44,
    gap: 26,
    rowGap: 30,
    cap: 90,
    maxW: 4096
  };

  function loadImg(img) {
    if (img.complete && img.naturalWidth > 0) {
      return Promise.resolve(img);
    }
    return new Promise(function (resolve) {
      var done = function () {
        resolve(img.naturalWidth > 0 ? img : null);
      };
      img.addEventListener("load", done, { once: true });
      img.addEventListener("error", done, { once: true });
    });
  }

  function fitText(ctx, text, maxW) {
    if (ctx.measureText(text).width <= maxW) {
      return text;
    }
    var t = text;
    while (t.length > 1 && ctx.measureText(t + "…").width > maxW) {
      t = t.slice(0, -1);
    }
    return t + "…";
  }

  function exportPng() {
    if (!gridEl || !picked.length) {
      return Promise.reject(new Error("对比板里没有帧"));
    }
    var items = Array.prototype.slice.call(gridEl.querySelectorAll(".cmp-item"));
    var jobs = items.map(function (node, i) {
      return loadImg(node.querySelector("img")).then(function (img) {
        return { img: img, meta: picked[i] || {} };
      });
    });
    return Promise.all(jobs).then(function (loaded) {
      var frames = loaded.filter(function (f) {
        return f.img && f.img.naturalWidth > 0 && f.img.naturalHeight > 0;
      });
      if (!frames.length) {
        throw new Error("关键帧没加载出来");
      }

      var light = borderMode === "light";
      /* 这两个是「用户选的拼图底色」，不是主题色：白卡纸 / 黑卡纸 */
      var BG = light ? "#ffffff" : "#0b0c0e";
      var INK = light ? "#1f2328" : "#f1f3f5";
      var DIM = light ? "#5b6470" : "#9ca3af";
      var HAIR = light ? "rgba(31,35,40,.16)" : "rgba(241,243,245,.18)";

      var cols = gridCols(frames.length, false);
      var rows = Math.ceil(frames.length / cols);
      var cellW = cols === 1 ? 1600 : cols === 2 ? 1040 : 780;
      var maxAspect = 1;
      for (var k = 0; k < frames.length; k++) {
        var a = frames[k].img.naturalWidth / frames[k].img.naturalHeight;
        if (a > maxAspect) {
          maxAspect = a;
        }
      }
      var innerW = cellW - 2 * EXPORT_MAT;
      var imgH = Math.max(120, Math.round(innerW / maxAspect));
      var cellH = imgH + 2 * EXPORT_MAT;

      var width = function (cw) {
        return EXP.pad * 2 + cols * cw + EXP.gap * (cols - 1);
      };
      var height = function (ch) {
        return EXP.pad * 2 + rows * (ch + EXP.cap) + EXP.rowGap * (rows - 1);
      };
      /* 画布上限兜底：超过 4096 就整体等比缩，绝不截断 */
      if (width(cellW) > EXP.maxW) {
        var k2 = (EXP.maxW - EXP.pad * 2 - EXP.gap * (cols - 1)) / (cols * cellW);
        cellW = Math.floor(cellW * k2);
        imgH = Math.floor(imgH * k2);
        cellH = imgH + 2 * EXPORT_MAT;
      }

      var canvas = document.createElement("canvas");
      canvas.width = width(cellW);
      canvas.height = height(cellH);
      var ctx = canvas.getContext("2d");
      ctx.fillStyle = BG;
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.textBaseline = "top";

      for (var j = 0; j < frames.length; j++) {
        var f = frames[j];
        var cx = EXP.pad + (j % cols) * (cellW + EXP.gap);
        var cy = EXP.pad + Math.floor(j / cols) * (cellH + EXP.cap + EXP.rowGap);

        /* 卡纸：整张画布已铺 BG，这里画出发丝线把每格卡纸勾出来 */
        ctx.strokeStyle = HAIR;
        ctx.lineWidth = 1;
        ctx.strokeRect(cx + 0.5, cy + 0.5, cellW - 1, cellH - 1);

        /* 图像 contain 进卡纸内框（不拉伸填充） */
        var iw = f.img.naturalWidth;
        var ih = f.img.naturalHeight;
        var s = Math.min(innerW / iw, imgH / ih);
        var dw = Math.round(iw * s);
        var dh = Math.round(ih * s);
        var dx = cx + EXPORT_MAT + Math.round((innerW - dw) / 2);
        var dy = cy + EXPORT_MAT + Math.round((imgH - dh) / 2);
        ctx.drawImage(f.img, dx, dy, dw, dh);

        /* 图下标注：景别 · 运镜 / 时间码 · 主色 hex（有就画） */
        var line1 = [f.meta.scale, f.meta.camera || f.meta.band].filter(Boolean).join("  ·  ");
        var hex = f.meta.hexKey || f.meta.hexDom || "";
        var line2 = [f.meta.tc, hex].filter(Boolean).join("  ·  ");
        var textW = cellW - 4;
        ctx.fillStyle = INK;
        ctx.font = "600 22px -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Noto Sans CJK SC', sans-serif";
        if (line1) {
          ctx.fillText(fitText(ctx, line1, textW), cx + 2, cy + cellH + 16);
        }
        ctx.fillStyle = DIM;
        ctx.font = "400 17px ui-monospace, 'SF Mono', Menlo, Consolas, monospace";
        if (line2) {
          ctx.fillText(fitText(ctx, line2, textW), cx + 2, cy + cellH + (line1 ? 46 : 16));
        }
      }

      return new Promise(function (resolve, reject) {
        canvas.toBlob(function (blob) {
          if (!blob) {
            reject(new Error("canvas 编码失败"));
            return;
          }
          var stamp = new Date();
          var pad2 = function (v) {
            return (v < 10 ? "0" : "") + v;
          };
          var name = "upin-compare-" + frames.length + "f-" +
            stamp.getFullYear() + pad2(stamp.getMonth() + 1) + pad2(stamp.getDate()) + "-" +
            pad2(stamp.getHours()) + pad2(stamp.getMinutes()) + pad2(stamp.getSeconds()) + ".png";
          var url = URL.createObjectURL(blob);
          var a = document.createElement("a");
          a.href = url;
          a.download = name;
          a.rel = "noopener";
          document.body.appendChild(a);
          a.click();
          a.remove();
          setTimeout(function () {
            URL.revokeObjectURL(url);
          }, 20000);
          toast("已导出 " + name + " · " + Math.round(blob.size / 1024) + " KB");
          resolve(blob);
        }, "image/png");
      });
    });
  }

  /* ------------------------------------------------------------------ */
  /* 光箱（达芬奇口径）：边切镜边攒帧，C 收录 / Enter 开板               */
  /* ------------------------------------------------------------------ */

  var lightbox = document.getElementById("davinci-lightbox");
  var lbAddBtn = null;
  var lbOpenBtn = null;

  function currentLightboxShot() {
    var fav = document.getElementById("dv-fav-btn");
    var shot = fav ? fav.getAttribute("data-shot-fav") : "";
    return shot ? String(shot) : "";
  }

  /* 光箱顶栏只暴露「当前是哪一镜」（data-shot-fav），这里用它当锚找卡片快照；
     卡片万一不在墙上（无限滚动换过 DOM），退回用光箱自己的字段兜底。 */
  function snapshotFromLightbox(shot) {
    var card = cardFor(shot);
    if (card) {
      return snapshot(card);
    }
    var raw = document.getElementById("dv-raw-btn");
    var tc = document.getElementById("dv-tc");
    var file = document.getElementById("dv-filename");
    return {
      shot: shot,
      key: raw && raw.getAttribute("href") ? raw.getAttribute("href") : "",
      thumb: "",
      scale: "",
      band: "",
      camera: "",
      tc: tc ? tc.textContent.trim() : "",
      file: file ? file.textContent.trim() : "",
      hexKey: "",
      hexDom: ""
    };
  }

  function syncLightboxEntry() {
    if (!lightbox) {
      return;
    }
    var shot = currentLightboxShot();
    var at = shot ? indexOfShot(shot) : -1;
    if (lbAddBtn) {
      var on = at >= 0;
      lbAddBtn.classList.toggle("is-on", on);
      lbAddBtn.setAttribute("aria-pressed", on ? "true" : "false");
      lbAddBtn.title = on
        ? "把当前镜移出对比板（快捷键 C）"
        : "把当前镜加入对比板（快捷键 C）";
      var txt = lbAddBtn.querySelector(".dv-cmp-text");
      if (txt) {
        txt.textContent = on ? "移出对比 " + (at + 1) : "加入对比";
      }
    }
    if (lbOpenBtn) {
      lbOpenBtn.hidden = picked.length < 2;
      lbOpenBtn.disabled = picked.length < 2;
      var num = lbOpenBtn.querySelector(".dv-cmp-n");
      if (num) {
        num.textContent = String(picked.length);
      }
      lbOpenBtn.title = "并排对比已选 " + picked.length + " 帧（快捷键 Enter）";
    }
  }

  function mountLightboxEntry() {
    if (!lightbox) {
      return;
    }
    var controls = lightbox.querySelector(".dv-top-controls");
    if (!controls || document.getElementById("dv-cmp-add")) {
      return;
    }
    lbAddBtn = document.createElement("button");
    lbAddBtn.type = "button";
    lbAddBtn.className = "dv-action-btn dv-cmp-add";
    lbAddBtn.id = "dv-cmp-add";
    lbAddBtn.setAttribute("aria-pressed", "false");
    lbAddBtn.setAttribute("aria-label", "把当前镜加入对比板");
    lbAddBtn.innerHTML =
      '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
      '<rect x="3" y="3" width="18" height="18" rx="2"></rect><path d="M12 3v18"></path></svg>' +
      '<span class="dv-cmp-text">加入对比</span>';

    lbOpenBtn = document.createElement("button");
    lbOpenBtn.type = "button";
    lbOpenBtn.className = "dv-action-btn dv-cmp-open";
    lbOpenBtn.id = "dv-cmp-open";
    lbOpenBtn.hidden = true;
    lbOpenBtn.innerHTML =
      '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
      '<rect x="3" y="3" width="7" height="7" rx="1"></rect><rect x="14" y="3" width="7" height="7" rx="1"></rect>' +
      '<rect x="3" y="14" width="7" height="7" rx="1"></rect><rect x="14" y="14" width="7" height="7" rx="1"></rect></svg>' +
      '<span>并排对比</span> <span class="dv-cmp-n">0</span>';

    var anchor = controls.querySelector("#dv-raw-btn") || controls.querySelector("#dv-fullscreen-btn");
    if (anchor) {
      controls.insertBefore(lbOpenBtn, anchor);
      controls.insertBefore(lbAddBtn, lbOpenBtn);
    } else {
      controls.appendChild(lbAddBtn);
      controls.appendChild(lbOpenBtn);
    }

    lbAddBtn.addEventListener("click", function () {
      var shot = currentLightboxShot();
      if (!shot) {
        return;
      }
      toggleShot(shot);
      toast(indexOfShot(shot) >= 0 ? "已加入对比板" : "已移出对比板");
    });
    lbOpenBtn.addEventListener("click", openBoard);

    /* 光箱切镜只改 data-shot-fav：盯它就能保持按钮态同步 */
    var fav = document.getElementById("dv-fav-btn");
    if (fav) {
      new MutationObserver(syncLightboxEntry).observe(fav, {
        attributes: true,
        attributeFilter: ["data-shot-fav"]
      });
    }
    syncLightboxEntry();
  }

  /* ------------------------------------------------------------------ */
  /* 事件绑定                                                            */
  /* ------------------------------------------------------------------ */

  /* 捕获阶段拦下按钮点击：卡片其它点击要开光箱，这里必须抢在它前面 */
  document.addEventListener(
    "click",
    function (e) {
      var target = e.target;
      if (!target || !target.closest) {
        return;
      }
      var btn = target.closest("[data-cmp-toggle]");
      if (!btn) {
        return;
      }
      var card = btn.closest("article.frame");
      if (!card) {
        return;
      }
      e.preventDefault();
      e.stopPropagation();
      togglePick(card);
    },
    true
  );

  document.addEventListener(
    "keydown",
    function (e) {
      if (!overlay || overlay.hidden) {
        /* 光箱里：C 收录当前镜 / Enter 开板（达芬奇口径的攒帧流程） */
        var lbOpen = lightbox && !lightbox.hidden;
        if (lbOpen) {
          if (e.key === "c" || e.key === "C") {
            var shot = currentLightboxShot();
            if (shot) {
              e.preventDefault();
              e.stopPropagation();
              var before = indexOfShot(shot) >= 0;
              toggleShot(shot);
              toast(before ? "已移出对比板" : "已加入对比板 · 已选 " + picked.length + " / " + MAX_FRAMES);
            }
            return;
          }
          if (e.key === "Enter" && picked.length >= 2) {
            e.preventDefault();
            e.stopPropagation();
            openBoard();
          }
        }
        return;
      }
      if (e.key === "Escape" || e.key === "Esc") {
        e.preventDefault();
        e.stopPropagation();
        closeBoard();
      }
    },
    true
  );

  window.addEventListener("resize", function () {
    if (resizeTimer) {
      clearTimeout(resizeTimer);
    }
    resizeTimer = setTimeout(layout, 120);
  });

  /* 无限滚动 / 筛选会整段换掉 #cards-slot 的 HTML：重挂选中态徽标 */
  var pendingSync = false;
  var observer = new MutationObserver(function () {
    if (pendingSync) {
      return;
    }
    pendingSync = true;
    window.requestAnimationFrame(function () {
      pendingSync = false;
      paintAll();
    });
  });
  var watch = cardsSlot || wall;
  if (watch) {
    observer.observe(watch, { childList: true, subtree: true });
  }

  mountLightboxEntry();

  /* 供验收脚本读取的最小只读句柄（不做业务用） */
  window.__upinCmp = {
    picked: function () {
      return picked.map(function (p) {
        return p.shot;
      });
    },
    open: openBoard,
    close: closeBoard,
    max: MAX_FRAMES,
    matte: function () {
      return borderMode;
    },
    setBorder: setBorder,
    clear: clearPicks
  };
})();
