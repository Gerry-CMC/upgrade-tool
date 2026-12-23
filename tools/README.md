# FirmwareManager 厂商/固件自动配置工具

一键完成新厂商 Adapter 和新固件 Manifest 的创建！

## 快速开始

### 1. 添加新厂商的 Adapter

```bash
cd FirmwareManager

# RAID 卡（以 Linkdata 3260-10i 为例）
python tools/new_vendor.py new-vendor \
  --vendor Linkdata \
  --product 3260-10i \
  --tool ps3cli \
  --type raid

# HBA 卡
python tools/new_vendor.py new-vendor \
  --vendor Intel \
  --product E810 \
  --tool ethtool \
  --type hba
```

**自动生成：**
- ✅ `firmware_manager/adapters/{vendor}/` 目录结构
- ✅ `{vendor}RAIDAdapter` 或 `{vendor}HBAAdapter` 类代码
- ✅ `__init__.py` 包初始化文件
- ✅ 自动注册到 `adapters/registry.py`

### 2. 添加新固件版本

```bash
# 添加 Linkdata 3260-10i v2.10.0.6 固件
python tools/new_vendor.py new-firmware \
  --vendor Linkdata \
  --product 3260-10i \
  --version 2.10.0.6 \
  --firmware /path/to/3260-10i-2.10.0.6.bin
```

**自动生成：**
- ✅ `firmware/raid/linkdata/3260-10i/2.10.0.6/manifest.yaml`
- ✅ 自动计算 SHA256
- ✅ 填充基础配置模板

### 3. 后续手动配置

生成的文件包含占位符，需要手动补充：

#### Adapter 需要补充：
```python
# firmware_manager/adapters/linkdata/raid.py

# 1. 确认命令语法与目标机实际输出匹配
_CMD_SHOW_ALL = "ps3cli /c{c_index} show all"

# 2. 调整健康状态映射逻辑（根据实际输出文本）
_HEALTHY = frozenset({"Optimal", "Yes", "Normal"})

# 3. 测试并调试解析正则表达式
```

#### Manifest 需要补充：
```yaml
# firmware/raid/linkdata/3260-10i/2.10.0.6/manifest.yaml

identity:
  pci:
    - vendor: "1ff2"       # 填写 PCI Vendor ID
      device: "30a2"       # 填写 PCI Device ID
  models: ["3260-10i"]

upgrade:
  min_tool_version: "2.0.0"  # 最低工具版本要求
```

## 完整示例

### 场景：添加 Linkdata 3260-10i RAID 卡支持

```bash
# Step 1: 创建 Adapter
python tools/new_vendor.py new-vendor \
  --vendor Linkdata \
  --product 3260-10i \
  --tool ps3cli \
  --type raid

# Output:
# ✅ Linkdata 3260-10i Adapter 创建完成！
#    文件：firmware_manager/adapters/linkdata/3260_10i.py
#    已注册到：firmware_manager/adapters/registry.py

# Step 2: 添加固件版本
python tools/new_vendor.py new-firmware \
  --vendor Linkdata \
  --product 3260-10i \
  --version 2.10.0.6 \
  --firmware ./firmware/raid/Linkdata/3260-10i/2.10.0.6/3260-10i-2.10.0.6.bin

# Output:
# ✅ Manifest 创建完成：firmware/raid/linkdata/3260-10i/2.10.0.6/manifest.yaml

# Step 3: 手动完善 Adapter 和 Manifest（见上方说明）

# Step 4: 测试
fwmanager scan -i inventory/hosts.yaml
```

## 高级用法

### 自定义 Adapter 类名

```bash
python tools/new_vendor.py new-vendor \
  --vendor MyVendor \
  --product X100 \
  --tool mytool \
  --type raid \
  --adapter-name MyVendorCustomAdapter
```

### 查看帮助

```bash
python tools/new_vendor.py --help
python tools/new_vendor.py new-vendor --help
python tools/new_vendor.py new-firmware --help
```

## 工作原理

### new-vendor 做了什么？

1. **创建目录结构**
   ```
   firmware_manager/adapters/{vendor_lower}/
   ├── __init__.py
   └── {product_slug}.py  ← 包含 Adapter 类
   ```

2. **生成 Adapter 代码**
   - 基于 BroadcomRAIDAdapter 模板
   - 替换工具名称、命令模板
   - 设置正确的 vendor 字段

3. **自动注册**
   - 在 `ensure_adapters_loaded()` 中添加厂商包导入（`@register_adapter` 才会执行）
   - 在 `adapters/families.py` 的 `FAMILIES` 中登记 `(tool, device_type) → 类名`

### new-firmware 做了什么？

1. **创建固件目录**
   ```
   firmware/{device_type}/{vendor_lower}/{product}/{version}/
   └── manifest.yaml
   ```

2. **生成 Manifest**
   - 自动计算 SHA256
   - 填充基础配置
   - 保留占位符供手动补充

## 常见问题

### Q: 生成的代码不能编译怎么办？

A: 检查以下几点：
1. 确保 Python 版本兼容（≥3.10）
2. 运行 `python -m pytest tests/` 验证
3. 检查命令语法是否与目标机匹配

### Q: 如何知道 PCI Vendor/Device ID？

A: 在目标机上执行：
```bash
lspci -nn | grep -i raid
# 输出示例：
# 03:00.0 RAID bus controller [0104]: Linkdata Technology Corp Device [1ff2:30a2]
# ↑                                         ↑        ↑
#                                    Vendor ID  Device ID
```

### Q: 可以批量添加多个固件版本吗？

A: 可以，多次调用 `new-firmware` 即可：
```bash
python tools/new_vendor.py new-firmware --vendor Linkdata --product 3260-10i --version 2.10.0.5 --firmware ./fw/2.10.0.5.bin
python tools/new_vendor.py new-firmware --vendor Linkdata --product 3260-10i --version 2.10.0.6 --firmware ./fw/2.10.0.6.bin
```

## 扩展建议

如果你经常使用此工具，可以考虑：

1. **集成到 CI/CD**
   - 在提交固件时自动触发
   - 生成 PR 并等待人工审核

2. **增强模板**
   - 添加更多设备类型支持（NIC, IB）
   - 支持从 JSON/YAML 配置文件读取参数

3. **添加验证步骤**
   - 验证 Manifest 语法
   - 检查必填字段是否缺失

## 贡献

欢迎提交新的模板和功能！

---

**提示**: 本工具基于 FirmwareManager 的最佳实践设计，遵循 PRD §9 适配器架构规范。
