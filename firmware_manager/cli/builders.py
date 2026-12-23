"""执行编排装配层 —— 把"计划条目"翻译成"可执行的 Job + Task"。

**为什么单独一层而不是塞进 CLI 命令体**：``plan`` / ``upgrade`` / ``rollback``
三条命令都需要同一套映射规则（条目 → Task 快照字段、计划动作 → 执行或跳过、
发现范围 → 范围留痕）。把它写进命令体会破坏"CLI 只做调用与展示"的边界，
也会让 GUI 不得不重新实现一遍同样的翻译（§6：GUI / CLI 共用一个 Core）。

本模块只做**翻译与装配**，不做业务判定 —— 哪些设备该刷、能不能刷、失败了怎么回滚，
全部由 :class:`~firmware_manager.core.planner.planner.UpgradePlanner` 与
:class:`~firmware_manager.core.executor.runner.TaskRunner` 决定。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from ..constants import PlanAction, TaskFsmState
from ..identity import build_task_id
from .context import AppContext

__all__ = [
    "JOB_STATUS_RUNNING",
    "Snapshot",
    "build_tasks_from_plan",
    "operator_name",
    "plan_task_from_entry",
    "repo_hash_of",
    "snapshot_of",
    "stamp_reboot_choice",
    "tasks_executable",
    "utcnow",
]


#: Job 标记为"已开始执行"的聚合态取值（``JobStatus.RUNNING`` 的字面值）。
JOB_STATUS_RUNNING = "RUNNING"


@dataclass(frozen=True, slots=True)
class Snapshot:
    """一次发现的范围与结果（计划范围留痕与 ``snapshot_hash`` 的唯一来源）。"""

    hosts: tuple[object, ...]
    devices: tuple[object, ...]
    failures: tuple[tuple[str, str], ...] = ()  # (host_id, 说明)

    @property
    def devices_total(self) -> int:
        return len(self.devices)


def snapshot_of(ctx: AppContext, *, hosts: list, discover: bool = True) -> Snapshot:
    """对目标主机执行只读发现（失败主机逐台登记，不整体中断）。

    **不做"全部失败即退出"的判定**：那是 ``scan`` 命令的 CI 契约。``plan`` 需要的
    是"能匹配多少就规划多少" —— 把两者混在一处会让 ``plan`` 在部分机房断网时
    无法出计划，而运维恰恰需要那份计划来判断"剩下的机器该刷什么"。

    ``discover=False`` 时改读库内已知设备（``--from-inventory`` 之类的离线规划路径），
    此时发现快照的语义是"上一次已知状态"，计划里的 ``snapshot_hash`` 仍需
    ``upgrade`` 期的一致性校验来兜底（§11.3 ⑤）。
    """
    if not discover:
        cached: list[object] = []
        for host in hosts:
            cached.extend(ctx.repo.devices_of(host.id))
        return Snapshot(hosts=tuple(hosts), devices=tuple(cached))

    from concurrent.futures import ThreadPoolExecutor, as_completed

    from ..constants import ErrorCode
    from ..core.discovery.engine import DiscoveryEngine
    from ..core.models.adapter_result import AdapterResult

    found_all: list[object] = []
    failures: list[tuple[str, str]] = []

    def _discover(host):
        """单台发现：任何异常都收敛成一条失败结果，绝不让一台带走整批。

        ``plan`` 的语义本就是"能匹配多少就规划多少"（见函数 docstring）：
        某台机器在 ``to_devices`` 因身份非法抛错时，串行实现会让整份规划崩掉，
        这里把它收敛成该主机的失败项，其余主机照常出计划。
        """
        try:
            return DiscoveryEngine(host=host, settings=ctx.settings).discover()
        except Exception as exc:
            return AdapterResult.failed(
                ErrorCode.DEVICE_NOT_FOUND,
                f"发现主机 {host.id} 时异常：{exc}",
            )

    # 并发按 execution.max_hosts 上界：与「扫描 / 固件传送」同一并发口径（I/O 密集）。
    max_workers = min(len(hosts), max(int(ctx.settings.execution.max_hosts or 10), 1))
    results: dict[str, object] = {}
    if hosts:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(_discover, host): host for host in hosts}
            for future in as_completed(futures):
                host = futures[future]
                results[host.id] = future.result()

    # 按主机原始顺序聚合与入库：发现快照的 devices/failures 次序须与串行规划逐条一致，
    # 且 DB 写入留在调用线程（避免多线程并发触碰同一 repo 连接）。
    for host in hosts:
        result = results[host.id]
        found = list(result.payload.get("devices", []))
        if not found:
            failures.append((host.id, result.message or result.status.value))
        found_all.extend(found)
        ctx.repo.upsert_host(host)
        if found:
            ctx.repo.upsert_devices(found)
    return Snapshot(hosts=tuple(hosts), devices=tuple(found_all), failures=tuple(failures))


def tasks_executable(document) -> list:
    """计划中**真正需要动手**的条目（``action == UPGRADE``），保持计划内既有顺序。

    其余动作是计划对运维的**结论**（不可匹配 / 无适配器 / 歧义阻断）；
    把它们塞进执行集会让报告里出现一堆"什么也没做"的 Task，掩盖真正待处置的项。
    跳过项由计划文件自身承担留痕（§11.2 计划即依据）。
    """
    return [entry for entry in document.plans if entry.action is PlanAction.UPGRADE]


def plan_task_from_entry(
    *,
    job,
    entry,
    device,
    seq: int,
    operator: str,
    reboot_required: bool = False,
    is_boot_device: str | None = None,
):
    """计划条目 → Task（把发现快照固化进 Task，断点恢复不得依赖重算，§13.2）。

    ``device`` 缺失时仍生成 Task：发现与计划之间设备掉线是常态，必须留下
    "这台设备在计划里、但执行时已不可见"的证据，而不是让它在库里凭空消失
    （那会让报告的 ``devices_total`` 与计划对不上）。

    ``task_id`` 序号在**主机内**连续（``TASK-001`` 起）：``task_id`` 只在 Job 内唯一
    （全局唯一性由 ``(job_id, task_id)`` 复合键保证，§23），按主机分段让日志里
    的 ``TASK-003`` 能直接读作"本机第 3 台"。

    ``reboot_required`` **由调用方按操作员的选择传入**（计划条目
    ``reboot_after_upgrade``）。``Device`` 没有这个字段、Manifest 上的同名字段
    只用于计划期的风险分级 —— **执行期不读它**：重启与否是操作员的决定，
    任何"按固件声明自动重启"的路径都会让「选不重启」形同虚设。

    ``is_boot_device`` 同理由调用方给出：同卡多控制器合并后（§11.3，2026-09-30），
    这一项要按**整卡**取最坏值（卡上有一个控制器承载启动盘，整张卡就按启动盘对待），
    而不是只看主控制器的取值。缺省时才回落到 ``device`` 自身。

    **组件按 components 逐条抄入，不读单值视图**（组件同升，2026-10-15）：
    计划条目上的 ``current_version`` / ``target_version`` / ``component`` /
    ``firmware_id`` / ``firmware_sha256`` 是**派生只读视图**，CPLD + 固件同升的条目上
    它们会**抛异常**（多组件下单值无意义，见 ``UpgradePlanEntry._sole_component``）。
    若这里仍按旧的单值口径读，双组件条目一进执行期就崩——且即便不崩也只会把
    两个组件塌成一个，丢掉另一半的包与目标版本。故按 ``entry.components`` 展开成
    逐组件的 :class:`TaskComponent`，顺序（CPLD → 固件）与计划同源、原样带入。
    """
    from ..core.models.task import TaskComponent, UpgradeTask

    components = tuple(
        TaskComponent(
            component=item.component,
            current_version=item.current_version,
            # ``original_version`` 是回滚比对的**基线**，只能在计划期锁定：
            # 设备一旦被刷过，任何"重算原版本"的尝试都会得到升级后的值。
            original_version=item.current_version,
            target_version=item.target_version,
            manifest_id=item.manifest_id,
            image_sha256=item.image_sha256,
        )
        for item in entry.components
    )

    return UpgradeTask(
        task_id=build_task_id(seq),
        job_id=job.job_id,
        host_id=entry.host_id,
        device_id=entry.device_id,
        state=TaskFsmState.PENDING,
        pci_address=entry.pci_address,
        serial=entry.serial,
        controller_alias=entry.controller_alias,
        controller_mode=entry.controller_mode,
        card_members=entry.card_members,
        is_boot_device=(
            is_boot_device
            if is_boot_device is not None
            else (device.is_boot_device if device is not None else "unknown")
        ),
        components=components,
        adapter=(device.adapter if device is not None else None),
        reboot_required=bool(reboot_required),
        rollback_class=entry.rollback_class,
        rollback_path=entry.rollback_path,
        rollback_version=entry.rollback_version,
        rollback_artifact=entry.rollback_artifact,
        plan_action=entry.action,
        order_hint=entry.order_hint,
        risk_level=entry.risk_level,
        operator=operator,
    )


#: 启动盘状态的最坏序（§17.3：``unknown`` 按 ``yes`` 处理，故排在 ``no`` 之前）。
_BOOT_SEVERITY = ("yes", "unknown", "no")


def card_boot_state(entry, by_device: dict) -> str:
    """同卡成员的启动盘状态取**最坏**（``yes`` > ``unknown`` > ``no``）。

    卡上只要有一个控制器承载启动盘，整张卡都按启动盘对待 —— 这一项同时决定
    §16.2 的执行排序（启动盘最后）与 §17.3 的重启风险分级，取乐观值会让
    "先刷非启动盘"的安全约束在这张卡上失效。

    查不到任何成员设备时返回 ``unknown``（与 ``Device`` 的缺省一致，保守）。
    """
    for candidate in _BOOT_SEVERITY:
        for member in entry.verified_members():
            device = by_device.get(member.device_id)
            if device is not None and device.is_boot_device == candidate:
                return candidate
    return "unknown"


def build_tasks_from_plan(
    ctx: AppContext,
    *,
    job,
    document,
    devices: list,
    operator: str,
    force_reason: str | None = None,
    force_operator: str | None = None,
) -> list:
    """按主机把计划的可执行子集翻译为 Task 并落库（每台主机内 ``TASK-001`` 起）。

    ``order_hint`` 原样带入：执行顺序由计划期（§11.4 风险与依赖）确定，
    执行器不得重排 —— 否则"先刷非启动盘"这类安全约束会在运行时被悄悄破坏。

    **重启与否只取计划条目上的 ``reboot_after_upgrade``**（操作员在第 2 步的必选
    "机器是否重启"，GUI 生成计划时逐产品盖章）。**没有 Manifest 兜底**：那会让
    "选不重启"在固件声明 ``reboot_required: true`` 时被静默推翻。
    字段为 ``None``（老计划 / CLI 未给）时按 ``False`` 处理并留一条说明，
    因为执行器不读 Manifest，这里也没有第二个来源可查。

    **本机只要有任一张卡选了「不重启」，整台机器都不重启**（2026-10-09 用户口径，
    见 :mod:`firmware_manager.core.planner.reboot_policy`）。裁决在
    ``UpgradePlanner.build_document`` 已做过一次，这里**再判一次**：执行期读到的
    计划文件可能是手工编辑的、或是本规则落地**之前**生成的 —— 那些文件的条目上
    仍留着"同机另一张卡要重启"。只靠生成期裁决，等于把这条规则交给"计划够新"。
    """
    from ..core.planner.reboot_policy import apply_host_reboot_policy

    entries = apply_host_reboot_policy(list(document.plans))
    by_device = {getattr(device, "device_id", ""): device for device in devices}
    hosts_of_plan: list[str] = []
    for entry in entries:
        if entry.host_id not in hosts_of_plan:
            hosts_of_plan.append(entry.host_id)

    tasks: list = []
    for host_id in hosts_of_plan:
        seq = 0
        for entry in entries:
            if entry.host_id != host_id or entry.action is not PlanAction.UPGRADE:
                continue
            seq += 1
            # 唯一口径：操作员的显式选择。``None`` = 计划没盖章（老计划 / CLI 未给），
            # 按"不重启"执行 —— 绝不回落到 Manifest，否则"选不重启"会被固件声明推翻。
            reboot_flag = bool(entry.reboot_after_upgrade)
            task = plan_task_from_entry(
                job=job,
                entry=entry,
                device=by_device.get(entry.device_id),
                seq=seq,
                operator=operator,
                reboot_required=reboot_flag,
                # 同卡多控制器合并后按整卡取最坏值（§11.3，2026-09-30）。
                is_boot_device=card_boot_state(entry, by_device),
            )
            if force_reason is not None:
                task = task.model_copy(
                    update={
                        "forced": True,
                        "force_reason": force_reason,
                        "forced_by": force_operator or operator,
                    }
                )
            ctx.repo.save_task(task)
            tasks.append(task)
    return tasks


def repo_hash_of(repo) -> str:
    """固件仓库内容指纹（计划一致性检查的锚点，§11.2）。"""
    return repo.repo_hash()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def stamp_reboot_choice(entries, *, reboot_after: bool) -> list:
    """把操作员的「机器是否重启」盖到**每一条**计划条目上（执行期的唯一口径）。

    计划条目上的 ``reboot_after_upgrade`` 是执行期读的**唯一**重启依据
    （``build_tasks_from_plan`` → Task 的 ``reboot_required`` → ``_reboot_decision``；
    TaskRunner 不读 Manifest 的同名字段）。

    GUI 在"第 2 步"的表格里逐产品盖章；CLI 没有那张表，由 ``--reboot/--no-reboot``
    显式给出。写成一处是因为**两个命令都得盖章** —— 漏一处，那条路径上的
    "需重启才生效"的固件就永远激活不了，而症状（刷完版本没变）要到刷写窗口才暴露。
    """
    return [
        entry.model_copy(update={"reboot_after_upgrade": bool(reboot_after)}) for entry in entries
    ]


def operator_name() -> str:
    """操作系统账号 + 主控主机名（§13.1：多主控并存时定位"谁刷的"）。

    只取"账号@主机名"而不含密码/密钥路径 —— 审计字段会进 SQLite 与报告，
    泄漏凭据形态的信息等于把攻击面写进了可转发的产物。
    """
    from getpass import getuser
    from socket import gethostname

    return f"{getuser()}@{gethostname()}"
