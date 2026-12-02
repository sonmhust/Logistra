/* Logistra Urgent Order Modal, Edit Order Modal, End of Day Modal & Location Suggest */
(function () {
  'use strict';

  var L = window.Logistra;
  var H = L.H;
  var state = L.state;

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
    if (!inp || !list) return;
    var tmr = null;
    function fetchAndShow(q) {
      var url = L.API_BASE + '/vrp/locations/suggest?q=' + encodeURIComponent(q) + (state.sessionId ? '&session_id=' + encodeURIComponent(state.sessionId) : '');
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
      L.setUrgentFeedback('Enter a pickup or delivery address to verify.', 'warn');
      return;
    }
    L.setUrgentFeedback('Checking address details\u2026', 'neutral');
    Promise.all([
      p ? fetch(L.API_BASE + '/vrp/locations/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ raw_address: p }) }).then(function (r) { return r.json(); }) : Promise.resolve(null),
      d ? fetch(L.API_BASE + '/vrp/locations/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ raw_address: d }) }).then(function (r) { return r.json(); }) : Promise.resolve(null)
    ]).then(function (res) {
      var errs = [];
      if (res[0] && !res[0].verified) errs.push(L.formatVerifyError('Pickup location', res[0]));
      if (res[1] && !res[1].verified) errs.push(L.formatVerifyError('Delivery location', res[1]));
      if (errs.length) {
        L.setUrgentFeedback(errs.join(' · '), 'err');
      } else if (res[0] && res[1]) {
        L.setUrgentFeedback('Locations verified.', 'ok');
      } else if (res[0]) {
        L.setUrgentFeedback('Pickup location verified.', 'ok');
      } else if (res[1]) {
        L.setUrgentFeedback('Delivery location verified.', 'ok');
      }
    }).catch(function () {
      L.setUrgentFeedback('Unable to check addresses right now. Please try again.', 'err');
    });
  });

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
      L.setUrgentFeedback('Please enter both a pickup and delivery location.', 'warn');
      return null;
    }
    var rawId = document.getElementById('ao-id').value.trim();
    if (rawId && state.orderIdSet.has(rawId.toUpperCase())) {
      L.setUrgentFeedback('Order ID "' + rawId + '" already exists. Use a unique ID or leave blank to auto-generate.', 'err');
      L.showToast('Order ID "' + rawId + '" already exists.', true);
      var idEl = document.getElementById('ao-id');
      if (idEl) idEl.focus();
      return null;
    }
    return { pVal: pVal, dVal: dVal };
  }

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
      L.stagePendingChange({
        type: 'add',
        order_id: payload.order_id,
        payload: payload,
        summary: payload.weight_kg + ' kg · ' + valid.pVal.split(',')[0] + ' → ' + valid.dVal.split(',')[0]
      });
      modalUrgent.classList.remove('open');
      L.showToast('Queued ' + payload.order_id + ' in pending changes.');
    });
  }

  document.getElementById('btn-add-order').addEventListener('click', function () {
    if (!state.sessionId) return;
    var valid = _validateUrgentOrderInputs();
    if (!valid) return;
    var payload = _readUrgentOrderPayload();
    fetch(L.API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/orders/add', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
    }).then(function (r) { return r.json(); }).then(function (res) {
      var reasonDesc = res.reason_code ? L.formatReasonDetail(res.reason_code) : 'No compatible slot found.';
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
      L.setUrgentFeedback(info, tone);
      L.showToast(toastMsg, res.decision === 'REJECTED');
      if (res.decision === 'ACCEPTED' && assignedRt) {
        state.selectedVehicleId = assignedRt.vehicle_id;
        state.selectedOrderId = res.order_id;
      }
      if (res.plan) L.applyPlanUpdate(res.plan);
    }).catch(function () {
      L.setUrgentFeedback('Could not schedule order. Please check your details and try again.', 'err');
      L.showToast('Could not schedule order. Please try again.', true);
    });
  });

  // ── Edit Order Modal ────────────────────────────────────────────────────
  var modalEditOrder = document.getElementById('modal-edit-order');
  attachLocationSuggest('eo-pickup', 'eo-pickup-sug', function (s) { state.editPickupLoc = s; });
  attachLocationSuggest('eo-delivery', 'eo-delivery-sug', function (s) { state.editDeliveryLoc = s; });
  document.getElementById('btn-close-edit-modal').addEventListener('click', function () { modalEditOrder.classList.remove('open'); });
  document.getElementById('btn-cancel-edit').addEventListener('click', function () { modalEditOrder.classList.remove('open'); });

  L.openEditOrderModal = function (orderId) {
    if (!state.sessionId || !orderId) return;
    fetch(L.API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/orders/' + encodeURIComponent(orderId))
      .then(function (r) { return r.json(); })
      .then(function (det) {
        if (!det || !det.ok) throw new Error('Order not found');
        var staged = L.getPendingChangeForOrder ? L.getPendingChangeForOrder(orderId) : null;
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
      .catch(function () { L.showToast('Could not load order details.', true); });
  };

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
    L.stagePendingChange({
      type: 'edit',
      order_id: oid,
      payload: editPayload,
      summary: diffs.join(' · ')
    });
    modalEditOrder.classList.remove('open');
    L.showToast('Staged edit for ' + oid + '.');
  });

  // ── End of Day Modal ────────────────────────────────────────────────────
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
    fetch(L.API_BASE + '/vrp/plan/' + encodeURIComponent(state.sessionId) + '/end-of-day', { method: 'POST' })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        modalEod.classList.remove('open');
        var moved = res.moved_to_next_day || 0;
        L.showToast(moved === 0 ? 'End of Day complete. No deferred orders needed carryover.' : ('End of Day complete — moved ' + moved + (moved === 1 ? ' order' : ' orders') + ' to Next-Day Backlog.'));
        if (res.plan) L.applyPlanUpdate(res.plan);
      });
  });
})();
