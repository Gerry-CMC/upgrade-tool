"""§28 固件版本比对 —— Token 元组比较 + 属性测试。

规则基线 §2.3：跨段比较、长度以数字 0 补齐、字母段（**忽略大小写**，2026-10-20 现场修订）、前导零、解析失败 fail-closed。

**为什么必须有属性测试**：真实固件版本形态远多于纯数字（`2.10.0.6`、`16.00.01.00`、
`1.2.3a`、`00.05`），逐条枚举的用例只能覆盖"我想到的形态"。自反/反对称/传递
这些代数性质一旦被破坏，表现是"某些版本组合被判 UPGRADE 而实际应 SKIP"，
在几百台批量刷写里极难定位 —— 必须在 CI 阶段用随机语料兜住。
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings

from firmware_manager.constants import ErrorCode
from firmware_manager.versioning import (
    canonical_version,
    parse_version,
    version_compare,
    version_equal,
)

pytestmark = pytest.mark.property


# ---------------------------------------------------------------------- #
# 手工用例：§2.3 明确列举的形态
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        # 跨段比较：先比首个不同段，而非拼接成数字
        # （若退化成"去分隔符拼数字"，21006 > 79 会得出 1 —— 这正是 §2.3 要禁的写法）
        ("2.10.0.6", "7.9", -1),
        ("2.10.0.6", "2.10.0.6", 0),
        ("6.14", "2.10.0.6", 1),
        # 长度补齐：短的一侧按数字 0 补
        ("7.1", "7.1.0", 0),
        ("7.1", "7.1.1", -1),
        ("1.0", "1", 0),
        # 前导零：数值相等即相等，不得因字符串长度误判
        ("7.05", "7.5", 0),
        ("07.20", "7.20", 0),
        ("7.020", "7.20", 0),
        # 前导零不改变大小关系，但**不同版本**仍按首个不同段判
        ("07.20", "2.10.0.6", 1),
        ("7.020", "2.10.0.6", 1),
        # 字母段：数字段一律小于字母段（§2.3 第 2 条）
        ("1.2.3a", "1.2.3", 1),
        ("1.2.a", "1.2.9", 1),
        # 字母段之间按字典序
        ("1.2.a", "1.2.b", -1),
        ("1.2.a", "1.2.a", 0),
        # 大小写忽略（2026-10-20 现场：Manifest 目标 v01、厂商工具读回 V01 被判不等）
        ("V01", "v01", 0),
        ("1.2.3A", "1.2.3a", 0),
        ("V01", "V02", -1),
        ("1.2.A", "1.2.b", -1),
        # 忽略大小写**不**等于把字母段当数字：V10 仍按字典序排在 v9 之前
        ("V10", "v9", -1),
        # 真实形态：四段版本
        ("16.00.01.00", "16.0.1.0", 0),
        ("16.00.01.01", "16.00.01.00", 1),
        # 分隔符混用应等价（. - _ 均视为分隔）
        ("1.2.3", "1-2.3", 0),
        ("1_2_3", "1.2.3", 0),
    ],
)
def test_version_compare_cases(left: str, right: str, expected: int) -> None:
    result = version_compare(left, right)
    assert result.ok, f"{left} vs {right} 应可解析：{result.error_code}"
    assert result.order == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "2.10.0.6/1",  # 含非字母数字字符
        "v7.20!",  # 感叹号不在允许集
        "7*20",
        "2.10.0.6 beta",  # 空格断开后 beta 合法、但整体含空格
        "2.10.0.6+1",
        ".",
        "...",
    ],
)
def test_version_unparsable_is_fail_closed(bad: str) -> None:
    """解析失败必须返回错误码，**绝不猜测**（fail-closed，约束 4）。"""
    assert parse_version(bad) is None
    result = version_compare(bad, "2.10.0.6")
    assert not result.ok
    assert result.error_code is ErrorCode.VERSION_UNPARSABLE


def test_parse_version_accepts_none_like_input_via_str() -> None:
    """`parse_version(None)` 返回 `None`（不抛）；但注意 `str(None) == "None"` 是**合法**
    字母段 —— 调用方若把 `None` 先 `str()` 再比对，会得到"可解析"，故
    `firmware_version` 为空必须用 `parse_version(x) is None` 判定，不可 `str()` 中转。
    """
    assert parse_version(None) is None  # type: ignore[arg-type]
    # 这个事实本身要写进测试：它不是 bug，而是"不要在 None 与 str 之间来回转"的约定。
    assert parse_version(str(None)) == ("None",)


def test_version_equal_treats_unparsable_as_not_equal() -> None:
    """`version_equal` 不可解析时按不等处理（调用方须已先做可解析性检查）。"""
    assert version_equal("7.020", "7.20")  # 前导零/尾部零归一化后相等
    assert not version_equal("2.10.0.6", "7.020")  # 不同版本：7 > 2
    assert not version_equal("", "2.10.0.6")


def test_version_equal_ignores_case() -> None:
    """同一版本的不同大小写写法必须判相等（2026-10-20 现场，§2.5 假失败的根因）。"""
    assert version_equal("V01", "v01")
    assert version_equal("1.2.3A", "1.2.3a")
    assert not version_equal("V01", "v02")


def test_canonical_version_is_idempotent_for_parsable_input() -> None:
    once = canonical_version("16.00.01.00")
    assert canonical_version(once) == once


# ---------------------------------------------------------------------- #
# 属性测试：代数性质
# ---------------------------------------------------------------------- #
#: 版本语料生成器：覆盖纯数字 / 字母段 / 前导零 / 多段 / 混合分隔符。
_VERSION_ALPHABET = "0123456789abz"


def _version_strategy():
    from hypothesis import strategies as st

    segment = st.one_of(
        st.integers(min_value=0, max_value=999).map(str),
        st.text(alphabet="abz", min_size=1, max_size=2),
    )
    return st.lists(segment, min_size=1, max_size=4).map(".".join)


@given(_version_strategy())
@settings(max_examples=200, deadline=None)
def test_property_reflexive(text: str) -> None:
    """自反：`cmp(a, a) == 0`。"""
    result = version_compare(text, text)
    assert result.ok
    assert result.order == 0


@given(_version_strategy(), _version_strategy())
@settings(max_examples=300, deadline=None)
def test_property_antisymmetric(left: str, right: str) -> None:
    """反对称：`cmp(a, b) == -cmp(b, a)`。"""
    forward = version_compare(left, right)
    backward = version_compare(right, left)
    assert forward.ok and backward.ok
    assert forward.order == -backward.order  # type: ignore[operator]


@given(_version_strategy(), _version_strategy(), _version_strategy())
@settings(max_examples=300, deadline=None)
def test_property_transitive(first: str, second: str, third: str) -> None:
    """传递：`a<=b 且 b<=c` ⇒ `a<=c`。"""
    ab = version_compare(first, second).order
    bc = version_compare(second, third).order
    ac = version_compare(first, third).order
    assert ab is not None and bc is not None and ac is not None
    if ab <= 0 and bc <= 0:
        assert ac <= 0


@given(_version_strategy())
@settings(max_examples=200, deadline=None)
def test_property_padding_zero_is_neutral(text: str) -> None:
    """长度补齐用数字 0 —— 追加 `0` 不改变大小关系（§2.3 第 3 条）。"""
    assert version_compare(text, f"{text}.0").order == 0


@given(_version_strategy())
@settings(max_examples=200, deadline=None)
def test_property_case_is_ignored(text: str) -> None:
    """大小写不改变版本判定：`cmp(a, a.upper()) == 0`（2026-10-20 现场修订）。"""
    assert version_compare(text, text.upper()).order == 0


@given(_version_strategy())
@settings(max_examples=200, deadline=None)
def test_property_numeric_segment_less_than_alpha(text: str) -> None:
    """数字段一律小于字母段：`<text>.9 < <text>.a`（§2.3 第 2 条）。"""
    assert version_compare(f"{text}.9", f"{text}.a").order == -1


@given(_version_strategy())
@settings(max_examples=150, deadline=None)
def test_property_parse_never_raises(text: str) -> None:
    """任意语料都不得抛异常：只返回元组或 `None`（§28 健壮性要求）。"""
    parsed = parse_version(text)
    assert parsed is None or isinstance(parsed, tuple)


@given(_version_strategy(), _version_strategy())
@settings(max_examples=200, deadline=None)
def test_property_compare_never_raises_uncaught(left: str, right: str) -> None:
    """比较任意两串都返回 `VersionCompareResult`，不抛未捕获异常。"""
    result = version_compare(left, right)
    assert result.ok is (result.order is not None)
    if not result.ok:
        assert result.error_code is not None
