# Module 3: Cập nhật thời tiết và dự báo tốc độ di chuyển

## Định vị tài liệu

1. **Mô tả & Đối tượng đọc:** Giải thích cách phần mềm theo dõi mưa, tuyết, băng giá và giờ cao điểm để dự báo mức độ chậm lại của giao thông, từ đó điều chỉnh giờ đến dự kiến (ETA) và lộ trình đội xe một cách có chọn lọc. Dành cho giám đốc vận hành, trưởng phòng điều vận và khách hàng đánh giá khả năng thích ứng rủi ro thời tiết của sản phẩm.
2. **Vị trí trong sản phẩm & Liên kết:** Là khối theo dõi điều kiện môi trường thực tế của hệ thống (dưới [Tổng quan sản phẩm](./00-tong-quan-san-pham.md)). Module này cập nhật hệ số tốc độ đường xuống [Module 1: Bản đồ & Luật xe tải](./01-ban-do-va-luat-xe-tai.md) và kích hoạt rà soát nguy cơ trễ hẹn tại [Module 2: Xếp lịch & Điều phối động](./02-xep-lich-va-dieu-phoi-dong.md). Bản phân tích mô hình học máy dành cho kỹ sư nằm tại [Module 3 Kỹ thuật](../developer/03-weather-ml-and-corridor-gate.md).
3. **Độ xác thực & Giá trị sử dụng:** Mô hình dự báo được huấn luyện và kiểm định độc lập trên `716.687` bản ghi đo tốc độ thực tế từ hệ thống cảm biến mặt đường cao tốc của Sở Giao thông bang Washington (WSDOT) ghép với lịch sử thời tiết giai đoạn 2024 - 2025, vượt qua bài thử vận hành liên tục 96 chu kỳ thời tiết và 13 kịch bản bão cục bộ. Giúp doanh nghiệp dự báo giờ giao hàng sát thực tế hơn trong mùa mưa tuyết vùng Tây Bắc Mỹ mà không tốn tiền mua gói dữ liệu giao thông thương mại đắt đỏ.

## Các tính năng thành phần bên trong Module 3

### 1. Kho dữ liệu lịch sử giao thông và thời tiết thực địa bang Washington
Để máy tính biết một trận mưa lớn lúc 8 giờ sáng thứ Tư làm cao tốc quanh Seattle chậm đi bao nhiêu phần trăm so với trưa Chủ Nhật nắng ráo, hệ thống đã tổng hợp hơn `716.000` bản ghi lịch sử thực tế trong hai năm 2024 - 2025 từ các trạm đo tốc độ gắn dưới mặt đường của WSDOT cùng lượng mưa, lượng mưa tích lũy 3 giờ trước, tuyết rơi, sức gió giật và nhiệt độ đóng băng mặt đường.

### 2. Bộ dự báo mức độ chậm giao thông tuân thủ quy luật vật lý
Từ kho dữ liệu trên, mô hình dự báo ước tính tốc độ thực tế cho từng nhóm đường (cao tốc, trục chính, đường khu dân cư) theo khung giờ trong ngày, ngày lễ và thời tiết hiện tại. Mô hình được khóa cứng quy luật vật lý tự nhiên: mưa to hơn, tuyết dày hơn hoặc gió giật mạnh hơn luôn chỉ giữ nguyên hoặc làm xe chạy chậm đi, tuyệt đối không bao giờ dự báo ngược đời rằng trời mưa lớn hơn lại đi nhanh hơn trời tạnh.

### 3. Cơ chế lấy tin thời tiết 2 lớp tiết kiệm trọn gói trong hạn mức miễn phí
Bang Washington có diện tích rất rộng với gần `2.300` ô khu vực có đường ô tô. Nếu cứ 15 phút lại hỏi dịch vụ thời tiết cho tất cả 2.300 ô sẽ tốn hơn 220.000 lượt hỏi mỗi ngày và phát sinh hóa đơn lớn. Phần mềm giải quyết bằng cách lấy tin 2 lớp:
- **Lớp phủ toàn bang (mỗi 60 phút):** Chỉ hỏi thời tiết tại `164` điểm mốc trải đều toàn bang rồi tự tính suy ra thời tiết cho toàn bộ các khu vực ở giữa (có tính tới độ chênh nhiệt độ vùng đèo núi).
- **Lớp chi tiết sát đội xe (mỗi 15 phút trở lên):** Hỏi trực tiếp thời tiết độ chính xác cao cho tối đa `150` ô khu vực nơi các xe của công ty đang thực sự lăn bánh. Nhờ cách chia hai lớp này, tổng lượng truy cập luôn nằm gọn bên trong gói miễn phí hàng ngày (`dưới 10.000 lượt/ngày`).

### 4. Cổng lọc theo hành lang xe chạy và cơ chế dự phòng khi mất mạng
Không phải cứ nơi nào có mưa là máy chủ lại phải tính lại bản đồ và đổi tuyến:
- **Chỉ phản ứng với mưa bão nằm trên hành lang đội xe:** Hệ thống vẽ một dải hành lang dọc theo toàn bộ tuyến đường các xe đang đi (bao gồm cả các thành phố xe chỉ chạy xuyên qua chứ không ghé dừng, ví dụ xe đi từ Seattle xuống Olympia xuyên qua Tacoma, kèm vành đai đệm khoảng 20 km xung quanh). Nếu bão nổi lên ở thành phố Spokane cách đó 450 km nơi không có xe nào chạy tới, hệ thống tự động bỏ qua không tốn công tính lại bản đồ; chỉ khi nào có đơn hàng mới mở ra hướng Spokane thì phần mềm mới tự cập nhật vùng đó ngay trước lúc tính đường.
- **Chống đổi tuyến nhấp nháy liên tục:** Khi thời tiết xấu đi làm tốc độ đường giảm từ `2%` trở lên, hệ thống áp dụng ngay lập tức để phòng trễ hẹn; ngược lại khi mưa vừa ngớt, hệ thống chờ thời tiết tốt giữ ổn định qua `2 chu kỳ liên tiếp` mới mở lại tốc độ bình thường để tránh cảnh vừa đổi đường xong mưa lại trút xuống.
- **Tự sống sót khi đứt kết nối thời tiết:** Nếu nguồn tin thời tiết bên ngoài bảo trì hoặc quá hạn trên 60 phút, hệ thống tự hạ xuống dùng bảng tốc độ trung bình theo khung giờ kẹt xe lịch sử của từng vùng để ca điều vận vẫn chạy thông suốt.

## Dẫn chứng xác thực và kết quả kiểm nghiệm

- **Giảm `24,8%` sai số dự báo trên cao tốc (riêng giờ cao điểm giảm `28,2%`):** Chấm điểm độc lập trên `105.904` lượt đo tốc độ thật từ cảm biến cao tốc WSDOT trong nửa cuối năm 2025 (dữ liệu mô hình chưa từng nhìn thấy lúc học), mô hình dự báo mới giảm `24,8%` sai số trung bình so với cách nhân bảng hệ số mưa cố định truyền thống, và giảm `28,2%` sai số vào các khung giờ kẹt xe sáng - chiều.
- **Kiểm tra `10.000` tình huống thời tiết khắc nghiệt tăng dần:** Đạt tỷ lệ tuân thủ quy luật vật lý `100%` (không có bất kỳ ca nào dự báo đường trơn trượt lại chạy nhanh hơn đường khô).
- **Độ chính xác ước lượng thời tiết vùng giữa các trạm:** Phương pháp suy rộng thời tiết trên `423.216` mẫu kiểm tra độc lập tháng 12/2025 giúp giảm `40,8%` sai số lượng mưa so với cách lấy trung bình khoảng cách đơn giản, giữ đúng mức mưa bằng `0 mm` cho các vùng đang nắng ráo.
- **Cắt bỏ trên `76%` lượt tính lại bản đồ vô ích:** Trong bài thử chạy suốt 96 chu kỳ thời tiết liên tiếp cùng 13 kịch bản kiểm thử hành lang, hệ thống cắt bỏ toàn bộ các đợt cập nhật nhiễu nhỏ dưới 2% hoặc mưa bão nằm ngoài vùng hoạt động của đội xe.

## Điểm mạnh, đánh đổi đã chọn và giới hạn thực tế

### Điểm mạnh
- **Biết phân biệt mưa giờ cao điểm nội đô với mưa ban trưa ngoại thành:** Cùng một lượng mưa nhưng rơi vào lúc 8 giờ sáng trên trục cao tốc vào trung tâm Seattle sẽ được dự báo mức nghẽn sát thực tế hơn nhiều so với hệ số cố định.
- **Chi phí vận hành dữ liệu thời tiết bằng `0 USD`:** Thiết kế lấy tin 2 lớp giữ lưu lượng gọi hàng ngày nằm an toàn trong hạn mức miễn phí mà vẫn có dữ liệu sát từng khu vực xe chạy.
- **Không làm xáo trộn đội xe vì nhiễu thời tiết xa:** Mưa tuyết ở đầu bên kia bang không làm tốn tài nguyên máy chủ và không gây báo động giả cho đội xe đang giao hàng nội thành.

### Các đánh đổi vận hành đã chọn (Trade-offs)
- **Lấy tin thời tiết 2 lớp (164 điểm mốc toàn bang + 150 khu vực có xe chạy) thay vì mua dữ liệu chi tiết cho cả 2.300 khu vực mỗi 15 phút:** Đổi lấy việc không tốn tiền mua gói dữ liệu thời tiết thương mại đắt đỏ, các vùng đèo núi hoặc nông thôn xa chưa có xe của công ty đi tới sẽ dùng số liệu ước lượng từ các trạm lân cận (chỉ khi xe thực sự đi vào vùng đó hệ thống mới chuyển sang lấy tin trực tiếp độ chính xác cao).
- **Chờ đủ 2 chu kỳ tạnh ráo mới mở lại tốc độ bình thường và chỉ đổi lịch khi xe trễ từ 10 phút trở lên:** Đổi lấy sự ổn định trên đường (tài xế không bị đổi tuyến liên tục mỗi khi cơn mưa ngớt vài phút rồi mưa lại), hệ thống chấp nhận bảo thủ giữ dự báo đường chậm thêm khoảng `15 đến 30 phút` sau khi mưa vừa tạnh hẳn.
- **Hoãn cập nhật bản đồ cho các cơn bão nằm ngoài hành lang đội xe:** Đổi lấy việc tiết kiệm hơn `76%` thời gian xử lý vô ích của máy chủ trong ca, nếu bất ngờ có một đơn hàng mới tinh mở ra đúng vùng xa vừa có bão trước đó, lượt tra cứu đầu tiên về vùng xa đó sẽ chờ thêm khoảng `5 đến 8 giây` để máy chủ đồng bộ thời tiết vùng bão rồi mới trả kết quả.

### Giới hạn chưa hỗ trợ
- **Chưa đọc cảnh báo tai nạn giao thông đột xuất theo từng phút:** Nếu trên cao tốc trời nắng đẹp nhưng vừa xảy ra va chạm xe làm khóa làn cách đây vài phút, mô hình thời tiết chưa tự biết sự cố đó (hạng mục ghép luồng cảnh báo sự cố trực tiếp đang nằm ở kế hoạch nâng cấp tiếp theo).
- **Đường nhánh nhỏ trong khu dân cư chưa có cảm biến tốc độ mặt đường thật:** Cảm biến tốc độ miễn phí của bang Washington chỉ lắp trên trục cao tốc; với đường nhỏ trong khu dân cư, độ chậm được mô hình ước lượng từ mật độ đô thị và lượng mưa.
