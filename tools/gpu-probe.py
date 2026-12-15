"""推理中连续采样 GPU 状态，用来定位「同配置不同吞吐」的真实原因。

用法：python tools\\gpu-probe.py [--seconds 40] [--tokens 512]

一次长请求（默认 512 token，约 10s 级）在后台线程发，前台每 1s 采一次 nvidia-smi，
把 SM 频率 / 显存频率 / P-state / 功耗 / 显存 打成一张表，末尾给各指标的最大最小值。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(r"E:\PowerFocus")
PORT = 18090
KEY_FILE = ROOT / ".model_key"
MODEL = "Qwen3-8B"


def key() -> str:
    return KEY_FILE.read_text(encoding="utf-8").strip()


def long_request(tokens: int, out: dict) -> None:
    body = json.dumps({
        "model": MODEL,
        "messages": [{"role": "user", "content": "详细说明显存带宽、SM 频率、功耗墙三者如何共同决定大模型推理吞吐。"}],
        "max_tokens": tokens, "temperature": 0, "stream": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/v1/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key()}"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            d = json.loads(r.read().decode("utf-8"))
        tm = d.get("timings") or {}
        out["tok_s"] = round(tm.get("predicted_per_second", 0), 2)
        out["tokens"] = (d.get("usage") or {}).get("completion_tokens")
        out["wall"] = round(time.time() - t0, 2)
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"


def sample() -> dict | None:
    q = ("clocks.sm,clocks.mem,clocks.max.sm,clocks.max.mem,pstate,"
         "power.draw,power.limit,memory.used,utilization.gpu,temperature.gpu")
    try:
        r = subprocess.run(["nvidia-smi", f"--query-gpu={q}", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=8)
        p = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]
        return {"sm": p[0], "mem": p[1], "sm_max": p[2], "mem_max": p[3], "pstate": p[4],
                "pw": p[5], "pw_limit": p[6], "vram": p[7], "util": p[8], "temp": p[9]}
    except Exception:
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=40)
    ap.add_argument("--tokens", type=int, default=512)
    a = ap.parse_args()

    out: dict = {}
    t = threading.Thread(target=long_request, args=(a.tokens, out), daemon=True)
    t.start()
    print(f"{'t':>4} {'SM':>6} {'SMmax':>6} {'MEM':>7} {'MEMmax':>7} {'P':>3} "
          f"{'W':>6} {'Wlim':>6} {'VRAM':>6} {'util':>4} {'°C':>3}")
    rows = []
    t0 = time.time()
    while t.is_alive() and time.time() - t0 < a.seconds:
        s = sample()
        if s:
            rows.append(s)
            print(f"{time.time()-t0:4.1f} {s['sm']:>6} {s['sm_max']:>6} {s['mem']:>7} "
                  f"{s['mem_max']:>7} {s['pstate']:>3} {s['pw']:>6} {s['pw_limit']:>6} "
                  f"{s['vram']:>6} {s['util']:>4} {s['temp']:>3}")
        time.sleep(1)
    t.join(timeout=300)

    print("\n=== 请求结果 ===")
    print(json.dumps(out, ensure_ascii=False))
    if rows:
        sms = sorted({r["sm"] for r in rows})
        mems = sorted({r["mem"] for r in rows})
        pw = [float(r["pw"]) for r in rows if r["pw"].replace(".", "").isdigit()]
        print(f"\nSM 频率出现值: {sms}")
        print(f"显存频率出现值: {mems}   (上限 {rows[0]['mem_max']} MHz)")
        if pw:
            print(f"功耗 峰值 {max(pw)} W / 均值 {sum(pw)/len(pw):.1f} W   (上限 {rows[0]['pw_limit']} W)")
        print(f"显存占用 {rows[0]['vram']}-{rows[-1]['vram']} MiB")
    return 0


if __name__ == "__main__":
    sys.exit(main())