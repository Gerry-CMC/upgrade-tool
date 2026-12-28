"""驱动包入库：本地 rpm/deb → 仓库目录 + ``driver.yaml`` → 整仓重建 ``DRIVERS.sha256``。

与固件入库（``firmware_repo/publisher.py::publish``）同一套路：

* **落盘前**把该校验的都校验完（版本可解析、后缀与格式一致、``os_key`` 以 ``-<arch>``
  结尾、仓库现状体检干净）—— 失败不留下半成品目录；
* 落盘顺序：拷包 → 写 ``driver.yaml`` → 整仓重建 ``DRIVERS.sha256`` → 立刻 ``verify()``；
* 任何一步失败都抛 :class:`DriverRepositoryError`，调用方按一条消息展示即可。

同一 ``<vendor>/<module>/<os_key>/<version>/`` 重复入库 = 覆盖（与「导入固件镜像」同名覆盖同口径）；
包文件名变了的话，旧包文件随之删掉，不留未登记的孤儿文件。
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import ValidationError

from ..hashing import sha256_file
from .models import DriverManifest
from .repository import (
    DRIVERS_INDEX_NAME,
    MANIFEST_FILE_NAME,
    DriverRepository,
    DriverRepositoryError,
    write_driver_index,
)

#: 本地包后缀 → ``package.format``（driver.yaml 只认 rpm / deb）。
SUFFIX_FORMATS: dict[str, str] = {".rpm": "rpm", ".deb": "deb"}

#: 包文件名里的架构别名 → ``os_key`` 用的 ``uname -m`` 写法。
ARCH_ALIASES: dict[str, str] = {"amd64": "x86_64", "arm64": "aarch64"}

_SAFE_SEGMENT_RE: re.Pattern[str] = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_VERSION_GUESS_RE: re.Pattern[str] = re.compile(r"\d+(?:\.\d+)+")
_ARCH_GUESS_RE: re.Pattern[str] = re.compile(r"(?:x86_64|aarch64|ppc64le|s390x|amd64|arm64)")


@dataclass(frozen=True, slots=True)
class DriverDraft:
    """一次驱动入库的输入（界面表单 / CLI 参数都是它的搬运工）。"""

    vendor: str
    module: str
    version: str
    os_key: str
    package_file: Path
    #: 留空 = 按包文件名推导（``guess_driver_fields``）。
    package_name: str = ""
    #: 留空 = 按文件后缀（``.rpm`` / ``.deb``）。
    package_format: str = ""
    #: 支持的产品卡 PCI 身份（``vvvv:dddd`` / ``vvvv:dddd:svvv:sddd``）；空 = 不限卡。
    pci_ids: tuple[str, ...] = ()
    #: 留空 = ``<vendor_key>-<module>-<os_key>-<version>``。
    manifest_id: str = ""


@dataclass(frozen=True, slots=True)
class DriverPublishResult:
    """入库结果：路径 + 条目数 + 是否覆盖（供界面 / CLI 原样展示）。"""

    manifest_path: Path
    package_path: Path
    index_path: Path
    index_entries: int
    manifest: DriverManifest
    overwritten: bool


def arch_of(os_key: str) -> str:
    """``os_key`` 的架构段（最后一个 ``-`` 之后）；没有则返回空串。"""
    head, sep, arch = os_key.strip().rpartition("-")
    return arch if sep and head else ""


def guess_driver_fields(file_name: str) -> tuple[str, str, str]:
    """从包文件名猜 ``(package_name, version, arch)`` —— 只用于表单**预填**。

    ``ps3stor-1.2.3-1.el8.x86_64.rpm`` → ``("ps3stor", "1.2.3", "x86_64")``；
    ``ps3stor_1.2.3-1_amd64.deb`` → ``("ps3stor", "1.2.3", "x86_64")``；
    猜不出来的段返回空串（**不猜**），由用户在表单里填。
    """
    stem = Path(file_name).stem
    name = ""
    version = ""
    match = _VERSION_GUESS_RE.search(stem)
    if match:
        version = match.group(0)
        name = stem[: match.start()].rstrip("-_")
    if not name:
        name = stem.split("-")[0].split("_")[0]
    arch_match = _ARCH_GUESS_RE.search(stem)
    arch = ""
    if arch_match:
        token = arch_match.group(0)
        arch = ARCH_ALIASES.get(token, token)
    return name, version, arch


#: 包文件名里的发行版标记 → ``os_key`` 的「族+版本」段。**必须与 ``osinfo.os_key`` 的产出
#: 逐字一致**（``el8`` / ``ubuntu22.04`` / ``debian12`` / ``kylinv10`` / ``openeuler22``）。
_OS_KEY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # el 家族带**次版本**（el9.1）：内核模块 ABI 按 RHEL 次版本分家，与 osinfo.os_key 同口径。
    # 次版本只吃 1~2 位数字，避免把 el9.20241028 这种「主版本 + 日期」的标签误判成次版本。
    (
        re.compile(r"(?:^|[._\-+])(?:el|rhel|centos|rocky|alma(?:linux)?)(\d+(?:\.\d{1,2})?)"),
        "el{v}",
    ),
    (re.compile(r"ubuntu[._\-]?(\d+\.\d+)"), "ubuntu{v}"),
    (re.compile(r"(?:debian|\+deb)[._\-]?(\d+)"), "debian{v}"),
    (re.compile(r"(?:^|[._\-+])(?:kylin|ky)v?(\d+)"), "kylinv{v}"),
    (re.compile(r"openeuler[._\-]?(\d+)"), "openeuler{v}"),
)


def guess_os_key(file_name: str, arch: str = "") -> str:
    """从包文件名猜 ``os_key``：``ps3stor-1.2.3-1.el8.x86_64.rpm`` → ``el8-x86_64``。

    猜不出来返回空串（**不猜**）—— 由用户在表单/表格里填。``arch`` 留空则从文件名推。
    """
    stem = Path(file_name).stem.lower()
    arch_part = (arch or guess_driver_fields(file_name)[2]).strip().lower()
    if not arch_part:
        return ""
    for pattern, template in _OS_KEY_PATTERNS:
        match = pattern.search(stem)
        if match:
            return f"{template.format(v=match.group(1))}-{arch_part}"
    return ""


def render_manifest(manifest: DriverManifest) -> str:
    """``driver.yaml`` 正文（键序固定、两格缩进；LF 落盘由调用方保证）。"""
    payload = manifest.model_dump(mode="json")
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _previous_package_name(manifest_path: Path) -> str:
    """读盘上旧 ``driver.yaml`` 声明的包文件名；读不出返回空串。"""
    if not manifest_path.is_file():
        return ""
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        old = DriverManifest.model_validate(raw)
    except (OSError, yaml.YAMLError, ValidationError):
        return ""
    return old.package.file


@dataclass(frozen=True, slots=True)
class _Prepared:
    """一条已通过全部校验、但还没落盘的入库任务。"""

    manifest: DriverManifest
    source: Path
    target_dir: Path
    manifest_path: Path
    package_path: Path


def _prepare(root: Path, draft: DriverDraft) -> _Prepared:
    source = Path(draft.package_file)
    if not source.is_file():
        msg = f"驱动包文件不存在：{source}"
        raise DriverRepositoryError(msg)

    detected = SUFFIX_FORMATS.get(source.suffix.lower(), "")
    if not detected:
        msg = f"只支持 .rpm / .deb 驱动包：{source.name}"
        raise DriverRepositoryError(msg)
    fmt = draft.package_format.strip().lower() or detected
    if fmt != detected:
        msg = f"包格式与文件后缀不一致：format={fmt}，文件 {source.name}"
        raise DriverRepositoryError(msg)

    os_key = draft.os_key.strip().lower()
    arch = arch_of(os_key)
    if not arch:
        msg = f"os_key 必须以 -<arch> 结尾（如 el8-x86_64）：{draft.os_key!r}"
        raise DriverRepositoryError(msg)

    vendor = draft.vendor.strip()
    vendor_key = vendor.lower()
    if not _SAFE_SEGMENT_RE.fullmatch(vendor_key):
        msg = f"厂商键只能用小写字母/数字/. _ -（目录名就是它）：{draft.vendor!r}"
        raise DriverRepositoryError(msg)

    module = draft.module.strip()
    version = draft.version.strip()
    package_name = draft.package_name.strip() or guess_driver_fields(source.name)[0]
    manifest_id = draft.manifest_id.strip() or f"{vendor_key}-{module}-{os_key}-{version}"
    payload: dict[str, object] = {
        "schema_version": 1,
        "id": manifest_id,
        "vendor": vendor,
        "module": module,
        "version": version,
        "os_key": os_key,
        "arch": arch,
        "package": {
            "format": fmt,
            "name": package_name,
            "file": source.name,
            "sha256": sha256_file(source),
        },
    }
    pci_ids = tuple(draft.pci_ids)
    if pci_ids:
        payload["pci_ids"] = list(pci_ids)
    try:
        manifest = DriverManifest.model_validate(payload)
    except ValidationError as exc:
        msg = f"driver.yaml 校验未通过：{exc}"
        raise DriverRepositoryError(msg) from exc

    # 四层布局：drivers/<vendor>/<module>/<os_key>/<version>/
    target_dir = root / vendor_key / manifest.module / manifest.os_key / manifest.version
    return _Prepared(
        manifest=manifest,
        source=source,
        target_dir=target_dir,
        manifest_path=target_dir / MANIFEST_FILE_NAME,
        package_path=target_dir / manifest.package.file,
    )


def publish_drivers(root: Path, drafts: Sequence[DriverDraft]) -> tuple[DriverPublishResult, ...]:
    """批量入库：**全量校验 → 逐条落盘 → 索引只重建一次 → 体检一次**。

    :raises DriverRepositoryError: 任一输入不合法（此时一个字节都不落）/ 仓库现状脏 / 落盘后体检未过。
    """
    root = Path(root)
    if not drafts:
        msg = "没有要入库的驱动包"
        raise DriverRepositoryError(msg)
    prepared = [_prepare(root, draft) for draft in drafts]

    seen: set[Path] = set()
    for item in prepared:
        if item.target_dir in seen:
            msg = f"同一批次里目标目录重复：{item.target_dir}"
            raise DriverRepositoryError(msg)
        seen.add(item.target_dir)

    if (root / DRIVERS_INDEX_NAME).exists():
        problems = DriverRepository(root).verify()
        if problems:
            detail = "\n  ".join(problems)
            msg = f"驱动仓库当前体检未通过，先修好再入库：\n  {detail}"
            raise DriverRepositoryError(msg)

    written: list[tuple[_Prepared, bool]] = []
    for item in prepared:
        item.target_dir.mkdir(parents=True, exist_ok=True)
        overwritten = item.manifest_path.exists() or item.package_path.exists()
        previous = _previous_package_name(item.manifest_path)
        if item.source.resolve() != item.package_path.resolve():
            shutil.copy2(item.source, item.package_path)
        if previous and previous != item.manifest.package.file:
            (item.target_dir / previous).unlink(missing_ok=True)
        item.manifest_path.write_text(render_manifest(item.manifest), encoding="utf-8", newline="")
        written.append((item, overwritten))

    entries = write_driver_index(root)
    problems = DriverRepository(root).verify()
    if problems:
        detail = "；".join(problems)
        msg = f"入库后驱动仓库体检未通过：{detail}"
        raise DriverRepositoryError(msg)
    return tuple(
        DriverPublishResult(
            manifest_path=item.manifest_path,
            package_path=item.package_path,
            index_path=root / DRIVERS_INDEX_NAME,
            index_entries=entries,
            manifest=item.manifest,
            overwritten=overwritten,
        )
        for item, overwritten in written
    )


def publish_driver(root: Path, draft: DriverDraft) -> DriverPublishResult:
    """单包入库 = 批量的特例（保留旧签名，界面与既有调用方不用改）。"""
    return publish_drivers(root, (draft,))[0]
