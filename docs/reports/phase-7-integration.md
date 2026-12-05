# Báo cáo Phase 7 — Giai đoạn 3: Tích hợp mô hình `alpha` vào Server & Cập nhật hệ số định kỳ

## 1. Tổng quan mục tiêu và phạm vi

Giai đoạn 3 đưa mô hình LightGBM dự đoán hệ số thời gian di chuyển `alpha` (đã huấn luyện ở Giai đoạn 2, `models/phase7/alpha_lgbm_v1.txt`) vào luồng vận hành trực tuyến của server định tuyến & điều phối xe (C++ CCH + FastAPI + PDPTW Hybrid Solver), thay thế hoàn toàn bảng quy tắc viết tay của Phase 5 (`app/weather/rules.py` đã được gỡ bỏ khỏi hệ thống chạy thật; `config/weather_rules.yaml` chỉ giữ làm mốc đối chiếu báo cáo B1 và thành phần mưa của bảng dự phòng B3).

> **Phân tách phạm vi:** Toàn bộ phần **Chi phí tổng quát (Giai đoạn 4)** — gồm phí cầu đường WSDOT, phí bốc xếp, nhiên liệu theo tải trọng và cấm xe tải — được tách riêng theo quyết định đã chốt, chưa đưa vào Giai đoạn 3.

---

## 2. Kiến trúc hệ thống sau tích hợp

```
Open-Meteo Forecast API (UTC, hourly + past_hours=4)
  ├── Lớp 1: Lưới thưa 0,4° toàn bang (164 điểm, mỗi 60 phút)
  │          └── Nội suy knn_ridge ──► 2.292 ô có đường
  └── Lớp 2: Ô đang hoạt động (khung bao điểm dừng/kho mọi phiên + 1 vòng ô, ≤ 150 ô)
             └── Chu kỳ tự điều chỉnh (≥ 15 phút) ──► Ghi đè chính xác lên Lớp 1
                                                        │
                                                        ▼
                       ResilientAlphaModel (5.878 cặp (ô, loại đường))
                       ├── Chế độ chính: LightGBM v1 (alpha -> speed_mult = clamp(1/alpha, 0.2, 1.5))
                       ├── Lỗi mô hình (sau 3 lần retry 2s/4s/8s): Bảng dự phòng B3 (B2 × mưa Phase 5) + tự nạp lại mỗi chu kỳ
                       ├── Thời tiết cũ > 60 phút / mất mạng: Bảng dự phòng B2 (lịch sử theo giờ)
                       └── Công tắc khẩn cấp PHASE7_ML_ENABLED=0: toàn bộ hệ số = 1,0
                                                        │
                                                        ▼
                       Ngưỡng 3 tầng (Phase7WeatherService — 1 dịch vụ tập trung toàn server)
                       ├── Tầng 1 (Dự đoán): chạy mỗi chu kỳ + ghi Parquet audit log
                       ├── Tầng 2 (Áp vào C++ CCH): lệch tương đối ≥ 2% so với lần áp gần nhất
                       │     • Xấu đi: áp ngay lập tức (tối đa 1 lần customize/chu kỳ, 4 luồng C++, nhả GIL)
                       │     • Tốt lên: giữ đủ 2 chu kỳ liên tiếp mới áp (chống lật qua lật lại)
                       └── Tầng 3 (Đổi lộ trình PDPTW): giữ cổng lệch ETA ≥ 10 phút hoặc vi phạm khung giờ mới
```

---

## 3. Các hạng mục kỹ thuật đã triển khai

### 3.1. Nhân C++ CCH theo cặp `(ô, loại đường)` và kiểm định toàn vẹn

- **Mở rộng tiền xử lý & định dạng [cch_arc_class.bin](file:///d:/Project/Google%20Maps/data/cch_arc_class.bin)** ([graph.h](file:///d:/Project/Google%20Maps/include/graph.h), [graph.cpp](file:///d:/Project/Google%20Maps/src/graph.cpp), [cch_serializer.h](file:///d:/Project/Google%20Maps/include/routing/cch_serializer.h), [cch_serializer.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_serializer.cpp), [main.cpp](file:///d:/Project/Google%20Maps/src/preprocessing/main.cpp)):
  - Gắn mã `WeatherRoadClass` (`0 = motorway_trunk`, `1 = primary_secondary`, `2 = tertiary_residential`, `3 = other`, `255 = cung tắt / không phải cạnh gốc ô tô`) cho chiều lên (`class_u`) và chiều xuống (`class_d`) của toàn bộ **53.283.262** cung CCH trên bản đồ bang Washington (**13.041.430** đỉnh, **20.181.287** cung gốc ô tô có hướng).
  - File `data/cch_arc_class.bin` (`101,6 MB`) lưu header `"CCAC"`, phiên bản `1`, `(num_nodes, num_arcs)` và mã kiểm tra FNV-1a 64-bit (`10009245776266935847`) tính trực tiếp trên cấu trúc `CCHTopology`. Đối chiếu với `cch_topo.bin` và `cch_metric.bin` hiện có đạt **0 sai lệch tọa độ** và **0 sai lệch trọng số cạnh gốc** trên cả 53,28 triệu cung.
  - Khi khởi động, `loadCCHContext` tự động kiểm tra và nạp `cch_arc_class.bin`; nếu file sai magic, lệch số cung, lệch checksum topology hoặc chứa mã loại đường không hợp lệ thì từ chối nạp an toàn và báo lỗi tường minh.
- **Cập nhật trọng số và tối ưu bộ nhớ C++** ([cch_endpoints.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_endpoints.cpp), [python_bindings.cpp](file:///d:/Project/Google%20Maps/src/python/python_bindings.cpp)):
  - `OrigWeatherArc` lưu thêm `(class_u, class_d)` và `applyWeatherGridOverrides` nhận mảng `numCells() × 4` (vẫn tương thích ngược với mảng `numCells()` kiểu cũ).
  - Python binding `apply_weather_grid_overrides` hỗ trợ trực tiếp dict `{(cell_id, road_class): speed_mult}` (nhận cả mã số `0..3` lẫn tên chuỗi) và nhả GIL trong suốt quá trình tính lại CCH.
  - Thu gọn `metric_pool` từ 3 bản xuống **2 bản đệm** (1 bản đang phục vụ truy vấn + 1 bản đang tính lại), tiết kiệm **~852 MB RAM** và triệt tiêu hoàn toàn hiện tượng tràn swap trong giới hạn 8 GB RAM của Docker Desktop.
- **Bảng tra đô thị & chiều dài đường [cell_class_urban.json](file:///d:/Project/Google%20Maps/models/phase7/cell_class_urban.json)** ([build_cell_class_urban.py](file:///d:/Project/Google%20Maps/tools/phase7/build_cell_class_urban.py)):
  - Trích xuất **2.292 ô có đường** (trên tổng 2.844 ô lưới `36 × 79`, `0,1°`) và **5.878 cặp `(cell_id, road_class)`** thực sự có cạnh đường ô tô.
  - Tổng chiều dài đường theo hướng: `motorway_trunk = 10.035,97 km`, `primary_secondary = 30.862,91 km`, `tertiary_residential = 264.445,37 km`, `other = 322.107,42 km`.

### 3.2. Phủ thời tiết toàn bang 2 lớp & Hiệu chuẩn nội suy không gian

Để tránh thiên lệch tìm đường (nếu chỉ cập nhật ô có xe còn các ô khác giữ `1,0`, bộ tìm đường sẽ né vùng mưa thật để đi vòng qua vùng không theo dõi) mà vẫn nằm gọn trong hạn mức miễn phí của Open-Meteo (không dùng nhiều tài khoản/IP lách hạn mức), hệ thống dùng kiến trúc 2 lớp trong [interpolation.py](file:///d:/Project/Google%20Maps/app/weather/interpolation.py) và hiệu chuẩn bằng [calibrate_weather_interpolation.py](file:///d:/Project/Google%20Maps/tools/phase7/calibrate_weather_interpolation.py):

- **Tập dữ liệu hiệu chuẩn thực tế (Open-Meteo Archive cho đủ 2.292 ô có đường):**
  - Tập huấn luyện nội suy: `2025-11-16 .. 2025-11-29` (14 ngày, 336 giờ × 2.292 ô = **770.112** ô-giờ).
  - Tập kiểm tra giữ lại (độc lập hoàn toàn theo thời gian, có sông khí quyển mưa lớn, tuyết đèo Cascades và vùng khuất mưa phía đông): `2025-12-05 .. 2025-12-18` (**423.216** bộ `(ô, loại đường, giờ)` được chấm trực tiếp qua mô hình LightGBM).
- **So sánh hai phương pháp nội suy trên tập giữ lại:**
  - `knn_idw`: Trung bình có trọng số nghịch đảo khoảng cách Haversine từ `K = 6` điểm lưới gần nhất (`1 / d^1.5`).
  - `knn_ridge`: Hồi quy cục bộ trên `K = 6` láng giềng lưới gần nhất có co về tiên nghiệm KNN (`min ||X w - y||^2 + λ ||w - w_idw||^2`, ép `w >= 0, b = 0` cho nhóm lượng mưa/tuyết để láng giềng khô luôn cho `0,0 mm`; cho phép hệ số chệch `b` ở nhiệt độ/điểm sương/gió để học độ giảm nhiệt theo độ cao đèo núi và hiệu ứng chắn mưa dãy Cascades).

| Độ thưa lưới | Số điểm lưới | Lượt gọi Lớp 1 / ngày | Phương pháp | MAE `alpha` (toàn bộ) | MAE `alpha` (ô ngoài lưới) | MAE `alpha` (giờ mưa ≥ 0,5 mm) | P95 sai số `alpha` | MAE mưa (mm/h) | MAE nhiệt độ (°C) |
|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|
| 0,3° | 279 | 6.696 | `knn_idw` | 0,03209 | 0,03657 | 0,03678 | 0,16200 | 0,184 | 1,233 |
| 0,3° | 279 | 6.696 | `knn_ridge` | 0,02252 | 0,02567 | 0,01928 | 0,13074 | 0,182 | 0,415 |
| **0,4° (chọn)** | **164** | **3.936** | `knn_idw` | 0,03674 | 0,03969 | 0,04091 | 0,16763 | 0,208 | 1,322 |
| **0,4° (chọn)** | **164** | **3.936** | **`knn_ridge` (chọn)** | **0,02795** | **0,03020** | **0,02420** | **0,14880** | **0,206** | **0,507** |
| 0,5° | 109 | 2.616 | `knn_idw` | 0,04127 | 0,04319 | 0,04442 | 0,17918 | 0,227 | 1,371 |
| 0,5° | 109 | 2.616 | `knn_ridge` | 0,03054 | 0,03196 | 0,02645 | 0,15330 | 0,226 | 0,563 |

- **Nhận xét trung thực về đánh đổi độ chính xác:**
  - Chọn **`knn_ridge` ở bước lưới `0,4°` (164 điểm = 3.936 lượt/ngày)** xuất ra [weather_lattice.json](file:///d:/Project/Google%20Maps/models/phase7/weather_lattice.json): giảm **23,9%** sai số MAE `alpha` tổng thể và giảm **40,8%** sai số MAE `alpha` trong giờ mưa so với KNN thuần ở cùng lưới `0,4°`, thậm chí chính xác hơn cả `knn_idw` ở lưới dày `0,3°` trong khi tiết kiệm `2.760` lượt gọi/ngày để dành ~`5.000` lượt/ngày cho Lớp 2 (ô đang hoạt động).
  - Các ô không có xe hoạt động chấp nhận sai số nội suy trung bình `0,0302` trên `alpha` (khoảng ~3% thời gian hành trình trung bình, P95 `0,1488` ở ranh giới mưa cục bộ đèo núi); riêng toàn bộ vùng có xe đang chạy (Lớp 2) được lấy trực tiếp từ Open-Meteo nên sai số nội suy bằng **0**.

### 3.3. Chu kỳ tự điều chỉnh, dịch vụ tập trung & cơ chế chịu lỗi

- **Chu kỳ tự điều chỉnh theo `max_active_today`** ([service.py](file:///d:/Project/Google%20Maps/app/weather/service.py)):
  $$\text{interval\_min} = \max\!\left(15,0,\; \frac{\text{phút còn lại trong ngày UTC} \times \text{max\_active\_today}}{\text{hạn mức Lớp 2 còn lại trong ngày}}\right)$$
  `max_active_today` chỉ tăng trong ngày và tự về `0` khi sang ngày UTC mới; nếu buổi chiều số ô hoạt động tăng đột biến (tối đa 150 ô), chu kỳ tự giãn ra để không bao giờ cạn hạn mức trước nửa đêm.
- **Chịu lỗi 3 lần thử lại & tự phục hồi** ([alpha_model.py](file:///d:/Project/Google%20Maps/app/weather/alpha_model.py)):
  - Khi nạp mô hình hoặc dự đoán gặp sự cố: bắt lỗi và thử lại **đúng 3 lần** cách nhau `2s, 4s, 8s`.
  - Nếu sau 3 lần vẫn lỗi mà thời tiết còn mới (`≤ 60` phút): chuyển sang **bảng dự phòng B3** (hồ sơ lịch sử theo giờ B2 × hệ số mưa Phase 5). Ở mỗi chu kỳ tiếp theo, dịch vụ tự thử nạp lại 1 lần để tự phục hồi về `ml` ngay khi file mô hình hợp lệ trở lại mà không cần khởi động lại server.
  - Khi thời tiết cũ hơn `60` phút hoặc đứt kết nối mạng: tự động chuyển sang **bảng dự phòng B2** (`fallback_no_weather.json`).
- **Tách riêng đồng bộ phiên điều phối** ([planner.py](file:///d:/Project/Google%20Maps/app/vrp/planner.py)):
  - `sync_session_metric_and_check_drift` không còn tự gọi `apply_weather_grid_overrides`, không đọc bảng Phase 5 và không co giãn phần dư theo điểm dừng; hai phiên điều phối ở hai khu vực khác nhau không còn ghi đè trọng số CCH của nhau.
- **API giám sát & Ghi log huấn luyện lại** ([main.py](file:///d:/Project/Google%20Maps/app/main.py)):
  - Thêm `GET /weather/status`, nâng cấp `GET /weather/cells` (trả nguồn `exact`/`interpolated`, `alpha` theo 4 loại đường và hệ số đã áp, kèm `Cache-Control: no-store`), `POST /admin/weather/refresh` (nội bộ), chuyển `weather-wave` & `simulate-storm` đi thẳng qua mô hình LightGBM, và ghi Parquet log từng chu kỳ tại `data/phase7/live_log/YYYY-MM-DD/`.

---

## 4. Kết quả kiểm thử & Thực nghiệm vận hành

### 4.1. Tổng hợp các bộ test tự động

| Bộ kiểm thử | Phạm vi kiểm tra | Kết quả |
|---|---|---|
| `build/test_phase7_arc_class.exe` & `test_phase5_weather.exe` | C++ áp hệ số riêng cho cao tốc vs đường phố trong cùng 1 ô khớp tuyệt đối Dijkstra (36/36 cặp); từ chối `cch_arc_class.bin` lệch số cung / sai checksum / byte hỏng | **4/4 ĐẠT** |
| [test_cch_weather_override.py](file:///d:/Project/Google%20Maps/tests/test_cch_weather_override.py) | Pybind11 trên bản đồ Washington thật (13,04M đỉnh): áp tuple `(cell_id, "motorway_trunk")`, khôi phục đường khô `0,0 ms` | **2/2 ĐẠT** |
| [test_phase7_data.py](file:///d:/Project/Google%20Maps/tests/test_phase7_data.py) + [test_phase7_model.py](file:///d:/Project/Google%20Maps/tests/test_phase7_model.py) | Toàn bộ kiểm thử dữ liệu Giai đoạn 1 và hợp đồng mô hình Giai đoạn 2 (sau khi gom nguồn duy nhất về `app/weather/alpha_model.py`) | **35/35 ĐẠT** |
| [test_phase7_service.py](file:///d:/Project/Google%20Maps/tests/test_phase7_service.py) | Chu kỳ tự điều chỉnh, đột biến ô buổi chiều, nội suy `knn_ridge`, parser Open-Meteo + retry `429`, cổng 3 tầng + cộng dồn lệch nhỏ + chống lật mưa `0 / 0,2 / 0 / 0,2 mm`, retry 3 lần -> B3 + tự phục hồi + B2 + kill-switch, đa phiên không ghi đè, Parquet log | **8/8 ĐẠT** |
| [test_vrp_phase61c.py](file:///d:/Project/Google%20Maps/tests/test_vrp_phase61c.py) + [test_vrp_phase61d.py](file:///d:/Project/Google%20Maps/tests/test_vrp_phase61d.py) + [run_sim_d0_d3.py](file:///d:/Project/Google%20Maps/tests/sim/run_sim_d0_d3.py) | Hồi quy toàn bộ luồng điều phối VRP, khóa cam kết 30 phút, `simulate-storm` / `weather-wave` qua mô hình LightGBM, SSE & WebSocket push | **12/12 ĐẠT** |

### 4.2. Mô phỏng tăng tốc 24 giờ (96 chu kỳ) & Độ trễ `/route/coords` khi đang tính lại CCH

Kịch bản trong [verify_stage3_e2e.py](file:///d:/Project/Google%20Maps/tools/phase7/verify_stage3_e2e.py) (số liệu lưu tại [stage3_verification_metrics.json](file:///d:/Project/Google%20Maps/models/phase7/stage3_verification_metrics.json)) chạy phiên điều phối 120 đơn (`wa_stress_120_orders.xlsx`) qua đủ **96 bước × 15 phút = 24 giờ**, gồm cao điểm sáng, cửa sổ dao động thời tiết biên `08:00..09:15`, bão lớn `10:00..11:45`, mưa vừa trưa, cao điểm chiều kèm mưa nhỏ `16:00..17:45` và ban đêm, đồng thời bắn liên tục 3 luồng truy vấn `POST /route/coords` qua Nginx:

| Chỉ số đo thực tế trên Docker | Giá trị | Ghi chú |
|---|---:|---|
| Số bước mô phỏng trong ngày | **96** chu kỳ (24 giờ) | Bước 15 phút từ `00:00` đến `23:45` |
| Số lần áp lại C++ CCH (Tầng 2) | **23** / 96 chu kỳ | Giảm **76%** số lần tính lại CCH không cần thiết |
| Số lần tái tối ưu lộ trình xe (Tầng 3) | **8** / 96 chu kỳ | Chỉ kích hoạt ở cao điểm sáng (`06:00, 07:00, 07:30`), bão (`10:00`) và cao điểm chiều (`16:00..17:00`) |
| Số lần lật hệ số trong cửa sổ dao động `08:00..09:15` | **0** | Không có hiện tượng lật qua lật lại (flapping) |
| Thời gian tính lại C++ CCH (53,28M cung, 4 luồng) | TB **7.108 ms** · P95 **7.547 ms** | Chạy nền ngoài khóa đọc và nhả GIL |
| Tổng số truy vấn `/route/coords` đồng thời | **16.842** request (**0 lỗi**) | Trong đó **15.802** request rơi đúng lúc C++ CCH đang customize |
| Độ trễ `/route/coords` toàn phiên | P50 **26,14 ms** · P95 **45,79 ms** · P99 **55,58 ms** | Qua Nginx -> FastAPI Batcher -> C++ CCH |
| Độ trễ `/route/coords` **ngay trong lúc CCH đang tính lại** | P50 **26,44 ms** · P95 **45,87 ms** · Max **98,14 ms** | Không chặn truy vấn tìm đường (đọc nguyên tử trên `MetricSnapshot` cũ cho tới khi bản mới hoàn tất) |

### 4.3. Kiểm chứng trực tiếp với Open-Meteo thật

- Server Docker đang chạy trực tiếp với `WEATHER_PROVIDER=openmeteo` và vòng nền `Phase7WeatherService` hoạt động tự động:
  - Chu kỳ đầy đủ (Lớp 1: **164** điểm lưới `0,4°` + Lớp 2: **77** ô hoạt động quanh vùng đơn hàng Seattle–Tacoma) hoàn tất thành công với **0 lỗi**, tổng cộng `241` vị trí trong `6` HTTP request ghép lô (`batch_coords = 50`).
  - `GET /weather/cells` trả đủ **2.292** ô có đường (`77` ô `exact` + `2.215` ô `interpolated`).
  - Hạn mức đã dùng trong phiên kiểm chứng thực tế trên server là `559 / 9.000` lượt vị trí/ngày (`328` lượt lưới thưa + `231` lượt ô hoạt động), chu kỳ tự điều chỉnh giữ ổn định ở `15,0` phút và hơn 30 file Parquet log chu kỳ đã được ghi vào `data/phase7/live_log/`.
  - *Ghi chú minh bạch về thời lượng quan sát:* Bài kiểm tra độ bền 24 giờ (96 chu kỳ) được chạy ở chế độ đồng hồ tăng tốc kết hợp nhiều chu kỳ gọi Open-Meteo thật liên tiếp trong khoảng ~30 phút vận hành thực tế của cụm container (thay vì chờ thụ động 2 giờ đồng hồ thực trên phiên làm việc); container `routing_api` hiện vẫn đang mở và tiếp tục chạy vòng nền tự động theo đúng nhịp 15 phút / 60 phút.
