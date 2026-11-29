# Phase 2 — Báo cáo Nghiệm thu CCH Tĩnh (`arXiv:1402.0402v5`)

> **Ngày hoàn thành:** 2026-11-29
> **Phạm vi dữ liệu:** Bang Washington, Hoa Kỳ (`data/washington-261127.osm.pbf`, 13.041.430 đỉnh, 26.974.315 cạnh, 445.837 POIs)
> **Kiến trúc:** Bỏ qua CH cũ — chỉ triển khai **CCH (Hybrid Lower-Triangle Storage)** và giữ **Dijkstra Oracle (`DijkstraBackend`)** làm Teacher đối chứng.

---

## 1. Tóm tắt Kết quả Đạt được

1. **Hoàn thiện các lỗ hổng kiểm chứng Phase 1 (Bước 2.0):**
   - Phát hiện và sửa lỗi `minDistSq` trong `src/snap_tree.cpp`: ở vĩ độ cao ($47.6^\circ\text{ N}$ tại Washington), prune BBox bằng độ thuần túy không nhân $\cos(\text{lat})$ gây cắt nhầm cạnh gần nhất. Đã thay bằng `minDistSqMeters` (lower-bound theo mét) $\rightarrow$ **10.000 / 10.000 điểm ngẫu nhiên khớp brute-force** ($\le 10^{-6}\text{ m}$).
   - Bổ sung test đa luồng 8 threads $\times$ 5.000 truy vấn (`test_step2_0.exe`) $\rightarrow$ **Pass 100%**, hit/miss counter xuất ra `/health`.
   - Xóa `buildSnapTreeFromFile()` lỗi thời ở `src/snap_tree.cpp`.

2. **Xây dựng Oracle Teacher (`IRoutingBackend` + `DijkstraBackend`):**
   - Tách rõ giao diện `IRoutingBackend` (`include/routing/backend.h`).
   - `DijkstraBackend` chạy Dijkstra thuần trên đồ thị gốc (`uint32_t` deciseconds, `sat_add`, hỗ trợ lọc `TransportMode`).

3. **Triển khai CCH chuẩn `arXiv:1402.0402v5`:**
   - **Nested Dissection + ID Reordering (`cch_order.cpp`):** Phân tách đồ thị đệ quy theo 4 hướng chiếu, gán lại ID theo rank (`rank(v) == v`) tăng cache locality.
   - **Contraction Graph & Elimination Tree (`cch_topology.cpp`):** Dùng Union-Find + BlockPool $O(\hat{m}\alpha(n))$.
   - **Cơ chế Hybrid Lưu trữ Tam giác Dưới (`L_thresh = 16`):**
     - Các cung ở level $\ell(x) < 16$: precompute sẵn vào `pre_triangles[]`.
     - Các cung ở level $\ell(x) \ge 16$: giao 2 con trỏ `down_entries` on-the-fly.
   - **Directed Basic & Perfect Customization (`cch_customizer.cpp`):** Hỗ trợ 2 trọng số có hướng `mu`/`md` và tỉa cung thừa `G*`.
   - **Elimination Tree Query (`cch_backend.cpp`):** Truy vấn 5 bước không dùng heap, cleanup $O(\text{depth})$ bằng `thread_local` workspace.

4. **Làm sạch Database & Tiền xử lý Bang Washington:**
   - Xóa `database.sqlite` cũ dính POI Hà Nội; nạp sạch **445.837 POIs** của Washington.
   - Chạy `RoutingEngine_CCH_Parser.exe` (bỏ qua CH) trên `data/washington-261127.osm.pbf`.

---

## 2. Số liệu Đo đạc Thực tế

### A. Kiểm thử Vi sai & Hình học (Chạy thực tế bằng `g++ 16.1.0 -O2`)
| Bộ Test | Lệnh chạy | Kết quả |
|:---|:---|:---|
| `tests/cpp/test_step2_0.cpp` | `.\build\test_step2_0.exe` | **PASS 100%** (10.000 snap brute-force, Oracle unit, 8 threads $\times$ 5.000 queries: 39.337 hits / 663 misses) |
| `tests/cpp/test_cch_differential.cpp` | `.\build\test_cch_differential.exe` | **PASS 100%**: 100 đồ thị ngẫu nhiên (**317.850 truy vấn**, cả `L_thresh = 0`, `4`, `INF`, Basic + Perfect + Witness Pruning) + **10.000 truy vấn** đổi trọng số động & đóng đường `W_INF` khớp Teacher **0 sai lệch**. |

### B. Tiền xử lý Toàn bang Washington (`data/washington-261127.osm.pbf`)
- **Lệnh chạy:** `.\build\Release\RoutingEngine_CCH_Parser.exe data/washington-261127.osm.pbf data`
- **Quy mô:** `13.041.430` đỉnh | `26.974.315` cạnh có hướng | `445.837` POIs.
- **Thời gian thực thi:**
  - Parse OSM + SQLite FTS5: `8.59 s`
  - Base Graph: `3.40 s`
  - STR-Tree (`28.772.606` nodes): `8.59 s`
  - CCH Nested Dissection Order: `38.09 s` (`validateCCHOrder == YES`)
  - CCH Topology (`53.283.262` upward arcs, `max_level = 3395`, `20.846.965` precomputed triangles ở `L_thresh = 16`): `7.59 s`
  - CCH Basic Customization (1 luồng, `MODE_CAR`): `22.42 s`
  - **Tổng thời gian toàn bộ:** `113.71 s`
- **Kích thước file sinh ra trong `data/`:**
  - `database.sqlite`: `61.86 MB`
  - `cch_topo.bin`: `1.75 GB`
  - `cch_metric.bin`: `852.53 MB`
  - `snap_tree.bin`: `1.38 GB`
- **Đối chứng với Dijkstra Oracle Teacher trên Washington (20 cặp ngẫu nhiên):**
  - Sai lệch: **0 / 20 mismatches** (khớp 100%).
  - Độ trễ truy vấn CCH trung bình (Basic, chưa bật Perfect pruning): **4.43 ms** trên đồ thị 13 triệu đỉnh.

---

## 3. Bước tiếp theo (Phase 3)
1. Tích hợp `CchBackend` + `MetricStore` (`std::atomic_load/store` trên `shared_ptr<const CCHMetric>`) vào Python bindings và `app/main.py`.
2. Song song hóa `customizeBasic` theo DAG level để giảm thời gian customize từ 22s (1 luồng) xuống vài giây trên đa nhân.
