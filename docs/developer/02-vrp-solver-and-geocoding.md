# Module 2: Bộ giải điều phối động DP-PDPTW-C và giải mã địa chỉ 5 tầng

## Định vị tài liệu

1. **Mô tả & Đối tượng đọc:** Đặc tả kỹ thuật của luồng nhập liệu vận hành và bộ giải tối ưu tổ hợp C++17: từ kiểm định bảng tính Excel, chuẩn hóa địa chỉ Mỹ (USPS) + geocoding 5 tầng trên SQLite FTS5/WAL, cấu trúc ghép đoạn tuyến `SegDesc O(1)` có nhiên liệu phụ thuộc tải trọng cho tới khung giải `k-Regret + Multi-start ALNS/LAHC`, khóa tiền tố 30 phút và tái tối ưu khoanh vùng. Dành cho kỹ sư thuật toán VRP, kỹ sư backend Python/C++ và tác giả dự án.
2. **Vị trí trong sản phẩm & Liên kết:** Nằm ở tầng quyết định lập lịch (dưới [Tổng quan kiến trúc Developer](./00-architecture-overview.md)). Module này tiêu thụ ma trận 4 kênh `(time_s, dist_m, toll_usd, energy_dist_m)` từ [Module 1: Routing & Matrix Engine](./01-routing-and-matrix-engine.md), nhận sự kiện trượt ETA khi thời tiết đổi từ [Module 3: Weather ML & Corridor Gate](./03-weather-ml-and-corridor-gate.md) và phát kết quả lịch trình qua `VehicleEventHub` ở [Module 4: Serving & Frontend](./04-serving-bridge-and-frontend.md). Bản giải thích cho khách hàng nằm tại [Module 2 Phi kỹ thuật](../non-tech/02-xep-lich-va-dieu-phoi-dong.md).
3. **Độ xác thực & Giá trị sử dụng:** Được kiểm chứng bằng bộ Oracle Teacher đối chiếu `10.000 / 10.000` phép ghép đoạn `O(1)` với hàm duyệt `O(N)` và nghiệm vét cạn chính xác (`0,00%` sai lệch tại [test_vrp_solver.cpp](file:///d:/Project/Google%20Maps/tests/cpp/test_vrp_solver.cpp)), cùng các bài kiểm thử mô phỏng nhiều ngày D0 - D3 ([phase-6.1-simulation-results.md](../reports/phase-6.1-simulation-results.md)) và benchmark tại [04-vrp-pdptw](../../bench/04-vrp-pdptw/pdptw-solver-benchmarks.md).

## Mô tả từng thành phần nhỏ trong Module 2

### 1. Danh mục đội xe `FleetTypeCatalogStore` (SQLite WAL) và bộ kiểm định `xlsx_importer`
- **Nhiệm vụ:** Lưu trữ bền vững thông số vật lý/chi phí của từng dòng xe thương mại và chặn đứng các tệp kế hoạch Excel lỗi cấu trúc trước khi đẩy vào bộ giải C++.
- **Cơ chế chính:** `FleetTypeCatalogStore` lưu bảng `vehicle_types` trên SQLite chế độ `WAL` (`cap_weight_kg`, `cap_volume_m3`, `cap_pallets`, `cap_units`, `features_json`, `height_m`, `max_gross_weight_kg`, `axles`, `empty_fuel_l_per_km`, `load_fuel_l_per_ton_km`, `allow_tolls`) và bung danh sách xe mở ca hàng ngày sau khi trừ số xe nghỉ bảo dưỡng (`VehicleOffOverride`). Bộ đọc `import_vrp_workbook` kiểm tra 5 sheet (`Locations`, `Depots`, `Orders`, `OrderItems`, `Rules`): chặn sớm ô gộp `merged_cells`, kiểm tra trùng mã đơn trong `O(1)` bằng tập băm và đối chiếu tổng khối lượng/thể tích giữa `OrderItems` với `Orders`.
- **Mã nguồn:** [fleet_store.py](file:///d:/Project/Google%20Maps/app/vrp/fleet_store.py), [xlsx_importer.py](file:///d:/Project/Google%20Maps/app/vrp/xlsx_importer.py), [schemas.py](file:///d:/Project/Google%20Maps/app/vrp/schemas.py).

### 2. Bộ chuẩn hóa địa chỉ USPS và Geocoding 5 tầng (`WA5TierGeocoder`)
- **Nhiệm vụ:** Chuyển địa chỉ văn bản tại bang Washington sang tọa độ đã gắn mặt đường thuộc `Largest SCC` mà không gọi API bản đồ trả phí bên ngoài.
- **Cơ chế chính:** Chuẩn hóa chuỗi theo quy ước bưu chính Mỹ USPS (chuẩn hóa hướng `N/NE/SW`, hậu tố đường `St/Ave/Blvd`, lọc bỏ `Suite/Apt`, khóa vùng mã ZIP bang Washington `98000 - 99499`), sau đó phân giải tuần tự qua 5 tầng:
  1. Tọa độ `(lat, lon)` hợp lệ cấp sẵn trong tệp.
  2. Tọa độ cổng kho thực tế đã được tài xế xác nhận trong `locations_confirmed.sqlite` (SQLite `WAL`).
  3. Tìm kiếm toàn văn FTS5 đã lọc ký tự đặc biệt trên `database.sqlite` (`445.000` POIs và địa chỉ OSM).
  4. Nội suy khoảng số nhà chẵn/lẻ kiểu TIGER/Line trên đoạn đường khớp tên.
  5. Trung điểm tên đường (gắn cờ `needs_review = True`). Tuyệt đối cấm rơi về tâm vùng mã ZIP (rộng `10 - 50 km`) để không làm sai lệch ma trận thời gian của cả đội xe.
- **Mã nguồn:** [us_address.py](file:///d:/Project/Google%20Maps/app/vrp/us_address.py), [geocoder.py](file:///d:/Project/Google%20Maps/app/vrp/geocoder.py), [confirmation_store.py](file:///d:/Project/Google%20Maps/app/vrp/confirmation_store.py), [geocoding_db.cpp](file:///d:/Project/Google%20Maps/src/geocoding_db.cpp).

### 3. Cấu trúc đoạn tuyến `SegDesc` đánh giá `O(1)` có nhiên liệu theo tải và khử trùng `dock_fee`
- **Nhiệm vụ:** Cho phép bộ giải ALNS kiểm tra tính khả thi và độ lệch tổng chi phí của một phép chèn hoặc nối đoạn lộ trình trong thời gian hằng số `O(1)` thay vì duyệt lại `O(N)` qua toàn bộ điểm dừng trên xe.
- **Cơ chế chính:** Mỗi đoạn tiền tố/hậu tố lưu sẵn trong `SegDesc` thời lượng di chuyển, cửa sổ giờ xuất phát khả thi (`earliest_start`, `latest_start`, hỗ trợ dịch giờ khởi hành khỏi kho để triệt tiêu thời gian chờ vô ích ở điểm đầu), véc-tơ tải 4 chiều, tổng phí cầu đường, phí bốc dỡ và đại lượng tích lũy **tấn-mét năng lượng (`weighted_energy_ton_m`)**. Khi nối đoạn `A` với đoạn `B` trong lúc trên thùng xe đang có sẵn khối lượng hàng dư `load_after(A)`, phần tấn-mét tăng thêm trên toàn đoạn `B` được cộng tuyến tính một bước: `A.weighted_energy + B.weighted_energy + load_after(A) * (edge_energy(A->B) + B.energy_dist)`, tự động ép bộ giải ưu tiên giao đơn nặng trước đơn nhẹ. Nếu điểm cuối của `A` và điểm đầu của `B` có cùng chỉ số vị trí kho (`matrix_idx`), phép nối tự trừ một lần `dock_fee` để không thu trùng phí vào cổng.
- **Mã nguồn:** [types.h](file:///d:/Project/Google%20Maps/include/vrp/types.h), [evaluator.h](file:///d:/Project/Google%20Maps/include/vrp/evaluator.h), [evaluator.cpp](file:///d:/Project/Google%20Maps/src/vrp/evaluator.cpp).

### 4. Khung giải đa luồng `solvePdptwHybridMulti` (`k-Regret` + `ALNS/LAHC` + Local Search `M1..M4`)
- **Nhiệm vụ:** Giải bài toán PDPTW đội xe không đồng nhất đầu ngày với mục tiêu cực tiểu hóa tổng chi phí thực tế (phí mở ca xe + lương giờ + dầu rỗng + dầu theo tải + cầu đường + bến bãi + phạt trễ mềm + phạt bỏ đơn).
- **Cơ chế chính:** Chạy song song nhiều luồng khởi tạo độc lập (`std::async`, mặc định `num_starts = 4`): dựng nghiệm ban đầu bằng `k-Regret Insertion`, ép giảm số đầu xe xuất bến bằng `tryReduceFleet` + AGES ejection, rồi cải thiện qua vòng lặp **ALNS** (5 toán tử Destroy + 4 toán tử Repair cập nhật trọng số Roulette Wheel mỗi 50 vòng) kết hợp tiêu chuẩn chấp nhận nghiệm **Late Acceptance Hill Climbing (LAHC)** (bền vững và ít tham số nhạy cảm hơn Simulated Annealing) cùng 4 toán tử tìm kiếm cục bộ bảo toàn cặp Lấy-Giao `M1..M4` (trong đó toán tử tráo đuôi 2 xe `M4` bị khóa chỉ cho cắt tại đúng vị trí thùng xe rỗng `load == 0` để không bao giờ chia cắt điểm lấy và điểm giao của cùng một đơn sang hai xe khác nhau). Khi báo lý do đơn không xếp được, bộ chèn ưu tiên giữ đúng mã `TIME_WINDOW_INFEASIBLE` nếu đã có khe đủ tải trọng nhưng trượt khung giờ, không để khe sau ghi đè nhầm thành `CAPACITY_EXCEEDED`.
- **Mã nguồn:** [regret_insert.cpp](file:///d:/Project/Google%20Maps/src/vrp/regret_insert.cpp), [alns_solver.h](file:///d:/Project/Google%20Maps/include/vrp/alns_solver.h), [alns_solver.cpp](file:///d:/Project/Google%20Maps/src/vrp/alns_solver.cpp).

### 5. Khóa tiền tố cam kết 30 phút (`frozen_prefix_len`), chèn đơn nhanh và `Scoped Re-opt`
- **Nhiệm vụ:** Điều phối động trong ca chạy thực tế mà không làm xáo trộn các điểm tài xế sắp tới và không tốn thời gian giải lại toàn đội xe cho các biến động nhỏ.
- **Cơ chế chính:** Tại mốc giờ hiện tại `current_time_s`, mọi điểm dừng có giờ đến nằm trong cửa sổ `freeze_horizon_s` (`1800 giây = 30 phút`) đứng đầu tuyến được đóng băng qua `frozen_prefix_len`, và các đơn đã lấy hàng lên thùng nhưng chưa giao bắt buộc giữ nguyên trên chính chiếc xe đó. Đơn mới phát sinh gọi `insertOrdersFastMulti` (`~2 ms/đơn`): nếu `marginal_cost <= express_fee` thì nhận ngay (`ACCEPTED`); nếu tạm thời chưa chèn được nhưng còn hạn thử lại thì đẩy vào hàng đợi `deferred_queue` (thử lại theo vòng tròn FIFO có gắn trần TTL để đẩy sang `next_day_backlog` nếu hết ca). Khi thời tiết cập nhật bản đồ mới, bộ lập lịch quét lại lịch trình hiện hành và chỉ mở khóa tái tối ưu cục bộ (`Scoped Re-opt`) cho những xe bị trượt ETA `>= 10 phút` hoặc phát sinh vi phạm khung giờ mới.
- **Mã nguồn:** [planner.py](file:///d:/Project/Google%20Maps/app/vrp/planner.py), [session_store.py](file:///d:/Project/Google%20Maps/app/vrp/session_store.py).

## Dẫn chứng kiểm thử và hiệu năng thực nghiệm (Evidence)

- **Kiểm chứng toán học `SegDesc O(1)` và Exact Brute-Force Oracle:** Trong [test_vrp_solver.cpp](file:///d:/Project/Google%20Maps/tests/cpp/test_vrp_solver.cpp), `10.000 / 10.000` phép đánh giá đoạn ngẫu nhiên (kể cả dịch giờ khởi hành ADW và khử trùng phí bến bãi) và `1.000 / 1.000` phép thử nhiên liệu theo tải khớp sai số `< 1e-6` so với hàm duyệt tuần tự `O(N)`; trên các bài toán nhỏ đối chiếu với nghiệm vét cạn toàn cục đạt khoảng cách tối ưu `0,00%`.
- **Hiệu quả chi phí và tốc độ trên dữ liệu bang Washington:**
  - Trên bộ `wa_stress_200_orders.xlsx` (200 đơn, 53 điểm dừng, 12 xe thuộc 3 nhóm xe tải), nghiệm ALNS giảm `30,5%` tổng chi phí so với dựng nghiệm tham lam; thời gian phản hồi HTTP trọn gói trên container đang chạy mất `24,02 giây` ở lượt đầu tiên sau khi bật máy và `15,46 giây` ở lượt Rerun (với cấu hình `time_limit_s = 15s`).
  - Xếp lịch bộ 300 đơn mất `~10,7 giây` C++ solver; chèn đơn khẩn trực tuyến bằng `insertOrdersFast` mất trung bình `~2 ms/đơn` ([pdptw-solver-benchmarks.md](../../bench/04-vrp-pdptw/pdptw-solver-benchmarks.md)).

## Điểm mạnh, đánh đổi thiết kế và điểm yếu kỹ thuật

### Điểm mạnh
- **Đồng nhất tuyệt đối hàm mục tiêu giữa giải đầu ngày và chèn đơn giữa ca:** Cả `solvePdptwHybridMulti` lẫn `insertOrdersFastMulti` đều gọi chung bộ đánh giá `SegDesc` trong C++, tránh hiện tượng bộ chèn nhanh nhận đơn lỗ vốn hoặc vi phạm tải trọng của bộ giải chính.
- **Ổn định lộ trình thực địa có kiểm soát định lượng:** Tham số `stability_penalty_per_change` và `max_changes_per_vehicle` kết hợp `frozen_prefix_len` chặn hiện tượng thuật toán nhảy sang một phương án chỉ rẻ hơn vài xu nhưng đảo lộn toàn bộ thứ tự giao hàng của tài xế.
- **Không phụ thuộc dịch vụ Geocoding đám mây:** Toàn bộ 5 tầng phân giải địa chỉ chạy cục bộ trên SQLite FTS5/WAL với tốc độ vài mili-giây và cơ chế tự học cổng kho qua xác nhận của tài xế.

### Các đánh đổi thiết kế kỹ thuật (Trade-offs)

| Quyết định chọn (A) thay vì (B) | Được gì | Cái giá phải trả | Khi nào cần đổi hướng |
|:---|:---|:---|:---|
| **Chọn Metaheuristic `Multi-start ALNS + LAHC` giới hạn thời gian (`15 - 60s`) thay vì bộ giải chính xác `MIP / Branch-and-Price`** | Xử lý mượt `200 - 300` đơn có tải 4 chiều và nhiên liệu theo tải trong `10 - 15 giây` (giảm `30,5%` chi phí so với tham lam), không bị bùng nổ tổ hợp treo máy. | Không có chứng chỉ cận dưới tối ưu toàn cục (optimality gap proof) trên bộ đơn lớn và kết quả có thể dao động nhẹ một vài phần trăm theo tải CPU khi cắt theo đồng hồ thực `time_limit_s`. | Khi bài toán chỉ có quy mô rất nhỏ (`<= 25` đơn cố định) nhưng hợp đồng đòi hỏi chứng minh nghiệm tối ưu toán học tuyệt đối. |
| **Chọn tiêu chuẩn chấp nhận nghiệm `LAHC` thay vì `Simulated Annealing (SA)`** | Chỉ phụ thuộc duy nhất một tham số độ dài lịch sử `lahc_len`, không phải tinh chỉnh nhiệt độ khởi đầu và hệ số làm nguội dễ gãy khi đơn giá USD của các khách hàng chênh nhau hàng chục lần. | Quá trình hội tụ ở các giây đầu tiên ít tính ngẫu nhiên nhảy xa hơn SA khi bảng lịch sử `lahc_len` còn đồng nhất. | Khi cần thiết kế lịch làm nguội chuyên biệt gắn cố định với một bộ dữ liệu chuẩn duy nhất. |
| **Khóa cứng tiền tố 30 phút (`frozen_prefix_len`) + `Scoped Re-opt` ngưỡng `10 phút` thay vì tái tối ưu toàn cục liên tục** | Bảo vệ an toàn thao tác cho tài xế ngoài đường và chỉ tốn vài chục mili-giây sửa cục bộ những xe bị bão làm trễ hẹn thật sự. | Bỏ qua các nghiệm toàn cục rẻ hơn về mặt toán học nhưng đòi hỏi thu hồi hoặc đổi điểm đến tiếp theo của xe đang chạy. | Khi điều phối đội robot kho tự hành trong nhà (có thể đổi lệnh tức thì từng giây mà không ảnh hưởng tâm lý con người). |
| **Cấm rơi về tâm vùng mã ZIP ở tầng cuối Geocoder thay vì ép trả tọa độ cho `100%` địa chỉ** | Ngăn chặn hoàn toàn sai số vị trí `10 - 50 km` làm hỏng ma trận thời gian và kéo trễ dây chuyền cả tuyến xe tải. | Các dòng Excel khách nhập thiếu tên đường bị đánh dấu `rejected` hoặc `needs_review`, buộc điều phối viên phải sửa tay trước khi chạy. | Không nên đổi ở nghiệp vụ giao hàng xe tải; chỉ nới lỏng nếu làm báo cáo thống kê mật độ đơn hàng khái quát theo vùng bưu chính. |

### Điểm yếu và nợ kỹ thuật còn tồn tại
- **Chưa hỗ trợ đơn hàng tách kiện lên nhiều xe (Split Delivery) và trung chuyển qua trạm (Multi-echelon / Cross-dock):** Mỗi `VrpOrder` hiện là một cặp Lấy-Giao nguyên khối gắn trên một tuyến xe duy nhất.
- **Chưa mô hình hóa độ dốc địa hình (DEM) trong hàm nhiên liệu và luật nghỉ lái xe đường dài (ELD / Hours of Service):** Nhiên liệu mới tính theo khối lượng hàng, hạng đường và hệ số kẹt xe, chưa cộng thế năng leo đèo và chưa tự chèn điểm dừng nghỉ bắt buộc 30 phút sau 8 giờ lái.
- **Kho địa chỉ TIGER/Line và OSM FTS5 tĩnh theo kỳ trích xuất:** Các khu kho mới mở chưa có trên OSM sẽ rơi xuống Tầng 5 (`needs_review`) ở lần giao đầu tiên trước khi được tài xế xác nhận lưu vào Tầng 2.
