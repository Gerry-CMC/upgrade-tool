"""仓库写入的原子落盘原语 —— 全 ``firmware_repo`` **只有这一套写法**。

``MANIFESTS.sha256`` 与 ``manifest.yaml`` 是整仓加载的前置条件（§10.2）：普通
``write_text`` 写到一半崩溃（断电 / 进程被杀）会留下半截文件，下次 ``load_index()``
直接 :class:`~firmware_manager.errors.ManifestSchemaError` → **整仓固件被拒绝加载**。

实现已收敛到 :mod:`firmware_manager.atomic_io`（全仓唯一原语）—— 此前仓库 /
``core/report/reporter`` / ``core/state/progress`` 各写了一份，三份的差异只会在断电时
才暴露（例如某一份少了一次 ``fsync``）。本模块保留为仓库层的**门面**：
``publisher`` / ``manifest_index`` / ``vendor_admin`` 的 ``from ._atomic import ...``
无需改动，也不让仓库层反向依赖 ``core.report``。

测试注入点随之移到 ``firmware_manager.atomic_io._write_text``（往临时文件写内容的那一步）。
"""

from __future__ import annotations

from ..atomic_io import atomic_copy_file, atomic_write_text

__all__ = ["atomic_copy_file", "atomic_write_text"]
