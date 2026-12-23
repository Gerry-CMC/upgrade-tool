"""§28 GUI 跨平台启动 —— Linux 主控（PRD §22）。

GUI 基于 PySide6，本身是跨平台的；Linux 上真正的坑在**系统层面**：

* Qt 的 xcb 平台插件依赖 ``libxcb-cursor0`` 等系统库（wheel 里没有）；
* 没有 ``DISPLAY`` / ``WAYLAND_DISPLAY`` 时 Qt 会直接 abort，只丢一句
  ``could not connect to display`` —— 对运维毫无价值。

故 :func:`_display_preflight` 在启动前拦一次并给出可执行的处置办法；
``--offscreen`` 供无头环境与自动化冒烟使用。
等宽字体同理：Windows 的 Consolas 在 Linux 上通常不存在，写死会让日志对齐全乱。
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.failure_scenario

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")


@pytest.fixture
def gui(monkeypatch: pytest.MonkeyPatch):
    from gui import main as gui_main

    # 每个用例都从"干净的环境变量"出发：这台开发机可能自带 DISPLAY（Git Bash / WSL）。
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    return gui_main


def test_windows_and_macos_never_blocked(gui) -> None:
    """Windows / macOS 自带窗口系统，不存在这一类 abort。"""
    assert gui._display_preflight("win32") is None
    assert gui._display_preflight("darwin") is None


def test_linux_without_display_is_blocked(gui) -> None:
    """Linux 且两个变量都空 → 给出处置指引（而不是让 Qt 自己 abort）。"""
    hint = gui._display_preflight("linux")

    assert hint is not None
    for keyword in ("DISPLAY", "ssh -X", "--offscreen", "libxcb-cursor0"):
        assert keyword in hint


def test_linux_with_display_is_allowed(gui, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    assert gui._display_preflight("linux") is None

    monkeypatch.delenv("DISPLAY")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    assert gui._display_preflight("linux") is None


def test_explicit_platform_plugin_is_respected(gui, monkeypatch: pytest.MonkeyPatch) -> None:
    """用户已显式指定平台插件（含 --offscreen / 强制 wayland）时不再干预。"""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    assert gui._display_preflight("linux") is None


def test_monospace_family_prefers_platform_font(gui) -> None:
    """选字体走**纯函数**（不构造 Qt 对象）：无头 Linux CI 上也能稳定跑。

    Windows 有 Consolas 就用它；Linux 上通常只有 DejaVu / Liberation。
    """
    assert gui._pick_monospace_family({"Consolas", "DejaVu Sans Mono"}) == "Consolas"
    assert gui._pick_monospace_family({"DejaVu Sans Mono", "Liberation Mono"}) == "DejaVu Sans Mono"
    assert gui._pick_monospace_family({"Liberation Mono"}) == "Liberation Mono"


def test_monospace_family_falls_back_to_generic(gui) -> None:
    """一个候选都没有时退回通用 monospace，而不是返回空串（那样会掉进默认比例字体）。"""
    assert gui._pick_monospace_family(set()) == "monospace"
    assert gui._pick_monospace_family({"微软雅黑", "Arial"}) == "monospace"
