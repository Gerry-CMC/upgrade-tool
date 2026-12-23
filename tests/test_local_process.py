"""``run_local`` —— 本地子进程不许弹控制台窗口（2026-10-14 现场缺陷回归）。

现场现象：主控把工具打成 ``FirmwareManager.exe``（``packaging/FirmwareManager.spec``
里 ``console=False``，进程没有控制台）后，被控机重启期间主控机上每隔半分钟闪一次
cmd ping 黑窗。根因不是"没捕获输出"，而是起子进程时**漏了** ``CREATE_NO_WINDOW``：
父进程没有控制台可继承，Windows 就给控制台子程序（``ping.exe`` / ``ipmitool.exe``）
新分配一个窗口 —— ``capture_output=True`` 只重定向标准流，拦不住窗口分配。

所以这里钉住 ``run_local`` 的三件事：

1. Windows 上必须带 ``CREATE_NO_WINDOW``（闪窗的**充分**修复）；
2. 标准流永远抓回来（``capture_output``）、永不经过 shell；
3. 真起一次 ping 也能同时满足 1 与 2（避免"参数写了但互相冲突"）。
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

import pytest

from firmware_manager import local_process
from firmware_manager.local_process import run_local

#: 与 ``subprocess.CREATE_NO_WINDOW`` 同值；写成字面量才能证明"确实传了这个数"，
#: 而不是"跟着被测代码一起抄了同一个常量"。
_CREATE_NO_WINDOW = 0x08000000


@pytest.fixture
def recorded_run(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """替掉 ``subprocess.run``，把实参记下来 —— 不真的起进程。"""
    seen: dict[str, Any] = {}

    def fake_run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        seen["command"] = command
        seen["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(local_process.subprocess, "run", fake_run)
    return seen


def test_windows_hides_the_console_window(recorded_run: dict[str, Any]) -> None:
    """Windows 上必须用 ``CREATE_NO_WINDOW`` —— 这正是本次缺陷漏掉的一行。"""
    run_local(["ping", "10.0.0.11"], timeout=10)

    if os.name == "nt":
        assert recorded_run["kwargs"]["creationflags"] == _CREATE_NO_WINDOW
    else:
        # POSIX 的 subprocess 要求该参数为 0；不给参数比给 0 更明确。
        assert "creationflags" not in recorded_run["kwargs"]


def test_always_captures_output_without_a_shell(recorded_run: dict[str, Any]) -> None:
    """捕获输出 + ``shell=False`` 是本模块的固定口径，调用方不能改。"""
    run_local(["ping", "10.0.0.11"], timeout=10)

    kwargs = recorded_run["kwargs"]
    assert kwargs["capture_output"] is True
    assert kwargs["shell"] is False
    assert kwargs["check"] is False
    assert kwargs["timeout"] == 10
    assert kwargs["text"] is False


def test_text_mode_is_passed_through(recorded_run: dict[str, Any]) -> None:
    """``ipmitool`` 那条路要 ``text=True``（调用方读 ``stdout`` 字符串）。"""
    run_local(["ipmitool", "chassis", "power", "status"], timeout=15, text=True)

    assert recorded_run["kwargs"]["text"] is True


@pytest.mark.skipif(os.name != "nt", reason="CREATE_NO_WINDOW 是 Windows 语义")
def test_real_ping_runs_captured_and_headless() -> None:
    """真起一次 ping：``CREATE_NO_WINDOW`` 与重定向输出必须能同时成立。"""
    completed = run_local(["ping", "-n", "1", "-w", "2000", "127.0.0.1"], timeout=10)

    assert completed.returncode == 0
    assert isinstance(completed.stdout, bytes)  # 未开 text → 原始字节
