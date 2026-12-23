"""工作区落点：**绝不在 config/ 里**（现场要求 2026-10-27，无对应 PRD 章节）。

为什么把这一条定死：交付目录里的 `config/` 装的是随包配置模板，而且整个 `_app/` 每次
重建都被整体换掉；工作区里装的是客户的 DB / 日志 / 回滚固件（**不可再生**）。落在
`config/` 里的后果是“客户看不见 + 一次重建全没”。

规则与归属都只有一处：`firmware_manager.paths.default_workspace_root()` —— CLI 的
`--workspace` 缺省值、GUI 的默认值都从它取；交付目录里的启动器再用显式 `--workspace`
把工作区钉到顶层（见 `tests/test_packaging.py` 的启动器断言）。
"""

from __future__ import annotations

import os
from pathlib import Path

from firmware_manager.cli.context import build_context
from firmware_manager.paths import (
    CONFIG_DIR_NAME,
    WORKSPACE_DIR_NAME,
    default_workspace_root,
)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def test_default_workspace_never_lands_inside_config(tmp_path: Path) -> None:
    """配置在 `config/` 里时，工作区与它**平级** —— 不是 `config/workspace`。"""
    root = default_workspace_root(tmp_path / CONFIG_DIR_NAME / "settings.yaml")

    assert root == tmp_path / WORKSPACE_DIR_NAME
    assert CONFIG_DIR_NAME not in root.relative_to(tmp_path).parts


def test_default_workspace_stays_next_to_a_stray_settings_file(tmp_path: Path) -> None:
    """配置不在 `config/` 里时（CLI 指到任意路径），工作区落在配置**旁边**。

    刻意不无脑取“上一级”：那会让 `--settings C:/app/settings.yaml` 把 backup / logs /
    locks 写到 `C:/workspace` —— 正是“凭空造 root 把产物散落到意外位置”的老毛病。
    """
    assert default_workspace_root(tmp_path / "settings.yaml") == tmp_path / WORKSPACE_DIR_NAME


def test_cli_default_workspace_goes_through_the_single_owner(tmp_path: Path) -> None:
    """CLI 不给 `--workspace` 时走的就是这条规则，不是自己再拼一份。"""
    settings = tmp_path / CONFIG_DIR_NAME / "settings.yaml"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("execution:\n  max_hosts: 2\n", encoding="utf-8")

    ctx = build_context(settings)

    assert ctx.layout.root == default_workspace_root(settings)
    assert ctx.layout.root == tmp_path / WORKSPACE_DIR_NAME


def test_this_repository_default_workspace_is_not_in_config() -> None:
    """本仓库自己的默认落点也不能是 `config/workspace`（从源码启动 GUI 用的就是它）。"""
    repo = Path(__file__).resolve().parents[1]

    assert (
        default_workspace_root(repo / CONFIG_DIR_NAME / "settings.yaml")
        == repo / WORKSPACE_DIR_NAME
    )


def test_gui_strips_its_options_before_qt_sees_them() -> None:
    """GUI 与 CLI 用**同名同义**的 `--workspace`；且必须在 Qt 看到之前摘掉。

    Qt 对未知选项不是忽略而是**直接退出**，所以自定义选项必须先移除 —— 连
    `--workspace=DIR` 与“只有旗标没有值”一起钉住。
    """
    from gui.main import _pop_path_option

    args = ["gui", "--workspace", "D:/ws", "--offscreen"]
    assert _pop_path_option(args, "--workspace") == Path("D:/ws")
    assert args == ["gui", "--offscreen"]

    assert _pop_path_option(["--workspace=D:/ws"], "--workspace") == Path("D:/ws")
    assert _pop_path_option(["--offscreen"], "--workspace") is None
    assert _pop_path_option(["--workspace"], "--workspace") is None


def test_gui_window_honours_the_workspace_argument(tmp_path: Path) -> None:
    """`--workspace` 优先于默认规则：交付目录里的启动器就是靠它把工作区钉在顶层。"""
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    settings = tmp_path / CONFIG_DIR_NAME / "settings.yaml"
    pinned = tmp_path / "delivery" / WORKSPACE_DIR_NAME

    assert MainWindow(workspace=pinned)._workspace_root(settings) == pinned
    # 不给就用默认规则 —— 两条路径都必须“不在 config 里”
    assert MainWindow()._workspace_root(settings) == tmp_path / WORKSPACE_DIR_NAME
