# -*- coding: utf-8 -*-
"""极限探测：把本机推理的边界一次性量出来。

四个轴，全部走真实的 OpenAI 兼容接口（与 MCP / IDE 客户端同一条路）：
  1. 并发轴   K = 1 / 2 / 4 / 8 个请求同时打进来，看总吞吐、排队延迟、单请求延迟
              （parallel=1 时只有 1 个 slot，重点看排队是不是公平、会不会丢请求）
  2. 上下文轴 递增 prompt 长度，看 prefill 速度（PP tok/s）与耗时随长度怎么变；
              顺带验证 prompt cache 命中后第二次是不是变快
  3. 输出轴   256 / 512 / 1024 token 连续生成，看长输出的速度衰减曲线
  4. 边界轴   超出 c=8192 的请求（prompt+max_tokens 超窗）server 怎么回：
              是干净 400 还是 500 / 挂死

用法（假定 18090 上的 router 已起来；没起来会失败提示）：
  python -u tools\\bench-limits.py [--rounds 3]
结果写 tools/bench-limits-<stamp>.json 与 docs/perf-limits-<stamp>.md。
"""
from __future__ import annotations

import argparse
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
NVSMI = r"C:\Windows\System32\nvidia-smi.exe"
PORT = 18090
MODEL = "Qwen3-8B"
PROMPT = "用五句话解释显存带宽为什么决定本地大模型的推理速度。"
FILLER = "这是一段用于测试长上下文预填充速度的填充文本，内容并不重要，但需要被模型完整读入并计算注意力。"


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def key() -> str:
    try:
        return (ROOT / ".model_key").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def gpu_mem() -> tuple[int | None, int | None]:
    try:
        out = subprocess.run([NVSMI, "--query-gpu=memory.used,memory.free",
                              "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=20).stdout.strip()
        parts = [x.strip() for x in out.splitlines()[0].split(",")]
        return int(parts[0]), int(parts[1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None, None


def http(path: str, body: dict | None = None, timeout: float = 900):
    url = f"http://127.0.0.1:{PORT}{path}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    k = key()
    if k:
        headers["Authorization"] = f"Bearer {k}"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def chat(messages, max_tokens: int, timeout: float = 900) -> dict:
    return http("/v1/chat/completions", {
        "model": MODEL, "max_tokens": max_tokens, "temperature": 0,
        "messages": messages,
    }, timeout=timeout)


def timings(js: dict) -> dict:
    tm = js.get("timings") or {}
    u = js.get("usage") or {}
    return {
        "prompt_n": tm.get("prompt_n"),
        "prompt_ms": round(tm.get("prompt_ms") or 0, 1),
        "prompt_tps": round(tm["prompt_per_second"], 1) if tm.get("prompt_per_second") else None,
        "predicted_n": tm.get("predicted_n") or u.get("completion_tokens"),
        "predicted_ms": round(tm.get("predicted_ms") or 0, 1),
        "predicted_tps": round(tm["predicted_per_second"], 2) if tm.get("predicted_per_second") else None,
        "cached": tm.get("cache_n"),
    }


def token_count(text: str) -> int | None:
    try:
        js = http("/tokenize", {"content": text}, timeout=60)
        return len(js.get("tokens") or [])
    except Exception:
        return None


def make_prompt(target: int) -> str:
    """拼出大约 target token 的填充文本（用 /tokenize 校准）。"""
    unit = FILLER
    n = max(1, target // 40)
    for _ in range(8):
        text = (unit * n)
        c = token_count(text)
        if c is None:
            return text
        if c >= target * 0.95 and c <= target * 1.05:
            return text
        n = max(1, int(n * target / max(c, 1)))
    return unit * n


# ---------- 1. 并发轴 ----------

def concurrency_point(k: int, tokens: int) -> dict:
    """k 个请求同一瞬间发出，记录每个请求的墙钟与服务端 timings。"""
    results: list[dict] = [{} for _ in range(k)]
    barrier = threading.Barrier(k)

    def worker(i: int):
        try:
            barrier.wait(timeout=30)
            t0 = time.perf_counter()
            js = chat([{"role": "user", "content": PROMPT}], tokens)
            wall = time.perf_counter() - t0
            results[i] = {"wall": round(wall, 2), **timings(js)}
        except Exception as e:  # noqa: BLE001
            results[i] = {"error": f"{type(e).__name__}: {e}"}

    ths = [threading.Thread(target=worker, args=(i,)) for i in range(k)]
    t_all = time.perf_counter()
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    span = time.perf_counter() - t_all
    ok = [r for r in results if "error" not in r]
    total_tok = sum(r.get("predicted_n") or 0 for r in ok)
    return {
        "k": k,
        "span_sec": round(span, 2),
        "ok": len(ok),
        "failed": k - len(ok),
        "aggregate_tps": round(total_tok / span, 2) if span > 0 else None,
        "per_req_tps_median": round(statistics.median(
            [r["predicted_tps"] for r in ok if r.get("predicted_tps")]), 2) if ok else None,
        "wall_median": round(statistics.median([r["wall"] for r in ok]), 2) if ok else None,
        "wall_max": max((r["wall"] for r in ok), default=None),
        "prompt_n_median": round(statistics.median(
            [r["prompt_n"] for r in ok if r.get("prompt_n")]), 1) if ok else None,
        "results": results,
    }


# ---------- 2. 上下文轴 ----------

def context_point(target_tokens: int, gen: int = 32) -> dict:
    text = make_prompt(target_tokens)
    raw = token_count(text)
    t0 = time.perf_counter()
    js = chat([{"role": "user", "content": text}], gen)
    wall = time.perf_counter() - t0
    tm = timings(js)
    return {"target": target_tokens, "raw_tokens": raw, "wall": round(wall, 2), **tm}


def cache_check(text: str, gen: int = 32) -> dict:
    """同一长 prompt 连发两次，看第二次 prompt_n 是否变小（prompt cache）。"""
    t1 = timings(chat([{"role": "user", "content": text}], gen))
    t2 = timings(chat([{"role": "user", "content": text}], gen))
    return {"first": t1, "second": t2}


# ---------- 3. 输出轴 ----------

def output_point(tokens: int) -> dict:
    t0 = time.perf_counter()
    js = chat([{"role": "user", "content": PROMPT}], tokens)
    wall = time.perf_counter() - t0
    tm = timings(js)
    return {"max_tokens": tokens, "wall": round(wall, 2), "wall_tps": round(
        (tm.get("predicted_n") or 0) / wall, 2) if wall > 0 else None, **tm}


# ---------- 4. 边界轴 ----------

def oversize_check(ctx_ceiling: int = 8192) -> dict:
    """prompt + max_tokens 超过上下文窗口时，server 应该干净报错而不是挂死。"""
    text = make_prompt(ctx_ceiling)  # 接近满窗
    t0 = time.perf_counter()
    try:
        js = chat([{"role": "user", "content": text}], 256)
        tm = timings(js)
        return {"kind": "accepted", "wall": round(time.perf_counter() - t0, 2), **tm}
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:400]
        except Exception:  # noqa: BLE001
            pass
        return {"kind": "http_error", "status": e.code, "body": body,
                "wall": round(time.perf_counter() - t0, 2)}
    except Exception as e:  # noqa: BLE001
        return {"kind": "exception", "detail": f"{type(e).__name__}: {e}",
                "wall": round(time.perf_counter() - t0, 2)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--tokens", type=int, default=128)
    a = ap.parse_args()

    # 探活
    try:
        m = http("/v1/models", timeout=10)
        ids = [x.get("id") for x in (m.get("data") or [])]
        log(f"router 在跑，model ids={ids}")
    except Exception as e:  # noqa: BLE001
        log(f"router 未就绪：{e}")
        return 2

    used0, free0 = gpu_mem()
    log(f"起始显存 used={used0} free={free0}")

    # 热身 + 把模型拉进显存（router 按需加载）
    t0 = time.perf_counter()
    warm = chat([{"role": "user", "content": PROMPT}], 16)
    load_sec = round(time.perf_counter() - t0, 2)
    log(f"模型就绪（冷启动含加载 {load_sec}s）: {timings(warm)}")
    used1, free1 = gpu_mem()
    log(f"模型驻留后显存 used={used1} free={free1}")

    out: dict = {"at": datetime.now().isoformat(timespec="seconds"), "model": MODEL,
                 "cold_start_sec": load_sec, "vram_before": [used0, free0],
                 "vram_after_load": [used1, free1]}

    # 1. 并发轴
    log("=== 1/4 并发轴 ===")
    conc = []
    for k in (1, 2, 4, 8):
        r = concurrency_point(k, a.tokens)
        conc.append(r)
        log(f"  k={k}: span={r['span_sec']}s agg={r['aggregate_tps']} tok/s "
            f"单请求中位={r['per_req_tps_median']} wall中位={r['wall_median']}s "
            f"ok={r['ok']} fail={r['failed']}")
    out["concurrency"] = conc

    # 2. 上下文轴
    log("=== 2/4 上下文轴 ===")
    ctx = []
    for target in (512, 2048, 4096, 7000):
        r = context_point(target)
        ctx.append(r)
        log(f"  target={target}: prompt_n={r['prompt_n']} prefill={r['prompt_tps']} tok/s "
            f"耗时={r['prompt_ms']}ms wall={r['wall']}s 输出={r['predicted_tps']} tok/s")
    out["context"] = ctx

    long_text = make_prompt(3000)
    log("  prompt cache 双发：")
    out["prompt_cache"] = cache_check(long_text)
    log(f"    first={out['prompt_cache']['first']['prompt_n']} tok / "
        f"{out['prompt_cache']['first']['prompt_ms']}ms; "
        f"second={out['prompt_cache']['second']['prompt_n']} tok / "
        f"{out['prompt_cache']['second']['prompt_ms']}ms")

    # 3. 输出轴
    log("=== 3/4 输出轴 ===")
    outs = []
    for n in (256, 512, 1024):
        r = output_point(n)
        outs.append(r)
        log(f"  max_tokens={n}: predicted_n={r['predicted_n']} "
            f"server={r['predicted_tps']} tok/s wall={r['wall']}s wall_tps={r['wall_tps']}")
    out["output"] = outs

    # 4. 边界轴
    log("=== 4/4 边界轴（满窗+256 超限）===")
    out["oversize"] = oversize_check()
    log(f"  oversize: {json.dumps(out['oversize'], ensure_ascii=False)[:300]}")

    used2, free2 = gpu_mem()
    out["vram_end"] = [used2, free2]

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    jp = ROOT / "tools" / f"bench-limits-{stamp}.json"
    jp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    # Markdown 报告
    L = [f"# 本地推理极限探测（{out['at']}）", "",
         f"- 模型：{MODEL}；冷启动含加载 {load_sec}s；显存 {used0}→{used1} MB（used）",
         "", "## 并发轴", "",
         "| 并发 K | 总跨度(s) | 聚合 tok/s | 单请求中位 tok/s | 墙钟中位(s) | 成功/失败 |",
         "|---|---|---|---|---|---|"]
    for r in conc:
        L.append(f"| {r['k']} | {r['span_sec']} | {r['aggregate_tps']} | "
                 f"{r['per_req_tps_median']} | {r['wall_median']} | {r['ok']}/{r['failed']} |")
    L += ["", "## 上下文轴", "",
          "| 目标 tokens | 实际 prompt_n | prefill tok/s | prefill 耗时(ms) | 生成 tok/s |",
          "|---|---|---|---|---|"]
    for r in ctx:
        L.append(f"| {r['target']} | {r['prompt_n']} | {r['prompt_tps']} | "
                 f"{r['prompt_ms']} | {r['predicted_tps']} |")
    pc = out["prompt_cache"]
    L += ["", f"- prompt cache：同 3k prompt 首轮 prompt_n={pc['first']['prompt_n']}"
              f"（{pc['first']['prompt_ms']}ms），次轮 prompt_n={pc['second']['prompt_n']}"
              f"（{pc['second']['prompt_ms']}ms）", "", "## 输出轴", "",
          "| max_tokens | 实际生成 | 服务端 tok/s | 墙钟(s) | 墙钟 tok/s |", "|---|---|---|---|---|"]
    for r in outs:
        L.append(f"| {r['max_tokens']} | {r['predicted_n']} | {r['predicted_tps']} | "
                 f"{r['wall']} | {r['wall_tps']} |")
    L += ["", "## 边界轴（满窗 + 256 超限）", "",
          f"- 结果：`{json.dumps(out['oversize'], ensure_ascii=False)[:400]}`", "",
          f"- 结束显存：{used2}/{free2} MB"]
    mp = ROOT / "docs" / f"perf-limits-{stamp}.md"
    mp.write_text("\n".join(L) + "\n", encoding="utf-8")
    log(f"已写 {jp} / {mp}")
    return 0


if __name__ == "__main__":
    sys.exit(main())