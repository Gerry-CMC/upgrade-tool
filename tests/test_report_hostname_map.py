"""报告主机名映射（P0-1 回归）：``host_id`` → ``hostname`` 必须真的是**非空**的。

**为什么必须有这条**：``_hostnames`` 曾写 ``row.id``（CLI 侧 ``select(HostRow.id, ...)``）
—— ORM 上并没有这两个属性，主键叫 ``host_id``（``database/orm.py``）。取错属性抛的
``AttributeError`` 被函数里的 ``except Exception`` 吞成"合法的空表"，于是：

* 报告里的主机名静默退化成 ``host_id``（展示层黑箱）；
* 3321 条用例**没有一条**发现 —— 因为没有任何断言要求这张映射非空。

三处一起收口：CLI（``cli/report.py``）、GUI（``gui/main.py:_hostnames``）、以及一条
钉住 ORM 形状的结构用例。哪怕将来有人把 ``except`` 又写宽了，结构用例也会先红。
"""

from __future__ import annotations

import pytest

from firmware_manager.core.models.host import Host


def test_host_row_exposes_host_id_not_id() -> None:
    """结构钉：``HostRow`` 的主键叫 ``host_id``，没有 ``id``。

    不碰 DB，所以它同时是 P0-1 的**最小复现**：ORM 一旦改名，
    下面两条映射用例会因为 ``AttributeError`` 穿透而直接失败（不再退化成空表）。
    """
    from firmware_manager.database.orm import HostRow

    assert hasattr(HostRow, "host_id")
    assert not hasattr(HostRow, "id"), "路径键一律 host_id（§12 R25），ORM 不得有 id"


def test_cli_hostnames_maps_host_id_to_name(ctx) -> None:
    """CLI 侧：库里有主机时映射必须非空，且以 ``host_id`` 为键。"""
    from firmware_manager.cli.report import _hostnames

    ctx.repo.upsert_host(
        Host(id="srv-cli", hostname="cli-host", address="10.0.0.21", username="root")
    )

    assert _hostnames(ctx) == {"srv-cli": "cli-host"}


def test_cli_hostnames_empty_when_no_hosts(ctx) -> None:
    """反例：库里没有主机 → 回退空表（缺展示名不该让报告生不出来）。"""
    from firmware_manager.cli.report import _hostnames

    assert _hostnames(ctx) == {}


def test_gui_hostnames_maps_host_id_to_name(ctx) -> None:
    """GUI 侧：同一份数据必须给出同一张表（P0-1 的另一处）。"""
    pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    ctx.repo.upsert_host(
        Host(id="srv-gui", hostname="gui-host", address="10.0.0.22", username="root")
    )
    QApplication.instance() or QApplication([])
    window = MainWindow()
    window._ctx = ctx

    assert window._hostnames() == {"srv-gui": "gui-host"}
