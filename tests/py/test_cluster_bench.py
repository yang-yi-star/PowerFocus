# -*- coding: utf-8 -*-
"""集群节点自测速（cluster_bench / pf_cluster_bench）测试：mock peer，不碰真模型。"""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))

from powerfocus_mcp import cluster, cluster_bench, server  # noqa: E402


class _BenchPeer(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        _BenchPeer.seen.append(body)
        mt = int(body.get("max_tokens") or 1)
        time.sleep(0.01 + 0.001 * mt)   # 让耗时随 max_tokens 增长，模拟 decode
        out = json.dumps({
            "id": "x", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": mt, "total_tokens": 7 + mt},
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def _peer():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _BenchPeer)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_bench_peer_measures_score_and_prefill():
    srv = _peer()
    try:
        peer = {"name": "m", "base_url": "http://127.0.0.1:%d" % srv.server_address[1],
                "model": "m"}
        res = cluster_bench.bench_peer(peer, max_tokens=24, timeout=10)
        assert res["ok"] is True
        assert res["score"] > 0 and res["prefill_tps"] and res["prefill_tps"] > 0
        assert res["completion_tokens"] == 24 and res["prompt_tokens"] == 7
    finally:
        srv.shutdown(); srv.server_close()


def test_bench_disables_prompt_cache_and_warms_up():
    """预热 1 次 + 计时 2 次 = 3 个请求，且都带 cache_prompt=false（否则第二次命中 KV 缓存，prefill 虚高）。"""
    srv = _peer()
    try:
        _BenchPeer.seen = []
        peer = {"name": "m", "base_url": "http://127.0.0.1:%d" % srv.server_address[1],
                "model": "m"}
        res = cluster_bench.bench_peer(peer, max_tokens=8, timeout=10)
        assert res["ok"] is True
        assert len(_BenchPeer.seen) == 3
        assert all(b.get("cache_prompt") is False for b in _BenchPeer.seen)
    finally:
        srv.shutdown(); srv.server_close()


def test_bench_file_writes_scores_and_plan(tmp_path):
    a, b = _peer(), _peer()
    try:
        pf = tmp_path / "cluster-peers.json"
        pf.write_text(json.dumps([
            {"name": "a", "base_url": "http://127.0.0.1:%d" % a.server_address[1], "model": "a", "score": 1},
            {"name": "b", "base_url": "http://127.0.0.1:%d" % b.server_address[1], "model": "b", "score": 1},
        ]), encoding="utf-8")
        out = cluster_bench.bench_file(pf, max_tokens=16, timeout=10)
        assert out["ok"] is True and out["n"] == 2 and out["n_ok"] == 2
        reloaded = json.loads(pf.read_text(encoding="utf-8"))
        scores = [p["score"] for p in reloaded]
        assert all(s > 0 for s in scores)
        assert all("bench" in p and "ts" in p["bench"] for p in reloaded)
        assert out["plan"]["level"] == round(sum(scores) / 2, 4)
        assert abs(sum(p["work_share"] for p in out["plan"]["devices"]) - 1.0) < 1e-3
    finally:
        a.shutdown(); a.server_close(); b.shutdown(); b.server_close()


def test_bench_file_records_error_for_unreachable_peer(tmp_path):
    good = _peer()
    try:
        pf = tmp_path / "cluster-peers.json"
        pf.write_text(json.dumps([
            {"name": "good", "base_url": "http://127.0.0.1:%d" % good.server_address[1],
             "model": "g", "score": 1},
            {"name": "dead", "base_url": "http://127.0.0.1:1", "model": "d", "score": 9},
        ]), encoding="utf-8")
        out = cluster_bench.bench_file(pf, max_tokens=8, timeout=2)
        assert out["n_ok"] == 1 and out["ok"] is True
        reloaded = {p["name"]: p for p in json.loads(pf.read_text(encoding="utf-8"))}
        assert reloaded["dead"]["score"] == 9          # 失败节点保留原 score
        assert "error" in reloaded["dead"]["bench"]
    finally:
        good.shutdown(); good.server_close()


def test_cluster_bench_tool_is_write_and_hidden_by_default():
    t = server.TOOL_BY_NAME["pf_cluster_bench"]
    assert t.risk == "write"
    ro = [x.name for x in server.visible_tools(server.Policy(root=str(ROOT)))]
    rw = [x.name for x in server.visible_tools(server.Policy(root=str(ROOT), allow_write=True))]
    assert "pf_cluster_bench" not in ro
    assert "pf_cluster_bench" in rw


def test_execute_cluster_bench_via_tool_with_nonce(tmp_path):
    srv = _peer()
    try:
        (tmp_path / "versions").mkdir()
        (tmp_path / "cluster-peers.json").write_text(json.dumps([
            {"name": "m", "base_url": "http://127.0.0.1:%d" % srv.server_address[1],
             "model": "m", "score": 1},
        ]), encoding="utf-8")
        pol = server.Policy(root=str(tmp_path), port=19999, allow_write=True)
        rt = server.Runtime(pol)
        args = {"max_tokens": 16, "timeout": 10}
        first = server.execute_tool(1, server.TOOL_BY_NAME["pf_cluster_bench"], args, pol, rt)
        assert first["result"]["resultType"] == "input_required"
        nonce = first["result"]["confirm"]["nonce"]
        second = server.execute_tool(1, server.TOOL_BY_NAME["pf_cluster_bench"],
                                     dict(args, _mcp_confirm=nonce), pol, rt)
        data = json.loads(second["result"]["content"][0]["text"])
        assert data["ok"] is True and data["n_ok"] == 1
        assert data["plan"]["level"] == data["results"][0]["score"]
    finally:
        srv.shutdown(); srv.server_close()