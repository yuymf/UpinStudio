/* ==========================================================================
   import-local.js · 本地素材导入（拖拽上传 / 目录扫描 / 进度与取消 / Lite 降级）
   --------------------------------------------------------------------------
   后端契约（首席定死，见卡 t_4416ed41；后端由 lloyd 的卡实现）：
     POST /api/import/upload   multipart: files[]（多文件）, source?, rights?
                               → 202 {"job_id":123,"total_items":8}
     POST /api/import/scan     {"path":"/mnt/data/incoming","recursive":true}
                               → 202 {"job_id":124,"total_items":42}
     GET  /api/import/jobs/{id} → {id,status,total_items,done,failed,skipped,error_reason}
                                   status ∈ pending|running|done|failed|partially_done|cancelled
     POST /api/import/jobs/{id}/cancel
     GET  /api/import/jobs/{id}/log            （失败原因明细）
     GET  /api/capabilities                    （Lite/Full 能力开关，可选端点）

   纪律（硬）：
   1. 接口没上线 → 只渲染「本地导入功能待后端上线」并禁用入口；绝不画假进度条、
      假文件清单、假 job 状态。允许的本地态只有：加载态 / 空态 / 失败态 / 上传中进度
      （上传百分比来自 XHR onprogress，是真的）。
   2. 能力探测只在「打开导入弹窗」时发，且整页会话缓存一次 —— 首屏不发探测请求，
      避免未上线的端点给每一页都刷一条 404（verify.py ui 的 0 console.error 门禁）。
   3. 探测顺序：GET /api/capabilities（有就用 flag）→ 没有就 HEAD 探测两条路由是否存在
      （405/200 = 路由在；404/501 = 未上线）。探测结果写入 window.UPIN_CAPS 并广播
      upin:caps，app.js 据此降级「博主空间」tab 与打标 HUD。
   4. 「本机有没有人消费导入队列」只看 capabilities 回报里**能消费 local_import 的位**
      （preview_worker / consumes_queue 任一为 true 即 on，全为 false 才 off），前端**不拿
      flavor/gpu 自己推断**，也不看 `ingest`——ingest 说的是「有没有采集腿（yt-dlp / 博主
      空间）」，Lite 恒 false，把它算进来会让黄条在「处理腿明明在跑」的 Lite 上永远亮
      （卡 t_69268c19 的缺陷）。也不写「某版本永远不处理」这种会被产品决策作废的话：
      后端把位翻回 true，这段提示就自己消失，前端零改动。
   5. 阶段文案（正在切镜 / 正在抽关键帧 …）只来自 job 回报的 stage；后端没给 stage
      就退回真实 counts + 「排队中」。绝不由前端编阶段。
   6. 不许无限转圈：状态/计数/阶段连续 STALL_POLLS 次没变化，就降频到 SLOW_POLL_MS
      并明说「已等待多久、未被认领」，同时端出「立即复查进度」让用户能主动问一次。
   ========================================================================== */
(function () {
  "use strict";

  var CAPS_URL = "/api/capabilities";
  var UPLOAD_URL = "/api/import/upload";
  var SCAN_URL = "/api/import/scan";
  var JOB_URL = "/api/import/jobs/";
  var CAPS_TTL = 60 * 1000;
  var POLL_MS = 1200;
  /* 停滞 / 本机没有处理腿时降频：绝不每秒敲后端，也绝不用转圈冒充在干活 */
  var SLOW_POLL_MS = 15000;
  /* 任务签名连续 STALL_POLLS 次不变（约 10 秒）就判定「没有推进」 */
  var STALL_POLLS = 8;
  var TERMINAL = { done: 1, failed: 1, partially_done: 1, cancelled: 1 };
  var STATUS_LABEL = {
    /* 「已提交，等待后端接收」是假话 —— 上传接口已经返回 202，后端早就收到了。
       pending 的真相只有两个：有人认领（running）和没人认领（排队等 worker）。 */
    pending: "排队中，等待 worker 认领",
    running: "正在导入",
    done: "导入完成",
    partially_done: "导入完成，部分失败",
    failed: "导入失败",
    cancelled: "已取消"
  };
  /* 阶段词表只在后端真的回报 stage 时才用；没有 stage 就显示真实 counts，
     绝不由前端编一个「正在切镜」出来。键是 job_queue 条目的阶段口径。 */
  var STAGE_LABEL = {
    queued: "排队中",
    pending: "排队中",
    downloading: "正在下载原片",
    uploading: "正在接收文件",
    ingesting: "正在入库",
    transcoding: "正在转码",
    scening: "正在切镜",
    scenes: "正在切镜",
    keyframing: "正在抽关键帧",
    keyframes: "正在抽关键帧",
    thumbs: "正在生成缩略图",
    thumbnails: "正在生成缩略图",
    tagging: "正在语义打标",
    done: "处理完成"
  };

  var el = {};
  [
    "import-modal", "panel-local", "imp-notice", "imp-notice-title", "imp-notice-sub",
    "imp-drop", "imp-drop-main", "imp-drop-sub", "imp-file-input", "imp-selected",
    "imp-selected-count", "imp-clear-btn",
    "imp-file-list", "imp-progress", "imp-progress-title", "imp-progress-pct",
    "imp-bar-fill", "imp-progress-meta", "imp-fail", "imp-fail-summary", "imp-fail-list",
    "imp-cancel-btn", "imp-recheck-btn", "imp-start-btn", "imp-scan", "imp-scan-tag", "imp-scan-input",
    "imp-scan-recursive", "imp-scan-btn", "imp-scan-hint"
  ].forEach(function (id) {
    el[id] = document.getElementById(id);
  });

  if (!el["import-modal"] || !el["panel-local"]) {
    return;
  }

  var state = {
    caps: null,
    capsPromise: null,
    capsAt: 0,
    files: [],
    seq: 0,
    phase: "",          /* "" | "upload" | "scan" | "job" */
    busy: false,
    uploadPct: 0,
    xhr: null,
    job: null,
    pollTimer: null,
    pollFails: 0,
    pollSlow: false,        /* 已因停滞/无处理腿降频 */
    stallCount: 0,          /* 任务签名连续不变的次数 */
    lastSig: "",            /* status|total|done|failed|skipped|stage */
    jobSince: 0,            /* 这个 job 第一次被看到的时刻（算「已等多久」用） */
    cancelPending: false,
    failOpen: false,
    log: { sig: "", loading: false, lines: [], error: "" },
    notice: null        /* {kind, title, sub} 手动提示：错误 / 结果 */
  };

  /* ---------------------------------------------------------------- 小工具 */
  function esc(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function num(v) {
    var n = Number(v);
    return isFinite(n) && n > 0 ? Math.round(n) : 0;
  }

  function fmtSize(bytes) {
    var b = Number(bytes) || 0;
    if (b <= 0) return "0 B";
    if (b < 1024) return b + " B";
    var kb = b / 1024;
    if (kb < 1024) return (kb < 10 ? kb.toFixed(1) : Math.round(kb)) + " KB";
    var mb = kb / 1024;
    if (mb < 1024) return (mb < 10 ? mb.toFixed(1) : Math.round(mb)) + " MB";
    var gb = mb / 1024;
    return (gb < 10 ? gb.toFixed(2) : gb.toFixed(1)) + " GB";
  }

  function fmtTotalSize(list) {
    var sum = 0;
    for (var i = 0; i < list.length; i++) sum += Number(list[i].size) || 0;
    return fmtSize(sum);
  }

  function isTerminal(status) {
    return !!TERMINAL[String(status || "")];
  }

  function detailText(body) {
    if (!body) return "";
    var d = body.detail != null ? body.detail : (body.error != null ? body.error : body.message);
    if (typeof d === "string") return d;
    if (Array.isArray(d)) {
      var out = [];
      for (var i = 0; i < d.length && i < 3; i++) {
        var it = d[i] || {};
        var loc = Array.isArray(it.loc) ? it.loc.join(".") : "";
        out.push((loc ? loc + ": " : "") + String(it.msg || it.message || ""));
      }
      return out.join("；");
    }
    return "";
  }

  function httpErrText(status, body) {
    var d = detailText(body);
    if (d) return d;
    if (status === 404 || status === 501) return "接口未上线（HTTP " + status + "）";
    if (status === 401 || status === 403) return "没有权限（HTTP " + status + "）";
    if (status === 413) return "文件太大，服务端拒收（HTTP 413）";
    if (status === 422) return "请求参数不被服务端接受（HTTP 422）";
    if (status >= 500) return "服务端异常（HTTP " + status + "）";
    return "请求失败（HTTP " + status + "）";
  }

  function readJson(res) {
    return res.json().catch(function () { return null; });
  }

  /* -------------------------------------------------------- 能力探测与降级 */
  function readFlag(obj, keys) {
    for (var i = 0; i < keys.length; i++) {
      var v = obj[keys[i]];
      if (v === undefined || v === null) continue;
      if (typeof v === "string") {
        var s = v.toLowerCase();
        if (s === "true" || s === "yes" || s === "1" || s === "full" || s === "on") return true;
        if (s === "false" || s === "no" || s === "0" || s === "lite" || s === "off") return false;
        continue;
      }
      return !!v;
    }
    return null;
  }

  function probeRoute(url) {
    /* 405 = 路由存在但方法不对（POST-only 的端点被 HEAD 撞上）；200 = 也认。
       404/501 = 没这条路由。网络失败返回 null（未知，不等于「没上线」）。 */
    return fetch(url, { method: "HEAD", credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return !(r.status === 404 || r.status === 501); })
      .catch(function () { return null; });
  }

  function detectCaps(force) {
    if (state.capsPromise && !force) return state.capsPromise;
    if (!force && state.caps && Date.now() - state.capsAt < CAPS_TTL) {
      return Promise.resolve(state.caps);
    }
    state.capsPromise = fetch(CAPS_URL, {
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" }
    })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (data) {
        var box = (data && (data.capabilities || data.flags || data)) || {};
        var edition = String(box.edition || box.tier || box.version || "").toLowerCase();
        var lite = edition === "lite";
        var localImport = readFlag(box, ["local_import", "import_upload", "upload", "local_files"]);
        var serverScan = readFlag(box, ["server_scan", "import_scan", "scan", "local_scan"]);
        var spaceImport = readFlag(box, ["space_import", "yt_dlp", "collect", "youtube_import"]);
        var aiTagging = readFlag(box, ["ai_tagging", "tagging", "auto_tag", "semantic_tagging"]);
        /* 「本机有没有人消费导入队列」只认后端回报里**能消费 local_import 的位**，
           前端不拿 flavor/gpu 自己推断：
             preview_worker —— Lite 的 CPU-only 处理腿（切镜/抽帧），t_bf04dc18 新增；
             consumes_queue—— supervisor 三态口径（none 即无人消费）。
           ingest 不参与这条判定 —— 它说的是「有没有采集腿（yt-dlp / 博主空间）」，
           Lite 恒 false，算进来就是「处理腿在跑却永远报无人消费」（卡 t_69268c19）。
           任一消费位 true 判 on；全 false 才 off；没回报按 unknown。处理腿上线后这些位
           自己翻成 true，前端不用改一行文案。 */
        var previewWorker = readFlag(box, ["preview_worker", "local_preview", "preview_processing"]);
        var supervisor = String(box.supervisor || "").toLowerCase();
        var consumesQueue = readFlag(box, ["consumes_queue", "queue_consumer"]);
        if (consumesQueue === null && supervisor) {
          consumesQueue = supervisor !== "none";
        }
        var ingest = readFlag(box, ["ingest"]);
        return {
          source: "capabilities",
          edition: edition || "full",
          supervisor: supervisor,
          local_import: localImport === null ? true : localImport,
          server_scan: serverScan === null ? !lite : serverScan,
          space_import: spaceImport === null ? !lite : spaceImport,
          ai_tagging: aiTagging === null ? !lite : aiTagging,
          preview_worker: previewWorker,
          ingest: ingest,
          consumes_queue: consumesQueue,
          netError: false
        };
      })
      .catch(function () {
        /* capabilities 端点没上线（今天就是这种状态）→ HEAD 探测两条真实路由。
           这一步只在用户打开导入弹窗时发生，且整页只做一次。 */
        return Promise.all([probeRoute(UPLOAD_URL), probeRoute(SCAN_URL)]).then(function (r) {
          var up = r[0];
          var sc = r[1];
          return {
            source: "probe",
            edition: "unknown",
            local_import: up === true,
            server_scan: sc === true,
            space_import: true,   /* 现有采集链路照旧，不因探测失败而藏起来 */
            ai_tagging: true,
            preview_worker: null, /* 探测不到 capabilities：消费能力未知，绝不假装知道 */
            ingest: null,
            consumes_queue: null,
            netError: up === null || sc === null,
            probeStatus: { upload: up, scan: sc }
          };
        });
      })
      .then(function (caps) {
        state.capsPromise = null;
        state.capsAt = Date.now();
        applyCaps(caps);
        return caps;
      })
      .catch(function () {
        state.capsPromise = null;
        var fallback = {
          source: "error", edition: "unknown", local_import: false, server_scan: false,
          space_import: true, ai_tagging: true, netError: true
        };
        applyCaps(fallback);
        return fallback;
      });
    return state.capsPromise;
  }

  function applyCaps(caps) {
    state.caps = caps;
    window.UPIN_CAPS = caps;
    renderNotice();
    renderScan();
    syncButtons();
    try {
      document.dispatchEvent(new CustomEvent("upin:caps", { detail: caps }));
    } catch (err) {
      /* 老浏览器没有 CustomEvent 构造器时静默跳过：降级由下一次轮询兜底 */
    }
  }

  function setNotice(kind, title, sub) {
    state.notice = title ? { kind: kind || "info", title: title, sub: sub || "" } : null;
    renderNotice();
  }

  /* -------------------------------------------------- 消费能力与阶段的小口径 */
  /* "on" = 后端说本机有人消费 local_import 队列；"off" = 后端说没有；
     "unknown" = 后端没回报。只有 capabilities 明确回报才算数，探测不到就 unknown
     —— 前端绝不替产品下结论。ingest 不参与：它是采集腿（yt-dlp），Lite 恒 false。 */
  function consumerState(caps) {
    if (!caps || (caps.source && caps.source !== "capabilities")) return "unknown";
    /* 消费队列只看能消费 local_import 的位：preview_worker === true OR consumes_queue === true */
    if (caps.preview_worker === true || caps.consumes_queue === true) return "on";
    var flags = [caps.preview_worker, caps.consumes_queue];
    var hasFalse = false;
    for (var i = 0; i < flags.length; i++) {
      if (flags[i] === false) {
        hasFalse = true;
      } else if (flags[i] === true) {
        return "on";
      } else {
        /* null / undefined 等未知状态 */
        return "unknown";
      }
    }
    return hasFalse ? "off" : "unknown";
  }

  /* 没有处理腿时的说法：只描述这台机器此刻的事实 + 怎么让它动，
     不写「Lite 版永远不处理」这种会被产品决策作废的话。ingest 不出现在这里：
     它不是 local_import 的消费位，写出来会把 Lite 的「采集腿关着」误当成「无人处理」。 */
  function noLegText() {
    return "已保存到服务端队列，但本机 capabilities 回报没有可用的处理进程" +
      "（preview_worker / consumes_queue 为 false），所以现在不会开始切镜与抽帧。" +
      "启动本机的预览处理腿后，队列里这条会被自动认领，不需要重新上传。";
  }

  function jobSig(j) {
    if (!j) return "";
    return [j.status, num(j.total), j.done, j.failed, j.skipped, jobStage(j) || ""].join("|");
  }

  /* 阶段只能来自后端回报；没有就返回空串，由调用方退回 counts。 */
  function jobStage(j) {
    if (!j) return "";
    var raw = j.stage || j.current_stage || (j.progress && j.progress.stage) || "";
    return String(raw || "").toLowerCase();
  }

  function stageLabel(j) {
    var s = jobStage(j);
    if (!s) return "";
    return STAGE_LABEL[s] || ("处理中：" + s);
  }

  function waitedText() {
    if (!state.jobSince) return "";
    var s = Math.max(0, Math.round((Date.now() - state.jobSince) / 1000));
    if (s < 60) return s + " 秒";
    var m = Math.floor(s / 60);
    if (m < 60) return m + " 分钟";
    return Math.floor(m / 60) + " 小时 " + (m % 60) + " 分";
  }

  function renderNotice() {
    var box = el["imp-notice"];
    if (!box) return;
    var caps = state.caps;
    var notice = state.notice;
    if (!notice) {
      if (!caps) {
        notice = { kind: "info", title: "正在检查本地导入接口…", sub: "" };
      } else if (caps.netError) {
        notice = {
          kind: "bad",
          title: "无法确认本地导入接口状态",
          sub: "能力探测请求失败（网络或服务异常）。为避免误导，入口已禁用，恢复后重开弹窗会自动重试。"
        };
      } else if (!caps.local_import) {
        notice = {
          kind: "warn",
          title: "本地导入功能待后端上线",
          sub: "接口上线后重开弹窗即可用；在此之前不会出现假进度或假文件清单。"
        };
      } else if (consumerState(caps) === "off") {
        /* 上传前就先说清楚：这条链路上现在没人消费。等它变成 on，这段自己消失。 */
        notice = {
          kind: "warn",
          title: "本机当前没有可用的处理腿",
          sub: noLegText()
        };
      } else if (caps.source === "probe") {
        notice = {
          kind: "info",
          title: "本地导入接口已就绪",
          sub: "未探测到 /api/capabilities（等该端点上线后，这里的 Lite/Full 能力会自动按 flag 收敛）。"
        };
      }
    }
    if (!notice) {
      box.hidden = true;
      box.setAttribute("data-kind", "info");
      if (el["imp-notice-title"]) el["imp-notice-title"].textContent = "";
      if (el["imp-notice-sub"]) el["imp-notice-sub"].textContent = "";
      return;
    }
    box.hidden = false;
    box.setAttribute("data-kind", notice.kind);
    if (el["imp-notice-title"]) el["imp-notice-title"].textContent = notice.title;
    if (el["imp-notice-sub"]) {
      el["imp-notice-sub"].textContent = notice.sub || "";
      el["imp-notice-sub"].hidden = !notice.sub;
    }
  }

  function scanAvailable() {
    var caps = state.caps;
    if (!caps) return false;
    if (caps.source === "capabilities") return caps.server_scan === true;
    /* capabilities 未上线：按卡里的要求先硬编码显示，能不能用由探测结果说 */
    return caps.server_scan === true;
  }

  function renderScan() {
    var caps = state.caps;
    var box = el["imp-scan"];
    if (!box) return;
    /* Lite 版（capabilities 明确 server_scan=false）整块收起；探测不到端点时保留并说明 */
    var hide = !!(caps && caps.source === "capabilities" && caps.server_scan === false);
    box.hidden = hide;
    if (hide) return;
    var ok = scanAvailable();
    if (el["imp-scan-btn"]) el["imp-scan-btn"].disabled = !ok || state.busy;
    /* 不可用时输入框与勾选框一起置灰：只灰按钮会让人以为路径还能填 */
    if (el["imp-scan-input"]) el["imp-scan-input"].disabled = !ok;
    if (el["imp-scan-recursive"]) el["imp-scan-recursive"].disabled = !ok;
    if (el["imp-scan-tag"]) {
      el["imp-scan-tag"].textContent = caps && caps.source === "capabilities"
        ? (ok ? "Full" : "Lite")
        : "Full";
    }
    if (el["imp-scan-hint"]) {
      el["imp-scan-hint"].textContent = ok
        ? "扫描服务端目录里已有的视频，不经过浏览器上传。适合 NAS / 挂载盘上的片子。"
        : "扫描接口待后端上线（POST /api/import/scan 未就绪）。上线后重开弹窗即可用。";
    }
  }

  /* ------------------------------------------------------------ 文件选择区 */
  function addFiles(fileList) {
    if (!fileList || !fileList.length) return;
    var caps = state.caps;
    if (!caps || !caps.local_import) return;
    for (var i = 0; i < fileList.length; i++) {
      var f = fileList[i];
      if (!f) continue;
      var dup = false;
      for (var k = 0; k < state.files.length; k++) {
        var it = state.files[k];
        if (it.name === f.name && it.size === f.size && it.mtime === (f.lastModified || 0)) {
          dup = true;
          break;
        }
      }
      if (dup) continue;
      state.seq += 1;
      state.files.push({
        id: "f" + state.seq,
        file: f,
        name: f.name || ("未命名 " + state.seq),
        size: Number(f.size) || 0,
        mtime: f.lastModified || 0
      });
    }
    setNotice(null, null, null);
    renderFiles();
    syncButtons();
  }

  function renderFiles() {
    var box = el["imp-selected"];
    var list = el["imp-file-list"];
    if (!box || !list) return;
    if (!state.files.length) {
      box.hidden = true;
      list.innerHTML = "";
      return;
    }
    box.hidden = false;
    if (el["imp-selected-count"]) {
      el["imp-selected-count"].innerHTML =
        "已选 <b>" + state.files.length + "</b> 个文件 · 共 " + esc(fmtTotalSize(state.files));
    }
    var html = "";
    for (var i = 0; i < state.files.length; i++) {
      var f = state.files[i];
      html +=
        '<li class="imp-file" data-imp-file="' + esc(f.id) + '">' +
        '  <span class="imp-file-name" title="' + esc(f.name) + '">' + esc(f.name) + "</span>" +
        '  <span class="imp-file-size">' + esc(fmtSize(f.size)) + "</span>" +
        '  <button type="button" class="imp-file-del" data-imp-remove="' + esc(f.id) + '"' +
        ' aria-label="移除 ' + esc(f.name) + '" title="移除">' +
        '    <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor"' +
        ' stroke-width="2.2" stroke-linecap="round" aria-hidden="true">' +
        '      <path d="M18 6 6 18M6 6l12 12"></path></svg>' +
        "  </button>" +
        "</li>";
    }
    list.innerHTML = html;
  }

  function removeFile(id) {
    var next = [];
    for (var i = 0; i < state.files.length; i++) {
      if (state.files[i].id !== id) next.push(state.files[i]);
    }
    state.files = next;
    renderFiles();
    syncButtons();
  }

  /* -------------------------------------------------------------- 进度渲染 */
  /* 「立即复查进度」这颗按钮由脚本自己补：静态 JS 是每请求读盘、模板是进程内缓存，
     只写进模板的话，没重启的实例上这颗按钮不存在，降级交互就等于没做。 */
  function ensureRecheckBtn() {
    if (el["imp-recheck-btn"]) return el["imp-recheck-btn"];
    var actions = document.querySelector("#panel-local .imp-actions");
    if (!actions) return null;
    var b = document.createElement("button");
    b.type = "button";
    b.className = "modal-btn modal-btn-ghost";
    b.id = "imp-recheck-btn";
    b.hidden = true;
    b.textContent = "立即复查进度";
    b.addEventListener("click", recheckNow);
    actions.insertBefore(b, actions.querySelector("#imp-start-btn") || null);
    el["imp-recheck-btn"] = b;
    return b;
  }

  function syncButtons() {
    var caps = state.caps || {};
    var jobActive = !!(state.job && !isTerminal(state.job.status));
    var uploadActive = !!state.xhr;
    var startBtn = el["imp-start-btn"];
    if (startBtn) {
      startBtn.disabled = !caps.local_import || !state.files.length || state.busy || jobActive;
      startBtn.textContent = uploadActive ? "上传中…" : (state.busy ? "提交中…" : "开始导入");
    }
    var cancelBtn = el["imp-cancel-btn"];
    if (cancelBtn) {
      cancelBtn.hidden = !(jobActive || uploadActive);
      cancelBtn.disabled = !!state.cancelPending;
      cancelBtn.textContent = uploadActive ? "取消上传" : (state.cancelPending ? "正在取消…" : "取消导入");
    }
    /* 停滞/降频时把「立即复查进度」端出来：用户要的是能主动问一次，不是看转圈 */
    var recheckBtn = ensureRecheckBtn();
    if (recheckBtn) {
      recheckBtn.hidden = !(jobActive && state.pollSlow);
      recheckBtn.disabled = state.pollSlow && state.pollFails > 6;
    }
    var drop = el["imp-drop"];
    if (drop) {
      var off = !caps.local_import;
      drop.classList.toggle("is-off", off);
      drop.setAttribute("aria-disabled", off ? "true" : "false");
    }
    renderDropText();
    var input = el["imp-file-input"];
    if (input) input.disabled = !caps.local_import;
    var scanBtn = el["imp-scan-btn"];
    if (scanBtn) scanBtn.disabled = !scanAvailable() || state.busy || jobActive;
  }

  /* 拖拽区文案跟着能力走：不可用时不能还写着「点选文件」——
     那是个点了没反应的可操作暗示，比留白更糟。 */
  function renderDropText() {
    var main = el["imp-drop-main"];
    var sub = el["imp-drop-sub"];
    if (!main || !sub) return;
    var caps = state.caps;
    if (!caps) {
      main.textContent = "把视频拖到这里";
      sub.textContent = "正在检查本地导入接口…";
      return;
    }
    if (!caps.local_import) {
      main.textContent = "本地导入待后端上线";
      sub.textContent = caps.netError
        ? "接口状态未知（探测失败），恢复后重开弹窗会自动重试"
        : "接口就绪后，拖拽与点选会自动可用";
      return;
    }
    main.textContent = "把视频拖到这里";
    sub.innerHTML = '或 <span class="imp-drop-link">点选文件</span> · 支持多选（mp4 / mov / mkv …）';
  }

  function renderProgress() {
    var box = el["imp-progress"];
    if (!box) return;
    var job = state.job;
    if (!state.phase) {
      box.hidden = true;
      box.removeAttribute("data-tone");
      if (el["imp-fail"]) el["imp-fail"].hidden = true;
      return;
    }
    box.hidden = false;

    var pct = 0;
    var title = "";
    var meta = "";
    var tone = "";

    if (state.phase === "upload") {
      pct = Math.max(0, Math.min(100, Math.round(state.uploadPct)));
      title = "正在上传 " + state.files.length + " 个文件";
      meta = '<span>已传 <b>' + pct + "%</b> · 共 " + esc(fmtTotalSize(state.files)) + "</span>";
    } else if (state.phase === "scan") {
      pct = 0;
      title = "正在提交目录扫描…";
      meta = "<span>等待服务端接收扫描任务</span>";
    } else if (job) {
      var total = num(job.total);
      var done = num(job.done);
      var skipped = num(job.skipped);
      var failed = num(job.failed);
      var settled = Math.min(total || (done + failed + skipped), done + failed + skipped);
      var consumer = consumerState(state.caps);
      var stage = stageLabel(job);
      var jobActive = !isTerminal(job.status);
      /* 进度条只在「真的有人在做」时才有意义：
         pending（还没被认领）或本机没有处理腿时，哪怕入队阶段就跳过了几条，
         也不能把条子画到 50% —— 那是假进度。跳过的条数交给下面那行 counts 说。 */
      var reallyWorking = job.status !== "pending" && consumer !== "off";
      pct = total > 0 && reallyWorking ? Math.round((settled / total) * 100) : 0;
      title = STATUS_LABEL[job.status] || ("状态：" + job.status);
      /* 真实阶段：后端回报了才说；没回报就维持状态词，绝不编一个「正在切镜」出来 */
      if (job.status === "running" && stage) title = stage;
      if (job.status === "pending" && consumer === "off") title = "已入队 · 等待处理腿启动";
      tone = job.status === "failed" || job.status === "partially_done" ? "bad" : "";
      var bits = [];
      if (total > 0) {
        bits.push("<span>已完成 <b>" + done + "</b> / " + total +
          (skipped > 0 ? "（跳过 " + skipped + "）" : "") + "</span>");
      } else {
        bits.push("<span>后端未回报条目总数</span>");
      }
      if (failed > 0) bits.push('<span>失败 <b>' + failed + "</b></span>");
      if (stage && jobActive && job.status !== "pending") {
        bits.push("<span>当前阶段：" + esc(stage) + "</span>");
      }
      if (job.status === "pending") {
        if (consumer === "off") {
          /* 后端自己说没人消费 —— 直接讲结论，不装作马上会开始 */
          bits.push("<span>本机没有可用的处理进程，任务停在队列里（不是正在处理）</span>");
        } else if (state.pollSlow && jobActive) {
          bits.push("<span>已等待 " + esc(waitedText()) + "，仍未被 worker 认领</span>");
        } else {
          bits.push("<span>排队中，尚未开始处理</span>");
        }
      }
      if (state.pollSlow && jobActive && job.status === "running") {
        bits.push("<span>已 " + esc(waitedText()) + " 没有新进展，已降频跟踪</span>");
      }
      if (state.cancelPending) bits.push("<span>已发出取消请求，等待后端确认</span>");
      if (state.pollFails > 1) bits.push("<span>进度轮询失败 " + state.pollFails + " 次，正在重试</span>");
      meta = bits.join("");
      if (job.error_reason) {
        meta += '<span title="' + esc(job.error_reason) + '">原因：' + esc(job.error_reason) + "</span>";
      }
    }

    if (el["imp-progress-title"]) el["imp-progress-title"].textContent = title;
    if (el["imp-progress-pct"]) el["imp-progress-pct"].textContent = pct + "%";
    if (el["imp-bar-fill"]) el["imp-bar-fill"].style.width = pct + "%";
    if (el["imp-progress-meta"]) el["imp-progress-meta"].innerHTML = meta;
    if (tone) box.setAttribute("data-tone", tone);
    else box.removeAttribute("data-tone");

    renderFail();
    syncButtons();
  }

  function renderFail() {
    var box = el["imp-fail"];
    var list = el["imp-fail-list"];
    if (!box || !list) return;
    var job = state.job;
    var failed = job ? num(job.failed) : 0;
    if (!failed) {
      box.hidden = true;
      list.innerHTML = "";
      return;
    }
    box.hidden = false;
    box.open = !!state.failOpen;
    if (el["imp-fail-summary"]) {
      el["imp-fail-summary"].textContent = "失败 " + failed + " 项 · 展开看原因";
    }
    if (!state.failOpen) {
      list.innerHTML = "";
      return;
    }
    if (state.log.loading) {
      list.innerHTML = '<li class="imp-fail-empty">正在读取失败原因…</li>';
      return;
    }
    if (state.log.error) {
      list.innerHTML = '<li class="imp-fail-empty">失败原因读取失败：' +
        esc(state.log.error) + "</li>";
      return;
    }
    var rows = "";
    if (job.error_reason) {
      rows += '<li class="imp-fail-row">' + esc(job.error_reason) + "</li>";
    }
    for (var i = 0; i < state.log.lines.length; i++) {
      var ln = state.log.lines[i];
      rows += '<li class="imp-fail-row">' +
        (ln.level ? "<b>" + esc(ln.level.toUpperCase()) + "</b> " : "") + esc(ln.text) + "</li>";
    }
    if (!rows) {
      list.innerHTML = '<li class="imp-fail-empty">后端只回了失败计数，没有返回条目明细</li>';
      return;
    }
    list.innerHTML = rows;
  }

  function ensureFailLog() {
    var job = state.job;
    if (!job || !num(job.failed)) return;
    var sig = String(job.id) + ":" + num(job.failed);
    if (state.log.sig === sig) return;
    state.log = { sig: sig, loading: true, lines: [], error: "" };
    renderFail();
    fetch(JOB_URL + encodeURIComponent(job.id) + "/log", {
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" }
    })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (data) {
        var raw = data && (data.lines || data.entries || data.log || data.items);
        var lines = [];
        if (Array.isArray(raw)) {
          for (var i = 0; i < raw.length; i++) {
            var it = raw[i];
            if (it == null) continue;
            if (typeof it === "string") {
              if (it.trim()) lines.push({ level: "", text: it });
              continue;
            }
            var text = String(it.text || it.message || it.msg || it.error_reason || "");
            if (!text) continue;
            lines.push({ level: String(it.level || it.kind || it.status || ""), text: text });
          }
        } else if (typeof raw === "string") {
          var parts = raw.split("\n");
          for (var p = 0; p < parts.length; p++) {
            if (parts[p].trim()) lines.push({ level: "", text: parts[p] });
          }
        }
        var bad = [];
        for (var q = 0; q < lines.length; q++) {
          if (/err|fail|bad/i.test(lines[q].level)) bad.push(lines[q]);
        }
        state.log = {
          sig: sig, loading: false, error: "",
          lines: (bad.length ? bad : lines).slice(0, 12)
        };
        renderFail();
      })
      .catch(function (err) {
        state.log = { sig: sig, loading: false, lines: [], error: err && err.message ? err.message : "未知错误" };
        renderFail();
      });
  }

  /* ---------------------------------------------------------------- 上传 */
  function startUpload() {
    var caps = state.caps;
    if (!caps || !caps.local_import || state.busy || !state.files.length) return;
    var fd = new FormData();
    for (var i = 0; i < state.files.length; i++) {
      fd.append("files[]", state.files[i].file, state.files[i].name);
    }
    state.busy = true;
    state.phase = "upload";
    state.uploadPct = 0;
    state.pollFails = 0;
    state.pollSlow = false;
    state.stallCount = 0;
    state.lastSig = "";
    state.jobSince = 0;
    state.cancelPending = false;
    state.job = null;
    state.log = { sig: "", loading: false, lines: [], error: "" };
    setNotice(null, null, null);
    renderProgress();
    syncButtons();

    var xhr = new XMLHttpRequest();
    state.xhr = xhr;
    xhr.open("POST", UPLOAD_URL, true);
    xhr.responseType = "json";
    xhr.upload.onprogress = function (e) {
      if (!e || !e.lengthComputable || !e.total) return;
      state.uploadPct = Math.min(100, Math.round((e.loaded / e.total) * 100));
      renderProgress();
    };
    xhr.onload = function () {
      state.xhr = null;
      var body = xhr.response;
      if (typeof body === "string") {
        try { body = JSON.parse(body); } catch (err) { body = null; }
      }
      if (xhr.status === 200 || xhr.status === 202) {
        var jobId = body && (body.job_id != null ? body.job_id : body.id);
        if (jobId == null) {
          uploadFailed("上传接口返回里没有 job_id，无法跟踪进度（后端契约：202 {job_id,total_items}）");
          return;
        }
        state.files = [];
        renderFiles();
        state.busy = false;
        state.phase = "job";
        state.jobSince = Date.now();
        state.job = {
          id: jobId,
          status: String(body.status || "pending"),
          total: num(body.total_items),
          done: 0,
          failed: 0,
          skipped: 0,
          stage: String(body.stage || "").toLowerCase(),
          error_reason: ""
        };
        renderProgress();
        startPolling();
        return;
      }
      uploadFailed(httpErrText(xhr.status, body));
    };
    xhr.onerror = function () {
      state.xhr = null;
      uploadFailed("网络错误：上传请求没有到达服务端");
    };
    xhr.onabort = function () {
      state.xhr = null;
      state.busy = false;
      state.phase = "";
      state.uploadPct = 0;
      setNotice("info", "已取消上传", "文件没有被提交，已选清单仍然保留。");
      renderProgress();
      syncButtons();
    };
    xhr.send(fd);
  }

  function uploadFailed(msg) {
    state.busy = false;
    state.phase = "";
    state.uploadPct = 0;
    setNotice("bad", "导入失败", msg);
    renderProgress();
    syncButtons();
  }

  /* -------------------------------------------------------------- 目录扫描 */
  function startScan() {
    var path = el["imp-scan-input"] ? el["imp-scan-input"].value.trim() : "";
    if (!scanAvailable()) return;
    if (state.busy) return;
    if (!path) {
      setNotice("bad", "请填写服务端目录路径", "例如 /mnt/data/incoming（面板所在机器上的绝对路径）。");
      if (el["imp-scan-input"]) el["imp-scan-input"].focus();
      return;
    }
    var payload = { path: path, recursive: !!(el["imp-scan-recursive"] && el["imp-scan-recursive"].checked) };
    state.busy = true;
    state.phase = "scan";
    state.pollFails = 0;
    state.pollSlow = false;
    state.stallCount = 0;
    state.lastSig = "";
    state.jobSince = 0;
    state.cancelPending = false;
    state.job = null;
    setNotice(null, null, null);
    renderProgress();
    syncButtons();

    fetch(SCAN_URL, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(payload)
    })
      .then(function (r) {
        return readJson(r).then(function (body) {
          if (r.status !== 200 && r.status !== 202) {
            throw new Error(httpErrText(r.status, body));
          }
          return body || {};
        });
      })
      .then(function (body) {
        var jobId = body.job_id != null ? body.job_id : body.id;
        if (jobId == null) {
          throw new Error("扫描接口返回里没有 job_id，无法跟踪进度（后端契约：202 {job_id,total_items}）");
        }
        state.busy = false;
        state.phase = "job";
        state.jobSince = Date.now();
        state.job = {
          id: jobId,
          status: String(body.status || "pending"),
          total: num(body.total_items),
          done: 0,
          failed: 0,
          skipped: 0,
          stage: String(body.stage || "").toLowerCase(),
          error_reason: ""
        };
        renderProgress();
        startPolling();
      })
      .catch(function (err) {
        state.busy = false;
        state.phase = "";
        var msg = err && err.message ? err.message : "未知错误";
        if (/未上线|404/.test(msg)) {
          renderScan();
          setNotice("warn", "扫描接口待后端上线", "POST /api/import/scan 未就绪，入口已禁用。");
        } else {
          setNotice("bad", "扫描失败", msg);
        }
        renderProgress();
        syncButtons();
      });
  }

  /* ---------------------------------------------------------------- 轮询 */
  function normJob(d) {
    var j = d && d.job ? d.job : (d || {});
    var stage = j.stage || j.current_stage || (j.progress && j.progress.stage) || "";
    return {
      id: j.id != null ? j.id : (j.job_id != null ? j.job_id : null),
      status: String(j.status || "pending").toLowerCase(),
      total: num(j.total_items != null ? j.total_items : j.total),
      done: num(j.done != null ? j.done : j.done_items),
      failed: num(j.failed != null ? j.failed : j.failed_items),
      skipped: num(j.skipped != null ? j.skipped : j.skipped_items),
      /* 后端还没回报阶段时就是空串：文案退回 counts，不编阶段 */
      stage: String(stage || "").toLowerCase(),
      error_reason: j.error_reason ? String(j.error_reason) : ""
    };
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  /* 用当前该用的间隔重建定时器：正常 1.2s，停滞或本机没处理腿时 15s。
     降频不等于放弃 —— 只是不再用假的动作冒充在推进。 */
  function armPoll() {
    stopPolling();
    if (!state.job || state.job.id == null) return;
    var ms = state.pollSlow ? SLOW_POLL_MS : POLL_MS;
    state.pollTimer = setInterval(pollJob, ms);
  }

  function startPolling() {
    stopPolling();
    if (!state.job || state.job.id == null) return;
    state.pollFails = 0;
    state.stallCount = 0;
    state.lastSig = jobSig(state.job);
    if (!state.jobSince) state.jobSince = Date.now();
    /* 后端已经说了没有处理腿：一开始就别按 1.2s 去敲，慢速确认即可 */
    state.pollSlow = consumerState(state.caps) === "off";
    pollJob();
    armPoll();
  }

  /* 手动复查：停滞时给用户一个「现在就问一次」的动作，而不是看着转圈猜 */
  function recheckNow() {
    if (!state.job || state.job.id == null) return;
    state.pollSlow = false;
    state.stallCount = 0;
    renderProgress();
    pollJob();
    armPoll();
  }

  function pollJob() {
    var job = state.job;
    if (!job || job.id == null) {
      stopPolling();
      return;
    }
    var jid = job.id;
    fetch(JOB_URL + encodeURIComponent(jid), {
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" }
    })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (data) {
        if (!state.job || String(state.job.id) !== String(jid)) return;
        var next = normJob(data);
        if (next.id == null) next.id = jid;
        /* 推进判定：状态/计数/阶段任一变过就算在动，否则累计停滞 */
        var sig = jobSig(next);
        if (sig === state.lastSig && !isTerminal(next.status)) {
          state.stallCount += 1;
        } else {
          state.stallCount = 0;
        }
        state.lastSig = sig;
        state.job = next;
        state.pollFails = 0;
        if (isTerminal(next.status)) {
          stopPolling();
          state.cancelPending = false;
          state.phase = "job";
          state.busy = false;
          if (next.status === "done") {
            setNotice("ok", "导入完成", "已入库 " + num(next.done) + " 条素材" +
              (num(next.skipped) ? "，跳过 " + num(next.skipped) + " 条（库里已有）" : "") + "。");
          } else if (next.status === "cancelled") {
            setNotice("info", "已取消", "后端已停止这个导入任务，已入库的部分保留。");
          } else if (next.status === "failed") {
            setNotice("bad", "导入失败", next.error_reason || "后端未给出失败原因，展开下方失败明细。");
          } else {
            setNotice("warn", "部分失败",
              (next.error_reason || "有 " + num(next.failed) + " 条没导进去") + "，展开下方失败明细看原因。");
          }
          renderProgress();
          return;
        }
        /* 没推进够次数就降频并说明，不再无限 1.2s 转圈 */
        if (!state.pollSlow && consumerState(state.caps) !== "off" && state.stallCount >= STALL_POLLS) {
          state.pollSlow = true;
          armPoll();
          setNotice("warn", "队列里还没有动静",
            "这个任务已等待 " + waitedText() + " 仍未被认领。已自动降为每 " +
            Math.round(SLOW_POLL_MS / 1000) + " 秒复查一次（不再一直转圈）；" +
            "worker 起来后会自动接手，也可以点下方「立即复查进度」。");
        }
        renderProgress();
      })
      .catch(function (err) {
        if (!state.job || String(state.job.id) !== String(jid)) return;
        state.pollFails += 1;
        if (state.pollFails > 6) {
          stopPolling();
          setNotice("bad", "进度读取中断",
            "连续 6 次拉取任务状态失败（" + (err && err.message ? err.message : "未知错误") + "）。任务可能还在跑，重开弹窗可继续跟踪。");
        }
        renderProgress();
      });
  }

  function cancelCurrent() {
    if (state.xhr) {
      state.xhr.abort();
      return;
    }
    var job = state.job;
    if (!job || job.id == null || isTerminal(job.status) || state.cancelPending) return;
    state.cancelPending = true;
    renderProgress();
    fetch(JOB_URL + encodeURIComponent(job.id) + "/cancel", {
      method: "POST",
      credentials: "same-origin",
      headers: { Accept: "application/json" }
    })
      .then(function (r) {
        return readJson(r).then(function (body) {
          if (!r.ok) throw new Error(httpErrText(r.status, body));
          return body || {};
        });
      })
      .then(function () {
        if (!state.job) return;
        state.job.status = "cancelled";
        state.cancelPending = false;
        stopPolling();
        setNotice("info", "已取消", "后端已确认取消这个导入任务，已入库的部分保留。");
        renderProgress();
      })
      .catch(function (err) {
        state.cancelPending = false;
        setNotice("bad", "取消失败", err && err.message ? err.message : "未知错误");
        renderProgress();
      });
  }

  /* -------------------------------------------------------------- 事件绑定 */
  var drop = el["imp-drop"];
  var input = el["imp-file-input"];

  if (drop && input) {
    drop.addEventListener("click", function (e) {
      if (e.target === input) return;
      if (!state.caps || !state.caps.local_import) return;
      input.click();
    });
    drop.addEventListener("keydown", function (e) {
      if (e.key !== "Enter" && e.key !== " " && e.key !== "Spacebar") return;
      if (!state.caps || !state.caps.local_import) return;
      e.preventDefault();
      input.click();
    });
    drop.addEventListener("dragover", function (e) {
      if (!state.caps || !state.caps.local_import) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "copy";
      drop.classList.add("is-over");
    });
    drop.addEventListener("dragenter", function (e) {
      if (!state.caps || !state.caps.local_import) return;
      e.preventDefault();
      drop.classList.add("is-over");
    });
    drop.addEventListener("dragleave", function (e) {
      if (e.target !== drop && drop.contains(e.relatedTarget)) return;
      drop.classList.remove("is-over");
    });
    drop.addEventListener("drop", function (e) {
      drop.classList.remove("is-over");
      if (!state.caps || !state.caps.local_import) return;
      e.preventDefault();
      var files = e.dataTransfer && e.dataTransfer.files;
      addFiles(files);
    });
    input.addEventListener("change", function () {
      addFiles(input.files);
      /* 清空 value：同名文件再选一次也要触发 change */
      try { input.value = ""; } catch (err) { /* 极老浏览器忽略 */ }
    });
  }

  if (el["imp-file-list"]) {
    el["imp-file-list"].addEventListener("click", function (e) {
      var t = e.target;
      if (!t || !t.closest) return;
      var btn = t.closest("[data-imp-remove]");
      if (!btn) return;
      removeFile(btn.getAttribute("data-imp-remove"));
    });
  }

  if (el["imp-clear-btn"]) {
    el["imp-clear-btn"].addEventListener("click", function () {
      state.files = [];
      renderFiles();
      syncButtons();
    });
  }

  if (el["imp-start-btn"]) {
    el["imp-start-btn"].addEventListener("click", startUpload);
  }
  if (el["imp-cancel-btn"]) {
    el["imp-cancel-btn"].addEventListener("click", cancelCurrent);
  }
  if (el["imp-scan-btn"]) {
    el["imp-scan-btn"].addEventListener("click", startScan);
  }
  if (el["imp-scan-input"]) {
    el["imp-scan-input"].addEventListener("keydown", function (e) {
      if (e.key === "Enter") {
        e.preventDefault();
        startScan();
      }
    });
  }
  if (el["imp-fail"]) {
    el["imp-fail"].addEventListener("toggle", function () {
      state.failOpen = !!el["imp-fail"].open;
      renderFail();
      if (state.failOpen) ensureFailLog();
    });
  }

  /* 打开导入弹窗：探测能力（整页只探一次，60s 过期）+ 恢复在跑任务的轮询 */
  document.addEventListener("upin:import-open", function () {
    detectCaps(false);
    if (state.job && !isTerminal(state.job.status) && !state.pollTimer) {
      startPolling();
    }
    renderFiles();
    renderProgress();
    syncButtons();
  });

  /* 关窗：停轮询（任务在后端继续跑，重开弹窗会接着显示） */
  document.addEventListener("upin:import-close", function () {
    stopPolling();
  });

  /* 切到「本地文件」tab：如果能力还没探到，补一次（老页面直接点 tab 也不会空白） */
  document.addEventListener("upin:import-tab", function (e) {
    var tab = e && e.detail ? e.detail.tab : "";
    if (tab !== "local") return;
    detectCaps(false);
    renderFiles();
    renderProgress();
    syncButtons();
  });

  /* 首屏只画骨架：不探测（避免未上线端点给每一页刷 404 console error）。
     探测发生在弹窗打开 / 切到本地 tab 时。 */
  /* 测试钩子：单测 / Playwright 直接调 consumerState，不走弹窗。 */
  window.UPIN_CONSUMER_STATE = consumerState;
  renderNotice();
  renderFiles();
  renderScan();
  renderProgress();
  syncButtons();
})();
