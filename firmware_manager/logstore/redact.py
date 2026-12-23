"""凭据脱敏（PRD §19.1 安全约束）——硬约束 12。

**集中化要求（§19.1 R41 相关）**：脱敏必须在 ``Remote Executor`` 的**唯一出口** :func:`redact`
中实现，所有 ``stdout`` / ``stderr`` / 命令文本落地前统一过一遍；禁止各调用点自行处理
（分散脱敏必然漏点）。规则以配置化列表维护，可被 ``config/settings.yaml`` 追加。

密码、私钥、sudo / BMC 凭据一律不得写入任何日志（§5 / §7 / §19）。
CI 门禁（§28）：注入假凭据跑完一轮仿真 Job 后对全量产物全文搜索，**0 命中**方可通过。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

__all__ = ["DEFAULT_REDACT_RULES", "MASK", "RedactRule", "redact"]

MASK: Final[str] = "***REDACTED***"


@dataclass(frozen=True, slots=True)
class RedactRule:
    """一条脱敏规则：``pattern`` 中组 ``keep`` 保留，其余命中部分替换为 :data:`MASK`。"""

    name: str
    pattern: re.Pattern[str]

    def apply(self, text: str) -> str:
        def _sub(match: re.Match[str]) -> str:
            parts = [match.groupdict().get("keep") or "", MASK]
            if match.groupdict().get("tail"):
                parts.append(match.group("tail"))
            return "".join(parts)

        return self.pattern.sub(_sub, text)


def _rule(
    name: str, pattern: str, *, ignore_case: bool = True, anchored: bool = False
) -> RedactRule:
    """构造规则；**短选项类**（``-a`` / ``-P``）必须关掉大小写折叠。

    ``ignore_case`` 对关键字型规则（``password`` / ``token``…）是对的，但对
    "一个字母的短选项"是错的：大小写折叠后 ``-P`` 会去匹配 ``-pc`` / ``-PC``，
    而主机名 ``GERRY-PC`` 里正好有 ``-PC`` —— 它后面仍是同一个 token，于是被整个
    当成密码打码，锁元数据因此变成非法 JSON（见 :func:`redact` 的说明）。
    """
    flags = re.IGNORECASE if ignore_case else 0
    return RedactRule(name=name, pattern=re.compile(pattern, flags))


#: 短选项（凭据跟在选项字母后）的匹配边界：前一个字符必须是空白或串首，
#: 否则 ``...-a1`` / ``...-PC`` 这类**后缀**会被误读成选项。
#:
#: **这是一次有意的覆盖面收窄，不是无损修复。** 收紧前这些规则只要求
#: "``-a`` / ``-P`` 后紧跟一个 token"，于是主机名 ``GERRY-PC`` 里的 ``-PC``
#: 也算凭据（见 :func:`redact` 的说明）。收紧的代价是**与前面的词粘连**的
#: 选项写法不再被识别，例如 ``env FOO=1-P secret``。真实命令行里选项前
#: 总有空白（``... -P <pwd>``），故这个代价可接受；若以后发现漏网形态，
#: 应当**扩规则**（如把 ``_OPT_PREFIX`` 放宽为 ``[\s=]``）而不是退回无锚点写法 ——
#: 后者已被证明会破坏非凭据数据。
_OPT_PREFIX = r"(?:(?<=\s)|\A)"


#: 默认规则集：覆盖 CLI 参数、厂商工具参数、HTTP 头、私钥块、URL userinfo、键值对六类形态。
DEFAULT_REDACT_RULES: Final[tuple[RedactRule, ...]] = (
    _rule(
        "cli_long_password",
        r"(?P<keep>--(?:password|passwd|pass|pwd|token|secret))(?:=|\s+)(?P<secret>\S+)",
    ),
    # 注：不对 `-u/-U`（用户名）做脱敏——会破坏命令审计文本的可复现性；用户名本身不是凭据。
    # storcli 凭据形如 `-a0<密码>`：`-a` 后紧跟一位**数字**（控制器序号），密码从第二位起。
    # 字符集必须窄：曾写成 `-a[A-Za-z]`，等于让任何 `-a` 后接的 token 都算凭据。
    _rule(
        "storcli_auth",
        rf"(?P<keep>{_OPT_PREFIX}-a\d)(?P<secret>[A-Za-z0-9]{{4,}})",
        ignore_case=False,
    ),
    # ipmitool 的 `-P <密码>`：短选项必须大小写敏感（见 :func:`_rule`），
    # 否则 ``GERRY-PC`` 会被 `-P\s*` 命中并整串打码。
    _rule(
        "ipmitool_password",
        rf"(?P<keep>{_OPT_PREFIX}-P\s*)(?P<secret>\S+)",
        ignore_case=False,
    ),
    _rule("sshpass", r"(?P<keep>sshpass\s+-p\s*)(?P<secret>\S+)"),
    _rule(
        "key_value",
        r"(?P<keep>(?:password|passwd|pwd|secret|token|api[_-]?key|credential)\s*[:=]\s*)(?P<secret>\S+)",
    ),
    _rule(
        "http_authorization", r"(?P<keep>authorization(?:\s+header)?\s*[:=]\s*)(?P<secret>[^\r\n]+)"
    ),
    _rule(
        "url_userinfo",
        r"(?P<keep>[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)(?P<secret>[^@\s]+)(?P<tail>@)",
    ),
    _rule(
        "private_key_block",
        r"(?P<secret>-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----)",
    ),
    _rule("bmc_env_value", r"(?P<keep>BMC_[A-Z0-9_]*\s*=\s*)(?P<secret>\S+)"),
)


def redact(
    text: str, *, extra_secrets: Iterable[str] = (), rules: Iterable[RedactRule] | None = None
) -> str:
    """统一脱敏出口。

    :param text: 任意待落地文本（命令、stdout、stderr、报告字段）。
    :param extra_secrets: 运行期已知的高危明文（如从环境变量取到的 BMC 口令、Inventory 中的密码），
        以**字面量**方式整体替换 —— 正则覆盖不到的形态由此兜住。
    :param rules: 覆盖默认规则集（仅测试与特殊场景使用）。

    **本函数是破坏性的，凡"读了还要再解析"的文本一律不得经过它。**
    它按正则无差别改写任意字符串，改写后的产物只可用于展示与归档。
    历史事故：``TaskRunner`` 曾把锁元数据先过 ``redact`` 再 ``printf`` 到目标机，
    主机名 ``GERRY-PC`` 被 storcli 规则打码成 ``P***REDACTED***``，JSON 因此损坏，
    设备锁永远读不出持有者 —— 症状是首次升级即 ``BLOCKED(LOCK_HELD)``。
    需要脱敏地"读回并解析"时，让数据**先解析、后脱敏**（见 ``TaskRunner._read_lock_meta``）。
    """
    if not text:
        return text

    output = text
    for rule in rules or DEFAULT_REDACT_RULES:
        output = rule.apply(output)

    for secret in extra_secrets:
        literal = str(secret)
        # 过短的字面量不做整体替换，避免把正常文本刷成掩码（例如 "root"、"22"）。
        if len(literal) >= 4 and literal in output:
            output = output.replace(literal, MASK)
    return output
