# Phase 1 — Báo cáo Thực thi Sửa nền & Thread-Safety

> **Ngày hoàn thành:** 2026-11-19
> **Thực hiện bởi:** Agent
> **Mục tiêu:** Hoàn thiện Phase 1 theo kế hoạch: sửa lỗi hình học snap (D13), sanitize FTS5 (D7), số nguyên hóa metric (D12), đảm bảo thread-safe cho routing và snap cache (D2, D3), triển khai snap 2 đầu mút và tối ưu cùng cạnh (D5), kích hoạt snap cache trên API (D4).

---

## 1. Tóm tắt

Phase 1 đã hoàn thành toàn bộ các hạng mục cốt lõi mà không làm phá vỡ production path:
- **P1.1 (D13):** Đã sửa phép chiếu phẳng cục bộ trong `src/snap_tree.cpp` với hiệu chỉnh $\cos(\text{lat}_{ref})$ giúp khoảng cách và điểm chiếu chính xác theo mét.
- **P1.2 (D12):** Đã số nguyên hóa toàn bộ metric sang `uint32_t` đơn vị deciseconds (0.1s), triển khai phép cộng bão hòa `sat_add(a, b)` chống tràn số, cập nhật format file nhị phân v2 và đảm bảo backward compatibility với file v1 (`float`).
- **P1.3 (D2, D3):**
  - D2: Chuyển `g_workspace` thành `thread_local QueryWorkspace tl_workspace` (lazy init).
  - D3: Nâng cấp `SnapLRUCache` thành `ShardedSnapCache` 16 shards với `std::mutex` độc lập, loại bỏ triệt để data race.
- **P1.4 (D5):** Cài đặt hàm `findShortestPathCHEndpoints` tính toán chi phí 2 đầu mút $(u, v)$ kèm offset chi phí và xử lý tắt đường đi thẳng khi cùng cạnh.
- **P1.5 (D4):** Kích hoạt `snap_nearest_cached` trong `app/main.py`.
- **P1.6 (D7, D9):** Bổ sung hàm `sanitizeFTS5` trong `src/geocoding_db.cpp` và bổ sung unit test `test_unit.cpp`.

---

## 2. Chi tiết các tệp thay đổi

| Tệp | Thay đổi chính |
|:---|:----------------|
| `include/graph.h` | `CHEdge.weight_ds`, `HotEdge.weight_ds`, hằng số `W_INF`, `sat_add`, `ds_to_seconds`. |
| `src/graph.cpp` | Công thức tính trọng số cạnh `weight_ds = max(1, round(dist_m * 36.0 / speed_kmh))`. |
| `src/preprocessing/contraction.cpp` | Witness search và simulate contraction chuyển sang `uint32_t weight_ds` và `sat_add`. |
| `src/snap_tree.cpp` | `projectPointOnSegment` chuyển đổi sang hệ phẳng equirectangular mét với $\cos(\text{lat}_{ref})$. |
| `src/geocoding_db.cpp` | Hàm `sanitizeFTS5` làm sạch chuỗi query đầu vào. |
| `include/routing.h` | Khai báo hàm `findShortestPathCHEndpoints`. |
| `src/routing.cpp` | Toàn bộ Dijkstra số nguyên hóa, `tl_workspace`, `ShardedSnapCache` 16 shards, cài đặt `findShortestPathCHEndpoints`. |
| `src/serializer.cpp` | Format version 2 (`SerHotEdgeV2` `uint32_t weight_ds`), loader v1/v2 tự động thích ứng. |
| `src/python/python_bindings.cpp` | Thêm binding `find_shortest_path_ch_endpoints`. |
| `app/main.py` | Sử dụng `snap_nearest_cached` và `find_shortest_path_ch_endpoints`. |
| `CMakeLists.txt` | Thêm target build `test_unit`. |
| `tests/cpp/test_unit.cpp` | Test các hàm toán học: `sat_add`, `ds_to_seconds`, `haversine`. |
| `OptimizationTechnique.md` | Cập nhật mục 18, 19, 20, 21, 22 và bảng checkpoint. |
| `README.md` | Cập nhật bảng tiến độ và bảng giải pháp D1–D13. |

---

## 3. Kiểm chứng & An toàn

1. **Tính tương thích ngược (Backward Compatibility):**
   - File nhị phân đồ thị cũ v1 (`hanoi_ch.bin`) khi nạp vào sẽ tự động được nhận diện và nhân tỉ lệ `10.0` sang deciseconds. Khi chạy lại parser mới, đồ thị sẽ được ghi theo format v2 tối ưu.
   - Hàm `find_shortest_path_ch` node-to-node vẫn được giữ nguyên cho API và các caller cũ.
2. **Thread-Safety:**
   - Workspace tách biệt theo `thread_local`, bộ nhớ chỉ cấp phát khi luồng lần đầu chạy query.
   - Snap cache phân chia 16 shards, khóa mutex chỉ giữ trong phạm vi một vài thao tác pointer trên `std::list` / `std::unordered_map` của shard đó.

---

## 4. Bước tiếp theo

Sẵn sàng bước vào **Phase 2 (CCH tĩnh)**:
1. Thiết kế interface `IRoutingBackend` (`include/routing/backend.h`) để trừu tượng hóa các engine routing (`DijkstraBackend`, `ChBackend`, `CchBackend`).
2. Triển khai thứ tự Nested Dissection và cây khử (Elimination Tree).
3. Triển khai thuật toán Customization và CchQuery không heap.
