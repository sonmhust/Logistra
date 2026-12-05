# Phase 6.1 — Báo cáo Hệ thống Điều phối Đội xe Động Có Cam kết (DP-PDPTW-C)

> **Phạm vi báo cáo:** Tổng hợp toàn bộ thực thi thực tế của **Phase 6.1-A, 6.1-B, 6.1-C và 6.1-D** trên mạng đường bang Washington (thay thế bản đặc tả tiền triển khai cũ).

---

## 1. Bài toán thực tế & Lý do tự viết lõi giải bằng C++17

Hệ thống giải bài toán **Dynamic Periodic Pickup & Delivery Problem with Time Windows and Commitment (DP-PDPTW-C)**:
- Mỗi đơn hàng là một cặp **Lấy hàng → Giao hàng** (`pickup → delivery`) bắt buộc đi trên cùng một xe, lấy trước giao sau, thỏa mãn 4 chiều dung tích (`weight_kg`, `volume_m3`, `pallets`, `units`), khung giờ cứng/mềm và điều kiện thiết bị chuyên dụng (`reefer`, `liftgate`, `hazmat`...).
- Đơn mới phát sinh liên tục trong ngày và thời gian di chuyển thay đổi theo thời tiết, nhưng **không được xáo trộn các điểm tài xế chuẩn bị ghé trong 30 phút tới** (`freeze_horizon_min = 30`).

### Tại sao đánh giá rồi loại bỏ phương án dùng PyVRP?
Ở giai đoạn thiết kế ban đầu, nhóm đã khảo sát thư viện `PyVRP`: dù hỗ trợ tốt bài toán tĩnh đầu ngày, `PyVRP` không hỗ trợ tự nhiên tiền tố lộ trình đóng băng (`frozen_prefix_len`) kèm hàng đã nằm trên xe, không có hàm chèn đơn tức thời dưới 50 ms chia sẻ chung bộ đánh giá với vòng lặp tối ưu định kỳ, và khó mở rộng sang hàm chi phí nhiên liệu phụ thuộc tải trọng ở Phase 7. Vì vậy toàn bộ bộ giải đã được viết trực tiếp bằng **C++17** trong `src/vrp/` và gắn vào Python qua `pybind11` (nhả GIL).

---

## 2. Kiến trúc 4 mảnh ghép đã triển khai

### 2.1. Nền tảng Dữ liệu, Geocoding 5 Tầng & Ma trận CCH 2 Kênh (`Phase 6.1-A`)

1. **Ma trận Nhiều–Nhiều Bucket-CCH & Mở rộng `(N+m) × (N+m)` ([cch_matrix.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_matrix.cpp)):**
   - Trích xuất đồng thời thời gian (`time_s`) và quãng đường thực (`dist_m`) bằng giải nén lười trên cây chứng nhân (`unique_ancestors`), dùng lại vùng nhớ qua `NodeStatePool` và `BucketIndexPool`.
   - Lưu vết cây khử (`fwd_traces`, `bwd_traces`) để khi có thêm $m$ địa điểm mới trong ngày, hàm `expand_cch_matrix` chỉ duyệt đồ thị cho đúng $m$ điểm mới: mở rộng ma trận từ `1.000` lên `1.002` điểm chỉ mất **`124,5 ms`** thay vì `3.648,6 ms`.
2. **Nhập liệu XLSX & Tách Danh mục Đội xe ([xlsx_importer.py](file:///d:/Project/Google%20Maps/app/vrp/xlsx_importer.py), [fleet_store.py](file:///d:/Project/Google%20Maps/app/vrp/fleet_store.py)):**
   - Chuẩn hóa tệp đơn hàng hằng ngày gồm 5 sheet (`Locations`, `Depots`, `Orders`, `OrderItems`, `Rules` — vẫn đọc tương thích ngược nếu có sheet `Vehicles`), chặn ô gộp, kiểm tra khóa ngoại và đối chiếu tổng khối lượng/thể tích chi tiết khớp với đơn tổng; quản lý danh mục loại xe riêng qua giao diện `/fleet`.
   - Kiểm tra trùng mã đơn trong `O(1)` suốt vòng đời phiên bằng tập băm `order_id_set`.
3. **Chuẩn hóa Địa chỉ Mỹ (USPS) & Geocoding 5 Tầng ([us_address.py](file:///d:/Project/Google%20Maps/app/vrp/us_address.py), [geocoder.py](file:///d:/Project/Google%20Maps/app/vrp/geocoder.py), [confirmation_store.py](file:///d:/Project/Google%20Maps/app/vrp/confirmation_store.py)):**
   - Phân giải tuần tự: (1) Tọa độ có sẵn → (2) Tọa độ tài xế đã xác nhận lưu trong `locations_confirmed.sqlite` (chế độ `WAL`) → (3) Khớp chính xác POI/địa chỉ OSM → (4) Nội suy khoảng số nhà TIGER/Line → (5) Trung điểm tên đường gắn cờ `needs_review = True`. Từ chối hoàn toàn tâm vùng ZIP (`ZIP_CENTROID_REJECTED`) và chỉ snap vào `Largest SCC`.

---

### 2.2. Bộ giải C++ Hybrid PDPTW & Ghép đoạn `O(1)` (`Phase 6.1-B`)

- **Đánh giá chèn `O(1)` (`SegDesc` trong [evaluator.h](file:///d:/Project/Google%20Maps/include/vrp/evaluator.h), [evaluator.cpp](file:///d:/Project/Google%20Maps/src/vrp/evaluator.cpp)):**
  - Tiền tính các đoạn tiền tố/hậu tố của mỗi tuyến để mọi phép thử chèn cặp `(pickup, delivery)` kiểm tra khung giờ, tải 4 chiều, ca làm việc, độ dài tuyến tối đa và độ dư thời gian (`slack`) trong `O(1)`, kết hợp dời giờ xuất kho thông minh (ADW) giảm thời gian chờ vô ích.
  - Đối chiếu ngẫu nhiên `10.000` phép chèn với hàm duyệt tuần tự `O(N)`: khớp **`10.000 / 10.000`**.
- **Kết hợp 2 chế độ giải ([regret_insert.cpp](file:///d:/Project/Google%20Maps/src/vrp/regret_insert.cpp), [alns_solver.cpp](file:///d:/Project/Google%20Maps/src/vrp/alns_solver.cpp)):**
  - *Lập lịch đầu ngày (`solvePdptwHybrid`):* Chạy đa luồng `Multi-Start` (`std::async`), dựng nghiệm bằng `k-Regret`, chủ động cắt giảm số xe mở ca (`tryReduceFleet`), phá hủy–sửa chữa bằng `ALNS` (5 toán tử Destroy: `Shaw`, `Worst`, `Random`, `Weighted Route`, `Cluster`; 4 toán tử Repair `Regret-k`; chấp nhận nghiệm bằng `LAHC`), tìm kiếm cục bộ `M1..M4` (`M4` chỉ cắt tráo đuôi tại điểm thùng xe rỗng `load == 0`) và đẩy đơn khó bằng `AGES`.
  - *Chèn nhanh trong ngày (`insertOrdersFast`):* Giữ nguyên thứ tự các điểm cũ, chèn 20 đơn mới trong **`~40,8 ms`**.

---

### 2.3. Điều phối Cuốn chiếu Trong ngày & Cổng Lợi ích Đơn Khẩn (`Phase 6.1-C`)

- **Vùng đóng băng cam kết 30 phút (`compute_frozen_prefixes` trong [planner.py](file:///d:/Project/Google%20Maps/app/vrp/planner.py)):** Mọi điểm dừng đã hoàn thành, đang đi tới hoặc có giờ dự kiến đến trong vòng 30 phút sắp tới đều bị khóa cứng ở đầu tuyến; các đơn đã lấy hàng lên xe nhưng chưa giao bị ghim cố định vào chiếc xe đó.
- **Phân luồng đơn thường vs đơn khẩn:** Đơn thường phát sinh trong ca tự động đưa vào `Next-Day Backlog` để giữ ổn định lịch chạy; chỉ đơn hỏa tốc (`is_urgent = True`) mới xét chèn ngay và chỉ nhận nếu chi phí biên phát sinh không vượt quá phụ phí hỏa tốc (`marginal_cost <= express_fee`), nếu chưa chèn được thì xếp vào hàng đợi `Deferred` quản lý bằng Bucketed Min-Heap theo hạn sống `TTL`.

---

### 2.4. Khoanh vùng Tác động Thời tiết, Tăng tốc Wave Bão & Đẩy Lộ trình Nhẹ (`Phase 6.1-D`)

- **Tái tối ưu có khoanh vùng (`Scoped Re-optimization`):** Khi trọng số đường thay đổi, từng xe được mô phỏng lại giờ đến để phân làm 3 mức: `UNAFFECTED` (`< 3 phút` — khóa nguyên tuyến), `SOFT_DRIFT` (`3–10 phút`, không trễ hẹn — chỉ cập nhật ETA), và `IMPACTED` (`≥ 10 phút` hoặc trễ khung giờ — mới mở phần đuôi chưa đóng băng để xếp lại).
- **Đồng bộ thời gian thực qua `route_epoch.route_seq` ([event_hub.py](file:///d:/Project/Google%20Maps/app/vrp/event_hub.py)):** SSE/WebSocket chỉ bắn gói tin báo hiệu ~`180 bytes`; giao diện dùng API gộp `/geometry-batch` (kết hợp Redis `MGET` + C++ `route_batch_cch`) giảm thời gian tải hình học 12 xe từ `~1.412 ms` xuống **`~550 ms`**, đồng thời giữ vòng lặp vẽ xe chạy mượt không đứng hình trong lúc chờ máy chủ tính đường mới.

---

## 3. Giới hạn tại thời điểm kết thúc Phase 6.1 (Đã giải quyết ở Phase 7)

1. Lúc kết thúc Phase 6.1, hệ số thời tiết vẫn đọc từ bảng quy tắc tĩnh của Phase 5 và áp chung cho cả ô lưới → đã được thay bằng mô hình LightGBM theo từng cặp `(ô, loại đường)` ở **Phase 7.1–7.3**.
2. Chi phí quãng đường ở Phase 6.1 mới tính phẳng `cost_per_km * km` và dùng chung một đồ thị ô tô con cho mọi xe → đã được nâng cấp lên ràng buộc xe tải OSM, phí cầu đường WSDOT và nhiên liệu phụ thuộc tải trọng ở **Phase 7.4**.

> Xem số liệu thực nghiệm chi tiết tại [phase-6.1-simulation-results.md](./phase-6.1-simulation-results.md) và [`../../bench/04-vrp-pdptw/pdptw-solver-benchmarks.md`](../../bench/04-vrp-pdptw/pdptw-solver-benchmarks.md).
