"""内置配置载荷（**由 `packaging/embed_config.py` 生成，不要手改**）。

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

_PRODUCTS_CHUNKS: Final[tuple[str, ...]] = (
    "eNrVW3lcU2e6PkvWc3KyJweyKqjgila0LtWSPSExLNkIkKQtHX+/3oq2dDqOd6xNgqCyiLtTtdbdVqutM50uc2/nVhQNoNIi",
    "i6isgoCK+47i/YJSvWrvrdP7z/zL+eU7fN/3vs/7vM/znt+53klPWpCRzjWzuNa0zJQ0N9ebasuwp3OdaVouwfpT4gs9n6nX",
    "ljeECm90Bf/a4r+5ruGrymWXy9e1HVu8vG+uFmaICRJ+DYE5MEtUWn/hPTb3Rdf/X5/P06sWnrwfaq7KP7w/+PWNYM13NUva",
    "Vt44ur4mtLTkYtPy7jlqi04rS0xa0tUQ3PdTbse22i0XVt66t/Z6jf8vx2vX1viv9vjv7shvaVhSe6mir3vZlytq++7v7ezb",
    "dfZi5f0/l5eXLnzQHvhrV0HrTwWdm4oe3C9f/PdN9w4GS6/6HwRXfrJ3Q0NXbsODmIQkqz7DShRX3CxfvH5r96Hg/euB+5+t",
    "3LV2bVN9wZWToQeHC+8fz13TGCj9R21h7bL6M2t/PJK7+nTd143+03cKTmxfVN8erD0cutz88Zr8+p/2b285seNCVdnZolBv",
    "7ZLj94p3XfJXXyro/OJ1PTg/Vxx1EFcwDp1kUmqI1feP6ZNyvz5VsL+56N7akqaq8sItW482BarvWmZUXPhb2cGKhdWthcsv",
    "Fdw4XXx6fUnTuVDBlk311w1JWbm38p3zZ00bFTN84tgFM2Q0ekaq9HW9u2LX3764cTG3ojtwL3dl0bcbGrrzmu6VHa20QpAo",
    "QUbBjcqmu317Oy/vbOopr1he0d2qUtMJjaaw+l7g1rKlPeUEq/Z++6eNrdsPNQnchFlCsqQUsfEVnC50GXlFF65Ufv7xH9PA",
    "7026bLazYcU5f+OR4rI8k66w+4D/u5OBA2tr888su3Jl3f1bgX0n6//jeuDkyWDzR3kdFRbN4uWdUaPe5Nb23d3d1bbzxL2K",
    "ip1lR68v7P4hsOUHf/W9LC1h1tmJup03V1y6s6q+PLD5Vt03t/wPOv3n1xUdv557o4qQkmKTLvUlylzDmt6e4M662tXXin9o",
    "AefPhjCUakDMApnG7o13vWEQD+OyrYLZbkxEsSTOZmvA/ZpgbSSDbVHbIwVDRKk7GtpC9etKq/pEKMYgLEkYR0KqMNmwDIcv",
    "KuJVgyeLjlpoOiOss1pEdO0rNExkMhIKkcKX4oiOHcNQjqEzTc6aLaeLWjsKTmwrOn5jVqKBMBvdIL42H70a6Dmee2fHyn+s",
    "29DQu6TnYGXP2cLQuaVfhPx9xSeWVfz5yr21R44E/tYgpa++c3ThiYryU22LO076cyv89Xsl0q0PaoLXT+oRDWlTieEMC0pV",
    "cbHAydaSgnOB/Tuai6tWHe3442sDz5f+2BPYciT/4qX8U5uLGg5UfP7l5pMHc0NH9QIfai+turDoesWiPZfyextKev+ytL2j",
    "YttH22/94O86HGzes3zDtjWhmwWVP5U23yhsuWwwUilSlcMx3zWSphiLGkJn/ysmWaey5N4OFB5rC1afq+i7t2Hfnxs6m7e1",
    "9H1+8lJFzyehY5eDF9oD6w4VnAf59fnUYWOJE4U9K2+eXP/DqdzVvbWrfypoBOezeVF1V/D4D6Hb7R+v/o/6o32fNT/Y0XIu",
    "dKWw4n7twtKzIL6XdB4tuvQxyM+yjSVbj1dkp2TpDeVVe8sru/J+fFBUEipoPV9ye3FxT3fZJ6se5qc+b0/b8T2duiWlpwJL",
    "2vOrjpf07FxaeTdUvHXr1a6FV6v8vYtW7slbc6anpKP74Ilb+aGjS7/pLb64pbn42IpDDcsPnAv8LVS3pDz3PlhsTeH+pqWH",
    "G0JVbev2fD/1d65sw9oj5f5992u+7sm9V95/v21Dh44h9Eamz+cYL5xsWL2/Ofh9b03u5cCJa/7ziwp/OJnXfb78eNeGLTvr",
    "q0/sPn9t09lzVTe3V127olrceK781KWCpgO5azpyOxbVftP8ydV7AF+X7roL4rvoRukcA6FJKjxzwv/dAX/35polh1aUlq67",
    "0Ltwz/W6bx8U3TsWOL01v+94sPpAWUX3sr3FD/Pn9dyz+5Zvz0spbroRaF6/qLZjSe35yq66jX9ZfeJw+/ZDJ3e1ng91rC+v",
    "7FhytDt8fpfuFjfuXnrueNlfi/aeuBm4eMl/ZdeKgvXLOs4A/Cc0i0KdRWf3FV35qeyT/M1nOkqOgqxdtHLD31dX1uQ2dNFN",
    "hXXnA/s/B88JAW/T/cOBzltLD21eFsxb13a+4HwP3QTyt6Q3kHvwp/Ki3XtrzwbLzua2rVu27aO1J67mtXWHOm6C+H15dpRu",
    "w9d7azpP7+28ZtIZCGft6juBxiP+B2sX1ZzIvVBTdu7KhnWraw78sOVU7+cnz5cfLSg/djmvpiMYKM3vPl/U+lXw7EGwPni/",
    "ISXLX5P3ydc71x/sKag9XX7y3OILPwa2tunW79l2/NCZ7OC15sC1vBXF36zu7CjobAkdblp8rXXhnu456YQ9bQJ9MA2XcREN",
    "3+sD+LjkXOXBM2cDJ1sCfzvory+p++7KitLQuvZO/zdXa7Ze8V8/56/9diE4hjvnSuu7N377nydO1W45dXfn6R9CHV+WV15c",
    "1HlBi2gKLvcUda0D+yeUvE19ZwP3jywtX7ly9S5Q3yy63G86C1rai67uXtp7NfRf+VsfnAT4kntvLTj/VX1VS05cCZ2/vai1",
    "A+BDYP+euk+urTjQsbauBcRX0/K7RW0/5XZty9/f42+8HH7/vi9qurqzeeRohOFz1q7pC16/4b+dl3etdGnofHlt3/K162vv",
    "Vxi0qVn63NW3azZXFLW3gvzLbzkIfl957dTGJQXVh26C/Nt+tSl0+auDl48uvtBUtPKqv/pccdNfShqvV25bPJM3RKSMp4uM",
    "wx1aWJd/szWQez//1hlQH4r6WssWbdxaXr7w6v5g87Zl+z4H+NYfPwVdD0B8lTTWVH65ZmvnD4uPNfkfrFy+eu3axiMFHQdC",
    "19oCJ68Gt+z3P/iK64ijTMMFUybzjBEONewD+JX77d3Fh0/nn9q2sKE9tHHlpgd3c4+0B5s3Lfts5ar9p5acPxu62V14s33x",
    "8svg/ri8TW13So5Xgecrv/lqfcXBJaFrlUdPBk5e9396xL9/dd1nt5d1N65uvhPM7Xp0f9c3+S9dAPjsYbCGae3qmctrQ+su",
    "HAj+9X7NloPB3i5d/OwRSfmnS3PX1BWUba79R/eKG/vT3sqt+H55cM2qpj59UuHyO7+boTcZILPdJIfwuYZYBzhfEL88wgbw",
    "UQf2n2QF/CODjcvVajyKP5XNG7bk1Lb5fPDcYrHb5TaHz8lykOkOkxyj/kH/geHR70urekgmDql5DgxVsq1sH5aWaoiOHM6A",
    "5on4SXx7hoRGyW3oAfxEaym6tbmk8Q7gJzPhWKZ4lNBjEhi0XEhVcKcndPgGwJeH/K1ux+UVV9vWtzUGd1+q8Z8JVtcHm/9i",
    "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",
)

_VENDOR_MASK_CHUNKS: Final[tuple[str, ...]] = (
    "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",
)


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
