"""主线程让路：把一段**纯 Core** 昂贵计算挪到后台线程，而调用点语义保持同步。

不要与 ``gui/workers.py`` 的长任务 Worker（信号回主线程）混淆：那一套服务
"点了开始升级"的整条异步管线；这里服务的是**同步调用链上**的昂贵一 hop ——
固件入库的 publish（对全仓镜像做哈希体检）、计划载固件清单（``load_all`` 的
rglob + 逐包哈希）。改成"信号异步回主线程"会把调用链切成两半，前置校验、
异常路径、后续 UI 更新的先后关系都要重排，行为改变的代价远大于收益。

做法：后台线程跑 ``run()``，主线程开一个**排除用户输入**的本地事件循环等它。
对调用者而言仍是同步返回（异常原样回抛）；对用户而言界面不再冻结 —— 得到的
是"能重绘、不接点击"，重入不可能发生（同一条链上的下一个点击在等循环结束前
根本进不来）。
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, TypeVar

from PySide6.QtCore import QEventLoop, QTimer

__all__ = ["run_ui_background"]

T = TypeVar("T")


def run_ui_background(parent, run: Callable[[], T], *, poll_ms: int = 20) -> T:
    """在后台线程执行 ``run()``，主线程开本地事件循环等待（同步语义不变）。

    * 结果 / 异常原样回传给调用侧 —— 调用者的 try/except、入参校验、后续
      UI 更新一行都不用改；
    * 事件循环带 ``ExcludeUserInputEvents``：等待期间界面照常重绘（进度条、
      状态文字都还在走），但用户的点击 / 按键不会排队进这条嵌套循环，
      杜绝"发布进行中又点了一次发布"的重入；
    * 线程为 daemon：万一 loop 提前退出（调用侧异常），残余线程不会拖住进程。
    """
    box: dict[str, Any] = {}
    failure: dict[str, BaseException] = {}
    done = threading.Event()

    def _work() -> None:
        try:
            box["result"] = run()
        except BaseException as exc:  # 原样回抛给调用侧（保留原同步语义）
            failure["exc"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=_work, name="fwmanager-ui-background", daemon=True)
    # done → quit 用小周期定时器轮询，避免在后台线程里长驱直入 Qt 对象。
    # ExcludeUserInputEvents 放在 exec() 的入参（PySide6 的 QEventLoop 构造只收 parent）。
    loop = QEventLoop()
    timer = QTimer(parent) if parent is not None else QTimer()
    timer.setInterval(poll_ms)
    timer.timeout.connect(lambda: loop.quit() if done.is_set() else None)
    timer.start()
    thread.start()
    try:
        loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
    finally:
        timer.stop()
    thread.join()
    if failure:
        raise failure["exc"]
    return box["result"]
