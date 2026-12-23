"""§28 主机清单：``hostname`` 是**可选**字段（§7）。

**为什么必须回归**：``hostname`` 曾被声明为必填（``min_length=1``）。
现场清单往往是巡检脚本批量生成的，只有 IP 没有主机名；让它必填的结果是
"加载即报错"，逼着运维去编一个假主机名 —— 而主机名在本平台里
**只用于展示**，不作为任何身份或目录键（身份一律 ``host_id``）。

可选后的三条硬要求：

1. 不填**不得报错**（模型层与清单加载层都要成立）；
2. 展示层不得出现空列 —— 一律回落到 ``host_id``（``display_name``）；
3. 落库不得因 ``NULL`` 炸掉（``hosts.hostname`` 列 NOT NULL）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.core.models.host import Host, InventoryDocument
from firmware_manager.inventory.loader import InventoryLoader

pytestmark = pytest.mark.failure_scenario


def test_hostname_omitted_is_valid() -> None:
    """四个键即可：id / address / username（port、enabled 有默认）。"""
    host = Host(id="srv001", address="10.0.0.11", username="root")

    assert host.hostname is None
    assert host.display_name == "srv001"


def test_hostname_present_is_kept_and_displayed() -> None:
    host = Host(id="srv001", hostname="server01", address="10.0.0.11", username="root")

    assert host.display_name == "server01"


def test_blank_hostname_is_treated_as_absent() -> None:
    """脚本批量生成的清单里 `hostname: ""` 很常见：按"没填"处理，不报错。"""
    host = Host(id="srv001", hostname="   ", address="10.0.0.11", username="root")

    assert host.hostname is None
    assert host.display_name == "srv001"


def test_inventory_without_hostname_loads(tmp_path: Path) -> None:
    """清单层：整份清单都不写 hostname 也要能加载。"""
    path = tmp_path / "hosts.yaml"
    path.write_text(
        "hosts:\n  - id: srv001\n    address: 10.0.0.11\n    username: root\n    enabled: true\n",
        encoding="utf-8",
    )

    document = InventoryLoader(path).load()

    assert isinstance(document, InventoryDocument)
    assert [host.display_name for host in document.hosts] == ["srv001"]


def test_upsert_without_hostname_keeps_column_non_empty(ctx) -> None:
    """落库：``hosts.hostname`` 是 NOT NULL 列，未填时必须以 host_id 兜底。"""
    from firmware_manager.database.orm import HostRow

    host = Host(id="srv002", address="10.0.0.12", username="root")

    ctx.repo.upsert_host(host)  # 若写入 None 会因 NOT NULL 直接炸在这里

    row = ctx.db.session().get(HostRow, "srv002")
    assert row is not None
    assert row.hostname == "srv002"  # 不是空、也不是 None
