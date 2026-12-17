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
# 只带 exe 的包在干净机器上等于"能开但没用"：实测解压启动后 kernel_alive=false、
# ready=false，因为内核（versions/<slot>）和 tools 都还在源码树里没跟着走。
# 这里把内核、跨版本共享的 tools、示例配置一起打进去，陌生人解压即能用。
BUNDLE_DIRS = ("tools",)
EXCLUDE_SUFFIX = (".log", ".bak", ".pyc", ".tmp")
EXCLUDE_NAMES = {".auth_token", "router.pid", "rules_state.json",
                 "mem-guard.state.json",
                 # 内核运行时锁/状态：应用在跑时被独占，打包会 PermissionError
                 ".v3.lock", ".v2.lock", ".lock", "kernel.state.json",
                 "heartbeat.json", "session.json"}
EXCLUDE_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", ".venv"}
# 安卓手机节点素材（Termux APK + llama.cpp 安卓构建，合计约 110 MB）：只服务于
# 实验性集群模式的手机节点，Windows 用户的更新包里带上是纯负担，整体排除。
# 手机端安装步骤见 README「算力融合」一节的实验说明。
EXCLUDE_RELATIVE = {("tools", "phone")}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _skip(path: Path) -> bool:
    if path.name in EXCLUDE_NAMES or path.suffix in EXCLUDE_SUFFIX:
        return True
    # 内核运行期锁/临时件：既是 .lock 后缀也是点开头，两种都要挡
    if path.suffix in (".lock", ".pid") or path.name.endswith(".lock"):
        return True
    return any(part in EXCLUDE_DIRS for part in path.parts)


def bundle_files() -> list[tuple[Path, str]]:
    """内核 + 共享 tools + 示例配置，返回 (源文件, 包内路径) 列表。"""
    out: list[tuple[Path, str]] = []

    cur = ROOT / "versions" / "current.json"
    if not cur.is_file():
        raise SystemExit("缺少 versions/current.json，无法确定要打包的内核版本")
    slot = json.loads(cur.read_text(encoding="utf-8-sig"))["version"]
    kernel = ROOT / "versions" / slot
    if not kernel.is_dir():
        raise SystemExit(f"内核目录不存在：{kernel}")
    out.append((cur, "versions/current.json"))
    for path in sorted(kernel.rglob("*")):
        if path.is_file() and not _skip(path):
            out.append((path, "versions/" + slot + "/" + path.relative_to(kernel).as_posix()))

    for d in BUNDLE_DIRS:
        base = ROOT / d
        for path in sorted(base.rglob("*")):
            if not path.is_file() or _skip(path):
                continue
            if tuple(path.relative_to(ROOT).parts[:2]) in EXCLUDE_RELATIVE:
                continue
            out.append((path, d + "/" + path.relative_to(base).as_posix()))

    example = ROOT / "config" / "inference.example.json"
    if example.is_file():
        out.append((example, "config/inference.example.json"))
    return out


def build(dist: Path = DIST) -> Path:
    release = str(json.loads((dist / "VERSION.json").read_text(encoding="utf-8-sig"))["release"])
    if not re.fullmatch(r"v\d+\.\d+\.\d+", release):
        raise SystemExit(f"更新包版本无效：{release!r}")
    exe = dist / "电脑算力调度中心.exe"
    required = [exe, *(dist / name for name in SIDECARS)]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise SystemExit("缺少更新包组件：" + ", ".join(missing))
    bundle = bundle_files()
    manifest = {
        "schema": 2,
        "release": release,
        "platform": "win-x64",
        "application": "PowerFocus.exe",
        "application_sha256": sha256(exe),
        "sidecars": list(SIDECARS),
        "bundle_files": len(bundle),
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
        for src, arc in bundle:
            archive.write(src, arc)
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
        # 干净机器上要能真跑起来，内核与 tools 必须在包里
        if not any(n.startswith("versions/current.json") for n in names):
            raise SystemExit("更新包缺少 versions/current.json（干净环境会 kernel_alive=false）")
        if not any(n.startswith("versions/v") and n.endswith("MANIFEST.json") for n in names):
            raise SystemExit("更新包缺少内核文件")
        if not any(n.startswith("tools/model-router.ps1") for n in names):
            raise SystemExit("更新包缺少 tools/model-router.ps1")
        manifest = json.loads(archive.read("update-manifest.json").decode("utf-8-sig"))
        version_data = json.loads(archive.read("VERSION.json").decode("utf-8-sig"))
        tag = release or manifest.get("release")
        if manifest.get("schema") not in (1, 2) or manifest.get("release") != tag or version_data.get("release") != tag:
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
