# 实现计划：CPLD 包入库入口 + products.yaml 的 cpld_upgrade_command 接通

- 日期：2026-10-16
- 状态：**已实现（2026-10-16），全量回归通过**
- 父计划：`2026-10-15-component-upgrade-cpld-firmware.md`（T5 / T7 未完全落地）、
  `2026-10-15-component-pair-upgrade-plan.md`（运行期组件同升，已交付）
- 需求来源（用户原话，2026-10-16）：
  1. 「把 `cpld_upgrade_command` 接通」；
  2. 「『上传固件』加上 CPLD 选择，并自动更新所相关的文件」。

## Aegis Visibility

本切片的两处压力决定了它值得一份计划：其一，`products.yaml` 是**持久化配置表**，
新增可读可写的键属于 source-of-truth 表面；其二，「上传固件」写出的 `manifest.yaml`
决定匹配/计划/执行到底刷的是固件还是 CPLD —— 组件标错就是本仓最不可接受的静默错刷。
上一轮只做了运行期选择，入库这一环缺入口：CPLD 包**无法从界面/CLI 产生**。

## 1. 现状（基线，已逐行核对）

| 事实 | 证据 |
| --- | --- |
| 运行期组件选择/匹配/执行/校验全部已实现且一致 | `constants.Component`、`matcher`、`planner`、`runner`、`verify` |
| `FirmwareDraft` **没有** `component` 字段 → GUI 上传的 manifest 恒为缺省 firmware | `firmware_repo/publisher.py:64-125`、`_build_manifest` 的 payload 无该键 |
| 全仓 4 个 `publish()` 调用点都不带组件 | `gui/wizard.py:561`、`gui/main.py:3765`、`tools/new_vendor.py:885`、`tools/easy.py:384` |
| `ProductModel.cpld_upgrade_command` 字段存在，但 YAML **读也不读、写也不写、也不校验** | `catalog.py:461`（定义） vs `1137`（只读 upgrade_command）、`784`（只写 upgrade_command）、`515-527`（只校验 upgrade_command） |
| 消费端已就绪：产品行 → `AdapterContext.cpld_flash_command` → `_flash_override(component=CPLD)` | `runner.py:2465`、`adapters/base.py:130-149,779-831` |
| `publish` 的「保留既有字段」白名单不含 component → 手写的 CPLD 包被重传会降级 | `publisher.py:700` |

## 2. 目标与验收

| 项 | 目标 | 验收证据 |
| --- | --- | --- |
| R1 | `products.yaml` 能填 `cpld_upgrade_command`，**读得出、校验得住、存得回** | `load_catalog` → 字段非空；非法值按 bad-row 记 problem；`save_catalog` 后 key 仍在 |
| R2 | 固化可行值：所有"Adapter 声明支持 CPLD"的产品行都带上与内置模板**逐字一致**的命令 | `config/products.yaml` 中出现对应行；`load_catalog` 逐行解析无 problem |
| R3 | 「上传固件」对话框能选组件（固件 / CPLD），选择**落进 manifest 的 `component`** | GUI 子进程回归读到 `component: cpld` |
| R4 | 组件选择**不降级既有包**：不带组件调用方（tools / 测试）重传 CPLD 包仍是 CPLD | `publish(component=None)` 保留磁盘组件；显式 `FIRMWARE` 才降级且给出 warning |
| R5 | 不支持 CPLD 的型号**不能被上传成 CPLD 包** | 对话框禁用该选项 + 接受前兜底拒绝 |
| R6 | 相关文档同步 | 用户手册 / 快速上手 / PRD §10.2 / 父计划状态 |

## 3. 兼容边界（不得破坏）

1. **新建的固件包逐字不变**：`component` 只有 CPLD 才落盘（firmware 是 Schema 缺省）。
2. 旧 `manifest.yaml` / 旧 `plan.yaml` 读取路径一字不动。
3. `FirmwareDraft.component` 缺省 `None` = 不声明；既有调用方（tools、测试）行为逐字不变。
4. §9 D1 不破：命令仍在 Adapter / `products.yaml`，manifest 里不出现命令。
5. 未配置 `cpld_upgrade_command` 时退回 Adapter 内置模板（既有行为不变）。
6. `products.yaml` 的行序与分组、`enabled`、`display_vendor` 三态 round-trip 不变。

## 4. Change Necessity

- 仅靠文档或手改 YAML 无法替代：`component` 必须是**入库数据字段**，否则 GUI 产不出
  `component: cpld` 的包（`_versions_for` 按组件过滤 → CPLD 列恒为空）。
- `cpld_upgrade_command` 不接通 loader/serializer，现场在 `products.yaml` 里怎么填都不生效
  （静默忽略，最坏的一类失败）。
- 最小代码边界：`catalog.py`（字段读写校验）+ `firmware_repo/publisher.py`（草稿字段与
  manifest 组装、PackageInfo 带组件）+ `gui/wizard.py` / `gui/main.py`（两个入库表单）。

## 5. Ripple Signal Triage

- **触发**：持久化配置 schema（`products.yaml`）、生产者/消费者（`catalog` ↔
  `runner.``AdapterContext`）、跨模块契约（`FirmwareDraft` → `manifest.component`）。
- **唯一权威**：`ProductModel`（表）/ `FirmwareManifest.component`（包）/ 组件选择只在 GUI 表单。
- **不新增第二拥有者**：不新加"组件来源"字段，不新增 adapter；内置模板仍是"表未给"时的兜底。
- **下游**：`describe_packages` 新增 `component` → 上传表单与「修改已有固件」预填。

## 6. TDD Route

- mode: `off`（本会话 Aegis TDD 模式）
- decision: `skipped`
- authority: 用户/项目未要求 strict TDD
- 测试姿态：每片补聚焦回归，收尾跑全量 `pytest` + `ruff`

## 7. 任务

### T1 `catalog.py`：接通 `cpld_upgrade_command`
- `normalize_upgrade_command(raw, *, field="upgrade_command")`：错误文案带字段名。
- 抽出 `_normalize_command_field(product, name, *, tool)`，`__post_init__` 对两个字段各跑一遍
  （归一 + 可执行名 == tool）。
- `load_catalog` 读该键；`to_payload` 写回；`_CATALOG_HEADER` 增补说明。

### T2 `config/products.yaml`
- 用 `save_catalog` 规范化重写：对每一行"Adapter 声明支持 CPLD"的产品，
  写入其 Adapter 的 `_CMD_FLASH_CPLD` 原文（= 内置模板），并同步新表头。
- 先写临时文件 diff 复核"只多了 cpld 行 + 表头两行"，再落到正式文件。

### T3 `publisher.py`：草稿与 manifest 组件
- `FirmwareDraft.component: Component | None = None`（三态，见兼容边界 3）。
- `_build_manifest`：CPLD 才写 `component`；`None` 沿用磁盘值；显式 `FIRMWARE` 降级时给 warning。
- `_render_manifest`：CPLD 包的说明头写「CPLD 清单」。
- `PackageInfo.component` + `describe_packages` 带上它。

### T4 `gui/wizard.py`：上传对话框加「升级组件」
- 组件下拉（固件 / CPLD），~~缺省跟随第 2 步选择~~ **缺省恒为「固件」（2026-10-19 改，用户口径）**；不支持 CPLD 时禁用并给原因，接受前兜底拒绝。
- 版本行标签与占位符随组件切换；摘要里写明将写 `component`。
- "从上一版继承生效方式/风险"按**同组件**过滤（顺带修掉跨组件继承的隐患）。
- 入库后把版本写进对应的 `_selected_versions` / `_selected_versions_cpld`。

### T5 `gui/main.py`：「修改已有固件」表单同源
- 表单加组件下拉，编辑时按 `PackageInfo.component` 预填；`FirmwareDraft(component=…)`。
- `_publish_draft` 日志按组件措辞。

### T6 `gui/refresh.py`
- 「没有已入库的 XX 包」提示补一句：上传时把「升级组件」也选成 XX。

### T7 测试
- `tests/test_product_catalog.py`：cpld_upgrade_command 往返 + 与 upgrade_command 同权的拒绝。
- `tests/test_cpld_package_component.py`（新，非 GUI）：三态落盘 / 沿用 / 降级 + warning。
- `tests/test_gui_cpld_upload.py`（新，无头 Qt 子进程）：下拉存在与缺省、选 CPLD 后 manifest 带组件、
  选中记录进 CPLD 版本表。

### T8 文档同步
- `docs/用户手册.md`（+ 重建 `用户手册.html`）、`快速上手_GUI.md`（+ 重建两份 html）、
  `docs/用户手册_全面版.md`（+ 其 html，若可复现构建）、`../固件升级工具方案书.md` §10.2、
  父计划状态行。

## 8. 验证

```bash
.venv/Scripts/python.exe -m pytest tests/ -q
.venv/Scripts/python.exe -m ruff check .
```

## 9. 风险

- `products.yaml` 是人工维护表，整表重写可能带来非预期格式漂移 → 先 diff 再落盘。
- GUI 无头测试依赖 PySide6 与 offscreen 平台；沿用既有子进程夹具的 skip 口径。
- CPLD 版本号形如 `V18`：`parse_version` 认字母数字 token，**可解析**，不构成入库阻塞。

## 10. 保留 / 退休

- 保留：Adapter 内置 `_CMD_FLASH_CPLD`（表未给时的兜底）、`component` 缺省 firmware。
- 退休：无。本次不删任何既有路径。
- 待办（不在本次）：同一次执行里 CPLD + 固件一次激活已由父计划覆盖；本次只涉及入库。

## 11. 执行结果（2026-10-16）

| 验收 | 落地 | 证据 |
| --- | --- | --- |
| R1 `cpld_upgrade_command` 读得出 / 校验得住 / 存得回 | `catalog.py`：`_normalize_command_field` 为唯一 owner（与 `upgrade_command` 共用）；`load_catalog` / `to_payload` / `_CATALOG_HEADER` | `tests/test_product_catalog.py` 新增 3 例（往返 / 空键不落盘 / 坏行点名拒收） |
| R2 表内声明 CPLD 的行填齐 | 26 行（Linkdata HBA×10、Linkdata RAID×4、Stars HBA×2、Stars Switch×8、ZKTL RAID×2），值与各自 Adapter 的 `_CMD_FLASH_CPLD` **逐字相同** | 校验脚本逐行比对 `p.cpld_upgrade_command == adapter._CMD_FLASH_CPLD`，0 不匹配；`load_catalog` 37 行 0 problem |
| R3 「上传固件」能选组件 | `gui/wizard.py`：`升级组件*` 下拉（缺省恒为「固件」，2026-10-19 改）+ 能力置灰 + 「固件版本/CPLD 版本」标签与占位符随组件切换 | `tests/test_gui_cpld_upload.py` |
| R4 选择落进 `manifest.component` | `FirmwareDraft.component` 三态 + `_build_manifest` / `_render_manifest`（说明头改「CPLD 清单」） | `tests/test_cpld_package_component.py` 4 例 |
| R5 未声明 CPLD 的型号不可入库成 CPLD | 判据同计划期（Adapter `SUPPORTED_COMPONENTS`）：选项置灰 + 换产品后自动退回固件 + accept 处兜底 | `test_gui_cpld_upload.py::test_cpld_is_gated_by_the_adapter` |
| R6 版本按组件归位 | `_selected_versions_cpld` / `_selected_versions`、`by_dir` 按 `(dir, component)` 分桶、继承只认同组件、`_versions_for(product, component)`；`refresh.py` 提示补「把『升级组件』也选成 XX」 | 同上 + `test_gui_cpld_upload.py::test_cpld_choice_lands_in_the_cpld_version_column` |

文档同步：`docs/用户手册.md`（+ `用户手册.html` 重建）、`快速上手_GUI.md`（+ GUI/CLI 两份 html 重建）、
`docs/用户手册_全面版.md`、父计划状态行。

### 11.1 本次不留的技术债 / 已知缺口（诚实记录）

- `docs/用户手册_全面版.html` **无生成脚本**（`docs/` 下只有 `_build_manual.py` / `_build_quickstart.py`），
  只改了 `.md`，html 未重建。
- `docs/用户手册_全面版.md` 的 ASCII 界面草图（约 L975）曾滞后两个特性（缺「生效方式」列），
  本次补齐了列清单与「升级组件」说明，**草图刻意未改**（对齐风险大于收益）。
- `gui/theme.py:369` 的 `UP037`（引号类型注解）是**既有**欠账（该文件本次未改），
  因此全量 `ruff check .` 仍会报这 1 条。
- `products.yaml` 整表重写会带来与本次无关的格式漂移（分组标题 `IB card`→`IB`、`notes` 折行），
  故改为**定点插入**：只加 5 行表头注释 + 26 行 `cpld_upgrade_command`，**0 删除**。
- 仓库工作树上 `config/products.yaml` 在本切片之前就已有未提交改动（185/131 行量级），
  本次的增量是其中的纯追加部分。
