# 冷启动通道预检 + 带外下发有界重试 + pyghmi 会话泄漏修复（2026-10-19）

## 背景（现场事实）

Job `JOB-20261019T075812-GERRY-PC-001` 终态是 `HOST_UNREACHABLE`、`error_code=TOOL_MISSING`。
逐项复核后**两条都不成立**：

1. **主机从没不可达**：BMC `172.17.232.150` 的 ping / TCP:623 / pyghmi 建链全部正常，
   `powerstate=on`；OS `172.17.234.150` 的 SSH 正常。`HOST_UNREACHABLE` 是
   `REBOOTING` 失败出边的**唯一**终态（表驱动 FSM），而 `TOOL_MISSING` 是
   "被控机没有 ipmitool、KCS 兜底也发不出去"——**重启/冷启动压根没被下发过**（13.5s 内失败收口）。
2. **真实后果**：卡**已刷写但没有激活**，也没做刷后复验。"不可达"这个标签把现场注意力
   引向了错误的机器。

三条独立缺陷叠加导致该假象：

* **D（上游缺陷，本机复现）**：pyghmi `Session.__new__` 以 **str** 键写入全局
  `initting_sessions[(bmc,userid,password,port,kg)]`，而 `_transmit` / `_mark_broken`
  用 **bytes 编码后**的 `self.userid` / `self.password` 删除 —— 键**永远删不掉**。
  同一进程内第二次连**同一台** BMC 会拿到已登出的死会话，`raw_command` 抛
  `TypeError: '<' not supported between instances of 'float' and 'NoneType'`（session.py:814），
  被上层翻译成"对端无回应"。GUI 是长跑进程，第二次 Job 必中。
* **A（缺门禁）**：计划声明 `power_cycle_after_upgrade` 时，**没有任何预检**确认冷启动
  这条刷后唯一的激活动作发得出去。
* **B（无重试）**：带外下发失败**一次**就收口，BMC 偶发慢响应即判死整台机器。
* **E（判据用错通道）**：`transport/liveness.py` 的只读电源态探测走**主控本机 ipmitool**，
  而现场主控是 Windows、没有 ipmitool —— 该判据恒为空。

## 决策（按 A → D → B → E 落地）

* **A**：预检新增 `cold_boot_channel`（硬阻断）。声明冷启动的设备，主控带外读得到
  **或**被控机有 `ipmitool`，否则**刷写前**阻断 `COLD_BOOT_CHANNEL_UNAVAILABLE`。
  只读探活失败且判定"可安全重试"时允许**一次**重试。未声明冷启动的设备不触发。
* **D**：每次建链前调用 `_purge_leaked_pyghmi_session()` 清掉那个删不掉的键 ——
  不在 pyghmi 内部打补丁，也不改 pyghmi 源码。语义是"清掉**已登出**的残留"，不误杀活会话。
* **B**：Core 侧对带外**写**做**有界**重试（`OOB_POWER_CYCLE_ATTEMPTS = 3`）。
  判据是新的 `OobPowerResult.resend_safe`：
  * `True`（**确定未生效**：建链失败 / BMC 明确拒绝 / ipmitool 非 0 退出）→ 可安全重发；
  * `False`（**可能已生效**：命令已上路但回包丢失 / 会话被掉电掐断）→ **绝不重发**
    （那会把一次冷启动做成两次掉电），改为只读 `probe_power_state` 真相确认，
    结论只写进 reason 供现场判断。只读无副作用，故只读探测恒为 `resend_safe=True`。
* **E**：`ipmi_power_status` 改为委托 `core/oob_power.probe_power_state`（pyghmi 优先），
  与写通道共用同一实现；终态文案去掉"重新执行「校验版本」"这类不成立的指引，
  改为"机器没有不可达、固件已写入未激活"的诚实描述。

> 参数命名从 `sent` 改成 `resend_safe`：`sent` 会出现"请求确实发了、但确定没执行"
> 却要判可重发的自相矛盾；`resend_safe` 直接表达唯一要回答的问题——**能不能再发一条**。

## 改动面

| 文件 | 改动 |
| --- | --- |
| `core/oob_power.py` | `resend_safe` 字段与语义；`_purge_leaked_pyghmi_session`；`probe_power_state` + ipmitool 兜底只读；`build_power_status_argv`；写/读返回值补字段 |
| `core/executor/runner.py` | `OOB_POWER_CYCLE_ATTEMPTS`；`_try_oob_power_cycle` 有界重试 + 只读真相确认；`_issue_power_cycle` 在 `resend_safe=False` 时按已下发收口、**不回退 KCS**；终态文案重写 |
| `core/preflight/checks.py` | `PREFLIGHT_ITEMS` 加 `cold_boot_channel`；`_check_cold_boot_channel` 接线 + 实现 |
| `constants.py` | `ErrorCode.COLD_BOOT_CHANNEL_UNAVAILABLE` + `ERROR_CODES` 规格（硬 / Blocked / 刷写前） |
| `core/report/reporter.py` | `_ERROR_CODE_ADVICE` 加新码的处置建议（"刷前已阻断、设备未写入，别直接重刷"） |
| `transport/liveness.py` | 只读电源态改走 `probe_power_state`；模块 docstring 同步 |
| `tests/` | 见下 |
| `固件升级工具方案书.md` | §17.1 加行与说明、§19.2 加码、§14 决策 D3 补 2026-10-19 |

## 测试

* `tests/test_oob_power.py`：建链失败可重发 / 发送后失败不可重发 / ipmitool 非 0 可重发 /
  `probe_power_state` 只读且解析 on·off / 建链前必清理泄漏会话 / **对真 pyghmi 全局表**
  验证那个键确实被清掉 / 只读 ipmitool 兜底 argv。
* `tests/test_power_cycle_execution.py`：可重发时**有界**重试且第 2 次成功即收口 /
  不可重发时**绝不用 KCS 补发**、只做真相确认 / 全失败才回退 KCS / 重试次数恰好为上限。
* `tests/test_cold_boot_channel_gate.py`（新增）：未声明冷启动不触发 / 无执行通道不判定 /
  带外通即放行 / KCS 有 ipmitool 即放行 / 两者皆无则刷前硬阻断 / 只读探活重试一次 /
  新项声明为刷前硬阻断。
* `tests/test_liveness.py`：`ipmi_power_status` 委托 `probe_power_state`；读不到时 None。

## 验证

* `pytest` 全量：**3695 passed**。仅 3 条**既有** GUI 失败（`test_activation_surface` ×2、
  `test_settings_editor` ×1），与本轮无关（改动面不含 `gui/`，且隔离运行同样失败）。
* `ruff check` + `ruff format --check`：本轮改动的 6 个文件全绿。
* 真机只读复核：对 `172.17.232.150` 连续在**同一进程**内 `probe_power_state` 3/3、4/4 成功
  （修复前第 2 次必抛 TypeError）。

## 未做 / 风险（别误读成已覆盖）

1. **没有在真机上下发过一次 power cycle**（那会重启生产主机）：端到端留给维护窗口确认。
2. **pyghmi 上游缺陷仍在**：本轮只在应用侧"清残留"。若将来升级 pyghmi 改了内部结构，
   `test_purge_removes_the_key_pyghmi_fails_to_delete` 会先红。**退休触发条件**：
   上游修好后删掉 `_purge_leaked_pyghmi_session` 及其调用，但保留该测试作金丝雀。
3. **FSM 终态未改**：`REBOOTING` 的失败出边仍只有 `HOST_UNREACHABLE`（表驱动，
   改它牵动全转移扫描与报告分类）。本轮的"诚实"靠**准确的错误码 + 文案**交付，
   新增码只在**刷前**触发。
4. **`TOOL_MISSING` 仍是刷后 KCS 失败码**：那条路径上它本来就准确，且被
   `cli/context.exit_code_for_error` 的人工处置语义钉住，本轮不动。
5. 只读预检对**每台**声明冷启动的设备都要连一次 BMC；慢 BMC（现场见过 30.2s 一次）
   会拉长预检。当前实现只重试一次、不额外加超时。
