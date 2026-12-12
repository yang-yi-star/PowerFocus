# -*- coding: utf-8 -*-
"""模型加速 HTTP → 内核命令契约回归。"""
import sys
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "product" / "v1.00" / "app"))

import server  # noqa: E402


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("POWERFOCUS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(server, "_HTTP_TOKEN_FILE", tmp_path / "http.token")
    monkeypatch.setattr(server, "TOKEN_FILE", tmp_path / ".auth_token")
    client = TestClient(server.app, base_url="http://127.0.0.1")
    client.headers.update({"X-PF-Token": server._token()})
    return client


def test_boost_dry_run_forwards_false(tmp_path, monkeypatch):
    calls = []

    async def fake_bus_call(cmd, timeout=0):
        calls.append(cmd)
        return True, "dry-run"

    monkeypatch.setattr(server, "bus_call", fake_bus_call)
    response = _client(tmp_path, monkeypatch).post("/api/boost", json={"mode": "dry_run"})

    assert response.status_code == 200
    assert calls == [{"action": "boost_model", "mode": "dry_run", "apply": False}]


def test_boost_apply_forwards_true_and_model(tmp_path, monkeypatch):
    calls = []

    async def fake_bus_call(cmd, timeout=0):
        calls.append(cmd)
        return True, "applied"

    monkeypatch.setattr(server, "bus_call", fake_bus_call)
    response = _client(tmp_path, monkeypatch).post(
        "/api/boost", json={"mode": "apply", "model": "Qwen3-14B"}
    )

    assert response.status_code == 200
    assert calls == [{
        "action": "boost_model", "mode": "apply", "apply": True, "model": "Qwen3-14B"
    }]


def test_boost_rejects_unknown_mode_without_bus_call(tmp_path, monkeypatch):
    calls = []

    async def fake_bus_call(cmd, timeout=0):
        calls.append(cmd)
        return True, "unexpected"

    monkeypatch.setattr(server, "bus_call", fake_bus_call)
    response = _client(tmp_path, monkeypatch).post("/api/boost", json={"mode": "applyx"})

    assert response.status_code == 400
    assert calls == []
