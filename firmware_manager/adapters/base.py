"""``DeviceAdapter`` 适配器基类（PRD §9）——厂商命令 / 解析 / 版本提取的唯一归属地。

**决策 D1（§9，硬约束 3）**：升级、校验、回滚的**命令模板、参数拼装、输出解析、版本提取**
一律定义在 Adapter 代码内（随版本受控、可单测、可快照对比）。**Manifest 不得携带任何命令**，
只声明数据与能力。理由：① 消除"一份 YAML 即可在目标机执行任意命令"的注入与供应链风险；
② 消除命令双头定义导致的实现分歧。

**返回契约与幂等性（§9，硬约束 6）**：

1. 除明确标注 ``bool`` / ``str`` 的方法外，所有方法**必须返回** :class:`AdapterResult`，
   禁止抛裸异常或返回自由格式元组；``error_code`` 必须取自 §19.3 字典；
2. 所有方法**必须幂等**（重复调用不造成二次伤害）；**禁止在 Adapter 内部重试**，
   重试与尝试次数上限的唯一归属是 Core；
3. 本接口即 ``MockAdapter``（§28 仿真器）的实现契约：Core 的故障注入测试全部通过覆写
   本类方法的返回值实现；
4. **能力与声明一一对应**：实现的方法集合必须与 Manifest 能力开关语义一致
   （见 :meth:`DeviceAdapter.capabilities`），禁止"Manifest 声明支持但 Adapter 无实现"。
"""

from __future__ import annotations

import re
import shlex
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Final

from ..catalog import (
    SUPPORTED_COMMAND_PLACEHOLDERS,
    command_placeholders,
    command_program,
)
from ..constants import (
    DEFAULT_DISCOVERY_TIMEOUT_SECONDS,
    DEFAULT_TOOL_PROBE_TIMEOUT_SECONDS,
    Component,
    ErrorCode,
)
from ..core.models.adapter_result import AdapterResult, short_reason
from ..core.models.device import Device
from ..core.models.manifest import FirmwareManifest
from ..errors import ManifestSchemaError

if TYPE_CHECKING:  # 仅类型引用，避免 transport <-> adapters 循环导入
    from ..config import Settings
    from ..paths import Layout
    from ..transport.executor import CommandResult, RemoteExecutor
    from ..transport.sftp import SFTPManager
    from ..transport.ssh import SSHManager

__all__ = ["AdapterCapabilities", "AdapterContext", "DeviceAdapter"]

#: 远端工作目录内回滚镜像文件名（与 :data:`~firmware_manager.constants.BACKUP_FILE_RUNNING_FW`
#: 区分：前者是"待刷入的回滚固件"，后者是"转储产物"）。
REMOTE_ROLLBACK_FILE_NAME: Final[str] = "rollback.bin"

#: 远端工作目录内的**待刷镜像**文件名，**按组件各一个**，一律用固定字面量。
#:
#: 为什么必须逐组件不同（2026-10-16 真机事故）：此前所有组件都写 ``firmware.bin``，
#: 同升时 CPLD 与固件先后传到**同一个路径**，后者覆盖前者；"上传后复校本机远端哈希"
#: 随即报 ``FW_SHA256_MISMATCH``（期望 = CPLD Manifest 的哈希，实测 = 固件包的哈希）。
#: 那次报错**恰好**拦住了"把固件二进制刷进 CPLD"的不可逆错刷 —— 但拦住是运气：
#: 正确性不能建立在"两份包的哈希恰好不同"这个偶然上。
#:
#: 仍然是固定字面量而不是 Manifest 的 ``firmware.file``：§9 D1 的边界（远端文件名
#: 不受 YAML 支配）不变。
REMOTE_COMPONENT_FILE_NAMES: Final[dict[Component, str]] = {
    Component.FIRMWARE: "firmware.bin",
    Component.CPLD: "cpld.bin",
}

#: 「目标机上有没有已分发的工具」的探测哨兵。
#:
#: 不能用 ``None`` 当"还没探测过"：``None`` 同时是"探测过、确实没有"的合法结果，
#: 于是每次 ``_exec`` 都会重探一遍（一次扫描里几十次多余的 SSH 往返）。
_UNPROBED: Final[object] = object()

#: 工具探测命令的回执标记：只看退出码会被"返回 0 但什么都没干"的替身骗过，
#: 必须要求 stdout 里出现这个标记。
_TOOL_PROBE_MARK: Final[str] = "fwmanager-tool-ok"

#: 工具探测**未命中**时的回执标记。探测命令一律以 ``|| echo <本标记>`` 收尾，
#: 使退出码恒为 0 —— 于是"这台机器上没装 sas4ircu"不会在界面上渲染成
#: 「⚠ 失败原因：命令以退出码 1 结束」。
#:
#: 为什么必须从**命令层**解决而不是展示层过滤：日志页/事件流的"失败"判据是
#: ``return_code != 0``（见 ``gui/main.py::_failure_reason_lines``），而这条探测
#: 在"没装工具"时**本来就该是非零退出**。展示层只能靠命令文本做启发式判断
#: （``test -x`` / ``command -v``），一改命令模板就失效；把标记写进命令里，
#: 判据就跟着命令一起走，且**探到没探到**这件事在日志里仍然一目了然。
_TOOL_PROBE_MISSING: Final[str] = "fwmanager-tool-missing"

#: 展示层用的公开别名（``gui/main.py`` 据此把"探测未命中"渲染成「未安装」而不是
#: 「成功」——见 :data:`_TOOL_PROBE_MISSING` 里"为什么必须从命令层解决"那段）。
TOOL_PROBE_MISSING: Final[str] = _TOOL_PROBE_MISSING

#: 判断命令里是否**把某个工具当可执行名**用到。
#: 词边界而非子串：``storcli64.bak`` / ``notstorcli64`` 不该被改写。
#: ``\./`` 允许在内 —— 厂商标称用 ``./ps3cli`` 调用，那也是"裸名"的一种，
#: 必须被识别出来才能改写（否则整条命令会被原样放行、到目标机上找不到文件）。
_TOOL_TOKEN_TEMPLATE: Final[str] = r"(?<![\w/-])(\./)?{tool}(?![\w.-])"


@dataclass(frozen=True, slots=True)
class AdapterCapabilities:
    """Adapter 能力声明，必须与 Manifest 的 ``rollback.*`` 开关语义一致（§9.4）。"""

    supports_dump_firmware: bool = False
    supports_dual_image: bool = False
    supports_backup_bank_rollback: bool = False
    requires_reboot_for_activation: bool = False


@dataclass(slots=True)
class AdapterContext:
    """一次任务执行期的适配器上下文（**非配置**，仅承载执行期绑定）。

    为什么需要它：Adapter 需要在远端工作目录、主控备份目录两处落产物，而这两处的路径
    分别由 ``Layout``（主控布局，唯一的路径权威，§18 第 6 条）与 ``job_id`` / ``task_id``
    决定。**禁止**把 ``job_id`` / ``task_id`` / ``layout`` 塞进 Adapter 的构造参数或
    Manifest（前者使 Adapter 无法复用，后者属注入面）。因此改为"每次任务执行前绑定一次"
    的可变上下文：

    * :attr:`layout` —— 主控产物布局（``None`` 表示本 Adapter 未绑定主控目录，
      :meth:`DeviceAdapter.backup` 等需要落盘的步骤应返回 ``BACKUP_FAILED`` 而非静默跳过）；
    * :attr:`job_id` / :attr:`task_id` —— 本次任务标识，**只用于路径拼接**，
      绝不参与设备身份、主键或目录键的推导（§8 R1）；
    * :attr:`remote_work_dir` —— 由 ``Layout.remote_work_dir()`` 生成的**白名单根**，
      上传路径一律落在其下，不接受任何来自 Manifest 的自由路径。
    """

    layout: Layout | None = None
    job_id: str | None = None
    task_id: str | None = None
    remote_work_dir: str | None = None
    #: 本设备原始版本快照目录（回滚转储镜像的落地位置）。
    backup_dir: Path | None = None
    #: 产品配置表（``config/products.yaml``）为本设备型号登记的 flash 命令模板。
    #:
    #: 由 Core 在任务开始前按型号查表代入（查不到 / 不合法就是 ``None``）；
    #: :meth:`DeviceAdapter.flash_command_template` 还会再自证一遍才真用。
    #: 它不是"自由路径"：只有命令模板这一个字段能从配置表进来，
    #: 远端目录、固件路径、超时等仍全部由代码与 Layout 决定。
    flash_command: str | None = None
    #: 同上，但用于 **CPLD 组件**（products.yaml 的 cpld_upgrade_command）。
    #:
    #: 与 flash_command 完全同构、同样只此一个字段能进来：留空即用 Adapter 内置的
    #: CPLD 模板（ps3cli /cx download cpld file=…，实据取自仓内 ps3cli 的 help）。
    cpld_flash_command: str | None = None

    def bind(self, **changes: Any) -> AdapterContext:
        """返回带指定字段更新的新上下文（不就地修改，便于按设备分叉）。"""
        data = {
            "layout": self.layout,
            "job_id": self.job_id,
            "task_id": self.task_id,
            "remote_work_dir": self.remote_work_dir,
            "backup_dir": self.backup_dir,
            "flash_command": self.flash_command,
            "cpld_flash_command": self.cpld_flash_command,
        }
        data.update(changes)
        return AdapterContext(**data)

    @classmethod
    def build(
        cls,
        *,
        layout: Layout | None,
        job_id: str | None,
        task_id: str | None,
    ) -> AdapterContext:
        """由主控布局推导远端工作目录，避免调用方各自拼路径。"""
        remote = None
        if layout is not None and job_id and task_id:
            remote = layout.remote_work_dir(job_id, task_id)
        return cls(
            layout=layout,
            job_id=job_id or None,
            task_id=task_id or None,
            remote_work_dir=remote,
        )


class DeviceAdapter(ABC):
    """所有厂商适配器的抽象基类。Core 只编排流程，不写任何厂商硬编码命令（§6）。"""

    #: 注册键（Manifest 的 ``adapter:`` 字段取此值，见 adapters/registry.py）。
    name: str = ""
    #: 本 Adapter 接管的设备类型（§8 DeviceType 值）。
    supported_device_types: tuple[str, ...] = ()
    #: **本 Adapter 唯一使用的厂商 CLI**（如 ``storcli64``）；命令模板本身仍在本类代码内。
    #:
    #: **每个 Adapter 恰好一个工具**，且它必须出现在 ``config/products.yaml`` 的某个
    #: ``tool:`` 里 —— 有测试（``tests/test_tool_authority.py``）逐类核对这条不变量。
    #: 理由：``(tool, device_type)`` 就是"选哪个实现"的键
    #: （见 :func:`~firmware_manager.adapters.families.resolve_adapter_name`），
    #: 所以"本类用什么工具"与"产品表声明了什么"本就是同一件事，不需要运行时探测。
    #: 曾经允许一个 Adapter 声明多个**可替代**工具、按目标机实际装了的那个二选一 ——
    #: 后果是日志里出现产品表里查不到的工具名（现场只能理解为"配置写错了"），
    #: 而且会悄悄改用另一套命令模板。2026-09-27 按用户口径移除（详见
    #: ``adapters/broadcom/hba.py`` 的类 docstring）。
    tool_binary: str = ""
    #: **本 Adapter 支持刷写的组件**（组件化升级，2026-10-15）。
    #:
    #: 缺省只有固件主体 —— 没写 CPLD 命令的厂商**不允许**被选中刷 CPLD，
    #: 否则就是"选了却不刷"的静默忽略。Linkdata 覆写为 (FIRMWARE, CPLD)，
    #: 依据是仓内 ps3cli 的 help（download cpld file=<filepath>）。
    SUPPORTED_COMPONENTS: ClassVar[tuple[Component, ...]] = (Component.FIRMWARE,)

    def __init__(
        self,
        *,
        ssh: SSHManager,
        sftp: SFTPManager,
        executor: RemoteExecutor,
        settings: Settings | None = None,
        context: AdapterContext | None = None,
    ) -> None:
        self._ssh = ssh
        self._sftp = sftp
        self._executor = executor
        #: 全局设置（超时 / 轮询间隔的唯一来源，§15.3）。缺省时从 transport 侧取同一实例，
        #: 保证 Adapter 与 Executor 使用同一份超时契约，不会各算各的。
        self._settings = settings if settings is not None else getattr(executor, "_settings", None)
        #: 执行期上下文（layout / job_id / task_id / 远端工作目录）。
        self._context = context if context is not None else AdapterContext()
        #: 目标机上"已分发的工具目录"的探测结果缓存（``_UNPROBED`` = 还没探过）。
        self._tool_dir_state: object = _UNPROBED
        #: 每个工具名"在不在 PATH 里"的探测结果缓存（见 :meth:`tool_on_path`）。
        #:
        #: 为什么要缓存：一次扫描里同一个工具名会被问好几次 ——
        #: :meth:`detect` 问一遍、:meth:`_override_candidates` 自证产品表命令时又问一遍、
        #: :meth:`_remote_tool_dir` 探分发目录时再问一遍。每次都是一次真的
        #: SSH 往返（现场一台机器 × 多个 Adapter，叠加起来就是日志里那一长串
        #: ``command -v xxx``），而"这台机器上有没有这个工具"在一次会话内不会变。
        self._tool_probe_cache: dict[str, bool] = {}
        #: 执行期实测设备（发现之后由 Core 回填；未发现时为 ``None``）。
        self._live_device: object | None = None
        #: **发现期（扫描）模式**：为真时 :meth:`_exec` 用短超时（``timeout.discovery_timeout``）
        #: 而不是 §17 那个给刷写留的 ``command_timeout``（1800s）。
        #:
        #: 由 :meth:`set_discovery_mode` 打开 —— 目前唯一的调用方是
        #: :class:`~firmware_manager.core.discovery.engine.DiscoveryEngine`（它构造的
        #: Adapter 只用于 ``detect`` / ``discover`` 这两件只读的事，用完即弃）。
        #: 执行期的 Adapter 由 ``runner`` 另起，**不会**带这个标志。
        self._discovery_mode: bool = False
        #: 主机级只读探测缓存（见 :mod:`firmware_manager.adapters.host_probe`）。
        #: 未注入时为 ``None`` → 各探测点回落到"自己发命令"的老路径（行为与从前逐字一致）。
        self._host_probe: object | None = None

    # ==================================================================
    # 执行期上下文（由 Core 在任务开始前绑定）
    # ==================================================================
    def bind_context(self, context: AdapterContext) -> None:
        """绑定本次任务的执行期上下文（``layout`` / ``job_id`` / ``task_id``）。

        Core 在每个设备任务开始前调用一次；Adapter 不自行推导 job/task 标识（§8 R1）。
        """
        self._context = context

    @property
    def context(self) -> AdapterContext:
        return self._context

    # ==================================================================
    # 共享执行 / 路径 / 校验工具（所有厂商 Adapter 复用；子类不必各写一套）
    # ==================================================================
    def _exec(self, command: str, *, timeout: int | None = None) -> CommandResult:
        """短命令执行包装：统一走 :class:`RemoteExecutor`，返回 :class:`CommandResult`。

        **不抛异常**：执行失败也返回带 ``error_code`` 的结果，由调用方按 §19.3 判定。

        ``timeout`` 缺省时按阶段取默认值（见 :meth:`_default_exec_timeout`）：
        **发现期用短超时**，执行期回落到 §17 的 ``command_timeout``。
        """
        command = self.with_tool_path(command)
        try:
            return self._executor.run(command, timeout=self._resolve_exec_timeout(timeout))
        except Exception as exc:
            from ..transport.executor import CommandResult as _CommandResult

            return _CommandResult(
                command=command,
                return_code=None,
                stderr=str(exc)[:500],
                error_code=ErrorCode.SSH_DISCONNECTED,
            )

    def _resolve_exec_timeout(self, timeout: int | None) -> int | None:
        """把 ``timeout=None`` 解析成本阶段该用的默认值。

        ``None`` 会被 :class:`~firmware_manager.transport.executor.RemoteExecutor`
        理解成 ``settings.timeout.command_timeout``（1800s）—— 那是给刷写留的量级，
        套在只读的发现命令上就是"一个挂住的厂商 CLI 让整次扫描干等 30 分钟"。
        """
        if timeout is not None:
            return timeout
        if self._discovery_mode:
            return self._discovery_timeout()
        return None

    def _discovery_timeout(self) -> int:
        """发现期单条命令的上限（``timeout.discovery_timeout``，默认 60s）。"""
        settings = self._settings
        configured = getattr(getattr(settings, "timeout", None), "discovery_timeout", None)
        try:
            return int(configured) if configured else DEFAULT_DISCOVERY_TIMEOUT_SECONDS
        except (TypeError, ValueError):  # pragma: no cover - 配置层已校验为正整数
            return DEFAULT_DISCOVERY_TIMEOUT_SECONDS

    def set_discovery_mode(self, enabled: bool = True) -> None:
        """标记/取消"本次使用属发现期"（由 :class:`DiscoveryEngine` 调用）。

        **为什么用标志而不是让每个调用点显式传超时**：发现期的 ``_exec`` 调用点散落在
        各 Adapter 的 ``detect`` / ``discover`` / 解析助手内部（十几个地方），
        逐个传参既容易漏、又会让"这是发现期"这个事实散成十几份。
        标志只在 Adapter 构造之后、``detect`` 之前由引擎置一次，作用域清晰。
        """
        self._discovery_mode = bool(enabled)

    def bind_host_probe(self, probe: object) -> None:
        """注入**主机级只读探测缓存**（同一台机器、同一次发现内共享）。

        没有它时每个 Adapter 各探一次"工具在不在""启动盘是哪些 BDF"——
        一次全量扫描里同一个问题会被问 8 遍（见 :mod:`firmware_manager.adapters.host_probe`）。
        传 ``None`` 等价于"不注入"，各探测点回落到自己发命令的老路径。
        """
        self._host_probe = probe

    # ------------------------------------------------------------------ #
    # 厂商工具的定位（「固件及工具传送」送过去之后要能真用上）
    # ------------------------------------------------------------------ #
    def _remote_tool_dir(self) -> str | None:
        """目标机上**已分发的工具目录**（``execution.distribute_dir``），没有则 ``None``。

        **为什么必须有这一步**：``storcli64`` / ``sas4ircu`` / ``ps3cli`` 这些厂商 CLI
        默认装在目标机的 ``PATH`` 里；但现场更常见的是"目标机干干净净" —— 于是
        「固件及工具传送」把工具送到 ``/tmp/fwmanager/dist``，而 ``PATH`` 里没有它，
        扫描依旧逐个 Adapter 报 ``TOOL_MISSING``（界面上的表现就是
        "主机可达，但全部 Adapter 发现失败"、"设备页一台都没有"）。
        工具明明已经送过去了却用不上，是纯实现缺陷，不是配置问题。

        探测一次后缓存（每个 Adapter 实例一次 SSH 往返）。探测走 ``self._executor.run``
        **直连**，不经过 :meth:`_exec`，避免自我递归。

        **注入了主机级探测缓存时不再自己发命令**：同一次发现里 8 个 Adapter 问的是
        "分发目录里有没有我这一个工具"，合并成一条命令一次问完（见
        :mod:`firmware_manager.adapters.host_probe`）。缓存答不上来时回落到本方法的老路径。
        """
        if self._tool_dir_state is not _UNPROBED:
            return self._tool_dir_state  # type: ignore[return-value]
        self._tool_dir_state = None
        directory = self._distribute_dir()
        candidates = self.tool_binaries()
        if not directory or not candidates:
            return None
        known = self._known_tool_locations(candidates)
        if known is not None:
            # 每个候选工具的"在不在分发目录里"都已知 → 不必再发任何命令。
            if any(item.in_dist_dir for item in known):
                self._tool_dir_state = directory
            return self._tool_dir_state  # type: ignore[return-value]
        # 候选工具逐个探测：只要任意一个在分发目录里，这个目录就要进 PATH ——
        # 否则"传了 storcli64、命令用 storcli64，但主工具名是 sas4ircu"时前缀不会被加上。
        for candidate in candidates:
            probe_path = f"{directory.rstrip('/')}/{candidate}"
            try:
                probe = self._executor.run(
                    _tool_probe_command(
                        f"test -x {shlex.quote(probe_path)} && echo {_TOOL_PROBE_MARK}"
                    ),
                    # 纯 shell 内建 + test，正常毫秒级；不给短超时就会继承 §17 的 1800s。
                    timeout=DEFAULT_TOOL_PROBE_TIMEOUT_SECONDS,
                )
            except Exception:
                return None
            if _probe_echoed(probe, _TOOL_PROBE_MARK):
                self._tool_dir_state = directory
                break
        return self._tool_dir_state  # type: ignore[return-value]

    def _distribute_dir(self) -> str | None:
        """配置里的目标机分发目录（``execution.distribute_dir``），空则 ``None``。"""
        settings = self._settings
        if settings is None:
            return None
        directory = str(
            getattr(getattr(settings, "execution", None), "distribute_dir", "") or ""
        ).strip()
        return directory or None

    def _known_tool_locations(self, candidates: tuple[str, ...]):
        """从主机级探测缓存取这批工具的定位结论；**有一个未知就返回 ``None``**。

        返回 ``None`` 表示"答不上来"，调用方必须回落自己发命令 —— 宁可多一次往返，
        也不能把"没探过"当成"不存在"（那会让已分发的工具被当成没传，设备一台都扫不出来）。
        """
        probe = self._host_probe
        if probe is None or not candidates:
            return None
        locate = getattr(probe, "locate", None)
        if locate is None:  # pragma: no cover - 注入方契约违约
            return None
        locations = []
        for name in candidates:
            item = locate(name)
            if item is None or not getattr(item, "known", False):
                return None
            locations.append(item)
        return locations

    def with_tool_path(self, command: str) -> str:
        """命令里用到本 Adapter 的裸工具名时，把它**钉到已分发的工具目录**上。

        三条"原样返回"的情形，缺一不可：

        * 命令压根没提到本工具（``lspci`` / ``lsblk`` / 读文件）—— 不该被改写；
        * 目标机上没有已分发的工具 —— 退回"目标机自己装好并在 ``PATH`` 里"的老路；
        * 命令里已经带了这个目录 —— 重试/幂等安全，不重复叠加。

        改写结果形如 ``cd /tmp/fwmanager/dist && /tmp/fwmanager/dist/ps3cli /c0 show``：
        裸名换成绝对路径，再补一句 ``cd``。为什么两层都上、以及为什么 ``cd``
        必须在改写之后，见 :func:`_rewrite_tool_invocations` 上方的说明。
        """
        directory = self._remote_tool_dir()
        candidates = self.tool_binaries()
        if not directory or not candidates:
            return command
        if directory in command:
            return command
        if not any(_mentions_tool(command, name) for name in candidates):
            return command
        # 先把命令里的**裸工具名**改写成分发目录下的**绝对路径**，再补一句 cd 兜底。
        #
        # 两层一起上，是因为单靠任一层都有缺口：
        #
        # * 厂商标称的调用方式是"进到工具所在目录、用 ``./ps3cli`` 跑"。
        #   只加 ``export PATH`` 时，``./ps3cli`` 找的是**当前目录**，与 PATH 无关 ——
        #   命令一旦这么写就会报 command not found。
        # * 命令末尾还有 ``> log、& 后台`` 这类重定向/分隔符，追加 ``cd`` 塞不进同一条
        #   简单命令里（那会变成"重定向的目标目录"，语义完全跑偏），所以改写之后
        #   **前面**再补 ``cd <目录> &&``，让整条命令都落在工具目录里。
        #
        # ``cd`` 必须放在改写之后：它只负责把"当前目录"摆对（给 ``./ps3cli`` 那种写法
        # 兜底），本身不带路径，所以任何工作目录下都安全。``export PATH`` 的层数由
        # 幂等判定保证只有一层（见 ``if directory in command``）。
        rewritten = _rewrite_tool_invocations(command, candidates, directory)
        return f"cd {shlex.quote(directory)} && {rewritten}"

    def tool_binaries(self) -> tuple[str, ...]:
        """本 Adapter 使用的工具名（**恒为一个**，见 :attr:`tool_binary`）。

        保留元组形态而不是直接给字符串：调用方（``_remote_tool_dir`` /
        ``with_tool_path``）要按"命令里提到了本工具吗"逐个比对，集合式处理更不容易写错。
        """
        return (self.tool_binary,) if self.tool_binary else ()

    def tool_on_path(self, name: str) -> bool:
        """目标机上该可执行文件是否可用（**只读探测**）。

        走 :meth:`_exec` 因此已分发目录也算"有"；调用方负责避免递归。

        命令带 ``|| echo <未命中标记>`` 收尾（见 :data:`_TOOL_PROBE_MISSING`）：
        探测未命中是**预期结果**，不该以非零退出码出现在现场日志里。

        结果按**工具名**缓存：一次会话里同一个名字只探一次（见
        :attr:`_tool_probe_cache` 的说明）。

        注入了主机级探测缓存时，这里**一次往返都不用花** —— 那条合并命令已经同时问过
        "在不在 PATH"与"在不在分发目录"（见 :mod:`firmware_manager.adapters.host_probe`）。
        """
        cached = self._tool_probe_cache.get(name)
        if cached is not None:
            return cached
        known = self._known_tool_locations((name,))
        if known is not None:
            item = known[0]
            # "已分发目录里也算有" —— 与下面那条 `command -v` 经 `with_tool_path()`
            # 改写后的语义一致（改写会把裸名换成分发目录下的绝对路径）。
            resolved = bool(item.on_path or item.in_dist_dir)
            self._tool_probe_cache[name] = resolved
            return resolved
        result = self._exec(
            _tool_probe_command(f"command -v {shlex.quote(name)}"),
            timeout=DEFAULT_TOOL_PROBE_TIMEOUT_SECONDS,
        )
        resolved = _probe_resolved(result)
        self._tool_probe_cache[name] = resolved
        return resolved

    def _tool_version_result(self, command: str) -> CommandResult:
        """跑本 Adapter 的**工具版本命令**（``<tool> -v``）—— 按工具名跨 Adapter 缓存。

        同一个工具会被多个 Adapter 共用：``storcli64`` 被 Broadcom 的 RAID 与 HBA 共用、
        ``ps3cli`` 被 Linkdata 的 RAID / HBA / Switch 共用。而"这台机器上这个工具的版本"
        只有一个答案 —— 没有缓存时同一条 ``<tool> -v`` 一次发现里最多被跑 3 遍。

        工具**已知不存在**时直接返回一条合成的失败结果，**一次往返都不花**（见
        :func:`_missing_tool_result`）；形状与真实失败一致，所以各 ``detect()``
        不需要为它加特例，原样走"工具缺失"分支。
        """
        probe = self._host_probe
        cache = getattr(probe, "tool_version", None)
        tool = self.tool_binary
        if cache is None or not tool:
            return self._exec(command)
        cached = cache(tool, lambda: self._exec(command))
        if cached is None:
            return _missing_tool_result(tool, command)
        return cached

    # ==================================================================
    # 启动盘反查（**主机属性**，与厂商无关 —— 实现只有这一份）
    # ==================================================================
    def _boot_device_bdfs(self) -> set[str]:
        """``lsblk`` 反查启动盘控制器的 BDF；采集失败返回空集（``is_boot_device`` 置 unknown）。

        **为什么上移到基类**：这个答案只取决于"这台机器从哪块盘启动"，与是哪家厂商的卡
        毫无关系。此前 ``broadcom/raid`` / ``broadcom/hba`` / ``linkdata/raid`` /
        ``raid_common`` 各抄了一份（四份逐字相同），于是一台同时插了 RAID 与 HBA 的机器
        会把同一条 ``lsblk`` 跑 2~4 遍。现在只有这一份。

        注入了主机级探测缓存时，全机只跑一次（见
        :mod:`firmware_manager.adapters.host_probe`）；缓存答不上来才自己发命令。
        """
        probe = self._host_probe
        if probe is not None:
            cached = getattr(probe, "boot_device_bdfs", None)
            if cached is not None:
                found = cached()
                if found is not None:
                    return set(found)
        result = self._exec(_BOOT_DEVICE_BDFS_COMMAND)
        if not result.is_success:
            return set()
        return _parse_bdf_tokens(result.stdout)

    def _ssh_prefix(self) -> str:
        """提权前缀（``"sudo -n "`` 或空串）—— 命令拼装的唯一来源，禁止各 Adapter 硬编码。"""
        try:
            prefix = self._ssh.privilege_prefix()
        except Exception:
            return ""
        return f"{prefix} " if prefix else ""

    def _remote_task_dir(self) -> str | None:
        """本次任务的远端工作目录（白名单根），未绑定上下文时返回 ``None``。"""
        if self._context.remote_work_dir:
            return self._context.remote_work_dir
        layout = self._context.layout
        job_id = self._context.job_id
        task_id = self._context.task_id
        if layout is None or not job_id or not task_id:
            return None
        return layout.remote_work_dir(job_id, task_id)

    def _ensure_remote_task_dir(self) -> AdapterResult:
        """确保本次任务的远端工作目录**已经存在**，返回可用性结论。

        **为什么需要它**：``_remote_task_dir()`` 指向 ``<work_dir>/<job>/<task_id>/``，
        而它此前**唯一**的创建点是 :meth:`_upload_firmware`（UPLOAD 阶段）。固件**转储**
        发生在 BACKUP 阶段 —— 比上传更早 —— 于是转储命令里的目标路径必然落在
        "还不存在的目录"上，厂商工具直接报 ``Directory does not exist``
        （V1.23 现场：JOB-20260930T031548，`ps3cli /c0 upload fw file=…` 退出码 1）。

        这条失败曾经是**静默**的：转储失败被降级成 ``not_supported``，备份照常成功、
        Job 照常跑完，于是"运行固件镜像"这一项现场快照**从来没有拿到过**。
        所以这里把"建目录"提前到写之前，而不是继续依赖上传阶段顺带创建。

        ``ensure_remote_dir`` 专门放行"把白名单根本身建出来"（见 ``transport/sftp.py``），
        故先设根再建根；根由 :class:`~firmware_manager.paths.Layout` 生成，
        不是 Manifest 自由路径（§18 第 6 条）。
        """
        remote_dir = self._remote_task_dir()
        if remote_dir is None:
            return AdapterResult.blocked(
                ErrorCode.UPLOAD_VERIFY_FAILED,
                "未绑定远端工作目录（job_id/task_id 缺失），禁止在无白名单根下写远端文件",
            )
        self._sftp.set_whitelist_root(remote_dir)
        return self._sftp.ensure_remote_dir(remote_dir)

    def reset_controller_snapshot(self) -> None:
        """丢弃 Adapter 内部缓存的"控制器明细"快照（默认实现 = 无缓存，no-op）。

        有缓存的 Adapter（``linkdata/raid.py`` / ``broadcom/raid.py``）在这里清空。
        由 ``TaskRunner._upgrade`` 在**进入刷写前校验窗口的那一刻**调用一次，目的是让
        该窗口内的两次只读校验（cIndex 复校 + 型号复核）共用**一条** ``show all``，
        而**不是**去复用发现期 / 预检期读到的那一份。

        为什么必须清：cIndex 复校的全部意义就是"把两个时刻的解析结果对一遍"。
        若沿用旧快照，复校就退化成"拿发现期的文本跟它自己比"，永远相等 ——
        ``CONTROLLER_INDEX_DRIFT`` 这道防线会**静默失效**，而它拦的是"命令打到别的卡上"
        这一类不可逆错误。
        """
        return

    def _remote_firmware_path(self, firmware: FirmwareManifest) -> str | None:
        """本次任务已上传的固件远端路径（由 :meth:`_upload_firmware` 登记）。

        未登记即返回 ``None`` —— 严格禁止"猜一个路径就去 flash"（§18 第 3 条）。
        """
        remote_dir = self._remote_task_dir()
        if remote_dir is None:
            return None
        name = self._uploaded_firmware_name(firmware)
        return f"{remote_dir}/{name}"

    # ---- 同主机固件复用（跨 task 目录，避开重复 SFTP）----------------
    def reuse_candidates(self, firmware: FirmwareManifest) -> tuple[str, ...]:
        """本机可能已有同一份固件的**远端路径候选**（无则空元组）。

        由 Core 注入（见 ``TaskRunner._reuse_candidates``）：它知道本主机此前把哪个
        ``task_id`` 目录传过这份固件。Adapter 侧只负责"拿候选去实测"，不猜路径。
        """
        return ()

    def _try_reuse_remote_firmware(
        self, firmware: FirmwareManifest, remote_dir: str
    ) -> AdapterResult | None:
        """把候选路径上的同哈希固件远端 ``cp`` 到本 task 目录；不可用时返回 ``None``。

        **必须实测哈希**：目标机上的文件可能已被清理 / 改写（``/tmp`` 是共享目录），
        只按"我们传过"就跳过上传，等于拿一份来路不明的镜像去刷。实测不符一律回退
        到正常 SFTP 上传（多花几十秒，换"刷的一定是仓库里那份"）。
        """
        target = f"{remote_dir}/{self._uploaded_firmware_name(firmware)}"
        expected = firmware.firmware.sha256
        candidates = self.reuse_candidates(firmware)
        if not candidates:
            return None
        # 复用要跨 task 目录，而白名单根此时是**本 task 目录** —— 先把根放宽到
        # **Job 级**（仍是主控生成的路径，见 ``Layout.remote_job_dir``），
        # 否则候选必然被判越界、复用永远不成立。
        job_root = self._remote_job_root()
        if job_root is not None:
            self._sftp.set_whitelist_root(job_root)
        try:
            for source in candidates:
                if not source or source == target:
                    continue
                if not self._sftp.is_whitelisted(source):
                    # 候选不在白名单内 → 不碰（§18 第 6 条：路径必须由主控生成）。
                    continue
                verified = self._verify_remote_sha256(source, expected)
                if verified is not None:
                    continue  # 读不到 / 哈希不符 → 换下一个候选
                copied = self._sftp.copy_remote(source, target)
                if not copied.is_success:
                    return None  # 复制失败 → 回退到正常上传
                after = self._verify_remote_sha256(target, expected)
                if after is not None:
                    return None
                self._emit_reuse_note(source, target)
                return AdapterResult.ok(
                    message=f"同主机已传过同一份固件，远端复用（{source} → {target}）",
                    payload={"remote_firmware": target, "reused_from": source},
                )
            return None
        finally:
            # 换回 task 级根：后面的上传仍必须严格落在本 task 目录之内。
            self._sftp.set_whitelist_root(remote_dir)

    def _remote_job_root(self) -> str | None:
        """本 Job 的远端根（复用时的白名单根）；Layout 不可用时返回 ``None``。"""
        layout = self._context.layout
        job_id = self._context.job_id
        if layout is None or not job_id:
            return None
        remote_dir = self._remote_task_dir()
        if remote_dir is None:
            return None
        # task 目录 = <job_root>/<task_id>，剥掉最后一段即 job 根。
        return remote_dir.rsplit("/", 1)[0]

    def _emit_reuse_note(self, source: str, target: str) -> None:
        """把复用留痕写进远端命令记录（现场要能解释"这台为什么只传了一次"）。"""
        note = getattr(self, "_note_reuse", None)
        if callable(note):
            note(source, target)

    def _uploaded_firmware_name(self, firmware: FirmwareManifest) -> str:
        """远端固件文件名：按**组件**取固定字面量（见 :data:`REMOTE_COMPONENT_FILE_NAMES`）。

        同升时一个 Task 有两份包，文件名必须能区分开 —— 共用一个名字会让后传的那份
        覆盖先传的：轻则 flash 前复校误报 ``FW_SHA256_MISMATCH``，重则把固件二进制
        刷进 CPLD（2026-10-16 真机）。名字仍取自受控枚举，不是 Manifest 的自由路径。
        """
        name = REMOTE_COMPONENT_FILE_NAMES.get(firmware.component)
        if name is not None:
            return name
        # 未登记的组件（未来新增维度）也必须得到一个**确定且互不相同**的名字，
        # 否则两个新组件又会退回"共用文件名"的老路。
        return f"{firmware.component.value}.bin"

    def _upload_firmware(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """上传固件（及必要工具副本）到远端白名单目录，返回 ``AdapterResult``。

        * 上传后由 :class:`SFTPManager` 在**远端重算** SHA256 比对（§18 第 3 条）；
        * 同时把仓库声明的备用镜像（若有）上传为 :data:`REMOTE_ROLLBACK_FILE_NAME`
          （常量名保留；回滚功能已停用，此处只为兼容既有产物与去重键）；
        * 固件文件缺失 → ``FW_MISSING``；哈希不符 → ``UPLOAD_VERIFY_FAILED``。
        """

        remote_dir = self._remote_task_dir()
        if remote_dir is None:
            return AdapterResult.blocked(
                ErrorCode.UPLOAD_VERIFY_FAILED,
                "未绑定远端工作目录（job_id/task_id 缺失），禁止无白名单根地上传",
            )
        local = self._local_firmware_path(firmware)
        if local is None:
            return AdapterResult.failed(
                ErrorCode.FW_MISSING,
                f"仓库固件文件不存在或路径不可解析：{firmware.firmware.file}"
                f"（Manifest {firmware.id}）",
            )
        # 白名单根就是本次任务的远端目录（含 job/task 两级），所以"建这个目录本身"
        # 由 :meth:`SFTPManager.ensure_remote_dir` 单独放行；随后的文件上传仍必须
        # 严格落在该目录之内（§18 第 6 条）。
        self._sftp.set_whitelist_root(remote_dir)
        prepared = self._sftp.ensure_remote_dir(remote_dir)
        if not prepared.is_success:
            return AdapterResult.failed(
                ErrorCode.UPLOAD_VERIFY_FAILED, f"远端工作目录创建失败：{prepared.message}"
            )
        # 同主机复用：同一份镜像已经送到这台机器的**另一个 task 目录**时，直接远端
        # ``cp`` 过来而不是再走一次 SFTP。命中判据是"源文件实测哈希 == 期望哈希"
        # （由调用方经 ``reuse_candidates`` 给出，见 ``_preupload_reuse_candidates``）——
        # 不靠"我们说它传过"这种记忆，因为目标机侧的文件可能已被清理或改写。
        reused = self._try_reuse_remote_firmware(firmware, remote_dir)
        if reused is not None:
            return reused
        uploaded = self._sftp.upload(
            local,
            f"{remote_dir}/{self._uploaded_firmware_name(firmware)}",
            expected_sha256=firmware.firmware.sha256,
        )
        if not uploaded.is_success:
            return uploaded

        return AdapterResult.ok(
            message=f"固件已上传并远端复校 SHA256（{self._uploaded_firmware_name(firmware)}）",
            payload={"remote_firmware": f"{remote_dir}/{self._uploaded_firmware_name(firmware)}"},
        )

    # ---- 主控侧文件解析（路径权威是 FirmwareRepository，此处只做兜底）----
    def _local_firmware_path(self, firmware: FirmwareManifest) -> Path | None:
        """解析待上传固件的**主控侧绝对路径**。

        ``FirmwareSpec`` 的 ``file`` 是**相对仓库根的 POSIX 相对路径**（§10.2），
        并非可直接打开的本地路径。生产链路由 ``FirmwareRepository.locate()`` 解析并注入
        （它内含"不得越出仓库根"的路径穿越防护）。此处的兜底逻辑只为让
        Manifest 自带绝对路径或同目录相对路径的场景可用：

        * 绝对路径 → 直接校验存在性；
        * 相对路径 → 以 ``manifest.source_path`` 所在目录为基准解析；
        * 无 ``source_path`` 且为相对路径 → 不猜（返回 ``None``，由 Core 报 ``FW_MISSING``）。
        """
        if not firmware.firmware.file:
            return None
        candidate = Path(firmware.firmware.file)
        if candidate.is_absolute():
            return candidate if candidate.is_file() else None
        if not firmware.source_path:
            return None
        resolved = Path(firmware.source_path).parent / candidate
        return resolved if resolved.is_file() else None

    def _verify_remote_sha256(self, remote_path: str, expected: str) -> AdapterResult | None:
        """flash 前复校远端哈希（防目标机侧被改写，§18 第 3 条）。

        返回 ``None`` 表示**通过**；否则返回应直接上抛的 ``AdapterResult``。
        """
        actual = self._sftp.remote_sha256(remote_path)
        if actual is None:
            return AdapterResult.failed(
                ErrorCode.FW_SHA256_MISMATCH, f"无法读取远端文件哈希：{remote_path}"
            )
        if expected and actual.lower() != expected.lower():
            return AdapterResult.failed(
                ErrorCode.FW_SHA256_MISMATCH,
                f"远端固件哈希不符：期望 {expected}，实测 {actual}",
            )
        return None

    def _override_candidates(self) -> tuple[str, ...]:
        """配置表命令的**可执行名白名单** = 本 Adapter 唯一使用的那个工具。

        判据是"命令必须以本类声明的工具开头"，于是产品表里写成别家 CLI
        （例如在 Broadcom HBA 那一行写 ``ps3cli …``）会被当场拒绝并给出理由，
        而不是到目标机上报 ``command not found`` —— 那一刻固件已上传、锁已拿到、
        设备正处在刷写窗口里。

        曾经这是个可覆写的钩子（``BroadcomHBAAdapter`` 覆写成"本机实际在用的那一个"），
        因为那时一个 Adapter 能驱动两个工具。**每个 Adapter 只有一个工具之后，
        覆写就没有意义了**，钩子保留为单点扩展位。
        """
        return self.tool_binaries()

    def _flash_override(
        self, *, component: Component = Component.FIRMWARE
    ) -> tuple[str | None, str | None]:
        """把配置表命令过三道自证，返回 ``(可用的模板, 拒绝理由)``（至多一个非空）。

        **为什么不直接信任配置表**：这张表是人工编辑的，填错一个工具名（``ps3icl``）
        或把别家卡的命令扫进来，症状是"目标机上报 command not found"——
        而那一刻固件已上传、锁已拿到、设备正处在刷写窗口里。因此：

        1. 可执行名必须是**本 Adapter 实际在用的工具**（:meth:`_override_candidates`）；
        2. 占位符只能是 ``{c_index}`` / ``{remote_fw}``（否则 ``.format()`` 会 KeyError）；
        3. 必须含 ``{remote_fw}``（不知道刷哪个文件的命令不能执行）。

        两道公开入口 :meth:`flash_command_template` 与 :meth:`flash_command_rejected`
        共用本方法，保证"用了什么"与"为何不用"永远不会算出两套结论。
        """
        declared = (
            self._context.cpld_flash_command
            if component is Component.CPLD
            else self._context.flash_command
        )
        template = str(declared or "").strip()
        if not template:
            return None, None
        program = command_program(template)
        if program is None:
            return None, f"命令开头不是裸可执行名：{template!r}"
        candidates = self._override_candidates()
        if candidates and program not in candidates:
            return None, (
                f"可执行名 {program!r} 不是本 Adapter 的工具（候选：{', '.join(candidates)}）"
            )
        names = command_placeholders(template)
        unknown = sorted(names - SUPPORTED_COMMAND_PLACEHOLDERS)
        if unknown:
            return None, f"含本工具不认的占位符 {unknown}"
        if "remote_fw" not in names:
            return None, "缺少 {remote_fw} 占位符（不知道该刷哪个文件）"
        return template, None

    def flash_command_template(
        self, default: str, *, component: Component = Component.FIRMWARE
    ) -> str:
        """本次 flash 用哪个命令模板：产品配置表的 ``upgrade_command`` 优先，否则内置模板。"""
        template, _ = self._flash_override(component=component)
        return template or default

    def flash_command_rejected(self, *, component: Component = Component.FIRMWARE) -> str | None:
        """配置表命令**没被采用**时的理由（``None`` = 没提供或已采用）—— 供 Core 告警。

        静默退回内置模板是最坑的失败方式：用户会在产品表里改了命令（如把 ``activate``
        改成 ``ResetNow``）而现场照旧跑 ``activate``，事后从日志里看不出任何异常。
        """
        _, reason = self._flash_override(component=component)
        return reason

    # ------------------------------------------------------------------ #
    # 覆盖点自审（"再声明一次"型缺陷的通用护栏）
    # ------------------------------------------------------------------ #
    #: 会**真的写设备**的方法名 —— 产品表的 ``upgrade_command`` 必须在这几个方法里生效。
    #: 其余方法（``discover`` / ``verify`` / ``backup`` / 探测工具…）只读，
    #: 它们用什么命令与"刷哪个模板"无关，不能被算成绕过。
    WRITE_METHODS: ClassVar[tuple[str, ...]] = ("upgrade",)

    def audit_unoverridden_writes(self) -> tuple[str, ...]:
        """自审：写设备的方法里，有没有**绕过** :meth:`flash_command_template` 的内置模板。

        做的是源码扫描（``inspect.getsource``），因此新增一个下发点而忘了接上
        override，会在**执行前**的预检里就报出来，而不是等到现场发现"表里改的命令没生效"。

        为什么是扫源码而不是数调用点：调用点计数（``source.count(needle)``）只能钉住
        **已知的那几处**，挡不住"新写了一个 flash 方法"；而这类缺陷的真实形态正是
        "复制粘贴上一段，忘了换成 ``flash_command_template``"。

        判定范围**只限** :data:`WRITE_METHODS`：只读命令（``show all`` / 探测工具 /
        转储）本来就不该走 flash 模板，把它们算进来只会产出一堆没人看的告警，
        而没人看的告警等于没有告警。

        返回人类可读的问题列表（空 = 通过）。拿不到源码一律返回空 ——
        这是护栏不是判据，不该因为它自己出错而挡住刷写。
        """
        import inspect
        import re

        try:
            source = inspect.getsource(type(self))
        except (OSError, TypeError):  # pragma: no cover - 冻结/动态类拿不到源码
            return ()

        problems: list[str] = []
        for method, body in _method_bodies(source).items():
            if method not in self.WRITE_METHODS:
                continue
            for line in body.splitlines():
                if ".format(" not in line or "flash_command_template(" in line:
                    continue
                if re.search(r"self\._CMD_[A-Z_]+|self\._profile\(\)\.\w+", line):
                    problems.append(
                        f"{method}() 里疑似绕过 flash_command_template 的裸模板：{line.strip()}"
                        "（产品表的 upgrade_command 在这一处不会生效）"
                    )
        return tuple(problems)

    def _submit_and_poll(
        self,
        command: str,
        *,
        device: Device,
        what: str,
        stdin: str | None = None,
    ) -> AdapterResult:
        """提交-轮询模型执行长任务（§15.3）：**禁止**阻塞读，**禁止**在此重试。

        超时 → 先做设备侧真相确认（``truth_check_required``），本方法只如实上报
        ``COMMAND_TIMEOUT``，是否处置由 Core 决定（绝不自动重刷）。
        """
        remote_dir = self._remote_task_dir()
        job_id = self._context.job_id
        task_id = self._context.task_id
        if remote_dir is None or not job_id or not task_id:
            return AdapterResult.blocked(
                ErrorCode.COMMAND_FAILED, f"{what} 缺少 job_id/task_id，无法提交远端命令"
            )
        # 刷写命令同样走"已分发工具"的 PATH —— 目标机 PATH 里没有 storcli64 时，
        # 长命令与短命令必须用同一套解析口径，否则"扫描到了、刷不动"。
        command = self.with_tool_path(command)
        try:
            if stdin is None:
                pending = self._executor.submit(
                    command, job_id=job_id, task_id=task_id, remote_dir=remote_dir
                )
            else:
                pending = self._executor.submit(
                    command, job_id=job_id, task_id=task_id, remote_dir=remote_dir, stdin=stdin
                )
        except Exception as exc:
            return AdapterResult.failed(ErrorCode.COMMAND_FAILED, f"{what} 提交失败：{exc}")

        timeout = self._settings.timeout.command_timeout if self._settings is not None else 3600
        result = self._executor.poll_until_done(pending, deadline_seconds=timeout)
        raw = self._executor.tail(pending, lines=60)

        if self._executor.truth_check_required(result):
            reason = short_reason(raw)
            return AdapterResult.failed(
                ErrorCode.COMMAND_TIMEOUT,
                f"{what} 超时（{timeout}s）：须先做设备侧真相确认，禁止直接重试刷写"
                + (f"（末行输出：{reason}）" if reason else ""),
                raw=raw,
            )
        if not result.ok:
            # 把厂商 CLI 的**末行输出**就地写进 message：以前这里只报"退出码 N"，
            # 真正的报错（如 "Error: No such device"）只落在 raw 里，而分发/执行链路的
            # 展示层只读 message —— 于是现场看不到到底哪一步出错。完整输出仍在 raw 与
            # 远端事件日志里；message 只带末行，够定位且不刷屏。
            reason = short_reason(result.stderr or result.stdout or raw)
            return AdapterResult.failed(
                ErrorCode.COMMAND_FAILED,
                f"{what} 退出码 {result.return_code}（{device.device_id}）"
                + (f"：{reason}" if reason else ""),
                raw=raw,
            )
        return AdapterResult.ok(message=f"{what} 命令成功返回", raw=raw)

    @staticmethod
    def extract_with_regex(raw_output: str, pattern: re.Pattern[str] | str) -> str:
        """按 Manifest ``version.regex``（恰好 1 个捕获组）提取版本；失败返回空串。

        提取失败**不猜测**，交由 Core 判 ``VERSION_UNPARSABLE``（fail-closed，§10.2 R36）。
        """
        compiled = re.compile(pattern) if isinstance(pattern, str) else pattern
        match = compiled.search(raw_output or "")
        if not match:
            return ""
        return (match.group(1) if match.groups() else match.group(0)).strip()

    # ==================================================================
    # 定位与解析（§14 R24：打通 BDF ↔ 逻辑索引）
    # ==================================================================
    @abstractmethod
    def resolve_controller_index(self, pci_address: str) -> AdapterResult:
        """BDF → 工具逻辑索引(c0/c1) 反查。

        Preflight 与命令下发前**各调一次**，两次不一致即判
        :data:`~firmware_manager.constants.ErrorCode.CONTROLLER_INDEX_DRIFT` 并阻断。
        成功时 ``payload["controller_index"]`` 为解析到的索引（仅本次执行期使用，禁止入库作身份）。
        """
        raise NotImplementedError

    def controller_binding_of(self, pci_address: str) -> dict[str, str] | None:
        """``BDF → {controller_index, 型号, 序列号}`` 的绑定证据（**可选**实现）。

        "这台机器上有 c0/c1/c2 好几张卡，怎么确认 c1 就是我要刷的那张"——
        只有把 BDF、cIndex、型号、序列号从**同一份输出的同一个控制器块**里一起读出来，
        才能回答；只比对 cIndex 挡不住"块被认错"（多控制器机器上块一旦错位，
        cIndex 也跟着错，而两个数字自洽，看着完全正常）。

        返回 ``None`` = 本 Adapter 拿不到这份证据（不是错误）：
        它是**加强校验**，拿不到就退回 :meth:`resolve_controller_index` 那条老口径，
        绝不因为"读不到型号"而阻断整批升级（fail-closed 只针对读到的证据，不针对缺失）。
        """
        return None

    @abstractmethod
    def extract_firmware_version(self, raw_output: str) -> str:
        """统一版本提取器：Discovery / Verify / Verify-Rollback **共用同一实现**（§10.2 R36）。

        取值字段与正则来自 Manifest ``version.regex``（恰好 1 个捕获组），禁止三处各写正则。
        提取失败返回空串，由 Core 判 ``VERSION_UNPARSABLE``（fail-closed，不猜测）。
        """
        raise NotImplementedError

    @abstractmethod
    def probe_pci_presence(self, device: Device) -> bool:
        """设备是否仍在 PCI 总线上，供 ``DEVICE_LOST`` 判定（§14 关键约束 7）。"""
        raise NotImplementedError

    # ==================================================================
    # 主链路
    # ==================================================================
    @abstractmethod
    def detect(self) -> AdapterResult:
        """本厂商工具在目标机是否可用（工具存在 + 版本下限 + 权限）。"""
        raise NotImplementedError

    @abstractmethod
    def discover(self) -> AdapterResult:
        """发现设备，返回 ``payload["devices"] = list[Device 字段字典]``。

        必须同时采集 PCI 身份、``controller_index_raw`` 快照、``backup_bank_version``、
        ``is_boot_device``（§8 采集方式：块设备反查 PCI 路径，失败按 unknown）。
        """
        raise NotImplementedError

    @abstractmethod
    def preflight(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """厂商特有前置检查（阵列健康、控制器状态等）；阻断级别由 Core 依 §17.1 表格判定。"""
        raise NotImplementedError

    @abstractmethod
    def backup(self, device: Device) -> AdapterResult:
        """采集状态快照、控制器/阵列配置（``config.txt``），必要时 ``dump_firmware``。

        **转储镜像必须回收到主控** ``backup/<job>/<host_id>/<device_id>/running_fw.bin``
        并在主控侧重算 SHA256（§12 硬约束）——留在目标机 ``/tmp`` 的重启即失效。
        """
        raise NotImplementedError

    @abstractmethod
    def upload(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """SFTP 上传固件与（必要时）工具副本到 ``<remote_work_dir>/<job_id>/<task_id>/``。"""
        raise NotImplementedError

    @abstractmethod
    def upgrade(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """下发 flash 命令（提交-轮询模型，§15.3）。

        调用本方法即代表**越过 FLASH_BOUNDARY**：此后的失败按"设备已被写操作触碰"处理（约束 5）。
        必须幂等，且**禁止内部重试**。
        """
        raise NotImplementedError

    @abstractmethod
    def verify(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """升级验证：版本 + 健康 + 配置拓扑与 ``config.txt`` 三重判据（§12 / §14）。"""
        raise NotImplementedError

    # 回滚接口已于 2026-09-29 随回滚功能一并停用（实现见 git 历史 core/rollback/）。

    @abstractmethod
    def dump_firmware(self, device: Device) -> AdapterResult:
        """转储当前运行固件镜像（升级前的现场快照）；产物必须回收到主控并本地校验哈希（§18 第 4 条）。"""
        raise NotImplementedError

    # ==================================================================
    # 能力声明（§9.4）
    # ==================================================================
    def capabilities(self) -> AdapterCapabilities:
        """与 Manifest 能力开关做一致性核对的输入；子类按需覆写。"""
        return AdapterCapabilities()

    def assert_matches_manifest(self, firmware: FirmwareManifest) -> AdapterResult:
        """校验"Manifest 声明支持 ↔ Adapter 确有实现"（§9.4）。

        * 声明了 ``prefer_backup_bank`` 而本 Adapter 未实现双镜像切换 —— 属**契约违约**，
          抛 :class:`~firmware_manager.errors.ManifestSchemaError` 做 fail-fast（禁止带病进入匹配）；
        * 既无仓库备用镜像、也不支持 ``dump_firmware`` —— 返回软阻断
          ``ROLLBACK_NO_ARTIFACT``（§10.2：plan 阶段就告警，而不是等升级失败后才发现无米下锅）。
        """
        caps = self.capabilities()
        if (
            firmware.rollback.supported
            and firmware.rollback.prefer_backup_bank
            and not (caps.supports_dual_image and caps.supports_backup_bank_rollback)
        ):
            msg = (
                f"{self.name} 未实现双镜像切换能力，但 Manifest "
                f"{firmware.id} 声明 prefer_backup_bank=true（§9.4 能力与声明一一对应）"
            )
            raise ManifestSchemaError(msg)
        if firmware.rollback.firmware_file is None and not caps.supports_dump_firmware:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT,
                f"{self.name} 既无仓库备用镜像也不支持 dump_firmware："
                "该设备升级失败后无法自动恢复（§10.2 固件覆盖率）",
            )
        return AdapterResult.ok()


def _method_bodies(source: str) -> dict[str, str]:
    """把类源码切成 ``方法名 → 方法体``（用于按方法限定扫描范围）。

    缩进驱动：方法体是"``def`` 那一行之后、缩进比它更深的所有行"。
    空行与装饰器行不结束方法（装饰器落回类体缩进时按前缀放行）——
    结束点只会是"回到类体缩进、且既不是空行也不是装饰器"的那一行。
    """
    bodies: dict[str, str] = {}
    current: str | None = None
    lines: list[str] = []
    for line in source.splitlines():
        if line.startswith(("    def ", "    async def ")) and not line.startswith("     "):
            if current is not None:
                bodies[current] = "\n".join(lines)
            head = line.strip()
            name = head.split("(")[0]
            for prefix in ("async def ", "def "):
                name = name.removeprefix(prefix)
            current = name.strip()
            lines = [line]
            continue
        if current is None:
            continue
        if line.startswith("    @") or not line.strip():
            lines.append(line)
            continue
        if not line.startswith(("     ", "\t")):
            bodies[current] = "\n".join(lines)
            current = None
            lines = []
            continue
        lines.append(line)
    if current is not None:
        bodies[current] = "\n".join(lines)
    return bodies


def _rewrite_tool_invocations(command: str, tools: tuple[str, ...], directory: str) -> str:
    """把命令里的**裸工具名**换成分发目录下的绝对路径（``./`` 形式也一并规范化）。

    * ``ps3cli /c0 show`` → ``/tmp/fwmanager/dist/ps3cli /c0 show``
    * ``./ps3cli -v`` → ``/tmp/fwmanager/dist/ps3cli -v``
    * ``/opt/foo/storcli64`` / ``storcli64.bak`` / ``notstorcli64`` **不动** ——
      它们不是"要改写的裸名"（词边界见 :func:`_mentions_tool`）。

    只做字符串层面的等价替换，不解析 shell 语法：命令模板是我们自己拼的，
    形如 ``<工具名> <参数…>``；这里要的正是这种"首 token 就是工具名"的形态。
    """
    base = directory.rstrip("/")
    result = command
    for tool in tools:
        result = re.sub(
            r"(?<![\w./-])(\./)?" + re.escape(tool) + r"(?![\w.-])",
            f"{base}/{tool}",
            result,
        )
    return result


#: 启动盘反查命令（**主机属性**，全机一次）。
#:
#: 逐块盘沿 ``/sys/block/<dev>/device`` 上溯到 PCI 控制器，取出它的 BDF。
#: 与厂商工具无关 —— 所以它是 :meth:`DeviceAdapter._boot_device_bdfs` 的**唯一**实现来源。
_BOOT_DEVICE_BDFS_COMMAND: Final[str] = (
    "for b in $(lsblk -ndo NAME,TYPE | awk '$2==\"disk\"{print $1}'); do "
    "readlink -f /sys/block/$b/device 2>/dev/null "
    "| grep -oE '[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\\.[0-7]'; done"
)

#: 从任意文本里捞 BDF（``dddd:bb:dd.f``）并归一成小写。
_BDF_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]"
)


def _parse_bdf_tokens(text: str) -> set[str]:
    """从 ``lsblk`` 反查输出里提取 BDF 集合（小写归一）。"""
    return {token.lower() for token in _BDF_TOKEN_RE.findall(text or "")}


def _missing_tool_result(tool: str, command: str) -> CommandResult:
    """合成一条"工具不存在"的命令结果 —— **不发任何命令**。

    只在主机级探测**已经明确回答"这个工具既不在 PATH 也不在分发目录"**时才用。
    结果形状刻意与真实的 shell 失败一致（``rc=127`` + command-not-found 文案），
    于是各 Adapter 的 ``detect()`` 原样走原有的"工具缺失"分支，不必加特例。
    """
    from ..transport.executor import CommandResult as _CommandResult

    return _CommandResult(
        command=command,
        return_code=127,
        stderr=f"{tool}: command not found（主机级探测已确认不在 PATH，也不在分发目录）",
    )


def _tool_probe_command(command: str) -> str:
    """把一条"探测命令"包成**恒返回 0** 的形态：未命中时打回执标记。

    ``test -x <路径> && echo fwmanager-tool-ok || echo fwmanager-tool-missing``
    —— shell 的 ``A && B || C`` 语义正好给出"命中打 ok、未命中打 missing"，
    两种结果都是 0 退出。为什么不能容忍非零退出：探测未命中是**预期结果**，
    而日志页/事件流把非零退出码一律渲染成「⚠ 失败原因：命令以退出码 1 结束
    （工具未附带原因说明）」—— 现场据此以为工具坏了（见 :data:`_TOOL_PROBE_MISSING`）。
    """
    return f"{command} || echo {_TOOL_PROBE_MISSING}"


def _probe_echoed(result: object, marker: str) -> bool:
    """``test -x … && echo <marker>`` 形态的命中判定 —— **必须看到标记**。

    只看退出码会被"返回 0 但什么都没干"骗过（``noexec`` 挂载、被替换成 ``true`` 的
    假工具），所以这一形态要求 stdout 里真的出现回执标记。
    """
    return bool(getattr(result, "is_success", False)) and marker in str(
        getattr(result, "stdout", "") or ""
    )


def _probe_resolved(result: object) -> bool:
    """``command -v <工具>`` 形态的命中判定 —— 输出就是解析到的路径。

    未命中时命令已被 :func:`_tool_probe_command` 兜成 0 退出并打上未命中标记，
    故判据是"有输出、且输出不是那个标记"。
    """
    text = str(getattr(result, "stdout", "") or "").strip()
    if not bool(getattr(result, "is_success", False)) or not text:
        return False
    return _TOOL_PROBE_MISSING not in text


def _mentions_tool(command: str, tool: str) -> bool:
    """命令里是否**把该工具当可执行名**用到（词边界匹配，不是子串包含）。

    ``storcli64 /call show all`` / ``command -v storcli64`` 命中；
    ``/opt/foo/storcli64``、``storcli64.bak``、``notstorcli64`` 不命中 ——
    后者一旦被误命中就会在命令前面塞一段无用的 ``export PATH``。
    """
    if not command or not tool:
        return False
    pattern = _TOOL_TOKEN_TEMPLATE.format(tool=re.escape(tool))
    return re.search(pattern, command) is not None
