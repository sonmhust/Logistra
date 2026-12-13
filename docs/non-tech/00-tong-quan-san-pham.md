# Tổng quan sản phẩm FleetDispatch (Dành cho Quản lý & Vận hành)

## Định vị tài liệu

1. **Mô tả & Đối tượng đọc:** Giới thiệu bức tranh toàn cảnh về phần mềm điều phối đội xe FleetDispatch bằng ngôn ngữ nghiệp vụ vận tải. Tài liệu dành cho chủ doanh nghiệp logistics, giám đốc vận hành, trưởng phòng điều vận, bộ phận kế toán chi phí và khách hàng đánh giá sản phẩm (không yêu cầu kiến thức lập trình).
2. **Vị trí trong sản phẩm & Liên kết:** Đây là tài liệu mở đầu ở mức khái quát cao nhất của bộ tài liệu phi kỹ thuật. Sau khi đọc bản này để nắm luồng hoạt động chung, người đọc có thể mở tiếp 4 tài liệu chi tiết về [Bản đồ & Luật xe tải](./01-ban-do-va-luat-xe-tai.md), [Xếp lịch & Điều phối động](./02-xep-lich-va-dieu-phoi-dong.md), [Thời tiết & Dự báo tốc độ](./03-thoi-tiet-va-du-bao-toc-do.md) và [Vận hành & Giao diện](./04-van-hanh-va-giao-dien.md). Nếu bạn là kỹ sư phần mềm muốn xem cấu trúc mã nguồn, hãy chuyển sang [Bản tổng quan kỹ thuật](../developer/00-architecture-overview.md).
3. **Độ xác thực & Giá trị sử dụng:** Mọi thông số trong bài đều lấy từ hệ thống đang chạy thật trên dữ liệu đường bộ toàn bang Washington (Mỹ), biểu phí cầu đường công bố của Sở Giao thông Washington (WSDOT), dữ liệu trạm đo tốc độ cao tốc giai đoạn 2024 - 2025 và các ca chạy thử 200 đến 300 đơn hàng. Tài liệu giúp khách hàng hiểu rõ phần mềm cắt giảm chi phí ở đâu và những giới hạn nào cần lưu ý khi đưa vào vận hành thật.

## Bài toán thực tế mà FleetDispatch giải quyết

Trong một công ty vận tải hàng hóa đường bộ có từ vài chục đến hàng trăm đơn lấy và giao hàng mỗi ngày, phòng điều vận thường vướng bốn khó khăn lớn:
1. **Đường đi của ô tô con khác đường đi của xe tải nặng:** Các bản đồ phổ thông hay dẫn xe tải 36 tấn đi vào cầu vượt gầm thấp, đường cấm xe tải, hầm cấm hàng nguy hiểm hoặc tính sai phí trạm thu phí theo số trục xe và khung giờ cao điểm.
2. **Xếp tuyến thủ công chỉ nhìn quãng đường gần mà quên tải trọng và giờ hẹn:** Giao một kiện hàng nhẹ 50 kg trước rồi mới chở kiện hàng 10 tấn đi vòng quanh thành phố làm xe tốn nhiều dầu hơn hẳn việc trút kiện hàng 10 tấn xuống trước.
3. **Kế hoạch đầu ngày dễ vỡ khi vào ca thật:** Giữa ngày luôn có khách đặt thêm đơn giao gấp hoặc mưa bão làm tắc cao tốc. Nếu xếp lại toàn bộ lịch trình từ đầu, tài xế đang chạy ngoài đường bị đổi điểm đến liên tục sẽ rối loạn và trễ hẹn dây chuyền.
4. **Chi phí thuê dịch vụ bản đồ bên ngoài tăng nhanh theo quy mô:** Khi cần kiểm tra hàng chục nghìn cặp điểm đi và đến để ghép đơn cho nhiều loại xe, hóa đơn gọi dịch vụ bản đồ thương mại tính theo lượt tra cứu rất tốn kém.

FleetDispatch gom toàn bộ quy trình này về chạy tự chủ trên máy chủ riêng của doanh nghiệp: tự đọc danh sách đơn hàng Excel mỗi sáng, kiểm tra địa chỉ, chọn loại xe hợp luật, tính tổng chi phí thực tế (tiền lương giờ lái, tiền dầu theo khối lượng hàng trên thùng, phí qua trạm thu phí, phí bến bãi) và điều chỉnh lịch chạy êm ái ngay trong ngày.

## Cách một ngày làm việc diễn ra trên phần mềm

```mermaid
flowchart LR
    A["1. Đầu ca sáng: Tải file Excel đơn hàng & danh mục xe"] --> B["2. Hệ thống tự kiểm tra lỗi số liệu & xác định vị trí giao nhận"]
    B --> C["3. Tính đường hợp lệ & chi phí thật cho từng loại xe"]
    C --> D["4. Xếp lịch tối ưu cho từng đầu xe trong 15 đến 30 giây"]
    D --> E["5. Trong ca chạy: Khóa cứng các điểm xe sắp ghé trong 30 phút tới"]
    E --> F["6. Tự chèn đơn gấp có lời & chỉ nắn tuyến cho xe bị mưa bão làm trễ hẹn"]
```

Quy trình trên chia về 4 khối chức năng chính của sản phẩm:

### Khối 1. Bản đồ riêng, luật cấm xe tải và phí cầu đường
Hệ thống nạp sẵn toàn bộ mạng lưới đường bộ bang Washington ngay trên máy chủ nội bộ, không phải mua lượt tra cứu bản đồ bên ngoài. Mỗi loại xe trong đội (xe tải thùng 3 tấn, xe chở hàng nguy hiểm 8 tấn, xe đông lạnh, xe đầu kéo 5 trục) đều được đối chiếu riêng với chiều cao gầm cầu, tải trọng cho phép, đường cấm tải và bảng giá trạm thu phí theo từng chiều đi và khung giờ trong ngày.
- Xem chi tiết dẫn chứng, điểm mạnh và giới hạn tại: [Module 1: Bản đồ riêng, luật cấm xe tải và phí cầu đường](./01-ban-do-va-luat-xe-tai.md).

### Khối 2. Xếp lịch giao nhận đầu ngày và điều phối động trong ca
Điều phối viên tải lên bảng kế hoạch Excel quen thuộc. Phần mềm tự phát hiện lỗi nhập liệu, tìm tọa độ giao hàng (ưu tiên vị trí cổng kho mà tài xế từng xác nhận thực tế), rồi chia đơn cho đội xe sao cho tổng chi phí vận hành thấp nhất: biết gom giảm số đầu xe phải xuất bến, ưu tiên giao đơn nặng trước để tiết kiệm nhiên liệu và không tính trùng phí vào cổng khi nhiều đơn nằm chung một kho. Khi xe đã lăn bánh, phần mềm giữ cố định các điểm dừng trong 30 phút tới để tài xế yên tâm lái; đơn khẩn mới phát sinh được chèn trong vài phần nghìn giây nếu tiền phụ phí giao nhanh bù đắp được chi phí đường vòng.
- Xem chi tiết dẫn chứng, điểm mạnh và giới hạn tại: [Module 2: Xếp lịch giao nhận đầu ngày và xử lý đơn phát sinh trong ca](./02-xep-lich-va-dieu-phoi-dong.md).

### Khối 3. Cập nhật thời tiết và dự báo tốc độ di chuyển
Thay vì coi đường lúc nào cũng thông thoáng như nhau, hệ thống tự lấy tin thời tiết định kỳ trên toàn vùng và dự báo mức độ chậm lại của từng hạng đường theo mưa, tuyết, băng giá và khung giờ cao điểm. Phần mềm chỉ cập nhật lại bản đồ khi thời tiết biến động ngay trên hành lang các tuyến xe đang chạy (bỏ qua mưa giông ở thành phố xa không có xe của công ty đi qua) và chỉ đổi lộ trình của những xe có nguy cơ trễ giờ hẹn từ 10 phút trở lên.
- Xem chi tiết dẫn chứng, điểm mạnh và giới hạn tại: [Module 3: Cập nhật thời tiết và dự báo tốc độ di chuyển](./03-thoi-tiet-va-du-bao-toc-do.md).

### Khối 4. Màn hình điều hành trực tuyến và vận hành máy chủ gọn nhẹ
Nhân viên điều vận theo dõi trực tiếp vị trí xe, tuyến đường, chi phí cầu đường và tiến độ xếp lịch trên trình duyệt web. Khi có thay đổi lộ trình do đơn mới hoặc mưa bão, màn hình tự cập nhật mượt mà không cần tải lại trang. Toàn bộ hệ thống đã được tinh gọn để chạy trọn vẹn trên một máy chủ tiêu chuẩn chỉ dùng khoảng 4 GB bộ nhớ RAM, không phát sinh cước bản đồ theo lượt mỗi tháng.
- Xem chi tiết dẫn chứng, điểm mạnh và giới hạn tại: [Module 4: Màn hình điều hành trực tuyến và chi phí hạ tầng máy chủ](./04-van-hanh-va-giao-dien.md).

## Bốn đánh đổi kinh tế và vận hành đã chọn (Trade-offs)

Không có phần mềm điều vận nào vừa miễn phí bản đồ, vừa ra lịch tức thì trong 1 giây, vừa tối ưu tuyệt đối đến từng xu, lại vừa không bao giờ đổi lịch của tài xế. Hệ thống hiện tại chủ động chọn 4 sự đánh đổi sau đây để khớp với điều kiện vận hành thực tế của doanh nghiệp vừa và lớn:

| Quyết định đã chọn (thay cho cách làm khác) | Doanh nghiệp được lợi gì | Cái giá chấp nhận đánh đổi | Khi nào cần thay đổi quyết định này |
|:---|:---|:---|:---|
| **1. Tự chạy bản đồ riêng trên 1 máy chủ nội bộ** (thay vì mua gói dịch vụ bản đồ đám mây tính tiền theo lượt) | Cước bản đồ hàng tháng bằng `0 USD` dù xếp thử lại bao nhiêu lần mỗi ngày; toàn bộ dữ liệu khách hàng nằm trong máy chủ công ty. | Công ty phải tự duy trì một máy chủ `8 GB RAM` và định kỳ cập nhật gói dữ liệu bản đồ mới khi đường sá ngoài đời xây thêm cầu hoặc đổi biển báo. | Khi công ty chỉ có vài ba chiếc xe chạy lẻ tẻ mỗi ngày (mua lẻ dịch vụ bản đồ ngoài có thể tiện hơn tự quản lý máy chủ). |
| **2. Khóa cứng lịch trình 30 phút tới của tài xế đang chạy** (thay vì cho phần mềm xáo trộn lại toàn bộ đội xe mỗi khi có đơn mới) | Tài xế yên tâm lái xe an toàn, không bị đổi điểm giao sát nút gây nhầm hàng hoặc trễ hẹn dây chuyền với khách đã báo giờ. | Bỏ qua một số phương án ghép đơn trên giấy có thể rẻ hơn vài USD tiền dầu nhưng đòi hỏi phải bẻ lái chiếc xe đang ở ngay gần điểm lấy hàng mới. | Khi đội xe chạy mặt hàng giao nhanh nội thành bằng xe nhỏ chưa chốt giờ hẹn trước với người nhận. |
| **3. Chốt lịch sau 15 đến 30 giây tính toán** (thay vì để máy chạy hàng chục phút vét cạn mọi phương án) | Điều phối viên nhận được bảng phân xe ngay trong buổi họp giao ca sáng mà vẫn tiết kiệm khoảng `30%` chi phí so với xếp tay. | Phương án tìm được trong 15 giây có thể còn chênh nhẹ `1% đến 2%` so với phương án chạy máy tính sâu suốt hàng giờ đồng hồ. | Khi lập kế hoạch tuyến cố định dài hạn cho cả quý (lúc đó có thể tăng thời gian chạy lên vài phút để vắt thêm phần trăm tiết kiệm cuối). |
| **4. Chỉ giữ sẵn trong bộ nhớ bản đồ luật của 3 dòng xe chủ lực** (thay vì nạp thường trực hàng chục dòng xe khác nhau) | Giữ dung lượng bộ nhớ máy chủ gọn quanh mức `4 GB RAM`, tiết kiệm tiền thuê phần cứng hàng tháng. | Nếu trong ca xuất hiện dòng xe đặc chủng thứ 4 ít khi dùng tới, lần đầu tính đường cho dòng xe lạ đó phải chờ thêm khoảng `5 giây` để áp luật cầu đường. | Khi công ty vận hành thường xuyên từ 5 đến 10 chủng loại xe có kích thước và tải trọng khác hẳn nhau trong mọi ca làm việc (cần nâng máy chủ lên `16 GB RAM`). |

## Tóm tắt giá trị thực tế và ranh giới áp dụng hiện tại

| Khía cạnh đánh giá | Kết quả đạt được trên hệ thống hiện tại | Giới hạn thực tế khách hàng cần biết trước |
|:---|:---|:---|
| **Hiệu quả chi phí chạy xe** | Giảm khoảng `30,5%` tổng chi phí vận hành so với cách ghép đơn tuần tự thông thường trên bài thử 200 đơn hàng; tự tính đủ lương giờ lái, dầu theo tải, cầu đường và phí bến bãi. | Công thức tính dầu hiện dựa trên tải trọng hàng, loại đường và mức kẹt xe; chưa cộng thêm độ dốc đèo núi và mức hao nhiên liệu riêng của từng xe cũ/mới. |
| **Tốc độ ra lịch điều vận** | Xếp xong lịch đầu ngày cho 200 đơn / 12 xe trong khoảng `15 đến 24 giây`; xét duyệt và chèn một đơn giao gấp mới trong khoảng `2 phần nghìn giây`. | Địa chỉ khách nhập quá mơ hồ (chỉ ghi mã vùng bưu chính rộng hàng chục km mà thiếu tên đường) sẽ bị hệ thống chặn lại yêu cầu nhân viên kiểm tra, không tự đoán bừa. |
| **Chủ động hạ tầng & Chi phí cố định** | Chạy độc lập 100% việc tìm đường và giải mã địa chỉ trên máy chủ nội bộ (tốn khoảng `3,9 đến 4,3 GB` RAM); phí dịch vụ bản đồ ngoài bằng `0 USD/tháng`. | Bản đồ hiện đang nạp dữ liệu chuẩn của bang Washington (Mỹ); muốn chuyển sang quốc gia hoặc vùng khác cần nạp bộ dữ liệu bản đồ và bảng phí cầu đường của vùng đó. |
| **Thích ứng thời tiết & Độ ổn định** | Dự báo tốc độ cao tốc khi mưa bão chính xác hơn `24,8%` so với bảng quy tắc cố định; tự chuyển về bảng tốc độ lịch sử nếu đứt mạng internet. | Dự báo học từ trạm đo tốc độ thật trên đường cao tốc; với đường nhánh nhỏ trong khu dân cư không có trạm đo, hệ thống dùng công thức ước lượng theo mật độ và lượng mưa. |
