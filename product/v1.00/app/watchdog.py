# -*- coding: utf-8 -*-
"""后台巡检（watchdog）。

为什么需要它：
    智能体只在对话时才看机器，用户不开口就没人盯着。这一层让应用常驻后台，
    每隔一段时间读一次快照，只在真的异常（CPU / 内存持续高位）时记一条事件，
    前端在技能面板里能看到"刚才后台发生了什么"。

设计约束：
  1. 只读快照，**不执行任何动作**——要不要动手由用户或对话里的智能体决定；
  2. 阈值连续命中才记事件（避免瞬时毛刺刷屏）；
  3. 事件落盘上限 100 条，超了丢最旧；
  4. 线程 daemon，主程序退出即结束，不留孤儿。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

try:
    import app_paths
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    import app_paths

CPU_HIGH = 90.0
MEM_HIGH = 88.0
CONSECUTIVE = 3
MAX_EVENTS = 100
MIN_INTERVAL, MAX_INTERVAL = 15, 3600

_state = {"enabled": False, "interval": 120, "last": None,
          "cpu_streak": 0, "mem_streak": 0}
_lock = threading.Lock()
_thread = None
_stop = threading.Event()


def _events_path() -> Path:
    return app_paths.write_path("watchdog_events.json")


def _load_events() -> list:
    try:
        p = app_paths.first_existing("watchdog_events.json")
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(data, list):
                return data[-MAX_EVENTS:]
    except Exception:
        pass
    return []


def _save_events(events: list) -> None:
    import os
    p = _events_path()
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(events[-MAX_EVENTS:], ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, p)


def record(kind: str, text: str, value=None) -> dict:
    """写一条事件（kind: cpu / mem / note）。"""
    ev = {"ts": round(time.time(), 3), "kind": kind,
          "text": str(text)[:200], "value": value}
    events = _load_events()
    events.append(ev)
    _save_events(events)
    with _lock:
        _state["events_cache"] = events[-MAX_EVENTS:]
    return ev


def evaluate(snap: dict):
    """纯函数：吃一份快照，返回本次应记的事件列表（不发 IO）。

    连续命中 CONSECUTIVE 次才记，记完清零，避免同一次高峰反复刷。
    """
    out = []
    try:
        cpu = float((snap or {}).get("cpu") or 0)
    except (TypeError, ValueError):
        cpu = 0.0
    try:
        mem = float((snap or {}).get("mem_percent") or 0)
    except (TypeError, ValueError):
        mem = 0.0

    with _lock:
        _state["cpu_streak"] = _state["cpu_streak"] + 1 if cpu >= CPU_HIGH else 0
        _state["mem_streak"] = _state["mem_streak"] + 1 if mem >= MEM_HIGH else 0
        if _state["cpu_streak"] >= CONSECUTIVE:
            _state["cpu_streak"] = 0
            out.append(("cpu", "CPU 持续高占用 %.0f%%（连续 %d 次采样）" % (cpu, CONSECUTIVE), round(cpu, 1)))
        if _state["mem_streak"] >= CONSECUTIVE:
            _state["mem_streak"] = 0
            out.append(("mem", "内存持续高位 %.0f%%（连续 %d 次采样）" % (mem, CONSECUTIVE), round(mem, 1)))
    return out


def _loop(snapshot_getter):
    while not _stop.is_set():
        try:
            if _state["enabled"]:
                snap = snapshot_getter() if callable(snapshot_getter) else {}
                if isinstance(snap, dict):
                    _state["last"] = round(time.time(), 3)
                    for kind, text, val in evaluate(snap):
                        record(kind, text, val)
        except Exception:
            pass
        _stop.wait(float(_state["interval"]))


def start(snapshot_getter=None) -> bool:
    """幂等启动后台线程（默认关闭巡检，只起线程待命）。"""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return False
        _stop.clear()
        _thread = threading.Thread(target=_loop, args=(snapshot_getter,),
                                   name="pf-watchdog", daemon=True)
        _thread.start()
        return True


def configure(enabled=None, interval=None) -> dict:
    with _lock:
        if enabled is not None:
            _state["enabled"] = bool(enabled)
        if interval is not None:
            try:
                iv = int(interval)
            except (TypeError, ValueError):
                iv = _state["interval"]
            _state["interval"] = max(MIN_INTERVAL, min(MAX_INTERVAL, iv))
    return status()


def status() -> dict:
    with _lock:
        return {"enabled": bool(_state["enabled"]),
                "interval": int(_state["interval"]),
                "last_check": _state["last"],
                "running": bool(_thread and _thread.is_alive()),
                "thresholds": {"cpu": CPU_HIGH, "mem": MEM_HIGH,
                               "consecutive": CONSECUTIVE},
                "events": _load_events()[-20:]}


def stop() -> None:
    _stop.set()