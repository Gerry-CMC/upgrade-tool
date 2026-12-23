"""长命令（flash）执行期间的**过程输出流式展示**与**静默记账命令**（用户需求）。

钉住两件事：

1. **过程可见**：一次 ``submit`` + ``poll_until_done`` 期间，远端日志里新出现的行
   要以 ``TAIL`` 记录**增量**交给观察点（不重复、不整段重来），完成时再给一条带
   退出码的 ``POLL``。过去这段是黑盒 —— 界面上只有"已提交"和几分钟后的一条结果。
2. **不刷屏**：nohup 包裹、读 ``.rc``、``tail`` 这些**内部记账命令**不得各记一条
   ``RUN`` —— 否则每个轮询周期都会往日志页灌一条 ``if [ -f … ]`` / ``tail -n …``。

夹具只替换 SSH 通道（按命令回固定输出）与计时（免真等），``RemoteExecutor`` 的
提交-轮询、增量读取、脱敏、观察点全走真实实现。
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from firmware_manager.config import Settings
from firmware_manager.core.models.remote_event import RemoteRecordKind
from firmware_manager.transport import executor as executor_module
from firmware_manager.transport.executor import RemoteExecutor

pytestmark = pytest.mark.failure_scenario


class _FakeChannel:
    """伪 SSH 通道：**两种读法都要支持**。

    * :meth:`RemoteExecutor.run` 走 ``stdout.read()`` + ``recv_exit_status()``；
    * :meth:`RemoteExecutor.run_detached`（nohup 包裹提交 / 重启下发）走
      ``recv_ready()/recv()/exit_status_ready()/close()`` —— 读到哨兵就收手。

    缺哪一个都会让对应用例以 ``AttributeError`` 的形式假红，看着像被测代码坏了。
    """

    def __init__(self, text: str, *, code: int = 0) -> None:
        self._buffer = text.encode()
        self._code = code
        self.closed = False
        self.eof_read = False

    def recv_ready(self) -> bool:
        return bool(self._buffer)

    def recv(self, size: int) -> bytes:
        chunk, self._buffer = self._buffer[:size], self._buffer[size:]
        return chunk

    def exit_status_ready(self) -> bool:
        return not self._buffer

    def recv_exit_status(self) -> int:
        self.eof_read = True
        return self._code

    def close(self) -> None:
        self.closed = True


class _Stream:
    """伪管道：``read()`` 给字节，``channel`` 同时提供两种读法（见 :class:`_FakeChannel`）。"""

    def __init__(self, text: str, *, code: int = 0) -> None:
        self._text = text.encode()
        self._code = code
        self.channel = _FakeChannel(text, code=code)

    def read(self) -> bytes:
        self.channel.eof_read = True
        return self._text


class _FakeClient:
    """按命令内容回答，模拟一个 4 行日志、第 3 次 ``.rc`` 探测才出现退出码的刷写。"""

    _FULL = ["Flashing 10%", "Flashing 50%", "Flashing 90%", "ResetNow"]

    def __init__(self) -> None:
        self.rc_checks = 0
        self.commands: list[str] = []

    def exec_command(self, command: str, *, timeout: float | None = None):
        self.commands.append(command)
        # ① 读 rc：前两次没退出码，第三次才 "0"。
        if "if [ -f" in command:
            self.rc_checks += 1
            out = "0" if self.rc_checks >= 3 else "__FW_RC_MISSING__"
            return None, _Stream(out), _Stream("")
        # ② 增量 tail（``tail -n +<start>``）：日志随轮询"长出来"（每周期多两行）。
        if "tail -n +" in command:
            start = int(command.split("tail -n +", 1)[1].split()[0])
            visible = self._FULL[: min(2 * self.rc_checks, len(self._FULL))]
            chunk = visible[start - 1 :]
            body = ("\n".join(chunk) + "\n") if chunk else ""
            return None, _Stream(body), _Stream("")
        # ③ 完成/超时用的整段尾部（``tail -n <lines>``）。
        if command.startswith("tail -n "):
            return None, _Stream("\n".join(self._FULL)), _Stream("")
        # ④ nohup 包裹提交：瞬时返回 "submitted"。
        return None, _Stream("submitted"), _Stream("")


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


def _kinds(records: list[Any]) -> list[RemoteRecordKind]:
    return [record.kind for record in records]


def test_long_command_streams_incremental_progress_then_result(
    executor_and_records: tuple[RemoteExecutor, list[Any], _FakeClient],
) -> None:
    """submit→poll_until_done 的完整记录序列：SUBMIT、若干 TAIL（增量）、一条 POLL。"""
    ex, records, _client = executor_and_records
    pending = ex.submit(
        "ps3cli /c1 download file=/tmp/fw.bin ResetNow",
        job_id="J",
        task_id="T",
        remote_dir="/tmp/x",
    )
    result = ex.poll_until_done(pending, deadline_seconds=30)

    assert _kinds(records) == [
        RemoteRecordKind.SUBMIT,
        RemoteRecordKind.TAIL,
        RemoteRecordKind.TAIL,
        RemoteRecordKind.POLL,
    ], records
    # TAIL 只带**新出现的行**，两段合起来正好覆盖全部四行、且不重叠。
    tail_lines = [(r.output or "").splitlines() for r in records if r.kind is RemoteRecordKind.TAIL]
    assert tail_lines == [
        ["Flashing 10%", "Flashing 50%"],
        ["Flashing 90%", "ResetNow"],
    ], tail_lines
    # POLL 是"命令执行完成后的打印"：带退出码与结果尾部。
    poll = records[-1]
    assert poll.return_code == 0
    assert "ResetNow" in (poll.output or "")
    assert result.ok


def test_housekeeping_commands_are_not_reported_as_operations(
    executor_and_records: tuple[RemoteExecutor, list[Any], _FakeClient],
) -> None:
    """读 rc / tail / nohup 包裹都不记 ``RUN``（否则日志页被记账命令刷屏）。"""
    ex, records, client = executor_and_records
    pending = ex.submit(
        "ps3cli /c1 download file=/tmp/fw.bin", job_id="J", task_id="T", remote_dir="/tmp/x"
    )
    ex.poll_until_done(pending, deadline_seconds=30)

    assert RemoteRecordKind.RUN not in _kinds(records)
    # 记账命令确实执行了（只是不上报）：至少提交包裹 + 3 次 rc 探测 + 增量/尾部读取。
    assert any("if [ -f" in c for c in client.commands)


def test_no_progress_lines_emits_no_tail_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """远端日志一直为空（工具闷头刷）→ 不该刷出空 TAIL；只在完成时给一条 POLL。"""
    monkeypatch.setattr(executor_module.time, "sleep", lambda *_a, **_k: None)

    class _SilentClient(_FakeClient):
        def exec_command(self, command: str, *, timeout: float | None = None):
            self.commands.append(command)
            if "if [ -f" in command:
                self.rc_checks += 1
                out = "0" if self.rc_checks >= 2 else "__FW_RC_MISSING__"
                return None, _Stream(out), _Stream("")
            if "tail -n" in command:  # 增量与整段都返回空
                return None, _Stream(""), _Stream("")
            return None, _Stream("submitted"), _Stream("")

    client = _SilentClient()
    records: list[Any] = []
    ex = RemoteExecutor(_FakeSSH(client), Settings(), on_command=records.append)
    pending = ex.submit("quiet-tool", job_id="J", task_id="T", remote_dir="/tmp/x")
    ex.poll_until_done(pending, deadline_seconds=30)

    assert RemoteRecordKind.TAIL not in _kinds(records), records
    assert _kinds(records)[-1] is RemoteRecordKind.POLL


def test_timeout_still_reports_a_result_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超时（rc 永不出现）也要留一条带 timed_out 的 POLL，让"结果未知"看得到尾部。"""
    monkeypatch.setattr(executor_module.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(executor_module.time, "monotonic", lambda: 10_000.0)  # 直接过线

    client = _FakeClient()
    records: list[Any] = []
    ex = RemoteExecutor(_FakeSSH(client), Settings(), on_command=records.append)
    pending = ex.submit("slow-tool", job_id="J", task_id="T", remote_dir="/tmp/x")
    result = ex.poll_until_done(pending, deadline_seconds=0)

    assert result.timed_out
    poll = records[-1]
    assert poll.kind is RemoteRecordKind.POLL
    assert poll.timed_out is True


def test_run_failure_reason_is_the_last_line_not_the_whole_stream() -> None:
    """失败短命令的 ``error`` = 输出**最后一句**，不是整段流。

    现场（2026-10-23 ps3cli 刷 CPLD）：``error`` 曾是整段 stdout，展示层按契约把它
    印在「⚠ 失败原因：」后面，于是日志第一行 ``CLI Version = …`` 成了“失败原因”。
    """
    body = (
        "\n".join(
            [
                "CLI Version      = 2.10.0.7 Sep 23 2026 13:41:55",
                "Operating System = Linux 5.14.0-427.13.1.el9_4.x86_64",
                "    Status      = Failure",
                "    Description = Upgrade failed(UPGRADE_OPEN_FAIL 0x10202222[2-2-2-222])",
            ]
        )
        + "\n"
    )

    class _FailingClient:
        def exec_command(self, command: str, *, timeout: float | None = None):
            return None, _Stream(body, code=1), _Stream("")

    records: list[Any] = []
    ex = RemoteExecutor(_FakeSSH(_FailingClient()), Settings(), on_command=records.append)
    result = ex.run("ps3cli /c3 download cpld file=/tmp/cpld.bin")

    assert result.return_code == 1
    reason = records[-1].error or ""
    assert reason == "Description = Upgrade failed(UPGRADE_OPEN_FAIL 0x10202222[2-2-2-222])"
    assert reason.splitlines() == [reason], "失败原因必须保持单行"
    assert "CLI Version" not in reason
    # 完整输出一字不少：收窄的只是”原因“，不是证据
    assert "CLI Version" in (records[-1].output or "")
    assert "Status      = Failure" in (records[-1].output or "")


def test_poll_failure_reason_is_the_last_line_not_the_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """长命令（刷写）失败同理：``error`` 只取远端日志尾部最后一句。"""
    monkeypatch.setattr(executor_module.time, "sleep", lambda *_a, **_k: None)
    lines = [
        "CLI Version      = 2.10.0.7 Sep 23 2026 13:41:55",
        "Controller 3:",
        "------------",
        "    Status      = Failure",
        "    Description = Upgrade failed(UPGRADE_OPEN_FAIL 0x10202222[2-2-2-222])",
    ]

    class _FailingFlashClient(_FakeClient):
        def exec_command(self, command: str, *, timeout: float | None = None):
            self.commands.append(command)
            if "if [ -f" in command:
                self.rc_checks += 1
                return None, _Stream("1"), _Stream("")
            if "tail -n +" in command:
                return None, _Stream(""), _Stream("")
            if command.startswith("tail -n "):
                return None, _Stream("\n".join(lines)), _Stream("")
            return None, _Stream("submitted"), _Stream("")

    client = _FailingFlashClient()
    records: list[Any] = []
    ex = RemoteExecutor(_FakeSSH(client), Settings(), on_command=records.append)
    pending = ex.submit(
        "ps3cli /c3 download cpld file=/tmp/cpld.bin", job_id="J", task_id="T", remote_dir="/tmp/x"
    )
    result = ex.poll_until_done(pending, deadline_seconds=30)

    assert result.return_code == 1
    poll = records[-1]
    assert poll.kind is RemoteRecordKind.POLL
    assert poll.error == "Description = Upgrade failed(UPGRADE_OPEN_FAIL 0x10202222[2-2-2-222])"
    assert "CLI Version" not in (poll.error or "")
    # 完整输出仍在 output 里
    assert "CLI Version" in (poll.output or "")
