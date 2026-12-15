# -*- coding: utf-8 -*-
"""模型生命周期与场景的 MCP 语义化封装测试。

pf_model_load / pf_model_unload / pf_scene_apply 都声明成 POST /api/command，
但执行时一律直连内核，并由 _DIRECT_ACTION 注入 action，调用方不必自己写 action。
全部用替身，不真的加载模型、不动本机。
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))

from powerfocus_mcp import server  # noqa: E402


class FakeKernel:
    kernel = Path("v0.13")

    def __init__(self, replies=(True, "OK: done")):
        self._replies = replies
        self.calls = []

    def call(self, cmd, timeout=30.0):
        self.calls.append((dict(cmd), timeout))
        return self._replies


def make_runtime(allow_write=True) -> server.Runtime:
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=allow_write)
    return server.Runtime(pol)


def payload_of(resp):
    try:
        return json.loads(resp["result"]["content"][0]["text"])
    except (KeyError, IndexError, ValueError):
        return resp


TOOL_NAMES = ("pf_model_load", "pf_model_unload", "pf_scene_apply")


def confirm_and_run(name, args, allow_write=True, replies=(True, "OK: done")):
    """取 nonce → 带 nonce 重放，返回 (最终响应, 假内核)。"""
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=allow_write)
    rt = make_runtime(allow_write=allow_write)
    fake = FakeKernel(replies)
    rt._direct = fake
    t = server.TOOL_BY_NAME[name]
    first = server.execute_tool(1, t, dict(args), pol, rt)
    assert first["result"]["resultType"] == "input_required", first
    assert fake.calls == [], "未确认前不得碰内核"
    nonce = first["result"]["confirm"]["nonce"]
    second = server.execute_tool(1, t, {**args, "_mcp_confirm": nonce}, pol, rt)
    return second, fake


# ---------------------------------------------------------------- 注册与形状

def test_model_tools_registered():
    for n in TOOL_NAMES:
        assert n in server.TOOL_BY_NAME, n


def test_model_tools_are_write():
    for n in TOOL_NAMES:
        assert server.TOOL_BY_NAME[n].risk == "write", n


def test_model_tools_all_declare_command_endpoint():
    for n in TOOL_NAMES:
        t = server.TOOL_BY_NAME[n]
        assert t.http_method == "POST" and t.path == "/api/command", n


def test_direct_action_map_covers_model_tools():
    assert server._DIRECT_ACTION["pf_model_load"] == "start_router"
    assert server._DIRECT_ACTION["pf_model_unload"] == "stop_router"
    assert server._DIRECT_ACTION["pf_scene_apply"] == "apply_scene"
    # 规则工具的动作由调用方传，映射必须为空，否则会覆盖掉 start/stop/apply_rules
    assert server._DIRECT_ACTION["pf_rules_control"] == ""


def test_scene_is_required():
    t = server.TOOL_BY_NAME["pf_scene_apply"]
    assert t.schema.get("required") == ["scene"]


def test_model_load_does_not_require_model():
    # 不带 model 应回落到内核默认模型，不能强制调用方填
    t = server.TOOL_BY_NAME["pf_model_load"]
    assert "model" not in (t.schema.get("required") or [])


def test_actions_exist_in_whitelist():
    # 两条通道（语义化工具 / pf_run_command）能力必须一致
    for a in ("start_router", "stop_router", "apply_scene"):
        assert a in server._ACTIONS, a


# ---------------------------------------------------------------- 执行语义

def test_model_load_injects_start_router():
    resp, fake = confirm_and_run("pf_model_load", {"model": "Qwen3-8B", "port": 8081, "warm": False})
    assert payload_of(resp)["ok"] is True
    cmd = fake.calls[0][0]
    assert cmd["action"] == "start_router"
    assert cmd["model"] == "Qwen3-8B"
    assert cmd["port"] == 8081


def test_model_unload_injects_stop_router():
    resp, fake = confirm_and_run("pf_model_unload", {})
    assert payload_of(resp)["ok"] is True
    assert fake.calls[0][0]["action"] == "stop_router"


def test_scene_apply_injects_apply_scene_and_passes_name():
    resp, fake = confirm_and_run("pf_scene_apply", {"scene": "gaming"})
    assert payload_of(resp)["ok"] is True
    cmd = fake.calls[0][0]
    assert cmd["action"] == "apply_scene"
    assert cmd["scene"] == "gaming"


def test_scene_missing_fails_before_kernel():
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = make_runtime()
    fake = FakeKernel()
    rt._direct = fake
    resp = server.execute_tool(1, server.TOOL_BY_NAME["pf_scene_apply"], {}, pol, rt)
    assert resp["error"]["code"] == -32602
    assert fake.calls == []


def test_model_tools_denied_without_allow_write():
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=False)
    rt = make_runtime(allow_write=False)
    resp = server.execute_tool(1, server.TOOL_BY_NAME["pf_model_load"], {"model": "x", "warm": False}, pol, rt)
    data = payload_of(resp)
    assert data["ok"] is False and "未启用" in data["error"]


def test_model_load_propagates_kernel_failure():
    resp, _ = confirm_and_run("pf_model_load", {"model": "不存在的模型", "warm": False},
                              replies=(False, "ERROR: 未知模型 preset"))
    data = payload_of(resp)
    assert data["ok"] is False and "未知模型" in data["error"]


def test_no_leftover_action_key_when_caller_sends_one():
    # 调用方误传 action 时，映射必须覆盖它，不能让 AI 把 load 变成别的动作
    resp, fake = confirm_and_run("pf_model_load", {"action": "kill_process", "model": "m", "warm": False})
    assert payload_of(resp)["ok"] is True
    assert fake.calls[0][0]["action"] == "start_router"


# ---------------------------------------------------------------- 预热（warm）

def test_warm_makes_load_report_resident(monkeypatch):
    """warm=true 时加载要报告"模型真的进显存了"，而不是只说 router 起来了。"""
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = make_runtime()
    rt._direct = FakeKernel()
    monkeypatch.setattr(server, "_probe_model_servers",
                        lambda root, timeout=2.5: [(8081, ["Qwen3-8B"])])
    seen = []

    def _http(host, port, method, path, body=None, headers=None, timeout=8.0):
        seen.append(body)
        return 200, {"choices": [{"message": {"content": "好"}}]}, ""
    monkeypatch.setattr(server, "_http_json", _http)

    t = server.TOOL_BY_NAME["pf_model_load"]
    first = server.execute_tool(1, t, {"model": "Qwen3-8B", "port": 8081}, pol, rt)
    nonce = first["result"]["confirm"]["nonce"]
    data = payload_of(server.execute_tool(
        1, t, {"model": "Qwen3-8B", "port": 8081, "_mcp_confirm": nonce}, pol, rt))
    assert data["ok"] is True
    assert data["resident"] is True
    assert data["warmup_sec"] >= 0
    assert data["endpoint"] == "http://127.0.0.1:8081/v1"
    assert seen and seen[0]["max_tokens"] == 1, "预热只该生成 1 个 token"


def test_warm_false_skips_the_extra_request(monkeypatch):
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = make_runtime()
    rt._direct = FakeKernel()
    monkeypatch.setattr(server, "_probe_model_servers",
                        lambda root, timeout=2.5: [(8081, ["M"])])
    seen = []
    monkeypatch.setattr(server, "_http_json",
                        lambda *a, **k: seen.append(1) or (200, {}, ""))
    t = server.TOOL_BY_NAME["pf_model_load"]
    first = server.execute_tool(1, t, {"port": 8081, "warm": False}, pol, rt)
    nonce = first["result"]["confirm"]["nonce"]
    data = payload_of(server.execute_tool(
        1, t, {"port": 8081, "warm": False, "_mcp_confirm": nonce}, pol, rt))
    assert data["ok"] is True
    assert "resident" not in data
    assert seen == []


def test_warm_failure_does_not_fail_the_load(monkeypatch):
    """预热失败不该让 load 整体报错，但要如实带上错误，让调用方知道"能用但没热"。"""
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = make_runtime()
    rt._direct = FakeKernel()
    monkeypatch.setattr(server, "_probe_model_servers",
                        lambda root, timeout=2.5: [(8081, ["M"])])
    monkeypatch.setattr(server, "_http_json",
                        lambda *a, **k: (500, None, "CUDA out of memory"))
    t = server.TOOL_BY_NAME["pf_model_load"]
    first = server.execute_tool(1, t, {"port": 8081}, pol, rt)
    nonce = first["result"]["confirm"]["nonce"]
    data = payload_of(server.execute_tool(
        1, t, {"port": 8081, "_mcp_confirm": nonce}, pol, rt))
    assert data["ok"] is True
    assert data["resident"] is False
    assert "out of memory" in data["warmup_error"]


def test_warm_when_port_not_yet_listing(monkeypatch):
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = make_runtime()
    rt._direct = FakeKernel()
    monkeypatch.setattr(server, "_probe_model_servers", lambda root, timeout=2.5: [])
    t = server.TOOL_BY_NAME["pf_model_load"]
    first = server.execute_tool(1, t, {"port": 8081}, pol, rt)
    nonce = first["result"]["confirm"]["nonce"]
    data = payload_of(server.execute_tool(
        1, t, {"port": 8081, "_mcp_confirm": nonce}, pol, rt))
    assert data["ok"] is True
    assert data["resident"] is False
    assert "还没列出模型" in data["warmup_error"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))