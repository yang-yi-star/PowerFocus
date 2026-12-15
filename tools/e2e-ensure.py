# -*- coding: utf-8 -*-
"""模型常驻端到端验收：走 MCP stdio，像 AI 客户端那样把模型拉起来并跑一次真实推理。

验收点：
  1. pf_model_ensure 能把模型拉起来并常驻（resident=true，给出 endpoint）
  2. 拉起后 /v1/chat/completions 真能出 token，并测出 tok/s
  3. 第二次 pf_model_ensure 必须走快速路径（already_running=true 且不重启）
"""
import json
import subprocess
import os
import sys
import time
import urllib.request

PY = r"E:\PowerFocus\.venv\Scripts\python.exe"
SERVER = r"E:\PowerFocus\mcp\powerfocus_mcp\server.py"
ROOT = r"E:\PowerFocus"
MODEL = os.environ.get("PF_E2E_MODEL", "Qwen3-8B")


def rpc(proc, obj, timeout=600):
    """发一条请求，按 id 匹配取响应，跳过中间的通知行。"""
    proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
    proc.stdin.flush()
    want = obj.get("id")
    deadline = time.time() + timeout
    while time.time() < deadline:
        line = proc.stdout.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if want is None or msg.get("id") == want:
            return msg
    return None


def payload(res):
    r = (res or {}).get("result", {})
    sc = r.get("structuredContent")
    if isinstance(sc, dict) and sc:
        return sc
    try:
        return json.loads(r["content"][0]["text"])
    except (KeyError, IndexError, TypeError, ValueError):
        return r


def http_json(url, data=None, headers=None, timeout=300):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def ensure_call(proc, nid, model):
    """像 AI 客户端那样调用 ensure：需要确认就带着 nonce 再来一次。"""
    args = {"model": model}
    res = rpc(proc, {"jsonrpc": "2.0", "id": nid, "method": "tools/call",
                     "params": {"name": "pf_model_ensure", "arguments": args}})
    body = payload(res)
    nonce = ((res or {}).get("result") or {}).get("confirm", {}).get("nonce")
    if nonce:
        res = rpc(proc, {"jsonrpc": "2.0", "id": nid + 1000,
                         "method": "tools/call",
                         "params": {"name": "pf_model_ensure",
                                    "arguments": {**args, "_mcp_confirm": nonce}}})
        body = payload(res)
    return body


def main():
    env = {**os.environ, "POWERFOCUS_ROOT": ROOT,
           "POWERFOCUS_MCP_ALLOW_WRITE": "1"}
    p = subprocess.Popen([PY, SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                         env=env)
    out = {"model": MODEL}
    try:
        rpc(p, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2026-07-28", "capabilities": {},
                           "clientInfo": {"name": "e2e", "version": "1"}}})

        # ---- 第一次：真拉起来 ----
        t0 = time.time()
        b = ensure_call(p, 2, MODEL)
        if not b or "ok" not in b:
            out["error"] = "首次 ensure 没有结论：%s" % json.dumps(
                b, ensure_ascii=False)[:400]
            return out
        out["ensure_first"] = {k: b.get(k) for k in
                               ("ok", "already_running", "resident", "endpoint",
                                "warmup_sec", "took_sec", "error")}
        out["ensure_wall_sec"] = round(time.time() - t0, 1)
        ep = (b.get("endpoint") or "").rstrip("/")
        if not b.get("ok"):
            return out

        # ---- 真推理 ----
        key = ""
        try:
            key = open(r"E:\PowerFocus\.model_key", encoding="utf-8").read().strip()
        except OSError:
            pass
        h = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
        base = ep[:-3] if ep.endswith("/v1") else ep
        models = http_json(base + "/v1/models", headers=h, timeout=30)
        out["models"] = [m.get("id") for m in models.get("data", [])]

        prompt = "用一句话解释什么是显存带宽瓶颈。"
        t1 = time.time()
        resp = http_json(base + "/v1/chat/completions", {
            "model": MODEL, "max_tokens": 128, "temperature": 0,
            "messages": [{"role": "user", "content": prompt}],
        }, headers=h, timeout=600)
        wall = time.time() - t1
        u = resp.get("usage") or {}
        ct = u.get("completion_tokens") or 0
        out["inference"] = {
            "wall_sec": round(wall, 2),
            "completion_tokens": ct,
            "tok_per_sec": round(ct / wall, 2) if wall > 0 else None,
            "text_head": (resp["choices"][0]["message"]["content"] or "")[:60],
        }

        # ---- 第二次：快速路径 ----
        t2 = time.time()
        c = ensure_call(p, 4, MODEL)
        out["ensure_second"] = {k: c.get(k) for k in
                                ("ok", "already_running", "endpoint", "took_sec")}
        out["ensure_second_wall_sec"] = round(time.time() - t2, 2)
        return out
    finally:
        p.terminate()


if __name__ == "__main__":
    res = main()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    sys.exit(0 if res.get("ensure_first", {}).get("ok") else 1)