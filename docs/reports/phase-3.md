# Phase 3 — Báo cáo Trọng số Động Không khóa (`MetricStore`) & Tích hợp API CCH

> **Ngày hoàn thành:** 2026-11-29
> **Nhánh phát triển:** `p3-dynamic-metric`
> **Mục tiêu:** Đưa CCH lên phục vụ trực tiếp trên FastAPI và cho phép cập nhật lại trọng số toàn bản đồ ở luồng nền mà không chặn hay gây lỗi dữ liệu cho các truy vấn tìm đường đang chạy.

---

## 1. Các hạng mục kỹ thuật đã triển khai

1. **Hoán đổi Snapshot Bất biến kiểu RCU ([metric_store.h](file:///d:/Project/Google%20Maps/include/routing/metric_store.h)):**
   - Mọi mảng trọng số sau khi customize xong được đóng gói vào `MetricSnapshot` chỉ đọc (`const`).
   - Luồng truy vấn gọi `std::atomic_load` lấy `std::shared_ptr<const MetricSnapshot>` đúng 1 lần ở đầu request (`0` khóa `mutex` trên đường nóng); luồng nền tính xong bản mới ở vùng nhớ riêng rồi gọi `std::atomic_store` tráo con trỏ trong vài nano-giây. Bản cũ tự giải phóng khi request cuối cùng đang đọc nó kết thúc.
2. **Song song hóa Customization theo tầng DAG ([cch_customizer.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_customizer.cpp)):**
   - Các cung xuất phát từ những đỉnh có cùng độ sâu `level` trong cây khử hoàn toàn độc lập về mặt ghi bộ nhớ (chỉ đọc kết quả của các `level` thấp hơn). Hàm `customizeBasicParallel` gom cung theo từng `level` để chia cho nhiều luồng CPU chạy song song mà không cần khóa trên từng cung, cho kết quả **khớp từng bit** với bản đơn luồng.
3. **Quản lý biến động có gom lô & chống dội (`MetricManager` trong [metric_manager.cpp](file:///d:/Project/Google%20Maps/src/routing/metric_manager.cpp)):**
   - Hỗ trợ cửa sổ gom thay đổi (`debounce_ms = 1000`), khoảng nghỉ tối thiểu giữa hai lần rebuild (`min_interval_ms = 5000`), tự động gỡ override hết hạn TTL và giữ nguyên snapshot cũ nếu lần tính mới gặp lỗi.
4. **Đưa CCH lên FastAPI ([cch_endpoints.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_endpoints.cpp), [main.py](file:///d:/Project/Google%20Maps/app/main.py)):**
   - Nạp trực tiếp bộ tệp Washington (`cch_topo.bin`, `cch_metric.bin`, `snap_tree.bin`, `database.sqlite`), gắn header `X-Metric-Version` trên mỗi phản hồi và truyền tâm bản đồ vào `search_poi` để ưu tiên địa điểm nội bang.

---

## 2. Kết quả kiểm thử (`test_phase3`)

- **Tính đồng nhất đa luồng:** `customizeBasicParallel` chạy với 1, 2, 4, 8 luồng cho mảng `mu/md` trùng khít 100% với chạy tuần tự.
- **Độ chính xác khi đổi trọng số & đóng đường:** 5 bộ trọng số ngẫu nhiên (tăng hệ số `1–3×` trên 10% cạnh và đóng `W_INF` trên 2% cạnh) khớp tuyệt đối với `DijkstraBackend`.
- **Stress test đọc–ghi đồng thời:** 6 luồng truy vấn liên tục trong khi 1 luồng nền `publish()` snapshot mới mỗi 10 ms → hoàn thành **536.599 truy vấn** với **0 sai lệch phiên bản** và **0 crash**.
