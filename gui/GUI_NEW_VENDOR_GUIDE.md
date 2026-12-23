# FirmwareManager GUI 新增厂商/固件使用指南

## 🎯 功能概述

GUI 界面现已集成**一键新增厂商 Adapter**和**添加新固件版本**功能，无需手动编写代码！

## 📋 使用步骤

### 1️⃣ 启动 GUI

```bash
cd FirmwareManager
python -m gui.main
```

### 2️⃣ 新增厂商 Adapter

#### 点击工具栏的 **"➕ 新增厂商 Adapter"** 按钮

会弹出配置对话框，填写以下信息：

| 字段 | 说明 | 示例 |
|------|------|------|
| **厂商名称 (vendor)** | 厂商英文名 | `Linkdata` |
| **产品型号 (product)** | 设备型号 | `3260-10i` |
| **管理工具 (tool)** | RAID 管理工具名 | `ps3cli` |
| **设备类型 (type)** | 设备类别 | `raid` / `hba` / `nic` / `ib` |

#### 点击"确定"按钮

系统会自动：
1. ✅ 调用 `tools/new_vendor.py` 脚本
2. ✅ 生成 Adapter 代码文件
3. ✅ 自动注册到系统
4. ✅ 显示成功消息

#### 后续需要手动完善（见下方清单）

### 3️⃣ 添加新固件版本

#### 点击工具栏的 **"➕ 添加新固件"** 按钮

会弹出配置对话框，填写以下信息：

| 字段 | 说明 | 示例 |
|------|------|------|
| **厂商名称 (vendor)** | 厂商英文名 | `Linkdata` |
| **产品型号 (product)** | 设备型号 | `3260-10i` |
| **固件版本 (version)** | 版本号 | `2.10.0.6` |
| **固件文件** | 选择.bin 文件 | 浏览选择 |

#### 点击"确定"按钮

系统会自动：
1. ✅ 调用 `tools/new_vendor.py new-firmware` 脚本
2. ✅ 自动生成 Manifest
3. ✅ 自动计算 SHA256
4. ✅ 显示成功消息

#### 后续需要手动完善（见下方清单）

---

## 🔧 后续需要手动完善的内容

### Adapter 需要补充

**文件位置**: `firmware_manager/adapters/{vendor}/{product}.py`

1. **确认命令语法**
   ```python
   # 根据目标机实际输出调整
   _CMD_SHOW_ALL = "ps3cli /c{c_index} show all"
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

### Manifest 需要补充

**文件位置**: `firmware/{type}/{vendor}/{product}/{version}/manifest.yaml`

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

## 📸 界面截图说明

### 页签布局（V1.1 起没有顶部操作条）

```
┌─────────────────────────────────────────────────────────────────────┐
│ [升级配置] [Dashboard] [主机] [设备] [升级 Job] [日志]               │
├─────────────────────────────────────────────────────────────────────┤
│ 配置 ✓　主机清单 ✓（2 台）　固件仓库 ✓                        [体检] │
│ ▸ 工作路径（已自动填好，一般不用改）   ← 默认折叠，点标题展开         │
│                                                                     │
│ 第 1 步 · 准备主机清单                                              │
│   [编辑主机清单] [上传主机清单(Excel)] [下载清单模板] [导出当前清单] │
│                                                                     │
│ 第 2 步 · 准备厂商与固件                                            │
│   [新增厂商 / 型号] [导入固件镜像] [参数设置]                        │
│                                                                     │
│ 第 3 步 · 扫描与刷写                                                │
│   [★ 一条龙刷写] [① 扫描设备] [② 生成计划] [③ 执行升级]  [取消执行] │
│                                                                     │
│ 结果都记在「日志」页（Ctrl+7），可按主机 / IP 与内容过滤              │
└─────────────────────────────────────────────────────────────────────┘
```

三个路径（配置 / 主机清单 / 固件仓库）都有默认值，收在「工作路径」组里；
主机清单默认选中，日常改的是**里面的机器**，用「编辑主机清单」或「上传 Excel」。

### 新增厂商对话框

```
┌──────────────────────────────────────────┐
│ 新增厂商 Adapter                         │
├──────────────────────────────────────────┤
│ 填写以下信息以自动生成 Adapter 代码:      │
│                                          │
│ 厂商名称 (vendor):  [Linkdata__________] │
│ 产品型号 (product): [3260-10i___________] │
│ 管理工具 (tool):   [ps3cli______________] │
│ 设备类型 (type):   [▼ raid              ] │
│                                          │
│ 生成后需要手动完善:                       │
│ 1. 确认命令语法与目标机输出匹配           │
│ 2. 调整健康状态映射逻辑                   │
│ 3. 测试并调试解析正则表达式               │
│                                          │
│ 详细文档：tools/README.md                 │
│                                          │
│                [确定]  [取消]             │
└──────────────────────────────────────────┘
```

### 添加新固件对话框

```
┌──────────────────────────────────────────┐
│ 添加新固件版本                           │
├──────────────────────────────────────────┤
│ 填写以下信息以自动生成 Manifest:         │
│                                          │
│ 厂商名称 (vendor):  [Linkdata__________] │
│ 产品型号 (product): [3260-10i___________] │
│ 固件版本 (version): [2.10.0.6___________] │
│                                          │
│ 固件文件：[未选择        ] [选择固件...] │
│                                          │
│ 生成后需要手动完善:                       │
│ 1. 填写 PCI Vendor/Device ID              │
│ 2. 设置最低工具版本要求                   │
│                                          │
│ 详细文档：tools/README.md                 │
│                                          │
│                [确定]  [取消]             │
└──────────────────────────────────────────┘
```

---

## 🚀 完整工作流程示例

### 场景：添加 Linkdata 3260-10i 支持

#### Step 1: 通过 GUI 创建 Adapter

1. 启动 GUI
2. 点击 **"➕ 新增厂商 Adapter"**
3. 填写：
   - vendor: `Linkdata`
   - product: `3260-10i`
   - tool: `ps3cli`
   - type: `raid`
4. 点击"确定"
5. 看到成功提示 ✅

#### Step 2: 通过 GUI 添加固件

1. 点击 **"➕ 添加新固件"**
2. 填写：
   - vendor: `Linkdata`
   - product: `3260-10i`
   - version: `2.10.0.6`
   - 选择固件文件：`./firmware/raid/linkdata/3260-10i/2.10.0.6/3260-10i-2.10.0.6.bin`
3. 点击"确定"
4. 看到成功提示 ✅

#### Step 3: 手动完善配置文件

打开生成的文件，补充必要信息：

**Adapter**: `firmware_manager/adapters/linkdata/3260_10i.py`
- 确认命令语法
- 调整健康状态映射

**Manifest**: `firmware/raid/linkdata/3260-10i/2.10.0.6/manifest.yaml`
- 填写 PCI ID
- 设置工具版本要求

#### Step 4: 测试验证

回到 GUI 主界面：

1. 选择配置文件
2. 选择主机清单
3. 选择固件仓库
4. 点击 **"① 扫描设备"**
5. 查看扫描结果

---

## ⚙️ 技术实现原理

### GUI 如何调用命令行工具？

GUI 内部使用 Python 的 `subprocess` 模块调用 `tools/new_vendor.py` 脚本：

```python
import subprocess
import sys
from pathlib import Path

# 构建命令
cmd = [
    sys.executable,
    str(tools_dir / "new_vendor.py"),
    "new-vendor",
    "--vendor",
    vendor,
    "--product",
    product,
    "--tool",
    tool,
    "--type",
    device_type,
]

# 执行并捕获输出
result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
```

### 错误处理

- ✅ 成功：显示成功消息和脚本输出
- ❌ 失败：显示错误信息和 stderr 输出
- ⚠️ 异常：显示异常堆栈信息

---

## 💡 常见问题

### Q1: 为什么需要手动完善配置文件？

A: 因为不同厂商的工具输出格式、健康状态文本、PCI ID 等都有差异，自动化脚本只能生成通用模板，具体细节需要根据实际情况调整。

### Q2: 可以在 GUI 中直接测试吗？

A: 可以！创建完成后，在 GUI 中扫描设备即可测试。如果扫描失败，查看【日志】页的详细错误信息。

### Q3: 支持批量添加多个固件版本吗？

A: 支持！多次点击 **"➕ 添加新固件"** 即可。建议一次性添加所有历史版本。

### Q4: 如果不想用 GUI，可以用命令行吗？

A: 完全可以！GUI 只是封装了命令行工具，你也可以直接使用：
```bash
python tools/new_vendor.py new-vendor --vendor Linkdata --product 3260-10i --tool ps3cli --type raid
```

---

## 📊 功能对比

| 方式 | 优点 | 缺点 | 适用场景 |
|------|------|------|----------|
| **GUI 方式** | 图形化界面，操作简单，有引导 | 需要 Windows + PySide6 | 初次使用者、快速测试 |
| **命令行方式** | 灵活强大，可脚本化 | 需要记忆参数 | 高级用户、CI/CD集成 |

---

## 🎓 进阶技巧

### 1. 在 GUI 中查看生成的文件

生成成功后，可以通过以下方式查看：

- **Adapter 文件**: 在 IDE 中打开 `firmware_manager/adapters/{vendor}/`
- **Manifest 文件**: 在 IDE 中打开 `firmware/{type}/{vendor}/{product}/{version}/`

### 2. 结合 CLI 和 GUI 使用

推荐工作流：
1. 用 GUI 快速创建基础配置
2. 用 IDE 编辑和完善代码
3. 用 GUI 测试验证
4. 用 CLI 批量操作（可选）

### 3. 保存配置模板

可以将常用的配置保存到快捷方式：

**Windows 快捷方式**:
```batch
@echo off
cd /d D:\GERRY\Project\upgrade_tool0917\FirmwareManager
start "" python -m gui.main
```

---

## 📚 相关文档

- [命令行工具使用说明](../tools/README.md)
- [快速参考卡片](../tools/CHEATSHEET.md)
- [用户手册](../docs/用户手册.md)
- [Linkdata 适配器文档](../docs/LINKDATA_ADAPTER_README.md)

---

**最后更新**: 2026-09-19  
**维护者**: FirmwareManager Team
