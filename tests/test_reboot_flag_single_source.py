"""「机器是否重启」只能有**一个**来源：计划条目（操作员在第 2 步的选择）。

**现场症状**（JOB-20260924T113726）：计划里两条 ``reboot_after_upgrade: false``、
``job.host_reboot_after=0``，srv-003 却照样下发了
``sudo -n bash -c 'nohup shutdown -r now …'``；库里 **78/78** 条 Task 的
``reboot_required`` 恒为 1 —— 这个字段从来没保留过计划值。

**真因**：``TaskRunner._transition`` 会把 ``payload`` 里的 ``reboot_required``
**合并写回 Task**，而 ``_plan_guard()``（→ ``PREFLIGHT``）与 ``_upgrade()``
（→ ``REBOOT_DECISION``）两处 payload 都带了 ``bool(manifest.reboot_required)``。
Linkdata 2230-18i 的 Manifest 声明 ``reboot_required: true``，
于是操作员选的 ``False`` 在开跑几秒后就被覆盖成 ``True``，``_reboot_decision``
读到的自然是 ``True``。

**为什么既有用例没抓到**：``test_runner_e2e.py`` 里 Task 与 Manifest 的该字段
**永远同值**（两个 ``reboot_required`` 一起传），而且它的 ``_plan_guard`` /
``_upgrade`` 是桩 —— 那条 payload 路径一次都没被走过。

本文件钉三件事（每一条都做过负向验证：把旧行为塞回去，用例必须变红）：

1. **行为**：``_transition`` 不认 payload 里的 ``reboot_required``；
2. **行为**：Task=False + Manifest=True 时，真实的 ``_plan_guard`` / ``_upgrade``
   走完仍是 False，``_reboot_decision`` 落 ``DEVICE_PRESENCE_PROBE``（不挂起等重启）；
3. **结构**：``runner.py`` 里任何 payload 字面量都不得再出现这个键（AST 断言）。
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.adapters.base import AdapterContext
from firmware_manager.config import Settings
from firmware_manager.constants import TaskFsmState
from firmware_manager.core.executor.runner import TaskRunner
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.paths import Layout

# 复用 e2e 那份已调好的假执行通道 / Manifest / 设备夹具，避免第二份夹具漂移。
from tests.test_runner_e2e import (
    _DEVICE_ID,
    _HOST_ID,
    _JOB_ID,
    _device,
    _manifest,
    _StubRunner,
)

pytestmark = pytest.mark.failure_scenario


def _runner_tree() -> ast.Module:
    """``runner.py`` 的语法树（用 ``__file__`` 定位，不依赖 CWD）。"""
    import inspect

    source = inspect.getsourcefile(TaskRunner)
    assert source, "取不到 TaskRunner 的源文件 —— 断言会变成假绿灯"
    return ast.parse(Path(source).read_text(encoding="utf-8"))


def _task(*, reboot_required: bool, state: TaskFsmState = TaskFsmState.MATCHING) -> UpgradeTask:
    """一个已经走到 ``MATCHING`` 的 Task（``_advance`` 明确支持中途起始）。"""
    device = _device()
    return UpgradeTask(
        task_id="TASK-001",
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        state=state,
        pci_address=device.pci_address,
        controller_alias=device.controller_index_raw,
        current_version="6.14",
        original_version="6.14",
        target_version="7.20",
        reboot_required=reboot_required,
    )


def _runner(tmp_path: Path) -> _StubRunner:
    """与 ``test_runner_e2e._drive`` 同一套装配，但**不**跑 ``run()``。

    这样可以在任意一跳上单独调用**真实**的 ``_plan_guard`` / ``_upgrade``
    （``_StubRunner`` 覆写了它们，故调用处显式写 ``TaskRunner.xxx(runner, task)``）。
    """
    settings = Settings()
    layout = Layout(root=tmp_path)
    job = UpgradeJob(
        job_id=_JOB_ID,
        name="reboot-single-source",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=(_HOST_ID,),
    )
    device = _device()
    runner = _StubRunner(
        job=job,
        host=Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"),
        device=device,
        settings=settings,
        state=None,  # 不落库：本文件只验状态机与字段
        repo=None,
        layout=layout,
    )
    # Manifest 说"要重启" —— 这是被覆盖的**唯一**来源，故故意与 Task 相反。
    runner._manifest_for_test = _manifest(reboot_required=True)  # type: ignore[attr-defined]
    runner._manifest = runner._manifest_for_test  # type: ignore[attr-defined]
    runner._live_device = device  # type: ignore[attr-defined]
    runner._context_for_test = AdapterContext.build(
        layout=layout, job_id=job.job_id, task_id="TASK-001"
    )  # type: ignore[attr-defined]
    return runner


# ---------------------------------------------------------------------- #
# 1) _transition 不认 payload 里的 reboot_required
# ---------------------------------------------------------------------- #
def test_transition_ignores_reboot_required_in_payload(tmp_path: Path) -> None:
    """``payload`` 只回填"实测值"（目标版本 / firmware_id / sha256），**不含**重启意图。

    负向验证：把 ``"reboot_required"`` 放回 ``_transition`` 的白名单元组，
    本用例立刻变红（Task 会被改成 True）。
    """
    runner = _runner(tmp_path)
    task = _task(reboot_required=False)

    updated = runner._transition(
        task,
        to_state=TaskFsmState.PLAN_GUARD,  # MATCHING → PLAN_GUARD 是合法边
        message="探针",
        payload={"reboot_required": True, "target_version": "9.99"},
    )

    assert updated.target_version == "9.99", "白名单里的实测值仍须回填"
    assert updated.reboot_required is False, (
        "payload 不得改写重启意图 —— 它只该来自计划条目（操作员的选择）"
    )


# ---------------------------------------------------------------------- #
# 2) 真实的 _plan_guard / _upgrade 全链走完仍不重启
# ---------------------------------------------------------------------- #
def test_plan_guard_does_not_stamp_manifest_reboot_required(tmp_path: Path) -> None:
    """``_plan_guard``（→ PREFLIGHT）不得把 Manifest 的 ``reboot_required`` 盖到 Task 上。

    这是**第一处**覆盖点，而且发生在 flash 之前 —— 一旦盖上，后面无论怎么选
    都已经晚了。负向验证：把 payload 那一行加回去，本用例变红。
    """
    runner = _runner(tmp_path)
    task = _task(reboot_required=False)

    guarded = TaskRunner._plan_guard(runner, task)

    assert guarded.state is TaskFsmState.PREFLIGHT, f"应进预检，实际 {guarded.state}"
    assert guarded.reboot_required is False, "计划条目说了不重启，Manifest 的声明不得把它推翻"


def test_upgrade_and_reboot_decision_keep_the_plan_choice(tmp_path: Path) -> None:
    """``_upgrade``（→ REBOOT_DECISION）与 ``_reboot_decision`` 串起来仍不重启。

    端到端口径：Task 的 ``reboot_required`` 从头到尾都是操作员那个 ``False``，
    于是分流走 ``DEVICE_PRESENCE_PROBE``（不挂起、等主机级重启）。
    负向验证：把 ``_upgrade`` 的 payload 加回去 → 这里会挂到 ``REBOOT_PENDING``。
    """
    runner = _runner(tmp_path)
    runner._ensure_ssh()
    # ``_upgrade`` 一进来就把 Task 推到 ``UPGRADING``，故起始态是 ``FLASH_BOUNDARY``
    # （上一步 ``_upload_and_verify`` 的落点）。
    task = _task(reboot_required=False, state=TaskFsmState.FLASH_BOUNDARY)

    flashed = TaskRunner._upgrade(runner, task)

    assert flashed.state is TaskFsmState.REBOOT_DECISION, f"应进重启决策，实际 {flashed.state}"
    assert flashed.reboot_required is False, "flash 成功不得把 Manifest 的重启声明盖进来"

    decided = TaskRunner._reboot_decision(runner, flashed)

    assert decided.state is TaskFsmState.DEVICE_PRESENCE_PROBE, (
        f"选了不重启就该直接做存在性探测，实际 {decided.state}"
    )
    assert decided.state is not TaskFsmState.REBOOT_PENDING


# ---------------------------------------------------------------------- #
# 3) 结构断言：runner.py 里任何 payload 字面量都不得含这个键
# ---------------------------------------------------------------------- #
def _payload_keys(node: ast.AST) -> list[str]:
    """``payload={...}`` 关键字实参里的字符串键（含嵌套 dict）。"""
    keys: list[str] = []
    for child in ast.walk(node):
        if not isinstance(child, ast.keyword) or child.arg != "payload":
            continue
        for inner in ast.walk(child.value):
            if isinstance(inner, ast.Dict):
                keys.extend(
                    key.value
                    for key in inner.keys
                    if isinstance(key, ast.Constant) and isinstance(key.value, str)
                )
    return keys


def test_no_payload_in_runner_carries_reboot_required() -> None:
    """``runner.py`` 全量扫一遍：**没有任何** ``payload`` 字面量带这个键。

    比逐个函数断言更耐用 —— 新增一处转移时也会被这条挡住，不必记得去补用例。
    负向验证：在任一 ``payload={...}`` 里加一行 ``"reboot_required": …``，本用例变红。
    """
    tree = _runner_tree()

    offenders = [key for node in ast.walk(tree) if (keys := _payload_keys(node)) for key in keys]

    assert "reboot_required" not in offenders, (
        "payload 不得再回填 reboot_required —— 它会把计划条目上的操作员选择覆盖掉"
    )


def test_transition_payload_whitelist_excludes_reboot_required() -> None:
    """``_transition`` 的 payload 白名单里也不得有它（结构断言的第二道保险）。"""
    tree = _runner_tree()

    whitelists = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.For)
        and isinstance(node.iter, (ast.Tuple, ast.List))
        and any(
            isinstance(item, ast.Constant) and item.value == "target_version"
            for item in node.iter.elts
        )
    ]

    assert whitelists, "没找到 _transition 的 payload 白名单 —— 断言本身失效了（假绿灯）"
    for node in whitelists:
        names = [
            item.value
            for item in node.iter.elts
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        ]
        assert "reboot_required" not in names, f"白名单里出现了 reboot_required：{names}"
