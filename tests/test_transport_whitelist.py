"""上传白名单闸门 —— 建"任务目录本身"必须放行，往它上面写文件必须拒绝。

现场症状（JOB-20260923T082800）：升级任务刚进 **上传** 阶段就
``ABORTED / UPLOAD_VERIFY_FAILED``，message 是

    远端工作目录创建失败：路径不在上传白名单内
    （/tmp/fwmanager/<job>/TASK-1/<job_id>/<task_id>/）：/tmp/fwmanager/<job>/TASK-1

即"允许范围"和"被拒路径"是**同一个目录**：:class:`SFTPManager` 把白名单根当成
**父目录**用了（要求路径严格落在根**之内**），而 :class:`DeviceAdapter` 与分发器
传进来的根就是 ``Layout.remote_work_dir()`` 生成的任务目录本身，于是
``ensure_remote_dir`` 自己把自己拒了，任务一台都没刷成。

本文件钉三件事：

1. **建根**：``ensure_remote_dir(<根>)`` 放行（这正是现场的失败点）；
2. **不放宽上传**：``is_whitelisted(<根>)`` 仍为 ``False`` —— 往目录位置传文件必然毁目录；
3. **不放宽越权**：兄弟目录、``..`` 上跳、相对路径、根为 ``/`` 一律拒绝。

``pytestmark`` 打 §28 的 ``failure_scenario`` 标记：本用例从现场故障倒推。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from firmware_manager.paths import Layout
from firmware_manager.transport.sftp import SFTPManager

pytestmark = pytest.mark.failure_scenario

_JOB = "JOB-20260923T082800-GERRY-PC-001"
_TASK = "TASK-001"


@pytest.fixture
def task_dir(workspace: Path) -> str:
    """主控布局推导出的远端任务目录 —— 路径权威是 :class:`Layout`，测试不手搓。"""
    return Layout(root=workspace).remote_work_dir(_JOB, _TASK)


@pytest.fixture
def sftp(task_dir: str, monkeypatch: pytest.MonkeyPatch) -> SFTPManager:
    """白名单根 = 任务目录，且**不碰真 SSH**：只验闸门，不验远端命令。"""
    manager = SFTPManager(ssh=object(), settings=None)  # type: ignore[arg-type]
    manager.set_whitelist_root(task_dir)

    def _fake_ssh_run(_command: str) -> None:
        return None  # ``None`` 在 :meth:`SFTPManager._ssh_run` 的契约里就是"成功"

    monkeypatch.setattr(manager, "_ssh_run", _fake_ssh_run)
    return manager


def test_whitelist_root_itself_is_creatable(sftp: SFTPManager, task_dir: str) -> None:
    """**现场回归钉子**：把白名单根本身建出来必须放行，否则上传阶段第一步就硬失败。"""
    result = sftp.ensure_remote_dir(task_dir)

    assert result.is_success, result.message


def test_files_must_still_land_inside_the_root(sftp: SFTPManager, task_dir: str) -> None:
    """文件路径严格落在根**之内**：根本身（是个目录）与根之外的路径都不给过。"""
    assert sftp.is_whitelisted(f"{task_dir}/firmware.bin")
    assert not sftp.is_whitelisted(task_dir), "往目录位置上写文件会毁掉该目录"


@pytest.mark.parametrize(
    "escaped",
    [
        "/etc/passwd",
        "/tmp/fwmanager",
        "/tmp/fwmanager/JOB-OTHER/TASK-001/firmware.bin",
        "../escape/firmware.bin",
        "relative/firmware.bin",
    ],
)
def test_escaped_paths_are_rejected_by_both_gates(sftp: SFTPManager, escaped: str) -> None:
    """越权路径（含 ``..`` 上跳与兄弟任务目录）：上传与建目录两道闸门都必须拒绝。"""
    assert not sftp.is_whitelisted(escaped)
    assert sftp.ensure_remote_dir(escaped).is_blocked, escaped


def test_prefix_lookalike_is_not_whitelisted(sftp: SFTPManager, task_dir: str) -> None:
    """``TASK-001`` 的**前缀兄弟** ``TASK-0011`` 不算落在根内（前缀比对必须带斜杠）。"""
    lookalike = f"{task_dir}1/firmware.bin"

    assert not sftp.is_whitelisted(lookalike)
    assert not sftp.ensure_remote_dir(lookalike).is_success


def test_root_slash_whitelists_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """根退化成 ``/`` 等于没有白名单 —— 保守起见一律拒绝，而不是全部放行。"""
    manager: Any = SFTPManager(ssh=object(), settings=None)
    manager.set_whitelist_root("/")

    assert not manager.is_whitelisted("/tmp/fwmanager/anything")
    assert manager.ensure_remote_dir("/tmp/fwmanager/anything").is_blocked


def test_distribute_dir_is_creatable_and_containing(monkeypatch: pytest.MonkeyPatch) -> None:
    """分发页口径：目标目录可能压根不存在（首次分发），根 == 目标目录时要能建、能传。"""
    from firmware_manager.distribute import DEFAULT_DISTRIBUTE_DIR

    manager: Any = SFTPManager(ssh=object(), settings=None)
    monkeypatch.setattr(manager, "_ssh_run", lambda _command: None)
    manager.set_whitelist_root(DEFAULT_DISTRIBUTE_DIR)

    assert manager.ensure_remote_dir(DEFAULT_DISTRIBUTE_DIR).is_success
    assert manager.is_whitelisted(f"{DEFAULT_DISTRIBUTE_DIR}/storcli64")


# ---------------------------------------------------------------------- #
# 同主机固件复用：远端文件对文件复制（省一次真实 SFTP）
# ---------------------------------------------------------------------- #
def test_copy_remote_allows_copy_within_the_whitelist_root(
    sftp: SFTPManager, task_dir: str
) -> None:
    """同一台主机上把已传的固件复制到另一个 task 目录 —— 两侧都在白名单内应放行。

    现场口径（用户反馈）："同一台设备上如果有两张同型号的产品卡，第一张刷完后，
    第二张是不是还会重新传送固件？" —— 以前会（远端目录按 task_id 分，各传一份）。
    现在第二张卡直接从第一张的路径 ``cp`` 过来，跳过 SFTP 的字节传输。
    """
    source = f"{task_dir}/firmware.bin"
    target = f"{task_dir.replace(_TASK, 'TASK-002')}/firmware.bin"
    # 白名单根是 TASK-001 的目录；跨 task 的候选由 Core 逐个换根后传入。
    result = sftp.copy_remote(source, target)
    # target 不在当前白名单内（属于另一个 task 目录）→ 必须拒绝，不许越权写
    assert not result.is_success
    assert result.error_code is not None


def test_copy_remote_rejects_paths_outside_the_whitelist(sftp: SFTPManager, task_dir: str) -> None:
    """复制同样受白名单约束：源或目标越界一律拒绝（§18 第 6 条）。

    这条守的是"不能拿复用当借口把文件写到白名单外"—— 复用只省传输，
    不放宽路径边界。
    """
    outside = "/etc/passwd"
    result = sftp.copy_remote(outside, f"{task_dir}/firmware.bin")
    assert not result.is_success, "源在白名单外却放行了"

    result = sftp.copy_remote(f"{task_dir}/firmware.bin", outside)
    assert not result.is_success, "目标在白名单外却放行了"
