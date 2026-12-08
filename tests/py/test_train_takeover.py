# -*- coding: utf-8 -*-
"""训练接管加速 MCP 工具测试（U-007）。

断言只依据冻结契约的对外行为，不依赖 server.py 内部行号或私有状态机；
全程 rt.call_api 注入 fake，不连真实服务、不跑真机 apply
（本机内存/commit 近 90% 且训练在跑，真机副作用不可接受）。
"""
import json
import os
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))

from powerfocus_mcp import server as mcp  # noqa: E402

PID = 4242
NAME = "train_offload.py"
STEPS = ["focus", "set_priority", "trim_memory", "set_io_priority",
         "set_net_qos", "mem_guard"]
INTERNAL = ("IDLE", "PREVIEWED", "CONFIRM_REQUIRED", "REJECTED", "APPLYING",
            "ACTIVE", "RELEASE_REQUIRED", "RELEASED")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    # 状态与审计都落在 LOCALAPPDATA，隔离到临时目录，绝不碰真实用户目录
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return tmp_path


def _policy(**kw):
    base = dict(allow_write=False, allow_install=False, root=str(ROOT), port=18080)
    base.update(kw)
    return mcp.Policy(**base)


def _rt(policy=None, call_api=None):
    p = policy if policy is not None else _policy()
    rt = mcp.Runtime(p)
    if call_api is not None:
        rt.call_api = call_api
    return p, rt


def _rpc(method, params=None, policy=None, rt=None, msg_id=1):
    p, r = (policy, rt) if rt is not None else _rt(policy)
    msg = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        msg["params"] = params
    return mcp.handle(msg, p, r)


def _call(name, arguments, policy=None, rt=None, msg_id=1):
    return _rpc("tools/call", {"name": name, "arguments": arguments},
                policy=policy, rt=rt, msg_id=msg_id)


def _api(procs=None, offline=False, command=None):
    """fake call_api；procs 传可变 list 可在测试中动态模拟进程退出。"""
    procs = [{"pid": PID, "name": NAME}] if procs is None else procs
    calls = []

    def fake(method, path, payload=None, query=None, timeout=15.0):
        calls.append({"method": method, "path": path,
                      "payload": payload, "query": query})
        if offline and path in ("/api/processes", "/api/snapshot"):
            raise RuntimeError("service offline")
        if path == "/api/processes":
            return {"items": procs}
        if path == "/api/snapshot":
            return {"snapshot": "baseline"}
        if path == "/api/command":
            return command(payload, len(calls)) if command else {"ok": True, "text": "OK"}
        return {"ok": True}

    return fake, calls


def _dry_args(pid=PID, profile="balanced", guard=True, **kw):
    return dict(mode="dry_run", pid=pid, profile=profile, guard=guard, **kw)


def _apply_args(pid=PID, profile="balanced", guard=True, nonce=None):
    args = {"mode": "apply", "pid": pid, "profile": profile, "guard": guard}
    if nonce is not None:
        args["_mcp_confirm"] = nonce
    return args


def _apply_flow(rt, p):
    """dry_run -> apply 首调取 nonce -> 带 nonce 执行，返回三条响应。"""
    dry = _call("pf_train_takeover", _dry_args(), policy=p, rt=rt)
    assert dry["result"]["code"] == "OK"
    first = _call("pf_train_takeover", _apply_args(), policy=p, rt=rt, msg_id=2)
    assert first["result"]["code"] == "INPUT_REQUIRED"
    nonce = first["result"]["confirm"]["nonce"]
    done = _call("pf_train_takeover", _apply_args(nonce=nonce),
                 policy=p, rt=rt, msg_id=3)
    return dry, first, done


def _state_path(base):
    return Path(base) / "PowerFocus" / "mcp" / "takeover" / "state.json"


# ---------------------------------------------------------------- F-001

def test_f001_recognizes_train_offload():
    fake, calls = _api()
    p, rt = _rt(_policy(allow_write=True), fake)
    body = _call("pf_train_takeover", _dry_args(), policy=p, rt=rt)["result"]
    assert body["ok"] is True and body["mode"] == "dry_run" and body["code"] == "OK"
    assert body["data"]["pid"] == PID
    assert NAME in body["data"]["estimated_effect"]
    assert calls[0]["path"] == "/api/processes" and calls[0]["query"] == {"q": str(PID)}


# ---------------------------------------------------------------- F-002

def test_f002_dry_run_is_zero_change(_isolated):
    fake, calls = _api()
    p, rt = _rt(_policy(allow_write=True), fake)
    first = _call("pf_train_takeover", _dry_args(), policy=p, rt=rt)["result"]
    assert first["code"] == "OK"
    assert "nonce" not in first and "confirm" not in first  # 免 nonce，不 mint
    assert {c["path"] for c in calls} == {"/api/processes", "/api/snapshot"}
    assert all(c["method"] == "GET" for c in calls)  # 零 POST
    second = _call("pf_train_takeover", _dry_args(), policy=p, rt=rt, msg_id=2)["result"]
    assert second["data"]["baseline"] == first["data"]["baseline"]  # 前后快照一致
    assert not _state_path(_isolated).exists()  # 不写 state.json


# ---------------------------------------------------------------- F-003

def test_f003_apply_executes_six_steps_in_order():
    fake, calls = _api()
    p, rt = _rt(_policy(allow_write=True), fake)
    _, _, done = _apply_flow(rt, p)
    body = done["result"]
    assert body["code"] == "OK" and body["ok"] is True
    data = body["data"]
    assert isinstance(data["handle"], str) and data["handle"]
    assert datetime.strptime(data["started_at"], "%Y-%m-%dT%H:%M:%S")  # ISO8601
    assert data["guard"] is True and data["failed"] == []
    posts = [c["payload"]["action"] for c in calls
             if c["method"] == "POST" and c["path"] == "/api/command"]
    assert posts == STEPS


# ---------------------------------------------------------------- F-004

def test_f004_status_stops_guard_when_target_exited():
    procs = [{"pid": PID, "name": NAME}]
    fake, calls = _api(procs=procs)
    p, rt = _rt(_policy(allow_write=True), fake)
    _, _, done = _apply_flow(rt, p)
    handle = done["result"]["data"]["handle"]

    procs.clear()  # 目标退出
    st = _call("pf_train_status", {"handle": handle}, policy=p, rt=rt, msg_id=4)["result"]
    assert st["state"] == "target_exited"
    stops = [c["payload"] for c in calls if c["method"] == "POST"
             and c["path"] == "/api/command" and c["payload"].get("op") == "stop"]
    assert {"action": "mem_guard", "op": "stop"} in stops
    again = _call("pf_train_status", {}, policy=p, rt=rt, msg_id=5)["result"]
    assert again["state"] == "idle"  # active_handle 已清空


# ---------------------------------------------------------------- F-005

def test_f005_status_five_states_and_command_line():
    procs = [{"pid": PID, "name": NAME}]
    fake, _ = _api(procs=procs)
    p, rt = _rt(_policy(allow_write=True), fake)
    assert _call("pf_train_status", {}, policy=p, rt=rt)["result"]["state"] == "idle"

    _, _, done = _apply_flow(rt, p)
    handle = done["result"]["data"]["handle"]
    active = _call("pf_train_status", {"handle": handle}, policy=p, rt=rt, msg_id=4)["result"]
    assert active["state"] == "active"
    assert set(active) == {"ok", "state", "message", "data"}
    assert set(active["data"]) == {"handle", "pid", "command_line", "applied_actions",
                                   "guard_alive", "started_at", "baseline"}
    assert active["data"]["command_line"] == NAME  # 只用进程名，不臆造真实命令行

    # error：进程探测异常
    off, _ = _api(offline=True)
    _, rt_off = _rt(_policy(allow_write=True), off)
    assert _call("pf_train_status", {"handle": handle},
                 policy=p, rt=rt_off, msg_id=5)["result"]["state"] == "error"

    # target_exited：懒检测目标退出（必须在 active 态触发）
    procs.clear()
    exited = _call("pf_train_status", {"handle": handle}, policy=p, rt=rt, msg_id=6)["result"]
    assert exited["state"] == "target_exited"

    # releasing 是预留态白盒覆盖，非真实流程可达（release 同步执行无异步中间态）
    # command_line=null：后端无该字段时如实给 null
    path = _state_path(os.environ["LOCALAPPDATA"])
    state = json.loads(path.read_text(encoding="utf-8"))
    state["records"][handle]["status"] = "releasing"
    state["records"][handle].pop("command_line", None)
    path.write_text(json.dumps(state), encoding="utf-8")
    rel = _call("pf_train_status", {"handle": handle}, policy=p, rt=rt, msg_id=7)["result"]
    assert rel["state"] == "releasing" and rel["data"]["command_line"] is None


# ---------------------------------------------------------------- F-006

def test_f006_release_reverts_baseline_and_is_idempotent():
    fake, _ = _api()
    p, rt = _rt(_policy(allow_write=True), fake)
    _, _, done = _apply_flow(rt, p)
    handle = done["result"]["data"]["handle"]

    first = _call("pf_train_takeover", {"mode": "release", "handle": handle},
                  policy=p, rt=rt, msg_id=4)["result"]
    assert first["code"] == "INPUT_REQUIRED"
    body = _call("pf_train_takeover", {"mode": "release", "handle": handle,
                                       "_mcp_confirm": first["confirm"]["nonce"]},
                 policy=p, rt=rt, msg_id=5)["result"]
    assert body["code"] == "OK"
    assert body["data"]["guard_stopped"] is True
    assert body["data"]["restored_baseline"]["priority"] == "Normal"
    actions = [r["action"] for r in body["data"]["reverted"]]
    assert "trim_memory" not in actions  # 内存回收明确不恢复
    assert set(actions) == {"focus", "set_priority", "set_io_priority",
                            "set_net_qos", "mem_guard"}

    f2 = _call("pf_train_takeover", {"mode": "release", "handle": handle},
               policy=p, rt=rt, msg_id=6)["result"]
    again = _call("pf_train_takeover", {"mode": "release", "handle": handle,
                                        "_mcp_confirm": f2["confirm"]["nonce"]},
                  policy=p, rt=rt, msg_id=7)["result"]
    assert again["code"] == "OK" and again["data"]["reverted"] == []  # 重复释放幂等


# ---------------------------------------------------------------- E-02

def test_e02_second_apply_same_pid_is_already_taken():
    fake, _ = _api()
    p, rt = _rt(_policy(allow_write=True), fake)
    _, _, first = _apply_flow(rt, p)
    assert first["result"]["code"] == "OK"
    _, _, second = _apply_flow(rt, p)
    assert second["result"]["code"] == "ALREADY_TAKEN"


# ---------------------------------------------------------------- E-05

def test_e05_all_ports_offline_returns_service_offline():
    good, _ = _api()
    p, rt = _rt(_policy(allow_write=True), good)
    _call("pf_train_takeover", _dry_args(), policy=p, rt=rt)  # 先建立预览

    off, calls = _api(offline=True)
    rt.call_api = off
    dry = _call("pf_train_takeover", _dry_args(), policy=p, rt=rt, msg_id=2)["result"]
    assert dry["code"] == "SERVICE_OFFLINE" and dry["ok"] is False
    first = _call("pf_train_takeover", _apply_args(), policy=p, rt=rt, msg_id=3)["result"]
    done = _call("pf_train_takeover", _apply_args(nonce=first["confirm"]["nonce"]),
                 policy=p, rt=rt, msg_id=4)["result"]
    assert done["code"] == "SERVICE_OFFLINE" and done["ok"] is False
    assert not any(c["method"] == "POST" for c in calls)  # 不假成功


# ---------------------------------------------------------------- E-08

def test_e08_ok_true_with_error_text_is_failure():
    def command(payload, idx):
        if payload.get("action") == "trim_memory":
            return {"ok": True, "text": "ERROR: trim failed"}  # ok=true 仍是业务失败
        return {"ok": True, "text": "OK"}

    fake, calls = _api(command=command)
    p, rt = _rt(_policy(allow_write=True), fake)
    _, _, done = _apply_flow(rt, p)
    body = done["result"]
    assert body["code"] == "PARTIAL_FAILURE"
    assert body["data"]["failed"][0]["action"] == "trim_memory"
    rev = [c["payload"]["action"] for c in calls
           if c["path"] == "/api/command" and c["payload"]["action"] in ("unfocus", "set_priority")]
    assert "unfocus" in rev and "set_priority" in rev  # 已成功步反向补偿
    assert _call("pf_train_status", {}, policy=p, rt=rt, msg_id=4)["result"]["state"] == "idle"


# ---------------------------------------------------------------- 摘要负向

def test_digest_negative_cross_mode_changed_pid_and_static_true():
    fake, calls = _api()
    p, rt = _rt(_policy(allow_write=True), fake)
    _call("pf_train_takeover", _dry_args(), policy=p, rt=rt)

    def fresh(msg_id):
        r = _call("pf_train_takeover", _apply_args(), policy=p, rt=rt, msg_id=msg_id)["result"]
        assert r["code"] == "INPUT_REQUIRED"
        return r["confirm"]["nonce"]

    cross = _call("pf_train_takeover", {"mode": "release", "handle": "x",
                                        "_mcp_confirm": fresh(2)}, policy=p, rt=rt, msg_id=3)["result"]
    assert cross["code"] == "NONCE_INVALID"  # apply 的 nonce 不能调 release
    changed = _call("pf_train_takeover", _apply_args(pid=9999, nonce=fresh(4)),
                    policy=p, rt=rt, msg_id=5)["result"]
    assert changed["code"] == "NONCE_INVALID"  # 改 pid 摘要不匹配
    static = _call("pf_train_takeover", dict(_apply_args(), _mcp_confirm=True),
                   policy=p, rt=rt, msg_id=6)["result"]
    assert static["code"] == "NONCE_INVALID"  # 静态 true 不是服务端 nonce
    assert not any(c["method"] == "POST" for c in calls)


# ---------------------------------------------------------------- F-007-6

@pytest.mark.parametrize("mode", [None, "DRY_RUN", "dryrun", "APPLY", "applyx"])
def test_f0076_invalid_mode_is_protocol_error(mode):
    fake, calls = _api()
    p, rt = _rt(_policy(allow_write=True), fake)
    args = {"pid": PID}
    if mode is not None:
        args["mode"] = mode
    r = _call("pf_train_takeover", args, policy=p, rt=rt)
    assert "error" in r and r["error"]["code"] == -32602
    assert calls == []  # 豁免判断之前就被拒，不碰后端


def test_f0076_explicit_dry_run_needs_no_nonce():
    fake, _ = _api()
    p, rt = _rt(_policy(allow_write=True), fake)
    r = _call("pf_train_takeover", _dry_args(), policy=p, rt=rt)["result"]
    assert r["code"] == "OK" and "nonce" not in r and "confirm" not in r


# ---------------------------------------------------------------- SC-1

def test_sc1_three_effective_calls():
    fake, _ = _api()
    p, rt = _rt(_policy(allow_write=True), fake)
    dry, challenge, done = _apply_flow(rt, p)
    status = _call("pf_train_status", {"handle": done["result"]["data"]["handle"]},
                   policy=p, rt=rt, msg_id=9)["result"]
    responses = [dry["result"], challenge["result"], done["result"], status]
    effective = [b for b in responses if b.get("code") == "OK" or "state" in b]
    assert len(effective) == 3  # dry_run/apply/status；nonce 挑战不计有效调用


# ---------------------------------------------------------------- P-3

def test_p3_internal_state_names_never_leak(_isolated):
    fake, _ = _api()
    p, rt = _rt(_policy(allow_write=True), fake)
    responses = []

    bad = _call("pf_train_takeover", _apply_args(nonce="bogus"), policy=p, rt=rt)["result"]
    assert bad["code"] == "NONCE_INVALID"
    responses.append(bad)

    invalid = _call("pf_train_takeover", {"mode": "nope"}, policy=p, rt=rt, msg_id=2)
    assert invalid["error"]["code"] == -32602
    responses.append(invalid)

    static = _call("pf_train_takeover", dict(_apply_args(), _mcp_confirm=True),
                   policy=p, rt=rt, msg_id=3)["result"]
    responses.append(static)

    p_deny = _policy(allow_write=False)
    _, rt_deny = _rt(p_deny, fake)
    denied = _call("pf_train_takeover", _apply_args(), policy=p_deny, rt=rt_deny, msg_id=4)["result"]
    assert denied["code"] == "POLICY_DENIED"
    responses.append(denied)

    no_match, _ = _api(procs=[])
    _, rt_nm = _rt(_policy(allow_write=True), no_match)
    nm = _call("pf_train_takeover", _dry_args(), policy=p, rt=rt_nm, msg_id=5)["result"]
    assert nm["code"] == "NO_MATCH"
    responses.append(nm)

    _, _, done = _apply_flow(rt, p)
    handle = done["result"]["data"]["handle"]
    _, _, taken = _apply_flow(rt, p)
    assert taken["result"]["code"] == "ALREADY_TAKEN"
    responses.append(taken["result"])  # 该路径文案曾含 ACTIVE，必须纳入全文扫描

    off, _ = _api(offline=True)
    _, rt_off = _rt(_policy(allow_write=True), off)
    err = _call("pf_train_status", {"handle": handle}, policy=p, rt=rt_off, msg_id=6)["result"]
    assert err["state"] == "error"
    responses.append(err)

    blob = json.dumps(responses, ensure_ascii=False)
    audit = Path(_isolated) / "PowerFocus" / "mcp" / "audit.jsonl"
    text = blob + (audit.read_text(encoding="utf-8") if audit.exists() else "")
    for word in INTERNAL:
        assert word not in text  # 8 个内部状态名全文零出现
    for body in responses:
        assert body.get("code") not in INTERNAL
        assert body.get("state") not in INTERNAL


# ---------------------------------------------------------------- 豁免白名单唯一

def test_exempt_whitelist_is_unique_only_train_takeover():
    fake, calls = _api()
    p, rt = _rt(_policy(allow_write=True), fake)
    for mode in ("dry_run", "apply"):
        boost = _call("pf_boost_model", {"mode": mode}, policy=p, rt=rt)["result"]
        assert boost.get("resultType") == "input_required"  # 一律走 nonce
        assert boost["confirm"]["nonce"]
    assert calls == []  # boost 两次首调都未执行
    dry = _call("pf_train_takeover", _dry_args(), policy=p, rt=rt, msg_id=3)["result"]
    assert dry["code"] == "OK" and "nonce" not in dry  # 唯一豁免
