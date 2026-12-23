"""``submit()`` 必须**瞬时返回**，不得等后台 flash 结束（现场 JOB-20260930T004821）。

现场症状（用户原话）：**"任务执行状态：刷写中；但命令与输出以及日志中状态仍是刷写前校验"**。
翻 ``config/workspace/logs/JOB-20260930T004821-GERRY-PC-001`` 逐条证实：

* ``srv-003`` 的 TASK-001 在 ``00:51:22.614`` 就转到 ``UPGRADING``（界面「刷写中」）；
* 第一条 ``upgrade`` 阶段的远端记录（``host.log``）却到 ``00:54:02.398`` 才出现；
* 中间 **2 分 40 秒**里 ``upgrade.log`` 文件**根本不存在**，
  「命令与输出 / 日志」一直停在 ``PRE_FLASH``（「刷写前校验」）；
* TASK-002 同病：``00:48:28.434`` → ``00:51:14.067``，2 分 46 秒。

根因：``RemoteExecutor.submit()`` 用 ``self.run(wrapper)`` 下发 nohup 包裹命令，而
``run`` 的 ``stdout.read()`` 要等到 **EOF** 才返回 —— ``nohup`` 只保证进程不随会话结束
而死，**不保证** SSH 通道立刻可关闭，于是 EOF 要等后台命令自己跑完。本机对 srv-003
实测：内层 ``sleep 15`` 让提交也等满 15.22s（``setsid`` + ``</dev/null`` 都救不了 ——
阻塞在 sshd 的会话回收，不在 fd 继承）。

修法：新增 :meth:`RemoteExecutor.run_detached` —— 读到包裹脚本的回执
:data:`~firmware_manager.transport.executor.SUBMIT_SENTINEL` 就收手并关掉通道
（随之而来的 SIGHUP 由包裹命令里的 ``nohup`` 兜住，实测后台任务照常跑完并写出 ``.rc``）。

本文件的夹具刻意模拟"后台命令**永不结束**"：谁去整段读 stdout，谁就会被记一笔。
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from firmware_manager.config import Settings
from firmware_manager.core.models.remote_event import RemoteRecordKind
from firmware_manager.transport import executor as executor_module
from firmware_manager.transport.executor import SUBMIT_SENTINEL, RemoteExecutor

pytestmark = pytest.mark.failure_scenario


class _NeverEndingChannel:
    """后台任务**永不结束**的通道：只吐哨兵，之后既不 EOF 也不给退出码。"""

    def __init__(self, text: str) -> None:
        self._buffer = text.encode()
        self.closed = False
        self.eof_read = False

    def recv_ready(self) -> bool:
        return bool(self._buffer)

    def recv(self, size: int) -> bytes:
        chunk, self._buffer = self._buffer[:size], self._buffer[size:]
        return chunk

    def exit_status_ready(self) -> bool:
        # 后台 flash 还在跑 —— 真实情况下这里恒为 False，直到它结束。
        return False

    def recv_exit_status(self) -> int:
        return 0

    def close(self) -> None:
        self.closed = True


class _NeverEndingStream:
    """``read()`` 的语义 = "等 stdout EOF" = "等后台 flash 跑完"。"""

    def __init__(self, text: str) -> None:
        self.channel = _NeverEndingChannel(text)

    def read(self) -> bytes:
        # 真实情况下这里会挂满整个刷写时长（实测 15s 的 sleep → 15.22s）。
        # 夹具里直接抛 TimeoutError：既表达"等不到 EOF"，又不让用例真挂住。
        self.channel.eof_read = True
        raise TimeoutError("stdout.read() 等到了后台命令结束才拿到 EOF")


class _FakeClient:
    """只有一条命令（nohup 包裹）；回执立刻给，但通道**永不 EOF**。"""

    def __init__(self) -> None:
        self.commands: list[str] = []
        self.last_stream: _NeverEndingStream | None = None

    def exec_command(self, command: str, *, timeout: float | None = None) -> Any:
        self.commands.append(command)
        stream = _NeverEndingStream(f"{SUBMIT_SENTINEL}\n")
        self.last_stream = stream
        return None, stream, _NeverEndingStream("")


class _FakeSSH:
    #: 与真实 SSHManager 同形：RemoteExecutor 要按连接串行，替身必须提供命令锁。
    command_lock = threading.RLock()

    def __init__(self, client: _FakeClient) -> None:
        self._client = client

    def client(self) -> _FakeClient:
        return self._client

    def privilege_prefix(self) -> str:
        return ""


@pytest.fixture
def executor_and_records(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[RemoteExecutor, list[Any], _FakeClient]:
    monkeypatch.setattr(executor_module.time, "sleep", lambda *_a, **_k: None)  # 免真等
    client = _FakeClient()
    records: list[Any] = []
    ex = RemoteExecutor(_FakeSSH(client), Settings(), on_command=records.append)
    return ex, records, client


_FLASH = "ps3cli /c0 download file=/tmp/fw.bin ResetNow"


def test_submit_returns_without_waiting_for_the_background_command(
    executor_and_records: tuple[RemoteExecutor, list[Any], _FakeClient],
) -> None:
    """提交**不等**后台 flash 结束：不得整段读 stdout，且必须立刻关掉通道。

    这一条就是现场那条时间线的复现 —— 修之前 ``submit()`` 会一直等到 flash 跑完，
    于是「刷写固件」这条记录被推迟整个刷写时长（TASK-001 是 2 分 40 秒）。
    """
    ex, _records, client = executor_and_records
    pending = ex.submit(_FLASH, job_id="J", task_id="T", remote_dir="/tmp/x")

    stream = client.last_stream
    assert stream is not None
    assert stream.channel.eof_read is False, (
        "submit() 整段读了 stdout —— 它会等满整个刷写时长，"
        "界面因此出现「状态刷写中、日志仍是刷写前校验」"
    )
    assert stream.channel.closed is True, "提交完必须立刻关通道，否则 SSH 会话一直挂着"
    assert pending.submitted_command == _FLASH


def test_submit_record_is_visible_before_the_flash_finishes(
    executor_and_records: tuple[RemoteExecutor, list[Any], _FakeClient],
) -> None:
    """``submit()`` 一返回，``SUBMIT`` 记录就必须已经在观察点手里。

    它是「刷写固件」在界面上的落点：状态转到 ``UPGRADING`` 之后第一条日志就该是它，
    而不是等 flash 跑完才补一条。**这里刻意不调 ``poll_until_done``** ——
    要的正是"刷写还在进行中"的那一刻。
    """
    ex, records, _client = executor_and_records
    ex.submit(_FLASH, job_id="J", task_id="T", remote_dir="/tmp/x")

    assert [r.kind for r in records] == [RemoteRecordKind.SUBMIT], records
    assert "download file=" in (records[0].command or "")


def test_wrapper_echoes_the_same_sentinel_the_client_waits_for(
    executor_and_records: tuple[RemoteExecutor, list[Any], _FakeClient],
) -> None:
    """包裹命令的回执与客户端等的哨兵必须是**同一个常量**。

    两处各写一份字面量就会静默退化：客户端等 ``fwmanager-submitted``、包裹却 echo
    ``submitted`` → 永远等不到哨兵 → 又回到"等 EOF"的老路，而且更难查。
    """
    ex, _records, client = executor_and_records
    ex.submit(_FLASH, job_id="J", task_id="T", remote_dir="/tmp/x")

    assert client.commands, client.commands
    wrapper = client.commands[-1]
    assert f"echo {SUBMIT_SENTINEL}" in wrapper, wrapper
    assert "nohup" in wrapper, wrapper


def test_submit_feeds_confirm_input_into_the_command_stdin(
    executor_and_records: tuple[RemoteExecutor, list[Any], _FakeClient],
) -> None:
    """交互确认型工具（shcacli）：stdin 应答以 ``printf … | (cmd)`` 注入。

    nohup 后台起的进程 stdin 立即 EOF → 工具读不到确认就以 "Aborted by user"
    （码 -221825）退出。配置表禁 shell 元字符（``|``/``<``/``>``），应答只能在
    submit 里喂入。命令必须用 `( … )` 子 shell 包住 —— 否则 ``printf | cd … && shcacli``
    的 ``|`` 会绑到 ``cd``，真正提问的 shcacli 仍读不到。
    """
    ex, _records, client = executor_and_records
    ex.submit(_FLASH, job_id="J", task_id="T", remote_dir="/tmp/x", stdin="y\n")

    wrapper = client.commands[-1]
    assert "printf %s" in wrapper, wrapper
    assert "| (ps3cli /c0 download file=/tmp/fw.bin ResetNow)" in wrapper, wrapper


def test_submit_without_stdin_leaves_the_command_untouched(
    executor_and_records: tuple[RemoteExecutor, list[Any], _FakeClient],
) -> None:
    """不需确认的厂商（默认）：不得注入任何 stdin 管道，下发命令一字不改。"""
    ex, _records, client = executor_and_records
    ex.submit(_FLASH, job_id="J", task_id="T", remote_dir="/tmp/x")

    assert "printf" not in client.commands[-1], client.commands[-1]


class _NoAckChannel:
    """远端**没有**回执：包裹命令压根没起来（sudo 要密码 / 磁盘满 / shell 被拒）。

    与 :class:`_NeverEndingChannel` 的差别：那边"吐了哨兵但永不 EOF"（后台在跑），
    这边"连哨兵都没有、命令直接结束" —— 正是 2026-09-30 体检里被吞掉的那种失败。
    """

    def __init__(self) -> None:
        self.closed = False

    def recv_ready(self) -> bool:
        return False

    def recv(self, size: int) -> bytes:
        return b""

    def exit_status_ready(self) -> bool:
        return True

    def recv_exit_status(self) -> int:
        return 0

    def close(self) -> None:
        self.closed = True


class _NoAckStream:
    def __init__(self) -> None:
        self.channel = _NoAckChannel()


class _NoAckClient(_FakeClient):
    def exec_command(self, command: str, *, timeout: float | None = None) -> Any:
        self.commands.append(command)
        self.last_stream = _NoAckStream()  # type: ignore[assignment]
        return None, self.last_stream, _NoAckStream()


def test_submit_fails_loudly_when_the_remote_never_acknowledges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """下发没拿到回执 → **必须立刻报错**，不许记成"已下发"。

    2026-09-30 体检发现：``submit()`` 原先丢弃 ``run_detached`` 的返回值，
    于是"包裹命令根本没起来"也被记成 SUBMIT 成功，调用方拿着句柄去等 ``.rc`` ——
    而 ``.rc`` 永远不会出现，空转满 ``command_timeout``（默认 1800s）后才报
    ``COMMAND_TIMEOUT``。真因被埋掉不说，还白等半小时。
    """
    monkeypatch.setattr(executor_module.time, "sleep", lambda *_a, **_k: None)
    records: list[Any] = []
    ex = RemoteExecutor(_FakeSSH(_NoAckClient()), Settings(), on_command=records.append)

    with pytest.raises(RuntimeError, match="没有回执"):
        ex.submit(_FLASH, job_id="J", task_id="T", remote_dir="/tmp/x")

    # 记录里也不许出现"成功下发"的假象 —— 必须带失败标记，方便事后查日志。
    assert records, "下发失败也要留一条记录，否则现场只能看到「它没跑」却不知道为什么"
    assert any(dict(r.meta or {}).get("submit_failed") for r in records), records


def test_run_closes_its_channel_even_when_the_command_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run()`` 超时后必须关掉通道 —— 否则长 Job 会累计挂死 SSH 会话。

    sshd 默认 ``MaxSessions 10``：超时路径下远端进程还在跑、EOF 永不来到，
    不关的话这条 channel 一直挂在连接上，累计 10 次之后 ``exec_command`` 直接阻塞。
    而 ``poll`` / ``tail`` 每 5s 一次全走 :meth:`run`，长 Job 最易撞上。
    """

    captured: dict[str, Any] = {}

    class _TimeoutStream:
        def __init__(self, slot: str) -> None:
            self.channel = _NoAckChannel()
            captured[slot] = self.channel

        def read(self) -> bytes:
            raise TimeoutError("等不到 EOF")

    class _TimeoutClient:
        def exec_command(self, command: str, *, timeout: float | None = None) -> Any:
            return None, _TimeoutStream("stdout"), _TimeoutStream("stderr")

    ex = RemoteExecutor(_FakeSSH(_TimeoutClient()), Settings(), on_command=lambda _r: None)
    result = ex.run("lspci", timeout=5)

    assert result.timed_out is True
    assert result.error_code is not None
    assert captured["stdout"].closed is True, "超时路径没关通道：长 Job 会累计挂死 SSH 会话"
