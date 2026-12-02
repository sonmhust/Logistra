/* Logistra Truck Stage, Load Planning Drawer, Vehicle Strip & Bottom Dock (Gantt + Tables) */
(function () {
  'use strict';

  var L = window.Logistra;
  var H = L.H;
  var state = L.state;

  L.setRouteSidebarOpen = function (open) {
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
      L.setBtnLabel(btn, open ? 'Hide Route' : 'Show Route');
      btn.classList.toggle('open', !!open);
    }
  };
  document.getElementById('btn-toggle-route-sidebar').addEventListener('click', function () {
    var sb = document.getElementById('load-planning-sidebar');
    L.setRouteSidebarOpen(!(sb && sb.classList.contains('open')));
  });
  document.getElementById('btn-close-route-sidebar').addEventListener('click', function () {
    L.setRouteSidebarOpen(false);
  });
  var routeBackdrop = document.getElementById('route-overlay-backdrop');
  if (routeBackdrop) {
    routeBackdrop.addEventListener('click', function () { L.setRouteSidebarOpen(false); });
  }
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') {
      var sb = document.getElementById('load-planning-sidebar');
      if (sb && sb.classList.contains('open')) L.setRouteSidebarOpen(false);
    }
  });

  L.stopTypeCellHtml = function (isPick, seq, isFrozen) {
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
  };

  L.renderTruckStage = function () {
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
          L.renderTruckStage();
          L.renderDockBody();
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
      var typeCell = L.stopTypeCellHtml(st.action === 'PICKUP', seq, st.frozen);
      var selCls = state.selectedOrderId === st.order_id ? ' selected' : '';
      var staged = L.getPendingChangeForOrder ? L.getPendingChangeForOrder(st.order_id) : null;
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
        L.renderTruckStage();
      });
    });
    lpList.querySelectorAll('.btn-lp-edit').forEach(function (btn) {
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        if (L.openEditOrderModal) L.openEditOrderModal(btn.getAttribute('data-oid'));
      });
    });
    lpList.querySelectorAll('.btn-lp-del').forEach(function (btn) {
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        var oid = btn.getAttribute('data-oid');
        var cur = L.getPendingChangeForOrder ? L.getPendingChangeForOrder(oid) : null;
        if (cur && cur.type === 'delete') {
          if (L.removePendingChange) L.removePendingChange(oid);
        } else if (L.stagePendingChange) {
          L.stagePendingChange({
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
  };

  L.renderVehicleStrip = function () {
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
        L.renderTruckStage();
        L.renderVehicleStrip();
        L.renderDockBody();
      });
    });
    strip.querySelectorAll('.btn-show-route').forEach(function (btn) {
      btn.addEventListener('click', function (e) {
        e.stopPropagation();
        state.selectedVehicleId = btn.getAttribute('data-vid');
        state.selectedOrderId = null;
        L.renderTruckStage();
        L.renderVehicleStrip();
        L.renderDockBody();
        L.setRouteSidebarOpen(true);
      });
    });
  };

  document.querySelectorAll('.gantt-card .nav-tab').forEach(function (tab) {
    tab.addEventListener('click', function () {
      document.querySelectorAll('.gantt-card .nav-tab').forEach(function (t) { t.classList.remove('active'); });
      tab.classList.add('active');
      state.activeDockTab = tab.getAttribute('data-dock');
      document.getElementById('gantt-zoom-wrap').style.display = state.activeDockTab === 'gantt' ? 'inline-flex' : 'none';
      L.renderDockBody();
    });
  });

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
    if (state.activeDockTab === 'gantt') L.renderDockBody();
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
    L.renderDockBody();
  });

  L.renderDockBody = function () {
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
          L.renderDockBody();
        });
      });
      body.querySelectorAll('.gantt-veh-open').forEach(function (el) {
        el.addEventListener('click', function () {
          if (L.openMapPopup) L.openMapPopup(el.getAttribute('data-vid'));
        });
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
            L.renderTruckStage();
            L.renderVehicleStrip();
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
        tr.addEventListener('click', function () {
          if (L.openMapPopup) L.openMapPopup(tr.getAttribute('data-vid'));
        });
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
          return '<tr><td class="tabular"><b>' + H.escapeHtml(d.order_id) + '</b></td><td>' + ttlBadge + '</td><td><span class="badge badge-warn">' + H.escapeHtml(L.formatReasonBadge(d.reason_code)) + '</span></td>' +
            '<td>' + H.escapeHtml(L.formatReasonDetail(d.reason_code, d.detail)) + '</td><td class="tabular">' + (d.retry_count || 0) + '</td><td class="tabular">' + H.escapeHtml(d.next_retry_at || '--') + '</td></tr>';
        }).join('') + '</tbody></table>';
    } else if (state.activeDockTab === 'backlog') {
      var bl = (state.plan.next_day_backlog || []).filter(function (b) { return !q || (b.order_id || '').toLowerCase().indexOf(q) !== -1; });
      if (!bl.length) { body.innerHTML = '<div style="padding:20px;text-align:center;color:var(--text-3);">No next-day backlog orders.</div>'; return; }
      body.innerHTML = '<table class="ct-table"><thead><tr><th>Order ID</th><th>TTL / Carry</th><th>Reason</th><th>Pickup &rarr; Delivery</th><th>Weight</th></tr></thead><tbody>' +
        bl.map(function (b) {
          var ttl = b.ttl_remaining !== undefined ? b.ttl_remaining : 5;
          var carry = b.carryover_days || 1;
          var ord = b.order || b;
          return '<tr><td class="tabular"><b>' + H.escapeHtml(b.order_id) + '</b></td><td class="tabular"><span class="badge ' + (ttl <= 1 ? 'badge-err' : 'badge-warn') + '">TTL ' + ttl + ' · +' + carry + 'd</span></td><td><span class="badge badge-warn">' + H.escapeHtml(L.formatReasonBadge(b.reason_code)) + '</span></td>' +
            '<td class="tabular">' + H.escapeHtml(ord.pickup_location_id || b.pickup_id || '') + ' &rarr; ' + H.escapeHtml(ord.delivery_location_id || b.delivery_id || '') + '</td><td class="tabular">' + (ord.weight_kg || 0) + ' kg</td></tr>';
        }).join('') + '</tbody></table>';
    } else {
      var rej = (state.plan.unassigned || []).filter(function (r) { return !q || r.order_id.toLowerCase().indexOf(q) !== -1; });
      if (!rej.length) { body.innerHTML = '<div style="padding:20px;text-align:center;color:var(--text-3);">No rejected orders.</div>'; return; }
      body.innerHTML = '<table class="ct-table"><thead><tr><th>Order ID</th><th>Reason</th><th>Details</th></tr></thead><tbody>' +
        rej.map(function (r) {
          return '<tr><td class="tabular"><b>' + H.escapeHtml(r.order_id) + '</b></td><td><span class="badge badge-err">' + H.escapeHtml(L.formatReasonBadge(r.reason_code)) + '</span></td>' +
            '<td>' + H.escapeHtml(L.formatReasonDetail(r.reason_code, r.detail)) + '</td></tr>';
        }).join('') + '</tbody></table>';
    }
  };
})();
