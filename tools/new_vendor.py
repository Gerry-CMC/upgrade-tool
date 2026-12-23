#!/usr/bin/env python3
"""
FirmwareManager 厂商/固件自动配置工具

一键完成：
1. 创建新厂商的 Adapter 代码
2. 创建固件 Manifest
3. 注册 Adapter
4. 更新配置文件

用法：
    python tools/new_vendor.py --help
    python tools/new_vendor.py --vendor Linkdata --product 3260-10i --tool ps3cli --type raid
    python tools/new_firmware.py --vendor Linkdata --product 3260-10i --version 2.10.0.6 --firmware.bin path/to/file
"""

import re
import sys
from pathlib import Path
from typing import Final

import click

#: 设备类型在 Adapter 类名里的大小写（行业惯例，不是 str.capitalize 的结果 ——
#  用 capitalize 会生成 AcmeRaidAdapter，与既有的 BroadcomRAIDAdapter 对不上）。
_TYPE_TOKEN: Final[dict[str, str]] = {
    "raid": "RAID",
    "hba": "HBA",
    "nic": "NIC",
    "switch": "SWITCH",
    "ib": "IB",
}


@click.group()
def cli():
    """FirmwareManager 厂商/固件自动配置工具"""
    pass


@cli.command("new-vendor")
@click.option("--vendor", required=True, help="厂商名称，如 Linkdata")
@click.option("--product", required=True, help="产品型号，如 3260-10i")
@click.option("--tool", required=True, help="管理工具名称，如 ps3cli")
@click.option(
    "--type",
    "device_type",
    required=True,
    type=click.Choice(["raid", "hba", "nic", "ib"]),
    help="设备类型",
)
@click.option("--adapter-name", default=None, help="Adapter 类名（默认自动生成）")
def new_vendor(vendor: str, product: str, tool: str, device_type: str, adapter_name: str | None):
    """创建新厂商的 Adapter"""

    # 规范化参数
    vendor_lower = vendor.lower()
    vendor_camel = "".join(word.capitalize() for word in vendor.split())
    product_slug = product.replace("-", "_").replace(".", "_")

    if adapter_name is None:
        # 设备类型一律用行业大小写（RAID / HBA / NIC / IB），
        # 用 str.capitalize() 会生成 AcmeRaidAdapter，与既有 AcmeRAIDAdapter 不一致。
        adapter_name = f"{vendor_camel}{_TYPE_TOKEN[device_type]}Adapter"

    base_path = Path(__file__).parent.parent
    adapters_path = base_path / "firmware_manager" / "adapters"

    # 1. 创建目录结构
    vendor_dir = adapters_path / vendor_lower
    vendor_dir.mkdir(exist_ok=True)

    # 2. 根据设备类型选择模板
    template_file = vendor_dir / f"{product_slug}.py"
    if device_type == "raid":
        _generate_raid_adapter(template_file, vendor, vendor_camel, tool, adapter_name)
    elif device_type == "hba":
        _generate_hba_adapter(template_file, vendor, vendor_camel, tool, adapter_name)
    else:
        # 其它类型（nic / switch / ib）按"命令驱动骨架"生成：它们与 RAID/HBA 的差异
        # 集中在命令模板与输出正则，而那正是新厂商**必须人工填对**的部分。
        _generate_command_driven_adapter(
            template_file, vendor, vendor_camel, tool, adapter_name, device_type
        )

    # 3. 写包 __init__.py —— **必须在生成类之后再写**
    #    ``ensure_adapters_loaded`` 只做 ``from . import <vendor>``，
    #    若包初始化文件不导入这个模块，``@register_adapter`` 永远不执行，
    #    表现为"文件生成了、注册表也改了，但 adapter 仍未注册"。
    init_file = vendor_dir / "__init__.py"
    init_file.write_text(
        f'"""{vendor} 适配器包。\n\n由 tools/new_vendor.py 生成；新增型号后请把对应模块加进下面的导入。\n"""\n\n'
        f"from .{product_slug} import {adapter_name}\n\n"
        f'__all__ = ["{adapter_name}"]\n',
        encoding="utf-8",
        newline="",
    )

    # 4. 让新类被加载 + 在家族表里登记 (tool, device_type) → 类名
    registry_file = adapters_path / "registry.py"
    _update_registry(registry_file, adapter_name, vendor_lower)
    families_file = adapters_path / "families.py"
    _update_families(families_file, adapter_name, tool, device_type)

    click.echo(f"✅ {vendor} {product} Adapter 创建完成！")
    click.echo(f"   文件：{template_file}")
    click.echo(
        f"   已登记：{registry_file}（加载）+ {families_file}（{tool} + {device_type} → {adapter_name}）"
    )
    click.echo("")
    click.echo("⚠️  这是**骨架**，直接用会出错。必须人工核对：")
    click.echo("    1) 命令语法与目标机工具的实际输出是否一致")
    click.echo("    2) version.regex 能否从输出里正确取到版本号")
    click.echo(
        f"    3) 跑一遍验证：python -c \"import sys; sys.path.insert(0,'.'); "
        f"from firmware_manager.adapters.registry import get_adapter; "
        f"print(get_adapter('{adapter_name}'))\""
    )


def _generate_raid_adapter(
    file_path: Path, vendor: str, vendor_camel: str, tool: str, adapter_name: str
):
    """生成 RAID Adapter 模板"""

    content = f'''\"\"\"``{adapter_name}`` —— 接管 ``{tool}``（PRD §9）。

{vendor} RAID 控制器的管理工具为 {tool}。

**命令归属唯一性（D1）**：下方命令模板是本类私有常量，随代码版本受控、可单测、可快照对比；
``manifest.yaml`` 不得出现任何命令。``{{c_index}}`` 只在**执行期**由
:meth:`~firmware_manager.adapters.base.DeviceAdapter.resolve_controller_index` 反查结果填入，
**禁止**把 ``c0/c1`` 写进身份、主键或目录名（§8 R1/R24）。

**幂等性**：所有方法可安全重复调用；重试与尝试次数上限归 Core，本类内部禁止重试（§9）。
\"\"\"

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
from ...versioning import canonical_version, is_parsable_version, version_compare
from ..base import AdapterCapabilities, DeviceAdapter
from ..parsing import lspci_presence_command
from ..registry import register_adapter

__all__ = ["{adapter_name}"]


@register_adapter
class {adapter_name}(DeviceAdapter):
    """{vendor} RAID 系列，管理工具 ``{tool}``。\"\"\"

    name = "{adapter_name}"
    supported_device_types = (DeviceType.RAID.value,)
    tool_binary = "{tool}"

    # ---- 命令模板（仅本类可见；参数一律 shlex.quote 后拼装，禁止字符串裸拼）----
    _CMD_TOOL_VERSION = "{tool} -v"
    _CMD_SHOW_ALL = "{tool} /c{{c_index}} show all"
    _CMD_SHOW_CTRL = "{tool} /c{{c_index}} show"
    _CMD_SHOW_ARRAY = "{tool} /c{{c_index}} /call show"
    #: ⚠️ **不要**在这里补 ``/cx show config``：storcli / ps3cli 家族在控制器层没有
    #: 这个子命令（现场表现：``syntax error, unexpected TOKEN_CONFIG, expecting $end``
    #: + 一页帮助 + 退出码 1；2026-10-06 它把 Broadcom RAID 的备份步骤硬阻断）。
    #: 配置快照的口径见 :meth:`backup`：``show all`` 当硬条件、``show`` 当拓扑摘要。
    #: 真要把配置导出成文件，用厂商文档里的 ``get config file=``（照抄前先对帮助页）。
    #: **当前未被调用**，只是留一个厂商认的写法可抄。
    _CMD_SAVE_CFG = (
        "{tool} /c{{c_index}} get config file=/tmp/fwmanager/{{job_id}}/{{task_id}}/config.txt"
    )
    #: ⚠️ **转储要的是"卡 → 主机"的读命令**，各家名字不同（storcli/ps3cli 家族是
    #: ``/cx upload fw file=<path>``）。**不要**照抄 ``download file=… nodelay``：
    #: ``download`` 是"主机 → 卡"的**写**命令（在备份态下发它 = 状态与命令不匹配，
    #: 文件若已存在就是"备份步骤把固件刷了"），而 ``nodelay`` / ``activate``
    #: 都不是 storcli/ps3cli 家族的合法选项。
    #: 拿不到该工具的读回命令时**留空** —— 空串 = 未实现，:meth:`dump_firmware`
    #: 会直接返回 not_supported，不会下发任何命令。
    _CMD_DUMP_FW = ""
    #: flash 默认模板；产品配置表（``config/products.yaml``）的 ``upgrade_command``
    #: 可以覆盖它（同一工具的其它刷法，如 ``ResetNow``），见
    #: :meth:`DeviceAdapter.flash_command_template`。
    #: ⚠️ 写之前按该工具的帮助页核对开关：storcli/ps3cli 家族的合法开关是
    #: ``fwtype`` / ``nosigchk`` / ``force`` / ``ResetNow`` / ``noverchk``，
    #: **没有 ``activate``**。
    _CMD_FLASH = "{tool} /c{{c_index}} download file={{remote_fw}} ResetNow"
    _CMD_SHOW_DUAL_IMAGE = "{tool} /c{{c_index}} show dualimage"
    _CMD_PCI_RESCAN = "echo 1 > /sys/bus/pci/rescan"

    #: 阵列可接受状态（其余一律软阻断，§17.1 设备健康门槛）。
    _HEALTHY = frozenset({{"Optimal", "Yes", "Normal"}})

    # ==================================================================
    # 定位与解析
    # ==================================================================
    def resolve_controller_index(self, pci_address: str) -> AdapterResult:
        \"\"\"``{tool} /call show`` 输出的 PCI 地址 → cIndex 反查（两次解析须一致）。\"\"\"
        result = self._exec(self._CMD_SHOW_ARRAY)
        if not result.is_success:
            return result
        index = self._parse_controller_index(result.stdout, pci_address)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                f"{tool} 输出中未找到 PCI 地址 {{pci_address}} 对应的控制器（禁止用 c0 兜底）",
                raw=result.stdout[:2000],
            )
        return AdapterResult.ok(
            message=f"cIndex 反查成功：{{pci_address}} → c{{index}}",
            payload={{"controller_index": f"c{{index}}", "pci_address": pci_address}},
        )

    @classmethod
    def _parse_controller_index(cls, text: str, pci_address: str) -> int | None:
        \"\"\"在 ``/call show`` 文本中定位 BDF 并取其所在块的 cIndex。\"\"\"
        target = (pci_address or "").lower()
        current_controller: int | None = None
        for raw_line in text.splitlines():
            line = raw_line.strip()
            ctrl_match = re.match(r"^Controller\\s*=\\s*(\\d+)", line, re.IGNORECASE)
            if ctrl_match:
                current_controller = int(ctrl_match.group(1))
                continue
            for bdf in cls._PCI_ADDR_RE.findall(line):
                if bdf.lower() == target and current_controller is not None:
                    return current_controller
        # 退化路径：逐行匹配 "cN" 行内出现该 BDF
        for raw_line in text.splitlines():
            match = re.search(r"\\bc(\\d+)\\b", raw_line)
            if match and target and target in raw_line.lower():
                return int(match.group(1))
        return None

    def extract_firmware_version(self, raw_output: str) -> str:
        \"\"\"按 Manifest ``version.regex``（默认取 ``FW Package`` 字段）提取版本。\"\"\"
        return self.extract_with_regex(raw_output, self._active_regex)

    _active_regex: str = r"FW\\s+Package(?:\\s+Version)?[=:\\s]+([0-9][0-9A-Za-z._-]*)"

    def probe_pci_presence(self, device: Device) -> bool:
        \"\"\"``lspci -nnD`` 中是否仍可见该 BDF；不可见时由 Core 走 rescan 恢复窗口（§14）。\"\"\"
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

    def rescan_pci(self) -> AdapterResult:
        \"\"\"触发 PCI 重扫，供 ``DEVICE_LOST_PROBE`` 恢复暂态掉卡（§14 关键约束 7）。\"\"\"
        return self._exec(f"{{self._ssh_prefix()}}bash -c {{shlex.quote(self._CMD_PCI_RESCAN)}}")

    # ==================================================================
    # 主链路
    # ==================================================================
    def detect(self) -> AdapterResult:
        \"\"\"``{tool} -v`` 可用性 + 版本下限（``min_tool_version``）+ 权限。\"\"\"
        result = self._exec(self._CMD_TOOL_VERSION)
        if not result.is_success:
            if result.error_code is ErrorCode.PERM_DENIED:
                return result
            return AdapterResult.blocked(
                ErrorCode.TOOL_MISSING,
                f"厂商工具 {{self.tool_binary}} 不可用（未安装或不在 PATH）",
                raw=result.stdout or result.stderr,
            )
        version = _first_version(result.stdout)
        if version is None:
            return AdapterResult.blocked(
                ErrorCode.TOOL_MISSING,
                f"{{self.tool_binary}} -v 输出无法解析出版本号",
                raw=result.stdout[:1000],
            )
        payload: dict[str, Any] = {{"tool_version": version, "tool_binary": self.tool_binary}}
        return AdapterResult.ok(message=f"{{self.tool_binary}} 可用，版本 {{version}}", payload=payload)

    def discover(self) -> AdapterResult:
        \"\"\"逐控制器 ``show all``，产出 Device 字段字典。\"\"\"
        result = self._exec(self._CMD_SHOW_ARRAY)
        if not result.is_success:
            return result
        text = result.stdout
        
        devices: list[dict[str, Any]] = []
        for block in _split_controller_blocks(text):
            payload = self._parse_controller_block(block)
            if payload is not None:
                devices.append(payload)

        if not devices:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                f"{tool} 未发现任何控制器（可能无权限或驱动未加载）",
                raw=text[:2000],
            )
        return AdapterResult.ok(
            message=f"发现 {{len(devices)}} 个 RAID 控制器",
            raw=text[:8000],
            payload={{"devices": devices}},
        )

    def _parse_controller_block(self, block: str) -> dict[str, Any] | None:
        index = _find_first(block, r"Controller\\s*=\\s*(\\d+)")
        if index is None:
            return None
        pci = _find_first(block, r"PCI\\s+Address\\s*=\\s*([0-9a-fA-F:.]{(12,)})")
        serial = _find_first(block, r"(?:Serial|SN)\\s*(?:Number)?\\s*=\\s*(\\S+)")
        model = _find_first(block, r"Product\\s+Name\\s*=\\s*(.+)")
        board = _find_first(block, r"Board\\s+Name\\s*=\\s*(.+)") or _find_first(block, r"Board\\s+ID\\s*=\\s*(\\S+)")
        firmware = _find_first(block, r"FW\\s+Package(?:\\s+Version)?\\s*=\\s*([0-9][0-9A-Za-z._-]*)")
        mode = _find_first(block, r"Controller\\s+Mode\\s*=\\s*(\\S+)") or "RAID"
        health = self.map_health(block)

        metadata: dict[str, str] = {{"controller_index_raw": f"c{{index}}"}}
        device: dict[str, Any] = {{
            "device_type": DeviceType.RAID.value,
            "vendor": "{vendor}",
            "model": (model or "").strip() or None,
            "controller_mode": ControllerMode.IT.value if str(mode).upper() in {{"IT", "HBA"}} else ControllerMode.RAID.value,
            "controller_index_raw": f"c{{index}}",
            "health": health.value,
            "health_detail": _health_detail(block),
            "adapter": self.name,
            "metadata": metadata,
        }}
        if pci:
            device["pci_address"] = pci.strip()
        if serial:
            device["serial"] = serial.strip()
        if board:
            device["board_id"] = board.strip()
        if firmware:
            device["firmware_version"] = firmware.strip()
            if is_parsable_version(firmware.strip()):
                device["firmware_version_canonical"] = canonical_version(firmware.strip())
        
        device["backup_bank_version"] = self._backup_bank_from_text(block)
        device["is_boot_device"] = "unknown"
        return device

    def _backup_bank_from_text(self, text: str) -> str | None:
        \"\"\"从 ``show all`` / ``show dualimage`` 文本中取 backup bank 实测版本。\"\"\"
        for pattern in (
            r"(?:Backup|Inactive)\\s+(?:Image|Bank|Firmware)(?:\\s+Version)?\\s*=\\s*([0-9][0-9A-Za-z._-]*)",
            r"Image\\s+2\\s+Version\\s*=\\s*([0-9][0-9A-Za-z._-]*)",
        ):
            found = _find_first(text, pattern)
            if found:
                return found.strip()
        return None

    def preflight(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        \"\"\"阵列健康检查。\"\"\"
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(ErrorCode.DEVICE_NOT_FOUND, f"{{device.device_id}} 无法解析 cIndex")
        result = self._exec(self._CMD_SHOW_CTRL.format(c_index=index))
        if not result.is_success:
            return result
        health = self.map_health(result.stdout)
        if health is not HealthStatus.OPTIMAL:
            return AdapterResult.blocked(
                ErrorCode.ARRAY_DEGRADED,
                f"控制器 c{{index}} 状态 {{health.value}}：默认阻断，需 --force --reason 显式覆盖（§17.1）",
                raw=result.stdout[:2000],
            )
        return AdapterResult.ok(message=f"控制器 c{{index}} 状态 Optimal", raw=result.stdout[:2000])

    def backup(self, device: Device) -> AdapterResult:
        \"\"\"保存配置快照（``show all`` 为硬条件，``show`` 为拓扑摘要）。\"\"\"
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(ErrorCode.DEVICE_NOT_FOUND, f"{{device.device_id}} 无法解析 cIndex")
        target_dir = self._backup_dir(device)
        if target_dir is None:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED, "未配置备份目录，禁止在无现场快照的情况下刷写（§12）"
            )

        # 硬条件只挂一条"确定存在"的命令：拿它当门槛的命令必须先在本版工具上实测过。
        show_all = self._exec(self._CMD_SHOW_ALL.format(c_index=index))
        if not show_all.is_success:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                f"控制器状态快照失败（c{{index}}）：无现场快照即禁止刷写",
                raw=show_all.stdout or show_all.stderr,
            )
        # ``show`` 只算摘要：拿不到就用 ``show all`` 顶上，不为它多开一种阻断。
        summary = self._exec(self._CMD_SHOW_CTRL.format(c_index=index))
        config_text = (
            summary.stdout
            if summary.is_success and (summary.stdout or "").strip()
            else show_all.stdout
        )

        target_dir.mkdir(parents=True, exist_ok=True)
        artifacts: list[Path] = []
        artifacts.append(_write(target_dir / BACKUP_FILE_CONFIG, config_text))

        return AdapterResult.ok(
            message="配置快照完成",
            raw=config_text[:4000],
            artifacts=tuple(artifacts),
            payload={{"config_text": config_text}},
        )

    def upload(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        \"\"\"SFTP 上传固件。\"\"\"
        return self._upload_firmware(device, firmware)

    def upgrade(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        \"\"\"提交 - 轮询执行 flash 命令（模板可被产品配置表的 upgrade_command 覆盖）。\"\"\"
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(ErrorCode.DEVICE_NOT_FOUND, f"{{device.device_id}} 无法解析 cIndex")

        remote_fw = self._remote_firmware_path(firmware)
        if remote_fw is None:
            return AdapterResult.blocked(
                ErrorCode.FW_MISSING, "未登记本次任务的上传路径，禁止无目标地下发 flash"
            )
        
        verify = self._verify_remote_sha256(remote_fw, firmware.firmware.sha256)
        if verify is not None:
            return verify

        command = self.flash_command_template(self._CMD_FLASH).format(c_index=index, remote_fw=shlex.quote(str(remote_fw)))
        return self._submit_and_poll(command, device=device, what="flash")

    def verify(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        \"\"\"验证升级结果。\"\"\"
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(ErrorCode.DEVICE_NOT_FOUND, f"{{device.device_id}} 无法解析 cIndex")

        show_all = self._exec(self._CMD_SHOW_ALL.format(c_index=index))
        if not show_all.is_success:
            return show_all
        actual = self.extract_firmware_version(show_all.stdout)
        expected = firmware.verify.expected_version
        order = version_compare(actual, expected)
        if order.error_code is not None or not actual:
            return AdapterResult.failed(
                ErrorCode.VERSION_UNPARSABLE,
                f"升级后版本串无法解析：{{actual!r}}（fail-closed，不猜测）",
                raw=show_all.stdout[:2000],
            )
        if order.order != 0:
            return AdapterResult.failed(
                ErrorCode.VERIFY_VERSION_MISMATCH,
                f"升级后版本 {{actual}} 未达目标 {{expected}}",
                raw=show_all.stdout[:2000],
            )

        health = self.map_health(show_all.stdout)
        if health is not HealthStatus.OPTIMAL:
            return AdapterResult.failed(
                ErrorCode.ARRAY_DEGRADED,
                f"升级后控制器状态 {{health.value}}（未回到 Optimal）",
                raw=show_all.stdout[:2000],
            )

        return AdapterResult.ok(
            message=f"验证通过：版本 {{actual}}，状态 Optimal", raw=show_all.stdout[:2000]
        )

    def dump_firmware(self, device: Device) -> AdapterResult:
        \"\"\"转储运行固件（``_CMD_DUMP_FW`` 为空串 = 未实现，**一条命令都不下发**）。\"\"\"
        if not self._CMD_DUMP_FW:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT,
                "本 Adapter 未实现固件转储",
            )
        index = self._index_for(device)
        if index is None:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, f"{{device.device_id}} 无法解析 cIndex，无法转储"
            )
        target_dir = self._backup_dir(device)
        remote_dir = self._remote_task_dir()
        if target_dir is None or remote_dir is None:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, "缺少备份目录或远端工作目录，无法转储固件"
            )
        remote_dump = f"{{remote_dir}}/{{BACKUP_FILE_RUNNING_FW}}"
        result = self._exec(
            self._CMD_DUMP_FW.format(c_index=index, remote_fw=shlex.quote(remote_dump)),
            timeout=self._settings.timeout.command_timeout,
        )
        if not result.is_success:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, "固件转储命令失败", raw=result.stdout
            )
        downloaded = self._sftp.download(remote_dump, target_dir / BACKUP_FILE_RUNNING_FW)
        if not downloaded.is_success:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, f"转储镜像回收失败：{{downloaded.message}}"
            )
        local_path = target_dir / BACKUP_FILE_RUNNING_FW
        digest = sha256_file(local_path)
        _write(target_dir / "running_fw.sha256", f"{{digest}}  {{BACKUP_FILE_RUNNING_FW}}\\n")
        return AdapterResult.ok(
            message="运行固件已转储并回收至主控",
            artifacts=(local_path, target_dir / "running_fw.sha256"),
            payload={{"sha256": digest}},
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
        \"\"\"文本 → :class:`HealthStatus`（供解析复用）。\"\"\"
        # ⚠️ 拿到真机输出后，先剔「旋钮行」再判，否则会误报重建。
        # 真机实测（Broadcom 侧）：`/c0 show all` 的 Policies 段里有
        # `Rebuild Rate = 30` / `Auto Rebuild = Off` 这类**调速旋钮**，
        # 它们与「正在重建」毫无关系。裸搜 rebuild 会把一张健康的卡判成 REBUILDING，
        # 而 REBUILDING 是软阻断（ARRAY_DEGRADED）—— 症状是「设备页显示重建中、
        # 点升级直接被拦」，卡其实好好的。
        # 参考实现：firmware_manager/adapters/broadcom/raid.py 的 _health_haystack。
        text = (ps3cli_text or "").lower()
        if not text.strip():
            return HealthStatus.UNKNOWN
        if "rebuild" in text:
            return HealthStatus.REBUILDING
        if "degraded" in text or "failed" in text:
            return HealthStatus.DEGRADED if "degraded" in text else HealthStatus.FAILED
        if "optimal" in text or re.search(r"\\bstate\\s*=\\s*yes\\b", text) or "normal" in text:
            return HealthStatus.OPTIMAL
        return HealthStatus.UNKNOWN

    # ==================================================================
    # 内部：执行与路径
    # ==================================================================
    def _index_for(self, device: Device) -> int | None:
        \"\"\"取设备本次执行的 cIndex（优先用发现快照，缺失则反查）。\"\"\"
        raw = device.controller_index_raw
        if raw:
            match = re.match(r"^[cC](\\d+)$", raw)
            if match:
                return int(match.group(1))
        if device.pci_address:
            resolved = self.resolve_controller_index(device.pci_address)
            if resolved.is_success:
                return int(str(resolved.payload["controller_index"])[1:])
        return None

    def _backup_dir(self, device: Device) -> Path | None:
        \"\"\"主控侧备份目录。\"\"\"
        if self._context.backup_dir is not None:
            return self._context.backup_dir
        layout = self._context.layout
        job_id = self._context.job_id
        if layout is None or not job_id:
            return None
        return layout.device_backup_dir(str(job_id), device.host_id, str(device.device_id))


def _find_first(text: str, pattern: str) -> str | None:
    match = re.search(pattern, text or "", re.IGNORECASE | re.MULTILINE)
    return match.group(1) if match else None


def _first_version(text: str) -> str | None:
    for line in (text or "").splitlines():
        tokens = re.findall(r"\\d+[0-9A-Za-z._-]*", line)
        for token in tokens:
            if is_parsable_version(token):
                return token
    return None


def _health_detail(text: str) -> str | None:
    match = re.search(r"(?:Status|State)\\s*=\\s*(\\w+)", text or "", re.IGNORECASE)
    return match.group(1) if match else None


def _split_controller_blocks(text: str) -> list[str]:
    \"\"\"按 ``Controller = N`` 切分输出为逐控制器块。\"\"\"
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in (text or "").splitlines():
        if re.match(r"^\\s*Controller\\s*=\\s*\\d+\\s*$", line):
            if current is not None:
                blocks.append(current)
            current = [line]
        elif current is not None:
            current.append(line)
    if current is not None:
        blocks.append(current)
    return ["\\n".join(block) for block in blocks]


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    return path
'''

    file_path.write_text(content, encoding="utf-8", newline="")


def _generate_hba_adapter(
    file_path: Path, vendor: str, vendor_camel: str, tool: str, adapter_name: str
):
    """生成 HBA Adapter 模板。

    HBA 与 RAID 的差别只在**命令集与解析细节**（HBA 多为 IT/JBOD 模式、无阵列概念），
    而模板本身只提供"命令模板 + 解析骨架"这层壳，所以这里直接复用 RAID 模板，
    再由人工按目标机实际输出调整 —— 比先给一个空壳更接近可用状态。
    """
    _generate_raid_adapter(file_path, vendor, vendor_camel, tool, adapter_name)


def _generate_command_driven_adapter(
    file_path: Path,
    vendor: str,
    vendor_camel: str,
    tool: str,
    adapter_name: str,
    device_type: str,
) -> None:
    """生成 ``CommandDrivenAdapter`` 子类骨架（NIC / Switch / IB 等新厂商）。

    比 RAID/HBA 模板**小得多**，因为长任务流程（上传 / 校验 / 提交-轮询）
    已由 :class:`~firmware_manager.adapters.command_driven.CommandDrivenAdapter` 提供。
    人工只需要把下面 7 个 ``cmd_*`` 换成目标机工具的**实际命令**，
    并把两条正则改对 —— 这正是新厂商无法自动化的部分。
    """
    type_token = _TYPE_TOKEN.get(device_type, device_type.upper())
    file_path.write_text(
        f'''"""``{adapter_name}`` —— 接管 ``{tool}``（{vendor} {type_token}）。

⚠️ **本文件是骨架**：命令与正则都是占位，**必须**按目标机 ``{tool}`` 的实际输出改对。
改之前不要拿它刷真机。

用法：`{tool} --help` / `{tool} show --help` 拿到真实命令，
再跑一次把输出贴回来对着改下面两条正则。
"""

from __future__ import annotations

import re

from ...constants import DeviceType
from ..command_driven import CommandDrivenAdapter
from ..registry import register_adapter

__all__ = ["{adapter_name}"]

#: **复核点 1**：设备行与版本的解析正则（按真实输出改）。
_DEVICE_LINE_RE = re.compile(
    r"(?P<index>\\d+)\\s+(?P<bdf>[0-9a-fA-F]{{2,4}}:[0-9a-fA-F]{{2}}:[0-9a-fA-F]{{2}}\\.[0-9a-fA-F])"
    r".*?(?P<version>\\d[0-9A-Za-z._-]+)?\\s*$",
    re.MULTILINE,
)
_VERSION_RE = re.compile(r"(?:Firmware|FW|Version)\\s*[:=]\\s*(\\d[0-9A-Za-z._-]*)", re.IGNORECASE)


@register_adapter
class {adapter_name}(CommandDrivenAdapter):
    """{vendor} {type_token}（``{tool}``）。"""

    name = "{adapter_name}"
    supported_device_types = (DeviceType.{type_token}.value,)
    tool_binary = "{tool}"
    #: 体检的"已实测 / 未验证"按具体型号从执行历史自动判定：真机跑通一次（dry_run=0 且 SUCCESS）
    #: 即自动升为已实测，无需手工登记。
    index_prefix = ""

    # ---- **复核点 2**：下面 7 条命令全部换成目标机的真实语法 ----
    def cmd_tool_version(self) -> str:
        return "{tool} -v"

    @classmethod
    def cmd_list(cls) -> str:
        return "{tool} show all"

    def cmd_show(self, index: int) -> str:
        return f"{tool} /c{{index}} show all"

    def cmd_backup(self, index: int, device: object) -> str:
        return self.cmd_show(index)

    def cmd_flash(self, index: int, remote_fw: str) -> str:
        return f"{tool} /c{{index}} download file={{remote_fw}}"

    def cmd_dump(self, index: int, remote_path: str) -> str | None:
        return None  # 不确定支持转储就别猜一条命令

    def parse_index(self, pci_address: str, text: str) -> int | None:
        target = (pci_address or "").strip().lower()
        for match in _DEVICE_LINE_RE.finditer(text or ""):
            if match.group("bdf").lower() == target:
                return int(match.group("index"))
        return None

    def parse_devices(self, text: str) -> list[dict[str, object]]:
        devices: list[dict[str, object]] = []
        for match in _DEVICE_LINE_RE.finditer(text or ""):
            entry: dict[str, object] = {{
                "device_type": DeviceType.{type_token}.value,
                "pci_address": match.group("bdf"),
                "controller_index_raw": f"c{{match.group('index')}}",
                "adapter": self.name,
                "metadata": {{"controller_index_raw": f"c{{match.group('index')}}", "source": "{tool}"}},
            }}
            if match.group("version"):
                entry["firmware_version"] = match.group("version")
            devices.append(entry)
        return devices

    def version_regex(self) -> re.Pattern[str]:
        return _VERSION_RE
''',
        encoding="utf-8",
        newline="",
    )


def _update_registry(registry_file: Path, adapter_name: str, vendor_module: str):
    """让 ``ensure_adapters_loaded`` 导入新厂商包（``@register_adapter`` 才会执行）。

    **不再往一份"交付清单"里登记类名**：支持哪些型号由 ``config/products.yaml``
    决定，名字清单只会与它漂移。这里只负责"加载"，映射由 :func:`_update_families` 负责。

    ``vendor_module`` 必须显式传入：早期版本在这里直接用未定义的 ``vendor_camel``，
    一跑到这行就 NameError —— 表现为"文件生成了、注册表没改"，而命令还报成功。
    """
    # newline=""：保留原文件的换行符。默认的通用换行会把 CRLF 读成 LF，
    # 写回时整份文件换行风格变化 —— Git 上表现为"整个文件被改了一遍"，
    # 真正那两行改动反而被淹没在噪音里。
    with open(registry_file, encoding="utf-8", newline="") as handle:
        content = handle.read()

    # 让 ensure_adapters_loaded 导入这个包。
    #
    # 锚点取**行首缩进 + ``mock,``**，不咬注释尾巴：那一行后面可能带
    # `noqa: F401` 也可能不带（历史上改过两次）。咬死注释就会出现
    # "锚点找不到、命令却报成功"—— 正是这个函数以前栽过的坑。
    if not re.search(rf"^\s+{re.escape(vendor_module)},\s*(?:#|$)", content, re.MULTILINE):
        lines = content.split("\n")
        anchor_index = next(
            (i for i, line in enumerate(lines) if re.match(r"^\s+mock,\s*(?:#|$)", line)),
            None,
        )
        if anchor_index is None:
            click.echo(
                f"[!] 没找到 ensure_adapters_loaded 的导入锚点，"
                f"请手工把 {vendor_module} 加进 registry.py 的 `from . import (...)`"
            )
        else:
            indent = lines[anchor_index][
                : len(lines[anchor_index]) - len(lines[anchor_index].lstrip())
            ]
            lines.insert(
                anchor_index + 1,
                f"{indent}{vendor_module},  # noqa: F401",
            )
            content = "\n".join(lines)

    with open(registry_file, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)


def _update_families(families_file: Path, adapter_name: str, tool: str, device_type: str) -> None:
    """在 ``adapters/families.py`` 的 ``FAMILIES`` 里登记 ``(tool, device_type) → 类名``。

    这一步**是"新厂商要改的代码"的准确边界**：加一个新型号到已有工具家族不需要它，
    加一个**新工具**才需要 —— 因为"怎么解析一个新 CLI 的输出"不是 YAML 能表达的。
    幂等：重复执行不会写两遍。
    """
    with open(families_file, encoding="utf-8", newline="") as handle:
        content = handle.read()

    key = f'("{tool}", "{device_type}"):'
    if key in content:
        return  # 已有该家族的注册，不重复写

    anchor = "    # ── 其余厂商 ──"
    entry = f'    ("{tool}", "{device_type}"): "{adapter_name}",\n'
    if anchor in content:
        content = content.replace(anchor, entry + anchor)
    else:
        click.echo(
            f"⚠️  没找到 FAMILIES 的登记锚点，请手工把 {key} {adapter_name} 加进 adapters/families.py"
        )
        return

    with open(families_file, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)


@cli.command("new-firmware")
@click.option("--vendor", required=True, help="厂商名称，如 Linkdata")
@click.option("--product", required=True, help="产品型号，如 3260-10i")
@click.option("--version", required=True, help="固件版本，如 2.10.0.6")
@click.option(
    "--firmware", "firmware_file", required=True, type=click.Path(exists=True), help="固件文件路径"
)
@click.option(
    "--type",
    "device_type",
    default="raid",
    type=click.Choice(["raid", "hba", "nic", "switch", "ib"]),
    help="设备类型",
)
@click.option("--adapter", default=None, help="Adapter 类名（留空按厂商+类型猜）")
@click.option("--pci", default="", help='PCI ID，形如 "1ff2:30a2"')
# 回滚功能已停用（2026-09-29）：不再提供 --rollback-firmware / --rollback-version。
def new_firmware(
    vendor: str,
    product: str,
    version: str,
    firmware_file: str,
    device_type: str,
    adapter: str | None,
    pci: str,
):
    """固件入库（委托给 publisher.publish —— **唯一实现**，不要另写一份）。

    早期版本在这里手写 manifest 模板，有两个致命问题，已不再重演：

    1. **不刷新 ``MANIFESTS.sha256``** —— 未登记的 Manifest 会被仓库整仓拒绝加载，
       症状是"固件放进去了却扫不到"，而根因在一个索引文件上，现场极难想到；
    2. 模板里的 ``pci.vendor: ""`` 这类空值过不了 Schema，
       等于写进去就毁掉整仓。

    现在统一走 :func:`firmware_manager.firmware_repo.publish`，
    它还会顺带跑一次完整性校验。
    """
    from firmware_manager.firmware_repo import FirmwareDraft, publish

    root = Path(__file__).parent.parent / "firmware"
    pci_vendor, pci_device = "", ""
    if pci:
        parts = pci.replace("：", ":").split(":")
        if len(parts) == 2 and all(len(p.strip()) == 4 for p in parts):
            pci_vendor, pci_device = parts[0].strip(), parts[1].strip()
        else:
            click.echo(f"❌ PCI ID 应为 4位:4位 十六进制（如 1ff2:30a2），当前：{pci}")
            sys.exit(2)

    draft = FirmwareDraft(
        vendor=vendor,
        device_type=device_type,
        model=product,
        version=version,
        bin_path=Path(firmware_file),
        adapter=adapter or "",
        pci_vendor=pci_vendor,
        pci_device=pci_device,
    )
    try:
        result = publish(root, draft)
    except Exception as exc:
        click.echo(f"❌ 入库失败（仓库未被改动）：{exc}")
        sys.exit(1)

    click.echo(f"✅ Manifest：{result.manifest_path}")
    click.echo(f"✅ 镜像文件：{result.firmware_path}")
    click.echo(f"✅ 仓库索引：{result.index_path}（已自动刷新）")
    click.echo(f"✅ 固件 ID ：{result.manifest_id}")
    click.echo(f"{'✅' if result.integrity_ok else '❌'} 完整性：{result.integrity_message}")
    for warning in result.warnings:
        click.echo(f"   ⚠ {warning}")
    sys.exit(0 if result.integrity_ok else 3)


if __name__ == "__main__":
    cli()
