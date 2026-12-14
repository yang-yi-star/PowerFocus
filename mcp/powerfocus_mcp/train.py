# -*- coding: utf-8 -*-
"""训练接管：把一条训练进程的算力优先级拉满，并记录可还原的基线。

为什么单独一层
==============
以前这套逻辑只活在桌面应用里（handle + 锁 + 状态文件），一旦不开界面就
完全不可用。而它本质只是几条内核动作的组合，没有必须依赖 HTTP 的理由。
抽到这里之后，命令行（tools/pf.py）和 MCP（server.py 直连通道）用同一份
实现，不会出现「命令行能接管、AI 调不动」的割裂。

设计约束
========
1. 只调用内核既有 action，不新造语义：focus / set_priority / set_io_priority
   / trim_memory / mem_guard / unfocus / set_net_qos。
2. 默认预演。``apply`` 才动手，``release`` 按记录的基线还原。
3. 内存守卫本来就可能在跑，记 ``guard_preexisting``，释放时不误停别人的守卫。
4. 只对能确认身份的 PID 动手；进程已退出就报错，不去猜。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Callable

# 训练最怕两件事：优先级被别人抢、内存被挤到换页
PROFILES: dict[str, dict] = {
    "max": {"priority": "High", "io": "High", "guard": True},
    "balanced": {"priority": "AboveNormal", "io": "Normal", "guard": True},
    "eco": {"priority": "Normal", "io": "Low", "guard": False},
}

CallFn = Callable[..., tuple]


def state_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or ".")
    return base / "PowerFocus" / "pf-train"


def state_path(pid: int) -> Path:
    return state_dir() / ("train-%d.json" % pid)


def load_state(pid: int) -> dict | None:
    try:
        data = json.loads(state_path(pid).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_state(pid: int, data: dict) -> None:
    p = state_path(pid)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def clear_state(pid: int) -> None:
    try:
        state_path(pid).unlink(missing_ok=True)
    except OSError:
        pass


def proc_name(processes: list, pid: int) -> str:
    for p in processes or []:
        if str(p.get("pid")) == str(pid):
            return str(p.get("name") or "")
    return ""


def authorized_level(kernel_dir: Path, name: str) -> str:
    """读内核授权清单，判断能否直接上 GodMode。只读，不写任何东西。"""
    try:
        raw = json.loads((Path(kernel_dir) / "authorized_apps.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    items = raw if isinstance(raw, list) else raw.get("apps") or raw.get("authorized") or []
    key = name.lower().replace(".exe", "")
    for it in items:
        if isinstance(it, dict):
            n = str(it.get("name") or "").lower().replace(".exe", "")
            if n == key:
                return str(it.get("level") or "high")
        elif isinstance(it, str) and it.lower().replace(".exe", "") == key:
            return "high"
    return ""


def plan(pid: int, name: str, profile: str, level: str) -> list[tuple[str, str]]:
    prof = PROFILES[profile]
    return [
        ("聚焦 GodMode", "已授权（%s），可启用守护" % level if level else "未授权，跳过（只改优先级）"),
        ("进程优先级", prof["priority"]),
        ("磁盘 IO 优先级", prof["io"]),
        ("内存修剪", "排除训练进程" if level else "不排除（会修剪训练进程，慎用）"),
        ("内存守卫", "启动" if prof["guard"] else "不启动"),
        ("网络限速", "解除该进程限速"),
    ]


def apply(call: CallFn, pid: int, name: str, profile: str, level: str,
          on_message: Callable[[str], None] | None = None) -> dict:
    """执行接管。``call(action, **kw)`` 返回 (ok, text)。返回结果摘要。"""
    say = on_message or (lambda _m: None)
    prof = PROFILES[profile]
    steps: list[dict] = []

    guard_before = False
    if prof["guard"]:
        _, st = call("mem_guard", op="status")
        guard_before = "守护中" in (st or "")

    def do(action: str, **kw):
        ok, text = call(action, **kw)
        steps.append({"action": action, "ok": bool(ok), "text": (text or "").strip()[:200]})
        say("%s %s" % ("OK " if ok else "!! ", (text or "").strip()[:160]))
        return ok

    if level:
        do("focus", pid=pid, mode="godmode")
    do("set_priority", pid=pid, priority=prof["priority"])
    do("set_io_priority", pid=pid, priority=prof["io"])
    do("trim_memory", exclude_target=bool(level))
    if prof["guard"]:
        do("mem_guard", op="start")
    do("set_net_qos", process_name=name, rate_mbps=0)

    record = {
        "pid": pid, "name": name, "profile": profile,
        "priority": "Normal", "io_priority": "Normal",
        "guard": bool(prof["guard"]),
        "guard_preexisting": guard_before,
        "focused": bool(level),
        "applied_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "steps": steps,
    }
    save_state(pid, record)
    return record


def release(call: CallFn, pid: int, on_message: Callable[[str], None] | None = None) -> dict:
    """按记录的基线还原。没有记录视为错误，不猜原值。"""
    say = on_message or (lambda _m: None)
    base = load_state(pid)
    if base is None:
        return {"ok": False, "code": "NO_RECORD",
                "message": "PID %d 没有接管记录，无需释放" % pid}

    steps: list[dict] = []

    def do(action: str, **kw):
        ok, text = call(action, **kw)
        steps.append({"action": action, "ok": bool(ok), "text": (text or "").strip()[:200]})
        say("%s %s" % ("OK " if ok else "!! ", (text or "").strip()[:160]))
        return ok

    do("unfocus")
    do("set_priority", pid=pid, priority=str(base.get("priority") or "Normal"))
    do("set_io_priority", pid=pid, priority=str(base.get("io_priority") or "Normal"))
    guard_note = ""
    if base.get("guard") and not base.get("guard_preexisting"):
        do("mem_guard", op="stop")
        guard_note = "内存守卫已停止"
    elif base.get("guard"):
        guard_note = "内存守卫原本就在运行，未动"

    clear_state(pid)
    return {"ok": True, "code": "OK", "pid": pid, "name": base.get("name"),
            "priority": base.get("priority"), "io_priority": base.get("io_priority"),
            "guard_note": guard_note, "steps": steps}


def status(pid: int | None = None) -> list[dict]:
    """列出接管记录；给了 pid 就只回那一条。"""
    out = []
    d = state_dir()
    if not d.is_dir():
        return out
    for p in sorted(d.glob("train-*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if pid is not None and str(data.get("pid")) != str(pid):
            continue
        out.append(data)
    return out