"""固件与工具的分发（「固件及工具传送」）。

这条链路与升级链路**没有交集**，因此它的每一条边界都必须单独钉住：

* 它**不进 Task 状态机**、不写设备状态 —— 设备一个字节都没被写；
* 失败**永不触发回滚**（§14 约束 5 的前提根本不成立）；
* 目标是**用户指定的目录**，所以路径校验是安全边界（它会进远端 ``mkdir -p``）；
* 每台主机**全有或全无** —— 半套工具比没有工具更难排查。

测试用假的 SSH / SFTP，不连真实机器（与 ``_fixture`` 的 MockAdapter 同思路）。
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from firmware_manager.distribute import (
    DEFAULT_DISTRIBUTE_DIR,
    DistributionItem,
    Distributor,
    collect_firmware_items,
    collect_tool_items,
    resolve_remote_dir,
)
from firmware_manager.hashing import sha256_file

pytestmark = pytest.mark.failure_scenario


# ---------------------------------------------------------------------- #
# 远端目录校验（安全边界）
# ---------------------------------------------------------------------- #
def test_remote_dir_accepts_absolute_paths() -> None:
    assert resolve_remote_dir("/tmp/fwmanager/dist") == "/tmp/fwmanager/dist"
    assert resolve_remote_dir("/opt/fw/payload/") == "/opt/fw/payload"
    assert resolve_remote_dir("/data//fw") == "/data/fw"


def test_remote_dir_defaults_when_empty() -> None:
    assert resolve_remote_dir("") == DEFAULT_DISTRIBUTE_DIR
    assert resolve_remote_dir(None) == DEFAULT_DISTRIBUTE_DIR


@pytest.mark.parametrize(
    "bad",
    [
        "relative/dir",  # 相对路径：会落到目标机的当前目录，现场无法预期
        "/tmp/../etc",  # 上跳
        "/tmp/fw manager",  # 空格
        "/tmp/fw;rm -rf /",  # 命令注入尝试
        "/tmp/fw$(whoami)",  # 命令替换
        "/",
        "",
    ],
)
def test_remote_dir_rejects_unsafe_values(bad: str) -> None:
    if not bad:
        return  # 空串有专门的默认值分支
    with pytest.raises(ValueError):
        resolve_remote_dir(bad)


# ---------------------------------------------------------------------- #
# 待分发项
# ---------------------------------------------------------------------- #
def test_tool_items_get_executable_mode_and_dedupe(tmp_path: Path) -> None:
    tool = tmp_path / "storcli64"
    tool.write_bytes(b"#!/bin/sh\n")
    other = tmp_path / "arcconf"
    other.write_bytes(b"#!/bin/sh\n")

    items = collect_tool_items([tool, other, tool])  # 重复项只保留一份

    assert [item.remote_name for item in items] == ["storcli64", "arcconf"]
    for item in items:
        assert item.kind == "tool"
        assert item.mode == "0755"  # 工具必须可执行
        assert item.sha256 == sha256_file(item.local_path)


def test_tool_items_skip_missing_files(tmp_path: Path) -> None:
    assert collect_tool_items([tmp_path / "not-there"]) == ()


def test_firmware_items_are_prefixed_by_manifest_id(
    manifests, firmware_repo_root, settings_path
) -> None:
    """同一目录里可能躺着多个同名镜像（``firmware.bin`` 是厂商常态），
    远端文件名必须带上 manifest id，否则后传的会静默覆盖先传的。"""
    from firmware_manager.config import load_settings
    from firmware_manager.firmware_repo.repository import FirmwareRepository

    repo = FirmwareRepository(firmware_repo_root, settings=load_settings(settings_path))
    items = collect_firmware_items(repo, manifests)

    assert items, "夹具仓库里应当能定位到镜像"
    for item in items:
        assert item.kind == "firmware"
        assert "__" in item.remote_name
        assert item.remote_name.split("__", 1)[1].endswith(".bin")
        assert item.mode == "0644"


def test_firmware_items_use_the_manifest_hash(manifests, firmware_repo_root, settings_path) -> None:
    """哈希取自 manifest —— 它是仓库的权威值，现算一份只会制造第二个真相。"""
    from firmware_manager.config import load_settings
    from firmware_manager.firmware_repo.repository import FirmwareRepository

    repo = FirmwareRepository(firmware_repo_root, settings=load_settings(settings_path))
    items = collect_firmware_items(repo, manifests)

    assert items[0].sha256 == manifests[0].firmware.sha256


# ---------------------------------------------------------------------- #
# 分发执行（假 SSH / 假 SFTP）
# ---------------------------------------------------------------------- #
class _FakeSSH:
    """假 SSH：只记录 connect/close，供分发器判断"连上了没有"。"""

    #: 与真实 SSHManager 同形：RemoteExecutor 要按连接串行，替身必须提供命令锁。
    command_lock = threading.RLock()

    def __init__(self, host, *, fail: bool = False, fail_from: int | None = None) -> None:
        self.host = host
        self.fail = fail
        #: ``fail_from`` = 从第几次建连开始失败（1 起）。用来测"重连失败"这条路径。
        self.fail_from = fail_from
        self.closed = False
        #: 建连次数 —— 传输中断后的重试**必须重连**（paramiko 出错时会关掉整条
        #: transport，在原地重试注定立刻失败第二遍），这条计数就是用来钉住它的。
        self.connects = 0

    def connect(self):
        from firmware_manager.constants import ErrorCode
        from firmware_manager.core.models.adapter_result import AdapterResult

        self.connects += 1
        if self.fail or (self.fail_from is not None and self.connects >= self.fail_from):
            return AdapterResult.failed(ErrorCode.AUTH_FAILED, "认证失败")
        return AdapterResult.ok(message="已连接")

    def close(self) -> None:
        self.closed = True

    def client(self):
        class _Client:
            @staticmethod
            def exec_command(_command):
                return (None, None, None)

        return _Client()


class _FakeSFTP:
    """假 SFTP：把"远端"实现成 **``host_id`` → 该机器的文件系统** 的映射。

    **必须是"每台主机一份、且跨 _run 调用保持"**，两边都含糊不得：

    * 若所有主机共用一份 ``remote``（类级扁平 dict），第二台机器会看到第一台已经传过
      的文件而**跳过**，"每台都收到每个文件"就永远照不出来 —— 而那正是分发最危险的
      失败形态（只有一台拿到固件）。
    * 若模拟的远端状态每次 ``_run`` 就重建（实例级 dict），"文件已在目标机上 → 不重传"
      这条真实优化就没法测：第二次分发会重传一遍，而生产里它确实会跳过。

    所以：``_remote`` 按 ``host_id`` 分档存在类上（模拟"那台机器上真实存在着什么"），
    实例只持有指向本主机那一档的引用。``host_id`` 从构造时收到的 ``ssh.host`` 取 ——
    与 :class:`~firmware_manager.transport.sftp.SFTPManager` 的真实依赖一致。
    """

    #: ``host_id -> {remote_path: sha256}``：模拟各台目标机**真实存在于磁盘上**的文件。
    #: 跨实例、跨 ``_run`` 保持（那就是目标机的状态）；由夹具按用例重置。
    _remote: dict[str, dict[str, str]] = {}
    #: 故障注入：这些远端路径的上传必然失败（全局，跨主机生效）。
    fail_paths: set[str] = set()
    #: 跨实例共享的**上传流水**（``(host_id, remote_path)``），供"整体传了几次"这类断言。
    upload_log: list[tuple[str, str]] = []

    def __init__(self, ssh, settings) -> None:
        self._ssh = ssh
        self.whitelist = ""
        #: 本主机那一档（共享引用，因此"重连后再看"能看到之前传过的文件）
        self.remote: dict[str, str] = type(self)._remote.setdefault(self._host_id, {})

    @property
    def _host_id(self) -> str:
        """本连接对应的主机 id（分发器每台主机建一个 SFTP 实例）。"""
        return str(getattr(getattr(self._ssh, "host", None), "id", "") or "unknown")

    def set_whitelist_root(self, root: str) -> None:
        self.whitelist = root

    def ensure_remote_dir(self, remote_dir: str):
        from firmware_manager.core.models.adapter_result import AdapterResult

        return AdapterResult.ok(message=f"目录就绪：{remote_dir}")

    def remote_exists(self, remote_path: str) -> bool:
        return remote_path in self.remote

    def remote_sha256(self, remote_path: str) -> str | None:
        return self.remote.get(remote_path)

    def upload(
        self,
        local: Path,
        remote_path: str,
        *,
        expected_sha256: str,
        callback: Any = None,
        on_measured: Any = None,
    ):
        """签名必须与真实 :meth:`SFTPManager.upload` 对齐（含两个可选埋点）。

        ``callback`` / ``on_measured`` **收下即弃**：本夹具不模拟传输耗时，
        编一个假的秒数只会让"带宽估算"这类断言拿到捏造的数据。真实实现里
        ``on_measured`` 只在 ``sftp.put`` 成功后回调一次
        （见 ``firmware_manager/bandwidth.py`` 的三条口径）。
        """
        from firmware_manager.constants import ErrorCode
        from firmware_manager.core.models.adapter_result import AdapterResult

        if remote_path in type(self).fail_paths:
            return AdapterResult.failed(ErrorCode.UPLOAD_VERIFY_FAILED, "磁盘空间不足")
        actual = sha256_file(local)
        if actual.lower() != expected_sha256.lower():
            return AdapterResult.failed(ErrorCode.FW_SHA256_MISMATCH, "本地哈希不符")
        self.remote[remote_path] = actual
        type(self).upload_log.append((self._host_id, remote_path))
        return AdapterResult.ok(message=f"上传并校验通过：{Path(remote_path).name}")


class _RetrySFTP:
    """可编程的假 SFTP：按 ``script`` 决定第 N 次上传是"链路中断"还是成功。

    与 :class:`_FakeSFTP` 分开、而不是给它加参数：既有那批用例全都依赖"上传要么成功、
    要么因 ``fail_paths`` 失败"这两条简单语义，往里塞一个状态机只会让它们的判据一起变脆。

    夹具里只放**一台**主机：脚本按全局顺序弹，"第几次上传拿到哪一条"在并发下不确定，
    而重试路径要证的恰好是确定的顺序。
    """

    #: 每次 upload 的行为（按顺序弹；弹空后**一直重复最后一项**，写 ``["interrupt"]``
    #: 就等于"每次都断"）：
    #: ``ok`` 成功 / ``interrupt`` 链路中断且字节没落地 / ``landed`` 字节其实已落地但回包丢了
    #: / ``denied`` 权限不足（不可重试）。
    script: list[str] = []
    #: 上一次实际执行的行为（``script`` 弹空后的兜底）。
    _last: str = "ok"
    #: ``host_id -> {remote_path: sha256}``：模拟那台机器上真实存在着什么。
    _remote: dict[str, dict[str, str]] = {}
    #: 跨实例共享的上传流水（``(host_id, remote_path)``）。
    uploads: list[tuple[str, str]] = []
    #: 被真正删掉的远端路径（用于钉住"有没有乱删/有没有假称删过"）。
    removed: list[str] = []
    remove_ok: bool = True

    def __init__(self, ssh, settings) -> None:
        self._ssh = ssh
        self.whitelist = ""
        self.remote: dict[str, str] = type(self)._remote.setdefault(self._host_id, {})

    @property
    def _host_id(self) -> str:
        return str(getattr(getattr(self._ssh, "host", None), "id", "") or "unknown")

    def set_whitelist_root(self, root: str) -> None:
        self.whitelist = root

    def ensure_remote_dir(self, remote_dir: str):
        from firmware_manager.core.models.adapter_result import AdapterResult

        return AdapterResult.ok(message=f"目录就绪：{remote_dir}")

    def remote_exists(self, remote_path: str) -> bool:
        return remote_path in self.remote

    def remote_sha256(self, remote_path: str) -> str | None:
        return self.remote.get(remote_path)

    def remote_size(self, remote_path: str) -> int | None:
        return 1 if remote_path in self.remote else None

    def remove_file(self, remote_path: str):
        from firmware_manager.constants import ErrorCode
        from firmware_manager.core.models.adapter_result import AdapterResult

        type(self).removed.append(remote_path)
        self.remote.pop(remote_path, None)
        if not type(self).remove_ok:
            return AdapterResult.failed(ErrorCode.PERM_DENIED, "删不掉")
        return AdapterResult.ok(message="已删除")

    def upload(
        self,
        local: Path,
        remote_path: str,
        *,
        expected_sha256: str,
        callback: Any = None,
        on_measured: Any = None,
    ):
        from firmware_manager.constants import ErrorCode
        from firmware_manager.core.models.adapter_result import AdapterResult
        from firmware_manager.transport.sftp import (
            UPLOAD_PARTIAL_KEY,
            UPLOAD_RETRYABLE_KEY,
        )

        if type(self).script:
            type(self)._last = type(self).script.pop(0)
        action = type(self)._last
        type(self).uploads.append((self._host_id, remote_path))
        if action in {"interrupt", "landed"}:
            # ``put`` 半途失败会把远端文件**建起来/截断** —— "有没有残留半截文件"必须由
            # 远端状态回答，不能靠猜（真相确认也因此能明确判"不完整"）。
            self.remote[remote_path] = sha256_file(local) if action == "landed" else "0" * 64
            if callback is not None:
                callback(1024, 4096)  # 只传了一点点就断了
            return AdapterResult.failed(
                ErrorCode.UPLOAD_VERIFY_FAILED,
                "上传失败：acme.bin（SSH 连接/通道在传输中被提前关闭）",
                payload={UPLOAD_RETRYABLE_KEY: True, UPLOAD_PARTIAL_KEY: True},
            )
        if action == "denied":
            # 打开就被拒：远端**什么都没建出来**，因此这不是"半截文件"。
            return AdapterResult.failed(
                ErrorCode.UPLOAD_VERIFY_FAILED,
                "上传失败：acme.bin（远端拒绝写入：Permission denied）",
                payload={UPLOAD_RETRYABLE_KEY: False, UPLOAD_PARTIAL_KEY: True},
            )
        self.remote[remote_path] = sha256_file(local)
        if on_measured is not None:
            on_measured(local.stat().st_size, 0.5)
        return AdapterResult.ok(message=f"上传并校验通过：{Path(remote_path).name}")


@pytest.fixture
def distribution_env(monkeypatch: pytest.MonkeyPatch, settings_path, tmp_path: Path):
    """装好假 SFTP + 造两个待分发文件 + 两台假主机。"""
    from firmware_manager.config import load_settings
    from firmware_manager.core.models.host import Host
    from firmware_manager.transport import sftp as sftp_module

    # 模拟各台目标机上**真实存在着什么**（取即"空机器"）；故障注入开关与上传流水同理。
    _FakeSFTP._remote = {}
    _FakeSFTP.fail_paths = set()
    _FakeSFTP.upload_log = []
    monkeypatch.setattr(sftp_module, "SFTPManager", _FakeSFTP)

    firmware = tmp_path / "fw-2.10.0.6.bin"
    firmware.write_bytes(b"\x01" * 256)
    tool = tmp_path / "storcli64"
    tool.write_bytes(b"#!/bin/sh\n")

    items = (
        DistributionItem(
            kind="firmware",
            local_path=firmware,
            remote_name="acme-x-2.10.0.6__fw.bin",
            sha256=sha256_file(firmware),
            label="Acme X",
            version="2.10.0.6",
        ),
        *collect_tool_items([tool]),
    )
    hosts = [
        Host(id="srv-a", address="10.0.0.1", username="root"),
        Host(id="srv-b", address="10.0.0.2", username="root"),
    ]
    return {
        "settings": load_settings(settings_path),
        "items": items,
        "hosts": hosts,
        "tmp": tmp_path,
    }


def _run(env, *, failing_hosts: set[str] = frozenset(), remote_dir="/tmp/fwmanager/dist"):
    ssh_by_id: dict[str, _FakeSSH] = {}

    def factory(host):
        ssh = _FakeSSH(host, fail=host.id in failing_hosts)
        ssh_by_id[host.id] = ssh
        return ssh

    distributor = Distributor(settings=env["settings"], ssh_factory=factory)
    logs: list[str] = []
    report = distributor.distribute(
        hosts=env["hosts"], items=env["items"], remote_dir=remote_dir, progress=logs.append
    )
    return report, logs, ssh_by_id


def _uploads_by_host() -> dict[str, list[str]]:
    """把全局上传流水转成 ``host_id -> [remote_path]``（断言"每台都收到"用）。"""
    grouped: dict[str, list[str]] = {}
    for host_id, path in _FakeSFTP.upload_log:
        grouped.setdefault(host_id, []).append(path)
    return grouped


def test_distribute_sends_every_item_to_every_host(distribution_env) -> None:
    """**每台主机**都要收到**每个**文件 —— 这是本用例唯一要证明的事。

    断言必须按主机分组（``uploads_by_host``）：扁平的"某个路径出现过"无法区分
    "两台都传了"与"只传了一台"，而那正是分发最危险的失败形态。
    """
    report, logs, _ssh = _run(distribution_env)

    assert report.remote_dir == "/tmp/fwmanager/dist"
    assert len(report.ok_hosts) == 2
    assert not report.failed_hosts
    expected_paths = {
        f"/tmp/fwmanager/dist/{item.remote_name}" for item in distribution_env["items"]
    }
    uploads_by_host = _uploads_by_host()
    assert set(uploads_by_host) == {"srv-a", "srv-b"}, "两台主机都必须被分发到"
    for host_id, paths in uploads_by_host.items():
        assert set(paths) == expected_paths, f"{host_id} 收到的文件集不完整：{sorted(paths)}"
    assert any("开始分发" in line for line in logs)


def test_distribute_skips_files_that_are_already_there(distribution_env) -> None:
    """已存在且哈希一致 → 不重传（几百 MB 的镜像重传一次就是几分钟）。"""
    _run(distribution_env)
    _FakeSFTP.upload_log.clear()

    report, _logs, _ssh = _run(distribution_env)

    assert _FakeSFTP.upload_log == [], "第二次分发不该再传一遍"
    assert report.ok_hosts[0].skipped, "跳过项要如实登记"


def test_distribute_reports_connection_failure_per_host(distribution_env) -> None:
    """单台连不上只影响那一台：其余主机照常送达，失败原因写进结果。"""
    report, _logs, _ssh = _run(distribution_env, failing_hosts={"srv-b"})

    assert [item.host_id for item in report.ok_hosts] == ["srv-a"]
    assert [item.host_id for item in report.failed_hosts] == ["srv-b"]
    assert "认证失败" in report.failed_hosts[0].message


def test_distribute_stops_the_host_on_first_failure(distribution_env) -> None:
    """同一台主机上任一个文件失败即中止该主机剩余传输（半套文件更难排查）。"""
    _FakeSFTP.fail_paths = {"/tmp/fwmanager/dist/acme-x-2.10.0.6__fw.bin"}

    report, _logs, _ssh = _run(distribution_env)

    assert len(report.failed_hosts) == 2
    assert "半套文件" in report.render()
    # 工具不该在固件失败之后还被传上去
    uploaded = {path for _host, path in _FakeSFTP.upload_log}
    assert "/tmp/fwmanager/dist/storcli64" not in uploaded


def test_distribute_with_no_items_is_a_noop(distribution_env) -> None:
    distributor = Distributor(settings=distribution_env["settings"])
    logs: list[str] = []

    report = distributor.distribute(
        hosts=distribution_env["hosts"], items=(), remote_dir="/tmp/x", progress=logs.append
    )

    assert report.results == ()
    assert any("没有待分发的文件" in line for line in logs)


# ====================================================================== #
# 按主机范围分发（"只有装了那款卡的主机才收这份固件"）
# ====================================================================== #
def _scoped_env(manifests, hosts, firmware_pairs, devices_by_host):
    """``plan_host_scope`` 的最小输入（只用到 device_type / PCI ID / model 三个字段）。"""
    return {
        "hosts": hosts,
        "devices_by_host": devices_by_host,
        "firmware_pairs": firmware_pairs,
        "manifests": manifests,
    }


def test_plan_host_scope_skips_hosts_without_the_card(manifests, distribution_env) -> None:
    """**没那款卡的主机不收这份固件** —— 这是省带宽的核心断言。

    夹具 Manifest 认 ``1000:10e2`` 的 RAID 卡。srv-b 上只有别的卡，
    必须被判为"不需要"，且**不是静默丢弃**：``skipped`` 要如实登记。
    """
    from firmware_manager.core.models.device import Device
    from firmware_manager.core.models.host import Host
    from firmware_manager.distribute import plan_host_scope

    manifest = manifests[0]

    def _item():
        return DistributionItem(
            kind="firmware",
            local_path=Path(manifest.firmware.file),
            remote_name="acme.bin",
            sha256="0" * 64,
            version=manifest.target_version,
        )

    has_card = Host(id="srv-a", address="10.0.0.1", username="root")
    no_card = Host(id="srv-b", address="10.0.0.2", username="root")
    devices_by_host = {
        "srv-a": [
            Device(
                host_id="srv-a",
                device_type=manifest.device_type,
                pci_address="0000:3b:00.0",
                pci_vendor_id=manifest.identity.pci[0].vendor,
                pci_device_id=manifest.identity.pci[0].device,
            )
        ],
        "srv-b": [
            Device(
                host_id="srv-b",
                device_type="nic",
                pci_address="0000:5e:00.0",
                model="Intel I350",
            ),
        ],
    }

    scopes = plan_host_scope(
        hosts=[has_card, no_card],
        devices_by_host=devices_by_host,
        firmware_pairs=((manifest, _item()),),
    )
    by_id = {scope.host.id: scope for scope in scopes}

    assert by_id["srv-a"].needed, "机上有这款卡，必须收"
    assert not by_id["srv-b"].needed, "机上没有这款卡，不该收"
    assert by_id["srv-b"].skipped, "判否的项要如实登记，不能静默丢弃"
    assert "该型号" in by_id["srv-b"].reason


def test_plan_host_scope_keeps_hosts_with_no_device_snapshot(manifests) -> None:
    """**看不到设备清单的主机不判否** —— 它是唯一允许"宁可多送"的口子。

    "这台机器上没这台卡"与"读不到这台机器的设备清单"必须长得不一样：
    后者要人去看一眼；而判据不足时默认放行，才不会把该升的机器漏掉。
    """
    from firmware_manager.core.models.host import Host
    from firmware_manager.distribute import plan_host_scope

    host = Host(id="srv-x", address="10.0.0.9", username="root")
    scopes = plan_host_scope(
        hosts=[host],
        devices_by_host={"srv-x": []},  # 没扫过 / 扫描失败
        firmware_pairs=(),
    )

    assert scopes[0].needed is False
    assert "无法判断" in scopes[0].reason, "要说清是'判不出来'而不是'没有这台卡'"


def test_missing_image_does_not_shift_firmware_onto_another_manifest(
    tmp_path: Path, manifests, device_factory
) -> None:
    """两个 manifest：第一个镜像缺失、第二个存在 —— 配对与逐主机范围都不能串位。

    改动前的形态是"短的 items + 全量 manifests 两份按位置 ``zip``"：机上有第一个
    型号的主机会收到第二个型号的固件文件，真正有第二个型号的主机被判"没有该型号"、
    一个字节都收不到。本用例同时钉住配对（①）与逐主机范围（②）。
    """
    from types import SimpleNamespace

    from firmware_manager.core.models.host import Host
    from firmware_manager.core.models.manifest import FirmwareManifest
    from firmware_manager.distribute import collect_firmware_pairs, plan_host_scope

    present = manifests[0]
    missing = FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": "acme-a1-1.0.0",
            "vendor": "acme",
            "device_type": "raid",
            "adapter": "MockAdapter",
            "identity": {
                "pci": [{"vendor": "1ff2", "device": "2230"}],
                "models": ["2230-18i"],
            },
            "target_version": "1.0.0",
            "version": {"field": "FW Package", "regex": r"FW Package\s+([0-9.]+)"},
            "firmware": {"file": "firmware/2230-18i-1.0.0.bin", "sha256": "a" * 64},
            "upgrade": {"tool": "ps3cli", "min_tool_version": "1.0.0", "params": {}},
            "verify": {"expected_version": "1.0.0"},
            "rollback": {"supported": False},
            "reboot_required": False,
            "risk_level": "medium",
        }
    )
    present_image = tmp_path / "present.bin"
    present_image.write_bytes(b"\x01" * 64)
    absent_image = tmp_path / "absent.bin"  # 故意不创建：模拟"镜像文件在仓库里缺失"
    repo = SimpleNamespace(
        locate=lambda manifest: present_image if manifest.id == present.id else absent_image
    )

    pairs = collect_firmware_pairs(repo, [missing, present])

    # ① 存活项必须与它自己的 Manifest 成对，不能串到另一个型号
    assert len(pairs) == 1, "缺镜像的那一对应整体跳过"
    paired_manifest, only_item = pairs[0]
    assert paired_manifest is present, "存活项被配到缺失镜像的 manifest（配对错位）"
    assert only_item.remote_name.startswith(f"{present.id}__")

    # ② 逐主机范围：有第二个型号设备的主机要收，有第一个型号的主机不得被误判
    host_first = Host(id="srv-first", address="10.0.0.1", username="root")
    host_second = Host(id="srv-second", address="10.0.0.2", username="root")
    scopes = plan_host_scope(
        hosts=[host_first, host_second],
        devices_by_host={
            "srv-first": [
                device_factory(
                    host_id="srv-first",
                    device_id="d-first",
                    pci_vendor_id="1ff2",
                    pci_device_id="2230",
                    model="2230-18i",
                )
            ],
            "srv-second": [device_factory(host_id="srv-second", device_id="d-second")],
        },
        firmware_pairs=pairs,
    )
    by_id = {scope.host.id: scope for scope in scopes}

    assert by_id["srv-second"].needed, "有第二个型号设备的主机必须被判为需要该文件"
    assert only_item in by_id["srv-second"].items
    assert not by_id["srv-first"].needed, "第一个型号的镜像缺失，不该把第二个型号的固件误发给它"
    assert by_id["srv-first"].items == ()


def test_distribute_uses_per_host_items(distribution_env) -> None:
    """``items_by_host`` 给出时，**每台主机只收自己那一份**。

    ``plan_host_scope`` 全程是死代码 —— 没有任何调用方，所以它 ``Matcher``
    未导入这种事一直没被发现。本用例连同下面两条一起，把"范围判定真的接上了"
    钉死在分发器这一层。
    """
    env = distribution_env
    items = env["items"]

    def factory(host):
        return _FakeSSH(host)

    distributor = Distributor(settings=env["settings"], ssh_factory=factory)
    logs: list[str] = []

    distributor.distribute(
        hosts=env["hosts"],
        items=items,
        remote_dir="/tmp/fwmanager/dist",
        items_by_host={"srv-a": (items[0],), "srv-b": (items[1],)},
        progress=logs.append,
    )

    uploads = _uploads_by_host()
    assert set(uploads["srv-a"]) == {f"/tmp/fwmanager/dist/{items[0].remote_name}"}
    assert set(uploads["srv-b"]) == {f"/tmp/fwmanager/dist/{items[1].remote_name}"}


def test_distribute_does_not_connect_to_hosts_with_nothing_to_send(distribution_env) -> None:
    """**没东西可送的主机连都不建**。

    连上去建一个空目录再退出，除了刷一条假"成功"之外没有任何意义，
    还会让断网的主机把整批拖到超时才结束。
    """
    env = distribution_env
    items = env["items"]

    def factory(host):
        return _FakeSSH(host)

    distributor = Distributor(settings=env["settings"], ssh_factory=factory)
    logs: list[str] = []

    report = distributor.distribute(
        hosts=env["hosts"],
        items=items,
        remote_dir="/tmp/fwmanager/dist",
        items_by_host={"srv-a": items, "srv-b": ()},
        progress=logs.append,
    )

    uploads = _uploads_by_host()
    assert set(uploads) == {"srv-a"}, "没有件的 srv-b 不该被连"
    assert any("没有该型号的设备，跳过" in line for line in logs)
    by_id = {result.host_id: result for result in report.results}
    assert by_id["srv-b"].ok, "跳过不算失败（它本来就不需要这份文件）"
    assert by_id["srv-b"].uploaded == ()


def test_distribute_log_separates_contacted_from_bypassed(distribution_env) -> None:
    """日志里的"台数"必须与实际建连数一致 —— 避免用户看到"N 台主机"就以为 N 台都被打扰。

    **现场日志（2026-09-29）**：只有 srv-003 上插了本次选的卡，旧日志先写
    `"开始分发：…（3 台主机，并发 10）"`、后写 `"分发完成：3/3 台主机，2 个文件"`，
    用户据此质疑"为什么只有一台有选中设备、还往其他机器上分发"—— 实际 srv-001/002
    一行行都被 `"未建连、未传送"` 短路，但上面两行的数字把它们当"已送达"了。

    修法：预先按 items_by_host 分组，未建连主机不进线程池；日志拆为"建连 X / 未建连
    跳过 Y"，verdict 同口径。本用例钉住这三处措辞。不重新验证功能（上面已钉）。
    """
    env = distribution_env
    items = env["items"]
    distributor = Distributor(settings=env["settings"], ssh_factory=lambda host: _FakeSSH(host))
    logs: list[str] = []

    report = distributor.distribute(
        hosts=env["hosts"],
        items=items,
        remote_dir="/tmp/fwmanager/dist",
        items_by_host={"srv-a": items, "srv-b": ()},
        progress=logs.append,
    )

    head = next(line for line in logs if "开始分发" in line)
    assert "建连 1 台" in head and "未建连跳过 1 台" in head, head
    assert "3 台主机" not in head and "2 台主机" not in head, head
    verdict = report.verdict
    assert "建连送达 1/1" in verdict, verdict
    assert "未建连跳过 1 台" in verdict, verdict
    rendered = report.render()
    assert "未建连跳过" in rendered
    assert "已送达 0 个文件" not in rendered, "未建连主机不能再写'已送达 0 个文件'"
    by_id = {result.host_id: result for result in report.results}
    assert by_id["srv-b"].not_contacted is True
    assert by_id["srv-a"].not_contacted is False


def test_distribute_module_does_not_depend_on_the_job_pipeline() -> None:
    """分发**不建 Job / 不建 Task** —— 用"模块不依赖编排与数据库"作结构保证。

    这条边界是"分发失败永不回滚"的根据：没有 Task 就没有 FLASH_BOUNDARY、
    没有计数守恒、也没有回滚决策。哪天有人把分发塞进升级链路，这里会先红。
    """
    import firmware_manager.distribute as module

    source = Path(module.__file__).read_text(encoding="utf-8")

    for forbidden in (
        "orchestrator",
        "save_job",
        "UpgradeTask",
        "JobOrchestrator",
        "upsert_devices",
    ):
        assert forbidden not in source, forbidden


def test_report_render_explains_it_is_not_an_upgrade(distribution_env) -> None:
    """报告必须自己说清"分发 ≠ 可刷"，否则现场会以为传完就能升。"""
    report, _logs, _ssh = _run(distribution_env)

    text = report.render()
    assert "不代表设备可刷" in text
    assert "待分发" in text


def test_cancel_stops_before_processing_every_host(distribution_env) -> None:
    distributor = Distributor(
        settings=distribution_env["settings"], ssh_factory=lambda host: _FakeSSH(host)
    )

    report = distributor.distribute(
        hosts=distribution_env["hosts"],
        items=distribution_env["items"],
        remote_dir="/tmp/fwmanager/dist",
        should_stop=lambda: True,
    )

    assert report.cancelled is True
    assert "已取消" in report.verdict


# ---------------------------------------------------------------------- #
# CLI：fwmanager distribute --dry-run（与 GUI 共用同一份 Distributor）
# ---------------------------------------------------------------------- #
def _make_cli_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    """造一份"能跑"的 CLI 输入：临时固件仓库 + 临时清单 + 临时 settings。

    ⚠️ 不要拿 ``_fixture/fwrepo`` 当靶子：那份仓库的 ``MANIFESTS.sha256`` 是历史产物，
    与磁盘上的 manifest 已经对不上（整仓会被拒绝加载）。用 ``publish()`` 现造一份
    才与真实链路一致。
    """
    from firmware_manager.firmware_repo import FirmwareDraft, publish
    from firmware_manager.inventory import HostDraft, InventoryEditor

    repo = tmp_path / "fw"
    repo.mkdir()
    image = tmp_path / "fw-1.0.0.bin"
    image.write_bytes(b"\x01" * 64)
    publish(
        repo,
        FirmwareDraft(
            vendor="Acme",
            device_type="raid",
            model="X100",
            version="1.0.0",
            bin_path=image,
            adapter="MockAdapter",
            tool="acmecli",
            pci_vendor="1abc",
            pci_device="00e6",
        ),
    )
    inventory = tmp_path / "hosts.yaml"
    editor = InventoryEditor(inventory)
    editor.upsert(HostDraft(id="srv-a", address="10.0.0.1", username="root", enabled=True))
    editor.upsert(HostDraft(id="srv-b", address="10.0.0.2", username="root", enabled=False))
    editor.save()
    # settings 也现造：测试套件必须自足，不依赖仓库里的开发期夹具 _fixture/
    # （那份夹具已随本次"清理开发期残留"删除 —— 与 conftest.py 的设计原则一致）。
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        "execution:\n  max_hosts: 4\n  max_devices_per_host: 2\n",
        encoding="utf-8",
        newline="",
    )
    return repo, inventory, settings


def test_cli_distribute_dry_run_lists_files_without_transferring(tmp_path: Path) -> None:
    """``--dry-run`` 只列清单、**不做任何传输** —— 现场用它确认"要往哪儿送什么"。"""
    import json

    from click.testing import CliRunner

    from firmware_manager.cli.main import cli

    repo, inventory, settings = _make_cli_inputs(tmp_path)
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "distribute",
            "-i",
            str(inventory),
            "--firmware",
            str(repo),
            "--remote-dir",
            "/opt/fwmanager/dist",
            "--dry-run",
            "--format",
            "json",
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["dry_run"] is True
    assert payload["remote_dir"] == "/opt/fwmanager/dist"
    # 只有 enabled=true 的主机参与（srv-b 是"不纳管"）
    assert payload["hosts"] == ["srv-a"]
    assert [item["kind"] for item in payload["files"]] == ["firmware"]


def test_cli_distribute_dry_run_can_send_tools_only(tmp_path: Path) -> None:
    """不带 ``--firmware`` 时也能只送工具 —— "目标机没装厂商 CLI"正是它的主用途。"""
    import json

    from click.testing import CliRunner

    from firmware_manager.cli.main import cli

    _repo, inventory, settings = _make_cli_inputs(tmp_path)
    tool = tmp_path / "storcli64"
    tool.write_bytes(b"#!/bin/sh\n")

    result = CliRunner().invoke(
        cli,
        [
            "distribute",
            "-i",
            str(inventory),
            "--tool",
            str(tool),
            "--dry-run",
            "--format",
            "json",
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [item["kind"] for item in payload["files"]] == ["tool"]
    assert payload["files"][0]["remote_name"] == "storcli64"


def test_cli_distribute_rejects_a_relative_remote_dir(tmp_path: Path) -> None:
    """相对路径会被 CLI 以**参数误用**（退出码 2）拒绝，而不是硬着头皮往当前目录写。"""
    from click.testing import CliRunner

    from firmware_manager.cli.main import cli

    repo, inventory, settings = _make_cli_inputs(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "distribute",
            "-i",
            str(inventory),
            "--firmware",
            str(repo),
            "--remote-dir",
            "relative/dir",
            "--dry-run",
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )

    assert result.exit_code == 2, result.output
    assert "绝对路径" in result.output


def test_cli_distribute_needs_something_to_send(tmp_path: Path) -> None:
    """既没给 --firmware 也没给 --tool 时要说清"该给什么"，而不是静默成功。"""
    from click.testing import CliRunner

    from firmware_manager.cli.main import cli

    _repo, inventory, settings = _make_cli_inputs(tmp_path)
    result = CliRunner().invoke(
        cli,
        [
            "distribute",
            "-i",
            str(inventory),
            "--workspace",
            str(tmp_path / "ws"),
            "--settings",
            str(settings),
        ],
    )

    assert result.exit_code != 0
    assert "没有要分发的文件" in result.output


# ---------------------------------------------------------------------- #
# 传输中断的重试：一次链路抖动不该判死整台机器（现场 2026-10-19 srv-005）
# ---------------------------------------------------------------------- #
@pytest.fixture
def retry_env(monkeypatch: pytest.MonkeyPatch, settings_path, tmp_path: Path):
    """**一台主机 + 一个文件**：重试路径必须可预期（见 :class:`_RetrySFTP` 的说明）。"""
    from firmware_manager.config import load_settings
    from firmware_manager.core.models.host import Host
    from firmware_manager.transport import sftp as sftp_module

    _RetrySFTP.script = []
    _RetrySFTP._last = "ok"
    _RetrySFTP._remote = {}
    _RetrySFTP.uploads = []
    _RetrySFTP.removed = []
    _RetrySFTP.remove_ok = True
    monkeypatch.setattr(sftp_module, "SFTPManager", _RetrySFTP)

    firmware = tmp_path / "fw-2.10.0.6.bin"
    firmware.write_bytes(b"\x01" * 256)
    item = DistributionItem(
        kind="firmware",
        local_path=firmware,
        remote_name="acme-x-2.10.0.6__fw.bin",
        sha256=sha256_file(firmware),
        label="Acme X",
        version="2.10.0.6",
    )
    return {
        "settings": load_settings(settings_path),
        "items": (item,),
        "hosts": [Host(id="srv-a", address="10.0.0.1", username="root")],
        "path": f"/tmp/fwmanager/dist/{item.remote_name}",
    }


def _with_attempts(settings, attempts: int):
    """只覆盖"重试次数"这一个旋钮，不重建整份配置。"""
    execution = settings.execution.model_copy(update={"max_upload_attempts": attempts})
    return settings.model_copy(update={"execution": execution})


def _run_retry(env, *, settings=None, fail_from: int | None = None):
    ssh_by_id: dict[str, _FakeSSH] = {}

    def factory(host):
        ssh = _FakeSSH(host, fail_from=fail_from)
        ssh_by_id[host.id] = ssh
        return ssh

    distributor = Distributor(settings=settings or env["settings"], ssh_factory=factory)
    logs: list[str] = []
    report = distributor.distribute(
        hosts=env["hosts"],
        items=env["items"],
        remote_dir="/tmp/fwmanager/dist",
        progress=logs.append,
    )
    return report, logs, ssh_by_id


def test_link_interrupt_is_retried_after_a_real_reconnect(retry_env) -> None:
    """现场形态就是这一条：传一半 EOFError，**重跑一次就好了**（实测已证）。

    重连是重试的前提：paramiko 出错时会关掉整条 transport，在原地重试只会
    第二次立刻失败（"SSH session not active"），还把真实原因盖掉。
    """
    _RetrySFTP.script = ["interrupt", "ok"]

    report, logs, ssh_by_id = _run_retry(retry_env)

    assert len(report.ok_hosts) == 1
    assert not report.failed_hosts, report.render()
    assert ssh_by_id["srv-a"].connects == 2, "重试前必须真的重连过"
    assert [path for _host, path in _RetrySFTP.uploads] == [retry_env["path"]] * 2
    assert any("第 2/3 次传输" in line for line in logs)


def test_bytes_that_actually_landed_are_confirmed_instead_of_reuploaded(retry_env) -> None:
    """连接是在字节落地**之后**才断的：真相确认直接判成功，不白重传一遍。"""
    _RetrySFTP.script = ["landed"]

    report, logs, _ssh = _run_retry(retry_env)

    assert not report.failed_hosts, report.render()
    assert len(_RetrySFTP.uploads) == 1, "远端哈希已一致就不该再传"
    assert any("未重传" in line for line in logs)


def test_fatal_upload_failure_is_not_retried(retry_env) -> None:
    """权限不足：再传一遍结果一样 —— 不许刷日志、不许白等、更不许假称删过文件。"""
    _RetrySFTP.script = ["denied"]

    report, _logs, ssh_by_id = _run_retry(retry_env)

    assert report.failed_hosts
    assert len(_RetrySFTP.uploads) == 1
    assert ssh_by_id["srv-a"].connects == 1
    assert "已重连重试" not in report.render()
    # 打开就被拒时远端什么都没建出来：``rm -f`` 对不存在的路径也返回 0，
    # 所以这里必须有"远端确实存在"这一问，否则就会编出一句"已删除残留文件"。
    assert _RetrySFTP.removed == []
    assert "已删除远端残留的半截文件" not in report.render()


def test_reconnect_failure_stops_retrying_and_says_so(retry_env) -> None:
    """重连都连不上时不许硬撑：一次说清，而不是把同一个失败连报三遍。"""
    _RetrySFTP.script = ["interrupt"]

    report, _logs, ssh_by_id = _run_retry(retry_env, fail_from=2)

    assert report.failed_hosts
    assert ssh_by_id["srv-a"].connects == 2, "第一次建连成功，重连那一次失败"
    assert len(_RetrySFTP.uploads) == 1, "重连失败后不该再试"
    assert "重连失败" in report.render()


def test_partial_upload_is_deleted_and_the_loss_is_reported(retry_env) -> None:
    """三次都断：停机前必须清掉半截文件并说清 —— "半套文件比没有文件更难排查"。"""
    _RetrySFTP.script = ["interrupt"]

    report, _logs, ssh_by_id = _run_retry(retry_env)

    assert report.failed_hosts
    assert len(_RetrySFTP.uploads) == 3, "默认 3 次尝试 = 1 次正常 + 2 次重试"
    assert ssh_by_id["srv-a"].connects == 3
    assert _RetrySFTP.removed == [retry_env["path"]]
    text = report.render()
    assert "已删除远端残留的半截文件" in text
    assert "已重连重试 2 次" in text
    # 失败信息要能让现场判断"传了多少"，而不是只说一句失败
    assert "本次已传 1.0 KB/4.0 KB" in text


def test_max_upload_attempts_one_disables_retry(retry_env) -> None:
    """``execution.max_upload_attempts: 1`` = 明确要求不重试（配置必须被尊重）。"""
    _RetrySFTP.script = ["interrupt"]

    report, _logs, ssh_by_id = _run_retry(
        retry_env, settings=_with_attempts(retry_env["settings"], 1)
    )

    assert report.failed_hosts
    assert len(_RetrySFTP.uploads) == 1
    assert ssh_by_id["srv-a"].connects == 1
    assert "已重连重试" not in report.render()
