# Báo cáo Phase 7 — Giai đoạn 4: Chi phí Tổng quát (Generalized Cost), Ràng buộc Xe tải & Nhiên liệu theo Tải trọng

## 1. Tổng quan mục tiêu và phạm vi

Giai đoạn 4 mở rộng hệ thống định tuyến C++ CCH và bộ giải điều phối PDPTW Hybrid từ bài toán tối ưu thời gian di chuyển sang bài toán tối ưu **chi phí vận hành tổng quát (Generalized Monetary Cost)** trên toàn mạng đường bang Washington, đồng thời giữ nguyên độ chính xác thời gian thực tế (`time_s`) cho kiểm tra khung giờ (Time Windows) và cam kết `O(1)` khi đánh giá chèn điểm trong ALNS/Regret-k:

1. **Biểu phí cầu đường thực tế WSDOT** ([wsdot_tolls.yaml](file:///d:/Project/Google%20Maps/config/wsdot_tolls.yaml), [tolls.py](file:///d:/Project/Google%20Maps/app/routing/tolls.py)): SR-520 Bridge, SR-99 Tunnel, Tacoma Narrows Bridge (chỉ thu chiều Đông EB), I-405 ETL và SR-167 HOT theo khung giờ Seattle (`America/Los_Angeles`), ngày thường/cuối tuần, phương thức thanh toán (`good_to_go` mặc định / `pay_by_mail`) và hệ số nhân theo số trục xe.
2. **Ràng buộc vật lý & pháp lý xe tải từ OSM** ([cch_restrictions.h](file:///d:/Project/Google%20Maps/include/routing/cch_restrictions.h), [osm_parser.cpp](file:///d:/Project/Google%20Maps/src/preprocessing/osm_parser.cpp), `data/cch_arc_restrictions.bin`): chiều cao (`maxheight`), tải trọng (`maxweight`), chiều dài (`maxlength`), cấm xe tải (`hgv=no`), đường giao hàng nội bộ (`hgv=destination` / `access=private`), cấm hàng nguy hiểm (`hazmat=no`), đường thu phí (`toll`) và mặt cắt cổng thu phí WSDOT.
3. **Định tuyến CCH đa hồ sơ xe & giải nén kênh phụ thưa `< 10 MB` RAM** ([cch_endpoints.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_endpoints.cpp), [cch_matrix.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_matrix.cpp)): giữ RAM của `routing_api` ở mức **6,47 GiB / 7,62 GiB** trong giới hạn 8 GB của Docker Desktop.
4. **Hàm mục tiêu PDPTW `O(1)` theo tải trọng thực tế trên xe & phí bến bãi** ([evaluator.h](file:///d:/Project/Google%20Maps/include/vrp/evaluator.h), [evaluator.cpp](file:///d:/Project/Google%20Maps/src/vrp/evaluator.cpp), [regret_insert.cpp](file:///d:/Project/Google%20Maps/src/vrp/regret_insert.cpp), [alns_solver.cpp](file:///d:/Project/Google%20Maps/src/vrp/alns_solver.cpp)): nhiên liệu rỗng + nhiên liệu tăng thêm theo tấn-km (`L_empty + beta_load * ton`), phí cầu đường, phí bốc xếp (`handling_fee_usd`), phí bến bãi có khử trùng lặp khi nhiều đơn dùng chung điểm dừng liên tiếp (`pickup_dock_fee_usd`, `delivery_dock_fee_usd`) và phụ phí xe lạnh (`reefer_cost_per_hour`).

> **Phân tách với Phase 8:** Các endpoint thống kê vận hành phục vụ truy vấn LLM & RAG chưa triển khai ở Giai đoạn 4 mà được để dành sang Phase 8 để thiết kế đồng bộ với kiến trúc truy xuất ngữ cảnh.

---

## 2. Các hạng mục kỹ thuật đã triển khai

### 2.1. Trích xuất ràng buộc OSM & biểu phí WSDOT (`cch_arc_restrictions.bin`)

- **Bộ đọc đơn vị Bắc Mỹ & hệ mét** ([osm_parser.h](file:///d:/Project/Google%20Maps/include/osm_parser.h), [osm_parser.cpp](file:///d:/Project/Google%20Maps/src/preprocessing/osm_parser.cpp)):
  - `parseOsmHeightCm`, `parseOsmLengthCm`: đọc cả mét (`4.1 m`) và feet-inches chuẩn Mỹ (`13'6"`, `14 ft 2 in`).
  - `parseOsmWeight100Kg`: đọc tấn mét (`t`), `kg`, `lbs` và `short tons` Mỹ (`st`, `tons` -> `907,185 kg`).
  - Phân tách chính xác `access=private` sang cờ `ARC_RESTR_HGV_DEST` (cho phép xe giao hàng tiếp cận kho/khách hàng ở đầu/cuối lộ trình nhưng gắn phí phạt chống đi tắt xuyên khu nội bộ).
- **Sidecar nhị phân `data/cch_arc_restrictions.bin`** ([cch_serializer.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_serializer.cpp), [main.cpp](file:///d:/Project/Google%20Maps/src/preprocessing/main.cpp)):
  - Sinh bằng lệnh `./build_linux/cch_parser --emit-arc-restrictions-only data/washington-261127.osm.pbf data` trong `51,28s` với **0 sai lệch đỉnh/trọng số** trên toàn bộ **53.283.262** cung CCH.
  - Tổng cộng **3.817.715** bản ghi cung có hướng mang thuộc tính hạn chế/thu phí: `height=5.649`, `weight=5.658`, `hgv_no=1.002.578`, `hgv_dest=2.769.269`, `hazmat_no=271`, `toll_gantry=4.325`.
  - Trong [wsdot_tolls.yaml](file:///d:/Project/Google%20Maps/config/wsdot_tolls.yaml), `default_osm_toll_usd` đặt bằng `0.00` để các đoạn mặt cầu gắn `toll=yes` trên OSM không bị cộng trùng phí nhiều lần, trong khi phí thực tế được thu đúng 1 lần tại mặt cắt trạm thu phí WSDOT (`gantry_id`).

### 2.2. Định tuyến CCH Chi phí Tổng quát & Quản lý bộ nhớ `< 7,0 GiB`

- **Tùy biến trọng số chi phí tổng quát (`customizeProfileMetric`)** ([cch_endpoints.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_endpoints.cpp)):
  - Quy đổi mỗi cung gốc sang đơn vị milli-USD kết hợp chi phí thời gian xe/tài xế, nhiên liệu rỗng điều chỉnh theo loại đường & mức kẹt xe (`gamma`), hao mòn cơ bản, phí qua trạm WSDOT theo trục xe và phạt đường `hgv=destination`; các cung vi phạm giới hạn vật lý/pháp lý hoặc `avoid_tolls` bị gán `W_INF`.
  - Duyệt tuần tự hai con trỏ `O(1)` trên mảng `arc_restrictions.entries` đã sắp xếp theo `(arc_id, is_upward)`, kết hợp đa luồng và bộ đệm LRU trên đĩa `/tmp/cch_prof_cache` (kèm `POSIX_FADV_DONTNEED` trên Linux để không chiếm page cache của container).
  - Dùng chung bể tối đa **2 vùng đệm `CCHMetric` động** giữa luồng cập nhật thời tiết (`applyWeatherGridOverrides`) và luồng tùy biến hồ sơ xe (`acquireProfileStagingBuffer`), tránh cấp phát chồng vùng đệm thứ 4.
- **Ma trận đa kênh giải nén thưa theo tổ tiên (`computeCCHMatrixForProfile`)** ([cch_matrix.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_matrix.cpp)):
  - Chỉ giải nén các kênh phụ (`time_s`, `dist_m`, `energy_dist_m`, `toll_usd`) trên tập nút tổ tiên trong cây loại trừ của `N` điểm dừng (`AuxArcVal`), giữ thời gian di chuyển thực `time_s` tách biệt hoàn toàn với trọng số chi phí dùng chọn đường.
  - Giới hạn `g_state_pool` còn 1 vùng đệm tái sử dụng và giới hạn luồng quét vết khi `N > 1.000.000` đỉnh để triệt tiêu đột biến bộ nhớ.

### 2.3. Bộ giải PDPTW `O(1)` theo Tải trọng & Đa Hồ sơ Xe

- **Ghép đoạn `SegDesc` trong `O(1)`** ([evaluator.h](file:///d:/Project/Google%20Maps/include/vrp/evaluator.h), [evaluator.cpp](file:///d:/Project/Google%20Maps/src/vrp/evaluator.cpp)):
  - Mở rộng `SegDesc` với `energy_dist_m`, `weighted_energy_ton_m`, `toll_usd`, `dock_handling_usd`, `first_mat_idx`, `last_mat_idx` và `last_stop_dock_usd`.
  - Khi ghép hai đoạn `A + B`, công thức dịch tải tuyến tính `A.weighted_energy_ton_m + B.weighted_energy_ton_m + load_after(A) * (edge_energy(A->B) + B.energy_dist_m)` giữ nguyên độ phức tạp `O(1)` tuyệt đối, đồng thời khử trùng lặp `dock_fee` nếu điểm cuối của `A` trùng `matrix_idx` với điểm đầu của `B` cùng loại lấy/giao.
  - Tự động khuyến khích giao đơn hàng nặng (ví dụ 10 tấn) trước đơn hàng nhẹ (50 kg) khi hai điểm giao có cùng quãng đường để giảm tấn-km tiêu thụ nhiên liệu.
- **Đa ma trận theo hồ sơ đội xe** ([regret_insert.cpp](file:///d:/Project/Google%20Maps/src/vrp/regret_insert.cpp), [alns_solver.cpp](file:///d:/Project/Google%20Maps/src/vrp/alns_solver.cpp), [planner.py](file:///d:/Project/Google%20Maps/app/vrp/planner.py)):
  - `solvePdptwHybridMulti` và `insertOrdersFastMulti` tra cứu đúng ma trận `VrpMatrixView` gắn với `routing_profile_idx` của từng xe.
  - Đội xe được gom nhóm tự động theo chữ ký vật lý/cầu đường đã lượng tử hóa (`profile_signature_for_vehicle`), đồng bộ đầy đủ `session.profile_matrices` cả khi khởi tạo ca (`day-start`), chèn đơn động (`orders/add`), cập nhật lô (`batch-update`) và đồng bộ thời tiết.
  - API `POST /route/coords` và `POST /route/matrix` ([main.py](file:///d:/Project/Google%20Maps/app/main.py)) bổ sung các tham số tùy chọn `profile`, `weight_kg`, `height_m`, `length_m`, `axles`, `hazmat`, `avoid_tolls`, `payment_method` mà vẫn tương thích ngược 100% khi không truyền.

---

## 3. Kết quả kiểm thử nghiệm thu

1. **C++ Unit & Differential Oracle Tests** (`./build_linux/test_phase7_generalized_cost`, `./build_linux/test_vrp_solver`):
   - `test_phase7_generalized_cost`: **PASSED** toàn bộ (bộ đọc đơn vị Mỹ/mét; né gầm cầu thấp, đánh đổi trạm thu phí, phạt `hgv=destination`, đọc/ghi `cch_arc_restrictions.bin`; đối chiếu `SegDesc O(1) == naiveEvaluateRoute` khớp `< 1e-6` trên `1.000/1.000` phép thử ngẫu nhiên; ưu tiên giao đơn nặng 10 tấn trước đơn nhẹ 50 kg).
   - `test_vrp_solver`: **PASSED** toàn bộ (`10.000/10.000` phép chèn khớp tuyệt đối với `NaiveRouteChecker`; gap `0,00%` so với nghiệm vét cạn; benchmark 300 đơn `unserved=0` trong `10.673,7 ms`, chèn nhanh 20 đơn trong `40,82 ms`).
2. **Python & Live HTTP Business Logic Suite** (`pytest` chạy trực tiếp trên cụm Docker `routing_nginx` + `routing_api` + `routing_redis`):
   - Phạm vi chạy: `test_phase7_stage4_costs.py`, `test_phase7_service.py`, `test_vrp_stage2b1.py`, `test_vrp_batch_and_dedup.py`, `test_vrp_stage2.py`, `test_vrp_stage1.py`, `test_vrp_phase61c.py` (bỏ qua 3 test giả lập/nạp trùng đồ thị 4,5 GB: `test_live_washington`, `test_5_tier_geocoding_and_confirm_loop`, `test_02_storm_toggle`).
   - Kết quả: **`29 passed, 0 failed`** (`366,08s`), bao gồm kịch bản `0` xe khả dụng, khóa lộ trình 30 phút `live_freeze`, mở khóa `pre_shift`, chèn đơn động tiêu chuẩn vs hỏa tốc, xuất/nhập XLSX, áp hệ số tốc độ ML Phase 7 và truy xuất hình học lộ trình xe.
3. **Kiểm tra trực tiếp API định tuyến/ma trận & RAM Docker**:
   - `POST /route/coords` qua cầu Tacoma Narrows (`profile="van_light"`): chiều Đông EB `toll_usd = 4.5`, chiều Tây WB `toll_usd = 0.0`.
   - `POST /route/matrix` hai đầu cầu Tacoma Narrows (`profile="box_truck"`): `toll_usd[0][1] = 4.5`, `toll_usd[1][0] = 0.0`.
   - Mức tiêu thụ bộ nhớ của container sau toàn bộ chuỗi kiểm thử: **`routing_api: 6.471GiB / 7.621GiB`** (thấp hơn ngưỡng mục tiêu `< 7,0 GiB`).

---

## 4. Giới hạn kỹ thuật & Đánh đổi hiện tại

- **Tính tương đối của mô hình nhiên liệu:** Công thức `L_empty + beta_load * ton` (tham chiếu định mức trung bình EPA/NACFE theo hạng xe) kết hợp hệ số loại đường và mức kẹt xe giúp bộ giải sắp xếp thứ tự giao hàng nặng trước nhẹ sau hợp lý trong `O(1)`, nhưng **chưa đưa vào độ dốc mặt đường (DEM)** và không phản ánh tình trạng kỹ thuật riêng của từng đầu máy.
- **Lượng tử hóa hồ sơ xe khi tính ma trận:** Để không phải chạy lại CCH 53,28 triệu cung cho từng biển số xe có thông số chênh nhau vài cm hay vài trăm kg, các xe được gom nhóm theo bậc giới hạn vật lý và số trục (`profile_signature_for_vehicle` trong [tolls.py](file:///d:/Project/Google%20Maps/app/routing/tolls.py)). Các khác biệt chi phí riêng của từng xe vẫn được tính chính xác ở bước đánh giá tuyến PDPTW.
- **Dữ liệu hạn chế phụ thuộc độ đầy đủ của OpenStreetMap:** Các biển cấm tải hoặc chiều cao gầm cầu mới cắm ngoài thực địa nhưng chưa được cộng đồng cập nhật thẻ `maxheight`/`maxweight`/`hgv` trên OSM `washington-261127.osm.pbf` sẽ chưa thể tự động chặn.

> Tổng hợp số đo hiệu năng nằm tại [`../../bench/03-cch-matrix/matrix-and-memory-benchmarks.md`](../../bench/03-cch-matrix/matrix-and-memory-benchmarks.md) và [`../../bench/04-vrp-pdptw/pdptw-solver-benchmarks.md`](../../bench/04-vrp-pdptw/pdptw-solver-benchmarks.md).
