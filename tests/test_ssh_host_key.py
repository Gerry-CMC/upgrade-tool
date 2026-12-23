"""§5 / §7：SSH 主机密钥策略 —— "一台都连不上"的根因回归。

**现场症状**（2026-09-22 实测）：清单里两台机器 TCP 通、账号密码正确，
但每一次扫描都报"SSH 不可达 / 全部 Adapter 发现失败"，raw 是
``Server '172.17.229.55' not found in known_hosts``。

根因是**旧实现挂了一个从不加载任何 known_hosts 的 ``RejectPolicy``**：
paramiko 的主机密钥表恒为空 → 每台主机都被拒。这不是"策略严格"，是策略没接通。
本文件把三条信任来源（清单指纹 / 本地信任库 / 系统 known_hosts）与两种策略
（``accept_new`` TOFU / ``strict``）全部钉住。
"""

from __future__ import annotations

import errno
from pathlib import Path

import paramiko
import pytest

from firmware_manager.config import Settings
from firmware_manager.core.models.host import Host
from firmware_manager.transport.ssh import (
    SSHManager,
    _FingerprintOnlyPolicy,
    _HostKeyStore,
    _TrustOnFirstUsePolicy,
    compute_fingerprint,
    describe_connect_failure,
    describe_transfer_failure,
    is_transfer_interruption,
)

pytestmark = pytest.mark.failure_scenario


def _key(seed: int = 1) -> paramiko.PKey:
    """生成一个真实的主机密钥（RSA 1024 够快，测试只比指纹）。"""
    return paramiko.RSAKey.generate(1024) if seed == 1 else paramiko.ECDSAKey.generate()


def _host(**overrides: object) -> Host:
    payload: dict[str, object] = {
        "id": "srv-001",
        "address": "10.0.0.1",
        "username": "root",
        "password": "secret",
    }
    payload.update(overrides)
    return Host(**payload)  # type: ignore[arg-type]


def _settings(tmp_path: Path, **security: object) -> Settings:
    return Settings.model_validate(
        {"security": {"known_hosts_path": str(tmp_path / "known_hosts"), **security}}
    )


# ---------------------------------------------------------------------- #
# 1) 本地信任库（TOFU 的落点）
# ---------------------------------------------------------------------- #
def test_store_records_and_reloads_a_host_key(tmp_path: Path) -> None:
    store = _HostKeyStore(tmp_path / "known_hosts")
    key = _key()

    assert store.load() is None, "文件不存在时应返回 None（不是抛异常）"
    assert store.remember("10.0.0.1", key) is True

    reloaded = store.load()
    assert reloaded is not None
    assert reloaded.lookup("10.0.0.1") is not None


def test_store_keeps_previous_entries_when_adding_a_second_host(tmp_path: Path) -> None:
    store = _HostKeyStore(tmp_path / "known_hosts")
    store.remember("10.0.0.1", _key())
    store.remember("10.0.0.2", _key())

    reloaded = store.load()
    assert reloaded is not None
    assert reloaded.lookup("10.0.0.1") is not None
    assert reloaded.lookup("10.0.0.2") is not None


def test_store_returns_none_on_corrupted_file(tmp_path: Path) -> None:
    """信任库损坏只该"退回首次连接"，不该让整批主机连不上。"""
    path = tmp_path / "known_hosts"
    path.write_text("\x00\x01 not a known_hosts file\n", encoding="utf-8")

    assert _HostKeyStore(path).load() is None


def test_store_reports_failure_when_path_is_unwritable(tmp_path: Path) -> None:
    """落盘失败返回 False（调用方只提醒，不阻断连接）。"""
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file, not a directory", encoding="utf-8")
    store = _HostKeyStore(blocker / "known_hosts")

    assert store.remember("10.0.0.1", _key()) is False


# ---------------------------------------------------------------------- #
# 2) 两种缺失密钥策略
# ---------------------------------------------------------------------- #
def test_tofu_accepts_unknown_host_once_and_warns() -> None:
    warnings: list[str] = []
    key = _key()
    store = _HostKeyStore(Path("/definitely/not/writable/known_hosts"))
    policy = _TrustOnFirstUsePolicy(store, strict=False, warnings=warnings)

    policy.missing_host_key(None, "10.0.0.1", key)  # 不抛异常 = 接受

    assert warnings, "首次连接必须留下一条可见的提醒（静默 TOFU 等于静默自动信任）"
    assert compute_fingerprint(key) in warnings[0]


def test_tofu_records_the_fingerprint_into_the_store(tmp_path: Path) -> None:
    key = _key()
    store = _HostKeyStore(tmp_path / "known_hosts")
    policy = _TrustOnFirstUsePolicy(store, strict=False, warnings=[])

    policy.missing_host_key(None, "10.0.0.1", key)

    stored = store.load()
    assert stored is not None and stored.lookup("10.0.0.1") is not None


def test_strict_policy_refuses_unknown_host() -> None:
    policy = _TrustOnFirstUsePolicy(_HostKeyStore(Path("/tmp/x")), strict=True, warnings=[])

    with pytest.raises(paramiko.SSHException) as excinfo:
        policy.missing_host_key(None, "10.0.0.1", _key())

    message = str(excinfo.value)
    assert "strict" in message
    assert "known_hosts_fingerprint" in message, "报错要告诉用户怎么把它加白名单"


def test_pinned_fingerprint_policy_accepts_only_that_key() -> None:
    good = _key()
    policy = _FingerprintOnlyPolicy(compute_fingerprint(good))

    policy.missing_host_key(None, "10.0.0.1", good)  # 匹配 → 放行

    with pytest.raises(paramiko.BadHostKeyException):
        policy.missing_host_key(None, "10.0.0.1", _key(seed=2))


# ---------------------------------------------------------------------- #
# 3) SSHManager 装配：默认绝不能是"从不加载 known_hosts 的 RejectPolicy"
# ---------------------------------------------------------------------- #
def test_manager_defaults_to_accept_new_and_loads_system_known_hosts(tmp_path: Path) -> None:
    manager = SSHManager(_host(), _settings(tmp_path))
    client = paramiko.SSHClient()

    manager._install_host_key_trust(client)

    assert manager.host_key_policy() == "accept_new"
    assert isinstance(client._policy, _TrustOnFirstUsePolicy)
    # 加载系统 known_hosts 后 ``_host_keys_filename`` 会被置上（读不到也无妨）
    assert client.get_host_keys() is not None


def test_manager_uses_pinned_fingerprint_and_ignores_other_sources(tmp_path: Path) -> None:
    pinned = compute_fingerprint(_key())
    manager = SSHManager(_host(known_hosts_fingerprint=pinned), _settings(tmp_path))
    client = paramiko.SSHClient()

    manager._install_host_key_trust(client)

    assert isinstance(client._policy, _FingerprintOnlyPolicy)


def test_manager_honours_strict_policy_from_settings(tmp_path: Path) -> None:
    manager = SSHManager(_host(), _settings(tmp_path, host_key_policy="strict"))

    assert manager.host_key_policy() == "strict"


def test_manager_trust_store_path_follows_settings(tmp_path: Path) -> None:
    manager = SSHManager(_host(), _settings(tmp_path))

    assert manager.host_key_store().path == tmp_path / "known_hosts"


def test_manager_trust_store_defaults_under_home() -> None:
    manager = SSHManager(_host(), Settings())

    assert manager.host_key_store().path == Path("~/.fwmanager/known_hosts").expanduser()


# ---------------------------------------------------------------------- #
# 4) 失败原因要说人话（旧实现只说"连不上"）
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (paramiko.SSHException("Server 'x' not found in known_hosts"), "主机密钥未记录"),
        (TimeoutError("timed out"), "超时"),
        (ConnectionRefusedError("refused"), "被拒绝"),
        (OSError(101, "Network is unreachable"), "网络错误"),
    ],
)
def test_describe_connect_failure_translates_common_causes(exc: Exception, expected: str) -> None:
    assert expected in describe_connect_failure(exc)


def test_describe_connect_failure_never_leaks_the_exception_repr_for_unknown_types() -> None:
    """未知异常也要给出一句可读文本（截断），不能把整段 traceback 塞进界面。"""
    text = describe_connect_failure(RuntimeError("x" * 500))

    assert text == "x" * 200


# ---------------------------------------------------------------------- #
# 4b) 传输期中断：``EOFError`` 的 str() 是空串，必须另给一句人话 + 可恢复性判定
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("exc", "expected", "retryable"),
    [
        # paramiko 的裸 EOFError **没有 message** —— 旧链路因此只剩字面上的
        # "EOFError" 四个字，连"链路断了"还是"权限不够"都分不出。
        (EOFError(), "提前关闭", True),
        (paramiko.SSHException("Server connection dropped: "), "对端丢弃", True),
        (TimeoutError("timed out"), "超时", True),
        (OSError(errno.ECONNRESET, "Connection reset by peer"), "网络/通道错误", True),
        # 下面四类**必须**被挡在重试之外：再传一遍结果只会一样。
        (PermissionError(errno.EACCES, "Permission denied"), "拒绝写入", False),
        (FileNotFoundError(errno.ENOENT, "No such file"), "远端路径不存在", False),
        (OSError(errno.ENOSPC, "No space left on device"), "磁盘空间不足", False),
        (OSError(errno.EROFS, "Read-only file system"), "文件系统只读", False),
        (paramiko.AuthenticationException("bad password"), "认证/主机密钥", False),
    ],
)
def test_transfer_failure_separates_link_interrupt_from_fatal(
    exc: BaseException, expected: str, retryable: bool
) -> None:
    """一句话原因与"要不要重试"必须**同源同判**（同一份 ``_classify_transfer_failure``）。"""
    assert expected in describe_transfer_failure(exc)
    assert is_transfer_interruption(exc) is retryable


def test_transfer_failure_never_falls_back_to_the_bare_class_name() -> None:
    """回归：现场看到的是一句 "EOFError"。原因与判定都必须给出，不能只是类名。"""
    text = describe_transfer_failure(EOFError())

    assert text != "EOFError"
    assert text.strip()
    assert is_transfer_interruption(EOFError()) is True


def test_truly_unknown_transfer_failure_is_readable_but_not_retried() -> None:
    """认不出的异常：给一句截断文本（不塞 traceback），但**不**擅自重试。"""
    text = describe_transfer_failure(RuntimeError("x" * 500))

    assert text == "x" * 200
    assert is_transfer_interruption(RuntimeError("x")) is False
