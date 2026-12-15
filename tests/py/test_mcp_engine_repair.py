# -*- coding: utf-8 -*-
"""pf_model_ensure 的"引擎自愈"验收。

背景：训练侧会把 llama-server.exe 改名成 *.disabled_by_train_<日期> 给训练让路。
产品要能自己判断"这条禁用是残留还是仍然必要"：
  · 没有训练在跑 → 自动改回本名再继续
  · 训练在跑     → 老实等着，不跟训练抢显存
"""
import json
import importlib.util as ilu
import sys
from pathlib import Path

_MOD = Path(__file__).resolve().parents[2] / "mcp" / "powerfocus_mcp" / "server.py"
_spec = ilu.spec_from_file_location("pf_mcp_server_for_repair_tests", _MOD)
S = ilu.module_from_spec(_spec)
sys.modules[_spec.name] = S
_spec.loader.exec_module(S)


class FakeRT:
    def __init__(self):
        self.calls = []

    def command_direct(self, payload, timeout=60):
        self.calls.append(dict(payload))
        return {"ok": True}


def _mkroot(tmp_path, disabled=True):
    root = tmp_path
    (root / "config").mkdir(parents=True)
    bindir = root / "bin"
    bindir.mkdir()
    exe = bindir / "llama-server.exe"
    if disabled:
        (bindir / "llama-server.exe.disabled_by_train_20261216").write_bytes(b"x")
    else:
        exe.write_bytes(b"x")
    (root / "config" / "inference.local.json").write_text(
        json.dumps({"llama_cpp": {"server_exe": str(exe)}}), encoding="utf-8")
    return root


def _run(root, payload, tmp_path, monkeypatch, training_active):
    monkeypatch.setattr(S, "_probe_model_servers", lambda r, timeout=2.5: [])
    monkeypatch.setattr(S, "_training_active", lambda: {"active": training_active})
    monkeypatch.setattr(S, "_vram_free_mb", lambda: 99999)
    monkeypatch.setattr(S, "_vram_need_mb", lambda r, m: (1000, "x.gguf"))
    monkeypatch.setattr(S, "_warm_model", lambda *a, **k: {"resident": True})
    # resolve_root 认的是真实安装根，不认传进去的路径；不钉住就会改到真引擎
    monkeypatch.setattr(S.direct_bus, "resolve_root",
                        lambda p=None: Path(root))
    rt = FakeRT()
    from types import SimpleNamespace
    rt.policy = SimpleNamespace(root=str(root))
    return S._execute_model_ensure(1, payload, rt), rt


def test_自愈_无训练时自动改回并继续(tmp_path, monkeypatch):
    root = _mkroot(tmp_path, disabled=True)
    res, rt = _run(root, {}, tmp_path, monkeypatch, training_active=False)
    assert res["repair"]["ok"] is True
    assert (root / "bin" / "llama-server.exe").exists()
    assert rt.calls and rt.calls[0]["action"] == "start_router"


def test_训练在跑时拒绝改回(tmp_path, monkeypatch):
    root = _mkroot(tmp_path, disabled=True)
    res, rt = _run(root, {}, tmp_path, monkeypatch, training_active=True)
    assert res["ok"] is False
    assert res["repair"]["skipped"] is True
    assert rt.calls == []
    assert not (root / "bin" / "llama-server.exe").exists()


def test_显式_repair_engine_true_强制修(tmp_path, monkeypatch):
    root = _mkroot(tmp_path, disabled=True)
    res, _ = _run(root, {"repair_engine": True}, tmp_path, monkeypatch,
                  training_active=True)
    assert res["repair"]["ok"] is True
    assert (root / "bin" / "llama-server.exe").exists()


def test_显式_repair_engine_false_不动(tmp_path, monkeypatch):
    root = _mkroot(tmp_path, disabled=True)
    res, _ = _run(root, {"repair_engine": False}, tmp_path, monkeypatch,
                  training_active=False)
    assert res["ok"] is False
    assert not (root / "bin" / "llama-server.exe").exists()


def test_引擎本来就在就不改名(tmp_path, monkeypatch):
    root = _mkroot(tmp_path, disabled=False)
    res, _ = _run(root, {}, tmp_path, monkeypatch, training_active=False)
    assert "repair" not in res
    assert res["ok"] is True