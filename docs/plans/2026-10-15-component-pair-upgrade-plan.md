# 实现计划：组件同升（CPLD + 固件，一次执行、一次激活）

- 日期：2026-10-15（T1–T11 全部实施完成：2026-10-16）
- 状态：**已实施并验证（2026-10-16）** —— 证据与缺口见文末「实施结果」
- 设计规格（已批准）：`docs/plans/2026-10-15-component-pair-upgrade-spec.md`
- 前置切片（已交付并验证）：`docs/plans/2026-10-15-component-upgrade-cpld-firmware.md`
- 权威文档：`../固件升级工具方案书.md` §10.2 / §11.1 / §11.3 / §14 / §19.3 / §20
- 仓库约定：`CLAUDE.md`

## Aegis Visibility

这次之所以值得一份耐久计划，是因为**契约与持久化被同时改动**：计划文件的形状变了（组件列表取代单组件三字段）、`upgrade_tasks` 多了一列为执行期真相源、而执行侧又必须保住三条不能再谈的安全不变量（`FLASH_BOUNDARY` 只越一次、§20 计数守恒、已下发过的组件不得重复下发）。这四处任何一处漂移都不会当场报错，只会在现场表现为「刷错东西」或「报告说没碰过设备其实碰了」——所以需要把边界先写死，再让每个分片独立可验证。

## 0. Requirement Ready Check

| 项 | 状态 |
| --- | --- |
| 批准来源 | 用户 2026-10-15 当面口径（方案 b）+ 设计规格已复核批准 |
| 范围 | 目标：一次计划 / 一次执行 / 一次激活，把同一设备的 CPLD 与固件顺序刷完 |
| 场景 | 只固件 / 只 CPLD（均已实现）/ **CPLD + 固件**；成功、部分失败、上传失败、掉电失败 |
| 验收证据 | 计划文件形状、逐组件执行留痕、报告逐组件明细、界面三选一与列启用矩阵、全量 pytest |
| 决策变更项 | 无遗留；§11 的 DB 取舍已由用户裁定 |

结论：**可以进入任务分解**。

## 1. Change Necessity

为什么不能只改文档或配置：同升不是「多勾一个选项」，它要求**同一条 Task 内有序刷两份镜像并只激活一次**。当前代码里「一个 Task 一份 manifest、一个 target_version、一次 FLASH_BOUNDARY、一条 FlashRecord」是**结构性的单值假设**，散落在规划器、执行器、报告三处。配置无法表达，文档也改不出行为。

最小代码边界：`core/models/plan.py` + `core/models/task.py`（形状）、`core/planner/planner.py`（顺序与锁定）、`core/executor/runner.py` 的四个方法（上传 / 刷写 / 失败归因 / 校验）、`core/report/`（明细）、`database/`（一个 JSON 列）、`gui/` + `cli/`（入口）。

## 2. TDD Route

```
TDD Route
  mode:        off（会话路由：Aegis TDD off）
  decision:    skipped
  authority:   会话路由 + 仓库既有测试文化（CLAUDE.md）
  posture:     不做 RED/GREEN 仪式；但每个分片必须带回归用例
  reason:      项目未请求严格 TDD；本仓的既有护栏是「回归用例 + 不变量扫描」
               （如 test_flash_command_source.py / test_fsm.py 的做法），沿用即可
  verification: 每片跑定向 pytest；最后 `pytest -q` 全量 + `ruff check` + `ruff format --check`
```

**注意**：`skipped` 只表示**不做测试先行**，不表示不写测试。本切片触及持久化与安全边界，回归用例是硬要求。

## 3. Ripple Signal Triage

命中的信号：**schema、持久化、对外契约（plan.yaml）、公开 API（CLI 选项）、兼容边界、生产/消费两侧（规划写 → 执行读）、重复归属（ORM 旧列）**。信号密集，故必须写明归属与退役。

| 项 | 内容 |
| --- | --- |
| 规范归属 | `UpgradePlanEntry.components` / `UpgradeTask.components`（Core 模型）是**唯一真源** |
| 受影响消费方 | 规划器、执行器（上传/刷写/归因/校验）、报告三产物、GUI 第 2 步、CLI `plan`、DB repository |
| 契约风险 | 计划文件形状变更 → 版本号显式表达，不做「尽力解析」 |
| 回退风险 | 不新增回退分支；**缺组件一律失败，绝不静默降级成只刷固件** |
| 退役 | 四个旧字段退出**写入路径**；版本 1 的**读取**路径作为已证实的兼容边界保留 |

**Existence Check（新表面）**：不新建「每设备多镜像」这个新归属 —— 它落在既有的计划条目 / Task 上；`upgrade_tasks.card_members_json` 已确立「同一 Task 挂一份 JSON 明细」的先例，`components_json` 照抄该形状。**没有新增第二个拥有者。**

## 4. Plan Pressure Test

| 维度 | 结论 |
| --- | --- |
| 归属契合 | ✅ 组件列表落在既有 Entry / Task 上，不新建实体 |
| 上层架构 | ✅ 已比较并否决「拆两个 Task」（`(host_id, device_id)` 唯一性、调度器拒重复、`Layout` 路径与设备锁全部按 host+device 建键，§12 R25）。否决理由记在规格 §2 |
| 退役路径 | ✅ 只退役写入路径（安全）；读取路径保留有理据 |
| 验证范围 | ⚠️ 只能到单测 + MockAdapter 故障注入；**无真实 CPLD 包，无法端到端实测**（见 §10） |
| 任务可执行 | ✅ 每片独立可验证，且都有明确的「不许发生什么」 |

结论：**按计划执行**，并把「无法端到端实测」作为交付时如实声明的缺口。

## 5. 基线引用

- `core/constants.py`：`PLAN_VERSION_SUPPORTED = 1`（:946）、`REPORT_SCHEMA_VERSION = 1`（:958）、`FINAL_STATE_REPORT_CATEGORY`（:752，§20 守恒的结构保证）
- `core/models/plan.py`：`UpgradePlanEntry`（:92）、`plan_version` 校验（:299-303）、UPGRADE 必须锁定包（:187）
- `core/models/task.py`：`UpgradeTask`（:49）
- `database/engine.py`：`_ADDED_COLUMNS` / `_ensure_columns`（:92-111，加列机制）
- `database/orm.py`：`UpgradeTaskRow`（:181）
- `database/repository.py`：`save_plan`（:446，只存元数据）、`save_task`（:481）、task 行映射（:901-950）
- `core/executor/fsm.py`：`_S.UPLOAD_VERIFY → {FLASH_BOUNDARY, ABORTED}`、`_S.FLASH_BOUNDARY → {UPGRADING}`
- `core/planner/reboot_policy.py`：`apply_host_reboot_policy`、`reboot_choice_after_policy`
- `core/activation.py`：`needs_power_cycle`、`POWER_CYCLE_COMMAND`、`HOST_POWER_CYCLE_COMMAND`
- 既有回归：`tests/test_component_selection.py`、`tests/test_gui_layout.py`、`tests/test_fsm.py`、`tests/test_flash_command_source.py`

## 6. 兼容边界

| 边界 | 处理 |
| --- | --- |
| 旧 `plan.yaml`（版本 1） | **必须仍可读**：载入时提升为 1 元素 `components` |
| 新 `plan.yaml`（版本 2，多组件） | 旧二进制度**读不了** —— 有意的断点，用版本号显式表达 |
| 旧库（缺 `components_json`） | 既有 `_ADDED_COLUMNS` 补列，幂等，旧数据无损 |
| CLI 旧脚本 | `--component` 缺省 `firmware`，行为**逐字不变** |
| 界面 | 缺省仍是「固件」；单组件用户看不出区别（除多一列禁用态） |
| 报告消费方 | 只做加法：既有字段与列序不动，`REPORT_SCHEMA_VERSION` 升 2 |

## 7. 任务分解

每片自带「不许发生什么」，完成即跑定向测试。

### T1 · 数据契约（形状与迁移）

- 新增 `ComponentPlan`（component / manifest_id / image_sha256 / target_version / current_version）
- 新增 `TaskComponent`（= ComponentPlan + original_version / remote_path / uploaded / flash_issued / outcome / error_code）
- 新增 `ComponentOutcome`：`SUCCEEDED` / `FAILED` / `NOT_ATTEMPTED`
- `UpgradePlanEntry.components` 为唯一真源；`component` / `target_version` / `firmware_id` / `firmware_sha256` / `current_version` 降为**派生只读属性**（单组件返回该项，多组件返回 `None`）
- `model_validator(mode=before)`：版本 1 的五字段提升为 1 元素 components
- `PLAN_VERSION_SUPPORTED` 升 `2` + 可读集 `(1, 2)`（改 `constants.py`、`models/plan.py:299`、`repository.py:82`）
- `UpgradeTask` 同样处理
- components 长度规则：UPGRADE 为 1 或 2 且逐组件锁定；非 UPGRADE（BLOCK / NO_MATCH / ALREADY_UPGRADED）为 0 ~ 2（能解析出组件就必须带上，好让报告指明是哪个组件被拦）；> 2 一律拒绝
- **不许**：多组件时派生属性返回「随便挑一个」的值；**不许**静默忽略长度 > 2；**不许**给 BLOCK 条目强塞一个占位组件

### T2 · 存储（加列 + 停读写旧列）

- `UpgradeTaskRow.components_json TEXT`；`_ADDED_COLUMNS` 注册
- `save_task` / 行→Task 映射改写 components_json
- 四列旧列停止读写，ORM 标注「历史遗留，新代码不得读写」
- **不许**：表重建迁移；**不许**双写（那会立刻变成第二真源）

### T3 · 规划（顺序、锁定、不降级）

- 规划器由「请求的组件集合」构建有序 components：`(cpld, firmware)`，顺序写死一处
- 逐组件解析锁定包与 `current_version`（CPLD 取 `device.cpld_version`）
- `build_selected_entry` / `build_entry`：`manifest=` → 按组件的 `manifests=`
- `_component_unsupported` 逐组件判定 → `COMPONENT_COMMAND_MISSING`
- `power_cycle_after_upgrade = any(needs_power_cycle(...))`
- `merge_same_card_entries`：被合并条目 components 必须逐项一致，否则报错拒绝
- **不许**：缺任一组件时静默降级；**不许**在缺包时自动取最新版

### T4 · 执行 · 上传

- 逐组件上传到**自己的远端子目录**，逐个验 sha256
- 任一失败 → 仍在边界之前 → `ABORTED`，两组件 `NOT_ATTEMPTED`
- 同主机镜像复用指纹按组件分桶
- `_ensure_manifest` / `_plan_locked_firmware_id` 按组件
- **不许**：两张同名镜像互相覆盖；**不许**上传失败后还去刷任何一个

### T5 · 执行 · 刷写与边界

- 按 components 顺序下发；每组件一条事件 + 一条 FlashRecord
- `flash_issued` 逐组件落盘；已为真的组件**不得**再次下发
- `_settle_upgrade_failure` 逐组件归因（已刷 / 未刷）
- FSM **不动**：第一次下发即越 `FLASH_BOUNDARY`，仍只越一次
- **不许**：CPLD 成功 + 固件失败被判成 `ABORTED`（那是「设备没被碰过」的语义，会误导处置）

### T6 · 执行 · 激活与校验

- `_reboot_decision` / `_issue_power_cycle` **不改**（用回归测试钉住主机级冷启动策略）
- `_verify` / `_verify_card_siblings` 激活**之后**逐组件验版本
- `pending_activation` 提示能一次说出两个组件
- 崩溃恢复：落在 `UPGRADING` 且无法唯一确定已完成到哪个组件 → **不自动续刷**，落 `FAILED` 交人工
- **不许**：拿固件版本去比 CPLD 目标版本；**不许**对 `flash_issued` 的组件重刷

### T7 · 报告

- 三产物增加逐组件明细（新增字段 / 新增列，既有不动）；`REPORT_SCHEMA_VERSION` 升 `2`
- 「半新」场景明确写**需人工处置**（本仓回滚功能停用，不得声称可自动恢复）
- 守恒仍按 Task 计数，**结构不动**
- **不许**：新增 `FinalState`（会破坏 `FINAL_STATE_REPORT_CATEGORY` 一一对应）

### T8 · 界面（第 2 步）

- 组件下拉三选一；表格 7 列静态；按组件切换版本列的启用态
- 「生效方式」同升时并排两个；「生成计划」门禁要求所有**当前可编辑**的版本列都已选
- 组件切换时清空当前计划并在日志里说明本次组件选择
- 更新 `tests/test_gui_layout.py` 里钉死表头与重启下拉列索引的用例
- **体验验收（本片必须可观测）**：
  1. 缺省仍是「固件」——既有用户的日常路径零变化；
  2. 切换组件是**可逆的**，且不静默丢掉已选的版本；
  3. 禁用列必须**看起来是禁用的**（灰显 + 明确占位符），不是一片空白；
  4. 缺包 / 组件不被支持时，提示必须说清**哪个产品、哪个组件、哪个版本目录**，并给出可执行的下一步；
  5. 「选了 CPLD 却跑成固件」这类错位**在界面上不可能发生**（组件与计划同源，切换即作废旧计划）

### T9 · CLI

- `--component {firmware,cpld,both}`；`both` 时新增 `--product-version-cpld KEY=VER`
- `both` 缺 `--product-version-cpld` → 用法错误，不猜
- 匹配口径 `both`：两组件都必须唯一命中，否则按规格 §4.2 处理
- **不许**：改变 `firmware` 缺省下的任何既有行为

### T10 · 文档同步

- PRD §10.2 增补「两者同升」已实现语义（原设计写的是「一次统一重启」，本次落地为一 Task 内串行 + 一次激活）；§19.3 **无需新增错误码**；§20 报告说明逐组件明细
- `快速上手_GUI.md` / `快速上手_CLI.md` 增补同升用法
- `docs/用户手册.md` 同步
- 两份计划文档的状态更新

### T11 · 全量验证与交付

- `pytest -q` 全量；`ruff check`（不新增错误）；`ruff format --check`（不新增未格式化文件）
- 逐条对照规格 §9 测试矩阵，列出**哪条有证据、哪条只能靠单测**
- 如实声明缺口：无真实 CPLD 包 → 无端到端实测

## 8. 验证

| 层 | 证据 |
| --- | --- |
| 计划文件 | 版本 1 旧文件可载入；新文件为版本 2 且不含旧字段 |
| 规划 | 顺序恒为 `(cpld, firmware)`；缺包不降级；不合并不一致的条目；`power_cycle_after_upgrade` 为「任一组件的或」 |
| 执行 | 两条命令按序；中间失败逐组件归因；`flash_issued` 不重刷；上传失败 = 两个都没刷 |
| 边界 | 仍只越 `FLASH_BOUNDARY` 一次；CPLD 成功 + 固件失败落 `FAILED` |
| 守恒 | 计数守恒不变（回归既有用例） |
| 报告 | 逐组件明细存在；「半新」写明需人工处置 |
| 界面 / CLI | 列启用矩阵、门禁、`both` 参数齐全、`firmware` 缺省逐字不变 |

## 9. 风险与未验证项

1. **无端到端实测**：`firmware/` 全是占位包。只能到单测 + `MockAdapter` 故障注入。
2. **D3（CPLD 刷完卡不复位）是用户口径**：据此不写中间等待/重连。若现场发现会复位，失败模式是安全的（第二条命令失败 → `FAILED` 且写明「CPLD 已刷、固件未刷」），届时再加等待与重发现。
3. **掉电冷启动的真实可用性**未验证（带外 BMC / 主控 ipmitool / KCS）。既有实现已有分通道与告警，本切片不新写。
4. **界面列索引变更**会让若干既有界面测试失效 —— 属设计变更的正常代价，逐条更新并写明原因，不做「顺手改绿」。

## 10. 退役与保留

| 对象 | 处置 |
| --- | --- |
| `UpgradePlanEntry` 四个单组件字段的**写入** | **退役**（新计划不再写） |
| 同名**派生只读属性** | **保留**（单组件路径零改动的前提） |
| 版本 1 计划的**读取**路径 | **保留**为已证实的兼容边界 |
| `upgrade_tasks` 四个旧物理列 | **保留**（SQLite 删列需表重建，用户已裁定不引入） |
| `component` / `target_version` 等旧列在 repository 的读写 | **退役** |

## 11. 交付

按 T1 → T11 顺序执行，每片跑定向测试；T11 出全量证据与缺口声明。完成后同步更新 PRD 与两份快速上手，并在交付说明里明确「同升已实现，但未经真实 CPLD 包端到端实测」。

## 12. 实施结果（T1–T11，2026-10-16）

| 任务 | 落地 | 证据 |
| --- | --- | --- |
| T1 数据契约 | `ComponentOutcome`；`ComponentPlan` / `UpgradePlanEntry.components`；`TaskComponent`；`plan_version` 2（可读 1 / 2） | 13 例形状冒烟全绿 |
| T2 兼容层 | `route_legacy_component_keys` 一处实现；`_sole_component` 三态；ORM 旧列退役（加列式迁移，不重建表） | 全量 `3589 passed`，与基线逐条一致 |
| T3 规划 | `build_pair_entry`；`COMPONENT_ORDER`（CPLD → 固件）；同卡合并的组件闸门 | `test_component_pair_plan.py` 9 例；全量 `3598 passed` |
| T4 / T5 执行 | 逐组件上传 / 刷写 / 失败归因；`FLASH_BOUNDARY` 仍只越一次；组件之间**不等待**；失败后不做无谓等待 | `test_component_pair_execution.py`；全量 `3603 passed` |
| T6 校验 | `Device.version_of` + `actual_version_of` 单一归属；`_single_component_view`；逐组件核验 | 全量 `3604 passed` |
| T7 报告 | `report_schema_version` 1 → 2（**只做加法**）；`components` / `component_scope` / `components_half_done`；CSV 追加两列；「半新」写明须人工处置 | `test_component_pair_report.py` 7 例 |
| T8 界面 | 「升级组件」三选一；版本列**每组件一列**（固定 7 列）；不适用列**灰显 + 占位符**；「生效方式」同升**并排**；切换组件**作废计划**；门禁点名缺失的产品与组件与目录 | `test_gui_component_pair.py` 5 例；`test_gui_layout.py` / `test_activation_surface.py` 的列序钉点改为按**表头名 / 类常量**反查 |
| T9 CLI | `--component {firmware,cpld,both}` + `--product-version-cpld`；缺参数即用法错误（不猜版本）；匹配口径两组件都要唯一命中 | `test_component_pair_cli.py` 5 例 |
| T10 文档 | PRD §10.2（同升已落地 + 顺序理由 + 失败语义）/ §20（逐组件明细与三条硬规矩）；两份快速上手；`docs/用户手册.md`；§19.3 **未新增错误码** | 本文档与规格 §13.8 / §13.9 |
| T11 验证 | 全量 pytest、`ruff check`、`ruff format --check`、规格 §9 矩阵逐条对照 | 见下 |

**验证结论（T11）**

* 全量 `pytest -q`：**`3622 passed`，0 failed**（196s）；
* `ruff check .`：仅剩**改动前既有**的基线欠账 `gui/theme.py:369 UP037` —— 本次改动**未新增**任何 lint 错误；
* `ruff format --check`：本次改动的 20 个文件**全部已格式化**；仓内其余 10 个未格式化文件为**改动前既有**；
* 规格 §9 测试矩阵**逐条对照**（哪条有证据、哪条只能靠单测）见规格文档 §13.9。

**诚实缺口（必须随交付一起说）**：仓内**没有真实 CPLD 包** —— `firmware/` 里是占位包
（`SAMPLE PLACEHOLDER - DO NOT FLASH`）。因此本切片**没有端到端实测**：

1. 全部证据是**单元测试 + `MockAdapter` 故障注入 + 离屏 Qt 的界面状态断言**；
2. **D3**（CPLD 刷完卡不复位）是**用户口径**，不是本仓的测量结果；若现场发现卡会复位，
   失败模式是安全的（第二条命令失败 → `FAILED` 且写明「CPLD 已刷、固件未刷」）；
3. **掉电冷启动的真实可用性**未验证（带外 BMC / 主控 `ipmitool` / KCS）；
4. 上机前请先在一台**非生产机**上完整跑一遍同升，并确认**两个组件的版本都变了**。
