# PowerFocus 算力串联（算力融合）调研 · 2026-12-16

> 触发：用户提出“串联其他设备，通过数据线直接给其他设备充电的同时直接调取它们的算力；把整个电脑以及其他应用的算力全部融合成为一体；5 / 15 / 100 / 150 取平均数，算力不够就补一个平均数，然后统一算这个级别”。
> 方法：通用搜索 20 组（英文 + 中文），覆盖应用、官方文档、arXiv 论文、厂商博客；每条结论带出处链接；未核实之处单独标出。
> 结论落盘：本文件 + `mcp/powerfocus_mcp/cluster.py`（均级调度纯函数）+ MCP 只读工具 `pf_cluster_plan` + 单测。

---

## 0. 结论（先看这一段）

1. **“一根 USB-C 线同时供电 + 调算力”在 2026 年 11–12 月刚刚从设想变成有官方支持的工程路线。**
   - Windows：微软 2026-11-19 发布、12-04 更新的 **RDMA over USB4 开发者预览**（Insider Experimental Build 29716.1001）——用普通 USB4 线把 2 台以上 Windows PC 直连成全网状（full mesh），切分同一个模型，合并内存和 GPU 算力；小消息 RTT 约 **28–50 µs**，比同一条 USB4 链路上的 UDP 以太网（116–194 µs）低约 4 倍；AMD 3× Ryzen AI Max（128 GB）跑 Qwen3-235B-A22B 4-bit 实测 **18.5–21.98 tok/s**，Intel 3/4 台 Core Ultra（64 GB）跑 GPT-OSS-120B 实测 **49.4 / 54.2 tok/s**；配套的 **NetworkDirect provider 与 llama.cpp（Vulkan 后端）RPC 测试床已开源**。
   - Apple：macOS 26.2 起支持 **RDMA over Thunderbolt 5**，配套开源集合通信库 **JACCL**，MLX 已接入；WWDC26 演示 4 台 M3 Ultra 组集群。llama.cpp 的 RPC 后端也支持这条 RDMA 路径。
   - Linux：llama.cpp RPC 支持 RoCEv2 RDMA（需要 RDMA 网卡）；普通机器回落 TCP。USB4 host-to-host 网络（Thunderbolt Networking）在 Windows/Linux 上都已存在。
2. **但“取平均、把不足的补齐到平均数”不能凭空造出算力。** 物理上可并行时聚合吞吐是各设备之和（5+15+100+150=270），不是平均值；单 token 的流水线延迟受最慢一段限制。你这个说法在数学上有一个**恰好自洽的工程化解释**，我把它叫「**均级调度（Level-Even Scheduling）**」：
   - 令统一等级 **U = 活跃设备算力均值**（5/15/100/150 → **67.5**）；
   - 每台设备领 1 个「U 级名额」：低于 U 的设备**缺口** = U − cᵢ（62.5 / 52.5），高于 U 的设备**盈余** = cᵢ − U（32.5 / 82.5）；
   - 因为 U 是均值，**Σ缺口 ≡ Σ盈余 = 115**（恒等式）。所谓“给算力不够的补一个平均数”，落地就是：**把缺口设备名下的一部分工作，交给盈余设备去算**（工作重分配 / water-filling），对外表现为“不管请求落在哪台设备，都按同一个 U 级标准交付”；
   - 每台设备应分的工作比例 **wᵢ = cᵢ / Σc**（让各设备同时完工），而不是 1/n 均分。
   - 这条规则已经写成纯函数 `mcp/powerfocus_mcp/cluster.py :: level_plan()`，并注册为 MCP 只读工具 `pf_cluster_plan`（见 §6）。
3. **算力融合有三档形态，按“收益/施工量”从轻到重**（本报告 §2 有完整对比）：
   - **A 请求级路由 / 会话放置**（PAIR、Superfluid、Olla、LiteLLM、GPUStack）：不切模型，每台设备持有完整模型副本，按实测速度/队列/前缀缓存把会话派给“最早完成”的节点。**今天就能在异构设备上做，零通信开销**。
   - **B 流水线层切分（Pipeline）**（Prima.cpp / HexGen / Cascadia / LinguaLinked）：把层分给不同设备，Wi-Fi 都能跑，能跑**单机放不下**的模型；但每 token 多一次（或几次）跨设备激活传递，必须按算力**非对称**分层（慢设备少分，不是均分）。
   - **C 张量并行（Tensor Parallel）**（llama.cpp RPC / exo / distributed-llama / Windows RDMA-USB4）：每层都要 all-reduce，**只适合低延迟直连**（USB4 RDMA 28–50 µs、Thunderbolt 5 RDMA）。在千兆以太网上实测非常惨：dllama 在 8B 模型 2408 ms/token、70B 8415 ms/token（Prima.cpp 表 12）；LLM 论文评测也写 “llama.cpp RPC 不如 vLLM tensor parallelism 打磨”。
4. **手机是可以拉进来的，但定位是“小节点”**：Android 装 Termux → `pkg install llama-cpp`（自带 Vulkan/OpenCL 后端包）→ 跑 `llama-server` 或 `rpc-server -H 0.0.0.0 -p 50052` 可被电脑 `--rpc` 直接接入；USB 线两条通道都行——**USB 网络共享（USB tethering，RNDIS）** 或 **adb forward / adb reverse**，且 USB 共享网络/调试时手机**仍然在充电**（USB-C PD 的电源角色与数据角色是独立协商的）。速度量级：旗舰机跑 1B Q4 约 45–55 tok/s（GPU/Vulkan）、3B 约 22–30 tok/s、7B Q4 CPU 约 6–8 tok/s；发热降频、Android 后台查杀是主要风险。
5. **不能忽略的“反例”**：Prima.cpp 实测“6 台设备反而比 3 台慢”（加了弱 CPU + 慢盘的节点变瓶颈），Halda 调度器会**主动剔除拖后腿的设备**。所以“均级池”必须有**入池门槛**（`pf_cluster_plan` 的 `drop_below` 参数），而不是来者不拒。

---

## 1. 应用地图

### 1.1 模型切分类（把同一个模型拆到多台设备）

| 项目 | 机制 | 平台 / 传输 | 关键事实与数字 | 出处 |
|---|---|---|---|---|
| **llama.cpp RPC** (`ggml-rpc-server`) | 主机的 `llama-server/llama-cli` 用 `--rpc host:port,...` 把远端 ggml 设备挂进来；默认按各设备**可用内存**比例切权重和 KV；`--tensor-split` 可手调比例（例 `20,11,9`） | 跨平台；TCP，或 RDMA：Linux RoCEv2、macOS RDMA over Thunderbolt 5（macOS 26.2+） | 官方 README 自述 **proof-of-concept、fragile and insecure，禁止在开放网络运行**；默认大致均分，对不均匀硬件要用 `--tensor-split` | <https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/rpc/README.md> · <https://sharedllm.org/blog/llama-cpp-rpc-distributed-inference.html> |
| **exo** | 多设备组集群，默认环内存加权分区；对外 OpenAI Chat Completions / Responses / Claude Messages / Ollama API；仪表盘 :52415 | 官网写 “Connect your devices via **Thunderbolt or USB-C**”；macOS 26.2+ App，Linux 可从源码装；RDMA 加速要 TB5 Mac | 2024 版是 P2P（MLX+tinygrad，手机/树莓派曾入群）；**EXO 1.0 于 2025-12-18 合入**，Apache-2.0，改为 MLX-only、选协调节点、只测 Apple silicon；2026-11-19 仓库 48,492 stars，最新 release v1.0.71（2026-04-23）；**集群内不允许混版本** | <https://www.exolabs.net/> · <https://aiwiki.ai/wiki/exo> · <https://m.36kr.com/p/2873338984927368> |
| **distributed-llama** | **张量并行**：root 读权重切片分给 worker，以太网同步；节点数须为 2 的幂（1/2/4/8），上限受 KV head 数；`dllama-api` 提供 REST；MIT | Linux/macOS/Windows，ARM / x86_64 AVX2；Vulkan 实验性 | 支持 Llama 3.1–3.3、Qwen3（含 MoE）、DeepSeek R1 Distill；第三方文推荐千兆起步、可考虑 USB4 组网；4×树莓派 5 跑 30B MoE 13.82 tok/s（第三方 fork） | <https://aiwire.kr/open-source/distributed-llama> · <https://ai-heartland.com/llm/b4rtaz-distributed-llama/> · <https://hellomatik.com/blog/30b-llm-raspberry-pi-record-3> |
| **Prima.cpp** | **piped-ring parallelism**：把层切成窗口在设备环里多轮传递，用 prefetch 把磁盘 I/O 藏起来；**Halda** 调度器给每个设备的 CPU/GPU 最优分配层数与层窗口；用 mmap 防 OOM | 混合 CPU/GPU、低内存、慢盘、Wi-Fi、跨 OS；实验集群含 2 笔记本 + 1 台式 + **1 手机** | 4 台家用设备跑 70B：**674 ms/token**（<6% 内存压力）；32B + 投机解码 26 tok/s；比 llama.cpp / exo / dllama 的 TPOT 低 5–17×；**6 台反而慢于 3 台**（弱 CPU+慢盘拖累）→ 会剔除弱设备 | <https://arxiv.org/abs/2504.08791> · <https://arxiv.org/pdf/2504.08791> |
| **Cascadia 系列**（Intel AI PC 集群） | 预编译 INT4 OpenVINO 流水线分片；mask 式投机解码；微批交错服务多用户；无中心控制面（libp2p QUIC mesh，每节点自带 ingress/调度） | Intel AI PC 的 **CPU + iGPU + NPU** 一起用（OpenVINO）；普通网络 | 4 台 Lunar Lake 笔记本跑 70B INT4 单用户交互速度；2 节点 8B pipeline 并发 2 用户达单机单用户 1.79×；3 台 NPU 机 10 并发吞吐 3.10×；11 台 64GB AI PC 常驻 975B MoE 达 60.29 tok/s（88 并发） | <https://arxiv.org/abs/2608.19147v1> · <https://arxiv.org/html/2609.38697v1> · <https://arxiv.org/html/2610.07219> |
| **Petals**（科研/志愿者） | 按层切给志愿者服务器，客户端拼成 pipeline；**容错推理 + 负载均衡协议**（设备随时掉线/加入/不均匀硬件） | 互联网 | BLOOM-176B 消费级 GPU 约 1 step/s；Llama 2 70B / BLOOM 176B 跨洲比 offloading 快至 10× | <https://arxiv.org/pdf/2209.01188v2> · <https://arxiv.org/abs/2312.08361> · <https://research.yandex.com/blog/petals-decentralized-inference-and-finetuning-of-large-language-models> |
| **DwarfStar**（第三方文章，未核源码） | 层切 pipeline，按 VRAM 比例分片，OpenAI 兼容端点 | 家用 LAN | 声称 2 节点 8GB+ VRAM 千兆起步 | <https://specpicks.com/reviews/dwarfstar-distributed-inference-home-lan-mismatched-gpus-2026> |

### 1.2 请求路由 / 统一端点类（不切模型，池化“算力+会话”）

| 项目 | 机制 | 关键事实 | 出处 |
|---|---|---|---|
| **NVIDIA PAIR**（Personal AI Router） | 局域网内发现 RTX PC / DGX Spark / Mac，按引擎可用性、模型可用性、当前负载把每个推理请求路由到合适节点；提供 Ollama/OpenAI 兼容代理端点；六位 PIN 配对 | 官方 FAQ 明确：**不是把多台设备合成一块虚拟 GPU**——设备仍是各干各的并行任务。Windows/Linux/macOS；PAIR 1.1.0 | <https://build.nvidia.com/spark/pair> · <https://www.nvidia.cn/ai-on-rtx/personal-ai-router/faq/> |
| **Superfluid**（fleet mode） | 一台 head 持有 API/模板/tokenizer/日志；每个 node 装适合自己硬件的 runtime（Mac 用 BaseRT，CUDA 工作站用 llama.cpp）；**按实测 prefill/decode 速率 + 队列 + KV 占用估算最早完成时间**来放会话；多轮对话优先回到**持有最长前缀缓存**的节点；节点挂了断点续传“不漏 token” | 6 台 3 种芯片 64 用户 1 小时 5,041 请求全答完，吞吐 112→534 tok/s；12 台 Mac Studio M3 Ultra 持续 10,656 tok/s | <https://arxiv.org/abs/2611.17753> · <https://crates.io/crates/superfluid/0.2.9> |
| **Olla** | 单二进制 LLM 负载均衡/代理：多后端（Ollama/vLLM/LM Studio/llama.cpp/SGLang…）统一目录、按优先级/负载/模型路由、健康检查+熔断、**多轮会话钉在同一后端保 KV 预缓存**、Anthropic↔OpenAI 协议转换；<50MB 内存 | Linux/macOS/Windows/ARM/树莓派；端口 40114 | <https://www.thushanfernando.com/2026/05/olla-a-smart-load-balancer-for-your-llm-infrastructure/> |
| **LiteLLM Router** | 模型组（model group）内多 deployment 负载均衡；策略：simple-shuffle / 按负载 / 延迟 / 用量 / 成本；失败重试、冷却（cooldown）、跨组 fallback | 事实标准式的 API 网关 | <https://docs.litellm.ai/docs/router/learn/concepts> |
| **GPUStack** | 开源 GPU 集群管理器（server + worker），自动编排 llama-box（自研，基于 llama.cpp）、vLLM、SGLang、TensorRT-LLM、Ascend MindIE；Apache-2.0 | worker 仅 Linux，macOS 不能当 worker，Windows 需 WSL2 | <https://www.promptquorum.com/power-local-llm/gpustack-review> |
| **ollamaMQ / ollama_load_balancer / Ollama Herd** | 轻量代理：模型感知路由、least-connections、公平轮询；Herd 还看内存压力/热模型 | 同组对比表提到 **Olla**、**NVIDIA PAIR**、**ollama_load_balancer**（多后端并发赛跑取最快） | <https://crates.io/crates/ollamaMQ/0.3.0> · <https://ollamaherd.com/compare> |
| **SOLLOL** | Ollama 节点任务分发 + 智能路由（成熟）；llama.cpp RPC 分布式推理（实验，作者自述 13B 2–3 节点比本地慢 5×，不建议生产） | 反面教材：RPC 分布式在普通网络上的真实开销 | <https://pypi.org/project/sollol/> |

### 1.3 系统级“数据线直连”能力（本轮最大增量）

| 能力 | 状态（2026-12-16） | 关键细节 | 出处 |
|---|---|---|---|
| **RDMA over USB4（Windows）** | **开发者预览已可装**：Insider Experimental (Future Platforms) Build **29716.1001**，2026-12-04 | 开关键：`reg add HKLM\SYSTEM\CurrentControlSet\Services\Usb4HostRouter\Parameters /v EnableInterDomainRdma /t REG_DWORD /d 1 /f`；`bcdedit /set testsigning on`（要关 Secure Boot）；**每台 PC 需要 N-1 个 USB4 口、两两直连全互联**，官方警告**菊花链性能急剧下降**；给每个 USB4 网卡静态 IPv4（每条链路独立子网）；`ndping` 验链路；用开源的 NetworkDirect provider + llama.cpp fork（Vulkan 后端 + 走 NetworkDirect 的 RPC） | <https://techcommunity.microsoft.com/tag/networkdirect?messages.widget.messagelistfornodebyrecentactivitywidget-tab-main-messages-list-for-tag-widget-0=mostRecent&nodeId=category%3AMicrosoftUSB> · <https://wasl.tech/windows-11-rdma-usb4-run-ai-models-across-pcs/> · <https://codebumble.net/insights/windows-11-rdma-over-usb4-build-29716-2026> |
| 同上：性能实测 | 微软实验室 | 小消息 RTT **28–50 µs**（同链路 UDP 以太网 116–194 µs）；40 Gbps 与 80 Gbps 的**延迟一样**，80G 带宽翻倍；AMD 3 台 Ryzen AI Max 128GB：Qwen3-235B-A22B 4-bit **18.5 tok/s（微软）/ 21.98 tok/s decode + 117.98 tok/s prefill（AMD 自测）**；Intel 3/4 台 Core Ultra 64GB：GPT-OSS-120B **49.4 / 54.2 tok/s**（1K 上下文） | 同上 · <https://shiftdelete.net/en/microsoft-rdma-usb4-windows-ai-cluster> · <https://www.sparknify.com/post/20261208-one-model-many-pcs-en> |
| 同上：限制 | 预览期 | 传输**不重试**（断线由应用重建）；要同一 Insider build + 同版驱动/provider；开着测试签名意味着要有专属测试机；目前微软只验证了同构 AMD/Intel 配置，**混 AMD+Intel+Arm 未知**；每对链路消耗 2 对 DMA 环，可连台数受 USB4 口数与 DMA 环数限制 | 同上 · <https://osegi.com/en/windows-rdma-usb4-mini-pcs-ai-models> |
| **RDMA over Thunderbolt 5（macOS 26.2+）** | 已发布 | Apple TN3205：RDMA Verbs 兼容 API；全互联最低延迟，也可用环拓扑（需应用转发）；`rdma_ctl enable`（恢复模式里一次性开启）；开源集合通信库 **JACCL**，MLX 分布式推理/训练用它；WWDC26 演示 4× M3 Ultra | <https://developer.apple.com/documentation/technotes/tn3205-low-latency-communication-with-rdma-over-thunderbolt> · <https://developer.apple.com/videos/play/wwdc2026/233/> |
| **Thunderbolt Networking / Thunderbolt Share** | 已发布 | TB4 40 Gbps 恒定带宽、最高 100W 供电；TB Share 点对点 PC↔PC 典型吞吐 TB4 最高 20 Gbps / TB5 最高 40 Gbps（注意是共享屏/文件那套，**不是算力共享**） | <https://www.intel.sg/content/www/xa/en/architecture-and-technology/thunderbolt/thunderbolt-4-vs-usb-c.html> · <https://www.intel.com.tw/content/www/tw/zh/support/articles/000098893/software.html> |
| **USB-C PD 供电 + 数据并行** | 标准允许 | Type-C 的**电源角色（source/sink/DRP）与数据角色（DFP/UFP/DRD）独立**，PD 可做 power role swap / data role swap；USB4 运行需要 PD 显式契约（源端至少 7.5 W）；USB4 主机可一边供电一边做数据主机 | <https://www.usb.org/sites/default/files/D1T1-2%20-%20USB%20Type-C%20System%20Overview.pdf> · <https://www.ti.com/lit/wp/slyy109b/slyy109b.pdf> |

### 1.4 手机 / 端侧算力

| 事实 | 细节 | 出处 |
|---|---|---|
| Termux 跑 llama.cpp | `pkg update && pkg install -y git cmake clang` → 源码编译带 `-DGGML_RPC=ON -DGGML_VULKAN=ON` → `rpc-server -H 0.0.0.0 -p 50052` 即可被电脑 `llama-cli --rpc <手机IP>:50052` 当设备用；或 `pkg install llama-cpp`（Termux 官方包，带 Vulkan/OpenCL 后端子包）直接 `llama-server` | <https://www.kunalganglani.com/blog/phone-as-gpu-local-llm> · <https://freakyjolly.com/llama-cpp-android/> |
| 手机被电脑“数据线接入” | 两条通道：① Android **USB 网络共享（RNDIS）** → 电脑拿到 `usb0`/RNDIS 网卡，直接用手机 IP 访问；② **adb forward / adb reverse** 把 TCP 端口经 USB 隧道映射（`adb reverse tcp:DEVICE_PORT tcp:HOST_PORT`）。两者都**不需要 Wi-Fi**，且 USB 连接时手机照常充电（会走 PD/BC 供电） | <https://www.engadget.com/2225903/what-is-usb-tethering-how-enable-for-mobile-hotspot/> · <https://developer.android.google.cn/develop/ui/views/layout/webapps/access-local-server?hl=fr> |
| 手机速度量级（第三方汇总，非本机实测） | 旗舰（SD 8 Elite/8 Gen 3）：1B Q4 约 40–55 tok/s（GPU/Vulkan），3B 约 20–30 tok/s；7B Q4 CPU：SD 8 Gen 3 约 6.6 tok/s、天玑 9300 约 8.2 tok/s；老旧机型 1–3 tok/s。另一评测：Find N5 上 Gemma-4-E4B Q4 约 7–8 tok/s；Qwen3-VL-2B 在 SD 8 Elite 上 HTP(NPU) 41.6 tok/s、OpenCL GPU 40.2、CPU 11。 | <https://www.ertas.ai/blog/llm-android-benchmarks-snapdragon-tensor> · <https://insiderllm.com/guides/run-llms-old-phones-mobile-inference/> · <https://www.xda-developers.com/turned-phone-local-llm-server-handles-vision-voice-tool-calls/> · <https://www.fabricionarcizo.com/cvpr2026-edge-ai-in-action/pdfs/cvpr2026/06-Tiny_VLM_Models_on_Snapdragon_Chip_using_Llama-CPP.pdf> |
| 手机做“节点”的坑 | 发热降频（建议 `-t 4`）、Android 后台杀 Termux（需 wake lock/前台通知）、`-fit off` 防加载 OOM、上下文别开大 | <https://algorist.co.uk/projects/2026-06-08-llama-server-phone-guide/> |
| 手机集群科研 | **LinguaLinked**（2312.00388）：多台 Android 设备做去中心化 LLM 推理，线性规划分配模型段 + 运行时负载再平衡；单线程加速 1.11–1.61×，多线程 1.73–2.65×，负载均衡再 +1.29–1.32×。**PowerInfer-2**（2406.06282）：手机 NPU+CPU 神经元簇调度，47B 模型 11.68 tok/s。**HotMobile 2026 poster**：边缘设备集群用 pipeline（而不是 tensor）并行，因为 TP 的 all-reduce 延迟在边缘网络上不可接受 | <https://arxiv.org/pdf/2312.00388> · <https://arxiv.org/pdf/2406.06282v3> · <https://dl.acm.org/doi/10.1145/3789514.3796244> |

### 1.5 MCP 形态的“算力控制面”（已有先例）

| 项目 | 做什么 | 对 PowerFocus 的启示 | 出处 |
|---|---|---|---|
| gpuctl-mcp / GPUPlane | 个人 GPU 训练控制面：槽位独占、优先级队列、OOM 重试、指标/日志、SQLite 记录 | MCP 已经是“agent 调集群”的常见暴露方式 | <https://himcp.ai/server/gpuctl-mcp> |
| aicommander/mcp | stdio MCP 服务器：远程执行、GPU 作业、`list_machines`、`gpu_index` 独占 | 工具名/语义可参考 | <https://www.npmjs.com/package/@aicommander/mcp> |
| shared-compute / openocto | 多机任务路由（按 `--needs gpu/nvidia` 等能力标签）、跨机文件/端口转发 | “设备画像 + 任务需求”匹配的另一种做法 | <https://crates.io/crates/shared-compute/1.0.1> · <https://pypi.org/project/openocto/> |
| HomeLab Monitor MCP | 只读 MCP：主机/容器/GPU/服务/模型监控 | 只读监控是 MCP 化的低风险入口 | <https://mcpservers.org/servers/sikamikanikobg/homelab-monitor> |
| Windows ML | WinML 统一 NPU/GPU/CPU 执行（ONNX Runtime，EP 自动发现与回退）；运行时允许把 pipeline 的**不同阶段放到不同执行目标**（CPU/GPU/NPU） | “同一台机器内异构算力统一”的官方 API；目前是单机内，官方博文说正在探索**多 PC AI 执行** | <https://learn.microsoft.com/en-us/windows/ai/new-windows-ml/overview> · <https://learn.microsoft.com/de-de/windows/ai/new-windows-ml/runtime/overview> |

---

## 6. 本轮落地记录（2026-12-16 21:45，已测试）

| 文件 | 变更 |
|---|---|
| `mcp/powerfocus_mcp/cluster.py` | 新增。`level_plan(devices, drop_below=0.0)` 纯函数：level / aggregate / conservation(deficit_total, surplus_total, balanced) / devices[{score, level_units, work_share, deficit, surplus, role}] / excluded |
| `mcp/powerfocus_mcp/server.py` | 新增只读工具 `pf_cluster_plan`（POST，纯计算，不走 HTTP/内核）+ `_execute_cluster_plan()` 分发分支 |
| `tests/py/test_mcp_cluster_plan.py` | 新增 6 条：注册只读、用户例子 5/15/100/150（U=67.5、Σ缺口=Σ盈余=115、份额和=1）、单设备、`drop_below` 剔除重算、`drop_below=0` 不剔除、非法输入 |
| `tests/py/test_mcp_server.py` | 默认只读工具数 14 → 15（与新工具同步） |
| `docs/cluster-fusion-research-20261216.md` | 本报告 |

验证：`E:\PowerFocus\.venv\Scripts\python.exe -m pytest -q` → 428 dots / exit 0（`logs/pytest-v016-cluster-20261216.log`）；新增 6 条单测单独跑 6 passed。D: 已恢复可读，venv Python 3.13.0 可用。

下一步（未做，等实际条件）：P1 `pf_cluster_scan` / `pf_cluster_bench` / `pf_cluster_route`（局域网发现 + 实测分数入账 + 路由建议）；P2 Android 数据线（adb reverse / USB tethering）；P3 需先确认本机有无 USB4 口。

---

## 2. 科研资料地图（按问题轴）

| 论文 / 报告 | 要解决的问题 | 核心方法 | 可迁移到 PowerFocus 的点 |
|---|---|---|---|
| **HexGen**（arXiv 2311.11514, 2024） | 异构 GPU + 异构网络上服务 LLM | **非对称并行**：每个 pipeline stage 可设不同的 TP 度和层数；遗传算法全局分组 + 动态规划排 stage | “按能力给不同份额”的鼻祖；同预算下延迟目标低 2.3× 或请求率高 4× |
| **HexGen-2**（2502.07903） | 异构 GPU 上做 prefill/decode 分离 | 图划分 + 最大流，联合决定分组/组类型（prefill 或 decode）/TP-PP 策略/KV 传输 | 分离 prefill(算力密集) / decode(访存密集) 可让**弱设备专跑 prefill、强设备跑 decode** |
| **Hetis**（2509.08309） | 异构 GPU 细粒度动态并行 | 指出“只按计算能力比例分”会在慢卡上内存先爆（例：3090 需放 40% 参数但只剩 18.6 GB KV 空间）→ 需同时约束**算力 + 显存** | “均级”不能只看算力分数，还要看显存/KV 容量；要允许按阶段给不同权重 |
| **Parallax**（2509.26182） | 去中心化 GPU 池（志愿算力、低带宽、动态可用） | 两阶段：模型分发放 DP + **water-filling**；请求时从多个 replica 里拼 GPU 链 | 和“水位均衡”同一个数学工具（water-filling）；可做多副本拼链 |
| **Prima.cpp / Halda**（2504.08791） | 低资源、异构、带慢盘的家用集群跑 30–70B | piped-ring parallelism + prefetch；Halda 迭代优化 + 校准，建模**计算/通信/磁盘/内存回收/OS 差异**；自动**剔除弱设备** | 我们的“均级调度”的实证依据：按算力比例分才对；弱设备要能剔除；手机也能入环 |
| **MoLink**（2507.05043） | 跨节点分布式服务 | 基于**实时 profile** 的非均匀层划分；pipeline head 选 CPU 强/网络好的节点 | “head/协调者”选点依据 |
| **Cascadia 系列**（2608.19147 / 2609.38697 / 2610.07219） | Intel AI PC 舰队（CPU+iGPU+NPU） | 预编译 INT4 流水线分片 + mask 投机解码 + 微批；无中心控制面（libp2p QUIC，节点 gossip 能力与负载）；支持整模型/副本/流水线三种模式 + KV cache 迁移 | 单机内“CPU+iGPU+NPU 三者一起算”的范本；节点自组织 + 证书准入；**三种模式共存**正是 PowerFocus 要的“统一入口” |
| **Superfluid**（2611.17753） | 本地多机多 agent | 同模型多副本、按实测速度放置会话、前缀亲和、断点续传不漏 token、WAL 日志 | “请求级池化”的工程细节：**会话粘性**与**故障续传** |
| **Petals**（2209.01188 / 2312.08361） | 互联网规模志愿算力 | 按层切分 pipeline；**容错推理**（缓存中间激活、掉线重路由）+ **负载均衡协议**（不均匀硬件、随意进出，最大化总吞吐） | 设备随时掉线（杨的 D 盘掉线就是教材）时的降级与重路由设计 |
| **LinguaLinked**（2312.00388） | 多台手机跑 LLM | 线性规划分模型段；运行时负载均衡；传输映射表 | 手机入池的分配算法与“再平衡” |
| **PowerInfer-2**（2406.06282） | 手机内存放不下的大模型 | 神经元簇粒度在 NPU/CPU 间分配 + I/O 计算流水线 | 单机内部也适用“按能力分活” |
| **Fast LLM Inference in Disaggregated Environments**（硕士论文） | 远程 GPU 透明执行 | 逐 CUDA 调用 RPC 会把 decode 拖慢 500%，**批量 RPC（CUDA Graph 包裹）后 7B prefill 7% / decode 12%，70B 仅 1% / 2%** | 跨设备调用必须**批量化/异步化**，否则协议开销吃掉一切 |
| 综述类 | 端-边-云协同推理全景 | 2026 综述：四大层（算法/模型/系统/芯片）；端边云协同（preprints 202611.0101）；edge-LLM survey（2507.16731）；edge-cloud survey（2505.01821）；network edge inference（2604.22906）；cloud-edge-IoT multi-agent mapping（2610.28702）；中文《边缘异构下的深度学习模型并行计算：综述与展望》（计算机科学 2026-11）、《算力度量与任务调度：物联网端侧设备策略研究》（电信科学）、信通院《智能算力服务研究报告（2026 年）》、GCC《异构算力协同白皮书》 | 统一度量（计算/存储/通信/功耗/电源 5 维）、“算力标识/池化/调度”的产业口径；写对外方案时可直接引用“统一度量—统一调度”框架 |
| DistServe / Splitwise / HexAGenT（2605.16637） | prefill 与 decode 分离调度 | DistServe 以 goodput 为目标；Splitwise 把 prefill 放高端卡、decode 放低端卡；HexAGenT 做异构 prefill/decode 实例联合规划 | 若以后接多台机器：让强卡吃 prefill、弱卡吃 decode 是提高平均利用率的手段 |

---

## 3. “5 / 15 / 100 / 150 → 平均 → 补齐 → 统一级别”的严格化

### 3.1 先纠正一个直觉

- **并行可加的是吞吐，不是“平均”。** 4 台设备吞吐 5/15/100/150 tok/s，若请求彼此独立可并发，集群总吞吐是 **270 tok/s**。平均值 67.5 不是“集群算力”，而是一个**标称等级**（每台设备的“人均份额”）。
- **单条 token 的流水线延迟由最慢的一段决定。** 若把一层层顺序摊给 4 台设备，每产出 1 个 token 都要绕一圈：延迟 ≈ Σ 各段耗时 + 跨段通信，**弱设备分到的段越多，整圈越慢**（这就是 dllama 在千兆网上 8B 都要 2.4 秒/token 的原因）。
- 所以“算力不够就补它一个平均数”真正能做的是：**把它的工作挪走**（让别人替它算），而不是给它加算力。

### 3.2 已实现的模型：均级调度（Level-Even）

设活跃设备集 `D`，每台实测算力 `c_i`（建议用同一模型、同一 prompt 的 decode tok/s 或综合分）：

```
U  = (Σ c_i) / n                      ← 统一等级（例子：67.5）
缺口_i = max(0, U − c_i)               ← 需要被补的（62.5, 52.5）
盈余_i = max(0, c_i − U)               ← 能补别人的（32.5, 82.5）
恒等式：Σ 缺口_i = Σ 盈余_i = n·U − Σ c_i
工作份额：w_i = c_i / Σ c_j            ← water-filling：让所有设备同时完工
等级倍率：r_i = c_i / U                ← 它是“几个平均级”（0.074 / 0.222 / 1.481 / 2.222）
```

- **对外口径**：每台设备领 1 个“U 级名额”；缺口设备名下的任务由调度器转给盈余设备执行（等价于“补了一个平均数”）。整个池子的总账**不增不减**：Σ(U − c_i) ≡ 0。
- **可选的入池门槛** `drop_below`（0–1）：若 `c_i < drop_below × U`，先把该设备剔除出活跃集再重算 U（对应 Prima.cpp 的“剔除弱设备”）。默认 0（不剔除），建议 0.2 起试。
- **单位**：score 用同一基准模型的实测 decode tok/s；不同模型/不同量化不能直接混填。
- **实证对照**：HexGen 的非对称划分、Parallax 的 water-filling、Prima.cpp Halda、Superfluid 按实测速率的放置，都是这条规则的不同实现。我们没有发明新数学，只是把用户的话翻译成了可算账、可单测的形式。

### 3.3 三种“补”的物理实现（按代价从低到高）

| 方式 | 做什么 | 何时用 | 通信需求 |
|---|---|---|---|
| ① 请求级重分配 | 少给弱设备发请求，或只发它能接的短请求；强设备多接 | 所有设备都能装下**完整模型**（副本）时——最强、最简单 | 只传 token id，零额外开销 |
| ② 层切分（pipeline）非对称分层 | 弱设备分更少层，强设备多分；层数 ∝ c_i | 单机放不下模型时 | 每 token 传一次 hidden state（KB 级），Wi-Fi/USB 网络共享都行 |
| ③ 张量并行（TP） | 每层权重横切 | 需要把同一层算得更快时 | **每层多次 all-reduce**，必须 USB4 RDMA / TB5 RDMA；千兆以太网别想 |

### 3.4 决策规则（PowerFocus 调度器）

1. 每台候选设备先跑基准（`pf_bench` 或对端自报），得 `c_i`。
2. 若 `c_i < drop_below × U`（或显存/内存装不下模型）→ 不入池。
3. 模型能单机装下 → **策略 ①**（路由）：按 `w_i` 加权、最短预计完成时间、会话粘前缀缓存（Olla/Superfluid 的做法）。
4. 模型单机装不下 → **策略 ②**（流水线）：层数按 `c_i` 比例非对称分；否则用 ③ 但限定在 USB4/TB5 RDMA 直连设备之间。

---

## 4. 对 PowerFocus 的落地路线（按可验证的小步）

> 现状：Windows 主机（RTX 8GB 级）已能做单机 39–40 tok/s 聚合（Qwen3-8B Q4，实测见 `docs/perf-limits-20261216-0646.md`）。**D: 外置盘已恢复挂载**（`Get-PSDrive` 可见 D: 2.19 TB 已用 / 809 GB 空闲），venv 可用（Python 3.13.0 + pytest 9.2.0）。

| 阶段 | 内容 | 验收（可测） |
|---|---|---|
| **P0（本轮已落）** | `cluster.py::level_plan()` 均级账本 → MCP 只读工具 `pf_cluster_plan`（`devices` + 可选 `drop_below`）；单测覆盖 5/15/100/150 例子、守恒、剔除、非法输入 | `pytest` 新增用例通过；全量不回归 |
| **P1（下一步，零新硬件）** | `pf_cluster_scan`：局域网 mDNS/端口探测其他 PowerFocus / Ollama / llama-server；`pf_cluster_bench` 让每台设备跑同一基准自报 c_i；`pf_cluster_route` 输出“该把请求发给谁” | 同一 Wi-Fi 下 Windows + 手机（Termux llama-server）两节点并成 1 个 OpenAI 兼容端点，吞吐=Σ，断一台仍可答 |
| **P2（数据线，Android 优先）** | Windows USB 口接 Android：adb reverse / USB tethering 建链路 → 手机 Termux `llama-server` 或 `rpc-server` 入池；记录充电状态与温控 | 实测：有/无数据线 两种链路 tok/s；手机温度与电量变化 |
| **P3（数据线，PC↔PC）** | 检查本机是否有 USB4 端口与 Kernel DMA Protection；若满足：Insider Experimental 29716.1001 + EnableInterDomainRdma + testsigning → 开源 llama.cpp fork 走 NetworkDirect，2 台跑 8B 层切 / TP，测 tok/s + 延迟 | 与 P1 同模型对比；RTT 用 `ndping` 留档；不满足硬件就写“阻塞原因”不硬上 |
| **P4（MCP 终态）** | 所有 `pf_cluster_*` 工具注册进 `server.py`，决策走 `level_plan` 的权重；CHANGELOG + 错误库留档 | 任意 MCP 客户端能看到并调用；有回归测试 |

**风险 / 未核实项（诚实清单）**：
- 杨的这台 Windows 机是否有 USB4/Thunderbolt 端口、是否满足 Kernel DMA Protection、是否有第二台 PC 可直连 —— **我不知道**，需在 P3 前用系统命令查。
- 手机型号/Android 版本/内存 —— 未知（未提供）。
- 微软 RDMA over USB4 预览需要关 Secure Boot + Insider 实验通道：**日常主力机不建议直接开**（微软自己建议用专用测试机）。
- `llama.cpp RPC` 官方标注 “fragile and insecure”：**只能绑内网/回环**，别暴露到公网；PowerFocus 的 MCP 写工具已有一次性 nonce 与白名单，继续沿用。
- Windows 原生 llama.cpp 的 `rpc-server.exe` 暂未在本机验证；llama.cpp 最近的 build 是否包含 `rpc-server` 二进制需要实测（**未核实**）。
- “llama-server 已内置 MCP client”（某第三方 PDF 说的，2026-03）—— **未核实**，与本方案无关，不采纳。

---

## 5. 主要来源清单（按引用顺序）

1. llama.cpp `tools/rpc/README.md` — <https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/rpc/README.md>
2. sharedllm.org — <https://sharedllm.org/blog/llama-cpp-rpc-distributed-inference.html>
3. AMD playbook — <https://developer.amd.com/playbooks/clustering-rpc-server/>
4. Dataiku DGX Spark — <https://www.dataiku.com/tech-blog/running-glm-5-2-on-two-nvidia-dgx-sparks>
5. Arm Learning Path — <https://learn.arm.com/learning-paths/servers-and-cloud-computing/distributed-inference-with-llama-cpp/how-to-2/>
6. NVIDIA 开发者论坛 DGX Spark 报告 — <https://forums.developer.nvidia.com/t/dgx-spark-multi-node-llm-inference-report-for-qwen3-235b-model/355126>
7. exo 官网 — <https://www.exolabs.net/>；exo wiki — <https://aiwiki.ai/wiki/exo>；36Kr — <https://m.36kr.com/p/2873338984927368>
8. WWDC26 233 — <https://developer.apple.com/videos/play/wwdc2026/233/>；Apple TN3205 — <https://developer.apple.com/documentation/technotes/tn3205-low-latency-communication-with-rdma-over-thunderbolt>
9. distributed-llama — <https://aiwire.kr/open-source/distributed-llama>；<https://ai-heartland.com/llm/b4rtaz-distributed-llama/>；<https://hellomatik.com/blog/30b-llm-raspberry-pi-record-3>
10. Prima.cpp — <https://arxiv.org/abs/2504.08791>
11. Petals — <https://arxiv.org/pdf/2209.01188v2>；<https://arxiv.org/abs/2312.08361>
12. HexGen — <https://arxiv.org/html/2311.11514v3>；HexGen-2 — <https://arxiv.org/html/2502.07903v1/>
13. Hetis — <https://arxiv.org/html/2509.08309>；Parallax — <https://arxiv.org/html/2509.26182>；MoLink — <https://arxiv.org/html/2507.05043v2>；HexAGenT — <https://arxiv.org/html/2605.16637v1>
14. Cascadia — <https://arxiv.org/abs/2608.19147v1>；<https://arxiv.org/html/2609.38697v1>；<https://arxiv.org/html/2610.07219>
15. Superfluid — <https://arxiv.org/abs/2611.17753>
16. Windows RDMA over USB4 — <https://techcommunity.microsoft.com/tag/networkdirect?messages.widget.messagelistfornodebyrecentactivitywidget-tab-main-messages-list-for-tag-widget-0=mostRecent&nodeId=category%3AMicrosoftUSB>；<https://wasl.tech/windows-11-rdma-usb4-run-ai-models-across-pcs/>；<https://shiftdelete.net/en/microsoft-rdma-usb4-windows-ai-cluster>；<https://www.sparknify.com/post/20261208-one-model-many-pcs-en>
17. Intel Thunderbolt 4 / Share — <https://www.intel.sg/content/www/xa/en/architecture-and-technology/thunderbolt/thunderbolt-4-vs-usb-c.html>；<https://www.intel.com.tw/content/www/tw/zh/support/articles/000098893/software.html>
18. USB-IF Type-C 系统概览 — <https://www.usb.org/sites/default/files/D1T1-2%20-%20USB%20Type-C%20System%20Overview.pdf>；TI USB PD 白皮书 — <https://www.ti.com/lit/wp/slyy109b/slyy109b.pdf>
19. Termux/Android — <https://www.kunalganglani.com/blog/phone-as-gpu-local-llm>；<https://freakyjolly.com/llama-cpp-android/>；<https://algorist.co.uk/projects/2026-06-08-llama-server-phone-guide/>；<https://www.ertas.ai/blog/llm-android-benchmarks-snapdragon-tensor>；<https://insiderllm.com/guides/run-llms-old-phones-mobile-inference/>
20. USB tethering / adb — <https://www.engadget.com/2225903/what-is-usb-tethering-how-enable-for-mobile-hotspot/>；<https://developer.android.google.cn/develop/ui/views/layout/webapps/access-local-server?hl=fr>
21. LinguaLinked — <https://arxiv.org/pdf/2312.00388>；PowerInfer-2 — <https://arxiv.org/pdf/2406.06282v3>；HotMobile poster — <https://dl.acm.org/doi/10.1145/3789514.3796244>
22. NVIDIA PAIR — <https://build.nvidia.com/spark/pair>；<https://www.nvidia.cn/ai-on-rtx/personal-ai-router/faq/>
23. Olla — <https://www.thushanfernando.com/2026/05/olla-a-smart-load-balancer-for-your-llm-infrastructure/>；LiteLLM Router — <https://docs.litellm.ai/docs/router/learn/concepts>；GPUStack — <https://www.promptquorum.com/power-local-llm/gpustack-review>；ollamaMQ — <https://crates.io/crates/ollamaMQ/0.3.0>；Ollama Herd 对比 — <https://ollamaherd.com/compare>；SOLLOL — <https://pypi.org/project/sollol/>
24. 分离式推理论文/综述 — <https://www.cl.cam.ac.uk/~ey204/pubs/MPHIL_P3/2025_Nathan.pdf>；<https://www.roshan-aekbote.net/download/masters_report.pdf>；<https://www.preprints.org/manuscript/202611.0101>；<https://arxiv.org/abs/2507.16731>；<https://arxiv.org/html/2505.01821v1/>；<https://arxiv.org/pdf/2604.22906>；<https://arxiv.org/html/2610.28702>；<https://www.jsjkx.com/EN/article/openArticlePDF.jsp?id=24724>；<https://www.telecomsci.com/rc-pub/front/front-article/download/56705378/lowqualitypdf/%E7%AE%97%E5%8A%9B%E5%BA%A6%E9%87%8F%E4%B8%8E%E4%BB%BB%E5%8A%A1%E8%B0%83%E5%BA%A6%EF%BC%9A%E7%89%A9%E8%81%94%E7%BD%91%E7%AB%AF%E4%BE%A7%E8%AE%BE%E5%A4%87%E7%AD%96%E7%95%A5%E7%A0%94%E7%A9%B6.pdf>；<https://xdjy.sjzpt.edu.cn/attachments/1/202607/11/9F4890A2CEDF245C6C01AEE1266_720B7DE1_2A0EB220260711123855347.pdf>；<https://obsgcc.obs.cn-south-1.myhuaweicloud.com/Uploads/file/20250813/GCC%E5%BC%82%E6%9E%84%E7%AE%97%E5%8A%9B%E5%8D%8F%E5%90%8C%E7%99%BD%E7%9A%AE%E4%B9%A6.pdf>
25. Windows ML — <https://learn.microsoft.com/en-us/windows/ai/new-windows-ml/overview>；<https://learn.microsoft.com/de-de/windows/ai/new-windows-ml/runtime/overview>
26. MCP 生态 — <https://himcp.ai/server/gpuctl-mcp>；<https://www.npmjs.com/package/@aicommander/mcp>；<https://crates.io/crates/shared-compute/1.0.1>；<https://pypi.org/project/openocto/>；<https://mcpservers.org/servers/sikamikanikobg/homelab-monitor>

---

## 7. P1 落地（2026-12-16 晚间，已测试 + 已真实冒烟）

### 7.1 做了什么

| 文件 | 变更 |
|---|---|
| `mcp/powerfocus_mcp/cluster.py` | 新增 `route_plan(nodes, prompt_tokens, max_tokens)`：按最早完成时间排序。`est = queue_sec + prompt_tokens / prefill_tps + max_tokens / score`；prefill_tps 缺省 = score × 30；返回 `best` 与 `ranking`（含 rank/prefill_sec/decode_sec/est_total_sec） |
| `mcp/powerfocus_mcp/server.py` | 新增两个只读 MCP 工具：`pf_cluster_route`（纯计算路由）、`pf_cluster_status`（读根目录 `cluster-peers.json` → 均级账本 + peers）；默认只读工具数 15 → 17 |
| `tools/cluster_gateway.py` | 新增集群网关：`GET /cluster/health`、`GET /cluster/status`、`GET /v1/models`、`POST /v1/chat/completions`（按 `route_plan` 选 peer → 转发，支持 stream 透传；读 peer 的 `api_key_file`；记录每 peer 的 requests/errors/last_ms） |
| `tests/py/test_cluster_route.py` | 新增 5 条：快节点胜出与公式、排队时间翻转选择、prefill_tps 生效、非法输入、MCP 工具注册与调用 |
| `tests/py/test_cluster_gateway.py` | 新增 4 条：token 粗估、真实 HTTP 走 mock peer 的转发/鉴权/model 覆写、`queue_sec` 翻转选择、坏配置报错 |
| `tests/py/test_mcp_cluster_plan.py` | 增 2 条：`pf_cluster_status` 读临时根目录的 peers 文件、缺文件报错 |
| `.gitignore` | 忽略 `/cluster-peers.json`（运行态，含内网地址） |

全量 pytest：**440 passed，exit 0**（`logs/pytest-v016-cluster-p1-20261216.log`）。

### 7.2 真实冒烟（本机另一应用 Ollama 作为 peer）

- 本机当时 18080（电脑算力调度中心）在跑，18090（llama router）未跑，Ollama 11434 已加载 `minicpm-v:latest`。
- 写 `cluster-peers.json`：`{name: ollama-minicpm-v, base_url: http://127.0.0.1:11434, model: minicpm-v:latest, score: 20, prefill_tps: 600}`。
- 启动 `tools/cluster_gateway.py --port 18099`（8090 被别的服务占了，避开）：
  - `GET /cluster/health` → `{"ok": true}`
  - `GET /cluster/status` → `level=20.0, aggregate=20.0, balanced=true, n_active=1`（单节点时缺口=盈余=0）
  - `POST /v1/chat/completions`（"只回答一个字：好", max_tokens=16）→ HTTP 200，耗时 **14.7 s**，返回 `choices[0].message.content = "好。"`，`usage: prompt 14 / completion 3`，`model` 已被网关覆写为 `minicpm-v:latest`。
- 测完即停网关（18099 已无监听）。

### 7.3 还没做 / 卡点

- P2：`pf_cluster_bench`（让每台 peer 真跑一次 bench 自报 score 并写回节点表）——需要真多设备或第二个模型服务。
- 手机侧（Android + Termux + adb reverse / USB 网络共享）：缺手机型号/连接条件，未测。
- PC↔PC 的 USB4 RDMA：本机是否有 USB4 口、Kernel DMA Protection 状态未知，未测。
- 网关目前是原型：没有健康检查熔断、没有并发上限/队列估算、没有流式 token 统计；`queue_sec` 需人工填或后续由网关按在途请求估算。

## 8. P2 落地记录：节点自测速 + 双真实节点路由验证（2026-12-16 晚）

### 8.1 代码

| 文件 | 改动 |
| --- | --- |
| `mcp/powerfocus_mcp/cluster_bench.py` | 新增：`bench_peer(peer, prompt, max_tokens, timeout)` 对单个 OpenAI 兼容节点发两次 `chat/completions`（`max_tokens=1` 记 `dt1`；`max_tokens=N` 记 `dt2` 与 usage），差分算 `decode_tps=(ct2-ct1)/(dt2-dt1)`、`prefill_tps=prompt_tokens/dt1`；`bench_file(path)` 遍历全部 peer，把 `score`/`prefill_tps`/`bench`（含 ts）写回（tmp+os.replace），返回 `{ok, n, n_ok, results, plan}`；坏节点记 `bench.error`、保留原 score 不中断 |
| `tools/cluster_bench.py` | 新增 CLI：`--peers`（默认根目录 `cluster-peers.json`）、`--max-tokens 48`、`--timeout 120`、`--no-write`，输出 JSON |
| `mcp/powerfocus_mcp/server.py` | 新增写工具 `pf_cluster_bench`（`POST /api/cluster/bench`，risk=write，走通用 nonce 确认流）；默认只读工具数保持 17 |
| `tests/py/test_cluster_bench.py` | 新增 5 条：mock peer 测速（score/prefill_tps/usage）、`bench_file` 写回与 level 账本、坏节点容错、工具注册与默认隐藏、经 nonce 确认流端到端 |

全量 pytest：**445 passed（440 + 5），exit 0**（`logs/pytest-v016-cluster-p2-20261216.log`）。

### 8.2 真实双节点 bench（本机两台 llama-server，build 12032）

| 节点 | 模型 / 配置 | score (decode tok/s) | prefill_tps | 1tok 耗时 | 48tok 耗时 | 输出 token |
| --- | --- | --- | --- | --- | --- | --- |
| `llama-qwen2.5-0.5b-cpu` :18095 | `D:\Model_Zone\qwen2.5-0.5b-instruct-q4_k_m.gguf`，`-ngl 0 -c 2048 -t 4` | 127.413 | 163.7 | 0.238 s | 0.607 s | 39/48 |
| `llama-qwen3-0.6b-gpu` :18096 | `D:\Model_Zone\Qwen3-0.6B-Q8_0.gguf`，`-ngl 99 -c 2048 -t 4` | 233.965 | 317.5 | 0.057 s | 0.258 s | 18/48 |

写回后的均级账本（`tools\cluster_bench.py` 输出）：

- `level U = 180.689`，`aggregate = 361.378`，`balanced = true`
- CPU 节点：`score 127.413`，缺口 `53.276` → `receiver`，`work_share 0.352575`，`level_units 0.7052`
- GPU 节点：`score 233.965`，盈余 `53.276` → `supplier`，`work_share 0.647425`，`level_units 1.2948`
- 缺口合计 = 盈余合计 = 53.276（守恒），即"低于 U 的由高于 U 的补齐、统一按 U 计级"

### 8.3 真实路由验证（网关 18099 读写回后的节点表）

- `GET /cluster/status` → `level=180.689 aggregate=361.378 balanced=true`
- 请求 1：`enable_thinking` 默认开，max_tokens=32 → 0.15 s 返回 `model=qwen3-0.6b`，32 token 全进了 thinking，`content` 为空（Qwen3 思考模式行为）
- 请求 2：带 `chat_template_kwargs: {enable_thinking: false}`，max_tokens=64 → **0.13 s**，`usage 22/13`，`content = "我们调度算力是为了提升计算效率和资源利用率。"`，网关统计：GPU 节点 requests=2 / errors=0，CPU 节点 0 次
- 直连 CPU 节点 18095（"只回答一个字：好"）→ `content=好`，`usage 35/2`，节点本身可用
- 测完停掉网关与两台 llama-server，端口 18099/18095/18096 均无监听

### 8.4 已知局限（下一轮 P3 候选）

- 网关 `pick` 目前总是选 `route_plan` 最快节点 → 只要快节点健康，慢节点永远拿不到流量（均级账本的 `work_share` 只是记账/配额，尚未用于实际派活）。要"真融合"需要对多并发/批处理按 `work_share` 做加权调度（同一时刻多请求时按份额分给两台节点）。
- 没有健康检查熔断：坏节点会被无限选到（只有请求失败才 bump errors）。
- Qwen3 系列默认 thinking 会吃掉 max_tokens；网关不做模型特定参数注入，调用方需自带 `enable_thinking: false` 或服务端启动时加 `--reasoning-budget 0`。
## 9. P3 落地记录：加权派活 + 熔断 + 真实双节点复测（2026-12-16 深夜）

### 9.1 代码改动（`tools/cluster_gateway.py` + 测试）

| 项 | 内容 |
| --- | --- |
| `--dispatch weight`（`best`/`weighted`，默认 `best`） | `weighted` 用 `level_plan` 的 `work_share` 做平滑加权轮转（nginx 式 SWRR）：谁累计权重落后就派给谁，慢节点也会拿到与份额相符的活 |
| 熔断 | `GatewayState.health` 每节点记 `consecutive_failures` / `down_until`；连续失败达 `--fail-threshold`（默认 3）→ `down_until=now+--cooldown`（默认 30s），冷却期内 `pick` 跳过该节点；全挂时挑最早解禁的做半开试探；4xx 视为客户端错误，不计入熔断 |
| `/cluster/status` | 新增 `dispatch` 与每 peer `health: {down, consecutive_failures, down_until}` |
| 测试 | `test_cluster_gateway.py` +3：加权轮转分布（21 次 → 快节点 ≥18 次）、熔断跳过死节点并切到活节点、冷却后恢复 |

### 9.2 真实验证（两台 llama-server，同 8 节配置）

- 加权 12 请求：`qwen3-0.6b(GPU)=8`，`qwen2.5-0.5b(CPU)=4`，0 错误；对应 `work_share` 0.6474 / 0.3526 → **4.2 / 7.8** 理论值，实测 4 / 8 吻合
- 熔断真实验证：`--fail-threshold 2 --cooldown 15`，杀掉 GPU 节点后连发 6 个请求：
  - req1 → 200 由 CPU 节点接（轮转轮到 CPU）；req2、req3 → 502（轮到死掉的 GPU）
  - 2 次连续失败后 GPU 被熔断（`down=True, consec_fail=2`）；req4–6 → 200 全部切到 CPU 节点
- 测完停掉网关与节点，18099/18095/18096 均无监听

### 9.3 异常记录

- 启动 CPU 节点第一次失败：`gguf_read_emplace_helper: encountered bad_alloc error while reading value for key 'tokenizer.ggml.merges'`（当时训练进程 12424 私有提交 31.7GB、系统剩余提交 ~13GB）；检查 D 盘 Healthy、模型文件字节数正常（491,400,032）；**原样重试一次即成功**。判定为瞬态内存分配失败，不是模型或磁盘损坏。
- 全量 pytest：**447 passed, 2 warnings**；但整个子进程偶发返回码 `0xE0434352`（CLR 异常码）。单独跑 4 个相关测试文件均 rc=0，未定位到是哪个用例/插件在解释器退出阶段引起；记为待查，不影响测试断言结果。

## 10. 手机算力节点接入现状（2026-12-16 22:12 实测）

- 设备管理器 / 资源管理器能看到：**iQOO Neo10**（`USB\VID_2D95&PID_6012`，Composite Device，MI_00 = WPD 便携设备，MI_01 = USB 大容量存储；另有一个 `vivo办公套件` 虚拟光驱 F:）。挂在 Genesys 集线器（VID_05E3 PID_0610）Port_0001 上，说明**线是带数据的**（MTP 可见），不只是充电线。
- `D:\TOOLS\platform-tools\adb.exe`（v37.0.3）已存在；`adb devices -l` **为空**；设备管理器里没有 ADB 接口（只有已断开的 PICO ADB）→ 手机上未开启「USB 调试」或未授权。
- `adb mdns services` 为空 → 未开无线调试。
- 无 USB 网卡（RNDIS/USB Ethernet）→ 未开 USB 网络共享。
- **下一步卡点在手机上（必须有手操作）**：设置 → 关于手机 → 连点版本号开开发者选项 → USB 调试打开 → 手机弹窗点「允许」；之后 `adb devices` 出现序列号即通。

## 11. 手机节点落地（iQOO Neo10，2026-12-16 22:36–22:48）

### 11.1 设备信息（adb 实测）

- 型号：vivo V2425A（iQOO Neo10），Android 16（SDK 36），arm64-v8a，SoC SM8650（Snapdragon 8 Gen 3，`pineapple`），8 核，MemTotal 15.5 GiB，`/data` 222G 已用 95%（剩 11G）
- 电池：level 13%，status=2（在充电），温度 35.7℃（充电线确实在工作）
- 序列号：`SN-REDACTED`；adb 已经授权（先开 USB 调试后 `adb devices` 为 device）
- **USB 会掉**：22:46 左右 adb 提示 `device not found`，随后 PnP 里全部变 Unknown（应该是手机被拿走了，当时正在微信视频通话）

### 11.2 手机上已经做完的

1. 安装 Termux v0.118.3 arm64（GitHub release `termux-app_v0.118.3+github-debug_arm64-v8a.apk`，`adb install` Success）
2. 下载 llama.cpp b13368 安卓 arm64 **snapdragon** 预编译包（74.7MB），经 `/data/local/tmp` 中转、用 `adb shell run-as com.termux`（github-debug 版可 run-as，不碰手机屏幕）解压到 Termux 家目录 `~/llama-b13368/`
3. 模型 `qwen2.5-0.5b-instruct-q4_k_m.gguf` 拷到 `~/qwen2.5-0.5b-q4.gguf`
4. `llama-server --list-devices` 结果：
   - `GPUOpenCL: QUALCOMM Adreno(TM) 750 (7598 MiB, 6574 MiB free)` → 可用
   - `HTP0: Hexagon (0 MiB)` → **不可用**（`ggml-hex: FastRPC capability query failed (err 512)`，首次加载模型时默认选 HTP 直接失败；NV/厂商限制，Termux 里开不了 NPU）
5. 启动命令（已发出，health 处于 503 加载中时 USB 掉了）：
   `LD_LIBRARY_PATH=~/llama-b13368/lib:/vendor/lib64 ./llama-server -m ~/qwen2.5-0.5b-q4.gguf --host 127.0.0.1 --port 8080 -c 2048 -t 4 -ngl 99 --device GPUOpenCL --alias qwen2.5-0.5b-phone`
   - 不把 `/vendor/lib64` 加进 LD_LIBRARY_PATH 会报 `library "libOpenCL.so" not found`（vendor 里有 `/vendor/lib64/libOpenCL.so`）
6. PC 端 `adb forward tcp:18097 tcp:8080` 已建立（断线后会失效，重连后要重设）
7. `termux-wake-lock` 报 `Error: Not found; no service started.`（TermuxService 未运行），手机息屏后进程可能被冻结/杀掉，待重连后处理

### 11.3 重连后要做

1. `adb devices` 确认回来 → `adb forward tcp:18097 tcp:8080`
2. 查手机 `ps -A | grep llama-server`、`curl http://127.0.0.1:18097/health`；没活就重发启动命令
3. `tools\cluster_bench.py` 把手机节点加进 `cluster-peers.json`（base_url=http://127.0.0.1:18097, model=qwen2.5-0.5b-phone）跑自测速写回 score/prefill_tps，看 3 节点均级账本
4. 网关 `--dispatch weighted` 三节点真实分流验证

## 12. HONOR 90 手机节点 + 三节点均级实测（P4，2026-12-16 22:55–23:35）

### 12.1 换机：HONOR 90 设备信息（adb 实测）

- 序列号 `SN-REDACTED`，型号 REA-AN00（device `HNREA`，HONOR），Android 15（API 35），arm64-v8a，SoC SM7450（骁龙 7 Gen 1），6 核，MemTotal 15.7 GiB，`/data` 222G 剩 136G，电池 9% 充电中
- iQOO Neo10 已被拔出（其上 Termux + llama.cpp + 模型已装好，留作备用机）；HONOR 90 开 USB 调试后 `adb devices` 可见

### 12.2 HONOR 90 上装了什么 / 踩了什么坑

1. `adb install` Termux v0.118.3 arm64 → Success；`adb push` llama.cpp b13368 安卓 arm64 包 + `qwen2.5-0.5b-q4.gguf` 到 `/sdcard/Download/`
2. 启动 Termux 初始化 bootstrap（389 个 bin）→ 经 `/data/local/tmp` 中转 + `run-as com.termux` 解压到 `~/llama-b13368/`，模型 `~/qwen2.5-0.5b-q4.gguf`
3. `--list-devices`：`GPUOpenCL` Adreno（7650 MiB）可用；`HTP0` 不可用（`FastRPC capability query failed (err 512)`）——与 iQOO 一样，NPU 在 Termux 里用不了
4. `--device GPUOpenCL -ngl 99` → 模型加载完成后 **Segmentation fault**（HONOR 90 的 OpenCL 后端崩溃；`LD_LIBRARY_PATH` 不带 `/vendor/lib64` 还会报 `libOpenCL.so not found`）
5. 改 `--device none` 纯 CPU（`-c 2048 -t 6`）→ 成功：`model loaded`、`listening on http://127.0.0.1:8080`，`/health` 200 `{"status":"ok"}`
6. 防杀：`termux-wake-lock` 成功（acquire `termux:service-wakelock`）；`cmd deviceidle whitelist +com.termux`
7. PC 端 `adb forward tcp:18097 tcp:8080`；手机节点记为 `phone-honor90-cpu`（base_url `http://127.0.0.1:18097`，model `qwen2.5-0.5b-honor`）

### 12.3 bench 数值异常定位与修复

- 第一次三节点 bench：手机 32.651 / PC CPU 89.019 / PC GPU 230.257，但 PC 两节点 `prefill_tps` 只有 7.0 / 65.8（上一轮 163.7 / 317.5），异常
- 复测漂移更大：CPU 94.3 / GPU 387.6 / 手机 10.9（prefill 757.9 / 214.5 / 552.5）
- **根因 A（代码缺陷）**：llama-server 默认启用 prompt KV 缓存。同一 prompt 的第二次请求命中缓存，`max_tokens=1` 请求耗时≈0 → `prefill_tps` 虚高、差分 decode 失真。修：`cluster_bench._post_chat` 增加 `"cache_prompt": False`；`bench_peer` 计时前加一次不计时的预热请求（共 3 请求）
- **根因 B（环境干扰，非代码）**：本机有无关任务 `D:\Python313\python.exe -u C:\RangeOps\curriculum\train_offload.py --arch 58,2048,16 … --minutes 2160 --resume …`（PID 10060，22:45 启动，CPU 累计 2 万秒，工作集 18.9 GB）；主机 32 GB 内存只剩 783 MB、CPU 负载 48% → 本机 CPU 节点被系统性拖慢、数值抖动。**该进程不属于本任务，未动它**
- 修复后连测 2 次（仍带上述干扰）：CPU 23.4 / GPU 246.8 / 手机 19.8（U=96.684）；CPU 30.7 / GPU 261.9 / 手机 27.7（U=106.789）

### 12.4 三节点均级账本 + 加权分流（真实请求）

- `cluster-peers.json` 三节点：`llama-qwen2.5-0.5b-cpu`（18095）、`llama-qwen3-0.6b-gpu`（18096）、`phone-honor90-cpu`（18097）
- 账本（修复后 run2）：U=106.789，aggregate=320.367，balanced=true，缺口=盈余=79.065；work_share：PC CPU 0.0959 / PC GPU 0.8176 / 手机 0.0865；手机 receiver 缺口 79.065
- 网关 `--dispatch weighted`（18099）12 个真实请求：**PC GPU 10 / PC CPU 1 / 手机 1，0 错误**；理论期望 9.81 / 1.15 / 1.04，各差 <0.5 次 → 三节点加权派活吻合
- 首次（修复前 run0）账本：U=117.309，aggregate=351.927，balanced=true，缺口=盈余=112.948（PC CPU 缺口 28.29、手机缺口 84.658、PC GPU 盈余 112.948）
- 手机掉线：加权分流测完约 23:35 `adb devices` 为空（手机被拔出/断开），`adb forward` 随之失效。三节点熔断没有重复测——P3 已做过真实熔断切换（杀 GPU 节点 2 次 502 后切 CPU）

### 12.5 结论与局限

- 均级账本在真实异构三节点（PC CPU + PC GPU + 手机 CPU）上闭环：bench 写回 → level_plan 守恒 → 网关按 work_share 分流
- 手机 SoC 的可用算力路径：**CPU 可用**；OpenCL GPU 在 HONOR 90 上 segfault；HTP/NPU 在 Termux 下不可用。骁龙 7 Gen 1 实测 decode 约 11–33 tok/s（受干扰环境），约 PC CPU 节点的 1/2–1/3
- 本机绝对分数受无关训练进程挤占内存影响，只代表当时状态，不代表硬件上限
- 素材 `tools/phone/`（Termux apk + llama.cpp 安卓包 75MB）未入库，留本地供重装 iQOO/HONOR
