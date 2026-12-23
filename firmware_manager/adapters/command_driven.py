"""命令驱动的厂商 Adapter 骨架 —— 只描述"命令长什么样"，不重复 18 个接口。

面向的是**工具族单一、命令语法固定**的厂商（``sxecli`` / ``shcacli``）：
它们的差异集中在"用哪条命令、输出里哪个字段是版本、设备怎么编址"，
而 `upload / 校验 / 提交-轮询 / 产物回收 / 回滚退化` 这些流程与厂商无关。

**为什么不直接复制 ``linkdata/raid.py``**：那份 900 行的实现有一半是 ps3cli 特有的
分块解析与双镜像处理。协议不同的厂商各抄一份，只会让"提交-轮询"这类
**与厂商无关**的公共流程在几处各自漂移 —— 而它恰恰是 §15.3 的安全边界。

⚠️ **未在真机验证的厂商必须心里有数**：体检把"可刷写"分成**已实测 / 未验证**两档，
不靠类上手工标记，而是**从执行历史按具体型号自动派生**：某型号只要在库里有一条真实执行
（``dry_run=0``）且 SUCCESS 的记录，即自动算已实测（见 ``Repository.verified_models``）。
"""

from __future__ import annotations

import re
import shlex
from abc import abstractmethod
from pathlib import Path
from typing import Final

from ..catalog import command_placeholders
from ..constants import ErrorCode
from ..core.models.adapter_result import AdapterResult
from ..core.models.device import Device
from ..core.models.manifest import FirmwareManifest
from ..identity import controller_index_number
from ..versioning import version_compare
from .base import AdapterCapabilities, DeviceAdapter
from .parsing import lspci_presence_command, normalize_or_none

__all__ = ["CommandDrivenAdapter", "write_artifact"]

#: 备份产物文件名（与其它厂商保持一致，下游按名字认）。
BACKUP_FILE_CONFIG: Final[str] = "config.txt"
BACKUP_FILE_CONTROLLER: Final[str] = "controller.txt"
BACKUP_FILE_FIRMWARE_INFO: Final[str] = "firmware-info.txt"


def write_artifact(path: Path, data: str | bytes) -> Path:
    """写一个备份产物（``newline=""``：Windows 上默认文本模式会把 ``\\n`` 翻成 ``\\r\\n``）。"""
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8", newline="")
    return path


class CommandDrivenAdapter(DeviceAdapter):
    """把"厂商命令 + 输出正则"与"§15.3 提交-轮询流程"拆开的基类。

    子类只需给出**命令模板**与**解析正则**；:meth:`upgrade` 等长任务走继承来的
    :meth:`DeviceAdapter._submit_and_poll`（含工具路径改写、超时真相确认、禁重试）。
    """

    #: 该厂商是否支持"转储当前运行固件"作为回滚兜底（决定回滚路径退化到哪一档）。
    supports_dump: bool = False
    #: 是否存在双镜像（A/B bank）—— 未实测的厂商一律 ``False``，
    #: 宁可退到"仓库镜像重刷"，也不做**虚假回滚**（§10.3）。
    supports_dual_image: bool = False

    #: 设备在命令里的编号前缀（``/c`` / ``/p`` …），由厂商语法决定。
    index_prefix: str = ""

    #: 刷写命令在**非交互 SSH 通道**里会卡在交互确认的厂商（如 shcacli 的
    #: ``Burn firmware? (y/n):``），在此给出喂给命令 stdin 的应答串（含结尾换行）。
    #: ``None`` = 命令不需要确认、原样下发。只能在代码层按厂商 opt-in —— 配置表的
    #: ``upgrade_command`` 禁 shell 元字符（``|``/``<``/``>``），管道/重定向塞不进去。
    #: 详见 :meth:`DeviceAdapter._submit_and_poll`：命令以 nohup 后台起，SSH 通道一回收，
    #: 其 stdin 立即 EOF，工具读不到输入便以 "Aborted by user" 退出（现场码 -221825）。
    flash_confirm_input: str | None = None

    # ==================================================================
    # 子类必须给出的东西
    # ==================================================================
    @abstractmethod
    def cmd_tool_version(self) -> str:
        """打印工具版本的命令（``detect`` 用）。"""

    @classmethod
    @abstractmethod
    def cmd_list(cls) -> str:
        """列出全部设备的命令（发现用）。

        **是 classmethod 而非实例方法**：展示层（GUI 的「下一步」提示）要在**不建 SSH
        连接、不实例化 Adapter** 的情况下取到这条命令原样报给运维，让它和发现期实际下发
        的那条一字不差（见 :func:`adapters.registry.suggested_discovery_command`）。
        子类给的列表命令是纯常量，不依赖实例状态，用 ``cls`` 足够。
        """

    @abstractmethod
    def cmd_show(self, index: int) -> str:
        """单个设备的详情命令（读版本 / 型号 / 状态）。"""

    @abstractmethod
    def cmd_backup(self, index: int, device: Device) -> str:
        """备份命令（配置/状态快照）。"""

    @abstractmethod
    def cmd_flash(self, index: int, remote_fw: str) -> str:
        """刷写命令模板（``{remote_fw}`` 已在此替换好）。"""

    @abstractmethod
    def cmd_dump(self, index: int, remote_path: str) -> str | None:
        """转储当前固件的命令；不支持返回 ``None``。"""

    @abstractmethod
    def parse_index(self, pci_address: str, text: str) -> int | None:
        """从详情输出里反查该 BDF 的设备编号。"""

    @abstractmethod
    def parse_devices(self, text: str) -> list[dict[str, object]]:
        """从列表输出里抽出设备字典（键名见 ``DiscoveryEngine._DEVICE_FIELDS``）。"""

    @abstractmethod
    def version_regex(self) -> re.Pattern[str]:
        """从详情输出里提取当前固件版本的正则（``group(1)`` 为版本串）。"""

    # ==================================================================
    # 公共流程（子类不需要覆写）
    # ==================================================================
    def resolve_controller_index(self, pci_address: str) -> AdapterResult:
        """BDF → 设备编号：**两次解析须一致**，禁止用 0 兜底（§8 R24）。"""
        result = self._exec(self._index_probe())
        if not result.is_success:
            return AdapterResult.failed(
                ErrorCode.DEVICE_NOT_FOUND,
                f"读取设备明细失败，无法反查 {pci_address} 的编号",
                raw=result.stdout or result.stderr,
            )
        first = self.parse_index(pci_address, result.stdout)
        second = self.parse_index(pci_address, result.stdout)
        if first is None or second is None or first != second:
            return AdapterResult.blocked(
                ErrorCode.CONTROLLER_INDEX_DRIFT,
                f"{self.tool_binary} 输出中未稳定定位 {pci_address} 对应的设备编号（禁止用 0 兜底）",
                raw=result.stdout[:2000],
            )
        return AdapterResult.ok(
            message=f"设备编号反查成功：{pci_address} → {self.index_prefix}{first}",
            payload={"controller_index": f"{self.index_prefix}{first}", "pci_address": pci_address},
        )

    def extract_firmware_version(self, raw_output: str) -> str:
        match = self.version_regex().search(raw_output or "")
        return (match.group(1).strip() if match else "") or ""

    def probe_pci_presence(self, device: Device) -> bool:
        """BDF 是否仍在总线上（不可见时由 Core 走 rescan 恢复窗口，§14 约束 7）。"""
        if not device.pci_address:
            return True
        result = self._exec(lspci_presence_command(device.pci_address))
        # 探测命令本身失败不得当作"设备丢失"（避免把通道故障误判为砖卡）
        if not result.is_success:
            return True
        target = device.pci_address.lower()
        for line in result.stdout.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith(target):
                return True
        return False

    def detect(self) -> AdapterResult:
        """工具可用性 + 版本 + 权限。"""
        result = self._tool_version_result(self.cmd_tool_version())
        if not result.is_success:
            if result.error_code is ErrorCode.PERM_DENIED:
                return result
            return AdapterResult.blocked(
                ErrorCode.TOOL_MISSING,
                f"厂商工具 {self.tool_binary} 不可用（未安装、不在 PATH，且分发目录里也没有）",
                raw=result.stdout or result.stderr,
            )
        version = _first_version(result.stdout)
        if version is None:
            return AdapterResult.blocked(
                ErrorCode.TOOL_MISSING,
                f"{self.tool_binary} 版本输出无法解析（命令与工具版本可能不匹配）",
                raw=result.stdout[:1000],
            )
        return AdapterResult.ok(
            message=f"{self.tool_binary} 可用，版本 {version}",
            payload={"tool_version": version, "tool_binary": self.tool_binary},
        )

    def discover(self) -> AdapterResult:
        """列出设备 → 逐台取详情 → 产出字段字典。"""
        listing = self._exec(self.cmd_list())
        if not listing.is_success:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                f"{self.tool_binary} 无法列出设备（工具不可用、权限不足或驱动未加载）",
                raw=listing.stdout[:2000] or listing.stderr[:2000],
            )
        devices = self.parse_devices(listing.stdout or "")
        if not devices:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                f"{self.tool_binary} 未发现任何设备",
                raw=(listing.stdout or "")[:2000],
            )
        return AdapterResult.ok(
            message=f"发现 {len(devices)} 个设备",
            raw=(listing.stdout or "")[:8000],
            payload={"devices": devices},
        )

    def preflight(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """刷写前置：设备在总线上 + 工具可用 + 设备编号可解析。

        **工具版本不参与判定**（用户口径，2026-09-30）：只要工具存在且可用即放行，
        不拿 ``manifest.upgrade.min_tool_version`` 做高低比较。工具可用性由
        :meth:`detect` 在发现期与预检的 ``tool_exists`` 项上各判一次。

        原版本下限比对整段注释保留（"停用不删"），不要重新接线；详见
        ``core/preflight/checks.py`` 与 ``core/models/manifest.py``。
        """
        if not self.probe_pci_presence(device):
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 不在 PCI 总线上，禁止下发刷写"
            )
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 无法解析设备编号"
            )
        #     minimum = firmware.upgrade.min_tool_version
        #     if minimum:
        #         detected = self.detect()
        #         if not detected.is_success:
        #             return detected
        #         order = version_compare(str(detected.payload.get("tool_version", "")), minimum)
        #         if order.error_code is not None:
        #             return AdapterResult.blocked(
        #                 ErrorCode.VERSION_UNPARSABLE,
        #                 f"工具版本比对失败（fail-closed）：实测 "
        #                 f"{detected.payload.get('tool_version')!r} / 下限 {minimum!r}",
        #             )
        #         if order.order is not None and order.order < 0:
        #             return AdapterResult.blocked(
        #                 ErrorCode.TOOL_VERSION_TOO_LOW,
        #                 f"{self.tool_binary} 版本 {detected.payload.get('tool_version')} "
        #                 f"低于 Manifest 下限 {minimum}",
        #             )
        return AdapterResult.ok(message="预检通过")

    def backup(self, device: Device) -> AdapterResult:
        """状态/配置快照。**拿不到快照即禁止刷写**（§12）。"""
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 无法解析编号"
            )
        target_dir = self._backup_dir(device)
        if target_dir is None:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED, "未配置备份目录，禁止在无现场快照的情况下刷写（§12）"
            )
        snapshot = self._exec(self.cmd_backup(index, device))
        if not snapshot.is_success:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                f"设备快照失败（{self.index_prefix}{index}）：无现场快照即禁止刷写",
                raw=snapshot.stdout or snapshot.stderr,
            )
        target_dir.mkdir(parents=True, exist_ok=True)
        artifacts = [
            write_artifact(target_dir / BACKUP_FILE_CONFIG, snapshot.stdout or ""),
            write_artifact(
                target_dir / BACKUP_FILE_FIRMWARE_INFO,
                "\n".join(
                    [
                        f"device_id={device.device_id}",
                        f"pci_address={device.pci_address or ''}",
                        f"serial={device.serial or ''}",
                        f"controller_index={self.index_prefix}{index}",
                        f"firmware_version={device.firmware_version or ''}",
                    ]
                )
                + "\n",
            ),
        ]
        return AdapterResult.ok(
            message="设备快照完成",
            raw=(snapshot.stdout or "")[:4000],
            artifacts=tuple(artifacts),
        )

    def upload(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """把固件（+ 工具副本）送到本任务的远端工作目录。"""
        return self._upload_firmware(device, firmware)

    def upgrade(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """下发刷写命令 —— **调用即越过 FLASH_BOUNDARY**（§14 约束 5）。"""
        index = self._index_for(device)
        if index is None:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 无法解析编号"
            )
        remote_fw = self._remote_firmware_path(firmware)
        if remote_fw is None:
            return AdapterResult.blocked(
                ErrorCode.FW_MISSING, "未登记本次任务的上传路径，禁止无目标地下发 flash"
            )
        # 产品表给了 upgrade_command 就用它；没给用本类的内置模板。
        template = self.flash_command_template(self.cmd_flash(index, "{remote_fw}"))
        fields: dict[str, object] = {"c_index": index, "remote_fw": shlex.quote(str(remote_fw))}
        # ``-d {device_bdf}`` 形态（如 sxe2cli 的 NIC）按**设备 BDF** 寻址，不用端口序号：
        # 代入归一后的完整 ``dddd:bb:dd.f``（与 lspci / 发现快照同一口径）。拿不到合法
        # BDF 一律阻断 —— 宁可少刷一台，也不能猜一个地址把命令打到别的设备上。
        if "device_bdf" in command_placeholders(template):
            device_bdf = normalize_or_none(device.pci_address or "")
            if device_bdf is None:
                return AdapterResult.blocked(
                    ErrorCode.DEVICE_NOT_FOUND,
                    f"{device.device_id} 无可用 PCI 地址，无法按设备地址下发 flash",
                )
            fields["device_bdf"] = shlex.quote(device_bdf)
        command = template.format(**fields)
        return self._submit_and_poll(
            command, device=device, what="flash", stdin=self.flash_confirm_input
        )

    def verify(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """升级后版本验证：实测须达到 Manifest 的 ``verify.expected_version``。"""
        return self._verify_version(device, firmware, expected=firmware.verify.expected_version)

    def dump_firmware(self, device: Device) -> AdapterResult:
        index = self._index_for(device)
        if index is None or not self.supports_dump:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, "本厂商未实现固件转储"
            )
        target_dir = self._backup_dir(device)
        if target_dir is None:
            return AdapterResult.failed(ErrorCode.BACKUP_FAILED, "未配置备份目录，无法回收转储镜像")
        target_dir.mkdir(parents=True, exist_ok=True)
        remote_dir = self._remote_task_dir()
        if remote_dir is not None:
            # 转储在 BACKUP 阶段下发，而远端任务目录要到 UPLOAD 阶段才创建 —— 先建出来，
            # 否则厂商工具报 ``Directory does not exist``（V1.23 现场：JOB-20260930T031548）。
            prepared = self._ensure_remote_task_dir()
            if not prepared.is_success:
                return AdapterResult.not_supported(
                    ErrorCode.ROLLBACK_NO_ARTIFACT,
                    f"远端工作目录不可用，无法转储固件：{prepared.message}",
                )
        remote_dump = f"{remote_dir or '/tmp'}/running_fw.bin"
        command = self.cmd_dump(index, remote_dump)
        if command is None:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, "本厂商未实现固件转储"
            )
        result = self._exec(command)
        if not result.is_success:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                "转储运行固件失败",
                raw=result.stdout or result.stderr,
            )
        return self._reclaim_dump(device, remote_dump, target_dir)

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            supports_dump_firmware=bool(self.supports_dump),
            supports_dual_image=bool(self.supports_dual_image),
            supports_backup_bank_rollback=False,
            requires_reboot_for_activation=False,
        )

    # ==================================================================
    # 内部
    # ==================================================================
    def _index_probe(self) -> str:
        """反查编号时用的"拿全量明细"命令 —— 默认就是列表命令。"""
        return self.cmd_list()

    def _index_for(self, device: Device) -> int | None:
        """取本次执行的设备编号（优先用发现快照，缺失则反查）。

        ⚠️ **编号形态由厂商前缀决定**（``c0`` / ``p0`` / ``psw0`` / ``shca0``），
        取数字只许走共享的 :func:`~firmware_manager.identity.controller_index_number`
        —— 旧实现写 ``^[cCpP]*(\\d+)$`` 再配 ``str(payload)[1:]`` 硬切首字符，
        于是 ``shca0`` 会被切出 ``hca0``、``psw0`` 会被切出 ``sw0``，
        ``int()`` 抛 ``ValueError`` 或静默解析成别的编号。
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
        """主控侧备份目录：优先用 Core 绑定的显式目录，否则由布局推导（§12）。

        与 ``linkdata/raid.py`` 同一口径 —— 两处各自推导会让备份落到不同地方，
        而"需要现场备份时找不到"要到刷写现场才暴露。
        """
        if self._context.backup_dir is not None:
            return self._context.backup_dir
        layout = self._context.layout
        job_id = self._context.job_id
        if layout is None or not job_id:
            return None
        return layout.device_backup_dir(str(job_id), device.host_id, str(device.device_id))

    def _verify_version(
        self, device: Device, firmware: FirmwareManifest, *, expected: str | None
    ) -> AdapterResult:
        index = self._index_for(device)
        if index is None:
            return AdapterResult.failed(
                ErrorCode.DEVICE_NOT_FOUND, f"{device.device_id} 无法解析编号，无法验证版本"
            )
        result = self._exec(self.cmd_show(index))
        if not result.is_success:
            return AdapterResult.failed(
                ErrorCode.VERIFY_VERSION_MISMATCH,
                "升级后无法读取设备状态，版本未达目标",
                raw=result.stdout or result.stderr,
            )
        actual = self.extract_firmware_version(result.stdout or "")
        if not actual:
            return AdapterResult.failed(
                ErrorCode.VERSION_UNPARSABLE,
                "升级后读不到版本号（fail-closed）",
                raw=(result.stdout or "")[:2000],
            )
        if expected:
            order = version_compare(actual, expected)
            if order.error_code is not None or order.order != 0:
                return AdapterResult.failed(
                    ErrorCode.VERIFY_VERSION_MISMATCH,
                    f"升级后版本 {actual} 未达目标 {expected}",
                    raw=(result.stdout or "")[:2000],
                )
        return AdapterResult.ok(message=f"版本验证通过：{actual}", raw=(result.stdout or "")[:2000])

    #: 子类可覆写以实现转储镜像回收；默认不回收。
    def _reclaim_dump(self, device: Device, remote_path: str, target_dir: Path) -> AdapterResult:
        return AdapterResult.not_supported(ErrorCode.ROLLBACK_NO_ARTIFACT, "未实现转储镜像回收")


def _first_version(text: str | None) -> str | None:
    """从版本输出里取第一个版本串。"""
    for token in re.findall(r"\d+[0-9A-Za-z._-]*", text or ""):
        if re.search(r"\d\.\d", token):
            return token
    return None


def _norm(value: str | None) -> str:
    return (value or "").strip().lower()
