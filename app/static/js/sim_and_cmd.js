/* Logistra Weather Simulation, Info Popovers, Shadcn Command Palette & Health Boot */
(function () {
  'use strict';

  var L = window.Logistra;
  var H = L.H;
  var state = L.state;

  // ── Unified Simulation (All-Fleet Map + 4-Wave Weather Scenario) ────────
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

  function _applySimPlanPreservingClock(planObj) {
    if (!planObj || (planObj.session_id && state.sessionId && planObj.session_id !== state.sessionId)) return;
    var curInp = document.getElementById('inp-current-time');
    var curLiveTime = curInp ? curInp.value.trim() : '';
    var prevClock = state.plan && state.plan.current_time ? state.plan.current_time : '';
    L.applyPlanUpdate(planObj);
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
      L.setBtnLabel(document.getElementById('btn-sim-toggle'), '\u25B6 Sim');
      L.showToast('Simulation complete (reached 20:00 shift end).');
      return Promise.resolve();
    }
    var hhmm = formatMinToHHMMSS(mins).slice(0, 5);
    inpT.value = hhmm;
    state.plan.current_time = formatMinToHHMMSS(mins);
    var hdrT2 = document.getElementById('hdr-time');
    if (hdrT2) hdrT2.textContent = state.plan.current_time;

    if (L.mapModal && L.mapModal.classList.contains('open') && state.selectedVehicleId) {
      L.drawMapPopupRoutes(true);
    }
    if (state.activeDockTab === 'gantt') {
      L.renderDockBody();
    }

    if (_simNetworkBusy) return Promise.resolve();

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
      L.showToast(dueWave.label + ' at ' + dueWave.hhmm + '...');
      return fetch(L.API_BASE + '/vrp/plan/' + encodeURIComponent(reqSid) + '/weather-wave', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ wave: dueWave.wave, current_time: dueWave.hhmm, customize_cch: true })
      })
        .then(function (r) { return r.json(); })
        .then(function (res) {
          if (state.sessionId !== reqSid) return res;
          if (res && res.plan) _applySimPlanPreservingClock(res.plan);
          if (res && res.metric_sync) {
            var ms = res.metric_sync;
            L.showToast(dueWave.label + ' — max delay ' + Math.round(ms.max_eta_drift_min || 0) + ' min' + (res.reoptimized ? ' · Routes rebalanced' : ' · Current routes kept'));
          }
          if (L.mapModal && L.mapModal.classList.contains('open') && state.selectedVehicleId) {
            return L.openMapPopup(state.selectedVehicleId, true).then(function () { return res; });
          }
          return res;
        })
        .catch(function () { L.showToast(dueWave.label + ' update failed.', true); })
        .finally(function () { _simNetworkBusy = false; });
    }

    _simStepsSinceBackend += 2;
    if (!forceReopt && _simStepsSinceBackend < 15) return Promise.resolve();
    _simStepsSinceBackend = 0;
    var tickSid = state.sessionId;
    _simNetworkBusy = true;

    return fetch(L.API_BASE + '/vrp/plan/' + encodeURIComponent(tickSid) + '/tick?current_time=' + encodeURIComponent(hhmm) + '&force_reopt=' + (forceReopt ? 'true' : 'false'), { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (state.sessionId !== tickSid) return res;
        if (res && res.plan) _applySimPlanPreservingClock(res.plan);
        if (L.mapModal && L.mapModal.classList.contains('open') && state.selectedVehicleId) {
          return L.openMapPopup(state.selectedVehicleId, true).then(function () { return res; });
        }
        return res;
      })
      .finally(function () { _simNetworkBusy = false; });
  }

  document.getElementById('btn-sim-toggle').addEventListener('click', function () {
    if (!state.sessionId || !state.plan) return;
    if (_simTimer) {
      clearInterval(_simTimer); _simTimer = null;
      L.setBtnLabel(this, '\u25B6 Sim');
      L.showToast('Simulation paused.');
    } else {
      L.setBtnLabel(this, '\u23F8 Pause');
      _simStepsSinceBackend = 0;
      _simNetworkBusy = false;
      var curT = H.hhmmToMinutes(document.getElementById('inp-current-time').value.trim() || state.plan.current_time || '07:00');
      SIM_WEATHER_WAVES.forEach(function (w) {
        if (curT > w.mins) _simFiredWaves[w.hhmm] = true;
        else delete _simFiredWaves[w.hhmm];
      });
      state.mapMode = 'all';
      var focusVid = state.selectedVehicleId || ((state.plan.routes && state.plan.routes[0]) ? state.plan.routes[0].vehicle_id : null);
      if (focusVid) L.openMapPopup(focusVid, false);
      L.showToast('Live simulation started across the fleet (weather waves at 08:00, 08:30, 09:15, 10:00).');
      stepRollingTick(false);
      _simTimer = setInterval(function () { stepRollingTick(false); }, 400);
    }
  });

  // ── Info Popovers ───────────────────────────────────────────────────────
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
      L.closeAllMenus(root);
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

  // Instance 1: Vehicle Filter Command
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
          L.loadFleetCatalog('');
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
            L.loadFleetCatalog(t.type_id);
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
                L.renderTruckStage();
                L.renderVehicleStrip();
                L.renderDockBody();
              }
            };
          })
        });
      }
      return groups;
    }
  });

  // Instance 2: Topbar Center Global Command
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
            { label: 'Full Re-plan (Pre-shift)', keywords: 'unlock preshift reoptimize', icon: CMD_ICONS.refresh, disabled: !hasSess, onSelect: clickId('btn-reoptimize-preshift') },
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
            { label: 'Export Updated Orders (.xlsx)', keywords: 'download current edited orders', icon: CMD_ICONS.exp, disabled: !hasSess, onSelect: clickId('btn-export-updated-orders') },
            { label: 'Export Vehicle Types Template', keywords: 'download xlsx template fleet', icon: CMD_ICONS.exp, onSelect: function () { window.location.href = L.API_BASE + '/vrp/templates/vehicle-types.xlsx'; } },
            { label: 'Export Orders Sample Template', keywords: 'download xlsx template orders', icon: CMD_ICONS.exp, onSelect: function () { window.location.href = L.API_BASE + '/vrp/templates/orders.xlsx'; } },
            { label: 'Export Next-Day Backlog', keywords: 'download backlog tomorrow', icon: CMD_ICONS.exp, disabled: !hasSess, onSelect: clickId('btn-export-backlog') }
          ]
        },
        {
          heading: 'Views & Inspector',
          items: [
            { label: 'Gantt Timeline', keywords: 'tab schedule chart', icon: CMD_ICONS.layers, onSelect: function () { L.switchDockTab('gantt'); } },
            { label: 'Fleet Routes', keywords: 'tab summary table', icon: CMD_ICONS.layers, onSelect: function () { L.switchDockTab('routes'); } },
            { label: 'Deferred Queue', keywords: 'tab waiting orders', icon: CMD_ICONS.layers, onSelect: function () { L.switchDockTab('deferred'); } },
            { label: 'Next-Day Backlog', keywords: 'tab carryover tomorrow', icon: CMD_ICONS.layers, onSelect: function () { L.switchDockTab('backlog'); } },
            { label: 'Rejected Orders', keywords: 'tab unassigned failed', icon: CMD_ICONS.layers, onSelect: function () { L.switchDockTab('rejected'); } },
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
              L.renderTruckStage();
              L.renderVehicleStrip();
              L.renderDockBody();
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
                    L.renderTruckStage();
                    L.renderVehicleStrip();
                    L.setRouteSidebarOpen(true);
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

  L.checkHealth();
  setInterval(L.checkHealth, 30000);
})();
