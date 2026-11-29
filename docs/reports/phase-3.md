# Phase 3 — Báo cáo Nghiệm thu Động cơ Metric Động & Tích hợp CCH

> **Ngày hoàn thành:** 2026-11-29
> **Nhánh Git:** `p3-dynamic-metric`
> **Mục tiêu:** Đưa CCH lên tầng API FastAPI, đồng thời xây dựng cơ chế cập nhật trọng số động an toàn không khóa (`MetricStore` atomic snapshot swap), song song hóa customization theo DAG level, và kiểm thử vi sai + stress test đồng thời.

---

## 1. Các hạng mục đã hoàn thành

1. **Tích hợp CCH & Sửa lỗi POI Center Bias (`Bước 3.1`):**
   - Triển khai `CCHEngineContext`, `snapNearestCCHCached`, `findShortestPathCCHEndpoints` ([cch_endpoints.h](file:///d:/Project/Google%20Maps/include/routing/cch_endpoints.h), [cch_endpoints.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_endpoints.cpp)).
   - Bổ sung `snapNearestCoords` trong [snap_tree.cpp](file:///d:/Project/Google%20Maps/src/snap_tree.cpp) để STR-Tree chạy trực tiếp trên tọa độ CCH (bỏ qua CH).
   - Bind sang Python ([python_bindings.cpp](file:///d:/Project/Google%20Maps/src/python/python_bindings.cpp)) và cập nhật [app/main.py](file:///d:/Project/Google%20Maps/app/main.py) nạp `cch_topo.bin`, `cch_metric.bin`, `snap_tree.bin`, `database.sqlite` của Washington.
   - Truyền `center_lat, center_lon` của bản đồ đang nạp vào `geocoder.search_poi` trong `/route/poi` và `/search` để ưu tiên kết quả trong vùng dữ liệu.

2. **Snapshot Bất biến & Hoán đổi Nguyên tử (`Bước 3.2`):**
   - [metric_store.h](file:///d:/Project/Google%20Maps/include/routing/metric_store.h): `MetricSnapshot` bất biến + `MetricStore` dùng `std::atomic_load` / `std::atomic_store` (C++17), `0` mutex trên đường nóng.

3. **Song song hóa Customization theo DAG Level (`Bước 3.3`):**
   - `customizeBasicParallel` trong [cch_customizer.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_customizer.cpp): chia nhóm cung theo `level[x]`, chạy song song các mức dày đặc ($\ge 2048$ cung) không cần khóa.

4. **Metric Manager Nền & API Quản trị (`Bước 3.4 & 3.5`):**
   - [metric_manager.h](file:///d:/Project/Google%20Maps/include/routing/metric_manager.h), [metric_manager.cpp](file:///d:/Project/Google%20Maps/src/routing/metric_manager.cpp): hỗ trợ `addOverride`, `addBatchOverrides`, `removeOverride`, `debounce_ms`, `min_interval_ms` (cooldown), `dirty` coalescing, TTL expiration và fail-safe.
   - API mới trong [app/main.py](file:///d:/Project/Google%20Maps/app/main.py): `GET /metric`, `POST /admin/metric/override`, `POST /admin/metric/batch`, `DELETE /admin/metric/override/{id}`, `POST /admin/metric/rebuild` (bảo vệ bằng `ADMIN_TOKEN`), trả `metric_version` và header `X-Metric-Version`.

---

## 2. Kết quả Kiểm thử Thực tế (`tests/cpp/test_phase3.cpp`)

- **Lệnh chạy:** `.\build\test_phase3.exe` (biên dịch `g++ 16.1.0 -std=c++17 -O2 -Wall -Wextra`, 0 warning, exit code 0)
- **Kết quả:**
  - `customizeBasicParallel` (1, 2, 4, 8 luồng): **bit-exact** so với `customizeBasic` đơn luồng (**PASS**).
  - 5 bộ metric ngẫu nhiên (tăng 10% cạnh $1\text{--}3\times$, đóng 2% cạnh `W_INF`): khớp 100% `DijkstraBackend` Oracle Teacher + đảm bảo bất biến đơn điệu (**PASS**).
  - Stress test đồng thời (6 luồng đọc liên tục + 1 luồng `publish()` snapshot mới mỗi 10 ms): **536.599 truy vấn** đối chứng đúng `metric_version` với Teacher $\rightarrow$ **0 sai lệch, 0 crash** (**PASS**).
  - TTL expiration & Batch coalescing (20 overrides gom 1 lần rebuild, tự hết hạn sau TTL): **PASS**.

---

## 3. Bước tiếp theo (Phase 4)
1. Nhả Python GIL (`py::gil_scoped_release`) trong các hàm binding C++ (`python_bindings.cpp`).
2. Triển khai Self-Clocking (Continuous) Batching và tối ưu tầng Python (`--workers 1` + `async`).
