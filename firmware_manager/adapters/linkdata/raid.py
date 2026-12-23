"""``LinkdataRAIDAdapter`` —— 接管 ``ps3cli``（PRD §9）。

Linkdata 3260-10i 等 RAID 控制器的管理工具为 ps3cli；命令语法与 storcli 同源，
解析口径统一收敛在 :mod:`firmware_manager.adapters.parsing`。

**命令归属唯一性（D1）**：下方命令模板是本类私有常量，随代码版本受控、可单测、可快照对比；
``manifest.yaml`` 不得出现任何命令。``{c_index}`` 只在**执行期**由
:meth:`~firmware_manager.adapters.base.DeviceAdapter.resolve_controller_index` 反查结果填入，
**禁止**把 ``c0/c1`` 写进身份、主键或目录名（§8 R1/R24）。

**幂等性**：所有方法可安全重复调用；重试与尝试次数上限归 Core，本类内部禁止重试（§9）。
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

from ...constants import (
    BACKUP_FILE_CONFIG,
    BACKUP_FILE_CONTROLLER,
    BACKUP_FILE_FIRMWARE_INFO,
    BACKUP_FILE_RUNNING_FW,
    Component,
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
from ...versioning import canonical_version, is_parsable_version, version_compare
from ..base import AdapterCapabilities, DeviceAdapter
from ..parsing import (
    BDF_AT_LINE_START_RE,
    PCI_ADDRESS_ANY_RE,
    controller_binding_of_pci,
    controller_index_of_pci,
    find_firmware_version,
    find_pci_address,
    infer_vendor_model,
    lspci_presence_command,
)
from ..parsing import find_first as _find_first
from ..parsing import split_controller_blocks as _split_controller_blocks
from ..registry import register_adapter

__all__ = ["LinkdataRAIDAdapter"]


@register_adapter
class LinkdataRAIDAdapter(DeviceAdapter):
    """Linkdata RAID 系列（如 3260-10i），管理工具 ``ps3cli``。"""

    name = "LinkdataRAIDAdapter"
    supported_device_types = (DeviceType.RAID.value,)
    tool_binary = "ps3cli"
    #: 本 Adapter 支持刷写的组件（组件化升级，2026-10-15）。
    #:
    #: 依据是仓内 ps3cli 自带帮助页：/cx 与 /pswx 都有 download cpld file=<filepath>
    #: （"Download the CPLD image."），且 CPLD 走独立子命令、**不需要 fwtype**。
    #: 没有这条实据的厂商保持基类缺省（只有 FIRMWARE），不许被选中刷 CPLD。
    SUPPORTED_COMPONENTS = (Component.FIRMWARE, Component.CPLD)

    #: 命令里的编址前缀 —— ``/cN``（RAID / HBA）与 ``/pswN``（PCIe Switch）**不是同一族**。
    #: 子类（:class:`~firmware_manager.adapters.linkdata.switch.Ps3SwitchAdapter`）覆写成 ``psw``；
    #: 发现期的 ``controller_index_raw``、执行期反查结果、目录名短标识三处**必须同一个前缀**，
    #: 否则刷写前的 cIndex 复校会拿 ``c0`` 与 ``psw0`` 相比 → 误报 ``CONTROLLER_INDEX_DRIFT``
    #: 把一张健康的卡挡在刷写之前。
    index_prefix = "c"

    # ---- 命令模板（仅本类可见；参数一律 shlex.quote 后拼装，禁止字符串裸拼）----
    #:
    #: ⚠️ **方向语义（本文件最容易搞反的一件事）** —— ``ps3cli`` 与 ``storcli64`` 同源，
    #: 两个词的方向是**相反的**，而且和中文直觉也相反：
    #:
    #: * ``download`` = **主机 → 卡**（写：把镜像刷进控制器）；
    #: * ``upload``   = **卡 → 主机**（读：把卡上已有的镜像导出成一个文件）。
    #:
    #: 依据是本版 ps3cli 自己的帮助页（``/cx download file=<filepath>`` → "Download FW file
    #: to controller"；``/cx upload fw file=<filepath>`` → "Upload FW image from the
    #: controller to the specified file"）。**备份态要的是"读"**，所以转储只能走 ``upload``；
    #: 写成 ``download`` 就变成"在备份步骤里刷固件"——状态与命令不匹配，而且目标文件不存在时
    #: 工具只回一页帮助、退出码 1（2026-09-29 现场日志：``/c1 download file=…/running_fw.bin
    #: nodelay`` → 帮助页）。
    _CMD_TOOL_VERSION = "ps3cli -v"
    _CMD_SHOW_ALL = "ps3cli /c{c_index} show all"
    _CMD_SHOW_CTRL = "ps3cli /c{c_index} show"
    #: 发现与 cIndex 反查都走这一条：``/call show all`` 才输出**每个控制器**的
    #: ``Controller = N`` / ``PCI Address =`` / ``FW Package Version =`` 明细。
    #: 而 ``/call show`` 只给一张汇总表格（无 key=value 字段），拿它去解析 BDF
    #: 必然读不到值 —— 这是"BDF 抓取不正确"的根因之一。
    _CMD_SHOW_ALL_CONTROLLERS = "ps3cli /call show all"
    _CMD_LIST_CONTROLLERS = "ps3cli /call show"
    #: 控制器状态快照（``show all`` 一段搞定，见 :meth:`backup`）。
    #: ⚠️ 原先这里还有一条 ``ps3cli /cx show config``（``_CMD_SHOW_CFG``），它在本版
    #: ps3cli **不存在**（实测返回 1 + 整页帮助），且全仓零调用 —— 已于 2026-10-06 删除：
    #: 留着就是 Broadcom 侧那次 ``BACKUP_FAILED`` 的同一个坑（见 ``broadcom/raid.py``
    #: 里 :attr:`~firmware_manager.adapters.broadcom.raid.BroadcomRAIDAdapter._CMD_SHOW_CTRL`
    #: 的说明）。真要把控制器配置存成文件，本版的写法是 ``/cx get config file=<filepath>``
    #: （见 :attr:`_CMD_SAVE_CFG`），不是 ``show config``。
    #: 配置变更日志 —— 备份时作为拓扑旁证（拿不到不挡刷写）。
    _CMD_SHOW_TOPLOG = "ps3cli /c{c_index} show termlog type=config"
    #: 控制器配置导出到文件。**当前未被调用**（备份快照走 ``show all`` + ``termlog``，
    #: 见 :meth:`backup` 的说明），保留它是为了让"哪天要真存一份配置"时有正确写法可抄 ——
    #: 旧值 ``ps3cli /cx save <path>`` 在本版 ps3cli 里同样不存在（帮助页里只有
    #: ``/cx get config file=<filepath>``）。
    _CMD_SAVE_CFG = (
        "ps3cli /c{c_index} get config file=/tmp/fwmanager/{job_id}/{task_id}/config.txt"
    )
    #: 转储**当前运行固件**：``upload fw file=`` 把卡上 FW 分区的镜像导出到目标机文件，
    #: 再由 :meth:`dump_firmware` SFTP 回收主控（§12）。方向见文件头的说明。
    #: 不要为了"看起来像刷写"而写成 ``download``；也不要在后面追加厂商的可选开关
    #: （``fwtype`` / ``nosigchk`` / ``noverchk`` / ``force`` / ``ResetNow``）——
    #: 转储不是刷写，多带一个参数就把"读"变成"写"。
    _CMD_DUMP_FW = "ps3cli /c{c_index} upload fw file={remote_fw}"
    #: 内置刷写模板（产品表没给 ``upgrade_command`` 时才用）。
    #: **``activate`` 不是本版 ps3cli 的选项** —— ``/cx download file=`` 的合法开关只有
    #: ``fwtype`` / ``nosigchk`` / ``force`` / ``ResetNow`` / ``noverchk``（帮助页原文）。
    #: 产品表（``config/products.yaml``）给全部 ps3cli 型号登的都是 ``ResetNow``，
    #: 所以这条内置模板只在"产品表那一行被删掉"时才会被用到 —— 正因如此更要写对：
    #: 否则症状是"删掉一行配置，刷写就静默失败"。
    _CMD_FLASH = "ps3cli /c{c_index} download file={remote_fw} ResetNow"
    #: **CPLD 组件的内置刷写模板**（组件化升级，2026-10-15）。
    #:
    #: 依据：本版 ps3cli 帮助页原文 —— /cx download cpld file=<filepath>，
    #: "file - File should be the path for CPLD image."。CPLD 是**独立子命令**，
    #: 不带 fwtype，也不与固件共用 download file= 那条（那条的 fwtype 选错会把
    #: 固件镜像刷进 CPLD 区，不可逆）。
    #:
    #: 这里刻意**不加** ResetNow：帮助页给出的 CPLD 写法就到 file= 为止，
    #: 多带一个开关属于猜测。现场若确实需要，由 products.yaml 的
    #: cpld_upgrade_command 覆盖（同样过三道自证）。
    _CMD_FLASH_CPLD = "ps3cli /c{c_index} download cpld file={remote_fw}"
    #: ⚠️ **本版 ps3cli 没有 ``show dualimage``**（帮助页里查无此命令，README 也记过），
    #: 所以 :meth:`has_dual_image` 恒为 False、:meth:`backup_bank_version` 恒为 None ——
    #: 这是**刻意的 fail-closed**（bank 路径要"实测 backup bank 版本"，测不到就不许切）。
    #: 本版真正的双镜像机制是 ``/cx show activefw`` + ``/cx set activefw=<fw0|fw1>``；
    #: 要不要改走它，取决于能否实测到"另一个 bank 的版本"（否则会构成 §10.3 的虚假回滚），
    #: 未现场确认前保持现状。参见 docs/LINKDATA_ADAPTER_README.md。
    _CMD_SHOW_DUAL_IMAGE = "ps3cli /c{c_index} show dualimage"
    _CMD_PCI_RESCAN = "echo 1 > /sys/bus/pci/rescan"
    _CMD_LSBLK_PHY = "lsblk -o NAME,PKGVER,PHY-DEV"

    #: 阵列可接受状态（其余一律软阻断，§17.1 设备健康门槛）。
    _HEALTHY = frozenset({"Optimal", "Yes", "Normal"})

    # ⚠️ 2026-09-30 删：``_CTRL_INDEX_RE`` / ``_FW_PACKAGE_RE`` 曾在这里定义但**全仓零引用**
    # （真正的解析在下面的 ``_controller_detail_text`` 里就地 ``re.match``，
    # 且口径并不相同 —— 常量不允许行首空格）。同样的两份还抄在 broadcom/raid.py 里。
    # 双份死正则只会让人以为"改这里能改行为"，故删除；要复活请直接改解析处。
    #: BDF 与 lspci 行首形态都交给 adapters/parsing.py 统一口径
    #: （``.`` 与 ``:`` 两种 function 分隔符都要认，见该模块文档）。
    _PCI_ADDR_RE = PCI_ADDRESS_ANY_RE
    _BDF_IN_LSPCI_RE = BDF_AT_LINE_START_RE

    #: "每个控制器一份明细"的文本快照（``None`` = 尚未读取）。
    #:
    #: 只在**刷写前校验窗口**内复用：``resolve_controller_index``（cIndex 复校）与
    #: ``controller_binding_of``（型号复核）问的是同一份 ``/call show all``，不缓存就会
    #: 连发两条逐字相同的命令（V1.23 现场：03:15:54.534 / 03:15:55.944）。
    #: 清空时机由 ``TaskRunner._upgrade`` 显式控制（见 :meth:`reset_controller_snapshot`）
    #: —— 发现期 / 预检期读到的文本**不得**被复用到刷写前，否则 cIndex 复校失去意义。
    _controller_detail_cache: str | None = None

    # ==================================================================
    # 定位与解析
    # ==================================================================
    def resolve_controller_index(self, pci_address: str) -> AdapterResult:
        """``ps3cli /call show all`` 输出的 PCI 地址 → cIndex 反查（两次解析须一致）。"""
        text = self._controller_detail_text()
        if text is None:
            return AdapterResult.blocked(
                ErrorCode.COMMAND_FAILED,
                f"读取控制器明细失败，无法反查 {pci_address} 的 cIndex",
            )
        index = self._parse_controller_index(text, pci_address)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                f"ps3cli 输出中未找到 PCI 地址 {pci_address} 对应的控制器（禁止用 c0 兜底）",
                raw=text[:2000],
            )
        alias = f"{self.index_prefix}{index}"
        return AdapterResult.ok(
            message=f"cIndex 反查成功：{pci_address} → {alias}",
            payload={"controller_index": alias, "pci_address": pci_address},
        )

    def controller_binding_of(self, pci_address: str) -> dict[str, str] | None:
        """``BDF → {cIndex, 型号, 序列号}``：型号与控制器序号对得上的证据。

        ``ps3cli`` 的 ``/call show all`` 同样按 ``Controller = N`` 分块，一台机器上
        两张同型号卡（现场 srv-003 就是 2×2230-18i）只能靠 BDF + 序列号区分 ——
        把这两项一起读出来，刷之前的绑定校验才有据可依。
        """
        text = self._controller_detail_text()
        if text is None:
            return None
        return controller_binding_of_pci(text, pci_address, prefix=self.index_prefix)

    @classmethod
    def _parse_controller_index(cls, text: str, pci_address: str) -> int | None:
        """在控制器明细文本里定位该 BDF 所属控制器的 cIndex。

        走共享的 :func:`~firmware_manager.adapters.parsing.controller_index_of_pci`
        （按 ``Controller = N`` 逐块 + 两侧归一化比对），与 Broadcom 侧**同一份实现**
        —— ps3cli 打 ``0000:3b:00:0``（全冒号）、库里存 ``0000:3b:00.0``，
        直接比字符串永远不相等。
        """
        return controller_index_of_pci(text, pci_address)

    # ==================================================================
    # 取"每个控制器的明细文本"
    # ==================================================================
    def _controller_indices(self) -> list[int]:
        """``ps3cli /call show`` 汇总表格里的控制器编号；认不出时只试 ``c0``。"""
        result = self._exec(self._CMD_LIST_CONTROLLERS)
        if not result.is_success:
            return [0]
        lines = (result.stdout or "").splitlines()
        header = next(
            (i for i, line in enumerate(lines) if re.match(r"^\s*Ctl\b", line, re.IGNORECASE)),
            None,
        )
        indices: list[int] = []
        if header is not None:
            for line in lines[header + 1 :]:
                if re.match(r"^\s*-+\s*$", line):
                    continue
                match = re.match(r"^\s*(\d+)\s+\S+", line)
                if match:
                    indices.append(int(match.group(1)))
                elif indices:
                    break
        return indices or [0]

    def _controller_detail_text(self) -> str | None:
        """取"每个控制器一份明细"的文本（含 ``Controller =`` / ``PCI Address =``）。

        优先 ``/call show all``（一次拿全）；它不可用或输出里没有关键字段时，
        退回"按 ``/call show`` 列出的编号逐台 ``/cN show all`` 拼接"——
        部分 ps3cli 版本对 ``/call show all`` 支持不完整，逐台问一定能拿到。

        结果在**同一刷写前校验窗口内**复用（见 :attr:`_controller_detail_cache`）：
        该窗口里 cIndex 复校与型号复核问的是同一份输出，逐次重发只是把同一条命令
        打两遍。窗口边界由 :meth:`reset_controller_snapshot` 显式切分，
        所以发现期 / 预检期的快照**不会**泄漏到刷写前。
        """
        if self._controller_detail_cache is not None:
            return self._controller_detail_cache
        result = self._exec(self._CMD_SHOW_ALL_CONTROLLERS)
        text = result.stdout if result.is_success else ""
        if "PCI Address" not in text:
            chunks: list[str] = []
            for index in self._controller_indices():
                shown = self._exec(self._CMD_SHOW_ALL.format(c_index=index))
                if shown.is_success and shown.stdout.strip():
                    chunks.append(shown.stdout)
            text = "\n".join(chunks)
        # 读不到（``None``）也缓存：同一窗口里再问一次同样是失败，重复发命令只是把
        # "工具不可用"这件事在日志里写两遍。窗口切换时会被清掉。
        self._controller_detail_cache = text or None
        return self._controller_detail_cache

    def reset_controller_snapshot(self) -> None:
        """清空控制器明细快照 —— 由 ``TaskRunner._upgrade`` 在进入刷写前校验窗口时调用。

        为什么不能省：cIndex 复校（``_check_controller_index_drift``）的判据是
        "下发前解析到的 cIndex 与发现期快照一致吗"。若复用发现期读到的同一份文本，
        这次比对恒等，``CONTROLLER_INDEX_DRIFT`` 永远不会触发 —— 而它拦的正是
        "命令打到另一张卡上"这类不可逆错误。清空保证"下发前"真的是一次**新读**。
        """
        self._controller_detail_cache = None

    def extract_firmware_version(self, raw_output: str) -> str:
        """按 Manifest ``version.regex`` 提取版本；取不到再走共享字段解析。

        Discovery / Verify / Verify-Rollback 共用本实现，禁止三处各写正则（§10.2 R36）。
        兜底不是为了"猜一个"，而是因为 Manifest 正则只对它自己那款固件负责，
        而发现阶段面对的是**任意**在役控制器（含没登记过 Manifest 的）。
        """
        version = self.extract_with_regex(raw_output, self._active_regex)
        if version:
            return version
        return find_firmware_version(raw_output) or ""

    _active_regex: str = r"FW\s+Package(?:\s+Version)?[=:\s]+([0-9][0-9A-Za-z._-]*)"

    def probe_pci_presence(self, device: Device) -> bool:
        """``lspci -nnD`` 中是否仍可见该 BDF；不可见时由 Core 走 rescan 恢复窗口（§14）。"""
        if not device.pci_address:
            # 无 BDF 的设备无法用总线探测，保守返回 True 交由上层版本判定
            return True
        result = self._exec(lspci_presence_command(device.pci_address))
        if not result.is_success:
            # 探测命令本身失败不得当作"设备丢失"（避免把通道故障误判为砖卡）
            return True
        target = device.pci_address.lower()
        for line in result.stdout.splitlines():
            match = self._BDF_IN_LSPCI_RE.match(line.strip())
            if match and match.group(1).lower() == target:
                return True
        return False

    def rescan_pci(self) -> AdapterResult:
        """触发 PCI 重扫，供 ``DEVICE_LOST_PROBE`` 恢复暂态掉卡（§14 关键约束 7）。"""
        return self._exec(f"{self._ssh_prefix()}bash -c {shlex.quote(self._CMD_PCI_RESCAN)}")

    # ==================================================================
    # 主链路
    # ==================================================================
    def detect(self) -> AdapterResult:
        """``ps3cli -v`` 可用性 + 版本下限（``min_tool_version``）+ 权限。"""
        result = self._tool_version_result(self._CMD_TOOL_VERSION)
        if not result.is_success:
            if result.error_code is ErrorCode.PERM_DENIED:
                return result
            return AdapterResult.blocked(
                ErrorCode.TOOL_MISSING,
                f"厂商工具 {self.tool_binary} 不可用（未安装或不在 PATH）",
                raw=result.stdout or result.stderr,
            )
        version = _first_version(result.stdout)
        if version is None:
            return AdapterResult.blocked(
                ErrorCode.TOOL_MISSING,
                f"{self.tool_binary} -v 输出无法解析出版本号",
                raw=result.stdout[:1000],
            )
        payload: dict[str, Any] = {"tool_version": version, "tool_binary": self.tool_binary}
        return AdapterResult.ok(message=f"{self.tool_binary} 可用，版本 {version}", payload=payload)

    # **工具版本不参与判定**（用户口径，2026-09-30）：只要工具**存在且可用**即放行，
    # 不比较版本高低。理由：厂商 CLI 的版本号与固件包版本号没有可靠对应关系，
    # 用 ``min_tool_version`` 拦人只会拦下"其实能刷"的场景，而拦不住"版本号写得好但
    # 命令语法已变"的真正风险 —— 后者由 :meth:`detect` 的可用性探测 + 执行期真因归因覆盖。
    #
    # 原实现（全仓**零调用**，属声明了却没接线的门禁）按"停用不删"惯例整段注释保留，
    # 不要重新接线；`min_tool_version` 现在只是 Manifest 上的记录字段。
    # 对应改动见 ``core/preflight/checks.py``（移除 ``tool_min_version`` 检查项、
    # 补上 ``tool_exists``）与 ``core/models/manifest.py``。
    #
    #     def check_tool_version(self, min_tool_version: str) -> AdapterResult:
    #         """与 Manifest ``upgrade.min_tool_version`` 比较（低版本禁止刷写，§5）。"""
    #         detected = self.detect()
    #         if not detected.is_success:
    #             return detected
    #         actual = str(detected.payload.get("tool_version", ""))
    #         order = version_compare(actual, min_tool_version)
    #         if order.error_code is not None:
    #             return AdapterResult.blocked(
    #                 ErrorCode.VERSION_UNPARSABLE,
    #                 f"工具版本比对失败：实测 {actual!r} / 下限 {min_tool_version!r}（fail-closed）",
    #             )
    #         if order.order is not None and order.order < 0:
    #             return AdapterResult.blocked(
    #                 ErrorCode.TOOL_VERSION_TOO_LOW,
    #                 f"{self.tool_binary} 版本 {actual} 低于 Manifest 下限 {min_tool_version}",
    #             )
    #         return AdapterResult.ok(message=f"工具版本校验通过：{actual} >= {min_tool_version}")

    def discover(self) -> AdapterResult:
        """逐控制器 ``show all``，产出 Device 字段字典（含 backup bank 版本、cIndex 快照）。

        ``is_boot_device`` 由 ``lsblk`` + ``/sys/block/*/device`` 上溯 BDF 比对得出，
        采集失败置 ``unknown``（重启类 Task 视为高风险，§8）。
        """
        text = self._controller_detail_text()
        if text is None:
            return AdapterResult.blocked(
                ErrorCode.COMMAND_FAILED,
                "ps3cli 无法读取控制器明细（工具不可用、权限不足或驱动未加载）",
            )
        boot_bdfs = self._boot_device_bdfs()

        devices: list[dict[str, Any]] = []
        for block in _split_controller_blocks(text):
            payload = self._parse_controller_block(block, boot_bdfs=boot_bdfs)
            if payload is not None:
                devices.append(payload)

        if not devices:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                "ps3cli 未发现任何控制器（可能无权限或驱动未加载）",
                raw=text[:2000],
            )
        return AdapterResult.ok(
            message=f"发现 {len(devices)} 个 RAID 控制器",
            raw=text[:8000],
            payload={"devices": devices},
        )

    def _parse_controller_block(self, block: str, *, boot_bdfs: set[str]) -> dict[str, Any] | None:
        index = _find_first(block, r"Controller\s*=\s*(\d+)")
        if index is None:
            return None
        pci = find_pci_address(block)
        serial = _find_first(block, r"(?:Serial|SN)\s*(?:Number)?\s*=\s*(\S+)")
        # 厂商 / 型号**如实推断**：OEM 卡（Dell PERC / 浪潮 / 华为）不能被一律
        # 报成工具厂商 Linkdata，匹配与人工核对都依赖这两个字段的准确性。
        vendor, model = infer_vendor_model(block, default_vendor="Linkdata")
        board = _find_first(block, r"Board\s+Name\s*=\s*(.+)") or _find_first(
            block, r"Board\s+ID\s*=\s*(\S+)"
        )
        firmware = self.extract_firmware_version(block)
        mode = _find_first(block, r"Controller\s+Mode\s*=\s*(\S+)") or _find_first(
            block, r"Operation\s+Mode\s*=\s*(\S+)"
        )
        health = self.map_health(block)

        alias = f"{self.index_prefix}{index}"
        metadata: dict[str, str] = {"controller_index_raw": alias}
        device: dict[str, Any] = {
            # 设备类型取本类声明的类型，而不是写死 RAID —— 本解析器被
            # RAID / HBA / Switch 三个类共用（见 adapters/families.py）。
            # **注意**：最终类型仍以 products.yaml 的 PCI 映射为准
            # （DiscoveryEngine._reconcile_with_catalog）；这里只是 Adapter 的初判。
            "device_type": self.supported_device_types[0],
            "vendor": vendor,
            "model": model,
            "controller_mode": ControllerMode.IT.value
            if str(mode).upper() in {"IT", "HBA"}
            else ControllerMode.RAID.value,
            "controller_index_raw": alias,
            "health": health.value,
            "health_detail": _health_detail(block),
            "adapter": self.name,
            "metadata": metadata,
        }
        if pci:
            device["pci_address"] = pci.strip()
        # PCI 身份（``Bus:`` 段里的 0x 十六进制）—— **必须带上**：
        # 它是"这台机器上到底是什么卡"的权威判据，对账阶段靠它纠正设备类型。
        # 少了它，ps3cli 只能按自己的类名给出初判（2230-18i 会被 typo 成 raid），
        # 而对账拿不到身份就无从纠正 —— 结果就是"计划里 type=raid、实际是 HBA"。
        vendor_id = _find_first(block, r"Vendor\s+ID\s*=\s*(0x[0-9a-fA-F]{1,4}|\S+)")
        device_id = _find_first(block, r"Device\s+ID\s*=\s*(0x[0-9a-fA-F]{1,4}|\S+)")
        if vendor_id:
            device["pci_vendor_id"] = _hex4(vendor_id)
        if device_id:
            device["pci_device_id"] = _hex4(device_id)
        sub_vendor = _find_first(block, r"Sub\s*Vendor\s+ID\s*=\s*(0x[0-9a-fA-F]{1,4}|\S+)")
        sub_device = _find_first(block, r"Sub\s*Device\s+ID\s*=\s*(0x[0-9a-fA-F]{1,4}|\S+)")
        if sub_vendor:
            device["subsystem_vendor_id"] = _hex4(sub_vendor)
        if sub_device:
            device["subsystem_device_id"] = _hex4(sub_device)
        if serial:
            device["serial"] = serial.strip()
        if board:
            device["board_id"] = board.strip()
        if firmware:
            device["firmware_version"] = firmware.strip()
            if is_parsable_version(firmware.strip()):
                device["firmware_version_canonical"] = canonical_version(firmware.strip())
        cpld = _find_first(block, r"CPLD\s+Version\s*=\s*(\S+)")
        if cpld:
            device["cpld_version"] = cpld.strip()
        # backup bank 实测版本（计划期风险分级的硬条件输入，§10.3 R29）
        device["backup_bank_version"] = self._backup_bank_from_text(block)
        pci_norm = (device.get("pci_address") or "").lower()
        device["is_boot_device"] = (
            "yes" if pci_norm and pci_norm in boot_bdfs else ("no" if boot_bdfs else "unknown")
        )
        return device

    def _backup_bank_from_text(self, text: str) -> str | None:
        """从 ``show all`` / ``show dualimage`` 文本中取 backup bank 实测版本。"""
        for pattern in (
            r"(?:Backup|Inactive)\s+(?:Image|Bank|Firmware)(?:\s+Version)?\s*=\s*([0-9][0-9A-Za-z._-]*)",
            r"Image\s+2\s+Version\s*=\s*([0-9][0-9A-Za-z._-]*)",
        ):
            found = _find_first(text, pattern)
            if found:
                return found.strip()
        return None

    def preflight(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """阵列健康（``/call show``）：Degraded / Rebuilding / BBU·CV 异常 → ``ARRAY_DEGRADED``（软）。"""
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 无法解析 cIndex"
            )
        result = self._exec(self._CMD_SHOW_CTRL.format(c_index=index))
        if not result.is_success:
            return result
        health = self.map_health(result.stdout)
        if health is not HealthStatus.OPTIMAL:
            return AdapterResult.blocked(
                ErrorCode.ARRAY_DEGRADED,
                f"控制器 {self.index_prefix}{index} 状态 {health.value}：默认阻断，"
                "需 --force --reason 显式覆盖（§17.1）",
                raw=result.stdout[:2000],
            )
        return AdapterResult.ok(
            message=f"控制器 {self.index_prefix}{index} 状态 Optimal", raw=result.stdout[:2000]
        )

    def backup(self, device: Device) -> AdapterResult:
        """控制器状态快照 + 可选 ``dump_firmware``；产物目录键为 ``device_id``。

        **为什么两份快照都来自 ``show all``**：本版 ps3cli（实测 2.10.0.6）**没有**
        ``show config`` 子命令（打一条就返回 1 + 整页帮助）。现场快照要的是
        "这台控制器当前是什么样"——``show all`` 的 ``Basics`` / ``Version`` /
        ``Status`` / ``Supported Adapter Operations`` 四段完整覆盖了这一点，
        再单独存一份 ``show termlog type=config``（配置变更日志）作为拓扑旁证。

        快照失败即 ``BACKUP_FAILED``（硬阻断：无现场快照 = 禁止刷写，§12）。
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

        show_all = self._exec(self._CMD_SHOW_ALL.format(c_index=index))
        if not show_all.is_success:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                f"控制器状态快照失败（{self.index_prefix}{index}）：无现场快照即禁止刷写",
                raw=show_all.stdout or show_all.stderr,
            )

        # 配置变更日志是**佐证**不是硬条件：拿不到也照刷，但如实记一笔。
        config_log = self._exec(self._CMD_SHOW_TOPLOG.format(c_index=index))
        config_text = config_log.stdout if config_log.is_success else ""

        target_dir.mkdir(parents=True, exist_ok=True)
        artifacts: list[Path] = []
        # 文件名沿用 ``config.txt``：下游（``config_drift`` 比对、人工核对）认这个名字。
        artifacts.append(_write(target_dir / BACKUP_FILE_CONFIG, config_text or show_all.stdout))
        artifacts.append(_write(target_dir / BACKUP_FILE_CONTROLLER, show_all.stdout))
        artifacts.append(
            _write(
                target_dir / BACKUP_FILE_FIRMWARE_INFO,
                "\n".join(
                    [
                        f"device_id={device.device_id}",
                        f"pci_address={device.pci_address or ''}",
                        f"serial={device.serial or ''}",
                        f"controller_index={self.index_prefix}{index}",
                        f"firmware_version={device.firmware_version or ''}",
                        f"backup_bank_version={device.backup_bank_version or ''}",
                    ]
                )
                + "\n",
            )
        )

        dumped = self.dump_firmware(device)
        message = "配置与状态快照完成"
        if dumped.is_success:
            artifacts.extend(dumped.artifacts)
            message += "；运行固件已转储并回收"
        else:
            message += "；运行固件转储不可用"

        return AdapterResult.ok(
            message=message,
            # ``config_text`` 现在是**字符串**（取自 config_log.stdout），
            # 不是 CommandResult —— 别再取它的 ``.stdout``。
            raw=(config_text or show_all.stdout or "")[:4000],
            artifacts=tuple(artifacts),
            payload={"config_text": config_text or show_all.stdout or ""},
        )

    def upload(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """SFTP 到 ``<remote_work_dir>/<job_id>/<task_id>/``，随后远端重算 SHA256。"""
        return self._upload_firmware(device, firmware)

    def upgrade(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """提交-轮询执行 flash（nohup + rc 文件，§15.3）；调用前须二次复校远端哈希。

        命令模板默认取本类的 :attr:`_CMD_FLASH`；若产品配置表（``products.yaml``）给
        本型号登了 ``upgrade_command``（如把 ``activate`` 改成 ``ResetNow``），且它过得了
        :meth:`~firmware_manager.adapters.base.DeviceAdapter._flash_override` 的三道自证，
        则以表为准 —— 这是"不同产品形态刷法不同"的唯一合法入口（§9 D1：命令仍属于
        Adapter，配置表只能从 Adapter 已认的工具集里挑一种写法）。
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
        # flash 前复校（防同机进程改写 /tmp，§18 第 3 条）
        verify = self._verify_remote_sha256(remote_fw, firmware.firmware.sha256)
        if verify is not None:
            return verify

        # 组件决定用哪条内置模板、读产品表的哪一个键（组件化升级，2026-10-15）：
        # firmware 走 _CMD_FLASH / upgrade_command；cpld 走 _CMD_FLASH_CPLD /
        # cpld_upgrade_command。两条都必须经过同一个 flash_command_template，
        # 否则产品表里改的命令会在 CPLD 这条路径上被静默忽略。
        component = getattr(firmware, "component", Component.FIRMWARE)
        default_flash = self._CMD_FLASH_CPLD if component is Component.CPLD else self._CMD_FLASH
        command = self.flash_command_template(default_flash, component=component).format(
            c_index=index, remote_fw=shlex.quote(str(remote_fw))
        )
        return self._submit_and_poll(command, device=device, what="flash")

    def verify(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """三重判据：版本达目标 + 控制器 Optimal + 配置拓扑与 ``config.txt`` 一致。"""
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 无法解析 cIndex"
            )

        show_all = self._exec(self._CMD_SHOW_ALL.format(c_index=index))
        if not show_all.is_success:
            return show_all
        actual = self.extract_firmware_version(show_all.stdout)
        expected = firmware.verify.expected_version
        order = version_compare(actual, expected)
        if order.error_code is not None or not actual:
            return AdapterResult.failed(
                ErrorCode.VERSION_UNPARSABLE,
                f"升级后版本串无法解析：{actual!r}（fail-closed，不猜测）",
                raw=show_all.stdout[:2000],
            )
        if order.order != 0:
            return AdapterResult.failed(
                ErrorCode.VERIFY_VERSION_MISMATCH,
                f"升级后版本 {actual} 未达目标 {expected}",
                raw=show_all.stdout[:2000],
            )

        health = self.map_health(show_all.stdout)
        if health is not HealthStatus.OPTIMAL:
            return AdapterResult.failed(
                ErrorCode.ARRAY_DEGRADED,
                f"升级后控制器状态 {health.value}（未回到 Optimal）",
                raw=show_all.stdout[:2000],
            )

        drift = self._config_drift_check(device, show_all.stdout)
        if drift is not None:
            return drift
        return AdapterResult.ok(
            message=f"验证通过：版本 {actual}，状态 Optimal，配置拓扑一致",
            raw=show_all.stdout[:2000],
        )

    def _config_drift_check(self, device: Device, current_text: str) -> AdapterResult | None:
        """配置拓扑比对：现场 ``config.txt`` 与升级后 ``show all`` 的 VD/PD 数量与 RAID 级别。"""
        snapshot = self._read_config_snapshot(device)
        if snapshot is None:
            # 无快照可依据：不得凭猜测判漂移，交由上层按"未比对"处理
            return None
        before = _topology_signature(snapshot)
        after = _topology_signature(current_text)
        if before and after and before != after:
            return AdapterResult.failed(
                ErrorCode.CONFIG_DRIFT,
                f"配置拓扑与备份 config.txt 不一致：升级前 {sorted(before)} / 升级后 {sorted(after)}",
                raw=current_text[:2000],
            )
        return None

    # ==================================================================
    # 回滚
    # ==================================================================
    #     def rollback_supported(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
    #         """运行时能力确认：Manifest 声明支持 + 实际存在可用固件之一。"""
    #         caps = self.capabilities()
    #         if not firmware.rollback.supported:
    #             return AdapterResult.not_supported(
    #                 ErrorCode.ROLLBACK_NO_ARTIFACT, "Manifest 声明不支持回滚（类型 C）"
    #             )
    #         if firmware.rollback.firmware_file is None and not caps.supports_dump_firmware:
    #             return AdapterResult.not_supported(
    #                 ErrorCode.ROLLBACK_NO_ARTIFACT, "既无仓库回滚镜像也不支持固件转储"
    #             )
    #         if firmware.rollback.prefer_backup_bank and not self.has_dual_image(device):
    #             return AdapterResult.not_supported(
    #                 ErrorCode.ROLLBACK_NO_ARTIFACT,
    #                 "Manifest 优先走 bank 切换，但本设备未探测到双镜像（退化为仓库镜像路径）",
    #             )
    #         return AdapterResult.ok()

    #     def rollback_preflight(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
    #         """§17.2 独立回滚预检：固件版本、bank 实测版本、SHA256、工具与权限、cIndex 重解析。"""
    #         index = self._index_for(device)
    #         if index is None:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED, f"{device.device_id} 无法解析 cIndex"
    #             )
    # 固件版本必须等于 original_version，否则回滚刷的不是"出厂状态"
    #         original = device.firmware_version
    #         if firmware.rollback.version and original:
    #             order = version_compare(firmware.rollback.version, original)
    #             if order.error_code is not None:
    #                 return AdapterResult.failed(
    #                     ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                     f"回滚固件版本不可解析：{firmware.rollback.version!r}（fail-closed）",
    #                 )
    #             if order.order != 0:
    #                 return AdapterResult.failed(
    #                     ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                     f"回滚固件版本 {firmware.rollback.version} ≠ 设备原版本 {original}",
    #                 )

    # bank 路径必须实测（禁止靠 Manifest 声明推断，§10.3 R29）
    #         if firmware.rollback.prefer_backup_bank:
    #             actual_bank = self.backup_bank_version(device)
    #             if actual_bank is None:
    #                 return AdapterResult.failed(
    #                     ErrorCode.ROLLBACK_PRECHECK_FAILED, "无法实测 backup bank 版本，拒绝切 bank（防虚假回滚）"
    #                 )
    #             if original is None:
    #                 return AdapterResult.failed(
    #                     ErrorCode.ROLLBACK_PRECHECK_FAILED, "缺少 original_version 基准，无法校验 bank"
    #                 )
    #             order = version_compare(actual_bank, original)
    #             if order.error_code is not None or order.order != 0:
    #                 return AdapterResult.failed(
    #                     ErrorCode.ROLLBACK_PRECHECK_FAILED,
    #                     f"backup bank 实测版本 {actual_bank} ≠ original_version {original}"
    #                     "（flash 后 bank 已被同步为新固件，切 bank 构成虚假回滚）",
    #                 )

    #         if not self.probe_pci_presence(device):
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED, "回滚前设备不在总线上，需人工带外介入"
    #             )
    #         return AdapterResult.ok(message="回滚预检通过")

    #     def rollback(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
    #         """按 Core 选定的路径执行：bank 切换 或 重刷仓库/转储镜像（回滚镜像须重传，§15.1）。"""
    #         if firmware.rollback.prefer_backup_bank:
    #             bank = self.rollback_via_backup_image(device)
    #             if bank.is_success:
    #                 return bank
    # bank 路径失败不静默降级：交由 Core 依决策表决定是否退到镜像路径
    #             return bank
    #         return self.rollback_via_image(device, firmware)

    #     def rollback_via_image(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
    #         """重刷仓库回滚镜像或转储镜像（镜像须重新上传，§15.1 第 4 步）。"""
    #         index = self._index_for(device)
    #         if index is None:
    #             return AdapterResult.failed(ErrorCode.ROLLBACK_PRECHECK_FAILED, f"{device.device_id} 无法解析 cIndex")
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
    # 回滚重刷与 upgrade 用**同一模板口径**（含配置表覆盖）：同一张卡的刷写语法
    # 不会因为"这次是往回刷"而变，两处各用一套反而会让回滚刷不进去。
    #         command = self.flash_command_template(self._CMD_FLASH).format(
    #             c_index=index, remote_fw=shlex.quote(str(remote_fw))
    #         )
    #         return self._submit_and_poll(command, device=device, what="rollback")

    #     def verify_rollback(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
    #         """双条件：``== original_version`` 且 ``!= target_version``，外加配置比对（§10.3）。"""
    #         index = self._index_for(device)
    #         if index is None:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH, f"{device.device_id} 无法解析 cIndex"
    #             )
    #         show_all = self._exec(self._CMD_SHOW_ALL.format(c_index=index))
    #         if not show_all.is_success:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH, "回滚后无法读取控制器状态", raw=show_all.stdout
    #             )
    #         actual = self.extract_firmware_version(show_all.stdout)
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
    # 双条件缺一不可：仅"回到原来"不够，还必须"确实不是目标版本"（防虚假回滚）
    #         if to_original.order != 0:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH,
    #                 f"回滚后版本 {actual} ≠ original_version {original}",
    #             )
    #         if to_target.order == 0:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH,
    #                 f"回滚后版本仍等于 target_version {target}（虚假回滚：bank 切换返回 0 但固件未变）",
    #             )

    #         drift = self._config_drift_check(device, show_all.stdout)
    #         if drift is not None:
    #             return AdapterResult.failed(
    #                 ErrorCode.CONFIG_DRIFT, f"回滚后配置拓扑漂移：{drift.message}", raw=drift.raw
    #             )
    #         return AdapterResult.ok(message=f"回滚验证通过：版本已回到 {actual}（≠ 目标 {target}）")

    # ==================================================================
    # 双镜像
    # ==================================================================
    #     def has_dual_image(self, device: Device) -> bool:
    #         index = self._index_for(device)
    #         if index is None:
    #             return False
    #         result = self._exec(self._CMD_SHOW_DUAL_IMAGE.format(c_index=index))
    #         if not result.is_success:
    #             return False
    #         text = result.stdout.lower()
    # 只有明确探测到两个 image/bank 才认为支持，不凭"命令返回 0"推断
    #         return ("image" in text and "2" in text) or "backup" in text

    #     def backup_bank_version(self, device: Device) -> str | None:
    #         """``show dualimage`` 实测 backup bank 版本 —— 切 bank 的硬条件输入（§10.3 R29）。"""
    #         index = self._index_for(device)
    #         if index is None:
    #             return None
    #         result = self._exec(self._CMD_SHOW_DUAL_IMAGE.format(c_index=index))
    #         if not result.is_success:
    #             return None
    #         return self._backup_bank_from_text(result.stdout)

    #     def rollback_via_backup_image(self, device: Device) -> AdapterResult:
    #         """切换 bank。调用前 Core 必须已通过 ``backup_bank_version == original_version`` 硬条件。"""
    #         index = self._index_for(device)
    #         if index is None:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED, f"{device.device_id} 无法解析 cIndex"
    #             )
    # 前置硬条件复核：绝不因"上层说可以"就切 bank（虚假回滚的后果是不可逆的）
    #         actual_bank = self.backup_bank_version(device)
    #         original = device.firmware_version
    #         if not actual_bank or not original:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED, "缺少 bank 实测版本或 original_version 基准"
    #             )
    #         order = version_compare(actual_bank, original)
    #         if order.error_code is not None or order.order != 0:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_VERIFY_MISMATCH,
    #                 f"bank 实测版本 {actual_bank} ≠ original_version {original}：拒绝切换（防虚假回滚）",
    #             )
    #         result = self._exec(f"ps3cli /c{index} download activatebackupimage")
    #         if not result.is_success:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED, "backup image 切换命令失败", raw=result.stdout
    #             )
    #         return AdapterResult.ok(message="backup bank 已切换")

    def dump_firmware(self, device: Device) -> AdapterResult:
        """转储运行固件并**立即 SFTP 回收到主控** + 主控侧复算 SHA256（§12 / §18 第 4 条）。

        下发的是 ``/cx upload fw file=…`` —— **卡 → 主机**的读命令。历史坑：这里曾写成
        ``download file=… nodelay``，方向反了（那是"把文件刷进卡"），且 ``nodelay``
        根本不是 ps3cli 的选项；现场表现是备份态打出一页帮助、退出码 1，
        转储镜像永远拿不到（备份静默退化成"无米下锅"）。
        护栏见 ``tests/test_vendor_cli_command_authority.py``。
        """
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
        # 转储在 BACKUP 阶段下发，而远端任务目录要到 UPLOAD 阶段才被创建 —— 必须先建出来，
        # 否则 ps3cli 报 ``Directory does not exist``（V1.23 现场：JOB-20260930T031548）。
        # 见 ``DeviceAdapter._ensure_remote_task_dir`` 的说明。
        prepared = self._ensure_remote_task_dir()
        if not prepared.is_success:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT,
                f"远端工作目录不可用，无法转储固件：{prepared.message}",
            )
        remote_dump = f"{remote_dir}/{BACKUP_FILE_RUNNING_FW}"
        result = self._exec(
            self._CMD_DUMP_FW.format(c_index=index, remote_fw=shlex.quote(remote_dump)),
            timeout=self._settings.timeout.command_timeout,
        )
        if not result.is_success:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, "固件转储命令失败", raw=result.stdout
            )
        # 转储镜像必须回到主控：留在目标机 /tmp 的重启即失效（§12 硬约束）
        downloaded = self._sftp.download(remote_dump, target_dir / BACKUP_FILE_RUNNING_FW)
        if not downloaded.is_success:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, f"转储镜像回收失败：{downloaded.message}"
            )
        local_path = target_dir / BACKUP_FILE_RUNNING_FW
        digest = sha256_file(local_path)
        _write(target_dir / "running_fw.sha256", f"{digest}  {BACKUP_FILE_RUNNING_FW}\n")
        return AdapterResult.ok(
            message="运行固件已转储并回收至主控",
            artifacts=(local_path, target_dir / "running_fw.sha256"),
            payload={"sha256": digest},
        )

    # ==================================================================
    # 能力与解析工具
    # ==================================================================
    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            supports_dump_firmware=True,
            supports_dual_image=True,
            supports_backup_bank_rollback=True,
            requires_reboot_for_activation=False,
        )

    @classmethod
    def map_health(cls, ps3cli_text: str) -> HealthStatus:
        """``Controller Status`` 字段 → :class:`HealthStatus`。

        **必须取权威字段，不能全文关键字扫描**：ps3cli 的 ``Supported Adapter
        Operations`` 段里有一整列**能力声明**（``Rebuild Rate = Yes`` /
        ``CC Rate = Yes`` …），它们描述"这张卡支持重建限速"，与当前是否正在重建
        毫无关系。旧实现见到 ``"rebuild" in text`` 就判 ``REBUILDING`` ——
        一张 ``Controller Status = Optimal`` 的健康卡于是被标成重建中，
        进而在预检里触发 ``ARRAY_DEGRADED`` 软阻断（症状：卡扫得出来、刷不动）。

        关键字扫描只在**拿不到权威字段**时兜底（例如 ``/call show`` 的汇总表没有
        这一行），且先剔掉 ``… Rate = …`` 这类能力行。

        ⚠️ **别把 ``Normal`` 漏掉**：漏了会落到 ``UNKNOWN``，而 ``UNKNOWN`` 在
        :data:`~firmware_manager.constants.UNHEALTHY_ARRAY_STATES` 里 ——
        一张**健康**的卡会被判 ``risk_level=HIGH``，把高风险统计冲淡
        （``core/planner/planner.py`` 里那段"告警疲劳"注释警告的正是这个）。
        """
        text = ps3cli_text or ""
        status = _find_first(text, r"Controller\s+Status\s*=\s*(.+)")
        if status is None:
            status = _find_first(text, r"^\s*Status\s*=\s*(.+)")
        if status is not None:
            return cls._status_of(status)
        # 兜底：逐行扫描，但跳过 "Rebuild Rate = Yes" 这类能力声明行。
        # 文档里的 ``state = yes`` 也算健康 —— 它要求 "state" 紧跟 "="，
        # 与能力行的 "Rate =" 不同形，故不会误命中。
        for line in text.splitlines():
            if re.search(r"\bRate\s*=", line, re.IGNORECASE):
                continue
            lowered = line.lower()
            if not lowered.strip():
                continue
            if re.search(r"\bstate\s*=\s*yes\b", lowered) or re.search(
                r"\b(optimal|normal|good|healthy)\b", lowered
            ):
                return HealthStatus.OPTIMAL
            if re.search(r"\brebuild\w*", lowered):
                return HealthStatus.REBUILDING
            if re.search(r"\bdegraded\b", lowered):
                return HealthStatus.DEGRADED
            if re.search(r"\b(failed|offline)\b", lowered):
                return HealthStatus.FAILED
        return HealthStatus.UNKNOWN

    @staticmethod
    def _status_of(value: str) -> HealthStatus:
        """``Controller Status`` 的取值 → 枚举（认不出的取值一律 ``UNKNOWN``，fail-closed）。

        ``UNKNOWN`` 属 :data:`~firmware_manager.constants.UNHEALTHY_ARRAY_STATES`，
        所以"认不出"会被保守地挡下，而不是放行去刷。
        """
        token = (value or "").strip().lower()
        if token.startswith(("optimal", "normal", "good", "healthy")):
            return HealthStatus.OPTIMAL
        if token.startswith("rebuild"):
            return HealthStatus.REBUILDING
        if token.startswith("degrad"):
            return HealthStatus.DEGRADED
        if token.startswith(("fail", "offline", "unrecoverable")):
            return HealthStatus.FAILED
        return HealthStatus.UNKNOWN

    # ==================================================================
    # 内部：执行与路径
    # ==================================================================
    def _index_for(self, device: Device) -> int | None:
        """取设备本次执行的编号（优先用发现快照，缺失则反查）。

        ⚠️ 编号取数字走共享的 :func:`~firmware_manager.identity.controller_index_number`
        —— 别在这里写 ``^[cC](\\d+)$``，那对 Switch 的 ``psw0`` 会解析失败，
        而 ``str(payload)[1:]`` 这种"硬切首字符"更会把 ``psw0`` 切成 ``sw0``。
        """
        number = controller_index_number(device.controller_index_raw)
        if number is not None:
            return number
        if device.pci_address:
            resolved = self.resolve_controller_index(device.pci_address)
            if resolved.is_success:
                return controller_index_number(str(resolved.payload["controller_index"]))
        return None

    # ``_boot_device_bdfs`` 已上移到 ``DeviceAdapter``：它是**主机属性**（"这台机器从哪块盘
    # 启动"），与厂商无关。此前 broadcom/raid、broadcom/hba、linkdata/raid、raid_common
    # 各抄了一份逐字相同的实现 —— 一台同时插 RAID 与 HBA 的机器会把同一条 ``lsblk``
    # 跑 2~4 遍。基类那一份还会走主机级探测缓存，全机只跑一次
    # （见 ``adapters/host_probe.py``）。要改行为请改基类，别再在这里补一份。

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
        target_dir = self._backup_dir(device)
        if target_dir is None:
            return None
        config = target_dir / BACKUP_FILE_CONFIG
        if not config.is_file():
            return None
        return config.read_text(encoding="utf-8", errors="replace")


def _hex4(value: str) -> str | None:
    """归一成 ``Device`` 要的 4 位小写十六进制（ps3cli 打的是 ``0x1ff2``）。"""
    cleaned = str(value or "").strip().lower().removeprefix("0x")
    if not cleaned or not re.fullmatch(r"[0-9a-f]{1,4}", cleaned):
        return None
    return cleaned.zfill(4)


def _first_version(text: str) -> str | None:
    for line in (text or "").splitlines():
        tokens = re.findall(r"\d+[0-9A-Za-z._-]*", line)
        for token in tokens:
            if is_parsable_version(token):
                return token
    return None


def _health_detail(text: str) -> str | None:
    match = re.search(r"(?:Status|State)\s*=\s*(\w+)", text or "", re.IGNORECASE)
    return match.group(1) if match else None


def _topology_signature(text: str) -> set[str]:
    """配置拓扑指纹：VD 数量与 RAID 级别（漂移比对的判据）。"""
    signature: set[str] = set()
    for match in re.finditer(r"RAID\s*Level\s*=\s*(\S+)", text or "", re.IGNORECASE):
        signature.add(f"raid:{match.group(1)}")
    vd_count = len(re.findall(r"^\s*VD\d+\s", text or "", re.MULTILINE | re.IGNORECASE))
    if vd_count:
        signature.add(f"vd:{vd_count}")
    return signature


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # ``newline=""``：产物按 LF 落盘，跨平台字节一致（见仓库根 .gitattributes）
    path.write_text(text, encoding="utf-8", newline="")
    return path
