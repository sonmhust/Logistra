# Module 1: Bản đồ riêng, luật cấm xe tải và phí cầu đường

## Định vị tài liệu

1. **Mô tả & Đối tượng đọc:** Giải thích cách phần mềm tự tìm đường hợp pháp và tính đúng chi phí di chuyển cho từng loại xe tải trên mạng lưới đường bang Washington mà không cần thuê dịch vụ bản đồ bên ngoài. Dành cho giám đốc vận tải, quản lý đội xe, kế toán chi phí cầu đường và khách hàng doanh nghiệp.
2. **Vị trí trong sản phẩm & Liên kết:** Đây là nền móng đầu tiên của toàn bộ hệ thống (đi dưới [Tổng quan sản phẩm](./00-tong-quan-san-pham.md)). Kết quả thời gian chạy xe, quãng đường và tiền trạm thu phí của khối này sẽ chuyển trực tiếp sang [Module 2: Xếp lịch & Điều phối động](./02-xep-lich-va-dieu-phoi-dong.md), đồng thời nhận cập nhật tốc độ đường mưa bão từ [Module 3: Thời tiết & Dự báo tốc độ](./03-thoi-tiet-va-du-bao-toc-do.md). Bản dành cho kỹ sư phần mềm tương ứng nằm tại [Module 1 Kỹ thuật](../developer/01-routing-and-matrix-engine.md).
3. **Độ xác thực & Giá trị sử dụng:** Đã đối chiếu trên toàn bộ mạng lưới hơn 13 triệu điểm giao cắt đường bộ bang Washington, kiểm tra chéo với biểu phí thực tế tại các cầu và hầm của Sở Giao thông Washington (WSDOT) và thử nghiệm 10.000 tọa độ GPS ngẫu nhiên đạt tỷ lệ khớp đúng mặt đường hợp lệ 100%. Giúp doanh nghiệp tránh tiền phạt vi phạm tải trọng hoặc tai nạn kẹt gầm cầu, tính sát giá thành chuyến xe trước khi nhận đơn và cắt bỏ hoàn toàn chi phí mua gói bản đồ thương mại hàng tháng.

## Các tính năng thành phần bên trong Module 1

### 1. Bộ gắn vị trí GPS thông minh và lọc đường cụt, đảo biệt lập
 Tọa độ khách hàng gửi hoặc chấm trên bản đồ thường rơi vào mái nhà kho, bãi đỗ xe hoặc lệch ra ven sông. Bộ gắn vị trí tự tìm mặt đường ô tô gần nhất trong vài phần nghìn giây, đồng thời tự động loại bỏ các lối đi bộ, đảo nhỏ không có cầu nối với đất liền và các con hẻm một chiều cụt lối. Nếu hai điểm lấy và giao nằm trên cùng một đoạn đường một chiều nhưng ngược hướng nhau, phần mềm tự tính đúng lộ trình vòng qua ngã tư hợp pháp thay vì báo sai là chỉ cách vài chục mét.

### 2. Bộ tìm đường xuyên bang tốc độ cao chạy ngay trên máy chủ nội bộ
Toàn bộ bản đồ đường bộ bang Washington được lưu trực tiếp trên máy chủ của công ty. Một lượt tìm đường cho chuyến xe chạy xuyên bang dài hơn 800 km (ví dụ từ biên giới phía Tây sang thành phố Spokane phía Đông) trả kết quả kèm hình vẽ tuyến đường hoàn chỉnh chỉ trong khoảng `15 phần nghìn giây`. Khi đường bị chậm do mưa lớn hoặc tai nạn, hệ thống tự tính lại bản đồ ngầm bên dưới trong vài giây mà không làm khựng màn hình của các nhân viên điều vận đang tra cứu cùng lúc.

### 3. Bộ kiểm tra luật cấm xe tải và hàng nguy hiểm theo từng đầu xe
Mỗi loại xe trong danh mục của công ty (xe tải nhẹ, xe đông lạnh, xe đầu kéo 5 trục cao trên 4,1 mét, xe chở hóa chất nguy hiểm) được kiểm tra riêng trên hơn `3,8 triệu` đoạn đường có biển báo giới hạn tại bang Washington:
- Tự tránh cầu vượt và hầm chui có tĩnh không thấp hơn chiều cao xe (như các gầm cầu giới hạn `13 feet 6 inches`), cầu yếu giới hạn tải trọng hoặc chiều dài thân xe.
- Cấm tuyệt đối xe chở hàng nguy hiểm đi vào các công trình ngầm cấm cháy nổ (như hầm đường bộ SR-99 tại trung tâm Seattle).
- Phân biệt rõ đường cấm xe tải hoàn toàn với đường nội bộ khu kho bãi chỉ cho xe tải rẽ vào khi có đơn giao nhận bên trong (xe không được phép mượn đường nội bộ kho của người khác để đi tắt).

### 4. Bộ tính phí trạm thu phí WSDOT theo chiều đi, khung giờ và số trục xe
Phí cầu đường không tính cào bằng theo số km, mà áp đúng bảng giá công bố của bang Washington theo phương thức thanh toán thẻ tự động (`Good To Go!`) hoặc thu qua biển số:
- Tính đúng theo chiều thu phí: ví dụ cầu Tacoma Narrows chỉ thu phí chiều đi sang hướng Đông và miễn phí hoàn toàn chiều quay về hướng Tây.
- Nhân đúng hệ số theo số trục của từng chiếc xe (xe tải 5 trục trả mức phí cao hơn xe 2 trục) và phân biệt giá giờ cao điểm, giờ thấp điểm, ngày cuối tuần trên cầu nổi SR-520, hầm SR-99 và các làn thu phí nhanh I-405, SR-167.
- Chỉ thu phí đúng 1 lần tại cổng trạm thu phí, khắc phục lỗi phổ biến của dữ liệu bản đồ mở thường cộng nhầm phí lặp lại hàng chục lần trên từng nhịp cầu dài.

### 5. Bộ lập bảng so sánh hàng nghìn cặp điểm dừng theo tổng chi phí thật
Để xếp lịch cho cả đội xe, hệ thống cân đối trực tiếp bài toán kinh tế trọn gói giữa ba khoản: **tiền lương tài xế theo giờ lái + tiền nhiên liệu và hao mòn lốp xe + tiền vé qua trạm thu phí** (thay vì chọn máy móc quãng đường ngắn nhất hay nhanh nhất). Một chiếc xe tải có thể chọn đi đường vòng không thu phí nếu tiền vé qua hầm đắt hơn tiền dầu và tiền giờ công đi vòng, hoặc ngược lại chấp nhận trả phí cầu đường vào giờ kẹt xe để kịp giờ hẹn giao hàng. Toàn bộ bản đồ luật của 3 dòng xe chủ lực trong công ty luôn được giữ sẵn trong bộ nhớ để khi cần lập lịch cho 50 đến 200 đơn hàng chỉ mất vài giây tính toán.

## Dẫn chứng xác thực và kết quả kiểm nghiệm

- **Kiểm tra độ chính xác đường đi tuyệt đối (`327.850` lượt đối chứng):** Đã so sánh tự động `327.850` cặp điểm tìm đường (gồm cả kịch bản đóng đường đột xuất) với phương pháp quét vét cạn chuẩn mực; kết quả thời gian di chuyển khớp tuyệt đối 100% tới từng `0,1 giây`, không có trường hợp chọn sót đường ngắn hơn.
- **Kiểm tra gắn tọa độ thực địa (`10.000` điểm GPS ngẫu nhiên):** Thử nghiệm trên `10.000` vị trí rải khắp nội đô Seattle, vùng đèo núi Cascades và ven vịnh Puget Sound cho kết quả khớp đúng mặt đường ô tô liên thông trong 100% trường hợp nằm trong vùng phủ sóng, thời gian xử lý trung bình khoảng `2 phần nghìn giây` cho điểm mới hoàn toàn.
- **Kiểm tra luật xe tải và trạm thu phí thực tế:** Đã kiểm nghiệm trực tiếp các tình huống xe cao trên `4,11 mét` tự vòng tránh cầu thấp `13'6"`, xe chở hàng nguy hiểm tự né hầm SR-99, và xe chạy hai chiều qua cầu Tacoma Narrows chỉ bị tính phí ở đúng chiều hướng Đông theo biểu giá WSDOT.
- **Hiệu quả chi phí hạ tầng:** Khi tính bảng khoảng cách cho `1.000` điểm giao nhận (tương đương `1.000.000` cặp đường đi), máy chủ nội bộ tự xử lý xong trong khoảng `3,6 đến 6,3 giây` với chi phí `0 USD`, trong khi mua `1 triệu` phần tử ma trận từ các nhà cung cấp bản đồ đám mây thông thường tốn hàng nghìn USD.

## Điểm mạnh, đánh đổi đã chọn và giới hạn thực tế

### Điểm mạnh
- **Không phát sinh cước bản đồ theo quy mô đơn hàng:** Dù điều phối viên bấm chạy thử lại 5 lần hay 50 lần mỗi sáng để so sánh phương án, công ty không tốn thêm tiền mua lượt gọi bản đồ.
- **Sát thực tế vận tải thương mại Bắc Mỹ:** Hiểu trực tiếp các biển báo hệ đo lường Mỹ (`feet`, `inches`, `pounds`, `short tons`) và quy định thu phí một chiều, thu phí theo trục xe mà bản đồ xe con không có.
- **Tiết kiệm bộ nhớ máy chủ:** Cơ chế nạp bản đồ theo vùng đang sử dụng giúp mở toàn bộ mạng đường cấp bang trong chưa đầy `0,8 giây` và giữ mức tiêu thụ bộ nhớ toàn hệ thống quanh mức `4 GB` RAM.

### Các đánh đổi vận hành đã chọn (Trade-offs)
- **Tự lưu bản đồ nội bộ thay vì gọi bản đồ thương mại trực tuyến:** Đổi lấy chi phí tra cứu `0 USD/tháng` và tốc độ lập bảng hàng nghìn điểm dừng trong vài giây, doanh nghiệp chấp nhận rằng các biển cấm đường tạm thời vừa cắm ngoài phố sáng nay sẽ không tự hiện lên cho tới khi cập nhật gói bản đồ định kỳ hoặc điều phối viên chủ động đánh dấu khóa đường trên phần mềm.
- **Chỉ giữ sẵn trong bộ nhớ bản đồ luật của 3 dòng xe chủ lực thay vì tất cả dòng xe:** Đổi lấy việc giảm một nửa dung lượng bộ nhớ máy chủ (tiết kiệm tiền thuê phần cứng), nếu trong ca làm việc xuất hiện một dòng xe chuyên dụng thứ 4 hiếm khi chạy, lượt tính đường đầu tiên cho dòng xe thứ 4 đó sẽ mất thêm khoảng `5 giây` để rà lại luật cầu đường toàn bang.
- **Chốt mức phí cầu đường neo theo khung giờ mở ca thay vì nhảy giá từng phút khi đang xếp tuyến:** Đổi lấy việc bảng chi phí ổn định giúp bộ xếp lịch so sánh công bằng các phương án và tái sử dụng ngay kết quả vừa tính trong phần nghìn giây, những chuyến xe chạy sát ranh giới chuyển giao giữa giờ thường và giờ cao điểm có thể lệch nhẹ một bậc phí trạm thu phí so với đồng hồ thực lúc xe chạm trạm.

### Giới hạn chưa hỗ trợ
- **Chưa tính góc cua hẹp tại từng ngã tư nhỏ:** Hệ thống đã chặn theo giới hạn chiều dài, chiều cao và tải trọng gắn trên đoạn đường, nhưng chưa mô phỏng bán kính vòng quay đầu kéo tại từng góc ngã tư hẹp trong khu dân cư cũ.
- **Phạm vi địa lý theo gói dữ liệu cài đặt:** Máy chủ hiện nạp gói dữ liệu bang Washington; khi công ty mở tuyến chạy xuyên sang bang Oregon hoặc Idaho thì cần nạp gói bản đồ mở rộng bao phủ cả vùng liên bang đó.
