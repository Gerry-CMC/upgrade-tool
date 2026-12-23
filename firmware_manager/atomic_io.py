"""原子落盘的唯一原语：同目录临时文件 → ``fsync`` → ``os.replace``。

为什么必须有它：报告、进度快照、``MANIFESTS.sha256``、``manifest.yaml`` 都是
"读者随时可能打开"的文件；普通 ``write_text`` 写到一半崩溃（断电 / 进程被杀）会留下
半截文件 —— 报告会解析失败、进度会读回垃圾，而固件清单会直接导致**整仓拒绝加载**（§10.2）。

三条不变量（三处调用点必须一致，这也是把它们收敛到本模块的原因）：

1. **临时文件建在目标同目录**：``os.replace`` 的原子性只在同一文件系统内成立；把 tmp
   放 ``/tmp`` 在本机可能恰好同一挂载点，搬到目标机就是"复制 + 删除"，读侧仍能读到半截；
2. **按 LF 落盘**（``newline=""``）：Windows 文本模式的 ``\r\n`` 翻译会让字节与哈希在
   跨平台间漂移（``MANIFESTS.sha256`` 校验的是字节）；
3. **失败清 tmp、绝不碰目标**：任何异常下目标文件要么是完整旧内容、要么是完整新内容。

调用点：:mod:`firmware_manager.firmware_repo._atomic`（仓库写入）、
:func:`firmware_manager.core.report.reporter.atomic_write_text`（报告）、
:meth:`firmware_manager.core.state.progress.ProgressWriter.atomic_write_json`（进度快照）。
三处都只是本原语的薄包装 —— 各自再写一份的代价是"三份里的某一份少了一次 fsync"，
而这种偏差只会在断电时才暴露。
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import Final, TextIO

__all__ = ["atomic_copy_file", "atomic_write_bytes", "atomic_write_text"]

#: 二进制搬运块大小：固件镜像可达数百 MB，禁止整份读入内存。
_CHUNK_SIZE: Final[int] = 1024 * 1024


def _write_text(stream: TextIO, content: str) -> None:
    """把 ``content`` 写给已打开的文本流 —— **测试注入点**。

    独立成函数（而不是内联进 :func:`atomic_write_text`）是为了让回归用例能模拟
    "写到一半抛错"：这里一抛，原子写就必须清掉临时文件、且**绝不碰**目标文件。
    """
    stream.write(content)
    stream.flush()
    os.fsync(stream.fileno())


def atomic_write_text(path: Path, content: str) -> Path:
    """原子写入文本（按 LF 落盘），返回目标路径。父目录按需创建。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as stream:
            _write_text(stream, content)
        os.replace(tmp, target)
    except BaseException:
        # 失败不得留下 .tmp 残骸，更不能碰目标文件（旧内容必须完好无损）。
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return target


def atomic_write_bytes(path: Path, payload: bytes) -> Path:
    """原子写入二进制（同目录 tmp + fsync + replace）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return target


def atomic_copy_file(source: Path, destination: Path) -> Path:
    """原子搬运文件：先流式写临时文件，再 ``os.replace`` 覆盖目标。

    先写 tmp 再替换，保证搬镜像被打断时目标位置要么是旧文件、要么什么都没有，
    不会留下被截断的新镜像（那正是"有 bin 没 manifest"最容易骗过下次入库的形态）。
    """
    source_path = Path(source)
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(handle, "wb") as out, source_path.open("rb") as inp:
            shutil.copyfileobj(inp, out, length=_CHUNK_SIZE)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return target
