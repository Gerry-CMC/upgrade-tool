"""目标机 OS 身份 → 驱动包目录键（``os_key``）—— 纯函数，零 SSH / 零 Qt。

**目录名就是这里的输出**：``drivers/<vendor>/<os_key>/<version>/``。
所以「这张映射表改一个字」= 「仓库里的目录全对不上」——它是契约，
``tests/test_driver_osinfo.py`` 用真实发行版文本钉住它。

规则：

* RedHat 家族（rhel / centos / rocky / almalinux / ol）统一成 ``el``，取**完整**
  ``VERSION_ID`` → ``el9.1-x86_64``（内核模块按次版本分 ABI：厂商的 ``el9.1`` 包只为
  RHEL 9.1 的内核 ``5.14.0-162.6.1.el9_1`` 编；只写到 ``el9`` 会让 9.x 各次版本互抢同一个包，
  装上去 rpm 自检拒绝、表现为「安装后版本不符」。CentOS Stream 的 VERSION_ID 只有 ``9``
  → ``el9-x86_64``，正好对上厂商的通用 ``el9`` 包）；
* Ubuntu / Debian 取完整 ``VERSION_ID`` → ``ubuntu22.04-x86_64``；
* 其它发行版用原始 ``ID``（小写）+ 主版本 → ``kylinv10-x86_64`` / ``deepin23-aarch64``；
* 拿不到 ``ID`` 时返回空串（调用方据此判 ``OS_UNSUPPORTED``，**不猜**）。
"""

from __future__ import annotations

from typing import Final

#: ``/etc/os-release`` 的 ``ID`` → 目录族名。
#: 键必须小写：:func:`parse_os_release` 先把 ID 归一成小写。
_FAMILY: Final[dict[str, str]] = {
    "rhel": "el",
    "centos": "el",
    "rocky": "el",
    "almalinux": "el",
    "ol": "el",
    "ubuntu": "ubuntu",
    "debian": "debian",
    "kylin": "kylin",
    "openeuler": "openeuler",
    "anolis": "anolis",
    "culinux": "culinux",
}

#: 这些族把**完整** VERSION_ID 写进目录名（``ubuntu22.04`` / ``el9.1``）；
#: 其余只取主版本段（``kylin`` → ``kylinv10``）。``el`` 必须算完整版本：
#: 内核模块 ABI 按次版本分家（见模块 docstring）。
_FULL_VERSION_FAMILIES: Final[frozenset[str]] = frozenset({"ubuntu", "debian", "el"})


def parse_os_release(text: str) -> tuple[str, str]:
    """解析 ``/etc/os-release`` 正文 → ``(ID, VERSION_ID)``。

    ``ID`` 小写归一；缺字段给空串。只认 ``KEY=VALUE`` 行，值两侧的引号剥掉
    （``ID="rhel"`` → ``rhel``）—— 真机上引号有无两种写法都存在。
    """
    values: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values.get("ID", "").strip().lower(), values.get("VERSION_ID", "").strip()


def os_key(os_id: str, version_id: str, arch: str) -> str:
    """``os_key`` = ``<族><版本>-<架构>``；未知发行版用原始 ID，空身份返回空串。"""
    ident = (os_id or "").strip().lower()
    family = _FAMILY.get(ident, ident)
    if not family:
        return ""
    version = (version_id or "").strip().lower()
    if version and family not in _FULL_VERSION_FAMILIES:
        version = version.split(".")[0]
    head = f"{family}{version}" if version else family
    arch_part = (arch or "").strip().lower()
    return f"{head}-{arch_part}" if arch_part else head
