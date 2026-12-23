# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置 —— Windows 输出 ``FirmwareManager.exe``（PRD §26）。

**单文件还是单目录**：这里选**单目录**（``onedir``）。单文件（``onefile``）每次启动
都要把全部依赖解包到临时目录，而 PySide6 体积大，首启会明显卡顿；更重要的是
杀毒软件常对"自解压到 temp 再执行"的行为报警，运维现场会以为是病毒。
单目录的代价是要把整个文件夹一起分发 —— 用压缩包交付即可。

**为什么要显式收集 PySide6**：PyInstaller 的钩子能识别大部分 Qt 模块，但
``pydantic`` / ``paramiko`` 的密码学后端与 Qt 的插件（platforms / styles）常被漏掉，
漏掉的表现是"打包成功但运行时报找不到插件"。故这里显式声明。

构建：``pyinstaller packaging/FirmwareManager.spec``（在项目根目录执行）。

**产物名带版本**：输出为 ``dist/FirmwareManager_v<版本>/FirmwareManager_v<版本>.exe``
（当前 ``0.1.0`` → ``FirmwareManager_v0.1.0.exe``）。版本号取
``firmware_manager/__init__.py`` 的 ``__version__`` —— 与界面「关于」、``plan.yaml``
的 ``generator`` 字段同源，**不在这里另写一份**（另写必然漂移）。
现场多版本并存时，文件名就是"我手上这个是哪一版"的唯一可靠答案；
要让交付物改名，升版本号即可，不要手改本文件。

**Linux 主控**：同一份 spec 也能构建（在同一台 Linux 上跑 PyInstaller，产出 ELF
可执行程序，不能用 Windows 交叉编译），但**通常没必要** —— Linux 运维机上直接
``pip install -e ".[gui]"`` 用 ``fwmanager-gui`` 更省事，也更好升级。
若确要打包，注意目标机的 Qt 运行库（``libxcb-cursor0`` / ``libgl1`` 等）仍需存在；
桌面启动器见同目录的 ``fwmanager-gui.desktop``。
"""

import re
from pathlib import Path

# spec 文件在 packaging/ 下，项目根在上一级 —— 用 __file__ 定位而不是 cwd，
# 否则从别处调用 pyinstaller 会把路径解析到错误位置。
ROOT = Path(SPECPATH).parent  # noqa: F821 - SPECPATH 由 PyInstaller 注入

block_cipher = None

#: 版本号的**唯一真源**：``firmware_manager/__init__.py`` 的 ``__version__``。
#:
#: 为什么不用 ``import firmware_manager``：spec 是 PyInstaller 的构建脚本，执行时
#: ``sys.path`` 未必包含项目根；在 Analysis 之前导入包，还可能把半初始化的模块状态
#: 带进构建过程。这里只做一次正则取值，最稳，也不给构建机增加任何依赖。
_VERSION_SOURCE = ROOT / "firmware_manager" / "__init__.py"
_VERSION_RE = re.compile(r"""^__version__\s*=\s*["']([^"']+)["']""", re.MULTILINE)


def _read_version() -> str:
    """取 ``__version__``；取不到就让构建**硬失败**（版本标错比不标更糟）。"""
    try:
        text = _VERSION_SOURCE.read_text(encoding="utf-8")
    except OSError as exc:  # 源文件被挪走 / 权限不足：说清是哪个文件
        raise RuntimeError(f"读不到版本号源文件 {_VERSION_SOURCE}：{exc}") from exc
    match = _VERSION_RE.search(text)
    if match is None:
        raise RuntimeError(f'{_VERSION_SOURCE} 里找不到 __version__ = "x.y.z"')
    return match.group(1)


def _file_safe(version: str) -> str:
    """版本号进文件名前换掉非法字符（兼容 ``1.0.0+local`` 这类 PEP 440 后缀）。"""
    return re.sub(r"[^0-9A-Za-z._-]", "-", version)


APP_VERSION = _read_version()
#: 产物名带版本：多个版本并存在同一台机器上时，文件名是不会看错的身份。
APP_NAME = f"FirmwareManager_v{_file_safe(APP_VERSION)}"

# §24 的数据文件：**配置模板 + 文档 + 示例固件仓库**随包分发。
#
# ⚠️ 2026-09-30 修：这里原本是 ``datas = []``（注释却写着"随包分发"）——
#    打包后 `config/products.yaml`、`config/settings.yaml`、`快速上手_GUI.md` 全都不在包里，
#    表现是：界面上「选择产品型号」下拉为空、点「快速上手」弹"找不到文档"。
#    交付物缺零件等于没交付，所以这里改成按文件**显式收集**，并由
#    ``tests/test_packaging.py`` 钉住"这几样必须在"。
#
# 关于固件：``firmware/`` 是**示例仓库**（随 git 一起走的那份），随包是为了
# "装完打开就能看懂仓库长什么样"；现场真实固件仍是部署方自己放进自己的仓库目录，
# 工具不替任何人造固件。
datas = []


def _ship(relative: str, dest_dir: str) -> None:
    """把一个文件写进 ``datas``；**不存在就跳过**（构建机上不该有硬失败）。"""
    path = ROOT / relative
    if path.is_file():
        datas.append((str(path), dest_dir))


#: 客户版**不随包**的配置：产品型号配置表与全局厂商脱敏表。
#:
#: 这两份是**厂家侧**数据（型号 / 真实 vendor / pci_ids / 刷写命令模板 / 脱敏定义）。
#: 客户读到脱敏表就等于知道"哪个厂商被藏起来了"，脱敏立即失效；读到产品表则能看到
#: 停用型号、真实厂商名与命令模板。出厂值改为**编译进产物的载荷**
#: （``firmware_manager/_embedded_config.py``，由 ``packaging/embed_config.py``
#: 从这两份 YAML 生成），运行期由 catalog / vendor_mask 按「明文 → .enc → 内置」
#: 三级读取 —— 开发机照旧手改这两份明文（仓库里一直在，明文存在即赢），
#: 所以这里的取舍**只影响交付物**。
#:
#: ⚠️ 别把它们加回来：``tests/test_packaging.py`` 钉住"不在包里"。
#: 加回来 = 客户版封存直接失效，而且是那种"构建成功、现场才被发现"的失效。
SEALED_CONFIG_FILES = ("products.yaml", "vendor_mask.yaml")

# 构建前门禁：**封存的出厂表必须与载荷同步**。
#
# 上面解除了随包，客户机就没有明文可比了 —— 出厂表就是这个载荷，运行期按
# 「明文 → .enc → 内置」三级读，而前两级在客户机上都不存在。载荷一旦过期，
# 客户版的产品下拉 / 设备→产品反查 / CLI 覆盖面全按旧表走，且**没有任何报错**。
# 2026-10-30 现场：products.yaml 里 enabled: false 的三个型号在交付版里照常出现。
#
# 为什么用子进程而不是 import：生成器自带的 --check 就是这同一个判据，直接调它
# 才不会漂开；而 import firmware_manager 正是上面「Analysis 之前不导入包」那条
# 注释要避免的事。
# 为什么加 Analysis 守卫：该名字由 PyInstaller 注入，只为**真·构建**放行；测试里的
# spec 演练（tests/test_packaging.py::_spec_namespace）刻意不注入它，避免单测去跑
# 子进程。
if "Analysis" in globals():  # noqa: F821 - 该名字由 PyInstaller 注入
    import subprocess as _subprocess
    import sys as _sys

    _embed_check = _subprocess.run(
        [_sys.executable, str(ROOT / "packaging" / "embed_config.py"), "--check"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if _embed_check.returncode != 0:
        raise SystemExit((_embed_check.stdout + _embed_check.stderr).strip())

# 其余配置模板照旧随包（不含 ``*.bak`` —— 备份是本机产物，不该进包）
for _yaml in sorted((ROOT / "config").glob("*.yaml")):
    if _yaml.name in SEALED_CONFIG_FILES:
        continue
    _ship(f"config/{_yaml.name}", "config")

# 文档：交付物就是**图形界面**，故只随包 GUI 相关的两份 ——
#   界面「快速上手」按钮按 ``<包根>/快速上手_GUI.html`` 找它
#   （``gui/main.py::_open_doc``）；《GUI 用户手册》逐页签 / 逐对话框 / 逐参数
#   讲清界面用法，放在 ``docs/`` 下。
#   为什么要 HTML：现场机器不一定装了 Markdown 阅读器，``.md`` 双击可能被丢进
#   记事本（满屏 ``#`` 与 ``|``）。``.md`` 是**源文件**（用
#   ``python docs/_build_quickstart.py`` 生成 HTML），所以 GUI 那份 md + html 都随包 ——
#   想改文字的人拿到的仍是可编辑的源，不是只能看的渲染结果。
#   CLI 指南（``快速上手_CLI.*``）与通用《用户手册》**刻意不随包**（2026-10-30
#   用户口径）：交付物只有界面，现场不接命令行，随包只会让人以为还有命令行用法；
#   ``tests/test_packaging.py`` 的负向断言钉住这一点。
_ship("快速上手_GUI.html", ".")
_ship("快速上手_GUI.md", ".")
_ship("docs/GUI用户手册.html", "docs")

# 应用图标：运行时由 ``gui/app_icon.py::app_icon`` 从 ``<包根>/gui/resources/app.ico`` 读取
# （标题栏 / 任务栏 / 对话框），同时它也是下面 ``EXE(icon=...)`` 的 exe 文件图标。
# 图标本身由 ``packaging/make_icon.py`` 生成并入库，改样式重跑那个脚本即可。
_ship("gui/resources/app.ico", "gui/resources")

#: 交付目录**第一层**必须能直接看到的说明书（不能藏在 ``_internal/`` 里）。
#:
#: PyInstaller 6 会把 ``datas`` 统一收进 ``_internal/``（contents_directory），
#: 交付目录的第一层就只剩 exe 与 ``_internal``。配置 / 示例固件放在那里没问题
#: （程序自己会去那里找），但 README / CHANGELOG / 发行说明是**给人看的** —— 收进去等于没交付。
#: 故这几份在 COLLECT 之后额外复制一份到 exe 同级（见 spec 末尾）。
TOP_LEVEL_DOCS = ("README.md", "CHANGELOG.md", "发行说明.md")

# 示例固件仓库（含索引与示例包，不含运行时产物 ``workspace/``）
_firmware_root = ROOT / "firmware"
for _file in sorted(_firmware_root.rglob("*")):
    if _file.is_file() and "workspace" not in _file.parts:
        _rel = _file.relative_to(_firmware_root)
        _parent = _rel.parent.as_posix()
        _ship(
            f"firmware/{_rel.as_posix()}",
            "firmware" if _parent == "." else f"firmware/{_parent}",
        )

# pyghmi 的 OEM 插件扫描器在 **import 期**就列自己所在的目录：
#   pyghmi/ipmi/oem/lookup.py::load_plugins() -> os.listdir(dirname(realpath(__file__)))
# 而 pyghmi/ipmi/command.py:29 在模块顶层就 import 它 —— 冻结产物里只要这个目录不在
# 磁盘上，`from pyghmi.ipmi.command import Command` 就整体失败（WinError 3），主控的
# 带外冷启动通道被判死（2026-10-28 现场 JOB-20261028T023537-GERRY-PC-001）。
# Nuitka 把纯 Python 模块编进 exe、PyInstaller 装进 PYZ，磁盘上都没有这个包目录，
# 但 `__file__` 仍指向 <exe 所在目录>/pyghmi/ipmi/oem/lookup.py，所以**必须**把这个
# 目录作为数据随包，让它在磁盘上真实存在。
#
# 只随包一个占位文件、**不随包 pyghmi 的插件源码**：插件源码一旦落到磁盘上，就可能被
# 导入器选中而盖过编进 exe 的那一份，形成"exe 里是 vX、磁盘上是 vY"的混合包。本工具
# 只发 raw_command 的 power cycle / status，不依赖任何 OEM 插件（退化成 generic
# handler 完全够用）；目录里的非目录条目会被 load_plugins 直接跳过。
_ship("packaging/pyghmi_oem_dir_placeholder.txt", "pyghmi/ipmi/oem")

hiddenimports = [
    # Adapter 按名称动态加载（registry），静态分析看不到。
    # ⚠️ 漏掉任一已实现 Adapter 的后果是"打包成功、运行到该厂商才报未注册"——
    #    linkdata 就曾经漏在这里。新增 Adapter 时必须同步补这一行。
    "firmware_manager.adapters.broadcom.raid",
    "firmware_manager.adapters.broadcom.hba",
    "firmware_manager.adapters.linkdata.raid",
    "firmware_manager.adapters.linkdata.hba",
    "firmware_manager.adapters.linkdata.switch",
    "firmware_manager.adapters.sxe.nic",
    "firmware_manager.adapters.sxe.nic2",
    "firmware_manager.adapters.sugon.ib",
    "firmware_manager.adapters.mock",
    # 命令驱动的厂商 Adapter 基类（sxe / sugon 共同继承；静态分析看不到）
    "firmware_manager.adapters.command_driven",
    # ``(tool, device_type) → Adapter`` 的解析表（动态加载链路）
    "firmware_manager.adapters.families",
    # 各 Adapter 共用的厂商输出解析（同属动态加载链路，静态分析同样看不到）
    "firmware_manager.adapters.parsing",
    # 主机级只读探测缓存（工具存在性 / 启动盘 BDF 全机只问一遍；延迟导入，静态分析看不到）
    "firmware_manager.adapters.host_probe",
    # 建连短路：批次开跑前的 TCP 端口探测（延迟导入，静态分析看不到）
    "firmware_manager.transport.reachability",
    # 主机清单 Excel 通道（延迟导入，静态分析看不到；缺了会现"需要 openpyxl"）
    "openpyxl",
    "openpyxl.styles",
    "openpyxl.cell._writer",
    # 主控带外断电冷启动的默认传输（延迟导入，静态分析看不到；缺了会在"断电冷启动"
    # 那一步才报 ImportError: pyghmi）。OEM 子包由 pyghmi 自己的 oem/lookup.py
    # 逐个 import，随 pyghmi.ipmi.command 一起被分析到，不必单独列。
    "pyghmi",
    "pyghmi.ipmi.command",
    # Paramiko 的加密后端与传输实现按需导入
    "paramiko.ed25519key",
    "paramiko.transport",
    "cryptography",
    # SQLAlchemy 方言
    "sqlalchemy.dialects.sqlite",
]

a = Analysis(
    [str(ROOT / "gui" / "main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # 明确不引入的东西（§25）：砍掉体积也避免误打包
        "tkinter",
        "matplotlib",
        "numpy",
        "pandas",
        # 开发期类型检查器（与 packaging/build_nuitka.py 的 EXCLUDED_PACKAGES 同源，
        # tests/test_packaging.py 对账）；pydantic / sqlalchemy 的 mypy 插件会 import 它。
        "mypy",
        "mypy_extensions",
        "librt",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# exe 文件图标（资源管理器里看到的那个）。文件缺失时传 None，让构建继续
# （图标由 make_icon.py 生成，正常都在；构建机上不该因缺图标硬失败）。
_icon_path = ROOT / "gui" / "resources" / "app.ico"
exe_icon = str(_icon_path) if _icon_path.is_file() else None

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,  # 带版本：FirmwareManager_v<版本>.exe
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # UPX 压缩会被多数杀软误报，现场部署优先选"不报警"
    console=False,  # GUI 程序不弹控制台窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=exe_icon,  # Windows exe 文件图标（与运行时窗口图标同一份来源）
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    # 目录名与 exe 名保持一致：拿到 ``dist/FirmwareManager_v0.1.0`` 就知道是哪个版本，
    # 不会出现「目录是一个版本、里面的 exe 是另一个版本」的错觉。
    name=APP_NAME,
)

# README / CHANGELOG 放到交付目录**第一层**（与 exe 同级）。
#
# 为什么不在 ``datas`` 里拼路径：PyInstaller 6 会把所有 datas 收进
# ``_internal/``，没有“绕过 contents_directory 直接落到顶层”的开关 ——
# 只能在 COLLECT 生成目录后自己拷。
#
# ``DISTPATH`` 由 PyInstaller 注入；最外层的 ``globals()`` 判断是为了让
# ``tests/test_packaging.py`` 的 spec 演练（不装 PyInstaller）能安全跳过。
if "DISTPATH" in globals():
    import shutil as _shutil

    for _doc in TOP_LEVEL_DOCS:
        _source = ROOT / _doc
        if _source.is_file():
            _shutil.copy2(_source, Path(DISTPATH) / APP_NAME / _doc)
