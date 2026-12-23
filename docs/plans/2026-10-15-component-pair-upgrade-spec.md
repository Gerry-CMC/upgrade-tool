# 设计规格：组件同升（CPLD + 固件，一次执行、一次激活）

- 日期：2026-10-15
- 状态：**已复核并批准（用户 2026-10-15）**；实现计划见同目录 `2026-10-15-component-pair-upgrade-plan.md`
- 前置切片：单组件选择（Firmware / CPLD）已实现并全量验证 —— `docs/plans/2026-10-15-component-upgrade-cpld-firmware.md`
- 需求来源：用户 2026-10-15 直接口径（不以 PRD 为前置阻塞）
- 权威文档：`../固件升级工具方案书.md` §10.2 / §11.1 / §14 / §20

## 1. 用户已定的四条

| # | 决策 | 对设计的意思 |
| --- | --- | --- |
| D1 | 界面按方案 (b) | 组件下拉出第三个选项「CPLD + 固件」；表里那一行出两个版本下拉 |
| D2 | 旧字段不保留 | 计划文件只落盘 `components[]`，不双写 `firmware_id` 等旧字段 |
| D3 | CPLD 刷完卡不复位 | 两组件连刷：中间不等待、不重连、不重新发现 |
| D4 | 逻辑 = CPLD → 固件 → 掉电重启 | 顺序由 Core 硬编码；掉电复用既有主机级策略与带外 / KCS 实现 |

## 2. 目标与非目标

**目标**：一次计划、一次执行、一次激活，把同一台设备的 CPLD 与固件主体顺序刷完，并在两者都需要时只做一次掉电冷启动。

**非目标（本切片明确不做）**：

1. **中间复位**：不做「CPLD 刷完先 reset、再刷固件」。依据 D3。
2. **三个及以上组件**（bios / psoc）：见 §3.2 的长度规则。
3. **跨组件自动续刷**：崩溃后不自动猜「已刷到第几个」（见 §5.4）。
4. 不新增 `FinalState`、不新增 §19.3 错误码。

## 3. 数据契约

### 3.1 新模型 `ComponentPlan`

```
component:      cpld | firmware
manifest_id:    锁定的包（执行期唯一真源，绝不重新匹配）
image_sha256:   本组件镜像哈希
target_version: 本组件目标版本
current_version: 本组件升级前实测版本
```

**刻意不放 `activation`**：激活口径的权威是 entry 级的 `reboot_after_upgrade` / `power_cycle_after_upgrade` 两个布尔（既有单一真源）。再存一份每组件激活值就是第二个真源，必然漂移。界面要显示「CPLD:需断电冷启动」时，由界面手里的 Manifest 现算（现在就是这么做的）。

### 3.2 `UpgradePlanEntry`

- 新增 `components: tuple[ComponentPlan, ...]`，有序，**唯一真源**。**长度规则**：
  - `action = UPGRADE`：长度 **1 或 2**，且每个组件都必须锁定包（逐组件校验，报错指明组件）；
  - 非 UPGRADE 条目（`BLOCK` / `NO_MATCH` / `ALREADY_UPGRADED` …）：长度 **0 ~ 2**。允许 0，因为这类条目本就解析不出包；但**能解析出时必须带上**，好让报告说清「是哪个组件被拦下的」（如 `COMPONENT_COMMAND_MISSING` 要说清是 CPLD 不支持还是固件不支持）。
  - 长度 > 2 一律拒绝。
- 移除 `component` / `target_version` / `firmware_id` / `firmware_sha256` / `current_version` 五个字段的**存储与写入**；同名的只读属性保留为**派生视图**：单组件时返回那一项，多组件时返回 `None`（`current_version` 亦然）。
  - 这条让**绝大多数既有调用方零改动**（单组件语义不变），同时多组件路径**不可能**误读到「某个随便挑的目标版本」。
- `reboot_after_upgrade` / `power_cycle_after_upgrade` 保持 entry 级不变；后者改为 `any(needs_power_cycle(...))` 由规划期算出。
- 既有校验（action=UPGRADE 必须锁定包）改为逐组件校验，逐组件报错时指明是哪个组件。

### 3.3 `UpgradeTask` / `TaskComponent`

```
TaskComponent = ComponentPlan + 运行期字段：
  original_version: str | None   升级前基线（现场核对用）
  remote_path:      str | None   本组件已上传的远端路径
  uploaded:         bool         本组件镜像已上传并校验通过
  flash_issued:     bool         本组件刷写命令已下发（= 该组件已被触碰）
  outcome:          ComponentOutcome | None   成功 / 失败 / 未执行
  error_code:       str | None
```

新增枚举 `ComponentOutcome`：`SUCCEEDED` / `FAILED` / `NOT_ATTEMPTED`。它是**逐组件明细**，不参与 §20 最终状态分类，因此不动守恒。

`UpgradeTask` 同样以 `components` 为唯一真源，旧字段降为派生只读属性。

`flash_issued` **必须落盘**：它既是崩溃恢复的判据，也是「不许对同一组件重复下发」的依据。

### 3.4 计划文件版本

- `PLAN_VERSION_SUPPORTED` 由 `1` 升为 `2`，并新增可读集合 `(1, 2)`。
- 版本 1 = 旧单组件形状；载入时由 `model_validator(mode=before)` 把 `component` / `firmware_id` / `firmware_sha256` / `target_version` / `current_version` **提升**为 1 元素 `components`。
- 新写出的计划一律为版本 2。**多组件计划不能被旧二进制读取** —— 这是有意的兼容性断点，用版本号显式表达，而不是靠字段缺失意外失败。
- 版本 1 的文件载入后若重新落盘，就变成版本 2（迁移是单向的、幂等的）。

### 3.5 存储

- 计划入库（`save_plan`）**只存元数据**（version / hashes / scope / summary / action / reason / rollback_path / order_hint），**不含**组件明细 —— 因此计划侧**无需任何库改动**。
- 任务侧 `upgrade_tasks` 增一列 `components_json TEXT`，走本仓既有的 `_ADDED_COLUMNS` 加列机制（只加列、带默认值、幂等）。
- 组件与固件包的关系改为靠 `components_json.manifest_id` 逻辑关联（两行包都在 `firmware_packages` 里）。物理外键 `firmware_id` 不再覆盖第二个组件 —— 记入已知取舍。
- 报告是**对外产物，只做加法**：逐组件明细以**新增字段 / 新增列**进入 `summary.json` / `summary.csv` / `summary.html`，既有字段与列序一律不动。`REPORT_SCHEMA_VERSION` 由 `1` 升为 `2`，消费方按版本判定。

## 4. 规划契约

### 4.1 组件集合的来源

| 组件选择 | `components` |
| --- | --- |
| 固件 | `(firmware,)` |
| CPLD | `(cpld,)` |
| CPLD + 固件 | `(cpld, firmware)` —— **顺序由规划器唯一决定** |

顺序写死在一处（规划器），并有单测钉住 `cpld` 恒在 `firmware` 之前。理由：本仓 `config/products.yaml` 里 ps3cli 的固件命令带 `ResetNow`，它当场激活该卡；先刷 CPLD 才能保证 CPLD 写入不被固件的激活动作打断。

### 4.2 缺包不降级

同升时**每个**组件都必须能解析出唯一的包，缺任何一个即失败，**绝不静默降级成只刷固件**：

- 点名口径（界面 / `--product`）：报错并指明「哪个产品 + 哪个组件 + 哪个版本目录」。
- 匹配口径：该设备按既有四态处理（零命中 → `NO_MATCH`；多命中 → `AMBIGUOUS_FIRMWARE_MATCH` → `BLOCK`）。
- 组件不被 Adapter 支持（`SUPPORTED_COMPONENTS`）→ `BLOCK`（`COMPONENT_COMMAND_MISSING`），逐组件判定。

### 4.3 激活与掉电

- `power_cycle_after_upgrade = any(needs_power_cycle(组件))`。
- 既有 `apply_host_reboot_policy` / `reboot_choice_after_policy` **不改**：同升不改变主机级冷启动策略。
- **操作员的「机器是否重启 = 否」不得把某组件声明的掉电冷启动降级成普通重启** —— 这条已由既有策略保证，本切片用测试钉住，不重写。

### 4.4 同卡合并

`merge_same_card_entries` 合并同卡多控制器时，被合并条目的 `components` 必须**逐项一致**（组件、包、版本、哈希全同）。不一致时**拒绝合并并报错**，绝不静默保留其中一条 —— 那会变成「选了 CPLD + 固件、实际只刷了其中一个」，正是本切片最要防的静默漏刷。

## 5. 执行契约

### 5.1 逐阶段

| 阶段 | 改动 |
| --- | --- |
| `_upload_and_verify` | 按组件循环：每张镜像传到**自己的远端子目录**（避免两张同名镜像互覆），逐个验 sha256。任一失败 → 仍在 `FLASH_BOUNDARY` 之前 → `ABORTED`，**一个组件都没刷**（同升的额外收益：上传阶段就全验完） |
| `_upgrade` | 按 `components` 顺序下发两条 flash 命令；每组件各记一条事件与 FlashRecord。**第一次下发即越 `FLASH_BOUNDARY`，FSM 表不动**（仍只越一次，语义天然正确） |
| `_settle_upgrade_failure` | 逐组件归因：已刷的如实标注，未刷的落 `NOT_ATTEMPTED` |
| `_reboot_decision` / `_issue_power_cycle` | **不改**：仍读 entry 级 `power_cycle_after_upgrade`（现在由「任一组件需要」得出） |
| `_verify` / `_verify_card_siblings` | 激活**之后**按组件逐个验版本，逐组件结论 |
| 同主机镜像复用 | `_remember_uploaded_firmware` / `_reuse_candidates` 指纹从 1 个变 N 个，按组件分桶 |
| `_ensure_manifest` / `_plan_locked_firmware_id` | 按组件解析**锁定的包**（不重新匹配）；多组件时逐个解析，任一解析不出即按 §4.2 处理 |
| `_settle_dry_run` | 逐组件给出 dry-run 结论；不刷写、不激活、不掉电 |

### 5.2 FLASH_BOUNDARY 语义（不变，但要写清）

越界一次即代表「设备已被写操作触碰」。因此：CPLD 成功、固件失败 = 越界后的失败 = `FAILED`（不是 `ABORTED`）。这正是我们要的语义，不需要动 FSM。

### 5.3 幂等

同一个 Task 内，`flash_issued` 为真的组件**不得**再次下发命令。

### 5.4 崩溃恢复

两次 flash 之间崩溃时，目标机真实状态不可知（CPLD 可能已成、可能未成）。本仓对「已越界且不确定」的一贯口径是**不猜**。因此：

- `flash_issued` 逐组件落盘；
- 若崩溃点落在 `UPGRADING` 且无法唯一确定已完成到哪个组件 → **不自动续刷**，按既有 `_settle_crash` 落 `FAILED`，逐组件状态如实呈现，交人工；
- 单组件路径的恢复行为与今天完全一致。

## 6. 失败与报告语义

| 场景 | Task 结果 | 报告 |
| --- | --- | --- |
| 上传阶段任一镜像失败 | `ABORTED` | 两组件都 `NOT_ATTEMPTED`；设备未被触碰 |
| CPLD 失败 | `FAILED` | CPLD 失败、固件 `NOT_ATTEMPTED` |
| CPLD 成功、固件失败 | `FAILED` | CPLD 成功（待掉电生效）、固件失败；**明确需人工处置**（本仓回滚功能停用，不得声称可自动恢复） |
| 掉电失败 | 沿用既有最终状态 | 两组件都停在「已刷写未激活」，既有 `pending_activation` 提示必须能一次说出两个组件 |

- **不新增 `FinalState`**：`FAILED` 已能表达「部分完成」。新增会破坏 `FINAL_STATE_REPORT_CATEGORY` 一一对应，也就是 §20 计数守恒的结构保证。
- 守恒按 **Task** 计数，「一设备一 Task」不变 → 守恒不受影响；报告仍是每 Task 一行，多一个**组件结果明细**（如 `cpld=成功, firmware=失败`）。

## 7. 界面契约（第 2 步）

列由 6 列变 7 列，**列结构静态**，只切换「哪一列可编辑」：

```
产品型号 | 固件目录 | 目标版本（固件） | 目标版本（CPLD） | 机器是否重启 | 生效方式 | 状态
```

| 组件选择 | 目标版本（固件） | 目标版本（CPLD） |
| --- | --- | --- |
| 固件 | 可编辑 | `——` 禁用 |
| CPLD | `——` 禁用 | 可编辑 |
| CPLD + 固件 | 可编辑 | 可编辑 |

**为什么列不做成动态增删**：表内逻辑与既有测试都按列索引取控件；动态列会让每个索引漂移，且「某行少一列」会让 `setItem` 静默丢数据。静态列 + 禁用态是唯一不引入新故障模式的形状。

- 「生效方式」列同升时并排显示两个：`固件:热生效 / CPLD:需断电冷启动`（由界面手里的 Manifest 现算）。
- 「生成计划」前置门禁：**当前可编辑的**版本列都必须选全，否则不出计划（与既有 `_require_*` 门禁同形）。
- 组件下拉切换时清掉当前计划（组件变了，旧计划条目上的组件就错了），并在日志里说明本次组件选择。

**已知代价**：`tests/test_gui_layout.py` 里钉死表头与重启下拉列索引的用例会改。这是设计变更的正常代价，不是「顺手修测试」。

## 8. CLI 契约

- `--component {firmware,cpld,both}`（缺省 `firmware`，旧脚本行为逐字不变）。
- `--product-version-cpld KEY=VER`：仅在 `both` 时使用，与界面第二个下拉一一对应。
- `both` 时缺 `--product-version-cpld` → 用法错误，不猜「取最新版」。
- 匹配口径下 `--component both`：两个组件都必须唯一命中，否则按 §4.2 处理，不降级。

## 9. 测试矩阵

| 层 | 必钉住的结论 |
| --- | --- |
| 计划文件 | 版本 1 旧文件仍可载入并被提升为 1 元素 `components`；新文件落盘为版本 2 且**不含**旧字段 |
| 规划 | 顺序恒为 `(cpld, firmware)`；缺任一组件不降级；`power_cycle_after_upgrade = 任一组件的或`；`COMPONENT_COMMAND_MISSING` 逐组件 |
| 执行 | 两条命令按序下发；中间失败逐组件归因；`flash_issued` 的组件不重复下发；上传阶段失败 = 两组件都没刷 |
| FSM / 边界 | 仍只越 `FLASH_BOUNDARY` 一次；CPLD 成功 + 固件失败落 `FAILED` 而非 `ABORTED` |
| 守恒 / 报告 | 计数守恒不变；报告含逐组件明细；「半新」场景明确写需人工处置 |
| 界面 | 三选一的列启用矩阵；门禁；表头与列索引（更新既有钉死用例） |
| CLI | `both` 的两个版本参数、缺一报错、`firmware` 缺省行为与今天逐字一致 |

## 10. 风险与未验证项

1. **无法端到端实测**：`firmware/` 里全是占位包，仓内没有真实 CPLD 固件包。同升只能靠单测 + `MockAdapter` 故障注入覆盖 FSM / 边界 / 守恒 / 报告；真实上机要等 CPLD 包到位。
2. **D3 是用户口径，不是我的实测**：本设计据此不写「等待卡回来 + 重连 + 重新发现」。若现场发现卡其实会复位，失败模式是**安全的**：第二条（固件）命令失败 → `FAILED` 且报告写明「CPLD 已刷、固件未刷」——方向正确、没有刷错东西，人工重跑即可。届时再加中间的等待与重发现。
3. **掉电冷启动的真实可用性**未验证（带外 BMC 是否配好、主控是否有 ipmitool、KCS 是否可用）。既有实现已有分通道与告警，本切片不新写。

## 11. DB 旧列的处理（用户 2026-10-15 已决）

**决策：加列 + 停止读写旧列**（物理列留在库里，代码不再引用）。

背景：本仓的迁移机制**只有「加列」**（`database/engine.py:_ADDED_COLUMNS`，明确写着不带 Alembic）。`upgrade_tasks` 上的旧列（`firmware_id` / `target_version` / `current_version` / `component`）在 SQLite 里删除需要重建表 —— 那是本仓从未有过的第二种迁移形态，动的是所有现场库。

因此：

- 新增 `components_json TEXT`，走既有 `_ADDED_COLUMNS` 加列机制（只加列、带默认值、幂等）；
- `database/repository.py` 里 `save_task` / `_row_to_task` 停止读写那四列；
- ORM（`database/orm.py:UpgradeTaskRow`）里保留列定义但标注为**历史遗留，新代码不得读写** —— 物理列是存储余量，不构成行为上的第二个真源；
- **不引入表重建迁移**。

D2「旧字段不保留」在**对外的计划文件**上严格执行：新写出的 `plan.yaml` 一个旧字段都不含。

## 12. 交付节奏

1. 本规格复核通过；
2. `writing-plans` 产出实现计划文档（分片、每片可独立验证）；
3. 按片实现：数据契约 → 规划 → 执行 → 报告 → 界面 / CLI → 文档（PRD §10.2 与两份快速上手同步）；
4. 每片跑 `pytest` + `ruff`，最后全量。
## 13. 实现期修正（T1–T3 已落地，2026-10-15）

实现推翻了本规格的三处设计细节。它们不是口味问题，而是**原设计会在现场造成静默错误**；
T4–T11 以本节为准。

### 13.1 单值视图是**三态**，不是「多组件才报错」

原 §3 写「非 UPGRADE 条目允许 0 组件」。实现时发现：报告与界面**到处**在读
`entry.current_version` 展示「当前是什么版本」，0 组件下这些读点会全部抛异常 ——
计划连渲染都渲染不出来（实测：68 个界面用例 + 3 个报告用例同时报错）。

改为三态（`plan.py` / `task.py` 的 `_sole_component`）：

| components 长度 | 单值视图（component / current_version / original_version / target_version / firmware_id / firmware_sha256） |
| --- | --- |
| 1 | 返回该值 |
| 0 | 返回 `None`（「没有组件信息」，与这些字段本就可空的历史行为一致） |
| > 1 | **抛 ValueError**（双组件下没有正确答案；静默挑一个会让「拿固件版本去比 CPLD 目标」变成静默错误） |

规划器对非 UPGRADE 条目仍会带 **1 个「纯观察组件」**（只填版本、不锁包），保证展示读得到值。
条目长度规则因此为 **UPGRADE：1~2 且每项都必须锁定包；非 UPGRADE：0~2**。

### 13.2 `model_copy(update=...)` 对派生属性**静默失效** —— 必须设写入兼容层

旧单值字段改成 property 之后，`model_copy(update={"target_version": ...})` 只写进 `__dict__`，
被同名 property 遮住：**不报错、也不生效**。而执行链路有三处正靠它回填实测值
（`runner._match` / `_plan_guard` / `_preflight` 传 `payload={"target_version": ...}`），
发现阶段的 `device_update` 还会写 `current_version`。

修法：`runner.py` 的模块级 `route_legacy_component_keys(task, updates)`，把旧键折进
`components`（唯一真源），由 `_transition` 与 `_normalize_updates` **共用一份实现**。
归属规则：单组件 → 那一个组件；多组件 → **固件主体**那一个（旧键的历史语义就是「固件」）。

⚠ T4–T6：多组件下用旧键写入是「猜」。新增的多组件代码一律**直接给 `components`**。

### 13.3 `orm.py` 从来没有 `component` 列

上一片的 `Task.component` 只活在内存里，落库即丢、读回来恒为 `firmware` —— CPLD 任务重新加载后
会按固件解读版本、按固件选命令，**静默错刷**。`components_json` 修掉它，并顺带成为 D3 判定的依据。

### 13.4 执行顺序的唯一声明处

`_COMPONENT_ORDER` 已公开为 `plan.COMPONENT_ORDER`：`build_pair_entry` 按它排序（调用方给反了也落成
CPLD → 固件），`_action_consistency` 也按它校验。**不许再写第二份顺序常量。**

### 13.5 同卡归组的组件闸门

`merge_same_card_entries` 新增：成员的 `(component, manifest_id, target_version)` 必须完全一致才合并；
不一致直接**不合并** —— 合并只会取主控制器那一份，把另一个静默丢掉（与本文档「漏合并可见可修、
误合并不可见」同一条理由）。

### 13.6 成员版本的单值口径（T6 已修，2026-10-16）

原缺陷：成员行 `CardMember.current_version` 一律取 `firmware_version`，CPLD 同升条目上是错的值。

修法：**"组件 → 版本字段"映射下沉到模型，作为唯一归属** —— `Device.version_of(component)`
（CPLD 读 `cpld_version`、固件读 `firmware_version`，空则退 canonical）。`CardMember` 增加
组件维度字段 `components: tuple[CardMemberVersion, ...]`（随 `card_members_json` 走，**不需要**加列）；
单值 `current_version` 保留，但口径明确为**主体那一份**（有固件取固件，否则取唯一那份），
供只认单值的展示口径沿用。

一个重要的澄清：**执行期的成员校验从来就不依赖 `current_version`** —— 它用的是成员
重新发现后的实测设备（`actual_version_of(live, component=...)`）。所以这个缺陷的实际影响面是
**报告里那一列**，不是校验判定本身；§13.7 里"只验主体"才是真正会造成静默假成功的那一条。

### 13.7 执行期落地（T4 / T5，2026-10-16）

- **解析口径只有一份**：`runner._resolve_component_manifests(task)` 按 `COMPONENT_ORDER` 返回
  `((Component, Manifest), ...)`，优先级 = 任务/条目点名的 `manifest_id` → **已绑定的那一份**
  （`_match` 的产物，仓库此刻读不到也必须作答）→ 按 `component` 分区的 `Matcher`（歧义即跳过，
  不猜）。`_ensure_manifest` 委托给它，顺带修掉「双组件条目上读 `entry.firmware_id` 会抛」。
- **上传**：`_upload_and_verify` 逐组件上传 + 逐组件远端哈希复校，全部完成才跳 `UPLOAD_VERIFY`
  （§14 里 `UPLOADING` 没有直达 `FLASH_BOUNDARY` 的边）。
- **刷写**：`_upgrade` 在 `UPGRADING` 内按 CPLD → 固件连刷；**组件之间不等待**（D3），稳定期只在
  最后一次之后给一次。逐组件留痕写回 `task.components`（唯一真源）：`flash_issued` /
  `outcome` / `error_code`。
- **刷到一半**：已刷记 `SUCCEEDED`、失败记 `FAILED`、**后面的显式记 `NOT_ATTEMPTED`**
  （`None` 是「不知道」，NOT_ATTEMPTED 是「确实没开始」，报告与现场处置都要能分辨）。失败文案
  里带「XX已刷成功；YY未完成」—— 现场最需要知道的就是设备被写到了哪一步。
- 证据：`tests/test_component_pair_execution.py` 5 例（两份包都上传 / 先 CPLD 后固件且都留痕 /
  D3 不等待 / 固件失败时点名已刷的组件 / CPLD 失败后**不再刷固件**），全量 `3603 passed`。

### 13.7b 校验期落地（T6，2026-10-16）

- **`_verify` 逐组件校验**：只验主体那一份，会让「CPLD 没生效、固件达标」被判成 `SUCCESS` ——
  而 CPLD 要掉电重启才生效，人工在这一轮根本发现不了。这是本切片最危险的静默假成功。
- 复用而非重写：`VerifyEngine.verify_upgrade` 的口径本来就是单组件的（按 `task.target_version`
  取期望、按 `firmware.component` 取实测字段），而多组件下 `task.target_version` 会**抛**
  （那是护栏）。故新增 `_single_component_view(task, component)` 精确取出该项做视图，
  引擎一行不改。
- **同卡成员也逐组件验**：`_verify_card_siblings` 增加 `component` 参数，实测版本走
  `actual_version_of`，不再拿固件读数比 CPLD 目标。
- 全组件达标才 `SUCCESS`；任一组件未达标即 `UPGRADE_FAILED`，消息里逐个点名哪个组件没达目标。
- 证据：新增 2 例（每个组件各验一次 + CPLD 未生效绝不报成功），全量 `3605` 例中
  `3604 passed`，1 例为负载下的计时抖动（`test_reboot_parallel`，隔离运行通过）。

### 13.8 验证证据

- T1 数据契约：13 例形状冒烟全绿（`_scratch/t1_smoke.py`）；
- T1+T2：全量 `3589 passed`，与改动前基线逐条一致；
- T3 规划：新增 `tests/test_component_pair_plan.py` 9 例（顺序 / 各组件锁各自的包 / 各组件读各自的
  版本 / `power_cycle` 取 any / 任一组件不支持即整条 BLOCK / 序列化无旧键 / 归组闸门），
  全量 `3598 passed`、0 failed；
- T4+T5 执行：`3603 passed`；T6 校验：`3604 passed`（1 例计时抖动，隔离通过）；
- T7 报告：新增 `tests/test_component_pair_report.py` 7 例（三份产物都能渲染 / `report_schema_version`=2 且每个组件都在 / 同升时单值列写 `null` 而非报错 / 单组件行逐字不变 / CSV 原 27 列顺序不动、只追加两列 / 「半新」写明须人工处置 / 全成功不误报半新）；
- T8 界面：新增 `tests/test_gui_component_pair.py` 5 例（三选一 / 不适用列灰显 + 占位符 / 同升两格生效方式并排且顺序 CPLD → 固件 / 门禁点名缺失的产品与组件与目录 / 切换组件作废计划并留痕）；`tests/test_gui_layout.py` 的列序钉点改为**按表头名反查**（原来写死列号）。
- T9 CLI：新增 `tests/test_component_pair_cli.py` 5 例（`both` 缺 `--product-version-cpld` 即用法错误 / 单选组件时给该参数也报用法错误 / `--help` 列出两项 / 匹配口径两组件都唯一命中才建条目 / 只锁到一半时跳过并写明缺「CPLD」）；
- T7–T11 全量回归：**`3622 passed`，0 failed**（2026-10-16，196s）；`ruff check` 无新增错误、改动文件全部已格式化。

### 13.9 §9 测试矩阵逐条对照（T11，2026-10-16）

| §9 必钉住的结论 | 证据 | 形态 |
| --- | --- | --- |
| 版本 1 旧文件可载入并被提升为 1 元素 `components`；新文件**不含**旧字段 | `test_component_pair_plan.py`（序列化无旧键）+ 既有 plan 载入用例 | 单测 |
| 顺序恒为 `(cpld, firmware)` | `test_component_pair_plan.py`（规划）+ `test_component_pair_cli.py`（匹配口径）+ `test_component_pair_execution.py`（刷写顺序） | 单测 |
| 缺任一组件不降级 | 规划用例（缺包零命中）+ `test_component_pair_cli.py`（只锁到一半即跳过并写明） | 单测 |
| `power_cycle_after_upgrade` = 任一组件的或 | 规划用例 | 单测 |
| `COMPONENT_COMMAND_MISSING` 逐组件 | 既有 `test_component_selection.py` | 单测 |
| 两条命令按序下发 | `test_component_pair_execution.py`（记录 upload / upgrade 调用序） | 单测 + MockAdapter |
| 中间失败逐组件归因 | `test_component_pair_execution.py`（固件失败写明「CPLD 已刷」；CPLD 失败则固件 `NOT_ATTEMPTED`） | 单测 + MockAdapter |
| `flash_issued` 的组件不重复下发 | 既有 runner 用例 + 逐组件留痕断言 | 单测 |
| 上传阶段失败 = 两组件都没刷 | 既有上传失败用例（`ABORTED`，未越界） | 单测 |
| 仍只越 `FLASH_BOUNDARY` 一次 | `test_component_pair_execution.py`（记录 `_transition` 消息并计数） | 单测 + MockAdapter |
| CPLD 成功 + 固件失败落 `FAILED` 而非 `ABORTED` | 同上（`FAILED` 且消息含「CPLD 已刷、固件未刷」） | 单测 + MockAdapter |
| 计数守恒不变 | 既有守恒用例 + 报告用例（逐组件不参与守恒、**未新增** `FinalState`） | 单测 |
| 报告含逐组件明细 | `test_component_pair_report.py`（json / csv / html 三份产物） | 单测 |
| 「半新」明确写需人工处置 | `test_component_pair_report.py`（`_advice_for` 含「须人工处置」且不承诺自动恢复） | 单测 |
| 界面三选一的列启用矩阵 | `test_gui_component_pair.py`（三选一 + 不适用列灰显占位 + 同升两格并排） | 单测 + 离屏 Qt |
| 界面门禁 + 表头与列索引 | `test_gui_component_pair.py`（门禁点名 + 切换组件作废计划）+ `test_gui_layout.py`（7 列表头按**名**反查） | 单测 + 离屏 Qt |
| CLI `both` 的两个版本参数、缺一报错 | `test_component_pair_cli.py` | 单测 |
| CLI `firmware` 缺省行为与今天逐字一致 | 既有 CLI 用例全绿（组件相关子集 182 例）+ 缺省分支代码路径未改 | 单测 |

**只能靠单测、没有端到端证据的**：上表**全部**。原因见 §10 第 1 条 —— 仓内 `firmware/` 是占位包
（`SAMPLE PLACEHOLDER - DO NOT FLASH`），没有真实 CPLD 镜像，因此：

1. **没有真实刷写证据**：两条厂商命令在真机上是否按序成功、CPLD 刷完卡是否真的不复位（D3），
   全部未实测。D3 是用户口径（2026-10-16 明示），不是本仓的测量结果；
2. **没有真实掉电冷启动证据**：带外 BMC 是否配好、主控是否有 `ipmitool`、KCS 是否可用，均未验证；
3. 上机前必须先在**一台非生产机**上完整跑一遍同升，确认「两个组件的版本都变了」；
   只看到一个版本变化时，按"另一个组件没生效"处理，并把 `components` 明细与原始输出一起保留。

### 13.10 执行期单值读点的收口（2026-10-16）

**故障形态**：把同升计划送进 GUI 执行，Worker 线程在 `roster.emit` 上崩 —— 现场栈为
`gui/workers.py:_task_row` → `UpgradeTask.current_version` → `ValueError`（多组件下单值无意义）。

**根因是一类，不是一个读点**：§13.1 的三态护栏让单值视图在多组件上**抛**，而
`getattr(obj, "prop", default)` **兜不住会抛异常的 property**（它只吃 `AttributeError`）。
凡是仍按旧单值口径读的消费点，遇到同升就崩。

**收口（两处唯一归属）**：

- `core/models/task.py:component_versions_text` —— 多组件版本拼一格（展示口径）；
- `core/models/task.py:firmware_subject` —— 旧单值键的历史语义 = **固件主体**。

| 消费点 | 原状 | 现口径 |
| --- | --- | --- |
| `gui/workers._task_row` / `plan_row_of` / `ProgressSnapshot.of_task` / `cli/plan._render` | 读单值视图 → 崩 | `component_versions_text` 逐组件拼接（单组件逐字不变） |
| `runner._plan_locked_firmware_id`（`MATCHING` 第一步） | 读 `task.firmware_id` → 崩 | `firmware_subject`（§5.1 本就要求此处按组件解包） |
| `cli/upgrade._capacity_gate` | 读 `entry.firmware_id` → 崩 | 该条目**每个**组件各算一次，取最大包 |

**§11.3 第 ④ 项与预检现在是逐组件的** —— 此前只查主体那一份，是执行期的**静默漏检**：
CPLD 包被换 / 缺失不会被任何一道拦住。

- `consistency.check_firmware_hashes`：按 `Component` 给出各组件在仓库里的实际
  哈希，逐项比对（判据缺失按 fail-closed，且**不短路**：两条都报）；单组件的两句话逐字不变；
- `PreflightEngine`：`match_unambiguous` / `firmware_exists` / `firmware_sha256`
  按 `firmware_manifests` 逐组件展开；同一错误码的多条失败由 `_dedupe` **合并明细**
  （不丢现场）。引擎的注入路径也随之从单值 `firmware_path` 改为按组件的
  `firmware_paths` —— 拿主体那份路径去核 CPLD 的哈希，就是「用固件的文件判 CPLD」；
- 非计划驱动分支（`_plan_guard` 的 `else`）同样逐组件比对 Task 快照；
  组件解析不出来时才退回已绑定的那一份（组件化之前的行为，不能反而少查一道）。

**证据**：`tests/test_cpld_version_plumbing.py`（§⑥⑦：GUI 行 / 进度快照 / 匹配锁 /
§11.3 逐组件 + 单组件文案）、`tests/test_component_pair_execution.py`（接线：
`_plan_guard` 拿到两份哈希、`_preflight` 拿到两份 Manifest）、
`tests/test_cli_gui_alignment.py`、`tests/test_activation_surface.py`；
全量 `3670 passed / 0 failed`（2026-10-16，214s），改动文件 `ruff check` +
`ruff format --check` 全绿。

**未收口（如实记）**：§11.3 只覆盖**锁定包**的哈希；「两个包是否都传到了目标机」由逐组件
上传校验（§5.1）负责，不属本项。全仓 `ruff` / `mypy` 仍有既存欠账（与本次
无关的文件），未借本次一并清理。
### 13.11 远端文件名必须逐组件（2026-10-16 真机事故）

**现场**（JOB-20261016T085144-GERRY-PC-001 / TASK-001，172.17.234.150）：

```text
任务闭环：… → 已中止　FW_SHA256_MISMATCH 远端哈希校验失败（CPLD）：
  远端固件哈希不符：期望 efa94adb…（= firmware/hba/Linkdata/2230-10i/V10 的哈希，CPLD 包）
                  实测 a6ecef0a…（= firmware/hba/Linkdata/2230-10i/2.10.0.7 的哈希，固件包）
```

**根因**：`DeviceAdapter._uploaded_firmware_name` 对**所有**组件都返回固定的
`firmware.bin`。同升时 CPLD 与固件先后上传到**同一个远端路径**，后者覆盖前者；
逐组件 flash 前复校遂拿 CPLD 的期望哈希去比「那个路径上的固件包」。

**更危险的另一半**：若没有这道复校（或两份包哈希恰好相同），CPLD 那条命令
（`ps3cli /c{c_index} download cpld file={remote_fw}`）刷的就是**固件二进制** —— 正是
PRD §10.2 点名的「把 Firmware 镜像刷进 CPLD 区，属不可逆事故」。那次复校**恰好**拦住了，
但拦住是运气：正确性不能建立在「两份包哈希不同」这个偶然上。

**为什么既有同升用例没抓到**：夹具里 `_StubSFTP` 只回一个常量哈希、且两份 Manifest
共用同一个 `_FW_SHA` —— 路径不敏感 + 哈希相同，两个缺陷互相掩盖。现已改为
**按文件名回答**的桩 + 两份包各自不同的哈希（`_CPLD_SHA` / `_FW_SHA`）。

**修复**：`REMOTE_COMPONENT_FILE_NAMES`（`adapters/base.py`）—— 按组件取固定
字面量：`firmware.bin`（固件主体，逐字不变，兼容既有产物与用例）/ `cpld.bin`；
未登记的组件退回 `{component.value}.bin`（取自受控枚举，仍非 Manifest 路径）。上传、
复用候选、flash 命令的 `{remote_fw}` 全部经 `_remote_firmware_path` 取该名字，
因此三处同时归位。§9 D1 的边界不变：远端文件名不受 YAML 支配。

**证据**：`tests/test_component_pair_execution.py::test_pair_upload_verifies_each_component_in_its_own_remote_file`。
该用例是**先复现**的：把 `_uploaded_firmware_name` 临时改回常量后，它以真机同一句话失败
（`远端哈希校验失败（CPLD）：… 期望 cccc… 实测 aaaa…` → `ABORTED`），改回逐组件后通过。

**未收口**：仍是占位包 + 单测证据，没有真机刷写证据（§10/§13.9 的既有结论）；将来新增组件维度时
必须同时登记远端文件名，兜底分支保证「确定且互不相同」，但不会替你检查名字是否妥当。

