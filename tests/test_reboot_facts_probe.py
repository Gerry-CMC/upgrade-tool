"""重启风险因子采集（§17.3 第 3 条）的命令必须**只吐一行**。

现场回归（2026-10-16 11:46:59 的 REBOOT 日志）：

    SESSION=1 MOUNT=0
    0 MULTIPATH=0
    0

一句统计被拆成三行。原因不是解析错，而是 ``grep -c`` 无匹配时**先打印 0、再以退出码 1
结束**，``|| echo 0`` 于是又补了一个 0（``MOUNT`` / ``MULTIPATH`` 各变两行）。

解析端（``_collect_reboot_facts``）本来就按 ``=`` 分词，所以旧输出并不会算错风险因子 ——
这条钉的是**现场可读性**，同时挡住那个 ``|| echo 0`` 兜底在别处复发。
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass

import pytest

from firmware_manager.config import Settings
from firmware_manager.core.preflight.checks import PreflightEngine

_BASH = shutil.which("bash")


@dataclass
class _Result:
    stdout: str = ""
    error_code: object | None = None
    timed_out: bool = False


class _StubExecutor:
    """只记录命令（``_exec_safe`` 要读 ``error_code`` / ``timed_out`` / ``stdout``）。"""

    def __init__(self, stdout: str = "") -> None:
        self.stdout = stdout
        self.command = ""

    def run(self, command: str, timeout: float = 30) -> _Result:
        self.command = command
        return _Result(stdout=self.stdout)


def _reboot_facts_command(stdout: str = "") -> tuple[str, dict[str, bool]]:
    executor = _StubExecutor(stdout)
    engine = PreflightEngine(settings=Settings(), executor=executor)
    # host / device 在本方法里不参与判定（只读 executor），传 None 即可。
    facts = engine._collect_reboot_facts(host=None, device=None)
    return executor.command, facts


def test_reboot_facts_probe_prints_exactly_one_line() -> None:
    if _BASH is None:  # pragma: no cover - Windows 上由 conftest 把 Git-Bash 挂上 PATH
        pytest.skip("需要 bash 才能验证命令输出的行数")
    command, _ = _reboot_facts_command()

    completed = subprocess.run(
        [_BASH, "-c", command], capture_output=True, text=True, timeout=30, check=False
    )

    lines = [line for line in (completed.stdout or "").splitlines() if line.strip()]
    assert len(lines) == 1, (
        "统计命令吐了多行 —— grep -c 无匹配时先打印 0 再返回 1，'|| echo 0' 会补第二个 0"
        f"（2026-10-16 现场日志就是这样被拆成三行的）。实际输出：{lines}"
    )
    assert lines[0].startswith("SESSION=") and "MULTIPATH=" in lines[0], lines[0]


def test_collect_reboot_facts_tolerates_the_old_dirty_output() -> None:
    """解析端仍要吃得下旧的三行输出（按 ``=`` 分词）—— 改的是日志，不是判定口径。"""
    _, facts = _reboot_facts_command("SESSION=1 MOUNT=0\n0 MULTIPATH=0\n0")

    assert facts == {
        "active_sessions": True,
        "active_mounts": False,
        "multipath_active": False,
    }
