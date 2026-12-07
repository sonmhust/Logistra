"""Real-time planning job progress tracker & SSE streamer for Trace / TodoQueue UI."""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Generator, List, Optional


class PlanProgressTracker:
    """Thread-safe live checklist & percentage tracker for a single VRP planning job."""

    def __init__(self, job_id: str, title: str = "Orchestrating your fleet...") -> None:
        self.job_id = job_id
        self.title = title
        self._cond = threading.Condition()
        self._seq = 0
        self.created_at = time.monotonic()
        self.finished_at: Optional[float] = None
        self.state: str = "running"  # "running" | "completed" | "failed" | "cancelled"
        self.pct: int = 0
        self.eta_s: Optional[float] = None
        self.phase: str = "Initializing dispatch planner..."
        self.error: Optional[str] = None
        self._todos: List[Dict[str, Any]] = []
        self._todo_idx: Dict[str, int] = {}
        self._todo_started_at: Dict[str, float] = {}

    def set_todos(self, items: List[Dict[str, Any]], *, pct: Optional[int] = None, phase: Optional[str] = None) -> None:
        now = time.monotonic()
        with self._cond:
            self._todos = []
            self._todo_idx = {}
            for raw in items:
                tid = str(raw["id"])
                st = str(raw.get("status", "pending"))
                title = str(raw.get("title") or raw.get("content") or tid)
                entry = {
                    "id": tid,
                    "title": title,
                    "content": title,
                    "description": str(raw.get("description") or ""),
                    "status": st,
                    "done": st == "completed",
                    "cache_hit": raw.get("cache_hit"),
                    "elapsed_ms": raw.get("elapsed_ms"),
                }
                if st == "in_progress":
                    self._todo_started_at[tid] = now
                self._todo_idx[tid] = len(self._todos)
                self._todos.append(entry)
            if pct is not None:
                self.pct = max(self.pct, max(0, min(100, int(pct))))
            if phase is not None:
                self.phase = phase
            self._bump_locked()

    def update_todo(
        self,
        todo_id: str,
        *,
        status: Optional[str] = None,
        title: Optional[str] = None,
        description: Optional[str] = None,
        cache_hit: Optional[bool] = None,
        elapsed_ms: Optional[float] = None,
        pct: Optional[int] = None,
        eta_s: Optional[float] = None,
        phase: Optional[str] = None,
    ) -> None:
        now = time.monotonic()
        with self._cond:
            idx = self._todo_idx.get(todo_id)
            if idx is not None:
                item = self._todos[idx]
                if status is not None:
                    item["status"] = status
                    item["done"] = status == "completed"
                    if status == "in_progress" and todo_id not in self._todo_started_at:
                        self._todo_started_at[todo_id] = now
                    elif status == "completed" and elapsed_ms is None and todo_id in self._todo_started_at:
                        item["elapsed_ms"] = round((now - self._todo_started_at[todo_id]) * 1000.0, 1)
                if title is not None:
                    item["title"] = title
                    item["content"] = title
                if description is not None:
                    item["description"] = description
                if cache_hit is not None:
                    item["cache_hit"] = bool(cache_hit)
                if elapsed_ms is not None:
                    item["elapsed_ms"] = round(float(elapsed_ms), 1)
            if pct is not None:
                self.pct = max(self.pct, max(0, min(100, int(pct))))
            if eta_s is not None:
                self.eta_s = max(0.0, round(float(eta_s), 1))
            if phase is not None:
                self.phase = phase
            self._bump_locked()

    def complete(self, phase: str = "Routes locked and ready for dispatch.") -> None:
        now = time.monotonic()
        with self._cond:
            for item in self._todos:
                if item["status"] != "completed":
                    tid = item["id"]
                    item["status"] = "completed"
                    item["done"] = True
                    if item["elapsed_ms"] is None and tid in self._todo_started_at:
                        item["elapsed_ms"] = round((now - self._todo_started_at[tid]) * 1000.0, 1)
            self.pct = 100
            self.eta_s = 0.0
            self.phase = phase
            self.state = "completed"
            self.finished_at = now
            self._bump_locked()

    def fail(self, message: str) -> None:
        with self._cond:
            self.state = "failed"
            self.error = message
            self.phase = message
            self.eta_s = 0.0
            self.finished_at = time.monotonic()
            self._bump_locked()

    def cancel(self) -> None:
        with self._cond:
            if self.state == "running":
                self.state = "cancelled"
                self.phase = "Planning cancelled."
                self.eta_s = 0.0
                self.finished_at = time.monotonic()
                self._bump_locked()

    @contextmanager
    def track_solver_budget(
        self,
        *,
        todo_id: str,
        start_pct: int,
        end_pct: int,
        budget_s: float,
        num_orders: int,
        num_vehicles: int,
    ) -> Generator[None, None, None]:
        stop_ev = threading.Event()
        eff_budget = max(0.5, float(budget_s))
        t0 = time.monotonic()
        self.update_todo(
            todo_id,
            status="in_progress",
            description=f"Testing route combinations for {num_orders} orders across {num_vehicles} vehicles (0.0s of {eff_budget:.0f}s)...",
            pct=start_pct,
            eta_s=eff_budget + 0.5,
            phase=f"Finding the best routes for {num_orders} orders...",
        )

        def _ticker() -> None:
            while not stop_ev.wait(0.35):
                if self.state != "running":
                    return
                elapsed = time.monotonic() - t0
                ratio = min(0.97, elapsed / eff_budget)
                cur_pct = int(round(start_pct + (end_pct - start_pct) * ratio))
                rem = max(0.3, eff_budget - elapsed + 0.4)
                self.update_todo(
                    todo_id,
                    description=(
                        f"Testing route combinations for {num_orders} orders · "
                        f"{min(elapsed, eff_budget):.1f}s of {eff_budget:.0f}s"
                    ),
                    pct=cur_pct,
                    eta_s=rem,
                )

        th = threading.Thread(target=_ticker, name=f"plan-ticker-{self.job_id}", daemon=True)
        th.start()
        try:
            yield
        finally:
            stop_ev.set()
            th.join(timeout=0.5)

    def snapshot(self) -> Dict[str, Any]:
        with self._cond:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> Dict[str, Any]:
        todos_copy = [dict(t) for t in self._todos]
        pending_cnt = sum(1 for t in todos_copy if not t["done"])
        completed_cnt = sum(1 for t in todos_copy if t["done"])
        return {
            "job_id": self.job_id,
            "state": self.state,
            "pct": self.pct,
            "eta_s": self.eta_s,
            "phase": self.phase,
            "error": self.error,
            "pending_count": pending_cnt,
            "completed_count": completed_cnt,
            "todos": todos_copy,
            "seq": self._seq,
        }

    def wait_next(self, last_seq: int, timeout_s: float = 10.0) -> Dict[str, Any]:
        with self._cond:
            if self._seq <= last_seq and self.state == "running":
                self._cond.wait(timeout=timeout_s)
            return self._snapshot_locked()

    def _bump_locked(self) -> None:
        self._seq += 1
        self._cond.notify_all()


class PlanJobRegistry:
    """Bounded in-memory registry of active & recently completed PlanProgressTrackers."""

    def __init__(self, ttl_s: float = 300.0, max_jobs: int = 128) -> None:
        self._lock = threading.Lock()
        self._jobs: Dict[str, PlanProgressTracker] = {}
        self.ttl_s = float(ttl_s)
        self.max_jobs = int(max_jobs)

    def get_or_create(self, job_id: str) -> PlanProgressTracker:
        jid = str(job_id).strip()
        with self._lock:
            self._gc_locked()
            tr = self._jobs.get(jid)
            if tr is None:
                tr = PlanProgressTracker(jid)
                self._jobs[jid] = tr
            return tr

    def get(self, job_id: str) -> Optional[PlanProgressTracker]:
        jid = str(job_id).strip()
        with self._lock:
            self._gc_locked()
            return self._jobs.get(jid)

    def _gc_locked(self) -> None:
        now = time.monotonic()
        expired = [
            k for k, v in self._jobs.items()
            if (v.finished_at is not None and (now - v.finished_at) > self.ttl_s)
            or (now - v.created_at) > max(self.ttl_s * 4.0, 1800.0)
        ]
        for k in expired:
            self._jobs.pop(k, None)
        while len(self._jobs) > self.max_jobs:
            oldest_k = min(self._jobs.keys(), key=lambda k: self._jobs[k].created_at)
            self._jobs.pop(oldest_k, None)


plan_job_registry = PlanJobRegistry()


def iter_job_sse(tracker: PlanProgressTracker, poll_timeout_s: float = 12.0) -> Generator[str, None, None]:
    """Yield SSE frames (`data: {...}\\n\\n`) whenever the tracker advances until completion."""
    last_seq = -1
    while True:
        snap = tracker.wait_next(last_seq, timeout_s=poll_timeout_s)
        if snap["seq"] != last_seq:
            last_seq = int(snap["seq"])
            yield f"data: {json.dumps(snap, ensure_ascii=False)}\n\n"
        else:
            # Keep-alive comment frame through proxies
            yield ": keep-alive\n\n"
        if snap["state"] in ("completed", "failed", "cancelled"):
            break
