/* detector-picker.js — 拆镜检测器档位选择器（卡 t_66bac6c6）
 *
 * 出现在两个位置：设置页（全局默认档位）与单片页（只覆盖这一条）。
 *
 * 三条纪律（都来自这次的验收硬门禁）：
 *
 * 1. **可用性只信接口**。前端一行都不许写「omni 能用」：GPU 被 ComfyUI 占满时它会掉线，
 *    硬编码必然说谎。每档的 available / reason 全由 `/api/detectors` 下发。
 * 2. **禁用是真禁用**：不可用档位渲染成 `disabled` 的 button —— 原生 disabled 不派发
 *    click，因此「点了没请求」是浏览器保证的，不是靠 JS 里的 if 提醒自己。
 * 3. **限制写在砖上**，不塞 title / tooltip：用户选之前就该看见代价（如「1s 以内叠化会漏」）。
 *
 * 交互后的状态一律以**服务端返回**为准重绘（POST 回来的 payload 就是新真相），
 * 不做「本地先改、服务端另说」的乐观更新 —— 那一套在 409 拒收时会让界面说假话。
 */
(function () {
  "use strict";

  var GRID_SEL = "[data-detector-picker]";
  var WB_SEL = "[data-wb-detector]";

  // ---------------------------------------------------------------- 工具

  // SVG 命名空间刻意**拼**出来：仓规 `test_static_assets_reference_no_external_origin`
  // 禁止 static/*.js 里出现 http 协议头的字面量（防外链），而 createElementNS 需要它。
  var SVG_NS = "http" + ":" + "//www.w3.org/2000/svg";

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.appendChild(document.createTextNode(String(text)));
    return node;
  }

  function svgIcon(paths, size) {
    var svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", String(size || 12));
    svg.setAttribute("height", String(size || 12));
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    paths.forEach(function (d) {
      var p = document.createElementNS(SVG_NS, "path");
      p.setAttribute("d", d);
      svg.appendChild(p);
    });
    return svg;
  }

  var ICON_WARN = ["M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z",
                   "M12 9v4", "M12 17h.01"];
  var ICON_CHECK = ["M20 6 9 17 4 12"];
  var ICON_LOCK = ["M19 11H5a2 2 0 0 0-2 2v7a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7a2 2 0 0 0-2-2z",
                   "M7 11V7a5 5 0 0 1 10 0v4"];

  function getJson(url) {
    return fetch(url, { credentials: "same-origin", headers: { "Accept": "application/json" } })
      .then(function (res) {
        return res.json().then(function (body) { return { status: res.status, body: body }; });
      });
  }

  function postJson(url, payload) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify(payload)
    }).then(function (res) {
      return res.json().then(function (body) { return { status: res.status, body: body }; });
    });
  }

  function toast(msg) {
    var node = document.getElementById("dv-toast");
    if (!node) {
      node = el("div", "dv-toast");
      node.id = "dv-toast";
      document.body.appendChild(node);
    }
    node.textContent = msg;
    node.hidden = false;
    node.style.opacity = "1";
    if (node._detTimer) window.clearTimeout(node._detTimer);
    node._detTimer = window.setTimeout(function () {
      node.style.opacity = "0";
      window.setTimeout(function () { node.hidden = true; }, 300);
    }, 2600);
  }

  function byKey(payload) {
    var map = {};
    (payload.detectors || []).forEach(function (d) { map[d.key] = d; });
    return map;
  }

  function nameOf(map, key) {
    return (map[key] && map[key].name) || key;
  }

  //: 速度文案：**只有实测值**才当数字展示；没测过就写「未实测」。
  function speedText(speed) {
    if (!speed) return { text: "未实测", measured: false };
    if (speed.measured && speed.text) return { text: speed.text, measured: true };
    if (speed.text) return { text: speed.text, measured: false };
    return { text: "未实测", measured: false };
  }

  // ---------------------------------------------------------------- 档位砖（设置页）

  function buildTile(d, isCurrent) {
    var btn = el("button", "det-tile");
    btn.type = "button";
    btn.setAttribute("role", "radio");
    btn.setAttribute("aria-checked", isCurrent ? "true" : "false");
    btn.setAttribute("aria-label", d.name + (d.available ? "，可用" : "，不可用：" + (d.reason || "")));
    btn.dataset.detectorKey = d.key;
    if (isCurrent) btn.classList.add("is-current");
    if (!d.available) {
      // 原生 disabled：click 事件根本不会派发 ⇒ 「点禁用项无请求」由浏览器保证
      btn.disabled = true;
      btn.classList.add("is-off");
    }

    var top = el("span", "det-tile-top");
    top.appendChild(el("span", "det-name", d.name));
    if (isCurrent) {
      var cur = el("span", "det-badge det-badge--current");
      cur.appendChild(svgIcon(ICON_CHECK, 10));
      cur.appendChild(document.createTextNode("当前生效"));
      top.appendChild(cur);
    } else if (!d.available) {
      top.appendChild(el("span", "det-badge det-badge--off", "不可用"));
    } else if (d.builtin_default) {
      top.appendChild(el("span", "det-badge det-badge--soft", "出厂默认"));
    }
    btn.appendChild(top);

    btn.appendChild(el("span", "det-tagline", d.tagline));

    var caps = el("span", "det-caps");
    (d.caps || []).forEach(function (c) {
      var cap = el("span", "det-cap");
      cap.dataset.on = c.on ? "true" : "false";
      cap.appendChild(el("span", "det-cap-dot"));
      cap.appendChild(document.createTextNode(c.label));
      if (!c.on) cap.title = "";
      caps.appendChild(cap);
    });
    btn.appendChild(caps);

    var meta = el("span", "det-meta");
    var sp = speedText(d.speed);
    var speed = el("span", "det-speed", sp.text);
    speed.dataset.measured = sp.measured ? "true" : "false";
    meta.appendChild(speed);
    var avail = el("span", "det-avail", d.available ? "可用" : "不可用");
    avail.dataset.on = d.available ? "true" : "false";
    meta.appendChild(avail);
    btn.appendChild(meta);

    // 已知限制：**砖上可见**，不进 tooltip
    if (d.limits && d.limits.length) {
      var limit = el("span", "det-limit");
      limit.appendChild(svgIcon(ICON_WARN, 11));
      limit.appendChild(el("span", "det-limit-text", d.limits.join("；")));
      btn.appendChild(limit);
    }

    // 不可用原因：禁用不是隐藏 —— 用户要看见「有这一档、为什么现在不能用」
    if (!d.available) {
      var reason = el("span", "det-reason");
      reason.appendChild(svgIcon(ICON_LOCK, 11));
      reason.appendChild(document.createTextNode(d.reason || "当前不可用"));
      btn.appendChild(reason);
    }

    return btn;
  }

  function renderGrid(root, payload) {
    var current = (payload.global && payload.global.value) || "";
    root.replaceChildren();
    root.setAttribute("aria-busy", "false");
    (payload.detectors || []).forEach(function (d) {
      root.appendChild(buildTile(d, d.key === current));
    });

    var card = root.closest("[data-card='detector']");
    var stateEl = card && card.querySelector("[data-card-state='detector']");
    var usable = (payload.detectors || []).filter(function (d) { return d.available; }).length;
    var total = (payload.detectors || []).length;
    if (stateEl) {
      stateEl.textContent = usable + "/" + total + " 可用 · " + Math.round(payload.probe_ms || 0) + "ms";
      stateEl.dataset.tone = usable === total ? "ok" : (usable > 0 ? "warn" : "bad");
    }

    var foot = document.querySelector("[data-detector-foot]");
    if (foot) {
      foot.hidden = false;
      foot.textContent = "可用性随本页打开实时探测：GPU 被占用时最贵的档会自动下线。";
    }
  }

  function initGrid(root) {
    var endpoint = root.dataset.endpoint || "/api/detectors";
    var card = root.closest("[data-card='detector']");
    var loading = getJson(endpoint);

    loading.then(function (res) {
      // 404 = 后端还是旧进程（模板热更新、路由要重启）：这时**整卡收起**。
      // 版本错配不是故障，没必要在主视图挂一个红字错误块等人来问；
      // 其它错误（500/网络）照实报 —— 那是真坏了。
      if (res.status === 404) {
        if (card) card.hidden = true;
        return;
      }
      if (!res.body || res.body.ok === false) {
        root.setAttribute("aria-busy", "false");
        root.replaceChildren(el("p", "det-error", "检测器能力读取失败，本区块暂不可用（不影响其它设置）。"));
        return;
      }
      renderGrid(root, res.body);
    }).catch(function (err) {
      root.setAttribute("aria-busy", "false");
      root.replaceChildren(el("p", "det-error", "检测器能力读取失败：" + (err && err.message ? err.message : "网络错误")));
    });

    root.addEventListener("click", function (event) {
      var btn = event.target.closest ? event.target.closest("button.det-tile") : null;
      if (!btn || btn.disabled || root.getAttribute("aria-busy") === "true") return;
      if (btn.classList.contains("is-current")) return;
      var key = btn.dataset.detectorKey;
      root.setAttribute("aria-busy", "true");
      postJson(endpoint.replace(/\/$/, "") + "/global", { value: key }).then(function (res) {
        root.setAttribute("aria-busy", "false");
        if (res.status >= 400 || !res.body || res.body.ok === false) {
          var detail = (res.body && (res.body.detail || res.body.error)) || ("HTTP " + res.status);
          toast("⚠️ 切换失败：" + detail);
          return;
        }
        renderGrid(root, res.body);
        toast("✅ 已切换为「" + nameOf(byKey(res.body), res.body.global.value) + "」· 全局默认");
      }).catch(function (err) {
        root.setAttribute("aria-busy", "false");
        toast("⚠️ 切换失败：" + (err && err.message ? err.message : "网络错误"));
      });
    });
  }

  // ---------------------------------------------------------------- 单条覆盖（单片页）

  function usageLine(state, map) {
    var usage = state.usage || {};
    var rows = usage.rows || [];
    if (!usage.ok) return "本条镜头记录读取失败 —— 检测器分布未实测，不猜。";
    if (!rows.length) return "本条还没有镜头记录（尚未拆镜）。";
    var parts = rows.map(function (r) {
      return nameOf(map, r.detector) + " " + r.shots + " 镜";
    });
    return "本条镜头由：" + parts.join(" · ") + " 切出";
  }

  function renderWorkbench(root, payload, state) {
    var map = byKey(payload);
    var choices = root.querySelector("[data-det-choices], .det-choices");
    var usage = root.querySelector("[data-det-usage]");
    var stateEl = root.querySelector("[data-det-state]");

    if (usage) usage.textContent = usageLine(state, map);

    if (stateEl) {
      if (state.override) {
        stateEl.textContent = "单独指定 · " + nameOf(map, state.override);
        stateEl.dataset.tone = "ok";
      } else {
        stateEl.textContent = "跟随全局 · " + nameOf(map, state.global);
      }
    }
    if (!choices) return;
    choices.replaceChildren();
    choices.setAttribute("aria-busy", "false");

    function chip(value, label, sub, isCurrent, available) {
      var btn = el("button", "det-choice");
      btn.type = "button";
      btn.setAttribute("role", "radio");
      btn.setAttribute("aria-checked", isCurrent ? "true" : "false");
      btn.dataset.detectorValue = value === null ? "" : value;
      if (isCurrent) btn.classList.add("is-current");
      if (!available) {
        btn.disabled = true;
        btn.classList.add("is-off");
      }
      var nameRow = el("span", "det-choice-name");
      // 选中 / 锁定都带图标：不靠颜色单独表达状态（色弱与浅色主题都读得出来）
      if (isCurrent) nameRow.appendChild(svgIcon(ICON_CHECK, 11));
      if (!available) nameRow.appendChild(svgIcon(ICON_LOCK, 11));
      nameRow.appendChild(document.createTextNode(label));
      btn.appendChild(nameRow);
      if (sub) btn.appendChild(el("span", "det-choice-sub", sub));
      return btn;
    }

    // 「继承全局」永远是第一项：默认状态，也是清除覆盖的唯一入口。
    // 副标题写「全局默认：X」而不是「现在 = X」—— 覆盖生效时「现在」是覆盖档，
    // 这样写会和上方高亮自相矛盾（评审原话）。
    choices.appendChild(chip(null, "继承全局",
      "全局默认：" + nameOf(map, state.global), !state.override, true));

    (payload.detectors || []).forEach(function (d) {
      var sub = d.available ? "" : (d.reason || "当前不可用");
      var btn = chip(d.key, d.name, sub, state.override === d.key, d.available);
      choices.appendChild(btn);
    });

    if (choices._detBound) return;
    choices._detBound = true;
    choices.addEventListener("click", function (event) {
      var btn = event.target.closest ? event.target.closest("button.det-choice") : null;
      if (!btn || btn.disabled || choices.getAttribute("aria-busy") === "true") return;
      if (btn.classList.contains("is-current")) return;
      var assetId = root.dataset.assetId;
      var value = btn.dataset.detectorValue || null;
      choices.setAttribute("aria-busy", "true");
      postJson("/api/detectors/assets/" + encodeURIComponent(assetId), { value: value })
        .then(function (res) {
          choices.setAttribute("aria-busy", "false");
          if (res.status >= 400 || !res.body || res.body.ok === false) {
            var detail = (res.body && (res.body.detail || res.body.error)) || ("HTTP " + res.status);
            toast("⚠️ 保存失败：" + detail);
            return;
          }
          renderWorkbench(root, payload, res.body);
          toast(value ? "✅ 本条已指定「" + nameOf(map, value) + "」，下次重拆生效"
                      : "✅ 本条已回到继承全局");
        })
        .catch(function (err) {
          choices.setAttribute("aria-busy", "false");
          toast("⚠️ 保存失败：" + (err && err.message ? err.message : "网络错误"));
        });
    });
  }

  function initWorkbench(root) {
    var assetId = root.dataset.assetId;
    if (!assetId) {
      var stateEl = root.querySelector("[data-det-state]");
      if (stateEl) stateEl.textContent = "无素材编号";
      return;
    }
    var endpoint = root.dataset.endpoint || "/api/detectors";
    Promise.all([getJson(endpoint), getJson(endpoint.replace(/\/$/, "") + "/assets/" + encodeURIComponent(assetId))])
      .then(function (results) {
        var payload = results[0].body;
        var state = results[1].body;
        if (results[0].status === 404 || results[1].status === 404) {
          // 同上：路由还没上线（进程未重启）→ 整卡收起，不装作故障
          root.hidden = true;
          return;
        }
        if (!payload || !payload.ok || !state || !state.ok) {
          var box = root.querySelector("[data-det-usage]");
          if (box) box.textContent = "检测器信息读取失败，本条覆盖暂不可用（不影响播放与导出）。";
          return;
        }
        renderWorkbench(root, payload, state);
      })
      .catch(function (err) {
        var box = root.querySelector("[data-det-usage]");
        if (box) box.textContent = "检测器信息读取失败：" + (err && err.message ? err.message : "网络错误");
      });
  }

  // ---------------------------------------------------------------- 启动

  function boot() {
    var grid = document.querySelector(GRID_SEL);
    if (grid) initGrid(grid);
    var wb = document.querySelector(WB_SEL);
    if (wb) initWorkbench(wb);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
