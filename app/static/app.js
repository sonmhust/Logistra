/* Logistra — Fleet Orchestration Frontend Controller (English UI) */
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

  var _VERIFY_REJECT_LABELS = {
    ZIP_CENTROID_REJECTED: 'include a street name or landmark (ZIP code alone is too broad)',
    ADDRESS_NOT_FOUND_NO_ZIP_FALLBACK: 'address not found on the Washington service map',
    OUT_OF_WASHINGTON_SERVICE_AREA: 'outside the Washington State delivery area',
    GEOCODER_DB_UNAVAILABLE: 'address service temporarily unavailable'
  };

  var _REASON_BADGE_LABELS = {
    CAPACITY_EXCEEDED: 'Capacity Full',
    TIME_WINDOW_INFEASIBLE: 'Time Window',
    INFEASIBLE_TIME_WINDOW: 'Window Conflict',
    NO_COMPATIBLE_VEHICLE: 'No Truck Match',
    UNREACHABLE_PAIR: 'No Route Path',
    UNPROFITABLE_VS_PENALTY: 'Cost Threshold',
    STANDARD_DEFERRED_TO_NEXT_DAY: 'Queued',
    MARGINAL_COST_EXCEEDS_EXPRESS_FEE: 'High Cost',
    GEOCODING_REJECTED: 'Address Issue',
    ADDRESS_VERIFY_FAILED: 'Address Issue',
    DUPLICATE_ORDER_ID: 'Duplicate ID'
  };

  function _formatVerifyError(label, vr) {
    var resolved = (vr && vr.resolved) || {};
    var rawReason = String(resolved.reject_reason || '');
    var reasonText = _VERIFY_REJECT_LABELS[rawReason];
    if (!reasonText && rawReason.indexOf('PROVIDED_COORDS_') === 0) {
      reasonText = 'coordinates could not be matched to a road';
    }
    return label + ': ' + (reasonText || 'could not verify this address');
  }

  function _formatReasonBadge(code) {
    if (!code) return 'Pending';
    return _REASON_BADGE_LABELS[code] || H.formatFeatureLabel(code);
  }

  function _formatReasonDetail(code, rawDetail) {
    var explained = H.explainReasonCode(code);
    if (explained && explained !== code) return explained;
    return rawDetail || _formatReasonBadge(code);
  }

  function _setUrgentFeedback(text, tone) {
    var el = document.getElementById('add-order-feedback');
    if (!el) return;
    el.textContent = text;
    el.classList.remove('is-ok', 'is-warn', 'is-err');
    if (tone === 'ok') el.classList.add('is-ok');
    else if (tone === 'warn') el.classList.add('is-warn');
    else if (tone === 'err') el.classList.add('is-err');
  }

  function createOsmLightLayer() {
    var tl = L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
      attribution: '&copy; OpenStreetMap',
      maxZoom: 19,
      keepBuffer: 10,
      updateWhenIdle: false,
      updateWhenZooming: true,
      updateInterval: 80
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

  // ── Ribbon Dropdowns (Import, Export, Actions, Fleet & Options) ─────────
  var importBtn = document.getElementById('btn-import-menu');
  var importMenu = document.getElementById('import-menu');
  var xlsxBtn = document.getElementById('btn-xlsx-menu');
  var xlsxMenu = document.getElementById('xlsx-menu');
  var exportTplWrap = document.getElementById('export-template-wrap');
  var exportTplParentBtn = document.getElementById('btn-export-template-parent');
  var actionsBtn = document.getElementById('btn-actions-menu');
  var actionsMenu = document.getElementById('actions-menu');
  var fleetPopBtn = document.getElementById('btn-fleet-filter-pop');
  var fleetPopover = document.getElementById('fleet-popover');
  var optsBtn = document.getElementById('btn-solver-opts');
  var optsMenu = document.getElementById('solver-opts-menu');

  function closeAllMenus(exceptTarget) {
    [importMenu, xlsxMenu, actionsMenu, fleetPopover, optsMenu].forEach(function (m) {
      if (!m) return;
      if (exceptTarget && (m === exceptTarget || m.contains(exceptTarget))) return;
      m.classList.remove('open');
    });
    if (exportTplWrap && (!exceptTarget || !exportTplWrap.contains(exceptTarget))) {
      exportTplWrap.classList.remove('open');
    }
    if (fleetPopBtn) {
      fleetPopBtn.setAttribute('aria-expanded', (fleetPopover && fleetPopover.classList.contains('open')) ? 'true' : 'false');
    }
  }

  function _bindDropdownToggle(trigger, menu, onToggle) {
    if (!trigger || !menu) return;
    trigger.addEventListener('click', function (e) {
      e.stopPropagation();
      var willOpen = !menu.classList.contains('open');
      closeAllMenus();
      if (willOpen) menu.classList.add('open');
      if (onToggle) onToggle(willOpen);
    });
    menu.addEventListener('click', function (e) { e.stopPropagation(); });
  }

  _bindDropdownToggle(importBtn, importMenu);
  _bindDropdownToggle(xlsxBtn, xlsxMenu);
  _bindDropdownToggle(actionsBtn, actionsMenu);
  if (actionsMenu) {
    actionsMenu.addEventListener('click', function (e) {
      if (e.target && e.target.closest && e.target.closest('.dropdown-item')) {
        setTimeout(function () { closeAllMenus(); }, 0);
      }
    });
  }
  _bindDropdownToggle(fleetPopBtn, fleetPopover, function (open) {
    if (fleetPopBtn) fleetPopBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
  });
  _bindDropdownToggle(optsBtn, optsMenu);

  if (exportTplParentBtn && exportTplWrap) {
    var _tplHoverTimer = null;
    exportTplWrap.addEventListener('mouseenter', function () {
      clearTimeout(_tplHoverTimer);
      exportTplWrap.classList.add('open');
    });
    exportTplWrap.addEventListener('mouseleave', function () {
      clearTimeout(_tplHoverTimer);
      _tplHoverTimer = setTimeout(function () { exportTplWrap.classList.remove('open'); }, 180);
    });
    exportTplParentBtn.addEventListener('click', function (e) {
      e.stopPropagation();
      clearTimeout(_tplHoverTimer);
      exportTplWrap.classList.toggle('open');
    });
  }
  document.addEventListener('click', function () { closeAllMenus(); });

  function switchDockTab(dockName) {
    var tab = document.querySelector('.gantt-card .nav-tab[data-dock="' + dockName + '"]');
    if (tab) tab.click();
  }

  document.getElementById('btn-import-trucks-item').addEventListener('click', function () {
    closeAllMenus();
    document.getElementById('fleet-xlsx-file').click();
  });
  document.getElementById('btn-import-orders-item').addEventListener('click', function () {
    closeAllMenus();
    document.getElementById('orders-xlsx-file').click();
  });
  document.getElementById('btn-export-updated-orders').addEventListener('click', function () {
    if (!state.sessionId) { showToast('Run planning first before exporting Updated Orders.', true); return; }
    closeAllMenus();
    window.location.href = API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/orders/export-xlsx';
  });
  document.getElementById('btn-export-backlog').addEventListener('click', function () {
    if (!state.sessionId) { showToast('Run planning first before exporting Next-Day Backlog.', true); return; }
    closeAllMenus();
    if (typeof switchDockTab === 'function') switchDockTab('backlog');
    window.location.href = API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/backlog/export-xlsx';
  });

  // ── State ───────────────────────────────────────────────────────────────
  var state = {
    sessionId: null,
    plan: null,
    catalogTypes: [],
    allCatalogTypes: [],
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
    selectedDeliveryLoc: null,
    pendingChanges: [],
    replanMode: 'live_freeze',
    editingOrderOrig: null,
    editPickupLoc: null,
    editDeliveryLoc: null,
    orderIdSet: new Set()
  };

  var fleetMap = null;
  var fleetStaticGroup = null;
  var fleetRouteDynamicGroup = null;
  var fleetStopMarkersGroup = null;
  var fleetStopMarkersByKey = {};
  var fleetOtherTruckMarkers = {};
  var fleetOtherRoutePolylines = {};
  var fleetTruckMarker = null;
  var fleetFocusPulseMarker = null;
  var _renderedFleetSig = '';
  var _isMapFlying = false;
  var _preloadedTileUrls = {};
  var _tilePreloadQueue = [];
  var _tilePreloadInFlight = 0;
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
      fleetMap = L.map('fleet-map', {
        center: [47.6062, -122.3321],
        zoom: 11,
        preferCanvas: true,
        fadeAnimation: false,
        zoomSnap: 1,
        zoomDelta: 1
      });
      createOsmLightLayer().addTo(fleetMap);
      fleetStaticGroup = L.layerGroup().addTo(fleetMap);
      fleetRouteDynamicGroup = L.layerGroup().addTo(fleetMap);
      fleetStopMarkersGroup = L.layerGroup().addTo(fleetMap);
    }
  }

  function _enqueueTilePreload(z, x, y) {
    var maxT = 1 << z;
    if (x < 0 || y < 0 || x >= maxT || y >= maxT) return;
    var url = 'https://tile.openstreetmap.org/' + z + '/' + x + '/' + y + '.png';
    if (_preloadedTileUrls[url] || _tilePreloadQueue.length >= 600) return;
    _preloadedTileUrls[url] = true;
    _tilePreloadQueue.push(url);
  }

  function _pumpTilePreload() {
    while (_tilePreloadInFlight < 4 && _tilePreloadQueue.length > 0) {
      var url = _tilePreloadQueue.shift();
      _tilePreloadInFlight += 1;
      var img = new Image();
      img.onload = img.onerror = function () {
        _tilePreloadInFlight = Math.max(0, _tilePreloadInFlight - 1);
        if (_tilePreloadQueue.length > 0) _pumpTilePreload();
      };
      img.src = url;
    }
  }

  function _preloadPlanMapTiles(planData) {
    if (!planData || !(planData.routes || []).length) return;
    var pts = [];
    var seenPt = {};
    var addPt = function (lat, lon) {
      if (typeof lat !== 'number' || typeof lon !== 'number' || isNaN(lat) || isNaN(lon)) return;
      var k = lat.toFixed(3) + ',' + lon.toFixed(3);
      if (seenPt[k]) return;
      seenPt[k] = true;
      pts.push([lat, lon]);
    };
    (planData.routes || []).forEach(function (rt) {
      (rt.stops || []).forEach(function (st) { addPt(st.lat, st.lon); });
      var geo = state.geoCache[rt.vehicle_id];
      if (geo && geo.waypoints) {
        geo.waypoints.forEach(function (wp) { addPt(wp.lat, wp.lon); });
      }
    });
    if (!pts.length) pts.push([47.6062, -122.3321], [47.2529, -122.4443]);

    var minLat = 90, maxLat = -90, minLon = 180, maxLon = -180;
    pts.forEach(function (p) {
      if (p[0] < minLat) minLat = p[0];
      if (p[0] > maxLat) maxLat = p[0];
      if (p[1] < minLon) minLon = p[1];
      if (p[1] > maxLon) maxLon = p[1];
    });
    var toX = function (lon, z) { return Math.floor((lon + 180) / 360 * (1 << z)); };
    var toY = function (lat, z) {
      var r = lat * Math.PI / 180;
      return Math.floor((1 - Math.log(Math.tan(r) + 1 / Math.cos(r)) / Math.PI) / 2 * (1 << z));
    };
    pts.forEach(function (p) {
      var cx = toX(p[1], 14), cy = toY(p[0], 14);
      for (var dx = -1; dx <= 1; dx++) {
        for (var dy = -1; dy <= 1; dy++) _enqueueTilePreload(14, cx + dx, cy + dy);
      }
    });
    [11, 12, 13].forEach(function (z) {
      var x0 = toX(minLon, z), x1 = toX(maxLon, z);
      var y0 = toY(maxLat, z), y1 = toY(minLat, z);
      for (var x = x0; x <= x1; x++) {
        for (var y = y0; y <= y1; y++) _enqueueTilePreload(z, x, y);
      }
    });
    _pumpTilePreload();
  }

  function _preloadAllFleetGeometries(planData) {
    if (!state.sessionId || !planData || !(planData.routes || []).length) return;
    var uncached = (planData.routes || [])
      .map(function (r) { return r.vehicle_id; })
      .filter(function (vid) { return !state.geoCache[vid]; });
    if (!uncached.length) {
      _preloadPlanMapTiles(planData);
      return;
    }
    fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/geometry-batch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ vehicle_ids: uncached })
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (res && res.ok && res.geometries) {
          Object.keys(res.geometries).forEach(function (vid) {
            if (!state.geoCache[vid]) state.geoCache[vid] = res.geometries[vid];
          });
        }
        _preloadPlanMapTiles(planData);
      })
      .catch(function () { _preloadPlanMapTiles(planData); });
  }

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

  function uploadFleetCatalogFile(f) {
    if (!f) return;
    var fd = new FormData();
    fd.append('file', f);
    fetch(API_BASE + '/vrp/vehicle-types/import-xlsx', { method: 'POST', body: fd })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.detail) throw new Error(d.detail);
        if (d.ok === false && d.issues && d.issues.length) throw new Error(d.issues[0].message || 'Invalid workbook format');
        var cnt = d.count || 0;
        showToast('Loaded ' + cnt + ' vehicle ' + (cnt === 1 ? 'type.' : 'types.'));
        loadFleetCatalog(document.getElementById('fleet-search-q').value.trim());
      })
      .catch(function (err) { showToast('Could not import file: ' + err.message, true); });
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
    if (f) showToast('Ready to plan orders from ' + f.name + '.');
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
      if (!q) state.allCatalogTypes = state.catalogTypes.slice();
      renderFleetCatalog();
      updateActiveVehicleBadge();
      updateImportBadge();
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

  function showPlanningOverlay(estimatedMs) {
    _planOverlayStart = performance.now();
    _planOverlayEstMs = estimatedMs || 5000;

    var overlay = document.getElementById('planning-overlay');
    var fill    = document.getElementById('planning-bar-fill');
    var pctEl   = document.getElementById('planning-pct');
    var etaEl   = document.getElementById('planning-eta');

    overlay.classList.add('active');
    fill.style.width = '0%';
    pctEl.textContent = '0%';
    etaEl.textContent = 'Estimating\u2026';
    _renderPlanningStepper(0, false);

    _planOverlayTimer = setInterval(function () {
      var elapsed = performance.now() - _planOverlayStart;
      var ratio   = Math.min(elapsed / _planOverlayEstMs, 1.0);
      var eased   = 1 - Math.pow(1 - ratio, 2.6);
      var displayPct = Math.min(Math.round(eased * 96), 96);

      fill.style.width = displayPct + '%';
      pctEl.textContent = displayPct + '%';
      _renderPlanningStepper(displayPct, false);

      var remainMs = Math.max(0, _planOverlayEstMs - elapsed);
      etaEl.textContent = remainMs < 1000 ? 'Almost done\u2026' : ('Est. ' + Math.ceil(remainMs / 1000) + 's remaining');
    }, 120);
  }

  function completePlanningOverlay(callback) {
    clearInterval(_planOverlayTimer);
    var fill  = document.getElementById('planning-bar-fill');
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

  function _setBtnLabel(btn, text) {
    if (!btn) return;
    var sp = btn.querySelector('span');
    if (sp) sp.textContent = text;
    else btn.textContent = text;
  }

  document.getElementById('btn-cancel-plan').addEventListener('click', function () {
    _planCancelled = true;
    if (_planAbortController) {
      try { _planAbortController.abort(); } catch (e) {}
      _planAbortController = null;
    }
    hidePlanningOverlay();
    var btn = document.getElementById('btn-run-plan');
    if (btn) { btn.disabled = false; _setBtnLabel(btn, 'Run Planning'); }
    var btnApply = document.getElementById('btn-pending-apply');
    if (btnApply) { btnApply.disabled = false; btnApply.textContent = 'Apply & Re-plan'; }
    showToast('Planning stopped.');
  });

  function setRouteSidebarOpen(open) {
    var sb = document.getElementById('load-planning-sidebar');
    var bd = document.getElementById('route-overlay-backdrop');
    var btn = document.getElementById('btn-toggle-route-sidebar');
    if (!sb) return;
    sb.classList.toggle('open', !!open);
    sb.setAttribute('aria-hidden', open ? 'false' : 'true');
    if (bd) {
      bd.classList.toggle('open', !!open);
      bd.setAttribute('aria-hidden', open ? 'false' : 'true');
    }
    if (btn) {
      _setBtnLabel(btn, open ? 'Hide Route' : 'Show Route');
      btn.classList.toggle('open', !!open);
    }
  }
  document.getElementById('btn-toggle-route-sidebar').addEventListener('click', function () {
    var sb = document.getElementById('load-planning-sidebar');
    setRouteSidebarOpen(!(sb && sb.classList.contains('open')));
  });
  document.getElementById('btn-close-route-sidebar').addEventListener('click', function () {
    setRouteSidebarOpen(false);
  });
  var routeBackdrop = document.getElementById('route-overlay-backdrop');
  if (routeBackdrop) {
    routeBackdrop.addEventListener('click', function () { setRouteSidebarOpen(false); });
  }
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') {
      var sb = document.getElementById('load-planning-sidebar');
      if (sb && sb.classList.contains('open')) setRouteSidebarOpen(false);
    }
  });

  // Estimate based on file size (rough heuristic: ~25ms per KB, min 2s, max 25s)
  function estimatePlanMs(fileBytes) {
    var kb = fileBytes / 1024;
    return Math.min(Math.max(kb * 25, 2000), 25000);
  }

  // ── Planning Execution ──────────────────────────────────────────────────
  document.getElementById('btn-run-plan').addEventListener('click', function () {
    var f = document.getElementById('orders-xlsx-file').files[0];
    if (!f) { showToast('Please import an Orders List (.xlsx) before running planning.', true); return; }
    if (!state.catalogTypes || state.catalogTypes.length === 0) {
      showToast('No trucks available yet. Please import Vehicle Types (.xlsx) first.', true);
      return;
    }
    var btn = this;
    btn.disabled = true; _setBtnLabel(btn, 'Solving\u2026');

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
          state.pendingChanges = [];
          state.selectedVehicleId = (data.routes && data.routes[0]) ? data.routes[0].vehicle_id : null;
          state.selectedOrderId = null;

          ['btn-retry-deferred', 'btn-reoptimize', 'btn-reoptimize-preshift', 'btn-end-of-day', 'btn-open-urgent-modal', 'btn-add-order', 'btn-stage-add-order', 'btn-export-backlog', 'btn-export-updated-orders', 'btn-open-map-popup', 'btn-toggle-route-sidebar', 'btn-sim-toggle'].forEach(function (id) {
            var el = document.getElementById(id);
            if (el) el.disabled = false;
          });
          applyPlanUpdate(data);
          renderPendingTray();
          var msVal = data.solve_ms || 0;
          var timeLabel = msVal >= 1000 ? (msVal / 1000).toFixed(1) + 's' : (msVal + ' ms');
          showToast('Scheduled ' + data.summary.served_orders + ' of ' + data.summary.total_orders + ' orders in ' + timeLabel + '.');
        });
      })
      .catch(function (err) {
        if (_planCancelled || (err && err.name === 'AbortError')) return;
        hidePlanningOverlay();
        showToast('Could not complete planning: ' + err.message, true);
      })
      .finally(function () {
        _planAbortController = null;
        btn.disabled = false;
        _setBtnLabel(btn, 'Run Planning');
      });
  });

  function _syncOrderIdSet(planData) {
    var s = new Set();
    if (planData) {
      (planData.routes || []).forEach(function (rt) {
        (rt.stops || []).forEach(function (st) {
          if (st.order_id) s.add(String(st.order_id).trim().toUpperCase());
        });
      });
      (planData.deferred_queue || []).forEach(function (d) {
        if (d.order_id) s.add(String(d.order_id).trim().toUpperCase());
      });
      (planData.next_day_backlog || []).forEach(function (b) {
        if (b.order_id) s.add(String(b.order_id).trim().toUpperCase());
      });
      (planData.unassigned || []).forEach(function (u) {
        if (u.order_id) s.add(String(u.order_id).trim().toUpperCase());
      });
    }
    (state.pendingChanges || []).forEach(function (c) {
      if (!c.order_id) return;
      var k = String(c.order_id).trim().toUpperCase();
      if (c.type === 'delete') s.delete(k);
      else if (c.type === 'add') s.add(k);
    });
    state.orderIdSet = s;
  }

  function applyPlanUpdate(planData) {
    state.plan = planData;
    _syncOrderIdSet(planData);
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
    setTimeout(function () {
      _preloadAllFleetGeometries(planData);
    }, 120);
  }

  function updateHeaderStrip(data) {
    var s = data.summary || {};
    var curInp = document.getElementById('inp-current-time');
    if (curInp && data.current_time && document.activeElement !== curInp) {
      curInp.value = String(data.current_time).slice(0, 5);
    }
    var setText = function (id, val) { var el = document.getElementById(id); if (el) el.textContent = val; };
    setText('hdr-time', data.current_time || '--');
    setText('hdr-freeze', data.freeze_until || '--');
    setText('hdr-served', s.served_orders !== undefined ? s.served_orders : 0);
    setText('hdr-total', s.total_orders !== undefined ? s.total_orders : 0);
    setText('hdr-def', (data.deferred_queue || []).length);
    setText('hdr-rej', (data.unassigned || []).length);
    setText('cnt-routes', (data.routes || []).length);
    setText('cnt-deferred', (data.deferred_queue || []).length);
    setText('cnt-backlog', (data.next_day_backlog || []).length);
    setText('cnt-rejected', (data.unassigned || []).length);
  }

  /** Render monochrome PICK/DROP icon + sequence cell shared across drawer and View Map. */
  function _stopTypeCellHtml(isPick, seq, isFrozen) {
    var actionLabel = isPick ? 'Pickup' : 'Delivery';
    var iconSrc = isPick ? '/archive-arrow-up.png?v=1' : '/archive-arrow-down.png?v=1';
    var tip = 'Stop #' + seq + ' · ' + actionLabel + (isFrozen ? ' (Locked)' : '');
    return {
      tip: tip,
      html: '<span class="lp-type-cell" title="' + H.escapeHtml(tip) + '">' +
        '<img src="' + iconSrc + '" alt="' + actionLabel + '" class="lp-action-icon" width="18" height="18" />' +
        '<span class="lp-seq">' + seq + '</span>' +
        '</span>'
    };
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
          '<div class="slot-sub tabular">' + H.escapeHtml(sl.arrival.slice(0, 5)) + ' &rarr; ' + H.escapeHtml(sl.delivery_arrival.slice(0, 5)) + (sl.frozen ? ' · Locked' : '') + '</div>' +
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
    document.getElementById('lp-sub').textContent = 'Stops locked until ' + (state.plan.freeze_until || '--');
    var stops = rt.stops || [];
    var colHead = document.getElementById('lp-col-head');
    if (colHead) colHead.style.display = stops.length ? '' : 'none';
    lpList.innerHTML = stops.map(function (st, idx) {
      var seq = idx + 1;
      var typeCell = _stopTypeCellHtml(st.action === 'PICKUP', seq, st.frozen);
      var selCls = state.selectedOrderId === st.order_id ? ' selected' : '';
      var staged = _getPendingChangeForOrder(st.order_id);
      var stagedCls = staged ? (staged.type === 'delete' ? ' is-staged-delete' : ' is-staged-edit') : '';
      var delActiveCls = (staged && staged.type === 'delete') ? ' is-active-del' : '';
      var editTip = st.frozen ? 'Edit order (switch to Pre-shift Full in Review to force edit)' : 'Edit order';
      var delTip = (staged && staged.type === 'delete') ? 'Undo delete' : (st.frozen ? 'Remove order (switch to Pre-shift Full in Review to force remove)' : 'Remove order');
      return '<div class="lp-row lp-stop-grid' + selCls + stagedCls + '" data-oid="' + H.escapeHtml(st.order_id) + '" title="' + H.escapeHtml(typeCell.tip) + '">' +
        typeCell.html +
        '<span class="lp-order">' + H.escapeHtml(st.order_id) + '</span>' +
        '<span class="lp-loc">' + H.escapeHtml(st.location_name || st.location_id) + '</span>' +
        '<span class="lp-eta">' + H.escapeHtml(st.arrival.slice(0, 5)) + '</span>' +
        '<span class="lp-actions-cell">' +
        '<button type="button" class="lp-act-btn btn-lp-edit" data-oid="' + H.escapeHtml(st.order_id) + '" title="' + H.escapeHtml(editTip) + '" aria-label="Edit order ' + H.escapeHtml(st.order_id) + '">' +
        '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>' +
        '</button>' +
        '<button type="button" class="lp-act-btn del btn-lp-del' + delActiveCls + '" data-oid="' + H.escapeHtml(st.order_id) + '" title="' + H.escapeHtml(delTip) + '" aria-label="Delete order ' + H.escapeHtml(st.order_id) + '">' +
        '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>' +
        '</button>' +
        '</span>' +
        '</div>';
    }).join('');
    lpList.querySelectorAll('.lp-row').forEach(function (row) {
      row.addEventListener('click', function () {
        state.selectedOrderId = row.getAttribute('data-oid');
        renderTruckStage();
      });
    });
    lpList.querySelectorAll('.btn-lp-edit').forEach(function (btn) {
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        openEditOrderModal(btn.getAttribute('data-oid'));
      });
    });
    lpList.querySelectorAll('.btn-lp-del').forEach(function (btn) {
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        var oid = btn.getAttribute('data-oid');
        var cur = _getPendingChangeForOrder(oid);
        if (cur && cur.type === 'delete') {
          removePendingChange(oid);
        } else {
          stagePendingChange({
            type: 'delete',
            order_id: oid,
            summary: 'Remove from schedule'
          });
        }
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
        '<div class="veh-card-meta">' +
        '<div class="veh-card-caption tabular">' + H.countRouteOrders(rt) + ' orders &middot; ' + rt.total_dist_km.toFixed(1) + ' km &middot; ' + (rt.peak_load_pct || 0).toFixed(0) + '%</div>' +
        '<div class="veh-card-id tabular">' + H.escapeHtml(rt.vehicle_id) + '</div>' +
        '<button type="button" class="btn-show-route-link btn-show-route" data-vid="' + H.escapeHtml(rt.vehicle_id) + '">Show Route</button>' +
        '</div>' +
        '<img src="/truck-mini.png?v=en2" class="veh-card-thumb" alt="" />' +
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

  function switchDockTab(dockName) {
    var tab = document.querySelector('.gantt-card .nav-tab[data-dock="' + dockName + '"]');
    if (tab) tab.click();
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

  // ── Shadcn Slider Zoom Control (minus / slider / plus) ──────────────────
  var ganttZoomInp = document.getElementById('gantt-zoom');
  var ganttSliderWrap = document.getElementById('gantt-slider-track');
  function _syncGanttSlider(val) {
    var minV = parseInt(ganttZoomInp.min || '100', 10);
    var maxV = parseInt(ganttZoomInp.max || '220', 10);
    var clamped = Math.max(minV, Math.min(maxV, parseInt(val, 10) || minV));
    ganttZoomInp.value = String(clamped);
    state.ganttZoom = clamped;
    if (ganttSliderWrap) {
      var pct = ((clamped - minV) / Math.max(1, maxV - minV)) * 100;
      ganttSliderWrap.style.setProperty('--slider-pct', pct.toFixed(1) + '%');
    }
    if (state.activeDockTab === 'gantt') renderDockBody();
  }
  if (ganttZoomInp) {
    ganttZoomInp.addEventListener('input', function (e) { _syncGanttSlider(e.target.value); });
  }
  var btnZoomOut = document.getElementById('btn-zoom-out');
  var btnZoomIn = document.getElementById('btn-zoom-in');
  if (btnZoomOut) btnZoomOut.addEventListener('click', function () { _syncGanttSlider(state.ganttZoom - 15); });
  if (btnZoomIn) btnZoomIn.addEventListener('click', function () { _syncGanttSlider(state.ganttZoom + 15); });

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
      var matchedEntries = [];
      (state.plan.routes || []).forEach(function (rt) {
        var f = H.filterRouteForDock(rt, q, 6, 22);
        if (f.match) matchedEntries.push({ rt: rt, bars: f.bars, vehicleMatch: f.vehicleMatch });
      });
      var nowPct = H.timeToGanttPct(state.plan.current_time, 6, 22);
      var frzPct = H.timeToGanttPct(state.plan.freeze_until, 6, 22);
      var hours = ['06:00', '08:00', '10:00', '12:00', '14:00', '16:00', '18:00', '20:00'];
      var truckGanttIco = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0;color:#6B7280;" aria-hidden="true"><path d="M14 18V6a2 2 0 0 0-2-2H4a2 2 0 0 0-2 2v11a1 1 0 0 0 1 1h2"/><path d="M15 18H9"/><path d="M19 18h2a1 1 0 0 0 1-1v-3.65a1 1 0 0 0-.22-.624l-3.48-4.35A1 1 0 0 0 17.52 8H14"/><circle cx="17" cy="18" r="2"/><circle cx="7" cy="18" r="2"/></svg>';
      var rowsHtml = matchedEntries.length
        ? matchedEntries.map(function (entry) {
          var rt = entry.rt;
          var rawBars = entry.bars;
          var packed = H.packGanttLanes(rawBars);
          var isCollapsed = !!state.collapsedGantt[rt.vehicle_id];
          var lanes = isCollapsed ? 1 : packed.lane_count;
          var trackH = Math.max(52, lanes * 34 + 12);
          var isSelVeh = rt.vehicle_id === state.selectedVehicleId;
          return '<div class="gantt-row">' +
            '<div class="gantt-veh-cell">' +
            '<div style="display:flex;align-items:center;gap:7px;min-width:0;">' +
            '<button type="button" class="gantt-collapse-btn" data-vid="' + H.escapeHtml(rt.vehicle_id) + '" title="' + (isCollapsed ? 'Expand swimlanes' : 'Collapse swimlanes') + '">' + (isCollapsed ? '&#9656;' : '&#9662;') + '</button>' +
            truckGanttIco +
            '<div class="gantt-veh-meta">' +
            '<span class="tabular gantt-veh-open" data-vid="' + H.escapeHtml(rt.vehicle_id) + '">' + H.escapeHtml(rt.vehicle_id) + '</span>' +
            '<span class="gantt-veh-sub tabular">' + H.countRouteOrders(rt) + ' orders' + (packed.lane_count > 1 ? ' &middot; ' + packed.lane_count + ' lanes' : '') + '</span>' +
            '</div>' +
            '</div>' +
            '</div>' +
            '<div class="gantt-track" style="height:' + trackH + 'px;">' +
            '<div class="gantt-freeze-zone" style="left:' + nowPct + '%;width:' + Math.max(0, frzPct - nowPct) + '%;"></div>' +
            '<div class="gantt-now-line" style="left:' + nowPct + '%;" title="Current Time: ' + H.escapeHtml(state.plan.current_time) + '"></div>' +
            packed.bars.map(function (b) {
              var laneTop = isCollapsed ? 10 : (7 + b.lane_idx * 34);
              var cls = b.late ? ' late' : (b.frozen ? ' frozen' : (isSelVeh ? (b.lane_idx % 2 === 0 ? '' : ' c1') : (b.lane_idx % 2 === 0 ? ' c1' : ' neutral')));
              var parallel = H.findParallelOrders(packed.bars, b.order_id);
              var winTxt = b.start_str + '–' + b.end_str;
              var metaTxt = winTxt + (parallel.length ? ' · Parallel: ' + parallel.join(', ') : '');
              return '<div class="gantt-bar' + cls + '" style="top:' + laneTop + 'px;left:' + b.left_pct + '%;width:' + b.width_pct + '%;" data-vid="' + H.escapeHtml(rt.vehicle_id) + '" data-oid="' + H.escapeHtml(b.order_id) + '" data-tip-oid="' + H.escapeHtml(b.order_id) + '" data-tip-meta="' + H.escapeHtml(metaTxt) + '">' +
                '<span class="tabular">' + H.escapeHtml(b.order_id) + '</span>' +
                '<span class="tabular gantt-bar-time">' + H.escapeHtml(winTxt) + '</span>' +
                '</div>';
            }).join('') +
            '</div></div>';
        }).join('')
        : '<div style="padding:20px;text-align:center;color:var(--text-3);font-size:12.5px;">No vehicles or orders match "' + H.escapeHtml(q) + '".</div>';
      body.innerHTML = '<div class="gantt-wrap"><div class="gantt-grid" style="width:' + state.ganttZoom + '%;">' +
        '<div class="gantt-axis"><div class="gantt-axis-veh">Vehicle</div><div class="gantt-hours">' +
        '<div class="gantt-now-dot" style="left:' + nowPct + '%;"></div>' +
        hours.map(function (h) { return '<span>' + h + '</span>'; }).join('') +
        '</div></div>' +
        rowsHtml + '</div></div>';

      var gTip = document.getElementById('gantt-tooltip');
      function showGanttTip(bar, ev) {
        if (!gTip) return;
        gTip.innerHTML = '<strong>' + H.escapeHtml(bar.getAttribute('data-tip-oid')) + '</strong><br><span style="opacity:0.82;">' + H.escapeHtml(bar.getAttribute('data-tip-meta')) + '</span>';
        gTip.classList.add('visible');
        var px = Math.max(12, Math.min(window.innerWidth - 220, ev.clientX + 12));
        var py = Math.max(12, ev.clientY - 48);
        gTip.style.left = px + 'px';
        gTip.style.top = py + 'px';
      }
      function hideGanttTip() { if (gTip) gTip.classList.remove('visible'); }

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
          if (bar.offsetWidth < 90) bar.classList.add('compact');
          bar.addEventListener('mouseenter', function (ev) { track.classList.add('has-hover'); showGanttTip(bar, ev); });
          bar.addEventListener('mousemove', function (ev) { showGanttTip(bar, ev); });
          bar.addEventListener('mouseleave', function () { track.classList.remove('has-hover'); hideGanttTip(); });
          bar.addEventListener('click', function () {
            hideGanttTip();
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
        return H.filterRouteForDock(rt, q, 6, 22).match;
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
            ? '<span class="badge badge-err tabular">' + ttl + '/' + maxTtl + ' Priority SLA</span>'
            : '<span class="badge badge-neutral tabular">' + ttl + '/' + maxTtl + '</span>';
          return '<tr><td class="tabular"><b>' + H.escapeHtml(d.order_id) + '</b></td><td>' + ttlBadge + '</td><td><span class="badge badge-warn">' + H.escapeHtml(_formatReasonBadge(d.reason_code)) + '</span></td>' +
            '<td>' + H.escapeHtml(_formatReasonDetail(d.reason_code, d.detail)) + '</td><td class="tabular">' + (d.retry_count || 0) + '</td><td class="tabular">' + H.escapeHtml(d.next_retry_at || '--') + '</td></tr>';
        }).join('') + '</tbody></table>';
    } else if (state.activeDockTab === 'backlog') {
      var bl = (state.plan.next_day_backlog || []).filter(function (b) { return !q || (b.order_id || '').toLowerCase().indexOf(q) !== -1; });
      if (!bl.length) { body.innerHTML = '<div style="padding:20px;text-align:center;color:var(--text-3);">No next-day backlog orders.</div>'; return; }
      body.innerHTML = '<table class="ct-table"><thead><tr><th>Order ID</th><th>TTL / Carry</th><th>Reason</th><th>Pickup &rarr; Delivery</th><th>Weight</th></tr></thead><tbody>' +
        bl.map(function (b) {
          var ttl = b.ttl_remaining !== undefined ? b.ttl_remaining : 5;
          var carry = b.carryover_days || 1;
          var ord = b.order || b;
          return '<tr><td class="tabular"><b>' + H.escapeHtml(b.order_id) + '</b></td><td class="tabular"><span class="badge ' + (ttl <= 1 ? 'badge-err' : 'badge-warn') + '">TTL ' + ttl + ' · +' + carry + 'd</span></td><td><span class="badge badge-warn">' + H.escapeHtml(_formatReasonBadge(b.reason_code)) + '</span></td>' +
            '<td class="tabular">' + H.escapeHtml(ord.pickup_location_id || b.pickup_id || '') + ' &rarr; ' + H.escapeHtml(ord.delivery_location_id || b.delivery_id || '') + '</td><td class="tabular">' + (ord.weight_kg || 0) + ' kg</td></tr>';
        }).join('') + '</tbody></table>';
    } else {
      var rej = (state.plan.unassigned || []).filter(function (r) { return !q || r.order_id.toLowerCase().indexOf(q) !== -1; });
      if (!rej.length) { body.innerHTML = '<div style="padding:20px;text-align:center;color:var(--text-3);">No rejected orders.</div>'; return; }
      body.innerHTML = '<table class="ct-table"><thead><tr><th>Order ID</th><th>Reason</th><th>Details</th></tr></thead><tbody>' +
        rej.map(function (r) {
          return '<tr><td class="tabular"><b>' + H.escapeHtml(r.order_id) + '</b></td><td><span class="badge badge-err">' + H.escapeHtml(_formatReasonBadge(r.reason_code)) + '</span></td>' +
            '<td>' + H.escapeHtml(_formatReasonDetail(r.reason_code, r.detail)) + '</td></tr>';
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
    if (fleetFocusPulseMarker && fleetMap) {
      fleetMap.removeLayer(fleetFocusPulseMarker);
      fleetFocusPulseMarker = null;
    }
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
    if (fleetFocusPulseMarker && fleetMap && state.selectedVehicleId !== vehicleId) {
      fleetMap.removeLayer(fleetFocusPulseMarker);
      fleetFocusPulseMarker = null;
    }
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
    var impTxt = '';
    if (rt && rt.impact && rt.impact.status !== 'UNAFFECTED') {
      var driftR = Math.round(rt.impact.drift_min || 0);
      impTxt = rt.impact.status === 'IMPACTED'
        ? (' · Delayed +' + driftR + ' min')
        : (' · ' + H.formatFeatureLabel(rt.impact.status) + (driftR ? ' (' + driftR + ' min)' : ''));
    }
    var lockCnt = rt ? (rt.frozen_prefix_len || 0) : 0;
    document.getElementById('map-modal-sub').textContent = rt
      ? (rt.total_dist_km.toFixed(1) + ' km · ' + rt.total_time_min.toFixed(0) + ' min · ' + lockCnt + ' locked ' + (lockCnt === 1 ? 'stop' : 'stops') + impTxt)
      : '--';

    _connectVehicleSse(state.sessionId, vehicleId);

    var routes = state.plan.routes || [];
    var targetRoutes = state.mapMode === 'focus' ? routes.filter(function (r) { return r.vehicle_id === vehicleId; }) : routes;
    var uncachedVids = [];
    targetRoutes.forEach(function (r) {
      var cached = state.geoCache[r.vehicle_id];
      if (!cached || cached.route_epoch !== r.route_epoch || cached.route_seq !== r.route_seq) {
        uncachedVids.push(r.vehicle_id);
      }
    });

    var fetchGeoPromise;
    if (uncachedVids.length === 0) {
      fetchGeoPromise = Promise.resolve();
    } else if (uncachedVids.length === 1) {
      var singleR = targetRoutes.find(function (r) { return r.vehicle_id === uncachedVids[0]; });
      var vq = singleR && singleR.route_version ? ('?v=' + encodeURIComponent(singleR.route_version)) : '';
      fetchGeoPromise = fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/vehicles/' + encodeURIComponent(uncachedVids[0]) + '/geometry' + vq)
        .then(function (resp) { return resp.json(); })
        .then(function (geo) { if (geo && geo.ok) state.geoCache[uncachedVids[0]] = geo; })
        .catch(function () { return null; });
    } else {
      fetchGeoPromise = fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/geometry-batch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ vehicle_ids: uncachedVids })
      })
        .then(function (resp) { return resp.json(); })
        .then(function (res) {
          if (res && res.ok && res.geometries) {
            Object.keys(res.geometries).forEach(function (vid) {
              state.geoCache[vid] = res.geometries[vid];
            });
          }
        })
        .catch(function () { return null; });
    }

    return fetchGeoPromise.then(function () {
      _preloadPlanMapTiles(state.plan);
      if (fleetMap) fleetMap.invalidateSize({ animate: false });
      drawMapPopupRoutes(skipFit);
      renderPopupTimeline(rt);
    });
  }

  function _getDecodedPts(leg) {
    if (!leg._pts) leg._pts = H.decodePolyline5(leg.polyline);
    return leg._pts;
  }

  function _interpolateVehiclePose(wps, legs, curMin) {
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
        var pPrev = pts[Math.max(0, splitIdx - 1)];
        var pNext = pts[Math.min(pts.length - 1, splitIdx + 1)];
        return { latLon: pts[splitIdx], headingDeg: _computeHeadingDeg(pPrev, pNext) };
      }
    }
    if (wps.length) {
      var lastWp = wps[0];
      var lastIdx = 0;
      for (var wi = 0; wi < wps.length; wi++) {
        var wArr = wps[wi].arrival ? H.hhmmToMinutes(wps[wi].arrival) : -1;
        if (wArr > 0 && curMin >= wArr) { lastWp = wps[wi]; lastIdx = wi; }
      }
      var hdg = 0;
      if (wps.length >= 2) {
        var adjIdx = lastIdx < wps.length - 1 ? lastIdx + 1 : lastIdx - 1;
        hdg = lastIdx < wps.length - 1
          ? _computeHeadingDeg([lastWp.lat, lastWp.lon], [wps[adjIdx].lat, wps[adjIdx].lon])
          : _computeHeadingDeg([wps[adjIdx].lat, wps[adjIdx].lon], [lastWp.lat, lastWp.lon]);
      }
      return { latLon: [lastWp.lat, lastWp.lon], headingDeg: hdg };
    }
    return null;
  }

  function _makeSecondaryVehicleIcon(rt, color, headingDeg) {
    var rot = typeof headingDeg === 'number' ? headingDeg : 0;
    var isVan = String(rt.type_id || rt.vehicle_id || '').toUpperCase().indexOf('VAN') === 0;
    // Nose points NORTH (y = -13) so CSS rotate(headingDeg) aligns 0°=N, 90°=E, 180°=S, 270°=W
    var svgBody = isVan
      ? '<rect x="-5.5" y="-12" width="11" height="24" rx="4" fill="' + color + '" stroke="#FFFFFF" stroke-width="1.5"/>' +
        '<path d="M -3.5,-6.5 Q 0,-8.5 3.5,-6.5" fill="none" stroke="#FFFFFF" stroke-opacity="0.82" stroke-width="1.4" stroke-linecap="round"/>'
      : '<rect x="-6" y="-2" width="12" height="15" rx="2" fill="' + color + '" stroke="#FFFFFF" stroke-width="1.5"/>' +
        '<path d="M -5,-4.5 L 5,-4.5 L 4.4,-11.5 Q 4,-13.5 0,-13.5 Q -4,-13.5 -4.4,-11.5 Z" fill="' + color + '" stroke="#FFFFFF" stroke-width="1.5" stroke-linejoin="round"/>' +
        '<path d="M -3,-8.5 Q 0,-10.2 3,-8.5" fill="none" stroke="#FFFFFF" stroke-opacity="0.85" stroke-width="1.2" stroke-linecap="round"/>';
    return L.divIcon({
      className: '',
      html: '<div class="bg-veh-marker">' +
        '<svg width="18" height="32" viewBox="-9 -16 18 32" style="transform:rotate(' + rot.toFixed(1) + 'deg);transition:transform 0.25s ease;">' +
        svgBody +
        '</svg></div>',
      iconSize: [18, 32], iconAnchor: [9, 16]
    });
  }

  function _computeHeadingDeg(p1, p2) {
    if (!p1 || !p2) return 180;
    var dLat = p2[0] - p1[0];
    var dLon = (p2[1] - p1[1]) * Math.cos((p1[0] + p2[0]) * Math.PI / 360);
    if (Math.abs(dLat) < 1e-7 && Math.abs(dLon) < 1e-7) return 180;
    var rad = Math.atan2(dLon, dLat);
    return ((rad * 180 / Math.PI) + 360) % 360;
  }

  function _makeTopDownTruckIcon(headingDeg) {
    var rot = ((typeof headingDeg === 'number' ? headingDeg : 180) - 180);
    return L.divIcon({
      className: '',
      html: '<div style="position:relative;width:40px;height:40px;display:flex;align-items:center;justify-content:center;">' +
        '<span class="truck-radar-ring"></span>' +
        '<div style="position:relative;width:34px;height:34px;border-radius:50%;background:#FFFFFF;border:2px solid #111111;box-shadow:0 6px 16px rgba(15,23,42,0.22);display:flex;align-items:center;justify-content:center;">' +
        '<svg width="24" height="24" viewBox="-14 -14 28 28" style="transform:rotate(' + rot.toFixed(1) + 'deg);transition:transform 0.25s ease;">' +
        '<rect x="-5.5" y="-11" width="11" height="14" rx="2" fill="#111111"/>' +
        '<line x1="-2.5" y1="-9" x2="-2.5" y2="1" stroke="#FFFFFF" stroke-opacity="0.22" stroke-width="1"/>' +
        '<line x1="2.5" y1="-9" x2="2.5" y2="1" stroke="#FFFFFF" stroke-opacity="0.22" stroke-width="1"/>' +
        '<rect x="-2" y="3" width="4" height="2" fill="#64748B"/>' +
        '<path d="M -5,4.5 L 5,4.5 L 4.4,10.5 Q 4,12 0,12 Q -4,12 -4.4,10.5 Z" fill="#111111"/>' +
        '<path d="M -3.5,8.2 Q 0,9.6 3.5,8.2" fill="none" stroke="#B4F03C" stroke-width="1.4" stroke-linecap="round"/>' +
        '</svg></div></div>',
      iconSize: [40, 40], iconAnchor: [20, 20]
    });
  }

  function _drawObsidianUpcoming(pts) {
    if (!pts || pts.length < 2) return;
    L.polyline(pts, { color: '#0F172A', weight: 10, opacity: 0.10, lineCap: 'round', lineJoin: 'round', interactive: false }).addTo(fleetRouteDynamicGroup);
    L.polyline(pts, { color: '#111827', weight: 3.5, opacity: 0.95, lineCap: 'round', lineJoin: 'round' }).addTo(fleetRouteDynamicGroup);
    L.polyline(pts, { color: '#FFFFFF', weight: 1.8, opacity: 0.55, dashArray: '4, 16', lineCap: 'round', className: 'polyline-flow', interactive: false }).addTo(fleetRouteDynamicGroup);
  }

  function _drawObsidianTraveled(pts) {
    if (!pts || pts.length < 2) return;
    L.polyline(pts, { color: '#94A3B8', weight: 2.5, opacity: 0.65, dashArray: '5, 6', lineCap: 'round', lineJoin: 'round' }).addTo(fleetRouteDynamicGroup);
  }

  function _makeStopIcon(wp, isDepot, isDone) {
    var radius = isDepot ? '7px' : '50%';
    var size = isDepot ? 24 : 23;
    var anchor = size / 2;
    var bg, fg, bd, opacity;
    if (isDepot) {
      bg = '#111111'; fg = '#FFFFFF'; bd = '2px solid #FFFFFF'; opacity = '1';
    } else if (isDone) {
      bg = '#94A3B8'; fg = '#FFFFFF'; bd = '2px solid #FFFFFF'; opacity = '0.55';
    } else if (wp.action === 'PICKUP') {
      bg = '#FFFFFF'; fg = '#111111'; bd = '2.2px solid #111111'; opacity = '1';
    } else {
      bg = '#6D28D9'; fg = '#FFFFFF'; bd = '2px solid #FFFFFF'; opacity = '1';
    }
    return L.divIcon({
      className: '',
      html: '<div style="width:' + size + 'px;height:' + size + 'px;border-radius:' + radius + ';background:' + bg + ';opacity:' + opacity + ';color:' + fg + ';font-family:Inter,Plus Jakarta Sans,sans-serif;font-size:11px;font-weight:700;font-variant-numeric:tabular-nums;display:flex;align-items:center;justify-content:center;border:' + bd + ';box-shadow:0 3px 8px rgba(15,23,42,0.20);">' + (isDepot ? 'D' : wp.seq) + '</div>',
      iconSize: [size, size], iconAnchor: [anchor, anchor]
    });
  }

  function _makeStopPopupHtml(wp, isDone, isServing) {
    var actText = wp.action === 'PICKUP' ? 'Pickup' : (wp.action === 'DELIVERY' ? 'Delivery' : H.formatFeatureLabel(wp.action || 'Stop'));
    var statusText = isDone ? ' · Completed' : (isServing ? ' · In Progress' : '');
    return '<b>Stop #' + wp.seq + ' · ' + actText + statusText + '</b><br>' +
      H.escapeHtml(wp.order_id || wp.location_id) +
      (wp.label ? '<br><span style="color:#64748B;font-size:11px;">' + H.escapeHtml(wp.label) + '</span>' : '') +
      '<br>ETA: ' + (wp.arrival || '--') + (wp.departure && wp.departure !== wp.arrival ? ' &rarr; ' + wp.departure : '');
  }

  function drawMapPopupRoutes(skipFit) {
    if (!fleetMap || !state.plan) return;
    if (skipFit && _isMapFlying) return;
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
      fleetOtherRoutePolylines = {};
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
          if (rebuildStatic) {
            fleetOtherRoutePolylines[rt.vehicle_id] = L.polyline(allPts, {
              color: col, weight: 2.2, opacity: 0.35, lineCap: 'round', lineJoin: 'round'
            }).addTo(fleetStaticGroup);
          }
          if (!skipFit) allPts.forEach(function (p) { boundsPts.push(p); });
        }
        var otherPose = _interpolateVehiclePose(wps, legs, curMin);
        if (otherPose) {
          var tipText = rt.vehicle_id + ' • ' + H.countRouteOrders(rt) + ' orders • ' + (rt.peak_load_pct || 0).toFixed(0) + '%';
          var otherIc = _makeSecondaryVehicleIcon(rt, col, otherPose.headingDeg);
          var existingOther = fleetOtherTruckMarkers[rt.vehicle_id];
          if (existingOther) {
            existingOther.setLatLng(otherPose.latLon);
            existingOther.setIcon(otherIc);
            if (existingOther.getTooltip()) existingOther.setTooltipContent(tipText);
          } else {
            var mOther = L.marker(otherPose.latLon, { icon: otherIc, zIndexOffset: 500 }).addTo(fleetMap);
            mOther.bindTooltip(tipText, { className: 'fleet-dark-tooltip', direction: 'top', offset: [0, -14], opacity: 1 });
            mOther._vid = rt.vehicle_id;
            mOther.on('mouseover', function () {
              this.setZIndexOffset(850);
              var poly = fleetOtherRoutePolylines[this._vid];
              if (poly) {
                poly.setStyle({ opacity: 0.85, weight: 3.2 });
                if (poly.bringToFront) poly.bringToFront();
              }
            });
            mOther.on('mouseout', function () {
              this.setZIndexOffset(500);
              var poly = fleetOtherRoutePolylines[this._vid];
              if (poly) poly.setStyle({ opacity: 0.35, weight: 2.2 });
            });
            mOther.on('click', function () {
              openMapPopup(this._vid, true);
            });
            fleetOtherTruckMarkers[rt.vehicle_id] = mOther;
          }
        }
        return;
      }

      // Selected vehicle: Obsidian Minimal completed (recessed gray dashed) vs upcoming (obsidian halo + core + flow)
      var liveStatus = 'At Depot';
      var liveHeadingDeg = 180;
      legs.forEach(function (leg, li) {
        var pts = _getDecodedPts(leg);
        if (pts.length < 2) return;
        if (!skipFit) pts.forEach(function (p) { boundsPts.push(p); });

        var wStart = wps[li] || {};
        var wEnd = wps[li + 1] || {};
        var depMin = wStart.departure ? H.hhmmToMinutes(wStart.departure) : (wStart.arrival ? H.hhmmToMinutes(wStart.arrival) : -1);
        var arrMin = wEnd.arrival ? H.hhmmToMinutes(wEnd.arrival) : (wEnd.departure ? H.hhmmToMinutes(wEnd.departure) : -1);

        if (arrMin > 0 && curMin >= arrMin) {
          _drawObsidianTraveled(pts);
        } else if (depMin < 0 || arrMin <= depMin || curMin <= depMin) {
          _drawObsidianUpcoming(pts);
        } else {
          var frac = Math.max(0, Math.min(1, (curMin - depMin) / (arrMin - depMin)));
          var splitIdx = Math.max(1, Math.min(pts.length - 1, Math.floor(frac * (pts.length - 1))));
          var donePts = pts.slice(0, splitIdx + 1);
          var remPts = pts.slice(splitIdx);
          _drawObsidianTraveled(donePts);
          _drawObsidianUpcoming(remPts);
          liveLatLon = pts[splitIdx];
          var pPrev = pts[Math.max(0, splitIdx - 1)];
          var pNext = pts[Math.min(pts.length - 1, splitIdx + 1)];
          liveHeadingDeg = _computeHeadingDeg(pPrev, pNext);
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
          if (wi > 0) liveHeadingDeg = _computeHeadingDeg([wps[wi - 1].lat, wps[wi - 1].lon], [wp.lat, wp.lon]);
          liveStatus = (wp.action === 'PICKUP' ? 'Loading' : 'Unloading') + ' at #' + wp.seq + ' (' + Math.max(1, Math.round(depM - curMin)) + 'm left)';
        }
        var stateTag = isDone ? 'done' : (isServing ? 'active' : 'pending');
        var mKey = rt.vehicle_id + ':' + wi + ':' + wp.action;
        var existing = fleetStopMarkersByKey[mKey];
        if (existing) {
          if (existing._stateTag !== stateTag) {
            existing.setIcon(_makeStopIcon(wp, isDepot, isDone));
            existing._stateTag = stateTag;
          }
          var pop = existing.getPopup();
          if (pop) pop.setContent(_makeStopPopupHtml(wp, isDone, isServing));
        } else {
          var mk = L.marker([wp.lat, wp.lon], { icon: _makeStopIcon(wp, isDepot, isDone) }).addTo(fleetStopMarkersGroup)
            .bindPopup(_makeStopPopupHtml(wp, isDone, isServing));
          mk._stateTag = stateTag;
          fleetStopMarkersByKey[mKey] = mk;
        }
      });

      if (!liveLatLon && wps.length) {
        var lastWp = wps[0];
        var lastIdx = 0;
        for (var wi = 0; wi < wps.length; wi++) {
          var wArr = wps[wi].arrival ? H.hhmmToMinutes(wps[wi].arrival) : -1;
          if (wArr > 0 && curMin >= wArr) {
            lastWp = wps[wi];
            lastIdx = wi;
            liveStatus = lastWp.action === 'DEPOT_END' ? 'Shift Complete (At Depot)' : ('Waiting at #' + lastWp.seq);
          }
        }
        liveLatLon = [lastWp.lat, lastWp.lon];
        if (wps.length >= 2) {
          var adjIdx = lastIdx < wps.length - 1 ? lastIdx + 1 : lastIdx - 1;
          liveHeadingDeg = lastIdx < wps.length - 1
            ? _computeHeadingDeg([lastWp.lat, lastWp.lon], [wps[adjIdx].lat, wps[adjIdx].lon])
            : _computeHeadingDeg([wps[adjIdx].lat, wps[adjIdx].lon], [lastWp.lat, lastWp.lon]);
        }
      }
      if (liveLatLon) {
        var truckPopHtml = '<b>Live Truck: ' + H.escapeHtml(rt.vehicle_id) + '</b><br>' + H.escapeHtml(liveStatus) + '<br>Sim Time: ' + H.escapeHtml(state.plan.current_time);
        var truckIc = _makeTopDownTruckIcon(liveHeadingDeg);
        if (fleetTruckMarker) {
          fleetTruckMarker.setLatLng(liveLatLon);
          fleetTruckMarker.setIcon(truckIc);
          if (fleetTruckMarker.getPopup()) fleetTruckMarker.getPopup().setContent(truckPopHtml);
        } else {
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
    var geo = state.geoCache[rt.vehicle_id] || {};
    var wps = geo.waypoints || [];
    var head = '<div class="popup-col-head"><span>Type</span><span>Order &amp; Location</span><span style="text-align:right;">ETA</span></div>';
    el.innerHTML = head + rt.stops.map(function (st, i) {
      var seq = i + 1;
      var typeCell = _stopTypeCellHtml(st.action === 'PICKUP', seq, st.frozen);
      var wt = st.load_after ? st.load_after.weight_kg : 0;
      var wpIdx = wps.findIndex(function (w) { return w.order_id === st.order_id && w.action === st.action; });
      if (wpIdx < 0) wpIdx = wps.findIndex(function (w) { return Number(w.seq) === seq && w.action === st.action; });
      var wp = wpIdx >= 0 ? wps[wpIdx] : null;
      var lat = wp && wp.lat !== undefined ? wp.lat : (st.lat !== undefined ? st.lat : '');
      var lon = wp && wp.lon !== undefined ? wp.lon : (st.lon !== undefined ? st.lon : '');
      var mKey = wpIdx >= 0 ? (rt.vehicle_id + ':' + wpIdx + ':' + wp.action) : '';
      return '<div class="lp-row popup-stop-row" data-stop-idx="' + i + '" data-lat="' + lat + '" data-lon="' + lon + '" data-mkey="' + H.escapeHtml(mKey) + '" title="' + H.escapeHtml(typeCell.tip) + '">' +
        typeCell.html +
        '<div class="popup-stop-main">' +
        '<span class="lp-order">' + H.escapeHtml(st.order_id) + '</span>' +
        '<span class="lp-loc">' + H.escapeHtml(st.location_name || st.location_id) + '</span>' +
        '</div>' +
        '<div>' +
        '<div class="lp-eta">' + H.escapeHtml(st.arrival.slice(0, 5)) + '</div>' +
        '<div class="popup-stop-wt">' + wt + ' kg</div>' +
        '</div></div>';
    }).join('');

    el.querySelectorAll('.popup-stop-row').forEach(function (row) {
      row.addEventListener('click', function () {
        el.querySelectorAll('.popup-stop-row.selected').forEach(function (r) { r.classList.remove('selected'); });
        row.classList.add('selected');
        var lat = parseFloat(row.getAttribute('data-lat'));
        var lon = parseFloat(row.getAttribute('data-lon'));
        var mKey = row.getAttribute('data-mkey');
        if (fleetMap && !isNaN(lat) && !isNaN(lon)) {
          _isMapFlying = true;
          clearTimeout(fleetMap._flyUnlockTimer);
          fleetMap._flyUnlockTimer = setTimeout(function () { _isMapFlying = false; }, 1050);
          fleetMap.once('moveend', function () {
            _isMapFlying = false;
            clearTimeout(fleetMap._flyUnlockTimer);
          });
          fleetMap.stop();
          fleetMap.flyTo([lat, lon], 14, { animate: true, duration: 0.8, easeLinearity: 0.3 });
          if (fleetFocusPulseMarker) fleetMap.removeLayer(fleetFocusPulseMarker);
          fleetFocusPulseMarker = L.marker([lat, lon], {
            icon: L.divIcon({
              className: '',
              html: '<div class="map-focus-pulse-ring"></div>',
              iconSize: [34, 34], iconAnchor: [17, 17]
            }),
            interactive: false,
            zIndexOffset: 380
          }).addTo(fleetMap);
          if (mKey && fleetStopMarkersByKey[mKey] && fleetStopMarkersByKey[mKey].openPopup) {
            fleetStopMarkersByKey[mKey].openPopup();
          }
        }
      });
    });
  }

  // ── Urgent Order Modal + Monochrome Requirement Pills + Retry/Reopt/EOD ─
  function _bindReqPills(pillsId, hiddenInputId) {
    var reqPillsEl = document.getElementById(pillsId);
    var hiddenInput = document.getElementById(hiddenInputId);
    if (!reqPillsEl || !hiddenInput) return;
    reqPillsEl.querySelectorAll('.req-pill').forEach(function (pill) {
      pill.addEventListener('click', function () {
        pill.classList.toggle('active');
        var selected = [];
        reqPillsEl.querySelectorAll('.req-pill.active').forEach(function (p) {
          var req = p.getAttribute('data-req');
          if (req) selected.push(req);
        });
        hiddenInput.value = selected.join(', ');
      });
    });
  }
  _bindReqPills('ao-req-pills', 'ao-features');
  _bindReqPills('eo-req-pills', 'eo-features');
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
    if (!p && !d) {
      _setUrgentFeedback('Enter a pickup or delivery address to verify.', 'warn');
      return;
    }
    _setUrgentFeedback('Checking address details\u2026', 'neutral');
    Promise.all([
      p ? fetch(API_BASE + '/vrp/locations/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ raw_address: p }) }).then(function (r) { return r.json(); }) : Promise.resolve(null),
      d ? fetch(API_BASE + '/vrp/locations/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ raw_address: d }) }).then(function (r) { return r.json(); }) : Promise.resolve(null)
    ]).then(function (res) {
      var errs = [];
      if (res[0] && !res[0].verified) errs.push(_formatVerifyError('Pickup location', res[0]));
      if (res[1] && !res[1].verified) errs.push(_formatVerifyError('Delivery location', res[1]));
      if (errs.length) {
        _setUrgentFeedback(errs.join(' · '), 'err');
      } else if (res[0] && res[1]) {
        _setUrgentFeedback('Locations verified.', 'ok');
      } else if (res[0]) {
        _setUrgentFeedback('Pickup location verified.', 'ok');
      } else if (res[1]) {
        _setUrgentFeedback('Delivery location verified.', 'ok');
      }
    }).catch(function () {
      _setUrgentFeedback('Unable to check addresses right now. Please try again.', 'err');
    });
  });

  // ── Pending Changes Tray + Popover (Shadcn Kiểu 1) ──────────────────────
  function _getPendingChangeForOrder(orderId) {
    return (state.pendingChanges || []).find(function (c) { return c.order_id === orderId; }) || null;
  }

  function renderPendingTray() {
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
        removePendingChange(btn.getAttribute('data-remove-oid'));
      });
    });
  }

  function stagePendingChange(item) {
    state.pendingChanges = (state.pendingChanges || []).filter(function (c) { return c.order_id !== item.order_id; });
    state.pendingChanges.push(item);
    var k = String(item.order_id || '').trim().toUpperCase();
    if (k) {
      if (item.type === 'delete') state.orderIdSet.delete(k);
      else if (item.type === 'add') state.orderIdSet.add(k);
    }
    renderPendingTray();
    renderTruckStage();
  }

  function removePendingChange(orderId) {
    var removed = (state.pendingChanges || []).find(function (c) { return c.order_id === orderId; });
    state.pendingChanges = (state.pendingChanges || []).filter(function (c) { return c.order_id !== orderId; });
    if (removed && removed.order_id) {
      var k = String(removed.order_id).trim().toUpperCase();
      if (removed.type === 'add') state.orderIdSet.delete(k);
      else if (removed.type === 'delete') state.orderIdSet.add(k);
    }
    renderPendingTray();
    renderTruckStage();
  }

  function discardPendingChanges() {
    state.pendingChanges = [];
    _syncOrderIdSet(state.plan);
    renderPendingTray();
    renderTruckStage();
    showToast('Pending changes discarded.');
  }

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
  if (btnModeLive) btnModeLive.addEventListener('click', function () { state.replanMode = 'live_freeze'; renderPendingTray(); });
  if (btnModePre) btnModePre.addEventListener('click', function () { state.replanMode = 'pre_shift'; renderPendingTray(); });

  var btnPendingDiscard = document.getElementById('btn-pending-discard');
  if (btnPendingDiscard) btnPendingDiscard.addEventListener('click', discardPendingChanges);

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

      if (_planAbortController) {
        try { _planAbortController.abort(); } catch (e) {}
      }
      _planCancelled = false;
      _planAbortController = typeof AbortController !== 'undefined' ? new AbortController() : null;
      showPlanningOverlay(15000);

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
      if (_planAbortController) fetchOpts.signal = _planAbortController.signal;

      fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/orders/batch-update', fetchOpts)
        .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || 'Batch update failed'); return j; }); })
        .then(function (res) {
          if (_planCancelled) return;
          if (!res || !res.ok) throw new Error((res && res.detail) || 'Batch update failed');
          completePlanningOverlay(function () {
            if (_planCancelled) return;
            state.pendingChanges = [];
            renderPendingTray();
            if (res.plan) applyPlanUpdate(res.plan);
            var ap = res.applied || {};
            var totalApplied = (ap.edits || []).length + (ap.deletes || []).length + (ap.adds || []).length;
            var lockedCnt = (res.skipped_locked || []).length;
            var sec = res.solve_ms ? (res.solve_ms / 1000).toFixed(1) + 's' : 'done';
            var msg = 'Applied ' + totalApplied + (totalApplied === 1 ? ' change' : ' changes') + ' & re-planned in ' + sec + '.';
            if (lockedCnt > 0) msg += ' (' + lockedCnt + ' locked by 30m freeze — use Pre-shift Full to override.)';
            showToast(msg, (res.errors || []).length > 0);
          });
        })
        .catch(function (err) {
          if (_planCancelled || (err && err.name === 'AbortError')) return;
          hidePlanningOverlay();
          showToast('Could not apply changes: ' + (err && err.message ? err.message : 'error'), true);
        })
        .finally(function () {
          _planAbortController = null;
          btn.disabled = false;
          btn.textContent = 'Apply & Re-plan';
        });
    });
  }

  // ── O(1) Unordered Set for Duplicate Order ID Detection & Auto-ID ──────
  function _generateUniqueOrderId() {
    var now = new Date();
    var yymmdd = String(now.getFullYear()).slice(-2) +
      String(now.getMonth() + 1).padStart(2, '0') +
      String(now.getDate()).padStart(2, '0');
    var chars = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
    for (var attempt = 0; attempt < 20; attempt++) {
      var suffix = '';
      for (var i = 0; i < 4; i++) suffix += chars.charAt(Math.floor(Math.random() * chars.length));
      var cand = 'ORD_' + yymmdd + '_' + suffix;
      if (!state.orderIdSet.has(cand)) return cand;
    }
    return 'ORD_' + yymmdd + '_' + Date.now().toString(36).toUpperCase().slice(-5);
  }

  function _validateUrgentOrderInputs() {
    var pVal = document.getElementById('ao-pickup').value.trim();
    var dVal = document.getElementById('ao-delivery').value.trim();
    if (!pVal || !dVal) {
      _setUrgentFeedback('Please enter both a pickup and delivery location.', 'warn');
      return null;
    }
    var rawId = document.getElementById('ao-id').value.trim();
    if (rawId && state.orderIdSet.has(rawId.toUpperCase())) {
      _setUrgentFeedback('Order ID "' + rawId + '" already exists. Use a unique ID or leave blank to auto-generate.', 'err');
      showToast('Order ID "' + rawId + '" already exists.', true);
      var idEl = document.getElementById('ao-id');
      if (idEl) idEl.focus();
      return null;
    }
    return { pVal: pVal, dVal: dVal };
  }

  // ── Stage New Order into Pending Tray (from Urgent Modal) ───────────────
  function _readUrgentOrderPayload() {
    var pVal = document.getElementById('ao-pickup').value.trim();
    var dVal = document.getElementById('ao-delivery').value.trim();
    var featRaw = document.getElementById('ao-features').value.trim();
    var reqFeats = featRaw ? featRaw.split(',').map(function (x) { return x.trim(); }).filter(Boolean) : [];
    return {
      order_id: document.getElementById('ao-id').value.trim() || _generateUniqueOrderId(),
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
  }

  var btnStageAdd = document.getElementById('btn-stage-add-order');
  if (btnStageAdd) {
    btnStageAdd.addEventListener('click', function () {
      if (!state.sessionId) return;
      var valid = _validateUrgentOrderInputs();
      if (!valid) return;
      var payload = _readUrgentOrderPayload();
      stagePendingChange({
        type: 'add',
        order_id: payload.order_id,
        payload: payload,
        summary: payload.weight_kg + ' kg · ' + valid.pVal.split(',')[0] + ' → ' + valid.dVal.split(',')[0]
      });
      modalUrgent.classList.remove('open');
      showToast('Queued ' + payload.order_id + ' in pending changes.');
    });
  }

  // ── Edit Order Modal (Stages into Pending Tray) ─────────────────────────
  var modalEditOrder = document.getElementById('modal-edit-order');
  attachLocationSuggest('eo-pickup', 'eo-pickup-sug', function (s) { state.editPickupLoc = s; });
  attachLocationSuggest('eo-delivery', 'eo-delivery-sug', function (s) { state.editDeliveryLoc = s; });
  document.getElementById('btn-close-edit-modal').addEventListener('click', function () { modalEditOrder.classList.remove('open'); });
  document.getElementById('btn-cancel-edit').addEventListener('click', function () { modalEditOrder.classList.remove('open'); });

  function openEditOrderModal(orderId) {
    if (!state.sessionId || !orderId) return;
    fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/orders/' + encodeURIComponent(orderId))
      .then(function (r) { return r.json(); })
      .then(function (det) {
        if (!det || !det.ok) throw new Error('Order not found');
        var staged = _getPendingChangeForOrder(orderId);
        var stagedPay = (staged && staged.type === 'edit') ? staged.payload : {};
        state.editingOrderOrig = det;
        state.editPickupLoc = null;
        state.editDeliveryLoc = null;

        document.getElementById('eo-id').value = det.order_id;
        document.getElementById('eo-id-display').value = det.order_id;
        document.getElementById('eo-title-id').textContent = det.order_id;
        document.getElementById('eo-weight').value = stagedPay.weight_kg !== undefined ? stagedPay.weight_kg : det.weight_kg;
        document.getElementById('eo-vol').value = stagedPay.volume_m3 !== undefined ? stagedPay.volume_m3 : det.volume_m3;
        document.getElementById('eo-pallets').value = stagedPay.pallets !== undefined ? stagedPay.pallets : det.pallets;
        document.getElementById('eo-tw-p').value = stagedPay.tw_pickup || det.tw_pickup;
        document.getElementById('eo-tw-d').value = stagedPay.tw_delivery || det.tw_delivery;
        document.getElementById('eo-pickup').value = (stagedPay.pickup && stagedPay.pickup.raw_address) || det.pickup_address || '';
        document.getElementById('eo-delivery').value = (stagedPay.delivery && stagedPay.delivery.raw_address) || det.delivery_address || '';

        var feats = stagedPay.required_features || det.required_features || [];
        document.getElementById('eo-features').value = feats.join(', ');
        document.querySelectorAll('#eo-req-pills .req-pill').forEach(function (pill) {
          pill.classList.toggle('active', feats.indexOf(pill.getAttribute('data-req')) !== -1);
        });
        var fb = document.getElementById('edit-order-feedback');
        if (fb) {
          fb.textContent = det.is_frozen
            ? 'Note: This order is inside the 30m freeze window (use Pre-shift Full mode in Review to force edit).'
            : 'Changes will be queued until you click Apply & Re-plan.';
        }
        modalEditOrder.classList.add('open');
      })
      .catch(function () { showToast('Could not load order details.', true); });
  }

  document.getElementById('btn-stage-edit-order').addEventListener('click', function () {
    var orig = state.editingOrderOrig;
    if (!orig) return;
    var oid = orig.order_id;
    var wt = parseFloat(document.getElementById('eo-weight').value || '0');
    var vol = parseFloat(document.getElementById('eo-vol').value || '0');
    var pal = parseFloat(document.getElementById('eo-pallets').value || '0');
    var twP = document.getElementById('eo-tw-p').value.trim() || orig.tw_pickup;
    var twD = document.getElementById('eo-tw-d').value.trim() || orig.tw_delivery;
    var pVal = document.getElementById('eo-pickup').value.trim();
    var dVal = document.getElementById('eo-delivery').value.trim();
    var featRaw = document.getElementById('eo-features').value.trim();
    var reqFeats = featRaw ? featRaw.split(',').map(function (x) { return x.trim().toLowerCase(); }).filter(Boolean) : [];

    var editPayload = { order_id: oid, weight_kg: wt, volume_m3: vol, pallets: pal, tw_pickup: twP, tw_delivery: twD, required_features: reqFeats };
    var diffs = [];
    if (wt !== orig.weight_kg) diffs.push(orig.weight_kg + '→' + wt + 'kg');
    if (vol !== orig.volume_m3) diffs.push(orig.volume_m3 + '→' + vol + 'm³');
    if (pal !== orig.pallets) diffs.push(orig.pallets + '→' + pal + 'plt');
    if (twP !== orig.tw_pickup) diffs.push('Pickup TW ' + twP);
    if (twD !== orig.tw_delivery) diffs.push('Drop TW ' + twD);
    if (pVal && (state.editPickupLoc || pVal !== orig.pickup_address)) {
      editPayload.pickup = state.editPickupLoc ? { location_id: state.editPickupLoc.location_id, raw_address: pVal, lat: state.editPickupLoc.lat, lon: state.editPickupLoc.lon } : { raw_address: pVal };
      diffs.push('Pickup updated');
    }
    if (dVal && (state.editDeliveryLoc || dVal !== orig.delivery_address)) {
      editPayload.delivery = state.editDeliveryLoc ? { location_id: state.editDeliveryLoc.location_id, raw_address: dVal, lat: state.editDeliveryLoc.lat, lon: state.editDeliveryLoc.lon } : { raw_address: dVal };
      diffs.push('Delivery updated');
    }
    if (reqFeats.join(',') !== (orig.required_features || []).join(',')) {
      diffs.push(reqFeats.length ? reqFeats.join(', ') : 'Standard truck');
    }
    if (!diffs.length) {
      modalEditOrder.classList.remove('open');
      return;
    }
    stagePendingChange({
      type: 'edit',
      order_id: oid,
      payload: editPayload,
      summary: diffs.join(' · ')
    });
    modalEditOrder.classList.remove('open');
    showToast('Staged edit for ' + oid + '.');
  });

  document.getElementById('btn-add-order').addEventListener('click', function () {
    if (!state.sessionId) return;
    var valid = _validateUrgentOrderInputs();
    if (!valid) return;
    var payload = _readUrgentOrderPayload();
    fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/orders/add', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
    }).then(function (r) { return r.json(); }).then(function (res) {
      var reasonDesc = res.reason_code ? _formatReasonDetail(res.reason_code) : 'No compatible slot found.';
      var info, toastMsg, tone;
      var assignedRt = null, pStop = null, dStop = null;
      if (res.decision === 'ACCEPTED') {
        if (res.plan && res.plan.routes) {
          (res.plan.routes || []).some(function (rt) {
            var stops = rt.stops || [];
            var ps = stops.find(function (s) { return s.order_id === res.order_id && s.action === 'PICKUP'; });
            var ds = stops.find(function (s) { return s.order_id === res.order_id && s.action === 'DELIVERY'; });
            if (ps || ds) { assignedRt = rt; pStop = ps; dStop = ds; return true; }
            return false;
          });
        }
        var vehLabel = assignedRt ? assignedRt.vehicle_id : 'fleet route';
        var pEta = (pStop && pStop.arrival) ? String(pStop.arrival).slice(0, 5) : '--';
        var dEta = (dStop && dStop.arrival) ? String(dStop.arrival).slice(0, 5) : '--';
        info = 'Order ' + res.order_id + ' assigned to ' + vehLabel + '\nEst. pickup: ' + pEta + ' · Est. drop: ' + dEta;
        toastMsg = 'Order ' + res.order_id + ' assigned to ' + vehLabel + ' (Pickup ' + pEta + ', Drop ' + dEta + ').';
        tone = 'ok';
      } else if (res.decision === 'DEFERRED') {
        var retryStr = res.next_retry_at ? (' (next retry ' + String(res.next_retry_at).slice(0, 5) + ')') : '';
        info = 'Order ' + res.order_id + ' deferred' + retryStr + '\nReason: ' + reasonDesc;
        toastMsg = 'Order ' + res.order_id + ' deferred — ' + reasonDesc;
        tone = 'warn';
      } else {
        info = 'Order ' + res.order_id + ' rejected\nReason: ' + reasonDesc;
        toastMsg = 'Order ' + res.order_id + ' rejected — ' + reasonDesc;
        tone = 'err';
      }
      _setUrgentFeedback(info, tone);
      showToast(toastMsg, res.decision === 'REJECTED');
      if (res.decision === 'ACCEPTED' && assignedRt) {
        state.selectedVehicleId = assignedRt.vehicle_id;
        state.selectedOrderId = res.order_id;
      }
      if (res.plan) applyPlanUpdate(res.plan);
    }).catch(function () {
      _setUrgentFeedback('Could not schedule order. Please check your details and try again.', 'err');
      showToast('Could not schedule order. Please try again.', true);
    });
  });

  document.getElementById('btn-retry-deferred').addEventListener('click', function () {
    if (!state.sessionId) return;
    var ct = document.getElementById('inp-current-time').value.trim() || '07:00';
    fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/deferred/retry-due?current_time=' + encodeURIComponent(ct), { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        var retried = res.retried_count || 0;
        var accepted = (res.accepted_ids || []).length;
        showToast(retried === 0 ? 'No deferred orders are ready to retry yet.' : ('Checked ' + retried + ' waiting ' + (retried === 1 ? 'order' : 'orders') + ': ' + accepted + ' scheduled.'));
        if (res.plan) applyPlanUpdate(res.plan);
      });
  });

  function _runManualReoptimize(url, estMs, doneMsgFn) {
    if (!state.sessionId) return;
    if (_planAbortController) {
      try { _planAbortController.abort(); } catch (e) {}
    }
    _planCancelled = false;
    _planAbortController = typeof AbortController !== 'undefined' ? new AbortController() : null;
    showPlanningOverlay(estMs);
    var fetchOpts = { method: 'POST' };
    if (_planAbortController) fetchOpts.signal = _planAbortController.signal;

    fetch(url, fetchOpts)
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.detail || 'Re-optimize failed'); return j; }); })
      .then(function (res) {
        if (_planCancelled) return;
        completePlanningOverlay(function () {
          if (_planCancelled) return;
          if (res && res.routes) applyPlanUpdate(res);
          showToast(doneMsgFn(res));
        });
      })
      .catch(function (err) {
        if (_planCancelled || (err && err.name === 'AbortError')) return;
        hidePlanningOverlay();
        showToast('Could not re-plan: ' + (err && err.message ? err.message : 'error'), true);
      })
      .finally(function () {
        _planAbortController = null;
      });
  }

  document.getElementById('btn-reoptimize').addEventListener('click', function () {
    if (!state.sessionId) return;
    var ct = document.getElementById('inp-current-time').value.trim() || '07:00';
    _runManualReoptimize(
      API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/reoptimize?mode=live_freeze&current_time=' + encodeURIComponent(ct),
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
        API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/reoptimize?mode=pre_shift&time_limit_s=15&alns_max_iterations=900&current_time=' + encodeURIComponent(ct),
        15000,
        function () { return 'Full pre-shift re-plan complete.'; }
      );
    });
  }

  var modalEod = document.getElementById('modal-eod');
  document.getElementById('btn-end-of-day').addEventListener('click', function () {
    if (!state.sessionId || !state.plan) return;
    var defCnt = (state.plan.deferred_queue || []).length;
    document.getElementById('eod-summary-text').textContent = defCnt === 0
      ? 'No deferred orders pending — all active routes will close cleanly.'
      : (defCnt === 1 ? '1 deferred order will move to Next-Day Backlog.' : (defCnt + ' deferred orders will move to Next-Day Backlog.'));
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
        var moved = res.moved_to_next_day || 0;
        showToast(moved === 0 ? 'End of Day complete. No deferred orders needed carryover.' : ('End of Day complete — moved ' + moved + (moved === 1 ? ' order' : ' orders') + ' to Next-Day Backlog.'));
        if (res.plan) applyPlanUpdate(res.plan);
      });
  });

  loadFleetCatalog('');

  function checkHealth() {
    var brandEl = document.getElementById('brand-logo');
    fetch(API_BASE + '/health').then(function (r) { return r.json(); }).then(function (d) {
      if (!brandEl) return;
      if (d.cch_loaded && d.snap_loaded) {
        brandEl.title = 'Logistra · Road network & dispatch engine ready';
      } else {
        brandEl.title = 'Logistra · Warming up road network...';
      }
    }).catch(function () {
      if (brandEl) brandEl.title = 'Logistra · Unable to reach dispatch server';
    });
  }
  // ── Phase 6.1-D: Unified Simulation (All-Fleet Map + 4-Wave Weather Scenario) ─
  var _simTimer = null;
  var _simStepsSinceBackend = 0;
  var _simNetworkBusy = false;
  var _simFiredWaves = {};

  var SIM_WEATHER_WAVES = [
    { mins: 8 * 60, hhmm: '08:00', wave: 'light', label: 'Wave 1: Light Drizzle (minor delay)' },
    { mins: 8 * 60 + 30, hhmm: '08:30', wave: 'storm', label: 'Wave 2: Heavy Storm (major impact)' },
    { mins: 9 * 60 + 15, hhmm: '09:15', wave: 'minor_shift', label: 'Wave 3: Moderate Traffic Shift' },
    { mins: 10 * 60, hhmm: '10:00', wave: 'clear', label: 'Wave 4: Clear Sky (normal traffic restored)' }
  ];

  function formatMinToHHMMSS(mins) {
    var hh = String(Math.floor(mins / 60)).padStart(2, '0');
    var mm = String(mins % 60).padStart(2, '0');
    return hh + ':' + mm + ':00';
  }

  function _applySimPlanPreservingClock(planObj, fallbackSid) {
    if (!planObj || (planObj.session_id && state.sessionId && planObj.session_id !== state.sessionId)) return;
    var curInp = document.getElementById('inp-current-time');
    var curLiveTime = curInp ? curInp.value.trim() : '';
    var prevClock = state.plan && state.plan.current_time ? state.plan.current_time : '';
    applyPlanUpdate(planObj);
    // Bảo toàn đồng hồ UI tiến liên tục trong lúc backend chạy wave/tick nền (tránh giật lùi xe)
    var bestClock = prevClock || (curLiveTime ? (curLiveTime.length === 5 ? curLiveTime + ':00' : curLiveTime) : '');
    if (bestClock && H.hhmmToMinutes(bestClock) > H.hhmmToMinutes(state.plan.current_time)) {
      state.plan.current_time = bestClock;
      var hdrT1 = document.getElementById('hdr-time');
      if (hdrT1) hdrT1.textContent = bestClock;
      if (curInp) curInp.value = bestClock.slice(0, 5);
    }
  }

  function stepRollingTick(forceReopt) {
    if (!state.sessionId || !state.plan) return Promise.resolve();
    var inpT = document.getElementById('inp-current-time');
    var prevMins = H.hhmmToMinutes(inpT.value.trim() || state.plan.current_time || '07:00');
    var mins = prevMins + 2;
    if (mins > 20 * 60) {
      clearInterval(_simTimer); _simTimer = null;
      _setBtnLabel(document.getElementById('btn-sim-toggle'), '\u25B6 Sim');
      showToast('Simulation complete (reached 20:00 shift end).');
      return Promise.resolve();
    }
    var hhmm = formatMinToHHMMSS(mins).slice(0, 5);
    inpT.value = hhmm;
    state.plan.current_time = formatMinToHHMMSS(mins);
    var hdrT2 = document.getElementById('hdr-time');
    if (hdrT2) hdrT2.textContent = state.plan.current_time;

    // Cập nhật vị trí tất cả xe & polyline mượt mỗi tick UI — KHÔNG bị khóa khi backend đang tính wave
    if (mapModal.classList.contains('open') && state.selectedVehicleId) {
      drawMapPopupRoutes(true);
    }
    if (state.activeDockTab === 'gantt') {
      renderDockBody();
    }

    if (_simNetworkBusy) {
      return Promise.resolve();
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
      var reqSid = state.sessionId;
      _simNetworkBusy = true;
      _simStepsSinceBackend = 0;
      showToast(dueWave.label + ' at ' + dueWave.hhmm + '...');
      return fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(reqSid) + '/weather-wave', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ wave: dueWave.wave, current_time: dueWave.hhmm, customize_cch: true })
      })
        .then(function (r) { return r.json(); })
        .then(function (res) {
          if (state.sessionId !== reqSid) return res;
          if (res && res.plan) _applySimPlanPreservingClock(res.plan, reqSid);
          if (res && res.metric_sync) {
            var ms = res.metric_sync;
            showToast(dueWave.label + ' — max delay ' + Math.round(ms.max_eta_drift_min || 0) + ' min' + (res.reoptimized ? ' · Routes rebalanced' : ' · Current routes kept'));
          }
          if (mapModal.classList.contains('open') && state.selectedVehicleId) {
            return openMapPopup(state.selectedVehicleId, true).then(function () { return res; });
          }
          return res;
        })
        .catch(function () { showToast(dueWave.label + ' update failed.', true); })
        .finally(function () { _simNetworkBusy = false; });
    }

    _simStepsSinceBackend += 2;
    if (!forceReopt && _simStepsSinceBackend < 15) {
      return Promise.resolve();
    }
    _simStepsSinceBackend = 0;
    var tickSid = state.sessionId;
    _simNetworkBusy = true;

    return fetch(API_BASE + '/vrp/plan/' + encodeURIComponent(tickSid) + '/tick?current_time=' + encodeURIComponent(hhmm) + '&force_reopt=' + (forceReopt ? 'true' : 'false'), { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (state.sessionId !== tickSid) return res;
        if (res && res.plan) _applySimPlanPreservingClock(res.plan, tickSid);
        if (mapModal.classList.contains('open') && state.selectedVehicleId) {
          return openMapPopup(state.selectedVehicleId, true).then(function () { return res; });
        }
        return res;
      })
      .finally(function () { _simNetworkBusy = false; });
  }

  document.getElementById('btn-sim-toggle').addEventListener('click', function () {
    if (!state.sessionId || !state.plan) return;
    if (_simTimer) {
      clearInterval(_simTimer); _simTimer = null;
      _setBtnLabel(this, '\u25B6 Sim');
      showToast('Simulation paused.');
    } else {
      _setBtnLabel(this, '\u23F8 Pause');
      _simStepsSinceBackend = 0;
      _simNetworkBusy = false;
      var curT = H.hhmmToMinutes(document.getElementById('inp-current-time').value.trim() || state.plan.current_time || '07:00');
      SIM_WEATHER_WAVES.forEach(function (w) {
        if (curT > w.mins) _simFiredWaves[w.hhmm] = true;
        else delete _simFiredWaves[w.hhmm];
      });
      // Tự động mở All-Fleet Map để quan sát lộ trình tất cả các xe qua từng Wave
      state.mapMode = 'all';
      var focusVid = state.selectedVehicleId || ((state.plan.routes && state.plan.routes[0]) ? state.plan.routes[0].vehicle_id : null);
      if (focusVid) openMapPopup(focusVid, false);
      showToast('Live simulation started across the fleet (weather waves at 08:00, 08:30, 09:15, 10:00).');
      stepRollingTick(false);
      _simTimer = setInterval(function () { stepRollingTick(false); }, 400);
    }
  });

  function initInfoPopovers() {
    var pop = document.getElementById('info-popover');
    if (!pop) return;
    function showPop(el) {
      var text = el && el.getAttribute('data-tip');
      if (!text) return;
      pop.textContent = text;
      pop.classList.add('visible');
      var r = el.getBoundingClientRect();
      var pw = pop.offsetWidth || 260;
      var ph = pop.offsetHeight || 60;
      var left, top;
      if (el.classList.contains('info-hover-row')) {
        // Place beside Import menu row so sibling rows below remain clickable and unobstructed
        if (r.right + pw + 18 <= window.innerWidth) {
          left = r.right + 10;
        } else {
          left = Math.max(10, r.left - pw - 10);
        }
        top = Math.max(10, Math.min(window.innerHeight - ph - 10, r.top));
      } else {
        left = Math.max(10, Math.min(window.innerWidth - pw - 10, r.left + r.width / 2 - pw / 2));
        top = (r.bottom + ph + 10 < window.innerHeight) ? (r.bottom + 8) : (r.top - ph - 8);
      }
      pop.style.left = left + 'px';
      pop.style.top = Math.max(10, top) + 'px';
    }
    function hidePop() { pop.classList.remove('visible'); }
    document.addEventListener('mouseover', function (e) {
      var t = e.target && e.target.closest ? e.target.closest('.info-tip-btn, .info-hover-row') : null;
      if (t && t.getAttribute('data-tip')) showPop(t);
    });
    document.addEventListener('mouseout', function (e) {
      var t = e.target && e.target.closest ? e.target.closest('.info-tip-btn, .info-hover-row') : null;
      if (t && (!e.relatedTarget || !t.contains(e.relatedTarget))) hidePop();
    });
    document.addEventListener('click', hidePop);
  }
  initInfoPopovers();

  // ── Shadcn Command Controller (Shared: Topbar Global + Vehicle Filter) ───
  var CMD_ICONS = {
    truck: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 18V6a2 2 0 0 0-2-2H4a2 2 0 0 0-2 2v11a1 1 0 0 0 1 1h2"/><path d="M15 18H9"/><path d="M19 18h2a1 1 0 0 0 1-1v-3.65a1 1 0 0 0-.22-.624l-3.48-4.35A1 1 0 0 0 17.52 8H14"/><circle cx="17" cy="18" r="2"/><circle cx="7" cy="18" r="2"/></svg>',
    play: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="6 3 20 12 6 21 6 3"/></svg>',
    refresh: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></svg>',
    plus: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><path d="M8 12h8"/><path d="M12 8v8"/></svg>',
    map: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="3 6 9 3 15 6 21 3 21 18 15 21 9 18 3 21"/><line x1="9" y1="3" x2="9" y2="18"/><line x1="15" y1="6" x2="15" y2="21"/></svg>',
    sliders: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/></svg>',
    imp: '<img src="/square-arrow-up-enter.png?v=1" alt="" width="14" height="14" style="display:block;object-fit:contain;" />',
    exp: '<img src="/square-arrow-up-exit.png?v=1" alt="" width="14" height="14" style="display:block;object-fit:contain;" />',
    pkg: '<img src="/package-plus.png?v=1" alt="" width="14" height="14" style="display:block;object-fit:contain;" />',
    layers: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="4" width="18" height="16" rx="2"/><line x1="3" y1="10" x2="21" y2="10"/></svg>'
  };

  function setupCommandMenu(cfg) {
    var root = document.getElementById(cfg.rootId);
    var input = document.getElementById(cfg.inputId);
    var list = document.getElementById(cfg.listId);
    if (!root || !input || !list) return null;

    var flatItems = [];
    var activeIdx = -1;

    function isOpen() { return root.classList.contains('open'); }
    function setOpen(v) {
      root.classList.toggle('open', !!v);
      root.setAttribute('aria-expanded', v ? 'true' : 'false');
      if (!v) activeIdx = -1;
    }

    function updateActiveVisual() {
      var nodes = list.querySelectorAll('.cmd-item');
      nodes.forEach(function (n, i) { n.classList.toggle('active', i === activeIdx); });
      if (activeIdx >= 0 && nodes[activeIdx] && nodes[activeIdx].scrollIntoView) {
        nodes[activeIdx].scrollIntoView({ block: 'nearest' });
      }
    }

    function render() {
      var q = input.value.trim().toLowerCase();
      var groups = cfg.getGroups(q) || [];
      flatItems = [];
      var htmlParts = [];
      groups.forEach(function (grp) {
        var visible = (grp.items || []).filter(function (it) {
          if (!q) return true;
          var hay = ((it.label || '') + ' ' + (it.keywords || '')).toLowerCase();
          return hay.indexOf(q) !== -1;
        });
        if (!visible.length) return;
        if (htmlParts.length) htmlParts.push('<div class="cmd-separator" role="separator"></div>');
        htmlParts.push('<div class="cmd-group"><div class="cmd-group-heading">' + H.escapeHtml(grp.heading) + '</div>');
        visible.forEach(function (it) {
          var idx = flatItems.length;
          flatItems.push(it);
          var disAttr = it.disabled ? ' aria-disabled="true"' : '';
          htmlParts.push('<button type="button" class="cmd-item" role="option" data-cmd-idx="' + idx + '"' + disAttr + '>' +
            '<span class="cmd-item-ico">' + (it.icon || CMD_ICONS.layers) + '</span>' +
            '<span>' + H.escapeHtml(it.label) + '</span>' +
            (it.shortcut ? '<span class="cmd-shortcut">' + H.escapeHtml(it.shortcut) + '</span>' : '') +
            '</button>');
        });
        htmlParts.push('</div>');
      });
      if (!flatItems.length) {
        list.innerHTML = '<div class="cmd-empty">No results found.</div>';
        activeIdx = -1;
      } else {
        list.innerHTML = htmlParts.join('');
        activeIdx = flatItems.findIndex(function (it) { return !it.disabled; });
        updateActiveVisual();
      }
      list.querySelectorAll('.cmd-item').forEach(function (btn) {
        btn.addEventListener('mousedown', function (e) { e.preventDefault(); });
        btn.addEventListener('click', function (e) {
          e.stopPropagation();
          var item = flatItems[parseInt(btn.getAttribute('data-cmd-idx'), 10)];
          if (!item || item.disabled) return;
          setOpen(false);
          item.onSelect();
        });
      });
    }

    input.addEventListener('focus', function () {
      closeAllMenus(root);
      document.querySelectorAll('.cmd-root.open').forEach(function (el) {
        if (el !== root) el.classList.remove('open');
      });
      render();
      setOpen(true);
    });
    input.addEventListener('click', function (e) {
      e.stopPropagation();
      if (!isOpen()) { render(); setOpen(true); }
    });
    input.addEventListener('input', function () {
      if (cfg.onInput) cfg.onInput(input.value);
      render();
      setOpen(true);
    });
    input.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { setOpen(false); input.blur(); return; }
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        if (!isOpen()) { render(); setOpen(true); return; }
        var step = e.key === 'ArrowDown' ? 1 : -1;
        for (var tries = 0; tries < flatItems.length; tries++) {
          activeIdx = (activeIdx + step + flatItems.length) % flatItems.length;
          if (!flatItems[activeIdx].disabled) break;
        }
        updateActiveVisual();
        return;
      }
      if (e.key === 'Enter' && isOpen() && activeIdx >= 0 && flatItems[activeIdx] && !flatItems[activeIdx].disabled) {
        e.preventDefault();
        var item = flatItems[activeIdx];
        setOpen(false);
        item.onSelect();
      }
    });
    root.addEventListener('click', function (e) { e.stopPropagation(); });
    document.addEventListener('click', function () { setOpen(false); });
    return { open: function () { render(); setOpen(true); input.focus(); } };
  }

  // Instance 1: Vehicle Filter Command (ONLY vehicle filtering & active truck selection)
  setupCommandMenu({
    rootId: 'fleet-cmd',
    inputId: 'fleet-search-q',
    listId: 'fleet-cmd-list',
    getGroups: function () {
      var list = (state.allCatalogTypes && state.allCatalogTypes.length) ? state.allCatalogTypes : state.catalogTypes;
      var groups = [];
      var typeItems = [{
        label: 'All Vehicle Types',
        keywords: 'all clear reset fleet',
        icon: CMD_ICONS.truck,
        shortcut: String(list.length),
        onSelect: function () {
          document.getElementById('fleet-search-q').value = '';
          loadFleetCatalog('');
        }
      }];
      list.forEach(function (t) {
        var owned = t.total_owned_count !== undefined ? t.total_owned_count : (t.total_owned !== undefined ? t.total_owned : 1);
        var cnt = state.selectedCounts[t.type_id] !== undefined ? state.selectedCounts[t.type_id] : owned;
        typeItems.push({
          label: t.type_id + (t.name ? ' — ' + t.name : ''),
          keywords: (t.features || []).join(' ') + ' ' + (t.default_depot_id || ''),
          icon: CMD_ICONS.truck,
          shortcut: cnt + ' units',
          onSelect: function () {
            document.getElementById('fleet-search-q').value = t.type_id;
            loadFleetCatalog(t.type_id);
          }
        });
      });
      groups.push({ heading: 'Vehicle Types', items: typeItems });

      if (state.plan && (state.plan.routes || []).length) {
        groups.push({
          heading: 'Planned Fleet',
          items: state.plan.routes.map(function (rt) {
            return {
              label: rt.vehicle_id + (rt.license_plate ? ' · ' + rt.license_plate : ''),
              keywords: 'route vehicle truck',
              icon: CMD_ICONS.truck,
              shortcut: H.countRouteOrders(rt) + ' ord',
              onSelect: function () {
                state.selectedVehicleId = rt.vehicle_id;
                state.selectedOrderId = null;
                renderTruckStage();
                renderVehicleStrip();
                renderDockBody();
              }
            };
          })
        });
      }
      return groups;
    }
  });

  // Instance 2: Topbar Center Global Command (Full Features)
  var globalCmdCtrl = setupCommandMenu({
    rootId: 'global-cmd',
    inputId: 'global-cmd-input',
    listId: 'global-cmd-list',
    getGroups: function (q) {
      var hasSess = !!state.sessionId;
      var clickId = function (id) { return function () { var el = document.getElementById(id); if (el) el.click(); }; };
      var groups = [
        {
          heading: 'Planning & Dispatch',
          items: [
            { label: 'Run Planning', keywords: 'solve start dispatch', icon: CMD_ICONS.play, shortcut: '⌘↵', onSelect: clickId('btn-run-plan') },
            { label: 'Retry Deferred', keywords: 'recheck waiting orders', icon: CMD_ICONS.refresh, disabled: !hasSess, onSelect: clickId('btn-retry-deferred') },
            { label: 'Re-optimize (30m Freeze)', keywords: 'rebalance freeze', icon: CMD_ICONS.refresh, disabled: !hasSess, onSelect: clickId('btn-reoptimize') },
            { label: 'Insert Urgent Order', keywords: 'add new order pdptw', icon: CMD_ICONS.plus, shortcut: '⌘U', disabled: !hasSess, onSelect: clickId('btn-open-urgent-modal') },
            { label: _simTimer ? 'Pause Simulation' : 'Start Simulation (4 Weather Waves)', keywords: 'sim weather live map', icon: CMD_ICONS.play, disabled: !hasSess, onSelect: clickId('btn-sim-toggle') },
            { label: 'Planning Options', keywords: 'budget delay settings', icon: CMD_ICONS.sliders, onSelect: function () { var b = document.getElementById('btn-solver-opts'); if (b) b.click(); } },
            { label: 'End of Day', keywords: 'close shift carryover', icon: CMD_ICONS.layers, disabled: !hasSess, onSelect: clickId('btn-end-of-day') }
          ]
        },
        {
          heading: 'Import & Export',
          items: [
            { label: 'Import Trucks (.xlsx)', keywords: 'upload vehicle catalog', icon: CMD_ICONS.truck, onSelect: clickId('fleet-xlsx-file') },
            { label: 'Import Orders (.xlsx)', keywords: 'upload order workbook', icon: CMD_ICONS.pkg, onSelect: clickId('orders-xlsx-file') },
            { label: 'Export Vehicle Types Template', keywords: 'download xlsx template fleet', icon: CMD_ICONS.exp, onSelect: function () { window.location.href = API_BASE + '/vrp/templates/vehicle-types.xlsx'; } },
            { label: 'Export Orders Sample Template', keywords: 'download xlsx template orders', icon: CMD_ICONS.exp, onSelect: function () { window.location.href = API_BASE + '/vrp/templates/orders.xlsx'; } },
            { label: 'Export Next-Day Backlog', keywords: 'download backlog tomorrow', icon: CMD_ICONS.exp, disabled: !hasSess, onSelect: clickId('btn-export-backlog') }
          ]
        },
        {
          heading: 'Views & Inspector',
          items: [
            { label: 'Gantt Timeline', keywords: 'tab schedule chart', icon: CMD_ICONS.layers, onSelect: function () { switchDockTab('gantt'); } },
            { label: 'Fleet Routes', keywords: 'tab summary table', icon: CMD_ICONS.layers, onSelect: function () { switchDockTab('routes'); } },
            { label: 'Deferred Queue', keywords: 'tab waiting orders', icon: CMD_ICONS.layers, onSelect: function () { switchDockTab('deferred'); } },
            { label: 'Next-Day Backlog', keywords: 'tab carryover tomorrow', icon: CMD_ICONS.layers, onSelect: function () { switchDockTab('backlog'); } },
            { label: 'Rejected Orders', keywords: 'tab unassigned failed', icon: CMD_ICONS.layers, onSelect: function () { switchDockTab('rejected'); } },
            { label: 'Toggle Load Planning Drawer', keywords: 'show route stops sidebar', icon: CMD_ICONS.truck, shortcut: 'R', disabled: !state.selectedVehicleId, onSelect: clickId('btn-toggle-route-sidebar') },
            { label: 'Open Vehicle Live Map', keywords: 'view map leaflet', icon: CMD_ICONS.map, shortcut: 'M', disabled: !state.selectedVehicleId, onSelect: clickId('btn-open-map-popup') }
          ]
        }
      ];

      if (state.plan && (state.plan.routes || []).length) {
        var dyn = [];
        state.plan.routes.forEach(function (rt) {
          dyn.push({
            label: rt.vehicle_id + (rt.license_plate ? ' (' + rt.license_plate + ')' : ''),
            keywords: 'vehicle select map ' + (rt.depot_id || ''),
            icon: CMD_ICONS.truck,
            shortcut: rt.total_dist_km.toFixed(1) + ' km',
            onSelect: function () {
              state.selectedVehicleId = rt.vehicle_id;
              state.selectedOrderId = null;
              renderTruckStage();
              renderVehicleStrip();
              renderDockBody();
            }
          });
          if (q) {
            (rt.stops || []).forEach(function (st) {
              if (st.action === 'PICKUP') {
                dyn.push({
                  label: st.order_id + ' · ' + (st.location_name || st.location_id),
                  keywords: 'order stop ' + rt.vehicle_id,
                  icon: CMD_ICONS.pkg,
                  shortcut: rt.vehicle_id,
                  onSelect: function () {
                    state.selectedVehicleId = rt.vehicle_id;
                    state.selectedOrderId = st.order_id;
                    renderTruckStage();
                    renderVehicleStrip();
                    setRouteSidebarOpen(true);
                  }
                });
              }
            });
          }
        });
        groups.push({ heading: q ? 'Matching Vehicles & Orders' : 'Active Vehicles', items: dyn.slice(0, 18) });
      }
      return groups;
    }
  });

  document.addEventListener('keydown', function (e) {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      if (globalCmdCtrl) globalCmdCtrl.open();
    }
  });

  checkHealth();
  setInterval(checkHealth, 30000);
})();
