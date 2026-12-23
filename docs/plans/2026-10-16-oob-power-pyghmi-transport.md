# 带外断电冷启动：主控侧默认传输改为 pyghmi（2026-10-16）

## 背景（现场事实）

2026-10-16 的两次 Job 都卡在同一个位置：固件已经刷进去（CPLD，`ps3cli /c6 download cpld` 返回 0），
但**断电冷启动没下发出去**，终态 `TOOL_MISSING`：

1. **清单里 `bmc_address` 写错了一个网段**（`172.17.233.150`，实际是 `172.17.232.150`）——
   已由现场改正。改之前主控侧的表现是 `ping` 不通、`UDP:623` 静默超时、pyghmi 建链
   `IpmiException(None)`（4.97s）。
2. **主控机是 Windows，没有 ipmitool**（也不该有：ipmitool 没有官方 Windows 构建）。
   既有实现 `core/oob_power.py` 只会拼 `ipmitool -I lanplus …` 并 `run_local`，
   于是这条带外通道在主控侧**永远起不来** —— 与被控机有没有装工具无关。

## 决策

1. 主控侧默认传输改为 **pyghmi**（纯 Python，`pip` 装得到，Windows 上直接可用）；
   `ipmitool -I lanplus` 保留为**兜底**（老部署 / pyghmi 装坏时的降级路）。
2. 两条传输发的是**同一条** IPMI 命令：Chassis Control `netfn 0x00 / cmd 0x02 / data 0x02`
   （Power Cycle，IPMI v2.0 §28.3），与 `ipmitool chassis power cycle` 逐字节一致。
   **D3 的边界没有放宽**：带外写仍然只此一条，只读仍然只有 `chassis power status`。
3. 凭据姿态更好：pyghmi 的口令是进程内参数，**连临时文件都不落**（§19.1）。

## 改动面

| 文件 | 改动 |
| --- | --- |
| `firmware_manager/core/oob_power.py` | 新增 pyghmi 传输（`raw_command` 那一个写请求）+ 惰性导入 + 异常翻译 + 口令擦除；ipmitool 路原样保留为兜底 |
| `tests/test_oob_power.py` | 新增 6 条 pyghmi 用例（只发一个写请求 / 失败不换传输重发 / 口令擦除 / 空消息 / 兜底 argv / 依赖可导入） |
| `tests/test_power_cycle_execution.py` | autouse 夹具把默认传输按掉 —— 这个文件测的是 ipmitool 兜底 |
| `pyproject.toml` + `requirements.txt` | 新增运行时依赖 `pyghmi>=1.6.19`（自带 `python-dateutil`） |
| `packaging/FirmwareManager.spec` | hiddenimports 补 `pyghmi` / `pyghmi.ipmi.command`（延迟导入，静态分析看不到） |
| `core/activation.py`、`core/executor/runner.py`、`core/verify/verifier.py`、`core/models/{host,plan}.py` | 用户可见文案与注释同步（不再说"主控没装 ipmitool"是唯一原因） |
| `固件升级工具方案书.md` | §14 带外写边界、§19.1 凭据、决策表 D3 各加一条 2026-10-16 补充 |

## 验证

* **只读真机验证（不下发任何写命令）**：主控 → `172.17.232.150`，`ping` TTL=60 / 28ms；
  `UDP:623` 0.03s 收到 RMCP 响应；`pyghmi` 建链 0.17s，`get_power() -> {'powerstate': 'on'}`。
* 单元测试：pyghmi 那一路用假 `Command`（不需要真 BMC），断言**只有** `raw_command(0x00,0x02,[0x02])`
  这一个写请求、失败不换传输重发、口令不进 reason、会话必须登出。
* `pytest` 全量 + `ruff check` / `ruff format --check`（见提交时的结果）。

## 未做 / 风险（别误读成已覆盖）

1. **没有真机下发过一次 power cycle**（那会重启生产主机）：真机端到端留给现场按维护窗口确认。
   等价性依据是 IPMI 规范里 0x02 这个字节，不是现场实测。
2. `transport/liveness.py` 的**只读** `chassis power status` 仍然走 ipmitool —— 主控没有 ipmitool 时
   它静默返回 `None`（退化但不报错）。同一类洞，本轮未动。
3. `REQUIRED_DEPENDENCIES`（deps.py 的启动自检）已登记 pyghmi：缺了它，带外会退回 ipmitool，
   而现场主控根本没有 ipmitool —— 那正是这次事故的成因。宁可启动时说清楚，不要等到刷完固件才报。
4. **退休触发条件**：等 pyghmi 通道在现场稳定跑过若干次断电冷启动，删掉 `oob_power.py` 里的
   ipmitool 兜底路与 `build_power_cycle_argv`，并同步删掉 `tests/test_oob_power.py` 里
   "强制 ipmitool" 的夹具与 `tests/test_power_cycle_execution.py` 的 autouse 夹具。