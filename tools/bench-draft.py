# -*- coding: utf-8 -*-
"""投机解码 A/B：draft 模型开/关的真实吞吐对比。

为什么值得单独测：8B Q4 全上卡时瓶颈是显存带宽（实测持续态 36 tok/s、
突发态 52 tok/s，功率贴 100~110 W），改 CPU 侧参数全在噪声里。投机解码
省的是"大模型 forward 的次数"，是少数还能真提速的手段。

用法：
  python tools/bench-draft.py                 # 直接测（假定 GPU 现在空闲）
  python tools/bench-draft.py --wait-free 120 # 等 GPU 空闲最多 120 分钟再测
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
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
DRAFT = os.environ.get("PF_DRAFT") or r"D:\Model_Zone\qwen2.5-0.5b-instruct-q4_k_m.gguf"
PSX = next((p for p in (r"C:\Tools\PowerShell7\pwsh.EXE",
                         r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
            if Path(p).exists()), "powershell")
ENGINE = Path(r"E:\Program Files\llama.cpp\bin\llama-server.exe")
PORT = 18090
MODEL = "Qwen3-8B"
PROMPT = "用五句话解释显存带宽为什么决定本地大模型的推理速度。"


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def key() -> str:
    try:
        return (ROOT / ".model_key").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def gpu_free_mb() -> int | None:
    try:
        out = subprocess.run([NVSMI, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=20).stdout.strip()
        return int(out.splitlines()[0].strip())
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def training_running() -> bool:
    # PATH 里没有 powershell/pwsh，必须绝对路径；否则 FileNotFound 会被当成"在跑"，
    # 于是永远等不到窗口（实测卡了两轮才发现）。
    try:
        out = subprocess.run(
            [PSX, "-NoProfile", "-Command",
             "(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
             "Where-Object { $_.CommandLine -match 'train_offload' } | Measure-Object).Count"],
            capture_output=True, text=True, timeout=30).stdout.strip()
        return out not in ("", "0")
    except (OSError, subprocess.SubprocessError) as e:
        log(f"查训练进程失败（按在跑处理）：{e}")
        return True   # 查不清就当它在跑，保守


def ensure_engine() -> bool:
    if ENGINE.exists():
        return True
    for alt in ENGINE.parent.glob("llama-server.exe.disabled_by_train*"):
        try:
            alt.rename(ENGINE)
            log(f"引擎自愈：{alt.name} → llama-server.exe")
            return True
        except OSError as e:
            log(f"引擎自愈失败：{e}")
    return False


def wait_free(minutes: int, need_mb: int = 6800) -> bool:
    """等一个能安全跑基准的窗口：GPU 空且没有训练进程。"""
    if minutes <= 0:
        return True
    deadline = time.time() + minutes * 60
    ok_streak = 0
    while time.time() < deadline:
        free = gpu_free_mb()
        busy = training_running()
        if free is not None and free >= need_mb and not busy:
            ok_streak += 1
            if ok_streak >= 2:
                log(f"窗口出现：空闲 {free} MB，训练未运行")
                return True
        else:
            ok_streak = 0
            log(f"等窗口：空闲 {free} MB，训练{'在跑' if busy else '未跑'}（剩 {int((deadline - time.time()) / 60)} 分）")
        time.sleep(20)
    return False


def router(action: str, extra: list[str] | None = None) -> tuple[int, str]:
    cmd = [PWSH, "-NoProfile", "-File", str(ROOT / "tools" / "model-router.ps1"),
           "-Action", action, "-Port", str(PORT)]
    if extra:
        cmd += extra
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=420,
                       encoding="utf-8", errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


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


def wait_ready(timeout: float = 180) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            js = http("/v1/models", timeout=5)
            if js.get("data"):
                return True
        except (urllib.error.URLError, OSError, ValueError):
            pass
        time.sleep(1.5)
    return False


def one_round(tokens: int) -> dict:
    t0 = time.perf_counter()
    js = http("/v1/chat/completions", {
        "model": MODEL, "max_tokens": tokens, "temperature": 0,
        "messages": [{"role": "user", "content": PROMPT}],
    })
    wall = time.perf_counter() - t0
    u = js.get("usage") or {}
    ct = u.get("completion_tokens") or 0
    tm = js.get("timings") or {}
    return {
        "wall": round(wall, 2),
        "completion_tokens": ct,
        "tok_per_sec": round(ct / wall, 2) if wall > 0 else None,
        "server_tps": round(tm["predicted_per_second"], 2) if tm.get("predicted_per_second") else None,
        "draft_n": tm.get("draft_n"),
        "draft_n_accepted": tm.get("draft_n_accepted"),
    }


def variant(name: str, with_draft: bool, rounds: int, tokens: int) -> dict:
    log(f"=== 变体 {name}（draft {'开' if with_draft else '关'}）===")
    router("stop")
    extra = ["-Model", MODEL]
    if with_draft:
        extra += ["-DraftModel", DRAFT, "-DraftNMax", "8", "-DraftNgl", "99"]
    rc, out = router("start", extra)
    if rc != 0:
        return {"variant": name, "error": f"start 失败 rc={rc}: {out[-400:]}"}
    if not wait_ready():
        router("stop")
        return {"variant": name, "error": "router 180 秒内未就绪"}
    try:
        one_round(16)            # 热身（含模型进显存），不计入
    except (urllib.error.URLError, OSError, ValueError) as e:
        router("stop")
        return {"variant": name, "error": f"热身失败: {e}"}
    rs = []
    for i in range(rounds):
        try:
            r = one_round(tokens)
        except (urllib.error.URLError, OSError, ValueError) as e:
            rs.append({"error": str(e)})
            continue
        rs.append(r)
        log(f"  轮 {i + 1}/{rounds}: {r['tok_per_sec']} tok/s（wall {r['wall']}s，"
            f"{r['completion_tokens']} tok，服务端 {r['server_tps']}，"
            f"draft {r['draft_n']}/{r['draft_n_accepted']}）")
    router("stop")
    good = [r["tok_per_sec"] for r in rs if r.get("tok_per_sec")]
    acc = [(r.get("draft_n"), r.get("draft_n_accepted")) for r in rs
           if r.get("draft_n")]
    rate = None
    if acc:
        n = sum(a for a, _ in acc if a)
        k = sum(b for _, b in acc if b)
        rate = round(k / n, 3) if n else None
    return {
        "variant": name, "with_draft": with_draft, "rounds": rs,
        "median_tps": round(statistics.median(good), 2) if good else None,
        "min_tps": min(good) if good else None,
        "max_tps": max(good) if good else None,
        "draft_accept_rate": rate,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--tokens", type=int, default=256)
    ap.add_argument("--wait-free", type=int, default=0, help="等 GPU 空闲最多几分钟")
    a = ap.parse_args()

    if not Path(DRAFT).exists():
        log(f"draft 模型不存在：{DRAFT}")
        return 2
    if not wait_free(a.wait_free):
        log("等不到空闲窗口，本次不测（不跟训练抢卡）")
        return 3
    if not ensure_engine():
        log("引擎还不可用，放弃")
        return 4

    off = variant("draft_off", False, a.rounds, a.tokens)
    on = variant("draft_on", True, a.rounds, a.tokens)
    res = {"at": datetime.now().isoformat(timespec="seconds"), "model": MODEL,
           "draft_model": DRAFT, "rounds": a.rounds, "tokens": a.tokens,
           "free_mb_before": gpu_free_mb(), "draft_off": off, "draft_on": on}

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    jp = ROOT / "tools" / f"bench-draft-{stamp}.json"
    jp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [f"# 投机解码 A/B（{res['at']}）", "",
             f"- 模型：{MODEL}，draft：{Path(DRAFT).name}（--spec-draft-n-max 8，ngl 99）",
             f"- 每轮 {a.tokens} token，{a.rounds} 轮取中位，temperature=0，同 prompt", ""]
    if off.get("median_tps") and on.get("median_tps"):
        sp = (on["median_tps"] / off["median_tps"] - 1) * 100
        lines += ["| 变体 | 中位 tok/s | 最低 | 最高 | draft 接受率 |", "|---|---|---|---|---|",
                  f"| draft 关 | {off['median_tps']} | {off['min_tps']} | {off['max_tps']} | — |",
                  f"| draft 开 | {on['median_tps']} | {on['min_tps']} | {on['max_tps']} | {on['draft_accept_rate']} |",
                  "", f"**净变化 {sp:+.1f}%**"]
    else:
        lines += [f"- draft 关：{json.dumps(off, ensure_ascii=False)[:400]}",
                  f"- draft 开：{json.dumps(on, ensure_ascii=False)[:400]}"]
    mp = ROOT / "docs" / f"perf-draft-{stamp}.md"
    mp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"结果已写：{jp} / {mp}")
    print(json.dumps({"off": off.get("median_tps"), "on": on.get("median_tps"),
                      "json": str(jp), "md": str(mp)}, ensure_ascii=False))
    return 0 if off.get("median_tps") and on.get("median_tps") else 1


if __name__ == "__main__":
    sys.exit(main())