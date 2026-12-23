"""CI 编码护栏：Windows runner 的 cp1252 不能成为中文脚本的绊脚石。

背景：示例固件仓库清空后，CI 两个门禁步骤先后崩在 UnicodeEncodeError——
build_manifest_index.py 与 check_coverage_gate.py 里的中文 print 在 Windows runner
默认 cp1252 控制台下无法编码，exit 1 把 PR 染红（本地 UTF-8 终端复现不出来）。

最根本的修复在 CI 层：给 job 设 PYTHONIOENCODING=utf-8，一次保护所有脚本、
pytest 与 ruff 的中文输出，而不是逐脚本去转义。本测试钉住这条配置不被删。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def test_ci_jobs_force_utf8_python_io_encoding() -> None:
    """CI 必须设 PYTHONIOENCODING=utf-8，否则 Windows cp1252 会让中文输出崩门禁。"""
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "PYTHONIOENCODING" in text, (
        "ci.yml 缺少 PYTHONIOENCODING：Windows runner 默认 cp1252，"
        "脚本里的中文 print 会抛 UnicodeEncodeError 让门禁假失败"
    )
    assert "utf-8" in text.lower()
