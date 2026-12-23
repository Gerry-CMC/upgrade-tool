"""覆盖率门禁自检 —— 门禁必须可执行，否则等于没有（B3-17 的一部分）。

背景：``pyproject.toml`` 配了 ``[tool.coverage.report].fail_under = 80``，
``CLAUDE.md`` 把它写成强制门禁；但 2026-10-22 实测开发环境 ``.venv`` 未装
``pytest-cov``，``pytest --cov=firmware_manager`` 直接报
``unrecognized arguments: --cov=...``，``fail_under`` 从未生效。

本文件把"门禁真的能跑"钉成三层断言：

* 配置层：dev extra 必须声明 pytest-cov，``fail_under`` 不许被删或调低；
* 逻辑层：``scripts/check_coverage_gate.py`` 缺插件时必须给出可照做的提示并返回非零；
* 环境层：当前解释器能不能真的跑门禁 —— 缺插件时 **skip 并写明原因与修复命令**，
  而不是静默通过。CI 可置 ``FM_ENFORCE_COVERAGE_GATE=1`` 把它升级为硬失败。

**不**在缺插件时伪造覆盖率，也**不**改 ``fail_under`` 让它"看起来能过"。
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "scripts" / "check_coverage_gate.py"


def _load_guard() -> ModuleType:
    """从脚本路径加载守卫模块（``scripts/`` 不是包，按仓库既有做法动态加载）。"""
    spec = importlib.util.spec_from_file_location("_coverage_gate", GUARD)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dev_extra_declares_pytest_cov() -> None:
    """dev extra 必须声明 pytest-cov —— 否则 ``pip install -e '.[dev]'`` 装不出门禁。"""
    guard = _load_guard()
    assert "pytest-cov" in guard.dev_requirements()


def test_fail_under_is_still_enforced() -> None:
    """``fail_under = 80`` 是门禁阈值，不许被悄悄删掉或调低。"""
    guard = _load_guard()
    assert guard.fail_under() == 80


def test_gate_guard_reports_missing_plugin(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """缺 pytest-cov 时守卫必须报错并给出安装命令，而不是装作门禁存在。"""
    guard = _load_guard()
    monkeypatch.setattr(guard, "module_available", lambda module: False)
    assert guard.main() == 1
    captured = capsys.readouterr()
    assert "覆盖率门禁不可执行" in captured.err
    assert "pytest-cov" in captured.err
    assert "pip install" in captured.err


def test_gate_guard_passes_when_plugin_present(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """插件齐全时守卫必须放行，并回显它将要执行的阈值。"""
    guard = _load_guard()
    monkeypatch.setattr(guard, "module_available", lambda module: True)
    assert guard.main() == 0
    assert "fail_under=80" in capsys.readouterr().out


def test_coverage_gate_is_executable_in_this_environment() -> None:
    """环境层结论：当前解释器能不能真的跑覆盖率门禁。

    缺插件时用 skip 把"门禁不可执行"显式留在测试汇总里（``addopts=-ra`` 会打印原因），
    并附上修复命令；置 ``FM_ENFORCE_COVERAGE_GATE=1`` 则改为硬失败。
    """
    if importlib.util.find_spec("pytest_cov") is not None:
        assert importlib.util.find_spec("coverage") is not None, (
            "有 pytest-cov 却缺 coverage 后端，覆盖率门禁仍不可执行"
        )
        return

    message = (
        "覆盖率门禁当前不可执行：本解释器缺少 pytest-cov。"
        "先运行 `.venv\\Scripts\\python.exe -m pip install pytest-cov`"
        "（或 `pip install -e '.[dev]'`）；在此之前 "
        "`pytest --cov=firmware_manager` 会报 unrecognized arguments，fail_under=80 不生效。"
    )
    if os.environ.get("FM_ENFORCE_COVERAGE_GATE") == "1":
        pytest.fail(message)
    pytest.skip(message)


def test_guard_imports_without_builtin_tomllib(monkeypatch: pytest.MonkeyPatch) -> None:
    """py3.10 没有内置 ``tomllib``（3.11+ 才有）—— 守卫脚本必须能在
    ``tomllib`` 缺失时导入：要么回退到 ``tomli``，要么给出可照做的报错，
    绝不能像 2026-11-19 CI 那样 ``import tomllib`` 直接 ModuleNotFoundError 崩掉。
    """
    import builtins
    import importlib.util

    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object):
        if name == "tomllib":
            raise ModuleNotFoundError("No module named 'tomllib'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    spec = importlib.util.spec_from_file_location("_coverage_gate_no_tomllib", GUARD)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # 导入本身不得因缺 tomllib 而崩溃。
    spec.loader.exec_module(module)
    # 解析路径要么走 tomli（本地若装了），要么在真正解析时报出带 pip 命令的 RuntimeError。
    assert hasattr(module, "dev_requirements")
    assert hasattr(module, "fail_under")
