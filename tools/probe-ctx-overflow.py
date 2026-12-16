# -*- coding: utf-8 -*-
"""上下文边界探针：超窗请求到底会发生什么。

刚才 bench-limits 的"边界轴"打到一半整个 llama-server 进程没了（18090 拒绝连接），
需要确认：是可复现的崩溃，还是偶发；边界在哪；（以及修之前先拿到证据）。

阶梯：warmup → 7000 → 7800 → 8120 → 超窗(8300) → 大增(12000) → max_tokens 超窗
每一步之后都探活 /v1/models 与进程表。

用法（router 未启动会自动起）：
  python -u tools\\probe-ctx-overflow.py
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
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
FILLER = "这是一段用于测试长上下文边界的填充文本，内容并不重要，但需要被模型完整读入并计算注意力。"


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def key() -> str:
    try:
        return (ROOT / ".model_key").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def http(path: str, body: dict | None = None, timeout: float = 300):
    url = f"http://127.0.0.1:{PORT}{path}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    k = key()
    if k:
        headers["Authorization"] = f"Bearer {k}"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def alive() -> dict:
    """服务 + 进程双探。"""
    try:
        m = http("/v1/models", timeout=6)
        up = bool(m.get("data"))
    except Exception:  # noqa: BLE001
        up = False
    try:
        out = subprocess.run(
            [r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", "-NoProfile", "-Command",
             "(Get-Process llama-server -ErrorAction SilentlyContinue | Measure-Object).Count"],
            capture_output=True, text=True, timeout=20).stdout.strip()
        n = int(out) if out.isdigit() else -1
    except Exception:  # noqa: BLE001
        n = -1
    return {"http": up, "llama_procs": n}


def tokens_len(text: str) -> int:
    # router 的 /tokenize 必须带 model（不带回 400 "model name is missing"），
    # 且走的是已驻留模型，30ms 内返回。这是预检能落地的前提。
    js = http("/tokenize", {"content": text, "model": MODEL}, timeout=60)
    return len(js.get("tokens") or [])


def make_exact(target: int, tag: int) -> tuple[str, int]:
    """拼 content token 数 ≈ target 的文本；每次开头放唯一编号避免前缀缓存。"""
    head = f"[探针{tag}] "
    lo, hi = 1, 4000
    best = (head, tokens_len(head))
    while lo <= hi:
        mid = (lo + hi) // 2
        text = head + FILLER * mid
        c = tokens_len(text)
        if c < target:
            lo = mid + 1
            if c > best[1]:
                best = (text, c)
        else:
            hi = mid - 1
    return best


def try_chat(text: str, max_tokens: int) -> dict:
    t0 = time.perf_counter()
    try:
        js = http("/v1/chat/completions", {
            "model": MODEL, "max_tokens": max_tokens, "temperature": 0,
            "messages": [{"role": "user", "content": text}],
        }, timeout=600)
        tm = js.get("timings") or {}
        return {"kind": "ok", "wall": round(time.perf_counter() - t0, 2),
                "prompt_n": tm.get("prompt_n"), "predicted_n": tm.get("predicted_n"),
                "prompt_tps": round(tm["prompt_per_second"], 1) if tm.get("prompt_per_second") else None,
                "predicted_tps": round(tm["predicted_per_second"], 2) if tm.get("predicted_per_second") else None}
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:500]
        except Exception:  # noqa: BLE001
            pass
        return {"kind": "http_error", "status": e.code, "body": body,
                "wall": round(time.perf_counter() - t0, 2)}
    except Exception as e:  # noqa: BLE001
        return {"kind": "exception", "detail": f"{type(e).__name__}: {e}",
                "wall": round(time.perf_counter() - t0, 2)}


def router(action: str) -> None:
    p = subprocess.run([PWSH, "-NoProfile", "-File", str(ROOT / "tools" / "model-router.ps1"),
                        "-Action", action, "-Port", str(PORT)],
                       capture_output=True, text=True, timeout=120,
                       encoding="utf-8", errors="replace")
    log(f"router {action} rc={p.returncode} {((p.stdout or '') + (p.stderr or ''))[-200:].strip()}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-restart", action="store_true")
    a = ap.parse_args()

    st = alive()
    log(f"起始状态 {st}")
    if not st["http"] and not a.no_restart:
        router("start")
        time.sleep(2)
        st = alive()
        log(f"启动后 {st}")

    res = {"at": datetime.now().isoformat(timespec="seconds"), "steps": []}

    def record(name: str, r: dict, extra: dict | None = None):
        item = {"name": name, **r}
        if extra:
            item.update(extra)
        res["steps"].append(item)
        log(f"{name}: {json.dumps(item, ensure_ascii=False)[:400]}")

    # 热身（触发按需加载）
    r = try_chat("你好，只回答一个字。", 8)
    record("warmup", r)

    ladder = [(7000, 64), (7800, 64), (8100, 64), (8300, 64), (12000, 64)]
    for i, (target, gen) in enumerate(ladder, 1):
        text, n = make_exact(target, i)
        log(f"step {i}: 目标 {target} token，实际 content {n} token，max_tokens={gen}")
        r = try_chat(text, gen)
        st2 = alive()
        record(f"prompt~{target}+gen{gen}", r, {"content_tokens": n, "alive_after": st2})
        if not st2["http"]:
            log(f"服务在 prompt~{target} 后没了，停止阶梯。")
            break

    # max_tokens 单边超窗（prompt 很短）
    if alive()["http"]:
        r = try_chat("数一下从一到十。", 9000)
        st2 = alive()
        record("short_prompt+max_tokens9000", r, {"alive_after": st2})

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    jp = ROOT / "tools" / f"probe-ctx-overflow-{stamp}.json"
    jp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"已写 {jp}")
    return 0


if __name__ == "__main__":
    sys.exit(main())