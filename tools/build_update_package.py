#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成/校验 PowerFocus Windows 自动更新 ZIP。

ZIP 是应用更新单元：主 EXE、版本附件和合规附件一起发布。包外层 SHA256 由
GitHub Release 资产 digest 提供；包内清单再固定 EXE 的 SHA256。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "product" / "v1.00" / "dist"
SIDECARS = ("VERSION.json", "LICENSE", "THIRD_PARTY_NOTICES.md", "SBOM.cdx.json")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build(dist: Path = DIST) -> Path:
    release = str(json.loads((dist / "VERSION.json").read_text(encoding="utf-8-sig"))["release"])
    if not re.fullmatch(r"v\d+\.\d+\.\d+", release):
        raise SystemExit(f"更新包版本无效：{release!r}")
    exe = dist / "电脑算力调度中心.exe"
    required = [exe, *(dist / name for name in SIDECARS)]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise SystemExit("缺少更新包组件：" + ", ".join(missing))
    manifest = {
        "schema": 1,
        "release": release,
        "platform": "win-x64",
        "application": "PowerFocus.exe",
        "application_sha256": sha256(exe),
        "sidecars": list(SIDECARS),
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    output = dist / f"PowerFocus-{release}-win-x64.zip"
    temp = output.with_suffix(".zip.tmp")
    with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        archive.write(exe, "PowerFocus.exe")
        for name in SIDECARS:
            archive.write(dist / name, name)
        license_dir = dist / "LICENSES"
        if not license_dir.is_dir() or not any(license_dir.glob("*.txt")):
            raise SystemExit("更新包缺少 LICENSES 许可证全文")
        for path in sorted(license_dir.rglob("*")):
            if path.is_file():
                archive.write(path, "LICENSES/" + path.relative_to(license_dir).as_posix())
        archive.writestr("update-manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    temp.replace(output)
    verify(output, release)
    print(f"UPDATE_PACKAGE={output}")
    print(f"UPDATE_PACKAGE_SHA256={sha256(output)}")
    return output


def verify(path: Path, release: str | None = None) -> None:
    with zipfile.ZipFile(path) as archive:
        names = {info.filename for info in archive.infolist() if not info.is_dir()}
        required = {"update-manifest.json", "PowerFocus.exe", *SIDECARS}
        if not required.issubset(names):
            raise SystemExit("更新包缺少：" + ", ".join(sorted(required - names)))
        manifest = json.loads(archive.read("update-manifest.json").decode("utf-8-sig"))
        version_data = json.loads(archive.read("VERSION.json").decode("utf-8-sig"))
        tag = release or manifest.get("release")
        if manifest.get("schema") != 1 or manifest.get("release") != tag or version_data.get("release") != tag:
            raise SystemExit("更新包清单或 VERSION.json 版本不一致")
        if path.name != f"PowerFocus-{tag}-win-x64.zip":
            raise SystemExit("更新包文件名与版本不一致")
        actual = hashlib.sha256(archive.read("PowerFocus.exe")).hexdigest()
        if actual != manifest.get("application_sha256"):
            raise SystemExit("更新包内 EXE 哈希与清单不一致")
        if not any(name.startswith("LICENSES/") and name.endswith(".txt") for name in names):
            raise SystemExit("更新包未包含第三方许可证全文")
    print(f"UPDATE_PACKAGE_CHECK=PASS release={tag}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist", type=Path, default=DIST)
    parser.add_argument("--check", type=Path, help="只校验指定更新 ZIP")
    parser.add_argument("--release")
    args = parser.parse_args()
    if args.check:
        verify(args.check, args.release)
    else:
        build(args.dist)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
