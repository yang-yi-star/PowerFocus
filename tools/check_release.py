#!/usr/bin/env python3
"""Release consistency gate: fail instead of publishing mixed app/MCP/kernel metadata."""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_json(relative: str) -> dict:
    return json.loads((ROOT / relative).read_text(encoding="utf-8-sig"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-installed", action="store_true")
    parser.add_argument("--dist", action="store_true", help="also validate product/v1.00/dist/VERSION.json")
    args = parser.parse_args()

    errors: list[str] = []
    app_version = load_json("product/v1.00/app/VERSION.json")
    release = str(app_version.get("release", ""))
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", release)
    if not match:
        errors.append(f"app/VERSION.json release 不是 vX.Y.Z：{release!r}")
        version = ""
    else:
        version = release[1:]

    mcp = load_json("mcp/VERSION.json")
    for key in ("mcp_version", "target_app_version"):
        if str(mcp.get(key)) != version:
            errors.append(f"mcp/VERSION.json {key}={mcp.get(key)!r}，期望 {version!r}")
    if version not in mcp.get("tested_app_versions", []):
        errors.append(f"mcp tested_app_versions 未包含 {version}")

    manifest = load_json("product/v1.00/MANIFEST.json")
    if str(manifest.get("release_version")) != version:
        errors.append(f"MANIFEST release_version={manifest.get('release_version')!r}，期望 {version!r}")
    current = load_json("versions/current.json")
    if str(manifest.get("kernel_version")) != str(current.get("version")):
        errors.append("MANIFEST kernel_version 与 versions/current.json 不一致")

    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8-sig")
    if f"### [{version}]" not in changelog:
        errors.append(f"CHANGELOG.md 缺少 ### [{version}] 发布段")
    policy = (ROOT / "docs/VERSION_POLICY.md").read_text(encoding="utf-8-sig")
    if f"`{release}`" not in policy:
        errors.append(f"docs/VERSION_POLICY.md 发布索引缺少 {release}")

    example = load_json("config/inference.example.json")
    if example.get("llama_cpp", {}).get("server_exe") or example.get("default_model_path"):
        errors.append("公开 inference.example.json 不得写入开发机绝对路径")

    if args.dist:
        dist_path = ROOT / "product/v1.00/dist/VERSION.json"
        if not dist_path.is_file():
            errors.append("缺少 product/v1.00/dist/VERSION.json")
        else:
            dist = json.loads(dist_path.read_text(encoding="utf-8-sig"))
            if dist.get("release") != release:
                errors.append(f"dist release={dist.get('release')!r}，期望 {release!r}")
            if dist.get("kernel_version") != current.get("version"):
                errors.append("dist kernel_version 与当前内核指针不一致")

    if args.check_installed:
        for req_file in ("requirements.txt", "requirements-dev.txt"):
            for raw in (ROOT / req_file).read_text(encoding="utf-8-sig").splitlines():
                line = raw.strip()
                if not line or line.startswith(("#", "-")) or "==" not in line:
                    continue
                name, expected = line.split("==", 1)
                try:
                    actual = importlib.metadata.version(name)
                except importlib.metadata.PackageNotFoundError:
                    errors.append(f"未安装依赖 {name}")
                    continue
                if actual != expected:
                    errors.append(f"{name} 已装 {actual}，声明 {expected}")

    if errors:
        for error in errors:
            print(f"FAIL {error}")
        return 1
    print(f"PASS release={release} kernel={current.get('version')} metadata consistent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
