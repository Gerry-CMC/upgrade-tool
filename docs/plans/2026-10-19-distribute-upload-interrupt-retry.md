# 传送中断的有界重连重试 + 诚实的失败信息（2026-10-19，srv-005 现场）

> 本文是「固件及工具传送」在**传输中断**上的收口记录。它与同日的
> [冷启动通道预检 + 带外下发有界重试](2026-10-19-cold-boot-channel-gate-and-retry.md)
> 是**两回事**：那一篇的 B 讲的是带外 `power cycle` 下发的重试，本篇讲的是**文件传输**。

## 背景（现场事实）

2026-10-19 17:38 的一次「固件及工具传送」里，srv-004 10 秒传完 3 个文件，
srv-005 却在 1 分钟后报：

```
  ✗ srv-005：xxx.bin 传输失败：上传失败：xxx.bin（EOFError）
    该主机已中止剩余传输（半套文件比没有文件更难排查）　耗时 1 分
```

两条都不满意：

1. **"EOFError" 什么都没说**：它既不像"磁盘满/权限不足"那样自带原因，也没说清
   "这是链路中断、可以重试"。
2. **一次抖动判死整台机器**：目标机上的目录里可能已经躺着一个只写了一半的文件，
   而整台机器的剩余传输被中止，现场只能重跑一遍整批。

### 根因（已用证据排除其它可能）

* paramiko 在 socket/channel 提前 EOF、或自己关掉 transport 时，抛的是**没有 message**
  的裸 `EOFError()`：`str(exc) == ""` → `short_reason("")` 返回空串 → 退回类名。
  （`packet.py:320/324/337/342`、`sftp.py:199/_write_all`）。磁盘满/权限/路径不存在
  这类**确定**失败走的是另一条路（`sftp_client._convert_status` → 带文本的 `IOError`）。
* **不是**工具/文件/目标机的错：同一份文件、同一路径、立刻重跑一次即成功
  （7.6 s，1713 KB/s，sha256 一致）；故意把链路压到 196.7 s 的大文件也成功
  （**没有 60 s 截断**）；120 s 空闲会话存活（**没有空闲超时**）。
* 目标机侧无异常：194 GB 空闲、`/tmp` 在 xfs 根（非 tmpfs）、inode 1%、
  `ulimit -f unlimited`、SELinux 关闭、无 OOM/AVC，sshd 只记了 `session closed for user root`。
* 与主控侧链路吻合：主控经 UniVPN 的 TAP 网卡走 Wi-Fi（`Suma-Staff`，-58 dBm），
  RTT 20~46 ms；UniVPN 日志在**同一分钟**（17:37）有 20 条
  `CHIV UDPS send packet to gateway failed / Cnem handle packet from vnic failed`。

> 判定：**瞬时链路中断**（B+ 置信度）。链路本身不归本工具管，但"一次抖动就判死整台机器、
> 且给出一个看不懂的原因"是我们可以不接受的。

## 决策（用户选定的三项）

### B1 —— Core 侧的有界重连重试（`execution.max_upload_attempts`，默认 3）

重试**归属 Core**（`Distributor._one_host`），不放进 `SFTPManager.upload`：
它是重试次数上限的唯一归属地（与「禁止在 Adapter 内部重试」同一口径），且 `upload`
还被升级链路复用 —— 在那里重试会改变升级语义。三条硬约束：

* **判据不变**：成功判据自始至终是"远端 SHA256 与期望值一致"，因此重传**幂等**，
  半截文件永远不会被当成成功；
* **先重连、再重传**：`ssh.close()` + `ssh.connect()` 后**重建 `SFTPManager`**
  并重设白名单根/重保目录。paramiko 出错时会关掉整条 transport，在原地重试只会
  第二次立刻失败（`SSH session not active`）并把真实原因盖成一个协议错误；
* **先确认、再重传**：重连后先复校远端哈希（与"跳过重传"**共用同一个** `_verified`
  判据），已经一致即判成功且不再重传 —— 沿用 §15.2 第 4 条的"真相确认"口径。

只对**可恢复**的失败重试；权限不足 / 磁盘满 / 路径不存在 / 远端哈希不符一律不重试。

### B2 —— 传输期异常翻成人话（`describe_transfer_failure` / `is_transfer_interruption`）

`transport/ssh.py` 新增两个公开入口，**共用同一份**内部判定 `_classify_transfer_failure`
（避免"文案说可重试、判据说不可重试"的漂移），与既有 `describe_connect_failure` 同一家族：

| 异常 | 原因 | 可重试 |
| --- | --- | --- |
| `EOFError`（无 message） | SSH 连接/通道在传输中被提前关闭 | 是 |
| `SSHException("Server connection dropped")` | SSH 连接被对端丢弃 | 是 |
| `TimeoutError` / `socket.timeout` | 传输超时 | 是 |
| 其它 `OSError`（连接类 errno） | 网络/通道错误：`<strerror>` | 是 |
| `EACCES`/`EPERM` | 远端拒绝写入 | **否** |
| `ENOENT` | 远端路径不存在 | **否** |
| `ENOSPC`/`EDQUOT` | 目标机磁盘空间不足 | **否** |
| `EROFS` | 远端文件系统只读 | **否** |
| 认证/主机密钥、认不出的异常 | 原样截断（不塞 traceback） | **否** |

### B3 —— 失败信息带字节数、残留文件、重试次数

`AdapterResult.payload` 上新增两个**结构化**标注（由传输层生产、Core 消费）：
`UPLOAD_RETRYABLE_KEY`（这次失败能不能救）与 `UPLOAD_PARTIAL_KEY`（远端是不是留着
本次写了一半的文件）。**不新增错误码**：失败语义没变（仍是 `UPLOAD_VERIFY_FAILED`），
开新码等于让错误码字典为一件事纯执行策略的事扩张。

进度字节数由 `Distributor` 自己传的 `callback` 记录（`upload` 的回调**原样转发**给
paramiko，这条契约有单测钉住）。半截文件在收口前**先确认存在**再删：`rm -f` 对不存在的
路径也返回 0，"打开就被拒"时直接报"已删除残留文件"就是编造事实。

界面上的前后对照（同一场景）：

```
旧：srv-005：xxx.bin 传输失败：上传失败：xxx.bin（EOFError）

新：srv-005：xxx.bin 传输失败：上传失败：xxx.bin（SSH 连接/通道在传输中被提前关闭）
    （本次已传 12.3 MB/120.0 MB）（已重连重试 2 次）
    已删除远端残留的半截文件：/tmp/fwmanager/dist/xxx.bin
    该主机已中止剩余传输（半套文件比没有文件更难排查）
```

## 改动面

| 文件 | 改动 |
| --- | --- |
| `transport/ssh.py` | `_classify_transfer_failure` + `describe_transfer_failure` + `is_transfer_interruption`；`__all__` 导出 |
| `transport/sftp.py` | `UPLOAD_RETRYABLE_KEY` / `UPLOAD_PARTIAL_KEY`；`upload` 的原因与两个标注、`raw` 保留异常类型 |
| `distribute.py` | `_max_upload_attempts` / `_verified` / `_upload_once` / `_reconnect` / `_discard_partial`；失败信息补字节数与重试次数 |
| `config.py` + `constants.py` | `execution.max_upload_attempts`（`DEFAULT_MAX_UPLOAD_ATTEMPTS = 3`，1~5） |
| `config/settings.yaml` | 新键注释块 + 速查表加行 |
| `固件升级工具方案书.md` | §18 新增第 6 条（重试的许可条件与三条硬约束）；§28 故障场景加一条 |
| `docs/用户手册.md` / `_全面版.md` | 字段表 + 「几个行为约定」补两条；主手册 HTML 已重建 |
| `tests/` | `test_ssh_host_key.py`（分类表 11 条）、`test_sftp_upload_failure.py`（新增 4 条）、`test_distribute.py`（新增 6 条） |

## 测试

* `test_ssh_host_key.py`：异常 → 原因 + 可重试判定的参数化表；`EOFError` 不得只剩类名；
  认不出的异常可读但**不**重试。
* `test_sftp_upload_failure.py`：裸 `EOFError` → 人话 + `retryable/partial`；权限失败可删但
  不重试；**只**复校失败（文件已落地）可重试且**不**标半截；哈希不符不重试也不删。
* `test_distribute.py`：中断后重连重试并成功；字节已落地则真相确认不重传；不可重试的失败
  只传一次且**不**假称删过文件；重连失败即停止重试；三次全失败时删半截并报字节数；
  `max_upload_attempts: 1` 时尊重配置不重试。

## 验证

* `pytest` 全量：**3716 passed**（本轮 +21 条），3 条**既有** GUI 失败
  （`test_activation_surface` ×2、`test_settings_editor` ×1；与上一轮记录的完全相同，
  改动面不含 `gui/`）。
* `ruff check` + `ruff format --check`：本轮改动的 8 个文件全绿。

## 未做 / 风险（别误读成已覆盖）

1. **链路本身的病没治**：主控仍走 UniVPN-over-Wi-Fi（`Suma-Staff`，-58 dBm）到 `172.17.234.x`，
   两块有线网卡（`以太网` Intel I218-V / `以太网 2` ASIX USB GbE）都是 `Disconnected`。
   本轮的产出是"抖动不再等于失败 + 失败了看得懂人话"，**换有线/退掉 VPN 才是根治**。
2. **重试只覆盖传输阶段**（`put` 与随后的复校）。连接、建目录、`chmod` 的失败仍一次收口。
3. **`/tmp/fwmanager/dist` 在 srv-004/srv-005 上双双消失**：用户确认是**手动清理**、没有运维
   脚本，与本工具无关（`cleanup_remote` 在分发链路上没有调用者），本轮不动。
4. **`docs/用户手册_全面版.html` 未重建**：仓库里只有 `docs/_build_manual.py`
   （只构建 `用户手册.html`），全面版 HTML 没有构建脚本。
5. **新旋钮不进「参数设置」表单**（沿用 `network_kbps` 的先例，只在 `config/settings.yaml`
   里注释说明）：暴露成一个旋钮只会诱使有人把它调成 1 来"提速"。
