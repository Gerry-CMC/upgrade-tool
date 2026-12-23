"""第 2 步固件表的**纯决策逻辑**：表格指纹、能否只追加、生效方式档位、重启提示。

与 :mod:`gui.firmware_table` 那种"再塞一个 Mixin"的做法不同，这里**不引入新的 ``self``**：
全部是接收参数、返回值的纯函数，``gui/refresh.py`` 只保留两三行的委托方法。
这样拆出来有两个实打实的好处：

* ``gui/refresh.py`` 回落到行数预算以内（结构棘轮见 ``tests/test_module_size_budget.py``），
  而不必去抬那个"只许缩不许长"的预算；
* 这些判断**可以脱离 Qt 单独测**（``tests/test_firmware_table_state.py``）——
  "勾选只增不减时能不能只追加新行"本来就是纯数据问题，不该非要建一个窗口才能验证。

为什么不再加一个 Mixin：``docs/复杂度欠账.md`` 明确写了 ``WizardMixin`` / ``BuildMixin`` /
``RefreshMixin`` 已经把"按 Mixin 拆"这条路走到头，再拆一个只是把 ``self`` 耦合换个地方记。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

__all__ = [
    "activation_cell_text",
    "activation_severity",
    "can_append_rows",
    "reboot_tooltip",
    "table_stamp",
]


#: 生效方式的严苛档位：数字越大越"普通重启不够用"。
#: AC 完全掉电(4) > 断电冷启动(3) > 需重启(2) > 热生效(1) > 未声明(0)。
#: AC 排在冷启动之上：它连"平台下发 chassis power cycle"这条都不成立，必须现场拔电
#: （2026-10-23）。
SEVERITY_AC = 4
SEVERITY_COLD = 3
SEVERITY_REBOOT = 2
SEVERITY_HOT = 1
SEVERITY_UNKNOWN = 0


def activation_severity(activation: Any) -> int:
    """生效方式按"普通重启够不够"排严：同升时这一列要按**最严**的那个说。"""
    from firmware_manager.constants import Activation
    from firmware_manager.core.activation import needs_ac_power_cycle, needs_power_cycle

    if activation is None:
        return SEVERITY_UNKNOWN
    if needs_ac_power_cycle(activation):
        return SEVERITY_AC
    if needs_power_cycle(activation):
        return SEVERITY_COLD
    return SEVERITY_REBOOT if activation is Activation.REBOOT_REQUIRED else SEVERITY_HOT


def activation_cell_text(activation: Any) -> str:
    """「生效方式」格的展示文本（单列与同升两格共用一份，禁止各写各的）。

    用**短**标签（:func:`~firmware_manager.core.activation.activation_short_label`）：
    同升时这一格要并排放下两个组件，长标签（带括号补充语）会把单元格撑爆
    （2026-10-19 现场）；完整文案由 tooltip 承载。
    """
    from firmware_manager.core.activation import activation_short_label, needs_cold_boot

    label = activation_short_label(activation)
    return f"⚠ {label}" if needs_cold_boot(activation) else label


def table_stamp(
    products: Sequence[Any],
    component: object,
    root: object,
    versions: Mapping[str, str],
    versions_cpld: Mapping[str, str],
) -> tuple[Any, ...]:
    """当前选择对应的"表格长相"指纹（见 :func:`can_append_rows`）。

    指纹里放的是**决定单元格内容**的四样东西：产品序列、升级组件、固件仓库根、
    两组已选版本（**取副本**：字典在铺表过程中还会被回写）。
    比对时只看**已有行对应的那些键**，理由见 :func:`can_append_rows`。
    """
    return (
        tuple(product.key for product in products),
        str(component),
        str(root) if root is not None else "",
        dict(versions),
        dict(versions_cpld),
    )


def can_append_rows(
    previous: tuple[Any, ...] | None, stamp: tuple[Any, ...], row_count: int
) -> bool:
    """本次刷新能否只**追加**新行（而不是整表重建）。

    四个条件同时成立才行：

    1. 上一轮刷新留下了指纹；
    2. 组件与仓库根没变；
    3. 新产品序列是旧序列的**前缀扩展**（只在末尾追加），且表格行数正好等于
       旧序列长度 —— 行数对不上说明表格被别处清过，重建更安全；
    4. **已有行**的已选版本没变（新行补默认版本不算变，见下）。

    取消勾选（序列变短或中间被删）一律走重建：删除中间行会让行号映射整体错位，
    而那正是"改版本只重画那一行"所依赖的东西。
    """
    if previous is None:
        return False
    old_keys = previous[0]
    new_keys = stamp[0]
    if len(new_keys) <= len(old_keys):
        return False
    if new_keys[: len(old_keys)] != old_keys:
        return False
    if previous[1] != stamp[1] or previous[2] != stamp[2]:
        return False
    # 版本字典只比**已有行的那几个键**：勾第 N 个型号时会先给它补一条默认版本，
    # 整字典因此必然不等；但那只影响新行，已有行一个字都不会变。
    for before, after in ((previous[3], stamp[3]), (previous[4], stamp[4])):
        if any(before.get(key) != after.get(key) for key in old_keys):
            return False
    return row_count == len(old_keys)


def reboot_tooltip(
    activation: Any,
    *,
    ac_power_off_timeout: int,
    reboot_timeout: int,
) -> str:
    """「机器是否重启」下拉的 tooltip（含固件声明的生效方式补充说明）。

    它与「生效方式」列是同一次决策的两个面：刷之前就要让人看见"普通重启够不够"。
    这段文案**必须由数据算出来**（声明是 AC 掉电还是冷启动，说的注意事项不一样），
    所以放在这里而不是写死在建表代码里。
    """
    from firmware_manager.core.activation import (
        activation_notice,
        needs_ac_power_cycle,
        needs_power_cycle,
    )

    tip = (
        "本产品的机器在**所有**设备固件刷完后，是否最后统一重启一次。\n"
        "选「是」：重启期间该机状态显示「重启中」，进度不满 100%，"
        "重启完成并验证通过才算成功。\n"
        "选「否」：全程不重启（适用于固件刷完即生效、或不便停机的机器）。\n"
        "该选择以操作员为准，覆盖固件自带的“需重启”声明。\n"
        "⚠ 一台机器上插了多个产品时：**只要有任意一个产品选了「否」，"
        "这台机器就整机不重启**（重启是整机动作，不可能只为其中一张卡重启）。\n"
        "要让某台机器重启，请把它上面的**全部**产品都选「是」。"
    )
    notice = activation_notice(
        activation,
        ac_power_off_timeout=ac_power_off_timeout,
        reboot_timeout=reboot_timeout,
    )
    if not notice:
        return tip
    tip += f"\n\n⚠ 固件声明：{notice}"
    if needs_ac_power_cycle(activation):
        tip += (
            "\n留意：选「是」时平台**不会下发任何重启/冷启动命令**，"
            "而是提示现场拔掉全部 AC 电源：等拔电与等回环是**两段独立预算**，"
            "确认主机离线后回环等待重新起算满额（与自动重启口径一致）。\n"
            "执行期间状态列显示的是「等待AC掉电」（不是「重启中」），"
            "页面底部「AC掉电等待」会显示已经等了多久、以及当前那一段的上限。"
        )
    elif needs_power_cycle(activation):
        tip += (
            "\n留意：选「是」只会做一次**普通重启**（shutdown -r），"
            "而本型号必须**断电冷启动** —— 普通重启做完版本照样不会变。"
        )
    return tip


def selected_component_versions(
    product: Any,
    component: str,
    versions: Mapping[str, str],
    versions_cpld: Mapping[str, str],
) -> tuple[tuple[Any, str], ...]:
    """该产品**当前要刷**的组件及其已选版本（顺序恒为 CPLD → 固件）。

    同升时返回两项。它是"这一行到底刷什么"的唯一口径 —— 表格、门禁、生成计划
    都从这里取；三处各算一遍，算岔了就是错刷。
    """
    from firmware_manager.constants import Component, components_of_selection

    picked: list[tuple[Any, str]] = []
    for item in components_of_selection(component):
        store = versions_cpld if item is Component.CPLD else versions
        version = store.get(product.key)
        if version:
            picked.append((item, version))
    return tuple(picked)


def inventory_host_count(
    path: Path, cache: tuple[Path, tuple[int, int], int] | None
) -> tuple[int | None, tuple[Path, tuple[int, int], int] | None]:
    """主机清单里的台数，返回 ``(台数, 新缓存)``；读不到台数为 ``None``。

    **为什么带缓存**：这个数只用来在摘要行里显示「（N 台）」，而摘要行每勾选一个
    产品型号就重画一次。``InventoryEditor`` 每次都把整份 YAML 读进来解析 ——
    几十台清单时 21 ms / 次，勾十几个型号就是几百毫秒的纯浪费（2026-10-29 实测）。

    守卫用 ``(mtime_ns, size)``：编辑主机清单、导入 Excel、手工改文件都会改这两样，
    所以"改完看不见新台数"不会发生；而它**只影响显示**，读不到就当没有（不反噬刷新）。
    """
    try:
        info = path.stat()
    except OSError:
        return None, cache
    stamp = (info.st_mtime_ns, info.st_size)
    if cache is not None and cache[0] == path and cache[1] == stamp:
        return cache[2], cache
    try:
        from firmware_manager.inventory import InventoryEditor

        count: int | None = len(InventoryEditor(path).drafts())
    except Exception:
        return None, cache
    if count is None:
        return None, cache
    return count, (path, stamp, count)
