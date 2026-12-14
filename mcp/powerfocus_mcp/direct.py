# -*- coding: utf-8 -*-
"""直连内核：不经 HTTP、不经 FastAPI、不经桌面窗口。

为什么要有这一层
================
0.14.0 及以前，MCP 只是桌面应用的"遥控器"：它必须找到 18080 上的
``/api/health``，否则直接报"请先启动桌面应用"。用户要的是把能力本身
做成 MCP，所以这里复刻应用侧的**文件总线**协议：

    写 commands/in/<id>.json  →  内核轮询执行  →  写 commands/done/<id>.json.result.txt

协议细节与应用侧 ``bus_receipt.py`` 完全一致（原子写、时间戳首行兼容、
``ERROR:`` 判失败），因此两条通道对内核而言没有区别，可以并存：
应用在跑时优先走 HTTP（状态更全），不在跑时由本模块直接下命令。

安全边界（必须写清楚）
====================
1. 内核只认 ``versions/<v>/.auth_token``。直连模式必须读它，等于把内核
   授权令牌放进 MCP 进程。令牌**永不进入模型上下文**：它只用于本地文件
   校验，模型看到的只有工具名与参数。
2. 写类工具仍受 ``Policy`` 与 nonce 逐次确认约束；本模块不绕过任何确认。
3. 每条直连命令都带 ``source: mcp-direct``，审计里能与界面操作区分开。
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path

POLL_INTERVAL = 0.15
STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}$")
ERROR_RE = re.compile(r"^\s*ERROR\s*[:：]", re.IGNORECASE)
# 内核动作内部未被捕获的 PowerShell 异常会原样写进回执，形如：
#   Exception: E:\...\model-router.ps1:234\nLine |\n 234 | throw "..."
# 这类回执以前被当成成功（parse_receipt 只认 ERROR: 前缀），导致"命令行说已就绪、
# 实际模型没起"。这里按两种形态识别为失败。
EXCEPTION_RE = re.compile(r"^\s*(Exception|Terminating error)\s*[:：]", re.IGNORECASE)
PS_THROW_RE = re.compile(r"^\s*\d+\s*\|\s*throw\b", re.MULTILINE)


def _ver_key(name: str):
    m = re.match(r"v(\d+)\.(\d+)$", name)
    return (int(m.group(1)), int(m.group(2))) if m else None


def resolve_root(explicit: str | None = None) -> Path | None:
    """定位含 versions/ 的 PowerFocus 根目录。"""
    cands: list[Path] = []
    if explicit:
        cands.append(Path(explicit))
    env = os.environ.get("POWERFOCUS_ROOT")
    if env:
        cands.append(Path(env))
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "versions").is_dir():
            cands.append(parent)
            break
    la = os.environ.get("LOCALAPPDATA")
    if la:
        cands.append(Path(la) / "PowerFocus")
    for c in cands:
        try:
            if (c / "versions").is_dir():
                return c
        except OSError:
            continue
    return None


def resolve_kernel(root: Path) -> Path | None:
    """current.json 指针优先，否则取 stable 最高版本，最后退回任意最高版本。"""
    vers = root / "versions"
    ptr = vers / "current.json"
    if ptr.exists():
        try:
            v = str(json.loads(ptr.read_text(encoding="utf-8-sig")).get("version") or "")
            if v and (vers / v).is_dir():
                return vers / v
        except (OSError, ValueError):
            pass
    stable, others = [], []
    for d in vers.glob("v*"):
        if not d.is_dir() or not _ver_key(d.name):
            continue
        try:
            mf = json.loads((d / "MANIFEST.json").read_text(encoding="utf-8-sig"))
            stage = mf.get("stage")
        except (OSError, ValueError):
            stage = "dev"
        (stable if stage == "stable" else others).append(d)
    pool = stable or others
    if not pool:
        return None
    return sorted(pool, key=lambda p: _ver_key(p.name), reverse=True)[0]


def parse_receipt(text: str) -> tuple[bool, str]:
    body = (text or "").strip()
    lines = body.splitlines()
    if lines and STAMP.match(lines[0].strip()):
        body = "\n".join(lines[1:]).strip()
    if not body:
        return True, ""
    if ERROR_RE.match(body):
        return False, body
    if EXCEPTION_RE.match(body) or PS_THROW_RE.search(body):
        return False, body
    return True, body


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class DirectKernel:
    """同步文件总线客户端。一个实例对应一个内核目录。"""

    def __init__(self, root: Path, kernel: Path):
        self.root = Path(root)
        self.kernel = Path(kernel)
        self.in_dir = self.kernel / "commands" / "in"
        self.done_dir = self.kernel / "commands" / "done"
        self.token_file = self.kernel / ".auth_token"

    # ---------- 探测 ----------
    @classmethod
    def discover(cls, explicit_root: str | None = None):
        root = resolve_root(explicit_root)
        if root is None:
            return None
        kernel = resolve_kernel(root)
        if kernel is None:
            return None
        return cls(root, kernel)

    def alive(self) -> bool:
        """内核是否在跑：看锁文件与心跳日志的最近写入。"""
        lock = self.kernel / ".v3.lock"
        if lock.exists():
            try:
                return True
            except OSError:
                pass
        for pat in ("*.log", "logs/*.log"):
            for p in self.kernel.glob(pat):
                try:
                    if time.time() - p.stat().st_mtime < 120:
                        return True
                except OSError:
                    continue
        return False

    def token(self) -> str:
        try:
            tok = self.token_file.read_text(encoding="utf-8-sig").strip()
        except OSError:
            return ""
        return tok

    # ---------- 调用 ----------
    def call(self, cmd: dict, timeout: float = 30.0) -> tuple[bool, str]:
        name = "mcp-%d-%s" % (int(time.time() * 1000), secrets.token_hex(3))
        payload = dict(cmd)
        payload.setdefault("idempotency_id", name)
        payload.setdefault("source", "mcp-direct")
        tok = self.token()
        if tok and "token" not in payload:
            payload["token"] = tok
        in_path = self.in_dir / (name + ".json")
        done_path = self.done_dir / (name + ".json.result.txt")
        try:
            atomic_write(in_path, json.dumps(payload, ensure_ascii=False))
        except OSError as e:
            return False, "命令总线写入失败: %s" % e

        deadline = time.time() + timeout
        empty = 0
        while time.time() < deadline:
            if done_path.exists():
                try:
                    raw = done_path.read_text(encoding="utf-8-sig")
                except OSError as e:
                    return False, "读取结果失败: %s" % e
                if not raw.strip():
                    empty += 1
                    if empty < 3:
                        time.sleep(POLL_INTERVAL)
                        continue
                ok, text = parse_receipt(raw)
                for p in (done_path, self.done_dir / (name + ".json")):
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
                return ok, text
            time.sleep(POLL_INTERVAL)

        try:
            in_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False, "内核 %.0f 秒内没有回执（%s）。内核可能没启动。" % (timeout, self.kernel.name)

    # ---------- 状态 ----------
    def status(self, timeout: float = 20.0) -> dict:
        """执行 status 并把 commands/out/status.json 读成字典。"""
        ok, text = self.call({"action": "status"}, timeout=timeout)
        out = self.kernel / "commands" / "out" / "status.json"
        data: dict = {}
        try:
            data = json.loads(out.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("ok", ok)
        if text and "text" not in data:
            data["text"] = text
        return data

    def scenes(self) -> list:
        """scenes.json 是 {"scenes": {名字: {desc, steps}}}；统一成列表给客户端。"""
        p = self.kernel / "scenes.json"
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        node = raw.get("scenes") if isinstance(raw, dict) else raw
        if isinstance(node, list):
            return node
        if isinstance(node, dict):
            return [{"name": k, **(v if isinstance(v, dict) else {"value": v})}
                    for k, v in node.items()]
        return []

    def processes(self, limit: int = 120) -> list:
        """无 GUI 时的进程清单：CIM 取值（Unicode，避免 tasklist 的中文乱码）。

        内核的 focus/set_priority 都要 PID，所以这张表是直连模式能干活的前提。
        CPU% 需要两次采样差分，直连模式不做，宁可少一列也不给假数。
        """
        import subprocess
        ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "Get-CimInstance Win32_Process | Select-Object Name,ProcessId,WorkingSetSize "
              "| Sort-Object WorkingSetSize -Descending | Select-Object -First %d "
              "| ConvertTo-Json -Compress" % max(1, int(limit)))
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return []
        if not out:
            return []
        try:
            data = json.loads(out)
        except ValueError:
            return []
        if isinstance(data, dict):
            data = [data]
        rows = []
        for it in data:
            if not isinstance(it, dict):
                continue
            name = str(it.get("Name") or "")
            ws = it.get("WorkingSetSize") or 0
            try:
                mb = round(int(ws) / 1024 / 1024, 1)
            except (TypeError, ValueError):
                mb = 0.0
            rows.append({"name": name.replace(".exe", ""), "exe": name,
                         "pid": it.get("ProcessId"), "mem_mb": mb})
        return rows

    def describe(self) -> dict:
        return {
            "mode": "direct",
            "root": str(self.root),
            "kernel": self.kernel.name,
            "kernel_alive": self.alive(),
            "token_present": bool(self.token()),
            "bus_in": str(self.in_dir),
            "bus_done": str(self.done_dir),
        }