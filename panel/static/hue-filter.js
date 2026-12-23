/* ==========================================================================
   UpinStudio · 按色调筛镜头（t_ea34817f · A）
   --------------------------------------------------------------------------
   契约（与后端解耦，先写死在这里）：
     1. 字段存在才渲染。页面先问一次 /api/shots：item 里有 `hue_bucket`、
        且 `?hue_bucket=red` 真的改变命中总数，才把「色调」整组揭示出来。
        任何一步不满足 → 整组保持 hidden，页面其余部分照常工作（无空壳、不报错）。
     2. 选中即 URL。色相桶走 `hue_bucket` 多值 query，沿用现有子路由
        (/shots/<view>)；刷新 / 中键新开 / 分享都能保持状态 —— URL 是唯一真源。
     3. 与景别/运镜/情绪等既有筛选叠加：本文件不重建 query，只把选中的桶写进
        表单里 name="hue_bucket" 的隐藏 checkbox，再触发一次 change，
        交给 app.js 既有的 applyFilter() 统一序列化 + 拉片段 + pushState。

   注意：无刷新筛选会整段换掉筛选栏（#rail-slot），所以本文件不缓存任何 DOM
   节点，一律现查；点击也走 document 级委托。
   ========================================================================== */
(function () {
  "use strict";

  if (!document.getElementById("hue-row") && !document.getElementById("filters")) {
    return; /* 非分镜筛选页：零副作用 */
  }

  /* 探测结果按「契约版本」缓存：后端刚接上 hue_bucket 的那一版探测会写成 0，
     老会话（同一 tab）会一直藏着整组 chip —— 改契约就 bump 版本号，强制重探。 */
  var PROBE_KEY = "upin:hue-probe:v2";
  var stateKey = null;
  var stateForm = null;
  var enabled = false;
  var observer = null;

  function hueRow() {
    return document.getElementById("hue-row");
  }

  function chipNodes() {
    var row = hueRow();
    return row ? row.querySelectorAll(".hue-chip[data-hue]") : [];
  }

  function bucketNames() {
    var out = [];
    var nodes = chipNodes();
    for (var i = 0; i < nodes.length; i++) {
      var v = nodes[i].getAttribute("data-hue");
      if (v) {
        out.push(v);
      }
    }
    return out;
  }

  /* ------------------------------------------------------------------ */
  /* URL（唯一真源）                                                     */
  /* ------------------------------------------------------------------ */
  function urlHues() {
    var out = [];
    var params = new URLSearchParams(window.location.search);
    params.getAll("hue_bucket").forEach(function (v) {
      var t = String(v || "").trim();
      if (t && out.indexOf(t) < 0) {
        out.push(t);
      }
    });
    return out;
  }

  function paintChips(set) {
    var nodes = chipNodes();
    for (var i = 0; i < nodes.length; i++) {
      var v = nodes[i].getAttribute("data-hue") || "";
      var on = v === "" ? set.length === 0 : set.indexOf(v) >= 0;
      nodes[i].classList.toggle("is-on", on);
      nodes[i].setAttribute("aria-pressed", on ? "true" : "false");
    }
  }

  function formOf() {
    var form = document.getElementById("filters");
    var row = hueRow();
    return form && row && form.contains(row) ? form : null;
  }

  /* 把选中集合落到隐藏 checkbox 上：app.js 的 buildFormQuery(FormData) 会自动带上 */
  function applyState(set) {
    var form = formOf();
    if (!form) {
      return false;
    }
    var key = set.slice().sort().join(",");
    if (stateForm === form && stateKey === key) {
      paintChips(set);
      return true;
    }

    var box = form.querySelector("#hue-inputs");
    if (!box) {
      box = document.createElement("div");
      box.id = "hue-inputs";
      box.hidden = true;
      form.appendChild(box);
    }
    box.replaceChildren();
    for (var i = 0; i < set.length; i++) {
      var input = document.createElement("input");
      input.type = "checkbox";
      input.name = "hue_bucket";
      input.value = set[i];
      input.checked = true;
      input.setAttribute("data-hue-synced", "1");
      box.appendChild(input);
    }

    /* 触发用的壳：value 为空，normalizeFilterParams 会把它剪掉，不会污染 URL。
       选为空集时也要有个 INPUT 让 app.js 的 change 处理器认出来。 */
    var trigger = form.querySelector("#hue-trigger");
    if (!trigger) {
      trigger = document.createElement("input");
      trigger.type = "checkbox";
      trigger.id = "hue-trigger";
      trigger.name = "hue_bucket";
      trigger.value = "";
      trigger.checked = true;
      trigger.hidden = true;
      form.appendChild(trigger);
    }

    stateForm = form;
    stateKey = key;
    paintChips(set);
    return true;
  }

  function navigateFallback(set) {
    var params = new URLSearchParams(window.location.search);
    params.delete("page");
    params.delete("offset");
    params.delete("limit");
    params.delete("fragment");
    params.delete("hue_bucket");
    var out = new URLSearchParams(params.toString());
    if (out.get("sort") === "relevance") {
      out.delete("sort");
    }
    for (var i = 0; i < set.length; i++) {
      out.append("hue_bucket", set[i]);
    }
    var qs = out.toString();
    var view = (window.location.pathname.match(/^\/shots\/([a-z]+)\/?$/) || [])[1] || "author";
    window.location.assign("/shots/" + view + (qs ? "?" + qs : ""));
  }

  /* 把「URL 里已有、但当前表单还没体现」的筛选补成临时 hidden。
     理由：无刷新筛选是「点一下 → 拉片段 → 换 HTML」，两次点击落在同一个 RPC 窗口里时，
     表单还是旧的那份（比如刚点的 motion_band 还没回来）。此时只按表单序列化就会把它丢掉。
     以 URL 为准补齐缺的键，派发完立刻摘掉，DOM 不留垃圾。 */
  function seedMissingUrlParams(form) {
    var present = {};
    new FormData(form).forEach(function (v, k) {
      (present[k] = present[k] || []).push(String(v));
    });
    var skip = { page: 1, offset: 1, limit: 1, fragment: 1, view: 1, hue_bucket: 1 };
    var added = [];
    new URLSearchParams(window.location.search).forEach(function (v, k) {
      if (skip[k] || !v) {
        return;
      }
      if (present[k] && present[k].indexOf(String(v)) >= 0) {
        return;
      }
      var input = document.createElement("input");
      input.type = "hidden";
      input.name = k;
      input.value = v;
      input.setAttribute("data-hue-seed", "1");
      form.appendChild(input);
      added.push(input);
    });
    return added;
  }

  function commit(set) {
    if (!applyState(set)) {
      navigateFallback(set);
      return;
    }
    var form = formOf();
    var trigger = document.getElementById("hue-trigger");
    if (form && trigger) {
      var seeds = seedMissingUrlParams(form);
      trigger.dispatchEvent(new Event("change", { bubbles: true }));
      for (var i = 0; i < seeds.length; i++) {
        seeds[i].remove();
      }
      return;
    }
    navigateFallback(set);
  }

  function syncFromUrl() {
    if (!enabled) {
      return;
    }
    var row = hueRow();
    if (row) {
      row.hidden = false;
    }
    applyState(urlHues());
  }

  /* ------------------------------------------------------------------ */
  /* 交互：document 级委托（筛选栏被换掉也不用重绑）                     */
  /* ------------------------------------------------------------------ */
  document.addEventListener("click", function (e) {
    var target = e.target;
    if (!target || !target.closest) {
      return;
    }
    var chip = target.closest("#hue-row .hue-chip");
    if (!chip) {
      return;
    }
    e.preventDefault();
    var value = chip.getAttribute("data-hue") || "";
    var set = urlHues();
    if (!value) {
      set = [];
    } else {
      var at = set.indexOf(value);
      if (at >= 0) {
        set.splice(at, 1);
      } else {
        set.push(value);
      }
    }
    /* 先把视觉状态落实（网络回来之前也有反馈） */
    paintChips(set);
    commit(set);
  });

  /* ------------------------------------------------------------------ */
  /* 能力探测：字段在 + 筛选真被服务端认                                  */
  /* ------------------------------------------------------------------ */
  function cacheRead() {
    try {
      return window.sessionStorage.getItem(PROBE_KEY);
    } catch (_) {
      return null;
    }
  }

  function cacheWrite(v) {
    try {
      window.sessionStorage.setItem(PROBE_KEY, v);
    } catch (_) {
      /* 隐私模式下 sessionStorage 不可写：探测照跑，只是不缓存 */
    }
  }

  function fetchJson(url) {
    var ctrl = typeof AbortController === "function" ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { ctrl.abort(); }, 6000) : null;
    return fetch(url, {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
      signal: ctrl ? ctrl.signal : undefined
    }).then(function (r) {
      if (timer) {
        clearTimeout(timer);
      }
      if (!r.ok) {
        throw new Error("HTTP " + r.status);
      }
      return r.json();
    });
  }

  function enable() {
    enabled = true;
    document.documentElement.classList.add("upin-hue-capable");
    syncFromUrl();
    if (!observer) {
      var rail = document.getElementById("rail-slot");
      if (rail) {
        /* 无刷新筛选会整段换掉筛选栏：换完必须按 URL 重新落一次选中态。
           直接在 MutationObserver 回调里同步（微任务级），避免新 HTML 已经上屏、
           选中态却要等一个 setTimeout 才回来的闪烁。 */
        observer = new MutationObserver(function () {
          syncFromUrl();
        });
        observer.observe(rail, { childList: true, subtree: true });
      }
    }
  }

  function disable() {
    enabled = false;
    var row = hueRow();
    if (row) {
      row.hidden = true;
    }
  }

  function probe() {
    var cached = cacheRead();
    if (cached === "1") {
      enable();
      return;
    }
    if (cached === "0") {
      disable();
      return;
    }
    fetchJson("/api/shots?limit=1")
      .then(function (base) {
        var item = base && base.items && base.items[0];
        if (!item || !("hue_bucket" in item) || !item.hue_bucket) {
          throw new Error("no-hue-bucket-field");
        }
        return fetchJson("/api/shots?limit=1&hue_bucket=red").then(function (one) {
          if (!one || typeof one.total !== "number" || typeof base.total !== "number") {
            throw new Error("no-total");
          }
          /* 服务端不认这个参数时 total 一动不动 —— 那就不许把 chip 摆出来骗人 */
          if (one.total === base.total) {
            throw new Error("hue-filter-not-honored");
          }
          cacheWrite("1");
          enable();
        });
      })
      .catch(function () {
        cacheWrite("0");
        disable();
      });
  }

  function start() {
    var cached = cacheRead();
    if (cached === "1") {
      enable();
      return;
    }
    if (cached === "0") {
      disable();
      return;
    }
    if (typeof window.requestIdleCallback === "function") {
      window.requestIdleCallback(probe, { timeout: 1600 });
    } else {
      setTimeout(probe, 220);
    }
  }

  start();

  window.__upinHue = {
    enabled: function () {
      return enabled;
    },
    buckets: bucketNames,
    selected: urlHues
  };
})();
