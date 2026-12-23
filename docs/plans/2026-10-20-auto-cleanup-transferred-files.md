# 升级成功后自动清理目标机传送文件（2026-10-20，用户口径“无感知”）

## 背景与目标

用户诉求：一次批量升级跑完后，目标机 `/tmp/fwmanager/<job>/<task>/` 里还留着本次上传的
固件镜像、CPLD 镜像与备份期转储的运行固件。口径是“升级成功完成后，自动清理被控机传送的
文件，让用户无感知”。

项目既有不变量其实已经写了这件事（`.workbuddy-ai/memory/MEMORY.md`：上传路径白名单 =
`Layout.remote_work_dir` 或分发目录，**临时文件必须落在内且用完删**），但
`SFTPManager.cleanup_remote` 一直没有调用者 —— “用完删”只停在纸面。本次把它接进升级链路。

## 决策（为什么这么做）

1. **只在升级成功后清理**：失败 / 阻断 / 需人工介入的目录保留为现场定位与人工处置的证据。
2. **只在 Job 收尾清理**，不是某个 Task 一成功就删。同主机多张同型号卡共用同一份远端镜像
   （`_upload_cache` 跨 task 目录复用，判据是“候选实测哈希 == 期望值”）；Task 一成功就删它的
   目录，后续卡片的复用必然失败，退化成每张卡重传一遍 —— 等于把刻意的提速优化一并清掉。
   Job 收尾时本 Job 再无任何上传 / 复用需求，删除才安全。
3. **只删成功的 Task 目录 + 空壳 Job 目录**：Task 目录 `rm -rf`；Job 目录用 `rmdir`（非空即失败），
   只要还有失败目录残留，`rmdir` 一个字节都不动。
4. **纯尽力而为（无感知）**：连不上 / 删不掉只写一条 `REMOTE_CLEANUP` 审计事件，绝不抛异常、
   绝不改 Task 结果 —— 升级已经成功，善后失败不能反过来把结论改坏。

## 改动面

| 文件 | 改动 |
| --- | --- |
| `firmware_manager/transport/sftp.py` | `cleanup_remote` 返回真实 `AdapterResult`；新增 `remove_empty_dir`（`rmdir`，允许根本身） |
| `firmware_manager/core/models/task_event.py` | 新增事件 `REMOTE_CLEANUP` |
| `firmware_manager/core/executor/runner.py` | 新增 `TaskRunner.cleanup_remote_work_dirs(tasks)`：开短会话、逐 Task 删目录、收空壳 |
| `firmware_manager/core/orchestrator.py` | 新增 `_cleanup_remote_work_dirs`，在 `_run_batches` 末尾（重启收口之后）逐主机并行调用 |
| `tests/test_remote_cleanup.py` | 6 条用例：白名单边界 / 只删成功 / 尽力而为 / 编排收尾接线 |
| `固件升级工具方案书.md` | §18 新增第 7 条 |
| `docs/用户手册.md` / `docs/用户手册_全面版.md` | 目标机目录（§9.2 / §7.2）补"成功后自动清理"说明 |
| `docs/用户手册.html` | 由 `python docs/_build_manual.py` 重建（`_全面版.html` 无构建脚本，按既有约定未重建） |

## 测试

- `tests/test_remote_cleanup.py`：清理只碰根内路径；Job 根自身被严格口径拒绝；`remove_empty_dir`
  用 `rmdir`；成功目录逐个删净并收空壳；连不上不建 SFTP；删不掉仍继续且不抛异常；编排层只清理
  “成功 + 拿得到 Host”的 Task；`run()` 收尾真的触发清理。
- 定向回归（transport / sftp / distribute / orchestrator / reboot / runner / event 共 111 条）全绿。

## 验证

- `ruff check --select F,SIM,RET,B,UP,I --ignore E501` + `ruff format --check`：改动的 5 个文件全绿。
- 全量 `_scratch/_full_suite.py`（分 4 进程）：**3722 passed / 3 failed**。3 条失败是既有的 GUI 欠账
  （`test_activation_surface` ×2、`test_settings_editor` ×1），与本改动无关；相对基线 3716 passed
  新增 6 条 = 本次 `test_remote_cleanup.py`。
