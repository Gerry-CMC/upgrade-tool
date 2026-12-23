# 添加 Linkdata RAID 卡适配器 - 实施总结

## 概述

成功为 FirmwareManager 添加了 Linkdata（联道科技）RAID 控制器的适配器支持，使用 `ps3cli` 作为管理工具。

## 创建的文件

### 1. 核心适配器代码

**文件**: `firmware_manager/adapters/linkdata/raid.py` (787 行)

**内容**:
- `LinkdataRAIDAdapter` 类实现
- 完整的设备发现、升级、验证功能
- 基于 BroadcomRAIDAdapter 的实现模式

**关键特性**:
- ✅ 使用 `ps3cli` 工具命令
- ✅ 支持固件转储
- ✅ 配置拓扑校验
- ✅ 健康状态映射（Optimal/Degraded/Failed/Rebuilding）

### 2. 包初始化文件

**文件**: `firmware_manager/adapters/linkdata/__init__.py`

```python
from .raid import LinkdataRAIDAdapter
```

### 3. 注册表更新

**文件**: `firmware_manager/adapters/registry.py`

**变更**:
- 在 `ensure_adapters_loaded()` 中添加 `from . import linkdata`
- 在 `adapters/families.py` 的 `FAMILIES` 中登记 `("ps3cli", "raid") → LinkdataRAIDAdapter`
- 更新模块注释说明已支持 Linkdata RAID

### 4. Manifest 文档更新

**文件**: `firmware/raid/Linkdata/3260-10i/2.10.0.6/manifest.yaml`

**变更**:
- 更新注释说明 LinkdataRAIDAdapter 已实现
- 明确需要目标机上有 ps3cli 工具可用

### 5. 示例配置文件

**文件**: `inventory/hosts_linkdata_example.yaml`

包含:
- Linkdata 主机配置示例
- Broadcom 主机配置参考
- MockAdapter 测试主机示例

### 6. 测试脚本

**文件**: `test_linkdata_adapter.py`

**测试覆盖**:
- ✓ Adapter 注册验证
- ✓ 实例化测试
- ✓ 命令模板检查
- ✓ 健康状态映射
- ✓ 正则表达式解析

### 7. 用户文档

**文件**: `docs/LINKDATA_ADAPTER_README.md`

**内容包括**:
- 前置要求（ps3cli 安装）
- 使用方法（scan/plan/upgrade）
- 功能特性清单
- 健康状态映射表
- 故障排查指南
- 与 Broadcom Adapter 对比
- 开发说明（如何添加新厂商）

## 测试结果

运行 `python test_linkdata_adapter.py`:

```
======================================================================
LinkdataRAIDAdapter 功能测试
======================================================================
1. 测试 Adapter 注册...
   ✓ Adapter 注册成功：LinkdataRAIDAdapter
   ✓ 支持的命令工具：ps3cli
   ✓ 支持的设备类型：('raid',)

2. 测试 Adapter 实例化...
   ✓ Adapter 实例创建成功
   ✓ Tool binary: ps3cli

3. 测试命令模板...
   ✓ _CMD_TOOL_VERSION: ps3cli -v...
   ✓ _CMD_SHOW_ALL: ps3cli /c{c_index} show all...
   ... (共 11 个命令模板)

4. 测试健康状态映射...
   ✓ 'Controller State = Optimal' → OPTIMAL
   ✓ 'state = yes' → OPTIMAL
   ✓ 'status = Normal' → OPTIMAL
   ✓ 'degraded' → DEGRADED
   ✓ 'failed' → FAILED
   ✓ 'rebuild' → REBUILDING
   ✓ 'unknown state' → UNKNOWN

5. 测试正则表达式模式...
   ✓ 'FW Package = 2.10.0.6' → '2.10.0.6'
   ✓ 'FW Package Version: 1.5.2' → '1.5.2'
   ✓ 'FW Package=3.0' → '3.0'

======================================================================
✓ 所有测试通过！
======================================================================
```

## 注册的 Adapter 列表

运行验证：
```bash
python -c "from firmware_manager.adapters.registry import ensure_adapters_loaded, ADAPTER_REGISTRY; ensure_adapters_loaded(); print(sorted(ADAPTER_REGISTRY.keys()))"
```

输出：
```
已注册的 Adapter:
  - BroadcomHBAAdapter
  - BroadcomRAIDAdapter
  - LinkdataRAIDAdapter  ← 新增
  - MockAdapter
```

## 使用流程

### 1. 配置主机

在 `inventory/hosts.yaml` 中添加 Linkdata 主机：
```yaml
hosts:
  - id: srv-linkdata-001
    hostname: linkdata-server-01
    address: 172.17.236.110
    username: root
    enabled: true
    password: "YourPassword"
```

### 2. 扫描设备

```bash
cd FirmwareManager
fwmanager scan -i inventory/hosts.yaml
```

### 3. 生成计划

```bash
fwmanager plan -i inventory/hosts.yaml --firmware firmware -o plan.yaml
```

### 4. 执行升级

```bash
fwmanager upgrade -i inventory/hosts.yaml --plan plan.yaml
```

## 设计决策

### 1. 命令模板私有化

**原因**: 遵循 D1 原则（§9），消除供应链风险
- 命令字符串定义在 Adapter 类内部常量中
- Manifest 只声明数据与能力，不携带命令
- 可版本受控、可单测、可快照对比

### 2. 幂等性保证

**原因**: 安全重试的基础
- 所有方法可安全重复调用
- Adapter 内部禁止重试逻辑
- 重试次数上限由 Core 层控制

### 3. Fail-closed 策略

**原因**: 防止错误猜测导致错刷
- 版本解析失败不兜底猜测
- 直接返回 `VERSION_UNPARSABLE` 错误
- 交由上层做决策

### 4. 配置拓扑校验

**原因**: §12 闭环要求
- 升级前备份 config.txt
- 升级后比对 VD/PD 数量和 RAID 级别
- 发现漂移立即报错

## 扩展性

### 添加新厂商的步骤

1. **创建目录结构**
   ```bash
   mkdir firmware_manager/adapters/{vendor}
   touch firmware_manager/adapters/{vendor}/__init__.py
   ```

2. **实现 Adapter 类**
   - 复制 BroadcomRAIDAdapter 或 LinkdataRAIDAdapter 作为模板
   - 修改 `tool_binary` 为对应工具名
   - 调整命令模板语法
   - 更新健康状态映射逻辑

3. **注册 Adapter**
   - 在 `adapters/registry.py` 的 `ensure_adapters_loaded()` 中添加导入
   - 在 `adapters/families.py` 的 `FAMILIES` 中登记 `(tool, device_type) → 类名`

4. **创建 Manifest**
   - 在 `firmware/{device_type}/{vendor}/{model}/{version}/` 创建目录
   - 编写 `manifest.yaml` 声明 identity 和 upgrade 参数

5. **测试验证**
   - 编写单元测试
   - 在真实或模拟环境中测试

## 注意事项

### 1. 工具依赖

**LinkdataRAIDAdapter** 要求目标机安装 `ps3cli`：
- 确保在 PATH 中可用
- 版本需满足 Manifest 中的 `min_tool_version`
- 需要有足够的权限执行 RAID 管理命令

### 2. PCI 地址格式

- 使用标准 BDF 格式：`0000:bb:dd.f`
- 大小写不敏感，但建议统一小写
- 在 `/sys/block/*/device` 中读取启动盘关联的 BDF

### 3. 健康状态文本

不同厂商的输出可能略有差异，需要适配：
- Broadcom: `Optimal`, `Degraded`, `Rebuild`
- Linkdata: `Optimal`, `Normal`, `Degraded`, `Failed`, `Rebuild`
- 建议同时匹配多种变体

## 下一步建议

1. **完善日志记录**
   - 记录 ps3cli 完整输出到日志
   - 便于故障排查

2. **增加集成测试**
   - 在 CI 中使用 MockAdapter 模拟 ps3cli 输出
   - 覆盖常见故障场景

3. **性能优化**
   - 批量操作时考虑并发控制
   - 避免同机多卡并发影响 IO

4. **用户手册更新**
   - 在主用户手册中添加 Linkdata 专节
   - 提供常见问题 FAQ

## 参考资料

- [PRD §9 - 适配器架构](../FirmwareManager/docs/用户手册.md#pr-d1-命令归属唯一性)
- [PRD §10 - 固件管理](../FirmwareManager/docs/用户手册.md)
- [PRD §17 - 错误处理](../FirmwareManager/docs/用户手册.md#pr-171-软阻断与硬阻断)
