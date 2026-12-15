"""争抢实验：后台 CPU 负载会不会拖慢 GPU 推理，PowerFocus 的调度能不能救回来。

背景（已实测）：这台机器 GPU 功耗上限在 115W 与 99W 之间摆动，SM 时钟会掉到 2100MHz，
推理吞吐 52 tok/s ↔ 36 tok/s 摆动。猜测机制是笔记本 Dynamic Boost 按 CPU 功耗动态分配 GPU 预算。

实验条件（每个条件测 3 轮 × 256 token，取中位）：
  A clean      只跑推理
  B noisy      8 个 node 满载进程（散落在 32 个逻辑核上）
  C affinity   同样的 8 个进程，但亲和性锁到 2 个核（PowerFocus 的 affinity 动作）
  D saturate   24 个满载进程，压满 CPU

判读：B < A 说明 CPU 负载确实拖慢 GPU；C > B 说明 affinity 是真有效的调度动作；
D 给出 CPU 全满时的吞吐下限。

用法：python tools\\bench-contention.py [--tokens 256] [--rounds 3]
"""
from __future__ import annotations

import ctypes
import json
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(r"E:\PowerFocus")
PORT = 18090
KEY_FILE = ROOT / ".model_key"
MODEL = "Qwen3-8B"
PROMPT = "用五句话说明显存带宽对推理吞吐的影响，每句都要完整，不要举例。"
NODE = ROOT / "versions" / "v0.10" / "engines" / "Node" / "node-v26.13.1-win-x64" / "node.exe"


def key() -> str:
    return KEY_FILE.read_text(encoding="utf-8").strip()


def chat(max_tokens: int) -> dict:
    body = json.dumps({
        "model": MODEL,
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": max_tokens, "temperature": 0, "seed": 42, "stream": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/v1/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key()}"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=600) as r:
        d = json.loads(r.read().decode("utf-8"))
    tm = d.get("timings") or {}
    return {"tok_s": round(tm.get("predicted_per_second", 0), 2),
            "wall": round(time.time() - t0, 2),
            "tokens": (d.get("usage") or {}).get("completion_tokens", 0)}


def measure(rounds: int, max_tokens: int) -> dict:
    rows = []
    for i in range(rounds):
        try:
            rows.append(chat(max_tokens))
        except Exception as e:
            print(f"    轮 {i+1} 失败: {type(e).__name__}: {e}", flush=True)
    vals = [r["tok_s"] for r in rows if r["tok_s"]]
    return {"median": round(statistics.median(vals), 2) if vals else 0.0,
            "min": min(vals) if vals else 0.0, "max": max(vals) if vals else 0.0,
            "rows": rows}


def spawn_spinners(n: int) -> list:
    exe = str(NODE) if NODE.exists() else "python"
    code = "while(true){}" if NODE.exists() else "while True: pass"
    procs = []
    for _ in range(n):
        if NODE.exists():
            p = subprocess.Popen([exe, "-e", code],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            p = subprocess.Popen([sys.executable, "-c", code],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        procs.append(p)
    return procs


def set_affinity(pids: list[int], cores: int) -> int:
    """把进程亲和性锁到前 cores 个逻辑核。返回成功的个数。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    PROCESS_SET_INFORMATION = 0x0200
    PROCESS_QUERY_INFORMATION = 0x0400
    ok = 0
    mask = (1 << cores) - 1
    for pid in pids:
        h = kernel32.OpenProcess(PROCESS_SET_INFORMATION | PROCESS_QUERY_INFORMATION, False, pid)
        if not h:
            continue
        if kernel32.SetProcessAffinityMask(h, ctypes.c_size_t(mask)):
            ok += 1
        kernel32.CloseHandle(h)
    return ok


def cpu_load() -> int:
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average"],
            capture_output=True, text=True, timeout=20)
        return int(float(r.stdout.strip()))
    except Exception:
        return -1


def gpu_now() -> str:
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=clocks.sm,power.draw,power.limit,temperature.gpu",
             "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=8)
        return r.stdout.strip()
    except Exception:
        return "n/a"


def main() -> int:
    tokens, rounds = 256, 3
    if "--tokens" in sys.argv:
        tokens = int(sys.argv[sys.argv.index("--tokens") + 1])
    if "--rounds" in sys.argv:
        rounds = int(sys.argv[sys.argv.index("--rounds") + 1])

    result: dict = {"generated_at": datetime.now().isoformat(timespec="seconds"),
                    "model": MODEL, "max_tokens": tokens, "rounds": rounds}

    # A: 干净
    print("\n=== A clean（只跑推理）===", flush=True)
    print(f"  CPU 负载 {cpu_load()}%  GPU {gpu_now()}", flush=True)
    result["clean"] = measure(rounds, tokens)
    print(f"  中位 {result['clean']['median']} tok/s", flush=True)

    # B: 8 个满载进程
    print("\n=== B noisy（8 个 node 满载，不调度）===", flush=True)
    sp = spawn_spinners(8)
    time.sleep(6)
    print(f"  CPU 负载 {cpu_load()}%  GPU {gpu_now()}", flush=True)
    result["noisy"] = measure(rounds, tokens)
    print(f"  中位 {result['noisy']['median']} tok/s", flush=True)

    # C: 同样 8 个进程，亲和性锁 2 核
    print("\n=== C affinity（同样 8 个进程，锁到 2 个核）===", flush=True)
    n = set_affinity([p.pid for p in sp], 2)
    time.sleep(6)
    print(f"  已锁核 {n}/8  CPU 负载 {cpu_load()}%  GPU {gpu_now()}", flush=True)
    result["affinity"] = measure(rounds, tokens)
    print(f"  中位 {result['affinity']['median']} tok/s", flush=True)

    # D: 24 个满载进程压满 CPU
    print("\n=== D saturate（24 个满载，压满 CPU）===", flush=True)
    sp2 = spawn_spinners(24)
    time.sleep(8)
    print(f"  CPU 负载 {cpu_load()}%  GPU {gpu_now()}", flush=True)
    result["saturate"] = measure(rounds, tokens)
    print(f"  中位 {result['saturate']['median']} tok/s", flush=True)

    for p in sp + sp2:
        try:
            p.kill()
        except Exception:
            pass
    time.sleep(2)

    a = result["clean"]["median"] or 1
    print("\n=== 汇总 ===")
    for k, label in [("clean", "A 干净"), ("noisy", "B 8进程"),
                     ("affinity", "C 8进程锁2核"), ("saturate", "D 24进程")]:
        v = result[k]["median"]
        print(f"  {label:<14} {v:>6} tok/s   {v/a*100-100:+.1f}% vs A")

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    out = ROOT / "tools" / f"bench-contention-{stamp}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())