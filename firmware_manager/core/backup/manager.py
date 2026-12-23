"""``BackupManager`` —— 备份采集、转储回收、保留策略与豁免（PRD §12 / §19.1）。

**备份内容三级（Adapter 按需执行）**：

1. **硬件状态快照**：``firmware.info`` / ``controller.txt``（含 backup bank 版本）；
2. **配置备份（存储场景关键）**：``config.txt``（VD/PD 拓扑）——固件升级有概率重置控制器配置；
   阵列 degraded / 重建中时配置备份须成功且预检须阻断；
3. **固件镜像转储**：``running_fw.bin`` + ``running_fw.sha256``（回滚兜底二进制）。

**两条硬约束**：

* **转储必须回收到主控**并本地复算 SHA256（§12）：留在目标机 ``/tmp`` 的转储，在设备进入
  重启流程或刷写失败掉电时即蒸发——而那正是最需要它的一刻；
* **备份必须被使用**（§12 闭环要求）：``verify`` 与 ``verify_rollback`` 都须把当前读回的配置与
  ``config.txt`` **比对**，不一致判 ``CONFIG_DRIFT``。V1.0 **不自动回写配置**（风险过高），
  仅告警并要求人工确认恢复，但**检测必须实现**。

**目录键为 ``device_id``，禁止 ``c0``（§12 R25）**：``c0`` 会随插拔/槽位变更漂移，
按漂移索引归档会让 Recovery Scan 把产物挂到错误设备，恰好破坏"回滚不刷错硬件"这一核心承诺。
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ...config import Settings
from ...constants import BACKUP_FILE_RUNNING_FW, BACKUP_FILE_RUNNING_FW_SHA256, ErrorCode
from ...core.models.adapter_result import AdapterResult
from ...core.models.device import Device
from ...core.models.host import Host
from ...hashing import sha256_file
from ...identity import slug_segment
from ...paths import Layout
from ...transport.sftp import SFTPManager
from ...transport.ssh import SSHManager

if TYPE_CHECKING:  # 仅类型引用：避免 adapters <-> core 循环导入
    from ...adapters.base import DeviceAdapter

__all__ = ["BackupManager", "BackupSet"]


@dataclass(frozen=True, slots=True)
class BackupSet:
    """一个设备的备份产物集合（路径键为 ``device_id``）。"""

    job_id: str
    host_id: str
    device_id: str
    directory: Path
    firmware_info: Path | None = None
    controller_snapshot: Path | None = None
    config_snapshot: Path | None = None
    running_firmware: Path | None = None
    running_firmware_sha256: Path | None = None
    snapshot_meta: Path | None = None

    @property
    def config_backed_up(self) -> bool:
        """无 ``config.txt`` → 禁止刷写（无现场快照 = 不可恢复）。"""
        return self.config_snapshot is not None and self.config_snapshot.is_file()

    @property
    def dumped_image_ok(self) -> bool:
        """转储镜像存在**且**主控侧哈希校验通过，才可登记为回滚固件（§18 第 4 条）。"""
        return (
            self.running_firmware is not None
            and self.running_firmware_sha256 is not None
            and self.running_firmware.is_file()
        )


class BackupManager:
    """备份编排：Adapter 采产物 → 主控侧校验 → 登记为可用回滚固件。

    为什么本类存在（Adapter 已能产出文件）：Adapter 只负责"在目标机上采到东西"，
    而"这些东西是否可信"必须在**主控侧**判定 —— Adapter 上报的 SHA256 来自目标机，
    目标机被篡改/掉电时它不可信（§18 第 4 条）。因此本类的核心职责不是搬运文件，
    而是"把 Adapter 的自述结论降级为待验证声明，再由主控复算确认"。

    本类**不重试、不吞错**：任何一步失败都如实返回 ``BACKUP_FAILED``（硬阻断），
    因为"无现场快照 = 禁止刷写"（§12）。
    """

    def __init__(
        self,
        *,
        layout: Layout,
        settings: Settings,
        ssh: SSHManager | None = None,
        sftp: SFTPManager | None = None,
        adapter: DeviceAdapter | None = None,
    ) -> None:
        self._layout = layout
        self._settings = settings
        self._ssh = ssh
        self._sftp = sftp
        #: 执行本设备备份的 Adapter —— **产物的唯一生产者**。
        #: 缺省 ``None`` 时 :meth:`capture` 直接判 ``BACKUP_FAILED``，
        #: 绝不因为"磁盘上恰好有文件"就放行（见 :meth:`capture` 的说明）。
        self._adapter = adapter

    # ==================================================================
    # 采集
    # ==================================================================
    def capture(self, *, job_id: str, host: Host, device: Device, task_id: str) -> AdapterResult:
        """采集三级备份；``artifacts`` 内为 ``backup/<job>/<host_id>/<device_id>/`` 路径。

        失败 → ``BACKUP_FAILED``（硬阻断）。目录键由 :class:`~firmware_manager.paths.Layout`
        强制为 ``host_id`` / ``device_id``。

        流程是**先采集、后校验**：

        1. 调 :meth:`DeviceAdapter.backup`，由 Adapter 把 ``config.txt`` /
           ``controller.txt`` / ``firmware.info`` 等写到 ``Layout.device_backup_dir``；
        2. 主控侧确认"该落的东西确实落了、且能复算"。

        **第 1 步此前整段缺失**：本方法只做了第 2 步，而没有任何代码去调
        ``adapter.backup()``，于是产物永远不存在，真机上每一次升级都停在
        ``BLOCKED(BACKUP_FAILED)``。单测没抓到是因为 MockAdapter 的 ``backup()``
        返回 ``ok`` 却不落盘（默认 ``artifact_dir=None``）—— 只验返回值就永远看不见。
        这里补上调用，并把"Adapter 未绑定"也判成可读的失败码（约束 6：禁止裸异常穿透）。
        """
        if self._adapter is None:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                "未绑定 Adapter，无法采集备份产物（无现场快照即禁止刷写，§12）",
            )

        directory = self._layout.device_backup_dir(job_id, host.id, device.device_id)
        # **先把产物目录告诉 Adapter，再让它采**。Adapter 没有任何其它途径知道该写哪儿
        # —— ``Layout`` 是主控侧路径的唯一权威（§18 第 6 条），而 Adapter 只能读到
        # Core 绑定进 :class:`AdapterContext` 的那一份。此前这一步整段缺失，
        # 于是 ``backup_dir`` 恒为 ``None``，Adapter 一律返回"未配置备份目录"，
        # 每一次升级都停在 ``BLOCKED(BACKUP_FAILED)``。
        self._adapter.bind_context(self._adapter.context.bind(backup_dir=directory))

        try:
            collected = self._adapter.backup(device)
        except Exception as exc:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                f"Adapter 备份执行异常：{type(exc).__name__}: {exc}"[:4000],
            )
        if not collected.is_success:
            return AdapterResult.failed(
                collected.error_code or ErrorCode.BACKUP_FAILED,
                f"备份失败：{collected.message}",
                raw=collected.raw,
            )

        # 目录键已由 Layout 强制为 host_id / device_id；这里显式断言一次，
        # 是因为"备份按 c0 归档"会让 Recovery Scan 把产物挂到错误设备（§12 R25），
        # 属代价极高且不可逆的错误类型，值得多一道显式护栏。
        #
        # **两侧都归一后再比后缀**，有两个原因：
        #
        # * 绑定了设备标签之后目录名是人读形态（``0000_81_00_0_2230_18i_c0_…``），
        #   它**以 device_id 结尾**却不等于 ``job/host/device_id``；
        # * 段内分隔符会随路径变化 —— 未绑标签时是原始 ``d-0000_81_00_0``，
        #   绑了标签则被 :func:`identity.slug_segment` 压成 ``d_0000_81_00_0``。
        #   归一后两种形态一致，所以"归一后以 device_id 结尾"能同时覆盖两种情况。
        #
        # 旧写法拿原始 ``device_id`` 比整串，两种都对不上 —— 于是每次备份都在这里
        # 报"备份目录键非法"，而目录其实完全正确（真机上表现为选了卡、④ 直接被挡）。
        tail = slug_segment(directory.name)
        if not tail.endswith(slug_segment(str(device.device_id))):
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                f"备份目录键非法（末段必须以 device_id 结尾）：{directory}",
            )

        if not directory.is_dir():
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                f"备份目录未生成：{directory}（Adapter 未落盘或落到了非白名单路径，§12）",
            )

        backup = self.load(job_id=job_id, host_id=host.id, device_id=device.device_id)
        if not backup.config_backed_up:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                f"缺少配置快照 config.txt（{directory}）：无现场快照即禁止刷写，"
                "固件升级有概率重置控制器配置（§12）",
            )

        artifacts = tuple(
            path
            for path in (
                backup.firmware_info,
                backup.controller_snapshot,
                backup.config_snapshot,
                backup.running_firmware,
                backup.running_firmware_sha256,
                backup.snapshot_meta,
            )
            if path is not None and path.is_file()
        )
        dumped_note = (
            "已回收运行固件镜像"
            if backup.dumped_image_ok
            else "未取得运行固件镜像（目标机不支持转储或转储失败）"
        )
        return AdapterResult.ok(
            message=f"备份完成：{len(artifacts)} 项产物；{dumped_note}",
            artifacts=artifacts,
            payload={"backup_dir": str(directory), "dumped_image_ok": backup.dumped_image_ok},
        )

    # ==================================================================
    # 转储镜像回收
    # ==================================================================
    def reclaim_dumped_image(
        self, *, job_id: str, host: Host, device: Device, remote_path: str, reported_sha256: str
    ) -> AdapterResult:
        """SFTP 回收转储镜像到主控 + **本地复算 SHA256 与转储上报值比对**（§12 / §18）。

        校验不过的转储镜像**不得登记为可用回滚固件**。

        **为什么必须本地复算**：``reported_sha256`` 由目标机计算出并随命令输出返回，
        而目标机正是那个"马上要被刷写、可能掉电"的机器。若只信它自述，
        那么一个被截断的转储文件也会以"哈希一致"的姿态被登记成回滚固件 ——
        等到真需要回滚时才发现镜像不可用，此时已无退路。
        """
        if self._sftp is None:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED, "未注入 SFTP 通道，无法回收转储镜像（禁止跳过回收）"
            )
        if not remote_path:
            return AdapterResult.failed(ErrorCode.BACKUP_FAILED, "转储镜像远端路径为空")

        directory = self._layout.device_backup_dir(job_id, host.id, device.device_id)
        directory.mkdir(parents=True, exist_ok=True)
        local = self._layout.device_backup_file(
            job_id, host.id, device.device_id, BACKUP_FILE_RUNNING_FW
        )
        downloaded = self._sftp.download(remote_path, local)
        if not downloaded.is_success:
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                f"转储镜像回收失败：{remote_path} → {local}（留在目标机的转储重启即失效，§12）",
                raw=downloaded.message,
            )

        actual = sha256_file(local)
        expected = (reported_sha256 or "").strip().lower()
        if expected and actual.lower() != expected:
            # 校验不过即删除本地副本：留着一个"看似可用实则损坏"的镜像，
            # 比没有镜像更危险 —— 回滚链路会尝试使用它。
            with contextlib.suppress(OSError):
                local.unlink()
            return AdapterResult.failed(
                ErrorCode.BACKUP_FAILED,
                f"转储镜像主控复算哈希不符（上报 {expected}，实测 {actual}）："
                "未通过校验的转储不得登记为可用产物（§18 第 4 条）",
            )

        sidecar = self._layout.device_backup_file(
            job_id, host.id, device.device_id, BACKUP_FILE_RUNNING_FW_SHA256
        )
        # ``newline=""``：校验旁挂文件按 LF 落盘，跨平台字节一致（见仓库根 .gitattributes）
        sidecar.write_text(f"{actual}  {BACKUP_FILE_RUNNING_FW}\n", encoding="utf-8", newline="")
        return AdapterResult.ok(
            message=f"转储镜像已回收并通过主控复算（{actual[:12]}…）",
            artifacts=(local, sidecar),
            payload={"running_firmware": str(local), "sha256": actual},
        )

    # ==================================================================
    # 读取
    # ==================================================================
    def load(self, *, job_id: str, host_id: str, device_id: str) -> BackupSet:
        """按 ``device_id`` 加载备份产物集合（缺失项为 ``None``，由调用方判定充分性）。"""
        directory = self._layout.device_backup_dir(job_id, host_id, device_id)

        def _existing(name: str) -> Path | None:
            candidate = directory / name
            return candidate if candidate.is_file() else None

        return BackupSet(
            job_id=job_id,
            host_id=host_id,
            device_id=device_id,
            directory=directory,
            firmware_info=_existing(self._layout.firmware_info_name),
            controller_snapshot=_existing(self._layout.controller_snapshot_name),
            config_snapshot=_existing(self._layout.config_snapshot_name),
            running_firmware=_existing(self._layout.running_fw_name),
            running_firmware_sha256=_existing(self._layout.running_fw_sha256_name),
            snapshot_meta=_existing(self._layout.snapshot_meta_name),
        )

    # ==================================================================
    # 配置漂移比对
    # ==================================================================
    def compare_config(self, *, backup: BackupSet, live_config_text: str) -> AdapterResult:
        """与 ``config.txt`` 比对 VD 数量与 RAID level、PD 成员数与位置、控制器状态。

        不一致 → ``CONFIG_DRIFT``：升级后出现即判升级失败并进回滚判定；回滚后出现即 ``ROLLBACK_FAILED``。

        **为什么用结构化字段而不是整文本 diff**：控制器配置快照文本里含
        "当前温度""上一次操作时间""启动次数"等必然变化的字段，整文本比对会 100% 报漂移，
        进而让 CONFIG_DRIFT 退化成噪声（凡是升级就报漂移），真正有意义的那次漂移
        反而被淹没。故只提取"**拓扑**"这三个维度 —— 它们的改变才意味着配置被动过。
        """
        if backup.config_snapshot is None or not backup.config_snapshot.is_file():
            return AdapterResult.failed(
                ErrorCode.CONFIG_DRIFT,
                f"缺少配置基线 config.txt（{backup.directory}），无法判定配置是否漂移",
            )
        baseline = _extract_topology(
            backup.config_snapshot.read_text(encoding="utf-8", errors="replace")
        )
        current = _extract_topology(live_config_text or "")
        if baseline == current:
            vd_count, _levels, pd_count, _slots, _state = current
            return AdapterResult.ok(
                message=f"配置拓扑一致（VD x{vd_count}, PD x{pd_count}）",
                payload={"vd": vd_count, "pd": pd_count},
            )

        differences: list[str] = []
        labels = ("VD 数量", "VD RAID level", "PD 数量", "PD 位置", "控制器状态")
        for label, before, after in zip(labels, baseline, current, strict=False):
            if before != after:
                differences.append(f"{label}：备份 {before!r} → 当前 {after!r}")
        return AdapterResult.failed(
            ErrorCode.CONFIG_DRIFT,
            "配置拓扑与备份不一致：" + "；".join(differences),
            raw=f"baseline={baseline} current={current}",
        )

    # ==================================================================
    # 保留策略
    # ==================================================================
    def retention_plan(
        self, *, keep_jobs: int | None = None, keep_days: int | None = None
    ) -> tuple[Path, ...]:
        """§12 / §19.1 过期清理候选；**未闭环 Job 一律豁免**（见 logstore.retention）。

        本方法只按"数量 + 时间"圈定候选**目录**，豁免判定与删除动作归属
        :class:`~firmware_manager.logstore.retention.RetentionPolicy`
        —— 后者能访问 State Manager，能知道"哪个 Job 还没闭环"。
        本类刻意不判豁免：备份层拿不到 DB，自行猜测必然出错。
        """
        limit_jobs = keep_jobs if keep_jobs is not None else self._settings.retention.keep_jobs
        limit_days = keep_days if keep_days is not None else self._settings.retention.keep_days

        root = self._layout.root / "backup"
        if not root.is_dir():
            return ()
        threshold = datetime.now(tz=timezone.utc) - timedelta(days=limit_days)
        entries = [item for item in root.iterdir() if item.is_dir()]
        # 新→旧：先按名字（Job ID 内含 UTC 时间戳，天然可排序）再按 mtime 兜底。
        entries.sort(key=lambda item: (item.name, item.stat().st_mtime), reverse=True)

        candidates: list[Path] = []
        for position, entry in enumerate(entries):
            too_many = position >= limit_jobs
            too_old = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc) < threshold
            # 两个条件**同时**满足才清理：只按数量会删掉昨天刚做但很关键的 Job，
            # 只按时间则小批量场景下会长期堆积。
            if too_many and too_old:
                candidates.append(entry)
        return tuple(candidates)


# ======================================================================
# 模块级工具
# ======================================================================
_RAID_LEVEL_RE: re.Pattern[str] = re.compile(r"\b(RAID[\s_-]?\d+)\b", re.IGNORECASE)
_CONTROLLER_STATE_RE: re.Pattern[str] = re.compile(
    r"(?:controller\s+status|state)\s*[:=]\s*([A-Za-z][\w\s-]*)$", re.IGNORECASE
)
_PD_SLOT_RE: re.Pattern[str] = re.compile(r"^\s*(?:PD|EID:Slt)\s+([\w:.|-]+)", re.IGNORECASE)


def _extract_topology(text: str) -> tuple[object, ...]:
    """从配置快照文本（``config.txt``）提取**拓扑指纹**（VD 的 RAID level、PD 位置、控制器状态）。

    快照文本由各厂商 Adapter 用自家可用的状态命令生成（如 storcli 的 ``show`` /
    ``show all``），不是某条叫 ``show config`` 的命令输出 —— 本函数只按字段名找，
    对具体命令来源无感。

    返回定长元组，便于逐位比较并输出人类可读差异。任何维度提取不到时用 ``None`` 占位 ——
    **不用空串/0 兜底**：空串是"确实没有该维度"的合法取值，与"没解析到"混淆会把
    "采集失败"误判成"配置被清空"，而后者会直接触发 ``CONFIG_DRIFT`` 与回滚。
    """
    raid_levels: list[str] = []
    pd_slots: list[str] = []
    controller_state: str | None = None

    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        level = _RAID_LEVEL_RE.search(stripped)
        if level and ("VD" in upper or "VIRTUAL" in upper or "ARRAY" in upper):
            raid_levels.append(
                level.group(1).upper().replace(" ", "").replace("_", "").replace("-", "")
            )
        if controller_state is None:
            state = _CONTROLLER_STATE_RE.search(stripped)
            if state:
                controller_state = state.group(1).strip()
        if "STATE" in upper or "STATUS" in upper:
            continue  # 表头行不是成员行
        slot = _PD_SLOT_RE.match(stripped)
        if slot:
            pd_slots.append(slot.group(1))

    return (
        len(raid_levels) if raid_levels else None,
        "|".join(sorted(raid_levels)),
        len(pd_slots) if pd_slots else None,
        "|".join(sorted(pd_slots)),
        controller_state,
    )
