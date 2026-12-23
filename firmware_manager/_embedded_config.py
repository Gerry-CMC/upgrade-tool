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
    "eNrVe3lYk2e6/rdk/ZIve/JBVgsqoFa04l4t2RMSw5KNAEna0vG6elq0Q6fjeGrbJCjKJq44VWvdtVptnel0mXM6pyJoAJEW",
    "WVUWEQRU3HcUf29QqkfsmXp6fn/Mv/mub3nf937u537u58nvnO+kJX6YnsYxMTmW1IzkVBfHk2JNt6VxHKkaDs58P+G5rs/V",
    "aSqagwU3egJ/bffdXN/8VdWKyxXrO44tWzmwQAPTRDgBv4rAbJgpLG288C6L87zP/x+vL9QpF5+4H2yryT1yMPD1jUDdd3V5",
    "HatvVG+oCy4vvti6sne+yqzVSBMS83qaAwd+yunaXr/1wupb99Zdr/P95Xj9ujrf1T7f3Z257c159ZcqB3pXfLmqfuD+/u6B",
    "PWcvVt3/c0VF6eIHnf6/9uSf/im/e3Phg/sVy/6++V5ZoPSq70Fg9af7Nzb35DQ/iIpPtOjSLXhR5c2KZRu29R4O3L/uv//Z",
    "6j3r1rU25l85EXxwpOD+8ZySFn/pP+oL6lc0nln349Gctacavm7xnbqT37RjaWNnoP5I8HLbJyW5jT8d3NHetPNCTfnZwmB/",
    "fd7xe0V7LvlqL+V3f/GaDuyfM5Y8gsOfiE4zKtT42vvHdIk5X5/MP9hWeG9dcWtNRcHWbdWt/tq75jmVF/5WXla5uPZ0wcpL",
    "+TdOFZ3aUNx6Lpi/dXPjdX1iZs6tXMeit2eNi4qZMuHDOVIKNT1F8prOVbnnb1/cuJhT2eu/l7O68NuNzb1LWu+VV1dZIEgY",
    "LyUxDIrWuwP7uy/vau2rqFxZ2XtaqaLianVB7T3/rRXL+ypwZv39zt0tp3ccbuW7cJOYYEpIIsPLDKrAaeAWXrhS9fknf0oF",
    "9xu1WSxH86pzvpajReVLjNqC3kO+7074D62rzz2z4sqV9fdv+Q+caPyP6/4TJwJtHy/pqjSrl63sjhj3Bqd+4O7eno5dTfcq",
    "K3eVV19f3PuDf+sPvtp7mRrcpLXhDbturrp0Z01jhX/LrYZvbvkedPvOry88fj3nRg0uIURGbcpLpAX6kv6+wK6G+rXXin5o",
    "B/vPgjCUrEdMfKna5olzvq4XjeawLPx5LkxIMifMY6nB+RphTTiNZVbZwvkjhSk7mzuCjetLawaEKEbDzYkYW0woMenodLs3",
    "IuwVvTuTipopWgOstZiFVM3LFExoNOByodybbI+MHk9TjKfSjY66racKT3flN20vPH7j7QQ9bjK4AL62VF/19x3PubNz9T/W",
    "b2zuz+srq+o7WxA8t/yLoG+gqGlF5Z+v3Ft39Kj/b80S6to71YubKitOdizrOuHLqfQ17hdLtj2oC1w/oUPUhFUpgtPNKFnJ",
    "wfwnThfnn/Mf3NlWVLOmuutPrw5dX/5jn3/r0dyLl3JPbilsPlT5+ZdbTpTlBKt1fC9qK625sPR65dJ9l3L7m4v7/7K8s6ty",
    "+8c7bv3g6zkSaNu3cuP2kuDN/KqfSttuFLRf1hvIJInSbl/kHEuRT0D1wbP/FZWkVZpzbvsLjnUEas9VDtzbeODPzd1t29sH",
    "Pj9xqbLv0+Cxy4ELnf71h/PPg/j6fOboCXhTQd/qmyc2/HAyZ21//dqf8lvA/mxZWtsTOP5D8HbnJ2v/o7F64LO2BzvbzwWv",
    "FFTer19cehbgO6+7uvDSJyA+yzcVbztemZWcqdNX1OyvqOpZ8uODwuJg/unzxbeXFfX1ln+65mF86pbs6zi+r1ubV3rSn9eZ",
    "W3O8uG/X8qq7waJt2672LL5a4+tfunrfkpIzfcVdvWVNt3KD1cu/6S+6uLWt6Niqw80rD53z/y3YkFeRcx88rKTgYOvyI83B",
    "mo71+76f+Ttnln7d0Qrfgft1X/fl3KsYPN+OUaPG4zoD3eu1TxJM16892Bb4vr8u57K/6Zrv/NKCH04s6T1fcbxn49ZdjbVN",
    "e89f23z2XM3NHTXXriiXtZyrOHkpv/VQTklXTtfS+m/aPr16D/Dr8j13Ab4Lb5TO1+PqxIIzTb7vDvl6t9TlHV5VWrr+Qv/i",
    "fdcbvn1QeO+Y/9S23IHjgdpD5ZW9K/YXPYyf13LOHli5Y0lyUesNf9uGpfVdefXnq3oaNv1lbdORzh2HT+w5fT7YtaGiqiuv",
    "uje0f5fuFrXsXX7uePlfC/c33fRfvOS7smdV/oYVXWcA/+PqpcHuwrMHCq/8VP5p7pYzXcXVIGqXrt7497VVdTnNPVRjQcN5",
    "/8HPwXWcz918/4i/+9byw1tWBJas7ziff76PagTxW9zvzyn7qaJw7/76s4Hyszkd61ds/3hd09UlHb3BrpsAv1PnRWg3fr2/",
    "rvvU/u5rRq0ed9SvveNvOep7sG5pXVPOhbryc1c2rl9bd+iHrSf7Pz9xvqI6v+LY5SV1XQF/aW7v+cLTXwXOloHng/frkzN9",
    "dUs+/XrXhrK+/PpTFSfOLbvwo39bh3bDvu3HD5/JClxr819bsqrom7XdXfnd7cEjrcuunV68r3d+Gm5LnUx9gcKQchA1z+MF",
    "/Jh3rqrszFn/iXb/38p8jcUN311ZVRpc39nt++Zq3bYrvuvnfPXfLgbbcOdcaWPvpm//s+lk/daTd3ed+iHY9WVF1cWl3Rc0",
    "iDr/cl9hz3qwflzB3Txw1n//6PKK1avX7gH5zazN+aY7v72z8Ore5f1Xg/+Vu+3BCcAvOffWgf1fM1CT13QleP720tNdgB/8",
    "B/c1fHpt1aGudQ3tAF+tK+8WdvyU07M992Cfr+Vy6P0Hvqjr6c3iEi8iNK+jvmQgcP2G7/aSJddKlwfPV9QPrFy3of5+pV6T",
    "kqnLWXu7bktlYedpEH+57WXg/qprJzfl5dcevgnib8fV1uDlr8ouVy+70Fq4+qqv9lxR61+KW65XbV82lztSqIijCg0xdg2s",
    "zb152p9zP/fWGZAfCgdOly/dtK2iYvHVg4G27SsOfA74bRA/+T0PAL6KW+qqvizZ1v3DsmOtvgerV65dt67laH7XoeC1Dv+J",
    "q4GtB30PvuLYY0mzGPwZ07mGMLsK9gL+yvn27rIjp3JPbl/c3BnctHrzg7s5RzsDbZtXfLZ6zcGTeefPBm/2FtzsXLbyMjg/",
    "Dndzx53i4zXg+upvvtpQWZYXvFZVfcJ/4rpv91HfwbUNn91e0duytu1OIKfn0fld3+y7dAHws5vGHK2xqeaurA+uv3Ao8Nf7",
    "dVvLAv092rh5YxJzT5XmlDTkl2+p/0fvqhsHU9/Mqfx+ZaBkTeuALrFg5Z3fzdEZ9ZDJZpRBjAX6aDvYX4BfLm4F/KgF60+0",
    "AP2RzmLIVCpGBG8mizs67+T2RTxw3Wy22WRWu9fBtBNpdqMMI/9R94H+0f2lNX0EnQGpuHYMVbAsLC+WmqKPDI+hQQuFvESe",
    "LV1MIeU09wF9ojEX3tpS3HIH6JO5cDRdNE7gNvL1Gg6kzL/TFzxyA/DLQ/3WsPPyqqsdGzpaAnsv1fnOBGobA21/MWr9J7oC",
    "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",
    "CPQjmSJlyCle1gyZRsWYq4iluDk8ipcsV6icyUr3v2L+Gk1KDuUvlTeJTk0hkj0Znv9L/2D8BOAvvRHm1MiYkSF/fHHtg5zO",
    "w2B+w3VpKXeB87O2pp23LwTv5IL+7m+eH0meb8QH++9uHKTKf8uE3tJ96FXNiwLxoTfIYBaofz4U0WAawC+LEQYKBbB/MD9W",
    "iID6wigWcSGSLFuIQQgF1M8RY54+fyY6LD/HCl+Po46k0xEVLIubkqS0OYVWVezP+Uc1XjDuF+IjDBebQ/7/NEI4kYoaHFKj",
    "VURnk2Y+rq9sGk5CHG8EjTJ6OpzG4CZaDVTwfjdEmcjGBQTgJ4gDjRK+51ZnU+2EPiXR5E1i2+wAfxBdhniStRu3bmkIHtl7",
    "p2dXa3P5IT8upvLCSJzStu5lfQ36eWO0G7//vn7gzu57wV0tP1U++K7qUsXyH3sDB2qW1lUXXy4yRc16C/T3wXyAN0oX2Hq9",
    "8dtDOXcOFVWuzq3qHew/9mFaa1K4/nWBeAR1mnTNgYKNzX15LaUVJzsLLvb71tUBf6itqHJT9a11Rxv0H/LVGh79rVB/amlj",
    "e86tC8HO2pV/9nEnK8ZTuLFsINftuAdWKnCq+eUXLCIJzSin4BqPMwa8PwKK1c9/aQG+5sqPZjoB1m/xdV3EIxgKjSeVBPRJ",
    "ygiM4iG3ruy3WzNSClaee9ifX37jVvDr3aD/nhXqb7mFqdmAaeQQ4Sk8fjbwUy+OUDFXsnZuHFO/7thp4C827R7wHasH/ckl",
    "d1uLL/aA/vkm33d1xy6G+pPnuoB/Xnata/Gtfl/J2dxrh41xhnBmmJJTd796R0vzrpYTpZXfltb0Lmk8X7jvUkFDjzHmjWgt",
    "WF9dA/CPr2ZOGfmGozlww9d7JMG/8eayylO+66tzahtKC/dse3AXzFcETm1e8f32DVVteQfPgP4k0Hd6XAe7PKkpUdEo8G9/",
    "+3xTlJ1b09WsjBgXBc4/7+Ttx/7d+6B/dvShvwz8+9Tf7N9FWRJROo4ok7UGKQV+Syv8FfUTjWUZVj+RmeLH9ZNDGg9DylkA",
    "PxwVE7XpxAoD8A9AfE6ijhHyo9BplvCMeB6D7NASdkqof2RwcyijNR57JHvCEP/+uvxpB6HzKH+KpfBjfa9/rO+ZXifgD53W",
    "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",
    "Zw==",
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
