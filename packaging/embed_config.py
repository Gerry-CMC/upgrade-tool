"""从 `config/*.yaml` 生成 `firmware_manager/_embedded_config.py`。

**为什么需要这一步**：交付给客户的产物里不该有 `config/products.yaml` 与
`config/vendor_mask.yaml` 的明文（见 :mod:`firmware_manager.config_codec`）。
这两份表的出厂值改成"编译进产物"的载荷，本脚本就是那次搬运。

**唯一真源仍然是仓库里那两份明文 YAML** —— 开发期照旧直接编辑它们，改完跑：

    python packaging/embed_config.py

忘了跑不会静默漂移：`tests/test_embedded_config.py` 会把载荷解出来与仓库明文逐字
比对，不一致就红；`--check` 是同一个判据的命令行版本，适合放进构建前检查。

**产物要入库**（不让它在打包时才生成）有两个理由：① 两条产线（PyInstaller 的 spec 与
Nuitka 的 build_nuitka）都能自动带上，不必各自再插一次生成步骤；② 测试与开发机直接
import 到它，行为与客户机一致。
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Final

from firmware_manager.config_codec import decode_payload, encode_payload

#: 本文件在 packaging/ 下，项目根在上一级 —— 用 __file__ 定位而不是 cwd
#: （与 :mod:`packaging.build_nuitka` 同一理由：从别处调用会把路径解析到错误位置）。
ROOT: Final[Path] = Path(__file__).resolve().parents[1]

PRODUCTS_SOURCE: Final[Path] = ROOT / "config" / "products.yaml"
VENDOR_MASK_SOURCE: Final[Path] = ROOT / "config" / "vendor_mask.yaml"
TARGET: Final[Path] = ROOT / "firmware_manager" / "_embedded_config.py"

#: 载荷按这个宽度折断成多个字符串字面量。理由只是可读性：一条 base64 动辄上万字符，
#: 单行会让 diff、编辑器与 blame 全部失去意义（E501 在本仓是 ignore 的，
#: 所以这里不是为了让 lint 过，纯粹是给人看的）。
CHUNK_WIDTH: Final[int] = 96


def read_source(path: Path) -> str:
    """读明文 YAML 的**字节级**正文（不经通用换行归一，保证往返逐字节一致）。"""
    return path.read_bytes().decode("utf-8")


def _literal(blob: str) -> str:
    """把 base64 载荷排成 `tuple[str, ...]` 字面量（空载荷 → 空元组）。"""
    if not blob:
        return "()"
    parts = [blob[at : at + CHUNK_WIDTH] for at in range(0, len(blob), CHUNK_WIDTH)]
    return "(\n" + "".join('    "' + part + '",\n' for part in parts) + ")"


#: 生成物的文件头。**这里不许出现任何来自 YAML 的内容** —— 生成物的价值就在于
#: 它是"读不出内容的一堆 base64"。
_TEMPLATE = '''"""内置配置载荷（**由 `packaging/embed_config.py` 生成，不要手改**）。

来源：`config/products.yaml` / `config/vendor_mask.yaml`。**仓库里那两份明文才是
唯一真源** —— 改完请跑：

    python packaging/embed_config.py

忘了跑不会静默漂移：`tests/test_embedded_config.py` 会把载荷解出来与仓库明文逐字
比对，不一致就红。

载荷为什么不是明文：见 :mod:`firmware_manager.config_codec` 的模块说明。一句话 ——
客户机上不该有可读的产品清单与脱敏定义，而 **Nuitka 不混淆字符串常量**（实测在产物
exe 里能直接扫到 `catalog.py` 的 `_CATALOG_HEADER` 字面量），所以"把 YAML 搬进
Python 常量"不等于藏起来，必须自己再套一层编码。

载荷按 :func:`functools.lru_cache` 记忆：配置表在界面刷新路径上会被反复取用，
重复解码纯属浪费（且比改动前的"每次重新读盘"更快）。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Final

from .config_codec import decode_payload

__all__ = ["products_text", "vendor_mask_text"]

_PRODUCTS_CHUNKS: Final[tuple[str, ...]] = {products}

_VENDOR_MASK_CHUNKS: Final[tuple[str, ...]] = {vendor_mask}


@lru_cache(maxsize=1)
def products_text() -> str | None:
    """出厂产品型号配置表正文（YAML 文本）。**没有内置载荷时返回 `None`**。

    `None` 与空串含义不同：`None` 是"这次构建没带内置表"（调用方应退回
    "没有这份配置"的既有行为），空串是"内置表就是空的"。
    """
    if not _PRODUCTS_CHUNKS:
        return None
    return decode_payload("".join(_PRODUCTS_CHUNKS))


@lru_cache(maxsize=1)
def vendor_mask_text() -> str | None:
    """出厂全局厂商脱敏表正文（YAML 文本）。语义同 :func:`products_text`。"""
    if not _VENDOR_MASK_CHUNKS:
        return None
    return decode_payload("".join(_VENDOR_MASK_CHUNKS))
'''


def build_module(products_text: str, vendor_mask_text: str) -> str:
    """生成 `_embedded_config.py` 的完整源码（纯函数，便于测试直接断言）。"""
    return _TEMPLATE.format(
        products=_literal(encode_payload(products_text)),
        vendor_mask=_literal(encode_payload(vendor_mask_text)),
    )


def generated() -> str:
    """按当前 `config/*.yaml` 生成源码。**源文件必须都在**：缺一份就报错。

    刻意不做"缺了就当空"：`products.yaml` 不在仓库里说明构建环境不对（而不是
    "这次不要产品表"），静默生成一份空表会让客户机上的下拉变成空的 —— 那正是
    `tests/test_packaging.py` 记着的 2026-09-30 事故形态。
    """
    missing = [path for path in (PRODUCTS_SOURCE, VENDOR_MASK_SOURCE) if not path.is_file()]
    if missing:
        raise SystemExit("源配置不存在：" + "、".join(str(path) for path in missing))
    return build_module(read_source(PRODUCTS_SOURCE), read_source(VENDOR_MASK_SOURCE))


def _payload_matches_source() -> bool:
    """生成物里的载荷**解码后**是否与 YAML 源逐字一致。

    为什么不用"生成源码逐字相等"：载荷是 ``zlib.compress(..., 9)`` 的字节流，
    **不同 zlib / Python 版本会产出不同的压缩字节**（解压语义相同）。CI 的 py3.10
    与 py3.14 就撞上过这个差异（2026-11-19）——逐字比对会把"语义完全正确"的生成物
    误判为过期。同步的本质是"内容一致"，判据就该按内容（解码后的明文）算。
    """
    if not TARGET.is_file():
        return False
    try:
        source = _load_embedded_payloads(TARGET.read_text(encoding="utf-8"))
    except (ValueError, KeyError):
        return False
    return source == (read_source(PRODUCTS_SOURCE), read_source(VENDOR_MASK_SOURCE))


def _load_embedded_payloads(module_source: str) -> tuple[str, str]:
    """从生成物源码里取出两段 chunk 元组并解码，返回 (products, vendor_mask) 明文。"""
    import ast

    tree = ast.parse(module_source)
    values: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        name = node.target.id
        if name not in ("_PRODUCTS_CHUNKS", "_VENDOR_MASK_CHUNKS") or node.value is None:
            continue
        blob = "".join(
            element.value
            for element in node.value.elts
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        )
        values[name] = decode_payload(blob)
    return values["_PRODUCTS_CHUNKS"], values["_VENDOR_MASK_CHUNKS"]


def sync_state() -> tuple[bool, str]:
    """生成物是否与 config/*.yaml 同步，外加一句给人看的话（纯函数，只读盘）。

    抽出来是为了让**构建前门禁**（packaging/build_nuitka.py 与 FirmwareManager.spec）
    与 --check 共用**同一个判据** —— 门禁另写一套比对迟早与生成器漂开，那正是这套
    机制要防的失效形态。

    为什么值得让构建硬失败：客户版**不随包** products.yaml / vendor_mask.yaml
    （见 spec 的 SEALED_CONFIG_FILES），出厂表就是这个编译进产物的载荷；载荷过期时
    客户机上的产品下拉、设备→产品反查、CLI 覆盖面全按旧表走，而且**没有任何报错**。
    2026-10-30 现场：products.yaml 里 enabled: false 的三个型号在交付版里照常出现 ——
    就是改了 YAML 却忘了重新生成载荷。
    """
    if not _payload_matches_source():
        return False, (
            f"[embed] {TARGET.name} 与 config/*.yaml **不同步**："
            "改过配置表 / 脱敏表却没重新生成。"
            "请跑：python packaging/embed_config.py"
        )
    return True, f"[embed] {TARGET.name} 与 config/*.yaml 同步（载荷解码后逐字一致）"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 firmware_manager/_embedded_config.py")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只校验生成物是否与 config/*.yaml 同步，不写盘（不同步时以非零码退出）",
    )
    args = parser.parse_args(argv)

    fresh = generated()
    current = TARGET.read_text(encoding="utf-8") if TARGET.is_file() else None

    if args.check:
        ok, message = sync_state()
        print(message)
        return 0 if ok else 1

    if current == fresh:
        print(f"[embed] {TARGET.name} 已是最新，无需重写")
        return 0
    TARGET.write_text(fresh, encoding="utf-8", newline="")
    print(f"[embed] 已写入 {TARGET}（{len(fresh)} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
