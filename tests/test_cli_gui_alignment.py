"""CLI 与 GUI 对齐的验收（2026-10-09）。

对齐的落点**不是"命令体里再写一遍逻辑"**，而是让 CLI 调用与 GUI 同一份实现：

=========================== ==================================================
分叉点                        CLI 走的那份实现
=========================== ==================================================
A 扫描按产品收窄              ``product_scope.scan_narrowing``
B/C 点名产品 + 目标版本        ``planner.build_selected_entry`` +
                             ``product_scope.filter_rows_by_products``
D 逐产品重启                  ``products.reboot_choices`` → 计划条目
F ①′ 补铺工具再重扫           ``product_scope.tool_priming_needed``
G 传送按主机分范围            ``distribution_plan.scoped_distribution``
H 工具来自主控工具库          ``distribution_plan.product_tool_items``
I 执行前批量能力预检          ``capacity.preflight_capacity``
=========================== ==================================================

CLI 专有能力（``--force`` / ``--dry-run`` / ``--hosts`` / 覆盖率非零退出 / 退出码）
**一律保留** —— 对齐只做"CLI 补上 GUI 的行为"，不删 CLI 已有的能力。
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from firmware_manager.catalog import (
    ProductCatalog,
    ProductModel,
    product_from_manifest,
    save_catalog,
)
from firmware_manager.cli.builders import Snapshot
from firmware_manager.cli.main import cli
from firmware_manager.cli.products import (
    parse_bool_pairs,
    parse_pairs,
    reboot_choices,
    resolve_products,
    resolve_version_plan,
)
from firmware_manager.core.models.host import Host

pytestmark = pytest.mark.failure_scenario

_CLI_DIR = Path(__file__).resolve().parent.parent / "firmware_manager" / "cli"

_SETTINGS_BODY = (
    "execution:\n  max_hosts: 2\n  max_devices_per_host: 1\nplan:\n  min_match_ratio: 0.1\n"
)


# ---------------------------------------------------------------------- #
# 夹具：临时配置目录（settings.yaml + products.yaml 同目录，CLI 就是这么找表的）
# ---------------------------------------------------------------------- #
def _make_config(tmp_path: Path) -> Path:
    config = tmp_path / "config"
    config.mkdir(parents=True, exist_ok=True)
    path = config / "settings.yaml"
    path.write_text(_SETTINGS_BODY, encoding="utf-8", newline="")
    return path


def _publish_repo(tmp_path: Path, settings_path: Path, *, version: str = "1.0.0"):
    """现造一份**能加载**的固件仓库（``publish()`` 会刷索引），返回 ``(root, manifest)``。"""
    from firmware_manager.config import load_settings
    from firmware_manager.firmware_repo import FirmwareDraft, publish
    from firmware_manager.firmware_repo.repository import FirmwareRepository

    root = tmp_path / "fw"
    root.mkdir(exist_ok=True)
    image = tmp_path / f"fw-{version}.bin"
    image.write_bytes(b"\x01" * 64)
    publish(
        root,
        FirmwareDraft(
            vendor="Acme",
            device_type="raid",
            model="X100",
            version=version,
            bin_path=image,
            adapter="MockAdapter",
            tool="storcli64",
            pci_vendor="1abc",
            pci_device="00e6",
        ),
    )
    repo = FirmwareRepository(root, settings=load_settings(settings_path))
    return root, list(repo.load_all())[0]


def _catalog_for(settings_path: Path, root: Path, manifest) -> ProductModel:
    """把 manifest 反推成一行产品表，写到 ``settings.yaml`` 旁边。"""
    product = product_from_manifest(manifest, root=root)
    save_catalog(settings_path.parent / "products.yaml", [product])
    return product


def _inventory(tmp_path: Path, *host_ids: str) -> Path:
    from firmware_manager.inventory import HostDraft, InventoryEditor

    path = tmp_path / "hosts.yaml"
    editor = InventoryEditor(path)
    for index, host_id in enumerate(host_ids):
        editor.upsert(
            HostDraft(id=host_id, address=f"10.0.0.{index + 1}", username="root", enabled=True)
        )
    editor.save()
    return path


def _seed_devices(settings_path: Path, workspace: Path, host_id: str, devices) -> None:
    """把设备台账写进 CLI 会读的那个库（同一 ``--workspace`` ⇒ 同一个 SQLite）。"""
    from firmware_manager.cli.context import build_context

    ctx = build_context(settings_path, workspace=workspace)
    ctx.repo.upsert_host(Host(id=host_id, address="10.0.0.1", username="root", enabled=True))
    ctx.repo.upsert_devices(list(devices))


# ---------------------------------------------------------------------- #
# 参数解析（cli/products.py）
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("bad", ["novalue", "=1", "key=", ""])
def test_parse_pairs_rejects_malformed_items(bad: str) -> None:
    import click

    with pytest.raises(click.UsageError):
        parse_pairs((bad,), flag="--product-version")


def test_parse_pairs_rejects_a_duplicate_key() -> None:
    import click

    with pytest.raises(click.UsageError):
        parse_pairs(("a=1", "a=2"), flag="--product-version")


@pytest.mark.parametrize("word", ["yes", "Y", "true", "1", "是"])
def test_parse_bool_pairs_accepts_yes_words(word: str) -> None:
    assert parse_bool_pairs((f"k={word}",), flag="--reboot-for") == {"k": True}


@pytest.mark.parametrize("word", ["no", "N", "false", "0", "否"])
def test_parse_bool_pairs_accepts_no_words(word: str) -> None:
    assert parse_bool_pairs((f"k={word}",), flag="--reboot-for") == {"k": False}


def test_parse_bool_pairs_rejects_other_words() -> None:
    import click

    with pytest.raises(click.UsageError):
        parse_bool_pairs(("k=maybe",), flag="--reboot-for")


# ---------------------------------------------------------------------- #
# 产品 / 版本 / 重启解析
# ---------------------------------------------------------------------- #
def _product(**overrides) -> ProductModel:
    payload = {
        "model": "X100",
        "vendor": "Acme",
        "device_type": "raid",
        "firmware_dir": "raid/Acme/X100",
        "tool": "acmecli",
        "pci_ids": ("1abc:00e6",),
    }
    payload.update(overrides)
    return ProductModel(**payload)


def test_resolve_products_reports_unknown_keys() -> None:
    import click

    catalog = ProductCatalog(products=(_product(),))
    with pytest.raises(click.UsageError) as excinfo:
        resolve_products(catalog, ("acme::nope",))
    assert "acme::nope" in str(excinfo.value)
    assert "acme::x100" in str(excinfo.value)  # 报错里要能看见表内可用项


def test_resolve_products_keeps_table_order() -> None:
    first, second = _product(model="A"), _product(model="B")
    catalog = ProductCatalog(products=(first, second))
    assert resolve_products(catalog, (second.key, first.key)) == (first, second)


def test_resolve_version_plan_falls_back_to_the_newest(tmp_path: Path) -> None:
    product = _product()
    root = tmp_path / "fw"
    for version in ("1.0.0", "2.0.0"):
        target = root / product.firmware_dir / version
        target.mkdir(parents=True)
        (target / "manifest.yaml").write_text("x", encoding="utf-8")

    assert resolve_version_plan((product,), {}, root=root) == ((product, "2.0.0"),)


def test_resolve_version_plan_names_products_without_versions(tmp_path: Path) -> None:
    import click

    with pytest.raises(click.UsageError) as excinfo:
        resolve_version_plan((_product(),), {}, root=tmp_path)
    assert "X100" in str(excinfo.value)


def test_resolve_version_plan_rejects_versions_for_unselected_products() -> None:
    import click

    with pytest.raises(click.UsageError):
        resolve_version_plan((_product(),), {"acme::other": "1.0"}, root=None)


def test_reboot_choices_defaults_to_the_global_flag() -> None:
    product = _product()
    assert reboot_choices((product,), {}, default=False) == {product.key: False}
    assert reboot_choices((product,), {product.key: True}, default=False) == {product.key: True}


def test_reboot_choices_rejects_unselected_products() -> None:
    import click

    with pytest.raises(click.UsageError):
        reboot_choices((_product(),), {"acme::other": True}, default=False)


# ---------------------------------------------------------------------- #
# A. scan 按产品收窄
# ---------------------------------------------------------------------- #
def _stub_discovery(monkeypatch) -> list[dict]:
    """把发现层与建连短路都替掉，返回捕获到的 ``DiscoveryEngine`` 入参列表。"""
    from firmware_manager.core.models.adapter_result import AdapterResult
    from firmware_manager.transport import reachability

    captured: list[dict] = []

    class _FakeEngine:
        def __init__(self, **kwargs) -> None:
            captured.append(kwargs)

        def discover(self):
            return AdapterResult.ok(message="ok", payload={"devices": []})

    import firmware_manager.core.discovery.engine as engine_module

    monkeypatch.setattr(engine_module, "DiscoveryEngine", _FakeEngine)
    monkeypatch.setattr(reachability, "probe_hosts", lambda hosts, **kwargs: {})
    return captured


def test_scan_narrows_discovery_to_the_selected_products(tmp_path: Path, monkeypatch) -> None:
    """给了 ``--product`` 就该把类型/Adapter/点名型号带进发现层（对齐界面 ①）。"""
    settings = _make_config(tmp_path)
    root, manifest = _publish_repo(tmp_path, settings)
    product = _catalog_for(settings, root, manifest)
    inventory = _inventory(tmp_path, "srv-a")
    captured = _stub_discovery(monkeypatch)

    result = CliRunner().invoke(
        cli,
        [
            "scan",
            "-i",
            str(inventory),
            "--product",
            product.key,
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured, result.output
    assert captured[0]["device_types"] == (product.type_enum,)
    assert captured[0]["adapter_names"] == (product.resolved_adapter,)
    assert captured[0]["preferred_models"] == (product.model,)


def test_scan_without_products_stays_full_scan(tmp_path: Path, monkeypatch) -> None:
    """不点名产品 = 全量搜索（与界面"不选型号就是全搜"一致）。"""
    settings = _make_config(tmp_path)
    inventory = _inventory(tmp_path, "srv-a")
    captured = _stub_discovery(monkeypatch)

    result = CliRunner().invoke(
        cli,
        [
            "scan",
            "-i",
            str(inventory),
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured[0]["device_types"] is None
    assert captured[0]["adapter_names"] is None
    assert captured[0]["preferred_models"] is None


# ---------------------------------------------------------------------- #
# B/C/D. plan 点名口径
# ---------------------------------------------------------------------- #
def _plan_inputs(tmp_path: Path, monkeypatch, *, devices):
    import firmware_manager.cli.plan as plan_module

    settings = _make_config(tmp_path)
    root, manifest = _publish_repo(tmp_path, settings)
    product = _catalog_for(settings, root, manifest)
    inventory = _inventory(tmp_path, "srv-a")
    monkeypatch.setattr(
        plan_module,
        "snapshot_of",
        lambda ctx, *, hosts, discover=True: Snapshot(hosts=tuple(hosts), devices=tuple(devices)),
    )
    return settings, root, inventory, product


def _matched_device(device_factory, **overrides):
    payload = {
        "host_id": "srv-a",
        "model": "X100",
        "pci_vendor_id": "1abc",
        "pci_device_id": "00e6",
    }
    payload.update(overrides)
    return device_factory(**payload)


def test_plan_by_products_uses_the_named_version(
    tmp_path: Path, monkeypatch, device_factory
) -> None:
    """``--product`` 走 ``build_selected_entry``（界面第 2 步同一条路）。"""
    from firmware_manager.core.planner.document import load_plan

    settings, root, inventory, product = _plan_inputs(
        tmp_path, monkeypatch, devices=[_matched_device(device_factory)]
    )
    plan_file = tmp_path / "plan.yaml"

    result = CliRunner().invoke(
        cli,
        [
            "plan",
            "-i",
            str(inventory),
            "--firmware",
            str(root),
            "-o",
            str(plan_file),
            "--product",
            product.key,
            "--product-version",
            f"{product.key}=1.0.0",
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output
    document = load_plan(plan_file)
    assert [entry.target_version for entry in document.plans] == ["1.0.0"]
    assert document.summary.upgrade_planned == 1

    # 摘要还要说清"普通重启够不够"：发布向导的 ``FirmwareDraft.reboot_required``
    # 默认 True，所以这一段必然打出来（2026-10-13）。
    assert "生效方式" in result.output
    assert "需主机重启后才生效" in result.output


def _declare_power_cycle(root: Path) -> None:
    """把仓库里那份 manifest 改成"断电冷启动才生效"并重刷索引。

    ``activation`` 与 ``reboot_required`` 是**顶层同级**字段，而入库向导不写
    ``activation``（它是人工判断的产物）。这里直接补一行再刷新清单，
    模拟"现场给这张卡标了 ``"power_cycle_required"``"。
    """
    from firmware_manager.firmware_repo import refresh_index

    manifest_path = next(root.rglob("manifest.yaml"))
    text = manifest_path.read_text(encoding="utf-8")
    manifest_path.write_text(
        text.rstrip("\n") + "\nactivation: power_cycle_required\n",
        encoding="utf-8",
        newline="",
    )
    refresh_index(root)


def test_plan_summary_names_power_cycle_and_the_command(
    tmp_path: Path, monkeypatch, device_factory
) -> None:
    """声明 ``power_cycle_required`` 的产品：摘要必须点出冷启动**并给出命令**。

    现场（2026-10-13）：这类卡普通重启不生效。刷之前不把命令交到人手里，
    操作员刷完只会看到一句"版本不匹配"，根本想不到还要断电冷启动。

    2026-10-13 起平台会在"操作员选了重启"时自己下发一次**被控机本地 KCS** 的
    ``ipmitool chassis power cycle``（用户口径 B-1）；命令仍要留在摘要里 ——
    被控机没装 ipmitool 时现场还是得手动断电。
    """
    from firmware_manager.core.activation import POWER_CYCLE_COMMAND

    settings, root, inventory, product = _plan_inputs(
        tmp_path, monkeypatch, devices=[_matched_device(device_factory)]
    )
    _declare_power_cycle(root)
    plan_file = tmp_path / "plan.yaml"

    result = CliRunner().invoke(
        cli,
        [
            "plan",
            "-i",
            str(inventory),
            "--firmware",
            str(root),
            "-o",
            str(plan_file),
            "--product",
            product.key,
            "--product-version",
            f"{product.key}=1.0.0",
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "生效方式" in result.output
    assert "断电冷启动" in result.output
    assert "普通重启" in result.output
    assert POWER_CYCLE_COMMAND in result.output

    # 计划里必须**盖章**：执行期只读计划条目，不再回头读 Manifest —— 否则"用哪条
    # 命令重启"又变成两个来源（与 reboot 同一条规矩，见 test_reboot_flag_single_source）。
    from firmware_manager.core.planner.document import load_plan

    document = load_plan(plan_file)
    stamped = [entry for entry in document.plans if entry.power_cycle_after_upgrade]
    assert len(stamped) == 1, "声明了冷启动的产品，计划条目必须带上这个标记"
    # 而"要不要重启"仍然只认操作员的 ``--reboot-for``：这条命令没给 → 不重启。
    # 固件声明只能决定"用哪条命令"，永远不能决定"要不要动这台机器"。
    assert not stamped[0].reboot_after_upgrade


def test_plan_by_products_stamps_reboot_per_product(
    tmp_path: Path, monkeypatch, device_factory
) -> None:
    """``--reboot-for`` 是**逐产品**的（对齐界面第 2 步那一列）。"""
    from firmware_manager.core.planner.document import load_plan

    settings, root, inventory, product = _plan_inputs(
        tmp_path, monkeypatch, devices=[_matched_device(device_factory)]
    )
    plan_file = tmp_path / "plan.yaml"

    result = CliRunner().invoke(
        cli,
        [
            "plan",
            "-i",
            str(inventory),
            "--firmware",
            str(root),
            "-o",
            str(plan_file),
            "--product",
            product.key,
            "--reboot-for",
            f"{product.key}=yes",
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output
    document = load_plan(plan_file)
    assert document.plans
    assert all(entry.reboot_after_upgrade is True for entry in document.plans)


def test_plan_by_products_defaults_to_no_reboot(
    tmp_path: Path, monkeypatch, device_factory
) -> None:
    """不给 ``--reboot-for`` 就按全局 ``--no-reboot``（缺省）—— 保守方向。"""
    from firmware_manager.core.planner.document import load_plan

    settings, root, inventory, product = _plan_inputs(
        tmp_path, monkeypatch, devices=[_matched_device(device_factory)]
    )
    plan_file = tmp_path / "plan.yaml"

    result = CliRunner().invoke(
        cli,
        [
            "plan",
            "-i",
            str(inventory),
            "--firmware",
            str(root),
            "-o",
            str(plan_file),
            "--product",
            product.key,
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output
    assert all(entry.reboot_after_upgrade is False for entry in load_plan(plan_file).plans)


def test_plan_by_products_ignores_devices_outside_the_selection(
    tmp_path: Path, monkeypatch, device_factory
) -> None:
    """选中的型号对不上设备时**当场报错**（不生成一份空计划）。"""
    other = device_factory(
        model="Other", pci_vendor_id="ffff", pci_device_id="ffff", board_id="BDZZ"
    )
    settings, root, inventory, product = _plan_inputs(tmp_path, monkeypatch, devices=[other])

    result = CliRunner().invoke(
        cli,
        [
            "plan",
            "-i",
            str(inventory),
            "--firmware",
            str(root),
            "-o",
            str(tmp_path / "plan.yaml"),
            "--product",
            product.key,
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code != 0
    assert "没有属于所选产品的设备" in result.output


# ---------------------------------------------------------------------- #
# E. upgrade 点名口径（不传 --plan）
# ---------------------------------------------------------------------- #
def _upgrade_inputs(tmp_path: Path, monkeypatch, *, devices):
    """``upgrade`` 与 ``plan`` 的 stub 同源，只有 ``snapshot_of`` 的来源模块不同。

    ``upgrade`` 在模块顶层 ``from .builders import ... snapshot_of``，所以必须改
    ``cli/upgrade.py`` 上的那个名字；改 ``cli/plan.py`` 对这条路没有影响。
    """
    import firmware_manager.cli.upgrade as upgrade_module

    settings = _make_config(tmp_path)
    root, manifest = _publish_repo(tmp_path, settings)
    product = _catalog_for(settings, root, manifest)
    inventory = _inventory(tmp_path, "srv-a")
    monkeypatch.setattr(
        upgrade_module,
        "snapshot_of",
        lambda ctx, *, hosts, discover=True: Snapshot(hosts=tuple(hosts), devices=tuple(devices)),
    )
    return settings, root, inventory, product


def test_upgrade_by_products_runs_the_named_version(
    tmp_path: Path, monkeypatch, device_factory
) -> None:
    """``upgrade --product``（不传 ``--plan``）走点名口径，并且真的建出 Task。

    回归（P0）：这里曾写成 ``document = _plan_by_products(...)``，而它返回的是
    ``(document, notes)`` 二元组 —— 非 dry-run 在 ``_capacity_gate`` 读
    ``document.plans`` 时 AttributeError；dry-run 先落一个零 Task 的 Job，再到
    ``build_tasks_from_plan`` 崩。故断言"退出码 0 + Task 数为 1"。
    """
    device = _matched_device(device_factory)
    settings, root, inventory, product = _upgrade_inputs(tmp_path, monkeypatch, devices=[device])
    workspace = tmp_path / "ws"
    _seed_devices(settings, workspace, "srv-a", [device])

    import firmware_manager.core.orchestrator as orchestrator_module

    class _StubOrchestrator:
        """只验证到"装配出 Task"：执行阶段换成不碰网络的替身。"""

        def __init__(self, ctx, *, plan):
            self._plan = plan

        def run(self, *, keep_going: bool = True):
            return list(self._plan.tasks)

    def _stub_finalize(ctx, *, job, results, hostnames, render_reports):
        return SimpleNamespace(
            job=job,
            results=results,
            conservation=SimpleNamespace(ok=True, counted=len(results), total=len(results)),
            reports=(),
            warnings=(),
            forced_overrides=0,
        )

    # ``orchestrator`` 是 upgrade 命令体内的局部导入，改模块属性即可拦住这次执行。
    monkeypatch.setattr(orchestrator_module, "JobOrchestrator", _StubOrchestrator)
    monkeypatch.setattr(orchestrator_module, "finalize_job", _stub_finalize)

    result = CliRunner().invoke(
        cli,
        [
            "upgrade",
            "-i",
            str(inventory),
            "--firmware",
            str(root),
            "--product",
            product.key,
            "--product-version",
            f"{product.key}=1.0.0",
            "--dry-run",
            "--workspace",
            str(workspace),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "待执行 Task=1" in result.output


# ---------------------------------------------------------------------- #
# G/H. distribute 按主机分范围 + 工具来自工具库
# ---------------------------------------------------------------------- #
def _distribute_inputs(tmp_path: Path, *, hosts_devices: dict, with_tool: bool = True):
    settings = _make_config(tmp_path)
    root, manifest = _publish_repo(tmp_path, settings)
    product = _catalog_for(settings, root, manifest)
    inventory = _inventory(tmp_path, *hosts_devices)
    workspace = tmp_path / "ws"
    for host_id, devices in hosts_devices.items():
        _seed_devices(settings, workspace, host_id, devices)
    if with_tool:
        library = root / "tools"
        library.mkdir(parents=True, exist_ok=True)
        (library / "storcli64").write_bytes(b"#!/bin/sh\n")
    return settings, root, inventory, product, workspace


def _other_device(device_factory, host_id: str):
    return device_factory(
        host_id=host_id,
        device_id=f"d-{host_id}",
        model="Nope",
        pci_vendor_id="ffff",
        pci_device_id="ffff",
        board_id="BDZZ",
    )


def test_distribute_by_products_sends_only_to_hosts_with_the_card(
    tmp_path: Path, device_factory
) -> None:
    """机上有这款卡才送（对齐界面第 ③ 步的按主机分范围）。"""
    import json

    with_card = _matched_device(device_factory, host_id="srv-a", device_id="d-a")
    settings, root, inventory, product, workspace = _distribute_inputs(
        tmp_path,
        hosts_devices={"srv-a": [with_card], "srv-b": [_other_device(device_factory, "srv-b")]},
    )

    result = CliRunner().invoke(
        cli,
        [
            "distribute",
            "-i",
            str(inventory),
            "--firmware",
            str(root),
            "--product",
            product.key,
            "--product-version",
            f"{product.key}=1.0.0",
            "--dry-run",
            "--format",
            "json",
            "--workspace",
            str(workspace),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output
    # click 8.2+ 把 stdout / stderr 分开：`output` 是两者合并，JSON 只可能在 stdout
    payload = json.loads(result.stdout)
    assert payload["hosts"] == ["srv-a"]
    assert payload["skipped_hosts"] == ["srv-b"]


def test_distribute_by_products_takes_tools_from_the_library(
    tmp_path: Path, device_factory
) -> None:
    """工具默认从主控工具库取（对齐界面第 ③ 步），不必再逐个 ``--tool`` 找路径。"""
    import json

    device = _matched_device(device_factory, host_id="srv-a", device_id="d-a")
    settings, root, inventory, product, workspace = _distribute_inputs(
        tmp_path, hosts_devices={"srv-a": [device]}
    )

    result = CliRunner().invoke(
        cli,
        [
            "distribute",
            "-i",
            str(inventory),
            "--firmware",
            str(root),
            "--product",
            product.key,
            "--dry-run",
            "--format",
            "json",
            "--workspace",
            str(workspace),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output
    kinds = sorted(item["kind"] for item in json.loads(result.stdout)["files"])
    assert kinds == ["firmware", "tool"]


def test_distribute_without_products_keeps_the_explicit_behaviour(
    tmp_path: Path, device_factory
) -> None:
    """不给 ``--product`` 时保持"整批广播 + 只送 --tool"的旧口径（脚本不受影响）。"""
    import json

    device = _matched_device(device_factory, host_id="srv-a", device_id="d-a")
    settings, root, inventory, _product, workspace = _distribute_inputs(
        tmp_path, hosts_devices={"srv-a": [device]}
    )

    result = CliRunner().invoke(
        cli,
        [
            "distribute",
            "-i",
            str(inventory),
            "--firmware",
            str(root),
            "--dry-run",
            "--format",
            "json",
            "--workspace",
            str(workspace),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output
    # 旧口径：仓库里全部固件；工具库里那份 acmecli 不该被自动带上
    assert [item["kind"] for item in json.loads(result.stdout)["files"]] == ["firmware"]


def test_distribute_dry_run_does_not_touch_the_network(
    tmp_path: Path, device_factory, monkeypatch
) -> None:
    """``--dry-run`` 承诺"不做任何传输"，因此**不探网络** —— 演练结果与实际要连的机器一致。"""
    from firmware_manager.transport import reachability

    def _boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        msg = "dry-run 不该探网络"
        raise AssertionError(msg)

    monkeypatch.setattr(reachability, "probe_hosts", _boom)
    device = _matched_device(device_factory, host_id="srv-a", device_id="d-a")
    settings, root, inventory, product, workspace = _distribute_inputs(
        tmp_path, hosts_devices={"srv-a": [device]}
    )

    result = CliRunner().invoke(
        cli,
        [
            "distribute",
            "-i",
            str(inventory),
            "--firmware",
            str(root),
            "--product",
            product.key,
            "--dry-run",
            "--workspace",
            str(workspace),
            "--settings",
            str(settings),
        ],
    )
    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------- #
# I. 执行前批量能力预检
# ---------------------------------------------------------------------- #
def _fake_capacity_report(*, failures: int = 0):
    items = [
        SimpleNamespace(name=f"硬问题{i}", message="会中途失败", advice="先修它")
        for i in range(failures)
    ]
    return SimpleNamespace(
        verdict="预检结论",
        batch_line="单次并发不要超过 4 台",
        failures=tuple(items),
        warnings=(),
    )


def _gate_ctx(tmp_path: Path):
    return SimpleNamespace(settings=None, layout=SimpleNamespace(root=tmp_path))


def test_capacity_gate_asks_before_continuing_when_there_are_hard_problems(
    tmp_path: Path, monkeypatch
) -> None:
    """硬性问题必须显式确认才继续（对齐界面第 ④ 步的"仍要继续执行吗？"）。"""
    import click
    import click as click_module

    import firmware_manager.capacity as capacity_module
    from firmware_manager.cli.upgrade import _capacity_gate

    monkeypatch.setattr(
        capacity_module, "preflight_capacity", lambda **kwargs: _fake_capacity_report(failures=2)
    )
    prompts: list[str] = []

    def _confirm(prompt, *args, **kwargs):
        prompts.append(str(prompt))
        raise click.Abort()

    monkeypatch.setattr(click_module, "confirm", _confirm)
    with pytest.raises(click.Abort):
        _capacity_gate(
            _gate_ctx(tmp_path),
            document=SimpleNamespace(plans=()),
            target_hosts=[],
            repo=None,
            manifests=[],
            assume_yes=False,
        )
    assert prompts and "硬性问题" in prompts[0]


def test_capacity_gate_is_skipped_by_yes(tmp_path: Path, monkeypatch, capsys) -> None:
    """``--yes`` 与执行前的一次性确认共用同一个开关：有硬问题也不再拦。"""
    import firmware_manager.capacity as capacity_module
    from firmware_manager.cli.upgrade import _capacity_gate

    monkeypatch.setattr(
        capacity_module, "preflight_capacity", lambda **kwargs: _fake_capacity_report(failures=1)
    )
    _capacity_gate(
        _gate_ctx(tmp_path),
        document=SimpleNamespace(plans=()),
        target_hosts=[],
        repo=None,
        manifests=[],
        assume_yes=True,
    )
    assert "批量能力预检" in capsys.readouterr().out


def test_capacity_gate_counts_every_component_of_a_pair_entry(tmp_path: Path, monkeypatch) -> None:
    """CPLD + 固件同升的条目要**两个包都算**：旧 ``entry.firmware_id`` 在多组件下直接抛。

    估算是"这一次要传多少字节"，只算主体那一份会在同升时低估一整份包。
    """
    import firmware_manager.capacity as capacity_module
    from firmware_manager.cli.upgrade import _capacity_gate
    from firmware_manager.constants import PlanAction

    captured: dict = {}
    monkeypatch.setattr(
        capacity_module,
        "preflight_capacity",
        lambda **kwargs: (captured.update(kwargs), _fake_capacity_report())[1],
    )

    cpld_pkg = tmp_path / "cpld.bin"
    cpld_pkg.write_bytes(b"c" * 32)
    fw_pkg = tmp_path / "fw.bin"
    fw_pkg.write_bytes(b"f" * 8)
    paths = {"cpld-1.0.0.5": cpld_pkg, "fw-2.10.0.9": fw_pkg}

    entry = SimpleNamespace(
        host_id="srv-06",
        action=PlanAction.UPGRADE,
        reboot_after_upgrade=False,
        components=(
            SimpleNamespace(manifest_id="cpld-1.0.0.5"),
            SimpleNamespace(manifest_id="fw-2.10.0.9"),
        ),
    )
    _capacity_gate(
        _gate_ctx(tmp_path),
        document=SimpleNamespace(plans=[entry]),
        target_hosts=[SimpleNamespace(id="srv-06")],
        repo=SimpleNamespace(locate=lambda manifest: paths[manifest.id]),
        manifests=[SimpleNamespace(id=key) for key in paths],
        assume_yes=False,
    )

    assert captured["firmware_bytes"] == 32, "同升时只算了主体那一份包（或压根没算）"


def test_capacity_gate_is_quiet_when_everything_passes(tmp_path: Path, monkeypatch, capsys) -> None:
    import firmware_manager.capacity as capacity_module
    from firmware_manager.cli.upgrade import _capacity_gate

    monkeypatch.setattr(
        capacity_module, "preflight_capacity", lambda **kwargs: _fake_capacity_report()
    )
    _capacity_gate(
        _gate_ctx(tmp_path),
        document=SimpleNamespace(plans=()),
        target_hosts=[],
        repo=None,
        manifests=[],
        assume_yes=False,
    )
    out = capsys.readouterr().out
    assert "批量能力预检" in out
    assert "单次并发不要超过 4 台" in out


def test_upgrade_calls_the_capacity_gate_before_creating_the_job() -> None:
    """结构断言：预检必须在 ``upgrade`` 命令体里、且在 ``prepare_job`` 之前被调用。

    走 AST 而不是文本包含 —— 命令体的 docstring 里也写着 ``_capacity_gate``
    （解释它为什么存在），文本匹配会把"解释"当成"调用"。
    """
    tree = ast.parse((_CLI_DIR / "upgrade.py").read_text(encoding="utf-8"))
    func = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "upgrade"
    )

    def _calls(name: str) -> list[ast.Call]:
        return [
            node
            for node in ast.walk(func)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == name
        ]

    gate_calls, prepare_calls = _calls("_capacity_gate"), _calls("prepare_job")
    assert len(gate_calls) == 1, "upgrade 命令体里应当恰好调用一次 _capacity_gate"
    assert prepare_calls, "upgrade 命令体里应当调用 prepare_job"
    assert gate_calls[0].lineno < prepare_calls[0].lineno, "预检必须在 Job 落库之前"


# ---------------------------------------------------------------------- #
# 命令集与 CLI 专有能力（对齐不得删掉它们）
# ---------------------------------------------------------------------- #
def test_cli_keeps_its_own_capabilities() -> None:
    """对齐只做"补上 GUI 的行为"，不删 CLI 已有的能力。"""
    assert set(cli.commands) == {
        "cleanup",
        "distribute",
        "driver",
        "job",
        "plan",
        "report",
        "scan",
        "upgrade",
    }
    upgrade_opts = {opt for param in cli.commands["upgrade"].params for opt in param.opts}
    assert {"--force", "--reason", "--dry-run", "--yes", "--hosts"} <= upgrade_opts
    plan_opts = {opt for param in cli.commands["plan"].params for opt in param.opts}
    assert {"--include", "--exclude"} <= plan_opts
