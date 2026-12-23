"""配置载荷编解码 + 「明文 / 密文 / 内置」三级读取（客户版配置封存）。

**要解决的问题**：``config/products.yaml``（产品型号配置表）与
``config/vendor_mask.yaml``（全局厂商脱敏表）是**厂家侧**的产品清单与脱敏定义。
交付给客户的 exe 里，这两份文件不该以可读文本存在 —— 客户读到脱敏表就等于知道
"哪个厂商被藏起来了"，脱敏本身立刻失效；读到产品表则能看到停用型号、真实
``vendor``、``pci_ids`` 与刷写命令模板。

**三级读取（顺序固定，先命中先赢）**：

1. ``<path>``        —— 明文。**存在即赢**：开发机 / 运维机的既有布局，行为与引入本
   模块之前**逐字一致**（照旧可以手改 YAML）。
2. ``<path>.enc``    —— 密文。客户机上由工具**自己写出来**的那一份（例如上传厂商工具
   后把 ``tool`` 关联写回型号表）。载荷经 XOR + zlib + base64，记事本 / ``type`` /
   ``strings`` / 资源管理器全文搜索都读不出内容。
3. 内置载荷          —— 编译进产物的出厂表（:mod:`firmware_manager._embedded_config`，
   由 ``packaging/embed_config.py`` 从 ``config/*.yaml`` 生成）。

**作用域**：内置载荷只顶替**本程序自己的**配置表（:func:`is_own_config`）。用户显式
指定别处的 ``products.yaml`` 而它不存在时仍旧是"空表" —— 拿本程序的出厂表去顶是答非
所问，也让"临时目录里的表缺位 = 空表"这条既有语义原地不动。

**写盘规则**：**明文文件存在就写明文，不存在就写密文**（见 :func:`write_target`，
调用方须先用 :func:`is_own_config` 限定作用域）。
"开发机照旧手改 YAML"与"客户机绝不再落明文"因此由同一套代码满足，**不需要构建开关** ——
忘了加开关就会漏一份明文出去，而"不需要记性"正是这条规则的价值。

**防护等级要说清（不要高估它）**：XOR + zlib + base64 挡的是"随手翻看"。它挡不住把 exe
拆开逆向的人 —— 密钥必须在产物里，否则程序自己也读不出来。这是"本地运行的程序必须能读
自己的配置"这一固有限制的直接后果，不是实现缺陷。真正的保密边界是"**客户机磁盘上不存在
明文**"，本模块就是为守这条边界而写的。
"""

from __future__ import annotations

import base64
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

__all__ = [
    "DATA_ROOT",
    "ConfigText",
    "SEALED_SUFFIX",
    "decode_payload",
    "encode_payload",
    "is_own_config",
    "is_sealed_layout",
    "read_config_text",
    "sealed_sidecar",
    "write_target",
]

#: 本程序的数据根 = `<包目录>/../`。两条产线下这里都正好是 `config/` 的父目录
#: （PyInstaller 下是 `_internal/`，Nuitka 下是 `_app/` —— 与
#: :func:`gui.presentation._project_roots` 用的是同一条规则，见仓库根 CLAUDE.md）。
#: 只用来判断"某个路径是不是**本程序自己的**配置表"。
DATA_ROOT: Final[Path] = Path(__file__).resolve().parents[1]

#: 密文副本的后缀：``config/products.yaml`` → ``config/products.yaml.enc``。
#: 用**追加**后缀而不是 ``with_suffix(".enc")``：后者会把 ``products.yaml`` 换成
#: ``products.enc``，"这是哪个配置文件的密文"从文件名上就读不出来了。
SEALED_SUFFIX: Final[str] = ".enc"

#: XOR 掩码。**这不是密码学密钥**（见模块开头）：它只负责让载荷在文件里不是可读文本。
#: 固定值而不是每次生成随机：同一份 YAML 生成出逐字节相同的模块，diff 干净、
#: "载荷是否与仓库明文同步"的断言才好写。长度 32。
_XOR_MASK: Final[bytes] = b"FwMgrCfg-v1-sealed-config-key-01"

#: 载荷来源。``file`` 之外的两种都算"封存布局"（磁盘上没有明文可读）。
Origin = Literal["file", "sealed", "embedded"]


@dataclass(frozen=True, slots=True)
class ConfigText:
    """一份配置的正文与来源。"""

    text: str
    origin: Origin

    @property
    def sealed(self) -> bool:
        """是否来自封存来源（密文 / 内置）。**明文以外的都算封存**。

        调用方拿它决定"要不要按客户侧口径收敛输出"（例如不把真实厂商名打进
        「检查固件仓库」的补行提示里）。
        """
        return self.origin != "file"


def _xor(data: bytes) -> bytes:
    """与 :data:`_XOR_MASK` 逐字节异或（对称：编解码同一份实现）。"""
    mask = _XOR_MASK
    size = len(mask)
    return bytes(byte ^ mask[index % size] for index, byte in enumerate(data))


def encode_payload(text: str) -> str:
    """把配置正文编成可安全落在磁盘 / 源码里的 ASCII 载荷。"""
    return base64.b64encode(zlib.compress(_xor(text.encode("utf-8")), 9)).decode("ascii")


def decode_payload(blob: str) -> str:
    """还原 :func:`encode_payload` 的产物。载荷坏了抛 ``ValueError``（不猜）。"""
    try:
        packed = base64.b64decode(blob.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError) as exc:
        raise ValueError(f"配置载荷不是合法 base64：{exc}") from exc
    try:
        raw = zlib.decompress(packed)
    except zlib.error as exc:
        raise ValueError(f"配置载荷解压失败（被截断 / 被改过？）：{exc}") from exc
    return _xor(raw).decode("utf-8")


def sealed_sidecar(path: str | Path) -> Path:
    """明文路径 → 它的密文副本路径（``products.yaml`` → ``products.yaml.enc``）。"""
    target = Path(path)
    return target.with_name(target.name + SEALED_SUFFIX)


def is_own_config(path: str | Path) -> bool:
    """`path` 是不是**本程序自己的** config 表（`<数据根>/config/<文件名>`）。

    **内置载荷只顶替本程序自带的那份表**。客户机上它缺位，内置的就是出厂值；反过来，
    用户显式指定了别处的 `products.yaml` 而那个文件不存在时，**不该**悄悄拿本程序的
    出厂表去顶 —— 用户问的是"那份文件"，答"这是我的产品表"是答非所问（典型症状是
    "我指到自己的仓库，界面上却冒出一堆我没配过的型号"）。

    这条判据同时让既有语义保持在原位：临时目录 / 任意路径下的 `products.yaml` 缺位
    仍旧是"空表"，不会凭空变成出厂表（`tests/test_product_catalog.py` 与
    `tests/test_gui_wizard_dialogs.py` 钉的就是这个）。
    """
    try:
        target = Path(path).resolve()
    except OSError:  # pragma: no cover - 只有路径本身非法时走到
        return False
    return target == (DATA_ROOT / "config" / target.name).resolve()


def is_sealed_layout(path: str | Path) -> bool:
    """目标明文文件不存在 = 封存布局（客户机）；存在 = 开发 / 运维布局。

    **只测明文那一份**：``<path>.enc`` 存在不代表"用户可以手改"，它恰恰说明上一次
    写入走了封存路径。
    """
    return not Path(path).is_file()


def read_config_text(
    path: str | Path,
    *,
    embedded: str | None = None,
    allow_embedded: bool = True,
) -> ConfigText | None:
    """按「明文 → 密文 → 内置」取配置正文；三处都没有返回 ``None``。

    ``embedded`` 由调用方给出（各配置各有各的内置载荷）；``allow_embedded=False``
    用于"这里只关心磁盘上写了什么"的场合（测试与诊断）。

    密文坏了**不比"没有这份配置"更糟**：退回下一级而不是抛错 —— 配置读不了不该让整个
    界面起不来（与 catalog / vendor_mask 既有的"一张坏行不该让整表失效"同一容错口径）。
    """
    target = Path(path)
    if target.is_file():
        return ConfigText(target.read_text(encoding="utf-8"), "file")

    sidecar = sealed_sidecar(target)
    if sidecar.is_file():
        try:
            return ConfigText(decode_payload(sidecar.read_text(encoding="utf-8")), "sealed")
        except ValueError:
            pass

    if allow_embedded and embedded:
        return ConfigText(embedded, "embedded")
    return None


def write_target(path: str | Path) -> Path:
    """写盘落点：**明文存在→明文；不存在→密文副本**。

    **调用方必须先确认这是本程序自己的配置表**（:func:``is_own_config``）—— 本函数是
    "客户机绝不再落明文"的唯一实现点。开发机（仓库里那份明文 YAML 一直在）永远走明文
    分支，行为与改动前一致；客户机的 ``config/`` 里没有明文，于是任何一次写入
    （如上传工具后的 ``tool`` 关联、PCI 回填）都只会生成 ``<path>.enc``。

    用户指定的**别处**路径不适用：那是他的文件，把它悄悄变成 ``.enc`` 只会让人找不到
    自己刚存的东西（``catalog.py::save_catalog`` 里就是这么分流的）。
    """
    target = Path(path)
    return target if target.is_file() else sealed_sidecar(target)
