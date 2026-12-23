"""报告分类互斥与守恒（PRD §13.3 / §20）——硬约束 11。

最终状态**互斥且必居其一**，全部计数之和必须等于 Job 的 Task 总数；
报告末尾输出守恒校验行 ``CHECK : Sum=235 Total=235 OK``，不等即判**报告生成缺陷**
并以非零退出码结束（``EXIT_CONSERVATION_BROKEN``）。

**分母必须是独立来源**（2026-10-22 修复）：此前 ``check_conservation`` 用同一份
``task_list`` 同时算 ``sum(counts)`` 与 ``total=len(task_list)``，两边同源 →
``sum(counts) == total`` 恒成立，``ok`` 永远为 ``True``，``EXIT_CONSERVATION_BROKEN``
是死分支（计划 100 台只落 99 条也打印 ``Sum=99 Total=99 OK``）。现在 Total 由调用方
从一个**与 ``tasks`` 不同的来源**传入（生产路径 = 本 Job 已落库 Task 数）；拿不到独立分母时
显式判「无法核对」，绝不退化成恒真式。

归属边界（易错点）：越过刷写边界后的 ``FAILED`` 计入 **Upgrade Failed**
（回滚功能已停用，``Rollback Failed`` 计数恒为 0）。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Final

from ...constants import FINAL_STATE_REPORT_CATEGORY, ReportCategory
from ...core.models.task import UpgradeTask
from ...errors import ConservationError

__all__ = [
    "ConservationResult",
    "check_conservation",
    "conservation_unverified",
    "count_by_category",
]


#: 已停用的报告分类：回滚链路自 2026-09-29 停用，这两类计数恒为 0，报告也不再输出它们
#: （见 ``reporter._CATEGORY_ORDER``）。
#:
#: ``missing_categories`` 的语义是「本应出现却**真的**缺失的类别」（防止某类静默消失），
#: 把恒为 0 的停用分类也算进去会让每一份报告的缺失集合恒非空，真正的缺失反而被噪声淹没。
_DISABLED_CATEGORIES: Final[frozenset[ReportCategory]] = frozenset(
    {ReportCategory.ROLLBACK_SUCCESS, ReportCategory.ROLLBACK_FAILED}
)

#: 仍有效的报告分类全集（零计数也应成行）。
_ACTIVE_CATEGORIES: Final[tuple[ReportCategory, ...]] = tuple(
    category for category in ReportCategory if category not in _DISABLED_CATEGORIES
)


def count_by_category(tasks: Iterable[UpgradeTask]) -> dict[ReportCategory, int]:
    """按最终状态归类计数（``final_state`` 缺失即抛错——说明有 Task 未闭环）。"""
    counts: Counter[ReportCategory] = Counter()
    for task in tasks:
        if task.final_state is None:
            msg = f"Task {task.task_id} 尚未落 final_state，不得进入报告统计（§13.3 必居其一）"
            raise ConservationError(msg)
        counts[FINAL_STATE_REPORT_CATEGORY[task.final_state]] += 1
    return dict(counts)


@dataclass(frozen=True, slots=True)
class ConservationResult:
    """守恒校验结论（§20 ``CHECK`` 行）。"""

    counts: Mapping[ReportCategory, int]
    #: **独立分母** —— 期望的 Task 条数，必须来自与 ``counts`` 不同的来源。
    total: int
    categories: tuple[ReportCategory, ...] = field(default=_ACTIVE_CATEGORIES)
    #: 独立分母是否可用。``False`` = 无法核对（调用方未给分母 / 有 Task 未闭环）：
    #: 此时 :attr:`ok` 恒为 ``False``，**绝不**退化成 ``counted == len(tasks)`` 的恒真式。
    verified: bool = True
    #: 独立分母的来源（审计：这个 Total 是谁给的）。
    denominator: str = "tasks"
    #: 无法核对时的原因，供 ``CHECK`` 行与调用方诊断。
    note: str = ""

    @property
    def counted(self) -> int:
        return sum(self.counts.values())

    @property
    def ok(self) -> bool:
        """守恒判定：分类计数之和 == **独立分母**。

        ``verified`` 为假（拿不到独立分母或有未闭环 Task）时不得报 OK —— 那正是
        修复前「Sum=99 Total=99 OK」的同义反复。
        """
        return self.verified and self.counted == self.total

    @property
    def missing_categories(self) -> tuple[ReportCategory, ...]:
        """零计数的**有效**类别（已停用的回滚分类不算缺失）。"""
        return tuple(c for c in self.categories if c not in self.counts)

    def check_line(self) -> str:
        if not self.verified:
            reason = self.note or "缺独立分母"
            return f"CHECK             : Sum={self.counted}  Total=?  UNVERIFIED（{reason}）"
        verdict = "OK" if self.ok else "MISMATCH"
        return f"CHECK             : Sum={self.counted}  Total={self.total}  {verdict}"


def check_conservation(
    tasks: Iterable[UpgradeTask],
    *,
    expected_total: int | None = None,
    denominator: str = "调用方未提供独立分母",
) -> ConservationResult:
    """分类求和与**独立分母**比对（约束 11）。

    ``expected_total`` 必须是**与 ``tasks`` 不同来源**的 Task 条数：生产路径用
    :meth:`~firmware_manager.database.repository.Repository.tasks_of_job` 的条数，
    或 :meth:`~firmware_manager.database.repository.Repository.device_ids_in_job` 的去重投影。
    否则 ``len(tasks)`` 与 ``sum(counts)`` 同源，比对是恒真式 —— 修复前正是如此。

    拿不到独立分母时**不判 OK**：结果置 ``verified=False``（``ok`` 为假、
    ``check_line`` 打印 ``UNVERIFIED``）。有 Task 未落 ``final_state`` 时仍抛
    :class:`~firmware_manager.errors.ConservationError`（§13.3 必居其一），
    由调用方决定如何降级（见 :func:`conservation_unverified`）。

    不守恒时由调用方（``report`` 命令 / :func:`~firmware_manager.core.orchestrator.finalize_job`）
    以 :data:`~firmware_manager.constants.EXIT_CONSERVATION_BROKEN` 退出。
    """
    task_list = list(tasks)
    counts = count_by_category(task_list)
    return ConservationResult(
        counts=counts,
        total=expected_total if expected_total is not None else len(task_list),
        verified=expected_total is not None,
        denominator=denominator,
        note="" if expected_total is not None else "调用方未提供独立分母，无法核对",
    )


def conservation_unverified(
    tasks: Iterable[UpgradeTask],
    *,
    expected_total: int,
    denominator: str,
    reason: str,
) -> ConservationResult:
    """守恒校验**无法完成**时的降级结论（未闭环 Task 等）。

    计数只覆盖已闭环的 Task（未闭环的不属于任何分类）；``verified=False`` 保证
    :attr:`ConservationResult.ok` 为假 —— 报告仍要产出（带 ``UNVERIFIED`` 标记），
    但调用方必须以 ``EXIT_CONSERVATION_BROKEN`` 退出，绝不能因为"校验没跑成"就报 OK。
    """
    counts: Counter[ReportCategory] = Counter()
    for task in tasks:
        if task.final_state is not None:
            counts[FINAL_STATE_REPORT_CATEGORY[task.final_state]] += 1
    return ConservationResult(
        counts=dict(counts),
        total=expected_total,
        verified=False,
        denominator=denominator,
        note=reason,
    )
