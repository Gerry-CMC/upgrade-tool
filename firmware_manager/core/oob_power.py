"""主控侧带外断电冷启动 —— 平台的**唯一**一条带外写操作（PRD §14 / 决策 D3 修订）。

背景（用户 2026-10-14 口径）：声明 power_cycle_required 的卡只有掉电冷启动才重载
固件，而**被控机不保证装了 ipmitool**。于是把下发点从被控机取到**主控机**；
被控机本地 KCS（HOST_POWER_CYCLE_COMMAND）退为**兜底**，它仍然不需要 BMC 口令。

两条传输（2026-10-16 修订，用户批准）—— 发的都是**同一条** IPMI 命令：

1. **pyghmi**（默认）：纯 Python 库，主控机没装 ipmitool 也能下发（现场主控是
   Windows，ipmitool 没有官方构建）。口令只在进程内存里，**连临时文件都不落**。
2. **ipmitool -I lanplus**（兜底）：pyghmi 不可导入（老部署 / 装坏了）时原样退回。

边界（必须是全仓唯一的带外写入口）：

* 只允许 chassis power cycle 这一条写命令；只读仍只有 chassis power status
  （白名单在 transport/liveness.py）。任何新增都必须先改 PRD 决策表 D3。
* 两条传输发的是同一个请求：IPMI Chassis Control 的 Power Cycle 字节
  （netfn 0x00 / cmd 0x02 / data 0x02），与 ipmitool ``chassis power cycle`` 逐字节
  一致 —— 换传输不换命令，带外写的边界没有放宽。
* 口令绝不进 argv（ipmitool 走 ``-f`` 临时文件，任何返回路径都删）、也绝不进 reason
  （reason 会进日志 / 事件流 / 界面，§19.1）。
* 本模块不做重试、不改状态机、不判断"要不要重启" —— 那是 Core 的职责，
  这里只回答"这条命令在**主控机**上起没起来、成没成"。
"""

from __future__ import annotations

import contextlib
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from ..local_process import run_local

__all__ = [
    "DEFAULT_OOB_TIMEOUT_SECONDS",
    "IPMITOOL_BINARY",
    "OOB_POWER_CYCLE_SUBCOMMAND",
    "OOB_POWER_STATUS_SUBCOMMAND",
    "OobPowerResult",
    "PYGHMI_CHASSIS_STATUS_REQUEST",
    "PYGHMI_POWER_CYCLE_REQUEST",
    "build_power_cycle_argv",
    "build_power_status_argv",
    "issue_power_cycle",
    "probe_power_state",
]

#: 兜底传输使用的可执行名。
IPMITOOL_BINARY: Final[str] = "ipmitool"
#: 唯一允许的带外写子命令（顺序固定，便于快照测试）。
OOB_POWER_CYCLE_SUBCOMMAND: Final[tuple[str, ...]] = ("chassis", "power", "cycle")
#: 唯一的带外写请求：IPMI Chassis Control 的 ``(netfn, command, data)``。
#: 数据字节 ``0x02`` = Power Cycle，与 ipmitool ``chassis power cycle`` 是同一条命令
#: （IPMI v2.0 §28.3 表 28-3）。写成常量是为了可快照断言：**只有这一个写请求**。
PYGHMI_POWER_CYCLE_REQUEST: Final[tuple[int, int, tuple[int, ...]]] = (0x00, 0x02, (0x02,))
#: 唯一的带外**只读**请求：Get Chassis Status（netfn 0x00 / cmd 0x01，无数据）。
#: 与 transport/liveness.py 的 ipmitool 电源态查询是同一条命令，用于**建链探活**
#: 与电源态读取 —— 只读，不改变任何状态（§14 决策 D3 的只读白名单无需放宽）。
PYGHMI_CHASSIS_STATUS_REQUEST: Final[tuple[int, int, tuple[int, ...]]] = (0x00, 0x01, ())
#: 只读电源态子命令（顺序固定，便于快照断言）。
OOB_POWER_STATUS_SUBCOMMAND: Final[tuple[str, ...]] = ("chassis", "power", "status")
#: 主控侧带外命令超时（秒）。建链较慢，但不能太久：它占的是
#: timeout.reboot_timeout 的预算，拖长了会把"等主机回环"的时间吃掉。
DEFAULT_OOB_TIMEOUT_SECONDS: Final[float] = 30.0


@dataclass(frozen=True, slots=True)
class OobPowerResult:
    """一次带外下发的结论（**不含口令**，可直接进日志/事件流）。"""

    #: 是否真的在**主控机**上下发了命令。False = 带外通道不可用，调用方应回退 KCS。
    attempted: bool
    #: 命令是否成功提交（退出码 0 / BMC 返回无 error）。
    ok: bool
    #: 失败之后**能否安全重发**（唯一判据，2026-10-19 新增）。默认 True。
    #:
    #: False = 写请求**可能已经生效**（已发出但回包丢失 / 会话被掉电掐断），重发可能
    #: 把一次冷启动做成**两次掉电** —— 调用方必须改走只读真相确认，绝不能再发一条。
    #: True = 请求确定没有生效（从未上路 / 被 BMC 明确拒绝 / ipmitool 报错未接受），
    #: 重发安全。只读探测没有副作用，恒为 True。策略归 Core，本模块只如实标注。
    resend_safe: bool = True
    #: 只读读取到的电源态（仅 probe_power_state 填；写命令恒为 None）。
    power_state: str | None = None
    #: 人话原因；无论成败都写清，现场据此决定下一步。
    reason: str = ""


def build_power_cycle_argv(*, bmc_address: str, username: str, password_file: str) -> list[str]:
    """拼出带外断电命令行（口令**只**以文件形式出现）。

    单独成一个纯函数是为了可快照断言：这条命令的形状受决策 D3 管控，
    不允许在别处再拼一次（否则"白名单只放行一条命令"就没有守卫价值）。
    它是**兜底传输**用到的形状；默认传输（pyghmi）见 PYGHMI_POWER_CYCLE_REQUEST。
    """
    return [
        IPMITOOL_BINARY,
        "-I",
        "lanplus",
        "-H",
        bmc_address,
        "-U",
        username,
        "-f",
        password_file,
        *OOB_POWER_CYCLE_SUBCOMMAND,
    ]


def build_power_status_argv(*, bmc_address: str, username: str, password_file: str) -> list[str]:
    """拼出带外**只读**电源态查询行（口令**只**以文件形式出现）。

    与 build_power_cycle_argv 同一形状，只把最后三个参数换成
    chassis power status —— 只读白名单（transport/liveness.py）放行的
    就是这一条。单独成函数，是为了让"只读查询"也只有一处拼写，
    不被别处再拼一条"看起来差不多"的命令。
    """
    return [
        IPMITOOL_BINARY,
        "-I",
        "lanplus",
        "-H",
        bmc_address,
        "-U",
        username,
        "-f",
        password_file,
        *OOB_POWER_STATUS_SUBCOMMAND,
    ]


def _purge_leaked_pyghmi_session(*, bmc_address: str, username: str, password: str) -> None:
    """清掉 pyghmi 在同一进程内**泄漏**的 initting_sessions 条目（上游缺陷的兜底）。

    现象（2026-10-19 本机复现）：同一个进程内**第二次**连同一台 BMC，pyghmi 会抛
    TypeError: '<' not supported between instances of 'float' and 'NoneType'
    （session.py 的 raw_command 里 _monotonic_time() < self.logoutexpiry，
    而 logoutexpiry 为 None）—— 一次正常的带外下发会被判成"对端无回应"，日志上看
    与"BMC 网络不通"完全一样，极难归因。

    根因在 pyghmi：Session.__new__ 用**字符串** (bmc, userid, password, port, kg)
    写 initting_sessions，而 _transmit / _mark_broken 用 self.userid /
    self.password（已在 __init__ 里 encode 成 bytes）去删 —— 键型不一致，
    删除永远 KeyError 且被吞，条目永久残留；下一次 __new__ 命中残留条目，
    直接返回那个**已登出**的会话对象（broken=True / logged=0 / logoutexpiry=None）
    并因已 initialized 跳过 __init__。库代码不归本仓改，也不能要求用户升依赖，
    所以每次建链前先清掉这个键：保证拿到的一定是**新会话**。

    只 pop 本进程、本凭据这一条；任何异常都吞掉 —— 清理辅助函数绝不能把带外下发本身带崩。
    """
    try:
        from pyghmi.ipmi.private import session as pyghmi_session
    except Exception:
        return
    store = getattr(getattr(pyghmi_session, "Session", None), "initting_sessions", None)
    if not isinstance(store, dict):
        return
    with contextlib.suppress(Exception):
        # port/kg 用 Command.__init__ 的默认值：那条泄漏键就是这么拼的。
        store.pop((bmc_address, username, password, 623, None), None)


def _load_pyghmi_command() -> tuple[type | None, str]:
    """惰性导入 pyghmi 的 ``Command``，返回 ``(类, 不可用原因)``。

    惰性 + 不抛：带外是可降级通道，缺库既不能让平台起不来，也不能被说成"BMC 不可达"
    （现场是照着 reason 决定下一步的）。单独成函数是为了让测试能注入假实现。
    """
    try:
        from pyghmi.ipmi.command import Command
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return Command, ""


def _describe_exception(exc: BaseException) -> str:
    """把库异常翻成人话：``IpmiException(None)``（对端无回应）不能给现场一个空原因。"""
    detail = "；".join(str(arg) for arg in exc.args if arg) or "对端无回应（建链失败 / 网络不通）"
    return f"带外下发失败（{type(exc).__name__}）：{detail[:200]}"


def _scrub_password(reason: str, password: str) -> str:
    """口令绝不出现在 reason 里 —— reason 会进日志/事件流/界面（§19.1）。"""
    if not password:
        return reason
    return reason.replace(password, "***")


def _power_cycle_via_pyghmi(
    *, command_type: Any, bmc_address: str, username: str, password: str, timeout: float
) -> OobPowerResult:
    """默认传输：pyghmi 发那条唯一的写请求；不落口令文件、不起子进程。"""
    netfn, command, data = PYGHMI_POWER_CYCLE_REQUEST
    session: Any = None
    #: 会话是否**建起来了**。建链失败（IpmiException 对端无回应）时写请求根本没上路，
    #: resend_safe=True 可安全重发；建链成功后才可能"已发出但回包丢失"，那时
    #: resend_safe=False（重试策略归 Core，见 runner._try_oob_power_cycle）。
    established = False
    try:
        _purge_leaked_pyghmi_session(bmc_address=bmc_address, username=username, password=password)
        # keepalive=False：只发一条命令就登出，不需要 pyghmi 的保活线程。
        session = command_type(bmc=bmc_address, userid=username, password=password, keepalive=False)
        established = True
        response = session.raw_command(
            netfn=netfn, command=command, data=list(data), timeout=timeout
        )
        if isinstance(response, dict) and response.get("error"):
            # BMC 明确回了一个错误：请求到了但**没有执行**，重发安全。
            return OobPowerResult(
                attempted=True, ok=False, reason=f"带外下发失败：{response['error']}"
            )
        return OobPowerResult(
            attempted=True, ok=True, reason="已由主控带外下发 power cycle（pyghmi）"
        )
    except Exception as exc:
        return OobPowerResult(
            attempted=True,
            ok=False,
            # 建链成功之后才可能"已发出但回包丢失"：此时不许重发，改走只读真相确认。
            resend_safe=not established,
            reason=_scrub_password(_describe_exception(exc), password),
        )
    finally:
        if session is not None:
            # 不登出会留下 pyghmi 的保活会话（长跑的 GUI 里会攒起来）。
            with contextlib.suppress(Exception):
                session.ipmi_session.logout()


def _power_cycle_via_ipmitool(
    *,
    bmc_address: str,
    username: str,
    password: str,
    timeout: float,
    pyghmi_unavailable: str,
) -> OobPowerResult:
    """兜底传输：主控机上的 ``ipmitool -I lanplus``（2026-10-14 的原始实现，保留）。"""
    try:
        handle = tempfile.NamedTemporaryFile(  # noqa: SIM115
            "w", encoding="utf-8", delete=False
        )
    except OSError as exc:
        return OobPowerResult(attempted=False, ok=False, reason=f"无法创建口令临时文件：{exc}")

    try:
        handle.write(password)
        handle.close()
        argv = build_power_cycle_argv(
            bmc_address=bmc_address, username=username, password_file=handle.name
        )
        try:
            completed = run_local(argv, timeout=timeout, text=True)
        except FileNotFoundError:
            # 主控机没装 ipmitool，pyghmi 也不可用：**不算尝试过**，干净地回退 KCS。
            return OobPowerResult(
                attempted=False,
                ok=False,
                reason=f"主控机未安装 ipmitool，pyghmi 也不可用（{pyghmi_unavailable}）",
            )
        except subprocess.SubprocessError as exc:
            # 超时：请求可能已经上路、只是回包丢了 —— 不许盲目重发。
            return OobPowerResult(
                attempted=True, ok=False, resend_safe=False, reason=f"带外命令超时/失败：{exc}"
            )
        except OSError as exc:
            return OobPowerResult(attempted=False, ok=False, reason=f"带外命令无法启动：{exc}")

        if completed.returncode == 0:
            return OobPowerResult(attempted=True, ok=True, reason="已由主控带外下发 power cycle")
        lines = [
            line
            for line in (completed.stderr or completed.stdout or "").splitlines()
            if line.strip()
        ]
        tail = lines[-1].strip()[:200] if lines else f"退出码 {completed.returncode}"
        # ipmitool 非 0 退出 = 请求**没有被接受**（lanplus 建链失败 / 命令被拒），
        # 因此重发安全；只有超时那一路才判"可能已生效"。
        return OobPowerResult(attempted=True, ok=False, reason=f"带外下发失败：{tail}")
    finally:
        with contextlib.suppress(OSError):
            Path(handle.name).unlink()


def issue_power_cycle(
    *,
    bmc_address: str | None,
    username: str | None,
    password: str | None,
    timeout: float = DEFAULT_OOB_TIMEOUT_SECONDS,
) -> OobPowerResult:
    """在**主控机**上下发一次带外 chassis power cycle。

    **不抛裸异常**：pyghmi 不可用、BMC 不可达、认证失败、ipmitool 缺失都如实落进
    reason，让 TaskRunner 能把"带外不行"与"被控机 KCS 也不行"两个原因一起告诉现场，
    而不是只留一句猜不到原因的"重启失败"。

    传输顺序：**pyghmi 优先**（纯 Python，主控机没 ipmitool 也能下发），
    pyghmi 不可导入时退回 ipmitool。两者发的是同一条 IPMI 命令。
    """
    if not bmc_address:
        return OobPowerResult(attempted=False, ok=False, reason="未配置 BMC 地址")
    if not username or not password:
        return OobPowerResult(attempted=False, ok=False, reason="BMC 用户名或口令缺失")

    command_type, pyghmi_unavailable = _load_pyghmi_command()
    if command_type is not None:
        return _power_cycle_via_pyghmi(
            command_type=command_type,
            bmc_address=bmc_address,
            username=username,
            password=password,
            timeout=timeout,
        )
    return _power_cycle_via_ipmitool(
        bmc_address=bmc_address,
        username=username,
        password=password,
        timeout=timeout,
        pyghmi_unavailable=pyghmi_unavailable,
    )


def _power_state_from_response(response: Any) -> str | None:
    """从 Get Chassis Status 回包取电源态：data[0] 的 bit0（1=on，与 pyghmi 同口径）。"""
    try:
        raw = response["data"][0]
    except Exception:
        return None
    if isinstance(raw, bytes):
        raw = raw[0] if raw else 0
    try:
        return "on" if (raw & 1) else "off"
    except TypeError:
        return None


def probe_power_state(
    *,
    bmc_address: str | None,
    username: str | None,
    password: str | None,
    timeout: float = DEFAULT_OOB_TIMEOUT_SECONDS,
) -> OobPowerResult:
    """在**主控机**上**只读**读取 BMC 电源态（Get Chassis Status）。

    它把带外通道的"能不能用"变成一个可判定的事实，用于两处，都不触碰写边界：

    * **预检**（2026-10-19 A 项）：需要断电冷启动的设备，如果带外读不通、被控机
      又没有本地 KCS，那么这一条冷启动**注定下发不出去** —— 必须在**刷写前**
      硬阻断，而不是刷完卡才发现激活不了（JOB-20261019T075812 的现场）。
    * **发送后真相确认**（B 项）：带外写已上路但没收到确认时，用只读回读判断
      "到底有没有掉电"，避免盲重发导致**连做两次冷启动**（§14 决策 D3）。

    传输顺序与 issue_power_cycle 完全一致（pyghmi 优先，退 ipmitool），发的却只是
    只读查询 —— 决策 D3 的写边界没有放宽。

    **不抛裸异常**。ok=True 表示**拿到了电源态**（power_state 为 "on" / "off" /
    None）。resend_safe 恒为 True —— 只读探测没有副作用，重试永远安全。
    """
    if not bmc_address:
        return OobPowerResult(attempted=False, ok=False, reason="未配置 BMC 地址")
    if not username or not password:
        return OobPowerResult(attempted=False, ok=False, reason="BMC 用户名或口令缺失")

    command_type, pyghmi_unavailable = _load_pyghmi_command()
    if command_type is None:
        return _probe_power_state_via_ipmitool(
            bmc_address=bmc_address,
            username=username,
            password=password,
            timeout=timeout,
            pyghmi_unavailable=pyghmi_unavailable,
        )

    netfn, command, data = PYGHMI_CHASSIS_STATUS_REQUEST
    session: Any = None
    try:
        _purge_leaked_pyghmi_session(bmc_address=bmc_address, username=username, password=password)
        session = command_type(bmc=bmc_address, userid=username, password=password, keepalive=False)
        response = session.raw_command(
            netfn=netfn, command=command, data=list(data), timeout=timeout
        )
        if isinstance(response, dict) and response.get("error"):
            return OobPowerResult(
                attempted=True, ok=False, reason=f"带外只读失败：{response['error']}"
            )
        state = _power_state_from_response(response)
        return OobPowerResult(
            attempted=True,
            ok=True,
            power_state=state,
            reason=f"带外通道可用（电源态：{state or '未知'}）",
        )
    except Exception as exc:
        return OobPowerResult(
            attempted=True,
            ok=False,
            reason=_scrub_password(_describe_exception(exc), password),
        )
    finally:
        if session is not None:
            with contextlib.suppress(Exception):
                session.ipmi_session.logout()


def _probe_power_state_via_ipmitool(
    *,
    bmc_address: str,
    username: str,
    password: str,
    timeout: float,
    pyghmi_unavailable: str,
) -> OobPowerResult:
    """兜底传输：主控机 ipmitool 读电源态（只读白名单里的那一条）。"""
    try:
        handle = tempfile.NamedTemporaryFile(  # noqa: SIM115
            "w", encoding="utf-8", delete=False
        )
    except OSError as exc:
        return OobPowerResult(attempted=False, ok=False, reason=f"无法创建口令临时文件：{exc}")

    try:
        handle.write(password)
        handle.close()
        argv = build_power_status_argv(
            bmc_address=bmc_address, username=username, password_file=handle.name
        )
        try:
            completed = run_local(argv, timeout=timeout, text=True)
        except FileNotFoundError:
            return OobPowerResult(
                attempted=False,
                ok=False,
                reason=f"主控机未安装 ipmitool，pyghmi 也不可用（{pyghmi_unavailable}）",
            )
        except subprocess.SubprocessError as exc:
            return OobPowerResult(attempted=True, ok=False, reason=f"带外只读超时/失败：{exc}")
        except OSError as exc:
            return OobPowerResult(attempted=False, ok=False, reason=f"带外只读命令无法启动：{exc}")

        if completed.returncode == 0:
            text = (completed.stdout or "").lower()
            state = "on" if "is on" in text else ("off" if "is off" in text else None)
            return OobPowerResult(
                attempted=True,
                ok=True,
                power_state=state,
                reason=f"带外通道可用（电源态：{state or '未知'}）",
            )
        lines = [
            line
            for line in (completed.stderr or completed.stdout or "").splitlines()
            if line.strip()
        ]
        tail = lines[-1].strip()[:200] if lines else f"退出码 {completed.returncode}"
        return OobPowerResult(attempted=True, ok=False, reason=f"带外只读失败：{tail}")
    finally:
        with contextlib.suppress(OSError):
            Path(handle.name).unlink()
