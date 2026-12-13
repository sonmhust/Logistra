# Ghi chú triển khai và vận hành hạ tầng (`docs/deployment.md`)

## Định vị tài liệu

1. **Mô tả & Đối tượng đọc:** Hướng dẫn đóng gói Docker Compose, nạp gói dữ liệu nhị phân bản đồ bang Washington và các lưu ý phần cứng khi đưa hệ thống lên máy chủ. Dành cho kỹ sư DevOps, quản trị viên hệ thống và lập trình viên triển khai thực tế.
2. **Vị trí trong sản phẩm & Liên kết:** Đi kèm trực tiếp với [Module 4 Kỹ thuật: Hạ tầng Serving & Giao diện](./developer/04-serving-bridge-and-frontend.md) thuộc cổng tài liệu [docs/README.md](./README.md). Để xem giải thích chi phí máy chủ ở góc độ quản lý doanh nghiệp, mở [Module 4 Phi kỹ thuật](./non-tech/04-van-hanh-va-giao-dien.md).
3. **Độ xác thực & Giá trị sử dụng:** Phản ánh đúng cấu hình đang chạy thật trên `docker-compose.yml`, `Dockerfile`, `nginx.conf` và `init-data.sh` (đã đo kiểm mức tiêu thụ RAM `3,92 - 4,06 GiB / 6,64 GiB` dưới cơ chế `mmap` v2). Giúp dựng hệ thống lên máy chủ mới không dính lỗi thiếu tệp dữ liệu, tràn RAM đa tiến trình hoặc sai tập lệnh CPU.

## 1. Kiến trúc chạy thực tế (Docker Compose)

Hệ thống chạy gồm 3 container khai báo trong [docker-compose.yml](file:///d:/Project/Google%20Maps/docker-compose.yml):

1. **`routing_nginx` (`nginx:alpine`, cổng `80`):**
   - Phục vụ trực tiếp tệp giao diện tĩnh từ `app/static/` (`gzip on`, cache tài nguyên tĩnh 7 ngày).
   - Chuyển tiếp `/route`, `/search`, `/weather`, `/metric`, `/coverage`, `/health` và `/vrp/*` vào `routing_api:8000` qua kết nối `keepalive 32` (`proxy_read_timeout 660s` cho các lượt tối ưu sâu).
   - Chặn không mở các đường dẫn quản trị nội bộ `/admin/*` ra cổng ngoài.
2. **`routing_api` (Python 3.10 + C++17 `routing_engine*.so`):**
   - Biên dịch đa tầng trong [Dockerfile](file:///d:/Project/Google%20Maps/Dockerfile): tầng `builder` biên dịch C++17 qua CMake (`-O3 -flto`), tầng `runner` chỉ giữ tệp `.so`, `libsqlite3-0` và `libgomp1` (phục vụ LightGBM).
   - Chạy **1 tiến trình Uvicorn duy nhất** (`--workers 1 --loop uvloop --http httptools`) kết hợp nhả GIL trong C++ và ánh xạ tệp tĩnh không sao chép (`ROUTING_USE_MMAP=1`, `ROUTING_EVICT_COLD_PAGES=0`). Mức RAM thực tế khi giữ nóng 3 hồ sơ xe tải và giải 200 đơn hàng là `~3,9 - 4,1 GiB` dưới trần bảo vệ `mem_limit: 6800m`.
3. **`routing_redis` (`redis:7-alpine`, trần `512 MB` LRU):**
   - Lưu cache hình học lộ trình `vrp_geo:*` (TTL 2 giờ), cache geocoding (TTL 24 giờ) và bộ đếm phiên bản đơn điệu `vrp:global_route_epoch`.

## 2. Lưu trữ dữ liệu bản đồ tiền xử lý (`DATA_URL`)

Thư mục `data/` chứa các tệp nhị phân lớn (`cch_topo.bin` v2 `1,88 GB`, `snap_tree.bin` `1,38 GB`, `cch_metric.bin` `852 MB`, `cch_arc_class.bin` `101,6 MB`, `cch_arc_restrictions.bin` `67,7 MB`, `scc_mask.bin` `12,4 MB`, `database.sqlite` `61,9 MB`) nên không đưa lên Git.

Khi triển khai lên máy chủ mới:
1. Nén các tệp bắt buộc trong `data/` thành gói `.7z` hoặc `.zip` và đặt trên kho lưu trữ đối tượng (ví dụ Cloudflare R2 để miễn phí băng thông tải xuống).
2. Khai báo biến `DATA_URL=https://<public-bucket-url>/wa_routing_data_v2.7z` trong tệp `.env`.
3. Khi container khởi động lần đầu, [init-data.sh](file:///d:/Project/Google%20Maps/init-data.sh) tự kiểm tra sự tồn tại của `cch_topo.bin`, `cch_metric.bin`, `snap_tree.bin`, `database.sqlite`; nếu thiếu mới tải về và giải nén một lần duy nhất vào `/app/data`. Nếu nâng cấp từ gói dữ liệu cũ có `cch_topo.bin` bản v1, chạy công cụ `tools/repack_cch_topo_v2` một lần để đóng gói sang bản v2 căn lề `4 KB` trong khoảng 6 giây.

## 3. Lưu ý môi trường đĩa và Cross-Compile CI/CD

- **Đặt thư mục dữ liệu trên ổ Linux `ext4` gốc khi chạy Production:** Trên máy phát triển Windows Docker Desktop, mount trực tiếp `./data:/app/data` đi qua giao thức mạng ảo `9p` của WSL2 nên lần đọc đĩa đầu tiên lúc bật container chậm hơn ổ Linux thật. Đã đặt mặc định `ROUTING_EVICT_COLD_PAGES=0` để giữ trang nhớ ấm trên Linux Page Cache; nếu chạy trên VPS Linux thật thiếu RAM (`< 5,5 GB`), có thể bật `ROUTING_EVICT_COLD_PAGES=1` để nhân Linux thu hồi Vùng Lạnh ngay sau mỗi lần customize.
- **Không bật `-march=native` trong CI/CD dùng chung image:** Tránh lỗi `Illegal instruction` khi image build trên runner `x86_64` đời mới nhưng đem chạy trên máy ảo đám mây khác thế hệ vi xử lý.
- **Cấu hình máy chủ khuyến nghị cho bản đồ toàn bang Washington (`13,04M` đỉnh):** Tối thiểu `4 vCPU` (khuyến nghị `8 - 12 luồng`) và `8 GB RAM` vật lý.
