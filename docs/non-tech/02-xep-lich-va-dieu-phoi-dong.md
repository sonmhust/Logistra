# Module 2: Xếp lịch giao nhận đầu ngày và xử lý đơn phát sinh trong ca

## Định vị tài liệu

1. **Mô tả & Đối tượng đọc:** Giải thích cách phần mềm nhận tệp đơn hàng Excel mỗi sáng, kiểm tra địa chỉ, chia đơn tối ưu cho đội xe không đồng nhất và tự xử lý các đơn hàng đặt gấp ngay trong lúc xe đang chạy ngoài đường. Dành cho trưởng phòng điều vận, nhân viên lập lịch, giám đốc vận hành và bộ phận chăm sóc khách hàng nhận đơn.
2. **Vị trí trong sản phẩm & Liên kết:** Nằm ở trung tâm nghiệp vụ điều vận (dưới [Tổng quan sản phẩm](./00-tong-quan-san-pham.md)). Module này lấy bảng thời gian và chi phí cầu đường từ [Module 1: Bản đồ & Luật xe tải](./01-ban-do-va-luat-xe-tai.md), nhận cảnh báo trễ giờ do mưa bão từ [Module 3: Thời tiết & Dự báo tốc độ](./03-thoi-tiet-va-du-bao-toc-do.md) và đẩy lịch trình từng xe lên màn hình tại [Module 4: Vận hành & Giao diện](./04-van-hanh-va-giao-dien.md). Bản kỹ thuật tương ứng dành cho lập trình viên nằm tại [Module 2 Kỹ thuật](../developer/02-vrp-solver-and-geocoding.md).
3. **Độ xác thực & Giá trị sử dụng:** Đã kiểm chứng đối chiếu trên 10.000 kịch bản tính chi phí tuyến xe (sai số bằng 0), chạy thực nghiệm trên các bộ kế hoạch 200 đến 300 đơn hàng tại khu vực đô thị Seattle - Tacoma - Bellevue và kho lưu trữ 445.000 địa điểm thực tế. Giúp phòng điều vận rút thời gian xếp lịch mỗi sáng từ hàng giờ làm tay xuống dưới 30 giây, giảm chi phí nhiên liệu và đầu xe xuất bến, đồng thời báo giá nhận hay từ chối đơn giao gấp ngay trong lúc đang nghe điện thoại khách hàng.

## Các tính năng thành phần bên trong Module 2

### 1. Bộ quản lý danh mục đội xe và kiểm duyệt tệp đơn hàng Excel 5 bảng
Công ty khai báo một lần danh sách các dòng xe đang sở hữu (tải trọng cân nặng, thể tích thùng, số khay pallet, thiết bị nâng hạ hoặc thùng lạnh, lương tài xế theo giờ, chi phí mở ca cố định). Mỗi sáng, nhân viên chỉ cần đánh dấu số xe nghỉ bảo dưỡng và tải tệp Excel đơn hàng lên. Phần mềm tự soát lỗi ngay cửa vào: phát hiện ô Excel bị gộp sai, mã đơn bị nhập trùng, hoặc tổng cân nặng các mặt hàng chi tiết không khớp với phiếu đơn tổng để báo nhân viên sửa ngay trước khi xếp tuyến.

### 2. Bộ tìm tọa độ địa chỉ Mỹ 5 lớp và sổ tay cổng kho tài xế xác nhận
Khi đơn hàng chỉ ghi địa chỉ chữ mà không có tọa độ GPS, hệ thống tự tra cứu qua 5 lớp ưu tiên nội bộ mà không tốn phí gọi dịch vụ ngoài:
- Nếu có sẵn tọa độ hợp lệ trên phiếu thì dùng ngay.
- Nếu là khách quen mà lần giao trước tài xế đã bấm nút xác nhận đúng vị trí cổng nhập hàng thực tế, hệ thống lấy chính xác cổng kho đó.
- Nếu là khách mới, hệ thống chuẩn hóa cách viết tên đường kiểu bưu chính Mỹ và dò trong kho `445.000` địa điểm nội bộ, rồi ước lượng theo dãy số nhà trên phố.
- Với những địa chỉ thiếu số nhà chỉ tìm được giữa con đường, phần mềm tự gắn nhãn cảnh báo để nhân viên kiểm tra lại; riêng các địa chỉ quá sơ sài chỉ có mã vùng bưu chính rộng hàng chục km sẽ bị từ chối thẳng để tránh xếp sai lịch cả chuyến xe.

### 3. Bộ tính chi phí chuyến xe có xét nhiên liệu theo tải hàng và gom phí bến bãi
Khi ghép các đơn hàng lên một xe, phần mềm kiểm tra đồng thời 4 giới hạn thùng xe (cân nặng kg, thể tích khối, số pallet, số kiện), yêu cầu thùng đông lạnh hoặc bửng nâng, và khung giờ mở cửa của từng khách. Điểm khác biệt về mặt tài chính gồm hai cơ chế:
- **Tính tiền dầu theo độ nặng thực tế trên từng chặng:** Xe chở đầy 15 tấn hàng tiêu hao nhiều dầu hơn hẳn lúc thùng rỗng. Hệ thống tính chính xác số tấn hàng đang nằm trên xe ở từng đoạn đường, nhờ đó tự biết sắp xếp ghé giao các đơn hàng nặng trước để xe nhẹ tải ở các chặng sau.
- **Không tính trùng phí vào cổng kho:** Nếu một xe nhận hoặc giao 4 đơn hàng khác nhau tại cùng một trung tâm kho vận trong một lần ghé, phí vào cổng bến bãi chỉ tính đúng 1 lần duy nhất.

### 4. Bộ giải xếp lịch đầu ngày và tự động gom giảm số xe phải mở ca
Từ hàng trăm đơn hàng và hàng chục đầu xe khác cỡ, phần mềm chạy song song nhiều phương án tìm kiếm trong khoảng `15 đến 30 giây` (tùy mức thời gian điều phối viên chọn): vừa thử hoán đổi các cặp điểm lấy - giao giữa các xe để giảm quãng đường chạy rỗng, vừa chủ động dồn đơn để cắt bớt những chiếc xe chỉ chở lèo tèo vài kiện hàng, giúp công ty tiết kiệm chi phí cố định mỗi lần điều thêm một tài xế và đầu xe ra đường.

### 5. Cơ chế khóa lịch 30 phút tới, chèn đơn giao gấp và dời lịch đơn trễ
Khi ca chạy đã bắt đầu ngoài thực địa, phần mềm tuân thủ quy tắc bảo vệ tài xế:
- **Khóa cứng vùng cam kết 30 phút:** Mọi điểm dừng mà tài xế sắp ghé trong vòng 30 phút tới cùng toàn bộ số hàng đã bốc lên thùng xe đều được khóa cố định, không bao giờ bị phần mềm tự ý đổi sang xe khác.
- **Xét duyệt đơn đặt gấp trong tích tắc (`~2 phần nghìn giây`):** Khi có khách gọi đặt đơn giao ngay trong ngày, hệ thống chỉ chèn vào phần lịch trình sau mốc 30 phút tới và tự so sánh: nếu chi phí tăng thêm (tiền dầu, giờ lái, cầu đường phát sinh) nhỏ hơn hoặc bằng khoản phụ phí giao nhanh khách trả thì nhận đơn ngay; nếu chưa có xe trống hợp lý thì đưa vào hàng đợi tự thử lại định kỳ mà không bỏ rơi đơn có cam kết gấp.
- **Chỉ nắn tuyến những xe thực sự bị ảnh hưởng:** Khi mưa bão làm chậm đường, hệ thống chỉ tính lại phần đuôi lộ trình cho đúng những xe bị trượt dự kiến đến nơi từ `10 phút` trở lên hoặc sắp trễ giờ đóng cửa kho khách hàng, giữ nguyên lịch của các xe còn lại.

## Dẫn chứng xác thực và kết quả kiểm nghiệm

- **Tiết kiệm `30,5%` tổng chi phí vận hành trên bài thử 200 đơn:** Trên bộ dữ liệu kiểm thử áp lực cao gồm 200 đơn hàng và 12 đầu xe hỗn hợp tại bang Washington, phương án xếp lịch sâu của hệ thống giảm `30,5%` tổng chi phí so với cách xếp đơn tuần tự thông thường.
- **Độ chính xác công thức tính tiền và giờ tuyệt đối (`10.000 / 10.000` kịch bản):** Đã kiểm tra đối chiếu tự động `10.000` lộ trình ngẫu nhiên phức tạp và `1.000` bài kiểm tra nhiên liệu theo tải hàng; kết quả khớp 100% đến từng xu chi phí và từng giây chờ đợi tại kho, đồng thời trùng khít `0,00%` sai lệch so với nghiệm tối ưu tuyệt đối trên các bài toán quy mô nhỏ kiểm chứng được bằng vét cạn.
- **Tốc độ thực tế trên máy chủ đang chạy:**
  - Xếp lịch đầu ngày cho bộ 200 đơn / 53 điểm dừng / 12 xe (chọn mức tối ưu 15 giây): lần bấm đầu tiên sau khi bật máy mất khoảng `24 giây` (gồm 8,2 giây trích xuất bảng chi phí 3 loại xe và 15,2 giây tối ưu tuyến); bấm chạy lại cùng bộ điểm dừng để thử kịch bản khác chỉ mất `15,5 giây` (riêng bước bảng đường đi rút xuống dưới `0,01 giây`).
  - Xếp lịch cho bộ lớn 300 đơn hàng mất khoảng `10,7 đến 15 giây` tùy cấu hình; chèn thêm 1 đơn hàng khẩn giữa ca mất trung bình `2 phần nghìn giây`.

## Điểm mạnh, đánh đổi đã chọn và giới hạn thực tế

### Điểm mạnh
- **Tối ưu theo tiền thật của doanh nghiệp thay vì chỉ đếm số km:** Biết cân đối giữa phí mở ca đầu xe, lương giờ tài xế, dầu theo tải hàng, vé cầu đường, phí bến bãi và tiền phạt trễ hẹn.
- **Tài xế dễ làm việc ngoài thực địa:** Nhờ vùng khóa cứng 30 phút và giới hạn không xáo trộn quá nhiều điểm dừng trên một xe khi cập nhật giữa ca, tài xế không bị đổi hướng bất ngờ khi đang tới gần cổng khách.
- **Càng chạy lâu địa chỉ càng chính xác:** Sổ tay lưu lại vị trí cổng kho do chính tài xế xác nhận thực tế giúp các đơn hàng lặp lại về sau gắn trúng cổng bốc hàng ngay lập tức.

### Các đánh đổi vận hành đã chọn (Trade-offs)
- **Tìm phương án tốt trong 15 đến 30 giây thay vì chạy máy hàng giờ tìm phương án rẻ tuyệt đối:** Đổi lấy tốc độ ra lịch nhanh ngay đầu buổi giao ca (đã tiết kiệm khoảng `30,5%` chi phí so với xếp tuần tự), phương án trả về có thể chênh nhẹ `1% đến 2%` so với nghiệm lý thuyết nếu treo máy tính chạy suốt nhiều giờ, và hai lần bấm chạy độc lập có thể xê dịch nhẹ thứ tự vài điểm dừng tương đương nhau.
- **Khóa cứng lịch 30 phút tới và hạn chế số điểm đổi trên mỗi xe thay vì tối ưu tự do toàn cục giữa ca:** Đổi lấy sự an toàn và ổn định cho tài xế đang lái ngoài đường, phần mềm chấp nhận từ chối hoặc xếp vòng những đơn đặt gấp mà muốn ăn lời tối đa thì buộc phải bẻ lái gấp chiếc xe đang sắp ghé điểm hẹn kế tiếp.
- **Từ chối thẳng địa chỉ chỉ ghi mã vùng bưu chính thay vì tự chấm đại vào tâm khu vực:** Đổi lấy việc bắt nhân viên điều vận phải kiểm tra lại vài dòng địa chỉ khách ghi thiếu tên đường ngay lúc tải file Excel, công ty tránh được thảm họa cho xe tải chạy nhầm hàng chục km tới tâm vùng bưu chính làm vỡ giờ hẹn của toàn bộ các đơn sau trên xe.

### Giới hạn chưa hỗ trợ
- **Chưa tính thêm độ dốc đèo núi vào mức đốt dầu và chưa tự chèn giờ nghỉ giải lao đường dài:** Công thức dầu hiện tính theo khối lượng hàng, loại đường và mức kẹt xe (chưa có bản đồ độ dốc địa hình); phần mềm quản lý giờ mở ca và đóng ca nhưng chưa tự chèn 30 phút nghỉ bắt buộc sau 8 tiếng lái liên tục theo luật đường dài liên bang Mỹ.
- **Mỗi đơn hàng hiện đi trọn trên một xe:** Chưa hỗ trợ nghiệp vụ tách một đơn lớn lên hai xe nhỏ hoặc trung chuyển hàng qua trạm sang tải giữa đường.
