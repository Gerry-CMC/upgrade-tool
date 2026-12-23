"""交付物明文残留扫描（只读、只报告）—— 把"exe 里还能搜到什么厂商 / 工具 / 型号字样"量化。

背景：客户版把 `products.yaml` / `vendor_mask.yaml` 编译进载荷、不落明文文件，但 Nuitka
**不混淆字符串常量**：Adapter 模块名（`LinkdataRAIDAdapter`）、远程命令的工具二进制名
（`ps3cli` / `sxecli` / `shcacli` / `storcli64`）、PCI 兜底表里的厂商名（`Broadcom`）都是
程序运行必需的数据，改不掉。`--python-flag=no_docstrings` 能把 docstring 这层残留去掉
（实测关键词命中 769 → 431、型号 13 → 2），但会让交付包**启动即崩**：sqlalchemy 在
`sqlalchemy/event/legacy.py::_augment_fn_docs` 里 `assert fn.__doc__`。所以本版没加这个 flag，
残留量按实测基线记下来，发版时对比即可。

这个脚本的定位是**审计而非门禁**：它只打印命中数，供交付说明记录基线、发版时对比
（同一份代码重建后数字应一致；数字突然变大说明有新东西被编进了 exe）。退出码 0 = 扫完，
2 = 目录 / exe 不存在。

用法（在 FirmwareManager/ 下）::

    python packaging/scan_delivery_strings.py dist_nuitka/FirmwareManager_v1.0.0
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

ROOT: Path = Path(__file__).resolve().parents[1]
PRODUCTS: Path = ROOT / "config" / "products.yaml"

#: 要在产物字节里数的字样：厂商名、厂商 CLI 的工具名、常见关键字。
KEYWORDS: tuple[str, ...] = (
    "Sugon",
    "Linkdata",
    "Broadcom",
    "ps3cli",
    "sxecli",
    "shcacli",
    "storcli64",
    "ResetNow",
    "vendor_mask",
)

#: 型号名从 `config/products.yaml` 里读（`- model: xxx` 一行一个）。
_MODEL_RE = re.compile(r"^\s*-\s*model:\s*(.+?)\s*$", re.MULTILINE)
#: 太短的型号名（如 `1160-2X` 只有 7 个字符倒是够；更短的容易误命中普通单词）不收。
_MIN_MODEL_LEN = 5


def known_models(path: Path | None = None) -> tuple[str, ...]:
    """产品表里的型号名（去重、保持表内顺序）。读不到文件就返回空元组。"""
    source = PRODUCTS if path is None else path
    if not source.is_file():
        return ()
    text = source.read_text(encoding="utf-8")
    names = (match.group(1).strip() for match in _MODEL_RE.finditer(text))
    return tuple(dict.fromkeys(name for name in names if len(name) >= _MIN_MODEL_LEN))


def delivery_binaries(delivery: Path) -> list[Path]:
    """交付目录里值得扫的二进制：顶层启动器、`.cmd` 兜底入口、`_app/` 里真正的 exe。"""
    app = delivery / "_app"
    candidates = (
        delivery / f"{delivery.name}.exe",
        delivery / f"{delivery.name}.cmd",
        app / f"{delivery.name}.exe",
    )
    return [path for path in candidates if path.is_file()]


def scan_file(
    path: Path, keywords: tuple[str, ...], models: tuple[str, ...]
) -> tuple[dict[str, int], list[str]]:
    """数一个文件里的关键字命中次数，并返回能在字节里找到的型号名。"""
    data = path.read_bytes()
    counts = {keyword: data.count(keyword.encode("utf-8")) for keyword in keywords}
    hits = [model for model in models if model.encode("utf-8") in data]
    return counts, hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="扫描交付物里的明文厂商名 / 工具名 / 型号名（只读）")
    parser.add_argument("delivery_dir", help="例如 dist_nuitka/FirmwareManager_v1.0.0")
    parser.add_argument("--products", default=str(PRODUCTS), help="型号清单路径（默认 config/products.yaml）")
    args = parser.parse_args(argv)

    delivery = Path(args.delivery_dir)
    if not delivery.is_dir():
        print(f"[FAIL] 交付目录不存在：{delivery}")
        return 2
    binaries = delivery_binaries(delivery)
    if not binaries:
        print(f"[FAIL] 交付目录里没找到可扫的 exe：{delivery}")
        return 2

    models = known_models(Path(args.products))
    print(f"[scan] 交付目录：{delivery}")
    print(f"[scan] 关键词 {len(KEYWORDS)} 个；型号清单 {len(models)} 个（来源 {args.products}）")
    for path in binaries:
        counts, hits = scan_file(path, KEYWORDS, models)
        total = sum(counts.values())
        print(
            f"[scan] {path.relative_to(delivery)}："
            f"关键词命中 {total} 次，型号命中 {len(hits)}/{len(models)}"
        )
        for keyword in KEYWORDS:
            print(f"    {keyword:<12} {counts[keyword]}")
        if hits:
            print("    型号：" + "、".join(hits))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
