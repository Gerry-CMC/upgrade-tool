"""pydantic v2 模型基类与公共校验器。

全平台数据模型统一约束：

* ``extra="forbid"`` —— 未知字段直接报错（Manifest 里塞 ``command:`` 即在此被拒，约束 3）；
* ``frozen=True`` —— 模型不可变；状态推进一律 ``model_copy(update=...)`` 返回**新对象**；
* 时间一律 UTC 感知（§23 时钟基准），展示层再转本地时区。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict

__all__ = ["FrozenSchemaModel", "UtcDatetime", "ensure_utc"]


class FrozenSchemaModel(BaseModel):
    """所有业务数据模型的基类。"""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
        populate_by_name=True,
        revalidate_instances="always",
    )


def ensure_utc(value: datetime | None) -> datetime | None:
    """强制 UTC：无时区的输入按 UTC 接受，带其他时区的做转换（§23）。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


UtcDatetime = Annotated[datetime, AfterValidator(lambda v: ensure_utc(v) or v)]
