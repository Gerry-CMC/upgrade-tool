"""缓存与正确性护栏：清单索引缓存、仓库按 root 分键、整仓 Manifest 缓存的失效。

为什么值得单开一个文件：

1. **索引被反复读** —— ``load_all()`` 对每个 Manifest 都要判一次"是否登记"，旧实现每次
   判定都 ``read_text`` + 逐行正则，整仓加载把同一个 ``MANIFESTS.sha256`` 读 N+1 遍，
   ``is_registered`` 还是线性扫描（O(N·M)）。改成按 ``(mtime_ns, size)`` 守卫的缓存 + 查表。
2. **仓库缓存忽略 root** —— ``AppContext.firmware_repo_at(新目录)`` 旧实现返回**首次**那个
   仓库实例，用户换目录后仍在读旧目录的清单。
3. **整仓 Manifest 缓存没有失效入口** —— 同一个仓库实例被 ctx 长期复用，
   「上传固件」只写磁盘与清单、不碰这个缓存，于是生成计划之后的传送步一直读到
   **上传前**的清单（2026-10-12 现场：刚上传的 IB 卡固件在第 ③ 步被判"仓库里找不到
   manifest"，界面弹出「没有要传送的文件」）。

4. **清单文档缓存只按路径分键** —— ``AppContext`` 在界面进程里长期存活，而清单会被
   「主机清单」编辑器 / Excel 导入 / 手工编辑**就地改写**。2026-10-16 现场：11:43:47
   才补上的 ``bmc_address``，11:45:53 启动的 Job 仍读不到，于是「断电冷启动」判
   "未配置 BMC 地址"、退回被控机 KCS，最后以一个现场看不懂原因的 ``TOOL_MISSING``
   收尾 —— 固件已经刷上去了，激活却没下发。

负向验证：把 :meth:`ManifestIndexValidator.load_index` 的缓存分支删掉 → `test_index_is_read_once_per_load` 变红；
把 ``firmware_repo_at`` 改回"只建一次" → ``test_repo_cache_is_keyed_by_root`` 变红；
把 :meth:`FirmwareRepository.load_all` 的戳记守卫删掉 → ``test_upload_after_a_cached_load_is_visible`` 等三条变红；
把 :meth:`AppContext.inventory` 的戳记守卫删回 ``if cached is None`` →
``test_inventory_cache_is_invalidated_when_the_file_is_rewritten`` 变红。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.catalog import ProductModel
from firmware_manager.cli.context import AppContext
from firmware_manager.config import Settings
from firmware_manager.distribution_plan import firmware_distribution_items, product_tool_items
from firmware_manager.errors import InventoryError, ManifestSchemaError
from firmware_manager.firmware_repo import (
    FirmwareDraft,
    FirmwareRepository,
    delete_package,
    publish,
)
from firmware_manager.firmware_repo.manifest_index import ManifestIndexValidator
from firmware_manager.paths import Layout
from firmware_manager.product_scope import manifest_of_product, version_plan_of

_INDEX = "MANIFESTS.sha256"
_RELATIVE = "raid/acme/x/1.0/manifest.yaml"


def _validator(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "fw"
    root.mkdir()
    index = root / _INDEX
    index.write_text(f"{'a' * 64}  {_RELATIVE}\n", encoding="utf-8", newline="")
    return root, index


def _spy_reads(monkeypatch: pytest.MonkeyPatch, target: Path) -> dict[str, int]:
    """数 ``target`` 被 ``read_text`` 读了几次（读缓存命中的读数是 0）。"""
    counter = {"n": 0}
    original = Path.read_text

    def counting(self: Path, *args, **kwargs):
        if self == target:
            counter["n"] += 1
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting)
    return counter


# ---------------------------------------------------------------------- #
# 1. 清单索引：一次加载只读一次，且改写后必须重读
# ---------------------------------------------------------------------- #
def test_index_is_read_once_per_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, index = _validator(tmp_path)
    validator = ManifestIndexValidator(root)
    assert validator.is_registered(root / _RELATIVE)  # 先把索引读进来

    counter = _spy_reads(monkeypatch, index)
    for _ in range(5):
        validator.is_registered(root / _RELATIVE)
        assert validator.expected_sha256(root / _RELATIVE) == "a" * 64

    assert counter["n"] == 0, (
        f"索引被重读 {counter['n']} 次 —— load_all 里每个 Manifest 都判一次登记，"
        "不走缓存就会把同一份 MANIFESTS.sha256 读 N+1 遍"
    )


def test_cache_is_invalidated_when_the_index_is_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """缓存不能盖过真相：清单被改写后必须重新读（否则自愈完仍按旧登记判"未登记"）。"""
    import os
    import time

    root, index = _validator(tmp_path)
    validator = ManifestIndexValidator(root)
    assert validator.is_registered(root / _RELATIVE)
    assert validator.expected_sha256(root / _RELATIVE) == "a" * 64

    index.write_text(f"{'b' * 64}  {_RELATIVE}\n", encoding="utf-8", newline="")
    # CI 的 windows 文件系统 mtime_ns 精度较粗，两次等长写入可能落在同一时间戳，
    # 仅靠 (mtime_ns, size) 守卫探不出变化（2026-11-19 py3.14 job 实测偶发红）。
    # 测试自己控制"改写"这个时序变量：显式把 mtime 推进，模拟现实里"隔了一会再改"。
    later = time.time() + 2
    os.utime(index, (later, later))

    assert validator.expected_sha256(root / _RELATIVE) == "b" * 64, (
        "改写清单后仍返回旧哈希 —— 缓存没有失效"
    )


def test_prune_missing_refreshes_the_cache(tmp_path: Path) -> None:
    """``prune_missing`` 是唯一会就地改写清单的路径，改完必须丢掉缓存。"""
    root, index = _validator(tmp_path)
    validator = ManifestIndexValidator(root)
    assert validator.is_registered(root / _RELATIVE)

    # 磁盘上没有这个 manifest → 属"用户删了固件"，prune 会把它从清单里剔掉
    removed = validator.prune_missing()

    assert removed == (_RELATIVE,)
    assert not validator.is_registered(root / _RELATIVE), (
        "被剔除的登记仍报「已登记」—— prune 没有失效缓存，自愈等于白做"
    )


def test_expected_sha256_returns_none_for_an_unregistered_path(tmp_path: Path) -> None:
    """查表版判定必须与旧的线性扫描给出同样的"没有就 None"。"""
    root, _ = _validator(tmp_path)
    validator = ManifestIndexValidator(root)

    assert validator.expected_sha256(root / "raid/acme/other/1.0/manifest.yaml") is None
    assert not validator.is_registered(root / "raid/acme/other/1.0/manifest.yaml")


# ---------------------------------------------------------------------- #
# 2. 固件仓库：按 root 分键
# ---------------------------------------------------------------------- #
def _ctx(tmp_path: Path) -> AppContext:
    workspace = tmp_path / "ws"
    return AppContext(
        settings=Settings(), layout=Layout(root=workspace), settings_path=tmp_path / "settings.yaml"
    )


def test_repo_cache_is_keyed_by_root(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    first = ctx.firmware_repo_at(tmp_path / "repo_a")
    second = ctx.firmware_repo_at(tmp_path / "repo_b")

    assert first is not second, "换了仓库根却返回同一个实例 —— 会继续读旧目录的清单"
    assert first.root == tmp_path / "repo_a"
    assert second.root == tmp_path / "repo_b"


def test_repo_cache_still_reuses_the_same_root(tmp_path: Path) -> None:
    """分键不等于不缓存：同一 root 只建一次，``load_all`` 不会被反复触发。"""
    ctx = _ctx(tmp_path)
    a1 = ctx.firmware_repo_at(tmp_path / "repo_a")
    ctx.firmware_repo_at(tmp_path / "repo_b")
    a2 = ctx.firmware_repo_at(tmp_path / "repo_a")

    assert a1 is a2, "同一仓库根被建了两次 —— 分键缓存失效，会重复扫全仓"


def test_orchestrator_sees_the_most_recently_requested_repo(tmp_path: Path) -> None:
    """``JobOrchestrator._make_runner`` 直接读 ``ctx._firmware_repo``（私有字段）。

    分键后这个字段必须仍然有值，且指向**最近一次请求**的仓库 —— 否则 Runner 拿到空
    Manifest 列表，每台设备都会判 NO_MATCH（见 gui/main.py 里那条历史 Bug 注释）。
    """
    ctx = _ctx(tmp_path)
    assert ctx._firmware_repo is None  # 未请求前保持 None（旧行为）

    ctx.firmware_repo_at(tmp_path / "repo_a")
    ctx.firmware_repo_at(tmp_path / "repo_b")

    assert ctx._firmware_repo is not None
    assert ctx._firmware_repo.root == tmp_path / "repo_b"


# ---------------------------------------------------------------------- #
# 3. 整仓 Manifest 缓存：以清单戳为守卫，上传 / 删除固件后必须重读
# ---------------------------------------------------------------------- #
def _draft(tmp_path: Path, version: str, *, tool: str = "acmecli") -> FirmwareDraft:
    """一份能真实入库的 RAID 固件草稿（镜像现造，落 ``raid/acme/X100/<version>``）。"""
    image = tmp_path / f"x100-{version}.bin"
    image.write_bytes(bytes([len(version)]) * 64)
    return FirmwareDraft(
        vendor="Acme",
        device_type="raid",
        model="X100",
        version=version,
        bin_path=image,
        adapter="MockAdapter",
        tool=tool,
        pci_vendor="1abc",
        pci_device="00e6",
    )


def _repo_one_package(tmp_path: Path) -> Path:
    root = tmp_path / "fw"
    root.mkdir()
    publish(root, _draft(tmp_path, "1.0.0"))
    return root


def test_upload_after_a_cached_load_is_visible(tmp_path: Path) -> None:
    """用户报的那一条：计划期读过一次全仓 → 之后上传固件 → 传送仍看不到新版本。

    同一条 :class:`FirmwareRepository` 被 ``ctx.firmware_repo_at`` 长期复用，
    缓存若不认清单戳，``manifest_of_product`` 就返回 ``None``，界面只剩
    「没有要传送的文件」这句误导性报错。
    """
    root = _repo_one_package(tmp_path)
    repo = FirmwareRepository(root, settings=Settings())
    assert [m.target_version for m in repo.load_all()] == ["1.0.0"]  # 计划期灌缓存

    publish(root, _draft(tmp_path, "2.0.0"))  # 上传新版本（自建仓库对象，不碰本缓存）

    assert sorted(m.target_version for m in repo.load_all()) == ["1.0.0", "2.0.0"], (
        "上传后仍返回上传前的清单 —— Manifest 缓存没有以清单戳为守卫"
    )


def test_distribute_items_sees_a_firmware_uploaded_after_the_plan(tmp_path: Path) -> None:
    """端到端钉住症状：陈旧缓存下固件与工具**双双为空**，弹窗就是这么来的。"""
    root = _repo_one_package(tmp_path)
    (root / "tools").mkdir()
    (root / "tools" / "acmecli").write_bytes(b"#!/bin/sh\n")
    repo = FirmwareRepository(root, settings=Settings())
    repo.load_all()  # 第 ② 步生成计划：把当时的清单缓存进来

    publish(root, _draft(tmp_path, "2.0.0"))  # 之后才上传目标版本

    product = ProductModel(
        model="X100",
        vendor="Acme",
        device_type="raid",
        firmware_dir="raid/acme/X100",
        tool="acmecli",
        pci_ids=("1abc:00e6",),
    )
    plan = version_plan_of((product,), {product.key: "2.0.0"})
    pairs, manifests, problems = firmware_distribution_items(
        repo,
        plan,
        lambda p, v: manifest_of_product(repo, root, p, v, manifests=repo.load_all()),
    )
    tool_items, tool_problems, _owners = product_tool_items(root, manifests)

    assert problems == () and tool_problems == (), (
        f"刚上传的固件被读成「仓库里找不到 manifest」：{problems} {tool_problems}"
    )
    assert [str(item.local_path.name) for _manifest, item in pairs] == ["x100-2.0.0.bin"]
    assert [str(item.local_path.name) for item in tool_items] == ["acmecli"], (
        "固件项为空会连带工具项也为空 —— 两者皆空时向导就弹「没有要传送的文件」"
    )


def test_deleting_the_last_package_is_not_masked_by_the_cache(tmp_path: Path) -> None:
    """删掉最后一个固件会把清单整个删除：缓存必须跟着作废，不能继续报"有货"。"""
    root = _repo_one_package(tmp_path)
    repo = FirmwareRepository(root, settings=Settings())
    assert repo.load_all()

    delete_package(root, next(root.rglob("manifest.yaml")))

    with pytest.raises(ManifestSchemaError, match="缺少完整性清单"):
        repo.load_all()


def test_the_stamp_guard_does_not_disable_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """守卫不是"取消缓存"：清单没变时仍不得重复读每个 manifest.yaml。"""
    root = _repo_one_package(tmp_path)
    repo = FirmwareRepository(root, settings=Settings())
    repo.load_all()

    counter = _spy_reads(monkeypatch, next(root.rglob("manifest.yaml")))
    for _ in range(5):
        repo.load_all()

    assert counter["n"] == 0, (
        f"manifest.yaml 被重读 {counter['n']} 次 —— 戳记守卫退化成了每次都重扫全仓"
    )


# ---------------------------------------------------------------------- #
# 4. 清单文档缓存：按 (路径, 文件戳记) 守卫 —— 就地改写必须失效
# ---------------------------------------------------------------------- #
def _write_inventory(path: Path, *, bmc_address: str | None = None) -> Path:
    """写一份最小可加载的清单（``bmc_address`` 可选：用来模拟"后来才补上 BMC"）。"""
    body = "hosts:\n  - id: srv-004\n    address: 172.17.234.150\n    username: root\n"
    if bmc_address:
        body += f"    bmc_address: {bmc_address}\n"
    path.write_text(body, encoding="utf-8")
    return path


def _bmc_of(document) -> str | None:
    return next(host for host in document.hosts if host.id == "srv-004").bmc_address


def test_inventory_cache_is_invalidated_when_the_file_is_rewritten(tmp_path: Path) -> None:
    """2026-10-16 现场：11:43:47 才补的 ``bmc_address``，11:45:53 启动的 Job 仍读不到。

    界面进程长期存活，清单却被「主机清单」编辑器 / Excel 导入 / 手工编辑就地改写 ——
    只按路径分键的缓存会把旧文档一直喂给执行路径：``_try_oob_power_cycle`` 拿到
    ``bmc_address=None`` → 判"未配置 BMC 地址" → 退回被控机 KCS（那边也没装 ipmitool）
    → 终态 ``TOOL_MISSING``。固件刷了、激活没下发，现场看不懂为什么。
    """
    ctx = _ctx(tmp_path)
    path = _write_inventory(tmp_path / "hosts.yaml")
    assert _bmc_of(ctx.inventory(path)) is None  # 先灌一次缓存：此时清单里没有 BMC

    _write_inventory(path, bmc_address="172.17.233.150")

    assert _bmc_of(ctx.inventory(path)) == "172.17.233.150", (
        "清单被就地改写后仍返回旧文档 —— 缓存没有以文件戳记为守卫"
    )


def test_inventory_cache_still_reuses_an_unchanged_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """守卫不是"取消缓存"：清单没动时仍不得重复读盘。"""
    ctx = _ctx(tmp_path)
    path = _write_inventory(tmp_path / "hosts.yaml", bmc_address="172.17.233.150")
    ctx.inventory(path)

    counter = _spy_reads(monkeypatch, path)
    for _ in range(5):
        assert _bmc_of(ctx.inventory(path)) == "172.17.233.150"

    assert counter["n"] == 0, "清单被重读 —— 戳记守卫退化成了每次都重新加载"


def test_deleting_the_inventory_is_not_masked_by_the_cache(tmp_path: Path) -> None:
    """清单被删掉后必须如实报错，不能继续拿旧文档糊弄（``stamp is None`` 不认缓存）。"""
    ctx = _ctx(tmp_path)
    path = _write_inventory(tmp_path / "hosts.yaml", bmc_address="172.17.233.150")
    ctx.inventory(path)

    path.unlink()

    with pytest.raises(InventoryError, match="主机清单不存在"):
        ctx.inventory(path)
