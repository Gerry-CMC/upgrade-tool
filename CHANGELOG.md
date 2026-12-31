# 变更记录

记录 FirmwareManager 每个版本的改动。格式参考
[Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本
（`MAJOR.MINOR.PATCH`）。

- 版本号的唯一真源是 `firmware_manager/__init__.py` 的 `__version__`；
  `pyproject.toml` 必须同步，打包产物名（`FirmwareManager_v<版本>.exe`）由它自动生成。
- 发版流程：改版本号（`firmware_manager/__init__.py` + `pyproject.toml`）→ 在本文件顶部新增一条
  → 同步客户向 `发行说明.md` → 重新打包（`python packaging/build_nuitka.py --remove-output`）
  → 交付前校验（`python packaging/verify_delivery.py dist_nuitka/FirmwareManager_v<版本>`，退出码 0 才能发）
  → 明文残留扫描（`python packaging/scan_delivery_strings.py dist_nuitka/FirmwareManager_v<版本>`）
  → 产出压缩包（`python packaging/zip_delivery.py`）。

## 未发布（Unreleased）

### 新增

- **PCIe Switch 升级前的强制确认（GUI 对话框 + CLI 门禁）**：Switch 固件里带拓扑配置，
  刷错型号或版本会把 PCIe 拓扑恢复为出厂默认（lane 拆分 / 端口配置改变，刷回旧版本也不一定
  立刻恢复）。所以只要计划里有 `device_type=switch` 的 UPGRADE 条目，真实刷写前必须先过这道门
  （预演 / 干跑不碰硬件，不弹）：
  * 判定与文案收进纯函数模块 `firmware_manager/core/switch_guard.py`
    （`switch_upgrade_entries` / `switch_entry_line` / `switch_warning_line`）；Switch 身份按
    计划条目 → 清单 `device_type=switch` 判定，清单缺失时按 `controller_alias` 以 `psw`
    开头保守兜底；
  * GUI：新增 `gui/switch_confirm.py`（`SwitchFlashConfirmDialog` + `confirm_real_flash`），
    接在「执行方式」选真实刷写之后、原「二次确认」之前 —— 逐台列出
    `主机 · BDF · pswN · 组件 当前版本 → 目标版本（型号 · 固件包 id）`，勾选
    「我已逐台核对……并已知晓：刷错固件会把 PCIe 拓扑恢复默认」才启用「确认继续刷写」，
    默认按钮是「取消」（回车 / Esc 都不会刷写）；原「二次确认」文案不变，两道都要过。
    生成计划时另在日志里提示一行「⚠ 本计划将刷写 N 台 PCIe Switch……」；
  * CLI：`upgrade` 新增 `--accept-switch-risk`；计划含 Switch 时 **`--yes` 不再能跳过这道确认**
    （单独给 `--yes` 直接报错并点名要补的开关），交互模式打印同一份逐台清单后 `click.confirm`；
  * 回归：`tests/test_switch_guard.py`（10 例）/ `tests/test_gui_switch_confirm.py`（9 例）/
    `tests/test_gui_upgrade_switch_gate.py`（2 例，走真 `MainWindow._on_upgrade`）/
    `tests/test_cli_switch_risk_gate.py`（5 例）。
- **「驱动」页签新增「打开驱动目录」按钮**：一键在文件管理器里打开「驱动仓库」输入框当前指向的目录，
  看当前所在的所有驱动（`<厂商>/<模块>/<os_key>/<版本>/`）；与「① 扫描驱动状态」读的是同一次解析
  （相对路径按当前工作目录解析），目录不存在只提示、不建空目录。回归：`tests/test_driver_gui.py::
  test_open_drivers_dir_button_opens_the_configured_repo`。
- **驱动安装/升级跟随「升级配置」里选中的产品型号**：固件侧「产品型号」下拉选了什么，
  「驱动」页签的扫描 / 安装范围就收窄到那些型号 —— 选了型号只处理这些型号所属厂商的驱动，
  且主机上必须真有选中型号的卡；一个型号都没选 = 不过滤（与旧行为一致）。
  * 新增纯模块 `firmware_manager/drivers/products.py`（`SelectedProduct` / `ProductScope`，
    鸭子类型，不 import catalog/GUI）：从产品型号取厂商（小写）与 `pci_ids`（经 `normalize_pci_id`
    归一、去重、保序），`describe()` 给「已选产品型号：A、B」/「未选产品型号（处理全部型号）」；
  * 两层收窄：① `drivers/targets.py::build_scope(..., product_scope=…)` 把矩阵/隐式矩阵的驱动按
    选中型号的**厂商**过滤（与 `-v/--vendor` 同时给时取交集，没交集或过滤后为空 → `DriverTargetsError`
    并点名选中的型号）；② `drivers/planner.py::_card_block` 在驱动清单 `pci_ids` 之外再**独立**要求
    主机 PCI 设备表命中选中型号的 `pci_ids`（两条各自保留声明精度：两段看 `vendor:device`、四段全等；
    不并集比对 —— 否则会把只支持 X 型号的驱动装到同厂 Y 型号主机上）；
  * 新增独立码 `CARD_NOT_SELECTED`（`DriverCode` 与 `DRIVER_CODE_LABELS`）：驱动支持这张卡、只是本次
    没选这个型号 → 跳过不算失败，与「驱动不支持该卡」的 `CARD_NOT_PRESENT` 分开写；
    判定顺序仍在包格式 / 启动盘 / 卡下系统之前；
  * 选中型号在产品表里没写 `pci_ids` 时无法按 PCI 判定 → 该厂商退化成按驱动清单 `pci_ids` + 厂商收窄；
  * GUI：`gui/driver_tab.py` 顶部新增范围提示行（跟随「升级配置」的产品型号下拉，切到本页签也会刷新），
    `_common()` 带出 `ProductScope` 交给 `DriverWorker(product_scope=…)`，安装二次确认文案写明选中的型号；
  * CLI：`driver scan` / `driver install` 新增 `--product`（可多次，键取自 `config/products.yaml`，
    未知键在建连主机前就报错），`--format json` 时范围说明走 stderr 不污染 stdout；
  * 选中型号时**主机也收窄**：探针成功且读到了 PCI 表、但没有任何一张卡命中选中型号的主机整台不进表
    （`drivers/planner.py::narrow_hosts`，CLI stderr / GUI 日志点名被排除的 host_id）；探针失败或
    读不到 PCI 表的主机仍保留（`HOST_*` / `CARD_STATE_UNKNOWN` 要看得见）；选中型号里有一个没登记
    `pci_ids` 时不收窄主机（判不了，不猜）；
  * 回归：`tests/test_driver_products.py`、`tests/test_driver_planner.py`（选中型号命中/未命中/
    同厂未选型号/选中型号无 pci_ids 退化/别厂不设限/plan_matrix 透传）、`tests/test_driver_targets.py`
    （厂商收窄 / 与 `-v` 交集 / 无交集报错 / 选中型号无对应驱动报错）、`tests/test_driver_cli.py`
    （`--product` 范围与确认文案 / `CARD_NOT_SELECTED` / 未知键 fail-fast / `--help`）。
- **选中产品型号时不再对「明显无关」的主机开 SSH**：原来「按型号收窄主机」（`narrow_hosts`）要等探测
  拿到真机 PCI 表才能判 —— 于是选了型号、表里只有 1 台主机，日志里仍写着「探测 N 台主机」（现场
  截图：扫描出 srv-010 一台，安装前却连了 srv-004 + srv-010 两台）。修法：探测**之前**先用固件扫描
  入库的**设备台账**（`Repository.devices_of` 的 `pci_vendor_id/device_id/subsystem_*`）预筛 ——
  `drivers/service.py::pci_ids_by_host` + `drivers/planner.py::prescreen_hosts`：
  * 台账里没有任何一条 PCI 身份命中选中型号的主机**直接排除、不再探测**（CLI stderr / GUI 日志点名
    「按设备台账排除 N 台没有该型号卡的主机（未探测）：…」）；
  * 台账里没有这台主机（没扫过 / 设备行缺 PCI ID）或选中型号没登记 `pci_ids` → 照旧探测（fail-open），
    探测后仍由 `narrow_hosts` 用真机 PCI 表复核；
  * CLI `driver scan` / `driver install` 与 GUI `DriverWorker` 同一口径；
  * 回归：`tests/test_driver_planner.py`（`prescreen_hosts` 丢弃 / fail-open）、
    `tests/test_driver_service.py::test_pci_ids_by_host_builds_four_and_two_segment_ids`、
    `tests/test_driver_cli.py::test_scan_product_scope_prescreens_by_ledger_and_skips_ssh`。

### 修复

- **驱动页签扫描完会「自动填上厂商」**：`gui/driver_tab.py::_on_done` 原来在「厂商」留空时
  `setCurrentIndex(0)`（且给空的可编辑 `QComboBox` 加 item 后 Qt 本身也会选中第 0 项），
  界面于是显示成一个**本次扫描并没有用过**的厂商筛选 —— 表里却是全部厂商的行，对不上账。
  修法：扫描完只把扫到的厂商补进下拉**选项**，并还原用户原来的输入（空就保持空）。
  护栏：`tests/test_driver_gui.py::test_scan_does_not_autofill_the_vendor_input`。
- **窗口拖不窄（最小宽度被驱动页签顶到 2100px）**：驱动页签把提示行 + 驱动仓库 / 厂商 / 目标矩阵 /
  「安装后重启主机」/ 三个按钮全塞进同一条 `QHBoxLayout`，最小宽度被顶到 2058px，整窗
  `minimumSize` 变成 2100×848 —— 比 1920 屏还宽，窗口左右拖不动。修法：`gui/driver_tab.py::_build`
  拆成两行（提示 + 型号范围一行；控件一行），提示文案缩短（全文仍在 ToolTip）——
  实测整窗最小宽度 2100 → 1296（其余页签里「任务执行」最宽 1272）。
- **Linux 上同一型号被拆成两个包目录（大小写敏感文件系统）**：Windows / macOS 上
  `x100` 与 `X100` 是同一个目录，Linux 上是两个 —— 已入库的 `raid/acme/x100` 再按
  `X100` 发一次，「换镜像」会悄悄变成「新增第二个包」并丢掉人工校准过的 `identity`
  （2026-12-29 Linux 实测：`test_publish_replaces_image_in_place_and_keeps_tuned_identity` 失败）。
  修法：`firmware_manager/firmware_repo/publisher.py::_reuse_existing_case` ——
  `<type>/<vendor>` 下已有同名（忽略大小写）目录时沿用现有拼写；新包仍按本次输入大小写建目录。
- **`click` 依赖下限 8.1 → 8.2**：`CliRunner` 8.2 起才把 stdout / stderr 分开；8.1 下
  `result.stdout` 会混入 `--format json` 写往 stderr 的摘要行，6 条 CLI 测试在 apt 版
  click 8.1.8 上假失败。真实 CLI 行为不受影响。
- 测试：`test_packaging.py::test_nuitka_launcher_icon_path_survives_rc_escaping` 只在
  Windows 成立（MSVC `rc.exe` 的 `\` 转义），加 `skipif(sys.platform != "win32")`。
- **`show termlog` 的整段输出不再灌进界面日志窗口（只落盘）**：备份阶段的配置变更日志
  （RAID `ps3cli /cN show termlog type=config` / Switch `ps3cli /pswN show termlog`）一次几百到
  上千行，整段回放进 GUI 日志页会把「刷到哪一步、为什么失败」那一屏冲掉（2026-12-29 现场反馈）。
  落盘一字不少（`host.log` 与 `<device>/<stage>.log` 照旧），回放给界面的那一份只留一行
  「（输出共 N 行，已完整写入 logs/<job>/<host_id>/host.log，界面不展开）」：
  * 规则收在 `firmware_manager/core/executor/quiet_output.py`（`quiet_display_record` /
    `QUIET_OUTPUT_COMMAND_MARKERS`），判据只看命令字面量、不设通用行数阈值
    （`show all` / `lsblk` 等其它长输出行为不变）；
  * 在 `TaskRunner._note_remote` 落盘之后、转交观察点之前应用，`meta["output_elided_lines"]`
    留可追溯计数；
  * 回归：`tests/test_termlog_quiet_display.py`（4 例）。
- **PCIe Switch 升级后 BDF 重新枚举不再误判「设备丢失」**：Switch 固件含 PCIe 拓扑配置，
  刷写成功后 PCIe 可能重新枚举，卡仍在、版本已升，但 `pci_address` 从 `0000:23:00.0`
  变成新地址（现场 srv-010 升级后 lspci 上出现 `30:00.0` / `31:00.0`）。旧逻辑按老 BDF
  查 lspci 判存在性 → `DEVICE_LOST`（CRITICAL），升级后版本校验根本没机会跑；即便过了这一步，
  升级后重发现按 `device_id`（BDF 派生）/ BDF / 序列号也全落空（部分物料序列号是共用的出厂值
  `P020100110000000`）。
  * `Ps3SwitchAdapter.relocate_after_flash`：按**逻辑索引** `pswN`（`controller_index_raw`，
    仅作执行期命令定位）重读 `ps3cli /pswN show pcieswinfo`，用卡自己报的新 BDF 重建快照
    （`device_id` 随之重新派生），序列号不符 / 编号消失 / BDF 未变一律 `None`（fail-closed）；
  * `TaskRunner._probe_presence`：老 BDF 不可见时先试重定位，成功则把快照换成新 BDF 继续
    验证；没有该能力的 Adapter 行为一字不变（仍走 rescan → `DEVICE_LOST`）；
  * 留痕：`PRESENCE_PROBE_RESULT` 事件写明「设备重新枚举：BDF 老 → 新（按逻辑索引 psw0
    认定为同一张卡）」；终态丢失文案补一句「若为 PCIe Switch，可能刷后重新枚举，请重新扫描核对」；
  * 回归：`tests/test_switch_relocate_after_flash.py`（13 例）。
  * 仅影响 `Ps3SwitchAdapter`（其它品类没有 `relocate_after_flash`，行为逐字不变）。
  * 范围：只影响升级后验证链路；设备台账 / `device_id` 不迁移（下一次重扫自然收敛）。
- **PCIe Switch 发现改用真机命令（`ps3cli /pswN show pcieswinfo` + `show mfginfo`）**：
  srv-010（Stars C82 PSW 63104，`ps3cli 3.9.0.4`）扫描时报
  「Adapter 未认出设备 / 不排入刷写（UNSUPPORTED）」。根因是旧实现发
  `ps3cli /psw0 show all` —— 这套 CLI 里 `show all` / 裸 `show` 都不存在，
  返回 **rc=1 + 整页命令帮助**（stdout 非空），结果被当成"没有可用的 Switch 输出"，
  退到 lspci 只读兜底。现在：
  * 枚举改发 `/pswN show pcieswinfo`（真机 rc=0 的唯一只读命令；越界编号 rc=1 →
    首个失败即停），再补一条 `/pswN show mfginfo` 取序列号（表格 `|Serial Number |…|`）；
  * `discover()` 产出完整身份：`pci_address` / `serial` / `vendor=Stars` /
    `model=PSW63104` / `firmware_version`（`FW Version = x.y.z.w`）/ `health`
    （`Status = Success` → OPTIMAL）/ `pci_vendor_id=1eb6` / `pci_device_id=6011`；
  * `map_health` 认得 `Status = Success|Failure`；
  * 两份入库清单（3.9.0.4 / 3.9.0.5）的 `version.regex` 同步改为
    `FW\s+Version\s*=\s*([0-9]+(?:\.[0-9]+)*)`（原来沿用 RAID 的 `FW Package` 默认值），
    并重建 `MANIFESTS.sha256`。
  回归：`tests/test_switch_ps3cli_real_commands.py`（7 例，夹具取自真机回显）、
  `tests/test_controller_index_alias_dynamic.py` 的 Switch 段。

- **固件仓库目录不存在时，自动建目录（启动 + 上传）**：工作区里没有 `firmware/`（该目录
  不进 git，打包版里也是空目录）时，点「上传固件」原本只弹「固件仓库目录不存在」就返回 ——
  上传本身就是这个目录的唯一生产者。现在：
  * 规则收进 `firmware_manager.paths.require_firmware_root()`（一个函数决定「提示什么 +
    建不建目录」，主控与向导共用）；回归：`tests/test_require_firmware_root.py`（5 例）；
  * 启动即 `_require_firmware_dir(create=True, warn=False)`（`mkdir -p`，建不出来只记
    日志、不弹窗）→ 首屏就绪行就是「固件仓库 ✓」；
  * `MainWindow._require_firmware_dir(create=True)` 走 `mkdir(parents=True)` 后再入库
    （上传固件 / 上传升级工具 / 新固件入库三处写路径）；只读入口（检查固件仓库 /
    查看产品型号与固件 / 生成计划）仍只报不存在、不落盘。
  回归：`tests/test_gui_firmware_dir_autocreate.py`（4 例）。

## [1.0.0] - 2026-12-22

首个对外交付版本（版本号从 0.1.0 提到 1.0.0：对外发版的接口与配置格式视为稳定承诺）。

### 交付包

- **体积瘦身（198MB → 约 178MB）**：`packaging/build_nuitka.py` 与 `packaging/FirmwareManager.spec`
  的排除清单同时加入 `mypy` / `mypy_extensions` / `librt`。pydantic / sqlalchemy 自带的 mypy
  插件会 `import mypy`，Nuitka 顺着 import 图把 mypyc 核心 pyd（约 19MB）编进了交付物；
  运行期代码零引用。两条产线的排除清单仍由 `tests/test_packaging.py` 对账。
- **明文残留基线（审计而非门禁）**：新增 `packaging/scan_delivery_strings.py`（只读、只报告），
  对交付 exe 数厂商名 / 工具名 / 型号名的明文命中：本版 `_app/FirmwareManager_v1.0.0.exe`
  关键词 769 次、型号 13/35（顶层启动器 0 次），与 0.1.0 同量级 —— 这些是 Adapter 模块名、
  远程命令的工具二进制名与 PCI 兜底表，程序运行必需，改不掉。
  **试过并撤回**：给 Nuitka 加 `--python-flag=no_docstrings` 能把这层残留再降四成多
  （实测 431 次 / 2 型号），但 sqlalchemy 在 `sqlalchemy/event/legacy.py::_augment_fn_docs`
  里 `assert fn.__doc__`，docstring 被剥离后导入 sqlalchemy.orm 即 AssertionError，
  交付包**启动即崩**。加 `--python-flag=no_asserts` 可绕过，但那等于用 `python -O`
  替客户关掉所有第三方库的断言，不做。
- **交付门禁**：新增 `packaging/verify_delivery.py`（只读体检，退出码 0 才能发）、
  `packaging/zip_delivery.py`（产出 zip，排除 `workspace/` 内容）、
  `packaging/verify_repo_hygiene.py`（仓库交付卫生只读清单）。
- **签名钩子（可选）**：`packaging/build_nuitka.py` 末尾给顶层启动器与 `_app/<名字>.exe`
  做 Authenticode 签名，由环境变量驱动（`FM_SIGN_PFX` / `FM_SIGN_PFX_PASSWORD` /
  `FM_SIGN_TIMESTAMP_URL`）；不设变量则打印「未签名（跳过）」并继续构建。本版未签名。
- **随包文档**：README 按真实交付布局（薄启动器 + `_app/` + `workspace/`）重写；新增客户向
  `发行说明.md` 并放到交付目录顶层（`TOP_LEVEL_DOCS`）；《快速上手》与《GUI 用户手册》里
  "用文本编辑器改 `config/products.yaml`"的过时说法改为指向交付方（封存后客户机上没有该文件）。

### 界面

- **升级配置页新增「用户手册」按钮**：直接打开《GUI 用户手册》HTML（走与「快速上手」同一套
  定位逻辑，打包后落在 `_app/docs/GUI用户手册.html`）。原先提示语里写死的
  `docs/GUI用户手册.html` 路径在交付包里对不上，现场按提示找不到。

## [0.1.0] - 2026-12-22

> 版本号仍是 0.1.0 的第二个交付批次（2026-12-22 重建：交付包瘦身、文档对齐实际交付布局、
> 补上可校验的交付门禁）。首批 0.1.0（2026-10-27）条目见下方同版本号小节。

### 修复（2026-10-30 批次：出厂配置表过期 / 图标静默退回方块）

**出厂配置表（`enabled: false` 的产品仍出现在产品列表）**

- **重新生成 `firmware_manager/_embedded_config.py`**。`config/products.yaml` 在
  2026-10-30 16:41 把三个型号从 `enabled: true` 改成 `false`
  （`400GS1-1380-A`、`TL3260-10i 4G`、`TL3260-18i 8G`），而 `products.yaml` 自
  2026-10-30 起列进 ``SEALED_CONFIG_FILES``、不进交付物，打包版只认内嵌表 ——
  内嵌表没跟着重新生成，这三个型号在交付版里照旧出现。现在内嵌表与磁盘配置表
  逐字节一致（`packaging/embed_config.py --check` 退出码 0）。
- **两条打包线都加了"出厂表过期就构建失败"的闸门**：生成器导出只读的
  `sync_state()`；`packaging/build_nuitka.py::_preflight()` 第一步校验，
  `packaging/FirmwareManager.spec` 在 ``Analysis`` 存在时（真打包，而非测试干跑）
  执行 ``embed_config.py --check`` 并 `SystemExit` 报出待跑命令。
  `tests/test_packaging.py` 钉住闸门真的挂在两条线上、且复用生成器自己的判据。
- 过滤逻辑没动：`enabled: false` 一直由 `ProductCatalog.enabled_products` 正确剔除，
  症结只是打包版读到的表是旧的。

**GUI 图标不再静默退回默认方块**

- **`gui/app_icon.py::app_icon()` 现在查 `QIcon.isNull()`**：文件"在"不等于图标可用。
  ``QIcon`` 是惰性的，损坏的 / Qt 解不开的 ``app.ico`` 原先会原样返回，
  `setWindowIcon()` 收到 null 图标后显示 Qt 默认方块 —— 外观与"文件根本不在"完全
  一样，却没有任何提示。现在两种情况都返回 ``None``，原因记在 `last_problem()`。
- **原因有了真正的出口**：交付形态是窗口化冻结产物，``sys.stderr`` 恒为 ``None``
  （2026-10-30 实测：连 ``QT_DEBUG_PLUGINS=1`` 的输出都到不了父进程），原先只写
  stderr 的警告等于没写。`gui/main.py::launch()` 现在把原因同时写进状态栏与日志页。
  图标链路的下游（``_app/gui/resources/app.ico`` 随包、ICO 解码插件在位、窗口图标
  经 ``WM_GETICON`` 读回正确）此前已逐项验过，这次补的是"读不出来也要说出来"。
### 性能（2026-10-29 批次：多产品 × 多被控机专项，行为语义不变）

**Core**

- **执行调度改为"主机独立流水"**：批间硬屏障（所有主机跑完一轮再进下一轮）拆除，
  每主机一条流水线程按 `order_hint` 顺序驱动本机任务 —— 快主机不再等慢主机。
  单机内串行、`max_devices_per_host`、取消 / fail-fast / 重启分发时机逐字保持；
  等价性护栏 `tests/test_scheduler_pipeline_equivalence.py` 钉住（含与旧批次调度
  逐 Task 比对状态机轨迹）。
- **事件取号竞态收口 + 水位缓存**（正确性）：多主机并行首事件撞 `(task_id,seq)` 的
  TOCTOU 之外，补上"取好号但没写进库"的两笔旁路（旁批次顺延 / 重试重取）—— 水位
  只会偏低、撞号自愈兜底，`task_events` 不再有漏记半条；常态路径不再逐事件 SELECT。
- **`database is locked` 分类为暂态**：`busy_timeout` 到点的事件 / Task 写入原地重试
  （与撞号共用同一预算），不再穿进 `_settle_crash` 把性能波动误判成 Task 失败。
- **`_emit` 单事务落库**：Task 行更新与事件从两次 commit 合为一次，多主机并发下
  少排一半写事务。
- **progress.json 快照合频**：非终态快照半秒合一，终态必写；可观测性产物 fsync
  不再逐状态推进逐次落盘。
- **预检主机级只读事实缓存**：同一 Job 内同主机的磁盘余量与工具探测**成功**结论
  只探一次（失败逐卡重探；冷启动 / BMC 探测绝不缓存）。
- **`upsert_devices` / `save_plan` 批量预取**：原每设备/每计划行一条 SELECT，
  改为按键一次问全后逐行映射，判定逻辑不变。
- **日志尾读窗口定位**（`tail_lines_from_end`）：GUI/CLI 尾看数百 MB 日志从
  O(文件) 读改为 O(窗口)；脱敏附加规则编译缓存。

**GUI**

- **『任务执行』行级更新 O(1) 化**：`task_progress`/`task_done` 只重画对应那一行
  （主机名/型号/重启覆盖按单行取数 + 渲染签名短路），不再为画一行把全表重算一遍
  —— 64 台设备 × 每台几十步的 O(N²) 主线程账单拆除。
- ``task_done`` 全量汇总纳入 200ms 去抖（行级就地更新保留）；事件流列表按内容签名
  跳过无变化重建；整表填充只滚一次。
- **历史 Job 事件回看列裁剪**：只 SELECT 消费列且在库层过滤命令行，大 Job 回看不再
  把几万行 stdout/stderr 全载入内存。
- **Dashboard 设备卡聚合 COUNT**；`_scan_scope` 一次 `all_devices` + 内存分组；
  快照轮询执行期暂停（收口照常）。
- **日志归桶二元字符对预筛**（`_bucket_of`）：万行级批量归桶命中判据不变、跳过
  多数必假匹配。
- **会话重置同步清理命令回显索引**（`_log_command_lines`）。

**数据库**

- `upgrade_jobs` 补 `ix_jobs_created(created_at, job_id)` 索引（旧库在打开时自动
  `CREATE INDEX IF NOT EXISTS` 补齐，对数据无损）。
- `vacuum()` 接线到「清空 Job 历史」之后（手动清空是用户显式的瘦身点；此前为死代码）。

**GUI 冻结（后台线程让路）**

- 固件入库 `publish`（全仓镜像哈希体检）与生成计划的清单 `load_all` 挪后台线程，调用点
  仍同步返回（`gui/ui_threads.py`）；等待期界面可重绘、不接受输入，防重入。

### 新增

- **Nuitka 打包产线**（`packaging/build_nuitka.py`）：把 Python 编译成机器码，交付物里
  没有可反编译的字节码归档 —— 用于"要交给客户、又不想暴露源码"的场景。与 PyInstaller
  产线并存（`dist_nuitka/`），随包文件清单仍以 `packaging/FirmwareManager.spec` 为
  唯一真源，`tests/test_packaging.py` 钉住两条产线一致。交付目录为
  `dist_nuitka/FirmwareManager_v<版本>/`：构建完成后由脚本去掉 Nuitka 的 `.dist` 后缀，
  并做一次**薄启动器分层** —— 程序（exe + DLL + `config/` + `firmware/`）全部收进
  `_app/`，顶层只留启动器 `FirmwareManager_v<版本>.exe`、`README.md` 与
  `CHANGELOG.md`，以及客户自己的工作区 `workspace/`；`_app/` 整层打隐藏属性（含 `config/`），
  避免客户误动内部文件。
  顶层启动器由 MSVC 现场编译（`/SUBSYSTEM:WINDOWS`：不弹控制台、带图标），把工作目录
  设为 `_app/` 再拉起真正的 exe；构建机没有 MSVC 时自动退回 `.cmd`，功能不受影响。

### 变更

- **工作区不再放在 `config/` 里**：运行期数据（`firmware_manager.db`、`logs/`、`reports/`、
  `backup/`）原先落在 `config/workspace/`，现在默认落在**与 `config/` 平级的
  `workspace/`**（`<settings 所在目录>/../workspace`；配置目录不叫 `config` 时就落在
  配置旁边）。交付目录里由顶层启动器显式指向 `FirmwareManager_v<版本>/workspace/` ——
  客户看得见，整理"随包配置"时也不会被连带删掉。CLI 用 `--workspace` 覆盖，GUI 现在
  同样接受 `--workspace`（与 CLI 同名同义）。
  **升级提示（旧数据不自动搬）**：请把原来的 `config/workspace/`（交付目录里则是
  `_app/config/workspace/`）整个移到新的 `workspace/` 之后再启动 —— 否则工具会从一个
  空工作区开始，设备台账与历史 Job 看着像"没了"，其实还在旧目录里。

### 修复

- **勾选多个产品型号时界面卡顿**（2026-10-29）：第 2 步「产品型号」下拉里每勾一个，
  表格就整表重建一次，且每个型号都要把**整仓 manifest 逐条 `Path.resolve()`** 一遍。
  实测勾满 24 个型号时单次点击 **237 ms**（全在主线程），拆开是四笔账：

  1. `manifest_of_product` 对清单每一条都 `resolve()`（Windows 上一次 0.43 ms），
     勾 24 个型号 = 24 遍全仓，合计 2.6 s。改为 `FirmwareRepository.source_index()`
     建一次「路径 → manifest」索引，守卫同样是 `MANIFESTS.sha256` 的 `(mtime, size)`
     —— 上传固件后仍能立刻看到新版本（有回归用例）。
  2. 同一 (型号, 组件) 在一次刷新里被问三遍（两列版本下拉 + 状态格）。加"一次刷新内
     有效"的备忘，`try/finally` 收口，异常路径也不会把陈旧结果留在字段上。
  3. 勾第 N 个型号会把前 N-1 行推倒重来。改为**只追加新行**（判定见
     `gui/firmware_table_state.can_append_rows`），代价从 O(行数) 降到 O(1)；
     取消勾选 / 换组件 / 已有行的版本变了都仍然整表重建，与原来逐格等价（有对照用例）。

  4. 设备页也跟着选择重画：`_norm` 在 128 台设备的一次重画里被调 15 万次（占 0.15 s），
     整表重建又逐行触发布局与重绘。改为给归一化加 `lru_cache`，并把整表重建包进
     `setUpdatesEnabled(False)`（try/finally 恢复，中途异常也不会让设备页卡死）。

  修完同一操作 **6.9–15.5 ms**（128 台设备在表里时约 25 ms，主要是重画设备页本身）。
  顺带把摘要行的「（N 台）」也加了缓存：原先每次勾选都要解析整份 `hosts.yaml`，
  几十台清单时 21 ms/次。

  **拆分方式**：新增两个**无状态**模块 `gui/firmware_table_state.py`（纯决策函数）与
  `gui/firmware_table_view.py`（只造控件），**没有**再加一个 Mixin —— `docs/复杂度欠账.md`
  已写明那条路走到头了。`gui/refresh.py` 1946 → 1871 行、`RefreshMixin` 仍 51 个方法、
  `catalog.py` 1568 → 1566 行，棘轮表里的数字都往下调（只许缩的方向）。
- **Nuitka 打包后带外冷启动被误判成"通道不可用"**（2026-10-28 现场
  `JOB-20261028T023537-GERRY-PC-001`）：pyghmi 在 **import 期**就会
  `os.listdir` 自己所在的 `pyghmi/ipmi/oem` 目录
  （`oem/lookup.py::load_plugins`），而冻结产物把纯 Python 模块编进 exe、磁盘上没有
  这个包目录 —— `from pyghmi.ipmi.command import Command` 直接抛
  `FileNotFoundError: [WinError 3]`，被 `core/oob_power.py` 记成"pyghmi 也不可用"
  （主控同时没有 ipmitool），预检因此以 `COLD_BOOT_CHANNEL_UNAVAILABLE` 在**刷写前**
  硬阻断。修法：`packaging/FirmwareManager.spec` 的 `datas` 把该目录随包
  （只放一个占位文件，不带 pyghmi 插件源码），两条产线同源读取；
  `tests/test_packaging.py` 加断言钉住它。
- **打包版窗口 / 任务栏图标静默退回 Qt 默认图**：`gui.app_icon.app_icon()` 原先只认 PyInstaller 的
  `sys._MEIPASS`，Nuitka 下退到 `Path(__file__).parent / "resources"` —— 冻结后**主模块**
  的 `__file__` 是 exe 路径，会算到 `_app/resources`，而图标随 `datas` 收在
  `_app/gui/resources`。改为复用随包文档那套"按程序真实位置找随包数据"的候选
  （`gui.presentation._doc_candidates`），并拆出可测的纯函数 `gui.app_icon.app_icon_path()`；
  `tests/test_packaging.py` 同时钉住图标随包的目标目录。
- **打包版任务栏按钮仍是系统默认方块**（2026-10-28，窗口图标那一处已修好之后）：
  窗口图标这一侧实测已经是对的 —— `WM_GETICON` 取回来的就是 `app.ico` 里对应尺寸的那一帧
  （`ICON_BIG`=32x32 帧 475 色 / `ICON_SMALL`=16x16 帧 153 色，与 ICO 内的 473/155 色逐帧对上），
  exe 自身也带 `RT_GROUP_ICON` 七个尺寸、`SHGetFileInfoW` 解析出的文件图标同样正确。剩下的差异只在
  shell 那一侧：本工具是**非 shell 启动** —— 薄启动器用 `CreateProcess` 拉起 `_app/` 里的真 exe、
  启动器当即退出（见 `CLAUDE.md` 打包一节），进程因此没有 shell 派生的 AppUserModelID，
  任务栏按钮的身份只能由那个已经退出的进程推导。修法：新增 `gui/app_icon.py`，把"图标（脸）"
  与"进程身份（身份证）"收在一处，`launch()` 在**建窗之前**显式调用
  `SetCurrentProcessExplicitAppUserModelID`（`pin_taskbar_identity()`）；`tests/test_gui_layout.py` 钉住"身份真的
  设进去了、并且读得回来"。图标找不到时也不再静默退回占位图，会在 stderr 说清缺哪个文件。
- **重新打包会把客户的 `workspace/` 清空**（2026-10-28 实测）：交付目录里**只有工作区不是
  构建产物**，而 `packaging/build_nuitka.py` 的两处逻辑都按"整个目录都是产物"处理 ——
  `_publish()` 用 `shutil.rmtree()` 换掉上一版交付目录，`layer_delivery()` 又把顶层剩下的一切收进
  `_app/`。于是"在现场重新打包一次"= 客户的 DB / 日志 / 报告 / 回滚固件一起没（实测：168 个文件、
  77 MB，连同 `firmware_manager.db` 被埋进 `_app/workspace/`，顶层只留一个空目录）。修法：`_publish()` 先把它
  搬到暂存处、重建后放回（`_carry_workspace_out()`），`layer_delivery()` 把 `workspace/` 与 `_app/` 并列为"必须留在
  顶层"。`tests/test_packaging.py` 加三条断言钉住：重建后台账还在、纯构建机行为不变、分层不动它。
- **「新增厂商 Adapter」对话框在打包产物里必然失败**：它按
  `Path(__file__).parent.parent / "tools"` 找生成器，而冻结后主模块的 `__file__` 是 exe
  路径、`tools/` 也从不随包 —— 用户只能等到 `subprocess` 报"系统找不到指定的文件"。
  现在打开对话框前先解析脚本位置（`_new_vendor_script_path()`），找不到就说明"只在源码
  环境可用"并给出命令行替代（该入口本就从界面隐藏，V1.2）。

## [0.1.0] - 2026-10-27

首个交付版本：Windows / Linux 主控上的板卡固件批量升级（Agentless SSH / SFTP）。

### 新增

- **双入口**：桌面 GUI（PySide6，向导式三步：准备清单 → 准备固件 → 扫描刷写）与
  命令 `fwmanager`（CLI），共用同一套 Firmware Core。
- **设备发现与固件匹配**：识别 RAID / HBA / NIC / PCIe Switch / IB 卡的型号、固件版本
  与健康状态；按 PCI 身份、板卡 ID、控制器模式逐级收窄匹配固件包；认不出的卡
  只读发现、永不刷写。
- **计划即凭据**：`scan → plan → upgrade --plan` 主流程；`plan.yaml` 写明每张卡
  刷不刷、刷到哪个版本、生效方式与重启要求。
- **升级前预检查**（14 项）：身份 / 固件哈希 / 厂商工具 / 冷启动通道 / 计划一致性 /
  设备锁 / 磁盘空间等；硬阻断一律拦下，阵列降级只告警。
- **完整升级链路**：硬件现场快照与当前固件转储备份 → 上传前后双重 SHA256 校验 →
  刷写 → 刷后重新发现并比对真实版本 → 出报告。
- **组件化升级**：固件主体与 CPLD 可分别升级，也可同升（先 CPLD、再固件，最后一次激活）。
- **重启策略**：声明「断电冷启动」的卡由主控带外下发一次 `chassis power cycle`
  （pyghmi 优先，ipmitool / 被控机 KCS 兜底）；声明「AC 完全掉电」的卡平台不下发命令，
  等现场拔电再上电。
- **审计产物**：每个 Job 产出 JSON / CSV / HTML 三份报告与全链路日志；日志与界面
  按产品表的脱敏规则统一清洗厂商名。
- **主机清单 Excel 通道**：清单模板导入 / 导出（openpyxl 随包交付，无需用户另装）。
- **设备锁与断点恢复**：跨主控互斥的设备锁；`job recover` 重读真实版本、逐 Task 判定，
  缺省只报告，`--apply` 才落库。
- **批量能力预检**：按主控实测配置给出单次并发上限与分批建议。
- **Windows 打包**：PyInstaller 单目录构建，产物带版本号
  （`dist/FirmwareManager_v0.1.0/FirmwareManager_v0.1.0.exe`），随包分发配置模板、
  示例固件仓库、《快速上手》与《用户手册》。

### 安全

- 目标机 Agentless，仅使用 SSH / SFTP；凭据不出现在日志、报告与命令行回显中。
- Manifest 是纯数据，携带任何命令字面量都会被拒绝加载 —— 消除「一份 YAML 即可在
  目标机执行任意命令」的注入面。
- 硬阻断错误码不可被 `--force` 覆盖；`--force` 必须同时给出原因并留痕。
- `settings.yaml` 中的安全护栏开关（跳过哈希、强制放行等）出现即 fail-fast。

### 已知限制

- 只做板卡级固件；不管理 BIOS / BMC 固件，也不修改 BIOS 与启动项。
- 目标机必须是 Linux；主控可为 Windows 或 Linux。
- 不提供 Web 界面与分布式 Worker；一个主控进程管理本地发起的 Job。
- 支持范围以 `config/products.yaml` + 固件仓库为唯一权威；仓库里没有固件包的型号
  不会出现在可刷列表里。
- `mypy` 严格类型门禁仍有欠账（见 `docs/类型欠账.md`），不影响运行。
