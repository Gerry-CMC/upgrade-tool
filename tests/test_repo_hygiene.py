"""仓库交付卫生清单：只读扫描，点名 dev 残留 / 凭据 / 旧产物。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]


def _load() -> ModuleType:
    path = ROOT / "packaging" / "verify_repo_hygiene.py"
    spec = importlib.util.spec_from_file_location("verify_repo_hygiene", path)
    assert spec is not None and spec.loader is not None, f"加载不了 {path}"
    module = importlib.util.module_from_spec(spec)
    # dataclass 定义时会按 cls.__module__ 回查 sys.modules[__module__].__dict__，
    # 不先登记就会 AttributeError: 'NoneType' object has no attribute '__dict__'。
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_reports_dev_artifacts_and_credentials(tmp_path: Path) -> None:
    module = _load()
    (tmp_path / ".venv").mkdir()
    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace" / "firmware_manager.db").write_bytes(b"db")
    (tmp_path / "inventory").mkdir()
    (tmp_path / "inventory" / "hosts.yaml").write_text("hosts: []\n", encoding="utf-8")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "products.yaml.bak").write_text("x", encoding="utf-8")

    findings = module.scan(tmp_path)
    names = {item.name for item in findings}
    assert ".venv" in names
    assert "workspace" in names
    assert "hosts.yaml" in names
    assert "products.yaml.bak" in names


def test_clean_repo_has_no_findings(tmp_path: Path) -> None:
    module = _load()
    (tmp_path / "firmware_manager").mkdir()
    (tmp_path / "README.md").write_text("ok", encoding="utf-8")
    assert module.scan(tmp_path) == []
