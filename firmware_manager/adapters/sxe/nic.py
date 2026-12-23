"""``sxecli`` 网卡适配器（Linkdata / ZKTL 的 NIC 系列）。

刷写命令（厂商命令表）：``sxecli /p{c_index} upgrade file={remote_fw}``

**发现 / 读取命令已按真机输出核对**（2026-10-11 srv-003，``sxecli`` 1.8.0.9）：
``sxecli show`` 打印一张**管道分隔的表格**，表头有 ``Port`` / ``Domain ID`` /
``BDF (bus/dev/func)`` / ``Firmware Version`` 四列，数据行形如::

    |0 |e4:b6:33:76:e4:c5 |ens6f0 |0000 |41:00.0 |No Link |1.8.0.9 |1.8.0.9 |

``Domain ID`` 与 ``BDF`` 两列拼起来才是完整 BDF（``0000:41:00.0``），``Port`` 列
就是 ``/pN`` 里的 N，``Firmware Version`` 列是当前固件版本。:meth:`cmd_list` /
:meth:`parse_devices` / :meth:`parse_index` 按这张表解析。

⚠️ **``sxecli show all`` / ``sxecli /pN show all`` 不是有效命令**（真机回一页帮助、
退出码 0）：本类此前照厂商命令表写成 ``show all``，于是发现期拿到的是一页帮助文本、
``parse_devices`` 解析不出任何设备 —— 现场症状正是"lspci 看得到卡、sxecli 认不出"。
真机 ``sxecli help`` 列出的合法形态只有 ``sxecli show`` 与 ``sxecli /px show``。

⚠️ **刷写命令与厂商帮助逐字对得上**：``sxecli /p{c_index} upgrade file=…`` 与真机
``sxecli help`` 的 ``sxecli /px upgrade file=<filepath> [noverchk]`` 一致。是否已在真机
跑通由体检按执行历史自动判定（有 ``dry_run=0`` 的 SUCCESS 记录即算已实测），不再靠类上手工标记。
"""

from __future__ import annotations

import re

from ...constants import DeviceType
from ..command_driven import CommandDrivenAdapter
from ..parsing import bdf_matches, normalize_or_none
from ..registry import register_adapter

__all__ = ["SxeNicAdapter"]

#: 表格列名（小写子串匹配，容忍厂商措辞微调）。
_PORT_HEADER = "port"
_BDF_HEADER = "bdf"
_DOMAIN_HEADER = "domain"
_FW_HEADER = "firmware version"

#: 旧假设形态（``0 0000:27:00.0 2.3.0.12``）的兜底正则。真机从未见过这种输出，
#: 保留只为"某些旧版 sxecli 可能这么打"时不至于整机发现失败；表格解析优先。
_DEVICE_LINE_RE = re.compile(
    r"(?P<index>\d+)\s+(?P<bdf>[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])"
    r".*?(?P<version>\d+[0-9A-Za-z._-]+)?\s*$",
    re.MULTILINE,
)
_VERSION_RE = re.compile(
    r"(?:Firmware|FW|Image)\s*Version\s*[:=]\s*(\d[0-9A-Za-z._-]*)", re.IGNORECASE
)


def _iter_show_table(text: str) -> list[dict[str, str]]:
    """把 ``sxecli show`` 的 ASCII 表格解析成 ``[{列名(小写): 值}]``。

    只认以 ``|`` 开头且结尾的行；第一张同时含 ``BDF`` 与 ``Firmware Version`` 的行
    作表头定列名，其后数据行按列名 zip 成字典。**取不到表头返回空表**（交调用方
    回落，不猜）。``+---+`` 边框行不以 ``|`` 开头，自然被跳过。
    """
    header: list[str] | None = None
    rows: list[dict[str, str]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not (line.startswith("|") and line.endswith("|")):
            continue
        cells = [cell.strip() for cell in line[1:-1].split("|")]
        if header is None:
            lowered = [cell.lower() for cell in cells]
            if any(_BDF_HEADER in cell for cell in lowered) and any(
                _FW_HEADER in cell for cell in lowered
            ):
                header = lowered
            continue
        if len(cells) != len(header):
            continue
        rows.append(dict(zip(header, cells, strict=True)))
    return rows


def _cell(row: dict[str, str], needle: str) -> str:
    """按列名子串取一格的值（取不到返回空串）。"""
    for key, value in row.items():
        if needle in key:
            return value.strip()
    return ""


def _row_bdf(row: dict[str, str]) -> str | None:
    """表格一行 → 规范化完整 BDF（``Domain ID`` + ``BDF`` 两列拼）。

    真机把域与 BDF 拆成两列（``0000`` / ``41:00.0``）；只取 BDF 列会得到无域短形态，
    与 lspci / 发现快照的 ``0000:41:00.0`` 对不上，身份补齐随即落空。
    短形态（冒号少于 2 个）才拼域；已是完整形态时原样归一。
    """
    bdf = _cell(row, _BDF_HEADER)
    if not bdf:
        return None
    if bdf.count(":") < 2:
        domain = _cell(row, _DOMAIN_HEADER)
        if domain:
            bdf = f"{domain}:{bdf}"
    return normalize_or_none(bdf)


def _row_index(row: dict[str, str], bdf: str) -> int | None:
    """表格一行 → ``/pN`` 里的 N：优先 ``Port`` 列，取不到退回 BDF 功能号。"""
    port = _cell(row, _PORT_HEADER)
    if port.isdigit():
        return int(port)
    try:
        return int(bdf.rsplit(".", 1)[-1])
    except ValueError:  # pragma: no cover - 归一后的 BDF 末段必是数字
        return None


def _row_version(row: dict[str, str]) -> str:
    """表格一行 → 固件版本（``Firmware Version`` 列，须以数字开头）。"""
    version = _cell(row, _FW_HEADER)
    return version if version[:1].isdigit() else ""


@register_adapter
class SxeNicAdapter(CommandDrivenAdapter):
    """Linkdata / ZKTL 的 ``sxecli`` 网卡（1160 / 1260 / 1263 系列）。"""

    name = "SxeNicAdapter"
    supported_device_types = (DeviceType.NIC.value,)
    tool_binary = "sxecli"
    #: NIC 的编址前缀是 ``/pN``（**不是** ``/cN``）—— 这个前缀同时决定
    #: 发现期的 ``controller_index_raw``（``p0``）与执行期反查结果，
    #: 两者必须同源，否则刷写前复校会误判 ``CONTROLLER_INDEX_DRIFT``。
    index_prefix = "p"

    def cmd_tool_version(self) -> str:
        return "sxecli -v"

    @classmethod
    def cmd_list(cls) -> str:
        # 真机核对：``sxecli show`` 才是列表命令；``show all`` 回一页帮助。
        return "sxecli show"

    def cmd_show(self, index: int) -> str:
        # 真机核对：``sxecli /pN show``（``show all`` 不是有效命令）。
        return f"sxecli /p{index} show"

    def cmd_backup(self, index: int, device: object) -> str:
        # NIC 没有阵列配置，快照就是它的全部属性（也是版本来源）。
        return self.cmd_show(index)

    def cmd_flash(self, index: int, remote_fw: str) -> str:
        return f"sxecli /p{index} upgrade file={remote_fw}"

    def cmd_dump(self, index: int, remote_path: str) -> str | None:
        # 未确认 sxecli 是否支持转储；不支持就别猜一条命令出来。
        return None

    def parse_index(self, pci_address: str, text: str) -> int | None:
        """BDF → ``/pN`` 里的 N；反查不到返回 ``None``（不猜）。

        编号口径必须与 :meth:`parse_devices` **完全一致**（同一张表、同一个
        ``Port`` 列优先规则）：两处各推一套，刷写前的 cIndex 复校就会拿两个不同的
        值相比而误报 ``CONTROLLER_INDEX_DRIFT``。
        """
        if not pci_address:
            return None
        for row in _iter_show_table(text):
            bdf = _row_bdf(row)
            if bdf and bdf_matches(bdf, pci_address):
                return _row_index(row, bdf)
        for match in _DEVICE_LINE_RE.finditer(text or ""):
            if bdf_matches(match.group("bdf"), pci_address):
                return int(match.group("index"))
        return None

    def parse_devices(self, text: str) -> list[dict[str, object]]:
        """解析 ``sxecli show`` 的表格：每个 ``Port`` 行 = 一个 NIC 端口。

        真机形态（2026-10-11 srv-003）：表头含 ``Port`` / ``Domain ID`` /
        ``BDF (bus/dev/func)`` / ``Firmware Version``，数据行
        ``|0 |…|0000 |41:00.0 |…|1.8.0.9 |…|``。``Domain ID`` + ``BDF`` 拼成完整
        ``pci_address``；``Port`` 列作 ``/pN`` 编号；``Firmware Version`` 列作当前版本
        —— 这正是之前"只有 lspci 只读发现、读不到版本 → UNSUPPORTED"的根因所在。
        """
        devices: list[dict[str, object]] = []
        seen: set[str] = set()
        for row in _iter_show_table(text):
            bdf = _row_bdf(row)
            if not bdf or bdf in seen:
                continue
            index = _row_index(row, bdf)
            if index is None:
                continue
            seen.add(bdf)
            alias = f"{self.index_prefix}{index}"
            metadata: dict[str, object] = {
                "controller_index_raw": alias,
                "device_name": bdf,
                "port_func": bdf.rsplit(".", 1)[-1],
                "source": "sxecli",
            }
            mac = _cell(row, "mac address")
            if mac:
                metadata["mac_address"] = mac
            net = _cell(row, "network name")
            if net:
                metadata["network_name"] = net
            entry: dict[str, object] = {
                "device_type": DeviceType.NIC.value,
                "pci_address": bdf,
                "controller_index_raw": alias,
                "adapter": self.name,
                "metadata": metadata,
            }
            version = _row_version(row)
            if version:
                entry["firmware_version"] = version
            devices.append(entry)
        if devices:
            return devices
        # 兜底：旧假设形态（真机未见过，见模块文档）。
        for match in _DEVICE_LINE_RE.finditer(text or ""):
            legacy_index = match.group("index")
            legacy_entry: dict[str, object] = {
                "device_type": DeviceType.NIC.value,
                "pci_address": match.group("bdf"),
                "controller_index_raw": f"p{legacy_index}",
                "adapter": self.name,
                "metadata": {"controller_index_raw": f"p{legacy_index}", "source": "sxecli"},
            }
            if match.group("version"):
                legacy_entry["firmware_version"] = match.group("version")
            devices.append(legacy_entry)
        return devices

    def extract_firmware_version(self, raw_output: str) -> str:
        """升级后验证读版本：优先解析 ``show`` 表格的 ``Firmware Version`` 列。

        ``cmd_show`` 走 ``sxecli /pN show``（key=value 形态，基类正则即可），
        但把全量 ``show`` 表格喂进来时也要能读出版本 —— 两处口径一致，避免
        "刷完校验读不到版本号"。
        """
        for row in _iter_show_table(raw_output):
            version = _row_version(row)
            if version:
                return version
        match = self.version_regex().search(raw_output or "")
        return match.group(1).strip() if match else ""

    def version_regex(self) -> re.Pattern[str]:
        return _VERSION_RE
