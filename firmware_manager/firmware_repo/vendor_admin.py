"""厂商级仓库维护（改厂商名 / 批量改工具与 Adapter）—— **界面与 CLI 共用的唯一实现**。

为什么单独一个模块而不是塞进 :mod:`publisher`：

* ``publisher`` 关心"一个固件包怎么落盘"，是**按包**的；
* 这里关心"一个厂商旗下的包怎么一起动"，是**按厂商**的。
  两件事的失败粒度不同（前者一个字节都不该写，后者要能说出"改了哪几个包"），
  混在一起会让两边的错误处理互相迁就。

**一律就地改文本，不用 ``yaml.dump`` 重写**。理由很实际：仓库里的 manifest.yaml
多半是人工校准过的（PCI ID 旁写着"按 lspci 实测"、版本正则旁写着工具输出样例），
``yaml.dump`` 会把这些注释全部洗掉 —— 用户下次打开就只剩一堆没有出处的数字。
:func:`_set_scalar` 只替换那一行，其余字节原样保留。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..config import Settings
from ..core.models.manifest import FirmwareManifest
from ..errors import ManifestSchemaError
from ._atomic import atomic_write_text
from .publisher import (
    MaintenanceResult,
    _slug,
    describe_packages,
    refresh_index,
)
from .repository import FirmwareRepository

__all__ = [
    "VendorInfo",
    "apply_vendor_defaults",
    "list_vendors",
    "rename_vendor",
]


@dataclass(frozen=True, slots=True)
class VendorInfo:
    """一个厂商在仓库里的全貌（界面的「修改厂商」表单据此预填）。"""

    vendor: str
    device_types: tuple[str, ...]
    models: tuple[str, ...]
    adapters: tuple[str, ...]
    tools: tuple[str, ...]
    firmware_count: int

    @property
    def label(self) -> str:
        kinds = " / ".join(self.device_types) or "-"
        return f"{self.vendor}（{kinds}，{self.firmware_count} 个固件包）"


def list_vendors(root: Path, *, settings: Settings | None = None) -> tuple[VendorInfo, ...]:
    """按厂商聚合仓库里已入库的固件包。"""
    grouped: dict[str, dict[str, set[str]]] = {}
    counts: dict[str, int] = {}
    for package in describe_packages(Path(root), settings=settings):
        bucket = grouped.setdefault(
            package.vendor,
            {"type": set(), "model": set(), "adapter": set(), "tool": set()},
        )
        bucket["type"].add(package.device_type)
        if package.model:
            bucket["model"].add(package.model)
        if package.adapter:
            bucket["adapter"].add(package.adapter)
        if package.tool:
            bucket["tool"].add(package.tool)
        counts[package.vendor] = counts.get(package.vendor, 0) + 1

    return tuple(
        VendorInfo(
            vendor=vendor,
            device_types=tuple(sorted(grouped[vendor]["type"])),
            models=tuple(sorted(grouped[vendor]["model"])),
            adapters=tuple(sorted(grouped[vendor]["adapter"])),
            tools=tuple(sorted(grouped[vendor]["tool"])),
            firmware_count=counts[vendor],
        )
        for vendor in sorted(grouped)
    )


def rename_vendor(
    root: Path, old_vendor: str, new_vendor: str, *, settings: Settings | None = None
) -> MaintenanceResult:
    """改厂商名：搬目录 + 改 manifest 的 ``vendor`` / ``id`` + 刷新索引。

    **不改 ``adapter``**：Adapter 是代码里的类名（``LinkdataRAIDAdapter``），
    改名等于让这个厂商的所有固件指向一个不存在的类，刷写期才会炸。
    要换 Adapter 请用 :func:`apply_vendor_defaults` —— 那里会先校验名字已注册。

    :raises ManifestSchemaError: 新名非法 / 目标已存在 / 仓库里没有这个厂商。
    """
    root = Path(root)
    settings = settings or Settings()
    old_key = _slug(old_vendor).lower()
    new_key = _slug(new_vendor).lower()
    if not new_key or new_key == "unknown":
        msg = f"新厂商名不合法：{new_vendor!r}"
        raise ManifestSchemaError(msg)
    if new_key == old_key:
        msg = f"新厂商名与原名相同（{old_key}），没有需要改的"
        raise ManifestSchemaError(msg)

    packages = describe_packages(root, settings=settings)
    mine = [item for item in packages if item.vendor == old_key]
    if not mine:
        msg = f"仓库里没有厂商 {old_vendor!r}（现有：{_joined_or_none(packages)}）"
        raise ManifestSchemaError(msg)

    # 先整体做完冲突检查再动手：搬到一半失败会留下"两个半成品厂商目录"，
    # 比一动不动难恢复得多。
    moves: list[tuple[Path, Path]] = []
    seen: set[Path] = set()
    for package in mine:
        vendor_dir = package.package_dir.parent.parent  # <root>/<type>/<vendor>
        if vendor_dir in seen:
            continue
        seen.add(vendor_dir)
        destination = vendor_dir.parent / new_key
        if destination.exists():
            msg = f"目标厂商目录已存在，拒绝覆盖：{destination}"
            raise ManifestSchemaError(msg)
        moves.append((vendor_dir, destination))

    # 先把**全部** manifest 的新文本算出来并过 Schema 校验，再动任何目录：
    # 校验失败时磁盘一个字节都没变（改坏了整仓拒绝加载，比不改更糟）。
    # 此时目录还没搬，用 :func:`_remap` 预算出改名后的落点。
    warnings: list[str] = []
    rewrites: list[tuple[Path, str]] = []
    for package in mine:
        manifest_path = _remap(package.manifest_path, old_key, new_key)
        text = package.manifest_path.read_text(encoding="utf-8")
        updated = _set_scalar(text, "vendor", new_key)
        if package.manifest_id.startswith(f"{old_key}-"):
            updated = _set_scalar(updated, "id", new_key + package.manifest_id[len(old_key) :])
        else:
            warnings.append(f"{package.manifest_id} 的 id 不以厂商名开头，未改写（请手工确认）")
        if updated != text:
            _validate(manifest_path, updated)
            rewrites.append((manifest_path, updated))

    # 逐个 rename；任何一个失败都把已生效的**逆序搬回去**：留下"半搬"状态的话，
    # 索引仍指着旧路径，自愈会把旧条目当 missing 剔除、新路径当未登记 → 整仓拒载。
    renamed: list[tuple[Path, Path]] = []
    try:
        for source, destination in moves:
            source.rename(destination)
            renamed.append((source, destination))
    except OSError as exc:
        rollback_failures: list[str] = []
        for source, destination in reversed(renamed):
            try:
                destination.rename(source)
            except OSError as rollback_exc:
                rollback_failures.append(f"{destination} → {source}：{rollback_exc}")
        if rollback_failures:
            detail = "；回滚失败：" + "；".join(rollback_failures)
        else:
            detail = "（已回滚全部已生效的搬移）"
        msg = f"搬移厂商目录失败（第 {len(renamed) + 1} 个）：{exc}{detail}"
        raise ManifestSchemaError(msg) from exc

    changed: list[Path] = []
    for manifest_path, updated in rewrites:
        _validate_then_write(manifest_path, updated)
        changed.append(manifest_path)

    index_path = refresh_index(root)
    checked = FirmwareRepository(root, settings=settings).integrity_check()
    if mine and any(item.adapter for item in mine):
        warnings.append(
            "厂商改名不会改 adapter 字段（它是代码里的类名）；要换 Adapter 请用「改默认 Adapter」"
        )
    return MaintenanceResult(
        changed=tuple(changed),
        index_path=index_path,
        integrity_ok=checked.is_success,
        integrity_message=checked.message,
        warnings=tuple(warnings),
    )


def apply_vendor_defaults(
    root: Path,
    vendor: str,
    *,
    tool: str | None = None,
    adapter: str | None = None,
    settings: Settings | None = None,
) -> MaintenanceResult:
    """批量改某厂商旗下**全部**固件的管理工具名 / Adapter 类名。

    改完立刻跑 Schema 校验再落盘：工具名为空或 Adapter 拼错都会让整仓加载失败，
    等到刷写现场才发现就晚了。
    """
    if tool is None and adapter is None:
        msg = "至少要给 tool 或 adapter 其中一个（都没给 = 什么都不用改）"
        raise ManifestSchemaError(msg)

    root = Path(root)
    settings = settings or Settings()
    key = _slug(vendor).lower()
    packages = [item for item in describe_packages(root, settings=settings) if item.vendor == key]
    if not packages:
        msg = f"仓库里没有厂商 {vendor!r} 的固件包"
        raise ManifestSchemaError(msg)

    changed: list[Path] = []
    warnings: list[str] = []
    for package in packages:
        text = package.manifest_path.read_text(encoding="utf-8")
        updated = text
        if tool:
            updated = _set_scalar(updated, "tool", tool, section="upgrade")
        if adapter:
            updated = _set_scalar(updated, "adapter", adapter)
        if updated == text:
            warnings.append(f"{package.label}：未找到对应行，跳过（可能格式特殊，请手工改）")
            continue
        _validate_then_write(package.manifest_path, updated)
        changed.append(package.manifest_path)

    if not changed:
        return MaintenanceResult(
            integrity_ok=True,
            integrity_message="没有任何 manifest 被改动",
            warnings=tuple(warnings),
        )

    index_path = refresh_index(root)
    checked = FirmwareRepository(root, settings=settings).integrity_check()
    return MaintenanceResult(
        changed=tuple(changed),
        index_path=index_path,
        integrity_ok=checked.is_success,
        integrity_message=checked.message,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------- #
# 内部
# ---------------------------------------------------------------------- #
def _remap(path: Path, old_key: str, new_key: str) -> Path:
    """把"原厂商目录下的 manifest 路径"映射成改名后的路径。"""
    parts = list(path.parts)
    for index, part in enumerate(parts):
        if part == old_key:
            parts[index] = new_key
            break
    return Path(*parts)


def _joined_or_none(packages: list) -> str:
    names = sorted({item.vendor for item in packages})
    return "、".join(names) if names else "仓库为空"


def _validate(path: Path, text: str) -> None:
    """只校验、不落盘：改坏了整仓拒绝加载，所以改名**前**就得全部过一遍。"""
    payload = yaml.safe_load(text)
    if not isinstance(payload, dict):
        msg = f"{path}：改写后不是映射"
        raise ManifestSchemaError(msg)
    try:
        FirmwareManifest.model_validate({**payload, "source_path": str(path)})
    except Exception as exc:
        msg = f"{path}：改写后 Schema 校验不过（文件未被改动）：{exc}"
        raise ManifestSchemaError(msg) from exc


def _validate_then_write(path: Path, text: str) -> None:
    """先按 Schema 校验再原子落盘。"""
    _validate(path, text)
    # 原子写：manifest 写一半损坏 → 仓库加载直接失败（见 _atomic 模块说明）；
    # LF 落盘：manifest 的字节会被 MANIFESTS.sha256 校验，必须跨平台一致。
    atomic_write_text(path, text)


def _yaml_scalar(value: object) -> str:
    """渲染一个标量值（带引号规则交给 PyYAML，不自己拼）。"""
    dumped = yaml.safe_dump(
        {"_": value}, allow_unicode=True, default_flow_style=True, sort_keys=False
    ).strip()
    inner = dumped[1:-1] if dumped.startswith("{") and dumped.endswith("}") else dumped
    return inner.split(":", 1)[1].strip()


def _set_scalar(text: str, key: str, value: object, *, section: str | None = None) -> str:
    """就地替换一个（可选在某个顶层段里的）标量行，其余字节与注释原样保留。

    只动**第一个**匹配行且只动值：manifest 里出现同名键的情况本身就不该有，
    而"改了哪一行"必须在回读时一眼可辨。
    """
    lines = text.splitlines(keepends=True)
    start, stop = _scope(lines, section)
    # 不带 section 时只认**顶层**键：manifest 的 identity.pci[] 里也有 vendor/device，
    # 缩进放行了就会把"厂商名"改写到 PCI 厂商 ID 上（静默错刷级别的事故）。
    indent_group = r"[ \t]*" if section is not None else ""
    pattern = re.compile(
        rf"^(?P<indent>{indent_group}){re.escape(key)}:(?P<mid>[ \t]*)(?P<rest>.*)$"
    )
    rendered = _yaml_scalar(value)

    for index in range(start, stop):
        line = lines[index]
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        matched = pattern.match(line.rstrip("\r\n"))
        if matched is None:
            continue
        ending = "\r\n" if line.endswith("\r\n") else "\n"
        rest = matched.group("rest")
        comment = ""
        hash_at = _find_comment(rest)
        if hash_at >= 0:
            comment = "  " + rest[hash_at:].strip()
        lines[index] = f"{matched.group('indent')}{key}: {rendered}{comment}{ending}"
        return "".join(lines)
    return text


def _scope(lines: list[str], section: str | None) -> tuple[int, int]:
    """``section`` 为 None 时检索全文；否则只检索该顶层段的缩进块。"""
    if section is None:
        return 0, len(lines)
    header = re.compile(rf"^{re.escape(section)}:[ \t]*(#.*)?$")
    start = None
    for index, line in enumerate(lines):
        if header.match(line.rstrip("\r\n")):
            start = index + 1
            break
    if start is None:
        return len(lines), len(lines)
    stop = len(lines)
    for index in range(start, len(lines)):
        stripped = lines[index].strip()
        if not stripped:
            continue
        if not lines[index][:1].isspace():
            stop = index
            break
    return start, stop


def _find_comment(text: str) -> int:
    """返回 ``#`` 的位置（忽略引号内的 ``#``），没有则 -1。"""
    quote: str | None = None
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = None
            continue
        if char in "\"'":
            quote = char
            continue
        if char == "#" and (index == 0 or text[index - 1] in " \t"):
            return index
    return -1
