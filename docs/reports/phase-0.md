# Phase 0 — Báo cáo Kiểm chứng Mã nguồn Gốc (`D1–D13`)

> **Ngày kiểm chứng:** 2026-11-19
> **Mục tiêu:** Đọc trực tiếp toàn bộ mã nguồn ban đầu (bản đồ Hà Nội dùng Contraction Hierarchies tĩnh) để xác nhận chính xác các lỗi thiết kế, data race và điểm nghẽn trước khi nâng cấp.

---

## 1. Kết quả kiểm chứng 13 vấn đề kỹ thuật (`D1–D13`)

Đã kiểm tra toàn bộ các tệp `.cpp`, `app/main.py`, `nginx.conf`, `docker-compose.yml`, `Dockerfile` và `init-data.sh`. Cả 13 điểm nghi vấn đều xác định được nguyên nhân rõ ràng trong code:

| Mã | Vấn đề trong code gốc | Bằng chứng trực tiếp trong code gốc | Được xử lý triệt để tại đâu |
|:---|:---|:---|:---|
| **D1** | Python gọi C++ không nhả GIL | `python_bindings.cpp` không có `py::gil_scoped_release` trên các hàm tìm đường, các luồng bị chặn tuần tự. | **Phase 4** (`py::gil_scoped_release` trên mọi hàm nặng). |
| **D2** | `g_workspace` toàn cục gây data race | `routing.cpp`: `static QueryWorkspace g_workspace;` dùng chung giữa các luồng không khóa. | **Phase 1** (`thread_local` workspace) & **Phase 6/7** (`NodeStatePool` có khóa). |
| **D3** | `g_snap_cache` toàn cục không khóa | `routing.cpp`: `static SnapLRUCache` dùng `std::list` + `unordered_map` không mutex. | **Phase 1** (`ShardedSnapCache` 16 phân vùng độc lập). |
| **D4** | API gọi hàm snap không qua cache | `main.py` gọi `snap_nearest` thay vì `snap_nearest_cached` dù C++ đã viết sẵn cache. | **Phase 1** & **Phase 3** (`snap_nearest_cch_cached`). |
| **D5** | `pick_node` chỉ lấy 1 đầu mút cạnh | Chọn `u` hoặc `v` theo bình phương độ kinh/vĩ thô, bỏ qua phần lẻ từ điểm chiếu tới đầu mút cạnh làm sai lệch ETA đầu/cuối. | **Phase 1** & **Phase 3** (xét đủ 2 đầu mút + xử lý đi thẳng khi cùng 1 cạnh). |
| **D6** | `runContraction` chạy witness search 2 lần | `contraction.cpp` chạy lặp witness search lúc tính độ ưu tiên và lúc co đỉnh thật, làm chậm gấp đôi bước tiền xử lý CH. | **Phase 2** (loại bỏ hẳn CH, chuyển sang CCH `arXiv:1402.0402v5`). |
| **D7** | Truy vấn SQLite FTS5 không lọc ký tự đặc biệt | `geocoding_db.cpp` truyền thẳng chuỗi người dùng vào `MATCH ?`; ký tự `" - * ( ) : ^ ~` gây lỗi cú pháp FTS5. | **Phase 1** (thêm `sanitizeFTS5`). |
| **D8** | Nội suy địa chỉ số nhà bị bỏ không | `osm_parser.cpp` có bảng `addr_ranges` nhưng tầng API chưa kết nối. | **Phase 6.1-A** (đưa vào Tầng 4 của bộ Geocoding 5 tầng bang Washington). |
| **D9** | Chưa có bộ test tự động; còn hàm chết | Chưa có thư mục `tests/`; `buildSnapTreeFromFile()` không còn dùng. | **Phase 1–7** (xây dựng bộ test C++ & pytest đầy đủ, xóa hàm chết ở Phase 2). |
| **D10** | Cấu hình `--workers 4` gây nhân bản RAM | `init-data.sh` chạy 4 tiến trình Uvicorn, mỗi tiến trình nạp riêng một bản sao đồ thị lên RAM. | **Phase 4** (`--workers 1` + `uvloop` + nhả GIL chia sẻ chung 1 đồ thị C++). |
| **D11** | Lo ngại Nginx cache nhầm kết quả `POST /route/coords` | Kiểm tra `nginx.conf`: `proxy_cache_methods GET;` nên `POST` không bị cache. | Đã xác nhận an toàn; về sau gắn tường minh `Cache-Control: no-store`. |
| **D12** | Trọng số cạnh lưu kiểu `float` giây | `graph.cpp` / `routing.cpp` cộng dồn `float`, dễ lệch dấu phẩy động khi đối chứng thuật toán. | **Phase 1** (đổi sang `uint32_t` đơn vị `0,1 giây` + cộng bão hòa `sat_add`). |
| **D13** | Chiếu điểm GPS không nhân $\cos(\text{lat})$ | `snap_tree.cpp` chia cứng `111000.0` cho cả kinh độ và vĩ độ. | **Phase 1** (sửa `projectPointOnSegment`) & **Phase 2** (sửa cận dưới BBox `minDistSqMeters` khi lên vĩ độ `47,6°N`). |

---

## 2. Bài học rút ra từ đợt rà soát Phase 0

1. **Đọc code trực tiếp trước khi tối ưu:** Ví dụ mục `D11` ban đầu bị nghi là lỗi cache trả tuyến cũ, nhưng mở `nginx.conf` kiểm tra thì thấy Nginx chỉ cache `GET`, nhờ đó không tốn công sửa nhầm chỗ.
2. **Lỗi tiềm ẩn theo địa lý:** Lỗi quên nhân $\cos(\text{lat})$ (`D13`) gần như vô hại khi thử ở Hà Nội (`21°N`, $\cos \approx 0,934$), nhưng khi chuyển sang bang Washington (`47,6°N`, $\cos \approx 0,674$) lập tức làm cây STR-Tree cắt tỉa nhầm cạnh đúng.
3. **Không dùng đa tiến trình Python cho ứng dụng giữ đồ thị lớn trong RAM:** Chuyển từ `--workers 4` về `--workers 1` kết hợp đa luồng C++ là điều kiện tiên quyết để chạy được bản đồ 13 triệu đỉnh trong giới hạn 8 GB RAM của Docker về sau.
