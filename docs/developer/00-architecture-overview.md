# Kiến trúc tổng thể hệ thống FleetDispatch (Developer Overview)

## Định vị tài liệu

1. **Mô tả & Đối tượng đọc:** Bản thiết kế khái quát ở tầng cao nhất dành cho kỹ sư phần mềm, người mới tiếp nhận kho mã nguồn hoặc chính tác giả đọc lại sau nhiều tháng để nắm trọn luồng dữ liệu, ranh giới giữa C++17 và Python, cách kiểm soát bộ nhớ dưới trần 7 GB và sơ đồ điều hướng mã nguồn.
2. **Vị trí trong sản phẩm & Liên kết:** Nằm ở đỉnh nhánh kỹ thuật (`docs/developer/`). Từ bản tổng quan này, người đọc đi sâu xuống 4 tài liệu module: [01. Routing & Matrix Engine](./01-routing-and-matrix-engine.md), [02. VRP Solver & 5-Tier Geocoding](./02-vrp-solver-and-geocoding.md), [03. Weather ML & Corridor Gate](./03-weather-ml-and-corridor-gate.md) và [04. Serving, C++ Bridge & Frontend](./04-serving-bridge-and-frontend.md). Nếu cần bản giải thích phi kỹ thuật để trình bày với khách hàng hoặc bộ phận nghiệp vụ, xem [Tổng quan sản phẩm (Non-Tech)](../non-tech/00-tong-quan-san-pham.md).
3. **Độ xác thực & Giá trị sử dụng:** Mọi con số về kích thước bộ nhớ, độ trễ và độ chính xác đều đối chiếu từ 12 bộ kiểm thử C++ (`tests/cpp/`), bộ kiểm thử Python (`tests/`) và biên bản đo thực nghiệm trên đồ thị bang Washington (`13.041.430` đỉnh, `53.283.262` cung CCH) tại [bench/](../../bench/README.md). Tài liệu giúp kỹ sư định vị nhanh đoạn code cần sửa mà không phá vỡ các bất biến về an toàn luồng (RCU), nhả GIL và trần RAM container.

## Bài toán kỹ thuật cốt lõi

FleetDispatch giải bài toán **Điều phối lấy-giao hàng động có khung giờ và vùng cam kết (`DP-PDPTW-C`)** trên mạng đường thực tế cấp bang (`13,04M` đỉnh, `26,97M` cạnh có hướng gốc mở rộng thành `53,28M` cung CCH), thỏa mãn đồng thời bốn ràng buộc hệ thống:
- **Định tuyến phụ thuộc từng loại xe và thời gian thực:** Mỗi nhóm xe tải có ràng buộc chiều cao gầm cầu, tải trọng, hàng nguy hiểm (`hazmat`), đường nội bộ kho (`hgv=destination`) và biểu phí cầu đường WSDOT theo chiều/khung giờ riêng, đồng thời tốc độ mặt đường biến động liên tục theo thời tiết và giờ cao điểm.
- **Độ trễ tương tác trực tuyến trên ngân sách RAM đơn máy chủ (`< 6,6 GiB`):** Phải giữ đồng thời đồ thị cơ sở, đồ thị thời tiết hiện hành và tối đa 3 bản đồ luật xe tải thường trực trên một container duy nhất mà không bị `OOM-Kill` và không làm nghẽn truy vấn tìm đường trong lúc đang cập nhật lại 53,28 triệu cung.
- **Đánh giá phép chèn tổ hợp `O(1)` cho hàm chi phí phi tuyến theo tải:** Bộ giải ALNS thử hàng trăm nghìn phép chèn/xóa trong 15 giây, đòi hỏi kiểm tra khung giờ, tải 4 chiều, khử trùng phí bến bãi và tính tiêu hao nhiên liệu phụ thuộc khối lượng hàng trên xe trong thời gian hằng số `O(1)`.
- **Ổn định vận hành trong ca:** Không được xáo trộn các điểm dừng tài xế sắp tới trong vòng 30 phút (`frozen_prefix_len`) và hàng đã nằm trên thùng xe.

## Sơ đồ kiến trúc và phân tách ranh giới C++17 / Python

Toàn bộ hệ thống chạy trong một tiến trình Uvicorn duy nhất (`--workers 1` để không nhân bản đồ thị trên RAM). Tầng Python (FastAPI) đảm nhận điều phối I/O bất đồng bộ, đọc Excel, geocoding SQLite, suy luận mô hình thời tiết LightGBM và quản lý phiên; mọi vòng lặp chạm vào đồ thị hàng chục triệu cung hoặc tìm kiếm tổ hợp đều đẩy qua `pybind11` (đã nhả GIL) xuống lõi C++17 đa luồng:

```mermaid
flowchart TD
    UI["Trình duyệt Điều vận (Leaflet + Polyline5 + SSE/WS)"] <-->|"HTTP gzip / SSE"| NGX["Nginx Reverse Proxy (:80)"]
    NGX <-->|"keepalive"| API["FastAPI Orchestrator (1 Uvicorn Worker, Python 3.10)"]

    subgraph PY["Tầng Python (I/O, Dữ liệu & Mô hình ML)"]
        XLSX["XLSX Validator & Fleet Catalog (SQLite WAL)"]
        GEO["5-Tier WA Geocoder (USPS + WAL + 445k POIs FTS5)"]
        WML["Phase7WeatherService (Open-Meteo 2 lớp -> knn_ridge -> LightGBM alpha -> Corridor Gate)"]
        REDIS["Redis (Polyline Cache + Monotonic route_epoch)"]
    end

    subgraph CPP["Lõi C++17 routing_engine.so (pybind11 GIL-free + ThreadPool)"]
        MMAP["MappedFile Zero-Copy: cch_topo.bin v2 (Hot 601M / Cold 1.27G), snap_tree.bin (1.38G), 3 sidecars"]
        RCU["Atomic MetricStore (RCU Base + Weather CCHMetric) & Aging-LFU 3 Compact Truck Profiles (406.5M/xe)"]
        MAT["Bucket-CCH 4-Channel Matrix (time, dist, toll, energy) + Incremental (N+m) + FlatAuxArcCache"]
        VRP["DP-PDPTW-C Hybrid Solver: SegDesc O(1) + k-Regret + Multi-start ALNS/LAHC + Frozen 30m Prefix"]
    end

    API --> XLSX
    API --> GEO
    API --> WML
    API <--> REDIS
    GEO -->|"snap_nearest_cch_cached"| MMAP
    WML -->|"apply_weather_grid_overrides (12 P-core threads)"| RCU
    API -->|"SelfClockingBatcher / route_batch_cch"| RCU
    API -->|"compute/expand_cch_matrix_for_profile"| MAT
    API -->|"solve_pdptw_hybrid_multi / insert_orders_fast_multi"| VRP
    MMAP --> RCU
    RCU --> MAT
    MAT --> VRP
```

## Bản đồ 4 Module kỹ thuật và thư mục mã nguồn

| Module | Trách nhiệm kỹ thuật cốt lõi | Mã nguồn chính | Tài liệu chi tiết |
|:---|:---|:---|:---|
| **Module 1: Lõi Định tuyến, `mmap` & Ma trận Đa Hồ sơ Xe** | Ánh xạ không sao chép `3,44 GB` tệp nhị phân tĩnh (`MappedFile` + `VecOrSpan<T>`), cây `SnapTree` + `Largest SCC`, CCH có hướng (`deciseconds`), cập nhật trọng số không khóa (`MetricStore` RCU + `Spin-Yield`), luật xe tải OSM & cầu đường WSDOT, ma trận `Bucket-CCH` 4 kênh trên bản đồ rút gọn `406,5 MiB` + dò chứng nhân lười `FlatAuxArcCache`. | `include/mmap_util.h`, `include/snap_tree.h`, `include/routing/*`, `src/mmap_util.cpp`, `src/snap_tree.cpp`, `src/routing/*`, `app/routing/tolls.py` | [01-routing-and-matrix-engine.md](./01-routing-and-matrix-engine.md) |
| **Module 2: Bộ giải DP-PDPTW-C & Geocoding 5 Tầng** | Kiểm định XLSX 5 sheet, chuẩn hóa địa chỉ USPS + phân giải 5 tầng trên SQLite FTS5/WAL, ghép đoạn tuyến `SegDesc O(1)` có nhiên liệu theo tải + khử trùng `dock_fee`, dựng nghiệm `k-Regret`, đa luồng `ALNS + LAHC` + local search `M1..M4`, khóa tiền tố 30 phút, chèn nhanh `~2 ms` và `Scoped Re-opt`. | `include/vrp/*`, `src/vrp/*`, `src/geocoding_db.cpp`, `app/vrp/planner.py`, `app/vrp/geocoder.py`, `app/vrp/xlsx_importer.py`, `app/vrp/fleet_store.py` | [02-vrp-solver-and-geocoding.md](./02-vrp-solver-and-geocoding.md) |
| **Module 3: Mô hình Thời tiết LightGBM & Cổng Hành lang** | Pipeline dữ liệu `716k` dòng cảm biến WSDOT + Open-Meteo, mô hình `LightGBM alpha` 29 cây đơn điệu vật lý, nội suy không gian 2 lớp `knn_ridge` vừa ngân sách API miễn phí, cổng lọc hành lang xe chạy `Active-Corridor + Lazy Dirty Sync` và thang dự phòng `B3/B2`. | `app/weather/alpha_model.py`, `app/weather/interpolation.py`, `app/weather/service.py`, `app/weather/provider.py`, `tools/phase7/*`, `models/phase7/*` | [03-weather-ml-and-corridor-gate.md](./03-weather-ml-and-corridor-gate.md) |
| **Module 4: Hạ tầng Serving, Cầu nối C++ & Giao diện** | Uvicorn 1-worker (`uvloop`), `pybind11` nhả GIL, `SelfClockingBatcher` + Singleflight, nén `Polyline5` tại C++ + `/geometry-batch`, bộ đếm phiên bản `Redis route_epoch`, đẩy tín hiệu nhẹ `~180 B` qua SSE/WebSocket và giao diện bản đồ Leaflet tách vòng lặp vẽ. | `src/python/python_bindings.cpp`, `app/main.py`, `app/batcher.py`, `app/vrp/event_hub.py`, `app/static/*`, `Dockerfile`, `docker-compose.yml`, `nginx.conf` | [04-serving-bridge-and-frontend.md](./04-serving-bridge-and-frontend.md) |

## Năm đánh đổi kiến trúc cấp hệ thống (System-Level Trade-offs)

Mỗi quyết định nền tảng của FleetDispatch đều đánh đổi một chỉ số thứ yếu để giữ vững ba mục tiêu sống còn: chạy trọn trên một máy chủ `8 GB RAM`, độ trễ truy vấn mili-giây và `0 USD` phí API ngoài.

| Quyết định chọn (A) thay vì (B) | Lợi ích kỹ thuật thu được | Cái giá phải trả (Trade-off Cost) | Ngưỡng quy mô buộc phải đổi thiết kế |
|:---|:---|:---|:---|
| **1. Chọn `Directed CCH` thay vì `MLD / CRP` phân hoạch ô** | Tốc độ truy vấn điểm-điểm xuyên bang cực nhanh (`~0,2 - 0,5 ms` lõi C++, `~14,5 ms` HTTP E2E) và quét vết ma trận `Bucket-CCH` trên cây khử rất gọn cho 1 - 3 hồ sơ đội xe cố định của công ty. | Đồ thị sinh nhiều cung tắt nối chéo vùng hơn MLD nên kém cục bộ không gian hơn và mỗi hồ sơ xe có hàm chi phí riêng phải lan truyền lại toàn bộ `53,28M` cung (`~4,5 - 5,5 s`) thay vì chỉ tính lại cục bộ vài ô. | Khi mở ứng dụng cho hàng nghìn người dùng lẻ tự nhập chiều cao/trọng lượng xe tùy ý ở từng request (per-request arbitrary vehicle profile), lúc đó MLD/CRP vượt trội hơn. |
| **2. Chọn `Uvicorn 1-Worker` + C++ nhả GIL thay vì Multi-worker / Microservices** | Chỉ giữ duy nhất 1 bản đồ thị trên RAM (tiết kiệm `3x - 4x` bộ nhớ so với fork nhiều worker Python) và truyền con trỏ dữ liệu trực tiếp sang C++ không tốn chi phí tuần tự hóa RPC nội bộ. | Toàn bộ API và bộ giải nằm chung một tiến trình vật lý: không tự cô lập lỗi cấp tiến trình (crash C++ làm restart cả worker) và không mở rộng ngang tự động bằng cách tăng số worker trên cùng máy. | Khi lưu lượng vượt ngưỡng 1 máy chủ hoặc cần nâng cấp không gián đoạn (zero-downtime rolling deploy), phải đặt tối thiểu 2 instance độc lập sau Load Balancer hoặc chia máy chủ theo vùng địa lý (region sharding). |
| **3. Chọn `mmap` giữ Page Cache (`ROUTING_EVICT_COLD_PAGES=0`) thay vì `fread` vào Heap hoặc xả cưỡng bức `MADV_DONTNEED`** | Khởi động mở `3,32 GB` tệp tĩnh trong `0,44 s` (nhanh gấp `11x`), giảm `3,29 GiB` Private Heap, giữ nguyên tốc độ dò chứng nhân `findCompactWitness` trên RAM mà vẫn cho phép nhân Linux tự thu hồi trang sạch `RssFile` khi thiếu bộ nhớ. | Các trang `cch_topo.bin` v2 đã chạm tới vẫn nằm lại trong Page Cache (`~1,8 - 2,0 GiB` `RssFile`) khi máy đang dư RAM, và lần quét đĩa đầu tiên sau khi bật máy trên Windows Docker Desktop chịu giới hạn băng thông cầu `9p` WSL2. | Khi chạy trên VPS Linux `ext4` gốc có RAM rất hẹp (`< 5,5 GB`), cần bật `ROUTING_EVICT_COLD_PAGES=1` để ép xả Vùng Lạnh `1,27 GiB` ngay sau mỗi đợt customize. |
| **4. Chọn bản đồ xe rút gọn `406,5 MiB` (bỏ `mid_u/mid_d`) + ghim 3 khe `Aging-LFU` thay vì giữ bản đồ đầy đủ `813 MiB`** | Cắt đúng `50%` RAM cho mỗi loại xe tải (`1,19 GiB` thay vì `2,38 GiB` cho 3 xe), triệt tiêu lỗi tràn RAM Docker mà không phải ghi tệp nháp xuống đĩa ảo `/tmp` (`~75 s`). | Mất mảng đỉnh trung gian có sẵn nên khi tách 4 kênh chi phí phụ hoặc giải nén đường đi phải gọi `findCompactWitness` dò ngược tam giác dưới (tốn `~2,5 - 3,1 s/xe` ở lần mở ma trận đầu tiên trước khi ấm `FlatAuxArcCache` `10 MiB`, và dòng xe thứ 4 chưa ghim phải tính trên khe nháp tạm). | Khi chuyển sang máy chủ có `>= 16 - 32 GB RAM`, có thể nâng `max_ram_profiles` lên 6 - 8 khe hoặc giữ thẳng `mid_u/mid_d` để bỏ luôn bước dò chứng nhân lần đầu. |
| **5. Tự cài `DP-PDPTW-C Solver` + `5-Tier SQLite Geocoder` thay vì dùng thư viện VRP hộp đen và Google Maps API** | Kiểm soát trọn vẹn khóa tiền tố 30 phút, chèn đơn `~2 ms` dùng chung hàm chi phí nhiên liệu theo tải `O(1)`, học cổng kho từ xác nhận tài xế và không phụ thuộc cước API bên ngoài. | Tự gánh chi phí bảo trì mã nguồn C++ phức tạp, chưa có sẵn bộ luật phức tạp phụ trợ (như cấm rẽ chi tiết từng làn giao lộ hoặc quy định giờ nghỉ ELD liên bang) vốn có trong các nền tảng thương mại lâu năm. | Khi mở rộng sang nhiều bang/quốc gia có quy tắc địa chỉ phi chuẩn ngoài USPS và luật lao động lái xe đường dài liên bang phức tạp. |

## Năm bất biến kỹ thuật bắt buộc giữ khi sửa code

1. **Tuyệt đối không tăng `--workers` của Uvicorn lên lớn hơn 1:** Mọi song song hóa CPU phải thực hiện bên trong C++ ThreadPool sau khi đã giữ `py::gil_scoped_release`. Chạy nhiều tiến trình Python sẽ nhân bản toàn bộ `~3,6 GiB` dữ liệu trọng số động (`RssAnon`) và làm nổ RAM tức thì.
2. **Đường đọc của `VecOrSpan<T>` luôn là chỉ-đọc (`const`):** Không được thêm lại `T& operator[]` tự động Copy-on-Write ngầm vào [mmap_util.h](file:///d:/Project/Google%20Maps/include/mmap_util.h), vì truyền `CCHEngineContext&` non-const vào hàm customize nền sẽ kích hoạt chép mảng sang Heap và unmap tệp ngay dưới chân các luồng truy vấn đang chạy song song.
3. **Không gọi `MADV_DONTNEED` cưỡng bức mặc định trên ổ mount WSL2 `9p`:** Giữ `ROUTING_EVICT_COLD_PAGES=0` mặc định khi chạy Docker Desktop Windows để nhân Linux giữ trang chứng nhân `cch_topo.bin` v2 trong Page Cache sạch (`RssFile`); chỉ bật `=1` trên máy ảo Linux `ext4` gốc thiếu RAM trầm trọng.
4. **Mọi vùng nhớ nháp truy vấn C++ trên mỗi luồng phải dùng bảng băm phẳng theo thế hệ (`<= 512 KB/luồng`):** Cấm cấp phát mảng phẳng theo tổng số đỉnh `std::vector<T>(13'041'430)` bên trong hàm truy vấn hoặc giải nén ma trận đa luồng.
5. **Trọng số thời gian cạnh luôn là số nguyên `uint32_t` đơn vị `0,1 giây` (`deciseconds`) cộng bão hòa `sat_add`:** Giữ khớp tuyệt đối từng đơn vị `0,1 giây` giữa CCH và Dijkstra Teacher trên bộ kiểm thử vi sai (`327.850` truy vấn), không đổi về số thực `float`.
