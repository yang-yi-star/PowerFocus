#!/usr/bin/env python3
"""Build a clean MCP zip whose version matches the desktop release."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=ROOT / "product/v1.00/dist")
    args = parser.parse_args()
    release = json.loads((ROOT / "product/v1.00/app/VERSION.json").read_text(encoding="utf-8-sig"))["release"]
    version = release.removeprefix("v")
    mcp = json.loads((ROOT / "mcp/VERSION.json").read_text(encoding="utf-8-sig"))
    if mcp.get("mcp_version") != version or mcp.get("target_app_version") != version:
        raise SystemExit("MCP 与主应用发布版本不一致")

    output_dir = args.output_dir if args.output_dir.is_absolute() else ROOT / args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / f"PowerFocus-MCP-{release}.zip"
    files = sorted(
        (p for p in (ROOT / "mcp").rglob("*")
         if p.is_file()
         and "__pycache__" not in p.parts
         and p.suffix != ".pyc"
         and ".bak" not in p.name),
        key=lambda p: p.as_posix(),
    )
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for path in files:
            archive.write(path, path.relative_to(ROOT).as_posix())
    with ZipFile(output) as archive:
        names = set(archive.namelist())
        required = {"mcp/VERSION.json", "mcp/README.md", "mcp/powerfocus_mcp/server.py"}
        if not required <= names:
            raise SystemExit(f"MCP ZIP 缺少必要文件：{sorted(required - names)}")
        if any("__pycache__" in name or name.endswith(".pyc") for name in names):
            raise SystemExit("MCP ZIP 含 Python 缓存")
        if any(".bak" in name for name in names):
            raise SystemExit("MCP ZIP 含 .bak 备份文件")
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    print(f"MCP_ZIP={output}")
    print(f"FILES={len(files)}")
    print(f"SHA256={digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
