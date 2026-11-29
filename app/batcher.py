import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Any, List


class QueueFullError(Exception):
    """Hàng đợi vượt quá max_queue — trả về HTTP 503 + Retry-After."""
    pass


class SelfClockingBatcher:
    """
    Self-Clocking (Continuous) Batcher (P4.3):
    - Tải thấp (khi rảnh): chạy thẳng batch=1 ngay lập tức (0 ms chờ).
    - Tải cao (khi C++ đang chạy lô trước): gom toàn bộ request tích lũy trong
      asyncio.Queue (tối đa max_batch) và gửi xuống C++ một lần (nhả GIL).
    - Không dùng timer chờ gom.
    """

    def __init__(
        self,
        batch_fn: Callable[[List[Any]], List[Any]],
        max_batch: int = 64,
        max_queue: int = 1024,
        deadline_s: float = 2.0,
    ):
        self.batch_fn = batch_fn
        self.max_batch = max_batch
        self.max_queue = max_queue
        self.deadline_s = deadline_s
        self.q: asyncio.Queue = asyncio.Queue()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cch_batch")
        self.busy = False

    async def submit(self, req: Any) -> Any:
        # Đường nhanh khi rảnh: gọi thẳng không qua hàng đợi (batch = 1)
        if not self.busy and self.q.empty():
            loop = asyncio.get_running_loop()
            self.busy = True
            try:
                res = await asyncio.wait_for(
                    loop.run_in_executor(self.pool, self.batch_fn, [req]),
                    timeout=self.deadline_s,
                )
                return res[0]
            finally:
                self.busy = False
                if not self.q.empty():
                    self._kick()

        if self.q.qsize() >= self.max_queue:
            raise QueueFullError("Batcher queue is full")

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.q.put_nowait((req, fut))
        self._kick()
        return await asyncio.wait_for(fut, timeout=self.deadline_s)

    def _kick(self):
        if not self.busy:
            asyncio.get_running_loop().create_task(self._run())

    async def _run(self):
        if self.busy:
            return
        self.busy = True
        loop = asyncio.get_running_loop()
        try:
            while not self.q.empty():
                n = min(self.q.qsize(), self.max_batch)
                batch = [self.q.get_nowait() for _ in range(n)]
                reqs = [r for r, _ in batch]
                try:
                    results = await loop.run_in_executor(self.pool, self.batch_fn, reqs)
                    for (_, fut), res in zip(batch, results):
                        if not fut.done():
                            fut.set_result(res)
                except Exception as exc:
                    for _, fut in batch:
                        if not fut.done():
                            fut.set_exception(exc)
        finally:
            self.busy = False
