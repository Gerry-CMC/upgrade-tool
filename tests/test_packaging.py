"""§26 交付完整性 —— **用户拿到的工具必须开箱即用**。

曾经的事故：``openpyxl`` 只写在 optional-dependencies 里，用户装完工具点
"下载清单模板"，弹一句"导出 .xlsx 需要 openpyxl：pip install …"。
交付物缺零件，等于没交付 —— 而且这种提示会把用户推进配环境的泥潭。

本文件把"交付完整性"钉成可执行的断言：

* 运行时依赖只能出现在 ``[project].dependencies``，**不许躲在 optional 里**；
* ``requirements.txt`` 必须覆盖全部运行时依赖（离线安装场景走的就是它）；
* 打包 spec 的 hiddenimports 必须覆盖**全部已实现 Adapter** 与延迟导入的库。
  漏一个的表现是"打包成功、运行到那个厂商才报 adapter 未注册"，现场极难定位。
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

try:  # 3.11+ 内置 tomllib；3.10 由 dev extra 的 tomli 条件依赖提供。
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - 仅在 3.10 且未装 tomli 时触发
    import tomli as tomllib  # type: ignore[no-redef]

from firmware_manager.deps import REQUIRED_DEPENDENCIES, missing_dependencies, pip_name_of

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"
REQUIREMENTS = ROOT / "requirements.txt"
SPEC = ROOT / "packaging" / "FirmwareManager.spec"


def _pyproject() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))


def _pip_name(requirement: str) -> str:
    """``"PySide6>=6.6"`` → ``"pyside6"``（比对用，PEP 503 归一只做小写与分隔符）。"""
    return re.split(r"[<>=!;\[ ]", requirement.strip(), maxsplit=1)[0].strip().lower()


def test_runtime_dependencies_are_not_optional() -> None:
    """运行时依赖必须在主 dependencies 里 —— 这是"开箱即用"的唯一保障。"""
    project = _pyproject()["project"]
    declared = {_pip_name(item) for item in project.get("dependencies", [])}

    # deps.py 里声明的必需组件，必须都能在主依赖里找到
    for module, _purpose in REQUIRED_DEPENDENCIES:
        assert _pip_name(pip_name_of(module)) in declared, (
            f"{module} 是运行时必需组件，却不在 [project].dependencies 里；"
            "放到 optional-dependencies 会导致用户点对应功能时才提示缺包"
        )

    # 反过来：optional 里不应再出现运行时依赖（允许保留空壳 extra 做兼容）
    for extra, items in project.get("optional-dependencies", {}).items():
        for item in items:
            assert _pip_name(item) in declared or extra in {"dev", "build"}, (
                f"optional extra '{extra}' 里的 {item} 是运行时依赖，必须移到主 dependencies"
            )


def test_requirements_txt_covers_all_runtime_dependencies() -> None:
    """离线场景用 ``pip install -r requirements.txt``，漏一条就是现场缺包。"""
    requirements = {
        _pip_name(line)
        for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for item in _pyproject()["project"]["dependencies"]:
        assert _pip_name(item) in requirements, f"requirements.txt 缺少 {item}"


def test_current_environment_has_no_missing_dependency() -> None:
    """开发/CI 环境本身必须完整 —— 否则上面的断言全是纸面功夫。"""
    missing = missing_dependencies()
    assert not missing, f"当前环境缺少：{missing}（pip install -r requirements.txt）"


def test_spec_is_plain_utf8_without_bom() -> None:
    """spec 必须是**无 BOM 的 UTF-8 + LF** —— 被按 GBK 另存会同时毁掉这两点。

    2026-10-03 现场：``packaging/FirmwareManager.spec`` 被某个编辑器按 GBK 重存，
    文件开头多了 ``U+FEFF``、中文全成乱码（"打包配置" → "鎵撳寘閰嶇疆"）。
    ``ast.parse`` 直接 SyntaxError，3 个 packaging 用例一起红，而报错只说
    "invalid non-printable character U+FEFF"，**看不出是编码事故**。

    这条断言要的就是把那个含糊的报错换成一句能直接定位原因的话。
    """
    raw = SPEC.read_bytes()
    assert raw[:3] != b"\xef\xbb\xbf", (
        "spec 带 UTF-8 BOM：ast.parse 会直接 SyntaxError（按 GBK 另存过？）"
    )
    raw.decode("utf-8")  # 不是合法 UTF-8 会在这里炸
    assert b"\r\n" not in raw, "spec 必须用 LF 落盘（与仓库 .gitattributes 一致）"
    assert "锛" not in raw.decode("utf-8"), "spec 里出现 GBK 乱码特征字：文件被按错误编码重存过"


def test_spec_hiddenimports_cover_every_adapter() -> None:
    """每个已实现 Adapter 都必须在 hiddenimports 里。

    Adapter 是靠 ``@register_adapter`` 在**导入时**注册的，静态分析看不到，
    漏掉某一个的表现是"打包成功、刷到那个厂商才报 adapter 未注册"——
    linkdata 就曾经漏在这里。
    """
    spec_text = SPEC.read_text(encoding="utf-8")
    tree = ast.parse(spec_text)
    hidden = ""
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "hiddenimports":
                    hidden = ast.literal_eval(node.value)  # type: ignore[arg-type]
    hidden_set = set(hidden)

    adapters_dir = ROOT / "firmware_manager" / "adapters"
    skip = {"__init__.py", "base.py", "registry.py"}
    modules = [path for path in sorted(adapters_dir.rglob("*.py")) if path.name not in skip]
    assert modules, "没扫到任何 Adapter 实现（路径变了？）"

    for path in modules:
        relative = path.relative_to(ROOT).with_suffix("")
        module_name = ".".join(relative.parts)
        assert module_name in hidden_set, (
            f"packaging/FirmwareManager.spec 的 hiddenimports 缺少 {module_name}；"
            "打包后该 Adapter 不会被注册"
        )


def _spec_namespace() -> dict:
    """在**不装 PyInstaller**的前提下执行 spec 里的纯数据语句。

    为什么不直接 ``import``：spec 是给 PyInstaller 当脚本跑的，
    里面 ``SPECPATH`` 由它注入，后面的 ``Analysis(...)`` 也只有它有。
    这里只 exec 纯数据部分（路径定义 + 版本解析 + ``datas`` 收集循环），
    注入 ``SPECPATH`` 即可拿到结果，不需要装 PyInstaller。
    """
    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    # 只保留"纯数据"语句：``Analysis`` / ``EXE`` / ``PYZ`` / ``COLLECT`` 这四句
    # 是 PyInstaller 自己的 API，exec 到它们会 NameError（构建机之外没有这些名字）。
    # ⚠️ 不能用"遇到 ``datas`` 赋值就停"—— 收集 ``datas`` 的循环写在它**后面**，
    #    那样 exec 只拿到 ``datas = []``（2026-09-30 踩过：断言全绿而实际是空的）。
    kept: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            name = getattr(node.value.func, "id", None)
            if name in {"Analysis", "EXE", "PYZ", "COLLECT"}:
                continue
        kept.append(node)

    namespace: dict = {"SPECPATH": str(SPEC.parent), "__file__": str(SPEC)}
    exec(compile(ast.Module(body=kept, type_ignores=[]), str(SPEC), "exec"), namespace)
    return namespace


def _spec_datas() -> list[tuple[str, str]]:
    """把 spec 的随包清单取出来（已执行过收集循环）。"""
    datas = _spec_namespace()["datas"]
    # 兜底：``datas`` 必须真的被收集循环填过，否则上面四句 API 过滤写错时
    # 会拿到一个空列表、而断言又恰好只检查"存在性" —— 那就又是假绿灯。
    assert isinstance(datas, list), "spec 里没有 datas 变量（改名了？）"
    return datas


def test_spec_datas_ship_the_config_templates_and_the_guide() -> None:
    """``datas`` 必须带上配置模板与《快速上手》—— 少了就是"装完不能用"。

    2026-09-30 的现场：``datas = []``（注释却写着"随包分发"），
    打包后 ``config/products.yaml`` 不在包里 → 「选择产品型号」下拉是空的，
    文档不在 → 「快速上手」按钮弹"找不到文档"。
    这两处都是上手路径的第一步，坏了等于没交付。

    2026-10-08 起按钮打开的是 **HTML 版**（现场机器不一定有 Markdown 阅读器）。
    2026-10-30 起**交付物只随包 GUI 文档**：交付物本身就是图形界面，现场不接
    命令行，随包 CLI 指南（``快速上手_CLI.*``）只会让人以为还有命令行用法；
    通用《用户手册》同理不进包。GUI 文档仍是「HTML + 可编辑的 .md 源」两份。

    2026-10-29 起 ``config/products.yaml`` / ``config/vendor_mask.yaml`` **刻意不随包**：
    它们是厂家侧数据（型号 / 真实 vendor / pci_ids / 刷写命令模板 / 脱敏定义），
    客户机上不该有可读文本，出厂值改走编译进产物的内置载荷
    （``firmware_manager/_embedded_config.py``，由 ``packaging/embed_config.py`` 生成）。

    **别把它们加回来**：加回来 = 客户版封存直接失效，而且是"构建成功、
    现场才发现"的那种失效。下面那条负向断言就是为此写的。
    """
    datas = _spec_datas()
    assert datas, "packaging/FirmwareManager.spec 的 datas 是空的：配置模板与文档都没进包"

    sources = {Path(source).as_posix() for source, _dest in datas}
    for relative in (
        "config/settings.yaml",
        "快速上手_GUI.html",
        "快速上手_GUI.md",
    ):
        assert any(source.endswith(relative) for source in sources), (
            f"{relative} 没随包分发：装完的界面会缺少配置模板 / 点「快速上手」找不到文档"
        )

    # GUI-only 交付（2026-10-30 用户口径）：命令行指南与通用《用户手册》都不进包。
    for relative in ("快速上手_CLI.html", "快速上手_CLI.md", "docs/用户手册.html"):
        assert not any(source.endswith(relative) for source in sources), (
            f"{relative} 不该随包：交付物只有图形界面，随包命令行文档会误导现场"
        )

    # 封存配置**不许**随包：随了就等于客户读一下文件就知道全部型号、真实厂商名、
    # PCI 身份、刷写命令模板，以及"哪个厂商被脱敏藏起来了"。
    for relative in ("config/products.yaml", "config/vendor_mask.yaml"):
        assert not any(source.endswith(relative) for source in sources), (
            f"{relative} 不该随包：客户机上它必须读不到明文，"
            "出厂值走 firmware_manager/_embedded_config.py 的内置载荷"
        )

    # 备份文件是本机产物，不该进包（``*.bak`` 里是上一个用户的现场数据）
    assert not any(source.endswith(".bak") for source in sources)


# 原 test_spec_datas_ship_the_example_firmware_repo 已移除：
# 示例固件仓库（firmware/**/manifest.yaml 与 MANIFESTS.sha256）已被有意清理，
# "随包分发示例仓库"这条契约不再成立，pytest 也不应钉住一个已删除的文件。
# spec 用 _ship() 动态 rglob firmware/ 目录，"不存在就跳过"（构建机空仓库不会硬失败），
# 这段逻辑仍由 spec 自身保证；首屏「检查固件仓库」只要求 firmware 目录存在即可。


def test_spec_datas_ship_the_app_icon() -> None:
    """图标必须随包，且目标目录就是运行时找它的那个相对路径。

    ``gui/app_icon.py::app_icon_path`` 按"程序真实位置"找 ``gui/resources/app.ico``
    （候选口径见 ``gui.presentation._doc_candidates``）。打包时这个相对路径就是
    ``datas`` 的目标目录，**两边漂开**的表现是"源码跑有图标、打包版退回 Qt 默认图"。
    """
    pairs = [(Path(source), str(dest).replace("\\", "/")) for source, dest in _spec_datas()]
    assert any(
        source.as_posix().endswith("gui/resources/app.ico") and dest == "gui/resources"
        for source, dest in pairs
    ), "gui/resources/app.ico 没按 gui/resources 随包：打包版图标会退回 Qt 默认图"


def test_spec_ships_the_pyghmi_oem_directory_so_its_import_stays_workable() -> None:
    """pyghmi 在 **import 期**就 `os.listdir` 自己的 OEM 目录 —— 冻结后该目录必须真实存在。

    回归（2026-10-28 现场 JOB-20261028T023537-GERRY-PC-001）：Nuitka 把纯 Python 模块
    编进 exe，`_app` 下的 `pyghmi/ipmi/oem` 在磁盘上不存在；而
    `pyghmi/ipmi/command.py` 顶层就 import 了会做这次 listdir 的
    `pyghmi.ipmi.oem.lookup::load_plugins()` —— 于是 `import pyghmi.ipmi.command` 抛
    `FileNotFoundError: [WinError 3]`，被 `core/oob_power.py` 记成"pyghmi 不可用"，
    带外冷启动在预检被判成 COLD_BOOT_CHANNEL_UNAVAILABLE（**刷写前**硬阻断）。

    这里钉两件事：这个目录必须有东西随包（冻结后目录才会存在），而且随包的**不是**
    pyghmi 的 Python 源码（源码落到磁盘上可能盖过编进 exe 的模块，变成混合版本）。
    """
    datas = _spec_datas()
    entries = [(Path(source), str(dest).replace("\\", "/")) for source, dest in datas]

    shipped = [(source, dest) for source, dest in entries if dest == "pyghmi/ipmi/oem"]
    assert shipped, (
        "packaging/FirmwareManager.spec 没有把 pyghmi/ipmi/oem 随包：冻结产物里 pyghmi 在 "
        "import 期 listdir 这个目录会抛 WinError 3，带外冷启动通道会在预检被判死"
    )
    for source, _dest in shipped:
        assert source.is_file(), f"随包源不存在：{source}"

    assert not any(
        dest.startswith("pyghmi/") and source.suffix == ".py" for source, dest in entries
    ), (
        "随包了 pyghmi 的 Python 源码：磁盘上的源码可能盖过编进 exe 的模块（版本混用）；"
        "只需让目录存在（占位文件即可），插件本身退化成 generic handler 即可"
    )


def test_spec_ships_the_readme_and_changelog_at_top_level() -> None:
    """README / CHANGELOG 必须落在交付目录**第一层**（exe 同级）。

    PyInstaller 6 会把 ``datas`` 收进 ``_internal/``，用户打开交付目录只看到
    exe 与 ``_internal`` —— 文档藏在里面等于没交付。故 spec 必须在 COLLECT 之后
    把这两份复制到顶层；本用例钉住「要哪两份」且「源文件真的存在」。
    """
    namespace = _spec_namespace()
    assert namespace["TOP_LEVEL_DOCS"] == ("README.md", "CHANGELOG.md", "发行说明.md")
    for name in namespace["TOP_LEVEL_DOCS"]:
        assert (ROOT / name).is_file(), (
            f"{name} 不存在：打包时会被静默跳过，交付目录里就没有版本说明 / 变更记录"
        )

    # 光有常量不够 —— 必须真的在 COLLECT 之后做了复制（copy2 到 DISTPATH/APP_NAME）。
    spec_text = SPEC.read_text(encoding="utf-8")
    assert "_shutil.copy2" in spec_text, (
        "spec 没把 README / CHANGELOG 复制到交付目录顶层：它们会留在 _internal/ 里"
    )


def test_readme_shipped_to_the_customer_is_gui_only() -> None:
    """随包的 README 只讲图形界面（2026-10-30 用户口径）。

    交付物只有界面，README 又会被复制到交付目录第一层给现场看 —— 里面若留着
    命令行用法或 CLI 指南的指引，现场会以为还该去敲命令，而包里根本没有那份文档。
    """
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    hit = re.search(r"fwmanager\s+(?:scan|plan|upgrade|distribute|report|job|cleanup)\b", text)
    assert hit is None, f"README 出现了命令行调用示例：{hit.group(0) if hit else ''}"
    for needle in ("快速上手_CLI", "docs/用户手册"):
        assert needle not in text, f"README 还在把不随包的命令行文档列出来：{needle}"


def test_version_is_consistent_between_pyproject_and_package() -> None:
    """版本号必须同源 —— 产物名、界面「关于」、``plan.yaml`` 的 generator 都靠它。

    2026-10-27 起打包产物名带版本（``FirmwareManager_v0.1.0.exe``），版本号取自
    ``firmware_manager/__init__.py``。两处各写一份必然漂移，故钉住一致性。
    """
    from firmware_manager import __version__

    assert _pyproject()["project"]["version"] == __version__, (
        "pyproject.toml 的 version 与 firmware_manager.__version__ 不一致："
        "打包产物名、界面「关于」与 plan.yaml 的 generator 会各说各话"
    )

    namespace = _spec_namespace()
    assert namespace["APP_VERSION"] == __version__, (
        "spec 从 __init__.py 解析出的版本与包内 __version__ 不一致（解析正则失效？）"
    )
    assert namespace["APP_NAME"] == f"FirmwareManager_v{__version__}", (
        f"产物名没按约定带上版本号：{namespace['APP_NAME']}"
    )


def test_spec_exe_and_folder_names_use_the_versioned_name() -> None:
    """``EXE`` / ``COLLECT`` 的 ``name`` 必须是 ``APP_NAME`` —— 不许写死字符串。

    写死 ``"FirmwareManager"`` 会让 exe 与目录名停在旧版本上，而「关于」里显示的是
    新版本 —— 现场排查时最先怀疑的就是"是不是拿错包了"。
    """
    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    used: dict[str, str] = {}
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)):
            continue
        func = getattr(node.value.func, "id", None)
        if func not in {"EXE", "COLLECT"}:
            continue
        for keyword in node.value.keywords:
            if keyword.arg != "name":
                continue
            assert isinstance(keyword.value, ast.Name), (
                f"{func}(name=...) 不能写死字符串：版本号会与包内 __version__ 漂移"
            )
            used[func] = keyword.value.id

    assert used == {"EXE": "APP_NAME", "COLLECT": "APP_NAME"}, (
        f"EXE / COLLECT 的 name 必须都是 APP_NAME，实际是 {used}"
    )


def test_spec_hiddenimports_covers_lazily_imported_libraries() -> None:
    """延迟导入的库（Excel 通道）静态分析看不到，必须显式声明。"""
    spec_text = SPEC.read_text(encoding="utf-8")
    assert "openpyxl" in spec_text, "spec 缺 openpyxl：打包后点“下载清单模板”会报环境不完整"


@pytest.mark.failure_scenario
def test_missing_dependency_message_points_to_reinstall_not_extra_package() -> None:
    """缺失提示必须是"环境不完整、请整体重装"，而不是"你去装个 openpyxl"。

    依赖本就该随工具装好；让用户临时补包，等于承认交付物缺零件 ——
    而且用户会因此陷入配环境的泥潭（装哪个版本、装到哪个 Python）。
    注意："pip install -r requirements.txt"是**整体重装**，这个是允许的。
    """
    from firmware_manager.deps import MISSING_DEPENDENCY_HINT, reinstall_hint

    # 仍保留简易版的常量，供外部 / 测试断言
    assert "重装" in MISSING_DEPENDENCY_HINT or "重新执行" in MISSING_DEPENDENCY_HINT
    for forbidden in ("[excel]", "[gui]", "pip install openpyxl", "pip install PySide6"):
        assert forbidden not in MISSING_DEPENDENCY_HINT

    # 真正给用户看的版本必须**把当前 Python 路径带出来** ——
    # 这是判断"我是不是用错 Python 了"的唯一线索。
    hint = reinstall_hint(("openpyxl",))
    assert "sys.executable" not in hint, (
        "reinstall_hint 没把 sys.executable 代入：用户看不出是不是用错 Python 启动的"
    )
    import sys as _sys

    assert _sys.executable in hint

    # 但仍不许出现"补装单个包 / 单个 extra"的引导
    for forbidden in ("[excel]", "[gui]", "pip install openpyxl", "pip install PySide6"):
        assert forbidden not in hint

    excel_source = (ROOT / "firmware_manager" / "inventory" / "excel.py").read_text(
        encoding="utf-8"
    )
    for forbidden in ("[excel]", "pip install openpyxl", "pip install '"):
        assert forbidden not in excel_source, (
            f"excel.py 里还有“{forbidden}”的文案；依赖是必需的，缺失应报“环境不完整、请重装”"
        )


def test_reinstall_hint_default_uses_current_python() -> None:
    """不传 sys_executable 时默认用 sys.executable（GUI 弹错时无需传参）。"""
    import sys as _sys

    from firmware_manager.deps import reinstall_hint

    assert _sys.executable in reinstall_hint()


def test_reinstall_hint_points_at_absolute_requirements_file() -> None:
    """修复命令必须指向**绝对路径**的 requirements.txt。

    2026-09-20 现场：GUI 弹"缺 openpyxl"，给的命令是
    ``<python> -m pip install -r requirements.txt``。用户（小白）双击启动 GUI，
    当前目录根本不是仓库根，粘贴执行出来就是"文件不存在"——
    于是又绕回"配环境"的泥潭，这正是这套提示要避免的事。
    """
    from firmware_manager.deps import reinstall_hint, requirements_path

    path = requirements_path()
    assert path is not None, "仓库根应当有 requirements.txt（离线安装靠它）"
    assert path.is_absolute() and path.is_file()
    assert str(path) in reinstall_hint(("openpyxl",)), (
        "修复命令没给出 requirements.txt 的绝对路径：用户不知道在哪个目录执行"
    )


def test_environment_lines_reports_complete() -> None:
    """环境齐全时只回一行 OK —— 启动自检不该在正常情况刷屏。"""
    from firmware_manager.deps import ENV_OK_PREFIX, REQUIRED_DEPENDENCIES, environment_lines

    lines = environment_lines()
    assert len(lines) == 1
    assert lines[0].startswith(ENV_OK_PREFIX)
    assert str(len(REQUIRED_DEPENDENCIES)) in lines[0]


@pytest.mark.failure_scenario
def test_environment_lines_report_missing_components(monkeypatch: pytest.MonkeyPatch) -> None:
    """启动自检要把"缺什么 + 怎么修"一次说清。

    缺依赖只在点到某个按钮时才报，用户已经在做别的事，很难把两者联系起来；
    GUI 启动就调本函数，所以这里钉住它的形状：
    首行必须是 ✗ 状态（调用方靠它标红状态栏），后面要带具体 Python 与修复命令。
    """
    from firmware_manager import deps

    fake = (("openpyxl", "主机清单 Excel 导入 / 导出模板"),)
    monkeypatch.setattr(deps, "missing_dependencies", lambda: fake)

    lines = deps.environment_lines(sys_executable=r"C:\fake\venv\Scripts\python.exe")
    text = "\n".join(lines)

    assert lines[0].startswith(deps.ENV_BAD_PREFIX)
    assert "openpyxl" in text, "没说清缺的是哪个组件"
    assert "主机清单 Excel" in text, "没说清缺了会影响什么功能"
    assert r"C:\fake\venv\Scripts\python.exe" in text, "没给出当前 Python 路径"
    assert "pip install -r" in text, "没给出可执行的修复命令"


def test_environment_lines_quote_paths_with_spaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """含空格的路径必须加引号，否则命令粘到终端直接断成两条。"""
    from firmware_manager import deps

    monkeypatch.setattr(deps, "missing_dependencies", lambda: (("openpyxl", "Excel 通道"),))
    text = "\n".join(deps.environment_lines(sys_executable=r"C:\Program Files\Py\python.exe"))

    assert '"C:\\Program Files\\Py\\python.exe"' in text


def test_requirements_path_is_none_when_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """找不到 requirements.txt（wheel / 打包分发）时退回相对写法，而不是崩掉。"""
    from firmware_manager import deps

    monkeypatch.setattr(deps, "requirements_path", lambda: None)
    hint = deps.reinstall_hint(("openpyxl",))

    assert "requirements.txt" in hint


# ====================================================================== #
# Nuitka 产线（packaging/build_nuitka.py）
#
# 为什么这两条断言值得存在：Nuitka 那条产线的**随包清单与依赖覆盖不是自己写的**，
# 它是从 spec 里读出来的（见 build_nuitka._spec_namespace 的注释）。读错了不会报错，
# 只会产出"看着打包成功、现场点开才发现缺东西"的包 —— 那正是 2026-09-30 的事故形态。
# 故这里把"两边必须一致"钉死。
# ====================================================================== #
def _load_build_nuitka() -> ModuleType:
    """按文件路径加载 `packaging/build_nuitka.py`。

    不能直接 `import`：`packaging` 这个名字在 PyPI 上是一个真实存在的第三方包，
    谁能被解析到取决于 sys.path；而本目录又没有 `__init__.py`。按路径加载最稳，
    也不会出现"某台机器上装了 packaging 就换了个模块"的隐患。
    """
    path = ROOT / "packaging" / "build_nuitka.py"
    spec = importlib.util.spec_from_file_location("build_nuitka", path)
    assert spec is not None and spec.loader is not None, f"加载不了 {path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_nuitka_build_covers_the_same_adapters_and_lazy_modules() -> None:
    """Nuitka 打包脚本必须覆盖 spec 同一批 Adapter 与延迟导入的第三方库。

    两条产线（PyInstaller / Nuitka）只要有一边漏了 Adapter，症状都是"能打包、
    刷到那个厂商才报 adapter 未注册"——现场极难定位。故把"两边覆盖同一批东西"
    钉成断言，而不是指望人记得同时改两个文件。
    """
    module = _load_build_nuitka()

    # Adapter 靠 `register_adapter` 在**导入时**注册，静态分析看不到 —— 所以这边
    # 必须整包包含。逐个点名（spec 的 hiddenimports 那种写法）在 Nuitka 这边反而
    # 是漏网之源：新增 Adapter 时忘了同步就漏。
    assert "firmware_manager" in module.INCLUDED_PACKAGES, (
        "Nuitka 没有整包包含 firmware_manager：动态注册的 Adapter 会漏"
    )

    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    hidden: list[str] = []
    excludes: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "hiddenimports":
                hidden = [str(item) for item in ast.literal_eval(node.value)]
        if getattr(getattr(node.value, "func", None), "id", None) == "Analysis":
            for keyword in node.value.keywords:  # type: ignore[attr-defined]
                if keyword.arg == "excludes":
                    excludes = [str(item) for item in ast.literal_eval(keyword.value)]
    assert hidden, "spec 里没读到 hiddenimports（改名了？）"
    assert excludes, "spec 里没读到 excludes（改名了？）"

    # firmware_manager.* 由 --include-package 整包兜住，只需对账第三方那部分。
    third_party = {name for name in hidden if not name.startswith("firmware_manager.")}
    assert third_party == set(module.LAZY_MODULES), (
        "Nuitka 的 --include-module 与 spec 的 hiddenimports 漂开了：\n"
        f"  只在 spec  ：{sorted(third_party - set(module.LAZY_MODULES))}\n"
        f"  只在 Nuitka：{sorted(set(module.LAZY_MODULES) - third_party)}"
    )
    assert set(excludes) == set(module.EXCLUDED_PACKAGES), (
        "两边的 excludes 漂开了：Nuitka 会多打或少打一整类依赖"
    )


def test_nuitka_output_names_keep_the_full_version() -> None:
    """产物**目录名**与 exe 名都必须带完整版本号。

    Nuitka 的坑：`--output-folder-name` 不带 `.dist` 时它走 changeFilenameExtension()
    （splitext + **替换**扩展名），版本号末段的 `.0` 会被当成扩展名吃掉 ——
    `FirmwareManager_v0.1.0` 变成 `FirmwareManager_v0.1.dist`。构建照样成功，
    只有交付目录名是错的（看起来像 v0.1）。故钉住。
    """
    module = _load_build_nuitka()
    namespace = module._spec_namespace()
    app_name = str(namespace["APP_NAME"])
    version = str(namespace["APP_VERSION"])
    argv = module.build_argv(jobs=1, remove_output=False)

    def _option_value(option: str) -> str:
        prefix = option + "="
        found = [part for part in argv if part.startswith(prefix)]
        assert len(found) == 1, f"命令行里 {option} 应恰好出现一次，实际是 {found}"
        return found[0][len(prefix) :]

    assert version in app_name, "APP_NAME 里没带版本号：产物名会分不清版本"
    assert _option_value("--output-filename") == f"{app_name}.exe"
    assert _option_value("--output-folder-name") == f"{app_name}.dist"
    # Nuitka 落盘的目录名必须与命令行对得上（构建完成后才改名成交付目录）
    assert module.nuitka_dist_dir(app_name).name == _option_value("--output-folder-name")
    # 交付目录名里不该出现 Nuitka 的 `.dist` 叫法，也不该丢版本号
    assert module.delivery_dir(app_name) == module.OUTPUT_DIR / app_name
    assert not module.delivery_dir(app_name).name.endswith(".dist")
    assert version in _option_value("--output-folder-name"), (
        "交付目录名丢了版本号：Nuitka 会把末段 .N 当扩展名替换掉，必须显式带上 .dist"
    )


def test_nuitka_data_args_mirror_the_spec_datas() -> None:
    """Nuitka 的随包参数必须与 spec 的 `datas` 对得上，且目标不逃出交付目录。

    两边对"目标"的语义**不一样**：spec 的 dest 是**目录**，而 Nuitka 的右侧是
    **文件名**（实测 `a.txt=cfg/a.txt` → `<dist>/cfg/a.txt`）。翻错的表现不是构建
    失败，而是"包打得出来、打开软件发现配置躺在 `<dist>/config/config/products.yaml`"
    这种荒谬路径 —— 只有人肉点开才看得出来，所以用断言钉住。

    同时挡住 `..` 与绝对路径：随包文件不该写到交付目录之外。
    """
    module = _load_build_nuitka()
    data_args = [
        arg
        for arg in module.build_argv(jobs=1, remove_output=False)
        if arg.startswith("--include-data-files=")
    ]
    assert data_args, "Nuitka 命令行里一个随包文件参数都没有"

    namespace = _spec_namespace()
    expected: dict[str, str] = {}
    for source, dest in namespace["datas"]:
        relative = Path(source).relative_to(ROOT).as_posix()
        directory = "/".join(Path(str(dest)).parts)
        name = Path(relative).name
        expected[relative] = name if directory in {"", "."} else f"{directory}/{name}"
    for name in namespace.get("TOP_LEVEL_DOCS", ()):
        if (ROOT / name).is_file():
            expected[name] = name

    actual: dict[str, str] = {}
    for arg in data_args:
        source, _, target = arg.split("=", 1)[1].partition("=")
        assert (ROOT / source).is_file(), f"随包源不存在：{source}"
        assert not Path(target).is_absolute(), f"随包目标不能是绝对路径：{target}"
        assert ".." not in Path(target).parts, f"随包目标不能上跳：{target}"
        assert source not in actual, f"同一个源被随包两次：{source}"
        actual[source] = target

    mismatch = {
        key: (actual[key], expected[key])
        for key in actual.keys() & expected.keys()
        if actual[key] != expected[key]
    }
    assert actual == expected, (
        "Nuitka 的随包清单与 spec 的 datas 对不上：\n"
        f"  只在 Nuitka：{sorted(actual.keys() - expected.keys())}\n"
        f"  只在 spec  ：{sorted(expected.keys() - actual.keys())}\n"
        f"  目标不一致 ：{mismatch}"
    )


def test_nuitka_build_refuses_a_delivery_missing_a_frozen_package_dir(tmp_path: Path) -> None:
    """产物里缺"import 期会被 listdir 的第三方包目录"时，构建必须**当场失败**。

    清单（spec 的 `datas`）对了不等于文件落到了产物里 —— 2026-10-28 的事故正是
    "hiddenimports 里有 pyghmi、看起来什么都没漏，坏的是冻结后磁盘上没有那个目录"。
    这一条对**产物**核：缺了就让构建失败，而不是等现场跑到"断电冷启动"才发现
    `COLD_BOOT_CHANNEL_UNAVAILABLE`。
    """
    module = _load_build_nuitka()
    assert module.FROZEN_PACKAGE_DIRS, "受检目录清单是空的，这条断言等于没写"

    with pytest.raises(SystemExit) as excinfo:
        module.verify_frozen_package_dirs(tmp_path)
    assert "pyghmi/ipmi/oem" in str(excinfo.value), "构建失败的原因没说清缺的是哪个目录"

    for relative in module.FROZEN_PACKAGE_DIRS:
        (tmp_path / relative).mkdir(parents=True)
    module.verify_frozen_package_dirs(tmp_path)  # 建出来之后必须通过

    # 受检清单必须与 spec 的随包清单同源 —— 两边各写一份必然漂开
    dests = {str(dest).replace("\\", "/") for _source, dest in _spec_datas()}
    for relative in module.FROZEN_PACKAGE_DIRS:
        assert any(dest == relative or dest.startswith(f"{relative}/") for dest in dests), (
            f"{relative} 不在 spec 的 datas 里：受检清单与随包清单已经漂开"
        )


def test_nuitka_delivery_is_layered_behind_a_thin_launcher() -> None:
    """交付布局：顶层只有启动器 + 给人看的文件，程序全在 `_app/` 下。

    Nuitka 的 standalone 目录必须扁平（exe 与它的 DLL 同级 —— 把 exe 单独上移一级就
    加载不到 Qt），所以"把 exe 抬到内部文件之上"做不到，只能把整个扁平目录下沉一层。
    这个做法只有在**内部相对位置一点不动**时才成立 —— 下面把"下沉"与"启动器自己找得到
    路"一起钉住。
    """
    module = _load_build_nuitka()
    app_name = module._app_name()

    # 内部目录只能是单层名字（final / APP_SUBDIR 的语义靠这个），也不能与数据目录撞名
    assert Path(module.APP_SUBDIR).name == module.APP_SUBDIR
    assert module.APP_SUBDIR not in {"config", "gui", "firmware", "docs"}
    assert module.APP_SUBDIR != module.WORKSPACE_DIR_NAME, "内部目录不能与工作区撞名"

    # 顶层那几份**直接取自 spec**，不在这里抄第二份（与 PyInstaller 侧同一份清单）
    docs = module._top_level_docs()
    assert docs == tuple(_spec_namespace()["TOP_LEVEL_DOCS"])
    assert docs, "顶层一份说明书都没有，等于没交付"
    assert "CHANGELOG.md" in docs, "变更记录必须在交付目录第一层"
    for name in docs:
        assert Path(name).name == name, f"顶层清单只能是文件名，不能带路径：{name}"
        assert (ROOT / name).is_file(), f"顶层要放的 {name} 在仓库里不存在"

    # 启动器拉起的必须就是 Nuitka 真正产出的那个 exe（两边名字对不上 = 点了没反应）
    argv = module.build_argv(jobs=1, remove_output=False)
    exe_names = [a.split("=", 1)[1] for a in argv if a.startswith("--output-filename=")]
    assert exe_names == [f"{app_name}.exe"]
    text = module.launcher_text(app_name)
    # 靠自身位置定位：交付目录换机器 / 换盘符 / 拷进 U 盘后仍然能用
    assert "%~dp0" in text
    assert f'%~dp0{module.APP_SUBDIR}"' in text
    assert f"{app_name}.exe" in text
    # cmd.exe 要 CRLF 行尾；脚本保持纯 ASCII（按代码页读，混进中文会乱码）
    assert text.endswith("\r\n")
    assert "\n" not in text.replace("\r\n", "")
    text.encode("ascii")
    # 工作区钉在**交付目录**顶层（不是 _app/config 里）；.cmd 兜底入口同样要传
    assert f'--workspace "%~dp0{module.WORKSPACE_DIR_NAME}"' in text


def test_nuitka_launcher_is_a_native_no_console_program() -> None:
    """顶层入口是**编译出来的真 exe**，不是 .cmd：双击不弹黑框，也能带图标。

    这里钉住 C 源码里几个踩过的坑：目标与工作目录都写死在 `_app` 下、入口用
    `WinMain`（配合 `/SUBSYSTEM:WINDOWS` 才有默认入口）、NUL 字符常量只能写一个
    反斜杠（写两个会变成"反斜杠 + 0"两个字符，编译器只给警告不报错，静默改语义）。
    """
    module = _load_build_nuitka()
    app_name = module._app_name()
    source = module.launcher_c_source(app_name)

    # MSVC 按系统代码页读无 BOM 的源文件，非 ASCII 会触发 C4819 / 乱码
    assert source.isascii()
    assert "WinMain" in source, "/SUBSYSTEM:WINDOWS 的默认入口是 WinMainCRTStartup"
    assert "CreateProcessW" in source
    # 目标就是 Nuitka 真正产出的那个 exe，工作目录是 _app/
    assert f'L"{module.APP_SUBDIR}{module._BS2}{app_name}.exe"' in source
    assert f'L"{module.APP_SUBDIR}"' in source
    # 只留目录：从最后一个反斜杠处截断
    assert f"wcsrchr(base, L'{module._BS2}')" in source
    # NUL 在 C 字符常量里只有一个反斜杠
    assert f"L'{module._BS}0'" in source
    assert f"L'{module._BS2}0'" not in source

    # 工作区必须落在**交付目录**（base = 交付目录，即 _app 的上一级），不能用 NULL 命令行：
    # 命令行是"exe 路径 + --workspace <交付目录>/workspace"，两段都带引号以容忍路径里的空格。
    assert f'#define WORKSPACE L"{module.WORKSPACE_DIR_NAME}"' in source
    assert '" --workspace "' in source
    assert "lstrcatW(cmdline, base)" in source
    assert "CreateProcessW(target, cmdline," in source
    assert "CreateProcessW(target, NULL," not in source

    # main 里三个动作都要接上：编译启动器、隐藏 _app、隐藏它里面的 config
    names = module.main.__code__.co_names
    assert "build_launcher" in names
    assert "hide_subtree" in names
    assert "_set_hidden" in names
    assert "WORKSPACE_DIR_NAME" in names, "main 要在交付目录顶层建出工作区"


def test_nuitka_launcher_falls_back_to_cmd_without_a_compiler(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """构建机找不到 MSVC 时退回 .cmd，而不是把整个构建搞失败。

    启动器是"锦上添花的入口"，不该成为构建的硬前提 —— 找不到编译器时
    `build_launcher` 返回 None，由 main 写 .cmd 兜底。
    """
    module = _load_build_nuitka()
    monkeypatch.setattr(module, "_find_vcvars", lambda: None)
    assert module.build_launcher(tmp_path, module._app_name(), None) is None


@pytest.mark.skipif(sys.platform != "win32", reason=".rc 图标路径只在 Windows（MSVC rc.exe）上成立")
def test_nuitka_launcher_icon_path_survives_rc_escaping() -> None:
    """`.rc` 里的图标路径必须写成两个反斜杠。

    单个反斜杠会被资源编译器当转义吃掉，报 `RC2135 file not found`，看着像图标
    不存在，其实路径已经变了 —— 这个错只有真去编译才会暴露。
    """
    module = _load_build_nuitka()
    icon = ROOT / "gui" / "resources" / "app.ico"

    script = module.resource_script(icon)
    assert script.endswith("\r\n")
    quoted = script.split('"')[1]
    assert icon.name in quoted
    runs = re.findall(re.escape(module._BS) + "+", quoted)
    assert runs, "路径里一个反斜杠都没有，说明测试没测到真路径"
    assert all(len(run) == 2 for run in runs), f"有没成对的反斜杠，会被 rc 吃掉：{quoted}"


def test_repack_keeps_the_customer_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重建交付目录不能连客户的 ``workspace/`` 一起删 —— 那是不可再生的台账。

    交付目录里只有这一份不是构建产物（DB / 日志 / 报告 / 回滚固件），而 ``_publish`` 的语义是
    “整个换掉”。少了这一步，在现场重新打包一次就等于把客户台账清空。
    """
    module = _load_build_nuitka()
    out = tmp_path / "dist_nuitka"
    produced = out / "FirmwareManager_v9.9.9.dist"
    produced.mkdir(parents=True)
    (produced / "FirmwareManager_v9.9.9.exe").write_bytes(b"new")
    final = out / "FirmwareManager_v9.9.9"
    workspace = final / "workspace"
    (workspace / "logs").mkdir(parents=True)
    (workspace / "firmware_manager.db").write_text("客户台账", encoding="utf-8")
    (workspace / "logs" / "run.log").write_text("keep me", encoding="utf-8")
    (final / "stale.txt").write_text("上一版的残留", encoding="utf-8")
    monkeypatch.setattr(module, "OUTPUT_DIR", out)

    result = module._publish("FirmwareManager_v9.9.9")

    assert result == final
    assert (final / "FirmwareManager_v9.9.9.exe").read_bytes() == b"new"
    assert not (final / "stale.txt").exists(), "旧产物仍须清掉"
    assert (final / "workspace" / "firmware_manager.db").read_text(encoding="utf-8") == "客户台账"
    assert (final / "workspace" / "logs" / "run.log").read_text(encoding="utf-8") == "keep me"
    assert not (out / f".{module.WORKSPACE_DIR_NAME}.keep").exists(), "暂存目录不该留下"


def test_repack_of_a_fresh_build_machine_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有 ``workspace/`` 时（纯构建机）行为与从前一致：整个目录换掉。"""
    module = _load_build_nuitka()
    out = tmp_path / "dist_nuitka"
    produced = out / "FirmwareManager_v9.9.9.dist"
    produced.mkdir(parents=True)
    (produced / "a.bin").write_bytes(b"new")
    final = out / "FirmwareManager_v9.9.9"
    final.mkdir(parents=True)
    (final / "old.txt").write_text("old", encoding="utf-8")
    monkeypatch.setattr(module, "OUTPUT_DIR", out)

    assert module._publish("FirmwareManager_v9.9.9") == final
    assert (final / "a.bin").read_bytes() == b"new"
    assert not (final / "old.txt").exists()
    assert not (final / "workspace").exists()


def test_layer_delivery_keeps_the_workspace_on_top(tmp_path: Path) -> None:
    """分层（把扁平产物收进 ``_app/``）时不能连顶层 ``workspace/`` 一起收走。

    它是客户台账、不是构建产物；被收进 ``_app/`` 之后那层会被打隐藏属性、
    下次重建整层替换，而顶层还会再建一个空工作区 —— 现场看到的就是“台账不见了”。
    """
    module = _load_build_nuitka()
    final = tmp_path / "FirmwareManager_v9.9.9"
    final.mkdir()
    (final / "FirmwareManager_v9.9.9.exe").write_bytes(b"real")
    (final / "config").mkdir()
    (final / "README.md").write_text("readme", encoding="utf-8")
    workspace = final / module.WORKSPACE_DIR_NAME
    (workspace / "logs").mkdir(parents=True)
    (workspace / "firmware_manager.db").write_text("客户台账", encoding="utf-8")

    app_dir = module.layer_delivery("FirmwareManager_v9.9.9", final, ("README.md",))

    assert app_dir == final / module.APP_SUBDIR
    assert (app_dir / "FirmwareManager_v9.9.9.exe").is_file()
    assert (app_dir / "config").is_dir()
    assert not (app_dir / module.WORKSPACE_DIR_NAME).exists(), "工作区被埋进 _app/ 了"
    assert (workspace / "firmware_manager.db").read_text(encoding="utf-8") == "客户台账"
    assert (final / "README.md").read_text(encoding="utf-8") == "readme"


def test_layer_delivery_creates_the_empty_firmware_dir(tmp_path: Path) -> None:
    """交付目录的 `_app/` 里必须有空的 firmware/ 目录。

    仓库里的 firmware/ 已清空（不再随包示例包），不建它的话
    `resolve_default_path("firmware")` 找不到候选目录 → 界面就绪行「固件仓库 ✗」
    并提示「工具没找到 firmware/ 目录（整包拷走时别落下它）」。
    """
    module = _load_build_nuitka()
    final = tmp_path / "FirmwareManager_v9.9.9"
    final.mkdir()
    (final / "FirmwareManager_v9.9.9.exe").write_bytes(b"real")

    app_dir = module.layer_delivery("FirmwareManager_v9.9.9", final, ())

    assert (app_dir / "firmware").is_dir(), (
        "交付目录缺空的 firmware/ 目录：首屏就绪行会报「固件仓库 ✗」"
    )
    assert not any((app_dir / "firmware").iterdir())


def test_nuitka_build_hard_fails_when_the_factory_payload_is_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """出厂配置载荷过期时必须**拒绝构建**，而不是打出一个旧表的交付物。

    客户版不随包 products.yaml / vendor_mask.yaml（spec 的 SEALED_CONFIG_FILES），
    出厂表就是编译进产物的载荷。2026-10-30 现场：products.yaml 里写了
    enabled: false 的三个型号在交付版里照常出现 —— 改了 YAML 却忘了重新生成载荷。
    这条断言保证这种改动会在构建机上就停下来。
    """
    module = _load_build_nuitka()

    # 仓库当前是同步的：门禁必须放行（否则正常构建会被误伤）
    assert module.embedded_config_sync()[0] is True

    # 接线检查：门禁必须挂在 _preflight 上（只定义不调用等于没有）
    assert "_verify_embedded_config" in module._preflight.__code__.co_names

    monkeypatch.setattr(module, "embedded_config_sync", lambda: (False, "出厂表过期了"))
    with pytest.raises(SystemExit) as excinfo:
        module._verify_embedded_config()
    assert "出厂表过期了" in str(excinfo.value)


def test_build_gates_use_the_generator_own_check_not_a_second_copy() -> None:
    """两条产线的门禁判据都必须来自生成器本身（embed_config.sync_state）。

    另写一套比对的下场是：生成器说已同步、门禁说不同步（或反过来），
    两边都『有检查』却谁都拦不住。
    """
    module = _load_build_nuitka()
    generator = module._embed_config_module()

    assert generator.TARGET == ROOT / "firmware_manager" / "_embedded_config.py"
    assert module.embedded_config_sync() == generator.sync_state()

    text = SPEC.read_text(encoding="utf-8")
    assert "embed_config.py" in text and "--check" in text, (
        "spec 没接上 packaging/embed_config.py --check：出厂载荷过期时 PyInstaller "
        "产线会照常打出旧表的交付物"
    )
    assert '"Analysis" in globals()' in text, (
        "spec 的门禁缺少 Analysis 守卫：测试里的 spec 演练会去跑子进程"
    )


def test_packaging_module_imports_without_builtin_tomllib(monkeypatch: pytest.MonkeyPatch) -> None:
    """py3.10 无内置 ``tomllib``（3.11+ 才有）—— 本测试模块必须能在
    屏蔽 ``tomllib`` 后仍被加载（回退到 dev extra 声明的 ``tomli``），
    否则 CI 的 3.10 下限探测会在收集阶段就 ModuleNotFoundError 崩掉。
    """
    import builtins
    import importlib.util
    import sys
    from types import ModuleType

    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object):
        if name == "tomllib":
            raise ModuleNotFoundError("No module named 'tomllib'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    # 本地 3.14 没装 tomli；注入一个最小替身，确保回退分支可被执行与验证。
    fake_tomli = ModuleType("tomli")
    fake_tomli.loads = lambda text: {"project": {}, "tool": {}}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tomli", fake_tomli)

    spec = importlib.util.spec_from_file_location("_packaging_no_tomllib", __file__)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # 加载本身不得因缺 tomllib 崩溃（本地若装了 tomli 则回退成功；否则有清晰报错）。
    spec.loader.exec_module(module)
    assert callable(module._pyproject)


def test_delivery_excludes_mypy_developer_tooling() -> None:
    """mypy 是开发期工具，绝不能编进交付物（2026-12-22 实测约 20MB）。

    根因：pydantic / sqlalchemy 自带 mypy 插件（pydantic/mypy.py、sqlalchemy/ext/mypy/*），
    Nuitka 顺着 import 图把 mypy + mypy_extensions + librt + mypyc 核心 pyd 编了进来。
    实测交付物含 _app/mypy/（768KB）、_app/08ae81f72d5a2b5fa9e0__mypyc.pyd（19MB）、
    _app/librt/internal.pyd。
    """
    module = _load_build_nuitka()
    for name in ("mypy", "mypy_extensions", "librt"):
        assert name in module.EXCLUDED_PACKAGES, (
            f"Nuitka 的 EXCLUDED_PACKAGES 少了 {name}：它会被编进交付物"
        )

    tree = ast.parse(SPEC.read_text(encoding="utf-8"))
    excludes: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if getattr(getattr(node.value, "func", None), "id", None) == "Analysis":
            for keyword in node.value.keywords:  # type: ignore[attr-defined]
                if keyword.arg == "excludes":
                    excludes = [str(item) for item in ast.literal_eval(keyword.value)]
    assert excludes, "spec 里没读到 excludes"
    for name in ("mypy", "mypy_extensions", "librt"):
        assert name in excludes, f"spec 的 excludes 少了 {name}：PyInstaller 那条产线会带上它"


def test_readme_describes_the_nuitka_delivery_layout() -> None:
    """随包 README 必须描述真实的交付布局（Nuitka：启动器 + _app/ + workspace/）。

    2026-12-22 实测：README 写的是 PyInstaller 的 dist/ + _internal/，而实际交付
    dist_nuitka/FirmwareManager_v0.1.0 顶层是启动器 exe + README.md + CHANGELOG.md
    + workspace/ + _app/ —— 客户照 README 去找 _internal/ 找不到。
    """
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    for needle in ("_app/", "workspace/", "启动器"):
        assert needle in text, f"随包 README 没讲清交付布局里的 {needle}"
    assert "_internal/" not in text, "README 还在描述 PyInstaller 的 _internal/ 布局"


def test_changelog_heads_with_the_shipped_version() -> None:
    """随包 CHANGELOG 顶部必须是已交付版本号的条目，而不是 `[Unreleased]`。

    2026-12-22 实测：交付包版本 0.1.0，而 CHANGELOG 顶部是一个 `## [Unreleased]` 块，
    2026-10-28 起（含客户版封存、Nuitka 产线、出厂表修复）的改动全挂在"未发布"下 ——
    客户对着「关于」里的 0.1.0 看到的是 2026-10-27 那份旧条目，看不出这包里改了什么。
    """
    from firmware_manager import __version__

    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    headings = re.findall(r"^## \[([^\]]+)\]", text, re.MULTILINE)
    assert headings, "CHANGELOG 里没有任何 ## [版本] 标题"
    assert headings[0] == __version__, (
        f"CHANGELOG 第一个版本标题是 [{headings[0]}]，交付版本是 {__version__}"
    )


def test_customer_release_notes_match_the_shipped_version() -> None:
    """客户向《发行说明》必须在、按四段写、且版本号与包一致（verify_delivery 也会查）。"""
    from firmware_manager import __version__

    path = ROOT / "发行说明.md"
    assert path.is_file(), "发行说明.md 不见了：交付目录顶层会少一份客户向说明"
    text = path.read_text(encoding="utf-8")
    assert f"v{__version__}" in text, f"发行说明.md 没写当前版本 v{__version__}"
    for section in ("新功能", "修复", "已知限制", "兼容性"):
        assert section in text, f"发行说明.md 缺少「{section}」段落"


def test_nuitka_build_keeps_docstrings_for_sqlalchemy() -> None:
    """不得给 Nuitka 加 `--python-flag=no_docstrings`：加了交付包启动即崩。

    2026-12-22 实测：这样打出来的包第一次导入 sqlalchemy.orm 就在
    `sqlalchemy/event/legacy.py::_augment_fn_docs` 的 `assert fn.__doc__` 上
    AssertionError（docstring 被剥离成 None），GUI 还没画出来就退出。
    想顺带剥掉 docstring 的话必须再加 `--python-flag=no_asserts`（等于 `python -O`），
    那是替客户关掉所有第三方库的断言，不做。
    """
    module = _load_build_nuitka()
    argv = module.build_argv(jobs=1, remove_output=False)
    assert "--python-flag=no_docstrings" not in argv


def test_signing_is_skipped_when_no_certificate_is_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """没配 `FM_SIGN_PFX` 就跳过签名并继续（开发 / 内测机没有证书）。"""
    module = _load_build_nuitka()
    monkeypatch.delenv(module.SIGN_PFX_ENV, raising=False)
    assert module.signing_config() is None
    assert module.sign_delivery(tmp_path, tmp_path / "_app", "FirmwareManager_v9.9.9") == 0
    assert "未签名（跳过）" in capsys.readouterr().out


def test_signing_config_reads_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_build_nuitka()
    pfx = tmp_path / "cert.pfx"
    pfx.write_bytes(b"pfx")
    monkeypatch.setenv(module.SIGN_PFX_ENV, str(pfx))
    monkeypatch.setenv(module.SIGN_PFX_PASSWORD_ENV, "s3cret")
    monkeypatch.delenv(module.SIGN_TIMESTAMP_ENV, raising=False)
    config = module.signing_config()
    assert config is not None
    assert config["pfx"] == str(pfx)
    assert config["password"] == "s3cret"
    assert config["timestamp_url"] == module.DEFAULT_TIMESTAMP_URL


def test_sign_command_uses_sha256_and_timestamp(tmp_path: Path) -> None:
    module = _load_build_nuitka()
    argv = module.sign_command(
        Path("signtool.exe"),
        tmp_path / "app.exe",
        pfx=str(tmp_path / "cert.pfx"),
        password="pw",
        timestamp_url="http://ts.example.test",
    )
    assert argv[1] == "sign"
    for flag, value in (
        ("/fd", "sha256"),
        ("/f", str(tmp_path / "cert.pfx")),
        ("/p", "pw"),
        ("/tr", "http://ts.example.test"),
        ("/td", "sha256"),
    ):
        assert argv[argv.index(flag) + 1] == value, argv
    assert argv[-1] == str(tmp_path / "app.exe")


def test_sign_delivery_signs_both_executables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两层 exe 都要签：顶层启动器与 `_app/` 里真正的程序（不签后者等于只签了空壳）。"""
    module = _load_build_nuitka()
    final = tmp_path / "FirmwareManager_v9.9.9"
    app_dir = final / "_app"
    app_dir.mkdir(parents=True)
    (final / "FirmwareManager_v9.9.9.exe").write_bytes(b"launcher")
    (app_dir / "FirmwareManager_v9.9.9.exe").write_bytes(b"app")
    pfx = tmp_path / "cert.pfx"
    pfx.write_bytes(b"pfx")
    monkeypatch.setenv(module.SIGN_PFX_ENV, str(pfx))
    monkeypatch.delenv(module.SIGN_PFX_PASSWORD_ENV, raising=False)
    monkeypatch.setattr(module, "_find_signtool", lambda: Path("signtool.exe"))

    calls: list[list[str]] = []

    class _Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(argv, **_kwargs):
        calls.append(argv)
        return _Completed()

    monkeypatch.setattr(module.subprocess, "run", _fake_run)

    assert module.sign_delivery(final, app_dir, "FirmwareManager_v9.9.9") == 2
    signed = [call[-1] for call in calls]
    assert str(final / "FirmwareManager_v9.9.9.exe") in signed
    assert str(app_dir / "FirmwareManager_v9.9.9.exe") in signed
