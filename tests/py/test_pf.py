# -*- coding: utf-8 -*-
"""pf 命令行测试：不触发真实调度，只验参数、白名单与错误路径。"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import pf  # noqa: E402


class FakeKernel:
    def __init__(self, reply=(True, "OK: 测试回执")):
        self._reply = reply
        self.calls = []

    def call(self, cmd, timeout=30.0):
        self.calls.append((dict(cmd), timeout))
        return self._reply


def test_parser_defaults_to_status():
    p = pf.build_parser()
    args = p.parse_args([])
    assert args.cmd is None
    assert args.port == pf.DEFAULT_PORT
    assert args.json is False


def test_parser_load_accepts_model_and_port():
    p = pf.build_parser()
    args = p.parse_args(["load", "Qwen3-8B", "--port", "8082"])
    assert args.model == "Qwen3-8B" and args.port == 8082


def test_default_port_is_not_8080():
    """8080 常被别的程序占用（本机是 DeepSeek Harness），默认必须错开。"""
    assert pf.DEFAULT_PORT != 8080


def test_whitelist_rejects_unknown_action(monkeypatch, capsys):
    monkeypatch.setattr(pf, "kernel", lambda: FakeKernel())
    with pytest.raises(SystemExit) as ei:
        pf.act({"action": "rm_rf_everything"})
    assert ei.value.code == 2
    assert "不在白名单" in capsys.readouterr().err


def test_whitelist_allows_known_action(monkeypatch, capsys):
    fake = FakeKernel()
    monkeypatch.setattr(pf, "kernel", lambda: fake)
    ok, text = pf.act({"action": "trim_memory"})
    assert ok is True
    assert fake.calls[0][0]["action"] == "trim_memory"
    assert "测试回执" in capsys.readouterr().out


def test_focus_accepts_pid_and_name():
    p = pf.build_parser()
    assert p.parse_args(["focus", "1234"]).target == "1234"
    assert p.parse_args(["focus", "game.exe"]).target == "game.exe"


def test_boost_defaults_to_dry_run():
    p = pf.build_parser()
    args = p.parse_args(["boost", "D:/m.gguf"])
    assert args.apply is False


def test_missing_kernel_exits_with_hint(monkeypatch, capsys):
    monkeypatch.setattr(pf.direct.DirectKernel, "discover", staticmethod(lambda root=None: None))
    with pytest.raises(SystemExit) as ei:
        pf.kernel()
    assert ei.value.code == 2
    assert "POWERFOCUS_ROOT" in capsys.readouterr().err


def test_model_key_reads_file(tmp_path, monkeypatch):
    f = tmp_path / ".model_key"
    f.write_text("abc123", encoding="utf-8")
    monkeypatch.setattr(pf, "MODEL_KEY_FILE", f)
    assert pf.model_key() == "abc123"


def test_model_key_missing_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(pf, "MODEL_KEY_FILE", tmp_path / "nope")
    assert pf.model_key() == ""


# ---------------------------------------------------------------- 训练接管

def test_train_profiles_cover_three_levels():
    assert set(pf.TRAIN_PROFILES) == {"max", "balanced", "eco"}
    assert pf.TRAIN_PROFILES["max"]["priority"] == "High"
    assert pf.TRAIN_PROFILES["eco"]["guard"] is False


def test_train_state_path_uses_pid(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    p = pf.train.state_path(4321)
    assert p.name == "train-4321.json"
    assert "pf-train" in str(p)


def test_train_parser_requires_pid():
    p = pf.build_parser()
    with pytest.raises(SystemExit):
        p.parse_args(["train"])
    args = p.parse_args(["train", "--pid", "99"])
    assert args.pid == 99 and args.apply is False and args.release is False


def test_train_dry_run_writes_nothing(monkeypatch, capsys, tmp_path):
    """预演必须零副作用：不下发任何写动作，也不落状态文件。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    class Fake:
        def __init__(self):
            self.writes = []

        kernel = Path("v0.13")

        def processes(self, limit=400):
            return [{"pid": 4321, "name": "python", "mem_mb": 1.0}]

        def call(self, cmd, timeout=30.0):
            self.writes.append(cmd.get("action"))
            return True, "OK"

    fake = Fake()
    monkeypatch.setattr(pf, "kernel", lambda: fake)
    args = pf.build_parser().parse_args(["train", "--pid", "4321"])
    pf.cmd_train(args)
    out = capsys.readouterr().out
    assert "预演" in out
    assert fake.writes == []                      # 一条动作都没发
    assert not (tmp_path / "PowerFocus" / "pf-train").exists()