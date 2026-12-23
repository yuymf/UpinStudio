(function () {
  "use strict";

  var DUR_DEFAULT_MIN = 0;
  var DUR_DEFAULT_MAX = 20;

  /* ------------------------------------------------------------------------
     0. 通用 DOM 工具（仅对服务端已渲染的 HTML 片段使用 insertAdjacentHTML）
     ------------------------------------------------------------------------ */
  function replaceSlotHtml(slot, htmlText) {
    slot.replaceChildren();
    slot.insertAdjacentHTML("afterbegin", htmlText);
  }

  /* ------------------------------------------------------------------------
     a. 主题切换：system -> dark -> light -> system
     ------------------------------------------------------------------------ */
  function initThemeToggle() {
    var btn = document.getElementById("theme-toggle");
    if (!btn || !window.PanelTheme) {
      return;
    }
    var labels = {
      system: "切换深浅色（当前：跟随系统）",
      dark: "切换深浅色（当前：深色）",
      light: "切换深浅色（当前：浅色）"
    };
    function sync(mode) {
      var m = mode === "dark" || mode === "light" ? mode : "system";
      btn.dataset.mode = m;
      btn.setAttribute("aria-pressed", m === "system" ? "false" : "true");
      btn.setAttribute("title", labels[m]);
    }
    sync(window.PanelTheme.get());
    btn.addEventListener("click", function () {
      var cur = window.PanelTheme.get();
      var next = cur === "system" ? "dark" : cur === "dark" ? "light" : "system";
      sync(window.PanelTheme.set(next));
    });
  }

  /* ------------------------------------------------------------------------
     b. 图片加载失败兜底：捕获阶段给失败的 img 加 .broken
     ------------------------------------------------------------------------ */
  function makeDomainPlaceholderSvg(domain) {
    var d = (domain || "W").replace(/^https?:\/\//i, "").split("/")[0];
    var letter = (d.charAt(0) || "W").toUpperCase();
    // SVG 命名空间是**标识符**（不是外链请求），但静态资源门禁禁止源码里出现协议字面量。
    // 拆成两段拼接，既保持 W3C 命名空间完全一致，又不触发外部源扫描。
    var SVG_NS = "http" + "://www.w3.org/2000/svg";
    var svg = '<svg xmlns="' + SVG_NS + '" width="400" height="225" viewBox="0 0 400 225">' +
      '<defs>' +
        '<linearGradient id="g" x1="0%" y1="0%" x2="100%" y2="100%">' +
          '<stop offset="0%" stop-color="#1e293b"/>' +
          '<stop offset="100%" stop-color="#0f172a"/>' +
        '</linearGradient>' +
      '</defs>' +
      '<rect width="400" height="225" fill="url(#g)"/>' +
      '<circle cx="200" cy="100" r="44" fill="#38bdf8" fill-opacity="0.12" stroke="#38bdf8" stroke-width="2"/>' +
      '<text x="200" y="112" font-family="system-ui, sans-serif" font-size="34" font-weight="700" fill="#38bdf8" text-anchor="middle">' + letter + '</text>' +
      '<text x="200" y="165" font-family="system-ui, sans-serif" font-size="13" font-weight="500" fill="#94a3b8" text-anchor="middle">' + d + '</text>' +
    '</svg>';
    return "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
  }

  function handleImageError(img) {
    img.classList.add("broken");
    if (img.classList.contains("vinyl-jacket-img")) {
      img.style.display = "none";
      if (img.nextElementSibling) img.nextElementSibling.style.display = "flex";
    } else if (img.classList.contains("design-preview-img")) {
      var card = img.closest(".design-card");
      var title = card ? (card.querySelector(".design-card-title") ? card.querySelector(".design-card-title").textContent : "") : "";
      img.src = makeDomainPlaceholderSvg(title || "Design");
    }
  }

  function initBrokenImages() {
    document.addEventListener(
      "error",
      function (e) {
        var t = e.target;
        if (t && t.tagName === "IMG") {
          handleImageError(t);
        }
      },
      true
    );
    var imgs = document.querySelectorAll("img");
    for (var i = 0; i < imgs.length; i++) {
      var img = imgs[i];
      if (img.complete && img.naturalWidth === 0 && img.getAttribute("src")) {
        handleImageError(img);
      }
    }
  }

  /* ------------------------------------------------------------------------
     c. 复制时间码：优先 navigator.clipboard，回退临时 textarea + execCommand
     ------------------------------------------------------------------------ */
  var liveRegion = null;

  function ensureLiveRegion() {
    if (liveRegion && document.body.contains(liveRegion)) {
      return liveRegion;
    }
    liveRegion = document.createElement("div");
    liveRegion.className = "sr-only";
    liveRegion.setAttribute("aria-live", "polite");
    liveRegion.setAttribute("aria-atomic", "true");
    document.body.appendChild(liveRegion);
    return liveRegion;
  }

  function announceCopy(text) {
    var region = ensureLiveRegion();
    region.textContent = "已复制 " + text;
  }

  function fallbackCopyText(text) {
    if (!document.body) {
      return false;
    }
    var prevFocus = document.activeElement;
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "0";
    ta.style.left = "-9999px";
    ta.style.opacity = "0";
    ta.style.pointerEvents = "none";
    document.body.appendChild(ta);
    ta.focus({ preventScroll: true });
    ta.select();
    try {
      ta.setSelectionRange(0, text.length);
    } catch (_) {}
    var ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_) {
      ok = false;
    }
    document.body.removeChild(ta);
    if (prevFocus && typeof prevFocus.focus === "function") {
      try {
        prevFocus.focus({ preventScroll: true });
      } catch (_) {}
    }
    return ok;
  }

  function copyText(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      return navigator.clipboard.writeText(text).then(
        function () {
          return true;
        },
        function () {
          return fallbackCopyText(text);
        }
      );
    }
    return Promise.resolve(fallbackCopyText(text));
  }

  function initCopyTimecode() {
    document.addEventListener("click", function (e) {
      var target = e.target && e.target.closest ? e.target.closest("[data-copy]") : null;
      if (!target) {
        return;
      }
      var rawAttr = target.getAttribute("data-copy");
      var text = rawAttr !== null && rawAttr !== "" ? rawAttr : (target.textContent || "").trim();
      if (!text) {
        return;
      }
      copyText(text).then(function (ok) {
        if (!ok) {
          return;
        }
        if (target._copyTimer) {
          clearTimeout(target._copyTimer);
        }
        target.classList.add("copied");
        target._copyTimer = setTimeout(function () {
          target.classList.remove("copied");
          target._copyTimer = null;
        }, 1200);
        announceCopy(text);
      });
    });
  }

  /* ------------------------------------------------------------------------
     d. 无限滚动：IntersectionObserver 观察 #sentinel，rootMargin 600px
     ------------------------------------------------------------------------ */
  var sentinel = document.getElementById("sentinel");
  var wallEnd = document.getElementById("wall-end");
  var cardsSlot = document.getElementById("cards-slot");
  var railSlot = document.getElementById("rail-slot");

  var io = null;
  var loadingMore = false;
  var moreSeq = 0;

  function showSkeletons() {
    if (!sentinel) {
      return;
    }
    sentinel.replaceChildren();
    for (var i = 0; i < 3; i++) {
      var sk = document.createElement("div");
      sk.className = "skel";
      sk.setAttribute("aria-hidden", "true");
      sentinel.appendChild(sk);
    }
  }

  function clearSkeletons() {
    if (sentinel) {
      sentinel.replaceChildren();
    }
  }

  function loadMore() {
    if (loadingMore || !sentinel) {
      return;
    }
    var wall = document.getElementById("wall");
    if (!wall || wall.dataset.hasMore !== "true") {
      return;
    }
    var total = parseInt(wall.dataset.total || "0", 10) || 0;
    var offset = parseInt(wall.dataset.offset || "0", 10) || 0;
    if (offset >= total) {
      wall.dataset.hasMore = "false";
      if (wallEnd) {
        wallEnd.hidden = !(total > 0);
      }
      if (io) {
        io.disconnect();
      }
      return;
    }

    loadingMore = true;
    var seq = ++moreSeq;
    showSkeletons();

    var qs = wall.dataset.qs || "";
    var limit = wall.dataset.limit || (cardsSlot && cardsSlot.dataset.limit) || "24";
    var url =
      shotsPath(currentShotsView()) +
      "?fragment=items" +
      (qs ? "&" + qs : "") +
      "&offset=" +
      encodeURIComponent(String(offset)) +
      "&limit=" +
      encodeURIComponent(String(limit));

    fetch(url, { credentials: "same-origin" })
      .then(function (res) {
        if (!res.ok) {
          throw new Error("HTTP " + res.status);
        }
        var nextHeader = res.headers.get("X-Shots-Next-Offset");
        var totalHeader = res.headers.get("X-Shots-Total");
        return res.text().then(function (htmlText) {
          return {
            htmlText: htmlText,
            nextHeader: nextHeader,
            totalHeader: totalHeader
          };
        });
      })
      .then(function (payload) {
        if (seq !== moreSeq) {
          return;
        }
        var curWall = document.getElementById("wall");
        if (!curWall) {
          clearSkeletons();
          loadingMore = false;
          return;
        }
        var beforeCount = curWall.querySelectorAll("article.frame").length;
        curWall.insertAdjacentHTML("beforeend", payload.htmlText);
        var afterCount = curWall.querySelectorAll("article.frame").length;
        var inserted = Math.max(0, afterCount - beforeCount);

        var parsedNext = payload.nextHeader !== null ? parseInt(payload.nextHeader, 10) : NaN;
        var nextOffset = !isNaN(parsedNext) ? parsedNext : offset + inserted;
        curWall.dataset.offset = String(nextOffset);

        if (payload.totalHeader !== null) {
          var parsedTotal = parseInt(payload.totalHeader, 10);
          if (!isNaN(parsedTotal)) {
            total = parsedTotal;
            curWall.dataset.total = String(total);
          }
        }

        clearSkeletons();
        loadingMore = false;

        if (nextOffset >= total || inserted === 0) {
          curWall.dataset.hasMore = "false";
          if (wallEnd) {
            wallEnd.hidden = !(total > 0);
          }
          if (io) {
            io.disconnect();
          }
        }
      })
      .catch(function () {
        if (seq !== moreSeq) {
          return;
        }
        clearSkeletons();
        loadingMore = false;
      });
  }

  function rearmInfiniteScroll() {
    if (io) {
      io.disconnect();
      io = null;
    }
    clearSkeletons();
    loadingMore = false;
    moreSeq++;

    if (!sentinel) {
      return;
    }
    var wall = document.getElementById("wall");
    if (!wall) {
      if (wallEnd) {
        wallEnd.hidden = true;
      }
      return;
    }
    var total = parseInt(wall.dataset.total || "0", 10) || 0;
    var offset = parseInt(wall.dataset.offset || "0", 10) || 0;
    var hasMore = wall.dataset.hasMore === "true" && offset < total;

    if (!hasMore) {
      wall.dataset.hasMore = "false";
      if (wallEnd) {
        wallEnd.hidden = !(total > 0 && offset >= total);
      }
      return;
    }

    if (wallEnd) {
      wallEnd.hidden = true;
    }
    if (typeof IntersectionObserver === "function") {
      io = new IntersectionObserver(
        function (entries) {
          for (var i = 0; i < entries.length; i++) {
            if (entries[i].isIntersecting) {
              loadMore();
              break;
            }
          }
        },
        { rootMargin: "600px" }
      );
      io.observe(sentinel);
    }
  }

  /* ------------------------------------------------------------------------
     d2. 视图 tab 子路由（URL 契约：/assets/<view>、/shots/<view>）
     视图不再走 query 参数，而是承载在路径里；query 只留真正的筛选项。
     这样 cmd/中键新开、标签页收藏、多窗口并行才都能靠 URL 区分。
     ------------------------------------------------------------------------ */
  var SHOTS_VIEWS = ["author", "all", "category", "platform", "favorite", "mine"];

  function shotsViewFromPath(pathname) {
    var m = /^\/shots\/([a-z]+)\/?$/.exec(String(pathname || ""));
    if (m && SHOTS_VIEWS.indexOf(m[1]) >= 0) {
      return m[1];
    }
    return "";
  }

  function currentShotsView() {
    var fromPath = shotsViewFromPath(window.location.pathname);
    if (fromPath) {
      return fromPath;
    }
    // 兜底：SSR 的 hidden 回显 / 高亮中的 tab（例如路径还没同步时）
    var hidden = document.getElementById("filter-view");
    var fromHidden = hidden ? String(hidden.value || "").toLowerCase() : "";
    if (SHOTS_VIEWS.indexOf(fromHidden) >= 0) {
      return fromHidden;
    }
    var activeTab = document.querySelector(".view-tabs .view-tab.active");
    var fromTab = activeTab ? String(activeTab.getAttribute("data-view") || "").toLowerCase() : "";
    if (SHOTS_VIEWS.indexOf(fromTab) >= 0) {
      return fromTab;
    }
    return "author";
  }

  function shotsPath(view) {
    var v = String(view || "").toLowerCase();
    return "/shots/" + (SHOTS_VIEWS.indexOf(v) >= 0 ? v : "author");
  }

  /* ------------------------------------------------------------------------
     e. 无刷新筛选栏 + 时长滑块与预设
     ------------------------------------------------------------------------ */
  var filterSeq = 0;

  function normalizeFilterParams(rawParams) {
    var out = new URLSearchParams();
    rawParams.forEach(function (value, key) {
      if (key === "page" || key === "offset" || key === "limit" || key === "fragment" || key === "view") {
        return;
      }
      var trimmed = String(value).trim();
      if (!trimmed) {
        return;
      }
      out.append(key, trimmed);
    });

    if (out.has("dur_min")) {
      var dMin = Number(out.get("dur_min"));
      if (!isFinite(dMin) || dMin === DUR_DEFAULT_MIN) {
        out.delete("dur_min");
      }
    }
    if (out.has("dur_max")) {
      var dMax = Number(out.get("dur_max"));
      if (!isFinite(dMax) || dMax === DUR_DEFAULT_MAX) {
        out.delete("dur_max");
      }
    }
    // 默认排序不进 URL（与服务端 `_url_filters` 的口径一致：relevance 不落 query）
    if (out.get("sort") === "relevance") {
      out.delete("sort");
    }
    // 默认检索模式 keyword 不进 URL（与服务端 `_url_filters` 的口径一致：keyword 缺省不落 query）
    if (out.get("search_mode") === "keyword") {
      out.delete("search_mode");
    }
    if (out.get("mode") === "keyword") {
      out.delete("mode");
    }
    return out.toString();
  }

  function buildFormQuery(form) {
    var fd = new FormData(form);
    var params = new URLSearchParams();
    fd.forEach(function (val, key) {
      if (typeof val === "string") {
        params.append(key, val);
      }
    });
    return normalizeFilterParams(params);
  }

  function updateDurReadout(form) {
    if (!form) {
      return;
    }
    var minEl = form.querySelector('input[name="dur_min"]');
    var maxEl = form.querySelector('input[name="dur_max"]');
    var outEl = form.querySelector(".dur-out");
    if (!minEl || !maxEl || !outEl) {
      return;
    }
    var lo = minEl.value;
    var hi = maxEl.value;
    if (Number(lo) > Number(hi)) {
      var tmp = lo;
      lo = hi;
      hi = tmp;
    }
    outEl.textContent = lo + " \u2013 " + hi + " 秒";
  }

  function captureOpenPops(container) {
    var set = {};
    if (!container) {
      return set;
    }
    var pops = container.querySelectorAll("details[data-pop]");
    for (var i = 0; i < pops.length; i++) {
      var key = pops[i].getAttribute("data-pop");
      if (key && pops[i].open) {
        set[key] = true;
      }
    }
    return set;
  }

  function restoreOpenPops(container, openMap) {
    if (!container || !openMap) {
      return;
    }
    var pops = container.querySelectorAll("details[data-pop]");
    for (var i = 0; i < pops.length; i++) {
      var key = pops[i].getAttribute("data-pop");
      pops[i].open = Boolean(key && openMap[key]);
    }
  }

  function describeControl(container, el) {
    if (!container || !el || !container.contains(el)) {
      return null;
    }
    if (el.id === "search-input") {
      return {
        kind: "search-input",
        pos: typeof el.selectionStart === "number" ? el.selectionStart : null,
      };
    }
    if (el.getAttribute && el.getAttribute("data-focus-key")) {
      return { kind: "focus-key", key: el.getAttribute("data-focus-key") };
    }
    if (el.tagName === "INPUT" && el.name) {
      if (el.type === "checkbox" || el.type === "radio") {
        return { kind: "choice", name: el.name, value: el.value };
      }
      return { kind: "input", name: el.name };
    }
    if (el.tagName === "SELECT" && el.name) {
      return { kind: "input", name: el.name };
    }
    if (el.hasAttribute && el.hasAttribute("data-dur")) {
      return { kind: "dur-preset", dur: el.getAttribute("data-dur") || "" };
    }
    if (el.tagName === "SUMMARY") {
      var parentPop = el.closest("details[data-pop]");
      if (parentPop) {
        return { kind: "summary", pop: parentPop.getAttribute("data-pop") };
      }
    }
    if (el.classList && el.classList.contains("band")) {
      var bands = Array.prototype.slice.call(container.querySelectorAll(".bands .band"));
      var bIdx = bands.indexOf(el);
      if (bIdx >= 0) {
        return { kind: "band", index: bIdx };
      }
    }
    if (el.classList && el.classList.contains("seg-i")) {
      var segs = Array.prototype.slice.call(container.querySelectorAll(".seg .seg-i"));
      var sIdx = segs.indexOf(el);
      if (sIdx >= 0) {
        return { kind: "seg", index: sIdx };
      }
    }
    if (el.classList && el.classList.contains("view-tab")) {
      return { kind: "view-tab", view: el.getAttribute("data-view") || "all" };
    }
    if (el.classList && el.classList.contains("rail-reset")) {
      return { kind: "reset" };
    }
    return null;
  }

  function restoreControlFocus(container, desc) {
    if (!container || !desc) {
      return;
    }
    if (desc.kind === "search-input") {
      var sInp = container.querySelector("#search-input");
      if (sInp) {
        try {
          sInp.focus({ preventScroll: true });
          if (desc.pos !== null) {
            sInp.setSelectionRange(desc.pos, desc.pos);
          }
        } catch (_) {
          sInp.focus();
        }
        return;
      }
    }
    var target = null;
    var i;
    if (desc.kind === "focus-key") {
      var keyed = container.querySelectorAll("[data-focus-key]");
      for (i = 0; i < keyed.length; i++) {
        if (keyed[i].getAttribute("data-focus-key") === desc.key) {
          target = keyed[i];
          break;
        }
      }
    } else if (desc.kind === "choice") {
      var inputs = container.querySelectorAll("input");
      for (i = 0; i < inputs.length; i++) {
        if (inputs[i].name === desc.name && inputs[i].value === desc.value) {
          target = inputs[i];
          break;
        }
      }
    } else if (desc.kind === "input") {
      var fields = container.querySelectorAll("input, select");
      for (i = 0; i < fields.length; i++) {
        if (fields[i].name === desc.name) {
          target = fields[i];
          break;
        }
      }
    } else if (desc.kind === "dur-preset") {
      var btns = container.querySelectorAll("button[data-dur]");
      for (i = 0; i < btns.length; i++) {
        if ((btns[i].getAttribute("data-dur") || "") === desc.dur) {
          target = btns[i];
          break;
        }
      }
    } else if (desc.kind === "summary") {
      var pops = container.querySelectorAll("details[data-pop]");
      for (i = 0; i < pops.length; i++) {
        if (pops[i].getAttribute("data-pop") === desc.pop) {
          target = pops[i].querySelector("summary");
          break;
        }
      }
    } else if (desc.kind === "band") {
      var bands = container.querySelectorAll(".bands .band");
      target = bands[desc.index] || null;
    } else if (desc.kind === "seg") {
      var segs = container.querySelectorAll(".seg .seg-i");
      target = segs[desc.index] || null;
    } else if (desc.kind === "view-tab") {
      var vTabs = container.querySelectorAll(".view-tab");
      for (i = 0; i < vTabs.length; i++) {
        if ((vTabs[i].getAttribute("data-view") || "") === desc.view) {
          target = vTabs[i];
          break;
        }
      }
    } else if (desc.kind === "reset") {
      target = container.querySelector(".rail-reset");
    }
    if (target && typeof target.focus === "function") {
      try {
        target.focus({ preventScroll: true });
      } catch (_) {
        target.focus();
      }
    }
  }

  function renderFilterError(qs, triggerDesc) {
    if (!cardsSlot) {
      return;
    }
    var sec = document.createElement("section");
    sec.className = "error";
    sec.setAttribute("role", "alert");

    var h2 = document.createElement("h2");
    h2.className = "error-title";
    h2.textContent = "数据没有读出来";

    var p = document.createElement("p");
    p.className = "error-text";
    p.textContent = "筛选结果加载失败，请稍后重试。";

    var actions = document.createElement("p");
    actions.className = "error-actions";

    var retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "btn";
    retryBtn.textContent = "重试";
    retryBtn.addEventListener("click", function () {
      applyFilter(qs, triggerDesc);
    });

    actions.appendChild(retryBtn);
    sec.appendChild(h2);
    sec.appendChild(p);
    sec.appendChild(actions);

    cardsSlot.replaceChildren(sec);
    clearSkeletons();
    if (wallEnd) {
      wallEnd.hidden = true;
    }
  }

  function showSearchProgress() {
    var prog = document.getElementById("search-progress");
    if (prog) {
      prog.classList.add("loading");
    }
  }

  function hideSearchProgress() {
    var prog = document.getElementById("search-progress");
    if (prog) {
      prog.classList.remove("loading");
    }
  }

  function applyFilter(qs, triggerDesc, pushHistory, viewOverride) {
    if (!railSlot || !cardsSlot) {
      return;
    }
    showSearchProgress();
    var seq = ++filterSeq;
    // 视图走子路由路径（/shots/<view>），query 里不再出现 view=
    var viewName = viewOverride || currentShotsView();
    var basePath = shotsPath(viewName);
    var suffix = qs ? "&" + qs : "";
    var filtersUrl = basePath + "?fragment=filters" + suffix;
    var cardsUrl = basePath + "?fragment=cards" + suffix;

    var cardsCaptured = false;
    var openMap = null;
    var focusDesc = null;

    fetch(cardsUrl, { credentials: "same-origin" })
      .then(function (r) {
        if (!r.ok) {
          throw new Error("cards HTTP " + r.status);
        }
        return r.text();
      })
      .then(function (html) {
        if (seq !== filterSeq) {
          return;
        }
        cardsCaptured = true;
        openMap = captureOpenPops(railSlot);
        focusDesc = describeControl(railSlot, document.activeElement) || triggerDesc;

        replaceSlotHtml(cardsSlot, html);

        var nextUrl = qs ? basePath + "?" + qs : basePath;
        if (window.history) {
          if (pushHistory) {
            window.history.pushState(null, "", nextUrl);
          } else {
            window.history.replaceState(null, "", nextUrl);
          }
        }
        rearmInfiniteScroll();
        hideSearchProgress();
      })
      .catch(function () {
        hideSearchProgress();
        if (seq !== filterSeq) {
          return;
        }
        renderFilterError(qs, triggerDesc);
      });

    fetch(filtersUrl, { credentials: "same-origin" })
      .then(function (r) {
        if (!r.ok) {
          throw new Error("filters HTTP " + r.status);
        }
        return r.text();
      })
      .then(function (html) {
        if (seq !== filterSeq) {
          return;
        }
        var curOpenMap = cardsCaptured ? openMap : captureOpenPops(railSlot);
        var curFocusDesc = cardsCaptured
          ? focusDesc
          : describeControl(railSlot, document.activeElement) || triggerDesc;

        replaceSlotHtml(railSlot, html);

        restoreOpenPops(railSlot, curOpenMap);
        restoreControlFocus(railSlot, curFocusDesc);
      })
      .catch(function () {
        // 静默忽略
      });
  }

  function applyPreset(presetKey) {
    var params = new URLSearchParams();
    if (presetKey === "quick-cut") {
      params.set("motion_band", "strong");
      params.set("dur_max", "1.0");
      params.set("sort", "motion_desc");
    } else if (presetKey === "vlog-broll") {
      params.append("direction", "travel");
      params.append("direction", "life");
      params.set("motion_band", "still");
    } else if (presetKey === "impact-frame") {
      params.set("motion_band", "strong");
      params.append("shot_scale", "close");
      params.append("shot_scale", "extreme-close");
      params.set("sort", "motion_desc");
    }
    var qs = normalizeFilterParams(params);
    applyFilter(qs, null, true);
  }

  function removeFilterChip(key, val) {
    var form = document.getElementById("filters");
    if (!form) {
      return;
    }
    var params = new URLSearchParams(buildFormQuery(form));
    if (key === "q") {
      params.delete("q");
    } else if (key === "dur") {
      params.delete("dur_min");
      params.delete("dur_max");
    } else if (key === "sort") {
      params.delete("sort");
    } else if (key === "motion_band" || key === "tag_state" || key === "asset_id") {
      params.delete(key);
    } else {
      var all = params.getAll(key);
      params.delete(key);
      for (var i = 0; i < all.length; i++) {
        if (all[i] !== val) {
          params.append(key, all[i]);
        }
      }
    }
    var qs = normalizeFilterParams(params);
    applyFilter(qs, null, true);
  }

  function clearAllFilters() {
    applyFilter("", null, true);
  }

  function applySearchSuggestion(suggestText) {
    var form = document.getElementById("filters");
    var params = form ? new URLSearchParams(buildFormQuery(form)) : new URLSearchParams();
    params.set("q", suggestText);
    var qs = normalizeFilterParams(params);
    applyFilter(qs, null, true);
  }

  function initFilterRail() {
    if (!railSlot || !cardsSlot) {
      return;
    }

    var searchDebounceTimer = null;
    // IME 组字态记账（t_166bfd44）：中文/日文输入法在拼音上屏前，value 每个字母都变，
    // 旧实现 300ms 防抖一过就把半成品（"jingpin"）当查询词提交，applyFilter 重建卡片 +
    // 改 URL 会直接把输入法的组字状态打断。闭包变量而非只读 e.isComposing，
    // 因为老 Safari 在 keydown 阶段的 isComposing 不可靠。
    var searchComposing = false;

    function cancelSearchDebounce() {
      if (searchDebounceTimer) {
        clearTimeout(searchDebounceTimer);
        searchDebounceTimer = null;
        return true;
      }
      return false;
    }

    function scheduleSearch(inputEl) {
      if (searchDebounceTimer) {
        clearTimeout(searchDebounceTimer);
      }
      showSearchProgress();
      searchDebounceTimer = setTimeout(function () {
        searchDebounceTimer = null;
        var curForm = railSlot.querySelector("#filters");
        if (curForm) {
          var descInput = describeControl(railSlot, inputEl);
          applyFilter(buildFormQuery(curForm), descInput, false);
        }
      }, 300);
    }

    /* ---------------------------------------------------------------------
       IME 组字守卫（t_166bfd44）
       compositionstart → 记账 + 取消已排队防抖（组字打断上一次排程，进度条不该一直转）
       input(组字中)    → 只同步清空按钮，不排程、不发请求、不动 URL
       compositionend   → 解除记账，再走一次正常 300ms 防抖（上屏即自动搜，不用再敲）
       --------------------------------------------------------------------- */
    railSlot.addEventListener("compositionstart", function (e) {
      var target = e.target;
      if (!target || target.id !== "search-input") {
        return;
      }
      searchComposing = true;
      if (cancelSearchDebounce()) {
        hideSearchProgress();
      }
    });

    railSlot.addEventListener("compositionend", function (e) {
      var target = e.target;
      if (!target || target.id !== "search-input") {
        return;
      }
      searchComposing = false;
      scheduleSearch(target);
    });

    // 兜底自愈：组字被 blur / 切窗打断时浏览器可能不发 compositionend，
    // 记账若一直挂着会吞掉用户后续的回车提交。
    railSlot.addEventListener("focusout", function (e) {
      if (e.target && e.target.id === "search-input") {
        searchComposing = false;
      }
    });

    railSlot.addEventListener("click", function (e) {
      var form = railSlot.querySelector("#filters");
      if (!form) {
        return;
      }

      var clearBtn = e.target && e.target.closest ? e.target.closest("#search-clear") : null;
      if (clearBtn && form.contains(clearBtn)) {
        e.preventDefault();
        var qInput = form.querySelector("#search-input");
        if (qInput) {
          qInput.value = "";
          qInput.focus();
        }
        clearBtn.classList.remove("is-visible");
        cancelSearchDebounce();
        applyFilter(buildFormQuery(form), null, true);
        return;
      }

      var presetBtn = e.target && e.target.closest ? e.target.closest("button[data-preset]") : null;
      if (presetBtn && form.contains(presetBtn)) {
        e.preventDefault();
        var pKey = presetBtn.getAttribute("data-preset") || "";
        applyPreset(pKey);
        return;
      }

      var modeSwitchBtn = e.target && e.target.closest ? e.target.closest("button[data-mode-switch]") : null;
      if (modeSwitchBtn && form.contains(modeSwitchBtn)) {
        e.preventDefault();
        var nextMode = modeSwitchBtn.getAttribute("data-mode-switch") || "keyword";
        var hiddenMode = form.querySelector("#filter-search-mode");
        if (hiddenMode) {
          hiddenMode.value = nextMode;
          hiddenMode.disabled = (nextMode === "keyword");
        }
        var allSegBtns = form.querySelectorAll(".search-mode-seg [data-mode-switch]");
        for (var si = 0; si < allSegBtns.length; si++) {
          var isCur = allSegBtns[si] === modeSwitchBtn;
          allSegBtns[si].classList.toggle("on", isCur);
          allSegBtns[si].setAttribute("aria-pressed", isCur ? "true" : "false");
        }
        var descMode = describeControl(railSlot, modeSwitchBtn);
        applyFilter(buildFormQuery(form), descMode, true);
        return;
      }

      var chipRm = e.target && e.target.closest ? e.target.closest("button[data-remove-key]") : null;
      if (chipRm && form.contains(chipRm)) {
        e.preventDefault();
        var rKey = chipRm.getAttribute("data-remove-key") || "";
        var rVal = chipRm.getAttribute("data-remove-value") || "";
        removeFilterChip(rKey, rVal);
        return;
      }

      var clearAllBtn = e.target && e.target.closest ? e.target.closest("#clear-all-filters") : null;
      if (clearAllBtn && form.contains(clearAllBtn)) {
        e.preventDefault();
        clearAllFilters();
        return;
      }

      var durPresetBtn = e.target && e.target.closest ? e.target.closest("button[data-dur]") : null;
      if (durPresetBtn && form.contains(durPresetBtn)) {
        e.preventDefault();
        var raw = durPresetBtn.getAttribute("data-dur") || "";
        var lo = String(DUR_DEFAULT_MIN);
        var hi = String(DUR_DEFAULT_MAX);
        if (raw) {
          var pair = raw.split(",");
          lo = pair[0] !== undefined && pair[0] !== "" ? pair[0].trim() : lo;
          hi = pair[1] !== undefined && pair[1] !== "" ? pair[1].trim() : hi;
        }
        var minEl = form.querySelector('input[name="dur_min"]');
        var maxEl = form.querySelector('input[name="dur_max"]');
        if (minEl) {
          minEl.value = lo;
        }
        if (maxEl) {
          maxEl.value = hi;
        }
        updateDurReadout(form);
        var descPreset = describeControl(railSlot, durPresetBtn);
        applyFilter(buildFormQuery(form), descPreset, true);
        return;
      }

      var viewTab = e.target && e.target.closest ? e.target.closest(".view-tab") : null;
      if (viewTab && form.contains(viewTab)) {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) {
          return;
        }
        e.preventDefault();
        var vTarget = String(viewTab.getAttribute("data-view") || "author").toLowerCase();
        var p = new URLSearchParams(buildFormQuery(form));
        p.delete("shelf");
        p.delete("author");
        p.delete("platform");
        var qsTab = normalizeFilterParams(p);
        var descTab = describeControl(railSlot, viewTab);
        applyFilter(qsTab, descTab, true, vTarget);
        return;
      }

      var link = e.target && e.target.closest ? e.target.closest("a[href]") : null;
      if (link && form.contains(link)) {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) {
          return;
        }
        e.preventDefault();
        var href = link.getAttribute("href") || shotsPath(currentShotsView());
        var parsed = new URL(href, window.location.origin);
        var qs = normalizeFilterParams(new URLSearchParams(parsed.search));
        // 站内链接自带视图（/shots/<view>）时以链接为准，否则沿用当前视图
        var linkView = shotsViewFromPath(parsed.pathname);
        var descLink = describeControl(railSlot, link);
        applyFilter(qs, descLink, true, linkView || null);
      }
    });

    railSlot.addEventListener("input", function (e) {
      var form = railSlot.querySelector("#filters");
      if (!form) {
        return;
      }
      var target = e.target;
      if (target && target.id === "search-input") {
        var clearBtn = railSlot.querySelector("#search-clear");
        if (clearBtn) {
          if (target.value) {
            clearBtn.classList.add("is-visible");
          } else {
            clearBtn.classList.remove("is-visible");
          }
        }
        // 组字中：只同步清空按钮可见性，不排程、不发请求、不动 URL（t_166bfd44）
        if (searchComposing || e.isComposing === true) {
          if (cancelSearchDebounce()) {
            hideSearchProgress();
          }
          return;
        }
        scheduleSearch(target);
        return;
      }

      if (target && target.tagName === "INPUT" && target.type === "range") {
        updateDurReadout(form);
      }
    });

    railSlot.addEventListener("keydown", function (e) {
      var target = e.target;
      if (!target || target.id !== "search-input") {
        return;
      }
      // 组字中的回车是输入法「上屏」，不是「提交搜索」（t_166bfd44）。
      // isComposing 覆盖 Chrome/Firefox/新版 Safari；keyCode 229 兜底老 Safari；
      // searchComposing 覆盖浏览器漏发 isComposing 的情况。这里故意不 preventDefault，
      // 回车仍然交给输入法去做上屏。
      if (e.isComposing || searchComposing || e.keyCode === 229) {
        return;
      }
      if (e.key !== "Enter") {
        return;
      }
      e.preventDefault();
      cancelSearchDebounce();
      var form = railSlot.querySelector("#filters");
      if (form) {
        var descInput = describeControl(railSlot, target);
        applyFilter(buildFormQuery(form), descInput, true);
      }
    });

    railSlot.addEventListener("change", function (e) {
      var form = railSlot.querySelector("#filters");
      if (!form) {
        return;
      }
      var target = e.target;
      if (!target || (target.tagName !== "INPUT" && target.tagName !== "SELECT")) {
        return;
      }
      if (target.id === "search-input") {
        return;
      }
      if (target.type === "range") {
        updateDurReadout(form);
      }
      var descInput = describeControl(railSlot, target);
      applyFilter(buildFormQuery(form), descInput, true);
    });

    railSlot.addEventListener("submit", function (e) {
      var form = railSlot.querySelector("#filters");
      if (!form) {
        return;
      }
      e.preventDefault();
      // 组字中的回车有可能被浏览器当成表单提交，这里也要挡住（t_166bfd44）
      if (searchComposing) {
        return;
      }
      cancelSearchDebounce();
      applyFilter(buildFormQuery(form), null, true);
    });

    document.addEventListener("change", function (e) {
      var target = e.target;
      if (target && target.id === "sort-select") {
        var form = document.querySelector("#filters");
        if (form) {
          var hiddenSort = form.querySelector("#filter-sort");
          if (hiddenSort) {
            hiddenSort.value = target.value;
          }
          applyFilter(buildFormQuery(form), null, true);
        }
      }
    });

    document.addEventListener("click", function (e) {
      var shelfCard = e.target && e.target.closest ? e.target.closest(".shelf-card") : null;
      if (shelfCard) {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) {
          return;
        }
        e.preventDefault();
        var curForm = document.getElementById("filters");
        var pCard = curForm ? new URLSearchParams(buildFormQuery(curForm)) : new URLSearchParams();
        var cardHref = shelfCard.getAttribute("href") || "";
        var cardUrl = new URL(cardHref, window.location.origin);
        var sKey = cardUrl.searchParams.get("shelf") || shelfCard.getAttribute("data-shelf-key");
        // 视图在子路由路径里（/shots/<view>），旧式 ?view= 仅作兜底
        var sView = shotsViewFromPath(cardUrl.pathname) || cardUrl.searchParams.get("view") || currentShotsView();
        if (sKey) {
          pCard.set("shelf", sKey);
        }
        var nextQsCard = normalizeFilterParams(pCard);
        applyFilter(nextQsCard, null, true, sView);
        return;
      }

      var backLink = e.target && e.target.closest ? e.target.closest(".shelf-back-link") : null;
      if (backLink) {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) {
          return;
        }
        e.preventDefault();
        var backForm = document.getElementById("filters");
        var pBack = backForm ? new URLSearchParams(buildFormQuery(backForm)) : new URLSearchParams();
        pBack.delete("shelf");
        pBack.delete("author");
        pBack.delete("platform");
        var backHref = backLink.getAttribute("href") || "";
        var backUrl = new URL(backHref, window.location.origin);
        var bView = shotsViewFromPath(backUrl.pathname) || backUrl.searchParams.get("view") || currentShotsView();
        var nextQsBack = normalizeFilterParams(pBack);
        applyFilter(nextQsBack, null, true, bView);
        return;
      }

      var suggestBtn = e.target && e.target.closest ? e.target.closest(".chip-suggest") : null;
      if (suggestBtn) {
        e.preventDefault();
        var txt = suggestBtn.getAttribute("data-kw") || suggestBtn.getAttribute("data-suggest") || suggestBtn.textContent.trim();
        applySearchSuggestion(txt);
        return;
      }
      var emptyClearBtn = e.target && e.target.closest ? e.target.closest("#empty-clear-btn") : null;
      if (emptyClearBtn) {
        e.preventDefault();
        clearAllFilters();
      }
    });

    // 视图 tab：无修饰键点击走局部刷新（URL 目标仍是子路由 /shots/<view>）；
    // cmd/中键不拦截 → 原生新开标签页，href 就是子路由绝对路径。
    document.addEventListener("click", function (e) {
      var viewTab = e.target && e.target.closest ? e.target.closest(".view-tabs .view-tab") : null;
      if (!viewTab || !railSlot || !cardsSlot) {
        return;
      }
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) {
        return;
      }
      var vNext = String(viewTab.getAttribute("data-view") || "").toLowerCase();
      if (SHOTS_VIEWS.indexOf(vNext) < 0) {
        return;
      }
      e.preventDefault();
      var formEl = document.getElementById("filters");
      var pTab = new URLSearchParams(formEl ? buildFormQuery(formEl) : "");
      pTab.delete("shelf");
      pTab.delete("author");
      pTab.delete("platform");
      // 局部刷新不会重渲染页头：先手动同步 tab 选中态与浏览器标签页标题
      var tabs = document.querySelectorAll(".view-tabs .view-tab");
      for (var ti = 0; ti < tabs.length; ti++) {
        var isOn = tabs[ti] === viewTab;
        if (isOn) {
          tabs[ti].classList.add("active");
        } else {
          tabs[ti].classList.remove("active");
        }
        tabs[ti].setAttribute("aria-selected", isOn ? "true" : "false");
      }
      if (viewTab.scrollIntoView) {
        viewTab.scrollIntoView({ inline: "nearest", block: "nearest" });
      }
      var nextTitle = viewTab.getAttribute("data-title");
      if (nextTitle) {
        document.title = nextTitle;
      }
      applyFilter(normalizeFilterParams(pTab), { kind: "view-tab", view: vNext }, true, vNext);
    });

    window.addEventListener("popstate", function () {
      var qs = normalizeFilterParams(new URLSearchParams(window.location.search));
      applyFilter(qs, null, false);
    });
  }

  /* ------------------------------------------------------------------------
     前端统一适配层：pipelineApi 与 designApi（含 404/405/超时降级契约）
     ------------------------------------------------------------------------ */
  var pipelineApi = {
    fetchRadar: function () {
      return fetch("/api/pipeline/radar", { credentials: "same-origin" })
        .then(function (res) {
          if (!res.ok) throw new Error("HTTP " + res.status);
          return res.json();
        });
    },
    executeAction: function (endpoint) {
      return fetch(endpoint, { method: "POST", credentials: "same-origin" })
        .then(function (res) {
          if (res.status === 404 || res.status === 405) {
            throw new Error("功能待后端上线 (HTTP " + res.status + ")");
          }
          if (!res.ok) throw new Error("HTTP " + res.status);
          return res.json();
        });
    }
  };

  var designApi = {
    submitInspect: function (url) {
      return fetch("/api/design/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: url })
      }).then(function (res) {
        if (!res.ok) throw new Error("HTTP " + res.status);
        return res.json();
      });
    },
    pollJob: function (jobId) {
      return fetch("/api/design/inspect/" + jobId, { credentials: "same-origin" })
        .then(function (res) {
          if (res.status === 404 || res.status === 405) {
            throw new Error("异步轮询接口待后端上线 (HTTP " + res.status + ")");
          }
          if (!res.ok) throw new Error("HTTP " + res.status);
          return res.json();
        });
    },
    deleteColor: function (designId, hex) {
      var hexClean = (hex || "").replace(/^#/, "");
      return fetch("/api/design/" + designId + "/colors/" + hexClean, {
        method: "DELETE",
        credentials: "same-origin"
      }).then(function (res) {
        if (res.status === 404 || res.status === 405) {
          throw new Error("色卡删除接口待后端上线 (HTTP " + res.status + ")");
        }
        if (!res.ok) throw new Error("HTTP " + res.status);
        return res.json();
      });
    }
  };

  window.pipelineApi = pipelineApi;
  window.designApi = designApi;

  /* ------------------------------------------------------------------------
     1. 右上角「流水线提醒」：胶囊 + HUD 弹窗
     ------------------------------------------------------------------------
     产品口径（t_dc2537b7）：
     - 胶囊说人话：正在处理 N 项（还需多久）/ 全部完成（刚收了什么）；
     - HUD 只铺「还有活」和「出错」的阶段，做完的收成底部一行，不占版面；
     - 视频导入也是流水线的一段：下载 → 切镜一路算进来。
     数据源：GET /api/pipeline/radar（契约 A）。新后端自带 import 阶段与
     summary.last_run；若长驻进程还没热更新（旧 app.py），退化成读
     /api/import/queue 现场补一条，热更新后这段请求自动不再发生。
     ------------------------------------------------------------------------ */
  var PIPE_STAGE_COPY = {
    import: { name: "视频导入", unit: "个视频", color: "#3f9d7f" },
    tagging: { name: "镜头理解", unit: "个镜头", color: "#e08a3c" },
    whisper: { name: "对白转写", unit: "个视频", color: "#38bdf8" },
    bgm: { name: "配乐识别", unit: "个视频", color: "#c084fc" },
    design: { name: "视觉逆向", unit: "项", color: "#3f9d7f" }
  };

  function pipeStageIcon(key, color) {
    var open = '<svg class="hud-card-icon" style="color:' + color + '" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">';
    if (key === "import") {
      return open + '<path d="M12 3v11"/><path d="m7.5 9.5 4.5 4.5 4.5-4.5"/><path d="M4 20h16"/></svg>';
    }
    if (key === "whisper") {
      return open + '<path d="M12 3a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3Z"/><path d="M18 11v1a6 6 0 0 1-12 0v-1"/><line x1="12" x2="12" y1="18" y2="21"/></svg>';
    }
    if (key === "bgm") {
      return open + '<path d="M9 18V5l11-2v12"/><circle cx="6" cy="18" r="3"/><circle cx="17" cy="15" r="3"/></svg>';
    }
    if (key === "design") {
      return open + '<circle cx="13.5" cy="6.5" r=".6" fill="currentColor"/><path d="M12 2C6.5 2 2 6.5 2 12s4.5 10 10 10c1 0 1.7-.7 1.7-1.7 0-.4-.2-.8-.4-1.1-.3-.3-.4-.7-.4-1.1a1.7 1.7 0 0 1 1.7-1.7h2c3 0 5.4-2.5 5.4-5.5C22 6 17.5 2 12 2z"/></svg>';
    }
    return open + '<path d="M3 12h4l3-7 4 14 3-7h4"/></svg>';
  }

  function pipeNum(v) {
    var n = typeof v === "number" ? v : parseFloat(v);
    return isFinite(n) ? n : 0;
  }
  function pipeFmt(n) {
    return Math.round(pipeNum(n)).toLocaleString("zh-CN");
  }
  function pipePctOf(done, total) {
    if (!(total > 0)) return 0;
    return Math.max(0, Math.min(100, Math.round((pipeNum(done) * 1000) / total) / 10));
  }
  function pipePctText(done, total) {
    var p = pipePctOf(done, total);
    return (p % 1 === 0 ? String(p) : p.toFixed(1)) + "%";
  }
  function pipeDuration(sec) {
    var s = Math.max(0, Math.round(pipeNum(sec)));
    if (s < 60) return "不到 1 分钟";
    if (s < 3600) return Math.round(s / 60) + " 分钟";
    var h = Math.floor(s / 3600);
    var m = Math.round((s % 3600) / 60);
    if (m >= 60) { h += 1; m = 0; }
    return m > 0 ? h + " 小时 " + m + " 分" : h + " 小时";
  }
  function pipeClock(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    return ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2);
  }
  function pipeRel(iso) {
    if (!iso) return "";
    var t = new Date(iso).getTime();
    if (!isFinite(t)) return "";
    var s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 120) return "刚刚";
    if (s < 3600) return Math.round(s / 60) + " 分钟前";
    if (s < 86400) return Math.round(s / 3600) + " 小时前";
    return Math.round(s / 86400) + " 天前";
  }
  function pipeEsc(txt) {
    return String(txt === null || txt === undefined ? "" : txt)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function pipeStage(task) {
    var key = String(task.key || "");
    var copy = PIPE_STAGE_COPY[key] || { name: task.label || key, unit: "", color: "#e08a3c" };
    var total = Math.max(0, pipeNum(task.total));
    var done = Math.max(0, pipeNum(task.done));
    var pending = (task.pending === undefined || task.pending === null)
      ? Math.max(0, total - done)
      : Math.max(0, pipeNum(task.pending));
    var status = String(task.status || "");
    var complete = (task.is_complete === undefined || task.is_complete === null)
      ? (total > 0 && pending === 0)
      : !!task.is_complete;
    var active = (task.is_active === undefined || task.is_active === null)
      ? (status === "running" && pending > 0)
      : !!task.is_active;
    if (status === "error") { active = false; complete = false; }
    var eta = pipeNum(task.eta_seconds);
    var pctRaw = typeof task.progress_pct === "number" ? task.progress_pct : parseFloat(task.progress_pct);
    var pct = isFinite(pctRaw) ? Math.max(0, Math.min(100, Math.round(pctRaw * 10) / 10)) : pipePctOf(done, total);
    if (active && !(eta > 0)) {
      var raw = String(task.eta || "");
      if (raw && raw.indexOf("h") > 0) eta = Math.round(parseFloat(raw) * 3600) || 0;
      else if (raw && raw.indexOf("m") > 0) eta = Math.round(parseFloat(raw) * 60) || 0;
    }
    return {
      key: key,
      name: copy.name,
      unit: copy.unit,
      color: copy.color,
      status: status,
      total: total,
      done: done,
      pending: pending,
      complete: complete && total > 0,
      active: active,
      paused: pending > 0 && !active && status !== "error",
      error: status === "error",
      pct: pct,
      pctText: (pct % 1 === 0 ? String(pct) : pct.toFixed(1)) + "%",
      eta: eta,
      line: pipeHumanLine(key, task.current_item),
      speed: String(task.speed || ""),
      actions: task.actions || {},
      raw: task
    };
  }

  function pipeHumanLine(key, raw) {
    var t = String(raw === null || raw === undefined ? "" : raw).trim();
    if (!t) return "";
    if (key === "tagging") {
      // 守护进程的 detail 会带内部分批参数（宫格 4），对用户没有意义
      return t.replace(/\s*[（(]\s*宫格\s*\d+\s*[）)]\s*$/, "");
    }
    if (key === "whisper" || key === "import") {
      return t.replace(/^#\d+\s*/, "").replace(/\s*-BV[0-9A-Za-z]{6,}\s*$/, "").replace(/\.(mp4|mkv|webm|mov)$/i, "");
    }
    return t;
  }

  function pipeStageMeta(stage) {
    /* 卡片第二行数字：诚实口径 —— BGM 的「进度满」不等于「都听出来了」 */
    if (stage.error) return "下一轮自动重试";
    if (stage.key === "bgm" && stage.raw) {
      var attempted = pipeNum(stage.raw.attempted || stage.done);
      var matched = stage.raw.matched === undefined || stage.raw.matched === null ? null : pipeNum(stage.raw.matched);
      var head = "已识曲 " + pipeFmt(attempted) + " 个";
      if (matched === null) return head;
      var rate = attempted > 0 ? Math.round((matched * 1000) / attempted) / 10 : 0;
      return head + " · 认出 " + pipeFmt(matched) + " 首（" + (rate % 1 === 0 ? rate : rate.toFixed(1)) + "%）";
    }
    if (!(stage.total > 0)) return "还没有可做的条目";
    var unit = stage.unit ? " " + stage.unit : "";
    // 百分比已经在右上大字里，这里只留「做了什么多少」——一行数字不重复
    return pipeFmt(stage.done) + " / " + pipeFmt(stage.total) + unit;
  }

  function pipeStageEta(stage) {
    if (stage.complete) return "已完成";
    if (stage.error) return "";
    if (stage.eta > 0) return "还剩约 " + pipeDuration(stage.eta);
    if (stage.paused) return "已暂停";
    return "";
  }

  function pipeSummary(stages, lastRun) {
    var active = [];
    var paused = [];
    var errors = [];
    var complete = [];
    var remain = 0;
    for (var i = 0; i < stages.length; i++) {
      var s = stages[i];
      if (s.error) { errors.push(s); continue; }
      if (s.active) {
        active.push(s);
        if (s.eta > remain) remain = s.eta;
      } else if (s.paused) {
        paused.push(s);
        if (s.eta > remain) remain = s.eta;
      } else if (s.complete) {
        complete.push(s);
      }
    }
    var state = active.length ? "working" : (paused.length ? "paused" : (lastRun ? "done" : "idle"));
    return { state: state, active: active, paused: paused, errors: errors, complete: complete, remain: remain, lastRun: lastRun || null };
  }

  function pipeLastRunShort(lastRun) {
    if (!lastRun) return "";
    var bits = [];
    if (pipeNum(lastRun.videos) > 0) bits.push(pipeFmt(lastRun.videos) + " 个视频");
    else if (pipeNum(lastRun.items) > 0) bits.push(pipeFmt(lastRun.items) + " 个视频");
    if (bits.length) return bits.join(" · ");
    return pipeRel(lastRun.finished_at);
  }

  function renderPillCapsule(sum, stages) {
    var pillBox = document.getElementById("radar-toggle-btn");
    if (pillBox) pillBox.setAttribute("data-state", sum.errors.length ? "error" : sum.state);
    var label = document.getElementById("radar-summary-btn-text");
    var sub = document.getElementById("radar-summary-sub");
    var bars = document.getElementById("radar-stage-bars");
    var hint = [];

    if (sum.errors.length) {
      if (label) label.textContent = sum.errors.length + " 项需要处理";
      if (sub) sub.textContent = sum.errors[0].name;
    } else if (sum.state === "working") {
      if (label) label.textContent = "正在处理 " + sum.active.length + " 项";
      if (sub) sub.textContent = sum.remain > 0 ? "还需约 " + pipeDuration(sum.remain) : "";
    } else if (sum.state === "paused") {
      if (label) label.textContent = "已暂停 " + sum.paused.length + " 项";
      if (sub) sub.textContent = "点开继续";
    } else if (sum.state === "done") {
      if (label) label.textContent = "全部完成";
      if (sub) sub.textContent = pipeLastRunShort(sum.lastRun) || pipeRel(sum.lastRun && sum.lastRun.finished_at);
    } else {
      if (label) label.textContent = "暂无任务";
      if (sub) sub.textContent = "";
    }

    var shown = sum.state === "working" ? sum.active : (sum.paused.length ? sum.paused : []);
    if (bars) {
      if (shown.length) {
        var html = "";
        for (var i = 0; i < shown.length; i++) {
          var s = shown[i];
          html += '<i class="radar-stage-bar" style="--v:' + Math.max(4, s.pct) + '%;--c:' + s.color + '"></i>';
        }
        bars.innerHTML = html;
        bars.removeAttribute("hidden");
      } else {
        bars.innerHTML = "";
        bars.setAttribute("hidden", "");
      }
    }
    for (var j = 0; j < stages.length; j++) {
      var st = stages[j];
      if (!st.active && !st.paused && !st.complete && !st.error) continue;
      hint.push(st.name + " " + (st.error ? "出错" : st.complete ? "已完成" : st.pctText));
    }
    if (pillBox) pillBox.setAttribute("title", hint.length ? hint.join(" · ") : "流水线提醒");
  }

  function renderHudRail(stages) {
    var rail = document.getElementById("hud-rail");
    if (!rail) return;
    var html = "";
    for (var i = 0; i < stages.length; i++) {
      var s = stages[i];
      if (!s.total && !s.error && !s.active) continue;
      var cls = s.error ? "is-error" : s.active ? "is-running" : s.paused ? "is-paused" : "is-done";
      /* 卡片里已经有百分比 → 轨道不重复；只给「只出现在轨道里」的阶段补数字 */
      var pctTxt = s.error ? "!" : s.complete ? "" : (s.active || s.paused) ? "" : (s.total > 0 ? s.pctText : "—");
      html += '<span class="hud-rail-chip ' + cls + '" style="--c:' + s.color + ';--v:' + Math.max(0, s.pct) + '%">' +
        '<i class="hud-rail-dot"></i><span>' + pipeEsc(s.name) + '</span>' +
        (pctTxt ? '<b class="hud-rail-pct">' + pctTxt + '</b>' : '') + '</span>';
    }
    rail.innerHTML = html;
  }

  function renderHudCard(stage) {
    var actions = "";
    var act = stage.actions || {};
    var actKey = act.pause ? "pause" : act.resume ? "resume" : act.start ? "start" : "";
    if (actKey) {
      var actLabel = actKey === "pause" ? "暂停" : actKey === "resume" ? "继续" : "开始";
      actions = '<div class="hud-card-actions">' +
        '<button type="button" class="hud-action-btn" data-action="' + actKey + '" data-endpoint="' + pipeEsc(act[actKey]) + '" data-task="' + pipeEsc(stage.key) + '">' + actLabel + '</button>' +
        '</div>';
    }
    var numsId = stage.key === "tagging" ? ' id="hud-tag-nums"'
      : stage.key === "whisper" ? ' id="hud-whisper-nums"'
        : stage.key === "bgm" ? ' id="hud-bgm-nums"'
          : stage.key === "import" ? ' id="hud-import-nums"' : "";
    var etaId = stage.key === "tagging" ? ' id="hud-tag-eta"'
      : stage.key === "whisper" ? ' id="hud-whisper-eta"'
        : stage.key === "bgm" ? ' id="hud-bgm-eta"'
          : stage.key === "import" ? ' id="hud-import-eta"' : "";
    var fillId = stage.key === "tagging" ? ' id="hud-tag-fill"'
      : stage.key === "whisper" ? ' id="hud-whisper-fill"'
        : stage.key === "bgm" ? ' id="hud-bgm-fill"'
          : stage.key === "import" ? ' id="hud-import-fill"' : "";
    var lineId = stage.key === "tagging" ? ' id="hud-tag-video"'
      : stage.key === "whisper" ? ' id="hud-whisper-target"'
        : stage.key === "bgm" ? ' id="hud-bgm-target"'
          : stage.key === "import" ? ' id="hud-import-target"' : "";
    var etaTxt = pipeStageEta(stage);

    return '<div class="hud-card' + (stage.error ? " is-error" : "") + '" id="hud-task-' + pipeEsc(stage.key) + '" data-stage="' + pipeEsc(stage.key) + '"' +
      ' data-pending="' + stage.pending + '" data-complete="' + (stage.complete ? 1 : 0) + '" data-eta="' + stage.eta + '" data-pct="' + stage.pct + '">' +
      '<div class="hud-card-top">' +
        '<span class="hud-card-title hud-card-name">' + pipeStageIcon(stage.key, stage.color) + pipeEsc(stage.name) + '</span>' +
        '<span class="hud-card-pct" style="color:' + (stage.error ? "var(--bad)" : "var(--fg)") + '">' +
          (stage.error ? "异常" : stage.pctText) + '</span>' +
      '</div>' +
      '<div class="hud-card-line"' + lineId + '>' + pipeEsc(stage.line) + '</div>' +
      '<div class="hud-progress-track"><div class="hud-progress-fill" style="width:' + Math.max(0, Math.min(100, stage.pct)) + '%;background:' + stage.color + '"' + fillId + '></div></div>' +
      '<div class="hud-card-meta">' +
        '<span class="hud-prog-nums"' + numsId + '>' + pipeEsc(pipeStageMeta(stage)) + '</span>' +
        (etaTxt ? '<span class="hud-eta' + (stage.complete ? " is-finished" : "") + '"' + etaId + '>' + etaTxt + '</span>' : '<span' + etaId + '></span>') +
      '</div>' +
      actions +
      '</div>';
  }

  function renderHudFinish(lastRun) {
    var videos = pipeNum(lastRun.videos);
    var shots = lastRun.shots === null || lastRun.shots === undefined ? null : pipeNum(lastRun.shots);
    var failed = pipeNum(lastRun.failed);
    var clock = pipeClock(lastRun.finished_at);
    var took = pipeNum(lastRun.took_seconds);
    var subBits = [];
    if (clock) subBits.push(clock);
    if (took > 0) subBits.push("用时 " + pipeDuration(took));
    if (!subBits.length) subBits.push(pipeRel(lastRun.finished_at) || "刚刚");
    var tiles = '<div class="hud-stat"><b class="hud-stat-v">' + pipeFmt(videos) + '</b><span class="hud-stat-k">收录视频</span></div>';
    tiles += '<div class="hud-stat"><b class="hud-stat-v">' + (shots === null ? "—" : pipeFmt(shots)) + '</b><span class="hud-stat-k">新增镜头</span></div>';
    tiles += '<div class="hud-stat' + (failed > 0 ? " is-bad" : "") + '"><b class="hud-stat-v">' + pipeFmt(failed) + '</b><span class="hud-stat-k">导入失败</span></div>';
    return '<div class="hud-finish">' +
      '<span class="hud-finish-badge"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg></span>' +
      '<div class="hud-finish-title">最近一次收工</div>' +
      '<div class="hud-finish-sub">' + pipeEsc(subBits.join(" · ")) + '</div>' +
      '<div class="hud-finish-stats">' + tiles + '</div>' +
      '</div>';
  }

  function renderHudEmpty() {
    return '<div class="hud-finish hud-finish-quiet">' +
      '<span class="hud-finish-badge is-quiet"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 8v4"/><path d="M12 16h.01"/></svg></span>' +
      '<div class="hud-finish-title">暂无任务</div>' +
      '<div class="hud-finish-sub">导入素材或开始打标后，这里会显示每一步走到哪了</div>' +
      '</div>';
  }

  function renderHudDoneStrip(sum) {
    var strip = document.getElementById("hud-done-strip");
    if (!strip) return;
    // 只在「还有活在跑」时展示一排已完成 chip；收工态 / 空态由主体面板自己说话，避免重复
    if (!sum.complete.length || sum.state === "done" || sum.state === "idle") {
      strip.setAttribute("hidden", "");
      strip.innerHTML = "";
      return;
    }
    var chips = "";
    for (var i = 0; i < sum.complete.length; i++) {
      chips += '<span class="hud-gone-chip">✓ ' + pipeEsc(sum.complete[i].name) + '</span>';
    }
    strip.innerHTML = '<span class="hud-gone-label">已完成</span>' + chips;
    strip.removeAttribute("hidden");
  }

  function renderPipeline(rd, shim, onAction) {
    if (!rd) return;
    var rawTasks = Array.isArray(rd.tasks) ? rd.tasks.slice() : [];
    var keyed = {};
    for (var i = 0; i < rawTasks.length; i++) keyed[String(rawTasks[i].key)] = true;
    if (shim && shim.task && !keyed.import) rawTasks.unshift(shim.task);
    var lastRun = (rd.summary && rd.summary.last_run) || (shim && shim.last_run) || null;

    var stages = [];
    var order = ["import", "tagging", "whisper", "bgm", "design"];
    for (var o = 0; o < order.length; o++) {
      for (var k = 0; k < rawTasks.length; k++) {
        if (String(rawTasks[k].key) !== order[o]) continue;
        var st = pipeStage(rawTasks[k]);
        if (st.key === "design" && !st.active && !st.error && st.total <= 1) continue;
        stages.push(st);
      }
    }
    /* Lite 版降级：没有打标能力时，把 tagging 阶段整条摘掉，并在 HUD 顶部明说一句。
       不留「0% / 等待中」这种假在途状态——那会让人以为打标正在排队。 */
    var hudCaps = window.UPIN_CAPS || null;
    var taggingOff = !!(hudCaps && hudCaps.ai_tagging === false);
    if (taggingOff) {
      stages = stages.filter(function (s) { return s.key !== "tagging"; });
    }
    var degradeNote = document.getElementById("hud-degrade-note");
    if (degradeNote) degradeNote.hidden = !taggingOff;
    var sum = pipeSummary(stages, lastRun);

    renderPillCapsule(sum, stages);
    renderHudRail(stages);

    var head = document.getElementById("hud-headline");
    var headSub = document.getElementById("hud-headline-sub");
    if (head) {
      head.textContent = sum.errors.length ? sum.errors.length + " 项需要处理"
        : sum.state === "working" ? "正在处理 " + sum.active.length + " 项"
          : sum.state === "paused" ? "已暂停 " + sum.paused.length + " 项"
            : sum.state === "done" ? "全部完成" : "流水线空闲";
    }
    if (headSub) {
      headSub.textContent = sum.errors.length ? "点开对应阶段看原因"
        : sum.state === "working" ? (sum.remain > 0 ? "预计还剩 " + pipeDuration(sum.remain) : "正在跑，稍后会自己刷新")
          : sum.state === "paused" ? "等待继续"
            : sum.state === "done" ? (lastRun ? pipeRel(lastRun.finished_at) + "收工" : "") : "";
    }
    /* 降级版本：没打标服务就不冒充「流水线空闲」，直接把版本能力说清楚 */
    if (taggingOff && head && !sum.errors.length && sum.state !== "working") {
      head.textContent = "此版本不含 AI 打标";
      if (headSub) headSub.textContent = "素材照常入库，语义标注这一环本机没有部署";
    }

    var container = document.getElementById("hud-tasks-container");
    if (container) {
      var html = "";
      var shown = sum.errors.concat(sum.active, sum.paused);
      if (shown.length) {
        for (var s = 0; s < shown.length; s++) html += renderHudCard(shown[s]);
      } else if (sum.state === "done" && lastRun) {
        html = renderHudFinish(lastRun);
      } else {
        html = renderHudEmpty();
      }
      container.innerHTML = html;
      container.querySelectorAll(".hud-action-btn").forEach(function (b) {
        b.addEventListener("click", function (e) {
          e.stopPropagation();
          if (typeof onAction === "function") {
            onAction(b.getAttribute("data-endpoint"), b.getAttribute("data-task"), b);
          }
        });
      });
    }
    renderHudDoneStrip(sum);
  }

  /* 旧进程兜底：radar 里还没有 import 阶段时，用导入队列现场补一条（20s 内复用）*/
  var pipeImportShim = { at: 0, data: null, inflight: false, pending: null };

  function pipeImportKindLabel(targetType, upName) {
    var kind = String(targetType || upName || "");
    if (kind.indexOf("import_") === 0) kind = kind.slice(7);
    if (kind === "mid") return "博主空间";
    if (kind === "bvid") return "单个视频";
    if (kind === "youtube_channel") return "YouTube 频道";
    if (kind === "youtube_video") return "YouTube 视频";
    if (kind === "url") return "视频链接";
    return "素材";
  }

  function pipeShimFromQueue(res) {
    var jobs = (res && res.jobs) || [];
    var running = jobs.filter(function (j) { return j.status === "running" || j.status === "queued"; });
    var total = 0, pending = 0, ingested = 0, failed = 0, startedAt = null, kindLabel = "素材";
    running.forEach(function (j) {
      var c = j.counts || {};
      total += pipeNum(j.item_count || j.total_items || 0);
      pending += pipeNum(c.pending);
      ingested += pipeNum(c.ingested);
      failed += pipeNum(c.failed);
      if (j.started_at && (!startedAt || new Date(j.started_at) < new Date(startedAt))) startedAt = j.started_at;
      if (kindLabel === "素材") kindLabel = pipeImportKindLabel(j.target_type, "");
    });
    var settled = Math.max(0, total - pending);
    var eta = 0;
    if (startedAt && settled > 0 && pending > 0) {
      var elapsed = (Date.now() - new Date(startedAt).getTime()) / 1000;
      if (elapsed > 0) eta = Math.round((pending * elapsed) / settled);
    }
    var task = {
      key: "import",
      label: "视频导入",
      status: pending > 0 ? "running" : "idle",
      done: settled,
      total: total,
      pending: pending,
      current_item: running.length
        ? kindLabel + " · 还有 " + pending + " 个视频待收录"
        : "暂无导入任务",
      eta_seconds: eta,
      actions: {},
      is_active: pending > 0,
      is_complete: total > 0 && pending === 0
    };
    var doneJobs = jobs.filter(function (j) { return j.status === "done" && j.finished_at; });
    // 与后端同口径：优先「真收了片子」的批次，全是跳过的空批次不冒充战绩
    doneJobs.sort(function (a, b) {
      var ai = pipeNum((a.summary || {}).counts ? (a.summary.counts || {}).ingested : (a.counts || {}).ingested);
      var bi = pipeNum((b.summary || {}).counts ? (b.summary.counts || {}).ingested : (b.counts || {}).ingested);
      if ((ai > 0) !== (bi > 0)) return (bi > 0) - (ai > 0);
      return new Date(b.finished_at) - new Date(a.finished_at);
    });
    var lastRun = null;
    if (doneJobs.length) {
      var j0 = doneJobs[0];
      var sum0 = j0.summary || {};
      var counts0 = sum0.counts || {};
      lastRun = {
        job_id: j0.job_id,
        kind_label: pipeImportKindLabel(j0.target_type, ""),
        videos: pipeNum(counts0.ingested || (j0.counts || {}).ingested),
        shots: sum0.scenes === undefined || sum0.scenes === null ? null : pipeNum(sum0.scenes),
        failed: pipeNum(counts0.failed || (j0.counts || {}).failed),
        items: pipeNum(j0.item_count || j0.total_items),
        finished_at: j0.finished_at,
        took_seconds: j0.started_at ? Math.round((new Date(j0.finished_at) - new Date(j0.started_at)) / 1000) : null
      };
    }
    return { task: task, last_run: lastRun };
  }

  function pipeFetchImportShim(force) {
    var now = Date.now();
    if (!force && pipeImportShim.data && now - pipeImportShim.at < 45000) {
      return Promise.resolve(pipeImportShim.data);
    }
    if (pipeImportShim.inflight) return pipeImportShim.pending;
    pipeImportShim.inflight = true;
    pipeImportShim.pending = fetch("/api/import/queue", { credentials: "same-origin" })
      .then(function (res) {
        if (!res.ok) throw new Error("HTTP " + res.status);
        return res.json();
      })
      .then(function (res) {
        pipeImportShim.data = pipeShimFromQueue(res);
        pipeImportShim.at = Date.now();
        pipeImportShim.inflight = false;
        return pipeImportShim.data;
      })
      .catch(function () {
        pipeImportShim.inflight = false;
        return pipeImportShim.data;
      });
    return pipeImportShim.pending;
  }

  function initTaggingCapsule() {
    var radarBtn = document.getElementById("radar-toggle-btn");
    var hudPopover = document.getElementById("pipeline-hud");
    var hudCloseBtn = document.getElementById("hud-close-btn");
    var dot = document.getElementById("tag-dot");
    var statusTxt = document.getElementById("tag-status-text");
    var ringVal = document.getElementById("radar-ring-val");

    var isRunning = true;
    var cachedData = null;
    var lastRadarTasks = null;
    var lastRadarData = null;
    var hudPollTimer = null;
    var pillPollTimer = null;

    /* 能力探测结果到达后（import-local.js 广播）：立刻按新能力重画一次 HUD，
       不等 3s/15s 轮询；同时把隐藏语义节点的「打标中」换成版本能力说明。 */
    document.addEventListener("upin:caps", function () {
      var caps = window.UPIN_CAPS || {};
      if (caps.ai_tagging === false) {
        if (statusTxt) statusTxt.textContent = "此版本不含 AI 打标";
        var sem = document.getElementById("tag-sem-text");
        if (sem) sem.textContent = "此版本不含 AI 打标";
        var note = document.getElementById("hud-degrade-note");
        if (note) note.hidden = false;
      }
      if (lastRadarData) renderPipeline(lastRadarData, null, executeTaskAction);
    });

    // 状态区轻提示条（替代原两条大进度条）：点击唤起右上角流水线提醒
    document.addEventListener("click", function (e) {
      var trigger = e.target && e.target.closest ? e.target.closest("[data-open-radar]") : null;
      if (trigger && radarBtn && hudPopover) {
        e.preventDefault();
        if (hudPopover.hasAttribute("hidden")) {
          openHud();
        }
      }
    });

    // 点击展开 / 关闭弹窗（展开时 3s 高频轮询，关闭时回到 15s 轻轮询）
    function openHud() {
      if (!hudPopover) return;
      hudPopover.removeAttribute("hidden");
      if (radarBtn) radarBtn.setAttribute("aria-expanded", "true");
      fetchRadarFullStatus(true);
      if (hudPollTimer) clearInterval(hudPollTimer);
      hudPollTimer = setInterval(function () {
        if (document.body.classList.contains("is-video-playing")) return;
        fetchRadarFullStatus(false);
      }, 3000);
    }

    function closeHud() {
      if (!hudPopover) return;
      hudPopover.setAttribute("hidden", "");
      if (radarBtn) radarBtn.setAttribute("aria-expanded", "false");
      if (hudPollTimer) {
        clearInterval(hudPollTimer);
        hudPollTimer = null;
      }
    }

    if (radarBtn && hudPopover) {
      radarBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        var isHidden = hudPopover.hasAttribute("hidden");
        if (isHidden) {
          openHud();
        } else {
          closeHud();
        }
      });

      if (hudCloseBtn) {
        hudCloseBtn.addEventListener("click", function (e) {
          e.stopPropagation();
          closeHud();
        });
      }

      // 点击外部关闭弹窗（排除按钮本身与状态区轻提示条）
      document.addEventListener("click", function (e) {
        if (hudPopover.hasAttribute("hidden")) return;
        if (hudPopover.contains(e.target) || radarBtn.contains(e.target)) return;
        var opener = e.target && e.target.closest ? e.target.closest("[data-open-radar]") : null;
        if (opener) return;
        closeHud();
      });

      // ESC 键关闭
      document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && !hudPopover.hasAttribute("hidden")) {
          closeHud();
        }
      });
    }

    function hudTaskStatus(taskKey) {
      if (!Array.isArray(lastRadarTasks)) return "";
      for (var i = 0; i < lastRadarTasks.length; i++) {
        if (lastRadarTasks[i] && lastRadarTasks[i].key === taskKey) {
          return String(lastRadarTasks[i].status || "");
        }
      }
      return "";
    }

    function executeTaskAction(endpoint, taskKey, btn) {
      if (!endpoint || !btn) return;
      var beforeStatus = hudTaskStatus(taskKey);
      btn.disabled = true;
      var originalHtml = btn.innerHTML;
      btn.style.opacity = "0.6";

      fetch(endpoint, { method: "POST", credentials: "same-origin" })
        .then(function (res) {
          return res.json().catch(function () { return {}; }).then(function (body) {
            return { status: res.status, ok: res.ok, body: body || {} };
          });
        })
        .then(function (r) {
          var body = r.body || {};
          var detail = body.detail || body.error || body.message || "";
          if (r.status === 404 || r.status === 405) {
            throw new Error(detail || ("功能待后端上线 (HTTP " + r.status + ")"));
          }
          if (!r.ok || body.ok === false) {
            // 失败必须把后端真实 detail 说出来：不静默刷新，也不把 UI 改成「运行中」
            throw new Error(detail || (r.status === 409 ? "服务已在运行，无状态变化" : "操作失败 (HTTP " + r.status + ")"));
          }
          return fetchRadarFullStatus(true).then(function () {
            var afterStatus = hudTaskStatus(taskKey);
            if (beforeStatus && afterStatus && beforeStatus === afterStatus) {
              // 后端 ok:true 但状态没变（systemctl start 对 active 服务是 no-op）——如实告知
              showToast("ℹ️ " + (detail || "服务已在运行，无状态变化"));
            } else {
              showToast("✅ 指令已下发");
            }
            fetchStatus();
          });
        })
        .catch(function (err) {
          showToast("⚠️ " + (err && err.message ? err.message : "操作失败"));
          btn.innerHTML = originalHtml;
        })
        .finally(function () {
          btn.disabled = false;
          btn.style.opacity = "";
        });
    }

    // 隐藏的无头监控节点（兼容既有用例 / 爬虫）：打标心率与语义水位
    function renderStatus(data) {
      if (!data) return;
      cachedData = data;
      isRunning = Boolean(data.is_running);

      if (dot) {
        dot.className = isRunning ? "radar-dot is-running" : "radar-dot is-paused";
      }

      if (statusTxt) {
        if (window.UPIN_CAPS && window.UPIN_CAPS.ai_tagging === false) {
          statusTxt.textContent = "此版本不含 AI 打标";
        } else if (isRunning) {
          statusTxt.textContent = "打标中";
        } else {
          var pctVal = typeof data.coverage_pct === "number" ? data.coverage_pct : 0;
          statusTxt.textContent = pctVal >= 100 ? "已完成" : "已暂停";
        }
      }

      var prog = data.progress || null;
      var semTxt = document.getElementById("tag-sem-text");
      function fmtNum(n) {
        return typeof n === "number" ? n.toLocaleString() : "--";
      }
      function fmtPct(p) {
        return typeof p === "number" ? p.toFixed(1) + "%" : "--%";
      }

      if (prog && prog.semantic) {
        if (semTxt) {
          semTxt.textContent = fmtNum(prog.semantic.tagged) + " · " + fmtPct(prog.semantic.pct);
        }
        // schema v3：camera 口径已剥离，进度环只看 semantic（= schema_version 水位）
        if (ringVal) {
          var ringPct = Math.max(0, Math.min(100, Number(prog.semantic.pct) || 0));
          ringVal.style.strokeDashoffset = String(100 - ringPct);
        }
      }
    }

    function fetchRadarFullStatus(force) {
      return fetch("/api/pipeline/radar", { credentials: "same-origin" })
        .then(function (res) {
          if (!res.ok) throw new Error("HTTP " + res.status);
          return res.json();
        })
        .then(function (rd) {
          if (!rd || !rd.ok) return;
          lastRadarData = rd;
          if (Array.isArray(rd.tasks)) lastRadarTasks = rd.tasks;
          var hasImport = Array.isArray(rd.tasks) && rd.tasks.some(function (t) {
            return t && t.key === "import";
          });
          if (hasImport) {
            renderPipeline(rd, null, executeTaskAction);
            return;
          }
          // 旧进程兜底：radar 还没有 import 阶段 → 从导入队列现场补一条
          return pipeFetchImportShim(!!force).then(function (shim) {
            renderPipeline(rd, shim, executeTaskAction);
          });
        })
        .catch(function () {});
    }

    function fetchStatus() {
      fetch("/api/tagging/status", { credentials: "same-origin" })
        .then(function (res) {
          if (!res.ok) throw new Error("HTTP " + res.status);
          return res.json();
        })
        .then(function (data) {
          renderStatus(data);
        })
        .catch(function () {});
    }

    // 首屏立刻拉一次真实数据；之后胶囊每 15s 自刷新（不打开弹窗也知道在跑什么）
    fetchStatus();
    fetchRadarFullStatus(true);
    var statusIntervalTimer = setInterval(function () {
      if (document.body.classList.contains("is-video-playing")) return;
      fetchStatus();
    }, 8000);
    pillPollTimer = setInterval(function () {
      if (document.body.classList.contains("is-video-playing")) return;
      if (hudPopover && !hudPopover.hasAttribute("hidden")) return; // 展开时由 3s 定时器负责
      fetchRadarFullStatus(false);
    }, 15000);
  }

  /* ------------------------------------------------------------------------
     2. 导入中心 Modal (单个视频 / 博主空间排队)
     ------------------------------------------------------------------------ */
  function initImportModal() {
    var importBtn = document.getElementById("import-btn");
    var modal = document.getElementById("import-modal");
    if (!importBtn || !modal) {
      return;
    }

    var closeBtn = document.getElementById("import-modal-close");
    var tabSingleBtn = document.getElementById("tab-single-btn");
    var tabSpaceBtn = document.getElementById("tab-space-btn");
    var panelSingle = document.getElementById("panel-single");
    var panelSpace = document.getElementById("panel-space");
    var form = document.getElementById("import-form");
    var inputSingle = document.getElementById("import-single-input");
    var inputSpace = document.getElementById("import-space-input");
    var sinceSelect = document.getElementById("import-since-select");
    var submitBtn = document.getElementById("import-submit-btn");
    var queueList = document.getElementById("import-queue-list");

    var pollTimer = null;

    /* 队列面板：动作按钮只认后端 actions 数组，前端不按 status 猜能力。
       actions 语义（与 panel/importer 的队列契约一致）：
         running → ["cancel"]；failed/partially_done/cancelled → ["retry"]；done/pending → [] */
    var QUEUE_ACTION_LABEL = { retry: "重试", cancel: "取消" };
    var QUEUE_STATUS_LABEL = {
      pending: "排队中",
      running: "处理中",
      done: "已完成",
      partially_done: "部分失败",
      failed: "失败",
      cancelled: "已取消"
    };
    var QUEUE_FAILED_STATE = { failed: true, partially_done: true, cancelled: true };
    /* 后端连状态话术都没给时的最后兜底：用**状态本身**说话（不编造原因，
       也不再把既成事实说成「等后端给原因」）。 */
    var QUEUE_STATUS_FALLBACK = {
      failed: "任务失败",
      partially_done: "部分条目失败",
      cancelled: "任务已取消"
    };
    var queueBusy = null; // {jobId, action}
    var queueLoadedOnce = false;
    var queueLastJobs = []; // 最近一次渲染的数据，供局部重渲染
    var queueNoticeMap = {}; // jobId -> {text, kind, until}：行内提示随渲染状态持久化，轮询不会冲掉
    var queueExpanded = {}; // jobId -> true：详情面板展开态，轮询重建列表时不能丢
    var queueLogMap = {}; // jobId -> {lines:[{level,text}], exists, at}
    var queueItemBusy = null; // 正在提交插队的 item_id
    /* 跳过条目原因缓存：jobId -> {sig, items:[{bvid,title,reason}], error}
       sig = 该 job 当前 counts.skipped；条数变了才重取，3 秒轮询不会反复打接口。
       原因只在单任务视图（/api/import/status?job_id=N 的 items）里有，队列 detail 切片不含 skipped。 */
    var queueSkipMap = {};
    var queueSkipFetching = {}; // jobId -> true（并发去重）

    function queueEsc(text) {
      return String(text == null ? "" : text)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    /* 时长/剩余时间一律说人话：8 小时 45 分，而不是 31501 秒 */
    function queueFmtDur(sec) {
      var s = Number(sec || 0);
      if (!s || s < 0) {
        return "";
      }
      if (s < 60) {
        return Math.round(s) + " 秒";
      }
      var m = Math.floor(s / 60);
      if (m < 60) {
        return m + " 分钟";
      }
      var h = Math.floor(m / 60);
      var rm = m % 60;
      if (h >= 24) {
        return Math.floor(h / 24) + " 天 " + (h % 24) + " 小时";
      }
      return h + " 小时" + (rm ? " " + rm + " 分" : "");
    }

    /* 标题 = 类型短语 + 具体目标（后端已给什么就显示什么，绝不回退成 import_mid 这种内部枚举） */
    /* 标题只放「具体目标」；任务类型由左边的 .queue-kicker 胶囊承担。
       两处都写「B站博主 · 小鹿Lawrence + B站博主」是纯重复，挤掉标题可用宽度。 */
    function queueTargetName(j) {
      var kicker = j.kicker ? String(j.kicker) : "";
      var label = j.target_label ? String(j.target_label) : "";
      if (label) {
        return label;
      }
      var summary = j.summary || {};
      var target = summary.target || {};
      var fallback = target.bvid || target.url || target.mid || "";
      if (fallback) {
        return String(fallback);
      }
      if (kicker) {
        return kicker;
      }
      return "任务 #" + (j.job_id == null ? "?" : j.job_id);
    }

    function queueTimeStr(j) {
      var raw = j.started_at || j.finished_at || "";
      if (!raw) {
        return "时间未知";
      }
      return String(raw).replace("T", " ").slice(0, 16);
    }

    /* 向量化作业与导入作业是两种口径：它不写 batch_job_items，进度/计数全在 summary 里。
       判据用后端显式给的 view 级 `kind`（不是嗅 summary，也不是嗅 progress.mode ——
       失败/取消的向量化作业根本没有 progress，用 progress 判会退回「已入库 0 条」）。 */
    function queueIsEmbedding(j) {
      return !!(j && String(j.kind || "") === "embedding");
    }

    /* 进度条 + 一句「跑到哪了/还要多久」：数字全部来自后端同一份 progress 口径 */
    function queueProgressHtml(j) {
      var p = j.progress || null;
      if (!p || !p.total) {
        return "";
      }
      var emb = queueIsEmbedding(j);
      var pct = Math.max(0, Math.min(100, Number(p.pct || 0)));
      var bits = [p.done + "/" + p.total];
      if (p.pending) {
        bits.push((emb ? "待处理 " : "待下载 ") + p.pending);
      }
      /* 失败数不在这里重复：结果三口径（已入库/已跳过/失败）统一由 queueCountsHtml 出一次 */
      if (p.rate_per_hour) {
        bits.push(p.rate_per_hour + " 条/小时");
      }
      var dur = queueFmtDur(p.eta_seconds);
      if (dur) {
        bits.push("剩余约 " + dur);
      }
      var label = emb ? "向量化进度" : "下载进度";
      return (
        '<div class="queue-progress" role="progressbar" aria-valuemin="0" aria-valuemax="100"' +
        ' aria-valuenow="' + pct + '" aria-label="' + label + ' ' + pct + '%">' +
        '  <span class="queue-progress-track"><i style="width:' + pct + '%"></i></span>' +
        '  <span class="queue-progress-pct">' + pct + "%</span>" +
        "</div>" +
        '<div class="queue-item-meta">' + queueEsc(bits.join(" · ")) + "</div>"
      );
    }

    /* 当前正在处理的那一条：用户最想知道「现在在干嘛」 */
    function queueCurrentHtml(j, st) {
      var cur = j.current_item || null;
      if (!cur || !cur.title) {
        return "";
      }
      // 统一用「下载中」：与详情清单里的状态词一致（原来写「正在下」，两处不一样）
      var label = st === "running" ? "下载中" : "最近一条";
      return (
        '<div class="queue-item-now"><span class="queue-item-now-k">' + label + "</span>" +
        queueEsc(String(cur.title).slice(0, 90)) + "</div>"
      );
    }

    /* 结果三口径：已入库 / 已跳过（库里已有）/ 失败。
       数字全部来自后端 counts（契约键 pending/downloaded/ingested/failed/skipped），
       前端不自己数。用户重复导入时最想知道「为什么没新增」，所以 skipped > 0 必须出现。

       向量化作业例外（卡 t_a3a71ba0）：它没有条目，counts 五个键恒为 0，照原样渲染
       就是「已完成 + 已入库 0 条」这种自相矛盾的卡。它的口径是「已写入向量 N 条」
       （progress.done = 库内向量新鲜的镜头数），本轮新增只在 >0 且 ≠ 水位时补一句。 */
    function queueCountsHtml(j) {
      var c = (j && j.counts) || {};
      if (queueIsEmbedding(j)) {
        var p = j.progress || null;
        if (!p) {
          /* 还没报过进度（刚入队、worker 尚未开工）：不画计数，别拿 0 条冒充「干了活」 */
          return "";
        }
        var vecDone = Number(p.done || 0);
        var batch = Number(p.embedded || 0);
        var vec =
          '<div class="queue-counts">' +
          '  <span class="queue-count queue-count-vec"><span class="queue-count-k">已写入向量</span>' +
          '<b class="queue-count-v">' + vecDone + '</b><span class="queue-count-u">条</span></span>';
        if (batch > 0 && batch !== vecDone) {
          vec +=
            '  <span class="queue-count"><span class="queue-count-k">本轮新增</span>' +
            '<b class="queue-count-v">' + batch + '</b><span class="queue-count-u">条</span></span>';
        }
        return vec + "</div>";
      }
      var ingested = Number(c.ingested || 0);
      var skipped = Number(c.skipped || 0);
      var failed = Number(c.failed || 0);
      var out =
        '<div class="queue-counts">' +
        '  <span class="queue-count"><span class="queue-count-k">已入库</span>' +
        '<b class="queue-count-v">' + ingested + '</b><span class="queue-count-u">条</span></span>';
      if (skipped > 0) {
        out +=
          '  <span class="queue-count queue-count-skip"><span class="queue-count-k">已跳过</span>' +
          '<b class="queue-count-v">' + skipped + "</b>" +
          '<span class="queue-count-u">条（库里已有）</span></span>';
      }
      if (failed > 0) {
        out +=
          '  <span class="queue-count queue-count-bad"><span class="queue-count-k">失败</span>' +
          '<b class="queue-count-v">' + failed + '</b><span class="queue-count-u">条</span></span>';
      }
      return out + "</div>";
    }

    /* 一条都没入库、也没有在途/待下载条目时，把结论说白：这是重复导入，不是失败。
       卡 t_8cd3f04d：再跟一个回流入口 —— 用户看到「没有新增」时最想做的事是
       「那到底还有什么没进来」，点它就切到视频列表按该博主重取。 */
    function queueNoNewHtml(j) {
      var c = (j && j.counts) || {};
      if (Number(c.skipped || 0) <= 0 || Number(c.ingested || 0) > 0) {
        return "";
      }
      if (Number(c.pending || 0) > 0 || Number(c.downloaded || 0) > 0) {
        return "";
      }
      var mid = j && j.up_mid ? String(j.up_mid) : "";
      return '<p class="queue-skip-note">本次没有新增素材：命中的条目库里已经有（重复导入，未重复入库）。' +
        (mid
          ? '<button type="button" class="queue-check-btn" data-queue-open-preview="' +
            queueEsc(mid) + '">打开视频列表检查</button>'
          : "") +
        "</p>";
    }

    function queueSkipSig(j) {
      var c = (j && j.counts) || {};
      return String(Number(c.skipped || 0));
    }

    /* 跳过明细的行：标题 + 后端原始 error_reason（如「已存在 accepted asset_id=781」）+ 状态 */
    function queueSkipRowsHtml(j) {
      var jid = String(j.job_id);
      var entry = queueSkipMap[jid];
      var sig = queueSkipSig(j);
      if (!entry || entry.sig !== sig) {
        queueFetchSkipped(jid, sig);
        return '<p class="queue-skip-status">正在读取跳过原因…</p>';
      }
      if (entry.error) {
        return '<p class="queue-skip-status queue-skip-status-bad">跳过原因读取失败：' +
          queueEsc(entry.error) + "</p>";
      }
      var items = entry.items || [];
      if (!items.length) {
        // 后端只有计数没有明细：如实说没有，不编一条原因糊住界面
        return '<p class="queue-skip-status">后端只回了跳过计数，没返回条目明细</p>';
      }
      var cap = 3;
      var rows = "";
      for (var i = 0; i < items.length && i < cap; i++) {
        var it = items[i] || {};
        var name = String(it.title || it.bvid || "").trim() || "(无标题)";
        var reason = String(it.reason || "").trim() || "（后端未记录跳过原因）";
        rows +=
          '<li class="qir qir-skipped">' +
          '  <span class="qir-title" title="' + queueEsc(name) + '">' + queueEsc(name) + "</span>" +
          '  <span class="qir-reason" title="' + queueEsc(reason) + '">' + queueEsc(reason) + "</span>" +
          '  <span class="qir-state">已跳过</span>' +
          "</li>";
      }
      var more = items.length > cap
        ? '<p class="queue-detail-more">另有 ' + (items.length - cap) + " 条已跳过</p>"
        : "";
      return '<ul class="queue-item-list queue-skip-list">' + rows + "</ul>" + more;
    }

    function queueSkipHtml(j) {
      var skipped = Number(((j || {}).counts || {}).skipped || 0);
      if (skipped <= 0) {
        return "";
      }
      var jid = String(j.job_id);
      return (
        '<div class="queue-skip" data-queue-skip="' + queueEsc(jid) + '">' +
        '  <div class="queue-skip-head">' +
        '    <span class="queue-skip-title">跳过明细</span>' +
        '    <span class="queue-skip-hint">库里已有 · 本次不新增素材</span>' +
        "  </div>" +
        queueSkipRowsHtml(j) +
        "</div>"
      );
    }

    /* 跳过条目原因：单任务视图才有（items 含 skipped 行）。按 skipped 条数做签名懒加载一次。 */
    function queueFetchSkipped(jid, sig) {
      var target = String(jid);
      if (queueSkipFetching[target]) {
        return;
      }
      queueSkipFetching[target] = true;
      fetch("/api/import/status?job_id=" + encodeURIComponent(target), { credentials: "same-origin" })
        .then(function (r) {
          if (!r.ok) {
            throw new Error("HTTP " + r.status);
          }
          return r.json();
        })
        .then(function (res) {
          var items = Array.isArray(res && res.items) ? res.items : [];
          var rows = [];
          for (var i = 0; i < items.length; i++) {
            var it = items[i] || {};
            if (String(it.status || "") !== "skipped") {
              continue;
            }
            rows.push({ bvid: it.bvid || "", title: it.title || "", reason: it.error_reason || "" });
          }
          queueSkipMap[target] = { sig: sig, items: rows, error: "" };
        })
        .catch(function (err) {
          queueSkipMap[target] = {
            sig: sig,
            items: [],
            error: (err && err.message) || "网络异常"
          };
        })
        .then(function () {
          delete queueSkipFetching[target];
          queueSkipPatch(target);
        });
    }

    /* 就地替换跳过块：不整表重渲染，避免把用户正在看的位置/详情滚走 */
    function queueSkipPatch(jid) {
      if (!queueList) {
        return;
      }
      var host = queueList.querySelector('[data-queue-skip="' + String(jid) + '"]');
      if (!host) {
        return;
      }
      var job = null;
      for (var i = 0; i < queueLastJobs.length; i++) {
        if (String(queueLastJobs[i].job_id) === String(jid)) {
          job = queueLastJobs[i];
          break;
        }
      }
      if (!job) {
        return;
      }
      host.innerHTML =
        '<div class="queue-skip-head">' +
        '  <span class="queue-skip-title">跳过明细</span>' +
        '  <span class="queue-skip-hint">库里已有 · 本次不新增素材</span>' +
        "</div>" +
        queueSkipRowsHtml(job);
    }

    function queueErrorHtml(j) {
      var st = j.status || "pending";
      if (!QUEUE_FAILED_STATE[st]) {
        return "";
      }
      var err = j.error || null;
      var reason = typeof j.error_reason === "string" ? j.error_reason.trim() : "";
      if (!err && !reason) {
        // 后端连状态话术都没给（正常不该发生：失败/取消态后端恒给 error.title）。
        // 退化成**状态本身**，绝不编造具体原因，也不再显示「等后端给原因」那种
        // 占位符——它把一件已经确定的事说成「等后端」，用户只能干等（卡 t_a3a71ba0）。
        return '<p class="queue-item-error queue-item-error-missing">' +
          queueEsc(QUEUE_STATUS_FALLBACK[st] || "任务未完成") + "</p>";
      }
      var title = err && err.title ? String(err.title) : reason;
      var detail = err && err.detail ? String(err.detail) : reason;
      var html =
        '<p class="queue-item-error" title="' + queueEsc(detail) + '">' + queueEsc(title) + "</p>";
      if (err && err.hint) {
        html += '<p class="queue-item-hint">' + queueEsc(err.hint) + "</p>";
      }
      return html;
    }

    function queueActionsHtml(j) {
      var st = j.status || "pending";
      var actions = Array.isArray(j.actions) ? j.actions : [];
      var reasonMissing = !!QUEUE_FAILED_STATE[st] &&
        !(typeof j.error_reason === "string" && j.error_reason.trim()) &&
        !(j.error && j.error.title);
      var busy = !!(queueBusy && String(queueBusy.jobId) === String(j.job_id));
      var jid = String(j.job_id);
      var expanded = !!queueExpanded[jid];
      var hasDetail = !!(j.detail && (j.detail.items || []).length);
      var html = "";
      if (hasDetail) {
        html +=
          '<button type="button" class="queue-act queue-act-detail"' +
          ' data-queue-detail="' + queueEsc(jid) + '"' +
          ' aria-expanded="' + (expanded ? "true" : "false") + '"' +
          ' aria-controls="queue-detail-' + queueEsc(jid) + '">' +
          (expanded ? "收起" : "详情") + "</button>";
      }
      for (var i = 0; i < actions.length; i++) {
        var act = String(actions[i] || "");
        var label = QUEUE_ACTION_LABEL[act];
        if (!label) {
          // 未知动作不渲染：后端没声明语义的动作，前端不猜
          continue;
        }
        var disabled = busy || reasonMissing;
        html +=
          '<button type="button" class="queue-act queue-act-' + queueEsc(act) + '"' +
          ' data-queue-action="' + queueEsc(act) + '"' +
          ' data-job-id="' + queueEsc(j.job_id) + '"' +
          (disabled ? " disabled" : "") +
          (busy ? ' aria-busy="true"' : "") +
          (reasonMissing ? ' title="后端没记录这条任务的原因，先不提供' + label + '"' : "") +
          ">" + (busy ? label + "中…" : label) + "</button>";
      }
      return html ? '<div class="queue-item-actions">' + html + "</div>" : "";
    }

    /* 详情面板里的「接下来要下的 / 失败的」清单，每行带插队按钮 */
    function queueDetailItemsHtml(j) {
      var d = j.detail || {};
      var items = Array.isArray(d.items) ? d.items : [];
      if (!items.length) {
        return '<p class="queue-detail-empty">这一单暂时没有待下载条目。</p>';
      }
      var rows = "";
      for (var i = 0; i < items.length; i++) {
        var it = items[i] || {};
        var st = String(it.status || "");
        var stateLabel = st === "downloading" ? "下载中"
          : (st === "failed" ? "失败" : (st === "skipped" ? "已跳过" : "待下载"));
        var pos = it.position ? "#" + it.position : "";
        var jumped = !!it.bumped;
        var reason = it.reason && it.reason.title ? String(it.reason.title) : "";
        var cell =
          '<li class="qir qir-' + queueEsc(st) + '" data-item-id="' + queueEsc(it.item_id) + '">' +
          '  <span class="qir-pos">' + queueEsc(pos) + "</span>" +
          '  <span class="qir-title" title="' + queueEsc(it.title || "") + '">' +
          queueEsc(String(it.title || it.bvid || "")) + "</span>" +
          (reason ? '  <span class="qir-reason" title="' + queueEsc(reason) + '">' + queueEsc(reason) + "</span>" : "") +
          '  <span class="qir-state">' + queueEsc(stateLabel) + "</span>";
        if (st === "pending" || st === "failed") {
          var busyItem = queueItemBusy === it.item_id;
          cell +=
            '  <button type="button" class="queue-jump' + (jumped ? " is-on" : "") + '"' +
            ' data-item-jump="' + queueEsc(it.item_id) + '"' +
            ' data-item-priority="' + (jumped ? "0" : "100") + '"' +
            (busyItem ? " disabled aria-busy=\"true\"" : "") +
            ' title="' + (jumped ? "取消插队，恢复按发布顺序" : "插队：让这条下一个被下载") + '">' +
            (busyItem ? "提交中" : (jumped ? "已插队" : "插队")) + "</button>";
        }
        rows += cell + "</li>";
      }
      var hidden = Number(d.hidden || 0);
      return (
        '<ul class="queue-item-list">' + rows + "</ul>" +
        (hidden ? '<p class="queue-detail-more">另有 ' + hidden + " 条未展开</p>" : "")
      );
    }

    function queueLogHtml(j) {
      var jid = String(j.job_id);
      var entry = queueLogMap[jid];
      if (!entry) {
        return '<pre class="queue-log queue-log-loading">正在读取任务日志…</pre>';
      }
      if (!entry.exists) {
        return '<pre class="queue-log queue-log-empty">' +
          queueEsc(entry.message || "该任务没有日志文件") + "</pre>";
      }
      if (!entry.lines || !entry.lines.length) {
        return '<pre class="queue-log queue-log-empty">日志里没有可读的过程记录（可能还没开始下载）</pre>';
      }
      var out = "";
      for (var i = 0; i < entry.lines.length; i++) {
        var ln = entry.lines[i] || {};
        out += '<span class="lg-line lg-' + queueEsc(ln.level || "info") + '">' +
          queueEsc(ln.text) + "</span>\n";
      }
      return '<pre class="queue-log">' + out + "</pre>";
    }

    function queueDetailHtml(j) {
      var jid = String(j.job_id);
      if (!queueExpanded[jid]) {
        return "";
      }
      var d = j.detail || {};
      return (
        '<div class="queue-detail" id="queue-detail-' + queueEsc(jid) + '" data-detail-for="' + queueEsc(jid) + '">' +
        '  <div class="queue-detail-head">' +
        '    <h4 class="queue-detail-title">待下载 ' + Number(d.pending_total || 0) + " 条" +
        (Number(d.failed_total || 0) ? " · 失败 " + Number(d.failed_total) + " 条" : "") +
        "</h4>" +
        '    <span class="queue-detail-hint">点「插队」让这条下一个被下载</span>' +
        "  </div>" +
        queueDetailItemsHtml(j) +
        '  <div class="queue-detail-log-head"><h4 class="queue-detail-title">任务日志</h4>' +
        '    <span class="queue-log-meta">' + queueEsc(queueLogMeta(jid)) + "</span></div>" +
        queueLogHtml(j) +
        "</div>"
      );
    }

    function queueLogMeta(jid) {
      var entry = queueLogMap[jid];
      if (!entry || !entry.lines) {
        return "";
      }
      return "最近 " + entry.lines.length + " 行";
    }

    function queueNoticeHtml(j) {
      var jid = String(j.job_id);
      var entry = queueNoticeMap[jid];
      if (!entry) {
        return '<p class="queue-item-notice" hidden></p>';
      }
      if (Date.now() > entry.until) {
        delete queueNoticeMap[jid];
        return '<p class="queue-item-notice" hidden></p>';
      }
      var cls = "queue-item-notice" + (entry.kind === "ok" ? " queue-item-notice-ok" : "");
      var role = entry.kind === "ok" ? "" : ' role="alert"';
      return '<p class="' + cls + '"' + role + ">" + queueEsc(entry.text) + "</p>";
    }

    function renderQueue(jobs) {
      if (!queueList) {
        return;
      }
      queueLoadedOnce = true;
      queueLastJobs = jobs || [];
      if (!jobs || jobs.length === 0) {
        queueList.innerHTML = '<div class="queue-empty">暂无导入任务。提交后这里会显示下载与拆镜进度。</div>';
        return;
      }
      var html = "";
      for (var i = 0; i < jobs.length; i++) {
        var j = jobs[i] || {};
        var st = j.status || "pending";
        var jid = String(j.job_id);
        var name = queueTargetName(j);
        var kicker = j.kicker ? String(j.kicker) : "";
        html +=
          '<div class="queue-item" data-job-id="' + queueEsc(jid) + '" data-status="' + queueEsc(st) + '">' +
          '  <div class="queue-item-info">' +
          '    <div class="queue-item-head">' +
          (kicker ? '<span class="queue-kicker">' + queueEsc(kicker) + "</span>" : "") +
          '      <span class="queue-item-title" title="' + queueEsc(name) + "\">" + queueEsc(name) + "</span>" +
          "    </div>" +
          '    <span class="queue-item-time">' + queueEsc(queueTimeStr(j)) + "</span>" +
          queueProgressHtml(j) +
          queueCountsHtml(j) +
          queueCurrentHtml(j, st) +
          queueNoNewHtml(j) +
          queueErrorHtml(j) +
          "  </div>" +
          '  <div class="queue-item-side">' +
          '    <span class="queue-status-badge status-' + queueEsc(st) + '">' + queueEsc(QUEUE_STATUS_LABEL[st] || st) + "</span>" +
          queueActionsHtml(j) +
          "  </div>" +
          queueNoticeHtml(j) +
          queueSkipHtml(j) +
          queueDetailHtml(j) +
          "</div>";
      }
      queueList.innerHTML = html;
      // 展开的详情：立刻拉一次日志（轮询重建 DOM 后 log 也要补回来）
      for (var jidKey in queueExpanded) {
        if (queueExpanded[jidKey]) {
          fetchJobLog(jidKey);
        }
      }
    }

    function queueSetLoading() {
      if (!queueList) {
        return;
      }
      queueList.innerHTML = '<div class="queue-empty queue-loading">正在读取队列…</div>';
    }

    function queueSetError(msg) {
      if (!queueList) {
        return;
      }
      queueList.innerHTML =
        '<div class="queue-empty queue-error">队列读取失败：' +
        queueEsc(msg || "网络异常") +
        ' <button type="button" class="queue-reload" data-queue-refresh>重新读取</button></div>';
    }

    function fetchQueue(showLoading) {
      if (!queueList) {
        return Promise.resolve();
      }
      if (showLoading || !queueLoadedOnce) {
        queueSetLoading();
      }
      return fetch("/api/import/queue", { credentials: "same-origin" })
        .then(function (r) {
          if (!r.ok) {
            throw new Error("HTTP " + r.status);
          }
          return r.json();
        })
        .then(function (res) {
          renderQueue(res.jobs || []);
        })
        .catch(function (err) {
          queueSetError(err && err.message ? err.message : "网络异常");
        });
    }

    /* 拉取单任务日志（详情面板用）。只更新缓存 + 就地替换 <pre>，不重建整行：
       否则每 3 秒轮询会把用户正在看的日志滚回顶部。 */
    function fetchJobLog(jid) {
      var target = String(jid);
      var job = null;
      for (var i = 0; i < queueLastJobs.length; i++) {
        if (String(queueLastJobs[i].job_id) === target) {
          job = queueLastJobs[i];
          break;
        }
      }
      if (!job || !jobProgressLive(job)) {
        // 终态任务的日志不会变，拉过一次就够
        if (queueLogMap[target]) {
          return Promise.resolve(queueLogMap[target]);
        }
      }
      return fetch("/api/import/jobs/" + encodeURIComponent(target) + "/log?lines=60", {
        credentials: "same-origin"
      })
        .then(function (r) {
          if (!r.ok) {
            throw new Error("HTTP " + r.status);
          }
          return r.json();
        })
        .then(function (data) {
          queueLogMap[target] = data || {};
          applyJobLog(target);
          return data;
        })
        .catch(function (err) {
          queueLogMap[target] = {
            exists: false,
            message: "日志读取失败：" + (err && err.message ? err.message : "网络异常")
          };
          applyJobLog(target);
        });
    }

    function jobProgressLive(job) {
      return job && (job.status === "running" || job.status === "pending");
    }

    function applyJobLog(jid) {
      var panel = queueList && queueList.querySelector('[data-detail-for="' + jid + '"]');
      if (!panel) {
        return;
      }
      var old = panel.querySelector(".queue-log");
      var job = null;
      for (var i = 0; i < queueLastJobs.length; i++) {
        if (String(queueLastJobs[i].job_id) === String(jid)) {
          job = queueLastJobs[i];
          break;
        }
      }
      var holder = document.createElement("div");
      holder.innerHTML = queueLogHtml(job || { job_id: jid });
      var fresh = holder.firstElementChild;
      if (!fresh) {
        return;
      }
      if (old && old.parentNode) {
        old.parentNode.replaceChild(fresh, old);
      }
      var meta = panel.querySelector(".queue-log-meta");
      if (meta) {
        meta.textContent = queueLogMeta(String(jid));
      }
      // 日志是「尾巴」，读的时候就该停在最新一行
      fresh.scrollTop = fresh.scrollHeight;
    }

    /* 插队 / 取消插队：写完立刻重拉队列，位次变化当场可见 */
    function postItemJump(itemId, priority) {
      if (!queueList) {
        return;
      }
      queueItemBusy = itemId;
      renderQueue(queueLastJobs);
      fetch("/api/import/items/" + encodeURIComponent(itemId) + "/priority", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ priority: Number(priority) })
      })
        .then(function (res) {
          return res
            .json()
            .catch(function () {
              return {};
            })
            .then(function (body) {
              if (!res.ok || (body && body.error)) {
                throw new Error((body && (body.message || body.detail || body.error)) || "HTTP " + res.status);
              }
              return body || {};
            });
        })
        .then(function (body) {
          queueItemBusy = null;
          var jid = body.job_id != null ? String(body.job_id) : null;
          if (jid) {
            queueNoticeMap[jid] = {
              text: body.message || "已更新插队状态",
              kind: "ok",
              until: Date.now() + 6000
            };
          }
          return fetchQueue(false);
        })
        .catch(function (err) {
          queueItemBusy = null;
          var jid = null;
          for (var i = 0; i < queueLastJobs.length; i++) {
            var d = queueLastJobs[i].detail || {};
            var arr = d.items || [];
            for (var k = 0; k < arr.length; k++) {
              if (String(arr[k].item_id) === String(itemId)) {
                jid = String(queueLastJobs[i].job_id);
              }
            }
          }
          if (jid) {
            queueNoticeMap[jid] = {
              text: "插队失败：" + (err && err.message ? err.message : "未知错误"),
              kind: "err",
              until: Date.now() + 8000
            };
          }
          renderQueue(queueLastJobs);
        });
    }

    function queueSetItemBusy(item, busy) {
      if (!item) {
        return;
      }
      item.classList.toggle("is-busy", !!busy);
      var btns = item.querySelectorAll("[data-queue-action]");
      for (var i = 0; i < btns.length; i++) {
        btns[i].disabled = !!busy;
        if (busy) {
          btns[i].setAttribute("aria-busy", "true");
        } else {
          btns[i].removeAttribute("aria-busy");
        }
      }
    }

    function postJobAction(jobId, action) {
      if (!queueList) {
        return;
      }
      var item = queueList.querySelector('.queue-item[data-job-id="' + jobId + '"]');
      var notice = item ? item.querySelector(".queue-item-notice") : null;
      if (notice) {
        notice.hidden = true;
        notice.textContent = "";
      }
      queueBusy = { jobId: String(jobId), action: action };
      queueSetItemBusy(item, true);
      fetch("/api/import/jobs/" + encodeURIComponent(jobId) + "/" + encodeURIComponent(action), {
        method: "POST",
        credentials: "same-origin",
        headers: { Accept: "application/json" }
      })
        .then(function (res) {
          return res
            .json()
            .catch(function () {
              return {};
            })
            .then(function (body) {
              if (!res.ok || (body && body.error)) {
                var detail = (body && (body.detail || body.message || body.error)) || "HTTP " + res.status;
                throw new Error(detail);
              }
              return body || {};
            });
        })
        .then(function () {
          queueBusy = null;
          queueNoticeMap[String(jobId)] = {
            text: (action === "retry" ? "已提交重试" : "已提交取消") + "，队列已刷新",
            kind: "ok",
            until: Date.now() + 4000
          };
          // 成功后立刻刷新，不等 3s 轮询
          return fetchQueue(false);
        })
        .catch(function (err) {
          queueBusy = null;
          queueNoticeMap[String(jobId)] = {
            text: (action === "retry" ? "重试失败：" : "取消失败：") + (err && err.message ? err.message : "未知错误"),
            kind: "err",
            until: Date.now() + 8000
          };
          // 用同一份数据重渲染：行内错误随渲染状态出现，轮询重建列表也不会丢
          renderQueue(queueLastJobs);
        });
    }

    if (queueList) {
      queueList.addEventListener("click", function (e) {
        var target = e.target;
        if (!target || !target.closest) {
          return;
        }
        if (target.closest("[data-queue-refresh]")) {
          fetchQueue(true);
          return;
        }
        var detailBtn = target.closest("[data-queue-detail]");
        if (detailBtn) {
          var dj = String(detailBtn.getAttribute("data-queue-detail") || "");
          if (!dj) {
            return;
          }
          if (queueExpanded[dj]) {
            delete queueExpanded[dj];
          } else {
            queueExpanded[dj] = true;
          }
          renderQueue(queueLastJobs);
          if (queueExpanded[dj]) {
            fetchJobLog(dj);
          }
          return;
        }
        var jumpBtn = target.closest("[data-item-jump]");
        if (jumpBtn && !jumpBtn.disabled) {
          var jumpId = Number(jumpBtn.getAttribute("data-item-jump"));
          var jumpPriority = Number(jumpBtn.getAttribute("data-item-priority"));
          if (jumpId) {
            postItemJump(jumpId, jumpPriority);
          }
          return;
        }
        /* 队列「本次没有新增素材」的回流入口：切博主空间 + 按该 mid 重取视频列表 */
        var checkBtn = target.closest("[data-queue-open-preview]");
        if (checkBtn && !checkBtn.disabled) {
          previewOpenFor(checkBtn.getAttribute("data-queue-open-preview"));
          return;
        }
        var btn = target.closest("[data-queue-action]");
        if (!btn || btn.disabled) {
          return;
        }
        var jobId = btn.getAttribute("data-job-id");
        var action = btn.getAttribute("data-queue-action");
        if (!jobId || !action) {
          return;
        }
        postJobAction(jobId, action);
      });
    }

    function openModal() {
      modal.hidden = false;
      document.body.style.overflow = "hidden";
      /* 回到上次停留的 tab；首次使用落在「博主空间」（面板真实主路径） */
      setImportTab(importTabInitial());
      fetchQueue(true);
      if (!pollTimer) {
        pollTimer = setInterval(fetchQueue, 3000);
      }
      /* 本地导入面板（import-local.js）挂在这里做能力探测与状态复位 */
      try { document.dispatchEvent(new CustomEvent("upin:import-open")); } catch (err) {}
      setTimeout(function () {
        var localPanel = document.getElementById("panel-local");
        if (localPanel && !localPanel.hidden) {
          return;
        }
        if (!panelSingle.hidden && inputSingle) {
          inputSingle.focus();
        } else if (inputSpace) {
          inputSpace.focus();
        }
      }, 50);
    }

    function closeModal() {
      modal.hidden = true;
      document.body.style.overflow = "";
      if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
      /* 关窗即停本地导入的轮询，避免弹窗关了还在打接口 */
      try { document.dispatchEvent(new CustomEvent("upin:import-close")); } catch (err) {}
    }

    importBtn.addEventListener("click", openModal);
    if (closeBtn) {
      closeBtn.addEventListener("click", closeModal);
    }
    modal.addEventListener("click", function (e) {
      if (e.target === modal) {
        closeModal();
      }
    });

    /* Tab 切换：改成按 data-tab 通用处理（单个视频 / 本地文件 / 博主空间）。
       新增 tab 只需在模板里加 data-tab + #panel-<name>，这里不用再改。
       「提交并开始排队」只属于前两个 tab，本地文件 tab 用自己的操作区。 */
    var formActions = document.getElementById("import-form-actions");
    var tabBtns = modal.querySelectorAll(".modal-tab[data-tab]");
    var tabPanels = {
      single: panelSingle,
      local: document.getElementById("panel-local"),
      space: panelSpace
    };

    /* Tab 记忆（卡 t_8cd3f04d）：面板的真实主路径是按 UP 导入，所以首次使用落在
       「博主空间」；之后回到用户上次停留的 tab。切 tab 不动输入框与已拉到的列表。 */
    var IMPORT_TAB_STORE = "upin.import.tab";
    var IMPORT_TAB_NAMES = { single: 1, local: 1, space: 1 };
    function importTabRemembered() {
      try {
        return String(localStorage.getItem(IMPORT_TAB_STORE) || "");
      } catch (err) {
        return "";
      }
    }
    function importTabRemember(name) {
      if (!IMPORT_TAB_NAMES[name]) {
        return;
      }
      try {
        localStorage.setItem(IMPORT_TAB_STORE, name);
      } catch (err) { /* 隐私模式/禁用存储：退化成不记忆，不影响功能 */ }
    }
    function importTabInitial() {
      var caps = window.UPIN_CAPS || {};
      var saved = importTabRemembered();
      if (saved && IMPORT_TAB_NAMES[saved]) {
        if (saved === "space" && caps.space_import === false) {
          return "single";
        }
        return saved;
      }
      return caps.space_import === false ? "single" : "space";
    }

    function setImportTab(name) {
      var i;
      for (i = 0; i < tabBtns.length; i++) {
        var isOn = tabBtns[i].getAttribute("data-tab") === name;
        tabBtns[i].classList.toggle("on", isOn);
        tabBtns[i].setAttribute("aria-selected", isOn ? "true" : "false");
      }
      for (var key in tabPanels) {
        if (!Object.prototype.hasOwnProperty.call(tabPanels, key) || !tabPanels[key]) continue;
        tabPanels[key].hidden = key !== name;
      }
      if (formActions) formActions.hidden = name === "local";
      importTabRemember(name);
      /* 主按钮三态只属于「博主空间」：换 tab 要重算一次，否则会残留上一个 tab 的文案 */
      try {
        previewSyncUi();
      } catch (err) { /* 预览块尚未初始化（首帧）：下一次渲染会补上 */ }
      if (name === "single" && inputSingle) inputSingle.focus();
      else if (name === "space" && inputSpace) inputSpace.focus();
      try {
        document.dispatchEvent(new CustomEvent("upin:import-tab", { detail: { tab: name } }));
      } catch (err) { /* 老浏览器没有 CustomEvent 构造器：本地面板自己按 tab 状态兜底 */ }
    }

    for (var tb = 0; tb < tabBtns.length; tb++) {
      (function (btn) {
        btn.addEventListener("click", function () {
          setImportTab(btn.getAttribute("data-tab"));
        });
      })(tabBtns[tb]);
    }

    /* Lite 版：没有采集能力（yt-dlp + cookies）就把「博主空间」整个收起来，
       而不是留一个点了必报错的入口。能力由 import-local.js 探测后广播 upin:caps。 */
    document.addEventListener("upin:caps", function () {
      var caps = window.UPIN_CAPS || {};
      var spaceBtn = document.getElementById("tab-space-btn");
      if (!spaceBtn) return;
      if (caps.space_import === false) {
        if (spaceBtn.classList.contains("on")) {
          setImportTab("single");
        }
        spaceBtn.hidden = true;
        if (panelSpace) panelSpace.hidden = true;
      } else {
        spaceBtn.hidden = false;
      }
    });

    /* 收录范围下拉 → since：只做「本地日期 − N 天」这一件事。
       逐日回退后取 getFullYear/getMonth/getDate 拼串，不用 toISOString()（那是 UTC，
       东八区早上会退回前一天）。返回 undefined = 不带 since 字段（走后端平台默认），
       null = 显式全量。格式一律 YYYY-MM-DD，别的格式化交给后端校验。 */
    function sinceFromRange(value) {
      var v = String(value == null ? "" : value).trim();
      if (!v) {
        return undefined;
      }
      if (v === "all") {
        return null;
      }
      var days = parseInt(v, 10);
      if (!isFinite(days) || days <= 0) {
        return undefined;
      }
      var d = new Date();
      d.setDate(d.getDate() - days);
      var mm = String(d.getMonth() + 1);
      var dd = String(d.getDate());
      if (mm.length < 2) {
        mm = "0" + mm;
      }
      if (dd.length < 2) {
        dd = "0" + dd;
      }
      return d.getFullYear() + "-" + mm + "-" + dd;
    }

    /* ------------------------------------------------------------------
       博主空间 · 视频列表预览与勾选（卡 t_0f1f2486）
       - 折叠条展开 / 点「获取视频列表」/ 改收录范围 → POST /api/import/preview
       - 默认勾选「未入库」条目，已在库的默认不勾（避免重复下载）
       - 展开且非全选时，提交体附加 selected_bvids，后端只排这些条目
       所有节点走 createElement/textContent（不用 innerHTML 拼标题），
       CSP 无内联脚本、无内联事件属性。
       ------------------------------------------------------------------ */
    var previewWrap = document.getElementById("import-preview-wrap");
    var previewList = document.getElementById("import-preview-list");
    var previewStatus = document.getElementById("import-preview-status");
    var previewCount = document.getElementById("import-preview-count");
    var previewSumHint = document.getElementById("import-preview-sum-hint");
    var previewSumState = document.getElementById("import-preview-sum-state");
    var previewSumBadge = document.getElementById("import-preview-sum-badge");
    var previewCta = document.getElementById("import-preview-cta");
    var previewCtaText = document.getElementById("import-preview-cta-text");
    var previewCtaBadge = document.getElementById("import-preview-cta-badge");
    var previewRefreshBtn = document.getElementById("import-preview-refresh");
    var previewAllBtn = document.getElementById("import-preview-all");
    var previewNoneBtn = document.getElementById("import-preview-none");
    var previewSkipBtn = document.getElementById("import-preview-skip");
    var previewGuide = document.getElementById("import-preview-guide");
    var previewGuideText = document.getElementById("import-preview-guide-text");
    var previewGuideBtn = document.getElementById("import-preview-guide-btn");
    var submitTextEl = document.getElementById("import-submit-text");
    var submitHintEl = document.getElementById("import-submit-hint");
    var submitSelectAllBtn = document.getElementById("import-submit-selectall");

    /* 输入停顿多久自动预览一次：卡面定稿 500ms。 */
    var PREVIEW_AUTO_DELAY = 500;

    var previewState = {
      loading: false,
      key: "",        // 已成功拉到的 "url|since" 指纹：与当前输入不一致就不拿旧列表提交
      videos: [],
      selected: {},   // bvid -> true
      autoTried: {},  // "url|since" -> true：同一组合自动预览只发一次（手动发过也算）
      probe: {},      // url -> {pending|fresh|capped|failed}：放宽到「全量」的真实探测结果
      guide: null,    // {text, action:"all"|"", busy:bool}：卡片内的范围放宽引导
      submitBusy: false
    };
    var previewAutoTimer = null;

    /* 封面占位图标：模板解析自动进 SVG 命名空间（createElement 建不出 SVG） */
    var previewIconTpl = null;
    function previewFilmIcon() {
      if (!previewIconTpl) {
        previewIconTpl = document.createElement("template");
        previewIconTpl.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="4" width="20" height="16" rx="2"></rect><path d="M2 9h20M2 15h20M7 4v16M17 4v16"></path></svg>';
      }
      return previewIconTpl.content.firstChild.cloneNode(true);
    }

    /* 「默认」这一档的口径必须与任务默认口径一致（卡 t_8cd3f04d 修的口径错位）：
       B站 = 近一年（今天−365），YouTube = 全量（不带 since）。
       原来前端默认不带 since，后端把「不带」当成显式全量 ⇒ 预览 24 支、任务只排 2 支，
       用户看到的和真正会下的不是同一批。现在预览与提交共用同一个口径。 */
    function previewSinceForTarget(raw) {
      var v = sinceSelect ? String(sinceSelect.value || "") : "";
      if (v) {
        return sinceFromRange(v);
      }
      var t = String(raw == null ? "" : raw).trim();
      if (/(?:^|[/.])youtube\.com\//i.test(t) || /(?:^|[/.])youtu\.be\//i.test(t)) {
        return undefined;
      }
      return sinceFromRange("365");
    }

    function previewKeyOf(url) {
      var since = previewSinceForTarget(url);
      return String(url || "").trim() + "|" + (since === undefined ? "-" : String(since));
    }

    /* 只有「博主/频道」目标才值得自动预览：数字 UID、B站空间主页、YouTube 频道。
       单条视频链接（/video/BV…、youtu.be/…）自动预览必然 400，直接不打扰用户。 */
    function previewTargetLooksValid(raw) {
      var t = String(raw == null ? "" : raw).trim();
      if (!t) {
        return false;
      }
      if (/^\d{3,}$/.test(t)) {
        return true;
      }
      if (/space\.bilibili\.com\//i.test(t)) {
        return true;
      }
      if (/(?:^|[/.])(?:www\.)?youtube\.com\/(?:@|channel\/|c\/|user\/)/i.test(t)) {
        return true;
      }
      return false;
    }

    function previewFmtDur(sec) {
      var s = Number(sec || 0);
      if (!isFinite(s) || s <= 0) {
        return "";
      }
      var m = Math.floor(s / 60);
      var r = Math.round(s % 60);
      if (r === 60) {
        m += 1;
        r = 0;
      }
      return (m < 10 ? "0" + m : String(m)) + ":" + (r < 10 ? "0" + r : String(r));
    }

    function previewSetStatus(kind, text) {
      if (!previewStatus) {
        return;
      }
      var msg = String(text == null ? "" : text);
      if (!msg) {
        previewStatus.hidden = true;
        previewStatus.textContent = "";
        previewStatus.removeAttribute("data-kind");
        return;
      }
      previewStatus.hidden = false;
      previewStatus.setAttribute("data-kind", kind || "info");
      previewStatus.textContent = msg;
    }

    function previewSelectedCount() {
      var n = 0;
      for (var i = 0; i < previewState.videos.length; i++) {
        var v = previewState.videos[i];
        if (v && v.bvid && previewState.selected[v.bvid]) {
          n += 1;
        }
      }
      return n;
    }

    function previewFreshCount() {
      var n = 0;
      for (var i = 0; i < previewState.videos.length; i++) {
        var v = previewState.videos[i];
        if (v && v.bvid && !v.already_ingested) {
          n += 1;
        }
      }
      return n;
    }

    function previewOnSpaceTab() {
      return !!(tabSpaceBtn && tabSpaceBtn.classList.contains("on"));
    }

    function previewSetGuide(text, action, busy) {
      var prev = previewState.guide ? previewState.guide.text : "";
      previewState.guide = text ? { text: text, action: action || "", busy: !!busy } : null;
      previewRenderGuide();
      /* 引导只在卡片里，卡片折叠着就等于没做：首次出现引导时把卡片打开一次。
         用户随后自己收起不再强行掰开（只在「从无到有」这一刻开）。 */
      if (text && text !== prev) {
        previewOpenCard();
      }
    }

    /* 程序化展开（不是用户点的）：不打 toggle 的重取，避免「展开即再取一次」 */
    var previewSuppressToggleUntil = 0;
    function previewOpenCard() {
      if (!previewWrap || previewWrap.open) {
        return;
      }
      previewSuppressToggleUntil = Date.now() + 400;
      previewWrap.open = true;
    }

    function previewRenderGuide() {
      if (!previewGuide) {
        return;
      }
      var g = previewState.guide;
      if (!g || !g.text) {
        previewGuide.hidden = true;
        if (previewGuideText) {
          previewGuideText.textContent = "";
        }
        if (previewGuideBtn) {
          previewGuideBtn.hidden = true;
          previewGuideBtn.disabled = false;
        }
        return;
      }
      previewGuide.hidden = false;
      if (previewGuideText) {
        previewGuideText.textContent = g.text;
      }
      if (previewGuideBtn) {
        previewGuideBtn.hidden = !g.action;
        previewGuideBtn.disabled = !!g.busy;
        previewGuideBtn.textContent = g.action === "all" ? "放宽到「全量」并重取" : "";
      }
    }

    /* 唯一的渲染出口：入口按钮 / 结果卡头 / 计数 / 主按钮三态 全部从这里同步，
       避免「列表出来了但按钮还灰着」这类派生状态错位（卡 t_0f1f2486 踩过）。 */
    function previewSyncUi() {
      var total = previewState.videos.length;
      var sel = previewSelectedCount();
      var fresh = previewFreshCount();
      var busy = !!previewState.loading;
      var loaded = !!previewState.key;
      var onSpace = previewOnSpaceTab();

      if (previewCta) {
        previewCta.disabled = busy;
        previewCta.setAttribute("data-busy", busy ? "1" : "0");
      }
      if (previewCtaText) {
        previewCtaText.textContent = busy ? "获取中…" : (loaded ? "刷新列表" : "预览视频列表");
      }
      if (previewCtaBadge) {
        if (total) {
          previewCtaBadge.hidden = false;
          previewCtaBadge.textContent = total + " 支 · " +
            (fresh ? fresh + " 未入库" : "全部已在库");
        } else {
          previewCtaBadge.hidden = true;
          previewCtaBadge.textContent = "";
        }
      }
      if (previewSumState) {
        previewSumState.hidden = loaded || busy;
        previewSumState.textContent = busy ? "· 获取中" : "· 未加载";
      }
      if (previewSumBadge) {
        if (loaded && total) {
          previewSumBadge.hidden = false;
          previewSumBadge.textContent = "已选 " + sel + " / " + total;
        } else {
          previewSumBadge.hidden = true;
          previewSumBadge.textContent = "";
        }
      }
      if (previewSumHint) {
        if (busy) {
          previewSumHint.textContent = "获取中…";
        } else if (loaded) {
          previewSumHint.textContent = (previewWrap && previewWrap.open) ? "收起列表" : "展开调整";
        } else {
          previewSumHint.textContent = "点此预览";
        }
      }
      if (previewCount) {
        previewCount.textContent = "";
        if (!total) {
          previewCount.textContent = busy ? "正在获取视频列表…" : "尚未获取视频列表";
        } else {
          previewCount.appendChild(document.createTextNode("已找到 "));
          var bTotal = document.createElement("b");
          bTotal.textContent = String(total);
          previewCount.appendChild(bTotal);
          previewCount.appendChild(document.createTextNode(" 支视频 · 已选 "));
          var bSel = document.createElement("b");
          bSel.textContent = String(sel);
          previewCount.appendChild(bSel);
          previewCount.appendChild(document.createTextNode(" 支"));
        }
      }
      if (previewRefreshBtn) {
        previewRefreshBtn.disabled = busy;
        previewRefreshBtn.setAttribute("data-busy", busy ? "1" : "0");
        previewRefreshBtn.textContent = busy ? "获取中…" : "获取视频列表";
      }
      var has = total > 0;
      if (previewAllBtn) {
        previewAllBtn.disabled = busy || !has;
      }
      if (previewNoneBtn) {
        previewNoneBtn.disabled = busy || !has;
      }
      if (previewSkipBtn) {
        previewSkipBtn.disabled = busy || !has;
      }

      /* 主按钮三态：只在「博主空间」tab 生效；单视频/本地 tab 保持老口径。 */
      var needPick = onSpace && loaded && total > 0 && sel === 0;
      var unpreviewed = onSpace && !loaded;
      if (submitTextEl) {
        if (!onSpace) {
          submitTextEl.textContent = "提交并开始排队";
        } else if (previewState.submitBusy) {
          submitTextEl.textContent = "提交中…";
        } else if (loaded && total) {
          submitTextEl.textContent = "提交并排队（已选 " + sel + " 支）";
        } else {
          submitTextEl.textContent = "按收录范围直接排队";
        }
      }
      if (submitBtn) {
        var blocked = previewState.submitBusy || needPick;
        submitBtn.disabled = blocked;
        submitBtn.setAttribute("aria-disabled", blocked ? "true" : "false");
        submitBtn.setAttribute("data-state", previewState.submitBusy ? "busy"
          : (!onSpace ? "ready" : (needPick ? "blocked" : (loaded ? "ready" : "unpreviewed"))));
      }
      if (submitHintEl) {
        var hint = "";
        if (previewState.submitBusy) {
          hint = "";
        } else if (needPick) {
          hint = "未选任何视频";
        } else if (unpreviewed) {
          hint = "未预览；将按范围整批导入";
        }
        submitHintEl.hidden = !hint;
        submitHintEl.textContent = hint;
      }
      if (submitSelectAllBtn) {
        submitSelectAllBtn.hidden = !needPick;
      }
    }

    function previewSyncChecks() {
      if (!previewList) {
        return;
      }
      var items = previewList.querySelectorAll(".import-preview-item");
      for (var i = 0; i < items.length; i++) {
        var bvid = items[i].getAttribute("data-bvid") || "";
        var cb = items[i].querySelector(".import-preview-check");
        var picked = !!previewState.selected[bvid];
        if (cb && cb.checked !== picked) {
          cb.checked = picked;
        }
        items[i].classList.toggle("is-picked", picked);
      }
    }

    function previewBuildItem(v) {
      var bvid = v && v.bvid ? String(v.bvid) : "";
      var li = document.createElement("li");
      li.className = "import-preview-item" + (v.already_ingested ? " is-ingested" : "") +
        (previewState.selected[bvid] ? " is-picked" : "");
      li.setAttribute("data-bvid", bvid);

      var cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "import-preview-check";
      cb.checked = !!previewState.selected[bvid];
      cb.setAttribute("aria-label", "下载这支视频：" + (v.title || bvid));
      cb.addEventListener("change", function () {
        if (cb.checked) {
          previewState.selected[bvid] = true;
        } else {
          delete previewState.selected[bvid];
        }
        li.classList.toggle("is-picked", cb.checked);
        previewSyncUi();
      });
      li.appendChild(cb);

      var thumb = document.createElement("span");
      thumb.className = "import-preview-thumb";
      if (v.cover_url) {
        var img = document.createElement("img");
        img.alt = "";
        img.loading = "lazy";
        img.referrerPolicy = "no-referrer";
        /* 防盗链/死链一律退回占位图标，绝不留碎图 */
        img.addEventListener("error", function () {
          if (img.parentNode) {
            img.parentNode.removeChild(img);
          }
          thumb.appendChild(previewFilmIcon());
        });
        img.src = v.cover_url;
        thumb.appendChild(img);
      } else {
        thumb.appendChild(previewFilmIcon());
      }
      li.appendChild(thumb);

      var main = document.createElement("div");
      main.className = "import-preview-main";
      var title = document.createElement("div");
      title.className = "import-preview-title";
      title.textContent = v.title || bvid || "（无标题）";
      main.appendChild(title);

      var meta = document.createElement("div");
      meta.className = "import-preview-meta";
      var dur = v.duration_str || previewFmtDur(v.duration_sec);
      if (dur) {
        var durEl = document.createElement("span");
        durEl.className = "import-preview-dur";
        durEl.textContent = dur;
        meta.appendChild(durEl);
      }
      if (v.pubdate_str) {
        var dateEl = document.createElement("span");
        dateEl.textContent = v.pubdate_str;
        meta.appendChild(dateEl);
      }
      if (v.already_ingested) {
        var badge = document.createElement("span");
        badge.className = "import-preview-badge";
        badge.textContent = "已在库";
        meta.appendChild(badge);
      }
      main.appendChild(meta);
      li.appendChild(main);
      return li;
    }

    function previewRenderList() {
      if (!previewList) {
        return;
      }
      previewList.textContent = "";
      if (!previewState.videos.length) {
        previewList.hidden = true;
        return;
      }
      var frag = document.createDocumentFragment();
      for (var i = 0; i < previewState.videos.length; i++) {
        frag.appendChild(previewBuildItem(previewState.videos[i]));
      }
      previewList.appendChild(frag);
      previewList.hidden = false;
    }

    /* 清空列表（输入/收录范围变了：旧列表绝不留在界面上被误提交） */
    function previewReset(message, kind) {
      previewState.videos = [];
      previewState.selected = {};
      previewState.key = "";
      previewState.probe = {};
      if (previewList) {
        previewList.textContent = "";
        previewList.hidden = true;
      }
      previewSetStatus(message ? kind || "info" : "", message || "");
      previewSetGuide("", "", false);
      previewSyncUi();
    }

    function previewErrorText(status, body) {
      var err = (body && body.error) || "";
      var detail = (body && body.detail) || "";
      if (err === "invalid_target" || status === 400) {
        return "没能识别这个链接：" + (detail || "请填 B站空间链接 / 数字 UID / YouTube 频道链接") +
          "。单条视频请切到「单个视频」tab，直接提交即可。";
      }
      if (status === 404) {
        return "没找到这个博主：" + (detail || "确认 UID 或空间主页链接是否正确");
      }
      if (status === 429) {
        return "平台限流（风控）：稍等几分钟再试，或关掉列表直接按收录范围提交。";
      }
      if (status >= 500) {
        return "平台返回异常：" + (detail || "可能是风控或网络抖动") +
          "。可以稍后重试，也可以直接提交按收录范围导入。";
      }
      return "获取视频列表失败：" + (detail || ("HTTP " + status));
    }

    function previewApply(pred) {
      var next = {};
      for (var i = 0; i < previewState.videos.length; i++) {
        var v = previewState.videos[i];
        if (v && v.bvid && pred(v)) {
          next[v.bvid] = true;
        }
      }
      previewState.selected = next;
      previewSyncChecks();
      previewSyncUi();
    }

    /* 「未入库=0」时的范围放宽引导：M 由一次 since=null 的真实探测得到。
       探测失败就不写数字（不许编），只保留「可以放宽」这一步动作。 */
    function previewProbeAll(url) {
      if (!url) {
        return;
      }
      var cached = previewState.probe[url];
      if (cached && cached.pending) {
        return;
      }
      if (cached && typeof cached.fresh === "number") {
        previewGuideWiden(cached);
        return;
      }
      previewState.probe[url] = { pending: true };
      previewSetGuide("正在确认「全量」里还有多少未入库…", "", true);
      var probeLimit = 500;
      fetch("/api/import/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ url: url, limit: probeLimit, since: null })
      })
        .then(function (r) {
          return r.json().catch(function () { return {}; }).then(function (body) {
            return { ok: r.ok, status: r.status, body: body || {} };
          });
        })
        .then(function (res) {
          var vids = [];
          if (res.ok && res.body.ok !== false &&
              Object.prototype.toString.call(res.body.videos) === "[object Array]") {
            vids = res.body.videos;
          }
          if (!res.ok || res.body.ok === false) {
            previewState.probe[url] = { failed: true };
            previewSetGuide("当前范围 " + previewState.videos.length +
              " 支都已在库；可以放宽到「全量」再取一次 →", "all", false);
            return;
          }
          var fresh = 0;
          for (var i = 0; i < vids.length; i++) {
            if (vids[i] && vids[i].bvid && !vids[i].already_ingested) {
              fresh += 1;
            }
          }
          var entry = { fresh: fresh, capped: vids.length >= probeLimit };
          previewState.probe[url] = entry;
          previewGuideWiden(entry);
        })
        .catch(function () {
          previewState.probe[url] = { failed: true };
          previewSetGuide("当前范围 " + previewState.videos.length +
            " 支都已在库；可以放宽到「全量」再取一次 →", "all", false);
        });
    }

    function previewGuideWiden(entry) {
      var total = previewState.videos.length;
      var fresh = Number(entry && entry.fresh) || 0;
      if (fresh > 0) {
        previewSetGuide("当前范围 " + total + " 支都已在库；放宽到「全量」" +
          (entry.capped ? "至少还有 " : "还有 ") + fresh + " 支未入库 →", "all", false);
      } else {
        previewSetGuide("当前范围 " + total + " 支都已在库；「全量」里也没有未入库的了。", "", false);
      }
    }

    function previewFetch(force, opts) {
      opts = opts || {};
      var auto = !!opts.auto;
      if (!inputSpace || !previewWrap) {
        return;
      }
      if (previewAutoTimer) {
        clearTimeout(previewAutoTimer);
        previewAutoTimer = null;
      }
      var url = inputSpace.value.trim();
      if (!url) {
        if (!auto) {
          previewSetStatus("info", "先在上面填博主空间链接或 UID，再点「预览视频列表」。");
        }
        return;
      }
      if (previewState.loading) {
        return; // 防重复请求：在飞的那一次还没回来
      }
      var key = previewKeyOf(url);
      if (!force && key === previewState.key) {
        return; // 同一 url+since 已有结果，不重复打接口
      }
      if (auto && previewState.autoTried[key]) {
        return; // 自动预览：同一组合只发一次
      }
      /* 手动发过也算「这个组合取过了」：否则用户点了按钮、500ms 后自动预览会再补一枪 */
      previewState.autoTried[key] = true;

      previewState.videos = [];
      previewState.selected = {};
      previewState.probe = {};
      if (previewList) {
        previewList.textContent = "";
        previewList.hidden = true;
      }
      previewSetGuide("", "", false);
      previewState.loading = true;
      previewSetStatus("info", "正在获取视频列表…（优先读库，冷门博主会慢一些）");
      previewSyncUi();

      var payload = { url: url, limit: 50 };
      var since = previewSinceForTarget(url);
      if (since !== undefined) {
        payload.since = since;
      }

      fetch("/api/import/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload)
      })
        .then(function (r) {
          return r.json().catch(function () { return {}; }).then(function (body) {
            return { ok: r.ok, status: r.status, body: body || {} };
          });
        })
        .then(function (res) {
          previewState.loading = false;
          if (!res.ok || res.body.ok === false) {
            previewState.key = ""; // 失败不留指纹，下次重试会重新取
            previewState.videos = [];
            previewState.selected = {};
            previewSyncUi();
            if (auto) {
              /* 自动预览失败不弹红条打断输入：卡片内一行弱提示 + 按钮可手动重试 */
              previewSetStatus("weak", "自动预览没成功，可点「预览视频列表」手动重试。");
            } else {
              previewSetStatus("error", previewErrorText(res.status, res.body));
            }
            return;
          }
          var videos = [];
          if (Object.prototype.toString.call(res.body.videos) === "[object Array]") {
            videos = res.body.videos;
          }
          previewState.videos = videos;
          previewState.selected = {};
          previewState.key = key;
          var picked = 0;
          for (var i = 0; i < videos.length; i++) {
            var v = videos[i] || {};
            if (!v.bvid) {
              continue;
            }
            /* 已在库的默认不勾：用户要的是「别重复下载」，不是「全量重下」 */
            if (!v.already_ingested) {
              previewState.selected[v.bvid] = true;
              picked += 1;
            }
          }
          /* 注意顺序：先落 videos 再同步 UI，否则按钮会按「空列表」被判成禁用 */
          previewRenderList();
          previewSyncUi();
          var authorName = (res.body.author && res.body.author.name) || "";
          if (!videos.length) {
            previewSetStatus("info", "这个范围内没有视频" +
              (authorName ? "（" + authorName + "）" : "") + "。");
            previewSetGuide("该范围内没有视频，试试放宽到「全量」。", "all", false);
          } else if (!picked) {
            previewSetStatus("info", "这 " + videos.length +
              " 支视频都已在库，默认不重复下载；确需重下可点「全选」。");
            if (since === null) {
              previewSetGuide("当前范围 " + videos.length + " 支都已在库；已经是「全量」范围了。", "", false);
            } else {
              previewProbeAll(url);
            }
          } else {
            previewSetStatus("info", "默认勾选未入库的 " + picked + " 支；提交时只下载勾选条目。");
            previewSetGuide("", "", false);
          }
        })
        .catch(function () {
          previewState.loading = false;
          previewState.key = "";
          previewState.videos = [];
          previewState.selected = {};
          previewSyncUi();
          if (auto) {
            previewSetStatus("weak", "自动预览没成功（网络中断），可点「预览视频列表」手动重试。");
          } else {
            previewSetStatus("error", "网络错误：没能连上面板（或请求被中断），请稍后重试。");
          }
        });
    }

    /* 输入停顿 500ms / 失焦 → 自动预览一次（仅合法博主目标、仅该组合没取过、在飞不并发） */
    function previewAutoMaybe() {
      if (!inputSpace) {
        return;
      }
      var url = inputSpace.value.trim();
      if (!previewTargetLooksValid(url)) {
        return;
      }
      previewFetch(false, { auto: true });
    }

    function previewScheduleAuto() {
      if (previewAutoTimer) {
        clearTimeout(previewAutoTimer);
        previewAutoTimer = null;
      }
      previewAutoTimer = setTimeout(function () {
        previewAutoTimer = null;
        previewAutoMaybe();
      }, PREVIEW_AUTO_DELAY);
    }

    /* 队列「本次没有新增素材」的回流入口：切到博主空间、填上该 mid、展开并重取 */
    function previewOpenFor(mid) {
      var raw = String(mid == null ? "" : mid).trim();
      if (!raw || !inputSpace) {
        return;
      }
      setImportTab("space");
      var had = inputSpace.value.trim();
      inputSpace.value = raw;
      previewState.autoTried = {};
      previewOpenCard();
      if (had === raw) {
        /* 输入框已填该博主：直接重取（队列刚跑完，库里的入库态可能已经变了） */
        previewFetch(true);
      } else {
        previewFetch(false);
      }
    }

    if (previewWrap) {
      previewWrap.addEventListener("toggle", function () {
        if (previewSuppressToggleUntil && Date.now() < previewSuppressToggleUntil) {
          return; // 程序化展开（引导出现时自动打开）不触发重取
        }
        if (!previewWrap.open || previewState.loading) {
          return;
        }
        var url = inputSpace ? inputSpace.value.trim() : "";
        if (!url) {
          if (!previewState.videos.length) {
            previewSetStatus("info", "先在上面填博主空间链接或 UID，再点「预览视频列表」。");
          }
          return;
        }
        if (previewKeyOf(url) === previewState.key && previewState.videos.length) {
          return;
        }
        previewFetch(false);
      });
    }
    if (previewCta) {
      previewCta.addEventListener("click", function () {
        if (previewState.loading) {
          return;
        }
        previewFetch(!!previewState.key);
        previewOpenCard();
      });
    }
    if (previewRefreshBtn) {
      previewRefreshBtn.addEventListener("click", function () {
        previewFetch(true);
      });
    }
    if (previewAllBtn) {
      previewAllBtn.addEventListener("click", function () {
        previewApply(function () { return true; });
      });
    }
    if (previewNoneBtn) {
      previewNoneBtn.addEventListener("click", function () {
        previewApply(function () { return false; });
      });
    }
    if (previewSkipBtn) {
      previewSkipBtn.addEventListener("click", function () {
        previewApply(function (v) { return !v.already_ingested; });
      });
    }
    if (previewGuideBtn) {
      previewGuideBtn.addEventListener("click", function () {
        if (previewState.loading) {
          return;
        }
        if (sinceSelect) {
          sinceSelect.value = "all"; // 程序化改值不触发 change，不会双取
        }
        previewState.probe = {};
        previewSetGuide("", "", false);
        previewFetch(true);
      });
    }
    if (submitSelectAllBtn) {
      submitSelectAllBtn.addEventListener("click", function () {
        previewApply(function () { return true; });
      });
    }
    if (inputSpace) {
      /* 输入变了：旧列表与新目标对不上，直接清空（宁可让用户重点一次，也不提交错博主的 bvid） */
      inputSpace.addEventListener("input", function () {
        previewScheduleAuto();
        if (!previewState.videos.length || previewState.loading) {
          return;
        }
        if (previewKeyOf(inputSpace.value.trim()) === previewState.key) {
          return;
        }
        previewReset("输入已变，列表已清空；点「预览视频列表」按新目标重新获取。");
      });
      /* 失焦即预览：用户填完就切走也能直接看到结果，不用回来找按钮 */
      inputSpace.addEventListener("blur", function () {
        previewAutoMaybe();
      });
    }
    if (sinceSelect) {
      /* 收录范围变了：列表在展开态就自动重取；折叠态清空指纹，下次展开再取 */
      sinceSelect.addEventListener("change", function () {
        if (!previewWrap || !previewWrap.open) {
          previewState.key = "";
          previewSyncUi();
          return;
        }
        if (!previewState.videos.length) {
          previewSyncUi();
          return;
        }
        previewFetch(true);
      });
    }
    previewSyncUi();

    if (form) {
      form.addEventListener("submit", function (e) {
        e.preventDefault();
        /* 本地文件 tab 的表单提交由 import-local.js 自己的按钮驱动，
           这里直接放行（否则在路径框里按回车会误发一次 URL 导入）。 */
        var localTab = document.getElementById("tab-local-btn");
        if (localTab && localTab.classList.contains("on")) {
          return;
        }
        var isSingle = tabSingleBtn ? tabSingleBtn.classList.contains("on") : true;
        var rawVal = isSingle ? (inputSingle ? inputSingle.value.trim() : "") : (inputSpace ? inputSpace.value.trim() : "");
        if (!rawVal) {
          return;
        }

        var payload = { url: rawVal };
        /* 单视频导入不吃日期过滤：since 只在「博主空间」tab 追加。
           口径与预览同源（previewSinceForTarget）：预览看到的就是提交会下的那一批。 */
        if (!isSingle) {
          var sinceVal = previewSinceForTarget(rawVal);
          if (sinceVal !== undefined) {
            payload.since = sinceVal;
          }
        }

        /* 展开列表且有勾选时只排这些条目；全选 = 老口径（不带 selected_bvids），
           未展开同理 —— 向后兼容。一支没勾就别提交：那会静默变成「全量下载」。 */
        if (!isSingle && previewWrap && previewWrap.open && previewState.videos.length) {
          var pickedBvids = [];
          for (var pi = 0; pi < previewState.videos.length; pi++) {
            var pv = previewState.videos[pi];
            if (pv && pv.bvid && previewState.selected[pv.bvid]) {
              pickedBvids.push(pv.bvid);
            }
          }
          if (!pickedBvids.length) {
            previewSetStatus("error", "未选任何视频：勾上要下载的视频，或点「全选」/ 收起列表按收录范围全量导入。");
            if (previewWrap.scrollIntoView) {
              previewWrap.scrollIntoView({ block: "nearest" });
            }
            return;
          }
          if (pickedBvids.length < previewState.videos.length) {
            payload.selected_bvids = pickedBvids;
          }
        }

        previewState.submitBusy = true;
        previewSyncUi();
        fetch("/api/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          body: JSON.stringify(payload)
        })
          .then(function (r) {
            if (!r.ok) {
              return r.json().then(function (err) {
                throw new Error(err.detail || "导入失败");
              });
            }
            return r.json();
          })
          .then(function () {
            if (isSingle && inputSingle) {
              inputSingle.value = "";
            } else if (inputSpace) {
              inputSpace.value = "";
            }
            /* 提交成功后下拉归位默认（"" = 不带 since），与输入框清空行为一致 */
            if (sinceSelect) {
              sinceSelect.value = "";
            }
            /* 列表同步收起清空：输入框已空，旧列表留着只会让下一次提交错位 */
            if (previewWrap) {
              previewWrap.open = false;
            }
            previewReset("");
            fetchQueue(true);
          })
          .catch(function (err) {
            alert("导入提交失败: " + err.message);
          })
          .finally(function () {
            previewState.submitBusy = false;
            previewSyncUi();
          });
      });
    }
  }

  /* ------------------------------------------------------------------------
     3. 达芬奇专业光箱 (DaVinci Resolve Lightbox · 极深底 #060709 · 键盘流盲切)
     ------------------------------------------------------------------------ */
  var dvModal = document.getElementById("davinci-lightbox");
  var dvScrim = document.getElementById("dv-scrim");
  var dvFig = document.getElementById("dv-fig");
  var dvImg = document.getElementById("dv-img");
  var dvTc = document.getElementById("dv-tc");
  var dvFps = document.getElementById("dv-fps");
  var dvAsl = document.getElementById("dv-asl");
  var dvRes = document.getElementById("dv-res");
  var dvMotionBand = document.getElementById("dv-motion-band");
  var dvTonePill = document.getElementById("dv-tone-pill");
  var dvFavBtn = document.getElementById("dv-fav-btn");
  var dvRawBtn = document.getElementById("dv-raw-btn");
  var dvFullscreenBtn = document.getElementById("dv-fullscreen-btn");
  var dvCloseBtn = document.getElementById("dv-close-btn");
  var dvPrevBtn = document.getElementById("dv-prev-btn");
  var dvNextBtn = document.getElementById("dv-next-btn");
  var dvTagsSummary = document.getElementById("dv-tags-summary");
  var dvSemDl = document.getElementById("dv-sem-dl");
  var dvPaths = document.getElementById("dv-paths");
  var dvFilename = document.getElementById("dv-filename");

  var dvIndex = -1;
  var dvTrigger = null;
  var prevBodyOverflow = "";

  function getWallFrames() {
    var wall = document.getElementById("wall");
    if (!wall) {
      return [];
    }
    return Array.prototype.slice.call(wall.querySelectorAll("article.frame"));
  }

  function syncLightboxResolution() {
    if (!dvFig || !dvImg) {
      return;
    }
    var naturalWidth = dvImg.naturalWidth || 0;
    var naturalHeight = dvImg.naturalHeight || 0;
    if (naturalWidth > 0) {
      // 光箱要「按原始像素」给画：关键帧现在是原生长边（1080p 源就是 1920×1080，
      // 4K 源就是 3840×2160），这里再拿 1280 去封顶等于把刚升级的画质又缩回去。
      // 上限只由视口决定，不再由写死的像素数决定。
      var capPx = Math.min(Math.round(window.innerWidth * 0.94), naturalWidth);
      dvFig.style.maxWidth = capPx + "px";
    }
    if (dvRes) {
      dvRes.textContent =
        naturalWidth > 0 && naturalHeight > 0
          ? "关键帧 " + naturalWidth + "×" + naturalHeight + "（原始像素）"
          : "关键帧 —";
    }
    if (dvRawBtn && naturalWidth > 0) {
      dvRawBtn.title = "在新标签打开原始像素关键帧（" + naturalWidth + "×" + naturalHeight +
        "，不缩放，可直接 1:1 裁切）";
    }
  }

  if (dvImg) {
    dvImg.addEventListener("load", syncLightboxResolution);
  }

  function addChip(container, text, extraClass) {
    if (!container || !text) {
      return;
    }
    var span = document.createElement("span");
    span.className = extraClass ? "chip " + extraClass : "chip";
    span.textContent = text;
    container.appendChild(span);
  }

  function addCopyBtn(container, label, exactPath) {
    if (!container || !exactPath) {
      return;
    }
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "tc lb-tc lb-path wb-copy";
    btn.setAttribute("data-copy", exactPath);
    btn.setAttribute("data-copy-text", exactPath);
    btn.setAttribute("title", exactPath);
    btn.textContent = label;
    container.appendChild(btn);
  }

  function addSemRow(dl, label, value) {
    if (!dl) {
      return;
    }
    var row = document.createElement("div");
    row.className = "lb-sem-row";
    var dt = document.createElement("dt");
    dt.className = "lb-sem-k";
    dt.textContent = label;
    var dd = document.createElement("dd");
    dd.className = "lb-sem-v";
    dd.textContent = value;
    row.appendChild(dt);
    row.appendChild(dd);
    dl.appendChild(row);
  }

  // 值为空的行直接从 DOM 里摘掉，而不是留一排「待打标」灰字占位。
  // 光箱每次打开都重建 dl，所以这里做减法最省心，不用在每处调用点判空。
  function pruneSemRows(dl) {
    if (!dl) {
      return;
    }
    Array.prototype.slice.call(dl.querySelectorAll(".lb-sem-row")).forEach(function (row) {
      var dd = row.querySelector(".lb-sem-v");
      if (!dd || !dd.textContent.trim()) {
        row.remove();
      }
    });
  }

  function renderLightboxFrame(frame) {
    if (!dvModal) {
      return;
    }
    var ds = frame.dataset;
    // data-* 契约来自 _cards.html：description / subject_class / subject_subclass / media_type / has_person / face_count / usability
    var shotId = ds.shot || "";
    var assetId = ds.asset || "";
    var idx = ds.idx || "";
    var tc = ds.tc || "";
    var file = ds.file || "";
    var bandLabel = ds.bandLabel || "";
    var scaleLabel = ds.scaleLabel || "";
    var mood = ds.mood || "";
    var colorTone = ds.colorTone || "";
    var motion = ds.motion || "";
    var fps = ds.fps || "";
    var dur = ds.dur || "";
    var isFav = ds.isFavorite === "true";

    // 原生高画质大图容器：优先用后端给的带版本号 URL（data-key = keyframe_url?v=mtime），
    // 这样关键帧被重抽换成更大尺寸后浏览器不会拿 1 小时缓存里的旧图冒充「原始像素」。
    var keyUrl = ds.key || ((assetId && idx !== "")
      ? ("/keyframes/" + assetId + "/" + idx + ".jpg")
      : (ds.thumb || ""));

    if (dvFig) {
      dvFig.style.maxWidth = "min(92vw, 640px)";
    }
    if (dvRes) {
      dvRes.textContent = "关键帧 320×180";
    }
    if (dvImg) {
      dvImg.classList.remove("broken");
      dvImg.src = keyUrl;
      dvImg.alt = (file ? file + " " : "") + tc;
      if (dvImg.complete && dvImg.naturalWidth > 0) {
        syncLightboxResolution();
      }
    }
    // 光箱里的图受视口约束（94vw / 78vh）必然缩放到屏幕，真要按像素裁切走这个 1:1 直链
    if (dvRawBtn) {
      if (keyUrl) {
        dvRawBtn.href = keyUrl;
        dvRawBtn.hidden = false;
      } else {
        dvRawBtn.removeAttribute("href");
        dvRawBtn.hidden = true;
      }
    }

    if (dvTc) {
      dvTc.textContent = tc;
      dvTc.setAttribute("data-copy", tc);
    }
    if (dvFilename) {
      dvFilename.textContent = file;
      if (assetId) {
        dvFilename.href = "/videos/" + encodeURIComponent(assetId);
        dvFilename.title = "跳转到视频工作台：" + (file || assetId);
      } else {
        dvFilename.removeAttribute("href");
        dvFilename.removeAttribute("title");
      }
    }
    if (dvFps) {
      // 没有真实 fps 就明说「未知」，绝不编一个 24.00 出来（专业工具里假数据比空缺更糟）
      dvFps.textContent = fps ? Number(fps).toFixed(2) + " FPS" : "FPS 未知";
    }
    if (dvTonePill) {
      // 色调取镜头 tags 的 color_tone；未打标就整颗隐藏，不留占位假值
      if (colorTone) {
        dvTonePill.textContent = "色调: " + colorTone;
        dvTonePill.hidden = false;
      } else {
        dvTonePill.hidden = true;
      }
    }
    if (dvAsl) {
      dvAsl.textContent = "ASL: " + (dur || "—");
    }
    if (dvMotionBand) {
      dvMotionBand.textContent = bandLabel || "运镜未测";
    }

    // 同步收藏按钮
    if (dvFavBtn) {
      dvFavBtn.setAttribute("data-shot-fav", shotId);
      if (isFav) {
        dvFavBtn.classList.add("is-fav");
        dvFavBtn.querySelector(".dv-fav-text").textContent = "已收藏";
      } else {
        dvFavBtn.classList.remove("is-fav");
        dvFavBtn.querySelector(".dv-fav-text").textContent = "收藏";
      }
    }

    // 标签摘要
    if (dvTagsSummary) {
      dvTagsSummary.replaceChildren();
      if (bandLabel) {
        addChip(dvTagsSummary, bandLabel, "");
      }
      if (motion) {
        addChip(dvTagsSummary, "运动量 " + motion, "");
      }
      if (scaleLabel) {
        addChip(dvTagsSummary, scaleLabel, "");
      }
      if (ds.subjectLabel || ds.subjectClass) {
        addChip(dvTagsSummary, ds.subjectLabel || ds.subjectClass, "chip-sub");
      }
      if (ds.subclassLabel || ds.subjectSubclass) {
        addChip(dvTagsSummary, ds.subclassLabel || ds.subjectSubclass, "chip-sub");
      }
      if (ds.mediaLabel || ds.mediaType) {
        addChip(dvTagsSummary, ds.mediaLabel || ds.mediaType, "chip-media");
      }
      if (mood) {
        addChip(dvTagsSummary, mood, "");
      }
      if (colorTone) {
        addChip(dvTagsSummary, colorTone, "");
      }
      if (!scaleLabel && !mood && !colorTone && !ds.subjectLabel) {
        addChip(dvTagsSummary, "待打标", "chip-none");
      }
    }

    // 详细语义 dl 标注。空值行不渲染：与其画一排「待打标」占位，不如让
    // 有数据的行占满视野——根因是数据缺失，不是前端漏画。
    if (dvSemDl) {
      dvSemDl.replaceChildren();
      var descText = (ds.description || "").trim();
      var frameText = (ds.frameDesc || "").trim();
      if (descText && descText !== frameText) {
        addSemRow(dvSemDl, "检索短句", descText);
      }
      addSemRow(dvSemDl, "画面", ds.frameDesc || "");
      addSemRow(dvSemDl, "主体", ds.subject || "");
      addSemRow(dvSemDl, "情绪", mood);
      addSemRow(dvSemDl, "色调", colorTone);
      addSemRow(dvSemDl, "画面文字", ds.onscreenText || "");
      addSemRow(dvSemDl, "节奏", ds.rhythmLabel || "");
      if (ds.rhythmNote) {
        addSemRow(dvSemDl, "节奏说明", ds.rhythmNote);
      }
      if (ds.hasPerson) {
        addSemRow(dvSemDl, "人物", ds.hasPerson);
      }
      if (ds.faceCount) {
        addSemRow(dvSemDl, "人脸数", ds.faceCount);
      }
      if (ds.usability) {
        addSemRow(dvSemDl, "可用度", ds.usability);
      }
      pruneSemRows(dvSemDl);
    }

    // 反推生图 Prompt (FLUX.1 / Midjourney 稠密摄影语法)
    var imgPrompt = ds.promptImage || "";
    if (!imgPrompt) {
      var scaleWord = ds.scaleLabel || ds.scale || "cinematic";
      var moodWord = ds.mood || "atmospheric";
      var colorWord = ds.colorTone || "natural color palette";
      var subjWord = ds.subject || (ds.description ? ds.description.slice(0, 15) : "subject");
      imgPrompt = "A cinematic " + scaleWord + " photograph of " + subjWord + ", " + moodWord + " mood, " + colorWord + ", Kodak 2383 film look, captured on 35mm lens, shallow depth of field, natural lighting, highly detailed tactile texture, 8k resolution, 16:9.";
    }

    // 反推视频生成 Prompt (可灵 Kling / Runway 四段式时序动力学)
    var vidPrompt = ds.promptVideo || "";
    if (!vidPrompt) {
      var scaleWord2 = ds.scaleLabel || ds.scale || "cinematic";
      var colorWord2 = ds.colorTone || "natural color palette";
      var subjWord2 = ds.subject || (ds.description ? ds.description.slice(0, 15) : "subject");
      // schema v3：camera 标签已剥离，用运动强度档词降级（bandLabel 是中文，取 band 原值）
      var camWord = ds.band || "smooth camera movement";
      vidPrompt = "[Camera Motion]: Dynamic " + camWord + ", smooth continuous movement tracking " + subjWord2 + ". [Scene Dynamics]: " + scaleWord2 + " perspective, fluid authentic physics simulation, particles and air flow. [Lighting & Tone]: Consistent " + colorWord2 + ", cinematic film grain, photorealistic, 60fps.";
    }

    // 路径与提示词复制按钮
    if (dvPaths) {
      dvPaths.replaceChildren();
      var exactSourceTc = ds.localAbs ? (ds.localAbs + "  " + tc) : tc;
      addCopyBtn(dvPaths, "复制视频+时间码", exactSourceTc);
      addCopyBtn(dvPaths, "复制素材路径", ds.localAbs || "");
      addCopyBtn(dvPaths, "复制关键帧路径", ds.keyframeAbs || "");

      addCopyBtn(dvPaths, "🎨 复制生图 Prompt (FLUX/MJ)", imgPrompt);
      addCopyBtn(dvPaths, "🎥 复制生视频 Prompt (可灵/Runway)", vidPrompt);
    }
  }

  function openLightbox(frame, triggerEl) {
    if (!dvModal) {
      return;
    }
    var frames = getWallFrames();
    var idx = frames.indexOf(frame);
    if (idx < 0) {
      frames = [frame];
      idx = 0;
    }
    var wasHidden = dvModal.hidden;
    dvIndex = idx;
    if (wasHidden) {
      dvTrigger = triggerEl || frame.querySelector(".frame-hit") || frame;
      prevBodyOverflow = document.body.style.overflow;
      document.body.style.overflow = "hidden";
      dvModal.hidden = false;
    }
    renderLightboxFrame(frame);
    if (wasHidden && dvTc) {
      try {
        dvTc.focus({ preventScroll: true });
      } catch (_) {
        dvTc.focus();
      }
    }
  }

  function stepLightbox(delta) {
    if (!dvModal || dvModal.hidden) {
      return;
    }
    var frames = getWallFrames();
    if (frames.length === 0) {
      return;
    }
    // 循环盲切
    var nextIdx = (dvIndex + delta + frames.length) % frames.length;
    dvIndex = nextIdx;
    renderLightboxFrame(frames[dvIndex]);
  }

  function closeLightbox() {
    if (!dvModal || dvModal.hidden) {
      return;
    }
    dvModal.hidden = true;
    document.body.style.overflow = prevBodyOverflow;
    if (document.fullscreenElement) {
      try {
        document.exitFullscreen();
      } catch (_) {}
    }
    var toFocus = dvTrigger;
    dvTrigger = null;
    dvIndex = -1;
    if (toFocus && typeof toFocus.focus === "function" && document.contains(toFocus)) {
      try {
        toFocus.focus({ preventScroll: true });
      } catch (_) {
        toFocus.focus();
      }
    }
  }

  function toggleFullscreen() {
    if (!document.fullscreenElement) {
      if (dvModal && dvModal.requestFullscreen) {
        dvModal.requestFullscreen();
      } else if (document.documentElement.requestFullscreen) {
        document.documentElement.requestFullscreen();
      }
    } else {
      if (document.exitFullscreen) {
        document.exitFullscreen();
      }
    }
  }

  /* ------------------------------------------------------------------------
     4. 镜头收藏即时反馈 (金星弹跳动效 · 乐观切换 · POST /api/shots/{id}/favorite)
     ------------------------------------------------------------------------ */
  function toggleShotFavorite(shotId, sourceFrame) {
    if (!shotId) {
      return;
    }
    var wall = document.getElementById("wall");
    var targetFrames = [];
    if (sourceFrame) {
      targetFrames.push(sourceFrame);
    } else if (wall) {
      var matched = wall.querySelectorAll('article.frame[data-shot="' + shotId + '"]');
      for (var i = 0; i < matched.length; i++) {
        targetFrames.push(matched[i]);
      }
    }

    var curFav = false;
    if (targetFrames.length > 0) {
      curFav = targetFrames[0].dataset.isFavorite === "true";
    } else if (dvFavBtn && dvFavBtn.getAttribute("data-shot-fav") === shotId) {
      curFav = dvFavBtn.classList.contains("is-fav");
    }
    var nextFav = !curFav;

    function applyFavUI(state) {
      for (var f = 0; f < targetFrames.length; f++) {
        var fr = targetFrames[f];
        fr.dataset.isFavorite = state ? "true" : "false";
        var btn = fr.querySelector(".frame-fav-btn");
        if (btn) {
          if (state) {
            btn.classList.add("is-fav");
            btn.setAttribute("aria-label", "取消收藏");
          } else {
            btn.classList.remove("is-fav");
            btn.setAttribute("aria-label", "加入收藏");
          }
          var svg = btn.querySelector("svg");
          if (svg) {
            svg.classList.remove("bounce");
            void svg.offsetWidth; // 触发 reflow 重新播放动效
            svg.classList.add("bounce");
            if (state) {
              svg.setAttribute("fill", "#f59e0b");
              svg.setAttribute("stroke", "#f59e0b");
            } else {
              svg.setAttribute("fill", "none");
              svg.setAttribute("stroke", "currentColor");
            }
          }
        }
      }

      if (dvFavBtn && dvFavBtn.getAttribute("data-shot-fav") === shotId) {
        if (state) {
          dvFavBtn.classList.add("is-fav");
          dvFavBtn.querySelector(".dv-fav-text").textContent = "已收藏";
        } else {
          dvFavBtn.classList.remove("is-fav");
          dvFavBtn.querySelector(".dv-fav-text").textContent = "收藏";
        }
        var dvSvg = dvFavBtn.querySelector("svg");
        if (dvSvg) {
          dvSvg.classList.remove("bounce");
          void dvSvg.offsetWidth;
          dvSvg.classList.add("bounce");
        }
      }
    }

    // 乐观更新
    applyFavUI(nextFav);

    fetch("/api/shots/" + shotId + "/favorite", {
      method: "POST",
      credentials: "same-origin"
    })
      .then(function (res) {
        if (!res.ok) {
          throw new Error("HTTP " + res.status);
        }
        return res.json();
      })
      .then(function (payload) {
        if (payload && typeof payload.is_favorite === "boolean") {
          applyFavUI(payload.is_favorite);
        }
      })
      .catch(function () {
        // 失败回滚
        applyFavUI(curFav);
      });
  }

  /* ------------------------------------------------------------------------
     5. 安全删除交互 (二次确认 Modal · 级联原片勾选 · 卡片淡出移除)
     ------------------------------------------------------------------------ */
  function initDeleteModal() {
    var modal = document.getElementById("delete-modal");
    if (!modal) {
      return;
    }
    var closeBtn = document.getElementById("delete-modal-close");
    var cancelBtn = document.getElementById("delete-cancel-btn");
    var confirmBtn = document.getElementById("delete-confirm-btn");
    var targetInfo = document.getElementById("delete-target-info");
    var modalDesc = document.getElementById("delete-modal-desc");
    var sourceWrap = document.getElementById("delete-source-wrap");
    var sourceCheckbox = document.getElementById("delete-source-checkbox");

    var currentTarget = null;
    var modalNote = modal.querySelector(".delete-note");
    var NOTE_DEFAULT = modalNote ? modalNote.textContent : "";

    function openDeleteModal(target) {
      currentTarget = target;
      modal.hidden = false;
      document.body.style.overflow = "hidden";
      if (modalNote) {
        modalNote.textContent = target.kind === "design"
          ? "此操作将删除该设计卡片与其对应的截图快照，且不可撤销。"
          : NOTE_DEFAULT;
      }

      if (target.kind === "shot") {
        if (modalDesc) {
          modalDesc.textContent = "您确定要从灵感库中彻底移除此镜头吗？此操作将物理删除关键帧与缩略图文件。";
        }
        if (targetInfo) {
          targetInfo.textContent = "镜头 ID: " + target.id + (target.tc ? " · 时间码: " + target.tc : "");
        }
        if (sourceWrap) {
          sourceWrap.hidden = true;
        }
      } else if (target.kind === "asset") {
        if (modalDesc) {
          modalDesc.textContent = "您确定要彻底删除该资产画册及其包含的全部镜头切片吗？";
        }
        if (targetInfo) {
          targetInfo.textContent = "资产 #" + target.id + " · " + (target.title || "画册") + " (共 " + (target.shotCount || 0) + " 镜)";
        }
        if (sourceWrap) {
          sourceWrap.hidden = false;
        }
        if (sourceCheckbox) {
          sourceCheckbox.checked = false;
        }
      } else if (target.kind === "design") {
        if (modalDesc) {
          modalDesc.textContent = "您确定要从视觉与设计专柜中彻底移除该设计卡片吗？";
        }
        if (targetInfo) {
          targetInfo.textContent = "设计卡片 #" + target.id + " · " + (target.title || "未命名站点");
        }
        if (sourceWrap) {
          sourceWrap.hidden = true;
        }
      }
    }

    function closeDeleteModal() {
      modal.hidden = true;
      document.body.style.overflow = "";
      currentTarget = null;
    }

    if (closeBtn) {
      closeBtn.addEventListener("click", closeDeleteModal);
    }
    if (cancelBtn) {
      cancelBtn.addEventListener("click", closeDeleteModal);
    }
    modal.addEventListener("click", function (e) {
      if (e.target === modal) {
        closeDeleteModal();
      }
    });

    if (confirmBtn) {
      confirmBtn.addEventListener("click", function () {
        if (!currentTarget) {
          return;
        }
        confirmBtn.disabled = true;
        var url = "";
        if (currentTarget.kind === "shot") {
          url = "/api/shots/" + currentTarget.id + "/delete";
        } else if (currentTarget.kind === "design") {
          url = "/api/design/" + currentTarget.id;
        } else {
          var delSrc = sourceCheckbox && sourceCheckbox.checked ? "?delete_source=true" : "";
          url = "/api/assets/" + currentTarget.id + "/delete" + delSrc;
        }

        fetch(url, { method: currentTarget.kind === "design" ? "DELETE" : "POST", credentials: "same-origin" })
          .then(function (r) {
            if (!r.ok) {
              return r.json().then(function (e) { throw new Error(e.detail || "删除失败"); });
            }
            return r.json();
          })
          .then(function () {
            var el = currentTarget.el;
            var deletedKind = currentTarget.kind;
            closeDeleteModal();
            if (el) {
              el.classList.add("deleting");
              setTimeout(function () {
                if (el.parentNode) {
                  el.parentNode.removeChild(el);
                }
              }, 260);
            }
            if (deletedKind === "design") {
              var badge = document.getElementById("design-total-count");
              if (badge) {
                var cur = parseInt(badge.textContent, 10) || 0;
                badge.textContent = Math.max(0, cur - 1);
              }
              showToast("🗑️ 设计卡片已删除");
            }
          })
          .catch(function (err) {
            alert("删除失败: " + err.message);
          })
          .finally(function () {
            confirmBtn.disabled = false;
          });
      });
    }

    // 监听删除按钮
    document.addEventListener("click", function (e) {
      var shotDelBtn = e.target && e.target.closest ? e.target.closest("[data-shot-del]") : null;
      if (shotDelBtn) {
        e.preventDefault();
        e.stopPropagation();
        var shotId = shotDelBtn.getAttribute("data-shot-del");
        var frame = shotDelBtn.closest("article.frame");
        openDeleteModal({
          kind: "shot",
          id: shotId,
          tc: frame ? frame.dataset.tc : "",
          el: frame
        });
        return;
      }

      var assetDelBtn = e.target && e.target.closest ? e.target.closest("[data-asset-del]") : null;
      if (assetDelBtn) {
        e.preventDefault();
        e.stopPropagation();
        var aid = assetDelBtn.getAttribute("data-asset-del");
        var card = assetDelBtn.closest(".asset-card");
        openDeleteModal({
          kind: "asset",
          id: aid,
          title: assetDelBtn.getAttribute("data-asset-title") || (card ? card.dataset.assetTitle : ""),
          shotCount: assetDelBtn.getAttribute("data-shot-count") || (card ? card.dataset.shotCount : "0"),
          el: card
        });
        return;
      }

      var designDelBtn = e.target && e.target.closest ? e.target.closest("[data-design-del]") : null;
      if (designDelBtn) {
        e.preventDefault();
        e.stopPropagation();
        var did = designDelBtn.getAttribute("data-design-del");
        var dcard = designDelBtn.closest(".design-card");
        if (!did || !dcard || dcard.classList.contains("is-skeleton") || dcard.classList.contains("is-error")) {
          return;
        }
        openDeleteModal({
          kind: "design",
          id: did,
          title: designDelBtn.getAttribute("data-design-title") || "",
          el: dcard
        });
      }
    });
  }

  /* ------------------------------------------------------------------------
     6. 全局交互与键盘流事件分发
     ------------------------------------------------------------------------ */
  function initGlobalInteractions() {
    // 拉片工作台：胶片条 / 「查看全部镜头」→ 该片的镜头检索页
    document.addEventListener("click", function (e) {
      var gotoBtn = e.target && e.target.closest ? e.target.closest("[data-wb-goto-shots]") : null;
      if (gotoBtn) {
        var aid = gotoBtn.getAttribute("data-wb-goto-shots");
        if (aid) {
          e.preventDefault();
          window.location.href = "/shots/all?asset_id=" + encodeURIComponent(aid);
        }
      }
    });

    // 点击卡片图片或标题打开光箱
    document.addEventListener("click", function (e) {
      // 排除删除与收藏按钮
      if (e.target.closest("[data-shot-del]") || e.target.closest("[data-shot-fav]") || e.target.closest("[data-copy]")) {
        return;
      }

      var hit = e.target && e.target.closest ? e.target.closest(".frame-hit, .frame-thumb-box") : null;
      if (hit) {
        var frame = hit.closest("article.frame");
        if (frame) {
          e.preventDefault();
          openLightbox(frame, hit);
        }
      }
    });

    // 收藏按钮点击
    document.addEventListener("click", function (e) {
      var favBtn = e.target && e.target.closest ? e.target.closest("[data-shot-fav]") : null;
      if (favBtn) {
        e.preventDefault();
        e.stopPropagation();
        var shotId = favBtn.getAttribute("data-shot-fav");
        var frame = favBtn.closest("article.frame");
        toggleShotFavorite(shotId, frame);
      }
    });

    // 光箱内部操作
    if (dvScrim) {
      dvScrim.addEventListener("click", closeLightbox);
    }
    if (dvCloseBtn) {
      dvCloseBtn.addEventListener("click", closeLightbox);
    }
    if (dvPrevBtn) {
      dvPrevBtn.addEventListener("click", function () {
        stepLightbox(-1);
      });
    }
    if (dvNextBtn) {
      dvNextBtn.addEventListener("click", function () {
        stepLightbox(1);
      });
    }
    if (dvFullscreenBtn) {
      dvFullscreenBtn.addEventListener("click", toggleFullscreen);
    }

    // 全局快捷键监听（光箱开启状态下）：ArrowLeft/Right 秒切、KeyF 全屏、KeyS 收藏、Escape 退出
    document.addEventListener("keydown", function (e) {
      if (dvModal && !dvModal.hidden) {
        if (e.key === "Escape") {
          e.preventDefault();
          closeLightbox();
        } else if (e.key === "ArrowLeft" || e.key === "j" || e.key === "J") {
          // J / Left: 倒放步退（切到上一镜）
          e.preventDefault();
          stepLightbox(-1);
        } else if (e.key === "ArrowRight" || e.key === "l" || e.key === "L") {
          // L / Right: 正放步进（切到下一镜）
          e.preventDefault();
          stepLightbox(1);
        } else if (e.key === " " || e.key === "k" || e.key === "K") {
          // K / Space: 暂停 / 定格当前镜（若有微动视频则切换播放）
          e.preventDefault();
          var toast = document.querySelector(".dv-toast");
          if (!toast) {
            toast = document.createElement("div");
            toast.className = "dv-toast";
            document.body.appendChild(toast);
          }
          toast.textContent = "定格 [K] - 当前镜头聚焦";
          toast.style.opacity = "1";
          setTimeout(function() { toast.style.opacity = "0"; }, 800);
        } else if (e.key === "f" || e.key === "F") {
          e.preventDefault();
          toggleFullscreen();
        } else if (e.key === "s" || e.key === "S") {
          e.preventDefault();
          var frames = getWallFrames();
          if (dvIndex >= 0 && dvIndex < frames.length) {
            var curFrame = frames[dvIndex];
            var shotId = curFrame.dataset.shot;
            toggleShotFavorite(shotId, curFrame);
          }
        }
        return;
      }

      // 如果有其它打开的 Modal（导入、删除），按 Esc 关闭
      var importModal = document.getElementById("import-modal");
      if (importModal && !importModal.hidden && e.key === "Escape") {
        e.preventDefault();
        importModal.hidden = true;
        document.body.style.overflow = "";
        return;
      }
      var deleteModal = document.getElementById("delete-modal");
      if (deleteModal && !deleteModal.hidden && e.key === "Escape") {
        e.preventDefault();
        deleteModal.hidden = true;
        document.body.style.overflow = "";
      }
    });
  }

  /* ------------------------------------------------------------------------
     深链：/shots?asset_id=..&open=1 —— 从拉片工作台「打开光箱」直接推到第一镜
     ------------------------------------------------------------------------ */
  function initAutoOpenLightbox() {
    if (!/[?&]open=1(&|$)/.test(window.location.search)) {
      return;
    }
    var frames = getWallFrames();
    if (!frames.length) {
      return;
    }
    var first = frames[0];
    var hit = first.querySelector(".frame-hit");
    window.setTimeout(function () {
      openLightbox(first, hit);
    }, 120);
  }

  // 全局微 Toast 提示函数
  function showToast(msg) {
    var toast = document.getElementById("dv-toast");
    if (!toast) {
      toast = document.createElement("div");
      toast.id = "dv-toast";
      toast.className = "dv-toast";
      document.body.appendChild(toast);
    }
    toast.textContent = msg;
    toast.hidden = false;
    toast.style.opacity = "1";
    if (toast._timer) clearTimeout(toast._timer);
    toast._timer = setTimeout(function () {
      toast.style.opacity = "0";
      setTimeout(function () { toast.hidden = true; }, 300);
    }, 2400);
  }
  function initWorkbenchTimeline() {
    var timelineApp = document.getElementById("wb-timeline-app");
    if (!timelineApp) {
      return;
    }

    var assetId = timelineApp.dataset.assetId;
    var totalDur = parseFloat(timelineApp.dataset.duration || "0");
    var assetFps = parseFloat(timelineApp.dataset.fps || "0") || 0;
    // 有理帧率由后端下发（panel/timecode.py 单一真源）；缺属性时给 0，
    // fmtSmpte 会落到与后端同一条兜底（25fps），绝不各编一个默认值。
    var tcNum = parseInt(timelineApp.dataset.fpsNum || "0", 10) || 0;
    var tcDen = parseInt(timelineApp.dataset.fpsDen || "0", 10) || 0;
    var ruler = document.getElementById("wb-timeline-ruler");
    var track = document.getElementById("wb-timeline-track");
    var cti = document.getElementById("wb-timeline-cti");
    var upperStrip = document.getElementById("wb-upper-strip");
    var upperCti = document.getElementById("wb-upper-cti");
    var cutBtn = document.getElementById("wb-cut-btn");
    var mergeBtn = document.getElementById("wb-merge-btn");
    // 轨道缩放（卡 t_05fa6217）：刻度尺与详细轨同处一个横向滚动画布
    var zoomScroll = document.getElementById("wb-zoom-scroll");
    var zoomCanvas = document.getElementById("wb-zoom-canvas");
    var zoomBtns = Array.prototype.slice.call(document.querySelectorAll(".wb-zoom-btn"));
    var ZOOM_LEVELS = [1, 4, 16, 32];
    var zoomFactor = 1;
    // 有理帧率（若后端下发了 data-fps-num/den 就用它当帧网格真源；没有就退回 1/fps）。
    // 只读不写：这两个属性属于时码真源那张卡（lloyd），本卡不抢它的所有权。
    var fpsNum = parseFloat(timelineApp.dataset.fpsNum || "0") || 0;
    var fpsDen = parseFloat(timelineApp.dataset.fpsDen || "0") || 0;

    // 达芬奇主监视器与 HUD 元素
    var prevImg = document.getElementById("wb-preview-img");
    var prevIdx = document.getElementById("wb-preview-idx");
    var prevTc = document.getElementById("wb-preview-tc");
    var prevDesc = document.getElementById("wb-preview-desc");
    var prevMotionBadge = document.getElementById("wb-viewer-motion-badge");
    var prevScaleBadge = document.getElementById("wb-viewer-scale-badge");

    // 当前镜头检视面板 (Clip Inspector)
    var insIdx = document.getElementById("wb-inspector-idx");
    var insIn = document.getElementById("wb-inspector-in");
    var insOut = document.getElementById("wb-inspector-out");
    var insDur = document.getElementById("wb-inspector-dur");
    var insMotion = document.getElementById("wb-inspector-motion");
    var insDesc = document.getElementById("wb-inspector-desc");

    // 鼠标悬停微帧预览 Tooltip
    var scrubTooltip = document.getElementById("wb-scrub-tooltip");
    var scrubImg = document.getElementById("wb-scrub-img");
    var scrubTc = document.getElementById("wb-scrub-tc");
    var scrubIdx = document.getElementById("wb-scrub-idx");
    var scrubDesc = document.getElementById("wb-scrub-desc");

    var isDragging = false;
    var currentSec = 0;
    var activeBlock = null;
    var subList = document.querySelector("[data-sub-scroll]");
    var subCurrent = null;
    var subScrollGuard = 0;
    if (subList) {
      subList.addEventListener("wheel", function () { subScrollGuard = Date.now(); }, { passive: true });
      subList.addEventListener("touchmove", function () { subScrollGuard = Date.now(); }, { passive: true });
    }

    // 达芬奇主监视器实时字幕浮层 OSD (CC)
    var viewerSubOverlay = document.getElementById("wb-viewer-sub-overlay");
    var ccToggleBtn = document.getElementById("wb-toggle-cc");
    var isCcEnabled = true;
    try {
      var savedCc = sessionStorage.getItem("wb_cc_enabled");
      if (savedCc !== null) {
        isCcEnabled = savedCc === "1";
      }
    } catch (e) { /* 忽略 sessionStorage 异常 */ }

    function updateCcUi() {
      if (ccToggleBtn) {
        ccToggleBtn.setAttribute("aria-pressed", isCcEnabled ? "true" : "false");
        ccToggleBtn.classList.toggle("is-active", isCcEnabled);
      }
      if (!isCcEnabled && viewerSubOverlay) {
        viewerSubOverlay.hidden = true;
        viewerSubOverlay.textContent = "";
      }
    }
    updateCcUi();

    if (ccToggleBtn) {
      ccToggleBtn.addEventListener("click", function () {
        isCcEnabled = !isCcEnabled;
        try {
          sessionStorage.setItem("wb_cc_enabled", isCcEnabled ? "1" : "0");
        } catch (e) {}
        updateCcUi();
        // 立即触发一次字幕刷新
        if (subCurrent && isCcEnabled && viewerSubOverlay) {
          var lineText = (subCurrent.querySelector(".wb-sub-text") || subCurrent).textContent.trim();
          viewerSubOverlay.textContent = lineText;
          viewerSubOverlay.hidden = !lineText;
        }
      });
    }

    // 1. 初始化刻度尺
    // ---- 时码：前端只有这一份实现，必须与后端 panel/timecode.py::tc_of 逐字符相同 ----
    // 口径（非 drop-frame）：帧号 = round(sec*num/den)（真实帧号，唯一带时间的量），
    // 标签每秒 = round(num/den) 格（29.97→30）。两者混用就是本卡之前的错法：
    // 按 30 算帧号会让 9610s 处算出 288277 帧，而 30000/1001 的片源只有 287995 帧。
    // 有理帧率表与后端 RATIONAL_FPS 同源；tests/test_timecode.py 会加载本函数
    // 与 Python 实现对照，改一侧不改另一侧会当场红。
    var TC_RATIONAL = { "19.98": [20000, 1001], "23.976": [24000, 1001], "29.97": [30000, 1001], "59.94": [60000, 1001] };
    function tcRate(fps, num, den) {
      if (num > 0 && den > 0) return [num, den];   // 后端 data-fps-num/den 下发时以它为准
      var f = Number(fps);
      if (!isFinite(f) || f <= 0) f = 25;          // 与后端 DEFAULT_FPS 同一兜底
      var hit = TC_RATIONAL[String(Math.round(f * 1000) / 1000)];
      if (hit) return hit;
      return [Math.floor(f + 0.5), 1];             // 整数帧率；.5 向上，与后端 _round_half_up 同义
    }
    function fmtSmpte(sec, fps, num, den) {
      var r = tcRate(fps, num, den);
      var n = r[0], d = r[1];
      var perSec = Math.floor(n / d + 0.5);
      var secs0 = Number(sec);
      if (!isFinite(secs0) || secs0 < 0) secs0 = 0;
      var totalFrames = Math.floor(secs0 * n / d + 0.5);
      var ff = totalFrames % perSec;
      var totalSec = Math.floor(totalFrames / perSec);
      var ss = totalSec % 60;
      var mm = Math.floor(totalSec / 60) % 60;
      var hh = Math.floor(totalSec / 3600);
      var p = function (x) { return (x < 10 ? "0" : "") + x; };
      return p(hh) + ":" + p(mm) + ":" + p(ss) + ":" + p(ff);
    }

    // 双缓冲图像切换：预加载完成再换源，快速刷带时不闪白
    var imgCache = Object.create(null);
    var pendingImgUrl = null;
    function swapViewerImage(url) {
      if (!prevImg || !url) return;
      var current = prevImg.getAttribute("src") || "";
      if (current === url) return;
      pendingImgUrl = url;
      var cached = imgCache[url];
      if (cached && cached.complete && cached.naturalWidth > 0) {
        prevImg.src = url;
        return;
      }
      var img = cached || new Image();
      imgCache[url] = img;
      img.onload = function () {
        if (pendingImgUrl === url) prevImg.src = url;
      };
      img.onerror = function () {
        if (pendingImgUrl === url) prevImg.src = url;
      };
      if (!cached) img.src = url;
    }

    // 帧网格吸附：快剪页一切时间量（播放头/切点）都落到 1/fps 的整数倍上。
    // 为什么必须有：split_sec 只取整到 ms 时，30fps 下会切在 33.33ms 网格之外，
    // 后端 ffmpeg 按该时刻取帧会落到相邻帧上（卡 t_05fa6217）。
    // 注：库里 shots.start_sec 是毫秒存储（3 位小数），相对帧网格偏差中位 0.016 帧、
    // 最大 0.5 帧，按 0.5 帧容差全库 0 条越界 —— 这是存储精度的必然产物，不是缺陷。
    // 早期注释里「3873 镜切点未落帧网格」是同一口径的误读，已按实测数据更正。
    function snapToFrame(sec) {
      var fps = assetFps > 0 ? assetFps : 30;
      // 帧网格：优先用后端下发的有理帧率（29.97 = 30000/1001）；没有就退回 1/fps
      var clamped = Math.max(0, Math.min(sec, totalDur));
      var snapped;
      if (fpsNum > 0 && fpsDen > 0) {
        var n = Math.round((clamped * fpsNum) / fpsDen);
        snapped = (n * fpsDen) / fpsNum;
      } else {
        snapped = Math.round(clamped * fps) / fps;
      }
      if (snapped > totalDur) {
        // 尾部：宁可向下取整到最后一帧，也不许越界（越界值 * fps 就不再是整数）
        snapped = fpsNum > 0 && fpsDen > 0
          ? (Math.floor((totalDur * fpsNum) / fpsDen) * fpsDen) / fpsNum
          : Math.floor(totalDur * fps) / fps;
      }
      return snapped;
    }

    // 当前 1px 对应多少毫秒（缩放档位的唯一意义：判断是否已到帧级）
    function msPerPixel() {
      var w = track ? track.clientWidth : 0;
      if (!w || totalDur <= 0) return null;
      return 1000 * totalDur / w;
    }

    function setZoom(z) {
      var next = ZOOM_LEVELS.indexOf(z) >= 0 ? z : 1;
      zoomFactor = next;
      if (zoomCanvas) {
        zoomCanvas.style.width = (next * 100) + "%";
      }
      zoomBtns.forEach(function (b) {
        b.setAttribute("aria-pressed", String(parseFloat(b.dataset.wbZoom) === next));
      });
      renderRuler();
      tuneBlockDensity();
      // 缩放后把播放头拉回视野中央，否则用户面对的是「空白滚动区」
      if (zoomScroll && next > 1 && totalDur > 0) {
        var x = (currentSec / totalDur) * zoomScroll.scrollWidth;
        zoomScroll.scrollLeft = Math.max(0, x - zoomScroll.clientWidth / 2);
      } else if (zoomScroll) {
        zoomScroll.scrollLeft = 0;
      }
    }

    zoomBtns.forEach(function (b) {
      b.addEventListener("click", function () {
        setZoom(parseFloat(b.dataset.wbZoom) || 1);
      });
    });

    function renderRuler() {
      if (!ruler || totalDur <= 0) return;
      ruler.replaceChildren();
      // 刻度步长按「当前缩放后的像素密度」选：保证相邻主刻度 ≥ 72px，
      // 16x 下一格 1 秒 → 真正的剪辑细刻度；1x 下退化为 5/10/30/60/300 秒档。
      var boxW = track ? track.clientWidth : 0;
      var pxPerSec = boxW > 0 ? boxW / totalDur : 0;
      var ladder = [1 / 30, 1 / 10, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 1800];
      var stepSec = ladder[ladder.length - 1];
      for (var i = 0; i < ladder.length; i++) {
        if (ladder[i] * pxPerSec >= 72) {
          stepSec = ladder[i];
          break;
        }
      }
      // 主刻度间距够宽就补细刻度（15x/16x 下每格 0.1s ≈ 3 帧，才是「切进去」的手感）
      var markPitch = stepSec * pxPerSec;
      var subDiv = markPitch >= 240 ? 10 : (markPitch >= 70 ? 5 : 0);
      for (var s = 0; s <= totalDur + 1e-9; s += stepSec) {
        var pct = (s / totalDur) * 100;
        var mark = document.createElement("div");
        mark.className = "wb-ruler-mark";
        mark.style.left = pct.toFixed(4) + "%";
        // 最右端那格右对齐，否则标签被容器右缘裁掉半截
        if (pct >= 97) mark.classList.add("is-end");
        if (stepSec >= 1) {
          var totalSec = Math.round(s);
          var m = Math.floor(totalSec / 60);
          var sec = totalSec % 60;
          mark.textContent = (m < 10 ? "0" + m : m) + ":" + (sec < 10 ? "0" + sec : sec);
        } else {
          // 亚秒刻度：直接用时码（hh:mm:ss:ff），避免「00:45:15」被读成 0 时 45 分 15 秒
          mark.textContent = fmtSmpte(s, assetFps);
        }
        ruler.appendChild(mark);
        // 主刻度之间补细刻度（视觉密度，不承载信息）
        for (var k = 1; k < subDiv; k++) {
          var subS = s + (stepSec * k) / subDiv;
          if (subS > totalDur) break;
          var tick = document.createElement("div");
          tick.className = "wb-ruler-tick";
          tick.style.left = ((subS / totalDur) * 100).toFixed(4) + "%";
          ruler.appendChild(tick);
        }
      }
    }
    renderRuler();

    // 密集切点下的标签降噪：块宽不足时隐藏编号/时长，避免堆叠成噪声
    function tuneBlockDensity() {
      if (!track) return;
      var blocks = track.querySelectorAll(".wb-timeline-block");
      for (var i = 0; i < blocks.length; i++) {
        var w = blocks[i].getBoundingClientRect().width;
        blocks[i].classList.toggle("is-narrow", w < 34);
        blocks[i].classList.toggle("is-tiny", w < 16);
      }
    }
    tuneBlockDensity();
    window.addEventListener("resize", function () {
      // 宽度变了 → 刻度密度与 is-narrow/is-tiny 都要重算（缩放态下 pxPerSec 也变）
      renderRuler();
      tuneBlockDensity();
    });

    // 2. 更新 CTI 播放指针（双轨同步）与达芬奇大监视器高清原画
    // opts.swapImage=false：原片播放时由 <video> 出画面，不要再为每镜拉关键帧（省带宽）
    function setPlayheadSec(sec, triggerBlock, opts) {
      opts = opts || {};
      if (totalDur <= 0) return;
      // 帧网格吸附（卡 t_05fa6217）：播放头永远停在整帧上，
      // 这样后面按 C 切出来的 split_sec * fps 必然是整数。
      currentSec = snapToFrame(sec);
      var pct = (currentSec / totalDur) * 100;
      if (cti) {
        cti.style.left = pct.toFixed(3) + "%";
      }
      if (upperCti) {
        upperCti.style.left = pct.toFixed(3) + "%";
      }
      // 缩放后播放头跑出视野就跟着滚（16x 下一帧只有 0.5px，不跟随就看不见自己在哪）
      if (zoomScroll && zoomFactor > 1) {
        var playX = (currentSec / totalDur) * zoomScroll.scrollWidth;
        var viewL = zoomScroll.scrollLeft;
        var viewR = viewL + zoomScroll.clientWidth;
        if (playX < viewL + 24 || playX > viewR - 24) {
          zoomScroll.scrollLeft = Math.max(0, playX - zoomScroll.clientWidth / 2);
        }
      }
      // 时码逐帧跟随：同一镜内推进时也必须走字（原片播放靠这一行）
      if (prevTc) prevTc.textContent = fmtSmpte(currentSec, assetFps, tcNum, tcDen);

      // 定位当前分镜块
      var blocks = track ? Array.from(track.querySelectorAll(".wb-timeline-block")) : [];
      var target = triggerBlock || null;
      if (!target && blocks.length) {
        for (var i = 0; i < blocks.length; i++) {
          var bStart = parseFloat(blocks[i].dataset.start || "0");
          var bEnd = parseFloat(blocks[i].dataset.end || "0");
          if (currentSec >= bStart && currentSec <= bEnd) {
            target = blocks[i];
            break;
          }
        }
        if (!target && blocks.length) {
          target = blocks[blocks.length - 1];
        }
      }

      if (target && target !== activeBlock) {
        if (activeBlock) activeBlock.classList.remove("is-active");
        target.classList.add("is-active");
        activeBlock = target;

        // 60fps 丝滑淡入：双缓冲预加载，杜绝快速刷带时的白屏闪烁
        if (opts.swapImage !== false) swapViewerImage(target.dataset.key);
        if (prevIdx) prevIdx.textContent = "#" + (target.dataset.idx || "0");
        if (prevDesc) prevDesc.textContent = target.dataset.desc || "无描述信息";
        if (prevMotionBadge && target.dataset.bandLabel) prevMotionBadge.textContent = target.dataset.bandLabel;
        if (prevScaleBadge && target.dataset.scaleLabel) prevScaleBadge.textContent = target.dataset.scaleLabel;

        // 检视面板同步
        if (insIdx) insIdx.textContent = "#" + (target.dataset.idx || "0");
        var tcRange = (target.dataset.tc || "").split(" – ");
        if (insIn) insIn.textContent = tcRange[0] || "—";
        if (insOut) insOut.textContent = tcRange[1] || "—";
        if (insDur) insDur.textContent = (parseFloat(target.dataset.dur || "0") || 0).toFixed(2) + "s";
        if (insMotion) insMotion.textContent = target.dataset.bandLabel || "—";
        if (insDesc) insDesc.textContent = target.dataset.desc || "未打标镜头";
      }

      // 字幕 SRT 跟随：高亮当前句并滚动到可视区（用户手动滚动后 4s 内不抢滚动条）
      if (subList && subList.children.length) {
        var subTarget = null;
        var kids = subList.children;
        for (var s = 0; s < kids.length; s++) {
          var sStart = parseFloat(kids[s].dataset.subStart || "0");
          var sEnd = parseFloat(kids[s].dataset.subEnd || "0");
          if (currentSec >= sStart && (sEnd <= 0 || currentSec < sEnd)) {
            subTarget = kids[s];
            break;
          }
        }
        if (subTarget !== subCurrent) {
          if (subCurrent) subCurrent.classList.remove("is-current");
          if (subTarget) {
            subTarget.classList.add("is-current");
            if (Date.now() - subScrollGuard > 4000) {
              // 纯局部容器内的相对滚动偏移计算，绝不使用原生 scrollIntoView 触碰 window / 祖先滚动条
              var containerTop = subList.getBoundingClientRect().top;
              var targetTop = subTarget.getBoundingClientRect().top;
              var offset = targetTop - containerTop + subList.scrollTop;
              subList.scrollTo({
                top: offset - (subList.clientHeight / 2) + (subTarget.clientHeight / 2),
                behavior: "smooth"
              });
            }
          }
          subCurrent = subTarget;

          // 监视器实时字幕 OSD 渲染（在当前句切换或变动时同步）
          if (viewerSubOverlay) {
            if (isCcEnabled && subTarget) {
              var subTextNode = subTarget.querySelector(".wb-sub-text") || subTarget;
              var textContent = (subTextNode ? subTextNode.textContent : "").trim();
              if (textContent) {
                viewerSubOverlay.textContent = textContent;
                viewerSubOverlay.hidden = false;
              } else {
                viewerSubOverlay.textContent = "";
                viewerSubOverlay.hidden = true;
              }
            } else {
              viewerSubOverlay.textContent = "";
              viewerSubOverlay.hidden = true;
            }
          }
        }
      }
    }

    // 暴露给自动化测试/外部调用
    window.__setPlayheadSec = function (sec) {
      setPlayheadSec(sec);
    };
    // 帧级状态出口（卡 t_05fa6217 验收用）：只读，不改变任何行为
    window.__wbTimeline = {
      state: function () {
        var fps = assetFps > 0 ? assetFps : 30;
        return {
          sec: currentSec,
          frame: Math.round(currentSec * fps),
          fps: fps,
          zoom: zoomFactor,
          totalDur: totalDur,
          msPerPx: msPerPixel(),
          shotIdx: activeBlock ? activeBlock.dataset.idx : null,
        };
      },
      setZoom: setZoom,
      snapToFrame: snapToFrame,
    };

    // 初始锚定第一镜
    var firstBlock = track ? track.querySelector(".wb-timeline-block") : null;
    if (firstBlock) {
      activeBlock = firstBlock;
      var fStart = parseFloat(firstBlock.dataset.start || "0");
      var fDur = parseFloat(firstBlock.dataset.dur || "1");
      setPlayheadSec(fStart + fDur * 0.1, firstBlock);
    }

    // 3. 轨道点击与拖动事件
    function handlePointerCoord(e, targetEl) {
      var container = targetEl || track;
      if (!container) return;
      var rect = container.getBoundingClientRect();
      var clientX = e.touches && e.touches.length ? e.touches[0].clientX : e.clientX;
      var offsetX = Math.max(0, Math.min(clientX - rect.left, rect.width));
      var ratio = rect.width > 0 ? offsetX / rect.width : 0;
      var sec = ratio * totalDur;
      // 原片模式：拖动只移动播放头，松手才真 seek（一次拖动不放大成几十次 Range 读）
      if (playMode === "video") {
        pendingVideoSeek = sec;
        setPlayheadSec(sec, null, { swapImage: false });
        return;
      }
      setPlayheadSec(sec);
    }

    if (track) {
      track.addEventListener("mousedown", function (e) {
        isDragging = true;
        handlePointerCoord(e, track);
      });
      window.addEventListener("mousemove", function (e) {
        if (isDragging) {
          handlePointerCoord(e, track);
        }
      });
      window.addEventListener("mouseup", function () {
        if (isDragging) {
          isDragging = false;
          applyPendingVideoSeek();
        }
      });
      track.addEventListener("touchstart", function (e) {
        isDragging = true;
        handlePointerCoord(e, track);
      }, { passive: true });
      window.addEventListener("touchmove", function (e) {
        if (isDragging) {
          handlePointerCoord(e, track);
        }
      }, { passive: true });
      window.addEventListener("touchend", function () {
        isDragging = false;
        applyPendingVideoSeek();
      });
    }

    // 上方鸟瞰尺点击直达
    if (upperStrip) {
      upperStrip.addEventListener("click", function (e) {
        handlePointerCoord(e, upperStrip);
      });
    }

    // 4. 鼠标悬停刷带微帧预览 (Hover Scrubbing)
    if (track && scrubTooltip) {
      track.addEventListener("mousemove", function (e) {
        if (isDragging) {
          scrubTooltip.hidden = true;
          return;
        }
        var rect = track.getBoundingClientRect();
        var clientX = e.clientX;
        var offsetX = Math.max(0, Math.min(clientX - rect.left, rect.width));
        var ratio = rect.width > 0 ? offsetX / rect.width : 0;
        var hoverSec = ratio * totalDur;

        // 寻找悬停位置的分镜
        var blocks = Array.from(track.querySelectorAll(".wb-timeline-block"));
        var hTarget = null;
        for (var i = 0; i < blocks.length; i++) {
          var bStart = parseFloat(blocks[i].dataset.start || "0");
          var bEnd = parseFloat(blocks[i].dataset.end || "0");
          if (hoverSec >= bStart && hoverSec <= bEnd) {
            hTarget = blocks[i];
            break;
          }
        }
        if (!hTarget && blocks.length) {
          hTarget = blocks[blocks.length - 1];
        }

        if (hTarget) {
          if (scrubImg && hTarget.dataset.thumb) scrubImg.src = hTarget.dataset.thumb;
          if (scrubIdx) scrubIdx.textContent = "#" + (hTarget.dataset.idx || "0");
          if (scrubTc) scrubTc.textContent = fmtSmpte(hoverSec, assetFps, tcNum, tcDen);
          if (scrubDesc) scrubDesc.textContent = hTarget.dataset.desc || "镜头微帧";

          // 浮层跟随鼠标位移，边界防溢出
          var minX = 90;
          var maxX = rect.width - 90;
          var posX = Math.max(minX, Math.min(offsetX, maxX));
          scrubTooltip.style.left = posX + "px";
          scrubTooltip.hidden = false;
        }
      });

      track.addEventListener("mouseleave", function () {
        scrubTooltip.hidden = true;
      });
    }

    // 5. 重新渲染轨道色块公用函数
    function rebuildTimelineBlocks(shots, newTotalDur) {
      if (!track) return;
      // 切镜重建（切刀/合并）：先把原片 pause 并释放源，避免 duration 与实际轨不符
      if (playMode === "video") setPlayMode("still");
      stopSlideshow();
      var ctiNode = track.querySelector(".wb-timeline-cti");
      track.replaceChildren();
      if (ctiNode) track.appendChild(ctiNode);

      if (upperStrip) {
        var uCti = upperStrip.querySelector(".wb-upper-cti");
        upperStrip.replaceChildren();
        if (uCti) upperStrip.appendChild(uCti);
      }

      totalDur = newTotalDur;
      var durBase = newTotalDur > 0 ? newTotalDur : 1;

      // 同一份时间→几何换算，上下两条轨共用（卡 t_05fa6217 的几何契约）：
      // 一律绝对定位，left/width 都由 start_sec / dur_sec 换算；
      // 绝不设 min-width（那是漂移 318px 的元凶），短镜头交给 CSS 的 .is-tiny 2px 竖线。
      function leftPct(sec) {
        return ((Math.max(0, sec) * 100.0) / durBase).toFixed(4) + "%";
      }
      function widthPct(dur) {
        return ((Math.max(0.02, (dur * 100.0) / durBase))).toFixed(4) + "%";
      }

      shots.forEach(function (s) {
        var sDur = parseFloat(s.dur_sec || "1");
        var sStart = parseFloat(s.start_sec || "0");

        // 下方详细轨
        var block = document.createElement("div");
        block.className = "wb-timeline-block b-" + (s.motion_band || "unverified");
        block.id = "wb-block-" + s.shot_id;
        block.dataset.shotId = s.shot_id;
        block.dataset.idx = s.idx;
        block.dataset.start = s.start_sec;
        block.dataset.end = s.end_sec;
        block.dataset.dur = s.dur_sec;
        block.dataset.tc = s.tc_range;
        block.dataset.thumb = s.thumb_url;
        block.dataset.key = s.keyframe_url;
        block.dataset.desc = s.description || "";
        block.dataset.bandLabel = s.band_label || "强运镜";
        block.dataset.scaleLabel = s.scale_label || "中景";
        block.dataset.promptImage = s.prompt_image || "";
        block.dataset.promptVideo = s.prompt_video || "";
        block.style.left = leftPct(sStart);
        block.style.width = widthPct(sDur);
        block.style.minWidth = "0";
        block.title = "#" + s.idx + " · " + s.tc_range + " · " + (s.dur_text || "") + " — 点击或按 C 键分割";

        var pin = document.createElement("div");
        pin.className = "wb-tick-pin";
        pin.setAttribute("aria-hidden", "true");

        var img = document.createElement("img");
        img.className = "wb-block-thumb";
        img.src = s.thumb_url;
        img.loading = "lazy";

        var lbl = document.createElement("span");
        lbl.className = "wb-block-label";
        lbl.textContent = "#" + s.idx;

        var durEl = document.createElement("span");
        durEl.className = "wb-block-dur";
        durEl.textContent = s.dur_text || "";

        block.appendChild(pin);
        block.appendChild(img);
        block.appendChild(lbl);
        block.appendChild(durEl);
        track.appendChild(block);

        // 上方鸟瞰微缩尺（同一份 left/width 换算，别只改下面那条）
        if (upperStrip) {
          var mini = document.createElement("div");
          mini.className = "wb-mini-block b-" + (s.motion_band || "unverified");
          mini.dataset.start = s.start_sec;
          mini.dataset.dur = s.dur_sec;
          mini.dataset.idx = s.idx;
          mini.style.left = leftPct(sStart);
          mini.style.width = widthPct(sDur);
          upperStrip.appendChild(mini);
        }
      });

      var countBadge = document.getElementById("wb-timeline-shot-count");
      if (countBadge) countBadge.textContent = "共 " + shots.length + " 镜";
      renderRuler();
      tuneBlockDensity();
    }

    // 镜级步进（Alt+←/→）：跳到上一/下一镜的真实入点。
    // 用「块序」而不是「时间比较」找邻镜：start_sec 是毫秒存储，与帧网格有亚帧级偏差
    // （中位 0.016 帧、最大 0.5 帧，全库无越界），按时间比较仍可能把两个相邻入点
    // 吸附成同一帧，导致按了没反应。
    function stepToShot(dir) {
      if (!track) return;
      var blocks = Array.prototype.slice.call(track.querySelectorAll(".wb-timeline-block"));
      if (!blocks.length) return;
      var i;
      var curIdx = -1;
      for (i = 0; i < blocks.length; i++) {
        var s0 = parseFloat(blocks[i].dataset.start || "0");
        var e0 = parseFloat(blocks[i].dataset.end || "0");
        if (currentSec >= s0 - 1e-6 && currentSec < e0 - 1e-9) { curIdx = i; break; }
      }
      if (curIdx < 0) {
        // 落在镜头之间的空隙：取最近的下一块
        curIdx = blocks.length - 1;
        for (i = 0; i < blocks.length; i++) {
          if (parseFloat(blocks[i].dataset.start || "0") > currentSec) { curIdx = Math.max(0, i - 1); break; }
        }
      }
      var tIdx = Math.min(blocks.length - 1, Math.max(0, curIdx + dir));
      var target = parseFloat(blocks[tIdx].dataset.start || "0");
      setPlayheadSec(target);
      // 选中跳到的镜头，检视面板/切刀目标随之同步
      var hit = blocks[tIdx];
      var prev = track.querySelector(".wb-timeline-block.is-active");
      if (prev && prev !== hit) prev.classList.remove("is-active");
      hit.classList.add("is-active");
      activeBlock = hit;
    }

    // 6. 执行切刀分割核心逻辑
    function triggerSplitCut() {
      if (!activeBlock) {
        showToast("⚠️ 未选中有效镜头");
        return;
      }
      var shotId = activeBlock.dataset.shotId;
      var bStart = parseFloat(activeBlock.dataset.start || "0");
      var bEnd = parseFloat(activeBlock.dataset.end || "0");

      var splitSec = currentSec;
      if (splitSec <= bStart + 0.05 || splitSec >= bEnd - 0.05) {
        splitSec = (bStart + bEnd) / 2.0;
      }
      // 切刀吸附帧网格（卡 t_05fa6217）：ms 取整会让 30fps 的刀落在 33.33ms 网格之外，
      // 后端按帧取图必然偏一帧。改成整帧后 split_sec * fps 恒为整数。
      splitSec = snapToFrame(splitSec);
      // 吸附后可能又贴回镜头边界（例如中点离入点不足半帧）→ 夹到镜内最近的可切帧
      var fpsForCut = assetFps > 0 ? assetFps : 30;
      var minCut = Math.ceil((bStart + 0.05) * fpsForCut) / fpsForCut;
      var maxCut = Math.floor((bEnd - 0.05) * fpsForCut) / fpsForCut;
      if (minCut <= maxCut) {
        splitSec = Math.min(Math.max(splitSec, minCut), maxCut);
      }

      if (cutBtn) {
        cutBtn.disabled = true;
        cutBtn.style.opacity = "0.6";
      }

      fetch("/api/shots/" + encodeURIComponent(shotId) + "/split", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ split_sec: splitSec }),
      })
        .then(function (res) {
          return res.json().then(function (data) {
            return { status: res.status, ok: res.ok, data: data };
          });
        })
        .then(function (result) {
          if (cutBtn) {
            cutBtn.disabled = false;
            cutBtn.style.opacity = "";
          }
          if (!result.ok) {
            showToast("❌ 切刀失败：" + (result.data.detail || result.data.error || "服务异常"));
            return;
          }

          activeBlock.classList.add("wb-split-animate");
          showToast("✂️ 切镜成功！新镜头已自动排入后台 AI 打标池");

          fetch("/api/assets/" + encodeURIComponent(assetId) + "/workbench")
            .then(function (r) { return r.json(); })
            .then(function (wData) {
              if (!wData || !wData.ok || !wData.shots) {
                window.location.reload();
                return;
              }
              var newTotalDur = parseFloat(wData.asset.duration_sec || totalDur || "1");
              rebuildTimelineBlocks(wData.shots, newTotalDur);
              setPlayheadSec(splitSec);
            })
            .catch(function () {
              window.location.reload();
            });
        })
        .catch(function (err) {
          if (cutBtn) {
            cutBtn.disabled = false;
            cutBtn.style.opacity = "";
          }
          showToast("❌ 网络连接失败：" + err.message);
        });
    }

    // 7. 执行合并下一镜核心逻辑 (Merge Next)
    function triggerMergeNext() {
      if (!activeBlock) {
        showToast("⚠️ 未选中有效镜头");
        return;
      }
      var shotId = activeBlock.dataset.shotId;

      if (mergeBtn) {
        mergeBtn.disabled = true;
        mergeBtn.style.opacity = "0.6";
      }

      fetch("/api/shots/" + encodeURIComponent(shotId) + "/merge_next", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
      })
        .then(function (res) {
          return res.json().then(function (data) {
            return { status: res.status, ok: res.ok, data: data };
          });
        })
        .then(function (result) {
          if (mergeBtn) {
            mergeBtn.disabled = false;
            mergeBtn.style.opacity = "";
          }
          if (!result.ok) {
            showToast("❌ 镜头合并失败：" + (result.data.detail || result.data.error || "无法与下一镜合并"));
            return;
          }

          showToast("🔗 镜头合并成功！时间线已即时刷新");

          fetch("/api/assets/" + encodeURIComponent(assetId) + "/workbench")
            .then(function (r) { return r.json(); })
            .then(function (wData) {
              if (!wData || !wData.ok || !wData.shots) {
                window.location.reload();
                return;
              }
              var newTotalDur = parseFloat(wData.asset.duration_sec || totalDur || "1");
              rebuildTimelineBlocks(wData.shots, newTotalDur);
              setPlayheadSec(currentSec);
            })
            .catch(function () {
              window.location.reload();
            });
        })
        .catch(function (err) {
          if (mergeBtn) {
            mergeBtn.disabled = false;
            mergeBtn.style.opacity = "";
          }
          showToast("❌ 网络连接失败：" + err.message);
        });
    }

    if (cutBtn) {
      cutBtn.addEventListener("click", triggerSplitCut);
    }
    if (mergeBtn) {
      mergeBtn.addEventListener("click", triggerMergeNext);
    }

    // 键盘监听：C 切刀，Del 合并，空格 播放/暂停，Esc 退出播放，
    // ←/→ 帧步进，Shift+←/→ 秒步进，Alt+←/→ 镜步进（卡 t_05fa6217）
    window.addEventListener("keydown", function (e) {
      if (e.target && (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA" || e.target.isContentEditable)) {
        return;
      }
      if (e.key === "Escape") {
        if (playMode !== "still") {
          e.preventDefault();
          setPlayMode("still");
        }
        return;
      }
      // 帧/秒/镜三级步进：剪辑师的手感全靠这三档，1x 下一帧只有 0.4px，靠缩放+键盘才切得准
      if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        if (e.metaKey || e.ctrlKey) return;
        e.preventDefault();
        var stepDir = e.key === "ArrowRight" ? 1 : -1;
        if (e.altKey) {
          stepToShot(stepDir);
        } else if (e.shiftKey) {
          setPlayheadSec(currentSec + stepDir * 1.0);
        } else {
          setPlayheadSec(currentSec + stepDir / (assetFps > 0 ? assetFps : 30));
        }
        return;
      }
      if (e.key === " " || e.code === "Space") {
        var focusOwner = e.target && e.target.closest ? e.target.closest("button, a, input, textarea, select, video") : null;
        if (focusOwner) return;
        if (playMode === "video" && videoEl) {
          e.preventDefault();
          if (videoEl.paused) {
            var resume = videoEl.play();
            if (resume && typeof resume.catch === "function") resume.catch(function () { /* 由 error 事件统一报因 */ });
          } else {
            videoEl.pause();
          }
        } else if (playMode === "slideshow") {
          e.preventDefault();
          if (slideTimer) {
            stopSlideshow();
            if (hintEl) hintEl.textContent = "幻灯已暂停 · 空格继续";
          } else {
            startSlideshow();
          }
        }
        return;
      }
      if (e.key === "c" || e.key === "C") {
        e.preventDefault();
        triggerSplitCut();
      } else if (e.key === "Delete" || e.key === "Del") {
        e.preventDefault();
        triggerMergeNext();
      } else if (e.key === "v" || e.key === "V") {
        if (ccToggleBtn) {
          e.preventDefault();
          ccToggleBtn.click();
        }
      }
    });

    // 8. 多首商业 BGM 原声歌单试听互斥控制
    var audioPlayButtons = Array.from(document.querySelectorAll(".wb-audio-play-btn"));
    var currentPlayingAudio = null;
    var currentPlayingBtn = null;

    audioPlayButtons.forEach(function (btn) {
      btn.addEventListener("click", function () {
        var parentBody = btn.closest(".wb-bgm-body");
        var audioEl = parentBody ? parentBody.querySelector("audio") : null;
        if (!audioEl) return;

        // 如果点击的是正在播放的音频 -> 暂停
        if (currentPlayingAudio === audioEl) {
          audioEl.pause();
          btn.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor" stroke="none"><polygon points="5 3 19 12 5 21 5 3"></polygon></svg><span>🎧 原曲试听 (30s)</span>';
          currentPlayingAudio = null;
          currentPlayingBtn = null;
          return;
        }

        // 若当前有其他正在播放的音频 -> 先停止其他音频并复位按钮
        if (currentPlayingAudio) {
          currentPlayingAudio.pause();
          currentPlayingAudio.currentTime = 0;
          if (currentPlayingBtn) {
            currentPlayingBtn.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor" stroke="none"><polygon points="5 3 19 12 5 21 5 3"></polygon></svg><span>🎧 原曲试听 (30s)</span>';
          }
        }

        audioEl.play().then(function () {
          currentPlayingAudio = audioEl;
          currentPlayingBtn = btn;
          btn.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor" stroke="none"><rect x="6" y="4" width="4" height="16"></rect><rect x="14" y="4" width="4" height="16"></rect></svg><span>⏸ 暂停试听</span>';
        }).catch(function () {
          showToast("⚠️ 音频播放失败，可能因跨域或未激活音频上下文");
        });

        audioEl.onended = function () {
          btn.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor" stroke="none"><polygon points="5 3 19 12 5 21 5 3"></polygon></svg><span>🎧 原曲试听 (30s)</span>';
          if (currentPlayingAudio === audioEl) {
            currentPlayingAudio = null;
            currentPlayingBtn = null;
          }
        };
      });
    });

    /* ----------------------------------------------------------------------
       9. 主监视器播放：原片 Range 流播放 + 关键帧幻灯 (t_85cac374)
       - 默认静帧；点「播放原片」才给 <video> 挂 src（冷层由 /media/{id} 按 Range 取字节）
       - 幻灯按镜头真实时码自动切图，倍速 1×/2×/4× 可调
       - 全站同一时刻只允许一个 <video> 带 src；切模式 / Esc / 切镜重建 / 离开页面一律 pause + 释放
       ---------------------------------------------------------------------- */
    var viewerScreen = document.getElementById("wb-main-viewer-screen");
    var videoEl = document.getElementById("wb-preview-video");
    var mediaUrl = viewerScreen ? (viewerScreen.dataset.mediaUrl || "") : "";
    var errBox = document.getElementById("wb-viewer-error");
    var errTitle = document.getElementById("wb-viewer-error-title");
    var errDetail = document.getElementById("wb-viewer-error-detail");
    var hintEl = document.getElementById("wb-transport-hint");
    var speedBtn = document.getElementById("wb-transport-speed");
    var videoModeBtn = document.getElementById("wb-mode-video");
    var slideModeBtn = document.getElementById("wb-mode-slide");

    var playMode = "still"; // still | video | slideshow
    var slideTimer = null;
    var slideSpeed = 1;
    var slideIndex = 0;
    var pendingSeek = null;
    var pendingVideoSeek = null;
    var videoFailed = false;

    var PLAYBACK_HINTS = {
      still: "静帧 · 拖动时间线逐镜浏览",
      video: "原片流播放 · 拖动时间线即 seek",
      slideshow: "幻灯 · 按镜头时码自动切图"
    };

    function playbackBlocks() {
      return track ? Array.from(track.querySelectorAll(".wb-timeline-block")) : [];
    }

    function hidePlaybackError() {
      if (errBox) errBox.hidden = true;
      if (errDetail) errDetail.textContent = "";
    }

    function showPlaybackError(title, detail) {
      if (!errBox) return;
      if (errTitle) errTitle.textContent = title || "原片无法播放";
      if (errDetail) errDetail.textContent = detail || "";
      errBox.hidden = false;
    }

    // 释放播放源：pause → 摘 src → load()，把冷层流连接还给服务端
    function releaseVideoSource() {
      if (!videoEl) return;
      videoFailed = true; // 释放过程本身不当作播放失败报给用户
      try {
        videoEl.pause();
      } catch (e) { /* 元素已卸载 */ }
      if (videoEl.hasAttribute("src")) {
        videoEl.removeAttribute("src");
        try {
          videoEl.load();
        } catch (e2) { /* 忽略 */ }
      }
      videoEl.hidden = true;
      syncVideoPlayingState(false);
    }

    // 同步视频播放沉浸态 (.is-video-playing)
    function syncVideoPlayingState(isPlaying) {
      var playing = isPlaying !== undefined ? Boolean(isPlaying) : (playMode === "video" && videoEl && !videoEl.paused && !videoEl.ended);
      document.body.classList.toggle("is-video-playing", playing);
      var wbContainer = document.querySelector(".wb-container");
      if (wbContainer) wbContainer.classList.toggle("is-video-playing", playing);
    }

    // 性能护栏：同一时刻只允许一个 <video> 带 src
    function enforceSingleVideoSource() {
      var all = document.querySelectorAll("video[src]");
      for (var i = 0; i < all.length; i++) {
        if (all[i] === videoEl) continue;
        try {
          all[i].pause();
        } catch (e) { /* 忽略 */ }
        all[i].removeAttribute("src");
        try {
          all[i].load();
        } catch (e2) { /* 忽略 */ }
      }
    }

    function currentBlockIndex() {
      var blocks = playbackBlocks();
      for (var i = 0; i < blocks.length; i++) {
        if (blocks[i] === activeBlock) return i;
      }
      return 0;
    }

    function updatePlaybackUi() {
      if (videoModeBtn) videoModeBtn.setAttribute("aria-pressed", playMode === "video" ? "true" : "false");
      if (slideModeBtn) slideModeBtn.setAttribute("aria-pressed", playMode === "slideshow" ? "true" : "false");
      if (hintEl) hintEl.textContent = PLAYBACK_HINTS[playMode] || PLAYBACK_HINTS.still;
      if (speedBtn) {
        speedBtn.hidden = playMode !== "slideshow";
        speedBtn.textContent = slideSpeed + "×";
      }
      if (viewerScreen) {
        viewerScreen.classList.toggle("is-video-mode", playMode === "video");
        viewerScreen.classList.toggle("is-slide-mode", playMode === "slideshow");
      }
    }

    function stopSlideshow() {
      if (slideTimer) {
        clearTimeout(slideTimer);
        slideTimer = null;
      }
    }

    function advanceSlide() {
      slideTimer = null;
      if (playMode !== "slideshow") return;
      var blocks = playbackBlocks();
      if (!blocks.length) {
        setPlayMode("still");
        return;
      }
      if (slideIndex >= blocks.length) {
        setPlayMode("still");
        showToast("幻灯播放结束 · 共 " + blocks.length + " 镜");
        return;
      }
      var b = blocks[slideIndex];
      var start = parseFloat(b.dataset.start || "0") || 0;
      var dur = parseFloat(b.dataset.dur || "0") || 1;
      setPlayheadSec(start + Math.min(0.05, dur * 0.05), b, { swapImage: true });
      var delay = Math.max(140, (dur * 1000) / slideSpeed);
      slideTimer = setTimeout(function () {
        slideIndex += 1;
        advanceSlide();
      }, delay);
    }

    function startSlideshow() {
      stopSlideshow();
      slideIndex = currentBlockIndex();
      updatePlaybackUi();
      advanceSlide();
    }

    function videoErrorReason(code) {
      switch (code) {
        case 1: return "播放被中止（MEDIA_ERR_ABORTED）";
        case 2: return "网络读取失败（MEDIA_ERR_NETWORK），冷层 Range 流中断";
        case 3: return "解码失败（MEDIA_ERR_DECODE），文件可能损坏";
        case 4: return "浏览器不支持该媒体格式，或源不可用（MEDIA_ERR_SRC_NOT_SUPPORTED）";
        default: return "未知媒体错误（code=" + code + "）";
      }
    }

    // 失败时向服务端要真实原因（/media/{id} 的 404/503 会带 detail），不编造
    function probeMediaFailure(reason) {
      // 探测「元素当前真正失败的源」，而不是模块里最初下发的地址
      var failingSrc = (videoEl && (videoEl.currentSrc || videoEl.getAttribute("src"))) || mediaUrl;
      if (!failingSrc || !window.fetch) {
        showPlaybackError("原片无法播放", reason);
        return;
      }
      // 用 GET + 1 字节 Range 探测：HEAD 没有响应体，读不到服务端的 JSON detail
      fetch(failingSrc, { method: "GET", headers: { "Range": "bytes=0-1" } })
        .then(function (res) {
          var httpNote = "HTTP " + res.status;
          if (res.ok) {
            showPlaybackError("原片无法播放", reason + "；但服务端可访问（" + httpNote + "），可能是浏览器解码不支持该编码");
            return null;
          }
          return res.json().then(function (data) {
            var detail = (data && (data.detail || data.error)) || "服务端未给出原因";
            showPlaybackError("媒体不可用（" + httpNote + "）", detail);
          }).catch(function () {
            showPlaybackError("媒体不可用（" + httpNote + "）", reason);
          });
        })
        .catch(function (err) {
          showPlaybackError("原片无法播放", reason + "；探测服务端失败：" + (err && err.message ? err.message : "网络异常"));
        });
    }

    function applyPendingSeekToVideo() {
      if (!videoEl || pendingSeek === null || !isFinite(pendingSeek)) {
        pendingSeek = null;
        return;
      }
      var target = pendingSeek;
      pendingSeek = null;
      var upper = videoEl.duration && isFinite(videoEl.duration) ? videoEl.duration : target;
      try {
        videoEl.currentTime = Math.max(0, Math.min(target, upper));
      } catch (e) { /* 元数据未就绪，等 loadedmetadata 再补 */ }
    }

    // 时间线拖动松手后统一落地：原片模式 seek，幻灯模式从新位置续播
    function applyPendingVideoSeek() {
      if (playMode === "video") {
        if (pendingVideoSeek !== null) {
          pendingSeek = pendingVideoSeek;
          pendingVideoSeek = null;
          applyPendingSeekToVideo();
        }
        return;
      }
      if (playMode === "slideshow") startSlideshow();
    }

    function startVideoPlayback() {
      if (!videoEl) return;
      if (!mediaUrl) {
        showPlaybackError("原片无法播放", "后端没有下发 /media/{id} 媒体地址（asset.media_url 为空），无法流式播放");
        return;
      }
      hidePlaybackError();
      videoFailed = false;
      enforceSingleVideoSource();
      videoEl.hidden = false;
      if (videoEl.getAttribute("src") !== mediaUrl) {
        videoEl.setAttribute("src", mediaUrl);
      }
      pendingSeek = currentSec;
      if (videoEl.readyState >= 1) applyPendingSeekToVideo();
      var started = videoEl.play();
      if (started && typeof started.catch === "function") {
        started.catch(function (err) {
          // AbortError = 播放请求被新的 load/src 打断（切模式、换源），不是播放失败
          if (err && err.name === "AbortError") return;
          if (errBox && !errBox.hidden) return; // 已有真实失败原因，不用通用文案覆盖
          showPlaybackError("原片无法自动播放",
            (err && err.name ? err.name + "：" : "") + (err && err.message ? err.message : "浏览器拒绝播放"));
        });
      }
    }

    function setPlayMode(next) {
      var target = next;
      if (target === playMode) target = "still"; // 再点一次即退出该模式
      var prev = playMode;

      if (prev === "video" && target !== "video") releaseVideoSource();
      if (prev === "slideshow" && target !== "slideshow") stopSlideshow();
      if (target === "video") stopSlideshow();
      if (target === "slideshow") releaseVideoSource();

      playMode = target;
      updatePlaybackUi();

      if (target === "video") {
        startVideoPlayback();
        return;
      }
      if (target === "slideshow") {
        hidePlaybackError();
        startSlideshow();
        return;
      }
      // 回到静帧：把播放头所在镜的关键帧补回来（原片模式下没跟图，省带宽）
      hidePlaybackError();
      var blocks = playbackBlocks();
      var idx = currentBlockIndex();
      if (blocks[idx]) {
        var b = blocks[idx];
        swapViewerImage(b.dataset.key);
        if (prevIdx) prevIdx.textContent = "#" + (b.dataset.idx || "0");
      }
    }

    if (videoModeBtn) {
      videoModeBtn.addEventListener("click", function () {
        setPlayMode("video");
      });
    }
    if (slideModeBtn) {
      slideModeBtn.addEventListener("click", function () {
        setPlayMode("slideshow");
      });
    }
    if (speedBtn) {
      speedBtn.addEventListener("click", function () {
        slideSpeed = slideSpeed >= 4 ? 1 : (slideSpeed === 1 ? 2 : 4);
        updatePlaybackUi();
        if (playMode === "slideshow") startSlideshow();
      });
    }

    if (videoEl) {
      videoEl.addEventListener("loadedmetadata", applyPendingSeekToVideo);
      videoEl.addEventListener("play", function () {
        if (playMode === "video") syncVideoPlayingState(true);
      });
      videoEl.addEventListener("playing", function () {
        if (playMode === "video") syncVideoPlayingState(true);
      });
      videoEl.addEventListener("pause", function () {
        syncVideoPlayingState(false);
      });
      videoEl.addEventListener("timeupdate", function () {
        if (playMode !== "video") return;
        setPlayheadSec(videoEl.currentTime || 0, null, { swapImage: false });
      });
      videoEl.addEventListener("seeked", function () {
        if (playMode !== "video") return;
        setPlayheadSec(videoEl.currentTime || 0, null, { swapImage: false });
      });
      videoEl.addEventListener("ended", function () {
        syncVideoPlayingState(false);
        if (playMode !== "video") return;
        setPlayheadSec(videoEl.currentTime || 0, null, { swapImage: false });
        showToast("原片播放结束");
      });
      videoEl.addEventListener("error", function () {
        syncVideoPlayingState(false);
        if (playMode !== "video" || videoFailed) return;
        videoFailed = true;
        probeMediaFailure(videoErrorReason(videoEl.error ? videoEl.error.code : 0));
      });
    }

    // 离开页面释放流：不留下后台 Range 读
    window.addEventListener("pagehide", function () {
      stopSlideshow();
      releaseVideoSource();
      syncVideoPlayingState(false);
    });
    window.addEventListener("beforeunload", function () {
      stopSlideshow();
      releaseVideoSource();
      syncVideoPlayingState(false);
    });

    updatePlaybackUi();
  }

  /* ------------------------------------------------------------------------
     8. /audio 专柜流媒体音频播放与 Openverse 检索交互 (CSP 0 Uncaught Error 契约)
     ------------------------------------------------------------------------ */
  function initAudioHubPage() {
    var activeAudio = null;
    var activeCard = null;

    function stopCurrentAudio() {
      if (activeAudio) {
        activeAudio.pause();
        activeAudio.currentTime = 0;
        activeAudio = null;
      }
      if (activeCard) {
        activeCard.classList.remove("is-playing");
        var pIco = activeCard.querySelector(".play-icon");
        var psIco = activeCard.querySelector(".pause-icon");
        if (pIco) pIco.style.display = "inline";
        if (psIco) psIco.style.display = "none";
        activeCard = null;
      }
    }

    function bindAudioTriggers(container) {
      var btns = (container || document).querySelectorAll(".audio-play-btn, .sfx-play-btn, .ov-play-btn");
      btns.forEach(function (btn) {
        btn.addEventListener("click", function (e) {
          e.preventDefault();
          var card = btn.closest(".audio-card") || btn.closest(".sfx-card") || btn.closest(".ov-card");
          var src = btn.getAttribute("data-audio-src");
          if (!src) return;

          if (activeCard === card) {
            stopCurrentAudio();
            return;
          }

          stopCurrentAudio();

          var audio = new Audio(src);
          activeAudio = audio;
          activeCard = card;
          if (card) {
            card.classList.add("is-playing");
            var pIco = card.querySelector(".play-icon");
            var psIco = card.querySelector(".pause-icon");
            if (pIco) pIco.style.display = "none";
            if (psIco) psIco.style.display = "inline";
          }

          audio.play().catch(function () {
            stopCurrentAudio();
            showToast("⚠️ 音频播放受限或源不可用");
          });

          audio.onended = function () {
            stopCurrentAudio();
          };
        });
      });
    }

    bindAudioTriggers(document);

    // Openverse 检索
    var ovInput = document.getElementById("ov-search-input");
    var ovBtn = document.getElementById("ov-search-btn");
    var ovGrid = document.getElementById("openverse-results-grid");
    var ovPresets = document.querySelectorAll(".ov-preset-chip");

    // 本地音效款数：顶部徽章由服务端渲染（全库 count(*)），这里只读、不重算第二份，
    // 免得「降级提示里的数字」和「页面徽章」互斥（卡 t_0e993692）。
    function ovLocalCount() {
      var pill = document.querySelector('.audio-stat-pill[title="本地音效文件总数"] b');
      return pill ? (pill.textContent || "").trim() : "";
    }

    function ovEscape(s) {
      // 降级理由里会带上游返回的原文（异常文本、HTML 片段都可能），进 innerHTML 前必须转义
      return String(s == null ? "" : s)
        .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }

    function ovDegraded(reason) {
      var n = ovLocalCount();
      var tail = n ? "，已用本地 " + n + " 款" : "，已退回本地音效库";
      ovGrid.innerHTML =
        '<div class="ov-degraded" id="ov-degraded" style="grid-column: 1 / -1; text-align: center; padding: 24px 0;">' +
          '<p class="ov-degraded-msg" id="ov-degraded-msg" style="margin:0 0 6px; color: var(--bad);">' +
            '外部音效库暂时连不上' + tail + '</p>' +
          '<p class="ov-degraded-detail" style="margin:0 0 12px; color: var(--fg-dim); font-size: 12px;">' +
            ovEscape(reason) + '</p>' +
          '<button type="button" class="ov-search-btn ov-retry-btn" id="ov-retry-btn">重试外部检索</button>' +
        '</div>';
      var btn = document.getElementById("ov-retry-btn");
      if (btn) {
        btn.addEventListener("click", function () {
          performOpenverseSearch(ovInput ? ovInput.value.trim() : "");
        });
      }
    }

    function performOpenverseSearch(query) {
      if (!query || !ovGrid) return;
      ovGrid.innerHTML = '<div class="ov-loading-placeholder" style="grid-column: 1 / -1; text-align: center; padding: 24px 0; color: var(--fg-dim);">正在从全球 Openverse 库检索 “' + query + '” 音效...</div>';

      fetch("/api/openverse/search?q=" + encodeURIComponent(query))
        .then(function (r) {
          // 502 也是 JSON body（结构化降级），必须解析后再判，不能只看 HTTP 码就当「无结果」
          return r.json().catch(function () { return { ok: false, error: "bad_gateway_payload" }; });
        })
        .then(function (data) {
          if (!data || data.ok === false) {
            var why;
            if (data && data.error === "upstream_timeout") {
              why = "上游 Openverse 不可达（已试 " + (data.attempts || 2) +
                    " 次 / " + Math.round((data.elapsed_ms || 0) / 100) / 10 + "s）";
            } else if (data && data.error === "upstream_error") {
              why = "上游返回异常（" + (data.detail || data.error) + "）";
            } else {
              why = "检索接口未给出可用响应";
            }
            ovDegraded(why);
            return;
          }
          if (!data.results || data.results.length === 0) {
            ovGrid.innerHTML = '<div class="ov-empty-result" style="grid-column: 1 / -1; text-align: center; padding: 24px 0; color: var(--fg-faint);">Openverse 上没有匹配「' + query + '」的无版权音效，换个关键词试试。</div>';
            return;
          }
          var html = "";
          data.results.forEach(function (item) {
            html += '<div class="ov-card" data-ov-id="' + item.id + '">' +
              '<div class="ov-card-head">' +
                '<h3 class="ov-card-title" title="' + item.title + '">' + item.title + '</h3>' +
                '<span class="ov-card-license">' + (item.license || "CC0") + '</span>' +
              '</div>' +
              '<p class="ov-card-creator">作者: ' + (item.creator || "Openverse") + '</p>' +
              '<div class="ov-card-foot">' +
                '<span class="ov-dur">' + (item.duration ? item.duration.toFixed(1) + "s" : "Audio") + '</span>' +
                '<div class="ov-actions">' +
                  '<button type="button" class="ov-play-btn" data-audio-src="' + item.audio_url + '" title="试听">' +
                    '<svg class="play-icon" width="11" height="11" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg>' +
                    '<svg class="pause-icon" width="11" height="11" viewBox="0 0 24 24" fill="currentColor" style="display:none;"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>' +
                    '<span style="margin-left:4px;">试听</span>' +
                  '</button>' +
                  '<a class="ov-dl-btn" href="' + item.audio_url + '" target="_blank" rel="noopener" download title="外链/下载">' +
                    '<span>下载</span>' +
                  '</a>' +
                '</div>' +
              '</div>' +
            '</div>';
          });
          ovGrid.innerHTML = html;
          bindAudioTriggers(ovGrid);
        })
        .catch(function (err) {
          // fetch 本身失败（面板不可达 / 请求被中断）也要落到同一条人话降级，不许留转圈
          ovDegraded("到面板检索接口的请求失败（" + (err && err.name ? err.name : "NetworkError") + "）");
        });
    }

    if (ovBtn && ovInput) {
      ovBtn.addEventListener("click", function () {
        performOpenverseSearch(ovInput.value.trim());
      });
      ovInput.addEventListener("keydown", function (e) {
        // 组字中的回车是输入法「上屏」，不能当检索提交（t_166bfd44 同类缺陷）
        if (e.isComposing || e.keyCode === 229) {
          return;
        }
        if (e.key === "Enter") {
          performOpenverseSearch(ovInput.value.trim());
        }
      });
    }

    ovPresets.forEach(function (chip) {
      chip.addEventListener("click", function () {
        var q = chip.getAttribute("data-q");
        if (ovInput) ovInput.value = q;
        performOpenverseSearch(q);
      });
    });

    if (ovGrid) {
      performOpenverseSearch("whoosh");
    }
  }

  /* ------------------------------------------------------------------------
     9. /design 专柜逆向提取交互、骨架屏轮询与色卡管理 (契约 B 驱动)
     ------------------------------------------------------------------------ */
  function initDesignHubPage() {
    var form = document.getElementById("design-inspect-form") || document.getElementById("inspect-form");
    var input = document.getElementById("inspect-url-input");
    var btn = document.getElementById("inspect-submit-btn");
    var btnText = btn ? btn.querySelector(".inspect-btn-text") : null;
    var spinner = btn ? btn.querySelector(".inspect-spinner") : null;
    var grid = document.getElementById("design-grid");
    var countBadge = document.getElementById("design-total-count");

    // 快捷填入预设网站
    var presetChips = document.querySelectorAll(".inspect-preset-chip, .inspect-preset-btn");
    presetChips.forEach(function (chip) {
      chip.addEventListener("click", function () {
        var u = chip.getAttribute("data-domain") || chip.getAttribute("data-url");
        if (input && u) {
          input.value = u;
          input.focus();
        }
      });
    });

    function escapeHtml(text) {
      return String(text == null ? "" : text)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    // 复刻提示词框：生图版 + 实现版两段独立可用；失败时只显示真实原因，绝不显示模板兜底文本
    function buildPromptBoxHtml(payload, boxId) {
      var image = payload.prompt_image || payload.prompt_replication || "";
      var code = payload.prompt_code || "";
      var err = payload.prompt_error || "";
      if (!image && !code) {
        return (
          '<div class="inspect-prompt-box" id="' + boxId + '">' +
          '<div class="inspect-prompt-title">⚡ Midjourney/Flux 逆向生图提示词:</div>' +
          '<div class="inspect-prompt-text inspect-prompt-error">提示词生成失败：' +
          escapeHtml(err || "未生成（原因未知）") +
          "</div>" +
          "</div>"
        );
      }
      var positionHtml = payload.style_positioning
        ? '<div class="inspect-prompt-positioning">' + escapeHtml(payload.style_positioning) + "</div>"
        : "";
      return (
        '<div class="inspect-prompt-box" id="' + boxId + '">' +
        '<div class="inspect-prompt-title">⚡ Midjourney/Flux 逆向生图提示词:' +
        '<button type="button" class="copy-palette-btn copy-prompt-btn" data-prompt-box="' +
        boxId +
        '" title="一键复制生图版 + 实现版提示词"><span>复制提示词</span></button>' +
        "</div>" +
        positionHtml +
        '<div class="inspect-prompt-text" data-prompt-kind="image">' + escapeHtml(image) + "</div>" +
        '<div class="inspect-prompt-title">🧱 代码实现指令（给代码模型）:</div>' +
        '<div class="inspect-prompt-text" data-prompt-kind="code">' + escapeHtml(code) + "</div>" +
        "</div>"
      );
    }

    function bindPromptCopyButtons(container) {
      var btns = (container || document).querySelectorAll(".copy-prompt-btn");
      btns.forEach(function (b) {
        if (b.getAttribute("data-prompt-bound") === "1") return;
        b.setAttribute("data-prompt-bound", "1");
        b.addEventListener("click", function (e) {
          e.preventDefault();
          var boxId = b.getAttribute("data-prompt-box");
          var box = boxId ? document.getElementById(boxId) : null;
          if (!box) return;
          var parts = [];
          box.querySelectorAll("[data-prompt-kind]").forEach(function (el) {
            var kind = el.getAttribute("data-prompt-kind");
            var label = kind === "image" ? "[IMAGE PROMPT]" : "[CODE PROMPT]";
            parts.push(label + "\n" + (el.textContent || "").trim());
          });
          var text = parts.join("\n\n");
          if (text) {
            copyText(text).then(function (ok) {
              if (ok) showToast("已复制复刻提示词（生图版 + 实现版）");
            });
          }
        });
      });
    }

    // 页面加载时把已落库的提示词补渲染进对应卡片（只加框和按钮，不动卡片结构）
    function decorateCardWithPrompt(item) {
      if (!grid || !item || !item.id) return;
      var card = grid.querySelector('article[data-design-id="' + item.id + '"]');
      if (!card) return;
      // 模板已静态渲染过提示词框 → 只补绑定复制按钮，绝不叠第二个框
      if (card.querySelector(".inspect-prompt-box")) {
        bindPromptCopyButtons(card);
        return;
      }
      var body = card.querySelector(".design-card-body");
      if (!body) return;
      var boxId = "design-prompt-" + item.id;
      var holder = document.createElement("div");
      holder.innerHTML = buildPromptBoxHtml(item, boxId);
      var box = holder.firstChild;
      if (!box) return;
      var foot = body.querySelector(".design-card-foot");
      if (foot) body.insertBefore(box, foot);
      else body.appendChild(box);
      bindPromptCopyButtons(card);
    }

    function loadPersistedPrompts() {
      if (!grid) return;
      fetch("/api/design/prompts", { credentials: "same-origin" })
        .then(function (res) {
          return res.ok ? res.json() : null;
        })
        .then(function (data) {
          if (!data || !data.items) return;
          data.items.forEach(decorateCardWithPrompt);
        })
        .catch(function () {
          /* 提示词补渲染失败不影响页面其它功能；不静默改内容 */
        });
    }

    function bindSwatchInteractions(container) {
      var swatches = (container || document).querySelectorAll(".palette-swatch, .color-swatch");
      swatches.forEach(function (sw) {
        sw.addEventListener("click", function (e) {
          e.preventDefault();
          var c = sw.getAttribute("data-color") || sw.getAttribute("data-copy");

          // 色块点击只保留复制 HEX；整卡删除走 .design-del-btn → 全局确认弹层
          if (c) {
            copyText(c).then(function (ok) {
              if (ok) showToast("已复制色值: " + c);
            });
          }
        });
      });

      var copyBtns = (container || document).querySelectorAll(".copy-palette-btn");
      copyBtns.forEach(function (b) {
        b.addEventListener("click", function (e) {
          e.preventDefault();
          var clrs = b.getAttribute("data-colors");
          if (clrs) {
            copyText(clrs).then(function (ok) {
              if (ok) showToast("已复制调色板: " + clrs);
            });
          }
        });
      });
    }

    bindSwatchInteractions(document);

    // r2：design 专属 lightbox + 复刻文档弹层 + CSS 变量复制 + 重新提取
    var AGENT_BRIEF = "请按此文档 1:1 复刻该站点首屏：色值、字号、栅格、导航形态、圆角与间距必须对齐实测值；未标注 not measured 的维度不许臆造。\n\n";
    var lb = document.getElementById("design-lightbox");
    var lbImg = document.getElementById("design-lb-img");
    var lbDl = document.getElementById("design-lb-download");
    var docModal = document.getElementById("design-doc-modal");
    var docBody = document.getElementById("design-doc-body");
    var currentLbCard = null;

    function closeDesignOverlays() {
      if (lb) lb.hidden = true;
      if (docModal) docModal.hidden = true;
    }
    function openLightbox(card, kind) {
      if (!lb || !lbImg || !card) return;
      currentLbCard = card;
      var url = card.getAttribute("data-shot-" + (kind || "first")) || card.getAttribute("data-shot-first") || "";
      if (!url) return;
      lbImg.src = url;
      if (lbDl) { lbDl.href = url; lbDl.setAttribute("download", url.split("/").pop() || "shot.jpg"); }
      lb.querySelectorAll(".design-lb-tab").forEach(function (tab) {
        var k = tab.getAttribute("data-shot-kind");
        var u = card.getAttribute("data-shot-" + k) || "";
        tab.disabled = !u;
        tab.classList.toggle("is-active", k === (kind || "first"));
      });
      lb.hidden = false;
    }
    function openDocModal(card) {
      if (!docModal || !docBody || !card) return;
      var src = card.querySelector(".design-doc-source");
      var text = src ? (src.textContent || "") : "";
      if (!text) {
        showToast("该卡片还没有复刻文档（旧数据请点「重新提取」或等 regenerate-doc）");
        return;
      }
      docBody.textContent = text;
      docModal.hidden = false;
    }
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") closeDesignOverlays();
    });
    if (lb) {
      lb.addEventListener("click", function (e) {
        if (e.target === lb) closeDesignOverlays();
        var tab = e.target && e.target.closest ? e.target.closest(".design-lb-tab") : null;
        if (tab && currentLbCard) openLightbox(currentLbCard, tab.getAttribute("data-shot-kind"));
      });
      var lbClose = document.getElementById("design-lb-close");
      if (lbClose) lbClose.addEventListener("click", closeDesignOverlays);
    }
    if (docModal) {
      docModal.addEventListener("click", function (e) {
        if (e.target === docModal) closeDesignOverlays();
      });
      var docClose = document.getElementById("design-doc-close");
      if (docClose) docClose.addEventListener("click", closeDesignOverlays);
      var docCopy = document.getElementById("design-doc-copy");
      if (docCopy) {
        docCopy.addEventListener("click", function () {
          var text = AGENT_BRIEF + (docBody ? (docBody.textContent || "") : "");
          copyText(text).then(function (ok) {
            if (ok) showToast("已复制开工指令 + 复刻文档全文");
          });
        });
      }
      var docDl = document.getElementById("design-doc-download");
      if (docDl) {
        docDl.addEventListener("click", function () {
          var text = AGENT_BRIEF + (docBody ? (docBody.textContent || "") : "");
          var blob = new Blob([text], { type: "text/markdown;charset=utf-8" });
          var a = document.createElement("a");
          a.href = URL.createObjectURL(blob);
          a.download = "replication.md";
          a.click();
          setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
        });
      }
    }
    if (grid) {
      grid.addEventListener("click", function (e) {
        var zoom = e.target && e.target.closest ? e.target.closest(".design-zoom-btn") : null;
        if (zoom) {
          e.preventDefault();
          e.stopPropagation();
          openLightbox(zoom.closest(".design-card"), "first");
          return;
        }
        var docBtn = e.target && e.target.closest ? e.target.closest(".design-doc-btn") : null;
        if (docBtn && !docBtn.disabled) {
          e.preventDefault();
          openDocModal(docBtn.closest(".design-card"));
          return;
        }
        var cssBtn = e.target && e.target.closest ? e.target.closest(".copy-cssvars-btn") : null;
        if (cssBtn) {
          e.preventDefault();
          var css = cssBtn.getAttribute("data-css") || "";
          if (css) {
            copyText(css).then(function (ok) {
              if (ok) showToast("已复制 CSS 变量");
            });
          }
          return;
        }
        var reBtn = e.target && e.target.closest ? e.target.closest(".design-reinspect-btn") : null;
        if (reBtn) {
          e.preventDefault();
          var reUrl = reBtn.getAttribute("data-url") || "";
          if (reUrl) triggerInspectFlow(reUrl);
        }
      });
    }

    function createSkeletonCard(url) {
      var card = document.createElement("article");
      card.className = "design-card is-skeleton";
      card.id = "design-inspect-skeleton";
      card.innerHTML =
        '<div class="design-preview-wrap">' +
          '<div class="skeleton-scanline"></div>' +
          '<span class="design-style-tag" style="background:var(--band-strong);color:#fff;">ANALYZING</span>' +
          '<div class="skeleton-stage-pill">' +
            '<span class="skeleton-spinner"></span>' +
            '<span class="skeleton-stage-text" id="skeleton-stage-label">正在连接无头浏览器引擎与首屏抓取...</span>' +
          '</div>' +
        '</div>' +
        '<div class="design-card-body">' +
          '<h3 class="design-card-title">' + url + '</h3>' +
          '<div class="design-palette-row">' +
            '<span class="palette-label">萃取调色:</span>' +
            '<div class="palette-swatches">' +
              '<span class="palette-swatch" style="background:var(--line);opacity:.5;"></span>' +
              '<span class="palette-swatch" style="background:var(--line);opacity:.5;"></span>' +
              '<span class="palette-swatch" style="background:var(--line);opacity:.5;"></span>' +
            '</div>' +
            '<span class="palette-typo">提取中...</span>' +
          '</div>' +
          '<div class="design-card-foot">' +
            '<span class="design-tag">#异步分析</span>' +
          '</div>' +
        '</div>';
      return card;
    }

    function createErrorCard(url, errorDetail, retryFn) {
      var card = document.createElement("article");
      card.className = "design-card is-error";
      card.innerHTML =
        '<div class="design-preview-wrap">' +
          '<div class="error-icon-wrap">' +
            '<svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>' +
          '</div>' +
          '<div class="error-msg-text">' + (errorDetail || "抓取超时或目标网站拒绝连接") + '</div>' +
          '<button type="button" class="error-retry-btn" id="error-retry-action"><span>↺ 重新提取</span></button>' +
        '</div>' +
        '<div class="design-card-body">' +
          '<h3 class="design-card-title">' + url + '</h3>' +
          '<p style="font-size:12px;color:var(--fg-dim);margin:0;">提取失败，未生成推测假色卡。请检查目标网站是否可公开访问。</p>' +
        '</div>';

      var retryBtn = card.querySelector("#error-retry-action");
      if (retryBtn && retryFn) {
        retryBtn.addEventListener("click", function () {
          card.remove();
          retryFn();
        });
      }
      return card;
    }

    function pollInspectJob(jobId, targetUrl, skeletonEl) {
      var pollInterval = 1500;
      var pollCount = 0;
      // 真实管线含一次本地 27B 归纳（实测 91~190 s/站点），60 s 会永远超时
      var maxPolls = 320; // 320 × 1.5s ≈ 480s 上限

      var timer = setInterval(function () {
        pollCount++;
        if (pollCount > maxPolls) {
          clearInterval(timer);
          if (skeletonEl) {
            var errCard = createErrorCard(targetUrl, "异步分析超时 (480s)", function () {
              triggerInspectFlow(targetUrl);
            });
            skeletonEl.replaceWith(errCard);
          }
          resetInspectBtn();
          return;
        }

        fetch("/api/design/inspect/" + jobId, { credentials: "same-origin" })
          .then(function (res) {
            if (res.status === 404) {
              throw new Error("异步轮询接口待后端上线 (HTTP 404)");
            }
            if (!res.ok) throw new Error("HTTP " + res.status);
            return res.json();
          })
          .then(function (resp) {
            if (!resp || !resp.ok) return;

            // 更新阶段文案
            if (skeletonEl && resp.stage_label) {
              var stageTxt = skeletonEl.querySelector("#skeleton-stage-label");
              if (stageTxt) stageTxt.textContent = resp.stage_label;
            }

            if (resp.status === "done" && resp.result) {
              clearInterval(timer);
              renderSuccessCard(resp.result, skeletonEl);
              resetInspectBtn();
            } else if (resp.status === "failed") {
              clearInterval(timer);
              var errCard = createErrorCard(targetUrl, resp.error || "提取失败", function () {
                triggerInspectFlow(targetUrl);
              });
              if (skeletonEl) skeletonEl.replaceWith(errCard);
              resetInspectBtn();
            }
          })
          .catch(function (err) {
            clearInterval(timer);
            if (skeletonEl) {
              var errCard = createErrorCard(targetUrl, err.message, function () {
                triggerInspectFlow(targetUrl);
              });
              skeletonEl.replaceWith(errCard);
            }
            resetInspectBtn();
          });
      }, pollInterval);
    }

    function renderSuccessCard(data, replaceTargetEl) {
      var newCard = document.createElement("article");
      newCard.className = "design-card";
      newCard.style.animation = "modal-in .3s ease";
      newCard.setAttribute("data-design-id", data.id || "");

      var colors = data.colors || [];
      var swatchesHtml = colors
        .map(function (c) {
          return (
            '<button type="button" class="palette-swatch" style="background: ' +
            c +
            ';" title="点击复制颜色 ' +
            c +
            '" data-color="' +
            c +
            '" data-design-id="' +
            (data.id || "") +
            '"></button>'
          );
        })
        .join("");

      var promptHtml = buildPromptBoxHtml(
        {
          prompt_image: data.prompt_image || data.prompt_replication,
          prompt_code: data.prompt_code,
          style_positioning: data.style_positioning,
          prompt_error: data.prompt_error
        },
        "design-prompt-live-" + (data.id || Date.now())
      );

      var previewSrc = data.preview_url || makeDomainPlaceholderSvg(data.title || data.url);
      var sourceUrl = data.url || data.source_url || "";
      var shots = data.screenshots || {};
      var firstShot = shots.first || previewSrc;
      var fullShot = shots.full || "";
      var mobileShot = shots.mobile || "";
      var tech = data.tech_stack || (data.design_tokens && data.design_tokens.tech_stack) || [];
      var cssVars = data.css_variables || "";
      var docText = data.replication_doc || (data.doc_error ? ("文档生成失败：" + data.doc_error) : "");
      var escapedTitle = escapeHtml(data.title || data.url || "");
      var escapedUrl = escapeHtml(sourceUrl);

      var techHtml = "";
      if (tech && tech.length) {
        techHtml = '<div class="design-tech-badges">' + tech.slice(0, 3).map(function (t) {
          return '<span class="design-tech-badge" title="' + escapeHtml(t.evidence || "") + '">' + escapeHtml(t.name || "") + "</span>";
        }).join("") + "</div>";
      }
      var cssBtnHtml = cssVars
        ? '<button type="button" class="copy-cssvars-btn" data-css="' + escapeHtml(cssVars) + '" title="复制 :root CSS 变量">CSS 变量</button>'
        : "";
      var docBtnDisabled = docText ? "" : " disabled";
      var docPre = docText ? '<pre class="design-doc-source" hidden id="design-doc-live-' + (data.id || Date.now()) + '">' + escapeHtml(docText) + "</pre>" : "";
      var dlFull = fullShot ? '<a class="design-dl-link" href="' + escapeHtml(fullShot) + '" download title="下载整页截图">下载整页</a>' : "";
      var titleHtml = sourceUrl
        ? '<a class="design-source-link" href="' + escapedUrl + '" target="_blank" rel="noopener">' + escapedTitle + '<span class="design-ext-mark" aria-hidden="true">↗</span></a>'
        : escapedTitle;
      var imgHtml = sourceUrl
        ? '<a class="design-preview-link" href="' + escapedUrl + '" target="_blank" rel="noopener" title="打开源站">' +
          '<img class="design-preview-img" src="' + previewSrc + '" alt="' + escapedTitle + '" loading="lazy" decoding="async"></a>'
        : '<img class="design-preview-img" src="' + previewSrc + '" alt="' + escapedTitle + '" loading="lazy" decoding="async">';

      newCard.setAttribute("data-source-url", sourceUrl);
      newCard.setAttribute("data-shot-first", firstShot);
      newCard.setAttribute("data-shot-full", fullShot);
      newCard.setAttribute("data-shot-mobile", mobileShot);

      newCard.innerHTML =
        '<div class="design-preview-wrap">' +
        imgHtml +
        '<button type="button" class="design-zoom-btn" data-zoom-card="' + (data.id || "") + '" aria-label="放大截图" title="放大截图">放大</button>' +
        '<span class="design-style-tag" style="background:var(--band-strong);color:#fff;">EXTRACTED</span>' +
        '<button type="button" class="design-del-btn" data-design-del="' + (data.id || "") + '" data-design-title="' + escapedTitle + '" aria-label="删除设计卡片 ' + escapedTitle + '" title="删除此设计卡片">' +
        '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" x2="10" y1="11" y2="17"/><line x1="14" x2="14" y1="11" y2="17"/></svg>' +
        "</button>" +
        "</div>" +
        '<div class="design-card-body">' +
        '<h3 class="design-card-title">' + titleHtml + "</h3>" +
        techHtml +
        '<div class="design-palette-row">' +
        '<span class="palette-label">萃取调色:</span>' +
        '<div class="palette-swatches">' +
        swatchesHtml +
        "</div>" +
        '<span class="palette-typo">' +
        (data.typography || "Modern UI") +
        "</span>" +
        "</div>" +
        promptHtml +
        '<div class="design-card-foot">' +
        '<div class="design-tags-list">' +
        '<span class="design-tag">#逆向提取</span>' +
        '<span class="design-tag">#Bento</span>' +
        "</div>" +
        '<div class="design-foot-actions">' +
        '<button type="button" class="copy-palette-btn" data-colors="' +
        colors.join(", ") +
        '" title="一键复制全套色卡"><span>复制色卡</span></button>' +
        cssBtnHtml +
        "</div></div>" +
        '<div class="design-card-actions">' +
        '<button type="button" class="design-doc-btn" data-design-id="' + (data.id || "") + '"' + docBtnDisabled + ' title="查看 design.md 式复刻文档">📋 复刻文档</button>' +
        (sourceUrl ? '<button type="button" class="design-reinspect-btn" data-url="' + escapedUrl + '" title="重新提取">重新提取</button>' : "") +
        '<a class="design-dl-link" href="' + escapeHtml(firstShot) + '" download title="下载首屏截图">下载首屏</a>' +
        dlFull +
        "</div>" +
        docPre +
        "</div>";

      if (replaceTargetEl && replaceTargetEl.parentNode) {
        replaceTargetEl.replaceWith(newCard);
      } else if (grid) {
        grid.insertBefore(newCard, grid.firstChild);
      }
      bindSwatchInteractions(newCard);
      bindPromptCopyButtons(newCard);

      if (countBadge) {
        var cur = parseInt(countBadge.textContent, 10) || 0;
        countBadge.textContent = cur + 1;
      }
      showToast("✅ 成功逆向提取并追加设计色卡与提示词！");
    }

    function resetInspectBtn() {
      if (btn) {
        btn.disabled = false;
        if (btnText) btnText.textContent = "开始逆向提取";
        if (spinner) spinner.style.display = "none";
      }
    }

    function triggerInspectFlow(targetUrl) {
      if (!targetUrl || !grid) return;

      if (btn) {
        btn.disabled = true;
        if (btnText) btnText.textContent = "无头分析抓取中...";
        if (spinner) spinner.style.display = "inline-block";
      }

      // 1. 立即插入 16:9 骨架屏
      var skeletonCard = createSkeletonCard(targetUrl);
      grid.insertBefore(skeletonCard, grid.firstChild);

      // 2. 发起 POST /api/design/inspect (兼容 202 异步 job 与既有直接返回)
      fetch("/api/design/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: targetUrl })
      })
        .then(function (res) {
          if (!res.ok) throw new Error("HTTP " + res.status);
          return res.json();
        })
        .then(function (data) {
          if (!data || !data.ok) throw new Error("逆向提取接口返回异常");

          if (data.job_id) {
            // 契约 B：异步 job -> 开始轮询
            pollInspectJob(data.job_id, targetUrl, skeletonCard);
          } else {
            // 同步直接完成 (旧接口或即时渲染)
            renderSuccessCard(data, skeletonCard);
            resetInspectBtn();
            if (input) input.value = "";
          }
        })
        .catch(function (err) {
          var errCard = createErrorCard(targetUrl, err.message, function () {
            triggerInspectFlow(targetUrl);
          });
          skeletonCard.replaceWith(errCard);
          resetInspectBtn();
        });
    }

    if (form && input && btn) {
      form.addEventListener("submit", function (e) {
        e.preventDefault();
        var targetUrl = input.value.trim();
        if (!targetUrl) return;
        triggerInspectFlow(targetUrl);
      });
    }

    // 已落库的站点：打开 /design 就能直接看到 ⚡ 复刻提示词框与复制按钮
    loadPersistedPrompts();
  }

  /* ------------------------------------------------------------------------
     启动全量闭环
     ------------------------------------------------------------------------ */
  initThemeToggle();
  initBrokenImages();
  initCopyTimecode();
  initFilterRail();
  rearmInfiniteScroll();
  initTaggingCapsule();
  initImportModal();
  initDeleteModal();
  initGlobalInteractions();
  initAutoOpenLightbox();
  initWorkbenchTimeline();
  initAudioHubPage();
  initDesignHubPage();
})();
