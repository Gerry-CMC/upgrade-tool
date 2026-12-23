"""明文残留扫描脚本自身的护栏（审计口径：数得对、找不到目标时说清楚）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]


def _load_scanner() -> ModuleType:
    path = ROOT / "packaging" / "scan_delivery_strings.py"
    spec = importlib.util.spec_from_file_location("scan_delivery_strings", path)
    assert spec is not None and spec.loader is not None, f"加载不了 {path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_scan_counts_keywords_and_models_in_the_delivery_exe(tmp_path: Path, capsys) -> None:
    module = _load_scanner()
    delivery = tmp_path / "FirmwareManager_v9.9.9"
    (delivery / "_app").mkdir(parents=True)
    exe = delivery / "_app" / "FirmwareManager_v9.9.9.exe"
    exe.write_bytes(b"...Sugon...ps3cli...ps3cli...9560-16i...")
    products = tmp_path / "products.yaml"
    products.write_text("- model: 9560-16i\n- model: TL3260-10i 4G\n", encoding="utf-8")

    assert module.main([str(delivery), "--products", str(products)]) == 0
    out = capsys.readouterr().out
    assert "Sugon" in out
    assert "9560-16i" in out

    counts, hits = module.scan_file(exe, module.KEYWORDS, ("9560-16i", "TL3260-10i 4G"))
    assert counts["ps3cli"] == 2
    assert counts["Sugon"] == 1
    assert hits == ["9560-16i"]


def test_scan_reports_a_missing_delivery(tmp_path: Path, capsys) -> None:
    module = _load_scanner()
    assert module.main([str(tmp_path / "nope")]) == 2
    assert "[FAIL]" in capsys.readouterr().out


def test_known_models_reads_products_yaml(tmp_path: Path) -> None:
    module = _load_scanner()
    path = tmp_path / "products.yaml"
    path.write_text("- model: 9560-16i\n- model: A1\n- model: 9560-16i\n", encoding="utf-8")
    assert module.known_models(path) == ("9560-16i",)
