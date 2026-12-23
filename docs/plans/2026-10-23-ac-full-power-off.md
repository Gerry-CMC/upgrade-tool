# 生效方式新增「AC 完全掉电」+ 执行期不下发重启、等现场拔电（2026-10-23）

## 背景与用户口径

用户 2026-10-23：

> 生效方式增加：AC完全掉电；逻辑为：更新完等待用户掉电再上电，不下发重启命令
> （具体等待时间和之前重启等待时间保持一致）。

已确认的两个口径（本轮 ask_user_question）：

1. **执行期**：固件声明「AC 完全掉电」、且操作员第 2 步选了「机器是否重启=是」时，
   工具**不下发任何命令**（既不 shutdown -r，也不 chassis power cycle），
   直接进入等待。等待分**两条独立预算**（2026-10-23 二次确认）：
   * ①**等现场拔电**：`timeout.reboot_timeout` —— **默认 900 秒（15 分钟）**，
     且必须先观测到主机**离线**（一直在线 → 如实超时收口）；
   * ②**等回环上电**：一旦观测到离线，回环预算**重新起算满额** `timeout.reboot_timeout`
     （默认 900 秒）—— 现场走过去拔电的时间不该吃掉等开机的时间；最坏总时长约 30 分钟。
   自动重启 / 冷启动仍是"下行门 + 上行"**共用**一条总预算，不受此改动影响。
2. **触发口径**：沿用 `power_cycle_required` —— 只有选「重启」才触发这次等待；
   同机只要有一张卡声明 AC 完全掉电，整机按最强处理。

## 现有权威（baseline）

| 事实 | 权威处 |
| --- | --- |
| 重启等待预算 900s | `constants.DEFAULT_REBOOT_TIMEOUT_SECONDS = 900`；`settings.yaml timeout.reboot_timeout`；`runner._wait_until_reachable` 的 `timeout` |
| 「生效方式」声明与展示 | `constants.Activation` + `core/activation.py`（单一展示来源） |
| 是否重启只由操作员选 | `UpgradePlanEntry.reboot_after_upgrade`（`reboot_policy` 机器级裁决） |
| 冷启动由平台下发 | `UpgradePlanEntry.power_cycle_after_upgrade` → `runner._issue_power_cycle` / `core/oob_power.py` |
| 冷启动通道预检 | `preflight._check_cold_boot_channel` |

## 设计决定

* **新枚举值**：`Activation.AC_POWER_CYCLE_REQUIRED = "ac_power_cycle_required"`，
  与 `POWER_CYCLE_REQUIRED` **并列而不合并** —— 后者的执行语义是"平台自动下发
  chassis power cycle"，本方式相反（连这条命令都不发）。合并会让"到底要不要发命令"
  变成第二个来源。
* **新计划字段**：`UpgradePlanEntry.ac_power_cycle_after_upgrade: bool = False`，
  与 `power_cycle_after_upgrade` 同层（计划期盖章、执行期只读计划）。
  AC 主机上把 `power_cycle_after_upgrade` 清成 False：AC 更强，且**不需要任何通道** ——
  不清会让 `_check_cold_boot_channel` 凭空硬阻断一台根本不需要通道的机器。
* **执行期**：`_issue_reboot` 在 AC 时直接返回 True（不碰 executor），
  `_enter_host_reboot` 用 AC 专属文案；`_wait_until_reachable(require_down=True)`
  要求**先观测到离线**（人工拔电没有确定时刻，不能把"一直在线"当回环成功）。
* **不新增预检门禁**：AC 不需要任何通道，故不新增硬阻断；仅更新文案。

## 改动面

| 文件 | 改动 |
| --- | --- |
| `constants.py` | `Activation.AC_POWER_CYCLE_REQUIRED` + 文档 |
| `core/activation.py` | 标签 / 短标签 / 入库选项 / 映射 / `needs_ac_power_cycle` / `needs_cold_boot` / `ac_power_off_notice` |
| `core/models/manifest.py` | `activation` 字段说明补第 4 个取值 |
| `core/models/plan.py` | `ac_power_cycle_after_upgrade` 字段 |
| `core/planner/planner.py` | 计划期盖章 |
| `core/planner/reboot_policy.py` | 主机取最强：AC 盖整机并清 power_cycle |
| `core/preflight/checks.py` | `_check_cold_boot_channel` 对 AC 条目直接跳过 |
| `core/executor/runner.py` | `_ac_power_cycle_required`；`_issue_reboot` AC 分支；`_enter_host_reboot` 文案；`_wait_until_reachable(require_down=)` |
| `core/verify/verifier.py` | AC 的待激活归因提示 |
| `core/report/reporter.py` | `VERIFY_VERSION_MISMATCH` 建议补 AC |
| `cli/plan.py` | 计划摘要点名 AC |
| `gui/refresh.py` / `gui/main.py` | 第 2 步标红与 tooltip、入库表单说明 |
| `firmware/README.md` / `docs/用户手册*.md` / 上级 PRD | 文档同步 |
| `tests/` | `test_activation_surface.py` 改 4 选项；新增 `test_ac_power_off_execution.py` |

## TDD Route

mode=off → decision=**light**（authority：Aegis 默认 off；本项目以聚焦回归为主）。
测试姿态：先补/改用例，再实现；验证 = 聚焦用例 + 全量 `pytest -q` + `ruff check`。

## 任务

1. 枚举与展示口径（constants / activation）。
2. 计划链路（manifest / plan / planner / reboot_policy / preflight）。
3. 执行链路（runner：不下发 + 要求观测到离线）。
4. 归因与报告（verifier / reporter / cli plan）。
5. 界面（refresh / main）。
6. 文档 + 测试。

## 验证

* `pytest tests/test_activation_surface.py tests/test_power_cycle_execution.py tests/test_cold_boot_channel_gate.py tests/test_pending_activation_hint.py -q`
* 新增 `tests/test_ac_power_off_execution.py` 全绿。
* 全量 `pytest -q` 与基线对比，不新增失败。

## 退休 / 保留

* 保留 `power_cycle_required` 全部既有行为（通道预检、带外重试、KCS 兜底）逐字不变 ——
  AC 是**新增**方式，不替换它。
* 若将来现场确认"AC 完全掉电"其实也能由带外 PDU 自动完成，则应把它并回
  `power_cycle_required` 的**通道实现**，而不是保留两个生效方式。
