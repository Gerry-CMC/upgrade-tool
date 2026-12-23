"""GUI 主题与样式（PRD §22 的"界面美观"落地）。

**为什么单独一个模块**：样式散落在各个 ``setStyleSheet`` 里会出现三种典型退化 ——
同一种"次要按钮"在三个页面长得不一样；改一次配色要翻十个文件；以及
**局部 ``setStyleSheet`` 会覆盖全局表**（Qt 的样式表是级联的，父级写的规则
会被子级整体替换掉），于是"美化一处、弄丑一片"。

所以约定：

1. 颜色 / 间距 / 字号全部来自本模块的常量，别处不许写字面色值；
2. 需要强调的控件用 :func:`set_variant` 打 ``variant`` 动态属性，
   由全局表统一渲染 —— 不要在按钮上再写 ``setStyleSheet``；
3. 少数必须局部着色的地方（如"✓ 已就位"这类状态文字）用
   :func:`state_color` 取色，保持与主题一致。

主题为**深色**（参照 PRD §22 示意图的『NetFirm Upgrade Center』风格）：
- 背景 #0f172a / 面板 #1a2332 / 边框 #2a3a52
- 主色 #2f6fed（蓝），与浅色版一致便于延续品牌
- 文字 #e2e8f0，次要 #94a3b8
- 状态：成功 #22c55e / 警告 #f59e0b / 失败 #ef4444
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from PySide6.QtWidgets import QWidget

if TYPE_CHECKING:  # 仅类型引用：QPalette 在 :func:`dark_palette` 内延迟构造（见那里）
    from PySide6.QtGui import QPalette

__all__ = [
    "COLORS",
    "STATUS_COLORS",
    "apply_theme",
    "dark_palette",
    "set_role",
    "set_variant",
    "state_color",
    "stylesheet",
]

#: 主题色板（深色）。键名即用途，别处引用键名而不是字面量。
COLORS: Final[dict[str, str]] = {
    "bg": "#0f172a",
    "panel": "#1a2332",
    "panel_alt": "#152033",
    "border": "#2a3a52",
    "border_strong": "#3a4d6b",
    "text": "#e2e8f0",
    "muted": "#94a3b8",
    "primary": "#2f6fed",
    "primary_hover": "#4b83f0",
    "primary_press": "#2459c4",
    "primary_disabled": "#3a4d6b",
    "danger": "#ef4444",
    "danger_hover": "#f87171",
    "success": "#22c55e",
    "warn": "#f59e0b",
    # 日志页「命令下发」专用色：现场反馈\"一屏流水里分不清哪条是刚下发的命令\"。
    # 取**明亮琥珀金**（比 warn 更亮）作前景 + 加粗 —— 强调警戒风格，且与状态色
    # （成功绿 / 失败红）不抢语义：绿红回答\"成没成\"，这一色回答\"下了什么\"。
    "command": "#fbbf24",
    # 命令块分隔线：同一族色相压暗，把\"一条命令从哪儿开始\"划出来而不盖过命令本身。
    "command_rule": "#a16207",
    "selection": "#1e3a5f",
    "header": "#152033",
    "disabled_text": "#64748b",
    "disabled_bg": "#1a2332",
}

#: 状态语义色（用于状态文字 / 表格着色）。
STATUS_COLORS: Final[dict[str, str]] = {
    "ok": COLORS["success"],
    "warn": COLORS["warn"],
    "bad": COLORS["danger"],
    "muted": COLORS["muted"],
    "info": COLORS["primary"],
}

_FONT_STACK: Final[str] = (
    '"Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", '
    '"Noto Sans CJK SC", "Source Han Sans SC", "Segoe UI", sans-serif'
)

#: 等宽字体族名（供样式表里 role="mono" 的控件使用；QFont 侧的挑选在 gui/main.py）。
_MONO_STACK: Final[str] = (
    '"Cascadia Mono", Consolas, "DejaVu Sans Mono", "Liberation Mono", '
    '"Noto Sans Mono CJK SC", Menlo, Monaco, "Courier New", monospace'
)


def stylesheet() -> str:
    """全局样式表（一次 ``app.setStyleSheet`` 生效，页面里不要再写局部样式）。"""
    c = COLORS
    return f"""
* {{
    font-family: {_FONT_STACK};
    font-size: 13px;
    color: {c["text"]};
}}
QMainWindow, QDialog {{
    background: {c["bg"]};
}}
QWidget#Page {{
    background: transparent;
}}
QMenuBar {{
    background: {c["panel"]};
    color: {c["text"]};
    border-bottom: 1px solid {c["border"]};
    padding: 2px 4px;
}}
QMenuBar::item {{
    background: transparent;
    padding: 4px 10px;
    border-radius: 4px;
}}
QMenuBar::item:selected {{ background: {c["selection"]}; }}
QMenu {{
    background: {c["panel"]};
    color: {c["text"]};
    border: 1px solid {c["border"]};
    padding: 4px;
}}
QMenu::item {{ padding: 5px 18px; border-radius: 4px; }}
QMenu::item:selected {{ background: {c["selection"]}; }}
QMenu::separator {{ height: 1px; background: {c["border"]}; margin: 4px 6px; }}
QTabWidget::pane {{
    border: 1px solid {c["border"]};
    border-radius: 8px;
    background: {c["panel"]};
    top: -1px;
}}
QTabBar {{
    background: transparent;
}}
QTabBar::tab {{
    background: transparent;
    color: {c["muted"]};
    padding: 8px 18px;
    margin-right: 2px;
    border: 1px solid transparent;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
}}
QTabBar::tab:hover {{ color: {c["text"]}; }}
QTabBar::tab:selected {{
    background: {c["panel"]};
    color: {c["primary"]};
    border: 1px solid {c["border"]};
    border-bottom-color: {c["panel"]};
    font-weight: 600;
}}
QGroupBox {{
    background: {c["panel"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
    margin-top: 14px;
    padding: 12px 12px 10px 12px;
    font-weight: 600;
    color: {c["text"]};
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 12px;
    padding: 0 6px;
    color: {c["text"]};
}}
QGroupBox[role="step"] {{
    border-left: 3px solid {c["primary"]};
}}
QGroupBox[role="plain"] {{
    font-weight: 500;
}}
QGroupBox::indicator {{ width: 14px; height: 14px; }}
QPushButton {{
    background: {c["panel_alt"]};
    border: 1px solid {c["border_strong"]};
    border-radius: 6px;
    padding: 6px 14px;
    min-height: 20px;
    color: {c["text"]};
}}
QPushButton:hover {{ background: {c["selection"]}; border-color: {c["primary"]}; }}
QPushButton:pressed {{ background: {c["primary_press"]}; }}
QPushButton:disabled {{
    color: {c["disabled_text"]};
    background: {c["disabled_bg"]};
    border-color: {c["border"]};
}}
QPushButton[variant="primary"] {{
    background: {c["primary"]};
    border: 1px solid {c["primary"]};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton[variant="primary"]:hover {{ background: {c["primary_hover"]}; }}
QPushButton[variant="primary"]:pressed {{ background: {c["primary_press"]}; }}
QPushButton[variant="primary"]:disabled {{
    background: {c["primary_disabled"]};
    border-color: {c["primary_disabled"]};
    color: {c["disabled_text"]};
}}
QPushButton[variant="danger"] {{
    background: {c["panel_alt"]};
    border: 1px solid {c["danger"]};
    color: {c["danger"]};
}}
QPushButton[variant="danger"]:hover {{ background: rgba(239, 68, 68, 0.15); color: {c["danger_hover"]}; }}
QPushButton[variant="ghost"] {{
    background: transparent;
    border: 1px solid transparent;
    color: {c["primary"]};
    padding: 4px 8px;
}}
QPushButton[variant="ghost"]:hover {{ background: {c["selection"]}; }}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QTextEdit {{
    background: {c["panel_alt"]};
    border: 1px solid {c["border_strong"]};
    border-radius: 6px;
    padding: 4px 8px;
    color: {c["text"]};
    selection-background-color: {c["selection"]};
    selection-color: {c["text"]};
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border: 1px solid {c["primary"]};
}}
QLineEdit:read-only {{ background: {c["bg"]}; color: {c["muted"]}; }}
QComboBox::drop-down {{
    border: none;
    width: 22px;
}}
/* 上下箭头按钮**必须**显式给出子控件几何。
   不写这两条时，Qt 的样式表样式会把 up/down 两个子控件算成**左右并排**
   （Windows 11 样式下实测：两个三角都画在右边、一左一右，命中区也跟着错位），
   现场表现就是「点箭头没反应」/「点上箭头值反而变小」。

   这里只声明位置与宽度，**不碰** background / border / arrow ——
   箭头仍由底层样式自己画，因此不需要额外的图片资源，也能跟着 DPI 缩放。 */
QSpinBox::up-button, QDoubleSpinBox::up-button {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 20px;
}}
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border;
    subcontrol-position: bottom right;
    width: 20px;
}}
QComboBox QAbstractItemView {{
    background: {c["panel"]};
    border: 1px solid {c["border_strong"]};
    selection-background-color: {c["selection"]};
    selection-color: {c["text"]};
    outline: none;
    color: {c["text"]};
}}
QCheckBox, QLabel {{ color: {c["text"]}; }}
QCheckBox {{ spacing: 6px; }}
QCheckBox::indicator {{
    width: 14px;
    height: 14px;
    border: 1px solid {c["border_strong"]};
    border-radius: 3px;
    background: {c["panel_alt"]};
}}
QCheckBox::indicator:checked {{
    background: {c["primary"]};
    border-color: {c["primary"]};
}}
QTableWidget, QTableView {{
    background: {c["panel"]};
    alternate-background-color: {c["panel_alt"]};
    border: 1px solid {c["border"]};
    border-radius: 6px;
    gridline-color: {c["border"]};
    selection-background-color: {c["selection"]};
    selection-color: {c["text"]};
    color: {c["text"]};
}}
QHeaderView::section {{
    background: {c["header"]};
    color: {c["muted"]};
    border: none;
    border-right: 1px solid {c["border"]};
    border-bottom: 1px solid {c["border"]};
    padding: 6px 8px;
    font-weight: 600;
}}
QTableCornerButton::section {{ background: {c["header"]}; border: none; }}
QProgressBar {{
    background: {c["disabled_bg"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
    height: 18px;
    text-align: center;
    color: {c["text"]};
}}
QProgressBar::chunk {{
    background: {c["primary"]};
    border-radius: 7px;
}}
QStatusBar {{
    background: {c["panel"]};
    border-top: 1px solid {c["border"]};
    color: {c["muted"]};
}}
QSplitter::handle {{ background: {c["border"]}; }}
QSplitter::handle:vertical {{ height: 4px; }}
QSplitter::handle:horizontal {{ width: 4px; }}
QLabel[role="title"] {{ font-size: 15px; font-weight: 600; color: {c["text"]}; }}
QLabel[role="caption"] {{ color: {c["muted"]}; }}
QLabel[role="hint"] {{ color: {c["muted"]}; font-size: 12px; }}
QLabel[role="mono"] {{ font-family: {_MONO_STACK}; color: {c["text"]}; }}
QLabel[role="metric"] {{ font-size: 22px; font-weight: 700; color: {c["primary"]}; }}
QFrame[role="card"] {{
    background: {c["panel"]};
    border: 1px solid {c["border"]};
    border-radius: 8px;
}}
QFrame[role="sidebar"] {{
    background: {c["bg"]};
    border-right: 1px solid {c["border"]};
}}
QFrame[role="right-panel"] {{
    background: {c["bg"]};
    border-left: 1px solid {c["border"]};
}}
QTreeWidget, QTreeView {{
    background: {c["bg"]};
    border: none;
    color: {c["text"]};
    outline: none;
}}
QTreeWidget::item, QTreeView::item {{
    padding: 6px 8px;
    border: none;
}}
QTreeWidget::item:hover, QTreeView::item:hover {{
    background: {c["selection"]};
}}
QTreeWidget::item:selected, QTreeView::item:selected {{
    background: {c["selection"]};
    color: {c["primary"]};
}}
QTreeWidget::branch, QTreeView::branch {{
    background: transparent;
}}
QListWidget {{
    background: transparent;
    border: none;
    color: {c["text"]};
    outline: none;
}}
QListWidget::item {{
    padding: 4px 0;
}}
QListWidget::item:selected {{
    background: {c["selection"]};
    border-radius: 4px;
}}
QScrollBar:vertical {{
    background: transparent; width: 10px; margin: 2px;
}}
QScrollBar::handle:vertical {{
    background: {c["border_strong"]}; border-radius: 5px; min-height: 24px;
}}
QScrollBar::handle:vertical:hover {{ background: {c["muted"]}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{
    background: {c["border_strong"]}; border-radius: 5px; min-width: 24px;
}}
QToolTip {{
    background: {c["panel"]};
    color: {c["text"]};
    border: 1px solid {c["border_strong"]};
    padding: 4px 6px;
}}
"""


def dark_palette() -> QPalette:
    """与 :func:`stylesheet` 同色板的 :class:`QPalette`（深色）。

    **为什么样式表还不够，必须再配一份 palette**：样式表只在 Qt **首次绘制**某控件时生效；
    而一个顶层窗口（``QDialog`` / ``QMessageBox``）刚被 Windows 创建、Qt 还没来得及画第一帧
    之前，会用**调色板的 ``Window`` 角色色**擦一遍客户区 —— 默认调色板是浅色，于是
    打包成 exe 后点开大表格对话框会先**白屏一闪**，等样式表把那一大片控件解析绘制完
    才变深色（仓库大时 ``describe_packages`` 还要读盘，闪得更久）。把 palette 也设成深色，
    这一次原生擦除就是深色，白屏从根上消失；顺带让样式表没覆盖到的原生弹层
    （右键菜单、文件框侧栏、tooltip）也统一成深色。
    """
    from PySide6.QtGui import QColor, QPalette

    c = COLORS
    role = QPalette.ColorRole
    group = QPalette.ColorGroup
    text = QColor(c["text"])
    pal = QPalette()
    pal.setColor(role.Window, QColor(c["bg"]))
    pal.setColor(role.WindowText, text)
    pal.setColor(role.Base, QColor(c["panel_alt"]))
    pal.setColor(role.AlternateBase, QColor(c["panel"]))
    pal.setColor(role.Text, text)
    pal.setColor(role.Button, QColor(c["panel"]))
    pal.setColor(role.ButtonText, text)
    pal.setColor(role.Highlight, QColor(c["primary"]))
    pal.setColor(role.HighlightedText, QColor("#ffffff"))
    pal.setColor(role.ToolTipBase, QColor(c["panel"]))
    pal.setColor(role.ToolTipText, text)
    pal.setColor(role.PlaceholderText, QColor(c["muted"]))
    pal.setColor(role.Link, QColor(c["primary"]))
    disabled = QColor(c["disabled_text"])
    for r in (role.Text, role.WindowText, role.ButtonText, role.PlaceholderText):
        pal.setColor(group.Disabled, r, disabled)
    return pal


def apply_theme(widget: QWidget) -> None:
    """把主题应用到控件（``QApplication`` 或任意顶层窗口）。

    样式表 + 调色板**一起设**：前者管绘制，后者管"绘制之前那次原生擦除"（见
    :func:`dark_palette`）。设在 ``QApplication`` 上即对所有窗口与子对话框生效。
    """
    widget.setStyleSheet(stylesheet())
    widget.setPalette(dark_palette())


def _set_dynamic_property(widget: QWidget, name: str, value: str) -> None:
    """打一个动态属性并立即重绘 —— :func:`set_variant` / :func:`set_role` 的公共实现。

    动态属性改了必须 unpolish/polish 一次，否则 Qt 会继续用旧样式渲染 ——
    表现为"按钮属性明明改了，颜色没变"。
    """
    widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def set_variant(widget: QWidget, variant: str) -> None:
    """打 ``variant`` 动态属性（``primary`` / ``danger`` / ``ghost``）并立即重绘。"""
    _set_dynamic_property(widget, "variant", variant)


def set_role(widget: QWidget, role: str) -> None:
    """打 ``role`` 动态属性（``title`` / ``caption`` / ``hint`` / ``metric`` / ``card``）。"""
    _set_dynamic_property(widget, "role", role)


def state_color(state: str) -> str:
    """状态名 → 颜色（``ok`` / ``warn`` / ``bad`` / ``muted`` / ``info``）。"""
    return STATUS_COLORS.get(state, COLORS["text"])
