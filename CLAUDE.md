# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 这是什么

服务器硬件（RAID / HBA / NIC / PCIe Switch / IB 卡）**批量固件升级平台**。
Agentless：主控通过 SSH/SFTP 直连目标机，用厂商 CLI（`storcli64` / `ps3cli` / `sxecli` /
`shcacli`）刷写。"支持哪些型号"以 `config/products.yaml` 为唯一权威。

产品行为契约（**PRD**，中文，约 13 万字符）位于仓库上一级：`../固件升级工具方案书.md`。
代码注释里的 `§14`、`§10.3`、`§19.1` 等编号全部指向该文档的章节。**改行为前先读对应章节** ——
这是本仓库最重要的约定，绝大多数"看起来多余"的护栏都能在 PRD 里找到事故依据。

## 常用命令

全部在 `FirmwareManager/` 目录下执行。仓库内已有 `.venv`（注意：系统 `python` 是 3.14，
项目要求 `>=3.10` 且 mypy 目标 3.10，优先用 `.venv`）。

```bash
pip install -e '.[dev]'                 # 开发安装

pytest                                  # 全量测试（testpaths=tests，addopts 见 pyproject）
pytest tests/test_fsm.py                # 单文件
pytest tests/test_fsm.py::test_xxx      # 单用例
pytest -m failure_scenario              # 按 marker 筛选：failure_scenario / fsm / property
pytest --cov=firmware_manager           # 覆盖率门禁（fail_under=80）；需先装 pytest-cov，见下方说明

ruff check . && ruff format --check .   # lint，line-length=100
mypy firmware_manager gui               # 严格模式（当前 1281 条欠账，见 docs/类型欠账.md）

fwmanager --help                        # CLI 入口
python -m gui.main                      # GUI 入口（等价 fwmanager-gui）
```

GUI 与 CLI 是**两个平级入口**，不是主从关系。现场工程师只用 GUI（见 `快速上手_GUI.md`；
命令行用户见 `快速上手_CLI.md`；界面「快速上手」按钮只打开 GUI 那份）。

> **覆盖率门禁的真实前提**：`fail_under=80` 配在 `pyproject.toml` 的 `[tool.coverage.report]`，
> 但这条门禁**需要先安装 `pytest-cov`**（已在 dev extra 声明，`pip install -e '.[dev]'` 会带上）。
> 缺插件时 pytest 把 `--cov=...` 当未知参数，直接报 `unrecognized arguments: --cov=...`，
> **`fail_under` 根本不参与判定** —— 门禁"看起来有、实际不可执行"。
> 先自检：`python scripts/check_coverage_gate.py`（缺插件时打印修复命令并以非零码退出）；
> 装上后再跑 `pytest --cov=firmware_manager --cov-report=term-missing`。
> **当前 `FirmwareManager/.venv`（2026-10-22 实测）未安装 `pytest-cov`**（离线安装失败），门禁尚未真正生效；
> CI 可置 `FM_ENFORCE_COVERAGE_GATE=1`，让 `tests/test_coverage_gate.py` 在缺插件时硬失败。

### 打包

两条产线，产物目录分开、可并存：

```bash
pyinstaller packaging/FirmwareManager.spec   # dist/FirmwareManager_v<版本>/        —— 字节码，可被反编译还原
python packaging/build_nuitka.py             # dist_nuitka/FirmwareManager_v<版本>/   —— 机器码，不暴露源码
```

**要交给客户、且不想暴露源码时用 Nuitka。** PyInstaller 的产物是把模块编译成字节码后
装进 PYZ 归档（`pyinstxtractor` 解出来再配反编译器就能还原大部分逻辑），而且
PyInstaller 6 已经**移除**了字节码加密 —— spec 里的 `block_cipher` 传非空值会直接抛
`RemovedCipherFeatureError`，那条路已经不存在。Nuitka 把 Python 编成 C 再编成机器码，
产物里没有可反编译的字节码归档。代价：构建机必须有 C 编译器（MSVC / MinGW），
首次构建明显更慢（随包依赖多，十分钟起步）。

**随包清单只有一份。** `build_nuitka.py` 不自己维护文件清单，它用 `ast` 执行 spec 的
纯数据部分读 `APP_NAME` / `APP_VERSION` / `datas`。**要加随包文件就只改 spec**；
`tests/test_packaging.py` 的 `test_nuitka_*` 两条断言钉住"两边一致"，别在这里抄第二份。

**交付物是图形界面，随包文档只有 GUI 两份**（2026-10-30 用户口径）：`快速上手_GUI.md` +
`.html` 与 `docs/GUI用户手册.html`。CLI 指南（`快速上手_CLI.*`）与通用《用户手册》
**刻意不随包**，顶层 `README.md` 也必须只讲界面 —— `tests/test_packaging.py` 的正负向
断言一起钉住这一点（CLI 指南与通用手册仍留在仓库里，只是不进交付物）。

两条产线的**数据落点不同，但运行期代码不用改**：

| 产线 | 数据落点 | exe 在哪 |
| --- | --- | --- |
| PyInstaller | `datas` 全收进 `_internal/` | 与 `_internal/` 同级 |
| Nuitka | 全部收进 `_app/`（整层打隐藏属性） | `_app/` 里，与 DLL 同级；顶层只放编译出来的启动器 exe |

`gui/presentation.py::_project_roots()` 靠 `Path(__file__).resolve().parents[1]` 找
`config/` / `inventory/` / `firmware/` —— 两种布局下这个值都正好是数据根，
所以不必为打包器分叉路径逻辑（Nuitka 下 `__file__` 是 `<dist>/gui/presentation.py`）。

**Nuitka 的产物目录是扁平的 —— exe 抬不到"内部文件"之上，所以反过来把内部沉下去。**
Windows 加载器只搜 exe 所在目录 / System32 / PATH，而 `qt6core.dll`、`pyside6.abi3.dll`
等只存在于交付目录里（实测：把 exe 单独上移一级，PySide6 直接加载不到，程序起不来）；
`config/`、`firmware/` 也必须与 exe 同级 —— `_project_roots()` 的第二个根就是 exe
所在目录。Nuitka 也没有分层的选项（只有 `--onefile`，它自解压到 `%TEMP%`；而本工具的
`products.yaml` 这类需要人工编辑的配置必须落在交付目录，不能进临时目录）。
所以 `build_nuitka.py` 构建完成后自己走**薄启动器分层**：

    FirmwareManager_v<版本>/            交付目录：客户只看这一层
        FirmwareManager_v<版本>.exe     薄启动器：编译出的原生 exe（无控制台、带图标）
        README.md / CHANGELOG.md        spec 的 TOP_LEVEL_DOCS（两条产线共用这一份清单）
        workspace/                      客户的工作区：DB / logs / reports / 回滚固件（顶层可见）
        _app/                           真正的程序（整层隐藏）：exe + DLL + config/ + firmware/

程序整体平移，内部相对位置一点没变（Qt 插件路径、DLL 搜索、`_project_roots()` 全照旧）。
**唯一的例外是工作区**：`config/` 装的是随包模板、整个 `_app/` 每次重建都被换掉，而工作区
里是客户的 DB / 日志 / 回滚固件（不可再生），所以启动器显式传 `--workspace` 把它钉在顶层；
`paths.default_workspace_root()` 的默认规则也保证它**绝不在 `config/` 里**（见
`docs/用户手册.md` 第 9 章）。`_app/` 整层（连同里面的 `config/`）打隐藏属性：客户在资源
管理器里默认看不到，也就不会去翻、不会误删；隐藏属性不参与路径解析，工作区 / 报告仍可从界面
「打开工作区目录 / 打开报告目录」按钮直接打开（按钮是按路径打开的）。

顶层那个启动器是**编译出来的原生 exe**，不是 `.cmd`：`build_launcher()` 用 MSVC 现场编译
`launcher_c_source()` 生成的约 30 行 C（`/SUBSYSTEM:WINDOWS` ⇒ 不弹控制台、可带图标），
它把工作目录设成 `_app/` 再拉起真正的 exe —— 与"直接双击 exe"完全一致。构建机找不到 MSVC 时
自动退回写一个 `.cmd`（功能相同，只是会闪一下黑框）：启动器是锦上添花的入口，
不该成为构建的硬前提。

要往交付目录顶层再加一份文件，改 spec 的 `TOP_LEVEL_DOCS` 即可，两条产线一起生效。

产物名**带版本号**，版本取自 `firmware_manager/__init__.py` 的 `__version__`
（与界面「关于」、`plan.yaml` 的 `generator` 同源）。升版本号即可改产物名，
**不要手改 spec 里的字串**；`README.md` / `CHANGELOG.md` 随包分发到 exe 同级，
发版时在 CHANGELOG 顶部补一条。

`packaging/FirmwareManager.spec` 与 `packaging/build_nuitka.py` 都是**源文件**
（构建参数、依赖覆盖与随包清单都需评审），`.gitignore` 专门开了例外保留 spec。

## 架构

分层是硬边界：`gui/` 与 `firmware_manager/cli/` 只做交互与展示，**业务逻辑一律在 Core**。

```
gui/ ──┐
       ├──→ firmware_manager/core/   （编排：planner → executor → report）
cli/ ──┘            │
                    ├──→ adapters/      （厂商命令与解析，唯一归属地）
                    ├──→ transport/     （SSH / SFTP / 设备锁 / 存活探测）
                    └──→ database/ logstore/ inventory/ firmware_repo/
```

### 四条必须先理解的设计决定

**1. Manifest 是纯数据，Adapter 才是代码（§9 D1）。**
`firmware/**/manifest.yaml` 只声明"哪些卡、升到哪个版本、镜像在哪、哈希多少"。
任何命令字面量（`command` / `script` / `shell` / `args`）出现在 Manifest 里 → **拒绝加载**。
理由：消除"一份 YAML 即可在目标机执行任意命令"的注入面。所以命令模板要改，改
`firmware_manager/adapters/<vendor>/`，不是改 YAML。

唯一的例外是 `config/products.yaml` 的 `upgrade_command`（人工编辑的产品表）。
它进 Adapter 前要过三道自证（可执行名必须是本 Adapter 的工具候选、占位符只能
`{c_index}` / `{remote_fw}`、必须含 `{remote_fw}`），见 `adapters/base.py:_flash_override`。
被拒绝时**不能静默退回内置模板** —— 必须经 `flash_command_rejected()` 告警。

**2. `FLASH_BOUNDARY` 是"是否已触碰设备"的唯一分界（§14 约束 1/5）。**
越过它（flash 命令已下发）之后的失败才算改动过设备。此前的失败一律
`ABORTED`/`BLOCKED` —— 设备没被写过，**绝不能为了"恢复"再刷它一次**。

状态机是**表驱动**的（`TASK_FSM_TRANSITIONS`），非法转移直接抛 `IllegalStateTransition`。
新增状态必须同时补失败出边，`test_fsm.py` 会全转移扫描。

**3. 路径键一律 `host_id` + `device_id`，绝不用 `c0/c1`（§12 R25 / §19.1）。**
逻辑索引每次执行都可能漂移。所有键进路径拼接前过 `identity.assert_path_safe`，
IP 或 `c0` 会直接抛错而不是静默生成串设备的目录。
`paths.py:Layout` 是主控侧路径的**唯一权威**；远端路径同样由 Layout 生成白名单根
（`remote_work_dir()`），不接受 Manifest 来的自由路径。

### 执行链路

`core/orchestrator.py` 是 Job 级的中立编排（CLI 与 GUI 共用同一实现，防止两份漂移）。
它只做装配（`prepare_job`）→ 推进（`JobOrchestrator.run`）→ 收尾（`finalize_job`，
含守恒校验与报告产出）；**不解析命令行、不 `click.echo`、不 `SystemExit`、不弹确认框**。

调度策略（`core/executor/scheduler.py`）：**主机并行、单主机内设备串行**，
主机内顺序严格按计划期算好的 `order_hint`（执行期不重算，否则与落盘计划漂移），
高风险设备（承载启动盘的控制器）强制排最后。`CANCELLED` 只在 Task 边界生效 ——
越界后的 flash 不可中断。

长任务走**提交-轮询**模型（§15.3），禁止阻塞读、禁止在 Adapter 内部重试
（重试次数上限的唯一归属是 Core）。超时先做设备侧真相确认，绝不自动重刷。

多主机并行写 `TaskEvent` 依赖 SQLite WAL + `busy_timeout`，否则会 `database is locked`。

### 配置与数据

| 文件 | 作用 | 谁维护 |
| --- | --- | --- |
| `config/settings.yaml` | 超时 / 并发 / 保留 / 阈值；默认值在 `constants.py`，此处只做覆盖 | 运维 |
| `config/products.yaml` | 已知产品型号表（GUI 下拉、`firmware_dir`、`upgrade_command`） | **仅人工编辑，GUI 无编辑入口** |
| `inventory/hosts.yaml` | 主机清单（可走 Excel 导入导出） | 现场 |
| `firmware/**/manifest.yaml` | 固件包声明 | 人工 + `tools/new_vendor.py` 生成 |
| `workspace/` | 运行期工作区：DB / logs / reports / plan.yaml（与 `config/` **平级**，不在它里面） | 工具自动 |

`settings.yaml` 里有**禁止出现的键**（`disable_wal` / `skip_sha256` / `force_hard_blocks` /
`allow_downgrade` / `yes_all_reboot` …），出现即 fail-fast —— 防止用配置关掉安全护栏。

`config/products.yaml` 的**表内相对顺序有语义**：同 PCI ID / 同型号名的行靠先后定首个
命中（Linkdata RAID 四款共用 `1ff2:30a2`，`3260-10i` 必须排最前）。新增行追加到组末尾，
同 PCI ID 兜底组必须插在簇内首位。

### 固件仓库

`firmware/` 只认 `manifest.yaml`（`rglob` 全量扫描）——散落的 `.bin` 没有对应 manifest
就等于不存在，**这是最容易被误判成"工具坏了"的情况**。

四层路径：`<设备类型>/<厂商>/<型号>/<版本>/`，各层全小写；版本层与 `target_version`
**逐字一致**（含前导零）。镜像文件**必须与目标 manifest 同目录**（不允许 `..` 上跳、
不允许绝对路径）。

**任何 manifest 增删改后必须重新生成清单，否则整仓拒绝加载：**

```bash
python scripts/build_manifest_index.py            # 默认扫 ./firmware，写完顺带 integrity_check
```

路径必须写成相对仓库根且**不带 `./` 前缀**，带 `./` 会被判"未登记"。

> 当前 `firmware/` 里装的是**占位固件包**（内容是 `SAMPLE PLACEHOLDER - DO NOT FLASH`），
> 只用于演示结构。真实固件走制品库，`.gitignore` 有意排除了 `*.bin` 与 `MANIFESTS.sha256`。

### 适配器扩展

`ADAPTER_REGISTRY` 靠 `@register_adapter` 在**模块导入时**注册。取用必须走 `get_adapter()`，
它内部先调 `ensure_adapters_loaded()` —— 直接读 `ADAPTER_REGISTRY` 会拿到只有部分 Adapter 的
假阴性（典型症状：plan 阶段的覆盖率统计失真）。

已有实现的工具家族（`firmware_manager/adapters/families.py` 的 `FAMILIES`）：
`storcli64`（RAID / HBA）、`ps3cli`（RAID / HBA / Switch）、`sxecli`（NIC）、
`shcacli`（IB）。**每个 Adapter 恰好驱动一个工具**
（`DeviceAdapter.tool_binary`），不变量由 `tests/test_tool_authority.py` 钉住。

解析不出实现的设备（该型号的 `tool` 还没写解析器）恒为 `UNSUPPORTED`：**只读发现，永不刷写**。
Manifest 声明了能力而 Adapter 无实现属**契约违约**，抛 `ManifestSchemaError`（fail-fast）。

新建厂商骨架：`python tools/new_vendor.py new-vendor --vendor X --product Y --tool Z --type raid`。

## 测试约定

`tests/` 共 30+ 模块。三个自定义 marker（`-m` 可筛）承载 PRD 的验证要求：

- `failure_scenario` —— §28 故障场景，**必须绑定 §19.3 错误码**
- `fsm` —— §14 全转移 / 非法转移拒绝
- `property` —— hypothesis 属性测试（`version_compare` 等）

Adapter 的返回契约（§9 硬约束 6）：除标注 `bool`/`str` 的方法外**一律返回
`AdapterResult`**，禁止抛裸异常、禁止自由格式元组，`error_code` 必须取自
`constants.ErrorCode` 字典。**Adapter 是错误码的唯一生产者**，Core 只做转译与补注，
不得替换成"更贴切"的码。

真实 SSH 交互不可能在单测里跑，所以 Core 的故障注入测试全部通过覆写
`adapters/mock.py:MockAdapter` 的方法实现 —— 它同时是接口的实现契约。

## 已知注意事项

- **类型门禁当前是红的**（1281 条 / 54 个模块，2026-10-22 复测）：**不要**为了让门禁变绿去整体 `ignore_errors` 豁免模块 —— 2026-10-12 实测这条门禁抓到过真 bug（`core/state/recovery.py::_rediscover` 用了根本不存在的 `result.devices`，而它长期是死代码所以从没被触发）。欠账清单与燃尽顺序见 `docs/类型欠账.md`。
- **`self.x = None` 必须带注解**：不注解时 mypy 把该字段推成 `None`，此后每一处 `if self.x is not None` 都判"不可达"，**函数体不再被检查**。给 `MainWindow` 的 `_ctx` / `_inventory_path` / `_worker` 补上注解后，`unreachable` 从 48 降到 16，同时暴露出 3 条原本被掩盖的真错误。**unreachable 变少不等于问题变少。**
- **接线或删除死代码之前，先假定它是错的**：`recovery.py` 因为整份实现没有调用者，里面的错既没被触发、复核时也容易漏；接进 CLI 后 `_rediscover` 立刻是崩溃恢复 happy path 上的第一颗雷（2026-10-12 已修，另加 6 条回归用例）。
- 仓库根曾散落 `_t_*.py`、`_hits*.txt` 等调试残留（2026-09-30 已清理干净）；
  pytest 只收 `tests/`，调试脚本放到 `_scratch/`（该目录不入仓、不参与测试）。
  **不要把临时脚本当基线改**，也不要在测试里依赖它们。
- `_fixture/` 是开发期临时夹具（`conftest.py` 明确写了它会随开发结束删除）。
  测试套件必须自足 —— 尤其**不要拿 `_fixture/fwrepo` 当靶子**：那份仓库的
  `MANIFESTS.sha256` 是历史产物，已与仓库内容脱节。
- `gui/main.py` 单文件 5200+ 行（另有 `gui/wizard.py` / `gui/build.py` / `gui/refresh.py`
  等已拆出的子模块），是本仓最大的文件；改动 GUI 时留心这是超长文件，
  新逻辑优先落到 `core/` 或继续拆 `gui/` 子模块。
- 顶层 CLI 兜底**故意不打印 traceback**：栈里可能夹带凭据与内部路径（§19.1 凭据零泄漏）。
- `logstore/redact.py` 负责日志脱敏，`constants` 里有 `FORCEABLE_ERROR_CODES` ——
  硬阻断永不可被 `--force` 覆盖（约束 7），`--force` 必须同时给 `--reason` 并留痕。
