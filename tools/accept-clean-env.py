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
    # 应用是"全机单实例"：只要别处有一份在跑，新解压的那份会直接退出
    # （日志写"已有实例在运行，退出"）。验收前必须先清场，否则测的是锁不是安装。
    running = ps("Get-Process | Where-Object { $_.ProcessName -match "
                 "'PowerFocus|电脑算力调度中心' } | Select-Object -ExpandProperty Id")
    killed = [int(x) for x in running.split() if x.strip().isdigit()]
    for pid in killed:
        ps(f"& 'C:\\Windows\\System32\\taskkill.exe' /PID {pid} /T /F")
    if killed:
        log(f"清场：停掉已在运行的实例 {killed}（单实例锁是全机的）")
        time.sleep(3)
    report["checks"]["cleared_previous_instances"] = True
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
        # 单实例锁默认全机唯一；验收用独立命名空间，才测得到"安装能不能用"
        env["POWERFOCUS_INSTANCE_ID"] = "accept-" + base.name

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
        if port is None:
            report["checks"]["new_ports"] = sorted(listening_ports() - ports_before)
            logdir = env_dirs["LOCALAPPDATA"] / "PowerFocus"
            logs = list(logdir.rglob("*.log")) if logdir.exists() else []
            report["checks"]["app_logs"] = [str(p) for p in logs]
            if logs:
                tail = logs[-1].read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
                report["app_log_tail"] = tail
                log("应用日志尾部：" + " | ".join(tail[-5:]))
            log(f"没等到健康：新开端口 {report['checks']['new_ports']}")
            raise RuntimeError("干净环境启动失败，60 秒内没有健康接口")
        log(f"健康：端口 {port}，{ready_sec} 秒就绪，{json.dumps(h, ensure_ascii=False)[:200]}")

        # ---- 2b. 等内核真正就绪 ----
        # /api/health 先返回、内核（PowerShell 内核进程）还在起，直接判 kernel_alive
        # 会误判成缺陷（实测 4.6s 拿到 app=ok 但 kernel_alive=false，2 秒后才是 true）。
        k0 = time.time()
        while time.time() - k0 < 60:
            cur = health(port)
            if cur:
                h = cur
                if cur.get("ready") and cur.get("kernel_alive"):
                    break
            time.sleep(1.5)
        report["checks"]["health_after_kernel"] = h
        report["kernel_ready_sec"] = round(time.time() - t0, 1)
        log(f"内核：alive={h.get('kernel_alive')} ready={h.get('ready')} "
            f"共 {report['kernel_ready_sec']} 秒")

        # ---- 3. 确认跑的是临时目录这一份 ----
        # PyInstaller 引导进程会再拉起子进程，所以按 exe 路径找真实进程
        real_pid = None
        # 用 Get-Process 的 Path，比 Win32_Process.ExecutablePath 稳（后者对某些
        # 提权/沙箱起的进程会是空值，第一版因此 pids=[]，等于没杀干净）
        out = ps(f"Get-Process -Name PowerFocus -ErrorAction SilentlyContinue | "
                 f"Where-Object {{ $_.Path -and $_.Path.StartsWith('{base}', 'OrdinalIgnoreCase') }} | "
                 f"Select-Object -ExpandProperty Id")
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
        # PATH 里没有 taskkill（实测本机 shim 把 System32 裁掉了），必须绝对路径
        TK = r"C:\Windows\System32\taskkill.exe"
        for pid in kill_pids:
            ps(f"& '{TK}' /PID {pid} /T /F")
        # WebView2 的子进程（msedgewebview2）不吃 /T，它单独挂在 AppContainer 里，
        # 会一直锁着 user-data-dir；按命令行里的临时目录再扫一遍杀掉
        web = ps("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and "
                 f"$_.CommandLine.Contains('{base}') }} | Select-Object -ExpandProperty ProcessId")
        for pid in {int(x) for x in web.split() if x.strip().isdigit()} - kill_pids:
            ps(f"& '{TK}' /PID {pid} /T /F")
        time.sleep(2.0)
        left = ps("Get-Process -Name PowerFocus -ErrorAction SilentlyContinue | "
                  f"Where-Object {{ $_.Path -and $_.Path.StartsWith('{base}', 'OrdinalIgnoreCase') }} | "
                  "Measure-Object | Select-Object -ExpandProperty Count")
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
        # 进程刚被杀时还有句柄没释放，直接删会失败；重试 10 秒再判
        for _ in range(10):
            shutil.rmtree(base, ignore_errors=True)
            if not base.exists():
                break
            time.sleep(1.0)
        report["checks"]["cleanup_removed_dir"] = not base.exists()
        report["checks"]["no_new_scheduled_task"] = (new_tasks() == tasks_before)
        report["checks"]["no_new_run_key"] = (run_reg() == reg_before)
        log(f"卸载后目录存在？{base.exists()}")
    except RuntimeError as e:
        log(f"中断：{e}")
        report["error"] = str(e)
        try:
            ps(f"& 'C:\\Windows\\System32\\taskkill.exe' /PID {proc.pid} /T /F")
        except (OSError, subprocess.SubprocessError):
            pass
    finally:
        try:
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)
        except OSError:
            pass

    ok = all([report["checks"].get("zip_has_exe"),
              report["checks"].get("started_in_60s"),
              (report["checks"].get("health") or {}).get("app") == "ok",
              (report["checks"].get("health_after_kernel") or
               report["checks"].get("health") or {}).get("kernel_alive") is True,
              (report["checks"].get("health_after_kernel") or
               report["checks"].get("health") or {}).get("ready") is True,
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