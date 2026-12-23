"""``settings.yaml`` 的点选式编辑（PRD §6 / §21.1）。

**为什么必须"只写改动项"而不重写整份文件**：

``config/settings.yaml`` 的定位是**覆盖文件**——它把全部键都注释掉，默认值集中
定义在 ``constants.py`` 与 ``config.py`` 里（连注释里都写着"不要把默认值原样抄成
生效配置"）。如果用 ``yaml.safe_dump`` 重写，会有两个后果：

1. 几十段中文说明全部丢失，文件从"带解释的说明书"退化成"一堆数字"；
2. 把默认值固化进文件——将来代码调了默认值，这份文件就成了**静默的旧值**，
   行为与文档不一致且没有任何地方会报错。

所以本模块走**就地改文本**：只把用户勾中的那几行的 ``#`` 去掉并改值，
其余字节一动不动。这正好就是文件开头写的用法："只把你要改的那几行前面的 # 去掉"。

**不做的事**：不暴露安全护栏项（``security.forceable_error_codes`` 等元组字段）。
它们不是给小白调的，写错了会让"软阻断可被覆盖"的集合静默变化。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from .config import Settings, load_settings

__all__ = [
    "EXPOSED_FIELDS",
    "FIELD_LABELS",
    "SettingField",
    "apply_overrides",
    "iter_fields",
    "load_effective",
    "restore_defaults",
    "save_overrides",
]

#: 一行"可能是配置项"的文本（允许前面带 ``#``）。
_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<indent>[ \t]*)(?P<mark>#\s*)?(?P<key>[a-z_]+):(?P<rest>.*)$"
)

#: 面向小白的字段说明（section, name）→ (中文名, 什么时候该改)。
#: 没写在这里的字段**不暴露**——宁可少给，也不给一个看不懂的旋钮。
FIELD_LABELS: Final[dict[tuple[str, str], tuple[str, str]]] = {
    ("execution", "max_hosts"): (
        "同时刷几台机器",
        "机器多、网络好可以调大；越大越快，但主控压力也越大",
    ),
    ("execution", "max_devices_per_host"): (
        "同一台机器内同时刷几张卡",
        "强烈建议保持 1：同机多卡并发会互相拖垮 IO，且出故障无法归因",
    ),
    ("execution", "keep_going"): (
        "一台机器里某张卡失败后是否继续刷其它卡",
        "灰度刷机建议开：用一台的失败换取其余台的判断时间",
    ),
    ("execution", "max_rollback_attempts"): (
        "自动重试次数（保留字段，当前版本不生效）",
        "该配置项保留以兼容既有 settings.yaml；本版本刷写失败后一律转人工处置，不自动重试",
    ),
    ("execution", "distribute_dir"): (
        "固件与工具分发到目标机的哪个目录",
        "「固件及工具传送」默认送到这里；必须是目标机上的绝对路径（如 /tmp/fwmanager/dist）",
    ),
    # ⚠️ 2026-10-02：「内网带宽」不再作为可调项暴露 —— 估算一律以**自动实测**的
    # 真实吞吐为准（每次「固件及工具传送」都会顺手把 put 的字节数/耗时记进
    # ``<工作区>/bandwidth.json``，预检取其中较慢的一档）。手填一个可能偏乐观的
    # 数字只会让「传输窗口」失真，所以这一项从表单里移除。
    # ``Settings.execution.network_kbps`` 字段保留（兼容既有 settings.yaml），
    # 只在**没有任何实测样本**时作为兜底口径使用。
    ("timeout", "connect_timeout"): (
        "SSH 连接超时（秒）",
        "只在**建连握手**阶段生效；机房网络慢、握手经常超时就调大（不影响已连上的命令）",
    ),
    ("timeout", "command_timeout"): (
        "单条远程命令超时（秒）",
        "RAID 卡刷写本身可能十几分钟，报“命令超时”就调大它",
    ),
    ("timeout", "discovery_timeout"): (
        "扫描期单条命令超时（秒）",
        "只影响「扫描设备」这一步的只读命令；一般不用动，调小可更快发现挂住的厂商 CLI",
    ),
    ("timeout", "reboot_timeout"): (
        "重启后等待机器回来的超时（秒）",
        "机器重启慢（阵列自检久）就调大；超时会判 HOST_UNREACHABLE",
    ),
    ("timeout", "ac_power_off_timeout"): (
        "等现场拔掉 AC 电源的超时（秒）",
        "只对声明「AC 完全掉电」的固件生效：平台不下发任何命令，靠人走到机器前拔电；"
        "拔电后等回环上电仍按「重启超时」重新起算满额，不受本项影响",
    ),
    ("timeout", "overall_task_timeout"): (
        "单个设备整条流程总超时（秒）",
        "连接→发现→预检→备份→上传→刷写→验证，全流程上限",
    ),
    ("timeout", "device_lost_probe_window"): (
        "刷写后设备从总线消失的等待窗口（秒）",
        "窗口内回来算暂态；0 = 不等，立即判 DEVICE_LOST",
    ),
    ("timeout", "device_lost_rescan_interval"): ("消失窗口内的重扫间隔（秒）", "一般不用改"),
    ("timeout", "preflight_timeout"): ("单台设备预检查超时（秒）", "一般不用改"),
    ("timeout", "poll_interval"): ("命令轮询间隔（秒）", "一般不用改"),
    ("timeout", "ssh_keepalive"): ("SSH 心跳间隔（秒，0=关闭）", "网络会老化空闲连接时调小"),
    ("lock", "root"): ("目标机上的锁目录", "多主控并存时靠它避免两台主控同时刷同一张卡"),
    # ⚠️ 持锁期**不刷新心跳**（``_start_lock_heartbeat`` 尚未实现，见 runner.py：
    # ``heartbeat_at`` 只在取锁时写一次）。所以本字段不是"多久刷一次锁"，
    # 而是"无 meta 的孤儿锁目录年龄达到多少秒才允许回收"的判定阈值。
    ("lock", "heartbeat_interval"): (
        "孤儿锁回收判定间隔（秒）",
        "持锁期间不会刷新心跳（续租未实现）；本值只用于判定「没写出 meta 的锁目录是否可回收」，一般不用改",
    ),
    ("lock", "ttl"): (
        "锁存活时长（秒）",
        "必须大于上面的回收判定间隔；因持锁期不刷新心跳，它也是「健康锁不被误判为陈旧」的下限，须大于单台最长耗时",
    ),
    ("retention", "keep_jobs"): ("保留最近几个 Job", "磁盘紧张就调小"),
    ("retention", "keep_days"): ("保留最近几天的 Job", "磁盘紧张就调小"),
    ("plan", "min_match_ratio"): (
        "覆盖率告警阈值（0~1）",
        "低于该比例时 plan 会显著告警；100 台里 95 台匹配不上几乎一定是仓库放错了",
    ),
    ("plan", "default_output"): (
        "计划文件默认名",
        "CLI 的 plan 命令未传 -o 时的输出文件名（GUI 生成计划不受此值影响）",
    ),
    ("database", "path"): ("SQLite 数据库文件路径", "一般不用改"),
    ("database", "busy_timeout_ms"): (
        "数据库忙等待（毫秒）",
        "并发大、报 database is locked 就调大",
    ),
}

#: 暴露给表单的字段顺序（按"小白可能真的要动"的程度排序）。
EXPOSED_FIELDS: Final[tuple[tuple[str, str], ...]] = (
    ("execution", "max_hosts"),
    ("execution", "max_devices_per_host"),
    ("execution", "keep_going"),
    ("execution", "max_rollback_attempts"),
    ("execution", "distribute_dir"),
    # 2026-10-02：「内网带宽」(execution.network_kbps) 已从表单移除 —— 估算改用
    # 自动实测的真实吞吐（见 ``firmware_manager.bandwidth``）。字段本身保留。
    # 2026-09-30 补：``timeout.connect_timeout`` 在 config.py 里有、ssh.py 建连时也在用，
    # 但表单里没有 —— 想调它的人只能去改 YAML，而 GUI 又不提供编辑入口。
    ("timeout", "connect_timeout"),
    ("timeout", "command_timeout"),
    # 2026-10-08：扫描期专用上限。与 command_timeout 分开是有意的 ——
    # 只读的扫描命令共用 1800s 会让一个挂住的厂商 CLI 拖死整次扫描（见 constants.py）。
    ("timeout", "discovery_timeout"),
    ("timeout", "reboot_timeout"),
    ("timeout", "ac_power_off_timeout"),
    ("timeout", "overall_task_timeout"),
    ("timeout", "device_lost_probe_window"),
    ("timeout", "device_lost_rescan_interval"),
    ("timeout", "preflight_timeout"),
    ("timeout", "poll_interval"),
    ("timeout", "ssh_keepalive"),
    ("lock", "root"),
    ("lock", "heartbeat_interval"),
    ("lock", "ttl"),
    ("retention", "keep_jobs"),
    ("retention", "keep_days"),
    ("plan", "min_match_ratio"),
    ("plan", "default_output"),
    ("database", "path"),
    ("database", "busy_timeout_ms"),
)


@dataclass(frozen=True, slots=True)
class SettingField:
    """一个可点选的配置项。"""

    section: str
    name: str
    kind: str  # "int" | "float" | "bool" | "str"
    default: Any
    current: Any
    label: str
    hint: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.section, self.name)

    @property
    def is_overridden(self) -> bool:
        """当前值是否已偏离默认（= 文件里显式写了）。"""
        return self.current != self.default


def _kind_of(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    return "str"


def load_effective(settings_path: Path) -> Settings:
    """读当前生效配置（文件里的覆盖 + 代码默认值）。"""
    return load_settings(Path(settings_path))


def iter_fields(settings: Settings) -> tuple[SettingField, ...]:
    """按 :data:`EXPOSED_FIELDS` 列出可编辑字段（默认值取自 :class:`Settings`）。"""
    defaults = Settings()
    fields: list[SettingField] = []
    for section, name in EXPOSED_FIELDS:
        default_value = getattr(getattr(defaults, section), name)
        current_value = getattr(getattr(settings, section), name)
        label, hint = FIELD_LABELS.get((section, name), (f"{section}.{name}", ""))
        fields.append(
            SettingField(
                section=section,
                name=name,
                kind=_kind_of(default_value),
                default=default_value,
                current=current_value,
                label=label,
                hint=hint,
            )
        )
    return tuple(fields)


def _render(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _section_has_active_field(lines: list[str], start: int) -> bool:
    """从 ``start`` 往下看，本段（到下一个顶层键为止）是否还有**生效的**子项。

    "生效的子项"= 有缩进且没有被 ``#`` 注释掉的 ``key: value`` 行。
    """
    for line in lines[start:]:
        match = _LINE_RE.match(line)
        if match is None:
            continue
        if not match.group("indent") and not match.group("rest").strip():
            return False  # 下一个顶层键：本段到此结束
        if match.group("indent") and not match.group("mark"):
            return True
    return False


def _comment_out_empty_sections(lines: list[str], sections: set[str]) -> list[str]:
    """把"下面已经没有任何生效子项"的段头重新注释掉。

    只在 ``sections``（本次被恢复默认的段）里动手，别的段一个字节都不碰。

    **为什么必须有这一步**：`apply_overrides` 为了写入某个段会把它的段头取消注释
    （``# timeout:`` → ``timeout:``）。之后用户点「恢复默认配置」，子项被逐个注释回去，
    文件里就留下一个**空的** ``timeout:`` —— YAML 把它解析成 ``None``，
    Settings 校验直接失败（表现是"点保存报错、settings 打不开"）。
    """
    result = list(lines)
    for index, line in enumerate(result):
        match = _LINE_RE.match(line)
        if match is None or match.group("mark") or match.group("indent"):
            continue
        if match.group("rest").strip() or match.group("key") not in sections:
            continue
        if not _section_has_active_field(result, index + 1):
            result[index] = f"# {line}"
    return result


def apply_overrides(
    text: str,
    overrides: dict[str, dict[str, Any]],
    *,
    restore: dict[str, dict[str, Any]] | None = None,
) -> str:
    """就地改文本：取消被覆盖项的注释并改值，其余行原样保留。

    文件里找不到的 section / 字段会**追加到末尾**（新建的用户配置段）。

    ``restore`` 是"**恢复默认**"的另一半：把列在这里的 ``section.name`` **重新注释掉**
    并写回默认值。界面上"取消勾选 + 保存"就走到这条路径 —— 勾选框的语义必须是
    "这一项是不是我显式改过"，否则用户取消了勾选、文件里那行却还在生效，
    界面与行为就对不上了（这正是"覆盖文件"最容易骗人的地方）。
    已经是注释状态且值就等于默认值的行**一字不动**（保持文件字节稳定）。
    """
    restores: dict[str, dict[str, Any]] = restore or {}
    lines = text.splitlines()
    out: list[str] = []
    current_section: str | None = None
    handled: set[tuple[str, str]] = set()
    opened: set[str] = set()

    for line in lines:
        match = _LINE_RE.match(line)
        if match is None:
            out.append(line)
            continue
        indent, key, rest = (
            match.group("indent"),
            match.group("key"),
            match.group("rest").strip(),
        )
        commented = bool(match.group("mark"))
        is_field = bool(indent) or bool(rest)

        if not is_field:
            # 顶层 section 头。**只认第一个同名段**：settings.yaml 末尾的
            # "默认值速查表"里也有 execution:/timeout: 这类同名块，把它们一并
            # 取消注释会让后面的空块覆盖前面的真配置（execution 被解析成 None）。
            if key in overrides and key not in opened:
                opened.add(key)
                current_section = key
                out.append(f"{key}:")
            elif key in overrides:
                current_section = None  # 速查表/重复块：整块跳过
                out.append(line)
            else:
                current_section = key
                out.append(line)
            continue

        section = current_section
        section_overrides = overrides.get(section, {}) if section is not None else {}
        if key in section_overrides and (section, key) not in handled:
            handled.add((section, key))
            out.append(f"  {key}: {_render(section_overrides[key])}")
            continue

        section_restores = restores.get(section, {}) if section is not None else {}
        if key in section_restores and (section, key) not in handled:
            handled.add((section, key))
            default_text = _render(section_restores[key])
            if commented and rest == default_text:
                out.append(line)  # 本来就没改过 —— 一个字节都不动
            else:
                out.append(f"#   {key}: {default_text}")
            continue
        out.append(line)

    trailing: list[str] = []
    for section, items in overrides.items():
        missing = {name: value for name, value in items.items() if (section, name) not in handled}
        if not missing:
            continue
        if section not in opened:
            trailing.append("")
            trailing.append(f"# ---- 由【设置】界面新增（{section}）----")
            trailing.append(f"{section}:")
        for name, value in missing.items():
            trailing.append(f"  {name}: {_render(value)}")
    if trailing:
        out.extend(trailing)
    out = _comment_out_empty_sections(out, set(restores))
    return "\n".join(out) + ("\n" if text.endswith("\n") or not text else "")


def save_overrides(
    settings_path: Path,
    overrides: dict[str, dict[str, Any]],
    *,
    restore: dict[str, dict[str, Any]] | None = None,
) -> Path:
    """把覆盖项写回 settings.yaml（先备份，再校验，再落盘）。

    ``restore`` 见 :func:`apply_overrides`：传了就把这些项恢复成默认（重新注释）。

    校验用 :func:`load_settings` 走一遍真实的 Schema：写坏了会当场发现，
    而不是等到某次 scan 才炸。
    """
    path = Path(settings_path)
    text = path.read_text(encoding="utf-8")
    updated = apply_overrides(text, overrides, restore=restore)

    backup = path.with_name(path.name + ".bak")
    if path.is_file():
        # ``newline=""``：settings.yaml 与它的 .bak 都按 LF 落盘，
        # 跨平台字节一致（见仓库根 .gitattributes）
        backup.write_text(text, encoding="utf-8", newline="")

    path.write_text(updated, encoding="utf-8", newline="")
    try:
        load_settings(path)
    except Exception:
        path.write_text(text, encoding="utf-8", newline="")
        raise
    return backup


def restore_defaults(settings_path: Path) -> Path | None:
    """把所有**已被覆盖**的暴露项恢复成代码默认值（= 从文件里去掉这些行）。

    这是「恢复默认配置」按钮的实现：界面上先取消全部勾选，保存时走到这里。
    只动 :data:`EXPOSED_FIELDS` 里的项 —— 安全护栏项（``security.*`` 等）本就不暴露，
    不能借"恢复默认"的名义把它们改掉。

    返回备份文件路径；本来就没有任何覆盖项时返回 ``None``（不写文件，
    免得每次都留下一个内容相同的 ``.bak``）。
    """
    path = Path(settings_path)
    restore: dict[str, dict[str, Any]] = {}
    for field in iter_fields(load_effective(path)):
        if field.is_overridden:
            restore.setdefault(field.section, {})[field.name] = field.default
    if not restore:
        return None
    return save_overrides(path, {}, restore=restore)
