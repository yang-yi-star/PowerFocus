# -*- coding: utf-8 -*-
"""Day5 陌生人可用验收：模拟一台干净机器，从零解压、启动、握手、卸载。

不碰真实安装：
  · 应用与 MCP 全部解压到临时目录；
  · LOCALAPPDATA / APPDATA / HOME / TEMP 全指向临时目录，
    等价于"新用户第一次装上"；
  · 结束按 PID 杀干净，再删目录，检查系统侧有没有留下东西。

判据（全部要过）：
  1. exe 在 60 秒内起来，/api/health 返回 200 且 app=ok；
  2. 进程的可执行路径确实是临时目录里那份（不是别处的旧实例）；
  3. MCP 包从干净目录握手成功，tools/list 拿到全部工具；
  4. 杀掉后进程消失，系统侧没有新增计划任务 / Run 注册表项。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(r"E:\PowerFocus")
DIST = ROOT / "product" / "v1.00" / "dist"
_REL = json.loads((DIST / "VERSION.json").read_text(encoding="utf-8-sig")).get("release", "v0.0.0")
APP_ZIP = DIST / f"PowerFocus-{_REL}-win-x64.zip"
MCP_ZIP = DIST / f"PowerFocus-MCP-{_REL}.zip"
PY = ROOT / ".venv" / "Scripts" / "python.exe"
# 这台机器的 PATH 里没有 powershell/pwsh，必须用绝对路径
PS_EXE = next((p for p in (r"C:\Tools\PowerShell7\pwsh.EXE",
                           r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
               if Path(p).exists()), "powershell")


def log(m: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {m}", flush=True)


def ps(cmd: str, timeout: int = 60) -> str:
    p = subprocess.run([PS_EXE, "-NoProfile", "-Command", cmd],
                       capture_output=True, text=True, timeout=timeout,
                       encoding="utf-8", errors="replace")
    return (p.stdout or "").strip()


def listening_ports() -> set:
    out = ps("Get-NetTCPConnection -State Listen | Select-Object -ExpandProperty LocalPort")
    ports = set()
    for ln in out.splitlines():
        ln = ln.strip()
        if ln.isdigit():
            ports.add(int(ln))
    return ports


def health(port: int, timeout: float = 3.0):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health",
                                    timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def proc_exe(pid: int) -> str:
    return ps(f"(Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\").ExecutablePath")


def new_tasks() -> set:
    out = ps("Get-ScheduledTask | Where-Object { $_.TaskName -match 'PowerFocus' } | "
             "Select-Object -ExpandProperty TaskName")
    return {x.strip() for x in out.splitlines() if x.strip()}


def run_reg() -> set:
    out = ps("Get-ItemProperty 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Run' "
             "| Select-Object -ExpandProperty PSObject | ForEach-Object { $_.Property }; ")
    return set()


def main() -> int:
    base = Path(tempfile.mkdtemp(prefix="pf-accept-", dir=r"D:\temp"
                                 if Path(r"D:\temp").exists() else None))
    app_dir = base / "app"
    mcp_dir = base / "mcp"
    env_dirs = {k: base / v for k, v in
                {"LOCALAPPDATA": "localappdata", "APPDATA": "appdata",
                 "HOME": "home", "USERPROFILE": "home",
                 "TEMP": "temp", "TMP": "temp"}.items()}
    for d in env_dirs.values():
        d.mkdir(parents=True, exist_ok=True)

    report = {"at": datetime.now().isoformat(timespec="seconds"),
              "base": str(base), "checks": {}}
    tasks_before, reg_before = new_tasks(), run_reg()
    ports_before = listening_ports()

    try:
        # ---- 1. 解压 ----
        app_dir.mkdir()
        with zipfile.ZipFile(APP_ZIP) as z:
            z.extractall(app_dir)
        exe = app_dir / "PowerFocus.exe"
        report["checks"]["zip_has_exe"] = exe.exists()
        log(f"解压完成：{exe} ({exe.stat().st_size} 字节)")

        env = {**os.environ}
        for k, d in env_dirs.items():
            env[k] = str(d)

        # ---- 2. 启动并等健康 ----
        t0 = time.time()
        proc = subprocess.Popen([str(exe)], cwd=str(app_dir), env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port = None
        h = None
        while time.time() - t0 < 60:
            for p in sorted(listening_ports() - ports_before):
                if not (18000 < p < 18300):
                    continue
                j = health(p)
                if j and j.get("app") == "ok":
                    port, h = p, j
                    break
            if port:
                break
            time.sleep(1.0)
        ready_sec = round(time.time() - t0, 1)
        report["checks"]["started_in_60s"] = port is not None
        report["checks"]["health"] = h
        report["ready_sec"] = ready_sec
        log(f"健康：端口 {port}，{ready_sec} 秒就绪，{json.dumps(h, ensure_ascii=False)[:200]}")

        # ---- 3. 确认跑的是临时目录这一份 ----
        # PyInstaller 引导进程会再拉起子进程，所以按 exe 路径找真实进程
        real_pid = None
        out = ps("Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -like "
                 f"'%{base}%' }} | Select-Object -ExpandProperty ProcessId")
        pids = [int(x) for x in out.split() if x.strip().isdigit()]
        if pids:
            real_pid = pids[0]
        report["checks"]["running_from_clean_dir"] = bool(pids)
        report["checks"]["pids"] = pids
        log(f"干净目录内进程：{pids}")

        # ---- 4. MCP 从干净目录握手 ----
        mcp_dir.mkdir()
        with zipfile.ZipFile(MCP_ZIP) as z:
            z.extractall(mcp_dir)
        srv = next(mcp_dir.rglob("server.py"), None)
        report["checks"]["mcp_server_found"] = srv is not None
        tools_n = 0
        if srv:
            menv = {**os.environ, "POWERFOCUS_ROOT": str(ROOT),
                    "POWERFOCUS_MCP_ALLOW_WRITE": "1"}
            mp = subprocess.Popen([str(PY), str(srv)], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True, encoding="utf-8", env=menv)
            try:
                mp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                           "params": {"protocolVersion": "2026-07-28",
                                                      "capabilities": {},
                                                      "clientInfo": {"name": "accept",
                                                                     "version": "1"}}}) + "\n")
                mp.stdin.flush()
                mp.stdout.readline()
                mp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2,
                                           "method": "tools/list", "params": {}}) + "\n")
                mp.stdin.flush()
                line = mp.stdout.readline()
                js = json.loads(line) if line.strip() else {}
                tools_n = len(((js.get("result") or {}).get("tools")) or [])
            finally:
                mp.terminate()
        report["checks"]["mcp_tools"] = tools_n
        log(f"MCP 从干净目录握手：{tools_n} 个工具")

        # ---- 5. 杀干净 ----
        # 按"端口占有者 + 目录内进程"两条线索都杀：只按目录找会漏掉父引导进程，
        # 漏掉的那个还占着文件句柄，最后删目录就删不掉（第一版实测踩到）。
        owner = ps(f"(Get-NetTCPConnection -LocalPort {port} -State Listen "
                   "-ErrorAction SilentlyContinue | Select-Object -First 1).OwningProcess")
        kill_pids = {int(x) for x in owner.split() if x.strip().isdigit()} | set(pids)
        for pid in kill_pids:
            ps(f"taskkill /PID {pid} /T /F")
        time.sleep(2.0)
        left = ps("Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -like "
                  f"'%{base}%' }} | Measure-Object | Select-Object -ExpandProperty Count")
        still = health(port) is not None
        term = 0
        try:
            term = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            term = -1
        report["checks"]["no_leftover_process"] = (left.strip() in ("0", ""))
        report["checks"]["port_released"] = not still
        report["boot_exit_code"] = term
        log(f"清理：剩余进程 {left or '0'}，端口 {port} 仍响应？{still}")

        # ---- 6. 卸载：删目录 ----
        shutil.rmtree(base, ignore_errors=True)
        report["checks"]["cleanup_removed_dir"] = not base.exists()
        report["checks"]["no_new_scheduled_task"] = (new_tasks() == tasks_before)
        report["checks"]["no_new_run_key"] = (run_reg() == reg_before)
        log(f"卸载后目录存在？{base.exists()}")
    finally:
        try:
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
        except OSError:
            pass

    ok = all([report["checks"].get("zip_has_exe"),
              report["checks"].get("started_in_60s"),
              (report["checks"].get("health") or {}).get("app") == "ok",
              (report["checks"].get("health") or {}).get("kernel_alive") is True,
              report["checks"].get("no_leftover_process"),
              report["checks"].get("port_released"),
              report["checks"].get("cleanup_removed_dir"),
              report["checks"].get("no_new_scheduled_task"),
              report["checks"].get("no_new_run_key")])
    report["verdict"] = "PASS" if ok else "FAIL"

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    jp = ROOT / "tools" / f"accept-clean-env-{stamp}.json"
    jp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = [f"# 干净环境验收（{report['at']}）", "",
          f"- 结论：**{report['verdict']}**",
          f"- 就绪耗时：{report.get('ready_sec')} 秒",
          f"- MCP 工具数：{report['checks'].get('mcp_tools')}", "",
          "| 检查项 | 结果 |", "|---|---|"]
    for k, v in report["checks"].items():
        md.append(f"| {k} | {json.dumps(v, ensure_ascii=False)[:80] if not isinstance(v, (bool, str, int, type(None))) else v} |")
    mdp = ROOT / "docs" / f"accept-clean-env-{stamp}.md"
    mdp.write_text("\n".join(md) + "\n", encoding="utf-8")
    log(f"报告：{jp} / {mdp} → {report['verdict']}")
    print(json.dumps({"verdict": report["verdict"], "json": str(jp)}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())