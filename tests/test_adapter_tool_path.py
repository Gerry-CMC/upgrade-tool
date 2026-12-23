"""已分发工具的可用性 + 发现失败的错误码归属（V1.6 现场问题的回归钉子）。

现场症状：**主机页显示"SSH 可达"，但"全部 Adapter 发现失败"，设备页一台都没有。**

根因有两层，本文件各钉一条：

1. **工具送过去了却用不上** —— 「固件及工具传送」把 ``storcli64`` 送到目标机的
   ``execution.distribute_dir``（默认 ``/tmp/fwmanager/dist``），而 Adapter 仍然按
   ``PATH`` 里的裸名字去跑；目标机 ``PATH`` 里没有它，于是每个 Adapter 都报
   ``TOOL_MISSING``。修法是 :meth:`DeviceAdapter.with_tool_path` —— 探测到目标机
   已有该工具时，把该目录加到命令的 ``PATH`` 前面。
2. **"连不上"被报成"没工具"** —— ``_build_adapter`` 以前把 SSH 认证失败也写成
   ``TOOL_MISSING / 无法构造 Adapter``，排障的人会去目标机上找 storcli64，
   而真实原因是密码错了。

``pytestmark`` 打 §28 的 ``failure_scenario`` 标记：这两条都是从"现场故障"倒推出来的。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from firmware_manager.adapters.broadcom.raid import BroadcomRAIDAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import DeviceType, ErrorCode
from firmware_manager.core.discovery.engine import DiscoveryEngine
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.host import Host
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

#: 与 ``constants.DEFAULT_DISTRIBUTE_DIR`` 一致（工具被送到这里）。
_DIST_DIR = "/tmp/fwmanager/dist"


class _FakeExecutor:
    """按需回答"目标机上有没有这个工具"，并记录下发的每一条命令。"""

    def __init__(self, *, tool_present: bool) -> None:
        self.tool_present = tool_present
        self.commands: list[str] = []

    def run(self, command: str, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        if command.startswith("test -x "):
            # 探测靠**回执标记**判定，而不是退出码 —— 只看退出码会被
            # "返回 0 但什么都没干"的替身骗过（真机上就是 noexec 挂载）。
            if self.tool_present:
                return CommandResult(command=command, return_code=0, stdout="fwmanager-tool-ok\n")
            return CommandResult(command=command, return_code=1, stdout="")
        return CommandResult(command=command, return_code=0, stdout="")


def _adapter(executor: _FakeExecutor) -> BroadcomRAIDAdapter:
    stub = SimpleNamespace()
    return BroadcomRAIDAdapter(ssh=stub, sftp=stub, executor=executor, settings=Settings())


# ---------------------------------------------------------------------- #
# 1) 已分发的工具要真的能用上
# ---------------------------------------------------------------------- #
def test_tool_command_gets_pinned_to_the_distributed_directory() -> None:
    """目标机 ``<分发目录>/storcli64`` 存在时，命令里的裸工具名要**钉成绝对路径**。

    V1.10 现场口径：厂商的工具按"进到工具目录、``./ps3cli`` 跑"的方式用，
    只加 ``export PATH`` 对 ``./ps3cli`` 无效（``./`` 找的是当前目录，与 PATH 无关）。
    所以裸名一律换成分发目录下的绝对路径。
    """
    executor = _FakeExecutor(tool_present=True)
    adapter = _adapter(executor)

    adapter._exec("storcli64 /call show all")

    sent = [cmd for cmd in executor.commands if "storcli64" in cmd]
    assert sent, executor.commands
    assert f"{_DIST_DIR}/storcli64" in sent[-1], sent[-1]


def test_dot_slash_tool_invocation_is_normalised() -> None:
    """``./ps3cli``（厂商标称用法）同样被钉成绝对路径。"""
    executor = _FakeExecutor(tool_present=True)
    adapter = _adapter(executor)

    assert adapter.with_tool_path("./storcli64 -v") == f"cd {_DIST_DIR} && {_DIST_DIR}/storcli64 -v"


def test_command_runs_from_the_tool_directory() -> None:
    """改写后整条命令落在工具目录里跑（``cd`` 兜底给相对路径用法）。

    ``cd`` 必须在**改写之后**：它只负责摆正当前目录，自带、可重复。
    """
    executor = _FakeExecutor(tool_present=True)
    adapter = _adapter(executor)

    rewritten = adapter.with_tool_path("storcli64 /c0 show all")

    assert rewritten.startswith(f"cd {_DIST_DIR} && "), rewritten
    # ``cd`` 在绝对路径**之前** —— 否则末尾的重定向/后台符会跑到 cd 上
    assert rewritten.index("cd ") < rewritten.index(f"{_DIST_DIR}/storcli64"), rewritten


def test_tool_command_untouched_when_nothing_was_distributed() -> None:
    """目标机没有已分发的工具 → 命令原样下发（退回"目标机自己装好"的老路）。"""
    executor = _FakeExecutor(tool_present=False)
    adapter = _adapter(executor)

    adapter._exec("storcli64 /call show all")

    assert executor.commands[-1] == "storcli64 /call show all", executor.commands


def test_commands_that_do_not_use_the_tool_are_never_rewritten() -> None:
    """``lspci`` / ``lsblk`` 这些命令不该被塞进一段无用的 cd / 绝对路径。"""
    executor = _FakeExecutor(tool_present=True)
    adapter = _adapter(executor)

    adapter._exec("lspci -nnD")
    adapter._exec("lsblk -o NAME,PKGVER,PHY-DEV")

    assert executor.commands[-2:] == ["lspci -nnD", "lsblk -o NAME,PKGVER,PHY-DEV"]


def test_tool_path_is_not_applied_twice() -> None:
    """幂等：已经带过目录的命令不再叠加（重试与轮询会重复拼同一条命令）。"""
    executor = _FakeExecutor(tool_present=True)
    adapter = _adapter(executor)

    once = adapter.with_tool_path("storcli64 -v")
    twice = adapter.with_tool_path(once)

    assert once == twice
    assert once.count(_DIST_DIR) == 2, once  # 一处 cd + 一处绝对路径，不再叠层


def test_tool_probe_runs_only_once_per_adapter() -> None:
    """探测要缓存 —— 一次扫描里每个 Adapter 只该多花一次 SSH 往返。"""
    executor = _FakeExecutor(tool_present=True)
    adapter = _adapter(executor)

    for _ in range(5):
        adapter._exec("storcli64 -v")

    probes = [cmd for cmd in executor.commands if cmd.startswith("test -x ")]
    assert len(probes) == 1, probes


def test_command_mentioning_a_path_is_not_rewritten() -> None:
    """命令里已经写了绝对路径时不改写 —— 词边界匹配，不是子串包含。"""
    executor = _FakeExecutor(tool_present=True)
    adapter = _adapter(executor)

    assert adapter.with_tool_path("/opt/tools/storcli64 -v") == "/opt/tools/storcli64 -v"
    assert adapter.with_tool_path("cat storcli64.bak") == "cat storcli64.bak"


def test_tool_command_v_is_covered_too() -> None:
    """``command -v storcli64``（HBA 的 detect 就是这么写的）也走同一条路径。

    它问的是"这个名字能不能解析"，把裸名换成绝对路径后语义不变
    （存在即可执行 → 输出该路径；不存在 → 非零退出），
    所以不需要为它保留一条 PATH 前缀的旁路。
    """
    executor = _FakeExecutor(tool_present=True)
    adapter = _adapter(executor)

    adapter._exec("command -v storcli64")

    sent = executor.commands[-1]
    assert sent.startswith(f"cd {_DIST_DIR} && "), sent
    assert f"{_DIST_DIR}/storcli64" in sent, sent


# ---------------------------------------------------------------------- #
# 2) 发现失败要分清"连不上"和"没工具"
# ---------------------------------------------------------------------- #
class _RefusingSSH:
    """连不上的 SSH（认证失败）。"""

    def connect(self) -> AdapterResult:
        return AdapterResult.failed(ErrorCode.AUTH_FAILED, "SSH 认证失败：srv-002")

    def close(self) -> None:  # pragma: no cover - 只在异常路径被调用
        return None


def _host() -> Host:
    return Host(id="srv-002", address="10.0.0.2", username="root", password="pw")


def test_build_adapter_reports_ssh_failure_with_the_real_code(monkeypatch) -> None:
    """SSH 连不上必须报 ``AUTH_FAILED``/``SSH_CONNECT_FAILED``，不能报 TOOL_MISSING。"""
    engine = DiscoveryEngine(host=_host(), settings=Settings())
    monkeypatch.setattr(engine, "_build_ssh", lambda: _RefusingSSH())

    adapter, error = engine._build_adapter("BroadcomRAIDAdapter", lambda _name: None)

    assert adapter is None
    assert error is not None
    assert error["error_code"] == ErrorCode.AUTH_FAILED.value, error
    assert "SSH" in error["message"], error


def test_build_adapter_reports_missing_credentials(monkeypatch) -> None:
    """凭据缺失（``_build_ssh`` 返回 None）也算"连不上"，不是"没工具"。"""
    engine = DiscoveryEngine(host=_host(), settings=Settings())
    monkeypatch.setattr(engine, "_build_ssh", lambda: None)

    _adapter_obj, error = engine._build_adapter("BroadcomRAIDAdapter", lambda _name: None)

    assert error is not None
    assert error["error_code"] == ErrorCode.SSH_CONNECT_FAILED.value, error


def _engine_with_errors(monkeypatch, code: str) -> DiscoveryEngine:
    """把发现收窄到一个假 Adapter，并让它的构造固定失败于 ``code``。"""
    engine = DiscoveryEngine(host=_host(), settings=Settings())
    monkeypatch.setattr(
        DiscoveryEngine,
        "_usable_adapters",
        lambda self, device_type, simulation: (
            ["FakeAdapter"] if device_type is DeviceType.RAID else []
        ),
    )
    monkeypatch.setattr(
        DiscoveryEngine,
        "_build_adapter",
        lambda self, name, get_adapter: (
            None,
            {"adapter": name, "error_code": code, "message": "假失败"},
        ),
    )
    return engine


def test_all_adapters_unreachable_maps_to_ssh_connect_failed(monkeypatch) -> None:
    engine = _engine_with_errors(monkeypatch, ErrorCode.SSH_CONNECT_FAILED.value)

    result = engine.discover()

    assert not result.is_success
    assert result.error_code is ErrorCode.SSH_CONNECT_FAILED, result.message


def test_all_adapters_missing_tools_maps_to_device_not_found(monkeypatch) -> None:
    """连上了、但没有工具 → 不能报成 SSH 失败（下一步是传送工具，不是修网络）。"""
    engine = _engine_with_errors(monkeypatch, ErrorCode.TOOL_MISSING.value)

    result = engine.discover()

    assert not result.is_success
    assert result.error_code is ErrorCode.DEVICE_NOT_FOUND, result.message
    assert "全部 Adapter 发现失败" in result.message
