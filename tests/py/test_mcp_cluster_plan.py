# -*- coding: utf-8 -*-
"""pf_cluster_plan（均级调度账本）的 MCP 测试。

覆盖：注册为只读工具、用户例子 5/15/100/150 的均值/缺口/盈余守恒、
water-filling 份额、drop_below 剔除弱设备后重算 U、非法输入报错。
"""
import json
import sys
from pathlib import Path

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
        1, server.TOOL_BY_NAME["pf_cluster_plan"], args, policy,
        server.Runtime(server.Policy(root=str(ROOT), port=19999))))


def _devs(scores, names=None):
    names = names or ["d%d" % (i + 1) for i in range(len(scores))]
    return [{"name": n, "score": s} for n, s in zip(names, scores)]


def test_cluster_plan_is_registered_readonly():
    t = server.TOOL_BY_NAME["pf_cluster_plan"]
    assert t.risk == "read"
    assert "devices" in t.schema["properties"]
    assert t.schema["required"] == ["devices"]
    names = [x.name for x in server.visible_tools(server.Policy(root=str(ROOT)))]
    assert "pf_cluster_plan" in names


def test_level_plan_user_example_5_15_100_150():
    out = call({"devices": _devs([5, 15, 100, 150])})
    assert out["ok"] is True
    assert out["level"] == 67.5
    assert out["aggregate"] == 270.0
    assert out["n_active"] == 4
    assert out["conservation"] == {
        "deficit_total": 115.0, "surplus_total": 115.0, "balanced": True}
    roles = {d["name"]: d["role"] for d in out["devices"]}
    assert roles == {"d1": "receiver", "d2": "receiver",
                     "d3": "supplier", "d4": "supplier"}
    by = {d["name"]: d for d in out["devices"]}
    assert by["d1"]["deficit"] == 62.5 and by["d2"]["deficit"] == 52.5
    assert by["d3"]["surplus"] == 32.5 and by["d4"]["surplus"] == 82.5
    assert by["d1"]["level_units"] == round(5 / 67.5, 4)
    shares = [d["work_share"] for d in out["devices"]]
    assert abs(sum(shares) - 1.0) < 1e-3
    assert abs(shares[0] - 5 / 270) < 1e-5
    assert shares == sorted(shares)  # 算力越大分得越多


def test_level_plan_single_device_is_balanced():
    out = cluster.level_plan([{"name": "solo", "score": 42}])
    assert out["level"] == 42.0
    assert out["devices"][0]["role"] == "balanced"
    assert out["devices"][0]["deficit"] == 0 and out["devices"][0]["surplus"] == 0
    assert out["conservation"]["balanced"] is True


def test_drop_below_excludes_weak_device_and_recomputes_level():
    out = call({"devices": _devs([1, 100, 100]), "drop_below": 0.2})
    assert out["n_active"] == 2 and out["n_excluded"] == 1
    assert out["excluded"][0]["name"] == "d1"
    assert out["level"] == 100.0
    assert all(d["name"] != "d1" for d in out["devices"])
    assert out["conservation"]["balanced"] is True


def test_drop_below_zero_keeps_everyone():
    out = call({"devices": _devs([1, 100, 100])})
    assert out["n_active"] == 3 and out["n_excluded"] == 0
    assert out["level"] == 67.0


def test_cluster_plan_rejects_bad_input():
    assert call({"devices": []})["ok"] is False
    assert call({"devices": [{"name": "bad", "score": 0}]})["ok"] is False
    assert call({"devices": [{"name": "bad", "score": "fast"}]})["ok"] is False
    assert call({"devices": _devs([1, 2]) + [{"name": "d1", "score": 3}]})["ok"] is False
    assert call({"devices": _devs([1, 2]), "drop_below": 1.5})["ok"] is False


def _status(rt_root):
    policy = server.Policy(root=str(rt_root))
    return payload_of(server.execute_tool(
        1, server.TOOL_BY_NAME["pf_cluster_status"], {}, policy,
        server.Runtime(server.Policy(root=str(rt_root), port=19999))))


def test_cluster_status_reads_peers_file(tmp_path):
    (tmp_path / "versions").mkdir()
    (tmp_path / "cluster-peers.json").write_text(json.dumps([
        {"name": "a", "base_url": "http://127.0.0.1:1", "score": 5},
        {"name": "b", "base_url": "http://127.0.0.1:2", "score": 15},
    ]), encoding="utf-8")
    out = _status(tmp_path)
    assert out["ok"] is True
    assert out["level"] == 10.0 and out["n_active"] == 2
    assert {p["name"] for p in out["peers"]} == {"a", "b"}


def test_cluster_status_missing_file_is_ok_false(tmp_path):
    (tmp_path / "versions").mkdir()
    out = _status(tmp_path)
    assert out["ok"] is False and "cluster-peers.json" in out["error"]