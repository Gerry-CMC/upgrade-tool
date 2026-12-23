"""scripts/build_manifest_index.py 的 CI 健壮性（§10.2 / 固件仓库护栏）。

背景：示例固件仓库被有意清空后，CI 的「生成固件清单索引」步骤在空仓库上
崩溃——脚本对不存在的目录打印中文，撞上 Windows runner 默认 cp1252 控制台
编码抛 UnicodeEncodeError（exit 1），把整个 PR 门禁染红。

本文件钉住：空/缺失仓库应当被当作**合法的 no-op**（返回 0），且提示信息
在 cp1252 下也能安全编码——固件仓库本就没有 manifest 要登记，不该让
"没有固件"变成 CI 失败。有 manifest 时的索引生成/完整性校验行为不变。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_manifest_index.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_build_manifest_index", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_missing_repo_is_a_noop_with_ascii_safe_output(tmp_path, capsys) -> None:
    """仓库目录不存在：返回 0 且提示只用 ASCII（cp1252 下不崩）。"""
    mod = _load()
    missing = tmp_path / "no-such-fwrepo"

    assert mod.build(missing) == 0
    out = capsys.readouterr().out
    # 提示必须是 cp1252 可编码的；任何中文都会在此抛错。
    out.encode("cp1252")


def test_empty_repo_is_a_noop_with_ascii_safe_output(tmp_path, capsys) -> None:
    """仓库存在但没有 manifest.yaml：同样返回 0 且输出 ASCII 安全。"""
    mod = _load()
    empty = tmp_path / "empty-fwrepo"
    empty.mkdir()

    assert mod.build(empty) == 0
    capsys.readouterr().out.encode("cp1252")


def test_populated_repo_still_builds_index(firmware_repo_root: Path, capsys) -> None:
    """回归护栏：有 manifest 的仓库照旧生成索引并返回 0。"""
    mod = _load()

    assert mod.build(firmware_repo_root) == 0
    capsys.readouterr().out.encode("cp1252")
