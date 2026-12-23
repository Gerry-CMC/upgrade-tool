"""主机清单的安全读写（PRD §7）—— **小白改主机清单的唯一入口**。

为什么需要这一层：

* 清单是 YAML，缩进与字段拼写错了要到 ``scan`` 才炸，而报错信息是
  "Schema 校验失败：…" 这种面向开发者的文本，运维看不懂；
* 直接改文件没有备份，改坏了只能靠记忆恢复；
* 主机 ID 是 SQLite 主键与 ``backup/`` ``logs/`` 的目录键（§7 R46），
  改错一个字符就会让历史 Job 与回滚固件对不上。

因此本模块把"改清单"收敛成四个动作（增 / 改 / 删 / 启停），并且：

1. **先校验后落盘**：写回前用 :class:`InventoryDocument` 过一遍 Schema，
   不合法就一个字节都不写（绝不留半份文件）；
2. **自动备份**：默认在同目录留 ``hosts.yaml.bak``（只保留上一版，够回滚一次误操作）；
3. **就地改字典**：已有机器的其它字段（BMC、私钥路径、注释）原样保留，
   不会因为"改一个 IP"把其余配置洗掉。

**不做的事**：不猜密码、不自动发现主机。凭据只有操作者自己知道，
自动"补一个默认密码"是最坏的设计。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..core.models.host import Host, InventoryDocument
from ..errors import InventoryError

__all__ = ["HostDraft", "InventoryEditor"]

#: 备份后缀（只留一版：清单改动频率低，多版本备份只会制造"该恢复哪个"的困惑）。
BACKUP_SUFFIX = ".bak"


@dataclass(frozen=True, slots=True)
class HostDraft:
    """一台主机的可编辑字段（**凭据可选**：不填走环境变量 / 私钥）。

    ``bmc_password`` 是**明文口令**（2026-10-14 用户批准，与 SSH ``password``
    同级别）：只随清单保存，不进日志 / 报告 / DB；界面与导出一律不回显、
    留空即保持原样。与 ``bmc_credentials_env`` 并存时后者优先（见 ``Host.bmc_login``）。
    """

    id: str
    address: str
    username: str = "root"
    hostname: str | None = None
    port: int = 22
    password: str | None = None
    enabled: bool = True
    product_hint: str | None = None
    bmc_address: str | None = None
    bmc_username: str | None = None
    bmc_password: str | None = None

    def to_entry(self) -> dict[str, Any]:
        """转成清单条目；``None`` 字段一律不写（避免生成 ``hostname: null`` 这类噪声）。"""
        entry: dict[str, Any] = {
            "id": self.id.strip(),
            "address": self.address.strip(),
            "username": self.username.strip(),
            "port": int(self.port),
            "enabled": bool(self.enabled),
        }
        if self.hostname and self.hostname.strip():
            entry["hostname"] = self.hostname.strip()
        if self.password:
            entry["password"] = self.password
        if self.product_hint and self.product_hint.strip():
            entry["product_hint"] = self.product_hint.strip()
        # BMC：留空 = 不写该键（upsert 合并时会保留清单里原有的值）。
        if self.bmc_address and self.bmc_address.strip():
            entry["bmc_address"] = self.bmc_address.strip()
        if self.bmc_username and self.bmc_username.strip():
            entry["bmc_username"] = self.bmc_username.strip()
        # 明文口令：只在本次真的填了才写；不填不会把已有口令洗掉。
        if self.bmc_password:
            entry["bmc_password"] = self.bmc_password
        return entry


class InventoryEditor:
    """``inventory/hosts.yaml`` 的读改写（内存态 → 校验 → 落盘）。"""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._raw: dict[str, Any] = {"hosts": []}
        if self._path.is_file():
            try:
                loaded = yaml.safe_load(self._path.read_text(encoding="utf-8"))
            except yaml.YAMLError as exc:
                msg = f"主机清单 YAML 解析失败：{self._path}：{exc}"
                raise InventoryError(msg) from exc
            if isinstance(loaded, dict):
                self._raw = loaded
            elif loaded is not None:
                msg = f"主机清单顶层必须是映射（含 hosts 列表）：{self._path}"
                raise InventoryError(msg)
        self._raw.setdefault("hosts", [])
        if not isinstance(self._raw["hosts"], list):
            msg = f"主机清单的 hosts 必须是列表：{self._path}"
            raise InventoryError(msg)

    # ---------------- 读 ----------------
    @property
    def path(self) -> Path:
        return self._path

    def entries(self) -> list[dict[str, Any]]:
        """原始条目（保持清单里的字段原样，含本编辑器不认识的进阶字段）。"""
        return [item for item in self._raw["hosts"] if isinstance(item, dict)]

    def drafts(self) -> list[HostDraft]:
        """转成可编辑草稿（缺字段走缺省值，便于表单直接填充）。"""
        drafts: list[HostDraft] = []
        for entry in self.entries():
            drafts.append(
                HostDraft(
                    id=str(entry.get("id") or entry.get("host_id") or ""),
                    address=str(entry.get("address") or ""),
                    username=str(entry.get("username") or "root"),
                    hostname=(str(entry["hostname"]) if entry.get("hostname") else None),
                    port=int(entry.get("port") or 22),
                    password=(str(entry["password"]) if entry.get("password") else None),
                    enabled=bool(entry.get("enabled", True)),
                    product_hint=(
                        str(entry["product_hint"]) if entry.get("product_hint") else None
                    ),
                    bmc_address=(str(entry["bmc_address"]) if entry.get("bmc_address") else None),
                    bmc_username=(
                        str(entry["bmc_username"]) if entry.get("bmc_username") else None
                    ),
                    bmc_password=(
                        str(entry["bmc_password"]) if entry.get("bmc_password") else None
                    ),
                )
            )
        return drafts

    def get(self, host_id: str) -> dict[str, Any] | None:
        for entry in self.entries():
            if str(entry.get("id") or entry.get("host_id")) == host_id:
                return entry
        return None

    # ---------------- 写 ----------------
    def upsert(self, draft: HostDraft) -> str:
        """新增或覆盖一台主机（按 ``id`` 定位）。返回 ``"created"`` / ``"updated"``。

        **先校验后提交**：不合法的草稿不会被写进内存态。否则一次填错的输入
        会让编辑器进入"半截状态"，后续每次保存都失败，而界面上看不出是哪一步坏的。
        """
        payload = draft.to_entry()
        if not payload["id"]:
            msg = "主机 ID 不能为空（它是日志/备份目录键，§7 R46）"
            raise InventoryError(msg)
        if not payload["address"]:
            msg = f"主机 {payload['id']} 的 IP/地址不能为空"
            raise InventoryError(msg)

        hosts = list(self._raw["hosts"])
        for index, entry in enumerate(hosts):
            if (
                isinstance(entry, dict)
                and str(entry.get("id") or entry.get("host_id")) == payload["id"]
            ):
                merged = dict(entry)
                merged.update(payload)
                candidate = hosts.copy()
                candidate[index] = merged
                self._commit(candidate)
                return "updated"

        self._commit(hosts + [payload])
        return "created"

    def remove(self, host_id: str) -> bool:
        """删除一台主机；不存在返回 ``False``（不抛错，方便"删了就算了"的交互）。"""
        hosts = list(self._raw["hosts"])
        for index, entry in enumerate(hosts):
            if isinstance(entry, dict) and str(entry.get("id") or entry.get("host_id")) == host_id:
                del hosts[index]
                # 清空清单本身不在这里判错：允许"删光了再逐个加回来"，
                # 空清单的问题留给 save() —— 那时才是真的要落盘。
                if hosts:
                    self._commit(hosts)
                else:
                    self._raw["hosts"] = hosts
                return True
        return False

    def set_enabled(self, host_id: str, enabled: bool) -> bool:
        """纳管开关（``false`` → scan 不连接、plan 不生成 Task，§7）。"""
        entry = self.get(host_id)
        if entry is None:
            return False
        candidate = list(self._raw["hosts"])
        for index, item in enumerate(candidate):
            if item is entry:
                updated = dict(entry)
                updated["enabled"] = bool(enabled)
                candidate[index] = updated
                self._commit(candidate)
                return True
        entry["enabled"] = bool(enabled)
        return True

    def _commit(self, hosts: list[Any]) -> None:
        """校验通过才提交；不合法时原样抛出，内存态保持不变。"""
        candidate = dict(self._raw)
        candidate["hosts"] = hosts
        self._validate_raw(candidate)
        self._raw["hosts"] = hosts

    def save(self, *, backup: bool = True) -> Path:
        """校验 + 写回。返回备份路径（``backup=False`` 或无需备份时返回主路径）。"""
        self._validate()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        backup_path = self._path.with_name(self._path.name + BACKUP_SUFFIX)
        if backup and self._path.is_file():
            shutil.copy2(self._path, backup_path)
        text = yaml.safe_dump(
            self._raw, allow_unicode=True, sort_keys=False, default_flow_style=False
        )
        # ``newline=""``：主机清单按 LF 落盘，跨平台字节一致（见仓库根 .gitattributes）
        self._path.write_text(text, encoding="utf-8", newline="")
        return backup_path if backup and backup_path.is_file() else self._path

    # ---------------- 校验 ----------------
    def validate(self) -> tuple[str, ...]:
        """返回错误列表（空元组 = 合法）。供界面在保存前把问题一次说清。"""
        try:
            self._validate()
        except InventoryError as exc:
            return (str(exc),)
        return ()

    def _validate(self) -> InventoryDocument:
        if not self._raw["hosts"]:
            msg = "主机清单至少要有一台主机（空清单会让 scan 直接无事可做）"
            raise InventoryError(msg)
        return self._validate_raw(self._raw)

    @staticmethod
    def _validate_raw(raw: dict[str, Any]) -> InventoryDocument:
        try:
            return InventoryDocument.model_validate(raw)
        except Exception as exc:
            msg = f"主机清单校验失败：{exc}"
            raise InventoryError(msg) from exc

    def hosts(self) -> list[Host]:
        """校验通过后的 :class:`Host` 列表（供调用方做进一步检查，如凭据是否齐备）。"""
        return list(self._validate().hosts)


def draft_from_host(host: Host) -> HostDraft:
    """:class:`Host` → :class:`HostDraft`（凭据**不**带出，避免界面回显明文密码）。"""
    return HostDraft(
        id=host.id,
        address=host.address,
        username=host.username,
        hostname=host.hostname,
        port=host.port,
        password=None,
        enabled=host.enabled,
        product_hint=host.product_hint,
        bmc_address=host.bmc_address,
        bmc_username=host.bmc_username,
        # 明文口令与 password 一样**不带出**（界面/导出都不回显）。
        bmc_password=None,
    )
