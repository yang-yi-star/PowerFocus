# -*- coding: utf-8 -*-
"""长稳定量监测（Day6 的务实版）。

原计划是 24 小时压测，但这台机器同时在跑训练（占 7 GB 显存 + 33 GB 提交内存），
拿满负载压它只会互相伤害。改成"只读数、不施压"的常驻监测：
  · 每 30 秒：应用健康、MCP 工具面、GPU 显存/功率、提交内存、驱动复位事件
  · 每 5 分钟：写一行摘要到日志
  · 结束时给一份统计：可用率、最大内存、异常次数

能证明的是"长时间不崩、不泄漏、状态可查"；吞吐结论仍由 bench 系列负责。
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
NVSMI = r"C:\Windows\System32\nvidia-smi.exe"
PY = ROOT / ".venv" / "Scripts" / "python.exe"
SERVER = ROOT / "mcp" / "powerfocus_mcp" / "server.py"
PS = next((p for p in (r"C:\Tools\PowerShell7\pwsh.EXE",
                       r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
           if Path(p).exists()), "powershell")


def now() -> str:
    return datetime.now().strftime("%m-%d %H:%M:%S")


def gpu() -> dict:
    try:
        out = subprocess.run([NVSMI, "--query-gpu=memory.used,memory.free,"
                                      "utilization.gpu,power.draw,temperature.gpu",
                              "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=15).stdout.strip()
        used, free, util, pw, temp = [x.strip() for x in out.split(",")]
        return {"used": int(used), "free": int(free), "util": int(util),
                "power": float(pw), "temp": int(temp)}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def commit() -> dict:
    try:
        out = subprocess.run([PS, "-NoProfile", "-Command",
                              "$o=Get-CimInstance Win32_OperatingSystem;"
                              "'{0},{1}' -f [int]($o.FreeVirtualMemory/1KB),[int]($o.TotalVirtualMemorySize/1KB)"],
                             capture_output=True, text=True, timeout=20).stdout.strip()
        free_mb, total_mb = [int(x) for x in out.split(",")]
        return {"free_mb": free_mb, "total_mb": total_mb}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def health() -> dict:
    for port in (18080, 18081, 18082):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health",
                                        timeout=3) as r:
                js = json.loads(r.read().decode("utf-8", "replace"))
                js["port"] = port
                return js
        except (urllib.error.URLError, OSError, ValueError):
            continue
    return {}


def mcp_ok() -> tuple[bool, int]:
    try:
        p = subprocess.Popen([str(PY), str(SERVER)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, encoding="utf-8")
        try:
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                      "params": {"protocolVersion": "2026-07-28",
                                                 "capabilities": {},
                                                 "clientInfo": {"name": "soak",
                                                                "version": "1"}}}) + "\n")
            p.stdin.flush()
            p.stdout.readline()
            p.stdin.write('{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n')
            p.stdin.flush()
            line = p.stdout.readline()
            js = json.loads(line) if line.strip() else {}
            n = len(((js.get("result") or {}).get("tools")) or [])
            return n > 0, n
        finally:
            p.terminate()
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, 0


def resets() -> int:
    try:
        out = subprocess.run([PS, "-NoProfile", "-Command",
                              "(Get-WinEvent -FilterHashtable @{LogName='System';"
                              "ProviderName='nvlddmkm';Id=153} -MaxEvents 200 "
                              "-ErrorAction SilentlyContinue | Measure-Object).Count"],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return int(out) if out.isdigit() else -1
    except (OSError, subprocess.SubprocessError):
        return -1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=4.0)
    ap.add_argument("--every", type=int, default=30)
    a = ap.parse_args()

    logp = ROOT / "logs" / "soak.log"
    end = time.time() + a.hours * 3600
    samples, bad_mcp, bad_health = 0, 0, 0
    max_used = 0
    min_commit = 10 ** 9
    r0 = resets()

    def L(msg: str) -> None:
        line = f"{now()}  {msg}"
        print(line, flush=True)
        with logp.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    L(f"=== 长稳监测开始：{a.hours} 小时，间隔 {a.every}s，驱动复位基线 {r0} ===")
    while time.time() < end:
        samples += 1
        h = health()
        ok, n = mcp_ok()
        g = gpu()
        c = commit()
        if not h.get("app") == "ok":
            bad_health += 1
        if not ok:
            bad_mcp += 1
        if g:
            max_used = max(max_used, g["used"])
        if c:
            min_commit = min(min_commit, c["free_mb"])
        if samples % 10 == 1:
            L(f"#{samples} health={'ok' if h.get('app') == 'ok' else 'DOWN'}"
              f"({h.get('version', '-')},kernel={h.get('kernel_alive')})"
              f" mcp={'ok' if ok else 'FAIL'}({n} 工具)"
              f" gpu={g.get('used', '?')}MB/{g.get('util', '?')}%/{g.get('power', '?')}W"
              f" 提交可用={c.get('free_mb', '?')}MB")
        time.sleep(max(5, a.every))

    r1 = resets()
    summary = {"hours": a.hours, "samples": samples,
               "health_down": bad_health, "mcp_fail": bad_mcp,
               "max_vram_mb": max_used, "min_commit_free_mb": min_commit,
               "driver_resets_new": (r1 - r0) if (r0 >= 0 and r1 >= 0) else None}
    L(f"=== 结束：{json.dumps(summary, ensure_ascii=False)} ===")
    sp = ROOT / "tools" / f"soak-{datetime.now():%Y%m%d-%H%M}.json"
    sp.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if bad_health == 0 and bad_mcp == 0 else 1


if __name__ == "__main__":
    sys.exit(main())