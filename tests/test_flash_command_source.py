"""产品表的 ``upgrade_command`` 如何变成目标机上真正下发的那一行（V1.9 新增）。

链路上有三跳，每一跳都可能静默失效，所以逐跳钉住：

1. ``config/products.yaml`` 里那一行 → :class:`~firmware_manager.catalog.ProductModel`
   （归一 + 安全校验，见 ``test_product_catalog.py``）；
2. :class:`~firmware_manager.core.executor.runner.TaskRunner` 按**设备身份**查回那一行，
   绑进 :class:`~firmware_manager.adapters.base.AdapterContext`；
3. Adapter 在 flash / 回滚重刷处用
   :meth:`~firmware_manager.adapters.base.DeviceAdapter.flash_command_template` 取模板
   —— 过不了自证就退回内置模板，**且必须给出理由**（不许静默）。

第 3 跳的"静默退回"是本次改动最危险的失败方式：用户把 ``activate`` 改成 ``ResetNow``
后现场照旧跑 ``activate``，日志里看不出任何异常。所以"未采用"与"采用了什么"
都算成一句人话（:meth:`TaskRunner._flash_source`），由 ``UPGRADE_COMMAND_SENT`` 事件留痕。
"""

from __future__ import annotations

import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from firmware_manager.adapters.base import AdapterContext
from firmware_manager.adapters.broadcom.hba import BroadcomHBAAdapter
from firmware_manager.adapters.broadcom.raid import BroadcomRAIDAdapter
from firmware_manager.adapters.linkdata.raid import LinkdataRAIDAdapter
from firmware_manager.catalog import ProductCatalog, ProductModel, save_catalog
from firmware_manager.config import Settings
from firmware_manager.core.executor.runner import TaskRunner

pytestmark = pytest.mark.failure_scenario

#: 产品表里 Linkdata RAID 的写法（与随包发布的 ``config/products.yaml`` 一致）。
_TABLE_COMMAND = "ps3cli /c{c_index} download file={remote_fw} ResetNow"


def _linkdata(flash_command: str | None) -> LinkdataRAIDAdapter:
    stub = SimpleNamespace()
    adapter = LinkdataRAIDAdapter(
        ssh=stub, sftp=stub, executor=SimpleNamespace(), settings=Settings()
    )
    adapter.bind_context(AdapterContext(flash_command=flash_command))
    return adapter


# ---------------------------------------------------------------------- #
# 第 3 跳：Adapter 侧的采用与拒绝
# ---------------------------------------------------------------------- #
def test_table_command_replaces_the_builtin_flash_template() -> None:
    """表里登了命令 → 用它拼，且占位符填得满（``/c0`` + 引号包住的远端路径）。"""
    adapter = _linkdata(_TABLE_COMMAND)

    template = adapter.flash_command_template(LinkdataRAIDAdapter._CMD_FLASH)
    assert template == _TABLE_COMMAND
    assert adapter.flash_command_rejected() is None

    sent = template.format(c_index=0, remote_fw=shlex.quote("/tmp/fwmanager/a b.bin"))
    assert sent == "ps3cli /c0 download file='/tmp/fwmanager/a b.bin' ResetNow"


def test_missing_table_row_keeps_the_builtin_template() -> None:
    """表里没写（``None`` / 空串）就用内置模板 —— 这是绝大多数行的现状，不能变成报错。"""
    for flash_command in (None, "", "   "):
        adapter = _linkdata(flash_command)
        assert adapter.flash_command_template(LinkdataRAIDAdapter._CMD_FLASH) == (
            LinkdataRAIDAdapter._CMD_FLASH
        )
        assert adapter.flash_command_rejected() is None


def test_foreign_tool_is_refused_and_says_why() -> None:
    """把别家卡的命令扫进来 → 不采用，并说清"不是本 Adapter 的工具"。

    产品表按型号行填命令，靠人核对；填错一个工具名的症状是"command not found"，
    而那一刻固件已上传、设备锁已拿到、正处在刷写窗口里。
    """
    adapter = _linkdata("storcli64 /c{c_index} download file={remote_fw} activate")

    assert adapter.flash_command_template(LinkdataRAIDAdapter._CMD_FLASH) == (
        LinkdataRAIDAdapter._CMD_FLASH
    )
    reason = adapter.flash_command_rejected()
    assert reason is not None and "不是本 Adapter 的工具" in reason, reason


@pytest.mark.parametrize(
    ("flash_command", "needle"),
    [
        # 未知占位符：.format() 会在刷写那一刻 KeyError。
        ("ps3cli /c{ctrl} download file={remote_fw}", "不认的占位符"),
        # 没有 {remote_fw}：不知道刷哪个文件。
        ("ps3cli /c{c_index} show all", "remote_fw"),
        # 开头不是裸可执行名（绝对路径绕开"已分发工具"的定位口径）。
        ("/opt/tools/ps3cli /c{c_index} download file={remote_fw}", "裸可执行名"),
    ],
)
def test_unusable_template_is_refused_with_a_reason(flash_command: str, needle: str) -> None:
    reason = _linkdata(flash_command).flash_command_rejected()
    assert reason is not None and needle in reason, reason
    assert _linkdata(flash_command).flash_command_template(LinkdataRAIDAdapter._CMD_FLASH) == (
        LinkdataRAIDAdapter._CMD_FLASH
    )


def test_a_vendor_may_legitimately_rename_its_own_tool_flags() -> None:
    """同工具换参数写法是被支持的正常用法（``storcli64`` 的 ``/c0 show`` 也一样能改）。

    否则这张表只能"照抄代码里的模板"，等于没有这个字段。
    """
    stub = SimpleNamespace()
    adapter = BroadcomRAIDAdapter(
        ssh=stub, sftp=stub, executor=SimpleNamespace(), settings=Settings()
    )
    adapter.bind_context(
        AdapterContext(flash_command="storcli64 /c{c_index} download file={remote_fw} noforce")
    )

    assert adapter.flash_command_rejected() is None
    assert adapter.flash_command_template(BroadcomRAIDAdapter._CMD_FLASH).endswith("noforce")


# ---------------------------------------------------------------------- #
# HBA：白名单 = 本 Adapter 唯一使用的那个工具（产品表声明的 storcli64）
# ---------------------------------------------------------------------- #
#: 内置 flash 模板（``broadcom/hba.py`` 的 ``_COMMANDS.flash``），供"拒绝后退回内置"断言用。
_HBA_BUILTIN_FLASH = "storcli64 /c{c_index} download file={remote_fw} activate"


def _hba(flash_command: str | None) -> BroadcomHBAAdapter:
    stub = SimpleNamespace()
    adapter = BroadcomHBAAdapter(
        ssh=stub, sftp=stub, executor=SimpleNamespace(), settings=Settings()
    )
    adapter.bind_context(AdapterContext(flash_command=flash_command))
    return adapter


def test_hba_accepts_the_table_command_for_its_own_tool() -> None:
    """表里写的工具 = 本 Adapter 的工具（``storcli64``）→ 必须采用。

    静态候选列表 ``("sas4ircu", "storcli64")`` 曾让"表里写第二项"永远不被采用
    （白名单是候选顺序，写第二项就判"不是本 Adapter 的工具"）。现在每个 Adapter
    只有一个工具，产品表那行照单生效。
    """
    adapter = _hba("storcli64 /c{c_index} download file={remote_fw} ResetNow")

    assert adapter.flash_command_rejected() is None
    template = adapter.flash_command_template(_HBA_BUILTIN_FLASH)
    assert template == "storcli64 /c{c_index} download file={remote_fw} ResetNow"
    assert template.format(c_index=0, remote_fw=shlex.quote("/tmp/a b.bin")) == (
        "storcli64 /c0 download file='/tmp/a b.bin' ResetNow"
    )


def test_hba_refuses_a_command_for_another_tool() -> None:
    """表里写别家的 CLI → 拒绝（且说得出理由），退回内置模板。

    这正是该校验存在的意义：目标机上没有那个二进制，采用它等于刷写窗口里
    ``command not found`` —— 而那一刻固件已上传、锁已拿到。
    """
    adapter = _hba("ps3cli /c{c_index} download file={remote_fw} ResetNow")

    reason = adapter.flash_command_rejected()
    assert reason is not None and "不是本 Adapter 的工具" in reason, reason
    assert adapter.flash_command_template(_HBA_BUILTIN_FLASH) == _HBA_BUILTIN_FLASH


@pytest.mark.parametrize(
    ("module", "expected", "needle"),
    [
        # 升级 + 回滚重刷：两处都必须走同一口径（漏一处的后果是"回滚刷不进去"）。
        # 组件化升级（2026-10-15）后，升级 + 回滚重刷两处仍必须走同一口径；
        # 调用点形如 flash_command_template(default_flash, component=component)，
        # 故钉"经过 override"这一事实本身，而不是某一种参数写法。
        (
            "firmware_manager/adapters/linkdata/raid.py",
            2,
            "flash_command_template(",
        ),
        (
            "firmware_manager/adapters/broadcom/raid.py",
            2,
            "flash_command_template(self._CMD_FLASH)",
        ),
        # HBA 的命令集取自模块常量 ``_COMMANDS``（2026-09-27 起每个 Adapter 只有一个工具，
        # 不再是"按实测工具二选一"的字典），所以调用点写法与上面两处不同 ——
        # 早先只钉了 `_CMD_FLASH` 这一种写法，于是 HBA 那两处整段漏网：
        # 产品表里改了命令，HBA 路径照旧跑内置模板。
        (
            "firmware_manager/adapters/broadcom/hba.py",
            2,
            "flash_command_template(_COMMANDS.flash)",
        ),
    ],
)
def test_every_flash_site_goes_through_the_override(
    module: str, expected: int, needle: str
) -> None:
    """新增刷写点也必须经 :meth:`flash_command_template` —— 用调用点数钉住。

    抄一份 ``self._profile().flash.format(...)`` 是最容易发生的回归（复制粘贴上一段即可），
    而它的症状是"表里改了命令，某一条路径不生效"。
    """
    source = (Path(__file__).resolve().parents[1] / module).read_text(encoding="utf-8")

    assert source.count(needle) == expected, module
    # 同一文件里不得留下绕过 override 的裸 format —— 那正是漏网的形态。
    assert source.count(".flash.format(") == 0, module


# ---------------------------------------------------------------------- #
# 第 2 跳：Runner 按设备身份查表 + 留痕
# ---------------------------------------------------------------------- #
def _product(**overrides) -> ProductModel:
    payload = {
        "model": "3260-10i",
        "vendor": "Linkdata",
        "device_type": "raid",
        "firmware_dir": "raid/Linkdata/3260-10i",
        "tool": "ps3cli",
        "adapter": "LinkdataRAIDAdapter",
        "pci_ids": ("1ff2:30a2",),
        "upgrade_command": _TABLE_COMMAND,
    }
    payload.update(overrides)
    return ProductModel(**payload)


def _device(**overrides) -> SimpleNamespace:
    payload = {
        "vendor": "Linkdata",
        "model": "LSI MegaRAID 3260-10i",
        "pci_vendor_id": "1ff2",
        "pci_device_id": "30a2",
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


def _runner(products_path: Path | None, device: SimpleNamespace) -> TaskRunner:
    return TaskRunner(
        job=SimpleNamespace(job_id="JOB-1"),
        host=SimpleNamespace(id="srv-001"),
        device=device,
        settings=Settings(),
        products_path=products_path,
    )


def test_runner_binds_the_row_matching_this_device(tmp_path: Path) -> None:
    """按 **PCI ID** 找回那一行（型号名带前缀也认），并把命令交给 Adapter。"""
    path = tmp_path / "products.yaml"
    save_catalog(path, ProductCatalog(products=(_product(),)))
    runner = _runner(path, _device())

    product, problem = runner._product_row()
    assert problem is None
    assert product is not None and product.upgrade_command == _TABLE_COMMAND

    adapter = _linkdata(product.upgrade_command)
    notice = TaskRunner._flash_source(adapter, product)
    assert notice is not None and notice.startswith("flash 命令取自产品表 Linkdata 3260-10i")
    assert "ResetNow" in notice


def test_runner_reports_a_rejected_row_instead_of_falling_back_silently(tmp_path: Path) -> None:
    """表里的命令不被 Adapter 接受 → 留痕要说"未采用 + 理由"，不能只字不提。"""
    path = tmp_path / "products.yaml"
    save_catalog(path, ProductCatalog(products=(_product(tool="ps3cli"),)))
    product = _runner(path, _device())._product_row()[0]
    assert product is not None

    adapter = _linkdata("storcli64 /c{c_index} download file={remote_fw} activate")
    notice = TaskRunner._flash_source(adapter, product)

    assert notice is not None and "未采用" in notice, notice
    assert "按内置模板刷写" in notice


def test_runner_is_quiet_when_the_table_has_no_command(tmp_path: Path) -> None:
    """行里没命令（现状：ZKTL / Stars HBA 等）→ 无任何留痕，也就没有任何暗示。"""
    path = tmp_path / "products.yaml"
    save_catalog(path, ProductCatalog(products=(_product(upgrade_command=""),)))

    product, problem = _runner(path, _device())._product_row()

    assert problem is None and product is not None
    assert TaskRunner._flash_source(_linkdata(product.upgrade_command), product) is None


def test_absent_table_is_not_an_error(tmp_path: Path) -> None:
    """没有表（首次启动 / 未播种）→ 内置模板照旧，也不留痕。"""
    runner = _runner(tmp_path / "nope.yaml", _device())

    assert runner._product_row() == (None, None)
    assert runner._flash_source(_linkdata(None), None) is None


def test_unreadable_table_degrades_to_the_builtin_template_with_a_note(tmp_path: Path) -> None:
    """表读不出（YAML 语法坏掉）不阻断刷写，但必须留下一句原因。"""
    path = tmp_path / "products.yaml"
    path.write_text("version: 1\nproducts: [oops\n  bad: : :\n", encoding="utf-8")

    product, problem = _runner(path, _device())._product_row()

    assert product is None
    assert problem is not None and "内置模板" in problem, problem
