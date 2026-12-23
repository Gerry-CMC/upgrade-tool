"""Adapter 构造签名契约（P1 回归：§28 仿真链路曾因构造签名漂移整条不可用）。

缺陷回放：执行期 runner 的 Adapter 工厂用
``adapter_cls(ssh=…, sftp=…, executor=…, settings=…)`` 构造，而 ``MockAdapter.__init__``
当时不接受 ``settings`` —— ``TypeError`` 被工厂的 ``except Exception`` 吞成 ``None``，
``_ensure_ssh`` 于是返回 ``BLOCKED(TOOL_MISSING)``，仿真 Job 永远停在第一步。
发现侧走 ``MockAdapter(fault_plan=…)``（不传 settings），所以这个漂移在扫描用例里不会暴露。

两条钉子：

1. ``MockAdapter`` 必须能用 runner 的关键字集合构造（含 ``settings``），
   且 ``fault_plan`` 仍是可选关键字；
2. **每一个**已注册 Adapter 都能接受 runner 实际使用的关键字集合，
   防止同类漂移在新厂商 Adapter 上再现。
"""

from __future__ import annotations

import inspect

from firmware_manager.adapters.mock import FaultPlan, MockAdapter
from firmware_manager.adapters.registry import (
    ensure_adapters_loaded,
    get_adapter,
    supported_device_types,
)
from firmware_manager.config import Settings

#: 执行期 runner 工厂实际使用的构造关键字（见 core/executor/runner.py::_build_adapter）。
#: 值统一取 None：本用例只验证「签名接不接受」，不验证构造后的运行行为。
RUNNER_FACTORY_KWARGS: dict[str, object] = {
    "ssh": None,
    "sftp": None,
    "executor": None,
    "settings": None,
}


def test_mock_adapter_accepts_runner_factory_kwargs() -> None:
    """MockAdapter 必须能被 runner 的构造关键字集合直接构造（P1 回归）。

    ``settings=None``（发现侧 / 单测常见形态）与真实 ``Settings()``（执行期形态）都试一遍：
    两者都必须构造成功，且 ``settings`` 要真的透传给基类，不能只是「收下就丢」。
    """
    for settings in (None, Settings()):
        adapter = MockAdapter(
            ssh=None, sftp=None, executor=None, settings=settings, fault_plan=None
        )
        # 未给 fault_plan 时回落到空计划；给了则原样保留。
        assert adapter.plan == FaultPlan()
        assert adapter._settings is settings


def test_every_registered_adapter_accepts_runner_factory_kwargs() -> None:
    """注册表里的**每一个** Adapter 都要接受 runner 的关键字集合。

    取名字走 ``supported_device_types()``（内部先 ``ensure_adapters_loaded()``），
    再逐个 ``get_adapter()`` 解析成类 —— 直接读 ``ADAPTER_REGISTRY`` 会拿到
    「只有已导入模块」的部分注册表，从而漏掉真正会漂移的那个实现。
    """
    ensure_adapters_loaded()
    names = sorted(supported_device_types())
    assert names, "适配器注册表为空 —— ensure_adapters_loaded() 没有注册任何实现"

    problems: list[str] = []
    for name in names:
        adapter_cls = get_adapter(name)  # 未注册即 fail-fast，不静默跳过
        try:
            inspect.signature(adapter_cls).bind(**RUNNER_FACTORY_KWARGS)
        except TypeError as exc:
            problems.append(f"{name}: {exc}")
    assert not problems, (
        "以下 Adapter 无法被 runner 工厂的构造关键字集合构造"
        "（现场表现为仿真/执行链路直接 BLOCKED）：\n" + "\n".join(problems)
    )
