# Module 5: Kiến trúc Microservice mở rộng, R2 và vận hành đa khách hàng (SaaS)

## 1. Sơ đồ kiến trúc tổng thể

```mermaid
flowchart TD
    R2["Cloudflare R2 (cch_topo.bin, cch_metric.bin kho, cch_arc_restrictions.bin, snap_tree.bin, database.sqlite, alpha_lgbm_v1.txt)"]
    NVMe[("O dia NVMe cuc bo cua Node (/data)")]
    SHM["Thu muc RAM ao /dev/shm (emptyDir: Memory) chua Bang thoi gian hien tai 813 MiB"]

    WML["weather-ml-service (1 Pod/vung + 1 Standby khoa Redis)"]
    REDIS[("Managed Cloud Redis (Pub/Sub ~50 KB thoi tiet, Key Pool LLM, cache)")]
    MAP["map-matrix-service (1..3 Pod/vung: ap luat loai xe + tinh ma tran N*N)"]
    VRP["vrp-solver-service (1..N Pod nhe ~150 MiB, chay ALNS 15s)"]
    AGENT["agent-service (1..N Pod dung chung + LLM Key Pool)"]
    PGB["PgBouncer (transaction pooling)"]
    PG_P[("Cloud PostgreSQL Primary (Ghi don, RLS tenant_id)")]
    PG_R[("Cloud PostgreSQL Read Replica (Bao cao Ke toan & Agent)")]

    R2 -->|"InitContainer tai 1 lan khi dung Node"| NVMe
    NVMe -->|"mmap chi doc (topo, snap_tree, restrictions)"| MAP
    NVMe -->|"Doc cch_metric.bin kho"| SHM
    NVMe -->|"Nap LightGBM"| WML
    NVMe -->|"Doc database.sqlite POI"| VRP

    WML -->|"Day 5.878 he so (~50 KB)"| REDIS
    REDIS -->|"Tien trinh cap nhat ghi time_metric_v2.bin"| SHM
    SHM -->|"mmap chi doc chung 813 MiB"| MAP
    VRP -->|"Gui toa do + thong so loai xe"| MAP
    MAP -->|"Tra ma tran N*N (~1 MB)"| VRP

    VRP --> PGB
    AGENT --> PGB
    PGB -->|"Ghi don & phien"| PG_P
    PGB -->|"Doc thong ke nang"| PG_R
```

## 2. Luồng xử lý từng Loại xe trong `map-matrix-service`

* **Thời tiết trước (dùng chung mọi xe):** Lấy `cch_metric.bin` khô ráo nhân với gói hệ số thời tiết `~50 KB` từ `weather-ml-service` để ra **Bảng thời gian hiện tại (`813 MiB`)**.
* **Bước 1 (Áp luật Loại xe A):** Ghép **Bảng thời gian hiện tại** + **biển cấm & trạm thu phí (`cch_arc_restrictions.bin`)** + **thông số Loại xe A** ([tolls.py](file:///d:/Project/Google%20Maps/app/routing/tolls.py#L173-L251)) qua [populateProfileOriginalArcs](file:///d:/Project/Google%20Maps/src/routing/cch_endpoints.cpp#L1328-L1469) để sinh ra **Bảng trọng số của Loại xe A (`406,5 MiB`)**.
* **Bước 2 (Tính ma trận):** Dùng `cch_topo.bin` + **Bảng trọng số `406,5 MiB`** tính ra **Ma trận $N \times N$ (`~1 MB`)**, gửi sang `vrp-solver-service`.
* **Bước 3 (Chuyển sang Loại xe B):** Xóa ma trận và Bảng trọng số `406,5 MiB` của Loại xe A cho nhẹ RAM (hoặc giữ lại tối đa 3 loại xe chạy nhiều nhất); giữ nguyên `cch_topo.bin`, `cch_arc_restrictions.bin` và Bảng thời gian hiện tại đang có sẵn trên RAM, nạp thông số Loại xe B và lặp lại từ Bước 1.

## 3. Tái sử dụng RAM giữa các Pod trên cùng 1 Node

* **Tệp tĩnh từ ổ NVMe:** `cch_topo.bin` (`1,87 GiB`), `snap_tree.bin` (`1,38 GB`, đã là `mmap` chỉ đọc sẵn qua `SnapTree::isMapped()` trong [python_bindings.cpp](file:///d:/Project/Google%20Maps/src/python/python_bindings.cpp#L70-L74)), `cch_metric.bin` khô và `cch_arc_restrictions.bin` (`67,7 MB`) đều ánh xạ `mmap` chỉ đọc từ ổ đĩa NVMe cục bộ của Node. Khi chạy nhiều Pod `map-matrix-service` trên cùng một máy chủ (Node), nhân Linux tự cho cả cụm đọc chung 1 bản duy nhất trong Page Cache mà không nhân bản RAM.
* **Dùng chung `Bảng thời gian hiện tại (813 MiB)` qua `/dev/shm`:** Trên mỗi máy chủ Linux có sẵn thư mục `/dev/shm` (trên Kubernetes khai báo là `emptyDir: Memory`). Nhìn ngoài giống thư mục file bình thường nhưng dữ liệu nằm hoàn toàn trên thanh RAM, đọc ghi không chạm ổ đĩa. Thay vì để mỗi Pod ôm riêng một bản `813 MiB` (3 Pod tốn `2,4 GiB`) hay đẩy cục `813 MiB` lên Redis gây nghẽn mạng, trên mỗi Node chỉ chạy 1 tiến trình cập nhật nhỏ: nhận gói `~50 KB` hệ số thời tiết, tính ra tệp mới `time_metric_v2.bin` rồi ghi vào `/dev/shm/`. Ghi xong, tiến trình đổi đường dẫn tắt (`current_metric.bin` trỏ từ `v1` sang `v2`) rồi xóa `v1`, nên các Pod đang đọc dở `v1` không bị lỗi còn lượt mới tự chuyển sang `v2`. Tất cả Pod `map-matrix-service` trên cùng Node cùng `mmap` chỉ đọc đúng một tệp này, nên mỗi Pod mở thêm chỉ tốn **`~450..500 MiB`** RAM riêng (chứa bảng `406,5 MiB` của loại xe đang tính và Python).

## 4. Quản lý API Key cho `weather-ml-service` & `agent-service`

* **`weather-ml-service`:** Chạy 1 Pod chính cho mỗi vùng bản đồ; nếu đặt thêm Pod Standby dự phòng thì dùng khóa Redis (`SET weather:leader_lock <pod_id> NX EX 300`) để mỗi chu kỳ chỉ 1 Pod gọi Open-Meteo, không trừ trùng quota.
* **`agent-service`:** Với gói API trả phí, các Pod dùng chung 1 API Key trong K8s Secret. Với gói giới hạn RPM/RPD thấp, dùng Key Pool trên Redis để xoay vòng và gắn cờ cooldown khi dính `429`, đồng thời giữ cố định một dòng model suốt phiên chat để giữ Prefix KV-Cache.

## 5. Cloud PostgreSQL tập trung & 4 lớp chống nghẽn DB

* **Phân tách dữ liệu:** Tài khoản, đội xe, đơn hàng và phiên điều vận lưu tại Managed Cloud PostgreSQL với `FORCE ROW LEVEL SECURITY` theo `tenant_id`. Kho địa chỉ `database.sqlite` (`61,9 MB`) giữ tại ổ NVMe cục bộ của Node để tra FTS5 dưới `1 ms`.
* **Cùng Region / Private VPC:** Đặt cụm Pod và Cloud PostgreSQL ở cùng trung tâm dữ liệu để đi qua mạng nội bộ thay vì Internet công cộng, giữ độ trễ mạng ở mức `0,5..1,5 ms`.
* **`PgBouncer` (`transaction pooling`):** Các Pod mở thoải mái vài trăm kết nối nhẹ tới PgBouncer, còn PgBouncer gom lại và chỉ giữ cố định `20..40` kết nối thật vào PostgreSQL để DB không bị vắt kiệt CPU và RAM khi chuyển ngữ cảnh.
* **Redis Cache + Truy vấn theo lô:** Lưu tạm danh mục xe, bảng phân quyền và cấu hình ít đổi trên Redis (`TTL 5..15 phút`) để đọc dưới `1 ms` mà không hỏi DB. Khi lưu 200 đơn hàng, gom thành 1 câu SQL theo lô (`COPY` hoặc `UNNEST`) thay vì gửi lẻ 200 lần qua mạng.
* **Tách `Read Replica` (máy phụ chỉ đọc):** Cloud tự đồng bộ liên tục dữ liệu từ máy chính (`Primary`) sang máy phụ (`Read Replica`, trễ khoảng vài chục mili-giây). Mọi truy vấn thống kê doanh thu cả tháng hay đối soát nặng của Kế toán và Chatbot Agent đẩy sang máy phụ để máy phụ gánh tải CPU; máy chính chỉ nhận ghi đơn hàng mới và cập nhật lịch xe chạy nên màn hình điều vận không bị giật lúc cuối ngày xuất báo cáo.
