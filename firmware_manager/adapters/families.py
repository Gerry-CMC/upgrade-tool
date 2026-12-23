"""``(厂商 CLI, 设备类型)`` → Adapter 类名 —— products.yaml 到实现的唯一映射。

**为什么需要它**：``config/products.yaml`` 是厂家与开发的**唯一维护点**。一行里
真正有约束力的是 ``tool``（厂商标称用哪个 CLI）与 ``device_type``，而不是
``adapter:`` 那个自由字符串 —— 后者没人校验，写错了要到执行期才以
"Adapter X 不可用或未注册"暴露。所以选实现的键取 **``(tool, device_type)``**：
``tool`` 已由 ``catalog`` 强制"等于 upgrade_command 的首 token"，是**已被校验过**的键。

**边界（说清楚，免得期望错位）**：

* 往**已有工具家族**加型号 → 只改 products.yaml，**不用碰本文件**。
  例：再加一款 ``ps3cli`` 管的 RAID 卡，:data:`FAMILIES` 一行都不用动。
* 加一个**新工具**（新 CLI）→ 必须新增解析器类并在本文件登记。
  这不是"多维护了一份清单"，而是"解析一个新 CLI 的输出的代码，任何 YAML 都表达不了"。

**ZKTL / Stars 按同族复用**：它们也用 ``ps3cli``，但没有对应的测试硬件，
无法确认输出格式与 Linkdata 完全一致，故暂按同族映射到同一实现。
若发现字段名/分块方式不同，症状是该型号扫不出设备 —— 届时在本文件拆出独立实现即可。
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "FAMILIES",
    "resolve_adapter_name",
]

#: ``(tool, device_type)`` → Adapter 类名（``@register_adapter`` 注册的名字）。
#:
#: 键里的 ``device_type`` 取 ``DeviceType`` 的**字符串值**（``"raid"`` / ``"hba"`` …），
#: 与 ``products.yaml`` 的写法一致 —— 这里刻意不 import 枚举，避免
#: ``families → constants`` 之外再多一条依赖，也让本表可以肉眼对照产品表。
FAMILIES: Final[dict[tuple[str, str], str]] = {
    # ── ps3cli：一个工具覆盖 RAID / HBA / PCIe Switch 三族 ──────────────
    ("ps3cli", "raid"): "LinkdataRAIDAdapter",
    ("ps3cli", "hba"): "Ps3HBAAdapter",
    ("ps3cli", "switch"): "Ps3SwitchAdapter",
    # ── Broadcom：同一工具按设备类型分两个实现（命令族不同）──────────
    ("storcli64", "raid"): "BroadcomRAIDAdapter",
    ("storcli64", "hba"): "BroadcomHBAAdapter",
    # ── 其余厂商 ────────────────────────────────────────────────────
    ("sxecli", "nic"): "SxeNicAdapter",
    # sxe2cli 是 NIC 侧**另一个独立 CLI**（新一代 1260/1263 系列）：与 sxecli 不同，
    # 它按**设备 BDF** 寻址（``-d 0000:27:00.0``），命令、编号口径都不同 → 单独一个实现。
    ("sxe2cli", "nic"): "Sxe2NicAdapter",
    ("shcacli", "ib"): "SugonIBAdapter",
}


def resolve_adapter_name(tool: str | None, device_type: str | None) -> str | None:
    """``(工具, 设备类型)`` → Adapter 类名；没有对应实现返回 ``None``。

    ``None`` 是**正常返回值**不是错误：形如 ``("shcacli", "ib")`` 尚未实现时，
    调用方应据此给"暂不支持"的如实结论，而不是抛异常把整次扫描带走。
    """
    key = (str(tool or "").strip(), str(device_type or "").strip().lower())
    if not key[0] or not key[1]:
        return None
    return FAMILIES.get(key)
