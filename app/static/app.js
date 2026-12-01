/* MyPDPTW — Truck&Co TMS Inspired Frontend Controller (English UI) */
(function () {
  'use strict';

  var H = window.PDPTWHelpers;
  var API_BASE = '';
  var ROUTE_PALETTE = ['#0284C7', '#2563EB', '#059669', '#EA580C', '#0D9488', '#DB2777', '#D97706', '#4F46E5'];

  function showToast(msg, isErr) {
    var t = document.getElementById('toast');
    t.textContent = msg;
    t.classList.toggle('error', !!isErr);
    t.classList.add('show');
    clearTimeout(t._timer);
    t._timer = setTimeout(function () { t.classList.remove('show'); }, 5200);
  }

  function createOsmLightLayer() {
    var tl = L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
      attribution: '&copy; OpenStreetMap',
      maxZoom: 19,
      keepBuffer: 1,
      updateWhenIdle: true,
      updateWhenZooming: false
    });
    tl.on('tileerror', function (ev) {
      var img = ev.tile;
      var tries = parseInt(img.getAttribute('data-retry') || '0', 10);
      if (tries < 2) {
        img.setAttribute('data-retry', String(tries + 1));
        setTimeout(function () {
          var src = img.src.split('?')[0];
          img.src = src + '?r=' + (tries + 1);
        }, 450 * (tries + 1));
      }
    });
    return tl;
  }

  // ── Topbar Tabs & Dropdown ──────────────────────────────────────────────
  document.querySelectorAll('#topbar .nav-tab').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var target = btn.getAttribute('data-tab');
      document.querySelectorAll('#topbar .nav-tab').forEach(function (b) { b.classList.remove('active'); });
      btn.classList.add('active');
      document.querySelectorAll('.view-pane').forEach(function (p) { p.classList.remove('active'); });
      document.getElementById('view-' + target).classList.add('active');
      if (target === 'routing') {
        setTimeout(function () { routingMap.invalidateSize({ animate: false }); }, 80);
      }
    });
  });

  var xlsxBtn = document.getElementById('btn-xlsx-menu');
  var xlsxMenu = document.getElementById('xlsx-menu');
  xlsxBtn.addEventListener('click', function (e) { e.stopPropagation(); xlsxMenu.classList.toggle('open'); });
  document.addEventListener('click', function () { xlsxMenu.classList.remove('open'); });
  document.getElementById('btn-export-backlog').addEventListener('click', function () {
    if (!state.sessionId) { showToast('No active session to export.', true); return; }
    window.location.href = API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/backlog/export-xlsx';
  });

  // ── State ───────────────────────────────────────────────────────────────
  var state = {
    sessionId: null,
    plan: null,
    catalogTypes: [],
    selectedCounts: {},
    selectedVehicleId: null,
    selectedOrderId: null,
    activeDockTab: 'gantt',
    dockFilter: '',
    ganttZoom: 100,
    collapsedGantt: {},
    mapMode: 'focus',
    geoCache: {},
    selectedPickupLoc: null,
    selectedDeliveryLoc: null
  };

  var fleetMap = null;
  var fleetStaticGroup = null;
  var fleetRouteDynamicGroup = null;
  var fleetStopMarkersGroup = null;
  var fleetStopMarkersByKey = {};
  var fleetOtherTruckMarkers = {};
  var fleetTruckMarker = null;
  var _renderedFleetSig = '';
  var _vehicleSseSource = null;
  var _vehicleSseKey = '';

  function _closeVehicleSse() {
    if (_vehicleSseSource) {
      try { _vehicleSseSource.close(); } catch (e) {}
      _vehicleSseSource = null;
      _vehicleSseKey = '';
    }
  }

  function _connectVehicleSse(sessionId, vehicleId) {
    if (typeof EventSource === 'undefined' || !sessionId || !vehicleId) return;
    var key = sessionId + '|' + vehicleId;
    if (_vehicleSseKey === key && _vehicleSseSource) return;
    _closeVehicleSse();
    _vehicleSseKey = key;
    try {
      var es = new EventSource(API_BASE + '/vrp/plan/' + encodeURIComponent(sessionId) + '/vehicles/' + encodeURIComponent(vehicleId) + '/events');
      es.addEventListener('route_updated', function (ev) {
        if (!mapModal.classList.contains('open')) return;
        try {
          var d = JSON.parse(ev.data || '{}');
          var cur = state.geoCache[d.vehicle_id];
          var isNewer = !cur || (d.route_epoch > (cur.route_epoch || 0)) || (d.route_epoch === cur.route_epoch && d.route_seq > (cur.route_seq || 0));
          if (isNewer && d.vehicle_id === state.selectedVehicleId) {
            delete state.geoCache[d.vehicle_id];
            openMapPopup(d.vehicle_id, true);
          }
        } catch (e) {}
      });
      _vehicleSseSource = es;
    } catch (e) {}
  }

  function ensureFleetMap() {
    if (!fleetMap) {
      fleetMap = L.map('fleet-map', { center: [47.6062, -122.3321], zoom: 11, preferCanvas: true });
      createOsmLightLayer().addTo(fleetMap);
      fleetStaticGroup = L.layerGroup().addTo(fleetMap);
      fleetRouteDynamicGroup = L.layerGroup().addTo(fleetMap);
      fleetStopMarkersGroup = L.layerGroup().addTo(fleetMap);
    }
  }

  // ── File Upload Labels ──────────────────────────────────────────────────
  document.getElementById('fleet-xlsx-file').addEventListener('change', function () {
    var f = this.files[0];
    document.getElementById('fleet-file-name').textContent = f ? f.name : 'Import Trucks';
  });
  document.getElementById('orders-xlsx-file').addEventListener('change', function () {
    var f = this.files[0];
    document.getElementById('orders-file-name').textContent = f ? f.name : 'Orders List';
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

  // ── Fleet Catalog Chips with (i) Button ─────────────────────────────────
  function updateActiveVehicleBadge() {
    var total = 0;
    state.catalogTypes.forEach(function (t) {
      var owned = t.total_owned_count !== undefined ? t.total_owned_count : (t.total_owned !== undefined ? t.total_owned : 1);
      total += (state.selectedCounts[t.type_id] !== undefined ? state.selectedCounts[t.type_id] : owned);
    });
    document.getElementById('fleet-active-count').textContent = total + ' active';
  }

  function loadFleetCatalog(q) {
    var url = API_BASE + '/vrp/vehicle-types' + (q ? '?q=' + encodeURIComponent(q) : '');
    fetch(url).then(function (r) { return r.json(); }).then(function (data) {
      state.catalogTypes = data.items || [];
      renderFleetCatalog();
      updateActiveVehicleBadge();
    }).catch(function () { });
  }

  function renderFleetCatalog() {
    var box = document.getElementById('fleet-catalog-list');
    if (!state.catalogTypes.length) {
      box.innerHTML = '<span style="font-size:12px;color:var(--text-3);">No vehicle types loaded.</span>';
      return;
    }
    box.innerHTML = state.catalogTypes.map(function (t) {
      var owned = t.total_owned_count !== undefined ? t.total_owned_count : (t.total_owned !== undefined ? t.total_owned : 1);
      var cnt = state.selectedCounts[t.type_id] !== undefined ? state.selectedCounts[t.type_id] : owned;
      return '<div class="fleet-type-chip">' +
        '<span class="tabular">' + H.escapeHtml(t.type_id) + '</span>' +
        '<button type="button" class="info-btn" data-type-id="' + H.escapeHtml(t.type_id) + '" title="View vehicle specifications">i</button>' +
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

  document.getElementById('btn-upload-fleet-types').addEventListener('click', function () {
    var f = document.getElementById('fleet-xlsx-file').files[0];
    if (!f) { showToast('Please select a Vehicle Types XLSX file first.', true); return; }
    var fd = new FormData();
    fd.append('file', f);
    fetch(API_BASE + '/vrp/vehicle-types/import-xlsx', { method: 'POST', body: fd })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.detail) throw new Error(d.detail);
        if (d.ok === false && d.issues && d.issues.length) throw new Error(d.issues[0].message || 'Invalid XLSX');
        showToast('Loaded ' + (d.count || 0) + ' vehicle types.');
        loadFleetCatalog(document.getElementById('fleet-search-q').value.trim());
      })
      .catch(function (err) { showToast('Import failed: ' + err.message, true); });
  });

  // ── Planning Overlay ────────────────────────────────────────────────────
  var _planOverlayTimer = null;
  var _planOverlayStart = 0;
  var _planOverlayEstMs = 5000; // default estimate

  // Phase definitions: [label, startPct, endPct, durationRatio]
  var PLAN_PHASES = [
    { label: 'Parsing XLSX & validating orders…',      pct: 0  },
    { label: 'Geocoding & verifying locations…',       pct: 10 },
    { label: 'Building CCH distance matrix…',          pct: 25 },
    { label: 'Running ALNS heuristic solver…',         pct: 42 },
    { label: 'Optimizing routes (PDPTW)…',             pct: 65 },
    { label: 'Applying 30-minute freeze window…',      pct: 84 },
    { label: 'Finalizing & packaging results…',        pct: 93 }
  ];

  function showPlanningOverlay(estimatedMs) {
    _planOverlayStart = performance.now();
    _planOverlayEstMs = estimatedMs || 5000;

    var overlay = document.getElementById('planning-overlay');
    var fill    = document.getElementById('planning-bar-fill');
    var pctEl   = document.getElementById('planning-pct');
    var phaseEl = document.getElementById('planning-phase-label');
    var etaEl   = document.getElementById('planning-eta');

    overlay.classList.add('active');
    fill.style.width = '0%';
    pctEl.textContent = '0%';
    etaEl.textContent = 'Estimating\u2026';
    phaseEl.textContent = PLAN_PHASES[0].label;

    // Animate progress based on elapsed / estimated time
    // We use a smooth eased curve that never actually reaches 100% (capped at 96%)
    // so the bar only completes when the response arrives.
    _planOverlayTimer = setInterval(function () {
      var elapsed = performance.now() - _planOverlayStart;
      var ratio   = Math.min(elapsed / _planOverlayEstMs, 1.0);
      // ease-out: fast start, slow end
      var eased   = 1 - Math.pow(1 - ratio, 2.6);
      var displayPct = Math.min(Math.round(eased * 96), 96);

      // Pick the current phase label
      var phase = PLAN_PHASES[0];
      for (var i = PLAN_PHASES.length - 1; i >= 0; i--) {
        if (displayPct >= PLAN_PHASES[i].pct) { phase = PLAN_PHASES[i]; break; }
      }

      fill.style.width = displayPct + '%';
      pctEl.textContent = displayPct + '%';
      phaseEl.textContent = phase.label;

      var remainMs = Math.max(0, _planOverlayEstMs - elapsed);
      if (remainMs < 1000) {
        etaEl.textContent = 'Almost done\u2026';
      } else {
        etaEl.textContent = 'Est. ' + Math.ceil(remainMs / 1000) + 's remaining';
      }
    }, 120);
  }

  function completePlanningOverlay(callback) {
    clearInterval(_planOverlayTimer);
    var fill  = document.getElementById('planning-bar-fill');
    var pctEl = document.getElementById('planning-pct');
    var phaseEl = document.getElementById('planning-phase-label');
    var etaEl = document.getElementById('planning-eta');

    // Snap to 100%
    fill.style.width = '100%';
    pctEl.textContent = '100%';
    phaseEl.textContent = 'Complete!';
    etaEl.textContent = '';

    setTimeout(function () {
      document.getElementById('planning-overlay').classList.remove('active');
      if (callback) callback();
    }, 420);
  }

  var _planAbortController = null;
  var _planCancelled = false;

  function hidePlanningOverlay() {
    clearInterval(_planOverlayTimer);
    _planOverlayTimer = null;
    var overlay = document.getElementById('planning-overlay');
    var fill    = document.getElementById('planning-bar-fill');
    var pctEl   = document.getElementById('planning-pct');
    var phaseEl = document.getElementById('planning-phase-label');
    var etaEl   = document.getElementById('planning-eta');
    if (overlay) overlay.classList.remove('active');
    if (fill) fill.style.width = '0%';
    if (pctEl) pctEl.textContent = '0%';
    if (phaseEl) phaseEl.textContent = '';
    if (etaEl) etaEl.textContent = '';
  }

  document.getElementById('btn-cancel-plan').addEventListener('click', function () {
    _planCancelled = true;
    if (_planAbortController) {
      try { _planAbortController.abort(); } catch (e) {}
      _planAbortController = null;
    }
    hidePlanningOverlay();
    var btn = document.getElementById('btn-run-plan');
    if (btn) { btn.disabled = false; btn.textContent = 'Run Planning'; }
    showToast('Planning cancelled.');
  });

  function setRouteSidebarOpen(open) {
    var sb = document.getElementById('load-planning-sidebar');
    var btn = document.getElementById('btn-toggle-route-sidebar');
    if (!sb) return;
    sb.classList.toggle('open', !!open);
    sb.setAttribute('aria-hidden', open ? 'false' : 'true');
    if (btn) btn.textContent = open ? 'Hide Route' : 'Show Route';
  }
  document.getElementById('btn-toggle-route-sidebar').addEventListener('click', function () {
    var sb = document.getElementById('load-planning-sidebar');
    setRouteSidebarOpen(!(sb && sb.classList.contains('open')));
  });
  document.getElementById('btn-close-route-sidebar').addEventListener('click', function () {
    setRouteSidebarOpen(false);
  });

  // Estimate based on file size (rough heuristic: ~25ms per KB, min 2s, max 25s)
  function estimatePlanMs(fileBytes) {
    var kb = fileBytes / 1024;
    return Math.min(Math.max(kb * 25, 2000), 25000);
  }

  // ── Planning Execution ──────────────────────────────────────────────────
  document.getElementById('btn-run-plan').addEventListener('click', function () {
    var f = document.getElementById('orders-xlsx-file').files[0];
    if (!f) { showToast('Please select an Orders List (.xlsx) file first.', true); return; }
    if (!state.catalogTypes || state.catalogTypes.length === 0) {
      showToast('No trucks in Fleet Catalog. Please Import Trucks (.xlsx) first.', true);
      return;
    }
    var btn = this;
    btn.disabled = true; btn.textContent = 'Solving\u2026';

    if (_planAbortController) {
      try { _planAbortController.abort(); } catch (e) {}
    }
    _planCancelled = false;
    _planAbortController = typeof AbortController !== 'undefined' ? new AbortController() : null;

    var budgetS = parseFloat((document.getElementById('inp-opt-budget') && document.getElementById('inp-opt-budget').value) || '60');
    var estMs = Math.max(estimatePlanMs(f.size), budgetS * 1000);
    showPlanningOverlay(estMs);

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
    if (_planAbortController) fetchOpts.signal = _planAbortController.signal;

    fetch(API_BASE + '/vrp/plan/day-start', fetchOpts)
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || 'Error'); return j; }); })
      .then(function (data) {
        if (_planCancelled) return;
        if (data.ok === false) {
          throw new Error((data.issues && data.issues[0]) ? data.issues[0].message : 'Invalid XLSX');
        }
        completePlanningOverlay(function () {
          if (_planCancelled) return;
          state.sessionId = data.session_id;
          state.geoCache = {};
          state.selectedVehicleId = (data.routes && data.routes[0]) ? data.routes[0].vehicle_id : null;
          state.selectedOrderId = null;

          ['btn-retry-deferred', 'btn-reoptimize', 'btn-end-of-day', 'btn-open-urgent-modal', 'btn-add-order', 'btn-export-backlog', 'btn-open-map-popup', 'btn-toggle-route-sidebar', 'btn-sim-toggle'].forEach(function (id) {
            var el = document.getElementById(id);
            if (el) el.disabled = false;
          });
          applyPlanUpdate(data);
          showToast('Planned ' + data.summary.served_orders + '/' + data.summary.total_orders + ' orders in ' + data.solve_ms + ' ms.');
        });
      })
      .catch(function (err) {
        if (_planCancelled || (err && err.name === 'AbortError')) return;
        hidePlanningOverlay();
        showToast('Planning error: ' + err.message, true);
      })
      .finally(function () {
        _planAbortController = null;
        btn.disabled = false;
        btn.textContent = 'Run Planning';
      });
  });

  function applyPlanUpdate(planData) {
    state.plan = planData;
    var prevCache = state.geoCache || {};
    var nextCache = {};
    (planData.routes || []).forEach(function (r) {
      var c = prevCache[r.vehicle_id];
      if (c && c.route_epoch === r.route_epoch && c.route_seq === r.route_seq) {
        nextCache[r.vehicle_id] = c;
      }
    });
    state.geoCache = nextCache;
    if (state.selectedVehicleId && !(planData.routes || []).some(function (r) { return r.vehicle_id === state.selectedVehicleId; })) {
      state.selectedVehicleId = (planData.routes && planData.routes[0]) ? planData.routes[0].vehicle_id : null;
    }
    updateHeaderStrip(planData);
    renderTruckStage();
    renderVehicleStrip();
    renderDockBody();
  }

  function updateHeaderStrip(data) {
    var s = data.summary || {};
    document.getElementById('hdr-session').textContent = data.session_id || '--';
    document.getElementById('hdr-time').textContent = data.current_time || '--';
    document.getElementById('hdr-freeze').textContent = data.freeze_until || '--';
    document.getElementById('hdr-served').textContent = s.served_orders !== undefined ? s.served_orders : 0;
    document.getElementById('hdr-total').textContent = s.total_orders !== undefined ? s.total_orders : 0;
    document.getElementById('hdr-def').textContent = (data.deferred_queue || []).length;
    document.getElementById('hdr-rej').textContent = (data.unassigned || []).length;
    document.getElementById('hdr-solve').textContent = (data.solve_ms !== undefined ? data.solve_ms + ' ms' : '--');
    document.getElementById('cnt-routes').textContent = (data.routes || []).length;
    document.getElementById('cnt-deferred').textContent = (data.deferred_queue || []).length;
    document.getElementById('cnt-backlog').textContent = (data.next_day_backlog || []).length;
    document.getElementById('cnt-rejected').textContent = (data.unassigned || []).length;
  }

  // ── Truck&Co Stage ──────────────────────────────────────────────────────
  function renderTruckStage() {
    var trailer = document.getElementById('cargo-trailer-grid');
    var lpList = document.getElementById('lp-stop-list');
    var lpDet = document.getElementById('lp-order-detail');

    if (!state.plan || !state.selectedVehicleId) return;
    var rt = (state.plan.routes || []).find(function (r) { return r.vehicle_id === state.selectedVehicleId; });
    if (!rt) return;

    var ordCnt = H.countRouteOrders(rt);
    var peakKg = H.computeVehiclePeakKg(rt);
    document.getElementById('stage-veh-title').textContent = rt.vehicle_id + (rt.license_plate ? ' · ' + rt.license_plate : '');
    document.getElementById('stage-veh-sub').textContent = 'Depot ' + (rt.depot_id || '--') + ' · ' + rt.total_dist_km.toFixed(1) + ' km · ' + rt.total_time_min.toFixed(0) + ' min · ' + ((rt.features || []).join(', ') || 'Standard');
    document.getElementById('kpi-peak-kg').textContent = peakKg + ' kg';
    document.getElementById('kpi-load-pct').textContent = (rt.peak_load_pct || 0).toFixed(1) + '%';
    document.getElementById('kpi-veh-orders').textContent = ordCnt;
    document.getElementById('kpi-veh-stops').textContent = rt.num_stops + ' stops';
    document.getElementById('kpi-veh-alerts').textContent = (state.plan.deferred_queue || []).length;
    document.getElementById('kpi-veh-late').textContent = (rt.total_late_min || 0) + 'm late';

    var slots = H.buildCargoSlots(rt);
    if (!slots.length) {
      trailer.innerHTML = '<div style="grid-column:1/-1;text-align:center;color:var(--text-3);padding:34px;font-size:12.5px;">No cargo assigned to this vehicle.</div>';
    } else {
      trailer.innerHTML = slots.map(function (sl) {
        var selCls = state.selectedOrderId === sl.order_id ? ' selected' : '';
        return '<div class="cargo-slot' + selCls + '" data-oid="' + H.escapeHtml(sl.order_id) + '">' +
          '<div class="slot-top tabular"><span>' + H.escapeHtml(sl.order_id) + '</span><span>' + sl.est_weight_kg + ' kg</span></div>' +
          '<div class="slot-sub">' + H.escapeHtml(sl.pickup_label) + ' &rarr; ' + H.escapeHtml(sl.delivery_label) + '</div>' +
          '<div class="slot-sub tabular">' + H.escapeHtml(sl.arrival.slice(0, 5)) + ' &rarr; ' + H.escapeHtml(sl.delivery_arrival.slice(0, 5)) + (sl.frozen ? ' · LOCKED' : '') + '</div>' +
          '</div>';
      }).join('');
      trailer.querySelectorAll('.cargo-slot').forEach(function (el) {
        el.addEventListener('click', function () {
          state.selectedOrderId = el.getAttribute('data-oid');
          renderTruckStage();
          renderDockBody();
        });
      });
    }

    document.getElementById('lp-title').textContent = 'Load Planning (' + rt.vehicle_id + ')';
    document.getElementById('lp-sub').textContent = '30m Freeze until ' + (state.plan.freeze_until || '--');
    var stops = rt.stops || [];
    lpList.innerHTML = stops.map(function (st, idx) {
      var isPick = st.action === 'PICKUP';
      var selCls = state.selectedOrderId === st.order_id ? ' selected' : '';
      return '<div class="lp-row' + selCls + (st.frozen ? ' frozen' : '') + '" data-oid="' + H.escapeHtml(st.order_id) + '">' +
        '<div style="min-width:0;display:flex;align-items:center;gap:7px;">' +
        '<span class="badge ' + (isPick ? 'badge-pickup' : 'badge-delivery') + '">' + (idx + 1) + ' ' + (isPick ? 'PICK' : 'DROP') + '</span>' +
        '<span class="tabular" style="font-weight:700;">' + H.escapeHtml(st.order_id) + '</span>' +
        '<span style="color:var(--text-2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + H.escapeHtml(st.location_name || st.location_id) + '</span>' +
        '</div>' +
        '<span class="tabular" style="font-size:11px;color:var(--text-2);flex-shrink:0;">' + H.escapeHtml(st.arrival.slice(0, 5)) + '</span>' +
        '</div>';
    }).join('');
    lpList.querySelectorAll('.lp-row').forEach(function (row) {
      row.addEventListener('click', function () {
        state.selectedOrderId = row.getAttribute('data-oid');
        renderTruckStage();
      });
    });

    if (state.selectedOrderId) {
      var pStop = stops.find(function (s) { return s.order_id === state.selectedOrderId && s.action === 'PICKUP'; });
      var dStop = stops.find(function (s) { return s.order_id === state.selectedOrderId && s.action === 'DELIVERY'; });
      if (pStop || dStop) {
        lpDet.style.display = 'block';
        lpDet.innerHTML = '<strong>' + H.escapeHtml(state.selectedOrderId) + '</strong>: ' +
          (pStop ? 'Pickup ' + H.escapeHtml(pStop.location_name) + ' (' + pStop.arrival.slice(0, 5) + ')' : '') +
          (dStop ? ' &rarr; Drop ' + H.escapeHtml(dStop.location_name) + ' (' + dStop.arrival.slice(0, 5) + ')' : '');
      } else { lpDet.style.display = 'none'; }
    } else { lpDet.style.display = 'none'; }
  }

  // ── Horizontal Vehicle Selector Strip ───────────────────────────────────
  function renderVehicleStrip() {
    var strip = document.getElementById('vehicle-strip');
    if (!state.plan || !(state.plan.routes || []).length) { strip.innerHTML = ''; return; }
    strip.innerHTML = (state.plan.routes || []).map(function (rt) {
      var sel = rt.vehicle_id === state.selectedVehicleId ? ' selected' : '';
      return '<div class="veh-card' + sel + '" data-vid="' + H.escapeHtml(rt.vehicle_id) + '">' +
        '<div>' +
        '<div style="font-size:11px;color:var(--text-3);font-weight:600;">' + H.escapeHtml(rt.license_plate || 'Truck') + '</div>' +
        '<div class="tabular" style="font-size:13.5px;font-weight:800;">' + H.escapeHtml(rt.vehicle_id) + '</div>' +
        '<div class="tabular" style="font-size:11px;color:var(--text-2);">' + H.countRouteOrders(rt) + ' orders · ' + rt.total_dist_km.toFixed(1) + ' km · ' + (rt.peak_load_pct || 0).toFixed(0) + '%</div>' +
        '</div>' +
        '<img src="/truck-mini.png?v=en2" style="width:68px;height:auto;object-fit:contain;" alt="" />' +
        '<button type="button" class="btn sm btn-show-route" data-vid="' + H.escapeHtml(rt.vehicle_id) + '">Show Route</button>' +
        '</div>';
    }).join('');

    strip.querySelectorAll('.veh-card').forEach(function (card) {
      card.addEventListener('click', function () {
        state.selectedVehicleId = card.getAttribute('data-vid');
        state.selectedOrderId = null;
        renderTruckStage();
        renderVehicleStrip();
        renderDockBody();
      });
    });
    strip.querySelectorAll('.btn-show-route').forEach(function (btn) {
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        state.selectedVehicleId = btn.getAttribute('data-vid');
        state.selectedOrderId = null;
        renderTruckStage();
        renderVehicleStrip();
        renderDockBody();
        setRouteSidebarOpen(true);
      });
    });
  }

  // ── Bottom Gantt & Operations Tabs ──────────────────────────────────────
  document.querySelectorAll('.gantt-card .nav-tab').forEach(function (tab) {
    tab.addEventListener('click', function () {
      document.querySelectorAll('.gantt-card .nav-tab').forEach(function (t) { t.classList.remove('active'); });
      tab.classList.add('active');
      state.activeDockTab = tab.getAttribute('data-dock');
      document.getElementById('gantt-zoom-wrap').style.display = state.activeDockTab === 'gantt' ? 'inline-flex' : 'none';
      renderDockBody();
    });
  });

  document.getElementById('gantt-zoom').addEventListener('input', function (e) {
    state.ganttZoom = parseInt(e.target.value, 10) || 100;
    if (state.activeDockTab === 'gantt') renderDockBody();
  });

  document.getElementById('dock-filter-q').addEventListener('input', function (e) {
    state.dockFilter = e.target.value.trim().toLowerCase();
    renderDockBody();
  });

  function renderDockBody() {
    var body = document.getElementById('dock-body');
    var q = state.dockFilter;
    if (!state.plan) {
      body.innerHTML = '<div style="padding:24px;text-align:center;color:var(--text-3);font-size:12.5px;">No active plan. Select an Orders List and click <strong>Run Planning</strong>.</div>';
      return;
    }

    if (state.activeDockTab === 'gantt') {
      var routes = (state.plan.routes || []).filter(function (rt) {
        return !q || rt.vehicle_id.toLowerCase().indexOf(q) !== -1;
      });
      var nowPct = H.timeToGanttPct(state.plan.current_time, 6, 22);
      var frzPct = H.timeToGanttPct(state.plan.freeze_until, 6, 22);
      var hours = ['06:00', '08:00', '10:00', '12:00', '14:00', '16:00', '18:00', '20:00'];
      body.innerHTML = '<div class="gantt-wrap"><div class="gantt-grid" style="width:' + state.ganttZoom + '%;">' +
        '<div class="gantt-axis"><div style="padding:7px 12px;">Vehicle</div><div class="gantt-hours">' +
        hours.map(function (h) { return '<span>' + h + '</span>'; }).join('') +
        '</div></div>' +
        routes.map(function (rt) {
          var rawBars = H.buildGanttBars(rt, 6, 22);
          var packed = H.packGanttLanes(rawBars);
          var isCollapsed = !!state.collapsedGantt[rt.vehicle_id];
          var lanes = isCollapsed ? 1 : packed.lane_count;
          var trackH = Math.max(42, lanes * 30 + 10);
          return '<div class="gantt-row">' +
            '<div class="gantt-veh-cell">' +
            '<div style="display:flex;align-items:center;gap:6px;min-width:0;">' +
            '<button type="button" class="gantt-collapse-btn" data-vid="' + H.escapeHtml(rt.vehicle_id) + '" title="' + (isCollapsed ? 'Expand swimlanes' : 'Collapse swimlanes') + '">' + (isCollapsed ? '&#9656;' : '&#9662;') + '</button>' +
            '<span class="tabular gantt-veh-open" data-vid="' + H.escapeHtml(rt.vehicle_id) + '" style="cursor:pointer;overflow:hidden;text-overflow:ellipsis;">' + H.escapeHtml(rt.vehicle_id) + '</span>' +
            '</div>' +
            '<span class="badge badge-neutral tabular gantt-badge">' +
            '<span>' + H.countRouteOrders(rt) + ' orders</span>' +
            (packed.lane_count > 1 ? '<span>' + packed.lane_count + ' lanes</span>' : '') +
            '</span>' +
            '</div>' +
            '<div class="gantt-track" style="height:' + trackH + 'px;">' +
            '<div class="gantt-freeze-zone" style="left:' + nowPct + '%;width:' + Math.max(0, frzPct - nowPct) + '%;"></div>' +
            '<div class="gantt-now-line" style="left:' + nowPct + '%;" title="Current Time: ' + H.escapeHtml(state.plan.current_time) + '"></div>' +
            packed.bars.map(function (b) {
              var laneTop = isCollapsed ? 9 : (6 + b.lane_idx * 30);
              var cls = b.late ? ' late' : (b.frozen ? ' frozen' : (b.color_idx === 1 ? ' c1' : (b.color_idx === 2 ? ' c2' : '')));
              var parallel = H.findParallelOrders(packed.bars, b.order_id);
              var tip = b.label + (parallel.length ? ' | Parallel: ' + parallel.join(', ') : '');
              return '<div class="gantt-bar' + cls + '" style="top:' + laneTop + 'px;left:' + b.left_pct + '%;width:' + b.width_pct + '%;" data-vid="' + H.escapeHtml(rt.vehicle_id) + '" data-oid="' + H.escapeHtml(b.order_id) + '" title="' + H.escapeHtml(tip) + '">' +
                '<span class="tabular">' + H.escapeHtml(b.order_id) + '</span>' +
                '<span class="tabular" style="font-size:10px;opacity:0.78;">' + H.escapeHtml(b.start_str + '–' + b.end_str) + '</span>' +
                '</div>';
            }).join('') +
            '</div></div>';
        }).join('') + '</div></div>';

      body.querySelectorAll('.gantt-collapse-btn').forEach(function (btn) {
        btn.addEventListener('click', function (e) {
          e.stopPropagation();
          var vid = btn.getAttribute('data-vid');
          state.collapsedGantt[vid] = !state.collapsedGantt[vid];
          renderDockBody();
        });
      });
      body.querySelectorAll('.gantt-veh-open').forEach(function (el) {
        el.addEventListener('click', function () { openMapPopup(el.getAttribute('data-vid')); });
      });
      body.querySelectorAll('.gantt-track').forEach(function (track) {
        track.querySelectorAll('.gantt-bar').forEach(function (bar) {
          bar.addEventListener('mouseenter', function () { track.classList.add('has-hover'); });
          bar.addEventListener('mouseleave', function () { track.classList.remove('has-hover'); });
          bar.addEventListener('click', function () {
            state.selectedVehicleId = bar.getAttribute('data-vid');
            state.selectedOrderId = bar.getAttribute('data-oid');
            renderTruckStage();
            renderVehicleStrip();
          });
        });
      });
      return;
    }

    if (state.activeDockTab === 'routes') {
      var rts = (state.plan.routes || []).filter(function (rt) {
        return !q || (rt.vehicle_id + ' ' + (rt.license_plate || '')).toLowerCase().indexOf(q) !== -1;
      });
      body.innerHTML = '<table class="ct-table"><thead><tr><th>Vehicle</th><th>Plate</th><th>Depot</th><th>Stops</th><th>Orders</th><th>Distance</th><th>Duration</th><th>Peak Load</th><th>Late TW</th><th>Freeze</th><th>Map</th></tr></thead><tbody>' +
        rts.map(function (rt) {
          return '<tr class="clickable" data-vid="' + H.escapeHtml(rt.vehicle_id) + '">' +
            '<td class="tabular"><b>' + H.escapeHtml(rt.vehicle_id) + '</b></td>' +
            '<td class="tabular">' + H.escapeHtml(rt.license_plate || '') + '</td>' +
            '<td>' + H.escapeHtml(rt.depot_id || '') + '</td>' +
            '<td class="tabular">' + rt.num_stops + '</td>' +
            '<td class="tabular">' + H.countRouteOrders(rt) + '</td>' +
            '<td class="tabular">' + rt.total_dist_km.toFixed(2) + ' km</td>' +
            '<td class="tabular">' + rt.total_time_min.toFixed(1) + ' min</td>' +
            '<td class="tabular">' + (rt.peak_load_pct || 0).toFixed(1) + '%</td>' +
            '<td>' + (rt.total_late_min > 0 ? '<span class="badge badge-err">' + rt.total_late_min + 'm</span>' : '<span class="badge badge-ok">0m</span>') + '</td>' +
            '<td class="tabular">' + (rt.frozen_prefix_len || 0) + '</td>' +
            '<td><span class="badge badge-pickup">View Map &rarr;</span></td></tr>';
        }).join('') + '</tbody></table>';
      body.querySelectorAll('tr.clickable').forEach(function (tr) {
        tr.addEventListener('click', function () { openMapPopup(tr.getAttribute('data-vid')); });
      });
    } else if (state.activeDockTab === 'deferred') {
      var def = (state.plan.deferred_queue || []).filter(function (d) { return !q || d.order_id.toLowerCase().indexOf(q) !== -1; });
      if (!def.length) { body.innerHTML = '<div style="padding:20px;text-align:center;color:var(--text-3);">No deferred orders.</div>'; return; }
      body.innerHTML = '<table class="ct-table"><thead><tr><th>Order ID</th><th>TTL</th><th>Reason</th><th>Details</th><th>Retries</th><th>Next Retry</th></tr></thead><tbody>' +
        def.map(function (d) {
          var ttl = d.ttl_remaining !== undefined ? d.ttl_remaining : 5;
          var maxTtl = d.max_ttl || 5;
          var ttlBadge = d.critical_sla
            ? '<span class="badge badge-err tabular">' + ttl + '/' + maxTtl + ' CRITICAL_SLA</span>'
            : '<span class="badge badge-neutral tabular">' + ttl + '/' + maxTtl + '</span>';
          return '<tr><td class="tabular"><b>' + H.escapeHtml(d.order_id) + '</b></td><td>' + ttlBadge + '</td><td><span class="badge badge-warn">' + H.escapeHtml(d.reason_code) + '</span></td>' +
            '<td>' + H.escapeHtml(d.detail || d.reason_code) + '</td><td class="tabular">' + (d.retry_count || 0) + '</td><td class="tabular">' + H.escapeHtml(d.next_retry_at || '--') + '</td></tr>';
        }).join('') + '</tbody></table>';
    } else if (state.activeDockTab === 'backlog') {
      var bl = (state.plan.next_day_backlog || []).filter(function (b) { return !q || (b.order_id || '').toLowerCase().indexOf(q) !== -1; });
      if (!bl.length) { body.innerHTML = '<div style="padding:20px;text-align:center;color:var(--text-3);">No next-day backlog orders.</div>'; return; }
      body.innerHTML = '<table class="ct-table"><thead><tr><th>Order ID</th><th>TTL / Carry</th><th>Reason</th><th>Pickup &rarr; Delivery</th><th>Weight</th></tr></thead><tbody>' +
        bl.map(function (b) {
          var ttl = b.ttl_remaining !== undefined ? b.ttl_remaining : 5;
          var carry = b.carryover_days || 1;
          var ord = b.order || b;
          return '<tr><td class="tabular"><b>' + H.escapeHtml(b.order_id) + '</b></td><td class="tabular"><span class="badge ' + (ttl <= 1 ? 'badge-err' : 'badge-warn') + '">TTL ' + ttl + ' · +' + carry + 'd</span></td><td><span class="badge badge-warn">' + H.escapeHtml(b.reason_code || '') + '</span></td>' +
            '<td class="tabular">' + H.escapeHtml(ord.pickup_location_id || b.pickup_id || '') + ' &rarr; ' + H.escapeHtml(ord.delivery_location_id || b.delivery_id || '') + '</td><td class="tabular">' + (ord.weight_kg || 0) + ' kg</td></tr>';
        }).join('') + '</tbody></table>';
    } else {
      var rej = (state.plan.unassigned || []).filter(function (r) { return !q || r.order_id.toLowerCase().indexOf(q) !== -1; });
      if (!rej.length) { body.innerHTML = '<div style="padding:20px;text-align:center;color:var(--text-3);">No rejected orders.</div>'; return; }
      body.innerHTML = '<table class="ct-table"><thead><tr><th>Order ID</th><th>Reason Code</th><th>Details</th></tr></thead><tbody>' +
        rej.map(function (r) {
          return '<tr><td class="tabular"><b>' + H.escapeHtml(r.order_id) + '</b></td><td><span class="badge badge-err">' + H.escapeHtml(r.reason_code) + '</span></td>' +
            '<td>' + H.escapeHtml(r.detail || r.reason_code) + '</td></tr>';
        }).join('') + '</tbody></table>';
    }
  }

  // ── Popup Map Modal (Opens ONLY on vehicle click) ───────────────────────
  var mapModal = document.getElementById('modal-fleet-map');
  document.getElementById('btn-open-map-popup').addEventListener('click', function () {
    if (state.selectedVehicleId) openMapPopup(state.selectedVehicleId);
  });
  document.getElementById('btn-close-map-modal').addEventListener('click', function () {
    mapModal.classList.remove('open');
    _closeVehicleSse();
  });
  document.getElementById('btn-map-mode-all').addEventListener('click', function () {
    state.mapMode = state.mapMode === 'focus' ? 'all' : 'focus';
    this.textContent = state.mapMode === 'all' ? 'Selected Only' : 'All Fleet';
    if (state.selectedVehicleId) openMapPopup(state.selectedVehicleId);
  });
  document.getElementById('btn-map-fit').addEventListener('click', function () { drawMapPopupRoutes(); });

  function _clearOtherTruckMarkers() {
    Object.keys(fleetOtherTruckMarkers).forEach(function (k) {
      if (fleetMap && fleetOtherTruckMarkers[k]) fleetMap.removeLayer(fleetOtherTruckMarkers[k]);
    });
    fleetOtherTruckMarkers = {};
  }

  function openMapPopup(vehicleId, skipFit) {
    if (!state.sessionId || !state.plan) return;
    state.selectedVehicleId = vehicleId;
    renderTruckStage();
    renderVehicleStrip();
    var modeBtn = document.getElementById('btn-map-mode-all');
    if (modeBtn) modeBtn.textContent = state.mapMode === 'all' ? 'Selected Only' : 'All Fleet';
    if (!skipFit) {
      mapModal.classList.add('open');
      ensureFleetMap();
      requestAnimationFrame(function () {
        if (fleetMap) fleetMap.invalidateSize({ animate: false });
      });
    }

    var rt = (state.plan.routes || []).find(function (r) { return r.vehicle_id === vehicleId; });
    document.getElementById('map-modal-title').textContent = (state.mapMode === 'all' ? 'All Fleet Live Map · Focus: ' : 'Vehicle Route: ') + vehicleId;
    var verTxt = rt && rt.route_seq ? (' · v' + rt.route_seq) : '';
    var impTxt = (rt && rt.impact && rt.impact.status !== 'UNAFFECTED') ? (' · ' + rt.impact.status + ' (' + rt.impact.drift_min + 'm)') : '';
    document.getElementById('map-modal-sub').textContent = rt ? (rt.total_dist_km.toFixed(1) + ' km · ' + rt.total_time_min.toFixed(0) + ' min · Freeze ' + rt.frozen_prefix_len + ' stops' + verTxt + impTxt) : '--';

    _connectVehicleSse(state.sessionId, vehicleId);

    var routes = state.plan.routes || [];
    var targetRoutes = state.mapMode === 'focus' ? routes.filter(function (r) { return r.vehicle_id === vehicleId; }) : routes;
    return Promise.all(targetRoutes.map(function (r) {
      var cached = state.geoCache[r.vehicle_id];
      if (cached && cached.route_epoch === r.route_epoch && cached.route_seq === r.route_seq) {
        return Promise.resolve(cached);
      }
      var vq = r.route_version ? ('?v=' + encodeURIComponent(r.route_version)) : '';
      return fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/vehicles/' + encodeURIComponent(r.vehicle_id) + '/geometry' + vq)
        .then(function (resp) { return resp.json(); })
        .then(function (geo) { state.geoCache[r.vehicle_id] = geo; return geo; })
        .catch(function () { return null; });
    })).then(function () {
      if (fleetMap) fleetMap.invalidateSize({ animate: false });
      drawMapPopupRoutes(skipFit);
      renderPopupTimeline(rt);
    });
  }

  function _getDecodedPts(leg) {
    if (!leg._pts) leg._pts = H.decodePolyline5(leg.polyline);
    return leg._pts;
  }

  function _interpolateVehicleLatLon(wps, legs, curMin) {
    for (var li = 0; li < legs.length; li++) {
      var pts = _getDecodedPts(legs[li]);
      if (pts.length < 2) continue;
      var wStart = wps[li] || {};
      var wEnd = wps[li + 1] || {};
      var depMin = wStart.departure ? H.hhmmToMinutes(wStart.departure) : (wStart.arrival ? H.hhmmToMinutes(wStart.arrival) : -1);
      var arrMin = wEnd.arrival ? H.hhmmToMinutes(wEnd.arrival) : (wEnd.departure ? H.hhmmToMinutes(wEnd.departure) : -1);
      if (depMin >= 0 && arrMin > depMin && curMin > depMin && curMin < arrMin) {
        var frac = Math.max(0, Math.min(1, (curMin - depMin) / (arrMin - depMin)));
        var splitIdx = Math.max(1, Math.min(pts.length - 1, Math.floor(frac * (pts.length - 1))));
        return pts[splitIdx];
      }
    }
    if (wps.length) {
      var lastWp = wps[0];
      for (var wi = 0; wi < wps.length; wi++) {
        var wArr = wps[wi].arrival ? H.hhmmToMinutes(wps[wi].arrival) : -1;
        if (wArr > 0 && curMin >= wArr) lastWp = wps[wi];
      }
      return [lastWp.lat, lastWp.lon];
    }
    return null;
  }

  function _makeStopIcon(wp, bg, isDepot, isDone) {
    return L.divIcon({
      className: '',
      html: '<div style="width:22px;height:22px;border-radius:' + (wp.action === 'DELIVERY' ? '5px' : '50%') + ';background:' + bg + ';opacity:' + (isDone ? '0.68' : '1') + ';color:#fff;font-family:Urbanist,sans-serif;font-size:11px;font-weight:700;display:flex;align-items:center;justify-content:center;border:2px solid #fff;box-shadow:0 2px 6px rgba(0,0,0,0.3);">' + (isDepot ? 'D' : wp.seq) + '</div>',
      iconSize: [22, 22], iconAnchor: [11, 11]
    });
  }

  function _makeStopPopupHtml(wp, isDone, isServing) {
    return '<b>#' + wp.seq + ' ' + wp.action + (isDone ? ' (DONE)' : (isServing ? ' (ACTIVE)' : '')) + '</b><br>' +
      H.escapeHtml(wp.order_id || wp.location_id) +
      (wp.label ? '<br><span style="color:#64748B;font-size:11px;">' + H.escapeHtml(wp.label) + '</span>' : '') +
      '<br>ETA: ' + (wp.arrival || '--') + (wp.departure && wp.departure !== wp.arrival ? ' &rarr; ' + wp.departure : '');
  }

  function drawMapPopupRoutes(skipFit) {
    if (!fleetMap || !state.plan) return;
    fleetRouteDynamicGroup.clearLayers();
    if (state.mapMode !== 'all') _clearOtherTruckMarkers();
    var boundsPts = [];
    var curMin = H.hhmmToMinutes(state.plan.current_time);
    var visSig = (state.plan.routes || [])
      .filter(function (r) { return state.mapMode === 'all' || r.vehicle_id === state.selectedVehicleId; })
      .map(function (r) {
        var g = state.geoCache[r.vehicle_id];
        return r.vehicle_id + ':' + (g && g.ok ? ((g.route_epoch || 1) + '.' + (g.route_seq || 1)) : 'PENDING');
      })
      .join(',');
    var fleetSig = String(state.sessionId || '') + '|' + String(state.selectedVehicleId || '') + '|' + String(state.mapMode || '') + '|' + visSig;
    var rebuildStatic = (_renderedFleetSig !== fleetSig);
    if (rebuildStatic) {
      fleetStaticGroup.clearLayers();
      fleetStopMarkersGroup.clearLayers();
      fleetStopMarkersByKey = {};
      _renderedFleetSig = fleetSig;
    }

    var activeOtherIds = {};
    (state.plan.routes || []).forEach(function (rt, idx) {
      var isSel = rt.vehicle_id === state.selectedVehicleId;
      if (state.mapMode === 'focus' && !isSel) return;
      var geo = state.geoCache[rt.vehicle_id];
      if (!geo || !geo.ok) return;
      var col = ROUTE_PALETTE[idx % ROUTE_PALETTE.length];
      var wps = geo.waypoints || [];
      var legs = geo.legs || [];
      var liveLatLon = null;

      if (!isSel) {
        activeOtherIds[rt.vehicle_id] = true;
        var allPts = [];
        legs.forEach(function (leg) {
          _getDecodedPts(leg).forEach(function (p) { allPts.push(p); });
        });
        if (allPts.length >= 2) {
          if (rebuildStatic) L.polyline(allPts, { color: col, weight: 3.4, opacity: 0.65 }).addTo(fleetStaticGroup);
          if (!skipFit) allPts.forEach(function (p) { boundsPts.push(p); });
        }
        var otherPos = _interpolateVehicleLatLon(wps, legs, curMin);
        if (otherPos) {
          var impTag = (rt.impact && rt.impact.status === 'IMPACTED') ? ' · IMPACTED' : '';
          var oHtml = '<b>' + H.escapeHtml(rt.vehicle_id) + '</b> · v' + (rt.route_seq || 1) + impTag + '<br>Stops: ' + wps.length + ' · ' + rt.total_dist_km.toFixed(1) + ' km';
          if (fleetOtherTruckMarkers[rt.vehicle_id]) {
            fleetOtherTruckMarkers[rt.vehicle_id].setLatLng(otherPos);
            if (fleetOtherTruckMarkers[rt.vehicle_id].getPopup()) fleetOtherTruckMarkers[rt.vehicle_id].getPopup().setContent(oHtml);
          } else {
            var oIc = L.divIcon({
              className: '',
              html: '<div style="width:18px;height:18px;border-radius:50%;background:' + col + ';color:#fff;font-size:10px;display:flex;align-items:center;justify-content:center;border:2px solid #fff;box-shadow:0 2px 6px rgba(0,0,0,0.35);">&#128666;</div>',
              iconSize: [18, 18], iconAnchor: [9, 9]
            });
            fleetOtherTruckMarkers[rt.vehicle_id] = L.marker(otherPos, { icon: oIc, zIndexOffset: 500 }).addTo(fleetMap).bindPopup(oHtml);
          }
        }
        return;
      }

      // Selected vehicle: split completed path (dashed) vs remaining path (solid)
      var liveStatus = 'At Depot';
      legs.forEach(function (leg, li) {
        var pts = _getDecodedPts(leg);
        if (pts.length < 2) return;
        if (!skipFit) pts.forEach(function (p) { boundsPts.push(p); });

        var wStart = wps[li] || {};
        var wEnd = wps[li + 1] || {};
        var depMin = wStart.departure ? H.hhmmToMinutes(wStart.departure) : (wStart.arrival ? H.hhmmToMinutes(wStart.arrival) : -1);
        var arrMin = wEnd.arrival ? H.hhmmToMinutes(wEnd.arrival) : (wEnd.departure ? H.hhmmToMinutes(wEnd.departure) : -1);

        if (arrMin > 0 && curMin >= arrMin) {
          L.polyline(pts, { color: '#64748B', weight: 3.5, opacity: 0.62, dashArray: '6, 8' }).addTo(fleetRouteDynamicGroup);
        } else if (depMin < 0 || arrMin <= depMin || curMin <= depMin) {
          L.polyline(pts, { color: col, weight: 5, opacity: 0.94 }).addTo(fleetRouteDynamicGroup);
        } else {
          var frac = Math.max(0, Math.min(1, (curMin - depMin) / (arrMin - depMin)));
          var splitIdx = Math.max(1, Math.min(pts.length - 1, Math.floor(frac * (pts.length - 1))));
          var donePts = pts.slice(0, splitIdx + 1);
          var remPts = pts.slice(splitIdx);
          if (donePts.length >= 2) {
            L.polyline(donePts, { color: '#64748B', weight: 3.5, opacity: 0.62, dashArray: '6, 8' }).addTo(fleetRouteDynamicGroup);
          }
          if (remPts.length >= 2) {
            L.polyline(remPts, { color: col, weight: 5, opacity: 0.94 }).addTo(fleetRouteDynamicGroup);
          }
          liveLatLon = pts[splitIdx];
          liveStatus = 'En route to #' + (wEnd.seq || (li + 1)) + ' (' + (wEnd.label || '') + ')';
        }
      });

      wps.forEach(function (wp, wi) {
        var isDepot = wp.action === 'DEPOT_START' || wp.action === 'DEPOT_END';
        var arrM = wp.arrival ? H.hhmmToMinutes(wp.arrival) : -1;
        var depM = wp.departure ? H.hhmmToMinutes(wp.departure) : arrM;
        var isDone = !isDepot && depM > 0 && curMin >= depM;
        var isServing = !isDepot && arrM > 0 && curMin >= arrM && curMin < depM;
        if (isServing) {
          liveLatLon = [wp.lat, wp.lon];
          liveStatus = (wp.action === 'PICKUP' ? 'Loading' : 'Unloading') + ' at #' + wp.seq + ' (' + Math.max(1, Math.round(depM - curMin)) + 'm left)';
        }
        var stateTag = isDone ? 'done' : (isServing ? 'active' : 'pending');
        var mKey = rt.vehicle_id + ':' + wi + ':' + wp.action;
        var bg = isDone ? '#64748B' : (isDepot ? '#111827' : (wp.action === 'PICKUP' ? '#0284C7' : '#EA580C'));
        var existing = fleetStopMarkersByKey[mKey];
        if (existing) {
          if (existing._stateTag !== stateTag) {
            existing.setIcon(_makeStopIcon(wp, bg, isDepot, isDone));
            existing._stateTag = stateTag;
          }
          var pop = existing.getPopup();
          if (pop) pop.setContent(_makeStopPopupHtml(wp, isDone, isServing));
        } else {
          var mk = L.marker([wp.lat, wp.lon], { icon: _makeStopIcon(wp, bg, isDepot, isDone) }).addTo(fleetStopMarkersGroup)
            .bindPopup(_makeStopPopupHtml(wp, isDone, isServing));
          mk._stateTag = stateTag;
          fleetStopMarkersByKey[mKey] = mk;
        }
      });

      if (!liveLatLon && wps.length) {
        var lastWp = wps[0];
        for (var wi = 0; wi < wps.length; wi++) {
          var wArr = wps[wi].arrival ? H.hhmmToMinutes(wps[wi].arrival) : -1;
          if (wArr > 0 && curMin >= wArr) {
            lastWp = wps[wi];
            liveStatus = lastWp.action === 'DEPOT_END' ? 'Shift Complete (At Depot)' : ('Waiting at #' + lastWp.seq);
          }
        }
        liveLatLon = [lastWp.lat, lastWp.lon];
      }
      if (liveLatLon) {
        var truckPopHtml = '<b>Live Truck: ' + H.escapeHtml(rt.vehicle_id) + '</b><br>' + H.escapeHtml(liveStatus) + '<br>Sim Time: ' + H.escapeHtml(state.plan.current_time);
        if (fleetTruckMarker) {
          fleetTruckMarker.setLatLng(liveLatLon);
          if (fleetTruckMarker.getPopup()) fleetTruckMarker.getPopup().setContent(truckPopHtml);
        } else {
          var truckIc = L.divIcon({
            className: '',
            html: '<div style="width:28px;height:28px;border-radius:50%;background:#111827;color:#fff;font-size:13px;display:flex;align-items:center;justify-content:center;border:2.5px solid #38BDF8;box-shadow:0 4px 12px rgba(2,132,199,0.5);">&#128666;</div>',
            iconSize: [28, 28], iconAnchor: [14, 14]
          });
          fleetTruckMarker = L.marker(liveLatLon, { icon: truckIc, zIndexOffset: 900 }).addTo(fleetMap)
            .bindPopup(truckPopHtml);
        }
      }
    });
    Object.keys(fleetOtherTruckMarkers).forEach(function (k) {
      if (!activeOtherIds[k] && fleetOtherTruckMarkers[k]) {
        fleetMap.removeLayer(fleetOtherTruckMarkers[k]);
        delete fleetOtherTruckMarkers[k];
      }
    });
    if (!skipFit && boundsPts.length >= 2) {
      fleetMap.fitBounds(L.latLngBounds(boundsPts), { padding: [36, 36], maxZoom: 14, animate: false });
    }
  }

  function renderPopupTimeline(rt) {
    var el = document.getElementById('popup-timeline');
    if (!rt || !(rt.stops || []).length) { el.innerHTML = '<div style="color:var(--text-3);">No stops.</div>'; return; }
    el.innerHTML = rt.stops.map(function (st, i) {
      var isPick = st.action === 'PICKUP';
      return '<div class="lp-row' + (st.frozen ? ' frozen' : '') + '">' +
        '<div><span class="badge ' + (isPick ? 'badge-pickup' : 'badge-delivery') + '">#' + (i + 1) + ' ' + (isPick ? 'PICK' : 'DROP') + '</span> ' +
        '<b class="tabular">' + H.escapeHtml(st.order_id) + '</b><br><span style="color:var(--text-2);font-size:11px;">' + H.escapeHtml(st.location_name || st.location_id) + '</span></div>' +
        '<div class="tabular" style="text-align:right;font-size:11px;"><b>' + st.arrival.slice(0, 5) + '</b><br><span style="color:var(--text-3);">' + (st.load_after ? st.load_after.weight_kg : 0) + ' kg</span></div></div>';
    }).join('');
  }

  // ── Urgent Order Modal + Retry + Reoptimize + EOD ───────────────────────
  var modalUrgent = document.getElementById('modal-urgent-order');
  document.getElementById('btn-open-urgent-modal').addEventListener('click', function () { modalUrgent.classList.add('open'); });
  document.getElementById('btn-close-urgent-modal').addEventListener('click', function () { modalUrgent.classList.remove('open'); });
  document.getElementById('btn-cancel-urgent').addEventListener('click', function () { modalUrgent.classList.remove('open'); });

  function attachLocationSuggest(inputId, listId, onSelect) {
    var inp = document.getElementById(inputId);
    var list = document.getElementById(listId);
    var tmr = null;
    function fetchAndShow(q) {
      var url = API_BASE + '/vrp/locations/suggest?q=' + encodeURIComponent(q) + (state.sessionId ? '&session_id=' + encodeURIComponent(state.sessionId) : '');
      fetch(url).then(function (r) { return r.json(); }).then(function (data) {
        var sugs = data.suggestions || [];
        if (!sugs.length) { list.classList.remove('open'); return; }
        list.innerHTML = sugs.map(function (s, i) {
          return '<div class="suggestion-item" data-idx="' + i + '"><span class="poi-type-badge">' + H.escapeHtml(s.source || 'LOC') + '</span><span>' + H.escapeHtml(s.label || s.raw_address || s.location_id) + '</span></div>';
        }).join('');
        list.classList.add('open');
        list.querySelectorAll('.suggestion-item').forEach(function (item) {
          item.addEventListener('click', function () {
            var chosen = sugs[parseInt(item.getAttribute('data-idx'), 10)];
            inp.value = chosen.raw_address || chosen.label || chosen.location_id;
            onSelect(chosen);
            list.classList.remove('open');
          });
        });
      }).catch(function () { });
    }
    inp.addEventListener('focus', function () { fetchAndShow(inp.value.trim()); });
    inp.addEventListener('input', function () { onSelect(null); clearTimeout(tmr); tmr = setTimeout(function () { fetchAndShow(inp.value.trim()); }, 180); });
    document.addEventListener('click', function (e) { if (!inp.contains(e.target) && !list.contains(e.target)) list.classList.remove('open'); });
  }
  attachLocationSuggest('ao-pickup', 'ao-pickup-sug', function (s) { state.selectedPickupLoc = s; });
  attachLocationSuggest('ao-delivery', 'ao-delivery-sug', function (s) { state.selectedDeliveryLoc = s; });

  document.getElementById('btn-verify-addr').addEventListener('click', function () {
    var p = document.getElementById('ao-pickup').value.trim();
    var d = document.getElementById('ao-delivery').value.trim();
    if (!p && !d) return;
    Promise.all([
      p ? fetch(API_BASE + '/vrp/locations/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ raw_address: p }) }).then(function (r) { return r.json(); }) : Promise.resolve(null),
      d ? fetch(API_BASE + '/vrp/locations/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ raw_address: d }) }).then(function (r) { return r.json(); }) : Promise.resolve(null)
    ]).then(function (res) {
      var msg = [];
      if (res[0]) msg.push('Pickup: ' + (res[0].verified ? 'VALID (' + res[0].resolved.tier + ')' : 'REJECTED (' + (res[0].resolved.reject_reason || 'INVALID') + ')'));
      if (res[1]) msg.push('Delivery: ' + (res[1].verified ? 'VALID (' + res[1].resolved.tier + ')' : 'REJECTED (' + (res[1].resolved.reject_reason || 'INVALID') + ')'));
      document.getElementById('add-order-feedback').textContent = msg.join(' | ');
    });
  });

  document.getElementById('btn-add-order').addEventListener('click', function () {
    if (!state.sessionId) return;
    var pVal = document.getElementById('ao-pickup').value.trim();
    var dVal = document.getElementById('ao-delivery').value.trim();
    var featRaw = document.getElementById('ao-features').value.trim();
    var reqFeats = featRaw ? featRaw.split(',').map(function (x) { return x.trim(); }).filter(Boolean) : [];
    var payload = {
      order_id: document.getElementById('ao-id').value.trim() || ('ORD_' + Date.now().toString().slice(-5)),
      current_time: document.getElementById('inp-current-time').value.trim() || '07:00',
      pickup: state.selectedPickupLoc ? { location_id: state.selectedPickupLoc.location_id, raw_address: pVal, lat: state.selectedPickupLoc.lat, lon: state.selectedPickupLoc.lon } : { raw_address: pVal },
      delivery: state.selectedDeliveryLoc ? { location_id: state.selectedDeliveryLoc.location_id, raw_address: dVal, lat: state.selectedDeliveryLoc.lat, lon: state.selectedDeliveryLoc.lon } : { raw_address: dVal },
      weight_kg: parseFloat(document.getElementById('ao-weight').value || '0'),
      volume_m3: parseFloat(document.getElementById('ao-vol').value || '0'),
      pallets: parseFloat(document.getElementById('ao-pallets').value || '0'),
      tw_pickup: document.getElementById('ao-tw-p').value.trim() || '08:00-18:00',
      tw_delivery: document.getElementById('ao-tw-d').value.trim() || '08:00-20:00',
      required_features: reqFeats
    };
    fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/orders/add', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
    }).then(function (r) { return r.json(); }).then(function (res) {
      var info = (res.decision || 'OK') + ' · ' + res.order_id + (res.reason_code ? ' (' + res.reason_code + ')' : '');
      document.getElementById('add-order-feedback').textContent = info;
      showToast(info, res.decision === 'REJECTED');
      if (res.plan) applyPlanUpdate(res.plan);
      if (res.decision === 'ACCEPTED') { state.selectedOrderId = res.order_id; renderTruckStage(); }
    }).catch(function () { showToast('Insert order failed.', true); });
  });

  document.getElementById('btn-retry-deferred').addEventListener('click', function () {
    if (!state.sessionId) return;
    var ct = document.getElementById('inp-current-time').value.trim() || '07:00';
    fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/deferred/retry-due?current_time=' + encodeURIComponent(ct), { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        showToast('Retried ' + (res.retried_count || 0) + ' orders: accepted ' + ((res.accepted_ids || []).length) + '.');
        if (res.plan) applyPlanUpdate(res.plan);
      });
  });

  document.getElementById('btn-reoptimize').addEventListener('click', function () {
    if (!state.sessionId) return;
    var ct = document.getElementById('inp-current-time').value.trim() || '07:00';
    fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/reoptimize?current_time=' + encodeURIComponent(ct), { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        showToast('Re-optimized (30m Freeze preserved until ' + (res.freeze_until || '--') + ').');
        if (res && res.routes) applyPlanUpdate(res);
      });
  });

  var modalEod = document.getElementById('modal-eod');
  document.getElementById('btn-end-of-day').addEventListener('click', function () {
    if (!state.sessionId || !state.plan) return;
    document.getElementById('eod-summary-text').textContent = 'Session ' + state.sessionId + ' · ' + (state.plan.deferred_queue || []).length + ' DEFERRED orders will be moved to Next-Day Backlog.';
    modalEod.classList.add('open');
  });
  document.getElementById('btn-close-eod').addEventListener('click', function () { modalEod.classList.remove('open'); });
  document.getElementById('btn-cancel-eod').addEventListener('click', function () { modalEod.classList.remove('open'); });
  document.getElementById('btn-confirm-eod').addEventListener('click', function () {
    if (!state.sessionId) return;
    fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/end-of-day', { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        modalEod.classList.remove('open');
        showToast('End of Day complete: moved ' + (res.moved_to_next_day || 0) + ' orders to Next-Day Backlog.');
        if (res.plan) applyPlanUpdate(res.plan);
      });
  });

  loadFleetCatalog('');

  // ── Tab 2: Route Finder (Phase 1-5 preserved) ───────────────────────────
  var markerA = null, markerB = null, routePolyline = null, comparePolyline = null, weatherLayer = null;
  var clickPhase = 'A', transportMode = 1, searchTimeout = null;
  var routingMap = L.map('map', { center: [47.6062, -122.3321], zoom: 12, zoomControl: true, preferCanvas: true });
  createOsmLightLayer().addTo(routingMap);

  function makePinIcon(color, label) {
    return L.divIcon({
      className: '',
      html: '<div style="width:28px;height:28px;background:' + color + ';border:2px solid #fff;border-radius:50% 50% 50% 0;transform:rotate(-45deg);box-shadow:0 2px 8px rgba(0,0,0,0.3);display:flex;align-items:center;justify-content:center;font-family:Urbanist,sans-serif;"><span style="transform:rotate(45deg);font-size:11px;font-weight:700;color:#fff;">' + label + '</span></div>',
      iconSize: [28, 28], iconAnchor: [14, 28]
    });
  }
  var iconA = makePinIcon('#16A34A', 'A'), iconB = makePinIcon('#DC2626', 'B');

  routingMap.on('click', function (e) {
    if (clickPhase === 'A') setWaypointA(e.latlng.lat, e.latlng.lng, e.latlng.lat.toFixed(5) + ', ' + e.latlng.lng.toFixed(5));
    else setWaypointB(e.latlng.lat, e.latlng.lng, e.latlng.lat.toFixed(5) + ', ' + e.latlng.lng.toFixed(5));
  });

  function clearRouteLayers() {
    if (routePolyline) { routingMap.removeLayer(routePolyline); routePolyline = null; }
    if (comparePolyline) { routingMap.removeLayer(comparePolyline); comparePolyline = null; }
    document.getElementById('result-card').classList.remove('visible');
  }
  function setWaypointA(lat, lon, label) {
    clearRouteLayers(); if (markerA) routingMap.removeLayer(markerA);
    markerA = L.marker([lat, lon], { icon: iconA }).addTo(routingMap).bindPopup('<b>Point A</b><br>' + H.escapeHtml(label));
    var el = document.getElementById('wp-a-info'); el.textContent = label; el.classList.remove('empty');
    clickPhase = 'B'; updatePills(); updateRouteButton();
  }
  function setWaypointB(lat, lon, label) {
    clearRouteLayers(); if (markerB) routingMap.removeLayer(markerB);
    markerB = L.marker([lat, lon], { icon: iconB }).addTo(routingMap).bindPopup('<b>Point B</b><br>' + H.escapeHtml(label));
    var el = document.getElementById('wp-b-info'); el.textContent = label; el.classList.remove('empty');
    clickPhase = 'A'; updatePills(); updateRouteButton();
  }
  function clearWaypoint(which) {
    if (which === 'a') {
      if (markerA) { routingMap.removeLayer(markerA); markerA = null; }
      var el = document.getElementById('wp-a-info'); el.textContent = 'Click map to select Point A'; el.classList.add('empty'); clickPhase = 'A';
    } else {
      if (markerB) { routingMap.removeLayer(markerB); markerB = null; }
      var el2 = document.getElementById('wp-b-info'); el2.textContent = 'Click map to select Point B'; el2.classList.add('empty'); if (markerA) clickPhase = 'B';
    }
    clearRouteLayers(); updatePills(); updateRouteButton();
  }
  function updatePills() {
    var pa = document.getElementById('pill-a'), pb = document.getElementById('pill-b');
    pa.classList.remove('active-a'); pb.classList.remove('active-b');
    if (markerA && markerB) { pa.textContent = 'Point A Selected'; pb.textContent = 'Point B Selected'; }
    else if (clickPhase === 'A') { pa.classList.add('active-a'); pa.textContent = 'Select Point A'; pb.textContent = 'Wait Point B'; }
    else { pb.classList.add('active-b'); pa.textContent = 'Point A Selected'; pb.textContent = 'Select Point B'; }
  }
  function updateRouteButton() {
    var ready = !!(markerA && markerB);
    document.getElementById('btn-route').disabled = !ready;
    document.getElementById('btn-compare').disabled = !ready;
  }
  document.getElementById('btn-clear-a').onclick = function () { clearWaypoint('a'); };
  document.getElementById('btn-clear-b').onclick = function () { clearWaypoint('b'); };

  var poiInput = document.getElementById('poi-search'), suggList = document.getElementById('suggestion-list');
  poiInput.addEventListener('input', function () {
    clearTimeout(searchTimeout);
    var q = poiInput.value.trim();
    if (q.length < 2) { suggList.classList.remove('open'); return; }
    searchTimeout = setTimeout(function () {
      fetch(API_BASE + '/search?q=' + encodeURIComponent(q) + '&limit=8').then(function (r) { return r.json(); }).then(function (data) {
        var items = data.results || [];
        if (!items.length) { suggList.classList.remove('open'); return; }
        suggList.innerHTML = items.map(function (p) {
          return '<div class="suggestion-item" data-lat="' + p.lat + '" data-lon="' + p.lon + '" data-name="' + H.escapeHtml(p.name) + '"><span class="poi-type-badge">' + H.escapeHtml(p.type || 'POI') + '</span><span>' + H.escapeHtml(p.name) + '</span></div>';
        }).join('');
        suggList.classList.add('open');
        suggList.querySelectorAll('.suggestion-item').forEach(function (el) {
          el.addEventListener('click', function () {
            var lat = parseFloat(el.getAttribute('data-lat')), lon = parseFloat(el.getAttribute('data-lon')), name = el.getAttribute('data-name');
            suggList.classList.remove('open'); poiInput.value = name; routingMap.setView([lat, lon], 14);
            if (clickPhase === 'A') setWaypointA(lat, lon, name); else setWaypointB(lat, lon, name);
          });
        });
      }).catch(function () { });
    }, 220);
  });

  function renderRoutingResult(data, elapsed) {
    clearRouteLayers();
    var coords = data.polyline ? H.decodePolyline5(data.polyline) : data.path_coords;
    if (!coords || coords.length < 2) { showToast('No route found.', true); return; }
    routePolyline = L.polyline(coords, { color: '#0284C7', weight: 5, opacity: 0.92 }).addTo(routingMap);
    document.getElementById('res-dist').textContent = (data.distance_m / 1000).toFixed(2) + ' km';
    document.getElementById('res-time').textContent = H.formatTime(data.time_s);
    document.getElementById('res-pts').textContent = coords.length + ' pts';
    document.getElementById('res-qtime').textContent = (data.query_time_ms !== undefined ? Math.round(data.query_time_ms) : elapsed) + ' ms';
    document.getElementById('res-snap').textContent = (data.snap_a_dist_m !== undefined ? Math.round(data.snap_a_dist_m) + 'm / ' + Math.round(data.snap_b_dist_m) + 'm' : '--');
    document.getElementById('result-card').classList.add('visible');
    routingMap.fitBounds(routePolyline.getBounds(), { padding: [45, 45] });
  }

  document.getElementById('btn-route').onclick = function () {
    if (!markerA || !markerB) return;
    var a = markerA.getLatLng(), b = markerB.getLatLng(), btn = this, t0 = performance.now();
    btn.disabled = true; btn.textContent = 'Routing...';
    fetch(API_BASE + '/route/coords?format=polyline', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lat_a: a.lat, lon_a: a.lng, lat_b: b.lat, lon_b: b.lng, mode: transportMode })
    }).then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || 'Error'); return j; }); })
      .then(function (data) { renderRoutingResult(data, Math.round(performance.now() - t0)); })
      .catch(function (err) { showToast('Routing failed: ' + err.message, true); })
      .finally(function () { btn.disabled = false; btn.textContent = 'Find Route'; });
  };

  document.getElementById('btn-weather-layer').onclick = function () {
    if (weatherLayer) { routingMap.removeLayer(weatherLayer); weatherLayer = null; return; }
    fetch(API_BASE + '/weather/cells').then(function (r) { return r.json(); }).then(function (gj) {
      weatherLayer = L.geoJSON(gj, {
        style: function (f) {
          var lvl = f.properties.rain_level;
          var col = lvl === 'extreme' ? '#DC2626' : (lvl === 'heavy' ? '#EA580C' : (lvl === 'moderate' ? '#D97706' : '#0284C7'));
          return { color: col, weight: 1, fillColor: col, fillOpacity: 0.22 };
        }
      }).addTo(routingMap);
    }).catch(function () { showToast('Failed to load rain grid.', true); });
  };

  document.getElementById('btn-compare').onclick = function () {
    if (!markerA || !markerB) return;
    var a = markerA.getLatLng(), b = markerB.getLatLng();
    var body = JSON.stringify({ lat_a: a.lat, lon_a: a.lng, lat_b: b.lat, lon_b: b.lng, mode: transportMode });
    Promise.all([
      fetch(API_BASE + '/route/coords?format=polyline&metric=base', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body }).then(function (r) { return r.json(); }),
      fetch(API_BASE + '/route/coords?format=polyline&metric=current', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body }).then(function (r) { return r.json(); })
    ]).then(function (res) {
      var dry = res[0], rain = res[1];
      renderRoutingResult(rain, 0);
      var dryCoords = dry.polyline ? H.decodePolyline5(dry.polyline) : dry.path_coords;
      if (dryCoords && dryCoords.length >= 2) {
        comparePolyline = L.polyline(dryCoords, { color: '#0284C7', weight: 4, opacity: 0.75, dashArray: '6,6' }).addTo(routingMap);
      }
      var diff = (rain.time_s || 0) - (dry.time_s || 0);
      showToast('Dry: ' + H.formatTime(dry.time_s) + ' vs Rain: ' + H.formatTime(rain.time_s) + ' (' + (diff >= 0 ? '+' : '') + diff.toFixed(0) + 's)');
    }).catch(function () { showToast('Comparison failed.', true); });
  };

  function checkHealth() {
    fetch(API_BASE + '/health').then(function (r) { return r.json(); }).then(function (d) {
      var dot = document.getElementById('status-dot'), txt = document.getElementById('status-text');
      if (d.cch_loaded && d.snap_loaded) {
        dot.className = 'status-dot online';
        txt.textContent = 'CCH OK · Snap OK · DB OK · v' + (d.metric_version || 1);
      } else {
        dot.className = 'status-dot loading';
        txt.textContent = 'Loading CCH data...';
      }
    }).catch(function () {
      document.getElementById('status-dot').className = 'status-dot error';
      document.getElementById('status-text').textContent = 'API disconnected';
    });
  }
  // ── Phase 6.1-D: Unified Simulation (All-Fleet Map + 4-Wave Weather Scenario) ─
  var _simTimer = null;
  var _simStepsSinceBackend = 0;
  var _simInFlight = false;
  var _simFiredWaves = {};

  var SIM_WEATHER_WAVES = [
    { mins: 8 * 60, hhmm: '08:00', wave: 'light', label: 'Wave 1 — Light Drizzle (minor)' },
    { mins: 8 * 60 + 30, hhmm: '08:30', wave: 'storm', label: 'Wave 2 — Heavy Storm (major)' },
    { mins: 9 * 60 + 15, hhmm: '09:15', wave: 'minor_shift', label: 'Wave 3 — Minor Shift (minor)' },
    { mins: 10 * 60, hhmm: '10:00', wave: 'clear', label: 'Wave 4 — Clear Sky (restore)' }
  ];

  function formatMinToHHMMSS(mins) {
    var hh = String(Math.floor(mins / 60)).padStart(2, '0');
    var mm = String(mins % 60).padStart(2, '0');
    return hh + ':' + mm + ':00';
  }

  function stepRollingTick(forceReopt) {
    if (!state.sessionId || !state.plan || _simInFlight) return Promise.resolve();
    var inpT = document.getElementById('inp-current-time');
    var prevMins = H.hhmmToMinutes(inpT.value.trim() || state.plan.current_time || '07:00');
    var mins = prevMins + 2;
    if (mins > 20 * 60) {
      clearInterval(_simTimer); _simTimer = null;
      document.getElementById('btn-sim-toggle').innerHTML = '&#9654; Simulation';
      showToast('Simulation reached 20:00 shift end.');
      return Promise.resolve();
    }
    var hhmm = formatMinToHHMMSS(mins).slice(0, 5);
    inpT.value = hhmm;
    state.plan.current_time = formatMinToHHMMSS(mins);
    document.getElementById('hdr-time').textContent = state.plan.current_time;

    // Cập nhật vị trí tất cả xe & polyline mượt mỗi tick UI
    if (mapModal.classList.contains('open') && state.selectedVehicleId) {
      drawMapPopupRoutes(true);
    }
    if (state.activeDockTab === 'gantt') {
      renderDockBody();
    }

    // Kiểm tra xem có chạm mốc Weather Wave tiếp theo không
    var dueWave = null;
    for (var wi = 0; wi < SIM_WEATHER_WAVES.length; wi++) {
      var w = SIM_WEATHER_WAVES[wi];
      if (mins >= w.mins && !_simFiredWaves[w.hhmm]) {
        dueWave = w;
        _simFiredWaves[w.hhmm] = true;
        break;
      }
    }

    if (dueWave) {
      _simInFlight = true;
      _simStepsSinceBackend = 0;
      showToast(dueWave.label + ' at ' + dueWave.hhmm + '...');
      return fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/weather-wave', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ wave: dueWave.wave, current_time: dueWave.hhmm, customize_cch: true })
      })
        .then(function (r) { return r.json(); })
        .then(function (res) {
          if (res && res.plan) applyPlanUpdate(res.plan);
          if (res && res.metric_sync) {
            var ms = res.metric_sync;
            showToast(dueWave.label + ': ETA drift ' + ms.max_eta_drift_min + 'm' + (res.reoptimized ? ' -> Re-optimized (30m freeze)!' : ' -> Skipped re-opt'));
          }
          if (mapModal.classList.contains('open') && state.selectedVehicleId) {
            return openMapPopup(state.selectedVehicleId, true).then(function () { return res; });
          }
          return res;
        })
        .catch(function () { showToast(dueWave.label + ' failed.', true); })
        .finally(function () { _simInFlight = false; });
    }

    _simStepsSinceBackend += 2;
    if (!forceReopt && _simStepsSinceBackend < 15) {
      return Promise.resolve();
    }
    _simStepsSinceBackend = 0;
    _simInFlight = true;

    return fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/tick?current_time=' + encodeURIComponent(hhmm) + '&force_reopt=' + (forceReopt ? 'true' : 'false'), { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res && res.plan) applyPlanUpdate(res.plan);
        if (mapModal.classList.contains('open') && state.selectedVehicleId) {
          return openMapPopup(state.selectedVehicleId, true).then(function () { return res; });
        }
        return res;
      })
      .finally(function () { _simInFlight = false; });
  }

  document.getElementById('btn-sim-toggle').addEventListener('click', function () {
    if (!state.sessionId || !state.plan) return;
    if (_simTimer) {
      clearInterval(_simTimer); _simTimer = null;
      this.innerHTML = '&#9654; Simulation';
      showToast('Simulation paused.');
    } else {
      this.innerHTML = '&#9208; Pause Sim';
      _simStepsSinceBackend = 0;
      _simInFlight = false;
      var curT = H.hhmmToMinutes(document.getElementById('inp-current-time').value.trim() || state.plan.current_time || '07:00');
      SIM_WEATHER_WAVES.forEach(function (w) {
        if (curT > w.mins) _simFiredWaves[w.hhmm] = true;
        else delete _simFiredWaves[w.hhmm];
      });
      // Tự động mở All-Fleet Map để quan sát lộ trình tất cả các xe qua từng Wave
      state.mapMode = 'all';
      var focusVid = state.selectedVehicleId || ((state.plan.routes && state.plan.routes[0]) ? state.plan.routes[0].vehicle_id : null);
      if (focusVid) openMapPopup(focusVid, false);
      showToast('Simulation started (All Fleet · 4 Weather Waves: 08:00, 08:30, 09:15, 10:00)');
      stepRollingTick(false);
      _simTimer = setInterval(function () { stepRollingTick(false); }, 400);
    }
  });

  function initInfoPopovers() {
    var pop = document.getElementById('info-popover');
    if (!pop) return;
    function showPop(btn) {
      var text = btn.getAttribute('data-tip');
      if (!text) return;
      pop.textContent = text;
      pop.classList.add('visible');
      var r = btn.getBoundingClientRect();
      var pw = pop.offsetWidth || 260;
      var ph = pop.offsetHeight || 60;
      var left = Math.max(10, Math.min(window.innerWidth - pw - 10, r.left + r.width / 2 - pw / 2));
      var top = (r.bottom + ph + 10 < window.innerHeight) ? (r.bottom + 8) : (r.top - ph - 8);
      pop.style.left = left + 'px';
      pop.style.top = Math.max(10, top) + 'px';
    }
    function hidePop() { pop.classList.remove('visible'); }
    document.querySelectorAll('.info-tip-btn').forEach(function (btn) {
      btn.addEventListener('mouseenter', function () { showPop(btn); });
      btn.addEventListener('mouseleave', hidePop);
      btn.addEventListener('click', function (e) {
        e.preventDefault(); e.stopPropagation();
        if (pop.classList.contains('visible') && pop.textContent === btn.getAttribute('data-tip')) hidePop();
        else showPop(btn);
      });
    });
    document.addEventListener('click', hidePop);
  }
  initInfoPopovers();

  checkHealth();
  setInterval(checkHealth, 30000);
})();
