"""``firmware_manager.atomic_io`` —— 全仓唯一的原子写原语（2026-10-22 收敛）。

收敛前有三份各自实现（仓库 / 报告 / 进度快照）；差异只会在断电时才暴露，
所以这里把三条不变量（同目录 tmp + fsync + replace、LF 落盘、失败清 tmp 且不碰目标）
直接钉在原语上。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager import atomic_io


def test_write_text_uses_lf_and_creates_parent_dirs(tmp_path: Path) -> None:
    """LF 落盘（Windows 文本模式的 \\r\\n 翻译会让字节与哈希跨平台漂移）。"""
    target = tmp_path / "nested" / "depth" / "report.txt"

    written = atomic_io.atomic_write_text(target, "line1\nline2\n")

    assert written == target
    assert target.read_bytes() == b"line1\nline2\n", target.read_bytes()


def test_failed_write_keeps_the_old_file_and_leaves_no_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写到一半抛错 → 目标文件仍是**完整旧内容**，且不留 .tmp 残骸。"""
    target = tmp_path / "MANIFESTS.sha256"
    target.write_bytes(b"old-complete-content\n")

    def boom(stream, content: str) -> None:
        stream.write(content[:8])
        msg = "磁盘写满 / 进程被杀"
        raise OSError(msg)

    monkeypatch.setattr(atomic_io, "_write_text", boom)

    with pytest.raises(OSError):
        atomic_io.atomic_write_text(target, "new-content-that-must-not-land\n")

    assert target.read_bytes() == b"old-complete-content\n"
    assert list(tmp_path.glob(".*.tmp")) == [], "失败后不得留下临时文件"


def test_copy_file_replaces_atomically_and_leaves_no_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """镜像搬运：成功即完整替换；失败不产生半截新文件。"""
    source = tmp_path / "source.bin"
    source.write_bytes(b"firmware-image-bytes" * 1024)
    target = tmp_path / "vendor" / "fw.bin"
    target.parent.mkdir()
    target.write_bytes(b"old-image")

    atomic_io.atomic_copy_file(source, target)
    assert target.read_bytes() == source.read_bytes()
    assert list(target.parent.glob(".*.tmp")) == []

    def boom(*args, **kwargs):
        msg = "来源被拔掉"
        raise OSError(msg)

    monkeypatch.setattr(atomic_io.shutil, "copyfileobj", boom)
    with pytest.raises(OSError):
        atomic_io.atomic_copy_file(source, target)

    assert target.read_bytes() == source.read_bytes(), "失败不得破坏已有目标"
    assert list(target.parent.glob(".*.tmp")) == []
