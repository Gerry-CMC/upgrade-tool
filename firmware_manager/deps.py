"""运行时依赖自检（PRD §6 / §26）—— **交付物必须开箱即用**。

为什么需要这一层：

所有运行时依赖都声明在 ``pyproject.toml`` 的 ``[project].dependencies`` 里，
装完之后点任何按钮都不该再提示"缺某个包"。但依赖缺失仍会以三种方式发生：

* 用 ``--no-deps`` 或半途中断的安装；
* PyInstaller 打包时漏了 hiddenimports（延迟导入的模块静态分析看不到）；
* 有人手工删了 venv 里的某个包；
* **用户在错的 Python 里跑了 GUI**（PATH 里第一个 ``python`` 跟装包时的不是同一个）——
  这是最容易踩的坑：命令行 ``python --version`` 看到的是 A，但实际跑的是 B，
  B 里没装 openpyxl，于是弹"需要 openpyxl"；
* **换了新版本工具却没重装依赖** —— 依赖清单会随版本变化（``openpyxl`` 就从
  optional extra 挪进过主依赖），旧 venv 不会自己更新。2026-09-20 现场实测：
  用户 venv 里 PySide6 在、openpyxl 不在，正是这条。

所以缺依赖的报错必须**把当前 Python 路径原样打印出来**，让用户能精准定位：
"到底是这个 Python 解释器里缺，还是我搞错了？"
并且 :func:`environment_lines` 要能在**启动时**就把结论摆出来，
而不是等用户点到某个按钮才炸。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Final

__all__ = [
    "ENV_BAD_PREFIX",
    "ENV_OK_PREFIX",
    "MISSING_DEPENDENCY_HINT",
    "PIP_NAME_OF",
    "REQUIRED_DEPENDENCIES",
    "environment_lines",
    "missing_dependencies",
    "pip_name_of",
    "reinstall_hint",
    "requirements_path",
]

#: import 名 → pip 包名。**只有不一致的才需要登记**，
#  否则"依赖声明对不对"的自动核对会因为名字不同而误判（PyYAML 的 import 名是 yaml）。
PIP_NAME_OF: Final[dict[str, str]] = {"yaml": "PyYAML"}


def pip_name_of(module: str) -> str:
    """import 名 → 在 pyproject / requirements.txt 里登记的名字。"""
    return PIP_NAME_OF.get(module, module)


#: (import 名, 用途)。import 名不一定等于 pip 包名（PyYAML → ``yaml``）。
REQUIRED_DEPENDENCIES: Final[tuple[tuple[str, str], ...]] = (
    ("pydantic", "数据模型与 Manifest Schema 校验"),
    ("click", "命令行"),
    ("yaml", "YAML 配置读写"),
    ("paramiko", "SSH / SFTP 通道"),
    ("sqlalchemy", "SQLite 数据库"),
    ("openpyxl", "主机清单 Excel 导入 / 导出模板"),
    ("pyghmi", "主控带外断电冷启动（掉电激活）"),
    ("PySide6", "图形界面"),
)


#: 简易版的缺失提示（不带具体 Python 路径）：用于测试断言。
#: 真正展示给用户的字符串必须用 :func:`reinstall_hint` 生成，
#: 把当前 ``sys.executable`` 带出来 —— 这是判断"我装到了哪个 Python"的关键线索。
MISSING_DEPENDENCY_HINT: Final[str] = (
    "运行环境不完整（缺少必需组件）。本工具的依赖应随安装包一起提供，"
    "出现此提示通常意味着安装被中断过或被手工改动。"
    "请重新执行一键安装（或 pip install -r requirements.txt）后重试。"
)

#: :func:`environment_lines` 首行的状态前缀。调用方（GUI / CLI / 测试）靠它判断
#: 环境是否可用，而不是去猜文案 —— 改文案时不会悄悄改掉判定逻辑。
ENV_OK_PREFIX: Final[str] = "运行环境：✓"
ENV_BAD_PREFIX: Final[str] = "运行环境：✗"


def requirements_path() -> Path | None:
    """定位随工具一起分发的 ``requirements.txt``；找不到返回 ``None``。

    为什么非要绝对路径：修复命令是给**小白**照着粘贴的，而他不知道自己在哪个目录
    （双击启动的 GUI 更是如此）。给相对路径，他执行出来就是"文件不存在"，
    于是又绕回"配环境"的泥潭 —— 这正是这套提示要避免的事。

    从本文件向上逐级找，命中仓库根的 ``requirements.txt``。
    ``pip install`` 的 wheel 分发不带仓库根，此时返回 ``None``，
    调用方退回相对写法（PyInstaller 打包版走的是"重新解压整包"那条路）。
    """
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "requirements.txt"
        if candidate.is_file():
            return candidate
    return None


def _quoted(value: str) -> str:
    """路径含空格时才加引号（``C:\\Program Files`` 不加引号必炸）。"""
    return f'"{value}"' if " " in value else value


def reinstall_hint(
    missing_modules: tuple[str, ...] = (), *, sys_executable: str | None = None
) -> str:
    """生成**带具体 Python 路径**的重装指引。

    不写"pip install xxx"：依赖本就该随工具装好，再缺只可能是环境破坏。
    但**必须把当前 ``sys.executable`` 原样打出来** —— 用户最常见的踩坑是
    "PATH 里第一个 python 跟我装包时用的不是同一个"，给他具体路径他就能秒判。

    ``requirements.txt`` 尽量给**绝对路径**（见 :func:`requirements_path`），
    这样无论用户在哪个目录都能直接粘贴执行。
    """
    target = sys_executable or sys.executable
    requirements = requirements_path()
    requirements_arg = (
        _quoted(str(requirements)) if requirements is not None else "requirements.txt"
    )
    modules_section = ""
    if missing_modules:
        modules_section = f"（当前缺少：{', '.join(missing_modules)}）\n"
    return (
        "运行环境不完整。本工具的依赖应随安装包一起提供，\n"
        "出现此提示通常意味着安装被中断过，或您启动时用的是与安装时不同的 Python。\n"
        f"{modules_section}"
        f"当前 Python：{target}\n"
        f"请在该 Python 对应的环境里执行：\n"
        f"  {_quoted(target)} -m pip install -r {requirements_arg}\n"
        "后重试。"
    )


def environment_lines(*, sys_executable: str | None = None) -> list[str]:
    """启动自检报告（**纯字符串，不碰 Qt** —— GUI / CLI / 测试共用同一份文案）。

    为什么要在**启动时**就报，而不是等用户点到某个按钮：
    缺 ``openpyxl`` 时界面一切正常，用户会一路做到"下载清单模板"才被弹窗打断，
    那时他很难把"环境坏了"和"这个按钮"联系起来，只会以为工具是坏的。

    首行一定是 :data:`ENV_OK_PREFIX` 或 :data:`ENV_BAD_PREFIX` 开头，
    调用方据此决定要不要把状态栏标红。
    """
    missing = missing_dependencies()
    if not missing:
        return [f"{ENV_OK_PREFIX} 完整（{len(REQUIRED_DEPENDENCIES)} 个必需组件齐全）"]
    lines = [f"{ENV_BAD_PREFIX} 不完整，以下组件缺失（相关按钮会失败，请先修复）："]
    lines.extend(f"    - {module}（{purpose}）" for module, purpose in missing)
    lines.extend(
        "  " + line
        for line in reinstall_hint(
            tuple(name for name, _ in missing), sys_executable=sys_executable
        ).splitlines()
    )
    return lines


def missing_dependencies() -> tuple[tuple[str, str], ...]:
    """返回缺失的 (import 名, 用途)；全部齐全时返回空元组。

    只做 ``importlib.util.find_spec`` —— 不真正 import，避免为了自检而付出
    加载 Qt / SQLAlchemy 的启动代价。
    """
    missing: list[tuple[str, str]] = []
    for module, purpose in REQUIRED_DEPENDENCIES:
        try:
            if importlib.util.find_spec(module) is None:
                missing.append((module, purpose))
        except (ImportError, ValueError):
            missing.append((module, purpose))
    return tuple(missing)
