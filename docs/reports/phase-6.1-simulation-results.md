# Phase 6.1-C — Kết quả Thực nghiệm Điều phối Cuốn chiếu (Kịch bản D0–D3)

> **Bộ dữ liệu kiểm thử:** `wa_stress_200_orders.xlsx` (200 đơn Pickup–Delivery tại bang Washington, chạy qua script `tests/sim/run_sim_d0_d3.py`).

---

## 1. Kiểm tra bất biến đóng băng lộ trình (`D0`)

- **Số lần vi phạm tiền tố đóng băng 30 phút (`frozen_prefix_len`):** **`0`** (Đạt tuyệt đối).
- **Độ ổn định khi thời tiết chưa đổi:** Độ trượt ETA tối đa `0,0 phút`, giữ nguyên `201 / 201` đơn phục vụ xuyên suốt các nhịp đồng hồ cuốn chiếu.

---

## 2. So sánh các chiến lược giải đầu ngày (`D1–D2`, 200 đơn)

| Chiến lược giải | Thời gian chạy (s) | Số xe huy động | Đơn phục vụ | Chi phí cố định ($) | Chi phí di chuyển ($) | Tổng chi phí ($) |
|:---|---:|---:|---:|---:|---:|---:|
| Tham lam thuần (`Greedy`, `alns = 0`) | `0,44 s` | `18` xe | `199 / 200` | `3.395,00` | `24.345,51` | `28.490,51` |
| `k-Regret` + Tìm kiếm cục bộ ngắn (`5 s`) | `5,56 s` | `16` xe | `200 / 200` | `2.755,00` | `17.589,12` | `20.344,12` |
| **Hybrid Multi-Start (`15 s`, 4 luồng)** | **`15,63 s`** | **`16` xe** | **`200 / 200`** | **`2.755,00`** | **`17.043,46`** | **`19.798,46`** |

- So với chiến lược tham lam, bộ giải Hybrid phục vụ đủ 100% đơn, cắt giảm được **2 đầu xe mở ca** và giảm **30,5% tổng chi phí**.

---

## 3. Lựa chọn tham số điều phối trong ngày (`D3`)

Quét tổ hợp thời gian chờ thử lại hàng đợi hoãn (`time_to_wait_min` $\in \{10, 15, 20\}$ phút) và số vòng lặp ALNS mỗi nhịp (`tick_iters` $\in \{60, 140\}$):

| `time_to_wait_min` | `tick_iters` | Đơn phục vụ | Đơn hoãn được vớt lại | Tổng chi phí ($) |
|---:|---:|---:|---:|---:|
| `10` | `60` | `202 / 202` | `1` | `20.274,18` |
| **`10`** | **`140`** | **`202 / 202`** | **`1`** | **`19.635,89`** |
| `15` | `140` | `202 / 202` | `1` | `19.635,89` |
| `20` | `140` | `202 / 202` | `1` | `19.635,89` |

- **Cấu hình chọn mặc định:** `time_to_wait_min = 10 phút`, `tick_iters = 140`, `freeze_horizon_min = 30 phút`.
