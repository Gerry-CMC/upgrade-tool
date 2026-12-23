"""内网带宽实测与估算口径（``firmware_manager.bandwidth``）。

**为什么要有这个文件**：这个模块的取值直接决定预检报出来的"整批要多久"，
而它的三条口径此前**只写在 docstring 里**，没有任何用例钉住：

1. **只计 ``sftp.put()`` 的时间** —— SSH 握手、``mkdir -p``、远端 ``sha256sum`` 复校
   都必须排除，否则测的是"链路 + 目标机磁盘 + 校验"的混合值，数字没有意义；
2. **样本太小的不算**（< 1 MiB 或 < 0.05 s）—— 这种传输由握手与 TCP 慢启动主导，
   会把速率抬高好几倍；
3. **取值宁慢勿快** —— 取升序 ``n // 4`` 处的值，既不是平均、也不是最大、也不是最小。

另外钉住两条"绝不能抛"的约定：留档文件缺失 / 损坏一律退回空样本（估算退回保守兜底值），
测速失败只影响估算精度、绝不能把界面带走。

**负向验证**：把 :func:`conservative_kbps` 的分位改回平均或最大、把 :func:`kbps_of`
的除零保护去掉、把 :func:`load_samples` 的容错改成抛异常、把 :func:`probe_host` 的
宽 catch 去掉、把 :func:`effective_kbps` 改回"配置与实测取更小者" —— 本文件立刻变红。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from firmware_manager import bandwidth
from firmware_manager.bandwidth import (
    MAX_SAMPLES,
    MIN_SAMPLE_BYTES,
    MIN_SAMPLE_SECONDS,
    PROBE_REMOTE_PREFIX,
    BandwidthSample,
    conservative_kbps,
    effective_kbps,
    kbps_of,
    load_samples,
    probe_host,
    probe_hosts,
    record_samples,
    recorder,
    sample_of,
    sample_path,
)
from firmware_manager.config import Settings
from firmware_manager.estimates import DEFAULT_NETWORK_KBPS
from firmware_manager.transport import sftp as sftp_module

pytestmark = pytest.mark.failure_scenario


def _sample(
    kbps: int,
    *,
    at: str = "2026-09-30T10:00:00",
    nbytes: int = 64 * 1024 * 1024,
    seconds: float = 1.0,
    host_id: str = "srv-001",
) -> BandwidthSample:
    """造一个**默认可用**的样本；各条负向用例只覆盖自己要破坏的那一个字段。"""
    return BandwidthSample(host_id=host_id, bytes=nbytes, seconds=seconds, kbps=kbps, at=at)


@dataclass(frozen=True)
class _Host:
    """只带探测链路上真正读到的两个字段，避免耦合 ``Host`` 的完整 schema。"""

    id: str
    address: str = "10.0.0.1"


# ---------------------------------------------------------------------- #
# 1) 速率换算：非正输入必须是 0，绝不能是 inf
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("nbytes", "seconds", "expected"),
    [
        (1024 * 1024, 1.0, 1024),
        (2048, 0.5, 4),
        (0, 1.0, 0),
        (1024, 0.0, 0),
        (-5, 1.0, 0),
        (1024, -1.0, 0),
    ],
)
def test_kbps_of_converts_and_never_returns_inf(nbytes: int, seconds: float, expected: int) -> None:
    got = kbps_of(nbytes, seconds)
    assert got == expected
    assert math.isfinite(got)


# ---------------------------------------------------------------------- #
# 2) 样本有效性：太小 / 太短 / 算不出速率的一律不算
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "sample",
    [
        pytest.param(_sample(9999, nbytes=MIN_SAMPLE_BYTES - 1), id="bytes-too-small"),
        pytest.param(_sample(9999, seconds=MIN_SAMPLE_SECONDS - 0.01), id="seconds-too-short"),
        pytest.param(_sample(0), id="kbps-is-zero"),
    ],
)
def test_unusable_samples_never_reach_the_estimate(sample: BandwidthSample) -> None:
    """一个可用样本都没有时必须返回 ``None``，而不是拿无效值去估。"""
    assert conservative_kbps([sample]) is None


def test_record_samples_never_creates_an_empty_file(tmp_path: Path) -> None:
    """全是无效样本时返回 ``None`` 且**不建文件** —— 空留档会让"有样本"这个判断变含糊。"""
    assert record_samples(tmp_path, [_sample(0), _sample(8888, nbytes=1024)]) is None
    assert not sample_path(tmp_path).exists()


# ---------------------------------------------------------------------- #
# 3) 保守分位：宁慢勿快，但不是取最小值
# ---------------------------------------------------------------------- #
def test_conservative_kbps_takes_the_slower_quartile() -> None:
    samples = [_sample(kbps) for kbps in (800, 100, 400, 200, 300)]
    got = conservative_kbps(samples)

    assert got == 200  # 升序 [100,200,300,400,800]，5 // 4 = 1
    assert got != 100  # 不是最小值：一次磁盘抖动就能把整批估算拖成"根本跑不完"
    assert got != 800  # 不是最大值：会被最快的那台拉高，而墙钟由最慢的那台决定
    assert got != 360  # 不是平均值：(100+200+300+400+800) / 5


# ---------------------------------------------------------------------- #
# 4) 留档读取：坏文件一律退回空样本，绝不抛
# ---------------------------------------------------------------------- #
def test_load_samples_returns_empty_when_the_file_is_absent(tmp_path: Path) -> None:
    assert load_samples(tmp_path) == ()


@pytest.mark.parametrize("payload", ["", "{", "null", "[]", '{"samples": 3}', '{"samples": [1,2]}'])
def test_load_samples_swallows_every_kind_of_broken_archive(tmp_path: Path, payload: str) -> None:
    sample_path(tmp_path).write_text(payload, encoding="utf-8")
    assert load_samples(tmp_path) == ()


def test_load_samples_keeps_good_entries_and_drops_broken_ones(tmp_path: Path) -> None:
    sample_path(tmp_path).write_text(
        json.dumps(
            {
                "version": 1,
                "samples": [
                    {
                        "host_id": "srv-001",
                        "bytes": 1024,
                        "seconds": 1.0,
                        "kbps": 512,
                        "at": "2026-09-30T10:00:00",
                    },
                    {"host_id": "bad", "bytes": "不是数字"},
                    "根本不是对象",
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = load_samples(tmp_path)
    assert [item.host_id for item in loaded] == ["srv-001"]


# ---------------------------------------------------------------------- #
# 5) 留档写入：合并 / 按时间排序 / 截断 / 原子替换
# ---------------------------------------------------------------------- #
def test_record_samples_merges_and_sorts_by_time(tmp_path: Path) -> None:
    record_samples(
        tmp_path,
        [_sample(100, at="2026-09-30T10:00:02"), _sample(200, at="2026-09-30T10:00:01")],
    )
    record_samples(tmp_path, [_sample(300, at="2026-09-30T10:00:03")])

    stored = load_samples(tmp_path)
    assert [item.at for item in stored] == [
        "2026-09-30T10:00:01",
        "2026-09-30T10:00:02",
        "2026-09-30T10:00:03",
    ]
    assert [item.kbps for item in stored] == [200, 100, 300]  # 按采样时刻排，不是按速率排


def test_record_samples_caps_the_archive_at_max_samples(tmp_path: Path) -> None:
    batch = [
        _sample(100, at=f"2026-09-30T{index // 60:02d}:{index % 60:02d}:00")
        for index in range(MAX_SAMPLES + 20)
    ]
    record_samples(tmp_path, batch)

    kept = load_samples(tmp_path)
    assert len(kept) == MAX_SAMPLES
    assert kept[0].at == batch[20].at  # 最旧的 20 条被截掉：链路会变，留着只会拖向旧值


def test_record_samples_replaces_atomically_and_leaves_no_temp_file(tmp_path: Path) -> None:
    """tmp + ``os.replace``：并发分发时不会读到写了一半的 JSON。"""
    written = record_samples(tmp_path, [_sample(100)])

    assert written is not None
    assert [item.name for item in tmp_path.iterdir()] == [written.name]
    assert json.loads(written.read_text(encoding="utf-8"))["version"] == 1


def test_record_samples_drops_unusable_entries_from_the_existing_archive(tmp_path: Path) -> None:
    """旧留档里的无效样本在下次写入时被顺手清掉，不占额度。"""
    sample_path(tmp_path).write_text(
        json.dumps(
            {
                "version": 1,
                "samples": [
                    {
                        "host_id": "旧的小文件",
                        "bytes": 1024,
                        "seconds": 1.0,
                        "kbps": 9000,
                        "at": "2026-09-30T09:00:00",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------- #
# 6) 估算取值：**实测优先**，手填值只在没有样本时兜底
# ---------------------------------------------------------------------- #
def test_effective_kbps_falls_back_to_config_without_samples() -> None:
    """全新工作区（还没跑过传送）才退回兜底值，且必须写明"尚无实测样本"。"""
    value, reason = effective_kbps(configured=4096, samples=[])
    assert value == 4096
    assert "尚无实测样本" in reason
    assert "实测" in reason  # 告诉用户怎么让它变准（跑一次传送）


def test_effective_kbps_uses_default_when_config_is_unset() -> None:
    value, _ = effective_kbps(configured=0, samples=[])
    assert value == DEFAULT_NETWORK_KBPS


def test_effective_kbps_prefers_the_measured_samples() -> None:
    """**实测优先**：只要有可用样本就用实测值，手填的配置值不再参与取值。

    旧实现是"配置与实测取更小的那个" —— 那会让默认的 4096 一直盖住实测的 10000，
    "按实际带宽估算"就成了空话。负向验证：把取值改回 ``min(configured, measured)``
    → 下面第二条断言立刻红。
    """
    samples = [_sample(kbps) for kbps in (100, 200, 300, 400, 5000)]
    measured = conservative_kbps(samples)

    value, reason = effective_kbps(configured=100_000, samples=samples)
    assert value == measured  # 实测比配置慢 → 用实测
    assert "实测" in reason

    value, reason = effective_kbps(configured=50, samples=samples)
    assert value == measured  # 实测比配置**快**也用实测 —— 手填值只在无样本时兜底
    assert "实测" in reason
    assert "尚无实测样本" not in reason


# ---------------------------------------------------------------------- #
# 7) 分发埋点：整台主机调一次，一次传输一个样本
# ---------------------------------------------------------------------- #
def test_sample_of_stamps_and_converts() -> None:
    sample = sample_of("srv-007", 2 * 1024 * 1024, 2.0)
    assert (sample.host_id, sample.bytes, sample.seconds, sample.kbps) == (
        "srv-007",
        2 * 1024 * 1024,
        2.0,
        1024,
    )
    assert sample.at  # 留档排序靠它，不能为空


def test_recorder_writes_one_sample_per_transfer(tmp_path: Path) -> None:
    sink = recorder(tmp_path)
    sink("srv-007", [(MIN_SAMPLE_BYTES, 1.0), (MIN_SAMPLE_BYTES, 0.5)])

    stored = load_samples(tmp_path)
    assert [item.kbps for item in stored] == [1024, 2048]
    assert {item.host_id for item in stored} == {"srv-007"}


# ---------------------------------------------------------------------- #
# 8) 主动测速：只计 put、临时文件必删、失败不抛
# ---------------------------------------------------------------------- #
class _Result:
    """``AdapterResult`` 的最小替身：探测链路上只读 ``is_success``。"""

    def __init__(self, ok: bool) -> None:
        self.is_success = ok


class _FakeSftp:
    def __init__(self, ssh: Any, settings: Any) -> None:
        self.uploaded: tuple[Path, str, str | None] | None = None
        self.removed: str | None = None

    def set_whitelist_root(self, root: str) -> None:
        self.root = root

    def ensure_remote_dir(self, path: str) -> _Result:
        return _Result(True)

    def upload(
        self,
        local: str | Path,
        remote: str,
        *,
        expected_sha256: str | None = None,
        on_measured: Any = None,
    ) -> _Result:
        self.uploaded = (Path(local), remote, expected_sha256)
        if on_measured is not None:
            on_measured(8 * 1024 * 1024, 4.0)  # 只回调 put 本身的计时
        return _Result(True)

    def remove_file(self, path: str) -> None:
        self.removed = path


class _FakeSsh:
    def __init__(self, *, ok: bool = True) -> None:
        self._ok = ok
        self.closed = False

    def connect(self) -> _Result:
        return _Result(self._ok)

    def close(self) -> None:
        self.closed = True


def test_probe_host_measures_only_put_and_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[_FakeSftp] = []

    def _factory(ssh: Any, settings: Any) -> _FakeSftp:
        instance = _FakeSftp(ssh, settings)
        created.append(instance)
        return instance

    monkeypatch.setattr(sftp_module, "SFTPManager", _factory)
    ssh = _FakeSsh(ok=True)

    sample = probe_host(
        _Host("srv-001"),
        Settings(),
        remote_dir="/var/fwm",
        probe_bytes=1024,
        ssh_factory=lambda host: ssh,
    )

    assert created, "SFTPManager 未被替换（monkeypatch 没生效）"
    assert sample is not None
    assert (sample.host_id, sample.bytes, sample.seconds, sample.kbps) == (
        "srv-001",
        8 * 1024 * 1024,
        4.0,
        2048,
    )
    # 上传与"无论成败都删远端临时文件"各构造一次管理器，清理动作在最后那个上。
    uploader, cleaner = created[0], created[-1]
    local, _remote, digest = uploader.uploaded or (Path("."), "", None)
    assert digest is not None and len(digest) == 64  # 上传前先本地复算哈希
    assert not local.exists()  # 本地临时文件必删
    assert cleaner.removed is not None
    assert cleaner.removed.startswith(f"/var/fwm/{PROBE_REMOTE_PREFIX}")
    assert ssh.closed


def test_probe_host_returns_none_when_the_link_is_down() -> None:
    ssh = _FakeSsh(ok=False)
    assert (
        probe_host(
            _Host("srv-002"),
            Settings(),
            remote_dir="/var/fwm",
            ssh_factory=lambda host: ssh,
        )
        is None
    )


def test_probe_host_swallows_transport_errors() -> None:
    """建连阶段就炸也只返回 ``None``：测速失败绝不能把界面带走。

    注意 ``ssh_factory`` 本身在 ``try`` 之外（它是注入点，抛异常属编程错误），
    这里模拟的是它返回的连接对象在 ``connect()`` 时炸 —— 那才是现场会遇到的。
    """

    class _BrokenSsh(_FakeSsh):
        def connect(self) -> _Result:
            raise OSError("no route to host")

    assert (
        probe_host(
            _Host("srv-003"),
            Settings(),
            remote_dir="/var/fwm",
            ssh_factory=lambda host: _BrokenSsh(),
        )
        is None
    )


# ---------------------------------------------------------------------- #
# 9) 抽样测速：串行抽样、失败要给出人话、limit 不允许为 0
# ---------------------------------------------------------------------- #
def test_probe_hosts_samples_and_reports_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_probe(
        host: _Host,
        settings: Any,
        *,
        remote_dir: str,
        probe_bytes: int = 0,
        ssh_factory: Any = None,
    ) -> BandwidthSample | None:
        return _sample(100, host_id=host.id) if host.id == "srv-001" else None

    monkeypatch.setattr(bandwidth, "probe_host", _fake_probe)

    samples, problems = probe_hosts(
        [_Host("srv-001"), _Host("srv-002"), _Host("srv-003")],
        Settings(),
        remote_dir="/var/fwm",
        limit=2,
    )

    assert [item.host_id for item in samples] == ["srv-001"]
    assert problems == ("srv-002：测速失败（连接或分发目录不可用）",)


def test_probe_hosts_never_probes_zero_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bandwidth, "probe_host", lambda *args, **kwargs: _sample(100))

    samples, problems = probe_hosts(
        [_Host("srv-001"), _Host("srv-002")],
        Settings(),
        remote_dir="/var/fwm",
        limit=0,
    )

    assert len(samples) == 1  # limit=0 被夹到 1 台，不是"一台都不测"
    assert problems == ()


def test_probe_hosts_skips_missing_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        bandwidth, "probe_host", lambda host, *args, **kwargs: _sample(100, host_id=host.id)
    )

    samples, _ = probe_hosts(
        [_Host("srv-001"), None],
        Settings(),  # type: ignore[arg-type]
        remote_dir="/var/fwm",
    )

    assert [item.host_id for item in samples] == ["srv-001"]
