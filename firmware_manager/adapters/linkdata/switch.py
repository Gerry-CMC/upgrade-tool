"""PCIe Switch（Stars C82 PSW 系列）—— ``ps3cli`` 的 ``/psw{c_index}`` 子命令族。

**与 RAID / HBA 的区别**：Switch 用**独立的一族子命令**，控制器编号写在
``/pswx`` 而不是 ``/cx``：

* 刷写：``ps3cli /psw{c_index} download file=<path> [fwtype=<val>] [ResetNow]``
  —— 与 ``/cx download file=`` 同形，只是编址不同；
* 转储：``ps3cli /psw{c_index} upload fw file=<path>`` —— 方向与刷写相反（卡 → 主机）；
* 没有 ``/pswx show all``，发现要另想办法（见下）。

**发现方式**：Switch **不参与** ``lspci`` 的 class code 自动发现（PCIe 桥类 0604
在每台机器上都有几十个根端口，映射成 switch 会把主板芯片组全扫成设备）。
因此它的发现入口只能是 ``products.yaml`` 的 ``pci_ids`` 精确命中 ——
由 :class:`~firmware_manager.core.discovery.engine.DiscoveryEngine` 的
``_reconcile_with_catalog`` 按 PCI ID 定类型，本类的 ``discover()`` 因此可以
**只做"确认这些卡在不在"**，不负责产出型号名。

⚠️ **编号不再是写死的 ``psw0``**（2026-10-08）：旧实现开局就下发
``ps3cli /psw0 show all``，再拿 ``for index in range(8)`` 去文本里找
``pswN`` 字样 —— 既是"写死 p0"，又决定了它**永远只能认出一台 Switch**。
现在改为**从 0 起逐个探测 ``/psw{n} show all``、首个失败即停**：
实际有几台 Switch 由卡自己决定，工具不预设数量。

⚠️ **未在真机验证**：没有 C82 PSW 硬件，也没有可用的 Switch 命令输出样本。
``discover`` / ``preflight`` / ``upgrade`` 的命令与解析都是**照厂商命令表写的**，
上生产前必须由有硬件的人对照 ``ps3cli /pswx help`` 复核一遍。

⚠️ **已知能力缺口（如实记录，不猜）**：``discover()`` 的 ``device_id`` 需要
``pci_address`` / ``serial`` / ``board_id`` 三者之一，而这三者都只能从 ``/pswN``
输出里解析。若某版 ps3cli 的输出里一个都读不到，本类**不再吐出一条身份不全的设备**
（那会让 ``to_devices`` 抛 ``ValueError``，把**整台机器**的发现一起带走），
而是返回 ``DEVICE_NOT_FOUND`` 并说明原因 —— 上层随即退回 ``lspci`` 只读兜底，
至少能在设备表里看见这张卡（BDF + PCI ID），而不是"这台机器什么都没有"。
"""

from __future__ import annotations

from typing import Any

from ...constants import DeviceType, ErrorCode
from ...core.models.adapter_result import AdapterResult
from ...core.models.device import Device
from ..parsing import (
    bdf_matches,
    find_pci_address,
    find_serial,
    infer_vendor_model,
    lspci_presence_command,
    normalize_or_none,
)
from ..registry import register_adapter
from .raid import LinkdataRAIDAdapter

__all__ = ["Ps3SwitchAdapter"]

#: ``/pswN`` 编号**探测上界**（安全上限，**不是**写死的设备数）。
#:
#: 探测是"从 0 起逐个问、首个失败即停"，所以真实设备数由卡自己决定；
#: 这个上限只防"某版工具对不存在的编号也返回 0"导致无限探测。
_MAX_PSW_PROBES = 16


@register_adapter
class Ps3SwitchAdapter(LinkdataRAIDAdapter):
    """Stars C82 PSW 系列 PCIe Switch（``ps3cli /pswx …``）。"""

    name = "Ps3SwitchAdapter"
    supported_device_types = (DeviceType.SWITCH.value,)

    #: Switch 的编址前缀是 ``/psw`` 而不是 ``/c``（厂商命令表 §switch）。
    #: **发现期别名、执行期反查结果、目录名短标识三处共用它** ——
    #: 三处若不同源，刷写前的 cIndex 复校会拿 ``c0`` 与 ``psw0`` 相比，
    #: 把一张正常的卡判成 ``CONTROLLER_INDEX_DRIFT`` 挡在刷写之前。
    index_prefix = "psw"

    #: ⚠️ ``/pswx show all`` 与 ``/pswx show`` **不在本版 ps3cli 的帮助页里**
    #: （``/pswx`` 族有 ``show version`` / ``show mfginfo`` / ``show pcieswinfo`` /
    #: ``show activefw`` … 但没有裸的 ``show all``），所以下面这条目前必然失败、
    #: 退到 lspci 只读兜底。**换成哪一条需要现场实测**（要看到真实输出
    #: 才能写解析），不要照 ``/cx`` 的写法猜。
    _CMD_SHOW_ALL = "ps3cli /psw{c_index} show all"
    _CMD_SHOW_CTRL = "ps3cli /psw{c_index} show"
    _CMD_FLASH = "ps3cli /psw{c_index} download file={remote_fw} fwtype=4"
    #: CPLD 组件的内置模板 —— Switch 的编址前缀是 /psw。
    #: 依据同上：ps3cli 帮助页 ps3cli /pswx download cpld file=<filepath>。
    _CMD_FLASH_CPLD = "ps3cli /psw{c_index} download cpld file={remote_fw}"
    #: 转储**当前运行固件**：与 ``/cx`` 同一条口径 —— ``upload`` 是**卡 → 主机**的读命令
    #: （``/pswx upload fw file=<filepath>`` → "Upload FW image from the PCIe Switch to the
    #: specified file"）。旧值 ``download file=… fwtype=4 nosigchk`` 方向反了：
    #: 那是"往 Switch 里刷镜像"，写在备份态属于**状态与命令不匹配**。
    _CMD_DUMP_FW = "ps3cli /psw{c_index} upload fw file={remote_fw}"

    #: 本窗口内枚举到的 ``[(编号, /pswN show all 输出)]``（``None`` = 尚未枚举）。
    #: 与父类的 ``_controller_detail_cache`` 同一性质：一次刷写前校验窗口里
    #: ``resolve_controller_index`` 与 ``controller_binding_of`` 问的是同一批输出，
    #: 不缓存就会把同一串命令连发两遍；窗口边界由 ``reset_controller_snapshot`` 切分。
    _psw_cache: list[tuple[int, str]] | None = None

    # ==================================================================
    # 枚举实际存在的 Switch（**编号由卡自己决定**）
    # ==================================================================
    def _psw_outputs(self) -> list[tuple[int, str]]:
        """逐个 ``/psw{n} show all`` 枚举真实存在的 Switch；**首个失败即停**。

        为什么不是"先读一张汇总表再按编号逐台查"：本版 ps3cli 的 ``/pswx`` 族里
        **没有**可用的汇总命令（见 :attr:`_CMD_SHOW_ALL` 的说明），所以编号只能
        从 0 起**问出来**。停在第几个由工具自己回答（不存在即失败/空输出），
        不是由代码写死一个数量。
        """
        if self._psw_cache is not None:
            return self._psw_cache
        outputs: list[tuple[int, str]] = []
        for index in range(_MAX_PSW_PROBES):
            shown = self._exec(self._CMD_SHOW_ALL.format(c_index=index))
            text = (shown.stdout or "") if shown.is_success else ""
            if not text.strip():
                break
            outputs.append((index, text))
        self._psw_cache = outputs
        return outputs

    def reset_controller_snapshot(self) -> None:
        """清空枚举快照 —— 由 ``TaskRunner._upgrade`` 在进入刷写前校验窗口时调用。

        必须**连父类的缓存一起清**（Switch 的编号反查走的是自己那份枚举，
        而 ``_controller_detail_cache`` 仍被父类方法使用）：
        不清就等于"拿发现期的旧输出跟自己比"，``CONTROLLER_INDEX_DRIFT`` 永远报不出来。
        """
        super().reset_controller_snapshot()
        self._psw_cache = None

    def _psw_match(self, pci_address: str) -> tuple[int, str] | None:
        """在枚举结果里定位持有该 BDF 的 Switch；定位不到返回 ``None``（禁止 0 兜底）。"""
        target = normalize_or_none(pci_address or "")
        if target is None:
            return None
        for index, text in self._psw_outputs():
            found = find_pci_address(text)
            if found is not None and bdf_matches(found, target):
                return (index, text)
        return None

    # ==================================================================
    # 定位与绑定（覆写父类：Switch 走 ``/psw`` 族，不是 ``/call show all``）
    # ==================================================================
    def resolve_controller_index(self, pci_address: str) -> AdapterResult:
        """``/pswN show all`` 输出里的 PCI 地址 → ``pswN`` 反查（**不猜编号**）。

        覆写理由：父类走的是 ``ps3cli /call show all``（``/cN`` 族的口径），
        对 Switch 是**另一个命令族**；且父类返回的前缀固定为 ``c``，
        与发现期别名 ``psw0`` 不同源 → 必然误报 ``CONTROLLER_INDEX_DRIFT``。
        """
        if normalize_or_none(pci_address or "") is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                f"非法 PCI 地址：{pci_address!r}，无法反查 Switch 编号（禁止用 psw0 兜底）",
            )
        hit = self._psw_match(pci_address)
        if hit is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                f"ps3cli /pswN 输出中未找到 PCI 地址 {pci_address} 对应的 Switch（禁止用 psw0 兜底）",
                raw="\n".join(text for _index, text in self._psw_outputs())[:2000],
            )
        index, _text = hit
        alias = f"{self.index_prefix}{index}"
        return AdapterResult.ok(
            message=f"Switch 编号反查成功：{pci_address} → {alias}",
            payload={"controller_index": alias, "pci_address": pci_address},
        )

    def controller_binding_of(self, pci_address: str) -> dict[str, str] | None:
        """``BDF → {pswN, 型号, 序列号}`` —— 刷写前"刷的是哪一张"的留痕证据。

        覆写理由同 :meth:`resolve_controller_index`：证据必须来自**同一族**命令的输出，
        且前缀要与发现期一致（``psw``），否则绑定复核会拿 ``c0`` 与 ``psw0`` 相比而误阻断。
        """
        hit = self._psw_match(pci_address)
        if hit is None:
            return None
        index, text = hit
        vendor, model = infer_vendor_model(text, default_vendor="Linkdata")
        binding = {
            "controller_index": f"{self.index_prefix}{index}",
            "pci_address": normalize_or_none(pci_address or "") or "",
        }
        if model:
            binding["model"] = model
        if vendor:
            binding["vendor"] = vendor
        serial = find_serial(text)
        if serial:
            binding["serial"] = serial
        return binding

    # ==================================================================
    # 发现
    # ==================================================================
    def discover(self) -> AdapterResult:
        """Switch 的发现：**按实际探测到的 ``/pswN`` 逐台产出**，只确认"卡在不在"。

        ``_reconcile_with_catalog`` 已按 ``products.yaml`` 的 ``pci_ids`` 给出型号与
        类型，本方法只需要证明"这张卡确实还在总线上"。找不到任何控制器时返回
        ``DEVICE_NOT_FOUND``，让上层退到 lspci 只读兜底（那至少能显示 BDF）。

        **身份不全的条目一律不产出**：``Device`` 要求
        ``pci_address`` / ``serial`` / ``board_id`` 至少一项，而 ``to_devices`` 是
        **整批 fail-fast** —— 混进一条没有身份的条目，代价是整台机器一个设备都留不下
        （旧实现在这里连编号形态都不对，双重失败）。
        """
        outputs = self._psw_outputs()
        if not outputs:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                "未发现任何 PCIe Switch 控制器（ps3cli /psw0 show all 未成功）",
                raw="",
            )
        devices: list[dict[str, Any]] = []
        identity_missing: list[str] = []
        for index, text in outputs:
            bdf = find_pci_address(text)
            serial = find_serial(text)
            if not bdf and not serial:
                identity_missing.append(f"psw{index}")
                continue
            entry: dict[str, Any] = {
                "device_type": DeviceType.SWITCH.value,
                "controller_index_raw": f"{self.index_prefix}{index}",
                "adapter": self.name,
                "metadata": {
                    "controller_index_raw": f"{self.index_prefix}{index}",
                    "source": "ps3cli/psw",
                },
            }
            if bdf:
                entry["pci_address"] = bdf
            if serial:
                entry["serial"] = serial
            devices.append(entry)
        if not devices:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                "ps3cli /pswN 有输出，但读不到 PCI 地址或序列号，无法建立稳定身份"
                f"（{('、'.join(identity_missing)) or '全部编号'}）—— 退回 lspci 只读发现",
                raw="\n".join(text for _index, text in outputs)[:2000],
            )
        return AdapterResult.ok(
            message=f"发现 {len(devices)} 个 PCIe Switch 控制器",
            raw="\n".join(text for _index, text in outputs)[:8000],
            payload={"devices": devices},
        )

    def probe_pci_presence(self, device: Device) -> bool:
        """Switch 的存在性判据仍是 BDF（与其它类型一致）。"""
        if not device.pci_address:
            return True
        result = self._exec(lspci_presence_command(device.pci_address))
        if not result.is_success:
            return True
        target = device.pci_address.lower()
        for line in result.stdout.splitlines():
            match = self._BDF_IN_LSPCI_RE.match(line.strip())
            if match and match.group(1).lower() == target:
                return True
        return False
