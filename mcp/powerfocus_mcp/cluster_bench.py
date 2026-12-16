# -*- coding: utf-8 -*-
"""集群节点自测速（bench）并写回节点表。

给 `cluster-peers.json` 里每台 peer 发两次 OpenAI 兼容的 `chat/completions`：
  1) max_tokens=1  → 记 t1（近似 prefill + HTTP 开销）
  2) max_tokens=N  → 记 t2、completion_tokens
差分估 decode 速度： decode_tps = (ct2 − ct1) / max(1e-3, t2 − t1)
近似 prefill：      prefill_tps = prompt_tokens / max(1e-3, t1)

把 score / prefill_tps / bench 元数据写回 peers 文件（临时文件 + os.replace 原子替换，LF 换行）。
只用标准库，MCP server 的 `pf_cluster_bench` 与 `tools/cluster_bench.py` 共用。
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any

from . import cluster

DEFAULT_PROMPT = "用一句话回答：我们为什么要调度算力？"
DEFAULT_MAX_TOKENS = 48


def _chat_url(base_url: str) -> str:
    b = str(base_url).rstrip("/")
    return b + "/chat/completions" if b.endswith("/v1") else b + "/v1/chat/completions"


def _api_key(peer: dict) -> str:
    if peer.get("api_key"):
        return str(peer["api_key"])
    kf = peer.get("api_key_file")
    if kf:
        try:
            return Path(kf).read_text(encoding="utf-8-sig").strip()
        except OSError:
            return ""
    return ""


def _post_chat(peer: dict, prompt: str, max_tokens: int, timeout: float) -> tuple[float, dict]:
    payload = {
        "model": peer.get("model") or "",
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": int(max_tokens),
        "temperature": 0,
        "stream": False,
        # 关掉 prompt 缓存：否则第二次请求会复用第一次的 KV，prefill 测不准、差分 decode 也会失真
        "cache_prompt": False,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    key = _api_key(peer)
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(_chat_url(peer["base_url"]), data=body,
                                 headers=headers, method="POST")
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    t1 = time.perf_counter()
    return t1 - t0, json.loads(raw.decode("utf-8"))


def bench_peer(peer: dict, prompt: str = DEFAULT_PROMPT,
               max_tokens: int = DEFAULT_MAX_TOKENS, timeout: float = 120.0) -> dict[str, Any]:
    """对单个 peer 做两请求差分测速；失败返回 {ok: False, error}。"""
    name = str(peer.get("name") or "peer")
    try:
        # 预热一次（不计时）：把页缓存/线程池弄热，避免首次请求噪声把数值拉偏
        _post_chat(peer, prompt, 1, timeout)
        dt1, r1 = _post_chat(peer, prompt, 1, timeout)
        dt2, r2 = _post_chat(peer, prompt, max_tokens, timeout)
    except Exception as e:  # noqa: BLE001
        return {"name": name, "ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    u1 = r1.get("usage") or {}
    u2 = r2.get("usage") or {}
    ct1 = float(u1.get("completion_tokens") or 0)
    ct2 = float(u2.get("completion_tokens") or 0)
    pt2 = float(u2.get("prompt_tokens") or 0)

    dec_sec = dt2 - dt1
    if ct2 > ct1 and dec_sec > 0:
        decode_tps = (ct2 - ct1) / dec_sec
    elif dt2 > 0 and ct2 > 0:
        decode_tps = ct2 / dt2
    else:
        return {"name": name, "ok": False, "error": "usage 缺失或无 completion_tokens"}

    prefill_tps = (pt2 / dt1) if (pt2 > 0 and dt1 > 0) else None
    return {
        "name": name,
        "ok": True,
        "score": round(decode_tps, 3),
        "prefill_tps": round(prefill_tps, 1) if prefill_tps else None,
        "elapsed_1tok_sec": round(dt1, 3),
        "elapsed_sec": round(dt2, 3),
        "prompt_tokens": int(pt2),
        "completion_tokens": int(ct2),
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def bench_file(path: str | os.PathLike, prompt: str = DEFAULT_PROMPT,
               max_tokens: int = DEFAULT_MAX_TOKENS, timeout: float = 120.0,
               write: bool = True) -> dict[str, Any]:
    """对 peers 文件里每个节点测速并写回 score/prefill_tps；返回结果 + 最新均级账本。"""
    p = Path(path)
    raw = json.loads(p.read_text(encoding="utf-8-sig"))
    if isinstance(raw, dict):
        raw = raw.get("peers") or []
    if not isinstance(raw, list) or not raw:
        raise ValueError("节点表为空：至少一个 peer")

    results: list[dict[str, Any]] = []
    for peer in raw:
        if not isinstance(peer, dict):
            continue
        res = bench_peer(peer, prompt=prompt, max_tokens=max_tokens, timeout=timeout)
        results.append(res)
        if res.get("ok"):
            peer["score"] = res["score"]
            if res.get("prefill_tps"):
                peer["prefill_tps"] = res["prefill_tps"]
            peer["bench"] = {k: res[k] for k in (
                "score", "prefill_tps", "elapsed_1tok_sec", "elapsed_sec",
                "prompt_tokens", "completion_tokens", "ts")}
        else:
            peer["bench"] = {"error": res.get("error"), "ts": time.strftime("%Y-%m-%d %H:%M:%S")}

    if write:
        tmp = p.with_name(p.name + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, p)

    ok_results = [r for r in results if r.get("ok")]
    out: dict[str, Any] = {
        "ok": bool(ok_results),
        "n": len(results),
        "n_ok": len(ok_results),
        "results": results,
    }
    devices = [{"name": pr.get("name"), "score": pr.get("score")}
               for pr in raw if isinstance(pr, dict)
               and pr.get("name") and pr.get("score") is not None]
    if devices:
        try:
            out["plan"] = cluster.level_plan(devices)
        except ValueError as e:
            out["plan_error"] = str(e)
    return out