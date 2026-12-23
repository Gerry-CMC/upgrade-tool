"""FirmwareManager —— V1.0 脚手架（骨架，不含业务实现）。

架构原则（PRD §30）：
  1. Windows / Linux 双主控共用同一套 Firmware Core（GUI / CLI 只做调用与展示）；
  2. 被管 Linux 服务器 Agentless，仅 SSH / SFTP；
  3. Host 与 Device 严格分离，``c0/c1/c2`` 只作展示别名，**不作为硬件永久身份**；
  4. 厂商差异全部封装在 DeviceAdapter，Manifest 只声明数据与能力，**不携带命令**。

V1.0 明确不实现（PRD §27）：BIOS/BMC 固件管理、Windows Target、Target Agent、Ansible、
Web UI / FastAPI / 分布式 Worker、用户主动 Downgrade。
"""

__all__ = ["__version__", "PRODUCT_NAME"]

__version__ = "1.0.0"
PRODUCT_NAME: str = "FirmwareManager"
#: 写入 plan.yaml 的 generator 字段（§11.2）与日志 User-Agent。
GENERATOR: str = f"{PRODUCT_NAME}/{__version__}"
