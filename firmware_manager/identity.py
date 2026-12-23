"""稳定身份与产物键派生 —— 硬约束 2 / 13 / 14 的唯一实现位置。

* ``device_id`` 由 ``pci_address(BDF) → serial → board_id`` 优先级派生（§8 R1）。
  ``c0/c1/c2`` 是厂商工具按 PCI 枚举顺序动态分配的逻辑索引，插拔/换槽即漂移，
  **禁止**用作设备唯一 ID、数据库主键、文件或目录名（约束 2）。
* ``job_id`` 含主控主机标识与时分秒（§13.1 R46），避免多主控本地 SQLite 各自从 001 起冲突。
* ``host_id`` 是主机唯一身份，SQLite 主键、``backup/<job>/<host_id>/``、``logs/<job>/<host_id>/``
  一律用它；IP 只允许出现在展示列（§7 R46）。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Final, TypeVar

from .constants import (
    CONTROLLER_ALIAS_PATTERN,
    DEVICE_ID_PREFIX_BDF,
    DEVICE_ID_PREFIX_BOARD,
    DEVICE_ID_PREFIX_SERIAL,
    JOB_ID_PATTERN,
    JOB_ID_TIME_FORMAT,
    PATH_SAFE_ID_PATTERN,
    TASK_ID_PATTERN,
)

__all__ = [
    "assert_path_safe",
    "build_job_id",
    "build_task_id",
    "controller_index_key",
    "controller_index_number",
    "derive_device_id",
    "device_dir_segment",
    "looks_like_controller_alias",
    "match_by_identity",
    "next_job_seq",
    "normalize_pci_address",
    "short_controller_host",
    "validate_host_id",
]

_ALIAS_RE: Final[re.Pattern[str]] = re.compile(CONTROLLER_ALIAS_PATTERN)
#: 逻辑索引别名里的"前缀 + 数字"两段（``psw12`` → ``psw`` / ``12``）。
#: **取数字只许走 :func:`controller_index_number`**，别再各写 ``^[cC](\d+)$``。
_ALIAS_PARTS_RE: Final[re.Pattern[str]] = re.compile(r"(?i)^([a-z]*)(\d{1,4})$")
_PATH_SAFE_RE: Final[re.Pattern[str]] = re.compile(PATH_SAFE_ID_PATTERN)
_IPV4_RE: Final[re.Pattern[str]] = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_NON_ALNUM: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9]+")
#: ``function`` 段的分隔符**两种都收**：``lspci`` 用 ``.``（``0000:3b:00.0``），
#: 而 ``storcli64`` / ``sas4ircu`` 的 ``PCI Address`` 字段四段全用冒号（``0000:3b:00:0``）。
#: 只认点号会让厂商工具读到的 BDF 全部判非法 —— 现场表现就是"BDF 抓不到/是错的"。
_BDF_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?P<domain>[0-9a-fA-F]{4}):)?(?P<bus>[0-9a-fA-F]{2,4}):"
    r"(?P<dev>[0-9a-fA-F]{2})[.:](?P<func>[0-7])$"
)

#: ``storcli64`` / ``ps3cli`` 的 ``PCI Address`` 字段实测形态：``00:41:00:00``
#: —— bus / device / function 各 2 位十六进制，domain 2 位（多 domain 机器上会是 4 位）。
#: 与 ``lspci`` 的 ``0000:3b:00.0``（点分 function）不同，也与同族工具的
#: ``0000:3b:00:0`` 不同。不认这种形态的后果：``PCI Address`` 字段解析失败 →
#: 只能退回"Bus/Device/Function 十进制字段组装"这条兜底；那条兜底一旦因为工具版本
#: 差异缺字段，设备就没有 BDF，``device_id`` 只能退到序列号（跨槽位稳定性更差）。
_STRIPED_BDF_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<domain>[0-9a-fA-F]{2,4}):(?P<bus>[0-9a-fA-F]{2}):"
    r"(?P<dev>[0-9a-fA-F]{2}):(?P<func>[0-9a-fA-F]{2})$"
)

#: 三段形态 ``bb:dd.f``（无 domain）。**只认带点号的那种**：三段全冒号的写法
#: （``41:00:0``）与上面的"2 位一段四段式"无法区分，猜错会把 bus 与 domain 弄反，
#: 而 BDF 是设备身份的一部分 —— 宁可判非法，也不猜。
_SHORT_BDF_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<bus>[0-9a-fA-F]{2}):(?P<dev>[0-9a-fA-F]{2})[.](?P<func>[0-7])$"
)


def looks_like_controller_alias(value: str) -> bool:
    """逻辑索引形态（``c0`` / ``p1`` / ``psw0`` / ``shca0``）—— 命中即禁止用作身份或目录键。

    ⚠️ 判据是**厂商前缀白名单**（见 :data:`~firmware_manager.constants.CONTROLLER_ALIAS_PATTERN`），
    不是"字母 + 数字"：``srv0`` / ``node1`` 这类正常主机名**必须**继续放行，
    否则用户给主机起个带数字的名字就会被判非法目录键。
    """
    return bool(_ALIAS_RE.match(value.strip()))


def controller_index_number(raw: str | None) -> int | None:
    """逻辑索引别名 → 数字部分（``c1``→1、``p0``→0、``psw2``→2、``shca3``→3、``0``→0）。

    **全仓唯一实现**：各 Adapter 的 ``_index_for`` 过去各自写 ``^[cC](\\d+)$`` /
    ``^[cCpP]*(\\d+)$``，还配一句 ``str(payload)[1:]`` 硬切首字符 ——
    于是 ``psw0`` 会被切成 ``sw0``、``shca0`` 会切出 ``hca0``，
    ``int()`` 直接抛 ``ValueError``，或者更糟：静默解析成错误的编号把命令打到别的卡上。

    **只认"已知厂商索引形态"或纯数字**（``srv0`` 这类普通名字返回 ``None``）：
    放宽成"字母+数字"会让一个拼错的值静默解析出编号，而编号就是"打到哪张卡"的依据。
    取不到返回 ``None``（**禁止用 0 兜底**）。
    """
    text = (raw or "").strip()
    if not text:
        return None
    if not (looks_like_controller_alias(text) or text.isdigit()):
        return None
    match = _ALIAS_PARTS_RE.match(text)
    if match is None:
        return None
    try:
        return int(match.group(2))
    except ValueError:  # pragma: no cover - 正则已保证是数字
        return None


def assert_path_safe(value: str, kind: str) -> str:
    """目录键 / 主键安全校验：字符集、长度、禁止逻辑索引、禁止 IP。"""
    candidate = (value or "").strip()
    if not _PATH_SAFE_RE.match(candidate):
        msg = f"{kind} 不是合法的目录键/主键：{value!r}（须匹配 {PATH_SAFE_ID_PATTERN}）"
        raise ValueError(msg)
    if looks_like_controller_alias(candidate):
        msg = f"{kind} 不得为逻辑控制器索引（c0/c1/...）：见 §8 设备稳定身份约束"
        raise ValueError(msg)
    if _IPV4_RE.match(candidate):
        msg = f"{kind} 不得为 IP 地址：IP 仅作连接与展示用途（§7）"
        raise ValueError(msg)
    return candidate


def validate_host_id(value: str) -> str:
    """``host_id`` —— 主机在平台内的唯一身份（DB 主键 + 产物目录键）。"""
    return assert_path_safe(value, "host_id")


def normalize_pci_address(raw: str) -> str:
    """规范化 PCI BDF 为 ``dddd:bb:dd.f`` 小写形态（跨工具/跨重启可比对）。

    三种输入形态都收（现场三种都真实出现过）：

    * ``dddd:bb:dd.f`` / ``dddd:bb:dd:f`` —— ``lspci`` 与部分 storcli 输出；
    * ``bb:dd.f`` —— 三段短形态（无 domain）；
    * ``dd:bb:dd:ff`` —— ``storcli64 show all`` 的 ``PCI Address`` 字段
      （**每段 2 位**，见 :data:`_STRIPED_BDF_RE`）。

    输出**恒为** ``dddd:bb:dd.f`` —— 这样 storcli 读到的 ``0000:3b:00:0`` 与
    lspci 读到的 ``0000:3b:00.0`` 会收敛成同一个字符串，才能互相比对。
    """
    text = (raw or "").strip().lower()

    striped = _STRIPED_BDF_RE.match(text)
    if striped is not None:
        function = int(striped.group("func"), 16)
        if function > 7:  # pragma: no cover - PCI 规范只允许 0~7
            msg = f"非法 PCI BDF 地址：{raw!r}（function 段超出 0~7）"
            raise ValueError(msg)
        domain = striped.group("domain").zfill(4)
        return f"{domain}:{striped.group('bus')}:{striped.group('dev')}.{function}"

    match = _BDF_RE.match(text) or _SHORT_BDF_RE.match(text)
    if match is None:
        msg = f"非法 PCI BDF 地址：{raw!r}（期望形如 0000:3b:00.0）"
        raise ValueError(msg)
    domain = match.groupdict().get("domain") or "0000"
    return f"{domain}:{match.group('bus').zfill(2)}:{match.group('dev')}.{match.group('func')}"


def _slug(raw: str) -> str:
    return _NON_ALNUM.sub("_", (raw or "").strip()).strip("_")


def slug_segment(raw: str) -> str:
    """把任意串压成一个安全的路径段（``device_dir_segment`` 内部用的就是它）。

    对外暴露是因为**校验方需要用它**：目录名里的 ``device_id`` 是**压过**的
    （``d-0000_81_00_0`` → ``d_0000_81_00_0``），拿原始串去比对末尾必然对不上 ——
    备份目录的护栏就栽在这一条上（报"备份目录键非法"，而目录其实完全正确）。
    """
    return _slug(raw)


def derive_device_id(
    *,
    pci_address: str | None = None,
    serial: str | None = None,
    board_id: str | None = None,
) -> str:
    """按 ``pci_address(BDF) → serial → board_id`` 派生稳定 ``device_id``（§8）。

    三者全缺 → 无法建立跨重启稳定身份，直接报错（禁止回退用 c0/c1 兜底）。
    """
    if pci_address:
        base = f"{DEVICE_ID_PREFIX_BDF}-{_slug(normalize_pci_address(pci_address))}"
        if serial:
            base = f"{base}-{_slug(serial)}"
        return assert_path_safe(base, "device_id")
    if serial:
        return assert_path_safe(f"{DEVICE_ID_PREFIX_SERIAL}-{_slug(serial)}", "device_id")
    if board_id:
        return assert_path_safe(f"{DEVICE_ID_PREFIX_BOARD}-{_slug(board_id)}", "device_id")
    msg = "缺少稳定身份信息（pci_address / serial / board_id 至少一项），无法派生 device_id"
    raise ValueError(msg)


_T = TypeVar("_T")


def _normalized_bdf(raw: str | None) -> str:
    """规范化 BDF；解析不出返回空串（调用方据此跳过 BDF 判据，而不是猜）。"""
    if not raw:
        return ""
    try:
        return normalize_pci_address(raw)
    except (TypeError, ValueError):
        return ""


def match_by_identity(
    candidates: Iterable[_T],
    *,
    device_id: str | None = None,
    pci_address: str | None = None,
    serial: str | None = None,
    pci_first: bool = False,
) -> _T | None:
    """在候选设备里按**稳定身份**定位"同一张卡" —— 全仓唯一实现。

    ``device_id`` 是**计划期快照里的名字**，而它按 ``BDF → serial → board_id``
    派生：同一张卡在不同时刻发现（装了厂商 CLI 读得到序列号 / 只读 lspci 读不到），
    得到的名字会多出或少掉 serial 后缀 —— 但它们是**同一张卡**。只按名字精确匹配，
    就会把这张卡判成"本次发现未包含"（现场 2026-10-22：升级后重读设备因此失败，
    拿刷写前的旧版本去比目标版本，把一次成功的升级报成 ``VERIFY_VERSION_MISMATCH``）。
    故必须有 BDF → serial 兜底。

    判据顺序默认 ``device_id`` → ``pci_address`` → ``serial``，与
    :func:`~firmware_manager.core.state.recovery` 的恢复定位保持一致。
    ``pci_first=True`` 把 BDF 提到最前，供"同卡成员"用（成员的 ``device_id``
    来自计划期快照，而 BDF 来自 PCI 拓扑、两侧必然一致）。

    三者都没命中返回 ``None``；调用方必须把它当"没找到"处理（fail-closed），
    **不得**退化成"取第一个候选"。
    """
    items = list(candidates)
    wanted_bdf = _normalized_bdf(pci_address)

    def _by_device_id() -> _T | None:
        if not device_id:
            return None
        return next(
            (item for item in items if getattr(item, "device_id", None) == device_id),
            None,
        )

    def _by_bdf() -> _T | None:
        if not wanted_bdf:
            return None
        return next(
            (
                item
                for item in items
                if _normalized_bdf(getattr(item, "pci_address", None)) == wanted_bdf
            ),
            None,
        )

    def _by_serial() -> _T | None:
        if not serial:
            return None
        return next((item for item in items if getattr(item, "serial", None) == serial), None)

    probes = (
        (_by_bdf, _by_device_id, _by_serial) if pci_first else (_by_device_id, _by_bdf, _by_serial)
    )
    for probe in probes:
        hit = probe()
        if hit is not None:
            return hit
    return None


def controller_index_key(controller_index: str | None) -> str:
    """逻辑索引 → 目录名里的短标识（``c1`` → ``c1``，``psw0`` → ``psw0``，``Controller 1`` → ``c1``）。

    已经是厂商别名形态的原样保留（Switch 的 ``psw0`` 不该被压成 ``c0`` ——
    目录名是排障时人读的，改前缀等于把"这是哪张卡的哪个编号"改错）；
    其它形态（如工具汇总表里的 ``Controller 1``）按最后一个数字归一成 ``cN``。

    取不到就返回空串（**不是错误**：预检没跑完时快照里没有这个值，
    而路径必须仍能算出来 —— 落盘只看目录名，见 :func:`device_dir_segment`）。
    """
    text = (controller_index or "").strip().lower()
    if not text:
        return ""
    if looks_like_controller_alias(text):
        return text
    digits = re.findall(r"\d+", text)
    return f"c{int(digits[-1])}" if digits else ""


def device_dir_segment(
    *,
    device_id: str,
    pci_address: str | None = None,
    model: str | None = None,
    controller_index: str | None = None,
) -> str:
    """设备目录名 —— 把"这是哪张卡"写在目录名里（§19.1 的人读版）。

    形如 ``0000_41_00.0_HBA-9500-8i_c1_d-0000_41_00_0-SKC0465049``：
    现场打开 ``logs/<job_id>/<host_id>/`` 时要能一眼认出是哪个型号、哪个 BDF，
    而不是面对一串 ``d-0000_41_00_0-SKC0465049`` 去反查。

    **``device_id`` 始终是最后一段，且逐字等于** :func:`derive_device_id` 的产物：

    * 键前缀（BDF 优先、其次序列号、最后 board_id）与 :func:`derive_device_id`
      的三级优先级同构 —— 这一点是刻意对齐的，**别改成别的字段**：
      ``device_id`` 本身就是按 BDF 优先派生的，若这里改成"优先放序列号"，
      一旦设备身份退化到 ``s-<serial>`` 形态就会出现两种优先级并存；
    * 目录名是**展示与定位**用，不是身份（身份仍是 ``device_id``）：尾巴必须原样保留，
      否则"这个目录是哪台设备"就得靠猜。

    任何一段非法（型号里带空格/斜杠等）一律**丢弃该段而不是整串报错**：
    厂商型号名里带空格是常态（``MegaRAID 9560-8i 4GB``），
    为它把整个 Task 卡死在建目录这一步，代价远大于目录名短一点。

    PCI 地址用 ``_`` 替代 ``:``（那个字符在文件名里合法，但在 shell 与部分工具里要转义，
    现场 `ls` 出来也更难读）。
    """
    segments: list[str] = []
    if pci_address:
        try:
            bdf = normalize_pci_address(pci_address)
        except ValueError:
            bdf = ""
        if bdf:
            segments.append(bdf.replace(":", "_"))
    # 没有 BDF 时不再补一段"定位段"：``device_id`` 本身已按
    # ``BDF → serial → board_id`` 三级派生，尾巴里本来就有那个值，
    # 再抄一遍只会得到 ``SKC0465049_..._s_SKC0465049`` 这种自我重复。
    if model:
        segments.append(str(model).strip())
    controller = controller_index_key(controller_index)
    if controller:
        segments.append(controller)
    segments.append(str(device_id or "").strip())

    safe = [segment for segment in (_slug(item) for item in segments) if segment]
    if not safe:
        return _slug(device_id) or "device"
    return "_".join(safe)


def short_controller_host(controller_host: str) -> str:
    """主控主机名短标识（进 job_id）。"""
    slug = re.sub(r"[^A-Za-z0-9_.-]", "-", (controller_host or "").strip()).strip("-.")[:32]
    if not slug:
        msg = f"主控主机名不可用于 job_id：{controller_host!r}"
        raise ValueError(msg)
    return slug


def build_job_id(controller_host: str, *, created_at: datetime | None = None, seq: int = 1) -> str:
    """``JOB-<UTCyyyymmddTHHMMSS>-<主控主机名短>-<seq>``（§13.1）。"""
    when = created_at or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    job_id = (
        f"JOB-{when.astimezone(timezone.utc).strftime(JOB_ID_TIME_FORMAT)}"
        f"-{short_controller_host(controller_host)}-{seq:03d}"
    )
    if not re.match(JOB_ID_PATTERN, job_id):  # pragma: no cover - 防御
        msg = f"生成的 job_id 不合法：{job_id}"
        raise ValueError(msg)
    return job_id


def next_job_seq(existing: Iterable[str], *, controller_host: str, created_at: datetime) -> int:
    """同一秒内多 Job 冲突时序号自动进位而非覆盖（§13.1 唯一性约束）。"""
    prefix = (
        f"JOB-{created_at.astimezone(timezone.utc).strftime(JOB_ID_TIME_FORMAT)}"
        f"-{short_controller_host(controller_host)}-"
    )
    used = {
        int(job[len(prefix) :])
        for job in existing
        if job.startswith(prefix) and job[len(prefix) :].isdigit()
    }
    seq = 1
    while seq in used:
        seq += 1
    return seq


def build_task_id(seq: int) -> str:
    """``TASK-<nnn>``，Job 内唯一（全局唯一性由 ``(job_id, task_id)`` 复合键保证，§23）。"""
    task_id = f"TASK-{seq:03d}"
    if not re.match(TASK_ID_PATTERN, task_id):  # pragma: no cover - 防御
        msg = f"生成的 task_id 不合法：{task_id}"
        raise ValueError(msg)
    return task_id
