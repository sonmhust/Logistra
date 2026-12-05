# Phase 5 — Báo cáo Nghiệm thu Weather-Aware Metric & Thu thập Dữ liệu Phase 7

> **Ngày hoàn thành:** 2026-11-29
> **Nhánh Git:** `p5-weather-metric`
> **Mục tiêu:** Kết nối dữ liệu mưa vào CCH metric động theo lưới ô không gian, xây dựng bảng hệ số rule-based kèm hysteresis, giao diện Leaflet so sánh tuyến khô vs mưa, và chuẩn bị hạ tầng thu thập dữ liệu thực tế tại Washington cho Phase 7.

---

## 1. Các hạng mục đã hoàn thành

1. **Tổ chức Dữ liệu Seattle/Washington (sẵn sàng cho Phase 7):**
   - Đã di chuyển 3 bộ CSV tải về vào `data/raw/seattle/` (nằm trong `.gitignore`):
     - `Road_Weather_Information_Stations_20261129.csv` (`307 KB`)
     - `Traffic_Counts_by_Study_20261129.csv` (`23.6 MB`)
     - `Traffic_Count_Studies_by_Hour_Bins_20261129.csv` (`133.5 MB`)
   - Lưu `WSDOT_ACCESS_CODE` an toàn vào `.env` và tạo script thu thập dữ liệu tốc độ thực tế + thời tiết đa biến tại [collect_phase7_data.py](file:///d:/Project/Google%20Maps/tools/collect_phase7_data.py).

2. **Lưới ô Không gian & Dual-Snapshot (`Bước 5.1`):**
   - [weather_grid.h](file:///d:/Project/Google%20Maps/include/routing/weather_grid.h) & [weather_grid.cpp](file:///d:/Project/Google%20Maps/src/routing/weather_grid.cpp): chia bản đồ Washington thành lưới `0.1°`. Server dựng lưới từ khung tọa độ thật của bản đồ trong `cch_topo.bin` (gốc `45.5343, -124.7370`) → `36 × 79 = 2.844` ô. *(Bản trước ghi `35 × 79 = 2.765` ô: đó là khung cố định của bài test C++, không phải lưới server — sửa ngày 2026-12-04, Phase 7.)* Lưới cũng phân loại `WeatherRoadClass`.
   - Bổ sung `base_snapshot` và cờ `use_base_metric` trong [cch_endpoints.h](file:///d:/Project/Google%20Maps/include/routing/cch_endpoints.h), [cch_batch.h](file:///d:/Project/Google%20Maps/include/routing/cch_batch.h), [python_bindings.cpp](file:///d:/Project/Google%20Maps/src/python/python_bindings.cpp).

3. **Weather Providers & Rule-Based Hysteresis (`Bước 5.2 & 5.3`):**
   - [provider.py](file:///d:/Project/Google%20Maps/app/weather/provider.py): `OpenMeteoProvider` (timeout 5s + retry backoff) và `FixtureProvider` ([seattle_heavy_rain.json](file:///d:/Project/Google%20Maps/app/weather/fixtures/seattle_heavy_rain.json)).
   - [weather_rules.yaml](file:///d:/Project/Google%20Maps/config/weather_rules.yaml) & [rules.py](file:///d:/Project/Google%20Maps/app/weather/rules.py): 5 mức mưa (`none`, `light`, `moderate`, `heavy`, `extreme`), `hysteresis_cycles = 2`, `stale_timeout_minutes = 60`, đóng hầm chui (`flood_prone`) khi mưa cực lớn.
   - *Ghi chú trung thực (Gate G-W4):* Các hệ số tốc độ trong `config/weather_rules.yaml` là giả định khởi điểm (`[Assumption]`), chưa hiệu chỉnh bằng dữ liệu giao thông thực nghiệm.

4. **API & Giao diện Leaflet Demo (`Bước 5.4`):**
   - [main.py](file:///d:/Project/Google%20Maps/app/main.py): thêm `GET /weather/cells`, `POST /admin/weather/refresh`, hỗ trợ `?metric=base|current`.
   - [index.html](file:///d:/Project/Google%20Maps/app/static/index.html): chuyển tâm bản đồ sang Seattle/Washington (`47.6062, -122.3321`), thêm nút **Rain Grid** và **Compare Dry vs Rain**.

---

## 2. Kết quả Kiểm thử (`tests/cpp/test_phase5_weather.cpp`)

- **Lệnh chạy:** `.\build\test_phase5_weather.exe` — **PASS 100% (0 warnings, 0 errors):**
  - `WeatherGrid bounds, cell assignment & road classification`: **PASS** (`2.765` ô Washington).
  - `Dry (base) vs Heavy Rain (current) rerouting`: **PASS** (Dry qua hầm chui `10s`, Rain cực lớn tự động né sang đường vòng `18s`, `base_snapshot` giữ nguyên `10s`).
- **Regression Phase 4 (`.\build\test_phase4_batch.exe`):** **PASS 100%** (`1-thread=25.11ms`, `4-thread=7.37ms`).
