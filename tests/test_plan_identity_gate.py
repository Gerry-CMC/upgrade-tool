"""计划期的**身份闸门**：选错型号不该走到执行才失败（2026-09-28 现场反馈）。

现场：第 2 步选 **9560-16i**，目标机上实际插的是 **9560-8i**。两款卡在
``config/products.yaml`` 里共用同一个 PCI ID（``1000:10e2``），于是设备按 PCI 被归到
9560-16i 名下、计划里排出一条 ``UPGRADE``；而第 ③ 步「固件及工具传送」用
``Matcher.manifest_matches_device`` 按**型号**判"这台机器要不要收这份固件"时判否
→ 弹「本次选中的型号在任何启用主机上都没有发现设备」，点了 OK 之后一键升级**却仍然**
弹出执行方式并进入刷写流程。

本文件钉住修复后的三层行为：

1. **Core**：``build_selected_entry`` 用与分发**同一份判据**判"这份固件服务得了这台
   设备吗"，服务不了 → ``NO_MATCH``（不排进 UPGRADE）；
2. **GUI 计划**：全是 ``NO_MATCH`` 时 ``_build_plan`` 直接报错，并把"设备实际是什么型号"
   写清楚（一键升级因此停在第 ② 步，不进传送、不进执行）；
3. **GUI 传送**：第 ③ 步没送出去就停下（见 ``tests/test_upgrade_flow.py``）。

第 1 层在 ``tests/test_selected_target_plan.py`` 里还有更细的正反用例；
这里跑的是**真实链路**：真实固件仓库（``publish()`` 现造）+ 真实产品表 + 真实 DB 快照。
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

pytestmark = pytest.mark.failure_scenario

_SETTINGS = "execution:\n  max_hosts: 2\n"

_PRODUCTS = """\
version: 1
products:
- model: 9560-16i
  vendor: broadcom
  device_type: raid
  firmware_dir: raid/broadcom/9560-16i
  tool: storcli64
  pci_ids:
  - 1000:10e2
"""

_HOSTS = """\
hosts:
  - id: srv-001
    hostname: srv-001
    address: 10.0.0.11
    port: 22
    username: root
    enabled: true
"""


@pytest.fixture()
def env(tmp_path: Path):
    """临时固件仓库（含 9560-16i 的 manifest）+ 产品表 + 清单 + AppContext。"""
    from firmware_manager.cli.context import build_context
    from firmware_manager.firmware_repo import FirmwareDraft, publish

    repo = tmp_path / "firmware"
    repo.mkdir()
    image = tmp_path / "9560-16i-7.20.bin"
    image.write_bytes(b"\x01" * 64)
    publish(
        repo,
        FirmwareDraft(
            vendor="broadcom",
            device_type="raid",
            model="9560-16i",
            version="7.20",
            bin_path=image,
            adapter="BroadcomRAIDAdapter",
            tool="storcli64",
            pci_vendor="1000",
            pci_device="10e2",
        ),
    )

    settings = tmp_path / "settings.yaml"
    settings.write_text(_SETTINGS, encoding="utf-8", newline="")
    catalog_path = tmp_path / "products.yaml"
    catalog_path.write_text(_PRODUCTS, encoding="utf-8", newline="")
    inventory = tmp_path / "hosts.yaml"
    inventory.write_text(_HOSTS, encoding="utf-8", newline="")

    ctx = build_context(settings, workspace=tmp_path / "ws")

    from firmware_manager.catalog import load_catalog

    catalog = load_catalog(catalog_path)
    product = catalog.products[0]

    host = ctx.inventory(inventory).hosts[0]
    ctx.repo.upsert_host(host)
    return {
        "ctx": ctx,
        "repo": repo,
        "inventory": inventory,
        "catalog": catalog,
        "product": product,
        "host": host,
    }


def _device(model: str, *, device_id: str):
    from firmware_manager.constants import ControllerMode, DeviceType, HealthStatus
    from firmware_manager.core.models.device import Device

    return Device(
        device_id=device_id,
        host_id="srv-001",
        device_type=DeviceType.RAID,
        vendor="broadcom",
        model=model,
        pci_address="0000:42:00.0",
        pci_vendor_id="1000",
        pci_device_id="10e2",
        controller_mode=ControllerMode.RAID,
        controller_index_raw="c0",
        firmware_version="5.300.02-4030",
        adapter="BroadcomRAIDAdapter",
        health=HealthStatus.OPTIMAL,
    )


def _window(env, warns: list[str]):
    from PySide6.QtWidgets import QApplication

    import gui.main as gm

    QApplication.instance() or QApplication([])
    win = gm.MainWindow()
    win._ctx = env["ctx"]
    win._catalog = env["catalog"]
    win._inventory_path = env["inventory"]
    win._selected_versions = {env["product"].key: "7.20"}
    win._warn = lambda message: warns.append(str(message))  # type: ignore[method-assign]
    # 型号归属（`_filter_devices` → `find_device_product` 按 PCI 命中）是本用例的**前提**，
    # 不是被测对象 —— 它已由 `tests/test_product_catalog.py` 覆盖。这里直接给定
    # "库内这台设备被归到 9560-16i 名下"，把断言集中在身份闸门上。
    win._filter_devices = lambda rows: [  # type: ignore[method-assign]
        dict(row, product_key=env["product"].key) for row in rows
    ]
    return win


def test_plan_refuses_a_device_whose_model_does_not_match_the_selected_product(
    env,
) -> None:
    """选了 9560-16i、机上实际是 9560-8i → 计划直接报错，说清"设备实际是什么"。"""
    warns: list[str] = []
    win = _window(env, warns)
    env["ctx"].repo.upsert_devices([_device("MegaRAID 9560-8i 4GB", device_id="d-0000_42_00_0")])

    with pytest.raises(RuntimeError) as excinfo:
        win._build_plan(env["ctx"], env["repo"], reboot_by_product={})

    message = str(excinfo.value)
    assert "一台都对不上" in message
    assert "9560-8i" in message, "报错要点名**设备实际**的型号，否则用户不知道该改什么"
    assert "扫描设备" in message, "要给下一步动作（回设备页核对型号），而不是只说失败"


def test_oneclick_stops_and_clears_the_relay_when_the_plan_is_refused(env) -> None:
    """一键升级在第 ② 步被拒（型号对不上）时：**不往下走**，两个接力标记都清掉。

    现场原症状正是"弹窗点了 OK 之后仍然弹出执行方式并进入刷写流程"。
    这里同时钉住两件事：报错要能被用户看见（弹窗 + 日志），
    以及 `_auto_flash_pending_distribute` 不能残留 —— 留着它，下一次**手动**点的
    「③ 固件及工具传送」跑完会莫名其妙地自动开刷。
    """
    warns: list[str] = []
    win = _window(env, warns)
    win._require_inventory = lambda: env["ctx"]  # type: ignore[method-assign]
    win._require_products = lambda: (env["product"],)  # type: ignore[method-assign]
    win._require_reboot_choices = lambda: {}  # type: ignore[method-assign]
    win.firmware_edit.setText(str(env["repo"]))
    win._auto_flash = True
    win._auto_flash_pending_distribute = True
    win._clear_log()
    env["ctx"].repo.upsert_devices([_device("MegaRAID 9560-8i 4GB", device_id="d-0000_42_00_0")])

    win._wizard_auto_plan()

    text = win.log_view.toPlainText()
    assert "生成计划失败" in text
    assert "9560-8i" in text, "日志（结果出口）要点名设备实际型号"
    assert warns and "9560-8i" in warns[0], "用户要看得到弹窗（而不是只在日志里）"
    assert win._auto_flash_pending_distribute is False, (
        "残留接力标记会让下一次手动点的传送跑完自动开刷"
    )
    assert win._auto_flash is False


def test_plan_accepts_the_card_that_the_selected_product_actually_is(env) -> None:
    """同一台机器、同一份固件，只要设备型号对得上（``MegaRAID 9560-16i 4GB``）就正常排计划。

    这是上一条的**反向对照**：闸门只认"确定冲突"，不能把正常的前后缀差异判成不匹配 ——
    那会让"明明选了这张卡却排不进计划"。
    """
    warns: list[str] = []
    win = _window(env, warns)
    env["ctx"].repo.upsert_devices([_device("MegaRAID 9560-16i 4GB", device_id="d-0000_42_00_0")])

    document = win._build_plan(env["ctx"], env["repo"], reboot_by_product={})

    assert document.summary.upgrade_planned == 1
    assert document.summary.no_match == 0
