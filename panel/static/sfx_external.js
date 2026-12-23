/* ==========================================================================
   外部音效库（FSD50K 索引）· 前端接线 —— 由 panel/templates/audio.html 的
   #sfx-external 区域引用（卡 t_a7d220b5）。
   放在 /static 而不是模板内联：本仓 CSP 是 `script-src 'self'`，内联脚本会被浏览器拒收。

   铁律：
   1. 只用 /api/sfx-external/search 的真实返回渲染；请求失败 → 显式降级态，绝不 mock。
   2. FSD50K 的 description 里带原始 HTML 片段，所以条目文本一律 textContent，
      禁止任何 innerHTML 拼用户数据。
   3. 每条都是外链（is_external=true，没有播放按钮）：点卡片/「原站」跳 external_url；
      外链没打开（被拦截/失效）时，用后端给的 dead_link_fallback 兜到 freesound 站内搜索，
      不许静默失败留白。
   ========================================================================== */
(function () {
  "use strict";

  var bootEl = document.getElementById("sx-boot");
  var section = document.getElementById("sfx-external");
  if (!bootEl || !section) return;

  var boot = {};
  try { boot = JSON.parse(bootEl.textContent || "{}") || {}; } catch (err) { boot = {}; }

  var API = boot.api || "/api/sfx-external/search";
  var FACETS_API = boot.facets_api || "/api/sfx-external/facets";
  var LIMIT = parseInt(boot.limit, 10) || 24;
  var licmap = boot.licmap || {};
  // 描述被裁时才出「全文」按钮：判断依据是真实渲染高度（render() 里量），不靠猜字数

  var state = { q: "", lic: [], label: "", split: "", offset: 0 };

  function $(id) { return document.getElementById(id); }

  var grid = $("sx-grid");
  var tpl = $("sx-card-tpl");
  if (!grid || !tpl || !tpl.content) return;

  var countEl = $("sx-count");
  var hintEl = $("sx-hint");
  var emptyEl = $("sx-empty");
  var pagerEl = $("sx-pager");
  var prevBtn = $("sx-prev");
  var nextBtn = $("sx-next");
  var posEl = $("sx-page-pos");
  var formEl = $("sx-form");
  var qInput = $("sx-q");
  var activeWrap = $("sx-active");
  var activeChips = $("sx-active-chips");
  var degradedEl = $("sx-degraded");
  var degradedDetail = $("sx-degraded-detail");
  var liveEl = $("sx-live");
  var facetsBox = $("sx-facets");
  var reqSeq = 0;
  var leftPage = false;

  function nf(n) {
    try { return Number(n).toLocaleString("en-US"); } catch (err) { return String(n); }
  }
  function labelText(s) { return String(s == null ? "" : s).replace(/_/g, " "); }
  function licMeta(code) {
    var m = licmap[code];
    return m || { code: code || "未知许可", use: "", title: code || "" };
  }
  function plainText(s) {
    // 只做展示清洗：去标签、压空白。正文/原始数据不动。
    return String(s == null ? "" : s).replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim();
  }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null && text !== "") n.textContent = text;
    return n;
  }

  /* ---------------------------- URL 契约（sx_*） ---------------------------- */
  function readUrl() {
    var p = new URLSearchParams(window.location.search);
    state.q = (p.get("sx_q") || "").trim();
    state.lic = (p.getAll("sx_lic") || []).filter(Boolean);
    state.label = p.get("sx_label") || "";
    state.split = p.get("sx_split") || "";
    var off = parseInt(p.get("sx_offset") || "0", 10);
    state.offset = isFinite(off) && off > 0 ? off : 0;
    if (qInput) qInput.value = state.q;
  }
  function writeUrl() {
    var p = new URLSearchParams(window.location.search);
    p.delete("sx_q");
    p.delete("sx_lic");
    p.delete("sx_label");
    p.delete("sx_split");
    p.delete("sx_offset");
    if (state.q) p.set("sx_q", state.q);
    state.lic.forEach(function (v) { p.append("sx_lic", v); });
    if (state.label) p.set("sx_label", state.label);
    if (state.split) p.set("sx_split", state.split);
    if (state.offset) p.set("sx_offset", String(state.offset));
    var qs = p.toString();
    try {
      window.history.replaceState(null, "", window.location.pathname + (qs ? "?" + qs : "") + window.location.hash);
    } catch (err) { /* 沙箱/文件协议下不可写，忽略即可 */ }
  }
  function buildQuery() {
    var p = new URLSearchParams();
    if (state.q) p.set("q", state.q);
    state.lic.forEach(function (v) { p.append("license", v); });
    if (state.label) p.set("labels", state.label);
    if (state.split) p.set("split", state.split);
    p.set("limit", String(LIMIT));
    p.set("offset", String(state.offset));
    return p.toString();
  }

  /* ------------------------------ 降级态 ------------------------------ */
  function describe(err) {
    var msg = err && err.message ? String(err.message) : String(err || "");
    if (!msg) msg = "未知错误";
    return msg.length > 56 ? msg.slice(0, 56) + "…" : msg;
  }
  function showDegraded(err) {
    if (degradedEl) degradedEl.hidden = false;
    if (degradedDetail) {
      degradedDetail.textContent = "索引服务本次未响应（" + describe(err) + "）；本地音效与 BGM 不受影响。";
    }
    if (countEl) countEl.textContent = "外部音效库暂不可用";
    grid.setAttribute("aria-busy", "false");
    section.classList.remove("is-busy");
  }
  function hideDegraded() { if (degradedEl) degradedEl.hidden = true; }

  function fetchJson(url) {
    return fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      });
  }

  /* ---------------------------- 条目渲染 ---------------------------- */
  function buildCard(item, ordinal) {
    var node = tpl.content.firstElementChild.cloneNode(true);
    var lic = String(item.license || "");
    var meta = licMeta(lic);
    var ext = item.external_url || "";
    var fb = item.dead_link_fallback || ext;

    node.setAttribute("data-license", lic);
    node.setAttribute("data-sx-id", String(item.id));
    node.setAttribute("data-source-ref", String(item.source_ref || ""));
    node.setAttribute("data-redistributable", String(!!item.redistributable));
    node.setAttribute("data-is-external", String(item.is_external !== false));

    var main = node.querySelector(".sx-main");
    main.href = ext;
    main.title = "在 freesound 打开原帖（新窗口）：" + String(item.title || "");
    main.setAttribute("aria-label", "在 freesound 打开原帖（新窗口）：" + String(item.title || ""));
    node.querySelector(".sx-idx").textContent = ("0" + ordinal).slice(-2);

    var titleEl = node.querySelector(".sx-title");
    titleEl.textContent = String(item.title || "（无标题）");
    titleEl.title = String(item.title || "");

    var descText = plainText(item.description);
    var descEl = node.querySelector(".sx-desc");
    if (descText) {
      descEl.textContent = descText;
      descEl.title = descText;
    } else {
      descEl.hidden = true;
    }

    var labelsBox = node.querySelector(".sx-labels");
    var labels = Array.isArray(item.labels) ? item.labels : [];
    labels.forEach(function (raw) {
      var chip = el("span", "sx-label", labelText(raw));
      chip.title = "FSD50K 标签：" + raw;
      labelsBox.appendChild(chip);
    });
    if (!labels.length) labelsBox.hidden = true;

    var licLink = node.querySelector(".sx-lic");
    if (item.license_url) {
      licLink.href = item.license_url;
    } else {
      licLink.removeAttribute("href");
    }
    licLink.title = (meta.title || lic || "许可") + " · 点开许可原文";
    node.querySelector(".sx-lic-code").textContent = meta.code || lic;
    var useEl = node.querySelector(".sx-lic-use");
    if (meta.use) useEl.textContent = meta.use; else useEl.hidden = true;

    node.querySelector(".sx-split").textContent = item.split || "—";
    node.querySelector(".sx-split").title = "FSD50K 数据集划分：" + (item.split || "无");
    var upEl = node.querySelector(".sx-up");
    upEl.textContent = item.uploader ? "@" + String(item.uploader) : "@未知上传者";
    upEl.title = "freesound 上传者：" + (item.uploader || "未知");
    node.querySelector(".sx-ref").textContent = "#" + String(item.source_ref || item.id);

    var nodeNote = node.querySelector(".sx-node");
    if (item.redistributable) {
      nodeNote.hidden = true;
    } else {
      nodeNote.title = "仅供检索定位：本条不随素材库再分发（redistributable=false），需到 freesound 按许可获取";
    }

    var sameLink = node.querySelector(".sx-same");
    sameLink.href = fb;
    sameLink.title = "原链失效时：在 freesound 站内按标题搜索同款";
    node.querySelector(".sx-open").href = ext;
    node.querySelector(".sx-fail-link").href = fb;
    return node;
  }

  // 描述被裁（-webkit-line-clamp 生效）时才挂「全文」按钮：量真实渲染高度，
  // 保证「不静默截断文字」这条验收线是量出来的，不是按字数猜的
  function wireMoreButtons() {
    Array.prototype.forEach.call(grid.querySelectorAll(".sx-card"), function (card) {
      var desc = card.querySelector(".sx-desc");
      var more = card.querySelector(".sx-more");
      if (!desc || !more) return;
      if (desc.hidden || desc.scrollHeight <= desc.clientHeight + 2) {
        more.remove();
        return;
      }
      more.hidden = false;
      more.addEventListener("click", function () {
        var on = card.classList.toggle("is-expanded");
        more.textContent = on ? "收起 ▴" : "全文 ▾";
      });
    });
  }

  function render(data) {
    var items = Array.isArray(data.items) ? data.items : [];
    var total = Number(data.total) || 0;
    grid.textContent = "";
    var frag = document.createDocumentFragment();
    items.forEach(function (item, i) {
      frag.appendChild(buildCard(item, state.offset + i + 1));
    });
    grid.appendChild(frag);
    grid.setAttribute("aria-busy", "false");
    wireMoreButtons();

    if (countEl) {
      countEl.setAttribute("data-total", String(total));
      countEl.setAttribute("data-shown", String(items.length));
    }
    if (!items.length) {
      if (countEl) countEl.textContent = "共 0 条匹配";
      if (emptyEl) emptyEl.hidden = false;
      if (pagerEl) pagerEl.hidden = true;
      return;
    }
    if (emptyEl) emptyEl.hidden = true;
    var from = state.offset + 1;
    var to = state.offset + items.length;
    if (countEl) {
      countEl.textContent = "共 " + nf(total) + " 条匹配 · 显示 " + nf(from) + "–" + nf(to) + " · 按相关度";
    }
    if (hintEl) {
      if (data.used_index_hint === false) {
        hintEl.hidden = false;
        hintEl.textContent = "关键词过短（<3 字符），已退化为全表扫描，建议换个更具体的词";
      } else {
        hintEl.hidden = true;
      }
    }
    if (pagerEl) pagerEl.hidden = total <= LIMIT;
    if (prevBtn) prevBtn.disabled = state.offset <= 0;
    if (nextBtn) nextBtn.disabled = to >= total;
    if (posEl) {
      var pages = Math.max(1, Math.ceil(total / LIMIT));
      posEl.textContent = (Math.floor(state.offset / LIMIT) + 1) + " / " + nf(pages) + " 页";
    }
  }

  /* ------------------------------ 取数 ------------------------------ */
  function load() {
    var seq = ++reqSeq;
    section.classList.add("is-busy");
    grid.setAttribute("aria-busy", "true");
    if (countEl) countEl.textContent = "载入外部音效索引…";
    if (hintEl) hintEl.hidden = true;
    if (emptyEl) emptyEl.hidden = true;
    fetchJson(API + "?" + buildQuery())
      .then(function (data) {
        if (seq !== reqSeq) return;
        hideDegraded();
        render(data);
        section.classList.remove("is-busy");
      })
      .catch(function (err) {
        if (seq !== reqSeq) return;
        grid.textContent = "";
        if (emptyEl) emptyEl.hidden = true;
        if (pagerEl) pagerEl.hidden = true;
        showDegraded(err);
      });
  }

  /* ---------------------------- 分面 chips ---------------------------- */
  function chipRow(key, facet, cls, items) {
    var row = el("div", "sx-facet-row");
    row.appendChild(el("span", "sx-facet-key", key));
    var box = el("div", "sx-chips");
    box.setAttribute("data-sx-facet", facet);
    items.forEach(function (it) {
      var b = el("button", "sx-chip " + cls);
      b.type = "button";
      b.setAttribute("data-sx-value", it.value);
      b.setAttribute("aria-pressed", "false");
      if (it.license) b.setAttribute("data-license", it.license);
      if (it.title) b.title = it.title;
      if (it.license) b.appendChild(el("span", "sx-dot"));
      b.appendChild(el("span", "sx-chip-code", it.code));
      if (it.use) b.appendChild(el("span", "sx-chip-use", it.use));
      b.appendChild(el("span", "sx-chip-n", nf(it.n)));
      box.appendChild(b);
    });
    row.appendChild(box);
    return row;
  }

  // 只在 SSR 没拿到分面（后端降级后恢复）时走这里；正常路径分面已由服务端渲染
  function paintChips(facets) {
    if (!facetsBox || !facets) return;
    facetsBox.textContent = "";
    if (facets.licenses && facets.licenses.length) {
      facetsBox.appendChild(chipRow("许可", "license", "sx-chip-lic", facets.licenses.map(function (f) {
        var m = licMeta(f.license);
        return {
          value: f.license, license: f.license, n: f.n,
          code: m.code || f.license, use: m.use || "",
          title: (m.title || f.license) + "（多选：能商用的组合起来选）"
        };
      })));
    }
    if (facets.top_labels && facets.top_labels.length) {
      facetsBox.appendChild(chipRow("标签", "labels", "sx-chip-label", facets.top_labels.map(function (l) {
        return { value: l.label, n: l.n, code: labelText(l.label), title: "FSD50K 标签：" + l.label };
      })));
    }
    if (facets.splits && facets.splits.length) {
      var splits = facets.splits.filter(function (s) { return !!s.split; });
      if (splits.length) {
        facetsBox.appendChild(chipRow("划分", "split", "sx-chip-split", splits.map(function (s) {
          return { value: s.split, n: s.n, code: s.split, title: "FSD50K 数据集划分：" + s.split };
        })));
      }
    }
  }

  /* ---------------------------- 状态同步 ---------------------------- */
  function syncChips() {
    var boxes = section.querySelectorAll("[data-sx-facet]");
    Array.prototype.forEach.call(boxes, function (box) {
      var facet = box.getAttribute("data-sx-facet");
      Array.prototype.forEach.call(box.querySelectorAll("[data-sx-value]"), function (chip) {
        var v = chip.getAttribute("data-sx-value");
        var on = facet === "license" ? state.lic.indexOf(v) >= 0
               : facet === "labels" ? state.label === v
               : state.split === v;
        chip.classList.toggle("is-on", on);
        chip.setAttribute("aria-pressed", on ? "true" : "false");
      });
    });
    if (!activeWrap || !activeChips) return;
    var parts = [];
    if (state.q) {
      parts.push({
        k: "关键词", v: state.q,
        clear: function () { state.q = ""; if (qInput) qInput.value = ""; }
      });
    }
    state.lic.forEach(function (v) {
      parts.push({
        k: "许可", v: licMeta(v).code || v,
        clear: function () { state.lic = state.lic.filter(function (x) { return x !== v; }); }
      });
    });
    if (state.label) {
      parts.push({ k: "标签", v: labelText(state.label), clear: function () { state.label = ""; } });
    }
    if (state.split) {
      parts.push({ k: "划分", v: state.split, clear: function () { state.split = ""; } });
    }
    activeChips.textContent = "";
    parts.forEach(function (p) {
      var b = el("button", "sx-achip");
      b.type = "button";
      b.title = "移除该筛选";
      b.appendChild(el("span", "sx-achip-key", p.k));
      b.appendChild(el("span", "sx-achip-val", p.v + " ×"));
      b.addEventListener("click", function () {
        p.clear();
        state.offset = 0;
        writeUrl();
        syncChips();
        load();
      });
      activeChips.appendChild(b);
    });
    activeWrap.hidden = parts.length === 0;
  }

  function resetFilters() {
    state.q = "";
    state.lic = [];
    state.label = "";
    state.split = "";
    state.offset = 0;
    if (qInput) qInput.value = "";
    writeUrl();
    syncChips();
    load();
  }

  function commit(patch) {
    Object.keys(patch).forEach(function (k) { state[k] = patch[k]; });
    state.offset = 0;
    writeUrl();
    syncChips();
    load();
  }

  /* ------------------------------ 交互 ------------------------------ */
  if (formEl) {
    formEl.addEventListener("submit", function (e) {
      e.preventDefault();
      commit({ q: qInput ? qInput.value.trim() : "" });
    });
  }
  if (facetsBox) {
    facetsBox.addEventListener("click", function (e) {
      var chip = e.target.closest ? e.target.closest("[data-sx-value]") : null;
      if (!chip || !facetsBox.contains(chip)) return;
      var box = chip.closest("[data-sx-facet]");
      if (!box) return;
      var facet = box.getAttribute("data-sx-facet");
      var value = chip.getAttribute("data-sx-value");
      if (facet === "license") {
        var next = state.lic.slice();
        var i = next.indexOf(value);
        if (i >= 0) next.splice(i, 1); else next.push(value);
        commit({ lic: next });
      } else if (facet === "labels") {
        commit({ label: state.label === value ? "" : value });
      } else {
        commit({ split: state.split === value ? "" : value });
      }
    });
  }
  if (prevBtn) {
    prevBtn.addEventListener("click", function () {
      state.offset = Math.max(0, state.offset - LIMIT);
      writeUrl();
      load();
    });
  }
  if (nextBtn) {
    nextBtn.addEventListener("click", function () {
      state.offset = state.offset + LIMIT;
      writeUrl();
      load();
    });
  }
  var clearBtn = $("sx-clear");
  if (clearBtn) clearBtn.addEventListener("click", resetFilters);
  var emptyClear = $("sx-empty-clear");
  if (emptyClear) emptyClear.addEventListener("click", resetFilters);
  var retryBtn = $("sx-retry");
  if (retryBtn) {
    retryBtn.addEventListener("click", function () {
      if (liveEl && liveEl.hidden) recover(); else load();
    });
  }

  /* 外链兜底：点开外链后若页面既没失焦也没切后台（新窗口没开出来），
     立刻把 dead_link_fallback 的「找同款」提示显示到卡片上 —— 不许静默失败。 */
  window.addEventListener("blur", function () { leftPage = true; });
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") leftPage = true;
  });
  grid.addEventListener("click", function (e) {
    var anchor = e.target.closest ? e.target.closest("a.sx-main, a.sx-open") : null;
    if (!anchor || !grid.contains(anchor)) return;
    var card = anchor.closest(".sx-card");
    leftPage = false;
    if (!card) return;
    window.setTimeout(function () {
      if (leftPage || document.visibilityState !== "visible") return;
      var fail = card.querySelector(".sx-fail");
      if (fail) fail.hidden = false;
    }, 900);
  });

  /* 降级恢复：SSR 没拿到分面时，前端再试一次真实接口（仍然失败就保持降级态） */
  function recover() {
    if (liveEl) liveEl.hidden = true;
    return fetchJson(FACETS_API + "?top_labels=24")
      .then(function (facets) {
        paintChips(facets);
        if (liveEl) liveEl.hidden = false;
        hideDegraded();
        load();
      })
      .catch(function (err) {
        showDegraded(err);
      });
  }

  /* ------------------------------ 启动 ------------------------------ */
  readUrl();
  syncChips();
  if (boot.error) {
    // 后端 SSR 降级：先显示降级态，再试一次真实接口（成功就恢复，失败就留着）
    showDegraded(boot.error);
    if (liveEl) liveEl.hidden = true;
    recover();
  } else {
    load();
  }
})();
