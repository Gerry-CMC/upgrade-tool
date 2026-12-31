"""驱动目标矩阵：一份声明式 YAML 说清「哪个厂商的哪个模块，在各 OS 键上装哪个版本」。

文件放 ``config/driver_targets/<name>.yaml``（用户自撰配置，**不随 Nuitka 包交付** ——
``packaging/FirmwareManager.spec`` 只收 ``config/*.yaml`` 顶层文件）::

    schema_version: 1
    name: prod-mix
    drivers:
      - vendor: linkdata
        module: ps3stor
        default: latest
        targets:
          el8-x86_64: "2.0.0.105"
          ubuntu22.04-x86_64: latest

* ``targets`` 里的 ``latest``（以及缺省走 ``default`` 的 OS 键）= 取仓库里该
  ``(vendor, module, os_key)`` 语义序最高的版本（:meth:`DriverTargetSpec.version_for`
  返回 ``None``）；
* 其余值 = **钉死**版本；:func:`validate_matrix` 在落主机之前逐个对仓库，缺一个就整份拒用；
* 没有任何矩阵文件时用 :func:`implicit_matrix`（= 仓库里全部 ``(vendor, module)`` × latest）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import yaml

from .models import _reject_executable_keys
from .products import ProductScope
from .repository import DriverRepository

#: 版本取值 ``latest`` = 不钉版本，planner 去仓库挑语义序最高的。
LATEST: Final[str] = "latest"
TARGETS_SCHEMA_VERSIONS: Final[frozenset[int]] = frozenset({1})
DEFAULT_TARGETS_DIR: Final[Path] = Path("config") / "driver_targets"

_SAFE_VENDOR_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_SAFE_MODULE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9_]+$")
_SAFE_OS_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_MATRIX_SUFFIXES: Final[frozenset[str]] = frozenset({".yaml", ".yml"})


class DriverTargetsError(RuntimeError):
    """驱动目标矩阵不可用（文件缺失 / YAML 非法 / 点名版本不在仓库 / 厂商过滤后为空）。"""


@dataclass(frozen=True, slots=True)
class DriverTargetSpec:
    """一个驱动（``vendor`` + ``module``）在各 OS 键上的目标版本。"""

    vendor: str
    module: str
    default: str = LATEST
    targets: Mapping[str, str] = field(default_factory=dict)

    @property
    def driver_key(self) -> str:
        """``vendor/module`` —— 日志与确认文案里的驱动名。"""
        return f"{self.vendor}/{self.module}"

    def version_for(self, os_key: str) -> str | None:
        """该 OS 键的目标版本；``None`` = latest（交给 planner 去仓库选最高版本）。"""
        chosen = (self.targets.get(os_key) or self.default or LATEST).strip()
        return None if chosen.lower() == LATEST else chosen


@dataclass(frozen=True, slots=True)
class DriverTargetMatrix:
    """一份矩阵（或隐式矩阵）—— ``specs`` 顺序即计划条目的外层顺序。"""

    name: str
    specs: tuple[DriverTargetSpec, ...]
    source: Path | None = None

    def vendors(self) -> tuple[str, ...]:
        return tuple(sorted({spec.vendor for spec in self.specs}))


def _safe_key(raw: object, pattern: re.Pattern[str], kind: str, where: str) -> str:
    text = str(raw or "").strip().lower()
    if not pattern.fullmatch(text):
        msg = f"目标矩阵 {where} 的 {kind} 不合法：{raw!r}"
        raise DriverTargetsError(msg)
    return text


def _version_or_latest(raw: object, *, where: str) -> str:
    text = str(raw if raw is not None else "").strip()
    if not text:
        msg = f"目标矩阵 {where} 的版本不能为空"
        raise DriverTargetsError(msg)
    return LATEST if text.lower() == LATEST else text


def _spec_from(raw: object, *, index: int) -> DriverTargetSpec:
    where = f"drivers[{index}]"
    if not isinstance(raw, Mapping):
        msg = f"目标矩阵 {where} 必须是一个映射（vendor/module/default/targets）"
        raise DriverTargetsError(msg)
    vendor = _safe_key(raw.get("vendor"), _SAFE_VENDOR_RE, "vendor", where)
    module = _safe_key(raw.get("module"), _SAFE_MODULE_RE, "module", where)
    default = _version_or_latest(raw.get("default", LATEST), where=f"{where}.default")
    raw_targets = raw.get("targets") or {}
    if not isinstance(raw_targets, Mapping):
        msg = f"目标矩阵 {where}.targets 必须是 os_key → 版本 的映射"
        raise DriverTargetsError(msg)
    targets: dict[str, str] = {}
    for raw_key, version in raw_targets.items():
        os_key = _safe_key(raw_key, _SAFE_OS_KEY_RE, "os_key", f"{where}.targets")
        targets[os_key] = _version_or_latest(version, where=f"{where}.targets.{os_key}")
    return DriverTargetSpec(vendor=vendor, module=module, default=default, targets=targets)


def load_matrix(path: Path) -> DriverTargetMatrix:
    """读并校验一份矩阵文件；任何问题抛 :class:`DriverTargetsError`。"""
    path = Path(path)
    if not path.is_file():
        msg = f"驱动目标矩阵文件不存在：{path}"
        raise DriverTargetsError(msg)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        msg = f"驱动目标矩阵不是合法 YAML：{path}：{exc}"
        raise DriverTargetsError(msg) from exc
    if not isinstance(raw, Mapping):
        msg = f"驱动目标矩阵顶层必须是映射：{path}"
        raise DriverTargetsError(msg)
    try:
        _reject_executable_keys(dict(raw))
    except ValueError as exc:
        msg = f"驱动目标矩阵含禁用键：{exc}"
        raise DriverTargetsError(msg) from exc
    schema_version = raw.get("schema_version", 1)
    if schema_version not in TARGETS_SCHEMA_VERSIONS:
        msg = (
            f"不支持的目标矩阵 schema_version={schema_version!r}，"
            f"本版本支持 {sorted(TARGETS_SCHEMA_VERSIONS)}"
        )
        raise DriverTargetsError(msg)
    rows = raw.get("drivers")
    if not isinstance(rows, list) or not rows:
        msg = f"驱动目标矩阵 {path} 的 drivers 必须是非空列表"
        raise DriverTargetsError(msg)
    specs: list[DriverTargetSpec] = []
    seen: set[tuple[str, str]] = set()
    for index, row in enumerate(rows):
        spec = _spec_from(row, index=index)
        key = (spec.vendor, spec.module)
        if key in seen:
            msg = f"目标矩阵里重复声明了驱动：{spec.driver_key}"
            raise DriverTargetsError(msg)
        seen.add(key)
        specs.append(spec)
    name = str(raw.get("name") or path.stem).strip()
    return DriverTargetMatrix(name=name, specs=tuple(specs), source=path)


def discover_matrices(directory: Path = DEFAULT_TARGETS_DIR) -> tuple[Path, ...]:
    """目录下所有矩阵文件（``*.yaml`` / ``*.yml``，按名字排序）；目录不存在返回空元组。"""
    directory = Path(directory)
    if not directory.is_dir():
        return ()
    found = {
        path
        for pattern in ("*.yaml", "*.yml")
        for path in directory.glob(pattern)
        if path.is_file()
    }
    return tuple(sorted(found))


def resolve_matrix_file(raw: str, *, targets_dir: Path = DEFAULT_TARGETS_DIR) -> Path:
    """``--matrix`` 取值：含路径分隔符或以 ``.yaml/.yml`` 结尾按路径，否则按 ``<targets_dir>/<name>.yaml``。"""
    text = (raw or "").strip()
    candidate = Path(text)
    if "/" in text or "\\" in text or candidate.suffix.lower() in _MATRIX_SUFFIXES:
        return candidate
    return Path(targets_dir) / f"{text}.yaml"


def implicit_matrix(repository: DriverRepository) -> DriverTargetMatrix:
    """没指定矩阵时的隐式矩阵：仓库里全部 ``(vendor, module)`` × latest。"""
    specs = tuple(
        DriverTargetSpec(vendor=vendor, module=module) for vendor, module in repository.drivers()
    )
    if not specs:
        msg = "驱动仓库里没有任何驱动（没有 driver.yaml），无法推断目标范围"
        raise DriverTargetsError(msg)
    return DriverTargetMatrix(name="(仓库全量 latest)", specs=specs, source=None)


def validate_matrix(matrix: DriverTargetMatrix, repository: DriverRepository) -> None:
    """落主机之前把矩阵点名的驱动与版本在仓库里对一遍；不对就整份拒用（不碰主机）。"""
    available = set(repository.drivers())
    for spec in matrix.specs:
        if (spec.vendor, spec.module) not in available:
            msg = f"驱动目标矩阵 {matrix.name} 里的 {spec.driver_key} 在驱动仓库里不存在"
            raise DriverTargetsError(msg)
        for os_key, version in sorted(spec.targets.items()):
            if version == LATEST:
                continue
            picked = repository.select(
                vendor=spec.vendor, module=spec.module, os_key=os_key, version=version
            )
            if picked is None:
                msg = (
                    f"驱动目标矩阵 {matrix.name} 指定 {spec.driver_key} 在 {os_key} 装 {version}，"
                    "但驱动仓库里没有这个版本"
                )
                raise DriverTargetsError(msg)


def build_scope(
    repository: DriverRepository,
    *,
    matrix_ref: str = "",
    vendors: Sequence[str] = (),
    targets_dir: Path = DEFAULT_TARGETS_DIR,
    product_scope: ProductScope | None = None,
) -> DriverTargetMatrix:
    """矩阵解析 + 厂商过滤 + 版本校对 → 本次要跑的驱动范围（CLI 与 GUI 共用这一条路径）。

    ``matrix_ref`` 为空 = 隐式矩阵（仓库全量 latest）；``vendors`` 非空则只保留这些厂商（空 = 全部）。
    ``product_scope`` 是升级配置里选中的产品型号：非空则只保留这些型号所属厂商的驱动。
    同一台主机上还有哪些卡要被处理，由 :func:`~firmware_manager.drivers.planner._card_block`
    按选中型号的 PCI 身份逐主机判（这里只管厂商级收窄）。
    """
    if (matrix_ref or "").strip():
        matrix = load_matrix(resolve_matrix_file(matrix_ref, targets_dir=targets_dir))
    else:
        matrix = implicit_matrix(repository)
    explicit = {vendor.strip().lower() for vendor in vendors if vendor and vendor.strip()}
    selected_scope = product_scope if product_scope is not None and product_scope.active else None
    selected = selected_scope.vendors() if selected_scope is not None else set()
    if explicit and selected and not (explicit & selected):
        raise DriverTargetsError(
            f"选中的产品型号（{'、'.join(selected_scope.labels())}）与厂商筛选 "
            f"{sorted(explicit)} 没有交集（型号厂商：{sorted(selected)}）"
        )
    wanted = (explicit & selected) if (explicit and selected) else (explicit or selected)
    if wanted:
        specs = tuple(spec for spec in matrix.specs if spec.vendor in wanted)
        if not specs:
            if selected_scope is not None:
                msg = (
                    f"选中的产品型号（{'、'.join(selected_scope.labels())}）在矩阵 "
                    f"{matrix.name} 里没有对应驱动（厂商：{sorted(wanted)}）"
                )
            else:
                msg = f"矩阵 {matrix.name} 里没有厂商 {sorted(wanted)} 的驱动"
            raise DriverTargetsError(msg)
        matrix = DriverTargetMatrix(name=matrix.name, specs=specs, source=matrix.source)
    validate_matrix(matrix, repository)
    return matrix


__all__ = [
    "DEFAULT_TARGETS_DIR",
    "LATEST",
    "TARGETS_SCHEMA_VERSIONS",
    "DriverTargetMatrix",
    "DriverTargetSpec",
    "DriverTargetsError",
    "build_scope",
    "discover_matrices",
    "implicit_matrix",
    "load_matrix",
    "resolve_matrix_file",
    "validate_matrix",
]
