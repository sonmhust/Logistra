# Kiểm thử Chịu tải HTTP (Locust Stress Test)

![Biểu đồ Locust Benchmark](./locust_benchmark.png)

## Số liệu ghi nhận

- **Công cụ:** Locust (`500` người dùng đồng thời — concurrent users).
- **Thông lượng ổn định:** `~407,2 RPS` (~`24.400` request/phút), `0%` lỗi sập tiến trình.
- **Độ trễ trung vị (Median Response Time):** `~1,22 s` dưới tải 500 user đồng thời.
- **Đối chiếu định luật Little ($L = \lambda \cdot W$):**
  $$500 \approx 407,2 \text{ req/s} \times 1,22 \text{ s} = 496,8$$
  Số người dùng đang nằm trong hệ thống khớp sát với tích thông lượng × thời gian đáp ứng trung bình, chứng tỏ hàng đợi không bị rò rỉ hay nghẽn chết.

## Lưu ý trung thực về phạm vi bài đo

- Bài đo Locust này được thực hiện ở giai đoạn bản đồ **Hà Nội (CH tĩnh)** đứng sau Nginx + Redis cache để kiểm tra độ vững của kiến trúc Pre-allocated Workspace và giới hạn worker của Uvicorn.
- Trên bản đồ **bang Washington (13,04 triệu đỉnh, CCH động)** ở Phase 7, bài kiểm chứng chịu tải thực tế tương ứng là kịch bản bắn liên tục `16.842` request `POST /route/coords` không cache đồng thời với 23 lần customize lại 53,28 triệu cung CCH nền: đạt **0 lỗi**, độ trễ **P50 = `26,14 ms`**, **P95 = `45,79 ms`**, **P99 = `55,58 ms`** (xem chi tiết tại [`../02-cch-engine/cch-washington-benchmarks.md`](../02-cch-engine/cch-washington-benchmarks.md)).
