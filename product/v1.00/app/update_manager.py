# -*- coding: utf-8 -*-
"""GitHub Release 自动更新：发现、下载、校验与外部更新进程交接。

安全边界：
- 浏览器只提交 vX.Y.Z 版本号；下载 URL、资产名和 SHA256 全部由服务端从
  GitHub 官方 API 重新取得，不接受调用方传入任意地址或哈希。
- 自动更新包必须同时通过 GitHub 资产 digest、包内清单和 EXE SHA256 校验。
- 替换运行中的 EXE 由独立 PowerShell 进程完成；本模块不直接覆盖应用。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

import httpx

import app_paths
import version

SCHEMA = 1
MAX_PACKAGE_BYTES = 512 * 1024 * 1024
REQUIRED_SIDECARS = ("VERSION.json", "LICENSE", "THIRD_PARTY_NOTICES.md", "SBOM.cdx.json")
_RELEASE_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class UpdateError(Exception):
    """可向本机 UI 展示的更新失败；不携带本机路径或响应正文。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def release_key(value: str) -> tuple[int, int, int] | None:
    match = _RELEASE_RE.fullmatch(str(value or "").strip())
    return tuple(int(x) for x in match.groups()) if match else None


def asset_name(release: str) -> str:
    if release_key(release) is None:
        raise UpdateError("版本号必须是 vX.Y.Z")
    return f"PowerFocus-{release}-win-x64.zip"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, data: dict) -> None:
    app_paths.ensure(path.parent)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def _github_url(release: str | None) -> str:
    base = f"https://api.github.com/repos/{version.REPO_OWNER}/{version.REPO_NAME}/releases"
    if release is None:
        return base + "/latest"
    if release_key(release) is None:
        raise UpdateError("版本号必须是 vX.Y.Z")
    return base + "/tags/" + release


async def fetch_release(release: str | None = None) -> dict:
    """从固定仓库读取 Release；响应正文不进入错误消息或日志。"""
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0),
            follow_redirects=True,
        ) as client:
            response = await client.get(
                _github_url(release),
                headers={"Accept": "application/vnd.github+json", "User-Agent": "PowerFocus"},
            )
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError(f"Release 查询失败：{type(exc).__name__}", 502) from exc
    if response.status_code == 404:
        raise UpdateError("找不到指定 Release", 404)
    if response.status_code != 200:
        raise UpdateError(f"GitHub 返回 HTTP {response.status_code}", 502)
    try:
        data = response.json()
    except Exception as exc:
        raise UpdateError("GitHub Release 响应不是有效 JSON", 502) from exc
    if not isinstance(data, dict):
        raise UpdateError("GitHub Release 响应结构无效", 502)
    return data


def _select_asset(data: dict, release: str) -> dict:
    if str(data.get("tag_name") or "") != release:
        raise UpdateError("Release tag 与请求版本不一致", 502)
    expected = asset_name(release)
    matches = [a for a in (data.get("assets") or []) if isinstance(a, dict) and a.get("name") == expected]
    if len(matches) != 1:
        raise UpdateError(f"Release 缺少唯一自动更新包 {expected}", 409)
    asset = matches[0]
    digest = str(asset.get("digest") or "")
    if not digest.startswith("sha256:") or not _SHA256_RE.fullmatch(digest[7:].lower()):
        raise UpdateError("自动更新包缺少 GitHub 官方 SHA256 摘要，拒绝下载", 409)
    try:
        size = int(asset.get("size"))
    except (TypeError, ValueError) as exc:
        raise UpdateError("自动更新包大小无效", 502) from exc
    if size <= 0 or size > MAX_PACKAGE_BYTES:
        raise UpdateError("自动更新包大小超出允许范围", 409)
    url = str(asset.get("browser_download_url") or "")
    expected_url = (
        f"https://github.com/{version.REPO_OWNER}/{version.REPO_NAME}/releases/download/"
        f"{release}/{expected}"
    )
    if url != expected_url:
        raise UpdateError("自动更新包下载地址不属于项目 Release", 502)
    return {
        "name": expected,
        "url": url,
        "sha256": digest[7:].lower(),
        "size": size,
    }


def validate_package(path: Path, release: str) -> dict:
    """验证 ZIP 路径、清单、版本附件和内部 EXE；拒绝 Zip Slip 与重复条目。"""
    required = {"update-manifest.json", "PowerFocus.exe", *REQUIRED_SIDECARS}
    try:
        with zipfile.ZipFile(path) as archive:
            names = [info.filename for info in archive.infolist() if not info.is_dir()]
            if len(names) != len(set(names)):
                raise UpdateError("更新包含重复文件", 409)
            for name in names:
                parts = name.split("/")
                if name.startswith(("/", "\\")) or "\\" in name or ".." in parts or not all(parts):
                    raise UpdateError("更新包含不安全路径", 409)
                if name not in required and not name.startswith("LICENSES/"):
                    raise UpdateError(f"更新包含未允许文件：{name}", 409)
            missing = sorted(required - set(names))
            if missing:
                raise UpdateError("更新包缺少必需文件：" + ", ".join(missing), 409)
            manifest = json.loads(archive.read("update-manifest.json").decode("utf-8-sig"))
            version_data = json.loads(archive.read("VERSION.json").decode("utf-8-sig"))
            if manifest.get("schema") != SCHEMA or manifest.get("release") != release:
                raise UpdateError("更新包清单版本不匹配", 409)
            if manifest.get("application") != "PowerFocus.exe":
                raise UpdateError("更新包应用入口无效", 409)
            expected_exe = str(manifest.get("application_sha256") or "").lower()
            if not _SHA256_RE.fullmatch(expected_exe):
                raise UpdateError("更新包缺少应用 SHA256", 409)
            actual_exe = hashlib.sha256(archive.read("PowerFocus.exe")).hexdigest()
            if actual_exe != expected_exe:
                raise UpdateError("更新包内应用 SHA256 不匹配", 409)
            if version_data.get("release") != release:
                raise UpdateError("更新包 VERSION.json 与 Release 不一致", 409)
            return manifest
    except UpdateError:
        raise
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        raise UpdateError("自动更新包结构无效", 409) from exc


async def check_latest(current: str, frozen: bool) -> dict:
    try:
        data = await fetch_release()
    except UpdateError as exc:
        if exc.status_code == 404:
            return {"checked": True, "update_available": False, "current": current,
                    "note": "仓库暂无正式 Release"}
        return {"checked": False, "current": current, "reason": str(exc)}
    latest = str(data.get("tag_name") or "").strip()
    latest_key = release_key(latest)
    current_key = release_key(current)
    if latest_key is None:
        return {"checked": False, "current": current, "reason": "最新 Release tag 不是 vX.Y.Z"}
    available = current_key is not None and latest_key > current_key
    result = {
        "checked": True,
        "update_available": available,
        "current": current,
        "latest": latest,
        "published_at": data.get("published_at") or "",
        "url": data.get("html_url") or version.releases_url(),
        "installable": False,
        "asset_name": asset_name(latest),
    }
    if not available:
        return result
    try:
        asset = _select_asset(data, latest)
    except UpdateError as exc:
        result["install_reason"] = str(exc)
        return result
    result.update({
        "installable": bool(frozen),
        "download_size": asset["size"],
        "install_reason": "" if frozen else "源码运行仅提供更新提醒，请用 Git 更新源码",
    })
    return result


def _updates_dir() -> Path:
    return app_paths.ensure(app_paths.data_root() / "updates")


def _state_path() -> Path:
    return _updates_dir() / "downloaded.json"


def update_status() -> dict:
    result_path = _updates_dir() / "last-result.json"
    if not result_path.is_file():
        return {"available": False}
    try:
        data = json.loads(result_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {"available": False, "reason": "上次更新结果无法读取"}
    return {"available": True, "result": data}


async def download_release(release: str) -> dict:
    """下载到临时文件，完整校验后才原子进入 packages 并登记可安装状态。"""
    data = await fetch_release(release)
    asset = _select_asset(data, release)
    packages = app_paths.ensure(_updates_dir() / "packages" / release)
    final_path = packages / asset["name"]
    temp_path = packages / (asset["name"] + f".{uuid.uuid4().hex}.tmp")

    if final_path.is_file() and final_path.stat().st_size == asset["size"]:
        if sha256_file(final_path) == asset["sha256"]:
            validate_package(final_path, release)
            _atomic_json(_state_path(), {
                "schema": SCHEMA, "release": release, "package_path": str(final_path),
                "package_sha256": asset["sha256"], "asset_name": asset["name"], "bytes": asset["size"],
            })
            return {"downloaded": True, "cached": True, "release": release,
                    "bytes": asset["size"], "sha256": asset["sha256"]}

    try:
        digest = hashlib.sha256()
        received = 0
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=45.0, write=10.0, pool=5.0),
            follow_redirects=True,
        ) as client:
            async with client.stream("GET", asset["url"], headers={"User-Agent": "PowerFocus"}) as response:
                if response.status_code != 200:
                    raise UpdateError(f"更新包下载返回 HTTP {response.status_code}", 502)
                with temp_path.open("xb") as handle:
                    async for chunk in response.aiter_bytes(1024 * 256):
                        received += len(chunk)
                        if received > asset["size"] or received > MAX_PACKAGE_BYTES:
                            raise UpdateError("更新包实际大小超过 Release 声明", 502)
                        digest.update(chunk)
                        handle.write(chunk)
        if received != asset["size"]:
            raise UpdateError("更新包下载不完整", 502)
        if digest.hexdigest() != asset["sha256"]:
            raise UpdateError("更新包 SHA256 校验失败", 502)
        validate_package(temp_path, release)
        os.replace(temp_path, final_path)
        _atomic_json(_state_path(), {
            "schema": SCHEMA, "release": release, "package_path": str(final_path),
            "package_sha256": asset["sha256"], "asset_name": asset["name"], "bytes": asset["size"],
        })
        return {"downloaded": True, "cached": False, "release": release,
                "bytes": received, "sha256": asset["sha256"]}
    except UpdateError:
        temp_path.unlink(missing_ok=True)
        raise
    except Exception as exc:
        temp_path.unlink(missing_ok=True)
        raise UpdateError(f"更新包下载失败：{type(exc).__name__}", 502) from exc


def application_root_pid() -> int:
    """onefile 更新必须等待 bootloader 根进程退出，而不只等待 Python 子进程。"""
    pid = os.getpid()
    if not getattr(sys, "frozen", False):
        return pid
    try:
        import psutil
    except ImportError:
        return pid
    try:
        parent = psutil.Process(pid).parent()
        if parent and Path(parent.exe()).resolve() == Path(sys.executable).resolve():
            return int(parent.pid)
    except (OSError, psutil.Error):
        pass
    return pid


def prepare_apply(
    release: str,
    *,
    current_release: str,
    target_exe: Path,
    updater_script: Path,
    pwsh_exe: str,
    app_pid: int,
    port: int,
) -> dict:
    """复验已下载包，写出独立更新任务并启动外部进程；返回仅代表交接成功。"""
    new_key, old_key = release_key(release), release_key(current_release)
    if new_key is None or old_key is None or new_key <= old_key:
        raise UpdateError("只允许安装高于当前版本的正式 Release", 409)
    if not target_exe.is_file() or not updater_script.is_file():
        raise UpdateError("当前应用或更新程序文件缺失", 409)
    if not 1 <= int(port) <= 65535:
        raise UpdateError("健康检查端口无效", 400)

    state_file = _state_path()
    try:
        state = json.loads(state_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise UpdateError("尚未完成更新包下载与校验", 409) from exc
    if state.get("schema") != SCHEMA or state.get("release") != release:
        raise UpdateError("已下载更新包与请求版本不一致", 409)
    package = Path(str(state.get("package_path") or "")).resolve()
    packages_root = (_updates_dir() / "packages" / release).resolve()
    if not package.is_relative_to(packages_root) or package.name != asset_name(release) or not package.is_file():
        raise UpdateError("更新包路径不在受控目录内", 409)
    expected_package = str(state.get("package_sha256") or "").lower()
    if not _SHA256_RE.fullmatch(expected_package) or sha256_file(package) != expected_package:
        raise UpdateError("安装前复验发现更新包 SHA256 已变化", 409)
    manifest = validate_package(package, release)

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    job_dir = app_paths.ensure(_updates_dir() / "jobs" / f"{release}-{stamp}-{uuid.uuid4().hex[:8]}")
    backup_dir = _updates_dir() / "backups" / f"{current_release}-to-{release}-{stamp}"
    script_copy = job_dir / "updater.ps1"
    shutil.copy2(updater_script, script_copy)
    job_path = job_dir / "update-job.json"
    result_path = _updates_dir() / "last-result.json"
    job = {
        "schema": SCHEMA,
        "release": release,
        "current_release": current_release,
        "target_exe": str(target_exe.resolve()),
        "package_path": str(package),
        "package_sha256": expected_package,
        "application_sha256": manifest["application_sha256"],
        "backup_dir": str(backup_dir),
        "result_path": str(result_path),
        "log_path": str(job_dir / "updater.log"),
        "app_pid": int(app_pid),
        "health_port": int(port),
    }
    _atomic_json(job_path, job)
    flags = 0
    if os.name == "nt":
        # 不用 DETACHED_PROCESS：它会剥离 PowerShell 控制台宿主，可能使 pwsh
        # 在解析 -File 前退出（本机 WorkBuddy 更新脚本亦记录过同一现象）。
        # NO_WINDOW 隐藏窗口，NEW_PROCESS_GROUP 与父进程退出解耦；更新脚本自身需要 WinForms。
        flags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    try:
        process = subprocess.Popen(
            [pwsh_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_copy),
             "-JobPath", str(job_path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, creationflags=flags,
        )
    except OSError as exc:
        raise UpdateError(f"独立更新程序启动失败：{type(exc).__name__}", 500) from exc
    return {"accepted": True, "release": release, "updater_pid": process.pid,
            "note": "更新程序已接管；应用即将退出并在更新后自动重启"}
