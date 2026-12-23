#!/usr/bin/env python
"""FirmwareManager 小白向导 —— **四件事都在这里，不用记命令，不用手写 YAML**。

    python tools/easy.py

覆盖的四个场景：

1. **主机清单更新** —— 加 / 改 / 删 / 启停测试机（自动备份 + 落盘前校验）；
2. **新增厂商与产品类型** —— 生成 Adapter 骨架并自动注册；
3. **固件文件更新** —— 拷镜像、写 manifest、算 sha256、**刷新仓库索引**、当场体检；
4. **测试机刷写** —— 一条龙：扫描 → 生成计划 → 人工确认 → 执行 → 报告。

设计取舍：

* **只做交互与编排，不做业务判定**。能不能刷、失败怎么处置，
  全部由 Core 决定（§6）。刷写那一步直接调 CLI 子进程，与手敲命令完全等价，
  不存在"向导版"和"命令版"两套行为。
* **不猜凭据**：密码可以留空走环境变量（``FWMANAGER_<主机ID>_PASSWORD``），
  绝不自动补默认值。
* **不猜版本与 PCI ID**：会提示怎么查（``lspci -nn``），但不会替你编一个 ——
  编错的 PCI ID 在批量刷写里就是事故。

直接给参数也能跑（方便写进脚本）：

    python tools/easy.py inventory
    python tools/easy.py firmware
    python tools/easy.py flash
    python tools/easy.py settings
    python tools/easy.py doctor
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from firmware_manager.firmware_repo import (  # noqa: E402
    DEVICE_TYPE_CHOICES,
    FirmwareDraft,
    known_adapters,
    publish,
    repo_report,
)
from firmware_manager.inventory import HostDraft, InventoryEditor  # noqa: E402

DEFAULT_INVENTORY = ROOT / "inventory" / "hosts.yaml"
DEFAULT_FIRMWARE = ROOT / "firmware"
DEFAULT_SETTINGS = ROOT / "config" / "settings.yaml"
DEFAULT_WORKSPACE = ROOT / "config" / "workspace"

_CLI = [sys.executable, "-m", "firmware_manager.cli.main"]


# ---------------------------------------------------------------------- #
# 交互原语
# ---------------------------------------------------------------------- #
def ask(prompt: str, default: str = "", *, required: bool = True) -> str:
    """问一句；带默认值时直接回车即采用。"""
    hint = f"（回车用默认值：{default}）" if default else ""
    while True:
        value = input(f"{prompt}{hint}：").strip()
        if not value:
            value = default
        if value or not required:
            return value
        print("  这项不能为空，请填写。")


def ask_bool(prompt: str, default: bool = True) -> bool:
    suffix = "Y/n" if default else "y/N"
    raw = input(f"{prompt} [{suffix}]：").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "是", "true", "1")


def ask_choice(prompt: str, choices: tuple[str, ...], default: str = "") -> str:
    """编号选择：小白最容易在"拼写"上出错，所以一律给编号不给自由输入。"""
    print(f"\n{prompt}")
    for index, item in enumerate(choices, start=1):
        print(f"  {index}) {item}")
    while True:
        raw = input(
            f"请输入编号（1-{len(choices)}）{f'，回车={default}' if default else ''}："
        ).strip()
        if not raw and default:
            return default
        if raw.isdigit() and 1 <= int(raw) <= len(choices):
            return choices[int(raw) - 1]
        print("  输入无效，请重试。")


def ask_path(prompt: str, *, must_exist: bool = True) -> Path:
    while True:
        raw = input(f"{prompt}：").strip().strip('"')
        if not raw:
            print("  路径不能为空。")
            continue
        path = Path(raw)
        if not path.is_absolute():
            path = (ROOT / path).resolve()
        if must_exist and not path.exists():
            print(f"  路径不存在：{path}")
            continue
        return path


def pause() -> None:
    input("\n按回车继续…")


# ---------------------------------------------------------------------- #
# 场景 1：主机清单
# ---------------------------------------------------------------------- #
def action_inventory(path: Path = DEFAULT_INVENTORY) -> None:
    """增删改测试机清单（推荐用 Excel 批量导入）。"""
    print(f"\n=== 主机清单：{path} ===")
    print("机器多的话推荐用表格：下载模板 → 填好 → 上传，一次导入几十上百台。")
    editor = InventoryEditor(path)
    while True:
        drafts = editor.drafts()
        print("\n当前清单：")
        if not drafts:
            print("  （空）")
        for index, draft in enumerate(drafts, start=1):
            state = "启用" if draft.enabled else "停用"
            print(f"  {index}. {draft.id:<14} {draft.address:<18} {draft.username:<10} {state}")
        print("\n  1) 新增/修改主机    2) 删除主机    3) 启停主机")
        print("  4) 下载 Excel 模板  5) 上传表格批量导入  6) 导出当前清单为表格")
        print("  0) 返回上级")
        choice = input("请选择：").strip()
        if choice == "0":
            return
        if choice == "1":
            _edit_host(editor)
        elif choice == "2":
            _remove_host(editor)
        elif choice == "3":
            _toggle_host(editor)
        elif choice == "4":
            _export_template()
            continue
        elif choice == "5":
            _import_table(path)
            editor = InventoryEditor(path)
            continue
        elif choice == "6":
            _export_hosts(path)
            continue
        else:
            print("  输入无效。")
            continue

        problems = editor.validate()
        if problems:
            print("\n  ✗ 清单有问题，未保存：")
            for problem in problems:
                print(f"    - {problem}")
            editor_discard = InventoryEditor(path)
            print("  （已放弃本次改动，请重新编辑）")
            editor = editor_discard
            continue
        if ask_bool("保存到清单文件？（改前会自动备份）", default=True):
            backup = editor.save()
            print(f"  ✓ 已保存，备份在：{backup}")


def _edit_host(editor: InventoryEditor) -> None:
    host_id = ask("主机 ID（英文数字，是日志/备份目录键，如 srv-001）")
    existing = None
    for draft in editor.drafts():
        if draft.id == host_id:
            existing = draft
            break
    address = ask("IP 或主机名", existing.address if existing else "")
    username = ask("SSH 用户名", existing.username if existing else "root")
    hostname = ask(
        "显示用主机名（可留空）", existing.hostname or "" if existing else "", required=False
    )
    port_raw = ask("SSH 端口", str(existing.port if existing else 22))
    password = ask("SSH 密码（留空则用环境变量 FWMANAGER_<主机ID>_PASSWORD）", "", required=False)
    bmc_address = ask(
        "BMC 带外地址 IP（可留空）",
        existing.bmc_address or "" if existing else "",
        required=False,
    )
    bmc_username = ask(
        "BMC 用户名（可留空）",
        existing.bmc_username or "" if existing else "",
        required=False,
    )
    bmc_password = ask(
        "BMC 口令（留空 = 保持原样 / 走 bmc_credentials_env 环境变量）",
        "",
        required=False,
    )
    enabled = ask_bool("纳入管理（停用后扫描会跳过这台）", default=True)
    try:
        editor.upsert(
            HostDraft(
                id=host_id,
                address=address,
                username=username,
                hostname=hostname or None,
                port=int(port_raw) if port_raw.isdigit() else 22,
                password=password or None,
                enabled=enabled,
                bmc_address=bmc_address or None,
                bmc_username=bmc_username or None,
                # 留空即 None：upsert 合并会保留清单里已有的口令。
                bmc_password=bmc_password or None,
            )
        )
    except Exception as exc:
        print(f"  ✗ 未接受这条记录：{exc}")
        print("    主机 ID 只能用字母、数字、点、下划线、短横线，且不能以符号开头（§7 R46）")


def _export_template() -> None:
    """生成 Excel 模板（带示例与填写说明）。"""
    from firmware_manager.inventory import export_template

    target = input("模板保存路径（回车用 ./主机清单模板.xlsx）：").strip() or "主机清单模板.xlsx"
    path = Path(target)
    if not path.is_absolute():
        path = ROOT / path
    try:
        written = export_template(path)
    except Exception as exc:
        print(f"  ✗ {exc}")
        return
    print(f"  ✓ 模板：{written}")
    print("  按表里的“填写说明”页填好，回到菜单选 5 上传。")


def _import_table(inventory: Path) -> None:
    """上传表格批量导入（整批校验，一行有问题就一行都不写）。"""
    from firmware_manager.inventory import import_into

    source = ask_path("表格文件路径（.xlsx / .csv）")
    try:
        result = import_into(inventory, source)
    except Exception as exc:
        print(f"  ✗ 导入失败：{exc}")
        return
    if not result.ok:
        print("  ✗ 导入失败，清单未被改动（请按行号修正后重试）：")
        for problem in result.errors:
            print(f"    - {problem}")
        return
    print(
        f"  ✓ 导入完成：新增 {result.created} 台，更新 {result.updated} 台（备份 {result.backup}）"
    )


def _export_hosts(inventory: Path) -> None:
    """导出当前清单为表格（密码列留空）。"""
    from firmware_manager.inventory import export_hosts

    target = input("导出路径（回车用 ./主机清单.xlsx，也可写 .csv）：").strip() or "主机清单.xlsx"
    path = Path(target)
    if not path.is_absolute():
        path = ROOT / path
    try:
        written = export_hosts(inventory, path)
    except Exception as exc:
        print(f"  ✗ {exc}")
        return
    print(f"  ✓ 已导出：{written}（密码列留空，改完用菜单 5 导回）")


def _remove_host(editor: InventoryEditor) -> None:
    host_id = ask("要删除的主机 ID")
    if editor.remove(host_id):
        print(f"  已删除 {host_id}（保存后才生效）")
    else:
        print(f"  清单里没有 {host_id}")


def _toggle_host(editor: InventoryEditor) -> None:
    host_id = ask("主机 ID")
    enabled = ask_bool("启用这台主机？", default=True)
    if editor.set_enabled(host_id, enabled):
        print(f"  {host_id} → {'启用' if enabled else '停用'}（保存后才生效）")
    else:
        print(f"  清单里没有 {host_id}")


# ---------------------------------------------------------------------- #
# 场景 2：新增厂商 / 产品类型
# ---------------------------------------------------------------------- #
def action_vendor() -> None:
    print("\n=== 新增厂商 / 产品类型 ===")
    print("说明：本步只生成 Adapter 代码骨架并注册，真正能用还需要两步人工确认：")
    print("  ① 命令语法与目标机工具输出一致（生成的文件里已标 TODO）")
    print("  ② 用“更新固件”把该厂商的固件镜像与 manifest 建起来\n")
    vendor = ask("厂商名称（如 Linkdata）")
    product = ask("产品型号（如 3260-10i）")
    tool = ask("目标机上的管理工具名（如 ps3cli / storcli64）")
    device_type = ask_choice("设备类型", DEVICE_TYPE_CHOICES, default="raid")

    script = ROOT / "tools" / "new_vendor.py"
    cmd = [
        sys.executable,
        str(script),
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
    result = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT))
    print(result.stdout or "")
    if result.returncode != 0:
        print(result.stderr or "")
        print("  ✗ 生成失败（请检查厂商名是否含特殊字符）")
        return
    print("  ✓ Adapter 骨架已生成并注册")
    print("\n接下来：")
    print(f"  1) 打开 firmware_manager/adapters/{vendor.lower()}/ 核对命令与解析正则")
    print("  2) 回到本向导选“更新固件”，把该厂商的 .bin 入库")
    pause()


# ---------------------------------------------------------------------- #
# 场景 3：固件文件更新
# ---------------------------------------------------------------------- #
def action_firmware(root: Path = DEFAULT_FIRMWARE) -> None:
    print("\n=== 固件入库 ===")
    print("需要知道的信息（不知道怎么填的，下面都给了查询方法）：")
    print("  · PCI ID：在目标机执行  lspci -nn | grep -i raid  →  [1ff2:30a2]")
    print("  · 版本号：厂商发布包的文件名里通常就有\n")

    bin_path = ask_path("固件镜像文件（.bin）的完整路径")
    vendor = ask("厂商（如 Linkdata）")
    device_type = ask_choice("设备类型", DEVICE_TYPE_CHOICES, default="raid")
    model = ask("产品型号（如 3260-10i）")
    version = ask("目标版本号（如 2.10.0.6）")

    adapters = known_adapters()
    print(f"\n已注册的 Adapter：{', '.join(adapters)}")
    adapter = ask("Adapter 类名（留空则按厂商+类型猜）", "", required=False)
    if adapter and adapter not in adapters:
        print(f"  ⚠ {adapter} 未注册，刷写时会报“adapter 未注册”；已按你的输入继续。")

    pci_raw = ask("PCI ID（形如 1ff2:30a2，不知道就回车跳过）", "", required=False)
    pci_vendor, pci_device = "", ""
    if pci_raw:
        parts = pci_raw.replace("：", ":").split(":")
        if len(parts) == 2 and all(len(p.strip()) == 4 for p in parts):
            pci_vendor, pci_device = parts[0].strip(), parts[1].strip()
        else:
            print("  ⚠ 格式应为 4位:4位 十六进制，本次跳过（manifest 里可手工补）")

    tool = ask("管理工具名（如 ps3cli，留空用默认值）", "", required=False)
    # 回滚功能已停用（2026-09-29）：不再询问「旧版本镜像」。
    # rollback_bin: Path | None = None
    # rollback_version = None
    # if with_rollback:
    #     rollback_bin = ask_path("旧版本镜像 .bin 路径")
    #     rollback_version = ask("旧版本号（必须等于设备当前版本）")

    draft = FirmwareDraft(
        vendor=vendor,
        device_type=device_type,
        model=model,
        version=version,
        bin_path=bin_path,
        adapter=adapter,
        pci_vendor=pci_vendor,
        pci_device=pci_device,
        tool=tool,
    )
    try:
        result = publish(root, draft)
    except Exception as exc:
        print(f"\n  ✗ 入库失败：{exc}")
        print("  仓库没有被改动（校验在落盘前完成）")
        pause()
        return

    print(f"\n  ✓ Manifest：{result.manifest_path}")
    print(f"  ✓ 镜像文件：{result.firmware_path}")
    print(f"  ✓ 仓库索引：{result.index_path}（已自动刷新）")
    print(f"  ✓ 固件 ID：{result.manifest_id}")
    print(f"  {'✓' if result.integrity_ok else '✗'} 完整性：{result.integrity_message}")
    if result.warnings:
        print("\n  待确认项：")
        for warning in result.warnings:
            print(f"    - {warning}")
    pause()


# ---------------------------------------------------------------------- #
# 场景 4：测试机刷写
# ---------------------------------------------------------------------- #
def action_flash(
    inventory: Path = DEFAULT_INVENTORY,
    firmware: Path = DEFAULT_FIRMWARE,
    settings: Path = DEFAULT_SETTINGS,
) -> None:
    print("\n=== 测试机固件刷写（扫描 → 计划 → 确认 → 执行）===")
    editor = InventoryEditor(inventory)
    enabled = [draft for draft in editor.drafts() if draft.enabled]
    if not enabled:
        print("  清单里没有启用的主机，请先做“主机清单更新”。")
        return
    print("  已纳管的主机：")
    for draft in enabled:
        print(f"    - {draft.id}（{draft.address}）")
    hosts = ask("要刷哪些主机？（多个用逗号分隔，回车=全部）", "", required=False)
    host_args: list[str] = []
    for item in hosts.split(","):
        item = item.strip()
        if item:
            host_args.extend(["--hosts", item])

    workspace = DEFAULT_WORKSPACE
    workspace.mkdir(parents=True, exist_ok=True)

    print("\n[1/3] 扫描设备…")
    scan_cmd = [
        *_CLI,
        "scan",
        "-i",
        str(inventory),
        "--settings",
        str(settings),
        "-o",
        str(workspace / "last_scan.json"),
        *host_args,
    ]
    _run(scan_cmd, "扫描")

    print("\n[2/3] 生成升级计划…")
    plan_path = workspace / "plan.yaml"
    plan_cmd = [
        *_CLI,
        "plan",
        "-i",
        str(inventory),
        "--firmware",
        str(firmware),
        "--plan",
        str(plan_path),
        "--settings",
        str(settings),
        *host_args,
    ]
    _run(plan_cmd, "生成计划")
    if not plan_path.is_file():
        print("  ✗ 计划文件未生成，已停止（不会执行任何刷写）")
        return

    print(f"\n  计划已生成：{plan_path}")
    print("  请用文本编辑器打开核对：哪些是 UPGRADE、哪些被 BLOCK/NO_MATCH。")
    if not ask_bool("确认无误，执行刷写？", default=False):
        print("  已取消，未做任何刷写。")
        return

    dry = ask_bool("先做一次 dry-run 演练（不真正刷写，只校验）？", default=True)
    if dry:
        _run(
            [
                *_CLI,
                "upgrade",
                "--plan",
                str(plan_path),
                "-i",
                str(inventory),
                "--firmware",
                str(firmware),
                "--settings",
                str(settings),
                "--dry-run",
                "--yes",
            ],
            "dry-run 演练",
        )
        if not ask_bool("演练通过，开始真正刷写？", default=False):
            print("  已取消。")
            return

    print("\n[3/3] 执行刷写…")
    _run(
        [
            *_CLI,
            "upgrade",
            "--plan",
            str(plan_path),
            "-i",
            str(inventory),
            "--firmware",
            str(firmware),
            "--settings",
            str(settings),
            "--yes",
        ],
        "执行刷写",
    )
    print("\n提示：高风险设备（需重启/启动盘）已在上面的确认中一次性放行，")
    print("      执行中不会再逐台询问；命中风险因子的设备会在报告里标红，事后重点检查即可。")
    pause()


def _run(cmd: list[str], label: str) -> int:
    """原样执行 CLI 并透传输出（退出码非 0 只提示，不中断向导）。"""
    result = subprocess.run(cmd, cwd=str(ROOT), text=True)
    if result.returncode != 0:
        print(f"  ⚠ {label}退出码 {result.returncode}（详见上方输出；§21.1 非零码含语义）")
    return result.returncode


# ---------------------------------------------------------------------- #
# 场景 5：参数设置（点选）
# ---------------------------------------------------------------------- #
def action_settings(path: Path = DEFAULT_SETTINGS) -> None:
    """点选式改 settings.yaml —— 只写勾中的项，其余继续用默认值。"""
    from firmware_manager.settings_editor import iter_fields, load_effective, save_overrides

    print(f"\n=== 参数设置：{path} ===")
    print("说明：settings.yaml 是“覆盖文件”，没勾的项继续用代码默认值，")
    print("      不会写进文件 —— 这样工具升级后你的配置不会变成“静默的旧值”。\n")
    try:
        fields = iter_fields(load_effective(path))
    except Exception as exc:
        print(f"  ✗ 配置读取失败：{exc}")
        return

    for index, field in enumerate(fields, start=1):
        mark = "*" if field.is_overridden else " "
        print(
            f"  {index:>2}.{mark} [{field.section}.{field.name}] {field.label} —— 当前 {field.current}（默认 {field.default}）"
        )
        if field.hint:
            print(f"        {field.hint}")

    raw = input("\n要改哪几项？输入编号，多个用逗号分隔（回车=不改）：").strip()
    if not raw:
        print("  未改动。")
        return

    overrides: dict[str, dict[str, object]] = {}
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk.isdigit() or not 1 <= int(chunk) <= len(fields):
            print(f"  忽略无效编号：{chunk!r}")
            continue
        field = fields[int(chunk) - 1]
        value = input(f"  {field.label}（当前 {field.current}）= ").strip()
        if field.kind == "bool":
            parsed: object = value.lower() in ("true", "y", "yes", "1", "是")
        elif field.kind == "int":
            parsed = int(value)
        elif field.kind == "float":
            parsed = float(value)
        else:
            parsed = value
        overrides.setdefault(field.section, {})[field.name] = parsed

    if not overrides:
        return
    try:
        backup = save_overrides(path, overrides)
    except Exception as exc:
        print(f"  ✗ 保存失败（settings.yaml 已还原）：{exc}")
        return
    print(f"  ✓ 已保存（备份 {backup}）\n  覆盖项：{overrides}")


# ---------------------------------------------------------------------- #
# 场景 6：体检
# ---------------------------------------------------------------------- #
def _disabled_firmware_dirs() -> frozenset[str]:
    """产品表里**停用行**的固件目录（小写）—— 下面那份仓库清单据此不列它们。

    用户 2026-10-15 口径：停用的产品在任何地方都不出现，**包括固件仓库里还留着镜像
    的那种情况**（停用一款卡不该顺手要求人去 ``firmware/`` 删文件，那是台账与回滚的
    根据）。本函数只用于**排除**，绝不拿这份名单去拼任何一句话 —— 名单本身仍是不该
    出现在输出里的信息（与 GUI 体检、CLI ``--product`` 同一口径）。

    读不到表时返回空集（＝不筛）：表读不出来是另一件事，该以 problem 的形式报；
    把整份清单藏进一个"读不到表"的黑洞更让人找不到固件。
    """
    try:
        from firmware_manager.catalog import catalog_path_for, load_catalog

        catalog = load_catalog(catalog_path_for(DEFAULT_SETTINGS))
    except Exception:
        return frozenset()
    return frozenset(item.firmware_dir.strip("/").lower() for item in catalog.disabled_products)


def action_doctor(inventory: Path = DEFAULT_INVENTORY, firmware: Path = DEFAULT_FIRMWARE) -> None:
    print("\n=== 体检 ===")

    # 环境先查：依赖不全时，后面的"仓库完整性""清单格式"报出来的都是误导性结论。
    # 文案与 GUI 启动自检共用 environment_lines()，避免两处各说一套。
    import sys as _sys

    print(f"\n当前 Python：{_sys.executable}")
    from firmware_manager.deps import environment_lines

    for line in environment_lines():
        print(line)

    report = repo_report(firmware)
    print(f"\n固件仓库：{report['root']}")
    print(f"  索引存在：{'是' if report['index_exists'] else '否'}")
    print(
        f"  完整性：{'通过' if report['integrity_ok'] else '失败'} —— {report['integrity_message']}"
    )
    hidden = _disabled_firmware_dirs()
    packages = [
        package for package in report["packages"] if package["firmware_dir"].lower() not in hidden
    ]
    print(f"  固件包（{len(packages)}）：")
    for package in packages:
        # 回滚功能已停用：不再显示"可回滚 / 无回滚固件"。
        print(
            f"    - {package['vendor']} {package['model']} → {package['target_version']}"
            f"  [{package['adapter']}]"
        )
    for problem in report["problems"]:
        print(f"  ✗ {problem}")

    print(f"\n主机清单：{inventory}")
    if not inventory.is_file():
        print("  ✗ 文件不存在")
    else:
        editor = InventoryEditor(inventory)
        problems = editor.validate()
        if problems:
            for problem in problems:
                print(f"  ✗ {problem}")
        else:
            no_cred = [draft.id for draft in editor.drafts() if not draft.password]
            print(f"  ✓ {len(editor.drafts())} 台主机，格式合法")
            if no_cred:
                print(
                    f"  ⚠ 未在清单中填写密码：{', '.join(no_cred)}"
                    "（可通过环境变量 FWMANAGER_<主机ID>_PASSWORD 提供）"
                )
    pause()


# ---------------------------------------------------------------------- #
# 主菜单
# ---------------------------------------------------------------------- #
_MENU = (
    "更新主机清单（表格上传 / 手动编辑）",
    "新增厂商 / 产品类型",
    "更新固件（导入固件镜像）",
    "在测试机上刷写固件",
    "参数设置（点选式改 settings.yaml）",
    "体检（仓库 + 清单自检）",
)

_ACTIONS = {
    "inventory": action_inventory,
    "vendor": action_vendor,
    "firmware": action_firmware,
    "flash": action_flash,
    "settings": action_settings,
    "doctor": action_doctor,
}


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] in _ACTIONS:
        _ACTIONS[argv[1]]()
        return 0

    print("=" * 60)
    print("  FirmwareManager 小白向导")
    print("  四件事都在这里完成，不需要记命令，也不需要手写 YAML")
    print("=" * 60)
    while True:
        print()
        for index, item in enumerate(_MENU, start=1):
            print(f"  {index}) {item}")
        print("  0) 退出")
        raw = input("\n请选择：").strip()
        if raw == "0":
            print("再见。")
            return 0
        if not raw.isdigit() or not 1 <= int(raw) <= len(_MENU):
            print("  输入无效。")
            continue
        choice = int(raw)
        if choice == 1:
            action_inventory()
        elif choice == 2:
            action_vendor()
        elif choice == 3:
            action_firmware()
        elif choice == 4:
            action_flash()
        elif choice == 5:
            action_settings()
        elif choice == 6:
            action_doctor()


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv))
    except KeyboardInterrupt:
        print("\n已中断。")
        raise SystemExit(130) from None
