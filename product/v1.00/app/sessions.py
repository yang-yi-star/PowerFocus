# -*- coding: utf-8 -*-
"""对话会话持久化。

为什么单开一个模块：
    之前对话只存在前端内存里，刷新即丢，也没法回看"上次智能体动过什么"。
    这里把会话落到 ``%LOCALAPPDATA%\\PowerFocus\\v0.10\\sessions.json``，
    由后端负责原子写，前端只管渲染。

设计约束：
  1. 只存对话与工具步骤摘要，**不存任何密钥**（密钥仍走 DPAPI vault）；
  2. 单会话最多 200 条消息、总会话最多 50 个，超出按最后活跃时间淘汰；
  3. 写一律 .tmp + os.replace 原子替换，损坏文件按空库处理，不抛给界面。
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path

try:
    import app_paths
except ImportError:  # 源码直跑时的兜底
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    import app_paths

MAX_SESSIONS = 50
MAX_MESSAGES = 200
MAX_TEXT = 8000
TITLE_LEN = 18


def _path() -> Path:
    return app_paths.write_path("sessions.json")


def _now() -> float:
    return round(time.time(), 3)


def _empty() -> dict:
    return {"version": 1, "sessions": []}


def _load() -> dict:
    try:
        p = app_paths.first_existing("sessions.json")
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict) and isinstance(data.get("sessions"), list):
                return data
    except Exception:
        pass
    return _empty()


def _save(data: dict) -> None:
    p = _path()
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _clip(text, limit=MAX_TEXT) -> str:
    s = text if isinstance(text, str) else ""
    return s if len(s) <= limit else s[:limit] + "…"


def _title_of(text: str) -> str:
    t = " ".join(str(text or "").split())
    if not t:
        return "新对话"
    return t[:TITLE_LEN] + ("…" if len(t) > TITLE_LEN else "")


def _pick(data: dict, sid: str):
    for s in data["sessions"]:
        if s.get("id") == sid:
            return s
    return None


def summary(s: dict) -> dict:
    msgs = s.get("messages") or []
    return {
        "id": s.get("id"),
        "title": s.get("title") or "新对话",
        "created": s.get("created"),
        "updated": s.get("updated"),
        "count": len(msgs),
        "last": _clip((msgs[-1].get("content") if msgs else "") or "", 60),
    }


def list_sessions() -> list:
    data = _load()
    items = [summary(s) for s in data["sessions"]]
    items.sort(key=lambda x: x.get("updated") or 0, reverse=True)
    return items


def create(title: str = "") -> dict:
    data = _load()
    sid = uuid.uuid4().hex[:12]
    now = _now()
    s = {"id": sid, "title": (str(title).strip() or "新对话")[:40],
         "created": now, "updated": now, "messages": []}
    data["sessions"].append(s)
    data["sessions"].sort(key=lambda x: x.get("updated") or 0, reverse=True)
    if len(data["sessions"]) > MAX_SESSIONS:
        data["sessions"] = data["sessions"][:MAX_SESSIONS]
    _save(data)
    return s


def get(sid: str):
    return _pick(_load(), str(sid))


def rename(sid: str, title: str):
    data = _load()
    s = _pick(data, str(sid))
    if s is None:
        return None
    s["title"] = (str(title).strip() or "新对话")[:40]
    s["updated"] = _now()
    _save(data)
    return s


def delete(sid: str) -> bool:
    data = _load()
    before = len(data["sessions"])
    data["sessions"] = [s for s in data["sessions"] if s.get("id") != str(sid)]
    if len(data["sessions"]) == before:
        return False
    _save(data)
    return True


def append(sid: str, role: str, content, extra=None) -> dict | None:
    """追加一条消息；role 只接受 user / assistant。首次用户消息自动命名会话。"""
    role = str(role or "")
    if role not in ("user", "assistant"):
        return None
    data = _load()
    s = _pick(data, str(sid))
    if s is None:
        return None
    msg = {"role": role, "content": _clip(content), "ts": _now()}
    if isinstance(extra, dict) and extra:
        msg["extra"] = extra
    s.setdefault("messages", []).append(msg)
    if len(s["messages"]) > MAX_MESSAGES:
        s["messages"] = s["messages"][-MAX_MESSAGES:]
    if role == "user" and (s.get("title") in (None, "", "新对话")):
        s["title"] = _title_of(content)
    s["updated"] = _now()
    data["sessions"].sort(key=lambda x: x.get("updated") or 0, reverse=True)
    _save(data)
    return s