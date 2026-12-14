# -*- coding: utf-8 -*-
"""训练接管逻辑测试：全部用替身调用，不碰真实进程。"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))

from powerfocus_mcp import train  # noqa: E402


class Recorder:
    """记录下发的每条动作，可指定某几条失败。"""

    def __init__(self, fail=()):
        self.calls = []
        self.fail = set(fail)

    def __call__(self, action, **kw):
        self.calls.append((action, kw))
        return (action not in self.fail, "OK: %s" % action if action not in self.fail else "ERROR: %s 失败" % action)

    def actions(self):
        return [a for a, _ in self.calls]


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    yield tmp_path


# ---------------------------------------------------------------- 计划与档位

def test_profiles_expose_expected_levels():
    assert set(train.PROFILES) == {"max", "balanced", "eco"}
    assert train.PROFILES["max"]["priority"] == "High"
    assert train.PROFILES["eco"]["guard"] is False


def test_plan_marks_unauthorized_without_godmode():
    steps = dict(train.plan(1234, "trainer", "max", ""))
    assert "未授权" in steps["聚焦 GodMode"]
    assert "不排除" in steps["内存修剪"]


def test_plan_marks_authorized_for_godmode():
    steps = dict(train.plan(1234, "trainer", "max", "high"))
    assert "已授权" in steps["聚焦 GodMode"]
    assert steps["进程优先级"] == "High"


# ---------------------------------------------------------------- 生效

def test_apply_runs_full_sequence_when_authorized():
    rec = Recorder()
    train.apply(rec, 4321, "python", "max", "high")
    assert rec.actions() == [
        "mem_guard",        # 先探状态
        "focus", "set_priority", "set_io_priority", "trim_memory", "mem_guard", "set_net_qos",
    ]
    saved = train.load_state(4321)
    assert saved["priority"] == "Normal" and saved["focused"] is True


def test_apply_skips_focus_when_unauthorized():
    rec = Recorder()
    train.apply(rec, 4321, "mytool", "max", "")
    assert "focus" not in rec.actions()
    assert "set_priority" in rec.actions()


def test_apply_remembers_preexisting_guard():
    rec = Recorder()

    def with_guard(action, **kw):
        rec.calls.append((action, kw))
        if action == "mem_guard" and kw.get("op") == "status":
            return True, "OK: MemGuard 守护中（PID 999）"
        return True, "OK"

    train.apply(with_guard, 77, "python", "max", "high")
    assert train.load_state(77)["guard_preexisting"] is True


def test_apply_eco_does_not_touch_guard():
    rec = Recorder()
    train.apply(rec, 88, "python", "eco", "high")
    guard_ops = [kw.get("op") for a, kw in rec.calls if a == "mem_guard"]
    assert "start" not in guard_ops


# ---------------------------------------------------------------- 还原

def test_release_restores_and_clears_state():
    rec = Recorder()
    train.apply(rec, 4321, "python", "max", "high")
    after = Recorder()
    r = train.release(after, 4321)
    assert r["ok"] is True
    assert r["priority"] == "Normal" and r["io_priority"] == "Normal"
    assert "unfocus" in after.actions()
    assert train.load_state(4321) is None


def test_release_keeps_preexisting_guard_running():
    def with_guard(action, **kw):
        if action == "mem_guard" and kw.get("op") == "status":
            return True, "OK: MemGuard 守护中（PID 999）"
        return True, "OK"

    train.apply(with_guard, 77, "python", "max", "high")
    rec = Recorder()
    r = train.release(rec, 77)
    assert "原本就在运行" in r["guard_note"]
    assert "mem_guard" not in rec.actions()


def test_release_without_record_is_refused():
    r = train.release(Recorder(), 5555)
    assert r["ok"] is False and r["code"] == "NO_RECORD"


def test_release_stops_guard_it_started():
    rec = Recorder()
    train.apply(rec, 99, "python", "max", "high")
    after = Recorder()
    train.release(after, 99)
    assert any(a == "mem_guard" and kw.get("op") == "stop" for a, kw in after.calls)


# ---------------------------------------------------------------- 状态

def test_status_lists_and_filters():
    rec = Recorder()
    train.apply(rec, 11, "a", "max", "high")
    train.apply(rec, 22, "b", "eco", "high")
    assert len(train.status()) == 2
    assert train.status(22)[0]["pid"] == 22


def test_proc_name_lookup():
    procs = [{"pid": 1, "name": "python"}, {"pid": 2, "name": "node"}]
    assert train.proc_name(procs, 2) == "node"
    assert train.proc_name(procs, 9) == ""


def test_authorized_level_reads_registry(tmp_path):
    (tmp_path / "authorized_apps.json").write_text(
        '{"apps":[{"name":"python","level":"high"}]}', encoding="utf-8")
    assert train.authorized_level(tmp_path, "python") == "high"
    assert train.authorized_level(tmp_path, "python.exe") == "high"
    assert train.authorized_level(tmp_path, "unknown") == ""