"""第 2 步固件表的**纯决策函数**（``gui/firmware_table_state.py``）。

这些判断原先散在 ``RefreshMixin`` 里，只能"建一个窗口再点几下"才能测。抽成纯函数
之后可以逐条钉边界 —— 尤其是"追加快路径"那四个条件，写错任何一条都不会崩，
只会让界面**悄悄少更新一行**，是最难靠肉眼发现的一类问题。

负向验证：把 ``can_append_rows`` 里"已有行版本没变"那条循环删掉 →
``test_a_version_change_on_an_existing_row_blocks_appending`` 变红；
把 ``inventory_host_count`` 的戳记守卫删掉 → ``test_host_count_cache_follows_the_file`` 变红。
"""

from __future__ import annotations

from pathlib import Path

from gui.firmware_table_state import (
    activation_cell_text,
    activation_severity,
    can_append_rows,
    inventory_host_count,
    reboot_tooltip,
    selected_component_versions,
    table_stamp,
)


class _Product:
    def __init__(self, key: str) -> None:
        self.key = key


# ---------------------------------------------------------------------- #
# 指纹与"能不能只追加"
# ---------------------------------------------------------------------- #
def _stamp(keys, *, component="firmware", root="/fw", versions=None, cpld=None):
    return table_stamp(
        [_Product(k) for k in keys],
        component,
        root,
        versions or {},
        cpld or {},
    )


def test_appending_needs_a_previous_stamp() -> None:
    """第一次铺表没有指纹可比 —— 必须整表重建（不能"追加到空表"）。"""
    assert can_append_rows(None, _stamp(["a"]), 0) is False


def test_appending_requires_a_prefix_extension() -> None:
    """只认**末尾追加**：变短、或中间被删，一律重建。"""
    previous = _stamp(["a", "b"])

    assert can_append_rows(previous, _stamp(["a", "b", "c"]), 2) is True
    assert can_append_rows(previous, _stamp(["a", "b"]), 2) is False, "没变长不该走快路径"
    assert can_append_rows(previous, _stamp(["a"]), 1) is False, "变短必须重建"
    assert can_append_rows(previous, _stamp(["a", "c"]), 2) is False, "中间被删必须重建"
    assert can_append_rows(previous, _stamp(["b", "a", "c"]), 2) is False, "顺序变了必须重建"


def test_appending_requires_the_table_to_have_exactly_the_old_row_count() -> None:
    """行数对不上说明表格被别处清过 —— 重建更安全。"""
    previous = _stamp(["a", "b"])
    assert can_append_rows(previous, _stamp(["a", "b", "c"]), 1) is False
    assert can_append_rows(previous, _stamp(["a", "b", "c"]), 5) is False


def test_a_component_or_repository_change_blocks_appending() -> None:
    """换了「升级组件」或仓库根，已有行的下拉与生效方式格都要重画。"""
    previous = _stamp(["a", "b"])

    assert can_append_rows(previous, _stamp(["a", "b", "c"], component="cpld"), 2) is False
    assert can_append_rows(previous, _stamp(["a", "b", "c"], root="/other"), 2) is False


def test_a_version_change_on_an_existing_row_blocks_appending() -> None:
    """**已有行**的版本一变就必须整表重建（这是追加快路径最容易踩的坑）。"""
    previous = _stamp(["a", "b"], versions={"a": "1.0", "b": "1.0"})

    bumped = _stamp(["a", "b", "c"], versions={"a": "9.9", "b": "1.0"})
    assert can_append_rows(previous, bumped, 2) is False

    bumped_cpld = _stamp(["a", "b", "c"], versions={"a": "1.0", "b": "1.0"}, cpld={"a": "9.9"})
    assert can_append_rows(previous, bumped_cpld, 2) is False, "CPLD 版本变了同样要重建"


def test_a_default_version_for_the_new_row_does_not_block_appending() -> None:
    """只给**新行**补默认版本不算变化 —— 否则追加快路径永远走不到。"""
    previous = _stamp(["a", "b"], versions={"a": "1.0", "b": "1.0"})
    extended = _stamp(["a", "b", "c"], versions={"a": "1.0", "b": "1.0", "c": "1.0"})

    assert can_append_rows(previous, extended, 2) is True


# ---------------------------------------------------------------------- #
# 生效方式：档位与展示文本
# ---------------------------------------------------------------------- #
def test_severity_ranks_ac_above_a_plain_cold_boot() -> None:
    """AC 完全掉电比"断电冷启动"更严：它连平台下发 chassis power cycle 都不成立。"""
    from firmware_manager.constants import Activation

    assert activation_severity(None) == 0
    assert activation_severity(Activation.HOT_APPLY) == 1
    assert activation_severity(Activation.REBOOT_REQUIRED) == 2
    assert activation_severity(Activation.POWER_CYCLE_REQUIRED) == 3
    assert activation_severity(Activation.AC_POWER_CYCLE_REQUIRED) == 4


def test_cell_text_flags_a_cold_boot() -> None:
    """需要断电冷启动的，格内文本前面加 ⚠（现场一眼看出"还得再来一趟"）。"""
    from firmware_manager.constants import Activation

    hot = activation_cell_text(Activation.HOT_APPLY)
    cold = activation_cell_text(Activation.POWER_CYCLE_REQUIRED)

    assert not hot.startswith("⚠")
    assert cold.startswith("⚠")


# ---------------------------------------------------------------------- #
# 重启提示
# ---------------------------------------------------------------------- #
def test_reboot_tooltip_always_explains_the_whole_machine_rule() -> None:
    """不管固件声明什么，"一台机器上有任一产品选否 → 整机不重启"这句必须都在。"""
    from firmware_manager.constants import Activation

    for activation in (None, Activation.HOT_APPLY, Activation.REBOOT_REQUIRED):
        tip = reboot_tooltip(activation, ac_power_off_timeout=600, reboot_timeout=900)
        assert "整机不重启" in tip


def test_reboot_tooltip_mentions_ac_power_off_only_when_the_firmware_says_so() -> None:
    """AC 掉电型号要说清"平台不下发命令、要现场拔电"；普通型号不能出现这句。"""
    from firmware_manager.constants import Activation

    ac = reboot_tooltip(
        Activation.AC_POWER_CYCLE_REQUIRED, ac_power_off_timeout=600, reboot_timeout=900
    )
    plain = reboot_tooltip(Activation.HOT_APPLY, ac_power_off_timeout=600, reboot_timeout=900)

    assert "拔掉全部 AC 电源" in ac
    assert "拔掉全部 AC 电源" not in plain


# ---------------------------------------------------------------------- #
# 组件与版本：单一口径
# ---------------------------------------------------------------------- #
def test_selected_component_versions_returns_only_the_chosen_components() -> None:
    """只返回**当前要刷**的组件；顺序恒为 CPLD → 固件（同升时两格并排的次序）。"""
    from firmware_manager.constants import PAIR_SELECTION, Component

    product = _Product("p")

    single = selected_component_versions(product, "firmware", {"p": "2.0"}, {})
    assert single == ((Component.FIRMWARE, "2.0"),)

    both = selected_component_versions(product, PAIR_SELECTION, {"p": "2.0"}, {"p": "V18"})
    assert [component for component, _ in both] == [Component.CPLD, Component.FIRMWARE]


def test_selected_component_versions_skips_products_without_a_version() -> None:
    """没选版本就是没选 —— 不拿"最新一版"顶上（那会替用户做决定）。"""
    assert selected_component_versions(_Product("p"), "firmware", {}, {}) == ()


# ---------------------------------------------------------------------- #
# 主机清单台数缓存
# ---------------------------------------------------------------------- #
def _inventory(path: Path, count: int) -> None:
    rows = "".join(f"  - id: h{i}\n    address: 10.0.0.{i}\n" for i in range(count))
    path.write_text(f"hosts:\n{rows}", encoding="utf-8", newline="")


def test_host_count_cache_follows_the_file(tmp_path: Path) -> None:
    """改完清单必须立刻显示新台数（缓存以 (mtime_ns, size) 为守卫）。"""
    import os
    import time

    inventory = tmp_path / "hosts.yaml"
    _inventory(inventory, 2)

    count, cache = inventory_host_count(inventory, None)
    assert count == 2

    again, cache2 = inventory_host_count(inventory, cache)
    assert again == 2 and cache2 is cache, "同一份文件不该重算（缓存没命中）"

    _inventory(inventory, 3)
    later = time.time() + 5
    os.utime(inventory, (later, later))

    bumped, _ = inventory_host_count(inventory, cache)
    assert bumped == 3, "改完清单仍返回旧台数 —— 缓存没有跟文件戳失效"


def test_host_count_returns_none_for_an_unreadable_file(tmp_path: Path) -> None:
    """读不到就返回 ``None``（摘要行只显示"✓"），不抛、不弹框。"""
    count, cache = inventory_host_count(tmp_path / "missing.yaml", None)
    assert count is None
    assert cache is None


# ---------------------------------------------------------------------- #
# 产品表归一化缓存
# ---------------------------------------------------------------------- #
def test_normalization_is_cached_but_still_correct() -> None:
    """``_norm`` 带缓存（设备表重画时同一批串要归一十几万次），但结果必须与不带缓存一致。"""
    from firmware_manager.catalog import _NORMALIZE_DROP, _norm

    samples = ["RS3DC080", "rs3-dc080", "  RS3 DC080 ", "X710-DA4", "x710_da4", "", None]

    for value in samples:
        expected = _NORMALIZE_DROP.sub("", str(value or "").strip().lower())
        assert _norm(value) == expected
        assert _norm(value) == expected, "第二次调用（走缓存）结果变了"

    assert _norm("RS3DC080") == _norm("rs3-dc080"), "分隔符与大小写仍应视为同一型号"


def test_normalization_cache_is_bounded() -> None:
    """缓存有上界：不能被一串随机型号刷爆内存。"""
    from firmware_manager.catalog import _norm

    _norm.cache_clear()
    for index in range(5000):
        _norm(f"model-{index}")

    assert _norm.cache_info().currsize <= 4096
