"""router 启动参数 A/B：同一模型、同一 prompt、同一 max_tokens，逐组改参数比 tok/s。

为什么必须重启 router：--threads-batch / --ctx-size / --cache-type-v / --flash-attn
都是 llama-server 的进程启动参数，不重启不生效。

用法：
  python tools\\bench-params-ab.py                 # 跑内置默认组合
  python tools\\bench-params-ab.py base tb16       # 只跑指定组合
  python tools\\bench-params-ab.py --rounds 7      # 每组测 7 轮

输出：docs/perf-ab-params-<yyyymmdd>.md + tools/bench-ab-params-<yyyymmdd>.json
"""
from __future__ import annotations

import json
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(r"E:\PowerFocus")
PWSH = r"C:\Tools\PowerShell7\pwsh.EXE"
ROUTER_PS1 = ROOT / "tools" / "model-router.ps1"
KEY_FILE = ROOT / ".model_key"
PORT = 18090
MODEL = "Qwen3-8B"
PROMPT = "用五句话说明显存带宽对推理吞吐的影响，每句都要完整，不要举例。"
MAX_TOKENS = 256
ROUNDS = 5
WARMUP = 1

# 基线 = 当前线上配置（docs/perf-baseline-2026-12-16.md 记录的那一组）
BASE = {
    "ngl": 99, "ctx": 8192, "flash_attn": "on",
    "cache_k": "q8_0", "cache_v": "f16", "threads": 16, "threads_batch": 8,
}

# 每组只改一个变量，其他沿用 BASE（控制变量法）
VARIANTS: dict[str, dict] = {
    "base":        {},
    "tb4":         {"threads_batch": 4},
    "tb16":        {"threads_batch": 16},
    "threads8":    {"threads": 8},
    "threads32":   {"threads": 32},
    "ctx4096":     {"ctx": 4096},
    "ctx16384":    {"ctx": 16384},
    "vq8":         {"cache_v": "q8_0"},
    "faoff":       {"flash_attn": "off"},
}
ORDER = list(VARIANTS)


def read_key() -> str:
    return KEY_FILE.read_text(encoding="utf-8").strip()


def router(action: str, params: dict | None = None) -> tuple[int, str]:
    args = [PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROUTER_PS1),
            "-Action", action, "-Port", str(PORT), "-Json"]
    p = params or {}
    if action == "start":
        args += ["-Model", MODEL,
                 "-Ngl", str(p["ngl"]), "-Ctx", str(p["ctx"]),
                 "-FlashAttn", p["flash_attn"],
                 "-CacheTypeK", p["cache_k"], "-CacheTypeV", p["cache_v"],
                 "-Threads", str(p["threads"]), "-ThreadsBatch", str(p["threads_batch"])]
    r = subprocess.run(args, capture_output=True, text=True, timeout=180,
                       encoding="utf-8", errors="replace")
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def models_ok(key: str) -> bool:
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/v1/models",
                                 headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def wait_ready(key: str, deadline_s: float = 90) -> bool:
    t0 = time.time()
    while time.time() - t0 < deadline_s:
        if models_ok(key):
            return True
        time.sleep(1.0)
    return False


def chat_once(key: str, max_tokens: int) -> dict:
    body = json.dumps({
        "model": MODEL,
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "seed": 42,
        "stream": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/v1/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=600) as r:
        d = json.loads(r.read().decode("utf-8"))
    wall = time.time() - t0
    usage = d.get("usage") or {}
    ct = int(usage.get("completion_tokens") or 0)
    pt = int(usage.get("prompt_tokens") or 0)
    timings = d.get("timings") or {}
    tok_s = round(timings["predicted_per_second"], 2) if timings.get(
        "predicted_per_second") else (round(ct / wall, 2) if wall > 0 and ct else 0.0)
    return {
        "tok_s": tok_s,
        "wall_s": round(wall, 2),
        "completion_tokens": ct,
        "prompt_tokens": pt,
        "prompt_per_s": round(timings["prompt_per_second"], 2) if timings.get(
            "prompt_per_second") else None,
        "source": "timings" if timings.get("predicted_per_second") else "wallclock",
    }


def gpu_mem() -> int | None:
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                            "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10)
        return int(r.stdout.strip().splitlines()[0])
    except Exception:
        return None


class GpuSampler:
    """推理进行中采样 GPU 频率/功耗。

    跑完再读 nvidia-smi 只能看到空闲时钟（会掉到 1000MHz 左右），
    解释不了跑分差异；必须在请求窗口内连续采样。
    """

    def __init__(self, interval: float = 0.5) -> None:
        self.interval = interval
        self._stop = threading.Event()
        self._t: threading.Thread | None = None
        self.samples: list[dict] = []

    def __enter__(self):
        self._stop.clear()
        self.samples = []
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        if self._t:
            self._t.join(timeout=3)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                r = subprocess.run(
                    ["nvidia-smi",
                     "--query-gpu=clocks.sm,clocks.mem,power.draw,utilization.gpu,memory.used",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=5)
                p = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]
                self.samples.append({"clk": float(p[0]), "mem_clk": float(p[1]),
                                     "w": float(p[2]), "util": float(p[3]),
                                     "vram": float(p[4])})
            except Exception:
                pass
            self._stop.wait(self.interval)

    def summary(self) -> dict:
        if not self.samples:
            return {}
        clk = [s["clk"] for s in self.samples]
        pw = [s["w"] for s in self.samples]
        mclk = [s["mem_clk"] for s in self.samples]
        vram = [s["vram"] for s in self.samples]
        return {
            "clk_max": int(max(clk)),
            "clk_med": int(statistics.median(clk)),
            "mem_clk_max": int(max(mclk)),
            "pw_max": round(max(pw), 1),
            "pw_med": round(statistics.median(pw), 1),
            "vram_min": int(min(vram)),
            "vram_max": int(max(vram)),
            "n": len(self.samples),
        }


def run_variant(name: str, rounds: int) -> dict:
    params = dict(BASE)
    params.update(VARIANTS[name])
    print(f"\n=== [{name}] {params} ===", flush=True)

    rc, out = router("stop")
    if rc != 0:
        print(f"  stop 返回 {rc}: {out.strip()[:200]}", flush=True)
    time.sleep(2)

    rc, out = router("start", params)
    if rc != 0:
        print(f"  start 失败 {rc}: {out.strip()[-400:]}", flush=True)
        return {"variant": name, "params": params, "error": out.strip()[-800:]}

    key = read_key()
    if not wait_ready(key):
        return {"variant": name, "params": params, "error": "router 90s 内未就绪"}

    # 冷启动单列（懒加载，第一个请求含权重进显存的时间）
    cold = None
    try:
        cold = chat_once(key, max_tokens=1)
    except Exception as e:
        print(f"  冷启动请求失败: {type(e).__name__}: {e}", flush=True)

    # 正式热身，结果丢弃
    for _ in range(WARMUP):
        try:
            chat_once(key, MAX_TOKENS)
        except Exception as e:
            print(f"  热身失败: {type(e).__name__}: {e}", flush=True)

    rows = []
    for i in range(rounds):
        try:
            with GpuSampler(0.4) as gs:
                r = chat_once(key, MAX_TOKENS)
            r["round"] = i + 1
            r["gpu"] = gs.summary()
            rows.append(r)
            g = r["gpu"]
            print(f"  轮 {i+1}/{rounds}: {r['tok_s']} tok/s "
                  f"(wall {r['wall_s']}s, {r['completion_tokens']} tok, {r['source']}, "
                  f"clk {g.get('clk_max')}/{g.get('clk_med')} MHz, "
                  f"mem {g.get('mem_clk_max')} MHz, pw {g.get('pw_max')}W, "
                  f"vram {g.get('vram_min')}-{g.get('vram_max')} MiB)",
                  flush=True)
        except Exception as e:
            print(f"  轮 {i+1} 失败: {type(e).__name__}: {e}", flush=True)

    vals = [r["tok_s"] for r in rows if r["tok_s"]]
    med = round(statistics.median(vals), 2) if vals else 0.0
    spread = round((max(vals) - min(vals)) / med * 100, 2) if med and len(vals) > 1 else 0.0
    return {
        "variant": name,
        "params": params,
        "warmup_sec": cold["wall_s"] if cold else None,
        "gpu_used_mb": gpu_mem(),
        "median_tok_s": med,
        "min_tok_s": round(min(vals), 2) if vals else 0.0,
        "max_tok_s": round(max(vals), 2) if vals else 0.0,
        "spread_pct": spread,
        "rounds_done": len(rows),
        "clk_med_max": int(statistics.median([r["gpu"]["clk_max"] for r in rows
                                              if r.get("gpu", {}).get("clk_max")])) if rows else None,
        "pw_med_max": round(statistics.median([r["gpu"]["pw_max"] for r in rows
                                              if r.get("gpu", {}).get("pw_max")]), 1) if rows else None,
        "rows": rows,
    }


def md_table(results: list[dict]) -> str:
    base_med = next((r.get("median_tok_s", 0) for r in results
                     if r["variant"] == "base" and r.get("median_tok_s")), 0)
    lines = [
        "| 变体 | 改动 | 中位 tok/s | 相对基线 | 离散度 | SM 时钟 MHz | 功耗 W | 显存 MiB | 冷启动 s |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        if r.get("error"):
            lines.append(f"| {r['variant']} | 失败 | - | - | - | - | - | - | - |")
            continue
        diff = {k: v for k, v in r["params"].items() if v != BASE.get(k)}
        note = ", ".join(f"{k}={v}" for k, v in diff.items()) or "基线配置"
        med = r["median_tok_s"]
        rel = f"{(med / base_med - 1) * 100:+.1f}%" if base_med else "-"
        lines.append(f"| {r['variant']} | {note} | {med} | {rel} | "
                     f"{r['spread_pct']}% | {r.get('clk_med_max') or '-'} | "
                     f"{r.get('pw_med_max') or '-'} | {r.get('gpu_used_mb')} | "
                     f"{r.get('warmup_sec')} |")
    return "\n".join(lines)


def main() -> int:
    rounds = ROUNDS
    argv = sys.argv[1:]
    if "--rounds" in argv:
        i = argv.index("--rounds")
        rounds = int(argv[i + 1])
        del argv[i:i + 2]
    names = [a for a in argv if a in VARIANTS] or ORDER
    unknown = [a for a in argv if a not in VARIANTS]
    if unknown:
        print(f"未知变体: {unknown}；可选: {ORDER}")

    results = []
    for name in names:
        results.append(run_variant(name, rounds))

    # 收尾：还原基线配置，保证机器回到研究中前的状态
    print("\n=== 还原基线配置 ===", flush=True)
    router("stop")
    time.sleep(2)
    rc, out = router("start", BASE)
    key = read_key()
    restored = wait_ready(key)
    print(f"  还原 {'成功' if restored else '失败'}（rc={rc}）", flush=True)

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "model": MODEL, "prompt": PROMPT, "max_tokens": MAX_TOKENS,
        "rounds": rounds, "warmup": WARMUP, "base": BASE,
        "restored_to_base": restored, "results": results,
    }
    js = ROOT / "tools" / f"bench-ab-params-{stamp}.json"
    js.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    table = md_table(results)
    doc = ROOT / "docs" / f"perf-ab-params-{stamp}.md"
    hw = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version,memory.total",
                         "--format=csv,noheader"], capture_output=True, text=True)
    doc.write_text(
        f"""# router 启动参数 A/B 实测（{datetime.now():%Y-%m-%d}）

同一模型（{MODEL}）、同一 prompt、max_tokens={MAX_TOKENS}、temperature=0、seed=42，
每组重启 router 改一个变量，热身 {WARMUP} 轮后测 {rounds} 轮取中位数。
冷启动 = 重启 router 后第一个 `max_tokens=1` 请求，含权重进显存的时间，单列不参与吞吐。

GPU：{hw.stdout.strip()}

{table}

## 读法

- **离散度** >5% 说明该组测量被外部负载污染，结论要打折。
- **相对基线** 用中位数算；tok/s 由 `/v1/chat/completions` 的 `timings.predicted_per_second` 取，
  没有 timings 时退化为 完成 token / 墙钟，两种口径在表里以 `source` 区分（JSON 里有）。
- 冷启动只随 ctx / cache-type 变化，与 threads-batch 无关。

JSON：`tools/{js.name}`
""", encoding="utf-8")
    print(f"\n已写 {doc}")
    print(table)
    return 0


if __name__ == "__main__":
    sys.exit(main())