#!/usr/bin/env python3
"""Inventory GGUF files below explicitly supplied roots; never scans all drives by default."""
from __future__ import annotations

import argparse
import os
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("roots", nargs="+", type=Path, help="directories to scan")
    parser.add_argument("--output", type=Path, help="inventory text path; default: out/gguf-inventory-<timestamp>.txt")
    args = parser.parse_args()

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output = args.output or ROOT / "out" / f"gguf-inventory-{stamp}.txt"
    if not output.is_absolute():
        output = ROOT / output
    output.parent.mkdir(parents=True, exist_ok=True)

    rows: list[tuple[float, str]] = []
    seen: set[str] = set()
    for supplied in args.roots:
        root = supplied.expanduser().resolve()
        if not root.is_dir():
            parser.error(f"扫描根目录不存在：{root}")
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, onerror=lambda _e: None):
            dirnames[:] = [d for d in dirnames if d.lower() not in {"$recycle.bin", "system volume information"}]
            for filename in filenames:
                if not filename.lower().endswith(".gguf"):
                    continue
                path = Path(dirpath) / filename
                key = os.path.normcase(str(path))
                if key in seen:
                    continue
                seen.add(key)
                try:
                    rows.append((path.stat().st_size / (1024**3), str(path)))
                except OSError:
                    continue

    rows.sort(reverse=True)
    text = "".join(f"{size:.2f}\t{path}\n" for size, path in rows)
    output.write_text(text, encoding="utf-8", newline="\n")
    print(f"GGUF_COUNT {len(rows)}")
    print(f"OUTPUT {output}")
    for size, path in rows:
        print(f"{size:.2f}\t{path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
