"""``Repository`` —— 领域模型 ↔ ORM 行的读写封装（PRD §23）。

约定：

* 领域层只见 pydantic 模型，**不直接碰 ORM 行**；
* 状态推进与高频事件用 ``flush_events`` 批量提交（降低写锁竞争）；
* 一切写入以 ``host_id`` / ``device_id`` 为键；``controller_alias`` 只随行展示。
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from ..constants import POST_FLASH_STATES, Component, TaskFsmState
from ..core.models.device import Device
from ..core.models.host import Host
from ..core.models.job import ForceOverride, UpgradeJob
from ..core.models.manifest import FirmwareManifest
from ..core.models.plan import CardMember, UpgradePlanDocument
from ..core.models.task import TaskComponent, UpgradeTask
from ..core.models.task_event import TaskEvent
from .engine import Database
from .orm import (
    DeviceRow,
    FirmwarePackageRow,
    HostRow,
    TaskEventRow,
    UpgradeJobRow,
    UpgradePlanRow,
    UpgradeTaskRow,
)
from .write_aids import SeqWatermark, is_db_locked

__all__ = ["Repository"]

#: ``append_event`` 撞 ``(task_id, seq)`` 唯一约束后的重试上限（见方法内注释）。
_EVENT_SEQ_RETRIES: int = 8

#: 尚未进入终态、且已开始执行的状态集合（冲突检查用）。
#: 覆盖 PENDING 起的全部非终态 —— 只要 Task 已建且未闭环，就算占用设备，避免"两台主控各刷一次"。
_RUNNING_STATE_VALUES: frozenset[str] = frozenset(
    {
        TaskFsmState.PENDING.value,
        TaskFsmState.CONNECTING.value,
        TaskFsmState.DISCOVERING.value,
        TaskFsmState.MATCHING.value,
        TaskFsmState.PLAN_GUARD.value,
        TaskFsmState.PREFLIGHT.value,
        TaskFsmState.DEVICE_LOCK_ACQUIRE.value,
        TaskFsmState.BACKUP.value,
        TaskFsmState.UPLOADING.value,
        TaskFsmState.UPLOAD_VERIFY.value,
        *(state.value for state in POST_FLASH_STATES),
    }
)


def _utc(value: datetime | None) -> datetime | None:
    """SQLite ``DateTime`` 列不带时区，取出后统一补 UTC（§23 时钟基准）。"""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    return [str(item) for item in data] if isinstance(data, list) else []


def _norm(value: str | None) -> str:
    """身份字段归一（去空白 + 小写）。

    与 ``core/planner/consistency.py`` / ``core/preflight/checks.py`` 的 ``_norm``
    同一口径 —— 比的是同一批 BDF / serial 字段，口径分叉会出现"计划校验放行、
    冲突检查拦下"这种自相矛盾的结论。
    """
    return (value or "").strip().lower()


def _drop_superseded_serial_rows(rows: list[DeviceRow]) -> list[DeviceRow]:
    """剔除"同一主机上已被带 ``pci_address`` 的同 Serial 行取代"的无 BDF 旧行。

    IB 卡挂上 PCI 地址后，``device_id`` 从 ``s-<serial>`` 升到 ``d-<bdf>-<serial>``，
    旧行 ``pci_address`` 为空。写侧 :meth:`Repository._retire_superseded_serial_rows` 会在
    重扫时删除这类旧行，**但被历史 Task 引用的旧行删不掉**（外键护栏，与
    :meth:`Repository.clear_devices` 同源）。那些行若继续被当作独立设备读出，生成计划会
    把同一张物理卡当成两台、刷两次。读侧在此兜底：某个 Serial 只要已有一条带 BDF 的行，
    就没有"BDF 为空、同 Serial"的行的立足之地。

    **只影响"当前设备"这一视图**：行本身与其历史 Task 原样保留（``all_devices`` 不经此过滤，
    报告 / 编排按 ``device_id`` 回查历史 Task 设备不受影响）。真正挪插槽的卡（两行都带 BDF、
    不同 BDF）不在这里剔除 —— 那类"同控制器换 BDF"的残留由
    :func:`_drop_relocated_bdf_rows` 收口。

    "同 Serial"按 ``(host_id, serial)`` 判：工厂默认 SN 会在多台交换机间共用，
    按全局 Serial 分组会误伤别的主机。
    """
    anchored = {
        (row.host_id, (row.serial or "").strip())
        for row in rows
        if (row.pci_address or "").strip() and (row.serial or "").strip()
    }
    if not anchored:
        return list(rows)
    return [
        row
        for row in rows
        if (row.pci_address or "").strip()
        or (row.host_id, (row.serial or "").strip()) not in anchored
    ]


def _as_utc(value: datetime | None) -> datetime | None:
    """``discovered_at`` 归一成带 UTC 时区的 datetime（SQLite 读回来是 naive，按 UTC 解释）。"""
    if value is None:
        return None
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _drop_relocated_bdf_rows(rows: list[DeviceRow]) -> list[DeviceRow]:
    """剔除"同一控制器换 BDF"后残留的旧 BDF 行（只影响当前设备视图）。

    PCIe Switch 升级成功、固件重枚举把 BDF 从 ``0000:23:00.0`` 挪到 ``0000:2f:00.0``：
    ``upsert_devices`` 按 ``(host_id, pci_address)`` 匹配 → 新 BDF 新建一行，旧 BDF 行留下；
    写侧 :meth:`Repository._retire_superseded_serial_rows` 会回收它，**但被历史 Task 引用
    的旧行删不掉**（外键护栏）。只要 :meth:`Repository.devices_of` 继续把旧行读出来，规划器
    就会把同一张卡当成"同卡多控制器"合并，主条目取字典序更小的旧 BDF 行 → 执行期一致性
    校验 ``STALE_PLAN``（"身份不符：pci_address 计划=旧 实测=新"）。

    判据：同主机 + 同非空 ``serial`` + 同非空 ``controller_index_raw``（控制器别名；真多
    控制器卡别名不同：c0/c1、psw0/psw1）+ 不同 ``pci_address``。组内只留 ``discovered_at``
    最新的那一行；时间戳缺失或并列时**整组不动**（宁可判不出来，也不误藏当前设备）。
    """
    groups: dict[tuple[str, str, str], list[DeviceRow]] = {}
    for row in rows:
        serial = (row.serial or "").strip()
        alias = (row.controller_index_raw or "").strip()
        if serial and alias and (row.pci_address or "").strip():
            groups.setdefault((row.host_id, serial, alias), []).append(row)
    hidden: set[str] = set()
    for members in groups.values():
        if len({(m.pci_address or "").strip() for m in members}) < 2:
            continue
        pairs: list[tuple[datetime, DeviceRow]] = []
        for member in members:
            stamp = _as_utc(member.discovered_at)
            if stamp is None:
                pairs = []
                break
            pairs.append((stamp, member))
        if not pairs or len({stamp for stamp, _ in pairs}) != len(pairs):
            continue
        newest = max(pairs, key=lambda pair: pair[0])[1]
        hidden.update(m.device_id for _, m in pairs if m.device_id != newest.device_id)
    if not hidden:
        return list(rows)
    return [row for row in rows if row.device_id not in hidden]


def _visible_devices(rows: list[DeviceRow]) -> list[DeviceRow]:
    """台账行 → "当前设备"行（两重残留过滤，:meth:`Repository.devices_of` 同口径）。"""
    return _drop_relocated_bdf_rows(_drop_superseded_serial_rows(rows))


class Repository:
    """领域模型 ↔ ORM 行映射（写操作显式 commit，读操作走当前线程 Session）。"""

    def __init__(self, db: Database) -> None:
        self._db = db
        # 事件 seq 水位（口径见 .write_aids）：常态路径不再逐事件读 ``last_event``。
        self._seq = SeqWatermark(self.last_event)

    @contextlib.contextmanager
    def _read_session(self) -> Iterator[Session]:
        """读路径的 Session 作用域：**读完即结束事务**，把连接还回池（缺陷 3 / B3-15）。

        读方法只 ``execute``、从不 ``commit`` / ``rollback`` 时，SQLAlchemy 会为第一次
        查询开启事务并**一直持有那条连接**；``scoped_session`` 又按线程缓存该 Session，
        于是每个执行过读的线程都占着一条连接不放。``QueuePool`` 被占满后（默认 5+10），
        后续读写全部卡在 ``pool_timeout`` 上，症状是随机的
        ``QueuePool limit ... overflow ... reached``。

        用法与语义：

        * ``yield`` 内必须把 ORM 行**转换成 pydantic 领域模型**再 return —— ``rollback``
          会让 Session 里已加载对象过期（``expire_on_commit`` 管不到读路径的 rollback），
          调用方拿到的对象必须是不依赖 Session 的快照；
        * 无论正常返回还是抛异常都在 ``finally`` 里 ``rollback``：只结束事务、不删
          Session，本线程后续读写照常复用同一个 Session。
        """
        session = self._db.session()
        try:
            yield session
        finally:
            session.rollback()

    # ==================================================================
    # Inventory / Device
    # ==================================================================
    def upsert_host(self, host: Host) -> None:
        """凭据不落库（约束 12）：只写 ``bmc_credentials_env`` 这类环境变量名。"""
        session = self._db.session()
        try:
            row = session.get(HostRow, host.id)
            if row is None:
                row = HostRow(host_id=host.id)
                session.add(row)
            # hostname 可选（§7）：列 NOT NULL，留空时以 host_id 兜底，
            # 保证报告/界面里这一列永不为空。
            row.hostname = host.display_name
            row.address = host.address
            row.port = host.port
            row.username = host.username
            row.enabled = host.enabled
            row.product_hint = host.product_hint
            row.bmc_address = host.bmc_address
            row.bmc_username = host.bmc_username
            row.bmc_credentials_env = host.bmc_credentials_env
            # bmc_password 明文口令**不落库**（约束 12）。
            session.commit()
        except Exception:
            session.rollback()
            raise

    def upsert_devices(self, devices: list[Device]) -> None:
        """把发现结果投影入库（**按物理位置复用既有身份**）。

        **为什么不能直接用 ``device.device_id`` 当主键**（这里踩过一个真实的坑）：

        ``device_id`` 由 ``BDF → serial → board_id`` **按优先级派生**，而不同发现路径
        能拿到的信息不一样 —— 目标机装了厂商 CLI 时能读到序列号，于是
        ``d-0000_41_00_0-S123178261000005``；只读 ``lspci`` 时读不到，于是
        ``d-0000_41_00_0``。两者指的是**同一张卡**。

        于是同一次扫描里，先行入库的 ``d-0000_41_00_0`` 会让后到的
        ``d-0000_41_00_0-S…`` 变成**第二行**；而 ``devices`` 表上有
        ``UNIQUE(host_id, pci_address)``（§8 R1：BDF 是设备身份的锚点），
        第二行直接撞唯一索引 → 整批扫描以 ``IntegrityError`` 收场，
        现场看到的是"扫描/生成计划直接报数据库错误"。

        正确语义与 PRD §8/§9.3 一致：**同一台主机上的同一个 PCI 地址就是同一张卡**，
        ``device_id`` 是它的名字，不是它的身份。所以：

        * 该 ``(host_id, pci_address)`` 已有行 → **沿用既有的 ``device_id``**，
          只更新厂商/型号/版本等描述字段（插槽没变就不该换身份）；
        * 没有 → 用发现给出的 ``device_id`` 新建；
        * ``pci_address`` 缺省（只读发现失败到连 BDF 都没有）→ 退回纯 ``device_id``
          匹配，行为与从前一致。

        **身份锚点升级的残留回收**：IB 卡挂上 PCI 地址后，同一张卡的 ``device_id`` 从
        ``s-<serial>`` 升到 ``d-<bdf>-<serial>``，而旧行 ``pci_address`` 为空、永远匹配不到
        新行 —— 不处理会让一张卡以两个身份并存，生成计划时被当成两台、刷两次。故在新行
        落库前按 ``(host_id, serial)`` 回收"旧形态（无 BDF）"的行（见
        :meth:`_retire_superseded_serial_rows`）。
        """
        if not devices:
            return
        session = self._db.session()
        now = datetime.now(timezone.utc)
        try:
            # **批量预取**：原来每台设备两条 SELECT（既有 BDF 行 + serial 残留行），
            # 大清单一次扫描是几十上百次往返在写入事务里排队；两件事本来就能按
            # (host_id) 一次问全 —— 命中结果按"逐设备各自查询"完全同义的键分组，
            # 判定逻辑一行不动。
            pcis = {(d.pci_address or "").strip() for d in devices if (d.pci_address or "").strip()}
            hosts = {d.host_id for d in devices if d.host_id}
            pcis.discard("")
            by_pci: dict[tuple[str, str], DeviceRow] = {}
            serial_keys = {(d.host_id, d.serial) for d in devices if d.serial}
            serial_rows: dict[tuple[str, str], list[DeviceRow]] = {}
            if pcis and hosts:
                rows = (
                    session.execute(
                        select(DeviceRow).where(
                            DeviceRow.host_id.in_(hosts),
                            DeviceRow.pci_address.in_(pcis),
                        )
                    )
                    .scalars()
                    .all()
                )
                by_pci = {(row.host_id, (row.pci_address or "").strip()): row for row in rows}
            if serial_keys:
                serials = {key[1] for key in serial_keys}
                rows = (
                    session.execute(
                        select(DeviceRow).where(
                            DeviceRow.host_id.in_(hosts),
                            DeviceRow.serial.in_(serials),
                        )
                    )
                    .scalars()
                    .all()
                )
                grouped: dict[tuple[str, str], list[DeviceRow]] = {}
                for row in rows:
                    grouped.setdefault((row.host_id, row.serial), []).append(row)
                serial_rows = grouped
            for device in devices:
                device_id = device.device_id
                if device_id is None:  # pragma: no cover - pydantic 已保证
                    continue
                pci = (device.pci_address or "").strip()
                # 身份锚点升级残留回收：只要这台带 ``pci`` + ``serial``，就回收"同主机同
                # Serial 但还没有 BDF"的旧身份行。**放在匹配之前、且不依赖本次是否新建行**
                # —— 否则 ``d-<bdf>`` 行一旦已存在（首轮升级的残留当时没清干净），后续每次
                # 扫描都走"按 pci 命中既有行"的分支，回收永远触发不到，旧 ``s-<serial>`` 行
                # 就此长存，同一张卡被反复当成两台。
                self._retire_superseded_serial_rows(
                    session, device, pci, prefetched=serial_rows.get((device.host_id, device.serial))
                )
                row = None
                if pci:
                    row = by_pci.get((device.host_id, pci))
                if row is None:
                    row = session.get(DeviceRow, device_id)
                if row is None:
                    row = DeviceRow(device_id=device_id)
                    session.add(row)
                # ``_device_columns`` 不含 ``device_id``（它是主键，不是描述字段）：
                # 既有行因此天然沿用原身份，无需额外保护。
                for column, value in _device_columns(device).items():
                    setattr(row, column, value)
                row.discovered_at = now
            session.commit()
        except Exception:
            session.rollback()
            raise

    def _retire_superseded_serial_rows(
        self, session, device: Device, pci: str, *, prefetched: list[DeviceRow] | None = None
    ) -> None:
        """删除"同主机、同 Serial、但尚无 ``pci_address``"的旧台账行（身份锚点升级的残留）。

        IB 卡挂上 PCI 地址后，``device_id`` 从 ``s-<serial>`` 升到 ``d-<bdf>-<serial>``；
        旧行 ``pci_address`` 为空，:meth:`upsert_devices` 的 ``(host_id, pci_address)`` 匹配
        永远命中不到它，于是同一张物理卡以两个身份并存 —— 生成计划时被当成两台、刷两次。
        :meth:`upsert_devices` 对**每一台带 ``pci`` + ``serial`` 的设备**都会调用本方法
        （不只在新建行时），以便历史某轮没清干净的残留行在下一次重扫时自愈。

        **只回收精确对应"锚点从 serial 升到 BDF"的行**：新设备必须同时带 ``pci`` 与
        ``serial``；旧行必须同主机、同 Serial、``pci_address`` 为空、且 ``device_id`` 与新行
        不同。**同控制器换了 BDF**（PCIe Switch 升级重枚举，例如 0000:23:00.0 → 0000:2f:00.0）
        的旧 BDF 行也在这里回收：同主机 + 同 Serial + 同非空 ``controller_index_raw``
        （真多控制器卡别名不同 c0/c1、psw0/psw1）+ 不同 ``pci_address`` + 同 ``device_type``。
        无别名（或别名不同）的两行带 BDF 仍是"另一个插槽/另一个控制器"，交给上层判
        STALE_PLAN。**被历史 Task 引用的行不删**（与 :meth:`clear_devices` 同一外键护栏，
        删不掉的旧 BDF 残留由 :func:`_drop_relocated_bdf_rows` 在读侧隐藏）。

        ``prefetched`` 是 :meth:`upsert_devices` **批量预取**的"同主机同 Serial"行
        （一次查询问全，判定口径逐字不变）；``None`` 时回落到"自己查一遍"的老路径，
        本方法独立调用（如单测）完全不受影响。
        """
        if not pci or not device.serial:
            return
        if prefetched is None:
            stale = (
                session.execute(
                    select(DeviceRow).where(
                        DeviceRow.host_id == device.host_id,
                        DeviceRow.serial == device.serial,
                        DeviceRow.device_id != device.device_id,
                    )
                )
                .scalars()
                .all()
            )
        else:
            stale = [row for row in prefetched if row.device_id != device.device_id]
        # 旧形态（无 BDF）的行一律回收；两行都带 BDF 时只认"同控制器别名换了 BDF"这一种。
        alias = (device.controller_index_raw or "").strip()
        device_type = getattr(device.device_type, "value", device.device_type)
        candidates = [
            row
            for row in stale
            if not (row.pci_address or "").strip()
            or (
                alias
                and (row.controller_index_raw or "").strip() == alias
                and _norm(row.pci_address) != _norm(pci)
                and row.device_type == device_type
            )
        ]
        if not candidates:
            return
        referenced = set(
            session.execute(
                select(UpgradeTaskRow.device_id).where(
                    UpgradeTaskRow.device_id.in_([row.device_id for row in candidates])
                )
            ).scalars()
        )
        for row in candidates:
            if row.device_id not in referenced:
                session.delete(row)

    def devices_of(self, host_id: str) -> list[Device]:
        """某主机**当前**的设备台账（供生成计划 / 分发范围 / 计划视图取数）。

        读的是"当前设备视图"（见 :func:`_visible_devices`），剔除两类被历史 Task 引用
        而删不掉的残留行：无 BDF 的旧形态行、以及同控制器换 BDF 后的旧 BDF 行
        （PCIe Switch 升级重枚举）。不清掉它们，计划会把同一张物理卡当成两台 / 取到
        旧 BDF，执行期一致性校验报 ``STALE_PLAN``。
        """
        with self._read_session() as session:
            rows = (
                session.execute(
                    select(DeviceRow)
                    .where(DeviceRow.host_id == host_id)
                    .order_by(DeviceRow.device_id)
                )
                .scalars()
                .all()
            )
            return [_device_from_row(row) for row in _visible_devices(list(rows))]

    def current_devices(self) -> list[Device]:
        """所有主机的**当前**设备视图（与 :meth:`devices_of` 同一过滤口径，一次查询）。

        供 GUI 预检 / 估算这类跨主机一次取回的路径使用 —— 直接读 :meth:`all_devices`
        会把残留行也算进台数，与最终计划的台数对不上。
        """
        with self._read_session() as session:
            rows = session.execute(
                select(DeviceRow).order_by(DeviceRow.host_id, DeviceRow.device_id)
            ).scalars()
            return [_device_from_row(row) for row in _visible_devices(list(rows))]

    def all_devices(self) -> list[Device]:
        """台账**全量**行（含历史残留，供报告 / 编排按 device_id 回查历史设备）。"""
        with self._read_session() as session:
            rows = session.execute(
                select(DeviceRow).order_by(DeviceRow.host_id, DeviceRow.device_id)
            ).scalars()
            return [_device_from_row(row) for row in rows]

    def clear_devices(self) -> int:
        """清空**未被历史 Task 引用**的设备台账行，返回删除条数。

        **为什么不整表 DELETE**：``upgrade_tasks.device_id`` 对 ``devices.device_id``
        建了外键（见 ORM），历史 Job/Task 靠它回显设备。直接 ``DELETE FROM devices``
        会撞 ``FOREIGN KEY constraint failed``。本方法只删"从没被刷写过"的扫描
        残留行——正是它们会泄漏进新计划；被 Task 引用的设备是历史证据，保留。

        **为什么需要**：:meth:`upsert_devices` 只增改不删，主机"上次可达、这次已拔卡
        或永久失联"时，库里的旧行会一直残留，并被生成计划当作当前设备读出。
        GUI 在**启动**与点**「清空」产品选择**时调用本方法，把台账清成干净起点。
        只动 ``devices`` 表：**不碰** Job / Plan / Task / 固件包等历史。
        """
        session = self._db.session()
        try:
            referenced = select(UpgradeTaskRow.device_id)
            stmt = delete(DeviceRow).where(DeviceRow.device_id.not_in(referenced))
            count = session.execute(stmt).rowcount or 0
            session.commit()
            return int(count)
        except Exception:
            session.rollback()
            raise

    # ==================================================================
    # 固件包
    # ==================================================================
    def upsert_firmware_packages(self, manifests: list[FirmwareManifest]) -> None:
        """Manifest 投影入库：**只存数据与能力，不存命令**（§9 D1）。"""
        if not manifests:
            return
        session = self._db.session()
        try:
            for manifest in manifests:
                row = session.get(FirmwarePackageRow, manifest.id)
                if row is None:
                    row = FirmwarePackageRow(firmware_id=manifest.id)
                    session.add(row)
                row.manifest_version = manifest.manifest_version
                row.vendor = manifest.vendor
                row.device_type = manifest.device_type.value
                row.adapter = manifest.adapter
                row.target_version = manifest.target_version
                row.firmware_file = manifest.firmware.file
                row.firmware_sha256 = manifest.firmware.sha256
                row.tool = manifest.upgrade.tool
                row.min_tool_version = manifest.upgrade.min_tool_version
                row.tool_sha256 = manifest.upgrade.tool_sha256
                row.rollback_supported = manifest.rollback.supported
                row.rollback_class = manifest.rollback.rollback_class.value
                row.rollback_version = manifest.rollback.version
                row.rollback_sha256 = manifest.rollback.sha256
                row.reboot_required = manifest.reboot_required
                row.risk_level = manifest.risk_level.value
                row.repo_hash = manifest.repo_hash
                row.identity_json = manifest.identity.model_dump_json()
            session.commit()
        except Exception:
            session.rollback()
            raise

    # ==================================================================
    # Job / Plan / Task
    # ==================================================================
    def save_job(self, job: UpgradeJob) -> None:
        session = self._db.session()
        try:
            row = session.get(UpgradeJobRow, job.job_id)
            if row is None:
                row = UpgradeJobRow(job_id=job.job_id)
                session.add(row)
            row.name = job.name
            row.created_at = job.created_at
            row.created_by = job.created_by
            row.controller_host = job.controller_host
            row.status = job.status.value
            row.concurrency = job.concurrency
            row.dry_run = job.dry_run
            row.plan_file = job.plan_file
            row.plan_snapshot_hash = job.plan_snapshot_hash
            row.plan_repo_hash = job.plan_repo_hash
            row.max_rollback_attempts = job.max_rollback_attempts
            row.host_reboot_after = job.host_reboot_after
            row.force_overrides_json = json.dumps(
                [item.model_dump(mode="json") for item in job.force_overrides],
                ensure_ascii=False,
            )
            row.host_ids_json = json.dumps(list(job.host_ids), ensure_ascii=False)
            session.commit()
        except Exception:
            session.rollback()
            raise

    def get_job(self, job_id: str) -> UpgradeJob | None:
        with self._read_session() as session:
            row = session.get(UpgradeJobRow, job_id)
            return _job_from_row(row) if row is not None else None

    def list_jobs(self, *, limit: int = 50) -> list[UpgradeJob]:
        with self._read_session() as session:
            rows = session.execute(
                select(UpgradeJobRow)
                .order_by(UpgradeJobRow.created_at.desc(), UpgradeJobRow.job_id.desc())
                .limit(limit)
            ).scalars()
            return [_job_from_row(row) for row in rows]

    def existing_job_ids(self, *, limit: int = 500) -> list[str]:
        """供 Job ID 冲突进位使用。

        排序键必须含 ``job_id``：同一秒内批量创建时 ``created_at`` 完全相同，
        仅按时间排序结果不稳定，会让"保留最近 N 个 Job"（§12）圈到任意一批。
        ``job_id`` 尾部的序号与之同向，故 ``job_id DESC`` 即"新→旧"。
        """
        with self._read_session() as session:
            rows = session.execute(
                select(UpgradeJobRow.job_id)
                .order_by(UpgradeJobRow.created_at.desc(), UpgradeJobRow.job_id.desc())
                .limit(limit)
            ).scalars()
            return list(rows)

    def clear_jobs(self) -> list[str]:
        """清空全部 Job 历史（``upgrade_jobs`` 及其级联子表），返回被删的 ``job_id`` 列表。

        **为什么返回 job_id**：GUI 需要据此删掉 ``logs/<job_id>`` 与 ``reports/<job_id>``
        两个产物目录 —— 库里的行删了，磁盘上的目录不会自己消失，留着就是孤儿。
        返回删除**前**采集的 ID，让调用方拿到准确的清理清单（而不是再去扫目录，
        那会把从没入库的临时目录也误删）。

        **删除顺序**（外键约束决定，不可颠倒）：
        ``task_events`` → ``upgrade_tasks`` → ``upgrade_plans`` → ``upgrade_jobs``。
        ``task_events`` 通过复合外键挂在 ``upgrade_tasks(job_id, device_id)``，必须先删；
        ``upgrade_tasks`` / ``upgrade_plans`` 都对 ``upgrade_jobs.job_id`` 建外键。

        **不碰** ``hosts`` / ``devices`` / ``firmware_packages``：那些是台账与仓库投影，
        与"这轮刷了哪些 Job"是两回事。删了 Task 会让此前被 ``clear_devices``
        视为"历史证据"而保留的设备行变成可清理 —— 但清理台账是另一个动作，
        本方法不越权替用户做。

        **调用方责任**：有 Job 正在执行时不得调用（会与写事务争锁、并让执行器
        往已删除的 Task 上追加事件）。GUI 入口负责这道前置检查（§设备锁安全）。
        """
        session = self._db.session()
        try:
            deleted_ids = list(session.execute(select(UpgradeJobRow.job_id)).scalars())
            session.execute(delete(TaskEventRow))
            session.execute(delete(UpgradeTaskRow))
            session.execute(delete(UpgradePlanRow))
            session.execute(delete(UpgradeJobRow))
            session.commit()
            return deleted_ids
        except Exception:
            session.rollback()
            raise

    def save_plan(self, job_id: str, document: UpgradePlanDocument) -> None:
        """计划元数据入库（``snapshot_hash`` / ``repo_hash`` / scope / summary），供审计与一致性校验。

        既有行按 ``(job_id, host_id, device_id)`` **批量预取**：几张卡的计划就是几次
        逐行 SELECT，一次问全之后逐行映射逻辑不变。
        """
        session = self._db.session()
        try:
            scope_json = document.scope.model_dump_json()
            summary_json = document.summary.model_dump_json()
            # **批量预取**：原来每条计划行一条 SELECT，几百台设备的计划就是几百次
            # 往返（全在同一个写入事务里）；一张计划的 (host, device) 键一次问全。
            keys = {(entry.host_id, entry.device_id) for entry in document.plans}
            existing: dict[tuple[str, str], UpgradePlanRow] = {}
            if keys:
                rows = (
                    session.execute(
                        select(UpgradePlanRow).where(
                            UpgradePlanRow.job_id == job_id,
                            tuple_(UpgradePlanRow.host_id, UpgradePlanRow.device_id).in_(
                                list(keys)
                            ),
                        )
                    )
                    .scalars()
                    .all()
                )
                existing = {(row.host_id, row.device_id): row for row in rows}
            for entry in document.plans:
                row = existing.get((entry.host_id, entry.device_id))
                if row is None:
                    row = UpgradePlanRow(
                        job_id=job_id, host_id=entry.host_id, device_id=entry.device_id
                    )
                    session.add(row)
                row.plan_version = document.plan_version
                row.generated_at = document.generated_at
                row.generator = document.generator
                row.firmware_repo_hash = document.firmware_repo_hash
                row.snapshot_hash = document.snapshot_hash
                row.scope_json = scope_json
                row.summary_json = summary_json
                row.action = entry.action.value
                row.reason = entry.reason.value if entry.reason else None
                row.rollback_path = entry.rollback_path.value
                row.order_hint = entry.order_hint
            session.commit()
        except Exception:
            session.rollback()
            raise

    def _upsert_task_row(self, session: Session, task: UpgradeTask) -> None:
        """把 Task 映射进**给定** Session（不 commit）：两条写路径复用同一份列映射。"""
        row = session.get(UpgradeTaskRow, (task.job_id, task.device_id))
        if row is None:
            row = UpgradeTaskRow(job_id=task.job_id, device_id=task.device_id)
            session.add(row)
        for column, value in _task_columns(task).items():
            setattr(row, column, value)

    def save_task(self, task: UpgradeTask) -> None:
        session = self._db.session()
        try:
            self._upsert_task_row(session, task)
            session.commit()
        except OperationalError as exc:
            session.rollback()
            if not is_db_locked(exc):
                raise
            # 锁超时是暂态（见 append_event 内注释）：一次 commit 就一个动作，原地重试一次。
            self._upsert_task_row(session, task)
            session.commit()
        except Exception:
            session.rollback()
            raise

    def save_task_with_event(self, task: UpgradeTask, event: TaskEvent) -> int:
        """**单事务**写入 Task 行与一条事件，返回 ``event_id``（缺陷 1 / P1）。

        ``save_task`` 与 ``append_event`` 各是一次独立 ``commit``：两次之间崩溃（或第二次
        因撞号异常穿透）会留下"状态前进了、事件却缺失"的半条记录。而 §15.1 的崩溃恢复
        以**事件为锚**，据半条记录会得出错误结论 —— 例如把一个已推进的 Task 当成没发生过。

        本方法把 Task 行的 upsert 与事件的 insert 放进**同一个 Session / 同一个事务**，
        一次 ``commit`` 落库；任一步失败一起 ``rollback``。语义与原两步完全一致：

        * 事件载荷由调用方按**落库后的 Task** 组装（如 ``StateManager`` 的
          ``advanced`` / ``resolved``），``seq`` / ``timestamp`` 等字段不动；
        * 事件撞 ``(task_id, seq)`` 唯一约束时按 :meth:`append_event` 的口径**重新取号
          重试**（重试时 Task 行一起重写，仍是一次提交）；其余 ``IntegrityError`` 重试
          耗尽后原样抛出。

        :meth:`append_event` 保留给"只记事件、不推进状态"的调用点（如人工取消补留痕）。
        """
        last_error: Exception | None = None
        for attempt in range(_EVENT_SEQ_RETRIES + 1):
            current_event = event if attempt == 0 else self._retryable_events([event])[0]
            session = self._db.session()
            try:
                self._upsert_task_row(session, task)
                # 先 flush Task 行：事件对 ``(job_id, device_id)`` 建了复合外键，
                # 同事务内"新 Task + 新事件"若先插事件会直接撞 FOREIGN KEY。
                session.flush()
                row = TaskEventRow(**_event_columns(current_event))
                session.add(row)
                session.commit()
                self._note_seq_used(current_event.task_id, int(row.seq))
                return int(row.event_id)
            except IntegrityError as exc:
                session.rollback()
                last_error = exc
            except OperationalError as exc:
                session.rollback()
                if not is_db_locked(exc):
                    raise
                # 锁超时是暂态（大盘口径见 :mod:`.write_aids`），共用同一重试预算。
                # Task 行已随本事务 flush → 一起回滚，不会留半条。
                last_error = exc
            except Exception:
                session.rollback()
                raise
        if last_error is not None:
            raise last_error
        return 0  # pragma: no cover - 循环至少执行一次

    def tasks_of_job(self, job_id: str) -> list[UpgradeTask]:
        with self._read_session() as session:
            rows = session.execute(
                select(UpgradeTaskRow)
                .where(UpgradeTaskRow.job_id == job_id)
                .order_by(UpgradeTaskRow.order_hint, UpgradeTaskRow.task_id)
            ).scalars()
            return [_task_from_row(row) for row in rows]

    def verified_models(self) -> set[tuple[str, str, str]]:
        """从执行历史派生「真机刷成功过」的 ``(device_type, vendor, model)``。

        判定口径：只要存在**一条**真实执行（所属 Job ``dry_run`` 为假）且
        ``final_state == 'SUCCESS'`` 的 Task，就把该设备上报的 ``(device_type, vendor, model)``
        记为已验证。``dry_run`` 不算 —— 它不连目标机、不产生真实验证。

        粒度到**具体型号**（而非 ``(adapter, device_type)`` 家族）：体检据此把同一家族里
        真刷过的型号（如 ``9500-8i``）与只是同族但从未动过的型号（如 ``9500-16i``）分开 ——
        家族级判据会让前者“传染”后者。型号字符串由 :meth:`ProductModel.matches_model` 与
        产品表做归一包含匹配（容忍硬件上报的 ``HBA `` / ``I`` 等前后缀）。
        """
        with self._read_session() as session:
            rows = session.execute(
                select(DeviceRow.device_type, DeviceRow.vendor, DeviceRow.model)
                .join(UpgradeTaskRow, UpgradeTaskRow.device_id == DeviceRow.device_id)
                .join(UpgradeJobRow, UpgradeJobRow.job_id == UpgradeTaskRow.job_id)
                .where(
                    UpgradeTaskRow.final_state == "SUCCESS",
                    UpgradeJobRow.dry_run.is_(False),
                    DeviceRow.model.isnot(None),
                )
                .distinct()
            ).all()
            return {
                (
                    (device_type or "").strip().lower(),
                    (vendor or "").strip(),
                    str(model).strip(),
                )
                for device_type, vendor, model in rows
                if model and str(model).strip()
            }

    def count_devices(self) -> int:
        """设备表行数（聚合 ``COUNT``；全量行走 :meth:`all_devices`）。"""
        with self._read_session() as session:
            return int(session.execute(select(func.count()).select_from(DeviceRow)).scalar_one())

    def get_task(self, job_id: str, task_id: str) -> UpgradeTask | None:
        """按 ``(job_id, task_id)`` 取 Task；**多行时取"最近开始"的那一条**（缺陷 2 / P1）。

        **``(job_id, task_id)`` 不唯一** —— ``upgrade_tasks`` 的主键与唯一约束都是
        ``(job_id, device_id)``（§13.2：Task 按设备建，``task_id`` 只是个展示用序号），
        同一 Job 内两台设备可以拿到同一个 ``TASK-001``（本库实测：
        ``JOB-20260924T065757`` 里 srv-001 与 srv-003 各有一行 ``TASK-001``）。旧实现用
        ``scalar_one_or_none()``，多行时抛 :class:`~sqlalchemy.exc.MultipleResultsFound`；
        :meth:`~firmware_manager.core.executor.runner.TaskRunner._settle_crash` 会因此退回
        内存态，崩溃收口可能拿不到库里的真实进度 —— 这里改成**确定性选择**，口径写死为：

        1. ``started_at`` 最新（NULL 视为最旧 —— SQLite 的 ``DESC`` 天然把 NULL 排最后）；
        2. ``started_at`` 相同（含同为 NULL）时按 ``device_id`` 升序 —— ``device_id`` 是
           主键的一部分，故这是一个**全序**：同库同参永远返回同一条，不再抛多结果异常。

        ``upgrade_tasks`` 上**没有** ``seq`` 列（``seq`` 属于 ``task_events``），所以口径以
        ``started_at`` 为主、不再为"事件最新"多引一次 join。需要精确定位某一台设备时仍应
        优先用 :meth:`get_task_by_device`（``(job_id, device_id)`` 才是真主键，无歧义）。
        """
        with self._read_session() as session:
            stmt = (
                select(UpgradeTaskRow)
                .where(
                    UpgradeTaskRow.job_id == job_id,
                    UpgradeTaskRow.task_id == task_id,
                )
                .order_by(
                    UpgradeTaskRow.started_at.desc(),
                    UpgradeTaskRow.device_id.asc(),
                )
                .limit(1)
            )
            row = session.execute(stmt).scalar_one_or_none()
            return _task_from_row(row) if row is not None else None

    def get_task_by_device(self, job_id: str, device_id: str) -> UpgradeTask | None:
        """按 ``(job_id, device_id)`` 取单条 Task —— 这是 ``upgrade_tasks`` 的**真主键**。

        ``(job_id, device_id)`` 是主键 + 唯一约束（见 ``orm.UpgradeTaskRow``），所以这里
        ``scalar_one_or_none()`` 是安全的：要么一条，要么没有，
        不存在 :meth:`get_task` 那种多行歧义，返回值语义与它保持一致（单条或 ``None``）。
        需要"这张卡在本 Job 里的那条 Task"时用本方法；只有界面传进来的 ``task_id`` 时才
        被迫用 :meth:`get_task`（多行时按上面的确定性口径取一条）。
        """
        with self._read_session() as session:
            row = session.execute(
                select(UpgradeTaskRow).where(
                    UpgradeTaskRow.job_id == job_id,
                    UpgradeTaskRow.device_id == device_id,
                )
            ).scalar_one_or_none()
            return _task_from_row(row) if row is not None else None

    # ==================================================================
    # 事件
    # ==================================================================
    def next_seq(self, task_id: str) -> int:
        """下一个可用 ``seq``（§23；水位缓存口径见 :mod:`.write_aids`）。"""
        return self._seq.next_seq(task_id)

    def _note_seq_used(self, task_id: str, seq: int) -> None:
        """把已成功落库的 seq 回灌水位（见 :meth:`SeqWatermark.note_used`）。"""
        self._seq.note_used(task_id, seq)

    def append_event(self, event: TaskEvent) -> int:
        """写入事件；``(task_id, seq)`` 撞唯一约束时**重新取号重试**，不穿透报错。

        **为什么必须在这里自愈**（2026-10-03 真实现场）：多主机并行时，各线程先经
        ``StateManager.next_seq``（= ``last_event(task_id)`` 读库）算号、再提交，
        "算"与"写"是两步 —— ``task_id`` 只在 Job 内唯一（``TASK-001`` 跨 Job 复用），
        两台主机同时为首条事件取到同一个 ``seq`` 并非小概率。旧实现让
        ``IntegrityError`` 直接穿透：``save_task`` 与 ``append_event`` 是两次独立提交，
        于是留下"Task 状态前进了、事件却没了"的漏记；异常再穿透线程池，还会留下
        永不闭环的孤儿 Task 并永久阻断该设备。

        SQLite 的写锁把各次 commit 串行化：失败方回滚后重读 ``MAX(seq)`` 一定能看到
        竞争方刚落库的行，因此"撞号 → 重取号 → 重试"即可收敛。非 ``seq`` 冲突的
        ``IntegrityError``（如外键缺失）重取号无意义，会原样穿透。

        状态推进已改走 :meth:`save_task_with_event`（Task 与事件单事务，缺陷 1）；本方法
        保留给"只记事件、不推进状态"的调用点（如人工取消补留痕）。
        """
        last_error: Exception | None = None
        for attempt in range(_EVENT_SEQ_RETRIES + 1):
            current = event if attempt == 0 else self._retryable_events([event])[0]
            session = self._db.session()
            try:
                row = TaskEventRow(**_event_columns(current))
                session.add(row)
                session.commit()
                self._note_seq_used(current.task_id, int(row.seq))
                return int(row.event_id)
            except IntegrityError as exc:
                session.rollback()
                last_error = exc
            except OperationalError as exc:
                session.rollback()
                if not is_db_locked(exc):
                    raise
                # 锁超时是暂态，与撞号共用同一重试预算（见 docstring）。
                last_error = exc
            except Exception:
                session.rollback()
                raise
        if last_error is not None:
            raise last_error
        return 0  # pragma: no cover - 循环至少执行一次

    def append_events(self, events: list[TaskEvent]) -> list[int]:
        """批量提交（§23 降低锁竞争）；同样带 ``(task_id, seq)`` 撞号重试（见 :meth:`append_event`）。"""
        if not events:
            return []
        last_error: Exception | None = None
        for attempt in range(_EVENT_SEQ_RETRIES + 1):
            batch = events if attempt == 0 else self._retryable_events(events)
            session = self._db.session()
            try:
                rows = [TaskEventRow(**_event_columns(event)) for event in batch]
                session.add_all(rows)
                session.commit()
                for row in rows:
                    self._note_seq_used(row.task_id, int(row.seq))
                return [int(row.event_id) for row in rows]
            except IntegrityError as exc:
                session.rollback()
                last_error = exc
            except OperationalError as exc:
                session.rollback()
                if not is_db_locked(exc):
                    raise
                # 锁超时是暂态（大盘口径见 :mod:`.write_aids`），共用同一重试预算。
                last_error = exc
            except Exception:
                session.rollback()
                raise
        if last_error is not None:
            raise last_error
        return []  # pragma: no cover - 循环至少执行一次

    def _retryable_events(self, events: list[TaskEvent]) -> list[TaskEvent]:
        """为撞号重试重新取号：按 ``task_id`` 分组，在各链 ``MAX(seq)`` 之后顺序递增。

        重取号必须读**库**（``last_event`` 走当前线程 Session 查 ``MAX(seq)``），
        不能只在内存里 +1 —— 竞争方刚落库的号只有读库才看得见。
        """
        rebuilt: list[TaskEvent] = []
        next_seq: dict[str, int] = {}
        for event in events:
            if event.task_id not in next_seq:
                last = self.last_event(event.task_id)
                next_seq[event.task_id] = (last.seq + 1) if last is not None else 1
            seq = next_seq[event.task_id]
            next_seq[event.task_id] = seq + 1
            rebuilt.append(event.model_copy(update={"seq": seq}))
        return rebuilt

    def events_of(self, task_id: str, *, job_id: str = "") -> list[TaskEvent]:
        """按 ``seq`` 升序返回（断点恢复判序）。

        ``job_id`` 一旦给出即参与过滤（见 :meth:`last_event` 关于 ``task_id``
        不全局唯一的说明）：不给则保持历史行为（跨 Job 汇总）。
        """
        with self._read_session() as session:
            stmt = select(TaskEventRow).where(TaskEventRow.task_id == task_id)
            if job_id:
                stmt = stmt.where(TaskEventRow.job_id == job_id)
            rows = session.execute(stmt.order_by(TaskEventRow.seq)).scalars()
            return [_event_from_row(row) for row in rows]

    def last_event(
        self, task_id: str, *, job_id: str = "", device_id: str = ""
    ) -> TaskEvent | None:
        """最后**一条事件**（时间序上的末尾）。

        **``task_id`` 不是全局唯一**：它形如 ``TASK-001``，按 §13.2 只在 Job 内
        编号，而同一 Job 内两台设备还可能共用同一个 ``TASK-001``（``seq`` 正是因而已
        跨 Job 连续递增）。因此不加过滤时，“本 Task 最后一条事件”实际是
        “全库所有同名 Task 里最新的一条”—— 一个 2026-09-24 的残迹会因此看起来
        “刚刚还在活动”（实测：``TASK-001`` 名下有 989 条事件、横跨约 50 个 Job）。
        需要“本设备自己”的时间戳时，把 ``job_id`` 与 ``device_id`` 一起传上
        （``task_events`` 里两列都有，而设备才是事件真正的主人）。
        """
        with self._read_session() as session:
            stmt = select(TaskEventRow).where(TaskEventRow.task_id == task_id)
            if job_id:
                stmt = stmt.where(TaskEventRow.job_id == job_id)
            if device_id:
                stmt = stmt.where(TaskEventRow.device_id == device_id)
            row = session.execute(
                stmt.order_by(TaskEventRow.seq.desc()).limit(1)
            ).scalar_one_or_none()
            return _event_from_row(row) if row is not None else None

    # ==================================================================
    # 冲突检查（§17.1 "冲突任务"，硬阻断 TASK_CONFLICT）
    # ==================================================================
    def conflicting_tasks(
        self,
        device_ids: list[str],
        *,
        host_id: str = "",
        pci_address: str = "",
    ) -> list[UpgradeTask]:
        """本地 SQLite 视角的运行中 Task；跨主控冲突由目标机设备锁兜底（§16.1）。

        **认"同一张卡"以物理槽位为主、名字为辅**（``pci_address`` 优先，``device_id``
        兜底）。理由与 :meth:`upsert_devices` 同源：``device_id`` 是按
        ``BDF → serial → board_id`` **派生的展示名**，同一张卡从"计划绑定"与
        "实时发现"两条路径会拿到两个名字（``d-0000_81_00_0`` 与
        ``d-0000_81_00_0-P020100300000142``），而 Task 行里存的是计划期那个名字。
        只比名字时，冲突能不能查出来取决于调用点当下握的是哪一个名字 ——
        真机症状是"同一张卡、同一份库，有时被残任务阻断、有时一路放行"。
        ``pci_address`` 是槽位，两条路径同源，故当主锚点；``device_id`` 保留给
        槽位为空的历史行。

        **``serial`` 故意不参与匹配**：一块 HBA/RAID 卡的两个 PCI 功能常共享同一
        序列号（本库实测 ``0000:81:00.0`` 与 ``0000:81:00.1`` 同为
        ``P020100300000142``），按序列号认卡会把两张卡算成一张，互相永久阻断。

        ``host_id`` 一旦给出即参与过滤：不同服务器上的同一个 BDF 不是同一张卡。
        """
        if not device_ids and not pci_address:
            return []
        with self._read_session() as session:
            # 未闭环行取回后在 Python 侧比锚点：该集合恒为个位数（Task 一收尾就离开），
            # 而在 SQL 里再实现一套大小写/空白归一容易与 ``_norm`` 漂移。
            rows = session.execute(
                select(UpgradeTaskRow).where(
                    UpgradeTaskRow.final_state.is_(None),
                    UpgradeTaskRow.state.in_(sorted(_RUNNING_STATE_VALUES)),
                )
            ).scalars()
            names = {_norm(item) for item in device_ids if item}
            slot = _norm(pci_address)
            result: list[UpgradeTask] = []
            for row in rows:
                if host_id and row.host_id != host_id:
                    continue
                hit = (slot and _norm(row.pci_address) == slot) or (
                    _norm(row.device_id) in names if names else False
                )
                if hit:
                    result.append(_task_from_row(row))
            return result

    def running_tasks(self) -> list[UpgradeTask]:
        """所有未达终态的 Task（崩溃恢复扫描用，§15.2）。"""
        with self._read_session() as session:
            rows = session.execute(
                select(UpgradeTaskRow).where(UpgradeTaskRow.final_state.is_(None))
            ).scalars()
            return [_task_from_row(row) for row in rows]

    def device_ids_in_job(self, job_id: str) -> list[str]:
        """Job 内曾涉及的 ``device_id``（保留策略的"回滚固件仍被引用"判定）。"""
        with self._read_session() as session:
            rows = session.execute(
                select(UpgradeTaskRow.device_id).where(UpgradeTaskRow.job_id == job_id)
            ).scalars()
            return sorted(set(rows))

    # ==================================================================
    # 运维辅助
    # ==================================================================
    def ensure_schema(self) -> None:
        self._db.create_all()

    def vacuum(self) -> None:
        """归档清理后回收空间（§12 保留策略执行尾部）。"""
        from sqlalchemy import text

        with self._db.engine.connect() as connection:
            connection.execute(text("VACUUM"))
            connection.commit()


# ======================================================================
# 行 ↔ 模型映射
# ======================================================================


def _device_columns(device: Device) -> dict[str, Any]:
    return {
        "host_id": device.host_id,
        "device_type": device.device_type.value,
        "vendor": device.vendor,
        "model": device.model,
        "serial": device.serial,
        "pci_address": device.pci_address,
        "pci_vendor_id": device.pci_vendor_id,
        "pci_device_id": device.pci_device_id,
        "subsystem_vendor_id": device.subsystem_vendor_id,
        "subsystem_device_id": device.subsystem_device_id,
        "board_id": device.board_id,
        "psid": device.psid,
        "slot": device.slot,
        "controller_mode": device.controller_mode.value,
        "is_boot_device": device.is_boot_device,
        "controller_index_raw": device.controller_index_raw,
        "firmware_version": device.firmware_version,
        "firmware_version_canonical": device.firmware_version_canonical,
        "cpld_version": device.cpld_version,
        "backup_bank_version": device.backup_bank_version,
        "driver_version": device.driver_version,
        "health": device.health.value,
        "adapter": device.adapter,
    }


def _device_from_row(row: DeviceRow) -> Device:
    return Device(
        device_id=row.device_id,
        host_id=row.host_id,
        device_type=row.device_type,
        vendor=row.vendor,
        model=row.model,
        serial=row.serial,
        pci_address=row.pci_address,
        pci_vendor_id=row.pci_vendor_id,
        pci_device_id=row.pci_device_id,
        subsystem_vendor_id=row.subsystem_vendor_id,
        subsystem_device_id=row.subsystem_device_id,
        board_id=row.board_id,
        psid=row.psid,
        slot=row.slot,
        controller_mode=row.controller_mode,
        is_boot_device=row.is_boot_device,
        controller_index_raw=row.controller_index_raw,
        firmware_version=row.firmware_version,
        firmware_version_canonical=row.firmware_version_canonical,
        cpld_version=row.cpld_version,
        backup_bank_version=row.backup_bank_version,
        driver_version=row.driver_version,
        health=row.health,
        adapter=row.adapter,
    )


def _job_from_row(row: UpgradeJobRow) -> UpgradeJob:
    overrides: list[ForceOverride] = []
    if row.force_overrides_json:
        try:
            overrides = [
                ForceOverride.model_validate(item) for item in json.loads(row.force_overrides_json)
            ]
        except (ValueError, TypeError):
            overrides = []
    return UpgradeJob(
        job_id=row.job_id,
        name=row.name,
        created_at=_utc(row.created_at),
        created_by=row.created_by,
        controller_host=row.controller_host,
        status=row.status,
        concurrency=row.concurrency,
        dry_run=row.dry_run,
        plan_file=row.plan_file,
        plan_snapshot_hash=row.plan_snapshot_hash,
        plan_repo_hash=row.plan_repo_hash,
        force_overrides=tuple(overrides),
        max_rollback_attempts=row.max_rollback_attempts,
        host_reboot_after=bool(row.host_reboot_after),
        host_ids=tuple(_json_list(row.host_ids_json)),
    )


def _dump_card_members(members: tuple[CardMember, ...]) -> str | None:
    """同卡成员 → JSON 列；空元组存 ``NULL``（与老数据、单控制器卡同形）。"""
    if not members:
        return None
    return json.dumps(
        [member.model_dump(mode="json") for member in members],
        ensure_ascii=False,
    )


def _load_card_members(raw: str | None) -> tuple[CardMember, ...]:
    """JSON 列 → 同卡成员；缺失或损坏一律退化为空元组。

    **刻意不抛异常**：这份清单只是"多校验一层"的元数据。损坏时退化为"只校验自己"
    （与老计划、单控制器卡同行为），不该让整条 Task 读不出来 —— 那会让断点恢复
    直接失败，现场只看到"任务打不开"，比少一层校验糟糕得多。单条成员损坏时
    跳过该条，同样是为了不让一条脏数据拖垮整张卡。
    """
    if not raw:
        return ()
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(payload, list):
        return ()
    members: list[CardMember] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            members.append(CardMember(**item))
        except ValueError:
            continue
    return tuple(members)


def _dump_components(components: tuple[TaskComponent, ...]) -> str | None:
    """逐组件快照与进度 → JSON 列；空元组存 ``NULL``（与历史行同形）。"""
    if not components:
        return None
    return json.dumps(
        [item.model_dump(mode="json") for item in components],
        ensure_ascii=False,
    )


def _load_components(row: UpgradeTaskRow) -> tuple[TaskComponent, ...]:
    """JSON 列 → 逐组件列表；**历史行**回落到旧列。

    2026-10-15 之前建的库没有这一列（补列后为 NULL），组件信息只在旧列里。此时回落成
    1 元素列表 —— 这是**已证实的兼容边界，不是第二个真源**：写入路径只有
    ``components_json`` 一处，旧列自本次改动起不再被写，它们承载的是历史事实。
    不回落的话，本次改动之前跑过的 Job 再出报告就会丢掉「目标版本」，
    那等于对历史数据做静默改写。

    旧列里没有 ``component`` 列（当年只可能是固件），故历史行恒为 ``Component.FIRMWARE``。
    """
    raw = getattr(row, "components_json", None)
    if raw:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, list):
            loaded: list[TaskComponent] = []
            for item in payload:
                if not isinstance(item, dict):
                    continue
                try:
                    loaded.append(TaskComponent(**item))
                except ValueError:
                    continue
            if loaded:
                return tuple(loaded)
    if not row.firmware_id and not row.target_version:
        return ()
    return (
        TaskComponent(
            component=Component.FIRMWARE,
            current_version=row.current_version,
            original_version=row.original_version,
            target_version=row.target_version,
            manifest_id=row.firmware_id,
            image_sha256=row.firmware_sha256,
        ),
    )


def _task_columns(task: UpgradeTask) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "host_id": task.host_id,
        "state": task.state.value,
        "result": task.result.value if task.result else None,
        "rollback_result": task.rollback_result.value,
        "final_state": task.final_state.value if task.final_state else None,
        "pci_address": task.pci_address,
        "serial": task.serial,
        "controller_alias": task.controller_alias,
        "controller_mode": task.controller_mode.value,
        "card_members_json": _dump_card_members(task.card_members),
        "is_boot_device": task.is_boot_device,
        "components_json": _dump_components(task.components),
        "adapter": task.adapter,
        "tool_version": task.tool_version,
        "reboot_required": task.reboot_required,
        "rollback_class": task.rollback_class.value,
        "rollback_path": task.rollback_path.value,
        "rollback_version": task.rollback_version,
        "rollback_artifact": task.rollback_artifact,
        "backup_path": task.backup_path,
        "upgrade_attempt": task.upgrade_attempt,
        "rollback_attempt": task.rollback_attempt,
        "rollback_attempt_manual": task.rollback_attempt_manual,
        "flash_boundary_crossed": task.flash_boundary_crossed,
        "forced": task.forced,
        "force_reason": task.force_reason,
        "forced_by": task.forced_by,
        "operator": task.operator,
        "order_hint": task.order_hint,
        "risk_level": task.risk_level.value,
        "started_at": task.started_at,
        "finished_at": task.finished_at,
        "error_code": task.error_code.value if task.error_code else None,
        "error_message": task.error_message,
    }


def _task_from_row(row: UpgradeTaskRow) -> UpgradeTask:
    return UpgradeTask(
        task_id=row.task_id,
        job_id=row.job_id,
        host_id=row.host_id,
        device_id=row.device_id,
        state=row.state,
        result=row.result,
        rollback_result=row.rollback_result,
        final_state=row.final_state,
        pci_address=row.pci_address,
        serial=row.serial,
        controller_alias=row.controller_alias,
        controller_mode=row.controller_mode,
        card_members=_load_card_members(row.card_members_json),
        is_boot_device=row.is_boot_device,
        components=_load_components(row),
        adapter=row.adapter,
        tool_version=row.tool_version,
        reboot_required=row.reboot_required,
        rollback_class=row.rollback_class,
        rollback_path=row.rollback_path,
        rollback_version=row.rollback_version,
        rollback_artifact=row.rollback_artifact,
        backup_path=row.backup_path,
        upgrade_attempt=row.upgrade_attempt,
        rollback_attempt=row.rollback_attempt,
        rollback_attempt_manual=row.rollback_attempt_manual,
        flash_boundary_crossed=row.flash_boundary_crossed,
        forced=row.forced,
        force_reason=row.force_reason,
        forced_by=row.forced_by,
        operator=row.operator,
        order_hint=row.order_hint,
        risk_level=row.risk_level,
        started_at=_utc(row.started_at),
        finished_at=_utc(row.finished_at),
        error_code=row.error_code,
        error_message=row.error_message,
    )


def _event_columns(event: TaskEvent) -> dict[str, Any]:
    return {
        "task_id": event.task_id,
        "job_id": event.job_id,
        "host_id": event.host_id,
        "device_id": event.device_id,
        "seq": event.seq,
        "name": event.name.value,
        "state": event.state.value,
        "stage": event.stage.value if event.stage else None,
        "timestamp": event.timestamp,
        "attempt": event.attempt,
        "rollback_attempt": event.rollback_attempt,
        "flash_boundary_crossed": event.flash_boundary_crossed,
        "error_code": event.error_code.value if event.error_code else None,
        "message": event.message,
        "command": event.command,
        "return_code": event.return_code,
        "stdout": event.stdout,
        "stderr": event.stderr,
    }


def _event_from_row(row: TaskEventRow) -> TaskEvent:
    return TaskEvent(
        task_id=row.task_id,
        job_id=row.job_id,
        host_id=row.host_id,
        device_id=row.device_id,
        seq=row.seq,
        name=row.name,
        state=row.state,
        stage=row.stage,
        timestamp=_utc(row.timestamp),
        attempt=row.attempt,
        rollback_attempt=row.rollback_attempt,
        flash_boundary_crossed=row.flash_boundary_crossed,
        error_code=row.error_code,
        message=row.message or "",
        command=row.command,
        return_code=row.return_code,
        stdout=row.stdout,
        stderr=row.stderr,
    )
