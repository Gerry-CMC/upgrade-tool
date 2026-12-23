"""全量发现按 ``lspci`` **预筛设备类型**：不在场的类型整族跳过（2026-10-03）。

**动机**：``_DISCOVERY_ORDER`` 五类全跑时，每台机器要构造 7 个 Adapter，各跑
``detect`` + ``discover``。每个 Adapter 是 3 次 SSH 往返（``test -x`` 探已分发工具目录
+ 版本命令 + 列表命令），而**工具缺失时 ``detect`` 照样要付一次往返** ——
一台只有 RAID 卡的机器原本要为 NIC / IB / SWITCH 白付 9 次往返。

**修法**：开局一次 ``lspci`` 得出"这台机器上实际插着哪几类设备"，只对在场的类型
构造 Adapter。判据与只读定名**同源**（都走 ``_row_device_type``），
探测结果被 ``_lspci_probe`` 缓存下来给只读兜底复用 —— 不会跑第二条 ``lspci``。

**三条 fail-open 铁律**（本文件逐条钉住，任一不满足就退回全量）：

1. **本次要跑的 Adapter 不足两个** → 不预筛。一个 Adapter 本来就只有 1~2 次往返，
   预筛省不下什么，却要多付一次 ``lspci``。（V1.27 之前这条卡的是"调用方有没有收窄过"，
   于是"选了 3 个产品型号"也白白放弃预筛；现在按**实际要跑的 Adapter 数**判断。）
2. **``lspci`` 没跑通** → 不预筛。通道都不通时任何"这台机器上有什么"的结论都不可信。
3. **一行候选都没解析出来** → 不预筛。空集既可能是"真没卡"，也可能是"输出没解析出来"，
   两者分不开时绝不能据此把全部 Adapter 跳过 —— 那正是"静默漏掉一台真实设备"。
"""

from __future__ import annotations

import pytest

from firmware_manager.adapters.registry import ensure_adapters_loaded
from firmware_manager.config import Settings
from firmware_manager.constants import DeviceType
from firmware_manager.core.discovery.engine import (
    _DISCOVERY_ORDER,
    DiscoveryEngine,
    _row_device_type,
)
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.host import Host
from firmware_manager.pci_catalog import PciCatalog

pytestmark = pytest.mark.failure_scenario


# ---------------------------------------------------------------------- #
# 夹具
# ---------------------------------------------------------------------- #
def _row(
    bdf: str,
    *,
    cls: str,
    device_type: str | None,
    vendor: str = "1000",
    device: str = "10e2",
) -> dict[str, str]:
    """一条 ``lspci`` 候选行（字段形状与 ``parse_lspci_mm`` 输出一致）。"""
    return {
        "bdf": bdf,
        "device_type": device_type,
        "pci_vendor_id": vendor,
        "pci_device_id": device,
        "subsystem_vendor_id": "",
        "subsystem_device_id": "",
        "description": f"card at {bdf}",
        "class_code": cls,
        "class_label": "",
    }


_RAID_ROW = _row("0000:3b:00.0", cls="0104", device_type="raid")
_HBA_ROW = _row("0000:5e:00.0", cls="0107", device_type="hba")
_NIC_ROW = _row("0000:41:00.0", cls="0200", device_type="nic", vendor="8086", device="1521")
_BRIDGE_ROW = _row("0000:00:01.0", cls="0604", device_type=None, vendor="1022", device="14a4")

#: 全量发现时会被构造的全部 Adapter（MockAdapter 只在仿真主机上参与）。
_ALL_REAL_ADAPTERS = frozenset(
    {
        "LinkdataRAIDAdapter",
        "BroadcomRAIDAdapter",
        "Ps3HBAAdapter",
        "BroadcomHBAAdapter",
        "SxeNicAdapter",
        "Sxe2NicAdapter",
        "SugonIBAdapter",
        "Ps3SwitchAdapter",
    }
)


def _engine(**kwargs) -> DiscoveryEngine:
    ensure_adapters_loaded()  # 注册表是懒加载的，不触发就只剩 mock
    return DiscoveryEngine(
        host=Host(id="srv-001", address="10.0.0.1", username="root", password="pw"),
        settings=Settings(),
        # 空目录：类型只由 class code 决定，用例结果完全确定、不读现场配置表。
        pci_catalog=PciCatalog(),
        **kwargs,
    )


class _RecordingAdapter:
    """只记录"被构造过"；``detect`` / ``discover`` 恒成功但**不产出设备**。"""

    def __init__(self, name: str, built: list[str]) -> None:
        self.name = name
        built.append(name)

    def detect(self) -> AdapterResult:
        return AdapterResult.ok(message="ok", payload={"tool_version": "1.0"})

    def discover(self) -> AdapterResult:
        return AdapterResult.ok(message="ok", payload={"devices": []})


def _run(engine: DiscoveryEngine, rows, *, probed: bool = True):
    """跑一次**真实** ``_run_discovery``，返回 ``(构造过的 Adapter 名, 结果)``。"""
    built: list[str] = []
    engine._lspci_probe = lambda: (list(rows), probed)
    engine._build_adapter = lambda name, get: (
        _RecordingAdapter(name, built),
        None,
    )
    return built, engine._run_discovery()


# ---------------------------------------------------------------------- #
# 1) 主行为：不在场的类型整族跳过
# ---------------------------------------------------------------------- #
def test_prescreen_skips_types_absent_from_the_bus() -> None:
    """机器上只有一张 RAID 卡 → RAID 的两个实现 + **Switch**（恒探测），HBA/NIC/IB 不探。

    Switch 必须一起构造：它是 PCIe 桥（``0604``），lspci class 探测看不见它，
    "不在 present 里"**不能**推出"机器上没有 Switch"（见
    :func:`_lspci_undetectable_types`）。硬要裁掉它就会静默漏发现（2026-10-22 修复）。

    负向验证：把 ``_run_discovery`` 里的 ``candidate_types`` 换回 ``self._device_types``
    （= 本优化之前的行为），本用例立刻变红（7 个 Adapter 全被构造）。
    """
    built, result = _run(_engine(), [_RAID_ROW])

    assert set(built) == {"BroadcomRAIDAdapter", "LinkdataRAIDAdapter", "Ps3SwitchAdapter"}, built
    assert result.is_success
    assert result.payload["prescreen"]["active"] is True
    assert result.payload["prescreen"]["present_types"] == ["raid"]


def test_prescreen_keeps_every_type_that_is_present() -> None:
    """在场两类（RAID + NIC）→ 两类的实现都跑，其余三类跳过。"""
    built, _ = _run(_engine(), [_RAID_ROW, _NIC_ROW])

    assert set(built) == {
        "BroadcomRAIDAdapter",
        "LinkdataRAIDAdapter",
        "SxeNicAdapter",
        "Sxe2NicAdapter",
        "Ps3SwitchAdapter",
    }, built


def test_prescreen_reports_which_types_it_skipped() -> None:
    """被跳过的类型要如实带出去 —— "为什么这台机器没扫 NIC" 的第一手依据。"""
    _, result = _run(_engine(), [_RAID_ROW])

    info = result.payload["prescreen"]
    assert info["active"] is True
    assert info["present_types"] == ["raid"]
    # switch **不在** skipped 里：lspci 证伪不了它，只能是"恒探测"而不是"被裁掉"。
    assert set(info["skipped_types"]) == {"hba", "nic", "ib"}
    assert info["always_probed_types"] == ["switch"]


def test_prescreen_leaves_unclassifiable_rows_out_of_the_picture() -> None:
    """``0604``（PCIe 桥）既不是 RAID 也不是 NIC —— 它不该让任何类型"被判定为在场"。"""
    built, _ = _run(_engine(), [_RAID_ROW, _BRIDGE_ROW])

    assert set(built) == {"BroadcomRAIDAdapter", "LinkdataRAIDAdapter", "Ps3SwitchAdapter"}, built


def test_switch_is_probed_even_though_lspci_cannot_see_it() -> None:
    """lspci 看不见 Switch（PCIe 桥 ``0604``）→ 预筛必须**恒探测**它，不得裁掉。

    这是 2026-10-22 修复的 P0：此前 ``candidate_types`` 只留 ``present_types``，
    而 Switch 永远不在其中 —— 机器上只要有任一张 RAID/NIC/IB，Switch 就被静默跳过。
    负向验证：把候选过滤换回"只留 present"，本用例立刻变红。
    """
    built, result = _run(_engine(), [_RAID_ROW])

    assert "Ps3SwitchAdapter" in built, "Switch 必须恒被探测（lspci 证伪不了它）"
    info = result.payload["prescreen"]
    assert "switch" not in info["skipped_types"]
    assert "switch" in info["always_probed_types"]


# ---------------------------------------------------------------------- #
# 2) fail-open 铁律一：要跑的 Adapter 不足两个就不预筛
# ---------------------------------------------------------------------- #
def test_prescreen_is_off_when_only_one_adapter_would_run() -> None:
    """只按 Adapter 收窄到**一个**实现（GUI 选了单个产品型号）→ 不预筛。

    一个 Adapter 本来就只有 1~2 次往返，预筛省不下什么，却要多付一次 lspci。
    """
    engine = _engine(adapter_names=("BroadcomHBAAdapter",))
    engine._lspci_probe = lambda: pytest.fail("只有一个 Adapter 时不该再跑 lspci 预筛")

    assert engine._prescreen_types() == (None, [])


def test_prescreen_runs_when_the_caller_narrowed_to_several_adapters() -> None:
    """收窄到**多个**实现（选了多个产品型号）时**要**预筛 —— V1.27 起的新口径。

    旧口径是"调用方收窄过就一律不预筛"，于是"选了 3 个产品型号"也白白放弃预筛。
    现在按**实际要跑的 Adapter 数**判断：> 1 就值得付那一次 ``lspci``。
    负向验证：把 ``_adapter_count_to_probe() <= 1`` 改回
    ``self._device_types != _DISCOVERY_ORDER or self._adapter_names is not None``
    → 本用例立刻红。
    """
    engine = _engine(device_types=(DeviceType.RAID, DeviceType.HBA))
    engine._lspci_probe = lambda: ([_RAID_ROW], True)

    present, skipped = engine._prescreen_types()

    assert present == frozenset({DeviceType.RAID}), present
    assert skipped == ["hba"], skipped


def test_prescreen_is_off_for_an_empty_selection() -> None:
    """一个 Adapter 都挑不出来（收窄到的名字在注册表里不存在）时同样不预筛。"""
    engine = _engine(adapter_names=("NoSuchAdapter",))
    engine._lspci_probe = lambda: pytest.fail("没有 Adapter 要跑时不该跑 lspci 预筛")

    assert engine._prescreen_types() == (None, [])


def test_narrowed_to_several_types_still_keeps_types_the_bus_shows() -> None:
    """收窄到 RAID+HBA、且两个类型**都在总线上** → 两个都要探（预筛不该多减一层）。"""
    engine = _engine(device_types=(DeviceType.RAID, DeviceType.HBA))
    built, _ = _run(engine, [_RAID_ROW, _HBA_ROW])

    assert "BroadcomHBAAdapter" in built, built


def test_prescreen_narrows_a_selected_scope_the_bus_does_not_show() -> None:
    """收窄到 RAID+HBA，但机器上只有 RAID → HBA 的实现不再被构造（V1.27 新口径）。

    这是**刻意的**行为变化：机器上确实没有 HBA 卡时，去探 ``storcli64`` 的 HBA 实现
    纯属白花往返。风险边界与全量预筛同源（见 ``_prescreen_types`` 的"已知边界"）——
    真能被厂商 CLI 刷、却连 class code 都认不出的卡，把它的 PCI ID 登记进
    ``products.yaml`` / 固件 Manifest 即可重新入列。
    """
    engine = _engine(device_types=(DeviceType.RAID, DeviceType.HBA))
    built, _ = _run(engine, [_RAID_ROW])

    assert "BroadcomHBAAdapter" not in built, built
    assert "BroadcomRAIDAdapter" in built, built


def test_selected_scope_with_nothing_on_the_bus_falls_back_to_full_scan() -> None:
    """收窄到的类型在总线上一个都没有 → **回退全量**，绝不把机器判成"没有设备"。

    这条是 `wanted or _DISCOVERY_ORDER` 兜底存在的理由，预筛常态化之后更要守住。
    """
    engine = _engine(device_types=(DeviceType.RAID, DeviceType.HBA))
    built, _ = _run(engine, [_NIC_ROW])

    assert set(built) == _ALL_REAL_ADAPTERS, built


# ---------------------------------------------------------------------- #
# 3) fail-open 铁律二 / 三：探测不通、或一行都没解析出来
# ---------------------------------------------------------------------- #
def test_prescreen_fails_open_when_lspci_did_not_run() -> None:
    """``lspci`` 没跑通（多为 SSH 不通）→ 不预筛，退回全量（宁可多扫一轮）。"""
    built, result = _run(_engine(), [], probed=False)

    assert set(built) == _ALL_REAL_ADAPTERS, built
    assert result.payload["prescreen"]["active"] is False


def test_prescreen_fails_open_when_no_candidate_row_was_parsed() -> None:
    """``lspci`` 跑通但一行候选都没有 → 不预筛。

    "真没卡"与"这台机器的输出没解析出来"分不开时，**绝不能**把全部 Adapter 跳过 ——
    那会把一台真有卡的机器静默判成"没有设备"。负向验证：去掉 ``_prescreen_types``
    里 ``if not present: return None, []`` 这一条，本用例立刻变红（built 为空）。
    """
    built, result = _run(_engine(), [], probed=True)

    assert set(built) == _ALL_REAL_ADAPTERS, built
    assert result.payload["prescreen"]["active"] is False


def test_prescreen_is_off_for_simulation_hosts() -> None:
    """仿真主机没有真硬件、lspci 也连不上 → 不预筛（MockAdapter 只看内存里的数据）。"""
    engine = DiscoveryEngine(
        host=Host(
            id="mock-1",
            address="10.0.0.9",
            username="root",
            password="pw",
            product_hint="mock",
        ),
        settings=Settings(),
        pci_catalog=PciCatalog(),
    )
    engine._lspci_probe = lambda: pytest.fail("仿真主机不该跑 lspci")

    built, _ = _run(engine, [])

    assert "MockAdapter" in built, built


# ---------------------------------------------------------------------- #
# 4) 一次发现里 lspci 只跑一遍（预筛与只读兜底共用同一份结果）
# ---------------------------------------------------------------------- #
def test_lspci_is_probed_only_once_per_discovery() -> None:
    """预筛先跑过，只读兜底直接复用缓存 —— 否则同一条只读命令会被跑两遍。"""
    engine = _engine()
    calls: list[int] = []

    def _fake() -> tuple[list[dict[str, str]], bool]:
        calls.append(1)
        return [_RAID_ROW], True

    engine._probe_lspci = _fake

    first = engine._lspci_probe()
    second = engine._lspci_probe()

    assert len(calls) == 1
    assert first == second


# ---------------------------------------------------------------------- #
# 5) 判据同源：预筛与定名必须对同一行给出同一个类型
# ---------------------------------------------------------------------- #
def test_prescreen_and_naming_agree_on_every_row() -> None:
    """``_present_device_types`` 认定的类型集，必须等于 ``_lspci_devices`` 定出来的类型集。

    两处各写一份判据的代价是"预筛说这台机器没有 RAID、定名却把同一行认成 RAID" ——
    自相矛盾且只在现场暴露。
    """
    rows = [_RAID_ROW, _HBA_ROW, _NIC_ROW, _BRIDGE_ROW]
    engine = _engine()

    named = {device.device_type for device in engine._lspci_devices(rows)}

    assert named == engine._present_device_types(rows)
    assert named == {DeviceType.RAID, DeviceType.HBA, DeviceType.NIC}


def test_row_device_type_prefers_the_catalog_declaration_over_the_class_code() -> None:
    """目录声明优先于 class code —— 三模 HBA 被报成 RAID 时靠它纠正。"""

    class _Entry:
        device_type = "hba"

    # class code 说是 raid，目录声明说是 hba → 以目录为准（权威来源）
    assert _row_device_type(_RAID_ROW, _Entry()) is DeviceType.HBA
    # 没有目录条目 → 退回 class code 推出的类型
    assert _row_device_type(_RAID_ROW, None) is DeviceType.RAID
    assert _row_device_type(_NIC_ROW, None) is DeviceType.NIC
    # 两处都说不出来 → None（调用方跳过该行，不猜）
    assert _row_device_type(_BRIDGE_ROW, None) is None


def test_discovery_order_is_still_the_full_five_types() -> None:
    """正对照：预筛是"过滤"，不是"改顺序" —— 全量顺序本身不变。"""
    assert tuple(item.value for item in _DISCOVERY_ORDER) == (
        "raid",
        "hba",
        "nic",
        "ib",
        "switch",
    )
