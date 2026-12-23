"""《GUI 用户手册》的护栏。

这份手册是**只讲图形界面**的那一份：逐页签、逐对话框、逐参数。
钉住四件事，防止它悄悄退化成别的东西：

1. 文件在，且覆盖了七个页签与「参数 / 注意事项」两类章节；
2. **不出现命令行调用示例**（它是 GUI 手册，命令在《快速上手 · CLI》里）；
3. 渲染出的 HTML 是**新版本**（含只有新章节才有的措辞，防止忘了重建）；
4. 随包分发（`packaging/FirmwareManager.spec` 里登记了它）。

纯文件断言，不构造 Qt 对象。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

MD = ROOT / "docs" / "GUI用户手册.md"
HTML = ROOT / "docs" / "GUI用户手册.html"
SPEC = ROOT / "packaging" / "FirmwareManager.spec"

#: 只在 CLI 指南里才该出现的调用形态。
_CLI_INVOCATION_RE = re.compile(
    r"fwmanager\s+(?:scan|plan|upgrade|distribute|report|job|cleanup)\b"
)

#: 必须有的大章节（少了就说明内容被删/被合并回别的文档）。
_REQUIRED_SECTIONS = (
    "## 第 5 章 八个页签详解",
    "## 第 6 章 对话框与参数详解",
    "## 第 7 章 关键机制与注意事项",
)

#: 七个页签一个都不能漏讲。
_REQUIRED_PAGES = (
    "升级配置",
    "Dashboard",
    "主机",
    "设备",
    "升级 Job",
    "任务执行",
    "驱动",
    "日志",
)


def test_gui_manual_exists_and_covers_every_tab() -> None:
    assert MD.is_file(), "docs/GUI用户手册.md 不见了"
    text = MD.read_text(encoding="utf-8")
    for section in _REQUIRED_SECTIONS:
        assert section in text, f"GUI 手册缺少章节：{section}"
    for page in _REQUIRED_PAGES:
        assert page in text, f"GUI 手册没讲这个页签：{page}"


def test_gui_manual_keeps_the_parameter_tables() -> None:
    """参数表是这份手册的核心价值：默认值 / 范围 / 何时改 都要在。"""
    text = MD.read_text(encoding="utf-8")
    for needle in (
        "execution.max_hosts",
        "timeout.reboot_timeout",
        "timeout.ac_power_off_timeout",
        "execution.distribute_dir",
        "retention.keep_jobs",
    ):
        assert needle in text, f"GUI 手册的参数表缺少：{needle}"
    assert "默认值" in text and "何时改" in text


def test_gui_manual_stays_gui_only() -> None:
    hit = _CLI_INVOCATION_RE.search(MD.read_text(encoding="utf-8"))
    assert hit is None, f"GUI 手册出现了命令行调用示例：{hit.group(0) if hit else ''}"


def test_gui_manual_html_is_rebuilt() -> None:
    """HTML 必须含只有正文才有的措辞 —— 忘了重建时这条会红。"""
    assert HTML.is_file(), "docs/GUI用户手册.html 没生成"
    html = HTML.read_text(encoding="utf-8")
    for needle in ("主控并发上限明细", "等待系统启动", "参数设置"):
        assert needle in html, f"HTML 不是最新版（缺 {needle}）：请重跑 docs/_build_manual.py"


def test_gui_manual_is_shipped() -> None:
    spec = SPEC.read_text(encoding="utf-8")
    assert "docs/GUI用户手册.html" in spec, "GUI 手册没随包分发：装完的用户看不到它"
