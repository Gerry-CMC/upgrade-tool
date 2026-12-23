"""LinkdataRAIDAdapter 的契约用例（V1.8 新增，补一个**覆盖真空**）。

为什么要新写一份：仓库根目录本来有个 ``test_linkdata_adapter.py``（2026-09-19），
但 ``pyproject.toml`` 里 ``testpaths = ["tests"]`` 让它**从来没被收集过**，
于是一直静默失败、门禁始终全绿。而它失败的两条**性质完全不同**：

* ``_CMD_SHOW_ARRAY`` —— **过时**：该命令早被合并进 ``_CMD_SHOW_CTRL``
  （阵列健康走 ``ps3cli /c{n} show``），用例该跟着改；
* ``status = Normal`` —— **它是对的，代码是错的**：设计文档
  ``docs/LINKDATA_ADAPTER_README.md`` 的「健康状态映射」表明确写了
  ``Optimal`` / ``state = yes`` / ``Normal`` 都算健康，而实现里漏了 ``Normal``
  → 落到 ``UNKNOWN`` → ``UNKNOWN`` 在 :data:`UNHEALTHY_ARRAY_STATES` 里
  → **一张健康的卡被判 ``risk_level=HIGH``**。本文件收编时顺手把这个 bug 修了
  （见 ``firmware_manager/adapters/linkdata/raid.py::map_health``）。

这件事的教训比 bug 本身值钱：**一个不被收集的测试，等于没有测试** ——
它既不能拦住回归，也不能在它"其实是对的"时候替代码说话。

Linkdata 值得单独钉：它是现场真实要升级的卡（srv-002 上两张 3260-10i），
而 ``map_health`` 的结果直接进 :data:`~firmware_manager.constants.UNHEALTHY_ARRAY_STATES`
判定 —— 判成 ``UNKNOWN`` 就会让 ``risk_level`` 升到 ``HIGH``
（``core/planner/planner.py`` 里那段"告警疲劳"的注释警告的正是这个）。

⚠️ **文件名刻意不叫 ``test_linkdata_adapter.py``**：仓库根目录那个文件用的正是这个名字，
而 ``tests/`` 里没有 ``__init__.py`` —— 两份同名文件一旦被同时收集，
pytest 直接 `import file mismatch` **中断整个收集**（实测过）。
``tests/`` 里既有的命名是 ``test_adapter_parsing.py`` / ``test_adapter_pci_and_tools.py``，
本文件跟随同一风格。根目录那份的覆盖已被本文件完全取代，应当删掉。
"""

from __future__ import annotations

import re

import pytest

from firmware_manager.adapters.linkdata.raid import LinkdataRAIDAdapter
from firmware_manager.adapters.registry import ensure_adapters_loaded, get_adapter
from firmware_manager.constants import HealthStatus

pytestmark = pytest.mark.failure_scenario

#: 适配器**实际下发**的那些命令模板（`self._CMD_*` 的调用点全集）。
#: 断言"这些必须在"而不是抄一份完整清单：完整清单会在每次增删命令时无谓变红，
#: 而这里要防的是"命令模板被改名 / 删掉，调用点还在，运行到那一步才炸"。
_USED_COMMANDS = (
    "_CMD_TOOL_VERSION",
    "_CMD_SHOW_ALL",
    "_CMD_SHOW_CTRL",
    "_CMD_SHOW_ALL_CONTROLLERS",
    "_CMD_LIST_CONTROLLERS",
    "_CMD_SAVE_CFG",
    "_CMD_DUMP_FW",
    "_CMD_FLASH",
    "_CMD_SHOW_DUAL_IMAGE",
    "_CMD_PCI_RESCAN",
)


def test_adapter_is_registered() -> None:
    """注册表里能按名字取到它 —— 打包 hiddenimports 漏了它时，症状是"刷到那个厂商才报未注册"。"""
    ensure_adapters_loaded()
    assert get_adapter("LinkdataRAIDAdapter") is LinkdataRAIDAdapter
    assert LinkdataRAIDAdapter.tool_binary


def test_every_used_command_template_exists() -> None:
    """命令模板必须齐全：缺一个，运行到那一步才炸（发现 / 预检 / 刷写各自的路径）。"""
    missing = [name for name in _USED_COMMANDS if not hasattr(LinkdataRAIDAdapter, name)]
    assert missing == [], f"缺少命令模板：{missing}"


def test_array_health_is_read_via_show_ctrl() -> None:
    """阵列健康走 ``/c{n} show``（``_CMD_SHOW_CTRL``），**不是**独立的 ``show array``。

    根目录那份过时用例还期望 ``_CMD_SHOW_ARRAY``；它早被合并掉了。
    钉住现状，免得有人照过时用例"把命令补回去"、凭空多一条没用的模板。
    """
    assert not hasattr(LinkdataRAIDAdapter, "_CMD_SHOW_ARRAY")
    assert "{c_index}" in LinkdataRAIDAdapter._CMD_SHOW_CTRL


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # ---- 设计文档 docs/LINKDATA_ADAPTER_README.md「健康状态映射」逐行对齐 ----
        ("Controller State = Optimal", HealthStatus.OPTIMAL),
        ("state = yes", HealthStatus.OPTIMAL),
        ("status = Normal", HealthStatus.OPTIMAL),
        ("Status = Normal", HealthStatus.OPTIMAL),
        ("VD0 State = Degraded", HealthStatus.DEGRADED),
        ("Controller Status = Failed", HealthStatus.FAILED),
        ("Background Rebuild in progress", HealthStatus.REBUILDING),
        # ---- 「其他 → UNKNOWN」：认不出就不猜 ----
        ("", HealthStatus.UNKNOWN),
        ("   ", HealthStatus.UNKNOWN),
        ("unrecognized wording", HealthStatus.UNKNOWN),
    ],
)
def test_map_health_follows_the_documented_table(text: str, expected: HealthStatus) -> None:
    """逐条对齐 ``docs/LINKDATA_ADAPTER_README.md`` 的「健康状态映射」表。

    ⚠️ 其中 ``Normal`` 曾经**漏实现**过 —— 设计文档与根目录那份
    ``test_linkdata_adapter.py`` 都写了它，代码里却没有，于是落到 ``UNKNOWN``；
    而 ``UNKNOWN`` 在 :data:`UNHEALTHY_ARRAY_STATES` 里 →
    **一张健康的卡会被判 ``risk_level=HIGH``**，把高风险统计冲淡
    （``planner.py`` 里那段"告警疲劳"注释警告的正是它）。

    漏了这么久没人发现，原因是**测试放错了地方**：那份用例在仓库根目录，
    而 ``pyproject.toml`` 写了 ``testpaths = ["tests"]`` —— 它从来没被收集过，
    一直在静默失败，而门禁始终全绿。所以这张表现在钉在 ``tests/`` 里。
    """
    assert LinkdataRAIDAdapter.map_health(text) is expected


#: 真机 ``ps3cli /call show all`` 的片段（srv-002，2026-09-24 实测）。
#: 关键在那段 ``Supported Adapter Operations`` —— 它是**能力声明**，
#: ``Rebuild Rate = Yes`` 说的是"这张卡支持重建限速"，与当前是否在重建无关。
_REAL_PAGE = """\
Status:
------
    Controller Status                = Optimal
    Onboard Flash Status             = Normal
Supported Adapter Operations:
---------------------------
    Rebuild Rate                                    = Yes
    CC Rate                                         = Yes
    BGI Rate                                        = Yes
"""


def test_map_health_ignores_capability_lines_that_merely_mention_rebuild() -> None:
    """健康判定必须看 ``Controller Status``，**不能全文搜 ``rebuild``**。

    真机上这两台 3260-10i 的 ``Controller Status = Optimal``，而同一份输出里
    ``Supported Adapter Operations`` 段有 ``Rebuild Rate = Yes``。旧实现一句
    ``if "rebuild" in text: REBUILDING`` 就把健康卡判成"重建中" ——
    而 ``REBUILDING`` 在 :data:`UNHEALTHY_ARRAY_STATES` 里，预检随即
    ``ARRAY_DEGRADED`` 软阻断：**卡扫得出来、一台都刷不动**。
    """
    assert LinkdataRAIDAdapter.map_health(_REAL_PAGE) is HealthStatus.OPTIMAL


def test_map_health_reads_controller_status_not_any_status_like_line() -> None:
    """权威字段是 ``Controller Status`` —— 页面上还有别的 ``… Status =`` 行。

    ``Onboard Flash Status = Normal`` 是 Flash 的状态，不是阵列的。
    取错行会在"Flash 异常但阵列正常"时给出错误的降级结论。
    """
    page = "Controller Status = Optimal\nOnboard Flash Status = Degraded\n"
    assert LinkdataRAIDAdapter.map_health(page) is HealthStatus.OPTIMAL


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Controller Status = Rebuilding", HealthStatus.REBUILDING),
        ("Controller Status = Degraded", HealthStatus.DEGRADED),
        ("Controller Status = Failed", HealthStatus.FAILED),
        # 认不出的取值 fail-closed 到 UNKNOWN（它在 UNHEALTHY 集合里 → 挡下）
        ("Controller Status = Something New", HealthStatus.UNKNOWN),
    ],
)
def test_map_health_reads_the_authoritative_status_value(text: str, expected: HealthStatus) -> None:
    assert LinkdataRAIDAdapter.map_health(text) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("FW Package = 2.10.0.6", "2.10.0.6"),
        ("FW Package Version: 1.5.2", "1.5.2"),
        ("FW Package=3.0", "3.0"),
    ],
)
def test_firmware_version_regex_extracts(text: str, expected: str) -> None:
    """版本提取正则能吃到 ``=`` / ``:`` / 无空格三种写法（现场输出不统一）。"""
    match = re.search(LinkdataRAIDAdapter._active_regex, text, re.IGNORECASE)
    assert match is not None, f"版本提取失败：{text}"
    assert match.group(1) == expected
