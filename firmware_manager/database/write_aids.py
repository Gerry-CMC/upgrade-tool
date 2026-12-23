"""SQLite 写路径的两件**内部辅助**：事件 seq 水位缓存 + 锁超时识别。

为什么单独成模块：``repository.py`` 处在行数棘轮上（``tests/test_module_size_budget.py``，
2026-10-28 冻结为 1166 行），而下面这两件都不需要 ``Repository`` 的其它状态 ——
抽出来既守住棘轮，也可以脱离 SQLAlchemy 单独测。

**seq 水位**：``next_seq`` 原实现每次都 ``last_event(task_id)`` 读一趟库 ——
每次状态转移一次额外 SELECT，多主机并发时在 WAL 单写者锁前排队放大。
水位是"本进程已知该链已用到的最大 seq"。**与库的一致性由撞号自愈兜底**
（``Repository.append_event``）：水位过时（另一进程写入、或本进程旁路写入没走它）
只会偏低，偏低导致的 ``IntegrityError`` 仍走"重读库重取号重试"，从不静默覆盖 ——
语义与原来完全一致，只是把常态路径上的 SELECT 省掉了。

**锁超时识别**：``busy_timeout`` 到点抛的 ``OperationalError`` 是**暂态**
（SQLite 的写锁被其它写者占住了，重试的提交在 WAL 上排队即可收敛），应当与
撞号共用同一重试预算；其余 OperationalError（语法、缺列、磁盘 IO…）不是暂态，
必须原样穿透 —— 识别要精确，不能把所有 OperationalError 都当锁。
"""

from __future__ import annotations

import threading
from collections.abc import Callable

__all__ = ["SeqWatermark", "is_db_locked"]


#: SQLite 锁超时（``busy_timeout`` 到点）在异常文案里的固定标记。
_LOCKED_MARKERS: tuple[str, ...] = ("database is locked", "database table is locked")


def is_db_locked(exc: Exception) -> bool:
    """判断是不是 SQLite 锁超时（只这一种 OperationalError 可重试）。

    SQLAlchemy 把 sqlite3 的错误包在 ``exc.orig`` 里；锁超时的文案两边都可能出现，
    两个都查。其余 OperationalError 一律 ``False``（不可重试）。
    """
    return any(
        marker in str(exc) or marker in str(getattr(exc, "orig", ""))
        for marker in _LOCKED_MARKERS
    )


class SeqWatermark:
    """跨线程安全的 ``task_id → MAX(seq)`` 水位（本进程内按链缓存）。

    ``next_seq`` 与"成功落库回灌"都下沉到共享 ``Repository``（全部 TaskRunner
    共用一个实例），同链的取号与同步在同一处收口，跨线程一致。锁只包住内存
    字典的读改写，**不跨数据库操作持有**（取号里的链首读库发生在锁内，但那是
    只读 SELECT，不与写事务构成依赖）。
    """

    def __init__(self, last_event: Callable[..., object]) -> None:
        #: ``Repository.last_event``（链首对齐全库现状用；只在不认识的新链上读）。
        self._last_event = last_event
        self._watermarks: dict[str, int] = {}
        self._lock = threading.Lock()

    def next_seq(self, task_id: str) -> int:
        """下一个可用 ``seq``（Task 内单调递增，§23）。"""
        with self._lock:
            cached = self._watermarks.get(task_id)
            if cached is None:
                last = self._last_event(task_id)
                cached = last.seq if last is not None else 0
            seq = cached + 1
            self._watermarks[task_id] = seq
            return seq

    def note_used(self, task_id: str, seq: int) -> None:
        """把**已成功落库**的 seq 回灌水位（只升不降）。

        三条写路径在 commit 成功后调用。作用有两个方向：旁路写入的链号更高
        （重试重取、批量顺延）→ 水位跟上去，后续取号不再撞它；普通落库 →
        水位同步推进，语义与"逐条读库取号"完全等价。
        """
        with self._lock:
            if seq > self._watermarks.get(task_id, 0):
                self._watermarks[task_id] = seq
