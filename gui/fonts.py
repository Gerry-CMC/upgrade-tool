"""等宽字体选择（从 gui/main.py 抽出，build 与 main 共用同一实现）。

为什么抽出来：``_build_log_tab`` 等 build 方法要设置日志/仪表盘的等宽字体，
而这两个函数原本定义在 main.py 里 ``class MainWindow`` **之后**。Mixin 拆分后
build.py 看不到它们（``NameError: _monospace_font``），复制一份又正是本批次
刚清掉的「同一实现 7 份拷贝」问题 —— 故抽成共享模块，两边都从这里导入。
"""

from __future__ import annotations

from PySide6.QtGui import QFont

_MONOSPACE_CANDIDATES: tuple[str, ...] = (
    "Consolas",  # Windows
    "DejaVu Sans Mono",  # 多数 Linux 发行版
    "Liberation Mono",  # RHEL / CentOS 系
    "Noto Sans Mono CJK SC",  # 中文等宽
    "Menlo",  # macOS
    "Monaco",
    "Courier New",
)


def _pick_monospace_family(available: set[str]) -> str:
    """纯函数：从可用字体族里挑等宽字体名（不碰 Qt，便于无头环境测试）。"""
    for name in _MONOSPACE_CANDIDATES:
        if name in available:
            return name
    return "monospace"


def _monospace_font(size: int) -> QFont:
    """跨平台等宽字体（Windows 的 Consolas 在 Linux 上通常不存在）。

    Qt 找不到指定族名时会**静默**退回默认字体（往往不是等宽），
    于是日志/统计的对齐全乱 —— 这里按候选逐个问 ``QFontDatabase``，
    最后兜底到通用 ``monospace`` 并固定 ``StyleHint``。
    """
    from PySide6.QtGui import QFontDatabase

    try:
        available = set(QFontDatabase.families())
    except Exception:  # pragma: no cover - 极端环境下字体库不可用
        available = set()
    font = QFont(_pick_monospace_family(available), size)
    font.setStyleHint(QFont.StyleHint.Monospace)
    return font


__all__ = ["_MONOSPACE_CANDIDATES", "_monospace_font", "_pick_monospace_family"]
