# Module 3: Mô hình LightGBM `alpha`, nội suy thời tiết và cổng hành lang

## Định vị tài liệu

1. **Mô tả & Đối tượng đọc:** Đặc tả kỹ thuật của pipeline học máy dự báo hệ số chậm giao thông `alpha` và dịch vụ đồng bộ thời tiết trực tuyến `Phase7WeatherService`: từ quy trình ghép dữ liệu cảm biến vòng từ WSDOT với Open-Meteo, huấn luyện mô hình cây tăng cường có ràng buộc đơn điệu, nội suy không gian 2 lớp `knn_ridge` cho tới cổng lọc hành lang `Active-Corridor + Lazy Dirty Sync` và thang dự phòng `B3/B2`. Dành cho kỹ sư ML/Data và kỹ sư backend bảo trì luồng thời tiết.
2. **Vị trí trong sản phẩm & Liên kết:** Là dịch vụ điều tiết trọng số thời gian thực (dưới [Tổng quan kiến trúc Developer](./00-architecture-overview.md)). Module này đọc danh sách tuyến xe đang chạy từ `DispatchSessionManager` của [Module 2: VRP Solver](./02-vrp-solver-and-geocoding.md) để dựng mặt nạ hành lang, rồi đẩy bảng hệ số tốc độ `slot_mult[cell_id * 4 + road_class]` xuống hàm C++ `applyWeatherGridOverrides` thuộc [Module 1: Routing & Matrix Engine](./01-routing-and-matrix-engine.md). Bản giải thích cho khách hàng nằm tại [Module 3 Phi kỹ thuật](../non-tech/03-thoi-tiet-va-du-bao-toc-do.md).
3. **Độ xác thực & Giá trị sử dụng:** Được kiểm chứng bằng bộ dữ liệu thực tế `716.687` dòng năm 2024 - 2025 (tách tập nghiêm ngặt theo thời gian, chấm 1 lần trên `105.904` dòng cao tốc đo thật nửa cuối năm 2025), `37` bài unit test dữ liệu & mô hình (`test_phase7_data.py`, `test_phase7_model.py`), `13` bài unit test dịch vụ & cổng hành lang (`test_phase7_service.py`, `test_active_corridor_weather_gate.py`) và biên bản đo tại [05-weather-ml](../../bench/05-weather-ml/phase7-ml-and-interpolation.md).

## Mô tả từng thành phần nhỏ trong Module 3

### 1. Pipeline ghép dữ liệu cảm biến WSDOT và lịch sử Open-Meteo chống rò rỉ tương lai
- **Nhiệm vụ:** Xây dựng tập huấn luyện phản ánh tương tác phi tuyến giữa lượng mưa/tuyết/băng, giờ cao điểm và mật độ đô thị tại bang Washington.
- **Cơ chế chính:** Khớp dữ liệu tốc độ 5 phút từ vòng từ cao tốc WSDOT với chuỗi thời tiết lịch sử Open-Meteo trên chuẩn giờ UTC (xử lý chính xác các mốc đổi giờ mùa hè DST của múi giờ `America/Los_Angeles`). Tính thêm biến trễ mưa tích lũy 3 giờ trước (`precip_3h_mm`) và chỉ số nguy cơ đóng băng mặt đường. Chia tập nghiêm ngặt theo trục thời gian (`train`: cả năm 2024, `valid`: 6 tháng đầu 2025, `test`: 6 tháng cuối 2025) và loại bỏ hoàn toàn cột lưu lượng xe tức thời khỏi tập đặc trưng đầu vào để tránh rò rỉ thông tin không có sẵn lúc dự báo trực tuyến.
- **Mã nguồn:** `tools/phase7/` (các kịch bản tiền xử lý & huấn luyện), [phase-7-data.md](../reports/phase-7-data.md).

### 2. Mô hình `LightGBM alpha` 29 cây có ràng buộc đơn điệu vật lý (`monotone_constraints`)
- **Nhiệm vụ:** Dự báo hệ số nhân thời gian di chuyển `alpha >= 1.0` (`speed_mult = 1 / alpha`) cho 4 hạng đường (`motorway_trunk`, `primary_secondary`, `tertiary_residential`, `other`) dưới `50 ms` trên CPU đơn luồng.
- **Cơ chế chính:** Huấn luyện mô hình GBDT gọn (29 cây, tối đa 255 lá) áp `monotone_constraints` dương lên các đặc trưng bất lợi (`precip_mm`, `precip_3h_mm`, `snow_cm`, `wind_gust_kmh`, cờ băng giá) để đảm bảo tính chất vật lý bất biến: thời tiết khắc nghiệt hơn không bao giờ sinh ra hệ số `alpha` nhỏ hơn. Bọc mô hình trong lớp `ResilientAlphaModel` có cơ chế thử lại và tự động hạ cấp xuống bảng tra lịch sử × mưa (`B3`) nếu tệp mô hình lỗi, hoặc bảng lịch sử theo khung giờ (`B2`) nếu dữ liệu thời tiết quá hạn quá `3600 giây`.
- **Mã nguồn:** [alpha_model.py](file:///d:/Project/Google%20Maps/app/weather/alpha_model.py), `models/phase7/`.

### 3. Thu thập thời tiết 2 lớp và nội suy hồi quy cục bộ `knn_ridge`
- **Nhiệm vụ:** Phủ kín dữ liệu thời tiết cho toàn bộ `2.292` ô lưới `0,1°` có đường ô tô tại bang Washington trong khi giữ tổng lượt gọi Open-Meteo dưới hạn mức miễn phí `10.000 lượt/ngày`.
- **Cơ chế chính:**
  - *Lớp 1 (Lưới thưa toàn bang, chu kỳ 60 phút):* Chỉ truy vấn `164` điểm nút lưới `0,4°` (`3.936 lượt/ngày`), sau đó suy ra `2.292` ô đường bằng hồi quy tuyến tính có điều chuẩn trên 6 láng giềng gần nhất (`knn_ridge`): khóa không hệ số chặn và cắt ngưỡng không âm cho lượng mưa/tuyết để vùng khô ráo giữ đúng `0 mm`; mở hệ số chặn theo tọa độ/cao độ cho nhiệt độ và sức gió để phản ánh độ chênh nhiệt độ trên dãy đèo Cascades.
  - *Lớp 2 (Ô hoạt động chính xác, chu kỳ tự giãn `>= 15 phút`):* Truy vấn trực tiếp Open-Meteo cho tối đa `150` ô có xe đang hoạt động dựa trên ngân sách lượt gọi còn lại trong ngày (`active_daily_budget = 5000`), ghi đè chính xác lên kết quả nội suy Lớp 1.
- **Mã nguồn:** [interpolation.py](file:///d:/Project/Google%20Maps/app/weather/interpolation.py), [provider.py](file:///d:/Project/Google%20Maps/app/weather/provider.py).

### 4. Cổng hành lang `Active-Corridor + Lazy Dirty Sync`, chống nhấp nháy và ghim luồng P-Core
- **Nhiệm vụ:** Cắt bỏ hoàn toàn các lượt chạy C++ CCH Customize thừa khi thời tiết biến động nhỏ hoặc biến động ngoài khu vực đội xe hoạt động, nhưng vẫn đảm bảo không bao giờ tính sai đường khi có truy vấn mới mở ra vùng xa.
- **Cơ chế chính:**
  - Hàm `collect_active_corridor_mask` dựng mảng phẳng `bool[2844]` (`2,8 KB` cho lưới `36 x 79`): đánh dấu ô kho/điểm dừng, giải mã chuỗi `Polyline5` đang lưu của từng xe (`cached_vehicle_polylines`) để bắt đủ mọi ô trung chuyển xe chạy xuyên qua mà không ghé dừng (như ô Tacoma trên chặng Seattle đi Olympia), rồi nở thêm vành đai `corridor_halo_cells = 2` (`~22 km`).
  - Trong `_evaluate_and_customize_locked`: độ lệch tương đối `>= 2%` chạm mặt nạ hành lang theo chiều xấu đi sẽ kích hoạt C++ Customize ngay (`worsened_immediate`); chiều tốt lên phải giữ đủ `2` chu kỳ liên tiếp (`improved_after_hysteresis`). Nếu biến động `>= 2%` chỉ nằm ngoài hành lang, cổng hoãn bước C++ Customize (`deferred_outside_corridor`), lưu mảng ứng viên vào `pending_cand_speed_mult`, đánh dấu `dirty_cell_mask` và bật cờ `cch_lazy_dirty = True`.
  - Chốt `ensure_fresh_for_coords` đặt trước `/route/*`, `/route/matrix` và bộ lập lịch VRP kiểm tra giao cắt `O(1)` với `dirty_cell_mask`; nếu chạm vùng bẩn sẽ đẩy bản cập nhật xuống C++ Customize đúng 1 lần trước khi tính đường. Khi bật `PREWARM_FLEET_PROFILES=1`, cờ `hibernate_when_idle` tự động tắt để luồng nền luôn đồng bộ sẵn thời tiết lúc rảnh, tránh dồn việc customize sang cú bấm Run đầu tiên của người dùng. Số luồng C++ Customizer mặc định tính theo `min(12, max(4, cpu_count // 2 + 2))` để ghim gọn vào cụm nhân hiệu năng cao P-core trên CPU lai.
- **Mã nguồn:** [service.py](file:///d:/Project/Google%20Maps/app/weather/service.py), [main.py](file:///d:/Project/Google%20Maps/app/main.py).

## Dẫn chứng kiểm thử và hiệu năng thực nghiệm (Evidence)

- **Đánh giá độc lập trên tập `test` nửa cuối năm 2025 (`105.904` mẫu cao tốc đo thật):** MAE giảm `24,8%` so với bảng quy tắc tĩnh Phase 5 (`0,1354 -> 0,1018`), riêng khung giờ cao điểm giảm `28,2%` (`0,2820 -> 0,2025`). Kiểm định `10.000` cặp nhiễu loạn đơn điệu đạt `100%` không vi phạm ([phase-7-model.md](../reports/phase-7-model.md)).
- **Độ chính xác nội suy không gian `knn_ridge`:** Trên `423.216` điểm kiểm chứng chéo tháng 12/2025, sai số lượng mưa trong các giờ có mưa giảm `40,8%` so với trung bình nghịch đảo khoảng cách (`0,04091 -> 0,02420`).
- **Tốc độ suy luận và hiệu quả lọc cổng:** Suy luận toàn bang (`11.376` cặp ô × hạng đường) đạt P95 `49,88 ms` trên 1 luồng CPU Python; cổng 3 tầng cắt bỏ `76%` lượt customize thừa trên chuỗi 96 chu kỳ thời tiết liên tục và cắt `100%` lượt customize cho bão ngoài hành lang trên toàn bộ 13 ca kiểm thử tại [test_active_corridor_weather_gate.py](file:///d:/Project/Google%20Maps/tests/test_active_corridor_weather_gate.py) và [test_phase7_service.py](file:///d:/Project/Google%20Maps/tests/test_phase7_service.py).

## Điểm mạnh, đánh đổi thiết kế và điểm yếu kỹ thuật

### Điểm mạnh
- **An toàn tuyệt đối trước lỗi dịch vụ ngoài:** Mọi điểm gãy có thể xảy ra (Open-Meteo timeout, dữ liệu NaN, hỏng tệp model) đều có nhánh hạ cấp tất định về `B3/B2` kèm kiểm thử tự động, không bao giờ làm sập vòng lặp điều vận hay sinh trọng số âm/vô cực.
- **Tách khóa thông minh không chặn API đọc:** Bước tính DataFrame và LightGBM giữ `_lock` trong `~50 ms`, còn bước chạy C++ Customize dài `5 - 8 giây` nhả `_lock` và chuyển sang `_cch_lock` riêng nên các truy vấn `/weather/status` và `/route/coords` vẫn phản hồi tức thì.
- **Không rò rỉ hạn mức API:** Bộ đếm ngân sách theo ngày UTC tự động giãn chu kỳ Lớp 2 khi số ô hoạt động tăng cao, đảm bảo vận hành dài ngày miễn phí.

### Các đánh đổi thiết kế kỹ thuật (Trade-offs)

| Quyết định chọn (A) thay vì (B) | Được gì | Cái giá phải trả | Khi nào cần đổi hướng |
|:---|:---|:---|:---|
| **Chọn `LightGBM` 29 cây đơn điệu chạy trực tiếp trên CPU Python thay vì mạng sâu (GNN/Transformer) hoặc biên dịch `Treelite / GPU`** | Bảo đảm `100%` ràng buộc vật lý `monotone_constraints`, suy luận cả bang trong `~50 ms` mà không cần GPU và giữ quy trình đóng gói Docker cực gọn. | Không nắm bắt được hiệu ứng lan truyền sóng kẹt xe theo chuỗi không gian-thời gian giữa các nút giao lân cận như mô hình đồ thị thần kinh (Spatio-Temporal GNN). | Khi có luồng dữ liệu tốc độ GPS thời gian thực từng phút trên toàn mạng đường và cần dự báo lan truyền ùn tắc dây chuyền sau tai nạn. |
| **Lấy thời tiết 2 lớp (`164` điểm lưới `0,4°` + `knn_ridge` + `150` ô xe chạy) thay vì gọi trực tiếp `2.292` ô mỗi 15 phút** | Cắt lưu lượng gọi API từ `~220.000 lượt/ngày` xuống `< 9.000 lượt/ngày` (miễn phí `0 USD`), trong khi vùng có xe đang chạy vẫn nhận dữ liệu đo trực tiếp. | Các ô vùng xa ngoài phạm vi đội xe chịu sai số nội suy không gian (`MAE` mưa `~0,024`) cho tới khi có xe đi vào và kích hoạt Lớp 2. | Khi doanh nghiệp mua gói API thời tiết trả phí không giới hạn hoặc tự vận hành lưới radar thời tiết cục bộ. |
| **Cổng hành lang `Active-Corridor + Lazy Dirty Sync` kết hợp trễ bất đối xứng (xấu áp ngay, tốt đợi 2 chu kỳ) thay vì customize mọi chu kỳ** | Tiết kiệm `76% - 100%` lượt chạy C++ Customize 12 luồng vô ích cho nhiễu nhỏ hoặc bão ở thành phố xa, ngăn hiện tượng lộ trình nhấp nháy qua lại. | Khi mưa tạnh hẳn, hệ thống giữ trọng số đường chậm bảo thủ thêm 1 chu kỳ (`~15 phút`), và truy vấn đầu tiên bất ngờ chọc vào vùng bão xa đang hoãn (`cch_lazy_dirty`) phải chờ `~5 - 8 giây` đồng bộ. | Khi tần suất truy vấn ngẫu nhiên phủ kín đều mọi hạt của bang ở mọi phút (lúc đó mặt nạ hành lang tiến tới toàn bang nên customize định kỳ đơn giản hơn). |
| **Giữ nhãn tổng hợp `BPR x FHWA` (trọng số mẫu `0,5`) cho 3 hạng đường nội đô thay vì chỉ áp mô hình lên riêng cao tốc** | Tránh lỗi định tuyến lách láo: nếu chỉ làm chậm cao tốc khi mưa lớn mà giữ nguyên tốc độ đường dân cư `1,0`, thuật toán sẽ xúi xe tải rẽ khỏi cao tốc lao hàng loạt vào đường phố nhỏ. | Nhãn của 3 hạng đường nội đô là xấp xỉ công thức giao thông chứ không phải tốc độ đo thật từ cảm biến mặt đường. | Khi mua được dữ liệu tốc độ thăm dò thương mại (floating-car GPS probe data như INRIX / HERE) phủ khắp đường nội đô. |

### Điểm yếu và nợ kỹ thuật còn tồn tại
- **Độ phủ không gian của trạm cảm biến tập trung ở hành lang đô thị phía Tây:** Có `27` ô lưới quanh trục đô thị Seattle - Tacoma chứa vòng từ huấn luyện trên tổng `2.292` ô đường toàn bang; các ô đèo xa suy rộng qua đặc trưng `is_urban`, hạng đường và thời tiết tại chỗ (kiểm chứng bỏ-một-ô-ra trên tập `valid` cho thấy MAE tăng nhẹ `+4,1%`).
- **Chưa ghép luồng sự cố giao thông tức thời (Incident / Crash Nowcasting):** Mô hình hiện dự báo theo thời tiết và khung giờ cao điểm, chưa đọc luồng cảnh báo tai nạn hay công trường đóng làn đột xuất theo từng phút của WSDOT (đã tách sang kế hoạch Phase 9).
