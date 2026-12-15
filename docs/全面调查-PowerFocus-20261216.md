# PowerFocus 全面调查报告（2026-12-16 实测）

> 本文只写**本机实测到的**数据与可复现的命令。没测的一律标注"未测"。
> 采集环境：Win + RTX 5060 Laptop（8151 MiB 显存 / SM 上限 3090 MHz / 显存上限 12001 MHz）
> / 31.2 GB 内存 / 32 逻辑核 / Qwen3-8B Q4_K_M。

---

## 1. 它到底是什么

PowerFocus（产品名"电脑算力调度中心"）是**三层结构**：

| 层 | 位置 | 职责 |
|---|---|---|
| 桌面外壳 | `product/v1.00/app/main.py` + `web/` | 起 WebView2 界面，绑定 18080 起的回环端口，把内核作为子进程拉起 |
| 算力内核 | `versions/v0.13/*.ps1` | 真正的调度逻辑：进程优先级、CPU 亲和性、EcoQoS、内存修剪、电源计划、规则引擎 |
| MCP 端 | `mcp/powerfocus_mcp/server.py` | **给 AI 用的接口层**，stdio 传输，25 个工具，不依赖界面 |

关键结论：**MCP 端可以完全脱离界面工作**。实测在没有任何 GUI 的情况下，用 stdio 拉起 server.py
就能调用全部工具（见第 5 节）。这正是"完全 MCP 形态"的基础。

---

## 2. MCP 工具面（实测 25 个，只读 14 个）

`tools/list` 真实返回（按字母）：

```
pf_audit_log          pf_bench              pf_boost_model       pf_bootstrap_check
pf_chat               pf_gpu_contention     pf_health            pf_model_ensure
pf_model_load         pf_model_unload       pf_models            pf_parse_command
pf_processes          pf_router_status      pf_rules_control     pf_rules_list
pf_run_command        pf_scene_apply        pf_scenes            pf_security_scan
pf_security_scan_status                     pf_security_status   pf_snapshot
pf_train_status       pf_train_takeover
```

本轮新增两个（`pf_gpu_contention` / `pf_model_ensure`），都是为了让 **AI 自己判断能不能干活**，
而不是先试一次失败再猜原因。

内核动作集（`versions/v0.13`）：
`focus(gentle|aggressive|godmode)`、`demote(idle|below_normal)`、`ecoqos`、
`affinity(cores)`、`trim`、`power(plan)`，加上 `start_rules/stop_rules/list_rules/apply_rules`。

---

## 3. 性能实测：参数不是瓶颈，卡是瓶颈

### 3.1 九组启动参数 A/B（同会话、同模型、max_tokens=256、temp=0、seed=42、热身后 5 轮取中位）

| 变体 | 改动 | 中位 tok/s | 相对 base | 离散度 |
|---|---|---|---|---|
| base | ngl99 / ctx8192 / fa on / k q8_0 / v f16 / t16 / tb8 | 51.32 | — | 3.12% |
| tb4 | threads_batch=4 | 52.69 | +2.7% | 2.92% |
| tb16 | threads_batch=16 | 52.88 | +3.0% | 0.25% |
| threads8 | threads=8 | 52.71 | +2.7% | 0.51% |
| threads32 | threads=32 | 52.80 | +2.9% | 89.51%（被一次 5.7 tok/s 异常拉爆） |
| ctx4096 | ctx=4096 | 52.20 | +1.7% | 0.27% |
| ctx16384 | ctx=16384 | 52.84 | +3.0% | 0.40% |
| vq8 | cache_v=q8_0 | 52.40 | +2.1% | 0.69% |
| faoff | flash_attn=off | 52.39 | +2.1% | 2.54% |

**九组全落在 ±3% 内，等于跑不出差异。** 99 层全上卡时 8B Q4 是显存带宽瓶颈，
CPU 侧 threads / threads-batch / flash-attn / ctx 都不是瓶颈——这是"参数没法再调"的实证，
不是没调。

### 3.2 36 vs 52 tok/s：同一个模型，两个状态

| 状态 | tok/s | 功耗 | SM 时钟 | 显存频率 |
|---|---|---|---|---|
| 持续态 | 36.19 ~ 36.57 | 97-98 W（贴顶） | 2737-2745 MHz | 11001 MHz |
| 突发态 | 52.2 ~ 52.9 | 106-112 W | 2745-2767 MHz | 11001 MHz |

长请求（1024 token）实测 36.19 / 36.57 tok/s，wall 30.8-33.2 s，温度 75 °C。
**差异来自功耗墙与驱动行为，不是配置。** 因此"调到极致"的天花板在驱动/散热，不在参数。

### 3.3 外部干扰：本机是共享的

- `nvlddmkm` Event 153（显卡驱动复位）在 01:07 / 01:13 / 01:18 连续出现；
- `python.exe + c10.dll + 0xc0000005` 在 01:03 / 01:10 / 01:16 反复 APPCRASH；
- `C:\RangeOps\curriculum\train_offload.py`（计划任务拉起）峰值显存 **6.38 GB**，
  日志 `7417 MiB / 27%`、`45845 ms/更新`、死线 2026-12-16 06:40；
- 推理引擎被改名：`llama-server.exe` → `llama-server.exe.disabled_by_train_20261216`
  （9728 字节，原时间 2026/11/1），全仓搜索该字符串无脚本命中，来源未确认。

**结论：这台机器上的推理性能数字只要训练在跑就不可比。** 基准必须同会话、同窗口期取。

---

## 4. 已做实的工程改进

1. **`pf_gpu_contention`（只读）**：返回 `verdict`（clean / contended / driver_reset）+ 原因 + 建议，
   数据源是 `nvidia-smi` 的显存/功耗/时钟 + CUDA 进程表 + Windows 事件日志 `nvlddmkm` 153。
   实测当前返回：`{"verdict":"clean","reasons":[],"advice":"当前没有别的 CUDA 进程占卡，基准数据可信。"}`
2. **`pf_model_ensure`（写）**：幂等保证模型常驻。已在服务就直接返回 endpoint 与 `already_running`，
   不重启；要新起时**先算账**——按 GGUF 体积 ×1.12 + 320 MB 缓冲 + KV（220 MB / 8k）估算需求，
   剩余显存不足（留 512 MB）就**明确拒绝**并给出能塞下的模型清单与更小的候选。
3. **引擎状态诊断**：引擎被改名禁用时直接说"被训练守护改名禁用、怎么恢复"，
   而不是抛一句"未找到 llama-server.exe"。
4. **router 日志不再被覆盖**：`model-router.ps1` 在每次 start 前把旧 `router.log` 归档到
   `logs/router-archive/`（保留 30 份）。此前每次启动都覆盖，导致崩溃现场被销毁。
5. **回归测试**：`pytest tests/py` → **413 项全绿**（新增 14 项 GPU/显存/引擎相关）。
6. **重新打包发版（v0.15.0）**：
   - `电脑算力调度中心.exe` 19,904,913 字节；
   - `PowerFocus-v0.15.0-win-x64.zip` 19,762,185 字节；
   - `PowerFocus-MCP-v0.15.0.zip` 61,037 字节（9 个文件）；
   - **实际启动验证**：`GET http://127.0.0.1:18080/api/health` →
     `{"version":"v0.15.0","kernel_alive":true,"ready":true,"frozen":true,"port":18080}`。

---

## 5. MCP 端到端（无界面）实测

命令：`python tools/mcp_smoke.py`（stdlib 拉起 server.py，走标准 JSON-RPC）

```
initialize -> protocolVersion 2026-07-28, tools.available 25
tools/list  -> 25 个
pf_health   -> app ok / kernel_alive true / ready true / version 0.14.0*
pf_gpu_contention -> {"verdict":"clean", ...}
pf_model_ensure   -> {"ok":false,"free_mb":7050,"need_mb":18125,
                      "fitting_models":[Qwen2.5-0.5B 844MB, Heita 2381MB,
                      Qwen3-4B 2987MB, Qwen2.5-7B 5322MB, Qwen3-8B 5690MB]}
```

\* 冒烟那一刻读的是运行中旧实例的版本号；重启后为 0.15.0。

这段证明了核心目标：**不点界面，AI 就能查状态、判争抢、算显存、决定加载谁**。

---

## 6. 现在的短板（诚实清单）

| 项 | 状态 | 说明 |
|---|---|---|
| 模型常驻端到端 | **被阻断** | 引擎被训练守护改名禁用，无法真起 router。代码与测试已就绪，恢复引擎后一条命令即可验证 |
| 27B 默认模型 | 设计如此 | 配置 `default_model_path` 就是 27B（18 GB），7 GB 空闲时必然被拒，这是正确行为 |
| exe 版本资源 | 缺失 | `VersionInfo` 为空，需在 `.spec` 里加 `version_file`，纯外观问题 |
| 投机解码 | 未实施 | 需 `--model-draft` + 0.5B draft 模型（本机已有 gguf），引擎恢复后再做 |
| 陌生人可用验收 | 未做 | Day5；干净环境跑一遍安装/启停/卸载 |
| 24h 长稳 | 未做 | Day6；需在训练空窗期 |
| 3 个旧 lint | 未修 | `bench-ab.py:100` os 未导入、`capability-ledger.py:117`、`check-ps1-encoding.py:66` |

---

## 7. "开发到极致"的边界在哪（实测结论）

1. **参数层已到顶**：九组 A/B 全在噪声内，继续调参是自欺欺人。
2. **吞吐天花板在物理层**：36 tok/s 持续态、98 W 贴功耗墙、75 °C。
3. **唯一还有空间的三个方向**：
   - 换更小量化/更小模型（0.5B-4B 在 7 GB 余量内可常驻，844 MB 起）；
   - 投机解码（需引擎可用）；
   - **不与训练抢卡**——错峰运行，这是 8 GB 卡的现实最优解。
4. 因此"极致"不等于把参数调到极限，而是**让 AI 在正确的时间选正确的模型，并且不把机器搞崩**。
   这正是 `pf_model_ensure` + `pf_gpu_contention` 这轮做的事。

---

## 8. 复现命令

```powershell
cd E:\PowerFocus
# 全量测试
& .\.venv\Scripts\python.exe -m pytest tests\py -q -p no:warnings -p no:cacheprovider
# MCP 端到端（无界面）
& .\.venv\Scripts\python.exe tools\mcp_smoke.py
# 参数 A/B（单组）
& .\.venv\Scripts\python.exe tools\bench-params-ab.py base --rounds 5
# 推理期 GPU 采样
& .\.venv\Scripts\python.exe tools\gpu-probe.py --seconds 60 --tokens 1024
# 争抢对照
& .\.venv\Scripts\python.exe tools\bench-contention.py
# 重打包
& .\.venv\Scripts\python.exe tools\build_mcp_package.py
& "C:\Tools\PowerShell7\pwsh.EXE" -NoProfile -File product\v1.00\build\build.ps1
```

## 9. 恢复推理引擎（需人工决定，不自动做）

训练死线 2026-12-16 06:40 之后，若要让推理优先：

```powershell
Rename-Item "E:\Program Files\llama.cpp\bin\llama-server.exe.disabled_by_train_20261216" "llama-server.exe"
```

只改名，不需要重装。改回后立刻验证：
`python tools\mcp_smoke.py` 应看到 `pf_model_ensure` 返回 `ok:true` 与 `resident:true`。