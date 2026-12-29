"""可复用控件（GUI 里"长得一样但写在多处"的东西集中到这里）。

本模块提供：

* :class:`MultiSelectComboBox` —— 支持多选 + 模糊搜索过滤的下拉（Qt 的 ``QComboBox`` 天生单选，
  而"选产品型号"必须能一次选多种卡，型号多了还得上手就能搜）；
* :class:`CollapsibleGroup` —— 可折叠分组（``QGroupBox(checkable=True)`` 只会把
  子控件置灰、**不会收起**，不自己接 ``toggled`` 就白占屏幕高度）；
* :class:`CollapsiblePanel` —— 可隐藏的侧栏面板（执行页左栏「测试主机」用）。
* :class:`StatCard` —— Dashboard 的指标卡（灰标题 + 大数字）。
* :class:`WorkflowStepper` —— 横向 5 步进度条（『任务执行』页签顶部）。
* :class:`CircularProgressChart` —— 三色环形图（『任务执行』右侧面板）。
* :func:`fuzzy_match` / :class:`LogHighlighter` —— 日志页的**关键字模糊搜索与行着色**
  （纯匹配函数、纯着色判据与 Qt 高亮器都放这里，``gui.main`` 直接引用，避免两处各写一套规则）。

**为什么不直接用现成的多选方案**：``QComboBox`` 挂 ``QStandardItemModel`` 后，
点击会同时触发"选中"和"关闭弹层"，勾选第二个时弹层已经没了。这里靠
:meth:`MultiSelectComboBox.hidePopup` 拦截那一次关闭（只拦一次，点弹层外面
仍能正常收起）——比"每次点完再 popup 一次"稳定，不会在快速连点时闪。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Final

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QPainter,
    QPen,
    QStandardItem,
    QStandardItemModel,
    QSyntaxHighlighter,
    QTextCharFormat,
)
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGroupBox,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QSizePolicy,
    QStyleOptionComboBox,
    QStylePainter,
    QVBoxLayout,
    QWidget,
)

from .theme import COLORS, set_role, state_color

__all__ = [
    "CollapsibleGroup",
    "CollapsiblePanel",
    "CircularProgressChart",
    "LOG_TONE_COMMAND",
    "LOG_TONE_FAILURE",
    "LOG_TONE_HEADER",
    "LOG_TONE_PREFIX",
    "LOG_TONE_RULE",
    "LogHighlighter",
    "MultiSelectComboBox",
    "StatCard",
    "WorkflowStepper",
    "fuzzy_match",
    "hint_label",
    "log_line_formats",
]


#: 单行高亮的字符上限：超长的输出行（厂商 CLI 偶尔打一整屏）不值得逐字符标格式。
_HIGHLIGHT_MAX_LINE = 4000


def fuzzy_match(text: str, token: str) -> tuple[bool, list[int]]:
    """模糊匹配：``token`` 的字符**按序**出现在 ``text`` 里即算命中（不要求连续）。

    返回 ``(是否命中, 命中的字符下标)``，下标供高亮逐字符着色。

    两级判据：

    1. **连续子串**（``"重启中" in "等待重启中"``）—— 现场绝大多数是整词搜索，这条最快；
    2. 失败再走**子序列**匹配 —— ``"rc"`` 命中 ``"return_code"``、``"重启超时"`` 命中
       ``"重启后 900s 内主机未恢复…超时"``。这正是"模糊"二字的落点：
       用户记不住日志里的完整措辞。

    大小写不敏感；``token`` 为空视为命中（空搜索 = 不过滤）。
    """
    if not token:
        return True, []
    haystack = text.lower()
    needle = token.lower()
    start = haystack.find(needle)
    if start >= 0:
        return True, list(range(start, start + len(needle)))
    positions: list[int] = []
    cursor = 0
    for char in needle:
        found = haystack.find(char, cursor)
        if found < 0:
            return False, []
        positions.append(found)
        cursor = found + 1
    return True, positions


def log_line_matches(line: str, tokens: Sequence[str]) -> bool:
    """多关键字 **AND** 匹配（每个关键字都要模糊命中）。空 ``tokens`` 恒为真。"""
    return all(fuzzy_match(line, token)[0] for token in tokens if token)


def parse_search_tokens(text: str) -> list[str]:
    """搜索框文本 → 关键字列表（空白分隔；去重但**保序**）。"""
    tokens: list[str] = []
    for raw in str(text or "").split():
        if raw and raw not in tokens:
            tokens.append(raw)
    return tokens


# ---------------------------------------------------------------------- #
# 日志行的结构性着色（命令下发必须一眼可辨）
# ---------------------------------------------------------------------- #
#: 命令行色调：**每次下发命令的正文**（含 `` · $ 命令`` 的整行去掉前缀部分）。
LOG_TONE_COMMAND = "command"
#: 命令块分隔线（``gui.presentation._LOG_COMMAND_RULE``）。
LOG_TONE_RULE = "rule"
#: 失败原因行（``⚠ 失败原因：…`` / ``⚠ 输出末尾：…``）。
LOG_TONE_FAILURE = "failure"
#: 主机分桶标题（``──── 10.0.0.11 ────``）。
LOG_TONE_HEADER = "header"
#: 行首前缀（``[HH:MM:SS] [10.0.0.11] ``）—— 压暗，让正文跳出来。
LOG_TONE_PREFIX = "prefix"

#: 整行只有横线的分隔线（``────…``）。用形态判定而不是 import
#: ``gui.presentation._LOG_COMMAND_RULE``：本模块是通用控件层，不该反向依赖展示层的常量。
_LOG_RULE_RE = re.compile(r"^\s*─{8,}\s*$")
#: 分桶标题：横线 + **非横线**的标题文字 + 横线。``[^─\s]`` 那个字符类是必须的 ——
#: 用 ``\S`` 会让整行横线的分隔线也命中（``─`` 本身就不是空白），于是分隔线被判成标题。
_LOG_HEADER_RE = re.compile(r"^\s*─{2,}\s*[^─\s].*─{2,}\s*$")
#: 行首前缀：``[HH:MM:SS] ``（``MainWindow._log`` 加的时间戳）与 ``[主机] ``（写日志时加的）。
_LOG_PREFIX_RE = re.compile(r"^(?:\[\d{2}:\d{2}:\d{2}\]\s*)?(?:\[[^\]]*\]\s*)?")
#: 历史 Job 日志（``logstore`` 的 §19.2 版式：``  command     : ps3cli …``）里的命令行。
#: 落盘格式与实时日志流不同（定宽 ``键 : 值`` 块），但日志页两种来源都要能一眼分辨命令 ——
#: 只给**值**上色（``command`` 这个键名本身不必抢眼）。
_LOG_RECORD_COMMAND_RE = re.compile(r"^\s{2,}command\s*:\s*(?P<value>\S.*)$")


def log_line_formats(line: str) -> list[tuple[int, int, str]]:
    """一行日志 → ``[(起始下标, 长度, 色调名), …]``（**要着色的片段**，按序、不重叠）。

    为什么单独抽成纯函数：着色规则（哪行算命令行、哪段算前缀）是这一块的**全部判断**，
    抽出来就能脱离 Qt 单测；高亮器只负责把结果 ``setFormat`` 到文档上。

    判据全部来自**写日志时的形态**，不是猜语义：

    * 只有横线 = 命令块分隔线；横线夹文字 = 主机分桶标题；
    * 正文含 ``⚠`` = 失败原因行；
    * 正文含 `` · $ `` 或以 ``$ `` 开头 = 命令行（这正是 :meth:`MainWindow._on_live_event`
      写下发的形态，见 ``_is_command_log_line`` 的同一判据）；
    * ``  command     : …`` = 历史 Job 日志里的命令行（``logstore`` 落盘版式）。

    过程输出行**刻意不着色**：它是给厂商的取证内容，压暗反而难读；命令行靠自身的
    琥珀金 + 加粗与它拉开对比就够了。
    """
    text = str(line or "")
    if not text.strip():
        return []
    # 视图里的行都有 ``[HH:MM:SS] `` 前缀（``MainWindow._log`` 加的），分桶标题没有 ——
    # 所以**先剥前缀再判形态**，否则分隔线（``[10:00:01] [10.0.0.11] ────…``）
    # 永远匹配不上"整行只有横线"。
    spans: list[tuple[int, int, str]] = []
    prefix = _LOG_PREFIX_RE.match(text)
    head = prefix.end() if prefix is not None else 0
    if head > 0:
        spans.append((0, head, LOG_TONE_PREFIX))
    body = text[head:]
    if _LOG_HEADER_RE.match(body):
        spans.append((head, len(body), LOG_TONE_HEADER))
        return spans
    if _LOG_RULE_RE.match(body):
        spans.append((head, len(body), LOG_TONE_RULE))
        return spans
    indent = len(body) - len(body.lstrip())
    start = head + indent
    length = len(body) - indent
    record_command = _LOG_RECORD_COMMAND_RE.match(body)
    if record_command is not None and record_command.group("value"):
        value = record_command.start("value")
        spans.append((head + value, len(body) - value, LOG_TONE_COMMAND))
    elif "⚠" in body:
        spans.append((start, length, LOG_TONE_FAILURE))
    elif " · $ " in body or body.lstrip().startswith("$ "):
        spans.append((start, length, LOG_TONE_COMMAND))
    return spans


def _tone_formats() -> dict[str, QTextCharFormat]:
    """色调名 → 字符格式（颜色全部取自 :data:`gui.theme.COLORS`，此处不写死色值）。"""

    def make(color: str, *, bold: bool = False) -> QTextCharFormat:
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        if bold:
            fmt.setFontWeight(QFont.Weight.Bold)
        return fmt

    return {
        # 命令行：明亮琥珀金 + 加粗 —— 一屏流水里一眼可辨"刚下发了什么命令"。
        LOG_TONE_COMMAND: make(COLORS["command"], bold=True),
        # 分隔线：同族色相压暗，划边界不抢戏。
        LOG_TONE_RULE: make(COLORS["command_rule"]),
        # 失败原因：红 + 加粗（与状态表的失败色一致）。
        LOG_TONE_FAILURE: make(COLORS["danger"], bold=True),
        # 分桶标题：主色加粗（与左侧表的"进行中"同色系）。
        LOG_TONE_HEADER: make(COLORS["primary"], bold=True),
        # 时间戳 / [主机] 前缀：压暗，让正文（尤其命令行）跳出来。
        LOG_TONE_PREFIX: make(COLORS["muted"]),
    }


#: 色调名 → 字符格式（即 :func:`log_line_formats` 返回的第三个元素）。
LOG_TONE_FORMATS: Final[dict[str, QTextCharFormat]] = _tone_formats()


class LogHighlighter(QSyntaxHighlighter):
    """日志视图的**行着色 + 关键字高亮**（两项职责同一处，见下方"为什么合成一个类"）。

    ① **结构性着色**（:func:`log_line_formats`）：命令行用醒目琥珀金加粗、失败原因标红、
    分隔线与标题各用一色、时间戳/主机前缀压暗。现场反馈"日志滚起来分不清哪条是刚下发的
    命令"，靠的就是这一层 —— 输出行保持默认色，对比是**衬托**出来的。

    ② **关键字高亮**：搜索命中的字符逐字着色。为什么要逐字符而不是整词：搜索是模糊的，
    "重启超时"这种关键字在日志里可能被其它字隔开，整词高亮会一个字都标不上，
    用户只会觉得"搜到了但没标"。

    **为什么合成一个类**：同一文档挂两个 ``QSyntaxHighlighter`` 时，谁覆盖谁取决于安装
    顺序（Qt 不承诺跨高亮器的合并语义），而"搜索命中必须看得见"是硬要求。一个类里先铺
    结构色、再把命中盖上去，顺序才有保证。
    """

    #: 单次最多标几个关键字：每多一个关键字，每个文本块都要重扫一遍。
    MAX_TOKENS = 4

    def __init__(
        self, document, *, background: str | None = None, foreground: str | None = None
    ) -> None:
        super().__init__(document)
        self._tokens: tuple[str, ...] = ()
        self._tones = LOG_TONE_FORMATS
        fmt = QTextCharFormat()
        # 搜索命中用"**琥珀底 + 深色字**"（填充背景，不是改字色）：只有填充色才能在
        # **任何**行色之上都读得清 —— 命令行本身已是琥珀金加粗、失败行是红的，
        # 改字色的高亮器落在它们身上会糊掉；填充背景则始终盖得住，且与状态色
        # （成功绿 / 失败红）不抢语义。
        fmt.setBackground(QColor(background or COLORS["warn"]))
        fmt.setForeground(QColor(foreground or COLORS["bg"]))
        fmt.setFontWeight(QFont.Weight.Bold)
        self._format = fmt

    def set_tokens(self, tokens: Iterable[str]) -> None:
        """更新关键字（变了才重扫整个文档）。"""
        new = tuple(str(t) for t in tokens if str(t))[: self.MAX_TOKENS]
        if new == self._tokens:
            return
        self._tokens = new
        self.rehighlight()

    def tokens(self) -> tuple[str, ...]:
        return self._tokens

    def tone_formats(self) -> dict[str, QTextCharFormat]:
        """当前生效的色调格式（只读用途：用例断言"命令行确实着成了主题色"）。"""
        return self._tones

    def highlightBlock(self, text: str) -> None:
        if not text:
            return
        # ① 结构色先铺（**不受** _HIGHLIGHT_MAX_LINE 限制：那是为逐字符扫描设的上限，
        #    整行着色是 O(1)，超长命令行同样要能一眼看见）。
        for start, length, tone in log_line_formats(text):
            fmt = self._tones.get(tone)
            if fmt is not None and start >= 0 and length > 0:
                self.setFormat(start, length, fmt)
        # ② 命中色盖在最上面（"搜索命中必须看得见"）。
        if not self._tokens or len(text) > _HIGHLIGHT_MAX_LINE:
            return
        for token in self._tokens:
            hit, positions = fuzzy_match(text, token)
            if not hit:
                continue
            for index in positions:
                if 0 <= index < len(text):
                    self.setFormat(index, 1, self._format)


def _fuzzy_contains(token: str, target: str) -> bool:
    """``token`` 的字符按顺序（允许中间隔别的字符）出现在 ``target`` 中即为命中。

    这就是"模糊搜索"的口径：输 ``x710da`` 能匹到 ``X710-DA4``，中间不要求连续。
    """
    it = iter(target)
    return all(ch in it for ch in token)


class MultiSelectComboBox(QComboBox):
    """多选下拉：弹层顶部带**模糊搜索框**，每项带勾选框，收起后显示"已选 N 项：…"。

    ``key`` 是稳定身份（产品型号用 :attr:`ProductModel.key`），``label`` 是给人看的。
    只暴露 key，避免调用方拿显示文本去比 —— 文本会随排版改，key 不会。

    **选择与过滤解耦**：勾选状态存在 :attr:`_checked`（全量），弹层模型只装
    "当前过滤词命中的项"；搜索框清空即恢复全量。过滤掉的已选项**不会丢**，
    ``selected_keys()`` 始终按加入顺序返回全部已勾选项。
    """

    #: 选择集变化（参数是当前选中的 key 元组，顺序与加入顺序一致）
    selection_changed = Signal(tuple)

    def __init__(self, parent: QWidget | None = None, *, placeholder: str = "请选择…") -> None:
        super().__init__(parent)
        self._placeholder = placeholder
        #: 全部选项（顺序即展示顺序）；勾选状态单独存，见 :attr:`_checked`。
        self._all_items: list[tuple[str, str]] = []
        self._checked: set[str] = set()
        self._filter = ""
        self._model = QStandardItemModel(0, 1, self)
        self.setModel(self._model)
        self.setView(QListView())
        self.setMaxVisibleItems(20)
        self.view().setUniformItemSizes(True)
        self.view().pressed.connect(self._on_pressed)
        self.setMinimumContentsLength(28)
        self.setToolTip("点击展开：顶部输入关键字可模糊过滤，点击行勾选/取消；可多选")

        #: 由 :meth:`_on_pressed` 置位，让紧随其后的一次 ``hidePopup`` 变成空操作。
        self._keep_open = False

        #: 弹层顶部的过滤输入框。先挂在自身下藏起来，:meth:`showPopup` 时
        #: 再塞进弹层容器（QComboBox 的弹层没有"头部插槽"，只能事后注入）。
        self._search_edit = QLineEdit(self)
        self._search_edit.setPlaceholderText("输入关键字过滤（模糊匹配，空格分隔多词）…")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._on_filter_changed)
        self._search_edit.hide()

    # ------------------------------------------------------------------ #
    # 内容
    # ------------------------------------------------------------------ #
    def set_items(self, items: Sequence[tuple[str, str]], *, keep_selection: bool = True) -> None:
        """重建选项。``keep_selection`` 时保留仍存在的旧选择（刷新目录后不丢用户勾选）。"""
        available = {key for key, _ in items}
        self._all_items = list(items)
        self._checked = (self._checked if keep_selection else set()) & available
        self._populate()
        self.update()

    def _populate(self) -> None:
        """按当前过滤词重建弹层模型（勾选状态从 :attr:`_checked` 恢复）。"""
        self._model.clear()
        self._model.setHorizontalHeaderLabels(["选项"])
        for key, label in self._all_items:
            if not self._matches(label, key):
                continue
            item = QStandardItem(label)
            item.setData(key, Qt.ItemDataRole.UserRole)
            item.setFlags(
                Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsSelectable
                | Qt.ItemFlag.ItemIsUserCheckable
            )
            item.setCheckState(
                Qt.CheckState.Checked if key in self._checked else Qt.CheckState.Unchecked
            )
            self._model.appendRow(item)

    def _matches(self, label: str, key: str) -> bool:
        """模糊匹配：过滤词按空格拆成多个 token，每个 token 都要命中（不区分大小写）。

        匹配范围含 ``label`` 与 ``key``：中文名、型号代号、目录名都能搜到。
        """
        text = self._filter.strip().lower()
        if not text:
            return True
        target = f"{label} {key}".lower()
        return all(_fuzzy_contains(token, target) for token in text.split())

    def items(self) -> list[tuple[str, str]]:
        """全部选项（不受当前过滤词影响）。"""
        return list(self._all_items)

    def selected_keys(self) -> tuple[str, ...]:
        """按**加入顺序**返回选中项的 key（顺序稳定，日志与计划才可复现）。"""
        return tuple(key for key, _ in self._all_items if key in self._checked)

    def selected_labels(self) -> tuple[str, ...]:
        return tuple(label for key, label in self._all_items if key in self._checked)

    def set_selected(self, keys: Iterable[str]) -> None:
        wanted = set(keys)
        self._checked = {key for key, _ in self._all_items if key in wanted}
        self._populate()
        self.update()
        self.selection_changed.emit(self.selected_keys())

    def check_all(self) -> None:
        """全选**全部**选项（不只是过滤后剩下的那些）。"""
        self.set_selected(key for key, _ in self._all_items)

    def clear_selection(self) -> None:
        self.set_selected(())

    # ------------------------------------------------------------------ #
    # 交互
    # ------------------------------------------------------------------ #
    def showPopup(self) -> None:
        """展开时把搜索框注入弹层容器顶部（容器可能重建，按 parent 判断）。"""
        super().showPopup()
        container = self.view().parentWidget()
        if container is None or container.layout() is None:
            return
        if self._search_edit.parent() is not container:
            container.layout().insertWidget(0, self._search_edit)
        self._search_edit.show()
        self._search_edit.setText("")  # 每次展开从头搜；无变化时下面两行兜底
        self._filter = ""
        self._populate()
        self._search_edit.setFocus()

    def hidePopup(self) -> None:
        """拦截"点一项就收起"；真正收起时恢复全量列表。

        QComboBox 不支持"隐藏行"（会渲染成空白行），所以过滤靠重建模型实现，
        收起时把模型还原成全量，下一次展开不受旧过滤词残留影响。
        """
        if self._keep_open:
            self._keep_open = False
            return
        super().hidePopup()
        if self._filter:
            self._filter = ""
            self._populate()

    def _on_filter_changed(self, text: str) -> None:
        self._filter = text
        self._populate()

    def _on_pressed(self, index) -> None:
        item = self._model.itemFromIndex(index)
        if item is None:
            return
        key = str(item.data(Qt.ItemDataRole.UserRole))
        checked = key in self._checked
        if checked:
            self._checked.discard(key)
        else:
            self._checked.add(key)
        item.setCheckState(Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked)
        self._keep_open = True
        self.update()
        self.selection_changed.emit(self.selected_keys())

    def keyPressEvent(self, event) -> None:
        if self.view().isVisible() and event.key() in (
            Qt.Key.Key_Space,
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
        ):
            self._on_pressed(self.view().currentIndex())
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event) -> None:
        """自绘：中间显示选择摘要，而不是"最后点过的那一项"。"""
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        option.currentText = self.summary()
        painter.drawComplexControl(self.style().ComplexControl.CC_ComboBox, option)
        painter.drawControl(self.style().ControlElement.CE_ComboBoxLabel, option)

    def summary(self, *, max_items: int = 2) -> str:
        labels = self.selected_labels()
        if not labels:
            return self._placeholder
        if len(labels) <= max_items:
            return "、".join(labels)
        head = "、".join(labels[:max_items])
        return f"{head} 等 {len(labels)} 项"


class CollapsibleGroup(QGroupBox):
    """可折叠分组：勾选框控制展开，收起时**真的不占高度**。

    ``QGroupBox(checkable=True)`` 的默认行为只是把子控件置灰，用户点了会以为
    "点了没反应"。这里显式接 ``toggled → body.setVisible``。
    """

    def __init__(
        self, title: str, *, expanded: bool = False, parent: QWidget | None = None
    ) -> None:
        super().__init__(title, parent)
        self.setCheckable(True)
        self.setChecked(expanded)
        self.body = QWidget()
        self._outer = QVBoxLayout(self)
        self._outer.setContentsMargins(8, 4, 8, 6)
        self._outer.addWidget(self.body)
        self.body.setVisible(expanded)
        self.toggled.connect(self.body.setVisible)

    def body_layout(self, layout) -> None:
        """把给定布局装进折叠区（调用方负责往布局里放控件）。"""
        self.body.setLayout(layout)


class CollapsiblePanel(QFrame):
    """可隐藏 / 展开的**侧栏面板**：顶部一行「标题 + 箭头」按钮，主体可整体收起。

    与 :class:`CollapsibleGroup` 的分工：后者是配置页里的**表单分组**（收起时标题
    还在、语义是"这一段先不看"）；本类给**执行页的侧栏**用 —— 收起时整栏宽度归零，
    把空间让给中间的服务器表。两者的共同点是"收起后真的不占地方"。

    **为什么自己做头部按钮而不是复用 ``QGroupBox``**：侧栏要横排在
    ``QSplitter`` 里，包一层 ``QGroupBox`` 会在左右各多出边框与内缩，
    视觉上像是"三栏里塞了一个小盒子"。这里用普通 ``QFrame`` + 一行头部，
    展开态与收起态的外框一致。
    """

    #: 展开 / 收起状态变化（参数为是否展开）。宿主据此调 ``QSplitter`` 的尺寸。
    toggled = Signal(bool)

    def __init__(
        self,
        title: str,
        *,
        expanded: bool = True,
        expanded_width: int = 220,
        collapsed_width: int = 40,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._expanded = expanded
        self._expanded_width = int(expanded_width)
        self._collapsed_width = int(collapsed_width)
        self._title_text = title

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.toggle_button = QPushButton("◀" if expanded else "▶")
        self.toggle_button.setFlat(True)
        self.toggle_button.setCheckable(True)
        self.toggle_button.setChecked(expanded)
        self.toggle_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle_button.setToolTip("展开 / 收起左侧面板（收起后把宽度让给中间的任务表）")
        self.toggle_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        outer.addWidget(self.toggle_button)

        self.body = QWidget()
        outer.addWidget(self.body, 1)

        self.toggle_button.toggled.connect(self._on_toggled)
        self._sync()

    # ------------------------------------------------------------------ #
    # 对外
    # ------------------------------------------------------------------ #
    def body_layout(self, layout) -> None:
        """把给定布局装进面板主体（与 :class:`CollapsibleGroup` 同名同义）。"""
        self.body.setLayout(layout)

    @property
    def expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        """程序化展开 / 收起（会同步勾选态与信号）。"""
        if bool(expanded) == self._expanded:
            return
        self.toggle_button.setChecked(bool(expanded))

    def width_when(self, expanded: bool) -> int:
        """该状态下的建议栏宽（宿主用它设 ``QSplitter`` 的尺寸）。"""
        return self._expanded_width if expanded else self._collapsed_width

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _on_toggled(self, expanded: bool) -> None:
        self._expanded = bool(expanded)
        self._sync()
        self.toggled.emit(self._expanded)

    def _sync(self) -> None:
        self.body.setVisible(self._expanded)
        # 收起态只留一个箭头、**不留标题字**：标题的 ``sizeHint`` 会撑破 34px 的栏宽，
        # 栏就"收不干净"（``setMaximumWidth`` 也顶不住布局的最小尺寸需求）。
        # 方向本身也是提示：◀ = 点它能收起来，▶ = 点它能展开。
        self.toggle_button.setText("◀" if self._expanded else "▶")
        self.toggle_button.setToolTip(
            "收起左侧面板（把宽度让给中间的任务表）"
            if self._expanded
            else "展开左侧面板「测试主机」"
        )
        self.setMinimumWidth(self.width_when(self._expanded))
        self.setMaximumWidth(self.width_when(self._expanded))


class StatCard(QFrame):
    """指标卡：灰色小标题 + 加粗大数字。

    只有数字没有标题的卡片等于没信息；只有标题没有数字则要读整段文字才知道结果。
    """

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        set_role(self, "card")
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 8, 12, 8)
        box.setSpacing(2)

        self.caption = QLabel(title)
        set_role(self.caption, "caption")
        self.value = QLabel("—")
        # 字号用 QFont 而不是样式表：局部 ``setStyleSheet`` 会**整体替换**父级规则，
        # 后面 :meth:`set_value` 再写一次颜色时容易把字号一起冲掉。
        value_font = self.value.font()
        value_font.setPointSize(value_font.pointSize() + 6)
        value_font.setBold(True)
        self.value.setFont(value_font)

        box.addWidget(self.caption)
        box.addWidget(self.value)

    def set_value(self, text: str, *, state: str = "info") -> None:
        """设置数值与语义色（颜色取自主题，避免这里再维护一份色表）。"""
        self.value.setText(text)
        self.value.setStyleSheet(f"color: {state_color(state)};")


def hint_label(text: str) -> QLabel:
    """灰色说明文字（别处不要再写 ``setStyleSheet("color: #666")``）。"""
    label = QLabel(text)
    label.setWordWrap(True)
    set_role(label, "hint")
    return label


class WorkflowStepper(QWidget):
    """横向 5 步进度条（参照 PRD §22 的『任务执行』页签顶部图）。

    每步是一个圆形（直径 28px）+ 标题文字，相邻两步用细线相连。
    三种状态：

    * ``pending``（默认）：灰圈，灰字；
    * ``current``：蓝圈 + 主色填充，文字加粗主色；
    * ``done``：绿圈 + 主色填充 + 白色对勾。

    父级调用只需 :meth:`set_steps` 给名字，:meth:`set_step_state` 标状态。
    """

    PENDING = "pending"
    CURRENT = "current"
    DONE = "done"

    def __init__(
        self,
        steps: Sequence[str] = (),
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._steps: list[str] = list(steps)
        self._states: list[str] = [self.PENDING] * len(self._steps)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(64)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

    # ------------------------------------------------------------------ #
    # 对外接口
    # ------------------------------------------------------------------ #
    def set_steps(self, steps: Sequence[str]) -> None:
        """重设步骤名（同时把所有状态重置为 ``pending``）。"""
        self._steps = list(steps)
        self._states = [self.PENDING] * len(self._steps)
        self.update()

    def set_step_state(self, index: int, state: str) -> None:
        """设置第 ``index`` 步的状态（``pending`` / ``current`` / ``done``）。"""
        if 0 <= index < len(self._states):
            self._states[index] = state
            self.update()

    def current_index(self) -> int:
        """返回当前步骤的索引（无 current 则返回最后完成项的下一个；都没有返回 -1）。"""
        for i, st in enumerate(self._states):
            if st == self.CURRENT:
                return i
        for i in range(len(self._states) - 1, -1, -1):
            if self._states[i] == self.DONE:
                return min(i + 1, len(self._states) - 1)
        return -1

    def set_current(self, index: int) -> None:
        """把 ``[0, index)`` 标 done、``index`` 标 current、其余 pending。"""
        for i in range(len(self._states)):
            if i < index:
                self._states[i] = self.DONE
            elif i == index:
                self._states[i] = self.CURRENT
            else:
                self._states[i] = self.PENDING
        self.update()

    # ------------------------------------------------------------------ #
    # 自绘
    # ------------------------------------------------------------------ #
    def paintEvent(self, event) -> None:
        if not self._steps:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        n = len(self._steps)
        margin_x = 24
        top = 8
        circle_d = 28
        text_gap = 6
        text_height = 20

        # 步骤均分水平位置
        avail_w = max(1, self.width() - 2 * margin_x)
        step_w = avail_w / max(1, n - 1) if n > 1 else 0
        centers: list[float] = (
            [margin_x + step_w * i for i in range(n)] if n > 1 else [self.width() / 2]
        )

        # 连接线
        line_color = QColor(COLORS["border_strong"])
        line_done_color = QColor(COLORS["success"])
        line_y = top + circle_d / 2
        for i in range(n - 1):
            x1 = centers[i] + circle_d / 2
            x2 = centers[i + 1] - circle_d / 2
            color = (
                line_done_color
                if (
                    self._states[i] == self.DONE
                    and self._states[i + 1] in (self.DONE, self.CURRENT)
                )
                else line_color
            )
            pen = QPen(color, 2)
            painter.setPen(pen)
            painter.drawLine(QPointF(x1, line_y), QPointF(x2, line_y))

        # 每步的圈 + 文字
        for i, name in enumerate(self._steps):
            cx = centers[i]
            cy = top + circle_d / 2
            state = self._states[i] if i < len(self._states) else self.PENDING
            self._paint_step(
                painter,
                cx,
                cy,
                circle_d,
                name,
                state,
                top + circle_d + text_gap,
                text_height,
            )

    def _paint_step(
        self,
        painter: QPainter,
        cx: float,
        cy: float,
        diameter: float,
        name: str,
        state: str,
        text_y: float,
        text_height: float,
    ) -> None:
        radius = diameter / 2
        rect = QRectF(cx - radius, cy - radius, diameter, diameter)

        # 圈颜色
        if state == self.DONE:
            fill = QColor(COLORS["success"])
            border = QColor(COLORS["success"])
            text_color = QColor(COLORS["text"])
            glyph = "✓"
            glyph_color = QColor("#ffffff")
        elif state == self.CURRENT:
            fill = QColor(COLORS["primary"])
            border = QColor(COLORS["primary"])
            text_color = QColor(COLORS["primary"])
            glyph = ""
            glyph_color = QColor("#ffffff")
        else:
            fill = QColor(COLORS["bg"])
            border = QColor(COLORS["border_strong"])
            text_color = QColor(COLORS["muted"])
            glyph = ""
            glyph_color = QColor(COLORS["muted"])

        painter.setPen(QPen(border, 2))
        painter.setBrush(QBrush(fill))
        painter.drawEllipse(rect)

        # 中央字符（数字 或 ✓）
        painter.setPen(QPen(glyph_color))
        font = painter.font()
        font.setPointSize(11)
        font.setBold(True)
        painter.setFont(font)
        glyph_to_show = glyph or (str(self._steps.index(name) + 1) if name in self._steps else "")
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, glyph_to_show)

        # 标题文字
        painter.setPen(QPen(text_color))
        font2 = painter.font()
        font2.setPointSize(12)
        font2.setBold(state == self.CURRENT)
        painter.setFont(font2)
        text_rect = QRectF(
            cx - 80,
            text_y,
            160,
            text_height,
        )
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, name)

    def _step_index(self, name: str) -> int:
        try:
            return self._steps.index(name)
        except ValueError:
            return 0


class CircularProgressChart(QWidget):
    """环形进度图（『任务执行』右侧『升级编排』面板）。

    按比例划分三段（绿 = 成功 / 蓝 = 进行中 / 红 = 失败），中央显示数字；
    可选第四段 ``skipped``（琥珀 = 跳过，默认 0 —— 驱动看板用它）。
    提供 :meth:`set_data` 与 :meth:`set_total_label`。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._success = 0
        self._in_progress = 0
        self._failed = 0
        # 第四段「跳过」：固件侧不传（默认 0 → 环仍是三段），驱动看板用它区分
        # 「已是最新 / 阻断未装」—— 混进成功会骗人，混进进行中会看起来永远卡住。
        self._skipped = 0
        self._total_label = "0"
        self.setMinimumSize(160, 160)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

    # ------------------------------------------------------------------ #
    # 对外接口
    # ------------------------------------------------------------------ #
    def set_data(self, *, success: int, in_progress: int, failed: int, skipped: int = 0) -> None:
        """设置各段计数（负数按 0 处理）。``skipped`` 可选，默认 0 = 仍是三段。"""
        self._success = max(0, int(success))
        self._in_progress = max(0, int(in_progress))
        self._failed = max(0, int(failed))
        self._skipped = max(0, int(skipped))
        self._total_label = str(self._success + self._in_progress + self._failed + self._skipped)
        self.update()

    def set_total_label(self, text: str) -> None:
        """覆盖中央数字（默认显示三段之和；想显示百分比时调用此方法）。"""
        self._total_label = text
        self.update()

    # ------------------------------------------------------------------ #
    # 自绘
    # ------------------------------------------------------------------ #
    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w = self.width()
        h = self.height()
        size = min(w, h)
        # 居中（环形图主要看环，文本居中显示）
        cx = w / 2
        cy = h / 2

        ring_w = max(10, size // 8)
        outer_r = size / 2 - ring_w

        rect = QRectF(cx - outer_r, cy - outer_r, outer_r * 2, outer_r * 2)

        total = self._success + self._in_progress + self._failed + self._skipped
        if total == 0:
            # 空态：灰色细环
            pen = QPen(QColor(COLORS["border_strong"]), ring_w)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(rect)
        else:
            # 从 -90°（12 点钟方向）起画
            segments = [
                (self._success, QColor(COLORS["success"])),
                (self._skipped, QColor(COLORS["warn"])),
                (self._in_progress, QColor(COLORS["primary"])),
                (self._failed, QColor(COLORS["danger"])),
            ]
            start_angle = -90 * 16  # QPainter 用 1/16 度
            for value, color in segments:
                if value <= 0:
                    continue
                span = int(360 * 16 * value / total)
                pen = QPen(color, ring_w)
                pen.setCapStyle(Qt.PenCapStyle.FlatCap)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawArc(rect, start_angle, span)
                start_angle += span

        # 中央文字
        font = QFont()
        font.setPointSize(max(14, size // 6))
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(COLORS["text"]))
        painter.drawText(
            QRectF(cx - outer_r, cy - outer_r, outer_r * 2, outer_r * 2),
            Qt.AlignmentFlag.AlignCenter,
            self._total_label,
        )

        # 下方小字"总数"
        font2 = QFont()
        font2.setPointSize(max(8, size // 16))
        painter.setFont(font2)
        painter.setPen(QColor(COLORS["muted"]))
        caption_rect = QRectF(cx - outer_r, cy + outer_r * 0.35, outer_r * 2, outer_r * 0.6)
        painter.drawText(caption_rect, Qt.AlignmentFlag.AlignCenter, "总数")
