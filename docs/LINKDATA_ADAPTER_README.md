# Linkdata RAID 卡适配器使用说明

## 概述

`LinkdataRAIDAdapter` 是 FirmwareManager 为 Linkdata（联道科技）RAID 控制器提供的适配器实现，支持使用 `ps3cli` 工具进行管理操作。

## 支持的硬件

- **Linkdata 3260-10i** RAID 控制器

## 前置要求

### 1. 目标机环境

在目标服务器上安装 `ps3cli` 工具：

```bash
# 确保 ps3cli 在 PATH 中可用
which ps3cli

# 测试版本信息
ps3cli -v
```

### 2. 权限配置

- 使用 root 账号或具有 sudo 权限的账号
- 确保能够执行 RAID 管理命令

## 使用方法

### 1. 配置主机清单

在 `inventory/hosts.yaml` 中添加 Linkdata 主机：

```yaml
hosts:
  - id: srv-linkdata-001
    hostname: linkdata-server-01
    address: 172.17.236.110
    port: 22
    username: root
    enabled: true
    password: "YourPasswordHere"
```

### 2. 扫描设备

```bash
fwmanager scan -i inventory/hosts.yaml
```

输出示例：
```
HOST              DEVICE_ID                PCI(BDF)         c#    TYPE  ADAPTER            FW           HEALTH
------------------------------------------------------------------------------------------------------------------------------------
srv-linkdata-001  d-0000_3b_00_0         0000:3b:00.0     c0    RAID  LinkdataRAIDAdapter 2.10.0.6   OPTIMAL
```

### 3. 生成升级计划

```bash
fwmanager plan -i inventory/hosts.yaml --firmware firmware -o plan.yaml
```

### 4. 执行升级

```bash
fwmanager upgrade -i inventory/hosts.yaml --plan plan.yaml
```

## 功能特性

### 已实现的功能

✓ **设备发现** - 通过 `ps3cli /c{index} show all` 采集设备信息  
✓ **健康检查** - 检测阵列状态（Optimal/Degraded/Rebuilding）  
✓ **配置备份** - 现场快照写入 `backup/…/config.txt` / `controller.txt` / `firmware.info`
（取自 `show all` + `termlog type=config`）  
✓ **固件转储** - `dump_firmware` 用 `ps3cli /cx upload fw file=<path>` 导出运行固件并回收主控  
✓ **升级验证** - 版本 + 健康状态 + 配置拓扑三重验证  

### 命令模板

> ⚠️ 下表已按**真机实测**（ps3cli 2.10.0.6，2026-09-24）与 **2.10.0.7 帮助页**（2026-09-29）改正。
> 本版 ps3cli **不存在**的命令：`show config` / `show dualimage` / `download … activate` /
> `download … nodelay` / `save <path>` / `download activatebackupimage` ——
> 打一条会返回退出码 1 + 整页帮助。
>
> ⚠️ **方向别搞反**：`download` = 主机 → 卡（刷固件）；`upload` = 卡 → 主机（导出镜像）。
> 转储发生在**备份态**，只能下发读命令。曾经写成 `download file=… nodelay`，
> 现场表现就是"备份阶段打出一页帮助、退出码 1"（2026-09-29 日志），
> 而且那条命令本身是**写**命令 —— 状态与命令不匹配。护栏：
> `tests/test_vendor_cli_command_authority.py`。

| 命令 | 说明 |
|------|------|
| `ps3cli -v` | 获取工具版本 |
| `ps3cli /cx show all` | 全量设备信息（**发现与备份都用它**） |
| `ps3cli /cx show` | 控制器状态（预检的健康判据） |
| `ps3cli /cx show termlog type=config` | 配置变更日志（备份佐证，拿不到不挡刷写） |
| `ps3cli /cx upload fw file={path}` | **转储运行固件**（卡 → 主机；产物回收主控） |
| `ps3cli /cx download file={path} [fwtype=<val>] [ResetNow]` | 固件刷写（由 products.yaml 的 `upgrade_command` 给出；合法开关只有 `fwtype` / `nosigchk` / `force` / `ResetNow` / `noverchk`） |
| `ps3cli /pswx upload fw file={path}` | PCIe Switch 转储（`/pswx` 编址） |
| `ps3cli /pswx download file={path} fwtype=4` | PCIe Switch 刷写 |
| `ps3cli /cx show activefw` / `ps3cli /cx set activefw=<fw0\|fw1>` | 本版真正的双镜像入口（**当前未启用**：测不到 backup bank 版本，需现场实测后再说） |

另：`/call show all` 不在帮助页的编址族列表里（`/cx` `/ex` `/sx` … `/pswx`），但现场能正常返回
多控制器明细，故保留；万一哪天它开始返回帮助页，退路是 `_controller_detail_text()` 里的
逐台 `/cN show all`。

设备型号/类型不靠 `Operation Mode` 判定：实测 **HBA(2230-18i) 也报 `Operation Mode = RAID`**，
类型一律以 `config/products.yaml` 的 `pci_ids` 映射为准。

## 健康状态映射

| 输出文本 | 映射状态 |
|----------|----------|
| `Optimal`, `state = yes`, `Normal` | `OPTIMAL` |
| `Degraded` | `DEGRADED` |
| `Failed` | `FAILED` |
| `Rebuild` | `REBUILDING` |
| 其他 | `UNKNOWN` |

## 故障排查

### 问题 1: `TOOL_MISSING` - 工具不可用

**症状**:
```
LinkdataRAIDAdapter: TOOL_MISSING - 厂商工具 ps3cli 不可用
```

**解决方案**:
1. 确认目标机上已安装 `ps3cli`
2. 检查 `ps3cli` 是否在 PATH 中：`which ps3cli`
3. 尝试手动执行：`ps3cli -v`

### 问题 2: `DEVICE_NOT_FOUND` - 未找到设备

**症状**:
```
ps3cli 未发现任何控制器
```

**解决方案**:
1. 确认 RAID 卡驱动已加载：`lspci | grep -i raid`
2. 检查是否有足够的权限执行 `ps3cli`
3. 查看 `ps3cli` 完整输出诊断

### 问题 3: `ARRAY_DEGRADED` - 阵列降级

**症状**:
```
控制器 c0 状态 Degraded：默认阻断，需 --force --reason 显式覆盖
```

**解决方案**:
1. 优先修复阵列问题（更换故障盘、等待重建完成）
2. 如确需强制升级：`fwmanager upgrade --force --reason " Planned maintenance"`

## 与 Broadcom Adapter 的区别

| 特性 | BroadcomRAIDAdapter | LinkdataRAIDAdapter |
|------|---------------------|---------------------|
| 工具名称 | `storcli64` | `ps3cli` |
| 命令语法 | 基本一致 | 基本一致 |
| 健康状态 | Optimal/Degraded/Rebuild | Optimal/Degraded/Rebuild/Normal |
| 双镜像支持 | ✓ | ✓ |
| 固件转储 | ✓ | ✓ |

## 开发说明

### 添加新厂商的步骤

**先分清两种"新增"**：

**A. 往已有工具家族加型号** —— 只改 `config/products.yaml` 一行，**不碰任何代码**：

```yaml
- model: 3999-99i
  vendor: Linkdata
  device_type: raid
  firmware_dir: raid/Linkdata/3999-99i
  tool: ps3cli                       # 已实现过的工具
  upgrade_command: ps3cli /c{c_index} download file={remote_fw} ResetNow
  pci_ids:
  - 1ff2:30a2
```

**B. 接入一个全新工具（新 CLI）** —— 必须新增解析器，任何 YAML 都表达不了
"怎么解析一个新 CLI 的输出"。用脚手架生成骨架，再按真机输出改：

```bash
python tools/new_vendor.py new-vendor --vendor Acme --product X100 --tool acmecli --type nic
```

它会自动完成四件事（**不需要手工编辑清单**）：
1. 生成 `<adapters>/<vendor>/<型号>.py`（RAID/HBA 走完整模板；nic/switch/ib 走
   `CommandDrivenAdapter` 小骨架）
2. 生成该厂商包的 `__init__.py`
3. 把厂商模块加进 `registry.py` 的 `ensure_adapters_loaded()` 导入
4. 把 `(tool, device_type) → 类名` 登记进 `adapters/families.py` 的 `FAMILIES`

⚠️ **第 4 步之后必须人工核对**：命令语法、`version_regex` 与设备行正则。
体检的"已实测 / 未验证"不再靠类上手工标记，而是**从执行历史按具体型号自动派生**：该型号只要
有一条真实执行（`dry_run=0`）且 SUCCESS 的记录即自动算已实测（见 `Repository.verified_models`）。

### 关键设计原则

- **命令模板私有化**：命令字符串定义在 Adapter 类内部，不在 Manifest 中声明
- **幂等性**：所有方法可安全重复调用
- **Fail-closed**：版本解析失败不猜测，直接报错
- **配置拓扑校验**：升级前后比对 VD/PD 配置，防止漂移

## 参考资料

- [PRD §9 - 适配器架构](../docs/用户手册.md)
- [PRD §10 - 固件管理](../docs/用户手册.md)
- [PRD §17 - 错误处理](../docs/用户手册.md)
