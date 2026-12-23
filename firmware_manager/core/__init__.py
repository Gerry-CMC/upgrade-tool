"""Firmware Core —— 全部业务逻辑收敛于此（PRD §6）。

GUI / CLI 只做调用与展示，不实现业务。Core 只编排流程，**不写任何厂商硬编码命令**
（命令归 Adapter，§9 D1）。

模块划分：

======================  ====================================================
``models``              Host / Device / AdapterResult / Manifest / Plan / Job / Task
``discovery``           Discovery Engine（调用 Adapter）
``matcher``             Firmware Matcher（歧义即阻断）
``planner``             Upgrade Planner（回滚元数据、risk_level、order_hint、计划一致性）
``preflight``           Preflight Engine（硬 / 软阻断分级）
``executor``            状态机 + Upgrade Executor（含重启激活子流程）
``backup``              Backup Manager（快照 / 配置 / 转储回收 / 保留豁免）
``rollback``            Rollback Manager（§10.3 路径决策表 + 预检 + 双条件验证）
``verify``              Verify Engine（版本 + 健康 + 配置拓扑三重判据）
``state``               State Manager（持久化、progress.json、断点恢复）
``job``                 Job Manager（Job 生命周期）
``report``              Report Manager（JSON / CSV / HTML + 守恒自校验）
======================  ====================================================
"""

from __future__ import annotations

__all__: list[str] = []
