"""§28 主控工具库（V1.5）：厂商 CLI **放在哪**、怎么**上传上来**、怎么被分发复用。

背景问题：``storcli64`` / ``arcconf`` / ``ps3cli`` 这些工具以前**没有存放位置** ——
每次分发都要在文件对话框里现找一遍本地路径，换个人、换台机器就得重新找，
还常常找不到同一版本。现在它们有固定的家：``<固件仓库根>/tools/``。

为什么是仓库根下：``FirmwareRepository.tool_copy()`` 本来就在
``<仓库根>/tools/<tool>`` 找升级要用的工具，放这里让"上传一次"同时服务两件事。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from firmware_manager.tool_library import (
    TOOL_LIBRARY_DIRNAME,
    collect_library_tool_items,
    delete_tool,
    import_tool,
    list_tools,
    tool_library_dir,
)

pytestmark = pytest.mark.failure_scenario

_IS_WINDOWS = sys.platform.startswith("win")


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "firmware"
    root.mkdir()
    return root


def test_library_lives_under_the_firmware_repo(tmp_path: Path) -> None:
    """工具库 = ``<固件仓库根>/tools`` —— 与升级期 tool_copy 的查找位置一致。"""
    root = _repo(tmp_path)
    assert tool_library_dir(root) == root / "tools"
    assert TOOL_LIBRARY_DIRNAME == "tools"
    # 只读不建目录：仓库没初始化就凭空多出空目录，会让"有没有工具"说不清
    assert list_tools(root) == ()


def test_import_tool_copies_it_and_makes_it_executable(tmp_path: Path) -> None:
    """上传 = 拷进工具库 + 赋 0755（厂商 CLI 不可执行的话送到目标机也只是个文件）。"""
    root = _repo(tmp_path)
    source = tmp_path / "storcli64"
    source.write_bytes(b"#!/bin/sh\necho storcli\n")

    target = import_tool(root, source)

    assert target.parent == tool_library_dir(root)
    assert target.read_bytes() == source.read_bytes()
    assert [entry.name for entry in list_tools(root)] == ["storcli64"]
    if not _IS_WINDOWS:  # Windows 的 chmod 只有只读位，权限位不可比
        assert target.stat().st_mode & 0o777 == 0o755


def test_import_tool_overwrites_the_same_version_by_default(tmp_path: Path) -> None:
    """同名默认覆盖 —— "重新上传同一版本"就是覆盖，不该报'已存在'把人卡住。"""
    root = _repo(tmp_path)
    source = tmp_path / "arcconf"
    source.write_text("old")
    import_tool(root, source)

    source.write_text("new")
    import_tool(root, source)
    assert (tool_library_dir(root) / "arcconf").read_text() == "new"

    source.write_text("keep-old")
    with pytest.raises(ValueError, match="已经有同名文件"):
        import_tool(root, source, overwrite=False)
    assert (tool_library_dir(root) / "arcconf").read_text() == "new"


@pytest.mark.parametrize("name", ["manifest.yaml", "index.sha256", ".hidden"])
def test_import_tool_refuses_things_that_are_not_a_tool(tmp_path: Path, name: str) -> None:
    """YAML / 哈希清单 / 隐藏文件不是工具 —— 误传进去只会污染工具库。"""
    root = _repo(tmp_path)
    source = tmp_path / name
    source.write_text("x")
    with pytest.raises(ValueError, match="不像一个可执行工具"):
        import_tool(root, source)
    assert list_tools(root) == ()


def test_delete_tool_only_removes_files_inside_the_library(tmp_path: Path) -> None:
    """按**文件名**删，绝不借名字穿出工具库（``../`` 之类一律落空）。"""
    root = _repo(tmp_path)
    source = tmp_path / "ps3cli"
    source.write_bytes(b"ps3cli")
    import_tool(root, source)
    # 工具库外面放一个同名文件，确认删的不是它
    outside = tmp_path / "ps3cli"
    outside.write_bytes(b"do-not-touch")

    assert delete_tool(root, "ps3cli") is True
    assert outside.read_bytes() == b"do-not-touch"
    assert list_tools(root) == ()

    assert delete_tool(root, "ps3cli") is False
    assert delete_tool(root, "../ps3cli") is False


def test_library_items_reuse_the_same_shape_as_manual_files(tmp_path: Path) -> None:
    """从库里勾选的工具与"临时挑本地文件"必须**完全一致**（权限/远端名/哈希）。

    两条路各算一遍的话，同一个工具会传成两份，"已存在且哈希一致就跳过"
    也就跟着失效了。
    """
    from firmware_manager.distribute import collect_tool_items

    root = _repo(tmp_path)
    source = tmp_path / "storcli64"
    source.write_bytes(b"storcli-binary")
    stored = import_tool(root, source)

    from_library = collect_library_tool_items(root, ["storcli64"])
    from_manual = collect_tool_items([stored])

    assert len(from_library) == 1
    assert from_library[0].kind == "tool"
    assert from_library[0].remote_name == from_manual[0].remote_name
    assert from_library[0].sha256 == from_manual[0].sha256
    assert from_library[0].mode == from_manual[0].mode == "0755"


def test_collecting_unknown_names_yields_nothing(tmp_path: Path) -> None:
    """勾了库里没有的名字不能凭空造出一个分发项。"""
    root = _repo(tmp_path)
    assert collect_library_tool_items(root, ["nope"]) == ()


def test_listing_is_sorted_and_ignores_subdirectories(tmp_path: Path) -> None:
    """列表按名字排序（界面上稳定），目录不算工具。"""
    root = _repo(tmp_path)
    for name in ("storcli64", "arcconf", "ps3cli"):
        (tmp_path / name).write_bytes(b"x")
        import_tool(root, tmp_path / name)
    (tool_library_dir(root) / "subdir").mkdir()

    assert [entry.name for entry in list_tools(root)] == ["arcconf", "ps3cli", "storcli64"]
    assert os.path.isdir(tool_library_dir(root) / "subdir")
