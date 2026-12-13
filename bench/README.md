# Hồ sơ Đo đạc Hiệu năng (`bench/`)

Thư mục tổng hợp toàn bộ kết quả đo hiệu năng qua từng giai đoạn phát triển (hợp nhất từ thư mục `BenchmarkResult/` cũ và các số liệu thực nghiệm trong `docs/reports/phase-*.md`).

> **Nguyên tắc ghi nhận:** Mọi con số dưới đây đều kèm điều kiện đo cụ thể (bản đồ nào, bao nhiêu luồng, đo trong C++ thuần hay qua HTTP E2E). Không trộn số đo trên bản đồ Hà Nội cũ (~1,85M đỉnh) với bản đồ bang Washington (~13,04M đỉnh).

---

## Cấu trúc thư mục

| Thư mục con | Nội dung chính |
|:---|:---|
| [`01-legacy-hanoi-ch/`](./01-legacy-hanoi-ch/hanoi-ch-v1-to-v3.md) | Số đo lịch sử V1 → V3 trên bản đồ Hà Nội (`hanoi_ch.bin`, ~1,85M đỉnh): sửa BFS STR-Tree và cấp phát lại workspace. |
| [`02-cch-engine/`](./02-cch-engine/cch-washington-benchmarks.md) | Tiền xử lý CCH toàn bang Washington (`13,04M` đỉnh, `53,28M` cung), song song hóa customization, hoán đổi RCU không khóa, Batch C++ và tối ưu payload Polyline5. |
| [`03-cch-matrix/`](./03-cch-matrix/matrix-and-memory-benchmarks.md) | Ma trận nhiều-nhiều Bucket-CCH, mở rộng tăng dần `(N+m) × (N+m)`, giải nén kênh phụ thưa `< 10 MB` và kiểm soát đỉnh RAM Docker `< 7,0 GiB`. |
| [`04-vrp-pdptw/`](./04-vrp-pdptw/pdptw-solver-benchmarks.md) | Kiểm chứng `O(1)` `SegDesc`, tốc độ chèn đơn khẩn `insertOrdersFast`, giải đầu ngày 200–300 đơn, gom lô hình học `/geometry-batch`. |
| [`05-weather-ml/`](./05-weather-ml/phase7-ml-and-interpolation.md) | Độ chính xác & tốc độ suy luận LightGBM `alpha`, nội suy thời tiết `knn_ridge` trên 2.292 ô có đường, độ bền 96 chu kỳ thời tiết trực tuyến. |
| [`06-mmap-and-corridor/`](./06-mmap-and-corridor/phase75-mmap-ab-benchmarks.md) | Đối chứng A/B `fread v1` vs `mmap v2` tách Vùng Nóng/Lạnh `4 KB` trên bản đồ Washington (`13,04M` đỉnh) và cổng thời tiết hành lang `Active-Corridor + Lazy Dirty Sync`. |
| [`load/`](./load/locust-http-stress.md) | Kết quả chịu tải HTTP với Locust (`locust_benchmark.png`) và lưu ý giới hạn phạm vi bài đo. |

---

## Bảng tóm tắt các mốc cải thiện tiêu biểu

| Hạng mục | Trước tối ưu | Sau tối ưu | Hệ số cải thiện | Điều kiện đo |
|:---|---:|---:|---:|:---|
| Snap tọa độ GPS (Hà Nội V1 → V2) | `2.364,07 ms` | `2,55 ms` | **~927×** | Sửa duyệt STR-Tree sang Best-First Search có cắt tỉa BBox |
| Snap GPS có Sharded LRU Cache | `2,205 ms` (miss) | `0,006 ms` (hit) | **~367×** | Cache 16 shard, khóa tọa độ làm tròn `1e-5` độ |
| Tìm đường CH Hà Nội (V2 → V3) | `8,88 ms` | `0,113 ms` | **~78×** | Giữ lại `QueryWorkspace` + xóa theo danh sách `touched` |
| Customize 53,28M cung CCH Washington | `22,42 s` (1 luồng) | `4,94 s` (12 worker) | **4,54×** | Chia tầng DAG + rào chắn `atomic` spin-yield thay `condvar` |
| HTTP E2E tuyến xuyên bang 818 km | `64,58–72,86 ms` (`212,9 KB`) | `14,52 ms` (`19,4 KB`) | **4,4–5,0×** | Đổi JSON tọa độ thô sang `Polyline5` C++ + Nginx `gzip` + `keepalive` |
| Batch C++ 640 truy vấn (`route_batch_cch`) | `25,01 ms` (1 luồng) | `7,96 ms` (4 luồng) | **3,14×** | Nhả GIL, Singleflight gộp trùng, sắp xếp theo ô nguồn |
| Mở rộng ma trận `1.000 → 1.002` điểm | `~3.648 ms` (tính lại) | `124,5 ms` (`expand`) | **~29×** (tổng) / **~64×** (nguồn) | Giữ lại `fwd_traces` & `bwd_traces`, chỉ duyệt 2 điểm mới |
| Tải hình học 12 xe sau đổi tuyến bão | `~1.412 ms` (12 GET lẻ) | `~550 ms` (warm) / `914 ms` (cold) | **1,5–2,5×** | Gộp 1 gọi `/geometry-batch` + Redis `MGET` + `route_batch_cch` |
| Sai số MAE dự báo `alpha` cao tốc (`test`) | `0,1354` (bảng Phase 5) | `0,1018` (LightGBM v1) | **Giảm 24,8% sai số** | `105.904` dòng cảm biến WSDOT nửa cuối năm 2025 |
| Nội suy thời tiết ngoài lưới `0,4°` (giờ mưa) | `0,04091` (`knn_idw`) | `0,02420` (`knn_ridge`) | **Giảm 40,8% sai số** | `423.216` mẫu kiểm tra độc lập tháng 12/2025 |
| Nạp `3,32 GB` tệp đồ thị tĩnh lúc khởi động | `4.879,22 ms` (`fread`) | `442,82 ms` (`mmap v2`) | **11,02×** (riêng `SnapTree`: **626×**) | `cch_topo.bin` v2 + 3 sidecars + `snap_tree.bin` trên Washington |
| Bộ nhớ Heap & RAM vật lý sau khởi động | `4.295,88 MiB` Heap / `4.290,54 MiB` WS | `923,94 MiB` Heap / `1.021,04 MiB` WS | **Giảm 3,29 GiB Heap (-78,5%)** | Giữ nóng `601 MiB` Hot Region; khi nạp đủ 3 hồ sơ xe tải giảm `50,0%` Private Heap (`6,74 → 3,37 GiB`) |
