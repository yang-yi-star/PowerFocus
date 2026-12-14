# -*- coding: utf-8 -*-
"""`pf rules add/rm/use` 的参数校验与落盘行为。

原则：不碰真实 rules.json，不触发真实内核——用 tmp_path 造内核目录。
重点测「不自洽的组合必须拒绝」，因为写错一条规则会改全机进程优先级。
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

import pf  # noqa: E402


def mk(**kw):
    """造一份 argparse 命名空间，缺省值与 parser 保持一致。"""
    base = dict(
        name="test-rule", process="demo", on_start=False,
        cpu_gt=None, mem_gt=None, for_seconds=None,
        action="demote", mode=None, level=None,
        until_cpu_lt=None, until_seconds=None,
        desc=None, disabled=False, force=False,
        no_reload=True, json=False,
    )
    base.update(kw)
    return type("A", (), base)()


# ---------------------------------------------------------------- 构造规则

def test_on_start_rule_has_no_cpu_condition(capsys):
    r = pf.build_rule_from_args(mk(on_start=True, process="game"))
    assert r["when"]["on_start"] is True
    assert r["when"]["process_name"] == "game"
    assert "cpu_gt_pct" not in r["when"]
    assert "for_seconds" not in r["when"]
    assert r["enabled"] is True
    assert r["then"] == {"action": "demote", "level": "below_normal"}


def test_on_start_ignores_cpu_flag_with_notice(capsys):
    r = pf.build_rule_from_args(mk(on_start=True, cpu_gt=50))
    assert "cpu_gt_pct" not in r["when"]
    assert "已忽略" in capsys.readouterr().out


def test_cpu_rule_defaults_for_seconds_to_3():
    r = pf.build_rule_from_args(mk(cpu_gt=10))
    assert r["when"]["cpu_gt_pct"] == 10
    assert r["when"]["for_seconds"] == 3


def test_cpu_rule_reports_core_equivalence(capsys):
    pf.build_rule_from_args(mk(cpu_gt=3))
    out = capsys.readouterr().out
    assert "核" in out and "3.0%" in out


def test_focus_rule_keeps_mode():
    r = pf.build_rule_from_args(mk(on_start=True, action="focus", mode="godmode"))
    assert r["then"] == {"action": "focus", "mode": "godmode"}


def test_until_is_written_when_given():
    r = pf.build_rule_from_args(mk(cpu_gt=5, until_cpu_lt=1))
    assert r["until"] == {"cpu_lt_pct": 1, "for_seconds": 15}


def test_disabled_flag():
    r = pf.build_rule_from_args(mk(on_start=True, disabled=True))
    assert r["enabled"] is False


# ---------------------------------------------------------------- 拒绝非法输入

@pytest.mark.parametrize("bad_name", ["", "  ", "中文名", "a", "x" * 60, "has space"])
def test_rejects_bad_rule_name(bad_name):
    with pytest.raises(SystemExit) as e:
        pf.build_rule_from_args(mk(name=bad_name, on_start=True))
    assert e.value.code == 2


def test_rejects_missing_process():
    with pytest.raises(SystemExit):
        pf.build_rule_from_args(mk(name="ok-name", process="", on_start=True))


def test_rejects_invalid_regex():
    with pytest.raises(SystemExit) as e:
        pf.build_rule_from_args(mk(name="ok-name", process="node|*", on_start=True))
    assert e.value.code == 2


def test_rejects_rule_without_any_condition():
    """既不是 on_start，也没给 cpu/mem——这条规则永远不会成立，必须拒绝。"""
    with pytest.raises(SystemExit) as e:
        pf.build_rule_from_args(mk(name="ok-name", process="demo", action="demote"))
    assert e.value.code == 2


def test_rejects_unknown_action():
    with pytest.raises(SystemExit):
        pf.build_rule_from_args(mk(name="ok-name", on_start=True, action="reboot"))


# ---------------------------------------------------------------- 落盘：增删改

@pytest.fixture
def kern(tmp_path):
    kdir = tmp_path / "versions" / "v0.13"
    kdir.mkdir(parents=True)
    (kdir / "rules.json").write_text(json.dumps({
        "_说明": "测试用",
        "rules": [
            {"name": "keep-a", "enabled": True, "when": {"on_start": True, "process_name": "a"},
             "then": {"action": "demote", "level": "below_normal"}},
            {"name": "tpl-b", "enabled": False, "when": {"on_start": True, "process_name": "b"},
             "then": {"action": "demote", "level": "below_normal"}},
        ],
    }, ensure_ascii=False), encoding="utf-8")

    class K:
        kernel = kdir

        def processes(self, limit=800):
            # 只返回 2 个，避免触发「命中面偏大」拦截
            return [{"name": "demo", "pid": 100}, {"name": "other", "pid": 200}]

    return K()


def _read(kern):
    return json.loads((kern.kernel / "rules.json").read_text(encoding="utf-8"))


def test_add_appends_and_keeps_existing(kern, monkeypatch):
    monkeypatch.setattr(pf, "kernel", lambda: kern)
    monkeypatch.setattr(pf, "act", lambda *a, **k: None)
    pf.cmd_rules_add(mk(name="new-one", process="demo", on_start=True))
    rules = _read(kern)["rules"]
    assert [r["name"] for r in rules] == ["keep-a", "tpl-b", "new-one"]
    assert _read(kern)["_说明"] == "测试用"      # 说明字段不能被写丢


def test_add_refuses_duplicate_without_force(kern, monkeypatch):
    monkeypatch.setattr(pf, "kernel", lambda: kern)
    monkeypatch.setattr(pf, "act", lambda *a, **k: None)
    with pytest.raises(SystemExit):
        pf.cmd_rules_add(mk(name="keep-a", process="demo", on_start=True))
    assert len(_read(kern)["rules"]) == 2


def test_add_overwrites_with_force(kern, monkeypatch):
    monkeypatch.setattr(pf, "kernel", lambda: kern)
    monkeypatch.setattr(pf, "act", lambda *a, **k: None)
    pf.cmd_rules_add(mk(name="keep-a", process="demo2", on_start=True, force=True))
    rules = _read(kern)["rules"]
    assert len(rules) == 2
    assert [r for r in rules if r["name"] == "keep-a"][0]["when"]["process_name"] == "demo2"


def test_add_blocks_when_blast_radius_too_big(kern, monkeypatch):
    """宽正则会命中大量进程，必须拦下来，不能写进去。"""
    monkeypatch.setattr(pf, "kernel", lambda: kern)
    monkeypatch.setattr(pf, "act", lambda *a, **k: None)
    monkeypatch.setattr(pf, "blast_radius",
                        lambda d, p: [{"name": "p%d" % i, "pid": i} for i in range(20)])
    with pytest.raises(SystemExit):
        pf.cmd_rules_add(mk(name="wide", process="p", on_start=True))
    assert len(_read(kern)["rules"]) == 2


def test_add_allows_wide_when_forced(kern, monkeypatch):
    monkeypatch.setattr(pf, "kernel", lambda: kern)
    monkeypatch.setattr(pf, "act", lambda *a, **k: None)
    monkeypatch.setattr(pf, "blast_radius",
                        lambda d, p: [{"name": "p%d" % i, "pid": i} for i in range(20)])
    pf.cmd_rules_add(mk(name="wide", process="p", on_start=True, force=True))
    assert len(_read(kern)["rules"]) == 3


def test_rm_removes_named_rule(kern, monkeypatch):
    monkeypatch.setattr(pf, "kernel", lambda: kern)
    monkeypatch.setattr(pf, "act", lambda *a, **k: None)
    pf.cmd_rules_rm(mk(name="keep-a"))
    assert [r["name"] for r in _read(kern)["rules"]] == ["tpl-b"]


def test_rm_missing_rule_exits(kern, monkeypatch):
    monkeypatch.setattr(pf, "kernel", lambda: kern)
    monkeypatch.setattr(pf, "act", lambda *a, **k: None)
    with pytest.raises(SystemExit):
        pf.cmd_rules_rm(mk(name="nope"))


def test_use_enables_disabled_template(kern, monkeypatch):
    monkeypatch.setattr(pf, "kernel", lambda: kern)
    monkeypatch.setattr(pf, "act", lambda *a, **k: None)
    pf.cmd_rules_use(mk(name="tpl-b"))
    assert [r for r in _read(kern)["rules"] if r["name"] == "tpl-b"][0]["enabled"] is True