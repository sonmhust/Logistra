# Benchmark Đối chứng `mmap` Zero-Copy, `cch_topo.bin` v2 & Cổng Thời tiết Hành lang (`06-mmap-and-corridor`)

> **Nguồn thực nghiệm:** Bộ đo A/B C++17 trực tiếp trên dữ liệu thật bang Washington (`data/cch_topo.bin` v1 vs v2, `data/snap_tree.bin`, `data/cch_arc_class.bin`, `data/cch_arc_restrictions.bin`, `data/scc_mask.bin`) và bộ kiểm thử 6 tầng Phase 7.5 (`test_mmap_and_layout.cpp`, `test_scc_and_extreme.cpp`, `test_active_corridor_weather_gate.py`).
> **Môi trường đo:** Máy chủ phát triển Windows 11, CPU lai `14 nhân / 20 luồng` (`6P + 8E`, ghim `12` luồng P-core cho Customizer), biên dịch `g++ -std=c++17 -O2` (MinGW-w64), mạng đường bang Washington **`13.041.430` đỉnh**, **`53.283.262` cung CCH**, **`20.846.965` tam giác dưới lưu sẵn**, mã băm topology `FNV-1a 64-bit = 0x8ae7fc0093f83e27`.

---

## 1. Cấu trúc phân vùng tệp `data/cch_topo.bin` v2 (Căn lề trang `4096 bytes`)

Công cụ `tools/repack_cch_topo_v2` chuyển đổi nguyên tử `data/cch_topo.bin` từ `v1` (`1.672,84 MiB`) sang `v2` (`1.876,01 MiB`, thêm sẵn lịch phân tầng DAG `level_offsets/level_arcs` để không phải dựng lại trên Heap lúc chạy) trong **`5,74 giây`**, bảo toàn `100%` mã băm `0x8ae7fc0093f83e27`:

| Phân vùng | Các mảng bên trong (mọi section đều bắt đầu tại bội số `4096 bytes`) | Dung lượng | Chính sách trang nhớ HĐH |
|:---|:---|---:|:---|
| **Header & Mục lục** | `CCHTopoHeaderV2` (`464 bytes`, 14 `SectionSlice` + `topo_checksum` lưu sẵn) | `4 KiB` | Đọc 1 lần lúc mở tệp (`O(1)` đối chiếu sidecar, không quét lại `530 MB`) |
| **Vùng Nóng (`Hot Query Region`)** | `coords_by_old_id` (`LatLonPair[n]` gộp `16 B/đỉnh`), `parent[n]`, `up_offsets[n+1]`, `up_head[m]`, `order[n]`, `rank[n]` | **`601 MiB`** | `adviseWillNeed` ngay lúc mở (`PrefetchVirtualMemory` / `POSIX_MADV_WILLNEED`) |
| **Vùng Lạnh (`Cold Region`)** | `level_offsets`, `level_arcs[m]`, `up_tail[m]`, `level[n]`, `down_offsets[n+1]`, `down_entries[m]`, `pre_tri_offsets[m+1]`, `pre_triangles[nt]` | **`1.274 MiB`** | `adviseSequential` trước khi customize; `releaseColdPages()` (`adviseDontNeed`) xả ngay sau khi customize xong |
| **Tệp tĩnh đi kèm (`mmap` chỉ-đọc)** | `snap_tree.bin` (`1.380 MiB`, nạp nóng `32 MiB` nút cha đầu tệp), `cch_arc_class.bin` (`101,6 MiB`), `cch_arc_restrictions.bin` (`67,7 MiB`), `scc_mask.bin` (`12,4 MiB`) | **`1.562 MiB`** | `0 byte` cấp phát Private Heap; nhân HĐH tự quản lý trang sạch `4 KB` |

---

## 2. Kết quả đo A/B: `ROUTING_USE_MMAP=0` (`fread v1`) vs `ROUTING_USE_MMAP=1` (`mmap v2`)

### 2.1. Thời gian khởi động & Mức tiêu thụ RAM qua các pha vận hành

| Chỉ số đo thực tế | `fread` (`v1` cũ) | `mmap` (`v2` Hot/Cold) | Chênh lệch / Hệ số cải thiện |
|:---|---:|---:|:---|
| Nạp `3,32 GB` tệp tĩnh bất biến (`topo` + 3 sidecars + `snap_tree`) | `4.879,22 ms` | **`442,82 ms`** | Nhanh gấp **`11,02×`** (đã gồm quét kiểm định hợp lệ `106 MB` mã loại đường + prefetch `633 MiB` vùng nóng) |
| Riêng bước mở `snap_tree.bin` (`1,38 GB` STR-Tree) | `1.622,37 ms` | **`2,59 ms`** | Nhanh gấp **`626×`** |
| Nạp trọn `CCHEngineContext` + `SnapTree` (gồm cả `852 MB` `cch_metric.bin` khả biến) | `5.914,22 ms` | **`776,26 ms`** | Nhanh gấp **`7,62×`** |
| **RAM vật lý (`WorkingSet` / `VmRSS`) ngay sau khởi động** | `4.290,54 MiB` | **`1.021,04 MiB`** | **Giảm `3.269,50 MiB` (`-3,19 GiB` / `-76,2%`)** |
| **Bộ nhớ cấp phát riêng (`PrivateHeap`) ngay sau khởi động** | `4.295,88 MiB` | **`923,94 MiB`** | **Giảm `3.371,94 MiB` (`-3,29 GiB` / `-78,5%`)** |
| **RAM sau Customize thời tiết (12 luồng P-core) + `releaseColdPages()`** | `5.341,75 MiB` WS / `5.519,11 MiB` Heap | **`2.705,20 MiB` WS / `2.147,19 MiB` Heap** | **Giảm `2.636,55 MiB` (`-2,57 GiB`) WS & `-3,29 GiB` Private Heap** |
| **RAM khi ghim nóng đủ 3 hồ sơ xe tải (`Box Truck`, `5-Axle Semi`, `Hazmat`) + xả trang lạnh** | `5.191,93 MiB` WS / `6.741,21 MiB` Heap | **`3.983,10 MiB` WS / `3.369,29 MiB` Heap** | **Giảm `1.208,83 MiB` WS & giảm đúng `50,0%` (`-3,29 GiB`) Private Heap** |
| **Đỉnh RAM vật lý (`PeakWorkingSet`) suốt bài đo tải nặng** | `6.192,38 MiB` | **`5.204,50 MiB`** | **Giảm `987,88 MiB` (`~1,0 GiB`)**, chạy dư dả trong trần `mem_limit: 6g` của Docker |

### 2.3. Số đo thực tế bên trong Linux Docker Container (`routing_api`, trần cứng `mem_limit: 6g`)

Đo trực tiếp qua `docker stats` và `/proc/1/status` trên container `routing_api` (`python:3.10-slim`, GCC 14.2 `-O3 -flto`, `POSIX_MADV_WILLNEED` + `MADV_DONTNEED`):

| Trạng thái vận hành thực tế của `routing_api` | `docker stats` (`MEM USAGE / LIMIT`) | `RssAnon` (Heap riêng) | `RssFile` (Trang `mmap` giữ trên RAM) | Đối chiếu với trước Phase 7.5 (`6,29 – 6,62 GiB`) |
|:---|---:|---:|---:|:---|
| Vừa khởi động xong Uvicorn + mở `3,44 GB` tệp `.bin` | **`1,693 GiB / 6 GiB`** (`28,2%`) | `~1,0 GiB` | `~697 MiB` | Giảm hơn **`3,1 GiB`** ngay lúc mở cổng HTTP |
| Đã nạp ấm xong cả **3 hồ sơ xe tải** ở nền (`_bg_prewarm_fleet`) + hoãn customize chu kỳ đầu (`deferred_no_active_sessions`) | **`2,492 GiB / 6 GiB`** (`41,5%`) | `2.517,9 MiB` | **`696,9 MiB`** *(chỉ giữ Vùng Nóng + `32 MiB` gốc `SnapTree`)* | Giảm **`~3,8 GiB`** khi server sẵn sàng phục vụ đội xe |
| Sau khi đánh thức **`Lazy Dirty Sync`** (customize 12 luồng `metric_version = 2` + xả `MADV_DONTNEED`) và chạy hết `test_matrix_api.py` (gồm cả ma trận **`1.000 × 1.000`** + mở rộng `1.000 → 1.002`) | **`4,064 GiB / 6 GiB`** (`67,7%`) | `4.061,9 MiB` | **`803,1 MiB`** *(đã xả hơn `2,6 GiB` trang lạnh `.bin`)* | **Giảm `2,23 – 2,56 GiB` RAM container**, dư gần `2 GiB` dưới trần `6 GiB` |

### 2.4. Tinh chỉnh thực chiến trên Docker Desktop WSL2 (`9p` Bind-Mount): Tắt `MADV_DONTNEED` cưỡng bức & Làm ấm Thời tiết Nền

Khi thử nghiệm trực tiếp ca nặng **200 đơn / 53 điểm dừng / 12 xe (`wa_stress_200_orders.xlsx`, ngân sách solver `15s`)** trên Docker Desktop Windows (`./data:/app/data` mount qua cầu mạng ảo `9p` của WSL2), phát hiện hai điểm nghẽn nối tiếp ở lần bấm **Run** đầu tiên:
1. Hoãn thời tiết lúc `0` phiên mở (`deferred_no_active_sessions`) làm `_bg_prewarm_fleet` nạp ấm 3 xe trên `version = 1` cũ, đẩy toàn bộ `1 + 3` lượt customize (`~33s`) sang luồng bấm Run đầu tiên của người dùng.
2. Gọi `MADV_DONTNEED` xả Vùng Lạnh trên ổ mount `9p` làm bước dò chứng nhân `findCompactWitness` của 3 ma trận xe đầu tiên dính hàng chục nghìn Page Fault `4 KB` qua cầu `9p` (`24,8s` thay vì `~8,2s`).

Sau khi đặt mặc định `ROUTING_EVICT_COLD_PAGES=0` (giữ trang `cch_topo.bin` v2 trong Linux Page Cache sạch `RssFile`, chỉ bật `=1` trên VPS thiếu RAM chạy `ext4` gốc) và tắt `hibernate_when_idle` khi bật `PREWARM_FLEET_PROFILES=1`:

| Bước thực thi (`POST /vrp/plan/day-start`, 200 đơn, `15s` ALNS) | Trước tinh chỉnh (`MADV_DONTNEED` trên `9p` + hoãn boot) | Sau tinh chỉnh (`ROUTING_EVICT_COLD_PAGES=0` + warm `v2`) | Lượt bấm **Rerun** ngay sau đó |
|:---|---:|---:|---:|
| Chờ đồng bộ thời tiết trước `map_prof_0` | `~33.000 ms` | **`~150 ms`** *(đã làm ấm sẵn ở nền)* | **`0 ms`** |
| Đọc XLSX + Snap `53` điểm (`SnapTree mmap`) | `470,7 ms` | **`378,3 ms`** (`80 + 298 ms`) | **`80,0 ms`** (`67,6 + 12,4 ms`) |
| Tính ma trận 4 kênh 3 loại xe (`TRUCK_3T`, `TRUCK_8T_HAZ`, `VAN_REEFER`) | `24.793,9 ms` (`10,2 + 9,4 + 5,2s`) | **`8.232,0 ms`** (`3,1 + 2,6 + 2,5s`, nhanh hơn cả `8,8s` `fread` cũ) | **`4,6 ms`** (`1,3 + 1,1 + 2,2 ms`) |
| Bộ giải ALNS PDPTW (`time_limit_s = 15s`) | `15.230,3 ms` | **`15.245,3 ms`** | **`15.271,9 ms`** |
| **Tổng thời gian phản hồi HTTP E2E** | **`~73,5 giây`** | **`24,02 giây`** *(nhanh hơn **`3,06×`**, cắt `~49,5s`)* | **`15,46 giây`** *(chỉ chênh `0,19s` ngoài solver)* |
| **Mức RAM `docker stats` sau khi giải xong 200 đơn** | `4,28 GiB` | **`3,92 GiB / 6,64 GiB`** (`59,0%`) | **`3,92 GiB / 6,64 GiB`** *(vẫn thấp hơn `2,4 – 2,7 GiB` so với `6,3 – 6,6 GiB` cũ)* |

### 2.2. Tốc độ truy vấn & Kiểm chứng khớp tuyệt đối từng bit (`FNV-1a 64-bit Digest`)

Mọi phép đo dưới chế độ `mmap v2` đều chạy trực tiếp trên tệp ánh xạ (kể cả hai bài kiểm tra ma trận 4 kênh và định tuyến xe đầu kéo chạy **ngay sau khi đã gọi `releaseColdPages()`** để ép hàm `findCompactWitness` đọc lại trang `4 KB` vùng lạnh theo nhu cầu):

| Tác vụ truy vấn trên bản đồ Washington | `fread` (`v1`) | `mmap` (`v2`) | Mã băm kết quả `fread` | Mã băm kết quả `mmap` | Kết luận sai số |
|:---|---:|---:|:---|:---|:---|
| `10.000` điểm GPS ngẫu nhiên (`60%` Puget Sound, `40%` toàn bang, cache rỗng) | `P50 = 0,02 ms`<br>`P95 = 0,08 ms`<br>`P99 = 0,18 ms` | `P50 = 0,10 ms`<br>`P95 = 0,77 ms`<br>`P99 = 1,67 ms` *(chạm trang lá lạnh lần đầu)* | `0x18fd6ef43f77c127` | `0x18fd6ef43f77c127` | **Khớp 100% (`0` lệch)** |
| `200` tuyến CCH điểm–điểm xuyên bang | `P50 = 14,54 ms`<br>`P95 = 22,39 ms`<br>`P99 = 28,96 ms` | `P50 = 17,05 ms`<br>`P95 = 29,73 ms`<br>`P99 = 31,10 ms` | `0x7d5af6950c940375` | `0x7d5af6950c940375` | **Khớp 100% (`0` lệch)** |
| Customize thời tiết `53,28M` cung (`12` luồng P-core) | `9.980,67 ms` | `10.330,20 ms` *(gồm nạp tuần tự trang lạnh từ NVMe)* | `metric_version = 2` | `metric_version = 2` | **Khớp 100% từng `0,1 s`** |
| Ma trận `40 × 40` (`1.600` cặp) 4 kênh xe đầu kéo 5 trục *(sau khi xả vùng lạnh)* | `3.689,86 ms` | **`3.351,48 ms`** *(nhanh hơn `9,2%` nhờ gộp `LatLonPair` 16B)* | `0xd83202c4aebcd2e5` | `0xd83202c4aebcd2e5` | **Khớp 100% cả 4 kênh** |
| `40` tuyến chi phí tổng quát xe đầu kéo 5 trục *(sau khi xả vùng lạnh)* | `P50 = 11,75 ms`<br>`P95 = 20,47 ms`<br>`P99 = 20,88 ms` | **`P50 = 9,89 ms`**<br>`P95 = 20,98 ms`<br>`P99 = 33,15 ms` | `0x69d4b9d53e9f742b` | `0x69d4b9d53e9f742b` | **Khớp 100% phí & giờ** |

---

## 3. Hiệu quả Cổng Thời tiết Hành lang (`Active-Corridor + Lazy Dirty Sync`)

Kiểm chứng qua bộ test chuyên biệt `tests/test_active_corridor_weather_gate.py` và `tests/test_phase7_service.py` (`13 / 13 PASSED`):

- **Cắt `100%` lượt chạy C++ Customize khi mưa bão nằm ngoài hành lang xe chạy hoặc khi server đang rảnh (`0` phiên mở):** Thay vì tốn `~5–10 giây` chạy 12 luồng C++ cho cơn bão ở Spokane trong lúc đội xe chỉ chạy quanh trục Seattle–Tacoma, cổng đánh dấu `cch_lazy_dirty = True` và `dirty_cell_mask` trong **`< 1 ms`** (`gate_reason = "deferred_outside_corridor"`).
- **Không bỏ sót ô trung chuyển không có điểm dừng:** Khi xe chạy xuyên từ Seattle xuống Olympia qua Tacoma mà không ghé dừng tại Tacoma, bộ lấy mẫu hình học `Polyline5` + vành đai `halo = 2 ô` (`~22 km`) tự động đưa Tacoma vào `active_cell_mask` (`2,8 KB` mảng phẳng `bool[2844]`), kích hoạt customize ngay khi mưa lớn tại Tacoma vượt ngưỡng `2%`.
- **Cam kết `0` sai số đường vùng xa nhờ `Lazy Dirty Sync`:** Ngay khi có truy vấn `/route/coords`, `/route/matrix` hoặc tệp đơn VRP mới có hộp bao giao với `dirty_cell_mask`, chốt `ensure_fresh_for_coords` tự động đẩy mảng hệ số đang chờ xuống C++ Customize đúng 1 lần trước khi tính đường, trả về thời gian di chuyển khớp `100%` với chế độ customize toàn bang tức thời.
