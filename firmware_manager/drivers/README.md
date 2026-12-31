# 驱动仓库与 `driver.yaml` 制作说明

面向**准备驱动包的人**（开发 / 运维侧）。想知道怎么在界面上用这个页签，看
`docs/GUI用户手册.md` §5.7「驱动」。

驱动子系统与固件子系统**共用一套防篡改口径**，但完全独立：不写 Job / Task 表，
不碰 SQLite，产物只落 `workspace/logs/DRV-*/`。

---

## 1. 目录布局（四层，缺一层就找不到）

```
drivers/                          ← 仓库根（界面「驱动仓库」输入框、CLI --drivers 都指它）
├── DRIVERS.sha256                ← 完整性清单，由脚本生成，**不要手改**
└── <vendor>/                     ← 厂商键，小写（Linkdata、linkdata 视为同一个）
    └── <module>/                 ← 内核模块名，小写（= driver.yaml 的 module，如 ps3stor）
        └── <os_key>/             ← 目标机 OS 键，见 §2
            └── <version>/        ← 驱动版本（语义序，见 §8）
                ├── driver.yaml   ← 清单（见 §3）
                └── <包文件>       ← rpm 或 deb，与 driver.yaml **同目录**
```

同一 `<vendor>/<module>/<os_key>/` 下可以放多个版本，工具取**语义序最高**的那一版。
一台主机上可能同时装多个厂商/模块的驱动（如 Linkdata 的 `ps3stor` + Broadcom 的
`mpt3sas`），所以**模块名必须是目录的一层**：目录名、`driver.yaml` 的 `module`、
`modinfo` 查的名字三者逐字一致（小写）。

> 旧版的三层布局（`drivers/<vendor>/<os_key>/<version>/`）从本版本起**不再识别**，
> 体检会直接报「旧版三层布局不被识别…请重新入库」，不会静默当空仓库。

## 2. `os_key` 怎么算

`firmware_manager/drivers/osinfo.py::os_key(ID, VERSION_ID, arch)` 的产物，
**目录名必须与它逐字一致**：

| 目标机 `/etc/os-release` | `arch` | `os_key` |
| --- | --- | --- |
| `ID=rhel` `VERSION_ID=9.1`（centos / rocky / almalinux / ol 同族） | `x86_64` | `el9.1-x86_64` |
| `ID=rhel` `VERSION_ID=8.6` | `x86_64` | `el8.6-x86_64` |
| `ID=centos` `VERSION_ID=9`（CentOS Stream，只报主版本） | `x86_64` | `el9-x86_64` |
| `ID=ubuntu` `VERSION_ID=22.04` | `x86_64` | `ubuntu22.04-x86_64` |
| `ID=debian` `VERSION_ID=12` | `aarch64` | `debian12-aarch64` |
| `ID=kylin` `VERSION_ID=V10` | `x86_64` | `kylinv10-x86_64` |

规则：RedHat 家族统一成 `el`、取**完整** `VERSION_ID`；Ubuntu / Debian 同样取完整版本；
其它发行版用原始 `ID`（小写）+ 主版本段；拿不到 `ID` → 空串 → 判 `OS_UNSUPPORTED`
（不猜）。`os_key` 必须以 `-<arch>` 结尾，`driver.yaml` 的 `arch` 字段要与之一致，
否则清单校验不过。

> **为什么 el 族要带次版本（`el9.1` 而不是 `el9`）**：内核模块的 ABI 跟内核小版本绑死 ——
> 厂商同一个驱动版本会按 `el9.0` … `el9.5` 各出一个包（包名就叫
> `ps3stor-2.10.3.1_el9.1-1.x86_64.rpm`），每个包里的 rpm 脚本会自检当前内核
> （`the rpm can only install in the kernel 5.14.0-522.el9.x86_64`），不匹配就**装了个空壳**
> （rc 仍为 0），表现为「安装后模块版本没变」。所以 OS 键必须精确到次版本，
> 且**不回退**到主版本：主版本键（`el9-x86_64`）只留给只报主版本的系统（如 CentOS Stream）
> 或厂商的泛化包（`…_el9_20241028…rpm`）。缺键就是 `PACKAGE_NOT_FOUND`，
> 说明列会写清主机内核和仓库里该驱动现有的 OS 键。

## 3. `driver.yaml` 模板

```yaml
schema_version: 1
id: linkdata-ps3stor-el8-x86_64-1.2.3  # 唯一标识，最长 128（缺省 = <vendor>-<module>-<os_key>-<version>）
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
| 文件被改过 | `哈希不符：linkdata/ps3stor/el8-x86_64/1.2.3/ps3stor-….rpm` |
| 目录里有未登记的 `driver.yaml` | `驱动清单未登记（未在 DRIVERS.sha256 中）` |
| 清单字段非法 / 出现禁用键 | `driver.yaml 非法：…` |

只想体检、不写索引：

```bash
python -c "import sys;sys.path.insert(0,'.');from pathlib import Path;from firmware_manager.drivers.repository import DriverRepository;print(DriverRepository(Path('drivers')).verify())"
# 干净输出：()      有问题输出：('哈希不符：…',)
```

## 4.1 不想手工摆目录：界面「上传驱动…」/ CLI `driver upload`

「驱动」页签的「上传驱动…」按钮和 `fwmanager driver upload` 是与上面等价的**自动入库**：
给定一个本地 `.rpm` / `.deb`，工具会建好 `<vendor>/<module>/<os_key>/<version>/`、拷包、
写 `driver.yaml` 并**整仓重建** `DRIVERS.sha256`（做完自检必须零问题，否则报错不留半成品）。

```bash
fwmanager driver upload \
  --package ps3stor-1.2.3-1.el8.x86_64.rpm \
  --vendor Linkdata --os-key el8-x86_64 --version 1.2.3 --module ps3stor
# 已入库：drivers/linkdata/ps3stor/el8-x86_64/1.2.3/driver.yaml
# 包：drivers/linkdata/ps3stor/el8-x86_64/1.2.3/ps3stor-1.2.3-1.el8.x86_64.rpm
# 索引：drivers/DRIVERS.sha256（2 条）
```

可选 `--drivers <仓库根>`（默认 `drivers`）、`--name <包名>`（缺省按文件名推导）。
同一个 `vendor + module + os_key + version` 再传一次 = 覆盖；包文件名变了会把旧包文件删掉。

**给一个目录也行**（厂商发布目录，如 `Products/Drivers/` 或 `Drivers/X86_64/Linux/`）：

```bash
fwmanager driver upload --dir D:/Temp/fw/PS3_V2.10.3_B001/HBA/B001_HbaRelease/products/Drivers \
  --vendor Linkdata --module ps3stor --pci-id 1000:10e2
```

- 递归只收 `.rpm` / `.deb`；`bootable/`、`disks/`、`windows/` 目录与 `*.md5`、`*.iso` 不碰
  （启动盘安装路径不算驱动包）；
- **模块按每个包的文件名各自推导**（`sxe2` / `sxe2rdma` / `sxe2-ofed`→`sxe2_ofed`），
  所以 `--module` 可留空；给了 `--module` 则整批统一用它；
- `os_key` 由目录 + 文件名推出（目录认族、文件名认版本），版本取包版本；
- 同 `模块 + os_key + 版本` 撞车只留一个：通用包优先，其次数值大的；
- 架构只认 `x86_64` / `aarch64`（`amd64`/`arm64` 归一），`loongarch64`、`mips64el` 等跳过；
- 跳过的包会逐行打印在 stderr（带原因），全部跳过时报错；
- `--dir` 与 `--os-key` / `--version` 互斥（目录里每个包各推各的键）。

## 5. 驱动目标矩阵（一条命令覆盖多厂商 × 多 OS）

**该装哪个版本**由一份声明式 YAML 说了算：`config/driver_targets/<名>.yaml`
（用户自撰配置，**不随安装包交付**，手工放到运行目录的 `config/driver_targets/` 下）。

```yaml
schema_version: 1
name: prod-mix
drivers:
  - vendor: linkdata
    module: ps3stor
    default: latest            # 没点名的 OS 键走它
    targets:
      el8-x86_64: "2.0.0.105"  # 钉死版本（必须在仓库里存在）
      ubuntu22.04-x86_64: latest
```

| 字段 | 说明 |
| --- | --- |
| `vendor` / `module` | 对应仓库前两层目录（小写） |
| `default` | 该驱动在未点名 OS 键上的取值，缺省 `latest` |
| `targets` | `os_key → 版本` 或 `latest`；`latest` = 取仓库里该 `(vendor, module, os_key)` 语义序最高的版本 |

- 不给 `--matrix` = **隐式矩阵**：仓库里全部 `(vendor, module)` × `latest`（一台主机上该装几个驱动就装几个）；
- `--matrix prod-mix` 按名字找 `config/driver_targets/prod-mix.yaml`；`--matrix <路径>` 直接给文件；
- 落主机之前先把矩阵点名的驱动/版本对一遍仓库，**缺一个就整份拒用**（不碰主机）；
- `-v/--vendor` 只是**过滤**矩阵里的厂商（可给多个，缺省 = 全部）；
- `--product <型号键>`（可多次，键取自 `config/products.yaml`）= 把范围再收窄到**升级配置里选中的产品型号**
  （界面「驱动」页签自动跟随「产品型号」下拉，不用手填）：只保留选中型号所属厂商的驱动，
  且主机上必须真有选中型号的卡（判据见 §6），否则该主机那条 `CARD_NOT_SELECTED` 跳过；
  不给 `--product` 或一个型号都没选 = 不过滤（与旧行为一致）。与 `-v` 同时给时取交集，没交集直接报错；
- **钉旧版本会被 `DOWNGRADE_NOT_SUPPORTED` 阻断**：本工具只做安装/升级，不做降级 —— 要装旧版请先在目标机上卸载。

```bash
fwmanager driver scan -i inventory.yaml --matrix prod-mix            # 只看计划
fwmanager driver install -i inventory.yaml --matrix prod-mix         # 确认后真装
```

## 6. 产品卡匹配（`driver.yaml` 的 `pci_ids`）

上传时「勾支持的产品卡」写进 `driver.yaml` 的 `pci_ids`（旧清单不写这一项 = 不限卡，行为不变）：

```yaml
pci_ids:
  - "1000:10e2"               # 只写 vvvv:dddd → 主机卡的 vendor:device 命中即可（不看子系统）
  - "1ff2:30a2:1ff2:4010"     # 写四段 → 四个字段必须全等
```

- 主机侧数据来源：只读 `/sys/bus/pci/devices/*` 的 `vendor/device/subsystem_vendor/subsystem_device`；
- 匹配精度两级（`firmware_manager/drivers/pci.py::pci_matches`）：两段声明看 `vendor:device`，
  四段声明四字段全等；**主机侧读不到子系统时四段声明不算命中**（宁可不装）；
- 读不到主机 PCI 表（虚拟化 / sysfs 缺失）→ `CARD_STATE_UNKNOWN` 阻断；
- 主机上没这张卡 → `CARD_NOT_PRESENT` 跳过（多台主机混跑时绝大多数「跳过」行是这一条）；
- `config/products.yaml` 里各型号的 `pci_ids` 可以直接抄过来。
- **与「选中的产品型号」联动**（界面「产品型号」下拉 / CLI `--product`，没选 = 不过滤）：
  - 驱动范围先按**厂商**收窄到选中型号所属厂商（`drivers/targets.py::build_scope`，见 §5）；
  - 主机侧再加一条**独立的**判据：主机的 PCI 设备表必须命中**选中型号**的 `pci_ids`
    （`drivers/products.py::ProductScope` + `drivers/planner.py::_card_block`）——
    驱动清单自己声明的 `pci_ids` 与选中型号的 `pci_ids` **各自独立**去比主机，
    两条都过才算命中（等价于两者取交集，且各自保留声明的精度：两段看 `vendor:device`、四段全等）；
  - 为什么不能只拿「选中型号的并集」去比主机：那样会把只支持 X 型号的驱动装到同厂商 Y 型号的主机上；
  - 主机会在两张都过的前提下，驱动不支持该卡 → `CARD_NOT_PRESENT`；驱动支持但主机上没有
    **选中的**型号 → `CARD_NOT_SELECTED`（跳过，不算失败）；
  - 选中型号时**主机也收窄**：探针成功 + 读到了 PCI 表 + 没有任何一张卡命中选中型号的主机
    整台**不进表**（`drivers/planner.py::narrow_hosts`；CLI stderr / GUI 日志点名被排除的 host_id）；
    探针失败或读不到 PCI 表的主机仍保留（`HOST_*` / `CARD_STATE_UNKNOWN` 要看得见）；
    选中型号里有一个没登记 `pci_ids` 时不收窄主机（判不了，不猜）；
  - 探测**之前**先用固件扫描入库的**设备台账**预筛（`drivers/service.py::pci_ids_by_host` +
    `drivers/planner.py::prescreen_hosts`）：台账里没有任何一条 PCI 身份命中选中型号的主机直接排除、
    **不再开 SSH**（日志点名「按设备台账排除 N 台…（未探测）」）；台账里没有这台主机（没扫过 /
    设备行缺 PCI ID）或选中型号没登记 `pci_ids` → 照旧探测（fail-open），探完仍由 `narrow_hosts` 复核；
  - 选中型号没写 `pci_ids`（产品表里留空）时无法按 PCI 身份判定 → 该厂商退化成只用驱动清单的
    `pci_ids` + 厂商收窄（文档与界面都如实写明这条限制）；
- 判定顺序（契约）：探针失败 → OS 未识别 → 无包 → **卡状态未知 → 没卡（驱动不支持）→ 没选中型号的卡**
  → 包格式不符 → 启动盘未知 → 卡下系统 → 已达标 → 未安装/可升级 → 降级阻断。

## 7. 批量入库（一次多个 OS 版本）

一次上传多个 `.rpm` / `.deb`，OS 键 / 版本 / 架构**按每个包的文件名推断**：

```bash
fwmanager driver upload \
  --package ps3stor-1.2.3-1.el8.x86_64.rpm \
  --package ps3stor-1.2.3-1.el9.x86_64.rpm \
  --package ps3stor_1.2.3-1~ubuntu22.04_amd64.deb \
  --vendor Linkdata --module ps3stor --pci-id 1000:10e2
```

文件名里的发行版标记 → `os_key`（`guess_os_key`）：

| 文件名里出现 | 产出 |
| --- | --- |
| `el8` / `rhel8` / `centos8` / `rocky8` / `alma8` | `el8-<arch>` |
| `el8.6` / `rhel_8.6` / `el9.1` | `el8.6-<arch>` / `el9.1-<arch>`（次版本只吃 1~2 位数字） |
| `el9` / `el9_20241028`（主版本后直接是 `_`，无点数字） | `el9-<arch>` |
| `ubuntu22.04` | `ubuntu22.04-<arch>` |
| `debian12` / `+deb12` | `debian12-<arch>` |
| `ky10` / `kylinv10` | `kylinv10-<arch>` |
| `openeuler22` | `openeuler22-<arch>` |

推不出 OS 键或版本时会**报错并点名是哪个包**（不猜）：用 `--os-key` / `--version` 统一指定即可
（统一指定时整批用同一个值）。整批先全量校验再落盘：任一包不合法 → 一个字节都不写；
索引只重建一次。界面「上传驱动…」是同一能力的图形入口（选厂商 → 勾产品卡 →
「选择驱动包…」多选或「选择文件夹…」指到厂商发布目录 → 表格里核对 模块/OS 键/版本 → 入库；
表格的「模块」列逐行各填一个，按包名自动带出，留空的内核模块输入框不会强制整批同一个）。

## 8. 版本选择与安装行为

- 选择：同 `vendor` + `module` + `os_key` 取 `version_compare` 语义序最高版（**不是字符串排序**，
  `2.9.0.1` 会排在 `2.10.0.6` 前面）；目标矩阵点名的版本必须精确命中，找不到不猜。
- 范围：`vendor × module` 来自目标矩阵（或仓库全量 latest，见 §5）；同一台主机上的
  多个驱动**串行**安装（并发跑两个 rpm/dpkg 会抢包管理器锁），跨主机按 `max_hosts` 并发。
- 装之前先探针（`drivers/probe.py`）：`/etc/os-release`、`uname -m`、包管理器三态、
  磁盘 `modinfo` 模块版本、`lsmod` 是否加载、`/sys/module/<m>/version` 运行版本、
  包管理器已装包名（`rpm -q --qf` / `dpkg-query -W` 查 `package.name` 候选，包名候选来自
  `package_names_for_specs`）、启动盘控制器 BDF、PCI 设备表。
- **「已安装」判定口径**（避免把残留 `.ko` 当成已装）：
  - 必须**同时**满足 ① 驱动包在包管理器里已安装 ② 模块已加载，才判「已安装」；
  - 已安装时的「已装版本」优先取**运行版本**（`/sys/module/<m>/version`），取不到退回磁盘 `modinfo`
    —— 刚 rpm 升级完未重启时磁盘已是新版但内核仍跑旧版，会如实按运行版本判「升级」而不是「已达标」；
  - 只有残留 `.ko` / 包已装但模块未加载 → 一律判 `INSTALL`（未生效），`installed_version` 留空，
    残留版本只写进 `reason`（例如「包 ps3stor 未在包管理器安装记录中…磁盘残留 ps3stor.ko（版本 2.8.3.10）」），
    不会因此触发 `DOWNGRADE_NOT_SUPPORTED` 或误判 `UP_TO_DATE`。
- 安装命令逐字固定：
  - rpm：`<privilege>rpm -Uvh --force --nodeps <包>`
  - deb：`<privilege>dpkg -i <包>`
  - `<privilege>` 只来自 `SSHManager.privilege_prefix()`（无 NOPASSWD 即 `PERM_DENIED` 失败）。
- 装完用 `modinfo -F version` 与目标版本做 `version_compare` 比对，不等即
  `VERIFY_VERSION_MISMATCH`。
- **默认不自动重启（D9）**：结果里始终回传 `reboot_required`，重启由现场决定。
  只有显式开启——CLI 加 `--reboot`，或 GUI 勾「安装后重启主机」——才在该主机**全部驱动都装完**
  后重启**一次**（`drivers/reboot.py`）：先下发 `nohup shutdown -r now …`（`run_detached`，
  与固件 `_issue_reboot` 逐字同口径），再等主机离线（下行门 `min(max(reboot_timeout//6,30),120)`s，
  防「命令刚返回 SSH 还通就秒判已回环」），最后用剩余 `settings.timeout.reboot_timeout` 预算等回环；
  回环后重连复验每条已装模块：`/sys/module/<m>/version`（运行版本）== 目标 且 `lsmod` 已加载 →
  `INSTALLED` 且 `reboot_required=False`（说明写「已重启并生效（运行版本 X）」）；
  模块未加载或运行版本不符 → `VERIFY_VERSION_MISMATCH`；重启下发失败/未离线/未回环 →
  `REBOOT_TIMEOUT`（保留 `installed_version` 便于对账）。重启日志单独落 `<host_id>__reboot.log`。
  勾了 `--reboot` / 「安装后重启主机」但本机**一条都没装成**（全失败 / 全跳过）时不重启，
  并在 `<host_id>__reboot.log` 写「已勾选「安装后重启」，但本机没有安装成功的驱动（…），未执行重启」，
  任务汇总带同一句 —— 避免现场勾了开关既没重启也没解释，像开关没生效。
- **进度观察点 `on_progress`**（`executor.py::_emit_progress`；CLI 不传则无副作用）：
  每条 `{host_id, vendor, module, stage, state, percent, message}`；过程态 `RUNNING` 依次为
  连接 SSH 10 → 上传驱动包 30 → 安装（包管理器）55 → 校验模块版本 80
  →（勾了重启）重启主机 90 → 重启后复验运行版本 95；结束时给**每个**条目补一条终态 100：
  `DONE`（INSTALLED）/ `FAILED` / `SKIPPED`（UP_TO_DATE、装前阻断）。
  观察点是旁路：回调抛异常一律吞掉，不影响安装结果。GUI「驱动」页签的**进度看板**就是它的消费者。
- 版本校验失败的说明会带上安装输出的最后一行（例如厂商 rpm 脚本自述「the rpm can only install in
  the kernel 5.14.0-522.el9.x86_64」）——包与主机内核 ABI 不符时 rpm 可能仍返回 rc=0，
  该提示直接暴露根因；这类不符重启解决不了，要换与主机内核匹配的包。

## 9. 阻断/失败码（`DriverCode`，中文名见 `DRIVER_CODE_LABELS`）

| 码 | 含义 | 阶段 |
| --- | --- | --- |
| `SYSTEM_ON_CARD` | 目标机的操作系统装在受管卡下的盘上，禁止装驱动（会丢盘） | 装前 |
| `BOOT_STATE_UNKNOWN` | 拿不到启动盘 BDF，按不安全处理（fail-closed） | 装前 |
| `DOWNGRADE_NOT_SUPPORTED` | 目标版本低于已装版本 | 装前 |
| `OS_UNSUPPORTED` | 目标机 OS 未识别 | 装前 |
| `PACKAGE_NOT_FOUND` / `PACKAGE_FORMAT_MISMATCH` | 没有匹配该 OS / 格式不符的包 | 装前 |
| `CARD_STATE_UNKNOWN` | 读不到目标机 PCI 设备表，无法确认产品卡是否在位（fail-closed） | 装前 |
| `CARD_NOT_PRESENT` | 该主机上没有驱动声明 `pci_ids` 支持的产品卡（跳过，不算失败） | 装前 |
| `CARD_NOT_SELECTED` | 该主机上没有**选中的产品型号**的卡（驱动支持这张卡，只是本次没选这个型号；跳过） | 装前 |
| `HOST_UNREACHABLE` / `AUTH_FAILED` / `HOST_PROBE_FAILED` | 探针阶段失败 | 装前 |
| `PACKAGE_SHA256_MISMATCH` / `UPLOAD_FAILED` | 上传前的包校验 / 上传失败 | 安装 |
| `PERM_DENIED` / `INSTALL_FAILED` / `VERIFY_VERSION_MISMATCH` | 提权 / 安装 / 版本校验失败 | 安装 |
| `REBOOT_TIMEOUT` | 安装成功但「安装后重启主机」未完成（下发失败 / 未离线 / 未回环 / 复验前重连失败） | 安装后 |

「装前」阶段的阻断**一条命令都不下发**，结果里不会出现已上传的痕迹。
