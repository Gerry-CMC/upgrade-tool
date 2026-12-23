"""产品卡内核驱动（rpm/deb）安装/升级子系统。

与 ``firmware_manager.core``（设备级固件升级）**互不依赖**：驱动是「每主机每厂商一份」
的包管理操作，按 OS 族+版本+架构匹配，不进设备级 Task/FSM 与主报告。

设计边界（与主系统同口径）：

* ``driver.yaml`` 是**纯数据**（沿用 §9 D1）—— 命令字面量只在 :mod:`commands`；
* 错误码用本子系统自己的 :class:`models.DriverCode`，**不进** ``constants.ErrorCode``
  / ``ERROR_CODES``（主报告有计数守恒与 SOFT 码集合的静态不变量，不为新子系统改动）；
* 卡下系统（操作系统装在受管卡下的盘上）一律阻断，不做 .ko 替换与 initramfs 重建；
* 只做安装/升级 + 安装后模块版本校验，不做卸载与降级。
"""
