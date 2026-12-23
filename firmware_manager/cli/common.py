"""CLI 公共件：共享选项、参数校验与未实现占位。

本模块承载 §21.1 的**参数层安全边界**（这部分必须真实现，不能占位）：

* ``--force`` 只接受**软阻断**错误码，硬阻断在任何参数下都不可覆盖（约束 7）；
* ``--force`` 必须搭配 ``--reason``，二者缺一即参数错误（留痕审计，§17.1）；
* ``--hosts`` 与 ``--host-file`` 互斥；
* 高风险设备的确认在执行前**一次完成**（§17.3），``--confirm-reboot`` 仅为兼容旧脚本保留；
"""

from __future__ import annotations

import unicodedata
from pathlib import Path
from typing import Final, NoReturn

import click

from ..constants import (
    ERROR_CODES,
    FORCEABLE_ERROR_CODES,
    ErrorCode,
    OutputFormatLiteral,
    ReportFormatLiteral,
)

__all__ = [
    "display_width",
    "ensure_reason_for_force",
    "error_code_description",
    "failure_detail_lines",
    "not_implemented",
    "pad_display",
    "parse_force_codes",
    "reject_mutually_exclusive",
    "resolve_format",
]

_SOFT_CODES = ", ".join(sorted(code.value for code in FORCEABLE_ERROR_CODES))

#: 一行式归因里原因文字的截断长度。报告 / JSON 里有全文，终端里只要够定位即可 ——
#: 不截断时一条 ``stderr`` 回显能把整屏冲掉，反而看不见"是哪台设备"。
_REASON_LIMIT: Final[int] = 160


def not_implemented(feature: str) -> NoReturn:
    """业务逻辑占位：明确告知"脚手架未实现"，并以非零码退出（不假装成功）。"""
    msg = f"[脚手架占位] {feature} 的业务实现尚未落地（本仓库为 V1 脚手架）"
    raise click.ClickException(msg)


class _ForceParam(click.ParamType):
    name = "soft_error_code"

    def convert(self, value: object, param: object, ctx: object) -> ErrorCode:
        text = str(value).strip().upper()
        try:
            code = ErrorCode(text)
        except ValueError:
            self.fail(f"未知错误码 {value!r}（§19.3 之外不接受）", param, ctx)
        if code not in FORCEABLE_ERROR_CODES:
            spec = ERROR_CODES[code]
            self.fail(
                f"{code.value} 为{spec.blocking.value}阻断，--force 不可覆盖"
                f"（可覆盖的软阻断仅：{_SOFT_CODES}）",
                param,
                ctx,
            )
        return code


FORCE_CODE = _ForceParam()


def parse_force_codes(values: tuple[ErrorCode | str, ...]) -> frozenset[ErrorCode]:
    """把 ``--force`` 收集到的值整理成错误码集合。

    ``--force`` 的 ``type=FORCE_CODE`` 已在 click 层完成"存在性 + 软阻断"校验，
    这里拿到的应当已经是 :class:`ErrorCode`；``str`` 分支只兜住
    **直接调用本函数的测试**（不走 click 解析）。保留它也要经同样的软阻断检查 ——
    否则绕开 click 的调用方能把硬阻断塞进来。
    """
    codes: set[ErrorCode] = set()
    for chunk in values:
        code = chunk if isinstance(chunk, ErrorCode) else ErrorCode(str(chunk).strip().upper())
        if code not in FORCEABLE_ERROR_CODES:
            msg = f"{code.value} 为硬阻断，--force 不可覆盖（约束 7）"
            raise click.UsageError(msg)
        codes.add(code)
    return frozenset(codes)


def ensure_reason_for_force(force: tuple[str, ...], reason: str | None) -> None:
    """``--force`` 必带 ``--reason``（约束 7：覆盖软阻断必须完整留痕）。"""
    if force and not (reason and reason.strip()):
        msg = "--force 必须同时提供 --reason（写入 Job.force_overrides 与设备日志）"
        raise click.UsageError(msg)
    if reason and not force:
        raise click.UsageError("--reason 仅在配合 --force 时有意义")


def reject_mutually_exclusive(*, hosts: tuple[str, ...], host_file: Path | None) -> None:
    """``--hosts`` 与 ``--host-file`` 互斥（§21.1）。"""
    if hosts and host_file:
        raise click.UsageError("--hosts 与 --host-file 互斥，只能二选一")


def resolve_format(value: str) -> OutputFormatLiteral | ReportFormatLiteral:
    """--format 已由 click Choice 约束，此处仅收敛类型。"""
    return value  # type: ignore[return-value]


# ---------------- 复用选项装饰器 ----------------
inventory_option = click.option(
    "-i",
    "--inventory",
    "inventory",
    type=click.Path(exists=False, dir_okay=False, path_type=Path),
    help="主机清单 YAML（§7）",
)
firmware_repo_option = click.option(
    "--firmware",
    "firmware_repo",
    type=click.Path(exists=False, file_okay=False, path_type=Path),
    help="固件仓库根目录（含 MANIFESTS.sha256）",
)
hosts_option = click.option(
    "--hosts",
    "hosts",
    multiple=True,
    metavar="HOST_ID[,HOST_ID]",
    help="主机级范围选择（运行时子集，与 enabled 纳管开关语义不同）",
)
host_file_option = click.option(
    "--host-file",
    "host_file",
    type=click.Path(exists=False, dir_okay=False, path_type=Path),
    help="从子集清单读取主机（与 --hosts 互斥）",
)
include_option = click.option(
    "--include",
    "include",
    multiple=True,
    metavar="KEY=VAL[,VAL]",
    help="入选过滤，可多次；KEY∈{host,device_type,vendor,model,controller,pci_address}",
)
exclude_option = click.option(
    "--exclude",
    "exclude",
    multiple=True,
    metavar="KEY=VAL[,VAL]",
    help="排除过滤，可多次；优先级高于 --include",
)
format_option = click.option(
    "--format",
    "output_format",
    type=click.Choice(["text", "json"], case_sensitive=False),
    default="text",
    show_default=True,
    help="输出格式（json 供 CI/CD 机器消费）",
)
settings_option = click.option(
    "--settings",
    "settings_file",
    type=click.Path(exists=False, dir_okay=False, path_type=Path),
    default=Path("config/settings.yaml"),
    show_default=True,
    help="统一配置（超时/并发/保留/阈值）",
)


def emit(payload: object, *, as_json: bool) -> None:
    """统一输出：``--format json`` 走机器可读，默认人类可读。"""
    import json

    if as_json:
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    else:
        click.echo(payload)


def display_width(text: object) -> int:
    """文本的**终端显示列宽**（CJK 全角字符占 2 列）。

    终端对齐用的是"列"而不是"字符数"：``f"{x:<20}"`` 按字符数补空格，
    中文（如「厂商/型号」这一列表头与 ``Linkdata 2230-18i`` 这类值）会算少一半，
    整张表当场错位。所以文本表一律走 :func:`pad_display`。
    """
    value = "" if text is None else str(text)
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in value)


def pad_display(text: object, width: int) -> str:
    """按**显示列宽**左对齐补空格；超出宽度时原样返回（**不截断**）。

    截断会把"厂商 / 型号"这类关键信息吃掉，而现场宁可看到一行被顶开，
    也不要看到一个被砍成 ``Broadcom MegaRAID 95…`` 的名字。
    """
    value = "" if text is None else str(text)
    return value + " " * max(0, width - display_width(value))


def error_code_description(code: object) -> str:
    """错误码 → §19.3 中文说明（``VERIFY_VERSION_MISMATCH`` → 「版本/配置与预期不符」）。

    **描述文字的唯一来源是 Core 的** :data:`~firmware_manager.constants.ERROR_CODES`
    —— CLI 与 GUI 都只是取值，谁也不另抄一份措辞（抄了就会两次改动对不上）。
    未登记 / 空值返回空串（调用方据此决定要不要显示括号），**不猜**一个说法。
    """
    text = str(getattr(code, "value", code) or "").strip()
    if not text:
        return ""
    try:
        spec = ERROR_CODES.get(ErrorCode(text.upper()))
    except ValueError:
        return ""
    return spec.description if spec is not None else ""


def _plain(value: object) -> str:
    """枚举取 ``value``、``None`` 取空串（展示用，不参与判定）。"""
    if value is None:
        return ""
    return str(getattr(value, "value", value))


def _one_line(task: object) -> str:
    """一条"未成功但无需人工介入"的设备 → 一行归因。"""
    code = _plain(getattr(task, "error_code", None))
    label = error_code_description(code)
    reason = str(getattr(task, "error_message", "") or "").strip()
    if len(reason) > _REASON_LIMIT:
        reason = reason[:_REASON_LIMIT] + "…"
    bits = [
        f"  {getattr(task, 'host_id', '')}/{getattr(task, 'device_id', '')}",
        _plain(getattr(task, "final_state", None)) or "-",
    ]
    if code:
        bits.append(f"{code}（{label}）" if label else code)
    if reason:
        bits.append(f"原因：{reason}")
    return "  ".join(bits)


def failure_detail_lines(tasks, *, job_id: str = "") -> list[str]:
    """失败 / 未成功的 Task → 详细失败信息（CLI 的「失败详情」段，**唯一实现**）。

    用户口径（2026-10-03）：「当任务失败时，打印详细的失败信息」——
    只给一行 ``FAILED VERIFY_VERSION_MISMATCH`` 是不够的：现场既不知道
    **为什么**失败（原因文字此前在 CLI 上根本不显示），也不知道**下一步敲什么**。

    分两段，因为两类问题的处置方式完全不同：

    * **需人工处置**（判据委托 :func:`~firmware_manager.core.state.progress.
      needs_manual_intervention`，与报告 / GUI / 保留策略同一口径）——
      逐条给「状态 + 错误码（中文说明）+ 失败原因 + 下一步命令」。
      这类是"设备已被写操作触碰、实际固件版本未知"，必须有人去看；
    * **未成功但无需人工介入**（``BLOCKED`` / ``NO_MATCH`` / ``UNSUPPORTED`` /
      ``ABORTED`` / ``STALE_PLAN`` / 人工取消的 ``SKIPPED``）—— 一行一条。
      设备没被碰过，照着原因改配置或补固件包即可。

    成功（``SUCCESS``）与"未闭环"（``final_state is None``）都不在此列：
    前者无事可报，后者由 ``job orphans`` 负责（它才是残迹的处置入口）。
    没有任何失败时返回空表（调用方据此决定不打印整段）。
    """
    from ..core.state.progress import needs_manual_intervention, next_command_for

    manual: list[object] = []
    others: list[object] = []
    for task in tasks:
        final_state = getattr(task, "final_state", None)
        error_code = getattr(task, "error_code", None)
        if final_state is None:
            continue
        if needs_manual_intervention(final_state=final_state, error_code=error_code):
            manual.append(task)
        elif _plain(final_state) != "SUCCESS":
            others.append(task)

    if not manual and not others:
        return []

    lines: list[str] = []
    if manual:
        lines.append("")
        lines.append(f"需人工处置（{len(manual)} 项）—— 设备已被写操作触碰，实际固件版本未知")
        for task in manual:
            device_id = str(getattr(task, "device_id", "") or "")
            code = _plain(getattr(task, "error_code", None))
            label = error_code_description(code)
            head = (
                f"  {getattr(task, 'host_id', '')}/{device_id}"
                f"  {getattr(task, 'pci_address', '') or '-'}"
                f"  {_plain(getattr(task, 'final_state', None)) or '-'}"
            )
            if code:
                head += f"  {code}" + (f"（{label}）" if label else "")
            lines.append(head)
            reason = str(getattr(task, "error_message", "") or "").strip()
            lines.append(
                f"      失败原因：{reason}"
                if reason
                else "      失败原因：（工具未附带原因说明，见该设备目录下的阶段日志）"
            )
            lines.append(f"      下一步　：{next_command_for(job_id, device_id, code)}")

    if others:
        lines.append("")
        lines.append(f"未成功（{len(others)} 项）—— 设备未被写操作触碰，按原因处理后可重试")
        lines.extend(_one_line(task) for task in others)

    return lines


#: §11.3 两级范围选择的合法键（--include / --exclude 共用）。
#:
#: **只有一份**：CLI 层"键名是否合法"必须与 Core 的 Matcher 判据同一口径，否则会出现
#: "计划阶段接受、执行阶段不认"的两套语义。
SCOPE_KEYS = frozenset({"host", "device_type", "vendor", "model", "controller", "pci_address"})


def parse_scope(items: tuple[str, ...], *, flag: str) -> tuple[str, ...]:
    """校验并规范化 KEY=VAL[,VAL] 形态（只校验，不求值）。

    筛选语义（controller 别名展开为 BDF 等）必须落在 Core 的 Matcher 里；CLI 层自己
    "顺手过滤"会让两级范围选择出现两套不同语义（§11.3）。

    实现**只有这一份**（P1-13）。plan 与 upgrade 原来各写一套，分歧正好落在文档形式
    KEY=VAL[,VAL] 上：plan 不切逗号、原样回传，所以 vendor=A,B 能过；upgrade 先按逗号
    切段、再要求每段都含等号，于是同一个 --include 在 plan 通过、在 upgrade 报"需为
    KEY=VAL 形式" —— 用户拿 plan 试通再跑 upgrade，会在最后一步才被拦下。

    这里保留**文档形式**：逗号后的裸值是**上一个键**的值续写；含等号的段则开启新键。
    同时补上两处更严的校验：未知键、以及空值（vendor= 会让下游算出空集合，语义介于
    "不过滤"与"全不匹配"之间，必须当场拒掉）。
    """
    parsed: list[str] = []
    for raw in items:
        current: str | None = None
        for chunk in str(raw).split(","):
            item = chunk.strip()
            if not item:
                continue
            if "=" in item:
                key, _, value = item.partition("=")
                key = key.strip().lower()
                if key not in SCOPE_KEYS:
                    allowed = ", ".join(sorted(SCOPE_KEYS))
                    raise click.UsageError(f"{flag} 不支持的键 {key!r}；可用：{allowed}")
                if not value.strip():
                    raise click.UsageError(f"{flag} 的 {key} 缺值：{item!r}")
                current = key
                parsed.append(f"{key}={value.strip()}")
                continue
            if current is None:
                raise click.UsageError(f"{flag} 需为 KEY=VAL 形式：{item!r}")
            parsed.append(f"{current}={item}")
    return tuple(parsed)


def load_selected_hosts(host_file: Path | None, hosts: tuple[str, ...]) -> list[str]:
    """合并 --hosts 与 --host-file（二者互斥）。

    实现**只有这一份**（P1-13）：plan / upgrade / scan 曾各写一份，scan 那份还多一个从不
    使用的 inventory 形参（函数体内 del 掉），签名不同却谁也没用上。

    空行与 # 注释被忽略：子集清单是人工维护的交接物，容忍注释比要求"干净文件"实用。
    """
    selected = [item.strip() for chunk in hosts for item in chunk.split(",") if item.strip()]
    if host_file is not None:
        path = Path(host_file)
        if not path.is_file():
            msg = f"--host-file 不存在：{path}"
            raise click.UsageError(msg)
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if line:
                selected.append(line)
    return selected


__all__ += [
    "FORCE_CODE",
    "firmware_repo_option",
    "format_option",
    "host_file_option",
    "hosts_option",
    "inventory_option",
    "include_option",
    "exclude_option",
    "settings_option",
    "emit",
    "SCOPE_KEYS",
    "load_selected_hosts",
    "parse_scope",
]
