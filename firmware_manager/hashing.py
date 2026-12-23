"""SHA256 全链路校验工具（PRD §18）——硬约束 9。

覆盖五类校验对象：升级固件、回滚镜像、厂商工具二进制、dump 转储固件、``MANIFESTS.sha256`` 清单。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Final

__all__ = ["is_sha256", "sha256_bytes", "sha256_file", "sha256_text", "verify_sha256"]

CHUNK_SIZE: Final[int] = 1024 * 1024
_HEX_LEN: Final[int] = 64
_HEX: Final[frozenset[str]] = frozenset("0123456789abcdefABCDEF")


def is_sha256(value: str) -> bool:
    return isinstance(value, str) and len(value) == _HEX_LEN and all(c in _HEX for c in value)


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    """流式计算文件哈希（固件镜像可达数百 MB，禁止一次性读入内存）。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256(path: Path, expected: str) -> bool:
    """比对实际文件哈希与期望值（大小写无关）。"""
    if not is_sha256(expected):
        return False
    return sha256_file(path).lower() == expected.lower()
