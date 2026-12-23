"""Inventory 加载（PRD §7）：YAML → :class:`~firmware_manager.core.models.host.Host`。

* ``enabled`` 是**纳管开关**（false → scan 不连接、plan 不生成 Task），
  **不是运行时范围选择手段**；运行时选主机一律 ``--hosts`` / ``--host-file``（§7 语义澄清）；
* 凭据来源优先级：**清单里的显式字段** → 主机级环境变量 → 通用环境变量（见
  :meth:`InventoryLoader.resolve_credentials`）；无论来自哪里，凭据一律 :class:`SecretStr`，
  禁止写入日志 / 报告 / 数据库（约束 12）；
* ``password`` / ``bmc_password`` 允许**明文**写在清单里（**非必填**，现场便利，
  2026-10-14 用户批准 BMC 与 SSH 同级别），加载时会给出提醒：清单文件必须自行保护
  （权限 600、不入版本库），且 BMC 凭据与 ``bmc_credentials_env`` 并存时后者优先。
  其余凭据形态（token / secret / api_key …）仍一律 fail-fast —— 那些键没有对应的 Host
  字段，写进去只会是"以为生效了"的半吊子做法；
* 主机密钥指纹须预置白名单，禁止运行时自动信任未知主机。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Final

import yaml
from pydantic import SecretStr, ValidationError

from ..core.models.host import Host, InventoryDocument
from ..errors import InventoryError

__all__ = ["InventoryLoader", "resolve_host_subset"]

#: Inventory 里指向环境变量的键（**值必须是变量名**，凭据本身禁止入清单，§7 / 约束 12）。
_ENV_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: 清单里**允许**明文的凭据键（SSH 与 BMC 各一个，2026-10-14）。明文密码是**非必填**的
#: 便利通道，适合"现场只有一台跳板机、不想配环境变量"的场景；生产仍推荐环境变量或私钥。
_ALLOWED_PLAINTEXT_KEYS: Final[frozenset[str]] = frozenset({"password", "bmc_password"})

#: 其余凭据形态：命中即说明把凭据明文写进清单了，一律 fail-fast。
_PLAINTEXT_SECRET_KEYS: Final[frozenset[str]] = frozenset(
    {"passwd", "secret", "token", "apikey", "api_key", "private_key_content"}
)


class InventoryLoader:
    """``inventory/hosts.yaml`` 加载器。"""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._warnings: list[str] = []

    @property
    def path(self) -> Path:
        return self._path

    @property
    def warnings(self) -> tuple[str, ...]:
        """加载 / 解析过程中产生的**非阻断**提醒（明文密码、缺凭据等）。

        刻意不做成异常：这些情况不阻止发现与规划（``scan --dry-run`` 仍应能跑），
        但必须让操作者看见 —— 静默地"用上了明文密码"是最糟的结果。
        """
        return tuple(self._warnings)

    def load(self) -> InventoryDocument:
        """解析 + Schema 校验；host_id 重复 / 凭据明文 / 目录键非法 → :class:`InventoryError`。"""
        self._warnings.clear()
        if not self._path.is_file():
            msg = f"主机清单不存在：{self._path}（§7）"
            raise InventoryError(msg)
        try:
            raw = yaml.safe_load(self._path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            msg = f"主机清单 YAML 解析失败：{self._path}：{exc}"
            raise InventoryError(msg) from exc
        if not isinstance(raw, dict):
            msg = f"主机清单顶层必须是映射（含 hosts 列表）：{self._path}"
            raise InventoryError(msg)

        self._reject_plaintext_secrets(raw)

        try:
            document = InventoryDocument.model_validate(raw)
        except ValidationError as exc:
            msg = f"主机清单 Schema 校验失败：{exc}"
            raise InventoryError(msg) from exc
        return document

    def _reject_plaintext_secrets(self, raw: dict) -> None:
        """凭据明文策略（§7 / 约束 12）。

        ``password`` / ``bmc_password`` 放行并留一条提醒；其余凭据形态（token / secret / api_key …）
        仍然 fail-fast —— 它们没有对应的 Host 字段，放行只会让人以为"配上了"。
        """
        hosts = raw.get("hosts")
        if not isinstance(hosts, list):
            return
        plaintext_hosts: list[str] = []
        plaintext_keys: set[str] = set()
        for index, entry in enumerate(hosts):
            if not isinstance(entry, dict):
                continue
            host_label = str(entry.get("id") or entry.get("host_id") or f"#{index}")
            for key in entry:
                normalized = str(key).strip().lower().replace("-", "_")
                if normalized in _ALLOWED_PLAINTEXT_KEYS:
                    plaintext_hosts.append(host_label)
                    plaintext_keys.add(normalized)
                    continue
                if normalized in _PLAINTEXT_SECRET_KEYS:
                    msg = (
                        f"主机 {host_label} 在清单中明文填写了凭据字段 {key!r}："
                        "该字段没有对应的主机属性，凭据只能来自 password 字段 / 环境变量 / 密钥文件"
                        "（§5 / 约束 12）"
                    )
                    raise InventoryError(msg)
        if plaintext_hosts:
            hosts_label = ", ".join(dict.fromkeys(plaintext_hosts))
            keys_label = "、".join(sorted(plaintext_keys))
            self._warnings.append(
                f"清单 {self._path} 中 {len(dict.fromkeys(plaintext_hosts))} 台主机（{hosts_label}）"
                f"使用了明文凭据字段（{keys_label}）；请确保该文件权限为 600 且未纳入版本库，"
                "生产环境建议改用环境变量或私钥（§5 / §7）"
            )

    def resolve_credentials(self, host: Host) -> Host:
        """把清单明文与环境变量凭据解析进 ``SecretStr`` 字段（不进日志、不进报告）。

        解析顺序（**显式字段优先**，环境变量只补空缺）：

        1. 清单里已写的 ``password`` / ``private_key`` / ``private_key_path``；
        2. 主机级环境变量 ``FWMANAGER_<HOST_ID>_PASSWORD``（如 ``FWMANAGER_SRV001_PASSWORD``）；
        3. 通用环境变量 ``FWMANAGER_SSH_PASSWORD`` / ``FWMANAGER_SSH_PRIVATE_KEY``。

        幂等：已解析过的 Host 再次传入结果不变。
        """
        updates: dict[str, object] = {}

        if host.password is None:
            env_name = f"FWMANAGER_{_env_slug(host.id)}_PASSWORD"
            password = os.environ.get(env_name) or os.environ.get("FWMANAGER_SSH_PASSWORD")
            if password:
                updates["password"] = SecretStr(password)

        if host.private_key is None and not host.private_key_path:
            private_key = os.environ.get("FWMANAGER_SSH_PRIVATE_KEY")
            if private_key:
                updates["private_key"] = SecretStr(private_key)

        if host.private_key_path and not Path(host.private_key_path).is_file():
            msg = f"主机 {host.id} 的私钥文件不存在：{host.private_key_path}"
            raise InventoryError(msg)

        return host.model_copy(update=updates) if updates else host

    def resolve_all(self, document: InventoryDocument) -> InventoryDocument:
        """批量解析凭据并回填端口等缺省值（scan / upgrade 进入连接前调用一次）。

        **必须被调用**：不做这一步，清单里的环境变量引用永远不会生效，
        SSH 层只会报 ``AUTH_FAILED``（"未提供任何 SSH 凭据"），而清单看上去"写得好好的"。
        """
        resolved: list[Host] = []
        missing: list[str] = []
        for host in document.hosts:
            item = self.resolve_credentials(host)
            if item.password is None and item.private_key is None and not item.private_key_path:
                missing.append(item.id)
            resolved.append(item)
        if missing:
            self._warnings.append(
                "以下主机未解析到任何 SSH 凭据（连接时会报 AUTH_FAILED）："
                f"{', '.join(missing)}；请在清单里写 password，或设置环境变量 "
                "FWMANAGER_<主机ID>_PASSWORD / FWMANAGER_SSH_PASSWORD（§5）"
            )
        return document.model_copy(update={"hosts": resolved})

    def known_hosts_path(self) -> Path | None:
        """仓库同目录下的 ``known_hosts``（存在才返回；指纹白名单的主要来源是 Host 字段）。"""
        candidate = self._path.parent / "known_hosts"
        return candidate if candidate.is_file() else None


def resolve_host_subset(
    document: InventoryDocument,
    *,
    hosts: tuple[str, ...] = (),
    host_file: Path | None = None,
) -> tuple[str, ...]:
    """``--hosts`` 与 ``--host-file`` 求交（二者互斥，§21.1）；未知 host_id 即报错，不静默忽略。"""
    from_hosts = tuple(hosts)
    from_file: tuple[str, ...] = ()
    if host_file is not None:
        path = Path(host_file)
        if not path.is_file():
            msg = f"--host-file 指定的文件不存在：{path}"
            raise InventoryError(msg)
        from_file = tuple(
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        )

    if from_hosts and from_file:
        # 求交：两边都指定时取交集，避免"文件里多写的机器被意外纳入"
        selected = tuple(h for h in from_hosts if h in set(from_file))
    else:
        selected = from_hosts or from_file

    known = {host.id for host in document.hosts}
    unknown = sorted(set(selected) - known)
    if unknown:
        msg = f"以下 host_id 不在主机清单中（禁止静默忽略）：{unknown}"
        raise InventoryError(msg)
    if not selected:
        return document.host_ids(only_enabled=True)

    # 范围选择只看 --hosts / --host-file；enabled=false 是纳管开关，不在此处一刀切过滤
    return tuple(dict.fromkeys(selected))


def _env_slug(host_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", host_id).upper()
