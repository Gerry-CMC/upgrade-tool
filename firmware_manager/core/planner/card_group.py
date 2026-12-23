"""物理卡归组 —— 判定"同一张物理卡上的多个控制器"（§11.3 计划期）。

**为什么需要**（2026-09-30 现场，``JOB-20260930T014344-GERRY-PC-001``）：
Linkdata 2230-18i 在 PCI 上是 ``0000:81:00.0`` 与 ``0000:81:00.1`` 两个 function
（同 Serial Number ``P020100300000142``、同 Bus 129 / Device 0）。计划把两个控制器
拆成两条 UPGRADE，各自锁定基线 ``2.10.0.7``。执行时 c1 先跑，一次
``ps3cli /c1 download … ResetNow`` 之后**整卡**固件都变成 ``2.10.0.6``；
轮到 c0 时计划一致性校验读到 ``2.10.0.6 ≠ 2.10.0.7`` → 判 ``STALE_PLAN``。
拦截逻辑本身没错 —— 错的是"把一张卡拆成两条任务"。

判据（两条都要求 **同 host**；按可靠性排序）：

① **同 PCI 设备** —— ``pci_address`` 的 ``dddd:bb:dd`` 前缀相同。
   PCI 枚举的硬件事实：同一 PCI device 的多个 function 必然在同一块板卡的
   同一颗芯片上。**零误判**，本次现场即由此命中。
② **同序列号** —— ``serial`` 非空且相同，且 PCI vendor / device id 均非空且相同。
   用于覆盖"一块卡跨多个 PCI 设备"（多芯片卡，判据 ① 看不出来）。
   依赖厂商正确烧录序列号：现场若存在重复序列号会误合并，故必须同时要求
   PCI 型号一致 —— 宁可判不出来，也不拿序列号单独作数。

**保守原则（fail-safe）**：判不出来就**不合并**，各自独立成条。
漏合并只是退回旧行为（可能再被判 ``STALE_PLAN``，**可见且可修**）；
误合并会让另一张卡被静默跳过 —— 那是不可见的漏刷，代价高得多。
"""

from __future__ import annotations

from collections.abc import Sequence

from ...identity import controller_index_number, normalize_pci_address
from ..models.device import Device

__all__ = [
    "card_key_of",
    "controller_number",
    "group_by_physical_card",
    "pick_primary",
    "same_physical_card",
]


# ======================================================================
# 判据
# ======================================================================
def _pci_device_key(device: Device) -> str | None:
    """PCI 设备键 ``dddd:bb:dd``（**去掉 function**）—— 判据 ① 的输入。

    判据 ① 之所以可靠，是因为它直接来自 PCI 拓扑：function 是同一个 PCI device
    内部的分区，共享同一颗芯片。BDF 解析不出来（非法/缺失）时返回 ``None``，
    由判据 ② 兜底或干脆不合并。
    """
    raw = device.pci_address
    if not raw:
        return None
    try:
        bdf = normalize_pci_address(raw)
    except ValueError:
        return None
    return bdf.split(".", 1)[0]


def _serial_key(device: Device) -> str | None:
    """序列号键 —— 判据 ② 的输入。

    **三个字段缺一不可**（serial + PCI vendor id + PCI device id）：
    序列号单独作数时，厂商未烧号/重复烧号会让两张不同的卡被判成一张，
    而误合并的后果是"另一张卡被静默跳过"。要求型号也一致，把这种风险压到最低。
    """
    serial = (device.serial or "").strip().lower()
    vendor = (device.pci_vendor_id or "").strip().lower()
    model = (device.pci_device_id or "").strip().lower()
    if not serial or not vendor or not model:
        return None
    return f"{vendor}:{model}:{serial}"


def controller_number(device: Device) -> int | None:
    """逻辑索引里的数字（``c1`` → 1、``psw0`` → 0、``shca2`` → 2）；解析不出返回 ``None``。

    公开给计划期排序用：合并同卡条目时，``card_members`` 的排列顺序必须稳定
    （按控制器编号升序），否则同一份发现结果两次生成的 ``plan.yaml`` 会不一样，
    审计对账时看不出"变了什么"。

    **取数字委托给** :func:`~firmware_manager.identity.controller_index_number`
    —— 别在这里另写 ``^[a-z]*(\\d+)$``：多一份实现就会多一种"某些产品线解析不出来"
    的漂移（本文件曾经自带一份，Switch 的 ``psw0`` 靠它才勉强能排上序）。
    """
    return controller_index_number(device.controller_index_raw)


def same_physical_card(left: Device, right: Device) -> bool:
    """两个设备是否同一张物理卡（判据 ① ∪ ②）。"""
    if left.host_id != right.host_id:
        return False
    left_pci, right_pci = _pci_device_key(left), _pci_device_key(right)
    if left_pci is not None and left_pci == right_pci:
        return True
    left_serial, right_serial = _serial_key(left), _serial_key(right)
    return left_serial is not None and left_serial == right_serial


def card_key_of(device: Device) -> str | None:
    """单设备的物理卡键（**优先 PCI 设备，退化到序列号**）；判不出返回 ``None``。

    注意本函数只看**单个**设备，因此对"多芯片卡"只会给出它的 PCI 设备键，
    不会自动与另一颗芯片对上 —— 需要完整归组请用 :func:`group_by_physical_card`。
    """
    pci = _pci_device_key(device)
    if pci is not None:
        return f"pci:{device.host_id}:{pci}"
    serial = _serial_key(device)
    if serial is not None:
        return f"sn:{device.host_id}:{serial}"
    return None


# ======================================================================
# 归组
# ======================================================================
def group_by_physical_card(devices: Sequence[Device]) -> list[list[Device]]:
    """把设备按"物理卡"分组，**保持输入顺序**（组间与组内都是）。

    用并查集而非"算一个 key 再 groupby"：判据 ① 与 ② 是**两条独立的等价关系**，
    一条可能把 A、B 并到一起，另一条可能把 B、C 并到一起（多芯片卡上
    "两颗芯片各有 function 兄弟、又共享序列号"），单键分组会漏掉这种传递闭包。

    合并顺序即输入顺序：先出现的设备所在组排在前面，组内也按输入顺序。
    这一点是刻意的 —— 计划条目的顺序要稳定可复核，不能随字典遍历顺序漂移。
    """
    items = list(devices)
    parent = list(range(len(items)))

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]  # 路径压缩
            node = parent[node]
        return node

    def union(a: int, b: int) -> None:
        root_a, root_b = find(a), find(b)
        if root_a == root_b:
            return
        # 小编号做根：保证"组内首个出现的设备"就是根，输出顺序因此等于输入顺序。
        parent[max(root_a, root_b)] = min(root_a, root_b)

    for picker in (_pci_device_key, _serial_key):
        first_seen: dict[tuple[str, str], int] = {}
        for index, device in enumerate(items):
            key = picker(device)
            if key is None:
                continue
            bucket = (device.host_id, key)
            anchor = first_seen.get(bucket)
            if anchor is None:
                first_seen[bucket] = index
            else:
                union(anchor, index)

    grouped: dict[int, list[Device]] = {}
    for index, device in enumerate(items):
        grouped.setdefault(find(index), []).append(device)
    return [grouped[root] for root in sorted(grouped)]


def pick_primary(members: Sequence[Device]) -> Device:
    """选主控制器 —— 逻辑索引数字最小者；都没有索引时取 ``device_id`` 字典序最小者。

    确定性是硬要求：同一份发现结果跑两次必须选出同一个主控制器，否则
    ``device_id``（进 ``plan.yaml``、进 ``upgrades_tasks`` 主键）会来回变，
    断点恢复与报告对账全部对不上。故第二排序键用 ``device_id`` 而不是"第一个出现"。
    """
    if not members:
        msg = "pick_primary 需要至少一个成员设备"
        raise ValueError(msg)

    def sort_key(device: Device) -> tuple[int, int, str]:
        number = controller_number(device)
        if number is None:
            return (1, 0, device.device_id or "")
        return (0, number, device.device_id or "")

    return min(members, key=sort_key)
