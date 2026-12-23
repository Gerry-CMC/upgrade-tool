"""CLI（PRD §21）—— Windows / Linux 共用同一套入口 ``fwmanager``。

GUI / CLI 只做调用与展示，业务逻辑全部在 Firmware Core（§6）。
脚手架阶段：参数解析、选项校验、范围与 ``--force`` 边界全部实现；
业务动作为 :func:`~firmware_manager.cli.common.not_implemented` 占位。
"""

from __future__ import annotations

from .main import cli, main

__all__ = ["cli", "main"]
