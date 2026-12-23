"""把 dist_nuitka/<APP_NAME>/ 打成交付 zip —— 比手工打包多做两件对的事。

1. 不把 ``workspace/`` 里的本机数据带出去：客户工作区是空的，上一版手工 zip 里
   带着冒烟测试留下的 ``workspace/firmware_manager.db``。目录条目本身保留，
   客户解压后一眼能看出产物往哪儿放。
2. zip 名与交付目录同名（``<APP_NAME>.zip``），与产物名同源（不另写版本号）。

用法（在 FirmwareManager/ 下）::

    python packaging/zip_delivery.py                          # 自动认 dist_nuitka 下唯一的交付目录
    python packaging/zip_delivery.py dist_nuitka/FirmwareManager_v0.1.0
"""

from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

ROOT: Path = Path(__file__).resolve().parents[1]
OUTPUT_DIR: Path = ROOT / "dist_nuitka"


def _include(relative: Path) -> bool:
    """workspace/ 只保留空目录条目；其余全部收进 zip。"""
    parts = relative.parts
    if not parts:
        return False
    return not (parts[0] == "workspace" and len(parts) > 1)


def build_zip(delivery_dir: Path, output: Path | None = None) -> Path:
    """把 ``delivery_dir`` 整目录（不含 workspace 内容）写成一个 zip，返回 zip 路径。"""
    delivery_dir = Path(delivery_dir)
    if not delivery_dir.is_dir():
        raise FileNotFoundError(delivery_dir)
    app_name = delivery_dir.name
    output = Path(output) if output is not None else delivery_dir.parent / f"{app_name}.zip"
    entries = 0
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{app_name}/", "")
        for path in sorted(delivery_dir.rglob("*")):
            relative = path.relative_to(delivery_dir)
            if not _include(relative):
                continue
            arcname = f"{app_name}/{relative.as_posix()}"
            if path.is_dir():
                archive.writestr(arcname + "/", "")
            else:
                archive.write(path, arcname)
            entries += 1
    print(f"wrote {output} ({output.stat().st_size:,} bytes, {entries} entries)")
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把 Nuitka 交付目录打成 zip")
    parser.add_argument("delivery_dir", nargs="?", default=None, help="默认 dist_nuitka 下唯一的交付目录")
    parser.add_argument("--output", default=None, help="输出 zip 路径（默认与交付目录同级同名）")
    args = parser.parse_args(argv)

    if args.delivery_dir:
        delivery = Path(args.delivery_dir)
    else:
        candidates = [
            path
            for path in OUTPUT_DIR.glob("FirmwareManager_v*")
            if path.is_dir() and not path.name.endswith(".build")
        ]
        if len(candidates) != 1:
            names = ", ".join(sorted(path.name for path in candidates)) or "（无）"
            print(f"dist_nuitka 下有 {len(candidates)} 个候选交付目录（{names}），请显式指定路径")
            return 2
        delivery = candidates[0]

    build_zip(delivery, Path(args.output) if args.output else None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
