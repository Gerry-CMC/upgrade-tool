"""主机清单的 Excel 通道（PRD §7）—— **小白不用碰 YAML**。

为什么用表格而不是"再做一个表单"：

* 现场交付时机器往往是**几十上百台**，表格可以从 CMDB / Excel / 运维台账里
  直接复制粘贴，而表单只能一台台敲；
* 表格本身就是交接物：填完的 xlsx 可以进 Git、可以发邮件评审，
  比"我在这台主控上配过了"可追溯。

设计取舍：

* **列名兼容中英文**。小白拿到的是中文表头（"主机ID"），脚本导出的可能是英文键名
  （"id"），两种都认 —— 因为反复被问"为什么我这个表导不进去"的成本远高于多认几个别名。
* **整批成功或整批不写**。导入 100 台里第 87 台 IP 写错，只写前 86 台比一台都不写
  更难收拾（你不知道哪些写了）。所以先全量校验，有问题就把**行号**报出来。
* **``password`` 列可选**。导出的模板里它是空列，填了就写进清单（并提醒 600 权限），
  不填就走环境变量 —— 绝不替用户编一个默认密码。

依赖 ``openpyxl`` —— 它是**运行时必需**依赖（见 ``pyproject.toml``），
装完工具就必须可用。这里仍然延迟导入（避免为了刷一台机器去加载 Excel 库），
但一旦找不到，说明环境不完整，而不是"用户少装了个可选包"。
表格也可以是 CSV（Excel 里"另存为 CSV"即可），那条路径只用标准库。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from ..deps import reinstall_hint
from ..errors import InventoryError
from ..identity import validate_host_id
from .writer import HostDraft, InventoryEditor

__all__ = [
    "COLUMNS",
    "ImportResult",
    "export_hosts",
    "export_template",
    "import_into",
    "read_rows",
]

#: 列定义：(字段键, 中文表头, 是否必填, 列说明)
COLUMNS: Final[tuple[tuple[str, str, bool, str], ...]] = (
    ("id", "主机ID", True, "英文数字，唯一；是日志/备份目录键，不支持中文与空格"),
    ("hostname", "显示名", False, "仅用于界面展示，可留空"),
    ("address", "地址IP", True, "SSH 连接用，可填 IP 或主机名"),
    ("port", "端口", False, "默认 22"),
    ("username", "用户名", True, "能登录且能 sudo 的账号"),
    ("password", "密码", False, "可留空；留空则用环境变量 FWMANAGER_<主机ID>_PASSWORD"),
    ("enabled", "纳管", False, "填 是/否，默认 是；填“否”则扫描时跳过这台"),
    ("product_hint", "产品提示", False, "仅辅助匹配，如 mock；一般留空"),
    # ---- BMC 带外（2026-10-14）：地址/用户名非敏感；口令明文随清单保存，
    #      但**模板与导出的一律留空**（与 SSH 密码列同口径，约束 12 / §19.1）。
    ("bmc_address", "BMC地址IP", False, "BMC 带外地址；可留空，填了才能带外探活"),
    ("bmc_username", "BMC用户名", False, "BMC 登录账号，可留空"),
    (
        "bmc_password",
        "BMC密码",
        False,
        "可留空；留空则用 bmc_credentials_env 环境变量（与本文并存时环境变量优先）",
    ),
)

#: 表头别名（小写、去空格后比对）—— 兼容中文表头、英文键名与常见写法。
_ALIASES: Final[dict[str, str]] = {}
for _key, _label, _required, _note in COLUMNS:
    # 键一律小写：查表侧已把表头 lower 过，这里不归一就会出现
    # “地址IP 明明写了却说为空” 这种最难查的问题。
    _ALIASES[_key.lower()] = _key
    _ALIASES[_label.lower()] = _key
_ALIASES.update(
    {
        "主机 id": "id",
        "主机编号": "id",
        "host": "id",
        "ip": "address",
        "地址": "address",
        "ip地址": "address",
        "地址ip": "address",
        "主机地址": "address",
        "管理ip": "address",
        "ssh端口": "port",
        "账号": "username",
        "登录用户": "username",
        "user": "username",
        "口令": "password",
        "pwd": "password",
        "启用": "enabled",
        "是否纳管": "enabled",
        "备注": "product_hint",
        # ---- BMC 带外（2026-10-14）：兼容「bmc / 带外 / bmcip / bmc账号」等写法 ----
        "bmc": "bmc_address",
        "bmc ip": "bmc_address",
        "bmcip": "bmc_address",
        "bmc地址": "bmc_address",
        "带外": "bmc_address",
        "带外地址": "bmc_address",
        "bmc账号": "bmc_username",
        "bmc用户": "bmc_username",
        "bmc登录用户": "bmc_username",
        "bmc口令": "bmc_password",
        "带外密码": "bmc_password",
    }
)

_TRUE_WORDS: Final[frozenset[str]] = frozenset({"是", "y", "yes", "true", "1", "启用", "开"})
_FALSE_WORDS: Final[frozenset[str]] = frozenset({"否", "n", "no", "false", "0", "停用", "关"})


@dataclass(frozen=True, slots=True)
class ImportResult:
    """导入结果：成功行数 + 逐行错误（行号按**表格行号**，方便直接定位）。"""

    created: int
    updated: int
    total: int
    errors: tuple[str, ...]
    backup: Path | None = None

    @property
    def ok(self) -> bool:
        return not self.errors


def _normalize_header(value: Any) -> str:
    return str(value or "").strip().lower().replace("（", "(").replace("）", ")")


def read_rows(path: Path) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    """读表格 → 行的字典列表。支持 ``.xlsx`` / ``.xlsm`` / ``.csv``。

    返回 ``(rows, errors)``；表头里一个可识别列都没有时给出可执行的提示。
    """
    path = Path(path)
    if not path.is_file():
        msg = f"表格文件不存在：{path}"
        raise InventoryError(msg)
    suffix = path.suffix.lower()

    grid: list[list[Any]] = []
    if suffix in {".xlsx", ".xlsm"}:
        try:
            from openpyxl import load_workbook
        except ImportError as exc:  # pragma: no cover - 环境不完整路径
            msg = reinstall_hint(("openpyxl",)) + "\n（openpyxl 用于读取 .xlsx）"
            raise InventoryError(msg) from exc
        workbook = load_workbook(path, data_only=True, read_only=True)
        sheet = workbook.worksheets[0]
        for row in sheet.iter_rows(values_only=True):
            grid.append(list(row))
        workbook.close()
    elif suffix == ".csv":
        with open(path, encoding="utf-8-sig", newline="") as handle:
            grid = [list(row) for row in csv.reader(handle)]
    else:
        msg = f"不支持的表格格式：{path.suffix}（支持 .xlsx / .csv）"
        raise InventoryError(msg)

    while grid and all(_normalize_header(cell) == "" for cell in grid[0]):
        grid.pop(0)
    if not grid:
        return [], ("表格是空的（连表头都没有）",)

    header = [_normalize_header(cell) for cell in grid[0]]
    mapping: dict[int, str] = {}
    for index, name in enumerate(header):
        key = _ALIASES.get(name)
        if key:
            mapping[index] = key
    if not mapping:
        expected = "、".join(label for _key, label, _required, _note in COLUMNS if _required)
        return [], (f"没认出任何列。表头至少要包含：{expected}",)

    rows: list[dict[str, Any]] = []
    for offset, raw in enumerate(grid[1:], start=2):
        if all(_normalize_header(cell) == "" for cell in raw):
            continue
        row: dict[str, Any] = {"__line__": offset}
        for index, key in mapping.items():
            row[key] = raw[index] if index < len(raw) else None
        rows.append(row)
    return rows, ()


def _to_bool(value: Any, *, default: bool) -> bool:
    text = _normalize_header(value)
    if not text:
        return default
    if text in _TRUE_WORDS:
        return True
    if text in _FALSE_WORDS:
        return False
    return default


def _draft_row(draft: HostDraft) -> list[Any]:
    """按 ``COLUMNS`` 顺序把草稿摊平成一行表格值（**凭据列一律留空**）。

    位置取自 ``COLUMNS`` 而不是硬编码列表：再加一列时不会出现
    "表头多一列、导出行少一列"的错位（错位会让密码落到别的列上）。
    """
    values: dict[str, Any] = {
        "id": draft.id,
        "hostname": draft.hostname or "",
        "address": draft.address,
        "port": draft.port,
        "username": draft.username,
        "password": "",  # SSH 密码是 SecretStr：永不导出（约束 12）
        "enabled": "是" if draft.enabled else "否",
        "product_hint": draft.product_hint or "",
        "bmc_address": draft.bmc_address or "",
        "bmc_username": draft.bmc_username or "",
        "bmc_password": "",  # BMC 明文口令同样永不导出（约束 12）
    }
    return [values.get(key, "") for key, _label, _required, _note in COLUMNS]


def import_into(inventory_path: Path, table_path: Path) -> ImportResult:
    """把表格导入主机清单。

    **整批校验、整批写入**：任何一行有问题就一行都不写，并把行号报出来。
    写入前自动备份清单。
    """
    rows, errors = read_rows(Path(table_path))
    if errors:
        return ImportResult(created=0, updated=0, total=0, errors=errors)

    editor = InventoryEditor(Path(inventory_path))
    existing = {draft.id for draft in editor.drafts()}

    drafts: list[HostDraft] = []
    problems: list[str] = []
    seen: set[str] = set()
    line_of: dict[str, int] = {}
    for row in rows:
        line = row["__line__"]
        host_id = str(row.get("id") or "").strip()
        address = str(row.get("address") or "").strip()
        username = str(row.get("username") or "").strip()
        if not host_id:
            problems.append(f"第 {line} 行：主机ID 为空")
            continue
        if not address:
            problems.append(f"第 {line} 行（{host_id}）：地址IP 为空")
            continue
        if host_id in seen:
            problems.append(f"第 {line} 行：主机ID {host_id} 在表格里重复")
            continue
        # ID 合法性在**第一轮**就查：它是日志/备份目录键（§7 R46），
        # 拖到写库才发现的话，一次只能报一条错误，用户得改一遍导一遍。
        try:
            validate_host_id(host_id)
        except ValueError as exc:
            problems.append(f"第 {line} 行（{host_id}）：{exc}")
            continue
        seen.add(host_id)
        line_of[host_id] = line

        port_raw = str(row.get("port") or "").strip()
        if port_raw:
            if not port_raw.isdigit():
                problems.append(f"第 {line} 行（{host_id}）：端口 {port_raw!r} 不是数字")
                continue
            port = int(port_raw)
        else:
            port = 22

        password = str(row.get("password") or "").strip()
        bmc_address = str(row.get("bmc_address") or "").strip()
        bmc_username = str(row.get("bmc_username") or "").strip()
        bmc_password = str(row.get("bmc_password") or "").strip()
        drafts.append(
            HostDraft(
                id=host_id,
                address=address,
                username=username or "root",
                hostname=str(row.get("hostname") or "").strip() or None,
                port=port,
                password=password or None,
                enabled=_to_bool(row.get("enabled"), default=True),
                product_hint=str(row.get("product_hint") or "").strip() or None,
                # BMC：留空即 None —— upsert 合并时缺字段会保留清单里原有的值。
                bmc_address=bmc_address or None,
                bmc_username=bmc_username or None,
                bmc_password=bmc_password or None,
            )
        )

    if problems:
        return ImportResult(created=0, updated=0, total=len(rows), errors=tuple(problems))

    created = 0
    updated = 0
    for draft in drafts:
        try:
            state = editor.upsert(draft)
        except InventoryError as exc:
            # 主机 ID 合法性这类错误只有 Schema 才知道 —— 报的时候必须带上表格行号，
            # 否则用户对着几百行的 Excel 找不到是哪一行。
            return ImportResult(
                created=0,
                updated=0,
                total=len(drafts),
                errors=(f"第 {line_of.get(draft.id, 0)} 行（{draft.id}）：{exc}",),
            )
        if state == "created" and draft.id not in existing:
            created += 1
        else:
            updated += 1

    validate_errors = editor.validate()
    if validate_errors:
        return ImportResult(created=0, updated=0, total=len(drafts), errors=validate_errors)

    backup = editor.save()
    return ImportResult(
        created=created, updated=updated, total=len(drafts), errors=(), backup=backup
    )


def export_template(path: Path) -> Path:
    """生成一份带示例和说明的空白模板（小白照着填就行）。"""
    path = Path(path)
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        msg = reinstall_hint(("openpyxl",)) + "\n（openpyxl 用于写出 .xlsx）"
        raise InventoryError(msg) from exc

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "主机清单"

    headers = [label for _key, label, _required, _note in COLUMNS]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="2F5597")
        cell.alignment = Alignment(horizontal="center")

    # 示例行：用注释标出"这是一行示例，填之前删掉"
    # 走 _draft_row 生成 → 列顺序永远与 COLUMNS 一致；密码/BMC密码两列留空。
    for example in (
        HostDraft(
            id="srv-001",
            hostname="机柜A-01",
            address="192.168.1.10",
            port=22,
            username="root",
            enabled=True,
            bmc_address="10.10.0.10",
            bmc_username="ADMIN",
        ),
        HostDraft(
            id="srv-002",
            hostname="机柜A-02",
            address="192.168.1.11",
            port=22,
            username="root",
            enabled=False,
            bmc_address="10.10.0.11",
            bmc_username="ADMIN",
        ),
    ):
        sheet.append(_draft_row(example))
    sheet.freeze_panes = "A2"

    notes = workbook.create_sheet("填写说明")
    notes.append(["列", "是否必填", "说明"])
    for cell in notes[1]:
        cell.font = Font(bold=True)
    for _key, label, required, note in COLUMNS:
        notes.append([label, "必填" if required else "选填", note])
    notes.append([])
    notes.append(["注意", "", "示例两行只是格式示范，导入前请删掉或改成真实机器"])
    notes.append(["注意", "", "密码列留空更安全：改用环境变量 FWMANAGER_<主机ID>_PASSWORD"])
    notes.append(
        [
            "注意",
            "",
            "BMC密码列同样建议留空：改用清单里的 bmc_credentials_env 环境变量"
            "（与明文并存时环境变量优先）",
        ]
    )
    notes.append(["注意", "", "BMC 三列都可留空；只填 BMC地址IP 也能做带外探活"])
    notes.append(["注意", "", "主机ID 只能是字母/数字/点/下划线/短横线，不能有空格与中文"])
    notes.column_dimensions["A"].width = 14
    notes.column_dimensions["B"].width = 10
    notes.column_dimensions["C"].width = 70

    for index, (_key, _label, _required, _note) in enumerate(COLUMNS, start=1):
        sheet.column_dimensions[chr(64 + index)].width = 16 if index <= 2 else 20

    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return path


def export_hosts(inventory_path: Path, out_path: Path) -> Path:
    """把当前清单导出成表格（方便在 Excel 里批量改完再传回来）。"""
    editor = InventoryEditor(Path(inventory_path))
    drafts = editor.drafts()
    out_path = Path(out_path)

    if out_path.suffix.lower() == ".csv":
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow([label for _key, label, _r, _n in COLUMNS])
            for draft in drafts:
                writer.writerow(_draft_row(draft))
        return out_path

    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        msg = reinstall_hint(("openpyxl",)) + "\n（openpyxl 用于写出 .xlsx）"
        raise InventoryError(msg) from exc

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "主机清单"
    sheet.append([label for _key, label, _required, _note in COLUMNS])
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="2F5597")
    for draft in drafts:
        # 密码 / BMC密码两列在 _draft_row 里一律留空：SecretStr 不落产物（约束 12）。
        sheet.append(_draft_row(draft))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(out_path)
    return out_path
