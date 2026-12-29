"""产物目录布局 —— 硬约束 14 的结构化落点。

**目录键一律 ``host_id`` + ``device_id``，绝对不得使用 ``c0/c1``**（§12 R25 / §19.1）。
所有键在进入路径拼接前都过 :func:`~firmware_manager.identity.assert_path_safe`：
逻辑索引（c0）、IP 作为键会在此处直接抛错，而不是静默生成串设备的目录。

主控侧布局（§12 / §19.1 / §20）::

    logs/<job_id>/job.log
    logs/<job_id>/summary.{json,csv,html}
    logs/<job_id>/plan.yaml                  # 计划文件副本（审计凭证）
    logs/<job_id>/progress.json              # Job 级快照（原子写）
    logs/<job_id>/<host_id>/host.log
    logs/<job_id>/<host_id>/<device_dir>/{discovery,preflight,backup,upload,pre_flash,upgrade,rollback,verify}.log
    logs/<job_id>/<host_id>/<device_dir>/progress.json
    backup/<job_id>/<host_id>/<device_dir>/{firmware.info,controller.txt,config.txt,running_fw.bin,...}
    reports/<job_id>/summary.{json,csv,html}

``<device_dir>`` 是**人读版**的设备目录名，形如
``0000_41_00.0_HBA-9500-8i_c1_d-0000_41_00_0-SKC0465049``
（BDF + 型号 + cIndex + ``device_id``，见 :func:`~firmware_manager.identity.device_dir_segment`）。
**它是展示与定位用的，不是身份** —— 身份始终是末尾那段 ``device_id``，
所以查不到型号/BDF 时它就退回成 ``device_id`` 本身，路径依旧能算出来。

目标机侧（§15.3 / §16.1）::

    <remote_work_dir>/<job_id>/<task_id>/    # 上传白名单目录，路径由主控生成
    /run/lock/fwmanager/<host_id>/<device_id>.lock
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final

from .constants import (
    BACKUP_FILE_CONFIG,
    BACKUP_FILE_CONTROLLER,
    BACKUP_FILE_FIRMWARE_INFO,
    BACKUP_FILE_RUNNING_FW,
    BACKUP_FILE_RUNNING_FW_SHA256,
    BACKUP_FILE_SNAPSHOT_META,
    BANDWIDTH_FILE_NAME,
    DEVICE_LOCK_META_NAME,
    MANIFEST_FILE_NAME,
    PROGRESS_FILE_NAME,
    REMOTE_WORK_DIR,
)
from .identity import assert_path_safe, device_dir_segment

__all__ = [
    "CONFIG_DIR_NAME",
    "DeviceLabel",
    "Layout",
    "STAGE_LOG_NAMES",
    "WORKSPACE_DIR_NAME",
    "default_workspace_root",
    "remote_device_lock_path",
]

#: §19.1 设备级日志文件名（与 ``TaskStage`` 对应）。
#:
#: ⚠️ **必须与** :data:`~firmware_manager.logstore.log_manager._STAGE_FILE` **一一对齐**：
#: 这张表是"历史 Job 回看"（``gui/main.py::_load_history_job``）遍历的文件名清单，
#: 漏一个的后果是**那个阶段的日志在界面上永远看不到**（文件在磁盘上，只是没人读）。
#: 2026-09-27 复核发现漏了两个：``presence.log``（``PRESENCE`` 阶段）与
#: ``lock.log``（新增的 ``LOCK`` 阶段）。有测试钉住这张表与 ``_STAGE_FILE`` 的一致性。
#: 刻意**不含** ``job.log``（Job 级流水，由 ``_load_history_job`` 单独读）——
#: ``TaskStage.STATE`` 与 ``TaskStage.REBOOT`` 分别复用它和 ``upgrade.log``。
STAGE_LOG_NAMES: Final[tuple[str, ...]] = (
    "connect.log",
    "discovery.log",
    "preflight.log",
    "lock.log",
    "backup.log",
    "upload.log",
    "pre_flash.log",
    "upgrade.log",
    "rollback.log",
    "presence.log",
    "verify.log",
)


@dataclass(frozen=True, slots=True)
class DeviceLabel:
    """目录名里的人读字段（``device_id`` → 型号 / BDF / cIndex）。

    ``Layout`` 只拿它来拼目录名，不关心它从哪来（执行期快照、SQLite 设备表、
    或调用方现填），因此 :mod:`firmware_manager.paths` 不必反向依赖 ``core.models``。
    """

    device_id: str
    model: str | None = None
    pci_address: str | None = None
    controller_index: str | None = None


def _label_map(labels: Iterable[object]) -> dict[str, DeviceLabel]:
    """归一化调用方传入的标签集合（``DeviceLabel`` / ``Device`` / 带同名字段的对象都收）。"""
    result: dict[str, DeviceLabel] = {}
    for item in labels or ():
        if isinstance(item, DeviceLabel):
            result[item.device_id] = item
            continue
        device_id = str(getattr(item, "device_id", "") or "")
        if not device_id:
            continue
        result[device_id] = DeviceLabel(
            device_id=device_id,
            model=str(getattr(item, "model", "") or "") or None,
            pci_address=str(getattr(item, "pci_address", "") or "") or None,
            controller_index=str(
                getattr(item, "controller_index_raw", None)
                or getattr(item, "controller_alias", None)
                or getattr(item, "controller_index", None)
                or ""
            )
            or None,
        )
    return result


def remote_device_lock_path(lock_root: str, host_id: str, device_id: str) -> str:
    """目标机侧设备锁目录（§16.1）—— **全仓唯一**的锁路径实现。

    执行期（TaskRunner._lock_dir）、预检（PreflightEngine._check_device_lock）与恢复
    （RecoveryRunner）都调这里。以前三处各拼各的，两处不一致（P1-8）：

    1. **锁根由调用方传入**，一律取 settings.lock.root，**不**回退到 DEVICE_LOCK_ROOT
       常量。目标机 /run 分区太小时运维会把锁挪到 /tmp；写死常量就变成“预检说没锁、
       执行期却在自己写的目录里拿到陈旧锁”。
    2. **目录名是裸身份键** host_id/device_id.lock，不能拼型号/BDF 的展示段
       （Layout._device 那个）。执行期写的是裸 device_id，恢复扫描必须逐字相同，否则
       它会去另一个目录读锁、rm -rf 另一个目录 —— 正是它要防的“崩溃后重启被残锁挡住”。

    两个键都过 assert_path_safe：IP / c0 这类键在这里直接抛错，而不是静默生成串设备的路径。
    """
    root = lock_root.rstrip("/")
    host_key = assert_path_safe(host_id, "host_id")
    device_key = assert_path_safe(device_id, "device_id")
    return f"{root}/{host_key}/{device_key}.lock"


#: 固件仓库根不存在时的统一提示（主控界面与向导共用这一句）。
FIRMWARE_ROOT_MISSING_HINT: Final[str] = (
    "固件仓库目录不存在：工具没找到 firmware/ 目录（含 MANIFESTS.sha256 的那个）"
)


def require_firmware_root(
    root: Path | None, *, create: bool = False
) -> tuple[Path | None, str | None, bool]:
    """校验（或顺手创建）固件仓库根 —— 返回 ``(根, 提示文本, 是否算错误)``。

    提示文本 ``None`` 表示目录本来就在、不用说话。``create=True`` 只给**写路径**
    （上传固件 / 上传升级工具 / 新固件入库）用：``firmware/`` 不进 git，打包版里也是
    空目录，工作区里常常压根没有它 —— 而上传本身就是这个目录的唯一生产者，
    拦在门口等于“要建它，得先有它”。建不出来（权限 / 盘符不存在 / 路径被同名文件
    占住）回带 ⚠ 的错误提示，报警方式（弹窗还是只记日志）交给调用方决定。
    """
    if root is None:
        return None, FIRMWARE_ROOT_MISSING_HINT, True
    if root.is_dir():
        return root, None, False
    if not create:
        return None, FIRMWARE_ROOT_MISSING_HINT, True
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, f"⚠ 固件仓库目录不存在且无法自动创建：{root}（{exc}）", True
    return root, f"固件仓库目录不存在，已自动创建：{root}", False


#: 工作区目录名。
#:
#: 工作区**永远与配置目录平级**，不放进 `config/` 里 —— `config/` 装的是随工具分发的配置
#: 模板（settings / products / vendor_mask），运行期数据混进去有两个后果：
#: ① "哪份是工具的、哪份是客户的"分不清，连"只把配置文件发给客户"都做不到；
#: ② 客户整理 `config/` 时会连带丢掉回滚固件与日志（回滚固件不可再生）。
#: 配置目录名（仓库与交付目录都叫这个；GUI 的默认配置路径就是 config/settings.yaml）。
CONFIG_DIR_NAME: Final[str] = "config"

WORKSPACE_DIR_NAME: Final[str] = "workspace"


def default_workspace_root(settings_path: Path) -> Path:
    """缺省工作区根：**“不在 config/ 里”**的那个 `workspace/`。

    配置目录叫 `config`（仓库与交付目录都是 `config/settings.yaml`）时，工作区与它
    **平级**（`<root>/workspace`）；配置在别处时就落在配置旁边（`<dir>/workspace`）。
    刻意不无脑取“上一级”：那会让 `--settings C:/app/settings.yaml` 把 backup / logs /
    locks 写到 `C:/workspace` —— 正是“凭空造 root 把产物散落到意外位置”的老毛病。

    单点归属：CLI 的 `--workspace` 缺省值与 GUI 的默认值都取这里，谁都不许自己再拼一份 ——
    两处各拼一份的后果是“CLI 写进 A、GUI 读 B”，现场表现为“历史记录凭空消失”。

    Nuitka 分层后程序在 `_app/` 里，本函数算出的是 `_app/workspace`（config 的上一级）；
    交付目录要把工作区放到**顶层**给客户看得见，由启动器显式传 `--workspace` 覆盖
    （见 `packaging/build_nuitka.py`）。
    """
    directory = Path(settings_path).parent
    if directory.name == CONFIG_DIR_NAME:
        directory = directory.parent
    return directory / WORKSPACE_DIR_NAME


@dataclass(frozen=True, slots=True)
class Layout:
    """主控工作区根目录下的产物布局（只计算路径，不创建目录）。"""

    root: Path
    #: ``device_id`` → 展示字段。**只影响目录名，不影响键的校验与身份判定**：
    #: 查不到就退回原样用 ``device_id`` 当段名（见 :meth:`_device`）。
    #: 由 :meth:`with_device_labels` 在执行期填入（也是唯一允许的填法）。
    device_labels: Mapping[str, DeviceLabel] = field(default_factory=dict)

    # ---- 校验过的键 ----
    def _job(self, job_id: str) -> str:
        return assert_path_safe(job_id, "job_id")

    def _host(self, host_id: str) -> str:
        return assert_path_safe(host_id, "host_id")

    def with_device_labels(self, labels: Iterable[object]) -> Layout:
        """带上"设备 → 型号/BDF/cIndex"的对照表（执行前由 Core 灌一次）。

        为什么不按需查库：``Layout`` 是**纯路径计算**的，掺进仓储依赖会让
        "拼个路径"变成一次数据库访问，而且并行主机各自查库会与写事务争锁（§23）。
        """
        return replace(self, device_labels=_label_map(labels))

    def _device(self, device_id: str) -> str:
        """设备目录名。

        ``device_id`` 仍**必须**先过 :func:`assert_path_safe`（身份校验不能因为
        目录名好看了就松掉）；随后若手上有这台设备的型号/BDF，就把它们拼进目录名 ——
        现场打开 ``logs/<job>/<host_id>/`` 时能直接认出是哪张卡（§19.1）。
        """
        key = assert_path_safe(device_id, "device_id")
        label = self.device_labels.get(key)
        if label is None:
            return key
        return device_dir_segment(
            device_id=key,
            pci_address=label.pci_address,
            model=label.model,
            controller_index=label.controller_index,
        )

    # ---- 日志 ----
    def job_dir(self, job_id: str) -> Path:
        return self.root / "logs" / self._job(job_id)

    def job_log(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "job.log"

    def job_plan_copy(self, job_id: str) -> Path:
        """本次执行使用的 plan 文件副本（§11.2 审计凭证）。"""
        return self.job_dir(job_id) / MANIFEST_FILE_NAME.replace("manifest.yaml", "plan.yaml")

    def job_progress(self, job_id: str) -> Path:
        return self.job_dir(job_id) / PROGRESS_FILE_NAME

    def host_dir(self, job_id: str, host_id: str) -> Path:
        return self.job_dir(job_id) / self._host(host_id)

    def device_dir(self, job_id: str, host_id: str, device_id: str) -> Path:
        return self.host_dir(job_id, host_id) / self._device(device_id)

    def device_stage_log(self, job_id: str, host_id: str, device_id: str, stage_file: str) -> Path:
        return self.device_dir(job_id, host_id, device_id) / stage_file

    def device_progress(self, job_id: str, host_id: str, device_id: str) -> Path:
        return self.device_dir(job_id, host_id, device_id) / PROGRESS_FILE_NAME

    # ---- 备份（§12）----
    def job_backup_dir(self, job_id: str) -> Path:
        return self.root / "backup" / self._job(job_id)

    def device_backup_dir(self, job_id: str, host_id: str, device_id: str) -> Path:
        return self.job_backup_dir(job_id) / self._host(host_id) / self._device(device_id)

    def device_backup_file(self, job_id: str, host_id: str, device_id: str, name: str) -> Path:
        return self.device_backup_dir(job_id, host_id, device_id) / name

    running_fw_name: Final[str] = BACKUP_FILE_RUNNING_FW
    running_fw_sha256_name: Final[str] = BACKUP_FILE_RUNNING_FW_SHA256
    config_snapshot_name: Final[str] = BACKUP_FILE_CONFIG
    controller_snapshot_name: Final[str] = BACKUP_FILE_CONTROLLER
    firmware_info_name: Final[str] = BACKUP_FILE_FIRMWARE_INFO
    snapshot_meta_name: Final[str] = BACKUP_FILE_SNAPSHOT_META

    # ---- 报告（§20）----
    def reports_dir(self, job_id: str) -> Path:
        return self.root / "reports" / self._job(job_id)

    # ---- 带宽实测样本 ----
    def bandwidth_path(self) -> Path:
        """工作区级的内网带宽实测样本文件（见 :mod:`firmware_manager.bandwidth`）。

        放在工作区根而不是 ``logs/``：它不是某个 Job 的产物，而是"这条链路历史上
        跑出来多少"的留档，跨 Job 才有意义。与进度快照同理，删掉只影响估算精度。
        """
        return self.root / BANDWIDTH_FILE_NAME

    # ---- 目标机侧 ----
    def remote_work_dir(self, job_id: str, task_id: str, base: str = REMOTE_WORK_DIR) -> str:
        """上传白名单目录（§18 第 6 条）：路径由主控生成，禁止来自 Manifest 的自由路径。"""
        return f"{self.remote_job_dir(job_id, base=base)}/{assert_path_safe(task_id, 'task_id')}"

    def remote_job_dir(self, job_id: str, base: str = REMOTE_WORK_DIR) -> str:
        """**Job 级**远端根：该 Job 下全部 task 目录的共同父目录。

        用途只有一个 —— 同主机固件复用的白名单根（见
        ``DeviceAdapter._try_reuse_remote_firmware``）：候选路径在**另一个 task**
        目录下，而 ``SFTPManager`` 的白名单按"根"校验路径，根仍是 task 目录时
        候选必然越界、复用永远不可能成立。放宽到 Job 级仍然**只包含主控生成的
        路径**（job_id / task_id 都过 ``assert_path_safe``），不放宽"路径必须由
        主控生成"这条本身（§18 第 6 条）。
        """
        return f"{base.rstrip('/')}/{self._job(job_id)}"

    def remote_lock_dir(self, host_id: str, device_id: str, *, lock_root: str) -> str:
        """目标机设备锁目录（§16.1，mkdir 原子获取）—— 见 :func:`remote_device_lock_path`。

        lock_root 是**必填**关键字参数而不是缺省常量：Layout 只持有工作区根，锁根本来就
        属于配置（settings.lock.root）。让它必填，漏传时是 TypeError 而不是静默回到
        常量、又造出一次“读写各一个目录”（P1-8）。
        """
        return remote_device_lock_path(lock_root, host_id, device_id)

    def remote_lock_meta(self, host_id: str, device_id: str, *, lock_root: str) -> str:
        """锁目录里的 owner.meta 绝对路径（§16.1）—— 从 remote_lock_dir 派生，唯一来源。"""
        lock_dir = self.remote_lock_dir(host_id, device_id, lock_root=lock_root)
        return f"{lock_dir}/{DEVICE_LOCK_META_NAME}"
