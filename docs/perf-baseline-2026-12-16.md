# PowerFocus 本地推理性能基线（2026-12-16）

> 目的：把"性能调到极致"变成可复现的数字。以后每次改参数都用同一口径重测，不靠感觉。
> 全部数据由 MCP 工具本身产出（`pf_model_load` / `pf_chat` / `pf_bench`），不是手工抄的。

## 测量环境

| 项 | 值 |
|---|---|
| CPU | AMD Ryzen 9 8940HX（16C/32T） |
| 内存 | 31.2 GB |
| GPU | NVIDIA RTX 5060 Laptop，8151 MiB |
| 推理引擎 | llama.cpp build 12032，router 模式 |
| 模型 | Qwen3-8B，Q4_K_M，4.68 GB |
| 启动参数 | `n-gpu-layers=99`、`ctx=8192`、`flash-attn=on`、`cache-k=q8_0`、`cache-v=f16`、`threads=16`、`threads-batch=8` |
| 观测 | `nvidia-smi`：模型驻留后显存占用约 6500 MiB，GPU 利用率 59%（生成中） |

## 关键数据

### 1. 加载（冷启动）

| 阶段 | 实测 | 说明 |
|---|---|---|
| `start_router`（起 router 进程） | **3.9 s** | 此时模型还没进显存 |
| 预热（真发一次 `max_tokens=1`） | **8.8 s** | 这一步才把 4.68 GB 权重读进显存 |
| `pf_model_load(warm=true)` 端到端 | **12.7 s** | AI 调一次到底要等多久 |

**这意味着**：如果只等 `start_router` 返回就说"加载好了"，第一次推理还要自己再等约 9 秒。所以 `pf_model_load` 缺省带预热，返回 `resident: true` 才算真的好了。

### 2. 热态推理吞吐（`pf_bench`，先热身，`max_tokens=96`）

| 轮次 | 耗时 | tokens/s |
|---|---|---|
| 1 | 1.978 s | 48.53 |
| 2 | 2.481 s | 38.70 |
| 3 | 2.146 s | 44.74 |
| **中位** | **2.146 s** | **44.74** |

冷启动后立即测的一组：中位 **36.41 tok/s**（三轮 36.35 / 36.65 / 36.41，离散度 <1%）。
与上一组的差异说明：这台机器后台有波动（规则引擎采样、DoubaoWork 自身等），
所以**单次数字不能当结论，要看同一时段的多轮中位数**。

### 3. 曾踩到的测量陷阱（已修）

| 现象 | 根因 | 现在怎么处理 |
|---|---|---|
| 同一模型测出 **1.75 tok/s** | llama.cpp 是懒加载，第一轮请求把 4.68 GB 加载时间也算进吞吐 | `pf_bench` 先热身一轮，冷启动单独记 `cold_start_sec` |
| 某轮耗时是中位数 20 倍 | 模型实例被驱逐后又重载（8 GB 卡 + 5676 MiB 需求，显存紧） | 该轮标 `suspect_reload: true`，不参与口径判断 |
| 调 `_timeout` 后确认失败（`nonce 不匹配`） | nonce 指纹把执行参数也算了进去 | 指纹只算"做什么"，不算"等多久" |

## 现在的性能水位怎么评价

8B Q4_K_M 全量 offload 到 8 GB 卡，30~50 tok/s 属于这一代移动卡的正常区间。
真正还能榨的空间（未验证，按收益排序）：

1. **`threads-batch` 8 → 16**：prompt 处理阶段可能变快，对短 prompt 影响小，长上下文才有感。
2. **`ctx` 8192 → 4096**：KV cache 减半，显存更宽裕，能减少模型被驱逐的概率。代价是长文能力下降。
3. **`cache-v` f16 → q8_0**：KV 再省一半，但需要 `flash-attn=on`（已开）。精度略降。
4. **`--ubatch-size`**：llama.cpp 的 micro-batch，短请求场景收益有限。

第 2、3 项有明确副作用（上下文变短 / 精度略降），要先确认使用场景再动，不默认开。

## 下一步（按优先级）

1. 用 `pf_bench` 对上面 1~3 项做单变量 A/B，每项跑 3 轮取中位数，把结果补进本文件。
2. 把"模型常驻"做成可选的快速路径：显存够时保持加载，避免每次冷启动等 12.7 秒。
3. 规则引擎与推理的协同：推理期间避免后台压制动到 llama-server（已有 `inference-godmode` 规则，需长稳数据确认没误伤）。

## 复现方式

```powershell
# 1) 加载并预热（AI 侧对应 pf_model_load）
pf load Qwen3-8B --port 18090

# 2) 量吞吐（AI 侧对应 pf_bench）
pf chat "用三句话解释内存带宽对本地大模型推理速度的影响。" --max-tokens 96 --port 18090

# 3) 卸载（AI 侧对应 pf_model_unload）
pf unload
```

MCP 侧完整闭环（真实 stdio，含加载/推理/基准/卸载）：
`python tools/mcp_model_e2e.py`