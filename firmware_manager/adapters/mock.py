"""``MockAdapter`` —— 仿真适配器（PRD §28 仿真/单元可测性）。

Core 的故障注入测试全部通过覆写本类方法的**返回值**实现，无需真实硬件即可在 CI 常态化覆盖：
状态机全转移、版本比较边界、回滚决策、崩溃断点恢复、并发写库、设备锁竞争。

必须可注入的故障（§28，缺一项即等于回滚链路没测）：

``flash 非零退出`` / ``命令超时且版本未变`` / ``命令超时且版本已变`` / ``设备掉总线``
/ ``重启后失联`` / ``配置拓扑漂移`` / ``远端哈希被改写`` / ``锁被他人持有``
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from ..constants import (
    BACKUP_FILE_CONFIG,
    BACKUP_FILE_CONTROLLER,
    BACKUP_FILE_FIRMWARE_INFO,
    BACKUP_FILE_RUNNING_FW,
    BACKUP_FILE_RUNNING_FW_SHA256,
    ControllerMode,
    DeviceType,
    ErrorCode,
    HealthStatus,
)
from ..core.models.adapter_result import AdapterResult
from ..core.models.device import Device
from ..core.models.manifest import FirmwareManifest
from .base import AdapterCapabilities, AdapterContext, DeviceAdapter
from .registry import register_adapter

if TYPE_CHECKING:  # 仅类型引用，避免 config <-> adapters 循环导入
    from ..config import Settings
    from ..transport.executor import RemoteExecutor
    from ..transport.sftp import SFTPManager
    from ..transport.ssh import SSHManager

__all__ = ["FaultPlan", "MockAdapter"]


@dataclass(frozen=True, slots=True)
class FaultPlan:
    """故障注入开关（不可变；换场景请新建实例，勿原地改）。"""

    devices: tuple[Mapping[str, Any], ...] = ()
    #: 目标机上的厂商工具版本（供 ``TOOL_VERSION_TOO_LOW`` 用例）。
    tool_version: str = "9.9"
    #: ``None`` = flash 成功；非 0 = 刷写命令返回失败（``UPGRADE_COMMAND_FAILED``）。
    flash_exit_code: int | None = 0
    #: 提交-轮询超时（结果未知，§15.3 第 4 条：先做真相确认，禁止仅凭超时判失败）。
    command_timeout: bool = False
    #: 超时/崩溃后重发现时版本是否已变更至目标值（"命令已发未回"两种结局，§15.2 第 4 条）。
    version_changed_by_crash: bool = False
    #: flash 后设备从 PCI 总线消失（配合 ``rescan_recovers`` 区分暂态与确认丢失）。
    device_disappears: bool = False
    rescan_recovers: bool = False
    #: 重启后主机失联（``HOST_UNREACHABLE``，不得误判为回滚失败，§14 关键约束 6）。
    host_unreachable_after_reboot: bool = False
    #: 配置拓扑与 ``config.txt`` 不一致（``CONFIG_DRIFT``，§12 闭环要求）。
    config_drift: bool = False
    #: 远端文件被改写（``FW_SHA256_MISMATCH`` / ``UPLOAD_VERIFY_FAILED``，§18 防 TOCTOU）。
    remote_hash_mismatch: bool = False
    #: 他人持有设备锁（后到者 ``BLOCKED(LOCK_HELD)``，§16.1）。
    lock_held_by_other: bool = False
    #: 设备健康（``ARRAY_DEGRADED`` 软阻断用例）。
    health: HealthStatus = HealthStatus.OPTIMAL
    #: 双镜像场景：backup bank 版本是否**实测等于** original_version（虚假回滚用例，§10.3）。
    backup_bank_equals_original: bool = True
    #: 是否支持固件转储（决定回滚固件退化路径）。
    support_dump_firmware: bool = True
    #: cIndex 两次解析是否一致（``CONTROLLER_INDEX_DRIFT`` 用例）。
    index_drift: bool = False
    #: 额外产物目录（供断言备份/日志键为 device_id 而非 c0）。
    artifact_dir: Path | None = None


@register_adapter
class MockAdapter(DeviceAdapter):
    """行为完全由 :class:`FaultPlan` 驱动的仿真适配器（无任何真实命令）。"""

    name = "MockAdapter"
    supported_device_types = (
        DeviceType.RAID.value,
        DeviceType.HBA.value,
        DeviceType.NIC.value,
        DeviceType.IB.value,
    )
    tool_binary = "mock_tool"

    def __init__(
        self,
        *,
        ssh: object | None = None,
        sftp: object | None = None,
        executor: object | None = None,
        settings: Settings | None = None,
        context: AdapterContext | None = None,
        fault_plan: FaultPlan | None = None,
    ) -> None:
        # 构造 kwargs 必须与 DeviceAdapter 逐字对齐：执行期 runner 的工厂用
        # ``ssh/sftp/executor/settings`` 关键字构造**所有** Adapter（见
        # ``core/executor/runner.py::_build_adapter``）。曾经这里漏了 ``settings``，
        # TypeError 被工厂的 ``except Exception`` 吞成 ``None`` → ``_ensure_ssh``
        # 报 ``BLOCKED(TOOL_MISSING)``，§28 仿真 Job 永远停在第一步。
        # ``None`` / 测试替身是仿真适配器的合法形态（无真实传输对象），
        # 与基类的非空注解不一致，故显式 cast 收窄；不再需要 ``type: ignore``。
        super().__init__(
            ssh=cast("SSHManager", ssh),
            sftp=cast("SFTPManager", sftp),
            executor=cast("RemoteExecutor", executor),
            settings=settings,
            context=context,
        )
        self.plan: FaultPlan = fault_plan or FaultPlan()
        self._index_resolutions = 0

    # ---- 定位与解析 ----
    def resolve_controller_index(self, pci_address: str) -> AdapterResult:
        self._index_resolutions += 1
        if self.plan.index_drift and self._index_resolutions % 2 == 0:
            return AdapterResult.failed(
                ErrorCode.CONTROLLER_INDEX_DRIFT, "两次解析结果不一致（注入）"
            )
        return AdapterResult.ok(payload={"controller_index": "c0", "pci_address": pci_address})

    def extract_firmware_version(self, raw_output: str) -> str:
        lines = [line.strip() for line in (raw_output or "").splitlines() if line.strip()]
        return lines[0] if lines else ""

    def probe_pci_presence(self, device: Device) -> bool:
        if not self.plan.device_disappears:
            return True
        return self.plan.rescan_recovers

    # ---- 主链路 ----
    def detect(self) -> AdapterResult:
        return AdapterResult.ok(payload={"tool_version": self.plan.tool_version})

    def discover(self) -> AdapterResult:
        devices: list[dict[str, Any]] = [dict(item) for item in self.plan.devices]
        for item in devices:
            item.setdefault("controller_mode", ControllerMode.RAID.value)
            item.setdefault("health", self.plan.health.value)
            if self.plan.version_changed_by_crash and "firmware_version" in item:
                item["firmware_version"] = item.get(
                    "simulated_target_version", item["firmware_version"]
                )
        return AdapterResult.ok(payload={"devices": devices})

    def preflight(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        if self.plan.health is not HealthStatus.OPTIMAL:
            return AdapterResult.blocked(
                ErrorCode.ARRAY_DEGRADED, f"阵列状态 {self.plan.health.value}（注入）"
            )
        return AdapterResult.ok()

    def backup(self, device: Device) -> AdapterResult:
        """写出**真实落盘**的快照产物 —— 仿真必须覆盖"产物真的被写出来"。

        早期版本只返回 ``AdapterResult.ok()``：核心编排里"Adapter 到底有没有落盘"
        这条链因此从未被任何用例压过，真机上 ``BackupManager`` 一直在校验一个
        没人创建的目录（症状：刚过设备锁就 ``BLOCKED(BACKUP_FAILED)``）。

        目录优先取 Core 绑定的 ``AdapterContext.backup_dir``（真机与 Core 单测走这条）；
        未绑定时退到 ``FaultPlan.artifact_dir``（只直接调 Adapter 的纯用例）。
        ``support_dump_firmware=False`` 时仍落 ``config.txt``，只跳过运行固件转储。
        """
        target = self._context.backup_dir or self.plan.artifact_dir
        if target is None:
            # 两种目录都没给：保持"无产物"的旧语义，但**不伪装成已落盘**。
            return AdapterResult.ok(message="未绑定备份目录（仿真：不落产物）")

        # ``backup_dir`` 已由 Core 精确定位到 ``<...>/<host_id>/<device_id>``；
        # ``artifact_dir`` 是"仓库根"，两种口径必须区分，否则产物会多套一层 device_id。
        if self._context.backup_dir is None:
            target = target / device.device_id
        target.mkdir(parents=True, exist_ok=True)
        written = [
            _write(target / BACKUP_FILE_CONFIG, f"# mock config for {device.device_id}\n"),
            _write(target / BACKUP_FILE_CONTROLLER, f"# mock controller {device.device_id}\n"),
            _write(target / BACKUP_FILE_FIRMWARE_INFO, f"device_id={device.device_id}\n"),
        ]
        message = "快照 + 配置已落盘"
        if self.plan.support_dump_firmware:
            written.append(_write(target / BACKUP_FILE_RUNNING_FW, b"mock running fw"))
            written.append(
                _write(
                    target / BACKUP_FILE_RUNNING_FW_SHA256,
                    f"{'0' * 64}  {BACKUP_FILE_RUNNING_FW}\n",
                )
            )
            message += " + 运行镜像转储"
        return AdapterResult.ok(
            message=message,
            artifacts=tuple(written),
            payload={"backup_dir": str(target)},
        )

    def upload(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        if self.plan.remote_hash_mismatch:
            return AdapterResult.blocked(
                ErrorCode.UPLOAD_VERIFY_FAILED, "远端哈希与 Manifest 不符（注入）"
            )
        return AdapterResult.ok()

    def upgrade(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        """越过 FLASH_BOUNDARY 的仿真点。"""
        if self.plan.command_timeout:
            return AdapterResult.failed(
                ErrorCode.COMMAND_TIMEOUT, "提交-轮询超时，结果未知（注入）"
            )
        if self.plan.flash_exit_code not in (0, None):
            return AdapterResult.failed(
                ErrorCode.UPGRADE_COMMAND_FAILED,
                f"flash 退出码 {self.plan.flash_exit_code}（注入）",
            )
        return AdapterResult.ok(message="flash 完成")

    def verify(self, device: Device, firmware: FirmwareManifest) -> AdapterResult:
        if self.plan.config_drift:
            return AdapterResult.failed(
                ErrorCode.CONFIG_DRIFT, "VD/PD 拓扑与 config.txt 不一致（注入）"
            )
        if self.plan.host_unreachable_after_reboot:
            return AdapterResult.failed(ErrorCode.HOST_UNREACHABLE, "重启后双通道持续失联（注入）")
        return AdapterResult.ok()

    def dump_firmware(self, device: Device) -> AdapterResult:
        if not self.plan.support_dump_firmware:
            return AdapterResult.not_supported(
                ErrorCode.ROLLBACK_NO_ARTIFACT, "本设备不支持固件转储（§10.3 退化到路径 4）"
            )
        artifacts = (self.plan.artifact_dir / "running_fw.bin",) if self.plan.artifact_dir else ()
        return AdapterResult.ok(message="运行固件已转储并回收到主控", artifacts=artifacts)

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            supports_dump_firmware=self.plan.support_dump_firmware,
            supports_dual_image=True,
            supports_backup_bank_rollback=True,
            requires_reboot_for_activation=False,
        )


def _write(path: Path, data: str | bytes) -> Path:
    """落一个备份产物（父目录已存在；缺失时补建，便于单测直接调用）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        # ``newline=""``：产物按 LF 落盘，跨平台字节一致（见仓库根 .gitattributes）
        path.write_text(data, encoding="utf-8", newline="")
    return path
