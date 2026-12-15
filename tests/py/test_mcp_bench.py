# -*- coding: utf-8 -*-
"""pf_bench：本地推理基准工具。

它存在的意义是把"性能调到极致"变成可测量的东西——
没有基线，改参数之后只能说"好像快了"。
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


def bench(args, probe=None, http=None, monkeypatch=None):
    pol = server.Policy(root=str(ROOT), port=19999, allow_write=True)
    rt = server.Runtime(pol)
    if probe is not None:
        monkeypatch.setattr(server, "_probe_model_servers", probe)
    calls = []
    if http is not None:
        def _fake(host, port, method, path, body=None, headers=None, timeout=8.0):
            calls.append({"port": port, "body": body, "timeout": timeout})
            return http(host, port, method, path, body, headers, timeout)
        monkeypatch.setattr(server, "_http_json", _fake)

    t = server.TOOL_BY_NAME["pf_bench"]
    first = server.execute_tool(1, t, dict(args), pol, rt)
    assert first["result"]["resultType"] == "input_required", first
    nonce = first["result"]["confirm"]["nonce"]
    data = payload_of(server.execute_tool(1, t, {**args, "_mcp_confirm": nonce}, pol, rt))
    return data, calls


def fake_http(comp_tokens=64, prompt_tokens=20):
    def _h(host, port, method, path, body, headers, timeout):
        return 200, {"choices": [{"message": {"content": "ok"}}],
                     "usage": {"completion_tokens": comp_tokens,
                               "prompt_tokens": prompt_tokens}}, ""
    return _h


def test_bench_registered_as_write():
    t = server.TOOL_BY_NAME["pf_bench"]
    assert t.risk == "write"


def test_bench_needs_no_model_server(monkeypatch):
    data, _ = bench({}, probe=lambda root, timeout=2.5: [], monkeypatch=monkeypatch)
    assert data["ok"] is False
    assert "pf_model_load" in data["error"]


def test_bench_collects_runs_and_summary(monkeypatch):
    data, calls = bench({"runs": 3, "max_tokens": 32},
                        probe=lambda root, timeout=2.5: [(18090, ["M"])],
                        http=fake_http(64), monkeypatch=monkeypatch)
    assert data["ok"] is True
    assert len(data["runs"]) == 3
    assert len(calls) == 4, "3 轮 + 1 次热身"
    assert calls[0]["body"]["max_tokens"] == 1, "热身只生成 1 个 token，别浪费算力"
    assert data["cold_start_sec"] is not None
    assert data["summary"]["tps_median"] > 0
    assert data["model"] == "M"
    assert data["port"] == 18090
    # 每轮都按给定 max_tokens 下发，横向对比才有意义
    assert all(c["body"]["max_tokens"] == 32 for c in calls[1:])
    assert all(c["body"]["temperature"] == 0 for c in calls[1:])
    # 统计里不能混进热身那一轮
    assert len(data["runs"]) == len(calls) - 1


def test_bench_can_skip_warmup(monkeypatch):
    data, calls = bench({"runs": 2, "warmup": False},
                        probe=lambda root, timeout=2.5: [(18090, ["M"])],
                        http=fake_http(), monkeypatch=monkeypatch)
    assert len(calls) == 2
    assert data["cold_start_sec"] is None


def test_bench_clamps_extremes(monkeypatch):
    data, calls = bench({"runs": 99, "max_tokens": 99999, "warmup": False},
                        probe=lambda root, timeout=2.5: [(18090, ["M"])],
                        http=fake_http(), monkeypatch=monkeypatch)
    assert data["ok"] is True
    assert len(calls) == 10, "轮数上限 10，别让一次调用把机器占满"
    assert calls[0]["body"]["max_tokens"] == 2048


def test_bench_reports_http_failure_with_round(monkeypatch):
    def _bad(host, port, method, path, body, headers, timeout):
        return 503, None, "overloaded"
    data, _ = bench({"runs": 2}, probe=lambda root, timeout=2.5: [(18090, ["M"])],
                    http=_bad, monkeypatch=monkeypatch)
    assert data["ok"] is False
    assert data["status"] == 503
    assert "第 1 轮" in data["error"]


def test_bench_explicit_dead_port_not_silently_switched(monkeypatch):
    data, calls = bench({"port": 9999}, probe=lambda root, timeout=2.5: [(18090, ["M"])],
                        http=fake_http(), monkeypatch=monkeypatch)
    assert data["ok"] is False
    assert "9999" in data["error"]
    assert calls == []


def test_bench_partial_failure_keeps_done_runs(monkeypatch):
    state = {"n": 0}

    def _flaky(host, port, method, path, body, headers, timeout):
        state["n"] += 1
        if state["n"] == 3:          # 第 1 次是热身，第 3 次是正式第 2 轮
            return 500, None, "boom"
        return 200, {"choices": [{"message": {"content": "ok"}}],
                     "usage": {"completion_tokens": 32, "prompt_tokens": 10}}, ""
    data, _ = bench({"runs": 3}, probe=lambda root, timeout=2.5: [(18090, ["M"])],
                    http=_flaky, monkeypatch=monkeypatch)
    assert data["ok"] is False
    assert len(data["runs_done"]) == 1, "已经跑完的那轮要保留，方便判断是偶发还是稳定坏"


def test_bench_flags_suspect_reload(monkeypatch):
    """某轮突然慢 3 倍以上，几乎一定是模型被驱逐重载，必须标出来。"""
    def _h(host, port, method, path, body, headers, timeout):
        return 200, {"choices": [{"message": {"content": "ok"}}],
                     "usage": {"completion_tokens": 32, "prompt_tokens": 10}}, ""

    # 每轮两个读数：热身 0.2s、r1 2s、r2 10s、r3 2s
    seq = iter([0.0, 0.2, 1.0, 3.0, 4.0, 14.0, 15.0, 17.0])
    monkeypatch.setattr(server.time, "perf_counter", lambda: next(seq))
    data, _ = bench({"runs": 3}, probe=lambda root, timeout=2.5: [(18090, ["M"])],
                    http=_h, monkeypatch=monkeypatch)
    assert data["ok"] is True
    flags = [r["suspect_reload"] for r in data["runs"]]
    assert flags == [False, True, False], flags
    assert data["summary"]["sec_median"] == 2.0


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))