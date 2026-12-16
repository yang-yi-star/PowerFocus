# 更新日志（Changelog）

本项目所有重要变更将记录在此文件中。

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号语义遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)。
版本递增规则（小更新 / 功能版本 / 全面更新）见 [`docs/VERSION_POLICY.md`](docs/VERSION_POLICY.md)。

> **版本真源（2026-11-14 定，工程审计 P0）**
> 唯一对外版本号 = **GitHub Release tag（当前 0.13.0）**，遵循 SemVer 2.0.0。
> 仓库里另有两类数字，只是「代码目录 / 内核迭代槽」，不是发布版本，不得当作 tag 引用：
> - `product/v1.00` — 桌面端代码目录名与数据目录版本槽；
> - `versions/current.json` → `v0.13`（stable）；内核逐版独立目录，指针切换以 `versions/VERSIONING.md` 记录为准。
>
> 修正历史问题：`[1.00.0]` 曾指向不存在的 tag（死链）；`1.00` 含前导零，违反 SemVer §2。
> 逐轮开发细节见根目录 `DEVELOPMENT_LOG.md`（append-only 权威开发日志）。

## [Unreleased]

### 修复 + 实测：cluster_bench 关闭 prompt 缓存并预热；HONOR 90 手机节点三节点实测（P4，2026-12-16 深夜）

- 修 `cluster_bench`：`_post_chat` 增加 `"cache_prompt": False`，`bench_peer` 计时前加 1 次预热请求（此前第二次请求命中 llama-server prompt KV 缓存，`prefill_tps` 虚高、差分 decode 失真）
- 测试：`tests/py/test_cluster_bench.py` +1（共 3 请求且均 `cache_prompt=false`）；集群 3 个测试文件 18 passed
- 实测：HONOR 90（Android 15，骁龙 7 Gen 1）经 Termux + llama.cpp b13368 纯 CPU（`--device none`；OpenCL 加载后 segfault、HTP 不可用）+ adb forward 18097 并入集群；三节点 bench → U=106.789、balanced=true；网关 `--dispatch weighted` 12 真实请求分流 PC GPU 10 / PC CPU 1 / 手机 1（理论 9.81 / 1.15 / 1.04）
- 记录：主机无关训练进程 PID 10060 占 18.9 GB 内存（仅剩 783 MB），本机 CPU 节点测速受干扰，数据仅代表当时状态
- 文档：docs/cluster-fusion-research-20261216.md 追加 §12

### 新增：集群网关加权派活 + 熔断（P3，2026-12-16 深夜）

- cluster_gateway.py：--dispatch weighted 按均级 work_share 做平滑加权轮转（12 真实请求 4/8 与理论 4.2/7.8 吻合）
- 熔断：连续失败 --fail-threshold（默认 3）→ 冷却 --cooldown（默认 30s），冷却期内跳过；真实杀掉 GPU 节点后 2 次 502 即切换 CPU 节点；4xx 不计熔断
- /cluster/status 新增 dispatch 与每节点 health
- 网关测试 +3；全量 447 passed
- 文档：docs/cluster-fusion-research-20261216.md 追加 §9 P3、§10 手机(iQOO Neo10) USB 接入现状

### 新增：节点自测速写回（P2，2026-12-16 深夜）

- `cluster_bench.py`：`bench_peer` 两次请求差分测 decode tok/s（score）与 prefill tok/s；`bench_file` 遍历 `cluster-peers.json` 写回 `score`/`prefill_tps`/`bench`（坏节点记 error、保留原 score）
- CLI `tools/cluster_bench.py`（`--peers/--max-tokens/--timeout/--no-write`）
- MCP 写工具 `pf_cluster_bench`（`POST /api/cluster/bench`，risk=write，nonce 确认流）；默认只读工具数保持 17
- 实测：CPU qwen2.5-0.5b 127.413 tok/s、GPU qwen3-0.6b 233.965 tok/s → U=180.689，缺口=盈余=53.276
- 网关 18099 双真实节点路由：GPU 节点 2 次请求 errors=0，0.13 s 返回有效中文
- 新增 `tests/py/test_cluster_bench.py` 5 条；全量 **445 passed**

### 新增：集群路由 + 集群状态 MCP 工具 + 集群网关原型（P1，2026-12-16 晚）

- `cluster.py::route_plan(nodes, prompt_tokens, max_tokens)`：按最早完成时间排序
  `est = queue_sec + prompt_tokens/prefill_tps + max_tokens/score`（prefill 缺省 = score×30）
- MCP 只读工具 `pf_cluster_route`（纯计算）与 `pf_cluster_status`（读 `cluster-peers.json` → 均级账本 + peers）；
  默认只读工具数 15 → 17
- `tools/cluster_gateway.py`：OpenAI 兼容入口 `POST /v1/chat/completions` 按 route_plan 选 peer 并转发
  （stream 透传、peer 密钥读 `api_key_file`、`/cluster/status`、`/v1/models`）
- 单测新增 11 条（`test_cluster_route.py` 5、`test_cluster_gateway.py` 4、`test_mcp_cluster_plan.py` +2）
- 真实冒烟：Ollama(11434，minicpm-v:latest) 作为 peer，网关 18099 → HTTP 200 14.7s 返回「好。」；测完已停
- 全量 pytest **440 passed**（`logs/pytest-v016-cluster-p1-20261216.log`）
- `.gitignore` 忽略 `/cluster-peers.json`（运行态，含内网地址）

### 新增：多设备算力融合「均级调度」账本 + MCP 工具 `pf_cluster_plan`（2026-12-16 21:45）

调研应用与论文后（`docs/cluster-fusion-research-20261216.md`），把「算力 5/15/100/150 取平均 →
不足的补一个平均数 → 统一等级」落成可算账的纯函数 `mcp/powerfocus_mcp/cluster.py::level_plan()`：
- `U = mean(score)`；每台设备领 1 个 U 级名额；`deficit = max(0, U−c)`、`surplus = max(0, c−U)`，恒有 Σdeficit == Σsurplus
- `work_share = c_i / Σc`（water-filling，各设备同时完工）；`drop_below` 可选剔除弱设备后重算 U（Prima.cpp/Halda 结论）
- 新只读 MCP 工具 `pf_cluster_plan`（不联网、不依赖应用在跑）；`tests/py/test_mcp_cluster_plan.py` 6 条
- `test_mcp_server.py` 默认只读工具数 14 → 15
- 全量 pytest **428 passed**（venv Python 3.13.0，`logs/pytest-v016-cluster-20261216.log`）
- 另：D: 外置盘已恢复（`Get-PSDrive` 可见 2.19 TB 已用 / 809 GB 空闲），venv 恢复可用

### 修复：MCP 本地推理把超窗/连接重置翻成结构化错误（2026-12-16 07:2x）

实测 llama-server 的 400 响应体带 `type:"exceed_context_size_error"`、`n_prompt_tokens`、`n_ctx`
（prompt 8302 tokens > 8192 时），但 `_execute_local_chat` 之前只回 `raw[:500]`，
调用方分不出"超窗"还是"模型挂了"。新增 `_llama_error_fields()`：
- `error_type` / `n_prompt_tokens` / `n_ctx` / `hint`（告诉调用方缩到 n_ctx 以内，或调大预设 c）
- `ConnectionResetError` 等 → `error_type:"connection_reset"` + hint（先调 pf_model_ensure）
- `_execute_local_chat` / `_execute_bench` 都接上；`tests/py/test_mcp_local_chat.py` 加 2 条
全量 pytest **422 passed**（沙箱 Python3.13 + PYTHONPATH=venv site-packages；见
`docs/incident-d-usb-drop-20261216-0657.md` —— 本轮 D: 外置 USB 硬盘掉线，venv 暂时不可用）。

### 事故：D: 外置 USB 硬盘 06:57:16 掉线（非代码问题）

盘体枚举仍在（`Win32_DiskDrive` 磁盘 1 `Generic External SCSI Disk Device`）但 Size=0；
Python 0xc0000006 崩溃、router 报"模型文件都不存在"、venv python exit 103 都由它引起。
preset 已从备份还原；`bench-parallel.py` 的 parallel=2 数据被打断；**待物理重插**。
详见 `docs/incident-d-usb-drop-20261216-0657.md` 与错误库 104。

### 实测结论：投机解码在 8 GB 卡上是负收益（2026-12-16 02:31）

拿同族 draft（Qwen3-0.6B-Q8_0，610 MB）配 Qwen3-8B-Q4_K_M，5 轮取中位：

| 变体 | 中位 tok/s | draft 接受率 |
|---|---|---|
| draft 关 | 45.38 | — |
| draft 开 | 21.90 | 22.9%（164/715） |

**净变化 −51.7%**，所以 `-DraftModel` 保持默认关闭，只在显存 ≥12 GB 或接受率实测
>45% 的场合再试。另外记一条踩坑：只给 `--spec-draft-model` 不生效，build 12032 必须
同时给 `--spec-type draft-simple`；跨族 draft（Qwen2.5 配 Qwen3）会被直接拒绝
（`the target and draft vocab are not compatible`）。

### 修复：干净环境验收连过四轮才 PASS 的四个真因（Day5，2026-12-16 02:42 PASS）

1. **发版包只装 exe 不装内核** → 解压后 `kernel_alive:false`。已在 `build_update_package.py`
   里带上 `versions/current.json` + `versions/<slot>/**` + `tools/**`，`verify()` 里硬断言。
2. **全机单实例锁** → 验收和已装实例互斥，"已有实例在运行，退出"。互斥体名加
   `POWERFOCUS_INSTANCE_ID` 命名空间（默认行为不变）。
3. **`taskkill` 不在 PATH** → 验收脚本里的"杀进程"三轮全是空转，报"剩余进程 2、端口仍响应"。
   本机 PATH 被裁到连 `C:\Windows\System32` 都没有，`powershell`/`pwsh`/`nvidia-smi`/`taskkill`
   全部必须写绝对路径。
4. **健康接口先于内核就绪返回** → 4.6 s 拿到 `app=ok` 但 `kernel_alive:false`，被误判成缺陷。
   验收改为等 `ready && kernel_alive`（实测 12.6 s 才真就绪）。

顺带：`server._pwsh()` 在 `shutil.which` 全落空时回退 `System32\WindowsPowerShell\v1.0\powershell.exe`，
避免陌生人机器（PATH 被裁）起不了内核。**最终成绩：解压→起服务 6.6 s、内核就绪 12.6 s、
MCP 25 个工具、杀进程后端口释放、目录删净、不留计划任务与 Run 项 → PASS。**

### 新增：引擎自愈、取端并行化、投机解码参数、自带内核的发版包（v0.16.0 实测）

- `pf_model_ensure` **引擎自愈**：发现 `llama-server.exe` 被改名成
  `*.disabled_by_train_*` 时，先判断训练在不在跑——没训练在跑就自动改名恢复并继续拉起
  （`repair.ok=true`），训练在跑就明确拒绝并说明"不跟训练抢显存"（`repair.skipped=true`）。
  新增 `repair_engine` 显式开关覆盖。5 种情形有测试（`tests/py/test_mcp_engine_repair.py`）。
- **取端提速**：`_probe_model_servers` 改并行探测 + 15 s 命中缓存 + 起停即失效。
  实测同一动作 **6.15 s → 0.05 s**（8080 被别的服务占着时，顺序探测每次白等 2.5 s 超时，
  而 ensure 与 `_warm_model` 各探一遍）。
- **投机解码**：`tools/model-router.ps1` 支持 `-DraftModel/-DraftNMax/-DraftNgl`，
  映射到 build 12032 的新参数 `--spec-draft-model/--spec-draft-n-max/--spec-draft-ngl`
  （旧的 `--draft/--draft-max` 已被 llama.cpp 废弃）。
- **发版包自带内核**：`build_update_package.py` 把 `versions/<slot>`、`tools/`、
  `config/inference.example.json` 打进 ZIP，并硬校验"缺内核就打包失败"。
  修补原因：干净环境实测解压启动后 `kernel_alive=false`、`ready=false`——只装 exe 的包是半死的。
- 新增三个可复跑的验收工具：`tools/e2e-ensure.py`（MCP 拉起→真实推理→快速路径）、
  `tools/bench-draft.py`（投机解码 A/B，支持 `--wait-free` 等 GPU 空窗）、
  `tools/accept-clean-env.py`（干净目录+独立 LOCALAPPDATA 的全流程验收）、
  `tools/soak.py`（只读长稳监测，含驱动复位计数）。
- `_training_active()` / `_ps_exe()`：这台机器 PATH 里没有 `powershell`/`pwsh`，
  子进程必须走绝对路径，否则训练检测永远返回"查不到"。

### 新增：pf_chat（本地）在 MCP 内直连 + pf_bench 性能基准

- `pf_chat` 的 `target=local` 改由 MCP 自己完成：探测本机哪个端口真在服务模型
  （带 `.model_key` 校验 `/v1/models`），然后直连 `/v1/chat/completions`。
  **不再依赖桌面应用的端口配置**——应用里 `LLAMA_BASE` 缺省指 8080，而 8080
  这台机器上被 DeepSeek Harness 占着，走应用层会打错目标。
- `pf_chat` 新增 `port` / `model` / `max_tokens` / `temperature`；正文被思考挤空时
  回 `hint` 提示加大 `max_tokens`，不再让调用方以为推理失败。
- 新增 `pf_bench`：同一 prompt 跑 1~10 轮，量 tokens/s、耗时、prompt/completion token。
  这是"性能调到极致"的度量工具——改完 gpu layers / ctx / batch 用它前后对比。
  - 先热身一轮，**冷启动单独记 `cold_start_sec`**。踩过的坑：不分离会把
    llama.cpp 的懒加载算进吞吐，同一模型测出 1.75 tok/s，而热态其实 36~48 tok/s。
  - 某轮耗时超过中位数 3 倍，标 `suspect_reload`（几乎一定是模型被驱逐重载），
    不让这种数字被悄悄平均掉。

### 新增：pf_model_load 的 warm（模型真正进显存才算加载完）

llama.cpp router 是懒加载：拉起 router 只要 3~4 秒，模型权重等第一次请求才读进显存。
`pf_model_load` 因此补一次 `max_tokens=1` 的预热请求：

- `warm` 缺省 `true`，返回 `resident` / `warmup_sec`；预热失败不把整个 load 判成失败，
  而是带 `warmup_error` 如实说明"能用但没热"。
- 实测（RTX 5060 8GB / Qwen3-8B Q4_K_M）：`start_router` 3.9s → 预热 8.8s，
  `pf_model_load(warm=true)` 端到端 12.7s；之后热态 **36~48 tok/s**。

### MCP：模型生命周期与场景的语义化工具（AI 不点界面即可加载/卸载模型）

补齐"完全 MCP 形态"里最关键的缺口：此前 20 个工具能查状态、能调优先级、能管规则，
但**没法让 AI 自己把模型加载起来**——只能人去点界面或敲 `pf load`。

- 新增 `pf_model_load`（直连 `start_router`）：加载模型并起推理服务；成功后返回
  `endpoint`、`api_key_file`、`next` 三个字段，调用方不用猜地址、不用猜鉴权方式。
  内核默认只等 60s，本工具缺省给到 180s；MCP 侧调用超时缺省 300s。
- 新增 `pf_model_unload`（`stop_router`）：停服务并释放显存。
- 新增 `pf_scene_apply`（`apply_scene`）：把 `scene` 意图直接映射成内核动作，
  不必再用 `pf_run_command` 手拼 `action="apply_scene"`。
- 三个工具一律走 `Runtime.command_direct()`：这些能力本身在内核里跑，应用层只是
  转发器，而转发器的动作白名单编译在 exe 里（改源码不重打包不生效）。直连绕开中间层。
- `Runtime.command_direct()` 失败时补 `error` 字段，不再只给 `text` 让调用方自己翻。

### 修复：确认 nonce 被 `_timeout` 误伤

- `args_digest()` 改为排除下划线开头的执行参数。实测踩到的真问题：
  `pf_model_load` 首次调用不带 `_timeout`、确认时带了，指纹变化导致
  `nonce 与本次操作不匹配`，功能直接不可用。`_timeout` 只影响"等多久"，
  不改变"做什么"，本就不该进指纹。

### 实测数据（真实 stdio，真加载真推理）

`tools/mcp_model_e2e.py` 八步闭环：`tools/list` 22 个工具 → 查状态 → 加载
Qwen3-8B 到 18091（3.2s 返回）→ `/v1/models` 立即可列 → **真推理返回 token**
→ 卸载 → 端口释放。全部 PASS。

### pf 规则向导：不用手编 JSON 也能加/删/启用规则

- `pf rules add`：参数化建规则（`--process` / `--on-start` / `--cpu-gt` / `--action` /
  `--mode` / `--level` / `--until-cpu-lt` …），落盘前做结构校验，写完自动通知内核重载。
- **影响面预演**：写入前先算「这条规则现在会命中几个进程」并列出前 6 个。
  命中 ≥ 8 个直接中止，要求 `--force` 才写——实测 `--process ".+"` 命中 326 个进程被拦下，
  防止正则写宽把全机进程压了。
- 阈值翻译：`--cpu-gt 3` 会直接告诉你「3.0% 在这台 32 核机器上约等于吃满 0.97 核」，
  不用自己换算整机口径。
- `pf rules rm` / `pf rules templates` / `pf rules use`：删规则、列模板、一键启用模板。
- 拒绝不自洽的输入：规则名不合法、正则非法、既非 on_start 又没有任何判定条件——
  全部拒绝并给出中文原因，不写盘（退出码 2）。
- 新增 `tests/py/test_pf_rules_add.py` 25 项；实测 on_start + focus 让新进程
  2 秒内 Normal → AboveNormal，日志 `规则触发: … cpu=0%`。

### 规则引擎：新增 on_start（进程启动即生效）

- 此前所有规则都靠 CPU 采样判定，而新进程第一次采样必然是 0（增量要两次快照），
  再叠 `for_seconds`，等于新进程至少慢一拍才被管。`restrain-background-cpu` 实测
  对 TiWorker 是「起了一阵才压」。
- 新增 `when.on_start`：只认「这一轮刚出现的 PID」，不看 CPU/内存，也不必写
  `for_seconds`。必须同时写 `process_name`，否则引擎拒绝执行并记 WARN
  （防止一条 `on_start:true` 对所有新进程开火）。
- 仍强制过一遍保护条件（系统关键进程名 + 系统目录路径），on_start 不是免检通道。
- `SeenPids` 每轮清理已退出 PID，避免 PID 复用被误认成老进程致 on_start 永不触发。
- 实测：新起 node 进程，**2 秒内**优先级 Normal → BelowNormal，日志 `cpu=0%`，
  证明完全不依赖采样。引擎测试 33 → **35 项**。
- `rules.json` 加两条 `enabled:false` 模板：下载/同步类启动即压制、游戏启动即提升。

### 规则引擎：抖动、空转、还原失效三处修复

- `until.for_seconds` 之前被完全忽略：条件一瞬间满足就还原，导致优先级
  「提升→打回」反复。`inference-godmode` 历史累计触发 **1500 次**，
  实测 30 秒内抖 15 次。现在必须连续满足才还原。
- 没有 `process_name` 的通用规则只检查 `$targets[0]`（`Get-Process` 的第一个元素，
  通常是个静止进程），`restrain-background-cpu` **历史触发 0 次**。现在按 CPU
  降序取候选、逐进程判定。
- 还原判定原先绑在候选集里，进程负载掉到 0 后掉出「CPU 前 12 名」就永远等不到
  还原（实测卡在 BelowNormal 34 秒）。现在触发与还原解耦。
- `restrain-background-cpu` 的 `cpu_gt_pct` 由 25 改为 2：阈值是**整机口径**，
  32 核机器上 3.1 约为吃满 1 核，25 需要 8 个满核，单进程不可能达到。
  口径已写进 `rules.json` 的 `_说明`。
- CPU 采样改为一次快照批量计算：361 个进程 **14ms**（旧实现每条规则对每个
  进程各调一次 `Get-Process`，约 700 次/2 秒）。
- 新增 `tests/ps/test_rules_engine.ps1`（22 项，注入式，不碰真实进程）与
  `pf rules [show|start|stop|reload]` 管理入口。

### 训练接管不再依赖界面

- 新增 `mcp/powerfocus_mcp/train.py`：训练接管逻辑（预演 / 生效 / 还原）独立成层，
  命令行 `pf train` 与 MCP `pf_train_takeover` 共用一份实现，避免两套逻辑漂移。
- 直连通道补齐 `/api/train/takeover`、`/api/train/status`：桌面应用未运行时，
  AI 客户端仍可接管训练进程（`focus godmode` + 优先级 + IO + 内存修剪 + 内存守卫 + 解除网络限速）。
- 记录 `guard_preexisting`：内存守卫本就在运行时，释放不会误停别人的守卫。
- 新增 `tools/pf.cmd` 并接入用户 PATH，任意终端可直接敲 `pf`；PATH 改动前已备份。
- 新增 `tests/py/test_train.py`（14 项）与 `tools/mcp_train_smoke.py`（真实进程端到端）。

### 模型服务：端口同源、显存守门、认对进程

- **修**：`lib/rollback.ps1` 的 `Get-LlamaServerProcess` 旧实现按「谁监听 8080」认 llama-server，
  实测会把占着 8080 的 DeepSeek Harness 当成模型服务，导致回滚记录写错进程、
  后续可能误改无关软件。改为**按进程名认身份、端口只做校验**，认不出一律返回空。
- **修**：端口三处不一致——内核读 `POWERFOCUS_LLAMA_PORT`，`model-router.ps1` 写死 8080，
  旧识别代码也写死 8080。现统一：路由器默认跟随环境变量，内核 `start_router`/`stop_router`
  显式下发端口，不再让子脚本回落默认值撞车。实测默认端口 18090，8080 保持被其他程序占用不受影响。
- **加**：router 启动增加 `--models-memory-margin`（默认 768 MiB）与 `--sleep-idle-seconds`（默认 600）。
  前者按显存预算驱逐 LRU，防 8GB 卡「看似加载成功、实际溢出到内存、tps 骤降」；
  后者空闲自动卸载，不跑模型时不白占显存。两项均经 `llama-server --help` 确认本机 build 12032 支持。
  实测：加载 Qwen3-8B 后显存余量守住 739 MiB，未溢出。

### MCP 可脱离界面独立运行（直连内核）

- 新增 `mcp/powerfocus_mcp/direct.py`：复刻应用侧文件总线协议（原子写、时间戳首行兼容、`ERROR:` 判失败），
  直接驱动内核，不经过 HTTP、不依赖桌面窗口。
- `Runtime.api()` 在探测不到 18080~18119 时自动降级直连；`pf_health` 用 `channel` 字段如实标注当前通道。
- 直连可用：`pf_health`、`pf_snapshot`、`pf_scenes`、`pf_processes`（tasklist 取样，无 CPU% 不造数）、
  `pf_run_command`（仍受动作白名单与 nonce 逐次确认约束）。
- 直连不可用的能力（模型、路由、安全扫描、审计、组件安装、训练接管）返回明确原因，不假装成功。
- 新增 `tests/py/test_mcp_direct.py`（14 项）与 `tools/mcp_smoke.py`（stdio 端到端冒烟）。

### 后续功能版本

- 基于 llama.cpp 原生 `fit-params` / `bench` 的多场景自动调参与可回滚模型档案；本轮明确只统一现有应用与依赖，不把尚未实装的功能写成已完成。

## 仓库发布（唯一对外版本真源）

### [0.14.0] - 2026-12-14

#### 智能体化与界面信息架构

- 内置智能体从「只给建议」升级为**可自主执行**：新增 `accelerate` / `focus_process` / `control_router` 三个动作工具，请求可带 `autonomy` 开关；开启后直接经总线执行可逆动作（清理内存、切电源方案、聚焦进程、启停模型服务），每一步写入审计；破坏性动作（结束进程、压力测试）仍不暴露给模型。
- 动作执行结果回灌对话：步骤行显示 `✓` 与中文摘要（如「清理内存 ✓：释放物理内存约 6038 MB」），`/api/agent` 返回值新增 `executed` 列表。
- 修复快照采样未启动的真 bug：此前只有 `main.py` 路径启动后台采样线程，直接用 uvicorn 跑 `server:app` 时 `/api/snapshot` 与 MCP `pf_snapshot` 长期返回 0。改为 `startup` 事件幂等启动。
- 修复本地模型调用缺 `model` 参数：新增 `local_model_name()`（环境变量优先，否则按 qwen3 / qwen2.5 / llama3.2 / gemma2 前缀挑选并排除嵌入模型），`/api/agent` 与 `/api/chat` 的本地分支都显式传模型名；无可用模型时返回 503 并写明原因。
- 界面一级入口收敛为 **对话 / 首页 / 调度 / 模型**，安全、引导自检、日志、设置、关于收进「维护」折叠组；对话页成为默认首页，目标默认「本地模型」（云端 key 当前不可用）。
- 不在应用进程内重复实现 MCP：沿用仓库独立发行物 `mcp/powerfocus_mcp`（stdio、零第三方依赖、12 个只读工具 + 写操作需 nonce 逐次确认），`/api/mcp/status` 只回版本与启动命令等元数据，供界面展示与外部客户端接入。
- 测试：Python 278 项、前端 38 项全绿。

### [0.13.0] - 2026-12-13

#### 本轮成套同步

- 修复网页与 MCP `/api/boost` 的契约断裂：HTTP `mode=dry_run/apply` 现在显式转换为内核布尔 `apply`，非法模式返回 400；新增 3 个总线参数回归测试。
- 新增 `tools/Resolve-InferenceEngine.ps1` 与 `config/inference.example.json`：引擎和默认模型路径按环境变量、本机私有配置、公开示例解析；模型路由、校准、统一内存模块和开发检查共用同一定位器。llama.cpp 本轮保持实测 b12032。
- `calibrate-models.ps1` 从 v2/v3 旧目录切换到 `versions/current.json`；固定个人模型矩阵和外部看门狗的 `calibrate-vram.ps1` 归入历史实验，不冒充通用自动调参。`dev-check.ps1` 同步当前内核、心跳、锁与 MCP 路径，并修正把测试文件误报为心跳泄漏的问题。
- v0.12/v0.13 一次性补丁、旧模型录入和固定个人目录的实验脚本已原样归入 `archive/legacy-tools-2026-12-12/`；通用 GGUF 扫描器改为显式传根目录，不再默认扫描全盘或写旧 v3 目录。
- 主应用、MCP、安装器与 EXE 旁侧 `VERSION.json` 对齐 0.13.0；MCP 默认只读工具实为 12 个（新增 `pf_train_status`），写工具包含需逐次确认的 `pf_train_takeover`。新增统一 MCP ZIP 打包器，过滤缓存并校验包内版本。
- 第三方许可证与 CycloneDX 1.7 SBOM 按 41 项实装依赖重建；生成器清理过期许可证、同步第三方声明，并拒绝 lock 漂移和缺附件。dist 许可证目录改为整批重建，不再残留旧版本全文。
- 打包严格跟随当前内核指针，缺少组件即失败，不再回退旧版本；新增 `tools/check_release.py` 作为版本、内核、公开配置和已装依赖的一致性门禁。
- 运行时、测试与构建依赖统一升级并重新锁定；Starlette TestClient 使用其新支持的 `httpx2`，应用运行时 HTTP 仍使用 httpx。
- GitHub Actions 升级到经官方 tag 核验的 checkout v5.1.0 / setup-python v6.3.0（SHA 固定）；Release 改为测试、构建、打包全部完成后一次发布，移除 EXE `continue-on-error` 和并行发布竞态。
- 历史 2026-11-05 验收记录已移至 MANIFEST 的 `validation_history`，不再冒充本轮结果；本轮验证结果见下方“验证”。

#### 自动更新闭环

- 新增严格 SemVer 的更新检查、受控下载状态和打包 EXE 专用安装交接。网页只提交 Release 与确认标记，下载 URL、资产名、大小及 SHA-256 均由服务端从固定 GitHub 仓库 API 重新取得；禁止降级、任意 URL 和源码形态自替换。
- 自动更新包固定为 `PowerFocus-vX.Y.Z-win-x64.zip`，必须具有 GitHub Release 官方 `digest=sha256:...`。下载与安装前均复核大小、ZIP 哈希、路径穿越、重复/未知条目、包内清单、应用哈希、版本与许可证/SBOM；缓存复用和安装交接也不能绕过校验。
- 新增复制到用户数据目录运行的独立 `updater.ps1`：等待主应用退出后背份并替换 EXE 与成套附件，启动新版并验证真实 `/api/health`；启动失败、超时或版本不符时，结束本轮新启动的进程树、恢复旧版并重新检查健康。
- 关于页新增“下载并安装”、确认说明、重复操作锁和上次更新结果。接口返回“更新程序已接管”而非谎报安装完成；更新成功与回滚恢复均落盘。
- 构建脚本同批生成独立 EXE、更新 ZIP、MCP ZIP、SBOM、许可证与统一 SHA256 清单；CI/Release 门禁拒绝缺包、版本漂移、包内 EXE 哈希不一致和缺许可证全文。
- 当前信任边界是 GitHub 官方摘要＋SHA-256＋包内清单完整性校验，尚未配置 Authenticode 发布者签名，不能称为厂商签名验证。

#### 界面信息架构（2026-12-13）

- 一级导航由 8 个平级页 + 场景页收敛为 4 个主项（首页 / 调度 / 模型 / 安全）加默认收起的「维护」组（组件自检 / 运行日志 / 设置 / 关于与更新）；场景卡片并入调度页，不再单占一页。取舍依据见 `docs/UI_INFORMATION_ARCHITECTURE.md`。
- 首页新增「建议下一步」可点动作条（内核离线 / 内存吃紧 / 未载入模型），按内容签名去重，轮询不重绘；没事时明确写「不需要额外操作」。
- 模型页新增「OpenAI 兼容端点」卡片与一键复制，任何 OpenAI 兼容客户端可直连本机 llama-server；本应用 `/api/*` 的令牌鉴权不变。
- 加速方案补充「先出方案再执行」的说明，避免被误解为自动超频。
- 页脚新增版本号与「检查更新」入口。
- 新增 `E2b` 前端契约测试，固化侧栏顺序、维护组默认收起、场景归属与四个关键节点存在性。
- 同类软件与本地加速的第二轮调查结论见 `docs/LOCAL_INFERENCE_LANDSCAPE.md`；KV 缓存量化、Flash Attention 开关、per-model 加载档案仍未实装，不写进本轮已完成项。

#### 界面语言重写（2026-12-13，v3.1「安静工作台」）

- 换掉 v3「暖木工作台」视觉：米白底 + 陶土橙 + 面板全描边，改为中性灰底、单一蓝色强调、无面板描边、靠 1px 细线与背景阶分层。依据是 Ollama 桌面版（零描边、单一强调、大留白）与 LM Studio（窄栏 + 顶部状态 + 内容单列）的实际界面。
- 顶栏从「仪表盘」降级为「状态行」：CPU / 内存只留小字数值加 44px 细条，不再占据视线；状态点从胶囊底色改为纯文字加圆点。
- KPI 四张卡合并为一条横排数据带，用细线分隔；首页资源 TOP 8 删掉八条彩色进度线（会变成假图表），只保留名称与数值，CPU 高亮阈值从 20% 提到「满一个核」（≥100%），橙色只在真正吃满核心时出现。
- 面板标题改为小号字重色，按钮默认无底色无边框、只有主操作实底；场景卡内的「套用场景」不再抢强调色，卡片本身才是可点区域。
- 表单标签顶对齐、输入框限宽 460px；文本域旁边的标签不再垂直居中。
- 模型页对话区高度改为 `min(52vh, 520px)` 并修掉 `flex:1` 覆盖 `height` 导致的塌缩。
- `theme-init.js` 支持 `?theme=light|dark`，仅用于截图与固定展示，正常使用仍按「本地选择 > 系统偏好」。
- 前端 82 项回归与全量 `PASS 19 / FAIL 0` 均通过；仍以真实 EXE 的服务端页面在 Chromium 渲染核对，宿主 WebView2 窗口截图黑屏问题未解决，不作为视觉验收证据。

#### 内置智能体（2026-12-13）

- 模型页的对话区新增「聊天 / 智能体」切换。智能体不是普通聊天：模型可以真的读这台机器——整机快照、进程占用、本地模型路由、调度场景、最近审计，然后带着真实数字回答。
- 写入边界写死在代码里（`app/agent.py`，新增 `tests/py/test_agent.py` 5 项）：只读工具自动执行；任何改动系统的动作只能 `propose_action` 登记成建议，界面渲染成卡片，用户点「执行」才走既有 `/api/command` 白名单。`kill_process` / `stress_process` 既不在工具表也不在建议枚举里，模型无法提出。
- 工具调用循环最多 5 轮、10 次调用，单个工具结果截断 4000 字符；模型不支持 `tools` 时自动降级为纯文本回答，并在界面如实标注「该模型不支持工具调用」。
- 界面用「步骤行」呈现它查了什么（如「读整机快照 · CPU 12.4% · 内存 42.5% · 进程 238 个」），不把整页数据糊进气泡；建议动作卡带动作名、目标与原因，执行后置灰。
- 本地后端识别：`8080` 返回的不是 JSON（实测被 DeepSeek Harness 占用）不再报「Expecting value」，改为在 `8080`（llama-server）与 `11434`（Ollama）之间自动挑选真正能返回模型列表的一方；两者都没响应时 `/api/agent` 返回 503 并写明原因，`/api/chat` 同样改用识别结果。
- 对话区补空状态文案（聊天 / 智能体各一句），模型回答改为无气泡贴左排版，用户消息保留气泡。
- 前端新增 H1/H2 契约测试（切换控件存在、动作按钮复用 `runCommand`、破坏性动作不得出现在智能体入口），回归 84 项全过。

#### 应用化补齐（2026-11-26，带回归）

- **版本真源统一**：新增 `product/v1.00/app/version.py` 单一真源（环境变量 → 旁侧 VERSION.json → git describe → `dev`）；`/api/health` 与窗口标题改接真源，同时回报 release 版本、内部槽与内核版本，不再三处分裂。
- **关于页 + 更新检查基础能力**：`/api/about` 展示版本/槽/内核/Python/许可与外链；`/api/update-check` 初版只对比 GitHub Release tag。后续已在本发布候选中升级为上述受控下载、独立安装、健康检查与失败回滚闭环；网络失败或无 Release 如实返回，不抛 500。
- **应用偏好**：`app/preferences.py` 落盘 `preferences.json`，覆盖开机自启（HKCU 运行键）、关闭行为、刷新间隔（500–10000ms 钳制）、引导标记；损坏回退默认、未知键忽略、原子写。
- **首次引导**：未完成引导的新用户进入时弹 4 步浮层（认识面板 → 选目标 → 接本地模型 → 安全基线），可跳过；完成/跳过后落 `onboarded`，标记失败不阻断使用。
- **日志与配置导出**：`/api/export/logs` 汇总运行日志为纯文本下载；`/api/export/config` 备份非敏感配置并显式剥离 `api_key`（密钥在 DPAPI 库内，不参与备份）。
- **总览本地模型优先**：总览 verdict 下新增模型卡（已载入数量、模型名、显存、内核在线三态），通用 CPU/内存 KPI 下移为辅助行。
- **系统托盘（本轮降级）**：pywebview 6.2.1 无原生托盘 API，pythonnet 双消息循环长稳未验证；`close_action` 枚举保留 `tray`，前端该项禁用并标注下一版接入，本轮关闭行为只落地 `exit`。详见 `docs/roadmap.md`。

#### 验证

- 更新器加入后完整离线套件 `PASS 19 / FAIL 0`；显式加入真实进程级更新测试的正式入口 `PASS 20 / FAIL 0`。185 个 PowerShell 文件语法、273 项 pytest、前端 35+46 项及其余行为组全部通过。
- 进程级测试通过生产 `prepare_apply` 交接：正常升级 `v0.1.0/old → v0.2.0/new` 且更新器退出码 0；坏新版退出码 23 后 `rolled_back=true`、`rollback_healthy=true`，旧 EXE、附件和健康接口均恢复。
- 新 EXE：20,627,445 字节，SHA256 `3758959b2c2e905bfe60e6a819f8668195b737818e21e9507447b8984d0de81f`；实机 `/api/health` 返回 `v0.13.0 / v1.00 / v0.13 / ready=true / frozen=true`。
- 自动更新 ZIP：20,481,367 字节，SHA256 `9e4209912af045fb6b74d0df6c2f06bfce0d991d8bd6fd7ad7a21718b4cdb891`；发布门禁确认包内 EXE 与 dist 主程序为同一构建。
- MCP ZIP：36,433 字节，SHA256 `146e123f82adeba08df4172d3b35ec13bde2ab0157627e77adf8f092620ca8b8`；默认只读工具实测 12 个。SBOM 为 CycloneDX 1.7 / 41 项。
- `pip check` 通过、`pip list --outdated=[]`、Ruff 与 Python/JavaScript/PowerShell 语法检查通过。完整校验值见 dist `SHA256SUMS.txt`。
- 未做：真实 UI 视觉验收、真实 GitHub Release 在线升级、Authenticode 发布者签名、llama.cpp 升级与模型全量重测、自动调参。GitHub 远端发布状态以最终验收记录为准。

#### 已知待办（如实列出，避免误判完成度）

- 应用内每日自动扫描调度器（`run_scheduled_loop()`）已实现，但尚未随主进程常驻启动。
- 模拟进度条只存在于 `versions/*/prototype` 演示页（页面自标「仍是模拟」）；产品版前端无该按钮，安全扫描走 `/api/security/scan` 真实路由。
- 安全态势 API 已实装 `/api/security`、`/api/security/scan`、`/api/security/scan/status`（无 501 占位）；剩余是前端展示细节未打磨。
- KVRT 下载源为 `latest` 直链（未锁定具体版本）；Node.js 已锁定版本 + SHA256。
- `server.py` 剩余模块拆分（`processes.py` / `nlp.py` / `llm_proxy.py`，目标 900 行内）、
  结构化回执 `{ok, ts, payload}`、模型路径改相对解析、端口集中注入、exe 冒烟测试与覆盖率门槛
  （见 `docs/engineering-audit.md` 路线图；第二批只完成总线分层、幂等 id、端口与就绪判定）。

#### 双专家审查后明确未修的安全项（本轮不假装完成）

红队视角攻防审计与 Bug 猎手共提交 14 + 30 条发现，本轮只落地与 MCP 发行物直接相关的 P0。
以下保持开放状态，需单独排期或产品授权：

- **F4**：内核命令总线本身无认证，任何能写 `commands/in` 的本地进程都能驱动内核
  （需改约 2000 行 PowerShell 内核，且涉及 stable 指针，不擅自切）。
- **F3**：`/api/health` 在限流豁免集合内；**F7**：KVRT 验签与执行之间存在 TOCTOU，执行前应重验并重算 SHA256。
- **F8**：`dependency_bootstrap.py` 的同意令牌是源码可读的硬编码常量。
- **F10**：部分写操作未进审计日志；**F13**：exe 未做 Authenticode 签名（需证书决策）。
- **B7/B8/B9/B11/B12/B13** 等 P1/P2 级并发与参数校验细节，见审查记录。

### [0.12.0] - 2026-11-15

按 `docs/VERSION_POLICY.md` 判定为 **MINOR（功能版本）**：新增向后兼容的能力与接口，
老用法全部继续有效。内核线随本版转为 v0.13（stable）。

### 新增（主应用）

- **温度采集落盘**（`product/v1.00/app/temp_log.py`）：优先 LibreHardwareMonitorLib
  （pythonnet，经 `POWERFOCUS_LHM_DIR` 指定库目录），GPU 失败时退回 `nvidia-smi`，
  CPU 无法兜底时如实置空、不填假值；按天落盘 `temp-YYYYMMDD.jsonl`，内存维护本次
  运行峰值并在启动时扫描历史峰值；新增只读接口 `GET /api/temp`（走既有令牌鉴权）。
- **真实病毒扫描 API**（KVRT 链路）：`POST /api/security/scan`（后台执行；
  `process_level>0` 处置必须显式 `disinfect_confirm=yes`）、
  `GET /api/security/scan/status`（进度与结果轮询）。

### 新增（MCP 发行物，版本对齐 0.12.0）

- 新增高危工具 `pf_security_scan`（双重开关：`POWERFOCUS_MCP_ALLOW_WRITE=1`
  + 一次性确认 nonce；默认 `process_level=0` 只报告不处置）。
- 新增只读工具 `pf_security_scan_status`。默认只读工具由 10 个变 11 个。

### 内核（versions/，指针 `current.json` → v0.13）

- **v0.12（stable）**：进程价值判据重写——按可见窗口分级
  （`protect`/`active`/`busy`/`visible`/`idle`），TCP 连接不再算「在用」；
  **清场永不杀进程**，改为优先级 + EcoQoS + 工作集换出，释放时完整还原。
- **v0.13（stable）**：配套应用声明机制（`companion-apps.json`）——用户声明
  「正在使用」的应用按父子链整组 protect 不压不杀。依据：CPU/IO/TCP/窗口四个信号
  在实测中全部判不准「在用」（覆盖 41 个 PID 的实测数据，见 `docs/` 盘点文档）。
  修复 `$pid` 只读自动变量被当循环变量的问题。
- `new-version.ps1` 不再复制 `engines/`（运行时引擎走 `app_paths.data_root()`，
  版本目录内的 `engines\` 是历史遗留）；版本工具支持 `.py` 与 `prototype`。

### 修复（主应用）

- **打包组件错位**（关键）：`build.ps1` 此前写死 `versions\v0.10`，导致每次打包都把
  4 个 Python 组件的**旧副本**塞进 exe——内核指针已指到新版本、exe 里跑的却是旧组件。
  现改为跟随 `versions\current.json` 指针，指针缺失时回退到含组件的最高版本目录。
- **内核拉起启动竞态**：`main.py` 原实现硬等 10 秒，磁盘繁忙/杀软扫描的机器上会误判
  「内核未响应」；改为指数退避 + 内核进程存活检查，总上限 90 秒，内核提前崩溃立即报错。
- **72 个 `.ps1` 文件 BOM 编码统一**（UTF-8 BOM，消除 5.1 下中文注释乱码）。

### 文档

- 新增 12 篇盘点/实测文档（进程判据重写、整机实测、能力台账、版本台账、
  行业共识对照、硬编码盘点、统一内存接线、温度落盘、IO 判据、内核逐版真改、
  复用底账、v0.11 转正式版记录），另附 benchmark 证据 JSON。

### 验证

`pytest` **113 passed**（新增 9 例：安全扫描接口 + 温度模块）；`ruff` 0 错误；
`py_compile` 全部目标通过；关键 JSON 契约（`mcp/VERSION.json`、`current.json`、
`MANIFEST.json`×3）解析通过；改动过的关键 `.ps1` 语法 0 错误。
- exe：Release 附件 `PowerFocus-v0.12.0-x64.exe` 由 CI（windows-latest runner）
  构建并上传，其字节数与 SHA256 由流水线写入该 Release 说明供下载者校验。
- 本机构建副本（同源码、PyInstaller 非可复现构建，与 CI 产物二进制略有差异属正常）：
  **20,475,707 字节**，SHA256
  `bcbf0b40d6227bfc46d993a4fcfa00e30d6090c2cd1e0acb8101cc5cb5cb91d8`
  （打包组件目录 = `versions\v0.13`，2026-11-15）。
- `PowerFocus-MCP-v0.12.0.zip` — 由 CI 从 `mcp/` 打包，作为 Release 独立附件。

### 明确不入库

- `tools/lhm-lib/`（LibreHardwareMonitor v0.9.6 第三方库副本，运行时依赖；
  用户按 `docs/温度落盘-2026-11-15.md` 从官方 Release 自行下载）。
- `marketing/douyin/video_hy4/`（59.7 MB 素材工程，非发行物）。

### [0.11.1] - 2026-11-14

按 `docs/VERSION_POLICY.md` 判定为 **PATCH**：无新功能，纯缺陷修复 + 通用化加固。
定位升级：从「开发机定制品」正式转向**通用应用**——任何电脑 / 服务器加载即可用。

### 修复（红队 F / Bug 猎手 B 编号延续 v0.11.0 审计）

- **F4 命令总线认证**：v0.09（stable）与 v0.10（dev）两代内核消费命令前校验
  `token == Get-AuthToken`，未认证命令回 `ERROR: 命令总线认证失败`；服务端 `BusClient`
  统一注入内核令牌，前端与 MCP 无感知。
- **F7 KVRT 验签 TOCTOU**：`run_scan()` 执行前在同一路径对象上重跑 `WinVerifyTrust`
  并重算 SHA256，与已验签记录比对，不通过即拒绝运行（换文件攻击闭环）。
- **F8 硬编码同意令牌**：删除源码可读常量，改为 `mint_consent(scope)` / `check_consent()`
  一次性令牌（TTL 120s、scope 绑定、用后即焚、错误 scope 尝试直接烧毁令牌）；
  服务端在 POST 内部现场签发并消费，令牌不出服务端、不进浏览器。
- **F3 health 限流**：`/api/health` 免鉴权但不再免限流，限流判定移到鉴权之前。
- **B21 chunked 绕过**：`BodyLimitMiddleware` 对无 `Content-Length` 请求按实际字节累计，
  超限直接 413（回归测试模拟 chunked 全链路）。
- **B22 限流器内存**：`RateLimiter` 每窗口期清扫整桶过期的 key，长期驻留不再无界增长。
- **B11** `/api/chat` `messages` 强制对象数组（≤50 条、每条 ≤32k），非法输入 400 不再 500。
- **B12** `/api/models` 对烂 `profiles`（list / 非 dict）容错，返回空列表不 500。
- **B13 超时契约**：前端 `runCommand` HTTP 预算按 `_timeout` 动态放大
  （`budgetMs = max(90s, _timeout+10s)`），180s 的 `start_router` 不再 90s 断连留孤儿回执。
- **B24** 云端测试失败不再回显上游响应正文。
- **B27** 云端 BASE_URL / 模型地址强制 loopback / https 白名单（`_cloud_url_ok`），
  堵 SSRF 与凭据外送面。
- **B7** 桌面日志 handler 竞态消除（启动时一次性挂 handler）；改 2MB×5 轮转。
- **B8** `wait_ready()` 连接在 finally 中关闭。
- **B9** `_maybe_gc()` 异常不再吞进静默，纳入审计。
- **B19/B20** `OpenProcess` 补 restype/argtypes（64 位句柄截断）；互斥量用
  `use_last_error=True` 正确判定 `ERROR_ALREADY_EXISTS`。
- **B23** 三套日志目录归一：`%LOCALAPPDATA%\PowerFocus\<槽>\logs\`。
- **B26** 配置路径回退统一走 `app_paths` 规则。
- **B28** `/api/health` 的 `kernel_alive` 现在反映内核回执通道真实探活。
- **B29** 删除第二条启动路径：`app/server.py` 开发入口统一走产品版 `serve_only()`。
- **B30 版本槽语义**：`app_paths` 的引擎槽常量与发布版本解耦并写明契约；
  `build.ps1` 的 pyinstaller 路径改为仓库相对解析；spec 文件绝对路径全部相对化。

### 通用化（新目标：任何电脑 / 服务器加载即可用）

- **模型预设三层查找**：`models-preset.local.ini`（本机私有，gitignore）→
  内核目录 local → 内置 `models-preset.ini`（模板）。
- **存在性过滤**：`model-router.ps1` 启动前按本机文件存在性过滤模型条目，
  换机后缺失条目自动跳过并提示，全部缺失时给出配置指引，而不是让 llama-server 启动失败。
- `tools/calibrate-vram.ps1` 去除全部 `E:\` 硬编码，支持 `LLAMA_SERVER_EXE` 环境变量覆盖。
- 全仓盘符扫描：项目代码（py / ps1 / ini / json / js / yml）零本机绝对路径残留。

### 验证

`pytest` **104 passed**（新增 15 例 v0.11.1 回归：F8 令牌 5 例 + B22 2 例 +
B21 2 例 + B11/B12/B13/B29/F3 守卫等）；`ruff` 0 错误；`py_compile` 10 目标；
pwsh 7 全仓 `.ps1` 语法 0 错误（含新增的 model-router 过滤逻辑四场景冒烟：
预设源查找 / 全存在复用 / 模拟换机全缺失报错 / 部分缺失过滤生成）。

**实机验证（新打包 exe）**：`frozen=true / kernel_alive=true / ready=true`；
F4 双向冒烟通过——带令牌命令 `ok=true`，直投无令牌命令回执
`ERROR: 命令总线认证失败：缺少或错误的内核授权令牌`。

### 发行物

- `PowerFocus-v0.11.1-x64.exe` — 20,457,037 字节，
  SHA256 `7dd5e1e7923e22378ff0cb1de7e14b7ec9e87eed35591cdc2f1f2ef8ebdf9c0b`。
  注意：投稿目录中的 `电脑算力调度中心.exe` 与本 Release 资产是**同一构建的不同文件名**
  （SHA256 完全一致，仅按发布渠道分别命名）。
- `PowerFocus-MCP-v0.11.1.zip` — 19,970 字节（版本对齐 0.11.1，包内 6 个文件：
  `VERSION.json` / `config.example.json` / `README.md` / `LICENSE` /
  `powerfocus_mcp/__init__.py` / `powerfocus_mcp/server.py`），
  SHA256 `8da64b985fef87d6cf5dc8858d0f5d95afff5610babeb5263c901400a4daf166`；
  相比首发包补入了随包 LICENSE（Apache-2.0）并修正包内版本字符串残留。

### [0.11.0] - 2026-11-14

按 `docs/VERSION_POLICY.md` 判定为 **MINOR**：新增向后兼容能力（MCP）并附带安全加固，
原有桌面端用法、配置与 API 不变。上一轮 `cfe0ffd`（第二批阶段一 + 开源治理）未单独发版，
其内容并入本版本，保证 tag 与 exe 源码一一对应。**本版本重新打包了 exe**
（20,450,312 字节，SHA256 `72f6bc871d79e1451ba21d170544df4493847b9315a151c7bb7dd02ee0e78a74`，
实机启动 `frozen=true / kernel_alive=true / port=18080`）。

#### 新增 · 可对标最新版本独立加载的 MCP 发行物

- 新增 `mcp/` 独立发行物：`VERSION.json`、`config.example.json`、`README.md`、
  `powerfocus_mcp/__init__.py` 与 `powerfocus_mcp/server.py`。零第三方依赖，
  仅 Python 3.10+ 标准库 + stdio JSON-RPC，任意 MCP 客户端加一段 `mcpServers` 配置即可加载。
- 协议默认 **MCP `2026-07-28`** 无状态核心：不要求握手、支持 `server/discover`、
  `tools/list` 按名排序并带 `ttlMs`/`cacheScope`；同时兼容 `2024-11-05`~`2025-06-18` 的
  `initialize` 握手（官方 12 个月弃用窗口）。
- **默认只读**：只暴露 10 个只读工具；写工具与安装类高危工具默认不出现在 `tools/list`，
  分别需 `POWERFOCUS_MCP_ALLOW_WRITE` / `POWERFOCUS_MCP_ALLOW_INSTALL` 显式开启。
- **一次性确认**：写工具首次调用返回 `resultType: "input_required"` 与短 TTL nonce，
  nonce 绑定工具与参数摘要、用后即失效，支持 `inputResponses` 重试；静态 `true` 不可用。
- **声明即白名单**：只转发 `inputSchema` 显式声明的参数，`token` / `idempotency_id`
  等字段无法从 AI 侧注入后端命令；所有调用写审计日志（只记参数键名，不记值/令牌）。
- 不再转发旧实现的 229 项 REA 逆向引擎能力；根目录旧 `mcp-server.py` 已标记
  `[DEPRECATED since v0.11.0]`，保留仅为历史兼容，不随 Release 分发。
- 每个 Release 附带独立的 `PowerFocus-MCP-v0.11.0.zip`，版本与主应用 tag 严格对齐。

#### 新增 · 版本规则

- `docs/VERSION_POLICY.md` 固化「小版本 = 小更新（PATCH）/ 功能版本（MINOR）/
  大版本 = 全面更新（MAJOR）」判定表、每次开发完成的 8 步发布闭环、
  MCP 发行物与主版本对齐规则、已发布版本索引。

#### P0 安全加固（代码实证，双专家审查交叉确认）

- **F1 · 令牌解耦**：`GET /` 免鉴权却把令牌注入首页 meta，而该令牌原本就是内核授权令牌
  `.auth_token`。现拆为 `_token()`（HTTP/UI 令牌，存 `%LOCALAPPDATA%\PowerFocus\http.token`）
  与 `_kernel_token()`（仅服务端内部注入命令对象，绝不进入 HTTP 响应）；
  `/api/command` 的授权/破坏性动作改注入内核令牌。
- **B2 · 并发首启**：`_token()` 改为进程内加锁 + `.tmp` → `os.replace` 原子写，
  12 线程并发不再产出多个不同令牌。
- **F2/F5 · 参数注入**：`/api/command` 主动丢弃客户端传入的 `token` 与 `idempotency_id`，
  幂等键一律由 `BusClient` 服务端生成。
- **B1 · 回执误判**：`versions/current.json` 指向的 **v0.09 stable** 此前仍是
  「时间戳首行 + `Set-Content` 非原子直写」，第一批只改了 dev 的 v0.10。
  现两代内核统一为「纯正文 + `.tmp` → `Move-Item -Force` 原子替换」；
  `BusClient.call()` 对空回执再等最多 3 轮，避免把稍后写入的 `ERROR` 判成成功。
- **B10 · 假绿测试**：`test_bus_call_timeout_cleans_input` 的 monkeypatch 打在
  `server.BUS_IN` 上，但 `BUS` 实例导入时已绑定真实目录，`tmp_path/in` 从未创建，
  断言恒真且每次跑测试都往 `versions/v0.09/commands/done/` 写孤儿回执。
  已改为隔离的 `BusClient` 实例 + 有效断言，并清理了 5 个历史孤儿回执。
- **B6 · 硬编码**：`resolve_pf_root()` 删除开发机绝对路径 `E:\PowerFocus` 兜底，
  改为环境变量 → 向上探测 → `%LOCALAPPDATA%` 回退。
- **畸形消息免疫**：新 MCP 对 `params` 非对象、空 method、非字典消息一律安全退化，
  主循环包异常且 `emit()` 可序列化兜底，不再出现旧实现「打崩 stdio 进程」的情况。

#### 第二批 · 架构收敛（阶段一）

- 新增 `product/v1.00/app/bus.py` 的 `BusClient`（目录/超时/轮询/幂等 id/回执消费/
  超时撤回/GC），`bus_receipt.py` 保持纯协议层，`server.bus_call()` 收敛为一行兼容包装。
- `main.find_port()` → `bind_port()`：socket 绑定并 listen 后全程持有，交给
  `uvicorn.Server.run(sockets=[sock])`，消除 TOCTOU；`wait_ready()` 改为 HTTP
  `GET /api/health` 等 200，而非 TCP 能连。
- 新增 `tests/py/test_bus.py` 6 例；`ci.yml` 的 `py_compile` 目标补 `bus.py` 与两个 MCP 模块。

#### 开源治理（并入本版本）

- 6 个运行态 `mem-guard.state.json` 从 git 索引移除（本地文件原样保留），`.gitignore` 补规则。
- `THIRD_PARTY_NOTICES.md` 更正与 exe 事实不符的表述，补齐 `requirements.lock.txt` 全部 37 项许可证归因。
- `v0.10.2` Release 补传 `LICENSE` 与 `THIRD_PARTY_NOTICES.md`；开启 GitHub 私密漏洞报告。
- 新增 `README_EN.md`；仓库补齐 12 个中性合规 topics 与 homepage。

#### 验证

- pytest **89 passed**（0.10.2 为 42；本版新增 `test_mcp_server.py` 31 例、
  `test_p0_hardening.py` 10 例、`test_bus.py` 6 例）。
- `ruff check` 0 错误；CI 清单的 10 个 Python 目标 `py_compile` 全部通过；
  pwsh 7 全仓 **150 个 `.ps1`** 语法 0 错误，两代内核分别 13208 / 13206 token、0 错误。
- 源码实机链路：`bind_port` → 预绑定 socket → `serve(port, sock)` → `wait_ready=True`
  → `/api/health` 200（`kernel_alive=true`）。
- MCP 端到端：无握手 `tools/call`、`server/discover`、确定性工具列表、
  nonce 两步确认与重放拒绝、参数白名单、畸形消息免疫均有用例覆盖。

#### 附件

`PowerFocus-v0.11.0-x64.exe`、`LICENSE`、`THIRD_PARTY_NOTICES.md`、
`PowerFocus-MCP-v0.11.0.zip`。

### [0.10.2] - 2026-11-14

四视角工程审计的第一批落地，详见 `docs/engineering-audit.md`。**本版本重新打包了 exe**
（20,446,612 字节，SHA256 `b110e829bc1074649f0239a551ebc1d98cfdb97286c488f913d2ee92cb2d3429`）。

#### 修复

- **P0 · 失败回执被当成功**：新增 `product/v1.00/app/bus_receipt.py` 协议层，`parse_receipt()` 识别 `ERROR:` 前缀并兼容旧版时间戳首行；内核回执改为纯正文，`/api/router` 的 `data` 不再因时间戳而恒为 `None`。
- **P0 · 文件总线可靠性**：命令改为 `.tmp` → `os.replace` 原子发布（内核 `-Filter *.json` 看不到半成品）；回执消费后立即清理，另加 10 分钟节流的过期回收（实测残留 72 个文件）。
- **P1 · 单实例静默退出**：第二个实例被互斥量挡下时弹出系统消息框；`CreateMutexW.restype` 设为 `c_void_p`，避免 64 位句柄被 ctypes 截断。
- **P1 · 版本真源**：本文件重写为单一真源，消除 `v1.00.0` 死链与前导零违规，明确 stable / dev 分期；`SECURITY.md` 私密报告渠道占位注释补实。

#### 工程

- **测试防线**：新增 `tests/py/test_bus_receipt.py`（9 例），pytest 总用例 33 → 42；另有端到端伪内核实证（ERROR → `ok=False`、回执清理、旧格式 JSON 可解析）。
- **CI 门禁**：新增 `ruff check`（此前只有 pyproject 配置没有强制），依赖改由 `requirements-ci.txt` + `requirements.lock.txt` 锁定，`on` 增加 `tags: ['v*']`，`py_compile` 目标补新模块。
- **依赖与治理**：新增 requirements 四件套、CODEOWNERS、dependabot、PR / Issue 模板。
- **验证**：pytest 42/42、ruff 0 错误、96 个 PowerShell 文件语法 0 错误、YAML 合法、新 exe 启动 `frozen=true / kernel_alive=true`。

### [0.10.1] - 2026-11-14

界面 v3「暖木工作台」。附件 20,442,721 字节，SHA256 `543c429ad225e07d6ec434ce41981c7e84d1ef65ec51cfe518a52fd5bc530cb8`。

- **深浅双主题**：token 化 94 个 `--pf-*` 变量，顶栏一键切换并持久化；浅色暖米白 `#FAF6F0`、深色 hue 32° 暖棕灰 `#221E19`、陶土橙单一强调色。
- **无障碍**：全部文字与状态色经 WCAG 2.1 AA 双人独立计算校验；状态色拆「图形轨 3:1 / 文字轨 4.5:1」；焦点环改 2px 实色 accent。
- **清退 v2 违规项**：渐变 logo、紫色第二强调色、10px 小字、无限呼吸动画。
- 新增 `design-tokens.css` / `theme-init.js`；`style.css` 全量改为 token 引用，类名体系不变，前端逻辑零结构改动。
- 设计系统规范与实机截图归档于 `docs/design-v3/`、`marketing/v3_live_*.png`。
- 本 tag 指向包含全部 v3 源码的 `5d98516`，是首个「源码与附件对齐」的发布版本。

### [0.10.0] - 2026-11-13

首个公开发布版本：界面 v2（Linear 风）、7 组件自检、KVRT 合规接入、用户手册与法律合规审查。
Release 附件于 11-14 同步替换为 v3 界面 exe，但该 tag 仍指向首次发布时的源码快照；
**源码与附件对齐的版本是 0.10.1 及其后版本**。

## 桌面端产品（代码目录 `product/v1.00`，非 SemVer 版本）

### v1.00 初始实现 - 2026-11-13

#### 新增

- 七页导航控制台（WebView2 单页应用）：总览 / 进程 / 场景 / 模型与对话 /
  安全态势 / 设置 / 日志。
- 进程调度操作：聚焦三档（温和 / 强制 / 极限）、优先级调整、内存回收（空闲工作集）、
  冻结恢复、终止（破坏性，需确认）。
- 自然语言指令与对话模式：中文指令离线规则解析优先，LLM 兜底；
  云端 API 直连（默认）与本地推理服务双通道，可在设置页切换；
  敏感命令（授权 / 撤销）永远不由 LLM 生成。
- 模型路由与场景预设（游戏 / 工作 / 全力等）一键切换。
- 组件自检接入主进程：启动时后台预热自检，前端新增「组件自检」页，
  下载 / 安装向导类操作需前端传入用户同意令牌，服务端不代填。
- 桌面快捷方式（`install.ps1`）与 PyInstaller 打包脚本，exe 内嵌项目图标。

#### 安全

- 安全基线：服务仅监听 `127.0.0.1`，接口需令牌访问；写操作全部走白名单动作，
  不允许任意命令透传；不操作 PPL 保护的系统进程。
- 模型凭据经 DPAPI 加密存储；破坏性操作二次确认且需本机 token。
- 0.11.0 起 HTTP/UI 令牌与内核授权令牌解耦，详见上文。

#### 修复

- 桌面端版本错位（入口层 / 文档层 / 图标）与历史遗留的重复桌面图标。

## 调度内核（`versions/` 迭代槽，非发布版本）

### 内核 v0.10（stage=dev，未切 current.json） - 2026-11-13

#### 新增

- 应用内安全扫描真实链路（`kvrt_bundle.py`）：经用户同意从卡巴斯基官方源下载 KVRT、
  纯 Python 验签（`WinVerifyTrust` + SHA256，零外部进程）、真实扫描、
  解析官方编码报告并落盘、应用内每日调度配置。已实测扫描 6,943 个对象。
- 多引擎适配层（`engine_adapters.py`）：统一接口识别并调用本机已装安全软件
  （KVRT / Microsoft Defender / 卡巴斯基 KES / ESET 等）；「识别 ≠ 可调用」，
  未经实测的引擎默认拒绝执行；调用遵循「只报告、不处置」边界。
- 启动依赖自检（`dependency_bootstrap.py`）：声明式组件清单（7 项）、
  默认只读自检、`install` 需用户同意令牌、官方源下载 + 哈希校验 + 安全解包
  （防路径穿越）、审计报告落盘；支持离线降级（`--offline`）。
- 卡巴斯基完整版（`vendor_installer` 模式）：只下载并验签官方在线安装器，
  启动官方向导需第二道用户同意令牌且不带任何静默参数，绝不代装。
- Node.js 按需补齐：官方源下载锁定版本（官方清单哈希 + 锁定 SHA256 双重校验），
  解包到应用目录，不修改系统 PATH。

#### 修复

- 运行态数据目录统一至 `%LOCALAPPDATA%\PowerFocus`（`app_paths.py`），
  历史目录只读兼容，不再写入程序目录。
- KVRT 报告解析按官方 stdout 与 XML 字段校准（修复把 `Detected: 0` 误报为 1 条威胁的问题）；
  修正 `-d` 参数连写触发帮助窗口挂起、下载进度污染 stdout、幂等跳过误判失败等问题。
- 2026-11-14：命令回执不再前置时间戳（服务端据此正确解析 JSON 与失败状态）。
- 2026-11-14（0.11.0）：回执改为 `.tmp` → 原子替换，避免服务端读到半截空文件。

### 内核 v0.09（stable，current.json 当前指向）及更早

- 2026-11-14（0.11.0）：同步修复回执格式 —— 去掉时间戳首行、改为原子替换。
  此前第一批只改了 dev 的 v0.10，本版本补齐当前真正生效的 stable 内核。
- 其余见 `versions/` 各版本目录内的 `README.md` / `MANIFEST.json`，以及根目录
  `DEVELOPMENT_LOG.md` 对应日期条目（2026-11-03 起）。

[Unreleased]: #unreleased
[0.10.0]: https://github.com/yang-yi-star/PowerFocus/releases/tag/v0.10.0
[0.10.1]: https://github.com/yang-yi-star/PowerFocus/releases/tag/v0.10.1
[0.10.2]: https://github.com/yang-yi-star/PowerFocus/releases/tag/v0.10.2
[0.11.0]: https://github.com/yang-yi-star/PowerFocus/releases/tag/v0.11.0

<!-- 仓库：yang-yi-star/PowerFocus（2026-11-13 上线） -->
