"""``Reporter`` —— 每个 Job 输出 ``summary.json`` / ``summary.csv`` / ``summary.html``（PRD §20）。

报告必须区分**升级结果**与各类失败出口，并高亮设备丢失 / 主机不可达等 CRITICAL 项。

**报告必须让"待办"可见（§20）**：CRITICAL 项须附带人工处置所需的一跳信息 ——
设备 BDF、错误码、现场备份路径、被覆盖的软阻断及操作人。
运维拿到报告即可直接开工，不必再回查 SQLite 与日志目录。

**给人读的那一份说中文，给机器读的那两份一个字都不许改**：
``summary.html`` 是现场唯一会打开的产物（表头、分类名、状态名全中文），
而 ``summary.json`` / ``summary.csv`` 是下游解析接口 —— 分类仍取
:class:`~firmware_manager.constants.ReportCategory` 的英文 ``value``，
状态仍取 ``FinalState`` 码。把 ``value`` 本身翻译成中文会静默破坏解析，
所以中文只以 :data:`~firmware_manager.constants.REPORT_CATEGORY_ZH`
这类**旁挂映射**存在，谁也不动枚举。

**守恒是硬约束（约束 11）**：所有分类计数之和必须等于 Task 总数，报告尾部输出
``CHECK : Sum=<n>  Total=<n>  OK``；不等即判报告缺陷并以
:data:`~firmware_manager.constants.EXIT_CONSERVATION_BROKEN` 退出（由 CLI 承担退出）。
"""

from __future__ import annotations

import csv
import html
import io
import json
from collections.abc import Iterable, Mapping
from enum import Enum
from pathlib import Path
from typing import Any, Final

from ...atomic_io import atomic_write_text
from ...config import Settings
from ...constants import (
    COMPONENT_LABELS,
    FINAL_STATE_ZH,
    REPORT_CATEGORY_ZH,
    REPORT_SCHEMA_VERSION,
    REPORT_SUMMARY_CSV,
    REPORT_SUMMARY_HTML,
    REPORT_SUMMARY_JSON,
    ComponentOutcome,
    ErrorCode,
    FinalState,
    ReportCategory,
)
from ...core.models.job import UpgradeJob
from ...core.models.task import UpgradeTask
from ...core.report.conservation import ConservationResult
from ...paths import Layout
from ..activation import POWER_CYCLE_COMMAND

__all__ = ["ReportFormats", "Reporter", "component_summary"]


class ReportFormats(str, Enum):
    JSON = "json"
    CSV = "csv"
    HTML = "html"


#: 分类在样例中的固定输出顺序（§20 报告样例）—— 顺序本身是给人读的，
#: 与 ``ReportCategory`` 枚举顺序解耦，避免枚举增删悄悄改变报告观感。
_CATEGORY_ORDER: Final[tuple[ReportCategory, ...]] = (
    ReportCategory.UPGRADE_SUCCESS,
    ReportCategory.SKIPPED,
    ReportCategory.BLOCKED,
    ReportCategory.NO_MATCH,
    ReportCategory.UNSUPPORTED,
    ReportCategory.ABORTED,
    ReportCategory.UPGRADE_FAILED,
    # 回滚功能已停用（2026-09-29）：报告不再输出「回滚成功 / 回滚失败」两个分类行
    # （它们的计数恒为 0）。枚举与 REPORT_CATEGORY_ZH 映射**保留不动**（机器接口）。
    # ReportCategory.ROLLBACK_SUCCESS,
    # ReportCategory.ROLLBACK_FAILED,
    ReportCategory.DEVICE_LOST,
    ReportCategory.HOST_UNREACHABLE,
    ReportCategory.STALE_PLAN,
)

#: CSV 表头（列顺序即契约，供二次分析固定解析）。
_CSV_FIELDS: Final[tuple[str, ...]] = (
    "task_id",
    "job_id",
    "host_id",
    "hostname",
    "device_id",
    "pci_address",
    "controller_alias",
    "state",
    "result",
    "rollback_result",
    "final_state",
    "report_category",
    "original_version",
    "target_version",
    "current_version",
    "rollback_path",
    "rollback_artifact",
    "backup_path",
    "error_code",
    "error_message",
    "rollback_attempt",
    "forced",
    "force_reason",
    "forced_by",
    "operator",
    "started_at",
    "finished_at",
    # 组件化升级（2026-10-16）：**追加在末尾**，既有列序一字不动（列序即契约）。
    "component_scope",
    "components",
)

#: 每条处置建议：CRITICAL 项必须有可执行动作，而不是复述状态名。
_CRITICAL_ADVICE: Final[Mapping[FinalState, str]] = {
    # 回滚功能已停用（2026-09-29）：`ROLLBACK_FAILED` 已不可达，建议文案一并注释。
    # FinalState.ROLLBACK_FAILED: "人工回滚或现场介入（自动回滚已失败，禁止再次自动重试）",
    #: 越过刷写边界的失败：设备已被写操作触碰，实际固件版本未知 —— 第一步是**核对**，
    #: 不是重试（重试前必须知道它现在到底是什么版本）。
    FinalState.FAILED: "现场核对实际固件版本；确认当前版本后重新扫描并单独评估（禁止盲目重刷）",
    FinalState.DEVICE_LOST: "现场确认设备存在与供电；确认后重新扫描并单独评估",
    FinalState.HOST_UNREACHABLE: "带外/现场介入排查主机失联原因",
}

#: CRITICAL 项的**处置紧迫度排序**（越小越靠前）。
#: 报告是给人按顺序干活的清单：``DEVICE_LOST`` 意味着设备可能停在未知固件状态，
#: 必须先于"主机暂时失联"（后者至少还能带外介入）被看到。禁止复用 _ordered 的字母序
#: —— 那会让最紧急的一条因为主机名恰好靠后而被埋在列表末尾。
#:
#: ``FAILED``（越过刷写边界后失败）排在设备丢失之后、主机不可达之前：
#: 它同样是"设备已被写过、实际版本未知"，但至少设备还在、还能连上做版本核对。
_CRITICAL_SEVERITY: Final[Mapping[FinalState, int]] = {
    FinalState.DEVICE_LOST: 1,
    FinalState.FAILED: 2,
    FinalState.HOST_UNREACHABLE: 3,
}

#: 错误码专属处置建议（**优先于**按 ``FinalState`` 的通用建议）。
#:
#: ``VERIFY_VERSION_MISMATCH`` 越过刷写边界后失败，但**未必是真实刷写失败**：
#: 声明 ``reboot_required`` / ``power_cycle_required`` 的卡要重启（冷启动）后才重载
#: 固件，此时"版本没变"是**预期未激活**（见 ``VerifyEngine._pending_activation_note``）。
#: 所以建议必须先"重启/冷启动后复验"，再谈重刷 —— 否则现场会照着通用建议
#: "禁止盲目重刷"直接判死一块其实已经刷好的卡。
_ERROR_CODE_ADVICE: Final[Mapping[ErrorCode, str]] = {
    ErrorCode.VERIFY_VERSION_MISMATCH: (
        "先重启主机后复验；若固件声明 power_cycle_required，则须「断电冷启动」后复验"
        "（普通重启不生效）—— 在 BMC 上执行："
        f"{POWER_CYCLE_COMMAND}。若声明 ac_power_cycle_required，则须对主机执行"
        "「AC 完全掉电」（拔电，平台不下发任何命令）后复验。复验仍为旧版本才按真实"
        "刷写失败处理："
        "现场核对实际固件版本，确认后重新扫描并单独评估（禁止盲目重刷）"
    ),
    ErrorCode.COLD_BOOT_CHANNEL_UNAVAILABLE: (
        "该机型声明必须「断电冷启动」才能激活固件，但两条冷启动通道都不可用："
        "主控带外（BMC 地址/凭据/网络）读不通，被控机上也没有 ipmitool。"
        "请先打通其中一条（修 BMC 可达性，或在被控机装 ipmitool）再重跑预检 —— "
        "本次在**刷写前**已阻断，设备未被写入，不要直接重刷"
    ),
}


def _advice_for(task: UpgradeTask) -> str:
    """处置建议：错误码专属建议优先，否则按最终状态给通用建议。

    「半新」（组件同升只做了一半）插在最前面：那种场景下通用建议会把人带去查"为什么整台
    失败"，而现场真正要做的是"补上没完成的那一个组件"。
    """
    code = task.error_code
    specific = _ERROR_CODE_ADVICE.get(code) if code is not None else None
    base = specific or _CRITICAL_ADVICE.get(task.final_state or FinalState.FAILED, "人工确认")
    if _has_half_done_components(task):
        return f"{_HALF_DONE_ADVICE}。参考：{base}"
    return base


def _text(value: Any) -> str:
    """任意字段值 → 报告文本（``None`` 为空串，时间转 ISO，枚举取值）。"""
    if value is None:
        return ""
    if isinstance(value, Enum):
        return str(value.value)
    if hasattr(value, "isoformat"):
        return str(value.isoformat())
    return str(value)


def _zh_category(category: ReportCategory) -> str:
    """报告分类 → 中文名（``summary.html`` 专用）。

    **只给 HTML 用**：JSON / CSV 里的 ``category`` 仍是英文 ``value``（机器接口）。
    未登记的分类原样返回英文 —— 漏译会在界面上很显眼地暴露出来，而不是变成空串。
    """
    return REPORT_CATEGORY_ZH.get(category, category.value)


def _atomic_write_text(path: Path, content: str) -> Path:
    """原子落盘：委托全仓唯一原语 :func:`firmware_manager.atomic_io.atomic_write_text`。

    报告是"读者随时可能打开"的文件（GUI 轮询、用户刷新浏览器），写到一半被读走会
    得到半截 JSON/HTML。原子性、LF 落盘、失败清 tmp 这些不变量现在只有一份实现 ——
    此前报告 / 进度快照 / 固件仓库各写一份，差异只会在断电时才暴露。
    """
    return atomic_write_text(path, content)


#: CRITICAL 项 → 中文状态名（报告「最终状态」列）。
#: 复用 :data:`FINAL_STATE_ZH` 而不是另立一份 —— 两份中文映射迟早漂开，
#: 同一份报告里同一状态出现两种写法比不翻译更糟。
_CRITICAL_STATE_ZH: Final[Mapping[FinalState, str]] = FINAL_STATE_ZH


def _critical_label(state: FinalState | None) -> str:
    """CRITICAL 行首列的中文状态名（未登记时退回英文码，不猜）。"""
    if state is None:
        return "—"
    return _CRITICAL_STATE_ZH.get(state, state.value)


def _card_members_note(task: UpgradeTask) -> str:
    """同卡多控制器的一行括注（§11.3，2026-09-30）—— 单控制器卡返回空串。

    合并后一条 Task 覆盖**整张卡**，而报告只显示主控制器的 BDF。不加这一句，
    现场要么以为"另一个控制器没刷"，要么以为"报告少了一行" ——
    两种误读都会让人去手工核对本来已经确认过的整卡版本。
    """
    if len(task.card_members) < 2:
        return ""
    labels = "、".join(
        member.controller_alias or member.pci_address or member.device_id
        for member in task.card_members
    )
    return (
        f' <span class="muted">（整卡 {len(task.card_members)} 个控制器：'
        f"{html.escape(labels)}）</span>"
    )


#: 「半新」的处置建议：同升只做了一半时，现场最需要的是**知道该补哪一步**，而不是一句
#: "失败"。本仓回滚功能已停用（2026-09-29），所以这里写的是人工处置 —— 报告不得声称
#: "可自动恢复"。
_HALF_DONE_ADVICE: Final[str] = (
    "组件同升只完成了一部分（设备处于「半新」：部分组件已写入、部分未完成）。"
    "本工具不做自动回滚，须人工处置：按未完成组件各自的刷写命令单独重跑补齐，"
    "再核对全部组件的实际版本；CPLD 需「断电冷启动」后才生效，务必冷启动后复验"
)


def _component_scope(task: UpgradeTask) -> str:
    """组件口径（按执行顺序）：单组件给 ``firmware`` / ``cpld``，同升给 ``cpld+firmware``。"""
    if not task.components:
        return ""
    return "+".join(item.component.value for item in task.components)


def _sole_version(task: UpgradeTask, attr: str) -> str | None:
    """单值版本口径 —— **多组件时返回 ``None``，绝不抛**。

    报告是**事后取证**的产物：它在任务失败之后才生成，最不能接受的就是自己再抛一次。
    双组件 Task 上 ``task.target_version`` 会抛（那是给**执行期调用方**的护栏，不是给
    报告的）。同升的逐组件真值在 ``components`` 明细里，单值列只承担"一眼看过去"的作用。
    """
    if len(task.components) != 1:
        return None
    return getattr(task.components[0], attr, None)


def _component_rows(task: UpgradeTask) -> list[dict[str, Any]]:
    """逐组件明细 —— 报告里"设备被写到了哪一步"的唯一真源（组件化升级，2026-10-16）。"""
    return [
        {
            "component": item.component.value,
            "label": COMPONENT_LABELS.get(item.component, item.component.value),
            "original_version": item.original_version,
            "target_version": item.target_version,
            "current_version": item.current_version,
            "manifest_id": item.manifest_id,
            "image_sha256": item.image_sha256,
            "uploaded": item.uploaded,
            "flash_issued": item.flash_issued,
            "outcome": _text(item.outcome),
            "error_code": _text(item.error_code),
        }
        for item in task.components
    ]


def component_summary(task: UpgradeTask) -> str:
    """逐组件的紧凑文本（CSV 单格 + HTML 一行 + CLI 任务表）：``CPLD 1.0.0.1→1.0.0.5 succeeded``。

    公开是因为 CLI 的任务表也要这一行（同升 Task 单值视图会抛）。文本只有这一处归属，
    三个入口不许各写一份。
    """
    parts: list[str] = []
    for item in task.components:
        label = COMPONENT_LABELS.get(item.component, item.component.value)
        move = f"{item.current_version or '?'}→{item.target_version or '?'}"
        outcome = item.outcome.value if item.outcome is not None else "未执行"
        parts.append(f"{label} {move} {outcome}")
    return "；".join(parts)


def _has_half_done_components(task: UpgradeTask) -> bool:
    """是否「半新」：多组件里**有的刷成了、有的没有** —— 设备被写到了中间状态。

    这不是普通失败：整卡既不是旧状态、也不是新状态，现场必须知道要补哪一步。
    """
    if len(task.components) < 2:
        return False
    outcomes = {item.outcome for item in task.components}
    return (
        ComponentOutcome.SUCCEEDED in outcomes and len(outcomes - {ComponentOutcome.SUCCEEDED}) > 0
    )


class Reporter:
    def __init__(
        self,
        *,
        layout: Layout,
        settings: Settings,
        hostnames: Mapping[str, str] | None = None,
    ) -> None:
        self._layout = layout
        self._settings = settings
        # ``host_id`` → 展示用主机名。报告样例展示 ``srv021`` 这类人类可读名，
        # 但 Task 只携带 host_id（稳定身份，§7）；缺失时回退为 host_id 本身，
        # 保证报告永远可用，不因为一个展示名而阻塞交付。
        self._hostnames: Mapping[str, str] = dict(hostnames or {})

    # ------------------------------------------------------------------
    # 对外入口
    # ------------------------------------------------------------------
    def render(
        self,
        *,
        job: UpgradeJob,
        tasks: list[UpgradeTask],
        conservation: ConservationResult,
        formats: tuple[ReportFormats, ...] = (),
    ) -> list[Path]:
        """生成产物；``formats`` 为空 = 三份全出（§21.1）。

        守恒不通过时**仍然产出**：``CHECK`` 行会打印 ``MISMATCH`` /
        ``UNVERIFIED``，退出码由调用方落 ``EXIT_CONSERVATION_BROKEN``。
        此前这里直接抛错 —— 在恒真式被修掉之后，只要真的不守恒，``finalize_job``
        反而连报告都产不出：现场既拿不到数据、也看不到"哪项不守恒"，比一份带
        ``MISMATCH`` 标记的报告更糟。
        """
        wanted = tuple(formats) if formats else tuple(ReportFormats)
        # 去重但保序：重复传入同一格式不应产生重复产物列表。
        seen: list[ReportFormats] = []
        for item in wanted:
            if item not in seen:
                seen.append(item)

        produced: list[Path] = []
        for fmt in seen:
            if fmt is ReportFormats.JSON:
                produced.append(self.render_json(job=job, tasks=tasks, conservation=conservation))
            elif fmt is ReportFormats.CSV:
                produced.append(self.render_csv(job=job, tasks=tasks))
            elif fmt is ReportFormats.HTML:
                produced.append(self.render_html(job=job, tasks=tasks, conservation=conservation))
        return produced

    # ------------------------------------------------------------------
    # JSON
    # ------------------------------------------------------------------
    def render_json(
        self, *, job: UpgradeJob, tasks: list[UpgradeTask], conservation: ConservationResult
    ) -> Path:
        """机器消费接口（与 ``scan/plan --format json`` 同构）。"""
        payload = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "job": {
                "job_id": job.job_id,
                "name": job.name,
                "status": job.status.value,
                "created_at": _text(job.created_at),
                "created_by": job.created_by,
                "controller_host": job.controller_host,
                "dry_run": job.dry_run,
                "hosts": len(job.host_ids),
                "plan_file": job.plan_file,
                "plan_snapshot_hash": job.plan_snapshot_hash,
                "plan_repo_hash": job.plan_repo_hash,
                "max_rollback_attempts": job.max_rollback_attempts,
            },
            "totals": {
                "hosts": len(job.host_ids),
                "devices": conservation.total,
                "tasks": conservation.total,
            },
            "counts": {
                category.value: conservation.counts.get(category, 0) for category in _CATEGORY_ORDER
            },
            "conservation": {
                "counted": conservation.counted,
                "total": conservation.total,
                "ok": conservation.ok,
                "missing_categories": [c.value for c in conservation.missing_categories],
            },
            "critical": [self._critical_payload(task) for task in self.critical_items(tasks)],
            "force_overrides": [
                {
                    "device_id": item.device_id,
                    "host_id": item.host_id,
                    "error_code": item.error_code.value,
                    "reason": item.reason,
                    "operator": item.operator,
                    "ts": _text(item.ts),
                }
                for item in job.force_overrides
            ],
            "tasks": [
                {
                    "task_id": task.task_id,
                    "host_id": task.host_id,
                    "hostname": self._hostname(task.host_id),
                    "device_id": task.device_id,
                    "pci_address": task.pci_address,
                    "controller_alias": task.controller_alias,
                    "card_members": [
                        {
                            "device_id": member.device_id,
                            "pci_address": member.pci_address,
                            "controller_alias": member.controller_alias,
                            "current_version": member.current_version,
                            "components": [
                                {
                                    "component": item.component.value,
                                    "current_version": item.current_version,
                                }
                                for item in member.components
                            ],
                        }
                        for member in task.card_members
                    ],
                    "state": task.state.value,
                    "result": _text(task.result),
                    "rollback_result": task.rollback_result.value,
                    "final_state": _text(task.final_state),
                    "report_category": _text(task.report_category),
                    "original_version": _sole_version(task, "original_version"),
                    "target_version": _sole_version(task, "target_version"),
                    "current_version": _sole_version(task, "current_version"),
                    "component_scope": _component_scope(task),
                    "components": _component_rows(task),
                    "components_half_done": _has_half_done_components(task),
                    "rollback_path": task.rollback_path.value,
                    "rollback_artifact": task.rollback_artifact,
                    "backup_path": task.backup_path,
                    "error_code": _text(task.error_code),
                    "error_message": task.error_message,
                    "rollback_attempt": task.rollback_attempt,
                    "rollback_attempt_manual": task.rollback_attempt_manual,
                    "forced": task.forced,
                    "force_reason": task.force_reason,
                    "forced_by": task.forced_by,
                    "operator": task.operator,
                    "started_at": _text(task.started_at),
                    "finished_at": _text(task.finished_at),
                }
                for task in self._ordered(tasks)
            ],
        }
        body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False)
        target = self._layout.reports_dir(job.job_id) / REPORT_SUMMARY_JSON
        return _atomic_write_text(target, body + "\n")

    # ------------------------------------------------------------------
    # CSV
    # ------------------------------------------------------------------
    def render_csv(self, *, job: UpgradeJob, tasks: list[UpgradeTask]) -> Path:
        """一行一 Task（供表格与二次分析）。"""
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=list(_CSV_FIELDS), lineterminator="\n")
        writer.writeheader()
        for task in self._ordered(tasks):
            writer.writerow(
                {
                    "task_id": task.task_id,
                    "job_id": task.job_id,
                    "host_id": task.host_id,
                    "hostname": self._hostname(task.host_id),
                    "device_id": task.device_id,
                    "pci_address": _text(task.pci_address),
                    "controller_alias": _text(task.controller_alias),
                    "state": task.state.value,
                    "result": _text(task.result),
                    "rollback_result": task.rollback_result.value,
                    "final_state": _text(task.final_state),
                    "report_category": _text(task.report_category),
                    "original_version": _text(_sole_version(task, "original_version")),
                    "target_version": _text(_sole_version(task, "target_version")),
                    "current_version": _text(_sole_version(task, "current_version")),
                    "component_scope": _component_scope(task),
                    "components": component_summary(task),
                    "rollback_path": task.rollback_path.value,
                    "rollback_artifact": _text(task.rollback_artifact),
                    "backup_path": _text(task.backup_path),
                    "error_code": _text(task.error_code),
                    "error_message": _text(task.error_message),
                    "rollback_attempt": task.rollback_attempt,
                    "forced": "true" if task.forced else "false",
                    "force_reason": _text(task.force_reason),
                    "forced_by": _text(task.forced_by),
                    "operator": _text(task.operator),
                    "started_at": _text(task.started_at),
                    "finished_at": _text(task.finished_at),
                }
            )
        target = self._layout.reports_dir(job.job_id) / REPORT_SUMMARY_CSV
        return _atomic_write_text(target, buffer.getvalue())

    # ------------------------------------------------------------------
    # HTML
    # ------------------------------------------------------------------
    def render_html(
        self, *, job: UpgradeJob, tasks: list[UpgradeTask], conservation: ConservationResult
    ) -> Path:
        """CRITICAL 高亮 + Forced Overrides 复核区 + 守恒校验行。"""
        critical = self.critical_items(tasks)
        counts = conservation.counts

        rows: list[str] = []
        for category in _CATEGORY_ORDER:
            value = counts.get(category, 0)
            css = ' class="muted"' if value == 0 else ""
            note = ""
            if category is ReportCategory.ABORTED:
                note = '  <span class="muted"># flash 前失败，设备未被写操作触碰</span>'
            elif category is ReportCategory.UPGRADE_FAILED:
                note = '  <span class="muted"># 已越过刷写边界的失败，设备需人工核对实际固件版本</span>'
            # 分类名给中文（人读），英文码留在同一格里（对账 / 与厂商沟通时要用）。
            rows.append(
                f'      <tr{css}><td class="cat">{html.escape(_zh_category(category))}'
                f" <code>{html.escape(category.value)}</code></td>"
                f'<td class="num">{value}</td><td>{note}</td></tr>'
            )

        risky: list[str] = []
        for task in critical:
            advice = _advice_for(task)
            # 回滚功能已停用：只展示现场备份路径（不再有「回滚固件」）。
            ammo = task.backup_path or "无"
            # 失败原因是排障第一入口：只给错误码时，现场仍要回查 SQLite / 设备日志
            # 才知道"为什么失败"（用户口径 2026-10-03）。缺原因时明确写出来，
            # 而不是留空格 —— 空白会被读成"没有原因"。
            reason = (task.error_message or "").strip() or "（工具未附带原因说明，见设备日志）"
            risky.append(
                '      <tr class="critical">'
                f"<td>{html.escape(self._hostname(task.host_id))}</td>"
                f"<td>{html.escape(task.display_label)}{_card_members_note(task)}</td>"
                f"<td>{html.escape(_critical_label(task.final_state))}"
                f" <code>{html.escape(_text(task.final_state))}</code></td>"
                f"<td><code>{html.escape(_text(task.error_code))}</code></td>"
                f"<td>{html.escape(reason)}</td>"
                f"<td>{html.escape(component_summary(task))}</td>"
                f"<td>{html.escape(advice)}</td>"
                f"<td><code>{html.escape(ammo)}</code></td>"
                "</tr>"
            )

        forced_rows: list[str] = []
        for item in job.force_overrides:
            forced_rows.append(
                "      <tr>"
                f"<td>{html.escape(self._hostname(item.host_id or ''))}</td>"
                f"<td>{html.escape(item.device_id)}</td>"
                f"<td><code>{html.escape(item.error_code.value)}</code></td>"
                f"<td>{html.escape(item.reason)}</td>"
                f"<td>{html.escape(item.operator)}</td>"
                "</tr>"
            )

        check_class = "ok" if conservation.ok else "bad"
        document = _HTML_TEMPLATE.format(
            title=html.escape(job.job_id),
            job_id=html.escape(job.job_id),
            job_name=html.escape(job.name),
            status=html.escape(job.status.value),
            created_at=html.escape(_text(job.created_at)),
            created_by=html.escape(job.created_by),
            controller_host=html.escape(job.controller_host),
            dry_run="是" if job.dry_run else "否",
            hosts=len(job.host_ids),
            devices=conservation.total,
            tasks=conservation.total,
            count_rows="\n".join(rows),
            critical_count=len(critical),
            critical_rows="\n".join(risky)
            or '      <tr><td colspan="8" class="muted">无</td></tr>',
            forced_count=len(job.force_overrides),
            forced_rows="\n".join(forced_rows)
            or '      <tr><td colspan="5" class="muted">无</td></tr>',
            check_line=html.escape(conservation.check_line()),
            check_class=check_class,
            # 归档目录（logs/<job_id>/ 与 reports/<job_id>/）里都是人翻得动的层级，
            # 报告里给一行绝对路径，现场不必回去问"这次的日志在哪"。
            logs_dir=html.escape(str(self._layout.job_dir(job.job_id))),
            reports_dir=html.escape(str(self._layout.reports_dir(job.job_id))),
            backup_dir=html.escape(str(self._layout.job_backup_dir(job.job_id))),
        )
        target = self._layout.reports_dir(job.job_id) / REPORT_SUMMARY_HTML
        return _atomic_write_text(target, document)

    # ------------------------------------------------------------------
    # 静态辅助
    # ------------------------------------------------------------------
    @classmethod
    def critical_items(cls, tasks: list[UpgradeTask]) -> list[UpgradeTask]:
        """``DEVICE_LOST`` / ``FAILED`` / ``HOST_UNREACHABLE`` 等待人工处置项。

        按**处置紧迫度**排序（同一紧迫度内按主机/设备稳定排序），使报告成为一份
        可直接照着做的工单；现场备份路径（``backup_path``）随项携带，
        运维无需回查 SQLite 与日志目录（§20）。

        ⚠️ **2026-10-03 修复**：判据**委托** :func:`~firmware_manager.core.state.progress.
        needs_manual_intervention`，不再直接用 :data:`MANUAL_INTERVENTION_FINAL_STATES`
        比对 ``final_state``。旧实现漏掉两件事：

        * ``FAILED``（越过刷写边界的失败）—— 用户 2026-09-24 明确它属待人工处置，
          但旧集合不含它，于是"设备已被写过、版本未知"的设备**不进报告**，
          而 GUI Dashboard 却把它算进"待人工处置"计数 → 同一份数据两个答案；
        * ``error_code`` 命中 ``CRITICAL_ERROR_CODES`` 但终态"看起来正常"的情形
          （如 ``CONFIG_DRIFT``：版本对但配置漂移）—— 同样必须复核。
        """
        from ...core.state.progress import needs_manual_intervention

        items = [
            task
            for task in tasks
            if needs_manual_intervention(final_state=task.final_state, error_code=task.error_code)
        ]
        return sorted(
            items,
            key=lambda t: (
                _CRITICAL_SEVERITY.get(t.final_state or FinalState.FAILED, 99),
                t.host_id,
                t.device_id,
                t.task_id,
            ),
        )

    @staticmethod
    def forced_overrides(job: UpgradeJob) -> str:
        """``被覆盖的软阻断（须复核）`` 段落文本（§20 示例）。"""
        header = "被覆盖的软阻断（须复核）:"
        if not job.force_overrides:
            return f"{header}\n  （无）"
        lines = [header]
        for item in job.force_overrides:
            target = item.host_id or item.device_id
            lines.append(
                f"  {target} / {item.device_id}  {item.error_code.value}"
                f'  原因="{item.reason}"  操作人={item.operator}'
            )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _hostname(self, host_id: str) -> str:
        if not host_id:
            return ""
        return self._hostnames.get(host_id, host_id)

    @staticmethod
    def _ordered(tasks: Iterable[UpgradeTask]) -> list[UpgradeTask]:
        """稳定排序：先按主机、再按设备 —— 报告 diff 才有意义（同输入同输出）。"""
        return sorted(tasks, key=lambda t: (t.host_id, t.device_id, t.task_id))

    def _critical_payload(self, task: UpgradeTask) -> dict[str, Any]:
        return {
            "task_id": task.task_id,
            "host_id": task.host_id,
            "hostname": self._hostname(task.host_id),
            "device_id": task.device_id,
            "display_label": task.display_label,
            "final_state": _text(task.final_state),
            "error_code": _text(task.error_code),
            "error_message": task.error_message,
            "rollback_path": task.rollback_path.value,
            "rollback_artifact": task.rollback_artifact,
            "backup_path": task.backup_path,
            "rollback_attempt": task.rollback_attempt,
            "advice": _advice_for(task),
        }


_HTML_TEMPLATE: Final[str] = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>固件升级报告 - {title}</title>
<style>
  :root {{
    --bg: #ffffff; --fg: #1a1a1a; --muted: #6b7280; --line: #e5e7eb;
    --crit: #b91c1c; --ok: #15803d; --card: #f9fafb;
  }}
  body {{ background: var(--bg); color: var(--fg); margin: 0;
         font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif; font-size: 14px; }}
  main {{ max-width: 1080px; margin: 0 auto; padding: 28px 20px 60px; }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  h2 {{ font-size: 15px; margin: 30px 0 10px; border-bottom: 1px solid var(--line); padding-bottom: 6px; }}
  table {{ border-collapse: collapse; width: 100%; }}
  th, td {{ text-align: left; padding: 7px 10px; border-bottom: 1px solid var(--line); vertical-align: top; }}
  th {{ color: var(--muted); font-weight: 600; font-size: 12px; }}
  td.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  td.cat {{ width: 280px; }}
  tr.muted td.cat, tr.muted td.num {{ color: var(--muted); }}
  tr.critical td {{ background: #fef2f2; }}
  tr.critical td:nth-child(3) code {{ color: var(--crit); font-weight: 700; }}
  .meta {{ color: var(--muted); }}
  .check {{ margin-top: 16px; padding: 10px 12px; background: var(--card);
            border: 1px solid var(--line); font-family: ui-monospace, Consolas, monospace; }}
  .check.ok {{ color: var(--ok); }}
  .check.bad {{ color: var(--crit); border-color: var(--crit); }}
  code {{ font-family: ui-monospace, Consolas, monospace; font-size: 12px; }}
  .card {{ background: var(--card); border: 1px solid var(--line); padding: 10px 12px; }}
  .paths {{ font-family: ui-monospace, Consolas, monospace; font-size: 12px;
            word-break: break-all; line-height: 1.7; }}
</style>
</head>
<body>
<main>
  <h1>升级报告&nbsp;&nbsp;{job_id}</h1>
  <div class="meta">{job_name} &middot; 状态 {status} &middot; 发起 {created_at} &middot; {created_by}</div>
  <div class="meta">主控 {controller_host} &middot; 演练（Dry-Run）{dry_run}</div>

  <div class="card" style="margin-top:14px">
    主机数&nbsp;：{hosts}<br>
    设备数&nbsp;：{devices}&nbsp;&nbsp;&nbsp;任务数&nbsp;：{tasks}
  </div>

  <h2>分类计数</h2>
  <table>
    <thead><tr><th>分类</th><th style="text-align:right">数量</th><th></th></tr></thead>
    <tbody>
{count_rows}
    </tbody>
  </table>
  <div class="check {check_class}">{check_line}</div>
  <div class="meta" style="margin-top:8px">
    注：「已跳过」只统计<b>执行期取消</b>的 Task。计划中标记为 SKIP / BLOCK / NO_MATCH /
    UNSUPPORTED 的设备<b>不进入执行队列</b>，故不出现在本表 ——
    它们的结论在计划文件副本（<code>{logs_dir}/plan.yaml</code>）里。
    口径依据：§11.2「计划即依据」，执行集只含 action=UPGRADE 的条目。
  </div>

  <h2>风险项（需人工处置）— {critical_count}</h2>
  <table>
    <thead><tr><th>主机</th><th>设备</th><th>最终状态</th><th>错误码</th><th>失败原因</th><th>逐组件</th><th>处置建议</th><th>现场备份</th></tr></thead>
    <tbody>
{critical_rows}
    </tbody>
  </table>

  <h2>被覆盖的软阻断（须复核）— {forced_count}</h2>
  <table>
    <thead><tr><th>主机</th><th>设备</th><th>错误码</th><th>原因</th><th>操作人</th></tr></thead>
    <tbody>
{forced_rows}
    </tbody>
  </table>

  <h2>产物位置</h2>
  <div class="card paths">
    日志目录&nbsp;：{logs_dir}<br>
    报告目录&nbsp;：{reports_dir}<br>
    备份目录&nbsp;：{backup_dir}
  </div>
</main>
</body>
</html>
"""
