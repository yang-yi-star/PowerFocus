# -*- coding: utf-8 -*-
"""模型生命周期的真端到端：像 AI 客户端一样走 stdio，真的加载/卸载一个模型。

为什么必须真跑：加载模型是"完全 MCP 形态"的核心能力——AI 不能点界面按钮，
如果这条链路只在单元测试里通过、线上调不通，那等于没做。

流程：查状态 → 加载 → 复核（状态+HTTP 探活）→ 卸载 → 复核端口已释放。
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

PY = r"E:\PowerFocus\.venv\Scripts\python.exe"
SERVER = r"E:\PowerFocus\mcp\powerfocus_mcp\server.py"
MODEL = os.environ.get("PF_E2E_MODEL", "Qwen3-8B")
PORT = int(os.environ.get("PF_E2E_PORT", "18091"))   # 不与常驻 18090 抢
KEY_FILE = r"E:\PowerFocus\.model_key"

_seq = 0


def rpc(proc, method, params=None):
    global _seq
    _seq += 1
    proc.stdin.write(
        json.dumps({"jsonrpc": "2.0", "id": _seq, "method": method,
                    "params": params or {}}, ensure_ascii=False) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    return json.loads(line) if line.strip() else None


def call(proc, name, args):
    resp = rpc(proc, "tools/call", {"name": name, "arguments": args})
    res = (resp or {}).get("result", {})
    parts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
    text = "\n".join(parts)
    data = {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = {}
    if res.get("structuredContent"):
        data = {**data, **res["structuredContent"]}
    return text, data


def grab_nonce(text, data):
    n = (data.get("confirm") or {}).get("nonce") or data.get("nonce")
    if n:
        return n
    m = re.search(r'_mcp_confirm\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else None


def port_listening(port):
    import socket
    s = socket.socket()
    s.settimeout(1.0)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def api_key():
    try:
        with open(KEY_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def http_json(port, path, payload=None, timeout=30):
    """带鉴权的调用：router 的 /v1/* 是 401 的，不带 key 只会拿到 Invalid API Key。"""
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data,
                                 method="POST" if data else "GET")
    req.add_header("Content-Type", "application/json")
    k = api_key()
    if k:
        req.add_header("Authorization", "Bearer " + k)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def v1_models(port):
    try:
        return http_json(port, "/v1/models", timeout=8)
    except (urllib.error.URLError, OSError, ValueError):
        return None


def main():
    fails = []

    def check(label, cond, detail=""):
        print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  " + str(detail)))
        if not cond:
            fails.append(label)

    env = {**os.environ, "POWERFOCUS_ROOT": r"E:\PowerFocus",
           "POWERFOCUS_MCP_ALLOW_WRITE": "1"}
    proc = subprocess.Popen([PY, SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env)
    try:
        rpc(proc, "initialize", {"protocolVersion": "2026-07-28", "capabilities": {},
                                "clientInfo": {"name": "model-e2e", "version": "1"}})

        print("[1] tools/list 里有模型工具")
        tl = rpc(proc, "tools/list")
        names = [t["name"] for t in (tl or {}).get("result", {}).get("tools", [])]
        for n in ("pf_model_load", "pf_model_unload", "pf_scene_apply"):
            check(n + " 在列表里", n in names)
        print("        共 %d 个工具" % len(names))

        print("[2] 加载前先看状态")
        text, data = call(proc, "pf_router_status", {})
        print("        %s" % text[:180].replace("\n", " "))

        print("[3] 场景清单（证明 scene 参数有真实来源）")
        text, sdata = call(proc, "pf_scenes", {})
        check("能读到场景", sdata.get("ok") is not False, text[:120])

        print("[4] pf_model_load %s -> :%d（首次要 nonce）" % (MODEL, PORT))
        t0 = time.time()
        text, data = call(proc, "pf_model_load",
                          {"model": MODEL, "port": PORT, "timeout_sec": 240})
        nonce = grab_nonce(text, data)
        check("首次调用要求确认", bool(nonce), text[:160])
        if not nonce:
            raise SystemExit(1)

        print("[5] 带 nonce 真加载（这一步会真的吃显存）")
        text, data = call(proc, "pf_model_load",
                          {"model": MODEL, "port": PORT, "timeout_sec": 240,
                           "_timeout": 300, "_mcp_confirm": nonce})
        cost = time.time() - t0
        check("加载返回 ok", data.get("ok") is True, text[:300])
        print("        耗时 %.1fs" % cost)

        print("[6] 复核：端口在听、/v1/models 能列")
        check("端口 %d 已监听" % PORT, port_listening(PORT))
        # 端口在听 != 模型能服务：router 先起来，模型实例异步加载。
        # 这里轮询到真的能列模型为止，顺便量出"从返回 ok 到真能推理"还差多久。
        t1 = time.time()
        deadline = t1 + 120
        models = None
        while time.time() < deadline:
            models = v1_models(PORT)
            if (models or {}).get("data"):
                break
            time.sleep(2)
        ready = time.time() - t1
        ids = [m.get("id") for m in (models or {}).get("data", [])]
        check("/v1/models 返回模型", bool(ids), models)
        if ids:
            print("        就绪耗时 +%.1fs 可调用：%s" % (ready, ", ".join(str(i) for i in ids[:6])))
        else:
            print("        等待 %.0fs 仍列不出模型" % ready)

        print("[6.5] 真推理一句（证明加载出来的模型能干活，不只是端口开着）")
        try:
            r = http_json(PORT, "/v1/chat/completions", {
                "model": MODEL,
                "messages": [{"role": "user", "content": "只回答两个字：在线"}],
                "max_tokens": 32, "temperature": 0,
            }, timeout=120)
            msg = (r.get("choices") or [{}])[0].get("message", {})
            say = (msg.get("content") or msg.get("reasoning_content") or "").strip()
            check("模型返回了内容", bool(say), r)
            print("        模型说：%s" % say[:80].replace("\n", " "))
        except (urllib.error.HTTPError, urllib.error.URLError, OSError) as e:
            check("模型返回了内容", False, e)

        print("[6.6] 用 MCP 的 pf_chat 让模型说话（不碰应用层 /api/chat）")
        text, data = call(proc, "pf_chat", {
            "target": "local", "port": PORT, "max_tokens": 64,
            "messages": [{"role": "user", "content": "只回答两个字：在线"}],
        })
        nonce = grab_nonce(text, data)
        check("对话要求确认", bool(nonce), text[:160])
        if nonce:
            text, data = call(proc, "pf_chat", {
                "target": "local", "port": PORT, "max_tokens": 64,
                "messages": [{"role": "user", "content": "只回答两个字：在线"}],
                "_timeout": 180, "_mcp_confirm": nonce,
            })
            say = (data.get("content") or data.get("reasoning") or "").strip()
            check("pf_chat 拿到模型输出", data.get("ok") is True and bool(say), text[:300])
            check("走的是 MCP 直连通道", data.get("channel") == "mcp-local", data.get("channel"))
            print("        模型说：%s" % say[:80].replace("\n", " "))
            print("        token：%s" % (data.get("usage") or {}))

        print("[6.7] pf_bench 量吞吐（性能对比的基线）")
        text, data = call(proc, "pf_bench", {"port": PORT, "runs": 2, "max_tokens": 96})
        nonce = grab_nonce(text, data)
        if nonce:
            text, data = call(proc, "pf_bench", {"port": PORT, "runs": 2, "max_tokens": 96,
                                                "_timeout": 240, "_mcp_confirm": nonce})
            s = data.get("summary") or {}
            check("基准跑出结果", data.get("ok") is True and s.get("tps_median", 0) > 0, text[:300])
            for r in data.get("runs") or []:
                print("        第%d轮 %.2fs 生成 %d tok -> %.2f tok/s"
                      % (r["run"], r["sec"], r["completion_tokens"], r["tps"]))
            if s:
                print("        中位 %.2f tok/s（%.2fs/轮）"
                      % (s.get("tps_median", 0), s.get("sec_median", 0)))

        print("[7] pf_model_unload")
        text, data = call(proc, "pf_model_unload", {})
        nonce = grab_nonce(text, data)
        check("卸载要求确认", bool(nonce), text[:160])
        text, data = call(proc, "pf_model_unload", {"_mcp_confirm": nonce, "_timeout": 90})
        check("卸载返回 ok", data.get("ok") is True, text[:300])

        print("[8] 复核：端口已释放")
        for _ in range(10):
            if not port_listening(PORT):
                break
            time.sleep(1)
        check("端口 %d 已关闭" % PORT, not port_listening(PORT))
    finally:
        proc.terminate()
        err = proc.stderr.read()
        if err.strip():
            print("stderr:", err[:800])

    print()
    if fails:
        print("结果: %d 项失败 -> %s" % (len(fails), fails))
        return 1
    print("结果: 全部通过（AI 客户端不碰界面能自己加载/卸载模型）")
    return 0


if __name__ == "__main__":
    sys.exit(main())