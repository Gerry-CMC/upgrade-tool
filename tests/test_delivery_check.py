"""交付校验脚本自身的护栏：合格目录退出 0；每一类已知问题都必须被点名。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_verifier() -> ModuleType:
    path = ROOT / "packaging" / "verify_delivery.py"
    spec = importlib.util.spec_from_file_location("verify_delivery", path)
    assert spec is not None and spec.loader is not None, f"加载不了 {path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_clean_delivery(tmp_path: Path) -> Path:
    from firmware_manager import __version__

    name = f"FirmwareManager_v{__version__}"
    root = tmp_path / name
    (root / "_app" / "config").mkdir(parents=True)
    (root / "_app" / "docs").mkdir()
    (root / "_app" / "gui" / "resources").mkdir(parents=True)
    (root / "_app" / "firmware").mkdir()
    (root / "workspace").mkdir()
    (root / f"{name}.exe").write_text("launcher", encoding="utf-8")
    (root / "README.md").write_text(
        "解压后双击顶层启动器；`workspace/` 是你的工作区，`_app/` 是程序本体。", encoding="utf-8"
    )
    (root / "CHANGELOG.md").write_text(
        f"## [{__version__}] - 2026-12-22\n\n- 首个交付版\n", encoding="utf-8"
    )
    (root / "发行说明.md").write_text(
        f"# FirmwareManager v{__version__} 发行说明\n", encoding="utf-8"
    )
    (root / "_app" / "config" / "settings.yaml").write_text("execution: {}\n", encoding="utf-8")
    for relative in ("_app/docs/GUI用户手册.html", "_app/快速上手_GUI.html", "_app/快速上手_GUI.md"):
        (root / relative).write_text("x", encoding="utf-8")
    (root / "_app" / "gui" / "resources" / "app.ico").write_bytes(b"ico")
    return root


def test_clean_delivery_passes(tmp_path: Path) -> None:
    module = _load_verifier()
    root = _make_clean_delivery(tmp_path)
    assert module.main([str(root)]) == 0


@pytest.mark.parametrize(
    ("mutate", "failed_check"),
    [
        (lambda root: (root / "_app" / "mypy").mkdir(), "无开发工具/测试残留"),
        (lambda root: (root / "_app" / "librt").mkdir(), "无开发工具/测试残留"),
        (lambda root: (root / "_app" / "dead__mypyc.pyd").write_bytes(b"x"), "无 mypyc 核心 pyd"),
        (
            lambda root: (root / "_app" / "config" / "products.yaml").write_text("x", encoding="utf-8"),
            "封存表未落明文",
        ),
        (
            lambda root: (root / "workspace" / "firmware_manager.db").write_bytes(b"db"),
            "workspace/ 不带本机数据",
        ),
        (
            lambda root: (root / "README.md").write_text("运行库在 _internal/ 里", encoding="utf-8"),
            "README 不再提 _internal/",
        ),
        (
            lambda root: (root / "CHANGELOG.md").write_text("## [Unreleased]\n", encoding="utf-8"),
            "CHANGELOG 头部是 [",
        ),
        (
            lambda root: (root / "_app" / "config" / "settings.yaml.bak").write_text("x", encoding="utf-8"),
            "无 .bak 备份进包",
        ),
        (lambda root: (root / "_app" / "firmware").rmdir(), "_app/firmware 存在"),
        (
            lambda root: (root / "发行说明.md").unlink(),
            "必需文件 发行说明.md",
        ),
        (
            lambda root: (root / "发行说明.md").write_text("旧版本说明 v0.0.1\n", encoding="utf-8"),
            "发行说明写的版本是 v",
        ),
    ],
)
def test_each_known_problem_is_reported(tmp_path: Path, capsys, mutate, failed_check: str) -> None:
    module = _load_verifier()
    root = _make_clean_delivery(tmp_path)
    mutate(root)
    assert module.main([str(root)]) == 1
    out = capsys.readouterr().out
    assert f"[FAIL] {failed_check}" in out, out
