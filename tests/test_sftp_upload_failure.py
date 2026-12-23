"""上传失败要说清"是什么失败"以及"能不能救"（现场：界面上只有一句 ``EOFError``）。

**为什么单开一条**：``SFTPManager.upload`` 原先在 except 分支里写
``short_reason(str(exc)) or exc.__class__.__name__``。paramiko 在链路中断时抛的却是
**没有 message** 的裸 ``EOFError()`` —— ``str(exc) == ""``、``short_reason`` 返回空串，
最后退回类名。现场看到的就是「上传失败：xxx（EOFError）」：既没有原因，也没有
"重连后再传一遍值不值"的依据，分发器只能把整台机器判死。

本文件钉住三件事：

1. 原因来自 :func:`describe_transfer_failure`，不再是类名；
2. ``payload`` 带上可恢复性（``retryable``）与"远端是否留下半截文件"（``partial``）；
3. 判定必须**区分**链路中断与"再传一遍也一样"的失败（权限 / 空间 / 内容不符）。
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
from pathlib import Path
from typing import Any

import pytest

from firmware_manager.paths import Layout
from firmware_manager.transport.sftp import (
    UPLOAD_PARTIAL_KEY,
    UPLOAD_RETRYABLE_KEY,
    SFTPManager,
)

pytestmark = pytest.mark.failure_scenario

_JOB = "JOB-20260926T000000-GERRY-PC-001"
_TASK = "TASK-001"
_FW = b"FIRMWARE-" + b"B" * 4096
_SHA = hashlib.sha256(_FW).hexdigest()


class _RaisingSFTP:
    """``put`` 直接抛指定异常（``None`` = 传成功，用于复校阶段的用例）。"""

    def __init__(self, exc: BaseException | None) -> None:
        self._exc = exc

    def put(self, *_args: Any, **_kwargs: Any) -> None:
        if self._exc is not None:
            raise self._exc


def _manager(task_dir: str, monkeypatch: pytest.MonkeyPatch, exc: BaseException | None):
    """造一个只走到 ``put`` 这一步的 ``SFTPManager``（其余全打桩）。"""
    manager = SFTPManager(ssh=object(), settings=None)  # type: ignore[arg-type]
    manager.set_whitelist_root(task_dir)

    @contextlib.contextmanager
    def _fake_sftp() -> Any:
        yield _RaisingSFTP(exc)

    monkeypatch.setattr(manager, "_sftp", _fake_sftp)
    return manager


def _local_firmware(tmp_path: Path) -> Path:
    path = tmp_path / "firmware.bin"
    path.write_bytes(_FW)
    return path


def test_eof_error_is_reported_as_a_link_interruption_not_a_class_name(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """**本次现场问题的回归**：裸 ``EOFError`` 必须翻成一句人话。"""
    task_dir = Layout(root=workspace).remote_work_dir(_JOB, _TASK)
    manager = _manager(task_dir, monkeypatch, EOFError())

    result = manager.upload(
        _local_firmware(tmp_path), f"{task_dir}/firmware.bin", expected_sha256=_SHA
    )

    assert not result.is_success
    assert "提前关闭" in result.message
    assert "（EOFError）" not in result.message
    assert result.payload[UPLOAD_RETRYABLE_KEY] is True
    assert result.payload[UPLOAD_PARTIAL_KEY] is True
    # 审计字段里也要留下异常类型（原来 raw=str(exc) 在这里是空串）
    assert "EOFError" in (result.raw or "")


def test_permission_failure_is_partial_but_must_not_be_retried(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """权限不足：远端可能留了半截文件（可删），但**再传一遍结果一样**。"""
    task_dir = Layout(root=workspace).remote_work_dir(_JOB, _TASK)
    manager = _manager(task_dir, monkeypatch, PermissionError(errno.EACCES, "Permission denied"))

    result = manager.upload(
        _local_firmware(tmp_path), f"{task_dir}/firmware.bin", expected_sha256=_SHA
    )

    assert "拒绝写入" in result.message
    assert result.payload[UPLOAD_RETRYABLE_KEY] is False
    assert result.payload[UPLOAD_PARTIAL_KEY] is True


def test_verify_only_failure_is_retryable_and_never_marked_partial(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """文件**已经写完**，只是复校取不到值（多半是连接刚断）：可重试，但不是半截文件。"""
    task_dir = Layout(root=workspace).remote_work_dir(_JOB, _TASK)
    manager = _manager(task_dir, monkeypatch, None)
    monkeypatch.setattr(manager, "remote_sha256", lambda _remote: None)

    result = manager.upload(
        _local_firmware(tmp_path), f"{task_dir}/firmware.bin", expected_sha256=_SHA
    )

    assert "远端无法计算哈希" in result.message
    assert result.payload[UPLOAD_RETRYABLE_KEY] is True
    assert result.payload[UPLOAD_PARTIAL_KEY] is False


def test_remote_hash_mismatch_is_not_retried_and_keeps_the_evidence(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """内容对不上：同样的字节再传一遍只会再对不上，而且**不能删**（留证据）。"""
    task_dir = Layout(root=workspace).remote_work_dir(_JOB, _TASK)
    manager = _manager(task_dir, monkeypatch, None)
    monkeypatch.setattr(manager, "remote_sha256", lambda _remote: "0" * 64)

    result = manager.upload(
        _local_firmware(tmp_path), f"{task_dir}/firmware.bin", expected_sha256=_SHA
    )

    assert "远端哈希校验失败" in result.message
    assert result.payload[UPLOAD_RETRYABLE_KEY] is False
    assert result.payload[UPLOAD_PARTIAL_KEY] is False
