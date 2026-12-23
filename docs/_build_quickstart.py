"""把《快速上手》两份 Markdown 渲染为单文件 HTML —— GUI「快速上手」按钮打开的就是它。

为什么要有 HTML 版：现场机器不一定装了 Markdown 阅读器，``.md`` 双击可能被
丢进记事本（满屏 ``#`` 与 ``|``）。HTML 用浏览器就能看，还能直接打印成 PDF。

**为什么是两份**：GUI 界面操作与 CLI 命令行面向的是两类不同的读者 ——
现场工程师只用界面（见 ``快速上手_GUI.md``），脚本 / 自动化才用命令（见
``快速上手_CLI.md``）。合成一份会让只看界面的人翻到一整章用不上的命令，
所以拆开；GUI 里的「快速上手」按钮**只**指向 GUI 那份。

用法（在 FirmwareManager/ 下）::

    python docs/_build_quickstart.py

两份 ``.md`` 都是**源文件**，改内容请改它们再跑本脚本；
本脚本复用 ``docs/_build_manual.py`` 的样式与后处理，两份文档观感一致。

依赖 ``markdown``（仅用于构建，不是运行时依赖）。
"""

from __future__ import annotations

import html
import importlib.util
import sys
from pathlib import Path
from typing import Final

import markdown

ROOT = Path(__file__).resolve().parents[1]

#: ``(源文件, 产物, 侧边栏品牌副标题)`` —— 顺序即构建顺序。
DOCS: Final[tuple[tuple[str, str, str], ...]] = (
    ("快速上手_GUI.md", "快速上手_GUI.html", "固件升级工具 · GUI 界面操作"),
    ("快速上手_CLI.md", "快速上手_CLI.html", "固件升级工具 · CLI 命令行"),
)

_SPEC = importlib.util.spec_from_file_location(
    "_bm", Path(__file__).resolve().parent / "_build_manual.py"
)
assert _SPEC is not None and _SPEC.loader is not None
_bm = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_bm)


def _render(src: Path, dst: Path, subtitle: str) -> int:
    text = src.read_text(encoding="utf-8")
    md = markdown.Markdown(
        extensions=["extra", "toc", "sane_lists", "attr_list", "md_in_html"],
        extension_configs={"toc": {"permalink": False, "toc_depth": "1-3"}},
    )
    body = md.convert(text)
    toc = _bm._clean_toc(md.toc)
    title, body = _bm._strip_first_h1(body)
    body = _bm._drop_manual_toc(body)
    body = _bm._style_blockquotes(body)

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} — FirmwareManager</title>
<style>{_bm.CSS}</style>
</head>
<body>
<div class="layout">
  <nav class="toc">
    <div class="brand">FirmwareManager 快速上手<span>{html.escape(subtitle)}</span></div>
    {toc}
  </nav>
  <main>
{body}
  </main>
</div>
</body>
</html>
"""
    # newline="" 是硬性要求：Windows 上默认会把 \n 写成 \r\n，而本仓库所有
    # 文本产物都钉死 LF（见 FirmwareManager/.gitattributes）。不写这一句，每次
    # 重建都会产生一份"整文件飘红"的 CRLF 差异。
    dst.write_text(doc, encoding="utf-8", newline="")
    print(f"wrote {dst} ({len(doc):,} chars)")
    return 0


def build() -> int:
    for src_name, dst_name, subtitle in DOCS:
        _render(ROOT / src_name, ROOT / dst_name, subtitle)
    return 0


if __name__ == "__main__":
    sys.exit(build())
