"""SQLite 引擎与 PRAGMA（PRD §23）——**WAL 模式 + busy_timeout** 是硬要求。

默认多主机并行（§16），高频写入 ``TaskEvent`` 易触发 ``database is locked``。治法：

1. ``journal_mode=WAL`` —— 读不阻塞写、写不阻塞读；
2. ``busy_timeout`` —— 遇写锁时等待而非立刻报错；
3. **每线程独立连接**（``scoped_session`` 默认按线程作用域）或写入队列；
4. Job/Task 状态更新与高频事件日志**批量提交**，降低锁竞争。

``synchronous=NORMAL`` 在 WAL 下兼顾耐久与吞吐（崩溃一致性由 WAL 保证）；
``foreign_keys=ON`` 让 §23 的外键关系真正生效（SQLite 默认关闭）。
"""

from __future__ import annotations

import functools
from pathlib import Path
from typing import Any, Final

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session, scoped_session, sessionmaker

from ..config import Settings
from ..constants import DEFAULT_DB_BUSY_TIMEOUT_MS

__all__ = ["Database", "build_engine", "configure_pragmas", "resolve_pool_sizes"]


def configure_pragmas(
    dbapi_connection: Any, connection_record: Any, *, busy_timeout_ms: int
) -> None:
    """每次新建 DBAPI 连接时施加 PRAGMA（连接级设置，不能只设一次）。"""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA temp_store=MEMORY")
    finally:
        cursor.close()


#: 主机工作线程之外的常驻 DB 使用方（GUI 主线程、保留策略、崩溃恢复扫描、
#: 重启/重扫池、进度旁路）。它们不参与 execution.max_hosts 计数，但同样各占
#: 一条连接，池容量必须显式留出，否则一个大 Job 跑起来后 GUI 一次查询就得排队。
_POOL_HEADROOM: Final[int] = 5

#: 瞬时峰值允许临时超出的连接数（max_overflow）：超出 pool_size 时临时新建，
#: 用完立即归还，不常驻。与 _POOL_HEADROOM 分开，避免把常驻容量抬得过高。
_POOL_OVERFLOW: Final[int] = 5


def resolve_pool_sizes(max_hosts: int) -> tuple[int, int]:
    """按 execution.max_hosts 推导 SQLite 连接池容量，返回 (pool_size, max_overflow)。

    **为什么必须显式化**（缺陷 3 / B3-15）：create_engine 对文件型 SQLite 默认走
    QueuePool（pool_size=5 + max_overflow=10，共 15 条）。而执行期是**主机并行**
    （§16），每台主机的工作线程各占一条连接；max_hosts 默认 10，再叠加不参与该计数的
    GUI 主线程、保留策略、崩溃恢复扫描与重启/重扫池，默认 15 条并不富余 —— 读路径只要
    有一次没结束事务、没归还连接，池就会被耗干，症状是随机的
    QueuePool limit ... overflow reached。

    取值依据：

    * pool_size = max_hosts（每台主机一条常驻）+ _POOL_HEADROOM（旁路线程数）；
    * max_overflow = _POOL_OVERFLOW（执行期瞬时峰值，用完即还）。

    max_hosts 由 ExecutionSettings 校验为 1..500，这里再兜底一次，避免传入 0 / 负数时
    建出容量为 0 的池。
    """
    hosts = max(int(max_hosts), 1)
    return hosts + _POOL_HEADROOM, _POOL_OVERFLOW


def build_engine(
    db_path: Path,
    *,
    busy_timeout_ms: int = DEFAULT_DB_BUSY_TIMEOUT_MS,
    echo: bool = False,
    pool_size: int | None = None,
    max_overflow: int | None = None,
    pool_timeout: int | None = None,
) -> Engine:
    """建引擎并挂 PRAGMA 监听器（每连接生效）。

    pool_size / max_overflow / pool_timeout 为 None 时沿用 SQLAlchemy 默认值；
    生产路径由 Database 按 resolve_pool_sizes 显式传入（见其说明），
    测试里可显式调小以验证读路径确实归还连接。
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pool_kwargs: dict[str, Any] = {}
    if pool_size is not None:
        pool_kwargs["pool_size"] = int(pool_size)
    if max_overflow is not None:
        pool_kwargs["max_overflow"] = int(max_overflow)
    if pool_timeout is not None:
        pool_kwargs["pool_timeout"] = int(pool_timeout)
    engine = create_engine(
        f"sqlite:///{path}", echo=echo, future=True, pool_pre_ping=True, **pool_kwargs
    )
    handler = functools.partial(configure_pragmas, busy_timeout_ms=busy_timeout_ms)
    event.listen(engine, "connect", handler)
    return engine


class Database:
    """引擎 + 每线程 Session 作用域（多主机并行写的正确姿势）。"""

    def __init__(
        self,
        db_path: Path,
        settings: Settings,
        *,
        pool_size: int | None = None,
        max_overflow: int | None = None,
        pool_timeout: int | None = None,
    ) -> None:
        """按 ``execution.max_hosts`` 显式设定连接池（见 :func:`resolve_pool_sizes`）。

        三个池参数为 ``None`` 时走本类推导值；只有测试会显式传入更小的值来做压力断言
        （验证读路径归还连接，缺陷 3 / B3-15）。
        """
        self._path = Path(db_path)
        self._settings = settings
        derived_size, derived_overflow = resolve_pool_sizes(settings.execution.max_hosts)
        self._engine = build_engine(
            self._path,
            busy_timeout_ms=settings.database.busy_timeout_ms,
            pool_size=derived_size if pool_size is None else pool_size,
            max_overflow=derived_overflow if max_overflow is None else max_overflow,
            pool_timeout=pool_timeout,
        )
        self._session_factory = sessionmaker(bind=self._engine, expire_on_commit=False, future=True)
        self._scoped = scoped_session(self._session_factory)

    @property
    def engine(self) -> Engine:
        return self._engine

    @property
    def path(self) -> Path:
        return self._path

    def session(self) -> Session:
        """当前线程的 Session（线程隔离，避免跨线程共享连接）。"""
        return self._scoped()

    def create_all(self) -> None:
        """建表（含 §23 唯一约束）+ 给旧库补新增列。

        项目不带 Alembic（迁移只有"加列"这一种形态），故这里做一次轻量对齐：
        ``create_all`` **不会**给已存在的表补列，缺列的旧库会在首次查询时抛
        ``no such column`` —— 现场表现就是"升级完这版工具，原来能用的库打不开了"。
        只做加法（``ADD COLUMN``）且带默认值，对旧数据无损。
        """
        from .orm import Base

        Base.metadata.create_all(self._engine)
        self._ensure_columns()
        self._ensure_indexes()

    #: 旧库需要补齐的列：``表 → {列名: DLL 片段}``。只增不减，列默认值必须与 ORM 一致。
    _ADDED_COLUMNS: Final[dict[str, dict[str, str]]] = {
        "upgrade_jobs": {"host_reboot_after": "BOOLEAN NOT NULL DEFAULT 0"},
        # 同卡控制器清单（§11.3，2026-09-30）：老库里的 Task 没有这一列，
        # 补成可空 TEXT 即可 —— 空值在执行期等价于"只校验自己"，与老行为一致。
        "upgrade_tasks": {
            "card_members_json": "TEXT",
            # 逐组件快照与进度（组件同升，2026-10-15）：老库补成可空 TEXT。
            # NULL = 历史行 —— 读取侧回落旧列，行为与本次改动之前一致。
            "components_json": "TEXT",
        },
        # BMC 用户名（2026-10-14，非敏感）：旧库补列即可；bmc_password 不落库，
        # 因此**不在**这里注册（补列机制只服务于 ORM 里真实存在的列）。
        "hosts": {"bmc_username": "VARCHAR(64)"},
        # CPLD 实测版本（组件化升级，2026-10-16）：ORM 里新增的列必须在这里登记，
        # 否则已存在的旧库缺列，首次查设备表就抛 no such column: devices.cpld_version
        # —— 现场表现是「升级完这版工具，原来能用的库打不开了」。
        "devices": {"cpld_version": "VARCHAR(64)"},
    }

    def _ensure_columns(self) -> None:
        with self._engine.connect() as conn:
            for table, columns in self._ADDED_COLUMNS.items():
                existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
                if not existing:
                    continue  # 表不存在（全新库由 create_all 建好，不会走到这里）
                for name, ddl in columns.items():
                    if name not in existing:
                        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
            conn.commit()

    #: 旧库需要补齐的索引：``表 → (索引名, 列定义)``。只增不减；定义必须与 ORM 的
    #: ``Index(...)`` 一致（全新库由 create_all 自动建，这里只对**已存在的表**兜底）。
    _ADDED_INDEXES: Final[dict[str, tuple[str, str]]] = {
        "upgrade_jobs": ("ix_jobs_created", "created_at, job_id"),
    }

    def _ensure_indexes(self) -> None:
        """给旧库补 ORM 里后来新增的索引（``CREATE INDEX IF NOT EXISTS``，对数据无损）。

        与 :meth:`_ensure_columns` 同理：``create_all`` **不会**给已存在的表补索引，
        ORM 里加了 ``Index`` 而旧库没有，查询就永远吃不到 → 必须在打开时兜底。
        """
        with self._engine.connect() as conn:
            for table, (name, columns) in self._ADDED_INDEXES.items():
                existing = self._table_exists(conn, table)
                if not existing:
                    continue
                present = {row[1] for row in conn.execute(text(f"PRAGMA index_list({table})"))}
                if name not in present:
                    conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({columns})"))
            conn.commit()

    @staticmethod
    def _table_exists(conn, table: str) -> bool:
        rows = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' AND name = :name"),
            {"name": table},
        ).fetchall()
        return bool(rows)

    def assert_wal_active(self) -> str:
        """自检：确认 WAL 已生效（CI 门禁项，防被环境降级回 delete 模式）。"""
        with self._engine.connect() as conn:
            mode = conn.execute(text("PRAGMA journal_mode")).scalar_one()
        return str(mode)

    def dispose(self) -> None:
        """释放连接池与引擎（GUI 换配置 / 关窗时必须调用）。

        先 scoped_session.remove() 再 engine.dispose()，顺序不能反：只 dispose 引擎
        的话，仍挂在 scoped registry 里的 Session 会握着一个已失效的连接池，下次
        误用它就是一条难以归因的报错。幂等：SQLAlchemy 的 dispose 可重复调用。
        """
        self._scoped.remove()
        self._engine.dispose()
