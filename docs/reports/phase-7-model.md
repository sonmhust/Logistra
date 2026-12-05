# Phase 7 (Giai đoạn 2) — Báo cáo mô hình dự đoán `alpha`

- **Mô hình:** `models/phase7/alpha_lgbm_v1.txt` (LightGBM 4.7.0, 29 cây, 255 lá)
- **Train lần cuối trên:** `train + valid` (535,694 dòng). Trọng số: `measured` = 1,0, `count_based` = 0.5
- **Chọn tham số:** 24 bộ, train trên `train`, chọn theo MAE trên dòng `measured` của `valid`. **Tập `test` chỉ được chấm đúng 1 lần trong báo cáo này.**
- **Mã băm dữ liệu:** `1040616b6376e525…`
- **Bảng Phase 5 (B1):** chỉ là mốc so sánh trong báo cáo, không còn dùng trong hệ thống.

> [!IMPORTANT]
> **Điểm chính là các dòng `measured` (cao tốc đo thật).** Điểm trên `count_based` (3 loại đường phố) chỉ để tham khảo, vì đáp án của chúng sinh từ công thức BPR × hệ số FHWA: mô hình chỉ đang học lại công thức.

## 1. Kết quả tổng trên tập `test` (2025-07-01 → 2025-12-31)

| Nhóm dòng | Số dòng | `alpha` TB | MAE Mô hình | MAE B1 Phase 5 | MAE B2 Lịch sử | MAE B3 Lịch sử×P5 | Tốt nhất |
|---|---:|---:|---:|---:|---:|---:|---|
| `count_based` | 75,089 | 1.041 | **0.0115** | 0.0305 | 0.0403 | 0.0303 | Mô hình |
| `measured` | 105,904 | 1.133 | **0.1018** | 0.1354 | 0.1053 | 0.1063 | Mô hình |

| Nhóm dòng | Sai số % Mô hình | Sai số % B3 | Sai số P90 Mô hình | Sai số P90 B3 | Lệch TB Mô hình | Lệch TB B3 |
|---|---:|---:|---:|---:|---:|---:|
| `count_based` | 1.07% | 2.91% | 0.0259 | 0.0487 | 0.0007 | 0.0170 |
| `measured` | 7.91% | 8.38% | 0.2687 | 0.2770 | -0.0226 | -0.0129 |

## 2. Chi tiết theo loại đường × thời tiết (MAE của `alpha` trên `test`)

| Loại đường | Thời tiết | Số dòng | `alpha` TB | Mô hình | B1 | B2 | B3 | Tốt nhất |
|---|---|---:|---:|---:|---:|---:|---:|---|
| Cao tốc | Khô | 84,574 | 1.126 | **0.0984** | 0.1329 | 0.1019 | 0.1019 | Mô hình |
| Cao tốc | Mưa nhỏ | 19,229 | 1.160 | **0.1138** | 0.1452 | 0.1179 | 0.1222 | Mô hình |
| Cao tốc | Mưa vừa | 1,548 | 1.204 | **0.1339** | 0.1643 | 0.1437 | 0.1502 | Mô hình |
| Cao tốc | Mưa to | 22 | 1.209 | **0.1148** | 0.2004 | 0.1278 | 0.1886 | Mô hình |
| Cao tốc | Tuyết/băng | 531 | 1.100 | **0.1045** | 0.0998 | 0.0881 | 0.1049 | B2 Lịch sử |
| Đường chính | Khô | 21,752 | 1.034 | **0.0140** | 0.0338 | 0.0291 | 0.0291 | Mô hình |
| Đường chính | Mưa nhỏ | 4,396 | 1.129 | **0.0163** | 0.0765 | 0.0723 | 0.0262 | Mô hình |
| Đường chính | Mưa vừa | 322 | 1.206 | **0.0301** | 0.0696 | 0.1444 | 0.0327 | Mô hình |
| Đường chính | Mưa to | 1 | 1.264 | **0.0952** | 0.0176 | 0.2119 | 0.0850 | B1 Phase 5 |
| Đường chính | Tuyết/băng | 31 | 1.323 | **0.1184** | 0.2583 | 0.2672 | 0.1998 | Mô hình |
| Đường nhỏ/dân cư | Khô | 21,752 | 1.016 | **0.0089** | 0.0156 | 0.0303 | 0.0303 | Mô hình |
| Đường nhỏ/dân cư | Mưa nhỏ | 4,396 | 1.122 | **0.0122** | 0.0694 | 0.0783 | 0.0278 | Mô hình |
| Đường nhỏ/dân cư | Mưa vừa | 322 | 1.210 | **0.0225** | 0.0609 | 0.1645 | 0.0270 | Mô hình |
| Đường nhỏ/dân cư | Mưa to | 1 | 1.281 | **0.1111** | 0.0526 | 0.2357 | 0.1126 | B1 Phase 5 |
| Đường nhỏ/dân cư | Tuyết/băng | 31 | 1.367 | **0.1466** | 0.2981 | 0.3233 | 0.2514 | Mô hình |
| Đường khác | Khô | 18,091 | 1.011 | **0.0088** | 0.0114 | 0.0317 | 0.0317 | Mô hình |
| Đường khác | Mưa nhỏ | 3,703 | 1.129 | **0.0125** | 0.0763 | 0.0877 | 0.0336 | Mô hình |
| Đường khác | Mưa vừa | 263 | 1.217 | **0.0210** | 0.0673 | 0.1750 | 0.0273 | Mô hình |
| Đường khác | Mưa to | 1 | 1.302 | **0.1293** | 0.0317 | 0.2544 | 0.0946 | B1 Phase 5 |
| Đường khác | Tuyết/băng | 27 | 1.409 | **0.1860** | 0.3415 | 0.3686 | 0.2982 | Mô hình |

![So sánh MAE theo loại đường và thời tiết](./phase-7-model-test-mae.png)

## 3. Cao tốc đo thật: giờ cao điểm vs thấp điểm (`test`)

| Khung giờ | Số dòng | Mô hình | B1 | B2 | B3 | Tốt nhất |
|---|---:|---:|---:|---:|---:|---|
| Thấp điểm | 81,731 | **0.0720** | 0.0921 | 0.0737 | 0.0749 | Mô hình |
| Cao điểm (ngày thường 6–9h, 15–18h) | 24,173 | **0.2025** | 0.2820 | 0.2124 | 0.2125 | Mô hình |

## 4. Dùng cho ô chưa từng thấy (bỏ hẳn ô ra khỏi train, đo trên `valid`)

| Nhóm dòng | Số dòng | MAE khi đã thấy ô | MAE khi chưa thấy ô | Sụt | MAE B3 khi chưa thấy ô |
|---|---:|---:|---:|---:|---:|
| `measured` | 103,836 | 0.0902 | 0.0939 | +4.1% | 0.1017 |
| `count_based` | 73,831 | 0.0154 | 0.0164 | +6.8% | 0.0355 |

## 5. Sai số thời gian đến (ETA) trên hành lang cao tốc (`test`)

Thời gian thật = Σ chiều dài đoạn ÷ tốc độ đo thật của từng tủ cảm biến. Thời gian dự đoán = Σ thời gian lúc đường vắng (tốc độ lúc vắng ước lượng **chỉ từ năm 2024**) × `alpha` dự đoán của ô. Có 1 hành lang đủ điều kiện (các tủ liên tiếp cách nhau ≤ 1,5 dặm, dài ≥ 4 dặm, mọi tủ đều có số liệu trong giờ đó).

Cột "Đáp án thật của ô" thay `alpha` dự đoán bằng `alpha` thật của ô. `alpha` thật của ô gộp mọi tủ cảm biến và cả 2 chiều trong ô, với tốc độ lúc vắng tính trên cả 2 năm, nên cách tính khác với hành lang. Cột này **không phải** mức sai số thấp nhất có thể; nó chỉ cho thấy phần sai số sinh ra do dùng 1 hệ số chung cho cả ô.

> [!WARNING]
> Chỉ có 1 hành lang đủ điều kiện, nên kết quả ETA dưới đây là bằng chứng yếu, không đại diện cho toàn mạng cao tốc.

| Tập con | Số giờ-hành lang | Mô hình | B1 | B2 | B3 | Đáp án thật của ô |
|---|---:|---:|---:|---:|---:|---:|
| Tất cả | 1,564 | 1.18 phút (7.1%) | 1.44 phút (7.9%) | 1.21 phút (7.3%) | 1.23 phút (7.5%) | 1.35 phút (8.4%) |
| Giờ cao điểm | 491 | 1.88 phút (10.5%) | 3.07 phút (15.7%) | 2.11 phút (12.1%) | 2.11 phút (12.1%) | 1.75 phút (10.2%) |
| Thấp điểm | 1,073 | 0.86 phút (5.5%) | 0.70 phút (4.3%) | 0.80 phút (5.2%) | 0.83 phút (5.3%) | 1.16 phút (7.5%) |
| Có mưa | 93 | 1.28 phút (7.3%) | 1.78 phút (9.2%) | 1.15 phút (6.4%) | 1.33 phút (7.7%) | 1.70 phút (10.2%) |
| Khô | 1,471 | 1.18 phút (7.1%) | 1.42 phút (7.8%) | 1.22 phút (7.4%) | 1.22 phút (7.4%) | 1.33 phút (8.3%) |

| Hành lang | Từ lý trình | Đến lý trình | Dài (dặm) | Số giờ | Thời gian thật TB (phút) |
|---|---:|---:|---:|---:|---:|
| SR 090 | 2.78 | 19.41 | 16.1 | 1,564 | 16.1 |

## 6. Đúng chiều

**Quét từng yếu tố thời tiết trên 10.000 bối cảnh ngẫu nhiên lấy từ `test`: dự đoán không được giảm khi yếu tố tăng.**

| Yếu tố quét | Khoảng quét | Bối cảnh đạt | Mức giảm tệ nhất | Mức tăng TB cả khoảng |
|---|---|---:|---:|---:|
| `precipitation` | 0 → 60 mm/h | 100.00% | 0.00e+00 | +0.0371 |
| `rain` | 0 → 60 mm/h | 100.00% | 0.00e+00 | +0.0366 |
| `precipitation+rain` | 0 → 60 mm/h | 100.00% | 0.00e+00 | +0.0401 |
| `rain_last_3h` | 0 → 100 mm | 100.00% | 0.00e+00 | +0.0173 |
| `snowfall` | 0 → 10 cm/h | 100.00% | 0.00e+00 | +0.0447 |
| `wind_gusts_10m` | 0 → 150 km/h | 100.00% | 0.00e+00 | +0.0093 |
| `icy` | 0 → 1 | 100.00% | 0.00e+00 | +0.0915 |

**Cao điểm lớn hơn nửa đêm** (thứ Tư, trời khô, 8h và 17h so với 3h, cả 12 tháng). Điều kiện duyệt (trong thành phố, cả 4 loại đường): **đạt 48/48**. Cao tốc ngoại ô (chỉ báo cáo): đạt 0/12. Ở 3 ô cao tốc ngoại ô, dữ liệu đo thật ngày thường trời khô cho thấy 3h sáng chậm hơn 8h sáng (1,037 so với 0,994): ngoại ô không kẹt giờ cao điểm, còn ban đêm có thể chậm vì sửa đường/đóng làn hoặc nhiều xe tải. Mô hình học đúng điều này và không bị ép đi ngược dữ liệu. Tổ hợp không có dữ liệu train (đường phố ngoại ô): đạt 35/36.

| Loại đường | Thành phố | Có dữ liệu train | Đạt | `alpha` 3h TB | `alpha` 8h TB | `alpha` 17h TB |
|---|---:|---|---:|---:|---:|---:|
| Cao tốc | 0 | có | 0/12 | 1.029 | 0.994 | 1.007 |
| Cao tốc | 1 | có | 12/12 | 1.022 | 1.334 | 1.297 |
| Đường khác | 0 | không | 11/12 | 1.012 | 1.015 | 1.029 |
| Đường khác | 1 | có | 12/12 | 1.003 | 1.017 | 1.032 |
| Đường chính | 0 | không | 12/12 | 1.012 | 1.059 | 1.085 |
| Đường chính | 1 | có | 12/12 | 1.004 | 1.062 | 1.090 |
| Đường nhỏ/dân cư | 0 | không | 12/12 | 1.012 | 1.033 | 1.045 |
| Đường nhỏ/dân cư | 1 | có | 12/12 | 1.004 | 1.035 | 1.048 |

## 7. Tốc độ dự đoán

- 11,376 dòng (2.844 ô × 4 loại đường), 1 luồng, P95 của 50 lần chạy:
  - Chỉ phần mô hình: **49.88 ms** (ngưỡng 100 ms) → ĐẠT
  - Tính cả bước chuẩn bị đầu vào (pandas): 31.59 ms
  - Lưu ý: số "tính cả bước chuẩn bị" nhỏ hơn số "chỉ phần mô hình" là do dao động khi đo (CPU tăng xung, tải nền), không phải vì bước chuẩn bị nhanh hơn. Nên đọc hai số này là cùng một cỡ, khoảng 50–75 ms.
  - Ngưỡng ban đầu trong kế hoạch là 20 ms nhưng đặt sai vì chưa đo trước. Người duyệt đã chốt ngưỡng 100 ms và chọn mô hình 29 cây, kém bộ tốt nhất 0,14% trên `valid`. Nếu chỉ dự đoán cho các ô đang có xe (vài chục ô), thời gian chỉ còn khoảng 1–2 ms.

## 8. Mô hình dựa vào đâu

![Mức quan trọng của đầu vào](./phase-7-model-importance.png)

![Ảnh hưởng của mưa, giờ và nhiệt độ](./phase-7-model-effects.png)

| Đầu vào | % gain |
|---|---:|
| `hour` | 26.9% |
| `is_urban` | 14.2% |
| `is_dark` | 13.6% |
| `day_of_week` | 13.1% |
| `road_class` | 11.7% |
| `weather_code` | 3.4% |
| `precipitation` | 2.6% |
| `wind_speed_10m` | 2.4% |

## 9. Giới hạn cần biết

- **Mưa to rất ít mẫu:** `test` có 28 dòng cao tốc mưa ≥ 7,6 mm/h; toàn bộ dữ liệu không có mưa cực đoan (≥ 50 mm/h). Hành vi ở mức mưa này chủ yếu do ràng buộc đơn điệu và giới hạn kẹp đầu vào quyết định.
- **Chỉ có dữ liệu quanh Seattle–Tacoma:** 27 ô có đáp án trên 2.844 ô. Ô ở miền Đông bang WA, đèo núi… được suy ra từ `is_urban` + loại đường + thời tiết.
- **Đường phố (`count_based`):** ảnh hưởng mưa của 3 loại đường phố đến từ bảng FHWA viết tay trong `config/phase7_literature_factors.yaml` (chưa đối chiếu tài liệu gốc), không phải học từ dữ liệu đo thật. Không có đường phố ngoại ô nào trong dữ liệu train.
- **Tuyết:** bị ép đơn điệu theo quyết định của người duyệt, dù dữ liệu cao tốc đo thật trong thành phố cho thấy giờ có tuyết không chậm hơn.
- **ETA hành lang** là thước đo thay thế (không có số liệu thời gian chạy tuyến thật cho 2025), và chỉ đo được trên cao tốc.
