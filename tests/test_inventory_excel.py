"""§7 主机清单 Excel 通道 —— 小白用表格维护机器台账。

必须钉住的三条线：

1. **中英文表头都认**（"主机ID" / "id" / "IP"），否则"为什么我这个表导不进去"
   会变成反复被问的问题；
2. **整批成功或整批不写**。导入 100 台里第 87 台 IP 写错，只写前 86 台比一台都
   不写更难收拾；
3. **错误必须带行号**，且行号是**表格里的行号**（表头算第 1 行），
   否则用户对着 Excel 找不到是哪一行。
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from firmware_manager.inventory import (
    export_hosts,
    export_template,
    import_into,
    read_rows,
)
from firmware_manager.inventory.writer import InventoryEditor

# 不再 importorskip：openpyxl 已是**运行时必需**依赖（见 pyproject [project].dependencies）。
# 缺失时这里应当**失败**而不是跳过 —— 跳过等于默许"交付物可以缺零件"。


def _inventory(tmp_path: Path) -> Path:
    path = tmp_path / "hosts.yaml"
    path.write_text(
        "hosts:\n  - id: old-1\n    address: 10.0.0.1\n    username: root\n",
        encoding="utf-8",
    )
    return path


def _table(tmp_path: Path, rows: list[list], header: list[str] | None = None) -> Path:
    from openpyxl import Workbook

    path = tmp_path / "table.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(
        header or ["主机ID", "显示名", "地址IP", "端口", "用户名", "密码", "纳管", "产品提示"]
    )
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    return path


def test_template_is_generated_and_readable(tmp_path: Path) -> None:
    path = export_template(tmp_path / "模板.xlsx")
    assert path.is_file()

    rows, errors = read_rows(path)
    assert not errors
    # 模板带两行示例，用户照着填
    assert len(rows) == 2
    assert rows[0]["id"] == "srv-001"


def test_import_creates_and_updates(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path)
    table = _table(
        tmp_path,
        [
            ["srv-01", "机柜A", "10.0.0.1", 22, "root", "", "是", ""],
            ["srv-02", "机柜B", "10.0.0.2", 2222, "ops", "pw", "否", ""],
        ],
    )
    result = import_into(inventory, table)
    assert result.ok, result.errors
    assert result.created == 2
    assert result.backup is not None

    drafts = {draft.id: draft for draft in InventoryEditor(inventory).drafts()}
    assert set(drafts) == {"old-1", "srv-01", "srv-02"}
    assert drafts["srv-02"].port == 2222
    assert drafts["srv-02"].enabled is False
    assert drafts["srv-01"].enabled is True

    # 再导一次同一张表：应判为更新而不是重复新增
    again = import_into(inventory, table)
    assert again.ok
    assert again.updated == 2
    assert len(InventoryEditor(inventory).drafts()) == 3


def test_import_creates_inventory_from_scratch(tmp_path: Path) -> None:
    """清单**还不存在**时也要能导入（第一次用工具就是要建它）。

    GUI 的「上传主机清单」按这条路径工作：默认路径 `inventory/hosts.yaml`
    在新装的工具里是空的，若在这里判"文件不存在 → 拒绝"，小白就会卡在
    "还没开始用，就报错了"。
    """
    inventory = tmp_path / "inventory" / "hosts.yaml"
    assert not inventory.exists()
    table = _table(
        tmp_path,
        [
            ["srv-01", "机柜A", "10.0.0.1", 22, "root", "", "是", ""],
            ["srv-02", "机柜B", "10.0.0.2", 22, "root", "", "否", ""],
        ],
    )

    result = import_into(inventory, table)

    assert result.ok, result.errors
    assert result.created == 2
    assert inventory.is_file()
    assert {draft.id for draft in InventoryEditor(inventory).drafts()} == {"srv-01", "srv-02"}
    # 新建时没有"上一版"可备份，返回主路径而不是伪造一个 .bak。
    assert result.backup == inventory


def test_import_accepts_english_headers(tmp_path: Path) -> None:
    """脚本导出的表常是英文键名，必须一并认。"""
    inventory = _inventory(tmp_path)
    table = _table(
        tmp_path,
        [["srv-10", "", "10.0.0.10", None, "root", "", "", ""]],
        header=[
            "id",
            "hostname",
            "address",
            "port",
            "username",
            "password",
            "enabled",
            "product_hint",
        ],
    )
    result = import_into(inventory, table)
    assert result.ok, result.errors
    assert any(draft.id == "srv-10" for draft in InventoryEditor(inventory).drafts())


@pytest.mark.failure_scenario
def test_import_is_all_or_nothing_with_line_numbers(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path)
    before = inventory.read_text(encoding="utf-8")
    table = _table(
        tmp_path,
        [
            ["srv-03", "机柜A", "", 22, "root", "", "是", ""],  # 第 2 行：地址为空
            ["bad host", "机柜B", "10.0.0.9", 22, "root", "", "是", ""],  # 第 3 行：ID 非法
        ],
    )
    result = import_into(inventory, table)
    assert not result.ok
    assert any("第 2 行" in item for item in result.errors)
    assert any("第 3 行" in item for item in result.errors)
    # 一行都没写
    assert inventory.read_text(encoding="utf-8") == before


@pytest.mark.failure_scenario
def test_import_rejects_duplicate_ids_inside_table(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path)
    table = _table(
        tmp_path,
        [
            ["srv-04", "", "10.0.0.4", 22, "root", "", "是", ""],
            ["srv-04", "", "10.0.0.5", 22, "root", "", "是", ""],
        ],
    )
    result = import_into(inventory, table)
    assert not result.ok
    assert any("重复" in item for item in result.errors)


def test_csv_roundtrip(tmp_path: Path) -> None:
    """没有 openpyxl 时 CSV 仍要能用（Excel 里“另存为 CSV”即可）。"""
    inventory = _inventory(tmp_path)
    csv_path = tmp_path / "hosts.csv"
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["主机ID", "显示名", "地址IP", "端口", "用户名", "密码", "纳管", "产品提示"]
        )
        writer.writerow(["srv-20", "机柜C", "10.0.0.20", 22, "root", "", "是", ""])

    result = import_into(inventory, csv_path)
    assert result.ok, result.errors
    assert any(draft.id == "srv-20" for draft in InventoryEditor(inventory).drafts())


def test_export_hosts_never_writes_passwords(tmp_path: Path) -> None:
    """密码是 SecretStr（约束 12）：导出表格里必须是空列，不能把明文带出去。"""
    inventory = _inventory(tmp_path)
    inventory.write_text(
        "hosts:\n"
        "  - id: srv-30\n"
        "    address: 10.0.0.30\n"
        "    username: root\n"
        "    password: super-secret\n",
        encoding="utf-8",
    )
    out = tmp_path / "out.xlsx"
    export_hosts(inventory, out)

    rows, errors = read_rows(out)
    assert not errors
    assert all(not row.get("password") for row in rows)


def test_unknown_table_format_is_rejected(tmp_path: Path) -> None:
    from firmware_manager.errors import InventoryError

    path = tmp_path / "x.txt"
    path.write_text("hello", encoding="utf-8")
    with pytest.raises(InventoryError, match="不支持的表格格式"):
        read_rows(path)
