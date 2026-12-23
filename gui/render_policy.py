"""界面渲染策略：**没人看的控件不渲染，成串到达的刷新合并成一次**（PRD §22）。

现场问题：多台机器 / 设备批量升级时界面卡顿严重。2026-10-28 实测（64 台设备 × 5 条
远端命令，每条 40 行输出），**一条远端命令要占住主线程 7.08 ms**，构成是：

| 开销 | 单条命令 | 占比 | 为什么这么贵 |
| --- | --- | --- | --- |
| 命令回显列表 `scrollToBottom()` | 4.24 ms | 60% | 每次都要逼 `QListView` 重算布局（3.0–4.2 ms/次） |
| 日志视图 `appendPlainText()` | 2.11 ms | 30% | 视图到 `_LOG_VIEW_MAX_BLOCKS` 封顶后，每次追加都要淘汰旧块 |
| 其余（分桶 / 计数 / 状态推进） | 0.70 ms | 10% | —— |

这两项都是**为没人看的控件付的代价**：批量升级时用户多半既不在日志页、也不盯着命令
列表，可界面照样每条命令都重排一次布局。按"两页都不可见"实测：

* 日志未封顶：**6.26 → 1.02 ms/条（6.2×）**
* 日志已封顶：**7.46 → 1.03 ms/条（7.2×）**

两条规则：

* **不可见就不渲染。** 分桶（`_live_log_buckets`）是权威存储，照写不误；视图只是它的
  一个渲染面，切回该页时由 :meth:`_flush_log_view` 整份重建。命令列表的**内容**不可再生
  （超过 200 条会 `takeItem` 丢掉），所以那里只推迟"滚动"这一个动作，不推迟追加。
* **成串到达就合并。** 命令列表的滚动不跟每次追加走，而是置标记 + 排一个 0 延时定时器：
  同一轮事件循环里到达的 N 条命令只滚一次。

**为什么单独一个模块**：`gui/main.py` 有行数 / God-class 棘轮
（`tests/test_module_size_budget.py`，拆分顺序见 `docs/复杂度欠账.md`）且已经顶死在预算上。
这块逻辑只回答"什么时候**值得**渲染"，与"谁渲染什么"无关，独立成层比塞回主窗口更清楚。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QTimer

from gui.presentation import _TAB_EXECUTION, _TAB_LOG


class RenderPolicyMixin:
    """把"什么时候真的去重绘控件"集中到一处（见模块 docstring）。

    三个标记都是**实例状态**：在这里给类级默认值，`MainWindow.__init__` 不必再写一遍
    （它们只在事件到达时才被改写）。
    """

    if TYPE_CHECKING:
        # ---- 跨类属性（由 MainWindow 在运行时装配）--------------------------
        # 本 Mixin 单独分析时看不到这些属性，mypy 会逐条报 attr-defined；
        # 声明口径与 gui/build.py / gui/refresh.py 的同类块一致（统一 Any，
        # 逐项收紧见 docs/类型欠账.md 的「第二阶段」）。
        execution_command_list: Any
        log_view: Any
        _log_hits: Any
        _log_view_programmatic: bool
        _render_log_view: Any
        _scroll_log_to_bottom: Any

    #: 日志页不可见期间**跳过的视图渲染**；置位后切回本页补一次 :meth:`_render_log_view`。
    _log_view_stale: bool = False
    #: 命令列表的"贴底"请求：`_pending` 合并同一轮事件循环里的多次请求，
    #: `_stale` 记住"视图还没贴底"（隐藏期间不消费，留给切页时补）。
    _command_scroll_pending: bool = False
    _command_scroll_stale: bool = False

    # ------------------------------------------------------------------ #
    # 切页：把隐藏期间攒下的渲染补上
    # ------------------------------------------------------------------ #
    def _after_tab_shown(self, name: str) -> None:
        """页签切到`name`的这一刻，补一次它隐藏期间跳过的渲染。

        必须**推迟**到事件循环下一轮：此刻 tab 刚切过来，控件的可见性与真实尺寸都要等
        布局算完才准（与 `_rebalance_execution_splitter` 是同一个理由）。
        """
        if name == _TAB_EXECUTION:
            QTimer.singleShot(0, self._flush_command_scroll)
        elif name == _TAB_LOG:
            QTimer.singleShot(0, self._flush_log_view)

    # ------------------------------------------------------------------ #
    # 日志视图：不可见就整份推迟
    # ------------------------------------------------------------------ #
    def _log_view_deferred(self) -> bool:
        """当前是否该**跳过**日志视图的即时渲染（这一页没人看）。

        判据里带 `self.isVisible()`：窗口根本没显示（单测 / 无头冒烟）时一律按可见
        处理，保住"写完即可从 `log_view` 读到"的既有契约
        （`tests/test_gui_log_throughput.py` 有三条用例正依赖它）。
        """
        return self.isVisible() and not self.log_view.isVisible()

    def _apply_log_batch(self, batch: list[str], hit_offsets: list[int], keep: int | None) -> None:
        """把这一批日志行写进视图 —— 除非这一页没人看。

        `hit_offsets` 是批内**命中行**的下标，用来把命中索引翻译成块号：
        `appendPlainText` 一次追加恰好 `len(batch)` 个块（空文档时首块被复用，公式同样
        成立），故命中块号 = 本批首块号 + 批内偏移。

        `keep` 是调用方进来时记下的滚动位置（`None` = 追加完滚到底）：用户手动往上翻
        过就别抢他的视线，追加完把滚动条放回原处。
        """
        if self._log_view_deferred():
            # 没人看这一页：只置脏标记，切回去时由 _render_log_view 整份重建。
            # 只在"本来会有内容写进去"时置位 —— 被过滤器整批滤掉的不必补渲染。
            if batch:
                self._log_view_stale = True
            return
        if batch:
            # 程序性写入引起的光标移动**不是**"用户选了一行"：挡掉详情面板的这次改写，
            # 否则每写一行日志就整份重写一次详情面板（实测占日志写入总耗时的 60%）。
            self._log_view_programmatic = True
            try:
                self.log_view.appendPlainText("\n".join(batch))
            finally:
                self._log_view_programmatic = False
            first_block = self.log_view.blockCount() - len(batch)
            self._log_hits.extend(first_block + offset for offset in hit_offsets)
        if keep is None:
            self._scroll_log_to_bottom()
        else:
            bar = self.log_view.verticalScrollBar()
            bar.setValue(min(keep, bar.maximum()))

    def _flush_log_view(self) -> None:
        """把日志页不可见期间跳过的渲染补上（见 :meth:`_log_view_deferred`）。

        整份重建而不是增量补：跳过的批次散落在多次 `_log` 调用里，增量补要重新维护
        "哪一批还没进视图"；而 `_render_log_view` 本来就是从权威存储（`_log_buckets`）
        全量重排的既有实现 —— 复用它才能保证"切回来看到的是一份完整、且与当前过滤器
        一致的视图"，不会出现半截。代价是切页那一下要重排一次（用户自己点的，可接受）。

        幂等：`_render_log_view` 结尾会把标记清掉，重复调用直接返回。
        """
        if not self._log_view_stale:
            return
        self._render_log_view()

    # ------------------------------------------------------------------ #
    # 命令回显列表：合并突发，且没人看就不滚
    # ------------------------------------------------------------------ #
    def _schedule_command_scroll(self) -> None:
        """请求把命令回显列表滚到最新一条 —— **合并突发 + 没人看就不做**。

        不能每条命令都直接 `scrollToBottom()`：那一下要逼 `QListView` 重算布局，
        实测 3.0–4.2 ms/次，而"每台设备每条命令"都会走到这里 —— 64 台设备 × 320 条命令
        实测一项就占主线程开销的 60%，设备越多越明显，正是批量升级卡顿的主因。

        这里只置标记 + 排一个 0 延时定时器：同一轮事件循环里成串到达的命令合并成一次
        滚动。视图不可见时连那一次也不做（没人看，滚动纯属浪费），等切回「任务执行」
        页再补（见 :meth:`_flush_command_scroll`）。
        """
        self._command_scroll_stale = True
        if self._command_scroll_pending:
            return
        self._command_scroll_pending = True
        QTimer.singleShot(0, self._flush_command_scroll)

    def _flush_command_scroll(self) -> None:
        """执行 :meth:`_schedule_command_scroll` 排下的那一次滚动。

        看不见就**不消费** `_command_scroll_stale` —— 留给切页时补，否则"隐藏期间攒下的
        命令"会让列表停在中间，看起来像新命令没进来。
        """
        self._command_scroll_pending = False
        if not self._command_scroll_stale:
            return
        if not self.execution_command_list.isVisible():
            return
        self._command_scroll_stale = False
        self.execution_command_list.scrollToBottom()
