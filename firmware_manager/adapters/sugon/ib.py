r"""Sugon IB 卡（400GS1-1380-A）适配 —— 枚举走 ``ibstat``，逐台详情走 ``shcacli cmd -d shca_N productinfo``。

**两条命令、各司其职**（真机口径，2026-10-12）：
- 枚举：``ibstat`` 列出 ``CA 'shca_0'`` / ``CA 'shca_1'`` 各块，块内 ``Firmware version: x``。
  IB 卡**没有 BDF、也没有 serial**，只给设备名与固件版本。
- 逐台详情：``shcacli cmd -d shca_N productinfo`` 才给 ``Serial Number`` / ``Part Name``
  / ``FW Version`` 与 ``status code=0``。**身份（Serial）只能从这里拿到**。
- PCI 地址：``ibstat``/``shcacli`` 都不打 BDF，故用 ``lspci -nnD`` 按 InfiniBand class
  （``0207``）反查 IB 卡的 BDF，与 ``ibstat`` 枚举的 CA 升序配对后写入 ``pci_address``——
  从而与 NIC 同一 PCI 识别/展示链路（引擎补齐 vendor:device 并定名）。**数量不等则不挂**
  （回退到仅靠 Serial 建身份），刷写命令仍按设备名 ``-d shca_N``（不塞 BDF）。

⚠️ **未在真机验证**：本机没有 IB 硬件，也没有 ``shcacli`` / ``ibstat``。

**与其它厂商最大的不同**：``shcacli`` 的 ``-d`` 要的是**设备名**（``shca_0`` /
``shca_1``…，**带下划线**），不是 cIndex 也不是 BDF。而 ``ibstat`` 打的 ``shca_0``
带下划线、过不了 ``controller_index_raw`` 的厂商前缀白名单（``^shca\d+$``），所以
发现期把 ``controller_index_raw`` 存成**无下划线**的 ``shca0``（仅执行期定位用），
真实设备名 ``shca_0`` 只在拼命令处用 ``shca_{index}`` 还原。
"""

from __future__ import annotations

import re
from typing import Final

from ...constants import DeviceType, ErrorCode
from ...core.models.adapter_result import AdapterResult
from ..command_driven import CommandDrivenAdapter
from ..parsing import bdf_matches, normalize_or_none, parse_lspci_nn
from ..registry import register_adapter

__all__ = ["SugonIBAdapter"]

#: IB 卡自身**不带 BDF**（``ibstat`` 只给设备名与固件版本），但 PCI 总线上一定有它。
#: 拿 InfiniBand class（``0207``）从 ``lspci -nnD`` 反查 BDF，写入 ``pci_address``，
#: 就复用 NIC 现成的 PCI 识别/展示链路（引擎 ``_enrich_pci_identity``/``_reconcile``）。
#: **不硬编码 vendor id** —— 靠 class 判定，任何厂商的 IB 卡都适用。
_LSPCI_COMMAND: Final[str] = "lspci -nnD"

#: 遗留 BDF 反查形态（``parse_index`` 用）。IB 真机无 BDF、正常链路不触发这条，
#: 仅保留给"库里存了 BDF"的兼容反查；发现主流程靠 ``controller_index_raw`` 定位。
_DEVICE_LINE_RE = re.compile(
    r"(?P<name>shca\d+)\b.*?(?P<bdf>[0-9a-fA-F]{2,4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])",
    re.IGNORECASE,
)

#: 版本提取：**同时兼容** ibstat 的 ``Firmware version: 2.500.4.83`` 与
#: productinfo 表格 ``| FW Version    | 2.500.4.83  |`` —— 用 ``[^0-9\r\n]*``
#: 吸收标签与数字之间的冒号/竖线/空格，只在同一行内取值。
_VERSION_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:FW|Firmware)\s+Version[^0-9\r\n]*(\d[0-9A-Za-z._-]*)", re.IGNORECASE
)

#: ``ibstat`` 的 CA 块：从 ``CA 'shca_N'`` 起，到下一个 ``CA '`` 或文本结尾。
_IBSTAT_CA_RE: Final[re.Pattern[str]] = re.compile(
    r"^CA\s+'(?P<name>shca[_.](?P<idx>\d+))'(?P<body>.*?)(?=^CA\s+'|\Z)",
    re.MULTILINE | re.DOTALL | re.IGNORECASE,
)
#: CA 块内的固件版本行（ibstat 冒号形态）。
_IBSTAT_FW_RE: Final[re.Pattern[str]] = re.compile(
    r"Firmware\s+version\s*:\s*(?P<v>\S+)", re.IGNORECASE
)

#: productinfo 表格行：``| 键 | 值 |``（两列）。分隔行/表头匹配到也不会命中字段名。
_PI_ROW_RE: Final[re.Pattern[str]] = re.compile(r"\|\s*(?P<k>[^|]+?)\s*\|\s*(?P<v>[^|]+?)\s*\|")
#: productinfo 尾部状态码：``status code=0 msg=success``。非 0 视为取详情失败。
_PI_STATUS_RE: Final[re.Pattern[str]] = re.compile(
    r"status\s+code\s*=\s*(?P<code>\d+)", re.IGNORECASE
)


@register_adapter
class SugonIBAdapter(CommandDrivenAdapter):
    """Sugon 400GS1-1380-A（``ibstat`` 枚举 + ``shcacli cmd productinfo`` 详情）。"""

    name = "SugonIBAdapter"
    supported_device_types = (DeviceType.IB.value,)
    tool_binary = "shcacli"
    #: IB 的编址前缀是 ``shca``（``controller_index_raw`` = ``shca0``）—— **不是** ``c``。
    #: 它同时决定发现期快照与执行期反查形态：留空会让反查返回裸 ``"0"``，与快照
    #: ``shca0`` 不等 → 刷写前误报 ``CONTROLLER_INDEX_DRIFT``，一张 IB 卡都刷不动。
    index_prefix = "shca"

    #: ``shcacli upgrade`` 刷写前会问 ``Burn firmware? (y/n):``。而非交互 SSH 下 stdin 会
    #: 立即 EOF → "Aborted by user"（码 -221825）。应答只能在传输层喂入（配置表禁元字符），
    #: 故这里 opt-in 一个 "y"（带换行，供行读工具收满一行）。
    flash_confirm_input = "y\n"

    def cmd_tool_version(self) -> str:
        return "shcacli -v"

    @classmethod
    def cmd_list(cls) -> str:
        # 枚举命令：IB 卡无 BDF，靠 ibstat 列出 CA 名与固件版本（供 discover 与 GUI「下一步」提示复用）。
        return "ibstat"

    def cmd_show(self, index: int) -> str:
        # 逐台详情：拿 Serial / Part Name / FW Version（index 为整数 → 设备名 shca_{index}）。
        return f"shcacli cmd -d shca_{index} productinfo"

    def cmd_backup(self, index: int, device: object) -> str:
        # productinfo 即现场快照（部件号 / 序列号 / 版本），可留档比对。
        return f"shcacli cmd -d shca_{index} productinfo"

    def cmd_flash(self, index: int, remote_fw: str) -> str:
        # 与 products.yaml 的 ``shca_{c_index}`` 口径统一（-d 后接 shca_N，带下划线）。
        return f"shcacli upgrade -d shca_{index} -i {remote_fw} b -f"

    def cmd_dump(self, index: int, remote_path: str) -> str | None:
        return None

    def parse_index(self, pci_address: str, text: str) -> int | None:
        """BDF → ``shcaN`` 的 N。反查不到返回 ``None``（上层随即阻断，不猜设备名）。"""
        if not pci_address:
            return None
        # 两侧都归一化再比（共享实现）：某些工具只打 ``xx:yy.z``，库里存的是 ``0000:xx:yy.z``。
        for match in _DEVICE_LINE_RE.finditer(text or ""):
            if bdf_matches(match.group("bdf"), pci_address):
                return int(match.group("name")[4:])
        return None

    def _ib_bdfs(self) -> list[str]:
        """``lspci -nnD`` 里 InfiniBand class（``0207``）行的 BDF，归一后升序。

        取不到（命令失败 / 无 IB 行 / 非法 BDF）返回 ``[]`` —— 调用方据此**不挂
        pci_address**（宁可不挂，也不拿一个错位的 BDF 去定身份）。
        """
        result = self._exec(_LSPCI_COMMAND)
        if not result.is_success:
            return []
        bdfs: list[str] = []
        for row in parse_lspci_nn(result.stdout or ""):
            if row.get("device_type") != DeviceType.IB.value:
                continue
            normalized = normalize_or_none(row.get("bdf") or "")
            if normalized:
                bdfs.append(normalized)
        return sorted(bdfs)

    def _pair_cas_to_bdfs(self, base_devices: list[dict[str, object]]) -> list[tuple[str, int]]:
        """把 ``ibstat`` 的 CA 序号与 ``lspci`` 的 IB BDF **升序配对**。

        返回 ``[(bdf, shca序号), ...]``；**仅当两边数量相等且都 >0** 才配对，
        否则返回 ``[]``（数量不等 = 无法可靠判定哪张 BDF 是哪个 CA，宁可不挂）。

        discover 与 resolve 复用同一函数 → 两处配对**逐字一致**，
        刷写前 snapshot==current 恒成立（不会因两次枚举顺序不同而误报漂移）。
        """
        prefix = self.index_prefix
        indices: list[int] = []
        for entry in base_devices:
            alias = str(entry.get("controller_index_raw") or "")
            digits = alias[len(prefix) :] if alias.startswith(prefix) else ""
            if digits.isdigit():
                indices.append(int(digits))
        indices = sorted(set(indices))
        bdfs = self._ib_bdfs()
        if not bdfs or not indices or len(bdfs) != len(indices):
            return []
        return list(zip(bdfs, indices, strict=True))

    def resolve_controller_index(self, pci_address: str) -> AdapterResult:
        """BDF → ``shca{N}``：与发现期共用 :meth:`_pair_cas_to_bdfs`，保证同源。

        基类实现读 ``ibstat`` 后用 :meth:`parse_index`（期望 BDF 出现在 ibstat 文本里），
        而 ibstat **从不含 BDF** → 继承版本会恒返回 ``None`` → 一旦 IB 设备带上
        ``pci_address``，刷写前漂移复检会误判 ``CONTROLLER_INDEX_DRIFT``、一张都刷不动。
        故这里改成用 lspci class 反查的配对结果定位：命中即返回，遍历不中（真消失）
        才 ``blocked``。
        """
        target = normalize_or_none(pci_address or "")
        if not target:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                f"PCI 地址非法，无法反查 IB 设备编号：{pci_address!r}",
            )
        listing = self._exec(self.cmd_list())
        if not listing.is_success:
            return AdapterResult.failed(
                ErrorCode.DEVICE_NOT_FOUND,
                "ibstat 无法列出 IB 设备，无法反查编号",
                raw=listing.stdout or listing.stderr,
            )
        prefix = self.index_prefix
        for bdf, index in self._pair_cas_to_bdfs(self.parse_devices(listing.stdout or "")):
            if bdf_matches(bdf, target):
                return AdapterResult.ok(
                    message=f"设备编号反查成功：{pci_address} → {prefix}{index}",
                    payload={"controller_index": f"{prefix}{index}", "pci_address": pci_address},
                )
        return AdapterResult.blocked(
            ErrorCode.CONTROLLER_INDEX_DRIFT,
            f"lspci 未能把 {pci_address} 对应到任何 shca CA",
            raw=(listing.stdout or "")[:2000],
        )

    def parse_devices(self, text: str) -> list[dict[str, object]]:
        """解析 ``ibstat`` 的 CA 块：设备名 + 固件版本（**无 BDF、无 Serial**）。

        ``controller_index_raw`` 存**无下划线**的 ``shca{N}`` 以过厂商前缀白名单；
        真实设备名（``shca_N``）只留在 ``metadata`` 供展示与命令还原。Serial / 型号由
        :meth:`discover` 逐台跑 productinfo 补齐（ibstat 本身给不出身份）。
        """
        devices: list[dict[str, object]] = []
        for match in _IBSTAT_CA_RE.finditer(text or ""):
            idx = match.group("idx")
            alias = f"shca{idx}"  # 无下划线：过 CONTROLLER_ALIAS_PATTERN
            device_name = f"shca_{idx}"  # 带下划线：真实设备名（-d 参数）
            entry: dict[str, object] = {
                "device_type": DeviceType.IB.value,
                "controller_index_raw": alias,
                "adapter": self.name,
                "metadata": {
                    "controller_index_raw": alias,
                    "device_name": device_name,
                    "source": "ibstat",
                },
            }
            version = _IBSTAT_FW_RE.search(match.group("body") or "")
            if version:
                entry["firmware_version"] = version.group(1)
            devices.append(entry)
        return devices

    def discover(self) -> AdapterResult:
        """``ibstat`` 枚举 → 逐台 ``productinfo`` 补 Serial/型号 → 产出字段字典。

        IB 卡的稳定身份**只有 Serial**（productinfo 才给），因此必须逐台取详情：
        - 拿不到 Serial 的 CA（productinfo 失败 / ``status code≠0`` / 表里没这行）**跳过**，
          不吐给 ``to_devices`` —— 否则会因三标识全缺让整批发现抛 ``ValueError``。
        - 型号取 ``Part Name``（如 ``I400GS1-1380-A``，靠 ``_model_affinity`` 子串命中 manifest）。
        """
        listing = self._exec(self.cmd_list())
        if not listing.is_success:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                "ibstat 无法列出 IB 设备（未安装 ibstat、权限不足或驱动未加载）",
                raw=listing.stdout[:2000] or listing.stderr[:2000],
            )
        base_devices = self.parse_devices(listing.stdout or "")
        if not base_devices:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                "ibstat 未发现任何 shca CA",
                raw=(listing.stdout or "")[:2000],
            )

        enriched: list[dict[str, object]] = []
        skipped = 0
        #: CA 序号 → lspci 反查的 BDF（数量不等时为空表 → 不挂 pci_address）。
        bdf_by_index = {index: bdf for bdf, index in self._pair_cas_to_bdfs(base_devices)}
        for entry in base_devices:
            alias = str(entry.get("controller_index_raw") or "")
            index = int(alias[4:]) if alias[4:].isdigit() else None
            if index is None:
                skipped += 1
                continue
            detail = self._exec(self.cmd_show(index))
            fields = self._parse_productinfo(detail.stdout) if detail.is_success else {}
            serial = fields.get("serial")
            if not serial:
                # 无 Serial = 无稳定身份：跳过该 CA（宁可少认一台，也不建无身份设备）。
                skipped += 1
                continue
            device: dict[str, object] = dict(entry)
            device["serial"] = serial
            if fields.get("model"):
                device["model"] = fields["model"]
            if fields.get("firmware_version"):
                # productinfo 的 FW Version 比 ibstat 更权威，能覆盖则覆盖。
                device["firmware_version"] = fields["firmware_version"]
            bdf = bdf_by_index.get(index)
            if bdf:
                # 挂上 PCI 地址：复用 NIC 现成的 PCI 识别/展示链路（引擎自动补
                # vendor:device 并定名）。无 BDF 时不阻断，退回今天的 s-<serial> 形态。
                device["pci_address"] = bdf
                metadata = dict(entry.get("metadata") or {})
                metadata["pci_source"] = "lspci"
                device["metadata"] = metadata
            enriched.append(device)

        if not enriched:
            return AdapterResult.blocked(
                ErrorCode.DEVICE_NOT_FOUND,
                "shcacli productinfo 未取到任何设备身份（Serial）：无法建立稳定 ID，禁止入库",
                raw=(listing.stdout or "")[:2000],
            )
        message = f"发现 {len(enriched)} 个设备"
        if skipped:
            message += f"（跳过 {skipped} 个读不到 Serial 的 CA）"
        return AdapterResult.ok(
            message=message,
            raw=(listing.stdout or "")[:8000],
            payload={"devices": enriched},
        )

    @staticmethod
    def _parse_productinfo(text: str | None) -> dict[str, str]:
        """解析 ``shcacli cmd -d shca_N productinfo`` 的表格输出。

        ``status code`` 非 0 直接视为失败（返回空表，调用方据此跳过该 CA）。
        """
        if not text:
            return {}
        status = _PI_STATUS_RE.search(text)
        if status is not None and status.group("code") != "0":
            return {}
        out: dict[str, str] = {}
        for match in _PI_ROW_RE.finditer(text):
            key = match.group("k").strip().lower()
            value = match.group("v").strip()
            if not key or not value:
                continue
            if key == "serial number":
                out["serial"] = value
            elif key in ("part name", "product name", "model"):
                out["model"] = value
            elif key in ("fw version", "firmware version"):
                out["firmware_version"] = value
        return out

    def version_regex(self) -> re.Pattern[str]:
        return _VERSION_RE
