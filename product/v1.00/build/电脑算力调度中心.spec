# -*- mode: python ; coding: utf-8 -*-
import json
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

BUILD_DIR = Path(SPECPATH).resolve()
PRODUCT_DIR = BUILD_DIR.parent
REPO_DIR = PRODUCT_DIR.parent.parent
CURRENT = json.loads((REPO_DIR / "versions" / "current.json").read_text(encoding="utf-8-sig"))["version"]
COMPONENT_DIR = REPO_DIR / "versions" / CURRENT

# ---- 版本资源：让 exe 的属性页显示真实版本，而不是空白 ----
from PyInstaller.utils.win32.versioninfo import (  # noqa: E402
    FixedFileInfo, StringFileInfo, StringStruct, StringTable,
    VarFileInfo, VarStruct, VSVersionInfo,
)

RELEASE = json.loads((PRODUCT_DIR / "app" / "VERSION.json").read_text(encoding="utf-8-sig"))["release"]
VER = RELEASE.lstrip("v")
_nums = [int(x) for x in VER.split(".") if x.isdigit()][:4]
while len(_nums) < 4:
    _nums.append(0)

_version_info = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=tuple(_nums), prodvers=tuple(_nums),
        mask=0x3F, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0),
    ),
    kids=[
        StringFileInfo([
            StringTable("080404B0", [
                StringStruct("CompanyName", "yang-yi-star"),
                StringStruct("FileDescription", "PowerFocus 电脑算力调度中心"),
                StringStruct("FileVersion", VER),
                StringStruct("InternalName", "PowerFocus"),
                StringStruct("LegalCopyright", "MIT License"),
                StringStruct("OriginalFilename", "电脑算力调度中心.exe"),
                StringStruct("ProductName", "PowerFocus"),
                StringStruct("ProductVersion", VER),
            ]),
        ]),
        VarFileInfo([VarStruct("Translation", [2052, 1200])]),
    ],
)
VERSION_FILE = BUILD_DIR / "version_info.txt"
VERSION_FILE.write_text(str(_version_info), encoding="utf-8")

datas = [
    (str(PRODUCT_DIR / "app" / "web"), "web"),
    (str(PRODUCT_DIR / "app" / "updater.ps1"), "."),
]
binaries = []
hiddenimports = ["app_paths", "dependency_bootstrap", "kvrt_bundle", "engine_adapters", "security_scan"]
tmp_ret = collect_all("uvicorn")
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all("webview")
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all("pythonnet")
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all("clr_loader")
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    [str(PRODUCT_DIR / "app" / "main.py")],
    pathex=[str(REPO_DIR), str(COMPONENT_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="电脑算力调度中心",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[str(PRODUCT_DIR / "app.ico")],
    manifest=str(BUILD_DIR / "app.manifest"),
    version=str(VERSION_FILE),
)
