"""厂商 CLI 命令模板的"权威性"护栏：写进模板的每一个词都要能在厂商帮助页里对上。

**起因（2026-09-29 现场日志）**：备份态下发了

    ps3cli /c1 download file=/tmp/fwmanager/JOB-…/TASK-002/running_fw.bin nodelay

工具回了一页帮助、退出码 1。两个错叠在一起，而且第二个比第一个严重：

1. ``nodelay`` **不是 ps3cli 的选项**。``/cx download file=`` 的合法开关只有
   ``fwtype`` / ``nosigchk`` / ``force`` / ``ResetNow`` / ``noverchk``；
   storcli64 同理（官方 StorCLI 参考手册 rev F 与 Broadcom techdocs 的语法行里都没有它）。
2. **方向反了**：``download`` = 主机 → 卡（刷固件），``upload`` = 卡 → 主机（导出镜像）。
   转储要的是"读"，却写了"写" —— 这是**状态与命令不匹配**：备份态下发一条刷写命令，
   目标机上同名文件一旦已存在，就是"备份步骤把固件刷了"。

**2026-10-06 又补一类（本文件第 5 节）**：``storcli64 /c0 show config`` 同样查无此命令（控制器层
的 ``show`` 只认 ``all`` / ``termlog`` / ``dualimage`` 等后缀，Broadcom TechDocs「Controller
Show Commands」清单），现场回的是 ``syntax error, unexpected TOKEN_CONFIG, expecting
$end`` + 退出码 1。它比 ``nodelay`` 更坑的地方在于**被拿去当了备份硬条件**：
于是每张 Broadcom RAID 卡都在 ``BACKUP_FAILED`` 上被阻断，固件一个字节都没被碰过
（``JOB-20261006T020316``）。

本模块把这些都钉住：改错一个词在 CI 里就红，而不是等现场日志里出现一页帮助。

判据取自厂商自己的帮助页/官方手册，不是"本仓库原来怎么写" —— 所以断言是
**负向**的（"不许出现这些词""转储不许是写命令"），换个厂商、换个型号不会无谓变红。
"""

from __future__ import annotations

import dataclasses
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from firmware_manager.adapters import registry as registry_module
from firmware_manager.adapters.base import AdapterContext
from firmware_manager.adapters.broadcom.hba import BroadcomHBAAdapter
from firmware_manager.adapters.broadcom.raid import BroadcomRAIDAdapter
from firmware_manager.adapters.linkdata.hba import Ps3HBAAdapter
from firmware_manager.adapters.linkdata.raid import LinkdataRAIDAdapter
from firmware_manager.adapters.linkdata.switch import Ps3SwitchAdapter
from firmware_manager.adapters.parsing import find_firmware_version
from firmware_manager.adapters.sugon.ib import SugonIBAdapter
from firmware_manager.adapters.sxe.nic import SxeNicAdapter
from firmware_manager.adapters.sxe.nic2 import Sxe2NicAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import (
    BACKUP_FILE_CONFIG,
    BACKUP_FILE_CONTROLLER,
    DeviceType,
)
from firmware_manager.core.models.device import Device
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

#: ``storcli64`` / ``ps3cli`` 家族**不存在**的开关。它们都来自别的工具（或凭想象），
#: 一旦混进模板，现场表现是"一页帮助 + 退出码 1"，而日志里看起来像环境问题。
#: ``nodelay``：某些工具（sasircu 一系）有，storcli/ps3cli 没有；
#: ``activate``：在线固件更新在本家族里叫 ``ResetNow``。
_NOT_A_SWITCH_OF_THIS_FAMILY = ("nodelay", "activate")

#: ``download`` 后面**允许**出现的开关（storcli/ps3cli 帮助页原文）。
#: ``cpld`` 是 download 的**子命令**（``/cx download cpld file=<filepath>``，
#: ps3cli 帮助页原文 "Download the CPLD image."），同样不是"家族外开关"。
_ALLOWED_AFTER_DOWNLOAD = frozenset(
    {"file", "cpld", "fwtype", "nosigchk", "force", "resetnow", "noverchk", "forceclose"}
)

#: 全部真实厂商 Adapter（MockAdapter 是测试替身，不下发命令，排除在外）。
_VENDOR_ADAPTERS = [
    LinkdataRAIDAdapter,
    Ps3HBAAdapter,
    Ps3SwitchAdapter,
    BroadcomRAIDAdapter,
    BroadcomHBAAdapter,
    SugonIBAdapter,
    SxeNicAdapter,
    Sxe2NicAdapter,
]

#: 命令驱动型（命令写在方法体里、不落常量）：护栏只能按 ``cmd_dump`` 的行为验。
#: ⚠️ 已知覆盖边界 —— 这几家的刷写/查询命令是内联拼的，不在本模块的常量扫描范围内。
_COMMAND_DRIVEN_ADAPTERS = [SugonIBAdapter, SxeNicAdapter, Sxe2NicAdapter]


def _tokens(template: str) -> list[str]:
    """把命令模板切成"词"（只按空白切，保留 ``key=value`` 的完整形态）。

    必须按词比而不是子串比：``download activatebackupimage`` 里的 ``activate``
    是另一个命令名的一部分，子串匹配会把它误判成非法开关。
    """
    return [token for token in re.split(r"\s+", template.strip()) if token]


def _is_placeholder(token: str) -> bool:
    return "{" in token and "}" in token


def _commands_table(cls: type) -> Any:
    """取 ``_COMMANDS`` 命令表 —— 它可能是类属性，也可能是**模块级**常量。

    ``broadcom/hba.py`` 用的是模块级的 ``_COMMANDS``（``Final[_Commands]``），
    只在类上找会漏掉整张表，护栏就白写了。
    """
    value = getattr(cls, "_COMMANDS", None)
    if value is not None:
        return value
    module = sys.modules.get(cls.__module__)
    return getattr(module, "_COMMANDS", None) if module is not None else None


def _command_templates(cls: type) -> dict[str, str]:
    """取某个 Adapter 类上**全部**命令模板（``_CMD_*`` 常量 + ``_COMMANDS`` 数据类字段）。

    只扫常量、不扫方法体：命令在本仓库里的唯一合法落点就是这些常量
    （决策 D1：``manifest.yaml`` / ``products.yaml`` 不得出现命令，厂商命令只在 Adapter）。
    """
    found: dict[str, str] = {}
    for name, value in vars(cls).items():
        if name.startswith("_CMD_") and isinstance(value, str) and value:
            found[f"{cls.__name__}.{name}"] = value
    commands = _commands_table(cls)
    if dataclasses.is_dataclass(commands):
        for field in dataclasses.fields(commands):
            value = getattr(commands, field.name)
            if isinstance(value, str) and value:
                found[f"{cls.__name__}._COMMANDS.{field.name}"] = value
    return found


def _dump_template(cls: type) -> str | None:
    """取"转储"模板：``_CMD_DUMP_FW``（多数）或 ``_COMMANDS.dump_fw``（Broadcom HBA）。"""
    value = getattr(cls, "_CMD_DUMP_FW", None)
    if isinstance(value, str):
        return value
    commands = _commands_table(cls)
    if dataclasses.is_dataclass(commands):
        value = getattr(commands, "dump_fw", None)
        if isinstance(value, str):
            return value
    return None


def _all_registered_vendors() -> list[type]:
    """注册表里的真实厂商 Adapter —— 用来保证"新增一家也跑这套护栏"。"""
    registry_module.ensure_adapters_loaded()
    return [cls for cls in registry_module.ADAPTER_REGISTRY.values() if "Mock" not in cls.__name__]


# ---------------------------------------------------------------------- #
# 0) 护栏本身要覆盖到全部厂商 Adapter
# ---------------------------------------------------------------------- #
def test_the_guard_covers_every_registered_vendor_adapter() -> None:
    """新增厂商时，本模块的名单要一起更新 —— 否则护栏对它静默失效。"""
    missing = sorted(
        {cls.__name__ for cls in _all_registered_vendors()}
        - {cls.__name__ for cls in _VENDOR_ADAPTERS}
    )
    assert missing == [], f"这些 Adapter 还没被命令护栏覆盖：{missing}"


# ---------------------------------------------------------------------- #
# 1) 不许出现本家族不存在的开关
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("cls", _VENDOR_ADAPTERS, ids=lambda cls: cls.__name__)
def test_no_template_uses_a_switch_this_cli_family_does_not_have(cls: type) -> None:
    """``nodelay`` / ``activate`` 一个都不许出现在命令模板里。"""
    offenders: list[str] = []
    for name, template in _command_templates(cls).items():
        for token in _tokens(template):
            if token.lower() in _NOT_A_SWITCH_OF_THIS_FAMILY:
                offenders.append(f"{name} → {template!r}（含非法开关 {token}）")
    assert offenders == [], "命令模板里出现了厂商 CLI 不认的开关：\n" + "\n".join(offenders)


@pytest.mark.parametrize("cls", _VENDOR_ADAPTERS, ids=lambda cls: cls.__name__)
def test_download_templates_only_use_documented_switches(cls: type) -> None:
    """``download`` 后面只允许帮助页列出的开关（``file=`` / ``fwtype=`` / ``ResetNow`` …）。"""
    offenders: list[str] = []
    for name, template in _command_templates(cls).items():
        tokens = _tokens(template)
        lowered = [token.lower() for token in tokens]
        if "download" not in lowered:
            continue
        for token in tokens[lowered.index("download") + 1 :]:
            if _is_placeholder(token):
                continue
            key = token.split("=", 1)[0].lower()
            if key in _ALLOWED_AFTER_DOWNLOAD:
                continue
            offenders.append(f"{name} → {template!r}（未登记开关 {token}）")
    assert offenders == [], "download 命令里出现了未登记开关：\n" + "\n".join(offenders)


# ---------------------------------------------------------------------- #
# 2) 转储模板必须是"读"命令，或明确留空
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("cls", _VENDOR_ADAPTERS, ids=lambda cls: cls.__name__)
def test_dump_template_is_a_read_command_or_explicitly_unimplemented(cls: type) -> None:
    """转储发生在**备份态**，只允许两种形态：

    * 读命令（含 ``upload``）—— 卡 → 主机，例如 ``ps3cli /cx upload fw file=…``；
    * 空串 —— 明确"本 Adapter 未实现"（``dump_firmware`` 随即返回 not_supported，
      **一条命令都不下发**）。

    ``download`` 一律出局：那是写命令，出现在备份态就是状态与命令不匹配。
    """
    template = _dump_template(cls)
    if template is None:
        # 命令驱动型 Adapter（``cmd_dump`` 返回 None = 不实现），由下一条用例管。
        assert hasattr(cls, "cmd_dump"), f"{cls.__name__} 既没有转储模板也没有 cmd_dump 表态"
        return
    if template == "":
        return
    lowered = [token.lower() for token in _tokens(template)]
    assert "download" not in lowered, f"{cls.__name__} 的转储模板是写命令：{template!r}"
    assert "upload" in lowered, f"{cls.__name__} 的转储模板既不是读命令也不为空：{template!r}"


# ---------------------------------------------------------------------- #
# 3) 备份态一条写命令都不许下发（对"留空"的两家做行为级验证）
# ---------------------------------------------------------------------- #
class _CommandRecorder:
    """替身 executor：只记录"下发了什么"。"""

    def __init__(self) -> None:
        self.commands: list[str] = []

    def run(self, command: str, *, timeout: int | None = None) -> Any:
        self.commands.append(command)
        raise RuntimeError(f"备份态不该下发命令：{command}")


def _device() -> Device:
    return Device(
        device_id="0000-3b-00-0",
        host_id="srv-003",
        device_type=DeviceType.RAID,
        pci_address="0000:3b:00.0",
        controller_index_raw="c1",
        firmware_version="2.10.0.7",
    )


@pytest.mark.parametrize(
    "cls", [BroadcomRAIDAdapter, BroadcomHBAAdapter], ids=lambda cls: cls.__name__
)
def test_dump_firmware_dispatches_nothing_when_unimplemented(cls: type) -> None:
    """转储未实现时必须"静默退出"：返回 ``not_supported`` 且**零条命令**。

    反向验证（本用例的意义所在）：如果哪天有人把 ``download … nodelay`` 那类
    写命令填回去，这里会因为 ``recorder.commands`` 非空而立刻变红 ——
    而不是等现场"备份把卡刷了"。
    """
    recorder = _CommandRecorder()
    stub = object()
    adapter = cls(ssh=stub, sftp=stub, executor=recorder, settings=Settings())

    result = adapter.dump_firmware(_device())

    assert not result.is_success
    assert recorder.commands == [], f"未实现的转储不该下发命令，实际下发了：{recorder.commands}"


@pytest.mark.parametrize("cls", _COMMAND_DRIVEN_ADAPTERS, ids=lambda cls: cls.__name__)
def test_command_driven_dump_is_absent_or_a_read_command(cls: type) -> None:
    """命令驱动型 Adapter 的 ``cmd_dump``：要么返回 ``None``（不实现），要么是读命令。

    这几家的命令内联在方法体里、扫不到常量，所以按行为验：返回 ``None`` 就是
    "明确不实现"，而**返回一条 ``download`` 命令**正是本次要防的错。
    """
    stub = object()
    adapter = cls(ssh=stub, sftp=stub, executor=object(), settings=Settings())

    command = adapter.cmd_dump(0, "/tmp/fwmanager/running_fw.bin")

    if command is None:
        return
    tokens = [token.lower() for token in _tokens(command)]
    assert "download" not in tokens, f"{cls.__name__} 的转储命令是写命令：{command!r}"
    assert "upload" in tokens, f"{cls.__name__} 的转储命令既不是读命令也不为 None：{command!r}"


# ---------------------------------------------------------------------- #
# 4) 版本判据必须是"卡的固件版本"，不是"工具的版本"
# ---------------------------------------------------------------------- #
def test_cli_version_is_never_taken_as_the_firmware_version() -> None:
    """``ps3cli`` / ``storcli64`` 的输出头部会打 ``CLI Version = …``（工具自己的版本）。

    它一旦被当成"卡上固件版本"，升级验证就会拿工具版本去比目标版本 ——
    现场表现是"版本永远对不上"或"永远对得上"，两种都比报错更难查。
    共享解析层已经把 ``CLI`` 列进排除名单，这里用真机那段文本钉住它。
    """
    # 真机 ``ps3cli /c1 show termlog type=config`` 的开头（2026-09-29 现场日志）。
    text = (
        "CLI Version      = 2.10.0.7 Sep 23 2026 13:41:55\n"
        "Operating System = Linux 5.14.0-162.6.1.el9_1.x86_64\n"
        "System Time      = 2026-09-29 01:38:31\n"
    )
    assert find_firmware_version(text) is None

    with_fw = text + "FW Package Version = 5.10.0.0-01\n"
    assert find_firmware_version(with_fw) == "5.10.0.0-01"


# ---------------------------------------------------------------------- #
# 5) 控制器层的 ``show`` 不许接厂商清单里没有的后缀
# ---------------------------------------------------------------------- #
#: ``storcli64`` / ``ps3cli`` 家族的**控制器层** ``show`` 在厂商文档里有的后缀
#: （Broadcom TechDocs「Controller Show Commands」与本版帮助页交集）。
#: 拿不准后缀时，宁可改用已经实测过的 ``show all``，也不要猜一个填进模板。
_CONTROLLER_SHOW_SUFFIXES = frozenset({"all", "dualimage", "termlog", "activefw"})

#: 控制器层 ``show``：``/c0``、``/call``、``/c{c_index}`` 三种目标写法都要认。
_CONTROLLER_SHOW_RE = re.compile(r"/(?:call|c[x0-9{][\w{}]*)\s+show(?:\s+([A-Za-z][\w-]*))?")


def _storcli_family_adapters() -> list[type]:
    return [cls for cls in _VENDOR_ADAPTERS if cls.tool_binary in ("storcli64", "ps3cli")]


@pytest.mark.parametrize("cls", _storcli_family_adapters(), ids=lambda cls: cls.__name__)
def test_controller_level_show_only_uses_suffixes_the_vendor_documents(cls: type) -> None:
    """``/cx show <后缀>`` 的后缀必须在厂商清单里 —— ``show config`` 不在。

    反向验证（本用例的意义所在）：把旧那条 ``storcli64 /cN show config`` 填回任何命令
    模板，这里就红 —— 否则代价是现场**整型号的卡**都被 ``BACKUP_FAILED`` 默认阻断
    （厂商解析器报 ``unexpected TOKEN_CONFIG``，看上去像环境问题）。
    """
    offenders: list[str] = []
    for name, template in _command_templates(cls).items():
        for match in _CONTROLLER_SHOW_RE.finditer(template):
            suffix = match.group(1)
            if suffix is None or suffix.lower() in _CONTROLLER_SHOW_SUFFIXES:
                continue
            offenders.append(f"{name} → {template!r}（后缀 {suffix} 查无此命令）")
    assert offenders == [], "控制器层 show 用了厂商不认的后缀：\n" + "\n".join(offenders)


#: 现场 ``storcli64 /c0 show all`` 的节选（JOB-20261006T020316，srv-001 9560-8i）。
_REAL_SHOW_ALL = (
    "Controller = 0\nStatus = Success\nDescription = None\n\n"
    "Basics :\n======\nController = 0\n"
    "Model = MegaRAID 9560-8i 4GB\nSerial Number = SPE1027088\n"
    "PCI Address = 00:42:00:00\n\n"
    "Version :\n=======\nFirmware Package Build = 52.37.0-6663\n"
    "Firmware Version = 5.370.02-4276\n\n"
    "Status :\n======\nController Status = Optimal\nCurrent Personality = RAID-Mode\n"
)

_REAL_SHOW_SUMMARY = (
    "Ctl  Type  Recv  Opt  Buf  WB  Cache  Cfg  Strip  Size   Init  Rate\n"
    "====================================================================\n"
    "  0  RAID  Yes   No   No   WB  Enabled  Yes  256KB  3.486 TB  N/A  30%\n\n"
    "-------------------------------------------------------------\n"
    "DG = 0   Number of VDs = 1   Number of Hot Spares = 0\n"
    "-------------------------------------------------------------\n"
    "      State             = Optimal\n      Type              = RAID 0\n"
)


class _StorcliLikeExecutor:
    """按真机形态回放：认得的命令给文本，**不认的给"一页帮助 + 退出码 1"**。

    关键在后者：只会回放成功的替身测不出真问题 —— ``show config`` 一旦回到代码里，
    它仍然会"成功"。这里让"厂商不认"真的失败，才能测到那道硬阻断。
    """

    def __init__(self, pages: dict[str, str]) -> None:
        self._pages = pages
        self.commands: list[str] = []

    def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        if command in self._pages:
            return CommandResult(command=command, return_code=0, stdout=self._pages[command])
        if "show config" in command:
            return CommandResult(
                command=command,
                return_code=1,
                stdout="syntax error, unexpected TOKEN_CONFIG, expecting $end\n"
                "Command options must be entered in the same order as displayed in the help.",
            )
        return CommandResult(command=command, return_code=1, stdout="")


def test_raid_backup_lands_config_snapshot_without_show_config(tmp_path: Path) -> None:
    """备份不得再依赖 ``show config``（厂商不认），也不得多开一道硬阻断。

    现场旧路径：backup 第一条就发 ``storcli64 /c0 show config`` → 退出码 1 →
    ``BACKUP_FAILED``（"无现场快照即禁止刷写"），**这张卡永远刷不动**。现在硬条件是
    ``show all``，``show`` 只作拓扑摘要，拿不到时退回 ``show all``。
    """
    executor = _StorcliLikeExecutor(
        {
            "storcli64 /c0 show all": _REAL_SHOW_ALL,
            "storcli64 /c0 show": _REAL_SHOW_SUMMARY,
        }
    )
    stub = object()
    adapter = BroadcomRAIDAdapter(
        ssh=stub,
        sftp=stub,
        executor=executor,
        settings=Settings(),
        context=AdapterContext(backup_dir=tmp_path),
    )
    device = Device(
        device_id="d-0000_42_00_0-SPE1027088",
        host_id="srv-001",
        device_type=DeviceType.RAID,
        pci_address="0000:42:00.0",
        controller_index_raw="c0",
        firmware_version="5.370.02-4276",
    )

    result = adapter.backup(device)

    assert result.is_success, (
        f"备份不该被一条厂商不认的命令卡住：{result.error_code} {result.message}"
    )
    assert not any("show config" in command for command in executor.commands), (
        f"又发了 storcli 不认的 show config：{executor.commands}"
    )
    config = tmp_path / BACKUP_FILE_CONFIG
    controller = tmp_path / BACKUP_FILE_CONTROLLER
    assert config.is_file() and controller.is_file(), "现场快照必须落盘（§12）"
    assert "DG = 0" in config.read_text(encoding="utf-8"), "config.txt 要的正是拓扑摘要"
    assert "Controller Status = Optimal" in controller.read_text(encoding="utf-8")


def test_raid_backup_falls_back_to_show_all_when_summary_is_unavailable(
    tmp_path: Path,
) -> None:
    """``show`` 拿不到不得变成第二道硬阻断 —— 退回 ``show all`` 顶上，刷写照常。"""
    executor = _StorcliLikeExecutor({"storcli64 /c0 show all": _REAL_SHOW_ALL})
    stub = object()
    adapter = BroadcomRAIDAdapter(
        ssh=stub,
        sftp=stub,
        executor=executor,
        settings=Settings(),
        context=AdapterContext(backup_dir=tmp_path),
    )
    device = Device(
        device_id="d-0000_42_00_0-SPE1027088",
        host_id="srv-001",
        device_type=DeviceType.RAID,
        pci_address="0000:42:00.0",
        controller_index_raw="c0",
    )

    result = adapter.backup(device)

    assert result.is_success, f"{result.error_code} {result.message}"
    assert "Controller Status = Optimal" in (tmp_path / BACKUP_FILE_CONFIG).read_text(
        encoding="utf-8"
    )
