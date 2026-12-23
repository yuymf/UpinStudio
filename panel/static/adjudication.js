/**
 * UpinStudio · 广告人工裁决交互逻辑（卡 t_44be9bc4 ②）
 *
 * 遵循静态资源守卫：不含外部 CDN、不含外链、不动态求值字符串。
 * 包含：动作执行（是广告/放行/撤销）、即时 UI 反馈、撤销链路、进度实时更新、列表筛选。
 */
(function () {
  'use strict';

  function toast(msg, isErr) {
    var box = document.getElementById('dv-toast');
    if (!box) {
      alert(msg);
      return;
    }
    box.textContent = msg;
    box.style.borderColor = isErr ? 'var(--bad)' : 'var(--ok)';
    box.removeAttribute('hidden');
    box.classList.add('on');
    clearTimeout(box._timer);
    box._timer = setTimeout(function () {
      box.classList.remove('on');
      box.setAttribute('hidden', '');
    }, 2400);
  }

  function updateProgress(summary) {
    if (!summary) return;
    var doneEl = document.getElementById('adj-done-count');
    var totalEl = document.getElementById('adj-total-count');
    var barEl = document.getElementById('adj-progress-bar');
    var rejEl = document.getElementById('adj-stat-rejected');
    var allowEl = document.getElementById('adj-stat-allowed');
    var pendEl = document.getElementById('adj-stat-pending');

    if (doneEl) doneEl.textContent = summary.adjudicated;
    if (totalEl) totalEl.textContent = summary.total;
    if (rejEl) rejEl.textContent = summary.rejected;
    if (allowEl) allowEl.textContent = summary.allowed;
    if (pendEl) pendEl.textContent = summary.pending;

    if (barEl && summary.total > 0) {
      var pct = Math.min(100, Math.max(0, (summary.adjudicated * 100.0) / summary.total));
      barEl.style.width = pct.toFixed(1) + '%';
    }
  }

  function setRowState(row, stateKey, stateLabel) {
    if (!row) return;
    row.setAttribute('data-state', stateKey);
    row.className = row.className.replace(/\bstate-\w+\b/g, '') + ' state-' + stateKey;

    var tag = row.querySelector('[data-testid="adj-row-state"]');
    if (tag) {
      tag.textContent = stateLabel || stateKey;
      tag.className = tag.className.replace(/\bstate-\w+\b/g, '') + ' state-' + stateKey;
    }

    var undoBtn = row.querySelector('.adj-btn-undo');
    if (undoBtn) {
      if (stateKey === 'pending') {
        undoBtn.setAttribute('hidden', '');
      } else {
        undoBtn.removeAttribute('hidden');
      }
    }
  }

  function handleAction(aid, action, btn) {
    btn.disabled = true;
    var row = document.getElementById('adj-row-' + aid);
    
    var endpoint = '/api/adjudication/' + encodeURIComponent(aid);
    var body = null;
    if (action === 'reject') {
      body = JSON.stringify({ action: 'reject' });
    } else if (action === 'allow') {
      body = JSON.stringify({ action: 'allow' });
    } else if (action === 'undo') {
      body = JSON.stringify({ action: 'undo' });
    }

    fetch(endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: body
    })
      .then(function (res) {
        if (!res.ok) {
          return res.json().then(function (j) {
            throw new Error((j && j.detail) || ('请求失败 (' + res.status + ')'));
          });
        }
        return res.json();
      })
      .then(function (data) {
        btn.disabled = false;
        if (data.ok) {
          setRowState(row, data.state, data.state_label);
          if (data.summary) {
            updateProgress(data.summary);
          }
          if (action === 'reject') {
            toast('已确认资产 #' + aid + ' 为广告，已隔离移出默认检索面。', false);
          } else if (action === 'allow') {
            toast('已放行资产 #' + aid + '，保持在可用主库。', false);
          } else if (action === 'undo') {
            toast('已撤销资产 #' + aid + ' 的裁决记录。', false);
          }
        }
      })
      .catch(function (err) {
        btn.disabled = false;
        toast(err.message, true);
      });
  }

  function initActions() {
    var list = document.getElementById('adj-list');
    if (!list) return;

    list.addEventListener('click', function (e) {
      var target = e.target;
      var btn = target.closest('button[data-action]');
      if (btn) {
        var aid = btn.getAttribute('data-aid');
        var action = btn.getAttribute('data-action');
        if (aid && action) {
          handleAction(aid, action, btn);
        }
        return;
      }

      var copyBtn = target.closest('button[data-copy]');
      if (copyBtn) {
        var text = copyBtn.getAttribute('data-copy');
        if (text) {
          navigator.clipboard.writeText(text).then(function () {
            toast('已复制区间: ' + text, false);
          }).catch(function () {
            toast('复制失败', true);
          });
        }
      }
    });
  }

  function initFilters() {
    var tabs = document.querySelectorAll('.adj-filter-tabs .adj-tab');
    var rows = document.querySelectorAll('#adj-list .adj-item');

    tabs.forEach(function (tab) {
      tab.addEventListener('click', function () {
        tabs.forEach(function (t) {
          t.classList.remove('on');
          t.setAttribute('aria-selected', 'false');
        });
        tab.classList.add('on');
        tab.setAttribute('aria-selected', 'true');

        var filter = tab.getAttribute('data-filter') || 'all';
        rows.forEach(function (row) {
          var state = row.getAttribute('data-state');
          if (filter === 'all') {
            row.style.display = '';
          } else if (filter === 'pending') {
            row.style.display = (state === 'pending' || state === 'machine_hold') ? '' : 'none';
          } else if (filter === 'rejected') {
            row.style.display = (state === 'rejected' || state === 'commercial') ? '' : 'none';
          } else if (filter === 'allowed') {
            row.style.display = (state === 'not_commercial' || state === 'allowed') ? '' : 'none';
          }
        });
      });
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    initActions();
    initFilters();
  });
})();
