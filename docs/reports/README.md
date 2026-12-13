# Nhật ký báo cáo kỹ thuật theo từng giai đoạn (`docs/reports/`)

## Định vị tài liệu

1. **Mô tả & Đối tượng đọc:** Lưu trữ nhật ký kỹ thuật theo trình tự thời gian xây dựng dự án từ Phase 0 đến Phase 7.5 (mỗi giai đoạn phát hiện lỗi gì, sửa ra sao, nghiệm thu bằng bài đo nào). Dành cho kỹ sư muốn truy vết lịch sử tiến hóa của hệ thống.
2. **Vị trí trong sản phẩm & Liên kết:** Là hồ sơ lưu trữ lịch sử bổ trợ cho bộ tài liệu kiến trúc hiện hành tại [docs/developer/](../developer/00-architecture-overview.md) (cổng chính: [docs/README.md](../README.md)). Nếu bạn đọc dự án lần đầu, hãy đọc bộ 4 Module trong `docs/developer/` hoặc `docs/non-tech/` trước thay vì đọc tuần tự theo lịch sử Phase.
3. **Độ xác thực & Giá trị sử dụng:** Ghi lại nguyên bản kết quả đo kiểm tại từng mốc phát triển; các số liệu hiệu năng mới nhất sau đợt nâng cấp `mmap` v2 đã được tổng hợp sang [Hồ sơ Benchmark (`bench/`)](../../bench/README.md).

## Danh mục báo cáo theo giai đoạn

| Giai đoạn | Báo cáo gốc | Trọng tâm giải quyết |
|:---|:---|:---|
| **Phase 0** | [phase-0.md](./phase-0.md) | Rà soát mã nguồn ban đầu, phát hiện và xác minh 13 lỗi kiến trúc và nợ kỹ thuật (`D1 - D13`). |
| **Phase 1** | [phase-1.md](./phase-1.md) | Sửa phép chiếu phẳng $\cos(\text{lat})$, số nguyên hóa trọng số `deciseconds`, `thread_local` workspace, Sharded Snap Cache, snap 2 đầu mút và lọc cú pháp FTS5. |
| **Phase 2** | [phase-2.md](./phase-2.md) | Gỡ bỏ CH tĩnh cũ, cài đặt CCH có hướng (`arXiv:1402.0402v5`) + Hybrid Lower Triangles + Dijkstra Teacher trên toàn bang Washington (`13,04M` đỉnh). |
| **Phase 3** | [phase-3.md](./phase-3.md) | Trọng số động không khóa (`MetricStore` RCU), song song hóa customization theo tầng DAG, API quản trị override có TTL/debounce. |
| **Phase 4** | [phase-4.md](./phase-4.md) | Nhả Python GIL, gom lô tự căn nhịp (`SelfClockingBatcher` + Singleflight), nén `Polyline5` tại C++, chạy 1-worker Uvicorn chia sẻ bộ nhớ. |
| **Phase 5** | [phase-5.md](./phase-5.md) | Lưới thời tiết `WeatherGrid` `0,1°`, kết nối Open-Meteo, lọc Tarjan Largest SCC và vùng phủ thực địa không lỗ thủng nội địa. |
| **Phase 6.1** | [phase-6.1.md](./phase-6.1.md) | Thực thi bài toán điều phối động DP-PDPTW-C: ma trận CCH 2 kênh + mở rộng `(N+m)`, XLSX & Geocoding 5 tầng WA, C++ Hybrid Solver (`SegDesc O(1)`, `k-Regret`, `ALNS/LAHC`), khóa 30 phút và đẩy SSE/WebSocket. |
| **Phase 6.1 Sim** | [phase-6.1-simulation-results.md](./phase-6.1-simulation-results.md) | Kết quả thực nghiệm các kịch bản điều phối nhiều ngày D0 - D3 trên bộ 200 đơn tại bang Washington. |
| **Phase 7.1** | [phase-7-data.md](./phase-7-data.md) | Xây dựng bộ dữ liệu `716.687` dòng từ cảm biến vòng từ WSDOT ghép lịch sử thời tiết Open-Meteo (2024 - 2025). |
| **Phase 7.2** | [phase-7-model.md](./phase-7-model.md) | Huấn luyện và kiểm định mô hình LightGBM dự báo hệ số thời gian `alpha` có ràng buộc đơn điệu vật lý. |
| **Phase 7.3** | [phase-7-integration.md](./phase-7-integration.md) | Đưa mô hình `alpha` vào server, sidecar loại đường `cch_arc_class.bin`, nội suy `knn_ridge` 2 lớp, cổng 3 tầng và thang dự phòng B3/B2. |
| **Phase 7.4** | [phase-7-generalized-cost.md](./phase-7-generalized-cost.md) | Chi phí tổng quát đa hồ sơ xe, cấm tải OSM & phí cầu đường WSDOT, bản đồ rút gọn `406,5 MiB` (`Aging-LFU`), dò chứng nhân lười `FlatAuxArcCache` và nhiên liệu theo tải `O(1)`. |
| **Phase 7.5** | [phase75-mmap-ab-benchmarks.md](../../bench/06-mmap-and-corridor/phase75-mmap-ab-benchmarks.md) | Ánh xạ bộ nhớ Zero-Copy `mmap` căn lề `4 KB` (`cch_topo.bin` v2, `snap_tree.bin`, 3 sidecars), mã Morton Z-order, cổng thời tiết hành lang `Active-Corridor + Lazy Dirty Sync` và ghim luồng cụm P-core (giảm `~2,4 GiB` RAM container). |
| **Phase 8** | [AgentOptimization.md](../../AgentOptimization.md) & [UpcomingPlan.md](../../UpcomingPlan.md) | Kho thống kê vận hành PostgreSQL RLS và Hệ thống Agent Doanh nghiệp (MCP phân miền nghiệp vụ + Guardrails chống Prompt Injection). |
| **Phase 9** | *Lên kế hoạch* | Lớp hiệu chỉnh ngắn hạn (**Nowcasting / Incident Override**) từ cảnh báo sự cố WSDOT / GPS thực tế có TTL `15 - 30 phút` qua `MetricManager`. |
| **Phase 10** | *Lên kế hoạch* | **Bảo mật & Phân quyền toàn hệ thống**: xác thực người dùng, RBAC/MAC/DAC (Admin / Kế toán / Điều phối viên / Tài xế) và giới hạn tần suất gọi API. |
