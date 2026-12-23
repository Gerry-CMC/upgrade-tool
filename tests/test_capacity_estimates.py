"""批量升级能力预检与耗时估算（§16 并发 / §23 写并发）。

这两块回答现场最常问的两个问题：

* "还要多久" —— :mod:`firmware_manager.estimates`（单台 + 整批墙钟）；
* "一次刷 1000 台行不行" —— :mod:`firmware_manager.capacity`（资源体检 + 分批建议）。

估算与预检都是**给人做决定用的**，所以测试的重点不是"算得准"，而是：

1. 单调性（固件更大 / 要重启 → 耗时更长；主机更多 → 批数更多）；
2. **不能猜**（读不到内存就报"未知"，而不是编一个数字）；
3. 硬问题必须判 ``fail``（文件句柄不足、超时小于单台耗时、非 WAL）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from firmware_manager import capacity
from firmware_manager.capacity import LEVEL_FAIL, LEVEL_OK, LEVEL_WARN, preflight_capacity
from firmware_manager.estimates import (
    estimate_batch,
    estimate_device_seconds,
    format_duration,
    suggest_batches,
)

pytestmark = pytest.mark.failure_scenario

#: 未经 fixture 替换的**真**函数 —— 缓存用例必须测真实实现（autouse fixture 会把
#: ``capacity.master_io_capability`` 这个模块属性换成固定值）。
_REAL_MASTER_IO_CAPABILITY = capacity.master_io_capability

#: 未经 fixture 替换的**真**函数 —— 缓存用例必须测真实实现（autouse fixture 会把
#: ``capacity.master_io_capability`` 这个模块属性换成固定值）。
_REAL_MASTER_IO_CAPABILITY = capacity.master_io_capability


@pytest.fixture(autouse=True)
def _pinned_master_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """把主控探针钉成固定值 —— **"并发上限"必须与跑测试的这台机器无关**。

    V1.24 起建议值由主控的**实测能力**推导（见
    :func:`firmware_manager.capacity._recommended_hosts`），不钉住探针的话，
    "建议 64 台"会随开发机的核数 / 内存 / 盘速变来变去，用例就成了噪声。

    钉成 8 核 / 8 GiB 可用内存 / 句柄上限 8192 / 磁盘 10 GB/s / SQLite 10 万条每秒 ⇒
    ``min(CPU 8×8=64, 内存 1322, 句柄 2032, 磁盘 82400, SQLite 500000, 网络 107)`` = **64**，
    限制因子 = 「CPU 核数」。

    ⚠️ 磁盘 / SQLite 也要钉：``master_io_capability`` 会**真的往工作区写文件测速**，
    不钉住就等于让用例依赖开发机的盘（而且每次跑测都要写/删临时文件）。
    需要别的取值的用例在**自己**的 ``monkeypatch`` 里再覆盖一次 —— 它晚于本 fixture
    执行，因此生效。
    """
    monkeypatch.setattr(capacity, "available_memory_bytes", lambda: 8 * 1024**3)
    monkeypatch.setattr(capacity, "open_file_limit", lambda: 8192)
    monkeypatch.setattr(capacity, "cpu_count", lambda: 8)
    monkeypatch.setattr(capacity, "master_io_capability", lambda _root: (10_000_000, 100_000))


#: 固定探针下（8 核 / 网络项不成为瓶颈）算出来的并发上限 —— 多处断言共用。
PINNED_RECOMMENDED = 8 * capacity.CONCURRENT_HOSTS_PER_CORE


# ---------------------------------------------------------------------- #
# 时长格式化
# ---------------------------------------------------------------------- #
def test_format_duration_reads_like_a_person_wrote_it() -> None:
    """估算本就粗糙，不显示秒级以下精度 —— ``1 小时 1 分 3 秒`` 只会制造"很准"的错觉。"""
    assert format_duration(0) == "0 秒"
    assert format_duration(59) == "59 秒"
    assert format_duration(60) == "1 分"
    assert format_duration(95) == "1 分 35 秒"
    assert format_duration(3600) == "1 小时"
    assert format_duration(3661) == "1 小时 1 分"
    assert format_duration(90000) == "1 天 1 小时"


# ---------------------------------------------------------------------- #
# 单台 / 整批估算
# ---------------------------------------------------------------------- #
def test_estimate_grows_with_firmware_size_and_reboot(settings_path: Path) -> None:
    from firmware_manager.config import load_settings

    settings = load_settings(settings_path)
    small = estimate_device_seconds(firmware_bytes=1 * 1024 * 1024, settings=settings)
    big = estimate_device_seconds(firmware_bytes=256 * 1024 * 1024, settings=settings)
    rebooting = estimate_device_seconds(
        firmware_bytes=256 * 1024 * 1024, reboot_required=True, settings=settings
    )

    assert big.total > small.total
    assert rebooting.total > big.total
    assert small.reboot == 0 and rebooting.reboot > 0


def test_estimate_never_reports_zero_upload() -> None:
    """取不到镜像大小时上传仍按 30s 计：界面上"上传 0s"会让人以为这一步被跳过了。"""
    estimate = estimate_device_seconds(firmware_bytes=0)

    assert estimate.upload > 0
    assert estimate.total > 0


def test_batch_estimate_matches_the_scheduler_model() -> None:
    """调度模型是"主机并行、单主机内按 max_devices_per_host 并行"，
    墙钟 ≈ ``ceil(主机数 / max_hosts) × 最慢主机耗时``。"""
    batch = estimate_batch(
        per_device_seconds=[600] * 100,
        per_host_device_counts=[1] * 100,
        max_hosts=10,
        max_devices_per_host=1,
    )

    assert batch.host_count == 100
    assert batch.device_count == 100
    assert batch.waves == 10
    assert batch.longest_host_seconds == 600
    assert batch.total_seconds == 6000


def test_batch_estimate_accounts_for_devices_per_host() -> None:
    """同一台机器上两张卡串行时，这台主机就是 2 倍耗时（它是"最慢主机"）。"""
    batch = estimate_batch(
        per_device_seconds=[300, 300, 300],
        per_host_device_counts=[2, 1],
        max_hosts=10,
        max_devices_per_host=1,
    )

    assert batch.longest_host_seconds == 600
    assert batch.total_seconds == 600


def test_batch_estimate_handles_an_empty_selection() -> None:
    batch = estimate_batch(per_device_seconds=[], max_hosts=10)

    assert batch.device_count == 0
    assert batch.total_seconds == 0


def test_batch_estimate_never_reports_less_than_the_transfer_window() -> None:
    """墙钟**不能小于传输窗口** —— 并发能把等待叠起来，叠不了字节数。

    2026-10-03 现场：并发上限去掉写死的 50 之后，本机建议值变成 256 台，于是
    "1000 台 × 64 MB"算出「整批 27 分钟」，而同样这批字节在 4 MB/s 上要传
    4 小时 26 分 —— 报告自相矛盾，用户会照着一个不可能完成的窗口去排期。
    ``total_seconds`` 取 ``max(并发模型, 传输窗口)`` 之后两者才自洽。

    负向验证：把 ``max()`` 改回 ``waves × longest_host`` → 本用例红。
    """
    batch = estimate_batch(
        per_device_seconds=[405] * 1000,
        per_host_device_counts=[1] * 1000,
        max_hosts=256,
        firmware_bytes=64 * 1024 * 1024,
        network_kbps=4096,
    )

    concurrency_model = batch.waves * batch.longest_host_seconds
    assert batch.transfer_seconds > concurrency_model, "本用例需要「传输更慢」这个前提"
    assert batch.total_seconds == batch.transfer_seconds


def test_suggest_batches_never_exceeds_the_concurrency_cap() -> None:
    """每批台数不该超过并发上限 —— 那样"一批"就跑不完，分批就没意义了。"""
    batches, per_batch = suggest_batches(
        host_count=1000, max_hosts=10, recommend_hosts_per_batch=50
    )

    assert per_batch == 10
    assert batches == 100

    batches, per_batch = suggest_batches(host_count=8, max_hosts=10, recommend_hosts_per_batch=50)
    assert batches == 1
    assert per_batch == 8


# ---------------------------------------------------------------------- #
# 能力预检
# ---------------------------------------------------------------------- #
def _preflight(**overrides):
    from firmware_manager.config import Settings

    payload = {
        "host_count": 4,
        "per_host_device_counts": [1, 1, 1, 1],
        "settings": Settings(),
        "workspace_root": Path.cwd(),
        "firmware_bytes": 64 * 1024 * 1024,
        "reboot_required": False,
    }
    payload.update(overrides)
    return preflight_capacity(**payload)


def _check(report, name: str):
    return next(item for item in report.checks if item.name == name)


def test_preflight_passes_for_a_small_fleet() -> None:
    report = _preflight()

    assert report.failures == ()
    assert report.verdict.startswith("可以执行")
    assert report.estimate is not None and report.estimate.device_count == 4


def test_preflight_recommends_the_concurrency_from_master_resources() -> None:
    """预检的核心产出：**按这台主控的实测配置**给出并发上限，而不是复述用户当前设置。

    固定探针下（8 核 / 8 GiB / 句柄 8192）上限 = CPU 8×8 = 64 台，
    与用户设置的 10 台无关 —— 这正是"用户拿它去校准设置"的前提。

    ⚠️ 它是**上限**不是"建议值"（2026-10-10 用户口径：不得让用户超过它）：
    文案里不许再出现"调大到 N 台"这种把并发往极限上催的措辞。

    负向验证：① 把 ``configured_max_hosts`` 掺回 ``_recommended_hosts`` 的 caps →
    上限会变成 10，下面第一条断言立刻红；② 加回任何**写死的绝对上限**（如旧
    ``COMFORTABLE_MAX_HOSTS = 50``）→ 同样红（上限会被砍到 50）。
    """
    report = _preflight(host_count=1000, per_host_device_counts=[1] * 1000)

    assert report.recommended_max_hosts == PINNED_RECOMMENDED == 64
    assert report.limiting_factor == "CPU 核数"
    assert report.configured_max_hosts == 10, "要能读出用户当前设的是几台"
    assert "单次并发不要超过 64 台" in report.batch_line
    assert "当前设置 10 台" in report.batch_line
    # 只报"不超过"，不催用户往上加（旧文案是"主控还能再快，可调大到 64 台"）
    assert "调大到" not in report.batch_line
    assert "偏保守" not in report.batch_line
    assert "并发上限：" in report.render()
    # 明细要能复核："这个数字是按这台机器的什么配置算的"
    assert report.master_limits, "必须给出各条上限的算法明细"
    assert "主控并发上限明细" in report.render()


def test_recommendation_scales_with_the_master_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**建议值必须随主控配置变化** —— 不许有与机器无关的写死上限。

    这是用户 2026-10-03 明确要求的口径：4 核的小机器和 64 核的大机器要给出不同的建议，
    而不是都被某个常量砍到同一个数。负向验证：把 ``COMFORTABLE_MAX_HOSTS = 50``
    之类的绝对上限加回 caps → 第 3、4 条断言（16 核→128、64 核→512）立刻红。

    把任务超时放到 24h 是为了**隔离 CPU 这一项**（否则网络带宽那一项会先把大机器压住，
    测出来的就不是"随核数缩放"了）。
    """
    from firmware_manager.config import Settings

    settings = Settings(timeout={"overall_task_timeout": 86400})
    per_core = capacity.CONCURRENT_HOSTS_PER_CORE
    seen: dict[int, int] = {}
    for cores in (4, 8, 16, 64):
        monkeypatch.setattr(capacity, "cpu_count", lambda c=cores: c)
        report = _preflight(host_count=1, per_host_device_counts=[1], settings=settings)
        seen[cores] = report.recommended_max_hosts

    assert seen == {4: 4 * per_core, 8: 8 * per_core, 16: 16 * per_core, 64: 64 * per_core}
    assert seen[64] > 50, "64 核主控的建议值不该被一个 50 的常量砍掉"


def test_recommendation_accounts_for_every_master_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**六项资源都要真的参与折算** —— 缺一项就等于没考虑它。

    逐项把某一项压到最低，看限制因子是否随之切换。负向验证：从
    ``_recommended_hosts`` 里删掉任意一段（磁盘 / SQLite / 网络）→ 对应用例红。
    """
    from firmware_manager.config import Settings

    def _limiting(**overrides):
        for name, value in overrides.items():
            monkeypatch.setattr(capacity, name, value)
        report = _preflight(host_count=1, per_host_device_counts=[1])
        return report.limiting_factor, report.recommended_max_hosts

    # 磁盘：1 MB/s × 单台耗时 ÷ 每设备 48 MB ⇒ 只有几台
    assert _limiting(master_io_capability=lambda _root: (1024, 100_000))[0] == "主控磁盘写带宽"
    # SQLite：10 条/秒 × 轮询 5s = 50 台（低于 CPU 的 64 台）
    assert _limiting(master_io_capability=lambda _root: (10_000_000, 10))[0] == "SQLite 写入能力"
    # 内存：512 MB ⇒ 42 台
    assert _limiting(available_memory_bytes=lambda: 512 * 1024 * 1024)[0] == "主控可用内存"
    # CPU：2 核 ⇒ 16 台
    assert _limiting(cpu_count=lambda: 2)[0] == "CPU 核数"
    # 网络：把任务超时压到 400s（单台其它阶段 375s，只剩 25s 给上传，30s 传不完）⇒ 1 台
    monkeypatch.setattr(capacity, "cpu_count", lambda: 8)
    monkeypatch.setattr(capacity, "master_io_capability", lambda _root: (10_000_000, 100_000))
    report = _preflight(
        host_count=1,
        per_host_device_counts=[1],
        settings=Settings(timeout={"overall_task_timeout": 400}),
    )
    assert report.limiting_factor == "网络带宽"
    assert report.recommended_max_hosts == 1


def test_preflight_batches_follow_the_recommendation_not_the_current_setting() -> None:
    """分批与墙钟预估都按**并发上限**算。

    预检的用法是"看建议 → 去设置里改 → 执行"，所以它给出的应该是采纳建议之后的样子；
    按用户此刻还没改的 10 台算，会让"建议 64 台"和"分 100 批"互相打架。
    """
    report = _preflight(host_count=1000, per_host_device_counts=[1] * 1000)

    assert report.hosts_per_batch == report.recommended_max_hosts == PINNED_RECOMMENDED
    assert report.batches == 16  # ceil(1000 / 64)
    assert report.estimate is not None
    assert report.estimate.max_hosts == PINNED_RECOMMENDED
    assert report.estimate.waves == 16
    assert "分批建议" in report.render()


def test_preflight_warns_when_the_current_setting_exceeds_the_recommendation() -> None:
    """设置**大于**上限才是风险（SSH 会话风暴 / 写锁竞争），要给出"调到不超过 N 台"的指引。"""
    from firmware_manager.config import Settings

    report = _preflight(
        host_count=100,
        per_host_device_counts=[1] * 100,
        settings=Settings(execution={"max_hosts": 200}),
    )

    ceiling = _check(report, "单主控并发上限")
    assert ceiling.level == LEVEL_WARN
    assert f"超过这台主控可承受的 {PINNED_RECOMMENDED} 台" in ceiling.message
    assert f"不超过 {PINNED_RECOMMENDED} 台" in ceiling.advice
    # 建议值本身不受用户设置影响；「并发度」只报规模，不因设置偏大而告警（那是 ③ 的活）
    assert report.recommended_max_hosts == PINNED_RECOMMENDED
    assert _check(report, "并发度").level == LEVEL_OK


def test_preflight_does_not_warn_when_the_setting_is_simply_conservative() -> None:
    """设置比上限小只是慢一点，不该当成"注意项"吓人；而且**不许催用户往上加**。

    这是 2026-10-10 用户口径的直接后果：本次只有 4 台，当前设置 10 台已经够，
    正确回答是"不用改"，不是"主控还能再快，可调大到 64 台"。
    """
    report = _preflight(host_count=4, per_host_device_counts=[1] * 4)

    assert _check(report, "并发度").level == LEVEL_OK
    assert _check(report, "单主控并发上限").level == LEVEL_OK
    assert "不用改" in report.concurrency_advice
    assert f"调大到 {PINNED_RECOMMENDED} 台" not in report.concurrency_advice
    assert report.warnings == ()


def test_preflight_never_tells_the_user_to_go_above_the_ceiling() -> None:
    """**不许把并发往极限上催** —— 2026-10-10 用户口径的直接回归护栏。

    用户原话（对着弹窗截图）："建议单次并发……，请重新组织语言，使用户不得超过该建议值。"
    截图里那个场景是**本次只有 3 台、上限 108 台、当前设置 10 台**，而旧文案写的是
    "主控还能再快，可到「参数设置」把「同时刷几台机器」调大到 108 台" ——
    对 3 台机器的批次这句话既没用（并发不可能超过 3），又危险：用户会照着填 108，
    之后换一批几百台的机器就直接贴着主控极限跑（SSH 会话风暴 / SQLite 写锁竞争）。

    三条判据（**整体**扫，不是只扫某一句 —— 数字可能出现在 batch_line / verdict /
    checks / render 的任何一处）：
    ① 不出现"调大到 N 台"这类催命措辞；
    ② 凡"设到 / 调到 / 改为 / 不超过 N 台"里的 N，一律 ≤ 上限；
    ③ 本次规模远小于上限时，结论必须是"不用改"，而不是给一个更大的数字。
    """
    report = _preflight(host_count=3, per_host_device_counts=[1, 1, 1])
    ceiling = report.safe_max_hosts
    assert ceiling > 3, "探针要算出明显大于本次规模的上限，否则这条用例是空转"
    assert report.configured_max_hosts == 10

    blob = "\n".join(
        (report.batch_line, report.verdict, report.concurrency_advice, report.render())
    )
    assert "调大到" not in blob, blob
    assert "偏保守" not in blob, blob
    for token in re.findall(r"(?:设到|调到|改为|不超过)\s*(\d+)\s*台", blob):
        assert int(token) <= ceiling, (token, blob)
    # 上限本身必须以"不要超过"的形式出现 —— 只说"上限 N 台"仍可能被读成目标值
    assert "不要超过" in report.batch_line, report.batch_line
    assert "不用改" in report.concurrency_advice, report.concurrency_advice
    # ④ 耗时估算那一行也不许印出比"本次要刷的台数"更大的并发
    #    （旧实现直接印 max_hosts，于是 3 台的批次会写"并发 108 台"）
    assert report.estimate is not None
    assert "并发 3 台" in report.estimate.summary, report.estimate.summary
    assert report.estimate.effective_hosts == 3


def test_preflight_fails_on_a_low_file_descriptor_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """句柄不够是硬问题：跑到一半会 ``Too many open files``，而那时已经刷了若干台。"""
    monkeypatch.setattr(capacity, "open_file_limit", lambda: 32)

    report = _preflight(host_count=50, per_host_device_counts=[1] * 50)

    check = _check(report, "文件句柄")
    assert check.level == LEVEL_FAIL
    assert "ulimit" in check.advice
    assert report.verdict.startswith("不建议")


def test_preflight_fails_when_task_timeout_is_shorter_than_one_device(
    settings_path: Path,
) -> None:
    """单台预估都跑不完的超时上限，会让每一台都在刷写完成前被判超时。"""
    from firmware_manager.config import Settings

    settings = Settings(timeout={"overall_task_timeout": 120})

    report = _preflight(settings=settings)

    assert _check(report, "任务超时").level == LEVEL_FAIL


def test_preflight_fails_without_sqlite_wal() -> None:
    """§23 硬要求：并行执行必须开 WAL，否则高频写 TaskEvent 会 database is locked。

    这里用一个轻量替身而不是 :class:`Settings`：Settings 的校验器**已经**把
    journal_mode 钉死成 WAL 了，但预检必须自己再判一次 —— 它面对的是
    "从 YAML 手工改出来的、或旧版本写下的"配置对象，不能假设上游一定拦住了。
    """
    from types import SimpleNamespace

    settings = SimpleNamespace(
        execution=SimpleNamespace(max_hosts=10, max_devices_per_host=1),
        timeout=SimpleNamespace(
            overall_task_timeout=3600, preflight_timeout=120, reboot_timeout=600
        ),
        database=SimpleNamespace(journal_mode="DELETE", busy_timeout_ms=5000),
    )

    report = _preflight(settings=settings)

    assert _check(report, "数据库并发写").level == LEVEL_FAIL


def test_preflight_warns_on_a_small_busy_timeout() -> None:
    from firmware_manager.config import Settings

    settings = Settings(database={"journal_mode": "WAL", "busy_timeout_ms": 100})

    report = _preflight(settings=settings)

    assert _check(report, "数据库并发写").level == LEVEL_WARN


def test_preflight_never_invents_a_memory_number(monkeypatch: pytest.MonkeyPatch) -> None:
    """读不到可用内存就写"未知"并跳过该项 —— 猜一个数字会让用户按错误前提做决定。"""
    monkeypatch.setattr(capacity, "available_memory_bytes", lambda: None)

    report = _preflight()

    assert report.memory_bytes is None
    check = _check(report, "主控内存")
    assert check.level == LEVEL_OK
    assert "无法读取" in check.message


def test_preflight_fails_when_the_workspace_disk_is_too_small(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(capacity, "disk_free_bytes", lambda _path: 10 * 1024 * 1024)

    report = _preflight(host_count=100, per_host_device_counts=[1] * 100)

    assert _check(report, "工作区磁盘").level == LEVEL_FAIL


def test_preflight_suggests_batches_for_a_large_fleet() -> None:
    """1000 台的场景必须给出"分几批、每批几台"，否则用户只能自己拍脑袋。"""
    report = _preflight(host_count=1000, per_host_device_counts=[1] * 1000)

    assert report.batches == 16
    assert report.hosts_per_batch == PINNED_RECOMMENDED
    assert "分批建议" in report.render()


def test_preflight_flags_an_empty_selection() -> None:
    report = _preflight(host_count=0, per_host_device_counts=[])

    assert _check(report, "规模").level == LEVEL_FAIL


def test_preflight_render_is_readable() -> None:
    """报告是给人看的：要有一行结论、一行规模、以及逐项图标。"""
    text = _preflight().render()

    assert text.startswith("【批量升级能力预检】")
    assert "规模：" in text
    assert "结论：" in text
    assert "✓" in text


def test_capacity_levels_are_the_three_known_values() -> None:
    assert {LEVEL_OK, LEVEL_WARN, LEVEL_FAIL} == {"ok", "warn", "fail"}


# ---------------------------------------------------------------------- #
# 全面性：CPU / 内存 / 磁盘 / 带宽 / 目标机空间 / 变更窗口 都要有自己的结论
# ---------------------------------------------------------------------- #
def test_preflight_covers_every_capacity_dimension() -> None:
    """一次预检要把**所有**影响批量能力的因素各给出一条结论。

    现场问的是"这批能不能一次刷完"，只回"并发度 OK"是不够的 —— 内存、磁盘、
    带宽、目标机空间、变更窗口 任何一项单独爆掉都会让整批中途失败，
    而那时已经刷过的设备无法回退。
    """
    report = _preflight()

    names = {item.name for item in report.checks}
    for expected in (
        "并发度",
        "单主控并发上限",
        "文件句柄",
        "主控内存",
        "工作区磁盘",
        "任务超时",
        "数据库并发写",
        "CPU",
        "网络与传输窗口",
        "目标机磁盘（估计）",
        "变更窗口",
    ):
        assert expected in names, f"缺了体检项：{expected}（现有：{sorted(names)}）"


def test_preflight_checks_have_unique_names() -> None:
    """体检项名唯一 —— GUI 弹窗与测试都按名字取项，重名会取到错的那一条。"""
    names = [item.name for item in _preflight().checks]
    assert len(names) == len(set(names)), names


def test_preflight_reports_the_transfer_window_and_its_basis() -> None:
    """带宽是 1000 台规模上最硬的约束，必须算出来、并写明**按什么带宽算的**。

    并发能把等待叠起来，叠不了字节数：1000 台 × 64 MB ÷ 4 MB/s ≈ 4.4 小时是纯传输，
    这段时间不随并发下降。
    """
    size = 64 * 1024 * 1024
    report = _preflight(host_count=1000, per_host_device_counts=[1] * 1000, firmware_bytes=size)

    check = _check(report, "网络与传输窗口")
    assert report.estimate is not None
    assert report.estimate.transfer_bytes == size * 1000
    assert report.estimate.transfer_seconds > 0
    # 报告里必须出现"按 X MB/s 计" —— 否则那个小时数无从复核
    assert "按" in check.message and "MB/s" in check.message
    # 也没理由把"带宽口径"藏起来
    assert "带宽口径" in report.render()


def test_preflight_flags_network_as_the_bottleneck_when_it_dominates() -> None:
    """传输窗口占比过半时，要**明说瓶颈是带宽** —— 否则用户会去调并发，白调。"""
    report = _preflight(
        host_count=1000,
        per_host_device_counts=[1] * 1000,
        firmware_bytes=512 * 1024 * 1024,  # 500 MB/台 × 1000 台
        settings=_slow_flash_settings(),
    )

    check = _check(report, "网络与传输窗口")
    assert check.level == LEVEL_WARN
    # 要么"占比过半、瓶颈是带宽"，要么"整批时间完全由传输决定"—— 两者都算把话说清了。
    # （``total_seconds`` 取 ``max(并发模型, 传输窗口)`` 后占比封顶 100%，
    #   传输最慢时就落到后一种措辞。）
    assert "瓶颈是带宽" in check.message or "完全由传输决定" in check.message
    assert "max_hosts" in check.advice, "要说清「调大并发没用」，不然用户会去调它"


def _slow_flash_settings():
    """刷写很快、传输很慢的一组配置（把带宽瓶颈放大到肯定过半）。"""
    from types import SimpleNamespace

    return SimpleNamespace(
        execution=SimpleNamespace(max_hosts=10, max_devices_per_host=1, network_kbps=4096),
        timeout=SimpleNamespace(
            overall_task_timeout=3600,
            command_timeout=1800,
            preflight_timeout=120,
            reboot_timeout=600,
            device_lost_probe_window=600,
        ),
        database=SimpleNamespace(journal_mode="WAL", busy_timeout_ms=5000),
    )


def test_preflight_uses_the_configured_bandwidth_when_there_is_no_sample(tmp_path: Path) -> None:
    """**没有任何实测样本**时才退回配置值（工作区里没有 ``bandwidth.json``）。

    正常路径是"实测优先"，见下一条用例 —— 这条钉的是兜底那一支：
    全新工作区还没跑过「固件及工具传送」，预检不能因此不算传输窗口。
    """
    report = _preflight(settings=_fast_network_settings(100_000), workspace_root=tmp_path)

    assert report.network_kbps == 100_000
    assert report.estimate is not None and report.estimate.network_kbps == 100_000
    assert "100000 KB/s" not in report.render(), "展示成 KB/s 原值对人不友好"
    assert "97.7 MB/s" in report.render()


def test_preflight_prefers_the_measured_bandwidth(tmp_path: Path) -> None:
    """**带宽取自动实测值**：工作区里有 ``bandwidth.json`` 就用它，手填值不再压住它。

    这是本轮需求的核心：原先 ``effective_kbps`` 取"配置与实测里更小的那个"，
    默认的 4096 会把实测的 10240 一直盖住 —— 报出来的传输窗口永远是错的。
    """
    from firmware_manager.bandwidth import record_samples, sample_of

    record_samples(tmp_path, [sample_of("srv-001", 16 * 1024 * 1024, 1.6)])  # = 10240 KB/s

    report = _preflight(workspace_root=tmp_path)

    assert report.network_kbps == 10240
    assert "实测" in report.bandwidth_source
    assert "4.0 MB/s" not in report.render()  # 不该再是那个保守兜底值
    assert report.estimate is not None and report.estimate.network_kbps == 10240


def test_preflight_states_how_many_hosts_can_run_at_once() -> None:
    """现场最想要的答案是"单次并发**最多**几台" —— 必须是一个明确的数字，且说清被谁卡住。

    只回"并发度 OK"是不够的：用户要拿这个数字去校准「同时刷几台机器」，再据此排变更窗口。
    """
    report = _preflight(host_count=1000, per_host_device_counts=[1] * 1000)

    assert report.recommended_max_hosts == PINNED_RECOMMENDED
    assert report.limiting_factor, "必须说清是哪个上限决定了这个数字"
    assert report.host_count == 1000
    assert report.batch_line.startswith("单次并发不要超过")
    assert "每批" in report.batch_line
    assert "并发上限：" in report.render()


def test_preflight_says_a_small_fleet_fits_in_one_shot() -> None:
    report = _preflight(host_count=4, per_host_device_counts=[1] * 4)

    assert report.one_shot is True
    assert "可一次跑完" in report.batch_line
    assert "一次跑完" in report.verdict


def test_preflight_lowers_the_recommendation_to_what_memory_allows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主控内存不够时，并发上限必须跟着降下来，并点名是内存卡的。

    512 MB 可用 → (512 MB - 256 MB 预留) ÷ 6 MB/台 ≈ 42 台，低于 CPU 那一项的 64 台。
    """
    monkeypatch.setattr(capacity, "available_memory_bytes", lambda: 512 * 1024 * 1024)

    report = _preflight(host_count=1000, per_host_device_counts=[1] * 1000)

    assert report.limiting_factor == "主控可用内存"
    assert report.recommended_max_hosts == (512 * 1024 * 1024 - 256 * 1024 * 1024) // (
        6 * 1024 * 1024
    )
    assert report.recommended_max_hosts < PINNED_RECOMMENDED
    # 明细里两项都要在，用户才看得出"是内存把它压下来的"
    assert {how for how, _ in report.master_limits} >= {
        "CPU 8 核 × 8/核",
        "可用内存 512 MB ÷ 6 MB/台",
    }


def _fast_network_settings(kbps: int):
    from types import SimpleNamespace

    return SimpleNamespace(
        execution=SimpleNamespace(max_hosts=10, max_devices_per_host=1, network_kbps=kbps),
        timeout=SimpleNamespace(
            overall_task_timeout=3600,
            command_timeout=1800,
            preflight_timeout=120,
            reboot_timeout=600,
            device_lost_probe_window=600,
        ),
        database=SimpleNamespace(journal_mode="WAL", busy_timeout_ms=5000),
    )


def test_preflight_warns_about_the_change_window_when_reboot_is_involved() -> None:
    """要重启的批次必须单独把"额外要等多久"报出来。

    现场按"预估 2 小时"申请了窗口，实际因为每台都要等设备回总线而翻倍 ——
    变更窗口是**排期依据**，估错了就是生产事故。
    """
    plain = _preflight(host_count=10, per_host_device_counts=[2] * 10)
    rebooting = _preflight(host_count=10, per_host_device_counts=[2] * 10, reboot_required=True)

    assert _check(plain, "变更窗口").level == LEVEL_OK
    window = _check(rebooting, "变更窗口")
    assert window.level == LEVEL_WARN
    assert "重启" in window.message
    assert "维护窗口" in window.advice


def test_preflight_estimates_remote_disk_and_says_it_is_an_estimate() -> None:
    """目标机剩余空间读不到 —— 只能给估计，**文案里不能写成实测**。"""
    check = _check(_preflight(), "目标机磁盘（估计）")

    assert "按每设备" in check.message, "估计值必须写明依据"
    assert "读不到" in check.advice, "要告诉用户这个数不是测出来的"


def test_preflight_says_when_it_cannot_estimate_transfers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """镜像大小读不到时写"无法估"，不编一个数字。"""
    check = _check(_preflight(firmware_bytes=0), "网络与传输窗口")

    assert "无法估" in check.message
    assert "跳过" in check.advice


def test_estimate_batch_reports_transfer_window() -> None:
    """``estimate_batch`` 自己也要带传输口径（GUI 的"预估"行会用到）。"""
    batch = estimate_batch(
        per_device_seconds=[300] * 100,
        per_host_device_counts=[1] * 100,
        max_hosts=10,
        firmware_bytes=64 * 1024 * 1024,
        network_kbps=4096,
    )

    assert batch.transfer_bytes == 64 * 1024 * 1024 * 100
    # 100 台 × 64 MB ÷ 4096 KB/s = 1600 秒
    assert batch.transfer_seconds == 1600
    assert "传输约" in batch.summary
    assert batch.serial_seconds == 300 * 100


def test_format_kbps_reads_like_a_person_wrote_it() -> None:
    from firmware_manager.estimates import format_kbps

    assert format_kbps(512) == "512 KB/s"
    assert format_kbps(4096) == "4.0 MB/s"
    assert format_kbps(1024) == "1.0 MB/s"


# ---------------------------------------------------------------------- #
# 主控 I/O 能力探测（磁盘写带宽 / SQLite 提交速率）与它的缓存
#
# 这两项是**唯一读不到、只能实测**的主控能力（CPU 核数 / 内存 / 句柄都能直接问系统，
# 盘速不能）。它们参与"并发上限几台"的折算，所以必须真的测得出来、且测完不留垃圾。
# ---------------------------------------------------------------------- #
def test_disk_write_probe_measures_and_cleans_up(tmp_path: Path) -> None:
    """磁盘写探测要给出正数，并且**临时文件必须删干净**（这是本仓的硬约定）。"""
    kbps = capacity.disk_write_kbps(tmp_path)

    assert kbps is not None and kbps > 0
    assert list(tmp_path.iterdir()) == [], "探测临时文件必须删掉"


def test_sqlite_write_probe_measures_and_cleans_up(tmp_path: Path) -> None:
    """SQLite 探测要给出正数，且库连同 ``-wal`` / ``-shm`` 一起删干净。"""
    rate = capacity.sqlite_write_rate(tmp_path)

    assert rate is not None and rate > 0
    assert list(tmp_path.iterdir()) == [], "临时库（含 -wal/-shm）必须删掉"


def test_io_probes_never_raise_when_the_workspace_is_unknown() -> None:
    """拿不到工作区就返回 ``None``（该项不参与折算），**绝不抛** —— 探测失败不能带走预检。"""
    assert capacity.disk_write_kbps(None) is None
    assert capacity.sqlite_write_rate(None) is None
    assert _REAL_MASTER_IO_CAPABILITY(None) == (None, None)


def test_master_io_capability_is_measured_once_and_then_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """实测一次就落缓存，之后走缓存 —— 否则每次预检都要往工作区写/删临时文件。

    现场代价：在开了杀软 / 目录被监听的机器上，一次"写 8 MB 再删掉"要 1~2 秒
    （实测同一份 ``unlink`` 在 %TEMP% 是 0.1s、在项目目录是 1.8s）。盘速不会每分钟变，
    缓存一小时足够。

    负向验证：把 ``_read_capability_cache`` 改成恒返回 ``None`` → 下面 ``len(calls) == 1`` 红。
    """
    calls: list[int] = []

    def _fake_disk(_root: object) -> int:
        calls.append(1)
        return 12345

    monkeypatch.setattr(capacity, "disk_write_kbps", _fake_disk)
    monkeypatch.setattr(capacity, "sqlite_write_rate", lambda _root: 678)

    assert _REAL_MASTER_IO_CAPABILITY(tmp_path) == (12345, 678)
    assert _REAL_MASTER_IO_CAPABILITY(tmp_path) == (12345, 678)
    assert len(calls) == 1, "第二次应当命中缓存，不再实测"

    cache = tmp_path / capacity.CAPABILITY_FILE_NAME
    assert cache.is_file()

    # 缓存文件坏了 → 退回实测，而不是抛
    cache.write_text("{ 这不是 JSON", encoding="utf-8")
    assert _REAL_MASTER_IO_CAPABILITY(tmp_path) == (12345, 678)
    assert len(calls) == 2

    # 缓存过期（at=0）→ 同样重测
    payload = json.loads(cache.read_text(encoding="utf-8"))
    payload["at"] = 0
    cache.write_text(json.dumps(payload), encoding="utf-8")
    assert _REAL_MASTER_IO_CAPABILITY(tmp_path) == (12345, 678)
    assert len(calls) == 3
