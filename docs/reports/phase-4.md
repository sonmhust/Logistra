# Phase 4 — Báo cáo Nghiệm thu Phục vụ Đồng thời & Continuous Batching

> **Ngày hoàn thành:** 2026-11-29
> **Nhánh Git:** `p4-concurrency-batching`
> **Mục tiêu:** Nhả Python GIL (`D1`), triển khai Self-Clocking Continuous Batching, tối ưu serialization & payload (Polyline5, `orjson`, `uvloop`), sửa cấu hình 1-worker Docker (`D10`), và kiểm tra tọa độ 2 lớp.

---

## 1. Các hạng mục đã hoàn thành

1. **Nhả GIL & C++ Parallel Batching (`Bước 4.1`):**
   - Gắn `py::call_guard<py::gil_scoped_release>()` cho các hàm đơn lẻ và `py::gil_scoped_release` trong `route_batch_cch` ([python_bindings.cpp](file:///d:/Project/Google%20Maps/src/python/python_bindings.cpp)).
   - Triển khai `routeBatchCCH` ([cch_batch.h](file:///d:/Project/Google%20Maps/include/routing/cch_batch.h), [cch_batch.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_batch.cpp)): acquire snapshot 1 lần cho cả lô, Singleflight gộp request trùng, sắp xếp theo ô nguồn tăng cache hit, chạy song song C++ threads với lỗi độc lập từng phần tử.
2. **Self-Clocking Batcher & Tối ưu Python (`Bước 4.2`):**
   - `SelfClockingBatcher` ([batcher.py](file:///d:/Project/Google%20Maps/app/batcher.py)): lô $= 1$ khi rảnh (0 ms chờ), tự động gom hàng đợi khi bận (tối đa 64), backpressure `max_queue = 1024` (HTTP `503`), deadline `2.0 s`.
   - `ORJSONResponse` + hỗ trợ `?format=polyline` / `legacy` ([main.py](file:///d:/Project/Google%20Maps/app/main.py)).
3. **Kiểm tra vùng bản đồ 2 lớp:**
   - Lớp 1: Dynamic Bounding Box (`isWithinBounds`, tính tự động từ `cch_topo.bin`, biên `±0.05°`).
   - Lớp 2: `MAX_SNAP_DIST_M = 5000.0 m`.
4. **Cấu hình Docker 1 Worker (`Bước 4.3`):**
   - Cập nhật [requirements.txt](file:///d:/Project/Google%20Maps/requirements.txt) (`orjson`, `uvloop`, `httptools`) và [init-data.sh](file:///d:/Project/Google%20Maps/init-data.sh) (kiểm tra file CCH + chạy `uvicorn --workers 1 --loop uvloop --http httptools`).

---

## 2. Kết quả Kiểm thử (`tests/cpp/test_phase4_batch.cpp`)

- **Lệnh chạy:** `.\build\test_phase4_batch.exe` — **PASS 100% (0 warnings, 0 errors):**
  - `Polyline5 encode/decode roundtrip`: **PASS** (sai số $\le 10^{-5\circ}$).
  - `Batch CCH (Singleflight + 2-layer bounds + per-item errors)`: **PASS** (`out_of_bounds`, `snap_too_far`, kết quả trùng 100% truy vấn đơn).
  - `Batch Parallel Benchmark (640 queries)`: 1 luồng `25.01 ms` vs 4 luồng `7.96 ms` (**3.14× speedup**, ~12.4 µs/truy vấn).
