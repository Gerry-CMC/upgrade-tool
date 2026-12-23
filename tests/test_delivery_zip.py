"""交付 zip 的收口：不带本机 workspace 数据、名字与交付目录同名。"""

from __future__ import annotations

import importlib.util
import zipfile
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]


def _load_zip_delivery() -> ModuleType:
    """按路径加载 packaging/zip_delivery.py（packaging 不是可导入的包）。"""
    path = ROOT / "packaging" / "zip_delivery.py"
    spec = importlib.util.spec_from_file_location("zip_delivery", path)
    assert spec is not None and spec.loader is not None, f"加载不了 {path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_zip_skips_workspace_data_but_keeps_the_empty_dir(tmp_path: Path) -> None:
    module = _load_zip_delivery()
    delivery = tmp_path / "FirmwareManager_v0.1.0"
    (delivery / "_app" / "config").mkdir(parents=True)
    (delivery / "workspace").mkdir()
    (delivery / "workspace" / "firmware_manager.db").write_bytes(b"db")
    (delivery / "_app" / "config" / "settings.yaml").write_text("k: v\n", encoding="utf-8")
    (delivery / "README.md").write_text("readme\n", encoding="utf-8")

    out = module.build_zip(delivery)
    assert out.name == "FirmwareManager_v0.1.0.zip"
    names = set(zipfile.ZipFile(out).namelist())
    assert "FirmwareManager_v0.1.0/workspace/" in names
    assert "FirmwareManager_v0.1.0/workspace/firmware_manager.db" not in names
    assert "FirmwareManager_v0.1.0/_app/config/settings.yaml" in names
    assert "FirmwareManager_v0.1.0/README.md" in names
