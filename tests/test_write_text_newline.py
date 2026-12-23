"""源码卫生：**凡是 ``write_text`` 必须显式给 ``newline=""``**。

为什么这是一条硬约束（不是风格偏好）：

* 本仓库所有文本产物都钉死 LF（``FirmwareManager/.gitattributes``）。Windows 上
  ``Path.write_text`` 默认走文本模式，会把 ``\\n`` 翻成 ``\\r\\n``；
* 后果一：**整文件 diff 飘红** —— 2026-09-30 实测 `docs/_build_manual.py`
  重建手册后 4033 行全部从 LF 变 CRLF，真正的改动被噪音淹没；
* 后果二（更严重）：``tools/new_vendor.py`` 会**生成代码骨架**、``scripts/*.py``
  会生成完整性清单 —— 这些产物一旦参与 SHA-256 比对，CRLF 就是 2026-09-26
  那次"manifest 整仓拒载"事故的同构复发。

本用例扫全仓 ``firmware_manager/`` / ``gui/`` / ``tools/`` / ``scripts/`` / ``docs/``
下的 ``.py``，只要出现 ``xxx.write_text(...)`` 且**没有** ``newline=`` 关键字就失败。

负向验证：删掉任意一处 ``newline=""``（例如 ``docs/_build_manual.py`` 或
``gui/main.py`` 的导出），本用例立刻变红并点名文件:行号。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.failure_scenario

_ROOT = Path(__file__).resolve().parents[1]

#: 扫描范围（相对仓库根）。只扫产品代码与生成器，不含 tests/。
_SCAN_DIRS = ("firmware_manager", "gui", "tools", "scripts", "docs")

#: 显式豁免：``(相对路径, 行号)``。当前为空 —— 全仓已归零。
#: 若将来确有必须用默认换行的场景（如刻意写 ``\r\n`` 的 Windows 专用文件），
#: 在此登记并写清理由，不要放宽整条规则。
_ALLOWED: set[tuple[str, int]] = set()


def _write_text_calls_without_newline(py: Path) -> list[int]:
    """返回文件里所有缺 ``newline=`` 的 ``write_text`` 调用行号。"""
    tree = ast.parse(py.read_text(encoding="utf-8"))
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            name = func.attr
        elif isinstance(func, ast.Name):
            name = func.id
        else:
            continue
        if name != "write_text":
            continue
        if not any(kw.arg == "newline" for kw in node.keywords):
            lines.append(node.lineno)
    return lines


def _iter_source_files():
    for base in _SCAN_DIRS:
        directory = _ROOT / base
        if not directory.exists():
            continue
        for py in sorted(directory.rglob("*.py")):
            if "__pycache__" in py.parts:
                continue
            yield py


def test_no_write_text_missing_explicit_newline():
    offenders: list[str] = []
    for py in _iter_source_files():
        rel = py.relative_to(_ROOT).as_posix()
        try:
            lines = _write_text_calls_without_newline(py)
        except SyntaxError as exc:
            offenders.append(f"{rel}: 语法错误 {exc}")
            continue
        for lineno in lines:
            if (rel, lineno) in _ALLOWED:
                continue
            offenders.append(f"{rel}:{lineno}")

    assert not offenders, (
        '下列 write_text 调用缺少 newline=""（Windows 会写出 CRLF，破坏 LF 约定）：\n  '
        + "\n  ".join(offenders)
    )
