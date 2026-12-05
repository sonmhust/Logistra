# Benchmark Giai đoạn Đầu — Contraction Hierarchies trên Bản đồ Hà Nội (V1 → V3)

> **Nguồn gốc dữ liệu:** Chuyển nguyên vẹn từ 3 tệp `BenchmarkResult/BenchmarkResultV1.md`, `V2.md`, `V3.md`.
> **Bối cảnh:** Đo trên engine CH tĩnh đời đầu với bộ dữ liệu Hà Nội (`hanoi_ch.bin` ~226 MB, `snap_tree.bin` ~362 MB, ~1,85 triệu đỉnh), trước khi chuyển sang CCH trên bản đồ toàn bang Washington ở Phase 2.

---

## 1. Thời gian nạp dữ liệu nhị phân (`fread` trực tiếp, không parse text)

| Tác vụ | Tệp nhị phân | Dung lượng RAM | V1 (ms) | V2 & V3 (ms) |
|:---|:---|---:|---:|---:|
| Nạp cây không gian STR-Tree | `snap_tree.bin` | ~362 MB | `215,96 ms` | `209,58 ms` |
| Nạp đồ thị CH (CSR + Hot/Cold) | `hanoi_ch.bin` | ~226 MB | `328,10 ms` | `303,12 ms` |

---

## 2. Truy vấn Snap-to-Edge (V1 vs V2 vs V3)

Ở V1, hàm duyệt cây chưa cắt tỉa đúng nhánh BBox nên quét gần như toàn bộ cạnh (~2,3 giây/điểm). Sang V2, chuyển sang Best-First Search có cắt tỉa cận dưới giúp giảm độ trễ từ giây xuống mili-giây:

| Phiên bản | Điểm thử 1 (Cold) | Điểm thử 2 (Warm) | Nhận xét |
|:---|---:|---:|:---|
| **V1** | `2.364,07 ms` (BV Bạch Mai) | `2.312,43 ms` (Hồ Hoàn Kiếm) | Quét thừa nhánh cây không gian |
| **V2** | `2,55 ms` (BV Bạch Mai) | `1,85 ms` (Hồ Hoàn Kiếm) | Cắt tỉa nhánh STR-Tree hoạt động đúng (~927× nhanh hơn) |
| **V3** | `2,328 ms` (Hồ Hoàn Kiếm) | `2,063 ms` (ĐH Bách Khoa HN) | Chưa qua LRU cache; khi bật Snap LRU Cache về sau đạt `0,006 ms` lúc trùng tọa độ |

---

## 3. Truy vấn Tìm đường CH: Cấp phát lại mỗi lần (V2) vs Tái sử dụng Workspace (V3)

Ở V1 và V2, mỗi lần gọi `findShortestPathCH` đều cấp phát mới 4 mảng kích thước 1,85 triệu phần tử (~30 MB), nên chi phí cấp phát bộ nhớ lấn át hoàn toàn thời gian duyệt vài trăm đỉnh của CH. Sang V3, giữ cố định `QueryWorkspace` và chỉ dọn các đỉnh đã chạm (`touched`):

| Kịch bản | V1 | V2 (cấp phát lại) | V3 (tái dùng workspace) | Tốc độ tăng |
|:---|---:|---:|---:|---:|
| Route 1 — Lần đầu khởi tạo workspace (Cold) | `9,49 ms` (5,40 km) | `8,17 ms` (2,72 km) | `10,325 ms` | ~1× (tốn chi phí cấp phát lần đầu) |
| Route 2 — Truy vấn tiếp theo khác điểm (Warm) | `8,78 ms` | `8,88 ms` | **`0,113 ms`** | **~78,6×** |
| Route 3 — Trùng điểm vừa hỏi | — | — | `0,005 ms` | — |

### Phân rã toàn tuyến (Snap + Route ở V3, chưa cache snap)
- Snap điểm đi: `~2,3 ms`
- Snap điểm đến: `~2,1 ms`
- Tìm đường CH (warm): `~0,1 ms`
- **Tổng C++ core:** `~4,5 ms` (cho thấy sau khi tối ưu CH, 97% thời gian còn lại nằm ở bước snap tọa độ — lý do trực tiếp dẫn tới việc bổ sung `ShardedSnapCache` ở Phase 1).
