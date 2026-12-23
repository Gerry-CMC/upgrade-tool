"""Nuitka 打包 —— 产出**没有可反编译字节码**的 Windows 交付物（PRD §26）。

**为什么在 PyInstaller 之外还要这一份**：PyInstaller 的产物是把模块编译成字节码后
装进 PYZ 归档，用 pyinstxtractor 一解、再配反编译器就能还原大部分逻辑；而
PyInstaller 6 已经**移除**了字节码加密（spec 里的 `block_cipher` 传非空值会直接抛
`RemovedCipherFeatureError`），"给字节码加密"这条路在 PyInstaller 上已不存在。
Nuitka 走的是另一条路：把 Python 编译成 C、再编成机器码，产物里没有可反编译的
字节码归档 —— 这是在不改变运行行为的前提下能拿到的最高防护等级。

**与 FirmwareManager.spec 的关系**：**随包文件清单只有一份**。本脚本用 `ast` 执行
spec 的纯数据部分，把 `APP_NAME` / `APP_VERSION` / `datas` / `TOP_LEVEL_DOCS`
取出来用，**不抄第二遍** —— 抄一遍必然漂移：spec 加了文件而这里没加，交付物就少零件，
且这种缺失只在现场点某个按钮时才暴露（2026-09-30 的事故就是这么来的）。

**为什么仍然是单目录（--standalone）**：与 spec 同一理由 —— onefile 每次启动都要把
全部依赖解包到临时目录，PySide6 体积大，首启明显卡顿；更麻烦的是杀软常对"自解压到
temp 再执行"报警，运维现场会以为是病毒。

**产物布局（薄启动器分层）**：Nuitka 的 standalone 目录是**扁平**的 —— exe 必须与它的
DLL / `config/` / `firmware/` 同级：Windows 加载器只按「exe 所在目录 → System32 →
PATH」找 DLL（实测把 exe 单独上移一级，`qt6core.dll` / `pyside6.abi3.dll` 就找不到了），
而 `_project_roots()` 的第二个根也正好是 exe 所在目录。所以"把 exe 抬到内部文件之上"
在 Nuitka 里做不到，只能**反过来**做：整个扁平目录下沉进 `_app/`，顶层只留

    FirmwareManager_v<版本>.exe   薄启动器（原生 exe，不弹控制台；cd 进 _app/ 再拉起真程序）
    README.md / CHANGELOG.md      给人看的（spec 的 TOP_LEVEL_DOCS，同一份清单）
    workspace/                    客户的产物：DB / logs / reports / 回滚固件（顶层可见）
    _app/                         真正的程序（整层隐藏）：exe + DLL + config/ + firmware/

程序整体平移进 `_app/`，内部相对位置没变，`_project_roots()` 照样命中。**唯一的例外
是工作区**：`config/` 装的是随包配置模板，而每次重建都把整个 `_app/` 换掉 —— 客户的
DB、日志与回滚固件（不可再生）放进 `_app/config/workspace/` 等于放在“会被覆盖 + 客户
看不见”的位置。所以启动器显式传 `--workspace` 指向 `<交付目录>/workspace` 把它钉在
顶层（`.cmd` 兜底入口同样传）；不传时 `paths.default_workspace_root()` 的默认规则是
“与配置目录平级”，也绝不在 config 里。`_app/` 整棵打隐藏属性（客户不该翻这层），
但日志 / 报告仍可从 GUI 的「打开工作区目录」按钮直接打开 —— 属性不参与路径解析。

构建（在项目根目录，用仓库自带的 .venv）：`python packaging/build_nuitka.py`
产物：`dist_nuitka/FirmwareManager_v<版本>/`，用户启动 `FirmwareManager_v<版本>.exe`
"""

from __future__ import annotations

import argparse
import ast
import ctypes
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Final

from firmware_manager.paths import WORKSPACE_DIR_NAME

#: 本文件在 packaging/ 下，项目根在上一级 —— 用 __file__ 定位而不是 cwd，
#: 否则从别处调用会把路径解析到错误位置（与 spec 的 ROOT 同一理由）。
ROOT: Final[Path] = Path(__file__).resolve().parents[1]
SPEC: Final[Path] = ROOT / "packaging" / "FirmwareManager.spec"
ENTRY: Final[Path] = ROOT / "gui" / "main.py"

#: 生成内置配置载荷的脚本。packaging/ 不是可导入的包（没有 __init__.py），只能按
#: 路径加载 —— 与 spec 的加载方式同源。
EMBED_CONFIG: Final[Path] = ROOT / "packaging" / "embed_config.py"

#: 产物目录。与 PyInstaller 的 `dist/` **分开**：两条产线可并存、互不覆盖，
#: 也让"这个包是哪个打包器出的"从路径就能看出来。
OUTPUT_DIR: Final[Path] = ROOT / "dist_nuitka"

#: 交付目录里"给机器看的东西"全收进这一层；顶层只留启动器与给人看的文件。
#: 客户是照着资源管理器里的图标动手的 —— 少一个 DLL，程序就直接起不来。
APP_SUBDIR: Final[str] = "_app"

#: 整棵打上隐藏属性的子树（相对 `_app/`）。里面有 products.yaml 这类"工具要读、
#: 但不需要客户翻"的配置。**只影响资源管理器的默认显示**：隐藏属性不参与路径解析，
#: 程序读写、以及 GUI 里「打开工作区目录 / 打开报告目录」都完全不受影响。
HIDDEN_SUBTREE: Final[str] = "config"

_FILE_ATTRIBUTE_HIDDEN: Final[int] = 0x02
_INVALID_FILE_ATTRIBUTES: Final[int] = 0xFFFFFFFF

#: 启动器里的路径分隔符：取 `os.sep` 而不是写字面量，少一层转义。
_SEP: Final[str] = os.sep

#: 反斜杠（一个 / 两个字符）。C 字符串里的路径分隔符要写成两个反斜杠，用常量拼出来
#: 就不用在这份 Python 源码里堆转义，读的人也不必数反斜杠。
_BS: Final[str] = chr(92)
_BS2: Final[str] = _BS * 2

#: 启动器行尾必须是 CRLF —— cmd.exe 对 LF-only 的 .cmd 会整行当作命令读。
_CRLF: Final[str] = "\r\n"

#: 整个包一起带上。Adapter 靠 `register_adapter` 在**导入时**注册，静态分析看不到
#: 谁会被用到，所以不能逐个点名 —— 必须整包包含，否则表现是"打包成功、刷到那个厂商
#: 才报 adapter 未注册"（PyInstaller 侧曾漏在 linkdata，见 spec 的 hiddenimports）。
INCLUDED_PACKAGES: Final[tuple[str, ...]] = ("firmware_manager", "gui")

#: 延迟导入、静态分析看不到的**第三方**库。必须与 spec 的 hiddenimports 里的第三方
#: 条目一致 —— 两边漂开就会出现"一种打包方式能用、另一种缺包"，
#: `tests/test_packaging.py` 钉住这份一致性。
LAZY_MODULES: Final[tuple[str, ...]] = (
    "openpyxl",
    "openpyxl.styles",
    "openpyxl.cell._writer",
    "pyghmi",
    "pyghmi.ipmi.command",
    "paramiko.ed25519key",
    "paramiko.transport",
    "cryptography",
    "sqlalchemy.dialects.sqlite",
)

#: 明确不引入的东西（§25）：与 spec 的 excludes 保持一致。砍体积，也避免误打包
#: 大而无用的科学计算栈（它们与刷机毫无关系，却会让交付物体积翻倍）。
#: mypy 一家是**开发期类型检查器**：pydantic / sqlalchemy 自带 mypy 插件会 import 它，
#: Nuitka 顺着 import 图把 mypy + mypy_extensions + librt + mypyc 核心 pyd 一起编进
#: 交付物（2026-12-22 实测约 20MB）。运行期零 import（grep firmware_manager/ gui/ 0 行）。
EXCLUDED_PACKAGES: Final[tuple[str, ...]] = (
    "tkinter",
    "matplotlib",
    "numpy",
    "pandas",
    "mypy",
    "mypy_extensions",
    "librt",
)

#: 冻结产物里**必须真实存在**的第三方包目录（相对 Nuitka 产物根）。
#:
#: 为什么单列一份：冻结后纯 Python 模块只存在于 exe / PYZ 里，磁盘上没有包目录 ——
#: 而有些库会在 **import 期**列自己所在的目录。pyghmi 就是：
#: `pyghmi/ipmi/oem/lookup.py::load_plugins()` 会
#: `os.listdir(dirname(realpath(__file__)))`，而 `pyghmi/ipmi/command.py` 在顶层就 import
#: 它 —— 目录缺失会让整个 `import pyghmi.ipmi.command` 抛 WinError 3，现场表现成
#: "主控没有 ipmitool、pyghmi 也不可用"，带外冷启动在刷写前被硬阻断
#: （2026-10-28 现场 JOB-20261028T023537-GERRY-PC-001）。
#:
#: 目录由 spec 的 `datas` 随包（唯一真源，见 :func:`shipped_data_args`）；
#: `tests/test_packaging.py` 两边一起钉住。新增同类目录时只改这里 + spec。
FROZEN_PACKAGE_DIRS: Final[tuple[str, ...]] = ("pyghmi/ipmi/oem",)

#: Windows `CreateProcess` 的命令行上限是 32767 字符。随包参数几乎全是
#: `--include-data-files=<源>=<目标>`，示例固件仓库每多一个版本包就长一截 ——
#: 真顶到上限时，构建报的是一句没有上下文的"命令行太长"，很难让人把它和
#: "固件目录里又多了几个包"联系起来。故这里主动卡一道，并把该做什么写进错误里。
#: 留约 10% 余量：Nuitka 自己还会往命令行里追加参数。
COMMAND_LINE_BUDGET: Final[int] = 30_000


def _spec_namespace() -> dict[str, Any]:
    """执行 spec 的**纯数据部分**，取出随包清单与产物名。

    为什么不能直接 `import`：spec 是给 PyInstaller 当脚本跑的，`SPECPATH` 由它注入，
    `Analysis` / `EXE` / `PYZ` / `COLLECT` 也只有它有 —— 构建机之外 exec 到那
    四句就 NameError。故只保留纯数据语句，注入 `SPECPATH` 即可拿到结果。

    `datas` 的收集循环写在 `datas = []` **之后**，所以不能"遇到 datas 赋值就停" ——
    那样只会拿到空列表（2026-09-30 踩过：断言全绿而实际是空的）。
    """
    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    kept: list[ast.stmt] = []
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and getattr(node.value.func, "id", None) in {"Analysis", "EXE", "PYZ", "COLLECT"}
        ):
            continue
        kept.append(node)
    namespace: dict[str, Any] = {"SPECPATH": str(SPEC.parent), "__file__": str(SPEC)}
    exec(compile(ast.Module(body=kept, type_ignores=[]), str(SPEC), "exec"), namespace)
    return namespace


def _embed_config_module() -> Any:
    """按路径加载 packaging/embed_config.py（抽成函数便于测试替换）。"""
    spec = importlib.util.spec_from_file_location("_fm_embed_config", EMBED_CONFIG)
    if spec is None or spec.loader is None:
        raise SystemExit(f"加载不了内置配置生成器：{EMBED_CONFIG}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def embedded_config_sync() -> tuple[bool, str]:
    """内置配置载荷是否与 config/*.yaml 同步（判据只有一处：生成器自己）。"""
    return _embed_config_module().sync_state()


def _verify_embedded_config() -> None:
    """构建前门禁：出厂配置载荷必须与 config/*.yaml 同步，不同步就不构建。

    客户版**不随包** products.yaml / vendor_mask.yaml（见 spec 的
    SEALED_CONFIG_FILES），出厂表就是这个编译进产物的载荷。它一旦过期，客户机上的
    产品下拉、设备→产品反查与 CLI 覆盖面全按旧表走，而且**没有任何报错**。
    2026-10-30 现场：products.yaml 里 enabled: false 的三个型号在交付版里照常出现
    —— 改了 YAML 却忘了重新生成载荷。

    刻意**不自动重跑生成**：生成物入库、两条产线都直接带上它，悄悄重跑会掩盖
    “有人改了 YAML 却没把生成物一起提交”，而客户机上是没有 YAML 可比的。
    """
    ok, message = embedded_config_sync()
    if not ok:
        raise SystemExit(message)


def _app_name(namespace: dict[str, Any] | None = None) -> str:
    """产物名（**带**版本号）—— 与 spec 的 COLLECT(name=...) 同源，不另立一份。"""
    return str((namespace or _spec_namespace())["APP_NAME"])


def nuitka_dist_dir(app_name: str) -> Path:
    """Nuitka 自己落盘的目录。名字里必须带 `.dist`（原因见 build_argv 的注释）。"""
    return OUTPUT_DIR / f"{app_name}.dist"


def delivery_dir(app_name: str) -> Path:
    """真正交给用户的目录：把 Nuitka 的 `.dist` 后缀去掉。

    `*.dist` 是 Nuitka 内部的叫法、不是产品名 —— 客户拿到一个
    `FirmwareManager_v0.1.0.dist/` 只会以为"正式的还没给"。
    改名是安全的：独立产物按 exe 所在目录定位数据（`__file__` 由 sys.executable 推出），
    整目录改名后照样找得到 `config/` 与 `firmware/`（2026-10-27 实测过）。
    """
    return OUTPUT_DIR / app_name


def _carry_workspace_out(final: Path) -> Path | None:
    """把客户的 ``workspace/`` 从“马上要被清掉的交付目录”里搬出来，返回暂存位置。

    交付目录里**只有这一份不是构建产物**：它是客户的 DB / 日志 / 报告 / 回滚固件，
    而且按设计就住在顶层（见模块开头的“薄启动器分层” —— 客户看得见，也不会跟着
    ``_app/`` 一起被换掉）。``_publish`` 的语义是“整个交付目录都换掉”，连它一起删就等于
    “在现场重新打包一次”= 清空客户台账 —— 别的东西都能重建，只有这一份不能。
    """
    workspace = final / WORKSPACE_DIR_NAME
    if not workspace.is_dir():
        return None
    stash = final.parent / f".{WORKSPACE_DIR_NAME}.keep"
    if stash.exists():
        shutil.rmtree(stash)
    shutil.move(str(workspace), str(stash))
    return stash


def _publish(app_name: str) -> Path:
    """构建成功后把 ``<名字>.dist/`` 改成交付用的 ``<名字>/``，返回最终目录。"""
    produced = nuitka_dist_dir(app_name)
    final = delivery_dir(app_name)
    if not produced.is_dir():
        raise SystemExit(f"构建报告成功，却找不到 Nuitka 的产物目录：{produced}")
    kept = _carry_workspace_out(final)
    if final.exists():
        # 上一次的交付目录：它整个是构建产物，换掉而不是往里覆盖（避免残留旧文件）
        print(f"[publish] 清掉上一次的交付目录：{final}")
        shutil.rmtree(final)
    produced.rename(final)
    if kept is not None:
        shutil.move(str(kept), str(final / WORKSPACE_DIR_NAME))
        print(f"[publish] 客户工作区原样保留：{final / WORKSPACE_DIR_NAME}")
    return final


def _top_level_docs(namespace: dict[str, Any] | None = None) -> tuple[str, ...]:
    """交付目录**第一层**要直接看到的那几份 —— 直接用 spec 的 `TOP_LEVEL_DOCS`。

    与 PyInstaller 侧同源：那边在 COLLECT 之后按这份清单补拷到顶层（PyInstaller 会把
    所有 datas 收进 `_internal/`），这边则是"其余全进 `_app/`，这几份在顶层再放一份"。
    要往顶层再加一份，改 spec 的 `TOP_LEVEL_DOCS` 即可，两条产线一起生效。
    """
    ns = namespace or _spec_namespace()
    return tuple(str(name) for name in ns.get("TOP_LEVEL_DOCS", ()))


def launcher_text(app_name: str) -> str:
    """薄启动器的内容（纯函数，不触盘，便于测试直接断言）。

    `%~dp0` 是脚本自身所在目录 —— 用它而不是绝对路径：交付目录被拷到 U 盘、或落到
    另一台机器的别的盘符后照样能跑（`.lnk` 快捷方式存的是绝对路径，做不到这一点）。

    `cd /d` 进 `_app/` 是刻意的：这样工作目录与"直接双击 exe"完全一致，
    `_project_roots()` 的两个候选重合，运行行为与验证过的冒烟测试一模一样。

    `--workspace` 与 CLI 同名同义，把工作区钉在交付目录顶层而不是 `_app/config/` 里
    （理由见 :func:`launcher_c_source`）。
    """
    lines = [
        "@echo off",
        "rem Thin launcher: the real program is in the _app folder, next to the",
        "rem DLLs and data it needs (Nuitka requires that flat layout). cd there",
        "rem first so the working directory matches a direct launch of the exe.",
        f'cd /d "%~dp0{APP_SUBDIR}"',
        f'start "" "%~dp0{APP_SUBDIR}{_SEP}{app_name}.exe" --workspace "%~dp0{WORKSPACE_DIR_NAME}"',
    ]
    return _CRLF.join(lines) + _CRLF


def launcher_c_source(app_name: str) -> str:
    """交付目录顶层那个薄启动器 exe 的 C 源码（纯函数，不触盘）。

    为什么这一层不能放**真正的** exe：Windows 的 DLL 搜索把"exe 所在目录"放在第一位，
    而 Nuitka 独立产物的 Qt / Python DLL 必须与真正的 exe 同级 —— 搬上来就加载不到 Qt
    （实测：单独上移一级，`qt6core.dll` 找不着，进程在加载阶段就起不来）。所以这一层
    只能放一个**只调用系统 API** 的小程序，它把 `_app` 设为工作目录再拉起真正的程序。

    用 `WinMain` 而不是 `wWinMain`：`/SUBSYSTEM:WINDOWS` 默认入口就是
    `WinMainCRTStartup`，不必再 `/ENTRY` 指定；"不弹控制台窗口"也正靠这个子系统开关。

    源码保持**纯 ASCII**：MSVC 按系统代码页读无 BOM 的源文件，中文注释在 GBK 机器上会
    触发 C4819 甚至乱码。
    """
    lines = [
        "/* FirmwareManager delivery entry point. Generated by packaging/build_nuitka.py. */",
        "/* The real program lives in the _app folder: it must sit next to the Qt and",
        "   Python DLLs it loads, so it cannot be moved up into this folder. */",
        "#include <windows.h>",
        "",
        f'#define TARGET L"{APP_SUBDIR}{_BS2}{app_name}.exe"',
        f'#define WORKDIR L"{APP_SUBDIR}"',
        f'#define WORKSPACE L"{WORKSPACE_DIR_NAME}"',
        "",
        "int WINAPI WinMain(HINSTANCE hInst, HINSTANCE hPrev, LPSTR lpCmdLine, int nShow)",
        "{",
        "    wchar_t base[MAX_PATH];",
        "    wchar_t target[MAX_PATH];",
        "    wchar_t workdir[MAX_PATH];",
        "    wchar_t cmdline[MAX_PATH * 3];",
        "    wchar_t quote[2] = {0};",
        "    wchar_t *slash;",
        "    STARTUPINFOW si;",
        "    PROCESS_INFORMATION pi;",
        "",
        "    (void)hInst; (void)hPrev; (void)lpCmdLine; (void)nShow;",
        "",
        "    if (GetModuleFileNameW(NULL, base, MAX_PATH) == 0)",
        "        return 1;",
        f"    slash = wcsrchr(base, L'{_BS2}');",
        "    if (slash == NULL)",
        "        return 1;",
        f"    *(slash + 1) = L'{_BS}0';   /* keep only the directory */",
        "",
        "    lstrcpynW(target, base, MAX_PATH);",
        "    lstrcatW(target, TARGET);",
        "    lstrcpynW(workdir, base, MAX_PATH);",
        "    lstrcatW(workdir, WORKDIR);",
        "",
        "    /* The workspace belongs to the DELIVERY folder (base = one level above",
        "       _app), NOT inside _app/config: it holds the customer's DB, logs,",
        "       reports and rollback images. config/ is hidden and the whole _app is",
        "       replaced on every rebuild, so customer data must never live there. */",
        "    quote[0] = " + "L" + "'" + '"' + "'" + ";",
        "    lstrcpynW(cmdline, quote, MAX_PATH * 3);",
        "    lstrcatW(cmdline, target);",
        "    lstrcatW(cmdline, quote);",
        '    lstrcatW(cmdline, L" --workspace ");',
        "    lstrcatW(cmdline, quote);",
        "    lstrcatW(cmdline, base);",
        "    lstrcatW(cmdline, WORKSPACE);",
        "    lstrcatW(cmdline, quote);",
        "",
        "    ZeroMemory(&si, sizeof(si)); si.cb = sizeof(si);",
        "    ZeroMemory(&pi, sizeof(pi));",
        "    /* Workdir = _app, exactly like double-clicking the real exe, so the",
        "       process lands in the same working directory we smoke-tested. */",
        "    if (!CreateProcessW(target, cmdline, NULL, NULL, FALSE, 0, NULL, workdir, &si, &pi))",
        "        return 1;",
        "    CloseHandle(pi.hThread);",
        "    CloseHandle(pi.hProcess);",
        "    return 0;",
        "}",
    ]
    return _CRLF.join(lines) + _CRLF


def _find_vcvars() -> Path | None:
    """找 MSVC 的 `vcvars64.bat`。找不到就返回 None（调用方退回 `.cmd` 入口）。"""
    if sys.platform != "win32":
        return None
    # nt 的 os.environ 把键统一成大写，这里只能用大写的名字（SIM112）
    program_files = os.environ.get("PROGRAMFILES(X86)") or ("C:" + _BS + "Program Files (x86)")
    vswhere = Path(program_files) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if not vswhere.is_file():
        return None
    try:
        completed = subprocess.run(
            [
                str(vswhere),
                "-latest",
                "-products",
                "*",
                "-requires",
                "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                "-property",
                "installationPath",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    first = completed.stdout.strip().splitlines()
    if not first:
        return None
    candidate = Path(first[0].strip()) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
    return candidate if candidate.is_file() else None


def resource_script(icon: Path) -> str:
    """启动器的图标资源脚本（`.rc`，纯函数）。

    图标用 1 号 ID —— 资源管理器取编号最小的那个。路径里的反斜杠**必须写两个**：
    资源编译器同样解释反斜杠转义，单个反斜杠会把 `.../resources/app.ico` 悄悄吃掉
    几个字符，报出来却是 `RC2135 file not found` —— 看着像图标不存在，其实是路径
    被转义吃了。这个错只有真去编译才会暴露。
    """
    return f'1 ICON "{str(icon).replace(_BS, _BS2)}"' + _CRLF


def build_launcher(final: Path, app_name: str, icon: Path | None) -> Path | None:
    """把薄启动器编译成交付目录顶层的 `<名字>.exe`；编译不了返回 None。

    为什么要编译而不是写个 `.cmd`：`.cmd` 双击会闪一下黑框、也没法带图标；
    编译出来的是一个真正的 Windows GUI 程序（`/SUBSYSTEM:WINDOWS` ⇒ 无控制台）。
    代价是构建机要能找到 `cl.exe` —— 有 Nuitka 的机器一定有，找不到就退回 `.cmd`，
    不因为"锦上添花的入口"把整个构建卡住。
    """
    vcvars = _find_vcvars()
    if vcvars is None:
        return None
    workdir = OUTPUT_DIR / ".launcher"
    workdir.mkdir(parents=True, exist_ok=True)
    source = workdir / "launcher.c"
    source.write_text(launcher_c_source(app_name), encoding="ascii", newline="")
    output = final / f"{app_name}.exe"

    steps = [f'call "{vcvars}" >nul 2>&1']
    resource: Path | None = None
    if icon is not None and icon.is_file():
        rc_file = workdir / "launcher.rc"
        rc_file.write_text(resource_script(icon), encoding="ascii", newline="")
        resource = workdir / "launcher.res"
        steps.append(f'rc /nologo /fo "{resource}" "{rc_file}"')
    inputs = f'"{source}"' + (f' "{resource}"' if resource is not None else "")
    steps.append(
        f"cl /nologo /O2 /GS /W3 /DUNICODE /D_UNICODE {inputs}"
        f' /link /SUBSYSTEM:WINDOWS /OUT:"{output}"'
    )

    # 走 .bat 而不是 ["cmd", "/c", " && ".join(steps)]：后者会被
    # subprocess 的 list2cmdline 把命令里的引号转义成 `\"`，cmd.exe 不认这种转义，
    # 整条命令行会被拆错。写进 .bat 由 cmd 自己逐行读，引号原样保留。
    script = workdir / "build_launcher.bat"
    script.write_text("@echo off" + _CRLF + _CRLF.join(steps) + _CRLF, encoding="ascii", newline="")

    try:
        completed = subprocess.run(
            ["cmd", "/c", str(script)],
            cwd=str(workdir),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[publish] 编译启动器失败：{exc}")
        return None
    if output.is_file() and output.stat().st_size > 0:
        return output
    print(f"[publish] 编译启动器失败（cmd 退出码 {completed.returncode}），脚本：{script}")
    print(completed.stdout[-2000:])
    print(completed.stderr[-2000:])
    return None


#: ---- Authenticode 签名（可选步骤，构建机有证书才签） ------------------------------
#:
#: 为什么做成"环境变量驱动": 同一份构建脚本要在没有证书的机器上照样能出包（开发 / 内测），
#: 也要在有证书的机器上一键出签。**不设变量 = 打印「未签名（跳过）」并继续**，绝不让
#: 缺证书把构建卡死；设了变量却签失败 = 直接 SystemExit（静默出一个"以为签了其实没签"
#: 的包，比不出包更糟）。
#:
#: 签两层：顶层薄启动器 `<名字>.exe` 与 `_app/<名字>.exe`（客户双击的是前者，SmartScreen /
#: 属性页看的就是它；但后者才是真正跑起来的程序，不签它等于签了个空壳）。
SIGN_PFX_ENV: Final[str] = "FM_SIGN_PFX"
SIGN_PFX_PASSWORD_ENV: Final[str] = "FM_SIGN_PFX_PASSWORD"
SIGN_TIMESTAMP_ENV: Final[str] = "FM_SIGN_TIMESTAMP_URL"
#: RFC 3161 时间戳服务（签名带时间戳才不会在证书到期后变成"签名无效"）。
DEFAULT_TIMESTAMP_URL: Final[str] = "http://timestamp.digicert.com"
SIGN_DESCRIPTION: Final[str] = "FirmwareManager 服务器硬件固件批量升级平台"


def signing_config() -> dict[str, str] | None:
    """读签名配置（环境变量）。没配 `FM_SIGN_PFX` 就返回 None = 本轮不签。"""
    raw = os.environ.get(SIGN_PFX_ENV, "").strip()
    if not raw:
        return None
    pfx = Path(raw)
    if not pfx.is_file():
        raise SystemExit(f"签名证书文件不存在：{pfx}（环境变量 {SIGN_PFX_ENV} 指向它）")
    return {
        "pfx": str(pfx),
        "password": os.environ.get(SIGN_PFX_PASSWORD_ENV, ""),
        "timestamp_url": os.environ.get(SIGN_TIMESTAMP_ENV, DEFAULT_TIMESTAMP_URL).strip(),
    }


def _find_signtool() -> Path | None:
    """找 signtool.exe：先看 PATH，再看 Windows SDK 的 bin 目录（取版本号最大的那份）。"""
    found = shutil.which("signtool")
    if found:
        return Path(found)
    kits = Path(os.environ.get("PROGRAMFILES(X86)", "C:" + _BS + "Program Files (x86)"))
    base = kits / "Windows Kits" / "10" / "bin"
    if not base.is_dir():
        return None
    candidates = sorted(base.glob("*/x64/signtool.exe"))
    return candidates[-1] if candidates else None


def sign_command(
    signtool: Path, target: Path, *, pfx: str, password: str, timestamp_url: str
) -> list[str]:
    """拼 signtool 命令行（纯函数，便于测试断言）。"""
    argv = [
        str(signtool),
        "sign",
        "/fd",
        "sha256",
        "/d",
        SIGN_DESCRIPTION,
        "/f",
        pfx,
    ]
    if password:
        argv.extend(["/p", password])
    if timestamp_url:
        argv.extend(["/tr", timestamp_url, "/td", "sha256"])
    argv.append(str(target))
    return argv


def sign_delivery(final: Path, app_dir: Path, app_name: str) -> int:
    """给交付物里的两个 exe 签名，返回成功签名的文件数；没证书时跳过并返回 0。"""
    config = signing_config()
    if config is None:
        print(
            f"[sign] 未签名（跳过）：设置 {SIGN_PFX_ENV}（+ {SIGN_PFX_PASSWORD_ENV}）后再构建即可签名"
        )
        return 0
    signtool = _find_signtool()
    if signtool is None:
        raise SystemExit("要签名却找不到 signtool.exe：安装 Windows SDK，或把 signtool 放进 PATH")
    targets = [
        path
        for path in (final / f"{app_name}.exe", app_dir / f"{app_name}.exe")
        if path.is_file()
    ]
    if not targets:
        raise SystemExit(f"要签名却找不到任何 exe：{final} / {app_dir}")
    for target in targets:
        completed = subprocess.run(
            sign_command(
                signtool,
                target,
                pfx=config["pfx"],
                password=config["password"],
                timestamp_url=config["timestamp_url"],
            ),
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        if completed.returncode != 0:
            raise SystemExit(
                f"签名失败（signtool 退出码 {completed.returncode}）：{target}\n"
                f"{completed.stdout[-2000:]}\n{completed.stderr[-2000:]}"
            )
        print(f"[sign] 已签名：{target}")
    return len(targets)


def _set_hidden(path: Path) -> None:
    """加隐藏属性，**保留原有属性位**（只改显示，不动内容、权限与时间戳）。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
    kernel32.GetFileAttributesW.restype = ctypes.c_uint32
    kernel32.SetFileAttributesW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
    kernel32.SetFileAttributesW.restype = ctypes.c_int

    attrs = kernel32.GetFileAttributesW(str(path))
    if attrs == _INVALID_FILE_ATTRIBUTES:
        raise OSError(f"读不到文件属性：{path}")
    if attrs & _FILE_ATTRIBUTE_HIDDEN:
        return
    if not kernel32.SetFileAttributesW(str(path), attrs | _FILE_ATTRIBUTE_HIDDEN):
        raise OSError(f"设置隐藏属性失败：{path}（错误码 {ctypes.get_last_error()}）")


def hide_subtree(app_dir: Path, relative: str = HIDDEN_SUBTREE) -> int:
    """把 `_app/<relative>` 整棵打上隐藏属性，返回处理过的条目数。

    为什么藏整棵而不是只藏几个 yaml：目录一旦隐藏，资源管理器默认就进不去它的子树，
    只藏文件等于没藏。工作区（DB / 日志 / 报告）在交付目录顶层，**不在**被隐藏的 `_app/` 里；
    GUI 的「打开工作区目录 / 打开报告目录」按钮也是按路径直接打开的，不受属性影响。
    """
    if sys.platform != "win32":  # 隐藏属性是 Windows 概念：非 Windows 构建直接跳过
        return 0
    target = app_dir / relative
    if not target.exists():
        return 0
    entries = [target, *sorted(target.rglob("*"))]
    for path in entries:
        _set_hidden(path)
    return len(entries)


def layer_delivery(app_name: str, final: Path, docs: tuple[str, ...]) -> Path:
    """把扁平的 Nuitka 产物收进 `_app/`，顶层只留启动器 + 给人看的文件；返回 `_app/`。

    Nuitka 的 standalone 目录必须保持扁平（exe 与它的 DLL 同级），所以没法把 exe 单独
    抬到上面去；能做的反过来 —— 整个扁平目录下沉一层。内部相对位置一点没变，
    Qt 插件路径、DLL 搜索、`_project_roots()` 全部照旧，运行期代码不用改。

    `docs` 里的几份在顶层**另放一份副本**，`_app/` 里原件保留：程序是按 exe 同级
    找 `快速上手_GUI.html` 的（`gui/main.py::_open_doc`）—— 只留顶层那份的话，
    谁绕过启动器直接点 exe，那个按钮就失效了。
    """
    app_dir = final / APP_SUBDIR
    if app_dir.exists():
        raise SystemExit(f"内部目录已存在，交付目录不像刚构建出来的：{app_dir}")
    app_dir.mkdir()
    # `_app/` 自己跳过；**工作区也跳过** —— 它留在交付目录顶层是设计（客户看得见、
    # 不跟着 `_app/` 整层被换掉），而且重建时上一版的那份刚被搬回来
    # （见 :func:`_carry_workspace_out`）。这里顺手把它收进 `_app/`，就等于把刚
    # 保住的东西埋进那层“整层隐藏 + 整层替换”的目录里，顶层再 mkdir 一个空的。
    keep_on_top = (APP_SUBDIR, WORKSPACE_DIR_NAME)
    for entry in sorted(final.iterdir()):  # 先取成列表再搬，否则边搬边列会漏
        if entry.name in keep_on_top:
            continue
        entry.rename(app_dir / entry.name)

    for name in docs:
        source = app_dir / name
        if source.is_file():
            shutil.copy2(source, final / name)

    # 空固件仓库目录：交付目录里给客户一个明确的落点。没有它时
    # `resolve_default_path("firmware")` 找不到候选目录，界面就绪行会报
    # 「固件仓库 ✗」并弹「工具没找到 firmware/ 目录（整包拷走时别落下它）」。
    # 仓库里的 firmware/ 已清空（不再随包示例包），所以这里必须自己建。
    (app_dir / "firmware").mkdir(exist_ok=True)
    return app_dir


def verify_frozen_package_dirs(
    app_dir: Path, relative_dirs: tuple[str, ...] = FROZEN_PACKAGE_DIRS
) -> None:
    """对**产物**核对"import 期会被 listdir 的第三方包目录"是否真的落地了。

    清单对了不等于数据文件落到了产物里（这正是本仓 2026-10-28 事故的形态：hiddenimports
    里有 pyghmi、看起来什么都没漏，坏的是冻结后磁盘上没有那个目录）。所以构建完成后再对
    产物本身核一次 —— 缺了就当场失败，而不是等现场跑到"断电冷启动"才发现通道不可用。
    """
    missing = [relative for relative in relative_dirs if not (app_dir / relative).is_dir()]
    if missing:
        raise SystemExit(
            "交付目录缺少第三方包目录：" + "、".join(missing) + "\n"
            "这些目录在冻结产物里必须真实存在：有的库（如 pyghmi/ipmi/oem）在 import 期就会\n"
            "os.listdir 自己所在的目录，缺了会让整个 import 抛 WinError 3，现场表现成\n"
            "“库没装”，带外冷启动在刷写前被硬阻断"
            "（2026-10-28 JOB-20261028T023537-GERRY-PC-001）。\n"
            "检查 packaging/FirmwareManager.spec 的 datas 是否还有对应条目。"
        )


def _source_arg(path: Path) -> str:
    """源路径的写法：能相对项目根就相对（命令行短一截，dry-run 输出也读得懂）。

    Nuitka 按 **cwd** 解析源路径，而构建时 cwd=ROOT（见 :func:`main`），故相对根安全。
    不在 ROOT 下的源（比如指向别处的仓库目录）退回绝对路径，不猜。
    """
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def shipped_data_args(namespace: dict[str, Any] | None = None) -> list[str]:
    """把 spec 的 `datas` 翻成 Nuitka 的 `--include-data-files` 参数。

    两边对"目标"的语义**不一样**，不能直接把 dest 塞进去：
    Nuitka 的右侧是**目标文件名**（实测 `a.txt=cfg/a.txt` → `<dist>/cfg/a.txt`），
    而 spec 的 dest 是**目标目录**。故这里显式把 basename 拼上去。

    例外是 `README.md` / `CHANGELOG.md`：spec 是在 COLLECT 之后把它们拷到交付目录
    顶层的（PyInstaller 会把 datas 全收进 `_internal/`，没有"直接落顶层"的开关）。
    Nuitka 的 dist 根本来就是 exe 同级，所以这里直接当顶层文件随包 —— 不经 datas。
    """
    ns = namespace or _spec_namespace()
    datas = ns.get("datas")
    if not isinstance(datas, list) or not datas:
        raise SystemExit("spec 的 datas 是空的：随包文件清单没收集成功，这样打出来的包会缺零件")

    args: list[str] = []
    for source, dest in datas:
        src = Path(source)
        directory = str(dest).strip().strip("/").strip("\\")
        target = src.name if directory in {"", "."} else f"{directory}/{src.name}"
        args.append(f"--include-data-files={_source_arg(src)}={target}")

    for name in ns.get("TOP_LEVEL_DOCS", ()):
        path = ROOT / name
        if path.is_file():
            args.append(f"--include-data-files={_source_arg(path)}={name}")
    return args


def _command_length(argv: list[str]) -> int:
    """估命令行长度：每个参数按"外层的引号 + 分隔空格"各算 2 字符，宁多不少。"""
    return sum(len(part) + 3 for part in argv)


def build_argv(*, jobs: int, remove_output: bool) -> list[str]:
    """拼出完整的 Nuitka 命令行（纯函数，便于 dry-run 与测试断言）。"""
    ns = _spec_namespace()
    app_name = str(ns["APP_NAME"])
    version = str(ns["APP_VERSION"])

    argv: list[str] = [
        sys.executable,
        "-m",
        "nuitka",
        "--standalone",
        # Nuitka 首次构建会去下 Dependency Walker；不加这个开关它会停下来等人敲 y，
        # 在 CI / 后台跑就成了卡死。
        "--assume-yes-for-downloads",
        # PySide6 的 Qt 插件（platforms / styles）与 DLL 由该插件收集。
        # 不用它的话 Qt 库要靠分析去猜，漏一个就是"能打包、一启动报找不到平台插件"。
        "--enable-plugins=pyside6",
        f"--jobs={jobs}",
        # GUI 程序不弹控制台窗口（与 spec 的 console=False 对齐）。
        "--windows-console-mode=disable",
        # 不要加 `--python-flag=no_docstrings`：2026-12-22 实测这样打出来的包**启动即崩**
        # —— sqlalchemy 在 `sqlalchemy/event/legacy.py::_augment_fn_docs` 里
        # `assert fn.__doc__`，docstring 被剥离后直接 AssertionError（导入 sqlalchemy.orm
        # 时触发，GUI 还没画出来就退出）。`--python-flag=no_asserts` 一起加能绕过这一条，
        # 但那等于用 `python -O` 跑全部第三方库的断言，不是本工具该替客户做的决定。
        # 明文残留改由 `packaging/scan_delivery_strings.py` 量化，基线记在交付说明里。
        f"--output-dir={OUTPUT_DIR}",
        f"--output-filename={app_name}.exe",
        # 目录名与 exe 名一致：拿到目录就知道是哪个版本，不会出现"目录一个版本、
        # 里面的 exe 另一个版本"的错觉（与 spec 的 COLLECT(name=APP_NAME) 同一口径）。
        # ⚠️ 这里**必须**自己补上 `.dist` 后缀，否则版本号会被吃掉：目录名不带 `.dist` 时
        # Nuitka 走的是 changeFilenameExtension()（= `os.path.splitext(p)[0] + ".dist"`，
        # 见 nuitka/OutputDirectories.py::_getActualOutputFolderName），它把末段的 `.0` 当成了
        # 扩展名，于是 `FirmwareManager_v0.1.0` → `FirmwareManager_v0.1.dist` —— 交付目录
        # 看起来像 v0.1，要点进去看 exe 才发现不对（2026-10-27 实测踩到）。
        # exe 名没有这个问题：它走 addFilenameExtension()，已有 `.exe` 就原样保留。
        f"--output-folder-name={app_name}.dist",
        f"--file-version={version}",
        f"--product-version={version}",
        "--company-name=FirmwareManager Team",
        "--product-name=FirmwareManager",
        f"--file-description=FirmwareManager {version} 服务器硬件固件批量升级平台",
    ]

    # 图标既是 exe 的文件图标，也是运行期窗口图标（gui/app_icon.py::app_icon 从
    # <dist>/gui/resources/app.ico 读，那份由 datas 带过去）。文件缺失就不传，
    # 让构建继续 —— 图标由 make_icon.py 生成，正常都在，构建机不该因它硬失败。
    icon = ROOT / "gui" / "resources" / "app.ico"
    if icon.is_file():
        argv.append(f"--windows-icon-from-ico={icon}")
    else:
        # 缺了它，产物会**文件图标与窗口图标一起没有**：文件图标由这一行给，窗口图标
        # 由 gui/app_icon.py::app_icon 读同一份（datas 带过去的 `gui/resources/app.ico`）——
        # 现场报的正是"打包出来的 exe 打开后没有图标"。仍按上面的约定不做硬失败，
        # 但必须喊出来：静默降级的代价是**交付出去以后**才发现，那时已无从补救。
        print(
            f"[warn] 缺少图标 {icon} —— 本次产物将是**无图标**的 exe（文件图标与窗口图标都没有）。"
            f"先跑 python packaging/make_icon.py 重新生成，再打包。"
        )

    for package in INCLUDED_PACKAGES:
        argv.append(f"--include-package={package}")
    for module in LAZY_MODULES:
        argv.append(f"--include-module={module}")
    for package in EXCLUDED_PACKAGES:
        argv.append(f"--nofollow-import-to={package}")

    if remove_output:
        argv.append("--remove-output")

    argv.extend(shipped_data_args(ns))
    argv.append(str(ENTRY))
    return argv


def _preflight(argv: list[str]) -> None:
    """构建前把"缺什么 / 会怎么坏"一次说清 —— 别让用户等到几分钟后从报错里猜。"""
    _verify_embedded_config()
    if importlib.util.find_spec("nuitka") is None:
        raise SystemExit(
            "当前 Python 里没有 Nuitka：\n"
            f'  {sys.executable} -m pip install -e ".[build]"\n'
            "（Nuitka 与 PyInstaller 都声明在 pyproject 的 build extra 里）"
        )
    if not ENTRY.is_file():
        raise SystemExit(f"入口文件不存在：{ENTRY}")
    if not SPEC.is_file():
        raise SystemExit(f"打包配置不存在：{SPEC}")
    length = _command_length(argv)
    if length > COMMAND_LINE_BUDGET:
        raise SystemExit(
            f"命令行长度 {length} 已逼近 Windows 上限（32767）：随包文件太多了。\n"
            "多半是示例固件仓库又多了若干版本包 —— 它每进一个包，命令行就长一截。\n"
            "处置：把示例仓库压到真正必要的型号/版本，或改用 --include-data-dir "
            "整目录随包（见 packaging/FirmwareManager.spec 的 datas 注释）。"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用 Nuitka 打包 FirmwareManager")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要执行的 Nuitka 命令，不真的构建",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=max(1, os.cpu_count() or 2),
        help="C 编译并行度（默认=CPU 核数）",
    )
    parser.add_argument(
        "--remove-output",
        action="store_true",
        help="构建成功后删掉 .build 中间目录（排障时不要加）",
    )
    args = parser.parse_args(argv)

    command = build_argv(jobs=args.jobs, remove_output=args.remove_output)
    _preflight(command)

    if args.dry_run:
        print(" ".join(f'"{part}"' if " " in part else part for part in command))
        return 0

    # cwd=ROOT：Nuitka 在构建期的模块搜索路径要用项目根，否则 import gui /
    # import firmware_manager 解析不到（装了 editable 也只是多一层保险）。
    code = subprocess.call(command, cwd=str(ROOT))
    if code != 0:
        return code

    app_name = _app_name()
    final = _publish(app_name)
    app_dir = layer_delivery(app_name, final, _top_level_docs())
    verify_frozen_package_dirs(app_dir)

    # 工作区**不在** _app/ 里：它顶层可见、由客户自己长（DB / logs / reports / 回滚固件）。
    # 先建一个空的，客户一眼看出产物往哪儿放；程序首次使用也会自己建。
    (final / WORKSPACE_DIR_NAME).mkdir(exist_ok=True)

    # 顶层入口：优先编译一个原生启动器 exe（无控制台闪烁、可带图标）；构建机
    # 找不到 MSVC 时退回 .cmd —— 功能一样，只是双击会闪一下黑框，不卡住整个构建。
    native = build_launcher(final, app_name, ROOT / "gui" / "resources" / "app.ico")
    if native is None:
        fallback = final / f"{app_name}.cmd"
        fallback.write_text(launcher_text(app_name), encoding="ascii", newline="")
        entry = fallback
        print("[publish] 没能编译原生启动器，退回 .cmd 入口")
    else:
        entry = native

    hidden = hide_subtree(app_dir)
    _set_hidden(app_dir)  # 整个 _app 也藏起来：客户不该主动去打开它

    # 签名放在最后一步：签完不能再改文件（改一个字节签名就失效）。
    sign_delivery(final, app_dir, app_name)

    print(f"[publish] 交付目录：{final}")
    print(f"[publish] 启动入口：{entry.name}（真正的 exe 在 {APP_SUBDIR}/ 下）")
    print(f"[publish] 已隐藏 {APP_SUBDIR}/ 及其 {HIDDEN_SUBTREE}/ 下共 {hidden + 1} 个条目")
    print(f"[publish] 工作区：{final / WORKSPACE_DIR_NAME}（顶层可见，不在 {APP_SUBDIR}/ 里）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
