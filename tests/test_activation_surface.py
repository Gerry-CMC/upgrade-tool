"""固件「生效方式」的展示口径 —— 刷之前就说清"普通重启够不够"（2026-10-13）。

现场：声明 ``power_cycle_required`` 的卡**普通重启不生效**。旧实现里生效方式在
界面上**完全不可见**，操作员在第 2 步选完「机器是否重启」就开刷，刷完版本没变
才发现还得断电冷启动 —— 而这一步本可以在刷之前就告诉他。

本文件钉三件事：

1. **文案与命令只有一处**（:mod:~firmware_manager.core.activation）：升级后校验的
   归因提示、报告的处置建议、界面第 2 步、CLI ``plan`` 摘要都引用它。各写一份必然
   漂移（"待人工处置口径"就是这么出过事的）。
2. **命令是 ipmitool … chassis power cycle**。2026-10-14 修订后：平台**会**由主控机
   带外下发它，被控机 KCS 兜底（§14 / 决策 D3 已相应收窄为"带外写只此一条"）。
   作为"带外不可达时现场照着手敲"的兜底口径，它仍必须原样出现在提示里。
3. 界面第 2 步与 CLI 摘要在**刷之前**就把它说出来。
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.constants import Activation, Component, ErrorCode, PlanAction
from firmware_manager.core.activation import (
    ACTIVATION_LABELS,
    POWER_CYCLE_COMMAND,
    UPLOAD_ACTIVATION_CHOICES,
    ac_power_off_notice,
    activation_declaration,
    activation_label,
    activation_notice,
    choice_index,
    choice_label,
    declared_choice,
    needs_ac_power_cycle,
    needs_cold_boot,
    needs_power_cycle,
    power_cycle_command,
    power_cycle_notice,
)
from firmware_manager.core.models.plan import (
    ComponentPlan,
    PlanScope,
    PlanSummary,
    UpgradePlanDocument,
    UpgradePlanEntry,
)

if sys.platform == "linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# ---------------------------------------------------------------------- #
# 1. 展示口径（单一来源）
# ---------------------------------------------------------------------- #
def test_every_activation_has_a_chinese_label() -> None:
    """四种生效方式都要有中文标签 —— 界面这一列不允许出现空串或英文枚举。"""
    for activation in Activation:
        label = activation_label(activation)
        assert label and not label.startswith(("hot_", "reboot_", "power_")), label
        assert ACTIVATION_LABELS[activation] == label


def test_unknown_and_missing_activation_do_not_crash_the_table() -> None:
    """``None`` / 未登记值也要给得出显示文本（表格 ``"读不到"`` 时走这里）。"""
    assert activation_label(None) == "-"
    assert activation_label("brand_new_mode") == "brand_new_mode"


def test_only_power_cycle_counts_as_power_cycle() -> None:
    """``needs_power_cycle`` 只管**平台自动下发**那一种，AC 完全掉电不算。

    混进来会让计划期给 AC 条目也盖 ``power_cycle_after_upgrade``，从而触发冷启动
    通道预检并真的发出 ``chassis power cycle`` —— 与"不下发任何命令"的口径相反。
    """
    assert needs_power_cycle(Activation.POWER_CYCLE_REQUIRED)
    assert not needs_power_cycle(Activation.AC_POWER_CYCLE_REQUIRED)
    assert not needs_power_cycle(Activation.REBOOT_REQUIRED)
    assert not needs_power_cycle(Activation.HOT_APPLY)
    assert not needs_power_cycle(None)

    assert needs_ac_power_cycle(Activation.AC_POWER_CYCLE_REQUIRED)
    assert not needs_ac_power_cycle(Activation.POWER_CYCLE_REQUIRED)
    assert not needs_ac_power_cycle(None)

    # 界面标红 / 排严看的是"普通重启够不够"：冷启动与 AC 完全掉电都算。
    assert needs_cold_boot(Activation.POWER_CYCLE_REQUIRED)
    assert needs_cold_boot(Activation.AC_POWER_CYCLE_REQUIRED)
    assert not needs_cold_boot(Activation.REBOOT_REQUIRED)
    assert not needs_cold_boot(None)


def test_hot_apply_has_no_pre_flash_notice() -> None:
    """刷完即生效的卡不该占版面 —— 只有非热生效才提示。"""
    assert activation_notice(Activation.HOT_APPLY) is None
    assert activation_notice(None) is None
    assert "重启" in (activation_notice(Activation.REBOOT_REQUIRED) or "")
    assert "断电冷启动" in (activation_notice(Activation.POWER_CYCLE_REQUIRED) or "")
    ac_notice = activation_notice(Activation.AC_POWER_CYCLE_REQUIRED) or ""
    assert "AC 完全掉电" in ac_notice
    assert "不会下发" in ac_notice, "必须说清平台不下发命令，否则现场会坐着等它自己发"
    assert ac_power_off_notice() == ac_notice


# ---------------------------------------------------------------------- #
# 2. 断电冷启动命令
# ---------------------------------------------------------------------- #
def test_power_cycle_command_is_ipmitool_power_cycle() -> None:
    """用户 2026-10-13 的口径：断电冷启动就是 ``ipmitool … chassis power cycle``。

    ``power cycle`` = 断电 + 上电，与热重启（``shutdown -r``）的区别正是 PCIe 槽位
    有没有真正掉电 —— 声明 ``power_cycle_required`` 的卡只在掉电后才重载固件。
    """
    assert POWER_CYCLE_COMMAND.startswith("ipmitool ")
    assert POWER_CYCLE_COMMAND.endswith("chassis power cycle")
    # 口令走 ``-f``（口令文件）而不是 ``-P``（argv 里同机可读）—— 与 liveness.py 同口径。
    assert " -f " in POWER_CYCLE_COMMAND
    assert " -P " not in POWER_CYCLE_COMMAND


def test_command_needs_all_three_arguments_or_stays_a_template() -> None:
    """三项实参**齐**才替换；半截实参拼出的命令看着能敲、一敲就错，比占位符更坑。"""
    assert power_cycle_command() == POWER_CYCLE_COMMAND
    assert power_cycle_command(bmc_address="10.0.0.9") == POWER_CYCLE_COMMAND
    assert power_cycle_command(bmc_address="10.0.0.9", username="ADMIN") == POWER_CYCLE_COMMAND
    concrete = power_cycle_command(
        bmc_address="10.0.0.9", username="ADMIN", password_file="/run/bmc.pw"
    )
    assert concrete == (
        "ipmitool -I lanplus -H 10.0.0.9 -U ADMIN -f /run/bmc.pw chassis power cycle"
    )


def test_notice_carries_the_command_and_who_runs_it() -> None:
    notice = power_cycle_notice()
    assert "断电冷启动" in notice
    assert "普通重启" in notice
    assert POWER_CYCLE_COMMAND in notice
    assert "BMC" in notice


# ---------------------------------------------------------------------- #
# 3. 刷后提示 / 报告建议与刷前提示**同源**（不许各写一份）
# ---------------------------------------------------------------------- #
def test_verify_hint_and_report_advice_share_the_same_command() -> None:
    """校验归因提示与报告建议都必须原样带上同一条命令。

    各写一份时，最典型的漂移就是"改了命令、另一处还写着老语法"——现场照着敲报错。
    """
    from firmware_manager.core.report.reporter import _ERROR_CODE_ADVICE
    from firmware_manager.core.verify.verifier import _POWER_CYCLE_NOTE

    assert POWER_CYCLE_COMMAND in _POWER_CYCLE_NOTE
    advice = _ERROR_CODE_ADVICE[ErrorCode.VERIFY_VERSION_MISMATCH]
    assert POWER_CYCLE_COMMAND in advice


# ---------------------------------------------------------------------- #
# 4. CLI ``plan`` 摘要：非热生效产品在刷之前点名
# ---------------------------------------------------------------------- #
def _document() -> UpgradePlanDocument:
    entry = UpgradePlanEntry(
        host_id="srv-001",
        device_id="d-0000_41_00_0",
        pci_address="0000:41:00.0",
        current_version="1.0",
        target_version="2.0",
        firmware_id="firmware-x",
        firmware_sha256="a" * 64,
        action=PlanAction.UPGRADE,
    )
    return UpgradePlanDocument(
        generated_at=datetime.now(timezone.utc),
        generator="fwmanager plan",
        firmware_repo_hash="b" * 64,
        snapshot_hash="c" * 64,
        scope=PlanScope(hosts=("srv-001",)),
        summary=PlanSummary(
            devices_total=1,
            matched=1,
            no_match=0,
            unsupported=0,
            rollback_ready=0,
            upgrade_planned=1,
            reboot_after_upgrade=1,
        ),
        plans=[entry],
    )


def test_plan_summary_names_the_power_cycle_products() -> None:
    """摘要里必须有生效方式一段，且带上可直接照敲的冷启动命令。"""
    from firmware_manager.cli.plan import _render

    out = _render(
        ["srv-001"],
        _document(),
        Path("plan.yaml"),
        activation_notes=(f"Linkdata 3260-10i 2.0：{power_cycle_notice()}",),
    )

    assert "生效方式" in out
    assert "Linkdata 3260-10i 2.0" in out
    assert POWER_CYCLE_COMMAND in out
    # 声明的来源是固件，执行期重启仍只认操作员的选择 —— 标题要把这层关系写出来，
    # 否则现场会以为"摘要说要冷启动"等于工具会去做。
    assert "--reboot/--reboot-for" in out


def test_plan_summary_gains_no_empty_section_when_all_hot_apply() -> None:
    """全是热生效产品时不多一段空标题（默认参数必须什么都不加）。"""
    from firmware_manager.cli.plan import _render

    out = _render(["srv-001"], _document(), Path("plan.yaml"))

    assert "生效方式" not in out
    assert "断电冷启动" not in out


def test_plan_summary_lists_a_pair_block_entry_without_crashing() -> None:
    """被阻断的**同升**条目（两个组件）在「需人工关注」明细里不许崩。

    修复前这一格直接读 ``entry.current_version``：双组件上那条单值视图会**抛**
    （见 ``_sole_component``），整个 ``plan`` 摘要打不出来。版本按组件拼接后，
    单组件输出逐字不变，双组件把所有版本号都摆在同一格。
    """
    from firmware_manager.cli.plan import _render

    document = _document()
    document.plans.append(
        UpgradePlanEntry(
            host_id="srv-002",
            device_id="d-0000_42_00_0",
            action=PlanAction.BLOCK,
            reason=ErrorCode.COMPONENT_COMMAND_MISSING,
            components=(
                ComponentPlan(
                    component=Component.CPLD, current_version="V01", target_version="V10"
                ),
                ComponentPlan(
                    component=Component.FIRMWARE,
                    current_version="2.10.0.7",
                    target_version="2.10.0.9",
                ),
            ),
        )
    )

    out = _render(["srv-001", "srv-002"], document, Path("plan.yaml"))

    assert "srv-002" in out, "被阻断的同升条目必须在明细里点名"
    assert "CPLD V01；固件 2.10.0.7→CPLD V10；固件 2.10.0.9" in out


# ---------------------------------------------------------------------- #
# 5. 界面第 2 步：刷之前的最后一道提醒
# ---------------------------------------------------------------------- #
@pytest.fixture
def window():
    """一个干净的 ``MainWindow``（无头 Qt；窗口在用例边界由 conftest 统一销毁）。"""
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    from gui.main import MainWindow

    return MainWindow()


def test_firmware_table_has_an_activation_column(window) -> None:
    """「生效方式」紧跟「机器是否重启」—— 固件声明的与操作员选的并排看。"""
    headers = [
        window.firmware_table.horizontalHeaderItem(c).text()
        for c in range(window.firmware_table.columnCount())
    ]
    # 2026-10-16 组件同升：版本列**每组件一列**（「目标版本」= 固件，
    # 「CPLD 目标版本」= CPLD），列序固定 7 列。
    assert headers == [
        "产品型号",
        "固件目录",
        "目标版本",
        "CPLD 目标版本",
        "机器是否重启",
        "生效方式",
        "状态",
    ]


def test_activation_cell_warns_about_power_cycle(window) -> None:
    """``power_cycle_required`` 的那一格要**看得见**（标红 + ⚠），并把命令挂在提示里。"""
    from PySide6.QtCore import Qt

    cell = window._activation_item(Activation.POWER_CYCLE_REQUIRED)

    assert cell.text().startswith("⚠")
    assert "断电冷启动" in cell.text()
    assert cell.foreground().color() == Qt.GlobalColor.red
    # 2026-10-19 起格内改**短**标签（同升要并排放两个组件，长标签会撑爆单元格）：
    # 括号里那句"普通重启不生效"连同完整文案移到 tooltip —— 缩短不能以丢信息为代价，
    # 这里钉住信息仍在 tooltip 里（见 gui/refresh._activation_item）。
    assert "普通重启不生效" in cell.toolTip()
    assert power_cycle_notice() in cell.toolTip()
    assert POWER_CYCLE_COMMAND in cell.toolTip()


def test_activation_cell_for_reboot_and_hot_apply(window) -> None:
    """另两种生效方式也要说得出话，但**不**吓人（不标红、不提电源指令）。"""

    reboot_cell = window._activation_item(Activation.REBOOT_REQUIRED)
    assert reboot_cell.text() == "需重启后生效", "格内是短标签（见 gui/refresh._activation_text）"
    assert "需重启主机后生效" in reboot_cell.toolTip(), "完整文案由 tooltip 承载"
    assert not reboot_cell.text().startswith("⚠")
    assert POWER_CYCLE_COMMAND not in reboot_cell.toolTip()

    hot_cell = window._activation_item(Activation.HOT_APPLY)
    assert hot_cell.text() == "刷完即生效"
    assert "刷完即生效（无需重启）" in hot_cell.toolTip()

    unknown = window._activation_item(None)
    assert unknown.text() == "-"
    assert "manifest" in unknown.toolTip()


def test_version_change_rewires_the_activation_cell(window) -> None:
    """生效方式随**版本**变：换了目标版本，那一格必须跟着重画。"""
    from PySide6.QtWidgets import QTableWidgetItem

    class _StubProduct:
        key = "k"

    class _StubCatalog:
        def get(self, _key):
            return _StubProduct()

    window._catalog = _StubCatalog()
    window._firmware_row_of = {"k": 0}
    window.firmware_table.setRowCount(1)
    window.firmware_table.setItem(0, window._COL_ACTIVATION, QTableWidgetItem("旧值"))
    window._selected_versions = {"k": "2.0"}
    window._activation_of = lambda _product, _version, component=None: (
        Activation.POWER_CYCLE_REQUIRED
    )

    window._update_activation_cell("k")

    cell = window.firmware_table.item(0, window._COL_ACTIVATION)
    assert cell is not None
    assert "断电冷启动" in cell.text()


def test_version_pick_refreshes_the_activation_cell(window) -> None:
    """版本下拉的信号处理器必须真的去刷那一格（漏接线 = 这一列永远停在初始值）。"""
    calls: list[str] = []
    window._update_activation_cell = lambda key: calls.append(key)

    window._on_version_picked("k", "2.0")

    assert calls == ["k"], "重画那一格由「版本已入库」这一个动作触发，不再传版本号"
    assert window._selected_versions["k"] == "2.0"


def _raw_repo(tmp_path: Path) -> Path:
    """只建好目录与 settings 的空仓库根（给"自己 publish"的用例复用）。"""
    config = tmp_path / "config"
    config.mkdir(parents=True, exist_ok=True)
    (config / "settings.yaml").write_text(
        "plan:\n  min_match_ratio: 0.1\n", encoding="utf-8", newline=""
    )
    root = tmp_path / "fw"
    root.mkdir(exist_ok=True)
    return root


def _temp_repo_at(root: Path, tmp_path: Path):
    """加载既有仓库根，返回 ``(settings 路径, root, 第一个 manifest)``。"""
    from firmware_manager.config import load_settings
    from firmware_manager.firmware_repo.repository import FirmwareRepository

    settings = tmp_path / "config" / "settings.yaml"
    repo = FirmwareRepository(root, settings=load_settings(settings))
    return settings, root, list(repo.load_all())[0]


def _temp_repo(tmp_path: Path, *, activation: str | None = None):
    """现造一份**能加载**的固件仓库（与 CLI 测试同一套 ``publish``），返回三元组。

    ``activation`` 是**顶层**字段，入库向导不写它（人工判断），所以直接补一行再刷清单。
    """
    from firmware_manager.firmware_repo import FirmwareDraft, publish, refresh_index

    root = _raw_repo(tmp_path)
    image = tmp_path / "fw.bin"
    image.write_bytes(b"\x01" * 64)
    publish(
        root,
        FirmwareDraft(
            vendor="Acme",
            device_type="raid",
            model="X100",
            version="1.0.0",
            bin_path=image,
            adapter="MockAdapter",
            tool="storcli64",
            pci_vendor="1abc",
            pci_device="00e6",
        ),
    )
    if activation:
        manifest_path = next(root.rglob("manifest.yaml"))
        text = manifest_path.read_text(encoding="utf-8")
        manifest_path.write_text(
            text.rstrip("\n") + f"\nactivation: {activation}\n", encoding="utf-8", newline=""
        )
        refresh_index(root)
    return _temp_repo_at(root, tmp_path)


def test_gui_reads_the_activation_straight_from_the_repo(window, tmp_path: Path) -> None:
    """界面那一列真的从**仓库**读：标了 ``power_cycle_required`` 就必须读出来。

    走的是**没有 AppContext** 的路径（用户常在扫描之前就先挑产品型号），
    顺带钉住展示层自建仓库那条兜底 —— 仓库读不到时只能返回 ``None``（显示 ``-``），
    不许猜一个"看起来差不多"的生效方式。
    """
    from firmware_manager.catalog import product_from_manifest

    settings, root, manifest = _temp_repo(tmp_path, activation="power_cycle_required")
    product = product_from_manifest(manifest, root=root)
    window.settings_edit.setText(str(settings))
    window.firmware_edit.setText(str(root))
    window._ctx = None

    assert window._activation_of(product, "1.0.0") is Activation.POWER_CYCLE_REQUIRED
    assert window._activation_of(product, "9.9.9") is None
    assert window._activation_of(product, "") is None


def test_placeholder_version_option_does_not_rewrite_the_cell(window) -> None:
    """占位项（"（还没有已入库固件）"）不是一次选择 —— 不许覆盖已选版本、也不许刷格。"""
    calls: list[tuple[str, str]] = []
    window._update_activation_cell = lambda key, text: calls.append((key, text))

    window._on_version_picked("k", "（还没有已入库固件）")

    assert calls == []
    assert window._selected_versions.get("k") is None


# ---------------------------------------------------------------------- #
# 6. 入库表单：写入侧（用户 2026-10-13）
# ---------------------------------------------------------------------- #
def test_upload_form_offers_four_choices_and_defaults_to_blank() -> None:
    """四个选项，**第一项是留空**（= 不选择 = 刷完即生效）。

    现场口径：默认不选，而不是默认"需要重启" —— 热生效是不需要任何额外动作的那一种。
    第 4 项（AC 完全掉电，2026-10-23）**追加在末尾**：既有选项下标不变，
    界面预填不会错位。
    """
    assert len(UPLOAD_ACTIVATION_CHOICES) == 4
    assert UPLOAD_ACTIVATION_CHOICES[0][1] is None
    assert choice_index(None) == 0
    assert choice_index(Activation.AC_POWER_CYCLE_REQUIRED) == 3
    assert [choice for _label, choice in UPLOAD_ACTIVATION_CHOICES] == [
        None,
        Activation.REBOOT_REQUIRED,
        Activation.POWER_CYCLE_REQUIRED,
        Activation.AC_POWER_CYCLE_REQUIRED,
    ]
    # 四个选项的标签必须彼此不同，否则用户在界面上分不清选的是哪个
    labels = [label for label, _choice in UPLOAD_ACTIVATION_CHOICES]
    assert len(set(labels)) == 4


@pytest.mark.parametrize(
    ("choice", "reboot_required", "activation"),
    [
        (None, False, None),
        (Activation.HOT_APPLY, False, None),
        (Activation.REBOOT_REQUIRED, True, None),
        (Activation.POWER_CYCLE_REQUIRED, True, Activation.POWER_CYCLE_REQUIRED),
        (Activation.AC_POWER_CYCLE_REQUIRED, True, Activation.AC_POWER_CYCLE_REQUIRED),
    ],
)
def test_choice_maps_to_the_two_manifest_fields(choice, reboot_required, activation) -> None:
    """选项 → ``(reboot_required, activation)``：只有"必须断电"才写 activation。

    "需重启"仍走 ``reboot_required``（与 2026-10-12 之前的既有包同形）——
    让界面顺手改一次就把所有 manifest 改成另一种写法是没必要的 churn。
    """
    assert activation_declaration(choice) == (reboot_required, activation)


@pytest.mark.parametrize(
    "choice",
    [
        None,
        Activation.REBOOT_REQUIRED,
        Activation.POWER_CYCLE_REQUIRED,
        Activation.AC_POWER_CYCLE_REQUIRED,
    ],
)
def test_choice_round_trips_through_a_real_manifest(tmp_path: Path, choice) -> None:
    """选项落盘 → 重新加载 → 表单再预填，必须回到**同一个选项**（往返闭环）。

    这是"改了生效方式、保存、再打开发现变回去了"这一类 bug 的直接杀手。
    """
    from firmware_manager.firmware_repo import FirmwareDraft, publish

    reboot_required, activation = activation_declaration(choice)
    root = _raw_repo(tmp_path)
    image = tmp_path / "rt.bin"
    image.write_bytes(b"\x02" * 64)
    publish(
        root,
        FirmwareDraft(
            vendor="Acme",
            device_type="raid",
            model="X100",
            version="1.0.0",
            bin_path=image,
            adapter="MockAdapter",
            tool="storcli64",
            reboot_required=reboot_required,
            activation=activation,
        ),
    )

    _settings, _root, manifest = _temp_repo_at(root, tmp_path)

    expected = Activation.HOT_APPLY if choice is None else choice
    assert manifest.effective_activation is expected
    assert declared_choice(manifest.reboot_required, manifest.activation) == choice


def _reupload(tmp_path: Path, *, overwrite_identity: bool, declaration):
    """往同一个版本目录重传一次（``declaration`` = ``activation_declaration()`` 的返回值）。"""
    from firmware_manager.firmware_repo import FirmwareDraft, publish

    root = _raw_repo(tmp_path)
    reboot_required, activation = declaration
    image = tmp_path / "sw.bin"
    image.write_bytes(b"\x03" * 64)
    publish(
        root,
        FirmwareDraft(
            vendor="Acme",
            device_type="raid",
            model="X100",
            version="1.0.0",
            bin_path=image,
            adapter="MockAdapter",
            tool="storcli64",
            reboot_required=reboot_required,
            activation=activation,
            overwrite_identity=overwrite_identity,
        ),
    )
    return root


@pytest.mark.parametrize("overwrite_identity", [True, False])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (Activation.POWER_CYCLE_REQUIRED, None),
        (Activation.POWER_CYCLE_REQUIRED, Activation.REBOOT_REQUIRED),
        (Activation.REBOOT_REQUIRED, None),
        (None, Activation.POWER_CYCLE_REQUIRED),
        (Activation.AC_POWER_CYCLE_REQUIRED, Activation.POWER_CYCLE_REQUIRED),
    ],
    ids=["冷启动→留空", "冷启动→重启", "重启→留空", "留空→冷启动", "AC掉电→冷启动"],
)
def test_reupload_replaces_the_declaration(
    tmp_path: Path, overwrite_identity: bool, first, second
) -> None:
    """重传同一版本时，**本次表单选的生效方式必须赢**（两个入口都验）。

    现场（2026-10-13）：在「上传固件向导」里把生效方式改成"需要掉电重启"，
    保存后 manifest 里还是老样子 —— 因为向导不传 ``overwrite_identity``，
    而 ``_build_manifest`` 的"保留上一版"逻辑把 ``reboot_required``/``activation``
    一起保留了。``overwrite_identity=True``（修改已有固件）那条路反而是好的，
    所以只测那条路会把 bug 放过去 —— 两条都得测。
    """
    first_root = _reupload(
        tmp_path, overwrite_identity=overwrite_identity, declaration=activation_declaration(first)
    )
    assert _temp_repo_at(first_root, tmp_path)[2].effective_activation is (
        Activation.HOT_APPLY if first is None else first
    )

    _reupload(
        tmp_path, overwrite_identity=overwrite_identity, declaration=activation_declaration(second)
    )
    manifest = _temp_repo_at(first_root, tmp_path)[2]

    expected = Activation.HOT_APPLY if second is None else second
    assert manifest.effective_activation is expected, (
        f"重传后生效方式没变：期望 {expected}，实际 {manifest.effective_activation}"
    )
    # 表单里有的项以本次为准；**表单里没有的**（PCI 身份 / 升级参数 / Adapter）
    # 仍然保留 —— 那条老规矩由 tests/test_repo_admin.py
    # ::test_publish_still_keeps_tuned_identity_by_default 单独钉住，这里不重复。


def test_reupload_via_the_upload_wizard_can_turn_power_cycle_off(tmp_path: Path) -> None:
    """用户报的那条路：**向导**（不传 overwrite_identity）把"需掉电重启"改回"刷完即生效"。"""
    from firmware_manager.firmware_repo import FirmwareDraft, publish

    root = _raw_repo(tmp_path)
    image = tmp_path / "wiz.bin"
    image.write_bytes(b"\x04" * 64)

    def _draft(choice):
        reboot_required, activation = activation_declaration(choice)
        return FirmwareDraft(
            vendor="Acme",
            device_type="raid",
            model="X100",
            version="1.0.0",
            bin_path=image,
            adapter="MockAdapter",
            tool="storcli64",
            reboot_required=reboot_required,
            activation=activation,
        )

    publish(root, _draft(Activation.POWER_CYCLE_REQUIRED))
    publish(root, _draft(None))

    manifest = _temp_repo_at(root, tmp_path)[2]
    assert manifest.activation is None
    assert manifest.reboot_required is False
    assert manifest.effective_activation is Activation.HOT_APPLY


@pytest.mark.parametrize("module_path", ["gui/main.py", "gui/wizard.py"])
def test_gui_uses_the_shared_mapping_and_dropped_the_old_checkbox(module_path: str) -> None:
    """两个入库入口都走 Core 的映射，且**不再有**那个"需要重启"孤零零的勾选框。

    界面自己拼 ``reboot_required=/activation=`` 是这类改动的典型回退方式
    （一个入口改了、另一个没改），故用 AST 钉住"调用的是共享函数"。
    """
    import ast

    root = Path(__file__).resolve().parent.parent
    source = (root / module_path).read_text(encoding="utf-8")
    assert "reboot_check" not in source, f"{module_path} 还留着旧的「需要重启」勾选框"

    used: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.Attribute):
            used.add(node.attr)
    assert "activation_declaration" in used, f"{module_path} 没有走共享的选项映射"
    assert "UPLOAD_ACTIVATION_CHOICES" in used, f"{module_path} 自己写了一份选项列表"


# ---------------------------------------------------------------------- #
# 7. 界面选项经 Qt 往返后仍然映射正确（2026-10-14 现场）
# ---------------------------------------------------------------------- #
def test_choice_helpers_tolerate_plain_strings_from_serialized_callers() -> None:
    """选项映射按**值**相等，不按对象身份 —— Qt / YAML 只会给出普通字符串。

    现场（2026-10-14）：入库表单里选「掉电冷启动」，落盘却是"刷完即生效"。
    根因是 QComboBox.addItem(label, Activation.X) 把 str 子类在 QVariant 里降级成
    普通 str，而这里的比较写的是 is —— 除"留空"外全部落空。
    """
    assert activation_declaration("power_cycle_required") == (
        True,
        Activation.POWER_CYCLE_REQUIRED,
    )
    assert activation_declaration("reboot_required") == (True, None)
    assert declared_choice(True, "power_cycle_required") is Activation.POWER_CYCLE_REQUIRED
    assert declared_choice(False, "reboot_required") is Activation.REBOOT_REQUIRED
    assert choice_index("power_cycle_required") == 2
    assert choice_label("power_cycle_required") == "需掉电重启才生效"
    assert activation_declaration("ac_power_cycle_required") == (
        True,
        Activation.AC_POWER_CYCLE_REQUIRED,
    )
    assert declared_choice(True, "ac_power_cycle_required") is Activation.AC_POWER_CYCLE_REQUIRED
    assert choice_index("ac_power_cycle_required") == 3
    assert choice_label("ac_power_cycle_required") == "需AC完全掉电才生效"


def test_qt_combo_round_trip_does_not_lose_the_choice() -> None:
    """真实控件往返：addItem(label, choice) -> currentData() -> 映射。

    取法与两个入库对话框（gui/wizard.py / gui/main.py）逐字一致 —— 只测
    activation_declaration(Activation.X) 是测不到这条 bug 的：枚举直传时身份比较
    当然成立，问题恰恰出在控件把类型洗掉之后。
    """
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication, QComboBox

    QApplication.instance() or QApplication([])
    combo = QComboBox()
    for label, choice in UPLOAD_ACTIVATION_CHOICES:
        combo.addItem(label, choice)

    for index, (label, choice) in enumerate(UPLOAD_ACTIVATION_CHOICES):
        combo.setCurrentIndex(index)
        data = combo.currentData()
        assert activation_declaration(data) == activation_declaration(choice), (
            f"第 {index} 项 {label!r} 经 QVariant 往返后映射错了："
            f"{data!r} -> {activation_declaration(data)}"
        )
        assert choice_index(data) == index, f"回填下标错位：第 {index} 项 -> {choice_index(data)}"
        assert choice_label(data) == choice_label(choice), f"摘要文案错位：第 {index} 项"
