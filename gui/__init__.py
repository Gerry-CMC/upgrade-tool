"""GUI 包（PySide6 桌面入口，§22）。

显式声明为常规包而非 namespace package：

* mypy 严格模式需要它 —— 否则 ``gui/theme.py`` 会同时被当作顶层模块 ``theme``
  与包内模块 ``gui.theme``，报 "Source file found twice under different module names"
  并**中止整个类型检查**（等于门禁空转）。
* 打包（``packaging/FirmwareManager.spec`` / setuptools ``packages.find``）需要它，
  否则 ``gui`` 是否被收进产物取决于构建环境的隐式命名空间包规则。
"""
