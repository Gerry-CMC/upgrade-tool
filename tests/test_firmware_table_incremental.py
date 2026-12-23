"""多选产品型号时的**主线程成本**：路径解析、版本查询、表格重建。

现场症状（2026-10-29）：在第 2 步的「产品型号」下拉里勾选，勾到十几个就开始卡，
勾满 24 个时**每一次点击**要 237 ms，全落在主线程上（界面直接停顿）。

拆开看是三笔账，本文件一条一条钉住：

1. **manifest_of_product 每次都把整仓解析一遍** —— 它拿 source_path 与目标路径比对，
   而 Path.resolve() 在 Windows 上一次 0.43 ms。勾 24 个型号 = 24 遍全仓，实测 2.6 s。
   现在索引只建一次（FirmwareRepository.source_index），且跟着清单戳失效 ——
   上传固件后必须能看见新包。
2. **同一 (型号, 组件) 在一次刷新里被问三遍**（两列下拉 + 状态格）。备忘只在**一次**
   刷新内有效，刷新结束必须清掉，否则上传固件后界面会读到旧结果。
3. **勾第 N 个型号会把前 N-1 行推倒重来**。改为只追加新行，代价从 O(行数) 降到 O(1)；
   但"追加"必须与"整表重建"**逐格等价**，否则就是拿正确性换速度。

负向验证：把 source_index 的缓存守卫删回"每次都建" → 第一组用例变红；
把备忘的 finally 删掉 → test_versions_memo_is_cleared_after_a_refresh 变红；
把追加快路径删掉 → 等价性仍绿（走重建），行为断言仍绿，只是不再测到快路径。
故这里只断言**行为与等价性**，不断言绝对耗时 —— 机器快慢不该让用例变红。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.catalog import ProductModel
from firmware_manager.config import Settings
from firmware_manager.firmware_repo import FirmwareDraft, FirmwareRepository, publish
from firmware_manager.product_scope import index_by_source, manifest_of_product


# ---------------------------------------------------------------------- #
# 1. 路径解析：每个 source_path 只解析一次
# ---------------------------------------------------------------------- #
def _draft(tmp_path: Path, version: str) -> FirmwareDraft:
    image = tmp_path / f"x100-{version}.bin"
    image.write_bytes(bytes([len(version)]) * 64)
    return FirmwareDraft(
        vendor="Acme",
        device_type="raid",
        model="X100",
        version=version,
        bin_path=image,
        adapter="MockAdapter",
        tool="acmecli",
        pci_vendor="1abc",
        pci_device="00e6",
    )


def _product(model: str = "X100") -> ProductModel:
    return ProductModel(
        model=model,
        vendor="Acme",
        device_type="raid",
        firmware_dir=f"raid/acme/{model}",
        tool="acmecli",
        pci_ids=("1abc:00e6",),
    )


def _repo_with_versions(
    tmp_path: Path, versions: tuple[str, ...]
) -> tuple[Path, FirmwareRepository]:
    root = tmp_path / "fw"
    root.mkdir()
    for version in versions:
        publish(root, _draft(tmp_path, version))
    return root, FirmwareRepository(root, settings=Settings())


def test_source_index_resolves_each_path_once_per_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """索引建一次就够：第二次查询**不再**解析整仓路径。

    旧实现在每次 manifest_of_product 里对清单**每一条**都调 resolve()，
    于是"选一个型号"的代价随仓库体积线性上涨 —— 这是多选卡顿的主因。
    """
    import firmware_manager.product_scope as scope

    root, repo = _repo_with_versions(tmp_path, ("1.0.0", "2.0.0", "3.0.0"))
    product = _product()

    calls: list[int] = []
    original = scope._resolve_key

    def counting(path):
        calls.append(1)
        return original(path)

    monkeypatch.setattr(scope, "_resolve_key", counting)

    assert manifest_of_product(repo, root, product, "1.0.0") is not None
    warm = len(calls)

    assert manifest_of_product(repo, root, product, "2.0.0") is not None
    assert len(calls) - warm <= 1, (
        f"第二次查询又解析了 {len(calls) - warm} 个路径 —— 索引没被复用，"
        "勾多个型号时会把整仓重复解析 N 遍"
    )


def test_source_index_sees_a_package_uploaded_after_it_was_cached(tmp_path: Path) -> None:
    """索引必须以清单戳为守卫：上传新包后必须能查到，否则界面看不到新版本。"""
    root, repo = _repo_with_versions(tmp_path, ("1.0.0",))
    product = _product()

    assert manifest_of_product(repo, root, product, "1.0.0") is not None
    assert manifest_of_product(repo, root, product, "2.0.0") is None  # 灌一次索引

    publish(root, _draft(tmp_path, "2.0.0"))  # 上传（自建仓库对象，不碰本缓存）

    found = manifest_of_product(repo, root, product, "2.0.0")
    assert found is not None, "上传后的新版本查不到 —— source_index 没跟清单戳失效"
    assert found.target_version == "2.0.0"


def test_source_index_keeps_the_first_manifest_for_a_repeated_path() -> None:
    """同一路径重复出现时保留**先出现**的那份：与"顺序遍历、首个命中即返回"同义。"""
    from types import SimpleNamespace

    first = SimpleNamespace(id="first", source_path=str(Path("a") / "manifest.yaml"))
    second = SimpleNamespace(id="second", source_path=str(Path("a") / "manifest.yaml"))

    index = index_by_source([first, second])

    assert len(index) == 1
    assert next(iter(index.values())).id == "first"


def test_index_by_source_skips_manifests_without_a_source_path() -> None:
    """没有 source_path 的清单不进索引（也就永远不会被误命中）。"""
    from types import SimpleNamespace

    assert index_by_source([SimpleNamespace(id="x", source_path="")]) == {}


# ---------------------------------------------------------------------- #
# 2 / 3. 界面：备忘必须收口，追加必须与重建逐格等价
# ---------------------------------------------------------------------- #
def _window():
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    w = MainWindow()
    w._warn = lambda _message: None
    return w


def _table_snapshot(w) -> list[tuple]:
    """第 2 步表格的**逐格**快照（单元格文本 + 单元格控件内容/启用态 + tooltip）。"""
    from PySide6.QtWidgets import QComboBox, QLabel

    table = w.firmware_table
    rows: list[tuple] = []
    for row in range(table.rowCount()):
        cells: list[tuple] = []
        for column in range(table.columnCount()):
            widget = table.cellWidget(row, column)
            if isinstance(widget, QComboBox):
                cells.append(
                    (
                        "combo",
                        tuple(widget.itemText(i) for i in range(widget.count())),
                        widget.currentText(),
                        widget.isEnabled(),
                    )
                )
            elif isinstance(widget, QLabel):
                cells.append(("label", widget.text()))
            elif widget is not None:
                cells.append(("box", tuple(child.text() for child in widget.findChildren(QLabel))))
            else:
                item = table.item(row, column)
                cells.append(
                    ("item", item.text() if item else None, item.toolTip() if item else None)
                )
        rows.append(tuple(cells))
    return rows


def test_appending_rows_matches_a_full_rebuild_cell_for_cell() -> None:
    """逐项勾选（走追加快路径）后的表格必须与**整表重建**完全一致。

    这是"只追加"这个优化的**正确性**护栏：快路径一旦漏铺了什么（版本下拉的候选、
    生效方式格、tooltip、行号映射），这里就会逐格报出来。
    """
    w = _window()
    keys = [key for key, _label in w.products_combo.items()]
    assert len(keys) >= 3, "内置产品表少于 3 个型号，测不出多选路径"

    selected: list[str] = []
    for key in keys:
        selected.append(key)
        w.products_combo.set_selected(selected)

    incremental = _table_snapshot(w)
    incremental_rows = dict(w._firmware_row_of)
    assert len(incremental) == len(keys)

    # 抹掉指纹 → 下一次刷新必然整表重建，作为对照
    w._firmware_table_stamp = None
    w._refresh_firmware_table()

    assert _table_snapshot(w) == incremental, (
        "追加出来的表格与整表重建不一致 —— 追加快路径漏铺了某些格子"
    )
    assert dict(w._firmware_row_of) == incremental_rows


def test_unchecking_a_product_falls_back_to_a_full_rebuild() -> None:
    """取消勾选（序列变短 / 中间被删）必须整表重建，行号映射不能错位。"""
    w = _window()
    keys = [key for key, _label in w.products_combo.items()][:3]
    w.products_combo.set_selected(keys)
    assert w.firmware_table.rowCount() == 3

    w.products_combo.set_selected(keys[:2])  # 去掉最后一个

    assert w.firmware_table.rowCount() == 2
    assert set(w._firmware_row_of) == set(keys[:2])
    assert [w.firmware_table.item(r, 0).text() for r in range(2)] == [
        w._catalog.get(key).label for key in keys[:2]
    ]

    # 去掉**中间**那个：剩下的行号必须重排，不能留下空洞或错位
    w.products_combo.set_selected([keys[0], keys[2]])
    assert w.firmware_table.rowCount() == 2
    assert [w.firmware_table.item(r, 0).text() for r in range(2)] == [
        w._catalog.get(keys[0]).label,
        w._catalog.get(keys[2]).label,
    ]
    assert w._firmware_row_of[keys[2]] == 1


def test_versions_memo_is_cleared_after_a_refresh() -> None:
    """备忘只在一次刷新内有效：刷新结束必须复位，否则上传固件后会读到旧结果。"""
    w = _window()
    key = w.products_combo.items()[0][0]

    assert w._versions_memo is None
    w.products_combo.set_selected([key])

    assert w._versions_memo is None, "刷新结束后备忘还留在字段上 —— 下次刷新会读到旧版本"


def test_versions_memo_is_cleared_even_when_the_build_raises() -> None:
    """铺表中途抛异常也要复位（try/finally），不能把一份陈旧备忘留在字段上。"""
    w = _window()
    key = w.products_combo.items()[0][0]

    def boom(_products):
        raise RuntimeError("铺表失败")

    w.products_combo.set_selected([key])

    # 直接调刷新本身：经信号（set_selected）触发时 Qt 会把异常吞掉，测不到 try/finally。
    w._fill_firmware_rows = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        w._refresh_firmware_table()

    assert w._versions_memo is None


def test_a_changed_version_of_an_existing_row_forces_a_full_rebuild() -> None:
    """已有行的目标版本变了就必须整表重建 —— 追加快路径最容易踩的坑。

    勾选只增不减，但仓库里**多了一个版本**（或用户在已有行里换了版本）时，
    那一行的版本下拉与生效方式格都要跟着变。指纹里放两组已选版本正是为了挡住它。

    直接测 :func:`gui.firmware_table_state.can_append_rows`：这是"要不要走快路径"
    的唯一判定点，从界面侧造出"已有行版本变了"要真的往仓库里写固件，代价远大于收益。
    """
    from gui.firmware_table_state import can_append_rows

    w = _window()
    keys = [key for key, _label in w.products_combo.items()][:2]
    w.products_combo.set_selected(keys)

    # 上一轮刷新的指纹：两行都已选好版本
    previous = w._firmware_table_stamp
    assert previous is not None

    # 新产品序列 = 旧序列 + 1 个（追加快路径的形状）
    third = w.products_combo.items()[2][0]
    appended = (
        (*previous[0], third),
        previous[1],
        previous[2],
        dict(previous[3]),
        dict(previous[4]),
    )
    assert can_append_rows(previous, appended, 2) is True, "只追加一个新型号时应走快路径"

    # 但把**已有行**的版本改掉，就必须整表重建
    bumped = (
        appended[0],
        appended[1],
        appended[2],
        {**appended[3], previous[0][0]: "9.9.9"},
        dict(appended[4]),
    )
    assert can_append_rows(previous, bumped, 2) is False, (
        "已有行的版本变了却仍走追加快路径 —— 那一行的下拉与生效方式格不会更新"
    )

    # 只给**新行**补一条默认版本不算变化（勾选时 _on_products_changed 必然会这么做）
    only_new = (
        appended[0],
        appended[1],
        appended[2],
        {**appended[3], third: "1.0.0"},
        dict(appended[4]),
    )
    assert can_append_rows(previous, only_new, 2) is True, (
        '给新行补默认版本被误判成"已有行变了"，追加快路径等于永远走不到'
    )


def test_the_host_count_cache_does_not_hide_an_edited_inventory(tmp_path: Path) -> None:
    """摘要行的台数缓存必须跟着文件失效：改完清单要立刻显示新台数。

    这一行**每次勾选产品型号**都会重画，而 ``InventoryEditor`` 要把整份
    ``hosts.yaml`` 解析一遍（几十台清单时 21 ms）。缓存以 ``(mtime_ns, size)``
    为守卫 —— 若守卫失效，用户改完清单会看到旧台数，那比慢更糟。
    """
    import os
    import time

    w = _window()
    inventory = tmp_path / "hosts.yaml"
    inventory.write_text(
        "hosts:\n  - id: h1\n    address: 10.0.0.1\n  - id: h2\n    address: 10.0.0.2\n",
        encoding="utf-8",
        newline="",
    )

    assert w._inventory_host_count(inventory) == 2
    assert w._inventory_host_count(inventory) == 2  # 命中缓存，结果不变

    inventory.write_text(
        "hosts:\n"
        "  - id: h1\n    address: 10.0.0.1\n"
        "  - id: h2\n    address: 10.0.0.2\n"
        "  - id: h3\n    address: 10.0.0.3\n",
        encoding="utf-8",
        newline="",
    )
    # 文件系统时间戳精度可能只有 1 ms 甚至更粗 —— 显式推进，避免测试本身不稳
    later = time.time() + 5
    os.utime(inventory, (later, later))

    assert w._inventory_host_count(inventory) == 3, (
        "改完主机清单仍显示旧台数 —— 缓存没有跟文件戳失效"
    )


def test_the_host_count_cache_returns_none_for_an_unreadable_file(tmp_path: Path) -> None:
    """读不到就返回 ``None``（摘要行显示"✓"而不带台数），不抛、不弹框。"""
    w = _window()
    assert w._inventory_host_count(tmp_path / "missing.yaml") is None
