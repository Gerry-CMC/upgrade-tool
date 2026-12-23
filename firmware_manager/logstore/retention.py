"""``RetentionPolicy`` —— 产物保留与**未闭环 Job 豁免**（PRD §12 / §19.1 R33）。

大批量场景下 ``backup/`` 持续膨胀，须配置保留周期（默认最近 N 个 Job 或 D 天）。
但**清理前必须做豁免判定**：

1. 该 Job 内存在**未闭环 Task**（``ROLLBACK_FAILED`` / ``DEVICE_LOST`` / ``HOST_UNREACHABLE`` /
   ``CONFIG_DRIFT`` 等需人工介入态）→ **该 Job 的 backup / logs / reports 全部禁止清理**；
2. 人工回滚（``fwmanager rollback``）依赖的正是这些转储镜像与配置快照，
   按时间无脑清理会在人工处置完成前销毁唯一依据；
3. 清理动作须先输出"将删除 / 因豁免保留"清单，支持 ``--dry-run``；豁免清单写入清理日志。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Final

from ..config import RetentionSettings
from ..core.state.state_manager import StateManager

__all__ = ["CleanupPlan", "RetentionPolicy"]

#: 受保留策略管辖的产物子目录（§12 R33："backup / logs / reports 全部禁止清理"）。
_PROTECTED_SUBDIRS: Final[tuple[str, ...]] = ("backup", "logs", "reports")


@dataclass(frozen=True, slots=True)
class CleanupPlan:
    """清理预演结果（``--dry-run`` 的直接输出）。"""

    to_delete: tuple[Path, ...] = ()
    exempt: tuple[tuple[Path, str], ...] = ()  # (路径, 豁免原因)

    @property
    def delete_count(self) -> int:
        return len(self.to_delete)

    @property
    def exempt_count(self) -> int:
        return len(self.exempt)

    def render(self) -> str:
        """``将删除 N 项 / 因豁免保留 M 项`` + 明细（§12 第 3 条）。"""
        lines = [
            f"将删除 {self.delete_count} 项 / 因豁免保留 {self.exempt_count} 项",
            "-" * 56,
        ]
        if self.to_delete:
            lines.append("将删除:")
            lines.extend(f"  {path}" for path in self.to_delete)
        else:
            lines.append("将删除:  （无）")

        if self.exempt:
            lines.append("因豁免保留:")
            lines.extend(f"  {path}  <- {reason}" for path, reason in self.exempt)
        else:
            lines.append("因豁免保留:  （无）")
        return "\n".join(lines)


class RetentionPolicy:
    def __init__(
        self, *, settings: RetentionSettings, state: StateManager, workspace_root: Path
    ) -> None:
        self._settings = settings
        self._state = state
        self._root = Path(workspace_root)

    # ------------------------------------------------------------------
    # 豁免判定（唯一判据来源）
    # ------------------------------------------------------------------
    def is_exempt(self, job_id: str) -> tuple[bool, str]:
        """``(是否豁免, 原因)`` —— 依据 State Manager 的未闭环 Task 判定（§12 R33）。"""
        try:
            # ``job_is_closed`` 是唯一判据入口：它已覆盖 ROLLBACK_FAILED /
            # DEVICE_LOST / HOST_UNREACHABLE / CONFIG_DRIFT 等需人工介入态。
            closed = self._state.job_is_closed(job_id)
        except Exception as exc:
            # 判定失败时**必须按豁免处理**：误删回滚固件不可恢复，
            # 误留只是占磁盘。默认方向只能偏向保守（§12 第 1 条）。
            return True, f"豁免判定失败（保守保留）：{type(exc).__name__}: {exc}"

        if closed:
            return False, ""
        return (
            True,
            "存在未闭环 Task（需人工介入，现场处置依赖该 Job 的转储镜像与配置快照）",
        )

    # ------------------------------------------------------------------
    # 计划
    # ------------------------------------------------------------------
    def build_plan(
        self, *, keep_jobs: int | None = None, keep_days: int | None = None
    ) -> CleanupPlan:
        """按保留策略圈定候选，再对每个候选 Job 做豁免判定（**默认 dry-run 语义**）。"""
        keep_jobs = self._settings.keep_jobs if keep_jobs is None else keep_jobs
        keep_days = self._settings.keep_days if keep_days is None else keep_days
        if keep_jobs < 1:
            msg = f"keep_jobs 必须 >= 1：{keep_jobs!r}"
            raise ValueError(msg)
        if keep_days < 1:
            msg = f"keep_days 必须 >= 1：{keep_days!r}"
            raise ValueError(msg)

        # 候选按创建时间倒序 → 前 keep_jobs 个 Job 一律保留（"最近 N 个"义务）。
        job_ids = self._state.known_job_ids()
        retained_by_count = set(job_ids[:keep_jobs])
        cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)

        to_delete: list[Path] = []
        exempt: list[tuple[Path, str]] = []

        for job_id in job_ids:
            directories = self._job_artifacts(job_id)
            existing = [d for d in directories if d.is_dir()]
            if not existing:
                continue

            # ① 计数保留：最近 N 个 Job 直接跳过（不算豁免，不算删除）。
            if job_id in retained_by_count:
                continue

            # ② 时间保留：仍在 keep_days 窗口内 → 不清理。
            last_touched = self._last_activity(existing)
            if last_touched is not None and last_touched >= cutoff:
                continue

            # ③ 豁免判定：未闭环 Job 一律保留，逐目录登记原因。
            is_exempt, reason = self.is_exempt(job_id)
            if is_exempt:
                exempt.extend((directory, reason) for directory in existing)
                continue

            to_delete.extend(existing)

        return CleanupPlan(
            to_delete=tuple(sorted(to_delete)),
            exempt=tuple(sorted(exempt, key=lambda item: str(item[0]))),
        )

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    def apply(self, plan: CleanupPlan, *, dry_run: bool = True) -> CleanupPlan:
        """执行删除；``dry_run=True``（默认）只回显。豁免项**永不删除**，无关闭开关。"""
        if dry_run:
            return plan

        deleted: list[Path] = []
        for path in plan.to_delete:
            if not path.is_dir():
                continue
            # 二次核验：计划生成到执行之间可能有新 Task 落入该 Job（长窗口场景）。
            # 从不信任"计划已做过判定"——计划是快照，豁免是**当下**事实。
            job_id = self._job_id_of(path)
            if job_id is None:
                # 无法归属到任何 Job 的目录不动：宁可占磁盘，不误删证据。
                continue
            is_exempt, _ = self.is_exempt(job_id)
            if is_exempt:
                continue
            shutil.rmtree(path)
            deleted.append(path)

        return CleanupPlan(to_delete=tuple(deleted), exempt=plan.exempt)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _job_artifacts(self, job_id: str) -> list[Path]:
        """该 Job 在三类产物目录下的路径（存在与否由调用方判断）。"""
        return [self._root / subdir / job_id for subdir in _PROTECTED_SUBDIRS]

    def _job_id_of(self, path: Path) -> str | None:
        """从 ``<root>/<subdir>/<job_id>`` 反推 job_id，非法布局返回 ``None``。"""
        try:
            relative = path.relative_to(self._root)
        except ValueError:
            return None
        parts = relative.parts
        if len(parts) != 2 or parts[0] not in _PROTECTED_SUBDIRS:
            return None
        return parts[1]

    @staticmethod
    def _last_activity(directories: list[Path]) -> datetime | None:
        """目录树中最新一次修改时间（无文件则用目录自身 mtime）。"""
        latest: float | None = None
        for directory in directories:
            try:
                mtime = directory.stat().st_mtime
            except OSError:
                continue
            if latest is None or mtime > latest:
                latest = mtime
            for child in directory.rglob("*"):
                try:
                    child_mtime = child.stat().st_mtime
                except OSError:
                    continue
                if child_mtime > latest:
                    latest = child_mtime
        if latest is None:
            return None
        return datetime.fromtimestamp(latest, tz=timezone.utc)
