"""``RemoteExecutor`` —— 提交-轮询长时命令执行模型（PRD §15.3）+ **脱敏唯一出口**。

厂商固件刷写常持续数分钟。若采用"阻塞读 stdout + 等返回码"，SSH 空闲超时、NAT 会话老化、
跳板机断连都会切断会话，**直接制造"命令已发、结果未知"场景**。治本是改执行模型：

1. **提交**：``nohup <cmd> > <log> 2>&1 &`` 并以 ``wait`` 包裹脚本把退出码写入 ``<task_id>.rc``；
   提交命令本身瞬时返回（靠 :meth:`RemoteExecutor.run_detached` 的**哨兵收手**，
   见 :data:`SUBMIT_SENTINEL` —— 光有 ``nohup`` 不够，等 stdout EOF 会一直等到命令跑完）；
   路径限定白名单目录，参数一律 ``shlex.quote``；
2. **轮询**：按 ``poll_interval``（默认 5s）用**新的短命令请求**读 ``.rc`` 与增量日志；
3. **心跳**：SSH ``keepalive_interval``（默认 15s）；
4. **超时**：到点按"结果未知"处理 —— 先做**设备侧真相确认**（重 Discovery 读版本 +
   ``probe_pci_presence``），再决定 ``ABORTED`` / ``UPGRADE_FAILED``；
   **禁止仅凭超时判失败后立刻重刷**；
5. **落盘**：远端日志与 rc 文件在任务结束时 SFTP 回收到主控 ``logs/``。

本模型同时规避"阻塞读满 Paramiko channel buffer 导致远端子进程写阻塞"的经典挂死。
"""

from __future__ import annotations

import contextlib
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..config import Settings
from ..constants import REMOTE_LOG_SUFFIX, REMOTE_RC_SUFFIX, ErrorCode
from ..core.models.base import FrozenSchemaModel
from ..core.models.remote_event import RemoteRecord, RemoteRecordKind
from ..logstore.redact import redact
from .ssh import SSHManager, classify_ssh_failure

__all__ = ["CommandResult", "PendingCommand", "RemoteExecutor"]

#: nohup 包裹命令的**回执哨兵**：读到它即认为"后台任务已经起好、可以收手"。
#:
#: 为什么不能像 :meth:`RemoteExecutor.run` 那样等 stdout EOF：nohup 起的后台进程会让
#: SSH 会话一直开着，EOF 要等到**后台命令本身结束**才出现（阻塞在 sshd 的会话回收，
#: 不在 fd 继承 —— 本机对 srv-003 实测：内层 ``sleep 15`` 让提交也等满 15.22s，
#: ``setsid`` + ``</dev/null`` 都救不了）。
#:
#: 刷写动辄几分钟，这个等待会把 ``SUBMIT`` 记录推迟**整个刷写时长** ——
#: 现场症状（JOB-20260930T004821 的 TASK-001）：状态 ``00:51:22.614`` 就翻到
#: ``UPGRADING``（界面「刷写中」），而第一条 ``upgrade`` 阶段的远端记录要到
#: ``00:54:02.398`` 才出现，中间 2 分 40 秒里 ``upgrade.log`` 根本不存在、
#: 「命令与输出 / 日志」一直停在 ``PRE_FLASH``（「刷写前校验」）——
#: 用户看到的就是"任务执行状态与命令/日志对不上"。顺带被它废掉的还有
#: :meth:`RemoteExecutor._stream_new_output`（轮询循环根本没机会跑，过程输出流不出来）。
SUBMIT_SENTINEL = "submitted"

#: 读到哨兵后、关闭通道前留给 ``nohup`` 完成 exec 的时间。
#:
#: ``channel.close()`` 会让 sshd 给远端会话发 SIGHUP，包裹命令里的 ``nohup`` 正是
#: 为此存在（已实测：收手后后台任务照常跑完并写出 ``.rc``）；这 0.3s 只是防
#: "信号早于 nohup 装好处理器"那点竞态的保险。
_DETACH_GRACE_SECONDS = 0.3


class CommandResult(FrozenSchemaModel):
    """一次远程命令的结果（所有文本字段均已过 :func:`redact`）。"""

    command: str
    return_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    elapsed_seconds: float | None = None
    error_code: ErrorCode | None = None
    #: 远端 stdout 的**未脱敏**原文，取值与 ``stdout`` 一一对应。
    #: 只给"解析完再脱敏"的极少数内部调用点用（典型：设备锁 ``owner.meta``，
    #: 脱敏正则会改写 JSON 从而破坏解析，见 ``TaskRunner._read_lock_meta``）。
    #: 其余一律走 ``stdout``，保证 :meth:`RemoteExecutor.run` 仍是脱敏唯一出口。
    raw_stdout: str | None = None

    @property
    def ok(self) -> bool:
        return not self.timed_out and self.return_code == 0

    @property
    def is_success(self) -> bool:
        """与 :class:`~firmware_manager.core.models.adapter_result.AdapterResult.is_success`
        同名的语义一致判断。

        **为什么需要它**：Adapter 里写的都是 ``if not result.is_success``，而那个
        ``result`` 来自 :meth:`RemoteExecutor.run`，是 **CommandResult** 而不是
        AdapterResult。CommandResult 原先只暴露 ``ok``，于是真机第一次 ``detect()``
        就抛 ``AttributeError`` —— 整条发现链路根本跑不到解析那一步。
        两个结果类型共用同一个成功判定名，才不会让"换了个返回类型就炸"。
        """
        return self.ok


@dataclass(frozen=True, slots=True)
class PendingCommand:
    """已提交、待轮询的命令句柄。"""

    job_id: str
    task_id: str
    log_path: str
    rc_path: str
    submitted_command: str  # 脱敏后


class RemoteExecutor:
    def __init__(
        self,
        ssh: SSHManager,
        settings: Settings,
        *,
        on_command: Callable[[RemoteRecord], None] | None = None,
    ) -> None:
        """``on_command`` 是**旁路观察点**（可选）。

        它在命令执行完成处被调用一次，携带"下发了什么、退出码多少、输出是什么"的
        已脱敏记录。传输层仍然只负责执行 —— 记录给谁、要不要落盘，全由调用方决定，
        因此默认不传时行为与从前逐字一致（CLI 的发现/传送路径不受影响）。

        回调抛异常**不得**影响命令执行：观察点坏掉不能让刷写失败。
        """
        self._ssh = ssh
        self._settings = settings
        self._on_command = on_command
        # 命令锁来自**连接**（不是本实例）：同一条 SSH 上可能挂多个 executor
        # （发现引擎的 shared_executor 与设备锁续租线程就是两个），只有按连接串行
        # 才能保证 paramiko channel 不被两个线程同时写。
        self._command_lock = ssh.command_lock

    def _record(self, record: RemoteRecord) -> None:
        if self._on_command is None:
            return
        with contextlib.suppress(Exception):  # 见 __init__：观察点不得反噬执行
            self._on_command(record)

    def _new_record(
        self,
        command: str,
        *,
        kind: RemoteRecordKind,
        return_code: int | None = None,
        timed_out: bool = False,
        elapsed: float = 0.0,
        output: str | None = None,
        error: str | None = None,
        meta: dict[str, object] | None = None,
    ) -> RemoteRecord:
        """组装一条观察记录（``stage`` / ``host_id`` / ``device_id`` 由调用方回填）。

        传输层不认识"设备"与"阶段"—— 这两个概念属 Core。Adapter 在拿到记录后按
        :class:`AdapterContext` 补齐（见 :meth:`~firmware_manager.adapters.base.DeviceAdapter._note_remote`），
        因此这条记录在到达展示层时已经是可归类的。
        """
        return RemoteRecord(
            at=datetime.now(timezone.utc).isoformat(),
            kind=kind,
            command=redact(command),
            return_code=return_code,
            timed_out=timed_out,
            elapsed_seconds=elapsed,
            output=redact(output) if output is not None else None,
            error=redact(error) if error else None,
            meta=dict(meta or {}),
        )

    # ---- 短命令 ----
    def run(
        self, command: str, *, timeout: int | None = None, record: bool = True
    ) -> CommandResult:
        """执行瞬时命令（``lspci`` / ``sha256sum`` / 读 rc 文件）。输出必经 :func:`redact`。

        ``record=False`` 关闭观察点上报：nohup 包裹、读 ``.rc``、增量 ``tail`` 这些
        **内部记账命令**若各记一条，日志页会在一次刷写里被 ``if [ -f … ]`` /
        ``tail -n …`` 刷屏、把真正的操作淹没。它们照常执行、照常脱敏，只是不冒充成
        "一次对设备的操作" —— 过程可见性改由 ``SUBMIT``/``TAIL``/``POLL`` 三类记录承载
        （见 :meth:`poll_until_done`）。
        """
        effective = timeout if timeout is not None else self._settings.timeout.command_timeout
        started = time.monotonic()
        channel = None
        self._command_lock.acquire()
        try:
            client = self._ssh.client()
            _, stdout, stderr = client.exec_command(command, timeout=float(effective))
            channel = stdout.channel
            out_raw = stdout.read().decode("utf-8", errors="replace")
            err_raw = stderr.read().decode("utf-8", errors="replace")
            code = stdout.channel.recv_exit_status()
        except TimeoutError:
            if record:
                self._record(
                    self._new_record(
                        command,
                        kind=RemoteRecordKind.RUN,
                        timed_out=True,
                        elapsed=time.monotonic() - started,
                        output="",
                        error="命令超时",
                    )
                )
            return CommandResult(
                command=redact(command),
                timed_out=True,
                elapsed_seconds=time.monotonic() - started,
                error_code=ErrorCode.COMMAND_TIMEOUT,
            )
        except Exception as exc:
            if record:
                self._record(
                    self._new_record(
                        command,
                        kind=RemoteRecordKind.RUN,
                        elapsed=time.monotonic() - started,
                        output="",
                        error=redact(str(exc)),
                    )
                )
            return CommandResult(
                command=redact(command),
                stderr=redact(str(exc)),
                elapsed_seconds=time.monotonic() - started,
                error_code=classify_ssh_failure(exc),
            )
        finally:
            # ⚠️ 超时路径**必须**关通道：那时远端进程还在跑、EOF 永远不会来，
            # 不关的话这条 channel 会一直挂在连接上。sshd 默认 ``MaxSessions 10``，
            # 累计挂死 10 次之后 ``exec_command`` 直接阻塞 —— 而 ``poll`` / ``tail``
            # 每 5s 一次全走 :meth:`run`，长 Job 正好是最容易撞上的场景。
            # 正常路径通道已 EOF，close 是幂等的。
            if channel is not None:
                with contextlib.suppress(Exception):
                    channel.close()
            self._command_lock.release()
        if record:
            merged = _merge_streams(out_raw, err_raw)
            self._record(
                self._new_record(
                    command,
                    kind=RemoteRecordKind.RUN,
                    return_code=code,
                    elapsed=time.monotonic() - started,
                    output=merged,
                    error="" if code == 0 else _failure_reason(merged),
                )
            )
        return CommandResult(
            command=redact(command),
            return_code=code,
            stdout=redact(out_raw),
            stderr=redact(err_raw),
            elapsed_seconds=time.monotonic() - started,
            # 原文只出不进：解析型调用点（设备锁 owner.meta）拿它，展示与落盘一律用 stdout。
            raw_stdout=out_raw,
        )

    def run_detached(self, command: str, *, timeout: int | None = None) -> CommandResult:
        """下发"起后台任务"的包裹命令，**读到哨兵就收手**，不等后台任务结束。

        与 :meth:`run` 的唯一区别是"什么时候算跑完"（见 :data:`SUBMIT_SENTINEL`）：
        ``run`` 以 stdout EOF 为准，而 nohup 起的后台进程会让 SSH 会话一直开着 ——
        刷写几分钟，EOF 就晚几分钟，于是"已下发"这条记录被推迟到刷完才出现。

        返回值语义要看清：

        * ``return_code`` 是**包裹脚本自身**是否正常收尾（读到哨兵即 0），
          **不是**后台任务的退出码 —— 后台任务的退出码由 ``.rc`` 文件承载（§15.3），
          只能靠 :meth:`poll` 读；
        * ``stdout`` 只含包裹脚本的回执，不含后台任务的输出（那份在远端 ``.log`` 里，
          由 :meth:`tail` / :meth:`_stream_new_output` 增量取回）。

        收手时 ``channel.close()`` 会给远端会话发 SIGHUP，靠包裹命令里的 ``nohup``
        兜住（已实测后台任务照常跑完）；留 :data:`_DETACH_GRACE_SECONDS` 防竞态。
        """
        effective = timeout if timeout is not None else self._settings.timeout.command_timeout
        started = time.monotonic()
        channel = None
        buffer = ""
        self._command_lock.acquire()
        try:
            client = self._ssh.client()
            _, stdout, _ = client.exec_command(command, timeout=float(effective))
            channel = stdout.channel
            while time.monotonic() - started < float(effective):
                if channel.recv_ready():
                    chunk = channel.recv(65536).decode("utf-8", errors="replace")
                    if not chunk:
                        break
                    buffer += chunk
                    if SUBMIT_SENTINEL in buffer:
                        break
                    continue
                if channel.exit_status_ready():
                    break
                time.sleep(0.05)
            time.sleep(_DETACH_GRACE_SECONDS)
            return CommandResult(
                command=redact(command),
                return_code=0 if SUBMIT_SENTINEL in buffer else None,
                stdout=redact(buffer),
                elapsed_seconds=time.monotonic() - started,
            )
        except TimeoutError:
            return CommandResult(
                command=redact(command),
                timed_out=True,
                elapsed_seconds=time.monotonic() - started,
                error_code=ErrorCode.COMMAND_TIMEOUT,
            )
        except Exception as exc:
            return CommandResult(
                command=redact(command),
                stderr=redact(str(exc)),
                elapsed_seconds=time.monotonic() - started,
                error_code=classify_ssh_failure(exc),
            )
        finally:
            if channel is not None:
                with contextlib.suppress(Exception):
                    channel.close()
            self._command_lock.release()

    # ---- 长命令：提交-轮询 ----
    def submit(
        self,
        command: str,
        *,
        job_id: str,
        task_id: str,
        remote_dir: str,
        stdin: str | None = None,
    ) -> PendingCommand:
        """``nohup`` 后台提交，立即返回句柄；**禁止**在此等待刷写完成。

        生成形如::

            mkdir -p <remote_dir> && cd <remote_dir> &&
            nohup bash -lc '<cmd>; echo $? > <rc>' > <log> 2>&1 &

        退出码由**包裹脚本**写入 ``.rc``，而不是靠 SSH 返回码 —— 会话断连也不会丢结果。

        ⚠️ "立即返回"是靠 :meth:`run_detached` 的**哨兵收手**保证的，不是靠 ``nohup``
        本身：nohup 只保证进程不随会话结束而死，**不保证** SSH 通道立刻可关闭。
        """
        log_path = f"{remote_dir}/{task_id}{REMOTE_LOG_SUFFIX}"
        rc_path = f"{remote_dir}/{task_id}{REMOTE_RC_SUFFIX}"
        # 部分厂商工具（如 shcacli upgrade）刷写前会问 ``Burn firmware? (y/n):``。本命令
        # 以 nohup 后台起、SSH 通道随即回收，其 stdin 立即 EOF → 工具读不到输入就以
        # "Aborted by user" 退出（码 -221825）。配置表禁 shell 元字符，确认输入只能在此（代码层、
        # 按厂商 opt-in）用 printf 喂给 stdin。用 `( {command} )` 子 shell 包住，避免
        # ``printf | cd … && shcacli`` 被 ``|`` 优先级绑到 ``cd`` 而让 shcacli 仍读不到；
        # 管道出口码取最右（=工具自身），rc 语义不变。
        body = command if stdin is None else f"printf %s {shlex.quote(stdin)} | ({command})"
        # 先清掉上一轮的 rc，避免旧退出码被误读为本次结果（幂等重提交安全）。
        inner = f"rm -f {shlex.quote(rc_path)}; ({body}) ; echo $? > {shlex.quote(rc_path)}"
        wrapper = (
            f"mkdir -p {shlex.quote(remote_dir)} && "
            f"nohup bash -lc {shlex.quote(inner)} > {shlex.quote(log_path)} 2>&1 & "
            f"echo {SUBMIT_SENTINEL}"
        )
        # 包裹命令本身不记一条：它是"怎么起后台"的记账细节，对用户毫无意义；
        # 下发可见性由下面的 SUBMIT 记录承担。
        #
        # ⚠️ 必须走 run_detached（哨兵收手）而不是 run（等 stdout EOF）：后者会**一直等到
        # flash 结束**，SUBMIT 记录随之被推迟整个刷写时长 —— 界面表现为"状态已是刷写中，
        # 命令与输出 / 日志却仍停在刷写前校验"（见 SUBMIT_SENTINEL 的现场记录）。
        launch = self.run_detached(f"{self._ssh.privilege_prefix()} bash -c {shlex.quote(wrapper)}")
        # ⚠️ 下发的**结果必须看**：以前这里直接丢弃返回值，于是"包裹命令根本没起来"
        # （远端没打出哨兵、sudo 要密码、SSH 层异常）也会被记成 SUBMIT 成功，
        # 调用方拿着句柄去轮询 ``.rc`` —— 而 ``.rc`` 永远不会出现，
        # 于是空转满 ``command_timeout``（默认 1800s）后报 COMMAND_TIMEOUT。
        # 真因"命令没下发成功"被彻底埋掉，还白等半小时。
        if launch.error_code is not None or launch.return_code != 0:
            detail = (launch.stderr or launch.stdout or "").strip()
            if launch.timed_out or launch.error_code is ErrorCode.COMMAND_TIMEOUT:
                reason = f"下发命令超时（{self._settings.timeout.command_timeout}s）"
            elif launch.error_code is not None:
                reason = f"下发命令失败（{launch.error_code.value}）"
            else:
                reason = (
                    "远端没有回执（包裹命令没起来：可能是 sudo 需要密码、远端 shell 被拒或磁盘满）"
                )
            if detail:
                reason = f"{reason}：{redact(detail)}"
            self._record(
                self._new_record(
                    command,
                    kind=RemoteRecordKind.SUBMIT,
                    output=None,
                    error=reason,
                    meta={"remote_log": log_path, "remote_rc": rc_path, "submit_failed": True},
                )
            )
            # 抛给调用方：``_submit_and_poll`` 已有 ``except`` 把它转成
            # "…提交失败：<原因>"，用户看到的是真因，而不是半小时后的"命令超时"。
            raise RuntimeError(reason)
        pending = PendingCommand(
            job_id=job_id,
            task_id=task_id,
            log_path=log_path,
            rc_path=rc_path,
            submitted_command=redact(command),
        )
        self._record(
            self._new_record(
                command,
                kind=RemoteRecordKind.SUBMIT,
                # 提交只代表"已下发"，还没有退出码 —— 用 None 与"读到退出码"区分开。
                output=None,
                meta={"remote_log": log_path, "remote_rc": rc_path},
            )
        )
        return pending

    def poll(self, pending: PendingCommand) -> CommandResult | None:
        """读 ``.rc``；未产生退出码返回 ``None``（调用方按 ``poll_interval`` 重试）。"""
        probe = (
            f"if [ -f {shlex.quote(pending.rc_path)} ]; then "
            f"cat {shlex.quote(pending.rc_path)}; "
            f"else echo __FW_RC_MISSING__; fi"
        )
        # rc 探测是纯内部记账（record=False）：否则每个轮询周期都会往日志页
        # 灌一条 ``if [ -f … ]; then cat …; else echo __FW_RC_MISSING__; fi``。
        result = self.run(probe, timeout=30, record=False)
        if result.error_code is not None:
            return CommandResult(
                command=pending.submitted_command,
                stdout="",
                stderr=result.stderr,
                error_code=result.error_code,
            )
        text = result.stdout.strip().splitlines()
        code_text = text[-1].strip() if text else ""
        if code_text == "__FW_RC_MISSING__" or not code_text:
            return None
        try:
            code = int(code_text)
        except ValueError:
            # rc 内容被污染（磁盘满 / 并发写）：按未知处理，交给上层超时与真相确认
            return None
        tail = self.tail(pending, lines=40)
        self._record(
            self._new_record(
                pending.submitted_command,
                kind=RemoteRecordKind.POLL,
                return_code=code,
                output=tail,
                error="" if code == 0 else _failure_reason(tail),
            )
        )
        return CommandResult(
            command=pending.submitted_command,
            return_code=code,
            stdout=tail,
            stderr="" if code == 0 else tail,
        )

    def tail(self, pending: PendingCommand, *, lines: int = 40) -> str:
        """读远端日志尾部（脱敏后），供过程可视与失败归因。

        静默读取（record=False）：``tail`` 是取数手段、不是一次对设备的操作，
        它的可见性由调用方以 ``POLL``/``TAIL`` 记录统一给出，不在此重复刷屏。
        """
        result = self.run(
            f"tail -n {int(lines)} {shlex.quote(pending.log_path)}", timeout=30, record=False
        )
        return result.stdout

    def _stream_new_output(self, pending: PendingCommand, *, seen: int) -> int:
        """把远端日志第 ``seen`` 行之后的**新增内容**作为一条 ``TAIL`` 过程记录发出去。

        长命令（flash）跑几分钟，过去界面对它**说了什么**一无所知 —— 只有
        ``submit`` 的"已提交"与结束时的一条结果，中间是黑盒。这里按轮询周期增量读
        ``tail -n +<seen+1>``，只把**新出现的行**交给观察点（只读、经脱敏），让日志页
        能实时滚出厂商工具自己的进度。无新行时不发记录（免得每周期刷一条空的）。

        返回新的行数游标，供下一周期续读；游标只前进不回退，天然幂等。
        """
        probe = f"tail -n +{int(seen) + 1} {shlex.quote(pending.log_path)} 2>/dev/null || true"
        result = self.run(probe, timeout=30, record=False)
        if result.error_code is not None:
            return seen
        text = result.stdout or ""
        if not text.strip():
            return seen
        self._record(
            self._new_record(
                pending.submitted_command,
                kind=RemoteRecordKind.TAIL,
                output=text,
            )
        )
        return seen + len(text.splitlines())

    def poll_until_done(self, pending: PendingCommand, *, deadline_seconds: int) -> CommandResult:
        """轮询至出现退出码或达到 ``command_timeout``；超时 → ``timed_out=True`` + ``COMMAND_TIMEOUT``。

        每个"仍未结束"的周期里顺带流式展示远端日志的新增行（:meth:`_stream_new_output`）——
        这是刷写进行中日志页唯一能"动起来"的来源（§15.3 禁止阻塞读，只能轮询增量）。
        完成时 ``poll`` 已就地记一条 ``POLL``（退出码 + 结果尾部）；超时补记一条
        带 ``timed_out`` 的 ``POLL``，让"结果未知"也能在日志页看到最后 80 行回显。
        """
        interval = max(1, self._settings.timeout.poll_interval)
        deadline = time.monotonic() + max(0, deadline_seconds)
        seen = 0  # 已作为"过程输出"展示过的远端日志行数（增量读取游标）
        while True:
            result = self.poll(pending)
            if result is not None:
                # 完成或通道级错误：poll 已发 POLL 记录；错误仍按"结果未知"交上层做真相确认。
                return result
            # 仍未结束：把这一周期新增的远端输出滚出去。
            seen = self._stream_new_output(pending, seen=seen)
            if time.monotonic() >= deadline:
                tail = self.tail(pending, lines=80)
                self._record(
                    self._new_record(
                        pending.submitted_command,
                        kind=RemoteRecordKind.POLL,
                        timed_out=True,
                        output=tail,
                        error="命令超时",
                    )
                )
                return CommandResult(
                    command=pending.submitted_command,
                    stdout=tail,
                    stderr=tail,
                    timed_out=True,
                    error_code=ErrorCode.COMMAND_TIMEOUT,
                )
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))

    def collect(self, pending: PendingCommand, local_dir: Path) -> list[Path]:
        """回收远端日志与 rc 文件到主控 ``logs/``（审计凭证，§15.3 第 5 条）。"""
        from .sftp import SFTPManager

        local_dir = Path(local_dir)
        local_dir.mkdir(parents=True, exist_ok=True)
        sftp = SFTPManager(self._ssh, self._settings)
        collected: list[Path] = []
        for remote in (pending.log_path, pending.rc_path):
            target = local_dir / Path(remote).name
            result = sftp.download(remote, target)
            if result.is_success:
                collected.append(target)
        return collected

    # ---- 真相确认（超时 / 崩溃恢复专用，§15.2 / §15.3）----
    def truth_check_required(self, result: CommandResult) -> bool:
        """``COMMAND_TIMEOUT`` 必须先做设备侧真相确认，不得直接判失败重刷。"""
        return result.timed_out or result.error_code is ErrorCode.COMMAND_TIMEOUT

    # ---- 唯一脱敏出口（约束 12）----
    def redact(self, text: str) -> str:
        """所有 stdout / stderr / 命令文本落地前统一过这里（§19.1 脱敏集中化）。

        **禁止**各调用点自行脱敏 —— 分散脱敏必然漏点。
        """
        return redact(text)

    @staticmethod
    def quote(*parts: str) -> str:
        """``shlex.quote`` 包装：路径与参数永不裸拼（§15.3）。"""
        return " ".join(shlex.quote(part) for part in parts)


def _merge_streams(stdout: str, stderr: str) -> str:
    """把两条流合成给展示的一段文本（§19.1：展示要的是"工具到底说了什么"）。

    合并规则刻意简单：先 stdout 后 stderr，各自原样保留。厂商 CLI 的进度与报错
    经常一半走 stdout 一半走 stderr，只留一条会让人误判"没有输出"。
    """
    return "\n".join(text for text in (stdout, stderr) if text)


def _failure_reason(output: str) -> str:
    """失败输出 → **最后一句非空内容**（喂给 ``RemoteRecord.error``）。

    ``RemoteRecord.error`` 的契约是"非零退出码或超时的**原因**"（见
    ``core/models/remote_event.py``）。此前这条字段被回填成**整段输出**
    （``run`` 取 stderr/stdout、``poll`` 取 40 行日志尾部），展示层照契约把它拼在
    「⚠ 失败原因：」之后 —— 于是工具横幅 ``CLI Version = …`` 成了"失败原因"，
    真正的那句被埋在下面（2026-10-23 现场：ps3cli 2.10.0.7 刷 CPLD 失败）。

    这里只回答"工具最后说了什么"，且**保持单行**：厂商 CLI 的结论
    （``Status = Failure`` / ``Description = …``）落在末尾，而展示层是把这段直接
    接在 ``失败原因：`` 之后打印的 —— 多行会破坏那一行的形态。
    完整输出一字不少地留在 ``RemoteRecord.output`` 里（展示层整段打印，落盘
    ``stdout`` 字段也带全），所以这里收窄**不丢信息**。
    """
    for line in reversed(str(output or "").splitlines()):
        text = line.strip()
        if text:
            return text
    return ""
