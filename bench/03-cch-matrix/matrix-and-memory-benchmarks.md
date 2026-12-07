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

| Hạng mục bộ nhớ / độ trễ | Cách làm cũ / ngây thơ | Thiết kế hiện hành trên RAM | Kết quả thực đo |
|:---|---:|---:|:---|
| Lưu bản đồ chi phí cho `K = 3` hồ sơ xe chủ lực | `3 × 813 MiB = 2,38 GiB` RAM hoặc ghi nháp đĩa `/tmp` (`~75 s` cho 3 file trên WSL2, đọng `8,8 GB`) | `CCHCompactProfileMetric` chỉ giữ `mu, md` (`406,5 MiB`/hồ sơ) + bể RAM `Aging-LFU` 3 khe ghim nóng + 1 `Scratch Slot` + làm ấm nền khi bật container | `3 × 406,5 MiB = 1,19 GiB` RAM, **`0 byte`** ghi đĩa `/tmp`, `0 ms` nạp lại luật khi trúng cache |
| Giải nén 4 kênh phụ (`time_s`, `dist_m`, `toll_cents`, `energy_dm`) cho ma trận mới | Quét giải nén trước toàn tập tổ tiên (`129,36 s`) hoặc `unordered_map` 250k bị tràn cung lá (`22,4 s`) | Bảng băm phẳng `FlatAuxArcCache` (`524.288` ô = `10 MiB`/loại xe) ghim 2 mức: 100% cung thắng cuộc `pred_arc` + cung trục `level ≥ 16` + song song 8 luồng | Lần mở khung đầu sau boot (53 điểm): **`~8,8 s`** tổng 3 xe; tải file 120 đơn / 30 điểm mới tiếp theo: **`~255 ms`** tổng 3 xe (`~85 ms/xe`); bấm **Rerun** 53 điểm (trúng LRU ma trận phiên): **`3,5 – 4,0 ms`** tổng 3 xe |
| Vùng nhớ trạng thái đỉnh khi quét vết & vẽ lộ trình batch | Mảng dày `NodeState` `261 MiB`/luồng + `CCHQueryWorkspace` `199 MiB`/luồng (`8 × 199 MiB = 1,55 GiB` gây OOM khi `/geometry-batch`) | Bảng băm phẳng thế hệ `CompactTraceStateMap` (`448 KB`/luồng), `CompactETreeMap` (`256 KB`/luồng) & `CompactBackendETreeMap` (`512 KB`/luồng) | **`~3,5 – 4,0 MB`** tổng cho 8 luồng song song (triệt tiêu hoàn toàn đỉnh `1,55 GiB` OOM) |
| Mở rộng đơn động trong ngày (`expandCCHMatrixForProfile`, `+2` điểm qua đủ 3 loại xe trên bộ 53 điểm) | Tính lại toàn bộ 3 ma trận `(N+2) × (N+2)` | Tái dùng `fwd_traces` & `bwd_traces` 4 kênh đã lưu của từng loại xe, chỉ leo cây khử cho 2 điểm mới | **`836,5 ms`** trọn vòng HTTP + chèn tuyến (đơn được nhận ngay) |
| **Tổng RAM container `routing_api` khi giữ nóng 3 loại xe & chạy hết 13 bộ test E2E** | *Tràn > 7,62 GiB (`OOMKilled`)* | **`6,29 – 6,62 GiB / 7,621 GiB`** | Dư **~1,0 – 1,3 GiB** dưới trần Docker 8 GB |
