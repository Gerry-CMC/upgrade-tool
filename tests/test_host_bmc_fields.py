"""§7 BMC 三字段：地址 / 用户名 / 明文口令（2026-10-14 用户批准）。

为什么必须回归：

* BMC 明文口令是**用户批准**的便利通道（与 SSH password 同级别），但它同时是
  最容易泄漏的一类字段 —— 必须钉住 repr / 序列化 / Excel 导出 / DB 列四处都不带明文；
* bmc_credentials_env 与明文**并存时环境变量优先**是本次批准的优先级；写反了会让
  "环境变量覆盖清单旧口令"静默失效；
* 只配 bmc_address、不配任何凭据必须合法（带外 ping 不需要登录）——旧的
  "有地址就必须有 env 名"硬约束已按批准删除；
* 不写任何 BMC 字段的旧清单行为必须完全不变。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.core.models.host import Host
from firmware_manager.inventory import (
    HostDraft,
    InventoryEditor,
    draft_from_host,
    export_hosts,
    export_template,
    import_into,
    read_rows,
)
from firmware_manager.inventory.loader import InventoryLoader

pytestmark = pytest.mark.failure_scenario

PLAINTEXT = "bmc-super-secret"
ENV_NAME = "BMC_SRV001"


def _inventory(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "hosts.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def _table(tmp_path: Path, header: list[str], rows: list[list]) -> Path:
    from openpyxl import Workbook

    path = tmp_path / "table.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(header)
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    return path


# ---------------------------------------------------------------------- #
# 1) 明文口令合法加载 + bmc_ip 别名
# ---------------------------------------------------------------------- #
def test_plaintext_bmc_password_loads_from_inventory(tmp_path: Path) -> None:
    path = _inventory(
        tmp_path,
        "hosts:\n"
        "  - id: srv001\n"
        "    address: 10.0.0.11\n"
        "    username: root\n"
        "    bmc_address: 10.10.0.11\n"
        "    bmc_username: ADMIN\n"
        f"    bmc_password: {PLAINTEXT}\n",
    )

    host = InventoryLoader(path).load().hosts[0]

    assert host.bmc_address == "10.10.0.11"
    assert host.bmc_username == "ADMIN"
    assert host.bmc_password is not None
    assert host.bmc_password.get_secret_value() == PLAINTEXT


def test_bmc_ip_is_accepted_as_alias(tmp_path: Path) -> None:
    path = _inventory(
        tmp_path,
        "hosts:\n"
        "  - id: srv001\n"
        "    address: 10.0.0.11\n"
        "    username: root\n"
        "    bmc_ip: 10.10.0.11\n",
    )

    host = InventoryLoader(path).load().hosts[0]

    assert host.bmc_address == "10.10.0.11"
    assert host.has_bmc() is True


def test_address_without_any_bmc_credentials_is_valid() -> None:
    """旧的"有地址就必须有 env 名"硬约束已删除：带外 ping 不需要登录。"""
    host = Host(id="srv001", address="10.0.0.11", username="root", bmc_address="10.10.0.11")

    assert host.has_bmc() is True
    assert host.bmc_login() == (None, None)


# ---------------------------------------------------------------------- #
# 2) SecretStr：repr / 序列化都不含明文
# ---------------------------------------------------------------------- #
def _bmc_host(**extra) -> Host:
    return Host(
        id="srv001",
        address="10.0.0.11",
        username="root",
        bmc_address="10.10.0.11",
        bmc_username="ADMIN",
        bmc_password=PLAINTEXT,
        **extra,
    )


def test_secret_password_never_appears_in_repr_or_serialization() -> None:
    host = _bmc_host()

    assert PLAINTEXT not in repr(host)
    assert PLAINTEXT not in str(host)
    assert PLAINTEXT not in str(host.model_dump())
    assert PLAINTEXT not in host.model_dump_json()
    # 但取用仍要拿得到（不能为了"不泄漏"把功能也关掉）
    assert host.bmc_password is not None
    assert host.bmc_password.get_secret_value() == PLAINTEXT


# ---------------------------------------------------------------------- #
# 3) 环境变量优先于明文
# ---------------------------------------------------------------------- #
def test_env_var_takes_priority_over_plaintext(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_NAME, "from-env")
    host = _bmc_host(bmc_credentials_env=ENV_NAME)

    assert host.bmc_login() == ("ADMIN", "from-env")


def test_plaintext_is_used_when_env_var_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_NAME, raising=False)
    host = _bmc_host(bmc_credentials_env=ENV_NAME)

    assert host.bmc_login() == ("ADMIN", PLAINTEXT)


def test_plaintext_is_used_when_env_var_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_NAME, "")
    host = _bmc_host(bmc_credentials_env=ENV_NAME)

    assert host.bmc_login() == ("ADMIN", PLAINTEXT)


@pytest.mark.parametrize("bad", ["p@ssw0rd!", "password", "secret-token"])
def test_env_name_format_validation_is_not_relaxed(bad: str) -> None:
    """bmc_credentials_env 必须仍是环境变量名，不能因为"要过校验"放宽成凭据值。"""
    with pytest.raises(ValueError):
        Host(
            id="srv001",
            address="10.0.0.11",
            username="root",
            bmc_credentials_env=bad,
        )


# ---------------------------------------------------------------------- #
# 4) Excel：三列往返；导出/模板的密码列留空
# ---------------------------------------------------------------------- #
def test_excel_bmc_columns_roundtrip_and_passwords_blank(tmp_path: Path) -> None:
    inventory = _inventory(
        tmp_path, "hosts:\n  - id: old-1\n    address: 10.0.0.1\n    username: root\n"
    )
    table = _table(
        tmp_path,
        [
            "主机ID",
            "显示名",
            "地址IP",
            "端口",
            "用户名",
            "密码",
            "纳管",
            "产品提示",
            "BMC地址IP",
            "BMC用户名",
            "BMC密码",
        ],
        [
            [
                "srv-01",
                "机柜A",
                "10.0.0.1",
                22,
                "root",
                "",
                "是",
                "",
                "10.10.0.1",
                "ADMIN",
                PLAINTEXT,
            ]
        ],
    )

    result = import_into(inventory, table)
    assert result.ok, result.errors
    drafts = {draft.id: draft for draft in InventoryEditor(inventory).drafts()}
    assert drafts["srv-01"].bmc_address == "10.10.0.1"
    assert drafts["srv-01"].bmc_username == "ADMIN"
    assert drafts["srv-01"].bmc_password == PLAINTEXT

    out = tmp_path / "out.xlsx"
    export_hosts(inventory, out)
    rows, errors = read_rows(out)
    assert not errors
    row = next(item for item in rows if item["id"] == "srv-01")
    assert row["bmc_address"] == "10.10.0.1"
    assert row["bmc_username"] == "ADMIN"
    assert not row["bmc_password"], "导出必须把 BMC 密码列留空（约束 12）"


def test_excel_bmc_alias_headers_are_accepted(tmp_path: Path) -> None:
    inventory = _inventory(
        tmp_path, "hosts:\n  - id: old-1\n    address: 10.0.0.1\n    username: root\n"
    )
    table = _table(
        tmp_path,
        ["id", "address", "username", "bmc", "bmc账号", "bmc口令"],
        [["srv-09", "10.0.0.9", "root", "10.10.0.9", "ADMIN", PLAINTEXT]],
    )

    result = import_into(inventory, table)

    assert result.ok, result.errors
    drafts = {draft.id: draft for draft in InventoryEditor(inventory).drafts()}
    assert drafts["srv-09"].bmc_address == "10.10.0.9"
    assert drafts["srv-09"].bmc_username == "ADMIN"
    assert drafts["srv-09"].bmc_password == PLAINTEXT


def test_csv_export_never_writes_bmc_password(tmp_path: Path) -> None:
    inventory = _inventory(
        tmp_path,
        "hosts:\n"
        "  - id: srv-30\n"
        "    address: 10.0.0.30\n"
        "    username: root\n"
        "    bmc_address: 10.10.0.30\n"
        "    bmc_username: ADMIN\n"
        f"    bmc_password: {PLAINTEXT}\n",
    )
    out = tmp_path / "out.csv"

    export_hosts(inventory, out)

    assert PLAINTEXT not in out.read_text(encoding="utf-8-sig")


def test_template_carries_bmc_columns_with_blank_passwords(tmp_path: Path) -> None:
    path = export_template(tmp_path / "tpl.xlsx")

    rows, errors = read_rows(path)

    assert not errors
    assert rows[0]["bmc_address"], "模板示例里应当能看到 BMC 地址列"
    assert all(not row.get("password") and not row.get("bmc_password") for row in rows)


# ---------------------------------------------------------------------- #
# 5) writer：不带 BMC 字段的 upsert 保留原有 BMC 字段与其它进阶字段
# ---------------------------------------------------------------------- #
def test_upsert_without_bmc_fields_keeps_existing_values(tmp_path: Path) -> None:
    path = _inventory(
        tmp_path,
        "hosts:\n"
        "  - id: srv-a\n"
        "    address: 10.0.0.1\n"
        "    username: root\n"
        "    private_key_path: /root/.ssh/id_rsa\n"
        "    bmc_address: 10.9.9.1\n"
        "    bmc_username: ADMIN\n"
        f"    bmc_password: {PLAINTEXT}\n",
    )
    editor = InventoryEditor(path)

    editor.upsert(HostDraft(id="srv-a", address="10.0.0.9", username="root"))
    editor.save()

    entry = InventoryEditor(path).get("srv-a") or {}
    assert entry["address"] == "10.0.0.9"
    assert entry["private_key_path"] == "/root/.ssh/id_rsa"
    assert entry["bmc_address"] == "10.9.9.1"
    assert entry["bmc_username"] == "ADMIN"
    assert entry["bmc_password"] == PLAINTEXT


def test_draft_from_host_carries_address_and_user_but_not_plaintext() -> None:
    draft = draft_from_host(_bmc_host())

    assert draft.bmc_address == "10.10.0.11"
    assert draft.bmc_username == "ADMIN"
    assert draft.bmc_password is None


# ---------------------------------------------------------------------- #
# 6) 旧清单（无 BMC 字段）行为不变 + 旧库自动补列
# ---------------------------------------------------------------------- #
def test_inventory_without_bmc_fields_is_unchanged(tmp_path: Path) -> None:
    path = _inventory(
        tmp_path,
        "hosts:\n  - id: srv001\n    address: 10.0.0.11\n    username: root\n",
    )

    host = InventoryLoader(path).load().hosts[0]

    assert host.bmc_address is None
    assert host.bmc_username is None
    assert host.bmc_password is None
    assert host.has_bmc() is False
    assert host.bmc_login() == (None, None)


def test_bmc_username_is_persisted_but_password_is_never_a_column(tmp_path: Path) -> None:
    from firmware_manager.config import Settings
    from firmware_manager.database.engine import Database
    from firmware_manager.database.orm import HostRow
    from firmware_manager.database.repository import Repository

    db = Database(tmp_path / "fields.db", Settings())
    db.create_all()
    Repository(db).upsert_host(_bmc_host())

    row = db.session().get(HostRow, "srv001")
    assert row is not None
    assert row.bmc_address == "10.10.0.11"
    assert row.bmc_username == "ADMIN"
    assert "bmc_password" not in HostRow.__table__.columns
    db.dispose()


def test_old_db_without_bmc_username_gets_the_column(tmp_path: Path) -> None:
    """旧库缺 hosts.bmc_username 时必须自动补列（不能开库即 no such column）。"""
    from sqlalchemy import text

    from firmware_manager.config import Settings
    from firmware_manager.database.engine import Database, build_engine

    db_path = tmp_path / "old.db"
    engine = build_engine(db_path)
    with engine.connect() as conn:
        conn.execute(
            text(
                "CREATE TABLE hosts ("
                "host_id VARCHAR(64) PRIMARY KEY, hostname VARCHAR(253) NOT NULL, "
                "address VARCHAR(128) NOT NULL, port INTEGER, username VARCHAR(64) NOT NULL, "
                "enabled BOOLEAN, product_hint VARCHAR(128), bmc_address VARCHAR(128), "
                "bmc_credentials_env VARCHAR(128), last_scan_at DATETIME)"
            )
        )
        conn.commit()
    engine.dispose()

    db = Database(db_path, Settings())
    db.create_all()
    with db.engine.connect() as conn:
        columns = {row[1] for row in conn.execute(text("PRAGMA table_info(hosts)"))}
    db.dispose()

    assert "bmc_username" in columns, "旧库未补齐 hosts.bmc_username 列"
    assert "bmc_password" not in columns, "BMC 明文口令绝不建列（约束 12）"
