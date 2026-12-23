"""FirmwareManager 顶层包入口，支持 ``python -m firmware_manager`` 直接运行。"""

from __future__ import annotations

import sys

from .cli.main import main

if __name__ == "__main__":
    sys.exit(main())
