"""细粒度分段锁与无死锁多键锁。

用于替代模块级全局大锁，按业务资源（如 provider_steam_id / order_id）隔离并发，
避免单笔慢速 I/O 阻塞全站请求。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import threading


class StripedLock:
    """按 key 哈希分片的重入锁；支持单 key 或按字典序获取多 key 防止死锁。"""

    def __init__(self, stripes: int = 64) -> None:
        if stripes < 1:
            raise ValueError("stripes must be at least 1")
        self._stripes = tuple(threading.RLock() for _ in range(stripes))

    def _stripe_for(self, key: str) -> threading.RLock:
        # 使用确定性分片映射，同一 key 在进程内恒定命中同一把锁。
        return self._stripes[hash(key) % len(self._stripes)]

    @contextmanager
    def acquire(self, key: str) -> Iterator[None]:
        lock = self._stripe_for(key)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()

    @contextmanager
    def acquire_many(self, *keys: str) -> Iterator[None]:
        indices = sorted({hash(key) % len(self._stripes) for key in keys})
        with ExitStack() as stack:
            for idx in indices:
                lock = self._stripes[idx]
                lock.acquire()
                stack.callback(lock.release)
            yield
