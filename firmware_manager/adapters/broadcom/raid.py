"""``BroadcomRAIDAdapter`` —— 接管 ``storcli64``（PRD §9，V1.0 交付）。

迁移原 Ansible 的 ``Get show all`` / ``Get build mode`` 逻辑到本类的解析实现。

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
from typing import Any, Final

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
from ...versioning import canonical_version, is_parsable_version, version_compare
from ..base import AdapterCapabilities, DeviceAdapter
from ..parsing import (
    BDF_AT_LINE_START_RE,
    PCI_ADDRESS_ANY_RE,
    controller_binding_of_pci,
    controller_index_of_pci,
    find_firmware_version,
    find_pci_address,
    find_pci_ids,
    infer_vendor_model,
    lspci_presence_command,
)
from ..parsing import find_first as _find_first
from ..parsing import split_controller_blocks as _split_controller_blocks
from ..registry import register_adapter

__all__ = ["BroadcomRAIDAdapter"]


@register_adapter
class BroadcomRAIDAdapter(DeviceAdapter):
    """Broadcom MegaRAID 系列（如 9560-16i），管理工具 ``storcli64``。"""

    name = "BroadcomRAIDAdapter"
    supported_device_types = (DeviceType.RAID.value,)
    tool_binary = "storcli64"

    # ---- 命令模板（仅本类可见；参数一律 shlex.quote 后拼装，禁止字符串裸拼）----
    _CMD_TOOL_VERSION = "storcli64 -v"
    _CMD_SHOW_ALL = "storcli64 /c{c_index} show all"
    #: 控制器状态与拓扑**摘要**（DG / VD / PD 清单 + 各层状态）——预检读它，
    #: 备份产物 ``config.txt`` 也落它。
    #:
    #: ⚠️ 这里原本另有一条 ``_CMD_SHOW_CFG = "storcli64 /cN show config"``，但 storcli
    #: 在**控制器层没有** ``show config`` 这个子命令：Broadcom TechDocs「Controller Show
    #: Commands」的清单里只有 ``show`` / ``show all`` / ``show termlog`` 等，没有它。
    #: 现场实测（2026-10-06 srv-001 ``MegaRAID 9560-8i 4GB``，``JOB-20261006T020316``）回的是
    #: ``syntax error, unexpected TOKEN_CONFIG, expecting $end`` + 一页帮助 + 退出码 1，
    #: 而它在 :meth:`backup` 里被当成**硬条件** —— 后果是这张卡每一次都在备份步骤
    #: ``BACKUP_FAILED`` 阻断，固件一个字节都没被碰过。护栏见
    #: ``tests/test_vendor_cli_command_authority.py``。
    _CMD_SHOW_CTRL = "storcli64 /c{c_index} show"
    #: 发现与 cIndex 反查都走这一条：``/call show all`` 才输出**每个控制器**的
    #: ``Controller = N`` / ``PCI Address =`` / ``FW Package Version =`` 明细。
    #: 而 ``/call show`` 只给一张汇总表格（无 key=value 字段），拿它去解析 BDF
    #: 必然读不到值 —— 这是"BDF 抓取不正确"的根因之一。
    _CMD_SHOW_ALL_CONTROLLERS = "storcli64 /call show all"
    _CMD_LIST_CONTROLLERS = "storcli64 /call show"
    #: 控制器配置**导出到文件**。Broadcom TechDocs 的写法是 ``get config file=``
    #: （对应导入为 ``set config file=``）；旧值 ``/cx save <path>`` 在本家族里查无此命令。
    #: **当前未被调用**：备份快照走 ``show all`` + ``show``（见 :meth:`backup`），而导出成
    #: 文件还要先建远端目录再 SFTP 回收，属独立改动。留在这里是为了"哪天要真存一份
    #: 可导入的配置"时有厂商认的写法可抄，而不是又照 ``show config`` 猜一条。
    _CMD_SAVE_CFG = (
        "storcli64 /c{c_index} get config file=/tmp/fwmanager/{job_id}/{task_id}/config.txt"
    )
    #: ⚠️ **空串 = 本 Adapter 不实现固件转储**（不是"忘了填"）。
    #:
    #: 历史值 ``storcli64 /c{c_index} download file={remote_fw} nodelay`` 有两个问题：
    #:
    #: 1. ``nodelay`` 不是 storcli 的选项。官方 StorCLI 参考手册（rev F）与 Broadcom
    #:    techdocs 的语法行都只给 ``download file=<filepath> [fwtype=<val>] [nosigchk]
    #:    [noverchk] [resetnow] [force]``（手册里 ``nodelay`` 命中 0 次）。
    #: 2. **方向反了**：``download`` 是"主机 → 卡"（刷固件），而转储要的是"卡 → 主机"。
    #:    在**备份态**下发一条写命令，一旦目标机同名文件已存在就是"备份步骤把固件刷了"
    #:    ——状态与命令不匹配，属最不该出现的一类偏差。
    #:
    #: 与 ps3cli 同词的 ``upload fw file=`` 在 storcli 手册与 techdocs 里都查无，所以这里
    #: **宁可留空**（fail-closed：转储不可用 → 回滚退化到仓库镜像），也不写一条没验证过的
    #: 命令。但更正一句："storcli 没有卡 → 主机的读回命令"并**不准确** —— Broadcom 清单里
    #: 有 ``/cx get firmware file=`` / ``get fwbackup file=`` / ``get flash file=``，只是"哪一个
    #: 才等于当前运行固件"未在本版真机实测过（拿错一个就是一次虚假回滚）。要先把这件事
    #: 实测清：在真机上各跑一条，比对它们与 ``download`` 所用镜像的字节关系。
    #: 护栏见 ``tests/test_vendor_cli_command_authority.py``。
    _CMD_DUMP_FW = ""
    #: 内置刷写模板（产品表没给 ``upgrade_command`` 时才用）。
    #: ``activate`` **不是 storcli 的选项**，在线固件更新是 ``ResetNow``（手册写作
    #: ``resetnow``，StorCLI 不区分大小写）。产品表里 Broadcom 各行登的正是 ``ResetNow``，
    #: 这里与它对齐，免得"删掉产品表那一行"之后刷写静默失败。
    _CMD_FLASH = "storcli64 /c{c_index} download file={remote_fw} ResetNow"
    _CMD_SHOW_DUAL_IMAGE = "storcli64 /c{c_index} show dualimage"
    _CMD_PCI_RESCAN = "echo 1 > /sys/bus/pci/rescan"
    _CMD_LSBLK_PHY = "lsblk -o NAME,PKGVER,PHY-DEV"

    #: 阵列可接受状态（其余一律软阻断，§17.1 设备健康门槛）。
    _HEALTHY = frozenset({"Optimal", "Yes"})

    # ⚠️ 2026-09-30 删：``_CTRL_INDEX_RE`` / ``_FW_PACKAGE_RE`` 曾在这里定义但**全仓零引用**
    # （真正的解析在 ``_controller_detail_text`` 里就地 ``re.match``，且口径并不相同 ——
    # 常量不允许行首空格）。同样的两份还抄在 linkdata/raid.py 里，一并删。
    # 双份死正则只会让人以为"改这里能改行为"，故删除；要复活请直接改解析处。
    #: BDF 与 lspci 行首形态都交给 adapters/parsing.py 统一口径
    #: （``.`` 与 ``:`` 两种 function 分隔符都要认，见该模块文档）。
    _PCI_ADDR_RE = PCI_ADDRESS_ANY_RE
    _BDF_IN_LSPCI_RE = BDF_AT_LINE_START_RE

    #: "每个控制器一份明细"的文本快照（``None`` = 尚未读取）。
    #: 只在**刷写前校验窗口**内复用，清空时机由 ``TaskRunner._upgrade`` 显式控制
    #: （见 :meth:`reset_controller_snapshot`）—— 与 ``LinkdataRAIDAdapter`` 同口径。
    _controller_detail_cache: str | None = None

    # ==================================================================
    # 定位与解析
    # ==================================================================
    def resolve_controller_index(self, pci_address: str) -> AdapterResult:
        """``storcli64 /call show all`` 输出的 PCI 地址 → cIndex 反查（两次解析须一致）。"""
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
                f"storcli64 输出中未找到 PCI 地址 {pci_address} 对应的控制器（禁止用 c0 兜底）",
                raw=text[:2000],
            )
        return AdapterResult.ok(
            message=f"cIndex 反查成功：{pci_address} → c{index}",
            payload={"controller_index": f"c{index}", "pci_address": pci_address},
        )

    def controller_binding_of(self, pci_address: str) -> dict[str, str] | None:
        """``BDF → {cIndex, 型号, 序列号}``：型号与控制器序号对得上的证据。

        与 :meth:`resolve_controller_index` 同源（同一份 ``show all`` 文本、同一个块），
        只多读了型号与序列号 —— 现场一台机器上 RAID 与 HBA 常并存（c0/c1），
        多读这两项才能在刷之前确认"c1 就是那张 9560-16i"。
        """
        text = self._controller_detail_text()
        if text is None:
            return None
        return controller_binding_of_pci(text, pci_address)

    @classmethod
    def _parse_controller_index(cls, text: str, pci_address: str) -> int | None:
        """在控制器明细文本里定位该 BDF 所属控制器的 cIndex。

        走共享的 :func:`~firmware_manager.adapters.parsing.controller_index_of_pci`
        （按 ``Controller = N`` 逐块 + 两侧归一化比对）。多控制器机器上同一份输出里有
        多个 BDF，不切块就无法确定归属；两侧都归一化才能同时认
        ``0000:3b:00:0`` / ``00:41:00:00`` / ``41:00.0`` 三种现场形态。
        """
        return controller_index_of_pci(text, pci_address)

    # ==================================================================
    # 取"每个控制器的明细文本"
    # ==================================================================
    def _controller_indices(self) -> list[int]:
        """``storcli64 /call show`` 汇总表格里的控制器编号；认不出时只试 ``c0``。"""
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
        部分 storcli 版本对 ``/call show all`` 支持不完整，逐台问一定能拿到。

        结果在**同一刷写前校验窗口内**复用（见 :attr:`_controller_detail_cache`）：
        cIndex 复校与型号复核问的是同一份输出，逐次重发只是把同一条命令打两遍。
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
        # 读不到也缓存：同一窗口里重问一次同样是失败，只会把"工具不可用"写两遍。
        self._controller_detail_cache = text or None
        return self._controller_detail_cache

    def reset_controller_snapshot(self) -> None:
        """清空控制器明细快照 —— 由 ``TaskRunner._upgrade`` 在进入刷写前校验窗口时调用。

        见 ``LinkdataRAIDAdapter.reset_controller_snapshot`` 与基类说明：
        不复用旧快照，cIndex 复校才是一次**新读**，``CONTROLLER_INDEX_DRIFT`` 才拦得住。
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
        """``storcli64 -v`` 可用性 + 版本下限（``min_tool_version``）+ 权限。"""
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

    # **工具版本不参与判定**（用户口径，2026-09-30）：只要工具**存在且可用**即放行。
    # 原实现全仓零调用，属"声明了却没接线的门禁"；按"停用不删"惯例整段注释保留，
    # 不要重新接线。对应改动见 ``core/preflight/checks.py``（移除 ``tool_min_version``、
    # 补 ``tool_exists``）与 ``core/models/manifest.py``。与 ``LinkdataRAIDAdapter`` 同口径。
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
                "storcli64 无法读取控制器明细（工具不可用、权限不足或驱动未加载）",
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
                "storcli64 未发现任何控制器（可能无权限或驱动未加载）",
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
        # 报成工具厂商 Broadcom，匹配与人工核对都依赖这两个字段的准确性。
        vendor, model = infer_vendor_model(block, default_vendor="Broadcom")
        board = _find_first(block, r"Board\s+Name\s*=\s*(.+)") or _find_first(
            block, r"Board\s+ID\s*=\s*(\S+)"
        )
        firmware = self.extract_firmware_version(block)
        mode = _find_first(block, r"Controller\s+Mode\s*=\s*(\S+)") or "RAID"
        health = self.map_health(block)

        metadata: dict[str, str] = {"controller_index_raw": f"c{index}"}
        device: dict[str, Any] = {
            "device_type": DeviceType.RAID.value,
            "vendor": vendor,
            "model": model,
            "controller_mode": ControllerMode.IT.value
            if str(mode).upper() in {"IT", "HBA"}
            else ControllerMode.RAID.value,
            "controller_index_raw": f"c{index}",
            "health": health.value,
            "health_detail": _health_detail(block),
            "adapter": self.name,
            "metadata": metadata,
        }
        if pci:
            device["pci_address"] = pci.strip()
        # PCI 身份（``Vendor Id = 0x1000`` / ``Device Id = 0xE6``）：这是"用 PCI ID
        # 反查型号/设备类型"的输入 —— 缺了它，一张被本 Adapter 误报成 RAID 的 HBA
        # （三模卡同卡不同模式）就无法被固件仓库里的 Manifest 纠正回 HBA。
        device.update(find_pci_ids(block))
        if serial:
            device["serial"] = serial.strip()
        if board:
            device["board_id"] = board.strip()
        # 身份安全网：``device_id`` 只能由 pci / serial / board_id 派生（§8 R1），
        # 三者全缺时**不能**把这条抛给引擎 —— 引擎对身份缺失是 fail-fast，
        # 一条没有身份的块会让**整台机器**的扫描失败（现场实测：``show all`` 的
        # 命令级表头段就是这种块）。这里直接丢弃，其余控制器的结果照常返回。
        if not any(device.get(key) for key in ("pci_address", "serial", "board_id")):
            return None
        if firmware:
            device["firmware_version"] = firmware.strip()
            if is_parsable_version(firmware.strip()):
                device["firmware_version_canonical"] = canonical_version(firmware.strip())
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
                f"控制器 c{index} 状态 {health.value}：默认阻断，需 --force --reason 显式覆盖（§17.1）",
                raw=result.stdout[:2000],
            )
        return AdapterResult.ok(message=f"控制器 c{index} 状态 Optimal", raw=result.stdout[:2000])

    def backup(self, device: Device) -> AdapterResult:
        """``show all``（硬条件）+ ``show`` 拓扑摘要 + 可选 ``dump_firmware``；产物目录键为 ``device_id``。

        **为什么不再单独跑一条** ``show config``：storcli 在控制器层没有这个子命令（见
        :attr:`_CMD_SHOW_CTRL` 的说明），拿它当硬条件等于让每张 Broadcom RAID 卡必挂
        ``BACKUP_FAILED``。现场快照要的是"刷之前这台控制器长什么样"：
        ``show all`` 给全量明细（Basics / Version / Policies / Status / DG-VD-PD 清单），
        ``show`` 给同一份拓扑的摘要。拿不到 ``show`` 不阻刷写 —— 退回 ``show all``，
        与 ``LinkdataRAIDAdapter.backup`` / ``BroadcomHBAAdapter.backup`` 同一口径。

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
                f"控制器状态快照失败（c{index}）：无现场快照即禁止刷写",
                raw=show_all.stdout or show_all.stderr,
            )
        # 拓扑摘要是**加分项**不是第二道门槛：与 ``show all`` 出自同一个工具，
        # 真拿不到就用明细顶上，不值得为它多一种阻断。
        summary = self._exec(self._CMD_SHOW_CTRL.format(c_index=index))
        config_text = (
            summary.stdout
            if summary.is_success and (summary.stdout or "").strip()
            else show_all.stdout
        )

        target_dir.mkdir(parents=True, exist_ok=True)
        artifacts: list[Path] = []
        artifacts.append(_write(target_dir / BACKUP_FILE_CONFIG, config_text))
        artifacts.append(_write(target_dir / BACKUP_FILE_CONTROLLER, show_all.stdout))
        artifacts.append(
            _write(
                target_dir / BACKUP_FILE_FIRMWARE_INFO,
                "\n".join(
                    [
                        f"device_id={device.device_id}",
                        f"pci_address={device.pci_address or ''}",
                        f"serial={device.serial or ''}",
                        f"controller_index=c{index}",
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
            raw=config_text[:4000],
            artifacts=tuple(artifacts),
            payload={"config_text": config_text},
        )

    def upload(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """SFTP 到 ``<remote_work_dir>/<job_id>/<task_id>/``，随后远端重算 SHA256。"""
        return self._upload_firmware(device, firmware)

    def override_points(self) -> tuple[tuple[str, str], ...]:
        """本 Adapter 下发内置模板的位置（升级 flash）。

        必须经 :meth:`~firmware_manager.adapters.base.DeviceAdapter.flash_command_template`
        —— 绕过它就会让"产品表里的命令到底生效了没"无从核对。
        """
        return (("升级 flash", self._CMD_FLASH),)

    def upgrade(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """提交-轮询执行 flash（nohup + rc 文件，§15.3）；调用前须二次复校远端哈希。

        命令模板默认取本类的 :attr:`_CMD_FLASH`；产品配置表（``products.yaml``）给本型号
        登了 ``upgrade_command`` 且过得了工具名/占位符自证时，以表为准（§9 D1）。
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

        command = self.flash_command_template(self._CMD_FLASH).format(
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
    # 回滚重刷与 upgrade 用**同一模板口径**（含配置表覆盖），两处各用一套会让回滚刷不进去。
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
    #         result = self._exec(f"storcli64 /c{index} download activatebackupimage")
    #         if not result.is_success:
    #             return AdapterResult.failed(
    #                 ErrorCode.ROLLBACK_PRECHECK_FAILED, "backup image 切换命令失败", raw=result.stdout
    #             )
    #         return AdapterResult.ok(message="backup bank 已切换")

    def dump_firmware(self, device: Device) -> AdapterResult:
        """转储运行固件并**立即 SFTP 回收到主控** + 主控侧复算 SHA256（§12 / §18 第 4 条）。

        **本 Adapter 目前恒返回 ``not_supported``**：storcli 没有"把卡上固件读回文件"的
        命令（见 :attr:`_CMD_DUMP_FW` 的说明），所以这里**一条命令都不下发**就退出。
        旧实现会在备份态下发 ``download file=… nodelay`` —— 那是写命令，方向与状态都不对。

        为什么保留方法而不删：``dump_firmware`` 是否被覆写决定 plan 期的
        ``RollbackPath``（``core/planner/planner.py::_adapter_supports_dump``），
        删掉会让"仓库镜像 / 转储兜底"的判定链少一环；留在这里显式返回 not_supported，
        语义与"没有转储能力"一致，且不影响 plan 期判据。
        """
        if not self._CMD_DUMP_FW:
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
        # 本 Adapter 目前 ``_CMD_DUMP_FW`` 为空、走不到这里；仍然先建目录 ——
        # 一旦哪天补上读回命令，不会重犯"转储写在还不存在的任务目录上"（V1.23 现场）。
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
        """⚠️ ``supports_dump_firmware=True`` 与 :meth:`dump_firmware` 恒返回
        ``not_supported`` **不一致**，刻意保留（详见技能 §7.19）：改成 False 会改变
        Broadcom 型号的能力判定口径，属产品口径变更，需显式拍板后再动。
        """
        return AdapterCapabilities(
            supports_dump_firmware=True,
            supports_dual_image=True,
            supports_backup_bank_rollback=True,
            requires_reboot_for_activation=False,
        )

    @classmethod
    def map_health(cls, storcli_text: str) -> HealthStatus:
        """``Controller Status`` 字段 + 状态关键字 → :class:`HealthStatus`。

        ⚠️ **不能裸搜关键字**：``storcli64 /c0 show all`` 里有大量"不是状态"的行，
        旧实现把它们当状态，把**健康**卡判成 ``REBUILDING``（``REBUILDING`` 在 §17.1
        是软阻断 ``ARRAY_DEGRADED`` → "设备页显示重建中、点升级直接被拦"）。
        现场实测（2026-10-06，srv-001 ``MegaRAID 9560-8i 4GB``，``JOB-20261006T004440``
        等三次 Job 全部 ``BLOCKED``）踩到的是两条：

        * ``Force Rebuild = Yes`` —— "这张卡**支持**强制重建"的**能力声明**；
        * ``Failed to get lock key on bootup = No`` —— 字段名带 "Failed"，
          取值却是否定，说的是"**没有**失败"。

        :func:`_health_haystack` 负责把它们剔掉（旋钮 / 能力开关 / 否定取值，
        前两类是**名字表**、最后一类是**取值形态**，才追得上厂商新增字段）。

        判定顺序（**顺序即语义，别调换**）：

        1. **明确的坏信号优先** —— VD 降级 / 重建**不会**改 ``Controller Status``
           （那个字段只描述控制器自身），所以坏信号必须能盖过权威字段，
           否则阵列门槛形同虚设；
        2. 没有坏信号时看 ``Controller Status`` —— 它能认出 ``Offline`` 这类
           **没有关键字可循**的取值，认不出的取值一律 ``UNKNOWN``（fail-closed）；
        3. 最后才是"健康关键字"与无阵列卡的 ``Status = OK|Success`` 兜底。
        """
        text = storcli_text or ""
        haystack = _health_haystack(text)
        if not haystack.strip():
            return HealthStatus.UNKNOWN
        if "rebuild" in haystack:
            return HealthStatus.REBUILDING
        if "degraded" in haystack or "failed" in haystack:
            return HealthStatus.DEGRADED if "degraded" in haystack else HealthStatus.FAILED
        status = _find_first(text, r"Controller\s+Status\s*=\s*(.+)")
        if status is not None:
            return cls._status_of(status)
        if "optimal" in haystack or re.search(r"\bstate\s*=\s*yes\b", haystack):
            return HealthStatus.OPTIMAL
        # 无阵列的卡（如三模 HBA 走 storcli）没有 ``Optimal`` 字样，只有
        # ``Controller Status = OK`` / ``Status = Success``。没有这一档，
        # 这类设备在界面上的健康度永远是"未知"。
        if re.search(
            r"^\s*(?:controller\s+)?status\s*[=:]\s*(?:ok|success)\s*$", haystack, re.MULTILINE
        ):
            return HealthStatus.OPTIMAL
        return HealthStatus.UNKNOWN

    @classmethod
    def _status_of(cls, value: str) -> HealthStatus:
        """``Controller Status`` 的取值 → 枚举（认不出的取值一律 ``UNKNOWN``，fail-closed）。

        ``UNKNOWN`` 属 :data:`~firmware_manager.constants.UNHEALTHY_ARRAY_STATES`，
        所以"认不出"会被保守地挡下，而不是放行去刷。
        """
        token = (value or "").strip().lower()
        if token.startswith(("optimal", "optl", "ok", "success", "normal", "good", "healthy")):
            return HealthStatus.OPTIMAL
        if token.startswith(("rebuild", "rbld", "recon")):
            return HealthStatus.REBUILDING
        if token.startswith(("degrad", "dgrd", "pdgd")):
            return HealthStatus.DEGRADED
        if token.startswith(("failed", "offline", "offln", "dead")):
            return HealthStatus.FAILED
        return HealthStatus.UNKNOWN

    # ==================================================================
    # 内部：执行与路径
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


def _first_version(text: str) -> str | None:
    for line in (text or "").splitlines():
        tokens = re.findall(r"\d+[0-9A-Za-z._-]*", line)
        for token in tokens:
            if is_parsable_version(token):
                return token
    return None


def _health_detail(text: str) -> str | None:
    """健康明细：优先控制器自述的 ``Controller Status``，其次 ``Status`` / ``State``。

    ⚠️ 直接取第一个 ``(?:Status|State) =`` 会拿到**命令级**的 ``Status = Success``，
    界面上就出现"健康状态 REBUILDING（Success）"这种自相矛盾的说明
    （现场 ``JOB-20261006T004440`` 的日志正是如此）。
    """
    found = _find_first(text, r"Controller\s+Status\s*=\s*(\S+)")
    if found:
        return found.strip()
    match = re.search(r"(?:Status|State)\s*=\s*(\w+)", text or "", re.IGNORECASE)
    return match.group(1) if match else None


def _health_haystack(text: str) -> str:
    """判健康度用的文本：剔掉**调速旋钮**、能力开关行与**否定取值**行。

    现场实测被误判的行（``storcli64 /c0 show all``）：

    * ``Rebuild Rate                    0 %     30%`` —— 重建**速度上限**，不是"正在重建"；
    * ``Auto Rebuild = Off`` / ``Force Rebuild = Yes`` —— 自动重建开关与
      "支持强制重建"的**能力声明**，同样与当前状态无关；
    * ``Failed to get lock key on bootup = No`` —— 字段名带 "Failed"，
      但取值是否定，说的是"**没有**失败"。

    这类行的共同点是"取值不是状态"：旋钮 / 开关 / 能力 / 否定。
    把它们剔掉之后，剩下的 ``rebuild`` / ``degraded`` / ``failed`` 才真的是状态。

    ⚠️ 这只是**兜底**路径 —— 权威判据是 ``Controller Status`` 字段
    （见 :meth:`BroadcomRAIDAdapter.map_health`）。
    """
    keep: list[str] = []
    for line in (text or "").splitlines():
        if _HEALTH_KNOB_RE.search(line):
            continue
        if _CAPABILITY_FLAG_RE.match(line.strip().lower()):
            continue
        if _HEALTH_NEGATIVE_VALUE_RE.search(line):
            continue
        keep.append(line)
    return "\n".join(keep).lower()


#: 健康度判定时要剔除的"旋钮行"（调速上限 / 自动开关 / 能力声明），不是状态。
_HEALTH_KNOB_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:rate|auto\s+rebuild|force\s+rebuild|spin\s+down|copyback)\b", re.IGNORECASE
)

#: 能力开关行（``Support Shield State = No`` / ``Deny SCSI Passthrough = No`` …）。
_CAPABILITY_FLAG_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:deny|support|allow|enable|disable)\w*\b[^=:]*[=:]\s*(?:no|yes|not\s+supported)\s*$"
)

#: **取值为否定**的行：断言的是"某事没有发生"，不可能是坏状态的证据。
#: （``Failed to get lock key on bootup = No`` / ``A rollback operation is in progress = No``）
_HEALTH_NEGATIVE_VALUE_RE: Final[re.Pattern[str]] = re.compile(
    r"[=:]\s*(?:no|off|none|n/?a|not\s+\S+)\s*$", re.IGNORECASE
)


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
