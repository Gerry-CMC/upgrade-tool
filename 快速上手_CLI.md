# 快速上手 · CLI 命令行

> 写给**要用命令行 / 接自动化流水线**的工程师：照着做就能从 0 跑通一次刷写。
>
> **本文件只有操作步骤**（敲哪条命令、看哪个输出）。
> 某个功能为什么这么设计、出错后怎么定位，看 `docs/用户手册.html`（本手册是唯一权威）。
> 图形界面用法看另一份：《快速上手 · GUI》（`快速上手_GUI.html`）。

---

## 开工前

三样东西必须先有，缺一样都跑不通：

| 东西 | 是什么 | 在哪儿 |
| --- | --- | --- |
| **主机清单** | 要刷哪些机器、怎么登录 | `inventory/hosts.yaml` |
| **固件仓库** | 固件镜像 + `manifest.yaml` + `MANIFESTS.sha256` | `firmware/<类型>/<厂商>/<型号>/<版本>/` |
| **主控工具库** | 厂商 CLI（`storcli64` / `ps3cli` / `sxecli` / `shcacli`） | `firmware/tools/` |

```bash
# 环境自检：能看到 7 条命令就说明装好了
fwmanager --help
fwmanager --version

# 仓库 / 清单 / 环境一次体检（不连服务器）
python tools/easy.py doctor
```

> 📌 **所有命令都在项目根目录下执行**（能看到 `config/` 的地方）——
> `--settings` 的默认值是相对路径 `config/settings.yaml`。

---

## 公共参数与约定

| 参数 | 说明 |
| --- | --- |
| `--settings FILE` | 统一配置文件，默认 `config/settings.yaml` |
| `--workspace DIR` | 产物根目录，默认 `<settings 所在目录>/../workspace`（与 `config/` 平级，不在它里面） |
| `--format [text\|json]` | 输出格式；`json` 给自动化流水线消费 |
| `--hosts ID1,ID2` | 本次只处理这几台主机 |
| `--host-file FILE` | 从文件读主机列表（每行一个 ID，`#` 开头是注释） |

> ⚠️ `--hosts` 与 `--host-file` **互斥**。写了清单里不存在的 ID 会**直接报错**，不会静默忽略。
>
> ⚠️ `--workspace` / `--settings` 挂在 `job` **组**上，必须写在子命令**之前**：
> `fwmanager job --workspace ./workspace show JOB-2026...`

**退出码**

| 码 | 含义 | 码 | 含义 |
| --- | --- | --- | --- |
| `0` | 成功 | `3` | 报告计数不守恒（`report`，缺陷请反馈） |
| `1` | 通用失败 | `4` | 计划覆盖率低于阈值（`plan`） |
| `2` | 参数误用 | `5` | 有设备需人工介入（`report` / `upgrade`） |
| `130` | 被 Ctrl+C 中断 | | |

**"点名口径"与"匹配口径"**：`plan` / `upgrade` / `scan` / `distribute` 都支持
`--product`（+ `--product-version`）点名要刷的型号与版本 —— 这与界面第 2 步完全一致；
**不给 `--product`** 时走"按硬件身份匹配"（适合脚本 / CI 全量跑）。

---

## 标准五步

```bash
# 第 0 步：环境自检（不连服务器）
fwmanager --help
fwmanager plan -i inventory/hosts.yaml --firmware firmware --format json

# 第 1 步：发现设备（只读）
fwmanager scan -i inventory/hosts.yaml

# 第 2 步：生成计划
fwmanager plan -i inventory/hosts.yaml --firmware firmware -o plan.yaml

# 第 3 步：空跑演练（只读，不碰硬件 —— 第一次一定要跑）
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware --dry-run

# 第 4 步：正式升级（另开一个窗口看进度）
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware --yes
fwmanager job show <JOB-ID> --follow

# 第 5 步：出报告（默认三份全出：json / csv / html）
fwmanager report --job <JOB-ID>
```

**点名口径的五步**（现场明确知道要刷哪一版时用这套，与界面等价）：

```bash
fwmanager scan  -i inventory/hosts.yaml --product linkdata::2230-18i --firmware firmware
fwmanager plan  -i inventory/hosts.yaml --firmware firmware \
  --product linkdata::2230-18i --product-version linkdata::2230-18i=2.10.0.7 \
  --reboot-for linkdata::2230-18i=yes -o plan.yaml
fwmanager distribute -i inventory/hosts.yaml --firmware firmware --product linkdata::2230-18i
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware
```

---

## 七条命令

### `scan` —— 设备发现（只读）

```bash
fwmanager scan -i inventory/hosts.yaml
fwmanager scan -i inventory/hosts.yaml --hosts srv-001,srv-002 --format json -o scan.json

# 按产品收窄（对齐界面「① 扫描设备」）
fwmanager scan -i inventory/hosts.yaml --product broadcom::9500-8i

# ①′：目标机还没装厂商 CLI 时，先把工具铺过去再自动重扫一次
fwmanager scan -i inventory/hosts.yaml --product broadcom::9500-8i \
  --firmware firmware --prime-tools
```

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `-i, --inventory FILE` | ✅ | 主机清单 YAML |
| `--hosts` / `--host-file` | ➖ | 限定范围（互斥） |
| `--product KEY` | ➖ | 按产品型号收窄（可多次）；**不给＝全量搜索** |
| `--product-version KEY=VER` | ➖ | 配合 `--prime-tools` 点名要铺的版本；不给取最新版 |
| `--firmware DIR` | ➖ | 固件仓库根：PCI→型号反查 + 工具库来源 |
| `--prime-tools` | ➖ | ①′：发现「只能只读发现」（缺厂商 CLI）时先铺工具再重扫一次（**只补一次**；需同时给 `--product` 与 `--firmware`，缺了会明确提示） |
| `-o, --output FILE` | ➖ | 把发现结果写成 JSON |
| `--format [text\|json]` | ➖ | 默认 `text` |

- 发现结果**自动入库**，后面的 `plan` 不用再扫一遍；
- 某台机器上部分 Adapter 失败不算整体失败；所有主机都失败时非零退出。

### `distribute` —— 固件与工具分发（铺料）

只拷文件，**一个字节都不写设备**。对应界面「③ 固件及工具传送」。

```bash
# 先看要送什么、送到哪（不做任何传输）
fwmanager distribute -i inventory/hosts.yaml \
  --firmware firmware --remote-dir /opt/fwmanager/dist --dry-run

# 真送（按产品点名：工具自动从主控工具库取）
fwmanager distribute -i inventory/hosts.yaml --firmware firmware \
  --product broadcom::9500-8i --product-version broadcom::9500-8i=1.2.0

# 只送工具（目标机没装厂商 CLI 的场合）
fwmanager distribute -i inventory/hosts.yaml --tool /opt/tools/ps3cli

# 只送某几个固件包（按 manifest id 点名）
fwmanager distribute -i inventory/hosts.yaml --firmware firmware \
  --manifest-id linkdata-2230-18i-2.10.0.7
```

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `-i, --inventory FILE` | ✅ | 主机清单 |
| `--firmware DIR` | ➖ | 固件仓库根；给了它才会分发镜像 |
| `--manifest-id ID` | ➖ | 只分发这些 id（可重复）；不传＝全部已入库固件 |
| `--tool FILE` | ➖ | 额外分发的厂商工具（可重复）；必须是本地已存在的文件 |
| `--remote-dir DIR` | ➖ | 目标机目录，**绝对路径**；默认 `execution.distribute_dir` |
| `--product KEY` | ➖ | 按产品点名（可多次）。给了它才**按主机分范围**：只送"机上有这款卡"的主机 |
| `--product-version KEY=VER` | ➖ | 点名目标版本；不给取最新版 |
| `--no-library-tools` | ➖ | 不从主控工具库自动取工具（只发 `--tool` 给的） |
| `--hosts` / `--host-file` | ➖ | 限定主机范围 |
| `--dry-run` | ➖ | 只列文件与主机，不做任何传输（**不探网络**） |

- 已存在且哈希一致的文件会跳过；
- **每台主机全有或全无**：一个文件失败就中止该主机剩余传输，但不影响其它主机；
- 传到一半断链会**自动重连重试**（`execution.max_upload_attempts`，默认 3 次尝试），
  重连后先核对远端哈希，已经落地就直接算成功；
- 传送**不进状态机**，所以 `Ctrl+C` 可以立即生效。

> 💡 目标机 `/tmp` 若挂成 `noexec`，工具送过去也用不了 —— 把 `--remote-dir` 改到
> `/opt/fwmanager/dist` 这类可执行路径。

### `plan` —— 生成升级计划

```bash
# 全量
fwmanager plan -i inventory/hosts.yaml --firmware firmware -o plan.yaml

# 只要 RAID 和 HBA，排除某个控制器
fwmanager plan -i inventory/hosts.yaml --firmware firmware \
  --include device_type=raid,hba --exclude controller=c2

# 需要重启才能激活的固件
fwmanager plan -i inventory/hosts.yaml --firmware firmware --reboot

# 点名产品 + 目标版本，并逐产品决定是否重启
fwmanager plan -i inventory/hosts.yaml --firmware firmware \
  --product broadcom::9500-8i --product-version broadcom::9500-8i=1.2.0 \
  --reboot-for broadcom::9500-8i=yes
```

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `-i, --inventory FILE` | ✅ | 主机清单 |
| `--firmware DIRECTORY` | ✅ | 固件仓库根目录（必须含 `MANIFESTS.sha256`） |
| `-o, --plan FILE` | ➖ | 计划文件输出；缺省 `plan.default_output`（默认 `plan.yaml`） |
| `--include KEY=VAL[,VAL]` | ➖ | 入选过滤，可多次 |
| `--exclude KEY=VAL[,VAL]` | ➖ | 排除过滤，可多次，**优先级高于 include** |
| `--component [firmware\|cpld\|both]` | ➖ | 刷哪个组件：固件（缺省）/ CPLD / 两者同升（先 CPLD 再固件，最后一次冷启动激活） |
| `--product KEY` | ➖ | 点名产品（可多次）；给了就只规划属于这些产品的设备，目标取点名版本 |
| `--product-version KEY=VER` | ➖ | 为某产品点名目标版本；不给取最新版。**同升时它仍指固件版本** |
| `--product-version-cpld KEY=VER` | ➖ | `--component both` 时 CPLD 的目标版本；**缺了就报错，不替你猜** |
| `--reboot-for KEY=yes\|no` | ➖ | **逐产品**选「机器是否重启」；未指定的按 `--reboot/--no-reboot` |
| `--hosts` / `--host-file` | ➖ | 主机级范围 |
| `--reboot` / `--no-reboot` | ➖ | 升级完成后是否重启以激活新固件；**缺省 `--no-reboot`** |

`--include` / `--exclude` 支持的 KEY：`host`、`device_type`、`vendor`、`model`、
`controller`、`pci_address`。

> ⚠️ **计划条目上的 `reboot_after_upgrade` 是执行期唯一的重启口径**。
> 不带 `--product` 时由全局 `--reboot/--no-reboot` 决定；带 `--product` 时可用
> `--reboot-for <型号>=yes|no` 逐产品给。
> 需要重启激活的固件忘了开，症状是"刷完了、版本却没变"。
>
> ⚠️ **一台机器上只要有一个产品选了「否」，这台机器就整机不重启** —— 重启是整机动作。

**退出码**：`0` 正常；`4` 匹配率低于 `plan.min_match_ratio`（默认 0.9）。

### `upgrade` —— 执行升级（唯一会真正改硬件的命令）

```bash
# ✅ 推荐：计划驱动
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware

# 空跑演练（不碰硬件）
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware --dry-run

# 跳过执行前的一次性确认
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware --yes

# 覆盖软阻断（必须同时给 --reason）
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware \
  --force NO_SPACE --reason "客户已批准在维护窗口内执行"

# 某张卡失败后，同一台机器后续卡不再继续
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware --fail-fast

# 不传计划、按产品点名（对齐界面第 2 步）
fwmanager upgrade -i inventory/hosts.yaml --firmware firmware \
  --product broadcom::9500-8i --product-version broadcom::9500-8i=1.2.0
```

| 参数 | 说明 |
| --- | --- |
| `--plan FILE` | 指定计划文件执行（**推荐**） |
| `-i, --inventory FILE` | 主机清单。**即使传了 `--plan` 也必填**（计划里不含连接信息） |
| `--firmware DIRECTORY` | 固件仓库。**即使传了 `--plan` 也必填**（计划只记内容指纹，不记路径） |
| `--include` / `--exclude` | **仅在不传 `--plan` 时生效** |
| `--product` / `--product-version` / `--reboot-for` | **仅在不传 `--plan` 时生效** |
| `--dry-run` | 只读演练，跳过上传 / 刷写 / 重启，但仍校验 Manifest |
| `--force CODE[,CODE]` | 仅能覆盖**软阻断**错误码，且必须搭配 `--reason` |
| `--reason TEXT` | 覆盖原因，写入 Job 记录与设备日志 |
| `--confirm-reboot TASK_ID` | **已废弃**，仅为兼容旧脚本保留，不再影响执行 |
| `--yes` | 跳过执行前的一次性确认（含高风险设备的整体确认） |
| `--reboot` / `--no-reboot` | **仅在不传 `--plan` 时生效**，缺省 `--no-reboot` |
| `--keep-going` / `--fail-fast` | 同主机后续 Task 是否继续，默认 `keep-going` |

> ⚠️ **只有 2 个软阻断码可以 `--force`**：`NO_SPACE`（空间不足）、
> `ROLLBACK_NO_ARTIFACT`（保留字段，当前版本不触发）。其余全是硬阻断。
> **`ARRAY_DEGRADED`（阵列降级 / 重建中）只是告警** —— 不阻断，也不接受 `--force`。

执行前会做：**批量能力预检** → 一次性确认 → 计划一致性硬校验 → 逐设备预检
（含冷启动通道）→ 备份 → 上传（校验远端哈希）→ 刷写（下发前复校哈希）→
验证（重新发现 + 逐控制器比对版本）。
`Ctrl+C` 优雅中断，退出码 `130`；**取消只在 Task 边界生效，进行中的刷写永不打断**。

### `report` —— 生成报告

```bash
fwmanager report --job JOB-20260919T030734-GERRY-PC-001
fwmanager report --job <JOB-ID> --format html
fwmanager report --job <JOB-ID> --stdout-json | jq '.counts'
```

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `--job TEXT` | ✅ | 目标 Job ID |
| `--format [json\|csv\|html]` | ➖ | 可写多次；**缺省 = 三份全出** |
| `--stdout-json` | ➖ | 把 JSON 报告打到标准输出 |

报告按最终态归类统计，**计数必须守恒**（各分类之和 == Task 总数）；不守恒会拒绝生成
并以**退出码 3** 结束。退出码：`0` 成功；`1` Job 状态为失败类；`3` 不守恒；`5` 有 CRITICAL 项。

### `job` —— 查询与控制

```bash
# 查看详情（JOB_ID 是位置参数）
fwmanager job show JOB-20260919T030734-GERRY-PC-001
fwmanager job show <JOB-ID> --follow               # 持续刷新
fwmanager job show <JOB-ID> --follow --interval 5  # 每 5 秒刷新

# 列出历史 Job
fwmanager job list --limit 10 --format json

# 取消（只在 Task 边界生效）
fwmanager job cancel <JOB-ID> --yes

# 崩溃后断点恢复：重新发现硬件读真实版本 + 逐 Task 判定 + 接管陈旧锁
fwmanager job recover <JOB-ID> -i inventory/hosts.yaml            # 只报告，不改状态
fwmanager job recover <JOB-ID> -i inventory/hosts.yaml --apply --yes

# 查看 / 闭环未闭环的残迹 Task（解开 TASK_CONFLICT 硬阻断）
fwmanager job orphans                    # 只列出，不写库
fwmanager job orphans --apply --yes      # 真正闭环
```

| 子命令 | 参数 |
| --- | --- |
| `show JOB_ID` | `--follow`、`--interval FLOAT`（默认 2.0，最小 0.2）、`--format [text\|json]` |
| `list` | `--limit INTEGER`（默认 50）、`--format [text\|json]` |
| `cancel JOB_ID` | `--yes` |
| `recover JOB_ID` | `-i/--inventory`、`--timeout INTEGER`、`--apply`、`--yes`、`--format` |
| `orphans` | `--stale-minutes INTEGER`（默认 60）、`--job`、`--apply`、`--yes`、`--note`、`--format` |

> ⚠️ `recover` 缺省**只报告**：要看它给的判定，确认后才加 `--apply` 落库。
> ⚠️ `orphans --stale-minutes` 调小会误伤正在慢执行的 Job。

### `cleanup` —— 清理产物

```bash
fwmanager cleanup                                  # 预演，不删任何东西（默认行为）
fwmanager cleanup --apply                          # 确认无误后再真删
fwmanager cleanup --keep-jobs 10 --keep-days 30 --apply --yes
```

| 参数 | 说明 |
| --- | --- |
| `--apply` | **真正执行删除**。不加则仅预演 |
| `--keep-jobs INTEGER` | 保留最近 N 个 Job |
| `--keep-days INTEGER` | 保留最近 N 天内有活动的 Job |
| `--yes` | 跳过二次确认（**不豁免任何 Job**） |

> 🛡️ **有未闭环 Task 的 Job 永远不会被删除**（硬约束，改配置也不生效）。
> 推荐流程：先跑一次不带 `--apply` 的，把列出来的路径看一遍再加 `--apply`。

---

## 只升 CPLD / 只升固件 / 两者同升

`plan` 的 `--component` 决定刷哪几个组件，默认 `firmware`：

```bash
# 只升固件（缺省）
fwmanager plan -i inventory/hosts.yaml --firmware firmware \
  --product linkdata::3260-10i --product-version linkdata::3260-10i=2.10.0.6

# 只升 CPLD：--product-version 指向 CPLD 那份包的目录
fwmanager plan -i inventory/hosts.yaml --firmware firmware \
  --component cpld \
  --product linkdata::3260-10i --product-version linkdata::3260-10i=cpld-V18

# 两者同升：先 CPLD、再固件，最后掉电冷启动一次激活（顺序固定）
fwmanager plan -i inventory/hosts.yaml --firmware firmware \
  --component both \
  --product linkdata::3260-10i \
  --product-version linkdata::3260-10i=2.10.0.6 \
  --product-version-cpld linkdata::3260-10i=cpld-V18
```

- `--component` 对**点名口径**与**匹配口径**都生效：匹配口径下它把仓库按组件分区，
  避免同卡的固件包与 CPLD 包互相判歧义；
- **同升顺序固定**：先 CPLD、再固件，中间不复位，最后只激活一次；
- **CPLD 要掉电冷启动才生效** —— 普通重启不算生效；
- 匹配口径下同升要求两个组件**各自唯一命中**；只锁到一半的设备不进计划，并打印缺哪个组件；
- 半途失败不自动回滚：CPLD 成功、固件失败会写明"CPLD 已刷、固件未刷"；
  CPLD 失败则后续组件不再下发刷写命令；
- 只有 Linkdata（`ps3cli`）声明了 CPLD 能力，其他厂商会在计划期被
  `COMPONENT_COMMAND_MISSING` 阻断。

---

## 命令速查卡

```bash
# ── 发现 ──────────────────────────────────────────────
fwmanager scan -i inventory/hosts.yaml
fwmanager scan -i inventory/hosts.yaml --hosts srv-001,srv-002 --format json
fwmanager scan -i inventory/hosts.yaml --product linkdata::2230-18i --firmware firmware --prime-tools

# ── 分发（铺料，不写设备）────────────────────────────────
fwmanager distribute -i inventory/hosts.yaml --firmware firmware --dry-run
fwmanager distribute -i inventory/hosts.yaml --firmware firmware --product linkdata::2230-18i
fwmanager distribute -i inventory/hosts.yaml --tool /opt/tools/ps3cli --remote-dir /opt/fwmanager/dist

# ── 计划 ──────────────────────────────────────────────
fwmanager plan -i inventory/hosts.yaml --firmware firmware -o plan.yaml
fwmanager plan -i inventory/hosts.yaml --firmware firmware --include device_type=raid,hba
fwmanager plan -i inventory/hosts.yaml --firmware firmware --exclude controller=c2
fwmanager plan -i inventory/hosts.yaml --firmware firmware --reboot
fwmanager plan -i inventory/hosts.yaml --firmware firmware \
  --component both --product linkdata::3260-10i \
  --product-version linkdata::3260-10i=2.10.0.6 \
  --product-version-cpld linkdata::3260-10i=cpld-V18

# ── 演练 ──────────────────────────────────────────────
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware --dry-run

# ── 升级 ──────────────────────────────────────────────
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware --yes
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware --fail-fast
fwmanager upgrade --plan plan.yaml -i inventory/hosts.yaml --firmware firmware \
  --force NO_SPACE --reason "已确认临时空间充足"

# ── 查询 / 恢复 ────────────────────────────────────────
fwmanager job list --limit 10
fwmanager job show JOB-20260919T030734-GERRY-PC-001 --follow
fwmanager job cancel JOB-20260919T030734-GERRY-PC-001 --yes
fwmanager job recover JOB-20260919T030734-GERRY-PC-001 -i inventory/hosts.yaml
fwmanager job orphans --apply --yes

# ── 报告 ──────────────────────────────────────────────
fwmanager report --job JOB-20260919T030734-GERRY-PC-001
fwmanager report --job JOB-20260919T030734-GERRY-PC-001 --format html
fwmanager report --job JOB-20260919T030734-GERRY-PC-001 --stdout-json

# ── 清理 ──────────────────────────────────────────────
fwmanager cleanup
fwmanager cleanup --apply --yes
fwmanager cleanup --keep-jobs 10 --keep-days 30 --apply

# ── 图形界面 ──────────────────────────────────────────
fwmanager-gui

# ── 仓库维护（不属于 fwmanager 命令）────────────────────
python scripts/build_manifest_index.py firmware     # 重建 MANIFESTS.sha256
python tools/easy.py doctor                         # 环境 / 仓库体检
```

**环境变量（凭据）**

```bash
export FWMANAGER_SRV001_PASSWORD='...'     # 单台主机密码（主机 ID 大写）
export FWMANAGER_SSH_PASSWORD='...'        # 所有主机共用密码
export FWMANAGER_SSH_PRIVATE_KEY='...'     # 所有主机共用私钥
```

---

## 走不下去时看哪里

```
① 看退出码 → 4 = 仓库/清单有问题；5 = 有人要去现场；3 = 报告缺陷（请反馈）
      ↓
② 看终端最后几行输出 → 通常直接写了原因
      ↓
③ reports/<JOB_ID>/summary.html → 哪些设备、什么错误码（最直观）
      ↓
④ logs/<JOB_ID>/<主机>/<设备>/*.log → 具体哪一步失败
      ↓
⑤ 命令失败时日志里会多出 `⚠ 失败原因：…` 与 `⚠ 输出末尾：…` 两行
   —— 要发给厂商的就是这两行
```

| 现象 | 先试这个 |
| --- | --- |
| `TOOL_MISSING` | `distribute --tool …` 把厂商 CLI 送过去，再 `scan` |
| `STALE_PLAN` | 硬件身份变了：重新 `scan` + `plan` |
| `TASK_CONFLICT` | `job orphans` 看残迹，确认后 `--apply` 闭环 |
| `COLD_BOOT_CHANNEL_UNAVAILABLE` | 冷启动通道不通：配 `bmc_address` 或给目标机装 `ipmitool` |
| 主控崩了 / Job 卡住 | `job recover <JOB-ID> -i …` 先看判定，再加 `--apply` |
| 其它 | 打开 `docs/用户手册.html` 第 10 章（报错对照表） |

---

