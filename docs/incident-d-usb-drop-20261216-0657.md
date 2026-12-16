# 事故：D: 外置 USB 硬盘掉线（2026-12-16 06:57:16）

> 结论先说：**不是 PowerFocus 代码问题**。D: 是外置 USB 硬盘（Generic External / UAS），
> 06:57:16 掉线后系统只剩 C:/E:；之后所有依赖 D: 的东西（Python 3.13、gguf 模型、长期记忆库）
> 都不可用。软件层已尝试重新枚举（设备重扫、UAS 控制器禁用/启用、刷新存储缓存）无效，
> **需要物理重新插拔**。

## 时间线（均为 System / Application 事件日志原文时间）

| 时间 | 事件 | 说明 |
|---|---|---|
| 06:57:13 | `bench-parallel.py` 备份 `models-preset.local.ini` → 改写 `parallel = 2` | 本轮并行槽位 A/B 的正常第一步 |
| 06:57:16 | disk 事件 153 ×若干 | 磁盘 1（PDO `\Device\0000008b`）多个 LBA 重试 IO |
| 06:57:20 | Ntfs 事件 50 ×若干 | `{Delayed Write Failed}`：`D:\$BitMap`、`D:\$Mft`、`D:\$Extend\$UsnJrnl:$J`、`D:\temp` |
| 06:57:21 | Application Error 1000 / 1005 | `D:\Python313\python.exe`（3.13.150.1013）崩溃，异常码 `0xc0000006`，ntdll.dll；1005 点名 `D:\Python313\Lib\site-packages\torch\lib\torch_cuda.dll` 无法访问 |
| 06:57:22 | Application Error 1000 | QQ.exe 同样 `0xc0000006`（QQNT.dll） |
| 06:57:28 | 崩溃转储 | `%LOCALAPPDATA%\CrashDumps\python.exe.18316.dmp`（11.8 MB） |
| 06:57:32 | UASPStor 事件 129 | 对设备 `\Device\RaidPort3` 发出重置 |

## 掉线后的系统状态（只读核对）

- `Get-CimInstance Win32_LogicalDisk` → 只剩 `C:`、`E:`；`D:\` 不存在（`Directory.Exists=false`）。
- `Win32_DiskDrive` → 磁盘 0 YMTC 477 GB OK；**磁盘 1 `Generic External SCSI Disk Device` 仍在，但 Size=0**
  （设备枚举到了、介质不响应）。
- UAS 控制器 `USB\VID_13FD&PID_5912\MSFT30001240RYHDKK________` 状态 OK（挂 `USB\ROOT_HUB30` 根集线器下）。
  → 是盘体/线材/供电那一侧的问题，不是 USB 控制器消失。
- Kernel-PnP 事件 225（07:04:46）：`电脑算力调度中心.exe`（PID 45104）**阻止了**对这块设备的停止/弹出
  （它持有 D: 上的句柄）——这是我校验 `Disable-PnpDevice` 报"常规故障"的原因，不是产品主动弹盘。

## 软件层恢复尝试（均无效）

| 动作 | 结果 |
|---|---|
| `C:\Windows\System32\pnputil.exe /scan-devices` | 挂起 >120 s（两个 pnputil 进程卡死，已 Stop-Process 清掉） |
| `Disable-PnpDevice`（UAS 控制器 InstanceId） | 报"常规故障"（被 Kernel-PnP 225 veto） |
| `Enable-PnpDevice` 同一设备 | 返回 OK，重新枚举后磁盘 1 仍是 Size=0 |
| `Update-HostStorageCache` | 15 s 超时（`Start-ThreadJob` 里卡住） |

## 直接后果（本轮工作被中断的点）

1. **venv 坏了**：`E:\PowerFocus\.venv\Scripts\python.exe` 是 3.13 launcher，`pyvenv.cfg` 的
   `home = D:\Python313` 没了 → 任何调用都 `exit 103: did not find executable at 'D:\Python313\python.exe'`。
2. **模型没了**：`models-preset.local.ini` 里 `Qwen3-8B` 的 model 路径在
   `D:\计算机知识库中心\...\qwen3-8b-q4_k_m.gguf` → `model-router.ps1 -Action start` 报
   "预设里的模型文件在本机都不存在"（`model-router.ps1:209`）。
3. **router 18090 停止、无 llama-server**；**soak（PID 4380）死亡**（最后一行 06:52:18 #471）。
4. `tools/bench-parallel.py` 进程 06:57:21 随 0xc0000006 崩溃，`finally` 没跑 →
   **`models-preset.local.ini` 曾停在 `parallel = 2` + CRLF**。
   已从备份 `tools\backups\models-preset.local.ini.20261216-065713.bak` 字节还回（哈希一致
   `77F13A9B54966E67FD2CE4D7DF2DE3DCCFABDB4955EB84247A7528F365AC08BC`，LF）。
5. 其他仍活着的 D: 进程（bm_mcp_server PID 8084、asr 等）只是内存里还在跑，**不要重启它们**。

## 恢复路径

1. **物理**：重新插拔 D: 盘的 USB 线/换口（这是唯一还缺的一步，软件层已经试到不能试）。
2. 插回后核对：`Get-CimInstance Win32_DiskDrive` 磁盘 1 的 Size 不再是 0、`D:\` 盘符回来。
3. 再起服务：`tools\model-router.ps1 -Action start -Port 18090`；重跑 `tools\soak.py`；重跑
   `tools\bench-parallel.py --parallel 2 --ctx 8192`（本轮没拿到数据）。

## 本轮已被这不掉线验证过的东西（保留）

- 上下文超窗的 400 响应是干净的：`exceed_context_size_error` + `n_prompt_tokens:8302,n_ctx:8192`，
  服务存活（见 `tools/probe-ctx-overflow-20261216-0655.json`）。
- 已改：`mcp/powerfocus_mcp/server.py` 的 `_llama_error_fields()` 把超窗/连接重置转成结构化字段
  （`error_type`/`n_prompt_tokens`/`n_ctx`/`hint`），`_execute_local_chat` 与 `_execute_bench` 都接上；
  `tests/py/test_mcp_local_chat.py` 加 2 条测试。
- 无 venv 兜底：沙箱 Python 3.13.16 + `PYTHONPATH=E:\PowerFocus\.venv\Lib\site-packages`
  可跑全量 pytest（改后 **422 passed / 0 failed**，日志 `logs\pytest-sbpy313-after-fix.log`）。