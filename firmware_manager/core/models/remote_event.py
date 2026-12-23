"""``RemoteRecord`` —— 目标机上"执行了什么、回了什么"的统一记录（§19.1 / 现场排障）。

**为什么需要它**：整套工具的每一步（发现、预检、备份、上传、刷写、校验）最终
都收敛成一次 `RemoteExecutor.run / submit / poll / tail`。此前这条通道只把结果返回给
调用方，界面上看不到任何一条**实际下发的命令**与它的**过程输出** —— 现场遇到
"卡在哪一步、厂商工具到底报了什么"时，只能去目标机上手工重跑，而重跑会改动现场。

本记录就是在唯一通道上加的一个观察点：命令文本与输出**已经是脱敏后的文本**
（脱敏唯一出口仍在 :meth:`RemoteExecutor.run`），这里只做承载与格式化，
不做解析、不做裁剪决策（裁剪在展示层按需做）。

它同时是两条展示链路的共同数据面：

* 实时：``TaskRunner`` → ``JobOrchestrator`` → GUI Worker 信号 → 日志页 / 事件流；
* 落盘：``logstore.LogManager`` 的设备级 ``*.log``（运维事后取证的那一份）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Final

__all__ = [
    "RemoteRecord",
    "RemoteRecordKind",
    "STAGE_LABEL",
]


class RemoteRecordKind(str, Enum):
    """命令的两种形态 —— 展示层据此决定要不要给"等待中"留一行。"""

    #: 短命令（同步等待返回）。
    RUN = "RUN"
    #: 长任务已提交（nohup 后台，退出码由包裹脚本写 `.rc`）。
    SUBMIT = "SUBMIT"
    #: 轮询到退出码 / 长任务日志尾部。
    POLL = "POLL"
    #: 长命令执行期间的**增量过程输出**（远端日志新出现的行）：不是独立的
    #: 一次操作，而是上一条 ``SUBMIT`` 命令的续篇，展示层不另起分隔。
    TAIL = "TAIL"


#: ``TaskStage`` 值 → 中文阶段名。事件流里"扫描设备 / 传送固件"这类步骤名靠它给出。
#: **只翻译不推断**：未登记的阶段原样显示，不猜。
STAGE_LABEL: Final[dict[str, str]] = {
    #: 建连 + "执行通道就绪"（含产品表 flash 命令自证那一次工具探测）。
    "connect": "连接主机",
    "discovery": "扫描设备",
    "preflight": "预检",
    #: 设备锁的取/放（``mkdir … owner.meta`` / ``rm -f … owner.meta``）。
    #: 与 ``preflight`` 分开：预检里那条读 ``owner.meta`` 是**预检项**，
    #: 而这里这两条是**取锁与释放锁**本身（见 ``TaskStage.LOCK``）。
    "lock": "设备锁",
    "backup": "备份",
    "upload": "传送固件",
    #: 写设备**之前**的只读守卫（cIndex 下发前复校…）。
    #: 必须与 ``upgrade`` 分开：现场看到「刷写固件 · ps3cli /call show all 成功」时，
    #: 无法判断"刷写命令是不是被写错了"——而这正是排障要先回答的问题。
    "pre_flash": "刷写前校验",
    "upgrade": "刷写固件",
    "rollback": "备用镜像",
    #: 刷写后的只读存在性探测（``lspci -nnD``）—— 与 ``upgrade`` 分开的理由见
    #: :class:`~firmware_manager.constants.TaskStage`。
    "presence": "设备存在性探测",
    "verify": "校验版本",
    "reboot": "重启等待",
    "state": "状态",
}


@dataclass(frozen=True, slots=True)
class RemoteRecord:
    """一次远端命令的完整记录（命令 + 退出码 + 过程输出）。"""

    #: 主控 UTC 时刻（ISO8601）。**由调用方注入**，传输层不读系统时钟。
    at: str
    #: 与 §19.1 日志文件名对应的阶段（``discovery`` / ``upload`` / ``upgrade`` …）。
    stage: str = ""
    #: ``host_id`` / ``device_id`` —— 与 :class:`~firmware_manager.paths.Layout` 同键，
    #: 展示层按 IP 归类与按设备归档全靠这两个字段。
    host_id: str = ""
    device_id: str = ""
    task_id: str = ""
    kind: RemoteRecordKind = RemoteRecordKind.RUN
    #: 已脱敏的命令文本。
    command: str = ""
    return_code: int | None = None
    timed_out: bool = False
    elapsed_seconds: float = 0.0
    #: 已脱敏的过程输出。``None`` = **本步尚未读到输出**（长任务提交后）；
    #: 空串 = 读到了，且目标是空的 —— 两者在展示上必须区分开。
    output: str | None = None
    #: 非零退出码或超时的原因（已脱敏）。传输层没有更明确的原因时，由
    #: :func:`~firmware_manager.transport.executor._failure_reason` 取失败输出的
    #: **最后一句**——完整输出在 :attr:`output` 里，本字段只回答"为什么"。
    error: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.timed_out and self.return_code == 0

    @property
    def stage_label(self) -> str:
        """阶段的中文名（未登记阶段原样返回，不猜）。"""
        return STAGE_LABEL.get(self.stage, self.stage)

    def as_dict(self) -> dict[str, Any]:
        """GUI 侧消费用的原始 Python 对象（跨线程传 dict 比传模型安全，§22）。"""
        return {
            "at": self.at,
            "stage": self.stage,
            "stage_label": self.stage_label,
            "host_id": self.host_id,
            "device_id": self.device_id,
            "task_id": self.task_id,
            "kind": self.kind.value,
            "command": self.command,
            "return_code": self.return_code,
            "timed_out": self.timed_out,
            "elapsed_seconds": self.elapsed_seconds,
            "output": self.output,
            "error": self.error,
            "meta": dict(self.meta),
            "ok": self.ok,
        }
