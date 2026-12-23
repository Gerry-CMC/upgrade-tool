"""交付物只读校验：退出码 0，才把 dist_nuitka/<版本>/ 发给客户。

它补的是"人工目检"的窟窿 —— 2026-12-22 实测交付物里编进了 mypy（约 20MB）、README 描述的
是另一条产线的布局、CHANGELOG 顶部是 [Unreleased] 而不是交付版本、zip 里带着本机
workspace 的 DB。每一条都能被这个脚本一次认出来。以后新增"必须有什么 / 绝不能有什么"，
往下面的 REQUIRED / FORBIDDEN_* 里加一项即可（tests/test_delivery_check.py 钉住每类问题
都会被点名）。

用法（在 FirmwareManager/ 下）::

    python packaging/verify_delivery.py dist_nuitka/FirmwareManager_v0.1.0
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT: Path = Path(__file__).resolve().parents[1]

#: `_app/config/` 里绝不能出现的文件名（客户版封存：出厂表编译进载荷、不落明文）
SEALED_CONFIG_FILES: tuple[str, ...] = ("products.yaml", "vendor_mask.yaml")

#: `_app/` 里绝不能出现的目录 / 文件（开发期工具与测试残留）
FORBIDDEN_IN_APP: tuple[str, ...] = (
    "mypy",
    "mypy_extensions",
    "librt",
    "pytest",
    "pytest_cov",
    "hypothesis",
    "ruff",
    "tests",
    "_scratch",
)

#: `_app/` 里绝不能出现的文件形态（mypyc 核心扩展）
FORBIDDEN_GLOBS: tuple[str, ...] = ("*__mypyc.pyd",)

#: 交付目录里必须存在的文件（相对交付目录）
REQUIRED: tuple[str, ...] = (
    "README.md",
    "CHANGELOG.md",
    "发行说明.md",
    "_app/config/settings.yaml",
    "_app/docs/GUI用户手册.html",
    "_app/快速上手_GUI.html",
    "_app/快速上手_GUI.md",
    "_app/gui/resources/app.ico",
)

#: 一条检查：(名字, 是否通过, 失败说明)
CheckResult = tuple[str, bool, str]


def package_version() -> str:
    """版本号唯一真源：firmware_manager/__init__.py 的 ``__version__``（与 spec / 界面同源）。"""
    source = ROOT / "firmware_manager" / "__init__.py"
    match = re.search(
        r"""^__version__\s*=\s*["']([^"']+)["']""",
        source.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if match is None:
        raise SystemExit(f"读不到版本号：{source}")
    return match.group(1)


def run_checks(delivery: Path) -> list[CheckResult]:
    """对交付目录逐项体检，返回结果列表（不打印、不抛异常）。"""
    results: list[CheckResult] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))

    delivery = Path(delivery)
    app = delivery / "_app"
    app_name = delivery.name
    version = package_version()

    launchers = [delivery / f"{app_name}.exe", delivery / f"{app_name}.cmd"]
    add("顶层启动器存在", any(path.is_file() for path in launchers), "缺少 <版本>.exe / .cmd 启动器")
    add("_app/ 存在", app.is_dir(), "_app/ 不存在")
    add("workspace/ 存在", (delivery / "workspace").is_dir(), "workspace/ 不存在")
    add(
        "_app/firmware 存在",
        (app / "firmware").is_dir(),
        "缺空的 firmware/ 目录：首屏就绪行会报「固件仓库 ✗」",
    )
    add(
        "交付目录名与版本一致",
        app_name == f"FirmwareManager_v{version}",
        f"{app_name} ≠ FirmwareManager_v{version}",
    )

    for relative in REQUIRED:
        add(f"必需文件 {relative}", (delivery / relative).is_file(), f"缺少 {relative}")

    config_dir = app / "config"
    if config_dir.is_dir():
        leaked = [name for name in SEALED_CONFIG_FILES if (config_dir / name).exists()]
        add("封存表未落明文", not leaked, f"_app/config/ 里出现了封存文件：{leaked}")
        backups = sorted(path.name for path in config_dir.glob("*.bak*"))
        add("无 .bak 备份进包", not backups, f"_app/config/ 带上了备份：{backups}")

    if app.is_dir():
        bad = [name for name in FORBIDDEN_IN_APP if (app / name).exists()]
        add("无开发工具/测试残留", not bad, f"_app/ 里混进了开发期内容：{bad}")
        mypyc = [path.name for pattern in FORBIDDEN_GLOBS for path in app.glob(pattern)]
        add("无 mypyc 核心 pyd", not mypyc, f"_app/ 里有 mypyc 编译产物：{mypyc}")

    readme = delivery / "README.md"
    if readme.is_file():
        text = readme.read_text(encoding="utf-8")
        add(
            "README 讲的是 _app/ 布局",
            "_app/" in text and "workspace/" in text,
            "README 没描述当前交付布局",
        )
        add(
            "README 不再提 _internal/",
            "_internal/" not in text,
            "README 还在描述 PyInstaller 的 _internal/ 布局",
        )

    changelog = delivery / "CHANGELOG.md"
    if changelog.is_file():
        text = changelog.read_text(encoding="utf-8")
        headings = re.findall(r"^## \[([^\]]+)\]", text, re.MULTILINE)
        first = headings[0] if headings else ""
        add(
            f"CHANGELOG 头部是 [{version}] 条目",
            first == version,
            f"CHANGELOG 第一个版本标题是 [{first}]，不是 [{version}]",
        )

    notes = delivery / "发行说明.md"
    if notes.is_file():
        text = notes.read_text(encoding="utf-8")
        add(
            f"发行说明写的版本是 v{version}",
            f"v{version}" in text,
            f"发行说明.md 里找不到 v{version}：客户拿到的是一份对不上号的发行说明",
        )

    workspace = delivery / "workspace"
    if workspace.is_dir():
        junk = [path for path in workspace.rglob("*") if path.is_file()]
        add("workspace/ 不带本机数据", not junk, f"workspace/ 里带着 {len(junk)} 个文件（应为空目录）")

    stale = sorted(path.name for path in delivery.rglob("*.dist.build"))
    add("交付目录内无 .dist.build", not stale, f"交付目录里混进了构建中间目录：{stale}")
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 Nuitka 交付目录（只读）")
    parser.add_argument("delivery_dir", help="例如 dist_nuitka/FirmwareManager_v0.1.0")
    args = parser.parse_args(argv)

    delivery = Path(args.delivery_dir)
    if not delivery.is_dir():
        print(f"[FAIL] 交付目录不存在：{delivery}")
        return 1

    results = run_checks(delivery)
    for name, ok, detail in results:
        print(f"[ OK ] {name}" if ok else f"[FAIL] {name} —— {detail}")
    failed = [item for item in results if not item[1]]
    print(f"{len(results)} 项检查，{len(failed)} 项失败：{delivery}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
