"""Resilient HTTP keepalive client for map-matrix-service internal endpoints.

Supports three transport modes:
1. ``transport_app``: FastAPI/Starlette ``TestClient`` for in-process E2E tests.
2. ``httpx.Client``: HTTP/1.1 keepalive connection pooling when ``httpx`` is installed.
3. Stdlib ``http.client.HTTPConnection`` pool: zero-dependency fallback when
   ``httpx`` is absent (or when ``force_stdlib=True``).
"""

from __future__ import annotations

import http.client
import json
import queue
import socket
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import httpx  # type: ignore
except ImportError:  # pragma: no cover - exercised when httpx is absent
    httpx = None

_USE_HTTPX: bool = httpx is not None


class MapMatrixError(RuntimeError):
    """Base exception raised by MapMatrixClient."""


class MapMatrixUnavailableError(MapMatrixError):
    """Raised when map-matrix-service is unreachable or returns HTTP 503."""

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class MapMatrixTimeoutError(MapMatrixError):
    """Raised when a request to map-matrix-service times out."""


class MapMatrixResponseError(MapMatrixError):
    """Raised on non-503 HTTP errors or malformed JSON responses."""

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _normalize_point(pt: Any) -> List[float]:
    if isinstance(pt, dict):
        return [float(pt["lat"]), float(pt["lon"])]
    if hasattr(pt, "lat") and hasattr(pt, "lon"):
        return [float(pt.lat), float(pt.lon)]
    return [float(pt[0]), float(pt[1])]


class _StdlibConnectionPool:
    """Thread-safe keepalive pool of stdlib ``http.client.HTTPConnection`` sockets."""

    def __init__(
        self,
        scheme: str,
        host: str,
        port: int,
        base_path: str,
        *,
        pool_size: int = 8,
        timeout_s: float = 30.0,
    ) -> None:
        self.scheme = scheme
        self.host = host
        self.port = port
        self.base_path = base_path.rstrip("/")
        self.default_timeout_s = float(timeout_s)
        self._pool: "queue.LifoQueue[http.client.HTTPConnection]" = queue.LifoQueue(
            maxsize=max(1, int(pool_size))
        )
        self._closed = False
        self._lock = threading.Lock()
        self.connections_created = 0
        self.connections_reused = 0

    def _new_conn(self, timeout_s: float) -> http.client.HTTPConnection:
        with self._lock:
            self.connections_created += 1
        if self.scheme == "https":
            return http.client.HTTPSConnection(self.host, self.port, timeout=timeout_s)
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout_s)

    def _acquire(self, timeout_s: float) -> Tuple[http.client.HTTPConnection, bool]:
        try:
            conn = self._pool.get_nowait()
            conn.timeout = timeout_s
            if conn.sock is not None:
                conn.sock.settimeout(timeout_s)
            with self._lock:
                self.connections_reused += 1
            return conn, True
        except queue.Empty:
            return self._new_conn(timeout_s), False

    def _release(self, conn: http.client.HTTPConnection) -> None:
        if self._closed:
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            self._pool.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def request(
        self,
        method: str,
        path: str,
        body_bytes: Optional[bytes],
        timeout_s: float,
    ) -> Tuple[int, bytes]:
        full_path = f"{self.base_path}{path}" if self.base_path else path
        headers = {
            "Accept": "application/json",
            "Connection": "keep-alive",
        }
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"

        conn, from_pool = self._acquire(timeout_s)
        try:
            conn.request(method, full_path, body=body_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = int(resp.status)
            conn_hdr = (resp.getheader("Connection") or "").lower()
            should_close = bool(resp.will_close or conn_hdr == "close")
        except (
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
            BrokenPipeError,
            ConnectionResetError,
        ):
            try:
                conn.close()
            except Exception:
                pass
            if not from_pool:
                raise
            # Stale keepalive socket closed by server: reconnect once transparently.
            conn = self._new_conn(timeout_s)
            try:
                conn.request(method, full_path, body=body_bytes, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                status = int(resp.status)
                conn_hdr = (resp.getheader("Connection") or "").lower()
                should_close = bool(resp.will_close or conn_hdr == "close")
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise

        if should_close:
            try:
                conn.close()
            except Exception:
                pass
        else:
            self._release(conn)
        return status, raw

    def close(self) -> None:
        self._closed = True
        while True:
            try:
                conn = self._pool.get_nowait()
                try:
                    conn.close()
                except Exception:
                    pass
            except queue.Empty:
                break


class MapMatrixClient:
    """Keepalive HTTP client for map-matrix-service (`/internal/*` and `/health`)."""

    def __init__(
        self,
        base_url: str = "http://map-matrix:8001",
        *,
        timeout_s: float = 30.0,
        max_retries: int = 2,
        retry_backoff_s: float = 0.05,
        pool_size: int = 8,
        transport_app: Any = None,
        force_stdlib: bool = False,
    ) -> None:
        self.base_url = (base_url or "http://map-matrix:8001").rstrip("/")
        self.timeout_s = max(0.01, float(timeout_s))
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))
        self.pool_size = max(1, int(pool_size))
        self._force_stdlib = bool(force_stdlib)

        self._test_client: Any = None
        self._owns_test_client = False
        self._httpx_client: Any = None
        self._stdlib_pool: Optional[_StdlibConnectionPool] = None

        if transport_app is not None:
            if hasattr(transport_app, "request") and hasattr(transport_app, "get") and hasattr(transport_app, "post"):
                self._test_client = transport_app
                self._owns_test_client = False
            else:
                from fastapi.testclient import TestClient

                self._test_client = TestClient(transport_app)
                self._owns_test_client = True
            self._mode = "testclient"
        elif (not self._force_stdlib) and _USE_HTTPX and httpx is not None:
            limits = httpx.Limits(
                max_connections=self.pool_size,
                max_keepalive_connections=self.pool_size,
            )
            self._httpx_client = httpx.Client(
                base_url=self.base_url,
                timeout=self.timeout_s,
                limits=limits,
            )
            self._mode = "httpx"
        else:
            parsed = urllib.parse.urlsplit(self.base_url)
            scheme = (parsed.scheme or "http").lower()
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or (443 if scheme == "https" else 80)
            self._stdlib_pool = _StdlibConnectionPool(
                scheme=scheme,
                host=host,
                port=port,
                base_path=parsed.path or "",
                pool_size=self.pool_size,
                timeout_s=self.timeout_s,
            )
            self._mode = "stdlib"

    @property
    def transport_mode(self) -> str:
        return self._mode

    def close(self) -> None:
        if self._httpx_client is not None:
            try:
                self._httpx_client.close()
            except Exception:
                pass
            self._httpx_client = None
        if self._stdlib_pool is not None:
            self._stdlib_pool.close()
            self._stdlib_pool = None
        if self._test_client is not None and self._owns_test_client:
            try:
                self._test_client.close()
            except Exception:
                pass
            self._test_client = None

    def __enter__(self) -> "MapMatrixClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _send_once(
        self,
        method: str,
        path: str,
        body_bytes: Optional[bytes],
        timeout_s: float,
    ) -> Tuple[int, bytes]:
        if self._test_client is not None:
            headers = {"Accept": "application/json"}
            if body_bytes is not None:
                headers["Content-Type"] = "application/json"
            try:
                resp = self._test_client.request(
                    method,
                    path,
                    content=body_bytes,
                    headers=headers,
                )
            except TypeError:
                resp = self._test_client.request(
                    method,
                    path,
                    data=body_bytes,
                    headers=headers,
                )
            return int(resp.status_code), bytes(resp.content)

        if self._httpx_client is not None:
            headers = {"Accept": "application/json"}
            if body_bytes is not None:
                headers["Content-Type"] = "application/json"
            resp = self._httpx_client.request(
                method,
                path,
                content=body_bytes,
                headers=headers,
                timeout=timeout_s,
            )
            return int(resp.status_code), bytes(resp.content)

        assert self._stdlib_pool is not None
        return self._stdlib_pool.request(method, path, body_bytes, timeout_s)

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        timeout_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        eff_timeout = self.timeout_s if timeout_s is None else max(0.01, float(timeout_s))
        body_bytes = (
            json.dumps(payload, allow_nan=True, separators=(",", ":")).encode("utf-8")
            if payload is not None
            else None
        )

        last_exc: Optional[BaseException] = None
        last_status: Optional[int] = None
        last_body: bytes = b""

        for attempt in range(self.max_retries + 1):
            try:
                status, raw = self._send_once(method, path, body_bytes, eff_timeout)
            except (TimeoutError, socket.timeout) as exc:
                raise MapMatrixTimeoutError(
                    f"MapMatrix {method} {path} timed out after {eff_timeout:.2f}s: {exc}"
                ) from exc
            except Exception as exc:
                if httpx is not None and isinstance(exc, httpx.TimeoutException):
                    raise MapMatrixTimeoutError(
                        f"MapMatrix {method} {path} timed out after {eff_timeout:.2f}s: {exc}"
                    ) from exc
                is_transient = isinstance(
                    exc,
                    (ConnectionError, OSError, http.client.HTTPException),
                ) or (httpx is not None and isinstance(exc, httpx.TransportError))
                if not is_transient:
                    raise
                last_exc = exc
                if attempt < self.max_retries and self.retry_backoff_s > 0.0:
                    time.sleep(self.retry_backoff_s * (attempt + 1))
                continue

            if status == 503:
                last_status = 503
                last_body = raw
                if attempt < self.max_retries and self.retry_backoff_s > 0.0:
                    time.sleep(self.retry_backoff_s * (attempt + 1))
                continue

            if status >= 400:
                preview = raw.decode("utf-8", errors="replace")[:300]
                raise MapMatrixResponseError(
                    f"MapMatrix {method} {path} failed with HTTP {status}: {preview}",
                    status_code=status,
                )

            try:
                decoded = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                raise MapMatrixResponseError(
                    f"MapMatrix {method} {path} returned malformed JSON: {exc}",
                    status_code=status,
                ) from exc

            if not isinstance(decoded, dict):
                raise MapMatrixResponseError(
                    f"MapMatrix {method} {path} expected JSON object, got {type(decoded).__name__}",
                    status_code=status,
                )
            return decoded

        if last_status == 503:
            preview = last_body.decode("utf-8", errors="replace")[:300]
            raise MapMatrixUnavailableError(
                f"MapMatrix {method} {path} returned HTTP 503 after {self.max_retries + 1} attempts: {preview}",
                status_code=503,
            )
        raise MapMatrixUnavailableError(
            f"MapMatrix {method} {path} unreachable after {self.max_retries + 1} attempts: {last_exc}"
        )

    def health(self, *, timeout_s: Optional[float] = None) -> Dict[str, Any]:
        return self._request_json("GET", "/health", None, timeout_s=timeout_s)

    def metric(self, *, timeout_s: Optional[float] = None) -> Dict[str, Any]:
        return self._request_json("GET", "/metric", None, timeout_s=timeout_s)

    def snap_batch(
        self,
        points: Sequence[Any],
        max_snap_dist_m: float = 30000.0,
        *,
        timeout_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        payload = {
            "points": [_normalize_point(p) for p in points],
            "max_snap_dist_m": float(max_snap_dist_m),
        }
        return self._request_json("POST", "/internal/snap-batch", payload, timeout_s=timeout_s)

    def matrix_profiles(
        self,
        stops: Sequence[Any],
        profiles: Sequence[Dict[str, Any]],
        *,
        max_snap_dist_m: float = 30000.0,
        threads: int = 4,
        use_base_metric: bool = False,
        timeout_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        payload = {
            "stops": [_normalize_point(s) for s in stops],
            "profiles": [dict(p) for p in profiles],
            "max_snap_dist_m": float(max_snap_dist_m),
            "threads": int(threads),
            "use_base_metric": bool(use_base_metric),
        }
        return self._request_json("POST", "/internal/matrix-profiles", payload, timeout_s=timeout_s)

    def route_batch(
        self,
        requests: Sequence[Dict[str, Any]],
        *,
        threads: int = 4,
        max_snap_dist_m: float = 30000.0,
        timeout_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        payload = {
            "requests": [dict(r) for r in requests],
            "threads": int(threads),
            "max_snap_dist_m": float(max_snap_dist_m),
        }
        return self._request_json("POST", "/internal/route-batch", payload, timeout_s=timeout_s)
