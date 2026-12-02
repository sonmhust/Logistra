/* Logistra Core Namespace, State, Formatting Helpers, Dropdowns & Health */
(function () {
  'use strict';

  var L = window.Logistra = window.Logistra || {};
  var H = L.H = window.PDPTWHelpers;
  L.API_BASE = '';
  L.ROUTE_PALETTE = ['#0284C7', '#2563EB', '#059669', '#EA580C', '#0D9488', '#DB2777', '#D97706', '#4F46E5'];

  L.state = {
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

  L.showToast = function (msg, isErr) {
    var t = document.getElementById('toast');
    if (!t) return;
    t.textContent = msg;
    t.classList.toggle('error', !!isErr);
    t.classList.add('show');
    clearTimeout(t._timer);
    t._timer = setTimeout(function () { t.classList.remove('show'); }, 5200);
  };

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

  L.formatVerifyError = function (label, vr) {
    var resolved = (vr && vr.resolved) || {};
    var rawReason = String(resolved.reject_reason || '');
    var reasonText = _VERIFY_REJECT_LABELS[rawReason];
    if (!reasonText && rawReason.indexOf('PROVIDED_COORDS_') === 0) {
      reasonText = 'coordinates could not be matched to a road';
    }
    return label + ': ' + (reasonText || 'could not verify this address');
  };

  L.formatReasonBadge = function (code) {
    if (!code) return 'Pending';
    return _REASON_BADGE_LABELS[code] || H.formatFeatureLabel(code);
  };

  L.formatReasonDetail = function (code, rawDetail) {
    var explained = H.explainReasonCode(code);
    if (explained && explained !== code) return explained;
    return rawDetail || L.formatReasonBadge(code);
  };

  L.setUrgentFeedback = function (text, tone) {
    var el = document.getElementById('add-order-feedback');
    if (!el) return;
    el.textContent = text;
    el.classList.remove('is-ok', 'is-warn', 'is-err');
    if (tone === 'ok') el.classList.add('is-ok');
    else if (tone === 'warn') el.classList.add('is-warn');
    else if (tone === 'err') el.classList.add('is-err');
  };

  L.setBtnLabel = function (btn, text) {
    if (!btn) return;
    var sp = btn.querySelector('span');
    if (sp) sp.textContent = text;
    else btn.textContent = text;
  };

  L.switchDockTab = function (dockName) {
    var tab = document.querySelector('.gantt-card .nav-tab[data-dock="' + dockName + '"]');
    if (tab) tab.click();
  };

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

  L.closeAllMenus = function (exceptTarget) {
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
  };

  function _bindDropdownToggle(trigger, menu, onToggle) {
    if (!trigger || !menu) return;
    trigger.addEventListener('click', function (e) {
      e.stopPropagation();
      var willOpen = !menu.classList.contains('open');
      L.closeAllMenus();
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
        setTimeout(function () { L.closeAllMenus(); }, 0);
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
  document.addEventListener('click', function () { L.closeAllMenus(); });

  document.getElementById('btn-import-trucks-item').addEventListener('click', function () {
    L.closeAllMenus();
    document.getElementById('fleet-xlsx-file').click();
  });
  document.getElementById('btn-import-orders-item').addEventListener('click', function () {
    L.closeAllMenus();
    document.getElementById('orders-xlsx-file').click();
  });
  document.getElementById('btn-export-updated-orders').addEventListener('click', function () {
    if (!L.state.sessionId) { L.showToast('Run planning first before exporting Updated Orders.', true); return; }
    L.closeAllMenus();
    window.location.href = L.API_BASE + '/vrp/plan/' + encodeURIComponent(L.state.sessionId) + '/orders/export-xlsx';
  });
  document.getElementById('btn-export-backlog').addEventListener('click', function () {
    if (!L.state.sessionId) { L.showToast('Run planning first before exporting Next-Day Backlog.', true); return; }
    L.closeAllMenus();
    L.switchDockTab('backlog');
    window.location.href = L.API_BASE + '/vrp/plan/' + encodeURIComponent(L.state.sessionId) + '/backlog/export-xlsx';
  });

  L.syncOrderIdSet = function (planData) {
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
    (L.state.pendingChanges || []).forEach(function (c) {
      if (!c.order_id) return;
      var k = String(c.order_id).trim().toUpperCase();
      if (c.type === 'delete') s.delete(k);
      else if (c.type === 'add') s.add(k);
    });
    L.state.orderIdSet = s;
  };

  L.updateHeaderStrip = function (data) {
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
  };

  L.applyPlanUpdate = function (planData) {
    L.state.plan = planData;
    L.syncOrderIdSet(planData);
    var prevCache = L.state.geoCache || {};
    var nextCache = {};
    (planData.routes || []).forEach(function (r) {
      var c = prevCache[r.vehicle_id];
      if (c && c.route_epoch === r.route_epoch && c.route_seq === r.route_seq) {
        nextCache[r.vehicle_id] = c;
      }
    });
    L.state.geoCache = nextCache;
    if (L.state.selectedVehicleId && !(planData.routes || []).some(function (r) { return r.vehicle_id === L.state.selectedVehicleId; })) {
      L.state.selectedVehicleId = (planData.routes && planData.routes[0]) ? planData.routes[0].vehicle_id : null;
    }
    L.updateHeaderStrip(planData);
    if (L.renderTruckStage) L.renderTruckStage();
    if (L.renderVehicleStrip) L.renderVehicleStrip();
    if (L.renderDockBody) L.renderDockBody();
    setTimeout(function () {
      if (L.preloadAllFleetGeometries) L.preloadAllFleetGeometries(planData);
    }, 120);
  };

  L.checkHealth = function () {
    var brandEl = document.getElementById('brand-logo');
    fetch(L.API_BASE + '/health').then(function (r) { return r.json(); }).then(function (d) {
      if (!brandEl) return;
      if (d.cch_loaded && d.snap_loaded) {
        brandEl.title = 'Logistra · Road network & dispatch engine ready';
      } else {
        brandEl.title = 'Logistra · Warming up road network...';
      }
    }).catch(function () {
      if (brandEl) brandEl.title = 'Logistra · Unable to reach dispatch server';
    });
  };
})();
