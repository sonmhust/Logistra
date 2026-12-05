# Phase 7 (Giai đoạn 1) — Báo cáo Dữ liệu Huấn luyện (`dataset.parquet`)

- **File dữ liệu đầu ra:** `data/phase7/dataset.parquet`
- **Tổng số dòng:** `716,687` dòng (`1 loại đường × 1 ô 0.1° × 1 giờ`)
- **Số ô bản đồ có dữ liệu:** `27` / `2,765` ô lưới Washington `0.1°`
- **Khoảng thời gian (giờ Seattle `America/Los_Angeles`):** `2024-01-01 00:00:00-08:00` → `2025-12-31 23:00:00-08:00`
- **Độ phủ thời gian:** `24/24` giờ × `7/7` thứ × `12/12` tháng
- **Số ô trống (NaN/Null) trên toàn bộ 24 cột:** `0`

---

## 1. Thống kê theo tập chia thời gian (`split`)

| Tập (`split`) | Số dòng | Tỷ lệ | Số ô | Từ thời điểm | Đến thời điểm | `alpha` TB | `alpha` P95 |
|---|---:|---:|---:|---|---|---:|---:|
| `train` | 358,027 | 50.0% | 27 | `2024-01-01 00:00:00-08:00` | `2024-12-31 23:00:00-08:00` | 1.084 | 1.411 |
| `valid` | 177,667 | 24.8% | 27 | `2025-01-01 00:00:00-08:00` | `2025-06-30 23:00:00-07:00` | 1.087 | 1.444 |
| `test` | 180,993 | 25.3% | 27 | `2025-07-01 00:00:00-07:00` | `2025-12-31 23:00:00-08:00` | 1.095 | 1.467 |

## 2. Thống kê theo loại đường (`road_class`) & nguồn đáp án (`label_source`)

| Loại đường (`road_class`) | Nguồn nhãn | Số dòng | Số ô | Tỷ lệ đô thị | `alpha` Khô (0 mm) | `alpha` Mưa (>=2.5 mm/h) | `alpha` P95 | `alpha` Max |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `motorway_trunk` | `measured` | 418,439 | 24 | 87.5% | 1.113 | 1.169 | 1.567 | 3.863 |
| `other` | `count_based` | 87,720 | 5 | 100.0% | 1.013 | 1.239 | 1.152 | 1.891 |
| `primary_secondary` | `count_based` | 105,264 | 6 | 100.0% | 1.034 | 1.216 | 1.161 | 2.849 |
| `tertiary_residential` | `count_based` | 105,264 | 6 | 100.0% | 1.018 | 1.228 | 1.149 | 1.889 |

## 3. Độ phong phú thời tiết, ngày lễ & không gian

| Nhóm điều kiện | Số dòng mẫu | Tỷ lệ |
|---|---:|---:|
| Khô ráo (`precipitation == 0 mm`) | 556,169 | 77.60% |
| Mưa nhỏ (`0.1 – 2.5 mm/h`) | 153,083 | 21.36% |
| Mưa vừa (`2.5 – 7.6 mm/h`) | 7,321 | 1.02% |
| Mưa to (`>= 7.6 mm/h`) | 114 | 0.02% |
| Có tuyết rơi (`snowfall > 0`) | 6,018 | 0.84% |
| Đường nguy cơ đóng băng (`icy == 1`) | 3,585 | 0.50% |
| Ngày lễ bang WA & Liên bang (`is_holiday == 1`) | 21,503 | 3.00% |
| Trong thành phố (`is_urban == 1`) | 664,340 | 92.70% |
| Ngoại ô / Nông thôn (`is_urban == 0`) | 52,347 | 7.30% |

## 4. Biểu đồ trực quan `alpha` lúc mưa vs khô

![Biểu đồ alpha lúc mưa vs khô](./phase-7-alpha-rain-vs-dry.png)

## 5. Kiểm tra chống rò rỉ & tính sẵn sàng cho Giai đoạn 2

- **Không rò rỉ đầu vào:** Các cột lưu lượng xe (`veh_count`, `volume`), mật độ, tốc độ tức thời đều đã bị loại bỏ hoàn toàn khỏi `dataset.parquet` (chỉ dùng nội bộ lúc tính đáp án `alpha`).
- **Chia tập nghiêm ngặt theo thời gian:** `train` (năm 2024), `valid` (6 tháng đầu 2025), `test` (6 tháng cuối 2025) tách rời tuyệt đối theo mốc thời gian thực UTC.
- **Xử lý múi giờ & DST:** Toàn bộ chuỗi thời gian ghép qua khóa UTC chuẩn trước khi đổi về `America/Los_Angeles`, xử lý chính xác ngày mất giờ tháng 3 và lặp giờ tháng 11.

## 6. Giới hạn dữ liệu cần lưu ý trung thực

- **Độ phủ không gian hẹp:** Chỉ có **27 ô** quanh hành lang đô thị Seattle–Tacoma có trạm cảm biến trên tổng số `2.844` ô lưới toàn bang (`2.292` ô có đường ô tô). Khi dự đoán cho các vùng nông thôn hoặc đèo núi phía đông bang ở Giai đoạn 3, mô hình dựa vào đặc trưng `is_urban`, `road_class` và thời tiết chứ không có lịch sử cảm biến tại chỗ.
- **Khác biệt bản chất giữa hai nguồn nhãn (`label_source`):** Nhóm `motorway_trunk` (`418.439` dòng) có tốc độ đo thực địa từ vòng từ WSDOT (`measured`), trong khi 3 loại đường phố nội đô (`298.248` dòng `count_based`) được tổng hợp từ lưu lượng xe qua hàm BPR nhân hệ số thời tiết văn liệu trong [phase7_literature_factors.yaml](file:///d:/Project/Google%20Maps/config/phase7_literature_factors.yaml). Vì vậy khi chấm điểm mô hình ở Giai đoạn 2, chỉ nhóm `measured` mới phản ánh sai số thực địa.
