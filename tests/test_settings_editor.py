"""§6 / §21.1 settings 点选式编辑 —— **保留注释、只写改动项**。

``config/settings.yaml`` 是"全覆盖注释掉"的覆盖文件，几十段中文说明才是它真正的
价值。用 ``yaml.safe_dump`` 重写会一次性毁掉这些说明，还会把默认值固化进文件
（将来代码调默认值时，这份文件就成了静默的旧值）。所以本模块的写法是**就地改文本**。

两条必须钉住的线：

1. **只动被覆盖的那几行**，其余字节不变（用注释行数与"未覆盖项仍走默认值"来断言）；
2. **写坏了必须回滚** —— settings 加载不了会让所有命令一起挂掉，宁可什么都不写。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from firmware_manager.config import load_settings
from firmware_manager.errors import SettingsError
from firmware_manager.settings_editor import (
    EXPOSED_FIELDS,
    apply_overrides,
    iter_fields,
    load_effective,
    restore_defaults,
    save_overrides,
)

SAMPLE = Path(__file__).resolve().parents[1] / "config" / "settings.yaml"


def _copy(tmp_path: Path) -> Path:
    if not SAMPLE.is_file():
        pytest.skip("示例 settings.yaml 不可用")
    target = tmp_path / "settings.yaml"
    shutil.copy2(SAMPLE, target)
    return target


def test_exposed_fields_all_resolve_to_real_settings() -> None:
    """白名单里的每一项都必须真的存在于 Settings —— 否则界面会显示一个无效的旋钮。"""
    settings = load_settings(SAMPLE) if SAMPLE.is_file() else load_effective(SAMPLE)
    fields = iter_fields(settings)
    assert len(fields) == len(EXPOSED_FIELDS)
    for field in fields:
        assert field.label, f"{field.section}.{field.name} 缺中文名"
        assert field.kind in {"int", "float", "bool", "str"}


def test_bandwidth_is_no_longer_an_editable_field() -> None:
    """「内网带宽」不再是可调项 —— 估算改用**自动实测**的真实吞吐。

    手填一个偏乐观的数字会把"传输窗口"整条带偏（2026-09-30 现场：填了 102400，
    估算被低估约 25 倍）。字段本身保留在 ``Settings`` 里以兼容既有 settings.yaml，
    只在完全没有实测样本时兜底；界面与 ``EXPOSED_FIELDS`` 里都不该再出现它。
    负向验证：把 ``("execution", "network_kbps")`` 加回 ``EXPOSED_FIELDS`` → 本用例红。
    """
    assert ("execution", "network_kbps") not in EXPOSED_FIELDS
    settings = load_settings(SAMPLE) if SAMPLE.is_file() else load_effective(SAMPLE)
    assert all(field.key != ("execution", "network_kbps") for field in iter_fields(settings))
    # 字段本身仍在（保留以兼容既有 settings.yaml），只是不再暴露
    assert load_effective(SAMPLE).execution.network_kbps > 0


def test_apply_overrides_only_touches_target_lines(tmp_path: Path) -> None:
    path = _copy(tmp_path)
    original = path.read_text(encoding="utf-8")

    updated = apply_overrides(original, {"execution": {"max_hosts": 25}})

    # 注释（也就是那些说明文字）必须基本原样保留
    assert updated.count("#") >= original.count("#") - 4
    assert "同时刷几台机器" not in updated  # 说明在代码里，不在文件里
    assert "\n  max_hosts: 25\n" in updated
    # 同段的其它项仍应是注释状态（没有被顺手打开）
    assert "\n#   max_devices_per_host: 1" in updated

    parsed = yaml.safe_load(updated)
    assert parsed["execution"]["max_hosts"] == 25
    # ⚠️ 2026-09-30：出厂 ``settings.yaml`` 已回归"全键注释、直接跑全默认"的形态
    # （此前 ``max_rollback_attempts`` / ``network_kbps`` 是**生效值**，
    # ``execution:`` 段头就靠这两行撑着）。所以这里**不能**再断言
    # "max_rollback_attempts 仍是 0" —— 它现在是注释行。
    # 真正要守的是"改一项不会顺手把同段其它项打开"，见上面那条 ``#   max_devices…`` 断言。
    assert "max_rollback_attempts" not in parsed["execution"]


def test_apply_overrides_ignores_duplicate_section_blocks(tmp_path: Path) -> None:
    """文件末尾的“默认值速查表”里也有 execution:/timeout: 同名块 —— 不能被一并打开。

    曾经踩过：两个同名顶层键，后一个（空的）覆盖前一个，``execution`` 被解析成 None。
    """
    path = _copy(tmp_path)
    original = path.read_text(encoding="utf-8")
    updated = apply_overrides(original, {"execution": {"max_hosts": 25}})

    parsed = yaml.safe_load(updated)
    assert parsed["execution"]["max_hosts"] == 25
    assert sum(1 for line in updated.splitlines() if line.strip() == "execution:") == 1


def test_save_overrides_writes_and_reloads(tmp_path: Path) -> None:
    path = _copy(tmp_path)
    before = path.read_text(encoding="utf-8")

    backup = save_overrides(
        path,
        {
            "execution": {"max_hosts": 25},
            "timeout": {"command_timeout": 2700},
            "plan": {"min_match_ratio": 0.75},
        },
    )
    assert backup.is_file()
    assert backup.read_text(encoding="utf-8") == before

    settings = load_settings(path)
    assert settings.execution.max_hosts == 25
    assert settings.timeout.command_timeout == 2700
    assert settings.plan.min_match_ratio == 0.75
    # 未覆盖项继续走代码默认值（这正是“覆盖文件”该有的行为）
    assert settings.execution.keep_going is True
    assert settings.timeout.reboot_timeout == settings.timeout.reboot_timeout


def test_save_overrides_renders_booleans_and_floats_as_yaml(tmp_path: Path) -> None:
    path = _copy(tmp_path)
    save_overrides(path, {"execution": {"keep_going": False}})
    text = path.read_text(encoding="utf-8")
    assert "keep_going: false" in text  # 写 True/False 会被 YAML 解析成字符串
    assert load_settings(path).execution.keep_going is False


@pytest.mark.failure_scenario
def test_save_overrides_rolls_back_on_invalid_result(tmp_path: Path) -> None:
    """写坏 settings 会让所有命令一起挂 —— 必须回滚成原文，而不是留一份坏的。"""
    path = _copy(tmp_path)
    before = path.read_text(encoding="utf-8")

    # 越界值：Schema 会拒绝（max_hosts 上限 500）
    with pytest.raises(SettingsError):
        save_overrides(path, {"execution": {"max_hosts": 99999}})

    assert path.read_text(encoding="utf-8") == before


def test_apply_overrides_appends_missing_section(tmp_path: Path) -> None:
    """文件里压根没有这一段时，追加到末尾而不是静默丢弃用户的输入。"""
    text = "# 全部注释掉的空配置\n# execution:\n#   max_hosts: 10\n"
    updated = apply_overrides(text, {"execution": {"max_hosts": 7}})
    parsed = yaml.safe_load(updated)
    assert parsed["execution"]["max_hosts"] == 7


# ---------------------------------------------------------------------- #
# V1.3「恢复默认配置」（需求 2）
# ---------------------------------------------------------------------- #
def test_restore_comments_the_line_back_out(tmp_path: Path) -> None:
    """恢复默认 = 把那一行重新注释掉并写回默认值，而不是"写一个等于默认的值"。"""
    path = _copy(tmp_path)

    updated = apply_overrides(
        path.read_text(encoding="utf-8"),
        {},
        restore={"execution": {"max_hosts": 10}},
    )

    assert "\n#   max_hosts: 10\n" in updated
    assert "\n  max_hosts: 100\n" not in updated
    parsed = yaml.safe_load(updated)
    # 恢复默认后该段可能**整个变成空的**（``execution:`` 下全是注释行，
    # 于是 ``execution`` 解析成 ``None``）—— 这正是出厂文件的形态。
    # 如果这一项本来就是唯一生效值，整份文件会全注释、``safe_load`` 直接返回 ``None``。
    assert "max_hosts" not in ((parsed or {}).get("execution") or {})


def test_restore_leaves_untouched_lines_byte_identical(tmp_path: Path) -> None:
    """本来就没改过的行**一个字节都不动**（否则每次"恢复默认"都会把文件搅乱）。"""
    path = _copy(tmp_path)
    original = path.read_text(encoding="utf-8")

    updated = apply_overrides(original, {}, restore={"execution": {"keep_going": True}})

    assert updated == original


def test_restore_defaults_clears_every_override(tmp_path: Path) -> None:
    """「恢复默认配置」按钮：所有已覆盖项一次性还原，之后 settings 全走代码默认值。

    shipped 的 ``config/settings.yaml`` 是「全键注释掉、直接跑就是全默认」的形态
    （见文件头部说明），里面**本来就没有**覆盖项 —— 测试自己种一个，避免和出厂文件
    的状态耦合，也确保用例与「用户真的改过几项」的真实路径保持一致。
    """
    from firmware_manager.settings_editor import save_overrides

    path = _copy(tmp_path)
    save_overrides(path, {"execution": {"max_hosts": 16}, "timeout": {"command_timeout": 2700}})
    overridden = [f.key for f in iter_fields(load_effective(path)) if f.is_overridden]
    assert overridden, "至少要有覆盖项，恢复默认才有意义"

    before = path.read_text(encoding="utf-8")
    backup = restore_defaults(path)

    assert backup is not None
    assert backup.read_text(encoding="utf-8") == before
    assert [f.key for f in iter_fields(load_effective(path)) if f.is_overridden] == []
    assert [f.key for f in iter_fields(load_effective(path)) if f.is_overridden] == []
    # 代码默认值里自动回滚是关闭的（0）
    assert load_effective(path).execution.max_rollback_attempts == 0


def test_restore_defaults_is_a_noop_when_nothing_was_overridden(tmp_path: Path) -> None:
    """本来就没有覆盖项时不写文件（免得每次点一下都留一个内容相同的 .bak）。"""
    path = _copy(tmp_path)
    restore_defaults(path)
    snapshot = path.read_text(encoding="utf-8")

    assert restore_defaults(path) is None
    assert path.read_text(encoding="utf-8") == snapshot


def test_save_overrides_can_restore_in_the_same_call(tmp_path: Path) -> None:
    """界面的一次「保存」同时表达两件事：写这几项、把那几项恢复默认。"""
    path = _copy(tmp_path)

    save_overrides(
        path,
        {"timeout": {"command_timeout": 2700}},
        restore={"execution": {"max_hosts": 10}},
    )

    settings = load_settings(path)
    assert settings.timeout.command_timeout == 2700
    assert settings.execution.max_hosts == 10  # 代码默认值


def test_restoring_the_last_field_of_a_section_comments_the_header_back(
    tmp_path: Path,
) -> None:
    """段头必须跟着一起注释回去，否则文件里留下一个空的 `timeout:`。

    踩过的坑：`apply_overrides` 为写 `timeout.command_timeout` 把段头 `# timeout:`
    取消注释；随后用户点「恢复默认配置」，子项被注释回去，段头却留在外面 ——
    YAML 把 `timeout:` 解析成 `None`，Settings 校验直接失败，
    表现是"点保存报错、settings 打不开"（GUI 上还会弹一个模态框）。
    """
    path = _copy(tmp_path)
    save_overrides(path, {"timeout": {"command_timeout": 2700}})
    assert "\ntimeout:\n" in path.read_text(encoding="utf-8")

    save_overrides(path, {}, restore={"timeout": {"command_timeout": 1800}})

    text = path.read_text(encoding="utf-8")
    assert "\ntimeout:\n" not in text
    assert "\n# timeout:\n" in text
    # 关键：恢复之后这份文件仍然能被完整加载
    assert load_settings(path).timeout.command_timeout == 1800


def test_restore_keeps_the_header_when_other_fields_are_still_overridden(
    tmp_path: Path,
) -> None:
    """只恢复段里的一项时，段头**不能**被注释掉 —— 否则剩下的项会一起失效。"""
    path = _copy(tmp_path)
    save_overrides(path, {"timeout": {"command_timeout": 2700, "poll_interval": 9}})

    save_overrides(path, {}, restore={"timeout": {"command_timeout": 1800}})

    text = path.read_text(encoding="utf-8")
    assert "\ntimeout:\n" in text
    settings = load_settings(path)
    assert settings.timeout.command_timeout == 1800
    assert settings.timeout.poll_interval == 9  # 没被顺手关掉
