# 驱动仓库与 `driver.yaml` 制作说明

面向**准备驱动包的人**（开发 / 运维侧）。想知道怎么在界面上用这个页签，看
`docs/GUI用户手册.md` §5.7「驱动」。

驱动子系统与固件子系统**共用一套防篡改口径**，但完全独立：不写 Job / Task 表，
不碰 SQLite，产物只落 `workspace/logs/DRV-*/`。

---

## 1. 目录布局（三层，缺一层就找不到）

```
drivers/                          ← 仓库根（界面「驱动仓库」输入框、CLI --drivers 都指它）
├── DRIVERS.sha256                ← 完整性清单，由脚本生成，**不要手改**
└── <vendor>/                     ← 厂商键，小写（Linkdata、linkdata 视为同一个）
    └── <os_key>/                 ← 目标机 OS 键，见 §2
        └── <version>/            ← 驱动版本（语义序，见 §4）
            ├── driver.yaml       ← 清单（见 §3）
            └── <包文件>           ← rpm 或 deb，与 driver.yaml **同目录**
```

同一 `<vendor>/<os_key>/` 下可以放多个版本，工具取**语义序最高**的那一版。

## 2. `os_key` 怎么算

`firmware_manager/drivers/osinfo.py::os_key(ID, VERSION_ID, arch)` 的产物，
**目录名必须与它逐字一致**：

| 目标机 `/etc/os-release` | `arch` | `os_key` |
| --- | --- | --- |
| `ID=rhel` `VERSION_ID=8.6`（centos / rocky / almalinux / ol 同族） | `x86_64` | `el8-x86_64` |
| `ID=ubuntu` `VERSION_ID=22.04` | `x86_64` | `ubuntu22.04-x86_64` |
| `ID=debian` `VERSION_ID=12` | `aarch64` | `debian12-aarch64` |
| `ID=kylin` `VERSION_ID=V10` | `x86_64` | `kylinv10-x86_64` |

规则：RedHat 家族统一成 `el`、只取主版本；Ubuntu / Debian 取完整 `VERSION_ID`；
其它发行版用原始 `ID`（小写）+ 主版本段；拿不到 `ID` → 空串 → 判 `OS_UNSUPPORTED`
（不猜）。`os_key` 必须以 `-<arch>` 结尾，`driver.yaml` 的 `arch` 字段要与之一致，
否则清单校验不过。

## 3. `driver.yaml` 模板

```yaml
schema_version: 1
id: linkdata-el8-x86_64-1.2.3          # 唯一标识，最长 128
vendor: Linkdata                       # 厂商（大小写随便，目录名用小写）
module: ps3stor                        # 内核模块名：modinfo / lsmod 用它查已装版本
version: 1.2.3                         # 版本 = 模块 version 字段；必须可被 version_compare 解析
os_key: el8-x86_64                     # 必须与目录名逐字一致，且以 -<arch> 结尾
arch: x86_64
package:
  format: rpm                          # rpm 或 deb，二者之一
  name: ps3stor                        # 包名（rpm NAME / dpkg 包名）
  file: ps3stor-1.2.3-1.el8.x86_64.rpm # 只能是同目录下的文件名（不许 / \ .. 或 . 开头）
  sha256: <包文件的 sha256，64 位小写十六进制>
```

`driver.yaml` 里**不允许出现任何可执行语义的键**（任何层级都查，连子字典也算）：

`command` `commands` `cmd` `shell` `script` `args` `exec` `execute` `preinst`
`postinst` `prerm` `hook` `entrypoint`

命中即整份清单拒绝加载 —— 命令字面量只存在代码里
（`firmware_manager/drivers/commands.py::INSTALL_RPM` / `INSTALL_DEB`），
一份 YAML 不能变成在目标机上执行任意命令的入口。

## 4. 生成 / 刷新 `DRIVERS.sha256`

**新增、修改、删除任何一个版本目录之后都必须跑**（改完忘跑的症状是整仓加载失败，
不是静默用旧值）：

```bash
# 在 FirmwareManager/ 目录下执行
python scripts/build_driver_index.py                 # 默认扫 ./drivers
python scripts/build_driver_index.py D:/drivers      # 指定仓库根
```

成功输出（退出码 0）：

```
Wrote D:\drivers\DRIVERS.sha256 (2 entries)
Verify: PASS
```

索引逐行列 `<sha256>  <相对路径>`（与 `sha256sum` 兼容，路径相对仓库根、不带 `./`），
登记 **`driver.yaml` 与它声明的包文件两者**。

### 拒载规则（任何一条命中都整仓不可用）

| 情况 | 提示 |
| --- | --- |
| 缺 `DRIVERS.sha256` | `仓库缺少完整性清单 DRIVERS.sha256` |
| 索引里的文件不存在 | `索引登记的文件缺失：…` |
| 文件被改过 | `哈希不符：linkdata/el8-x86_64/1.2.3/ps3stor-….rpm` |
| 目录里有未登记的 `driver.yaml` | `驱动清单未登记（未在 DRIVERS.sha256 中）` |
| 清单字段非法 / 出现禁用键 | `driver.yaml 非法：…` |

只想体检、不写索引：

```bash
python -c "import sys;sys.path.insert(0,'.');from pathlib import Path;from firmware_manager.drivers.repository import DriverRepository;print(DriverRepository(Path('drivers')).verify())"
# 干净输出：()      有问题输出：('哈希不符：…',)
```

## 4.1 不想手工摆目录：界面「上传驱动…」/ CLI `driver upload`

「驱动」页签的「上传驱动…」按钮和 `fwmanager driver upload` 是与上面等价的**自动入库**：
给定一个本地 `.rpm` / `.deb`，工具会建好 `<vendor>/<os_key>/<version>/`、拷包、
写 `driver.yaml` 并**整仓重建** `DRIVERS.sha256`（做完自检必须零问题，否则报错不留半成品）。

```bash
fwmanager driver upload \
  --package ps3stor-1.2.3-1.el8.x86_64.rpm \
  --vendor Linkdata --os-key el8-x86_64 --version 1.2.3 --module ps3stor
# 已入库：drivers/linkdata/el8-x86_64/1.2.3/driver.yaml
# 包：drivers/linkdata/el8-x86_64/1.2.3/ps3stor-1.2.3-1.el8.x86_64.rpm
# 索引：drivers/DRIVERS.sha256（2 条）
```

可选 `--drivers <仓库根>`（默认 `drivers`）、`--name <包名>`（缺省按文件名推导）。
同一个 `vendor + os_key + version` 再传一次 = 覆盖；包文件名变了会把旧包文件删掉。

## 5. 版本选择与安装行为

- 选择：同 `vendor` + `os_key` 取 `version_compare` 语义序最高版（**不是字符串排序**，
  `2.9.0.1` 会排在 `2.10.0.6` 前面）；CLI `--version` 点名时必须精确命中，找不到不猜。
- 装之前先探针（`drivers/probe.py`）：`/etc/os-release`、`uname -m`、包管理器三态、
  `modinfo` 已装版本、`lsmod` 是否加载、启动盘控制器 BDF。
- 安装命令逐字固定：
  - rpm：`<privilege>rpm -Uvh --force --nodeps <包>`
  - deb：`<privilege>dpkg -i <包>`
  - `<privilege>` 只来自 `SSHManager.privilege_prefix()`（无 NOPASSWD 即 `PERM_DENIED` 失败）。
- 装完用 `modinfo -F version` 与目标版本做 `version_compare` 比对，不等即
  `VERIFY_VERSION_MISMATCH`。
- **不自动重启**：新驱动要重启才加载，结果里只回传 `reboot_required`。

## 6. 阻断/失败码（`DriverCode`，中文名见 `DRIVER_CODE_LABELS`）

| 码 | 含义 | 阶段 |
| --- | --- | --- |
| `SYSTEM_ON_CARD` | 目标机的操作系统装在受管卡下的盘上，禁止装驱动（会丢盘） | 装前 |
| `BOOT_STATE_UNKNOWN` | 拿不到启动盘 BDF，按不安全处理（fail-closed） | 装前 |
| `DOWNGRADE_NOT_SUPPORTED` | 目标版本低于已装版本 | 装前 |
| `OS_UNSUPPORTED` | 目标机 OS 未识别 | 装前 |
| `PACKAGE_NOT_FOUND` / `PACKAGE_FORMAT_MISMATCH` | 没有匹配该 OS / 格式不符的包 | 装前 |
| `HOST_UNREACHABLE` / `AUTH_FAILED` / `HOST_PROBE_FAILED` | 探针阶段失败 | 装前 |
| `PACKAGE_SHA256_MISMATCH` / `UPLOAD_FAILED` | 上传前的包校验 / 上传失败 | 安装 |
| `PERM_DENIED` / `INSTALL_FAILED` / `VERIFY_VERSION_MISMATCH` | 提权 / 安装 / 版本校验失败 | 安装 |

「装前」阶段的阻断**一条命令都不下发**，结果里不会出现已上传的痕迹。
