# Phase 2 — Báo cáo Triển khai CCH (`arXiv:1402.0402v5`) trên Toàn Bang Washington

> **Ngày hoàn thành:** 2026-11-29
> **Dữ liệu thực nghiệm:** Toàn bang Washington, Hoa Kỳ (`washington-261127.osm.pbf` — **13.041.430 đỉnh**, **26.974.315 cạnh có hướng**, **445.837 POIs**).

---

## 1. Quyết định kiến trúc: Tại sao bỏ hẳn CH để sang CCH?

Contraction Hierarchies (CH) cũ nhúng cứng trọng số thời gian vào bước co đỉnh. Với mạng đường cấp bang (13 triệu đỉnh), mỗi lần thời tiết xấu hay kẹt xe làm đổi tốc độ đường sẽ tốn hàng chục phút dựng lại đồ thị; còn nếu nạp song song cả CH lẫn CCH sẽ tốn thêm hàng trăm MB đến hàng GB RAM vô ích.

Do đó dự án loại bỏ hẳn CH khỏi luồng chạy thật, chỉ giữ thuật toán Dijkstra gốc (`DijkstraBackend` trong [dijkstra_backend.cpp](file:///d:/Project/Google%20Maps/src/routing/dijkstra_backend.cpp)) làm thước đo đối chứng ở tầng test, và cài đặt mới hoàn toàn **Customizable Contraction Hierarchies (CCH)** theo công trình của Dibbelt, Strasser, Wagner (2015):

1. **Sửa triệt để cận dưới BBox của STR-Tree (`minDistSqMeters` trong [snap_tree.cpp](file:///d:/Project/Google%20Maps/src/snap_tree.cpp)):** Nhân $\cos(\text{max\_abs\_lat})$ kèm hệ số an toàn `0,995` → kiểm chứng **10.000 / 10.000 điểm ngẫu nhiên khớp tuyệt đối vét cạn** ($\le 10^{-6}\text{ m}$).
2. **Thứ tự Nested Dissection tự cài ([cch_order.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_order.cpp)):** Cắt đôi đệ quy theo 4 hướng chiếu phẳng (`0°, 45°, 90°, 135°` — Inertial Bisection), kết hợp Minimum Degree cho đồ thị con nhỏ và đánh số lại đỉnh theo rank (`rank(v) == v`).
3. **Cây khử & Lưu tam giác dưới dạng Hybrid ([cch_topology.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_topology.cpp)):** Dùng Union-Find dựng cây khử trong $O(\hat{m}\alpha(n))$. Để cân bằng giữa tốc độ customize và RAM, các cung ở tầng thấp ($\text{level}(x) < 16$) được lưu sẵn danh sách tam giác vào `pre_triangles[]` (`20,85 triệu` tam giác), còn các tầng cao giao 2 con trỏ trực tiếp khi chạy.
4. **Customization có hướng & Truy vấn không dùng Heap ([cch_customizer.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_customizer.cpp), [cch_backend.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_backend.cpp)):** Tách mảng trọng số đi lên `mu[]` và đi xuống `md[]` cho đường một chiều; truy vấn chỉ leo theo mảng cha `parent[]` trên cây khử không tốn chi phí hàng đợi ưu tiên.

---

## 2. Kết quả đo đạc & Kiểm thử đối chứng

- **Kiểm thử vi sai (`test_cch_differential`):** Chạy **327.850 truy vấn** trên 100 đồ thị ngẫu nhiên (đủ các chế độ `L_thresh`, đổi trọng số động và đóng đường `W_INF`) + đối chứng 20 cặp đường dài ngẫu nhiên trực tiếp trên bản đồ bang Washington → **0 sai lệch** so với `DijkstraBackend`.
- **Tiền xử lý toàn bang Washington (`113,71 giây` tổng cộng):**
  - Đọc OSM + nạp SQLite FTS5 (`61,86 MB`): `8,59 s`
  - Dựng đồ thị cơ sở & STR-Tree (`snap_tree.bin` `1,38 GB`): `11,99 s`
  - Tính thứ tự Nested Dissection: `38,09 s`
  - Dựng Topology CCH (`cch_topo.bin` `1,75 GB`, `53.283.262` cung CCH, `max_level = 3.395`): `7,59 s`
  - Basic Customization đơn luồng đầu tiên (`cch_metric.bin` `852,53 MB`): `22,42 s` (về sau giảm xuống `4,94 s` nhờ song song hóa đa nhân).

---

## 3. Giới hạn đánh đổi đã chọn

- Dự án tự cài **Inertial Bisection** thay vì tích hợp thư viện chia đồ thị nặng bên ngoài như FlowCutter hay METIS. Ưu điểm là mã nguồn gọn, tự chủ 100% và chạy xong 13 triệu đỉnh trong 38 giây; đổi lại chiều cao cây khử (`3.395`) lớn hơn so với thứ tự tối ưu từ FlowCutter, nên truy vấn CCH thuần mất vài mili-giây thay vì dưới 0,5 ms. Với bài toán điều phối qua HTTP, mức vài mili-giây này đã đủ nhanh.

> Chi tiết bảng đo nằm tại [`../../bench/02-cch-engine/cch-washington-benchmarks.md`](../../bench/02-cch-engine/cch-washington-benchmarks.md).
