# Phase 1 — Báo cáo Sửa Nền Hình học, Số nguyên hóa & Đa luồng An toàn

> **Ngày hoàn thành:** 2026-11-19
> **Mục tiêu:** Giải quyết dứt điểm các lỗi nền tảng phát hiện ở Phase 0 (`D2, D3, D4, D5, D7, D12, D13`) trước khi thay lõi thuật toán định tuyến ở Phase 2.

---

## 1. Các thay đổi kỹ thuật đã thực hiện

1. **Phép chiếu phẳng cục bộ có hiệu chỉnh $\cos(\text{lat})$ (`P1.1` — sửa `D13` phần chiếu đoạn):**
   - Trong [snap_tree.cpp](file:///d:/Project/Google%20Maps/src/snap_tree.cpp), hàm `projectPointOnSegment` quy đổi độ vĩ/kinh sang mét trên mặt phẳng tiếp tuyến cục bộ ($\Delta x = \Delta \text{lon} \cdot 111320 \cdot \cos(\text{lat}_{\text{ref}})$, $\Delta y = \Delta \text{lat} \cdot 110540$) trước khi tính tích vô hướng tìm hình chiếu vuông góc $t \in [0, 1]$.
2. **Số nguyên hóa trọng số về đơn vị `0,1 giây` (`P1.2` — sửa `D12`):**
   - Trong [graph.h](file:///d:/Project/Google%20Maps/include/graph.h) và [graph.cpp](file:///d:/Project/Google%20Maps/src/graph.cpp), đổi trọng số từ `float` sang `uint32_t` (`weight_ds = max(1, round(dist_m * 36.0 / speed_kmh))`), đặt ngưỡng vô cực `W_INF = 0x3FFFFFFFu` và dùng phép cộng bão hòa `sat_add(a, b)` để không bao giờ tràn số nguyên khi relax cạnh.
   - Nâng định dạng tệp nhị phân trong [serializer.cpp](file:///d:/Project/Google%20Maps/src/serializer.cpp) lên `version = 2` nhưng giữ nhánh tự quy đổi nếu đọc tệp `version = 1` cũ.
3. **An toàn đa luồng không khóa trên đường nóng (`P1.3` — sửa `D2, D3`):**
   - Đổi `g_workspace` toàn cục thành `thread_local QueryWorkspace tl_workspace` khởi tạo lười theo từng luồng trong [routing.cpp](file:///d:/Project/Google%20Maps/src/routing.cpp).
   - Thay bộ đệm snap đơn luồng bằng `ShardedSnapCache` chia **16 phân vùng** (`shard_idx = hash & 15`), mỗi phân vùng giữ `std::mutex` và danh sách LRU riêng (trúng cache mất `~6 µs` so với `~2,2 ms` khi quét cây).
4. **Snap đủ 2 đầu mút cạnh & Đi thẳng khi cùng cạnh (`P1.4, P1.5` — sửa `D4, D5`):**
   - Cài đặt `findShortestPathCHEndpoints` tính đúng chi phí phần lẻ dọc cạnh xuất phát và cạnh đích; nếu điểm đi và điểm đến rơi trên cùng một cạnh $(u, v)$ theo chiều hợp lệ ($t_s \le t_t$) thì trả thẳng kết quả không cần duyệt đồ thị.
   - Kết nối `snap_nearest_cached` vào [main.py](file:///d:/Project/Google%20Maps/app/main.py).
5. **Làm sạch truy vấn tìm kiếm địa điểm (`P1.6` — sửa `D7`):**
   - Thêm hàm `sanitizeFTS5` trong [geocoding_db.cpp](file:///d:/Project/Google%20Maps/src/geocoding_db.cpp) loại bỏ các ký tự điều khiển của SQLite FTS5 trước khi đưa vào `MATCH ?`.

---

## 2. Nhìn lại trung thực: Điểm còn sót ở Phase 1 được phát hiện ở Phase 2

- Ở Phase 1 mới sửa $\cos(\text{lat})$ bên trong hàm chiếu đoạn `projectPointOnSegment`, nhưng hàm ước lượng cận dưới khoảng cách tới hộp bao `minDistSq` của nút STR-Tree vẫn chia thô cho `111000.0`. Khi lên bản đồ bang Washington (`47,6°N`) ở đầu Phase 2, bài kiểm thử đối chiếu 10.000 điểm với vét cạn mới bắt được lỗi cắt tỉa nhầm này và sửa triệt để bằng `minDistSqMeters`.

> Xem số đo độ trễ snap & workspace giai đoạn đầu tại [`../../bench/01-legacy-hanoi-ch/hanoi-ch-v1-to-v3.md`](../../bench/01-legacy-hanoi-ch/hanoi-ch-v1-to-v3.md).
