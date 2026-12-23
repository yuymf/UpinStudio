/* assets-search.js — /assets 画册搜索条（卡 t_637d31e6）。
   CSP 是 script-src 'self'，所以逻辑只能落静态文件，模板里不许内联。

   这个文件刻意只做三件"原生 GET 做不到"的事，绝不接管提交：
     1. 桌面（≥768px）落地时 URL 带 q → 把焦点放回输入框（preventScroll，不跳动）；
        <768px 不抢焦点 —— 手机一进页面就弹键盘会盖住结果。
     2. 中文 IME 组字期间的 Enter 是"上屏"而不是"提交"，必须挡住表单默认提交。
     3. 输入时同步 `×` 的可见性（服务端只在 q 非空时渲染 is-visible）。
   逐字自动提交是**明确不做**的：专柜下钻层首屏实测 1.32s，逐字提交会打成幻灯片。
   清空按钮本身是 <a href>，无 JS 也能用，这里不碰它。 */
(function () {
  "use strict";

  var input = document.getElementById("assets-search-input");
  var form = document.getElementById("assets-search-form");
  if (!input || !form) {
    return;
  }
  var clearBtn = document.getElementById("assets-search-clear");
  var composing = false;

  function syncClear() {
    if (!clearBtn) {
      return;
    }
    if (input.value) {
      clearBtn.classList.add("is-visible");
    } else {
      clearBtn.classList.remove("is-visible");
    }
  }

  input.addEventListener("compositionstart", function () {
    composing = true;
  });
  input.addEventListener("compositionend", function () {
    composing = false;
  });
  // 兜底：组字被 blur / 切窗打断时浏览器可能不发 compositionend。
  input.addEventListener("focusout", function () {
    composing = false;
  });

  input.addEventListener("keydown", function (e) {
    if (e.key !== "Enter") {
      return;
    }
    // isComposing 覆盖 Chrome/Firefox/新版 Safari；keyCode 229 兜底老 Safari。
    if (e.isComposing || composing || e.keyCode === 229) {
      e.preventDefault();
    }
  });

  // 组字中就算浏览器仍派发了 submit（某些 IME 组合），也不要走。
  form.addEventListener("submit", function (e) {
    if (composing) {
      e.preventDefault();
    }
  });

  input.addEventListener("input", syncClear);

  // 桌面带 q 落地：焦点回填（preventScroll 防止页面被拽到顶），光标放末尾。
  if (input.value && window.matchMedia && window.matchMedia("(min-width: 768px)").matches) {
    try {
      input.focus({ preventScroll: true });
    } catch (_) {
      input.focus();
    }
    var end = input.value.length;
    try {
      input.setSelectionRange(end, end);
    } catch (_) {
      /* type=search 在个别浏览器上不支持 setSelectionRange，忽略 */
    }
  }
})();
