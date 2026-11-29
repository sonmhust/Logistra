# QUESTIONS.md — Câu hỏi cần xác nhận từ chủ dự án

> Ghi theo thứ tự phát sinh. Agent không tự đoán, chờ trả lời trước khi tiến hành.

---

## Q1 — Môi trường build (P0.1)

**Câu hỏi:** Hiện có WSL2 (Ubuntu) + Docker Desktop cài sẵn chưa? Hay cần hướng dẫn cài từ đầu?

**Ảnh hưởng:** P0.1 (build native), P0.4–P0.6 (đo benchmark), tất cả Phase sau.

---

## Q2 — VM production thực tế (P0.6, D10)

**Câu hỏi:** VM production hiện tại thực sự là t4g.small (2 vCPU, 2GB RAM) hay 1 vCPU/1GB? `init-data.sh` đang chạy `--workers 4` — trên VM thật có bị OOM không? Đã từng chạy được 4 workers cùng lúc chưa?

**Ảnh hưởng:** quyết định P4.1 (1 worker hay 2 worker), và gate G-C4 (RAM limit).

---

## Q3 — Giữ hay bỏ CH sau P2?

**Câu hỏi:** Sau khi CCH hoạt động, có muốn giữ `hanoi_ch.bin` và CH backend để dùng làm oracle kiểm thử (theo kế hoạch) không? Hay muốn xóa hẳn để tiết kiệm RAM?

**Ảnh hưởng:** D6 (witness search 2 lần) — nếu giữ CH làm oracle thì không cần sửa D6.

---

## Q4 — File data hiện tại

**Câu hỏi:** `hanoi_ch.bin`, `snap_tree.bin`, `database.sqlite` hiện có trên máy dev Windows không? Hay cần tải lại từ VM/cloud storage?

**Ảnh hưởng:** có thể chạy build và test local không.
