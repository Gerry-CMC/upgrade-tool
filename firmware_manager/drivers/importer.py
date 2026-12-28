"""厂商发布目录 → 驱动入库草稿（「选文件夹」背后的解析器）—— 纯函数，零 Qt / 零 SSH。

厂商（PS3 / 天鹰）的驱动发布树和本工具的仓库不一样，通常长这样::

    Drivers/<OS>/rpms/<包>             # PS3：<OS>/rpms|deb|bootable|disks
    Drivers/<OS>/deb/<包>
    Drivers/<ARCH>/Linux/<OS>/<包>     # 天鹰：X86_64/Linux/RHEL8/sxe2-2.4.0.15-1_rhel_8.2.x86_64.rpm

本模块只做一件事：**把一棵发布树翻译成一组「每包一行」的入库草稿**（:class:`ImportRow`），
校验 / 落盘 / 建索引仍然全部交给 :func:`publish.publish_drivers`。

规则：

* 只收 ``.rpm`` / ``.deb``；``bootable/`` ``disks/`` ``windows/`` ``__MACOSX/`` 下的东西一律不看
  （kdump 启动盘安装包、整盘 ISO、Windows 驱动都不是这里的驱动包）；
* **模块名每行各自一个**（一个 OS 目录里常同时有 ``sxe2`` ``sxe2rdma`` ``sxe2vf`` ``sxe2-ofed``），
  按包名推，``-`` 归一成 ``_``（``driver.yaml`` 的 module 只认 ``[a-z0-9_]+``）；
* ``os_key`` = **目录名定族 + 文件名定版本**，最后交 :func:`osinfo.os_key` ——
  与目标机扫描用的是同一个函数，不会出现「上传时一种写法、扫描时另一种写法」；
* el 家族的次版本**保留在 os_key 里**（``el9.1-x86_64``）：内核模块 ABI 按 RHEL 次版本分家，
  截成 ``el9`` 会让 ``el9.0``…``el9.5`` 六个包互相同键去重（只剩一个，9.x 主机拿到哪个看运气）；
* 同一 ``(模块, os_key, 版本)`` 命中多个包（同一 OS 键下的泛化包 vs 特定内核包，如
  ``an8.9`` × ``an8.9_4.19.91``）只留一个：先比「文件名的数字 token 少」（通用包优先），
  再比数值大的；被丢的记在 ``note`` 里，不是悄悄丢；
* 架构不认（``loongarch64`` / ``mips64el`` 等）或连族都认不出的包**跳过并写进 note**，
  不让它们拖住整批入库。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path

from .osinfo import os_key as build_os_key
from .publish import guess_driver_fields

#: 发布树里这些目录不是驱动包（按目录名比较，大小写无关）。
SKIP_DIR_NAMES: frozenset[str] = frozenset({"bootable", "disks", "windows", "__macosx"})

#: 只认这俩后缀（``driver.yaml`` 的 package.format 就是它们）。
PACKAGE_SUFFIXES: tuple[str, ...] = (".rpm", ".deb")

#: 目录名字母段 → ``/etc/os-release`` 的 ``ID``（小写）。
#: 映射到真实 ID 之后，版本号怎么取、怎么拼都交 ``osinfo.os_key``。
_DIR_OS_ID: dict[str, str] = {
    "redhat": "rhel",
    "rhel": "rhel",
    "centos": "centos",
    "rocky": "rocky",
    "almalinux": "almalinux",
    "bigcloud": "bclinux",
    "bclinux": "bclinux",
    "anolisos": "anolis",
    "anolis": "anolis",
    "euler": "openeuler",
    "euleros": "euleros",
    "openeuler": "openeuler",
    "kylin": "kylin",
    "kylinsec": "kylinsec",
    "uos": "uos",
    "uniontech": "uos",
    "suse": "sles",
    "sles": "sles",
    "ubuntu": "ubuntu",
    "debian": "debian",
    "tencentos": "tencentos",
    "ctyunos": "ctyunos",
    "culinux": "culinux",
    "ningos": "ningos",
    "newstart": "newstart",
    "nfs": "nfs",
    "linxos": "linxos",
    "keyarch": "keyarch",
    "opencloud": "opencloudos",
    "paralinux": "paralinux",
    "starstoros": "starstoros",
}

#: 每个族在**文件名**里的标记（按顺序试）。文件名像 ``sxe2-2.4.0.15-1_Bclinux_21_10u4.x86_64.rpm``
#: —— 标记后面紧跟的就是该族的版本号。
_OS_FILE_TAGS: dict[str, tuple[str, ...]] = {
    "rhel": ("el", "rhel", "centos", "rocky", "alma"),
    "centos": ("el", "centos"),
    "rocky": ("el", "rocky"),
    "almalinux": ("el", "alma"),
    "anolis": ("anolisos", "anolis", "an"),
    "openeuler": ("openeuler", "oe"),
    "euleros": ("euleros",),
    "kylin": ("kylin", "ky"),
    "kylinsec": ("kylinsec",),
    "ubuntu": ("ubuntu",),
    "debian": ("debian",),
    "uos": ("uos", "uniontech"),
    "sles": ("sles", "sle"),
    "tencentos": ("tencent",),
    "bclinux": ("bclinux", "bigcloud", "el"),
    "ctyunos": ("ctyunos",),
    "culinux": ("culinux", "ule"),
    "ningos": ("ningos", "nos"),
    "newstart": ("newstart", "zncgs"),
    "nfs": ("nfs",),
    "linxos": ("linxos", "linx"),
    "keyarch": ("keyarch",),
    "opencloudos": ("opencloud",),
    "paralinux": ("paralinux",),
    "starstoros": ("starstor",),
}

#: 这些族喂给 ``osinfo.os_key`` 的版本串要带 ``v`` 前缀（Kylin 的 ``VERSION_ID`` 就是 ``V10``）。
_VERSION_PREFIX: dict[str, str] = {"kylin": "v"}

#: 这些族要「完整版本」（与 ``osinfo._FULL_VERSION_FAMILIES`` 对齐）。
#: ``rhel`` / ``centos`` / ``rocky`` / ``almalinux`` 都要保留次版本：``el9.1`` 与 ``el9.5``
#: 是两个不同的内核 ABI（厂商按次版本分别出包），截成 ``el9`` 会让它们互相互吞 / 装错包。
#: CentOS Stream 的包名没有次版本（``..._el9_20241028``），正则匹配不到带点数字就退回目录里的
#: 主版本 / 文件名里的主版本 → 仍是 ``el9-x86_64``。
_FULL_VERSION: frozenset[str] = frozenset({"ubuntu", "debian", "rhel", "centos", "rocky", "almalinux"})

_VERSION_INTS_RE: re.Pattern[str] = re.compile(r"\d+")
_DIR_HEAD_RE: re.Pattern[str] = re.compile(r"^([A-Za-z][A-Za-z]*?)[._-]?([0-9][0-9A-Za-z._]*)?$")
_DIR_NO_OS_RE: frozenset[str] = frozenset(
    {"linux", "drivers", "driver", "rpm", "rpms", "deb", "package", "packages"}
)


@dataclass(frozen=True, slots=True)
class ImportRow:
    """一个包一行的入库草稿；``keep=False`` 表示被跳过/去重丢掉的（``note`` 说为什么）。"""

    package_file: Path
    module: str
    os_key: str
    version: str
    arch: str
    package_name: str
    keep: bool = True
    note: str = ""


def normalize_module(text: str) -> str:
    """包名 → 合法 ``module``（小写、非字母数字归一成 ``_``；``sxe2-ofed`` → ``sxe2_ofed``）。"""
    cleaned = re.sub(r"[^a-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return re.sub(r"_+", "_", cleaned)


def iter_package_files(folder: Path) -> tuple[Path, ...]:
    """递归收集 ``folder`` 下的 ``.rpm`` / ``.deb``（跳过 ``bootable/`` 这类目录），按路径排序。"""
    root = Path(folder)
    if not root.is_dir():
        return ()
    found: list[Path] = []
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            children = sorted(current.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_dir():
                if child.name.lower() in SKIP_DIR_NAMES or child.name.startswith("."):
                    continue
                stack.append(child)
            elif child.suffix.lower() in PACKAGE_SUFFIXES:
                found.append(child)
    return tuple(sorted(found))


def _arch_from_path(path: Path, root: Path) -> str:
    for part in path.relative_to(root).parts:
        token = part.lower().replace("-", "_")
        if token in {"x86_64", "amd64"}:
            return "x86_64"
        if token in {"arm", "aarch64", "arm64"}:
            return "aarch64"
    return ""


def _dir_os_id(name: str) -> tuple[str, str]:
    """目录名 → ``(os_id, 目录里的版本数字)``；认不出来给 ``("", "")``。"""
    head = re.sub(r"-(?:x86_64|aarch64|amd64|arm64|arm)$", "", name.strip(), flags=re.I)
    match = _DIR_HEAD_RE.match(head)
    if not match:
        return "", ""
    letters = match.group(1).strip("_").lower()
    if letters in _DIR_NO_OS_RE:
        return "", ""
    digits = (match.group(2) or "").strip("._")
    return _DIR_OS_ID.get(letters, ""), digits


def _tag_pattern(tag: str, *, full: bool) -> re.Pattern[str]:
    digits = r"(\d+\.\d+)" if full else r"(\d+(?:[._]\d+)*)"
    return re.compile(rf"(?:^|[._\-]){re.escape(tag)}[A-Za-z_]{{0,12}}?[._\-]?v?{digits}", re.I)


def _normalize_version(os_id: str, raw: str) -> str:
    """文件名里的版本 → ``osinfo.os_key`` 认的那种写法。"""
    if not raw:
        return ""
    value = raw.replace("_", ".")
    if os_id in _FULL_VERSION:
        value = ".".join(value.split(".")[:2])  # 22.04.2 → 22.04（与 VERSION_ID 一致）
    if os_id == "openeuler" and len(value) == 4 and value.isdigit():
        value = value[:2]  # oe2203 → 22（与 VERSION_ID=22.03 的主版本一致）
    prefix = _VERSION_PREFIX.get(os_id, "")
    if prefix and value.isdigit():
        value = f"{prefix}{value}"
    return value


def _version_from_file(stem: str, os_id: str) -> str:
    """按 ``os_id`` 的标记在文件名里取版本；取不到给空串。"""
    full = os_id in _FULL_VERSION
    for tag in _OS_FILE_TAGS.get(os_id, ()):
        match = _tag_pattern(tag, full=full).search(stem.lower())
        if match:
            return _normalize_version(os_id, match.group(1))
    return ""


def _os_from_file(stem: str) -> tuple[str, str]:
    """目录没给族时的兜底：按文件名里的**主标记**定族（长标记优先）。

    只用每个族的第一个标记（``el`` 是 rhel 的别名，不能抢 ``bclinux`` 的 ``bclinux``）。
    """
    lowered = stem.lower()
    primary = {os_id: tags[0] for os_id, tags in _OS_FILE_TAGS.items()}
    for tag in sorted(primary.values(), key=len, reverse=True):
        os_id = next(key for key, value in primary.items() if value == tag)
        if not _tag_pattern(tag, full=os_id in _FULL_VERSION).search(lowered):
            continue
        version = _version_from_file(lowered, os_id)
        if version:
            return os_id, version
    return "", ""


def guess_os_key_from_path(path: Path, root: Path) -> str:
    """``<发布树里的包>`` → ``os_key``（目录定族 + 文件名定版本，缺一给空串，不猜）。"""
    _name, _version, file_arch = guess_driver_fields(path.name)
    arch = file_arch or _arch_from_path(path, root)
    if not arch:
        return ""
    stem = path.stem
    os_id = ""
    dir_digits = ""
    for part in reversed(path.relative_to(root).parts[:-1]):
        found_id, digits = _dir_os_id(part)
        if found_id:
            os_id, dir_digits = found_id, digits
            break
    if not os_id:
        os_id, version = _os_from_file(stem)
        return build_os_key(os_id, version, arch) if version else ""
    version = _version_from_file(stem, os_id) or _normalize_version(os_id, dir_digits)
    if not version:
        return ""
    return build_os_key(os_id, version, arch)


def _rank(file_name: str) -> tuple[int, tuple[int, ...], str]:
    """去重排序键（越小越优先）：数字 token 少的通用包优先，再数值大的优先。"""
    ints = tuple(int(item) for item in _VERSION_INTS_RE.findall(Path(file_name).stem))
    return (len(ints), tuple(-item for item in ints), file_name)


def build_import_rows(folder: Path, *, module: str = "") -> tuple[ImportRow, ...]:
    """把一棵发布树扫成排版好的草稿行（含被跳过 / 被去重丢掉的 ``keep=False`` 行）。

    ``module`` 非空时整批用同一个模块名（覆盖每行按包名的推导）。
    """
    root = Path(folder)
    rows: list[ImportRow] = []
    for path in iter_package_files(root):
        name, version, arch = guess_driver_fields(path.name)
        os_key = guess_os_key_from_path(path, root)
        row = ImportRow(
            package_file=path,
            module=normalize_module(module) or normalize_module(name),
            os_key=os_key,
            version=version,
            arch=arch,
            package_name=name,
        )
        if not arch:
            row = replace(row, keep=False, note="架构不受支持（只认 x86_64 / aarch64），已跳过")
        elif not os_key:
            row = replace(row, keep=False, note="OS 键猜不出（目录与文件名都没写清 OS/版本），已跳过")
        rows.append(row)

    seen: dict[tuple[str, str, str], ImportRow] = {}
    dropped: dict[Path, str] = {}
    for row in sorted(rows, key=lambda item: _rank(item.package_file.name)):
        if not row.keep:
            continue
        key = (row.module, row.os_key, row.version)
        if key in seen:
            dropped[row.package_file] = f"同 模块+OS 键+版本 已有 {seen[key].package_file.name}，已跳过"
            continue
        seen[key] = row

    result: list[ImportRow] = []
    for row in rows:
        reason = dropped.get(row.package_file)
        if reason and row.keep:
            row = replace(row, keep=False, note=reason)
        result.append(row)
    return tuple(result)



__all__ = [
    "PACKAGE_SUFFIXES",
    "SKIP_DIR_NAMES",
    "ImportRow",
    "build_import_rows",
    "guess_os_key_from_path",
    "iter_package_files",
    "normalize_module",
]
