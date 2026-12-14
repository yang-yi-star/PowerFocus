# -*- coding: utf-8 -*-
"""规则引擎 MCP 工具测试：pf_rules_list（只读）与 pf_rules_control（写）。

全部用替身：不启动内核、不动本机真实规则文件。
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

    def alive(self):
        return True

    def status(self, timeout=20.0):
        return {"ok": True}

    def scenes(self):
        return []

    def processes(self, limit=120):
        return []

    def call(self, cmd, timeout=30.0):
        self.calls.append((dict(cmd), timeout))
        return self._replies


def make_runtime(port=19999, allow_write=True) -> server.Runtime:
    pol = server.Policy(root=str(ROOT), port=port, allow_write=allow_write)
    return server.Runtime(pol)


def payload_of(resp):
    try:
        return json.loads(resp["result"]["content"][0]["text"])
    except (KeyError, IndexError, ValueError):
        return resp


@pytest.fixture()
def fake_root(tmp_path):
    """造一个最小内核目录，只放规则文件。"""
    vdir = tmp_path / "versions" / "v0.13"
    vdir.mkdir(parents=True)
    (vdir / "rules.json").write_text(json.dumps({
        "rules": [
            {"name": "r-infer", "enabled": True, "desc": "推理加速",
             "when": {"process_name": "llama-server"}, "then": {"action": "focus"}},
            {"name": "r-restrain", "enabled": False, "desc": "后台压制",
             "when": {"cpu_gt_pct": 2}, "then": {"action": "demote"}},
        ]
    }, ensure_ascii=False), encoding="utf-8")
    (vdir / "rules_state.json").write_text(json.dumps({
        "time": "2026-12-14 22:00:00",
        "running": True,
        "foreground_pid": 12024,
        "rules_active": [{"rule": "r-infer", "pid": 9936, "seconds": 7}],
        "fire_counts": {"r-infer": 3},
    }, ensure_ascii=False), encoding="utf-8")
    return tmp_path


# ---------------------------------------------------------------- 注册与风险

def test_rules_tools_registered():
    assert "pf_rules_list" in server.TOOL_BY_NAME
    assert "pf_rules_control" in server.TOOL_BY_NAME


def test_rules_list_is_read_control_is_write():
    assert server.TOOL_BY_NAME["pf_rules_list"].risk == "read"
    assert server.TOOL_BY_NAME["pf_rules_control"].risk == "write"


def test_rules_control_action_enum():
    props = server.TOOL_BY_NAME["pf_rules_control"].schema["properties"]
    assert set(props["action"]["enum"]) == {"start_rules", "stop_rules", "apply_rules"}


def test_rules_actions_also_reachable_via_run_command():
    # 走通用命令通道也能下这三个动作，避免两条路能力不一致
    assert "start_rules" in server._ACTIONS
    assert "stop_rules" in server._ACTIONS
    assert "apply_rules" in server._ACTIONS


# ---------------------------------------------------------------- 只读工具

def test_rules_list_parses_files(fake_root):
    pol = server.Policy(root=str(fake_root), port=19999)
    resp = server._execute_rules_list(1, {}, pol, make_runtime())
    data = payload_of(resp)
    assert data["ok"] is True
    assert data["count"] == 2
    assert data["running"] is True
    by_name = {r["name"]: r for r in data["rules"]}
    assert by_name["r-infer"]["enabled"] is True
    assert by_name["r-infer"]["fires"] == 3
    assert by_name["r-infer"]["active"][0]["pid"] == 9936
    assert by_name["r-restrain"]["enabled"] is False
    assert by_name["r-restrain"]["active"] == []


def test_rules_list_survives_missing_state_file(fake_root):
    (fake_root / "versions" / "v0.13" / "rules_state.json").unlink()
    pol = server.Policy(root=str(fake_root), port=19999)
    data = payload_of(server._execute_rules_list(1, {}, pol, make_runtime()))
    assert data["ok"] is True and data["count"] == 2
    assert data["rules"][0]["fires"] == 0


def test_rules_list_reports_missing_rules_file(fake_root):
    (fake_root / "versions" / "v0.13" / "rules.json").unlink()
    pol = server.Policy(root=str(fake_root), port=19999)
    data = payload_of(server._execute_rules_list(1, {}, pol, make_runtime()))
    assert data["ok"] is False and "rules.json" in data["error"]


def test_rules_list_reports_broken_json(fake_root):
    (fake_root / "versions" / "v0.13" / "rules.json").write_text("{不是JSON", encoding="utf-8")
    pol = server.Policy(root=str(fake_root), port=19999)
    data = payload_of(server._execute_rules_list(1, {}, pol, make_runtime()))
    assert data["ok"] is False and "解析失败" in data["error"]


def test_rules_list_does_not_need_kernel():
    # 只读工具不碰 rt，传 None 都不该崩
    pol = server.Policy(root=str(ROOT), port=19999)
    resp = server._execute_rules_list(1, {}, pol, None)
    assert "result" in resp


# ---------------------------------------------------------------- 写工具

def test_rules_control_denied_without_allow_write():
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=False)
    rt = make_runtime(allow_write=False)
    t = server.TOOL_BY_NAME["pf_rules_control"]
    data = payload_of(server.execute_tool(1, t, {"action": "stop_rules"}, pol, rt))
    assert data["ok"] is False and "未启用" in data["error"]


def test_rules_control_requires_nonce():
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = make_runtime()
    fake = FakeKernel()
    rt._direct = fake
    t = server.TOOL_BY_NAME["pf_rules_control"]
    resp = server.execute_tool(1, t, {"action": "start_rules"}, pol, rt)
    assert resp["result"]["resultType"] == "input_required"
    assert resp["result"]["confirm"]["nonce"]
    assert fake.calls == []          # 未确认前绝不碰内核


def test_rules_control_executes_with_nonce():
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = make_runtime()
    fake = FakeKernel()
    rt._direct = fake
    t = server.TOOL_BY_NAME["pf_rules_control"]

    first = server.execute_tool(1, t, {"action": "apply_rules"}, pol, rt)
    nonce = first["result"]["confirm"]["nonce"]
    second = server.execute_tool(1, t, {"action": "apply_rules", "_mcp_confirm": nonce}, pol, rt)
    assert payload_of(second)["ok"] is True
    assert fake.calls and fake.calls[0][0]["action"] == "apply_rules"


def test_rules_control_rejects_unknown_action():
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = make_runtime()
    t = server.TOOL_BY_NAME["pf_rules_control"]
    resp = server.execute_tool(1, t, {"action": "reboot_everything"}, pol, rt)
    assert resp["error"]["code"] == -32602


def test_rules_control_propagates_kernel_failure():
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = make_runtime()
    fake = FakeKernel(replies=(False, "ERROR: 规则引擎未加载"))
    rt._direct = fake
    t = server.TOOL_BY_NAME["pf_rules_control"]

    first = server.execute_tool(1, t, {"action": "start_rules"}, pol, rt)
    nonce = first["result"]["confirm"]["nonce"]
    second = server.execute_tool(1, t, {"action": "start_rules", "_mcp_confirm": nonce}, pol, rt)
    assert payload_of(second)["ok"] is False