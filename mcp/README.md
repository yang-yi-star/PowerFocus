# PowerFocus MCP Server 0.16.1

让任何支持 MCP 的 AI 客户端（Claude、Cursor、VS Code、ChatGPT、各类 Agent）把
PowerFocus 识别成 MCP Server 并加载使用。

- **产品版本**：`0.16.1`，与主应用 Release `v0.16.1` 一致（规则见 `docs/VERSION_POLICY.md`）
- **工具规模**：默认 **17 个只读工具**；开启写权限后另有 **12 个写工具** + **1 个高危安装工具**（共 30）
- **协议版本**：默认 `2026-07-28`（无状态核心），兼容 `2025-06-18` / `2025-03-26` / `2024-11-05`
- **传输**：`stdio`，逐行 JSON-RPC 2.0
- **依赖**：**零第三方依赖**，仅 Python 3.10+ 标准库
- **前置**：桌面应用在线（走 HTTP，状态最全）；**应用没开也能用**——MCP 会直连内核
  文件总线，见第 5 节

## 1. 加载方式

把 `config.example.json` 里的 `mcpServers.powerfocus` 片段复制进你的客户端配置文件
（Claude Desktop 的 `claude_desktop_config.json`、Cursor 的 `mcp.json`、VS Code settings 等），
把 `<目录>` 换成实际路径：

```json
{
  "mcpServers": {
    "powerfocus": {
      "command": "python",
      "args": ["E:/PowerFocus/mcp/powerfocus_mcp/server.py"],
      "env": { "POWERFOCUS_ROOT": "E:/PowerFocus" }
    }
  }
}
```

客户端会以子进程方式拉起这个 server。不放心的话可以先手工验证：

```bash
echo '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python mcp/powerfocus_mcp/server.py
```

## 2. 与根目录旧 `mcp-server.py` 的区别

旧文件（2026-11-05，协议 `2024-11-05`）**保留但已标记弃用**，不建议再对外使用。

| 维度 | 旧 `mcp-server.py` | 本发行物 `mcp/` |
|---|---|---|
| 后端通道 | 直写 `commands/in` 命令总线，绕过全部 HTTP 鉴权 | 优先 HTTP（复用 `X-PF-Token`、白名单、限流）；应用不在时降级直连总线，**仍保留白名单与 nonce 确认**（见第 5 节） |
| 默认能力 | 全部 16 个工具（含写操作）+ 229 项 REA 逆向工具 | **默认只读 17 个工具**；REA 完全不提供 |
| 写操作 | 无二次确认、无审计 | 默认不暴露；需显式开关 + 一次性确认 nonce |
| 审计 | 无 | 每次调用写 `%LOCALAPPDATA%\PowerFocus\mcp\audit.jsonl`（只记参数键名，不记值/令牌） |
| 协议 | 强制先 `initialize`，否则 `-32000` | 无状态：任何请求可独立到达；同时兼容旧握手 |
| 路径 | 硬编码 `E:\PowerFocus` | 环境变量 / 自动探测，可整目录拷走 |
| 版本 | 内部编号 `1.1.0`，与发布版本无关 | 与 Release tag 严格对齐 |

**旧实现的安全结论（红队审计）**：它是一条完全不设防的旁路——任何能加载该 MCP 的 AI
都能压低/结束本机进程、启停服务、apply 调参，并调用 REA 对本机文件做静态逆向。
因此本发行物不再复用它的工具集与转发逻辑。

## 3. 工具清单（默认只读 17 个）

默认 `tools/list` 只返回只读工具，共 17 个，按用途分四组。

### 3.1 机器与状态（9）

`pf_health`（服务与内核健康）、`pf_snapshot`（CPU/内存/模型/内核快照）、
`pf_processes`（进程列表，可按名称或 PID 过滤）、`pf_models`（模型与当前路由）、
`pf_scenes`（场景预设）、`pf_router_status`（调度路由状态）、
`pf_security_status`（安全态势摘要）、`pf_security_scan_status`（扫描进度与结果）、
`pf_audit_log`（应用内审计记录）。

### 3.2 组件与指令（3）

`pf_bootstrap_check`（7 项组件自检，只读不下载）、`pf_parse_command`（中文指令解析预览，
不执行）、`pf_rules_list`（规则引擎现状：启用态、触发次数、当前作用进程）。

### 3.3 算力融合与 GPU（4）

| 工具 | 作用 | 是否需要应用 |
|---|---|---|
| `pf_cluster_plan` | 均级调度账本：给每台设备一个实测算力分，算出统一等级 U、倍率与份额，谁该补谁供血（Σ缺口 ≡ Σ盈余）。纯计算，不联网 | 不需要 |
| `pf_cluster_route` | 多设备派活排序：按最早完成时间（排队 + prefill + decode）给候选节点排队并给 best | 不需要 |
| `pf_cluster_status` | 读 `cluster-peers.json` 并返回同一套账本 | 不需要 |
| `pf_gpu_contention` | 查 GPU 是否被别的进程/驱动复位污染（显存、CUDA 进程、nvlddmkm 153、功耗频率）。跑基准前先调它，避免拿脏数据做判断 | 不需要 |

`pf_cluster_plan` 的口径说明：`score` 必须是**同一基准的实测值**（例如都用 decode tok/s），
不同基准混进来算出的 U 没有意义。`drop_below` 是入池门槛，低于 `当前平均分 × 该系数`
的设备会被剔除，建议从 0.2 起试。

### 3.4 训练接管（1）

`pf_train_status`（当前接管状态：句柄、PID、档位、守卫、基线）。

### 3.5 写工具（12，需 `POWERFOCUS_MCP_ALLOW_WRITE=1`）

`pf_run_command`、`pf_boost_model`、`pf_chat`、`pf_security_scan`、`pf_train_takeover`、
`pf_rules_control`、`pf_model_load`、`pf_model_unload`、`pf_scene_apply`、
`pf_bench`、`pf_cluster_bench`、`pf_model_ensure`。

### 3.6 高危工具（1，另需 `POWERFOCUS_MCP_ALLOW_INSTALL=1`）

`pf_install_component`（组件下载与安装，会写本机文件）。

写工具与高危工具默认**不出现在 `tools/list` 里**，不是"出现但拒绝执行"。

`pf_security_scan` 用于下载准入与故障取证：默认 `process_level=0`（只报告、不处置），
要真正清除威胁必须显式传 `disinfect_confirm=yes`。扫描在后台执行，
用 `pf_security_scan_status` 轮询进度与结果。

## 4. 写操作的一次性确认（两步）

开启写权限后，调用写工具**第一次不会执行**，而是返回 `resultType: "input_required"`
并附一个短 TTL 的一次性 nonce（绑定具体工具与参数摘要）。客户端带上
`_mcp_confirm: "<nonce>"`（或 2026-07-28 的 `inputResponses`）重试，才会真正执行。
nonce 用后即失效、不可复用、不可跨工具/跨参数使用。

这对应 MCP 2026-07-28「显式句柄传递状态」的做法，也避免了用静态常量当确认令牌
（旧 `dependency_bootstrap.py` 的硬编码 consent token 已被红队列为缺陷）。

## 5. 无桌面应用也能用：直连内核

MCP 不把桌面应用当必需品。应用在线时走 HTTP（状态最全）；应用没开时自动换成
**直连内核文件总线**——和界面用的是同一套协议：

```
commands/in/<id>.json  →  内核轮询执行  →  commands/done/<id>.json.result.txt
```

调用方无感，只在 `pf_health` 的 `channel` 字段里看到当前走的是 `http` 还是 `direct`。

**直连模式下可用的能力**：

| 工具 | 直连行为 |
|---|---|
| `pf_health` | 合成健康态（`channel: direct`、内核版本、存活判定） |
| `pf_snapshot` | 执行 `status` 命令，读 `commands/out/status.json` |
| `pf_scenes` | 解析 `versions/<v>/scenes.json` |
| `pf_cluster_plan` | 本地纯计算：均级账本（统一等级 U、倍率、缺口/盈余守恒），不联网、不读写业务文件 |
| `pf_cluster_route` | 本地纯计算：按最早完成时间给候选节点排队并给 best |
| `pf_cluster_status` | 读本机 `cluster-peers.json`，返回同一套账本 |
| `pf_gpu_contention` | 本地查询显存、CUDA 进程、驱动复位事件、功耗频率，判断基准是否可信 |
| `pf_processes` | `tasklist` 取样，按内存降序（无 CPU%，不给假数） |
| `pf_run_command` | 直接把 `action` 下发内核（仍受白名单与 nonce 确认约束） |
| `pf_train_status` | 读本机 `%LOCALAPPDATA%\PowerFocus\pf-train\` 记录（命令行与 MCP 共用） |
| `pf_train_takeover` | 训练接管：`dry_run` 出计划 / `apply` 真生效 / `release` 按基线还原。直连模式用 `pid`，`handle` 只在应用内有效 |
| `pf_rules_list` | 直读内核目录的 `rules.json` / `rules_state.json`：规则名、启用、触发次数、当前生效进程。**应用没开也能读**，两条通道结果一致 |
| `pf_rules_control` | 规则引擎启停与重载：`start_rules` / `stop_rules`（会还原所有被改过的优先级）/ `apply_rules`（改完 rules.json 后重载） |
| `pf_model_load` | 直连内核 `start_router`：加载指定模型并起推理服务。成功后返回 `endpoint` 与 `api_key_file`，调用方不用猜地址。内核默认只等 60s，本工具缺省给到 180s |
| `pf_model_unload` | 直连内核 `stop_router`：停服务并释放显存 |
| `pf_scene_apply` | 直连内核 `apply_scene`：一次性把电源计划/优先级调到该场景 |

**注意**：`pf_model_*`、`pf_scene_apply`、`pf_rules_control` 走的是**直连内核**，
即使桌面应用在跑也一样——这几个能力本身跑在内核里，应用层只是转发器，而转发器的
动作白名单编译在 exe 里，改源码不重打包不生效。直连绕开这层中间商，行为更可预期。

**直连实测结论（2026-12-17，17 个只读逐个调用验证）**

可直连（10 个，不依赖应用）：`pf_health`、`pf_snapshot`、`pf_scenes`、`pf_processes`、
`pf_rules_list`、`pf_train_status`、`pf_cluster_plan`、`pf_cluster_route`、
`pf_cluster_status`、`pf_gpu_contention`。

不可直连（7 个，会明确回报原因而不是假装成功）：`pf_models`、`pf_router_status`、
`pf_security_status`、`pf_security_scan_status`、`pf_audit_log`、`pf_bootstrap_check`、
`pf_parse_command` —— 这些依赖应用的后台采样、安全扫描、模型路由与指令解析。
要用它们，启动桌面程序即可，MCP 会自动切回 HTTP。

写工具里可在直连下工作：`pf_chat`（仅 `target=local`）、`pf_bench`、`pf_cluster_bench`、
`pf_model_ensure`、`pf_model_load`、`pf_model_unload`、`pf_rules_control`、
`pf_scene_apply`、`pf_train_takeover`、`pf_run_command`；
`pf_boost_model`、`pf_security_scan` 需要应用在线。

注：模型加载后 `127.0.0.1:<port>/v1/*` 需要 `Authorization: Bearer <.model_key 内容>`，
不带会拿到 401 `Invalid API Key`——这是 llama.cpp router 自己的鉴权，不是 PowerFocus 加的。

**安全边界**：直连必须读内核的 `.auth_token`。令牌只在 MCP 进程内用于本地文件校验，
**不进入模型上下文、不写日志**；写工具仍要 `POWERFOCUS_MCP_ALLOW_WRITE=1` + 逐次 nonce。

```bash
# 不带应用，直接验证直连通道
POWERFOCUS_ROOT=E:/PowerFocus python mcp/powerfocus_mcp/server.py
# 另一个窗口：
echo '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"pf_snapshot","arguments":{}}}' \
  | POWERFOCUS_ROOT=E:/PowerFocus python mcp/powerfocus_mcp/server.py
```

## 6. 协议实现说明

| 方法 | 行为 |
|---|---|
| `tools/call` | **无需先握手**（2026-07-28 无状态核心） |
| `server/discover` | 返回能力、协议版本列表、当前安全策略（可选发现 RPC） |
| `initialize` | 兼容 2024-11-05 ~ 2025-06-18 客户端，返回协商后的 `protocolVersion` |
| `notifications/*` | 忽略，不响应 |
| `tools/list` | 按工具名排序（确定性顺序），带 `ttlMs` / `cacheScope` 缓存提示 |
| `ping` | 返回空 result |

`server/discover` 里 `mrtr: "confirm-only"` 是如实声明：确认流使用了
`input_required` / `inputResponses`，但没有实现 server-initiated 的
elicitation / sampling 等完整 MRTR 能力。列表缓存提示按 SEP-2549 落地。

## 7. 安全边界（请务必阅读）

- stdio 没有协议级客户端认证，**能力边界 = 能配置/启动这个 server 的人或进程**。
  不要把它放进不可信的 MCP 配置，不要对公网暴露。
- 本发行物**不新增 HTTP 监听端口**，因此不会引入 DNS rebinding / CORS / CSRF 面。
  若将来要加 HTTP 传输，必须先完成「HTTP 令牌与内核授权令牌解耦」，并复用
  `SecurityMiddleware` 全套，禁止宽松 CORS。
- 审计日志不记录参数值、令牌或用户输入内容——日志本身不该成为泄露面。
- 所有工具只作用于本机已授权进程；不操作外部系统。

## 8. 排错

| 现象 | 原因与处理 |
|---|---|
| `未发现运行中的 PowerFocus 服务` | 桌面应用没开；此时会自动转直连内核。若直连也失败，用 `POWERFOCUS_ROOT` 指定安装目录 |
| `「/api/xxx」只有桌面应用在运行时才可用` | 该能力依赖应用后台采样/扫描/路由；启动桌面程序后自动恢复 |
| `内核 N 秒内没有回执` | 内核进程没跑；启动桌面应用（或手工跑 `versions/<v>/电脑算力调度中心_<v>.ps1`） |
| `未找到本机令牌` | 设置 `POWERFOCUS_ROOT` 指向应用根目录，或直接给 `POWERFOCUS_MCP_TOKEN` |
| `该能力未启用` | 只读是默认策略；按第 3 节设置开关 |
| `写操作需要逐次确认` | 按第 4 节取 nonce 后重试 |
| `后端请求失败 4xx` | 令牌与应用当前 token 不一致；重启应用或重新读取 token |

## 9. 发行物内容

```
mcp/
├── VERSION.json                 # 版本与协议兼容声明
├── config.example.json          # 各客户端配置样例
├── README.md                    # 本文件
└── powerfocus_mcp/
    ├── __init__.py              # 版本常量
    ├── direct.py                # 直连内核（文件总线客户端，无 GUI 依赖）
    ├── cluster.py               # 均级调度账本与派活排序的纯计算实现
    ├── cluster_bench.py         # 多节点基准取样
    ├── train.py                 # 训练接管（句柄、档位、内存守卫、基线还原）
    └── server.py                # MCP Server 主体
```

发版时整个 `mcp/` 打成 `PowerFocus-MCP-v0.16.1.zip`，作为该 tag Release 的独立附件。

## 10. 五分钟接入自检

装完别急着接客户端，先确认 MCP 本体是通的。下面两条命令任选其一，输出里出现
`"app": "ok"` 就算通。

**Windows PowerShell**

```powershell
$env:POWERFOCUS_ROOT = 'E:\PowerFocus'
'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"pf_health","arguments":{}}}' |
  python "$env:POWERFOCUS_ROOT\mcp\powerfocus_mcp\server.py"
```

**Linux / macOS**

```bash
export POWERFOCUS_ROOT=/path/to/PowerFocus
echo '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"pf_health","arguments":{}}}' \
  | python "$POWERFOCUS_ROOT/mcp/powerfocus_mcp/server.py"
```

看两个字段判断状态：

- `"channel": "http"`：桌面应用在线，30 个工具全可用（写工具需开关）。
- `"channel": "direct"`：应用没开，走直连。17 个只读里 10 个可用，见第 5 节清单。

再确认工具数量对不对：把上面命令里的 `tools/call` 换成 `tools/list`，`params` 换成 `{}`，
数一下 `name` 出现的次数——**默认应该是 17**。数量不对说明加载的是旧版本包。

**接进客户端**：`config.example.json` 里有 Claude Desktop、Cursor、VS Code 的现成片段，
把 `command` 改成你自己的 python 路径。三个最常见的接入错误：

| 现象 | 原因 |
|---|---|
| 客户端显示 server 已连接但没有工具 | 加载的是旧 `mcp/` 目录，`VERSION.json` 与 `server.py` 不同步 |
| 一调用就 `未找到本机令牌` | 没设 `POWERFOCUS_ROOT`，MCP 找不到 `.auth_token` |
| 工具数量只有 9 个 | 用的是 v0.14.0 以前的包，集群与 GPU 工具尚未加入 |
