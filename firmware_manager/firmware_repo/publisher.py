"""固件入库（PRD §10.1 / §10.2 / §18）—— **小白更新固件的唯一入口**。

"把 .bin 拷进目录"只完成了三分之一的工作。剩下的两步最容易漏，而漏掉之后的
症状又最难懂：

1. **写 / 改 ``manifest.yaml``**：``firmware.sha256`` 必须等于镜像文件的真实哈希，
   写错会在刷写前校验阶段才炸（``FW_SHA256_MISMATCH``）；
2. **刷新 ``MANIFESTS.sha256``**：未登记的 Manifest 会被仓库**整仓拒绝加载**
   （§10.2 防"塞一个 YAML 就能刷任意内容"）—— 症状是"我把固件放进去了，
   扫描却说没有固件"，跨了三个模块，没人会往索引上想。

:func:`publish` 把这三步合成一次调用，并在结尾跑一次 :meth:`FirmwareRepository
.integrity_check`，把问题当场打印出来而不是留到刷写现场。

**不做的事**：不猜版本、不猜 PCI ID、不猜解析正则。这些只能由人确认 ——
猜出来的版本号一旦刷下去就是批量事故，所以本模块宁可多问一句。
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import yaml

from ..adapters.registry import ensure_adapters_loaded, supported_device_types
from ..config import Settings
from ..constants import (
    MANIFEST_FILE_NAME,
    MANIFESTS_INDEX_NAME,
    Activation,
    Component,
    DeviceType,
)
from ..core.models.manifest import FirmwareManifest
from ..errors import ManifestSchemaError
from ..hashing import sha256_file
from ..versioning import is_parsable_version
from ._atomic import atomic_copy_file, atomic_write_text
from .manifest_index import ManifestIndexValidator
from .repository import FirmwareRepository

__all__ = [
    "DEFAULT_VERSION_REGEX",
    "FirmwareDraft",
    "MaintenanceResult",
    "PackageInfo",
    "PublishResult",
    "delete_package",
    "describe_packages",
    "known_adapters",
    "publish",
    "refresh_index",
    "repo_report",
]

#: ``Component`` 的全部落盘取值 —— 把 manifest 里读回的 ``component`` 收窄时用。
_COMPONENT_VALUES: Final[frozenset[str]] = frozenset(item.value for item in Component)

#: 版本提取正则的默认猜测（1 个捕获组；``(?:…)`` 不计入组数，Schema 强制要求恰好 1 组）。
#: 只是"能跑起来"的起点，真实工具输出必须人工核对（见 ``FirmwareDraft.version_regex``）。
DEFAULT_VERSION_REGEX = r"FW Package\s+([0-9]+(?:\.[0-9]+)*)"

#: 4 位十六进制 PCI 段（``vvvv`` / ``dddd`` / ``svvvv`` / ``sdddd``）。
_HEX4_RE = re.compile(r"^[0-9a-fA-F]{4}$")

#: 设备类型下拉的可选值（与 :class:`DeviceType` 对齐，避免界面里出现拼写漂移）。
DEVICE_TYPE_CHOICES: tuple[str, ...] = tuple(item.value for item in DeviceType)


@dataclass(frozen=True, slots=True)
class FirmwareDraft:
    """一次固件入库所需的全部输入。

    必填四项：厂商、设备类型、型号、版本 + 镜像文件；其余按场景给缺省值。
    ``pci_vendor`` / ``pci_device`` 强烈建议填 —— 它们是 §2.2 匹配优先级最高的
    两级，缺了就只能靠型号匹配（不同代次的卡型号可能撞名）。
    """

    vendor: str
    device_type: str
    model: str
    version: str

    #: 目标镜像。**留空 = 不改镜像**（编辑既有固件、只改元信息的场景）；
    #: 此时该版本目录里必须已经有镜像，否则拒绝（宁可报错也不写空壳 manifest）。
    bin_path: Path | None = None

    adapter: str = ""
    pci_vendor: str = ""
    pci_device: str = ""
    tool: str = ""
    min_tool_version: str = "1.0.0"
    version_field: str = "FW Package"
    version_regex: str = DEFAULT_VERSION_REGEX
    controller_modes: tuple[str, ...] = ("RAID",)
    reboot_required: bool = True

    #: **生效方式**（可选，2026-10-13）：``power_cycle_required`` 表示"普通重启不生效、
    #: 必须断电冷启动"。留空（``None``）= 不声明，由 ``reboot_required`` 推导
    #: （见 ``FirmwareManifest.effective_activation``）。
    #:
    #: 入库表单的三选项 → ``(reboot_required, activation)`` 的映射收敛在
    #: :func:~firmware_manager.core.activation.activation_declaration，界面不自己拼。
    activation: Activation | None = None

    risk_level: str = "high"

    #: 编辑既有固件时，是否用本草稿覆盖 manifest 里**已人工校准过**的
    #: ``identity`` / ``upgrade`` / ``adapter`` / ``risk_level`` / ``reboot_required``。
    #: 默认 False —— "换个镜像"绝不能把辛苦填的 PCI ID 洗掉（有测试钉住）。
    #: 界面走「修改已有固件」时置 True，且表单已用原值预填，所见即所得。
    overwrite_identity: bool = False

    #: 可选：旧版本镜像（放在**同目录**，作为回滚固件；版本须等于设备当前版本）
    rollback_bin: Path | None = None
    rollback_version: str | None = None

    #: 可选：显式指定落盘子目录（**相对固件仓库根**，如 ``raid/Linkdata/3260-10i``）。
    #: 由「产品型号配置表」（``config/products.yaml`` 的 ``firmware_dir``）给出 ——
    #: 用户选了产品型号再上传固件，落点就必须是配置表里写好的那个目录，
    #: 而不是按 ``类型/厂商/型号`` 重新推一遍（现场目录命名未必与厂商名一致）。
    #: 留空则维持默认推导（向后兼容，CLI 与既有调用方不受影响）。
    target_subdir: str | None = None

    #: 产品型号配置表（``config/products.yaml``）里该型号的 ``pci_ids`` 整表，
    #: 形如 ``("1000:10e2:1000:4010",)``（``vvvv:dddd[:svvvv[:sdddd]]``）。
    #: **非空时优先于** ``pci_vendor`` / ``pci_device``：「导入固件镜像」选了产品
    #: 型号就自动带上，上传即把 PCI 身份写进 ``manifest.identity.pci`` ——
    #: 维护方从此只需维护 products.yaml 一份身份数据（2026-09-28 现场：向导不带
    #: PCI，新版本的 ``identity.pci`` 恒为空，执行期只能按型号匹配）。
    pci_ids: tuple[str, ...] = ()

    #: **升级组件**（组件化升级，2026-10-16 接通入库侧）。**三态**，理由与
    #: ``display_vendor`` 同：这个字段不是"另有一个默认值"，而是"本次没表态"。
    #:
    #: * ``None``（缺省）＝ **不声明**：新建按 ``firmware``（manifest 不写该键，
    #:   既有固件包的形状逐字不变）；改既有包时**沿用磁盘那份 manifest 的组件** ——
    #:   与 ``identity`` / ``upgrade`` 同理，"换个镜像"绝不能把手工标定的 CPLD 包
    #:   静默降级成固件（那包就再也进不了「CPLD 目标版本」列）。
    #: * 显式 :attr:`Component.CPLD` → 写 ``component: cpld``；
    #: * 显式 :attr:`Component.FIRMWARE` → 缺省（若磁盘原是 CPLD，这是**显式降级**，
    #:   会经 ``warnings`` 说出来）。
    #:
    #: GUI 的两个入库表单**总是**给显式值（下拉当前项），所以界面是权威的。
    component: Component | None = None


@dataclass(frozen=True, slots=True)
class PublishResult:
    """入库结果：路径 + 提示 + 警告（供界面 / CLI 原样展示）。"""

    manifest_path: Path
    firmware_path: Path
    index_path: Path
    manifest_id: str
    integrity_ok: bool
    integrity_message: str
    warnings: tuple[str, ...] = field(default=())

    @property
    def ok(self) -> bool:
        return self.integrity_ok


def known_adapters() -> tuple[str, ...]:
    """已注册的 Adapter 名（供界面下拉，避免手敲类名拼错）。"""
    ensure_adapters_loaded()
    return tuple(sorted(supported_device_types()))


def _slug(text: str) -> str:
    """目录名清洗：去掉会破坏路径的空白与斜杠（``assert_path_safe`` 也拒绝这些）。"""
    cleaned = "".join(char if char not in ' /\\:*?"<>|' else "-" for char in text.strip())
    return cleaned.strip("-") or "unknown"


def _reuse_existing_case(base: Path, name: str) -> str:
    """在 ``base`` 下按**大小写不敏感**找同名目录，命中就沿用现有拼写。

    目录名在不同机器上归档时大小写可能不同（``x100`` / ``X100``，真实产品目录里就有
    ``C82-PSW-63104`` 这种大写型号）。Windows / macOS 的大小写不敏感文件系统会把两种
    拼写当同一个目录，Linux 上却是**两个** —— 同一型号会在仓库里被拆成两个包目录：
    "换镜像"悄悄变成"新增一个包"，人工校准过的 ``identity`` 也丢了，而索引里两份
    同名包还会互相打架（2026-12-29 Linux 实测）。
    只在目录确实存在时生效：新包仍按本次输入的大小写建目录。
    """
    if not name or not base.is_dir():
        return name
    lowered = name.lower()
    try:
        for child in sorted(base.iterdir()):
            if child.is_dir() and child.name.lower() == lowered:
                return child.name
    except OSError:
        return name
    return name


def _resolve_target_base(
    *,
    root: Path,
    device_type: str,
    vendor_key: str,
    model_key: str,
    target_subdir: str | None,
) -> Path:
    """算出"这个版本的目录挂在哪"—— 配置表指定优先，否则按 ``类型/厂商/型号`` 推导。

    指定路径必须**落在仓库内**：拒绝绝对路径、盘符与 ``..`` 上跳。
    "上传固件"是外部输入，若它能把文件写到仓库外，就等于给了一个任意写入口。
    """
    if not target_subdir:
        return root / device_type / vendor_key / model_key

    text = str(target_subdir).strip().replace("\\", "/")
    # 绝对路径要在**剥斜杠之前**判：Windows 上 Path("/etc/x").is_absolute() 为 False
    if text.startswith("/") or (len(text) > 1 and text[1] == ":"):
        msg = f"落盘目录必须是相对固件仓库根的路径：{target_subdir!r}"
        raise ManifestSchemaError(msg)
    parts = [part for part in text.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        msg = f"落盘目录不合法（不允许 . 或 .. 上跳）：{target_subdir!r}"
        raise ManifestSchemaError(msg)

    base = root.joinpath(*parts)
    try:
        base.resolve().relative_to(root.resolve())
    except ValueError as exc:
        msg = f"落盘目录越出固件仓库：{target_subdir!r}（仓库根 {root}）"
        raise ManifestSchemaError(msg) from exc
    return base


def publish(
    root: Path,
    draft: FirmwareDraft,
    *,
    settings: Settings | None = None,
) -> PublishResult:
    """把一个固件镜像入库：拷镜像 → 写 Manifest → 刷新索引 → 完整性校验。

    :raises ManifestSchemaError: 输入不合法（版本不可解析、镜像不存在、
        Manifest Schema 校验不过）。**落盘前**先校验，失败时不留下半成品目录。
    """
    ensure_adapters_loaded()
    root = Path(root)
    if not root.is_dir():
        msg = f"固件仓库目录不存在：{root}（§10.1）"
        raise ManifestSchemaError(msg)

    if draft.bin_path is None and draft.overwrite_identity is False:
        msg = "没有提供固件镜像：新建固件必须选 .bin（只改元信息请用「修改已有固件」）"
        raise ManifestSchemaError(msg)
    if not is_parsable_version(draft.version):
        msg = f"版本号不可解析：{draft.version!r}（§2.3 fail-closed，禁止字符串比较兜底）"
        raise ManifestSchemaError(msg)

    device_type = str(draft.device_type).strip().lower()
    if device_type not in DEVICE_TYPE_CHOICES:
        allowed = " / ".join(DEVICE_TYPE_CHOICES)
        msg = f"设备类型 {draft.device_type!r} 不合法，可选：{allowed}"
        raise ManifestSchemaError(msg)

    warnings: list[str] = []
    vendor_key = _slug(draft.vendor).lower()
    model_key = _reuse_existing_case(root / device_type / vendor_key, _slug(draft.model))
    version_key = _slug(draft.version)
    base_dir = _resolve_target_base(
        root=root,
        device_type=device_type,
        vendor_key=vendor_key,
        model_key=model_key,
        target_subdir=draft.target_subdir,
    )
    # ---- 先校验、后落盘（P2）----
    # 旧实现先 mkdir + copy2 拷镜像、再 ``model_validate``；校验失败会在仓库里留下
    # "有 bin 没 manifest"的目录，下次同版本入库会把残留当"镜像已在"，
    # 静默不换镜像。这里改成：先把 manifest 组装 + Schema 校验做完（一个字节都
    # 不写），全部通过之后才建目录、搬镜像、写文件。
    target_dir = base_dir / version_key

    copies: list[tuple[Path, Path]] = []
    if draft.bin_path is None:
        # 不改镜像：沿用该版本目录里已入库的那一个（只读，不写盘）
        firmware_path = _existing_image(target_dir)
        firmware_sha = sha256_file(firmware_path)
    else:
        source = Path(draft.bin_path)
        if not source.is_file():
            msg = f"固件镜像不存在：{source}"
            raise ManifestSchemaError(msg)
        firmware_path = target_dir / source.name
        # 从**源文件**取哈希（此时还没搬）；搬完内容逐字节相同
        firmware_sha = sha256_file(source)
        if source.resolve() != firmware_path.resolve():
            copies.append((source, firmware_path))

    adapter = draft.adapter.strip() or _guess_adapter(draft.vendor, device_type)
    if not draft.adapter.strip():
        warnings.append(
            f"未指定 Adapter，已按厂商/类型猜为 {adapter}；若实际工具不同，刷写时会报"
            "“工具不可用”，请改 manifest.yaml 的 adapter 字段"
        )

    manifest_path = target_dir / MANIFEST_FILE_NAME
    payload, rollback_copies = _build_manifest(
        draft=draft,
        device_type=device_type,
        adapter=adapter,
        firmware_file=firmware_path.name,
        firmware_sha=firmware_sha,
        target_dir=target_dir,
        existing=_load_existing(manifest_path),
        warnings=warnings,
    )
    copies.extend(rollback_copies)
    # Schema 不过就到此为止：仓库里不会出现"有 bin 没 manifest"的目录。
    manifest = FirmwareManifest.model_validate(payload)

    # ---- 校验通过，开始落盘 ----
    target_dir.mkdir(parents=True, exist_ok=True)
    for copy_source, copy_target in copies:
        atomic_copy_file(copy_source, copy_target)
    # 原子写 + LF：manifest 的字节会被 MANIFESTS.sha256 校验，必须跨平台一致，
    # 且写到一半崩溃不能留下半截文件（否则整仓拒绝加载）。
    atomic_write_text(manifest_path, _render_manifest(payload, warnings=warnings))

    index_path = refresh_index(root)
    settings = settings or Settings()
    checked = FirmwareRepository(root, settings=settings).integrity_check()

    return PublishResult(
        manifest_path=manifest_path,
        firmware_path=firmware_path,
        index_path=index_path,
        manifest_id=manifest.id,
        integrity_ok=checked.is_success,
        integrity_message=checked.message,
        warnings=tuple(warnings),
    )


def _package_dir_of(root: Path, source_path: str | None) -> str:
    """manifest 文件所在包对应的**型号目录**（相对仓库根，posix，去版本层）。"""
    if not source_path:
        return ""
    package_dir = Path(source_path).parent.parent
    for base in (root, root.resolve()):
        try:
            return package_dir.relative_to(base).as_posix()
        except ValueError:
            continue
    return ""


def refresh_index(root: Path) -> Path:
    """重建 ``MANIFESTS.sha256``（新增 / 改动任何 manifest.yaml 之后都必须跑）。"""
    root = Path(root)
    validator = ManifestIndexValidator(root)
    text = validator.build_index(root)
    if not text.strip():
        msg = f"仓库里没有任何 {MANIFEST_FILE_NAME}：{root}"
        raise ManifestSchemaError(msg)
    index_path = root / MANIFESTS_INDEX_NAME
    # 原子写：清单写一半损坏 → 下次 load_index() 解析失败 → 整仓拒绝加载。
    atomic_write_text(index_path, text)
    return index_path


def repo_report(root: Path, *, settings: Settings | None = None) -> dict[str, Any]:
    """仓库体检：列出固件包 + 索引状态 + 完整性结论（供界面"体检"按钮展示）。"""
    root = Path(root)
    settings = settings or Settings()
    report: dict[str, Any] = {
        "root": str(root),
        "index_exists": False,
        "packages": [],
        "problems": [],
        "integrity_ok": False,
        "integrity_message": "",
    }
    if not root.is_dir():
        message = f"固件仓库目录不存在：{root}"
        report["problems"].append(message)
        report["integrity_message"] = message
        return report

    validator = ManifestIndexValidator(root)
    report["index_exists"] = validator.exists
    if not validator.exists:
        report["problems"].append(
            f"缺少 {MANIFESTS_INDEX_NAME}：**整仓固件都会被拒绝加载**，"
            "请点“刷新索引”或用 python scripts/build_manifest_index.py firmware 重建"
        )

    try:
        manifests = list(FirmwareRepository(root, settings=settings).load_all())
    except ManifestSchemaError as exc:
        # ``integrity_message`` 是调用方（界面「体检」/ 测试断言）读的**结论**字段：
        # 这里提前返回时若只写 ``problems`` 而把它留成空串，失败现场就是一片空白
        # —— 2026-09-26 实测：示例仓库因行尾符整仓拒载，断言消息却是空字符串，
        # 光看消息分不清是行尾符、哈希还是 Schema 问题。两处都写，别只写一处。
        report["problems"].append(str(exc))
        report["integrity_message"] = str(exc)
        return report

    for manifest in manifests:
        report["packages"].append(
            {
                "id": manifest.id,
                "vendor": manifest.vendor,
                "device_type": manifest.device_type.value,
                "model": ", ".join(manifest.identity.models) or "-",
                "target_version": manifest.target_version,
                "adapter": manifest.adapter,
                "rollback_supported": manifest.rollback.supported,
                "file": manifest.firmware.file,
                # 这个包属于配置表里的**哪个固件目录**（相对仓库根，已去掉版本层）。
                # 界面拿它去对 ``products.yaml`` 的 ``firmware_dir``：仓库清单要能按表筛，
                # 只能靠目录 —— 型号串可能被写成带厂商前缀的 ``MegaRAID 9560-8i``，
                # 而目录名才是表里那个键（与 :func:`describe_packages` 同一算法）。
                # 对不上仓库根（理论上不会）就给空串：宁可不筛，也不猜一个目录出来。
                "firmware_dir": _package_dir_of(root, manifest.source_path),
            }
        )

    checked = FirmwareRepository(root, settings=settings).integrity_check()
    report["integrity_ok"] = checked.is_success
    report["integrity_message"] = checked.message
    if not checked.is_success:
        report["problems"].append(checked.message)
    return report


@dataclass(frozen=True, slots=True)
class PackageInfo:
    """一个已入库固件包的全部可编辑信息（界面的「修改已有固件」表单据此预填）。"""

    manifest_id: str
    vendor: str
    device_type: str
    #: 本包声明的**升级组件**（2026-10-16）：上传 / 修改表单据此预填，
    #: 也让"这个包是固件还是 CPLD"在界面之外有唯一答案。
    component: Component
    model: str
    target_version: str
    adapter: str
    tool: str
    pci_vendor: str
    pci_device: str
    firmware_file: str
    rollback_supported: bool
    rollback_version: str
    rollback_file: str
    reboot_required: bool
    #: Manifest **显式声明**的生效方式（``None`` = 未声明，按 ``reboot_required`` 推导）。
    #: 表单预填要它与 ``reboot_required`` **两项一起看**，见
    #: :func:~firmware_manager.core.activation.declared_choice。
    activation: Activation | None
    risk_level: str
    manifest_path: Path
    package_dir: Path

    @property
    def label(self) -> str:
        """界面列表里的一行标题（人读）。"""
        return f"{self.vendor} / {self.model} / {self.target_version}"


@dataclass(frozen=True, slots=True)
class MaintenanceResult:
    """仓库维护动作（删除 / 改名 / 批量改）的结果。"""

    changed: tuple[Path, ...] = field(default_factory=tuple)
    removed: tuple[Path, ...] = field(default_factory=tuple)
    index_path: Path | None = None
    integrity_ok: bool = True
    integrity_message: str = ""
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def ok(self) -> bool:
        return self.integrity_ok


def describe_packages(root: Path, *, settings: Settings | None = None) -> tuple[PackageInfo, ...]:
    """列出仓库里**已登记**的固件包（含路径，供界面预填与删除）。

    走 :class:`FirmwareRepository` 而不是 ``rglob``：未登记 / 哈希不符的
    Manifest 本就该被拒绝加载，界面也不该把它们列成"可改"的条目。
    """
    root = Path(root)
    settings = settings or Settings()
    if not root.is_dir():
        msg = f"固件仓库目录不存在：{root}（§10.1）"
        raise ManifestSchemaError(msg)

    packages: list[PackageInfo] = []
    for manifest in FirmwareRepository(root, settings=settings).load_all():
        manifest_path = Path(manifest.source_path or "") if manifest.source_path else None
        if manifest_path is None or not manifest_path.is_file():
            # 理论上不会发生（load_all 刚读过它）；真发生了也不能编一个路径出来。
            continue
        pci = manifest.identity.pci[0] if manifest.identity.pci else None
        packages.append(
            PackageInfo(
                manifest_id=manifest.id,
                vendor=manifest.vendor,
                device_type=manifest.device_type.value,
                component=manifest.component,
                model=", ".join(manifest.identity.models),
                target_version=manifest.target_version,
                adapter=manifest.adapter,
                tool=manifest.upgrade.tool,
                pci_vendor=pci.vendor if pci else "",
                pci_device=pci.device if pci else "",
                firmware_file=manifest.firmware.file,
                rollback_supported=manifest.rollback.supported,
                rollback_version=manifest.rollback.version or "",
                rollback_file=manifest.rollback.firmware_file or "",
                reboot_required=manifest.reboot_required,
                activation=manifest.activation,
                risk_level=manifest.risk_level.value,
                manifest_path=manifest_path,
                package_dir=manifest_path.parent,
            )
        )
    return tuple(sorted(packages, key=lambda item: (item.vendor, item.model, item.target_version)))


def delete_package(
    root: Path, manifest_path: Path, *, settings: Settings | None = None
) -> MaintenanceResult:
    """删除一个固件包（**整个版本目录**，含镜像与 manifest）并刷新索引。

    删的是"包"而不是"manifest 文件"：只删 YAML 会在目录里留下孤儿 .bin，
    下次入库同一版本时会误以为"镜像已在、不用拷"，从而把空壳包当成品刷下去。

    :raises ManifestSchemaError: 路径不在仓库内 / 不是 manifest.yaml / 文件不存在。
    """
    root = Path(root).resolve()
    settings = settings or Settings()
    manifest_path = Path(manifest_path).resolve()
    if manifest_path.name != MANIFEST_FILE_NAME:
        msg = f"不是 {MANIFEST_FILE_NAME}，拒绝删除：{manifest_path}"
        raise ManifestSchemaError(msg)
    try:
        manifest_path.relative_to(root)
    except ValueError as exc:
        msg = f"待删除的 manifest 不在仓库内，拒绝删除：{manifest_path}"
        raise ManifestSchemaError(msg) from exc
    if not manifest_path.is_file():
        msg = f"manifest 不存在：{manifest_path}"
        raise ManifestSchemaError(msg)

    package_dir = manifest_path.parent
    shutil.rmtree(package_dir)

    remaining = _manifest_count(root)
    warnings: list[str] = []
    index_path: Path | None = None
    if remaining == 0:
        # 仓库空了：索引已无意义，留着反而让"整仓拒绝加载"的告警指向一个空文件
        stale = root / MANIFESTS_INDEX_NAME
        if stale.is_file():
            stale.unlink()
        warnings.append("仓库里已经没有任何固件包，索引已一并删除")
        return MaintenanceResult(
            removed=(package_dir,),
            integrity_ok=True,
            integrity_message="仓库已空（0 个固件包）",
            warnings=tuple(warnings),
        )

    index_path = refresh_index(root)
    checked = FirmwareRepository(root, settings=settings).integrity_check()
    return MaintenanceResult(
        removed=(package_dir,),
        index_path=index_path,
        integrity_ok=checked.is_success,
        integrity_message=checked.message,
    )


# ---------------------------------------------------------------------- #
# 内部
# ---------------------------------------------------------------------- #
def _manifest_count(root: Path) -> int:
    return sum(1 for path in root.rglob(MANIFEST_FILE_NAME) if path.is_file())


def _guess_adapter(vendor: str, device_type: str) -> str:
    """按厂商 + 类型猜 Adapter 类名（只是兜底，真实值以注册表为准）。"""
    stem = "".join(part.capitalize() for part in _slug(vendor).replace("-", "_").split("_"))
    return f"{stem}{device_type.upper()}Adapter"


def _load_existing(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _existing_image(target_dir: Path) -> Path:
    """取该版本目录里**已入库**的镜像（``bin_path`` 留空时用它）。

    只看 manifest 登记的 ``firmware.file``：目录里可能有旧镜像残留，
    猜一个名字会把 manifest 指向错误的文件（刷写时才炸，最难查）。
    """
    existing = _load_existing(target_dir / MANIFEST_FILE_NAME)
    name = str((existing or {}).get("firmware", {}).get("file") or "")
    if not name:
        msg = f"该版本目录还没有已入库的镜像：{target_dir}（请重新选择 .bin 文件）"
        raise ManifestSchemaError(msg)
    candidate = target_dir / Path(name).name
    if not candidate.is_file():
        msg = f"manifest 登记的镜像缺失：{candidate}"
        raise ManifestSchemaError(msg)
    return candidate


def _pci_identities(draft: FirmwareDraft, warnings: list[str]) -> list[dict[str, str]]:
    """产品型号配置表的 ``pci_ids`` → Manifest ``identity.pci`` 声明。

    ``config/products.yaml`` 是"这个型号是什么卡"的单一权威（其 ``pci_ids`` 已在
    :class:`~firmware_manager.catalog.ProductModel` 载入时逐条归一并校验）；
    「导入固件镜像」选了产品型号后把它们整条带进新固件的 manifest —— 上传即写入
    身份，维护方不必逐个版本手改 ``identity.pci``（2026-09-28 现场：向导不带 PCI，
    同型号多版本的 ``identity.pci`` 恒为空，执行期只能按型号匹配）。

    优先级：``pci_ids`` 非空 → 用它（含子系统四段式）；否则退回旧的
    ``pci_vendor`` / ``pci_device`` 两段式字段（向后兼容：CLI / ``tools/`` 脚本
    仍按旧字段传）。不合法的条目跳过并记 warning —— 宁可少声明一条，
    也不写出一个过不了 Schema 的 manifest。
    """
    entries: list[dict[str, str]] = []
    for raw in draft.pci_ids:
        parts = str(raw).strip().lower().replace("0x", "").split(":")
        if len(parts) not in (2, 3, 4) or any(not _HEX4_RE.match(part) for part in parts):
            warnings.append(
                f"pci_ids 中的 {raw!r} 不合法（vvvv:dddd[:svvvv[:sdddd]]，4 位十六进制），已忽略"
            )
            continue
        entry: dict[str, str] = {"vendor": parts[0], "device": parts[1]}
        if len(parts) >= 3:
            entry["subvendor"] = parts[2]
        if len(parts) == 4:
            entry["subdevice"] = parts[3]
        entries.append(entry)
    if entries:
        return entries
    if draft.pci_vendor.strip() and draft.pci_device.strip():
        return [{"vendor": draft.pci_vendor.strip(), "device": draft.pci_device.strip()}]
    return []


def _build_manifest(
    *,
    draft: FirmwareDraft,
    device_type: str,
    adapter: str,
    firmware_file: str,
    firmware_sha: str,
    target_dir: Path,
    existing: dict[str, Any] | None,
    warnings: list[str],
) -> tuple[dict[str, Any], tuple[tuple[Path, Path], ...]]:
    """组装 Manifest 字典 + 需要落盘的镜像搬运清单。

    本函数**不碰磁盘**（不 mkdir / 不 copy）：镜像搬运以 ``(源, 目标)`` 清单返回，
    由 :func:`publish` 在 Schema 校验通过之后执行 —— 校验失败时仓库里不能留下
    任何半成品（P2："有 bin 没 manifest"会让下次同版本入库静默不换镜像）。

    已存在时**保留** ``identity`` / ``upgrade`` / ``adapter`` 这些**表单里没有**的
    人工校准字段，其余以本次入库为准 —— 否则"换个镜像"会把之前辛苦填的 PCI ID 洗掉。

    "表单里有的项"（``reboot_required`` / ``activation`` / ``risk_level``）**不保留**：
    以本次表单为准。否则用户在向导里刚选的生效方式会被上一版的值静默吃掉
    （2026-10-13 现场："选了掉电重启，保存后 manifest 还是老样子"）。
    """
    pci_entries = _pci_identities(draft, warnings)
    if not pci_entries and not (existing or {}).get("identity", {}).get("pci"):
        warnings.append(
            "未填 PCI Vendor/Device ID：只能按型号匹配。"
            "在目标机执行 lspci -nn | grep -i raid 可以看到 [厂商ID:设备ID]"
        )
    if draft.version_regex == DEFAULT_VERSION_REGEX:
        warnings.append(
            f"版本提取用的是默认正则 {DEFAULT_VERSION_REGEX}；"
            "请在目标机跑一次厂商工具确认输出格式，否则会刷完校验不过"
        )

    vendor = draft.vendor.strip()
    model = draft.model.strip()
    manifest_id = f"{vendor.lower()}-{model}-{draft.version}".replace(" ", "")
    manifest_id = _slug(manifest_id)

    copies: list[tuple[Path, Path]] = []
    rollback: dict[str, Any] = {"supported": False, "rollback_class": "C"}
    if draft.rollback_bin is not None:
        rollback_source = Path(draft.rollback_bin)
        if not rollback_source.is_file():
            msg = f"备用镜像不存在：{rollback_source}"
            raise ManifestSchemaError(msg)
        if not draft.rollback_version:
            msg = "提供了备用镜像就必须给对应的版本号"
            raise ManifestSchemaError(msg)
        rollback_file = target_dir / rollback_source.name
        if rollback_source.resolve() != rollback_file.resolve():
            copies.append((rollback_source, rollback_file))
        rollback = {
            "supported": True,
            "rollback_class": "B",
            "prefer_backup_bank": False,
            "firmware_file": rollback_file.name,
            "version": draft.rollback_version,
            # 从**源文件**取哈希：此时还没搬，搬完内容逐字节相同
            "sha256": sha256_file(rollback_source),
        }

    payload: dict[str, Any] = {
        "manifest_version": 1,
        "id": manifest_id,
        "vendor": vendor.lower(),
        "device_type": device_type,
        "adapter": adapter,
        "identity": {
            "pci": pci_entries,
            "models": [model],
            "controller_modes": list(draft.controller_modes),
            "product_hints": [],
        },
        "target_version": draft.version,
        "version": {
            "field": draft.version_field,
            "regex": draft.version_regex,
            "boot_block_policy": "ignore",
        },
        "firmware": {"file": firmware_file, "sha256": firmware_sha},
        "upgrade": {
            "tool": draft.tool.strip() or f"{vendor} 管理工具",
            "min_tool_version": draft.min_tool_version,
            "params": {"slot_key": "pci_address"},
        },
        "verify": {"expected_version": draft.version},
        "rollback": rollback,
        "reboot_required": bool(draft.reboot_required),
        "risk_level": draft.risk_level,
    }

    # 组件（2026-10-16）：**只有 CPLD 需要显式落盘** —— firmware 是 Schema 的缺省，
    # 写不写都一样；不写它，既有的固件包形状逐字不变。三态见 FirmwareDraft.component。
    existing_component = str((existing or {}).get("component") or "").strip().lower()
    component = draft.component
    if component is None and existing_component in _COMPONENT_VALUES:
        component = Component(existing_component)
    if component is Component.CPLD:
        payload["component"] = Component.CPLD.value
    elif component is Component.FIRMWARE and existing_component not in {
        "",
        Component.FIRMWARE.value,
    }:
        # 显式把既有的 CPLD 包改成固件：说出来，别让它在报告里悄悄发生。
        warnings.append(
            f"该目录原是 {existing_component} 组件包，本次按「固件」入库："
            "manifest 的 component 将改回缺省（固件主体）"
        )

    if existing and not draft.overwrite_identity:
        # 只保留**表单里根本没有**的人工校准项（PCI 身份 / 升级参数 / Adapter）——
        # "换个镜像不能把辛苦填的 PCI ID 洗掉"（有测试钉住）。
        #
        # ⚠️ ``reboot_required`` / ``activation`` / ``risk_level`` **故意不在此列**
        # （2026-10-13 修）：它们在「上传固件向导」与「修改已有固件」里都有控件，
        # 而且向导会从上一版预填。保留它们 = 用户刚选的"生效方式"被上一版的值静默
        # 覆盖 —— 现场表现就是"在向导里选了掉电重启，保存后 manifest 还是老样子"。
        # 这三项的权威是**本次表单**，不是历史 manifest。
        for key in ("identity", "upgrade", "adapter"):
            if key in existing:
                payload[key] = existing[key]
        # 版本相关项以本次入库为准（"换镜像"场景）
        payload["firmware"] = {"file": firmware_file, "sha256": firmware_sha}
        payload["target_version"] = draft.version
        payload["verify"] = {"expected_version": draft.version}
        payload["id"] = existing.get("id") or manifest_id
    # 生效方式：**只有"必须断电冷启动"才需要显式落盘**（``reboot_required`` 表达不了
    # 这一层）；"重启就够了"仍然只写 ``reboot_required``，manifest 形状与既有包一致。
    #
    # 留空时**不写这个键**：``payload`` 是整份重写下去的（``yaml.safe_dump``），
    # 旧值随之消失 —— 这正是"把这张卡改回刷完即生效"该有的效果（2026-10-13）。
    if draft.activation is not None:
        payload["activation"] = draft.activation.value
    return payload, tuple(copies)


def _render_manifest(payload: dict[str, Any], *, warnings: list[str] | tuple[str, ...] = ()) -> str:
    """渲染带中文说明头的 manifest.yaml（让人打开文件就知道该改哪里）。"""
    # 组件的措辞只在这里出现一次：CPLD 包打开时的"固件清单"会让人以为拿错了文件。
    head_title = "CPLD 清单" if payload.get("component") == Component.CPLD.value else "固件清单"
    head = [
        f"# {head_title}（由 FirmwareManager 入库向导生成）",
        "#",
        "# ⚠️ 生成后请人工核对两件事：",
        "#   1) identity.pci —— 目标机 lspci -nn 实测的 [厂商ID:设备ID]",
        "#   2) version.regex —— 厂商工具输出里版本号的真实格式",
        "#",
        "# 改完本文件后必须刷新索引（向导已自动完成）：",
        "#   python scripts/build_manifest_index.py firmware",
        "#",
    ]
    if warnings:
        head.append("# 本次入库的待确认项：")
        head.extend(f"#   - {item}" for item in warnings)
        head.append("#")
    body = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, default_flow_style=False)
    return "\n".join(head) + "\n" + body
