# Benchmark Ma trận Nhiều–Nhiều CCH & Kiểm soát Bộ nhớ (`03-cch-matrix`)

> **Nguồn trích xuất:** `docs/reports/phase-6.1.md`, `OptimizationTechnique.md`, `docs/reports/phase-7-generalized-cost.md`.
> **Bối cảnh dữ liệu:** Container `routing_api` chạy trên bản đồ bang Washington (`13.041.430` đỉnh, `53.283.262` cung CCH) trong giới hạn **8 GB RAM** của Docker Desktop (`7,621 GiB` khả dụng).

---

## 1. Tốc độ tính ma trận 2 kênh (`time_s`, `dist_m`) & Mở rộng tăng dần `(N+m) × (N+m)`

| Kịch bản truy vấn (`POST /route/matrix`) | Số cặp `(i, j)` | Thời gian C++ thuần | Tổng thời gian HTTP | Độ chính xác đối chứng `/route/coords` |
|:---|---:|---:|---:|:---|
| Ma trận `200 × 200` | `40.000` | `755,8 ms` | `863,0 ms` | `max_time_diff = 0,00 s`, `max_dist_diff = 1,92 m` |
| Ma trận `1.000 × 1.000` | `1.000.000` | `3.648,6 ms` | `6.263,3 ms` | Khớp 100% tính khả thi (`reachable`) |
| Mở rộng động `1.000 → 1.002` (+2 điểm dừng mới trong ngày) | `+4.004` ô mới | **`124,5 ms`** | `< 200 ms` | Nhanh hơn **~29×** tổng thể (~**64×** phần duyệt nguồn) nhờ giữ lại `fwd_traces` & `bwd_traces` |

---

## 2. Tối ưu RAM cho Ma trận Đa Kênh & Đa Hồ sơ Xe (Phase 7 — Giai đoạn 4)

Khi nâng cấp lên bài toán chi phí tổng quát, mỗi hồ sơ xe (`van_light`, `box_truck`, `heavy_semi`) có trọng số chọn đường riêng và cần giải nén 4 kênh (`cost`, `time_s`, `dist_m`, `energy_dist_m`, `toll_usd`). Nếu giữ nhiều bản sao dày trên 53,28M cung sẽ vượt trần 8 GB RAM ngay lập tức:

| Hạng mục bộ nhớ | Cách làm ngây thơ (Dense) | Thiết kế thực tế đã triển khai | RAM tiết kiệm / Đỉnh thực đo |
|:---|---:|---:|:---|
| Lưu mảng `CCHMetric` cho `K = 3` hồ sơ xe + thời tiết | `5 × 852 MB = 4,26 GB` | Dùng chung bể tối đa **2 bản động** (`metric_pool` + `profile_staging_metric` hoán đổi qua `use_count() == 1`) + cache LRU đĩa `/tmp/cch_prof_cache` (`POSIX_FADV_DONTNEED`) | Giảm **~2,55 GB** RAM thường trực |
| Giải nén kênh phụ (`time_s`, `dist_m`, `toll_cents`, `energy_dm`) trong `computeCCHMatrixForProfile` | `426 MB` mảng dày toàn bang | Bảng băm thưa `AuxArcVal` chỉ tính trên tập nút tổ tiên `anc_set` của `N` điểm dừng (~vài nghìn nút) | Tốn **`< 10 MB`** RAM tạm (giảm **> 415 MB**) |
| Mảng trạng thái đỉnh `NodeState` (`20 bytes × 13,04M đỉnh = 261 MB/luồng`) | 4 luồng × 261 MB = `1,04 GB` | Giới hạn `g_state_pool` còn 1 bản đệm tái sử dụng và khóa 1–2 worker quét vết khi `N > 1M` | Giảm **~780 MB** đỉnh cấp phát |
| **Tổng RAM container `routing_api` sau chuỗi 29 test E2E + đổi thời tiết** | *Tràn > 7,62 GiB (`OOMKilled`)* | **`6,471 GiB / 7,621 GiB`** | Dư **~1,15 GiB** an toàn |
