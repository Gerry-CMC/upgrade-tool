"""``BroadcomHBAAdapter`` —— Broadcom HBA（IT / Initiator 模式，PRD §9，V1.0 交付）。

同一物理卡在 RAID 与 IT(HBA) 模式下**固件包不通用**，故 ``controller_mode``
必须参与匹配（§2.2 / §8 R38），HBA 侧使用独立的 Adapter 与独立的 Manifest。

**本类只驱动一个厂商 CLI：``storcli64``**（与 ``config/products.yaml`` 里 9500-8i 那行的
``tool`` 一致）。命令模板是本类私有常量，Manifest 只提供 ``tool`` / ``min_tool_version`` /
``params`` 等数据，不含任何命令（决策 D1）。

> 历史：老一代 SAS3 HBA（9300/9400）用 ``sas4ircu``，本类曾同时驱动两个工具、
> 按目标机"实际装了哪个"二选一。2026-09-27 按用户口径**收敛为每个 Adapter 恰好一个工具**：
> 工具由 ``products.yaml`` 声明、经 ``(tool, device_type)`` 解析到本类，所以本类用什么工具
> 是**编译期就确定**的，不需要运行时探测。要支持 ``sas4ircu`` 得先在产品表里给它一行、
> 并实现一个 ``("sas4ircu", "hba")`` 家族（现在没有）。

**与 RAID 侧的三点本质差异**（不可套用 RAID 逻辑）：

1. **无阵列概念**：HBA 是直通（pass-through）模式，没有 VD / Drive Group。
   因此 ``health`` 取**控制器状态 + 物理链路状态**，而非阵列 Optimal；
   配置快照 ``config.txt`` 的内容是控制器设置与 PHY/端口拓扑，不是 VD 布局；
   ``preflight`` 不做"阵列健康门槛"判定（那是 RAID 专有）。
2. **无双镜像 bank**：HBA 固件为单镜像（无 A/B bank 语义），
   故 ``supports_dual_image=False``、``supports_backup_bank_rollback=False``，
   ``has_dual_image`` 恒 ``False``、``backup_bank_version`` 恒 ``None``。
   这是**如实声明**而非能力缺失——若此处谎报支持，回滚决策表会选中 bank 路径，
   在无法切换的卡上"成功"返回，构成虚假回滚（§10.3）。
3. **回滚路径仅有镜像路径**：仓库镜像或 ``dump_firmware`` 转储（类型 B/C）。
   ``rollback_supported`` 如实上报固件可用性，无固件即 ``NOT_SUPPORTED``（类型 C）。

**幂等性**：所有方法可安全重复调用；重试与尝试次数上限归 Core，本类内部禁止重试（§9）。
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from ...constants import (
    BACKUP_FILE_CONFIG,
    BACKUP_FILE_CONTROLLER,
    BACKUP_FILE_FIRMWARE_INFO,
    BACKUP_FILE_RUNNING_FW,
    ControllerMode,
    DeviceType,
    ErrorCode,
    HealthStatus,
)
from ...core.models.adapter_result import AdapterResult
from ...core.models.device import Device
from ...core.models.manifest import FirmwareManifest
from ...hashing import sha256_file
from ...identity import controller_index_number
from ...versioning import is_parsable_version, version_compare
from ..base import AdapterCapabilities, DeviceAdapter
from ..parsing import (
    BDF_AT_LINE_START_RE,
    PCI_ADDRESS_ANY_RE,
    controller_binding_of_pci,
    controller_block_of_index,
    controller_index_of_pci,
    find_firmware_version,
    find_pci_address,
    find_pci_ids,
    infer_vendor_model,
    lspci_presence_command,
    normalize_or_none,
)
from ..registry import register_adapter

__all__ = ["BroadcomHBAAdapter"]


@dataclass(frozen=True)
class _Commands:
    """本类使用的 ``storcli64`` 命令集（**命令只在本文件里，Manifest 永远不含命令**，决策 D1）。

    ``display`` / ``flash`` / ``dump_fw`` 里的 ``{c_index}`` 与 ``{remote_fw}`` 由调用方
    ``str.format`` 填充，且 ``remote_fw`` 一律先 ``shlex.quote`` 再传入。

    为什么是**一个常量**而不是"工具名 → 命令集"的字典：本 Adapter 只驱动一个工具
    （见模块 docstring 的历史说明）。多留一层字典就多一处"运行时才知道用哪个工具"
    的可能，而产品表已经把这件事定死了。
    """

    version: str
    list_all: str
    display: str
    flash: str
    dump_fw: str


_COMMANDS: Final[_Commands] = _Commands(
    version="storcli64 -v",
    # ``/call show all`` 一次拿全所有控制器（含 PCI Address / SAS Address / FW Version）。
    # 刻意不用 ``/call show``：那是汇总表格，没有 key=value 字段，解析不出 BDF 与版本。
    list_all="storcli64 /call show all",
    display="storcli64 /c{c_index} show all",
    # 空串 = **不实现固件转储**（不是漏填）。storcli 没有"卡 → 主机"的固件读回命令，
    # 而旧值 ``download file={remote_fw} nodelay`` 是"主机 → 卡"的**写**命令，
    # 且 ``nodelay`` 根本不是 storcli 的选项（官方手册 rev F 命中 0 次；
    # techdocs 的语法行只给 fwtype/nosigchk/noverchk/resetnow/force）。
    # 详见 ``broadcom/raid.py`` 里 ``_CMD_DUMP_FW`` 的说明。
    dump_fw="",
    # ``activate`` 不是 storcli 的选项；在线固件更新是 ``ResetNow``（与产品表一致）。
    flash="storcli64 /c{c_index} download file={remote_fw} ResetNow",
)


@register_adapter
class BroadcomHBAAdapter(DeviceAdapter):
    """Broadcom HBA 系列（9400-8e / 9500-8i 等）。**只驱动 ``storcli64``**。

    ``config/products.yaml`` 里 9500-8i 那行写 ``tool: storcli64``，
    ``firmware/hba/broadcom/9500-8i/`` 的 Manifest 里 ``upgrade.tool`` 也是它 ——
    本类被选中，正是因为它声明的工具就是产品表声明的工具
    （``(tool, device_type)`` → 类名，见
    :func:`~firmware_manager.adapters.families.resolve_adapter_name`）。
    所以"用哪个 CLI"在编译期就定了，**运行时不再探测、也不存在第二个候选**。

    **演进过三次，别退回前两种**：

    1. 旧实现把 ``tool_binary`` 钉死成 ``sas4ircu``（老一代 SAS3 HBA 的工具）→
       只装 ``storcli64`` 的机器上恒报 ``TOOL_MISSING``，那张 9500-8i 永远发现不了；
    2. 改成"两个工具都探一遍、用目标机实际装了的那个" → 能扫到卡了，但日志里冒出
       ``sas4ircu``：**这个工具名在产品表与任何 Manifest 里都不存在**，现场只能
       理解为"配置写错了"（2026-09-27 现场反馈）；而且两个都在的机器上会挑走
       ``sas4ircu``，于是产品表那行 ``storcli64 … ResetNow`` 被判"不是本 Adapter
       的工具"、**静默退回内置模板** —— 用户改的刷法根本没生效；
    3. 现在：**每个 Adapter 恰好一个工具**，与产品表一一对应，没有候选、没有探测、
       没有"用别的工具兜底"。
    """

    name = "BroadcomHBAAdapter"
    supported_device_types = (DeviceType.HBA.value,)
    #: 本类驱动且**产品表已声明**的厂商 CLI（见模块 docstring 的历史说明）。
    tool_binary = "storcli64"

    # ---- 与工具无关的命令 ----
    _CMD_PCI_RESCAN = "echo 1 > /sys/bus/pci/rescan"

    #: 控制器良性状态词（HBA 语境：控制器就绪 + 链路全 up）。
    _HEALTHY_WORDS: Final[frozenset[str]] = frozenset(
        {"operational", "optimal", "ready", "enabled"}
    )
    #: 链路降级词：出现即 DEGRADED（直通模式下"链路降速/掉盘"是运维关注点）。
    _DEGRADED_WORDS: Final[frozenset[str]] = frozenset({"degraded", "failed", "down", "offline"})

    #: ``^`` 锚定是刻意的：``show all`` 里同时有 ``Firmware Package Build`` 与
    #: ``Firmware Version`` 两行，裸写 ``Version\s*[=:]`` 会把别的字段当成卡的
    #: 运行固件版本 —— 现场"当前版本不对"有一半是这个原因。
    _FW_VERSION_RE: Final[re.Pattern[str]] = re.compile(
        r"^\s*(?:Firmware\s+Version|FW\s+Version|Version)\s*[=:]\s*([0-9][0-9A-Za-z._-]*)",
        re.IGNORECASE | re.MULTILINE,
    )
    _PCI_ADDR_RE = PCI_ADDRESS_ANY_RE
    _BDF_IN_LSPCI_RE = BDF_AT_LINE_START_RE
    _SERIAL_RE: Final[re.Pattern[str]] = re.compile(
        r"(?:Board\s+)?Serial\s*(?:Number)?\s*[=:]\s*(\S+)", re.IGNORECASE
    )
    _BOARD_ID_RE: Final[re.Pattern[str]] = re.compile(
        r"(?:Board\s+ID|Board\s+Name|Product\s+Name)\s*[=:]\s*(.+?)$", re.IGNORECASE | re.MULTILINE
    )
    #: 型号字段候选已收敛进 :mod:`firmware_manager.adapters.parsing`（``infer_vendor_model``），
    #: 此处不再单列一套 ``_MODEL_RE`` —— 两套正则各写一遍就是"同卡不同结果"的来源。
    #: IT 模式特征词。**``HBA`` 已挪到 :data:`_HBA_MODE_RE`** —— 它与 IT 不是同义词：
    #: 三模 HBA 的 Manifest 声明 ``HBA``，判成 IT 会让匹配直接 BLOCK。
    #: ``passthrough`` 也收（三模 HBA 的输出里可能用这个词描述直通），但判模式前会先剔掉
    #: ``Deny ... Passthrough = No`` 这类能力开关行（见 :func:`_mode_haystack`）。
    _IT_MODE_RE: Final[re.Pattern[str]] = re.compile(
        r"\b(IT|initiator|passthrough|pass-through)\b", re.IGNORECASE
    )
    #: 显式 HBA 标识（``Model = HBA 9500-8i`` / ``Product Name = HBA 9500-8i``）。
    _HBA_MODE_RE: Final[re.Pattern[str]] = re.compile(r"\bHBA\b", re.IGNORECASE)
    _RAID_MODE_RE: Final[re.Pattern[str]] = re.compile(
        r"\b(IR|RAID|Integrated\s+RAID|megaraid)\b", re.IGNORECASE
    )

    # ==================================================================
    # 定位与解析
    # ==================================================================
    def resolve_controller_index(self, pci_address: str) -> AdapterResult:
        """``storcli64 /call show all`` 里的 ``PCI Address`` → cIndex 反查（§14 R24）。

        HBA 的 BDF ↔ cIndex 映射同样**只在本次执行期有效**，禁止入库作身份。
        """
        result = self._exec(_COMMANDS.list_all)
        if not result.is_success:
            return AdapterResult.blocked(
                ErrorCode.TOOL_MISSING,
                f"``{self.tool_binary}`` 列出控制器失败，无法反查控制器索引（{'权限' if result.return_code == 1 else '工具/通道'}）",
                raw=(result.stdout or result.stderr)[:2000],
            )
        index = self._parse_controller_index(result.stdout, pci_address)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                f"``{self.tool_binary}`` 输出中未找到 PCI 地址 {pci_address} 对应的控制器索引",
                raw=result.stdout[:2000],
            )
        return AdapterResult.ok(
            message=f"定位到 c{index}（BDF {pci_address}）",
            payload={"controller_index": f"c{index}"},
        )

    def controller_binding_of(self, pci_address: str) -> dict[str, str] | None:
        """``BDF → {cIndex, 型号, 序列号}``：产品型号与控制器序号对得上的**证据**。

        三者取自汇总输出里的**同一个控制器块**（见
        :func:`~firmware_manager.adapters.parsing.controller_binding_of_pci`）。
        只回一个 cIndex 是不足以回答"这台机器上 c1 到底是不是那张 9500-8i"的 ——
        现场一台机器常常同时插着 MegaRAID 与 HBA 两张卡，块认错了 cIndex 也会跟着错。
        """
        listing = self._exec(_COMMANDS.list_all)
        if not listing.is_success:
            return None
        return controller_binding_of_pci(listing.stdout, pci_address)

    @classmethod
    def _parse_controller_index(cls, text: str, pci_address: str) -> int | None:
        """逐块解析 ``/call show all`` 输出，返回持有该 BDF 的控制器索引。

        **统一走 :func:`~firmware_manager.adapters.parsing.controller_index_of_pci`**：
        两侧先归一化再比对，才能认 ``storcli64`` 的 ``PCI Address = 00:41:00:00``
        （2 位一段、末段冒号）与 ``lspci`` 的 ``0000:41:00.0`` 是同一张卡。

        这里曾经是自己写的一份"裸字符串比对 + 正则找 BDF"：它只认 4 位 domain 的
        ``dddd:bb:dd.f``，遇到 storcli 的 2 位一段形态恒返回 ``None``
        → 刷写前的 cIndex 复校必然失败（``CONTROLLER_INDEX_DRIFT``），
        **flash 一次都下不去**（现场 JOB-20260924T112437 就是这么"失败"的）。
        """
        return controller_index_of_pci(text, pci_address)

    def extract_firmware_version(self, raw_output: str) -> str:
        """Discovery / Verify / Verify-Rollback 共用的唯一提取实现（§10.2 R36）。

        HBA 的版本字段名比 RAID 侧松散（``Firmware Version`` / ``FW Version`` / ``Version``），
        故按序尝试；再退到共享字段解析（会排除 BIOS / NVDATA 等非运行固件版本），
        最后才是"取首个可解析版本串"。
        """
        version = self.extract_with_regex(raw_output, self._FW_VERSION_RE)
        if version:
            return version
        return find_firmware_version(raw_output) or _first_version(raw_output) or ""

    def probe_pci_presence(self, device: Device) -> bool:
        """``lspci -nnD`` 中是否仍可见该 BDF，供 ``DEVICE_LOST`` 判定（§14 约束 7）。

        探测命令自身失败时**保守返回 True** —— 不得把通道故障误判为砖卡。
        """
        target = normalize_or_none(device.pci_address or "")
        if target is None:
            # 无 BDF 的设备无法用总线探测，保守返回 True 交由上层版本判定
            return True
        result = self._exec(lspci_presence_command(device.pci_address))
        if not result.is_success:
            return True
        for line in result.stdout.splitlines():
            match = self._BDF_IN_LSPCI_RE.match(line.strip())
            if match and normalize_or_none(match.group(1)) == target:
                return True
        return False

    # ==================================================================
    # 主链路
    # ==================================================================
    def detect(self) -> AdapterResult:
        """工具存在性 + 版本下限 + 可执行性（本类只认 ``storcli64``，见 :attr:`tool_binary`）。"""
        tool = self.tool_binary
        if not self.tool_on_path(tool):
            names = " / ".join(self.tool_binaries())
            return AdapterResult.failed(
                ErrorCode.TOOL_MISSING,
                f"目标机未安装 HBA 管理工具（{names} 都没有）；"
                "可用「固件及工具传送」把工具送到目标机后重扫",
            )
        version = self._tool_version_result(_COMMANDS.version)
        if not version.is_success:
            # 工具存在但不可执行 —— 多为权限/依赖问题，交由 Core 依 §17.1 判定阻断级别
            return AdapterResult.failed(
                ErrorCode.TOOL_VERSION_LOW,
                f"{tool} 存在但版本查询执行失败（权限或依赖缺失）",
                raw=(version.stdout or version.stderr)[:2000],
            )
        text = version.stdout or version.stderr
        return AdapterResult.ok(
            message=f"{tool} 可用",
            raw=text[:2000],
            payload={"tool_version": _first_version(text) or "", "tool": tool},
        )

    def discover(self) -> AdapterResult:
        """发现 HBA 控制器；``health`` 取控制器/链路状态，``controller_mode`` 置 ``IT``。

        与 RAID 侧一致地采集 PCI 身份、``controller_index_raw`` 快照与 ``is_boot_device``；
        ``backup_bank_version`` 恒为 ``None``（HBA 无 bank，如实留空而非填假值）。
        """
        listing = self._exec(_COMMANDS.list_all)
        if not listing.is_success:
            return AdapterResult.failed(
                ErrorCode.DEVICE_NOT_FOUND,
                f"``{self.tool_binary}`` 列出控制器失败，无法发现 HBA 控制器",
                raw=(listing.stdout or listing.stderr)[:2000],
            )

        boot_bdfs = self._boot_device_bdfs()
        devices: list[dict[str, object]] = []
        for index, sas_address in _iter_list_entries(listing.stdout):
            display = self._exec(_COMMANDS.display.format(c_index=index))
            text = display.stdout if display.is_success else ""
            # BDF 优先取本控制器 ``show all`` 明细里的 ``PCI Address``；取不到才退到
            # 汇总输出里**本控制器那一块**的地址（共享解析会做归一化，两种段式都认）。
            # 取不到就如实留空（不拿 c0、不猜）。
            #
            # ⚠️ 兜底必须**按本控制器的块**取，不能拿整份 listing 的第一个 BDF：
            # 多控制器机器上那会让 c0/c1/c2 全部填成 c0 那张卡的地址 →
            # 几张卡的 ``device_id`` 完全相同（身份派生自 BDF）→ 去重后只剩一条，
            # 而真正被刷的是哪一张全靠运气（§8 R1 禁止的那类静默错刷）。
            bdf = find_pci_address(text) or _block_pci_address(listing.stdout, index)
            health = self.map_health(text or listing.stdout)
            mode = self._infer_controller_mode(text)
            vendor, model = infer_vendor_model(text, default_vendor="Broadcom")
            devices.append(
                {
                    "device_type": DeviceType.HBA.value,
                    "vendor": vendor,
                    "model": model,
                    "serial": _clean(_first_match(text, self._SERIAL_RE)),
                    "board_id": _clean(_first_match(text, self._BOARD_ID_RE)),
                    "pci_address": bdf,
                    # PCI 身份（``Vendor Id`` / ``Device Id``）：供固件仓库的
                    # ``identity.pci`` 反查型号与设备类型（见 pci_catalog）。
                    **find_pci_ids(text or listing.stdout),
                    "controller_mode": mode.value,
                    "controller_index_raw": f"c{index}",
                    "firmware_version": self.extract_firmware_version(text) or None,
                    "backup_bank_version": None,  # HBA 单镜像：如实留空
                    "health": health.value,
                    "health_detail": _health_detail(text),
                    "is_boot_device": (
                        "yes"
                        if bdf and bdf.lower() in boot_bdfs
                        else ("unknown" if not boot_bdfs else "no")
                    ),
                    "metadata": {
                        "logical_index": f"c{index}",
                        "sas_address": sas_address or "",
                    },
                }
            )
        if not devices:
            return AdapterResult.failed(
                ErrorCode.DEVICE_NOT_FOUND, "未发现任何 HBA 控制器", raw=listing.stdout[:2000]
            )
        return AdapterResult.ok(
            message=f"发现 {len(devices)} 个 HBA 控制器",
            raw=listing.stdout[:4000],
            payload={"devices": devices},
        )

    def _infer_controller_mode(self, text: str) -> ControllerMode:
        """如实推断控制器模式：**不假设**。识别不出即 ``UNKNOWN``（§8 R38 匹配需参与）。

        顺序是"显式字段 → RAID → HBA → IT"，两个细节都是现场踩出来的：

        * **能力开关行必须先剔除**：``storcli64 show all`` 里有一整段
          ``Deny SCSI Passthrough = No`` / ``Deny SMP Passthrough = No`` ——
          那是"不支持透传"的能力声明，裸搜 ``passthrough`` 会把一台纯 HBA 判成 IT 模式；
        * **HBA 要先于 IT**：三模 HBA（9500-8i）的工具输出写的是 ``Model = HBA 9500-8i``，
          而 Manifest 里声明的是 ``controller_modes: [HBA]``。若判成 IT，
          匹配阶段会因 ``IT != HBA`` 直接 BLOCK —— 卡看得见、却永远匹配不上固件。
        """
        if not text.strip():
            return ControllerMode.UNKNOWN
        haystack = _mode_haystack(text)
        explicit = re.search(r"Controller\s+Mode\s*[=:]\s*(\w+)", haystack, re.IGNORECASE)
        if explicit:
            value = explicit.group(1).upper()
            if value == "RAID":
                return ControllerMode.RAID
            if value == "HBA":
                return ControllerMode.HBA
            if value == "IT":
                return ControllerMode.IT
        if self._RAID_MODE_RE.search(haystack):
            return ControllerMode.RAID
        if self._HBA_MODE_RE.search(haystack):
            return ControllerMode.HBA
        if self._IT_MODE_RE.search(haystack):
            return ControllerMode.IT
        return ControllerMode.UNKNOWN

    def preflight(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """HBA 前置检查：**无阵列健康门槛**，改为控制器就绪 + 模式一致 + 目标卡在位。

        三点判据：

        1. 目标 BDF 仍在总线上（否则后续 flash 必然失败）；
        2. ``controller_mode`` 与 Manifest 声明一致（``RAID``/``IT`` 固件包不通用，§2.2）；
        3. 控制器状态无 ``failed/offline``（链路 degraded **不阻断**——直通模式下
           单盘链路降级不应阻止控制器固件升级，这与 RAID 的阵列门槛是不同语义）。
        """
        if not self.probe_pci_presence(device):
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 不在 PCI 总线上，禁止下发刷写"
            )
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 无法解析 cIndex"
            )

        declared = getattr(firmware, "controller_mode", None)
        declared_value = getattr(declared, "value", declared)
        if (
            declared_value
            and device.controller_mode is not ControllerMode.UNKNOWN
            and str(declared_value).upper() != device.controller_mode.value.upper()
        ):
            return AdapterResult.blocked(
                ErrorCode.CONTROLLER_MODE_MISMATCH,
                f"Manifest 声明模式 {declared_value} 与设备实测 {device.controller_mode.value} 不一致"
                "（RAID 与 IT 固件包不通用，§2.2）",
            )

        display = self._exec(_COMMANDS.display.format(c_index=index))
        if not display.is_success:
            return AdapterResult.blocked(
                ErrorCode.COMMAND_FAILED,
                f"无法读取 c{index} 控制器状态",
                raw=(display.stdout or display.stderr)[:2000],
            )
        if re.search(r"\b(failed|offline)\b", display.stdout, re.IGNORECASE):
            return AdapterResult.blocked(
                ErrorCode.ARRAY_DEGRADED,
                "HBA 控制器状态含 failed/offline，禁止刷写（先处置硬件）",
                raw=display.stdout[:2000],
            )
        return AdapterResult.ok(message=f"HBA c{index} 前置检查通过", raw=display.stdout[:2000])

    def backup(self, device: Device) -> AdapterResult:
        """``DISPLAY`` 快照 + 可选固件转储（HBA 无 VD/PD 拓扑，``config.txt`` 为控制器设置）。

        配置备份失败即 ``BACKUP_FAILED``（硬阻断：无现场快照 = 禁止刷写，§12）。
        """
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 无法解析 cIndex"
            )
        target_dir = self._backup_dir(device)
        if target_dir is None:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED, "未配置备份目录，禁止在无现场快照的情况下刷写（§12）"
            )

        display = self._exec(_COMMANDS.display.format(c_index=index))
        if not display.is_success:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                f"控制器设置快照失败（c{index}）：无现场快照即禁止刷写",
                raw=(display.stdout or display.stderr)[:2000],
            )
        # SAS 地址不必单独取：``storcli64 /cN show all`` 的明细里本来就有 ``SAS Address``
        # （曾经还要为 ``sas4ircu`` 跑一条 ``DISPLAY | grep -i sas``，那个工具已移除）。
        # 也不再单独落 ``sas_topology.txt`` —— 它与 ``config.txt`` / ``controller.txt``
        # 是同一份文本的第三份副本，白占磁盘还让人以为"有独立的拓扑快照"。
        target_dir.mkdir(parents=True, exist_ok=True)
        artifacts: list[Path] = [
            _write(target_dir / BACKUP_FILE_CONFIG, display.stdout),
            _write(target_dir / BACKUP_FILE_CONTROLLER, display.stdout),
            _write(
                target_dir / BACKUP_FILE_FIRMWARE_INFO,
                "\n".join(
                    [
                        f"device_id={device.device_id}",
                        f"device_type={device.device_type.value}",
                        f"controller_mode={device.controller_mode.value}",
                        f"pci_address={device.pci_address or ''}",
                        f"serial={device.serial or ''}",
                        f"controller_index=c{index}",
                        f"firmware_version={device.firmware_version or ''}",
                    ]
                )
                + "\n",
            ),
        ]
        dumped = self.dump_firmware(device)
        message = "控制器设置与链路拓扑快照完成"
        if dumped.is_success:
            artifacts.extend(dumped.artifacts)
            message += "；运行固件已转储并回收"
        else:
            message += "；运行固件转储不可用"

        return AdapterResult.ok(
            message=message,
            raw=display.stdout[:4000],
            artifacts=tuple(artifacts),
            payload={"config_text": display.stdout},
        )

    def upload(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """SFTP 上传固件到白名单目录，远端复算 SHA256（复用基类唯一实现，§18 第 3/6 条）。"""
        return self._upload_firmware(device, firmware)

    def upgrade(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """提交-轮询执行 ``DOWNLOAD``（§15.3）；flash 前必须复校远端哈希。

        调用本方法即代表**越过 FLASH_BOUNDARY**：此后的失败按"设备已被写操作触碰"处理（约束 5）。
        """
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 无法解析 cIndex"
            )

        remote_fw = self._remote_firmware_path(firmware)
        if remote_fw is None:
            return AdapterResult.blocked(
                ErrorCode.FW_MISSING, "未登记本次任务的上传路径，禁止无目标地下发 flash"
            )
        verify = self._verify_remote_sha256(remote_fw, firmware.firmware.sha256)
        if verify is not None:
            return verify

        command = self.flash_command_template(_COMMANDS.flash).format(
            c_index=index, remote_fw=shlex.quote(remote_fw)
        )
        return self._submit_and_poll(command, device=device, what="hba-flash")

    def verify(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """升级验证（HBA 版三重判据）：版本达目标 + 控制器无 failed/offline + 拓扑未漂移。

        **不含阵列 Optimal 判定** —— HBA 无阵列，强套 RAID 判据会把正常直通卡判失败。
        """
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 无法解析 cIndex"
            )

        display = self._exec(_COMMANDS.display.format(c_index=index))
        if not display.is_success:
            return display
        actual = self.extract_firmware_version(display.stdout)
        expected = firmware.verify.expected_version
        if not actual:
            return AdapterResult.failed(
                ErrorCode.VERSION_UNPARSABLE,
                f"升级后版本串无法解析（fail-closed，不猜测）：{display.stdout[:200]!r}",
                raw=display.stdout[:2000],
            )
        order = version_compare(actual, expected)
        if order.error_code is not None:
            return AdapterResult.failed(
                ErrorCode.VERSION_UNPARSABLE,
                f"升级后版本串无法解析：{actual!r}",
                raw=display.stdout[:2000],
            )
        if order.order != 0:
            return AdapterResult.failed(
                ErrorCode.VERIFY_VERSION_MISMATCH,
                f"升级后版本 {actual} 未达目标 {expected}",
                raw=display.stdout[:2000],
            )
        if re.search(r"\b(failed|offline)\b", display.stdout, re.IGNORECASE):
            return AdapterResult.failed(
                ErrorCode.ARRAY_DEGRADED,
                "升级后控制器状态异常（failed/offline）",
                raw=display.stdout[:2000],
            )
        snapshot = self._read_config_snapshot(device)
        if snapshot:
            drift = _topology_drift(snapshot, display.stdout)
            if drift:
                return AdapterResult.failed(
                    ErrorCode.CONFIG_DRIFT,
                    f"升级后配置拓扑漂移：{drift}",
                    raw=display.stdout[:2000],
                )
        return AdapterResult.ok(message=f"升级验证通过：{actual}", raw=display.stdout[:2000])

    # ==================================================================
    # 回滚（HBA 仅镜像路径；无 bank）
    # ==================================================================
    #     def rollback_supported(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
    #         """运行时能力确认：有仓库镜像或可转储 → 支持（类型 B）；否则类型 C。

    #         **不得**因"工具支持 DOWNLOAD 命令"就宣告支持 —— 支持的是"有固件可回滚"。
    #         """
    #         if firmware.rollback.supported and (
    #             firmware.rollback.firmware_file is not None or self.capabilities().supports_dump_firmware
    #         ):
    #             return AdapterResult.ok(message="HBA 支持镜像路径回滚（仓库镜像或现场转储）")
    #         return AdapterResult.not_supported(
    #             ErrorCode.ROLLBACK_NO_ARTIFACT,
    #             "HBA 无 bank 且无仓库回滚镜像：该设备升级失败后无法自动回滚（类型 C）",
    #         )

    #     def rollback_preflight(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
    #         """§17.2 独立回滚预检（HBA 版）：

    #         * 固件版本须等于 ``original_version`` 所属序列 —— 由上层比对，此处只保证**固件可得**；
    #         * **不走 bank 路径**：HBA 无 bank，若上层误选 bank 路径须显式拒绝（防虚假回滚）；
    #         * 目标卡仍在总线上、工具可用、cIndex 重新解析一致。
    #         """
    #         original = device.firmware_version
    #         if not original:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED, "缺少 original_version 基准，无法确认回滚目标"
    #             )
    #         if firmware.rollback.prefer_backup_bank:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                 "HBA 单镜像无 backup bank，Manifest 声明 prefer_backup_bank 属契约违约（§9.4）",
    #             )
    #         if not self.probe_pci_presence(device):
    #             return AdapterResult.failed(
    #                 ErrorCode.DEVICE_LOST, f"{device.device_id} 已不在 PCI 总线，回滚预检失败"
    #             )
    #         index = self._index_for(device)
    #         if index is None:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED, f"{device.device_id} 无法解析 cIndex"
    #             )
    #         has_repo = firmware.rollback.firmware_file is not None
    #         has_dump = (self._backup_dir(device) or Path()) / BACKUP_FILE_RUNNING_FW
    #         if not has_repo and not (has_dump and has_dump.is_file()):
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_NO_ARTIFACT, "既无仓库回滚镜像也无现场转储镜像，回滚固件缺失"
    #             )
    #         return AdapterResult.ok(
    #             message=f"HBA 回滚预检通过（c{index}，original={original}）",
    #             payload={"controller_index": f"c{index}"},
    #         )

    #     def rollback(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
    #         """执行镜像路径回滚（HBA 无 bank 分支）。"""
    #         if firmware.rollback.prefer_backup_bank:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED, "HBA 无 backup bank，拒绝 bank 路径回滚（防虚假回滚）"
    #             )
    #         return self.rollback_via_image(device, firmware)

    #     def rollback_via_image(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
    #         """重刷回滚镜像（须已上传到白名单目录，§15.1 第 4 步）。"""
    #         index = self._index_for(device)
    #         if index is None:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED, f"{device.device_id} 无法解析 cIndex"
    #             )
    #         remote_fw = self._remote_rollback_path()
    #         if remote_fw is None:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_NO_ARTIFACT, "未找到已上传的回滚镜像，无法执行镜像路径回滚"
    #             )
    #         expected = firmware.rollback.sha256
    #         if expected:
    #             verify = self._verify_remote_sha256(remote_fw, expected)
    #             if verify is not None:
    #                 return verify
    #         command = self.flash_command_template(_COMMANDS.flash).format(
    #             c_index=index, remote_fw=shlex.quote(remote_fw)
    #         )
    #         return self._submit_and_poll(command, device=device, what="hba-rollback")

    #     def verify_rollback(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
    #         """双条件：``== original_version`` 且 ``!= target_version``，外加拓扑比对（§10.3）。

    #         HBA 场景的虚假回滚形态与 RAID 不同：``DOWNLOAD`` 返回 0 但固件未真正写回
    #         （例如卡处于只读/保护态），此时版本仍等于 target —— 双条件第二项专门拦这种。
    #         """
    #         index = self._index_for(device)
    #         if index is None:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH, f"{device.device_id} 无法解析 cIndex"
    #             )
    #         display = self._exec(_COMMANDS.display.format(c_index=index))
    #         if not display.is_success:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH, "回滚后无法读取控制器状态", raw=display.stdout
    #             )
    #         actual = self.extract_firmware_version(display.stdout)
    #         original = device.firmware_version
    #         target = firmware.target_version
    #         if not actual or not original:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH,
    #                 f"回滚后版本无法判定：actual={actual!r} original={original!r}（fail-closed）",
    #             )
    #         to_original = version_compare(actual, original)
    #         to_target = version_compare(actual, target)
    #         if to_original.error_code is not None or to_target.error_code is not None:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH, f"回滚后版本串无法解析：{actual!r}"
    #             )
    #         if to_original.order != 0:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH, f"回滚后版本 {actual} ≠ original_version {original}"
    #             )
    #         if to_target.order == 0:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH,
    #                 f"回滚后版本仍等于 target_version {target}（虚假回滚：命令返回 0 但固件未变）",
    #             )
    #         snapshot = self._read_config_snapshot(device)
    #         if snapshot:
    #             drift = _topology_drift(snapshot, display.stdout)
    #             if drift:
    #                 return AdapterResult.failed(
    #                     ErrorCode.CONFIG_DRIFT, f"回滚后配置拓扑漂移：{drift}", raw=display.stdout[:2000]
    #                 )
    #         return AdapterResult.ok(message=f"回滚验证通过：版本已回到 {actual}（≠ 目标 {target}）")

    # ==================================================================
    # 双镜像（HBA 明确不支持 —— 如实声明，不伪造）
    # ==================================================================
    #     def has_dual_image(self, device: Device) -> bool:
    #         """HBA 固件为单镜像，恒 ``False``。

    #         这里**不做命令探测**：HBA 固件是单镜像，用文本嗅探猜"dualimage"会误判，
    #         而误判的代价是回滚决策表选中不可用的 bank 路径 → 虚假回滚。
    #         """
    #         return False

    #     def backup_bank_version(self, device: Device) -> str | None:
    #         """HBA 无 backup bank，恒 ``None``（**不得**返回当前版本充数）。"""
    #         return None

    #     def rollback_via_backup_image(self, device: Device) -> AdapterResult:
    #         """HBA 不支持 bank 切换：明确 ``NOT_SUPPORTED`` 而非静默返回成功。"""
    #         return AdapterResult.not_supported(
    #             ErrorCode.ROLLBACK_NO_ARTIFACT, "HBA 单镜像无 backup bank，不支持切 bank 回滚"
    #         )

    def dump_firmware(self, device: Device) -> AdapterResult:
        """转储运行固件并**立即 SFTP 回收到主控** + 主控侧复算 SHA256（§12 / §18 第 4 条）。

        **本 Adapter 目前恒返回 ``not_supported``**：storcli 没有"把卡上固件读回文件"的
        命令（见 ``_COMMANDS.dump_fw`` 的说明），这里一条命令都不下发就退出 ——
        旧实现在**备份态**下发 ``download file=… nodelay``，那是写命令，方向与状态都不对。
        """
        if not _COMMANDS.dump_fw:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT,
                "本 Adapter 未实现固件转储（storcli 无固件读回命令）",
            )
        index = self._index_for(device)
        if index is None:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, f"{device.device_id} 无法解析 cIndex，无法转储"
            )
        target_dir = self._backup_dir(device)
        remote_dir = self._remote_task_dir()
        if target_dir is None or remote_dir is None:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, "缺少备份目录或远端工作目录，无法转储固件"
            )
        # 本 Adapter 目前 ``_COMMANDS.dump_fw`` 为空、走不到这里；仍然先建目录 ——
        # 转储在 BACKUP 阶段下发，而任务目录要到 UPLOAD 阶段才创建（V1.23 现场：
        # JOB-20260930T031548 的 ``Directory does not exist``）。
        prepared = self._ensure_remote_task_dir()
        if not prepared.is_success:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT,
                f"远端工作目录不可用，无法转储固件：{prepared.message}",
            )
        remote_dump = f"{remote_dir}/{BACKUP_FILE_RUNNING_FW}"
        result = self._exec(
            _COMMANDS.dump_fw.format(c_index=index, remote_fw=shlex.quote(remote_dump)),
            timeout=self._settings.timeout.command_timeout if self._settings is not None else None,
        )
        if not result.is_success:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT,
                "HBA 固件转储命令失败",
                raw=(result.stdout or result.stderr)[:2000],
            )
        # 转储镜像必须回到主控：留在目标机 /tmp 的重启即失效（§12 硬约束）
        target_dir.mkdir(parents=True, exist_ok=True)
        local_path = target_dir / BACKUP_FILE_RUNNING_FW
        downloaded = self._sftp.download(remote_dump, local_path)
        if not downloaded.is_success:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, f"转储镜像回收失败：{downloaded.message}"
            )
        digest = sha256_file(local_path)
        sha_path = target_dir / "running_fw.sha256"
        _write(sha_path, f"{digest}  {BACKUP_FILE_RUNNING_FW}\n")
        return AdapterResult.ok(
            message="运行固件已转储并回收至主控",
            artifacts=(local_path, sha_path),
            payload={"sha256": digest},
        )

    # ==================================================================
    # 能力与解析工具
    # ==================================================================
    def capabilities(self) -> AdapterCapabilities:
        """HBA 能力如实声明：**无**双镜像 / **无** bank 切换（§9.4）。

        ⚠️ ``supports_dump_firmware=True`` 与 :meth:`dump_firmware` 恒返回
        ``not_supported`` **不一致**，这是刻意保留的（详见技能 §7.19）：
        改成 False 会改变 Broadcom 型号的能力判定口径，属产品口径变更，
        需显式拍板后再动。
        """
        return AdapterCapabilities(
            supports_dump_firmware=True,
            supports_dual_image=False,
            supports_backup_bank_rollback=False,
            requires_reboot_for_activation=False,
        )

    @classmethod
    def map_health(cls, text: str) -> HealthStatus:
        """HBA 健康映射：控制器就绪 + 无 failed/offline 链路 → ``OPTIMAL``。

        注意与 RAID 侧语义差异：这里**没有** ``REBUILDING``（直通模式无重建概念），
        出现 rebuild 字样只可能是误读输出，按 ``UNKNOWN`` 处理更安全。
        """
        lowered = (text or "").lower()
        if not lowered.strip():
            return HealthStatus.UNKNOWN
        if any(word in lowered for word in ("failed", "offline")):
            return HealthStatus.FAILED
        # ``storcli64`` 的健康口径是 ``Controller Status = OK`` / ``Status = Success``，
        # 这些词都不在 _HEALTHY_WORDS 里 —— 不加这一档，storcli 管理的 HBA 会全是"未知"。
        # 刻意用正则匹配**字段行**而不是给 _HEALTHY_WORDS 加 "ok"：后者是子串匹配，
        # "ok" 会命中 broken / token / look 之类的词。
        if re.search(
            r"^\s*(?:Controller\s+)?Status\s*[=:]\s*(?:OK|Success|Optimal|Healthy)\s*$",
            text,
            re.IGNORECASE | re.MULTILINE,
        ):
            return HealthStatus.OPTIMAL
        if any(word in lowered for word in ("degraded", "down")):
            return HealthStatus.DEGRADED
        if any(word in lowered for word in cls._HEALTHY_WORDS):
            return HealthStatus.OPTIMAL
        return HealthStatus.UNKNOWN

    # ==================================================================
    # 内部：定位与本地快照
    # ==================================================================
    def _index_for(self, device: Device) -> int | None:
        """取设备本次执行的 cIndex（优先用发现快照，缺失则反查）。

        取数字走共享的 :func:`~firmware_manager.identity.controller_index_number`
        —— 别再写 ``^[cC](\\d+)$`` + ``str(payload)[1:]``：那套写法只在
        "编号恰好是 cN" 时成立，换个产品线（``psw0`` / ``shca0``）就会切错前缀。
        """
        number = controller_index_number(device.controller_index_raw)
        if number is not None:
            return number
        if device.pci_address:
            resolved = self.resolve_controller_index(device.pci_address)
            if resolved.is_success:
                return controller_index_number(str(resolved.payload["controller_index"]))
        return None

    def _backup_dir(self, device: Device) -> Path | None:
        """主控侧备份目录：优先用 Core 绑定的显式目录，否则由布局推导（§12）。"""
        if self._context.backup_dir is not None:
            return self._context.backup_dir
        layout = self._context.layout
        job_id = self._context.job_id
        if layout is None or not job_id:
            return None
        return layout.device_backup_dir(str(job_id), device.host_id, str(device.device_id))

    def _read_config_snapshot(self, device: Device) -> str | None:
        """读取备份的控制器设置快照（用于升级前后的拓扑漂移比对）。"""
        target_dir = self._backup_dir(device)
        if target_dir is None:
            return None
        config = target_dir / BACKUP_FILE_CONFIG
        if not config.is_file():
            return None
        return config.read_text(encoding="utf-8", errors="replace")

    # ``_boot_device_bdfs`` 已上移到 ``DeviceAdapter``：它是**主机属性**（"这台机器从哪块盘
    # 启动"），与厂商无关。此前 broadcom/raid、broadcom/hba、linkdata/raid、raid_common
    # 各抄了一份逐字相同的实现 —— 一台同时插 RAID 与 HBA 的机器会把同一条 ``lsblk``
    # 跑 2~4 遍。基类那一份还会走主机级探测缓存，全机只跑一次
    # （见 ``adapters/host_probe.py``）。要改行为请改基类，别再在这里补一份。


# ======================================================================
# 模块级解析工具
# ======================================================================
_LIST_ENTRY_RE: Final[re.Pattern[str]] = re.compile(r"^(?:Controller\s*=\s*|[Ii]nitiator\s+)(\d+)")
_SAS_ADDR_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:SAS\s+Address|SASAddress)\s*[=:]\s*([0-9A-Fa-f]{8,})", re.IGNORECASE
)

#: "能力开关"行：``Deny SCSI Passthrough = No`` / ``Support Shield State = No`` 等。
#: 判控制器模式前必须先剔除 —— 这些行里的 ``passthrough`` 说的是"不支持透传"，
#: 与"卡处于 IT 直通模式"完全无关，混在一起会把纯 HBA 判成 IT。
_CAPABILITY_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:Deny|Support|Allow|Enable|Disable)\w*\b[^=:]*[=:]\s*(?:No|Yes|Not\s+Supported)\s*$",
    re.IGNORECASE,
)


def _mode_haystack(text: str) -> str:
    """判控制器模式用的文本：剔掉能力开关行（见 :data:`_CAPABILITY_LINE_RE`）。"""
    return "\n".join(
        line for line in (text or "").splitlines() if not _CAPABILITY_LINE_RE.match(line)
    )


def _iter_list_entries(text: str) -> list[tuple[int, str | None]]:
    """把工具输出切成 ``(cIndex, sas_address)`` 列表，保持出现顺序，**按索引去重**。

    去重是必需的：``storcli64 /call show all`` 对单张卡会打印**两段** ``Controller = 0``
    （开头一行汇总 + ``Basics`` 段一行），不去重就会把同一张卡报成"发现 2 个控制器"，
    设备页出现两条一模一样的记录（``device_id`` 相同，后一条还会覆盖前一条）。

    去重时**合并而不是丢弃后者**：SAS 地址出现在 ``Basics`` 段（第二段之后），
    只保留第一段的话 SAS 地址就永远是空的（那一列在界面上是"排障用"的关键信息）。
    """
    order: list[int] = []
    sas_by_index: dict[int, str | None] = {}
    current: int | None = None
    for line in (text or "").splitlines():
        header = _LIST_ENTRY_RE.search(line.strip())
        if header:
            current = int(header.group(1))
            if current not in sas_by_index:
                order.append(current)
                sas_by_index[current] = None
            continue
        if current is None:
            continue
        found = _SAS_ADDR_RE.search(line)
        if found and sas_by_index.get(current) is None:
            sas_by_index[current] = found.group(1)
    if order:
        return [(index, sas_by_index[index]) for index in order]
    # 退化：输出无 ``Controller = N`` 分节时，按出现的 cN 逐个尝试，避免漏发现
    fallback: list[tuple[int, str | None]] = []
    for match in re.finditer(r"\bc(\d+)\b", text or "", re.IGNORECASE):
        index = int(match.group(1))
        if index not in [item[0] for item in fallback]:
            fallback.append((index, None))
    return fallback


def _block_pci_address(listing_text: str, index: int) -> str | None:
    """按控制器编号取它**自己那一段**里的 PCI 地址（多控制器机器的兜底）。

    明细命令（``/cN show all``）失败或没打 BDF 时，只能退回汇总输出；这时必须
    按块取，不能用全文第一个 —— 后者会给所有控制器同一个地址。
    """
    block = controller_block_of_index(listing_text, index)
    return find_pci_address(block) if block else None


def _first_match(text: str, pattern: re.Pattern[str]) -> str | None:
    match = pattern.search(text or "")
    return match.group(1) if match else None


def _first_version(text: str) -> str | None:
    """取输出中第一个可解析版本串（HBA 输出字段名不固定时的兜底）。"""
    for line in (text or "").splitlines():
        for token in re.findall(r"\d+[0-9A-Za-z._-]*", line):
            if is_parsable_version(token):
                return token
    return None


def _clean(value: str | None) -> str | None:
    """清洗解析出的字段（去空白与常见尾随标点），空串归一为 ``None``。"""
    if value is None:
        return None
    cleaned = value.strip().strip(",;")
    return cleaned or None


def _health_detail(text: str) -> str | None:
    match = re.search(r"(?:Status|State)\s*[=:]\s*(\w+)", text or "", re.IGNORECASE)
    return match.group(1) if match else None


def _topology_drift(before: str, after: str) -> str | None:
    """比对升级前后的控制器设置拓扑指纹，返回漂移描述（无漂移返回 ``None``）。"""
    old = _topology_signature(before)
    new = _topology_signature(after)
    if not old or not new:
        return None
    missing = sorted(old - new)
    if missing:
        return f"原有条目丢失：{missing}"
    return None


def _topology_signature(text: str) -> set[str]:
    """拓扑指纹：PHY / 端口 / 链路速率条目集合（HBA 无 VD，故取链路拓扑）。"""
    signature: set[str] = set()
    for match in re.finditer(
        r"\b(?:PHY|Port|Link)\s*(?:ID)?\s*[=:]?\s*(\d+)", text or "", re.IGNORECASE
    ):
        signature.add(f"phy:{match.group(1)}")
    for match in re.finditer(r"(\d+(?:\.\d+)?)\s*Gbps", text or "", re.IGNORECASE):
        signature.add(f"link:{match.group(1)}")
    return signature


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # ``newline=""``：产物按 LF 落盘，跨平台字节一致（见仓库根 .gitattributes）
    path.write_text(text, encoding="utf-8", newline="")
    return path
