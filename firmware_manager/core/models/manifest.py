"""``FirmwareManifest`` 数据模型（PRD §10.2，V1.1 重写）——硬约束 3 / 9。

**Manifest 只声明数据与能力，不携带任何命令**（§9 决策 D1）：

* 升级/校验的命令模板、参数拼装、输出解析、版本提取一律在 Adapter 代码内；
* 本 Schema ``extra="forbid"`` —— 出现 ``command`` / ``verify_command`` / ``script`` 等键**直接拒绝加载**，
  消除"一份 YAML 即可在目标机执行任意命令"的注入与供应链风险；
* ``params`` 只能是键值，含 shell 元字符即 fail-fast（§28 恶意输入用例）。

**fail-fast**：Schema 不合法的 Manifest 禁止进入匹配与升级（§10.2 强化 ①）。
"""

from __future__ import annotations

import re
from typing import Any, Final

from pydantic import Field, field_validator, model_validator
from typing_extensions import Self

from ...constants import (
    SHA256_PATTERN,
    Activation,
    BootBlockPolicyLiteral,
    Component,
    ControllerMode,
    DeviceType,
    RiskLevel,
    RollbackClass,
    SlotKeyLiteral,
)
from ...versioning import is_parsable_version, version_compare
from .base import FrozenSchemaModel

__all__ = [
    "FirmwareManifest",
    "Identity",
    "PciIdentity",
    "RollbackSpec",
    "SUPPORTED_MANIFEST_VERSIONS",
]

SUPPORTED_MANIFEST_VERSIONS: Final[frozenset[int]] = frozenset({1})

#: 任何"可执行语义"的键名都不允许出现在 Manifest 任意层级（§9 D1 / §28）。
FORBIDDEN_MANIFEST_KEYS: Final[frozenset[str]] = frozenset(
    {
        "command",
        "commands",
        "cmd",
        "shell",
        "script",
        "exec",
        "execute",
        "hook",
        "entrypoint",
        "verify_command",
        "upgrade_command",
        "rollback_command",
        "args",
        "argv",
        "pipeline",
    }
)

_SHELL_METACHARS: Final[re.Pattern[str]] = re.compile(r"[;&|`$><\n\r]|\$\(|&&|\|\|")
_HEX4: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{4}$")


def _reject_executable_keys(node: Any, *, path: str = "$") -> None:
    """递归扫描禁用键名；命中即抛 :class:`ValueError`（由 pydantic 包成校验失败）。"""
    if isinstance(node, dict):
        for key, value in node.items():
            key_text = str(key).strip().lower().replace("-", "_")
            if key_text in FORBIDDEN_MANIFEST_KEYS:
                msg = f"{path}.{key} 不允许出现在 Manifest 中：命令一律归属 Adapter 代码（§9 D1）"
                raise ValueError(msg)
            _reject_executable_keys(value, path=f"{path}.{key}")
    elif isinstance(node, list | tuple):
        for index, item in enumerate(node):
            _reject_executable_keys(item, path=f"{path}[{index}]")


class _ManifestSection(FrozenSchemaModel):
    pass


class PciIdentity(_ManifestSection):
    """§2.2 匹配优先级第 1–3 级：Vendor / Device / Subsystem。"""

    vendor: str = Field(pattern=r"^[0-9a-fA-F]{4}$")
    device: str = Field(pattern=r"^[0-9a-fA-F]{4}$")
    subvendor: str | None = None
    subdevice: str | None = None

    @field_validator("subvendor", "subdevice")
    @classmethod
    def _hex4(cls, value: str | None) -> str | None:
        if value is not None and not _HEX4.match(value):
            msg = f"必须是 4 位十六进制：{value!r}"
            raise ValueError(msg)
        return value


class Identity(_ManifestSection):
    """与 §2.2 六级优先级逐条对应；缺字段即匹配能力退化。"""

    pci: tuple[PciIdentity, ...] = ()
    board_ids: tuple[str, ...] = ()
    psids: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    controller_modes: tuple[ControllerMode, ...] = Field(
        default=(ControllerMode.RAID,), description="IT 模式须用另一份 Manifest（§2.2）"
    )
    product_hints: tuple[str, ...] = Field(default=(), description="仅辅助，禁止作为唯一命中依据")

    @model_validator(mode="after")
    def _at_least_one_identity(self) -> Self:
        if not (self.pci or self.board_ids or self.psids or self.models):
            msg = "identity 至少需要一个可判定身份（PCI / board / PSID / model）"
            raise ValueError(msg)
        return self


class VersionSpec(_ManifestSection):
    """版本提取唯一实现约定（§10.2 / §9 ``extract_firmware_version`` 共用，禁止三处各写正则）。"""

    field: str = Field(min_length=1, description="取值字段名（人读），如 'FW Package'")
    regex: str = Field(
        min_length=1, description="提取正则，Discovery / Verify / Verify-Rollback 共用"
    )
    boot_block_policy: BootBlockPolicyLiteral = "ignore"

    @field_validator("regex")
    @classmethod
    def _regex_must_compile_with_one_group(cls, value: str) -> str:
        try:
            compiled = re.compile(value)
        except re.error as exc:
            msg = f"version.regex 不可编译：{exc}"
            raise ValueError(msg) from exc
        if compiled.groups != 1:
            msg = f"version.regex 必须且只能含 1 个捕获组，当前 {compiled.groups} 个"
            raise ValueError(msg)
        return value


class FirmwareSpec(_ManifestSection):
    file: str = Field(min_length=1)
    sha256: str = Field(pattern=SHA256_PATTERN)


class UpgradeParams(_ManifestSection):
    """**仅参数，无命令**（§10.2）。"""

    slot_key: SlotKeyLiteral = "pci_address"
    no_backup_image: bool = False
    extra: dict[str, str] = Field(default_factory=dict)

    @field_validator("extra")
    @classmethod
    def _no_shell_metachars(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if _SHELL_METACHARS.search(str(item)) or _SHELL_METACHARS.search(str(key)):
                msg = f"upgrade.params 含可疑可执行片段：{key}={item!r}（§28 恶意输入 fail-fast）"
                raise ValueError(msg)
        return value


class UpgradeSpec(_ManifestSection):
    tool: str = Field(min_length=1)
    #: 工具版本下限 —— **仅作记录，不参与任何判定**（用户口径，2026-09-30）。
    #:
    #: 现在的口径是：厂商工具只要求**存在且可用**（``detect()`` 能跑通），
    #: 不与本字段比较高低。原 ``check_tool_version`` 全仓零调用，
    #: ``PREFLIGHT_ITEMS`` 里的 ``tool_min_version`` 也从未被接线 —— 两者均已停用
    #: （注释保留，见 ``adapters/linkdata/raid.py`` 与 ``core/preflight/checks.py``）。
    #:
    #: 字段保留且可缺省：既有固件仓库的 ``manifest.yaml`` 都写着它，删字段会让整仓拒载。
    min_tool_version: str = Field(
        default="1.0.0",
        min_length=1,
        description="工具版本下限：仅作记录，不参与判定（2026-09-30 口径）；工具只要求存在且可用",
    )
    tool_sha256: str | None = Field(
        default=None, pattern=SHA256_PATTERN, description="随包下发工具副本的哈希"
    )
    params: UpgradeParams = Field(default_factory=UpgradeParams)

    @field_validator("min_tool_version")
    @classmethod
    def _version_parsable(cls, value: str) -> str:
        if not is_parsable_version(value):
            msg = f"min_tool_version 不可解析：{value!r}（禁止字符串比较兜底，§2.3）"
            raise ValueError(msg)
        return value


class VerifySpec(_ManifestSection):
    expected_version: str = Field(min_length=1)


class RollbackSpec(_ManifestSection):
    """§10.2 / §10.3 能力声明（**该能力已停用，2026-09-29**）。

    该段保留在 Schema 里只为兼容既有固件仓库的 ``manifest.yaml``（它们仍写着它），
    新写的 manifest **可以不写** —— 缺省即 ``supported=false``，
    与当前版本的执行行为一致。
    """

    supported: bool = False
    rollback_class: RollbackClass = RollbackClass.C
    prefer_backup_bank: bool = False
    firmware_file: str | None = None
    version: str | None = None
    sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)

    @model_validator(mode="after")
    def _declaration_must_be_coherent(self) -> Self:
        if not self.supported:
            if self.rollback_class is not RollbackClass.C:
                msg = "rollback.supported=false 时 rollback_class 必须是 C（§10.3）"
                raise ValueError(msg)
            return self
        if self.rollback_class is RollbackClass.C:
            msg = "rollback.supported=true 时 rollback_class 不得为 C（§10.3）"
            raise ValueError(msg)
        has_repo_image = bool(self.firmware_file and self.version and self.sha256)
        if not (has_repo_image or self.prefer_backup_bank):
            msg = (
                "声明 supported=true 但既无仓库镜像（firmware_file+version+sha256）"
                "也未声明 prefer_backup_bank：将退化为类型 C，请显式声明 supported=false"
            )
            raise ValueError(msg)
        if self.version and not is_parsable_version(self.version):
            msg = f"rollback.version 不可解析：{self.version!r}"
            raise ValueError(msg)
        return self


class FirmwareManifest(FrozenSchemaModel):
    """``manifest.yaml``（§10.2）—— 只声明数据与能力。"""

    manifest_version: int = 1
    id: str = Field(min_length=1, max_length=128)
    vendor: str = Field(min_length=1)
    device_type: DeviceType
    adapter: str = Field(
        min_length=1, description="绑定 Adapter 类名；命令与解析由该代码提供（§9 D1）"
    )
    #: **升级组件**（组件化升级，2026-10-15）。缺省 ``firmware`` —— 既有仓库的
    #: ``manifest.yaml`` 一个都不改，匹配/计划/执行逐字不变。
    #:
    #: 为什么必须是 Manifest 上的数据：同一张卡同时存在"固件主体"与"CPLD"两份包时，
    #: 匹配必须先按组件分区，否则两份包会互相把对方打成 ``AMBIGUOUS_FIRMWARE_MATCH``
    #: 硬阻断（歧义判定只在**同一组件内**进行）。命令仍然不在这里 —— 见
    #: :data:`FORBIDDEN_MANIFEST_KEYS`。
    component: Component = Field(
        default=Component.FIRMWARE,
        description="升级组件 firmware（缺省）| cpld；同组件内才判歧义",
    )

    identity: Identity
    target_version: str = Field(min_length=1)
    version: VersionSpec
    firmware: FirmwareSpec
    upgrade: UpgradeSpec
    verify: VerifySpec
    #: 能力声明（已停用，2026-09-29）：该段可省略，缺省即"不支持"。
    rollback: RollbackSpec = Field(default_factory=RollbackSpec)

    reboot_required: bool = Field(
        default=False, description="true 时须走 §17.3 重启风险确认 + §14 双通道探测"
    )
    #: **生效方式**（2026-10-12 新增，可选）。与 `reboot_required` 描述同一件事，
    #: 区别只在粒度：这里能区分"重启就够了"、"必须断电冷启动"（平台带外下发）与
    #: "必须 AC 完全掉电"（2026-10-23，平台不下发任何命令、等现场拔电）。**缺省即未声明**，
    #: 由 :attr:`effective_activation` 按 `reboot_required` 推导 —— 既有仓库的
    #: `manifest.yaml` 一个都不改也照常工作。
    #:
    #: ⚠️ 它**不驱动"要不要重启"**：那是操作员在第 2 步的决定（§17.3 选择优先）。
    #: 它只用于升级后校验时回答"'刷完版本没变'是不是预期"。
    activation: Activation | None = Field(
        default=None,
        description=(
            "固件生效方式 hot_apply / reboot_required / power_cycle_required / "
            "ac_power_cycle_required；缺省按 reboot_required 推导"
            "（只影响校验提示与执行期冷启动方式，不驱动是否重启）"
        ),
    )
    risk_level: RiskLevel = RiskLevel.MEDIUM

    @property
    def effective_activation(self) -> Activation:
        """实际生效方式：显式 `activation` 优先，缺省按 `reboot_required` 推导。

        **为什么必须保留推导**：库内既有 `manifest.yaml` 都只写
        `reboot_required`（2026-10-12 才引入本字段）。不回落到它，那些包就成了
        "未声明生效方式"，升级后版本校验又会退回一句没有下一步的"版本不匹配"。
        推导只影响**提示与归因口径**，不参与任何执行分支。
        """
        if self.activation is not None:
            return self.activation
        return Activation.REBOOT_REQUIRED if self.reboot_required else Activation.HOT_APPLY

    #: 加载期由 Firmware Repository 写入（MANIFESTS.sha256 校验结果），不参与业务匹配。
    source_path: str | None = None
    repo_hash: str | None = Field(default=None, pattern=SHA256_PATTERN)

    @model_validator(mode="before")
    @classmethod
    def _reject_any_executable_key(cls, data: Any) -> Any:
        if isinstance(data, dict):
            _reject_executable_keys(data)
        return data

    @model_validator(mode="after")
    def _schema_must_be_coherent(self) -> Self:
        if self.manifest_version not in SUPPORTED_MANIFEST_VERSIONS:
            msg = (
                f"不支持的 manifest_version={self.manifest_version}，"
                f"本版本支持 {sorted(SUPPORTED_MANIFEST_VERSIONS)}（§10.2 向前兼容）"
            )
            raise ValueError(msg)
        if not is_parsable_version(self.target_version):
            msg = f"target_version 不可解析：{self.target_version!r}（§2.3 fail-closed）"
            raise ValueError(msg)
        # `activation` 与 `reboot_required` 描述同一件事，声明矛盾即 fail-fast：
        # 两个字段各说各话时，"这份固件要不要重启激活"就没有可信答案 ——
        # §11.4 的风险分级读前者、校验归因读后者，矛盾会同时污染两处结论。
        if self.activation is not None:
            needs_activation = self.activation is not Activation.HOT_APPLY
            if needs_activation != self.reboot_required:
                msg = (
                    f"activation={self.activation.value} 与 reboot_required="
                    f"{str(self.reboot_required).lower()} 矛盾：两者描述同一件事"
                    "（这份固件是否需要重启激活）。请把 reboot_required 一并改为 "
                    f"{'true' if needs_activation else 'false'}（§11.4 风险分级按它取值）"
                )
                raise ValueError(msg)
        if version_compare(self.verify.expected_version, self.target_version).order != 0:
            msg = (
                f"verify.expected_version({self.verify.expected_version}) 与 "
                f"target_version({self.target_version}) 规范化后不等（须用 version_compare 判定）"
            )
            raise ValueError(msg)
        return self
