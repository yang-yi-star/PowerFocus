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
| 模型常驻端到端 | **已打通**（见第 10 节） | 引擎恢复后实测 `resident=true`、真实推理 47.88 tok/s、第二次调用 0.05 s 返回 |
| 27B 默认模型 | 设计如此 | 配置 `default_model_path` 就是 27B（18 GB），7 GB 空闲时必然被拒，这是正确行为 |
| exe 版本资源 | 已修 | 0.16.0 起 `FileVersion=0.16.0`、`ProductVersion=0.16.0` 非空 |
| 投机解码 | 代码已接入，A/B 待窗口 | `model-router.ps1` 支持 `--spec-draft-model/-n-max/-ngl`；本机训练占卡期间无法测吞吐 |
| 陌生人可用验收 | 已做并抓到缺陷 | 首轮 FAIL：干净包 `kernel_alive=false`（发版包没带内核），已修打包脚本，见第 10 节 |
| 24h 长稳 | 已改为定量监测 | 训练同时跑时不做破坏性压测，改为只读常驻监测（`tools/soak.py`） |
| 3 个旧 lint | 已修 | 7939b90 一并清掉 |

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

## 9. 推理引擎与训练的关系（已改为产品自愈，不再要人工改名）

引擎被改名成 `llama-server.exe.disabled_by_train_20261216` 这件事，**不是光出在我这边**：
全盘扫过 `C:\RangeOps`（252 个脚本）、`supervisor.ps1`、`guard_3b.ps1`、`watch_3b.ps1`、
`llama-monitor.ps1`，没有任何一处写着 `disabled_by_train` 或执行该改名——
来源仍是"未识别的外部动作"，这点我不能编。

产品层的处理已经改掉，不再依赖人工：

- `pf_model_ensure` 发现引擎被改名时会先看训练在不在跑；
  **没训练在跑 → 自动改名恢复并继续拉起**，返回 `repair.ok=true`；
  **训练在跑 → 明确拒绝**并说明"不跟训练抢 7 GB 显存"，返回 `repair.skipped=true`；
- 想强制覆盖就传 `repair_engine=true`（明确知道训练已停）；
- 这 5 种情形都有测试（`tests/py/test_mcp_engine_repair.py`）。

## 10. v0.16.0 本轮实测（数据说话）

**A. 模型常驻端到端（MCP 拉起到真实推理，全程不点界面）**

```
ensure 第一次: ok=true resident=true took=21.16s warmup=3.02s endpoint=http://127.0.0.1:18090/v1
推理:        128 token / 2.67s = 47.88 tok/s
ensure 第二次: already_running=true took=0.0s  wall=0.05s
```

第二次调用之所以是 0.05 秒：`_probe_model_servers` 原来顺序探 5 个端口，
8080 被别的服务占着会一直等到 2.5 s 超时，而 `ensure` 和 `_warm_model` 各探一遍，
**实测 6.15 秒**。改成并行探测 + 15 秒命中缓存 + 起停即失效后，同一动作 **0.05 秒**。

**B. 干净环境验收（Day5）抓到的真缺陷**

| 轮次 | 结果 | 关键事实 |
|---|---|---|
| 第一轮 | **FAIL** | 解压启动后 `/api/health` 返回 `kernel_alive=false`、`ready=false`——发版 ZIP 只装了 exe，内核与 tools 没跟着走 |
| 修复 | 打包脚本 | `build_update_package.py` 现在把 `versions/<slot>`、`tools/`、`config/inference.example.json` 一起打进包，并校验"缺内核直接报错" |
| 第二轮 | 待跑 | 需系统提交内存缓解后重跑（见 C） |

**C. 本机真实风险：提交内存被打满**

```
训练进程 PID 3232（train_offload.py）：工作集 11.6 GB，私有提交 33.1 GB
系统提交上限 64.2 GB，可用提交 0.1~0.8 GB
后果：新建进程直接失败（WinError 8 内存资源不足），验收脚本就卡在这一步
```

这不是 PowerFocus 的问题，但这台机器在这个状态下任何新程序都起不来。
训练跑完（死线 06:40）后提交内存会释放。

**D. 长稳监测（Day6 务实版）**

`tools/soak.py --hours 4 --every 30`：每 30 秒读一次健康、MCP 工具面、显存/功率、
提交内存、驱动复位计数，每 5 分钟写摘要。训练占卡期间只读不压，
能证明"长时间不崩、不泄漏、状态可查"；吞吐结论仍由 bench 系列负责。
---

## 11. 2026-12-16 02:4x 追加：Day5 PASS、投机解码负收益、PATH 三个坑

**A. 干净环境验收 PASS（Day5 闭环）**

解压到空目录 → 起服务 6.6 s → 内核就绪 12.6 s → MCP 25 个工具 → 杀进程后端口释放 →
目录删净 → 不留计划任务与 Run 项。报告 `tools/accept-clean-env-20261216-0242.json`。

连过四轮才 PASS，四个真因（详见错误库 101）：
1. 发版包只装 exe 不装内核 → `kernel_alive:false`；
2. 全机单实例互斥体 → "已有实例在运行，退出"；
3. PATH 里没有 `taskkill` → 清理动作三轮空转，把脚本 bug 记成产品 bug；
4. 健康接口先于内核就绪返回 → 4.6 s 就判 `kernel_alive:false`（实际 12.6 s 才就绪）。

**B. 投机解码实测：负收益，默认关**

同族 draft（Qwen3-0.6B-Q8_0，610 MB）配 Qwen3-8B-Q4_K_M，5 轮 256 token 取中位：

| 变体 | 中位 tok/s | 接受率 |
|---|---|---|
| draft 关 | 45.38 | — |
| draft 开 | 21.90 | 22.9%（164/715） |

净 −51.7%。原因：8 GB 卡本来就是显存带宽瓶颈，draft 再抢 600 MB 带宽，而每步多算 8 个候选只中 1~2 个。两个配置坑：build 12032 必须显式 `--spec-type draft-simple`（否则 `timings.draft_n` 为 null，等于白配）；跨族 draft 直接报 vocab 不兼容。

**C. 本机 PATH 被裁：系统命令全失踪**

`powershell` / `pwsh` / `taskkill` / `nvidia-smi` 都不在 PATH，PATH 里没有 `C:\Windows\System32`。这坑连踩三次（等待器永远等不到 GPU 窗口、验收清理空转、陌生人机器内核起不来）。现在统一绝对路径 + 路径探测，产品侧 `_pwsh()` 回退 `System32\WindowsPowerShell\v1.0\powershell.exe`。

**D. 长稳在跑**

`tools/soak.py --hours 6 --every 30` 已启动，当前真实工况是训练占卡（死线 06:40）。首条摘要：`health=ok(v0.16.0,kernel=True) mcp=ok(14 工具) gpu=7306MB/63%/47.99W 提交可用=775MB`。14 个工具是**只读默认面**；写工具要 `POWERFOCUS_MCP_ALLOW_WRITE=1`，全开是 25 个。
