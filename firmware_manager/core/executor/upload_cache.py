"""同主机"已上传固件"的共享缓存（跨 Task 线程安全）。

为什么不是裸 ``set``：一台主机的多张卡在 ``execution.max_devices_per_host > 1`` 时
由同一个线程池**并发**执行，而"这台主机已上传过哪些固件"是**按主机共享**的一份数据
—— 一边 ``add``（另一张卡刚上传完）一边 ``for ... in``（本卡在找可复用候选），会抛
``RuntimeError: set changed size during iteration``，把"省一次 SFTP"这个优化变成随机
任务失败（出厂配置一度把该值调成 2，正好触发）。裸 ``set`` 无法自带锁，
所以把"锁 + 集合"收进一个类，并把读取设计成 :meth:`UploadCache.snapshot`：
调用方拿到的是**不可变元组**，锁只在拷贝期间持有。
"""

from __future__ import annotations

import threading

#: 缓存条目：``(host_id, 远端路径, 固件 sha256, 回滚 sha256)``。
#: 后两项按**指纹**参与匹配，前两项按**主机**过滤（见 ``TaskRunner._reuse_candidates``）。
UploadKey = tuple[str, str, str, str]


class UploadCache:
    """按主机共享的"已上传固件"集合，读写均受内部锁保护。"""

    __slots__ = ("_items", "_lock")

    def __init__(self) -> None:
        self._items: set[UploadKey] = set()
        self._lock = threading.Lock()

    def add(self, item: UploadKey) -> None:
        with self._lock:
            self._items.add(item)

    def snapshot(self) -> tuple[UploadKey, ...]:
        """当前全部条目的不可变快照；调用方在锁外迭代，不会与并发 ``add`` 竞态。"""
        with self._lock:
            return tuple(self._items)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def __bool__(self) -> bool:
        return len(self) > 0


__all__ = ["UploadCache", "UploadKey"]
