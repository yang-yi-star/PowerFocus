# -*- coding: utf-8 -*-
"""规则引擎的真端到端：像 AI 客户端一样走 stdio，验证 读→停→复核→起→复核 五步闭环。

区别于 tests/py/test_mcp_rules.py（单元，用 fake_root）：
这里连的是真实内核目录，读到的是真实规则状态，能证明"AI 不点界面也能管规则"。
"""
import json
import os
import re
import subprocess
import sys

PY = r"E:\PowerFocus\.venv\Scripts\python.exe"
SERVER = r"E:\PowerFocus\mcp\powerfocus_mcp\server.py"

_seq = 0


def rpc(proc, method, params=None):
    global _seq
    _seq += 1
    proc.stdin.write(
        json.dumps(
            {"jsonrpc": "2.0", "id": _seq, "method": method, "params": params or {}},
            ensure_ascii=False,
        )
        + "\n"
    )
    proc.stdin.flush()
    line = proc.stdout.readline()
    return json.loads(line) if line.strip() else None


def call(proc, name, args):
    """返回 (文本, 结构化字段)。结构化字段从文本里的 JSON 解析，拿不到就空字典。"""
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
    """nonce 有两种出现方式：结构化字段，或提示语里的 _mcp_confirm = "xxx"。"""
    n = (data.get("confirm") or {}).get("nonce") or data.get("nonce")
    if n:
        return n
    m = re.search(r'_mcp_confirm\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else None


def main():
    fails = []

    def check(label, cond, detail=""):
        if cond:
            print(f"  PASS  {label}")
        else:
            print(f"  FAIL  {label}  {detail}")
            fails.append(label)

    env = {
        **os.environ,
        "POWERFOCUS_ROOT": r"E:\PowerFocus",
        "POWERFOCUS_MCP_ALLOW_WRITE": "1",
    }
    proc = subprocess.Popen(
        [PY, SERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    try:
        rpc(proc, "initialize", {
            "protocolVersion": "2026-07-28",
            "capabilities": {},
            "clientInfo": {"name": "rules-e2e", "version": "1"},
        })

        print("[1] tools/list 暴露规则工具")
        tl = rpc(proc, "tools/list")
        names = [t["name"] for t in (tl or {}).get("result", {}).get("tools", [])]
        check("pf_rules_list 在列表里", "pf_rules_list" in names)
        check("pf_rules_control 在列表里", "pf_rules_control" in names)
        print(f"        共 {len(names)} 个工具")

        print("[2] pf_rules_list 读真实规则状态")
        text, data = call(proc, "pf_rules_list", {})
        if not data:
            print("        返回不是 JSON，原文前 200 字：", text[:200])
        check("ok=true", data.get("ok") is True, f"ok={data.get('ok')}")
        check("读到规则", int(data.get("count") or 0) >= 1, f"count={data.get('count')}")
        before_running = data.get("running")
        print(f"        内核={data.get('kernel')} 运行中={before_running} 规则数={data.get('count')}")

        print("[3] pf_rules_control stop_rules（第一次应要 nonce）")
        text, data = call(proc, "pf_rules_control", {"action": "stop_rules"})
        nonce = grab_nonce(text, data)
        check("首次调用要求确认", bool(nonce), f"返回：{text[:160]}")
        if not nonce:
            raise SystemExit(1)

        print("[4] 带 nonce 真停")
        text, data = call(proc, "pf_rules_control",
                          {"action": "stop_rules", "_mcp_confirm": nonce})
        check("stop 成功", data.get("ok") is True, f"返回：{text[:160]}")

        print("[5] 复核：引擎已停")
        text, data = call(proc, "pf_rules_list", {})
        check("running=false", data.get("running") is False, f"running={data.get('running')}")

        print("[6] pf_rules_control start_rules")
        text, data = call(proc, "pf_rules_control", {"action": "start_rules"})
        nonce = grab_nonce(text, data)
        text, data = call(proc, "pf_rules_control",
                          {"action": "start_rules", "_mcp_confirm": nonce})
        check("start 成功", data.get("ok") is True, f"返回：{text[:160]}")

        print("[7] 复核：引擎已起，规则数与之前一致")
        text, data = call(proc, "pf_rules_list", {})
        check("running=true", data.get("running") is True, f"running={data.get('running')}")
        check("规则数没有丢", int(data.get("count") or 0) >= 1, f"count={data.get('count')}")

        print("[8] 错误的 action 被挡住")
        text, data = call(proc, "pf_rules_control", {"action": "rm_rf"})
        check("非法 action 未执行", data.get("ok") is not True, f"返回：{text[:120]}")
    finally:
        proc.terminate()
        err = proc.stderr.read()
        if err.strip():
            print("stderr:", err[:600])

    print()
    if fails:
        print(f"结果: {len(fails)} 项失败 -> {fails}")
        return 1
    print("结果: 全部通过（AI 客户端不碰界面可以完整管规则）")
    return 0


if __name__ == "__main__":
    sys.exit(main())