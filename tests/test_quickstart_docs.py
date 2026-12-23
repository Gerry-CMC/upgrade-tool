"""《快速上手》拆成 GUI / CLI 两份的护栏（2026-10-14）。

用户口径：**GUI 界面的「快速上手」按钮只打开 GUI 那份指南** —— 只用界面的人
不该翻到一整章用不上的命令；CLI 那份留给脚本 / 自动化用户。

这里钉住三件事：

1. 界面按钮指向 GUI 那份（不是 CLI，也不是已经拆掉的合并版）；
2. GUI 指南里**没有** CLI 专有的命令章节与命令示例（防止有人把命令表塞回来）；
3. CLI 指南**有**那些章节（两份确实是拆开的，不是复制粘贴后忘了填）。

纯文件断言，不构造任何 Qt 对象（无头环境 import PySide6 可能 abort，见项目约定）。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

GUI_MD = ROOT / "快速上手_GUI.md"
CLI_MD = ROOT / "快速上手_CLI.md"
BUILD_PY = ROOT / "gui" / "build.py"
BUILDER = ROOT / "docs" / "_build_quickstart.py"
MAIN_PY = ROOT / "gui" / "main.py"

#: CLI 指南独有的章节标题 —— GUI 指南里出现即说明内容又混回去了。
_CLI_ONLY_SECTIONS = ("## 公共参数与约定", "## 七条命令", "## 命令速查卡")

#: 只在 CLI 指南里出现的命令调用形态（GUI 指南提到命令名作名词可以，作调用不行）。
_CLI_INVOCATION_RE = re.compile(
    r"fwmanager\s+(?:scan|plan|upgrade|distribute|report|job|cleanup)\b"
)


def test_gui_guide_button_opens_the_gui_doc() -> None:
    """界面按钮必须开 ``快速上手_GUI.html`` —— 指向 CLI 或旧合并版都是回归。"""
    text = BUILD_PY.read_text(encoding="utf-8")
    assert '_open_doc("快速上手_GUI.html")' in text, (
        "「快速上手」按钮没有指向 GUI 那份指南（gui/build.py）"
    )
    assert '_open_doc("快速上手.html")' not in text, (
        "「快速上手」按钮还指向已经拆掉的合并版 快速上手.html"
    )


def test_gui_guide_has_no_cli_command_sections() -> None:
    """GUI 指南里不该有 CLI 专有章节，也不该出现命令行调用示例。"""
    text = GUI_MD.read_text(encoding="utf-8")
    for section in _CLI_ONLY_SECTIONS:
        assert section not in text, f"GUI 指南混进了 CLI 章节：{section}"
    hit = _CLI_INVOCATION_RE.search(text)
    assert hit is None, f"GUI 指南出现了命令行调用示例：{hit.group(0) if hit else ''}"


def test_cli_guide_keeps_the_command_sections() -> None:
    """CLI 指南必须真的带着命令章节（拆开后没漏内容）。"""
    text = CLI_MD.read_text(encoding="utf-8")
    for section in _CLI_ONLY_SECTIONS:
        assert section in text, f"CLI 指南缺少章节：{section}"
    assert "## 标准五步" in text


def test_both_guides_are_referenced_by_the_builder() -> None:
    """构建脚本要同时产出两份 HTML，且品牌副标题分得开。"""
    text = BUILDER.read_text(encoding="utf-8")
    assert "快速上手_GUI.md" in text and "快速上手_GUI.html" in text
    assert "快速上手_CLI.md" in text and "快速上手_CLI.html" in text


@pytest.mark.parametrize("name", ["快速上手.md", "快速上手.html"])
def test_old_combined_guide_is_gone(name: str) -> None:
    """旧的合并版不该复活 —— 留着会让人以为 GUI 指南里还有命令表。"""
    assert not (ROOT / name).exists(), f"{name} 又出现了：应已拆成 GUI / CLI 两份"


# ---------------------------------------------------------------------- #
# 打包后的文档定位（2026-10-28：打包版点「快速上手」弹"找不到文档"）
# ---------------------------------------------------------------------- #
def test_doc_candidates_start_at_the_executable_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """候选首项必须是 **exe 所在目录**。

    Nuitka 交付目录是"顶层启动器 + ``_app/`` 里的真程序"，而主模块的 ``__file__``
    在独立产物里是 exe 路径 —— 旧实现用 ``__file__.parents[1]`` 会落到 ``_app``
    的上一级（交付目录顶层），而文档随 ``datas`` 在 ``_app/`` 里，于是打包版必弹
    "找不到文档"。所以这里钉住"先看 exe 旁边"这个口径。
    """
    from gui.presentation import _doc_candidates

    app_dir = tmp_path / "_app"
    app_dir.mkdir()
    fake_exe = app_dir / "FirmwareManager_v0.1.0.exe"
    fake_exe.write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    # PyInstaller 侧没有 _MEIPASS 时也要能跑（没有就不该有这条候选）。
    # 用模块 __dict__ 增删：``sys._MEIPASS`` 不是标准属性，直接取会报未解析引用。
    monkeypatch.delitem(sys.__dict__, "_MEIPASS", raising=False)

    candidates = _doc_candidates("快速上手_GUI.html")

    assert candidates[0] == app_dir / "快速上手_GUI.html"
    assert len(candidates) == len(set(candidates)), f"候选目录重复：{candidates}"


def test_doc_candidates_include_pyinstaller_internal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PyInstaller 6 把随包数据收在 ``_internal/``（运行时是 ``sys._MEIPASS``）。"""
    from gui.presentation import _doc_candidates

    internal = tmp_path / "_internal"
    internal.mkdir()
    monkeypatch.setattr(sys, "executable", str(tmp_path / "FirmwareManager.exe"))
    monkeypatch.setitem(sys.__dict__, "_MEIPASS", str(internal))

    candidates = _doc_candidates("快速上手_GUI.html")

    assert internal / "快速上手_GUI.html" in candidates


def test_open_doc_uses_the_shared_candidate_helper() -> None:
    """「快速上手」按钮的定位口径只能有一处（候选表在 presentation）。"""
    text = MAIN_PY.read_text(encoding="utf-8")
    assert "_doc_candidates(relative)" in text, "_open_doc 没有走统一的候选表"


def test_manual_button_opens_the_gui_manual() -> None:
    """升级配置页要有「用户手册」按钮，直接打开随包的《GUI 用户手册》HTML。

    原先只有「快速上手」按钮，手册只能靠提示语里写死的 `docs/GUI用户手册.html` 路径
    ——交付包里那条路径相对的是 `_app/`，现场照提示找不到文件。
    """
    text = BUILD_PY.read_text(encoding="utf-8")
    assert '"用户手册"' in text, "gui/build.py 里没有「用户手册」按钮"
    assert '_open_doc("docs/GUI用户手册.html")' in text, (
        "「用户手册」按钮没有指向随包的 docs/GUI用户手册.html"
    )
    assert text.count("docs/GUI用户手册.html") == 1, (
        "docs/GUI用户手册.html 在 gui/build.py 里出现了多处：提示语别再写死路径，按钮一处就够"
    )

