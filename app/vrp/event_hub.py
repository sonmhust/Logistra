"""Thread-safe + Async Vehicle Event Hub (SSE & WebSocket) with latest-only coalescing."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Dict, List, Optional, Tuple


class VehicleEventHub:
    """Quản lý subscription nhẹ theo (session_id, vehicle_id) phục vụ cả Admin UI và Mobile Driver App."""

    def __init__(self, max_queue_size: int = 32):
        self._lock = threading.Lock()
        self._subs: Dict[Tuple[str, str], List[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}
        self._latest: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._max_queue_size = max_queue_size

    def subscribe(self, session_id: str, vehicle_id: str, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self._max_queue_size)
        key = (session_id, vehicle_id)
        with self._lock:
            self._subs.setdefault(key, []).append((loop, q))
        return q

    def unsubscribe(self, session_id: str, vehicle_id: str, q: asyncio.Queue) -> None:
        key = (session_id, vehicle_id)
        with self._lock:
            lst = self._subs.get(key)
            if not lst:
                return
            self._subs[key] = [(lp, qq) for (lp, qq) in lst if qq is not q]
            if not self._subs[key]:
                del self._subs[key]

    def get_latest(self, session_id: str, vehicle_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            ev = self._latest.get((session_id, vehicle_id))
            return dict(ev) if ev else None

    @staticmethod
    def _enqueue_coalesced(q: asyncio.Queue, payload: Dict[str, Any]) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            pass

    def publish(self, session_id: str, vehicle_id: str, payload: Dict[str, Any]) -> int:
        """Đẩy event tới toàn bộ subscriber của đúng xe (hỗ trợ gọi từ sync worker threads)."""
        ev = dict(payload)
        ev.setdefault("timestamp_ms", int(time.time() * 1000))
        key = (session_id, vehicle_id)
        with self._lock:
            self._latest[key] = ev
            targets = list(self._subs.get(key, []))

        delivered = 0
        for loop, q in targets:
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(self._enqueue_coalesced, q, ev)
                delivered += 1
            except RuntimeError:
                pass
        return delivered

    def publish_batch(self, session_id: str, changed_vehicles: List[Dict[str, Any]], reason: str) -> int:
        total = 0
        for cv in changed_vehicles:
            vid = cv.get("vehicle_id")
            if not vid:
                continue
            ev = {
                "event": "ROUTE_UPDATED",
                "session_id": session_id,
                "vehicle_id": vid,
                "route_epoch": int(cv.get("route_epoch", 1)),
                "route_seq": int(cv.get("route_seq", 1)),
                "route_version": str(cv.get("route_version", "1.1")),
                "reason": reason,
            }
            total += self.publish(session_id, vid, ev)
        return total
