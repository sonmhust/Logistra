# Hệ thống tài liệu FleetDispatch

Cổng thông tin này tổ chức toàn bộ tài liệu của sản phẩm **FleetDispatch** (hệ thống tính đường xe tải và điều phối giao nhận hàng theo thời gian thực trên bản đồ bang Washington, Mỹ) thành hai bộ tách biệt theo đúng người đọc, và đi từ bức tranh khái quát xuống từng module và thành phần nhỏ.

## Định vị tài liệu này

1. **Mô tả & Đối tượng đọc:** Bản đồ chỉ dẫn chung cho mọi người mới mở dự án, từ khách hàng, quản lý đội xe, kế toán vận hành cho tới kỹ sư phần mềm trực tiếp bảo trì mã nguồn.
2. **Vị trí trong sản phẩm & Liên kết:** Điểm xuất phát đầu tiên trước khi rẽ vào nhánh **Dành cho Khách hàng & Vận hành** (`docs/non-tech/`) hoặc nhánh **Dành cho Kỹ sư phát triển** (`docs/developer/`).
3. **Độ xác thực & Giá trị sử dụng:** Mọi tài liệu bên dưới đều neo vào số liệu đo thực tế trên mạng lưới đường bang Washington (`13,04 triệu` nút giao thông, bộ đơn thử nghiệm `200 đến 300 đơn/ca`) và ghi rõ cả ưu điểm lẫn giới hạn chưa làm được để người đọc ra quyết định đúng, tránh hiểu lầm tính năng.

## Cấu trúc 3 tầng của mỗi bộ tài liệu

Cả hai bộ tài liệu đều đi theo cùng một trật tự từ rộng đến sâu:
- **Tầng 1 (Tổng quan khái quát):** Một văn bản duy nhất (`00-...`) giải thích toàn bộ sản phẩm làm gì và các phần phối hợp với nhau ra sao trong 5 phút đọc.
- **Tầng 2 (Tài liệu từng Module):** Bốn tài liệu (`01` đến `04`) ứng với 4 khối chức năng chính của sản phẩm. Mỗi bài tách bạch rõ 4 phần kiểm định: **dẫn chứng thực tế, điểm mạnh, các đánh đổi thiết kế đã chọn (trade-offs) và điểm yếu / giới hạn chưa hỗ trợ**.
- **Tầng 3 (Mô tả thành phần nhỏ):** Nằm ngay bên trong từng tài liệu Module, giải thích ngắn gọn từng tính năng hoặc kỹ thuật con đã xây dựng.

Mỗi tài liệu khi mở ra đều trả lời ngay 3 câu hỏi ở phần đầu: *tài liệu viết về cái gì và cho ai*, *nó nằm ở đâu trong hệ thống và nối với bài nào*, *số liệu trong bài dựa vào đâu và giúp ích gì cho công việc*.

## Chọn bộ tài liệu phù hợp với bạn

### 1. Bộ tài liệu cho Khách hàng, Quản lý vận tải & Điều hành (Không dùng thuật ngữ IT)

Viết bằng ngôn ngữ nghiệp vụ vận tải, chi phí cầu đường, nhiên liệu và ca kíp tài xế. Phù hợp để đánh giá hiệu quả đầu tư, quy trình điều vận hàng ngày và phạm vi áp dụng thực tế.

- **Tầng tổng quan:** [00. Tổng quan sản phẩm FleetDispatch](./non-tech/00-tong-quan-san-pham.md)
- **Module 1:** [01. Bản đồ riêng, luật cấm xe tải và phí cầu đường](./non-tech/01-ban-do-va-luat-xe-tai.md)
- **Module 2:** [02. Xếp lịch giao nhận đầu ngày và xử lý đơn phát sinh trong ca](./non-tech/02-xep-lich-va-dieu-phoi-dong.md)
- **Module 3:** [03. Cập nhật thời tiết và dự báo tốc độ di chuyển](./non-tech/03-thoi-tiet-va-du-bao-toc-do.md)
- **Module 4:** [04. Màn hình điều hành trực tuyến và chi phí hạ tầng máy chủ](./non-tech/04-van-hanh-va-giao-dien.md)

### 2. Bộ tài liệu cho Người viết code & Kỹ sư hệ thống

Viết trực diện vào kiến trúc C++17 / Python, bố cục bộ nhớ, độ phức tạp thuật toán, các bẫy lỗi thực tế đã xử lý và liên kết thẳng tới tệp mã nguồn cùng bộ kiểm thử.

- **Tầng tổng quan:** [00. Kiến trúc tổng thể hệ thống (Developer Overview)](./developer/00-architecture-overview.md)
- **Module 1:** [01. Lõi định tuyến CCH, ánh xạ `mmap` và ma trận đa hồ sơ xe](./developer/01-routing-and-matrix-engine.md)
- **Module 2:** [02. Bộ giải điều phối động DP-PDPTW-C và giải mã địa chỉ 5 tầng](./developer/02-vrp-solver-and-geocoding.md)
- **Module 3:** [03. Mô hình LightGBM `alpha`, nội suy thời tiết và cổng hành lang](./developer/03-weather-ml-and-corridor-gate.md)
- **Module 4:** [04. Hạ tầng phục vụ 1-Worker, cầu nối C++ và đồng bộ giao diện](./developer/04-serving-bridge-and-frontend.md)
- **Module 5 (Mở rộng SaaS):** [05. Kiến trúc Microservice mở rộng, lưu trữ R2 và vận hành đa khách hàng](./developer/05-scalable-microservice-architecture.md)

## Hồ sơ đối chứng gốc và lộ trình mở rộng

Khi cần tra cứu biên bản đo thô, nhật ký phát triển qua từng giai đoạn hoặc kế hoạch mở rộng sắp tới:
- Biên bản đo tốc độ và RAM thực nghiệm: [Hồ sơ Benchmark (`bench/`)](../bench/README.md)
- Sổ tay tra cứu nhanh 13 kỹ thuật tối ưu C++/Python: [OptimizationTechnique.md](../OptimizationTechnique.md)
- Hướng dẫn cài đặt Docker và nạp dữ liệu bản đồ: [Ghi chú triển khai (`docs/deployment.md`)](./deployment.md)
- Danh mục bài báo khoa học tham chiếu: [Tài liệu nghiên cứu (`docs/papers/`)](./papers/README.md)
- Nhật ký lịch sử xây dựng từ Phase 0 đến Phase 7.5: [Báo cáo theo giai đoạn (`docs/reports/`)](./reports/README.md)
- Thiết kế và lộ trình mở rộng trợ lý AI doanh nghiệp (Phase 8+): [AgentOptimization.md](../AgentOptimization.md) và [UpcomingPlan.md](../UpcomingPlan.md)
