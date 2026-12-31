"""驱动包清单（``driver.yaml``）与错误码 —— **纯数据，命令一律在 commands.py**（§9 D1）。

与固件 Manifest 同一口径：

* 出现 ``command`` / ``script`` / ``preinst`` / ``postinst`` 之类的键 → 拒绝加载
  （消除「一份 YAML 即可在目标机执行任意命令」的注入面）；
* ``package.file`` 只能是**同目录**下的文件名（不许 ``..``、不许路径分隔符）；
* 新子系统的错误码用 :class:`DriverCode`，**不进** ``constants.ErrorCode`` ——
  主报告有计数守恒与 SOFT 码集合的静态不变量（§19.3 / `force_through`），
  为一个独立子系统改那一套会连累整条固件报告链。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Final

from pydantic import Field, field_validator, model_validator
from typing_extensions import Self

from ..constants import SHA256_PATTERN
from ..core.models.base import FrozenSchemaModel
from ..versioning import is_parsable_version
from .pci import normalize_pci_id

SUPPORTED_DRIVER_SCHEMA_VERSIONS: Final[frozenset[int]] = frozenset({1})

#: 任何「可执行语义」的键名都不允许出现在 driver.yaml 任何层级（§9 D1）。
FORBIDDEN_DRIVER_KEYS: Final[frozenset[str]] = frozenset(
    {
        "command",
        "commands",
        "cmd",
        "shell",
        "script",
        "args",
        "exec",
        "execute",
        "preinst",
        "postinst",
        "prerm",
        "hook",
        "entrypoint",
    }
)


class DriverCode(StrEnum):
    """驱动子系统的失败/阻断码（**独立于** ``constants.ErrorCode``，见模块 docstring）。

    ``*_FAILED`` 类码在上传/安装之后产生；其余都是**刷写前**的阻断 ——
    阻断的结果里不允许出现「已上传过包」的痕迹（见 executor 的断言）。
    """

    HOST_UNREACHABLE = "HOST_UNREACHABLE"
    AUTH_FAILED = "AUTH_FAILED"
    HOST_PROBE_FAILED = "HOST_PROBE_FAILED"
    OS_UNSUPPORTED = "OS_UNSUPPORTED"
    PACKAGE_NOT_FOUND = "PACKAGE_NOT_FOUND"
    PACKAGE_FORMAT_MISMATCH = "PACKAGE_FORMAT_MISMATCH"
    CARD_STATE_UNKNOWN = "CARD_STATE_UNKNOWN"
    CARD_NOT_PRESENT = "CARD_NOT_PRESENT"
    #: 主机上没有**选中的产品型号**的卡（驱动支持该卡，只是本次没选它）。
    CARD_NOT_SELECTED = "CARD_NOT_SELECTED"
    PACKAGE_SHA256_MISMATCH = "PACKAGE_SHA256_MISMATCH"
    UPLOAD_FAILED = "UPLOAD_FAILED"
    BOOT_STATE_UNKNOWN = "BOOT_STATE_UNKNOWN"
    SYSTEM_ON_CARD = "SYSTEM_ON_CARD"
    DOWNGRADE_NOT_SUPPORTED = "DOWNGRADE_NOT_SUPPORTED"
    INSTALL_FAILED = "INSTALL_FAILED"
    VERIFY_VERSION_MISMATCH = "VERIFY_VERSION_MISMATCH"
    PERM_DENIED = "PERM_DENIED"
    #: 安装成功但「安装后重启」（用户显式开启）未完成：下发失败 / 未观测到离线 / 未回环。
    REBOOT_TIMEOUT = "REBOOT_TIMEOUT"


#: 中文展示名（CLI / GUI / 日志共用一份，别各写各的）。
DRIVER_CODE_LABELS: Final[dict[DriverCode, str]] = {
    DriverCode.HOST_UNREACHABLE: "主机不可达",
    DriverCode.AUTH_FAILED: "认证失败",
    DriverCode.HOST_PROBE_FAILED: "主机探测失败",
    DriverCode.OS_UNSUPPORTED: "目标机 OS 未识别",
    DriverCode.PACKAGE_NOT_FOUND: "仓库中没有匹配该 OS 的驱动包",
    DriverCode.PACKAGE_FORMAT_MISMATCH: "包格式与目标机包管理器不符",
    DriverCode.CARD_STATE_UNKNOWN: "读不到目标机 PCI 设备表（按不安全处理）",
    DriverCode.CARD_NOT_PRESENT: "该主机上没有该驱动支持的产品卡",
    DriverCode.CARD_NOT_SELECTED: "该主机上没有选中的产品型号的卡",
    DriverCode.PACKAGE_SHA256_MISMATCH: "驱动包哈希不符",
    DriverCode.UPLOAD_FAILED: "驱动包上传失败",
    DriverCode.BOOT_STATE_UNKNOWN: "无法确认启动盘归属（按不安全处理）",
    DriverCode.SYSTEM_ON_CARD: "操作系统装在受管卡下的盘上，禁止安装驱动",
    DriverCode.DOWNGRADE_NOT_SUPPORTED: "目标版本低于已安装版本，不支持降级",
    DriverCode.INSTALL_FAILED: "驱动安装命令返回失败",
    DriverCode.VERIFY_VERSION_MISMATCH: "安装后模块版本与目标版本不符",
    DriverCode.PERM_DENIED: "权限不足（sudo -n 不可用）",
    DriverCode.REBOOT_TIMEOUT: "安装后重启未完成（主机未离线/未回环）",
}


def _reject_executable_keys(node: Any, *, path: str = "$") -> None:
    """递归扫描禁用键名；命中即抛 ``ValueError``（由 pydantic 包成校验失败）。"""
    if isinstance(node, dict):
        for key, value in node.items():
            key_text = str(key).strip().lower().replace("-", "_")
            if key_text in FORBIDDEN_DRIVER_KEYS:
                msg = f"{path}.{key} 不允许出现在 driver.yaml：命令一律归代码（§9 D1）"
                raise ValueError(msg)
            _reject_executable_keys(value, path=f"{path}.{key}")
    elif isinstance(node, (list, tuple)):
        for index, item in enumerate(node):
            _reject_executable_keys(item, path=f"{path}[{index}]")


class DriverPackage(FrozenSchemaModel):
    """驱动包文件声明 —— 只描述「装什么、怎么装」，**不含命令**。"""

    format: str = Field(pattern=r"^(rpm|deb)$", description="rpm 或 deb")
    name: str = Field(
        min_length=1,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.+-]*$",
        description="包名（rpm/dpkg 的 NAME），如 ps3stor",
    )
    file: str = Field(min_length=1, description="与 driver.yaml 同目录的包文件名")
    sha256: str = Field(pattern=SHA256_PATTERN, description="包文件 sha256（双端校验）")

    @field_validator("file")
    @classmethod
    def _plain_file_name(cls, value: str) -> str:
        if "/" in value or "\\" in value or ".." in value or value.startswith("."):
            msg = f"package.file 只能是同目录下的文件名：{value!r}"
            raise ValueError(msg)
        return value


class DriverManifest(FrozenSchemaModel):
    """``drivers/<vendor>/<module>/<os_key>/<version>/driver.yaml`` 的正文。"""

    schema_version: int = 1
    id: str = Field(min_length=1, max_length=128)
    vendor: str = Field(min_length=1)
    module: str = Field(
        min_length=1,
        pattern=r"^[a-z0-9_]+$",
        description="内核模块名（modinfo / lsmod 用它）；小写 = 仓库目录段与驱动目标矩阵的键",
    )
    version: str = Field(min_length=1, description="驱动版本 = 模块 version 字段")

    @field_validator("version")
    @classmethod
    def _version_parsable(cls, value: str) -> str:
        if not is_parsable_version(value):
            msg = f"version 不可解析：{value!r}（禁止字符串比较兜底，§2.3）"
            raise ValueError(msg)
        return value

    os_key: str = Field(
        min_length=1,
        pattern=r"^[a-z0-9][a-z0-9._-]*$",
        description="驱动包目录名（由 osinfo.os_key 产出，必须与目录逐字一致）",
    )
    arch: str = Field(min_length=1, pattern=r"^[a-z0-9_]+$")
    pci_ids: tuple[str, ...] = Field(
        default_factory=tuple,
        max_length=64,
        description="支持的产品卡 PCI 身份（vvvv:dddd 或 vvvv:dddd:svvv:sddd）；空 = 不限卡",
    )
    package: DriverPackage

    @field_validator("pci_ids", mode="before")
    @classmethod
    def _pci_ids_normalised(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ()
        items = [value] if isinstance(value, str) else list(value)
        return tuple(sorted({normalize_pci_id(str(item)) for item in items}))

    @model_validator(mode="before")
    @classmethod
    def _reject_any_executable_key(cls, data: Any) -> Any:
        if isinstance(data, dict):
            _reject_executable_keys(data)
        return data

    @model_validator(mode="after")
    def _schema_must_be_coherent(self) -> Self:
        if self.schema_version not in SUPPORTED_DRIVER_SCHEMA_VERSIONS:
            msg = (
                f"不支持的 schema_version={self.schema_version}，"
                f"本版本支持 {sorted(SUPPORTED_DRIVER_SCHEMA_VERSIONS)}"
            )
            raise ValueError(msg)
        if not self.os_key.endswith(f"-{self.arch}"):
            msg = f"os_key({self.os_key}) 与 arch({self.arch}) 不一致（os_key 必须以 -<arch> 结尾）"
            raise ValueError(msg)
        return self

    @property
    def is_deb(self) -> bool:
        """包格式是否是 deb（rpm 之外唯一合法值，见 :class:`DriverPackage`）。"""
        return self.package.format == "deb"

    @property
    def vendor_key(self) -> str:
        """仓库目录与 CLI/GUI 用的厂商键（小写归一；``products.yaml`` 里有 ``Linkdata`` 混写）。"""
        return self.vendor.strip().lower()
