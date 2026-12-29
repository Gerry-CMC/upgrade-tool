# 驱动页签「任务执行」看板（对齐固件『任务执行』页）

日期：2026-12-28
状态：已完成

## 背景

固件侧「任务执行」页（`gui/build.py::_build_execution_tab`）是**步骤条 + 任务表 + 环形图 +
事件流**两栏看板；驱动页签目前只有一个 6 列的「进度看板」小表 + 一条总进度条，缺：

* 步骤条（读取仓库 / 扫描主机 / 制定计划 / 安装驱动 / 生成报告）——用户不知道现在卡在哪一步；
* 环形图（成功 / 跳过 / 进行中 / 失败）——一眼看不出全局收口情况；
* 事件流（状态概览 / 命令与输出）——**命令与输出**目前只能去 `logs/DRV-*/` 翻文件。

## 目标

驱动页签的「进度看板」升级为与固件同构的「驱动任务执行」看板：

| 区域 | 内容 |
| --- | --- |
| 左 · 步骤条 | `WorkflowStepper`：读取仓库 → 扫描主机 → 制定计划 → 安装驱动 → 生成报告（顺序即 `DriverWorker._scan/_install` 的真实执行顺序：先校验仓库与矩阵，再探测主机） |
| 左 · 任务表 | 8 列：主机 / 厂商 / 模块 / 当前版本 / 目标版本 / 阶段 / 状态 / 进度 |
| 左 · 底部 | 并行度 / 安装后重启 / 总进度条 + 状态计数 |
| 右 · 驱动编排 | `CircularProgressChart`（成功 / 跳过 / 进行中 / 失败）+ 图例 |
| 右 · 事件流 | `状态概览`（每 (主机×驱动) 最新一条，最新在上）/ `命令与输出`（journal 流水 + 选中看完整输出） |

## 数据链路（不改判定逻辑）

* `drivers/executor.py`：`_Journal` 增加 `on_log` 旁路（与 `on_progress` 同款：异常一律吞掉，
  观察点绝不能影响安装）；`run_driver_job(..., on_log=...)` 透传。
* `gui/driver_worker.py`：新增两条 Qt 信号 `driver_phase(int)`（步骤条）、`driver_log(dict)`
  （命令与输出）；roster 载荷补 `installed_version`。
* `gui/driver_board.py`（新模块）：看板控件，只做展示与累加；判定仍在 `drivers/planner`。
* `gui/driver_tab.py`：把原「进度看板」区块换成 `DriverBoard`；保留
  `driver_progress_table / driver_progress_bar / driver_progress_label` 三个别名与
  `_reset_progress_board / _on_roster / _on_stage` 三个方法（既有调用点与测试不破）。

## 边界 / 不做

* 不新增 Job 表、不写 SQLite、不碰固件 FSM（与既有驱动流程一致）。
* 不在看板上重复「扫描 / 安装」入口（入口仍只有页签顶部那一排）。
* `CircularProgressChart` 只加一个可选 `skipped` 段（默认 0），固件侧调用与断言不变。

## 验收

1. 扫描只读：步骤条停在「制定计划」；看板提示「扫描为只读操作，不产生安装进度」。
2. 安装：步骤条 0→1→2→3→4 推进，结束时第 5 步标完成；环形图 4 段计数与表内状态一致；
   `命令与输出` 逐行出现（连接 / 上传 / 安装 / 校验），选中一项能在详情框看到完整输出。
3. 全量 pytest 绿；`tests/test_module_size_budget.py` 绿（`gui/widgets.py` 仍 < 1000 行）。
4. GUI 截图核对布局（子进程 offscreen 渲染）。

## 验证记录（2026-12-28）

* `pytest tests/test_driver_gui.py tests/test_driver_executor.py tests/test_module_size_budget.py -q`
  → 57 passed；全量 `pytest -q` → 4248 passed / 1 failed（`tests/test_ci_encoding.py` 找
  外层仓库 `.github/workflows/ci.yml`，本 checkout 没有该文件，与本改动无关）/ 2 skipped。
* `ruff check .` → All checks passed；改动文件 `ruff format --check` 干净。
* 新增/改测试：8 列表头、步骤条 states、`chart` 四段计数、`events` 文本、`command_list` +
  选中后 `command_detail` 多行文本、`driver_phase`/`driver_log` 信号存在；执行器
  `test_journal_observer_emits_command_lines_same_as_file`、
  `test_journal_observer_exception_does_not_break_install`；`SKIPPED` 终态 stage 由
  「完成」改「跳过」的断言同步更新。
* 布局实测（1680×1020，offscreen）：看板 8 列等宽 177/178px；状态计数标签 494px 不截断；
  右栏 420×483，环形图 130–150px，事件流页签 232px（命令列表 94px / 详情 100px）。
  为此把纵向分割器比例由 `[280,460]` 调到 `[240,520]`，环形图 `maxHeight=150`。
* 已知限制：事件流/命令列表在 394px 宽下长行会换行（已开 `setWordWrap`），
  单行首行过长时仍以详情框为准。

## 追加（同日）：驱动详细流水**实时**进主「日志」页

现场诉求：「驱动升级的详细日志，能否增加打印？」—— 之前主「日志」页（本次运行·实时）只有
结果汇总那几行，逐条流水只在驱动页看板的「命令与输出」里（`DRV-*` 目录的历史回看本来就能读）。

* 落点只在 `gui/driver_tab.py`（`gui/main.py` 已到行数预算，不动）：
  `_on_log` → `board.add_log` + `_print_detail`；纯函数 `_driver_log_lines` /
  `_driver_command_block` / `_driver_verdict` / `_split_rc` 可单测。
* 形态与固件命令同一套（`MainWindow._on_live_event`）：每行带 `[主机]` 前缀（主日志逐行分桶，
  续行不带前缀会掉进 `(全局)`），续行缩进两格（落进「只看命令与输出」口径），命令块 =
  分隔线 + `驱动·安装　<地址>　成功 · $ sudo -n rpm -Uvh …` + 缩进输出。
* 安装命令分两行来（命令本身 → `rc=N\n<输出>`）：命令先存 `_pending_command`，等 `rc=` 到了
  再合成命令块（结论词要退出码，判据复用 `gui.presentation._remote_verdict`）；没等到 rc
  就换阶段（异常）或任务结束时由 `_flush_pending_commands` 补打，不丢行。
* 详情面板：登记进 `_exec_records` / `_log_command_lines`（`task_id` 用 `DRV:` 前缀，
  与固件按 task_id 归组的记录互不相干；这两张表只被 `_log_detail_text` 读取）——
  点日志页那条命令行能看到「结论 / 输出」，而不是「这一行不对应任何远端命令输出」。

### 验证记录（追加）

* `pytest tests/test_driver_history.py -q` → 13 passed（新增 5 条：主机分桶 + 命令块、
  详情面板、命令过滤口径、异常补打、纯函数前缀/缩进）。
* `pytest tests/test_driver_*.py tests/test_gui_log_throughput.py tests/test_gui_field_feedback.py
  tests/test_gui_presentation.py tests/test_gui_layout.py tests/test_job_log.py
  tests/test_live_observability.py tests/test_module_size_budget.py -q` → 239 passed / 1 skipped。
* `ruff check .` → All checks passed；改动文件 `ruff format --check` 干净。
* 离屏实测（MainWindow + 手工喂 payload）：日志页分组 `(全局)` / `172.17.234.150` /
  `172.17.234.151`；「只看命令与输出」过滤下只留命令块与缩进输出；点命令行详情为
  `结论：成功` + 完整输出。
