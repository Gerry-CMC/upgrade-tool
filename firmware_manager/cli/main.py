"""``fwmanager`` CLI 入口（PRD §21）—— Windows / Linux 共用同一套命令。

GUI / CLI 只做调用与展示，业务逻辑全部在 Firmware Core（§6）。

退出码约定（§21.1）见 :data:`firmware_manager.constants`：

* ``0`` 成功；``1`` 通用失败；``2`` 参数误用（click 约定）
* ``3`` 报告计数不守恒（报告生成缺陷）
* ``4`` 计划覆盖率低于阈值
* ``5`` 存在 CRITICAL 待人工处置项
* ``130`` 被中断
"""

from __future__ import annotations

import sys

import click

from ..constants import EXIT_INTERRUPTED
from .cleanup import cleanup
from .distribute import distribute
from .driver import driver
from .job import job
from .plan import plan
from .report import report
from .scan import scan
from .upgrade import upgrade

# 回滚功能已于 2026-09-29 停用（用户口径），`rollback` 子命令不注册。
# 实现（`cli/rollback.py`、`core/rollback/`）已随停用移除；git 历史里可回溯。

__all__ = ["cli", "main"]


@click.group(name="fwmanager", help="服务器固件升级平台（无代理：SSH/SFTP 直连目标机）。")
@click.version_option(
    # 必须与 pyproject.toml 的 [project].name 完全一致：importlib.metadata 只做
    # 大小写与 [-_.] 的规范化，``firmware-manager`` 与 ``FirmwareManager``
    # 规范化后并不相等（前者含连字符），写错会直接 PackageNotFoundError。
    package_name="FirmwareManager",
    prog_name="fwmanager",
    message="%(version)s",
)
def cli() -> None:
    """命令组根。子命令各自装配所需 Core 组件（惰性，不在 --help 时建连）。"""


cli.add_command(scan)
cli.add_command(distribute)
cli.add_command(plan)
cli.add_command(upgrade)
cli.add_command(report)
cli.add_command(job)
cli.add_command(cleanup)
cli.add_command(driver)


def main(argv: list[str] | None = None) -> int:
    """``fwmanager`` 控制台入口（``[project.scripts]`` 指向此处）。"""
    try:
        cli.main(args=argv, prog_name="fwmanager", standalone_mode=False)
    except click.ClickException as exc:
        exc.show()
        return exc.exit_code
    except click.Abort:
        click.echo("已中断", err=True)
        return EXIT_INTERRUPTED
    except KeyboardInterrupt:  # pragma: no cover - 交互式中断
        click.echo("已中断", err=True)
        return EXIT_INTERRUPTED
    except SystemExit as exc:  # 子命令显式 raise SystemExit(EXIT_*) 的路径
        return int(exc.code or 0)
    except Exception as exc:
        # 不打印 traceback：栈里可能夹带凭据与内部路径（§19.1 凭据零泄漏）。
        click.echo(f"错误：{type(exc).__name__}: {exc}", err=True)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
