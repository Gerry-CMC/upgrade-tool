"""生成 / 刷新固件仓库的完整性清单 ``MANIFESTS.sha256``（PRD §10.2 强化 ②）。

用法（在 ``FirmwareManager/`` 目录下执行）：

```bash
python scripts/build_manifest_index.py                 # 默认扫 ./firmware
python scripts/build_manifest_index.py path/to/fwrepo  # 指定仓库根
```

**什么时候必须跑**：

* 新增 / 修改 / 删除任何一个 ``manifest.yaml`` 之后；
* 从制品库取回真实固件替换占位镜像之后（``manifest.yaml`` 里的
  ``firmware.sha256`` / ``rollback.sha256`` 也要同步改）。

未登记或哈希不符的 Manifest 会被仓库**拒绝加载**（防"塞一个 YAML 就能刷任意内容"），
所以"改完忘跑"的症状是整仓加载失败，而不是静默用旧值。

脚本写完清单后会顺带做一次 ``FirmwareRepository.integrity_check()``：
校验每个 Manifest 的 Schema 与其声明的固件文件哈希，把问题一次打印出来。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from firmware_manager.config import Settings  # noqa: E402
from firmware_manager.firmware_repo.manifest_index import (  # noqa: E402
    MANIFESTS_INDEX_NAME,
    ManifestIndexValidator,
)
from firmware_manager.firmware_repo.repository import FirmwareRepository  # noqa: E402


def _ascii_safe(text: object) -> str:
    """把任意文本转成 cp1252 控制台也能打印的 ASCII（非 ASCII 字符转义）。

    Windows CI runner 默认控制台编码是 cp1252，`print("中文")` 会抛
    UnicodeEncodeError 让整个门禁步骤假失败。索引脚本的输出是给日志看的，
    用反斜杠转义换取"任何 locale 下都不崩"比显示本地化文案更重要。
    """
    return str(text).encode("ascii", "backslashreplace").decode("ascii")


def build(repo_root: Path) -> int:
    repo_root = repo_root.resolve()
    if not repo_root.is_dir():
        # 固件仓库可合法为空（示例固件有意不入库，现场自建仓库）：
        # 没有仓库就没有 manifest 要登记，返回 0 不阻塞 CI。
        print(_ascii_safe(f"Firmware repo directory not found (noop): {repo_root}"))
        return 0

    validator = ManifestIndexValidator(repo_root)
    text = validator.build_index(repo_root)
    if not text.strip():
        print(_ascii_safe(f"No manifest.yaml in firmware repo (noop): {repo_root}"))
        return 0

    index_path = repo_root / MANIFESTS_INDEX_NAME
    # ``newline=""``：清单按 LF 落盘，跨平台字节一致（见仓库根的 .gitattributes）
    index_path.write_text(text, encoding="utf-8", newline="")
    print(_ascii_safe(f"Wrote {index_path} ({len(text.splitlines())} entries)"))
    for line in text.splitlines():
        print(_ascii_safe(line))

    repository = FirmwareRepository(repo_root, settings=Settings())
    checked = repository.integrity_check()
    status = "PASS" if checked.is_success else "FAIL"
    print(_ascii_safe(f"\nIntegrity check: {status} - {checked.message}"))
    return 0 if checked.is_success else 3


def main(argv: list[str]) -> int:
    target = Path(argv[1]) if len(argv) > 1 else Path("firmware")
    return build(target)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
