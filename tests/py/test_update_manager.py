# -*- coding: utf-8 -*-
"""PowerFocus 自动更新：版本、资产信任、下载校验与安装交接回归。"""
import asyncio
import hashlib
import json
import sys
import zipfile
from pathlib import Path

import psutil
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "product" / "v1.00" / "app"))

import server  # noqa: E402
import update_manager  # noqa: E402
from tools import build_update_package  # noqa: E402


def _make_package(path: Path, release: str = "v9.9.9", payload: bytes = b"new-app") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": 1,
        "release": release,
        "application": "PowerFocus.exe",
        "application_sha256": hashlib.sha256(payload).hexdigest(),
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("PowerFocus.exe", payload)
        archive.writestr("VERSION.json", json.dumps({"release": release}))
        archive.writestr("LICENSE", "Apache-2.0")
        archive.writestr("THIRD_PARTY_NOTICES.md", "notices")
        archive.writestr("SBOM.cdx.json", json.dumps({"bomFormat": "CycloneDX"}))
        archive.writestr("LICENSES/demo.txt", "license")
        archive.writestr("update-manifest.json", json.dumps(manifest))
    return path


def _release_data(package: Path, release: str = "v9.9.9") -> dict:
    name = update_manager.asset_name(release)
    return {
        "tag_name": release,
        "html_url": f"https://github.com/yang-yi-star/PowerFocus/releases/tag/{release}",
        "published_at": "2026-12-12T00:00:00Z",
        "assets": [{
            "name": name,
            "size": package.stat().st_size,
            "digest": "sha256:" + hashlib.sha256(package.read_bytes()).hexdigest(),
            "browser_download_url": (
                f"https://github.com/yang-yi-star/PowerFocus/releases/download/{release}/{name}"
            ),
        }],
    }


class _StreamResponse:
    status_code = 200

    def __init__(self, data: bytes):
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aiter_bytes(self, _size):
        midpoint = max(1, len(self.data) // 2)
        yield self.data[:midpoint]
        yield self.data[midpoint:]


class _StreamClient:
    data = b""

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def stream(self, _method, _url, headers=None):
        return _StreamResponse(type(self).data)


def _mock_download(monkeypatch, tmp_path: Path, package: Path, streamed: bytes | None = None):
    monkeypatch.setenv("POWERFOCUS_DATA_DIR", str(tmp_path / "data"))
    release = str(json.loads(zipfile.ZipFile(package).read("VERSION.json"))["release"])

    async def fake_fetch(value=None):
        assert value == release
        return _release_data(package, release)

    monkeypatch.setattr(update_manager, "fetch_release", fake_fetch)
    _StreamClient.data = package.read_bytes() if streamed is None else streamed
    monkeypatch.setattr(update_manager.httpx, "AsyncClient", _StreamClient)
    return release


def test_version_comparison_does_not_offer_downgrade(tmp_path, monkeypatch):
    async def fake_fetch():
        return _release_data(_make_package(tmp_path / "old.zip", "v0.12.0"), "v0.12.0")

    monkeypatch.setattr(update_manager, "fetch_release", fake_fetch)
    result = asyncio.run(update_manager.check_latest("v0.13.0", True))
    assert result["checked"] is True
    assert result["update_available"] is False
    assert result["installable"] is False


def test_latest_release_exposes_installable_asset(tmp_path, monkeypatch):
    package = _make_package(tmp_path / "new.zip")

    async def fake_fetch():
        return _release_data(package)

    monkeypatch.setattr(update_manager, "fetch_release", fake_fetch)
    result = asyncio.run(update_manager.check_latest("v0.13.0", True))
    assert result["update_available"] is True
    assert result["installable"] is True
    assert result["asset_name"] == "PowerFocus-v9.9.9-win-x64.zip"
    assert result["download_size"] == package.stat().st_size


def test_asset_without_github_digest_is_not_installable(tmp_path, monkeypatch):
    package = _make_package(tmp_path / "new.zip")

    async def fake_fetch():
        data = _release_data(package)
        data["assets"][0]["digest"] = None
        return data

    monkeypatch.setattr(update_manager, "fetch_release", fake_fetch)
    result = asyncio.run(update_manager.check_latest("v0.13.0", True))
    assert result["update_available"] is True
    assert result["installable"] is False
    assert "SHA256" in result["install_reason"]


def test_package_rejects_zip_slip(tmp_path):
    package = _make_package(tmp_path / "bad.zip")
    with zipfile.ZipFile(package, "a") as archive:
        archive.writestr("../escape", "bad")
    with pytest.raises(update_manager.UpdateError, match="不安全路径"):
        update_manager.validate_package(package, "v9.9.9")


def test_download_verifies_hash_and_persists_state(tmp_path, monkeypatch):
    package = _make_package(tmp_path / "source.zip")
    release = _mock_download(monkeypatch, tmp_path, package)
    result = asyncio.run(update_manager.download_release(release))
    assert result["downloaded"] is True
    assert result["cached"] is False
    state = json.loads((tmp_path / "data" / "updates" / "downloaded.json").read_text(encoding="utf-8"))
    assert state["release"] == release
    stored = Path(state["package_path"])
    assert stored.is_file()
    assert update_manager.sha256_file(stored) == result["sha256"]
    cached = asyncio.run(update_manager.download_release(release))
    assert cached["cached"] is True


def test_corrupt_download_is_rejected_without_install_state(tmp_path, monkeypatch):
    package = _make_package(tmp_path / "source.zip")
    corrupted = bytearray(package.read_bytes())
    corrupted[0] ^= 1  # 长度不变，只能由 SHA256 而非大小检查发现。
    release = _mock_download(monkeypatch, tmp_path, package, streamed=bytes(corrupted))
    with pytest.raises(update_manager.UpdateError, match="SHA256"):
        asyncio.run(update_manager.download_release(release))
    assert not (tmp_path / "data" / "updates" / "downloaded.json").exists()
    assert not list((tmp_path / "data" / "updates").rglob("*.tmp"))


def _client(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_HTTP_TOKEN_FILE", tmp_path / "http.token")
    monkeypatch.setattr(server, "TOKEN_FILE", tmp_path / ".auth_token")
    client = TestClient(server.app, base_url="http://127.0.0.1:18080")
    client.headers.update({"X-PF-Token": server._token()})
    return client


def test_apply_endpoint_creates_external_job_and_schedules_exit(tmp_path, monkeypatch):
    package = _make_package(tmp_path / "source.zip")
    release = _mock_download(monkeypatch, tmp_path, package)
    asyncio.run(update_manager.download_release(release))
    target = tmp_path / "installed" / "PowerFocus.exe"
    target.parent.mkdir()
    target.write_bytes(b"old-app")
    launched = []
    exited = []

    class Process:
        pid = 4321

    def fake_popen(command, **kwargs):
        launched.append((command, kwargs))
        return Process()

    monkeypatch.setattr(server, "_frozen", lambda: True)
    monkeypatch.setattr(server.sys, "executable", str(target))
    monkeypatch.setattr(server, "_pwsh", lambda: "pwsh-test")
    monkeypatch.setattr(server.version, "release_version", lambda: "v0.13.0")
    client = _client(tmp_path, monkeypatch)  # 先完成隔离令牌与 ACL 初始化，再桩更新进程。
    monkeypatch.setattr(update_manager.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(server, "_schedule_update_exit", lambda: exited.append(True))

    response = client.post(
        "/api/update/apply", json={"release": release, "confirm": True})
    assert response.status_code == 200, response.text
    assert response.json()["accepted"] is True
    assert exited == [True]
    command, kwargs = launched[0]
    assert command[0] == "pwsh-test"
    assert kwargs["close_fds"] is True
    job_path = Path(command[command.index("-JobPath") + 1])
    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert job["target_exe"] == str(target)
    assert job["release"] == release
    assert job["current_release"] == "v0.13.0"
    assert job["health_port"] == 18080
    assert Path(job["package_path"]).is_file()


def test_apply_requires_confirmation_and_frozen_app(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    denied = client.post("/api/update/apply", json={"release": "v9.9.9"})
    assert denied.status_code == 400
    source = client.post("/api/update/apply", json={"release": "v9.9.9", "confirm": True})
    assert source.status_code == 409


def test_application_root_pid_uses_only_matching_onefile_bootloader(tmp_path, monkeypatch):
    own_pid = update_manager.application_root_pid()
    executable = tmp_path / "PowerFocus.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(executable))

    class Parent:
        pid = 4321

        def exe(self):
            return str(executable)

    class Current:
        def parent(self):
            return Parent()

    monkeypatch.setattr(psutil, "Process", lambda pid: Current())
    assert update_manager.application_root_pid() == 4321

    class OtherParent(Parent):
        def exe(self):
            return str(tmp_path / "other.exe")

    class OtherCurrent:
        def parent(self):
            return OtherParent()

    monkeypatch.setattr(psutil, "Process", lambda pid: OtherCurrent())
    assert update_manager.application_root_pid() == own_pid


def test_prepare_apply_rejects_downgrade_before_process_launch(tmp_path, monkeypatch):
    monkeypatch.setenv("POWERFOCUS_DATA_DIR", str(tmp_path / "data"))
    with pytest.raises(update_manager.UpdateError, match="高于当前版本"):
        update_manager.prepare_apply(
            "v0.12.0", current_release="v0.13.0", target_exe=tmp_path / "old.exe",
            updater_script=tmp_path / "updater.ps1", pwsh_exe="pwsh", app_pid=1, port=18080)


def test_update_package_builder_contains_compliance_files(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "电脑算力调度中心.exe").write_bytes(b"application")
    (dist / "VERSION.json").write_text(json.dumps({"release": "v9.9.9"}), encoding="utf-8")
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md", "SBOM.cdx.json"):
        (dist / name).write_text(name, encoding="utf-8")
    (dist / "LICENSES").mkdir()
    (dist / "LICENSES" / "demo.txt").write_text("license", encoding="utf-8")
    output = build_update_package.build(dist)
    build_update_package.verify(output, "v9.9.9")
    with zipfile.ZipFile(output) as archive:
        assert archive.read("PowerFocus.exe") == b"application"
        assert "update-manifest.json" in archive.namelist()
        assert "LICENSES/demo.txt" in archive.namelist()
