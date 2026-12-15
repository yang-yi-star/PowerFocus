# router 启动参数 A/B 实测（2026-12-16）

同一模型（Qwen3-8B）、同一 prompt、max_tokens=256、temperature=0、seed=42，
每组重启 router 改一个变量，热身 1 轮后测 5 轮取中位数。
冷启动 = 重启 router 后第一个 `max_tokens=1` 请求，含权重进显存的时间，单列不参与吞吐。

GPU：NVIDIA GeForce RTX 5060 Laptop GPU, 617.42, 8151 MiB

| 变体 | 改动 | 中位 tok/s | 相对基线 | 离散度 | 显存 MiB | 冷启动 s |
|---|---|---|---|---|---|---|
| base | 基线配置 | 21.57 | +0.0% | 67.87% | 6264 | 13.36 |

## 读法

- **离散度** >5% 说明该组测量被外部负载污染，结论要打折。
- **相对基线** 用中位数算；tok/s 由 `/v1/chat/completions` 的 `timings.predicted_per_second` 取，
  没有 timings 时退化为 完成 token / 墙钟，两种口径在表里以 `source` 区分（JSON 里有）。
- 冷启动只随 ctx / cache-type 变化，与 threads-batch 无关。

JSON：`tools/bench-ab-params-20261216-0104.json`
