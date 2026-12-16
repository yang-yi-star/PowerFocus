# -*- coding: utf-8 -*-
"""并行槽位 A/B：parallel=1 之外还有没有吞吐空间。

背景：bench-limits 实测 parallel=1 时并发 K=1..8 只是排队（聚合 39-40 tok/s），
并发不涨吞吐。llama.cpp 的连续批处理（parallel>1）让多条序列共享一次权重读取，
在显存带宽瓶颈的卡上理论上能把聚合吞吐抬起来——但每个槽位分到的上下文变小、
KV 显存也翻倍。这个脚本就量这件事：

  改 models-preset.local.ini（带备份，finally 里必定还原）
  → 重启 router → 冷加载 → 并发 K=1/2/4 × 128 token 量聚合 tok/s
  → 还原 preset 并重启 router 回原状

用法：
  python -u tools\\bench-parallel.py --parallel 2 --ctx 8192
  python -u tools\\bench-parallel.py --parallel 2 --ctx 16384 --kv-v q8_0
不传 --run-if-unchanged 也会跑；结果写 tools/bench-parallel-<stamp>.json + docs/perf-parallel-<stamp>.md
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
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
NVSMI = r"C:\Windows\System32\nvidia-smi.exe"
PORT = 18090
MODEL = "Qwen3-8B"
PROMPT = "用五句话解释显存带宽为什么决定本地大模型的推理速度。"
PRESET = ROOT / "models-preset.local.ini"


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
        p = [x.strip() for x in out.splitlines()[0].split(",")]
        return int(p[0]), int(p[1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None, None


def http(path: str, body: dict | None = None, timeout: float = 600):
    url = f"http://127.0.0.1:{PORT}{path}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    k = key()
    if k:
        headers["Authorization"] = f"Bearer {k}"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def router(action: str) -> tuple[int, str]:
    p = subprocess.run([PWSH, "-NoProfile", "-File", str(ROOT / "tools" / "model-router.ps1"),
                        "-Action", action, "-Port", str(PORT)],
                       capture_output=True, text=True, timeout=180,
                       encoding="utf-8", errors="replace")
    out = ((p.stdout or "") + (p.stderr or "")).strip()
    log(f"router {action} rc={p.returncode}: {out[-200:]}")
    return p.returncode, out


def wait_http(timeout: float = 90) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            js = http("/v1/models", timeout=5)
            if js.get("data"):
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.5)
    return False


def edit_preset(text: str, parallel: int, ctx: int | None, kv_v: str | None) -> str:
    lines = text.splitlines(keepends=True)
    sec = None
    hit_par = hit_c = hit_kv = False
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            sec = s[1:-1]
            continue
        if sec == "*" and re.match(r"^\s*parallel\s*=", s):
            lines[i] = f"parallel = {parallel}\n"
            hit_par = True
        if sec == MODEL:
            if ctx and re.match(r"^\s*c\s*=", s):
                lines[i] = f"c = {ctx}\n"
                hit_c = True
            if kv_v and re.match(r"^\s*cache-type-v\s*=", s):
                lines[i] = f"cache-type-v = {kv_v}\n"
                hit_kv = True
    if not hit_par:
        raise SystemExit("preset 里没找到 [*] parallel = 行，不敢乱改")
    if ctx and not hit_c:
        raise SystemExit("preset 里没找到 [%s] c = 行" % MODEL)
    if kv_v and not hit_kv:
        raise SystemExit("preset 里没找到 [%s] cache-type-v = 行" % MODEL)
    return "".join(lines)


def concurrency_point(k: int, tokens: int) -> dict:
    results: list[dict] = [{} for _ in range(k)]
    barrier = threading.Barrier(k)

    def worker(i: int):
        try:
            barrier.wait(timeout=30)
            t0 = time.perf_counter()
            js = http("/v1/chat/completions", {
                "model": MODEL, "max_tokens": tokens, "temperature": 0,
                "messages": [{"role": "user", "content": PROMPT}],
            })
            wall = time.perf_counter() - t0
            tm = js.get("timings") or {}
            results[i] = {"wall": round(wall, 2),
                          "predicted_n": tm.get("predicted_n"),
                          "predicted_tps": round(tm["predicted_per_second"], 2)
                          if tm.get("predicted_per_second") else None}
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
    return {"k": k, "span_sec": round(span, 2), "ok": len(ok), "failed": k - len(ok),
            "aggregate_tps": round(total_tok / span, 2) if span > 0 else None,
            "wall_median": round(statistics.median([r["wall"] for r in ok]), 2) if ok else None,
            "results": results}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--parallel", type=int, required=True)
    ap.add_argument("--ctx", type=int, default=0)
    ap.add_argument("--kv-v", default="")
    ap.add_argument("--tokens", type=int, default=128)
    a = ap.parse_args()

    orig = PRESET.read_text(encoding="utf-8")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak_dir = ROOT / "tools" / "backups"
    bak_dir.mkdir(parents=True, exist_ok=True)
    bak = bak_dir / f"models-preset.local.ini.{stamp}.bak"
    shutil.copy2(PRESET, bak)
    log(f"已备份 {PRESET.name} → {bak.relative_to(ROOT)}")

    res: dict = {"at": datetime.now().isoformat(timespec="seconds"),
                 "variant": {"parallel": a.parallel, "ctx": a.ctx or None,
                             "kv_v": a.kv_v or None},
                 "original_hash": __import__("hashlib").sha256(orig.encode()).hexdigest()}

    try:
        new = edit_preset(orig, a.parallel, a.ctx or None, a.kv_v or None)
        # 原文件是 LF。用默认 newline 会全转 CRLF——不是已知故障源，但没必要改文件风格。
        PRESET.write_text(new, encoding="utf-8", newline="\n")
        router("stop")
        router("start")
        if not wait_http(90):
            res["error"] = "router 90 秒内未就绪"
            return 1
        used, free = gpu_mem()
        res["vram_before_load"] = [used, free]
        t0 = time.perf_counter()
        try:
            http("/v1/chat/completions", {
                "model": MODEL, "max_tokens": 8, "temperature": 0,
                "messages": [{"role": "user", "content": "好"}],
            }, timeout=300)
            load_sec = round(time.perf_counter() - t0, 2)
        except Exception as e:  # noqa: BLE001
            res["error"] = f"冷加载失败：{type(e).__name__}: {e}"
            return 2
        used2, free2 = gpu_mem()
        res["load_sec"] = load_sec
        res["vram_after_load"] = [used2, free2]
        log(f"冷加载 {load_sec}s，显存 {used}→{used2} MB（free {free2}）")

        pts = []
        for k in (1, 2, 4):
            r = concurrency_point(k, a.tokens)
            pts.append(r)
            log(f"  K={k}: span={r['span_sec']}s agg={r['aggregate_tps']} tok/s "
                f"ok={r['ok']} fail={r['failed']}")
        res["concurrency"] = pts
    finally:
        # 还原：停止 → 拷回备份 → 校验哈希 → 重启 → 预热回常驻
        try:
            router("stop")
        except Exception as e:  # noqa: BLE001
            log(f"stop 失败：{e}")
        shutil.copy2(bak, PRESET)
        now_hash = __import__("hashlib").sha256(PRESET.read_bytes()).hexdigest()
        log(f"preset 已还原，哈希一致={now_hash == res['original_hash']}")
        res["restored"] = now_hash == res["original_hash"]
        try:
            router("start")
            wait_http(60)
            t0 = time.perf_counter()
            http("/v1/chat/completions", {
                "model": MODEL, "max_tokens": 8, "temperature": 0,
                "messages": [{"role": "user", "content": "好"}],
            }, timeout=300)
            res["reload_sec"] = round(time.perf_counter() - t0, 2)
            log(f"原配置已重启并预热（{res['reload_sec']}s）")
        except Exception as e:  # noqa: BLE001
            log(f"还原后重启/预热异常：{e}")

    jp = ROOT / "tools" / f"bench-parallel-{stamp}.json"
    jp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    v = res["variant"]
    L = [f"# 并行槽位实测（{res['at']}）", "",
         f"- 变体：parallel={v['parallel']}，ctx={v['ctx']}，cache-type-v={v['kv_v']}",
         f"- 冷加载 {res.get('load_sec')}s，显存 {res.get('vram_after_load')} MB（used/free）", ""]
    if res.get("concurrency"):
        L += ["| 并发 K | 总跨度(s) | 聚合 tok/s | 成功/失败 |", "|---|---|---|---|"]
        for r in res["concurrency"]:
            L.append(f"| {r['k']} | {r['span_sec']} | {r['aggregate_tps']} | {r['ok']}/{r['failed']} |")
    L += ["", f"- preset 已还原：{res.get('restored')}"]
    if res.get("error"):
        L += ["", f"- 错误：{res['error']}"]
    mp = ROOT / "docs" / f"perf-parallel-{stamp}.md"
    mp.write_text("\n".join(L) + "\n", encoding="utf-8")
    log(f"已写 {jp} / {mp}")
    return 0 if res.get("concurrency") else 1


if __name__ == "__main__":
    sys.exit(main())