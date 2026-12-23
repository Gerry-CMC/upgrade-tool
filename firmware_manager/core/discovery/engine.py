"""``DiscoveryEngine`` —— 硬件发现入口（PRD §6 / §8）。

* 遍历该主机上**该设备类型已注册**的 Adapter，聚合为标准化 ``Device`` 列表；
* 设备类型与 Adapter 由 ``config/products.yaml`` 的 ``pci_ids`` 决定（见
  :mod:`firmware_manager.adapters.families`）—— 型号一旦登记进表，就按它的类型发现；
* 连不上任何 Adapter 时退到 ``lspci`` **只读**兜底（``adapter="PciFallback"``），
  只用于"看得见"，匹配阶段动作恒 ``UNSUPPORTED``（§11.1）；
* 每次发现都**重新解析并快照** ``controller_index_raw``（c0/c1），
  与 ``pci_address`` 一并写入 Device，供后续两次一致性比对（§8 R24）。

**断点恢复依赖本模块**：主控崩溃后不依赖内存状态，重启后由 Recovery Scan 重新调用本引擎
读取硬件真实版本，再结合 SQLite 持久态判定走向（§15.2，约束 10）。

**身份红线（§8 R1）**：``device_id`` 只能由 ``pci_address → serial → board_id`` 派生；
``c0/c1/c2`` 仅作展示别名写入 ``metadata``，**绝不**参与身份、主键或目录名。
三者全缺时**必须报错**——用 ``c0`` 兜底会让两次重启后的同一物理卡变成两个设备，
进而导致"以为刷了 A 卡、实际刷了 B 卡"的静默错刷。
"""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from ...config import Settings
from ...constants import (
    DEFAULT_DISCOVERY_TIMEOUT_SECONDS,
    ControllerMode,
    DeviceType,
    ErrorCode,
    HealthStatus,
)
from ...core.models.adapter_result import AdapterResult
from ...core.models.device import Device
from ...core.models.host import Host
from ...identity import derive_device_id

if TYPE_CHECKING:  # 仅类型引用，避免 adapters <-> core 循环导入
    from ...adapters.base import DeviceAdapter

__all__ = ["DiscoveryEngine"]


def _lspci_undetectable_types() -> frozenset[DeviceType]:
    """lspci class 探测**看不见**的设备类型（Switch 是 PCIe 桥，映射表里没有它）。

    唯一定义来自解析器的 :data:`~firmware_manager.adapters.parsing.LSPCI_DETECTABLE_TYPES`
    —— 那里由 ``_LSPCI_CLASS_TO_TYPE`` 派生，两处各写一份必然会漂移。
    """
    from ...adapters.parsing import LSPCI_DETECTABLE_TYPES

    return frozenset(item for item in DeviceType if item.value not in LSPCI_DETECTABLE_TYPES)


#: 设备类型 → Adapter 注册键的发现顺序。**顺序固定**：RAID → HBA → NIC → IB → SWITCH。
#: 固定顺序的意义：同一台机器两次发现的 ``devices`` 列表次序一致，
#: 便于 plan diff 与报告列稳定（不依赖 dict 迭代序或命令返回序）。
#: SWITCH 排在末位。**它现在有 Adapter 了**（``Ps3SwitchAdapter``，``ps3cli /pswx``，
#: 2026-09 补入；旧注释写的"目前无任何 Adapter、总是进 ``skipped_types``"已过期）——
#: 但该实现**未在真机验证**，且 Switch **不参与 lspci class code 自动发现**
#: （PCIe 桥类 0604 每台机器上都是几十个根端口，映射成 switch 会把芯片组全扫成设备），
#: 只能靠 ``products.yaml`` 的 ``pci_ids`` 精确命中后由 :meth:`_reconcile_with_catalog`
#: 定类型。代价：全量扫描时**每台机器都会多付一次 ``ps3cli`` 探测**（``detect`` 报
#: ``TOOL_MISSING`` 后跳过，见 §7.31 的"按类型预筛"优化点）。
_DISCOVERY_ORDER: Final[tuple[DeviceType, ...]] = (
    DeviceType.RAID,
    DeviceType.HBA,
    DeviceType.NIC,
    DeviceType.IB,
    DeviceType.SWITCH,
)

#: **同一台主机内**并发探测的 Adapter 数上限。
#:
#: 为什么值得并发：``detect`` + ``discover`` 是纯 I/O 等待；串行 8 个 = 各自之和，并发后 = 最慢一个。
#: 为什么是 4 而非"全上"：目标机 ``sshd`` 默认 ``MaxSessions 10``，跨主机并发
#: （``execution.max_hosts``，默认 10）叠加主机内 4 条仍在余量内；且多数机器真正有工具的
#: Adapter 只有 1~2 个，其余在主机级探测缓存命中后根本不发命令（零往返）。
_ADAPTER_CONCURRENCY: Final[int] = 4


@dataclass(frozen=True, slots=True)
class _AdapterOutcome:
    """单个 Adapter 的探测结果（并发执行的最小单元）。

    ``stage`` 记录它停在哪一步 —— 聚合侧要据此区分"构造失败 / 工具缺失 / 列表失败"，
    它们的**副作用不同**：只有 ``discover`` 失败会把原始输出带出去排障
    （见 :meth:`DiscoveryEngine._run_discovery` 的聚合段）。
    """

    adapter_name: str
    stage: str  # "ok" / "build" / "detect" / "discover"
    error: dict[str, str] | None = None
    raw: str = ""
    raw_devices: tuple[dict[str, object], ...] = field(default=())
    adapter: object | None = None


#: 仿真适配器**默认不参与真机发现**。
#:
#: 它们不访问硬件、``detect()`` 恒成功，一旦混进真机发现，每次扫描都会凭空产出一张
#: 假卡（厂商=mock、型号=Mock RAID Card、BDF 与版本都是写死的），而这张假卡与真卡
#: 在界面上长得一模一样——用户只会看到"BDF 抓错了 / 型号不对 / 版本不对"，
#: 根本无从判断那是仿真数据。更糟的是假卡的 ``device_id`` 在所有主机上完全相同，
#: 后扫的主机会把先扫的主机那条记录覆盖掉（``devices`` 表主键是 ``device_id``）。
#:
#: 只有**显式声明**才启用：清单里该主机 ``product_hint: mock``，或环境变量
#: ``FWMANAGER_ENABLE_MOCK_ADAPTER=1``（CI / 演示用）。
_SIMULATION_ADAPTERS: Final[frozenset[str]] = frozenset({"MockAdapter"})
_SIMULATION_HINTS: Final[frozenset[str]] = frozenset({"mock", "sim", "simulation", "demo", "仿真"})
_SIMULATION_ENV: Final[str] = "FWMANAGER_ENABLE_MOCK_ADAPTER"
_SIMULATION_ENV_ON: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})

#: 可从 Adapter 原始字典直接映射到 ``Device`` 的字段白名单。
#: 白名单而非黑名单：Adapter 若返回新字段，须显式在此登记才会入库 —— 防止
#: 厂商输出里的意外字段（如凭据、临时路径）被静默持久化。
_DEVICE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "device_type",
        "vendor",
        "model",
        "serial",
        "pci_address",
        "pci_vendor_id",
        "pci_device_id",
        "subsystem_vendor_id",
        "subsystem_device_id",
        "board_id",
        "psid",
        "slot",
        "controller_mode",
        "is_boot_device",
        "controller_index_raw",
        "firmware_version",
        "firmware_version_canonical",
        # CPLD 实测版本（组件化升级，2026-10-15）。Adapter 早就解析它并放进 devices[]
        # （adapters/linkdata/raid.py 的 CPLD Version 正则），漏登记这一格会让 _to_device
        # 静默丢掉 —— 症状是 CPLD 升级**永远**以「实测 未知」验证失败，而设备输出里
        # 明明写着 CPLD Version = V10（2026-10-16 现场 JOB-20261016T060701）。
        "cpld_version",
        "backup_bank_version",
        "driver_version",
        "health",
        "health_detail",
        "adapter",
        "metadata",
    }
)


class DiscoveryEngine:
    def __init__(
        self,
        *,
        host: Host,
        settings: Settings,
        device_types: tuple[DeviceType, ...] | None = None,
        adapter_names: tuple[str, ...] | None = None,
        preferred_models: Iterable[str] | None = None,
        pci_catalog: object | None = None,
        firmware_root: object | None = None,
        on_command: Callable[[object], None] | None = None,
        ssh: object | None = None,
    ) -> None:
        """``device_types`` 可把发现**收窄到指定类型**（如只扫 RAID）。

        界面里用户已经选了产品型号，让工具仍把 NIC/IB 的 Adapter 全跑一遍是纯浪费 ——
        每多跑一类就多一次厂商 CLI 调用（部分工具在无对应硬件时还要等超时）。
        传 ``None`` 表示保持全量发现（CLI ``scan`` 的默认行为，不变）。

        ``adapter_names`` 再收窄一层：**同一类型下有多个厂商实现**时只跑相关的那几个。
        ``HBA`` 类型下既有 ``BroadcomHBAAdapter``（``sas4ircu`` / ``storcli64``）
        也有 ``Ps3HBAAdapter``（``ps3cli``），只按类型收窄时，一台只插 Broadcom 卡的
        机器照样会被探一次 ``ps3cli`` —— 现场日志里那条"失败原因：退出码 1"就是它。
        界面按所选产品的 ``resolved_adapter`` 传入（见 ``gui/main.py::_on_scan``）；
        传 ``None`` / 空 = 不收窄。

        ``pci_catalog`` / ``firmware_root`` 决定"用哪张 PCI ID 表给设备定型号与类型"
        （见 :mod:`firmware_manager.pci_catalog`）：

        * 显式传 ``pci_catalog`` → 用它；
        * 只传 ``firmware_root`` → 从该固件仓库构建（GUI 里用户自己填的仓库路径）；
        * 都不传 → 自动在常见位置找固件仓库；找不到就用**内置兜底表**。

        ``preferred_models`` 是**操作员点名过的型号**（``products.yaml`` 的 ``model``），
        只作用于 :meth:`_lspci_devices` 的定名：同一 ``vendor:device`` 的多个型号在证据上
        等价时，让点名的那一个胜出。**只在设备报不出子系统时才说话** ——
        自 2026-09-29 起只读探测用 ``lspci -nnDvmm``，正常能读到子系统，型号由证据定；
        只有老 lspci 退回 ``-nnD``（拿不到子系统）时才轮到点名择优。
        传 ``None`` / 空 = 不择优（CLI ``scan`` 与"没点产品"的 GUI 走这条，行为不变）。

        ``ssh`` 注入一条**已建立**的 SSHManager 跨整次发现复用：引擎只复用、不关闭与不重连 ——
        连接的关闭与建连提醒都归调用方。未注入（默认 ``None``）行为与从前逐字一致：自己建、自己关。
        """
        self._host = host
        self._settings = settings
        self._device_types = (
            tuple(item for item in device_types if item in _DISCOVERY_ORDER)
            if device_types
            else _DISCOVERY_ORDER
        )
        if not self._device_types:
            self._device_types = _DISCOVERY_ORDER
        #: 按 Adapter 名再收窄一层（``None`` / 空 = 该类型下全部实现都试）。
        self._adapter_names = (
            tuple(dict.fromkeys(str(name) for name in adapter_names if name))
            if adapter_names
            else None
        )
        #: 操作员点名过的型号（``products.yaml`` 的 ``model``）：只用于 lspci 只读兜底
        #: 的定名择优（见 :meth:`_lspci_devices`）。去重且保序，便于日志与测试复现。
        self._preferred_models = tuple(
            dict.fromkeys(str(model) for model in (preferred_models or ()) if model)
        )
        self._pci_catalog_override = pci_catalog
        self._firmware_root = firmware_root
        #: 远端命令观察点（可选）。发现阶段跑的是 ``lspci`` 与各厂商 CLI 的
        #: ``detect`` —— 现场"扫不到卡"时最该看到的就是这几条命令的执行结果。
        self._on_command = on_command
        self._pci_catalog_cache: object | None = None
        #: 建连过程中产生的提醒（如"首次连接已记录主机密钥指纹"），随发现结果一起带出去。
        self._ssh_warnings: list[str] = []
        #: 同一主机内共享的 SSH 连接（P1）：一台只建一次，跨全部 Adapter 与 lspci 兜底复用。
        #: ``ssh=`` 注入的连接也挂在这条上，但归调用方关闭（见 :meth:`_close_shared_ssh`）。
        self._shared_ssh: object | None = ssh
        #: 连接是否由引擎自己建并自己关（``ssh=`` 注入时为 False，见上方说明）。
        self._owns_ssh = ssh is None
        #: 同一主机内共享的执行器（与上面那条连接同源）。发现期要跑 lspci、主机级工具探测、
        #: 各 Adapter 的命令 —— 它们共用同一条 SSH，执行器本身无状态，一个就够。
        self._shared_executor: object | None = None
        #: 建连只做一次的互斥锁。Adapter 是**并发**探测的（见 :data:`_ADAPTER_CONCURRENCY`），
        #: 而 `_ensure_ssh` 是"首次调用时真建连"的惰性初始化 —— 没有锁就可能两个线程
        #: 各建一条连接（多花 1~3s，且另一条永远不会被关闭）。
        self._ssh_lock = threading.Lock()
        #: 主机级只读探测缓存（工具存在性 / 启动盘 BDF）。
        #: 见 :mod:`firmware_manager.adapters.host_probe` —— 没有它，8 个 Adapter 会各自
        #: 问一遍"我的工具在不在"，而不同工具只有 5 个。
        self._host_probe: object | None = None
        #: 建连失败结论缓存 ``(ErrorCode, message)``：失败只探一次，后续复用不再重复建连。
        self._shared_connect_error: tuple[object, str] | None = None
        #: ``lspci`` 只读探测的结果缓存 ``(候选行, 是否探测成功)``：一次发现里**只跑一遍**。
        #:
        #: 两个用途共用同一份结果，没有它就会把同一条只读命令跑两遍：
        #: ① **类型预筛**（:meth:`_prescreen_types`，全量发现时开局跑一次，决定这台机器上
        #:    到底插着哪几类设备，把不在场的类型的 Adapter 整族跳过）；
        #: ② **只读兜底**（Adapter 一个设备都没认出来时）—— 直接复用①那份行。
        self._lspci_cache: tuple[list[dict[str, str]], bool] | None = None

    @property
    def ssh_warnings(self) -> tuple[str, ...]:
        """本次发现过程中传输层的非阻断提醒（去重，保持出现顺序）。"""
        return tuple(dict.fromkeys(self._ssh_warnings))

    # ==================================================================
    # PCI ID 目录（"vendor id / device id → 型号"）
    # ==================================================================
    def pci_catalog(self):
        """本次发现使用的 PCI 身份目录（惰性构建，只建一次）。"""
        if self._pci_catalog_cache is not None:
            return self._pci_catalog_cache
        from ...pci_catalog import PciCatalog, default_firmware_root

        if self._pci_catalog_override is not None:
            catalog = self._pci_catalog_override
        else:
            root = self._firmware_root or default_firmware_root()
            catalog = PciCatalog.from_repository(root, settings=self._settings)
        self._pci_catalog_cache = catalog
        return catalog

    # ==================================================================
    # 仿真适配器的启用开关
    # ==================================================================
    def _simulation_enabled(self) -> bool:
        """本主机是否允许跑仿真 Adapter。

        真机一律为 ``False``：仿真 Adapter 不看硬件、恒返回成功，放进真机发现
        就等于往设备表里塞假卡（详见 :data:`_SIMULATION_ADAPTERS` 的说明）。
        """
        hint = str(getattr(self._host, "product_hint", "") or "").strip().lower()
        if hint in _SIMULATION_HINTS:
            return True
        return os.environ.get(_SIMULATION_ENV, "").strip().lower() in _SIMULATION_ENV_ON

    def _usable_adapters(self, device_type: DeviceType, simulation: bool) -> list[str]:
        """该设备类型下**本次真的可以跑**的 Adapter 名（已排除未启用的仿真 Adapter）。

        ``self._adapter_names`` 非空时只保留其中的实现 —— 这是"只探设备实际会用到的
        工具"那一步：同类型多厂商（HBA 下有 Broadcom 与 Linkdata 两族）时，
        不收窄就会去探一个本机根本没有的厂商 CLI。
        """
        from ...adapters.registry import ADAPTER_REGISTRY

        return [
            name
            for name, cls in ADAPTER_REGISTRY.items()
            if device_type.value in cls.supported_device_types
            and (self._adapter_names is None or name in self._adapter_names)
            and (simulation or name not in _SIMULATION_ADAPTERS)
        ]

    # ==================================================================
    # 主入口
    # ==================================================================
    def discover(self) -> AdapterResult:
        """发现总入口：在此统一建立/复用/收尾共享 SSH 连接（P1），确保一定关闭不泄漏。"""
        try:
            return self._run_discovery()
        finally:
            self._close_shared_ssh()

    def _run_discovery(self) -> AdapterResult:
        """全量发现：``payload["devices"] = list[Device]``。

        失败 → ``FAILED_DISCOVERY``（属 FLASH_BOUNDARY 之前，终态 ``ABORTED``，**不回滚**）。

        单类型 Adapter 失败**不整体失败**：记入 ``payload["adapter_errors"]`` 继续扫其余类型。
        理由：某台机器只有 RAID 卡（无 HBA），``sas4ircu`` 必然缺失；若因此判整体发现失败，
        正常的 RAID 卡就永远升不了级。但**全部**类型都失败时才算发现失败。
        """
        from ...adapters.registry import ensure_adapters_loaded, get_adapter

        # 真机发现必须先加载内置 Adapter：注册表是懒加载的，而本模块只 import registry，
        # 若不在这里显式触发，ADAPTER_REGISTRY 里只有 mock，_usable_adapters 对所有真实
        # 类型返回空 → 报"无可用 Adapter"（连上了机器却一个设备都认不出）。
        ensure_adapters_loaded()

        simulation = self._simulation_enabled()

        # ---- 类型预筛：一次 lspci 决定"这台机器上到底有哪些类型" ----
        # 只在"本次要跑的 Adapter 多于一个"时启用；其余情况恒返回 ``(None, [])``，
        # 行为与本优化之前逐字一致。判据与 fail-open 铁律见 :meth:`_prescreen_types`。
        present_types, prescreened_away = (None, []) if simulation else self._prescreen_types()
        prescreen_info = {
            "active": present_types is not None,
            "present_types": sorted(item.value for item in (present_types or ())),
            "skipped_types": list(prescreened_away),
            # lspci 证伪不了、因此**恒参与探测**的类型（见 _prescreen_types）。
            "always_probed_types": sorted(item.value for item in _lspci_undetectable_types()),
        }

        # 不在场的类型**整族不再构造 Adapter** —— 省掉它们的 detect + discover。
        candidate_types = self._device_types
        if present_types:
            # lspci 看不见的类型（如 Switch）恒留在候选里：它没法被预筛"证伪"，
            # 裁掉就是静默漏设备 —— 与 :meth:`_prescreen_types` 同一口径。
            _undetectable = _lspci_undetectable_types()
            candidate_types = tuple(
                item for item in candidate_types if item in present_types or item in _undetectable
            )

        # 收窄的类型一个 Adapter 都没有时**回退到全量**：宁可多扫一轮，
        # 也不能因为"用户选的产品型号恰好没有实现 Adapter"而把整台机器判成发现失败
        # —— 那会让用户以为机器连不上，实际是筛选条件本身没有对应的探测能力。
        wanted = tuple(item for item in candidate_types if self._usable_adapters(item, simulation))
        scan_types = wanted or _DISCOVERY_ORDER

        devices: list[Device] = []
        errors: list[dict[str, str]] = []
        succeeded_types = 0
        skipped_types: list[str] = []
        #: 各 Adapter 的原始输出（**只用于排障**，不参与任何判定）：现场反馈
        #: "界面上这列显示得不对"时一键导出即可，不用去目标机上敲命令。
        raw_outputs: dict[str, str] = {}

        # ---- 任务清单：按 ``scan_types`` 展平；**这个顺序就是结果拼接顺序** ----
        plan: list[tuple[DeviceType, str]] = []
        for device_type in scan_types:
            adapters = self._usable_adapters(device_type, simulation)
            if not adapters:
                # V1.0 的 NIC / IB 无 Adapter：不阻断，但如实记录（附录 N1）
                skipped_types.append(device_type.value)
                continue
            plan.extend((device_type, name) for name in adapters)

        # ---- 主机级只读探测：一条命令问完所有候选工具的存在性 ----
        # 没有它，8 个 Adapter 会各自 ``test -x`` + ``<tool> -v`` 共 16 次往返（工具只有 5 个）。
        # 只是把结果挂到 self._host_probe，构造 Adapter 时会自己取（见 adapters/host_probe.py）。
        self._prepare_host_probe(plan, get_adapter)

        # ---- 并发跑 detect + discover；结果**按 plan 原序**拼接 ----
        # 并发只影响耗时，不影响结果次序（见 :meth:`_run_adapter_plan`）。
        for outcome in self._run_adapter_plan(plan, get_adapter):
            if outcome.stage == "ok":
                succeeded_types += 1
                raw_outputs[outcome.adapter_name] = outcome.raw
                devices.extend(
                    self.to_devices(
                        [dict(item) for item in outcome.raw_devices],
                        adapter_name=outcome.adapter_name,
                        adapter=outcome.adapter,
                    )
                )
                continue
            if outcome.error is not None:
                errors.append(outcome.error)
            # 只有"列表失败"才带原始输出：构造失败 / 工具缺失时那条命令根本没有有意义的输出。
            if outcome.stage == "discover":
                raw_outputs[outcome.adapter_name] = outcome.raw

        # Adapter 一条都没认出设备（工具缺失 / 该类型无实现）时，用 lspci 做只读兜底：
        # 能列出卡名与 PCI ID，但读不到固件版本，只用于"看得见"，不进 plan/刷写。
        pci_only = False
        probed = False
        # `rows` 是 lspci 兜底**按类型收窄之前**的候选行（已剔除虚机/板载）。
        # 保留它以区分（见下方失败分支）：rows 空 = 真没卡；rows 非空但 devices 空 =
        # 机器有卡、只是不属于本次所选类型 —— 后者绝不能报"没有设备"。
        rows: list[dict[str, str]] = []
        if not devices:
            rows, probed = self._lspci_probe()
            if rows:
                devices = self._lspci_devices(rows)
                pci_only = True

        # 用 PCI ID 目录纠正设备类型 / 控制器模式 / Adapter：
        # 这是"卡看得见、固件仓库里也有，却永远匹配不上"的根治点 ——
        # 三模 HBA 被 storcli 报成 RAID 卡时，只有固件仓库自己的声明能纠正它。
        if devices and not pci_only:
            # 先补齐 PCI 身份再对账：NIC/IB 的厂商 CLI（sxecli/sxe2cli/shcacli）只报
            # BDF+版本、报不出 vendor:device，留空则目录无从命名、匹配也无从命中。
            # 补齐后走与 RAID/HBA 完全相同的命名/纠正链路（见 :meth:`_enrich_pci_identity`）。
            devices = self._enrich_pci_identity(devices)
            devices = self._reconcile_with_catalog(devices)

        if not devices and succeeded_types == 0:
            detail = (
                "；".join(f"{e['adapter']}: {e['message']}" for e in errors) or "无可用 Adapter"
            )
            # 注意 §19.3 里没有 "DISCOVERY_FAILED" 这个码：`FAILED_DISCOVERY` 是 TaskFsmState（§14），
            # 两者层级不同、不可混用。发现失败的**错误码**取最贴切的一类上报：
            # 全部类型都连不上 → SSH_CONNECT_FAILED；连上了但一个设备都没认出来 → DEVICE_NOT_FOUND。
            # ``AUTH_FAILED`` 与 ``SSH_CONNECT_FAILED`` 同属"压根没连上"，要一起算。
            connect_codes = {ErrorCode.SSH_CONNECT_FAILED.value, ErrorCode.AUTH_FAILED.value}
            all_connect_failed = bool(errors) and all(
                e["error_code"] in connect_codes for e in errors
            )
            if all_connect_failed:
                code = ErrorCode.SSH_CONNECT_FAILED
                message = f"主机 {self._host.id} 全部 Adapter 发现失败：{detail}"
                diagnosis = "ssh_unreachable"
            elif probed and rows:
                # lspci 发现了候选设备，但它们都被"按所选产品类型收窄"过滤掉了
                # （`_lspci_devices` 只保留 self._device_types 内的类型）。
                # 这台机器**有卡**，只是不属于本次要找的类型 —— 与"真没卡"的下一步
                # 动作完全不同：这里该改/清空第 2 步的产品型号选择，而不是下结论
                # "没有设备、无需传工具"。覆盖全部产品类型（RAID/HBA/NIC/IB/SWITCH）。
                found_types = sorted(
                    {str(row.get("device_type") or "").strip().upper() for row in rows} - {""}
                )
                wanted = "、".join(sorted({item.value.upper() for item in self._device_types}))
                code = ErrorCode.DEVICE_NOT_FOUND
                message = (
                    f"主机 {self._host.id} SSH 连接正常，lspci 发现 {len(rows)} 个设备"
                    f"（类型：{'、'.join(found_types) or '未知'}），"
                    f"但均不属于本次所选类型（{wanted}）"
                )
                diagnosis = "type_mismatch"
            elif probed:
                # SSH 通、lspci 也跑通了，但这台机器上**连一个候选设备都没有**
                # （典型：KVM/VMware 虚机只有 virtio 设备，或物理机确实没插卡）。
                # 这时报"缺工具"是误导 —— 用户会去传工具，传完依然什么都没有。
                # 注意：只有在 rows 为空（覆盖全部受支持类型都没探到）时才走这一支，
                # 这正是"只有当所有可支持设备都不存在才报没有设备"的落点。
                code = ErrorCode.DEVICE_NOT_FOUND
                message = (
                    f"主机 {self._host.id} SSH 连接正常，但未发现任何受支持的设备"
                    f"（RAID/HBA/NIC/IB 等；该机可能只有虚拟/板载设备，或确实未插卡）"
                )
                diagnosis = "no_supported_hardware"
            else:
                code = ErrorCode.DEVICE_NOT_FOUND
                message = f"主机 {self._host.id} 全部 Adapter 发现失败：{detail}"
                diagnosis = "discovery_failed"
            return AdapterResult.failed(
                code,
                message,
                raw=str(errors)[:2000],
                # 结构化判定依据：展示层靠它给出一句话结论与下一步动作，
                # 而不是从 message 里正则抠词（那种做法改一个字就失效）。
                payload={
                    "diagnosis": diagnosis,
                    "adapter_errors": errors,
                    "ssh_warnings": list(self.ssh_warnings),
                    # 预筛结论也要带出去：失败时用户最需要知道的就是
                    # "这次到底探了哪几类、哪几类被预筛掉了"，否则会怀疑工具漏扫。
                    "prescreen": prescreen_info,
                },
            )

        # ``is_boot_device`` 由各 Adapter 在自身 discover() 内经 lsblk 反查填好（§8）；
        # 引擎层不再重跑（旧实现另建 SSH 连接跑 lsblk，还把判出的 "no" 覆盖回 "unknown"，P3）。
        devices = _dedupe_by_identity(devices)

        if pci_only:
            message = (
                f"主机 {self._host.id} 只读发现 {len(devices)} 个 PCI 设备"
                "（未取到当前固件版本：目标机缺少厂商工具，需分发工具后重扫方可升级）"
            )
        else:
            message = f"主机 {self._host.id} 发现 {len(devices)} 个设备"
        return AdapterResult.ok(
            message=message,
            payload={
                "devices": devices,
                "adapter_errors": errors,
                "unsupported_device_types": skipped_types,
                "adapter_raw": raw_outputs,
                "pci_only": pci_only,
                "ssh_warnings": list(self.ssh_warnings),
                # 本次类型预筛的结论（`active` / `present_types` / `skipped_types`）：
                # "为什么这台机器没扫 NIC" 这类问题的第一手依据。
                "prescreen": prescreen_info,
            },
        )

    # ==================================================================
    # 主机级探测 + 并发执行（V1.27：扫描提速）
    # ==================================================================
    def _discovery_timeout(self) -> int:
        """发现期单条命令的上限（``timeout.discovery_timeout``，默认 60s）。

        与 §17 的 ``command_timeout``（1800s，给刷写留的）**分开**：发现期跑的全是只读命令，
        共用一个上限的后果是"某个厂商 CLI 挂住 → 整次扫描干等 30 分钟且不报错"。
        """
        configured = getattr(getattr(self._settings, "timeout", None), "discovery_timeout", None)
        try:
            return int(configured) if configured else DEFAULT_DISCOVERY_TIMEOUT_SECONDS
        except (TypeError, ValueError):  # pragma: no cover - 配置层已校验为正整数
            return DEFAULT_DISCOVERY_TIMEOUT_SECONDS

    def _executor(self):
        """本主机共享的执行器（与 :meth:`_ensure_ssh` 同一条连接）。

        发现期要跑 lspci、主机级工具探测、各 Adapter 的命令 —— 共用一条 SSH 就够，
        执行器本身无状态。``None`` = 连不上（建连结论已被 :meth:`_ensure_ssh` 缓存）。
        """
        if self._shared_executor is not None:
            return self._shared_executor
        ssh = self._ensure_ssh()
        if ssh is None:
            return None
        from ...transport.executor import RemoteExecutor

        self._shared_executor = RemoteExecutor(ssh, self._settings, on_command=self._on_command)
        return self._shared_executor

    def _prepare_host_probe(self, plan: list[tuple[DeviceType, str]], get_adapter) -> object | None:
        """建主机级探测缓存，并把**本次会用到的全部工具**交给它。

        ``plan`` 里每个 Adapter 贡献一个工具名，去重后通常只有 1~5 个
        （``storcli64`` 被 Broadcom 的 RAID/HBA 共用、``ps3cli`` 被 Linkdata 的三个共用）。
        这一步把"8 个 Adapter × 2 次探测 = 16 次往返"压成 **1 次**。

        ⚠️ **这里不发任何命令、也不建连**：真正那条命令推迟到第一个 Adapter
        真的去问"我的工具在不在"时才跑（见 ``adapters/host_probe.py`` 的"全部惰性"）。
        这样"没有 Adapter 需要"与"压根连不上"两条路径都不会因为探测而多付代价。
        """
        from ...adapters.host_probe import HostProbe

        tools: list[str] = []
        for _device_type, name in plan:
            try:
                tool = str(getattr(get_adapter(name), "tool_binary", "") or "")
            except Exception:
                continue
            if tool:
                tools.append(tool)
        timeout = self._discovery_timeout()

        def _runner(command: str):
            """怎么跑一条只读探测命令 —— 连接与超时都由引擎说了算（惰性建连）。"""
            executor = self._executor()
            if executor is None:
                return None
            return executor.run(command, timeout=timeout)

        probe = HostProbe(
            runner=_runner,
            tools=tools,
            distribute_dir=str(
                getattr(getattr(self._settings, "execution", None), "distribute_dir", "") or ""
            ),
        )
        self._host_probe = probe
        return probe

    def _run_adapter_plan(self, plan, get_adapter) -> list[_AdapterOutcome]:
        """并发跑 ``detect + discover``，返回**按 plan 原序**排列的结果。

        保序是硬要求（见模块 docstring）：同一台机器两次发现得到完全一样的 devices 列表；
        并发只该影响耗时 —— 完成序显式丢弃、结果按提交顺序回填，异常也在同一位置抛出。
        """
        if not plan:
            return []
        if len(plan) == 1:
            # 单任务不值得起线程池；走这条也让"只有一个 Adapter"的路径与改动前逐字一致。
            return [self._probe_adapter(plan[0][1], get_adapter)]
        workers = min(_ADAPTER_CONCURRENCY, len(plan))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(self._probe_adapter, name, get_adapter) for _device_type, name in plan
            ]
            return [future.result() for future in futures]

    def _probe_adapter(self, adapter_name: str, get_adapter) -> _AdapterOutcome:
        """构造 + ``detect`` + ``discover`` 一个 Adapter（在工作线程里跑）。

        逐字搬运原先串行循环的分支顺序与错误消息（并发只改"什么时候跑"，不改"跑出什么"）；
        ``to_devices`` 刻意不在工作线程 —— 它整批 fail-fast，留在主线程按 plan 顺序执行，
        保住"第一个身份非法的 Adapter 决定报错内容"。
        """
        adapter, build_error = self._build_adapter(adapter_name, get_adapter)
        if adapter is None:
            return _AdapterOutcome(
                adapter_name,
                stage="build",
                error=build_error
                or {
                    "adapter": adapter_name,
                    "error_code": ErrorCode.TOOL_MISSING.value,
                    "message": "无法构造 Adapter",
                },
            )
        detected = adapter.detect()
        if not detected.is_success:
            # 工具缺失/不可执行：该类型整体跳过（如纯 RAID 机器无 sas4ircu）
            return _AdapterOutcome(
                adapter_name,
                stage="detect",
                error={
                    "adapter": adapter_name,
                    "error_code": (detected.error_code or ErrorCode.TOOL_MISSING).value,
                    "message": detected.message,
                },
            )
        found = adapter.discover()
        if not found.is_success:
            return _AdapterOutcome(
                adapter_name,
                stage="discover",
                error={
                    "adapter": adapter_name,
                    "error_code": (found.error_code or ErrorCode.DEVICE_NOT_FOUND).value,
                    "message": found.message,
                },
                raw=str(found.raw or ""),
            )
        return _AdapterOutcome(
            adapter_name,
            stage="ok",
            raw=str(found.raw or ""),
            raw_devices=tuple(dict(item) for item in found.payload.get("devices", [])),
            adapter=adapter,
        )

    def discover_device(self, device_id: str) -> AdapterResult:
        """定向发现单设备（Verify / Recovery Scan 用，避免整批重扫）。

        实现方式：全量发现后按 ``device_id`` 过滤。**不做"只问一个 Adapter"的优化**——
        定位所需 Adapter 本身也依赖发现结果，而崩溃恢复场景下主控不知道设备属于哪个 Adapter，
        猜测反而会漏。全扫一次的成本远低于错判设备的代价。
        """
        found = self.discover()
        if not found.is_success:
            return found
        devices: list[Device] = list(found.payload.get("devices", []))
        matched = [item for item in devices if item.device_id == device_id]
        if not matched:
            return AdapterResult.failed(
                ErrorCode.DEVICE_NOT_FOUND,
                f"主机 {self._host.id} 上未发现 device_id={device_id}（可能已被拔出或身份已变）",
            )
        return AdapterResult.ok(
            message=f"定向发现命中 {device_id}",
            payload={**dict(found.payload), "devices": matched, "device": matched[0]},
        )

    # ==================================================================
    # 类型预筛（按 lspci 的 class code，只在全量发现时启用）
    # ==================================================================
    def _prescreen_types(self) -> tuple[frozenset[DeviceType] | None, list[str]]:
        """用一次 ``lspci`` 预筛出"这台机器上实际插着哪几类设备"。

        返回 ``(present, skipped_values)``；``present`` 为 ``None`` 表示**本次不预筛**。

        **为什么值得**：一次 ``lspci`` 就能知道这台机器上有没有 HBA / NIC / IB / SWITCH。
        不在场的类型整族跳过，省掉它们的 ``detect`` + ``discover`` ——
        每个 Adapter 是 3 次 SSH 往返（``test -x`` 探工具目录 + 版本命令 + 列表命令，
        见 :meth:`~firmware_manager.adapters.base.DeviceAdapter._remote_tool_dir`），
        而**工具缺失时 ``detect`` 照样要付一次往返**。一台只有 RAID 卡的机器原本要构造
        7 个 Adapter（21 次往返），其中 5 个（15 次）注定一无所获；现在只需
        1 次 ``lspci`` + RAID 的 2 个实现（6 次）—— **21 → 7**。

        **三条 fail-open 铁律**（任一不满足就退回全量，宁可多扫一轮）：

        * **本次要跑的 Adapter 不足两个就不预筛** —— 一个 Adapter 本来就只有 1~2 次往返，
          预筛省不下什么，却要多付一次 ``lspci``。V1.27 之前这里卡的是"调用方有没有收窄过"，
          于是"选了 3 个产品型号"（3 个 Adapter）也白白放弃了预筛；现在改按**实际要跑的
          Adapter 数**判断，语义更准：收窄到 1 个仍不预筛（与从前一致），
          收窄到多个则预筛（新增的收益）。
        * **``lspci`` 没跑通**（``probed=False``，多为 SSH 不通）→ 不预筛：
          通道都不通时任何"这台机器上有什么"的结论都不可信。
        * **一行候选都没解析出来**（``present`` 为空集）→ 不预筛。空集既可能是
          "这台机器真没卡"，也可能是"这台机器的 lspci 输出没解析出来"，
          两者分不开时**绝不能**据此把全部 Adapter 都跳过 —— 那正是本项目最忌讳的
          "静默漏掉一台真实设备"（漏刷可修，静默漏发现只会让用户以为机器上没卡）。

        **已知边界（刻意接受的权衡）**：判据取自 :meth:`_lspci_probe` 的候选行，
        而它已剔除虚拟化设备与"固件仓库不认识的板载 SATA/IDE"（见
        :func:`_filter_pci_rows`）。若某张**真能被厂商 CLI 刷**的卡恰好落在被剔除的
        那两类里，预筛就会漏掉它。真遇到时把该卡的 PCI ID 登记进 ``products.yaml``
        或固件 Manifest，它就会重新入列（登记后不再被剔除，也就不会被预筛掉）。
        """
        if self._adapter_count_to_probe() <= 1:
            return None, []
        rows, probed = self._lspci_probe()
        if not probed:
            return None, []
        present = self._present_device_types(rows)
        if not present:
            return None, []
        # 预筛只能裁掉 **lspci class 探测看得见** 的类型。``switch`` 是 PCIe 桥（0604）
        # 形态，:data:`_LSPCI_CLASS_SCOPES` 只问 01xx/02xx，所以它**永远不在 present 里**
        # —— 若按 present 裁掉它，机器上只要还有任一张 RAID/NIC/IB，Switch 就被静默跳过
        # （:data:`_DISCOVERY_ORDER` 的注释写明了"每台机器都多付一次 ps3cli 探测"，
        # 这份设计意图被代码推翻过）。看不见的类型既不进 skipped、也不被打上"在场"。
        undetectable = _lspci_undetectable_types()
        skipped = [
            item.value
            for item in self._device_types
            if item not in present and item not in undetectable
        ]
        return present, skipped

    def _adapter_count_to_probe(self) -> int:
        """本次**实际会构造**的 Adapter 数（已按类型与 Adapter 名双重收窄）。

        预筛的开关就看它：一个 Adapter 不值得多付一次 ``lspci``，多个才值得。
        注意 ``simulation=False`` —— 仿真 Adapter 不参与真机发现，不该被算进这个数。
        """
        return sum(len(self._usable_adapters(item, False)) for item in self._device_types)

    def _present_device_types(self, rows: list[dict[str, str]]) -> frozenset[DeviceType]:
        """这批 lspci 候选行覆盖了哪些设备类型。

        判据与 :meth:`_lspci_devices` **完全同源**（都走 :func:`_row_device_type`）——
        两处各写一份的代价是"预筛说这台机器上没有 RAID、定名却把同一行认成 RAID"，
        自相矛盾且只在现场暴露。
        """
        catalog = self.pci_catalog()
        present: set[DeviceType] = set()
        for row in rows:
            match = catalog.resolve(
                row.get("pci_vendor_id"),
                row.get("pci_device_id"),
                subvendor_id=row.get("subsystem_vendor_id"),
                subdevice_id=row.get("subsystem_device_id"),
            )
            resolved = _row_device_type(row, match.entry if match is not None else None)
            if resolved is not None:
                present.add(resolved)
        return frozenset(present)

    # ==================================================================
    # lspci 只读命名兜底
    # ==================================================================
    def _lspci_probe(self) -> tuple[list[dict[str, str]], bool]:
        """``lspci`` 只读探测（**一次发现里只跑一遍**，结果按实例缓存）。

        问它的是两件同一件事的两面 —— :meth:`_prescreen_types`（"这台机器上有哪几类
        设备"）与只读兜底（"Adapter 认不出时至少把卡列出来"）—— 都是"这台机器上有什么"。
        所以这里缓存：预筛先跑过，兜底就是零成本的；反之亦然。
        缓存生命周期 = 一次 ``DiscoveryEngine`` 实例（即一次 ``discover()``）；
        跨 Job **不复用**（设备可能热插拔，下次发现必须重新读硬件）。
        """
        if self._lspci_cache is None:
            self._lspci_cache = self._probe_lspci()
        return self._lspci_cache

    def _probe_lspci(self) -> tuple[list[dict[str, str]], bool]:
        """跑一次只读探测（命令见 :data:`_LSPCI_COMMAND`），返回 ``(候选行, 是否探测成功)``。

        命令**按 PCI class 族收窄**到存储 / 网络两族（`_LSPCI_CLASS_SCOPES`）：现场反馈
        刷写前校验的日志里 ``lspci`` 整机打印太长（2026-10-14）。收窄的安全性来自解析器
        本身 —— `parse_lspci_mm` 只保留它认得的那几个 class，簇外设备问回来也是丢掉。

        "探测成功"与"没找到设备"必须分开：前者说明 SSH 与 lspci 都正常、
        **这台机器上确实没有候选存储控制器**（虚机 / 未插卡），
        后者说明通道就不通 —— 两者给用户的下一步动作完全不同。

        **为什么用 ``-mm`` 而不是 ``-nnD``**（2026-09-29 用户提出"识别设备不该强依赖
        厂商工具"）：``lspci -nnD`` 不带 ``-v``，**打不出子系统**，只读发现手里就只有
        ``vendor:device`` —— 而 Linkdata ``1ff2:20a2`` 一个 ID 底下挂着
        2230-10i / 16e / 16i / 18i / 8e / 8i / 2233-16i 一整族，谁都分不开，
        只能靠"操作员点名择优"猜一个名字。``-nnDvmm`` 是机器可读格式，
        ``SVendor:`` / ``SDevice:`` 直接给出子系统两段 —— **零厂商工具**就能把型号定死
        （精度择优见 :mod:`firmware_manager.pci_catalog`）。

        **老 lspci 兜底**：``-mm`` 从 pciutils 2.x 起就有，但万一某个实现不认它
        （把 usage 打到 stdout 并以 0 退出），会退回 ``-nnD`` —— 那时拿不到子系统，
        定名退化回"表内顺序 + 操作员点名"，与改前行为一致（不会因为少一段就报失败）。
        `-d`` 带 class 的选择器要 pciutils 3.1+；不认它的实现让整条 ``&&`` 链失败，
        同样落到这条兜底 —— 退化是"日志变长 + 定名变粗"，**不是**少认设备。

        **虚拟化厂商的设备一律剔除**：一台 KVM 虚机的 virtio-scsi 也是"SCSI 控制器"
        （class 0100），留着会让设备页出现一张根本不存在的"HBA Virtio SCSI"，
        而它既没有固件可刷、也没有任何厂商工具认它。

        **板载 SATA / IDE 也剔除**（class 0106 / 0101），除非固件仓库/内置表认识这个
        PCI ID：这类控制器由 BIOS 管理，``storcli64`` / ``ps3cli`` / ``sas4ircu``
        没有一个会碰它 —— 列出来只会让用户以为"这块也能升级"。真正会被厂商工具接管的
        存储控制器是 class 0100 / 0104 / 0107（SCSI / RAID / SAS）。
        """
        from ...adapters.parsing import parse_lspci_mm, parse_lspci_nn

        # P1：复用主机共享连接与执行器；未连上（含建连失败已缓存）则不探测。
        executor = self._executor()
        if executor is None:
            return [], False
        timeout = self._discovery_timeout()
        result = executor.run(_LSPCI_COMMAND, timeout=timeout)
        if result.is_success:
            rows = parse_lspci_mm(result.stdout)
            if rows:
                return _filter_pci_rows(rows, self.pci_catalog()), True
        # 退到老命令。注意：``-mm`` 成功但**一行设备都没解析出来**时也会走到这里
        # （这台机器上真没有存储/网络设备）—— 那时兜底同样解析不出东西，
        # 代价只是多跑一条只读命令，换来的是"不把真没卡错报成没工具"。
        fallback = executor.run(_LSPCI_FALLBACK_COMMAND, timeout=timeout)
        if not fallback.is_success:
            return [], bool(result.is_success)
        return _filter_pci_rows(parse_lspci_nn(fallback.stdout), self.pci_catalog()), True

    def _lspci_devices(self, rows: list[dict[str, str]]) -> list[Device]:
        """把 lspci 候选行转成**只读**设备（型号/类型优先由 PCI ID 目录给出）。

        lspci 能给出 BDF、``vendor:device`` 与（``-mm`` 时）子系统两段，
        但**读不到固件版本**；目标机没有 pci.ids 数据库时连卡名都没有
        （只有 ``Device [1000:00e6]``）。
        所以型号一律先问 :mod:`firmware_manager.pci_catalog`：
        固件仓库的 Manifest 声明过这张卡 → 用它的型号与设备类型；
        没有声明 → 用内置兜底表；再没有 → 如实显示 PCI ID，**不编卡名**。

        **定名的依据分两档**（这是 2026-09-29 换 ``-nnDvmm`` 之后的实际行为）：

        * 设备**报了子系统**（``-mm`` 的正常情形）→ 按子系统**择优**：子系统全对的行
          （精度 4）胜过只有 ``vendor:device`` 的行（精度 2）；声明了子系统却对不上的行
          **直接出局**。也就是说型号是**读出来的**，与操作员选了什么无关 ——
          srv-003 上 2230-18i（``1ff2:0a21``）与那张子系统为 ``1ff2:20a2`` 的卡
          从此不会再被混为一谈。
        * 设备**没报**子系统（老 lspci 退回 ``-nnD``）→ 同 ``vendor:device`` 的多个型号
          在证据上等价，此时才由操作员点名的型号择优（``prefer_models``），
          否则表里那条"兜底声明"会认领走。

        **这些设备不会被刷写**，安全网是执行计划那一层的 ``_has_flashing_adapter``
        （``adapter=PciFallback`` 没有实现 → 恒 ``UNSUPPORTED``）——
        **不是**靠"匹配不到固件"来保证的：型号一旦能反查出来，匹配阶段会正常命中固件包。

        尊重 ``self._device_types`` 的收窄：用户只选了 RAID 时不会把 NIC 也塞进来。
        """
        catalog = self.pci_catalog()

        devices: list[Device] = []
        for row in rows:
            match = catalog.resolve(
                row.get("pci_vendor_id"),
                row.get("pci_device_id"),
                subvendor_id=row.get("subsystem_vendor_id"),
                subdevice_id=row.get("subsystem_device_id"),
                # 操作员点名的型号：只在本机读不出子系统时才有话语权（见 docstring）。
                prefer_models=self._preferred_models,
            )
            entry = match.entry if match is not None else None
            device_type = _row_device_type(row, entry)
            if device_type is None:  # pragma: no cover - parse 只产出合法值
                continue
            if device_type not in self._device_types:
                continue
            description = row.get("description") or ""
            model = (entry.display_model() if entry is not None else None) or description or None
            metadata = {
                "source": "lspci",
                "pci_description": description,
                "pci_id": f"{row.get('pci_vendor_id', '')}:{row.get('pci_device_id', '')}",
            }
            if entry is not None:
                metadata["pci_catalog"] = entry.source
                metadata["pci_catalog_level"] = match.level if match is not None else ""
                # 定名是靠"操作员点名"而不是靠子系统证据时留个痕：这台机器读不出子系统，
                # 型号是**择优**结论（见 resolve 的 prefer_models）。
                if match is not None and match.preferred:
                    metadata["pci_catalog_preferred"] = "1"
                if entry.manifest_id:
                    metadata["manifest_id"] = entry.manifest_id
            raw: dict[str, object] = {
                "device_type": device_type,
                "vendor": (entry.vendor if entry is not None and entry.vendor else None)
                or (description.split(" ")[0] if description else None),
                "model": model,
                "pci_address": row["bdf"],
                "pci_vendor_id": row["pci_vendor_id"],
                "pci_device_id": row["pci_device_id"],
                "subsystem_vendor_id": row["subsystem_vendor_id"] or None,
                "subsystem_device_id": row["subsystem_device_id"] or None,
                "metadata": metadata,
            }
            try:
                devices.append(self._to_device(raw, adapter_name="PciFallback", adapter=None))
            except ValueError:
                continue  # 个别行身份/字段异常不影响其余只读条目
        return devices

    # ==================================================================
    # PCI ID 目录纠正（设备类型 / 控制器模式 / Adapter）
    # ==================================================================
    def _reconcile_with_catalog(self, devices: list[Device]) -> list[Device]:
        """按 PCI ID 目录纠正 Adapter 报出来的设备类型。

        **只纠正"类型互相矛盾"的情形**，这也是唯一安全的触发条件：

        * 类型矛盾（Adapter 说是 RAID、仓库声明是 HBA）说明**这个 Adapter 认错了卡** ——
          典型就是三模 HBA 9500-8i 被 ``storcli64`` 当 RAID 卡报出来。
          此时类型、控制器模式、Adapter 三者一起按仓库声明改写（改半截更危险：
          类型是 HBA、模式还是 RAID，匹配阶段照样 BLOCK）。
        * 类型一致时**绝不碰控制器模式**：``RAID`` 与 ``IT`` 是同一张卡的真实工作模式，
          "实测 IT、仓库只有 RAID 固件"的正确结论是**不匹配**，
          而不是把模式改成 RAID 去凑一份固件包 —— 那等于刷错固件（§2.2 R38）。

        **这里刻意不传 ``prefer_models``**：类型纠正的依据必须是"硬件身份"，而操作员
        点名是偏好不是证据。纠正会连带改写 ``device_type`` / ``controller_mode`` /
        ``adapter`` 三件套（固件按新类型选、执行按新 Adapter 刷），一旦让偏好参与，
        "我想刷这型卡"就能把别型卡的类型改过来 —— 风险与收益完全不成比例。
        定名那一侧（:meth:`_lspci_devices`）是只读展示，才可以择优。
        """
        catalog = self.pci_catalog()
        reconciled: list[Device] = []
        for device in devices:
            match = catalog.resolve(
                device.pci_vendor_id,
                device.pci_device_id,
                subvendor_id=device.subsystem_vendor_id,
                subdevice_id=device.subsystem_device_id,
            )
            entry = match.entry if match is not None else None
            if entry is None or not entry.device_type:
                reconciled.append(device)
                continue
            if str(entry.device_type) == device.device_type.value:
                reconciled.append(device)
                continue
            try:
                corrected_type = DeviceType(str(entry.device_type))
            except ValueError:  # pragma: no cover - 目录只收录合法类型
                reconciled.append(device)
                continue
            updates: dict[str, object] = {"device_type": corrected_type}
            if entry.controller_modes:
                # 目录只收录合法模式；真出现非法值也不该让整次发现失败 ——
                # 类型纠正本身已经生效，模式留给匹配阶段按 UNKNOWN 处理。
                with contextlib.suppress(ValueError):
                    updates["controller_mode"] = ControllerMode(entry.controller_modes[0])
            # Adapter 必须跟着**纠正后的类型**一起定，否则会留下
            # "type=hba、adapter=LinkdataRAIDAdapter" 这种自相矛盾的组合：
            # 计划按 hba 选固件，执行期却用一个声明只支持 raid 的实现去刷。
            # 优先用目录里显式写的 adapter；没有就按 (tool, 新类型) 现解析 ——
            # products.yaml 已经把这行的 tool 带进 entry 了。
            replacement = entry.adapter or _adapter_for(entry.tool, corrected_type)
            if replacement:
                updates["adapter"] = replacement
            if entry.model and not device.model:
                updates["model"] = entry.model
            metadata = dict(device.metadata)
            metadata["catalog_corrected"] = (
                f"{device.device_type.value}→{corrected_type.value}"
                f"（按固件仓库 PCI 声明 {entry.vendor_id}:{entry.device_id}"
                f"{'，' + str(entry.manifest_id) if entry.manifest_id else ''}）"
            )
            metadata["reported_adapter"] = str(device.adapter or "")
            updates["metadata"] = metadata
            reconciled.append(device.model_copy(update=updates))
        return reconciled

    # ==================================================================
    # PCI 身份补齐（厂商工具报不出 vendor:device 时，用 BDF 从 lspci 反查）
    # ==================================================================
    def _enrich_pci_identity(self, devices: list[Device]) -> list[Device]:
        """为"工具认得出设备、却报不出 PCI 身份"的条目补齐 PCI 身份与型号。

        **为什么需要**：同一条发现链路上，RAID/HBA 的工具（``ps3cli`` / ``storcli`` /
        ``sas4ircu``）会把 ``Product Name`` / ``Vendor ID`` / ``Device ID`` 一起打出来，
        :meth:`_reconcile_with_catalog` 与 GUI 侧都能据此命名、匹配固件；而
        **NIC/IB 的工具只给一张端口级表格**（``sxe2cli show`` 只有 BDF/MAC/网卡名/版本，
        ``shcacli``/``sxecli`` 同理），``parse_devices`` 里根本没有 vendor:device 可填 ——
        于是设备表的"厂商/型号"列空成 "—"，且因缺 PCI 身份而**匹配不上任何固件、永远
        不进计划**。这不是发现框架不一致，是厂商工具输出信息量的差异。补齐这一段，
        就是让 NIC/IB 的**结果**与 RAID/HBA 对齐。

        **怎么补**：拿设备已知的 BDF，到 :meth:`_lspci_probe` 的只读探测结果里按 BDF
        **唯一命中**一行，取其 ``vendor:device``（及子系统两段）填进 PCI 身份；随后
        :meth:`_reconcile_with_catalog` 会像对 RAID/HBA 那样按目录纠正类型，GUI 侧的
        :meth:`pci_catalog.PciCatalog.resolve` 也能据此定型号名。**只补身份、不改
        adapter/firmware_version** —— 这些设备仍是厂商工具亲自读到版本的、可刷的目标，
        与 ``adapter="PciFallback"`` 的只读兜底（读不到版本、恒 UNSUPPORTED）本质不同。

        **fail-open / 不猜**（与项目"取不到就留空"的口径一致）：
        * 本批设备**全都已有 PCI 身份**（纯 RAID/HBA 主机）→ 直接原样返回，
          **不触发一次 lspci**，行为与改动前逐字一致；
        * ``lspci`` 探测不通（SSH 异常）或无候选行 → 原样返回，不臆造身份；
        * 按 BDF 命中不到对应行 → 该设备原样保留；
        * 目录认不出该 PCI ID → 只填 PCI 两段、**不编 vendor/model**（宁可显示 PCI ID）。
        """
        needs = [
            device
            for device in devices
            if device.pci_address and not (device.pci_vendor_id and device.pci_device_id)
        ]
        if not needs:
            return devices
        rows, _probed = self._lspci_probe()
        if not rows:
            return devices
        catalog = self.pci_catalog()
        #: 待补齐集合按**对象标识**索引（非值相等）：两条同字段设备会被误判为同一条。
        needs_ids = {id(device) for device in needs}
        enriched: list[Device] = []
        for device in devices:
            if id(device) not in needs_ids:
                enriched.append(device)
                continue
            row = _match_lspci_row(rows, device.pci_address or "")
            if row is None:
                enriched.append(device)
                continue
            updates: dict[str, object] = {}
            if row.get("pci_vendor_id"):
                updates["pci_vendor_id"] = row["pci_vendor_id"]
            if row.get("pci_device_id"):
                updates["pci_device_id"] = row["pci_device_id"]
            if row.get("subsystem_vendor_id") and not device.subsystem_vendor_id:
                updates["subsystem_vendor_id"] = row["subsystem_vendor_id"]
            if row.get("subsystem_device_id") and not device.subsystem_device_id:
                updates["subsystem_device_id"] = row["subsystem_device_id"]
            # 补齐身份后按 PCI 目录定名（与 :meth:`_lspci_devices` 同一 resolve 口径），
            # 但**只填空缺**：工具自己报出的 vendor/model 优先，绝不覆盖真实字段。
            match = catalog.resolve(
                row.get("pci_vendor_id"),
                row.get("pci_device_id"),
                subvendor_id=row.get("subsystem_vendor_id"),
                subdevice_id=row.get("subsystem_device_id"),
            )
            entry = match.entry if match is not None else None
            if entry is not None:
                if not device.vendor and entry.vendor:
                    updates["vendor"] = entry.vendor
                if not device.model:
                    display = entry.display_model()
                    if display:
                        updates["model"] = display
            metadata = dict(device.metadata)
            metadata["pci_identity_source"] = "lspci"
            if row.get("description") and "pci_description" not in metadata:
                metadata["pci_description"] = row["description"]
            updates["metadata"] = {str(k): str(v) for k, v in metadata.items()}
            enriched.append(device.model_copy(update=updates))
        return enriched

    # ==================================================================
    # 字典 → Device
    # ==================================================================
    def to_devices(
        self,
        payload_devices: list[dict[str, object]],
        *,
        adapter_name: str | None = None,
        adapter: DeviceAdapter | None = None,
    ) -> list[Device]:
        """Adapter 原始字典 → 校验后的 :class:`Device`（身份缺失即抛错，禁止用 c0 兜底）。

        逐条转换，**任一条身份非法即整批抛错**：发现阶段是入口，带病数据流入后续
        匹配/规划/锁，最终会体现为"刷错卡"。宁可在入口失败，也不在烧写时才发现。
        """
        result: list[Device] = []
        for index, raw in enumerate(payload_devices):
            if not isinstance(raw, dict):  # pragma: no cover - Adapter 契约违约
                msg = f"{adapter_name or 'Adapter'} 返回的 devices[{index}] 不是映射：{type(raw).__name__}"
                raise ValueError(msg)
            try:
                result.append(self._to_device(raw, adapter_name=adapter_name, adapter=adapter))
            except ValueError as exc:
                msg = f"{adapter_name or 'Adapter'} devices[{index}] 身份非法，拒绝入库：{exc}"
                raise ValueError(msg) from exc
        return result

    def _to_device(
        self,
        raw: dict[str, object],
        *,
        adapter_name: str | None,
        adapter: DeviceAdapter | None,
    ) -> Device:
        fields: dict[str, Any] = {
            key: value for key, value in raw.items() if key in _DEVICE_FIELDS and value is not None
        }
        fields["host_id"] = self._host.id

        device_type = fields.pop("device_type", None)
        if device_type is None:
            msg = "缺少 device_type"
            raise ValueError(msg)
        fields["device_type"] = _coerce_enum(DeviceType, device_type, "device_type")

        fields["controller_mode"] = _coerce_enum(
            ControllerMode,
            fields.get("controller_mode"),
            "controller_mode",
            default=ControllerMode.UNKNOWN,
        )
        fields["health"] = _coerce_enum(
            HealthStatus, fields.get("health"), "health", default=HealthStatus.UNKNOWN
        )

        # 展示用逻辑别名单独归档：**不参与身份计算**
        metadata = dict(fields.get("metadata") or {})
        controller_index_raw = fields.get("controller_index_raw")
        if controller_index_raw:
            metadata.setdefault("logical_index", str(controller_index_raw))
        fields["metadata"] = {str(k): str(v) for k, v in metadata.items()}

        fields["adapter"] = adapter_name
        fields["device_id"] = self._resolve_device_id(fields)
        fields["is_boot_device"] = fields.get("is_boot_device") or "unknown"

        device = Device(**fields)
        # 能力与声明核对（§9.4）：Adapter 声明了 bank 回滚但未实现 → fail-fast
        if adapter is not None:
            for firmware_attr in ("_current_firmware",):
                firmware = getattr(adapter, firmware_attr, None)
                if firmware is not None:  # pragma: no cover - 预留扩展点
                    adapter.assert_matches_manifest(firmware)
        return device

    def _resolve_device_id(self, fields: dict[str, Any]) -> str:
        """派生稳定 ``device_id``；缺失全部身份字段时抛错（禁止 c0 兜底）。"""
        return derive_device_id(
            pci_address=fields.get("pci_address"),
            serial=fields.get("serial"),
            board_id=fields.get("board_id"),
        )

    # ==================================================================
    # 内部：连接与 Adapter 构造
    # ==================================================================
    def _build_ssh(self):
        """按主机配置构造 SSH 管理器；凭据缺失返回 ``None``（调用方降级处理）。"""
        from ...transport.ssh import SSHManager

        try:
            return SSHManager(self._host, self._settings)
        except Exception:
            return None

    def _ensure_ssh(self):
        """返回本主机共享且已连接的 SSHManager（P1）；失败只探一次并缓存结论。

        为什么共享：过去每个真实 Adapter 各自 ``SSHManager()+connect()``（密码认证下
        每次 1~3s），lspci 兜底再来一条；这里一台只建一条、连一次，跨全部 Adapter 与
        lspci 复用（paramiko 单条 transport 多路 channel，顺序复用安全）。
        **建连失败也缓存**：其余 Adapter 复用这条结论，不再各自重连超时。
        ``ssh=`` 注入的连接在此原样返回并全程复用，:meth:`_close_shared_ssh` 不关它。
        """
        if self._shared_ssh is not None:
            return self._shared_ssh
        if self._shared_connect_error is not None:
            return None  # 已探过且失败：不再重复建连
        # 并发探测时多个线程会同时到这里（见 :data:`_ADAPTER_CONCURRENCY`）——
        # 没有锁就会各建一条连接：多花 1~3s，且后建的那条永远不会被关闭。
        with self._ssh_lock:
            if self._shared_ssh is not None:
                return self._shared_ssh
            if self._shared_connect_error is not None:
                return None
            return self._connect_shared_ssh()

    def _connect_shared_ssh(self):
        """真正建连（**调用方必须已持有** :attr:`_ssh_lock`）。"""
        ssh = self._build_ssh()
        if ssh is None:
            self._shared_connect_error = (
                ErrorCode.SSH_CONNECT_FAILED,
                "主机凭据缺失或非法（清单里的 username/password/key 不全），无法建立 SSH 连接",
            )
            return None
        try:
            connected = ssh.connect()
        except Exception as exc:
            ssh.close()
            self._shared_connect_error = (ErrorCode.SSH_CONNECT_FAILED, f"SSH 连接异常：{exc}")
            return None
        if not connected.is_success:
            ssh.close()
            self._shared_connect_error = (
                connected.error_code or ErrorCode.SSH_CONNECT_FAILED,
                str(connected.message),
            )
            return None
        self._shared_ssh = ssh
        # 建连过程中的非阻断提醒（如"首次连接已记录主机密钥指纹"）要带出去：
        # 静默 TOFU 等于静默自动信任，用户必须看得见"这次信任了一个新密钥"。
        self._ssh_warnings.extend(ssh.warnings)
        return ssh

    def _close_shared_ssh(self) -> None:
        """关闭共享连接（幂等；discover 结束时必调）；``ssh=`` 注入的连接归调用方，引擎不关。"""
        ssh, owned = self._shared_ssh, self._owns_ssh
        self._shared_ssh = None
        # 复位为"自己建"：引擎再次 discover 时新建的连接由引擎自己建、自己关。
        self._owns_ssh = True
        self._shared_connect_error = None
        # 执行器与主机级探测缓存都挂在连接上：连接一关（或本次结束）它们必须一起失效 ——
        # 留着会让下一次 discover() 拿到一条已关闭连接上的执行器。
        self._shared_executor = None
        self._host_probe = None
        if ssh is not None and owned:
            with contextlib.suppress(Exception):
                ssh.close()

    def _build_adapter(
        self, adapter_name: str, get_adapter
    ) -> tuple[DeviceAdapter | None, dict[str, str] | None]:
        """构造 Adapter 并绑定执行期上下文（发现阶段无 job/task，上下文留空）。

        返回 ``(adapter, error)``：成功时 ``error`` 为 ``None``。

        **为什么要把失败原因分开报**：旧实现把"SSH 连不上"也写成
        ``TOOL_MISSING / 无法构造 Adapter``，于是界面上一律显示"全部 Adapter 发现失败"，
        排障的人会去目标机上找 storcli64 —— 而真实原因是密码错了。
        连不上（``SSH_CONNECT_FAILED`` / ``AUTH_FAILED``）与连上了但没工具
        （``TOOL_MISSING``）必须能一眼分开，否则"该修网络还是该传工具"都判断不了。

        特殊处理 MockAdapter：不需要真实 SSH 连接，直接返回 MockAdapter 实例。
        **只有 :meth:`_simulation_enabled` 为真才会走到这里** —— 真机发现已在
        :meth:`_usable_adapters` 里把仿真 Adapter 过滤掉了。
        """
        from ...adapters.base import AdapterContext
        from ...transport.executor import RemoteExecutor
        from ...transport.sftp import SFTPManager

        # MockAdapter 不需要真实连接，直接构造（仅供 product_hint=mock 的演示主机）
        if adapter_name in _SIMULATION_ADAPTERS:
            from ...adapters.mock import FaultPlan, MockAdapter

            # 根据主机配置生成模拟设备数据
            mock_devices = [
                {
                    "device_type": "raid",
                    "vendor": "mock",
                    "model": "Mock RAID Card",
                    "pci_address": "0000:3b:00.0",
                    "serial": "MOCK-SERIAL-001",
                    "board_id": "MOCK-BOARD-001",
                    "firmware_version": "1.0.0",
                    "controller_mode": "RAID",  # 必须是大写枚举值
                    "health": "OPTIMAL",  # 必须是大写枚举值
                    "metadata": {"controller_index_raw": "c0"},
                }
            ]

            fault_plan = FaultPlan(devices=tuple(mock_devices))
            adapter = MockAdapter(fault_plan=fault_plan)
            adapter.bind_context(AdapterContext())
            return adapter, None

        # P1：走主机共享连接（一台只建一次；建连失败已在 :meth:`_ensure_ssh` 内缓存）。
        ssh = self._ensure_ssh()
        if ssh is None:
            code, message = self._shared_connect_error or (
                ErrorCode.SSH_CONNECT_FAILED,
                f"主机 {self._host.id} SSH 连接失败",
            )
            return None, {
                "adapter": adapter_name,
                "error_code": (code or ErrorCode.SSH_CONNECT_FAILED).value,
                "message": message,
            }
        try:
            executor = RemoteExecutor(ssh, self._settings, on_command=self._on_command)
            sftp = SFTPManager(ssh, self._settings)
            adapter_cls = get_adapter(adapter_name)
            adapter = adapter_cls(ssh=ssh, sftp=sftp, executor=executor, settings=self._settings)
            adapter.bind_context(AdapterContext())
            # 本次使用属**发现期**：`_exec` 据此用短超时（timeout.discovery_timeout），
            # 而不是 §17 那个给刷写留的 1800s（见 DeviceAdapter.set_discovery_mode）。
            adapter.set_discovery_mode(True)
            if self._host_probe is not None:
                # 主机级探测缓存：工具存在性 / 启动盘 BDF 全机只问一遍
                # （见 adapters/host_probe.py）。刻意从 ``self`` 上取而不是当参数传进来 ——
                # 这样 `_build_adapter` 的签名不变（测试里普遍把它替成两参 lambda）。
                adapter.bind_host_probe(self._host_probe)
            return adapter, None
        except Exception as exc:
            return None, {
                "adapter": adapter_name,
                "error_code": ErrorCode.TOOL_MISSING.value,
                "message": f"Adapter 构造失败：{exc}",
            }


# ======================================================================
# 模块级工具
# ======================================================================
#: 只读命名兜底要问的 **PCI class 族**：存储（``01xx``）与网络（``02xx``）。
#:
#: 这两族正是 :data:`~firmware_manager.adapters.parsing._LSPCI_CLASS_TO_TYPE` 的全体
#: （``0100/0101/0104/0106/0107/0180` + ``0200/0201/0207`，以及按标签命中的其它 ``02xx``），
#: 也就是 :func:`~firmware_manager.adapters.parsing.parse_lspci_mm` **会保留的全部行** ——
#: 簇外 class（``0600/0604`` 桥、``0c03`` USB、``0300`` 显示…）在解析器里本来就被整行丢掉。
#: 所以按它收窄**不会漏设备**：拿不到的行就算全量问回来也进不了候选表。
#: 依据：2026-10-14 现场反馈"刷写前校验的 ``lspci`` 打印太多"（见 `_probe_lspci`）。
_LSPCI_CLASS_SCOPES: Final[tuple[str, ...]] = ("*:*:01xx", "*:*:02xx")

#: 只读命名兜底：列出**存储 / 网络两族**的 PCI 设备（含 class 码、``vendor:device`` **与子系统**）。
#: ``-mm`` 是机器可读格式（每段 ``Key:<TAB>Value``），``SVendor`` / ``SDevice``
#: 就是子系统两段 —— 这是"不依赖厂商工具也能把型号定死"的关键（见 `_probe_lspci`）。
#:
#: ``lspci`` 不支持多个 ``-d`` 取并集（只有最后一个生效），族又不止一个，于是**每族各问一次**
#: 再 ``&&`` 串起来：任一族的 ``lspci`` 失败 → 整条命令失败 → 走下面的老命令兜底，
#: **绝不**把"只问到一半"当成完整结果。
_LSPCI_COMMAND: Final[str] = " && ".join(
    f"lspci -nnDvmm -d '{scope}'" for scope in _LSPCI_CLASS_SCOPES
)

#: 老 lspci（不认 ``-mm``）时的退路：只有 ``vendor:device``，拿不到子系统。
#: 定名会退化成"表内顺序 + 操作员点名择优"，但**不会**因此判整次探测失败。
_LSPCI_FALLBACK_COMMAND: Final[str] = "lspci -nnD"

#: 板载存储控制器（IDE / SATA·AHCI）：由 BIOS 管理，厂商 CLI 一概不碰。
#: 只在"固件仓库也不认识这个 PCI ID"时剔除（见 :meth:`DiscoveryEngine._lspci_probe`）。
_ONBOARD_STORAGE_CLASSES: Final[frozenset[str]] = frozenset({"0101", "0106"})


def _adapter_for(tool: str | None, device_type: DeviceType) -> str | None:
    """按 ``(tool, device_type)`` 解析 Adapter 类名（对账纠正类型后用）。"""
    from ...adapters.families import resolve_adapter_name

    return resolve_adapter_name(tool, device_type.value)


def _match_lspci_row(rows: list[dict[str, str]], pci_address: str) -> dict[str, str] | None:
    """按 BDF 在 lspci 候选行中定位该设备的那一行；定位不到返回 ``None``（不猜）。

    两侧都经 :func:`~firmware_manager.adapters.parsing.bdf_matches` 归一化再比：
    厂商工具可能打短形态（``27:00.0``），lspci 打带域全形（``0000:27:00.0``），
    裸字符串相等会因“少一个域”而找不到卡 —— 而找不到就宁可留空也不乱给身份。
    """
    from ...adapters.parsing import bdf_matches

    for row in rows:
        if bdf_matches(row.get("bdf", ""), pci_address):
            return row
    return None


def _row_device_type(row: dict[str, str], entry) -> DeviceType | None:
    """一条 lspci 行的设备类型：**先看 PCI 目录的声明，再退回 class code**。

    目录（固件 Manifest / ``products.yaml``）认这张卡时以它为准 —— 那是"这张卡属于
    哪一类"的权威；否则用 ``lspci`` 的 class code 推出的类型（``0200`` → ``nic`` 等，
    见 :data:`~firmware_manager.adapters.parsing._LSPCI_CLASS_TO_TYPE`）。
    两处都说不出来 → ``None``（如未被声明的 PCIe 桥 ``0604``），调用方跳过该行。

    **这是类型判定的唯一实现**：:meth:`DiscoveryEngine._lspci_devices`（定名）与
    :meth:`DiscoveryEngine._present_device_types`（预筛）共用它。分开写两份的代价是
    "预筛与定名对同一行给出不同类型"，只在现场暴露。
    """
    declared = entry.device_type if entry is not None and entry.device_type else None
    value = declared or row.get("device_type")
    try:
        return DeviceType(str(value))
    except ValueError:
        return None


def _filter_pci_rows(rows: list[dict[str, str]], catalog) -> list[dict[str, str]]:
    """筛掉"列出来只会误导人"的 PCI 行（纯函数，便于直接测）。

    两条剔除规则：

    * **虚拟化厂商**（virtio / QEMU / VMware / Hyper-V …）：没有可刷的固件，
      留着会让一台虚机显示出一张根本不存在的"HBA Virtio SCSI"；
    * **板载 SATA / IDE**（class 0106 / 0101）**且固件仓库不认识**：这类控制器由 BIOS
      管理，``storcli64`` / ``ps3cli`` / ``sas4ircu`` 一个都不会碰它。
      若仓库里确实登记了这个 PCI ID（说明它真的是被厂商工具接管的卡），则保留。
    """
    from ...pci_catalog import is_virtual_pci_vendor

    kept: list[dict[str, str]] = []
    for row in rows:
        if is_virtual_pci_vendor(row.get("pci_vendor_id")):
            continue
        if row.get("class_code") in _ONBOARD_STORAGE_CLASSES and (
            catalog.resolve(row.get("pci_vendor_id"), row.get("pci_device_id")) is None
        ):
            continue
        kept.append(row)
    return kept


def _coerce_enum(enum_cls, value, field_name: str, *, default=None):
    """把 Adapter 传来的字符串收紧为枚举；非法值 → 抛错（**不静默降级**）。

    ``controller_mode`` / ``health`` 的非法值必须暴露：静默降级为 UNKNOWN 会让
    "同型号 RAID/IT 固件包不通用"这条 §2.2 断言失去作用。
    """
    if value is None:
        if default is not None:
            return default
        msg = f"缺少 {field_name}"
        raise ValueError(msg)
    if isinstance(value, enum_cls):
        return value
    try:
        return enum_cls(str(value).strip())
    except ValueError as exc:
        allowed = ", ".join(item.value for item in enum_cls)
        msg = f"{field_name} 取值非法：{value!r}（允许：{allowed}）"
        raise ValueError(msg) from exc


def _dedupe_by_identity(devices: list[Device]) -> list[Device]:
    """按 ``device_id`` 去重；同一 ``device_id`` 出现两次时**保留先出现的**并合并元数据。

    去重是必要的防御：同一 BDF 可能被 RAID 与 HBA 两个 Adapter 都报告
    （模式识别不一致时）。保留先出现的（发现顺序 RAID → HBA），并把后者记为
    ``metadata["duplicate_reported_by"]``，让运维能看见这个矛盾而非被静默吞掉。
    """
    seen: dict[str, Device] = {}
    for device in devices:
        key = device.device_id
        if key is None:  # pragma: no cover - to_devices 已保证非空
            continue
        if key not in seen:
            seen[key] = device
            continue
        existing = seen[key]
        merged = dict(existing.metadata)
        merged["duplicate_reported_by"] = device.adapter or "unknown"
        seen[key] = existing.model_copy(update={"metadata": merged})
    return list(seen.values())
