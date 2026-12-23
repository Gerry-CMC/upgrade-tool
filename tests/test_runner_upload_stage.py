"""上传阶段的真实状态序列 —— ``UPLOADING → UPLOAD_VERIFY → FLASH_BOUNDARY``。

现场症状（JOB-20260923T092642）：上传**成功**之后 ``run()`` 直接抛

    IllegalStateTransition: 非法状态转移 UPLOADING → FLASH_BOUNDARY；
    合法目标：['ABORTED', 'BLOCKED', 'UPLOAD_VERIFY']

而异常穿透 ``ThreadPoolExecutor.map`` 的代价不是"这一台失败"，而是**整批主机一起
中断、且不产出报告** —— 设备一粒米都没被碰过，却被当成需要人工收拾的烂摊子。

为什么不加到 ``test_runner_e2e.py``：那份 e2e 的 ``_StubRunner`` 把
``_upload_and_verify`` **整个桩掉**了（桩里恰好补了正确的两跳），于是被测对象被
换成假人 —— 真代码里的这条缺环因此照不出来。本文件调的是**真的**
:meth:`TaskRunner._upload_and_verify`，一条都不桩。

``pytestmark`` 打 §28 的 ``failure_scenario`` 标记：三条都是从现场故障倒推。
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.adapters.base import AdapterContext
from firmware_manager.adapters.mock import FaultPlan, MockAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import DeviceType, TaskFsmState
from firmware_manager.core.executor.runner import _MAX_REUSE_CANDIDATES, TaskRunner
from firmware_manager.core.executor.upload_cache import UploadCache
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.errors import IllegalStateTransition
from firmware_manager.paths import Layout

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20260923T092642-GERRY-PC-001"
_TASK_ID = "TASK-001"
_HOST_ID = "srv-001"
_DEVICE_ID = "d-0000_41_00_0-SKC0465049"

#: 与 ``_manifest()`` 里登记的固件 SHA256 一致（远端复校的比对基准）。
_FW_SHA = "a" * 64


class _StubSFTP:
    """只回答"远端文件哈希"的假 SFTP —— 真代码里 flash 前复校走的就是这一个调用。"""

    def __init__(self, digest: str) -> None:
        self.digest = digest
        self.queried: list[str] = []

    def remote_sha256(self, remote_path: str) -> str:
        self.queried.append(remote_path)
        return self.digest


class _RecordingRunner(TaskRunner):
    """记录每一次状态落点，便于断言"到底经过没经过 ``UPLOAD_VERIFY``"。"""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.states: list[TaskFsmState] = []

    def _transition(self, task, **kwargs):
        outcome = super()._transition(task, **kwargs)
        self.states.append(outcome.state)
        return outcome


def _manifest() -> FirmwareManifest:
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": "bcm-9500-8i-39-to-39",
            "vendor": "broadcom",
            "device_type": "hba",
            "adapter": "MockAdapter",
            "identity": {"pci": [{"vendor": "1000", "device": "10e2"}]},
            "target_version": "39.00.00.00",
            "version": {"field": "FW Package", "regex": "FW Package\\s+([0-9.]+)"},
            "firmware": {"file": "firmware/x.bin", "sha256": _FW_SHA},
            "upgrade": {"tool": "ps3cli", "min_tool_version": "007.1005", "params": {}},
            "verify": {"expected_version": "39.00.00.00"},
            "rollback": {"supported": False, "rollback_class": "C"},
            "reboot_required": False,
            "risk_level": "medium",
        }
    )


def _task(state: TaskFsmState = TaskFsmState.UPLOADING) -> UpgradeTask:
    return UpgradeTask(
        task_id=_TASK_ID,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        pci_address="0000:41:00.0",
        current_version="39.00.00.00",
        original_version="39.00.00.00",
        target_version="39.00.00.00",
        state=state,
    )


def _runner(
    tmp_path: Path,
    *,
    remote_digest: str = _FW_SHA,
    upload_fails: bool = False,
) -> _RecordingRunner:
    """装配一个只缺"上传这一段"的 Runner：其余外部世界都不参与。"""
    layout = Layout(root=tmp_path)
    device = Device(
        device_id=_DEVICE_ID,
        host_id=_HOST_ID,
        device_type=DeviceType.HBA,
        vendor="broadcom",
        model="9500-8i",
        pci_address="0000:41:00.0",
        firmware_version="39.00.00.00",
        adapter="MockAdapter",
    )
    runner = _RecordingRunner(
        job=UpgradeJob(
            job_id=_JOB_ID,
            name="upload-stage",
            created_by="tester@GERRY-PC",
            controller_host="GERRY-PC",
            created_at=datetime.now(timezone.utc),
            host_ids=(_HOST_ID,),
        ),
        host=Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"),
        device=device,
        settings=Settings(),
        state=None,  # 不落库：``_transition`` 在无 StateManager 时**照样过 FSM 校验**
        repo=None,
        layout=layout,
    )
    sftp = _StubSFTP(remote_digest)
    adapter = MockAdapter(
        ssh=None,
        sftp=sftp,
        executor=None,
        fault_plan=FaultPlan(),  # type: ignore[arg-type]
    )
    adapter.bind_context(AdapterContext.build(layout=layout, job_id=_JOB_ID, task_id=_TASK_ID))
    if upload_fails:
        # MockAdapter 的注入开关：上传阶段判 ``UPLOAD_VERIFY_FAILED``（blocked）。
        adapter.plan = FaultPlan(remote_hash_mismatch=True)
    runner._adapter = adapter
    runner._manifest = _manifest()
    runner._current_task_id = _TASK_ID
    return runner


def test_upload_success_takes_the_two_legal_hops(tmp_path: Path) -> None:
    """**现场回归钉子**：上传成功必须走 ``UPLOADING → UPLOAD_VERIFY → FLASH_BOUNDARY``。

    修复前这里抛 ``IllegalStateTransition``（``UPLOADING`` 的出边里没有
    ``FLASH_BOUNDARY``），整批 Job 一起中断。
    """
    runner = _runner(tmp_path)

    task = runner._upload_and_verify(_task())

    assert task.state is TaskFsmState.FLASH_BOUNDARY, f"应停在 FLASH_BOUNDARY，实际 {task.state}"
    assert runner.states == [TaskFsmState.UPLOAD_VERIFY, TaskFsmState.FLASH_BOUNDARY]


def test_upload_stage_never_raises_illegal_transition(tmp_path: Path) -> None:
    """``run()`` 的契约是"不中途抛"：上传这一段也不例外（异常会吞掉整批报告）。"""
    runner = _runner(tmp_path)

    try:
        runner._upload_and_verify(_task())
    except IllegalStateTransition as exc:  # pragma: no cover - 修复后即不再发生
        pytest.fail(f"上传阶段抛出了非法状态转移：{exc}")


def test_pre_flash_hash_mismatch_aborts_without_crossing_boundary(tmp_path: Path) -> None:
    """flash 前复校不一致 → ``UPLOAD_VERIFY → ABORTED``，**绝不**越过分界。

    越界就等于"下发 flash"，而那会把一次本可无损收手的失败变成回滚场景（§14 约束 5）。
    错误码归因不在本夹具断言：无 ``StateManager`` 时 ``_transition`` 只过校验、不落字段。
    """
    runner = _runner(tmp_path, remote_digest="f" * 64)

    task = runner._upload_and_verify(_task())

    assert task.state is TaskFsmState.ABORTED
    assert TaskFsmState.FLASH_BOUNDARY not in runner.states, runner.states
    assert runner.states == [TaskFsmState.UPLOAD_VERIFY, TaskFsmState.ABORTED]
    # 归因（``FW_SHA256_MISMATCH``）由 ``StateManager`` 落库，本夹具不接库，故只断序列。


def test_upload_failure_aborts_from_uploading(tmp_path: Path) -> None:
    """上传本身失败 → 停在 ``UPLOADING`` 就收 ``ABORTED``（不做那次复校）。"""
    runner = _runner(tmp_path, upload_fails=True)

    task = runner._upload_and_verify(_task())

    assert task.state is TaskFsmState.ABORTED
    assert runner.states == [TaskFsmState.ABORTED], runner.states
    # 同上：``UPLOAD_VERIFY_FAILED`` 这个错误码靠 StateManager 落库，不靠本夹具断言。


# ---------------------------------------------------------------------- #
# 同主机固件复用：第二张同型号卡不再走一次 SFTP
# ---------------------------------------------------------------------- #
class _CountingSFTP:
    """能数出 ``copy_remote`` / ``upload`` 被调了几次的假 SFTP。

    ``remote_sha256`` **按路径区分**：缓存候选（``TASK-000`` 那个目录）返回
    ``stale_digest`` 时表示"目标机上那份已被改写"，其余路径（含本任务自己刚上传的
    那份）一律返回 ``digest`` —— 复用的判据正是"候选实测哈希 == 期望"，
    而 flash 前复校校验的是**本任务目录**里的文件。
    """

    def __init__(self, digest: str, *, reuse_source_is_stale: bool = False) -> None:
        self.digest = digest
        self.reuse_source_is_stale = reuse_source_is_stale
        self.copies: list[tuple[str, str]] = []
        self.uploads: list[str] = []
        self.whitelist_roots: list[str] = []

    # ---- 真上传路径（``DeviceAdapter._upload_firmware``）会用到的那些 ----
    def set_whitelist_root(self, root: str) -> None:
        self.whitelist_roots.append(root)

    def ensure_remote_dir(self, _remote_dir: str):
        from firmware_manager.core.models.adapter_result import AdapterResult

        return AdapterResult.ok()

    def upload(self, _local, remote_path, *, expected_sha256):
        from firmware_manager.core.models.adapter_result import AdapterResult

        self.uploads.append(remote_path)
        return AdapterResult.ok()

    def remote_sha256(self, remote_path: str) -> str:
        if self.reuse_source_is_stale and "TASK-000" in remote_path:
            return "b" * 64  # 目标机上那份已被改写 → 复用必须被否决
        return self.digest

    def is_whitelisted(self, remote_path: str) -> bool:
        """按**最后一次设置的根**判定（与 ``SFTPManager._within`` 同口径：
        路径必须严格落在根之内）。"""
        root = self.whitelist_roots[-1] if self.whitelist_roots else ""
        return bool(root) and remote_path.startswith(f"{root.rstrip('/')}/")

    def copy_remote(self, source: str, target: str):
        from firmware_manager.core.models.adapter_result import AdapterResult

        self.copies.append((source, target))
        return AdapterResult.ok(message="copied")


class _RealUploadAdapter(MockAdapter):
    """真正的 ``upload``（走基类 ``_upload_firmware``），其余行为仍是 MockAdapter。

    ``MockAdapter.upload`` 是**整个桩掉**的（直接返回 ok），于是"同主机复用"这类
    只发生在真实上传路径里的行为在它身上照不出来 —— 那正是本组用例要测的东西。
    """

    def upload(self, device, firmware):
        return self._upload_firmware(device, firmware)


def _reuse_runner(tmp_path: Path, *, cached_copy_matches: bool) -> tuple[TaskRunner, _CountingSFTP]:
    """装配一个"本机此前已把一个固件传到别的 task 目录"的 Runner。

    ``cached_copy_matches`` 控制目标机上那份副本**实测**是否与本固件同哈希 ——
    这是复用的唯一判据（见 ``DeviceAdapter._try_reuse_remote_firmware``）。
    """
    from firmware_manager.adapters.base import AdapterContext
    from firmware_manager.config import Settings as _Settings
    from firmware_manager.constants import DeviceType as _DT

    layout = Layout(root=tmp_path)
    # 真实固件文件：``_upload_firmware`` 会先读本地镜像并复算哈希（不存在即 FW_MISSING）。
    firmware_file = tmp_path / "x.bin"
    firmware_file.write_bytes(b"firmware-bytes")
    device = Device(
        device_id=_DEVICE_ID,
        host_id=_HOST_ID,
        device_type=_DT.HBA,
        vendor="broadcom",
        model="9500-8i",
        pci_address="0000:41:00.0",
        firmware_version="39.00.00.00",
        adapter="MockAdapter",
    )
    runner = TaskRunner(
        job=UpgradeJob(
            job_id=_JOB_ID,
            name="upload-reuse",
            created_by="tester@GERRY-PC",
            controller_host="GERRY-PC",
            created_at=datetime.now(timezone.utc),
            host_ids=(_HOST_ID,),
        ),
        host=Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"),
        device=device,
        settings=_Settings(),
        state=None,
        repo=None,
        layout=layout,
    )

    sftp = _CountingSFTP(_FW_SHA)
    adapter = _RealUploadAdapter(
        ssh=None,
        sftp=sftp,
        executor=None,
        fault_plan=FaultPlan(),  # type: ignore[arg-type]
    )
    adapter.bind_context(AdapterContext.build(layout=layout, job_id=_JOB_ID, task_id=_TASK_ID))
    runner._adapter = adapter
    # ``source_path`` 决定相对 ``file`` 的解析基准：把 ``firmware.file`` 写成夹具目录下
    # 的真实文件名即可命中（``_local_firmware_path`` 走 ``source_path.parent / file``）。
    import hashlib

    digest = hashlib.sha256(firmware_file.read_bytes()).hexdigest()
    manifest = _manifest()
    manifest = manifest.model_copy(
        update={
            "source_path": str(tmp_path / "manifest.yaml"),
            "firmware": manifest.firmware.model_copy(
                update={"file": firmware_file.name, "sha256": digest}
            ),
        }
    )
    runner._manifest = manifest
    runner._current_task_id = _TASK_ID
    # 缓存里的候选必须与**本次**固件指纹一致才算命中，且路径要落在**同一 Job** 的
    # 另一个 task 目录下（复用只允许跨 task 目录，白名单根会临时放宽到 Job 级）。
    sibling = Layout(root=tmp_path).remote_work_dir(_JOB_ID, "TASK-000")
    cache = UploadCache()
    cache.add((_HOST_ID, f"{sibling}/firmware.bin", digest, ""))
    runner._upload_cache = (
        cache  # 非候选路径（本任务目录里的文件）实测哈希 = 真实文件哈希，否则 flash 前复校会否掉。
    )
    sftp.digest = digest
    sftp.reuse_source_is_stale = not cached_copy_matches
    return runner, sftp


def test_second_card_on_same_host_reuses_the_uploaded_firmware(tmp_path: Path) -> None:
    """同主机已有同哈希固件 → 第二张卡远端复制，**不再走一次 SFTP**。

    现场口径（用户反馈）：一台机器上两张同型号卡，第一张刷完传过固件之后，
    第二张不该再传一遍。
    """
    runner, sftp = _reuse_runner(tmp_path, cached_copy_matches=True)

    task = runner._upload_and_verify(_task())

    assert task.state is TaskFsmState.FLASH_BOUNDARY, f"复用路径没走通：{task.state}"
    assert sftp.copies, "同主机已有同哈希固件时应当走远端复制"
    source, target = sftp.copies[0]
    assert source.endswith("/TASK-000/firmware.bin"), source
    assert target.endswith(f"/{_TASK_ID}/firmware.bin"), target
    # 复用期间白名单根要临时放宽到 Job 级（否则候选必然越界），随后换回 task 级。
    assert sftp.whitelist_roots[-1].endswith(f"/{_TASK_ID}"), sftp.whitelist_roots


def test_reuse_is_skipped_when_the_cached_copy_does_not_match(tmp_path: Path) -> None:
    """缓存里的那份哈希**实测不符** → 老老实实重传，绝不拿它去刷。

    目标机的 ``/tmp`` 是共享目录，文件随时可能被清理或改写；只按"我们传过"
    跳过上传，等于拿一份来路不明的镜像刷第二张卡。
    """
    runner, sftp = _reuse_runner(tmp_path, cached_copy_matches=False)

    task = runner._upload_and_verify(_task())

    assert task.state is TaskFsmState.FLASH_BOUNDARY, f"回退重传失败：{task.state}"
    assert not sftp.copies, "哈希不符时不得复用"


def test_reuse_candidates_are_capped(tmp_path: Path) -> None:
    """复用候选有**条数上限**：候选越多，Adapter 侧逐条 ``sha256sum`` 的代价越大"""
    runner, _ = _reuse_runner(tmp_path, cached_copy_matches=True)
    assert runner._upload_cache is not None
    digest = runner._manifest.firmware.sha256
    for index in range(_MAX_REUSE_CANDIDATES + 6):
        runner._upload_cache.add((_HOST_ID, f"/tmp/fw-{index}.bin", digest, ""))

    candidates = runner._reuse_candidates(runner._manifest)

    assert len(candidates) == _MAX_REUSE_CANDIDATES, candidates


def test_upload_cache_tolerates_concurrent_add_and_snapshot() -> None:
    """同主机多卡并发：一边 ``add`` 一边取候选不得抛 set changed size during iteration。"""
    cache = UploadCache()
    stop = threading.Event()
    errors: list[BaseException] = []

    def writer(index: int) -> None:
        for item in range(300):
            cache.add((f"host-{index}", f"/p/{item}", "sha", ""))

    def reader() -> None:
        try:
            while not stop.is_set():
                cache.snapshot()
        except BaseException as exc:
            errors.append(exc)

    writers = [threading.Thread(target=writer, args=(index,)) for index in range(4)]
    watcher = threading.Thread(target=reader)
    watcher.start()
    for thread in writers:
        thread.start()
    for thread in writers:
        thread.join()
    stop.set()
    watcher.join()

    assert not errors, errors
    assert len(cache) == 4 * 300
