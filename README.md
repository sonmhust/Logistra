# FleetDispatch — Dynamic Fleet Dispatch & Weather-Aware PDPTW Routing Engine

**FleetDispatch** là hệ thống điều phối đội xe giao nhận động (**Dynamic Pickup & Delivery Problem with Time Windows and Commitment — DP-PDPTW-C**) chạy trên mạng lưới đường bộ thực tế bang Washington (Mỹ), kết hợp bộ định tuyến tốc độ cao **Customizable Contraction Hierarchies (CCH)** với **Weather-Aware Live Routing** và **Rolling-Horizon Re-optimization**.

---

## 1. Mô tả nghiệp vụ cốt lõi

Hệ thống giải quyết bài toán điều phối đội xe không đồng nhất theo thời gian thực trong một ngày vận hành:

- **Đầu ngày (`POST /vrp/plan/day-start`):**
  - Nhập kế hoạch gốc từ file Excel 6 sheet (`Locations`, `Depots`, `Vehicles`, `Orders`, `OrderItems`, `Rules`).
  - Chuẩn hóa & định vị địa chỉ 5 tầng, snap điểm lên thành phần liên thông mạnh lớn nhất (`Largest SCC`).
  - Tính ma trận 2 kênh **thời gian (`time_s`)** và **quãng đường (`dist_m`)** kích thước `N × N` bằng **Bucket-CCH** song song.
  - Lập lịch gốc cho toàn bộ đội xe không đồng nhất (tải trọng đa chiều `kg`, `m³`, `pallet`, `kiện`, khung giờ Time Window, và kỹ năng/trang bị xe như `reefer`, `liftgate`, `hazmat`).

- **Trong ngày (Rolling-Horizon & Intraday Dispatch):**
  - **Nhận đơn mới & Urgent Order (`POST /vrp/plan/{session_id}/orders/add`):** Đánh giá nhanh bằng cổng chi phí biên (Cost-Benefit Gate). Đơn thường bị từ chối/hoãn (`DEFERRED`) kèm lý do cụ thể (`OVER_CAPACITY`, `TW_INFEASIBLE`, `VEHICLE_INCOMPATIBLE`, `MARGINAL_COST_EXCEEDS_EXPRESS_FEE`), trong khi đơn hỏa tốc (`is_urgent=True`) có `express_fee` bù đắp được chèn nhanh vào lộ trình và mở rộng ma trận `(N+m) × (N+m)` chỉ với $O(m)$ truy vấn CCH.
  - **Vòng lặp Rolling-Horizon (`POST /vrp/plan/{session_id}/tick`):** Dịch chuyển đồng hồ vận hành theo từng epoch, cập nhật trạng thái đơn (`LOCKED` / `IN_TRANSIT` / `DELIVERED`), đóng băng các điểm đã cam kết, đồng thời kiểm tra độ lệch ETA do thời tiết/giao thông.
  - **Đóng băng cam kết (Commitment Horizon `30 phút`):** Cố định các điểm đã hoàn thành, điểm xe đang di chuyển tới, các điểm nằm trong vùng cam kết `30 phút` tới, và hàng đã bốc lên xe (`IN_TRANSIT` — ghim cứng vào xe hiện tại, không hoán đổi sang xe khác).
  - **Giám sát ETA & Thời tiết trực tiếp (`POST /vrp/plan/{session_id}/simulate-storm`):** Áp hệ số giảm tốc theo mưa/bão trên từng ô lưới (`WeatherGrid` + `WeatherRuleEngine`), đo `max_eta_drift_min` và phát hiện vi phạm khung giờ mới để kích hoạt tái tối ưu sớm (`needs_early_reopt` khi `drift >= 10 phút` hoặc phát sinh trễ TW).

---

## 2. Kiến trúc kỹ thuật đã hoàn thiện (`Phase 6.1-A` → `6.1-C`)

### Giai đoạn 1 (`Phase 6.1-A`) — Dữ liệu sạch & Ma trận CCH 2 kênh
- **Kiểm định XLSX 6 Sheet (`POST /vrp/import-xlsx`):** Chặn ô gộp, đối chiếu khóa ngoại `Orders ↔ Locations`, `Vehicles ↔ Depots`, và khớp tổng trọng lượng/thể tích `OrderItems == Orders`.
- **Geocoding 5 Tầng bang Washington:**
  1. `EXACT_PROVIDED`: Tọa độ sẵn có hợp lệ trong bang Washington.
  2. `DRIVER_CONFIRMED`: Tọa độ do tài xế/điều phối xác nhận (`POST /vrp/locations/{location_id}/confirm`, lưu SQLite `WAL`).
  3. `EXACT_POI_ADDRESS`: Chuẩn hóa địa chỉ Mỹ theo USPS và khớp POI OSM.
  4. `INTERPOLATED_RANGE`: Nội suy theo dải số nhà (hỗ trợ US Census TIGER/Line qua `scripts/import_tiger_wa.py`).
  5. `STREET_MIDPOINT` / `REJECTED`: Trả điểm giữa đoạn đường kèm cờ `needs_review=True`; tuyệt đối **không** fallback về tâm ZIP (`ZIP_CENTROID_REJECTED`).
- **Ma trận CCH 2 kênh & Mở rộng động (`POST /route/matrix`):** Cache vết cây khử (`fwd_traces` / `bwd_traces`) để mở rộng `(N+m) × (N+m)` tức thời.

### Giai đoạn 2 (`Phase 6.1-B`) — Bộ giải Hybrid PDPTW C++
- Kết hợp **k-Regret Insertion** + **ALNS** (Adaptive Large Neighborhood Search) + **PD-LS** (Pickup-Delivery Local Search) + **AGES** (Ejection/Perturbation) bằng C++/pybind11.
- Tối ưu đa mục tiêu: phạt đơn chưa phục vụ + chi phí cố định xe + chi phí giờ chạy & dặm chạy + phạt trễ mềm + phạt thay đổi kế hoạch (Stability Penalty).

### Giai đoạn 3 (`Phase 6.1-C`) — Giao diện Điều phối Trực quan & Hook Phase 7
- **Dashboard & Bản đồ đa xe (`Multi-vehicle Polyline5`):**
  - Thanh trượt hàng hóa trên thùng xe (Cargo Capacity Bar) & Gantt timeline trực quan.
  - Mô phỏng di chuyển mượt theo từng phút trên polyline đường thực tế, phân biệt chặng đã đi (nét đứt) vs chặng sắp đi (nét liền), hiển thị trạng thái bốc/dỡ hàng tại điểm dừng (`LOADING`/`UNLOADING`).
  - Nút `Simulate Rain` / `Clear Rain` kiểm chứng trực tiếp độ trễ ETA do thời tiết.
- **Đầu vào chuẩn cho Phase 7 ML/DL (`POST /vrp/plan/{session_id}/apply-speed-multipliers`):**
  - Nhận hệ số dự báo tốc độ (`cell_multipliers`, `location_multipliers`, `global_multiplier`, `model_version`), tự động clamp trong `[0.2, 1.5]`.
  - Áp dụng trực tiếp lên ma trận `time_s`, tính toán `max_eta_drift_min` và kích hoạt re-optimize có kiểm soát theo ngưỡng chống jitter.

---

## 3. Khởi chạy nhanh (Docker)

```bash
docker compose up -d --build
```

Sau khi container `routing_api` và `routing_nginx` sẵn sàng:
- Giao diện điều phối: `http://localhost/`
- Health check API: `http://localhost/health`
