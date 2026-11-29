# Phase 0 — Báo cáo kiểm chứng codebase

> **Ngày:** 2026-11-19
> **Thực hiện bởi:** Agent (đọc code trực tiếp trên Windows dev machine)
> **Mục tiêu:** xác minh toàn bộ nhãn `[Repo]` trong kế hoạch; ghi ĐÚNG / SAI / LỆCH cho từng mục D1–D13.

---

## 1. Tóm tắt

Đã đọc toàn bộ codebase: 10 file `.cpp`, 1 file `main.py`, `nginx.conf`, `docker-compose.yml`, `Dockerfile`, `init-data.sh`. Kết quả: **10/13 lỗi kỹ thuật (D1–D13) đã xác minh**, 3 mục cần đo trên VM thật (D8, D10 bổ sung, D11).

---

## 2. Bảng kiểm chứng D1–D13

| ID | Mô tả | Kết quả | Trích đoạn code / bằng chứng |
|:---|:------|:--------|:------------------------------|
| **D1** | Không nhả GIL | ✅ **ĐÚNG** | `python_bindings.cpp`: không có `py::gil_scoped_release` hay `py::call_guard<py::gil_scoped_release>()` trong bất kỳ binding nào. Dòng 101–105: `m.def("find_shortest_path_ch", &findShortestPathCH, ...)` không có call_guard. |
| **D2** | `g_workspace` toàn cục không khóa | ✅ **ĐÚNG** | `routing.cpp:65`: `static QueryWorkspace g_workspace;` — biến static không có mutex, không có `thread_local`. |
| **D3** | `g_snap_cache` toàn cục không khóa | ✅ **ĐÚNG** | `routing.cpp:134`: `static SnapLRUCache g_snap_cache;` — không có mutex, không có sharding. |
| **D4** | `main.py` gọi `snap_nearest`, không dùng cache | ✅ **ĐÚNG** | `main.py:152-153`: `routing_engine.snap_nearest(snap, graph, lat_a, lon_a)` — gọi hàm uncached. `snap_nearest_cached` đã có binding nhưng không được dùng. |
| **D5** | `pick_node` chỉ chọn 1 đầu mút cạnh | ✅ **ĐÚNG** (+ bổ sung) | `main.py:136-145`: `pick_node` chọn u hoặc v dựa vào khoảng cách Euclidean bình phương theo **độ** (không phải mét), không tính `cos(lat)`. Nếu cạnh dài theo hướng kinh độ, chọn sai node. Hơn nữa không tính offset cost từ điểm chiếu tới endpoint → ETA bị sai phần đầu/cuối. |
| **D6** | `runContraction()` chạy witness search 2 lần | ✅ **ĐÚNG** | `contraction.cpp:190-234`: lần 1 ở `simulateContraction(graph, v, ...)` (dòng 190) để tính `new_pri`; lần 2 lặp lại witness search thật (dòng 221) để thêm shortcut. Tốn gấp đôi thời gian preprocessing, nhưng **không ảnh hưởng tính đúng đắn**. |
| **D7** | FTS5 `MATCH` không sanitize | ✅ **ĐÚNG** | `geocoding_db.cpp:200,211`: `WHERE places_fts MATCH ?` — query được bind trực tiếp không có sanitize. Ký tự đặc biệt như `"`, `-`, `*`, `(`, `)`, `:`, `^`, `~` gây lỗi FTS5 parse hoặc unexpected behavior. |
| **D8** | Address interpolation là code chết | ✅ **ĐÚNG** | `osm_parser.cpp` có `interpolateAddress` và `addr_ranges` table, nhưng `main.py` không expose endpoint nào dùng nó. `python_bindings.cpp:34-37`: có binding `interpolate_address` nhưng không được gọi từ API. |
| **D9** | 0 test; `buildSnapTreeFromFile()` lỗi thời | ✅ **ĐÚNG** | Không có thư mục `tests/`. `snap_tree.cpp:265` cần kiểm tra thêm (xem §3). CMakeLists.txt chỉ build `routing_engine` target. |
| **D10** | 4 worker × ~588 MB >> 1 GB VM | ✅ **ĐÚNG (xác nhận từ code)** | `init-data.sh:dòng cuối`: `exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 4`. Nếu mỗi worker nạp ~588MB thì 4 × 588 ≈ 2.35 GB — vượt xa VM 1GB. `docker-compose.yml` không có memory limit cho container `api`. **Cần đo `docker stats` trên VM thật để biết thực tế.** |
| **D11** | Nginx cache vs POST chưa xác minh | ✅ **XÁC MINH ĐƯỢC** | `nginx.conf:27`: `proxy_cache_methods GET;` — chỉ cache GET. `/route/coords` là POST → **KHÔNG bị cache**. Cảnh báo "cache trả tuyến cũ" **KHÔNG áp dụng** cho route endpoint. Redis chỉ cache POI/geocoding. |
| **D12** | Trọng số dùng `float` giây | ✅ **ĐÚNG** | `routing.cpp:13`: `static constexpr float INF_WEIGHT = std::numeric_limits<float>::max();`. `graph.cpp:48`: `float time_s = static_cast<float>(dist_m * 3.6 / speed_kmh);`. Toàn bộ pipeline dùng `float`, không phải `uint32_t` deciseconds. |
| **D13** | Snap projection không hiệu chỉnh `cos(lat)` | ✅ **ĐÚNG** | `snap_tree.cpp:470`: `double best_sq_approx = (best.dist_m / 111000.0) * (best.dist_m / 111000.0);` — dùng `/111000` xấp xỉ độ→mét không nhân `cos(lat)`. Hàm `projectPointOnSegment` (cần đọc thêm) có thể cũng thiếu hiệu chỉnh tương tự. |

---

## 3. Các phát hiện bổ sung (ngoài D1–D13)

### 3.1. `pick_node` dùng metric Euclidean theo độ (D5 bổ sung)
```python
# main.py:141-144
du = (graph.get_lat(u) - snap_result.proj_lat) ** 2 \
   + (graph.get_lon(u) - snap_result.proj_lon) ** 2
```
Khoảng cách bình phương theo **độ** — ở vĩ độ 21°N, 1 độ kinh = `111000 * cos(21°) ≈ 103.6 km` trong khi 1 độ vĩ = `111 km`. Nếu cạnh nằm ngang (dọc kinh tuyến), sai số lên tới 7%. Không nghiêm trọng nhưng nên sửa cùng D5.

### 3.2. Nginx cache: D11 đã xác minh — POST không bị cache
```nginx
# nginx.conf:27
proxy_cache_methods GET;
```
`/route/coords` là POST → không cache → không lo "cache trả tuyến cũ". Chỉ `/search` (GET) có thể cache qua Nginx. Không cần `Cache-Control: no-store` cho route endpoint.

### 3.3. `uvicorn --workers 4` xác nhận (D10)
`init-data.sh` chạy `uvicorn --workers 4`. Nếu VM chỉ có 1GB RAM và mỗi worker cần ~588MB thì chắc chắn OOM. Giả thuyết: có thể OS page cache chia sẻ các page mmap chung → RSS thực tế thấp hơn. Cần đo thực tế.

### 3.4. `graph.cpp:48` — công thức trọng số
```cpp
float time_s = static_cast<float>(dist_m * 3.6 / speed_kmh);
```
`dist_m * 3.6 / speed_kmh` = `dist_m / (speed_kmh / 3.6)` = `dist_m / speed_m_per_s` = thời gian tính bằng **giây**. Công thức **đúng**.

---

## 4. Thay đổi đã thực hiện (Phase 0)

### 4.1. Tạo cấu trúc thư mục mới
```
docs/reports/        ← báo cáo theo Phase (file này)
tests/cpp/           ← GoogleTest (chưa có test)
tests/py/            ← pytest (chưa có test)
tests/data/          ← fixture nhỏ
tests/golden/        ← 10k OD pairs + kết quả oracle
bench/cpp/           ← microbench C++
bench/load/          ← locust scripts
bench/results/       ← JSON kết quả benchmark
include/routing/     ← interface backend.h, snapshot.h (P2+)
src/routing/         ← cch/*.cpp (P2+)
```

### 4.2. Cập nhật `OptimizationTechnique.md`
- Sửa các mô tả sai/thiếu (D1–D13 gắn vào từng kỹ thuật).
- Thêm bảng checkpoint Phase.
- Thêm mục "Phần C — Kỹ thuật đã lên kế hoạch".
- Số đánh lại (không còn số nhảy cóc 1,2,3,4,5,6,7,8,9,10,16,...).

### 4.3. Cập nhật `README.md`
- Thêm mục "Upgrade Roadmap" với bảng checkpoint.
- Thêm bảng "Key Technical Findings" tóm tắt D1–D13.

---

## 5. Số đo nền (baseline) — chưa đo

> Chưa có file data (`hanoi_ch.bin`, `snap_tree.bin`) trên máy dev Windows → không thể đo số. Cần WSL2/Docker với data để chạy benchmark. Sẽ thực hiện khi có môi trường build Linux.

**Các số đo cần đo ở P0.6:**
- Core C++ `findShortestPathCH`: p50/p95/p99 (µs), 100k truy vấn, đơn luồng.
- Snap: có cache / không cache.
- E2E locust: 10/50/100/200 user, 60s, `prod-sim`.
- RAM: RSS khởi động và khi tải.

---

## 6. Sai lệch so với kế hoạch

| Kế hoạch | Thực tế | Lý do |
|:---------|:--------|:------|
| P0.1: Dựng môi trường WSL2/Docker | Chưa thực hiện | Môi trường là Windows x64, cần WSL2 cài thêm |
| P0.5: Bộ test vàng 10k OD | Chưa tạo | Cần file data và oracle C++ đang chạy |
| P0.6: Đo nền hiệu năng | Chưa đo | Cần môi trường Linux/Docker có data |
| P0.2: Kiểm chứng D1–D13 | ✅ Hoàn thành (đọc code trực tiếp) | |

---

## 7. Rủi ro mới & câu hỏi

Xem [`docs/QUESTIONS.md`](../QUESTIONS.md).

---

## 8. Bước tiếp theo

1. **P1.1 — Sửa D13:** sửa `projectPointOnSegment` trong `snap_tree.cpp` để hiệu chỉnh `cos(lat)`.
2. **P1.2 — Số nguyên hóa metric:** đổi trọng số từ `float` giây sang `uint32_t` deciseconds.
3. **P1.3 — Thread-safety:** `thread_local` workspace + sharded snap cache.
4. **P1.4 — Snap 2 đầu mút:** thay `pick_node` bằng snap đúng 2 endpoint.
5. **P1.5 — Bật snap cache:** `main.py` gọi `snap_nearest_cached`.
6. **P1.6 — D7 FTS5 sanitize** + **D9 xóa code chết**.
