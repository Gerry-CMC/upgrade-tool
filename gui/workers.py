"""GUI 后台 Worker —— 把 Core 的同步阻塞调用搬离 Qt 主线程（§22）。

**为什么必须有这一层**：Core 是同步阻塞的（Paramiko 登录、firmware 刷写、轮询），
在 Qt 主线程里调用它会让窗口在整批升级期间完全冻死 —— 用户看不到进度、
点不动取消，还会被 Windows 标记为"未响应"。§22 明确要求"SSH、升级全部
放到后台 Worker 线程，通过 Signal 更新 UI"。

**边界约定**（GUI 与 Core 的唯一接口）：

* 主线程只做：取参数 → 起 Worker → 收 Signal 更新控件 → 读 ``progress.json``；
* Worker 只做：调用 Core → 发 Signal。**不碰任何 Qt 控件**（跨线程操作控件是
  Qt 里最容易产生随机崩溃的写法，且崩在用户机器上无法复现）；
* 取消：通过 ``threading.Event``，且**只在 Task 边界生效**（§13.1）——
  进行中的 flash 永不打断，半刷的固件比"刷坏了再补救"危险得多。

Signal 一律传**原始 Python 对象**（dict / str / list），不传 Core 的 pydantic 模型：
Worker 与主线程可能在不同线程上下文中持有同一对象，传不可变快照更安全，
也避免 GUI 侧意外改动 Core 状态。
"""

from __future__ import annotations

import threading
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Signal

from firmware_manager.core.models.task import component_versions_text

__all__ = [
    "BandwidthProbeWorker",
    "DistributeWorker",
    "GUIActionError",
    "JobRunWorker",
    "JobSnapshotWorker",
    "ScanWorker",
    "TaskOutcomeRelay",
]


class GUIActionError(RuntimeError):
    """GUI 侧动作失败（含 Core 异常与参数缺陷）。

    统一包一层是为了让 Worker 能把"可读的原因"交给界面，而不是把
    ``paramiko.ssh_exception.AuthenticationException`` 原样糊到弹窗上。
    """


class _BaseWorker(QObject):
    """Worker 公共骨架：Signal 定义 + 异常兜底（绝不让异常静默吞掉线程）。

    未捕获的 Worker 异常在 ``QThread`` 里默认只打到 stderr，界面上表现为
    "点了按钮什么也没发生" —— 这是最难排查的一类现场问题，故一律转成 ``failed``。
    """

    #: 任务级进度（每完成一台设备发一次）
    task_done = Signal(dict)
    #: 阶段/人类可读进度文案
    progress = Signal(str)
    #: 整体失败（错误文案）
    failed = Signal(str)
    #: 整体结束（携带结果摘要；失败时也会发，便于界面恢复可交互状态）
    finished_ok = Signal(dict)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._cancel = threading.Event()
        #: 终态信号只发一次（见 :meth:`_send_terminal`）：顶层兜底与 ``_guard``
        #: 都可能在异常路径上收尾，重复发会把界面槽函数（如 ``_on_upgrade_done``）
        #: 跑两遍，等于两次执行结果互相覆盖。
        self._terminal_sent = False

    # ------------------------------------------------------------------ #
    # 取消
    # ------------------------------------------------------------------ #
    def request_cancel(self) -> None:
        """请求取消（**不保证立即生效**：Core 在 Task 边界检查，§13.1）。"""
        self._cancel.set()

    def is_cancelled(self) -> bool:
        return self._cancel.is_set()

    def _send_terminal(self, payload: dict) -> None:
        """发终态信号；**只发一次**（幂等）。

        为什么需要幂等：``_guard`` 在异常时也发终态，而顶层兜底
        :meth:`run_guarded` 还会再兜一层。没有这道闸门，一次异常会让界面收到
        两个 ``finished_ok``，``_on_upgrade_done`` 等槽函数跑两遍（后一遍覆盖前一遍）。
        """
        if self._terminal_sent:
            return
        self._terminal_sent = True
        self.finished_ok.emit(payload)

    def run_guarded(self) -> None:
        """``QThread.started`` 的**唯一**槽：包住 ``run()`` 的顶层异常兜底。

        为什么必须有它：``run()`` 里只有被 ``_guard`` 包住的调用才会收尾。构造
        ``JobOrchestrator`` / ``_task_row`` 这类**未被包住**的语句一旦抛异常，
        ``finished_ok`` 与 ``failed`` 都不会发 → ``thread.quit()`` 永不调用 →
        ``self._thread`` 永远 ``isRunning``，此后所有后台任务被守卫挡掉，关窗
        超时后只能杀进程（P1）。这里让**任何**异常都走同一条收尾路径。
        """
        try:
            self.run()
        except Exception as exc:
            self.failed.emit(f"后台任务异常终止：{exc}\n\n{traceback.format_exc()}")
            self._send_terminal({"ok": False, "error": str(exc)})

    # ------------------------------------------------------------------ #
    # 内部：异常收敛
    # ------------------------------------------------------------------ #
    def _guard(self, action: str, func, *args, **kwargs) -> Any:
        """执行 Core 调用并把任何异常转成 ``failed`` + ``finished_ok``。

        回溯写进 ``failed`` 文案的尾部（而不是只给一句"失败"）：GUI 用户往往
        没法开控制台，把 traceback 塞进详情面板是唯一可行的现场取证手段。
        """
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            self.failed.emit(f"{action}失败：{exc}\n\n{traceback.format_exc()}")
            self._send_terminal({"ok": False, "error": str(exc)})
            return None

    def _guard_silent(
        self, action: str, func: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> bool:
        """同 _guard，但**不发终态信号**，只把成败作为返回值交给调用方。

        分工：_guard 的语义是“这一步失败 = 整轮没戏”，所以它顺手补一个
        finished_ok(ok=False) 让界面恢复可交互（调用方见到 None 直接 return）。
        但“逐主机入库”不是那种语义 —— 一台写失败不该中断剩下九台，可它也**不能**
        被报成成功（P0-4：扫得出来、计划里没有）。这类调用用本方法逐次累积成败，
        run() 末尾只发**一次** finished_ok，ok 带上累计结果（否则就是双发信号）。
        """
        try:
            func(*args, **kwargs)
        except Exception as exc:
            self.failed.emit(f"{action}失败：{exc}\n\n{traceback.format_exc()}")
            return False
        return True


class ScanWorker(_BaseWorker):
    """设备发现 Worker（只读，不写硬件，不写库以外的任何状态）。"""

    #: 发现进度：已完成主机数 / 总数
    host_progress = Signal(int, int, str)

    def __init__(
        self,
        *,
        ctx,
        hosts: list,
        device_types: tuple | None = None,
        adapter_names: tuple | None = None,
        preferred_models: tuple | None = None,
        firmware_root: object | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self._hosts = list(hosts)
        #: 可把发现收窄到指定设备类型（界面里用户已选产品型号时传入）。
        #: ``None`` = 全量发现，与 CLI ``scan`` 的行为一致。
        self._device_types = tuple(device_types) if device_types else None
        #: 再收窄到指定 Adapter（同一类型下有多个厂商实现时用）：
        #: 用户选了 Broadcom 的卡，就不该再去探 Linkdata 的 ``ps3cli``。
        self._adapter_names = tuple(adapter_names) if adapter_names else None
        #: 用户点名的型号（``products.yaml`` 的 ``model``）：目标机还没装厂商工具、
        #: ``lspci`` 又读不出子系统时，同一 ``vendor:device`` 的几个型号在证据上等价，
        #: 由它决定 lspci 只读兜底怎么定名（见 ``DiscoveryEngine.preferred_models``）。
        self._preferred_models = tuple(preferred_models) if preferred_models else None
        #: 固件仓库根：用于把设备的 PCI ID 反查成型号 / 设备类型
        #: （见 :mod:`firmware_manager.pci_catalog`）。用户在工作路径里填了别的仓库时
        #: 必须用**他填的那个** —— 否则界面上显示的型号会跟固件仓库对不上。
        self._firmware_root = firmware_root

    def run(self) -> None:
        """**并发**发现多台主机，再把结果汇成 dict（失败主机登记进 ``failures``，不整体中断）。

        为什么并发：扫描是 I/O 密集（每台都要 SSH 建连 + 跑厂商 CLI），逐台串行使总耗时
        = 各台之和，且一台连不上的主机会把它后面所有主机都拖住（干等建连超时）。这里用线程池
        按 ``execution.max_hosts`` 并发——与「固件及工具传送」(:mod:`firmware_manager.distribute`)
        同一个并发口径、同一配置项：两者本质都是"同时通过 SSH 摸多少台机器"。

        **只把 ``discover()`` 放进池线程**：结果聚合、入库、发 Signal 全留在本 Worker 线程
        （跨线程碰 Qt 控件是随机崩溃高发区，见 §22）。聚合再按 ``self._hosts`` 原始顺序进行，
        使设备表 / 失败明细 / 日志与串行扫描**逐条一致**——完成序只影响进度条，不影响最终数据。
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        from firmware_manager.core.discovery.engine import DiscoveryEngine

        total = len(self._hosts)
        max_workers = min(
            total,
            max(int(getattr(self._ctx.settings.execution, "max_hosts", 10) or 10), 1),
        )

        def _discover(host):
            """单台发现：任何异常都收敛成一条失败结果，绝不让一台带走整批（§22 边界）。"""
            from firmware_manager.constants import ErrorCode
            from firmware_manager.core.models.adapter_result import AdapterResult

            try:
                return DiscoveryEngine(
                    host=host,
                    settings=self._ctx.settings,
                    device_types=self._device_types,
                    adapter_names=self._adapter_names,
                    preferred_models=self._preferred_models,
                    firmware_root=self._firmware_root,
                ).discover()
            except Exception as exc:
                return AdapterResult.failed(
                    ErrorCode.DEVICE_NOT_FOUND,
                    f"发现主机 {host.id} 时异常：{exc}",
                    payload={"diagnosis": "discovery_failed"},
                )

        # ---- 阶段①：并发跑发现；完成一台发一次进度（进度按完成序，非清单序）----
        results: dict[str, Any] = {}
        cancelled = False

        # ---- 阶段⓪：建连短路（P5）----
        # 先把"TCP 端口压根不通"的主机剔掉：它们各占一个并发额度、还要把
        # `connect_timeout`（默认 15s）完整耗掉，是批量扫描里最纯粹的白等。
        # 判据是安全的 —— SSH 跑在 TCP 上，TCP 都握不上手就不可能建立会话
        # （见 `firmware_manager/transport/reachability.py`）。
        from firmware_manager.constants import DEFAULT_TCP_PROBE_TIMEOUT_SECONDS
        from firmware_manager.transport.reachability import probe_hosts, unreachable_result

        unreachable = probe_hosts(
            self._hosts,
            timeout=DEFAULT_TCP_PROBE_TIMEOUT_SECONDS,
            workers=max_workers,
        )
        # 不可达的主机算作"已经处理完"：进度条照走（它们确实是这一轮的结果），
        # 只是没花时间。这样 `done/total` 的分母仍是清单总数，与用户看到的一致。
        pre_done = 0
        for host in self._hosts:
            detail = unreachable.get(host.id)
            if detail is None:
                continue
            pre_done += 1
            self.host_progress.emit(pre_done, total, host.id)
            results[host.id] = unreachable_result(host, detail)
        if unreachable:
            self.progress.emit(
                f"跳过 {len(unreachable)} 台 TCP 不可达的主机（不再各等一次建连超时）…"
            )

        targets = [host for host in self._hosts if host.id not in unreachable]
        if targets:
            self.progress.emit(f"开始扫描 {total} 台主机（并发 {max_workers} 台）…")
            # ⚠️ 不用 ``with ThreadPoolExecutor(...)``：它在退出时固定 ``shutdown(wait=True)``，
            # 于是"取消"要等**所有在飞的 SSH 发现**跑完才返回 —— 用户点了取消，界面照样卡着，
            # 与没点一样（2026-09-30 体检发现）。改成显式 shutdown：取消时不等、并取消未启动的。
            pool = ThreadPoolExecutor(max_workers=min(max_workers, len(targets)))
            try:
                futures = {pool.submit(_discover, host): host for host in targets}
                # 完成序计数（不是清单序）—— 进度条按"已经跑完几台"走，别让用户以为卡住了。
                for done, future in enumerate(as_completed(futures), start=pre_done + 1):
                    host = futures[future]
                    self.host_progress.emit(done, total, host.id)
                    results[host.id] = future.result()
                    if self.is_cancelled():
                        cancelled = True
                        self.progress.emit("已取消（不再采集尚未完成的主机）")
                        break
            finally:
                # 已开始的任务无法打断（SSH 正在握手），但**不再等它们**；
                # 尚未开始的一律取消。非取消路径仍等全部完成，保持原有语义。
                pool.shutdown(wait=not cancelled, cancel_futures=cancelled)

        # ---- 阶段②：按清单原始顺序聚合 + 入库（保持与串行扫描一致的展示顺序）----
        devices: list[Any] = []
        failures: list[dict[str, str]] = []
        # 入库是否全部成功（见 _guard_silent）：它决定末尾 finished_ok 的 ok 取值。
        persisted = True
        #: **部分** Adapter 失败的主机（这台机器认出了设备，但还有 Adapter 报了错）。
        #: 与 ``failures`` 分开：那种主机整体不算失败，可它的失败细节不能丢 ——
        #: "扫过了、没变化"十有八九就是这一路被吞了。
        adapter_failures: list[dict[str, object]] = []
        #: 各主机 × 各 Adapter 的**原始输出**（排障用：界面某一列显示得不对时，
        #: 只有原始输出能说清厂商工具到底打了什么）。
        raw_logs: list[dict[str, str]] = []
        #: 传输层的非阻断提醒（如"首次连接已记录主机密钥指纹"）——
        #: 静默信任一个新密钥是不能接受的，必须显示出来。
        ssh_warnings: list[str] = []
        for host in self._hosts:
            result = results.get(host.id)
            if result is None:
                continue  # 该主机在完成前被取消
            for adapter_name, text in dict(result.payload.get("adapter_raw") or {}).items():
                if text.strip():
                    raw_logs.append({"host_id": host.id, "adapter": adapter_name, "text": text})
            ssh_warnings.extend(str(note) for note in (result.payload.get("ssh_warnings") or ()))
            found = list(result.payload.get("devices", []))
            adapter_errors = list(result.payload.get("adapter_errors", []))
            # Adapter 级失败**无论这台主机有没有认出设备**都要带走：
            # "认得一部分、另一部分 Adapter 全失败"（例如 Linkdata 报错但 Broadcom 成功）
            # 时，这台主机不会进 `failures`，可它的一部分卡确实没被认出来。
            # 只挂给"零设备"的主机，界面就会在"扫过了、没变化"里把真相盖住。
            if adapter_errors:
                adapter_failures.append(
                    {
                        "host_id": host.id,
                        "adapter_errors": [
                            f"{item.get('adapter')}: {item.get('message')}"
                            for item in adapter_errors
                        ],
                        "adapter_error_codes": [
                            str(item.get("error_code") or "") for item in adapter_errors
                        ],
                    }
                )
            if not found:
                failures.append(
                    {
                        "host_id": host.id,
                        "status": getattr(result.status, "value", str(result.status)),
                        # 整体结论的错误码：界面靠它区分"压根没连上"与"连上了没工具"
                        # （下一步一个是修网络、一个是传送工具，不能混）。
                        "error_code": getattr(result.error_code, "value", None)
                        or (str(result.error_code) if result.error_code else ""),
                        "message": str(result.message or ""),
                        # Adapter 级别的失败原因（工具缺失 / 不可执行）要带到界面上：
                        # 只报一句"发现 0 个设备"，用户没法判断是 SSH 不通还是没装 storcli。
                        "adapter_errors": [
                            f"{item.get('adapter')}: {item.get('message')}"
                            for item in adapter_errors
                        ],
                        # 与上面一一对应的错误码，供展示层给出一句话结论。
                        "adapter_error_codes": [
                            str(item.get("error_code") or "") for item in adapter_errors
                        ],
                        # 引擎给出的结构化判定（``ssh_unreachable`` / ``type_mismatch`` /
                        # ``no_supported_hardware`` / ``discovery_failed``）：界面据此说清"下一步该修什么"。
                        "diagnosis": str(result.payload.get("diagnosis") or ""),
                        "unsupported": list(result.payload.get("unsupported_device_types", [])),
                    }
                )
            devices.extend(found)
            # 不入库则后续 plan 拿不到设备；与 scan 命令保持同一投影口径。
            # 入库失败**不能**报成“扫描成功”：界面会说“扫描完成”，而计划页一台设备
            # 都拿不到，用户把归因完全搞反（P0-4）。逐台累积，末尾一次性反映到 ok。
            persisted = (
                self._guard_silent("写入发现结果", self._ctx.repo.upsert_host, host) and persisted
            )
            if found:
                persisted = (
                    self._guard_silent("写入设备", self._ctx.repo.upsert_devices, found)
                    and persisted
                )

        self._send_terminal(
            {
                "ok": persisted,
                "hosts": total,
                "devices": len(devices),
                "failures": failures,
                "adapter_failures": adapter_failures,
                "device_rows": [_device_row(device) for device in devices],
                "raw_logs": raw_logs,
                "ssh_warnings": list(dict.fromkeys(ssh_warnings)),
                "cancelled": cancelled,
                "max_workers": max_workers,
            }
        )


class JobRunWorker(_BaseWorker):
    """执行升级 Worker（含装配 → 编排 → 收尾的全链路）。

    与 ``fwmanager upgrade`` 走**同一份** Core 实现（:class:`JobOrchestrator`），
    保证"GUI 刷的卡"与"CLI 刷的卡"永远一致（§6）。

    高风险设备的确认已前移到**执行前的一次性整体弹窗**（见
    ``main.py`` 的 :meth:`_on_upgrade`），执行中不再逐台弹框征询 ——
    批量升级的意义就在于一次放行整批。
    """

    #: 装配完成、编排开始前：一次性发出**全部 Task 的初始行**（``_task_row`` 列表）。
    #: 『任务执行』页据此先把每台设备铺成"等待中"，再靠 ``task_done`` 逐台刷新。
    #: 为什么需要它：Job 级 ``progress.json`` 只在**收口时**（``finalize_job``）落一份，
    #: 执行**进行中**并不存在；而 ``task_done`` 只在 Task 完成时发 ——
    #: 没有这一路初始点名，执行期间页签会一直空白。
    roster = Signal(list)

    #: **每一步**状态推进（``_task_row`` 行 + 人类可读说明）。与 ``task_done`` 的区别：
    #: 前者每台设备发几十次（覆盖整个执行过程），后者每台只发一次（闭环）。
    #: 没有它，『任务执行』页的表格与事件流要等某台设备**全部刷完**才动一次 ——
    #: 现场表现就是"点了开始升级，界面一直停在等待中"。
    task_progress = Signal(dict)

    #: 远端命令记录（``RemoteRecord.as_dict()``）：这台机器上执行了什么、输出了什么。
    live_event = Signal(dict)

    def __init__(
        self,
        *,
        ctx,
        document,
        hosts: list,
        devices: list,
        operator: str,
        name: str,
        plan_file: str | None,
        dry_run: bool,
        keep_going: bool,
        host_reboot_after: bool = False,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self._document = document
        self._hosts = list(hosts)
        self._devices = list(devices)
        self._operator = operator
        self._name = name
        self._plan_file = plan_file
        self._dry_run = dry_run
        self._keep_going = keep_going
        self._host_reboot_after = host_reboot_after

    def run(self) -> None:
        from firmware_manager.core.orchestrator import (
            JobOrchestrator,
            finalize_job,
            prepare_job,
        )

        self.progress.emit("装配 Job 与 Task …")
        plan = self._guard(
            "装配执行计划",
            prepare_job,
            self._ctx,
            document=self._document,
            hosts=self._hosts,
            devices=self._devices,
            operator=self._operator,
            name=self._name,
            plan_file=self._plan_file,
            dry_run=self._dry_run,
            host_reboot_after=self._host_reboot_after,
        )
        if plan is None:
            return
        if not plan.tasks:
            self._send_terminal(
                {
                    "ok": True,
                    "job_id": plan.job.job_id,
                    "tasks_total": 0,
                    "note": "计划内没有 action=UPGRADE 的设备",
                }
            )
            return

        self.progress.emit(f"job={plan.job.job_id}：开始执行 {len(plan.tasks)} 个 Task")

        # 先把全部 Task 的初始态发给『任务执行』页"点名"，让界面从一开始就有行可看，
        # 而不是等第一台设备刷完才蹦出数据（见 ``roster`` 信号说明）。
        self.roster.emit([_task_row(task) for task in plan.tasks])

        orchestrator = JobOrchestrator(
            self._ctx,
            plan=plan,
            on_task_done=lambda task: self.task_done.emit(_task_row(task)),
            on_state_change=lambda task: self.task_progress.emit(_progress_row(task)),
            on_remote_command=lambda record: self.live_event.emit(
                getattr(record, "as_dict", lambda: dict(record))()
            ),
            should_stop=self.is_cancelled,
        )
        results = self._guard(
            "执行升级",
            orchestrator.run,
            keep_going=self._keep_going,
        )
        if results is None:
            return

        self.progress.emit("汇总结果并生成报告 …")
        outcome = self._guard(
            "汇总执行结果",
            finalize_job,
            self._ctx,
            job=plan.job,
            results=results,
            hostnames={host.id: host.display_name for host in self._hosts},
            render_reports=not self._dry_run,
        )
        if outcome is None:
            return

        for warning in outcome.warnings:
            self.progress.emit(f"警告：{warning}")

        self._send_terminal(
            {
                "ok": True,
                "job_id": outcome.job.job_id,
                "status": outcome.job.status.value,
                "tasks": [_task_row(task) for task in results],
                "tasks_total": len(results),
                "conservation_ok": outcome.conservation.ok,
                "conservation_counted": outcome.conservation.counted,
                "conservation_total": outcome.conservation.total,
                "needs_manual": outcome.needs_manual,
                "reports": [str(path) for path in outcome.reports],
                "warnings": list(outcome.warnings),
            }
        )


class DistributeWorker(_BaseWorker):
    """「固件及工具传送」Worker：把镜像与工具送到目标机的指定目录。

    **它不属于升级链路**：不建 Job、不建 Task、不写设备状态 ——
    分发只发生文件传输，设备一个字节都没被写。因此：

    * 失败**不做任何自动补救**（它压根没越过 FLASH_BOUNDARY）；
    * 取消可以**立即生效**（不像升级那样只能在 Task 边界取消）：
      传输中的文件由 SFTP 自己收尾，未开始的主机直接跳过。
    """

    #: 单台主机完成（结果 dict）
    host_done = Signal(dict)

    def __init__(
        self,
        *,
        settings,
        hosts: list,
        items: tuple,
        remote_dir: str,
        items_by_host=None,
        ssh_factory=None,
        sample_sink=None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._hosts = list(hosts)
        self._items = tuple(items)
        self._remote_dir = remote_dir
        #: 带宽留档回调（``(host_id, [(字节数, 秒数), ...])``）；``None`` = 不留档。
        self._sample_sink = sample_sink
        #: ``host_id → 该主机自己那一份``（见 :func:`plan_host_scope`）。给出时
        #: **没有该型号设备的主机不建连**，省掉几百 MB 的无效传输。
        self._items_by_host = items_by_host
        self._ssh_factory = ssh_factory

    def run(self) -> None:
        from firmware_manager.distribute import Distributor

        def _progress(message: str) -> None:
            self.progress.emit(message)

        def _on_host(result) -> None:
            self.host_done.emit(_distribution_row(result))

        distributor = Distributor(
            settings=self._settings,
            ssh_factory=self._ssh_factory,
            sample_sink=self._sample_sink,
        )
        report = self._guard(
            "分发固件与工具",
            distributor.distribute,
            hosts=self._hosts,
            items=self._items,
            remote_dir=self._remote_dir,
            items_by_host=self._items_by_host,
            progress=_progress,
            should_stop=self.is_cancelled,
        )
        if report is None:
            return

        self.progress.emit(report.render())
        for result in report.results:
            _on_host(result)
        self._send_terminal(
            {
                "ok": True,
                "remote_dir": report.remote_dir,
                "hosts_total": len(report.results),
                "hosts_ok": len(report.ok_hosts),
                "hosts_failed": len(report.failed_hosts),
                "files": len(report.items),
                "total_bytes": report.total_bytes,
                "cancelled": report.cancelled,
                "verdict": report.verdict,
                "rows": [_distribution_row(result) for result in report.results],
                "failed_hosts": [result.host_id for result in report.failed_hosts],
            }
        )


class BandwidthProbeWorker(_BaseWorker):
    """抽样几台主机**实测**内网上传带宽（只读目标机目录，不碰任何硬件）。

    ⚠️ 2026-10-02：**当前没有界面入口**。「参数设置」里的「内网带宽」项连同它右侧的
    「测一下」按钮已一并移除 —— 估算改用**自动实测**的真实吞吐（每次「固件及工具传送」
    都会顺手把 put 的字节数/耗时记进 ``<工作区>/bandwidth.json``，见
    :mod:`firmware_manager.bandwidth`），不需要用户再手点一次。
    本 Worker 保留（连同 ``bandwidth.probe_host``）以备命令行 / 后续复用；
    新增界面入口前请先确认它仍与 ``probe_host`` 的签名一致。

    为什么当初值得单开一个 Worker：一次测速要传 16 MB × N 台，串行跑下来是几秒到
    几十秒的阻塞网络 IO，放在主线程里对话框会"点了没反应"。
    """

    def __init__(
        self,
        *,
        settings,
        hosts: list,
        remote_dir: str,
        workspace_root: str | Path | None = None,
        limit: int = 3,
        probe_bytes: int | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._hosts = list(hosts)
        self._remote_dir = remote_dir
        self._workspace_root = workspace_root
        self._limit = max(int(limit), 1)
        self._probe_bytes = probe_bytes

    def run(self) -> None:
        from firmware_manager.bandwidth import conservative_kbps, probe_host, record_samples

        kwargs: dict[str, Any] = {}
        if self._probe_bytes is not None:
            kwargs["probe_bytes"] = int(self._probe_bytes)

        targets = self._hosts[: self._limit]
        samples: list[Any] = []
        problems: list[str] = []
        for index, host in enumerate(targets, start=1):
            if self.is_cancelled():
                break
            self.progress.emit(f"正在测第 {index}/{len(targets)} 台：{getattr(host, 'id', host)}")
            sample = probe_host(host, self._settings, remote_dir=self._remote_dir, **kwargs)
            if sample is None:
                problems.append(f"{getattr(host, 'id', host)}：连接或分发目录不可用")
                continue
            samples.append(sample)

        if not samples:
            self.failed.emit(
                "带宽实测失败：没有一台主机测出结果"
                + ("".join(f"\n  · {item}" for item in problems) if problems else "")
                + "\n\n检查主机清单里的 SSH 账号与「参数设置」里的分发目录。"
            )
            self._send_terminal({"ok": False, "problems": problems})
            return

        if self._workspace_root is not None:
            record_samples(self._workspace_root, samples)
        kbps = conservative_kbps(samples) or 0
        self._send_terminal(
            {
                "ok": True,
                "kbps": int(kbps),
                "hosts": [item.host_id for item in samples],
                "rates": [{"host_id": item.host_id, "kbps": item.kbps} for item in samples],
                "problems": problems,
            }
        )


class TaskOutcomeRelay(QObject):
    """把 Worker 的 dict 行转成 GUI 表格可用的字符串元组（集中一处便于改列）。"""

    COLUMNS = (
        "任务",
        "主机",
        "设备",
        "BDF",
        "当前版本",
        "目标版本",
        "状态",
        "最终态",
        "错误码",
    )

    @staticmethod
    def row_of(
        payload: dict,
        *,
        host_label_of: Callable[[str], str] | None = None,
        device_label_of: Callable[[str], str] | None = None,
    ) -> tuple[str, ...]:
        """一条 Task → 『升级 Job』页任务表的一行。

        **返回值个数必须与 COLUMNS 严格一致（9 列）**：曾漏发 ``task_id`` 只回
        8 个值，整表左移一列 —— 主机进「任务」、BDF 进「设备」、当前版本进
        「BDF」、状态进「目标版本」、错误码进「最终态」，「错误码」列整列空白。

        ``host_label_of`` / ``device_label_of`` 由界面层注入**展示名**查询：
        ``host_id`` 是内部主键（srv-002），``device_id`` 是 ``bdf-…`` 长身份串，
        §7 要求展示列用人看的名称（IP、厂商/型号）；查不到就退回原始 ID，
        宁可长一点也不能空白。
        """
        host_id = str(payload.get("host_id") or "")
        device_id = str(payload.get("device_id") or "")
        host = (host_label_of(host_id) if host_label_of else "") or host_id
        device = (device_label_of(device_id) if device_label_of else "") or device_id
        return (
            str(payload.get("task_id") or "-"),
            str(host or "-"),
            str(device or "-"),
            str(payload.get("pci_address") or "-"),
            str(payload.get("current_version") or "-"),
            str(payload.get("target_version") or "-"),
            str(payload.get("state") or "-"),
            str(payload.get("final_state") or "-"),
            str(payload.get("error_code") or "-"),
        )


class JobSnapshotWorker(QObject):
    """只读轮询 Job 级 ``progress.json``（§23：GUI 不得高频读库，避免与并行写争锁）。

    **不打 SQLite**：执行期 TaskRunner 正在高频写库，再叠一个轮询读连接会与
    写事务争 WAL 锁，极端情况下让执行本身变慢。文件由 :class:`ProgressWriter`
    原子写（tmp + rename），读侧永远不会看到半截文件。

    文件在 **``finalize_job`` 收口时**整份落盘（2026-10-03 接通；此前写侧无调用者，
    文件从不产生，本 worker 一直在轮询一个不存在的东西）。因此它的定位是
    "执行结束 / 历史回看时给一份稳定快照"，而**执行进行中**的实时进度仍以信号为准
    （见 ``MainWindow._refresh_execution_view_from_rows``）—— 收口前该文件不存在，
    ``_on_snapshot`` 收到空 payload 会直接返回。
    """

    snapshot = Signal(dict)
    failed = Signal(str)

    def __init__(self, *, layout, job_id: str, interval_ms: int = 2000, parent=None) -> None:
        super().__init__(parent)
        self._layout = layout
        self._job_id = job_id
        self._interval = max(500, int(interval_ms))
        self._timer = None
        #: 执行期暂停判据（主窗口注入 ``lambda: self._run_started_at is not None``）：
        #: Drive 级快照只在 ``finalize_job`` 收口时才存在，执行中每 2 秒去 stat 一个
        # 必不存在的文件（还在主线程）纯属浪费 —— 注入了就跳过，收口回来照常轮询。
        self.pause_check: Callable[[], bool] | None = None

    def set_interval(self, interval_ms: int) -> None:
        """更新轮询间隔；定时器已建时**同时改正在跑的 QTimer**。

        旧实现只在 ``__init__`` 读一次 ``interval_ms``，之后 ``_restart_snapshot_timer``
        改的只是 ``self._interval`` 属性 —— 正在跑的定时器仍按旧间隔触发，
        「间隔(ms)」控件调了等于没调（不能留这种"调了没用"的配置项）。
        """
        self._interval = max(500, int(interval_ms))
        if self._timer is not None:
            self._timer.setInterval(self._interval)

    def start(self) -> None:
        from PySide6.QtCore import QTimer

        if self._timer is None:
            self._timer = QTimer(self)
            self._timer.setInterval(self._interval)
            self._timer.timeout.connect(self.poll)
        self._timer.start()

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.stop()

    def poll(self) -> None:
        from firmware_manager.core.state.progress import ProgressWriter

        pause = self.pause_check
        if pause is not None and pause():
            return  # 执行中该文件必然不存在（收口时才写），这一拍不必 stat。
        try:
            payload = ProgressWriter(self._layout).read_job(self._job_id)
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        self.snapshot.emit(payload)


# ---------------------------------------------------------------------- #
# 行转换（Worker 与界面共用的唯一"Core → 展示"映射）
# ---------------------------------------------------------------------- #
def _task_row(task) -> dict[str, Any]:
    """Task → 界面行（Worker 与界面共用的唯一映射）。

    版本列按 ``components`` 逐条取：``task.current_version`` 等是**派生只读视图**，
    多组件（CPLD + 固件同升）读出即**抛异常**，而 ``getattr(task, ..., "")`` 兜不住一个
    会抛异常的 property —— 同升计划一进 ``roster.emit`` 就把 Worker 线程打死
    （2026-10-16 实测：TASK-001 双组件 ValueError）。文本口径唯一归属
    :func:`~firmware_manager.core.models.task.component_versions_text`。
    """
    components = tuple(getattr(task, "components", ()) or ())
    return {
        "task_id": getattr(task, "task_id", ""),
        #: Job 标识随行携带：执行期给现场的一跳「建议命令」必须拼**本行所属**的
        #: Job，而不是等全部跑完才赋值的 ``_current_job_id``（那时指向错 Job / 为空）。
        "job_id": getattr(task, "job_id", "") or "",
        "host_id": getattr(task, "host_id", ""),
        "device_id": getattr(task, "device_id", ""),
        "pci_address": getattr(task, "pci_address", "") or "",
        "current_version": component_versions_text(components, "current_version"),
        # 更新前基准版本：『任务执行』页「当前版本」列取此值（current_version 在验证后
        # 会被回写为"更新后实测"，不能再当"更新前"用）。
        "original_version": component_versions_text(components, "original_version"),
        "target_version": component_versions_text(components, "target_version"),
        "state": getattr(getattr(task, "state", None), "value", "") or "",
        "final_state": getattr(getattr(task, "final_state", None), "value", "") or "",
        "error_code": getattr(getattr(task, "error_code", None), "value", "") or "",
        # 终态原因（如 BLOCKED 拦在哪一条预检）：界面要展示、日志要落盘，
        # 不带它就会在"状态已阻断但看不到原因"处断链。
        "error_message": getattr(task, "error_message", "") or "",
        # 回滚功能已停用（2026-09-29）：不再向界面行透出回滚路径与产物。
        # "rollback_path": getattr(getattr(task, "rollback_path", None), "value", "") or "",
        # "rollback_artifact": getattr(task, "rollback_artifact", "") or "",
    }


def _progress_row(task) -> dict[str, Any]:
    """Task 的**中间态**行：与 :func:`_task_row` 同字段，另带一个 ``final`` 标记。

    同字段是有意的：界面用同一张表渲染"进行中"与"已闭环"两种行，多一套字段
    就会多一条"某列只有进行中才有值"的分支。步骤文案（"扫描设备 / 传送固件"）
    由展示层从 ``state`` 推导 —— 措辞属展示层，Core 不必为此准备字符串。
    """
    row = _task_row(task)
    row["final"] = False
    return row


def _device_row(device) -> dict[str, Any]:
    """扫描结果 → 界面行。

    ``planned=False`` 是给界面的**模式标记**：扫描行只有硬件现场信息
    （厂商/型号/当前版本），目标版本、动作、风险这些要等「② 生成计划」才有。
    没有这个标记，界面会把"还没生成计划"渲染成一排空格，用户只会以为工具坏了。
    """
    metadata = getattr(device, "metadata", None) or {}
    return {
        "host_id": getattr(device, "host_id", ""),
        "device_id": getattr(device, "device_id", ""),
        "pci_address": getattr(device, "pci_address", "") or "",
        "controller_alias": getattr(device, "controller_alias", "") or "",
        "device_type": getattr(getattr(device, "device_type", None), "value", "") or "",
        "vendor": getattr(device, "vendor", "") or "",
        "model": getattr(device, "model", "") or "",
        "serial": getattr(device, "serial", "") or "",
        "firmware_version": getattr(device, "firmware_version", "") or "",
        "health": getattr(getattr(device, "health", None), "value", "") or "",
        # PCI ID 供展示层把设备对应到 products.yaml 的 pci_ids（lspci 只读发现时型号名
        # 对不上，只有 PCI ID 能定名）；pci_only 标记该设备来自 lspci、读不到固件版本。
        "pci_vendor_id": getattr(device, "pci_vendor_id", "") or "",
        "pci_device_id": getattr(device, "pci_device_id", "") or "",
        # 子系统 ID：同一 ``vendor:device`` 的两个型号（如 9560-16i 与 9560-8i 都是
        # 1000:10e2）只有在 products.yaml 里写了子系统才分得开，而判定需要设备侧
        # 报回来的这两个值。不带上它们，配置表里填得再准也用不上。
        "subsystem_vendor_id": getattr(device, "subsystem_vendor_id", "") or "",
        "subsystem_device_id": getattr(device, "subsystem_device_id", "") or "",
        "pci_only": str(metadata.get("source", "")).lower() == "lspci",
        "planned": False,
    }


def plan_row_of(entry, device: dict[str, Any] | None = None) -> dict[str, Any]:
    """计划条目 → 界面行（Device 页的动作下拉以此初始化）。

    ``device`` 是可选的**扫描快照**（来自 SQLite）：计划条目本身只记
    ``host_id/device_id/版本/动作``，厂商与型号得从发现快照补上，
    否则"生成计划"之后界面反而比扫描完更空。
    """
    device = device or {}
    return {
        "host_id": entry.host_id,
        "device_id": entry.device_id,
        "pci_address": entry.pci_address or "",
        "controller_alias": entry.controller_alias or "",
        "device_type": device.get("device_type", ""),
        "vendor": device.get("vendor", ""),
        "model": device.get("model", ""),
        # PCI 身份一并透出：计划页要按同一套判据（含子系统）回认型号，
        # 否则"设备页显示 8i、计划页算成 16i"的耗时预估会不一样。
        "pci_vendor_id": device.get("pci_vendor_id", ""),
        "pci_device_id": device.get("pci_device_id", ""),
        "subsystem_vendor_id": device.get("subsystem_vendor_id", ""),
        "subsystem_device_id": device.get("subsystem_device_id", ""),
        # 版本走逐组件拼接而非单值视图：CPLD + 固件同升的条目读 ``entry.current_version``
        # 会抛（多组件下单值无意义），界面这一格要同时容得下两个版本号。
        "current_version": component_versions_text(entry.components, "current_version"),
        "target_version": component_versions_text(entry.components, "target_version"),
        "action": entry.action.value,
        "risk_level": entry.risk_level.value,
        # 回滚功能已停用：不再向界面行透出回滚路径与类别。
        # "rollback_path": entry.rollback_path.value,
        # "rollback_class": entry.rollback_class.value,
        "reason": entry.reason.value if entry.reason else "",
        "planned": True,
    }


def _distribution_row(result) -> dict[str, Any]:
    """单台主机的分发结果 → 界面行（结果表与日志共用同一份字段）。"""
    return {
        "host_id": getattr(result, "host_id", ""),
        "address": getattr(result, "address", ""),
        "ok": bool(getattr(result, "ok", False)),
        "status": "成功" if getattr(result, "ok", False) else "失败",
        "remote_dir": getattr(result, "remote_dir", ""),
        "uploaded": list(getattr(result, "uploaded", ()) or ()),
        "skipped": list(getattr(result, "skipped", ()) or ()),
        "message": getattr(result, "message", ""),
        "seconds": float(getattr(result, "seconds", 0.0) or 0.0),
    }


def as_path(value: str | Path | None) -> Path | None:
    """空串/占位符 → ``None``（Qt 的 ``QFileDialog`` 返回空串表示取消）。"""
    if value is None:
        return None
    text = str(value).strip()
    return Path(text) if text else None
