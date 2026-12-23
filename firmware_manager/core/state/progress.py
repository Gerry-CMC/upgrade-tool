"""``ProgressWriter`` —— 可观测性快照（PRD §23 / §29 R50）。

SQLite 是真相源，但 GUI / ``job show`` 轮询**不应高频读库**（与并行写争锁）。
State Manager 在每次状态转移时**原子写**（先写 ``.tmp`` 再 ``os.replace``，避免读到半截文件）
两层进度快照：

* 设备级 ``logs/<job_id>/<host_id>/<device_id>/progress.json``
* Job 级   ``logs/<job_id>/progress.json``

字段：``state、stage_started_at、attempt、rollback_attempt、error_code、eta_hint``，
外加**待人工处置清单**（附 BDF、错误码），使运维无需回查日志即可着手处置（§29 干预入口）。
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

from ...atomic_io import atomic_write_text
from ...constants import (
    CRITICAL_ERROR_CODES,
    MANUAL_INTERVENTION_FINAL_STATES,
    ErrorCode,
    FinalState,
    TaskFsmState,
)
from ...core.models.base import UtcDatetime
from ...errors import FwManagerError
from ...paths import Layout
from ..models.task import component_versions_text

__all__ = [
    "ManualActionItem",
    "ProgressSnapshot",
    "ProgressWriter",
    "manual_items_of_tasks",
    "needs_manual_intervention",
    "next_command_for",
]

#: 快照写入格式版本：GUI / `job show` 据此判断能否解析（不兼容即降级读库）。
SNAPSHOT_SCHEMA_VERSION: Final[int] = 1

#: 待人工处置的状态 / 错误码 —— **从 :mod:`~firmware_manager.constants` 派生**，
#: 不在此另立一份（2026-10-03 修复）。
#:
#: 此前这里是两套独立写死的集合（``_MANUAL_FINAL_STATES`` 含 ``FAILED``、
#: 而 ``constants.MANUAL_INTERVENTION_FINAL_STATES`` 不含），于是同一个语义有两个答案：
#: GUI Dashboard 说"待人工处置 1 台"，报告「风险项」说"0 项"。
#: 现在数据源只有 ``constants`` 一处，这里只是转成字符串形态（快照里的裸串比较更快）。
_MANUAL_FINAL_STATES: Final[frozenset[str]] = frozenset(
    state.value for state in MANUAL_INTERVENTION_FINAL_STATES
)

#: 这些错误码即使最终态"看起来正常"也必须人工复核（§20 的语义是"一跳信息"）。
_MANUAL_ERROR_CODES: Final[frozenset[str]] = frozenset(code.value for code in CRITICAL_ERROR_CODES)

#: 错误码 → 建议的运维下一步命令模板（``{}`` 为 device_id 占位）。
#:
#: ⚠️ **只允许填 CLI 真实注册过的命令**（``cleanup`` / ``distribute`` / ``job`` /
#: ``plan`` / ``report`` / ``scan`` / ``upgrade``）。2026-10-03 修复：此前这里写的是
#: ``fwmanager verify --job … --device …``，而**根本没有 ``verify`` 这个命令** ——
#: 现场照着敲只会得到 ``No such command 'verify'``，所谓"一跳信息"反而成了一次误导。
#: ``tests/test_manual_scope_and_failure_report.py`` 用 click 的命令表钉住了这件事，
#: 以后往这里加模板时，命令不存在会直接红。
#:
#: 为什么不给 ``scan`` / ``upgrade``：它们需要 ``-i`` / ``--plan`` 等额外参数，
#: 而本函数的入参只有 ``job_id`` / ``device_id`` —— 拼出一条缺参数的"建议命令"
#: 等于把错误推迟到现场。物理层排查（带外、现场确认设备）不是命令能表达的，
#: 它写在报告与 CLI 失败详情段的「处置建议」里。
_NEXT_COMMAND_TEMPLATE: Final[dict[str, str]] = {
    # 回滚功能已停用（2026-09-29）：原 `fwmanager rollback` 三条模板随命令一并移除。
    "DEVICE_LOST": "fwmanager job show --job {job_id}",
    "HOST_UNREACHABLE": "fwmanager job show --job {job_id}",
    "CONFIG_DRIFT": "fwmanager job show --job {job_id}",
}

#: 通用兜底命令（错误码未登记时）。
_DEFAULT_NEXT_COMMAND: Final[str] = "fwmanager job show --job {job_id}"


def _plain(value: object) -> str | None:
    """枚举取 ``value``、``None`` 保持 ``None``、其余取 ``str``（判定与展示共用）。"""
    if value is None:
        return None
    enum_value = getattr(value, "value", None)
    return str(enum_value) if enum_value is not None else str(value)


def next_command_for(job_id: str, device_id: str, error_code: object = None) -> str:
    """错误码 → 建议的运维下一步命令（§29「一跳信息」；未登记错误码给通用兜底）。

    GUI 在执行期（只拿得到内存里的行）也要给出同一句话，所以抽成公开函数 ——
    各处各写一份模板，迟早有一处忘了同步。
    """
    code = _plain(error_code) or ""
    template = _NEXT_COMMAND_TEMPLATE.get(code, _DEFAULT_NEXT_COMMAND)
    return template.format(job_id=job_id or "<job_id>", device_id=device_id or "<device_id>")


def needs_manual_intervention(*, final_state: object = None, error_code: object = None) -> bool:
    """该设备是否需要**人工介入**（§20 / §29「一跳信息」的**唯一判定口径**）。

    满足其一即算：

    * ``error_code`` 属必须复核集合（``CRITICAL_ERROR_CODES``：含 ``CONFIG_DRIFT``
      这类"版本对但配置漂移"、``ROLLBACK_NO_ARTIFACT`` 这类"想回滚却没有可用镜像"）；
    * ``final_state`` 属高危终态（``MANUAL_INTERVENTION_FINAL_STATES``：
      ``FAILED`` / 回滚失败 / 设备丢失 / 主机不可达）。

    刻意**不**用 ``TaskFsmState`` 判断：快照可能只记了 FSM 态而 ``error_code`` 尚未
    回填，用 FSM 态判会漏；``final_state`` 是 State Manager 统一派生的，更可靠。
    两者取并集是"宁可多报、不可漏报"。

    **GUI / 报告 / 进度快照 / 保留策略必须都走这一个函数** —— 各写一份必然漂移，
    现场表现就是"日志里打了转人工介入，Dashboard 上却是 0"。

    ⚠️ **2026-10-03 修复**：这条约定此前只落实到 GUI 的两处调用点，其余四处
    （``reporter.critical_items`` / ``state_manager.job_is_closed`` /
    ``cli.upgrade._exit_code_for`` / ``orchestrator.needs_manual``）各写了一份
    **不含 ``FAILED``** 的集合，导致 flash 后失败的设备在报告与 CLI 上集体消失。
    现已全部改为委托本函数；数据源统一为 :mod:`~firmware_manager.constants`。
    """
    code = _plain(error_code)
    if code is not None and code in _MANUAL_ERROR_CODES:
        return True
    state = _plain(final_state)
    return state is not None and state in _MANUAL_FINAL_STATES


def manual_items_of_tasks(job_id: str, tasks: object) -> list[ManualActionItem]:
    """``UpgradeTask`` 序列 → 待人工处置清单（附"照着敲就行"的下一步命令）。

    与 :meth:`ProgressWriter._derive_manual`（快照侧）**同一口径**，只是数据源不同：
    那边吃 ``ProgressSnapshot``（进度文件），这边吃库里的 ``UpgradeTask`` ——
    界面在"执行已结束、进度文件可能还没落盘"时也能给出清单与计数。
    """
    # ``tasks`` 类型为 `object`（兼容旧调用），实为 ``Sequence[UpgradeTask]`` 或 ``None``。
    # 用 `hasattr` 检查可迭代性，避免 mypy 报 "object 无 __iter__"；这里不用 `Iterable`
    # 是因为旧调用点确实会传 ``object`` 类型的变量（兼容旧版字典格式）。
    items: list[ManualActionItem] = []
    task_iter = tasks if hasattr(tasks, "__iter__") else ()
    for task in task_iter:
        if not needs_manual_intervention(
            final_state=getattr(task, "final_state", None),
            error_code=getattr(task, "error_code", None),
        ):
            continue
        device_id = str(getattr(task, "device_id", "") or "")
        code = _plain(getattr(task, "error_code", None)) or "UNKNOWN"
        state = _plain(getattr(task, "final_state", None)) or "UNKNOWN"
        items.append(
            ManualActionItem(
                host_id=str(getattr(task, "host_id", "") or ""),
                device_id=device_id,
                pci_address=str(getattr(task, "pci_address", "") or "") or None,
                final_state=state,
                error_code=code,
                rollback_artifact=str(getattr(task, "rollback_artifact", "") or "") or None,
                next_command=next_command_for(job_id, device_id, code),
            )
        )
    return items


def _json_default(value: object) -> str:
    """错误码/枚举/时间戳的 JSON 出口（枚举一律取其 ``value``，不写 ``repr``）。"""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, str):
        return enum_value
    return str(value)


@dataclass(frozen=True, slots=True)
class ProgressSnapshot:
    """一次快照的内容（不可变；更新用 ``dataclasses.replace`` 生成新实例）。"""

    job_id: str
    host_id: str | None
    device_id: str | None
    state: TaskFsmState
    stage_started_at: UtcDatetime
    attempt: int = 0
    rollback_attempt: int = 0
    error_code: ErrorCode | None = None
    eta_hint: str | None = None
    #: 终态（未闭环为 ``None``）。
    #:
    #: ⚠️ **2026-10-03 补**：此前本类**没有**这个字段，而 :meth:`ProgressWriter._derive_manual`
    #: 却用 ``getattr(snapshot, "final_state", None)`` 读它 —— 恒为 ``None``，
    #: 于是"从快照推导待人工处置清单"这条路**只能靠 error_code 判**，
    #: 而 ``FAILED``（设备已被写过、版本未知）的典型错误码
    #: （``VERIFY_VERSION_MISMATCH`` / ``CONTROLLER_INDEX_DRIFT``）不在复核集合里
    #: → 恒漏。补上字段后 ``needs_manual_intervention`` 的 ``final_state`` 分支才生效。
    final_state: FinalState | None = None
    #: 版本快照：供『任务执行』页与历史 Job 回看显示"更新前 / 更新后 / 计划目标"。
    #: 此前快照不带版本，而 Job 收口后页面由 ``progress.json`` 回灌覆盖，
    #: 于是带版本的信号行被无版本的快照行盖掉 → 版本列恒为"—"。
    #: ``current_version`` 在验证后由执行器回写为"更新后实测"，``original_version`` 为"更新前基准"。
    current_version: str | None = None
    target_version: str | None = None
    original_version: str | None = None

    def to_payload(self) -> dict[str, object]:
        """快照 → JSON 可序列化字典（枚举取 ``value``，时间取 ISO8601 UTC）。"""
        data = asdict(self)
        data["state"] = self.state.value
        data["stage_started_at"] = self.stage_started_at.astimezone(timezone.utc).isoformat()
        data["error_code"] = self.error_code.value if self.error_code is not None else None
        data["final_state"] = self.final_state.value if self.final_state is not None else None
        data["schema_version"] = SNAPSHOT_SCHEMA_VERSION
        return data

    @classmethod
    def of_task(cls, task: object, *, now: datetime | None = None) -> ProgressSnapshot:
        """由 :class:`~firmware_manager.core.models.task.UpgradeTask` 现算一份快照。

        **为什么放在这里而不是让 State Manager 自己拼**：快照字段口径只有一处（本类），
        GUI 与 `job show` 消费的是同一份 ``to_payload``；若写侧另拼一套，两边迟早漂开
        （``stage_started_at`` 的时区、``error_code`` 的取值方式都是易漂点）。
        """
        stamp = now or datetime.now(timezone.utc)
        stage_started = getattr(task, "started_at", None) or stamp
        # 版本快照按 ``components`` 逐条取文本，**不读单值派生视图**：单值列在多组件
        # （CPLD + 固件同升）下是**报错**而不是 ``None``，而 ``getattr`` 的缺省兜不住
        # 一个会抛异常的 property —— 写侧一抛，``record_task`` 的兜底会静默吞掉整份
        # 设备快照，``finalize_job`` 的兜底则让 Job 级 progress.json（含待人工清单）
        # 整份不落盘。文本与 GUI 行同源（见 ``component_versions_text``）。
        components = tuple(getattr(task, "components", ()) or ())
        return cls(
            job_id=str(getattr(task, "job_id", "")),
            host_id=str(getattr(task, "host_id", "") or "") or None,
            device_id=str(getattr(task, "device_id", "") or "") or None,
            state=TaskFsmState(getattr(getattr(task, "state", None), "value", "PENDING")),
            stage_started_at=stage_started,
            attempt=int(getattr(task, "upgrade_attempt", 0) or 0),
            rollback_attempt=int(getattr(task, "rollback_attempt", 0) or 0),
            error_code=getattr(task, "error_code", None),
            # 终态原样带入：待人工处置的判定（``_derive_manual``）依赖它。
            final_state=getattr(task, "final_state", None),
            # 版本快照原样带入：『任务执行』页与历史回看的"更新前/更新后/目标"三列取此。
            current_version=(component_versions_text(components, "current_version") or None),
            target_version=(component_versions_text(components, "target_version") or None),
            original_version=(component_versions_text(components, "original_version") or None),
        )


@dataclass(frozen=True, slots=True)
class ManualActionItem:
    """待人工处置项 —— §20 要求的"一跳信息"。"""

    host_id: str
    device_id: str
    pci_address: str | None
    final_state: str
    error_code: str
    rollback_artifact: str | None = None
    next_command: str = ""

    def to_payload(self) -> dict[str, object]:
        return asdict(self)


class ProgressWriter:
    def __init__(self, layout: Layout) -> None:
        self._layout = layout

    # ------------------------------------------------------------------ #
    # 写
    # ------------------------------------------------------------------ #
    def write_device(self, snapshot: ProgressSnapshot) -> Path:
        """原子写设备级 ``progress.json``（tmp + ``os.replace``）。

        设备级快照必须带 ``host_id`` / ``device_id``：它落在
        ``logs/<job_id>/<host_id>/<device_id>/`` 下，缺键则无法定位，属调用方缺陷。
        """
        if not snapshot.host_id or not snapshot.device_id:
            msg = "设备级 ProgressSnapshot 必须携带 host_id 与 device_id（§19.1 目录键）"
            raise FwManagerError(msg)
        path = self._layout.device_progress(snapshot.job_id, snapshot.host_id, snapshot.device_id)
        return self.atomic_write_json(path, snapshot.to_payload())

    def write_job(
        self, job_id: str, snapshots: list[ProgressSnapshot], manual: list[ManualActionItem]
    ) -> Path:
        """原子写 Job 级汇总（含待人工处置清单）。

        聚合口径：

        * ``devices_total`` / ``finished`` / ``in_progress`` 由 ``snapshots`` 现算，
          使 GUI 无需读库即可显示"还剩几台"；
        * ``manual_actions`` 是 §29 的干预入口——运维照 ``next_command`` 直接执行，
          不必回查日志；其内容优先用调用方传入的 ``manual``，
          若为空则从 ``snapshots`` 的终态/错误码**自动推导**（见 :meth:`_derive_manual`），
          避免"有高危设备但清单为空"这种最坏情况下的漏报。
        * 同一 ``(host_id, device_id)`` 重复出现时**保留最后一条**：
          Task 的状态是单向推进的，后写的是更新的观测。
        """
        by_device: dict[tuple[str, str], dict[str, object]] = {}
        for snapshot in snapshots:
            key = (snapshot.host_id or "", snapshot.device_id or "")
            by_device[key] = snapshot.to_payload()
        ordered = [by_device[key] for key in sorted(by_device)]

        derived = manual or self._derive_manual(job_id, snapshots)
        payload: dict[str, object] = {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "job_id": job_id,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "devices_total": len(ordered),
            "finished": sum(
                1 for item in ordered if item.get("final_state") or self._is_final(item)
            ),
            "in_progress": sum(1 for item in ordered if not self._is_final(item)),
            "devices": ordered,
            "manual_actions": [item.to_payload() for item in derived],
        }
        return self.atomic_write_json(self._layout.job_progress(job_id), payload)

    # ------------------------------------------------------------------ #
    # 原子写 / 读
    # ------------------------------------------------------------------ #
    @staticmethod
    def atomic_write_json(path: Path, payload: dict[str, object]) -> Path:
        """原子写 JSON 快照：委托全仓唯一原语（同目录 tmp + fsync + replace，LF 落盘）。

        进度快照被 ``job show`` 与 GUI 轮询读取，写到一半被读走会解析失败；
        原子性 / LF / 失败清理的不变量现在只有 :mod:`firmware_manager.atomic_io` 一份实现。
        """
        text = json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default) + "\n"
        return atomic_write_text(path, text)

    @staticmethod
    def read(path: Path) -> dict[str, object]:
        """只读快照（``job show`` / GUI 消费，不读 SQLite）。

        文件缺失返回 ``{}``（未开始的 Job 属正常情况）；内容不是 JSON 对象或解析失败
        则抛 :class:`FwManagerError` —— 静默返回空会让 GUI 显示"0 台设备"，
        比报错危险得多。
        """
        target = Path(path)
        if not target.is_file():
            return {}
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            msg = f"进度快照损坏或不可读：{target}（{exc}）"
            raise FwManagerError(msg) from exc
        if not isinstance(raw, dict):
            msg = f"进度快照顶层必须是 JSON 对象：{target}"
            raise FwManagerError(msg)
        return raw

    def read_job(self, job_id: str) -> dict[str, object]:
        """读取 Job 级快照（缺文件返回 ``{}``）。"""
        return self.read(self._layout.job_progress(job_id))

    def read_device(self, job_id: str, host_id: str, device_id: str) -> dict[str, object]:
        """读取设备级快照（缺文件返回 ``{}``）。"""
        return self.read(self._layout.device_progress(job_id, host_id, device_id))

    def record_task(self, task: object) -> Path | None:
        """把 Task 的当前态原子写成设备级快照（State Manager 每次推进后调用）。

        **失败不上抛**：这是可观测性产物，不是正确性产物 —— 磁盘满 / 权限错不该
        让正在进行的刷写失败。返回 ``None`` 表示本次没写成（调用方无需处理）。
        """
        try:
            snapshot = ProgressSnapshot.of_task(task)
            return self.write_device(snapshot)
        except Exception:
            return None

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    @staticmethod
    def _is_final(payload: dict[str, object]) -> bool:
        """快照是否代表终态（``TaskFsmState`` 无出边即终态）。"""
        from ...core.executor.fsm import TERMINAL_TASK_STATES

        raw = payload.get("state")
        if raw is None:
            return False
        with contextlib.suppress(ValueError):
            return TaskFsmState(str(raw)) in TERMINAL_TASK_STATES
        return False

    @staticmethod
    def _derive_manual(job_id: str, snapshots: list[ProgressSnapshot]) -> list[ManualActionItem]:
        """从快照推导待人工处置清单（§20「一跳信息」）。

        触发条件（满足其一即入清单）：

        * ``final_state`` 属高危集合（``FAILED`` / 回滚失败 / 设备丢失 / 主机不可达）；
        * ``error_code`` 属必须复核集合（含 ``CONFIG_DRIFT`` 这类"版本对但配置漂移"）。

        刻意**不**依据 ``TaskFsmState`` 判断：快照可能只记录了 FSM 态而
        ``error_code`` 尚未回填，此时用错误码判定会漏；而 ``final_state`` 是
        State Manager 统一派生的，更可靠。两者取并集是"宁可多报、不可漏报"的选择。

        判定本身委托 :func:`needs_manual_intervention` —— GUI 的 Dashboard 计数
        与「升级 Job」页清单走的是同一个函数，三处口径不会漂。

        ⚠️ **2026-10-03 修复**：``final_state`` 此前**读不到**（:class:`ProgressSnapshot`
        根本没有该字段，``getattr`` 恒返回 ``None``），于是这里只能靠 ``error_code`` 判，
        漏掉 ``FAILED``。同时 ``str(final_state)`` 对 ``str`` 型枚举会得到
        ``"FinalState.FAILED"`` 这种带类名的串，改用 :func:`_plain` 取 ``value``。
        """
        items: list[ManualActionItem] = []
        for snapshot in snapshots:
            final_state = getattr(snapshot, "final_state", None)
            if not needs_manual_intervention(
                final_state=final_state, error_code=snapshot.error_code
            ):
                continue
            resolved_state = _plain(final_state) or "UNKNOWN"
            resolved_code = _plain(snapshot.error_code) or "UNKNOWN"
            items.append(
                ManualActionItem(
                    host_id=snapshot.host_id or "",
                    device_id=snapshot.device_id or "",
                    pci_address=None,
                    final_state=resolved_state,
                    error_code=resolved_code,
                    next_command=next_command_for(job_id, snapshot.device_id or "", resolved_code),
                )
            )
        return items
