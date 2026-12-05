# Báo cáo Kỹ thuật theo từng Phase (`docs/reports/`)

Thư mục lưu lại quá trình phát triển hệ thống từ bản đồ tĩnh quy mô nhỏ ban đầu đến nền tảng định tuyến động CCH + điều phối đội xe DP-PDPTW-C + dự báo thời tiết LightGBM trên toàn bang Washington.

| Giai đoạn | Báo cáo | Trọng tâm giải quyết |
|:---|:---|:---|
| **Phase 0** | [phase-0.md](./phase-0.md) | Rà soát mã nguồn gốc, phát hiện và xác minh 13 lỗi kiến trúc & nợ kỹ thuật (`D1–D13`). |
| **Phase 1** | [phase-1.md](./phase-1.md) | Sửa chiếu phẳng $\cos(\text{lat})$, số nguyên hóa trọng số `deciseconds`, `thread_local` workspace, Sharded Snap Cache, snap 2 đầu mút & lọc cú pháp FTS5. |
| **Phase 2** | [phase-2.md](./phase-2.md) | Bỏ CH cũ, cài đặt CCH (`arXiv:1402.0402v5`) + Hybrid Lower Triangles + Dijkstra Teacher trên bản đồ toàn bang Washington (`13,04M` đỉnh). |
| **Phase 3** | [phase-3.md](./phase-3.md) | Trọng số động không khóa (`MetricStore` RCU), song song hóa customization theo tầng DAG, API quản trị override có TTL/debounce. |
| **Phase 4** | [phase-4.md](./phase-4.md) | Nhả Python GIL, gom lô tự căn nhịp (`SelfClockingBatcher` + Singleflight), nén `Polyline5` tại C++, chạy 1-worker Uvicorn chia sẻ bộ nhớ. |
| **Phase 5** | [phase-5.md](./phase-5.md) | Lưới thời tiết `WeatherGrid` `0,1°`, Open-Meteo provider, lọc Tarjan Largest SCC & vùng phủ không lỗ thủng nội địa. |
| **Phase 6.1** | [phase-6.1.md](./phase-6.1.md) | Thực thi toàn phần bài toán điều phối động DP-PDPTW-C: ma trận CCH 2 kênh + mở rộng `(N+m)`, XLSX & Geocoding 5 tầng WA, C++ Hybrid Solver (`SegDesc O(1)`, `k-Regret`, `ALNS/LAHC`), khóa 30 phút & đẩy SSE/WebSocket. |
| **Phase 6.1 Sim** | [phase-6.1-simulation-results.md](./phase-6.1-simulation-results.md) | Kết quả thực nghiệm các kịch bản D0–D3 trên bộ 200 đơn tại bang Washington. |
| **Phase 7.1** | [phase-7-data.md](./phase-7-data.md) | Xây dựng bộ dữ liệu `716.687` dòng từ vòng từ WSDOT + lịch sử thời tiết Open-Meteo (2024–2025). |
| **Phase 7.2** | [phase-7-model.md](./phase-7-model.md) | Huấn luyện & kiểm định mô hình LightGBM dự đoán hệ số thời gian `alpha` có ràng buộc đơn điệu vật lý. |
| **Phase 7.3** | [phase-7-integration.md](./phase-7-integration.md) | Đưa mô hình `alpha` vào server, sidecar loại đường `cch_arc_class.bin`, nội suy `knn_ridge` 2 lớp, cổng 3 tầng & thang dự phòng B3/B2. |
| **Phase 7.4** | [phase-7-generalized-cost.md](./phase-7-generalized-cost.md) | Chi phí tổng quát đa hồ sơ xe, cấm tải OSM & phí cầu đường WSDOT, giải nén thưa `< 10 MB`, nhiên liệu phụ thuộc tải trọng `O(1)`. |
| **Phase 8** | *Đang triển khai (`feat/phase-8`)* | Báo cáo thống kê vận hành & Trợ lý truy vấn ngôn ngữ tự nhiên (LLM + Tool Calling / RAG). |
| **Phase 9** | *Lên kế hoạch* | Lớp hiệu chỉnh ngắn hạn (**Nowcasting / Incident Override**) từ cảm biến WSDOT / GPS thực tế có TTL `15–30 phút` qua `MetricManager` (`/admin/metric/batch`) song song mô hình thời tiết, kèm kiểm thử. |
| **Phase 10** | *Lên kế hoạch* | **Bảo mật & Phân quyền**: xác thực, RBAC (Admin / Điều phối viên / Tài xế), bảo vệ API quản trị & rate-limit. |

> Xem thêm tổng hợp số đo hiệu năng tại [`../../bench/`](../../bench/README.md) và danh mục bài báo khoa học tại [`../papers/`](../papers/README.md).
