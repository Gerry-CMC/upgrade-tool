"""``sxe2cli`` 网卡适配器（Linkdata 1260 / 1263 系列的新一代 CLI）。

刷写命令（厂商命令表）：``sxe2cli -d {device_bdf} upgrade file={remote_fw} resetnow``

**发现 / 读取命令已按真机输出核对**（2026-10-08 D10U29，``sxe2cli`` 2.3.0.12）：
``sxe2cli show`` 打印一张**管道分隔的表格**，表头有 ``Device`` / ``Firmware Version`` 两列，
数据行形如 ``|0000:27:00.0 |e4:36:88:43:86:a1 |ens5f0 |0000 |27:00.0 |Unknown |2.3.0.12 |...|``
—— ``Device`` 列是带域的完整 BDF，``Firmware Version`` 列是当前固件版本。:meth:`cmd_list` /
:meth:`cmd_show` / :meth:`cmd_backup` 用 **``sxe2cli show``（无 ``all``，``show all`` 不是有效命令）**，
:meth:`parse_devices` / :meth:`extract_firmware_version` 按这张表格解析。

⚠️ **刷写命令出自厂商命令表**：``sxe2cli -d {device_bdf} upgrade file=… resetnow``。是否
已在真机跑通由体检按执行历史自动判定（有 ``dry_run=0`` 的 SUCCESS 记录即算已实测），不再靠
类上手工标记；上生产前仍须确认目标机已跑通 ①→④。

**与 ``sxecli``（:class:`~firmware_manager.adapters.sxe.nic.SxeNicAdapter`）的关键区别**：
``sxe2cli`` 的 ``-d`` 要的是**设备 BDF**（``0000:27:00.0`` 这种完整 ``域:总线:设备.功能``），
不是 ``/pN`` 端口序号。所以本类的 flash 走 ``{device_bdf}`` 占位符 —— 由
:class:`~firmware_manager.adapters.command_driven.CommandDrivenAdapter.upgrade` 在执行期
代入**已归一**的 ``device.pci_address``（与 lspci / 发现快照同一口径），拿不到合法 BDF
即阻断，绝不猜一个地址把命令打到别的卡上。

``-d`` 值取设备表 Device 列的完整 BDF（含域）；``27:00.0`` 这种无域短写只用于人读。
"""

from __future__ import annotations

import re

from ...constants import DeviceType
from ..command_driven import CommandDrivenAdapter
from ..parsing import bdf_matches, normalize_or_none
from ..registry import register_adapter

__all__ = ["Sxe2NicAdapter"]

#: 一行里第一个长得像完整 BDF 的串（``dddd:bb:dd.f``）。供 :meth:`parse_index` 从 ``show``
#: 输出里按 BDF 反查功能号；``Device`` 列就是这个形态（真机核对，带 4 位域）。
_BDF_RE: re.Pattern[str] = re.compile(
    r"(?P<bdf>[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])"
)
#: 版本字段兜底正则：仅当输出**不是**表格形态时使用（如 ``-d {bdf} show`` 之类的 key=value）。
_VERSION_RE: re.Pattern[str] = re.compile(
    r"(?:Firmware|FW|Image)\s*(?:Version)?\s*[:=]?\s*(\d[0-9A-Za-z._-]*)", re.IGNORECASE
)


#: 控制器分组头：真机 ``show`` 里每张卡一段 ``Controller 0:``，其下所有端口同属该控制器。
_CONTROLLER_HEADER_RE: re.Pattern[str] = re.compile(r"^Controller\s+(\d+)\s*:?$", re.IGNORECASE)


def _iter_show_table(text: str) -> list[tuple[int | None, dict[str, str]]]:
    """把 ``sxe2cli show`` 的 ASCII 表格解析成 ``[(控制器号, {列名(小写): 值})]``。

    只认以 ``|`` 开头且结尾的行；第一张含 ``Device`` 且含 ``Firmware Version`` 的行作表头定列名，
    其后数据行按列名 zip 成字典，并归属到最近一次出现的 ``Controller N:``（取不到为 ``None``）。
    **取不到表头返回空表**（交调用方回落，不猜）。
    多张表（多控制器）时后续表的表头行会被当数据行，其 ``Device`` 值不是合法 BDF → 由调用方剔除。
    """
    header: list[str] | None = None
    controller: int | None = None
    rows: list[tuple[int | None, dict[str, str]]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        group = _CONTROLLER_HEADER_RE.match(line)
        if group:
            controller = int(group.group(1))
            continue
        if not (line.startswith("|") and line.endswith("|")):
            continue
        cells = [cell.strip() for cell in line[1:-1].split("|")]
        if header is None:
            lowered = [cell.lower() for cell in cells]
            if "device" in lowered and any("firmware version" in cell for cell in lowered):
                header = lowered
            continue
        if len(cells) != len(header):
            continue
        rows.append((controller, dict(zip(header, cells, strict=True))))
    return rows


def _index_token(controller: int | None, bdf: str) -> str:
    """该设备在共享流程里的"编号"（**不含前缀**）。

    有 ``Controller N:`` 分组头时用它 —— 同一张卡的两个端口同属一个控制器；
    取不到分组头时退回 BDF 的**功能号**。

    两个调用方（:meth:`Sxe2NicAdapter.parse_devices` 与
    :meth:`Sxe2NicAdapter.parse_index`）**必须共用本函数**：各推一套就会让
    发现期的 ``controller_index_raw`` 与执行期反查结果不一致，刷写前误报漂移。
    """
    if controller is not None:
        return str(controller)
    return bdf.rsplit(".", 1)[-1]


@register_adapter
class Sxe2NicAdapter(CommandDrivenAdapter):
    """Linkdata ``sxe2cli`` 网卡（1260-2A / 1260C-2X / 1263-2A / 1263-4A）。"""

    name = "Sxe2NicAdapter"
    supported_device_types = (DeviceType.NIC.value,)
    tool_binary = "sxe2cli"
    #: NIC 的编号前缀是 ``p``（**不是** ``c``）：``sxe2cli`` 虽然按 BDF 寻址，
    #: 但发现期的 ``controller_index_raw`` 与执行期反查结果都必须是 ``p<n>`` ——
    #: 两处若各用一套前缀，刷写前的 cIndex 复校会拿 ``p0`` 与 ``c0`` 相比，
    #: 把一张正常的卡判成 ``CONTROLLER_INDEX_DRIFT`` 挡在刷写之前。
    index_prefix = "p"

    def cmd_tool_version(self) -> str:
        return "sxe2cli -v"

    @classmethod
    def cmd_list(cls) -> str:
        return "sxe2cli show"

    def cmd_show(self, index: int) -> str:
        # sxe2cli 无逐端口 show，验证阶段读全量 show 表格（同卡两端口固件版本一致）。
        return "sxe2cli show"

    def cmd_backup(self, index: int, device: object) -> str:
        # 真机只验证过全局 ``show``（``-d … show`` 形态未实测），快照就取整张表：
        # 里面已含该设备行的版本，足够作为刷写前的现场依据。
        return "sxe2cli show"

    def cmd_flash(self, index: int, remote_fw: str) -> str:
        # ``{c_index}`` 在这里不参与寻址；设备由 ``{device_bdf}`` 定位（见类文档）。
        return f"sxe2cli -d {{device_bdf}} upgrade file={remote_fw} resetnow"

    def cmd_dump(self, index: int, remote_path: str) -> str | None:
        # 未确认 sxe2cli 是否支持转储；不支持就别猜一条命令出来。
        return None

    def parse_index(self, pci_address: str, text: str) -> int | None:
        """BDF → 共享流程里的"编号"；反查不到返回 ``None``（不猜）。

        编号口径必须与 :meth:`parse_devices` **完全一致**（同一张表、同一个
        ``Controller N:`` 分组优先规则）：两处各推一套，刷写前的 cIndex 复校就会
        拿两个不同的值相比而误报 ``CONTROLLER_INDEX_DRIFT``。

        表格解析不出来时退回"按行找 BDF、取功能号"——与 :meth:`parse_devices`
        的取号规则同源（无分组头时同样用功能号）。
        """
        if not pci_address:
            return None
        for controller, row in _iter_show_table(text):
            bdf = normalize_or_none(row.get("device", ""))
            if bdf and bdf_matches(bdf, pci_address):
                return int(_index_token(controller, bdf))
        for line in (text or "").splitlines():
            match = _BDF_RE.search(line)
            if match and bdf_matches(match.group("bdf"), pci_address):
                return int(_index_token(None, match.group("bdf")))
        return None

    def parse_devices(self, text: str) -> list[dict[str, object]]:
        """解析 ``sxe2cli show`` 的表格：每个 ``Device`` 行 = 一个 NIC 端口。

        真机形态（2026-10-08 D10U29）：表头含 ``Device`` / ``Firmware Version`` 两列，
        数据行 ``|0000:27:00.0 |…|2.3.0.12 |…|``。``Device`` 列是带域的完整 BDF，直接作
        ``pci_address``；``Firmware Version`` 列作当前版本 —— 这正是之前
        "只有 lspci 只读发现、读不到版本 → UNSUPPORTED" 的根因所在。
        """
        devices: list[dict[str, object]] = []
        seen: set[str] = set()
        for controller, row in _iter_show_table(text):
            bdf = normalize_or_none(row.get("device", ""))
            if not bdf or bdf in seen:
                continue
            seen.add(bdf)
            func = bdf.rsplit(".", 1)[-1]
            # NIC 的编号前缀是 ``p``（``/pN`` 族口径），**不是** ``c`` ——
            # 写成 ``c0`` 会与执行期反查的 ``p0`` 不符，刷写前必然误判漂移。
            index_alias = f"{self.index_prefix}{_index_token(controller, bdf)}"
            entry: dict[str, object] = {
                "device_type": DeviceType.NIC.value,
                "pci_address": bdf,
                "controller_index_raw": index_alias,
                "adapter": self.name,
                "metadata": {
                    "controller_index_raw": index_alias,
                    "device_name": bdf,
                    "port_func": func,
                    "source": "sxe2cli",
                },
            }
            version = (row.get("firmware version") or "").strip()
            if version and version[:1].isdigit():
                entry["firmware_version"] = version
            mac = (row.get("mac address") or "").strip()
            if mac:
                entry["metadata"]["mac_address"] = mac
            net = (row.get("network name") or "").strip()
            if net:
                entry["metadata"]["network_name"] = net
            devices.append(entry)
        return devices

    def extract_firmware_version(self, raw_output: str) -> str:
        """升级后验证读版本：优先解析 ``show`` 表格的 ``Firmware Version`` 列。

        基类实现只认 ``Firmware Version = x`` 的 key=value 形态，而 sxe2cli 打的是
        表格（字段名在表头、值在数据行）—— 不覆写这一处，刷完校验会恒"读不到版本号"。
        """
        for _controller, row in _iter_show_table(raw_output):
            version = (row.get("firmware version") or "").strip()
            if version and version[:1].isdigit():
                return version
        match = self.version_regex().search(raw_output or "")
        return match.group(1).strip() if match else ""

    def version_regex(self) -> re.Pattern[str]:
        return _VERSION_RE
