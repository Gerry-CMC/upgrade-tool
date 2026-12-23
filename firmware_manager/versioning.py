"""语义化版本 Token 元组比较（PRD §2.3，V1.1 重写）——硬约束 4。

**禁止**字符串比较、浮点比较、``int(版本号)`` 等任何退化路径（避免 ``24.9.5 > 24.10.1`` 类误判）。

算法（严格按 §2.3 七条）：

1. 按分隔符 ``.`` / ``_`` / ``-`` 拆为 Token 序列；
2. 纯数字 Token → ``int``（自然消除前导零，``0025 == 25``）；含字母 Token 原样保留、按 ASCII 顺序
   **忽略大小写**比较（``V01 == v01``）；**同位置类型不同**时数字段一律小于字母段（构建后缀约定）；
3. 长度以二者最大长度对齐，短侧**以数字 0 补齐元组元素**（非字符串补零）；
4. 从左到右首个不等定位结果，返回 ``-1 / 0 / 1``；
5. 解析失败 **fail-closed**：返回 ``error_code=VERSION_UNPARSABLE``，禁止猜测；
6. 规范化相等 ≠ 原始串相等：由调用方判 ``VERSION_CANONICAL_MISMATCH``（§2.3 第 7 条），本模块只负责给出判据。

**大小写（2026-10-20 现场修订）**：字母段比较**忽略大小写** —— 厂商工具读回 ``V01``、Manifest 目标
写 ``v01`` 是**同一个版本**，逐字符 ASCII 比较会把"刷成功了"报成 ``VERIFY_VERSION_MISMATCH``
（§2.5 的一次**假失败**，排障入口还指向错误方向）。折叠**只在两个字母段之间**发生：数字段的数值
比较、"数字 < 字母"的构建后缀约定都不受影响；``parse_version`` / ``canonical_version`` 仍
**原样保留**大小写（后者只用于展示与 ``VERSION_CANONICAL_MISMATCH`` 判定，不参与比较，第 7 条）。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from .constants import ErrorCode

__all__ = [
    "VERSION_SEPARATORS",
    "VersionCompareResult",
    "canonical_version",
    "is_parsable_version",
    "parse_version",
    "version_compare",
    "version_equal",
]

#: §2.3 第 1 条：拆分分隔符集合。
VERSION_SEPARATORS: Final[tuple[str, ...]] = (".", "_", "-")

_DIGITS: Final[re.Pattern[str]] = re.compile(r"^\d+$")
_ALNUM: Final[re.Pattern[str]] = re.compile(r"^[0-9A-Za-z]+$")
_SPLIT: Final[re.Pattern[str]] = re.compile(r"[._\-]+")


@dataclass(frozen=True, slots=True)
class VersionCompareResult:
    """比较结果。``order`` 为 -1/0/1；解析失败时 ``order is None`` 且 ``error_code`` 必不为 None。"""

    order: int | None
    error_code: ErrorCode | None = None

    @property
    def ok(self) -> bool:
        return self.order is not None


def parse_version(raw: str) -> tuple[int | str, ...] | None:
    """把版本串拆为 Token 元组；不可解析返回 ``None``（调用方 fail-closed，不猜测）。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    tokens: list[int | str] = []
    for piece in _SPLIT.split(text):
        if not piece:
            continue
        if not _ALNUM.match(piece):  # 含非字母数字字符 → 拒绝猜测
            return None
        tokens.append(int(piece) if _DIGITS.match(piece) else piece)
    return tuple(tokens) if tokens else None


def is_parsable_version(raw: str) -> bool:
    return parse_version(raw) is not None


def _pad(tokens: Sequence[int | str], size: int) -> tuple[int | str, ...]:
    """§2.3 第 3 条：以**数字 0** 补齐元组元素。"""
    return tuple(tokens) + (0,) * (size - len(tokens))


def _cmp_pair(left: int | str, right: int | str) -> int:
    if isinstance(left, int) and isinstance(right, int):
        return (left > right) - (left < right)
    if isinstance(left, int) or isinstance(right, int):
        # §2.3 第 2 条：数字段一律小于字母段
        return -1 if isinstance(left, int) else 1
    # 两侧都是字母段：**忽略大小写**比较（2026-10-20 现场修订，见模块文档）。
    # 折叠只在这里做 —— ``parse_version`` 仍原样保留大小写，故 ``canonical_version`` 的
    # 展示串与 ``VERSION_CANONICAL_MISMATCH`` 判据都不受影响（§2.3 第 7 条）。
    left_text = left.lower()
    right_text = right.lower()
    return (left_text > right_text) - (left_text < right_text)


def version_compare(left: str, right: str) -> VersionCompareResult:
    """按 §2.3 比较两个版本串。任一不可解析 → ``VERSION_UNPARSABLE``（禁止回退字符串比较）。"""
    left_tokens = parse_version(left)
    right_tokens = parse_version(right)
    if left_tokens is None or right_tokens is None:
        return VersionCompareResult(order=None, error_code=ErrorCode.VERSION_UNPARSABLE)

    size = max(len(left_tokens), len(right_tokens))
    for l_token, r_token in zip(_pad(left_tokens, size), _pad(right_tokens, size), strict=True):
        order = _cmp_pair(l_token, r_token)
        if order != 0:
            return VersionCompareResult(order=order)
    return VersionCompareResult(order=0)


def version_equal(left: str, right: str) -> bool:
    """规范化相等判定；不可解析时按不等处理（调用方须已先做过可解析性检查）。"""
    return version_compare(left, right).order == 0


def canonical_version(raw: str) -> str:
    """规范化串（仅用于展示与 ``VERSION_CANONICAL_MISMATCH`` 判定，**不参与比较**）。

    数字段去前导零、以 ``.`` 连接、去尾部冗余 0，使 ``2.10.0.6.00.00`` 与 ``2.10.0.6`` 规范化后一致。
    """
    tokens = parse_version(raw)
    if tokens is None:
        raise ValueError(f"版本串不可解析，无法规范化：{raw!r}")
    parts = [str(token) for token in tokens]
    while len(parts) > 1 and parts[-1] == "0":
        parts.pop()
    return ".".join(parts)
