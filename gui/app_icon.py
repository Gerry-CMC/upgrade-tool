"""应用图标与 Windows 任务栏身份 —— "Windows 眼里的这个程序是谁、长什么样"。

两件事放同一个模块，是因为它们在同一条症状链上：

* :func:`app_icon_path` / :func:`app_icon` 是"脸"：把 ``gui/resources/app.ico``
  按**程序真实位置**找出来（冻结后主模块的 ``__file__`` 是 exe 路径，不能拿它推目录）。
* :func:`pin_taskbar_identity` 是"身份证"：显式设进程的 AppUserModelID。不设时，
  任务栏那张按钮的身份由**启动它的进程**推导；而本工具的交付形态恰好是"薄启动器
  拉起 ``_app/`` 里的真 exe、启动器随即退出"（见 ``CLAUDE.md`` 打包一节），
  按钮于是没有稳定的主人，图标退回系统默认方块 —— **脸画得再对，也要有人认得这张脸**。

2026-10-28 现场：窗口图标这一侧实测已经是对的（``WM_GETICON`` 取回来的就是 ``app.ico`` 里
对应尺寸的那一帧，``ICON_BIG``=32x32 帧 475 色 / ``ICON_SMALL``=16x16 帧 153 色，与 ICO 内的
473/155 色逐帧对上），任务栏按钮却仍是系统默认方块 —— 差异只可能在 shell 那一侧：
本工具的交付形态是**非 shell 启动**（薄启动器 ``CreateProcess`` 拉起真 exe、启动器当即退出），
进程拿不到 shell 派生的 AppUserModelID，按钮身份只能由那个已经退出的启动器推导。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from PySide6.QtGui import QIcon

from gui.presentation import _doc_candidates

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication

#: 随包图标相对"程序真实位置"的路径（``datas`` 的目标目录 + 文件名）。
APP_ICON_RELATIVE = "gui/resources/app.ico"

#: 任务栏 / "固定到任务栏"用的进程身份。**它就是那条固定记录的键**：
#: 改一次等于换一张身份证，用户原先固定的一项会变成另一个按钮。
APP_USER_MODEL_ID = "FirmwareManager.UpgradeTool"


def app_icon_path() -> Path | None:
    """图标文件的实际路径；找不到返回 ``None``。

    **不能算 ``Path(__file__).parent / "resources"``**：冻结后**主模块**的
    ``__file__`` 是 exe 路径（Nuitka 独立产物 ``file_reference_mode=runtime``），
    会算到 ``_app/resources`` —— 而图标随 ``datas`` 收在 ``_app/gui/resources``
    （PyInstaller 则在 ``_internal/gui/resources``）。症状是"打包版窗口/任务栏图标
    静默退回 Qt 默认图，源码跑却正常"（2026-10-28 修）。

    候选口径复用随包文档那一套（:func:`gui.presentation._doc_candidates`）——
    "按程序真实位置找随包数据"只留这一个实现，不再另立第二套路径推导。
    """
    for candidate in _doc_candidates(APP_ICON_RELATIVE):
        if candidate.is_file():
            return candidate
    return None


#: 最近一次 :func:`app_icon` 失败的原因（成功为 ``None``）。
#:
#: 为什么要有它：交付形态是**窗口化冻结产物**，``sys.stderr`` 是 ``None``
#: （2026-10-30 实测：连 ``QT_DEBUG_PLUGINS=1`` 的输出都到不了父进程），
#: 只写 stderr 等于没写。GUI 启动后把它显示到状态栏并记进日志，
#: 现场才不会只看到"一个方块"却查不出原因。
_last_problem: str | None = None


def last_problem() -> str | None:
    """最近一次 :func:`app_icon` 失败的原因；成功时为 ``None``。"""
    return _last_problem


def app_icon() -> QIcon | None:
    """应用/窗口图标（标题栏、任务栏、所有对话框共用同一份）。

    找不到文件、或文件找到了但 **Qt 一个尺寸都解不出来**（图标损坏 / ICO 解码插件
    没随包）都不阻断启动，但一定要说出来 —— 两种情况的外观完全一样（窗口与任务栏
    退回 Qt 默认方块占位图），而 2026-10-28 那次回归的教训正是"静默退回"：现场只
    看到图标不对，看不到原因。

    ``QIcon`` 是**惰性**的：``QIcon(path)`` 构造成功不等于读得出来，所以这里必须
    显式查 ``isNull()`` —— 2026-10-30 之前只查"文件在不在"，一个坏图标会一路静默
    走到方块。

    图标由 ``packaging/make_icon.py`` 生成，改样式重跑那个脚本即可；它必须随
    ``packaging/FirmwareManager.spec`` 的 ``datas`` 进交付物（``tests/test_packaging.py``
    钉住这一条）。
    """
    global _last_problem

    _last_problem = None
    icon_path = app_icon_path()
    if icon_path is None:
        _last_problem = f"找不到图标文件 {APP_ICON_RELATIVE}"
        _warn_icon_problem(_last_problem)
        return None
    icon = QIcon(str(icon_path))
    if icon.isNull():
        _last_problem = f"图标文件读不出任何尺寸：{APP_ICON_RELATIVE}"
        _warn_icon_problem(_last_problem)
        return None
    return icon


def _warn_icon_problem(reason: str) -> None:
    """把"图标用不了"讲到能照做为止。

    stderr 这条通道只在控制台里有效；交付的窗口化产物里它恒为 ``None``，所以 GUI
    还会读 :func:`last_problem` 并显示到状态栏、记进日志 —— 这里不是唯一出口。
    """
    if sys.stderr is None:  # pragma: no cover - 仅窗口化冻结产物可能出现
        return
    print(
        f"[warn] {reason}：本次运行的窗口/任务栏图标会退回 Qt 默认方块占位图。"
        "请确认打包时随包带上了 gui/resources/app.ico"
        "（见 packaging/FirmwareManager.spec 的 datas），且该文件本身可读。",
        file=sys.stderr,
    )


class _ProblemSink(Protocol):
    """能把"图标用不了"说出去的最小窗口接口（只有这两处出口用得着）。"""

    def _set_status(self, text: str) -> None: ...

    def _log(self, text: str) -> None: ...


def install_app_icon(app: QApplication) -> None:
    """装应用级图标：设一次，主窗口与所有子对话框（含任务栏）都继承它。

    设不上**不阻断启动**；原因留给 :func:`report_problem` 在窗口建好后说出去。
    """
    icon = app_icon()
    if icon is not None:
        app.setWindowIcon(icon)


def report_problem(sink: _ProblemSink) -> None:
    """图标用不了时把原因说给用户看。

    交付形态是窗口化冻结产物，``sys.stderr`` 恒为 ``None``（2026-10-30 实测），
    所以状态栏与日志页两个出口都写：状态栏可能被后续刷新覆盖，日志页留得住。
    """
    if _last_problem is None:
        return
    sink._set_status(f"应用图标不可用：{_last_problem}")
    sink._log(f"⚠ 应用图标不可用：{_last_problem}（窗口与任务栏会显示 Qt 默认方块）")


def pin_taskbar_identity(app_id: str = APP_USER_MODEL_ID) -> bool:
    """显式钉住进程的 AppUserModelID；返回是否真的设上了。

    **必须在创建任何窗口之前调用**（``gui.main.launch()`` 里紧跟在
    ``app.setWindowIcon`` 之前）。非 Windows 平台返回 ``False`` —— 这是纯 Windows
    shell 概念。设不上只影响任务栏按钮的身份，不阻断启动。
    """
    if sys.platform != "win32":
        return False
    import ctypes

    try:
        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
        result = shell32.SetCurrentProcessExplicitAppUserModelID(ctypes.c_wchar_p(app_id))
    except (AttributeError, OSError):  # pragma: no cover - 被裁剪的 shell32
        return False
    return int(result) == 0
