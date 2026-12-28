"""驱动包仓库：``drivers/<vendor>/<module>/<os_key>/<version>/driver.yaml`` + ``DRIVERS.sha256``。

与固件仓库（``firmware_repo/``）**同一套防篡改口径**：

* 索引逐行列出 ``driver.yaml`` **与它声明的包文件**的 sha256（``<sha256>  <相对路径>``，
  与 ``sha256sum`` 输出兼容，路径相对仓库根且**不带 ``./`` 前缀**）；
* 缺索引 / 未登记 / 哈希不符 → 整仓拒载（:class:`DriverRepositoryError`），
  防「往目录里塞一个 YAML + 一个 rpm 就能给目标机装任意驱动」；
* 索引校验复用 :class:`~firmware_manager.firmware_repo.manifest_index.ManifestIndexValidator`
  （它的 ``index_file`` 参数就是为此存在的），**不另写一份解析/比对**。

选包规则：同 ``vendor`` + ``os_key`` 取 ``version_compare`` 语义序最高的一版
（**禁止字符串排序** —— ``2.9.0.1`` 会排在 ``2.10.0.6`` 前面）；点名版本时必须
``version_compare == 0``，找不到返回 ``None``（不猜）。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cmp_to_key
from pathlib import Path
from typing import Final

import yaml
from pydantic import ValidationError

from ..errors import ManifestSchemaError
from ..firmware_repo.manifest_index import ManifestIndexValidator
from ..hashing import sha256_file
from ..versioning import version_compare
from .models import DriverManifest

DRIVERS_INDEX_NAME: Final[str] = "DRIVERS.sha256"
MANIFEST_FILE_NAME: Final[str] = "driver.yaml"


class DriverRepositoryError(RuntimeError):
    """驱动仓库不可用（缺索引 / 未登记 / 哈希不符 / driver.yaml 非法）。"""


@dataclass(frozen=True, slots=True)
class DriverCandidate:
    """一份可安装的驱动包：清单 + 清单路径 + 包文件路径（三者同目录）。"""

    manifest: DriverManifest
    manifest_path: Path
    package_path: Path


def _manifest_paths(root: Path) -> list[Path]:
    """仓库里所有 ``driver.yaml``（四层目录：``<vendor>/<module>/<os_key>/<version>/``）。"""
    if not root.is_dir():
        return []
    return sorted(root.glob(f"*/*/*/*/{MANIFEST_FILE_NAME}"))


def _load_manifest(manifest_path: Path) -> DriverManifest:
    """读并校验一份 driver.yaml；任何问题都包成 :class:`DriverRepositoryError`。"""
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        return DriverManifest.model_validate(raw)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        msg = f"driver.yaml 非法：{manifest_path}：{exc}"
        raise DriverRepositoryError(msg) from exc


def _relative(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def build_index_text(root: Path) -> str:
    """扫描仓库生成 ``DRIVERS.sha256`` 正文（``driver.yaml`` + 声明的包文件）。"""
    root = Path(root)
    lines: list[str] = []
    for manifest_path in _manifest_paths(root):
        manifest = _load_manifest(manifest_path)
        package_path = manifest_path.parent / manifest.package.file
        for path in (manifest_path, package_path):
            if not path.is_file():
                msg = f"driver.yaml 声明的包文件不存在：{path}（清单 {manifest_path}）"
                raise DriverRepositoryError(msg)
            lines.append(f"{sha256_file(path)}  {_relative(root, path)}")
    return "\n".join(lines) + ("\n" if lines else "")


def write_driver_index(root: Path) -> int:
    """写出 ``DRIVERS.sha256``，返回登记条目数（``newline=\"\"``：按 LF 落盘）。"""
    root = Path(root)
    text = build_index_text(root)
    (root / DRIVERS_INDEX_NAME).write_text(text, encoding="utf-8", newline="")
    return len(text.splitlines())


class DriverRepository:
    """``drivers/`` 目录的只读视图。所有方法都可能抛 :class:`DriverRepositoryError`。"""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    @property
    def root(self) -> Path:
        return self._root

    def _validator(self) -> ManifestIndexValidator:
        return ManifestIndexValidator(self._root, index_file=self._root / DRIVERS_INDEX_NAME)

    def load_all(self) -> tuple[DriverCandidate, ...]:
        """加载整仓；缺索引、未登记、哈希不符、清单非法 → :class:`DriverRepositoryError`。"""
        validator = self._validator()
        if not validator.exists:
            msg = f"驱动仓库缺少完整性清单 {DRIVERS_INDEX_NAME}：{validator.index_path}"
            raise DriverRepositoryError(msg)
        try:
            checked = validator.verify_all()
        except ManifestSchemaError as exc:
            raise DriverRepositoryError(str(exc)) from exc
        if not checked.is_success:
            raise DriverRepositoryError(checked.message)

        candidates: list[DriverCandidate] = []
        for manifest_path in _manifest_paths(self._root):
            if not validator.is_registered(manifest_path):
                msg = f"驱动清单未登记（未在 {DRIVERS_INDEX_NAME} 中）：{manifest_path}"
                raise DriverRepositoryError(msg)
            manifest = _load_manifest(manifest_path)
            package_path = manifest_path.parent / manifest.package.file
            if not validator.is_registered(package_path):
                msg = f"驱动包未登记（未在 {DRIVERS_INDEX_NAME} 中）：{package_path}"
                raise DriverRepositoryError(msg)
            candidates.append(DriverCandidate(manifest, manifest_path, package_path))
        return tuple(candidates)

    def select(
        self, *, vendor: str, module: str, os_key: str, version: str | None = None
    ) -> DriverCandidate | None:
        """同 ``vendor`` + ``module`` + ``os_key`` 取语义序最高版本；``version`` 点名时须精确命中。"""
        vendor_key = (vendor or "").strip().lower()
        module_key = (module or "").strip().lower()
        matches = [
            candidate
            for candidate in self.load_all()
            if candidate.manifest.vendor_key == vendor_key
            and candidate.manifest.module == module_key
            and candidate.manifest.os_key == os_key
        ]
        if version is not None:
            for candidate in matches:
                if version_compare(candidate.manifest.version, version).order == 0:
                    return candidate
            return None
        if not matches:
            return None

        def _cmp(left: DriverCandidate, right: DriverCandidate) -> int:
            return version_compare(left.manifest.version, right.manifest.version).order or 0

        ordered = sorted(matches, key=cmp_to_key(_cmp))
        return ordered[-1]

    def os_keys(self, *, vendor: str, module: str) -> tuple[str, ...]:
        """某驱动（``vendor`` + ``module``）在仓库里出现过的 ``os_key``（排序）。

        只给「缺包」提示用：主机按次版本算出来的 OS 键（如 ``el9.1-x86_64``）在仓库里没有时，
        说明仓库里「有的」是哪些键，省得现场猜是仓库路径写错还是确实没这个内核的包。
        """
        vendor_key = (vendor or "").strip().lower()
        module_key = (module or "").strip().lower()
        return tuple(
            sorted(
                {
                    candidate.manifest.os_key
                    for candidate in self.load_all()
                    if candidate.manifest.vendor_key == vendor_key
                    and candidate.manifest.module == module_key
                }
            )
        )

    def vendors(self) -> tuple[str, ...]:
        """仓库里出现过的厂商键（小写，去重排序）。"""
        return tuple(sorted({c.manifest.vendor_key for c in self.load_all()}))

    def drivers(self) -> tuple[tuple[str, str], ...]:
        """仓库里出现过的 ``(vendor, module)`` 键（小写，去重排序）—— 隐式目标矩阵用它。"""
        return tuple(
            sorted({(c.manifest.vendor_key, c.manifest.module) for c in self.load_all()})
        )

    def verify(self) -> tuple[str, ...]:
        """只读体检：返回问题清单（空 = 干净）。**不抛异常**，供 CLI 打印。"""
        validator = self._validator()
        problems: list[str] = []
        if not validator.exists:
            problems.append(f"缺少索引文件 {DRIVERS_INDEX_NAME}：{validator.index_path}")
        else:
            try:
                found = validator.find_problems()
            except ManifestSchemaError as exc:
                return (str(exc),)
            problems.extend(f"索引登记的文件缺失：{item}" for item in found.missing)
            problems.extend(f"哈希不符：{item}" for item in found.mismatched)

            for manifest_path in _manifest_paths(self._root):
                if not validator.is_registered(manifest_path):
                    problems.append(f"未登记：{_relative(self._root, manifest_path)}")
        if not _manifest_paths(self._root) and self._root.is_dir():
            legacy = sorted(self._root.glob("*/*/*/driver.yaml"))
            if legacy:
                problems.append(
                    "旧版三层布局不被识别："
                    f"{_relative(self._root, legacy[0].parent)}"
                    "（本版本要求四层 <vendor>/<module>/<os_key>/<version>，请重新入库）"
                )
        return tuple(problems)
