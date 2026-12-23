"""CLI 服务装配（AppContext）—— 把 §6 的 Core 组件按命令需要惰性组装。

**GUI / CLI 只做调用与展示，业务逻辑全部在 Firmware Core（§6）**。本模块是两者唯一的
装配点：加载 Settings / Inventory / FirmwareRepo，建立 DB + Repository + StateManager，
并按需交出 Discovery / Matcher / Planner / Preflight / Runner / Reporter。

装配顺序上的两个硬约束：

* ``ensure_adapters_loaded()`` **必须**在读取 Adapter 能力之前调用 —— 只 import
  ``adapters.registry`` 而不导入实现模块时，注册表里只有 MockAdapter，会让真实 Adapter
  被误判为"不支持 dump_firmware"，plan 的回滚固件覆盖率直接失真。
* ``Layout`` 的 root 由调用方**显式**给出（CLI 与 GUI 都经 ``build_context(workspace=...)``）；
  缺省值只有一处 —— ``firmware_manager.paths.default_workspace_root`` 算出的「与配置目录平级」那个 ``workspace/``。凭空造 root 会把备份/日志/锁静默散落到错误位置。
"""

from __future__ import annotations

from pathlib import Path

import click

from ..config import Settings, load_settings
from ..constants import ErrorCode
from ..core.models.host import Host
from ..database.engine import Database
from ..database.repository import Repository
from ..errors import FwManagerError
from ..firmware_repo.repository import FirmwareRepository
from ..inventory.loader import InventoryDocument, InventoryLoader
from ..paths import Layout, default_workspace_root

__all__ = ["AppContext", "build_context", "exit_code_for_error", "workspace_option"]


def _file_stamp(path: Path) -> tuple[int, int] | None:
    """文件的 ``(mtime_ns, size)``；不存在或读不到返回 ``None``。

    与 ``firmware_repo.manifest_index`` / ``repository`` 的 ``_index_stamp`` 同一手法 ——
    每层缓存各记自己那份文件的戳记，不共用一个工具：守的是不同文件、不同生命周期。

    精度就是 ``mtime_ns``：同一时间戳刻度内**长度又完全相同**的就地改写理论上漏判
    （清单编辑器 / Excel 导入 / 手工保存都会改长度或换时间戳）。不读内容做哈希是
    刻意的 —— 缓存的意义就是不重复读盘，与 manifest 清单的守卫保持同一精度。
    """
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


class AppContext:
    """一次 CLI 调用期间的服务容器（**惰性**建连，避免 `--help` 也去连数据库）。"""

    def __init__(self, *, settings: Settings, layout: Layout, settings_path: Path) -> None:
        self.settings = settings
        self.layout = layout
        self.settings_path = settings_path
        self._db: Database | None = None
        self._repo: Repository | None = None
        #: **按清单路径分键**的缓存（见 inventory()）—— 与 _firmware_repos 同理：
        #: 单槽缓存一旦配上“AppContext 被真正缓存”，就变成“换了清单还读旧的”。
        #: 值里的戳记是**第二重**守卫：路径没变、内容被就地改写也必须失效（见 inventory()）。
        self._inventories: dict[Path, tuple[tuple[int, int] | None, InventoryDocument]] = {}
        self._inventory_warnings: tuple[str, ...] = ()
        #: **按仓库根分键**的固件仓库缓存（见 :meth:`firmware_repo_at`）。
        self._firmware_repos: dict[Path, FirmwareRepository] = {}
        #: 最近一次请求的仓库实例（``JobOrchestrator`` 直接读这个私有字段，勿删）。
        self._firmware_repo: FirmwareRepository | None = None
        #: 状态推进的旁路观察点（GUI 注入；CLI 恒为 ``None``）。
        #: 放在上下文上而不是 StateManager 构造参数里：``state()`` 每台设备都要新建一次，
        #: 观察点由调用方在装配期挂一次即可，不必逐个 Task 透传。
        self.on_transition = None
        #: 远端命令记录的接收点（GUI 注入；CLI 恒为 ``None``）。
        self.on_remote_command = None

    # ---------------- 基础设施 ----------------
    @property
    def db(self) -> Database:
        if self._db is None:
            self._database_path().parent.mkdir(parents=True, exist_ok=True)
            self._db = Database(self._database_path(), self.settings)
            self._db.create_all()
        return self._db

    @property
    def repo(self) -> Repository:
        if self._repo is None:
            self._repo = Repository(self.db)
        return self._repo

    def _database_path(self) -> Path:
        declared = Path(self.settings.database.path)
        # 相对路径锚定在 workspace 根下：CLI 可能在任意 cwd 被调用，
        # 按 cwd 解析会让"同一个 Job"在不同目录下看到不同的库。
        if declared.is_absolute():
            return declared
        return self.layout.root / declared

    def state(self):
        """StateManager（延迟导入：它牵到 database + core.state 一整条链）。

        传入 ``layout`` 是有意的：执行期每次状态推进都会原子写一份设备级
        ``progress.json``，GUI 据此在整批执行期间看到每台设备的实时状态，
        而不必去读正在被高频写入的 SQLite（§23）。
        """
        from ..core.state.state_manager import StateManager

        manager = StateManager(
            repo=self.repo,
            settings=self.settings,
            layout=self.layout,
            on_transition=self.on_transition,
        )
        manager.remote_recorder = self.on_remote_command
        return manager

    def close(self) -> None:
        """释放本次装配占用的资源（engine + 连接池 + SQLite 文件句柄）。

        边界放在装配点而不是 GUI 里：谁 new 的 Database 谁负责 dispose。CLI 是短命
        进程、退出即回收，所以 CLI 侧不强制调用；GUI 会在**切换配置**与**关窗**时调用
        （P0-2：旧实现每次 build_context 都覆盖 self._ctx，旧 engine 连同连接池从不释放）。

        幂等；关掉之后 ``ctx.db`` 会惰性重开一个库（不会返回已 dispose 的引擎）。
        """
        database, self._db = self._db, None
        # 一起清掉：否则 ``ctx.repo`` 仍返回一个绑在旧 Database 上的 Repository，
        # 而 ``ctx.db`` 已经换成了新对象 —— 半死的上下文比没有缓存更难查。
        self._repo = None
        self._firmware_repos.clear()
        self._firmware_repo = None
        self._inventories.clear()
        if database is not None:
            database.dispose()

    # ---------------- 数据来源 ----------------
    def inventory(self, path: Path) -> InventoryDocument:
        """按 path 取清单 —— **按 (路径, 文件戳记) 分键**（理由同 firmware_repo_at）。

        旧实现只在首次调用时加载、此后忽略入参。以前 AppContext 每次重建，掩盖了
        这一点；P0-2 把 AppContext 真正缓存之后，用户在界面上换了清单文件仍会读到旧
        清单 —— 症状是“改了没反应”，比报错难查得多。

        **只按路径分键还不够**（2026-10-16 现场）：界面进程活着的期间，清单会被
        「主机清单」编辑器 / Excel 导入 / 手工编辑**就地改写** —— 路径没变、内容全换。
        典型现场：11:43:47 才补上的 ``bmc_address``，11:45:53 启动的 Job 仍读不到，
        于是「断电冷启动」判"未配置 BMC 地址"、退回被控机 KCS，最后以一个现场看不懂
        原因的 ``TOOL_MISSING`` 收尾。所以缓存值一并记下文件的 ``(mtime_ns, size)``，
        戳记不同即视为换了一份清单（与 ``firmware_repo`` 守 manifest 清单同一手法）。
        """
        key = Path(path)
        stamp = _file_stamp(key)
        cached = self._inventories.get(key)
        # ``stamp is None``（文件读不到）时**不认缓存**：让它走一次真正的 load，
        # 由 InventoryLoader 报"主机清单不存在"这类照着能做的原因，而不是继续拿旧文档。
        if cached is not None and stamp is not None and cached[0] == stamp:
            return cached[1]
        document = InventoryLoader(key).load()
        self._inventories[key] = (stamp, document)
        return document

    def hosts_of(self, document: InventoryDocument, *, selected: list[str]) -> list[Host]:
        """按 ``--hosts`` 子集筛选**启用**主机。

        未知 host_id 直接报错而非静默忽略：把 `srv021` 敲成 `srv012` 时静默忽略会让
        运维以为"只刷了 1 台"，实际范围与预期不符 —— 批量操作里的静默是危险的。
        """
        enabled = [host for host in document.hosts if host.enabled]
        if not selected:
            return enabled
        by_id = {host.id: host for host in enabled}
        unknown = sorted(set(selected) - set(by_id))
        if unknown:
            known = ", ".join(sorted(by_id)) or "(无)"
            msg = f"--hosts 指定的主机不在清单中或未纳管：{unknown}；清单内可用：{known}"
            raise click.UsageError(msg)
        return [by_id[host_id] for host_id in selected]

    def firmware_repo_at(self, root: Path) -> FirmwareRepository:
        """按 ``root`` 取固件仓库 —— **按仓库根分别缓存**。

        旧实现只在**首次**调用时建仓库，此后**忽略入参**直接返回那一个。后果：用户在
        界面上改了固件目录后，后续 ``firmware_repo_at(新目录)`` 仍返回旧目录的仓库 ——
        界面按旧清单显示、计划按旧仓库匹配，而用户已经换了仓库。

        分键缓存后：换目录会新建仓库（正确），同一目录仍只扫一次全仓（不回退到反复
        ``load_all`` 的旧开销）。``_firmware_repo`` 保留为"最近一次请求的仓库"，
        供 ``JobOrchestrator._make_runner``（直接读私有字段）取用。
        """
        key = Path(root)
        cached = self._firmware_repos.get(key)
        if cached is None:
            from ..adapters.registry import ensure_adapters_loaded

            ensure_adapters_loaded()
            cached = FirmwareRepository(key, settings=self.settings)
            self._firmware_repos[key] = cached
        self._firmware_repo = cached
        return cached


def build_context(settings_file: Path, *, workspace: Path | None = None) -> AppContext:
    """从 ``--settings`` + ``--workspace`` 组装上下文。

    产物根必须**显式**给出（``--workspace``，缺省为
    ``<settings 所在目录>/../workspace`` —— **与配置目录平级，不在 config/ 里**），
    绝不凭空造一个 —— 凭空默认会把 backup/logs/locks 散落到意外位置，
    事后无法判断"这份回滚固件属于哪台主控的哪次执行"。
    """
    path = Path(settings_file)
    try:
        settings = load_settings(path)
    except FwManagerError as exc:
        raise click.ClickException(str(exc)) from exc

    root = Path(workspace) if workspace is not None else default_workspace_root(path)
    return AppContext(settings=settings, layout=Layout(root=root), settings_path=path)


workspace_option = click.option(
    "--workspace",
    "workspace",
    type=click.Path(file_okay=False, path_type=Path),
    help="产物根目录（backup/logs/reports 的家；默认 <settings 目录>/../workspace，与 config 平级）",
)


def exit_code_for_error(code: ErrorCode | None) -> int:
    """错误码 → 进程退出码（§21.1：硬阻断与需人工介入项必须非零退出，供 CI 判据）。"""
    from ..constants import EXIT_ERROR, EXIT_MANUAL_INTERVENTION

    if code is None:
        return EXIT_ERROR
    # 注意：``ROLLBACK_FAILED`` 是 FinalState 而非 ErrorCode（§13.3 / §19.3 是两套字典），
    # 回滚失败在错误码层的对应项是 ROLLBACK_PRECHECK_FAILED / ROLLBACK_VERIFY_MISMATCH。
    manual = {
        ErrorCode.DEVICE_LOST,
        ErrorCode.HOST_UNREACHABLE,
        ErrorCode.ROLLBACK_VERIFY_MISMATCH,
        ErrorCode.ROLLBACK_PRECHECK_FAILED,
        ErrorCode.CONFIG_DRIFT,
    }
    return EXIT_MANUAL_INTERVENTION if code in manual else EXIT_ERROR
