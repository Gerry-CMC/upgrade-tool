"""``MANIFESTS.sha256`` 仓库清单完整性校验（PRD §10.2 强化 ② / §18 第 5 条）。

清单**逐行列出全部 Manifest 文件及其哈希**，加载时逐一校验：
未登记或哈希不符的 Manifest **拒绝加载**，防止"往目录里塞一个 YAML 就能刷任意内容"。

文件格式（每行 ``<sha256>  <相对路径>``，与 ``sha256sum`` 输出兼容）::

    3f2a…  RAID/Broadcom/9560-16i/2.10.0.6/manifest.yaml
    9c81…  RAID/Broadcom/9560-16i/6.14/manifest.yaml
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from ..constants import MANIFEST_FILE_NAME, MANIFESTS_INDEX_NAME, SHA256_PATTERN, ErrorCode
from ..core.models.adapter_result import AdapterResult
from ..errors import ManifestSchemaError
from ..hashing import sha256_file
from ._atomic import atomic_write_text

__all__ = ["IndexProblems", "ManifestIndexEntry", "ManifestIndexValidator"]

#: ``SHA256_PATTERN`` 自带 ``^...$`` 锚点（用于全串校验），嵌入组合正则前须剥掉。
_SHA256_BODY: Final[str] = SHA256_PATTERN.removeprefix("^").removesuffix("$")

#: 清单每行形如 ``<sha256>  <相对路径>``（与 ``sha256sum`` 输出兼容）。
_INDEX_LINE_RE: Final[re.Pattern[str]] = re.compile(rf"^({_SHA256_BODY})\s+(.+)$")


@dataclass(frozen=True, slots=True)
class ManifestIndexEntry:
    sha256: str
    relative_path: str


@dataclass(frozen=True, slots=True)
class IndexProblems:
    """清单体检结果 —— **"文件没了"与"内容被改"必须分开记**。

    区分这两类是自愈的前提：

    * ``missing``（登记过、磁盘上已不存在）= 用户**删固件**的正常结果。
      让整仓固件因此拒绝加载是不可接受的（删掉一个旧版本 → 全仓刷不了）；
    * ``mismatched``（文件在，但哈希与清单不符）= 被改过或被人塞了东西，
      属于 §10.2 要 fail-closed 的那类，**绝不自愈**。
    """

    missing: tuple[str, ...] = ()
    mismatched: tuple[str, ...] = ()

    @property
    def is_clean(self) -> bool:
        return not self.missing and not self.mismatched


class ManifestIndexValidator:
    """``MANIFESTS.sha256`` 的解析与校验（fail-closed：任何异常都拒绝加载）。"""

    def __init__(self, repo_root: Path, index_file: Path | None = None) -> None:
        self._root = Path(repo_root)
        self._index = index_file or Path(repo_root) / MANIFESTS_INDEX_NAME
        #: 清单解析结果缓存。``load_all()`` 要对**每个** Manifest 判一次登记，
        #: 缓存前这里每次调用都要 ``read_text`` + 逐行正则，整仓加载因此反复读同一个文件。
        #: 用 ``(mtime_ns, size)`` 做守卫：清单被其它组件（如「上传固件」刷新索引）改写后
        #: 能立刻察觉，不会拿旧登记判"未登记"。
        self._entries: tuple[ManifestIndexEntry, ...] | None = None
        self._entries_stamp: tuple[int, int] | None = None
        #: ``相对路径 → 期望 sha256`` 映射（登记判定的 O(1) 索引，惰性建）。
        self._digests: dict[str, str] | None = None

    @property
    def index_path(self) -> Path:
        return self._index

    @property
    def exists(self) -> bool:
        return self._index.is_file()

    def _index_stamp(self) -> tuple[int, int] | None:
        """清单文件的 ``(mtime_ns, size)``；不存在（或读不到）返回 ``None``。"""
        try:
            info = self._index.stat()
        except OSError:
            return None
        return (info.st_mtime_ns, info.st_size)

    def _invalidate(self) -> None:
        """清单被重写 / 删除后丢弃缓存。

        漏掉这一步的后果很具体：``heal_index()`` 剔除失效登记后，``load_all()`` 仍按
        旧缓存判"未登记"，于是刚自愈完又重新报错。
        """
        self._entries = None
        self._entries_stamp = None
        self._digests = None

    def load_index(self) -> tuple[ManifestIndexEntry, ...]:
        """解析清单；格式非法（字段数、哈希长度、路径越界）即 :class:`ManifestSchemaError`。

        结果按实例缓存，并以文件 ``(mtime_ns, size)`` 为守卫（见 :attr:`_entries`）；
        ``prune_missing()`` 改写清单时会 :meth:`_invalidate`。
        """
        stamp = self._index_stamp()
        if stamp is not None and self._entries is not None and stamp == self._entries_stamp:
            return self._entries
        if stamp is None:
            msg = f"仓库缺少完整性清单 {MANIFESTS_INDEX_NAME}：{self._index}（§10.2 强化 ②）"
            raise ManifestSchemaError(msg)

        entries: list[ManifestIndexEntry] = []
        seen: set[str] = set()
        for lineno, raw_line in enumerate(
            self._index.read_text(encoding="utf-8").splitlines(), start=1
        ):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            match = _INDEX_LINE_RE.match(line)
            if match is None:
                msg = f"{MANIFESTS_INDEX_NAME} 第 {lineno} 行格式非法（期望 '<sha256>  <相对路径>'）：{line!r}"
                raise ManifestSchemaError(msg)
            digest, relative = match.group(1).lower(), match.group(2).strip()
            if not relative:
                msg = f"{MANIFESTS_INDEX_NAME} 第 {lineno} 行缺少路径"
                raise ManifestSchemaError(msg)
            # 路径穿越防护：清单里的相对路径不得逃出仓库根
            if relative.startswith("/") or ".." in Path(relative).parts:
                msg = f"{MANIFESTS_INDEX_NAME} 第 {lineno} 行路径越界（禁止绝对路径与 ..）：{relative!r}"
                raise ManifestSchemaError(msg)
            if relative in seen:
                msg = f"{MANIFESTS_INDEX_NAME} 重复登记同一路径：{relative!r}"
                raise ManifestSchemaError(msg)
            seen.add(relative)
            entries.append(ManifestIndexEntry(sha256=digest, relative_path=relative))

        if not entries:
            msg = f"{MANIFESTS_INDEX_NAME} 为空：至少须登记一个 Manifest（否则无固件可用）"
            raise ManifestSchemaError(msg)
        self._entries = tuple(entries)
        self._entries_stamp = stamp
        # 重新解析 = 内容可能变了 → 依赖它的映射必须一起作废。
        self._digests = None
        return self._entries

    def _digest_map(self) -> dict[str, str]:
        """``相对路径 → 期望 sha256``（惰性建，供登记判定与哈希查表复用）。

        ``load_all()`` 对每个 Manifest 都要判一次"是否登记"，线性 ``any(...)`` 扫描会让
        整仓加载退化成 O(N·M)；映射建一次即可。判定语义与逐条扫描完全一致。

        ⚠️ 必须**先** :meth:`load_index`：它带 ``(mtime, size)`` 守卫，会在清单被改写时
        重建内容并作废本映射。若这里直接读 ``self._digests``，守卫根本不会被触发，
        改写清单后仍返回旧哈希。
        """
        entries = self.load_index()
        if self._digests is None:
            self._digests = {entry.relative_path: entry.sha256 for entry in entries}
        return self._digests

    def find_problems(self) -> IndexProblems:
        """逐项体检，把问题分成"缺失"与"哈希不符"两类（见 :class:`IndexProblems`）。

        清单本身解析不出来时**原样抛出** :class:`ManifestSchemaError`，绝不吞成
        "无问题"：吞掉就等于告诉 :meth:`FirmwareRepository.heal_index`"没事"，
        自愈直接返回，紧接着 :meth:`verify_all` 又对整仓报 ``FW_MISSING`` ——
        自愈恰好拒绝工作（P2：索引写一半损坏 → 整仓拒载）。损坏 ≠ 固件被删，
        必须由 ``heal_index`` 看见并按磁盘现状重建。
        """
        entries = self.load_index()

        missing: list[str] = []
        mismatched: list[str] = []
        for entry in entries:
            target = self._root / entry.relative_path
            if not target.is_file():
                missing.append(entry.relative_path)
                continue
            if sha256_file(target) != entry.sha256:
                mismatched.append(entry.relative_path)
        return IndexProblems(missing=tuple(missing), mismatched=tuple(mismatched))

    def prune_missing(self) -> tuple[str, ...]:
        """把"登记过但磁盘上已不存在"的条目从清单里剔除并**重写清单**。

        只删条目、**不新增**条目：磁盘上多出来的 ``manifest.yaml`` 仍然算"未登记"，
        必须由用户显式刷新索引（``refresh_index`` / 界面上的「上传固件」）——
        否则就变成"往目录里塞一个 YAML 就能刷任意内容"，而 §10.2 防的正是这个。

        返回被剔除的相对路径。清单里一项都不剩时**删掉清单文件**：
        让上层报"仓库里没有固件"（用户能懂），而不是"清单为空"（听起来像文件坏了）。
        """
        try:
            entries = self.load_index()
        except ManifestSchemaError:
            return ()

        kept = [entry for entry in entries if (self._root / entry.relative_path).is_file()]
        if len(kept) == len(entries):
            return ()
        # 判定集合**提到循环外**建一次：写在推导式里会让每条 entry 都重建一个集合（O(N²)）。
        kept_paths = {entry.relative_path for entry in kept}
        removed = tuple(
            entry.relative_path for entry in entries if entry.relative_path not in kept_paths
        )
        if not kept:
            self._index.unlink(missing_ok=True)
            self._invalidate()
            return removed
        text = "\n".join(f"{entry.sha256}  {entry.relative_path}" for entry in kept) + "\n"
        # 清单自身也按 LF 落盘（它与 manifest 的字节一起跨平台流转），且必须原子写：
        # 普通 write_text 写一半损坏 → 下次 load_index() 解析失败 → 整仓拒绝加载。
        atomic_write_text(self._index, text)
        self._invalidate()
        return removed

    def rebuild_index(self) -> tuple[str, ...]:
        """按磁盘现状重建清单文件（清单损坏到解析不出时的唯一出路）。

        与 :meth:`prune_missing` 的区别：这里**不参照任何旧登记** —— 损坏的清单
        没有可信基线，只能重新 rglob 全部 manifest 并算哈希。调用方
        (:meth:`FirmwareRepository.heal_index`) 已经确认清单**存在但解析不出**；
        清单**根本不存在**时不走这里（那属于"还没建索引"，自动生成会让未登记的
        manifest 悄悄过关，§10.2 不允许）。

        返回被剔除的条目 —— 没有可信旧登记可对照，恒为 ``()``；保留这个返回形状
        只为与 :meth:`prune_missing` 同形，供 ``heal_index`` 直接回传。

        仓库里一个 manifest 都没有时删掉清单文件：与 ``refresh_index`` 的
        "仓库空了就别留着空清单"口径一致，让上层报"仓库里没有固件"。
        """
        text = self.build_index(self._root)
        if not text.strip():
            self._index.unlink(missing_ok=True)
            self._invalidate()
            return ()
        atomic_write_text(self._index, text)
        self._invalidate()
        return ()

    def verify_all(self) -> AdapterResult:
        """校验清单内每一项：文件存在 + 哈希一致。任一项不符即 ``FW_SHA256_MISMATCH``。"""
        try:
            entries = self.load_index()
        except ManifestSchemaError as exc:
            return AdapterResult.blocked(ErrorCode.FW_MISSING, str(exc))

        problems: list[str] = []
        for entry in entries:
            target = self._root / entry.relative_path
            if not target.is_file():
                problems.append(f"缺失 {entry.relative_path}")
                continue
            actual = sha256_file(target)
            if actual != entry.sha256:
                problems.append(
                    f"哈希不符 {entry.relative_path}（清单 {entry.sha256[:12]}… 实际 {actual[:12]}…）"
                )

        if problems:
            detail = "; ".join(problems[:10])
            more = f"（共 {len(problems)} 项）" if len(problems) > 10 else ""
            return AdapterResult.blocked(
                ErrorCode.FW_SHA256_MISMATCH,
                f"仓库完整性校验失败：{detail}{more}",
            )
        return AdapterResult.ok(message=f"仓库完整性校验通过（{len(entries)} 项）")

    def is_registered(self, manifest_path: Path) -> bool:
        """该 Manifest 是否已在清单中登记（未登记 → 拒绝加载，§10.2）。"""
        try:
            digests = self._digest_map()
        except ManifestSchemaError:
            return False
        return self._relative(manifest_path) in digests

    def expected_sha256(self, manifest_path: Path) -> str | None:
        try:
            digests = self._digest_map()
        except ManifestSchemaError:
            return None
        return digests.get(self._relative(manifest_path))

    def content_hash(self) -> str:
        """清单文件整体哈希 → ``plan.firmware_repo_hash``（§11.2 必填）。"""
        if not self._index.is_file():
            msg = f"无法计算仓库哈希：清单不存在 {self._index}"
            raise ManifestSchemaError(msg)
        return sha256_file(self._index)

    def _relative(self, path: Path) -> str:
        try:
            return Path(path).resolve().relative_to(self._root.resolve()).as_posix()
        except ValueError:
            # 不在仓库内：回退为原始相对形态，交由调用方按"未登记"处理
            return Path(path).as_posix()

    @staticmethod
    def build_index(repo_root: Path) -> str:
        """扫描仓库生成清单文本（发布固件包时执行；产物须随仓库一起签入）。"""
        root = Path(repo_root)
        lines: list[str] = []
        for manifest in sorted(root.rglob(MANIFEST_FILE_NAME)):
            relative = manifest.resolve().relative_to(root.resolve()).as_posix()
            lines.append(f"{sha256_file(manifest)}  {relative}")
        return "\n".join(lines) + ("\n" if lines else "")
