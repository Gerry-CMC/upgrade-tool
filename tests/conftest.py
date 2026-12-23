"""pytest 共享夹具（PRD §28）。

**设计原则**：测试**不依赖真实硬件、不依赖 `_fixture/` 目录下的现成文件**。
`_fixture/` 是开发期的临时夹具，会随开发结束删除；测试套件必须自足，
否则"删掉临时目录"就变成"测试全红"。

因此本文件在 `tmp_path` 下**按需生成**固件仓库、清单、配置与工作区，
每一处生成都对应 §10.2 / §7 / §6 的真实 Schema（而不是手搓的字典）。
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

# 让 `tests/` 能 import 到项目包（不依赖 pytest 的 rootdir 推断）。
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# Windows 环境下如果 PATH 里的 bash 指向未就绪的 WSL（或不存在），尝试自动探测 Git-Bash / MSYS
if sys.platform == "win32":
    import os

    _git_bin_candidates = [
        Path(r"C:\Program Files\Git\bin"),
        Path(r"C:\Program Files\Git\usr\bin"),
        Path(r"C:\Program Files (x86)\Git\bin"),
    ]
    for _p in _git_bin_candidates:
        if _p.is_dir() and (_p / "bash.exe").is_file():
            _p_str = str(_p)
            if _p_str not in os.environ.get("PATH", ""):
                os.environ["PATH"] = _p_str + os.pathsep + os.environ.get("PATH", "")
            break

from firmware_manager.constants import (  # noqa: E402
    ControllerMode,
    DeviceType,
    HealthStatus,
)
from firmware_manager.core.models.device import Device  # noqa: E402
from firmware_manager.core.models.host import Host  # noqa: E402

#: 夹具里使用的固件目标/原始版本（与 `manifest.yaml` 保持一致）。
TARGET_VERSION = "2.10.0.6"
ORIGINAL_VERSION = "6.14"

#: 仓库内容（`MANIFESTS.sha256` 的完整内容指纹在计划里落盘，故必须稳定可复现）。
_MANIFEST_YAML = """\
manifest_version: 1
id: bcm-9440-8i-6.14-to-2.10.0.6
vendor: broadcom
device_type: raid
adapter: MockAdapter
identity:
  pci:
    - vendor: "1000"
      device: "10e2"
  board_ids: ["BD01"]
  controller_modes: ["RAID"]
target_version: "{target}"
version:
  field: "FW Package"
  regex: "FW Package\\\\s+([0-9]+\\\\.[0-9]+)"
firmware:
  file: firmware/9440-8i-{target}.bin
  sha256: "{fw_sha}"
upgrade:
  tool: storcli64
  min_tool_version: "007.1005"
  params:
    slot_key: pci_address
verify:
  expected_version: "{target}"
rollback:
  supported: true
  rollback_class: B
  prefer_backup_bank: true
  firmware_file: firmware/9440-8i-{original}.bin
  version: "{original}"
  sha256: "{rb_sha}"
reboot_required: false
risk_level: medium
"""


def _sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return _sha256_of(data)


@pytest.fixture(scope="session")
def firmware_repo_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """构建一个**真实 Schema** 的固件仓库（含 `MANIFESTS.sha256`）。"""
    root = tmp_path_factory.mktemp("fwrepo")
    # 固件二进制内容固定，使 sha256 与 MANIFESTS.sha256 在两轮之间可比对。
    fw_sha = _write(root / "firmware" / f"9440-8i-{TARGET_VERSION}.bin", b"NEW-FW-" + b"A" * 100)
    rb_sha = _write(root / "firmware" / f"9440-8i-{ORIGINAL_VERSION}.bin", b"OLD-FW-" + b"B" * 100)

    manifest_text = _MANIFEST_YAML.format(
        target=TARGET_VERSION, original=ORIGINAL_VERSION, fw_sha=fw_sha, rb_sha=rb_sha
    )
    manifest_path = root / "manifest.yaml"
    # ``newline=""`` 是**必须**的：Windows 上默认的文本模式会把 ``\n`` 翻成 ``\r\n``，
    # 于是磁盘上的字节与索引里记的 sha256 不符，仓库被判"哈希不符"而整仓拒绝加载
    # （症状是"夹具明明是按 Schema 生成的，却一个用例都跑不起来"）。
    manifest_path.write_text(manifest_text, encoding="utf-8", newline="")

    lines = [
        f"{fw_sha}  firmware/9440-8i-{TARGET_VERSION}.bin",
        f"{rb_sha}  firmware/9440-8i-{ORIGINAL_VERSION}.bin",
        f"{_sha256_of(manifest_text.encode())}  manifest.yaml",
    ]
    (root / "MANIFESTS.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="")
    return root


@pytest.fixture
def firmware_repo_with_version(tmp_path: Path) -> Path:
    """一个符合 ``versions_of`` 目录结构的**最小**固件仓库（自带一个已入库版本）。

    ``versions_of(root, product)`` 按 ``<root>/<product.firmware_dir>/<版本>/manifest.yaml``
    找已入库版本。仓库里的真实固件目录可以被开发期清理（``firmware/**/manifest.yaml``
    删除），GUI 契约测试不能因此全红 —— 这里用 ``config/products.yaml`` 里第一个启用
    产品的 ``firmware_dir`` 造出这样一层结构，让 ``_seed_row`` 这类 helper 始终找得到一个
    "有固件的产品"，与仓库当前是否带示例固件解耦（延续本文件"测试自足"的原则）。
    """
    from firmware_manager.catalog import load_catalog

    root = tmp_path / "fwrepo-with-version"
    products_path = Path(__file__).resolve().parent.parent / "config" / "products.yaml"
    catalog = load_catalog(products_path)
    first = catalog.enabled_products[0]
    version_dir = root / first.firmware_dir / TARGET_VERSION
    version_dir.mkdir(parents=True, exist_ok=True)

    fw_name = f"9440-8i-{TARGET_VERSION}.bin"
    fw_sha = _write(version_dir / fw_name, b"GUI-FIXTURE-FW-" + b"C" * 64)
    manifest_text = _MANIFEST_YAML.format(
        target=TARGET_VERSION, original=ORIGINAL_VERSION, fw_sha=fw_sha, rb_sha=fw_sha
    )
    # ``newline=""``：Windows 上别把 \n 翻成 \r\n，避免与哈希失配。
    (version_dir / "manifest.yaml").write_text(manifest_text, encoding="utf-8", newline="")
    (root / "MANIFESTS.sha256").write_text(
        f"{_sha256_of(manifest_text.encode())}  "
        f"{first.firmware_dir}/{TARGET_VERSION}/manifest.yaml\n",
        encoding="utf-8",
        newline="",
    )
    return root


@pytest.fixture(scope="session")
def settings_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """最小可用 settings.yaml（全部取值走默认，只声明并发上限以便断言）。"""
    path = tmp_path_factory.mktemp("cfg") / "settings.yaml"
    path.write_text("execution:\n  max_hosts: 2\n  max_devices_per_host: 1\n", encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _no_post_flash_settle_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """把"flash 后设备稳定等待"与"校验重读版本的未就绪重试"都压到 0，避免每个刷写用例真睡。

    生产路径仍走 runner 模块常量（见 ``TaskRunner._upgrade`` / ``_refresh_until_ready``）；
    这里只针对这两个时长/轮数常量，不碰通用的 ``time.sleep``，以免掩盖 rescan / 重启
    等待等窗口自身的真实计时行为。轮数置 0 使重试循环不进入，保持现有用例的
    discovery 命令条数不变。
    """
    from firmware_manager.core.executor import runner as _runner

    monkeypatch.setattr(_runner, "POST_FLASH_SETTLE_SECONDS", 0, raising=True)
    monkeypatch.setattr(_runner, "POST_FLASH_VERIFY_RETRY_ROUNDS", 0, raising=True)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """每个用例独立工作区（避免用例间通过 logs/backup 互相污染）。"""
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture
def ctx(settings_path: Path, workspace: Path):
    """组装好的 AppContext（与 CLI/GUI 同一装配入口，§6）。"""
    from firmware_manager.cli.context import build_context

    return build_context(settings_path, workspace=workspace)


@pytest.fixture
def inventory_path(tmp_path: Path) -> Path:
    """单主机清单（§7）。"""
    path = tmp_path / "hosts.yaml"
    path.write_text(
        "hosts:\n"
        "  - id: srv001\n"
        "    hostname: srv001\n"
        "    address: 10.0.0.11\n"
        "    port: 22\n"
        "    username: root\n"
        "    enabled: true\n"
        '    known_hosts_fingerprint: "SHA256:AAAABBBB"\n',
        encoding="utf-8",
    )
    return path


@pytest.fixture
def host() -> Host:
    return Host(
        id="srv001",
        hostname="srv001",
        address="10.0.0.11",
        port=22,
        username="root",
        enabled=True,
    )


def make_device(
    *,
    device_id: str = "d-0000_3b_00_0",
    host_id: str = "srv001",
    pci_address: str = "0000:3b:00.0",
    firmware_version: str = ORIGINAL_VERSION,
    model: str = "9440-8i",
    pci_vendor_id: str | None = "1000",
    pci_device_id: str | None = "10e2",
    board_id: str | None = "BD01",
    controller_mode: ControllerMode = ControllerMode.RAID,
    adapter: str | None = "MockAdapter",
    health: HealthStatus = HealthStatus.OPTIMAL,
    backup_bank_version: str | None = ORIGINAL_VERSION,
    controller_index_raw: str | None = "c0",
) -> Device:
    """构造合法 `Device`；每次调用独立显式传参，避免"共享可变夹具"式耦合。"""
    return Device(
        device_id=device_id,
        host_id=host_id,
        device_type=DeviceType.RAID,
        vendor="broadcom",
        model=model,
        pci_address=pci_address,
        pci_vendor_id=pci_vendor_id,
        pci_device_id=pci_device_id,
        board_id=board_id,
        controller_mode=controller_mode,
        controller_index_raw=controller_index_raw,
        firmware_version=firmware_version,
        backup_bank_version=backup_bank_version,
        adapter=adapter,
        health=health,
    )


@pytest.fixture
def device() -> Device:
    return make_device()


@pytest.fixture
def device_factory():
    """`make_device` 的夹具形态 —— 便于用例内造多台设备而不必 import conftest。"""
    return make_device


@pytest.fixture
def manifests(firmware_repo_root: Path, settings_path: Path):
    """已校验加载的 Manifest 元组（含 `MANIFESTS.sha256` 清单校验）。"""
    from firmware_manager.adapters.registry import ensure_adapters_loaded
    from firmware_manager.config import load_settings
    from firmware_manager.firmware_repo.repository import FirmwareRepository

    ensure_adapters_loaded()
    repo = FirmwareRepository(firmware_repo_root, settings=load_settings(settings_path))
    return list(repo.load_all())


# ---------------------------------------------------------------------- #
# 无头 Qt 的顶层窗口护栏
# ---------------------------------------------------------------------- #
def _close_all_top_level_widgets() -> None:
    """把进程里残留的顶层窗口**确定性地**关掉（见下面 autouse 夹具的说明）。"""
    try:
        from PySide6.QtWidgets import QApplication
    except Exception:
        return
    app = QApplication.instance()
    if app is None:
        return
    widgets = list(app.topLevelWidgets())
    if not widgets:
        return
    for widget in widgets:
        try:
            widget.close()
            widget.deleteLater()
        except RuntimeError:  # C++ 对象已经销毁 —— 正是要避免的情形，跳过即可
            continue
    # ``deleteLater`` 要跑一轮事件循环才真正销毁；顺手把绘制队列清空，
    # 免得悬垂的 repaint 留到下一条用例。
    app.processEvents()


@pytest.fixture(autouse=True)
def _destroy_top_level_widgets():
    """每个用例结束后关闭并销毁它留下的顶层窗口。

    **为什么需要**：GUI 用例普遍 ``w = MainWindow()`` + ``w.show()`` 却从不关闭，
    而 ``QApplication`` 是**进程级**的。窗口的最后一个 Python 引用一掉，PySide6 就
    销毁它的 C++ 对象，但 Qt 的绘制队列里可能还排着这个窗口的重绘 —— 下一条用例调
    ``QApplication.processEvents()`` 时，Qt 拿着悬垂指针进 ``paintEvent`` →
    ``painter.drawEllipse`` 直接**访问违例**，整个 pytest 进程连同 summary 一起消失。

    实测（2026-10-09）：同一个 pytest 进程里先跑 141 个用例，再跑
    ``tests/test_job_log.py::test_execution_product_model_column_beats_the_narrow_status_column``
    → ``rc=3221225477``（0xC0000005），那一片 337 个用例**一个结果都拿不到**。
    单独跑该文件却全绿 —— 典型的"跨用例残留窗口 + GC 时机"。

    在**用例边界**收口，而不是赌"GC 不会赶在绘制前跑"：显式 ``close()`` 摘掉绘制注册，
    ``deleteLater()`` + ``processEvents()`` 让销毁在受控时机发生。
    """
    yield
    _close_all_top_level_widgets()
