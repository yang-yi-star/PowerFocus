# -*- coding: utf-8 -*-
"""CLI：给 cluster-peers.json 里每台设备节点自测速并写回 score/prefill_tps。

用法：
  .venv\\Scripts\\python.exe tools\\cluster_bench.py [--max-tokens 48] [--timeout 120] [--no-write]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_MCP_DIR = str(ROOT / "mcp")
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)

from powerfocus_mcp import cluster_bench  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="PowerFocus cluster bench (self-report scores)")
    ap.add_argument("--peers", default=str(ROOT / "cluster-peers.json"))
    ap.add_argument("--max-tokens", type=int, default=cluster_bench.DEFAULT_MAX_TOKENS)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args(argv)
    out = cluster_bench.bench_file(args.peers, max_tokens=args.max_tokens,
                                   timeout=args.timeout, write=not args.no_write)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())