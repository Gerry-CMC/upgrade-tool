"""PCIe Switch（Stars C82 PSW 系列）—— ``ps3cli`` 的 ``/psw{c_index}`` 子命令族。

**与 RAID / HBA 的区别**：Switch 用**独立的一族子命令**，控制器编号写在
``/pswx`` 而不是 ``/cx``：

* 刷写：``ps3cli /psw{c_index} download file=<path> [fwtype=<val>] [ResetNow]``
  —— 与 ``/cx download file=`` 同形，只是编址不同；
* 转储：``ps3cli /psw{c_index} upload fw file=<path>`` —— 方向与刷写相反（卡 → 主机）；
* 没有 ``/pswx show all``（见下）。

**发现方式**：Switch **不参与** ``lspci`` 的 class code 自动发现（PCIe 桥类 0604
在每台机器上都有几十个根端口，映射成 switch 会把主板芯片组全扫成设备）。
因此它的发现入口只能是 ``products.yaml`` 的 ``pci_ids`` 精确命中 ——
由 :class:`~firmware_manager.core.discovery.engine.DiscoveryEngine` 的
``_reconcile_with_catalog`` 按 PCI ID 定类型，本类的 ``discover()`` 因此可以
**只做"确认这些卡在不在"**，不负责产出型号名。

**真机取证（2026-12-28，srv-010 / 172.17.235.251 / ps3cli 3.9.0.4，
PCIe Switch 0 = 0000:23:00.0，lspci ``1eb6:6011``）**：

* ``ps3cli /pswN show all`` 与 ``ps3cli /pswN show`` **都不存在**：退出码 **1** +
  整页帮助。旧实现把它当明细命令 → 枚举在第 0 个编号就失败 → 一台在位的 Switch
  被报成 ``UNSUPPORTED``（现场原话："lspci 枚举到了、ps3cli 没认出它"）。
* 真实可用的只读子命令（rc=0）：
  - ``ps3cli /pswN show pcieswinfo`` —— 头部 ``PCIe Switch N (0000:bb:dd.f):``，
    正文 ``Status = Success`` / ``Vendor Name`` / ``Product Name`` /
    ``Vendor ID`` / ``Device ID`` / ``SubVendor ID`` / ``SubDevice ID`` /
    ``FW Version``（本机 ``3.8.0.4``）。**身份、型号、当前版本都在这条里**；
  - ``ps3cli /pswN show mfginfo`` —— 表格 ``|Serial Number |P0201…|``（SSN）；
  - ``ps3cli /pswN show version`` —— Active Firmware（``ver 3.8.0.4``）等；
  - ``ps3cli /pswN show termlog``（备份旁证）、``show activefw``（当前 bank）。
* 不存在的编号：``ps3cli /psw1 show pcieswinfo`` → **rc=1**，正文
  ``Status = Failure`` / ``Pcie switch not found(PS3LIB_ERRNO_PSW_NOT_FOUND …)``。

因此枚举（**从 0 起逐个问、首个失败即停**）只能靠**退出码**判"这台有没有"：
``rc=1 + 非空帮助页`` 不是明细（旧代码用"输出非空"判断，正好会被帮助页骗过）。
每台 Switch 的明细 = ``show pcieswinfo`` + ``show mfginfo`` 拼成一份快照，
身份（BDF / 序列号）、型号、PCI ID、当前版本、状态都从这份快照里读，
``resolve_controller_index`` / ``controller_binding_of`` 与发现期读的是同一族命令。
"""

from __future__ import annotations

import re
from typing import Any

from ...constants import DeviceType, ErrorCode, HealthStatus
from ...core.models.adapter_result import AdapterResult
from ...core.models.device import Device
from ...identity import controller_index_number, derive_device_id
from ...versioning import canonical_version, is_parsable_version
from ..parsing import (
    bdf_matches,
    find_first,
    find_pci_address,
    find_pci_ids,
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

#: ``show mfginfo`` 的表格行：``|Serial Number |P020100110000000|``。
#: 它不是 ``key = value`` 形态，共享的 :func:`find_serial` 抓不到（只认 ``=`` / ``:``），
#: 所以 Switch 自己补一条 —— 序列号是绑定证据里最硬的一项，不能因为表格排版就丢。
_MFG_SERIAL_RE = re.compile(r"\|\s*Serial\s+Number\s*\|\s*([^|\s]+)\s*\|", re.IGNORECASE)


def _switch_serial(text: str) -> str | None:
    """``show mfginfo`` 表格里的序列号；认不出返回 ``None``（不猜）。"""
    match = _MFG_SERIAL_RE.search(text or "")
    if match is None:
        return None
    return match.group(1).strip() or None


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

    #: 明细命令 = ``show pcieswinfo``（真机 rc=0，见文件头取证）。
    #: 旧值 ``show all`` 在本版 ps3cli 里**不存在**（rc=1 + 帮助页）。
    _CMD_SHOW_ALL = "ps3cli /psw{c_index} show pcieswinfo"
    #: 预检（健康门槛）取状态：同一条 ``pcieswinfo``（含 ``Status = Success|Failure``）。
    _CMD_SHOW_CTRL = "ps3cli /psw{c_index} show pcieswinfo"
    #: 序列号来源（表格形态，见 :data:`_MFG_SERIAL_RE`）。
    _CMD_SHOW_MFGINFO = "ps3cli /psw{c_index} show mfginfo"
    #: 配置变更日志（备份旁证，拿不到不挡刷写）。``/pswx show termlog`` 在本版帮助页里。
    _CMD_SHOW_TOPLOG = "ps3cli /psw{c_index} show termlog"
    _CMD_FLASH = "ps3cli /psw{c_index} download file={remote_fw} fwtype=4"
    #: CPLD 组件的内置模板 —— Switch 的编址前缀是 /psw。
    #: 依据：ps3cli 帮助页 ps3cli /pswx download cpld file=<filepath>。
    _CMD_FLASH_CPLD = "ps3cli /psw{c_index} download cpld file={remote_fw}"
    #: 转储**当前运行固件**：``/pswx upload fw file=<filepath>`` 是卡 → 主机的读命令
    #: （帮助页原文）。旧值 ``download file=… fwtype=4 nosigchk`` 方向反了：
    #: 那是"往 Switch 里刷镜像"，写在备份态属于**状态与命令不匹配**。
    _CMD_DUMP_FW = "ps3cli /psw{c_index} upload fw file={remote_fw}"
    #: 当前 bank 名（``Activefw |FW0``）。本版没有 ``show dualimage`` —— 旧模板
    #: ``ps3cli /pswN show dualimage`` 是照 ``/cx`` 抄的、在本版帮助页里查无此命令。
    _CMD_SHOW_DUAL_IMAGE = "ps3cli /psw{c_index} show activefw"

    #: 当前运行固件版本字段：真机 ``FW Version = 3.8.0.4``（``show pcieswinfo``）/
    #: ``Active Firmware = Firmware Copy 0, ver 3.8.0.4``（``show version``）。
    #: 父类的 ``FW Package Version`` 是 ``/cx`` 的口径，Switch 输出里没有那一行。
    _active_regex: str = (
        r"(?:FW\s+Version|Active\s+Firmware[^\n]*?\bver)\s*=?\s*([0-9][0-9A-Za-z._-]*)"
    )

    #: 本窗口内枚举到的 ``[(编号, 快照文本)]``（``None`` = 尚未枚举）。
    #: 快照 = ``show pcieswinfo`` + ``show mfginfo`` 拼接。与父类的
    #: ``_controller_detail_cache`` 同一性质：一次刷写前校验窗口里
    #: ``resolve_controller_index`` 与 ``controller_binding_of`` 问的是同一批输出，
    #: 不缓存就会把同一串命令连发两遍；窗口边界由 ``reset_controller_snapshot`` 切分。
    _psw_cache: list[tuple[int, str]] | None = None

    # ==================================================================
    # 枚举实际存在的 Switch（**编号由卡自己决定**）
    # ==================================================================
    def _psw_outputs(self) -> list[tuple[int, str]]:
        """逐个 ``/psw{n} show pcieswinfo`` 枚举真实存在的 Switch；**首个失败即停**。

        判"这台在不在"只看**退出码**（:attr:`CommandResult.is_success`）：
        真机上不存在的编号回 ``rc=1`` + ``Status = Failure / Pcie switch not found``；
        而打错子命令（如 ``show all``）回的是 ``rc=1`` + **整页帮助** ——
        旧实现按"输出非空即算一台"判断，正好会把帮助页当成 psw0 的明细。

        每台再补一条 ``show mfginfo``（序列号，绑定证据）；它失败不影响枚举结果
        （序列号缺失只会让绑定证据弱一项，BDF 仍足以建立身份）。
        """
        if self._psw_cache is not None:
            return self._psw_cache
        outputs: list[tuple[int, str]] = []
        for index in range(_MAX_PSW_PROBES):
            shown = self._exec(self._CMD_SHOW_ALL.format(c_index=index))
            text = (shown.stdout or "") if shown.is_success else ""
            if not text.strip():
                break
            mfg = self._exec(self._CMD_SHOW_MFGINFO.format(c_index=index))
            if mfg.is_success and (mfg.stdout or "").strip():
                text = f"{text}\n{mfg.stdout}"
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
        """``/pswN show pcieswinfo`` 输出里的 PCI 地址 → ``pswN`` 反查（**不猜编号**）。

        覆写理由：父类走的是 ``ps3cli /call show all``（``/cN`` 族的口径），
        对 Switch 是**另一个命令族**（且本机实测回 ``Controller not found``）；且父类
        返回的前缀固定为 ``c``，与发现期别名 ``psw0`` 不同源 → 必然误报
        ``CONTROLLER_INDEX_DRIFT``。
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
        vendor, model = infer_vendor_model(text, default_vendor="Stars")
        binding = {
            "controller_index": f"{self.index_prefix}{index}",
            "pci_address": normalize_or_none(pci_address or "") or "",
        }
        if model:
            binding["model"] = model
        if vendor:
            binding["vendor"] = vendor
        serial = _switch_serial(text) or find_serial(text)
        if serial:
            binding["serial"] = serial
        return binding

    # ==================================================================
    # 健康状态
    # ==================================================================
    @classmethod
    def map_health(cls, ps3cli_text: str) -> HealthStatus:
        """Switch 的权威状态字段是 ``Status = Success | Failure``（每条 ``/pswx`` 命令都带）。

        ⚠️ 不能直接用父类：父类把 ``Status = Success`` 交给 ``_status_of``，而那份映射
        只认 ``Optimal / Normal / Good / Healthy`` → ``Success`` 落到 ``UNKNOWN``
        → ``UNKNOWN`` 属不健康态 → 预检一律 ``ARRAY_DEGRADED``，一台正常的 Switch
        永远刷不进去。取值认不出时仍回落父类（fail-closed，交给上层判）。
        """
        text = ps3cli_text or ""
        status = find_first(text, r"^\s*Status\s*=\s*(.+)$")
        if status is not None:
            token = status.strip().lower()
            if token.startswith("success"):
                return HealthStatus.OPTIMAL
            if token.startswith(("fail", "error")):
                return HealthStatus.FAILED
            return HealthStatus.UNKNOWN
        return super().map_health(text)

    # ==================================================================
    # 发现
    # ==================================================================
    def discover(self) -> AdapterResult:
        """Switch 的发现：**按实际探测到的 ``/pswN`` 逐台产出**，只确认"卡在不在"。

        ``_reconcile_with_catalog`` 已按 ``products.yaml`` 的 ``pci_ids`` 给出型号与
        类型，本方法只需要证明"这张卡确实还在总线上"，并补齐计划/预检要用的
        当前版本、健康状态、PCI 身份。找不到任何控制器时返回 ``DEVICE_NOT_FOUND``，
        让上层退到 lspci 只读兜底（那至少能显示 BDF）。

        **身份不全的条目一律不产出**：``Device`` 要求
        ``pci_address`` / ``serial`` / ``board_id`` 至少一项，而 ``to_devices`` 是
        **整批 fail-fast** —— 混进一条没有身份的条目，代价是整台机器一个设备都留不下。
        """
        outputs = self._psw_outputs()
        if not outputs:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                "未发现任何 PCIe Switch 控制器（ps3cli /psw0 show pcieswinfo 未成功）",
                raw="",
            )
        devices: list[dict[str, Any]] = []
        identity_missing: list[str] = []
        for index, text in outputs:
            bdf = find_pci_address(text)
            serial = _switch_serial(text) or find_serial(text)
            if not bdf and not serial:
                identity_missing.append(f"psw{index}")
                continue
            alias = f"{self.index_prefix}{index}"
            vendor, model = infer_vendor_model(text, default_vendor="Stars")
            entry: dict[str, Any] = {
                "device_type": DeviceType.SWITCH.value,
                "controller_index_raw": alias,
                "adapter": self.name,
                "health": self.map_health(text).value,
                "metadata": {
                    "controller_index_raw": alias,
                    "source": "ps3cli/psw",
                },
            }
            if vendor:
                entry["vendor"] = vendor
            if model:
                entry["model"] = model
            status = find_first(text, r"^\s*Status\s*=\s*(.+)$")
            if status:
                entry["health_detail"] = f"Status = {status.strip()}"
            if bdf:
                entry["pci_address"] = bdf
            if serial:
                entry["serial"] = serial
            # PCI 身份（``Vendor ID = 0x1eb6`` / ``Device ID = 0x6011``）——
            # 对账与固件匹配都靠它，缺了就只能按名字猜。
            entry.update(find_pci_ids(text))
            firmware = self.extract_firmware_version(text)
            if firmware:
                clean = firmware.strip()
                entry["firmware_version"] = clean
                if is_parsable_version(clean):
                    entry["firmware_version_canonical"] = canonical_version(clean)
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

    # ==================================================================
    # 升级后重枚举（BDF 变了、卡还是那张卡）
    # ==================================================================
    def relocate_after_flash(self, device: Device) -> Device | None:
        """刷写后按**逻辑索引**把这张 Switch 认回来，返回带**新 BDF** 的快照。

        为什么需要：Switch 固件带 PCIe 拓扑配置，刷写后 PCIe 可能重新枚举 —— 卡在、
        版本已升，但 BDF 从 ``0000:23:00.0`` 变成新地址（现场 2026-12-29 srv-010：
        升级后 lspci 上出现 30:00.0 / 31:00.0）。``probe_pci_presence`` 按老 BDF 查
        lspci 必然查不到 → 判 ``DEVICE_LOST``（CRITICAL）；即便过了这一步，升级后重发现
        按 ``device_id``（BDF 派生）/ BDF / 序列号也匹配不上（序列号可能是多颗物料共用的
        出厂值 ``P020100110000000``）→ 拿不到实测版本，版本校验必然失败。

        判据是**逻辑索引** ``pswN``（``device.controller_index_raw``）：它只在"执行期
        命令定位"这一件事上被使用（§8 R1 允许的用途）—— 我们刚用 ``ps3cli /pswN
        download …`` 刷的就是这一条，刷完再问同一条 ``show pcieswinfo``，它头部报的
        BDF 就是这张卡现在的位置。**新身份仍由 BDF 派生**（见返回值），逻辑索引没有
        被当身份用。

        fail-closed（返回 ``None``，上层按"没重定位"处理）：索引解析不出 / 该编号已
        不存在 / 读不到 BDF / BDF 没变 / 序列号与计划不符（两边都有值且不同）。
        """
        index = controller_index_number(device.controller_index_raw)
        if index is None:
            return None
        if (device.controller_index_raw or "").strip().lower() != f"{self.index_prefix}{index}":
            # 不是本族的 /pswN 形态（例如 c0）→ 不下发 /psw 命令，直接认不回来。
            return None
        # 刷写前的枚举快照必须作废：缓存里是老 BDF，读它等于什么都没做。
        self.reset_controller_snapshot()
        text = next((body for number, body in self._psw_outputs() if number == index), None)
        if text is None:
            return None
        new_bdf = find_pci_address(text)
        if not new_bdf or bdf_matches(new_bdf, device.pci_address or ""):
            return None
        serial = _switch_serial(text) or find_serial(text)
        if device.serial and serial and serial != device.serial:
            return None
        return device.model_copy(
            update={
                "pci_address": new_bdf,
                "device_id": derive_device_id(
                    pci_address=new_bdf, serial=device.serial, board_id=device.board_id
                ),
            }
        )
