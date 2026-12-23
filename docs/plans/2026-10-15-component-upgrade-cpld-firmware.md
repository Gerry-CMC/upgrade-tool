# 实现计划：组件化升级 v1（Firmware / CPLD 可选）

- 日期：2026-10-15
- 状态：**已实现（2026-10-15）**
- 落地核对（2026-10-15）：GUI 第 2 步「升级组件」下拉 + CLI `plan --component {firmware,cpld}`
  已接通；`Component` 枚举与 `COMPONENT_LABELS`、`ErrorCode.COMPONENT_COMMAND_MISSING`、
  Manifest / 计划条目 / Task 的 `component` 字段、`Device.cpld_version`、Matcher 组件**分区**、
  计划期组件可用性阻断（Core）、Linkdata CPLD 内置模板与 `cpld_upgrade_command` 覆盖、
  按组件取实测版本（校验）、PRD §10.2 与 §19.3、两份快速上手均已同步。
  回归用例：`tests/test_component_selection.py`。
- 落地核对（2026-10-16）：**入库侧**补齐 —— `products.yaml` 的 `cpld_upgrade_command` 打通
  读 / 校验 / 写（与 `upgrade_command` 同权），「上传固件」对话框新增「升级组件」并把选择写进
  `manifest.component`；表内 26 个声明 CPLD 的型号已填齐该键。
  见 `2026-10-16-cpld-upload-and-command-bridge.md`（§11 执行结果）。
- 仍缺的实据：CPLD 刷完是否需要**掉电冷启动**（决定 `power_cycle_required` 声明）。
  未确认前 CPLD 条目的激活语义与固件同口径，不新增硬编码。
- 未实现（明确不做）：CPLD + Firmware **同一次激活**（见下方"不在本期范围"）。
- 父计划/父设计：本仓 `../固件升级工具方案书.md` §10.2（原设计为"组件化 Manifest，匹配键 (设备身份, component)"）
- 需求来源：**现场实际需求，不以 PRD 为前置阻塞**。用户口径（2026-10-15）：
  "所有的需求不依赖 PRD，应根据实际需求，然后更新 PRD 及相关的文档。"
- 仓库约定：`CLAUDE.md`

## 1. 需求与验收

现场诉求（用户原话）：**CPLD 和 Firmware 升级如何选择 —— GUI 界面没有看到选择入口。**

| 项 | 需求 | 验收证据 |
| --- | --- | --- |
| R1 | 操作员能在界面上**选择本次升级哪个组件**（Firmware / CPLD） | GUI 第 2 步出现「升级组件」选择器；选择被带进计划文件 |
| R2 | 同一张卡可以**只升 CPLD**，也可以**只升 Firmware** | 计划条目的 `component` 字段 + 执行期日志；两种选择各自跑通 |
| R3 | CPLD 镜像与固件镜像**互不污染匹配**：同卡两份 Manifest 不再判歧义 | 匹配按组件分区，歧义只在同组件内判定 |
| R4 | CPLD 刷写命令**不靠猜**：Adapter 内置**实据模板**，产品表可选覆盖；没有实现的家族**计划期阻断** | 内置 `ps3cli /cx download cpld file={remote_fw}`（实据 = 仓内 ps3cli 帮助页）；`cpld_upgrade_command` 覆盖走同一套三道自证；缺能力 → 计划 `BLOCK`（`COMPONENT_COMMAND_MISSING`） |
| R5 | 设备侧能给出**当前 CPLD 版本**，且校验按组件取字段 | `Device.cpld_version`（解析 `CPLD Version = Vxx`）+ `VerifyEngine._actual_version(component=…)`；CPLD 条目不拿固件版本比目标 |

**明确不在本期范围（不得静默半做）**：同一台设备 **CPLD + Firmware 同一次激活**（原设计的
"CPLD → Firmware → 一次统一重启"）。它需要执行期在**一条 Task 内刷两次镜像**
（preflight / backup / upload / flash / verify 全部按组件循环），涉及
`core/executor/runner.py`（3300 行、表驱动 FSM、FLASH_BOUNDARY 安全边界）。
本期**不暴露**"两者同升"选项 —— 宁可少一个入口，也不做"选了两个只刷一个"的静默漏刷。

## 2. 设计

### 2.1 组件维度落点

| 项 | 设计 |
| --- | --- |
| 新枚举 | `constants.Component`：`firmware`（缺省）\| `cpld` |
| Manifest | 新增 `component: Component = FIRMWARE`。旧 Manifest 不写 = firmware，行为完全不变 |
| 匹配 | `component` 是**硬性分区维度**，不是身份优先级：先按组件把仓库分区，再在分区内跑既有六级收窄。歧义只在同组件内判定 |
| 运行期选择 | 操作员在**第 2 步**选本次刷哪个组件（GUI）/ `--component`（CLI）。本期**单选** |
| 计划条目 | 新增 `component: Component = FIRMWARE`。条目仍是"一设备一条"，路径/锁/调度/守恒口径全部不变 |
| Task | 新增 `component`，由 `build_tasks_from_plan` 抄入 |
| 刷写命令 | 按组件取：firmware → 既有 `upgrade_command` / 内置模板；cpld → `products.yaml` 新增的 `cpld_upgrade_command`，过**同一套三层自证** |
| 可用性 | 产品同时满足"仓库里有 `component: cpld` 的包"且"products.yaml 声明了 `cpld_upgrade_command`"才允许选 CPLD；否则界面禁用并给出原因 |

### 2.2 为什么不采用"两条计划条目"

原设计把匹配键写成 `(设备身份, component)`，等价于"一台设备两条条目"。落地时发现三处硬约束：

1. `UpgradePlanDocument._unique_device_per_plan`（plan.py:296-308）与
   `scheduler.plan_execution_order`（scheduler.py:119-131）都以 `(host_id, device_id)` 去重；
2. `paths.Layout` 的全部按设备目录（logs / backup / progress / 远端锁）键都是
   `host_id` + `device_id`（§12 R25）。两条条目会**写进同一个目录**，日志与备份互相覆盖；
3. 报告、守恒校验、GUI 设备表都以 `device_id` 为行键。

因此本期把 `component` 放在**条目内部**（一条条目一个组件），
以"一次运行一个组件"换取路径/锁/报告口径不变。这是**有意的取舍**，不是遗漏。

## 3. 兼容边界（不得破坏）

1. 旧 `manifest.yaml` 不带 `component` → 按 `firmware` 处理，匹配/计划/执行逐字不变。
2. 旧 `plan.yaml` 不带 `component` → 读到 `firmware`。`plan_version` **不升**。
3. 未配置 `cpld_upgrade_command` 时，一切既有行为不变（CPLD 入口仅禁用）。
4. §9 D1 不破：命令字面量仍在 Adapter / `products.yaml`，Manifest 里不出现命令。
5. FLASH_BOUNDARY、计数守恒、升级后版本验证、计划一致性五项校验**一条都不减**。

## 4. Change Necessity

- 仅靠配置/文档无法替代：`component` 必须是 Manifest 与计划条目上的**数据字段**，
  否则同卡的第二份包必然把固件的匹配打成歧义（`AMBIGUOUS_FIRMWARE_MATCH` 硬阻断）。
- 最小代码边界：`constants` + `core/models/manifest.py` + `core/matcher/matcher.py` +
  `core/planner/planner.py` + `core/models/plan.py` + `core/models/task.py` +
  `cli/builders.py` + `adapters/base.py` + `config/products.yaml` + GUI 选择入口。

## 5. TDD Route

- mode: `off`（本会话 Aegis TDD 模式）
- decision: `skipped`
- authority: 项目/用户未要求 strict TDD
- 测试姿态：随改动补聚焦回归；每个任务跑聚焦用例 + 全量 pytest + ruff
- verification：见 §8

## 6. 任务

### T1 枚举与 Manifest 字段
- `constants.py`：新增 `Component(_StrEnum)`、`COMPONENT_LABELS`、`CPLD_COMMAND_MISSING` 错误码。
- `core/models/manifest.py`：`component: Component = Component.FIRMWARE`。
- 测试：不写 `component` 的旧包仍加载；写了 `cpld` 的包 `component == CPLD`；未知取值拒载。

### T2 匹配按组件分区
- `core/matcher/matcher.py`：新增按组件过滤的入口（`Matcher(manifests, component=...)` 或
  `partition_by_component`）；组件维度**先于**六级收窄。
- 测试：同卡 firmware+cpld 两份包，各自在所属组件内唯一命中；不传组件时行为与今日一致。

### T3 计划条目与 Task 携带组件
- `core/models/plan.py`：`UpgradePlanEntry.component: Component = Component.FIRMWARE`。
- `core/models/task.py`：`UpgradeTask.component`。
- `cli/builders.py`：抄入 `component`。
- 测试：旧 plan.yaml 读得进；新计划带 `component: cpld` 往返一致。

### T4 Planner 按组件出条目
- `core/planner/planner.py`：`build_entry` / `build_selected_entry` 接受组件；
  组件无可用包 / 无可用命令时按 §19.3 错误码出 `BLOCK`。
- `cli/plan.py`：`--component {firmware,cpld}`，缺省 firmware。
- 测试：选 cpld 生成 `component: cpld` 的条目；未配置命令时 BLOCK 且原因可执行。

### T5 Adapter 按组件取命令
- `adapters/base.py`：命令解析按 `manifest.component` 选择 `upgrade_command` 或
  `cpld_upgrade_command`，复用既有三层自证与 `flash_command_rejected()`。
- `config/products.yaml`：新增可选键 `cpld_upgrade_command`（含注释说明该怎么填）。
- 测试：未配置→拒绝且不静默退回内置模板；配置非法→拒绝；配置合法→采用。

### T6 GUI 选择入口
- `gui/build.py` 第 2 步：新增「升级组件」选择器（Firmware / CPLD），CPLD 不可用时禁用并给原因。
- `gui/main.py` / `gui/workers.py`：选择随计划一路带进 Core。
- 测试：列存在、默认 firmware、不可用时禁用、选择被带进计划。

### T7 文档同步（需求先行，文档随后）
- `../固件升级工具方案书.md` §10.2 改为**已实现口径**（组件枚举、分区匹配、运行期单选、
  命令归属、错误码、本期不做的"同次激活"）。
- `../固件升级工具方案书.md` §19.3 增补新错误码。
- `快速上手_GUI.md` / `快速上手_CLI.md` / `docs/用户手册.md` 增补组件选择与 CPLD 配置步骤。

## 7. 风险

- `fwtype` 类选择器写错可能把固件镜像刷进 CPLD 区（**不可逆**）→ 故命令**必须人工声明**，
  代码内不内置任何 CPLD 命令猜测；未声明即阻断。
- `firmware_id` / `firmware_sha256` 字段名在 `component: cpld` 时语义为"本条锁定的镜像" —— 
  改名会波及全仓与既有计划文件，本期**保留字段名并在文档中澄清**。
- 组件选择新增运行期自由度：必须保证"未选择"≠"静默跳过"，一律走显式错误码。

## 8. 验证

在 `FirmwareManager/` 下用仓库 venv：

```
.venv/Scripts/python.exe -m pytest tests/ -q
.venv/Scripts/python.exe -m ruff check .
```

验收证据：GUI 可选择组件；两种选择各自生成正确的计划；
未配置 CPLD 命令时**在计划期**被明确阻断并给出可执行指引。

## 9. 保留 / 退休

- 保留：既有 `upgrade_command`（firmware 组件）与内置模板；旧 manifest / 旧 plan 读取路径。
- 退休：无。本期不删任何既有命令路径或字段。
- 待办（阶段 2）：同一设备"CPLD + Firmware 一次激活"。触发条件 = 拿到 CPLD 刷写实据
  且需要把两次刷写并进一次重启时；届时要动的是 runner 的按组件循环，**不是**本期的字段口径。
