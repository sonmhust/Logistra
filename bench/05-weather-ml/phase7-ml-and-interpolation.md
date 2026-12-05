# Benchmark Mô hình LightGBM `alpha` & Nội suy Thời tiết (`05-weather-ml`)

> **Nguồn trích xuất:** `docs/reports/phase-7-data.md`, `phase-7-model.md`, `phase-7-integration.md`, `models/phase7/stage3_verification_metrics.json`.

---

## 1. Độ chính xác Dự báo Hệ số Thời gian Di chuyển `alpha` (Tập `test` độc lập: 07/2025 – 12/2025)

- **Dữ liệu huấn luyện (`train + valid`):** `535.694` dòng (năm 2024 + nửa đầu 2025).
- **Dữ liệu kiểm tra (`test`, chỉ chấm 1 lần):** `180.993` dòng, trong đó **`105.904` dòng cao tốc đo thật (`measured`)** từ vòng từ WSDOT là thước đo chính.

| Nhóm dữ liệu / Khung giờ | Số dòng `test` | LightGBM v1 (29 cây) | B1 (Bảng Phase 5) | B2 (Lịch sử theo giờ) | B3 (Lịch sử × P5) | Mức cải thiện so với B1 |
|:---|---:|---:|---:|---:|---:|---:|
| **Cao tốc đo thật (`measured`) — Toàn bộ** | `105.904` | **`0,1018`** (7,91%) | `0,1354` | `0,1053` | `0,1063` | **-24,8% MAE** |
| Cao tốc đo thật — Giờ cao điểm (6–9h, 15–18h) | `24.173` | **`0,2025`** | `0,2820` | `0,2124` | `0,2125` | **-28,2% MAE** |
| Cao tốc đo thật — Mưa vừa (`2,5–7,6 mm/h`) | `1.548` | **`0,1339`** | `0,1643` | `0,1437` | `0,1502` | **-18,5% MAE** |
| Cao tốc đo thật — Mưa to (`≥ 7,6 mm/h`) | `22` | **`0,1148`** | `0,2004` | `0,1278` | `0,1886` | **-42,7% MAE** *(cỡ mẫu nhỏ)* |
| Đường phố nội đô (`count_based` — tham khảo) | `75.089` | **`0,0115`** (1,07%) | `0,0305` | `0,0403` | `0,0303` | Học lại công thức BPR × FHWA |

- **Khả năng tổng quát sang ô chưa từng thấy (Leave-Cell-Out trên `valid`):** MAE trên dòng `measured` chỉ tăng nhẹ từ `0,0902` lên **`0,0939`** (+4,1%), vẫn tốt hơn bảng dự phòng B3 (`0,1017`).
- **Tính đơn điệu vật lý:** Đạt **`100,00%`** không giảm trên `10.000` bối cảnh thử khi tăng lượng mưa, tuyết, gió giật và nguy cơ đóng băng.

---

## 2. Tốc độ Suy luận LightGBM (CPU đơn luồng)

- **Toàn bang (11.376 dòng = 2.844 ô × 4 loại đường):** P95 qua 50 lần chạy = **`49,88 ms`** (tổng kèm dựng DataFrame khoảng `50–75 ms`, đạt ngưỡng `< 100 ms`).
- **Chỉ riêng các cặp `(ô, loại đường)` thực tế có đường (5.878 cặp) hoặc vùng có xe chạy (~vài chục ô):** chỉ mất từ **`1–25 ms`**, chạy mỗi 15 phút một lần nên không tạo gánh nặng CPU.

---

## 3. Hiệu chuẩn Nội suy Thời tiết Không gian (`423.216` mẫu giữ lại tháng 12/2025)

| Bước lưới Lớp 1 | Số điểm gọi API | Lượt gọi Lớp 1 / ngày | Phương pháp | MAE `alpha` toàn bộ | MAE `alpha` giờ mưa (`≥ 0,5 mm`) | MAE nhiệt độ (°C) |
|:---:|---:|---:|:---|---:|---:|---:|
| `0,3°` | 279 | 6.696 | `knn_idw` | `0,03209` | `0,03678` | `1,233 °C` |
| **`0,4°` (chọn)** | **164** | **3.936** | `knn_idw` | `0,03674` | `0,04091` | `1,322 °C` |
| **`0,4°` (chọn)** | **164** | **3.936** | **`knn_ridge` (chọn)** | **`0,02795`** (-23,9%) | **`0,02420`** (-40,8%) | **`0,507 °C`** |
| `0,5°` | 109 | 2.616 | `knn_ridge` | `0,03054` | `0,02645` | `0,563 °C` |

---

## 4. Kiểm chứng Vận hành 96 Chu kỳ (24 giờ mô phỏng tăng tốc)

- **Số lần áp lại C++ CCH (Tầng 2, ngưỡng lệch ≥ 2%):** `23 / 96` chu kỳ (cắt giảm **76%** số lần customize thừa).
- **Số lần tái tối ưu lộ trình xe (Tầng 3, trượt ETA ≥ 10 phút hoặc trễ TW):** `8 / 96` chu kỳ.
- **Số lần nhấp nháy hệ số (flapping) ở vùng mưa biên `0 / 0,2 mm`:** **`0` lần**.
