"""把一份 Markdown 手册渲染为单文件 HTML（带侧边目录）。

用法（在 FirmwareManager/ 下）::

    python docs/_build_manual.py                                  # 主手册
    python docs/_build_manual.py <源.md> <产物.html> "<侧边栏副标题>"

默认源/产物是 ``docs/用户手册.md`` → ``docs/用户手册.html``；
``docs/GUI用户手册.md`` 用同一条命令加三个参数构建（样式与后处理完全一致）。

依赖 ``markdown``（仅用于构建，不是运行时依赖）。
"""

from __future__ import annotations

import html
import re
import sys
from pathlib import Path
from typing import Final

import markdown

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "用户手册.md"
DST = ROOT / "用户手册.html"

CSS = """
:root {
  --bg: #ffffff;
  --bg-soft: #f6f8fa;
  --bg-code: #f3f5f8;
  --fg: #1f2328;
  --fg-soft: #59636e;
  --border: #d8dee4;
  --accent: #1a6fd4;
  --accent-soft: #e8f1fd;
  --warn-bg: #fff8e6;
  --warn-bd: #f0c36d;
  --danger-bg: #fdecec;
  --danger-bd: #e5837f;
  --ok: #1a7f37;
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--fg);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
               "Hiragino Sans GB", "Microsoft YaHei", "Source Han Sans SC",
               "Noto Sans CJK SC", sans-serif;
  font-size: 15px;
  line-height: 1.75;
}
.layout { display: flex; align-items: flex-start; max-width: 1500px; margin: 0 auto; }

/* ---------- 侧边目录 ---------- */
nav.toc {
  position: sticky; top: 0; flex: 0 0 300px; height: 100vh;
  overflow-y: auto; padding: 24px 18px 60px 24px;
  border-right: 1px solid var(--border); background: var(--bg-soft);
  font-size: 13px;
}
nav.toc .brand {
  font-size: 15px; font-weight: 700; color: var(--fg);
  padding-bottom: 10px; margin-bottom: 12px; border-bottom: 1px solid var(--border);
}
nav.toc .brand span { display: block; font-weight: 400; font-size: 12px; color: var(--fg-soft); margin-top: 4px; }
nav.toc ul { list-style: none; margin: 0; padding-left: 0; }
nav.toc > ul > li { margin-top: 10px; }
nav.toc ul ul { padding-left: 14px; }
nav.toc ul ul ul { display: none; }
nav.toc a {
  color: var(--fg-soft); text-decoration: none; display: block;
  padding: 2px 6px; border-radius: 4px; line-height: 1.5;
}
nav.toc a:hover { background: var(--accent-soft); color: var(--accent); }
nav.toc > ul > li > a { font-weight: 600; color: var(--fg); }

/* ---------- 正文 ---------- */
main { flex: 1 1 auto; min-width: 0; padding: 40px 56px 120px; max-width: 1000px; }
main > h1:first-of-type { margin-top: 0; }
h1 { font-size: 30px; border-bottom: 2px solid var(--border); padding-bottom: 12px; margin: 56px 0 20px; }
h2 { font-size: 23px; border-bottom: 1px solid var(--border); padding-bottom: 8px; margin: 44px 0 16px; }
h3 { font-size: 18px; margin: 32px 0 12px; }
h4 { font-size: 16px; margin: 24px 0 10px; }
h1, h2, h3, h4 { font-weight: 700; line-height: 1.35; scroll-margin-top: 16px; }
p { margin: 12px 0; }
a { color: var(--accent); }
hr { border: none; border-top: 1px solid var(--border); margin: 40px 0; }

ul, ol { padding-left: 26px; }
li { margin: 5px 0; }
li > ul, li > ol { margin: 4px 0; }

code {
  font-family: "JetBrains Mono", Consolas, "Cascadia Mono", Menlo, monospace;
  font-size: 0.875em; background: var(--bg-code);
  padding: 2px 5px; border-radius: 4px; border: 1px solid #e3e7ec;
  word-break: break-word;
}
pre {
  background: var(--bg-code); border: 1px solid var(--border);
  border-radius: 8px; padding: 14px 16px; overflow-x: auto; line-height: 1.6;
}
pre code { background: none; border: none; padding: 0; font-size: 13px; white-space: pre; }

blockquote {
  margin: 16px 0; padding: 12px 18px; border-left: 4px solid var(--accent);
  background: var(--accent-soft); border-radius: 0 6px 6px 0; color: #17456f;
}
blockquote p { margin: 6px 0; }

table {
  border-collapse: collapse; width: 100%; margin: 18px 0; font-size: 14px;
  display: block; overflow-x: auto;
}
th, td { border: 1px solid var(--border); padding: 8px 12px; text-align: left; vertical-align: top; }
th { background: var(--bg-soft); font-weight: 600; white-space: nowrap; }
tbody tr:nth-child(even) { background: #fafbfc; }

/* 带 ⚠️ / 🚨 / 🛡️ 的引用块高亮为告警色 */
.warn { border-left-color: var(--warn-bd); background: var(--warn-bg); color: #7a5200; }
.danger { border-left-color: var(--danger-bd); background: var(--danger-bg); color: #8a1c1c; }

main img { max-width: 100%; }
.footer { margin-top: 60px; padding-top: 18px; border-top: 1px solid var(--border);
          color: var(--fg-soft); font-size: 13px; }

@media print {
  nav.toc { display: none; }
  main { padding: 0; max-width: none; }
  pre, table { page-break-inside: avoid; }
  h1, h2, h3 { page-break-after: avoid; }
}
@media (max-width: 900px) {
  nav.toc { display: none; }
  main { padding: 24px 18px 80px; }
}
"""

#: 引用块首段出现的表情符号决定配色。
_ALERT_EMOJI: Final[tuple[tuple[str, str], ...]] = (
    ("🚨", "danger"),
    ("⚠️", "warn"),
    ("🛡️", "warn"),
)


def _style_blockquotes(body: str) -> str:
    """给含告警表情的引用块加类名（Markdown 无法表达，需后处理）。"""

    def repl(match: re.Match[str]) -> str:
        block = match.group(0)
        head = block[:400]
        for emoji, cls in _ALERT_EMOJI:
            if emoji in head:
                return block.replace("<blockquote>", f'<blockquote class="{cls}">', 1)
        return block

    return re.sub(r"<blockquote>.*?</blockquote>", repl, body, flags=re.S)


def _strip_first_h1(body: str) -> tuple[str, str]:
    """把首个 H1 抽出来做页眉，正文里不再重复。"""
    match = re.search(r"<h1[^>]*>(.*?)</h1>", body, re.S)
    if not match:
        return "", body
    title = re.sub(r"<[^>]+>", "", match.group(1)).strip()
    return title, body[: match.start()] + body[match.end() :]


def _drop_manual_toc(body: str) -> str:
    """删掉手写的"目录"章节 —— HTML 版用侧边栏导航替代，避免重复。"""
    return re.sub(r'<h2 id="[^"]*">目录</h2>.*?<hr\s*/?>', "", body, count=1, flags=re.S)


def _clean_toc(toc: str) -> str:
    """把 markdown 的 toc 整理成侧边栏：去掉外层包裹、H1 标题项与"目录"项。"""
    inner = re.sub(r'^<div class="toc">\s*|\s*</div>\s*$', "", toc.strip())
    # 展开唯一的外层 <li>（H1 标题），保留其内部的章节 <ul>
    unwrapped = re.match(r"^<ul>\s*<li>.*?</a>\s*(<ul>.*</ul>)\s*</li>\s*</ul>$", inner, re.S)
    if unwrapped:
        inner = unwrapped.group(1)
    return re.sub(r'<li><a href="#[^"]*">目录</a></li>\s*', "", inner)


def build(
    src: Path = SRC,
    dst: Path = DST,
    subtitle: str = "固件升级工具",
) -> int:
    text = src.read_text(encoding="utf-8")
    md = markdown.Markdown(
        extensions=["extra", "toc", "sane_lists", "attr_list", "md_in_html"],
        extension_configs={"toc": {"permalink": False, "toc_depth": "1-3"}},
    )
    body = md.convert(text)
    toc = _clean_toc(md.toc)
    title, body = _strip_first_h1(body)
    body = _drop_manual_toc(body)
    body = _style_blockquotes(body)

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} — FirmwareManager</title>
<style>{CSS}</style>
</head>
<body>
<div class="layout">
  <nav class="toc">
    <div class="brand">FirmwareManager 用户手册<span>{html.escape(subtitle)}</span></div>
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
    # 重建手册都会产生一份"整文件飘红"的 CRLF 差异。
    dst.write_text(doc, encoding="utf-8", newline="")
    print(f"wrote {dst} ({len(doc):,} bytes)")
    return 0


def main(argv: list[str]) -> int:
    """``argv`` 最多三个位置参数：源 md、产物 html、侧边栏副标题。"""

    if len(argv) > 3:
        print("用法: python docs/_build_manual.py [<源.md> <产物.html> <副标题>]")
        return 2
    src = Path(argv[0]) if len(argv) >= 1 else SRC
    dst = Path(argv[1]) if len(argv) >= 2 else DST
    subtitle = argv[2] if len(argv) >= 3 else "固件升级工具"
    return build(src, dst, subtitle)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
