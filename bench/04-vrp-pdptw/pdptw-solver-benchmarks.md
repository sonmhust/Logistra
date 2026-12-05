# Benchmark Bộ giải Điều phối PDPTW Hybrid (`04-vrp-pdptw`)

> **Nguồn trích xuất:** `docs/reports/phase-6.1-simulation-results.md`, `OptimizationTechnique.md`, kết quả chạy `./build_linux/test_vrp_solver` và `./build_linux/test_phase7_generalized_cost`.

---

## 1. Kiểm chứng Toán học `O(1)` `SegDesc` & Khoảng cách Nghiệm

| Bài kiểm chứng | Quy mô phép thử | Kết quả ghi nhận |
|:---|---:|:---|
| Đối chiếu `SegDesc O(1)` với `NaiveRouteChecker O(N)` (Phase 6.1-B) | `10.000` phép chèn ngẫu nhiên | **Khớp `10.000 / 10.000`** (cả tính khả thi lẫn chi phí) |
| Đối chiếu `SegDesc O(1)` có nhiên liệu phụ thuộc tải trọng + khử trùng `dock_fee` (Phase 7.4) | `1.000` phép thử ngẫu nhiên | **Khớp `1.000 / 1.000`** (`|Δcost| < 1e-6` so với `naiveEvaluateRoute`) |
| Đối chiếu nghiệm Hybrid ALNS với nghiệm vét cạn chính xác (Exact Brute-Force) | Bộ test nhỏ có nghiệm tối ưu toàn cục | `Exact = 316,793` vs `Hybrid = 316,793` (**gap = `0,00%`**) |

---

## 2. Tốc độ Giải C++ (`test_vrp_solver` trên Linux Release)

| Tác vụ | Quy mô | Thời gian thực thi | Kết quả chất lượng |
|:---|---:|---:|:---|
| Chèn nhanh trong ngày (`insertOrdersFast`) | `20` đơn mới vào đội xe đang chạy | **`40,82 ms`** (~`2,0 ms`/đơn) | Giữ nguyên thứ tự các điểm đã có, tôn trọng vùng khóa 30 phút |
| Lập lịch đầu ngày (`solvePdptwHybrid`) | `300` đơn Pickup–Delivery (600 điểm dừng) | **`10.673,7 ms`** (~`10,7 s`) | `unserved = 0`, `total_cost = 6.588,01` |

---

## 3. So sánh Chiến lược Điều phối trên Bộ 200 Đơn Thực tế (`wa_stress_200_orders.xlsx`)

| Chiến lược giải | Thời gian (s) | Số xe dùng | Đơn phục vụ | Chi phí cố định ($) | Chi phí di chuyển ($) | Tổng chi phí ($) |
|:---|---:|---:|---:|---:|---:|---:|
| Tham lam thuần (`Greedy`, `alns = 0`) | `0,44 s` | `18` xe | `199 / 200` | `3.395,00` | `24.345,51` | `28.490,51` |
| `k-Regret` + Local Search ngắn (`5s`) | `5,56 s` | `16` xe | `200 / 200` | `2.755,00` | `17.589,12` | `20.344,12` |
| **Hybrid Multi-Start (4 luồng, `15s`)** | **`15,63 s`** | **`16` xe** | **`200 / 200`** | **`2.755,00`** | **`17.043,46`** | **`19.798,46`** (-30,5% so với Greedy) |

- **Quét tham số điều phối trong ngày (D3):** Chọn cấu hình `time_to_wait_min = 10 phút`, `tick_iters = 140`, `freeze_horizon_min = 30 phút` đạt `202 / 202` đơn phục vụ, `0` vi phạm vùng đóng băng (`Frozen-prefix violations = 0`), tổng chi phí `19.635,89 USD`.

---

## 4. Tối ưu Tải Hình học Lộ trình Đội xe (`/geometry-batch`)

| Phương thức lấy Polyline cho 12 xe sau đổi tuyến | Độ trễ đo được | Ghi chú |
|:---|---:|:---|
| 12 request `GET /geometry` rời rạc từ trình duyệt | `~1.412 ms` | Nghẽn giới hạn 6 kết nối đồng thời HTTP/1.1 + chạy tuần tự từng chặng |
| **1 request `POST /geometry-batch` + Redis `MGET` + C++ `route_batch_cch`** | **`~550 ms`** (warm) / **`914 ms`** (cold) | Nhả GIL, mã hóa `Polyline5` trực tiếp trong C++ đa luồng |
