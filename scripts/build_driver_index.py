"""生成 / 刷新驱动仓库的完整性清单 ``DRIVERS.sha256``。

用法（在 ``FirmwareManager/`` 目录下执行）：

```bash
python scripts/build_driver_index.py                 # 默认扫 ./drivers
python scripts/build_driver_index.py D:/drivers      # 指定仓库根
```

**什么时候必须跑**：新增 / 修改 / 删除任何一个 ``drivers/<vendor>/<module>/<os_key>/<version>/``
目录之后。未登记或哈希不符的清单会被仓库拒绝加载（:class:`DriverRepositoryError`），
所以"改完忘跑"的症状是整仓加载失败，而不是静默用旧值。

脚本写完清单后顺带体检一次（:meth:`DriverRepository.verify`），把问题一次打印出来。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from firmware_manager.drivers.repository import (  # noqa: E402
    DRIVERS_INDEX_NAME,
    DriverRepository,
    DriverRepositoryError,
    write_driver_index,
)


def _ascii_safe(text: object) -> str:
    """把任意文本转成 cp1252 控制台也能打印的 ASCII（与 build_manifest_index.py 同口径）。"""
    return str(text).encode("ascii", "backslashreplace").decode("ascii")


def build(repo_root: Path) -> int:
    repo_root = repo_root.resolve()
    if not repo_root.is_dir():
        print(_ascii_safe(f"Driver repo directory not found (noop): {repo_root}"))
        return 0
    try:
        count = write_driver_index(repo_root)
    except DriverRepositoryError as exc:
        print(_ascii_safe(f"FAILED: {exc}"))
        return 3
    if count == 0:
        print(_ascii_safe(f"No driver.yaml in driver repo (noop): {repo_root}"))
        return 0

    print(_ascii_safe(f"Wrote {repo_root / DRIVERS_INDEX_NAME} ({count} entries)"))
    problems = DriverRepository(repo_root).verify()
    for problem in problems:
        print(_ascii_safe(f"PROBLEM: {problem}"))
    print(_ascii_safe("Verify: " + ("PASS" if not problems else "FAIL")))
    return 0 if not problems else 3


def main(argv: list[str]) -> int:
    target = Path(argv[1]) if len(argv) > 1 else Path("drivers")
    return build(target)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
