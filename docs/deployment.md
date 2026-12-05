# Ghi chú Triển khai & Vận hành (`docs/deployment.md`)

Tài liệu gom gọn các ghi chú hạ tầng trước đây nằm rải rác ở thư mục gốc (`DeployRoadmap.md`, `CICD.txt`, `laterneed.md`).

---

## 1. Kiến trúc chạy thực tế (Docker Compose)

Hệ thống chạy gồm 3 container trong [docker-compose.yml](file:///d:/Project/Google%20Maps/docker-compose.yml):

1. **`routing_nginx` (`nginx:alpine`, cổng `80`):**
   - Phục vụ trực tiếp static files từ `app/static/` (`gzip on`, cache asset tĩnh 7 ngày).
   - Reverse proxy `/route`, `/search`, `/weather`, `/metric`, `/coverage`, `/health` và `/vrp/*` vào `routing_api:8000` qua `keepalive 32` (`proxy_read_timeout 660s` cho các tác vụ tối ưu sâu).
   - Không mở các endpoint `/admin/*` ra cổng public.
2. **`routing_api` (Python 3.10 + C++17 `routing_engine*.so`):**
   - Build đa tầng trong [Dockerfile](file:///d:/Project/Google%20Maps/Dockerfile): tầng `builder` biên dịch C++17 qua CMake (`-O3` + LTO), tầng `runner` chỉ giữ `.so`, `libsqlite3-0` và `libgomp1` (cho LightGBM).
   - Chạy **1 worker Uvicorn duy nhất** (`--workers 1 --loop uvloop --http httptools`) kết hợp nhả GIL trong C++ để toàn bộ luồng chia sẻ chung một bản đồ CCH trên RAM (~6,47 GiB đỉnh trên bản đồ bang Washington).
3. **`routing_redis` (`redis:7-alpine`):**
   - Lưu cache geocoding (TTL 24h), cache hình học lộ trình `vrp_geo:*` (TTL 2h) và bộ đếm đơn điệu `vrp:global_route_epoch`.

---

## 2. Lưu trữ dữ liệu bản đồ tiền xử lý (`DATA_URL`)

Thư mục `data/` chứa các file nhị phân lớn (`cch_topo.bin` 1,75 GB, `snap_tree.bin` 1,38 GB, `cch_metric.bin` 852 MB, `cch_arc_class.bin` 101,6 MB, `cch_arc_restrictions.bin`, `database.sqlite` 61,9 MB) nên không đẩy lên Git.

Khi triển khai lên máy chủ mới:
1. Nén các file bắt buộc trong `data/` thành `.7z` hoặc `.zip` và tải lên kho lưu trữ đối tượng (ví dụ Cloudflare R2 để tránh phí băng thông tải xuống).
2. Đặt biến `DATA_URL=https://<public-bucket-url>/wa_routing_data.7z` trong file `.env`.
3. Khi container khởi động, [init-data.sh](file:///d:/Project/Google%20Maps/init-data.sh) tự kiểm tra sự tồn tại của `cch_topo.bin`, `cch_metric.bin`, `snap_tree.bin`, `database.sqlite`; nếu thiếu mới tải và giải nén một lần duy nhất vào `/app/data`.

---

## 3. Lưu ý khi Cross-Compile CI/CD

- Không bật `-march=native` trong `CMakeLists.txt` hoặc `Dockerfile` khi build image trên GitHub Actions runner `x86_64` để chạy trên máy ảo khác kiến trúc (ví dụ ARM64 Graviton), tránh lỗi `Illegal instruction` lúc nạp `.so`.
- Với bản đồ toàn bang Washington (13,04 triệu đỉnh), môi trường chạy cần tối thiểu **8 GB RAM**; cấu hình máy ảo 1–2 GB RAM trước đây chỉ đủ cho bản đồ quy mô một thành phố nhỏ (Hà Nội ~1,85 triệu đỉnh).
