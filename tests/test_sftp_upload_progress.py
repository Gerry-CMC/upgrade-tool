"""SFTP 上传的流式进度回调（PRD §18 / 现场反馈：大固件包上传期间界面\"像卡住了\"）。

**为什么这条要单测**：``SFTPManager.upload`` 原先对 ``sftp.put`` 只传位置参数，
Paramiko 的 ``callback(transferred, total)`` 因此**永远拿不到** —— 上百 MB 的固件包
在弱网上传几十分钟，界面上只能干等，用户分不清\"还在传\"和\"已经死了\"。
加上回调之后，这条链必须钉住三件事：

1. 回调**确实被转发**到 ``put``（不是自己内部消化掉）；
2. **没给回调时不影响**现有链路（``put`` 的 ``callback`` 默认 ``None``）；
3. 回调转发**不能削弱**哈希与白名单闸门 —— 进度上报是旁路，不是第二条写入路径。
"""

from __future__ import annotations

import contextlib
import hashlib
from pathlib import Path
from typing import Any

import pytest

from firmware_manager.paths import Layout
from firmware_manager.transport.sftp import SFTPManager

pytestmark = pytest.mark.failure_scenario

_JOB = "JOB-20260926T000000-GERRY-PC-001"
_TASK = "TASK-001"
_FW = b"FIRMWARE-" + b"A" * 4096


class _FakeSFTP:
    """只记录 ``put`` 收到了什么，不碰网络。"""

    def __init__(self) -> None:
        self.puts: list[dict[str, Any]] = []

    def put(self, local: str, remote: str, **kwargs: Any) -> None:
        self.puts.append({"local": local, "remote": remote, "callback": kwargs.get("callback")})


@pytest.fixture
def task_dir(workspace: Path) -> str:
    """主控布局推导出的远端任务目录 —— 路径权威是 :class:`Layout`，测试不手搓。"""
    return Layout(root=workspace).remote_work_dir(_JOB, _TASK)


@pytest.fixture
def manager(task_dir: str, monkeypatch: pytest.MonkeyPatch) -> tuple[SFTPManager, _FakeSFTP]:
    """白名单 = 任务目录；``_sftp`` 与 ``remote_sha256`` 全部打桩（不碰真 SSH）。"""
    fm = SFTPManager(ssh=object(), settings=None)  # type: ignore[arg-type]
    fm.set_whitelist_root(task_dir)

    fake = _FakeSFTP()

    @contextlib.contextmanager
    def _fake_sftp() -> Any:
        yield fake

    monkeypatch.setattr(fm, "_sftp", _fake_sftp)
    # 上传成功与否只由 put 是否抛异常决定；远端复算按"与本地一致"打桩。
    monkeypatch.setattr(fm, "remote_sha256", lambda _remote: hashlib.sha256(_FW).hexdigest())
    return fm, fake


def _firmware(tmp_path: Path) -> Path:
    path = tmp_path / "firmware.bin"
    path.write_bytes(_FW)
    return path


def test_callback_is_forwarded_to_paramiko_put(
    manager: tuple[SFTPManager, _FakeSFTP], task_dir: str, tmp_path: Path
) -> None:
    """给定回调时必须原样交给 ``put`` —— 这是"能报进度"的唯一通路。"""
    fm, fake = manager
    seen: list[tuple[int, int]] = []

    def _report(transferred: int, total: int) -> None:
        seen.append((transferred, total))

    result = fm.upload(
        _firmware(tmp_path),
        f"{task_dir}/firmware.bin",
        expected_sha256=hashlib.sha256(_FW).hexdigest(),
        callback=_report,
    )

    assert result.is_success, result.message
    assert len(fake.puts) == 1
    assert fake.puts[0]["callback"] is _report, "回调必须原样转发给 put"


def test_without_callback_upload_still_works(
    manager: tuple[SFTPManager, _FakeSFTP], task_dir: str, tmp_path: Path
) -> None:
    """不给回调（既有全部调用点）必须**零行为变化** —— 进度是旁路，不是主链。"""
    fm, fake = manager

    result = fm.upload(
        _firmware(tmp_path),
        f"{task_dir}/firmware.bin",
        expected_sha256=hashlib.sha256(_FW).hexdigest(),
    )

    assert result.is_success, result.message
    assert fake.puts[0]["callback"] is None


def test_progress_does_not_weaken_hash_gate(
    manager: tuple[SFTPManager, _FakeSFTP], task_dir: str, tmp_path: Path
) -> None:
    """带回调**不豁免**本地哈希校验 —— 进度上报不能变成绕过约束 9 的侧门。"""
    fm, fake = manager

    result = fm.upload(
        _firmware(tmp_path),
        f"{task_dir}/firmware.bin",
        expected_sha256="0" * 64,  # 故意错
        callback=lambda *_args: None,
    )

    assert not result.is_success
    assert not fake.puts, "本地哈希不过就根本不该开始传"
