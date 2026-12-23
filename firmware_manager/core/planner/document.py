"""``plan.yaml`` / ``plan.json`` 读写（PRD §11.2）。

**计划即依据（不等于盲信）**：执行 `upgrade --plan` 前必须完成 §11.3 五项一致性硬校验，
不一致的设备置 `STALE_PLAN` 并跳过，严禁"按计划文本盲刷"。因此本模块的读取路径
必须**保留 unknown 字段并报警**，而不是静默丢弃 —— 一台主控生成的计划被另一台（版本不同）
的主控读取时，静默丢字段会让校验形同虚设。

格式由扩展名决定：``.json`` 走 JSON，其余走 YAML（``plan.yaml`` 是默认值）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final

import yaml

from ...constants import PLAN_VERSION_SUPPORTED, PLAN_VERSIONS_READABLE
from ...core.models.plan import UpgradePlanDocument
from ...errors import FwManagerError

__all__ = ["dump_plan", "load_plan", "plan_format_of"]

#: 允许的计划文件扩展名 → 序列化器名。
_FORMAT_BY_SUFFIX: Final[dict[str, str]] = {".json": "json", ".yaml": "yaml", ".yml": "yaml"}


def plan_format_of(path: Path) -> str:
    """按扩展名判定格式；未知扩展名按 YAML 处理（`plan.yaml` 是 §11.2 的默认形态）。"""
    return _FORMAT_BY_SUFFIX.get(Path(path).suffix.lower(), "yaml")


def dump_plan(document: UpgradePlanDocument, path: Path) -> Path:
    """写计划文件（原子落盘：临时文件 + ``replace``，避免读到半截计划）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = document.model_dump(mode="json")
    # 空的同卡成员清单不落盘（§11.3，2026-09-30）：绝大多数条目是单控制器卡，
    # 逐个写一行 `card_members: []` 只会让 plan.yaml 变长且全是噪音；
    # 缺失即等价于空（读取侧有默认值），所以省略不影响语义。
    for plan in payload.get("plans", []):
        if isinstance(plan, dict) and not plan.get("card_members"):
            plan.pop("card_members", None)

    if plan_format_of(target) == "json":
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    else:
        text = yaml.safe_dump(
            payload, allow_unicode=True, sort_keys=False, default_flow_style=False
        )

    tmp = target.with_name(f".{target.name}.tmp")
    try:
        # ``newline=""``：计划文件按 LF 落盘，跨平台字节一致（见仓库根 .gitattributes）
        tmp.write_text(text, encoding="utf-8", newline="")
        tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def load_plan(path: Path) -> UpgradePlanDocument:
    """读计划文件并做 Schema 校验（版本不符 / 结构非法一律抛错，绝不"尽力解析"）。"""
    source = Path(path)
    if not source.is_file():
        msg = f"计划文件不存在：{source}"
        raise FwManagerError(msg)

    raw = source.read_text(encoding="utf-8")
    try:
        data: Any = json.loads(raw) if plan_format_of(source) == "json" else yaml.safe_load(raw)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        msg = f"计划文件解析失败（{plan_format_of(source)}）：{source}：{exc}"
        raise FwManagerError(msg) from exc

    if not isinstance(data, dict):
        msg = f"计划文件顶层必须是映射（对象），实得 {type(data).__name__}：{source}"
        raise FwManagerError(msg)

    declared = data.get("plan_version")
    # 版本 1（单组件平铺）仍要**读得进** —— 载入时由 ``UpgradePlanEntry`` 提升为
    # 1 元素 ``components``；版本 2 起是组件列表形状。写出的一律是 PLAN_VERSION_SUPPORTED。
    if declared not in PLAN_VERSIONS_READABLE:
        msg = (
            f"计划 Schema 版本不匹配：文件为 {declared!r}，本版本支持 {PLAN_VERSIONS_READABLE}"
            f"（写出 {PLAN_VERSION_SUPPORTED}）"
            f"（§11.2 向前兼容基线；禁止跨版本盲刷）"
        )
        raise FwManagerError(msg)

    # ``extra="forbid"`` 会让未知字段直接报错 —— 这正是我们要的：宁可拒绝执行，
    # 也不要用一个"少读了几个字段"的计划去刷硬件。
    return UpgradePlanDocument.model_validate(data)
