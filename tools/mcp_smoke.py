# -*- coding: utf-8 -*-
"""端到端 stdio 冒烟：像 AI 客户端那样拉起 MCP 并调工具。"""
import json
import subprocess
import sys

PY = r"E:\PowerFocus\.venv\Scripts\python.exe"
SERVER = r"E:\PowerFocus\mcp\powerfocus_mcp\server.py"


def rpc(proc, obj):
    proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    return json.loads(line) if line.strip() else None


def main():
    env = {
        "POWERFOCUS_ROOT": r"E:\PowerFocus",
        "POWERFOCUS_MCP_ALLOW_WRITE": "1",
    }
    import os
    full_env = {**os.environ, **env}
    p = subprocess.Popen([PY, SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, encoding="utf-8",
                         env=full_env)
    try:
        init = rpc(p, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2026-07-28",
                                  "capabilities": {},
                                  "clientInfo": {"name": "smoke", "version": "1"}}})
        print("initialize ->", json.dumps(init.get("result", {}), ensure_ascii=False)[:200])

        tl = rpc(p, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        names = [t["name"] for t in tl["result"]["tools"]]
        print("tools/list -> %d 个:" % len(names), ", ".join(names))

        h = rpc(p, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "pf_health", "arguments": {}}})
        print("pf_health ->", json.dumps(h.get("result", {}), ensure_ascii=False)[:260])

        s = rpc(p, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "pf_snapshot", "arguments": {}}})
        txt = json.dumps(s.get("result", {}), ensure_ascii=False)
        print("pf_snapshot ->", txt[:260])

        sc = rpc(p, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                     "params": {"name": "pf_scenes", "arguments": {}}})
        print("pf_scenes ->", json.dumps(sc.get("result", {}), ensure_ascii=False)[:260])

        pr = rpc(p, {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                     "params": {"name": "pf_processes", "arguments": {"q": ""}}})
        print("pf_processes ->", json.dumps(pr.get("result", {}), ensure_ascii=False)[:200])
    finally:
        p.terminate()
        err = p.stderr.read()
        if err.strip():
            print("stderr:", err[:800])


if __name__ == "__main__":
    sys.exit(main())