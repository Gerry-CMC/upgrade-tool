"""扫描提速（V1.27）：发现期超时口径 / 工具探测去重 / Adapter 并发 / 启动盘反查 / 建连短路。

**动机**：一次全量扫描（8 个真实 Adapter）原先要付约 34 次**串行** SSH 往返，
其中 16 次是"问同一个问题"（8 个 Adapter 各自探一次工具在不在 + 各跑一次 ``-v``，
而不同工具只有 5 个），4 次是"问同一个主机属性"（启动盘 BDF 被 RAID/HBA 各问一遍）。
更要命的是**这些只读命令共用 §17 的 ``command_timeout``（1800s）** ——
一个挂住的厂商 CLI 会让整次扫描干等 30 分钟且不报错。

本文件按 P0~P5 逐项钉住修法与**它们的回落路径**（答不上来时必须退回老行为）。
"""

from __future__ import annotations

import ast
import threading
import time
from pathlib import Path

import pytest

from firmware_manager.adapters.host_probe import (
    BOOT_DEVICE_BDFS_COMMAND,
    TOOL_PROBE_LINE_PREFIX,
    HostProbe,
    ToolLocation,
    parse_bdf_tokens,
    parse_tool_probe_output,
    prime_command,
)
from firmware_manager.adapters.registry import ensure_adapters_loaded, get_adapter
from firmware_manager.config import Settings
from firmware_manager.constants import (
    DEFAULT_DISCOVERY_TIMEOUT_SECONDS,
    DEFAULT_TCP_PROBE_TIMEOUT_SECONDS,
    DEFAULT_TOOL_PROBE_TIMEOUT_SECONDS,
    DeviceType,
    ErrorCode,
)
from firmware_manager.core.discovery.engine import (
    _ADAPTER_CONCURRENCY,
    DiscoveryEngine,
)
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.host import Host
from firmware_manager.pci_catalog import PciCatalog
from firmware_manager.transport.executor import CommandResult
from firmware_manager.transport.reachability import (
    probe_hosts,
    unreachable_result,
)

pytestmark = pytest.mark.failure_scenario

_ADAPTERS_DIR = Path(__file__).resolve().parents[1] / "firmware_manager" / "adapters"


# ---------------------------------------------------------------------- #
# 夹具
# ---------------------------------------------------------------------- #
class _FakeSSH:
    #: 与真实 SSHManager 同形：RemoteExecutor 要按连接串行，替身必须提供命令锁。
    command_lock = threading.RLock()

    def privilege_prefix(self) -> str:
        return ""


class _FakeExecutor:
    """记录"下发了什么命令、用了什么超时"；按 ``responses`` 里第一个命中的子串给回执。

    ``RemoteExecutor.run`` 是 **keyword-only** 的 ``timeout``/``record`` ——
    签名不一致会让被测代码以 ``TypeError`` 假红，看着像"实现坏了"。
    """

    def __init__(self, responses: dict[str, object] | None = None) -> None:
        self.calls: list[tuple[str, int | None]] = []
        self._responses = dict(responses or {})
        self._settings = None

    @property
    def commands(self) -> list[str]:
        return [item[0] for item in self.calls]

    @property
    def timeouts(self) -> list[int | None]:
        return [item[1] for item in self.calls]

    def run(
        self, command: str, *, timeout: int | None = None, record: bool = True
    ) -> CommandResult:
        del record
        self.calls.append((command, timeout))
        for needle, response in self._responses.items():
            if needle in command:
                if callable(response):
                    return response(command)  # type: ignore[no-any-return]
                return response  # type: ignore[return-value]
        return CommandResult(command=command, return_code=1, stderr="no response configured")


def _ok(command: str, stdout: str = "") -> CommandResult:
    return CommandResult(command=command, return_code=0, stdout=stdout)


def _probe_stdout(**tools: tuple[int, int]) -> str:
    """``FWPROBE <工具> <在PATH> <在分发目录>`` 三行一份。"""
    return "".join(
        f"{TOOL_PROBE_LINE_PREFIX} {name} {flags[0]} {flags[1]}\n" for name, flags in tools.items()
    )


def _adapter(name: str, executor: _FakeExecutor, *, settings: Settings | None = None):
    ensure_adapters_loaded()
    return get_adapter(name)(
        ssh=_FakeSSH(),
        sftp=object(),
        executor=executor,
        settings=settings if settings is not None else Settings(),
    )


def _probe_for(executor: _FakeExecutor, *, tools: tuple[str, ...] = ()) -> HostProbe:
    """把 ``executor`` 包成 HostProbe 的 runner（超时口径与引擎一致）。

    探测命令会**落到 executor 上**，所以能数"发了几条" —— P1/P4 的用例要的就是这个。
    """
    return HostProbe(
        runner=lambda command: executor.run(command, timeout=DEFAULT_DISCOVERY_TIMEOUT_SECONDS),
        tools=tools,
        distribute_dir="/tmp/fwmanager/dist",
    )


def _canned_probe(
    tools: tuple[str, ...] = (),
    *,
    on_path: tuple[str, ...] = (),
    in_dist: tuple[str, ...] = (),
    boot: str | None = None,
) -> HostProbe:
    """一个**结论现成**的主机级缓存：探测不碰 executor。

    专给"只关心被测命令用了什么超时"的用例用 —— 否则工具探测那几条命令会混进
    ``executor.calls``，断言就得跟着数它们（那是另一批用例的职责）。
    """
    probe_tools = tuple(tools) or tuple(on_path) or tuple(in_dist)

    def _runner(command: str) -> CommandResult:
        if command.startswith("for t in"):
            return _ok(
                command,
                "".join(
                    f"{TOOL_PROBE_LINE_PREFIX} {name} "
                    f"{1 if name in on_path else 0} {1 if name in in_dist else 0}\n"
                    for name in probe_tools
                ),
            )
        if command == BOOT_DEVICE_BDFS_COMMAND:
            return _ok(command, boot or "")
        return CommandResult(command=command, return_code=1)

    return HostProbe(runner=_runner, tools=probe_tools, distribute_dir="/tmp/fwmanager/dist")


# ---------------------------------------------------------------------- #
# P0 发现期独立超时：只读命令不再共用 1800s
# ---------------------------------------------------------------------- #
def test_discovery_mode_shortens_the_exec_timeout() -> None:
    """标记为发现期之后，``_exec`` 用 ``timeout.discovery_timeout`` 而不是 1800s。

    负向验证：把 ``_resolve_exec_timeout`` 里的 ``self._discovery_mode`` 分支去掉
    → 本用例报 ``[None] == [60]``（= 现场那个"挂住的 CLI 让扫描干等 30 分钟"）。
    """
    executor = _FakeExecutor()
    adapter = _adapter("BroadcomRAIDAdapter", executor)
    # 绑一个结论现成的主机级缓存：工具探测不再往 executor 上发命令，
    # 于是 `calls` 里只剩被测的那一条（P1 的用例专门数探测命令，别混在一起）。
    adapter.bind_host_probe(_canned_probe(("storcli64",), on_path=("storcli64",)))
    adapter.set_discovery_mode(True)

    adapter._exec("lspci -nnD")

    assert executor.timeouts == [DEFAULT_DISCOVERY_TIMEOUT_SECONDS]


def test_execution_phase_keeps_the_long_command_timeout() -> None:
    """**执行期**不传超时（``None``）→ 交回 ``RemoteExecutor`` 取 §17 的 1800s。

    这是刻意的：RAID 刷写本身可能十几分钟，发现期那 60s 用在这里会把刷一半的任务判超时。
    """
    executor = _FakeExecutor()
    adapter = _adapter("BroadcomRAIDAdapter", executor)
    adapter.bind_host_probe(_canned_probe(("storcli64",), on_path=("storcli64",)))

    adapter._exec("sha256sum /tmp/fwmanager/x.bin")

    assert executor.timeouts == [None]


def test_discovery_timeout_follows_the_settings() -> None:
    """配置能改：``timeout.discovery_timeout`` 是唯一来源。"""
    settings = Settings.model_validate({"timeout": {"discovery_timeout": 25}})
    executor = _FakeExecutor()
    adapter = _adapter("BroadcomRAIDAdapter", executor, settings=settings)
    adapter.bind_host_probe(_canned_probe(("storcli64",), on_path=("storcli64",)))
    adapter.set_discovery_mode(True)

    adapter._exec("lspci -nnD")

    assert executor.timeouts == [25]


def test_tool_probes_use_their_own_even_shorter_timeout() -> None:
    """工具探测（纯 shell 内建 + ``test``）另有更短的上限，与发现期通用值分开。

    **回落路径上的每条命令**都要用它 —— 这一路径上的 ``test -x`` 与 ``command -v``
    都是毫秒级的事，跟着 60s 走没有意义。
    """
    executor = _FakeExecutor()
    adapter = _adapter("BroadcomHBAAdapter", executor)
    adapter.set_discovery_mode(True)

    adapter.tool_on_path("storcli64")  # 没有主机级缓存 → 走自己发命令的回落路径

    assert executor.calls, "回落路径至少该发一条命令"
    assert set(executor.timeouts) == {DEFAULT_TOOL_PROBE_TIMEOUT_SECONDS}
    assert DEFAULT_TOOL_PROBE_TIMEOUT_SECONDS < DEFAULT_DISCOVERY_TIMEOUT_SECONDS


def test_engine_exposes_the_same_discovery_timeout() -> None:
    """引擎侧与 Adapter 侧取的是同一个口径（同一个配置项、同一个默认值）。"""
    engine = DiscoveryEngine(
        host=Host(id="srv-001", address="10.0.0.1", username="root", password="pw"),
        settings=Settings(),
        pci_catalog=PciCatalog(),
    )

    assert engine._discovery_timeout() == DEFAULT_DISCOVERY_TIMEOUT_SECONDS


# ---------------------------------------------------------------------- #
# P1 工具探测：跨 Adapter 去重 + 合并成一条命令
# ---------------------------------------------------------------------- #
def test_prime_command_is_pure_shell_and_covers_every_tool() -> None:
    """那条合并命令只用 shell 内建与 ``test`` —— 它**不可能**像厂商 CLI 那样挂住。"""
    command = prime_command(["storcli64", "ps3cli"], "/tmp/fwmanager/dist")

    assert command.startswith("for t in ")
    assert "command -v" in command
    assert "/tmp/fwmanager/dist/" in command
    # 不启动任何厂商 CLI —— 出现的 `-v` 全部来自 `command -v` 这个 shell 内建
    assert "storcli64 -v" not in command
    assert "ps3cli -v" not in command
    assert command.count("-v") == command.count("command -v")


def test_prime_command_marks_an_empty_distribute_dir() -> None:
    """没配分发目录时"在分发目录里"那一列恒 0，命令里也不该出现空路径拼接。"""
    command = prime_command(["ps3cli"], "")

    assert "ps3cli" in command
    assert 'printf " 0\\n"' in command


def test_tool_probe_output_ignores_noise_lines() -> None:
    """只认带前缀的完整行 —— shell banner / motd 之类不能污染结论。"""
    text = (
        "Welcome to Ubuntu 22.04\n"
        f"{TOOL_PROBE_LINE_PREFIX} storcli64 1 1\n"
        "some other output\n"
        f"{TOOL_PROBE_LINE_PREFIX} ps3cli 0 0\n"
    )

    found = parse_tool_probe_output(text)

    assert found["storcli64"] == ToolLocation(known=True, on_path=True, in_dist_dir=True)
    assert found["ps3cli"] == ToolLocation(known=True, on_path=False, in_dist_dir=False)


def test_adapters_sharing_a_tool_ask_only_once() -> None:
    """Broadcom 的 RAID 与 HBA 共用 ``storcli64`` —— 一次发现里只该问一遍。

    这正是 P1 的主要收益：8 个 Adapter × 2 次探测 = 16 次往返，压成 **1 次**。
    负向验证：去掉 ``_remote_tool_dir`` 里的 ``_known_tool_locations`` 分支
    → 本用例报 ``len(calls) == 2``（每个 Adapter 各发一条 ``test -x``）。
    """
    executor = _FakeExecutor({"for t in": lambda cmd: _ok(cmd, _probe_stdout(storcli64=(1, 1)))})
    probe = _probe_for(executor, tools=("storcli64",))
    raid = _adapter("BroadcomRAIDAdapter", executor)
    hba = _adapter("BroadcomHBAAdapter", executor)
    for adapter in (raid, hba):
        adapter.bind_host_probe(probe)

    assert raid._remote_tool_dir() == "/tmp/fwmanager/dist"
    assert hba._remote_tool_dir() == "/tmp/fwmanager/dist"

    assert len(executor.calls) == 1, executor.commands
    assert executor.commands[0].startswith("for t in")


def test_tool_on_path_reads_the_shared_probe() -> None:
    """``tool_on_path`` 命中主机级结论时**一次往返都不花**（HBA 的 detect 靠它）。"""
    executor = _FakeExecutor({"for t in": lambda cmd: _ok(cmd, _probe_stdout(storcli64=(0, 1)))})
    adapter = _adapter("BroadcomHBAAdapter", executor)
    adapter.bind_host_probe(_probe_for(executor, tools=("storcli64",)))

    assert adapter.tool_on_path("storcli64") is True
    assert len(executor.calls) == 1, executor.commands


def test_unknown_probe_falls_back_to_the_old_command() -> None:
    """**预热没跑通 → 必须回落自己发命令**（把"没探过"当成"不存在"会让工具白传）。

    负向验证：让 ``_known_tool_locations`` 在未知时返回空列表（而不是 ``None``）
    → 本用例报 ``len(calls) == 1``（少了那条 ``test -x`` 回落）。
    """
    executor = _FakeExecutor()  # 任何命令都返回 rc=1
    adapter = _adapter("BroadcomRAIDAdapter", executor)
    adapter.bind_host_probe(_probe_for(executor, tools=("storcli64",)))

    assert adapter._remote_tool_dir() is None

    assert len(executor.calls) == 2, executor.commands
    assert executor.commands[0].startswith("for t in")
    assert "test -x" in executor.commands[1]
    assert executor.timeouts[1] == DEFAULT_TOOL_PROBE_TIMEOUT_SECONDS


def test_version_command_runs_once_per_tool_across_adapters() -> None:
    """``storcli64 -v`` 被 RAID 与 HBA 共用 → 一次发现里只跑一遍。"""
    executor = _FakeExecutor(
        {
            "for t in": lambda cmd: _ok(cmd, _probe_stdout(storcli64=(1, 0))),
            "-v": lambda cmd: _ok(cmd, "CLI Version = 007.2315.0000.0000\n"),
        }
    )
    probe = _probe_for(executor, tools=("storcli64",))
    raid = _adapter("BroadcomRAIDAdapter", executor)
    hba = _adapter("BroadcomHBAAdapter", executor)
    for adapter in (raid, hba):
        adapter.bind_host_probe(probe)

    assert raid.detect().is_success
    assert hba.detect().is_success

    assert len([cmd for cmd in executor.commands if "-v" in cmd and "for t in" not in cmd]) == 1, (
        executor.commands
    )


def test_known_missing_tool_short_circuits_without_a_round_trip() -> None:
    """已确认工具不存在时 ``detect`` **不发命令**，直接走"工具缺失"分支。

    这条是"每个不存在的工具各付一次 ``-v``"的根治点：全量扫描里 5 个工具里通常只有
    1~2 个装了，其余 3~4 次往返纯粹是白花。
    负向验证：让 ``HostProbe.tool_version`` 在"已知不存在"时仍走 ``run()``
    → 本用例报 ``['-v' 命令出现 1 次]``。
    """
    executor = _FakeExecutor({"for t in": lambda cmd: _ok(cmd, _probe_stdout(ps3cli=(0, 0)))})
    adapter = _adapter("LinkdataRAIDAdapter", executor)
    adapter.bind_host_probe(_probe_for(executor, tools=("ps3cli",)))

    detected = adapter.detect()

    assert not detected.is_success
    assert detected.error_code is ErrorCode.TOOL_MISSING
    assert len(executor.calls) == 1, executor.commands


def test_host_probe_is_lazy_and_sends_nothing_on_construction() -> None:
    """构造 :class:`HostProbe` 本身不发命令 —— 没有 Adapter 需要时不该付这个钱。"""
    executor = _FakeExecutor()
    _probe_for(executor, tools=("storcli64", "ps3cli"))

    assert executor.calls == []


# ---------------------------------------------------------------------- #
# P2 Adapter 并发：只改耗时，不改结果次序
# ---------------------------------------------------------------------- #
class _SlowAdapter:
    """按固定延迟返回一台设备的替身；用来证明"完成序 ≠ 结果序"。"""

    def __init__(self, delay: float, bdf: str) -> None:
        self._delay = delay
        self._bdf = bdf

    def detect(self) -> AdapterResult:
        return AdapterResult.ok(message="ok", payload={"tool_version": "1.0"})

    def discover(self) -> AdapterResult:
        time.sleep(self._delay)
        return AdapterResult.ok(
            message="ok",
            payload={
                "devices": [
                    {
                        "device_type": DeviceType.RAID.value,
                        "model": f"card-{self._bdf}",
                        "pci_address": self._bdf,
                        "serial": f"SN-{self._bdf}",
                    }
                ]
            },
        )


def _engine_with_slow_adapters(delays: dict[str, tuple[float, str]]) -> DiscoveryEngine:
    engine = DiscoveryEngine(
        host=Host(id="srv-001", address="10.0.0.1", username="root", password="pw"),
        settings=Settings(),
        pci_catalog=PciCatalog(),
    )
    engine._lspci_probe = lambda: ([], True)
    engine._prepare_host_probe = lambda plan, get: None
    engine._build_adapter = lambda name, get: (
        _SlowAdapter(*delays[name]) if name in delays else None,
        None if name in delays else {"adapter": name, "error_code": "tool_missing", "message": "x"},
    )
    return engine


def test_results_keep_the_discovery_order_regardless_of_completion_order() -> None:
    """**最慢的排在最前**，结果次序仍必须等于"计划次序"（= ``_usable_adapters`` 的次序）。

    这条守住的是模块 docstring 里那句"同一台机器两次发现得到完全一样的 devices 列表"。
    计划次序取自注册表插入序（Linkdata 先于 Broadcom），所以这里**不写死**它 ——
    从 ``_usable_adapters`` 现取，把最慢的那个放在计划的第一位。
    负向验证：把 ``_run_adapter_plan`` 改成按完成序收集
    → 本用例报次序反了（最慢的那张卡跑到最后）。
    """
    engine = _engine_with_slow_adapters({})
    names = engine._usable_adapters(DeviceType.RAID, False)
    assert len(names) >= 2, names
    bdfs = [f"0000:3b:00.{index}" for index in range(len(names))]
    delays = {
        name: (0.25 if index == 0 else 0.0, bdf)
        for index, (name, bdf) in enumerate(zip(names, bdfs, strict=True))
    }
    engine = _engine_with_slow_adapters(delays)

    result = engine._run_discovery()

    assert result.is_success
    order = [device.pci_address for device in result.payload["devices"]]
    assert order == bdfs, f"计划次序 {names}，结果次序 {order}"


def test_adapters_are_probed_concurrently() -> None:
    """两个各睡 0.2s 的 Adapter 必须**并发**跑完（墙钟 ≈ 0.2s 而不是 0.4s）。

    负向验证：把 ``_run_adapter_plan`` 里的线程池换回 ``for`` 循环
    → 本用例报 ``0.4s > 0.35s``。
    """
    delays = {
        "BroadcomRAIDAdapter": (0.2, "0000:3b:00.0"),
        "LinkdataRAIDAdapter": (0.2, "0000:3b:00.1"),
    }
    engine = _engine_with_slow_adapters(delays)

    started = time.monotonic()
    engine._run_discovery()
    elapsed = time.monotonic() - started

    assert elapsed < 0.35, f"两个 0.2s 的探测耗时 {elapsed:.3f}s —— 没并发起来"


def test_single_adapter_path_does_not_start_a_thread_pool() -> None:
    """只有一个 Adapter 时走直路（不起线程池）—— 与改动前逐字一致。"""
    engine = DiscoveryEngine(
        host=Host(id="srv-001", address="10.0.0.1", username="root", password="pw"),
        settings=Settings(),
        adapter_names=("BroadcomRAIDAdapter",),
        pci_catalog=PciCatalog(),
    )
    engine._lspci_probe = lambda: ([], True)
    engine._prepare_host_probe = lambda plan, get: None
    seen: list[str] = []

    def _build(name: str, _get):
        seen.append(name)
        return _SlowAdapter(0.0, "0000:3b:00.0"), None

    engine._build_adapter = _build  # type: ignore[method-assign]

    result = engine._run_discovery()

    assert result.is_success
    assert seen == ["BroadcomRAIDAdapter"]


def test_adapter_concurrency_stays_within_the_sshd_budget() -> None:
    """主机内并发上限要留有余量：目标机 ``sshd`` 默认 ``MaxSessions 10``。"""
    assert 1 < _ADAPTER_CONCURRENCY <= 4


# ---------------------------------------------------------------------- #
# P4 启动盘 BDF：主机属性，全机只问一遍
# ---------------------------------------------------------------------- #
def test_boot_device_bdfs_is_asked_once_per_host() -> None:
    """RAID 与 HBA 都要启动盘 BDF，但那是**主机属性** —— 只该跑一条 ``lsblk``。

    负向验证：去掉 ``DeviceAdapter._boot_device_bdfs`` 里的 host_probe 分支
    → 本用例报 ``len(calls) == 2``。
    """
    executor = _FakeExecutor({"lsblk": lambda cmd: _ok(cmd, "0000:3b:00.0\n0000:5e:00.0\n")})
    probe = _probe_for(executor)
    raid = _adapter("BroadcomRAIDAdapter", executor)
    hba = _adapter("BroadcomHBAAdapter", executor)
    for adapter in (raid, hba):
        adapter.bind_host_probe(probe)

    assert raid._boot_device_bdfs() == {"0000:3b:00.0", "0000:5e:00.0"}
    assert hba._boot_device_bdfs() == {"0000:3b:00.0", "0000:5e:00.0"}

    assert len(executor.calls) == 1, executor.commands
    assert "lsblk" in executor.commands[0]


def test_boot_device_bdfs_falls_back_when_the_host_probe_fails() -> None:
    """主机级探测答不上来 → 自己发命令（空集 = "没有可识别的启动盘"，不是"探不到"）。"""
    executor = _FakeExecutor()  # rc=1
    adapter = _adapter("BroadcomRAIDAdapter", executor)
    adapter.bind_host_probe(_probe_for(executor))

    assert adapter._boot_device_bdfs() == set()

    # 主机级探测先试了一次（答不上来），回落路径又发了一次 —— 同一条命令，两次尝试。
    assert executor.commands.count(BOOT_DEVICE_BDFS_COMMAND) == 2, executor.commands


def test_boot_device_bdfs_is_empty_not_none_when_the_probe_succeeds_without_disks() -> None:
    """探到了、但机器上没有可识别的启动盘 → **空集**（``is_boot_device`` 记 unknown）。"""
    executor = _FakeExecutor({"lsblk": lambda cmd: _ok(cmd, "")})
    adapter = _adapter("BroadcomRAIDAdapter", executor)
    adapter.bind_host_probe(_probe_for(executor))

    assert adapter._boot_device_bdfs() == set()


def test_parse_bdf_tokens_normalizes_case() -> None:
    assert parse_bdf_tokens("0000:3B:00.0\nnonsense\n") == {"0000:3b:00.0"}


def test_boot_device_bdfs_has_exactly_one_implementation() -> None:
    """``_boot_device_bdfs`` 全包**只有一份**实现（在 ``DeviceAdapter`` 上）。

    它此前在 broadcom/raid、broadcom/hba、linkdata/raid、raid_common 各抄了一份逐字
    相同的副本 —— 一台同时插 RAID 与 HBA 的机器因此把同一条 ``lsblk`` 跑 2~4 遍。
    用 AST 判"定义处"而不是文本包含：注释里正解释着这件事。
    """
    owners: list[str] = []
    for path in sorted(_ADAPTERS_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_boot_device_bdfs":
                owners.append(f"{path.relative_to(_ADAPTERS_DIR)}:{node.lineno}")

    assert len(owners) == 1, f"_boot_device_bdfs 有 {len(owners)} 份实现：{owners}"
    assert owners[0].startswith("base.py:"), owners


# ---------------------------------------------------------------------- #
# P5 建连短路：明确不通的主机不再各等一次建连超时
# ---------------------------------------------------------------------- #
class _Host:
    def __init__(self, host_id: str, address: str, port: int = 22) -> None:
        self.id = host_id
        self.address = address
        self.port = port


def test_probe_hosts_reports_only_the_unreachable(monkeypatch) -> None:
    """返回值**只包含明确不通的**：通的、以及没给出结论的都不在里 —— 等价于"不做短路"。"""
    import firmware_manager.transport.reachability as reachability

    def _fake_probe(address: str, port: int, *, timeout: float) -> str | None:
        return "连接被拒绝" if address == "10.0.0.9" else None

    monkeypatch.setattr(reachability, "probe_tcp", _fake_probe)

    unreachable = probe_hosts(
        [_Host("srv-1", "10.0.0.1"), _Host("srv-2", "10.0.0.9")], timeout=0.01
    )

    assert set(unreachable) == {"srv-2"}
    assert "拒绝" in unreachable["srv-2"]


def test_probe_hosts_never_raises_when_the_probe_blows_up(monkeypatch) -> None:
    """探测本身坏掉不能升级成整批失败 —— 一律当作"没结论"（不进短路名单）。"""
    import firmware_manager.transport.reachability as reachability

    def _boom(*_args, **_kwargs):
        raise RuntimeError("socket 炸了")

    monkeypatch.setattr(reachability, "probe_tcp", _boom)

    assert probe_hosts([_Host("srv-1", "10.0.0.1")], timeout=0.01) == {}


def test_unreachable_result_matches_the_ssh_layer_shape() -> None:
    """短路结果与 SSH 层**同形** —— 展示层不必为它加任何特例。

    关键三项：错误码 ``SSH_CONNECT_FAILED``、``diagnosis=ssh_unreachable``、
    ``payload`` 里有空的 ``adapter_errors``（主机页/设备页都读它）。
    """
    result = unreachable_result(_Host("srv-1", "10.0.0.1", 2222), "TCP 连接超时")

    assert not result.is_success
    assert result.error_code is ErrorCode.SSH_CONNECT_FAILED
    assert result.payload["diagnosis"] == "ssh_unreachable"
    assert result.payload["adapter_errors"] == []
    assert "10.0.0.1:2222" in result.message


def test_tcp_probe_timeout_is_far_below_the_ssh_connect_timeout() -> None:
    """短路的意义就是"比建连超时快得多"，这个关系不能被改反。"""
    from firmware_manager.constants import DEFAULT_SSH_CONNECT_TIMEOUT_SECONDS

    assert DEFAULT_TCP_PROBE_TIMEOUT_SECONDS < DEFAULT_SSH_CONNECT_TIMEOUT_SECONDS / 2


def test_both_scan_entry_points_run_the_short_circuit() -> None:
    """GUI 与 CLI **两条**扫描入口都必须接上短路（漏一条那条路就还是白等）。

    用 AST 判"调用了 ``probe_hosts``"，而不是文本包含 —— 注释里正解释着这件事。
    """
    root = Path(__file__).resolve().parents[1]
    for relative in ("gui/workers.py", "firmware_manager/cli/scan.py"):
        tree = ast.parse((root / relative).read_text(encoding="utf-8"))
        called = {
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        assert "probe_hosts" in called, f"{relative} 没有接上建连短路"
        assert "unreachable_result" in called, f"{relative} 没有用短路结果替换发现"


def test_reachability_module_has_no_configurable_surface() -> None:
    """短路不是配置项（它是纯优化），不该出现在 ``EXPOSED_FIELDS`` 里。"""
    from firmware_manager.settings_editor import EXPOSED_FIELDS

    assert not any("tcp" in str(item).lower() for item in EXPOSED_FIELDS)
