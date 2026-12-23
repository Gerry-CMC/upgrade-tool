"""覆盖率门禁的前置检查 —— 门禁必须"可执行"，否则等于没有。

背景（2026-10-22 实测）：``pyproject.toml`` 里配了
``[tool.coverage.report].fail_under = 80``，``CLAUDE.md`` 也把
``pytest --cov=firmware_manager`` 写成强制门禁，但开发环境 ``.venv`` 里
**没有装 pytest-cov**。此时 pytest 把 ``--cov=...`` 当成未知参数，直接报
``unrecognized arguments: --cov=...``，``fail_under`` 从未参与过任何一次判定 ——
门禁"看起来有、实际不可执行"。

本脚本把这条隐含前提变成一条能跑的检查（配置层 + 环境层）：

    .venv\\Scripts\\python.exe scripts/check_coverage_gate.py

任一不满足则打印**可照做的修复命令**并以非零码退出；都满足才回显将要执行的
``fail_under``。本脚本**不伪造覆盖率**，也不改 ``fail_under`` —— 缺插件就是缺插件。
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

try:  # Python 3.11+ 内置 tomllib；3.10 用 dev extra 声明的 tomli backport。
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - 仅在 3.10 且未装 tomli 时触发
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:  # pragma: no cover - 脚本会据此给出可照做的修复命令
        tomllib = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"

#: 覆盖率门禁的 pip 发行名、需要 import 的插件模块、以及底层覆盖率后端模块。
PLUGIN_DISTRIBUTION = "pytest-cov"
PLUGIN_MODULE = "pytest_cov"
BACKEND_MODULE = "coverage"


def _parse_toml(text: str) -> dict:
    """把 TOML 文本解析成 dict；缺解析器时抛带修复命令的 RuntimeError。"""
    if tomllib is None:  # pragma: no cover - 仅在 3.10 且未装 tomli 时触发
        raise RuntimeError(
            "当前 Python < 3.11 且缺少 tomli（TOML 解析器）。"
            f"请运行 {sys.executable} -m pip install tomli，或用 Python 3.11+ 运行本脚本。"
        )
    return tomllib.loads(text)


def _normalize(requirement: str) -> str:
    """``"pytest-cov>=5.0"`` → ``"pytest-cov"``（PEP 503 粗归一，比对够用）。"""
    return re.split(r"[<>=!;\[ ]", requirement.strip(), maxsplit=1)[0].strip().lower()


def dev_requirements() -> set[str]:
    """返回 ``[project.optional-dependencies].dev`` 里归一化后的包名集合。"""
    data = _parse_toml(PYPROJECT.read_text(encoding="utf-8"))
    items = data["project"].get("optional-dependencies", {}).get("dev", [])
    return {_normalize(item) for item in items}


def fail_under() -> int | None:
    """返回 ``[tool.coverage.report].fail_under``；未配置时返回 ``None``。"""
    data = _parse_toml(PYPROJECT.read_text(encoding="utf-8"))
    return data.get("tool", {}).get("coverage", {}).get("report", {}).get("fail_under")


def module_available(module: str) -> bool:
    """当前解释器能不能 import 指定模块。"""
    return importlib.util.find_spec(module) is not None


def gate_problems() -> list[str]:
    """返回门禁不可执行的原因；空列表表示门禁就绪。"""
    problems: list[str] = []
    if PLUGIN_DISTRIBUTION not in dev_requirements():
        problems.append(
            f"pyproject.toml 的 [project.optional-dependencies].dev 未声明 "
            f"{PLUGIN_DISTRIBUTION}，`pip install -e '.[dev]'` 装不出门禁。"
        )
    if fail_under() is None:
        problems.append("[tool.coverage.report].fail_under 未配置，门禁没有阈值。")
    if not module_available(PLUGIN_MODULE):
        problems.append(
            f"当前解释器 {sys.executable} 缺少 {PLUGIN_MODULE}（{PLUGIN_DISTRIBUTION}）。"
        )
    if not module_available(BACKEND_MODULE):
        problems.append(f"当前解释器缺少 {BACKEND_MODULE}（coverage，覆盖率的执行后端）。")
    return problems


def main() -> int:
    """门禁就绪返回 0；否则打印原因与修复命令、返回 1。"""
    problems = gate_problems()
    threshold = fail_under()
    if not problems:
        print(f"覆盖率门禁就绪：pytest-cov 已安装，fail_under={threshold}。")
        return 0

    lines = [
        "覆盖率门禁不可执行：",
        *(f"  - {problem}" for problem in problems),
        "",
        "修复（任选其一）：",
        f"  {sys.executable} -m pip install {PLUGIN_DISTRIBUTION}",
        f'  {sys.executable} -m pip install -e ".[dev]"',
        "",
        "在装好之前，`pytest --cov=firmware_manager` 会以",
        "`unrecognized arguments: --cov=...` 失败，fail_under 不会生效。",
    ]
    print("\n".join(lines), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
