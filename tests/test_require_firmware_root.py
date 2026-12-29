"""``require_firmware_root``：固件仓库根的「校验 / 顺手创建」唯一实现。

主控（``MainWindow._require_firmware_dir``）与三个写路径入口（上传固件 / 上传升级工具 /
新固件入库）都走这一个函数，所以这里钉住三条语义：

1. 目录已在 → ``(root, None, False)``，不提示、不落盘；
2. ``create=False``（只读入口）缺目录 → 只回提示，**不建目录**；
3. ``create=True``（写路径 / 启动期）缺目录 → ``mkdir -p``，成功带「已自动创建」提示，
   建不出来（被同名文件占住）回带 ⚠ 的错误提示且不抛异常。
"""

from __future__ import annotations

from pathlib import Path

from firmware_manager.paths import FIRMWARE_ROOT_MISSING_HINT, require_firmware_root


def test_existing_root_is_returned_silently(tmp_path: Path) -> None:
    root = tmp_path / "firmware"
    root.mkdir()
    got, notice, error = require_firmware_root(root)
    assert got == root
    assert notice is None
    assert error is False


def test_read_only_call_does_not_create_anything(tmp_path: Path) -> None:
    root = tmp_path / "firmware"
    got, notice, error = require_firmware_root(root)
    assert got is None
    assert notice == FIRMWARE_ROOT_MISSING_HINT
    assert error is True
    assert not root.exists(), "只读入口不该在磁盘上落东西"


def test_none_path_reports_the_same_hint() -> None:
    got, notice, error = require_firmware_root(None, create=True)
    assert got is None
    assert notice == FIRMWARE_ROOT_MISSING_HINT
    assert error is True


def test_create_builds_nested_missing_dirs(tmp_path: Path) -> None:
    root = tmp_path / "a" / "b" / "firmware"
    got, notice, error = require_firmware_root(root, create=True)
    assert got == root
    assert root.is_dir()
    assert notice is not None and "已自动创建" in notice
    assert error is False

    # 第二次就什么都不说了
    again, notice2, error2 = require_firmware_root(root, create=True)
    assert (again, notice2, error2) == (root, None, False)


def test_create_failure_is_reported_not_raised(tmp_path: Path) -> None:
    blocked = tmp_path / "firmware"
    blocked.write_text("同名文件占住路径", encoding="utf-8")
    got, notice, error = require_firmware_root(blocked, create=True)
    assert got is None
    assert notice is not None and "无法自动创建" in notice and notice.startswith("⚠")
    assert error is True
    assert blocked.is_file(), "不能把占位的文件删掉换成目录"
