# 实现计划：BMC 带外 / 执行方式弹窗 / 组件化 CPLD 升级

- 日期：2026-10-14
- 状态：**已实施（2026-10-14）** —— R1/R2/R3 代码落地并验证；R4 设计已写入 PRD §10.2，实现待厂商 CPLD 实据
- 权威文档：`../固件升级工具方案书.md`（PRD，§7/§14/§17/§19.1/§27/§28/决策 D3）
- 仓库约定：`CLAUDE.md`

## 1. 范围与验收

| 项 | 需求 | 验收证据 |
| --- | --- | --- |
| R1 | 主机清单 / Excel 模板 / 编辑表格新增 **BMC 地址、BMC 用户名、BMC 密码** | 新单测 + Excel 列往返 + 清单写回 |
| R2 | 掉电重启改由**主控带外**（`ipmitool -I lanplus`）下发，**被控机 KCS 兜底** | 三条路径单测（带外成功 / 带外不可用→KCS / 都不可用→如实失败） |
| R3 | 执行方式弹窗：**是=真实执行，否=dry-run**，默认落在 dry-run | GUI 文案与默认按钮回归 |
| R4 | 设备支持 CPLD 单独 / Firmware 单独 / 两者同时升级 | 设计写入 PRD；实现待厂商 CPLD 命令实据 |

## 2. TDD Route

- mode: `off`（本会话 Aegis TDD 模式）
- decision: `skipped`
- authority: 项目/用户未要求 strict TDD
- 测试姿态：回归测试随改动补齐（不强制 RED/GREEN）；每个任务跑聚焦用例 + 全量 pytest
- verification：见 §6

## 3. 兼容边界（不得破坏）

1. `bmc_credentials_env` **保留**，且与明文口令**同时存在时环境变量优先**；不写任何 BMC 字段的主机行为完全不变。
2. 带外**仍只放行** `chassis power status`（只读）；本次**唯一**新增的带外写命令是 `chassis power cycle`。
3. 口令**绝不进 argv**（走 `ipmitool -f <临时文件>`，用完即删）、**绝不进日志/报告**（`SecretStr` + 既有脱敏）；**不落 DB**（约束 12）。
4. 固件仓库 / 既有 plan.yaml 不含 `component` 时按 `firmware` 处理，行为不变。

## 4. Change Necessity

- R1：需要新增数据字段与其校验、清单写回、Excel 列、GUI 列、DB 列 —— 配置/文档无法替代。
- R2：需要在 TaskRunner 内新增"主控带外下发 + 回退裁决"代码路径。
- R3：GUI 文案 + 默认按钮变更。
- R4：需要新的匹配维度 `component`；否则同卡再加一份 CPLD manifest 会命中 >1 触发 `AMBIGUOUS_FIRMWARE_MATCH` 阻断（planner.py:146）。

## 5. 任务

### T1（R1）BMC 三字段贯通

- `firmware_manager/core/models/host.py`
  - 新增 `bmc_username: str | None`、`bmc_password: SecretStr | None`（`repr=False`）。
  - `bmc_address` 增加别名 `bmc_ip`（`AliasChoices`）。
  - **删除** `_no_plaintext_bmc_secret` 的"有地址就必须有 env 名"硬约束（改为允许只做带外 ping）。`bmc_credentials_env` 校验器保留。
  - 新增只读属性/方法：`bmc_login()` → 返回 `(username, password | None)`，环境变量优先；`has_bmc()`。
- `firmware_manager/inventory/writer.py`：`HostDraft` 加 `bmc_address/bmc_username/bmc_password`；`to_entry()/drafts()/draft_from_host()` 同步（`draft_from_host` 不带出明文）。
- `firmware_manager/inventory/excel.py`：`COLUMNS` 追加 3 列（BMC地址IP / BMC用户名 / BMC密码）+ 别名；模板示例行、填写说明、`export_hosts`（密码列**留空**）、`import_into`。
- `gui/wizard.py` 「编辑主机清单」：加 3 列表头/列宽；**把硬编码列号（3/4/5/6）改成 `headers.index(...)` 取值**，BMC 密码用掩码 `QLineEdit`（留空=保持原样，与 SSH 密码同语义）。
- `firmware_manager/database/orm.py` + `repository.py`：`HostRow` 加 `bmc_username`（**非敏感**）并写入；`bmc_password` **不落库**；若存在 row→Host 映射一并补。
- `tools/easy.py` `_edit_host`：增加 BMC 地址/用户名/口令三个提问（口令留空=保持原样）。
- PRD §7 清单样例（约 297 行）更新为含 BMC 三字段。
- 测试：新增/扩展 `tests/test_host_bmc_fields.py`：明文口令合法、`repr` 不含明文、env 优先、Excel 三列往返、writer 保留其它字段。

### T2（R3）执行方式弹窗

- `gui/main.py` `_on_upgrade`：文案改「是=真实执行 / 否=dry-run 演练」，语义改为 `is_dry = (choice == No)`，并显式传 `defaultButton=No`（默认演练）；二次确认仅在真实执行时弹。
- 同步该文件相关注释/docstring 与受影响的 GUI 测试文案。

### T3（R2）主控带外掉电重启，KCS 兜底

- 新增 `firmware_manager/core/oob_power.py`：构造并执行**主控本机**的
  `ipmitool -I lanplus -H <bmc> -U <user> -f <口令临时文件> chassis power cycle`
  （走 `local_process.run_local`，`creationflags=CREATE_NO_WINDOW`；口令临时文件 `finally` 删除），返回带"用了哪条通道/失败原因"的结构化结果。白名单常量只含这一条写命令。
- `firmware_manager/core/executor/runner.py` `_issue_power_cycle()`：**先带外、后 KCS**；两条都不可用时写清两边的失败原因（不复用会误导的错误码）。
- `firmware_manager/core/activation.py`：`power_cycle_notice()` 文案改为"主控带外下发，KCS 兜底"。
- `firmware_manager/transport/liveness.py` 文档口径同步（允许的带外写命令只有 `chassis power cycle`）。
- PRD §240/§27/§709/§1197-1201/当事决策 D3 更新；`tests/test_activation_surface.py`、`tests/test_cli_gui_alignment.py`、`tests/test_host_reboot*.py` 相应更新。
- 测试：带外成功不下发 KCS；无本地 ipmitool/BMC 不可达时回退 KCS；两边都失败时错误信息含两个原因。

### T4（R4）组件化 CPLD / Firmware 升级 —— 详细设计（用户已选方案 A）

**问题**：现架构是"一台设备一份 manifest、一个 target_version"，且 planner 对同一设备
命中 >1 份 manifest 直接判 AMBIGUOUS_FIRMWARE_MATCH 阻断（planner.py:146）。所以给同一张
卡再加一份 CPLD 包，会把 FW 的匹配也一起打成歧义。三种场景（只升 CPLD / 只升 FW / 同时升）
需要一个新的匹配维度。

**设计（方案 A：组件化 Manifest）**

1. Manifest 增字段 `component`（数据，非命令）：取值 `firmware`（缺省）| `cpld` | `bios` | `psoc`…；
   `extra="forbid"` 下新增枚举，旧 manifest 不写 = firmware，行为不变。
2. 匹配键改为 `(identity, component)`：planner 先按 component 把仓库 manifest 分组，
   歧义只在**同一组件内**判定 —— CPLD 包不再污染 FW 的匹配结论。
3. Plan 条目增 `component`（缺省 firmware）；`plan_version` 不升（加可选字段向后兼容），
   旧 plan.yaml 读得进、按 firmware 处理。
4. 组件顺序：**CPLD → Firmware → 一次统一重启/掉电**。同一设备的多个组件 Task 串行执行，
   激活动作只在全部组件刷完后发生一次（沿用现有 power_cycle_after_upgrade 主机级盖章）。
5. Adapter 侧：新增 `flash_command_template(component)`（默认实现取现有内置模板）；
   CLI 选择器（如 ps3cli 的 `fwtype=<val>`）**留在 Adapter 常量里**，不进 Manifest（守住 D1）。
   products.yaml 的 upgrade_command 仍只覆盖 firmware 组件；CPLD 用 Adapter 内置模板。
6. 版本校验：沿用 Manifest.version.field/regex，CPLD 声明 `field: CPLD Version`；
   扫描列表新增"CPLD 版本"列；报告按组件分别给结论。
7. 安全：每个组件各自有 FLASH_BOUNDARY；组件失败不再继续刷下一个组件（避免半新半旧）。

**实现前置（阻塞，缺一不可）**

- 厂商实据：`ps3cli /cx|/pswx download` 刷 CPLD 的**真实命令**与 `fwtype` 取值；
- `CPLD Version` 的**稳定**匹配串（当前只见于一次扫描原始输出：V10/V17/V18）；
- CPLD 刷完是否需要掉电冷启动（决定 power_cycle_required 的声明）。

实据到位前**不写半截 adapter**：写错 `fwtype` 可能把 FW 镜像刷进 CPLD 区，属不可逆事故。
本计划 + PRD §10.2 增补即为该项当前交付物。

## 6. 验证

在 `FirmwareManager/` 下用仓库 venv：

```
.venv/Scripts/python.exe -m pytest tests/test_host_bmc_fields.py -q
.venv/Scripts/python.exe -m pytest -q
.venv/Scripts/python.exe -m ruff check .
```

## 7. 风险

- 明文 BMC 口令使清单成为敏感文件：靠"导出/模板留空、不落库、不落日志、不进 argv"约束，与现有 SSH 密码同级别；PRD §19.1 需同步说明。
- 主控打包成无控制台的 exe：带外 ipmitool 必须走 `run_local`，否则会闪黑窗（见 local_process.py 的现场记录）。
- 改 GUI 列号容易漏改保存映射：以 `headers.index` 为唯一来源。

## 8. 保留 / 退休

- 保留：`bmc_credentials_env`（兼容既有清单与不想写明文的环境）、被控机 KCS 路径（兜底）。
- 退休：无。本次不删任何既有命令路径。

## 9. 实施结果（2026-10-14 落地）

- **R1**：BMC 三字段贯通清单 / Excel 模板与导入导出 / 编辑表格 / DB（仅 `bmc_username` 落库）/ `easy` 向导；`bmc_password` 为 `SecretStr`，导出与模板一律留空。新增 `tests/test_host_bmc_fields.py`（19 例）。
- **R2**：新增 `core/oob_power.py`（主控带外 `chassis power cycle`，口令走 `-f` 临时文件、`finally` 删除）；`TaskRunner._issue_power_cycle()` 改为"带外优先 → KCS 兜底 → 两者皆失败如实报错"。凭据解析统一收口到 `Host.bmc_login()`（`liveness.ipmi_power_status` 一并改走它，消除第二份解析）。
- **R3**：`gui/main.py._on_upgrade` 改为「是=真实执行 / 否=dry-run」，显式 `defaultButton=No`（默认演练）。
- **R4**：设计写入 PRD §10.2（组件化 Manifest、匹配键 `(身份, component)`、CPLD → Firmware → 一次统一激活）；**实现阻塞**于厂商 CPLD 命令实据。

**验证**：聚焦用例全绿（`test_host_bmc_fields` / `test_oob_power` / `test_power_cycle_execution` / `test_liveness` / `test_inventory_excel` / `test_gui_wizard_dialogs` / `test_activation_surface` 等）；全量 `pytest -q` = **2 failed, 3536 passed**，两条失败为**仓库既有**且与本次改动无关（`test_shipped_catalog_still_loads_clean`、`test_every_adapter_tool_is_declared_in_the_products_table` —— `config/products.yaml` 与 `adapters/` 均未被改动）。`ruff check .` 仅剩 `gui/theme.py:369 UP037`（HEAD 既有；`QPalette` 是 TYPE_CHECKING-only 导入，按提示去引号会导入期 NameError，不应"修复"）。
