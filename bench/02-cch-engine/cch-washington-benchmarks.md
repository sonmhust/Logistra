# Benchmark Lõi Định tuyến CCH Toàn Bang Washington (`02-cch-engine`)

> **Nguồn trích xuất:** `docs/reports/phase-2.md`, `phase-3.md`, `phase-4.md`, `phase-7-integration.md`, `phase-7-generalized-cost.md`.
> **Bối cảnh dữ liệu:** Bản đồ OSM toàn bang Washington (`washington-261127.osm.pbf`): **13.041.430 đỉnh**, **26.974.315 cạnh có hướng**, **445.837 POIs**.

---

## 1. Thời gian tiền xử lý Offline & Dung lượng tệp nhị phân

| Bước tiền xử lý (`cch_parser`) | Thời gian thực thi | Đầu ra / Thông số cấu trúc |
|:---|---:|:---|
| Đọc OSM 2-pass + nạp SQLite FTS5 | `8,59 s` | `database.sqlite` (`61,86 MB`, 445.837 POIs) |
| Dựng đồ thị cơ sở | `3,40 s` | `20.181.287` cung gốc ô tô có hướng |
| Dựng cây không gian phẳng STR-Tree | `8,59 s` | `snap_tree.bin` (`1,38 GB`, `28.772.606` nút cây) |
| Tính thứ tự Nested Dissection (Inertial Bisection) | `38,09 s` | `validateCCHOrder == YES` |
| Dựng Topology CCH + Hybrid Lower Triangles (`L_thresh = 16`) | `7,59 s` | `cch_topo.bin` (`1,75 GB`, `53.283.262` cung CCH, `max_level = 3.395`, `20.846.965` tam giác lưu sẵn) |
| Basic Customization lần đầu (1 luồng, `MODE_CAR`) | `22,42 s` | `cch_metric.bin` (`852,53 MB`) |
| **Tổng pipeline tiền xử lý cốt lõi** | **`113,71 s`** | — |
| Sinh sidecar loại đường `cch_arc_class.bin` (Phase 7.3) | `~10 s` | `101,6 MB`, checksum FNV-1a khớp 53,28M cung |
| Sinh sidecar cấm tải & trạm thu phí `cch_arc_restrictions.bin` (Phase 7.4) | `51,28 s` | `3.817.715` bản ghi hạn chế/cổng WSDOT, `0` sai lệch đỉnh/trọng số |

---

## 2. Thời gian Customize 53,28 triệu cung CCH (Cập nhật trọng số động)

| Phiên bản cài đặt | Số luồng | Thời gian đo | Ghi chú kỹ thuật |
|:---|---:|---:|:---|
| `customizeBasic` tuần tự (Phase 2) | 1 luồng | `22.420 ms` | Duyệt tuần tự từng cung theo thứ tự rank |
| `customizeBasicParallel` + `mutex/condvar` (Phase 3 / 7.3) | 4 luồng | `7.108–7.711 ms` | Chia theo level DAG, đồng bộ qua `2.700+` lần gọi futex `notify_all/wait` |
| `customizeBasicParallel` + `atomic` spin-yield + `OrigWeatherArc` | 12 worker | **`4.943 ms`** | Bỏ futex syscall; pha gán lại cạnh gốc giảm từ `824,9 ms` xuống **`64,7 ms`** |

---

## 3. Truy vấn Điểm–Điểm, Song song hóa Batch & Tối ưu Payload

### 3.1. C++ Batch song song (`test_phase4_batch`, 640 truy vấn)
- **1 luồng:** `25,01 ms`
- **4 luồng (nhả GIL + Singleflight + gom ô nguồn):** **`7,96 ms`** (`~12,4 µs`/truy vấn, tăng tốc **3,14×**).

### 3.2. Độ trễ HTTP End-to-End trước và sau tối ưu khâu truyền tải (Washington 13,04M đỉnh)

| Cấu hình truyền tải | Snap GPS | Tìm đường C++ | Serialize + Mạng | Tổng HTTP E2E | Kích thước phản hồi |
|:---|---:|---:|---:|---:|---:|
| JSON mảng tọa độ thô (`format=legacy`, tuyến dài 818 km / 7.847 điểm) | `0,009–0,079 ms` | `11,09–11,54 ms` | `~53–60 ms` | `64,58–72,86 ms` | `212,9 KB` |
| **`Polyline5` tại C++ + Nginx `gzip` + `keepalive`** (tuyến dài 818 km) | **`0,008 ms`** (warm) | **`10,92 ms`** | **`~3,6 ms`** (`serialize 0,094 ms`) | **`14,52 ms`** | **`19,4 KB`** (-91%) |
| **`Polyline5` tại C++ + Nginx `gzip` + `keepalive`** (nội đô 1,9 km) | `0,008 ms` | **`0,82 ms`** | `~2,3 ms` | **`3,20 ms`** | `< 2 KB` |

### 3.3. Độ trễ truy vấn ngay trong lúc CCH đang tính lại trọng số nền (`MetricStore` RCU)
- **Stress test C++ thuần (Phase 3):** 6 luồng đọc + 1 luồng `publish()` mỗi 10 ms → **536.599 truy vấn**, **0 sai lệch** so với Dijkstra Teacher, **0 crash**.
- **Chạy thật qua Docker Nginx → FastAPI → C++ (Phase 7.3):** **16.842** request `/route/coords` (**15.802** request rơi đúng lúc C++ đang customize 53,28M cung) → **0 lỗi**, **P50 = `26,44 ms`**, **P95 = `45,87 ms`**, **Max = `98,14 ms`**.
