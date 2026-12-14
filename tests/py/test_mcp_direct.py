# -*- coding: utf-8 -*-
"""直连内核通道测试：不依赖本机是否装了内核，全部用替身。"""
import pytest

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))

from powerfocus_mcp import direct as direct_bus  # noqa: E402
from powerfocus_mcp import server  # noqa: E402


class FakeKernel:
    """DirectKernel 的最小替身：只实现 _api_direct 用到的四个方法。"""

    kernel = Path("v0.13")

    def __init__(self, status=None, scenes=None, procs=None, replies=None):
        self._status = status or {"cpu": 12.5, "ok": True}
        self._scenes = scenes or []
        self._procs = procs or []
        self._replies = replies or (True, "OK: done")
        self.calls = []

    def alive(self):
        return True

    def status(self, timeout=20.0):
        return dict(self._status)

    def scenes(self):
        return list(self._scenes)

    def processes(self, limit=120):
        return list(self._procs)[:limit]

    def call(self, cmd, timeout=30.0):
        self.calls.append((dict(cmd), timeout))
        return self._replies


def make_runtime(fake: FakeKernel) -> server.Runtime:
    pol = server.Policy(root=str(ROOT), port=19999)
    rt = server.Runtime(pol)
    rt._direct = fake          # 直接注入，跳过 discover
    return rt


# ---------------------------------------------------------------- 协议层

def test_parse_receipt_new_format():
    assert direct_bus.parse_receipt("OK: 完成") == (True, "OK: 完成")


def test_parse_receipt_old_timestamp_format():
    ok, text = direct_bus.parse_receipt("2026-12-14 21:00:00\nOK: 已聚焦")
    assert ok is True and text == "OK: 已聚焦"


def test_parse_receipt_error_prefix_is_failure():
    ok, text = direct_bus.parse_receipt("ERROR: 目标进程不存在")
    assert ok is False and text.startswith("ERROR")


def test_parse_receipt_empty_is_success():
    assert direct_bus.parse_receipt("") == (True, "")


def test_parse_receipt_powershell_exception_is_failure():
    # 内核执行内部 throw 时，回执是 PS 异常原文，不是 ERROR: 前缀。
    raw = ('Exception: E:\\PowerFocus\\tools\\model-router.ps1:234\nLine |\n'
           ' 234 |          throw "preset 中不存在模型 \'x\'。"\n'
           '     |          ~~~~~~~~~~~~~~~\n')
    ok, text = direct_bus.parse_receipt(raw)
    assert ok is False and "preset" in text


def test_parse_receipt_exception_after_timestamp_is_failure():
    raw = "2026-12-14 21:39:35\nException: E:\\a.ps1:1\nLine |\n   1 | throw \"x\"\n"
    ok, _ = direct_bus.parse_receipt(raw)
    assert ok is False


# ---------------------------------------------------------------- 通道选择

def test_falls_back_to_direct_when_http_port_refused(monkeypatch):
    fake = FakeKernel()
    rt = make_runtime(fake)

    def boom(*a, **k):
        raise ConnectionRefusedError(10061, "拒绝连接")

    monkeypatch.setattr(rt, "_api_http", boom)
    data = rt.api("GET", "/api/health")
    assert rt.last_channel == "direct"
    assert data["channel"] == "direct"
    assert data["kernel_version"] == "v0.13"


def test_http_error_is_not_swallowed(monkeypatch):
    """非连接类错误必须原样上抛，不能被直连掩盖。"""
    fake = FakeKernel()
    rt = make_runtime(fake)

    def boom(*a, **k):
        raise RuntimeError("令牌读取失败")

    monkeypatch.setattr(rt, "_api_http", boom)
    with pytest.raises(RuntimeError, match="令牌读取失败"):
        rt.api("GET", "/api/health")


# ---------------------------------------------------------------- 能力映射

def test_health_reports_direct_channel():
    fake = FakeKernel()
    rt = make_runtime(fake)
    out = rt._api_direct("GET", "/api/health", None, None, 5)
    assert out["app"] == "ok" and out["channel"] == "direct" and out["ready"] is True


def test_snapshot_passes_kernel_status_through():
    fake = FakeKernel(status={"cpu": 42.0, "mem_percent": 51.0})
    rt = make_runtime(fake)
    out = rt._api_direct("GET", "/api/snapshot", None, None, 5)
    assert out["cpu"] == 42.0 and out["mem_percent"] == 51.0


def test_scenes_returns_list():
    fake = FakeKernel(scenes=[{"name": "gaming", "desc": "游戏模式"}])
    rt = make_runtime(fake)
    out = rt._api_direct("GET", "/api/scenes", None, None, 5)
    assert out["scenes"][0]["name"] == "gaming"


def test_processes_filter_by_query():
    fake = FakeKernel(procs=[{"name": "chrome", "pid": 11, "mem_mb": 900.0},
                             {"name": "notepad", "pid": 22, "mem_mb": 10.0}])
    rt = make_runtime(fake)
    out = rt._api_direct("GET", "/api/processes", None, {"q": "chrom"}, 5)
    assert out["count"] == 1 and out["items"][0]["name"] == "chrome"


def test_processes_filter_by_pid():
    fake = FakeKernel(procs=[{"name": "chrome", "pid": 11, "mem_mb": 900.0},
                             {"name": "notepad", "pid": 22, "mem_mb": 10.0}])
    rt = make_runtime(fake)
    out = rt._api_direct("GET", "/api/processes", None, {"q": "22"}, 5)
    assert out["count"] == 1 and out["items"][0]["pid"] == 22


def test_command_forwards_action_and_strips_internal_timeout():
    fake = FakeKernel(replies=(True, "OK: 已聚焦"))
    rt = make_runtime(fake)
    out = rt._api_direct("POST", "/api/command",
                         {"action": "focus", "process_name": "game", "_timeout": 7}, None, 30)
    assert out["ok"] is True and out["channel"] == "direct"
    cmd, tmo = fake.calls[0]
    assert cmd["action"] == "focus" and "_timeout" not in cmd
    assert tmo == 7.0


def test_unmappable_path_refuses_instead_of_faking_success():
    fake = FakeKernel()
    rt = make_runtime(fake)
    with pytest.raises(RuntimeError, match="只有桌面应用在运行时才可用"):
        rt._api_direct("GET", "/api/models", None, None, 5)


def test_no_kernel_and_no_app_gives_actionable_error(monkeypatch):
    pol = server.Policy(root="Z:\\definitely-not-here")
    rt = server.Runtime(pol)
    rt._direct = False
    with pytest.raises(RuntimeError, match="POWERFOCUS_ROOT"):
        rt._api_direct("GET", "/api/health", None, None, 5)