"""``FirmwareRepository`` —— 仓库加载（含清单校验）与固件定位（PRD §10.1 / §18）。"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

import yaml
from pydantic import ValidationError

from ..config import Settings
from ..constants import MANIFEST_FILE_NAME, MANIFESTS_INDEX_NAME, ErrorCode
from ..core.models.adapter_result import AdapterResult
from ..core.models.manifest import FirmwareManifest
from ..errors import ManifestSchemaError
from ..hashing import sha256_file
from .manifest_index import ManifestIndexValidator

__all__ = ["FirmwareRepository"]


class FirmwareRepository:
    """固件仓库：`<root>/<vendor>/<model>/<version>/manifest.yaml` + 同级固件二进制。"""

    def __init__(
        self,
        root: Path,
        *,
        settings: Settings,
        verify_index: bool = True,
        auto_heal: bool = True,
    ) -> None:
        """``auto_heal``：登记过但**已被删除**的 Manifest 自动从清单里剔除（V1.5）。

        现场最常见的"仓库损坏"其实是**用户删固件**：删掉一个旧版本目录后，
        ``MANIFESTS.sha256`` 里还留着那一行，于是整仓固件被拒绝加载 ——
        而用户只是想清掉不再用的包。所以缺文件的场合自动同步清单。
        哈希不符 / 未登记仍然 fail-closed（那是篡改，不是删除）。
        """
        self._root = Path(root)
        self._settings = settings
        self._verify_index = verify_index
        self._auto_heal = auto_heal
        self._validator = ManifestIndexValidator(self._root)
        self._cache: tuple[FirmwareManifest, ...] | None = None
        #: 缓存**成立的那一刻**清单文件的 ``(mtime_ns, size)``（见 :meth:`_index_stamp`）。
        self._cache_stamp: tuple[int, int] | None = None
        #: ``source_path → manifest`` 索引（见 :meth:`source_index`），守卫同上。
        self._source_index: dict[str, FirmwareManifest] | None = None
        self._source_index_stamp: tuple[int, int] | None = None
        self._healed: tuple[str, ...] = ()

    @property
    def root(self) -> Path:
        return self._root

    @property
    def validator(self) -> ManifestIndexValidator:
        return self._validator

    @property
    def healed_entries(self) -> tuple[str, ...]:
        """本次加载**自动剔除**的清单条目（固件目录已被删掉的那几项）。"""
        return self._healed

    def heal_index(self) -> tuple[str, ...]:
        """手动触发一次"删固件后同步清单"，返回被剔除的条目。

        :meth:`load_all` 与 :meth:`integrity_check` 会自己调它；界面启动时的
        自动同步与「体检」也调它，好把"顺手清掉了 N 个失效登记"记进日志。

        两种"仓库损坏"在这里分开处理：

        * **清单存在但解析不出**（写一半崩溃 / 断电留下的半截文件）→ 按磁盘现状
          重建。不重建的话 :meth:`ManifestIndexValidator.verify_all` 会对整仓报
          ``FW_MISSING``，自愈恰好拒绝工作（P2：索引损坏 → 整仓拒载）。
        * **清单根本不存在** → 什么都不做。那属于"还没建索引"，自动生成会让
          未登记的 manifest 悄悄过关（§10.2 不允许悄悄放行）。
        """
        try:
            problems = self._validator.find_problems()
        except ManifestSchemaError:
            # 清单**存在但解析不出**（写一半崩溃 / 断电留下的半截文件）：
            # 没有任何可信基线可对照，只能按磁盘现状重建；不重建的话
            # ``verify_all`` 会对整仓报 FW_MISSING，自愈恰好拒绝工作（P2）。
            # 清单**根本不存在**时不重建：那属于"还没建索引"，自动生成会让
            # 未登记的 manifest 悄悄过关（§10.2 不允许悄悄放行）。
            if not self._validator.exists:
                return ()
            self._healed = self._validator.rebuild_index()
            return self._healed
        # 只自愈"文件没了"；哈希不符仍然报错（§10.2 fail-closed）。
        if not problems.missing or problems.mismatched:
            return ()
        self._healed = self._validator.prune_missing()
        return self._healed

    def _index_stamp(self) -> tuple[int, int] | None:
        """清单文件的 ``(mtime_ns, size)``；不存在或读不到返回 ``None``。

        与 :meth:`ManifestIndexValidator._index_stamp` 同一手法，但守的是**另一层缓存**：
        ``ManifestIndexValidator`` 缓存的是清单解析结果，本类缓存的是整仓 Manifest 元组。
        """
        try:
            info = self._validator.index_path.stat()
        except OSError:
            return None
        return (info.st_mtime_ns, info.st_size)

    def invalidate(self) -> None:
        """丢弃 Manifest 缓存，让下次 :meth:`load_all` 重新扫盘（清单戳记一并作废）。"""
        self._cache = None
        self._cache_stamp = None
        self._source_index = None
        self._source_index_stamp = None

    def source_index(self) -> dict[str, FirmwareManifest]:
        """``{解析后的 source_path: manifest}``，供"按路径精确取某一版"的调用方共用。

        **为什么要有它**：界面第 2 步要为每个选中型号查一遍「这一版是哪份 manifest」，
        而 :func:`~firmware_manager.product_scope.manifest_of_product` 原先每次调用都
        遍历整仓并逐条 ``resolve()``（Windows 上一次 0.43 ms）。勾 24 个型号 = 24 遍
        全仓解析，实测卡 2.6 s（2026-10-29）。这里把索引与 :meth:`load_all` 一起缓存，
        守卫同样是清单戳记 —— 上传 / 删除固件会重写 ``MANIFESTS.sha256``，索引随之失效。

        同一路径重复出现时保留**先出现**的那份：与原先「顺序遍历、首个命中即返回」同义。
        """
        from ..product_scope import index_by_source

        stamp = self._index_stamp()
        if self._source_index is not None and stamp == self._source_index_stamp:
            return self._source_index
        index = index_by_source(self.load_all())
        self._source_index = index
        self._source_index_stamp = stamp
        return index

    def load_all(self) -> tuple[FirmwareManifest, ...]:
        """递归加载 ``manifest.yaml``。

        两道 fail-fast（§10.2 强化）：

        1. **Schema 校验**（pydantic）：不合法即 :class:`ManifestSchemaError`，禁止带病进入匹配；
        2. **仓库清单完整性**：未在 ``MANIFESTS.sha256`` 登记或哈希不符的 Manifest **拒绝加载**，
           防止"目录里塞一个 YAML 即可刷任意内容"。

        缓存以清单文件的 ``(mtime_ns, size)`` 为守卫（见 :meth:`_index_stamp`）：
        「上传固件」「删除固件」「改名厂商目录」「刷新索引」都会重写或删除
        ``MANIFESTS.sha256``，所以它就是"仓库内容变了"的可靠信号 —— 同一条
        :class:`FirmwareRepository` 实例被 :meth:`AppContext.firmware_repo_at`
        长期复用，没有守卫的话，界面会一直读着**上传之前**的清单。

        **V1.5 例外**：清单里登记过、但磁盘上已不存在的条目（= 固件被删）会在校验前
        自动剔除并重写清单，不再让"删掉一个旧版本"演变成"整仓刷不了"。
        """
        stamp = self._index_stamp()
        if self._cache is not None and stamp == self._cache_stamp:
            return self._cache
        if not self._root.is_dir():
            msg = f"固件仓库目录不存在：{self._root}（§10.1）"
            raise ManifestSchemaError(msg)

        if self._verify_index:
            # 先整体校验清单：任何不符都在加载前 fail-fast，不逐个"边读边猜"
            had_index = self._validator.exists
            checked = self._validator.verify_all()
            if not checked.is_success and self._auto_heal:
                self.heal_index()
                if self._validator.exists:
                    checked = self._validator.verify_all()
                elif had_index:
                    # 清单是**被自愈删掉的**（固件全被删光）→ 没有可校验的东西，
                    # 交给下面的"未找到任何 manifest.yaml"给出人话报错。
                    checked = AdapterResult.ok(message="清单已随固件删除同步重建")
                # 原本就没有清单的仓库：保持原样的失败（§10.2 不允许悄悄放行）
            if not checked.is_success:
                raise ManifestSchemaError(checked.message)

        repo_hash: str | None = None
        if self._verify_index and self._validator.exists:
            # 清单可能刚被自愈删掉（固件全被删除）—— 那时没有哈希可算，
            # 交给下面的"未找到任何 manifest.yaml"给出人话报错。
            repo_hash = self._validator.content_hash()

        manifests: list[FirmwareManifest] = []
        seen_ids: dict[str, Path] = {}
        for path in sorted(self._root.rglob(MANIFEST_FILE_NAME)):
            if self._verify_index and not self._validator.is_registered(path):
                msg = (
                    f"Manifest 未在 {MANIFESTS_INDEX_NAME} 登记，拒绝加载："
                    f"{path}（§10.2 防'塞一个 YAML 即可刷任意内容'）"
                )
                raise ManifestSchemaError(msg)
            manifest = self._load_one(path, repo_hash=repo_hash)
            if manifest.id in seen_ids:
                msg = f"Manifest id 重复：{manifest.id}（{seen_ids[manifest.id]} 与 {path}）"
                raise ManifestSchemaError(msg)
            seen_ids[manifest.id] = path
            manifests.append(manifest)

        if not manifests:
            msg = f"固件仓库中未找到任何 {MANIFEST_FILE_NAME}：{self._root}"
            raise ManifestSchemaError(msg)

        # 戳记必须在**读完之后**取：加载途中的 :meth:`heal_index` 会重写清单，
        # 提前取到的旧戳会让下一次 load_all 误判"没变过"而跳过刚写好的自愈结果。
        self._cache = tuple(manifests)
        self._cache_stamp = self._index_stamp()
        return self._cache

    def _load_one(self, path: Path, *, repo_hash: str | None) -> FirmwareManifest:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            msg = f"Manifest YAML 解析失败：{path}：{exc}"
            raise ManifestSchemaError(msg) from exc
        if not isinstance(raw, dict):
            msg = f"Manifest 顶层必须是映射：{path}"
            raise ManifestSchemaError(msg)
        payload = dict(raw)
        payload.setdefault("source_path", str(path))
        if repo_hash is not None:
            payload.setdefault("repo_hash", repo_hash)
        try:
            return FirmwareManifest.model_validate(payload)
        except ValidationError as exc:
            msg = f"Manifest Schema 校验失败：{path}：{exc}"
            raise ManifestSchemaError(msg) from exc

    def repo_hash(self) -> str:
        """``MANIFESTS.sha256`` 内容哈希 → 写入 ``plan.firmware_repo_hash``（锁定仓库状态）。"""
        return self._validator.content_hash()

    def locate(self, manifest: FirmwareManifest) -> Path:
        """解析固件二进制绝对路径，并确保不越出仓库根（防路径穿越）。"""
        return self._resolve(manifest, manifest.firmware.file, what="firmware.file")

    def rollback_image(self, manifest: FirmwareManifest) -> Path | None:
        """``rollback.firmware_file`` 指向的兜底二进制（可能不存在 → 固件覆盖率降级）。"""
        name = manifest.rollback.firmware_file
        if not name:
            return None
        try:
            candidate = self._resolve(manifest, name, what="rollback.firmware_file")
        except ManifestSchemaError:
            return None
        return candidate if candidate.is_file() else None

    def tool_copy(self, manifest: FirmwareManifest) -> Path | None:
        """主控随包下发的厂商工具临时副本（§5：避免目标机预置版本过旧）。"""
        tool = manifest.upgrade.tool
        if not tool:
            return None
        base = self._manifest_dir(manifest)
        candidates = [base / "tools" / tool, base / tool, self._root / "tools" / tool]
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except OSError:  # pragma: no cover - 极端路径问题
                continue
            if not self._within_root(resolved):
                continue
            if resolved.is_file():
                return resolved
        return None

    def file_sha256(self, manifest: FirmwareManifest) -> str:
        """仓库内实际文件哈希，供 ``STALE_PLAN`` 第 ④ 项与 ``FW_SHA256_MISMATCH`` 比对。"""
        path = self.locate(manifest)
        if not path.is_file():
            msg = f"固件文件缺失：{path}（Manifest {manifest.id}）"
            raise ManifestSchemaError(msg)
        return sha256_file(path)

    def integrity_check(self) -> AdapterResult:
        """dry-run 也执行本检查（§21 dry-run 范围含"校验 Manifest 完整性"）。"""
        if not self._root.is_dir():
            return AdapterResult.blocked(ErrorCode.FW_MISSING, f"固件仓库目录不存在：{self._root}")
        # 与 load_all 一致：先把"已被删除的固件"从清单里同步掉再体检，
        # 否则体检永远红着，而用户只是删了一个旧版本包。
        if self._auto_heal:
            self.heal_index()
        checked = self._validator.verify_all()
        if not checked.is_success:
            return checked
        try:
            manifests = self.load_all()
        except ManifestSchemaError as exc:
            return AdapterResult.blocked(ErrorCode.FW_MISSING, str(exc))

        problems: list[str] = []
        for manifest in manifests:
            try:
                path = self.locate(manifest)
            except ManifestSchemaError as exc:
                problems.append(str(exc))
                continue
            if not path.is_file():
                problems.append(f"固件缺失 {manifest.id}: {manifest.firmware.file}")
                continue
            # 逐包校验固件哈希：清单校验只保证 manifest.yaml 自身未被篡改
            actual = sha256_file(path)
            if actual != manifest.firmware.sha256.lower():
                problems.append(f"固件哈希不符 {manifest.id}: {manifest.firmware.file}")
        if problems:
            return AdapterResult.blocked(
                ErrorCode.FW_SHA256_MISMATCH,
                f"仓库固件校验失败（{len(problems)} 项）：{'; '.join(problems[:10])}",
            )
        return AdapterResult.ok(message=f"仓库完整性校验通过（{len(manifests)} 个 Manifest）")

    # ---- 内部 ----
    def _manifest_dir(self, manifest: FirmwareManifest) -> Path:
        if manifest.source_path:
            return Path(manifest.source_path).parent
        return self._root

    def _resolve(self, manifest: FirmwareManifest, relative: str, *, what: str) -> Path:
        if not relative:
            msg = f"{manifest.id}: {what} 为空"
            raise ManifestSchemaError(msg)
        if PurePosixPath(relative).is_absolute() or ".." in PurePosixPath(relative).parts:
            msg = (
                f"{manifest.id}: {what} 含绝对路径或 ..，拒绝解析（§18 路径穿越防护）：{relative!r}"
            )
            raise ManifestSchemaError(msg)
        candidate = (self._manifest_dir(manifest) / relative).resolve()
        if not self._within_root(candidate):
            msg = f"{manifest.id}: {what} 越出仓库根，拒绝解析：{relative!r}"
            raise ManifestSchemaError(msg)
        return candidate

    def _within_root(self, path: Path) -> bool:
        try:
            path.relative_to(self._root.resolve())
        except ValueError:
            return False
        return True
