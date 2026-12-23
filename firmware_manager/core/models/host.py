"""``Host`` 主机模型（PRD §7）。

``host_id`` 是主机在平台内的唯一身份：SQLite 主键、``backup/<job>/<host_id>/``、
``logs/<job>/<host_id>/``、报告与 CLI 输出的机器字段一律用它（§7 R46）。
``address``（IP）**仅作连接与展示**，禁止作为任何产物目录键或关联键。

凭据（密码 / 私钥 / BMC）禁止写入日志（约束 12）：一律 :class:`SecretStr`。
"""

from __future__ import annotations

import os
import re
from typing import Final

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from typing_extensions import Self

from ...constants import PATH_SAFE_ID_PATTERN
from ...identity import assert_path_safe, validate_host_id
from .base import FrozenSchemaModel

__all__ = ["Host", "InventoryDocument"]

_ENV_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PATH_SAFE_RE: Final[re.Pattern[str]] = re.compile(PATH_SAFE_ID_PATTERN)


class Host(FrozenSchemaModel):
    """Inventory 中的一台被管 Linux 服务器（Target 侧无 Agent）。"""

    id: str = Field(
        validation_alias=AliasChoices("id", "host_id"),
        serialization_alias="host_id",
        description="全局唯一主机标识：DB 主键、日志/备份目录键、报告列",
    )
    hostname: str | None = Field(
        default=None,
        max_length=253,
        description="主机名，**可选**，仅用于展示；不填时一切展示回落到 host_id",
    )
    address: str = Field(min_length=1, description="仅作连接与展示用途")
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(
        min_length=1, max_length=64, description="生产建议最小权限账号 + 受限 sudo"
    )

    # ---- 凭据：SecretStr，repr/序列化均为 **，禁止进日志（§5 / §19）----
    password: SecretStr | None = Field(default=None, repr=False)
    private_key: SecretStr | None = Field(
        default=None,
        repr=False,
        description="私钥内容或受控引用；禁止把裸私钥文本写入任何产物",
    )
    private_key_path: str | None = Field(
        default=None, description="私钥文件路径（本地权限须为 600）"
    )
    known_hosts_fingerprint: str | None = Field(
        default=None, description="主机密钥指纹白名单（§7）"
    )

    product_hint: str | None = Field(
        default=None, description="仅辅助匹配，禁止作为唯一命中依据（§2.2）"
    )
    enabled: bool = Field(
        default=True, description="纳管开关：false → scan 不连接、plan 不生成 Task"
    )

    # ---- 带外通道：只读存活探测 + 由主控带外下发掉电重启（2026-10-14 修订，§5 D3）----
    #      带外**写**只允许 chassis power cycle（唯一实现在 core/oob_power.py）。
    bmc_address: str | None = Field(
        default=None,
        validation_alias=AliasChoices("bmc_address", "bmc_ip"),
        description="BMC 带外地址（IP）；允许只配地址做带外 ping，不强制配凭据",
    )
    bmc_username: str | None = Field(default=None, max_length=64, description="BMC 登录账号")
    #: BMC 明文口令随清单保存（2026-10-14 用户批准，与 SSH ``password`` 同级别）。
    #: 环境变量 ``bmc_credentials_env`` 与它**并存时环境变量优先**（见 :meth:`bmc_login`）。
    #: 绝不写入 DB / 日志 / 报告 / 不进 argv；Excel 导出与模板一律留空（§19.1）。
    bmc_password: SecretStr | None = Field(default=None, repr=False)
    bmc_credentials_env: str | None = Field(
        default=None, description="BMC 凭据所在**环境变量名**；与 bmc_password 并存时优先"
    )

    @field_validator("hostname")
    @classmethod
    def _blank_hostname_as_absent(cls, value: str | None) -> str | None:
        """``hostname`` 是可选字段：空串 / 纯空白一律按"没填"处理。

        清单常由脚本批量生成（``hostname: ""`` 很常见）。为这种形态报错等于
        逼运维造假数据；展示侧本来就走 :attr:`display_name` 回落，空值无害。
        """
        if value is None:
            return None
        return value.strip() or None

    @field_validator("id")
    @classmethod
    def _validate_host_id(cls, value: str) -> str:
        return validate_host_id(value)

    @field_validator("address")
    @classmethod
    def _reject_ip_as_identity(cls, value: str) -> str:
        # 允许写主机名；若填 IP 仅用于连接，不参与任何键计算。
        return value.strip()

    @field_validator("bmc_credentials_env")
    @classmethod
    def _validate_env_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _ENV_NAME_RE.match(value):
            msg = f"bmc_credentials_env 必须是环境变量名（而非凭据本身）：{value!r}"
            raise ValueError(msg)
        if re.search(r"(?i)^(pwd|password|secret|token)\b", value):
            msg = "bmc_credentials_env 应指向环境变量名，不要以凭据值形态填写"
            raise ValueError(msg)
        return value

    def has_bmc(self) -> bool:
        """是否配置了带外通道（只判地址）。

        允许只写 ``bmc_address`` 而不配凭据 —— 带外 ping 不需要登录（2026-10-14）。
        """
        return bool(self.bmc_address)

    def bmc_login(self) -> tuple[str | None, str | None]:
        """BMC 登录凭据，**环境变量优先、明文兜底**。

        返回 (username, password | None)：
        1. bmc_credentials_env 指向的环境变量有值时取它（用户批准的优先级）；
        2. 否则回落到清单里的 bmc_password 明文；
        3. 两者都没有 → password 为 None。

        username 优先取 bmc_username；只写了环境变量名的旧清单（2026-10-13 前
        liveness 的口径）回落到"从变量名推账号"（BMC_SRV001 -> bmc_srv001）。
        **凭据解析只此一处**：liveness 探活与带外掉电都走本方法。

        本方法只做解析，绝不把口令拼进任何命令 argv（掉电：pyghmi 走进程内参数，
        ipmitool 兜底走 -f 临时文件）。
        """
        password: str | None = None
        if self.bmc_credentials_env:
            env_value = os.environ.get(self.bmc_credentials_env)
            if env_value:
                password = env_value
        if password is None and self.bmc_password is not None:
            password = self.bmc_password.get_secret_value()
        username = self.bmc_username
        if username is None and self.bmc_credentials_env:
            username = self.bmc_credentials_env.replace("_PASSWORD", "").lower() or None
        return username, password

    @property
    def host_id(self) -> str:
        """语义别名（代码与模板中优先使用本属性，不用 ``id``）。"""
        return self.id

    @property
    def display_name(self) -> str:
        """展示名：``hostname`` 是**可选**字段，未填时回落到 ``host_id``。

        展示侧一律走本属性，避免界面 / 报告里出现空的主机名列
        （"空"会被误读成"没扫到"，而实际只是清单没写）。
        """
        return self.hostname or self.id

    @property
    def path_key(self) -> str:
        """产物目录键 —— 永远是 ``host_id``，绝不可能是 IP 或 c0。"""
        return assert_path_safe(self.id, "host_id")


class InventoryDocument(FrozenSchemaModel):
    """``inventory/hosts.yaml`` 根文档。"""

    hosts: list[Host] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_host_ids(self) -> Self:
        seen: set[str] = set()
        dup: set[str] = set()
        for host in self.hosts:
            if host.id in seen:
                dup.add(host.id)
            seen.add(host.id)
        if dup:
            msg = f"host_id 必须全局唯一，重复项：{sorted(dup)}"
            raise ValueError(msg)
        return self

    @property
    def enabled_hosts(self) -> list[Host]:
        """``enabled`` 是纳管开关，不是运行时范围选择手段（运行时用 ``--hosts`` / ``--host-file``）。"""
        return [host for host in self.hosts if host.enabled]

    def host_ids(self, *, only_enabled: bool = True) -> list[str]:
        return [host.id for host in self.hosts if host.enabled or not only_enabled]
