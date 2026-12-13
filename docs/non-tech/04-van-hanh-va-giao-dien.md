# Module 4: Màn hình điều hành trực tuyến và chi phí hạ tầng máy chủ

## Định vị tài liệu

1. **Mô tả & Đối tượng đọc:** Giải thích trải nghiệm làm việc hàng ngày trên giao diện bản đồ điều vận, cơ chế cập nhật lộ trình tức thì cho nhiều màn hình theo dõi cùng lúc và bài toán chi phí phần cứng máy chủ để vận hành toàn bộ hệ thống. Dành cho chủ doanh nghiệp, quản lý vận hành, trưởng bộ phận IT nội bộ của khách hàng và nhân viên điều vận.
2. **Vị trí trong sản phẩm & Liên kết:** Đây là lớp hiển thị trực tiếp tới con người và lớp đóng gói vận hành của toàn bộ sản phẩm (dưới [Tổng quan sản phẩm](./00-tong-quan-san-pham.md)), kết nối kết quả từ [Module 1: Bản đồ & Luật xe tải](./01-ban-do-va-luat-xe-tai.md), [Module 2: Xếp lịch & Điều phối động](./02-xep-lich-va-dieu-phoi-dong.md) và [Module 3: Thời tiết & Dự báo tốc độ](./03-thoi-tiet-va-du-bao-toc-do.md). Bản mô tả hạ tầng kỹ thuật tương ứng nằm tại [Module 4 Kỹ thuật](../developer/04-serving-bridge-and-frontend.md), kèm hướng dẫn cài đặt tại [Ghi chú triển khai](../deployment.md).
3. **Độ xác thực & Giá trị sử dụng:** Đo đạc trực tiếp trên cụm máy chủ đóng gói thực tế đang chạy bản đồ bang Washington với bộ 200 đơn hàng và các bài thử tải nhiều người truy cập đồng thời. Giúp khách hàng nắm rõ cấu hình máy chủ tối thiểu cần trang bị (không phải đầu tư cụm máy chủ đắt tiền) và biết rõ giới hạn về phân quyền bảo mật trước khi mở hệ thống ra mạng internet công cộng.

## Các tính năng thành phần bên trong Module 4

### 1. Bảng điều khiển bản đồ điều vận và danh mục đội xe trên trình duyệt
Nhân viên điều vận chỉ cần mở trình duyệt web là sử dụng được ngay hai màn hình chính mà không phải cài phần mềm riêng lên máy trạm:
- **Màn hình Quản lý Danh mục Đội xe (`/fleet`):** Khai báo hoặc nhập hàng loạt từ Excel các loại xe công ty sở hữu, kích thước thùng, tải trọng, chiều cao gầm, số trục và đơn giá chi phí từng dòng xe.
- **Màn hình Bản đồ Điều vận Trực tuyến (`/`):** Tải tệp đơn hàng đầu ngày, theo dõi trực tiếp thanh tiến trình từng bước khi hệ thống đang tính đường và xếp xe, xem hình vẽ lộ trình màu riêng cho từng xe trên bản đồ, danh sách giờ đến từng điểm dừng, chi phí tách bạch từng khoản (tiền dầu, tiền giờ công, phí cầu đường, phí bến bãi), thao tác chèn đơn khẩn và mô phỏng thử các đợt mưa bão để kiểm tra phương án dự phòng.

### 2. Cơ chế nén dữ liệu đường đi giúp bản đồ mở nhanh trên mạng yếu
Một tuyến xe chạy xuyên bang đi qua gần 8.000 khúc cua nếu gửi dữ liệu thô sẽ rất nặng, làm trình duyệt của nhân viên giật lag khi bật cùng lúc 12 đến 20 tuyến xe trên màn hình. Hệ thống nén gọn toàn bộ hình vẽ đường đi xuống chỉ còn chưa tới `1/10` dung lượng ban đầu và gom việc tải hình ảnh lộ trình của cả đội xe vào một lượt duy nhất, giúp toàn bộ 12 tuyến xe vẽ lại trên bản đồ sau khi đổi lịch tránh bão chỉ mất khoảng `nửa giây`.

### 3. Cơ chế báo tin thay đổi tức thì và chống nhầm lẫn phiên bản lịch trình
Khi có nhiều màn hình cùng mở theo dõi một ca làm việc (ví dụ trưởng phòng và nhân viên điều vận cùng xem), mỗi khi lịch trình thay đổi do thêm đơn gấp hoặc né bão:
- Máy chủ phát ngay một tín hiệu báo tin cực nhẹ tới các màn hình đang mở để tự cập nhật lại đúng những chiếc xe vừa đổi tuyến, không bắt người dùng bấm tải lại trang và không làm khựng chuyển động của các xe đang chạy trên bản đồ.
- Mỗi bản lịch trình mới đều được đóng một mã số thứ tự tăng dần liên tục (ngay cả khi máy chủ vừa khởi động lại sau ca bảo trì mã số này vẫn tiếp tục tăng chứ không bao giờ quay lại số cũ), ngăn triệt để rủi ro màn hình hoặc thiết bị giữ nhầm lịch chạy cũ của tiếng trước.

### 4. Đóng gói vận hành gọn nhẹ trên một máy chủ đơn lẻ
Thay vì đòi hỏi dàn máy chủ lớn nhiều cụm phức tạp, toàn bộ phần mềm tìm đường, giải mã địa chỉ, dự báo thời tiết và xếp lịch đội xe được đóng gói sẵn để bật lên bằng một lệnh duy nhất. Nhờ kỹ thuật chỉ nạp những phần bản đồ cần thiết vào bộ nhớ, toàn bộ hệ thống chạy ổn định trên một máy chủ hoặc máy ảo tiêu chuẩn có từ `8 GB RAM` trở lên (mức tiêu thụ thực tế khi đang giữ nóng cả 3 dòng xe tải và vừa giải xong 200 đơn hàng chỉ khoảng `3,9 đến 4,3 GB RAM`).

## Dẫn chứng xác thực và kết quả kiểm nghiệm

- **Giảm `91%` dung lượng truyền tải đường đi và tăng tốc phản hồi gấp `4,4 đến 5 lần`:** Với tuyến đường dài `818 km` xuyên bang, gói dữ liệu gửi về trình duyệt giảm từ `212,9 KB` xuống còn `19,4 KB`, kéo tổng thời gian phản hồi từ lúc bấm chuột đến khi nhận xong đường đi từ khoảng `65 - 73 phần nghìn giây` xuống chỉ còn `14,5 phần nghìn giây`.
- **Vẽ lại toàn bộ đội xe 12 chiếc sau bão trong `0,55 giây`:** So với cách tải từng xe rời rạc mất hơn `1,4 giây`, cơ chế gom lô hiển thị giúp bản đồ cập nhật gần như tức thì trước mắt điều phối viên.
- **Giảm hơn `2,4 GB RAM` máy chủ so với kiến trúc nạp toàn bộ bản đồ cũ:** Đo trực tiếp trên máy chủ đang chạy thật, mức dùng bộ nhớ sau khi xếp lịch xong 200 đơn hàng giảm từ mức `6,3 - 6,6 GB` trước đây xuống còn `3,92 GB`, để dư hơn `2,5 GB` khoảng trống an toàn tránh sập hệ thống khi tải nặng.

## Điểm mạnh, đánh đổi đã chọn và giới hạn thực tế

### Điểm mạnh
- **Chi phí thuê máy chủ hàng tháng rất thấp:** Một máy chủ ảo cấu hình phổ thông (`4 đến 8 nhân xử lý, 8 GB RAM`) đã đủ gánh trọn vẹn cả bản đồ cấp bang lẫn bộ xếp lịch trăm đơn cho doanh nghiệp vừa và lớn.
- **Triển khai sang máy chủ mới tự động:** Khi cài lên máy chủ mới, gói khởi động tự kiểm tra và tải bộ dữ liệu bản đồ nén về giải nén một lần duy nhất, nhân viên IT không phải thao tác biên dịch thủ công phức tạp.
- **Giao diện phản hồi rõ ràng từng bước:** Khi hệ thống đang giải bài toán khó 200 đơn trong 15 đến 20 giây, màn hình báo trực tiếp từng đầu việc đang chạy đến bao nhiêu phần trăm và còn mấy giây nữa xong, người dùng không bị cảm giác phần mềm treo.

### Các đánh đổi vận hành đã chọn (Trade-offs)
- **Gom toàn bộ hệ thống chạy trên một máy chủ đơn lẻ thay vì dàn máy chủ phân tán nhiều cụm:** Đổi lấy chi phí thuê phần cứng cực rẻ và dễ bảo trì cho đội IT nhỏ, nếu máy chủ duy nhất này khởi động lại để bảo trì hoặc nâng cấp phần mềm thì màn hình điều vận sẽ tạm ngắt kết nối khoảng `10 đến 20 giây` (không chạy song song hai máy dự phòng nóng tức thì như hệ thống ngân hàng).
- **Nén gọn hình vẽ đường đi và chỉ đẩy tín hiệu báo tin ngắn thay vì bơm liên tục toàn bộ dữ liệu xe:** Đổi lấy việc màn hình bản đồ luôn mượt trên cả đường truyền mạng văn phòng yếu, các màn hình phụ đang mở chỉ tải lại chi tiết hình vẽ đường đi của đúng những xe vừa có thông báo đổi lịch chứ không giữ kết nối truyền hình trực tiếp nặng băng thông cho mọi xe đứng yên.

### Giới hạn chưa hỗ trợ
- **Chưa bật màn hình đăng nhập phân quyền người dùng và ứng dụng điện thoại riêng cho tài xế:** Phiên bản hiện tại được thiết kế chạy trong mạng nội bộ của phòng điều vận nên chưa bật cổng đăng nhập chia tài khoản riêng (Quản trị viên, Kế toán, Điều phối viên, Tài xế). Hạng mục phân quyền bảo mật đa vai trò và trợ lý tra cứu báo cáo đã có sẵn bản thiết kế chi tiết để triển khai ở giai đoạn kế tiếp trước khi mở ra mạng công cộng.
- **Mỗi máy chủ hiện phụ trách một vùng bản đồ cài sẵn:** Khi mở rộng quy mô lên hàng nghìn người dùng đồng thời trên toàn quốc gia, doanh nghiệp sẽ cần đặt mỗi vùng miền một máy chủ riêng theo mô hình chia vùng dữ liệu.
