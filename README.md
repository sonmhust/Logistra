# SoosleMap — Hệ thống Định tuyến & Điều phối Giao nhận Động (Dynamic PDPTW + CCH)

## 1. Mô tả nghiệp vụ tổng thể

Hệ thống phục vụ bài toán **Điều phối Lấy–Giao hàng Động theo Chu kỳ có Cam kết (Periodic Dynamic Pickup & Delivery Problem with Time Windows and Commitment — DP-PDPTW-C)** trên mạng lưới đường thực tế bang Washington (Mỹ):

- **Đầu ngày:** Nhập kế hoạch gốc từ file Excel 6 sheet (`Locations`, `Depots`, `Vehicles`, `Orders`, `OrderItems`, `Rules`), chuẩn hóa & định vị địa chỉ khách hàng, tính ma trận thời gian/quãng đường `N × N`, và lập lịch gốc cho toàn bộ đội xe không đồng nhất.
- **Trong ngày:** Đơn mới (điểm lấy, điểm giao, tải đa chiều `kg`/`m³`/`pallet`/`kiện`, khung giờ, yêu cầu xe chuyên dụng) đến liên tục. Cứ mỗi chu kỳ (khởi điểm `10–15 phút`, cấu hình được), hệ thống thực hiện 3 việc:
  1. **Quyết định nhận, hoãn hay từ chối** từng đơn mới kèm lý do cụ thể (quá tải, trễ khung giờ, không có xe tương thích).
  2. **Tối ưu lại phần lộ trình chưa cam kết** của cả đội xe và mở rộng nhanh ma trận điểm dừng sang `(N+m) × (N+m)` mà không tính lại khối `N × N` cũ.
  3. **Phát hành phiên bản kế hoạch mới** cho tài xế nếu cải thiện đủ lớn và mức thay đổi nằm trong giới hạn ổn định.

### Quy tắc vận hành cốt lõi
- **Đóng băng (Commitment):** Cố định các điểm đã xong, điểm đang di chuyển tới, các điểm trong vùng cam kết `30 phút` tới (cấu hình được), và hàng đã bốc lên xe (ghim cứng vào xe hiện tại, không chuyển sang xe khác).
- **Ổn định (Stability):** Mỗi xe chỉ được đổi tối đa `k` điểm mỗi chu kỳ (khởi điểm `k = 2`); mọi thay đổi thứ tự đều bị tính phạt trong hàm mục tiêu.
- **Duyệt phát hành:** Phiên bản mới phát hành sau khi nhân viên duyệt, hoặc tự duyệt nếu độ lệch nằm dưới ngưỡng cấu hình.
- **Hàm mục tiêu:** Tối thiểu hóa tổng chi phí tiền tệ gồm: phạt đơn không phục vụ + chi phí cố định mỗi xe + chi phí giờ chạy & dặm chạy (cần đủ cả 2 metric **thời gian** và **quãng đường**) + phạt giao trễ mềm + phạt thay đổi kế hoạch.

---

## 2. Lớp dữ liệu đầu vào sạch & Chuẩn bị Ma trận (`Phase 6.1-A` — Đã hoàn thành)

Trước khi bộ giải đội xe (`Phase 6.1-B`) chạy tối ưu, Giai đoạn 1 chuẩn hóa toàn bộ đầu vào thành dữ liệu sạch và tính sẵn ma trận chi phí di chuyển:

1. **Nhập & Kiểm định XLSX 6 Sheet (`POST /vrp/import-xlsx`):**
   - Kiểm tra cấu trúc chuẩn 1 dòng tiêu đề, chặn ô gộp (`merged cells`).
   - Đối chiếu khóa ngoại giữa `Orders` $\leftrightarrow$ `Locations`, `Vehicles` $\leftrightarrow$ `Depots`, và kiểm khớp tổng trọng lượng/thể tích `OrderItems == Orders`.
2. **Geocoding 5 Tầng bang Washington & Vòng học từ Tài xế:**
   - **Tầng 1 (`EXACT_PROVIDED`):** Dùng tọa độ có sẵn trong Excel nếu hợp lệ trong vùng phủ bang Washington.
   - **Tầng 2 (`DRIVER_CONFIRMED`):** Ưu tiên tọa độ thực tế do tài xế/điều phối đã xác nhận trước đó (`POST /vrp/locations/{location_id}/confirm`, lưu bằng SQLite `WAL` riêng).
   - **Tầng 3 (`EXACT_POI_ADDRESS`):** Chuẩn hóa địa chỉ Mỹ theo chuẩn USPS (`N/NE/SW`, `St/Ave/Blvd/Way...`, bỏ `Apt/Suite/Unit`) và khớp POI chính xác trong OSM.
   - **Tầng 4 (`INTERPOLATED_RANGE`):** Nội suy tuyến tính theo dải số nhà (`addr_ranges` + hỗ trợ nạp US Census TIGER/Line theo county qua `scripts/import_tiger_wa.py`).
   - **Tầng 5 (`STREET_MIDPOINT` / `REJECTED`):** Nếu chỉ khớp tên đường thì trả về điểm giữa đoạn đường kèm cờ vàng `needs_review=True` trong `Locations_resolved.xlsx` (`POST /vrp/import-xlsx/download-resolved`). Tuyệt đối **từ chối rơi về tâm ZIP** (`ZIP_CENTROID_REJECTED`).
   - Toàn bộ điểm hợp lệ đều được **snap lên thành phần liên thông mạnh lớn nhất (`Largest SCC`)** để bảo đảm xe tải đi tới được.
3. **Ma trận CCH 2 Kênh & Mở rộng Động (`POST /route/matrix`):**
   - Tính đồng thời `time_s` (thời gian) và `dist_m` (quãng đường mét) cho `N × N` điểm dừng đầu ngày bằng Bucket-CCH song song.
   - Khi có `m` điểm mới trong ngày, mở rộng sang `(N+m) × (N+m)` chỉ bằng $O(m)$ lượt duyệt đồ thị nhờ cache vết cây khử (`fwd_traces`/`bwd_traces`).

---

## 3. Lộ trình tiếp theo

- **Giai đoạn 2 (`Phase 6.1-B`):** Bộ giải PDPTW động cho đội `N` xe (`k-Regret Insertion` + `ALNS` + `PD-LS` + `AGES` + đóng băng vùng cam kết).
- **Giai đoạn 3 (`Phase 6.1-C`):** Giả lập kiểm chứng `D0–D3`, tích hợp giao diện điều phối nhiều xe (`Multi-vehicle Polyline5`) và hook trọng số động Phase 7.
