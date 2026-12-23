/* 账户入口 chip（卡 t_3336ea07 · 二次交付）
 *
 * 页头右上角那枚「头像 + 身份名 + 折叠箭头」的 chip 就是账户入口（始终可见）。
 * 菜单内容：账户 / 设置 / ── / 退出登录。
 *
 * 契约：
 *   - 触发器是 <button aria-haspopup="menu" aria-expanded>，`aria-expanded` 与可见性同步；
 *   - 键盘：Enter/Space 打开（原生 click）；ArrowDown/ArrowUp 打开并聚焦首/末项；
 *           菜单内 ArrowDown/ArrowUp 循环、Home/End 跳、Esc 关闭并把焦点还给触发器、Tab 关闭；
 *   - 指针：点面板外任意位置关闭；点菜单项（链接）后关闭；
 *   - 身份名与「单密码自托管 / 未启用鉴权」只取 /api/session 的真实返回值；读不到
 *     （401 / 网络失败）就保留中性的「账户」二字、菜单头整块不摆 —— 不拿假身份兜底；
 *   - 「退出登录」只在 auth_mode === "single-password" 时出现：鉴权没启用时
 *     POST /logout 是 404，摆出来就是假功能。
 *
 * 不抛异常：所有 fetch 都 catch，避免污染 console（验收要求 0 console.error）。
 */
(function () {
  "use strict";

  var btn = document.getElementById("account-menu-btn");
  var menu = document.getElementById("account-menu");
  if (!btn || !menu) return;

  var sep = document.getElementById("account-menu-sep");
  var logout = document.getElementById("account-menu-logout");
  var nameEl = document.getElementById("account-menu-name");
  var head = document.getElementById("account-menu-head");
  var idEl = document.getElementById("account-menu-identity");
  var modeEl = document.getElementById("account-menu-mode");

  /* 只有服务端真有的两种形态；别的值（或没拿到）就不摆说明行 */
  var MODE_TEXT = {
    "single-password": "单密码自托管 · 本机管理员",
    none: "未启用鉴权 · 本机管理员"
  };

  /* 可见的 menuitem（退出登录默认 hidden，未启用鉴权时永远不参与 Tab 顺序） */
  function items() {
    var all = menu.querySelectorAll('[role="menuitem"]');
    var out = [];
    for (var i = 0; i < all.length; i += 1) {
      var el = all[i];
      if (el.closest("[hidden]")) continue;
      out.push(el);
    }
    return out;
  }

  function isOpen() {
    return btn.getAttribute("aria-expanded") === "true";
  }

  function open(focusIndex) {
    if (isOpen()) return;
    menu.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    if (typeof focusIndex === "number") {
      var list = items();
      if (list.length) {
        var idx = focusIndex < 0 ? list.length - 1 : Math.min(focusIndex, list.length - 1);
        list[idx].focus();
      }
    }
  }

  function close(refocus) {
    if (!isOpen()) return;
    menu.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    if (refocus) btn.focus();
  }

  /* 身份 / 鉴权形态：页面加载时问一次。失败 = 什么都不改（菜单照常能开）。 */
  function loadSession() {
    try {
      fetch("/api/session", {
        credentials: "same-origin",
        cache: "no-store",
        headers: { Accept: "application/json" }
      })
        .then(function (res) {
          return res.ok ? res.json() : null;
        })
        .then(function (data) {
          if (!data) return;
          var identity = typeof data.identity === "string" ? data.identity.trim() : "";
          if (identity && nameEl) {
            nameEl.textContent = identity;
            btn.setAttribute("aria-label", "账户菜单：" + identity);
          }
          var mode = MODE_TEXT[data.auth_mode];
          if (identity && mode && head && idEl && modeEl) {
            idEl.textContent = identity;
            modeEl.textContent = mode;
            head.hidden = false;
          }
          if (data.auth_mode === "single-password" && logout) {
            logout.hidden = false;
            if (sep) sep.hidden = false;
          }
        })
        .catch(function () {
          /* 读不到就不填：中性「账户」标签 + 菜单里只有账户 / 设置两项 */
        });
    } catch (err) {
      /* fetch 被策略拦下：同上 */
    }
  }

  btn.addEventListener("click", function (ev) {
    ev.preventDefault();
    if (isOpen()) {
      close(false);
      return;
    }
    /* 键盘激活（Enter / Space）的 click 事件 detail === 0：按 ARIA APG 菜单按钮范式，
       展开后焦点直接落在第一项；鼠标点击则保持焦点在触发器上（不抢用户的鼠标意图）。 */
    open(ev.detail === 0 ? 0 : undefined);
  });

  btn.addEventListener("keydown", function (ev) {
    if (ev.key === "ArrowDown") {
      ev.preventDefault();
      if (!isOpen()) {
        open(0);
      } else {
        var list = items();
        if (list.length) list[0].focus();
      }
    } else if (ev.key === "ArrowUp") {
      ev.preventDefault();
      open(-1);
    } else if (ev.key === "Escape") {
      close(false);
    }
  });

  menu.addEventListener("keydown", function (ev) {
    var list = items();
    if (!list.length) return;
    var current = list.indexOf(document.activeElement);

    if (ev.key === "Escape") {
      ev.preventDefault();
      close(true);
    } else if (ev.key === "Tab") {
      /* Tab 离开菜单就收起（焦点自然往下走，不强行抢回） */
      close(false);
    } else if (ev.key === "ArrowDown") {
      ev.preventDefault();
      list[(current + 1 + list.length) % list.length].focus();
    } else if (ev.key === "ArrowUp") {
      ev.preventDefault();
      list[(current - 1 + list.length) % list.length].focus();
    } else if (ev.key === "Home") {
      ev.preventDefault();
      list[0].focus();
    } else if (ev.key === "End") {
      ev.preventDefault();
      list[list.length - 1].focus();
    }
  });

  document.addEventListener(
    "pointerdown",
    function (ev) {
      if (!isOpen()) return;
      if (menu.contains(ev.target) || btn.contains(ev.target)) return;
      close(false);
    },
    true
  );

  /* 焦点跑到菜单和触发器之外（例如用鼠标点页面别处后按 Tab）也收起 */
  document.addEventListener("focusin", function (ev) {
    if (!isOpen()) return;
    if (menu.contains(ev.target) || btn.contains(ev.target)) return;
    close(false);
  });

  loadSession();
})();
