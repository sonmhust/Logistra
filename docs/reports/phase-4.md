# Phase 4 — Báo cáo Nhả GIL, Continuous Batching & Tối ưu Tầng Phục vụ

> **Ngày hoàn thành:** 2026-11-29
> **Nhánh phát triển:** `p4-concurrency-batching`
> **Mục tiêu:** Khắc phục lỗi giữ khóa Python GIL (`D1`) và nhân bản RAM do đa worker (`D10`), đồng thời giảm kích thước gói tin đường đi dài qua mạng HTTP.

---

## 1. Các hạng mục kỹ thuật đã triển khai

1. **Nhả Python GIL & Chạy Lô Song song trong C++ ([python_bindings.cpp](file:///d:/Project/Google%20Maps/src/python/python_bindings.cpp), [cch_batch.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_batch.cpp)):**
   - Gắn `py::gil_scoped_release` cho các hàm tìm đường đơn lẻ và hàm chạy lô `route_batch_cch`.
   - `routeBatchCCH` chỉ lấy `MetricSnapshot` 1 lần cho cả lô, gộp các yêu cầu trùng tọa độ (Singleflight), sắp xếp yêu cầu theo ô địa lý nguồn để tận dụng bộ nhớ đệm CPU và báo lỗi độc lập cho từng phần tử (`out_of_bounds`, `snap_too_far`) mà không làm hỏng cả lô.
2. **Gom lô tự căn nhịp ở tầng FastAPI ([batcher.py](file:///d:/Project/Google%20Maps/app/batcher.py)):**
   - `SelfClockingBatcher` không dùng bộ hẹn giờ cố định gây trễ lúc ít người dùng: khi rảnh, request đầu tiên đi thẳng xuống C++ với lô bằng 1 (`0 ms` chờ); trong lúc C++ đang bận xử lý lô trước, các request mới đến tự xếp vào hàng đợi (tối đa 64 request/lô, ngưỡng chặn quá tải `max_queue = 1024` trả HTTP `503`).
3. **Nén hình học `Polyline5` & Chuẩn hóa 1-Worker Docker ([polyline.cpp](file:///d:/Project/Google%20Maps/src/routing/polyline.cpp), [init-data.sh](file:///d:/Project/Google%20Maps/init-data.sh)):**
   - Cài đặt chuẩn mã hóa Google Polyline5 ngay trong C++ thay vì đẩy mảng hàng nghìn cặp số thực qua JSON.
   - Đổi cấu hình container trong `init-data.sh` về `uvicorn --workers 1 --loop uvloop --http httptools` kết hợp `ORJSONResponse`, cắt bỏ hoàn toàn việc nhân 4 lần đồ thị CCH trên RAM.
   - Bổ sung kiểm tra tọa độ 2 lớp: hộp bao tự động từ `cch_topo.bin` (`isWithinBounds`) + khoảng cách snap tối đa.

---

## 2. Kết quả đo đạc

- **C++ Batch (`test_phase4_batch`, 640 truy vấn):** Giảm từ `25,01 ms` (1 luồng) xuống **`7,96 ms`** (4 luồng — tăng tốc **3,14×**, trung bình `~12,4 µs`/truy vấn).
- **Tuyến đường xuyên bang 818 km (`7.847` điểm hình học, kết hợp Nginx `gzip` + `keepalive`):** Dung lượng phản hồi giảm **91%** (`212,9 KB` → `19,4 KB`), tổng thời gian HTTP E2E giảm từ `64,58–72,86 ms` xuống **`14,52 ms`** (nhanh hơn **4,4–5,0×**).

> Chi tiết bảng đo nằm tại [`../../bench/02-cch-engine/cch-washington-benchmarks.md`](../../bench/02-cch-engine/cch-washington-benchmarks.md).
