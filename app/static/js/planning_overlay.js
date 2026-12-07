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

  // ── Planning Overlay (Shadcn Trace / TodoQueue + Live Backend SSE) ─────
  var _planOverlayTimer = null;
  var _planEventSource = null;
  var _planPollTimer = null;
  var _activeJobId = null;
  var _planOverlayStart = 0;
  var _planOverlayEstMs = 5000;
  var _collapseOverrides = {};
  var _lastTodosState = [];
  var _isStreamingActive = false;
  L.planAbortController = null;
  L.planCancelled = false;

  var ICON_LIST_TODO = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="6" height="6" rx="1"/><path d="m3 17 2 2 4-4"/><path d="M13 6h8"/><path d="M13 12h8"/><path d="M13 18h8"/></svg>';
  var ICON_LIST_CHECKS = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m3 17 2 2 4-4"/><path d="m3 7 2 2 4-4"/><path d="M13 6h8"/><path d="M13 12h8"/><path d="M13 18h8"/></svg>';
  var ICON_CIRCLE_CHECK = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/></svg>';
  var ICON_CIRCLE_DOT = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="2.2" fill="currentColor"/></svg>';
  var ICON_CIRCLE = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/></svg>';
  var ICON_CHEVRON = '<svg class="trace-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg>';

  function _activeFleetUnitCount() {
    var total = 0;
    (state.catalogTypes || []).forEach(function (t) {
      var owned = t.total_owned_count !== undefined ? t.total_owned_count : (t.total_owned !== undefined ? t.total_owned : 1);
      total += (state.selectedCounts[t.type_id] !== undefined ? state.selectedCounts[t.type_id] : owned);
    });
    return total;
  }

  function _activeDistinctTypeIds() {
    var ids = [];
    (state.catalogTypes || []).forEach(function (t) {
      var owned = t.total_owned_count !== undefined ? t.total_owned_count : (t.total_owned !== undefined ? t.total_owned : 1);
      var cnt = state.selectedCounts[t.type_id] !== undefined ? state.selectedCounts[t.type_id] : owned;
      if (cnt > 0) ids.push({ id: t.type_id, count: cnt });
    });
    return ids;
  }

  function _formatTodoPill(todo) {
    if (todo.status !== 'completed') {
      if (todo.cache_hit === true && todo.status === 'in_progress') {
        return '<span class="trace-meta-pill is-cache">Cached</span>';
      }
      return '';
    }
    var parts = [];
    if (todo.cache_hit === true) parts.push('Cached');
    if (typeof todo.elapsed_ms === 'number' && todo.elapsed_ms >= 0) {
      var sec = todo.elapsed_ms >= 1000
        ? (todo.elapsed_ms / 1000).toFixed(1) + 's'
        : Math.max(1, Math.round(todo.elapsed_ms)) + 'ms';
      parts.push(sec);
    }
    if (!parts.length) return '';
    return '<span class="trace-meta-pill tabular' + (todo.cache_hit === true ? ' is-cache' : '') + '">' + H.escapeHtml(parts.join(' \u00b7 ')) + '</span>';
  }

  function _renderTodoRow(todo, streaming) {
    var st = todo.status || (todo.done ? 'completed' : 'pending');
    var running = streaming && st === 'in_progress';
    var cls = st === 'completed' ? 'is-completed' : (running ? 'is-running' : 'is-pending');
    var icon = st === 'completed' ? ICON_CIRCLE_CHECK : (st === 'in_progress' ? ICON_CIRCLE_DOT : ICON_CIRCLE);
    var title = H.escapeHtml(todo.title || todo.content || '');
    var pill = _formatTodoPill(todo);
    var desc = (todo.description || '').trim();
    var lineHtml =
      '<span class="trace-line ' + cls + '">' +
        '<span class="trace-icon">' + icon + '</span>' +
        '<span class="trace-title">' + title + '</span>' +
        pill +
      '</span>';

    if (!desc) return lineHtml;

    var key = 'item:' + (todo.id || todo.title || todo.content);
    var isOpen = _collapseOverrides[key] !== undefined ? _collapseOverrides[key] : (st === 'in_progress');
    return (
      '<div class="trace-collapsible' + (isOpen ? ' is-open' : '') + '">' +
        '<button type="button" class="trace-trigger" data-collapse-key="' + H.escapeHtml(key) + '">' +
          lineHtml +
          ICON_CHEVRON +
        '</button>' +
        '<div class="trace-content">' +
          '<div class="trace-item-desc">' + H.escapeHtml(desc) + '</div>' +
        '</div>' +
      '</div>'
    );
  }

  function _renderTraceQueue(todos, streaming) {
    _lastTodosState = todos || [];
    _isStreamingActive = !!streaming;
    var root = document.getElementById('planning-stepper');
    if (!root) return;

    var pending = [];
    var completed = [];
    (_lastTodosState || []).forEach(function (t) {
      if (t.status === 'completed' || t.done === true) completed.push(t);
      else pending.push(t);
    });

    var html = '';
    if (pending.length > 0) {
      var pOpen = _collapseOverrides['group:pending'] !== undefined ? _collapseOverrides['group:pending'] : true;
      html +=
        '<div class="trace-collapsible trace-group-box' + (pOpen ? ' is-open' : '') + '">' +
          '<button type="button" class="trace-trigger trace-group-header" data-collapse-key="group:pending">' +
            '<span class="trace-line">' +
              '<span class="trace-icon">' + ICON_LIST_TODO + '</span>' +
              '<span class="trace-title tabular">' + pending.length + ' to do</span>' +
            '</span>' +
            ICON_CHEVRON +
          '</button>' +
          '<div class="trace-content">' +
            '<div class="trace-nested">' +
              pending.map(function (t) { return _renderTodoRow(t, streaming); }).join('') +
            '</div>' +
          '</div>' +
        '</div>';
    }
    if (completed.length > 0) {
      var cOpen = _collapseOverrides['group:completed'] !== undefined ? _collapseOverrides['group:completed'] : true;
      html +=
        '<div class="trace-collapsible trace-group-box' + (cOpen ? ' is-open' : '') + '">' +
          '<button type="button" class="trace-trigger trace-group-header" data-collapse-key="group:completed">' +
            '<span class="trace-line">' +
              '<span class="trace-icon">' + ICON_LIST_CHECKS + '</span>' +
              '<span class="trace-title tabular">' + completed.length + ' completed</span>' +
            '</span>' +
            ICON_CHEVRON +
          '</button>' +
          '<div class="trace-content">' +
            '<div class="trace-nested">' +
              completed.map(function (t) { return _renderTodoRow(t, streaming); }).join('') +
            '</div>' +
          '</div>' +
        '</div>';
    }
    root.innerHTML = html;
  }

  var stepperRootEl = document.getElementById('planning-stepper');
  if (stepperRootEl) {
    stepperRootEl.addEventListener('click', function (e) {
      var trig = e.target.closest('.trace-trigger');
      if (!trig) return;
      var key = trig.getAttribute('data-collapse-key');
      if (!key) return;
      var box = trig.closest('.trace-collapsible');
      var nextOpen = box ? !box.classList.contains('is-open') : true;
      _collapseOverrides[key] = nextOpen;
      if (box) box.classList.toggle('is-open', nextOpen);
    });
  }

  function _stopLiveProgressStreams() {
    if (_planOverlayTimer) { clearInterval(_planOverlayTimer); _planOverlayTimer = null; }
    if (_planPollTimer) { clearInterval(_planPollTimer); _planPollTimer = null; }
    if (_planEventSource) {
      try { _planEventSource.close(); } catch (e) {}
      _planEventSource = null;
    }
  }

  function _applyProgressSnapshot(snap) {
    if (!snap || L.planCancelled) return;
    var fill = document.getElementById('planning-bar-fill');
    var pctEl = document.getElementById('planning-pct');
    var etaEl = document.getElementById('planning-eta');
    var phaseEl = document.getElementById('planning-phase-label');

    var pct = Math.max(0, Math.min(100, Math.round(Number(snap.pct || 0))));
    if (fill) fill.style.width = pct + '%';
    if (pctEl) pctEl.textContent = pct + '%';
    if (phaseEl && snap.phase) phaseEl.textContent = snap.phase;
    if (etaEl) {
      if (snap.state === 'completed' || pct >= 100) {
        etaEl.textContent = 'Routes ready!';
      } else if (typeof snap.eta_s === 'number') {
        etaEl.textContent = snap.eta_s < 1.0
          ? 'Finalizing schedule\u2026'
          : ('Est. ' + Math.ceil(snap.eta_s) + 's remaining');
      }
    }
    if (Array.isArray(snap.todos)) {
      _renderTraceQueue(snap.todos, snap.state === 'running');
    }
  }

  function _buildInitialClientTodos(budgetS) {
    var activeTypes = _activeDistinctTypeIds();
    var vehCnt = _activeFleetUnitCount();
    var todos = [
      {
        id: 'validate_xlsx',
        title: 'Check orders and fleet',
        description: 'Reading your spreadsheet and checking available vehicles...',
        status: 'in_progress'
      },
      {
        id: 'snap_stops',
        title: 'Match addresses to roads',
        description: 'Finding depot and customer stops on the road map.',
        status: 'pending'
      }
    ];
    activeTypes.forEach(function (t, idx) {
      todos.push({
        id: 'map_prof_' + idx,
        title: 'Calculate travel times \u00b7 ' + t.id,
        description: t.count + ' ' + (t.count === 1 ? 'vehicle' : 'vehicles') + ' \u00b7 Waiting for address matching.',
        status: 'pending'
      });
    });
    todos.push({
      id: 'alns_solve',
      title: 'Assign orders across ' + (vehCnt || 'available') + ' vehicles',
      description: 'Up to ' + Math.round(budgetS || 15) + 's to balance delivery windows, capacity, and driving costs.',
      status: 'pending'
    });
    todos.push({
      id: 'finalize_plan',
      title: 'Save schedule and toll summary',
      description: 'Calculating arrival times, bridge tolls, and fuel estimates.',
      status: 'pending'
    });
    return todos;
  }

  function _buildFallbackReplanTodos(activeIdx, vehCnt, complete) {
    var defs = [
      { id: 're_sync', title: 'Keep upcoming stops locked', description: 'Preserving stops scheduled within the next 30 minutes.' },
      { id: 're_mat', title: 'Update travel times for changed stops', description: 'Calculating road times for added or edited stops.' },
      { id: 're_alns', title: 'Adjust routes across ' + (vehCnt || 'available') + ' vehicles', description: 'Fitting updated orders around locked stops.' },
      { id: 're_pub', title: 'Refresh arrival times and driver routes', description: 'Updating stop ETAs and bridge toll estimates.' }
    ];
    return defs.map(function (d, idx) {
      var st = (complete || idx < activeIdx) ? 'completed' : (idx === activeIdx ? 'in_progress' : 'pending');
      return { id: d.id, title: d.title, description: d.description, status: st, done: st === 'completed' };
    });
  }

  function _startJobPollingFallback(jobId) {
    if (_planPollTimer) return;
    _planPollTimer = setInterval(function () {
      if (L.planCancelled || _activeJobId !== jobId) {
        clearInterval(_planPollTimer);
        _planPollTimer = null;
        return;
      }
      fetch(L.API_BASE + '/vrp/plan/jobs/' + encodeURIComponent(jobId))
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (snap) {
          if (snap) {
            _applyProgressSnapshot(snap);
            if (snap.state === 'completed' || snap.state === 'failed' || snap.state === 'cancelled') {
              clearInterval(_planPollTimer);
              _planPollTimer = null;
            }
          }
        })
        .catch(function () {});
    }, 350);
  }

  L.showPlanningOverlay = function (optsOrMs) {
    _stopLiveProgressStreams();
    _collapseOverrides = {};

    var overlay = document.getElementById('planning-overlay');
    var fill = document.getElementById('planning-bar-fill');
    var pctEl = document.getElementById('planning-pct');
    var etaEl = document.getElementById('planning-eta');
    var phaseEl = document.getElementById('planning-phase-label');

    overlay.classList.add('active');
    fill.style.width = '2%';
    pctEl.textContent = '2%';
    etaEl.textContent = 'Connecting\u2026';

    if (optsOrMs && typeof optsOrMs === 'object' && optsOrMs.jobId) {
      var jobId = optsOrMs.jobId;
      var budgetS = optsOrMs.budgetS || 15;
      _activeJobId = jobId;
      if (phaseEl) phaseEl.textContent = 'Checking orders and available vehicles...';
      _renderTraceQueue(_buildInitialClientTodos(budgetS), true);

      if (typeof EventSource !== 'undefined') {
        try {
          var es = new EventSource(L.API_BASE + '/vrp/plan/jobs/' + encodeURIComponent(jobId) + '/stream');
          _planEventSource = es;
          es.onmessage = function (ev) {
            if (!ev || !ev.data) return;
            try {
              var snap = JSON.parse(ev.data);
              _applyProgressSnapshot(snap);
              if (snap.state === 'completed' || snap.state === 'failed' || snap.state === 'cancelled') {
                es.close();
                if (_planEventSource === es) _planEventSource = null;
              }
            } catch (err) {}
          };
          es.onerror = function () {
            try { es.close(); } catch (err) {}
            if (_planEventSource === es) _planEventSource = null;
            if (!L.planCancelled && _activeJobId === jobId) {
              _startJobPollingFallback(jobId);
            }
          };
        } catch (err) {
          _startJobPollingFallback(jobId);
        }
      } else {
        _startJobPollingFallback(jobId);
      }
      return;
    }

    // Fallback cho các tác vụ re-plan ngắn (5s–15s) từ Pending Changes Tray
    _activeJobId = null;
    _planOverlayStart = performance.now();
    _planOverlayEstMs = (typeof optsOrMs === 'number' && optsOrMs > 0) ? optsOrMs : 5000;
    var vehCnt = _activeFleetUnitCount();
    _renderTraceQueue(_buildFallbackReplanTodos(0, vehCnt, false), true);
    if (phaseEl) phaseEl.textContent = 'Keeping upcoming stops locked...';

    _planOverlayTimer = setInterval(function () {
      var elapsed = performance.now() - _planOverlayStart;
      var ratio = Math.min(elapsed / _planOverlayEstMs, 1.0);
      var displayPct = Math.min(Math.round(ratio * 94), 94);
      var activeIdx = displayPct < 20 ? 0 : (displayPct < 45 ? 1 : (displayPct < 88 ? 2 : 3));

      fill.style.width = displayPct + '%';
      pctEl.textContent = displayPct + '%';
      var todos = _buildFallbackReplanTodos(activeIdx, vehCnt, false);
      _renderTraceQueue(todos, true);
      if (phaseEl && todos[activeIdx]) phaseEl.textContent = todos[activeIdx].title + '...';

      var remainMs = Math.max(0, _planOverlayEstMs - elapsed);
      etaEl.textContent = remainMs < 800 ? 'Finalizing schedule\u2026' : ('Est. ' + Math.ceil(remainMs / 1000) + 's remaining');
    }, 180);
  };

  L.completePlanningOverlay = function (callback) {
    _stopLiveProgressStreams();
    _activeJobId = null;
    var fill = document.getElementById('planning-bar-fill');
    var pctEl = document.getElementById('planning-pct');
    var etaEl = document.getElementById('planning-eta');
    var phaseEl = document.getElementById('planning-phase-label');

    fill.style.width = '100%';
    pctEl.textContent = '100%';
    etaEl.textContent = 'Ready';
    if (phaseEl) phaseEl.textContent = 'Schedule ready for dispatch.';

    if (_lastTodosState && _lastTodosState.length) {
      var doneTodos = _lastTodosState.map(function (t) {
        var c = {};
        for (var k in t) { if (Object.prototype.hasOwnProperty.call(t, k)) c[k] = t[k]; }
        c.status = 'completed';
        c.done = true;
        return c;
      });
      _renderTraceQueue(doneTodos, false);
    }

    setTimeout(function () {
      document.getElementById('planning-overlay').classList.remove('active');
      if (callback) callback();
    }, 420);
  };

  L.hidePlanningOverlay = function () {
    _stopLiveProgressStreams();
    _activeJobId = null;
    var overlay = document.getElementById('planning-overlay');
    var fill = document.getElementById('planning-bar-fill');
    var pctEl = document.getElementById('planning-pct');
    var phaseEl = document.getElementById('planning-phase-label');
    var etaEl = document.getElementById('planning-eta');
    var root = document.getElementById('planning-stepper');
    if (overlay) overlay.classList.remove('active');
    if (fill) fill.style.width = '0%';
    if (pctEl) pctEl.textContent = '0%';
    if (phaseEl) phaseEl.textContent = '';
    if (etaEl) etaEl.textContent = '';
    if (root) root.innerHTML = '';
  };

  document.getElementById('btn-cancel-plan').addEventListener('click', function () {
    L.planCancelled = true;
    if (_activeJobId) {
      var jid = _activeJobId;
      fetch(L.API_BASE + '/vrp/plan/jobs/' + encodeURIComponent(jid) + '/cancel', { method: 'POST' }).catch(function () {});
    }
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
    var jobId = 'plan_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 8);
    L.showPlanningOverlay({ jobId: jobId, budgetS: budgetS });

    var fd = new FormData();
    fd.append('file', f);
    fd.append('job_id', jobId);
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
      .then(function (r) {
        return r.text().then(function (txt) {
          var j = null;
          try {
            j = txt ? JSON.parse(txt) : {};
          } catch (parseErr) {
            if (!r.ok) {
              throw new Error('Routing server is restarting or temporarily busy (HTTP ' + r.status + '). Please retry in a few seconds.');
            }
            throw new Error('Received an invalid response from the server.');
          }
          if (!r.ok) throw new Error((j && j.detail) ? j.detail : ('Request failed (HTTP ' + r.status + ')'));
          return j;
        });
      })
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
