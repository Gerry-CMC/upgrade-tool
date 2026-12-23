"""错误码字典的**完整性**（§19.3）：``ErrorCode`` 的每个成员都必须有 spec。

这条护栏来自一个真实缺陷：``adapters/base.py``、``broadcom/raid.py``、
``broadcom/hba.py``、``linkdata/raid.py`` 一共 8 处用了 ``ErrorCode.COMMAND_FAILED``，
而枚举里**根本没有这个成员** —— 于是

* linkdata 适配器的 ``discover()`` 在"读不到控制器明细"这条分支上直接抛
  ``AttributeError``，整个主机在扫描阶段被记成"发现异常"，
  旧库里的 PCI 只读条目（``PciFallback``）继续挂着，界面看起来"扫过了、没变化"；
* ``Adapter._submit_and_poll`` 的失败出口同样会在**刷写**路径上抛异常。

两处都是"选了这款卡就一台都刷不出来"级别的缺陷，却在全量测试里一直绿 ——
因为没人断言过"枚举成员 ⊆ 字典键"。
"""

from __future__ import annotations

import pytest

from firmware_manager.constants import ERROR_CODES, ErrorCode


def test_every_error_code_has_a_spec() -> None:
    """``ERROR_CODES`` 必须覆盖 ``ErrorCode`` 的**全部**成员。

    ``AdapterResult._from_status`` 明确要求 ``code in ERROR_CODES``，
    所以"枚举里有、字典里没有"等于：不是被拦下报错，而是调用点先抛 ``AttributeError``
    （成员压根不存在）或 ``KeyError``（成员存在但没登记 spec）。
    """
    members = set(ErrorCode)
    missing = sorted(code.value for code in members - set(ERROR_CODES))

    assert not missing, (
        f"以下错误码在 ErrorCode 里声明了，却没有在 ERROR_CODES 里登记 spec：{missing}\n"
        "调用点会以 AttributeError/KeyError 收场，而不是一条可读的阻断。"
    )


def test_error_codes_has_no_orphan_specs() -> None:
    """反向也要成立：字典里不该有枚举之外的键（否则是改名漏改的残留）。"""
    orphans = sorted(code.value for code in set(ERROR_CODES) - set(ErrorCode))
    assert not orphans, f"ERROR_CODES 里存在枚举之外的键：{orphans}"


@pytest.mark.parametrize("code", sorted(ErrorCode, key=lambda c: c.value))
def test_every_spec_matches_its_key(code: ErrorCode) -> None:
    """spec.code 必须与字典键一致 —— 错配会让报错时显示成另一个码。"""
    assert ERROR_CODES[code].code is code
