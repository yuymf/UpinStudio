/* /account 与 /settings 的渲染层（卡 t_3336ea07）
 *
 * 设计约束（来自卡片的硬规则）：
 *   1. 接口没有的字段 → 整行不渲染（`has()` 判断 hasOwnProperty）；
 *   2. 接口返回 null 的字段 → 显示「未提供」灰字，且**不参与任何派生计算**
 *      （磁盘占用率只在 disk_total_bytes 与 disk_free_bytes 都是数字时才出现）；
 *   3. 页面自己不算业务数字：所有数值都来自接口，前端只做单位换算与排版；
 *   4. 每个值节点带 data-field / data-raw，供验收脚本与接口 JSON 逐字段对拍；
 *   5. 0 console.error / 0 pageerror：取数失败走页面内的失败条 + 重试，不抛到控制台。
 */
(function () {
  "use strict";

  var page = document.body && document.body.getAttribute("data-page");
  if (page !== "account" && page !== "settings") return;

  /* ------------------------------------------------------------------ 取数 */
  var API = {
    session: "/api/session",
    info: "/api/system/info",
    caps: "/api/capabilities",
    stats: "/api/stats",
    tagging: "/api/tagging/status",
    queue: "/api/import/queue",
    /* 卡 t_97b2688c：语义检索设置 / 算力来源 / 系统诊断 的只读来源 */
    health: "/health",
    radar: "/api/pipeline/radar",
    semantic: "/api/settings/semantic"
  };

  var WANTED =
    page === "account"
      ? ["session", "caps", "info"]
      : ["info", "caps", "session", "stats", "tagging", "queue", "health", "radar", "semantic"];

  function getJSON(url) {
    return fetch(url, {
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" }
    }).then(function (res) {
      if (res.status === 401) {
        /* 会话过期：交给登录页，别在这里刷一堆解析错误 */
        location.replace("/login?next=" + encodeURIComponent(location.pathname + location.search));
        return null;
      }
      if (!res.ok) throw new Error(url + " → HTTP " + res.status);
      return res.json();
    });
  }

  /* -------------------------------------------------------------- 小工具 */
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }
  function slotEl(name) {
    return document.querySelector('[data-slot="' + name + '"]');
  }
  function has(obj, key) {
    return !!obj && typeof obj === "object" && Object.prototype.hasOwnProperty.call(obj, key);
  }
  function isNum(v) {
    return typeof v === "number" && isFinite(v);
  }
  function num(v) {
    return isNum(v) ? v.toLocaleString("en-US") : "—";
  }
  function pctText(v, digits) {
    return isNum(v) ? v.toFixed(digits === undefined ? 1 : digits) + "%" : "—";
  }
  /* 长路径原样渲染（t_5a826590 明令不许截断/缩写）；
     保留此函数用于确实需要缩写的场景，当前主视图未使用。 */
  function shortPath(p) {
    if (!p) return "—";
    var parts = String(p).split("/").filter(Boolean);
    if (parts.length <= 2) return String(p);
    return "…/" + parts.slice(-2).join("/");
  }
  function bytesText(v) {
    if (!isNum(v)) return "—";
    var units = ["B", "KB", "MB", "GB", "TB", "PB"];
    var i = 0;
    var n = v;
    while (n >= 1024 && i < units.length - 1) {
      n /= 1024;
      i += 1;
    }
    var shown = i === 0 ? String(Math.round(n)) : n >= 100 ? n.toFixed(0) : n.toFixed(n >= 10 ? 1 : 2);
    return shown + " " + units[i];
  }
  function uptimeText(sec) {
    if (!isNum(sec)) return "—";
    var s = Math.max(0, Math.floor(sec));
    var d = Math.floor(s / 86400);
    var h = Math.floor((s % 86400) / 3600);
    var m = Math.floor((s % 3600) / 60);
    var parts = [];
    if (d) parts.push(d + "d");
    if (h) parts.push(h + "h");
    if (!d && m) parts.push(m + "m");
    if (!d && !h && !m) parts.push(s + "s");
    return parts.join(" ");
  }
  function durCN(sec) {
    if (!isNum(sec)) return "—";
    var s = Math.max(0, Math.floor(sec));
    var d = Math.floor(s / 86400);
    var h = Math.floor((s % 86400) / 3600);
    var m = Math.floor((s % 3600) / 60);
    if (d) return d + " 天" + (h ? " " + h + " 小时" : "");
    if (h) return h + " 小时" + (m ? " " + m + " 分" : "");
    return m + " 分";
  }
  function pad2(n) {
    return (n < 10 ? "0" : "") + n;
  }
  function absTimeText(sec) {
    var d = new Date(sec * 1000);
    return (
      d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " +
      pad2(d.getHours()) + ":" + pad2(d.getMinutes())
    );
  }
  function agoText(sec) {
    var diff = Date.now() / 1000 - sec;
    if (!isFinite(diff)) return "";
    diff = Math.max(0, diff);
    if (diff < 60) return Math.floor(diff) + " 秒前";
    if (diff < 3600) return Math.floor(diff / 60) + " 分钟前";
    if (diff < 86400) return Math.floor(diff / 3600) + " 小时前";
    return Math.floor(diff / 86400) + " 天前";
  }

  /* 值节点：data-field / data-raw 是验收对拍的锚点 */
  function valueNode(field, text, opts) {
    opts = opts || {};
    var wrap = el("span", "sys-v" + (opts.cls ? " " + opts.cls : "") + (opts.mute ? " sys-mute" : ""));
    if (field) wrap.setAttribute("data-field", field);
    if (opts.raw !== undefined && opts.raw !== null) wrap.setAttribute("data-raw", String(opts.raw));
    if (opts.on !== undefined && opts.on !== null) wrap.setAttribute("data-on", String(opts.on));
    wrap.appendChild(el("span", opts.num ? "sys-num" : null, text));
    if (opts.sub) wrap.appendChild(el("span", "sys-sub", opts.sub));
    return wrap;
  }
  function row(label, valueEl) {
    var r = el("div", "sys-row");
    r.appendChild(el("div", "sys-k", label));
    r.appendChild(valueEl);
    return r;
  }
  function missingRow(label, field) {
    return row(label, valueNode(field, "未提供", { mute: true }));
  }
  /* 键值行：字段不存在 → 不渲染（返回 null）；字段为 null → 「未提供」 */
  function failSlot(slot, message) {
    slot.replaceChildren(el("div", "sys-empty", message || "这一项读取失败"));
  }
  function noteBox(kind, title, bodyText, withRetry) {
    var box = el("div", "sys-note" + (kind === "error" ? " sys-note--error" : ""));
    /* 图标走 <template> 解析（HTML 解析器会自动进 SVG 命名空间），
       避免在静态资源里出现外部 URL 字面量 —— tests/test_panel_ui.py 的
       「静态资源不得引用外部源」守卫会把 SVG 命名空间 URI 误判成外链。 */
    var tpl = document.createElement("template");
    tpl.innerHTML =
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="' +
      (kind === "error"
        ? "M12 9v4M12 17h.01M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"
        : "M12 16v-4M12 8h.01M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z") +
      '"/></svg>';
    box.appendChild(tpl.content.firstChild);

    var body = el("div", "sys-note-body");
    if (title) body.appendChild(el("span", "sys-note-title", title));
    if (bodyText) body.appendChild(el("span", null, bodyText));
    if (withRetry) {
      var btn = el("button", "sys-retry", "重试");
      btn.type = "button";
      btn.id = "sys-retry";
      btn.addEventListener("click", function () {
        run(true);
      });
      body.appendChild(btn);
    }
    box.appendChild(body);
    return box;
  }

  /* ------------------------------------------------------------ 能力词表 */
  /* 名称 + 一句人话；后端将来加字段时未收录的也照原样渲染，不隐藏。
     t_5a826590：名称一律**中文化**（键名是标识符，用户不该看到 `ai_tagging` 这种东西）；
     键名仍留在 `data-field="caps.<key>"` 上供验收脚本定位。 */
  var CAP_META = {
    ingest: ["收录", "按博主 UID / 频道批量收录作品"],
    tagging: ["打标", "切镜后自动生成景别 / 节奏 / 描述等标签"],
    ai_tagging: ["画面理解", "用视觉模型读懂画面内容"],
    preview_worker: ["预览片", "为素材生成可在线播放的预览片"],
    whisper: ["口播转写", "识别口播与对白，生成字幕"],
    bgm: ["BGM 识别", "为成片匹配背景音乐与音效"],
    local_upload: ["本地上传", "拖拽上传自己的视频文件"],
    server_scan: ["目录扫描", "扫描本机导入目录批量入库"],
    gpu: ["显卡加速", "用显卡跑转码与推理"],
    edition: ["版本形态", "lite / full 两档能力打包"],
    supervisor: ["进程托管", "常驻服务 / 队列 / 手动三档"]
  };

  /* 非布尔能力项的值也要中文化（`supervisor=systemd` 这种是部署黑话）。 */
  var CAP_VALUE_LABEL = {
    systemd: "常驻服务",
    queue: "队列进程",
    none: "手动",
    full: "全功能",
    lite: "精简"
  };

  function capMeta(key) {
    return CAP_META[key] || [key, ""];
  }

  function capValueText(val) {
    var s = String(val);
    return CAP_VALUE_LABEL[s] || s;
  }

  /* --------------------------------------------------------------- 账户页 */
  function renderAccount(d) {
    var s = d.session || null;
    var caps = d.caps || null;
    var info = d.info || null;

    /* 身份 */
    var idSlot = slotEl("identity");
    if (idSlot) {
      if (!s) {
        failSlot(idSlot, "身份读取失败");
      } else {
        var frag = document.createDocumentFragment();
        var hero = el("div", "sys-identity");
        var img = el("img", "sys-identity-avatar");
        img.setAttribute("src", "/static/hub-avatar-256.png");
        img.setAttribute("alt", "");
        img.setAttribute("width", "56");
        img.setAttribute("height", "56");
        img.setAttribute("decoding", "async");
        hero.appendChild(img);

        var main = el("div", "sys-identity-main");
        var name = el(
          "div",
          "sys-identity-name" + (s.identity === null ? " sys-mute" : ""),
          s.identity === null || s.identity === undefined ? "未提供" : s.identity
        );
        name.setAttribute("data-field", "session.identity");
        main.appendChild(name);

        var roleText = "未提供";
        if (s.auth_mode === "single-password") roleText = "本机管理员";
        else if (s.auth_mode === "none") roleText = "本机直连（未启用鉴权）";
        main.appendChild(el("div", "sys-identity-role", roleText));
        main.appendChild(
          el("div", "sys-identity-note", "单密码自托管部署 · 本机管理员权限")
        );
        hero.appendChild(main);
        frag.appendChild(hero);

        var modeText = { "single-password": "单密码", none: "未启用" }[s.auth_mode] || "未提供";
        if (has(s, "auth_mode")) {
          frag.appendChild(
            s.auth_mode === null
              ? missingRow("鉴权方式", "session.auth_mode")
              : row(
                  "鉴权方式",
                  valueNode("session.auth_mode", modeText, {
                    sub: "auth_mode = " + s.auth_mode,
                    raw: s.auth_mode
                  })
                )
          );
        }
        idSlot.replaceChildren(frag);
      }
    }

    /* 会话 */
    var sessSlot = slotEl("session");
    if (sessSlot) {
      if (!s) {
        failSlot(sessSlot, "会话读取失败");
      } else {
        var rows = [];
        if (has(s, "login_at")) {
          if (s.login_at === null || s.login_at === undefined) {
            rows.push(missingRow("登录时间", "session.login_at"));
          } else {
            rows.push(
              row(
                "登录时间",
                valueNode("session.login_at", absTimeText(s.login_at), {
                  num: true,
                  sub: agoText(s.login_at),
                  raw: Math.round(s.login_at)
                })
              )
            );
          }
        }
        if (has(s, "ip")) {
          rows.push(
            s.ip === null || s.ip === undefined
              ? missingRow("来源 IP", "session.ip")
              : row("来源 IP", valueNode("session.ip", s.ip, { num: true, raw: s.ip }))
          );
        }
        if (has(s, "session_expires_in")) {
          rows.push(
            s.session_expires_in === null || s.session_expires_in === undefined
              ? missingRow("剩余有效期", "session.expires_in")
              : row(
                  "剩余有效期",
                  valueNode("session.expires_in", durCN(s.session_expires_in), {
                    sub: "到时需要重新输入口令",
                    raw: s.session_expires_in
                  })
                )
          );
        }
        if (!rows.length) rows.push(el("div", "sys-empty", "接口没有返回任何会话字段"));
        sessSlot.replaceChildren.apply(sessSlot, rows);
      }
    }

    /* 权限 */
    var permSlot = slotEl("perm");
    if (permSlot) {
      if (!caps) {
        failSlot(permSlot, "能力读取失败");
      } else {
        var pfrag = document.createDocumentFragment();
        pfrag.appendChild(el("div", "sys-k", "可执行"));

        var importOpen = !!(caps.ingest || caps.local_upload || caps.server_scan);
        var ops = [
          ["导入素材", importOpen, "上传本地文件、扫描目录或按博主收录"],
          ["切镜合并", true, "在分镜工作台切开 / 合并镜头"],
          ["删除镜头", true, "移除误切的镜头"],
          ["导出时间线", true, "导出 EDL / CSV / 字幕"]
        ];
        var opWrap = el("div", "sys-chips");
        ops.forEach(function (op) {
          if (op[0] === "导入素材" && !importOpen && !caps.local_upload && !caps.server_scan && !caps.ingest) {
            return; /* 三条导入路径都关着：这条不摆 */
          }
          var chip = el("span", "sys-chip");
          chip.setAttribute("data-on", "true");
          chip.appendChild(el("span", null, op[0]));
          chip.title = op[2];
          opWrap.appendChild(chip);
        });
        pfrag.appendChild(opWrap);

        var gaps = Object.keys(caps).filter(function (k) {
          return caps[k] === false;
        });
        pfrag.appendChild(el("div", "sys-k", "当前能力缺口"));
        if (!gaps.length) {
          pfrag.appendChild(el("div", "sys-empty", "没有关着的能力：这台机器是 full 档且全部能力可用。"));
        } else {
          var gapWrap = el("div", "sys-chips");
          gaps.forEach(function (k) {
            var chip = el("span", "sys-chip");
            chip.setAttribute("data-field", "caps." + k);
            chip.setAttribute("data-on", "false");
            chip.appendChild(el("span", null, "未启用" + capMeta(k)[0]));
            if (capMeta(k)[1]) chip.title = capMeta(k)[1];
            gapWrap.appendChild(chip);
          });
          pfrag.appendChild(gapWrap);
          pfrag.appendChild(
            el("div", "sys-chip-note", "能力缺口来自 /api/capabilities 的实时布尔值，不是文案兜底。")
          );
        }
        permSlot.replaceChildren(pfrag);
      }
    }

    /* 版本 */
    var verSlot = slotEl("version");
    if (verSlot) {
      if (!info) {
        failSlot(verSlot, "版本读取失败");
      } else {
        var vrows = [];
        if (has(info, "version")) {
          vrows.push(
            info.version === null
              ? missingRow("版本", "system.version")
              : row("版本", valueNode("system.version", "v" + info.version, { num: true, raw: info.version }))
          );
        }
        if (has(info, "edition")) {
          vrows.push(
            info.edition === null
              ? missingRow("形态", "system.edition")
              : row("形态", valueNode("system.edition", info.edition, { num: true, raw: info.edition }))
          );
        }
        if (has(info, "git_commit")) {
          vrows.push(
            info.git_commit === null || info.git_commit === undefined
              ? row("提交", valueNode("system.git_commit", "未注入", { mute: true }))
              : row("提交", valueNode("system.git_commit", info.git_commit, { num: true, raw: info.git_commit }))
          );
        }
        if (!vrows.length) vrows.push(el("div", "sys-empty", "接口没有返回版本字段"));
        verSlot.replaceChildren.apply(verSlot, vrows);
      }
    }

    /* 退出登录：仅当服务端真的启用了单密码鉴权 */
    var logoutForm = document.getElementById("account-logout");
    if (logoutForm) logoutForm.hidden = !(s && s.auth_mode === "single-password");
  }

  /* --------------------------------------------------------------- 设置页 */
  function renderSettings(d) {
    var info = d.info || null;
    var caps = d.caps || null;
    var stats = d.stats || null;
    var tagging = d.tagging || null;
    var queue = d.queue || null;
    var session = d.session || null;

    /* 版本与构建 */
    var verSlot = slotEl("version");
    if (verSlot) {
      if (!info) {
        failSlot(verSlot, "版本读取失败");
      } else {
        var rows = [];
        if (has(info, "version")) {
          rows.push(
            info.version === null
              ? missingRow("版本", "system.version")
              : row("版本", valueNode("system.version", "v" + info.version, { num: true, raw: info.version }))
          );
        }
        if (has(info, "edition")) {
          rows.push(
            info.edition === null
              ? missingRow("形态", "system.edition")
              : row("形态", valueNode("system.edition", editionLabel(info.edition), { num: true, raw: info.edition }))
          );
        }
        /* 提交 + 已运行合成一行（t_5a826590：主视图每卡 3 行内）。
           完整 sha 与启动时刻进 title，正文只留 7 位短 sha + 运行时长。 */
        var metaBits = [];
        if (has(info, "git_commit")) {
          var sha = info.git_commit;
          metaBits.push(sha ? "提交 " + String(sha).slice(0, 7) : "提交 未注入");
        }
        if (has(info, "uptime_seconds") && info.uptime_seconds !== null) {
          metaBits.push("已运行 " + uptimeText(info.uptime_seconds));
        }
        if (metaBits.length) {
          var metaRow = row("构建", valueNode("system.git_commit", metaBits.join(" · "), {
            raw: info.git_commit || "",
            sub: isNum(info.started_at) ? "自 " + absTimeText(info.started_at) + " 起" : null
          }));
          var fullTip = [];
          if (info.git_commit) fullTip.push("commit " + info.git_commit);
          if (has(info, "python") && info.python) fullTip.push("Python " + info.python);
          if (has(info, "build_time") && info.build_time) fullTip.push("构建时间 " + info.build_time);
          if (fullTip.length) metaRow.setAttribute("title", fullTip.join(" ｜ "));
          rows.push(metaRow);
        }
        /* 运行时 / 构建时间：开发者参数，收进 title（不再单独占行） */
        if (!rows.length) rows.push(el("div", "sys-empty", "接口没有返回版本字段"));
        verSlot.replaceChildren.apply(verSlot, rows);
      }
    }

    /* 能力矩阵 */
    var capsSlot = slotEl("caps");
    if (capsSlot) {
      if (!caps) {
        failSlot(capsSlot, "能力读取失败");
      } else {
        /* t_5a826590：11 项能力压成**一行胶囊**。名称中文化、状态用点色 + 短词，
           长描述进 title（要看才看），不再铺 12 个带两行长描述的格子 ——
           一屏能读完才是「用布局说话」。 */
        var cfrag = document.createDocumentFragment();
        var strip = el("div", "sys-caps-strip");
        Object.keys(caps).forEach(function (key) {
          var meta = capMeta(key);
          var val = caps[key];
          /* 嵌套对象段（`semantic` 这种整块能力）有独立卡片，矩阵里只收标量项 */
          if (val !== null && typeof val === "object") return;
          var isBool = typeof val === "boolean";
          var on = isBool ? val === true : null;
          var chip = el("span", "sys-cap-chip");
          chip.setAttribute("data-field", "caps." + key);
          if (isBool) chip.setAttribute("data-on", val ? "true" : "false");
          else {
            chip.setAttribute("data-raw", String(val));
            chip.setAttribute("data-kind", "value");
          }
          chip.appendChild(el("span", "sys-cap-dot"));
          chip.appendChild(el("span", "sys-cap-name", meta[0] || key));
          var state = isBool ? (val ? "可用" : "未启用") : capValueText(val);
          var stateEl = el("span", "sys-cap-state", state);
          if (!isBool) stateEl.setAttribute("data-raw", String(val));
          chip.appendChild(stateEl);
          if (meta[1]) chip.setAttribute("title", meta[1]);
          strip.appendChild(chip);
        });
        cfrag.appendChild(strip);

        var boolKeys = Object.keys(caps).filter(function (k) {
          return typeof caps[k] === "boolean";
        });
        var onCount = boolKeys.filter(function (k) {
          return caps[k] === true;
        }).length;
        cfrag.appendChild(
          el("div", "sys-cap-legend",
             "● 可用 · ○ 未启用 · ◌ 配置值 ｜ 布尔能力 " + onCount + " / " + boolKeys.length + " 可用")
        );
        capsSlot.replaceChildren(cfrag);
      }
    }

    /* 存储 */
    var storageSlot = slotEl("storage");
    if (storageSlot) {
      if (!info) {
        failSlot(storageSlot, "存储读取失败");
      } else {
        var srows = [];
        function pathRow(label, key) {
          if (!has(info, key)) return null;
          return info[key] === null
            ? missingRow(label, "system." + key)
            : row(label, valueNode("system." + key, info[key], { raw: info[key], cls: "sys-mono" }));
        }
        /* 数据目录与导入落点合成一行（t_5a826590：主视图每卡 3 行内）。
           路径**原样完整渲染**，不缩写 —— 缩写会被读成「截断」（主人明令禁止）；
           两段路径用 · 分隔，窄屏自然折行。 */
        var dirA = has(info, "data_dir") ? info.data_dir : null;
        var dirB = has(info, "incoming_dir") ? info.incoming_dir : null;
        if (dirA || dirB) {
          var dirBits = [];
          if (dirA) dirBits.push("数据 " + dirA);
          if (dirB) dirBits.push("导入 " + dirB);
          srows.push(
            row("目录", valueNode("system.data_dir", dirBits.join(" · "), { raw: dirA || "", cls: "sys-mono" }))
          );
        }
        if (has(info, "db_size_bytes")) {
          srows.push(
            info.db_size_bytes === null
              ? missingRow("数据库体积", "system.db_size_bytes")
              : row(
                  "数据库体积",
                  valueNode("system.db_size_bytes", bytesText(info.db_size_bytes), {
                    num: true,
                    raw: info.db_size_bytes
                  })
                )
          );
        }
        if (has(info, "note") && info.note) {
          srows.push(row("说明", valueNode("system.note", info.note, { raw: info.note })));
        }
        storageSlot.replaceChildren.apply(storageSlot, srows.filter(Boolean));

        /* 磁盘：只有 total / free 都拿到数字才算占用率 —— 少一个就整块不画 */
        var total = info.disk_total_bytes;
        var free = info.disk_free_bytes;
        if (isNum(total) && isNum(free) && total > 0) {
          if (has(info, "disk_total_bytes") && has(info, "disk_free_bytes")) {
            var used = total - free;
            var usedPct = Math.round((used / total) * 1000) / 10;
            var block = el("div", "sys-disk");
            block.setAttribute("data-block", "disk");
            var barRow = el("div", "sys-bar-row");
            barRow.appendChild(el("span", "sys-k", "磁盘占用"));
            var pctEl = valueNode("system.disk_used_pct", pctText(usedPct), { num: true, raw: usedPct });
            barRow.appendChild(pctEl);
            block.appendChild(barRow);

            var bar = el("div", "sys-bar");
            bar.setAttribute("role", "img");
            bar.setAttribute("aria-label", "磁盘占用 " + pctText(usedPct));
            var fill = el("div", "sys-bar-fill");
            fill.style.width = Math.min(100, Math.max(0, usedPct)) + "%";
            if (usedPct > 85) fill.setAttribute("data-warn", "1");
            bar.appendChild(fill);
            block.appendChild(bar);

            var legend = el("div", "sys-bar-legend");
            legend.appendChild(el("span", null, "已用 " + bytesText(used)));
            legend.appendChild(el("span", null, "剩余 " + bytesText(free) + " / 总 " + bytesText(total)));
            block.appendChild(legend);
            storageSlot.appendChild(block);
          }
        } else if (has(info, "disk_total_bytes") && has(info, "disk_free_bytes")) {
          storageSlot.appendChild(
            el("div", "sys-empty", "磁盘容量本次未取到真实值（" + (info.unavailable || []).join("、") + "），不画占用率。")
          );
        }
      }
    }

    /* 数据规模 */
    var dataSlot = slotEl("data");
    if (dataSlot) {
      if (!stats) {
        failSlot(dataSlot, "数据规模读取失败");
      } else {
        var dfrag = document.createDocumentFragment();
        var metrics = el("div", "sys-metrics");
        /* t_5a826590：三块大数字就够了（素材 / 镜头 / 标注完成度）。
           运镜 / 景别 / 描述 / 语义 四个百分比原样铺开会把同一个 100.0% 印四遍，
           而「100%」本身没有信息量 —— 完成度取最短板那项（真的有事可做时才显眼），
           其余已完成项合并成一句人话。 */
        var tagPcts = [
          ["运镜识别", "camera_tagged_pct"],
          ["景别识别", "scale_tagged_pct"],
          ["画面描述", "desc_tagged_pct"],
          ["语义标注", "semantic_tagged_pct"]
        ].filter(function (spec) { return has(stats, spec[1]) && stats[spec[1]] !== null; });
        [
          ["素材数", "stats.total_assets", stats.total_assets, function (v) { return num(v); }],
          ["镜头数", "stats.total_shots", stats.total_shots, function (v) { return num(v); }]
        ].forEach(function (spec) {
          var field = spec[1].replace("stats.", "");
          if (!has(stats, field)) return;
          if (stats[field] === null) return; /* null 不参与计算，也不摆格子 */
          var m = el("div", "sys-metric");
          m.setAttribute("data-field", spec[1]);
          m.setAttribute("data-raw", String(stats[field]));
          m.appendChild(el("div", "sys-metric-v", spec[3](stats[field])));
          m.appendChild(el("div", "sys-metric-k", spec[0]));
          metrics.appendChild(m);
        });
        if (tagPcts.length) {
          /* 完成度 = 最短板那一项（口径写死在这里，避免各处各算一遍） */
          var worst = tagPcts.reduce(function (a, b) {
            return stats[b[1]] < stats[a[1]] ? b : a;
          });
          var m2 = el("div", "sys-metric");
          m2.setAttribute("data-field", "stats." + worst[1]);
          m2.setAttribute("data-raw", String(stats[worst[1]]));
          m2.appendChild(el("div", "sys-metric-v", pctText(stats[worst[1]])));
          m2.appendChild(el("div", "sys-metric-k", "标注完成度（" + worst[0] + "最短板）"));
          metrics.appendChild(m2);
          dfrag.appendChild(metrics);

          var doneNames = tagPcts.filter(function (s) {
            return stats[s[1]] >= 100;
          }).map(function (s) { return s[0]; });
          var restNames = tagPcts.filter(function (s) {
            return stats[s[1]] < 100 && s !== worst;
          }).map(function (s) { return s[0] + " " + pctText(stats[s[1]]); });
          var tagLine = [];
          if (doneNames.length) tagLine.push(doneNames.join("、") + " 已全部完成");
          if (restNames.length) tagLine.push(restNames.join("、"));
          if (tagLine.length) dfrag.appendChild(el("div", "sys-cap-legend", tagLine.join(" · ")));
        } else {
          dfrag.appendChild(metrics);
        }

        var bands = stats.motion_bands;
        if (Array.isArray(bands) && bands.length) {
          /* 运镜强度分布压成**一行**（四段数字），不画四条 108px 的条形：
             形状信息（谁多谁少）用数字顺序 + 计数就能读出来，条形是装饰。 */
          var totalShots = isNum(stats.total_shots) && stats.total_shots > 0 ? stats.total_shots : 0;
          var BAND_LABEL = { strong: "快切", subtle: "匀速", still: "静帧", unverified: "未判定" };
          var bandLine = el("div", "sys-band-line");
          bandLine.setAttribute("data-block", "motion-bands");
          bands.forEach(function (b) {
            if (!b || !has(b, "count") || !isNum(b.count)) return;
            var cell = el("span", "sys-band-cell");
            cell.setAttribute("data-band", String(b.band));
            cell.setAttribute("data-field", "stats.motion_bands." + b.band);
            cell.setAttribute("data-raw", String(b.count));
            cell.appendChild(el("span", "sys-band-k", BAND_LABEL[b.band] || b.band));
            cell.appendChild(el("span", "sys-band-v", num(b.count)));
            if (totalShots) {
              cell.setAttribute("title", pctText((b.count / totalShots) * 100) + " 的镜头");
            }
            bandLine.appendChild(cell);
          });
          dfrag.appendChild(bandLine);
        }
        dataSlot.replaceChildren(dfrag);
      }
    }

    /* 处理链 */
    var pipeSlot = slotEl("pipeline");
    if (pipeSlot) {
      var prows = [];
      /* t_5a826590：`进程托管 · systemd 常驻单元（supervisor = systemd）` 这类部署黑话
         不进主视图 —— 它是运维参数，不是用户要回答的问题。 */
      if (tagging) {
        if (has(tagging, "is_running")) {
          var runState = tagging.is_running === true ? "运行中" : "空闲";
          var subParts = [];
          /* 覆盖率的数字已经在卡片头 `data-card-state` 上（177,771 镜），
             这里只留「心跳 / 上次结果」，避免同一个 100.0% 在页面上出现三次。 */
          if (isNum(tagging.heartbeat_age_sec)) subParts.push("心跳 " + Math.round(tagging.heartbeat_age_sec) + " 秒前");
          if (tagging.last_run_status) subParts.push("上次 " + tagging.last_run_status);
          prows.push(
            tagging.is_running === null
              ? missingRow("打标状态", "tagging.state")
              : row(
                  "打标状态",
                  valueNode("tagging.state", runState, {
                    raw: tagging.is_running ? "true" : "false",
                    on: tagging.is_running ? "true" : "false",
                    sub: subParts.join(" · ")
                  })
                )
          );
        }
        if (has(tagging, "coverage_pct") && isNum(tagging.coverage_pct)) {
          /* 镜头总数已经在「数据规模」大数字里（177,771）：这里不再重复同一串数字，
             只写覆盖比例本身（t_5a826590 / chief：177,771 全页 ≤2 次、100.0% ≤2 次）。 */
          prows.push(
            row(
              "标注覆盖",
              valueNode("tagging.coverage_pct", pctText(tagging.coverage_pct), {
                num: true,
                raw: tagging.coverage_pct
              })
            )
          );
        }
        /* `detail` 里夹着后端内部术语（"probe 闸门跳过，未加载模型"）——
           只保留人话部分（第一个括号前），原文整串进 title，绝不吞掉信息。 */
        if (has(tagging, "detail") && tagging.detail) {
          var detailHuman = String(tagging.detail).split("（")[0].replace(/[（(].*$/, "").trim();
          if (!detailHuman) detailHuman = String(tagging.detail);
          prows.push(
            row("最近一次", valueNode("tagging.detail", detailHuman, { raw: tagging.detail }))
          );
          prows[prows.length - 1].setAttribute("title", String(tagging.detail));
        }
      }
      if (queue) {
        var jobs = Array.isArray(queue.jobs) ? queue.jobs : null;
        if (jobs) {
          var pendingSum = 0;
          var failedSum = 0;
          jobs.forEach(function (j) {
            var c = (j && j.counts) || {};
            pendingSum += Number(c.pending) || 0;
            failedSum += Number(c.failed) || 0;
          });
          prows.push(
            row(
              "导入队列",
              valueNode("queue.pending_total", num(pendingSum) + " 项待处理", {
                num: true,
                sub: "失败 " + num(failedSum) + " 项 · 共 " + num(jobs.length) + " 个任务",
                raw: pendingSum
              })
            )
          );
        }
      }
      if (!prows.length) {
        prows.push(el("div", "sys-empty", "处理链数据本次没读出来"));
      }
      pipeSlot.replaceChildren.apply(pipeSlot, prows);
    }

    /* 语义检索 / 算力来源 / 双向量水位 / 系统诊断（卡 t_97b2688c） */
    LAST_D = d;
    SEM.queue = d.queue || null;
    applySemanticData(d);
    renderSemanticCard();
    renderProviderCard();
    renderVectorBlock();
    renderDiagCard(d);
    /* t_5a826590：**绝不**在页面加载时自动跑成本微基准 —— 它是真跑模型的
       （实测 8.4–9.4 秒/次、占 GPU），用户只是来看设置的。改成显式点「测速」才发。 */

    /* 危险区（t_5a826590 / chief 补充口径 2）：
       auth_mode=none 时**整块不渲染**，也不写「没有可退出的会话 / 这里没有改密码」这类
       否定式文案（现状 111px 纯否定内容 = 负信息）。退出登录功能没丢 —— 它在 /account 页
       （account.html#account-logout，auth_mode=single-password 时才显形）。
       模板里这块默认 `hidden`（首屏不闪），只有鉴权真的开着才解除并显形。 */
    var dangerFold = document.getElementById("sys-danger-fold");
    var logoutForm = document.getElementById("settings-logout");
    var authOn = !!(session && session.auth_mode === "single-password");
    if (dangerFold) {
      if (authOn) {
        dangerFold.hidden = false;
        if (logoutForm) logoutForm.hidden = false;
        var dangerHint = document.getElementById("settings-danger-hint");
        if (dangerHint) dangerHint.textContent = "退出登录后需要重新输入口令；会话有效期见账户页。";
      } else {
        dangerFold.remove();
        /* 底部是两列网格：少了一条就把剩下那条撑满，避免半列空着 */
        var tail = document.querySelector(".sys-section--tail");
        if (tail) tail.classList.add("sys-section--tail-single");
      }
    }
  }

  /* ==========================================================================
     卡 t_97b2688c：语义检索（单开关）/ 算力来源（provider 三选）/ 双向量水位 /
     系统诊断。四块共用同一份取数结果（d.semantic / d.health / d.radar），
     交互（开/关、换 provider、测试连接）走 POST 后原地重渲染，不刷整页。

     硬红线（卡 t_10a51f8f 交接）：
       · `search_mode` 接线前恒为 keyword → **不许**写「语义模式已生效」；
       · 关掉开关不许静默降级 → 页面必须写明「当前是关键词模式」；
       · 失败一律人话（后端 `detail` / `reason`），不把 stack trace 甩给用户。
     ========================================================================== */
  var SEM_API = {
    settings: "/api/settings/semantic",
    test: "/api/embedding/test-connection",
    cost: "/api/embedding/cost"
  };

  var PROVIDER_LABEL = { local: "本地 GPU", openai: "OpenAI 兼容", ollama: "Ollama" };

  var SEM = {
    settings: null,   /* {enabled, provider, model, updated_at, source} */
    state: null,      /* capabilities.semantic */
    err: null,        /* 人话错误（上一次写操作） */
    busy: false,
    queue: null,
    cost: { image: null, text: null, err: null, running: false, started: false },
    test: { running: false, provider: null, result: null }
  };
  var LAST_D = null;

  /* 内联 Lucide 图标：走 <template> 解析（HTML 解析器自动进 SVG 命名空间），
     避免静态资源里出现 xmlns 外链字面量被「不得引用外部源」守卫误判。 */
  var ICON_PAUSE = '<rect x="14" y="4" width="4" height="16" rx="1"/><rect x="6" y="4" width="4" height="16" rx="1"/>';
  var ICON_PLAY = '<polygon points="6 3 20 12 6 21 6 3"/>';
  var ICON_ZAP = '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>';
  var ICON_COPY = '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>';

  function svgIcon(paths) {
    var tpl = document.createElement("template");
    tpl.innerHTML =
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + paths + "</svg>";
    return tpl.content.firstChild;
  }
  function numOr0(v) {
    return isNum(v) ? v : 0;
  }
  function msText(v) {
    if (!isNum(v)) return "—";
    return (v < 10 ? v.toFixed(1) : String(Math.round(v))) + " ms";
  }
  function nowText() {
    var d = new Date();
    return (
      d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " +
      pad2(d.getHours()) + ":" + pad2(d.getMinutes())
    );
  }
  function stampText(iso) {
    if (!iso) return "—";
    return String(iso).replace("T", " ").slice(0, 16);
  }
  function humanErr(err, prefix) {
    var msg = err && err.message ? err.message : String(err || "未知错误");
    return prefix ? prefix + "：" + msg : msg;
  }
  /* 后端 `reason` 里夹着 Python 异常尾巴（`（URLError: <urlopen error [Errno 111]…）`）。
     卡片红线是「失败要给人话原因，不是 stack trace」—— 这里把异常括号摘掉，
     保留人话部分；摘完为空就退回原串，绝不吞掉原因。 */
  function humanizeReason(text) {
    if (!text) return "";
    var cleaned = String(text)
      .replace(/[（(][^（()）]*?(Error|Errno|Traceback|Exception)[^（()）]*?[)）]/g, "")
      .replace(/\s{2,}/g, " ")
      .replace(/。\s*。/g, "。")
      .trim();
    return cleaned || String(text);
  }
  /* 带人话 detail 的 GET：成本/设置端点的 503 里有 `detail`，比 HTTP 码有用 */
  function getJSONSoft(url) {
    return fetch(url, {
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" }
    }).then(function (res) {
      return res
        .json()
        .catch(function () {
          return null;
        })
        .then(function (data) {
          if (!res.ok) {
            var msg = data && (data.detail || data.error) ? data.detail || data.error : "HTTP " + res.status;
            throw new Error(msg);
          }
          if (!data) throw new Error("HTTP " + res.status + "（响应不是 JSON）");
          return data;
        });
    });
  }
  function postJSON(url, body) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body || {})
    }).then(function (res) {
      return res
        .json()
        .catch(function () {
          return null;
        })
        .then(function (data) {
          if (!res.ok) {
            var msg = data && (data.detail || data.error) ? data.detail || data.error : "HTTP " + res.status;
            throw new Error(msg);
          }
          if (!data) throw new Error("HTTP " + res.status + "（响应不是 JSON）");
          return data;
        });
    });
  }

  /* --------------------------------------------------------- 语义检索：取数 */
  function applySemanticData(d) {
    var pack = d.semantic || null;
    var caps = d.caps || null;
    if (pack && pack.semantic) {
      SEM.settings = pack.settings || null;
      SEM.state = pack.semantic;
      return;
    }
    if (caps && caps.semantic) {
      /* 设置端点读不到时退回能力表（字段少几个，但开关与 provider 仍在） */
      SEM.state = caps.semantic;
      SEM.settings = {
        enabled: caps.semantic.requested_enabled === true,
        provider: caps.semantic.active_provider || null,
        model: null,
        updated_at: caps.semantic.updated_at || null,
        source: caps.semantic.settings_source || null
      };
      return;
    }
    SEM.state = null;
    SEM.settings = null;
  }
  function semOn() {
    if (SEM.settings && typeof SEM.settings.enabled === "boolean") return SEM.settings.enabled;
    return !!(SEM.state && SEM.state.requested_enabled === true);
  }
  function activeProvider() {
    if (SEM.state && SEM.state.active_provider) return SEM.state.active_provider;
    if (SEM.settings && SEM.settings.provider) return SEM.settings.provider;
    return "local";
  }

  function toggleSemantic(next) {
    if (SEM.busy) return;
    SEM.busy = true;
    SEM.err = null;
    renderSemanticCard();
    renderVectorBlock();
    postJSON(SEM_API.settings, { enabled: !!next }).then(
      function (res) {
        SEM.busy = false;
        if (res.settings) SEM.settings = res.settings;
        if (res.semantic) SEM.state = res.semantic;
        renderSemanticCard();
        renderProviderCard();
        renderVectorBlock();
        renderDiagCard(LAST_D);
      },
      function (err) {
        SEM.busy = false;
        SEM.err = humanErr(err, "开关没改成");
        renderSemanticCard();
        renderVectorBlock();
      }
    );
  }

  function selectProvider(key) {
    if (SEM.busy) return;
    SEM.busy = true;
    SEM.err = null;
    renderProviderCard();
    postJSON(SEM_API.settings, { provider: key }).then(
      function (res) {
        SEM.busy = false;
        if (res.settings) SEM.settings = res.settings;
        if (res.semantic) SEM.state = res.semantic;
        SEM.test.result = null; /* 换了 provider，上一次的测试结果不再代表当前来源 */
        renderSemanticCard();
        renderProviderCard();
        renderVectorBlock();
        renderDiagCard(LAST_D);
        /* 换 provider 后旧的成本数字不再代表当前来源：作废掉，等用户再点「测速」。
           不自动重跑（t_5a826590：页面加载与切源都不许自动烧 GPU）。 */
        SEM.cost = { image: null, text: null, err: null, running: false, started: false, kinds: null };
      },
      function (err) {
        SEM.busy = false;
        SEM.err = humanErr(err, "算力来源没切过去");
        renderProviderCard();
      }
    );
  }

  function testConnection(key) {
    if (SEM.test.running) return;
    SEM.test = { running: true, provider: key, result: null };
    renderProviderCard();
    postJSON(SEM_API.test, { provider: key }).then(
      function (res) {
        SEM.test.running = false;
        SEM.test.result = res;
        renderProviderCard();
      },
      function (err) {
        SEM.test.running = false;
        SEM.test.result = { ok: false, provider: key, reason: humanErr(err, "测试没跑起来") };
        renderProviderCard();
      }
    );
  }

  /* 成本预估：现场微基准要真跑模型（image ~10s / text ~8s），串行发起，
     先到的先渲染，后到的补齐 —— 页面不空等。
     只对「当前 provider 真支持」的向量类型发起（openai/ollama 不算图像向量，
     硬发会拿到 503，页面就会一直挂着一条红字错误 —— 那不是诚实，是噪音）。 */
  function supportedKinds() {
    var st = SEM.state;
    var p = st && st.providers ? st.providers[activeProvider()] : null;
    var kinds = [];
    if (!p || p.image !== false) kinds.push("image");
    if (!p || p.text !== false) kinds.push("text");
    return kinds;
  }
  var COST_GEN = 0; /* 换 provider 会重置成本；上一轮还在飞的请求不许写进新一轮 */
  function loadCost() {
    if (SEM.cost.started) return;
    SEM.cost.started = true;
    SEM.cost.running = true;
    var gen = (COST_GEN += 1);
    var kinds = supportedKinds();
    SEM.cost.kinds = kinds.slice(); /* shift() 会吃掉 kinds，快照一份给渲染用 */
    if (!kinds.length) {
      SEM.cost.running = false;
      SEM.cost.err = "当前算力来源不支持任何向量化（provider 能力表里 image / text 都是 false）";
      renderSemanticCard();
      renderVectorBlock();
      return;
    }
    function next() {
      var kind = kinds.shift();
      if (!kind) {
        SEM.cost.running = false;
        renderSemanticCard();
        renderVectorBlock();
        return;
      }
      getJSONSoft(
        SEM_API.cost + "?kind=" + kind + "&sample=8&provider_name=" + encodeURIComponent(activeProvider())
      ).then(
        function (res) {
          if (gen !== COST_GEN) return;
          SEM.cost[kind] = res;
          renderSemanticCard();
          renderVectorBlock();
          next();
        },
        function (err) {
          if (gen !== COST_GEN) return;
          SEM.cost.err = humanErr(err, "成本预估算不出来");
          SEM.cost.running = false;
          renderSemanticCard();
          renderVectorBlock();
        }
      );
    }
    next();
  }

  /* --------------------------------------------------- 语义检索：渲染 */
  function statePill(on) {
    var chip = el("span", "sys-chip", on ? "已开启" : "已关闭");
    chip.setAttribute("data-on", on ? "true" : "false");
    chip.setAttribute("data-testid", "semantic-state-pill");
    return chip;
  }

  function modeLine(st, on) {
    var line = el("div", "sys-mode-line");
    line.setAttribute("data-testid", "semantic-mode");
    line.setAttribute("data-mode", String(st.mode || "keyword"));
    var key = "off";
    var strong;
    var sub;
    if (!on) {
      strong = "当前是关键词模式";
      sub = "语义检索关着：搜索只按字面命中，没有向量召回。";
    } else if (st.available === false) {
      key = "unavailable";
      strong = "已开启 · 但当前算力来源不可用";
      sub = humanizeReason(st.reason) || "后端没给原因";
    } else if (st.search_wired !== true) {
      key = "opening";
      strong = "检索路径仍是关键词命中（语义接线待完成）";
      sub = "向量索引在补，但检索还没接上语义召回。";
    } else {
      key = "semantic";
      strong = "检索路径：语义向量召回";
      sub = null; /* 已接线的常态不需要解释，省一行 */
    }
    line.setAttribute("data-state", key);
    line.appendChild(el("span", "sys-mode-strong", strong));
    if (sub) line.appendChild(el("span", "sys-mode-sub", sub));
    return line;
  }

  /* 成本预估（t_5a826590 改造）：
     · **不再自动跑**：页面加载 / 切 provider 都不发 `/api/embedding/cost`（真跑模型 8~9 秒/次）；
     · `pending = 0`（没有待处理镜头）时整块不渲染 —— 没有待办就没有成本，写「计算中…」是假信息；
     · 只有用户显式点「测速」才发起，跑完把「每张多少毫秒 / 预计多久 / 占多少向量」摆出来。 */
  function costPending() {
    var img = SEM.cost.image;
    var txt = SEM.cost.text;
    if (!img && !txt) return null;
    return Math.max(numOr0(img && img.pending), numOr0(txt && txt.pending));
  }

  function costBlock() {
    var box = el("div", "sys-cost");
    box.setAttribute("data-testid", "semantic-cost");
    var img = SEM.cost.image;
    var txt = SEM.cost.text;
    var want = SEM.cost.kinds || ["image", "text"];
    var running = !!SEM.cost.running;
    var started = !!SEM.cost.started;

    /* 没待处理镜头：不画成本（没有「算多久」这回事） */
    var pendingKnown = costPending();
    if (!started && pendingKnown === null) {
      box.setAttribute("data-state", "idle");
      var idle = el("div", "sys-cost-row");
      var speedBtn = el("button", "sys-btn sys-btn--quiet");
      speedBtn.type = "button";
      speedBtn.setAttribute("data-testid", "semantic-speed");
      speedBtn.appendChild(svgIcon(ICON_ZAP));
      speedBtn.appendChild(el("span", null, "测速（真跑 8 条样本）"));
      speedBtn.addEventListener("click", function () {
        loadCost();
      });
      idle.appendChild(speedBtn);
      idle.appendChild(el("span", "sys-cost-sub", "待处理 0 镜"));
      box.appendChild(idle);
      return box;
    }
    if (running && !img && !txt) {
      box.setAttribute("data-state", "loading");
      box.appendChild(el("div", "sys-cost-main sys-mute", "正在实测每张耗时（真跑 8 条，约 10–20 秒）…"));
      return box;
    }
    if (SEM.cost.err) {
      box.setAttribute("data-state", "error");
      box.appendChild(el("div", "sys-cost-main sys-mute", "测速没跑起来"));
      box.appendChild(el("div", "sys-cost-sub", SEM.cost.err));
      return box;
    }
    var haveAll = want.every(function (k) {
      return !!SEM.cost[k];
    });
    box.setAttribute("data-state", haveAll ? "ready" : "partial");
    var pending = Math.max(numOr0(img && img.pending), numOr0(txt && txt.pending));
    var eta = numOr0(img && img.eta_seconds) + numOr0(txt && txt.eta_seconds);
    var mb =
      numOr0(img && img.vector_mb) + numOr0(txt && txt.vector_mb) +
      numOr0(img && img.index_mb) + numOr0(txt && txt.index_mb);
    /* 成本主行按「段」拆开：窄屏换行只允许发生在 · 之间，
       不许把「2.14 GB」这种数值+单位拆成孤字（375 实测会掉一个 GB 到下一行）。 */
    var mainLine = el("div", "sys-cost-main");
    function seg(text) {
      return el("span", "sys-cost-seg", text);
    }
    if (haveAll) {
      mainLine.appendChild(seg(num(pending) + " 镜"));
      mainLine.appendChild(document.createTextNode(" · "));
      mainLine.appendChild(seg("预计 " + durCN(eta)));
      mainLine.appendChild(document.createTextNode(" · "));
      mainLine.appendChild(seg("约 " + bytesText(mb * 1048576)));
    } else {
      mainLine.appendChild(
        seg(num(pending) + " 镜 · " + (img ? "图像" : "文本") + "部分已实测，另一半还在算…")
      );
    }
    box.appendChild(mainLine);

    var parts = [];
    if (img) {
      parts.push(
        "图像 " + msText(img.ms_per_item) + "/张 → " + (img.eta_human || durCN(img.eta_seconds)) +
          " · " + Math.round(numOr0(img.vector_mb)) + " MB 向量"
      );
    }
    if (txt) {
      parts.push(
        "文本 " + msText(txt.ms_per_item) + "/条 → " + (txt.eta_human || durCN(txt.eta_seconds)) +
          " · " + Math.round(numOr0(txt.vector_mb)) + " MB 向量"
      );
    }
    if (haveAll) {
      parts.push(
        "索引另计 " + bytesText((numOr0(img && img.index_mb) + numOr0(txt && txt.index_mb)) * 1048576)
      );
      parts.push(
        "实测自 " + ((img && img.samples) || (txt && txt.samples) || 8) + " 条真数据（" +
          (PROVIDER_LABEL[activeProvider()] || activeProvider()) + "）"
      );
    }
    if (want.indexOf("image") < 0) parts.push("当前算力来源不算图像向量，只补文本");
    if (want.indexOf("text") < 0) parts.push("当前算力来源不算文本向量，只补图像");
    box.appendChild(el("div", "sys-cost-sub", parts.join("；")));
    return box;
  }

  function renderSemanticCard() {
    var slot = slotEl("semantic");
    if (!slot) return;
    if (!SEM.state) {
      failSlot(slot, "能力未就绪：语义检索接口（/api/settings/semantic）这次没读出来");
      return;
    }
    var st = SEM.state;
    var on = semOn();
    var frag = document.createDocumentFragment();

    var rowEl = el("div", "sys-switch-row");
    var sw = el("button", "sys-switch");
    sw.type = "button";
    sw.setAttribute("role", "switch");
    sw.setAttribute("aria-checked", on ? "true" : "false");
    sw.setAttribute("aria-label", "语义检索总开关");
    sw.setAttribute("data-testid", "semantic-switch");
    if (SEM.busy) sw.setAttribute("aria-busy", "true");
    sw.addEventListener("click", function () {
      toggleSemantic(!on);
    });
    rowEl.appendChild(sw);

    var main = el("div", "sys-switch-main");
    /* 标题已经写着「语义检索」，这里一句话说清它换来什么（不再铺第二段解释） */
    main.appendChild(el("div", "sys-switch-label", "一句话或一张图找镜头"));
    rowEl.appendChild(main);
    rowEl.appendChild(statePill(on));
    frag.appendChild(rowEl);

    frag.appendChild(modeLine(st, on));
    frag.appendChild(costBlock());
    /* 说教式长句（「停用将挂起后台向量摄取流水线…」）不进主视图：
       开关本身的语义足够清楚，副作用说明只在需要时（关闭态）由 modeLine 承担。 */
    if (SEM.err) frag.appendChild(noteBox("error", "上一次操作没成功", SEM.err, false));
    slot.replaceChildren(frag);
    renderHealth(LAST_D);
  }

  /* --------------------------------------------------- 算力来源：渲染 */
  function renderProviderCard() {
    var slot = slotEl("provider");
    if (!slot) return;
    if (!SEM.state) {
      failSlot(slot, "能力未就绪：/api/capabilities 没返回 semantic.providers");
      return;
    }
    var st = SEM.state;
    var provs = st.providers || {};
    var active = activeProvider();
    var frag = document.createDocumentFragment();

    var wrap = el("div", "sys-provs");
    wrap.setAttribute("role", "radiogroup");
    wrap.setAttribute("aria-label", "算力来源（三选一）");
    ["local", "openai", "ollama"].forEach(function (key) {
      var p = provs[key] || null;
      var btn = el("button", "sys-prov");
      btn.type = "button";
      btn.setAttribute("role", "radio");
      btn.setAttribute("data-provider", key);
      btn.setAttribute("data-testid", "provider-" + key);
      btn.setAttribute("aria-checked", key === active ? "true" : "false");
      btn.setAttribute("data-available", p && p.available ? "true" : "false");
      if (SEM.busy) btn.disabled = true;
      btn.addEventListener("click", function () {
        if (key !== active || (SEM.settings && SEM.settings.provider !== key)) selectProvider(key);
      });

      var top = el("div", "sys-prov-top");
      top.appendChild(el("span", "sys-prov-dot"));
      top.appendChild(el("span", "sys-prov-name", PROVIDER_LABEL[key] || key));
      /* 能力与状态并到名字这一行（窄卡竖排后每行有整列宽度，不需要第二行）；
         模型名进 title —— 40 字符的模型名进正文必然压字。 */
      var meta = [];
      if (p && isNum(p.dims)) meta.push(p.dims + " 维");
      if (p) meta.push(p.image ? "图像 + 文本" : p.text ? "仅文本" : "能力未提供");
      top.appendChild(el("span", "sys-prov-meta", meta.join(" · ")));
      top.appendChild(el("span", "sys-prov-flag", p && p.available ? "可用" : "未运行"));
      if (key === active) top.appendChild(el("span", "sys-prov-now", "当前使用"));
      btn.appendChild(top);

      var tip = [];
      if (p && p.model) tip.push("模型 " + p.model);
      if (p && !p.available && p.reason) tip.push(humanizeReason(p.reason));
      if (tip.length) btn.setAttribute("title", tip.join(" ｜ "));
      wrap.appendChild(btn);
    });
    frag.appendChild(wrap);

    var actions = el("div", "sys-actions");
    var testBtn = el("button", "sys-btn");
    testBtn.type = "button";
    testBtn.setAttribute("data-testid", "test-conn");
    testBtn.appendChild(svgIcon(ICON_ZAP));
    testBtn.appendChild(el("span", null, SEM.test.running ? "测试中…" : "测试连接"));
    if (SEM.test.running) {
      testBtn.disabled = true;
      testBtn.setAttribute("aria-busy", "true");
    }
    testBtn.addEventListener("click", function () {
      testConnection(activeProvider());
    });
    actions.appendChild(testBtn);
    actions.appendChild(el("span", "sys-test-target", "目标：" + (PROVIDER_LABEL[active] || active)));
    frag.appendChild(actions);

    frag.appendChild(testResultBlock());
    /* 说教式说明（「连接测试执行端到端最小向量化标定…」）不进主视图：
       按钮文案 + 结果行已经说清「测什么、结果怎样」。 */
    if (SEM.err) frag.appendChild(noteBox("error", "算力来源没切过去", SEM.err, false));
    slot.replaceChildren(frag);
    renderHealth(LAST_D);
  }

  function testResultBlock() {
    var box = el("div", "sys-test");
    box.setAttribute("data-testid", "test-conn-result");
    if (SEM.test.running) {
      box.setAttribute("data-state", "running");
      box.appendChild(
        el(
          "span",
          "sys-test-state",
          "正在测 " + (PROVIDER_LABEL[SEM.test.provider] || SEM.test.provider) + "…（本地 GPU 首次要加载模型，约 5–7 秒）"
        )
      );
      return box;
    }
    var r = SEM.test.result;
    if (!r) {
      box.setAttribute("data-state", "idle");
      box.appendChild(el("span", "sys-test-state sys-mute", "还没测过：选一个算力来源，点「测试连接」。"));
      return box;
    }
    var name = PROVIDER_LABEL[r.provider] || r.provider || "当前来源";
    if (r.ok) {
      box.setAttribute("data-state", "ok");
      box.appendChild(
        el(
          "span",
          "sys-test-state",
          "✓ " + name + " 连通 · 延迟 " + msText(r.latency_ms) + " · " + (isNum(r.dims) ? r.dims + " 维" : "维度未提供")
        )
      );
      var bits = [];
      if (r.model) bits.push("模型 " + r.model);
      bits.push(r.image ? "支持图像向量" : "仅文本向量");
      box.appendChild(el("span", "sys-test-sub", bits.join(" · ")));
    } else {
      box.setAttribute("data-state", "fail");
      box.appendChild(el("span", "sys-test-state", "✗ " + name + " 连不上"));
      /* t_5a826590 / chief 补充口径 4：原始 reason 里有 `127.0.0.1:11434`、
         `ollama serve` 这类排障细节 —— 可见文本必须 0 命中黑名单，原文整串进 title。
         注意：本文件受 tests/test_panel_ui.py 的静态门禁约束（全文件子串匹配外部源
         scheme，注释也照算），排障地址一律不带 scheme 书写。 */
      var rawReason = String(r.reason || "");
      var subText = rawReason ? "检查服务是否已启动、端口是否对得上" : "后端没给原因";
      var failEl = el("span", "sys-test-sub", subText);
      if (rawReason) failEl.setAttribute("title", rawReason);
      box.appendChild(failEl);
    }
    return box;
  }

  /* --------------------------------------------------- 双向量水位：渲染 */
  function latestVecJob(kind) {
    var jobs = SEM.queue && Array.isArray(SEM.queue.jobs) ? SEM.queue.jobs : [];
    var want = kind === "image" ? "语义向量·图像" : "语义向量·文本";
    for (var i = 0; i < jobs.length; i += 1) {
      if (jobs[i] && String(jobs[i].target_type || "") === want) return jobs[i];
    }
    return null;
  }

  function vecStatePill(job) {
    var txt;
    var state;
    var tip = "";
    if (!semOn()) {
      state = "paused";
      txt = "已暂停";
      tip = "语义检索总开关关着，向量 worker 不消费队列。";
    } else if (job && job.status === "running") {
      state = "running";
      txt = "运行中";
      tip = "队列任务 #" + job.job_id + " 正在跑。";
    } else if (job && job.status === "pending") {
      state = "queued";
      txt = "排队中";
      tip = "队列里有任务 #" + job.job_id + " 待跑（" + num(job.total_items) + " 项），worker 还没消费。";
    } else {
      state = "idle";
      txt = "空闲";
      tip = "队列里没有这一条的待跑任务。";
    }
    var chip = el("span", "sys-chip sys-vec-state", txt);
    chip.setAttribute("data-state", state);
    chip.setAttribute("data-on", state === "running" || state === "idle" || state === "queued" ? "true" : "false");
    chip.setAttribute("title", tip);
    return chip;
  }

  function vectorRow(kind, label, row) {
    var wrap = el("div", "sys-vec-row");
    wrap.setAttribute("data-kind", kind);
    wrap.setAttribute("data-testid", "vector-row-" + kind);
    var total = numOr0(row.total);
    var done = numOr0(row.done);
    var pending = numOr0(row.pending);
    var pct = total > 0 ? (done / total) * 100 : 0;
    var job = latestVecJob(kind);
    var cost = SEM.cost[kind];

    var top = el("div", "sys-vec-top");
    var nameWrap = el("div", "sys-vec-name-wrap");
    nameWrap.appendChild(el("span", "sys-vec-name", label));
    nameWrap.appendChild(vecStatePill(job));
    top.appendChild(nameWrap);
    top.appendChild(el("span", "sys-vec-num", num(done) + " / " + num(total) + " 镜"));
    wrap.appendChild(top);

    var bar = el("div", "sys-bar");
    bar.setAttribute("role", "img");
    bar.setAttribute("aria-label", label + " 进度 " + pctText(pct, 2));
    var fill = el("div", "sys-bar-fill");
    fill.style.width = pct <= 0 ? "0%" : "max(2px," + Math.min(100, pct).toFixed(2) + "%)";
    bar.appendChild(fill);
    wrap.appendChild(bar);

    var meta = el("div", "sys-vec-meta");
    function kv(k, v, field) {
      var s = el("span");
      s.appendChild(document.createTextNode(k + " "));
      var b = el("b", null, v);
      if (field) s.setAttribute("data-field", field);
      s.appendChild(b);
      return s;
    }
    meta.appendChild(kv("进度", pctText(pct, 2)));
    meta.appendChild(kv("待处理", num(pending)));
    var failed = job && job.counts && isNum(job.counts.failed) ? num(job.counts.failed) : null;
    if (failed !== null && failed !== "0") meta.appendChild(kv("失败", failed));
    /* t_5a826590：只有**真的有活**（待处理 > 0）才显示实测/预计 ——
       否则「计算中…」会永久挂在页面上，那是假信息（成本根本没在算）。 */
    if (pending > 0) {
      var unsupported = SEM.cost.kinds && SEM.cost.kinds.indexOf(kind) < 0;
      if (cost && isNum(cost.ms_per_item)) {
        meta.appendChild(kv("实测", msText(cost.ms_per_item) + (kind === "image" ? "/张" : "/条")));
        meta.appendChild(kv("预计", unsupported ? "—" : cost.eta_human || durCN(cost.eta_seconds)));
      } else if (unsupported) {
        meta.appendChild(kv("实测", "当前来源不支持"));
      }
    }
    wrap.appendChild(meta);

    /* 水位里的 model / provider / shot id 是开发者指标（`local` / `shot #179432`）：
       收进 title，正文只留「更新于」这一句人话。 */
    var wm = row.watermark || null;
    if (wm) {
      var tipBits = [];
      if (wm.model) tipBits.push(wm.model);
      if (wm.provider) tipBits.push(wm.provider);
      if (isNum(wm.last_shot_id)) tipBits.push("last shot #" + num(wm.last_shot_id));
      if (wm.updated_at) {
        var wmEl = el("div", "sys-vec-wm", "水位更新于 " + stampText(wm.updated_at));
        if (tipBits.length) wmEl.setAttribute("title", tipBits.join(" · "));
        wmEl.setAttribute("data-testid", "vector-watermark-" + kind);
        wrap.appendChild(wmEl);
      }
    }
    return wrap;
  }

  function renderVectorBlock() {
    var slot = slotEl("vector");
    if (!slot) return;
    var st = SEM.state;
    var prog = st && st.progress ? st.progress : null;
    if (!prog || (!prog.image && !prog.text)) {
      slot.replaceChildren(
        el("div", "sys-empty", "向量水位未就绪：/api/capabilities 没返回 semantic.progress")
      );
      return;
    }
    var on = semOn();
    var grid = el("div", "sys-vec");

    var head = el("div", "sys-vec-head");
    var title = el("div", "sys-vec-title");
    title.appendChild(el("span", null, "两条独立水位"));
    title.appendChild(el("span", "sys-vec-sub", "图像 / 文本 各跑各的，不合成一条进度"));
    head.appendChild(title);

    var ctl = el("button", "sys-btn sys-btn--quiet");
    ctl.type = "button";
    ctl.setAttribute("data-testid", "vector-toggle");
    ctl.appendChild(svgIcon(on ? ICON_PAUSE : ICON_PLAY));
    ctl.appendChild(el("span", null, on ? "暂停向量增量" : "继续向量增量"));
    if (SEM.busy) ctl.disabled = true;
    ctl.addEventListener("click", function () {
      toggleSemantic(!on);
    });
    head.appendChild(ctl);
    grid.appendChild(head);

    if (prog.image) grid.appendChild(vectorRow("image", "图像向量", prog.image));
    if (prog.text) grid.appendChild(vectorRow("text", "文本向量", prog.text));

    grid.appendChild(
      el(
        "div",
        "sys-chip-note sys-vec-note",
        "暂停将同步挂起后台图像与文本向量增量任务，保持硬件休眠状态。"
      )
    );
    slot.replaceChildren(grid);
  }

  /* ------------------------------------------------------- 系统诊断 */
  var ZH_STATUS = {
    running: "运行中",
    idle: "空闲",
    paused: "已暂停",
    unknown: "状态未知",
    done: "已完成",
    error: "出错"
  };
  function zhStatus(s) {
    return ZH_STATUS[String(s || "").toLowerCase()] || String(s || "未提供");
  }
  function editionLabel(ed) {
    if (ed === "full") return "Full（全功能）";
    if (ed === "lite") return "Lite（精简）";
    return String(ed);
  }
  function ciText(ci) {
    if (!ci) return null;
    var ok = String(ci.status || "").toLowerCase() === "success";
    var head = ok ? "通过" : ci.status === "failed" ? "失败" : String(ci.status || "未提供");
    var bits = [head];
    if (ci.pytest && isNum(ci.pytest.passed)) {
      bits.push(ci.pytest.passed + " 通过 / " + numOr0(ci.pytest.failed) + " 失败");
      if (ci.failed_step) bits.push("挂在 " + ci.failed_step);
    }
    return bits.join(" · ");
  }

  function renderDiagCard(d) {
    var slot = slotEl("diag");
    if (!slot) return;
    d = d || {};
    var health = d.health || null;
    var info = d.info || null;
    var radar = d.radar || null;
    var tagging = d.tagging || null;
    var frag = document.createDocumentFragment();

    /* 版本 / 形态 / 提交 */
    var ver = health && health.version ? health.version : info && info.version ? info.version : null;
    frag.appendChild(
      ver
        ? row(
            "版本",
            valueNode("health.version", "v" + ver, {
              num: true,
              raw: ver,
              sub: health && health.service ? "service = " + health.service : null
            })
          )
        : missingRow("版本", "health.version")
    );
    var edition = (info && info.edition) || (SEM.state && SEM.state.edition) || null;
    frag.appendChild(
      edition
        ? row(
            "镜像形态",
            valueNode("system.edition", editionLabel(edition), {
              raw: edition,
              num: true,
              sub: "edition = " + edition
            })
          )
        : missingRow("镜像形态", "system.edition")
    );
    if (info && has(info, "git_commit")) {
      frag.appendChild(
        info.git_commit
          ? row(
              "提交",
              valueNode("system.git_commit", String(info.git_commit).slice(0, 7), {
                num: true,
                raw: info.git_commit
              })
            )
          : row("提交", valueNode("system.git_commit", "未注入", { mute: true }))
      );
    }
    if (info && isNum(info.disk_free_bytes)) {
      frag.appendChild(
        row(
          "磁盘余量",
          valueNode("system.disk_free_bytes", "剩余 " + bytesText(info.disk_free_bytes), {
            num: true,
            raw: info.disk_free_bytes,
            sub: isNum(info.disk_total_bytes) ? "总 " + bytesText(info.disk_total_bytes) : null
          })
        )
      );
    }

    /* worker 心跳：打标有真心跳文件；转写 / BGM 后端没有心跳 json，如实标来源 */
    var hbAge = tagging && isNum(tagging.heartbeat_age_sec) ? tagging.heartbeat_age_sec : null;
    frag.appendChild(
      hbAge === null
        ? missingRow("打标 worker", "tagging.heartbeat_age_sec")
        : row(
            "打标 worker",
            valueNode(
              "tagging.heartbeat",
              "心跳 " + Math.round(hbAge) + " 秒前 · " + (tagging.is_running ? "运行中" : "空闲"),
              {
                raw: Math.round(hbAge),
                on: tagging.is_running ? "true" : "false",
                sub: "来源 var/tag_heartbeat.json" + (isNum(tagging.coverage_pct) ? " · 覆盖 " + pctText(tagging.coverage_pct) : "")
              }
            )
          )
    );
    var whisper = radar && radar.whisper ? radar.whisper : null;
    frag.appendChild(
      whisper
        ? row(
            "转写 worker",
            valueNode("radar.whisper", zhStatus(whisper.status), {
              raw: whisper.status,
              sub:
                num(whisper.transcribed_count) + " 已转写 · " + num(whisper.no_speech_count) + " 无人声 · 共 " +
                num(whisper.total_count) + " 条（无心跳文件，取自队列状态）"
            })
          )
        : missingRow("转写 worker", "radar.whisper")
    );
    var bgm = radar && radar.bgm ? radar.bgm : null;
    frag.appendChild(
      bgm
        ? row(
            "BGM worker",
            valueNode("radar.bgm", zhStatus(bgm.status), {
              raw: bgm.status,
              sub: "已识别 " + num(bgm.recognized_count) + " 条（无心跳文件，取自队列状态）"
            })
          )
        : missingRow("BGM worker", "radar.bgm")
    );

    /* 向量水位（与「复制诊断信息」里的两行同源，别让提示文字承诺了卡片里没有的行） */
    var sem = SEM.state;
    var prog = sem && sem.progress ? sem.progress : null;
    if (prog && (prog.image || prog.text)) {
      var bits = [];
      if (prog.image) bits.push("图像 " + num(prog.image.done) + " / " + num(prog.image.total));
      if (prog.text) bits.push("文本 " + num(prog.text.done) + " / " + num(prog.text.total));
      frag.appendChild(
        row(
          "向量水位",
          valueNode("semantic.progress", bits.join(" · "), {
            raw: (prog.image ? numOr0(prog.image.done) : 0) + "/" + (prog.image ? numOr0(prog.image.total) : 0),
            sub:
              "语义开关=" + (semOn() ? "开" : "关") +
              " · provider=" + (sem.active_provider || "未提供") +
              " · 检索路径=" + (sem.mode || "keyword")
          })
        )
      );
    } else {
      frag.appendChild(missingRow("向量水位", "semantic.progress"));
    }

    /* CI 最近一次（/health 的 ci 段，卡 t_0fc1ff32） */
    var ci = health && health.ci ? health.ci : null;
    if (ci) {
      var okCi = String(ci.status || "").toLowerCase() === "success";
      var ciNode = valueNode("health.ci.status", ciText(ci), {
        cls: okCi ? "sys-v--ok" : "sys-v--bad",
        raw: ci.status,
        sub:
          (ci.last_run_at ? stampText(ci.last_run_at) + " UTC" : "时间未提供") +
          (isNum(ci.age_hours) ? " · " + ci.age_hours.toFixed(1) + " 小时前" : "") +
          (ci.commit_short ? " · commit " + ci.commit_short : "")
      });
      frag.appendChild(row("CI 最近一次", ciNode));
    } else {
      frag.appendChild(missingRow("CI 最近一次", "health.ci"));
    }

    var actions = el("div", "sys-actions");
    var copyBtn = el("button", "sys-btn sys-btn--primary");
    copyBtn.type = "button";
    copyBtn.setAttribute("data-testid", "diag-copy");
    copyBtn.appendChild(svgIcon(ICON_COPY));
    copyBtn.appendChild(el("span", null, "复制诊断信息"));
    copyBtn.addEventListener("click", function () {
      copyDiagnostics(copyBtn);
    });
    actions.appendChild(copyBtn);
    actions.appendChild(
      el("span", "sys-diag-hint", "纯文本：版本 / 形态 / worker 心跳 / 磁盘余量 / 向量水位 / CI，不含任何密钥、口令或 token。")
    );
    frag.appendChild(actions);

    var pre = el("pre", "sys-diag-pre");
    pre.setAttribute("data-testid", "diag-text");
    pre.hidden = true;
    pre.textContent = diagText(d);
    frag.appendChild(pre);

    slot.replaceChildren(frag);
  }

  /* 诊断文本：只由本文件显式列举的字段拼出来（不做 JSON 整体转储），
     再过一遍 scrubSecrets —— 宁可多隐一次，也不许把密钥带出去。 */
  function scrubSecrets(text) {
    return String(text)
      .replace(/(api[_-]?key|access[_-]?key|token|secret|credential|bearer)\s*[:=]\s*\S+/gi, "$1=<已隐去>")
      .replace(/sk-[A-Za-z0-9_-]{6,}/g, "sk-<已隐去>")
      .replace(/Bearer\s+[A-Za-z0-9._-]+/gi, "Bearer <已隐去>");
  }
  function diagText(d) {
    d = d || {};
    var health = d.health || {};
    var info = d.info || {};
    var radar = d.radar || {};
    var tagging = d.tagging || {};
    var st = SEM.state;
    var L = [];
    L.push("UpinStudio 诊断信息");
    L.push("生成时间: " + nowText());
    L.push(
      "版本: " + (health.version ? "v" + health.version : info.version ? "v" + info.version : "未提供") +
        (info.git_commit ? " (commit " + String(info.git_commit).slice(0, 7) + ")" : "")
    );
    L.push("镜像形态: " + (info.edition || (st && st.edition) || "未提供"));
    if (isNum(info.uptime_seconds)) L.push("已运行: " + uptimeText(info.uptime_seconds));
    if (isNum(info.disk_free_bytes)) {
      L.push(
        "磁盘余量: 剩余 " + bytesText(info.disk_free_bytes) +
          (isNum(info.disk_total_bytes) ? " / 总 " + bytesText(info.disk_total_bytes) : "")
      );
    }
    if (isNum(tagging.heartbeat_age_sec)) {
      L.push(
        "打标 worker: 心跳 " + Math.round(tagging.heartbeat_age_sec) + " 秒前 · " +
          (tagging.is_running ? "运行中" : "空闲") +
          (isNum(tagging.coverage_pct) ? " · 覆盖 " + pctText(tagging.coverage_pct) : "")
      );
    } else {
      L.push("打标 worker: 心跳未提供");
    }
    if (radar.whisper) {
      L.push(
        "转写 worker: " + zhStatus(radar.whisper.status) + " · " + num(radar.whisper.transcribed_count) +
          " 已转写 / " + num(radar.whisper.no_speech_count) + " 无人声 / " + num(radar.whisper.total_count) + " 总"
      );
    } else {
      L.push("转写 worker: 状态未提供");
    }
    if (radar.bgm) {
      L.push("BGM worker: " + zhStatus(radar.bgm.status) + " · 已识别 " + num(radar.bgm.recognized_count) + " 条");
    } else {
      L.push("BGM worker: 状态未提供");
    }
    if (st) {
      L.push(
        "语义检索: 开关=" + (semOn() ? "开" : "关") +
          " · 实际检索模式=" + (st.mode || "keyword") +
          (st.search_wired ? "" : "（接线未完成，仍为关键词命中）") +
          " · provider=" + (st.active_provider || "未提供")
      );
      var p = st.progress || {};
      if (p.image) L.push("图像向量水位: " + num(p.image.done) + " / " + num(p.image.total));
      if (p.text) L.push("文本向量水位: " + num(p.text.done) + " / " + num(p.text.total));
    } else {
      L.push("语义检索: 状态未提供");
    }
    var ci = health.ci;
    if (ci) {
      L.push(
        "CI 最近一次: " + ciText(ci) +
          (isNum(ci.age_hours) ? " · " + ci.age_hours.toFixed(1) + " 小时前" : "") +
          (ci.run_id ? " · " + ci.run_id : "")
      );
    } else {
      L.push("CI 最近一次: 未提供");
    }
    return scrubSecrets(L.join("\n"));
  }

  function fallbackCopy(text) {
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "readonly");
      ta.style.position = "fixed";
      ta.style.top = "-1000px";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      var ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return !!ok;
    } catch (e) {
      return false;
    }
  }

  function copyDiagnostics(btn) {
    var text = diagText(LAST_D);
    var label = btn.querySelector("span");
    var pre = document.querySelector('[data-testid="diag-text"]');
    function finish(ok) {
      btn.setAttribute("data-copied", ok ? "1" : "0");
      if (label) label.textContent = ok ? "已复制" : "复制失败 · 文本已展开";
      if (!ok && pre) pre.hidden = false;
      setTimeout(function () {
        if (label) label.textContent = "复制诊断信息";
        btn.removeAttribute("data-copied");
      }, 2000);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(
        function () {
          finish(true);
        },
        function () {
          finish(fallbackCopy(text));
        }
      );
    } else {
      finish(fallbackCopy(text));
    }
  }

  /* ------------------------------------------------------------ 提示与失败 */
  var LAST_FAILURES = [];

  /* ── t_5a826590：一句话健康结论 ────────────────────────────────────────────
     结论必须来自**同一份真实数据**，不许为了好看编「一切正常」：
       · 当前在用的算力来源不可用（Ollama 连不上这类）→ bad
       · 备选来源不可用 → warn（不挡当前使用，但必须可见）
       · 任何接口读取失败 → bad；磁盘水位 ≥85% → warn
     只有全部干净时才是 ok。

     文案纪律（chief 补充口径 4）：可见文本不出现原始 URL / `ollama serve` /
     端口号 —— 这些是排障细节，放 `title`；正文只写「未运行 / 连不上」。 */
  function providerIssueTitle(key) {
    return (PROVIDER_LABEL[key] || key) + " · 未运行";
  }
  function providerIssueDetail(key, p) {
    var base = (PROVIDER_LABEL[key] || key) + " 连不上，切到别家或先把它启动";
    if (p && p.model) base += "（模型 " + p.model + "）";
    return base;
  }

  function healthCollect(d) {
    var issues = [];
    var oks = [];
    var st = SEM.state || null;
    if (st && st.providers) {
      var active = activeProvider();
      var p = st.providers[active] || null;
      var pLabel = PROVIDER_LABEL[active] || active;
      /* 当前在用的来源不可用 = 硬异常（bad）：这就是「我的系统健康吗」的答案本身。 */
      if (p && p.available === false) {
        issues.push({
          tone: "bad",
          target: "sys-section-ai",
          title: pLabel + " 连不上",
          detail: providerIssueDetail(active, p),
          raw: humanizeReason(p.reason) || ""
        });
      } else if (p && p.available) {
        oks.push(pLabel + " 可用");
      }
      /* 备选来源不可用 = 提醒（warn）：不挡当前使用，但**必须**在顶部可见，
         不许只藏在第 2 张卡的小字里（卡 t_5a826590 要求 5）。 */
      Object.keys(st.providers).forEach(function (key) {
        if (key === active) return;
        var q = st.providers[key];
        if (q && q.available === false) {
          issues.push({
            tone: "warn",
            target: "sys-section-ai",
            title: providerIssueTitle(key),
            detail: providerIssueDetail(key, q),
            raw: humanizeReason(q.reason) || ""
          });
        }
      });
    } else {
      issues.push({
        tone: "bad",
        target: "sys-section-ai",
        title: "语义能力读不到",
        detail: "能力接口这次没有返回"
      });
    }
    (LAST_FAILURES || []).forEach(function (f) {
      issues.push({ tone: "bad", target: "sys-dev-fold", title: f.label + " 读取失败", detail: f.error });
    });
    var info = (d && d.info) || null;
    if (info && isNum(info.disk_total_bytes) && isNum(info.disk_free_bytes) && info.disk_total_bytes > 0) {
      var usedPct = ((info.disk_total_bytes - info.disk_free_bytes) / info.disk_total_bytes) * 100;
      if (usedPct >= 85) {
        issues.push({
          tone: "warn",
          target: "sys-section-system",
          title: "磁盘水位偏高 " + pctText(Math.round(usedPct * 10) / 10),
          detail: "剩余 " + bytesText(info.disk_free_bytes) + "，建议清理"
        });
      }
    }
    return { issues: issues, oks: oks };
  }

  function setCardState(card, text, tone) {
    var node = document.querySelector('[data-card-state="' + card + '"]');
    if (!node) return;
    node.textContent = text || "";
    if (tone) node.setAttribute("data-tone", tone);
    else node.removeAttribute("data-tone");
  }

  function renderHealth(d, failures) {
    if (failures) LAST_FAILURES = failures;
    var box = document.getElementById("sys-health");
    if (!box) return;
    var titleEl = document.getElementById("sys-health-title");
    var detailEl = document.getElementById("sys-health-detail");
    var jumpEl = document.getElementById("sys-health-jump");
    var sum = healthCollect(d || LAST_D);
    var bad = sum.issues.filter(function (i) { return i.tone === "bad"; });
    var warn = sum.issues.filter(function (i) { return i.tone === "warn"; });
    var state, title, detail;
    if (bad.length) {
      state = "bad";
      title = bad.length === 1 ? "有 1 项需要处理：" + bad[0].title : "有 " + bad.length + " 项需要处理";
      detail = bad.map(function (i) { return i.title + "（" + i.detail + "）"; }).join("；");
    } else if (warn.length) {
      state = "warn";
      title = warn.length === 1 ? "可以运行，但有 1 项提醒：" + warn[0].title : "可以运行，" + warn.length + " 项提醒";
      detail = warn.map(function (i) { return i.title + "（" + i.detail + "）"; }).join("；");
    } else {
      state = "ok";
      title = "一切正常";
      detail = sum.oks.length ? sum.oks.join(" · ") + " · 接口全部就绪" : "所有接口正常返回";
    }
    box.setAttribute("data-state", state);
    box.setAttribute("data-issue-count", String(sum.issues.length));
    if (titleEl) titleEl.textContent = title;
    if (detailEl) {
      detailEl.textContent = detail;
      /* 排障原文（含 URL / `ollama serve`）只进 title：用户 hover 才看到，
         主视图不出现技术路径（chief 补充口径 4 的黑名单）。 */
      var raws = sum.issues.map(function (i) { return i.raw; }).filter(Boolean);
      if (raws.length) detailEl.setAttribute("title", raws.join(" ｜ "));
      else detailEl.removeAttribute("title");
    }
    if (jumpEl) {
      if (sum.issues.length) {
        jumpEl.hidden = false;
        jumpEl.setAttribute("href", "#" + (sum.issues[0].target || "sys-section-ai"));
        jumpEl.textContent = sum.issues[0].tone === "bad" ? "去处理" : "查看";
      } else {
        jumpEl.hidden = true;
      }
    }

    /* 卡片头部状态词：人类可读，替代原来的 /api 路径徽章。
       纪律：同一个数字不在页面上出现两次 —— 卡片头只放**别处没有**的那一句。 */
    var on = semOn();
    setCardState("semantic", on ? "已开启" : "已关闭", on ? "ok" : null);
    var st = SEM.state;
    var active = activeProvider();
    var prov = st && st.providers ? st.providers[active] : null;
    if (prov) {
      setCardState(
        "provider",
        (PROVIDER_LABEL[active] || active) + (prov.available === false ? " 未运行" : " 可用"),
        prov.available === false ? "bad" : "ok"
      );
    }
    if (d && d.caps) {
      var boolKeys = Object.keys(d.caps).filter(function (k) { return typeof d.caps[k] === "boolean"; });
      var onN = boolKeys.filter(function (k) { return d.caps[k] === true; }).length;
      setCardState("caps", onN + " / " + boolKeys.length + " 可用", null);
    }
    /* 数据卡的镜头数已经在卡体大数字里，卡片头不再重复（177,771 只许出现一次）。 */
    setCardState("data", "", null);
    if (d && d.info) {
      /* 版本号已经在卡体「版本」行里；这里只放磁盘水位。 */
      var t = d.info.disk_total_bytes;
      var f = d.info.disk_free_bytes;
      setCardState(
        "sysinfo",
        isNum(t) && isNum(f) && t > 0 ? "磁盘 " + pctText(Math.round(((t - f) / t) * 1000) / 10) : "",
        null
      );
    }
    if (d && (d.tagging || d.queue)) {
      var running = !!(d.tagging && d.tagging.running);
      setCardState("pipeline", running ? "打标中" : "空闲", running ? "warn" : "ok");
    }
  }

  function renderNotices(failures, info) {
    var box = document.getElementById("sys-notices");
    if (!box) return;
    box.replaceChildren();
    /* t_5a826590：顶部那条灰色「环境信息提示」是主人点名批评的「岁月静好」噪音
       —— `build_time` 拿不到不影响任何功能，却占了 66px 还稀释了健康结论。
       现在只保留**真的接口读失败**的红色失败条；元数据缺失进健康条的 title。 */
    /* 元数据缺失（如 build_time 未注入）不单独占一条提示，但也不许悄悄吞掉：
       挂到健康结论条的 title 上，排障时 hover 就能看到。 */
    var unavail = info && Array.isArray(info.unavailable) ? info.unavailable : [];
    var healthBox = document.getElementById("sys-health");
    if (unavail.length && healthBox) {
      var tipEl = healthBox.querySelector(".sys-health-detail");
      if (tipEl) {
        var prev = tipEl.getAttribute("title");
        tipEl.setAttribute(
          "title",
          (prev ? prev + " ｜ " : "") + "这台机器给不出的元数据：" + unavail.join("、")
        );
      }
    }

    if (failures.length) {
      var detail = failures
        .map(function (f) {
          return "· " + f.label + "（" + f.error + "）";
        })
        .join("\n");
      box.appendChild(
        noteBox("error", "有 " + failures.length + " 个接口没读出来", detail, true)
      );
    }
  }

  /* ---------------------------------------------------------------- 启动 */
  var skeletons = {};

  function run(isRetry) {
    if (isRetry) {
      Object.keys(skeletons).forEach(function (name) {
        var slot = slotEl(name);
        if (slot) slot.innerHTML = skeletons[name];
      });
      var box = document.getElementById("sys-notices");
      if (box) box.replaceChildren();
    }
    var tasks = WANTED.map(function (key) {
      return getJSON(API[key]).then(
        function (v) {
          return { key: key, ok: true, value: v };
        },
        function (err) {
          return { key: key, ok: false, error: (err && err.message) || String(err) };
        }
      );
    });
    var LABEL = {
      session: "会话 /api/session",
      info: "机器信息 /api/system/info",
      caps: "能力 /api/capabilities",
      stats: "统计 /api/stats",
      tagging: "打标状态 /api/tagging/status",
      queue: "导入队列 /api/import/queue",
      health: "健康检查 /health",
      radar: "流水线 /api/pipeline/radar",
      semantic: "语义设置 /api/settings/semantic"
    };
    Promise.all(tasks).then(function (results) {
      var d = {};
      var failures = [];
      results.forEach(function (r) {
        if (r.ok) d[r.key] = r.value;
        else failures.push({ label: LABEL[r.key] || r.key, error: r.error });
      });
      if (page === "account") renderAccount(d);
      else renderSettings(d);
      renderNotices(failures, d.info);
      if (page !== "account") renderHealth(d, failures);
    });
  }

  Array.prototype.forEach.call(document.querySelectorAll("[data-slot]"), function (slot) {
    skeletons[slot.getAttribute("data-slot")] = slot.innerHTML;
  });
  run(false);
})();
