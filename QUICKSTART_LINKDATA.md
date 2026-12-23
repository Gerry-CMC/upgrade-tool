# Linkdata 3260-10i 快速上手指南

## 前置检查清单

### ✅ 目标机环境

```bash
# 1. 确认 ps3cli 已安装
which ps3cli
# 输出：/usr/local/bin/ps3li (路径可能不同)

# 2. 测试版本信息
ps3cli -v
# 应返回类似：ps3cli Version 2.0.0

# 3. 确认 RAID 卡驱动已加载
lspci | grep -i raid
# 应看到 Linkdata 设备

# 4. 测试 SSH 连接
ssh root@<target-ip>
```

### ✅ 主控环境

```bash
# 1. 进入项目目录
cd D:\GERRY\Project\upgrade_tool0917\FirmwareManager

# 2. 激活虚拟环境（如未激活）
.venv\Scripts\activate

# 3. 验证工具可用
fwmanager --version
```

## 快速开始

### 步骤 1: 配置主机清单

编辑 `inventory/hosts.yaml`，添加 Linkdata 主机：

```yaml
hosts:
  - id: srv-linkdata-001
    hostname: linkdata-server-01
    address: 172.17.236.110  # 改成你的 IP
    port: 22
    username: root
    enabled: true
    password: "YourPassword"  # 或设置环境变量 FWMANAGER_SRV-LINKDATA-001_PASSWORD
```

### 步骤 2: 扫描设备

```bash
fwmanager scan -i inventory/hosts.yaml
```

**预期输出**:
```
HOST              DEVICE_ID                PCI(BDF)         c#    TYPE  ADAPTER            FW           HEALTH
------------------------------------------------------------------------------------------------------------------------------------
srv-linkdata-001  d-0000_3b_00_0         0000:3b:00.0     c0    RAID  LinkdataRAIDAdapter 2.10.0.6   OPTIMAL
------------------------------------------------------------------------------------------------------------------------------------
hosts=1  devices=1  host_failures=0
```

**常见问题**:

| 错误 | 原因 | 解决方案 |
|------|------|----------|
| `TOOL_MISSING` | ps3cli 不可用 | 确认目标机已安装 ps3cli |
| `SSH_CONNECT_FAILED` | SSH 连接失败 | 检查 IP、用户名、密码 |
| `DEVICE_NOT_FOUND` | 未发现设备 | 确认 RAID 卡驱动已加载 |

### 步骤 3: 生成升级计划

```bash
fwmanager plan -i inventory/hosts.yaml --firmware firmware -o plan.yaml
```

**预期输出**:
```
发现主机 srv-linkdata-001 发现 1 个设备
匹配到 manifest: Linkdata-3260-10i-2.10.0.6
生成计划：1 台主机，1 个设备需要升级
```

### 步骤 4: 预览计划

```bash
cat plan.yaml
```

查看要升级的设备、目标版本。

### 步骤 5: 执行升级

```bash
fwmanager upgrade -i inventory/hosts.yaml --plan plan.yaml
```

**交互式提示**:
```
⚠️ 以下设备将升级：
  srv-linkdata-001: d-0000_3b_00_0 (2.10.0.6 → 2.10.0.6)

是否继续？[y/N]: y
```

**执行过程**:
```
[INFO] Job JOB-20260919T123456-GERRY-PC-001 创建
[INFO] 开始执行 Task 1/1: d-0000_3b_00_0
[INFO] 连接建立
[INFO] 发现 d-0000_3b_00_0，版本 2.10.0.6
[INFO] 预检查通过
[INFO] 备份配置完成
[INFO] 固件上传成功
[INFO] Flash 命令提交成功
[INFO] Flash 完成
[INFO] 验证通过：版本 2.10.0.6，状态 Optimal
[INFO] Task 1/1 完成
[INFO] Job 完成
```

## 常用命令

### 扫描并输出 JSON

```bash
fwmanager scan -i inventory/hosts.yaml --format json -o devices.json
```

### 只处理特定主机

```bash
fwmanager scan -i inventory/hosts.yaml --hosts srv-linkdata-001
```

### 从文件读取主机列表

```bash
echo "srv-linkdata-001" > target-hosts.txt
fwmanager scan -i inventory/hosts.yaml --host-file target-hosts.txt
```

### 强制升级（阵列降级时）

```bash
fwmanager upgrade -i inventory/hosts.yaml --plan plan.yaml --force --reason "Planned maintenance"
```

## 故障排查

### 问题 1: 升级后设备不在总线上

**症状**:
```
DEVICE_LOST_PROBE - 设备从总线消失
```

**解决**:
```bash
# 在目标机手动触发 PCI 重扫
echo 1 > /sys/bus/pci/rescan

# 等待 30 秒后重新扫描
fwmanager scan -i inventory/hosts.yaml
```

### 问题 2: 配置拓扑漂移

**症状**:
```
CONFIG_DRIFT - 配置拓扑与备份 config.txt 不一致
```

**解决**:
1. 对比升级前后的 config.txt
2. 确认是否有手动修改 RAID 配置
3. 如有必要，恢复备份配置后重试

## 安全建议

### ⚠️ 生产环境注意事项

1. **先在测试环境验证**
   - 选择非关键业务服务器测试
   - 确认升级流程无误后再推广

2. **做好事前备份**
   - 升级前手动备份重要数据
   - 确认备份可恢复

3. **分批次升级**
   - 每次升级 1-2 台，观察稳定性
   - 避免批量同时升级导致雪崩

5. **安排维护窗口**
   - 升级可能需要重启
   - 提前通知相关业务方

## 监控建议

### 升级过程中

```bash
# 实时查看日志
tail -f logs/JOB-*/*.log

# 查看数据库状态
sqlite3 config/firmware_manager.db "SELECT * FROM tasks WHERE job_id='JOB-xxx';"
```

### 升级后

```bash
# 检查阵列健康
ps3cli /c0 show

# 检查版本
ps3cli /c0 show all | grep "FW Package"

# 检查系统日志
dmesg | grep -i raid
```

## 获取帮助

- **文档**: `docs/LINKDATA_ADAPTER_README.md`
- **实现总结**: `LINKDATA_IMPLEMENTATION_SUMMARY.md`
- **用户手册**: `docs/用户手册.md`
- **测试脚本**: `test_linkdata_adapter.py`

## 下一步

1. ✅ 完成单台服务器升级测试
2. 📋 制定批量升级计划
3. 📊 编写升级报告模板
4. 🔧 优化并行度参数（如需）

---

**祝升级顺利！** 🚀
