# 本地推理软件与加速技术全景（2026-12-13 第二轮调查）

本文回答一个问题：网上跑本地模型的那一圈软件，各自靠什么赢，PowerFocus 能吸收哪些、代价是什么。
结论先行，证据在后，未核实的写成「待实测」，不写成已完成。

## 一、一句话结论

1. **已经赢的软件都在收窄界面**：Ollama 干脆不做 GUI（只做引擎 + 11434 端口），LM Studio 只留聊天 / 开发者 / 我的模型三块。功能越往里塞，用户越找不到「现在该干什么」。
2. **加速的天花板不在界面，在四件事**：量化格式、KV 缓存、注意力内核、GPU 层卸载。这四件都是 llama.cpp 的启动参数，界面能做的只是「把对的参数算出来并验证」。
3. **PowerFocus 的正确位置不是再做一个 LM Studio**，而是「唯一一个同时管进程优先级、电源方案、显存占用和模型加载的调度器」。模型对话是它的一个子能力，不是它的卖点。

## 二、同类软件矩阵

| 软件 | 形态 | 界面取舍 | 加速手段 | 值得学 / 不值得学 |
| --- | --- | --- | --- | --- |
| Ollama | Go 守护进程 + CLI | 无 GUI，只有引擎与 `/v1` 兼容口 | llama.cpp + MLX，自动选后端、自动 GPU 分配 | 学「引擎与界面解耦」；不学「完全不做界面」（本应用面向非开发者） |
| LM Studio | Electron 桌面 | 聊天 / 开发者 / 我的模型三页，右侧抽屉放加载参数 | llama.cpp + MLX，GPU offload 滑杆、上下文长度、Flash Attention、按模型存默认加载参数 | 学「按模型保存加载参数」「右侧抽屉放重参数」「底栏常驻 tok/s 与显存」 |
| Jan | Electron | 聊天 / Hub / 助手，设置进弹窗 | llama.cpp | 学「设置进弹窗，不占一级导航」 |
| GPT4All | 桌面 | 聊天 / 模型 / 本地文档 / 设置 | llama.cpp（CPU 为主） | 学「本地文档 RAG 入口就在模型旁」；不学它的参数面板简陋 |
| KoboldCpp | 单文件 + 内置网页 | 单页塞完所有参数，模式切换（Instruct / Chat / Story / Adventure） | llama.cpp | 学「模式预设」；它的参数面板是反面教材（一页 40 个开关） |
| Open WebUI | Web 前端 | 侧栏分组（置顶/聊天/文件夹/模型），模型选择器挪进输入框 | 只做前端，后端交给 Ollama/vLLM | 学「模型选择器贴着输入框」「分组可折叠」 |
| llama.cpp `llama-server` | C++ 服务 | 只有一个网页调试页 | 全量参数：`-ngl`、`-fa`、`--cache-type-k/v`、`-b/-ub`、`--n-cpu-moe`、`--split-mode` | **主战场**：参数就是加速本身 |
| vLLM | Python 服务 | 无 GUI，OpenAI 兼容 API | PagedAttention、连续批处理、前缀缓存、推测解码 | 学概念，不学实现：单用户单卡用不上连续批处理 |
| TensorRT-LLM | NVIDIA 编译工具链 | 无 GUI | 引擎编译、FP8/FP4、in-flight batching、分页 KV | 不学：要按卡重编译，8GB 笔记本卡收益抵不过维护成本 |
| ExLlamaV2 / TabbyAPI | Python + CUDA 内核 | 无 GUI | 融合内核、EXL2 量化 | 不学：只吃 NVIDIA 且生态窄，和 GGUF 生态不互通 |
| MLC-LLM | 编译器路线 | 无 GUI | TVM 编译 + 分页注意力 | 不学：编译期优化对「用户自己换模型」不友好 |
| PowerInfer | 研究原型 | 无 GUI | 热/冷神经元分离，GPU+CPU 混合 | 关注：思路适合 8GB 显存，但没有稳定发行版 |
| Unsloth / LLaMA-Factory | 训练工作台 | 训练 / 导出 / 对话三段式，导出页选量化 | LoRA、FlashAttention-2、直接导 GGUF | 学「导出即选量化，Q4_K_M 作默认」；这是 SFT 那一条链最该抄的部分 |

证据：Ollama 架构与「不做 UI」的产品选择（product.ferryman.app、morphllm.com、opensourcesai.com）；LM Studio 的 `lms load --gpu/--context-length/--ttl` 与按模型默认参数（lmstudio.ai/docs）；llama.cpp 参数与调优（docs.tokios.com、docs.bswen.com、blog.kingsclaw.org）；vLLM/TensorRT-LLM 能力面（docs.vllm.ai、developer.nvidia.com、arxiv 2411.00136）；Unsloth 导出 GGUF（unsloth.ai/docs、datacamp）。

## 三、加速技术的四层拆解

**第一层：权重量化（决定能不能装下）**
Q4_K_M 是通用默认；Q5_K_M 质量更稳但更吃显存；Q8_0 接近无损但体积翻倍。8GB 显存 + 32GB 内存的现实是：7B~14B 用 Q4_K_M 全量上卡，30B 级要 MoE 或部分卸载。

**第二层：KV 缓存（决定能聊多长）**
长对话变慢的根因不是权重，是 KV 缓存膨胀。`--cache-type-k q8_0 --cache-type-v q8_0` 大约把 KV 砍半，质量损失小；`q4_0` 更狠但掉点明显。这是「同样 8GB 能挂更长上下文」的最高杠杆开关。

**第三层：注意力内核**
`-fa`（Flash Attention）在支持的卡上是近乎无条件收益：prefill 与 decode 都快，注意力中间矩阵不再落地。前提是编译时带上了，没带上会明确报不可用而不是静默降级。

**第四层：卸载与批处理**
`-ngl` 决定多少层进显存，多了换速度、少了换稳定；MoE 模型用 `--n-cpu-moe` 把专家放 CPU；`-b/-ub` 控制 prefill 吞吐与峰值内存。多卡还有 `--split-mode/--tensor-split`，但双卡不等于双倍速，受 PCIe 与拓扑限制。

**旁路：推测解码 / 前缀缓存 / 连续批处理**
这些在 vLLM、TensorRT-LLM 上是主力，对「一个人一台机一次问一句」的场景收益有限；前缀缓存对「固定系统提示词 + 多轮」有实际意义，值得后续版本评估。

## 四、给本机（R9 8940HX / 32GB / RTX 5060 8GB）的落地清单

按「收益 ÷ 风险」排序。标 ✅ 的已有实现路径，标 ⏳ 的是后续版本。

| 优先级 | 动作 | 现状 | 说明 |
| --- | --- | --- | --- |
| P0 | 按显存自动算 `-ngl`，并给出依据 | ✅ 已有「加速方案」（dry_run 先出方案） | 现在只出文本方案，下一步要把它变成可对比的前后 tok/s |
| P0 | KV 缓存量化开关（q8_0） | ⏳ | 对长对话是最高杠杆，需实测质量与速度 |
| P0 | `-fa` 开关与失败回退 | ⏳ | 失败要明确报「此构建不支持」，不能静默 |
| P1 | 按模型保存加载档案（上下文/卸载比例/KV 类型） | ⏳ | 抄 LM Studio 的 per-model defaults，避免每次重设 |
| P1 | 加载后常驻 tok/s 与显存水位 | ⏳ | 抄 LM Studio 底栏，把「快不快」变成可看见的数字 |
| P1 | 模型发现与下载（Hugging Face GGUF 搜索） | ⏳ | 这是「陌生人可用」的最大缺口 |
| P2 | MoE 专用 `--n-cpu-moe` 建议 | ⏳ | 只在检测到 MoE 架构时出现 |
| P2 | 前缀缓存评估 | ⏳ | 固定提示词场景有效，需实测 |
| 不做 | TensorRT-LLM / ExLlamaV2 / MLC-LLM 接入 | — | 维护成本高于收益，且与 GGUF 生态冲突 |

**诚实边界**：上表 P0 里的 KV 量化与 `-fa` 目前只是「已知正确方向」，PowerFocus 还没有把它们做成可开关的实装功能，也没有本机实测数据。任何写进 Release Notes 的说法都必须等实测跑完。

## 五、界面可学清单（本次已落地）

| 学自 | 做法 | 落地位置 |
| --- | --- | --- |
| Ollama | 引擎与界面解耦：把「本地 OpenAI 兼容端点」明写到界面上，任何客户端可直接接 | 模型页「OpenAI 兼容端点」卡片 + 一键复制 |
| LM Studio | 只保留少数一级入口，重参数进二级 | 9 个一级页 → 4 个主项 + 维护折叠组 |
| Jan | 低频设置不占一级导航 | 设置 / 日志 / 组件自检 / 关于收进「维护」 |
| Open WebUI | 分组可折叠、模型选择贴着使用现场 | 维护组折叠并记忆状态；模型选择与对话同页 |
| KoboldCpp 反例 | 一页塞满参数会劝退 | 加速参数折叠成「先出方案再执行」两步 |
| Unsloth 导出页 | 默认量化给建议值而不是让用户从 20 个里挑 | 加速方案里直接给推荐组合与理由 |

## 六、下一步（按顺序，不跳步）

1. 把「加速方案」从文本变成结构化对比：同一模型前后 tok/s、显存峰值、首 token 延迟。
2. 加 KV 量化与 `-fa` 的可开关实装，默认关，开了必须能一键回退。
3. 加 per-model 加载档案，落在 `config/inference.local.json`（已被 Git 忽略，更新器不覆盖）。
4. 再谈模型下载：先做「扫描本地已有 GGUF + 校验 + 一键登记」，下载放最后。