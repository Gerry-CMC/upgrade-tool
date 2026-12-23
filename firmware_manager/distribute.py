"""固件与工具的**分发**（俗称"铺料"）—— 把镜像与厂商工具预先送到目标机的指定目录。

**与升级流程里那次上传的区别**（这条边界必须清楚，否则会误以为"分发成功=可以刷了"）：

============================  ==================================================
``Adapter.upload``（升级期）   逐**设备**：刷写前把镜像送到
                              ``<remote_work_dir>/<job_id>/<task_id>/``，
                              路径由 ``Layout`` 生成、受 §18 白名单约束
``distribute``（本模块）       逐**主机**：把一批镜像/工具送到**用户指定**的目录，
                              供现场人工使用，或为后续批量刷写省掉重复传输
============================  ==================================================

**它不改变任何升级语义**：

* 分发**不进入 Task 状态机**，不产生 TaskEvent，不参与计数守恒；
* 分发失败**永不触发回滚** —— 设备根本没被写操作触碰（§14 约束 5 的前提都不成立）；
* 分发成功**不代表设备可刷**：能不能刷仍由预检与计划决定。

**为什么值得单独做**：现场常见两种情形 —— ① 目标机没有厂商 CLI，需要先把工具送上去；
② 固件镜像很大（几百 MB），要在正式升级前先铺到各机器，避免刷写窗口里做长时间传输。
两者都与"刷哪张卡"无关，因此不能塞进升级链路里当作一个 Task。
"""

from __future__ import annotations

import contextlib
import re
import shlex
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from .constants import DEFAULT_DISTRIBUTE_DIR, DEFAULT_MAX_UPLOAD_ATTEMPTS
from .core.matcher.matcher import Matcher
from .hashing import sha256_file

if TYPE_CHECKING:  # 仅类型引用，避免运行期把 transport 拖进 import 链
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from .config import Settings
    from .core.models.host import Host
    from .core.models.manifest import FirmwareManifest
    from .transport.ssh import SSHManager

__all__ = [
    "DEFAULT_DISTRIBUTE_DIR",
    "DistributionItem",
    "DistributionReport",
    "Distributor",
    "HostDistributionResult",
    "HostFirmwareScope",
    "collect_firmware_items",
    "collect_firmware_pairs",
    "collect_tool_items",
    "plan_host_scope",
    "resolve_remote_dir",
    "scope_tools_to_host",
]

#: 远端目录允许的字符集：绝对路径 + 常见安全字符。**不放行** ``;`` ``$`` ``` ``
#: ``|`` ``&`` 引号与换行 —— 这个值会进 ``mkdir -p`` 与 ``chmod``，
#: 虽然都会过 ``shlex.quote``，但"能进命令串"本身就不该由用户输入决定。
_REMOTE_DIR_RE: Final[re.Pattern[str]] = re.compile(r"^/[A-Za-z0-9._\-/]{0,255}$")

#: 普通文件权限 / 可执行文件权限。
_FILE_MODE: Final[str] = "0644"
_TOOL_MODE: Final[str] = "0755"


def resolve_remote_dir(raw: str | None) -> str:
    """校验并归一化**目标机上的分发目录**。

    规则（任一不满足即抛 ``ValueError``，由调用方转成用户可读提示）：

    * 必须是**绝对路径**（远端相对路径会落到目标机的当前目录，现场无法预期）；
    * 只允许字母、数字、``. _ - /``；拒绝 ``..`` 上跳与连续斜杠；
    * 长度上限 255（与常见文件系统一致）。
    """
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        text = DEFAULT_DISTRIBUTE_DIR
    if not text.startswith("/"):
        msg = f"分发目录必须是目标机上的绝对路径（如 {DEFAULT_DISTRIBUTE_DIR}）：{raw!r}"
        raise ValueError(msg)
    if "//" in text:
        text = re.sub(r"/{2,}", "/", text)
    if text != "/":
        text = text.rstrip("/")
    if not _REMOTE_DIR_RE.match(text):
        msg = (
            f"分发目录含不支持的字符：{raw!r}\n"
            "只允许字母、数字、. _ - /（不允许 .. 上跳、空格、引号、$ 等）"
        )
        raise ValueError(msg)
    if ".." in Path(text).parts or text in {"", "/"}:
        msg = f"分发目录不允许是根目录或含 .. 上跳：{raw!r}"
        raise ValueError(msg)
    return text


# ====================================================================== #
# 分发范围：哪些主机需要哪些固件（"按产品型号过滤主机"）
# ====================================================================== #
@dataclass(frozen=True, slots=True)
class HostFirmwareScope:
    """一台主机该收哪些固件项、以及**哪些没给**（含原因）。"""

    host: Host
    items: tuple[DistributionItem, ...] = ()
    skipped: tuple[DistributionItem, ...] = ()
    reason: str = ""

    @property
    def needed(self) -> bool:
        return bool(self.items)


def plan_host_scope(
    *,
    hosts: Sequence[Host],
    devices_by_host: Mapping[str, Iterable[object]],
    firmware_pairs: Sequence[tuple[FirmwareManifest, DistributionItem]],
) -> tuple[HostFirmwareScope, ...]:
    """把"待分发固件"按**机上有哪些型号**分发到各主机（不重复送、不漏送）。

    这条边界是本模块存在的理由之一：固件镜像动辄几百 MB，而一个机柜里只有少数几台
    装着你选的那款卡。**整批送到所有主机**的代价是"选了 1 款型号却往 30 台机器上各
    推 500 MB"；而"按计划里的 host_id 取主机"又会**漏掉**计划期没扫到、但机上有卡的
    主机（计划是上一次扫描的产物，现场插拔之后它就不准了）。

    因此判据取"**这台机器上现在有没有该型号的设备**"：

    * 逐主机逐固件项，用 :meth:`~firmware_manager.core.matcher.matcher.Matcher.manifest_matches_device`
      做相容性判定（设备类型 + PCI ID + 型号，读不到的字段一律退化放行）；
    * **判不出来的项不静默丢弃**：登记进 :attr:`HostFirmwareScope.skipped` 并附原因 ——
      "这台机器上没这台卡"与"读不到这台机器的设备清单"在界面上必须长得不一样，
      后者要人去看一眼，前者不用。

    ``devices_by_host`` 里的设备可以是 SQLite 快照（``Device``），也可以是现场探测结果
    —— 本函数只读 ``device_type`` / PCI ID / ``model`` 三个字段。

    ``firmware_pairs`` 是 ``((manifest, item), ...)`` —— **必须成对传进来**。
    改动前这里收"items 一份 + 等长 manifests 一份"再按位置 ``zip``：只要有一个
    manifest 的镜像缺失，两侧长度就不等，配对随之整体错位（产品 A 的镜像缺失、
    B 存在时，B 的固件会被配给 A 的 manifest，机上有 A 卡的主机收到 B 的包，
    真正有 B 卡的主机反被判"没有该型号"）。把绑定关系做成入参的一部分，
    这种错配就不再可能。

    **工具不在过滤范围内**：厂商 CLI 不绑定型号（storcli64 管整族卡），
    且"目标机没装 CLI"是分发最原始的动机之一。判定工具归属的是"选中产品的
    ``tool`` 字段"，见 ``collect_tool_items`` 的调用方。
    """
    pairs = tuple(firmware_pairs)
    scopes: list[HostFirmwareScope] = []
    for host in hosts:
        devices = tuple(devices_by_host.get(host.id) or ())
        if not devices:
            scopes.append(
                HostFirmwareScope(
                    host=host,
                    reason=(
                        "这台主机上还没有已发现的设备（先做一次「扫描设备」），"
                        "因此无法判断它该收哪些固件 —— 未向其传送任何文件"
                    ),
                )
            )
            continue
        wanted: list[DistributionItem] = []
        skipped: list[DistributionItem] = []
        for manifest, item in pairs:
            if any(Matcher.manifest_matches_device(manifest, device) for device in devices):
                wanted.append(item)
            else:
                skipped.append(item)
        scopes.append(
            HostFirmwareScope(
                host=host,
                items=tuple(wanted),
                skipped=tuple(skipped),
                reason="" if wanted else "这台主机上没有该型号的设备（未传送任何固件）",
            )
        )
    return tuple(scopes)


# ====================================================================== #
# 待分发项
# ====================================================================== #
@dataclass(frozen=True, slots=True)
class DistributionItem:
    """一个待分发的文件（主控侧来源 + 远端落点名 + 权限）。"""

    kind: str  # "firmware" | "tool"
    local_path: Path
    remote_name: str
    sha256: str
    mode: str = _FILE_MODE
    label: str = ""
    #: 展示用版本号（工具为空）—— 界面表格按列展示，不去解析 label 字符串。
    version: str = ""

    @property
    def size(self) -> int:
        try:
            return self.local_path.stat().st_size
        except OSError:
            return 0

    @property
    def display(self) -> str:
        return self.label or self.remote_name


def _safe_name(name: str) -> str:
    """远端文件名归一化：只取 basename，并把可疑字符换掉。"""
    base = Path(str(name).replace("\\", "/")).name.strip()
    base = re.sub(r"[^A-Za-z0-9._\-]", "_", base)
    return base or "payload.bin"


def collect_firmware_pairs(
    repo, manifests: Sequence[FirmwareManifest], *, prefix: bool = True
) -> tuple[tuple[FirmwareManifest, DistributionItem], ...]:
    """把已入库固件转成 **(manifest, 待分发项) 成对** 的项。

    ``prefix=True`` 时远端文件名带上 manifest id（``<id>__<原文件名>``）：
    不同产品的镜像可能同名（``firmware.bin`` 是厂商常态），铺到**同一个目录**里
    必须能区分，否则后传的会静默覆盖先传的。

    **定位失败时整对跳过**（这一对不返回，而不是只丢 item）。范围判定用的
    "这台机器上有没有该型号的设备"判据只在 Manifest 里，而 item 又要按它归属的
    型号投递 —— 两者一旦分开、由调用方各拿一份再 ``zip``，缺件就会让整个序列
    按位置错配。配对权收在这一层，调用方拿到对子就等于拿到了绑定关系。
    """
    pairs: list[tuple[FirmwareManifest, DistributionItem]] = []
    for manifest in manifests:
        try:
            local = repo.locate(manifest)
        except Exception:
            continue
        if not local.is_file():
            continue
        name = _safe_name(local.name)
        pairs.append(
            (
                manifest,
                DistributionItem(
                    kind="firmware",
                    local_path=local,
                    remote_name=f"{_safe_name(manifest.id)}__{name}" if prefix else name,
                    sha256=manifest.firmware.sha256 or sha256_file(local),
                    mode=_FILE_MODE,
                    label=f"{manifest.vendor} {_manifest_model(manifest)}".strip(),
                    version=manifest.target_version,
                ),
            )
        )
    return tuple(pairs)


def collect_firmware_items(
    repo, manifests: Sequence[FirmwareManifest], *, prefix: bool = True
) -> tuple[DistributionItem, ...]:
    """把已入库固件转成待分发项（只要 item、不需要配对的调用方走这里）。

    丢掉了 item 与 manifest 的对应关系，**范围判定不要用它**：那条链路请走
    :func:`collect_firmware_pairs`，否则缺件时调用方各自的序列会按位置错配。
    """
    return tuple(item for _manifest, item in collect_firmware_pairs(repo, manifests, prefix=prefix))


def _manifest_model(manifest: FirmwareManifest) -> str:
    """Manifest 上的"产品型号"（``identity.models`` 的第一项）。

    Manifest 没有 ``model`` 顶层字段 —— 型号写在 ``identity.models`` 里
    （可以有多个别名）。取第一项作展示名，取不到就空串（展示层用 ``—`` 兜底）。
    """
    models = tuple(getattr(getattr(manifest, "identity", None), "models", ()) or ())
    return str(models[0]) if models else ""


def collect_tool_items(paths: Iterable[Path]) -> tuple[DistributionItem, ...]:
    """把本地工具文件转成待分发项（可执行权限 ``0755``）。

    工具的 SHA256 现算 —— 它不像固件那样在 manifest 里登记过哈希，
    但上传后仍要在远端复算比对，否则"传了一半的工具"会以 0 退出码静默通过。

    ``remote_name`` 取工具库里的文件名（``<厂商>_<工具名>``，如 ``broadcom_storcli64``）——
    沿用原名是刻意的：目视就能认出这些文件从哪来，也就不会有人把它当垃圾清掉。
    """
    items: list[DistributionItem] = []
    seen: set[str] = set()
    for raw in paths:
        path = Path(raw)
        if not path.is_file():
            continue
        name = _safe_name(path.name)
        if name in seen:
            continue
        seen.add(name)
        items.append(
            DistributionItem(
                kind="tool",
                local_path=path,
                remote_name=name,
                sha256=sha256_file(path),
                mode=_TOOL_MODE,
                label=f"工具 {name}",
            )
        )
    return tuple(items)


def scope_tools_to_host(
    *,
    tool_items: Sequence[DistributionItem],
    tool_owners: Mapping[str, Sequence[str]],
    manifests: Sequence[FirmwareManifest],
    devices: Iterable[object],
) -> tuple[DistributionItem, ...]:
    """这台主机**真正用得上**的工具（工具跟着它的卡走，不整批广播）。

    ``tool_owners`` 是 ``工具名 → 需要它的 firmware_id``（由界面按 Manifest 的
    ``upgrade.tool`` 构造）。判据与固件范围**完全同源** ——
    复用 :meth:`Matcher.manifest_matches_device`：

    * 某工具只要有一个"主人固件"在这台机器上有匹配设备，就发给它；
    * 一个都没有 → 不发给它。

    没有这层过滤时，一台只插 Broadcom 卡的机器也会收到 ``ps3cli``
    （现场日志里每台机器都在铺全部工具）；而漏发是更坏的错 ——
    所以"判不出主人"（``tool_owners`` 里没有这个工具名）时**保留**它，
    宁可多送一个文件，也不让执行期报 ``TOOL_MISSING``。
    """
    if not tool_items:
        return ()
    if not tool_owners:
        return tuple(tool_items)
    device_list = tuple(devices)
    by_id = {str(getattr(manifest, "id", "")): manifest for manifest in manifests}
    wanted: list[DistributionItem] = []
    for item in tool_items:
        # 工具库里 ``ToolEntry.name`` 就是文件名，``remote_name`` 是它的安全化结果；
        # 两个都试一次，免得改名策略一变就静默失配（失配会被上面那条兜底救回来）。
        owners = tool_owners.get(item.remote_name) or tool_owners.get(item.local_path.name)
        if not owners:
            wanted.append(item)
            continue
        if any(
            Matcher.manifest_matches_device(by_id[firmware_id], device)
            for firmware_id in owners
            if firmware_id in by_id
            for device in device_list
        ):
            wanted.append(item)
    return tuple(wanted)


# ====================================================================== #
# 结果
# ====================================================================== #
@dataclass(frozen=True, slots=True)
class HostDistributionResult:
    """单台主机的分发结果。"""

    host_id: str
    address: str
    ok: bool
    remote_dir: str
    uploaded: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    seconds: float = 0.0
    #: 本轮**未建连**：``items_by_host`` 判定机上没有本次选中的型号，直接跳过。
    #: 与"建连后所有文件哈希命中 → 一个字节都没传"是两回事，界面必须能分开显示，
    #: 否则用户看到 "已送达 0 个文件"会以为是失败或漏传。
    not_contacted: bool = False

    @property
    def message(self) -> str:
        if self.not_contacted:
            return "未建连跳过（机上没有本次选中的型号）"
        if self.ok:
            return f"已送达 {len(self.uploaded)} 个文件 → {self.remote_dir}"
        return "；".join(self.errors) or "未知错误"


@dataclass(frozen=True, slots=True)
class DistributionReport:
    """整批分发的结果汇总。"""

    remote_dir: str
    items: tuple[DistributionItem, ...] = ()
    results: tuple[HostDistributionResult, ...] = ()
    cancelled: bool = False

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.items)

    @property
    def ok_hosts(self) -> tuple[HostDistributionResult, ...]:
        return tuple(item for item in self.results if item.ok)

    @property
    def failed_hosts(self) -> tuple[HostDistributionResult, ...]:
        return tuple(item for item in self.results if not item.ok)

    @property
    def contacted_hosts(self) -> tuple[HostDistributionResult, ...]:
        """本轮**真的建连过**的主机（含成功与失败，不含未建连跳过的）。"""
        return tuple(item for item in self.results if not item.not_contacted)

    @property
    def not_contacted_hosts(self) -> tuple[HostDistributionResult, ...]:
        """本轮**未建连跳过**的主机（机上没有本次选中型号）。"""
        return tuple(item for item in self.results if item.not_contacted)

    @property
    def verdict(self) -> str:
        if not self.results:
            return "没有需要分发的主机"
        contacted = self.contacted_hosts
        bypassed = self.not_contacted_hosts
        sent = tuple(item for item in contacted if item.ok)
        failed = tuple(item for item in contacted if not item.ok)
        suffix = "（已取消，剩余主机未处理）" if self.cancelled else ""
        if not contacted:
            return (
                f"未建连跳过 {len(bypassed)} 台（机上没有本次选中的型号），本轮无文件可送" + suffix
            )
        if not failed:
            head = f"分发完成：建连送达 {len(sent)}/{len(contacted)} 台，{len(self.items)} 个文件"
            if bypassed:
                head += f"；未建连跳过 {len(bypassed)} 台"
            return head + suffix
        tail = (
            f"分发结束：建连送达 {len(sent)} 台，失败 {len(failed)} 台"
            + (f"，未建连跳过 {len(bypassed)} 台" if bypassed else "")
            + "（失败主机不会收到任何文件，需先解决连接/权限问题）"
        )
        return tail + suffix

    def render(self) -> str:
        """给人看的多行报告（GUI 日志与 CLI 共用）。"""
        from .estimates import format_duration

        lines = [
            f"【固件与工具分发】目标目录：{self.remote_dir}",
            f"  待分发 {len(self.items)} 个文件，合计 {_human_bytes(self.total_bytes)}",
        ]
        for item in self.items:
            lines.append(f"    · [{item.kind}] {item.display} → {item.remote_name}")
        lines.append("")
        for result in self.results:
            if result.not_contacted:
                # 未建连主机用 "─" 与 ✓/✗ 区分，也不算耗时（压根没走网络）。
                lines.append(f"  ─ {result.host_id}（{result.address}）　{result.message}")
                continue
            mark = "✓" if result.ok else "✗"
            lines.append(
                f"  {mark} {result.host_id}（{result.address}）"
                f"　{result.message}　耗时 {format_duration(max(int(result.seconds), 1))}"
            )
            for detail in result.errors:
                lines.append(f"      {detail}")
        lines.append("")
        lines.append(f"  结论：{self.verdict}")
        lines.append(
            "  说明：分发只把文件送到目标机，**不代表设备可刷**；能不能刷仍以预检与计划为准。"
        )
        return "\n".join(lines)


def _human_bytes(size: int) -> str:
    """字节数转人读单位（分发报告里用；只用于显示，不参与任何判定）。"""
    value = float(max(int(size), 0))
    if value < 1024:
        return f"{int(value)} B"
    for unit in ("KB", "MB", "GB"):
        value /= 1024
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
    return f"{value:.1f} GB"


# ====================================================================== #
# 执行
# ====================================================================== #
class Distributor:
    """按主机把 ``items`` 送到 ``remote_dir``。

    * **并发度复用 ``execution.max_hosts``**：与升级同一条约束（§16.1 讲的是
      "同主机内串行"，跨主机并发上限是同一个旋钮），不另造一个开关；
    * **每台主机全有或全无**：任一个文件失败即中止该主机剩余传输并标失败 ——
      半套工具比没有工具更难查（现场会以为"传过了"）；
    * **上传后远端复算 SHA256**：与升级链路同口径（§18 第 3 条），
      不信任 SFTP 的完成回调。
    """

    def __init__(
        self,
        *,
        settings: Settings,
        ssh_factory: Callable[[Host], SSHManager] | None = None,
        sample_sink: Callable[[str, Sequence[tuple[int, float]]], None] | None = None,
    ) -> None:
        self._settings = settings
        self._ssh_factory = ssh_factory
        #: ``(host_id, 字节数, 秒数)`` 的留档回调（:func:`bandwidth.record_samples` 的
        #: 记录器）。**缺省 None = 不留档** —— 传送本来就要把这些字节送过去，
        #: 顺手记一笔就能让之后的"传输窗口"估算用上真实带宽，零额外流量。
        self._sample_sink = sample_sink

    # ------------------------------------------------------------------ #
    def distribute(
        self,
        *,
        hosts: Sequence[Host],
        items: Sequence[DistributionItem],
        remote_dir: str,
        progress: Callable[[str], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        items_by_host: Mapping[str, Sequence[DistributionItem]] | None = None,
    ) -> DistributionReport:
        """按主机分发。

        ``items_by_host`` 给出时，**每台主机只收它自己那一份**（见 :func:`plan_host_scope`：
        机上有哪款卡就送哪款固件，工具另算）。缺省（``None``）保持旧口径 ——
        所有主机收同一份清单，供"确实要铺给每一台"的调用方使用。
        """
        target = resolve_remote_dir(remote_dir)
        log = progress or (lambda _message: None)
        if not items and not items_by_host:
            log("没有待分发的文件（先选产品型号/版本，或添加工具文件）")
            return DistributionReport(remote_dir=target, items=(), results=())
        if not hosts:
            log("清单里没有启用的主机")
            return DistributionReport(remote_dir=target, items=tuple(items), results=())

        def _items_for(host: Host) -> tuple[DistributionItem, ...]:
            if items_by_host is None:
                return tuple(items)
            return tuple(items_by_host.get(host.id) or ())

        # 主机按"本轮有没有东西要收"预先分组：**没东西收的主机不进线程池、不建 SSH**。
        # 旧写法让 _one_host 自己短路，功能等价但日志里会写"N 台主机"，用户据此以为
        # "这些台都被打扰了"（其实只有真正需要的那几台被连）；线程池也会被空任务
        # 占一次调度。这里把范围决策上提到 distribute() 一层，日志与真实建连数一致。
        bypassed = [host for host in hosts if not _items_for(host)]
        connected = [host for host in hosts if _items_for(host)]

        if items_by_host is None:
            log(
                f"开始分发：{len(items)} 个文件 → {target}"
                f"（{len(connected)} 台主机，并发 {self._max_hosts()}）"
            )
        else:
            log(
                f"开始分发：{len(items)} 个文件 → {target}"
                f"（建连 {len(connected)} 台 / 未建连跳过 {len(bypassed)} 台，"
                f"并发 {self._max_hosts()}）"
            )

        results: list[HostDistributionResult] = []
        for host in bypassed:
            log(f"  · {host.id}：没有该型号的设备，跳过（未建连、未传送）")
            results.append(
                HostDistributionResult(
                    host_id=host.id,
                    address=host.address,
                    ok=True,
                    remote_dir=target,
                    not_contacted=True,
                )
            )

        cancelled = False
        if connected:
            with ThreadPoolExecutor(max_workers=self._max_hosts()) as pool:
                futures = {
                    pool.submit(self._one_host, host, _items_for(host), target, log): host
                    for host in connected
                }
                for future in as_completed(futures):
                    host = futures[future]
                    try:
                        results.append(future.result())
                    except Exception as exc:
                        results.append(
                            HostDistributionResult(
                                host_id=host.id,
                                address=host.address,
                                ok=False,
                                remote_dir=target,
                                errors=(f"分发异常：{exc}",),
                            )
                        )
                    if should_stop is not None and should_stop():
                        cancelled = True
                        for pending in futures:
                            pending.cancel()
                        break

        ordered = tuple(sorted(results, key=lambda item: item.host_id))
        report = DistributionReport(
            remote_dir=target, items=tuple(items), results=ordered, cancelled=cancelled
        )
        log(report.verdict)
        return report

    # ------------------------------------------------------------------ #
    def _max_hosts(self) -> int:
        return max(int(getattr(self._settings.execution, "max_hosts", 10)), 1)

    def _make_ssh(self, host: Host) -> SSHManager:
        if self._ssh_factory is not None:
            return self._ssh_factory(host)
        from .transport.ssh import SSHManager

        return SSHManager(host, self._settings)

    def _one_host(
        self,
        host: Host,
        items: Sequence[DistributionItem],
        remote_dir: str,
        log: Callable[[str], None],
    ) -> HostDistributionResult:
        from .core.models.adapter_result import AdapterResult
        from .transport.sftp import (
            UPLOAD_PARTIAL_KEY,
            UPLOAD_RETRYABLE_KEY,
            SFTPManager,
        )

        started = time.monotonic()
        if not items:
            # 这台机器没有本次要送的东西（机上看不到选中的型号）——**不建连**。
            # 连上去建一个空目录再退出，除了刷一条假"成功"之外没有任何意义，
            # 还会让断网的主机把整批拖到超时才结束。
            log(f"  · {host.id}：没有该型号的设备，跳过（未建连、未传送）")
            return HostDistributionResult(
                host_id=host.id,
                address=host.address,
                ok=True,
                remote_dir=remote_dir,
                seconds=time.monotonic() - started,
            )
        ssh = self._make_ssh(host)
        # ``measured`` 必须在 ``try`` **之前**定义：``finally`` 里的吞吐留档无条件引用它，
        # 而它原先是在"连接成功之后"才赋值的 —— 于是连接失败 / 建目录失败时 ``finally``
        # 会抛 ``UnboundLocalError``，把真实失败原因整条盖掉：界面上看到的是
        # 「分发异常：cannot access local variable 'measured'」，而不是
        # 「SSH 连接失败：认证失败」。**报错必须说真话**，否则排障第一步就走错方向。
        measured: list[tuple[int, float]] = []
        try:
            connected = ssh.connect()
            if not connected.is_success:
                return HostDistributionResult(
                    host_id=host.id,
                    address=host.address,
                    ok=False,
                    remote_dir=remote_dir,
                    errors=(f"SSH 连接失败：{connected.message}",),
                    seconds=time.monotonic() - started,
                )
            sftp = SFTPManager(ssh, self._settings)
            # 白名单根就是目标目录本身：`ensure_remote_dir` 允许"把根本身建出来"，
            # 而文件上传仍被限制在该目录之内（§18 第 6 条）。
            # 早先这里先把根设成 ``Path(remote_dir).parent`` 再收窄：主控跑在 Windows 上时
            # ``str(Path("/tmp/fwmanager/dist").parent)`` 吐的是 ``\\tmp\\fwmanager``，
            # 前缀比对必然失败（症状：目标目录不存在时分发报"目录创建失败：路径不在上传白名单内"）。
            sftp.set_whitelist_root(remote_dir)
            prepared = sftp.ensure_remote_dir(remote_dir)
            if not prepared.is_success:
                return HostDistributionResult(
                    host_id=host.id,
                    address=host.address,
                    ok=False,
                    remote_dir=remote_dir,
                    errors=(f"目录创建失败：{prepared.message}",),
                    seconds=time.monotonic() - started,
                )

            uploaded: list[str] = []
            skipped: list[str] = []
            attempts = self._max_upload_attempts()
            #: 本次 ``put`` 的实测进度（回调原样转发给 paramiko，这里记的是它报的字节数）。
            progress: dict[str, int] = {"done": 0, "total": 0}

            def _on_progress(done: int, total: int) -> None:
                progress["done"] = done
                progress["total"] = total

            def _verified(dest: str, digest: str) -> bool:
                """远端已有且哈希一致 —— "跳过重传"与"中断后真相确认"共用同一判据。

                共用一个函数是有意的：真相确认若比跳过判据更宽松，"文件其实已经传上去了"
                就会被漏判成失败，然后白重传一遍。
                """
                return (
                    sftp.remote_exists(dest)
                    and (sftp.remote_sha256(dest) or "").lower() == digest.lower()
                )

            def _upload_once(target: DistributionItem) -> AdapterResult:
                """跑一次上传（含进度与吞吐埋点）。重试用同一个入口，口径不会漂。"""
                progress["done"] = 0
                progress["total"] = 0
                return sftp.upload(
                    target.local_path,
                    f"{remote_dir}/{target.remote_name}",
                    expected_sha256=target.sha256,
                    callback=_on_progress,
                    on_measured=lambda nbytes, seconds: measured.append((nbytes, seconds)),
                )

            def _reconnect() -> str | None:
                """中断后重连并重建 SFTP 会话；成功返回 ``None``，失败返回原因。

                重连**不是可选项**：paramiko 一旦在 socket 上出错就会关掉整条 transport，
                此后同一个 ``SSHClient`` 再 ``open_sftp()`` 只会立刻报
                "SSH session not active" —— 不重连的"重试"注定失败第二遍，
                还会用一个更难懂的协议错误盖掉真实原因（链路断了）。
                """
                nonlocal sftp
                ssh.close()
                again = ssh.connect()
                if not again.is_success:
                    return again.message
                fresh = SFTPManager(ssh, self._settings)
                fresh.set_whitelist_root(remote_dir)
                ready = fresh.ensure_remote_dir(remote_dir)
                if not ready.is_success:
                    return ready.message
                sftp = fresh
                return None

            for item in items:
                remote_path = f"{remote_dir}/{item.remote_name}"
                # 远端已有且哈希一致 → 跳过传输（几百 MB 的镜像重传一次就是几分钟）
                if _verified(remote_path, item.sha256):
                    skipped.append(item.remote_name)
                    log(f"  · {host.id}：{item.remote_name} 已存在且哈希一致，跳过")
                    continue

                result = _upload_once(item)
                attempt = 1
                link_error = ""
                # **只重试链路中断**：权限不足/磁盘满/哈希不符再传一遍还是一样，
                # 重试它们等于把同一个失败多刷几遍日志、白等几个来回。
                while (
                    not result.is_success
                    and attempt < attempts
                    and bool(result.payload.get(UPLOAD_RETRYABLE_KEY))
                ):
                    attempt += 1
                    why = _reconnect()
                    if why is not None:
                        link_error = f"传输中断后重连失败，已停止重试：{why}"
                        break
                    if _verified(remote_path, item.sha256):
                        # 「发送后真相确认」：连接是在字节落地**之后**才断的，
                        # 那这次传输其实已经成功 —— 重传一遍纯属浪费。
                        log(
                            f"  · {host.id}：{item.remote_name} 连接曾中断，"
                            "重连复核哈希一致，未重传"
                        )
                        result = AdapterResult.ok(
                            message=f"上传并校验通过：{Path(remote_path).name}"
                        )
                        break
                    log(
                        f"  · {host.id}：{item.remote_name} 传输中断（{result.message}），"
                        f"已重连，第 {attempt}/{attempts} 次传输"
                    )
                    result = _upload_once(item)

                if not result.is_success:
                    detail = f"{item.remote_name} 传输失败：{result.message}"
                    if progress["done"]:
                        detail += (
                            f"（本次已传 {_human_bytes(progress['done'])}"
                            f"/{_human_bytes(progress['total'])}）"
                        )
                    if attempt > 1:
                        detail += f"（已重连重试 {attempt - 1} 次）"
                    errors = [detail]
                    if link_error:
                        errors.append(link_error)
                    if bool(result.payload.get(UPLOAD_PARTIAL_KEY)):
                        leftover = self._discard_partial(sftp, remote_path)
                        if leftover:
                            errors.append(leftover)
                    errors.append("该主机已中止剩余传输（半套文件比没有文件更难排查）")
                    return HostDistributionResult(
                        host_id=host.id,
                        address=host.address,
                        ok=False,
                        remote_dir=remote_dir,
                        uploaded=tuple(uploaded),
                        skipped=tuple(skipped),
                        errors=tuple(errors),
                        seconds=time.monotonic() - started,
                    )
                if item.mode == _TOOL_MODE:
                    self._chmod(ssh, remote_path, item.mode)
                uploaded.append(item.remote_name)
                log(f"  · {host.id}：{item.remote_name} 已送达并复校哈希")
            return HostDistributionResult(
                host_id=host.id,
                address=host.address,
                ok=True,
                remote_dir=remote_dir,
                uploaded=tuple(uploaded),
                skipped=tuple(skipped),
                seconds=time.monotonic() - started,
            )
        finally:
            # 吞吐埋点放在 ``finally``：这台主机无论成功、部分成功还是中途抛异常，
            # **已经传过去的那些字节都是真实测量**，不该因为后面的失败而丢掉。
            self._flush_samples(host.id, measured)
            with contextlib.suppress(Exception):  # 关闭异常不掩盖业务结论
                ssh.close()

    def _max_upload_attempts(self) -> int:
        """单文件上传的**尝试次数**上限（``execution.max_upload_attempts``）。

        默认 3 = 一次正常传输 + 最多两次"重连后再传"。用 ``getattr`` 取默认值：
        测试里的 settings 是精简件，硬取属性会逼着"只想测分发"的用例去构造一份完整配置。
        非法值退回 1（不重试）而不是抛异常 —— 一个重试策略不该有能力把整次分发炸掉。
        """
        raw = getattr(self._settings.execution, "max_upload_attempts", DEFAULT_MAX_UPLOAD_ATTEMPTS)
        with contextlib.suppress(TypeError, ValueError):
            return max(int(raw), 1)
        return 1

    @staticmethod
    def _discard_partial(sftp: Any, remote_path: str) -> str:
        """删掉本次只写了一半的远端文件；返回一句可写进报告的话（无残留 → 空串）。

        "半套文件比没有文件更难排查"对**单个文件**同样成立：截断的镜像摆在分发目录里，
        现场会以为"已经铺好了"。删不掉也不改变失败结论 —— 只说清残留物在哪、多大。

        先问 ``remote_exists`` 再删，是因为 ``rm -f`` 对**不存在**的路径也返回 0：
        "打开就被拒"（权限不足）这种失败压根没建出文件，直接报"已删除残留文件"
        就是编造事实。**报错必须说真话**，这一条比"让报告看起来干净"重要得多。
        （只有 ``put`` 自己中途失败才会走到这里；哈希不符的文件是完整文件，要留证据。）
        """
        with contextlib.suppress(Exception):
            if not sftp.remote_exists(remote_path):
                return ""
        with contextlib.suppress(Exception):
            if sftp.remove_file(remote_path).is_success:
                return f"已删除远端残留的半截文件：{remote_path}"
        with contextlib.suppress(Exception):
            size = sftp.remote_size(remote_path)
            if size:
                return f"远端残留半截文件（{_human_bytes(size)}，重跑传送会覆盖它）：{remote_path}"
        return f"远端可能残留半截文件（重跑传送会覆盖它）：{remote_path}"

    def _flush_samples(self, host_id: str, measured: list[tuple[int, float]]) -> None:
        """把这台主机本次的传输测量一次性交给留档回调（缺省无回调 = 什么都不做）。

        一次性传而不是逐文件传：留档要写盘，一台主机写一次就够，
        逐文件写会让并发的几台主机反复互相覆盖（原子写不会写坏，但会丢更新）。
        """
        if self._sample_sink is None or not measured:
            return
        with contextlib.suppress(Exception):  # 留档失败绝不能影响分发结论
            self._sample_sink(host_id, tuple(measured))

    @staticmethod
    def _chmod(ssh: SSHManager, remote_path: str, mode: str) -> None:
        """给工具加可执行位。失败**不算失败**：现场常把工具放在 noexec 的 /tmp 上，
        报出来让人知道，但别因此把"文件已经送到了"判成没送到。"""
        with contextlib.suppress(Exception):
            ssh.client().exec_command(f"chmod {shlex.quote(mode)} {shlex.quote(remote_path)}")
