"""崩溃恢复链路的回归测试（P0-7 接线 / P1-8·9·10·11）。

背景：RecoveryRunner 此前全仓无调用点，于是"崩溃恢复"（PRD §15.1，R4 定为 P0 正确性）
只是一份没被执行的实现；而一旦把它接进 CLI，它自己的四个缺陷就会立刻变成现场事故。
这四条各有一条测试钉住：

* P1-8 —— 锁路径三处各写各的（Layout 用常量 + 展示标签，执行期用配置 + 裸 id）；
* P1-9 —— 拿被脱敏改写过的 stdout 去解析 JSON，锁永远判"无主"；
* P1-10 —— deadline_reached 参数无人传，整体超时兜底形同虚设；
* P1-11 —— cat 的远端路径裸拼接。
"""

from __future__ import annotations

import json
import shlex
from types import SimpleNamespace

import pytest

from firmware_manager.constants import DEVICE_LOCK_ROOT
from firmware_manager.core.state.recovery import RecoveryAction, RecoveryRunner
from firmware_manager.logstore.redact import redact
from firmware_manager.paths import Layout, remote_device_lock_path


# ---------------------------------------------------------------------- #
# 测试替身：只实现被调用到的那几个方法
# ---------------------------------------------------------------------- #
class _Result:
    """RemoteExecutor.run 返回契约里被用到的字段。"""

    def __init__(self, *, stdout: str = "", raw_stdout: str | None = None, return_code: int = 0):
        self.stdout = stdout
        self.raw_stdout = raw_stdout
        self.return_code = return_code


class _Executor:
    """记录发出去的远端命令，并回一个固定结果。"""

    def __init__(self, result: _Result) -> None:
        self.result = result
        self.commands: list[str] = []

    def run(self, command: str, **_kwargs) -> _Result:
        self.commands.append(command)
        return self.result


def _runner(ctx, executor) -> RecoveryRunner:
    return RecoveryRunner(
        state=SimpleNamespace(),
        settings=ctx.settings,
        executor_factory=lambda host: executor,
    )


# ---------------------------------------------------------------------- #
# P1-8：锁路径的唯一实现 —— 锁根来自配置、目录名用裸身份键
# ---------------------------------------------------------------------- #
def test_lock_path_takes_root_from_caller(tmp_path) -> None:
    """锁根必须由调用方传入，不得回退到 DEVICE_LOCK_ROOT 常量。"""
    layout = Layout(root=tmp_path)
    path = layout.remote_lock_dir("srv001", "d-abc", lock_root="/tmp/fwlock/")

    assert path == "/tmp/fwlock/srv001/d-abc.lock"
    assert not path.startswith(DEVICE_LOCK_ROOT), "写死常量 = 读写各一个目录（P1-8）"
    assert (
        layout.remote_lock_meta("srv001", "d-abc", lock_root="/tmp/fwlock")
        == "/tmp/fwlock/srv001/d-abc.lock/owner.meta"
    )


def test_lock_path_ignores_display_labels(tmp_path) -> None:
    """展示标签只能进日志目录，**绝不能**进锁路径（执行期写的是裸 device_id）。"""
    layout = Layout(root=tmp_path)
    labelled = layout.with_device_labels(
        [
            SimpleNamespace(
                device_id="d-abc",
                model="HBA-9500-8i",
                pci_address="0000:41:00.0",
                controller_index="1",
            )
        ]
    )
    root = "/run/lock/fwmanager"

    # 反向对照：标签**确实**作用于日志目录，说明不是把标签功能整个关掉了
    assert "HBA" in str(labelled.device_dir("job-1", "srv001", "d-abc"))
    assert "HBA" not in labelled.remote_lock_dir("srv001", "d-abc", lock_root=root)
    assert labelled.remote_lock_dir("srv001", "d-abc", lock_root=root) == layout.remote_lock_dir(
        "srv001", "d-abc", lock_root=root
    )


def test_lock_path_rejects_controller_alias() -> None:
    """锁目录键同样过 assert_path_safe —— c0/c1 在这里就必须抛错（§8 R1）。"""
    with pytest.raises(ValueError):
        remote_device_lock_path("/run/lock/fwmanager", "srv001", "c0")


# ---------------------------------------------------------------------- #
# P1-9 / P1-11：读锁元数据 —— 用未脱敏原文解析 + 路径必须 quote
# ---------------------------------------------------------------------- #
def test_lock_meta_parses_from_unredacted_stdout(ctx) -> None:
    """用被脱敏改写过的 stdout 解析会直接把锁判成"无主"（P1-9）。"""
    raw = json.dumps(
        {"controller_host": "GERRY-PC", "heartbeat_at": "2020-01-01T00:00:00+00:00"},
        ensure_ascii=False,
    )
    # stdout 模拟脱敏后的形态：结构被破坏，从它解析必然失败
    executor = _Executor(_Result(stdout="{***REDACTED***}", raw_stdout=raw))

    meta = _runner(ctx, executor)._read_remote_lock_meta(
        SimpleNamespace(id="srv-a"), "/run/lock/srv-a/d-abc.lock/owner.meta"
    )

    assert meta is not None, "必须用 raw_stdout 解析（P1-9）"
    assert set(meta) == {"controller_host", "heartbeat_at"}
    # 字段值仍按写侧同口径脱敏（只脱值，不脱键名）
    assert meta["controller_host"] == redact("GERRY-PC")


def test_lock_meta_path_is_shell_quoted(ctx) -> None:
    """device_id 可能带空格 / shell 元字符，路径必须 shlex.quote（P1-11）。"""
    executor = _Executor(_Result(stdout="", raw_stdout=""))
    weird = "/run/lock/srv a/d b;rm -rf /.lock/owner.meta"

    _runner(ctx, executor)._read_remote_lock_meta(SimpleNamespace(id="srv-a"), weird)

    assert executor.commands == [f"cat {shlex.quote(weird)} 2>/dev/null"], "远端路径不得裸拼"


def test_lock_meta_returns_none_when_executor_fails(ctx) -> None:
    """连不上就"读不到锁" —— 保守判否，且不得把异常抛出去（否则整场恢复崩）。"""

    class _Broken:
        def run(self, command: str, **_kwargs):
            raise RuntimeError("connection refused")

    runner = RecoveryRunner(
        state=SimpleNamespace(), settings=ctx.settings, executor_factory=lambda host: _Broken()
    )
    assert runner._read_remote_lock_meta(SimpleNamespace(id="srv-a"), "/x/owner.meta") is None


# ---------------------------------------------------------------------- #
# P1-10：整体超时兜底真的生效
# ---------------------------------------------------------------------- #
def _two_open_tasks() -> list:
    return [
        SimpleNamespace(task_id="t1", final_state=None),
        SimpleNamespace(task_id="t2", final_state=None),
    ]


def test_scan_deadline_forces_manual_without_rediscovery(ctx) -> None:
    """预算耗尽后：不再重 Discovery（连不上的主机会把扫描拖成以小时计），但每条仍出结论。"""
    rediscovered: list[str] = []
    runner = RecoveryRunner(
        state=SimpleNamespace(),
        settings=ctx.settings,
        repo=SimpleNamespace(tasks_of_job=lambda job_id: _two_open_tasks()),
        layout=None,
        executor_factory=None,  # reclaim_stale_locks 因此直接短路（不碰远端）
        adapter_factory=lambda host, name: rediscovered.append(name),
        inventory=(),
    )

    scan = runner.scan(SimpleNamespace(job_id="job-1"), deadline_seconds=0)

    assert rediscovered == [], "超时后不得再重 Discovery（P1-10）"
    assert len(scan.plans) == 2, "超时也要为**每个** Task 出一条结论，不能少行"
    assert all(plan.action is RecoveryAction.NEED_MANUAL for plan in scan.plans)
    assert all("超时" in plan.reason for plan in scan.plans)


def test_scan_zero_budget_is_expired_even_with_a_frozen_clock(
    ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """零预算 = 没有时间可用，必须无条件判超时 —— 不能靠 ``now > deadline`` 的
    时钟比较：在粗精度单调钟上 ``deadline = now``，同一次 tick 内比较为假，
    会误走进 Discovery（2026-11-19 py3.10 CI 实测偶发红）。
    """
    from firmware_manager.core.state import recovery as recovery_mod

    monkeypatch.setattr(recovery_mod.time, "monotonic", lambda: 100.0)
    runner = RecoveryRunner(
        state=SimpleNamespace(),
        settings=ctx.settings,
        repo=SimpleNamespace(tasks_of_job=lambda job_id: _two_open_tasks()),
        layout=None,
        executor_factory=None,
        inventory=(),
    )
    rediscover_calls: list[object] = []

    def spy_rediscover(job, task):
        rediscover_calls.append(task)

    monkeypatch.setattr(runner, "_rediscover", spy_rediscover)

    scan = runner.scan(SimpleNamespace(job_id="job-1"), deadline_seconds=0)

    assert rediscover_calls == [], "零预算不得触发任何 Discovery（冻结时钟下更明显）"
    assert all(plan.action is RecoveryAction.NEED_MANUAL for plan in scan.plans)


def test_decide_reports_timeout_only_when_flagged(ctx) -> None:
    """deadline_reached 真的被判定树读到（而不是一个没人传的摆设参数）。"""
    runner = RecoveryRunner(state=SimpleNamespace(), settings=ctx.settings)
    task = SimpleNamespace(task_id="t1")

    expired = runner.decide(task, live_device=None, deadline_reached=True)
    healthy = runner.decide(task, live_device=None)

    assert "超时" in expired.reason
    assert "超时" not in healthy.reason
    assert "未能定位" in healthy.reason


# ---------------------------------------------------------------------- #
# P0-7：恢复扫描真的接进了 CLI
# ---------------------------------------------------------------------- #
def test_job_recover_is_registered_with_expected_options() -> None:
    """fwmanager job recover 必须存在 —— 核心能力接不上 CLI 就等于没有。"""
    from click.testing import CliRunner

    from firmware_manager.cli.main import cli

    result = CliRunner().invoke(cli, ["job", "recover", "--help"])

    assert result.exit_code == 0, result.output
    for option in ("--inventory", "--timeout", "--apply", "--format"):
        assert option in result.output, f"缺少 {option}"


def test_job_recover_requires_inventory() -> None:
    """Host 凭据不入库，恢复扫描必须由调用方注入清单 —— 缺了要当场报错，不许猜。"""
    from click.testing import CliRunner

    from firmware_manager.cli.main import cli

    result = CliRunner().invoke(cli, ["job", "recover", "job-x"])

    assert result.exit_code != 0
    assert "inventory" in result.output.lower()


# ---------------------------------------------------------------------- #
# 接线后才暴露的真 bug：_rediscover 曾用不存在的 API（2026-10-12）
# ---------------------------------------------------------------------- #
def _raw_device(**overrides):
    """合法设备**字典** —— Adapter 的 payload["devices"] 里装的就是字典，不是 Device 对象。"""
    from tests.conftest import make_device

    raw = make_device().model_dump(mode="json")
    raw.update(overrides)
    return raw


class _Adapter:
    """只实现 discover() 的最小 Adapter 替身。"""

    def __init__(self, result) -> None:
        self.result = result

    def discover(self):
        return self.result


def _rediscovery_runner(ctx, result, host) -> RecoveryRunner:
    return RecoveryRunner(
        state=SimpleNamespace(),
        settings=ctx.settings,
        adapter_factory=lambda _host, _name: _Adapter(result),
        inventory=(host,),
    )


def _open_task(**overrides):
    base = {
        "task_id": "t1",
        "host_id": "srv001",
        "device_id": "d-0000_3b_00_0",
        "pci_address": "0000:3b:00.0",
        "serial": None,
        "adapter": "MockAdapter",
        "final_state": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_adapter_result_ok_is_a_constructor_not_a_predicate() -> None:
    """回归钉子：_rediscover 原本用 not result.ok 判"发现成功"，而 ok 是 **classmethod**。

    绑定方法恒为真 → 失败分支永不进入；紧接着的 result.devices 又是**根本不存在的属性** →
    AttributeError。它在 P0-7 接线之前是死代码，所以这个错从没被触发过。
    """
    from firmware_manager.core.models.adapter_result import AdapterResult

    result = AdapterResult.ok(message="done")

    assert result.is_success is True
    assert bool(result.ok) is True, "result.ok 是绑定方法（classmethod），恒真"
    assert not hasattr(result, "devices"), '发现到的设备在 payload["devices"] 里，不在顶层'


def test_rediscover_reads_devices_from_payload(ctx, host) -> None:
    """happy path 必须真的能返回设备 —— 接线前这段是死代码，错得再离谱也没人知道。"""
    from firmware_manager.core.models.adapter_result import AdapterResult

    result = AdapterResult.ok(message="ok", payload={"devices": [_raw_device()]})

    device = _rediscovery_runner(ctx, result, host)._rediscover(
        SimpleNamespace(job_id="job-1"), _open_task()
    )

    assert device is not None, "接线后 happy path 必须走通（原实现必然 AttributeError）"
    assert device.device_id == "d-0000_3b_00_0"
    assert device.host_id == "srv001"


def test_rediscover_falls_back_to_pci_address_then_serial(ctx, host) -> None:
    """崩溃重启后 device_id 可能漂移，故仍按 device_id → pci_address → serial 三级兜底。"""
    from firmware_manager.core.models.adapter_result import AdapterResult

    raw = _raw_device(device_id="d-0000_41_00_0", pci_address="0000:41:00.0", serial="SN-NEW")
    runner = _rediscovery_runner(ctx, AdapterResult.ok(payload={"devices": [raw]}), host)

    by_pci = runner._rediscover(
        SimpleNamespace(job_id="j"),
        _open_task(device_id="d-stale", pci_address="0000:41:00.0"),
    )
    by_serial = runner._rediscover(
        SimpleNamespace(job_id="j"),
        _open_task(device_id="d-stale", pci_address="0000:99:00.0", serial="SN-NEW"),
    )

    # 注意断言的是"哪张卡被命中"，不是 device_id 字面量：to_devices 会**重新推导**
    # device_id（BDF + serial 后缀），不信任 Adapter payload 里的那个值 —— 这正是
    # §12 R25 要的（身份由主控推导，不由目标机自报）。
    assert by_pci is not None and by_pci.pci_address == "0000:41:00.0", "BDF 兜底失效"
    assert by_serial is not None and by_serial.serial == "SN-NEW", "serial 兜底失效"
    assert by_pci.device_id == by_serial.device_id, "两次命中的必须是同一张卡"


def test_rediscover_returns_none_on_failed_result(ctx, host) -> None:
    from firmware_manager.constants import ErrorCode
    from firmware_manager.core.models.adapter_result import AdapterResult

    result = AdapterResult.failed(ErrorCode.DEVICE_NOT_FOUND, "没发现")
    runner = _rediscovery_runner(ctx, result, host)

    assert runner._rediscover(SimpleNamespace(job_id="j"), _open_task()) is None


def test_rediscover_returns_none_without_devices_or_on_bad_identity(ctx, host) -> None:
    """空 payload 与身份非法的设备都只影响本 Task 的判定（→ NEED_MANUAL），不得抛出去。"""
    from firmware_manager.core.models.adapter_result import AdapterResult

    empty = _rediscovery_runner(ctx, AdapterResult.ok(payload={}), host)
    broken = _rediscovery_runner(
        ctx, AdapterResult.ok(payload={"devices": [{"device_id": "d-x"}]}), host
    )

    assert empty._rediscover(SimpleNamespace(job_id="j"), _open_task()) is None
    assert broken._rediscover(SimpleNamespace(job_id="j"), _open_task()) is None, (
        "缺 device_type 的身份非法数据不得抛出去"
    )


def test_scan_survives_a_rediscovery_exception(ctx, host, monkeypatch) -> None:
    """单个 Task 的重发现异常不得吞掉整场扫描（§15.1 第 3 条：逐个出结论，缺行最危险）。"""
    tasks = [_open_task(task_id="t1"), _open_task(task_id="t2")]
    runner = RecoveryRunner(
        state=SimpleNamespace(),
        settings=ctx.settings,
        repo=SimpleNamespace(tasks_of_job=lambda job_id: tasks),
        layout=None,
        executor_factory=None,
        adapter_factory=None,
        inventory=(host,),
    )

    def _boom(job, task):
        raise RuntimeError("boom")

    monkeypatch.setattr(runner, "_rediscover", _boom)

    scan = runner.scan(SimpleNamespace(job_id="job-1"))

    assert len(scan.plans) == 2, "异常也要为每个 Task 出结论，不能少行"
    assert all(plan.action is RecoveryAction.NEED_MANUAL for plan in scan.plans)
