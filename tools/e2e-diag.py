# -*- coding: utf-8 -*-
"""诊断：MCP server 在 ensure 快速路径后是否退出，stderr 说了什么。"""
import json, os, subprocess, sys, time

PY = r"E:\PowerFocus\.venv\Scripts\python.exe"
SERVER = r"E:\PowerFocus\mcp\powerfocus_mcp\server.py"
env = {**os.environ, "POWERFOCUS_ROOT": r"E:\PowerFocus",
       "POWERFOCUS_MCP_ALLOW_WRITE": "1"}
err = open(r"E:\PowerFocus\logs\e2e-stderr.log", "w", encoding="utf-8")
p = subprocess.Popen([PY, SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=err, text=True, encoding="utf-8", env=env)


def send(o):
    p.stdin.write(json.dumps(o, ensure_ascii=False) + "\n")
    p.stdin.flush()


send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
      "params": {"protocolVersion": "2026-07-28", "capabilities": {},
                 "clientInfo": {"name": "diag", "version": "1"}}})
print("init:", p.stdout.readline().strip()[:120])

send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
      "params": {"name": "pf_model_ensure", "arguments": {"model": "Qwen3-8B"}}})
r2 = p.stdout.readline()
print("ensure1 len=%d" % len(r2), r2.strip()[:200])

print("poll alive:", p.poll())
send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
      "params": {"name": "pf_health", "arguments": {}}})
r3 = p.stdout.readline()
print("health len=%d" % len(r3), r3.strip()[:200])
print("alive after health:", p.poll())
p.terminate()
err.close()
print("--- stderr tail ---")
print("".join(open(r"E:\PowerFocus\logs\e2e-stderr.log", encoding="utf-8",
                  errors="replace").readlines()[-15:]))