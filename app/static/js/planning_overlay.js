/* Logistra Fleet Catalog, Planning Overlay & Day-Start Solver Execution */
(function () {
  'use strict';

  var L = window.Logistra;
  var H = L.H;
  var state = L.state;

  // ── File Upload Labels & Auto-Import Trucks ─────────────────────────────
  function updateImportBadge() {
    var badge = document.getElementById('import-badge-cnt');
    if (!badge) return;
    var hasTruck = !!((document.getElementById('fleet-xlsx-file').files || [])[0] || (state.catalogTypes && state.catalogTypes.length));
    var hasOrder = !!((document.getElementById('orders-xlsx-file').files || [])[0]);
    var cnt = (hasTruck ? 1 : 0) + (hasOrder ? 1 : 0);
    badge.textContent = cnt + '/2';
    badge.hidden = cnt === 0;
  }
  L.updateImportBadge = updateImportBadge;

  function uploadFleetCatalogFile(f) {
    if (!f) return;
    var fd = new FormData();
    fd.append('file', f);
    fetch(L.API_BASE + '/vrp/vehicle-types/import-xlsx', { method: 'POST', body: fd })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.detail) throw new Error(d.detail);
        if (d.ok === false && d.issues && d.issues.length) throw new Error(d.issues[0].message || 'Invalid workbook format');
        var cnt = d.count || 0;
        L.showToast('Loaded ' + cnt + ' vehicle ' + (cnt === 1 ? 'type.' : 'types.'));
        loadFleetCatalog(document.getElementById('fleet-search-q').value.trim());
      })
      .catch(function (err) { L.showToast('Could not import file: ' + err.message, true); });
  }

  document.getElementById('fleet-xlsx-file').addEventListener('change', function () {
    var f = this.files[0];
    document.getElementById('fleet-file-name').textContent = f ? f.name : 'Select VehicleTypes .xlsx';
    updateImportBadge();
    if (f) uploadFleetCatalogFile(f);
  });
  document.getElementById('orders-xlsx-file').addEventListener('change', function () {
    var f = this.files[0];
    document.getElementById('orders-file-name').textContent = f ? f.name : 'Select Orders .xlsx';
    updateImportBadge();
    if (f) L.showToast('Ready to plan orders from ' + f.name + '.');
  });

  // ── Vehicle Specification Modal ((i) Button) ────────────────────────────
  var vInfoModal = document.getElementById('modal-vehicle-info');
  document.getElementById('btn-close-vinfo').addEventListener('click', function () { vInfoModal.classList.remove('open'); });
  document.getElementById('btn-ok-vinfo').addEventListener('click', function () { vInfoModal.classList.remove('open'); });

  function openVehicleSpecModal(t) {
    document.getElementById('vinfo-title').textContent = t.type_id + (t.name ? ' — ' + t.name : '');
    document.getElementById('vinfo-sub').textContent = 'Default Depot: ' + (t.default_depot_id || '--') + ' · Shift: ' + (t.default_shift_start || '07:00') + ' - ' + (t.default_shift_end || '19:00');
    var feats = (t.features || []).map(function (f) { return '<span class="badge badge-pickup">' + H.escapeHtml(H.formatFeatureLabel(f)) + '</span>'; }).join(' ') || '<span class="badge badge-neutral">Standard</span>';
    document.getElementById('vinfo-body').innerHTML =
      '<div class="form-grid-3">' +
      '<div class="form-group-box"><span class="field-label">Max Weight</span><strong class="tabular" style="font-size:16px;">' + (t.cap_weight_kg || 0) + ' kg</strong></div>' +
      '<div class="form-group-box"><span class="field-label">Max Volume</span><strong class="tabular" style="font-size:16px;">' + (t.cap_volume_m3 || 0) + ' m&sup3;</strong></div>' +
      '<div class="form-group-box"><span class="field-label">Total Owned</span><strong class="tabular" style="font-size:16px;">' + ((t.total_owned_count !== undefined ? t.total_owned_count : t.total_owned) || 1) + ' units</strong></div>' +
      '</div>' +
      '<div class="form-grid-3">' +
      '<div class="form-group-box"><span class="field-label">Pallets / Units</span><strong class="tabular">' + (t.cap_pallets || 0) + ' pal / ' + (t.cap_units || 0) + ' u</strong></div>' +
      '<div class="form-group-box"><span class="field-label">Fixed / km / hr</span><strong class="tabular">$' + (t.fixed_cost || 0) + ' / $' + (t.cost_per_km || 0) + ' / $' + (t.cost_per_hour || 0) + '</strong></div>' +
      '<div class="form-group-box"><span class="field-label">Max Distance</span><strong class="tabular">' + (t.max_distance_km || 0) + ' km</strong></div>' +
      '</div>' +
      '<div class="form-group-box"><span class="field-label">Capabilities &amp; Features</span><div style="display:flex;gap:6px;flex-wrap:wrap;">' + feats + '</div></div>' +
      (t.notes ? '<div style="font-size:12px;color:var(--text-2);">Notes: ' + H.escapeHtml(t.notes) + '</div>' : '');
    vInfoModal.classList.add('open');
  }

  function updateActiveVehicleBadge() {
    var total = 0;
    state.catalogTypes.forEach(function (t) {
      var owned = t.total_owned_count !== undefined ? t.total_owned_count : (t.total_owned !== undefined ? t.total_owned : 1);
      total += (state.selectedCounts[t.type_id] !== undefined ? state.selectedCounts[t.type_id] : owned);
    });
    document.getElementById('fleet-active-count').textContent = total + ' active';
  }

  function loadFleetCatalog(q) {
    var url = L.API_BASE + '/vrp/vehicle-types' + (q ? '?q=' + encodeURIComponent(q) : '');
    fetch(url).then(function (r) { return r.json(); }).then(function (data) {
      state.catalogTypes = data.items || [];
      if (!q) state.allCatalogTypes = state.catalogTypes.slice();
      renderFleetCatalog();
      updateActiveVehicleBadge();
      updateImportBadge();
    }).catch(function () { });
  }
  L.loadFleetCatalog = loadFleetCatalog;

  function renderFleetCatalog() {
    var box = document.getElementById('fleet-catalog-list');
    if (!state.catalogTypes.length) {
      box.innerHTML = '<span style="font-size:12px;color:var(--text-3);">No vehicle types loaded.</span>';
      return;
    }
    box.innerHTML = state.catalogTypes.map(function (t) {
      var owned = t.total_owned_count !== undefined ? t.total_owned_count : (t.total_owned !== undefined ? t.total_owned : 1);
      var cnt = state.selectedCounts[t.type_id] !== undefined ? state.selectedCounts[t.type_id] : owned;
      var tip = t.type_id + (t.name ? ' — ' + t.name : '') + ' · Max ' + (t.cap_weight_kg || 0) + ' kg / ' + (t.cap_volume_m3 || 0) + ' m³ · Depot ' + (t.default_depot_id || '--') + ' · Click for full specs';
      return '<div class="fleet-type-chip">' +
        '<span class="tabular">' + H.escapeHtml(t.type_id) + '</span>' +
        '<button type="button" class="info-btn info-tip-btn" data-type-id="' + H.escapeHtml(t.type_id) + '" data-tip="' + H.escapeHtml(tip) + '" aria-label="View vehicle specifications">' +
        '<img src="/info.png?v=1" alt="Info" class="info-png-icon" width="14" height="14" />' +
        '</button>' +
        '<input type="number" min="0" max="200" value="' + cnt + '" data-type-id="' + H.escapeHtml(t.type_id) + '" ' +
        'class="input tabular fleet-cnt-input" style="width:48px;padding:2px 4px;text-align:center;font-size:11.5px;" />' +
        '</div>';
    }).join('');

    box.querySelectorAll('.info-btn').forEach(function (btn) {
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        var tid = btn.getAttribute('data-type-id');
        var t = state.catalogTypes.find(function (x) { return x.type_id === tid; });
        if (t) openVehicleSpecModal(t);
      });
    });

    box.querySelectorAll('.fleet-cnt-input').forEach(function (inp) {
      inp.addEventListener('change', function () {
        var mx = parseInt(inp.getAttribute('max') || '200', 10);
        var val = Math.max(0, Math.min(mx, parseInt(inp.value || '0', 10)));
        inp.value = val;
        state.selectedCounts[inp.getAttribute('data-type-id')] = val;
        updateActiveVehicleBadge();
      });
    });
  }

  var fleetSearchTimer = null;
  document.getElementById('fleet-search-q').addEventListener('input', function (e) {
    clearTimeout(fleetSearchTimer);
    fleetSearchTimer = setTimeout(function () { loadFleetCatalog(e.target.value.trim()); }, 200);
  });

  // ── Planning Overlay (4-Step Dynamic Live Stepper) ─────────────────────
  var _planOverlayTimer = null;
  var _planOverlayStart = 0;
  var _planOverlayEstMs = 5000;
  L.planAbortController = null;
  L.planCancelled = false;

  var STEPPER_CHECK_SVG = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>';

  function _activeFleetUnitCount() {
    var total = 0;
    (state.catalogTypes || []).forEach(function (t) {
      var owned = t.total_owned_count !== undefined ? t.total_owned_count : (t.total_owned !== undefined ? t.total_owned : 1);
      total += (state.selectedCounts[t.type_id] !== undefined ? state.selectedCounts[t.type_id] : owned);
    });
    return total;
  }

  function _renderPlanningStepper(pct, complete) {
    var stepSub = document.getElementById('load-step-balance');
    var vehCnt = _activeFleetUnitCount();
    if (stepSub) {
      stepSub.textContent = vehCnt > 0
        ? ('Balancing cargo loads across ' + vehCnt + ' active vehicles...')
        : 'Balancing cargo loads across active vehicles...';
    }
    var activeIdx = pct < 25 ? 0 : (pct < 55 ? 1 : (pct < 85 ? 2 : 3));
    var rows = document.querySelectorAll('#planning-stepper .load-step');
    var activeLabel = '';
    rows.forEach(function (row) {
      var idx = parseInt(row.getAttribute('data-step') || '0', 10);
      var iconEl = row.querySelector('.step-icon');
      var lblEl = row.querySelector('.step-label');
      var isDone = complete || idx < activeIdx;
      var isActive = !complete && idx === activeIdx;
      row.classList.toggle('is-done', isDone);
      row.classList.toggle('is-active', isActive);
      if (iconEl) iconEl.innerHTML = isDone ? STEPPER_CHECK_SVG : '';
      if (isActive && lblEl) activeLabel = lblEl.textContent;
    });
    var phaseEl = document.getElementById('planning-phase-label');
    if (phaseEl) {
      phaseEl.textContent = complete ? 'Routes locked and ready for dispatch.' : (activeLabel || 'Building optimal Seattle–Tacoma dispatch routes');
    }
  }

  L.showPlanningOverlay = function (estimatedMs) {
    _planOverlayStart = performance.now();
    _planOverlayEstMs = estimatedMs || 5000;

    var overlay = document.getElementById('planning-overlay');
    var fill = document.getElementById('planning-bar-fill');
    var pctEl = document.getElementById('planning-pct');
    var etaEl = document.getElementById('planning-eta');

    overlay.classList.add('active');
    fill.style.width = '0%';
    pctEl.textContent = '0%';
    etaEl.textContent = 'Estimating\u2026';
    _renderPlanningStepper(0, false);

    _planOverlayTimer = setInterval(function () {
      var elapsed = performance.now() - _planOverlayStart;
      var ratio = Math.min(elapsed / _planOverlayEstMs, 1.0);
      var eased = 1 - Math.pow(1 - ratio, 2.6);
      var displayPct = Math.min(Math.round(eased * 96), 96);

      fill.style.width = displayPct + '%';
      pctEl.textContent = displayPct + '%';
      _renderPlanningStepper(displayPct, false);

      var remainMs = Math.max(0, _planOverlayEstMs - elapsed);
      etaEl.textContent = remainMs < 1000 ? 'Almost done\u2026' : ('Est. ' + Math.ceil(remainMs / 1000) + 's remaining');
    }, 120);
  };

  L.completePlanningOverlay = function (callback) {
    clearInterval(_planOverlayTimer);
    var fill = document.getElementById('planning-bar-fill');
    var pctEl = document.getElementById('planning-pct');
    var etaEl = document.getElementById('planning-eta');

    fill.style.width = '100%';
    pctEl.textContent = '100%';
    etaEl.textContent = 'Routes ready!';
    _renderPlanningStepper(100, true);

    setTimeout(function () {
      document.getElementById('planning-overlay').classList.remove('active');
      if (callback) callback();
    }, 420);
  };

  L.hidePlanningOverlay = function () {
    clearInterval(_planOverlayTimer);
    _planOverlayTimer = null;
    var overlay = document.getElementById('planning-overlay');
    var fill = document.getElementById('planning-bar-fill');
    var pctEl = document.getElementById('planning-pct');
    var phaseEl = document.getElementById('planning-phase-label');
    var etaEl = document.getElementById('planning-eta');
    if (overlay) overlay.classList.remove('active');
    if (fill) fill.style.width = '0%';
    if (pctEl) pctEl.textContent = '0%';
    if (phaseEl) phaseEl.textContent = '';
    if (etaEl) etaEl.textContent = '';
  };

  document.getElementById('btn-cancel-plan').addEventListener('click', function () {
    L.planCancelled = true;
    if (L.planAbortController) {
      try { L.planAbortController.abort(); } catch (e) {}
      L.planAbortController = null;
    }
    L.hidePlanningOverlay();
    var btn = document.getElementById('btn-run-plan');
    if (btn) { btn.disabled = false; L.setBtnLabel(btn, 'Run Planning'); }
    var btnApply = document.getElementById('btn-pending-apply');
    if (btnApply) { btnApply.disabled = false; btnApply.textContent = 'Apply & Re-plan'; }
    L.showToast('Planning stopped.');
  });

  function estimatePlanMs(fileBytes) {
    var kb = fileBytes / 1024;
    return Math.min(Math.max(kb * 25, 2000), 25000);
  }

  // ── Planning Execution ──────────────────────────────────────────────────
  document.getElementById('btn-run-plan').addEventListener('click', function () {
    var f = document.getElementById('orders-xlsx-file').files[0];
    if (!f) { L.showToast('Please import an Orders List (.xlsx) before running planning.', true); return; }
    if (!state.catalogTypes || state.catalogTypes.length === 0) {
      L.showToast('No trucks available yet. Please import Vehicle Types (.xlsx) first.', true);
      return;
    }
    var btn = this;
    btn.disabled = true; L.setBtnLabel(btn, 'Solving\u2026');

    if (L.planAbortController) {
      try { L.planAbortController.abort(); } catch (e) {}
    }
    L.planCancelled = false;
    L.planAbortController = typeof AbortController !== 'undefined' ? new AbortController() : null;

    var budgetS = parseFloat((document.getElementById('inp-opt-budget') && document.getElementById('inp-opt-budget').value) || '60');
    var estMs = Math.max(estimatePlanMs(f.size), budgetS * 1000);
    L.showPlanningOverlay(estMs);

    var fd = new FormData();
    fd.append('file', f);
    fd.append('use_catalog_fleet', 'true');
    fd.append('off_overrides_json', JSON.stringify(H.buildOffOverrides(state.catalogTypes, state.selectedCounts)));
    fd.append('current_time', document.getElementById('inp-current-time').value.trim() || '07:00');
    fd.append('time_to_wait_min', document.getElementById('inp-wait-min').value || '15');
    fd.append('time_limit_s', String(budgetS));
    fd.append('alns_max_iterations', '50000');
    fd.append('num_starts', '4');

    var fetchOpts = { method: 'POST', body: fd };
    if (L.planAbortController) fetchOpts.signal = L.planAbortController.signal;

    fetch(L.API_BASE + '/vrp/plan/day-start', fetchOpts)
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || 'Error'); return j; }); })
      .then(function (data) {
        if (L.planCancelled) return;
        if (data.ok === false) {
          throw new Error((data.issues && data.issues[0]) ? data.issues[0].message : 'Invalid XLSX');
        }
        L.completePlanningOverlay(function () {
          if (L.planCancelled) return;
          state.sessionId = data.session_id;
          state.geoCache = {};
          state.pendingChanges = [];
          state.selectedVehicleId = (data.routes && data.routes[0]) ? data.routes[0].vehicle_id : null;
          state.selectedOrderId = null;

          ['btn-retry-deferred', 'btn-reoptimize', 'btn-reoptimize-preshift', 'btn-end-of-day', 'btn-open-urgent-modal', 'btn-add-order', 'btn-stage-add-order', 'btn-export-backlog', 'btn-export-updated-orders', 'btn-open-map-popup', 'btn-toggle-route-sidebar', 'btn-sim-toggle'].forEach(function (id) {
            var el = document.getElementById(id);
            if (el) el.disabled = false;
          });
          L.applyPlanUpdate(data);
          if (L.renderPendingTray) L.renderPendingTray();
          var msVal = data.solve_ms || 0;
          var timeLabel = msVal >= 1000 ? (msVal / 1000).toFixed(1) + 's' : (msVal + ' ms');
          L.showToast('Scheduled ' + data.summary.served_orders + ' of ' + data.summary.total_orders + ' orders in ' + timeLabel + '.');
        });
      })
      .catch(function (err) {
        if (L.planCancelled || (err && err.name === 'AbortError')) return;
        L.hidePlanningOverlay();
        L.showToast('Could not complete planning: ' + err.message, true);
      })
      .finally(function () {
        L.planAbortController = null;
        btn.disabled = false;
        L.setBtnLabel(btn, 'Run Planning');
      });
  });

  loadFleetCatalog('');
})();
