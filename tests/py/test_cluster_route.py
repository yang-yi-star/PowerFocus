# -*- coding: utf-8 -*-
"""pf_cluster_route（最早完成时间路由）测试：纯函数 + MCP 只读工具。"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))

from powerfocus_mcp import cluster, server  # noqa: E402


def payload_of(resp):
    try:
        return json.loads(resp["result"]["content"][0]["text"])
    except (KeyError, IndexError, ValueError):
        return resp


def call(args):
    policy = server.Policy(root=str(ROOT))
    return payload_of(server.execute_tool(
        1, server.TOOL_BY_NAME["pf_cluster_route"], args, policy,
        server.Runtime(server.Policy(root=str(ROOT), port=19999))))


def test_route_plan_prefers_fast_node():
    out = cluster.route_plan([{"name": "slow", "score": 5}, {"name": "fast", "score": 100}],
                             prompt_tokens=100, max_tokens=100)
    assert out["best"] == "fast"
    assert [r["name"] for r in out["ranking"]] == ["fast", "slow"]
    fast = out["ranking"][0]
    assert fast["prefill_tps"] == 3000.0  # 缺省 prefill = score × 30
    assert fast["est_total_sec"] == round(100 / 3000.0 + 100 / 100.0, 4)
    slow = out["ranking"][1]
    assert slow["est_total_sec"] == round(100 / 150.0 + 100 / 5.0, 4)


def test_route_plan_queue_can_flip_choice():
    out = cluster.route_plan([
        {"name": "fast-but-busy", "score": 100, "queue_sec": 100},
        {"name": "slow-idle", "score": 5},
    ], prompt_tokens=0, max_tokens=10)
    assert out["best"] == "slow-idle"


def test_route_plan_respects_prefill_tps():
    out = cluster.route_plan([
        {"name": "a", "score": 10, "prefill_tps": 1000},
        {"name": "b", "score": 10, "prefill_tps": 10},
    ], prompt_tokens=1000, max_tokens=1)
    assert out["best"] == "a"


def test_route_plan_rejects_bad_input():
    with pytest.raises(ValueError):
        cluster.route_plan([])
    with pytest.raises(ValueError):
        cluster.route_plan([{"name": "x", "score": 1}], max_tokens=0)
    with pytest.raises(ValueError):
        cluster.route_plan([{"name": "x", "score": -1}])
    with pytest.raises(ValueError):
        cluster.route_plan([{"name": "x", "score": 1}, {"name": "x", "score": 2}])


def test_cluster_route_tool_registered_readonly_and_works():
    t = server.TOOL_BY_NAME["pf_cluster_route"]
    assert t.risk == "read"
    assert "nodes" in t.schema["properties"]
    names = [x.name for x in server.visible_tools(server.Policy(root=str(ROOT)))]
    assert "pf_cluster_route" in names
    out = call({"nodes": [{"name": "a", "score": 5}, {"name": "b", "score": 100}],
                "prompt_tokens": 100, "max_tokens": 32})
    assert out["ok"] is True and out["best"] == "b"
    bad = call({"nodes": []})
    assert bad["ok"] is False and "error" in bad