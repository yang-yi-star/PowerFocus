# -*- coding: utf-8 -*-
"""内置智能体（app/agent.py）的安全边界测试。

测什么：模型能提出什么、不能提出什么、提出后是否真的不会自己执行。
不测什么：真实模型是否听话——那是提示词质量，不是代码边界。
"""
import asyncio
import json
import sys
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "product" / "v1.00" / "app"
sys.path.insert(0, str(APP))

import agent  # noqa: E402


def test_destructive_actions_are_not_reachable():
    """kill / stress 既不能提，也不在工具表里。"""
    assert "kill_process" not in agent.PROPOSE_ACTIONS
    assert "stress_process" not in agent.PROPOSE_ACTIONS
    exported = json.dumps(agent.TOOL_SCHEMAS, ensure_ascii=False)
    assert "kill_process" not in exported
    assert "stress_process" not in exported


def test_validate_proposal_requires_targets():
    assert agent.validate_proposal({"action": "kill_process", "reason": "x"})[0] is False
    assert agent.validate_proposal({"action": "focus", "reason": "x"})[0] is False
    assert agent.validate_proposal(
        {"action": "focus", "process_name": "chrome", "level": "turbo", "reason": "x"})[0] is False
    assert agent.validate_proposal(
        {"action": "focus", "process_name": "chrome", "level": "high", "reason": "x"})[0] is True
    assert agent.validate_proposal({"action": "apply_scene", "reason": "x"})[0] is False
    assert agent.validate_proposal({"action": "stop_router", "reason": "x"})[0] is True


def test_propose_action_is_not_executed():
    """模型提出动作时，execute() 不能被调用。"""
    executed = []

    async def execute(name, args):
        executed.append(name)
        return {"cpu": 12}

    async def call_model(payload):
        if not any(m.get("role") == "tool" for m in payload["messages"]):
            return {"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {
                    "name": "propose_action",
                    "arguments": json.dumps({"action": "set_power_plan", "plan": "high",
                                             "reason": "打游戏前先切高性能"})}}]}}]}
        return {"choices": [{"message": {"content": "建议切到高性能电源方案。"}}]}

    out = asyncio.run(agent.run([{"role": "user", "content": "帮我提点性能"}], call_model, execute))
    assert executed == []
    assert out["proposals"][0]["action"] == "set_power_plan"
    assert "高性能" in out["reply"]


def test_read_tool_runs_and_result_is_fed_back():
    async def execute(name, args):
        assert name == "get_snapshot"
        return {"cpu": 37.5, "mem_percent": 61, "process_count": 240}

    async def call_model(payload):
        tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
        if not tool_msgs:
            return {"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "get_snapshot", "arguments": "{}"}}]}}]}
        assert "37.5" in tool_msgs[0]["content"]
        return {"choices": [{"message": {"content": "CPU 37.5%，内存 61%，正常。"}}]}

    out = asyncio.run(agent.run([{"role": "user", "content": "现在怎么样"}], call_model, execute))
    assert out["steps"][0]["tool"] == "get_snapshot"
    assert out["steps"][0]["ok"] is True
    assert "37.5" in out["reply"]


def test_unknown_tool_and_bad_args_do_not_crash():
    async def execute(name, args):
        raise AssertionError("不应被调用")

    async def call_model(payload):
        if not any(m.get("role") == "tool" for m in payload["messages"]):
            return {"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "run_shell", "arguments": "{}"}},
                {"id": "c2", "type": "function",
                 "function": {"name": "find_process", "arguments": "{not json"}}]}}]}
        return {"choices": [{"message": {"content": "没找到能用的工具。"}}]}

    out = asyncio.run(agent.run([{"role": "user", "content": "x"}], call_model, execute))
    assert out["steps"][0]["ok"] is False
    assert out["reply"]