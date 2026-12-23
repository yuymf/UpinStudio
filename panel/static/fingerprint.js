/* 拉片报告 · 导出层（卡 t_b0a39439）
 *
 * 只做两件事：
 *   1. 「导出 PNG」：把面板数据画进 1200×630 canvas，再触发真实下载（社交可分享尺寸）。
 *   2. 「导出 MD」：纯 <a download> 走服务端 /api/author/fingerprint.md（无 JS 也能用）。
 *
 * 数据来自模板里 <script type="application/json" id="fp-data">（同源同算，
 * 见 panel/fingerprint.py）。**零图表库依赖**：全部手绘，配色从 CSS 变量现取，
 * 保证 PNG 跟当前主题（dark/light）一致。
 *
 * 注意：本文件不在 app.py 的 asset_v 白名单里 —— 改动后必须手动 bump 模板里的 ?v=。
 */
(function () {
  "use strict";

  var W = 1200;
  var H = 630;
  var FONT = '-apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans CJK SC",' +
             '"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif';
  var MONO = 'ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,monospace';

  var FALLBACK = {
    dark: { bg: "#0e1013", surface: "#15181d", surface2: "#1a1e24", line: "#242a31",
            fg: "#f1f3f5", fgDim: "#9ca3af", fgFaint: "#6b7280", accent: "#e08a3c",
            cool: "#4fa89a", still: "#6b7787" },
    light: { bg: "#f8fafc", surface: "#ffffff", surface2: "#f1f5f9", line: "#e2e8f0",
             fg: "#0f172a", fgDim: "#475569", fgFaint: "#64748b", accent: "#b8641c",
             cool: "#2f7d72", still: "#6b7787" }
  };

  function resolvedTheme() {
    var t = document.documentElement.dataset.theme;
    if (t === "dark" || t === "light") return t;
    try {
      if (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches) return "light";
    } catch (_) {}
    return "dark";
  }

  function palette() {
    var theme = resolvedTheme();
    var base = FALLBACK[theme];
    var cs = null;
    try { cs = getComputedStyle(document.documentElement); } catch (_) {}
    function v(name, fallback) {
      if (!cs) return fallback;
      var raw = (cs.getPropertyValue(name) || "").trim();
      return raw || fallback;
    }
    return {
      bg: v("--bg", base.bg),
      surface: v("--surface", base.surface),
      surface2: v("--surface-2", base.surface2),
      line: v("--line", base.line),
      fg: v("--fg", base.fg),
      fgDim: v("--fg-dim", base.fgDim),
      fgFaint: v("--fg-faint", base.fgFaint),
      accent: v("--band-strong", base.accent),
      cool: v("--band-subtle", base.cool),
      still: v("--band-still", base.still)
    };
  }

  function fmt(n, digits) {
    var x = Number(n) || 0;
    return x.toFixed(digits == null ? 1 : digits);
  }

  function thousands(n) {
    return String(Math.round(Number(n) || 0)).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  }

  function roundRect(ctx, x, y, w, h, r) {
    var rr = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rr, y);
    ctx.lineTo(x + w - rr, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + rr);
    ctx.lineTo(x + w, y + h - rr);
    ctx.quadraticCurveTo(x + w, y + h, x + w - rr, y + h);
    ctx.lineTo(x + rr, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - rr);
    ctx.lineTo(x, y + rr);
    ctx.quadraticCurveTo(x, y, x + rr, y);
    ctx.closePath();
  }

  function draw(data) {
    var c = palette();
    var canvas = document.createElement("canvas");
    canvas.width = W;
    canvas.height = H;
    var ctx = canvas.getContext("2d");

    ctx.fillStyle = c.bg;
    ctx.fillRect(0, 0, W, H);

    // ---- 页头 ----
    ctx.textBaseline = "alphabetic";
    ctx.fillStyle = c.accent;
    ctx.font = "600 15px " + FONT;
    ctx.fillText("UpinStudio · 拉片报告", 44, 52);

    ctx.fillStyle = c.fgFaint;
    ctx.font = "13px " + MONO;
    ctx.textAlign = "right";
    ctx.fillText(data.generated_at || "", W - 44, 52);
    ctx.textAlign = "left";

    // ---- 博主 ----
    ctx.fillStyle = c.fg;
    ctx.font = "700 40px " + FONT;
    ctx.fillText(data.author, 44, 106);

    ctx.fillStyle = c.fgDim;
    ctx.font = "15px " + FONT;
    ctx.fillText(thousands(data.n_shots) + " 镜 · " + fmt(data.footage_min, 1) + " 分钟素材 · " +
                 (data.tone && data.tone.label ? data.tone.label : ""), 44, 136);

    // ---- 一句话结论 ----
    roundRect(ctx, 44, 156, W - 88, 64, 8);
    ctx.fillStyle = c.surface2;
    ctx.fill();
    ctx.strokeStyle = c.accent;
    ctx.globalAlpha = 0.34;
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.globalAlpha = 1;

    ctx.fillStyle = c.accent;
    ctx.font = "600 12px " + FONT;
    ctx.fillText("一句话", 62, 194);
    ctx.fillStyle = c.fg;
    ctx.font = "18px " + FONT;
    ctx.fillText(data.conclusion || "", 112, 194);

    // ---- 三栏 ----
    var gap = 24;
    var colW = (W - 88 - gap * 2) / 3;
    var colX = [44, 44 + colW + gap, 44 + (colW + gap) * 2];
    var colTop = 252;
    var colBottom = 556;

    for (var i = 0; i < 3; i++) {
      roundRect(ctx, colX[i], colTop, colW, colBottom - colTop, 10);
      ctx.fillStyle = c.surface;
      ctx.fill();
      ctx.strokeStyle = c.line;
      ctx.lineWidth = 1;
      ctx.stroke();
    }

    var pad = 16;

    // ===== 第 1 栏：节奏 =====
    var x1 = colX[0] + pad;
    var w1 = colW - pad * 2;
    var y = colTop + 30;
    ctx.fillStyle = c.fg;
    ctx.font = "600 15px " + FONT;
    ctx.fillText("节奏", x1, y);

    var kpis = [
      [fmt(data.cuts_per_min, 1), "切 / 分"],
      [fmt(data.avg_dur, 2), "平均镜长 s"],
      [fmt(data.var_dur, 2), "镜长方差 s²"],
      [fmt(data.long_ratio, 1) + "%", "长镜 >8s"]
    ];
    var kw = (w1 - 8) / 2;
    var kh = 54;
    for (var k = 0; k < kpis.length; k++) {
      var kx = x1 + (k % 2) * (kw + 8);
      var ky = y + 12 + Math.floor(k / 2) * (kh + 8);
      roundRect(ctx, kx, ky, kw, kh, 6);
      ctx.fillStyle = c.surface2;
      ctx.fill();
      ctx.fillStyle = c.fg;
      ctx.font = "600 20px " + MONO;
      ctx.fillText(kpis[k][0], kx + 10, ky + 27);
      ctx.fillStyle = c.fgFaint;
      ctx.font = "11px " + FONT;
      ctx.fillText(kpis[k][1], kx + 10, ky + 44);
    }

    // 时长分布堆叠条
    var barY = y + 12 + kh * 2 + 8 + 14;
    var barW = w1;
    var barH = 9;
    roundRect(ctx, x1, barY, barW, barH, 4);
    ctx.fillStyle = c.surface2;
    ctx.fill();
    var segs = data.duration || [];
    var sx = x1;
    var shades = [0.82, 0.46, 0.24];
    for (var s = 0; s < segs.length; s++) {
      var sw = barW * (Number(segs[s].pct) || 0) / 100;
      ctx.save();
      roundRect(ctx, x1, barY, barW, barH, 4);
      ctx.clip();
      ctx.fillStyle = c.fg;
      ctx.globalAlpha = shades[s] || 0.3;
      ctx.fillRect(sx, barY, sw, barH);
      ctx.restore();
      sx += sw;
    }

    // 图例
    var ly = barY + 24;
    ctx.font = "11px " + FONT;
    var lx = x1;
    for (var g = 0; g < segs.length; g++) {
      var label = segs[g].label + " " + fmt(segs[g].pct, 1) + "%";
      var tw = ctx.measureText(label).width;
      if (lx + tw + 8 > x1 + w1) break;
      ctx.fillStyle = c.fgDim;
      ctx.fillText(label, lx + 8, ly);
      ctx.fillStyle = c.fg;
      ctx.globalAlpha = shades[g] || 0.3;
      ctx.fillRect(lx, ly - 7, 5, 5);
      ctx.globalAlpha = 1;
      lx += tw + 18;
    }

    // 运动强度
    var my = ly + 26;
    ctx.fillStyle = c.fgDim;
    ctx.font = "600 11px " + FONT;
    ctx.fillText("运动强度", x1, my);
    var rows = (data.motion && data.motion.rows) || [];
    var ry = my + 18;
    for (var m = 0; m < rows.length; m++) {
      drawRow(ctx, c, x1, ry, w1, rows[m].label, Number(rows[m].pct) || 0, m === 0);
      ry += 24;
    }

    // ===== 第 2 栏：语法 =====
    var x2 = colX[1] + pad;
    var w2 = colW - pad * 2;
    var y2 = colTop + 30;
    ctx.fillStyle = c.fg;
    ctx.font = "600 15px " + FONT;
    ctx.fillText("语法", x2, y2);

    var dims = ["shot_scale", "camera", "mood_primary"];
    var gy = y2 + 22;
    for (var d = 0; d < dims.length; d++) {
      var grp = (data.grammar || {})[dims[d]];
      if (!grp) continue;
      ctx.fillStyle = c.fgDim;
      ctx.font = "600 11px " + FONT;
      ctx.fillText(grp.label, x2, gy);
      ctx.fillStyle = c.fgFaint;
      ctx.font = "10px " + MONO;
      var covTxt = "覆盖 " + fmt(grp.coverage_pct, 1) + "%";
      ctx.fillText(covTxt, x2 + w2 - ctx.measureText(covTxt).width, gy);
      var gy2 = gy + 16;
      var grows = grp.rows || [];
      for (var r = 0; r < grows.length; r++) {
        drawRow(ctx, c, x2, gy2, w2, grows[r].label, Number(grows[r].pct) || 0, r === 0);
        gy2 += 22;
      }
      gy = gy2 + 14;
    }

    // ===== 第 3 栏：调色 =====
    var x3 = colX[2] + pad;
    var w3 = colW - pad * 2;
    var y3 = colTop + 30;
    ctx.fillStyle = c.fg;
    ctx.font = "600 15px " + FONT;
    ctx.fillText("调色", x3, y3);

    var sws = (data.palette && data.palette.swatches) || [];
    var scw = (w3 - 16) / 3;
    var chipH = 42;
    for (var p = 0; p < sws.length && p < 6; p++) {
      var px = x3 + (p % 3) * (scw + 8);
      var py = y3 + 14 + Math.floor(p / 3) * (chipH + 34);
      roundRect(ctx, px, py, scw, chipH, 6);
      ctx.fillStyle = sws[p].hex;      // ← DB 里的真实 dominant_hex，不做任何近似
      ctx.fill();
      ctx.strokeStyle = c.line;
      ctx.lineWidth = 1;
      ctx.stroke();
      ctx.fillStyle = c.fgDim;
      ctx.font = "10px " + MONO;
      ctx.fillText(sws[p].hex, px, py + chipH + 14);
      ctx.fillStyle = c.fg;
      ctx.font = "600 11px " + MONO;
      ctx.fillText(fmt(sws[p].pct, 1) + "%", px, py + chipH + 29);
    }

    // 冷暖条
    var tone = data.tone || {};
    var ty = y3 + 14 + (chipH + 34) * 2 + 6;
    roundRect(ctx, x3, ty, w3, 9, 4);
    ctx.fillStyle = c.surface2;
    ctx.fill();
    var tx = x3;
    var tones = [
      [Number(tone.warm_pct) || 0, c.accent],
      [Number(tone.cool_pct) || 0, c.cool],
      [Number(tone.neutral_pct) || 0, c.still]
    ];
    for (var t = 0; t < tones.length; t++) {
      var twd = w3 * tones[t][0] / 100;
      ctx.save();
      roundRect(ctx, x3, ty, w3, 9, 4);
      ctx.clip();
      ctx.fillStyle = tones[t][1];
      ctx.fillRect(tx, ty, twd, 9);
      ctx.restore();
      tx += twd;
    }
    ctx.fillStyle = c.fgDim;
    ctx.font = "11px " + FONT;
    ctx.fillText("暖 " + fmt(tone.warm_pct, 1) + "% · 冷 " + fmt(tone.cool_pct, 1) +
                 "% · 中性 " + fmt(tone.neutral_pct, 1) + "%", x3, ty + 28);

    // ---- 页脚 ----
    ctx.strokeStyle = c.line;
    ctx.beginPath();
    ctx.moveTo(44, 576);
    ctx.lineTo(W - 44, 576);
    ctx.stroke();
    ctx.fillStyle = c.fgFaint;
    ctx.font = "11px " + FONT;
    ctx.fillText("数据源：shots 现成字段统计（dur_sec / f_shot_scale / f_camera / f_mood_primary / " +
                 "motion_band / dominant_hex），零新算力", 44, 598);
    ctx.textAlign = "right";
    ctx.fillText("UpinStudio", W - 44, 598);
    ctx.textAlign = "left";

    return canvas;
  }

  function drawRow(ctx, c, x, y, w, label, pct, strong) {
    var labelW = 56;
    var valW = 46;
    ctx.fillStyle = strong ? c.fg : c.fgDim;
    ctx.font = (strong ? "600 " : "") + "12px " + FONT;
    ctx.fillText(String(label), x, y + 10);
    var trackX = x + labelW;
    var trackW = w - labelW - valW - 10;
    if (trackW < 10) trackW = 10;
    roundRect(ctx, trackX, y + 3, trackW, 6, 3);
    ctx.fillStyle = c.surface2;
    ctx.fill();
    ctx.strokeStyle = c.line;
    ctx.lineWidth = 1;
    ctx.stroke();
    var fillW = Math.max(2, trackW * Math.min(100, Math.max(0, pct)) / 100);
    ctx.save();
    roundRect(ctx, trackX, y + 3, trackW, 6, 3);
    ctx.clip();
    ctx.fillStyle = strong ? c.accent : c.fgFaint;
    ctx.fillRect(trackX, y + 3, fillW, 6);
    ctx.restore();
    ctx.fillStyle = c.fg;
    ctx.font = "11px " + MONO;
    ctx.textAlign = "right";
    ctx.fillText(fmt(pct, 1) + "%", x + w, y + 10);
    ctx.textAlign = "left";
  }

  function downloadCanvas(canvas, filename) {
    return new Promise(function (resolve, reject) {
      canvas.toBlob(function (blob) {
        if (!blob) { reject(new Error("toBlob failed")); return; }
        var url = URL.createObjectURL(blob);
        var a = document.createElement("a");
        a.href = url;
        a.download = filename;
        a.rel = "noopener";
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(url); }, 4000);
        resolve(blob.size);
      }, "image/png");
    });
  }

  function boot() {
    var root = document.querySelector("[data-fp]");
    if (!root) return;
    var holder = document.getElementById("fp-data");
    var data = null;
    try { data = JSON.parse(holder ? holder.textContent : "null"); } catch (_) { data = null; }
    if (!data) return;

    var pngBtn = root.querySelector("[data-fp-png]");
    if (pngBtn) {
      pngBtn.disabled = false;
      pngBtn.addEventListener("click", function () {
        var canvas = draw(data);
        var name = "拉片报告-" + data.author + ".png";
        pngBtn.disabled = true;
        downloadCanvas(canvas, name).then(function () {
          pngBtn.disabled = false;
          pngBtn.dataset.state = "done";
        }).catch(function () {
          pngBtn.disabled = false;
          pngBtn.dataset.state = "error";
        });
      });
    }

    // MD：模板已经把 key 拼进 href；这里只在缺失时兜一层，不重复带 view 参数
    var mdLink = root.querySelector("[data-fp-md]");
    if (mdLink && data.author && mdLink.href.indexOf("key=") < 0) {
      mdLink.href = "/api/author/fingerprint.md?key=" + encodeURIComponent(data.author);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }

  // 供自动化验收调用（Playwright 里直接 await window.PanelFingerprint.renderPng()）
  window.PanelFingerprint = {
    render: function () { return draw(window.__FP_DATA__ || lastData()); },
    data: lastData
  };
  var _data = null;
  function lastData() {
    var holder = document.getElementById("fp-data");
    if (_data) return _data;
    try { _data = JSON.parse(holder ? holder.textContent : "null"); } catch (_) { _data = null; }
    return _data;
  }
})();
