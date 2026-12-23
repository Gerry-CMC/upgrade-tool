"""``SFTPManager`` —— 文件传输与远端哈希校验（PRD §18）。

**SHA256 全链路（约束 9）**：升级固件、回滚镜像、工具二进制副本三类对象一律
"本地校验 → 上传 → 远端重算校验 → flash 前再复校"，任一不符即硬阻断。

**上传目录白名单（§18 第 6 条，防 TOCTOU）**：白名单根就是主控生成的任务工作目录
``<remote_work_dir>/<job_id>/<task_id>/``（:meth:`~firmware_manager.paths.Layout.remote_work_dir`），
上传的**文件**必须严格落在该根**之内**，**禁止**接受来自 Manifest 的自由路径；
``ensure_remote_dir`` 为此单独放行"把根本身建出来"这一层（见该方法 docstring）。
"""

from __future__ import annotations

import contextlib
import shlex
import time
from pathlib import Path, PurePosixPath
from typing import Any, Final

from ..config import Settings
from ..constants import REMOTE_WORK_DIR, ErrorCode
from ..core.models.adapter_result import AdapterResult, short_reason
from ..hashing import sha256_file
from ..logstore.redact import redact
from .ssh import SSHManager, describe_transfer_failure, is_transfer_interruption

__all__ = ["UPLOAD_PARTIAL_KEY", "UPLOAD_RETRYABLE_KEY", "SFTPManager"]

#: ``AdapterResult.payload`` 上的两个键：告诉调用方（分发器）这次失败**能不能救**。
#:
#: 刻意**不新开错误码**：失败语义没有变（仍是 ``UPLOAD_VERIFY_FAILED``），变的只是
#: "重连之后再做一遍有没有意义"。开新码等于让 §19.3 错误码表为一件事纯执行策略的事
#: 扩张，而所有只读 ``message`` 的展示出口一个都不用改。
#:
#: * :data:`UPLOAD_RETRYABLE_KEY`：``True`` = 链路/通道中断，重连后值得再传一遍。
#: * :data:`UPLOAD_PARTIAL_KEY`：``True`` = 远端留下的是本次写了一半的文件，可安全删除。
UPLOAD_RETRYABLE_KEY: Final[str] = "retryable"
UPLOAD_PARTIAL_KEY: Final[str] = "partial"


class SFTPManager:
    def __init__(self, ssh: SSHManager, settings: Settings) -> None:
        self._ssh = ssh
        self._settings = settings
        self._whitelist_root: str = REMOTE_WORK_DIR

    # ---- 白名单 ----
    def set_whitelist_root(self, root: str) -> None:
        """上传白名单根（由 ``Layout.remote_work_dir`` 生成，禁止来自 Manifest）。"""
        self._whitelist_root = str(PurePosixPath(root)) if root.startswith("/") else f"/{root}"

    def _within(self, remote_path: str, *, allow_root: bool) -> bool:
        """``remote_path`` 是否落在白名单根界内（归一化后前缀比对，顺带拒绝 ``..`` 越权）。

        ``allow_root`` 只区别一种情形：路径**恰好等于根**。文件必须落在根**之内**
        （根本身是个目录，往它上面传东西没有意义）；而建目录这一步的目标往往就是根本身。
        根为 ``/`` 时一律拒绝：等价于"没有白名单"，宁可不给过。
        """
        if not remote_path or not remote_path.startswith("/"):
            return False
        if ".." in PurePosixPath(remote_path).parts:
            return False
        normalized = str(PurePosixPath(remote_path))
        boundary = self._whitelist_root.rstrip("/")
        if not boundary:
            return False
        if normalized == boundary:
            return allow_root
        return normalized.startswith(f"{boundary}/")

    def is_whitelisted(self, remote_path: str) -> bool:
        """路径必须严格落在白名单根（任务目录 ``<remote_work_dir>/<job_id>/<task_id>/``）之内。

        等于根本身**不算**在白名单内 —— 那是"往目录位置上写文件"，必然毁掉该目录（§18 第 6 条）。
        """
        return self._within(remote_path, allow_root=False)

    def _reject(self, remote_path: str) -> AdapterResult:
        # 只报真正的边界（根已经是 `<job>/<task>` 级，不再叠占位符）。
        boundary = f"允许范围：{self._whitelist_root}/…"
        return AdapterResult.blocked(
            ErrorCode.PERM_DENIED,
            f"路径不在上传白名单内（{boundary}）：{remote_path}（§18 第 6 条）",
        )

    # ---- SFTP 通道 ----
    def _sftp(self):
        return self._ssh.client().open_sftp()

    def ensure_remote_dir(self, remote_dir: str) -> AdapterResult:
        """创建远端白名单目录；非白名单路径直接拒绝（§18 第 6 条）。

        与 :meth:`upload` 的差别只有一层：**允许把白名单根本身建出来**。根由
        ``Layout.remote_work_dir``（或分发页的目录校验）生成，不是 Manifest 自由路径，
        而 ``mkdir -p`` 这个目录正是后续上传的前提 —— 早先这里要求"严格落在根之内"，
        于是 Adapter 传"根 == 待建目录"必然自拒，症状是刚进上传阶段就
        ``UPLOAD_VERIFY_FAILED：路径不在上传白名单内``。
        """
        if not self._within(remote_dir, allow_root=True):
            return self._reject(remote_dir)
        result = self._ssh_run(f"mkdir -p {shlex.quote(remote_dir)}")
        if result is not None:
            return result
        verify = self._ssh_run(f"test -d {shlex.quote(remote_dir)}")
        if verify is not None:
            return verify
        return AdapterResult.ok(message=f"远端目录就绪：{remote_dir}")

    def upload(
        self,
        local: Path,
        remote_path: str,
        *,
        expected_sha256: str,
        callback: Any = None,
        on_measured: Any = None,
    ) -> AdapterResult:
        """上传并在**远端重算** SHA256 比对；不符 → ``UPLOAD_VERIFY_FAILED``。

        语义上属 FLASH_BOUNDARY 之前：该失败终态为 ``ABORTED``，**绝不触发回滚**（§14）。
        可选接收 callback(transferred: int, total: int) 用于大文件流式进度上报。

        ``on_measured`` 是吞吐埋点：成功后以 ``(字节数, 秒数)`` 回调一次，
        其中**只计 ``sftp.put`` 本身的耗时** —— 本地复算、远端 ``sha256sum`` 复校都
        在计时之外，否则测出来的是"链路 + 磁盘 + 校验"的混合值
        （见 :mod:`firmware_manager.bandwidth` 的三条口径）。

        **失败时带两个可恢复性标注**（见 :data:`UPLOAD_RETRYABLE_KEY` /
        :data:`UPLOAD_PARTIAL_KEY`）：传输层知道"这是链路断了还是权限不够、
        远端有没有半截文件"，而这些恰好是上层决定"要不要重连重试、要不要清残留"
        所需的全部信息。让上层从 ``message`` 里抠关键词是不可接受的脆弱做法。
        """
        local = Path(local)
        if not self.is_whitelisted(remote_path):
            return self._reject(remote_path)
        if not local.is_file():
            return AdapterResult.failed(ErrorCode.FW_MISSING, f"本地文件不存在：{local}")
        # 上传前本地复算：防止源文件本身损坏（约束 9 的"本地校验"环节）
        local_digest = sha256_file(local)
        if local_digest.lower() != expected_sha256.lower():
            return AdapterResult.failed(
                ErrorCode.FW_SHA256_MISMATCH,
                f"本地文件哈希不符：{local.name}",
                raw=f"expected={expected_sha256} actual={local_digest}",
            )
        try:
            size = local.stat().st_size
            started = time.monotonic()
            with self._sftp() as sftp:
                sftp.put(str(local), remote_path, callback=callback)
            elapsed = time.monotonic() - started
        except Exception as exc:
            # 裸 ``EOFError`` 原先只会显示成 "EOFError"（它的 str() 是空的，
            # ``short_reason`` 因此返回空串，最后退回 ``exc.__class__.__name__``）。
            # 现场看到的就是这四个字，连"链路断了"还是"权限不够"都分不出。
            return AdapterResult.failed(
                ErrorCode.UPLOAD_VERIFY_FAILED,
                f"上传失败：{local.name}（{redact(describe_transfer_failure(exc))}）",
                raw=f"{exc.__class__.__name__}: {exc}",
                payload={
                    UPLOAD_RETRYABLE_KEY: is_transfer_interruption(exc),
                    # put 半途失败 ⇒ 远端那个文件是本次写了一半的，删掉比留着强：
                    # "半套文件比没有文件更难排查"对单个文件同样成立。
                    UPLOAD_PARTIAL_KEY: True,
                },
            )
        if on_measured is not None:
            with contextlib.suppress(Exception):  # 埋点失败绝不能把"传成功了"判成失败
                on_measured(size, elapsed)
        remote_digest = self.remote_sha256(remote_path)
        if remote_digest is None:
            return AdapterResult.failed(
                ErrorCode.UPLOAD_VERIFY_FAILED,
                f"远端无法计算哈希：{remote_path}（文件已送达但 sha256sum 取不到值，未触碰设备，终态应为 ABORTED）",
                # 文件**已经写完**（put 的 confirm 已经比对过大小），只是复校那一步
                # 取不到值 —— 多数是连接刚断。重连后重跑一次复校就可能直接过，
                # 因此可重试，且**不是**半截文件（绝不删）。
                payload={UPLOAD_RETRYABLE_KEY: True, UPLOAD_PARTIAL_KEY: False},
            )
        if remote_digest.lower() != expected_sha256.lower():
            return AdapterResult.failed(
                ErrorCode.UPLOAD_VERIFY_FAILED,
                f"远端哈希校验失败：{remote_path}（期望 {expected_sha256}，实测 {remote_digest}；"
                "未触碰设备，终态应为 ABORTED）",
                raw=f"expected={expected_sha256} remote={remote_digest}",
                # 内容对不上：同样的字节再传一遍只会再对不上。不重试、也不删
                # （留证据；而且删掉会让"看起来传过了"变成"什么都没有"，更难查）。
                payload={UPLOAD_RETRYABLE_KEY: False, UPLOAD_PARTIAL_KEY: False},
            )
        return AdapterResult.ok(message=f"上传并校验通过：{Path(remote_path).name}")

    def download(
        self, remote_path: str, local: Path, *, expected_sha256: str | None = None
    ) -> AdapterResult:
        """回收到主控（转储镜像、远端日志、rc 文件）；转储场景必须给 ``expected_sha256``。"""
        local = Path(local)
        local.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._sftp() as sftp:
                sftp.get(remote_path, str(local))
        except Exception as exc:
            reason = short_reason(exc) or exc.__class__.__name__
            return AdapterResult.failed(
                ErrorCode.FW_MISSING,
                f"远端文件回收失败：{remote_path}（{redact(reason)}）",
                raw=str(exc),
            )
        if expected_sha256 is not None:
            actual = sha256_file(local)
            if actual.lower() != expected_sha256.lower():
                return AdapterResult.failed(
                    ErrorCode.FW_SHA256_MISMATCH,
                    f"回收文件哈希不符：{local.name}（留在目标机 /tmp 的镜像重启即失效）",
                    raw=f"expected={expected_sha256} actual={actual}",
                )
        return AdapterResult.ok(message=f"回收完成：{local.name}")

    def copy_remote(self, source: str, target: str) -> AdapterResult:
        """远端**文件对文件**复制（``cp -p``）；两侧都必须在白名单内。

        用途只有一个：同一台主机上多张同型号卡共用同一份镜像时，第二张卡直接从
        第一张卡已上传的路径复制过来，省掉一次真实的 SFTP 传输（真机上同一份几十 MB
        的 ``firmware.bin`` 会被传 N 遍）。

        哈希由调用方在复制**前后各实测一次**（见 ``DeviceAdapter._try_reuse_remote_firmware``）
        —— 本方法只管搬运，不对内容作任何断言。
        """
        if not self.is_whitelisted(source) or not self.is_whitelisted(target):
            return self._reject(source if not self.is_whitelisted(source) else target)
        result = self._ssh_run(f"cp -p {shlex.quote(source)} {shlex.quote(target)}")
        if result is not None:
            return result
        return AdapterResult.ok(message=f"远端复制完成：{Path(target).name}")

    def remove_file(self, remote_path: str) -> AdapterResult:
        """删掉**白名单内**的一个文件（带宽测速的临时文件用完要清掉）。

        与 :meth:`cleanup_remote` 一样走严格口径：白名单外的路径一律拒绝，
        且**只删文件**（``rm -f`` 而非 ``rm -rf``）—— 这个方法唯一的用途是清掉
        自己刚传上去的临时文件，给它一个能删目录的能力没有任何理由。
        """
        if not self.is_whitelisted(remote_path):
            return self._reject(remote_path)
        result = self._ssh_run(f"rm -f {shlex.quote(remote_path)}")
        if result is not None:
            return result
        return AdapterResult.ok(message=f"已删除远端文件：{Path(remote_path).name}")

    def remote_sha256(self, remote_path: str) -> str | None:
        """远端 ``sha256sum``。用于：上传后校验、**flash 前复校**（防同机进程改写 ``/tmp``）。"""
        text = self._run_capture_text(f"sha256sum {shlex.quote(remote_path)}")
        if not text:
            return None
        token = text.strip().split()[0] if text.strip() else ""
        return token if len(token) == 64 else None

    def remote_exists(self, remote_path: str) -> bool:
        return self._run_capture(f"test -e {shlex.quote(remote_path)}") == 0

    def remote_free_space(self, remote_dir: str) -> int | None:
        """``df`` 采样，供 ``NO_SPACE``（软阻断）判定。"""
        text = self._run_capture_text(f"df -Pk {shlex.quote(remote_dir)} | tail -n 1")
        if not text:
            return None
        parts = text.split()
        if len(parts) < 4:
            return None
        try:
            return int(parts[3]) * 1024
        except ValueError:
            return None

    def remote_size(self, remote_path: str) -> int | None:
        text = self._run_capture_text(f"stat -c %s {shlex.quote(remote_path)} 2>/dev/null")
        if not text:
            return None
        try:
            return int(text.strip())
        except ValueError:
            return None

    def cleanup_remote(self, remote_dir: str) -> AdapterResult:
        """Task 终态后清理该 ``<job>/<task>`` 目录（幂等）。

        走严格口径（``is_whitelisted``）：宁可漏清理留下残目录，也不给 ``rm -rf`` 放宽边界。
        白名单根须是**待删目录的父级**（任务目录自身当根时会被严格口径自拒）—— 见
        ``TaskRunner.cleanup_remote_work_dirs``（那里根取 Job 目录）。

        返回真实结果：``rm -rf`` 对不存在的路径也返回 0，但"命令成功"不等于"目录真没了"
        （权限不足会非零退出），调用方要据此**如实**留痕，而不是一律宣称已清理。
        """
        if not self.is_whitelisted(remote_dir):
            return self._reject(remote_dir)
        result = self._ssh_run(f"rm -rf {shlex.quote(remote_dir)}")
        if result is not None:
            return result
        return AdapterResult.ok(message=f"已删除远端目录：{Path(remote_dir).name}")

    def remove_empty_dir(self, remote_dir: str) -> AdapterResult:
        """删除**白名单内**的空目录（``rmdir``；目录非空即失败，绝不递归）。

        用途只有一个：``cleanup_remote`` 把各 Task 目录逐个删净之后，把该 Job 留在目标机上的
        空壳目录也收掉（否则 ``/tmp/fwmanager`` 下会慢慢堆一堆同名空目录，现场会误以为
        "工具没清干净"）。

        刻意用 ``rmdir`` 而不是 ``rm -rf``：删除范围必须**恰好**是"空壳" —— 目录里只要还留着
        任何东西（失败 Task 的证据目录、并发 Job 的残留），``rmdir`` 就失败且一个字节都不动。
        白名单判定允许**等于根本身**：调用方此时正把根设成该 Job 目录，要删的就是它；这不会
        放宽 ``rm -rf`` 的边界（``rmdir`` 只可能删掉空目录）。
        """
        if not self._within(remote_dir, allow_root=True):
            return self._reject(remote_dir)
        result = self._ssh_run(f"rmdir {shlex.quote(remote_dir)}")
        if result is not None:
            return result
        return AdapterResult.ok(message=f"已删除远端空目录：{Path(remote_dir).name}")

    # ---- 内部：命令执行封装（统一脱敏与错误映射）----
    def _exec(self, command: str, *, timeout: int = 120):
        from .executor import RemoteExecutor

        executor = RemoteExecutor(self._ssh, self._settings)
        return executor.run(
            f"{self._ssh.privilege_prefix()} bash -c {shlex.quote(command)}", timeout=timeout
        )

    def _ssh_run(self, command: str) -> AdapterResult | None:
        """执行命令；成功返回 ``None``，失败返回 :class:`AdapterResult`。

        失败把远端 stderr/stdout 的**末行**就地写进 ``message``（见 :func:`short_reason`）：
        ``ensure_remote_dir`` 建目录失败时，上游只读 ``prepared.message``，若不在此带上
        stderr，现场就只看到"目录创建失败：远端命令失败：mkdir …"而看不到真正原因（权限/磁盘满）。
        """
        result = self._exec(command)
        if result.error_code is not None:
            reason = short_reason(result.stderr or result.stdout)
            suffix = f"（{redact(reason)}）" if reason else ""
            return AdapterResult.failed(
                result.error_code,
                f"远端命令失败：{command}{suffix}",
                raw=result.stderr or result.stdout,
            )
        if result.return_code not in (0, None):
            reason = short_reason(result.stderr or result.stdout)
            suffix = f"（{redact(reason)}）" if reason else ""
            return AdapterResult.failed(
                ErrorCode.PERM_DENIED,
                f"远端命令返回非零（{result.return_code}）：{command}{suffix}",
                raw=result.stderr or result.stdout,
            )
        return None

    def _run_capture(self, command: str) -> int:
        result = self._exec(command)
        return result.return_code if result.return_code is not None else -1

    def _run_capture_text(self, command: str) -> str:
        result = self._exec(command)
        if result.error_code is not None or result.return_code not in (0, None):
            return ""
        return result.stdout
