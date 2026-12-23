"""``gui/presentation.py`` —— 展示层抽离后的**独立**验收。

``gui/main.py`` 曾把状态词表、动作词表、失败结论与耗时格式化全部写在 8800 行的主文件里，
后果是**想验证"SUCCESS 显示成升级成功"也得起一个 QApplication**，于是词表漂了没人发现，
而本仓库恰好是词表漂移的高发区（``_STATE_LABEL`` 与 ``_FSM_STATE_LABEL`` 的偏差就发生过）。

本文件的两个断言是这次拆分的**验收标准**：

1. 展示层可以**脱离 Qt** 直接 import —— 这是"词表可以被单测"的前提；
2. ``gui.main`` 仍然把这些名字**原样再导出** —— 既有调用点（含 tests/ 下的用例）
   一个都不用改，否则拆分就是纯粹的破坏性重构。
"""

from __future__ import annotations


def test_presentation_is_free_of_qt_dependency() -> None:
    """``gui/presentation.py`` **不得**引用 PySide6 —— 否则它又变回"要起 QApplication 才能测"。

    按**源码**判，不看 ``sys.modules``：那个判据会被同一次进程里其他 GUI 用例的
    import 污染，出现\"时过时不过\"的假信号。真要破戒（引入 Qt 枚举），
    下面这条断言会立刻红，把退回 `gui/main.py` 的动作挡下来。
    """
    from pathlib import Path

    from gui.presentation import __file__ as presentation_file

    assert presentation_file is not None

    source = Path(presentation_file).read_text(encoding="utf-8")
    assert "PySide6" not in source, (
        "gui.presentation 必须能脱离 Qt import；"
        "Qt 相关常量（如 UserRole）留在 gui/main.py，见其 docstring"
    )


def test_main_re_exports_every_presentation_name() -> None:
    """``gui.main`` 必须把展示层的每个名字都重新导出 —— 拆分不许破坏既有 import。"""
    import gui.main as main
    import gui.presentation as presentation

    # 展示层的模块级名字：词表/常量一律 `_` 前缀，唯一一个公开函数是
    # ``resolve_default_path``。这样既不把 ``re`` / ``Path`` 这类**借用**的模块名
    # 也算进来，又不会漏掉任何真正属于展示层的名字。
    exported = {
        name
        for name in vars(presentation)
        if (name.startswith("_") and not name.startswith("__")) or name == "resolve_default_path"
    }
    missing = [name for name in sorted(exported) if not hasattr(main, name)]
    assert not missing, f"gui.main 漏了这些展示层名字：{missing}"


def test_identity_is_shared_not_copied() -> None:
    """重新导出的必须是**同一个对象**（词表改一份就生效），而不是拷贝。"""
    import gui.main as main
    import gui.presentation as presentation

    assert main._STATE_LABEL is presentation._STATE_LABEL
    assert main._exec_state_label is presentation._exec_state_label


def test_label_maps_cover_the_real_core_states() -> None:
    """词表漂移的**守卫**：Core 的关键状态必须都译成中文，不能显示英文常量。"""
    from gui.presentation import _exec_state_label

    for state in (
        "SUCCESS",
        "UPLOADING",
        "FLASH_BOUNDARY",
        "ROLLBACK_UPLOADING",
        "REBOOT_PENDING",
        "VERIFYING",
        "BLOCKED",
    ):
        label = _exec_state_label(state)
        assert label, f"{state} 没有中文词表"
        assert label.isascii() is False or label == state, f"{state} 仍是英文：{label}"


def test_pure_helpers_are_pure_and_stable() -> None:
    """几个被表格/下拉反复调用的纯函数：语义钉住，防止"顺手改了渲染"。"""
    from gui.presentation import _cell_or_dash, _device_type_label, _format_kinds, _guess_version

    assert _cell_or_dash("") == "—"
    assert _cell_or_dash(None) == "—"
    assert _cell_or_dash("7.20") == "7.20"
    assert _device_type_label("raid") == "RAID"
    assert _format_kinds({}) == "—"
    assert _format_kinds({"RAID": 2, "NIC": 1}) == "NIC×1，RAID×2"
    assert _guess_version("9560-16i-7.20.bin") == "7.20"
    assert _guess_version("firmware.bin") == ""


def test_vendor_log_mask_follows_display_vendor_tri_state() -> None:
    """日志脱敏与 ``display_vendor`` 同一套三态：没写=透传、留空=删名、中性名=替换。

    现场症状（2026-10-12）：日志打 ``SugonIBAdapter: 厂商工具 shcacli 不可用``，
    真实厂商名经 **Adapter 类名**漏回客户界面 —— 而脱敏以前只管产品标签 / 设备表，
    没管到日志出口。这里把纯函数口径钉死，防止"顺手改了渲染"又把真名漏出去。
    """
    from firmware_manager.catalog import ProductModel
    from gui.presentation import _build_vendor_log_mask, _mask_vendor_names

    def _product(**overrides) -> ProductModel:
        payload = {
            "model": "3260-10i",
            "vendor": "Linkdata",
            "device_type": "raid",
            "firmware_dir": "raid/Linkdata/3260-10i",
            "tool": "ps3cli",
        }
        payload.update(overrides)
        return ProductModel(**payload)

    line = "SugonIBAdapter: 厂商工具 shcacli 不可用（未安装、不在 PATH，且分发目录里也没有）"

    # 没写 display_vendor（缺失=None）→ 不构造规则，日志原样透传（既有行为零变化）。
    assert _build_vendor_log_mask([_product()]) is None
    assert _mask_vendor_names(line, None) == line

    # 留空（""）→ 真实厂商名被**去掉**：SugonIBAdapter → IBAdapter。
    hidden = _build_vendor_log_mask([_product(vendor="Sugon", display_vendor="")])
    assert _mask_vendor_names(line, hidden) == line.replace("SugonIBAdapter", "IBAdapter")

    # 中性名 → 换成中性名：SugonIBAdapter → 通用IBAdapter。
    renamed = _build_vendor_log_mask([_product(vendor="Sugon", display_vendor="通用")])
    assert _mask_vendor_names(line, renamed).startswith("通用IBAdapter")
    assert "Sugon" not in _mask_vendor_names(line, renamed)

    # 不区分大小写：表里写 broadcom，类名是 BroadcomRAIDAdapter 也要被洗。
    bc = _build_vendor_log_mask([_product(vendor="broadcom", display_vendor="")])
    assert "BroadcomRAIDAdapter" not in _mask_vendor_names(
        "BroadcomRAIDAdapter: 厂商工具 storcli64 不可用", bc
    )

    # 同厂商多行、一行中性名一行留空 → 取最保守口径（隐藏为准）。
    conservative = _build_vendor_log_mask(
        [
            _product(vendor="Sugon", model="A", firmware_dir="raid/Sugon/A", display_vendor="通用"),
            _product(vendor="Sugon", model="B", firmware_dir="raid/Sugon/B", display_vendor=""),
        ]
    )
    assert "Sugon" not in _mask_vendor_names("SugonIBAdapter", conservative)
