/* Pure, zero-dependency UMD helpers for MyPDPTW (Browser + Node.js unit tests) */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.PDPTWHelpers = factory();
  }
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var REASON_DESC = {
    'CAPACITY_EXCEEDED': 'Exceeds weight, volume, or pallet capacity on all compatible trucks.',
    'TIME_WINDOW_INFEASIBLE': 'Cannot reach pickup or delivery within the requested time window.',
    'INFEASIBLE_TIME_WINDOW': 'Pickup and delivery time windows overlap or conflict.',
    'NO_COMPATIBLE_VEHICLE': 'No available truck matches the required equipment features.',
    'UNREACHABLE_PAIR': 'No drivable road connection found between pickup and delivery.',
    'UNPROFITABLE_VS_PENALTY': 'Dispatch cost exceeds the service threshold for this time slot.',
    'STANDARD_DEFERRED_TO_NEXT_DAY': 'Placed in queue while prioritizing active routes.',
    'MARGINAL_COST_EXCEEDS_EXPRESS_FEE': 'Additional route cost exceeds the express dispatch limit.',
    'GEOCODING_REJECTED': 'Pickup or delivery address could not be matched on the map.',
    'ADDRESS_VERIFY_FAILED': 'Address needs verification before dispatch.',
    'DUPLICATE_ORDER_ID': 'An order with this ID already exists in the current dispatch plan.'
  };

  function explainReasonCode(code, fallbackDetail) {
    if (!code) return fallbackDetail || '';
    return REASON_DESC[code] || fallbackDetail || code;
  }

  function formatFeatureLabel(feat) {
    if (!feat || typeof feat !== 'string') return '';
    return feat.trim().replace(/[_-]+/g, ' ').replace(/\s+/g, ' ')
      .replace(/\b\w/g, function (c) { return c.toUpperCase(); });
  }

  function decodePolyline5(str) {
    if (!str || typeof str !== 'string') return [];
    var index = 0, lat = 0, lng = 0, coordinates = [];
    while (index < str.length) {
      var b, shift = 0, result = 0;
      do {
        if (index >= str.length) return coordinates;
        b = str.charCodeAt(index++) - 63;
        result |= (b & 0x1f) << shift;
        shift += 5;
      } while (b >= 0x20);
      lat += ((result & 1) ? ~(result >> 1) : (result >> 1));
      shift = 0; result = 0;
      do {
        if (index >= str.length) return coordinates;
        b = str.charCodeAt(index++) - 63;
        result |= (b & 0x1f) << shift;
        shift += 5;
      } while (b >= 0x20);
      lng += ((result & 1) ? ~(result >> 1) : (result >> 1));
      coordinates.push([lat / 1e5, lng / 1e5]);
    }
    return coordinates;
  }

  function formatTime(sec) {
    var n = Number(sec);
    if (!isFinite(n) || n < 0) n = 0;
    n = Math.round(n);
    var h = Math.floor(n / 3600);
    var m = Math.floor((n % 3600) / 60);
    var s = n % 60;
    if (h > 0) return h + 'h ' + m + 'm';
    if (m > 0) return m + 'm ' + s + 's';
    return s + 's';
  }

  function escapeHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function hhmmToMinutes(str) {
    if (!str || typeof str !== 'string') return null;
    var m = str.trim().match(/^(\d{1,2}):(\d{2})(?::(\d{2}))?$/);
    if (!m) return null;
    var hh = parseInt(m[1], 10);
    var mm = parseInt(m[2], 10);
    var ss = m[3] ? parseInt(m[3], 10) : 0;
    if (hh < 0 || hh > 48 || mm < 0 || mm > 59 || ss < 0 || ss > 59) return null;
    return hh * 60 + mm + ss / 60;
  }

  function timeToGanttPct(hhmm, startHour, endHour) {
    var mins = hhmmToMinutes(hhmm);
    if (mins === null) return 0;
    var lo = (startHour != null ? startHour : 6) * 60;
    var hi = (endHour != null ? endHour : 22) * 60;
    if (hi <= lo) return 0;
    var pct = ((mins - lo) / (hi - lo)) * 100;
    return Math.max(0, Math.min(100, pct));
  }

  function buildOffOverrides(catalogTypes, selectedCounts) {
    if (!Array.isArray(catalogTypes)) return [];
    var counts = selectedCounts || {};
    var ovr = [];
    catalogTypes.forEach(function (t) {
      if (!t || !t.type_id) return;
      var rawOwned = (t.total_owned_count !== undefined && t.total_owned_count !== null) ? t.total_owned_count : t.total_owned;
      var owned = (rawOwned !== undefined && rawOwned !== null) ? Number(rawOwned) : 1;
      if (!isFinite(owned) || owned < 0) owned = 0;
      var active = counts[t.type_id] !== undefined ? Number(counts[t.type_id]) : owned;
      if (!isFinite(active) || active < 0) active = 0;
      active = Math.max(0, Math.min(200, Math.round(active)));
      if (active < owned) {
        ovr.push({ type_id: t.type_id, off_count: Math.round(owned - active), active_count: active });
      } else if (active > owned) {
        ovr.push({ type_id: t.type_id, off_count: 0, active_count: active });
      }
    });
    return ovr;
  }

  function countRouteOrders(route) {
    if (!route || !Array.isArray(route.stops)) return 0;
    return route.stops.filter(function (s) { return s && s.action === 'PICKUP'; }).length;
  }

  function computeVehiclePeakKg(route) {
    if (!route || !Array.isArray(route.stops) || !route.stops.length) return 0;
    var peak = 0;
    route.stops.forEach(function (s) {
      var w = s && s.load_after ? Number(s.load_after.weight_kg || 0) : 0;
      if (isFinite(w) && w > peak) peak = w;
    });
    return Math.round(peak * 10) / 10;
  }

  function buildCargoSlots(route) {
    if (!route || !Array.isArray(route.stops) || !route.stops.length) return [];
    var slots = [];
    var stops = route.stops;
    for (var i = 0; i < stops.length; i++) {
      var st = stops[i];
      if (!st || st.action !== 'PICKUP') continue;
      var del = null;
      for (var j = i + 1; j < stops.length; j++) {
        if (stops[j] && stops[j].order_id === st.order_id && stops[j].action === 'DELIVERY') {
          del = stops[j];
          break;
        }
      }
      var prevKg = (i > 0 && stops[i - 1] && stops[i - 1].load_after) ? Number(stops[i - 1].load_after.weight_kg || 0) : 0;
      var currKg = st.load_after ? Number(st.load_after.weight_kg || 0) : 0;
      var estKg = Math.max(0, Math.round((currKg - prevKg) * 10) / 10);
      slots.push({
        order_id: st.order_id,
        pickup_label: st.location_name || st.location_id || '--',
        delivery_label: del ? (del.location_name || del.location_id || '--') : '--',
        arrival: st.arrival || '--',
        delivery_arrival: del ? (del.arrival || '--') : '--',
        est_weight_kg: estKg,
        frozen: !!(st.frozen || (del && del.frozen)),
        late: Number(st.late_min || 0) > 0 || (del && Number(del.late_min || 0) > 0)
      });
    }
    return slots;
  }

  function buildGanttBars(route, startHour, endHour) {
    if (!route || !Array.isArray(route.stops) || !route.stops.length) return [];
    var lo = startHour != null ? startHour : 6;
    var hi = endHour != null ? endHour : 22;
    var bars = [];
    var stops = route.stops;
    for (var i = 0; i < stops.length; i++) {
      var st = stops[i];
      if (!st || st.action !== 'PICKUP') continue;
      var del = null;
      for (var j = i + 1; j < stops.length; j++) {
        if (stops[j] && stops[j].order_id === st.order_id && stops[j].action === 'DELIVERY') {
          del = stops[j];
          break;
        }
      }
      var leftPct = timeToGanttPct(st.arrival, lo, hi);
      var rightPct = timeToGanttPct(del ? del.departure : st.departure, lo, hi);
      var widthPct = Math.max(2.2, rightPct - leftPct);
      bars.push({
        order_id: st.order_id,
        left_pct: Math.round(leftPct * 100) / 100,
        width_pct: Math.round(Math.min(100 - leftPct, widthPct) * 100) / 100,
        frozen: !!st.frozen,
        late: Number(st.late_min || 0) > 0 || (del && Number(del.late_min || 0) > 0),
        start_str: (st.arrival || '').slice(0, 5),
        end_str: ((del ? del.departure : st.departure) || '').slice(0, 5),
        label: st.order_id + ' (' + (st.arrival || '').slice(0, 5) + '–' + ((del ? del.departure : st.departure) || '').slice(0, 5) + ')'
      });
    }
    return bars;
  }

  function packGanttLanes(bars) {
    if (!Array.isArray(bars) || !bars.length) {
      return { bars: [], lane_count: 1 };
    }
    var sorted = bars.slice().sort(function (a, b) {
      return (a.left_pct - b.left_pct) || (b.width_pct - a.width_pct);
    });
    var laneEnds = [];
    var packed = sorted.map(function (b, idx) {
      var placed = -1;
      for (var l = 0; l < laneEnds.length; l++) {
        if (laneEnds[l] <= b.left_pct + 0.1) {
          placed = l;
          break;
        }
      }
      if (placed === -1) {
        placed = laneEnds.length;
        laneEnds.push(0);
      }
      laneEnds[placed] = b.left_pct + b.width_pct;
      return Object.assign({}, b, {
        lane_idx: placed,
        color_idx: idx % 3
      });
    });
    return { bars: packed, lane_count: Math.max(1, laneEnds.length) };
  }

  function findParallelOrders(packedBars, targetOrderId) {
    if (!Array.isArray(packedBars) || !targetOrderId) return [];
    var target = packedBars.find(function (b) { return b.order_id === targetOrderId; });
    if (!target) return [];
    var t0 = target.left_pct, t1 = target.left_pct + target.width_pct;
    return packedBars.filter(function (b) {
      if (b.order_id === targetOrderId) return false;
      var b0 = b.left_pct, b1 = b.left_pct + b.width_pct;
      return b0 < t1 - 0.05 && b1 > t0 + 0.05;
    }).map(function (b) { return b.label; });
  }

  function filterRouteForDock(rt, query, startHour, endHour) {
    if (!rt) return { match: false, vehicleMatch: false, bars: [] };
    var q = String(query || '').trim().toLowerCase();
    var allBars = buildGanttBars(rt, startHour, endHour);
    if (!q) return { match: true, vehicleMatch: true, bars: allBars };

    var vehHay = ((rt.vehicle_id || '') + ' ' + (rt.license_plate || '') + ' ' + (rt.depot_id || '')).toLowerCase();
    if (vehHay.indexOf(q) !== -1) {
      return { match: true, vehicleMatch: true, bars: allBars };
    }

    var matchingOrderIds = {};
    (rt.stops || []).forEach(function (st) {
      var oid = String(st.order_id || '');
      var loc = String(st.location_name || st.location_id || '');
      if (oid.toLowerCase().indexOf(q) !== -1 || loc.toLowerCase().indexOf(q) !== -1) {
        matchingOrderIds[oid] = true;
      }
    });
    var filteredBars = allBars.filter(function (b) {
      return !!matchingOrderIds[b.order_id] || String(b.order_id || '').toLowerCase().indexOf(q) !== -1;
    });
    var hasStopMatch = Object.keys(matchingOrderIds).length > 0;
    if (!hasStopMatch && !filteredBars.length) {
      return { match: false, vehicleMatch: false, bars: [] };
    }
    return { match: true, vehicleMatch: false, bars: filteredBars.length ? filteredBars : allBars };
  }

  return {
    REASON_DESC: REASON_DESC,
    explainReasonCode: explainReasonCode,
    formatFeatureLabel: formatFeatureLabel,
    decodePolyline5: decodePolyline5,
    formatTime: formatTime,
    escapeHtml: escapeHtml,
    hhmmToMinutes: hhmmToMinutes,
    timeToGanttPct: timeToGanttPct,
    buildOffOverrides: buildOffOverrides,
    countRouteOrders: countRouteOrders,
    computeVehiclePeakKg: computeVehiclePeakKg,
    buildCargoSlots: buildCargoSlots,
    buildGanttBars: buildGanttBars,
    filterRouteForDock: filterRouteForDock,
    packGanttLanes: packGanttLanes,
    findParallelOrders: findParallelOrders
  };
}));
