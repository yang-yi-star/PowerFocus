# -*- coding: utf-8 -*-
"""pf_chat target=local 的 MCP 内直连通道测试。

这块的意义：本地推理不能依赖桌面应用的端口配置（应用缺省指 8080，
而这台机器的 8080 被 DeepSeek Harness 占着）。MCP 自己探测、自己调，
才是"完全 MCP 形态"。
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))

from powerfocus_mcp import server  # noqa: E402


def payload_of(resp):
    try:
        return json.loads(resp["result"]["content"][0]["text"])
    except (KeyError, IndexError, ValueError):
        return resp


def chat_once(args, policy=None, probe=None, http=None, monkeypatch=None):
    """走完整的 execute_tool（含 nonce 两步），返回 (最终数据, 调用记录)。"""
    pol = policy or server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = server.Runtime(pol)
    if probe is not None:
        monkeypatch.setattr(server, "_probe_model_servers", probe)
    calls = []
    if http is not None:
        def _fake(host, port, method, path, body=None, headers=None, timeout=8.0):
            calls.append({"port": port, "method": method, "path": path, "body": body,
                          "headers": headers or {}})
            return http(host, port, method, path, body, headers, timeout)
        monkeypatch.setattr(server, "_http_json", _fake)

    t = server.TOOL_BY_NAME["pf_chat"]
    first = server.execute_tool(1, t, dict(args), pol, rt)
    assert first["result"]["resultType"] == "input_required", first
    nonce = first["result"]["confirm"]["nonce"]
    second = server.execute_tool(1, t, {**args, "_mcp_confirm": nonce}, pol, rt)
    return payload_of(second), calls


def ok_http(content="在线", usage=None):
    def _h(host, port, method, path, body, headers, timeout):
        return 200, {"choices": [{"message": {"content": content},
                                  "finish_reason": "stop"}],
                     "usage": usage or {"prompt_tokens": 9, "completion_tokens": 2},
                     "model": (body or {}).get("model")}, ""
    return _h


# ---------------------------------------------------------------- 无可用模型

def test_no_model_server_gives_actionable_error(monkeypatch):
    data, _ = chat_once(
        {"target": "local", "messages": [{"role": "user", "content": "hi"}]},
        probe=lambda root, timeout=2.5: [], monkeypatch=monkeypatch)
    assert data["ok"] is False
    assert "pf_model_load" in data["error"]
    assert "8081" in data["error"]          # 要告诉调用方该用哪个端口
    assert data["probed_ports"]              # 探过哪些端口是可复现信息


# ---------------------------------------------------------------- 自动探测

def test_auto_picks_first_listening_port(monkeypatch):
    data, calls = chat_once(
        {"target": "local", "messages": [{"role": "user", "content": "hi"}]},
        probe=lambda root, timeout=2.5: [(18090, ["Qwen3-8B"]), (8081, ["Heiti"])],
        http=ok_http("在"), monkeypatch=monkeypatch)
    assert data["ok"] is True
    assert data["port"] == 18090
    assert data["model"] == "Qwen3-8B"
    assert data["content"] == "在"
    assert calls[-1]["path"] == "/v1/chat/completions"
    assert calls[-1]["port"] == 18090


def test_model_falls_back_to_first_available(monkeypatch):
    data, calls = chat_once(
        {"target": "local", "model": "不存在的", "port": 18090,
         "messages": [{"role": "user", "content": "hi"}]},
        probe=lambda root, timeout=2.5: [(18090, ["Qwen3-8B"])],
        http=ok_http("ok"), monkeypatch=monkeypatch)
    assert data["ok"] is True
    assert calls[-1]["body"]["model"] == "Qwen3-8B"


# ---------------------------------------------------------------- 指定端口

def test_explicit_port_must_be_live(monkeypatch):
    data, calls = chat_once(
        {"target": "local", "port": 9999, "messages": [{"role": "user", "content": "hi"}]},
        probe=lambda root, timeout=2.5: [(18090, ["Qwen3-8B"])],
        http=ok_http(), monkeypatch=monkeypatch)
    assert data["ok"] is False
    assert "9999" in data["error"]
    assert calls == [], "指定端口没服务时不得偷偷换端口去打"


def test_explicit_live_port_is_used(monkeypatch):
    data, calls = chat_once(
        {"target": "local", "port": 8081, "messages": [{"role": "user", "content": "hi"}]},
        probe=lambda root, timeout=2.5: [(8081, ["A"]), (18090, ["B"])],
        http=ok_http("x"), monkeypatch=monkeypatch)
    assert data["ok"] is True
    assert data["port"] == 8081


# ---------------------------------------------------------------- 异常与透传

def test_http_error_is_reported_not_swallowed(monkeypatch):
    def _bad(host, port, method, path, body, headers, timeout):
        return 500, None, '{"error":"boom"}'
    data, _ = chat_once(
        {"target": "local", "messages": [{"role": "user", "content": "hi"}]},
        probe=lambda root, timeout=2.5: [(18090, ["A"])],
        http=_bad, monkeypatch=monkeypatch)
    assert data["ok"] is False
    assert data["status"] == 500
    assert "boom" in data["error"]


def test_usage_and_reasoning_passed_through(monkeypatch):
    def _h(host, port, method, path, body, headers, timeout):
        return 200, {"choices": [{"message": {"content": "答", "reasoning_content": "想"},
                                  "finish_reason": "length"}],
                     "usage": {"prompt_tokens": 5, "completion_tokens": 1}}, ""
    data, _ = chat_once(
        {"target": "local", "messages": [{"role": "user", "content": "hi"}]},
        probe=lambda root, timeout=2.5: [(18090, ["A"])],
        http=_h, monkeypatch=monkeypatch)
    assert data["ok"] is True
    assert data["reasoning"] == "想"
    assert data["finish_reason"] == "length"
    assert data["usage"]["prompt_tokens"] == 5


def test_local_chat_does_not_touch_app_api(monkeypatch):
    """核心断言：local 通道完全不走应用的 /api/chat。"""
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = server.Runtime(pol)
    called = []
    monkeypatch.setattr(rt, "api", lambda *a, **k: called.append(a) or {"ok": True})
    monkeypatch.setattr(server, "_probe_model_servers",
                        lambda root, timeout=2.5: [(18090, ["A"])])
    monkeypatch.setattr(server, "_http_json", ok_http("done"))

    t = server.TOOL_BY_NAME["pf_chat"]
    first = server.execute_tool(1, t, {"target": "local",
                                       "messages": [{"role": "user", "content": "hi"}]}, pol, rt)
    nonce = first["result"]["confirm"]["nonce"]
    data = payload_of(server.execute_tool(
        1, t, {"target": "local", "_mcp_confirm": nonce,
               "messages": [{"role": "user", "content": "hi"}]}, pol, rt))
    assert data["ok"] is True and data["channel"] == "mcp-local"
    assert called == [], "本地对话不该打到应用层"


def test_cloud_target_still_uses_app(monkeypatch):
    """上云仍走应用层（那把云端 key 在应用里），不能被本地通道吃掉。"""
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = server.Runtime(pol)
    called = []
    monkeypatch.setattr(rt, "api", lambda *a, **k: called.append(a) or {"ok": True})
    monkeypatch.setattr(server, "_probe_model_servers",
                        lambda root, timeout=2.5: [(18090, ["A"])])

    t = server.TOOL_BY_NAME["pf_chat"]
    first = server.execute_tool(1, t, {"target": "cloud",
                                       "messages": [{"role": "user", "content": "hi"}]}, pol, rt)
    nonce = first["result"]["confirm"]["nonce"]
    server.execute_tool(1, t, {"target": "cloud", "_mcp_confirm": nonce,
                               "messages": [{"role": "user", "content": "hi"}]}, pol, rt)
    assert called, "cloud 目标必须走应用层"


def test_context_overflow_returns_structured_fields(monkeypatch):
    """prompt 超窗（HTTP 400 exceed_context_size_error）要给出可执行的结构化字段。"""
    err_body = {
        "error": {
            "code": 400,
            "message": "request (8302 tokens) exceeds the available context size (8192 tokens), try increasing it",
            "type": "exceed_context_size_error",
            "n_prompt_tokens": 8302,
            "n_ctx": 8192,
        }
    }

    def _h(host, port, method, path, body, headers, timeout):
        return 400, err_body, json.dumps(err_body)

    data, _ = chat_once(
        {"target": "local", "messages": [{"role": "user", "content": "hi"}]},
        probe=lambda root, timeout=2.5: [(18090, ["A"])],
        http=_h, monkeypatch=monkeypatch)
    assert data["ok"] is False
    assert data["status"] == 400
    assert data["error_type"] == "exceed_context_size_error"
    assert data["n_prompt_tokens"] == 8302
    assert data["n_ctx"] == 8192
    assert "8192" in data["hint"]


def test_connection_reset_gives_actionable_hint(monkeypatch):
    """驱动复位会让连接被重置；错误里要给 pf_model_ensure 这条恢复路径。"""
    def _h(host, port, method, path, body, headers, timeout):
        raise ConnectionResetError(10054, "连接被对端重置")

    data, _ = chat_once(
        {"target": "local", "messages": [{"role": "user", "content": "hi"}]},
        probe=lambda root, timeout=2.5: [(18090, ["A"])],
        http=_h, monkeypatch=monkeypatch)
    assert data["ok"] is False
    assert data.get("error_type") == "connection_reset"
    assert "pf_model_ensure" in data.get("hint", "")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))