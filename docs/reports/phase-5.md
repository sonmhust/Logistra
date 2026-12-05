# Phase 5 — Báo cáo Lưới Thời tiết Không gian, Lọc Largest SCC & Vùng Phủ Bản đồ

> **Ngày hoàn thành:** 2026-11-29 (cập nhật đối chiếu Phase 7 ngày 2026-12-05)
> **Nhánh phát triển:** `p5-weather-metric`
> **Mục tiêu:** Kết nối dữ liệu thời tiết theo lưới ô vào trọng số động CCH, giữ song song bản đồ khô (`base_snapshot`) để so sánh trực quan, và loại bỏ triệt để hiện tượng snap nhầm vào đảo đường cô lập trên bản đồ bang Washington.

---

## 1. Các hạng mục kỹ thuật đã triển khai

1. **Lưới ô không gian `WeatherGrid` & Dual-Snapshot ([weather_grid.h](file:///d:/Project/Google%20Maps/include/routing/weather_grid.h), [weather_grid.cpp](file:///d:/Project/Google%20Maps/src/routing/weather_grid.cpp)):**
   - Chia khung tọa độ thực của bản đồ Washington trong `cch_topo.bin` (gốc `45.5343, -124.7370`) thành lưới đều `0,1°` (~11 km, khớp độ phân giải ERA5-Land của Open-Meteo), gồm `36 × 79 = 2.844` ô (trong đó có `2.292` ô thực sự chứa cạnh đường ô tô).
   - Lưu cố định `base_snapshot` (trời khô) bên cạnh `MetricStore` hiện hành để API `/route/coords?metric=base|current` và giao diện bản đồ có thể đối chiếu cùng lúc đường khô và đường tránh mưa.
2. **Nguồn dữ liệu thời tiết ([provider.py](file:///d:/Project/Google%20Maps/app/weather/provider.py)):**
   - Cài đặt `OpenMeteoProvider` (gom lô tọa độ, timeout + thử lại khi gặp mã `429`) và `FixtureProvider` cho kiểm thử ngoại tuyến.
3. **Lọc thành phần liên thông mạnh lớn nhất (`Iterative Tarjan's SCC`) & Vùng phủ thực tế ([cch_endpoints.cpp](file:///d:/Project/Google%20Maps/src/routing/cch_endpoints.cpp), [coverage.py](file:///d:/Project/Google%20Maps/app/coverage.py)):**
   - Chạy thuật toán Tarjan dạng vòng lặp trên heap cho `13.041.430` đỉnh (tránh tràn stack đệ quy), xuất mặt nạ `data/scc_mask.bin`. Mọi truy vấn snap chỉ nhận cạnh thuộc Largest SCC, loại bỏ hẳn các đoạn đường cụt một chiều, đường nội bộ tách rời hoặc đường đi bộ → nâng tỷ lệ tìm đường thành công trong vùng phục vụ lên **`2.000 / 2.000` (100%)**.
   - Dùng BFS flood-fill lấp các khoảng trống rừng núi không có đường ở giữa bang (Olympic, Mount Rainier, North Cascades) để xuất đa giác vùng phủ sạch qua `GET /coverage`.

---

## 2. Lưu ý lịch sử khi chuyển tiếp sang Phase 7

- Ở thời điểm kết thúc Phase 5, hệ thống tạm dùng bảng hệ số mưa 5 bậc viết tay (`config/weather_rules.yaml` và `app/weather/rules.py` cũ) kèm giả định đồng nhất cho mọi loại đường trong cùng một ô.
- Sang **Phase 7**, tệp `app/weather/rules.py` đã được gỡ bỏ hoàn toàn khỏi luồng chạy thật để thay bằng dịch vụ dự báo LightGBM theo từng cặp `(ô, loại đường)` (`Phase7WeatherService` trong [service.py](file:///d:/Project/Google%20Maps/app/weather/service.py)). Tệp [weather_rules.yaml](file:///d:/Project/Google%20Maps/config/weather_rules.yaml) hiện chỉ còn giữ vai trò mốc đối chiếu cơ sở B1 trong báo cáo và hệ số nhân mưa của bảng dự phòng B3 khi mô hình ML gặp sự cố.
