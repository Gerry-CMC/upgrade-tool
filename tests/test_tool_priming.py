"""一键升级的「①′ 补铺厂商 CLI」：只读发现不该把流程堵死（2026-09-29 现场）。

**现场**（真机 srv-003 / 172.17.235.30，第 2 步选 Linkdata **2230-18i**）：

* 目标机上没有 ``ps3cli``（``/tmp/fwmanager/dist`` 都不存在）→ ``Ps3HBAAdapter`` 报
  ``TOOL_MISSING``，发现退回 ``lspci`` 只读兜底：3 台设备全是 ``adapter=PciFallback``、
  读不到当前固件版本；
* 于是计划 3 台全是 ``UNSUPPORTED``、``待刷写=0`` → 一键升级停在第 ② 步，
  而它给出的原因写的是"第 2 步选的型号与目标机上实际的卡不一致"—— **错的原因**。
  真正缺的是目标机上那个 CLI，而铺工具的入口（第 ③ 步）排在计划之后，
  计划为 0 时永远走不到，形成死循环。

修复后的行为（本文件钉住）：

1. 扫描完若"只读发现 + Adapter 报 ``TOOL_MISSING`` + 这些设备属于所选产品"，
   **自动先铺一次工具再重扫**（只补一次，不会形成循环）；
2. 补铺失败 / 重扫后仍认不出来 → 停下，并说清**正确**的原因与下一步；
3. 计划 0 台可刷时，提示要按真实原因给（缺工具 ≠ 型号选错）；
4. 设备页随「产品型号」选择**动态重过滤**（不必重扫）。

真机复核（2026-09-29，只读 + 工具铺到 ``/tmp/fwmanager/dist``）：
铺 ``ps3cli`` 后同一台机器立刻报出 2 张
``2230-18i / 1ff2:20a2:1ff2:0a21 / fw=2.10.0.6 / Ps3HBAAdapter``。
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

pytestmark = pytest.mark.failure_scenario

_PRODUCTS = """\
version: 1
products:
- model: 2230-18i
  vendor: Linkdata
  device_type: hba
  firmware_dir: hba/Linkdata/2230-18i
  tool: ps3cli
  pci_ids:
  - 1ff2:20a2:1ff2:0a21
- model: 9560-16i
  vendor: broadcom
  device_type: raid
  firmware_dir: raid/broadcom/9560-16i
  tool: storcli64
  pci_ids:
  - 1000:10e2:1000:4000
# 网卡这条是**在册**登记：本文件下面用 `_READONLY_NIC` 当"不属于本次点名的另一张卡"，
# 而设备页另有一条独立规则 —— **未**在表里登记（被注释 / 从未收录）的行默认藏起来
# （见 `test_device_page_unregistered_filter.py`）。不登记它就会撞上那条规则，
# "清空选择＝全量"这条断言测的就不再是它想测的东西了。
- model: I350
  vendor: intel
  device_type: nic
  firmware_dir: nic/intel/I350
  tool: sxecli
  pci_ids:
  - 8086:1521
"""

#: 只读发现（lspci 兜底）出来的 2230-18i：能显示卡名，但读不到版本、没有 Adapter。
_READONLY_2230 = {
    "host_id": "srv-003",
    "device_id": "d-0000_81_00_0",
    "pci_address": "0000:81:00.0",
    "device_type": "hba",
    "vendor": "linkdata",
    "model": "2230-18i",
    "pci_vendor_id": "1ff2",
    "pci_device_id": "20a2",
    "subsystem_vendor_id": "",
    "subsystem_device_id": "",
    "firmware_version": "",
    "pci_only": True,
    "planned": False,
}

#: 机器上另一张不属于所选产品的卡（Intel 网卡）：选 2230-18i 时不该被它触发补铺。
_READONLY_NIC = {
    **_READONLY_2230,
    "device_id": "d-0000_61_00_0",
    "pci_address": "0000:61:00.0",
    "device_type": "nic",
    "vendor": "intel",
    "model": "I350 Gigabit Network Connection",
    "pci_vendor_id": "8086",
    "pci_device_id": "1521",
}


def _adapter_failure(code: str, adapter: str = "Ps3HBAAdapter") -> dict:
    return {
        "host_id": "srv-003",
        "adapter_errors": [f"{adapter}: 厂商工具 ps3cli 不可用（未安装或不在 PATH）"],
        "adapter_error_codes": [code],
    }


@pytest.fixture()
def win(tmp_path: Path):
    """一个带真实产品表的 MainWindow（不连真主机、不起后台线程）。"""
    from PySide6.QtWidgets import QApplication

    import gui.main as gm
    from firmware_manager.catalog import load_catalog

    catalog_path = tmp_path / "products.yaml"
    catalog_path.write_text(_PRODUCTS, encoding="utf-8", newline="")
    catalog = load_catalog(catalog_path)

    QApplication.instance() or QApplication([])
    window = gm.MainWindow()
    window._catalog = catalog
    window._warns: list[str] = []
    window._warn = lambda message: window._warns.append(str(message))  # type: ignore[method-assign]
    # 选 2230-18i（真下拉，顺带把 `_filter_devices` 的范围判定也走一遍真链路）。
    window.products_combo.set_selected([catalog.get("linkdata::223018i").key])
    window._clear_log()
    return window


# ---------------------------------------------------------------------- #
# 1. 什么时候值得补铺工具
# ---------------------------------------------------------------------- #
def test_priming_is_needed_when_the_vendor_cli_is_missing(win) -> None:
    from firmware_manager.constants import ErrorCode

    win._last_scan_rows = [dict(_READONLY_2230)]
    win._scan_adapter_failures = [_adapter_failure(ErrorCode.TOOL_MISSING.value)]

    assert win._tool_priming_needed() is True


def test_priming_is_skipped_for_a_failure_that_copying_a_file_cannot_fix(win) -> None:
    """工具能跑、只是输出解析不了时，铺工具解决不了问题 —— 不该白传一遍。"""
    from firmware_manager.constants import ErrorCode

    win._last_scan_rows = [dict(_READONLY_2230)]
    win._scan_adapter_failures = [_adapter_failure(ErrorCode.DEVICE_NOT_FOUND.value)]

    assert win._tool_priming_needed() is False


def test_priming_is_skipped_when_the_readonly_devices_are_not_ours(win) -> None:
    """选 2230-18i、机上只有 Intel 网卡：把 ps3cli 铺过去也认不出网卡。"""
    from firmware_manager.constants import ErrorCode

    win._last_scan_rows = [dict(_READONLY_NIC)]
    win._scan_adapter_failures = [_adapter_failure(ErrorCode.TOOL_MISSING.value)]

    assert win._tool_priming_needed() is False


def test_priming_is_skipped_when_the_scan_had_no_readonly_devices(win) -> None:
    from firmware_manager.constants import ErrorCode

    win._last_scan_rows = [{**_READONLY_2230, "pci_only": False}]
    win._scan_adapter_failures = [_adapter_failure(ErrorCode.TOOL_MISSING.value)]

    assert win._tool_priming_needed() is False


# ---------------------------------------------------------------------- #
# 2. 接力顺序：先补铺工具 → 重扫 → 再计划
# ---------------------------------------------------------------------- #
def test_scan_finishes_into_priming_instead_of_an_empty_plan(win) -> None:
    """扫描完必须**先补铺工具**，而不是直接去生成一个必然 0 台可刷的计划。"""
    from firmware_manager.constants import ErrorCode

    calls: list[str] = []
    win._last_scan_rows = [dict(_READONLY_2230)]
    win._scan_adapter_failures = [_adapter_failure(ErrorCode.TOOL_MISSING.value)]
    win._auto_flash = True
    win._prime_tools_then_rescan = lambda: calls.append("prime")  # type: ignore[method-assign]
    win._wizard_auto_plan = lambda: calls.append("plan")  # type: ignore[method-assign]

    win._maybe_auto_advance()

    assert calls == ["prime"], "只读发现时直接去生成计划，只会得到一个 0 台可刷的空计划"


def test_priming_happens_only_once_per_oneclick(win) -> None:
    """补过一次之后（无论结果如何）都必须往下走计划 —— 不能铺工具→重扫→铺工具地循环。"""
    from firmware_manager.constants import ErrorCode

    calls: list[str] = []
    win._last_scan_rows = [dict(_READONLY_2230)]
    win._scan_adapter_failures = [_adapter_failure(ErrorCode.TOOL_MISSING.value)]
    win._auto_flash_tool_primed = True
    win._auto_flash = True
    win._prime_tools_then_rescan = lambda: calls.append("prime")  # type: ignore[method-assign]
    win._wizard_auto_plan = lambda: calls.append("plan")  # type: ignore[method-assign]

    win._maybe_auto_advance()

    assert calls == ["plan"]


def test_prime_distribute_relays_into_a_rescan_not_into_flashing(win) -> None:
    """补铺工具成功后的接力是**重扫**，不是第 ④ 步（那时连计划都还没有）。"""
    relays: list[object] = []
    rescans: list[str] = []
    win._wizard_distribute = lambda *, relay=None: (relays.append(relay), True)[1]  # type: ignore[method-assign]
    win._on_scan = lambda: rescans.append("scan")  # type: ignore[method-assign]

    win._prime_tools_then_rescan()
    assert relays == [win._on_prime_distribute_done], "接力必须挂到补铺这一次传送上"
    assert win._auto_flash is True, "重扫结束后还要接着走 ② 计划"

    win._last_distribute = {"ok": True, "failed_hosts": []}
    win._on_prime_distribute_done()
    assert rescans == ["scan"]


def test_prime_distribute_failure_stops_the_oneclick(win) -> None:
    """工具没铺出去就停下：目标机没有厂商 CLI 时扫描读不到版本，计划必然为空。"""
    rescans: list[str] = []
    win._wizard_distribute = lambda *, relay=None: False  # type: ignore[method-assign]
    win._on_scan = lambda: rescans.append("scan")  # type: ignore[method-assign]
    win._auto_flash_pending_distribute = True
    win._auto_flash = True

    win._prime_tools_then_rescan()

    assert rescans == []
    text = win.log_view.toPlainText()
    assert "在此停下" in text
    assert win._auto_flash is False
    assert win._auto_flash_pending_distribute is False, "残留接力标记会让下一次手动传送后自动开刷"
    assert win._auto_flash_tool_primed is False


def test_prime_distribute_worker_failure_also_stops(win) -> None:
    """Worker 跑完但某台主机失败：同样停下，不带着"半套工具"往下走。"""
    rescans: list[str] = []
    win._on_scan = lambda: rescans.append("scan")  # type: ignore[method-assign]
    win._auto_flash_pending_distribute = True
    win._last_distribute = {"ok": True, "failed_hosts": ["srv-003"]}

    win._on_prime_distribute_done()

    assert rescans == []
    assert "在此停下" in win.log_view.toPlainText()
    assert win._auto_flash_pending_distribute is False


# ---------------------------------------------------------------------- #
# 3. 计划为空时要说对原因
# ---------------------------------------------------------------------- #
def test_empty_plan_hint_blames_the_missing_cli_not_the_model(win) -> None:
    """0 台可刷 + 命中的是只读设备 → 提示必须是"缺厂商 CLI"，而不是"型号选错了"。"""
    from firmware_manager.constants import PlanAction

    class _Entry:
        action = PlanAction.UNSUPPORTED

    class _Doc:
        plans = [_Entry()]

    win._last_scan_rows = [dict(_READONLY_2230)]
    hint = win._empty_plan_hint(_Doc())

    assert "ps3cli" in hint, "要点名缺的是哪个工具"
    assert "固件及工具传送" in hint and "扫描设备" in hint, "要给可执行的下一步（按钮名）"
    assert "型号" not in hint.split("lspci")[0], "缺工具时不该让用户去改型号"


def test_empty_plan_hint_still_helps_when_the_model_really_is_wrong(win) -> None:
    """反向对照：没有只读设备、全是 NO_MATCH 时，仍然指向"核对型号"。"""
    from firmware_manager.constants import PlanAction

    class _Entry:
        action = PlanAction.NO_MATCH

    class _Doc:
        plans = [_Entry()]

    win._last_scan_rows = []
    hint = win._empty_plan_hint(_Doc())

    assert "厂商型号" in hint


def test_unplanned_reason_points_at_the_distribute_step_for_readonly_devices(win) -> None:
    """逐条原因里也要说清"只读发现"该怎么办（设备页 / 「日志」页都走它）。"""
    from firmware_manager.constants import DeviceType, HealthStatus, PlanAction
    from firmware_manager.core.models.device import Device

    device = Device(
        device_id="d-0000_81_00_0",
        host_id="srv-003",
        device_type=DeviceType.HBA,
        vendor="linkdata",
        model="2230-18i",
        pci_address="0000:81:00.0",
        adapter="PciFallback",
        health=HealthStatus.UNKNOWN,
    )
    product = win._catalog.get("linkdata::223018i")
    reason = win._unplanned_reason(PlanAction.UNSUPPORTED, product, device)

    assert "ps3cli" in reason and "固件及工具传送" in reason


# ---------------------------------------------------------------------- #
# 4. 设备页随产品选择动态重过滤
# ---------------------------------------------------------------------- #
def test_device_table_refilters_when_the_product_selection_changes(win) -> None:
    """改了「产品型号」就立刻按新选择重算设备表 —— 不必再扫一遍。"""
    win._last_scan_rows = [dict(_READONLY_2230), dict(_READONLY_NIC)]
    win._plan_document = None

    win._refresh_device_table_for_selection()
    assert win.devices_table.rowCount() == 1, "选了 2230-18i 时表里应只剩它那一台"

    win.products_combo.clear_selection()
    win._refresh_device_table_for_selection()
    assert win.devices_table.rowCount() == 2, "清空选择 = 全量，两台都要回来"


def test_device_table_is_left_alone_once_a_plan_exists(win) -> None:
    """计划生成后那张表是"计划视图"（含逐条结论），不该被选择变化冲掉。"""
    win._last_scan_rows = [dict(_READONLY_2230), dict(_READONLY_NIC)]
    win._plan_document = object()  # 只要非 None 即代表"表里是计划行"

    before = win.devices_table.rowCount()
    win._refresh_device_table_for_selection()

    assert win.devices_table.rowCount() == before


# ---------------------------------------------------------------------- #
# 5. 手动「① 扫描设备」也要有补铺机会（2026-10-11 现场）
#
# 现场：目标机上**其实有** sxecli，只是不在 /tmp/fwmanager/dist、也不在 PATH ——
# 工具探测只认这两处，于是照样报 TOOL_MISSING、设备退回 lspci 只读。
# 一键升级会自动补铺（①′），手动扫描以前什么都不做，用户就卡在"只有只读发现"。
# ---------------------------------------------------------------------- #
def _manual_prime(win, *, confirm: bool) -> list[tuple]:
    """跑一遍"手动扫描 → 补铺"，返回 `_prime_tools_then_rescan` 收到的关键字。"""
    from firmware_manager.constants import ErrorCode

    calls: list[tuple] = []
    win._last_scan_rows = [dict(_READONLY_2230)]
    win._scan_adapter_failures = [_adapter_failure(ErrorCode.TOOL_MISSING.value)]
    win._confirm_prime_tools = lambda tools: confirm  # type: ignore[method-assign]
    win._prime_tools_then_rescan = lambda **kwargs: calls.append(  # type: ignore[method-assign]
        tuple(sorted(kwargs.items()))
    )
    win._offer_tool_priming()
    return calls


def test_manual_scan_offers_to_prime_but_does_not_auto_plan(win) -> None:
    """手动扫描也要能补铺 —— 且补完**只重扫**，不自动接 ② 生成计划。

    「① 扫描设备」的下一步是"看结果"，不是"直接开刷"；只有一键升级那条链路
    才需要在补铺后接着走 ②。所以这里必须是 ``resume_auto=False``。
    """
    calls = _manual_prime(win, confirm=True)

    assert calls == [(("resume_auto", False),)], "手动路径补铺后不该自动接计划"


def test_manual_scan_skips_priming_when_the_user_says_no(win) -> None:
    """用户点「否」就真的不传 —— 「① 扫描设备」的契约是只读发现。"""
    calls = _manual_prime(win, confirm=False)

    assert calls == []
    assert "已跳过补铺" in win.log_view.toPlainText()
    assert win._auto_flash_tool_primed is False, "没补过，下一次扫描还要问"


def test_manual_scan_priming_is_offered_only_once(win) -> None:
    """补过一次之后不再问 —— 否则"扫描 → 补铺 → 重扫 → 又补铺"会转圈。"""
    from firmware_manager.constants import ErrorCode

    win._last_scan_rows = [dict(_READONLY_2230)]
    win._scan_adapter_failures = [_adapter_failure(ErrorCode.TOOL_MISSING.value)]
    win._auto_flash_tool_primed = True
    asked: list[str] = []
    win._confirm_prime_tools = lambda tools: (asked.append(tools), True)[1]  # type: ignore[method-assign]

    win._offer_tool_priming()

    assert asked == [], "补过之后不该再弹确认框"


def test_manual_scan_does_not_offer_when_copying_a_file_cannot_help(win) -> None:
    """工具在、只是认不出设备时不该问"要不要补铺" —— 铺了也没用。"""
    from firmware_manager.constants import ErrorCode

    win._last_scan_rows = [dict(_READONLY_2230)]
    win._scan_adapter_failures = [_adapter_failure(ErrorCode.DEVICE_NOT_FOUND.value)]
    asked: list[str] = []
    win._confirm_prime_tools = lambda tools: (asked.append(tools), True)[1]  # type: ignore[method-assign]

    win._offer_tool_priming()

    assert asked == []


def test_scan_done_offers_priming_only_outside_the_oneclick(win) -> None:
    """一键升级由 ①′ 自动补铺，不该再弹确认框（否则一次升级弹两次）。"""
    calls: list[str] = []
    payload = {"ok": True, "device_rows": [], "failures": [], "raw_logs": [], "hosts": 0}
    win._maybe_auto_advance = lambda: calls.append("auto")  # type: ignore[method-assign]
    win._offer_tool_priming = lambda: calls.append("offer")  # type: ignore[method-assign]

    win._auto_flash = True
    win._on_scan_done(dict(payload))
    assert calls == ["auto"], "一键升级里不该再问一次"

    calls.clear()
    win._auto_flash = False
    win._on_scan_done(dict(payload))
    assert calls == ["auto", "offer"], "手动扫描必须给补铺机会"


# ---------------------------------------------------------------------- #
# 6. 「只有 lspci 只读发现」的文案：按真实错误码分流 + 先肯定物理上联
#
# 旧文案一律说"最常见的原因是目标机上还没有 <工具>"，而设备退回 lspci 只读
# 有两个成因、下一步动作完全相反（铺工具 vs 改解析）—— 把两因写成单因，
# 现场照着做一遍白工。另一半是措辞：用户看到 lspci 里有卡，第一反应就是
# "物理上联明明没问题"。
# ---------------------------------------------------------------------- #
def test_readonly_reason_points_at_the_missing_tool_when_it_really_is_missing(win) -> None:
    """`TOOL_MISSING` → 铺工具（这是唯一"补铺能解决"的成因）。"""
    from firmware_manager.constants import ErrorCode

    win._scan_adapter_failures = [_adapter_failure(ErrorCode.TOOL_MISSING.value)]
    text = win._readonly_next_step(["srv-003"], "ps3cli")

    assert "还没有 ps3cli" in text
    assert "固件及工具传送" in text and "扫描设备" in text


def test_readonly_reason_does_not_send_the_user_to_distribute_when_the_tool_is_present(
    win,
) -> None:
    """`DEVICE_NOT_FOUND`（工具在、认不出设备）**不能说"去铺工具"** —— 那是白跑。"""
    from firmware_manager.constants import ErrorCode

    win._scan_adapter_failures = [_adapter_failure(ErrorCode.DEVICE_NOT_FOUND.value)]
    text = win._readonly_next_step(["srv-003"], "ps3cli")

    assert "已经在目标机上" in text
    assert "铺工具解决不了" in text
    assert "固件及工具传送" not in text


def test_readonly_reason_falls_back_when_the_scan_recorded_nothing(win) -> None:
    """没有错误码记录（老 Job / 直接调用的路径）时退回原来的"最常见原因"说法。"""
    win._scan_adapter_failures = []
    win._scan_failures = []
    text = win._readonly_next_step(["srv-003"], "ps3cli")

    assert "最常见的原因是目标机上还没有 ps3cli" in text


def test_readonly_next_step_shows_the_real_list_command_not_show_all(win) -> None:
    """DEVICE_NOT_FOUND 的"手跑一遍"提示必须用该工具**真实**的列设备命令。

    shcacli 的 IB 卡无 BDF，枚举走 ``ibstat``（与发现期 ``cmd_list`` 一字不差），
    旧文案一律 ``{tools} show all`` 给运维拼了一条不存在的命令（2026-10-12 现场）。
    """
    from firmware_manager.constants import ErrorCode

    win._scan_adapter_failures = [_adapter_failure(ErrorCode.DEVICE_NOT_FOUND.value)]
    text = win._readonly_next_step(["srv-003"], "shcacli")

    assert "`ibstat`" in text
    assert "shcacli show all" not in text


def test_adapter_failure_codes_are_read_per_host(win) -> None:
    """错误码按主机取 —— 一个 Job 里混着"装了工具"与"没装工具"两类机器时不能互相污染。"""
    from firmware_manager.constants import ErrorCode

    win._scan_adapter_failures = [
        _adapter_failure(ErrorCode.TOOL_MISSING.value),
        {**_adapter_failure(ErrorCode.DEVICE_NOT_FOUND.value), "host_id": "srv-004"},
    ]

    assert win._adapter_failure_codes("srv-003") == {ErrorCode.TOOL_MISSING.value}
    assert win._adapter_failure_codes("srv-004") == {ErrorCode.DEVICE_NOT_FOUND.value}
    assert win._adapter_failure_codes("srv-999") == set()


def test_unplanned_reason_acknowledges_the_pcie_link_is_healthy(win) -> None:
    """现场质疑（2026-10-11）：lspci 里明明有卡，文案却说"没有可刷写的 Adapter"。"""
    from firmware_manager.constants import DeviceType, HealthStatus, PlanAction
    from firmware_manager.core.models.device import Device

    win._scan_adapter_failures = [_adapter_failure("TOOL_MISSING", adapter="SxeNicAdapter")]
    device = Device(
        device_id="d-0000_41_00_0",
        host_id="srv-003",
        device_type=DeviceType.NIC,
        vendor="linkdata",
        model="1160-2X",
        pci_address="0000:41:00.0",
        adapter="PciFallback",
        health=HealthStatus.UNKNOWN,
    )
    product = win._catalog.get("linkdata::223018i")
    reason = win._unplanned_reason(PlanAction.UNSUPPORTED, product, device)

    assert "已被 lspci 枚举到" in reason and "PCIe 上联正常" in reason
    assert "ps3cli" in reason and "固件及工具传送" in reason
