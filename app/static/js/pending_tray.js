/* Logistra Pending Changes Floating Tray, Shadcn Popover, Batch Apply & Manual Re-optimize */
(function () {
  'use strict';

  var L = window.Logistra;
  var H = L.H;
  var state = L.state;

  L.getPendingChangeForOrder = function (orderId) {
    return (state.pendingChanges || []).find(function (c) { return c.order_id === orderId; }) || null;
  };

  L.renderPendingTray = function () {
    var tray = document.getElementById('pending-tray');
    var pop = document.getElementById('pending-popover');
    var badge = document.getElementById('pending-count-badge');
    var txt = document.getElementById('pending-pill-text');
    var list = document.getElementById('pending-popover-list');
    if (!tray || !badge || !txt || !list) return;

    var items = state.pendingChanges || [];
    var cnt = items.length;
    tray.classList.toggle('open', cnt > 0);
    tray.setAttribute('aria-hidden', cnt > 0 ? 'false' : 'true');
    badge.textContent = String(cnt);
    txt.textContent = cnt === 1 ? 'pending change' : 'pending changes';

    if (cnt === 0) {
      if (pop) pop.classList.remove('open');
      list.innerHTML = '';
      return;
    }

    var modeLive = document.getElementById('btn-mode-live');
    var modePre = document.getElementById('btn-mode-preshift');
    if (modeLive) modeLive.classList.toggle('active', state.replanMode !== 'pre_shift');
    if (modePre) modePre.classList.toggle('active', state.replanMode === 'pre_shift');

    list.innerHTML = items.map(function (it) {
      var badgeLabel = it.type === 'delete' ? 'DELETE' : (it.type === 'add' ? 'ADD' : 'EDIT');
      return '<div class="pending-item-row">' +
        '<div class="pending-item-main">' +
        '<span class="pending-type-badge ' + it.type + '">' + badgeLabel + '</span>' +
        '<div class="pending-item-info">' +
        '<div class="pending-item-id tabular">' + H.escapeHtml(it.order_id) + '</div>' +
        '<div class="pending-item-desc">' + H.escapeHtml(it.summary || '') + '</div>' +
        '</div></div>' +
        '<button type="button" class="pending-item-remove" data-remove-oid="' + H.escapeHtml(it.order_id) + '" title="Remove change" aria-label="Remove change">&#10005;</button>' +
        '</div>';
    }).join('');

    list.querySelectorAll('.pending-item-remove').forEach(function (btn) {
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        L.removePendingChange(btn.getAttribute('data-remove-oid'));
      });
    });
  };

  L.stagePendingChange = function (item) {
    state.pendingChanges = (state.pendingChanges || []).filter(function (c) { return c.order_id !== item.order_id; });
    state.pendingChanges.push(item);
    var k = String(item.order_id || '').trim().toUpperCase();
    if (k) {
      if (item.type === 'delete') state.orderIdSet.delete(k);
      else if (item.type === 'add') state.orderIdSet.add(k);
    }
    L.renderPendingTray();
    if (L.renderTruckStage) L.renderTruckStage();
  };

  L.removePendingChange = function (orderId) {
    var removed = (state.pendingChanges || []).find(function (c) { return c.order_id === orderId; });
    state.pendingChanges = (state.pendingChanges || []).filter(function (c) { return c.order_id !== orderId; });
    if (removed && removed.order_id) {
      var k = String(removed.order_id).trim().toUpperCase();
      if (removed.type === 'add') state.orderIdSet.delete(k);
      else if (removed.type === 'delete') state.orderIdSet.add(k);
    }
    L.renderPendingTray();
    if (L.renderTruckStage) L.renderTruckStage();
  };

  L.discardPendingChanges = function () {
    state.pendingChanges = [];
    L.syncOrderIdSet(state.plan);
    L.renderPendingTray();
    if (L.renderTruckStage) L.renderTruckStage();
    L.showToast('Pending changes discarded.');
  };

  var btnPendingReview = document.getElementById('btn-pending-review');
  var pendingPopover = document.getElementById('pending-popover');
  if (btnPendingReview && pendingPopover) {
    btnPendingReview.addEventListener('click', function (e) {
      e.stopPropagation();
      pendingPopover.classList.toggle('open');
    });
    pendingPopover.addEventListener('click', function (e) { e.stopPropagation(); });
    document.addEventListener('click', function () { pendingPopover.classList.remove('open'); });
  }
  var btnModeLive = document.getElementById('btn-mode-live');
  var btnModePre = document.getElementById('btn-mode-preshift');
  if (btnModeLive) btnModeLive.addEventListener('click', function () { state.replanMode = 'live_freeze'; L.renderPendingTray(); });
  if (btnModePre) btnModePre.addEventListener('click', function () { state.replanMode = 'pre_shift'; L.renderPendingTray(); });

  var btnPendingDiscard = document.getElementById('btn-pending-discard');
  if (btnPendingDiscard) btnPendingDiscard.addEventListener('click', L.discardPendingChanges);

  var btnPendingApply = document.getElementById('btn-pending-apply');
  if (btnPendingApply) {
    btnPendingApply.addEventListener('click', function (e) {
      e.stopPropagation();
      if (!state.sessionId || !(state.pendingChanges || []).length) return;
      if (pendingPopover) pendingPopover.classList.remove('open');
      var edits = [], deletes = [], adds = [];
      state.pendingChanges.forEach(function (c) {
        if (c.type === 'delete') deletes.push(c.order_id);
        else if (c.type === 'edit') edits.push(c.payload);
        else if (c.type === 'add') adds.push(c.payload);
      });
      var ct = document.getElementById('inp-current-time').value.trim() || '07:00';
      var btn = btnPendingApply;
      btn.disabled = true;
      btn.textContent = 'Re-planning\u2026';

      if (L.planAbortController) {
        try { L.planAbortController.abort(); } catch (err) {}
      }
      L.planCancelled = false;
      L.planAbortController = typeof AbortController !== 'undefined' ? new AbortController() : null;
      L.showPlanningOverlay(15000);

      var fetchOpts = {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          edits: edits,
          deletes: deletes,
          adds: adds,
          mode: state.replanMode || 'live_freeze',
          current_time: ct,
          time_limit_s: 15.0
        })
      };
      if (L.planAbortController) fetchOpts.signal = L.planAbortController.signal;

      fetch(L.API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/orders/batch-update', fetchOpts)
        .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || 'Batch update failed'); return j; }); })
        .then(function (res) {
          if (L.planCancelled) return;
          if (!res || !res.ok) throw new Error((res && res.detail) || 'Batch update failed');
          L.completePlanningOverlay(function () {
            if (L.planCancelled) return;
            state.pendingChanges = [];
            L.renderPendingTray();
            if (res.plan) L.applyPlanUpdate(res.plan);
            var ap = res.applied || {};
            var totalApplied = (ap.edits || []).length + (ap.deletes || []).length + (ap.adds || []).length;
            var lockedCnt = (res.skipped_locked || []).length;
            var sec = res.solve_ms ? (res.solve_ms / 1000).toFixed(1) + 's' : 'done';
            var msg = 'Applied ' + totalApplied + (totalApplied === 1 ? ' change' : ' changes') + ' & re-planned in ' + sec + '.';
            if (lockedCnt > 0) msg += ' (' + lockedCnt + ' locked by 30m freeze — use Pre-shift Full to override.)';
            L.showToast(msg, (res.errors || []).length > 0);
          });
        })
        .catch(function (err) {
          if (L.planCancelled || (err && err.name === 'AbortError')) return;
          L.hidePlanningOverlay();
          L.showToast('Could not apply changes: ' + (err && err.message ? err.message : 'error'), true);
        })
        .finally(function () {
          L.planAbortController = null;
          btn.disabled = false;
          btn.textContent = 'Apply & Re-plan';
        });
    });
  }

  document.getElementById('btn-retry-deferred').addEventListener('click', function () {
    if (!state.sessionId) return;
    var ct = document.getElementById('inp-current-time').value.trim() || '07:00';
    fetch(L.API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/deferred/retry-due?current_time=' + encodeURIComponent(ct), { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        var retried = res.retried_count || 0;
        var accepted = (res.accepted_ids || []).length;
        L.showToast(retried === 0 ? 'No deferred orders are ready to retry yet.' : ('Checked ' + retried + ' waiting ' + (retried === 1 ? 'order' : 'orders') + ': ' + accepted + ' scheduled.'));
        if (res.plan) L.applyPlanUpdate(res.plan);
      });
  });

  function _runManualReoptimize(url, estMs, doneMsgFn) {
    if (!state.sessionId) return;
    if (L.planAbortController) {
      try { L.planAbortController.abort(); } catch (e) {}
    }
    L.planCancelled = false;
    L.planAbortController = typeof AbortController !== 'undefined' ? new AbortController() : null;
    L.showPlanningOverlay(estMs);
    var fetchOpts = { method: 'POST' };
    if (L.planAbortController) fetchOpts.signal = L.planAbortController.signal;

    fetch(url, fetchOpts)
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || 'Re-optimize failed'); return j; }); })
      .then(function (res) {
        if (L.planCancelled) return;
        L.completePlanningOverlay(function () {
          if (L.planCancelled) return;
          if (res && res.routes) L.applyPlanUpdate(res);
          L.showToast(doneMsgFn(res));
        });
      })
      .catch(function (err) {
        if (L.planCancelled || (err && err.name === 'AbortError')) return;
        L.hidePlanningOverlay();
        L.showToast('Could not re-plan: ' + (err && err.message ? err.message : 'error'), true);
      })
      .finally(function () {
        L.planAbortController = null;
      });
  }

  document.getElementById('btn-reoptimize').addEventListener('click', function () {
    if (!state.sessionId) return;
    var ct = document.getElementById('inp-current-time').value.trim() || '07:00';
    _runManualReoptimize(
      L.API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/reoptimize?mode=live_freeze&current_time=' + encodeURIComponent(ct),
      5000,
      function (res) { return 'Routes rebalanced — stops locked until ' + ((res && res.freeze_until) || '--') + '.'; }
    );
  });

  var btnReoptFull = document.getElementById('btn-reoptimize-preshift');
  if (btnReoptFull) {
    btnReoptFull.addEventListener('click', function () {
      if (!state.sessionId) return;
      var ct = document.getElementById('inp-current-time').value.trim() || '07:00';
      _runManualReoptimize(
        L.API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/reoptimize?mode=pre_shift&time_limit_s=15&alns_max_iterations=900&current_time=' + encodeURIComponent(ct),
        15000,
        function () { return 'Full pre-shift re-plan complete.'; }
      );
    });
  }
})();
