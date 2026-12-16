# -*- coding: utf-8 -*-
"""集群网关（tools/cluster_gateway.py）测试：2 个本地 mock peer，不碰真模型。"""
import json
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import cluster_gateway as gw  # noqa: E402


class _MockPeer(BaseHTTPRequestHandler):
    calls: list = []
    auths: list = []

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        type(self).calls.append(body)
        type(self).auths.append(self.headers.get("Authorization"))
        out = json.dumps({
            "id": "chatcmpl-mock",
            "object": "chat.completion",
            "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def _mock_peer():
    cls = type("MockPeer", (_MockPeer,), {"calls": [], "auths": []})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, cls


def _gateway(peers, drop_below=0.0):
    srv = gw.make_server("127.0.0.1", 0, peers, drop_below=drop_below)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _post(url, payload):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def test_estimate_prompt_tokens_is_sane():
    assert gw.estimate_prompt_tokens([]) == 0
    assert gw.estimate_prompt_tokens([{"role": "user", "content": "x" * 40}]) == 40 // 4 + 4


def test_gateway_routes_to_fastest_and_relays(tmp_path):
    fast, fast_cls = _mock_peer()
    slow, slow_cls = _mock_peer()
    key_file = tmp_path / ".model_key"
    key_file.write_text("secret-key", encoding="utf-8")
    peers = [
        {"name": "fast", "base_url": "http://127.0.0.1:%d" % fast.server_address[1],
         "model": "fast-model", "score": 100, "api_key_file": str(key_file)},
        {"name": "slow", "base_url": "http://127.0.0.1:%d" % slow.server_address[1],
         "model": "slow-model", "score": 5},
    ]
    g = _gateway(peers)
    try:
        base = "http://127.0.0.1:%d" % g.server_address[1]
        code, body = _post(base + "/v1/chat/completions",
                           {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8})
        assert code == 200
        assert body["choices"][0]["message"]["content"] == "pong"
        assert len(fast_cls.calls) == 1 and len(slow_cls.calls) == 0
        assert fast_cls.calls[0]["model"] == "fast-model"      # 转发时用 peer 的模型名
        assert fast_cls.auths[0] == "Bearer secret-key"        # api_key_file 生效

        code, st = _get(base + "/cluster/status")
        assert code == 200 and st["ok"] is True
        assert st["level"] == 52.5 and st["n_active"] == 2
        assert st["conservation"]["balanced"] is True

        code, models = _get(base + "/v1/models")
        ids = {m["id"] for m in models["data"]}
        assert ids == {"fast-model", "slow-model"}
    finally:
        g.shutdown(); g.server_close()
        fast.shutdown(); fast.server_close()
        slow.shutdown(); slow.server_close()


def test_gateway_queue_sec_flips_to_idle_slow_peer():
    fast, fast_cls = _mock_peer()
    slow, slow_cls = _mock_peer()
    peers = [
        {"name": "fast", "base_url": "http://127.0.0.1:%d" % fast.server_address[1],
         "score": 100, "queue_sec": 999},
        {"name": "slow", "base_url": "http://127.0.0.1:%d" % slow.server_address[1],
         "score": 5},
    ]
    g = _gateway(peers)
    try:
        base = "http://127.0.0.1:%d" % g.server_address[1]
        code, _ = _post(base + "/v1/chat/completions",
                        {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8})
        assert code == 200
        assert len(fast_cls.calls) == 0 and len(slow_cls.calls) == 1
    finally:
        g.shutdown(); g.server_close()
        fast.shutdown(); fast.server_close()
        slow.shutdown(); slow.server_close()


def test_load_peers_rejects_bad_config(tmp_path):
    import pytest
    bad = tmp_path / "peers.json"
    bad.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        gw.load_peers(bad)
    bad.write_text(json.dumps([{"name": "x", "base_url": "ftp://x", "score": 1}]),
                   encoding="utf-8")
    with pytest.raises(ValueError):
        gw.load_peers(bad)
    bad.write_text(json.dumps([{"name": "x", "base_url": "http://127.0.0.1:1", "score": 0}]),
                   encoding="utf-8")
    with pytest.raises(ValueError):
        gw.load_peers(bad)