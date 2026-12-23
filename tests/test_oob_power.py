"""主控带外断电冷启动（core/oob_power.py）的单元测试。

覆盖四条路：
1. 带外可用且成功 —— 口令只出现在 -f 指向的临时文件里，且用完即删（§19.1）；
2. 主控没装 ipmitool —— attempted=False，调用方据此**干净地**回退 KCS，不抛异常；
3. 命令非零退出 —— attempted=True/ok=False，原因带回显；
4. 未配置 BMC / 凭据缺失 —— 直接判"不可用"，不去起进程。

2026-10-16 追加（默认传输换成 pyghmi）：本文件还覆盖 pyghmi 那一路 —— 默认传输发的是
那条唯一的 IPMI 写请求（netfn 0x00 / cmd 0x02 / data 0x02，与 ipmitool 逐字节一致），
口令**连临时文件都不落**；pyghmi 不可导入时才退回上面这四条 ipmitool 路。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from firmware_manager.core import oob_power


def _completed(returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["ipmitool"], returncode=returncode, stdout="", stderr=stderr
    )


def _force_ipmitool(monkeypatch: pytest.MonkeyPatch) -> None:
    """把默认传输（pyghmi）按掉 —— 下面这几条测的是 ipmitool **兜底**路。"""
    monkeypatch.setattr(oob_power, "_load_pyghmi_command", lambda: (None, "test: 强制走 ipmitool"))


def test_build_power_cycle_argv_passes_password_only_as_file() -> None:
    argv = oob_power.build_power_cycle_argv(
        bmc_address="10.0.0.9", username="ADMIN", password_file="/run/bmc.pw"
    )
    assert argv == [
        "ipmitool",
        "-I",
        "lanplus",
        "-H",
        "10.0.0.9",
        "-U",
        "ADMIN",
        "-f",
        "/run/bmc.pw",
        "chassis",
        "power",
        "cycle",
    ]


def test_no_bmc_address_is_not_attempted() -> None:
    result = oob_power.issue_power_cycle(bmc_address=None, username="ADMIN", password="pw")
    assert result.attempted is False
    assert result.ok is False


def test_missing_credentials_is_not_attempted() -> None:
    result = oob_power.issue_power_cycle(bmc_address="10.0.0.9", username="", password="")
    assert result.attempted is False


def test_success_uses_oob_and_removes_password_file(monkeypatch) -> None:
    _force_ipmitool(monkeypatch)
    seen: dict[str, object] = {}

    def fake_run_local(command, *, timeout, text=False):
        seen["command"] = list(command)
        password_file = Path(command[command.index("-f") + 1])
        seen["password_file"] = password_file
        seen["file_exists_during"] = password_file.is_file()
        return _completed(0)

    monkeypatch.setattr(oob_power, "run_local", fake_run_local)
    result = oob_power.issue_power_cycle(
        bmc_address="10.0.0.9", username="ADMIN", password="Secr3t"
    )
    assert result.attempted is True
    assert result.ok is True
    command = seen["command"]
    assert isinstance(command, list)
    assert "Secr3t" not in command  # 口令绝不进 argv
    assert seen["file_exists_during"] is True  # 命令执行期间文件在
    password_file = seen["password_file"]
    assert isinstance(password_file, Path)
    assert password_file.exists() is False  # 用完即删


def test_missing_local_ipmitool_falls_back_cleanly(monkeypatch) -> None:
    _force_ipmitool(monkeypatch)

    def fake_run_local(command, *, timeout, text=False):
        raise FileNotFoundError("ipmitool")

    monkeypatch.setattr(oob_power, "run_local", fake_run_local)
    result = oob_power.issue_power_cycle(bmc_address="10.0.0.9", username="ADMIN", password="pw")
    assert result.attempted is False  # 不算尝试过 → 调用方回退 KCS
    assert "ipmitool" in result.reason


def test_nonzero_exit_reports_reason(monkeypatch) -> None:
    _force_ipmitool(monkeypatch)

    def fake_run_local(command, *, timeout, text=False):
        return _completed(1, stderr="Error: Unable to establish LAN session\n")

    monkeypatch.setattr(oob_power, "run_local", fake_run_local)
    result = oob_power.issue_power_cycle(bmc_address="10.0.0.9", username="ADMIN", password="pw")
    assert result.attempted is True
    assert result.ok is False
    assert "LAN session" in result.reason


# ---------------------------------------------------------------------- #
# 5. 默认传输：pyghmi（2026-10-16 —— 主控机没有 ipmitool 也能下发）
# ---------------------------------------------------------------------- #
class _FakePyghmiCommand:
    """假 ``pyghmi.ipmi.command.Command``：只记录被要求做了什么。"""

    def __init__(self, calls: list[dict], *, fail: Exception | None) -> None:
        self.calls = calls
        self.kwargs: dict[str, object] = {}
        self.logged_out = False
        self.ipmi_session = self
        self._fail = fail

    def raw_command(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(dict(kwargs))
        if self._fail is not None:
            raise self._fail
        return {}

    def logout(self) -> None:
        self.logged_out = True


def _fake_pyghmi(monkeypatch: pytest.MonkeyPatch, *, fail: Exception | None = None):
    """把默认传输换成假实现，返回 ``(raw_command 调用记录, 实例槽)``。"""
    calls: list[dict] = []
    seen: dict[str, object] = {}

    def factory(**kwargs: object) -> _FakePyghmiCommand:
        instance = _FakePyghmiCommand(calls, fail=fail)
        instance.kwargs = dict(kwargs)
        seen["instance"] = instance
        return instance

    monkeypatch.setattr(oob_power, "_load_pyghmi_command", lambda: (factory, ""))
    return calls, seen


def _forbid_ipmitool(monkeypatch: pytest.MonkeyPatch) -> None:
    """走 pyghmi 时既不许起 ipmitool，也不许写口令临时文件。"""

    def boom(*args: object, **kwargs: object) -> None:  # pragma: no cover - 出现即失败
        raise AssertionError("走 pyghmi 时不该起 ipmitool、也不该写口令文件")

    monkeypatch.setattr(oob_power, "run_local", boom)
    monkeypatch.setattr(oob_power.tempfile, "NamedTemporaryFile", boom)


def test_pyghmi_sends_exactly_one_power_cycle_request(monkeypatch) -> None:
    """默认传输发的是那条唯一的写请求；口令只在进程内存里，连临时文件都不落。"""
    calls, seen = _fake_pyghmi(monkeypatch)
    _forbid_ipmitool(monkeypatch)

    result = oob_power.issue_power_cycle(
        bmc_address="172.17.232.150", username="Admin", password="Secr3t"
    )

    assert result.attempted is True
    assert result.ok is True
    assert "pyghmi" in result.reason  # 现场要知道走的是哪条传输
    assert "Secr3t" not in result.reason
    instance = seen["instance"]
    assert instance.kwargs["bmc"] == "172.17.232.150"
    assert instance.kwargs["userid"] == "Admin"
    assert instance.kwargs["password"] == "Secr3t"  # 口令只作为进程内参数
    assert instance.kwargs["keepalive"] is False  # 只发一条命令，不留保活会话
    # 白名单：**只有**这一个写请求（换传输不许换命令，D3）
    assert [(c["netfn"], c["command"], tuple(c["data"])) for c in calls] == [(0x00, 0x02, (0x02,))]
    assert calls[0]["timeout"] == oob_power.DEFAULT_OOB_TIMEOUT_SECONDS
    assert instance.logged_out is True, "必须登出，否则保活会话会留在长跑的界面进程里"


def test_pyghmi_failure_is_reported_without_repeating_on_ipmitool(monkeypatch) -> None:
    """pyghmi 下发了但失败 → attempted=True/ok=False，**不再**用 ipmitool 补发一遍。"""
    calls, _ = _fake_pyghmi(monkeypatch, fail=RuntimeError("unable to establish session"))
    _forbid_ipmitool(monkeypatch)

    result = oob_power.issue_power_cycle(
        bmc_address="172.17.232.150", username="Admin", password="Secr3t"
    )

    assert result.attempted is True
    assert result.ok is False
    assert "unable to establish session" in result.reason
    assert calls, "至少下发过一次"


def test_pyghmi_error_text_is_scrubbed_of_the_password(monkeypatch) -> None:
    """有些库会把构造参数塞进异常文本 —— 口令绝不许跟着 reason 进日志/界面（§19.1）。"""
    _fake_pyghmi(monkeypatch, fail=RuntimeError("auth failed for Secr3t"))

    result = oob_power.issue_power_cycle(
        bmc_address="172.17.232.150", username="Admin", password="Secr3t"
    )

    assert "Secr3t" not in result.reason
    assert "***" in result.reason


def test_pyghmi_error_without_a_message_still_explains_itself(monkeypatch) -> None:
    """现场真见过 ``IpmiException(None)``（对端无回应）—— reason 不许是空的。"""
    _fake_pyghmi(monkeypatch, fail=TimeoutError())

    result = oob_power.issue_power_cycle(
        bmc_address="172.17.232.150", username="Admin", password="Secr3t"
    )

    assert result.attempted is True
    assert result.ok is False
    assert "TimeoutError" in result.reason
    assert "对端无回应" in result.reason


def test_unimportable_pyghmi_falls_back_to_the_ipmitool_argv(monkeypatch) -> None:
    """pyghmi 装不上（老部署 / 装坏了）→ 原样退回 ipmitool 那条 argv。"""
    monkeypatch.setattr(
        oob_power, "_load_pyghmi_command", lambda: (None, "ModuleNotFoundError: pyghmi")
    )
    seen: dict[str, object] = {}

    def fake_run_local(command, *, timeout, text=False):
        seen["command"] = list(command)
        return _completed(0)

    monkeypatch.setattr(oob_power, "run_local", fake_run_local)
    result = oob_power.issue_power_cycle(
        bmc_address="172.17.232.150", username="Admin", password="Secr3t"
    )

    assert result.ok is True
    command = seen["command"]
    assert command[:3] == ["ipmitool", "-I", "lanplus"]
    assert command[-3:] == ["chassis", "power", "cycle"]
    assert "Secr3t" not in command


def test_pyghmi_imports_cleanly_with_the_declared_dependencies() -> None:
    """本仓把 pyghmi 列为运行时依赖：它必须**导入得动**（缺 dateutil 就是这么炸的）。"""
    pytest.importorskip("pyghmi.ipmi.command")
    command_type, why = oob_power._load_pyghmi_command()
    assert command_type is not None, why
    assert why == ""


# ---------------------------------------------------------------------- #
# 6. 重试安全判据 resend_safe 与只读探活（2026-10-19）
#    起因：BMC 偶发不回包被判死；且同一进程第二次连同一 BMC 必失败（上游缺陷）。
# ---------------------------------------------------------------------- #
class _FakeStatusCommand:
    """假 Command：返回一条脚本化的 Get Chassis Status 回包。"""

    def __init__(self, calls: list[dict], response: object) -> None:
        self.calls = calls
        self.response = response
        self.ipmi_session = self
        self.logged_out = False

    def raw_command(self, **kwargs: object) -> object:
        self.calls.append(dict(kwargs))
        return self.response

    def logout(self) -> None:
        self.logged_out = True


def test_connect_failure_is_safe_to_resend(monkeypatch) -> None:
    """会话都没建起来（对端无回应）→ resend_safe=True：重发不会造成第二次冷启动。"""

    def factory(**kwargs: object) -> object:
        raise TimeoutError("no response")

    monkeypatch.setattr(oob_power, "_load_pyghmi_command", lambda: (factory, ""))
    _forbid_ipmitool(monkeypatch)

    result = oob_power.issue_power_cycle(
        bmc_address="172.17.232.150", username="Admin", password="Secr3t"
    )
    assert result.ok is False
    assert result.resend_safe is True


def test_post_send_failure_is_not_safe_to_resend(monkeypatch) -> None:
    """会话建起来了、命令却没回包 → resend_safe=False：重发可能连做两次掉电。"""
    _fake_pyghmi(monkeypatch, fail=TimeoutError("no response"))
    _forbid_ipmitool(monkeypatch)

    result = oob_power.issue_power_cycle(
        bmc_address="172.17.232.150", username="Admin", password="Secr3t"
    )
    assert result.ok is False
    assert result.resend_safe is False


def test_ipmitool_nonzero_exit_is_safe_to_resend(monkeypatch) -> None:
    """ipmitool 非 0 退出 = 请求没被接受（建链失败/命令被拒）→ 重发安全。"""
    _force_ipmitool(monkeypatch)

    def fake_run_local(command, *, timeout, text=False):
        return _completed(1, stderr="Error: Unable to establish LAN session\n")

    monkeypatch.setattr(oob_power, "run_local", fake_run_local)
    result = oob_power.issue_power_cycle(bmc_address="10.0.0.9", username="ADMIN", password="pw")
    assert result.ok is False
    assert result.resend_safe is True


def test_probe_power_state_is_read_only_and_reports_state(monkeypatch) -> None:
    """只读探活发 Get Chassis Status（netfn 0x00 / cmd 0x01），绝不发写请求。"""
    calls: list[dict] = []
    instance = _FakeStatusCommand(calls, {"data": [1, 0, 0, 0]})
    monkeypatch.setattr(oob_power, "_load_pyghmi_command", lambda: (lambda **kw: instance, ""))
    _forbid_ipmitool(monkeypatch)

    result = oob_power.probe_power_state(
        bmc_address="172.17.232.150", username="Admin", password="Secr3t"
    )
    assert result.ok is True
    assert result.power_state == "on"
    assert result.resend_safe is True
    assert "Secr3t" not in result.reason
    assert [(c["netfn"], c["command"], tuple(c["data"])) for c in calls] == [(0x00, 0x01, ())]
    assert instance.logged_out is True


def test_probe_power_state_reads_off(monkeypatch) -> None:
    """bit0=0 → off。"""
    calls: list[dict] = []
    instance = _FakeStatusCommand(calls, {"data": [0, 0, 0, 0]})
    monkeypatch.setattr(oob_power, "_load_pyghmi_command", lambda: (lambda **kw: instance, ""))
    result = oob_power.probe_power_state(
        bmc_address="172.17.232.150", username="Admin", password="Secr3t"
    )
    assert result.ok is True
    assert result.power_state == "off"


def test_issue_power_cycle_purges_the_leaked_pyghmi_session(monkeypatch) -> None:
    """回归：每次建链前必须清一次 pyghmi 泄漏的 initting_sessions 条目。

    不清就会命中上游缺陷：同一进程内第二次连同一台 BMC 拿到**已登出**的死会话，
    抛 TypeError 并被判成"对端无回应"（2026-10-19 本机复现）。
    """
    _fake_pyghmi(monkeypatch)
    _forbid_ipmitool(monkeypatch)
    purged: list[dict] = []
    monkeypatch.setattr(
        oob_power, "_purge_leaked_pyghmi_session", lambda **kw: purged.append(dict(kw))
    )

    oob_power.issue_power_cycle(bmc_address="172.17.232.150", username="Admin", password="Secr3t")
    assert purged, "建链前必须清 pyghmi 的泄漏会话条目"
    assert purged[0]["bmc_address"] == "172.17.232.150"


def test_purge_removes_the_key_pyghmi_fails_to_delete() -> None:
    """直接对真 pyghmi 的全局表验证：那个键（str 写入 / bytes 删除）确实被清掉。"""
    pyghmi_session = pytest.importorskip("pyghmi.ipmi.private.session")
    key = ("172.17.232.150", "Admin", "Secr3t", 623, None)
    pyghmi_session.Session.initting_sessions[key] = object()
    try:
        oob_power._purge_leaked_pyghmi_session(
            bmc_address="172.17.232.150", username="Admin", password="Secr3t"
        )
        assert key not in pyghmi_session.Session.initting_sessions
    finally:
        pyghmi_session.Session.initting_sessions.pop(key, None)


def test_probe_power_state_reads_via_ipmitool_fallback(monkeypatch) -> None:
    """pyghmi 不可用时，只读探活走 ipmitool 兜底（口令走 -f，不进 argv）。"""
    _force_ipmitool(monkeypatch)
    seen: dict[str, object] = {}

    def fake_run_local(command, *, timeout, text=False):
        seen["command"] = list(command)
        return subprocess.CompletedProcess(
            args=list(command), returncode=0, stdout="Chassis Power is on\n", stderr=""
        )

    monkeypatch.setattr(oob_power, "run_local", fake_run_local)
    result = oob_power.probe_power_state(
        bmc_address="10.0.0.9", username="ADMIN", password="Secr3t"
    )
    assert result.ok is True
    assert result.power_state == "on"
    command = seen["command"]
    assert command[-3:] == ["chassis", "power", "status"]  # 只读子命令
    assert "Secr3t" not in command
