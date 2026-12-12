#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PowerFocus 独立更新器进程级往返测试（Windows）。

构建三个真实 EXE：旧版、正常新版、启动即退出的坏新版。分别验证：
1. 旧进程退出后安装正常新版，健康接口必须报告新 build_id；
2. 坏新版启动失败后，旧 EXE/版本附件恢复，健康接口必须报告旧 build_id。

运行：.venv\\Scripts\\python.exe tests\\integration\\updater_roundtrip.py --work-dir <空目录>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools import build_update_package  # noqa: E402

sys.path.insert(0, str(ROOT / "product" / "v1.00" / "app"))
import update_manager  # noqa: E402

FAKE_SOURCE = '''# -*- coding: utf-8 -*-
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BUILD_ID = {build_id!r}
FAIL = {fail!r}
if FAIL:
    raise SystemExit(23)
version = json.loads((Path(sys.executable).parent / "VERSION.json").read_text(encoding="utf-8-sig"))["release"]
port = int(os.environ["PF_FAKE_PORT"])
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/api/health":
            self.send_response(404); self.end_headers(); return
        body = json.dumps({{"version": version, "build_id": BUILD_ID}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever(poll_interval=0.2)
'''


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def health(port: int, timeout: float = 15) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as response:
                return json.load(response)
        except Exception as exc:
            last = exc
            time.sleep(0.2)
    raise AssertionError(f"健康接口 {port} 未就绪：{last}")


def stop_pid(pid: int) -> None:
    if not pid or not psutil.pid_exists(pid):
        return
    # 与生产更新器相同：onefile 必须结束整棵本轮应用进程树，不能只停 bootloader。
    subprocess.run([
        str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"),
        "/PID", str(pid), "/T", "/F",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    deadline = time.monotonic() + 5
    while psutil.pid_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if psutil.pid_exists(pid):
        raise AssertionError(f"测试进程树未退出：{pid}")


def build_fake(work: Path, name: str, build_id: str, fail: bool = False) -> Path:
    source_dir = work / "fake-source"
    source_dir.mkdir(parents=True, exist_ok=True)
    source = source_dir / f"{name}.py"
    source.write_text(FAKE_SOURCE.format(build_id=build_id, fail=fail), encoding="utf-8")
    dist = work / "fake-dist" / name
    build = work / "fake-build" / name
    spec = work / "fake-spec"
    for directory in (dist, build, spec):
        directory.mkdir(parents=True, exist_ok=True)
    pyinstaller = ROOT / ".venv" / "Scripts" / "pyinstaller.exe"
    log = (work / "logs" / f"pyinstaller-{name}.txt")
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w", encoding="utf-8") as handle:
        subprocess.run([
            str(pyinstaller), "--noconfirm", "--clean", "--onefile", "--noconsole",
            "--name", name, "--distpath", str(dist), "--workpath", str(build),
            "--specpath", str(spec), str(source),
        ], cwd=ROOT, stdout=handle, stderr=subprocess.STDOUT, check=True, timeout=180)
    exe = dist / f"{name}.exe"
    if not exe.is_file():
        raise AssertionError(f"PyInstaller 未生成 {exe}")
    return exe


def make_case(case: Path, old_exe: Path, new_exe: Path, port: int, spawned: list[int]) -> dict:
    install = case / "installed"
    install.mkdir(parents=True)
    target = install / "PowerFocus.exe"
    shutil.copy2(old_exe, target)
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md", "SBOM.cdx.json"):
        (install / name).write_text(f"old-{name}", encoding="utf-8")
    (install / "VERSION.json").write_text(json.dumps({"release": "v0.1.0"}), encoding="utf-8")

    dist = case / "package-dist"
    dist.mkdir()
    shutil.copy2(new_exe, dist / "电脑算力调度中心.exe")
    (dist / "VERSION.json").write_text(json.dumps({"release": "v0.2.0", "kernel_version": "v0.13"}), encoding="utf-8")
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md", "SBOM.cdx.json"):
        (dist / name).write_text(f"new-{name}", encoding="utf-8")
    (dist / "LICENSES").mkdir()
    (dist / "LICENSES" / "demo.txt").write_text("license", encoding="utf-8")
    package = build_update_package.build(dist)
    with __import__("zipfile").ZipFile(package) as archive:
        manifest = json.loads(archive.read("update-manifest.json"))

    # 走生产 prepare_apply：验证受控下载状态、真实 Windows detached Popen 和任务副本。
    data_root = case / "data"
    controlled_dir = data_root / "updates" / "packages" / "v0.2.0"
    controlled_dir.mkdir(parents=True)
    controlled_package = controlled_dir / package.name
    shutil.copy2(package, controlled_package)
    state_path = data_root / "updates" / "downloaded.json"
    state_path.write_text(json.dumps({
        "schema": 1, "release": "v0.2.0", "package_path": str(controlled_package),
        "package_sha256": sha256(controlled_package), "asset_name": package.name,
        "bytes": controlled_package.stat().st_size,
    }), encoding="utf-8")
    os.environ["POWERFOCUS_DATA_DIR"] = str(data_root)
    os.environ["POWERFOCUS_UPDATER_NO_UI"] = "1"
    os.environ["PF_FAKE_PORT"] = str(port)  # prepare_apply 的子进程也必须继承伪应用端口。
    env = os.environ.copy()
    old_process = subprocess.Popen([str(target)], cwd=install, env=env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    spawned.append(old_process.pid)
    assert health(port)["build_id"] == "old"
    handoff = update_manager.prepare_apply(
        "v0.2.0", current_release="v0.1.0", target_exe=target,
        updater_script=ROOT / "product" / "v1.00" / "app" / "updater.ps1",
        pwsh_exe=shutil.which("pwsh") or "pwsh", app_pid=old_process.pid, port=port,
    )
    updater_pid = int(handoff["updater_pid"])
    spawned.append(updater_pid)
    updater = psutil.Process(updater_pid)
    job_dir = max((data_root / "updates" / "jobs").glob("v0.2.0-*"),
                  key=lambda path: path.stat().st_mtime)
    log_path = job_dir / "updater.log"
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if log_path.is_file() and "等待当前应用退出" in log_path.read_text(encoding="utf-8-sig"):
            break
        if not updater.is_running():
            detail = log_path.read_text(encoding="utf-8-sig") if log_path.is_file() else "无更新日志"
            raise AssertionError(f"生产交接的更新器在等待前退出：{detail}")
        time.sleep(0.2)
    else:
        raise AssertionError("生产交接的更新器未进入等待旧应用退出阶段")
    stop_pid(old_process.pid)
    old_process.wait(10)
    try:
        direct_health = health(port, timeout=20)
    except AssertionError as exc:
        direct_health = {"error": str(exc)}
    code = updater.wait(180)  # 新版 60 秒 + 必要时旧版回滚健康检查 60 秒及文件操作。
    result_path = data_root / "updates" / "last-result.json"
    result = json.loads(result_path.read_text(encoding="utf-8-sig"))
    result["updater_exit_code"] = code
    result["production_handoff"] = True
    result["direct_python_health"] = direct_health
    result["application_sha256"] = manifest["application_sha256"]
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path, required=True)
    args = parser.parse_args()
    work = args.work_dir.resolve()
    if work.exists() and any(work.iterdir()):
        raise SystemExit(f"工作目录必须为空：{work}")
    work.mkdir(parents=True, exist_ok=True)
    spawned: list[int] = []
    try:
        old_exe = build_fake(work, "pf-old", "old")
        new_exe = build_fake(work, "pf-new", "new")
        bad_exe = build_fake(work, "pf-bad", "bad", fail=True)

        success = make_case(work / "success", old_exe, new_exe, 19181, spawned)
        spawned.append(int(success.get("application_pid") or 0))
        assert success["updater_exit_code"] == 0, success
        assert success["success"] is True and success["updated"] is True, success
        success_target = work / "success" / "installed" / "PowerFocus.exe"
        assert sha256(success_target) == sha256(new_exe)
        assert json.loads(success_target.with_name("VERSION.json").read_text())["release"] == "v0.2.0"
        assert health(19181)["build_id"] == "new"
        assert (Path(success["backup_dir"]) / "PowerFocus.exe").is_file()

        rollback = make_case(work / "rollback", old_exe, bad_exe, 19182, spawned)
        spawned.append(int(rollback.get("rollback_application_pid") or 0))
        assert rollback["updater_exit_code"] == 1, rollback
        assert rollback["success"] is False and rollback["rolled_back"] is True, rollback
        assert rollback["rollback_healthy"] is True, rollback
        rollback_target = work / "rollback" / "installed" / "PowerFocus.exe"
        assert sha256(rollback_target) == sha256(old_exe)
        assert json.loads(rollback_target.with_name("VERSION.json").read_text())["release"] == "v0.1.0"
        assert health(19182)["build_id"] == "old"

        summary = {
            "success": True,
            "normal_update": success,
            "failed_update_rollback": rollback,
            "normal_health": health(19181),
            "rollback_health": health(19182),
        }
        (work / "roundtrip-result.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    finally:
        for pid in spawned:
            try:
                stop_pid(pid)
            except psutil.Error:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
