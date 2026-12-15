# -*- coding: utf-8 -*-
"""GPU 争抢体检 与 模型常驻保活 的 MCP 测试。

两个工具都不碰真机：
- pf_gpu_contention 用替换后的 _gpu_stats / _cuda_apps / _driver_resets 喂数据
- pf_model_ensure 用替换后的 _probe_model_servers / _warm_model / FakeKernel
"""
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))

from powerfocus_mcp import server  # noqa: E402


class FakeKernel:
    kernel = Path("v0.13")

    def __init__(self, replies=(True, "OK: router started")):
        self._replies = replies
        self.calls = []

    def call(self, cmd, timeout=30.0):
        self.calls.append((dict(cmd), timeout))
        return self._replies


def runtime(allow_write=True) -> server.Runtime:
    return server.Runtime(server.Policy(root=str(ROOT), port=19999, allow_write=allow_write))


def payload_of(resp):
    try:
        return json.loads(resp["result"]["content"][0]["text"])
    except (KeyError, IndexError, ValueError):
        return resp


# ---------------------------------------------------------------- 只读体检

def test_contention_is_registered_readonly():
    t = server.TOOL_BY_NAME["pf_gpu_contention"]
    assert t.risk == "read"
    assert "window_min" in t.schema["properties"]


def test_contention_unaccounted_vram_is_not_clean(monkeypatch):
    # 显存被占 6.6G 但 compute-apps 列表空：可能是别的会话提交的占用，
    # 这种"看起来没人用"必须判 contended，否则基准会被误信。
    monkeypatch.setattr(server, "_gpu_stats", lambda: {
        "vram_used_mb": 6600, "vram_total_mb": 8151, "util_pct": 3,
        "sm_mhz": 210, "temp_c": 45, "power_w": 12.0, "power_limit_w": 99.0})
    monkeypatch.setattr(server, "_cuda_apps", lambda: [])
    monkeypatch.setattr(server, "_driver_resets", lambda m: {"available": True, "count": 0,
                                                            "events": [], "window_min": m})
    out = payload_of(server.execute_tool(1, server.TOOL_BY_NAME["pf_gpu_contention"],
                                        {}, server.Policy(root=str(ROOT)), runtime()))
    assert out["verdict"] == "contended"
    assert any("明细拿不到" in r for r in out["reasons"])


def test_contention_truly_idle_gpu_is_clean(monkeypatch):
    monkeypatch.setattr(server, "_gpu_stats", lambda: {
        "vram_used_mb": 320, "vram_total_mb": 8151, "util_pct": 0,
        "sm_mhz": 210, "temp_c": 41, "power_w": 9.0, "power_limit_w": 99.0})
    monkeypatch.setattr(server, "_cuda_apps", lambda: [])
    monkeypatch.setattr(server, "_driver_resets", lambda m: {"available": True, "count": 0,
                                                            "events": [], "window_min": m})
    out = payload_of(server.execute_tool(1, server.TOOL_BY_NAME["pf_gpu_contention"],
                                        {}, server.Policy(root=str(ROOT)), runtime()))
    assert out["verdict"] == "clean"
    assert out["reasons"] == []


def test_contention_low_free_ratio_flags(monkeypatch):
    # 8G 卡只剩 ~700MB（8.6%）：绝对值和比例都低，必须报
    monkeypatch.setattr(server, "_gpu_stats", lambda: {
        "vram_used_mb": 7450, "vram_total_mb": 8151})
    monkeypatch.setattr(server, "_cuda_apps", lambda: [
        {"pid": 1, "exe": "python.exe", "path": "D:\\x\\python.exe", "vram_mb": 7000}])
    monkeypatch.setattr(server, "_driver_resets", lambda m: {"available": False,
                                                            "skipped": True})
    out = payload_of(server.execute_tool(1, server.TOOL_BY_NAME["pf_gpu_contention"],
                                        {}, server.Policy(root=str(ROOT)), runtime()))
    assert out["verdict"] == "contended"
    assert any("空闲显存只剩" in r for r in out["reasons"])


def test_contention_flags_other_cuda_app(monkeypatch):
    monkeypatch.setattr(server, "_gpu_stats", lambda: {
        "vram_used_mb": 7600, "vram_total_mb": 8151})
    monkeypatch.setattr(server, "_cuda_apps", lambda: [
        {"pid": 123, "exe": "python.exe", "path": "D:\\x\\python.exe", "vram_mb": 3000}])
    monkeypatch.setattr(server, "_driver_resets", lambda m: {"available": True, "count": 0,
                                                            "events": [], "window_min": m})
    out = payload_of(server.execute_tool(1, server.TOOL_BY_NAME["pf_gpu_contention"],
                                         {}, server.Policy(root=str(ROOT)), runtime()))
    assert out["verdict"] == "contended"
    assert any("python.exe" in r for r in out["reasons"])
    assert any("空闲显存" in r for r in out["reasons"])


def test_contention_prioritises_driver_reset(monkeypatch):
    monkeypatch.setattr(server, "_gpu_stats", lambda: {"vram_used_mb": 1000,
                                                      "vram_total_mb": 8151})
    monkeypatch.setattr(server, "_cuda_apps", lambda: [])
    monkeypatch.setattr(server, "_driver_resets", lambda m: {
        "available": True, "count": 3, "events": [{"time": "01:18:05", "id": "153"}],
        "window_min": m})
    out = payload_of(server.execute_tool(1, server.TOOL_BY_NAME["pf_gpu_contention"],
                                         {}, server.Policy(root=str(ROOT)), runtime()))
    assert out["verdict"] == "driver_reset"
    assert "pf_model_ensure" in out["advice"]


def test_contention_can_skip_event_log(monkeypatch):
    monkeypatch.setattr(server, "_gpu_stats", lambda: {"vram_used_mb": 1000,
                                                      "vram_total_mb": 8151})
    monkeypatch.setattr(server, "_cuda_apps", lambda: [])
    called = {"n": 0}

    def boom(m):
        called["n"] += 1
        return {"available": True, "count": 0, "events": [], "window_min": m}

    monkeypatch.setattr(server, "_driver_resets", boom)
    server.execute_tool(1, server.TOOL_BY_NAME["pf_gpu_contention"],
                        {"include_events": "false"}, server.Policy(root=str(ROOT)), runtime())
    assert called["n"] == 0, "明确跳过时不该去查事件日志"


def test_cuda_apps_ignores_display_only(monkeypatch):
    fake = ("1234, C:\\prog\\llama-server.exe, 6500\n"
            "5678, C:\\Windows\\explorer.exe, [N/A]\n")
    monkeypatch.setattr(server, "_run", lambda cmd, timeout=15.0: (0, fake))
    apps = server._cuda_apps()
    assert [a["pid"] for a in apps] == [1234]
    assert apps[0]["vram_mb"] == 6500


# ---------------------------------------------------------------- 模型常驻

def test_ensure_requires_confirm(monkeypatch):
    rt = runtime()
    fake = FakeKernel()
    rt._direct = fake
    t = server.TOOL_BY_NAME["pf_model_ensure"]
    first = server.execute_tool(1, t, {}, server.Policy(root=str(ROOT), allow_write=True), rt)
    assert first["result"]["resultType"] == "input_required"
    assert fake.calls == []


def test_ensure_returns_fast_when_already_resident(monkeypatch):
    monkeypatch.setattr(server, "_probe_model_servers",
                        lambda root, timeout=2.5: [(18090, ["Qwen3-8B"])])
    monkeypatch.setattr(server, "_warm_model",
                        lambda root, port, model=None, timeout=300: {"resident": True,
                                                                     "warmup_sec": 0.1})
    rt = runtime()
    fake = FakeKernel()
    rt._direct = fake
    pol = server.Policy(root=str(ROOT), allow_write=True)
    t = server.TOOL_BY_NAME["pf_model_ensure"]
    nonce = server.execute_tool(1, t, {}, pol, rt)["result"]["confirm"]["nonce"]
    out = payload_of(server.execute_tool(1, t, {"_mcp_confirm": nonce}, pol, rt))
    assert out["already_running"] is True
    assert out["endpoint"].endswith(":18090/v1")
    assert fake.calls == [], "已经在服务就不该再启一次"


def test_ensure_starts_when_nothing_serving(monkeypatch):
    monkeypatch.setattr(server, "_engine_status",
                        lambda root: {"present": True, "exe": "x"})
    monkeypatch.setattr(server, "_probe_model_servers", lambda root, timeout=2.5: [])
    monkeypatch.setattr(server, "_vram_free_mb", lambda: 8000)
    monkeypatch.setattr(server, "_vram_need_mb", lambda root, model, ctx=8192: (5910, "m.gguf"))
    monkeypatch.setattr(server, "_warm_model",
                        lambda root, port, model=None, timeout=300: {"resident": True,
                                                                     "warmup_sec": 8.8})
    rt = runtime()
    fake = FakeKernel(replies=(True, "OK: router started"))
    rt._direct = fake
    pol = server.Policy(root=str(ROOT), allow_write=True)
    t = server.TOOL_BY_NAME["pf_model_ensure"]
    nonce = server.execute_tool(1, t, {}, pol, rt)["result"]["confirm"]["nonce"]
    out = payload_of(server.execute_tool(1, t, {"_mcp_confirm": nonce}, pol, rt))
    assert out["ok"] is True
    assert out["already_running"] is False
    assert out["resident"] is True
    assert fake.calls and fake.calls[0][0]["action"] == "start_router"


def test_ensure_refuses_silent_port_switch(monkeypatch):
    monkeypatch.setattr(server, "_probe_model_servers",
                        lambda root, timeout=2.5: [(8081, ["Qwen3-8B"])])
    rt = runtime()
    rt._direct = FakeKernel()
    pol = server.Policy(root=str(ROOT), allow_write=True)
    t = server.TOOL_BY_NAME["pf_model_ensure"]
    nonce = server.execute_tool(1, t, {"port": 18090}, pol, rt)["result"]["confirm"]["nonce"]
    out = payload_of(server.execute_tool(1, t, {"port": 18090, "_mcp_confirm": nonce}, pol, rt))
    assert out["ok"] is False
    assert "不静默换端口" in out["error"]


def test_ensure_surfaces_kernel_failure(monkeypatch):
    monkeypatch.setattr(server, "_engine_status",
                        lambda root: {"present": True, "exe": "x"})
    monkeypatch.setattr(server, "_probe_model_servers", lambda root, timeout=2.5: [])
    monkeypatch.setattr(server, "_vram_free_mb", lambda: 8000)
    monkeypatch.setattr(server, "_vram_need_mb", lambda root, model, ctx=8192: (5910, "m.gguf"))
    rt = runtime()
    rt._direct = FakeKernel(replies=(False, "ERR: 模型文件不存在"))
    pol = server.Policy(root=str(ROOT), allow_write=True)
    t = server.TOOL_BY_NAME["pf_model_ensure"]
    nonce = server.execute_tool(1, t, {}, pol, rt)["result"]["confirm"]["nonce"]
    out = payload_of(server.execute_tool(1, t, {"_mcp_confirm": nonce}, pol, rt))
    assert out["ok"] is False
    assert "router" in out["error"] or out.get("detail")


# ---------------------------------------------------------------- 显存预算

def test_ensure_refuses_when_vram_too_small(monkeypatch):
    """训练占卡时硬起 8B 会 OOM：必须明确拒绝并给出能塞下的模型。"""
    monkeypatch.setattr(server, "_engine_status",
                        lambda root: {"present": True, "exe": "x"})
    monkeypatch.setattr(server, "_probe_model_servers", lambda root, timeout=2.5: [])
    monkeypatch.setattr(server, "_vram_free_mb", lambda: 700)
    monkeypatch.setattr(server, "_vram_need_mb",
                        lambda root, model, ctx=8192: (5910, "qwen3-8b.gguf"))
    monkeypatch.setattr(server, "_preset_sections", lambda root: {
        "Qwen3-8B": "big.gguf", "Qwen2.5-0.5B": "small.gguf"})
    monkeypatch.setattr(server, "_file_mb",
                        lambda p: 470.0 if p == "small.gguf" else 4680.0)

    rt = runtime()
    fake = FakeKernel()
    rt._direct = fake
    pol = server.Policy(root=str(ROOT), allow_write=True)
    t = server.TOOL_BY_NAME["pf_model_ensure"]
    nonce = server.execute_tool(1, t, {}, pol, rt)["result"]["confirm"]["nonce"]
    out = payload_of(server.execute_tool(1, t, {"_mcp_confirm": nonce}, pol, rt))

    assert out["ok"] is False
    assert out["free_mb"] == 700
    assert fake.calls == [], "显存不够就不许启动进程"
    assert "pf_gpu_contention" in out["advice"]


def test_vram_need_is_conservative(monkeypatch):
    """权重 1 GB 的模型至少应该算出 > 1.3 GB（含缓冲与 KV），不能低估。"""
    monkeypatch.setattr(server, "_preset_model_path", lambda root, model: "x.gguf")
    monkeypatch.setattr(server, "_file_mb", lambda p: 1024.0)
    need, path = server._vram_need_mb("/tmp", "M", ctx=8192)
    assert path == "x.gguf"
    assert need > 1400


def test_preset_sections_parses_models(tmp_path):
    kdir = tmp_path / "versions" / "v0.13"
    kdir.mkdir(parents=True)
    (kdir / "models-preset.ini").write_text(
        "[*]\nthreads = 16\n[Qwen3-8B]\nmodel = D:\\m\\a.gguf\nn-gpu-layers = 99\n",
        encoding="utf-8")
    secs = server._preset_sections(str(tmp_path))
    assert secs == {"Qwen3-8B": "D:\\m\\a.gguf"}


def test_engine_status_reports_disabled(monkeypatch, tmp_path):
    """引擎被训练守护改名时，要说人话：谁禁的、怎么恢复。"""
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "inference.local.json").write_text(
        '{"llama_cpp": {"server_exe": "X:\\\\b\\\\llama-server.exe"}}', encoding="utf-8")
    b = tmp_path / "b"
    b.mkdir()
    (b / "llama-server.exe.disabled_by_train_20261216").write_bytes(b"x")
    monkeypatch.setattr(server, "Path", server.Path)      # 保持真实 Path
    # 用真实路径拼一次：把 server_exe 指到 tmp
    (tmp_path / "config" / "inference.local.json").write_text(
        '{"llama_cpp": {"server_exe": "%s"}}'
        % str(b / "llama-server.exe").replace("\\", "\\\\"), encoding="utf-8")
    st = server._engine_status(str(tmp_path))
    assert st["present"] is False
    assert st["disabled_as"] == "llama-server.exe.disabled_by_train_20261216"
    assert "训练守护" in st["reason"]


def test_ensure_explains_disabled_engine(monkeypatch):
    monkeypatch.setattr(server, "_engine_status", lambda root: {
        "present": False, "disabled_as": "llama-server.exe.disabled_by_train_20261216",
        "reason": "推理引擎被训练守护改名禁用"})
    monkeypatch.setattr(server, "_probe_model_servers", lambda root, timeout=2.5: [])
    # 训练在跑：不许自愈，必须老实等着（自愈逻辑在 test_mcp_engine_repair 里验）
    monkeypatch.setattr(server, "_training_active", lambda: {"active": True,
                                                             "cmd": "train_offload.py"})
    rt = runtime()
    fake = FakeKernel()
    rt._direct = fake
    pol = server.Policy(root=str(ROOT), allow_write=True)
    t = server.TOOL_BY_NAME["pf_model_ensure"]
    nonce = server.execute_tool(1, t, {}, pol, rt)["result"]["confirm"]["nonce"]
    out = payload_of(server.execute_tool(1, t, {"_mcp_confirm": nonce}, pol, rt))
    assert out["ok"] is False
    assert out["repair"]["skipped"] is True
    assert "训练" in out["advice"]
    assert fake.calls == [], "引擎都没有就不该去调内核"