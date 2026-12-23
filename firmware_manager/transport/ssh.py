"""``SSHManager`` —— SSH 连接与会话管理（PRD §5 / §6 / §7）。

安全基线（§5、§7）：

* **禁止** ``AutoAddPolicy`` 盲信未知主机：必须走 ``known_hosts`` 指纹白名单校验，
  校验失败即 :data:`~firmware_manager.constants.ErrorCode.AUTH_FAILED` /
  ``SSH_CONNECT_FAILED``（均属硬阻断，永不可 ``--force``）；
* 凭据（密码 / 私钥）来自 Inventory 的 ``SecretStr`` 或环境变量，**禁止写入任何日志**；
* 私钥文件本地权限应为 ``600``；生产建议最小权限账号 + 受限 ``sudo``；
* 启用 ``keepalive_interval``（默认 15s）防中间设备会话老化（§15.3 第 3 条）。

多主机并行：每主机独立连接，由上层线程池持有。**同一连接**允许被多个线程使用，
但命令下发必须经 :attr:`command_lock` 串行（设备锁续租线程与主线程共用一个
``RemoteExecutor``，见 ``TaskRunner._start_lock_heartbeat``）。
"""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import os
import socket
import stat
import threading
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING

from typing_extensions import Self

from ..config import Settings
from ..constants import DEFAULT_KNOWN_HOSTS_PATH, ErrorCode
from ..core.models.adapter_result import AdapterResult
from ..core.models.host import Host

if TYPE_CHECKING:  # paramiko 仅作类型引用，运行期按需 import（便于无依赖环境跑纯逻辑单测）
    import paramiko

__all__ = [
    "SSHManager",
    "classify_ssh_failure",
    "describe_connect_failure",
    "describe_transfer_failure",
    "is_transfer_interruption",
]

#: ``priv`sudo`` 前缀：``None`` = 免密 sudo（NOPASSWD），``""`` = 直连无需提权。
_SUDO_NOPASSWD: str = "sudo -n"
_SUDO_NONE: str = ""


class SSHManager:
    """一台主机一条连接（键为 ``host_id``，绝不用 IP 做关联键）。"""

    def __init__(self, host: Host, settings: Settings) -> None:
        self._host = host
        self._settings = settings
        self._client: paramiko.SSHClient | None = None
        #: 建连过程中产生的**非阻断**提醒（如"首次连接已记录主机密钥指纹"）。
        #: 不做成异常：首次连接本就该成功，但"这次信任了一个从没见过的密钥"
        #: 必须让人看见 —— 静默 TOFU 等于静默 AutoAddPolicy。
        self._warnings: list[str] = []
        #: **每连接命令锁**：``RemoteExecutor`` 的 run / run_detached 都以它串行下发。
        #: 用可重入锁：同一条连接上若出现嵌套的 ``run``（当前没有，防患）不会自锁。
        #: 公开属性而非 property —— ``threading.RLock`` 是工厂函数，写返回注解会被
        #: mypy 判成"不是一个类型"，而这里不需要额外行为。
        self.command_lock = threading.RLock()

    @property
    def host_id(self) -> str:
        return self._host.id

    @property
    def host(self) -> Host:
        return self._host

    @property
    def warnings(self) -> tuple[str, ...]:
        """本次建连产生的提醒（含主机密钥首次记录 / 信任库不可写）。"""
        return tuple(self._warnings)

    # ---- 生命周期 ----
    def connect(self) -> AdapterResult:
        """建连 + 主机密钥校验 + 认证。

        失败映射：连接层 → ``SSH_CONNECT_FAILED``；认证层 → ``AUTH_FAILED``（均硬阻断）。

        **主机密钥的三条信任来源，优先级从高到低**：

        1. 清单里的 ``known_hosts_fingerprint``（显式钉死，最严，且忽略其余来源）；
        2. 本地信任库（``security.known_hosts_path``，本工具 TOFU 记录）；
        3. 系统 ``~/.ssh/known_hosts``（用户自己 ``ssh`` 连过的机器不该再被拦一次）。

        旧实现只挂了一个 ``RejectPolicy`` 且**从不加载任何 known_hosts**，
        于是 paramiko 的主机密钥表恒为空 → 每一台主机都报
        ``Server 'x' not found in known_hosts`` → 界面上表现为"所有主机 SSH 不可达"。
        这不是策略严格，是策略根本没接通：连上了也永远进不去。
        """
        import paramiko

        if self._client is not None:
            # 幂等：已连即复用，不重复建连（§9 Adapter 幂等要求同样适用于传输层）
            return AdapterResult.ok(message=f"SSH 已连接：{self._host.id}")

        key_check = self._check_local_credentials()
        if key_check is not None:
            return key_check

        client = paramiko.SSHClient()
        self._install_host_key_trust(client)

        try:
            client.connect(**self._connect_kwargs())
            self._apply_keepalive(client)  # §15.3 第 3 条
        except paramiko.AuthenticationException as exc:
            self._safe_close(client)
            return AdapterResult.failed(
                ErrorCode.AUTH_FAILED,
                f"SSH 认证失败：{self._host.id}（账号或密码/私钥不对；硬阻断，禁止 --force）",
                raw=str(exc),
            )
        except paramiko.BadHostKeyException as exc:
            self._safe_close(client)
            return AdapterResult.failed(
                ErrorCode.SSH_CONNECT_FAILED,
                f"主机密钥与已记录的不一致：{self._host.id}"
                f"（可能是目标机重装/换机，也可能是中间人；确认无误后删除信任库里该主机的记录再重连）",
                raw=str(exc),
            )
        except Exception as exc:
            self._safe_close(client)
            return AdapterResult.failed(
                ErrorCode.SSH_CONNECT_FAILED,
                f"SSH 连接失败：{self._host.id}（{describe_connect_failure(exc)}）",
                raw=str(exc),
            )

        self._client = client
        return AdapterResult.ok(message=f"SSH 连接成功：{self._host.id}")

    # ---- 主机密钥信任（§5 / §7）----
    def _install_host_key_trust(self, client: paramiko.SSHClient) -> None:
        """按三条信任来源装配 paramiko 的主机密钥表与缺失密钥策略。"""
        fingerprint = self._host.known_hosts_fingerprint
        if fingerprint:
            # 白名单指纹优先：这是唯一被允许的信任来源，绝不回退到 known_hosts 自动信任。
            client.get_host_keys().clear()
            client.set_missing_host_key_policy(_FingerprintOnlyPolicy(fingerprint))
            return

        # 系统 known_hosts：读不到不算错（Windows 上常常没有这个文件）
        with contextlib.suppress(Exception):
            client.load_system_host_keys()
        # 本地信任库：把已记录的密钥灌进 paramiko 的表，这样"已记录 → 严格比对"
        # 由 paramiko 自己完成（不一致会抛 BadHostKeyException）。
        with contextlib.suppress(Exception):
            remembered = self.host_key_store().load()
            if remembered is not None:
                client.get_host_keys().update(remembered)

        client.set_missing_host_key_policy(
            _TrustOnFirstUsePolicy(
                self.host_key_store(),
                strict=self.host_key_policy() == "strict",
                warnings=self._warnings,
            )
        )

    def host_key_policy(self) -> str:
        """本主机适用的主机密钥策略（``accept_new`` / ``strict``）。"""
        security = getattr(self._settings, "security", None)
        return (
            str(getattr(security, "host_key_policy", "accept_new") or "accept_new").strip().lower()
        )

    def host_key_store(self) -> _HostKeyStore:
        """本地主机密钥信任库（路径来自 ``security.known_hosts_path``）。"""
        security = getattr(self._settings, "security", None)
        raw = str(getattr(security, "known_hosts_path", "") or "").strip()
        return _HostKeyStore(
            Path(raw).expanduser() if raw else Path(DEFAULT_KNOWN_HOSTS_PATH).expanduser()
        )

    def _connect_kwargs(self) -> dict[str, object]:
        """凭据只在此处取出并直接交给 paramiko，**禁止**任何中间变量进日志。"""
        # 建连超时单独可配（P2）：TCP/握手/认证三个阶段同属"握手期"语义，共用一个值。
        # 不可达的主机按此快速判死，不再按旧的 30s 死等——批量扫描下尤其关键。
        # getattr 兜底：让仅携带部分超时字段的 settings 替身（如纯逻辑单测）不会因此报错。
        connect_timeout = float(getattr(self._settings.timeout, "connect_timeout", 15) or 15)
        kwargs: dict[str, object] = {
            "hostname": self._host.address,
            "port": self._host.port,
            "username": self._host.username,
            "timeout": connect_timeout,
            "banner_timeout": connect_timeout,
            "auth_timeout": connect_timeout,
            "allow_agent": False,
            "look_for_keys": False,
        }
        if self._host.password is not None:
            kwargs["password"] = self._host.password.get_secret_value()
        if self._host.private_key_path:
            kwargs["key_filename"] = self._host.private_key_path
        elif self._host.private_key is not None:
            kwargs["pkey"] = _load_pkey(self._host.private_key.get_secret_value())
        return kwargs

    def _check_local_credentials(self) -> AdapterResult | None:
        """本地私钥权限与可用性预检；通过则返回 ``None``。"""
        path = self._host.private_key_path
        if path:
            check = self.check_private_key_permissions(path)
            if not check.is_success:
                return check
        if self._host.password is None and not path and self._host.private_key is None:
            return AdapterResult.failed(
                ErrorCode.AUTH_FAILED,
                f"主机 {self._host.id} 未提供任何 SSH 凭据（password / private_key / private_key_path）",
            )
        return None

    def _apply_keepalive(self, client: paramiko.SSHClient) -> None:
        transport = client.get_transport()
        if transport is None:
            return
        interval = self._settings.timeout.ssh_keepalive
        if interval > 0:
            transport.set_keepalive(interval)

    def close(self) -> None:
        """释放连接（幂等，可重复调用）。"""
        if self._client is not None:
            self._safe_close(self._client)
            self._client = None

    @staticmethod
    def _safe_close(client: paramiko.SSHClient) -> None:
        # 关闭失败不得影响主流程：连接对象已在退出路径上，此处报错只会掩盖真实归因。
        with contextlib.suppress(Exception):
            client.close()

    def __enter__(self) -> Self:
        result = self.connect()
        if not result.is_success:
            raise _SSHConnectError(result)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def client(self) -> paramiko.SSHClient:
        """取底层连接（调用方须先 :meth:`connect`）。"""
        if self._client is None:
            msg = f"SSH 尚未连接：{self._host.id}（请先调用 connect()）"
            raise _SSHNotConnectedError(msg)
        return self._client

    def is_connected(self) -> bool:
        """连接是否**仍可用**（不只看有没有 client 对象）。

        旧实现 ``return self._client is not None`` 会把断掉的 transport 也报成"已连接"，
        调用方据此复用死连接，第一条命令就失败。这里探测 transport 活性；端到端可达性
        判定仍归 :meth:`is_reachable`（它会实际建一次探测连接 + 执行命令）。
        """
        if self._client is None:
            return False
        transport = self._client.get_transport()
        return transport is not None and transport.is_active()

    # ---- 能力探测 ----
    def is_reachable(self) -> bool:
        """供 §14 ``RECONNECT`` 阶段的 SSH 通道判定（配合 Ping / IPMI 双通道）。"""
        try:
            if self._client is not None:
                transport = self._client.get_transport()
                if transport is not None and transport.is_active():
                    return True
                self.close()
            probe = SSHManager(self._host, self._settings)
            try:
                if not probe.connect().is_success:
                    return False
                # 建连成功还须能执行命令，才算真正可达（banner 交换成功但 shell 不可用的情况存在）
                _, stdout, _ = probe.client().exec_command("true", timeout=15)
                stdout.read()
                return True
            finally:
                probe.close()
        except Exception:
            return False

    def verify_host_key(self, expected_fingerprint: str) -> bool:
        """比对服务端主机密钥指纹与 Inventory 白名单（禁止运行时自动信任）。"""
        if not expected_fingerprint:
            return False
        try:
            client = self.client()
            transport = client.get_transport()
            if transport is None:
                return False
            key = transport.get_remote_server_key()
        except Exception:
            return False
        return compute_fingerprint(key) == normalize_fingerprint(expected_fingerprint)

    def privilege_prefix(self) -> str:
        """受限 ``sudo`` 前缀（附录 N7：``privilege_prefix`` 归属待定，先由本类给出）。

        策略固定为 ``sudo -n``（非交互）：缺 NOPASSWD 时命令立即失败并映射
        :data:`~firmware_manager.constants.ErrorCode.PERM_DENIED`，
        **绝不**改用交互式 ``sudo`` 等待密码（会挂死会话）。
        """
        return _SUDO_NOPASSWD


class _SSHConnectError(RuntimeError):
    """上下文管理器建连失败（携带 :class:`AdapterResult` 供上层取错误码）。"""

    def __init__(self, result: AdapterResult) -> None:
        super().__init__(result.message)
        self.result = result


class _SSHNotConnectedError(RuntimeError):
    pass


class _FingerprintOnlyPolicy:
    """只接受指定指纹的 ``MissingHostKeyPolicy`` —— 比 ``RejectPolicy`` 更严且可白名单。

    ``paramiko`` 的 ``RejectPolicy`` 只认 ``known_hosts`` 文件；本平台信任来源是
    Inventory 里的 ``known_hosts_fingerprint``，故此处直接按指纹比对。
    """

    def __init__(self, expected_fingerprint: str) -> None:
        self._expected = normalize_fingerprint(expected_fingerprint)

    def missing_host_key(
        self, client: paramiko.SSHClient, hostname: str, key: paramiko.PKey
    ) -> None:
        if compute_fingerprint(key) != self._expected:
            import paramiko

            raise paramiko.BadHostKeyException(hostname, key, key)


class _HostKeyStore:
    """本地主机密钥信任库（OpenSSH ``known_hosts`` 格式，TOFU 的落点）。

    刻意不复用 ``~/.ssh/known_hosts``：那是用户自己用 ``ssh`` 维护的文件，
    本工具往里写等于替用户做信任决定；反过来用户清空它也不该让本工具失效。
    路径可由 ``security.known_hosts_path`` 覆盖（离线交付时指到共享盘也行）。
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> paramiko.HostKeys | None:
        """读取信任库；文件不存在或内容损坏时返回 ``None``（**不抛异常**）。

        损坏时返回 ``None`` 而不是报错：信任库是"锦上添花"的加固，读不了就退回
        "本次按首次连接处理"，不能因为一个本地文件让整批主机连不上。
        """
        import paramiko

        if not self._path.is_file():
            return None
        keys = paramiko.HostKeys()
        try:
            keys.load(str(self._path))
        except Exception:
            return None
        return keys

    def remember(self, hostname: str, key: paramiko.PKey) -> bool:
        """记录一个主机密钥；成功返回 ``True``，不可写返回 ``False``（调用方只提醒）。"""
        import paramiko

        keys = self.load() or paramiko.HostKeys()
        keys.add(hostname, key.get_name(), key)
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            keys.save(str(self._path))
        except Exception:
            return False
        with contextlib.suppress(OSError):
            # 指纹本身不是秘密，但"哪些机器被管过"是；与 ssh 保持一致的 600。
            os.chmod(self._path, 0o600)
        return True


class _TrustOnFirstUsePolicy:
    """首次连接记录指纹，之后严格比对；``strict`` 模式拒绝一切未记录的主机。

    与 ``AutoAddPolicy`` 的本质区别：``AutoAddPolicy`` **每次**都接受任何密钥
    （密钥变了也照连），本策略只在"此前完全没有记录"时接受一次并落盘，
    密钥一旦记录，之后变更即由 paramiko 抛 ``BadHostKeyException`` 硬失败。
    """

    def __init__(self, store: _HostKeyStore, *, strict: bool, warnings: list[str]) -> None:
        self._store = store
        self._strict = strict
        self._warnings = warnings

    def missing_host_key(
        self, client: paramiko.SSHClient, hostname: str, key: paramiko.PKey
    ) -> None:
        import paramiko

        fingerprint = compute_fingerprint(key)
        if self._strict:
            msg = (
                f"主机密钥未记录且策略为 strict：{hostname} {fingerprint}"
                f"（确认无误后把该指纹填入清单的 known_hosts_fingerprint 字段，"
                f"或改用 security.host_key_policy: accept_new）"
            )
            raise paramiko.SSHException(msg)
        recorded = self._store.remember(hostname, key)
        if recorded:
            self._warnings.append(
                f"首次连接 {hostname}：已记录主机密钥指纹 {fingerprint} 到 {self._store.path}；"
                "以后该主机密钥一旦变化将直接拒绝连接"
            )
        else:
            self._warnings.append(
                f"首次连接 {hostname}：主机密钥指纹 {fingerprint}"
                f"（本地信任库 {self._store.path} 不可写，本次未记录）"
            )


def describe_connect_failure(exc: BaseException) -> str:
    """把 paramiko / socket 异常翻成一句**可执行**的中文原因（绝不包含凭据）。"""
    text = str(exc) or exc.__class__.__name__
    if "not found in known_hosts" in text:
        return "主机密钥未记录，且当前策略不允许自动信任（见 security.host_key_policy）"
    if isinstance(exc, TimeoutError | socket.timeout):
        return "TCP 连接超时：地址/端口不可达，或被防火墙拦截"
    if isinstance(exc, ConnectionRefusedError):
        return "连接被拒绝：目标机 sshd 未监听该端口"
    try:
        import paramiko

        if isinstance(exc, paramiko.NoValidConnectionsError):
            return "TCP 端口不通：目标地址/端口不可达"
        if isinstance(exc, paramiko.SSHException):
            return f"SSH 协议层错误：{text[:120]}"
    except Exception:
        pass
    errno_value = getattr(exc, "errno", None)
    if isinstance(exc, OSError) and errno_value:
        return f"网络错误：{os.strerror(errno_value)}"
    return text[:200]


def _classify_transfer_failure(exc: BaseException) -> tuple[str, bool]:
    """传输期异常 → ``(中文原因, 是否值得重连重试)``。

    :func:`describe_transfer_failure`（给人看）与 :func:`is_transfer_interruption`
    （给分发器决定要不要重试）共用这一份判定 —— 两处各自写一遍 isinstance，
    迟早会出现"文案说可重试、判据说不可重试"这种谁都不信的漂移。

    **为什么需要它**：paramiko 在 socket 出错、对端关连接、或它自己关掉 transport 时，
    抛的是一个**没有 message** 的裸 ``EOFError()``。旧代码 ``short_reason(str(exc)) or
    exc.__class__.__name__`` 于是把它压成两个字 "EOFError"：既不像磁盘满/权限不足那样
    自带原因，也没说清"这是链路中断、可以重试"。
    """
    text = str(exc).strip()
    if isinstance(exc, EOFError):
        return (
            "SSH 连接/通道在传输中被提前关闭（对端或中间链路中断；不是磁盘满/权限问题）",
            True,
        )
    if isinstance(exc, TimeoutError | socket.timeout):
        return ("传输超时：链路长时间无响应", True)
    errno_value = getattr(exc, "errno", None)
    if isinstance(exc, OSError) and errno_value:
        # 下面四类"再传一遍也一样"：必须显式挡在重试之外，否则一次"磁盘满"会被
        # 重传 N 遍 —— 白写几遍日志，还让真正的失败晚几分钟才浮出来。
        if errno_value in {errno.EACCES, errno.EPERM}:
            return (f"远端拒绝写入：{os.strerror(errno_value)}", False)
        if errno_value == errno.ENOENT:
            return (f"远端路径不存在：{os.strerror(errno_value)}", False)
        if errno_value in {errno.ENOSPC, errno.EDQUOT}:
            return (f"目标机磁盘空间不足：{os.strerror(errno_value)}", False)
        if errno_value == errno.EROFS:
            return (f"远端文件系统只读：{os.strerror(errno_value)}", False)
        return (f"网络/通道错误：{os.strerror(errno_value)}", True)
    try:
        import paramiko

        if isinstance(exc, paramiko.AuthenticationException | paramiko.BadHostKeyException):
            return (f"SSH 认证/主机密钥失败：{text[:120]}", False)
        if isinstance(exc, paramiko.SSHException):
            if "connection dropped" in text.lower():
                return ("SSH 连接被对端丢弃（Server connection dropped）", True)
            return (f"SSH 协议层中断：{text[:120]}", True)
    except Exception:
        pass
    return ((text or exc.__class__.__name__)[:200], False)


def describe_transfer_failure(exc: BaseException) -> str:
    """把传输期异常翻成一句中文原因（与 :func:`describe_connect_failure` 同一家族）。"""
    return _classify_transfer_failure(exc)[0]


def is_transfer_interruption(exc: BaseException) -> bool:
    """这次传输失败是否属于**可恢复的链路中断**（重连后重试值得一试）。

    只有这一类比"再传一次"有意义；权限 / 空间 / 路径 / 内容不符一律为 ``False``
    —— 重试它们只会把同一个失败多刷几遍日志。
    """
    return _classify_transfer_failure(exc)[1]


def compute_fingerprint(key: paramiko.PKey) -> str:
    """``SHA256:<base64-nopad>`` 形态指纹（与 ``ssh-keygen -lf`` 一致）。"""
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def normalize_fingerprint(fingerprint: str) -> str:
    """统一指纹形态：去 MD5 冒号、去 base64 填充、``SHA256`` 前缀大小写归一。"""
    text = (fingerprint or "").strip().rstrip("=")
    if text.lower().startswith("sha256:"):
        return "SHA256:" + text.split(":", 1)[1]
    if text.lower().startswith("md5:"):
        return text
    # 无前缀：按十六进制冒号分隔的 MD5 处理
    if ":" in text and all(len(part) <= 2 for part in text.split(":")):
        return "MD5:" + text.lower()
    return "SHA256:" + text


def _load_pkey(pem: str) -> paramiko.PKey:
    """从 PEM 文本加载私钥（不落盘，避免私钥副本残留在磁盘）。"""
    import io

    import paramiko

    for loader in (
        paramiko.Ed25519Key,
        paramiko.ECDSAKey,
        paramiko.RSAKey,
        paramiko.DSSKey,
    ):
        try:
            return loader.from_private_key(io.StringIO(pem))
        except Exception:
            continue
    msg = "私钥无法解析（不支持的算法或格式损坏）"
    raise ValueError(msg)


def classify_ssh_failure(exc: BaseException) -> ErrorCode:
    """把 paramiko 异常映射到 §19.3 错误码（禁止自由文本错误）。"""
    import paramiko

    if isinstance(exc, paramiko.AuthenticationException):
        return ErrorCode.AUTH_FAILED
    if isinstance(exc, paramiko.BadHostKeyException):
        return ErrorCode.SSH_CONNECT_FAILED
    if isinstance(exc, paramiko.SSHException):
        return ErrorCode.SSH_CONNECT_FAILED
    if isinstance(exc, OSError):
        return ErrorCode.SSH_CONNECT_FAILED
    return ErrorCode.SSH_CONNECT_FAILED


def check_private_key_permissions(path: str) -> AdapterResult:
    """本地私钥权限 ``600`` 校验；过宽即 ``PERM_DENIED``（§5 凭据安全）。"""
    try:
        info = os.stat(path)
    except OSError as exc:
        return AdapterResult.failed(
            ErrorCode.PERM_DENIED,
            f"私钥文件不可访问：{path}",
            raw=str(exc),
        )
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        return AdapterResult.failed(
            ErrorCode.PERM_DENIED,
            f"私钥文件权限过宽（{mode:o}，须为 600）：{path}（§5）",
        )
    return AdapterResult.ok(message=f"私钥权限合规：{path}")
