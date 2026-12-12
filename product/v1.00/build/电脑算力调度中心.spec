# -*- mode: python ; coding: utf-8 -*-
import json
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

BUILD_DIR = Path(SPECPATH).resolve()
PRODUCT_DIR = BUILD_DIR.parent
REPO_DIR = PRODUCT_DIR.parent.parent
CURRENT = json.loads((REPO_DIR / "versions" / "current.json").read_text(encoding="utf-8-sig"))["version"]
COMPONENT_DIR = REPO_DIR / "versions" / CURRENT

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
)
