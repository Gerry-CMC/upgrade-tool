"""③ 固件及工具传送**不把"本次扫描 SSH 不可达"的主机当收件人**（2026-10-03 现场）。

**现场日志**（5 台主机，选 Linkdata 3260-18i 8G）：

* srv-001 认出了设备、但不匹配所选型号 —— ③ 正确地跳过、不建连；
* srv-002 / srv-003 本次扫描 **SSH 超时**（0 设备），可 ③ 照样去连它们，每台白等一次
  建连超时后记成失败 —— 一键升级于是以「✗ 第 ③ 步传送未全部成功：srv-002、srv-003」
  停下，而真正要刷的那几台本来毫无问题。

根因是**两条链路的判据源不同**：

* ② 生成计划按 ``_unreachable_host_ids`` 用**本次扫描**的结果把不可达主机整批剔除，
  「日志」页里也写明了"其库内设备为上次扫描残留，连不上无法刷写"；
* ③ 传送却把范围判定整个交给 ``plan_host_scope``，而它的输入是
  ``ctx.repo.devices_of()`` —— **数据库里的旧台账**。``upsert_devices`` 只增不删
  （扫描到 0 台设备时直接返回，从不删既有行），主机连不上时那几行正是**上次成功
  扫描**留下的，看上去"机上有这款卡"，于是不可达主机被当成了正常收件人。

本文件钉住：不可达主机**在范围判定之前**就被剔掉，而且这件事在「日志」页里说得出来。
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

pytestmark = pytest.mark.failure_scenario

#: ``gui.presentation._scan_failure_verdict`` 认这个错误码为「不可达」。
_UNREACHABLE_CODE = "SSH_CONNECT_FAILED"


def _scan_failure(host_id: str) -> dict:
    """一条真实的"SSH 连不上"扫描明细（字段与 ``ScanWorker`` 的上报一致）。"""
    message = f"主机 {host_id} 全部 Adapter 发现失败：SSH 连接失败（TCP 连接超时）"
    return {
        "host_id": host_id,
        "status": "FAILED",
        "error_code": _UNREACHABLE_CODE,
        "message": message,
        "adapter_errors": [message],
        "adapter_error_codes": [_UNREACHABLE_CODE],
        "diagnosis": "ssh_unreachable",
        "unsupported": [],
    }


def _card(host_id: str):
    """夹具 Manifest（raid / 1000:10e2 / BD01）认得的一张卡。"""
    from firmware_manager.constants import ControllerMode, DeviceType, HealthStatus
    from firmware_manager.core.models.device import Device

    return Device(
        device_id=f"d-{host_id}-3b00",
        host_id=host_id,
        device_type=DeviceType.RAID,
        vendor="broadcom",
        model="9440-8i",
        pci_address="0000:3b:00.0",
        pci_vendor_id="1000",
        pci_device_id="10e2",
        board_id="BD01",
        controller_mode=ControllerMode.RAID,
        adapter="MockAdapter",
        health=HealthStatus.OPTIMAL,
    )


def _spy(captured: dict):
    """替身：只记录参数，**不起真线程**（真线程会去 SSH 连 172.17.x.x）。"""

    def _fake_start(*, hosts, items, remote_dir, on_done=None, items_by_host=None):
        captured["hosts"] = [host.id for host in hosts]
        captured["items"] = [item.remote_name for item in items]
        captured["by_host"] = {
            host_id: [item.remote_name for item in own]
            for host_id, own in (items_by_host or {}).items()
        }

    return _fake_start


def _ready(ctx, manifests, firmware_repo_root, window, *, unreachable: tuple[str, ...] = ()):
    """把窗口支到"``_wizard_distribute`` 只差范围判定"的状态，返回名册与记录器。

    **两台主机在库里都留一份上次扫描的设备**：这正是"残留台账把不可达主机装成正常
    收件人"的机制 —— srv-002 现在连不上，可那几行退不掉。
    """
    from firmware_manager.core.models.host import Host
    from firmware_manager.distribute import collect_firmware_pairs

    hosts = [
        Host(id="srv-001", address="172.17.229.55", username="root", enabled=True),
        Host(id="srv-002", address="172.17.236.70", username="root", enabled=True),
    ]
    for host in hosts:
        ctx.repo.upsert_host(host)
        ctx.repo.upsert_devices([_card(host.id)])

    window._require_inventory = lambda: ctx
    window._enabled_hosts = lambda _ctx: list(hosts)
    window.firmware_edit.setText(str(firmware_repo_root))
    pairs = collect_firmware_pairs(ctx.firmware_repo_at(firmware_repo_root), manifests)
    window._firmware_distribution_items = lambda _ctx, _root: (pairs, tuple(manifests), ())
    # 工具那一半与本用例无关（它绑在固件的 ``upgrade.tool`` 上，另有用例钉）。
    window._product_tool_items = lambda _root, _manifests: ((), (), {})
    window._scan_failures = [_scan_failure(host_id) for host_id in unreachable]
    captured: dict = {}
    window._start_distribute = _spy(captured)
    # 向导页自 2026-10-26 起没有输出框：结果统一在「日志」页，清空日志即可。
    window._clear_log()
    return {host.id: host for host in hosts}, captured


@pytest.fixture()
def window():
    """一个真实 MainWindow（不连真主机、不起后台线程）。"""
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    win = MainWindow()
    # `_warn` 会弹**模态框**（`QMessageBox.warning`）—— 无头/CI 上会直接挂住用例。
    win._warns: list[str] = []
    win._warn = lambda message: win._warns.append(str(message))  # type: ignore[method-assign]
    yield win
    # 用例可能起过真 QThread（`_run_worker`）——必须收干净，否则 QThread 在解释器销毁
    # 阶段仍活着会让进程挂死（症状是"用例全 PASSED，pytest 不退出"）。
    thread = win._thread
    if thread is not None and thread.isRunning():
        thread.quit()
        thread.wait(3000)


def test_unreachable_host_never_becomes_a_distribution_target(
    ctx, manifests, firmware_repo_root, window
) -> None:
    """本次扫描 SSH 不可达的主机不进收件人名单 —— 否则它会以「失败」收场并拦停整批。"""
    from firmware_manager.core.matcher.matcher import Matcher

    _hosts, captured = _ready(ctx, manifests, firmware_repo_root, window, unreachable=("srv-002",))

    # 先钉住**前提**：库里那份残留台账确实「匹配得上」本次要传的固件 ——
    # 没有这条前提，本用例就是空的（不可达主机本来就凑不出收件人）。
    stale = ctx.repo.devices_of("srv-002")
    assert stale, "库里应当留着上次扫描的设备（upsert_devices 只增不删）"
    assert any(Matcher.manifest_matches_device(manifests[0], item) for item in stale), (
        "残留台账必须匹配本次固件 —— 否则它不是被 ③ 的旧口径放行的原因"
    )

    assert window._wizard_distribute() is True

    assert captured["hosts"] == ["srv-001"], "不可达主机不该进入传送名单（含建连）"
    assert "srv-002" not in captured["by_host"], "更不该拿到任何一份文件"
    text = window.log_view.toPlainText()
    assert "已跳过 1 台本次扫描 SSH 不可达的主机" in text, "跳过要能看见，不能静默少一台"
    assert "srv-002" in text, "要点名是哪一台，用户才能去修那一台的网络"


def test_reachable_host_still_receives_its_own_share(
    ctx, manifests, firmware_repo_root, window
) -> None:
    """剔除不可达主机**不影响**可达主机该收的那一份（上一条的反向对照）。"""
    _hosts, captured = _ready(ctx, manifests, firmware_repo_root, window, unreachable=("srv-002",))

    assert window._wizard_distribute() is True

    assert captured["items"], "本次要传的文件不能被范围判定吃掉"
    assert captured["by_host"]["srv-001"] == list(captured["items"])
    assert "1/1 台主机" in window.log_view.toPlainText(), (
        "分母是**本轮真的要建连的主机数**，才不会被读成「该传 2 台却只传了 1 台」"
    )


def test_all_hosts_unreachable_stops_before_any_connection(
    ctx, manifests, firmware_repo_root, window
) -> None:
    """一台都连不上：**不起 Worker**（不做无谓建连），并说清下一步修什么。"""
    _hosts, captured = _ready(
        ctx, manifests, firmware_repo_root, window, unreachable=("srv-001", "srv-002")
    )

    assert window._wizard_distribute() is False
    assert captured == {}, "全部不可达时不该起分发 Worker"
    assert any("全部 SSH 不可达" in message for message in window._warns)
    assert any("扫描设备" in message for message in window._warns), "要给可执行的下一步"


def test_no_scan_failures_keeps_every_enabled_host(
    ctx, manifests, firmware_repo_root, window
) -> None:
    """没扫过 / 扫描里没有不可达主机时：行为与从前一致，一台都不剔。

    这条是**边界**而不是废话：``_unreachable_host_ids`` 在 ``_scan_failures`` 为空时
    返回空集（离线 ``--from-inventory`` 规划、以及"没扫描就点传送"都走这条），
    若哪天改成"默认全剔"，可达的主机会一个文件都收不到。
    """
    _hosts, captured = _ready(ctx, manifests, firmware_repo_root, window, unreachable=())

    assert window._wizard_distribute() is True

    assert captured["hosts"] == ["srv-001", "srv-002"], "没有不可达证据就不该剔任何主机"
    assert "不可达" not in window.log_view.toPlainText()


def test_stale_ledger_would_send_to_the_dead_host_without_the_filter(
    ctx, manifests, firmware_repo_root, window, monkeypatch
) -> None:
    """**反向对照**：拿掉「不可达」这一维之后，残留台账会让不可达主机照样收件。

    这条钉的是**机制**而不是行为 —— 它证明上面那条用例不是空转（不可达主机确实
    凑得出收件人）。若哪天 ``upsert_devices`` 改成「扫不到就删旧行」，本用例会红，
    提醒维护者：护栏已经变成台账本身，别再依赖这条。
    """
    _hosts, captured = _ready(ctx, manifests, firmware_repo_root, window, unreachable=("srv-002",))
    monkeypatch.setattr(window, "_unreachable_host_ids", lambda: set(), raising=False)

    assert window._wizard_distribute() is True

    assert captured["hosts"] == ["srv-001", "srv-002"], (
        "没有「不可达」这一维时，库里的残留设备会把连不上的主机装成正常收件人"
    )
