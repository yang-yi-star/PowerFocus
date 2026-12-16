# -*- coding: utf-8 -*-
"""PowerFocus 集群网关（P1 原型）：一个 OpenAI 兼容入口，路由到多台设备节点。

用法：
  python tools/cluster_gateway.py --port 8090 [--peers E:\\PowerFocus\\cluster-peers.json]

节点表（JSON 数组）：
[
  {"name": "本机-Qwen3-8B", "base_url": "http://127.0.0.1:18090", "model": "Qwen3-8B",
   "score": 40, "prefill_tps": 1600, "api_key_file": "E:\\PowerFocus\\.model_key"},
  {"name": "手机-Termux", "base_url": "http://192.168.1.50:8081", "model": "qwen3-4b", "score": 8}
]

接口：
  GET  /cluster/health      -> {"ok": true}
  GET  /cluster/status      -> 均级账本（level/aggregate/devices）+ 节点表
  GET  /v1/models           -> 汇总各节点的 model 名
  POST /v1/chat/completions -> 按最早完成时间（cluster.route_plan）选节点并转发；stream 原样透传

安全：只绑 127.0.0.1 是缺省；对外监听请只在可信内网。peer 的密钥从 api_key_file 读取，
绝不写进响应。
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_MCP_DIR = str(ROOT / "mcp")
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)

from powerfocus_mcp import cluster  # noqa: E402


# ---------------------------------------------------------------- 节点表

def load_peers(path: str | os.PathLike) -> list[dict]:
    raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(raw, dict):
        raw = raw.get("peers") or []
    if not isinstance(raw, list) or not raw:
        raise ValueError("节点表为空：至少一个 {name, base_url, score}")
    peers: list[dict] = []
    seen: set[str] = set()
    for i, p in enumerate(raw):
        if not isinstance(p, dict):
            raise ValueError("peers[%d] 必须是对象" % i)
        name = str(p.get("name") or "peer%d" % (i + 1)).strip() or "peer%d" % (i + 1)
        url = str(p.get("base_url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError("peers[%d].base_url 必须是 http(s):// 开头" % i)
        try:
            score = float(p.get("score"))
        except (TypeError, ValueError):
            raise ValueError("peers[%d].score 必须是数字" % i)
        if score != score or score <= 0 or score in (float("inf"), float("-inf")):
            raise ValueError("peers[%d].score 必须 > 0" % i)
        if name in seen:
            raise ValueError("peers.name 不能重复")
        seen.add(name)
        q = dict(p)
        q["name"] = name
        q["base_url"] = url.rstrip("/")
        q["score"] = score
        peers.append(q)
    return peers


def _peer_api_key(peer: dict) -> str:
    if peer.get("api_key"):
        return str(peer["api_key"])
    kf = peer.get("api_key_file")
    if kf:
        try:
            return Path(kf).read_text(encoding="utf-8-sig").strip()
        except OSError:
            return ""
    return ""


def estimate_prompt_tokens(messages) -> int:
    """粗估 prompt token 数：内容字符数 // 4 + 每条消息 4 的开销（无 tokenizer 时的保守估）。"""
    if not isinstance(messages, list) or not messages:
        return 0
    chars = 0
    for m in messages:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            for item in c:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    chars += len(item["text"])
        else:
            chars += len(str(c or ""))
    return max(1, chars // 4 + 4 * len(messages))


def _chat_url(base_url: str) -> str:
    if base_url.endswith("/v1"):
        return base_url + "/chat/completions"
    return base_url + "/v1/chat/completions"


# ---------------------------------------------------------------- 状态

class GatewayState:
    def __init__(self, peers: list[dict], drop_below: float = 0.0):
        self.peers = list(peers)
        self.drop_below = float(drop_below or 0.0)
        self.lock = threading.Lock()
        self.stats = {p["name"]: {"requests": 0, "errors": 0, "last_ms": None} for p in peers}

    def nodes(self) -> list[dict]:
        out = []
        for p in self.peers:
            n: dict = {"name": p["name"], "score": p["score"]}
            if p.get("prefill_tps"):
                n["prefill_tps"] = p["prefill_tps"]
            if p.get("queue_sec"):
                n["queue_sec"] = p["queue_sec"]
            out.append(n)
        return out

    def plan(self) -> dict:
        lp = cluster.level_plan(
            [{"name": p["name"], "score": p["score"]} for p in self.peers],
            drop_below=self.drop_below)
        by = {d["name"]: d for d in lp.get("devices", [])}
        for p in self.peers:
            row = by.get(p["name"])
            if row is not None:
                row["base_url"] = p["base_url"]
                row["model"] = p.get("model")
        lp["peers"] = [
            {"name": p["name"], "base_url": p["base_url"], "model": p.get("model"),
             "score": p["score"],
             "stats": self.stats.get(p["name"], {})}
            for p in self.peers
        ]
        return lp

    def pick(self, prompt_tokens: float, max_tokens: float) -> dict:
        route = cluster.route_plan(self.nodes(), prompt_tokens, max_tokens)
        for p in self.peers:
            if p["name"] == route["best"]:
                return {"peer": p, "route": route}
        raise RuntimeError("route_plan 选出的节点不在 peers 里")

    def bump(self, name: str, ok: bool, ms: float | None = None) -> None:
        with self.lock:
            st = self.stats.setdefault(name, {"requests": 0, "errors": 0, "last_ms": None})
            st["requests"] += 1
            if not ok:
                st["errors"] += 1
            if ms is not None:
                st["last_ms"] = round(ms, 1)


# ---------------------------------------------------------------- HTTP

class GatewayHandler(BaseHTTPRequestHandler):
    state: GatewayState | None = None

    def log_message(self, fmt, *args):  # 安静：默认不刷 stderr
        pass

    def _send_json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        st = self.state
        if st is None:
            return self._send_json(500, {"ok": False, "error": "gateway state missing"})
        if path == "/cluster/health":
            return self._send_json(200, {"ok": True, "ts": time.time()})
        if path == "/cluster/status":
            return self._send_json(200, st.plan())
        if path == "/v1/models":
            data = [{"id": p.get("model") or p["name"], "object": "model",
                     "owned_by": "powerfocus-cluster", "name": p["name"]} for p in st.peers]
            return self._send_json(200, {"object": "list", "data": data})
        return self._send_json(404, {"ok": False, "error": "not found: %s" % path})

    def do_POST(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        st = self.state
        if st is None:
            return self._send_json(500, {"ok": False, "error": "gateway state missing"})
        if path != "/v1/chat/completions":
            return self._send_json(404, {"ok": False, "error": "not found: %s" % path})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8") or "{}")
        except Exception as e:  # noqa: BLE001
            return self._send_json(400, {"ok": False, "error": "bad json: %s" % e})
        if not isinstance(payload, dict):
            return self._send_json(400, {"ok": False, "error": "body must be a JSON object"})

        p_tok = estimate_prompt_tokens(payload.get("messages"))
        m_raw = payload.get("max_tokens") or payload.get("max_completion_tokens") or 512
        try:
            m_tok = float(m_raw)
        except (TypeError, ValueError):
            m_tok = 512.0
        try:
            picked = st.pick(p_tok, m_tok)
        except Exception as e:  # noqa: BLE001
            return self._send_json(500, {"ok": False, "error": "route failed: %s" % e})

        peer = picked["peer"]
        payload = dict(payload)
        if peer.get("model"):
            payload["model"] = peer["model"]
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        target = urllib.parse.urlparse(_chat_url(peer["base_url"]))
        conn_cls = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(target.hostname, target.port or (443 if target.scheme == "https" else 80),
                        timeout=600)
        headers = {"Content-Type": "application/json"}
        key = _peer_api_key(peer)
        if key:
            headers["Authorization"] = "Bearer " + key

        t0 = time.time()
        try:
            conn.request("POST", target.path, body=body, headers=headers)
            resp = conn.getresponse()
        except Exception as e:  # noqa: BLE001
            st.bump(peer["name"], ok=False)
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            return self._send_json(502, {"ok": False, "error": "peer unreachable: %s" % e})

        stream = bool(payload.get("stream"))
        try:
            if stream:
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.getheader("Content-Type") or "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                while True:
                    chunk = resp.read(1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            else:
                data = resp.read()
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.getheader("Content-Type") or "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            st.bump(peer["name"], ok=(resp.status < 400), ms=(time.time() - t0) * 1000)
        except Exception as e:  # noqa: BLE001
            st.bump(peer["name"], ok=False)
            try:
                self._send_json(502, {"ok": False, "error": "relay failed: %s" % e})
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def make_server(host: str = "127.0.0.1", port: int = 0,
                peers: list[dict] | None = None, drop_below: float = 0.0) -> ThreadingHTTPServer:
    """创建网关服务器（测试里传 port=0 让系统挑空闲端口）。"""
    state = GatewayState(peers or [], drop_below=drop_below)
    handler = type("BoundGatewayHandler", (GatewayHandler,), {"state": state})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="PowerFocus cluster gateway (OpenAI-compatible router)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--peers", default=str(ROOT / "cluster-peers.json"))
    ap.add_argument("--drop-below", type=float, default=0.0)
    args = ap.parse_args(argv)
    peers = load_peers(args.peers)
    srv = make_server(args.host, args.port, peers, drop_below=args.drop_below)
    print("cluster gateway on http://%s:%d  peers=%d" % (args.host, args.port, len(peers)), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())