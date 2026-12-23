# FirmwareManager 一键配置速查表

## 🚀 快速命令

### 添加新厂商 Adapter

```bash
python tools/new_vendor.py new-vendor \
  --vendor <厂商名> \
  --product <产品型号> \
  --tool <管理工具名> \
  --type <raid|hba|nic|ib>
```

**示例：**
```bash
python tools/new_vendor.py new-vendor \
  --vendor Linkdata \
  --product 3260-10i \
  --tool ps3cli \
  --type raid
```

### 添加新固件版本

```bash
python tools/new_vendor.py new-firmware \
  --vendor <厂商名> \
  --product <产品型号> \
  --version <版本号> \
  --firmware <固件文件路径>
```

**示例：**
```bash
python tools/new_vendor.py new-firmware \
  --vendor Linkdata \
  --product 3260-10i \
  --version 2.10.0.6 \
  --firmware ./firmware/raid/linkdata/3260-10i/2.10.0.6/3260-10i-2.10.0.6.bin
```

---

## 📋 后续手动配置清单

### ✅ Adapter 需要补充

**文件**: `firmware_manager/adapters/{vendor}/{product}.py`

1. **确认命令语法**
   ```python
   _CMD_SHOW_ALL = "{tool} /c{c_index} show all"
   # 根据目标机实际输出调整
   ```

2. **健康状态映射**
   ```python
   _HEALTHY = frozenset({"Optimal", "Yes", "Normal"})
   # 根据实际输出文本调整
   ```

3. **测试验证**
   ```bash
   python -m pytest tests/ -v
   ```

### ✅ Manifest 需要补充

**文件**: `firmware/{type}/{vendor}/{product}/{version}/manifest.yaml`

```yaml
identity:
  pci:
    - vendor: "xxxx"       # ← 必填：PCI Vendor ID（4 位十六进制）
      device: "xxxx"       # ← 必填：PCI Device ID（4 位十六进制）
  models: ["{product}"]

upgrade:
  min_tool_version: "x.x.x"  # ← 必填：最低工具版本
```

---

## 🔍 查找 PCI Vendor/Device ID

在目标机上执行：

```bash
lspci -nn | grep -iE 'raid|hba|nic'
```

**输出示例：**
```
03:00.0 RAID bus controller [0104]: Linkdata Technology Corp Device [1ff2:30a2]
                                      ↑                    ↑        ↑
                               设备类型               Vendor ID  Device ID
```

填入 Manifest 的 `identity.pci` 部分。

---

## 🧪 测试流程

```bash
# 1. 扫描设备
fwmanager scan -i inventory/hosts.yaml

# 2. 生成计划
fwmanager plan -i inventory/hosts.yaml --firmware firmware -o plan.yaml

# 3. 预览计划
cat plan.yaml

# 4. 执行升级（谨慎！）
fwmanager upgrade -i inventory/hosts.yaml --plan plan.yaml
```

---

## 📝 常见场景

### 场景 1: 添加第一个 Linkdata 固件

```bash
# Step 1: 创建 Adapter
python tools/new_vendor.py new-vendor \
  --vendor Linkdata \
  --product 3260-10i \
  --tool ps3cli \
  --type raid

# Step 2: 添加固件 v2.10.0.6
python tools/new_vendor.py new-firmware \
  --vendor Linkdata \
  --product 3260-10i \
  --version 2.10.0.6 \
  --firmware ./firmware/raid/linkdata/3260-10i/2.10.0.6/3260-10i-2.10.0.6.bin

# Step 3: 手动完善 Adapter 和 Manifest（见上方清单）

# Step 4: 测试
fwmanager scan -i inventory/hosts.yaml
```

### 场景 2: 为同一产品添加多个版本

```bash
# 已有 2.10.0.6，再添加 2.10.0.7
python tools/new_vendor.py new-firmware \
  --vendor Linkdata \
  --product 3260-10i \
  --version 2.10.0.7 \
  --firmware ./firmware/raid/linkdata/3260-10i/2.10.0.7/3260-10i-2.10.0.7.bin

# 再添加一个历史版本
python tools/new_vendor.py new-firmware \
  --vendor Linkdata \
  --product 3260-10i \
  --version 6.14 \
  --firmware ./firmware/raid/linkdata/3260-10i/6.14/3260-10i-6.14.bin
```

### 场景 3: 添加 Broadcom 新固件（已有 Adapter）

```bash
# 只需添加固件，无需创建 Adapter
python tools/new_vendor.py new-firmware \
  --vendor Broadcom \
  --product 9440-8i \
  --version 7.20 \
  --firmware ./firmware/raid/broadcom/9440-8i/7.20/9440-8i-7.20.bin
```

---

## ⚠️ 注意事项

1. **工具依赖**
   - 确保目标机已安装对应的 CLI 工具
   - 工具必须在 PATH 中可用

2. **权限要求**
   - 使用 root 或具有 sudo 权限的账号
   - 确保能执行 RAID 管理命令

3. **安全建议**
   - 先在测试环境验证
   - 分批次升级（每次 1-2 台）
   - 做好数据备份

---

## 🆘 故障排查

### 问题：`TOOL_MISSING`

**原因**: 目标机未安装 CLI 工具

**解决**:
```bash
# 检查工具是否安装
which {tool}

# 查看版本
{tool} -v

# 添加到 PATH 或安装工具
```

### 问题：`DEVICE_NOT_FOUND`

**原因**: 驱动未加载或无权限

**解决**:
```bash
# 检查驱动
lspci | grep -iE 'raid|hba'

# 检查权限
sudo {tool} -v
```

### 问题：Manifest 匹配失败

**原因**: PCI ID 不匹配

**解决**:
```bash
# 获取正确的 PCI ID
lspci -nn | grep -iE 'raid|hba'

# 更新 manifest.yaml 的 identity.pci 部分
```

---

## 📚 相关文档

- [完整使用说明](README.md)
- [用户手册](../docs/用户手册.md)
- [Adapter 实现总结](../LINKDATA_IMPLEMENTATION_SUMMARY.md)

---

**最后更新**: 2026-09-19  
**维护者**: FirmwareManager Team
