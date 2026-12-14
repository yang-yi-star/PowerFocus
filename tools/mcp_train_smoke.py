# -*- coding: utf-8 -*-
"""端到端：让 MCP 在「桌面应用没开」的情况下接管训练进程。

用真实进程验证（不是 mock）：脚本自己起一个占内存的 python 进程，
然后走 MCP 的直连通道 dry_run -> apply -> status -> release。
"""
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(r"E:\PowerFocus")
sys.path.insert(0, str(ROOT / "mcp"))

import powerfocus_mcp.server as server  # noqa: E402

FAKE = r"""
import time
buf = bytearray(300 * 1024 * 1024)
for i in range(0, len(buf), 4096):
    buf[i] = 1
end = time.time() + 600
x = 0
while time.time() < end:
    x = (x * 1103515245 + 12345) & 0x7FFFFFFF
    time.sleep(0.001)
"""


def call(pol, rt, name, args):
    t = server.TOOL_BY_NAME[name]
    return server.execute_tool(1, t, args, pol, rt)


def payload(resp):
    """工具结果正文是 result.content[0].text 里的 JSON。"""
    try:
        return json.loads(resp["result"]["content"][0]["text"])
    except (KeyError, IndexError, ValueError):
        return resp


def run(pol, rt, name, args):
    """写操作两步：先拿 nonce（在 result.confirm 里），再带 nonce 重试。"""
    resp = call(pol, rt, name, args)
    res = resp.get("result") or {}
    if res.get("resultType") == "input_required":
        nonce = (res.get("confirm") or {}).get("nonce")
        if not nonce:
            return {"ok": False, "code": "NO_NONCE", "raw": res}
        again = dict(args)
        again["_mcp_confirm"] = nonce
        resp = call(pol, rt, name, again)
    return payload(resp)


def main():
    p = subprocess.Popen([sys.executable, "-c", FAKE])
    time.sleep(2)
    pid = p.pid
    print("模拟训练进程 PID:", pid)

    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = server.Runtime(pol)
    try:
        print("\n--- 1) dry_run ---")
        r = run(pol, rt, "pf_train_takeover", {"mode": "dry_run", "pid": pid, "profile": "max"})
        print("code:", r.get("code"), "channel:", r.get("channel"))
        for step in r.get("plan", []):
            print("   %-14s %s" % (step["step"], step["detail"]))

        print("\n--- 2) apply ---")
        r = run(pol, rt, "pf_train_takeover", {"mode": "apply", "pid": pid, "profile": "max"})
        print("code:", r.get("code"), "channel:", r.get("channel"))
        for st in (r.get("data") or {}).get("steps", []):
            print("   %s %s" % ("OK " if st["ok"] else "!! ", st["text"][:90]))

        print("\n--- 3) status ---")
        r = run(pol, rt, "pf_train_status", {"pid": pid})
        print("records:", r.get("count"), "channel:", r.get("channel"))

        print("\n--- 4) release ---")
        r = run(pol, rt, "pf_train_takeover", {"mode": "release", "pid": pid})
        print("code:", r.get("code"), "priority:", r.get("priority"),
              "io:", r.get("io_priority"), "note:", r.get("guard_note"))

        print("\n--- 5) status after release ---")
        r = run(pol, rt, "pf_train_status", {})
        print("records:", r.get("count"))
    finally:
        p.terminate()
        p.wait(timeout=10)
        print("\n模拟进程已清理")


if __name__ == "__main__":
    main()