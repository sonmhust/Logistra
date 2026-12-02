/* Logistra Leaflet Map, OSM Tile Preloader, Obsidian Routes, Vehicle Markers & SSE */
(function () {
  'use strict';

  var L = window.Logistra;
  var H = L.H;
  var state = L.state;
  var ROUTE_PALETTE = L.ROUTE_PALETTE;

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

  var mapModal = document.getElementById('modal-fleet-map');
  L.mapModal = mapModal;

  function createOsmLightLayer() {
    var tl = window.L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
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
      var es = new EventSource(L.API_BASE + '/vrp/plan/' + encodeURIComponent(sessionId) + '/vehicles/' + encodeURIComponent(vehicleId) + '/events');
      es.addEventListener('route_updated', function (ev) {
        if (!mapModal.classList.contains('open')) return;
        try {
          var d = JSON.parse(ev.data || '{}');
          var cur = state.geoCache[d.vehicle_id];
          var isNewer = !cur || (d.route_epoch > (cur.route_epoch || 0)) || (d.route_epoch === cur.route_epoch && d.route_seq > (cur.route_seq || 0));
          if (isNewer && d.vehicle_id === state.selectedVehicleId) {
            delete state.geoCache[d.vehicle_id];
            L.openMapPopup(d.vehicle_id, true);
          }
        } catch (e) {}
      });
      _vehicleSseSource = es;
    } catch (e) {}
  }

  function ensureFleetMap() {
    if (!fleetMap) {
      fleetMap = window.L.map('fleet-map', {
        center: [47.6062, -122.3321],
        zoom: 11,
        preferCanvas: true,
        fadeAnimation: false,
        zoomSnap: 1,
        zoomDelta: 1
      });
      createOsmLightLayer().addTo(fleetMap);
      fleetStaticGroup = window.L.layerGroup().addTo(fleetMap);
      fleetRouteDynamicGroup = window.L.layerGroup().addTo(fleetMap);
      fleetStopMarkersGroup = window.L.layerGroup().addTo(fleetMap);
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

  L.preloadAllFleetGeometries = function (planData) {
    if (!state.sessionId || !planData || !(planData.routes || []).length) return;
    var uncached = (planData.routes || [])
      .map(function (r) { return r.vehicle_id; })
      .filter(function (vid) { return !state.geoCache[vid]; });
    if (!uncached.length) {
      _preloadPlanMapTiles(planData);
      return;
    }
    fetch(L.API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/geometry-batch', {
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
  };

  document.getElementById('btn-open-map-popup').addEventListener('click', function () {
    if (state.selectedVehicleId) L.openMapPopup(state.selectedVehicleId);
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
    if (state.selectedVehicleId) L.openMapPopup(state.selectedVehicleId);
  });
  document.getElementById('btn-map-fit').addEventListener('click', function () { L.drawMapPopupRoutes(); });

  function _clearOtherTruckMarkers() {
    Object.keys(fleetOtherTruckMarkers).forEach(function (k) {
      if (fleetMap && fleetOtherTruckMarkers[k]) fleetMap.removeLayer(fleetOtherTruckMarkers[k]);
    });
    fleetOtherTruckMarkers = {};
  }

  L.openMapPopup = function (vehicleId, skipFit) {
    if (!state.sessionId || !state.plan) return;
    if (fleetFocusPulseMarker && fleetMap && state.selectedVehicleId !== vehicleId) {
      fleetMap.removeLayer(fleetFocusPulseMarker);
      fleetFocusPulseMarker = null;
    }
    state.selectedVehicleId = vehicleId;
    if (L.renderTruckStage) L.renderTruckStage();
    if (L.renderVehicleStrip) L.renderVehicleStrip();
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
      fetchGeoPromise = fetch(L.API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/vehicles/' + encodeURIComponent(uncachedVids[0]) + '/geometry' + vq)
        .then(function (resp) { return resp.json(); })
        .then(function (geo) { if (geo && geo.ok) state.geoCache[uncachedVids[0]] = geo; })
        .catch(function () { return null; });
    } else {
      fetchGeoPromise = fetch(L.API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/geometry-batch', {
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
      L.drawMapPopupRoutes(skipFit);
      renderPopupTimeline(rt);
    });
  };

  function _getDecodedPts(leg) {
    if (!leg._pts) leg._pts = H.decodePolyline5(leg.polyline);
    return leg._pts;
  }

  function _computeHeadingDeg(p1, p2) {
    if (!p1 || !p2) return 180;
    var dLat = p2[0] - p1[0];
    var dLon = (p2[1] - p1[1]) * Math.cos((p1[0] + p2[0]) * Math.PI / 360);
    if (Math.abs(dLat) < 1e-7 && Math.abs(dLon) < 1e-7) return 180;
    var rad = Math.atan2(dLon, dLat);
    return ((rad * 180 / Math.PI) + 360) % 360;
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
    var svgBody = isVan
      ? '<rect x="-5.5" y="-12" width="11" height="24" rx="4" fill="' + color + '" stroke="#FFFFFF" stroke-width="1.5"/>' +
        '<path d="M -3.5,-6.5 Q 0,-8.5 3.5,-6.5" fill="none" stroke="#FFFFFF" stroke-opacity="0.82" stroke-width="1.4" stroke-linecap="round"/>'
      : '<rect x="-6" y="-2" width="12" height="15" rx="2" fill="' + color + '" stroke="#FFFFFF" stroke-width="1.5"/>' +
        '<path d="M -5,-4.5 L 5,-4.5 L 4.4,-11.5 Q 4,-13.5 0,-13.5 Q -4,-13.5 -4.4,-11.5 Z" fill="' + color + '" stroke="#FFFFFF" stroke-width="1.5" stroke-linejoin="round"/>' +
        '<path d="M -3,-8.5 Q 0,-10.2 3,-8.5" fill="none" stroke="#FFFFFF" stroke-opacity="0.85" stroke-width="1.2" stroke-linecap="round"/>';
    return window.L.divIcon({
      className: '',
      html: '<div class="bg-veh-marker">' +
        '<svg width="18" height="32" viewBox="-9 -16 18 32" style="transform:rotate(' + rot.toFixed(1) + 'deg);transition:transform 0.25s ease;">' +
        svgBody +
        '</svg></div>',
      iconSize: [18, 32], iconAnchor: [9, 16]
    });
  }

  function _makeTopDownTruckIcon(headingDeg) {
    var rot = ((typeof headingDeg === 'number' ? headingDeg : 180) - 180);
    return window.L.divIcon({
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
    window.L.polyline(pts, { color: '#0F172A', weight: 10, opacity: 0.10, lineCap: 'round', lineJoin: 'round', interactive: false }).addTo(fleetRouteDynamicGroup);
    window.L.polyline(pts, { color: '#111827', weight: 3.5, opacity: 0.95, lineCap: 'round', lineJoin: 'round' }).addTo(fleetRouteDynamicGroup);
    window.L.polyline(pts, { color: '#FFFFFF', weight: 1.8, opacity: 0.55, dashArray: '4, 16', lineCap: 'round', className: 'polyline-flow', interactive: false }).addTo(fleetRouteDynamicGroup);
  }

  function _drawObsidianTraveled(pts) {
    if (!pts || pts.length < 2) return;
    window.L.polyline(pts, { color: '#94A3B8', weight: 2.5, opacity: 0.65, dashArray: '5, 6', lineCap: 'round', lineJoin: 'round' }).addTo(fleetRouteDynamicGroup);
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
    return window.L.divIcon({
      className: '',
      html: '<div style="width:' + size + 'px;height:' + size + 'px;border-radius:' + radius + ';background:' + bg + ';color:' + fg + ';border:' + bd + ';opacity:' + opacity + ';font-weight:800;font-size:10.5px;display:flex;align-items:center;justify-content:center;box-shadow:0 3px 10px rgba(15,23,42,0.18);">' + (isDepot ? 'D' : wp.seq) + '</div>',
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

  L.drawMapPopupRoutes = function (skipFit) {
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
      var color = isSel ? '#111827' : ROUTE_PALETTE[idx % ROUTE_PALETTE.length];
      var wps = geo.waypoints || [];
      var legs = geo.legs || [];

      if (!isSel) {
        if (rebuildStatic) {
          var bgSegs = [];
          legs.forEach(function (leg) {
            var pts = _getDecodedPts(leg);
            if (pts.length >= 2) bgSegs.push(pts);
          });
          if (bgSegs.length) {
            var bgPoly = window.L.polyline(bgSegs, { color: color, weight: 2.2, opacity: 0.35, interactive: false }).addTo(fleetStaticGroup);
            fleetOtherRoutePolylines[rt.vehicle_id] = bgPoly;
          }
        }
        var pose = _interpolateVehiclePose(wps, legs, curMin);
        if (pose) {
          activeOtherIds[rt.vehicle_id] = true;
          var othIc = _makeSecondaryVehicleIcon(rt, color, pose.headingDeg);
          var tipHtml = '<span class="tabular">' + H.escapeHtml(rt.vehicle_id) + ' &bull; ' + H.countRouteOrders(rt) + ' orders &bull; ' + Math.round(rt.peak_load_pct || 0) + '%</span>';
          var m = fleetOtherTruckMarkers[rt.vehicle_id];
          if (m) {
            m.setLatLng(pose.latLon);
            m.setIcon(othIc);
            if (m.getTooltip()) m.setTooltipContent(tipHtml);
          } else {
            m = window.L.marker(pose.latLon, { icon: othIc, zIndexOffset: 500 }).addTo(fleetMap);
            m._vid = rt.vehicle_id;
            m.bindTooltip(tipHtml, { className: 'bg-veh-tooltip', direction: 'top', offset: [0, -14], opacity: 1 });
            m.on('mouseover', function () {
              var poly = fleetOtherRoutePolylines[this._vid];
              if (poly) poly.setStyle({ opacity: 0.85, weight: 3.4 });
            });
            m.on('mouseout', function () {
              var poly = fleetOtherRoutePolylines[this._vid];
              if (poly) poly.setStyle({ opacity: 0.35, weight: 2.2 });
            });
            m.on('click', function () { L.openMapPopup(this._vid, true); });
            fleetOtherTruckMarkers[rt.vehicle_id] = m;
          }
        }
        return;
      }

      if (!skipFit) {
        wps.forEach(function (wp) { boundsPts.push([wp.lat, wp.lon]); });
      }

      var traveledSegs = [];
      var upcomingSegs = [];
      legs.forEach(function (leg, li) {
        var pts = _getDecodedPts(leg);
        if (pts.length < 2) return;
        var wStart = wps[li] || {};
        var wEnd = wps[li + 1] || {};
        var depMin = wStart.departure ? H.hhmmToMinutes(wStart.departure) : (wStart.arrival ? H.hhmmToMinutes(wStart.arrival) : -1);
        var arrMin = wEnd.arrival ? H.hhmmToMinutes(wEnd.arrival) : (wEnd.departure ? H.hhmmToMinutes(wEnd.departure) : -1);

        if (arrMin > 0 && curMin >= arrMin) {
          traveledSegs.push(pts);
        } else if (depMin >= 0 && arrMin > depMin && curMin > depMin && curMin < arrMin) {
          var frac = Math.max(0, Math.min(1, (curMin - depMin) / (arrMin - depMin)));
          var splitIdx = Math.max(1, Math.min(pts.length - 1, Math.floor(frac * (pts.length - 1))));
          traveledSegs.push(pts.slice(0, splitIdx + 1));
          upcomingSegs.push(pts.slice(splitIdx));
        } else {
          upcomingSegs.push(pts);
        }
      });

      traveledSegs.forEach(function (pts) { _drawObsidianTraveled(pts); });
      upcomingSegs.forEach(function (pts) { _drawObsidianUpcoming(pts); });

      wps.forEach(function (wp, wi) {
        var isDepot = wp.action === 'DEPOT_START' || wp.action === 'DEPOT_END';
        var arrM = wp.arrival ? H.hhmmToMinutes(wp.arrival) : -1;
        var depM = wp.departure ? H.hhmmToMinutes(wp.departure) : arrM;
        var isDone = !isDepot && depM > 0 && curMin >= depM;
        var isServing = !isDepot && arrM > 0 && curMin >= arrM && curMin < depM;
        var mKey = rt.vehicle_id + ':' + wi + ':' + wp.action;
        var stateKey = (isDepot ? 'D' : (isDone ? '1' : '0'));
        var popHtml = _makeStopPopupHtml(wp, isDone, isServing);
        var existing = fleetStopMarkersByKey[mKey];
        if (existing) {
          if (existing._stateKey !== stateKey) {
            existing.setIcon(_makeStopIcon(wp, isDepot, isDone));
            existing._stateKey = stateKey;
          }
          if (existing.getPopup()) existing.getPopup().setContent(popHtml);
        } else {
          var marker = window.L.marker([wp.lat, wp.lon], {
            icon: _makeStopIcon(wp, isDepot, isDone),
            zIndexOffset: isDepot ? 600 : (isDone ? 250 : 400)
          }).addTo(fleetStopMarkersGroup).bindPopup(popHtml);
          marker._stateKey = stateKey;
          fleetStopMarkersByKey[mKey] = marker;
        }
      });

      var liveLatLon = null;
      var liveHeadingDeg = 180;
      var liveStatus = 'At Depot';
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
          liveLatLon = pts[splitIdx];
          var pPrev = pts[Math.max(0, splitIdx - 1)];
          var pNext = pts[Math.min(pts.length - 1, splitIdx + 1)];
          liveHeadingDeg = _computeHeadingDeg(pPrev, pNext);
          liveStatus = 'En route to #' + (wEnd.seq || (li + 1)) + ' (' + (wEnd.label || '') + ')';
          break;
        }
      }
      if (!liveLatLon && wps.length) {
        for (var wi = 0; wi < wps.length; wi++) {
          var wp = wps[wi];
          var arrM = wp.arrival ? H.hhmmToMinutes(wp.arrival) : -1;
          var depM = wp.departure ? H.hhmmToMinutes(wp.departure) : arrM;
          if (arrM > 0 && curMin >= arrM && curMin < depM) {
            liveLatLon = [wp.lat, wp.lon];
            if (wi + 1 < wps.length) liveHeadingDeg = _computeHeadingDeg([wp.lat, wp.lon], [wps[wi + 1].lat, wps[wi + 1].lon]);
            liveStatus = (wp.action === 'PICKUP' ? 'Loading' : 'Unloading') + ' at #' + wp.seq + ' (' + Math.max(1, Math.round(depM - curMin)) + 'm left)';
            break;
          }
        }
      }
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
          fleetTruckMarker = window.L.marker(liveLatLon, { icon: truckIc, zIndexOffset: 900 }).addTo(fleetMap)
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
      fleetMap.fitBounds(window.L.latLngBounds(boundsPts), { padding: [36, 36], maxZoom: 14, animate: false });
    }
  };

  function renderPopupTimeline(rt) {
    var el = document.getElementById('popup-timeline');
    if (!rt || !(rt.stops || []).length) { el.innerHTML = '<div style="color:var(--text-3);">No stops.</div>'; return; }
    var geo = state.geoCache[rt.vehicle_id] || {};
    var wps = geo.waypoints || [];
    var head = '<div class="popup-col-head"><span>Type</span><span>Order &amp; Location</span><span style="text-align:right;">ETA</span></div>';
    el.innerHTML = head + rt.stops.map(function (st, i) {
      var seq = i + 1;
      var typeCell = L.stopTypeCellHtml(st.action === 'PICKUP', seq, st.frozen);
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
          fleetFocusPulseMarker = window.L.marker([lat, lon], {
            icon: window.L.divIcon({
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
})();
