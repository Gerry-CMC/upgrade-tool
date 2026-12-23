"""仓库交付卫生只读清单：把"不能随源码带出去"的东西列出来（不删除任何文件）。

用法（在 FirmwareManager/ 下）::

    python packaging/verify_repo_hygiene.py            # 列表 + 汇总；有命中则退出码 1
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT: Path = Path(__file__).resolve().parents[1]

#: (相对路径, 为什么不能交出去)
DEV_PATHS: tuple[tuple[str, str], ...] = (
    (".venv", "开发虚拟环境（体积大、与构建机绑定）"),
    ("build", "PyInstaller 中间产物"),
    ("dist", "PyInstaller 产物"),
    ("dist_nuitka", "Nuitka 产物与 .build 中间目录（交付应只给 zip）"),
    ("workspace", "运行期工作区：DB / 日志 / 报告，含现场数据"),
    ("logs", "运行期日志"),
    ("reports", "运行期报告"),
    ("backup", "运行期备份"),
    (".coverage", "覆盖率数据"),
    (".pytest_cache", "测试缓存"),
    (".mypy_cache", "类型检查缓存"),
    (".ruff_cache", "lint 缓存"),
    (".hypothesis", "属性测试缓存"),
    ("FirmwareManager.egg-info", "editable 安装元数据"),
    ("plan.yaml", "计划文件（审计凭证，含现场设备快照）"),
    ("plan.json", "计划文件"),
    ("master_capability.json", "主控能力探测缓存"),
    ("LINKDATA_IMPLEMENTATION_SUMMARY.md", "开发期实现总结"),
    ("QUICKSTART_LINKDATA.md", "开发期快速上手"),
    ("diagrams", "内部架构图"),
    ("docs/plans", "开发计划"),
    ("inventory/hosts.yaml", "现场主机清单：含 root / BMC 明文口令"),
    ("inventory/hosts.yaml.bak", "主机清单备份：同上"),
    ("_scratch", "开发期一次性探针"),
)

#: 通配命中的文件形态
DEV_GLOBS: tuple[tuple[str, str], ...] = (
    ("config/*.bak", "配置备份（含真实厂商表）"),
    ("config/*.bak*", "配置备份"),
    ("inventory/*.bak*", "清单备份"),
)


@dataclass(frozen=True)
class Finding:
    """一条交付卫生命中。"""

    name: str
    path: str
    reason: str


def scan(root: Path) -> list[Finding]:
    """扫描 ``root``，返回命中的交付卫生问题（只读、不抛异常）。"""
    root = Path(root)
    findings: list[Finding] = []
    for relative, reason in DEV_PATHS:
        path = root / relative
        if path.exists():
            findings.append(Finding(name=path.name, path=relative, reason=reason))
    seen = {item.path for item in findings}
    for pattern, reason in DEV_GLOBS:
        for path in sorted(root.glob(pattern)):
            relative = path.relative_to(root).as_posix()
            if relative in seen:
                continue
            seen.add(relative)
            findings.append(Finding(name=path.name, path=relative, reason=reason))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="仓库交付卫生只读清单")
    parser.add_argument("root", nargs="?", default=str(ROOT))
    args = parser.parse_args(argv)
    root = Path(args.root)
    findings = scan(root)
    for item in findings:
        print(f"[HIT ] {item.path} —— {item.reason}")
    print(f"{len(findings)} 项开发残留 / 敏感文件：{root}")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
