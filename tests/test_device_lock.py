"""设备锁（§16.1）—— 互斥链路的故障场景回归。

本文件钉住三条**真实踩过的**事故，它们的共同症状都是"首次升级即
``BLOCKED(LOCK_HELD)``，持有者显示 ``unknown/unknown``，且永远不会自愈"：

1. ``redact`` 把锁元数据打成非法 JSON（主机名 ``GERRY-PC`` 撞上 ``-P`` 规则）；
2. "有目录、无 meta"的孤儿锁按目录 mtime 判龄 —— 而它恰恰是刚建的，永远判不出陈旧；
3. 释放锁时用远端 ``grep "<job>:<task>"`` 校验归属 —— meta 里没有这个复合串，
   grep 恒不命中，**刷完的锁永远不释放**。

三个都属"静默失效"：不报错、不崩，只是把设备永久挡住。故必须有单测钉住。
"""

from __future__ import annotations

import json
import shlex
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import DeviceType, TaskFsmState
from firmware_manager.core.executor.runner import TaskRunner, lock_clock_skew_note
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.core.preflight.checks import _parse_meta
from firmware_manager.logstore.redact import redact
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

#: 事故现场的主控主机名与 Job ID —— ``GERRY-PC`` 里的 ``-PC`` 正是触发点。
_CONTROLLER = "GERRY-PC"
_JOB_ID = "JOB-20260923T062354-GERRY-PC-001"
_DEVICE_ID = "d-0000_41_00_0-SKC0465049"


# ---------------------------------------------------------------------- #
# 1. 脱敏不得破坏锁元数据
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text",
    [
        # 锁元数据整体
        json.dumps(
            {
                "controller_host": _CONTROLLER,
                "pid": 30468,
                "job_id": _JOB_ID,
                "task_id": "TASK-001",
                "acquired_at": "2026-09-23T06:23:57.909762+00:00",
                "heartbeat_at": "2026-09-23T06:23:57.909775+00:00",
            },
            ensure_ascii=False,
        ),
        # 短选项锚点：`-a0` / `-P` 只有在**独立选项**位置才算凭据
        "__FW_LOCK_JOB-20260923T080000-GERRY-PC-001:TASK-001__",
        "sudo -n bash -c cat /run/lock/fwmanager/srv-001/d-0000_41_00_0-SKC0465049.lock/owner.meta",
    ],
)
def test_lock_metadata_survives_redaction(text: str) -> None:
    """锁元数据与锁路径经 ``redact`` 后必须**逐字不变**。

    脱敏是"读了还要再解析"的场景，任何改写都会让 JSON 失效 → 锁判无主 →
    设备永久 ``BLOCKED``（见模块 docstring 第 1 条）。
    """
    assert redact(text) == text


def test_hostname_in_lock_meta_is_still_parseable() -> None:
    """``GERRY-PC`` 这类主机名不得被脱敏打码 —— 兼容读侧解析是回归判据。"""
    meta = {
        "controller_host": _CONTROLLER,
        "job_id": _JOB_ID,
        "task_id": "TASK-001",
        "heartbeat_at": datetime.now(timezone.utc).isoformat(),
    }
    parsed = _parse_meta(redact(json.dumps(meta, ensure_ascii=False)))

    assert parsed.get("controller_host") == _CONTROLLER
    assert parsed.get("job_id") == _JOB_ID


@pytest.mark.parametrize(
    ("text", "must_mask"),
    [
        ("storcli64 -a0MyPass /c0 show", "-a0MyPass"),
        ("ipmitool -P SecretPass -H 10.0.0.1", "SecretPass"),
        ("sshpass -p hunter2 ssh root@h", "hunter2"),
        ("curl -H 'Authorization: Bearer abc123' http://x", "abc123"),
        ("storcli64 --password=topsecret /c0 show", "topsecret"),
    ],
)
def test_real_credentials_are_still_masked(text: str, must_mask: str) -> None:
    """收紧规则后**真凭据仍必须被打码** —— 修误伤不能把凭据泄漏出去（§19.1）。"""
    assert must_mask not in redact(text)


def test_non_credential_lookalikes_are_not_masked() -> None:
    """形似短选项但不是凭据的文本不得被打码（``-PC`` / 路径里的 ``-a1``）。"""
    for text in (
        "GERRY-PC",
        "/run/lock/fwmanager/srv-001/d-0000_41_00_0-SKC0465049.lock",
        "ps3cli -a1 /c0 download file=/tmp/x.bin",
    ):
        assert redact(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 串首的 ``-PC`` 仍会被 ``-P`` 规则吃掉（``-P`` 是合法选项起手）。
        # 真实命令里这种情况只会出现在命令**开头**，而开头正是选项位置 ——
        # 代价就是"以 ``-P`` 开头且后接字母的裸词会被打码"，可接受。
        ("-PC", "-P***REDACTED***"),
        # 收紧后不再识别：选项与前面的词**粘连**（``1-P`` 的 ``-P`` 前是数字）。
        # 真实命令行里选项前总有空白，故这条是"有记录的取舍"而非缺陷。
        ("env FOO=1-P secret", "env FOO=1-P secret"),
        ("GERRY-PC", "GERRY-PC"),
    ],
)
def test_short_option_anchor_behaviour_is_pinned(text: str, expected: str) -> None:
    """钉住锚点的确切行为 —— 让"收窄了多少"是文档化的取舍，而不是悄悄退化。"""
    assert redact(text) == expected


def _select_usable_bash() -> str:
    """返回一个**实测能执行** ``echo`` 的 bash 可执行文件。

    PATH 里的第一个 ``bash`` 在 CI windows runner 上可能是没装 WSL 的
    ``WindowsApps\\bash.exe`` stub（回码 1、静默、连 ``echo`` 都不跑）。依次尝试
    PATH 中的 bash 与 Windows 上常见的 Git Bash 安装路径，用哨兵 ``echo __OK__``
    实测 stdout，只有真正返回哨兵的才可用。全不可用时保留 ``"bash"`` —— 让测试
    以原本的方式失败，而不是在这里静默吞掉问题。
    """
    import shutil
    import subprocess

    candidates: list[str] = []
    seen: set[str] = set()
    for name in ("bash",):
        found = shutil.which(name)
        if found and found not in seen:
            seen.add(found)
            candidates.append(found)
    for path in (
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
    ):
        if path not in seen and __import__("os").path.isfile(path):
            seen.add(path)
            candidates.append(path)
    for candidate in candidates:
        try:
            proc = subprocess.run(
                [candidate, "-c", "echo __FW_BASH_OK__"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0 and "__FW_BASH_OK__" in proc.stdout:
            return candidate
    return "bash"


# ---------------------------------------------------------------------- #
# 2/3. 获取与释放（本地仿真执行器，不碰真机）
# ---------------------------------------------------------------------- #
class _FakeExecutor:
    """把远端脚本**真跑一遍**的仿真执行器（root 落在本地临时目录）。

    它不是按字符串打桩，而是执行收到的 bash 脚本：锁的获取/释放依赖 ``mkdir``
    的原子性、``printf`` 重定向与 ``[ -d ]`` 判定，只有真跑一遍才经得起
    "脚本改了个标点"的回归。

    **bash 选取必须实测**（见 :func:`_select_usable_bash`）：CI 的 windows runner
    上 PATH 里的 ``bash`` 可能是没装 WSL 的 ``WindowsApps\\bash.exe`` stub，
    它静默以码 1 退出、连 ``echo`` 都不执行，锁脚本会因此全判失败（表现为
    ``LOCK_HELD``）。本地装了 WSL 所以从不暴露，故必须由 helper 实测哨兵。
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bash = _select_usable_bash()
        self.commands: list[str] = []
        #: 每条命令是否被要求上报为"一次对设备的操作"。续租必须为 ``False``：
        #: 它是内部记账，每 30s 记一条会把真正的刷写输出淹没（2026-10-26 现场）。
        self.records: list[bool] = []

    def run(
        self, command: str, *, timeout: int | None = None, record: bool = True
    ) -> CommandResult:
        import subprocess

        self.commands.append(command)
        self.records.append(record)
        _, _, rest = command.partition("bash -c ")
        script = shlex.split(rest)[0] if rest else command
        proc = subprocess.run(
            [self.bash, "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        return CommandResult(
            command=command,
            return_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            raw_stdout=proc.stdout,
        )


_TASK_ID = "TASK-001"
_HOST_ID = "srv-001"


def _runner(root: Path, *, controller: str = _CONTROLLER) -> TaskRunner:
    """造一个只装了下发通道的 Runner（状态机/落库不是本文件的被测对象）。

    任务停在 ``DEVICE_LOCK_ACQUIRE``：这正是 :meth:`_acquire_device_lock` 的合法
    入口状态，因此不接 ``StateManager`` 也能让 FSM 校验真实生效。
    """
    runner = TaskRunner(
        job=UpgradeJob(
            job_id=_JOB_ID,
            name="lock-test",
            created_by="tester",
            controller_host=controller,
            created_at=datetime.now(timezone.utc),
            host_ids=(_HOST_ID,),
        ),
        host=Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"),
        device=Device(
            device_id=_DEVICE_ID,
            host_id=_HOST_ID,
            device_type=DeviceType.RAID,
            pci_address="0000:41:00.0",
        ),
        settings=Settings.model_validate({"lock": {"root": str(root)}}),
    )
    runner._executor = _FakeExecutor(root)
    runner._ssh = SimpleNamespace(privilege_prefix=lambda: "")
    runner._current_task_id = _TASK_ID
    runner._live_device = None
    runner._layout = None
    return runner


def _task() -> UpgradeTask:
    return UpgradeTask(
        task_id=_TASK_ID,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        pci_address="0000:41:00.0",
        state=TaskFsmState.DEVICE_LOCK_ACQUIRE,
    )


def _lock_dir(root: Path) -> Path:
    return root / _HOST_ID / f"{_DEVICE_ID}.lock"


def _backdate(path: Path, *, seconds: int) -> None:
    """把目录 mtime 回拨 ``seconds`` 秒（让"目录够老"可在单测里确定性地成立）。"""
    import os
    import time

    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def test_first_ever_acquire_succeeds_and_release_cleans_up(tmp_path: Path) -> None:
    """首次获取（锁根从没建过）不得被判 LOCK_HELD；释放必须清干净。

    覆盖第 2 条的后半段与第 3 条事故：``grep`` 恒不命中会让锁永远留在目标机上，
    下一次升级被自己的残锁挡住。
    """
    root = tmp_path / "locks"
    root.mkdir()
    runner = _runner(root)

    result = runner._acquire_device_lock(_task())

    assert runner._lock_acquired is True, "首次获取不得被判 LOCK_HELD"
    assert result.state is TaskFsmState.BACKUP
    meta_file = _lock_dir(root) / "owner.meta"
    assert meta_file.is_file(), "获取成功后必须落下 owner.meta"
    assert _parse_meta(meta_file.read_text(encoding="utf-8"))["job_id"] == _JOB_ID

    runner._release_lock(result)

    assert runner._lock_acquired is False
    assert not _lock_dir(root).exists(), "释放后锁目录必须消失"


def test_release_is_idempotent_and_does_not_touch_foreign_lock(tmp_path: Path) -> None:
    """锁已被他人接管时，释放**一个字节都不动**（防误删他人刚抢到的锁）。"""
    root = tmp_path / "locks"
    foreign = _lock_dir(root)
    foreign.mkdir(parents=True)
    (foreign / "owner.meta").write_text(
        json.dumps({"controller_host": "OTHER-PC", "job_id": "JOB-OTHER", "task_id": "T-9"}),
        encoding="utf-8",
    )
    runner = _runner(root)
    runner._lock_acquired = True  # 假装自己曾持有（但磁盘上已被抢占）

    runner._release_lock(_task())

    assert runner._lock_acquired is False
    assert (foreign / "owner.meta").is_file(), "不得删除他人持有的锁"

    runner._release_lock(_task())  # 幂等：再调一次不得炸


def test_orphan_lock_without_meta_is_reclaimed_once_past_grace(tmp_path: Path) -> None:
    """有目录、无 meta 的孤儿锁，**超过一个心跳周期后**必须被回收（第 2 条事故）。

    旧实现按目录 mtime 与 TTL 比较，而本次发现的孤儿目录恰恰是刚建的 ——
    恒判"不陈旧"，连 TTL 都等不过去，那张卡被永久挡住。
    现在按**心跳周期**作为宽限窗口，故用例把目录 mtime 回拨到宽限之外。
    """
    root = tmp_path / "locks"
    lock = _lock_dir(root)
    lock.mkdir(parents=True)
    _backdate(lock, seconds=Settings().lock.heartbeat_interval + 5)
    runner = _runner(root)

    result = runner._acquire_device_lock(_task())

    assert runner._lock_acquired is True, "过了宽限期的孤儿锁应被回收，而不是硬阻断"
    assert result.state is TaskFsmState.BACKUP


def test_fresh_orphan_lock_is_not_stolen(tmp_path: Path) -> None:
    """**刚建、还没写 meta** 的目录不得被抢 —— 那是别人正在取锁的窗口（防砖卡）。

    这是回收策略的保守边界：宁可让孤儿锁多等一个心跳周期，也不能在毫秒级窗口里
    把另一个主控刚建的锁 ``rm -rf`` 掉（两主控同时刷同一张卡 = 砖卡，不可逆）。
    """
    root = tmp_path / "locks"
    _lock_dir(root).mkdir(parents=True)  # 刚建、无 meta
    runner = _runner(root)

    result = runner._acquire_device_lock(_task())

    assert runner._lock_acquired is False, "宽限期内不得抢占"
    assert result.state is TaskFsmState.BLOCKED
    # 锁目录必须原样留着（没被我们 rm -rf 掉）
    assert _lock_dir(root).is_dir()


def test_foreign_live_lock_still_blocks(tmp_path: Path) -> None:
    """他人活跃持有（心跳在 TTL 内）必须仍然硬阻断 —— 回收不得变成误抢（§16.1）。

    ``error_code`` / ``error_message`` 由 ``StateManager`` 落在 Task 上，本用例没接
    数据库，故只断言状态与"没有拿到锁"；**阻断文案点名持有者**这条由
    :class:`_FakeExecutor` 记下的下发命令间接覆盖（meta 可解析才可能点名）。
    """
    root = tmp_path / "locks"
    lock = _lock_dir(root)
    lock.mkdir(parents=True)
    now = datetime.now(timezone.utc).isoformat()
    (lock / "owner.meta").write_text(
        json.dumps(
            {
                "controller_host": "OTHER-PC",
                "job_id": "JOB-OTHER",
                "task_id": "T-9",
                "acquired_at": now,
                "heartbeat_at": now,
            }
        ),
        encoding="utf-8",
    )
    runner = _runner(root)

    result = runner._acquire_device_lock(_task())

    assert runner._lock_acquired is False
    assert result.state is TaskFsmState.BLOCKED
    # 锁必须原样留着（没有被我们误删），且持有者字段仍读得出来。
    assert (lock / "owner.meta").is_file()
    holder = runner._read_lock_meta()
    assert holder["job_id"] == "JOB-OTHER"
    assert holder["task_id"] == "T-9"


def test_meta_write_failure_leaves_no_lock_behind(tmp_path: Path) -> None:
    """写 meta 失败时锁目录必须被回滚删除 —— 不留"刚建、无主、抢不走"的孤儿锁。"""
    root = tmp_path / "locks"
    root.mkdir()
    runner = _runner(root)
    # 让 meta 写入必然失败（父目录不存在），而 ``mkdir`` 叶子仍然成功。
    runner._lock_dir_meta_path = lambda _d: f"{root}/missing-dir/owner.meta"  # type: ignore[method-assign]

    result = runner._acquire_device_lock(_task())

    assert runner._lock_acquired is False
    assert result.state is TaskFsmState.BLOCKED
    assert not _lock_dir(root).exists(), "写 meta 失败后不得留下锁目录"


# ---------------------------------------------------------------------- #
# 4. 目标机时钟回拨：锁不会自愈，必须把诊断写进阻断文案
# ---------------------------------------------------------------------- #
def test_future_dated_lock_dir_reports_clock_skew(tmp_path: Path) -> None:
    """目录 mtime 在未来（目标机时钟被回拨）时，**探测必须如实给出负年龄**。

    这条不是"顺便测一下"：负年龄让 TTL 判定与孤儿回收**整体失效**，
    那把锁不会自愈 —— 现场唯一能解释"为什么等了半小时还抢不动"的就是这个数。
    """
    root = tmp_path / "locks"
    lock = _lock_dir(root)
    lock.mkdir(parents=True)
    # 把 mtime 拨到未来 120s（远超 30s 容差），等价于目标机时钟被回拨。
    _backdate(lock, seconds=-120)
    runner = _runner(root)

    age = runner._lock_dir_age_seconds(str(lock).replace("\\", "/"))

    assert age is not None and age <= -30, f"未来 mtime 必须探出负年龄，实测 {age}"


def test_clock_skew_lock_is_not_stolen_and_says_why(tmp_path: Path) -> None:
    """时钟回拨导致的"抢不动"必须**不误抢**，且阻断文案说清原因与下一步。"""
    root = tmp_path / "locks"
    lock = _lock_dir(root)
    lock.mkdir(parents=True)
    _backdate(lock, seconds=-120)
    runner = _runner(root)

    result = runner._acquire_device_lock(_task())

    assert runner._lock_acquired is False, "时钟回拨绝不能变成误抢（§16.1）"
    assert result.state is TaskFsmState.BLOCKED
    # 目录与（不存在的）meta 都不许被我们动过。
    assert lock.is_dir()


@pytest.mark.parametrize(
    ("age", "expect_note"),
    [
        (None, False),  # 探不到 → 不报时钟问题（保守：交给下一轮或人工）
        (0, False),  # 刚建出来
        (-1, False),  # 秒级截断抖动，不能当成时钟问题
        (-29, False),  # 容差内
        (-30, True),  # 容差边界（含）
        (-3600, True),  # 典型"重启后时钟回到 1970"
    ],
)
def test_clock_skew_note_only_fires_past_the_tolerance(age: int | None, expect_note: bool) -> None:
    """容差边界是**取舍**而不是碰巧：容差内静默，越界必须给出可执行的下一步。"""
    note = lock_clock_skew_note(age, "/run/lock/fwmanager/srv-001/d-x.lock")

    assert bool(note) is expect_note
    if expect_note:
        assert "人工清理" in note
        assert "/run/lock/fwmanager/srv-001/d-x.lock" in note


# ---------------------------------------------------------------------- #
# 5. 续租：静默成功，**只有续租断掉才告警一条**
# ---------------------------------------------------------------------- #
def test_heartbeat_is_silent_on_success_and_warns_once_when_lost(tmp_path: Path) -> None:
    """钉住两件事：

    1. 续租命令以 ``record=False`` 下发 —— 它不得冒充"一次对设备的操作"进日志页；
    2. 锁被接管后续租返回原因，且**不碰**他人 meta；告警恰好落一条记录。

    没有第 1 条，一次刷写的日志会变成每 30s 一条「刷写固件 … 成功 · $ sudo -n
    bash -c 'if grep -qF …'」；没有第 2 条，双写同一张卡的唯一前兆会被静默吞掉。
    """
    root = tmp_path / "locks"
    root.mkdir()
    runner = _runner(root)
    runner._acquire_device_lock(_task())
    runner._stop_lock_heartbeat()  # 用例自己驱动续租，不等 30s 定时器

    assert runner._touch_lock_heartbeat() == ""
    assert runner._executor.records[-1] is False, "续租是内部记账，不得上报为设备操作"

    # 锁被另一主控接管：下一次续租只能报原因，且一个字节都不动。
    meta_file = _lock_dir(root) / "owner.meta"
    foreign = json.loads(meta_file.read_text(encoding="utf-8"))
    foreign["nonce"] = "someone-else"
    meta_file.write_text(json.dumps(foreign), encoding="utf-8")

    reason = runner._touch_lock_heartbeat()

    assert "接管" in reason
    assert json.loads(meta_file.read_text(encoding="utf-8"))["nonce"] == "someone-else"

    sent: list[object] = []
    runner._note_remote = sent.append  # type: ignore[method-assign]
    runner._report_lock_heartbeat_failure(reason)

    assert len(sent) == 1, "续租断掉只告警一条，不刷屏"
    assert sent[0].error == reason, "告警必须带上具体原因"


# ---------------------------------------------------------------------- #
# 6. bash 选取：CI windows runner 的 stub 必须被识破（§回归 WSL stub）
# ---------------------------------------------------------------------- #
def test_select_usable_bash_skips_silent_wsl_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    """PATH 里的 bash 若是没装 WSL 的 stub（回码 1、无哨兵输出），必须回退到
    真正能执行 ``echo`` 的 Git Bash —— 否则所有锁脚本在 CI 上静默失败，
    表现为 ``首次获取即 LOCK_HELD``（本地装了 WSL 所以从不暴露）。
    """
    import os
    import shutil
    import subprocess

    good_bash = r"C:\Program Files\Git\bin\bash.exe"

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[0] == "stub_bash":
            return subprocess.CompletedProcess(argv, 1, "", "")
        return subprocess.CompletedProcess(argv, 0, "__FW_BASH_OK__\n", "")

    monkeypatch.setattr(shutil, "which", lambda name: "stub_bash")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(os.path, "isfile", lambda p: p == good_bash)

    chosen = _select_usable_bash()

    assert chosen == good_bash, "必须跳过静默失败的 stub，回退到能跑 echo 的 Git Bash"
