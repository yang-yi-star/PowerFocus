# -*- coding: utf-8 -*-
# ============================================================
# PowerFocus MCP Server 0.14.0 · 独立发行物（mcp/powerfocus_mcp/server.py）
#
# 目标：让任意 AI 客户端按 MCP 协议发现并加载 PowerFocus 的能力。
# 形态：stdio 传输 + JSON-RPC 2.0（逐行），零第三方依赖，只用标准库。
# 协议：默认 MCP 2026-07-28 无状态核心；兼容 2025-06-18 / 2025-03-26 /
#       2024-11-05 的 initialize 握手（官方给了 12 个月弃用窗口）。
# 后端：通过本机 127.0.0.1 的 FastAPI 服务调用，复用 X-PF-Token 认证
#       与动作白名单；本文件不直接写命令总线，不重复实现调度逻辑。
#
# 安全红线（对应 MCP 2026-07-28 规范 "Tool Safety / User Consent"）：
#   1. 默认只暴露只读工具；写工具需 POWERFOCUS_MCP_ALLOW_WRITE=1 才出现。
#   2. 写工具每次调用还需 _mcp_confirm=true，防止提示注入静默执行。
#   3. 安装类高危工具另需 POWERFOCUS_MCP_ALLOW_INSTALL=1。
#   4. 不转发 REA 逆向引擎（旧 mcp-server.py 的 229 项能力默认全部关闭）。
#   5. 所有调用写审计日志，只记参数键名，不记参数值与令牌。
#
# 启动：python mcp/powerfocus_mcp/server.py
# 配置：见 mcp/config.example.json 与 mcp/README.md
# ============================================================
from __future__ import annotations

import hashlib
import http.client
import json
import os
import secrets
import sys
import time
import traceback
from concurrent import futures as cf
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

try:  # 作为包导入（测试）与作为脚本直接运行（AI 客户端拉起）都要能工作
    from . import (APP_VERSION, DEFAULT_PROTOCOL, SERVER_NAME,
                   SUPPORTED_PROTOCOLS, __version__, version_info)
    from . import direct as direct_bus
    from . import train
    from . import cluster
    from . import cluster_bench
except ImportError:  # pragma: no cover - 脚本直跑时没有包上下文
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from powerfocus_mcp import (APP_VERSION, DEFAULT_PROTOCOL, SERVER_NAME,
                                SUPPORTED_PROTOCOLS, __version__, version_info)
    from powerfocus_mcp import direct as direct_bus
    from powerfocus_mcp import train
    from powerfocus_mcp import cluster
    from powerfocus_mcp import cluster_bench

# ---------------------------------------------------------------- 工具注册表

@dataclass(frozen=True)
class Tool:
    """一条能力 = 一个本机 HTTP 路由 + 风险等级 + 参数契约。"""
    name: str
    description: str
    http_method: str
    path: str
    risk: str = "read"                 # read | write | dangerous
    schema: dict = field(default_factory=lambda: {"type": "object", "properties": {}})
    query_keys: tuple[str, ...] = ()  # GET 时从 arguments 里取这些键拼 query


def _obj(properties: dict, required: tuple[str, ...] = ()) -> dict:
    d: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        d["required"] = list(required)
    return d


_CONFIRM_PROP = {
    "_mcp_confirm": {
        "type": "string",
        "description": "一次性确认 nonce：首次调用写工具会返回 input_required 与 nonce，带上它重试才会真正执行。",
    }
}

NONCE_TTL = 120.0

# 动作白名单与 product/v1.00/app/server.py:209-217 保持一致，供 AI 正确构造参数。
_ACTIONS = (
    "status", "focus", "unfocus", "set_priority", "set_power_plan",
    "trim_memory", "set_io_priority", "set_net_qos", "apply_scene",
    "list_scenes", "list_apps", "request_power", "release_power",
    "list_requests", "mem_guard", "router_status", "list_model_profiles",
    "model_identity", "start_router", "stop_router", "boost_model",
    "suspend_process", "resume_process", "authorize", "revoke",
    "kill_process", "stress_process",
    "start_rules", "stop_rules", "list_rules", "apply_rules",
)

TOOLS: tuple[Tool, ...] = (
    # ---------- 只读（默认全部开放） ----------
    Tool("pf_health", "读取本机服务健康状态（版本、内核在线、端口、是否 frozen）。无副作用。",
         "GET", "/api/health"),
    Tool("pf_snapshot", "读取 CPU/内存/模型/内核状态快照。无副作用。",
         "GET", "/api/snapshot"),
    Tool("pf_processes", "列出当前进程（按 CPU/内存排序，最多 120 条），可用 q 按名称或 PID 过滤。无副作用。",
         "GET", "/api/processes",
         schema=_obj({"q": {"type": "string", "description": "名称子串或精确 PID，可省略"}}),
         query_keys=("q",)),
    Tool("pf_models", "列出本地/云端可用模型与当前路由。无副作用。", "GET", "/api/models"),
    Tool("pf_scenes", "列出场景预设（游戏/工作/全力等）。无副作用。", "GET", "/api/scenes"),
    Tool("pf_router_status", "读取调度路由当前状态。无副作用。", "GET", "/api/router"),
    Tool("pf_security_status", "读取安全态势摘要（只读，不触发扫描）。", "GET", "/api/security"),
    Tool("pf_security_scan_status", "读取病毒扫描引擎状态与上次扫描进度/结果（只读，不触发扫描）。",
         "GET", "/api/security/scan/status"),
    Tool("pf_audit_log", "读取应用内审计记录。无副作用。", "GET", "/api/audit"),
    Tool("pf_bootstrap_check", "读取 7 项组件自检结果（只读，不下载不安装）。",
         "GET", "/api/bootstrap/check"),
    Tool("pf_parse_command", "把中文自然语言解析成调度指令但不执行，用于预览。无副作用。",
         "POST", "/api/parse",
         schema=_obj({"text": {"type": "string", "description": "中文指令原文"}}, ("text",))),

    # ---------- 写操作（默认不出现在 tools/list） ----------
    Tool("pf_run_command", "执行一条白名单内的调度动作（聚焦/优先级/内存回收/场景/授权等）。有副作用，必须确认。",
         "POST", "/api/command", risk="write",
         schema=_obj({
             "action": {"type": "string", "enum": list(_ACTIONS),
                        "description": "调度动作，必须在白名单内"},
             "process_name": {"type": "string", "description": "目标进程名（可不带 .exe）"},
             "_timeout": {"type": "number", "description": "超时秒数，1~600，缺省 30"},
             "confirm": {"type": "boolean", "description": "仅 kill_process / stress_process 需要，后端强制要求"},
             **_CONFIRM_PROP,
         }, ("action",))),
    Tool("pf_boost_model", "模型加速：dry_run 只出方案，apply 才真正调参。有副作用，必须确认。",
         "POST", "/api/boost", risk="write",
         schema=_obj({
             "mode": {"type": "string", "enum": ["dry_run", "apply"], "description": "缺省 dry_run"},
             "model": {"type": "string", "description": "可选模型名"},
             **_CONFIRM_PROP,
         })),
    Tool("pf_chat", "通过已配置的云端或本地模型发起一次对话。会消耗模型资源/额度，必须确认。"
         "target=local 时 MCP 自己探测本机在服务的模型端口并直连，不依赖桌面应用的端口配置。",
         "POST", "/api/chat", risk="write",
         schema=_obj({
             "target": {"type": "string", "enum": ["cloud", "local"]},
             "messages": {"type": "array", "items": {"type": "object"},
                          "description": "OpenAI 兼容 messages 数组"},
             "stream": {"type": "boolean"},
             "port": {"type": "integer",
                      "description": "target=local 时可指定模型端口；不填则自动探测"},
             "model": {"type": "string", "description": "target=local 时可指定模型名，缺省用该端口第一个"},
             "max_tokens": {"type": "integer", "description": "缺省 512"},
             "temperature": {"type": "number", "description": "缺省 0.6"},
             "_timeout": {"type": "number", "description": "本地推理超时秒数，缺省 180"},
             **_CONFIRM_PROP,
         }, ("messages",))),

    # ---------- 高危（双重开关） ----------
    Tool("pf_security_scan", "发起一次真实病毒扫描（KVRT），用于下载准入与故障取证。"
         "默认只报告不处置；要处置须显式传 disinfect_confirm=yes。扫描在后台执行，"
         "用 pf_security_scan_status 查进度。有副作用，必须确认。",
         "POST", "/api/security/scan", risk="write",
         schema=_obj({
             "scope": {"type": "string", "enum": ["custom", "core", "allvolumes"],
                       "description": "扫描范围，缺省 custom（需配 path）"},
             "path": {"type": "string",
                      "description": "scope=custom 时的绝对路径，如 C:\\Downloads\\setup.exe"},
             "process_level": {"type": "integer", "enum": [0, 1, 2, 3],
                               "description": "0=只报告（默认推荐）；1/2/3=启用处置，不可逆"},
             "timeout_sec": {"type": "integer",
                             "description": "超时秒数，30~14400，缺省 3600"},
             "disinfect_confirm": {"type": "string", "enum": ["yes"],
                                   "description": "process_level>0 时必须传 yes"},
             **_CONFIRM_PROP,
         })),
    Tool("pf_install_component", "触发组件下载/安装。会写入本机文件，需独立开关且逐次确认。",
         "POST", "/api/bootstrap/install", risk="dangerous",
         schema=_obj({
             "component": {"type": "string", "description": "组件 id"},
             "consent": {"type": "boolean", "description": "用户同意令牌，由前端流程产生"},
             **_CONFIRM_PROP,
         })),

    # ---------- 训练接管（写工具默认不暴露；参数条件必填由专用执行器校验） ----------
    Tool("pf_train_takeover", "接管本机训练进程加速：dry_run 预览/apply 生效/release 释放。有副作用，必须确认。",
         "POST", "/api/train/takeover", risk="write",
         schema=_obj({
             "mode": {"type": "string", "enum": ["dry_run", "apply", "release"],
                      "description": "dry_run 预览 / apply 生效 / release 释放"},
             "pid": {"type": "integer", "minimum": 1, "description": "目标训练进程 PID"},
             "handle": {"type": "string", "description": "接管句柄，apply/release 时必填"},
             "profile": {"type": "string", "enum": ["max", "balanced", "eco"],
                         "description": "加速档位"},
             "guard": {"type": "boolean", "description": "是否启用内存守卫"},
             **_CONFIRM_PROP,
         }, ("mode",))),
    Tool("pf_train_status", "读取当前训练接管状态（句柄、PID、档位、守卫、基线等）。无副作用。",
         "GET", "/api/train/status",
         schema=_obj({
             "handle": {"type": "string", "description": "接管句柄，可省略"},
             "pid": {"type": "integer", "description": "训练进程 PID，可省略"},
         })),

    # ---------- 规则引擎（直读本机文件，不依赖应用是否在跑） ----------
    Tool("pf_rules_list",
         "读取自动规则引擎：有哪些规则、是否启用、各自触发过几次、当前正在作用于哪些进程。"
         "直读本机规则文件，桌面应用没开也能读到。无副作用。",
         "GET", "/api/rules/direct"),
    Tool("pf_rules_control",
         "启停或重载自动规则引擎。start_rules=开启；stop_rules=停止并把所有被规则改过的优先级还原；"
         "apply_rules=改完 rules.json 后重新加载。有副作用，必须确认。",
         "POST", "/api/command", risk="write",
         schema=_obj({
             "action": {"type": "string",
                        "enum": ["start_rules", "stop_rules", "apply_rules"],
                        "description": "start_rules 开启 / stop_rules 停止并还原 / apply_rules 重载规则文件"},
             "_timeout": {"type": "number", "description": "超时秒数，1~600，缺省 40"},
             **_CONFIRM_PROP,
         }, ("action",))),

    # ---------- 模型生命周期 / 场景（语义化封装，避免 AI 用 pf_run_command 拼错参数） ----------
    Tool("pf_model_load",
         "加载本地模型并启动推理服务（llama.cpp router）。成功后 127.0.0.1:<port>/v1 可调用。"
         "会占用显存/内存，加载大模型可能耗时数十秒。有副作用，必须确认。",
         "POST", "/api/command", risk="write",
         schema=_obj({
             "model": {"type": "string",
                       "description": "模型 preset 名，如 Qwen3-8B / Qwen3-14B / Heita；省略用默认"},
             "port": {"type": "integer", "description": "推理服务端口，缺省 8081"},
             "timeout_sec": {"type": "integer",
                             "description": "内核等待模型就绪的秒数，缺省 180；显存小、模型大就给足"},
             "warm": {"type": "boolean",
                      "description": "缺省 true：拉起 router 后再发一次极短请求，把模型真正读进显存。"
                                     "关掉则只起 router，第一次推理会自己等十几秒"},
             "_timeout": {"type": "number", "description": "本次调用超时秒数，缺省 300"},
             **_CONFIRM_PROP,
         })),
    Tool("pf_model_unload", "停止推理服务并释放它占用的显存。有副作用，必须确认。",
         "POST", "/api/command", risk="write",
         schema=_obj({
             "_timeout": {"type": "number", "description": "超时秒数，缺省 60"},
             **_CONFIRM_PROP,
         })),
    Tool("pf_scene_apply",
         "套用一个场景预设，一次性把电源计划、优先级策略等调到该场景的样子。"
         "场景名先用 pf_scenes 查。有副作用，必须确认。",
         "POST", "/api/command", risk="write",
         schema=_obj({
             "scene": {"type": "string", "description": "场景名，如 gaming / inference / relax"},
             "_timeout": {"type": "number", "description": "超时秒数，缺省 90"},
             **_CONFIRM_PROP,
         }, ("scene",))),
    Tool("pf_bench",
         "本机模型推理基准：同一 prompt 跑 N 轮，量 tokens/s 与耗时。"
         "调完推理参数（gpu layers / ctx / batch）用它前后对比，才知道是不是真快了。"
         "会真跑推理、耗时数秒到数十秒，必须确认。",
         "POST", "/api/bench", risk="write",
         schema=_obj({
             "port": {"type": "integer", "description": "模型端口；不填自动探测"},
             "model": {"type": "string", "description": "模型名；不填用该端口第一个"},
             "prompt": {"type": "string", "description": "缺省用固定短句，便于横向对比"},
             "runs": {"type": "integer", "description": "轮数 1~10，缺省 3"},
             "max_tokens": {"type": "integer", "description": "每轮生成上限，缺省 128"},
             "warmup": {"type": "boolean",
                        "description": "是否先热身一轮（缺省 true）。关掉会把冷启动混进吞吐"},
             "_timeout": {"type": "number", "description": "单轮超时秒数，缺省 240"},
             **_CONFIRM_PROP,
         })),
    Tool("pf_gpu_contention",
         "查本机 GPU 是否被别的进程/驱动复位污染：显存占用、CUDA 计算进程、"
         "显卡驱动复位事件（nvlddmkm 153）、功耗与频率。"
         "跑基准或排查「同配置吞吐差很多」之前先调它，避免拿脏数据做判断。只读。",
         "GET", "/api/gpu-contention", risk="read",
         schema=_obj({
             "window_min": {"type": "integer",
                            "description": "回看多少分钟内的驱动复位事件，缺省 120"},
             "include_events": {"type": "boolean",
                                "description": "是否查 Windows 事件日志（慢约 1~2s），缺省 true"},
         }), query_keys=("window_min", "include_events")),
    Tool("pf_cluster_plan",
         "多设备算力融合的『均级调度』账本：输入每台设备的实测算力分（同一基准，如 decode tok/s），"
         "返回统一等级 U=平均分、各设备的等级倍率、应分工作份额（water-filling）、谁该被补/谁在供血"
         "（缺口与盈余守恒）。纯计算，不联网、不读文件、无副作用。",
         "POST", "/api/cluster/plan", risk="read",
         schema=_obj({
             "devices": {"type": "array", "items": {"type": "object"},
                         "description": "设备列表 [{name, score}]，score 为实测算力且 > 0"},
             "drop_below": {"type": "number",
                            "description": "可选 0~1：score 低于 当前平均分×该系数的设备剔除出池（建议 0.2 起试），缺省 0 不剔除"},
         }, ("devices",))),
    Tool("pf_cluster_route",
         "多设备路由：按『最早完成时间』给候选节点排序（排队 + prefill + decode）并给出 best 节点。"
         "输入每台节点的实测算力、可选 prefill 速度与排队秒数，以及本次 prompt/max_tokens。纯计算，无副作用。",
         "POST", "/api/cluster/route", risk="read",
         schema=_obj({
             "nodes": {"type": "array", "items": {"type": "object"},
                       "description": "节点列表 [{name, score, prefill_tps?, queue_sec?}]；score 为 decode tok/s"},
             "prompt_tokens": {"type": "number", "description": "本次 prompt token 数，缺省 0"},
             "max_tokens": {"type": "number", "description": "本次最多生成 token 数，缺省 128"},
         }, ("nodes",))),
    Tool("pf_cluster_status",
         "读取多设备集群节点表 cluster-peers.json 并返回均级账本（level/aggregate/缺口盈余/份额）。"
         "只读本机文件，不联网、不依赖应用在跑。",
         "GET", "/api/cluster/status", risk="read"),
    Tool("pf_cluster_bench",
         "给 cluster-peers.json 里每台设备节点跑一次小基准（同 prompt 两请求差分测 decode/prefill 速度），"
         "把实测值写回 score/prefill_tps 并返回最新均级账本。会发 HTTP 请求并改本机文件，必须确认。",
         "POST", "/api/cluster/bench", risk="write",
         schema=_obj({
             "prompt": {"type": "string", "description": "基准提示词，可省略"},
             "max_tokens": {"type": "integer", "description": "每台生成 token 上限，缺省 48（≥8）"},
             "timeout": {"type": "number", "description": "单次 HTTP 超时秒数，缺省 120"},
             **_CONFIRM_PROP,
         })),
    Tool("pf_model_ensure",
         "幂等地保证「本地模型服务在跑 + 模型已驻留」，返回可直接用的 endpoint。"
         "已就绪时立刻返回（不重复加载），没起来才拉起并预热。"
         "适合每次会话开头调用一次，替代每次冷启动等十几秒。会启动进程，必须确认。",
         "POST", "/api/model-ensure", risk="write",
         schema=_obj({
             "port": {"type": "integer", "description": "期望端口，缺省 18090"},
             "model": {"type": "string", "description": "模型名，缺省 Qwen3-8B"},
             "warm": {"type": "boolean", "description": "是否预热让权重真进显存，缺省 true"},
             "_timeout": {"type": "number", "description": "超时秒数，缺省 300"},
             **_CONFIRM_PROP,
         })),
)

TOOL_BY_NAME = {t.name: t for t in TOOLS}

# 这些工具一律直连内核总线：内核才是唯一能干的，应用层只是转发器，
# 而转发器的动作白名单编译在 exe 里，改源码不重打包不生效。
# 值不为空时用它覆盖 payload.action（工具名与动作名不同名的情况）。
_DIRECT_ACTION = {
    "pf_rules_control": "",          # action 由调用方传，不覆盖
    "pf_model_load": "start_router",
    "pf_model_unload": "stop_router",
    "pf_scene_apply": "apply_scene",
}

# ---------------------------------------------------------------- 运行策略

def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Policy:
    """运行策略：决定暴露哪些能力。可用环境变量或构造参数覆盖，便于测试。"""
    allow_write: bool = field(default_factory=lambda: _flag("POWERFOCUS_MCP_ALLOW_WRITE"))
    allow_install: bool = field(default_factory=lambda: _flag("POWERFOCUS_MCP_ALLOW_INSTALL"))
    root: str | None = field(default_factory=lambda: os.environ.get("POWERFOCUS_ROOT"))
    port: int | None = field(default_factory=lambda: (
        int(os.environ["POWERFOCUS_MCP_PORT"])
        if os.environ.get("POWERFOCUS_MCP_PORT", "").isdigit() else None))
    token: str | None = field(default_factory=lambda: os.environ.get("POWERFOCUS_MCP_TOKEN"))

    def permits(self, tool: Tool) -> bool:
        if tool.risk == "read":
            return True
        if tool.risk == "dangerous":
            return self.allow_write and self.allow_install
        return self.allow_write


def visible_tools(policy: Policy) -> list[Tool]:
    """确定性顺序：按工具名排序，保证列表结果可缓存（2026-07-28 要求）。"""
    return sorted((t for t in TOOLS if policy.permits(t)), key=lambda t: t.name)


def tool_descriptor(t: Tool) -> dict:
    return {"name": t.name, "description": t.description, "inputSchema": t.schema}


# ---------------------------------------------------------------- 本机连接

class Runtime:
    """持有端口/令牌发现与 HTTP 调用；不持有协议会话状态。"""

    PORT_RANGE = range(18080, 18120)
    CACHE_TTL = 30.0
    PREVIEW_TTL = 120.0  # 预览缓存与 nonce 语义独立，不复用 NONCE_TTL

    def __init__(self, policy: Policy):
        self.policy = policy
        self._port: int | None = None
        self._port_ts = 0.0
        self._token: str | None = None
        self._token_ts = 0.0
        # 应用层显式句柄（2026-07-28 允许）：nonce -> (工具名, 参数摘要, 过期时间)
        self._nonces: dict[str, tuple[str, str, float]] = {}
        # dry_run 预览只留内存、绝不落盘，保证零状态变更
        self._preview_cache: dict[int, tuple[str, float]] = {}
        self.call_api: Callable[..., dict] | None = None  # 测试注入点
        self._direct: Any = None   # 懒解析：DirectKernel | False（不可用）
        self.last_channel: str = "unknown"  # http | direct，供审计与 health 展示

    # -- 一次性确认：绑定工具与参数摘要，用后即失效 --
    @staticmethod
    def args_digest(tool_name: str, args: dict) -> str:
        """确认指纹：绑定"要做什么"，不绑定"等多久"。

        下划线开头的是执行参数（_timeout / _mcp_confirm），不改变操作内容，
        因此不计入指纹；否则调用方在确认时补个超时就会被判成"参数变了"。
        实测踩过：pf_model_load 首次不传 _timeout、确认时传了，导致 nonce 不匹配。
        """
        body = {k: v for k, v in (args or {}).items() if not str(k).startswith("_")}
        raw = json.dumps({"tool": tool_name, "args": body},
                         sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _gc_nonces(self) -> None:
        now = time.time()
        for k in [k for k, v in self._nonces.items() if v[2] < now]:
            self._nonces.pop(k, None)

    def mint_nonce(self, tool_name: str, digest: str) -> str:
        self._gc_nonces()
        nonce = secrets.token_urlsafe(18)
        self._nonces[nonce] = (tool_name, digest, time.time() + NONCE_TTL)
        return nonce

    def consume_nonce(self, nonce: str, tool_name: str, digest: str) -> tuple[bool, str]:
        self._gc_nonces()
        ent = self._nonces.pop(nonce, None)
        if ent is None:
            return False, "确认 nonce 无效或已被使用"
        t, d, exp = ent
        if exp < time.time():
            return False, "确认 nonce 已过期"
        if t != tool_name or d != digest:
            return False, "确认 nonce 与本次操作不匹配"
        return True, ""

    # -- 端口：/api/health 豁免认证，用它确认「这就是 PowerFocus」 --
    def port(self) -> int:
        if self.policy.port:
            return self.policy.port
        now = time.time()
        if self._port and now - self._port_ts < self.CACHE_TTL:
            return self._port
        for p in self.PORT_RANGE:
            try:
                c = http.client.HTTPConnection("127.0.0.1", p, timeout=0.2)
                c.request("GET", "/api/health")
                r = c.getresponse()
                body = r.read().decode("utf-8", "replace")
                c.close()
                if r.status == 200 and json.loads(body).get("app") == "ok":
                    self._port, self._port_ts = p, now
                    return p
            except Exception:
                continue
        raise RuntimeError("未发现运行中的 PowerFocus 服务（18080~18119 均无 /api/health）。请先启动桌面应用。")

    # -- 令牌：优先环境变量，其次按与后端一致的规则找 stable 内核目录 --
    def token(self) -> str:
        if self.policy.token:
            return self.policy.token
        now = time.time()
        if self._token and now - self._token_ts < self.CACHE_TTL:
            return self._token
        for cand in self._token_candidates():
            try:
                tok = cand.read_text(encoding="utf-8-sig").strip()
                if tok:
                    self._token, self._token_ts = tok, now
                    return tok
            except OSError:
                continue
        raise RuntimeError("未找到本机令牌。请设置 POWERFOCUS_MCP_TOKEN，或设置 POWERFOCUS_ROOT 指向应用目录。")

    def _token_candidates(self) -> list[Path]:
        roots: list[Path] = []
        if self.policy.root:
            roots.append(Path(self.policy.root))
        else:
            here = Path(__file__).resolve()
            for parent in here.parents:
                if (parent / "versions").is_dir():
                    roots.append(parent)
                    break
            la = os.environ.get("LOCALAPPDATA")
            if la:
                roots.append(Path(la) / "PowerFocus")
        cands: list[Path] = []
        # 0.11.0 起 HTTP 令牌与内核授权令牌解耦：优先只用 HTTP 令牌，
        # 绝不把内核授权令牌交给 AI 客户端；旧版本应用才回退到 .auth_token。
        la = os.environ.get("LOCALAPPDATA")
        if la:
            cands.append(Path(la) / "PowerFocus" / "http.token")
        for root in roots:
            vers = root / "versions"
            if vers.is_dir():
                stable, others = [], []
                for d in sorted(vers.glob("v*"), key=lambda x: x.name, reverse=True):
                    if not d.is_dir():
                        continue
                    try:
                        mf = json.loads((d / "MANIFEST.json").read_text(encoding="utf-8-sig"))
                        stage = mf.get("stage")
                    except Exception:
                        stage = "dev"
                    (stable if stage == "stable" else others).append(d)
                cands.extend(d / ".auth_token" for d in stable + others)
            cands.append(root / ".auth_token")
        return cands

    # -- 统一 HTTP 调用 --
    def api(self, method: str, path: str, payload: dict | None = None,
            query: dict | None = None, timeout: float = 15.0) -> dict:
        if self.call_api is not None:
            return self.call_api(method, path, payload, query, timeout)
        try:
            data = self._api_http(method, path, payload, query, timeout)
            self.last_channel = "http"
            return data
        except (RuntimeError, OSError) as e:
            # 应用没跑不是死路：核心调度能力可以直连内核文件总线。
            # OSError 覆盖“端口探测到了但进程刚好退出”的连接拒绝；
            # RuntimeError 只接管“找不到服务”，其它错误照旧上抛。
            if isinstance(e, RuntimeError) and "未发现运行中的" not in str(e):
                raise
            data = self._api_direct(method, path, payload, query, timeout)
            self.last_channel = "direct"
            return data

    def command_direct(self, payload: dict, timeout: float = 60.0) -> dict:
        """直连内核总线，绕过应用层白名单。

        规则引擎、模型 router、场景应用这些能力本身就在内核里跑，应用层只是
        转发器；而转发器的动作白名单是编译进 exe 的，改了源码不重新打包不生效。
        直连没有这个中间层。

        失败时额外给一个 error 字段：AI 客户端只看 ok=false 不知道原因，
        还得猜是哪个字段，统一放 error 里更好读。
        """
        d = self.direct()
        if d is None:
            raise RuntimeError(
                "找不到本机内核目录（versions/）。这条命令必须有内核在运行，"
                "请启动 电脑算力调度中心 或设置 POWERFOCUS_ROOT。")
        cmd = {k: v for k, v in payload.items() if not k.startswith("_")}
        ok, text = d.call(cmd, timeout=timeout)
        self.last_channel = "direct"
        out = {"ok": bool(ok), "text": text, "channel": "direct"}
        if not ok:
            out["error"] = (text or "内核未返回原因").strip()[:800]
        return out

    def direct(self):
        """懒解析直连内核；解析不到返回 None（说明没装内核或路径不对）。"""
        if self._direct is None:
            try:
                self._direct = direct_bus.DirectKernel.discover(self.policy.root)
            except Exception:
                self._direct = False
        return self._direct or None

    def _api_direct(self, method: str, path: str, payload: dict | None,
                    query: dict | None, timeout: float) -> dict:
        """无 GUI 通道：把 REST 语义映射成内核总线命令。

        只有能一对一映射到内核 action 的能力才放行；应用侧的后台采样、
        安全扫描、模型路由等功能在直连模式下明确回报不可用，而不是假装成功。
        """
        d = self.direct()
        if d is None:
            raise RuntimeError(
                "既没有运行中的 PowerFocus 服务，也没找到本机内核目录（versions/）。"
                "请设置 POWERFOCUS_ROOT 指向 PowerFocus 安装目录。")

        if path == "/api/health":
            alive = d.alive()
            return {"app": "ok", "name": "PowerFocus", "channel": "direct",
                    "version": APP_VERSION, "kernel_version": d.kernel.name,
                    "kernel_alive": alive, "ready": alive, "frozen": False,
                    "port": None, "note": "直连内核模式（桌面应用未运行）"}

        if path == "/api/snapshot":
            return d.status(timeout=timeout)

        if path == "/api/scenes":
            return {"scenes": d.scenes()}

        if path == "/api/processes":
            items = d.processes()
            q = str((query or {}).get("q") or "").strip().lower()
            if q:
                items = [i for i in items
                         if q in str(i.get("name", "")).lower() or q == str(i.get("pid"))]
            return {"items": items, "count": len(items), "channel": "direct"}

        if path == "/api/train/status":
            pid = (query or {}).get("pid") or (payload or {}).get("pid")
            try:
                pid_v = int(pid) if pid else None
            except (TypeError, ValueError):
                pid_v = None
            recs = train.status(pid_v)
            return {"ok": True, "records": recs, "count": len(recs), "channel": "direct"}

        if path == "/api/train/takeover":
            body = dict(payload or {})
            mode = str(body.get("mode") or "dry_run")
            try:
                pid = int(body.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            if pid <= 0:
                return {"ok": False, "code": "PARAM_MISMATCH",
                        "message": "直连模式需要 pid（handle 只在应用内有效）"}
            name = train.proc_name(d.processes(limit=400), pid)
            if not name:
                return {"ok": False, "code": "NO_MATCH",
                        "message": "未找到目标进程 PID %d，请先用 pf_processes 确认" % pid}

            def kc(action, **kw):
                cmd = {"action": action}
                cmd.update({k: v for k, v in kw.items() if k != "timeout"})
                return d.call(cmd, timeout=float(kw.get("timeout") or 60.0))

            if mode == "release":
                r = train.release(kc, pid)
                r["mode"] = "release"
                r["channel"] = "direct"
                return r

            profile = str(body.get("profile") or "max")
            if profile not in train.PROFILES:
                return {"ok": False, "code": "PARAM_MISMATCH",
                        "message": "档位必须是 %s 之一" % "/".join(train.PROFILES)}
            level = train.authorized_level(d.kernel, name)
            if mode == "dry_run":
                return {"ok": True, "mode": "dry_run", "code": "OK", "pid": pid, "name": name,
                        "profile": profile, "authorized": level,
                        "plan": [{"step": k, "detail": v}
                                 for k, v in train.plan(pid, name, profile, level)],
                        "channel": "direct"}
            if mode != "apply":
                return {"ok": False, "code": "PARAM_MISMATCH",
                        "message": "mode 必须是 dry_run / apply / release"}
            rec = train.apply(kc, pid, name, profile, level)
            return {"ok": True, "mode": "apply", "code": "OK", "data": rec, "channel": "direct"}

        if path == "/api/command":
            cmd = dict(payload or {})
            tmo = float(cmd.pop("_timeout", 0) or timeout)
            ok, text = d.call(cmd, timeout=tmo)
            return {"ok": ok, "text": text, "channel": "direct"}

        raise RuntimeError(
            "「%s」只有桌面应用在运行时才可用（依赖后台采样/扫描/路由状态）。"
            "直连可用的只读工具：pf_health、pf_snapshot、pf_scenes、pf_processes、"
            "pf_rules_list、pf_train_status、pf_cluster_plan、pf_cluster_route、"
            "pf_cluster_status、pf_gpu_contention。"
            "要放开全部能力，请先启动 PowerFocus 桌面程序。" % path)

    def _api_http(self, method: str, path: str, payload: dict | None = None,
                  query: dict | None = None, timeout: float = 15.0) -> dict:
        if query:
            from urllib.parse import urlencode
            path = path + "?" + urlencode({k: v for k, v in query.items() if v not in (None, "")})
        headers = {"X-PF-Token": self.token()}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        c = http.client.HTTPConnection("127.0.0.1", self.port(), timeout=timeout)
        try:
            c.request(method, path, body=body, headers=headers)
            r = c.getresponse()
            raw = r.read().decode("utf-8", "replace")
            status = r.status
        finally:
            c.close()
        try:
            data = json.loads(raw) if raw.strip() else {}
        except ValueError:
            data = {"raw": raw[:2000]}
        if status >= 400:
            # 不把后端原始错误全文回给 AI，避免泄露本机路径
            msg = data.get("detail") if isinstance(data, dict) else None
            return {"__http_error__": True, "status": status,
                    "message": str(msg) if msg else "后端请求失败"}
        return data

    # -- 训练接管状态：落盘 state.json + 独立 .lock 文件上的进程级独占锁 --
    @staticmethod
    def _takeover_state_path() -> Path:
        base = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or ".") / "PowerFocus" / "mcp" / "takeover"
        return base / "state.json"

    @staticmethod
    def _takeover_state_load() -> dict:
        try:
            return json.loads(Runtime._takeover_state_path().read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return {"active_handle": None, "records": {}}

    @staticmethod
    def _takeover_state_save(state: dict) -> None:
        p = Runtime._takeover_state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)  # 原子替换：进程中途崩溃也不会留下半截 JSON

    @staticmethod
    @contextmanager
    def _takeover_lock():
        # 锁独立 .lock 文件而非 state.json 本体：state 会被 os.replace 换掉 inode，
        # 锁本体文件将随替换失效；.lock 文件稳定，且随进程崩溃由 OS 自动释放。
        import msvcrt  # Windows 标准库，延迟导入以免非 Windows 环境加载本模块失败
        p = Runtime._takeover_state_path().with_name("state.json.lock")
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(p), os.O_CREAT | os.O_RDWR)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            raise
        try:
            yield
        finally:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            finally:
                os.close(fd)

    def _memguard_state(self) -> dict:
        # 守护脚本把 state 写在自身目录（mem-guard.ps1:39），即 <root>/versions/v0.13/；
        # root 探测顺序沿用 _token_candidates，实测 LOCALAPPDATA 下并无此文件。
        roots: list[Path] = []
        if self.policy.root:
            roots.append(Path(self.policy.root))
        else:
            here = Path(__file__).resolve()
            for parent in here.parents:
                if (parent / "versions").is_dir():
                    roots.append(parent)
                    break
            la = os.environ.get("LOCALAPPDATA")
            if la:
                roots.append(Path(la) / "PowerFocus")
        for root in roots:
            p = root / "versions" / "v0.13" / "mem-guard.state.json"
            try:
                return json.loads(p.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
        return {}

    def _guard_alive(self, now: float | None = None) -> bool:
        """判活：时间戳只有 HH:MM:SS，按当天日期还原后看是否落在 30 秒窗口内。"""
        ts = self._memguard_state().get("ts")
        if not isinstance(ts, str):
            return False
        parts = ts.split(":")
        if len(parts) != 3:
            return False
        try:
            hh, mm, ss = (int(x) for x in parts)
        except ValueError:
            return False
        now = time.time() if now is None else now
        lt = time.localtime(now)
        try:
            stamp = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, ss, 0, 0, -1))
        except (OverflowError, ValueError):
            return False
        return 0 <= now - stamp < 30

    # -- dry_run 预览缓存：仅内存，绝不落盘 --
    @staticmethod
    def _preview_digest(pid: int, profile: str, guard: bool) -> str:
        return hashlib.sha256(f"{pid}|{profile}|{guard}".encode("utf-8")).hexdigest()

    def _preview_put(self, pid: int, profile: str, guard: bool) -> None:
        self._preview_cache[pid] = (self._preview_digest(pid, profile, guard), time.time())

    def _preview_get(self, pid: int, profile: str, guard: bool) -> bool:
        ent = self._preview_cache.get(pid)
        if ent is None:
            return False
        digest, ts = ent
        return digest == self._preview_digest(pid, profile, guard) and time.time() - ts <= self.PREVIEW_TTL


# ---------------------------------------------------------------- 审计

def _audit_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or ".") / "PowerFocus" / "mcp"
    return base / "audit.jsonl"


def _audit(tool: str, risk: str, args: dict, ok: bool, latency_ms: int, note: str = "") -> None:
    """只记录参数键名，绝不记录参数值、令牌或用户输入内容。"""
    try:
        p = _audit_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tool": tool, "risk": risk, "ok": ok,
            "arg_keys": sorted(str(k) for k in (args or {}).keys()),
            "latency_ms": latency_ms, "note": note,
        }
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass  # 审计失败不阻断工具调用


# ---------------------------------------------------------------- 参数校验

def _validate(t: Tool, args: dict) -> str | None:
    if not isinstance(args, dict):
        return "arguments 必须是对象"
    for key in t.schema.get("required", []):
        if key not in args or args[key] in (None, ""):
            return "缺少必填参数: %s" % key
    for key, spec in t.schema.get("properties", {}).items():
        if key not in args:
            continue
        want, got = spec.get("type"), args[key]
        ok = {
            "string": lambda v: isinstance(v, str),
            "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
            "boolean": lambda v: isinstance(v, bool),
            "array": lambda v: isinstance(v, list),
            "object": lambda v: isinstance(v, dict),
        }.get(want, lambda v: True)(got)
        if not ok:
            return "参数 %s 类型应为 %s" % (key, want)
        if "enum" in spec and got not in spec["enum"]:
            return "参数 %s 不在允许范围: %s" % (key, ", ".join(map(str, spec["enum"])))
    return None


# ---------------------------------------------------------------- JSON-RPC

def _ok(msg_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _err(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _tool_text(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


def _tool_result(msg_id: Any, data: Any, is_error: bool = False) -> dict:
    return _ok(msg_id, {"content": [{"type": "text", "text": _tool_text(data)}],
                        "isError": bool(is_error)})


def _extract_confirm(args: dict, params: dict) -> str | None:
    """兼容两种重试方式：简单客户端用 arguments._mcp_confirm，
    2026-07-28 客户端用 MRTR 的 inputResponses。"""
    v = args.get("_mcp_confirm")
    if isinstance(v, str) and v:
        return v
    ir = (params or {}).get("inputResponses")
    if isinstance(ir, dict):
        for k in ("confirm", "_mcp_confirm", "nonce"):
            val = ir.get(k)
            if isinstance(val, str) and val:
                return val
    if isinstance(ir, list):
        for item in ir:
            if isinstance(item, dict):
                val = item.get("value") or item.get("response")
                if isinstance(val, str) and val:
                    return val
    return None


def execute_tool(msg_id: Any, t: Tool, args: dict, policy: Policy, rt: Runtime,
                 params: dict | None = None) -> dict:
    """执行一条工具。写操作在这里做一次性确认，不依赖任何协议会话状态。"""
    started = time.time()
    bad = _validate(t, args)
    if bad:
        return _err(msg_id, -32602, bad)

    # 「声明即白名单」：只转发 inputSchema 显式声明的键，
    # 杜绝 token / idempotency_id / _raw 等字段从 AI 侧注入后端命令。
    allowed = set(t.schema.get("properties", {}).keys())
    clean = {k: v for k, v in args.items() if k in allowed and k != "_mcp_confirm"}

    if t.risk != "read":
        if not policy.permits(t):
            _audit(t.name, t.risk, args, False, 0, "policy_denied")
            return _tool_result(msg_id, {
                "ok": False,
                "error": "该能力未启用。只读是默认策略；如需开放写操作，请在 MCP 客户端配置里设置 "
                         "POWERFOCUS_MCP_ALLOW_WRITE=1（安装类另需 POWERFOCUS_MCP_ALLOW_INSTALL=1）。",
            }, True)

        digest = rt.args_digest(t.name, clean)
        confirm = _extract_confirm(args, params or {})
        if not confirm:
            nonce = rt.mint_nonce(t.name, digest)
            _audit(t.name, t.risk, args, False, 0, "nonce_issued")
            text = (
                "执行 %s 会修改本机状态，需要一次性确认。\n"
                "请在 %d 秒内用相同的 arguments 重试，并附加 "
                "arguments._mcp_confirm = \"%s\"（或按 2026-07-28 规范放进 inputResponses）。\n"
                "该 nonce 绑定本工具与本次参数，用后即失效。"
                % (t.name, int(NONCE_TTL), nonce)
            )
            return _ok(msg_id, {
                "resultType": "input_required",
                "requests": [{"id": "confirm", "type": "boolean",
                              "prompt": "确认执行 %s？" % t.name}],
                "confirm": {"nonce": nonce, "expiresInSec": int(NONCE_TTL),
                            "field": "_mcp_confirm"},
                "content": [{"type": "text", "text": text}],
                "isError": False,
            })
        ok, why = rt.consume_nonce(confirm, t.name, digest)
        if not ok:
            _audit(t.name, t.risk, args, False, 0, "nonce_rejected")
            return _tool_result(msg_id, {"ok": False, "error": why}, True)

    query = {k: clean.pop(k) for k in t.query_keys if k in clean}
    payload = clean if t.http_method == "POST" else None

    try:
        # 规则/模型/场景一律直连内核：这些能力本身跑在内核里，应用层只是转发器，
        # 而转发器的白名单是编译进 exe 的（改源码不重启/不重打包不生效）。
        # 实测：应用在跑时走 HTTP 会被 exe 内旧白名单拦成 400，直连不受影响。
        if t.name == "pf_chat" and str((payload or {}).get("target") or "") == "local":
            # 本地推理由 MCP 自己做：探测端口 + 直连 /v1，不走应用层的 /api/chat
            data = _execute_local_chat(msg_id, payload or {}, rt.policy)
        elif t.name == "pf_bench":
            data = _execute_bench(msg_id, payload or {}, rt.policy)
        elif t.name == "pf_gpu_contention":
            data = _execute_contention(msg_id, query, rt.policy)
        elif t.name == "pf_model_ensure":
            data = _execute_model_ensure(msg_id, payload or {}, rt)
        elif t.name == "pf_cluster_plan":
            data = _execute_cluster_plan(msg_id, payload or {})
        elif t.name == "pf_cluster_route":
            data = _execute_cluster_route(msg_id, payload or {})
        elif t.name == "pf_cluster_status":
            data = _execute_cluster_status(msg_id, args, rt.policy)
        elif t.name == "pf_cluster_bench":
            data = _execute_cluster_bench(msg_id, payload or {}, rt.policy)
        elif t.name in _DIRECT_ACTION:
            _p = dict(payload or {})
            _act = _DIRECT_ACTION[t.name]
            if _act:
                _p["action"] = _act
            if t.name == "pf_model_load":
                # 内核默认只等 60s，8B 以上模型经常不够；给了就用调用方的
                _p.setdefault("timeout_sec", 180)
            _to = float(args.get("_timeout") or (300.0 if t.name == "pf_model_load" else 60.0))
            data = rt.command_direct(_p, timeout=_to)
            if t.name in ("pf_model_load", "pf_model_unload"):
                # 模型的起停会让"哪些端口在服务"这个事实立刻改变，
                # 缓存不清就会拿旧答案骗调用方。
                _PROBE_CACHE.clear()
            if t.name == "pf_model_load" and data.get("ok"):
                # 内核只回"起来了"，不告诉调用方该连哪里。AI 不点界面，
                # 拿不到地址就只能猜，猜错就是一次失败调用，所以这里补齐。
                _pn = int(_p.get("port") or 8081)
                data["endpoint"] = "http://127.0.0.1:%d/v1" % _pn
                data["api_key_file"] = str(Path(rt.policy.root or ".") / ".model_key")
                data["next"] = ("对话直接用 pf_chat(target=local)；"
                                "raw HTTP 需带 Authorization: Bearer <api_key_file 内容>")
                # router 是懒加载的，不预热的话第一次推理要自己等十几秒
                if (payload or {}).get("warm", True):
                    _wr = _warm_model(direct_bus.resolve_root(rt.policy.root) or rt.policy.root,
                                      _pn, (payload or {}).get("model"), timeout=_to)
                    data["resident"] = _wr.get("resident", False)
                    if "warmup_sec" in _wr:
                        data["warmup_sec"] = _wr["warmup_sec"]
                    if _wr.get("error"):
                        data["warmup_error"] = _wr["error"]
        else:
            data = rt.api(t.http_method, t.path, payload=payload, query=query or None)
        is_error = bool(data.get("__http_error__")) or (isinstance(data, dict) and data.get("ok") is False)
        _audit(t.name, t.risk, args, not is_error, int((time.time() - started) * 1000),
               "http_error" if is_error else "")
        return _tool_result(msg_id, data, is_error)
    except Exception as e:
        _audit(t.name, t.risk, args, False, int((time.time() - started) * 1000), type(e).__name__)
        return _tool_result(msg_id, {"ok": False, "error": str(e)}, True)


# ---------------------------------------------------------------- 训练接管执行器

_TAKEOVER_PROFILES = {
    "max": ("High", "High"),
    "balanced": ("AboveNormal", "Normal"),
    "eco": ("Normal", "Low"),
}

_TAKEOVER_MSG = {
    "INPUT_REQUIRED": "执行接管会修改本机状态，需在120秒内用相同参数附加_mcp_confirm重试",
    "POLICY_DENIED": "写能力未启用，请设置 POWERFOCUS_MCP_ALLOW_WRITE=1",
    "NONCE_INVALID": "确认nonce无效/过期/与本次参数不匹配，请重新获取",
    "PARAM_MISMATCH": "apply参数与dry_run预览不一致(pid/profile/guard)，请重新dry_run",
    "NO_MATCH": "未找到目标进程PID {pid}，请先用pf_processes确认",
    "ALREADY_TAKEN": "已有接管句柄{handle}处于激活中，请先释放",
    "TARGET_EXITED": "目标进程PID {pid}已退出，接管已终止",
    "SERVICE_OFFLINE": "未发现运行中的PowerFocus服务(18080~18119)，请先启动桌面应用",
    "PARTIAL_FAILURE": "部分动作失败，已尽力补偿，详见applied[]/failed[]",
    "ERROR": "内部错误（不泄露本机路径）",
}


def _takeover_out(msg_id: Any, mode: str, code: str, data: dict | None = None,
                  message: str | None = None) -> dict:
    return _ok(msg_id, {"ok": code == "OK", "mode": mode, "code": code,
                        "message": message if message is not None else _TAKEOVER_MSG.get(code, "OK"),
                        "data": data or {}})


def _takeover_match_pid(data: dict, pid: int) -> str | None:
    items = data.get("items", []) if isinstance(data, dict) else []
    for it in items:
        if isinstance(it, dict) and str(it.get("pid")) == str(pid):
            return str(it.get("name") or "")
    return None


def _takeover_plan(pid: int, name: str, profile: str, guard: bool) -> list[dict]:
    pri, io_pri = _TAKEOVER_PROFILES[profile]
    steps = [
        ("focus", {"pid": pid}, "精确锁定目标进程"),
        ("set_priority", {"pid": pid, "priority": pri}, "调整进程优先级"),
        ("trim_memory", {"exclude_target": name}, "回收非目标进程内存"),
        ("set_io_priority", {"pid": pid, "priority": io_pri}, "调整 IO 优先级"),
        ("set_net_qos", {"process_name": name, "rate_mbps": 0}, "解除网络限速"),
    ]
    if guard:
        steps.append(("mem_guard", {"op": "start"}, "启动内存守卫让路"))
    return [{"action": a, "params": p, "effect": e} for a, p, e in steps]


def _takeover_baseline(pid: int, name: str) -> dict:
    # 后端不提供进程原优先级/限速查询，按 Windows 默认基线恢复
    return {"pid": pid, "process_name": name, "priority": "Normal",
            "io_priority": "Normal", "net_rate_mbps": 0,
            "guard_running": False, "focused": False}


def _takeover_reverse(action: str, baseline: dict, name: str) -> dict | None:
    return {
        "focus": {"action": "unfocus", "pid": baseline.get("pid")},
        "set_priority": {"action": "set_priority", "pid": baseline.get("pid"),
                         "priority": baseline.get("priority", "Normal")},
        "trim_memory": None,  # 内存回收不可逆，明确不恢复
        "set_io_priority": {"action": "set_io_priority", "pid": baseline.get("pid"),
                            "priority": baseline.get("io_priority", "Normal")},
        "set_net_qos": {"action": "set_net_qos", "process_name": name, "rate_mbps": 0},
        "mem_guard": {"action": "mem_guard", "op": "stop"},
    }.get(action)


def _takeover_bad(resp: Any) -> bool:
    # E-08：ok=True 仍可能是 text 以 ERROR: 开头的业务失败
    return (not isinstance(resp, dict) or resp.get("__http_error__")
            or resp.get("ok") is False
            or str(resp.get("text") or "").lstrip().startswith("ERROR:"))


def _takeover_preview(msg_id: Any, args: dict, rt: Runtime) -> dict:
    pid, profile = args["pid"], args.get("profile", "balanced")
    guard = args.get("guard", True)
    try:
        procs = rt.api("GET", "/api/processes", query={"q": str(pid)})
        rt.api("GET", "/api/snapshot")  # 只读基线，供测试断言前后快照一致
    except RuntimeError:
        return _takeover_out(msg_id, "dry_run", "SERVICE_OFFLINE")
    name = _takeover_match_pid(procs, pid)
    if not name:
        return _takeover_out(msg_id, "dry_run", "NO_MATCH",
                             message=_TAKEOVER_MSG["NO_MATCH"].format(pid=pid))
    rt._preview_put(pid, profile, guard)
    return _takeover_out(msg_id, "dry_run", "OK", {
        "pid": pid, "profile": profile,
        "plan": _takeover_plan(pid, name, profile, guard),
        "baseline": _takeover_baseline(pid, name),
        "estimated_effect": "目标进程 %s 将获得更高优先级、IO 优先、内存回收与网络不限速%s。"
                            % (name, "，并启用内存守卫" if guard else ""),
    })


def _takeover_apply(msg_id: Any, args: dict, rt: Runtime) -> dict:
    pid, profile = args["pid"], args.get("profile", "balanced")
    guard = args.get("guard", True)
    if not rt._preview_get(pid, profile, guard):
        return _takeover_out(msg_id, "apply", "PARAM_MISMATCH")
    try:
        procs = rt.api("GET", "/api/processes", query={"q": str(pid)})
    except RuntimeError:
        return _takeover_out(msg_id, "apply", "SERVICE_OFFLINE")
    name = _takeover_match_pid(procs, pid)
    if not name:
        # 预览命中过、此刻却找不到：目标在两步之间退出
        return _takeover_out(msg_id, "apply", "TARGET_EXITED",
                             message=_TAKEOVER_MSG["TARGET_EXITED"].format(pid=pid))
    state = rt._takeover_state_load()
    if state.get("active_handle"):
        return _takeover_out(msg_id, "apply", "ALREADY_TAKEN",
                             message=_TAKEOVER_MSG["ALREADY_TAKEN"].format(handle=state["active_handle"]))
    lock = rt._takeover_lock()
    try:
        lock.__enter__()
    except OSError:
        return _takeover_out(msg_id, "apply", "ALREADY_TAKEN",
                             message=_TAKEOVER_MSG["ALREADY_TAKEN"].format(handle="其他进程"))
    try:
        state = rt._takeover_state_load()
        if state.get("active_handle"):
            return _takeover_out(msg_id, "apply", "ALREADY_TAKEN",
                                 message=_TAKEOVER_MSG["ALREADY_TAKEN"].format(handle=state["active_handle"]))
        handle = secrets.token_urlsafe(18)
        baseline = _takeover_baseline(pid, name)
        applied: list[dict] = []
        failed: list[dict] = []
        for step in _takeover_plan(pid, name, profile, guard):
            action = step["action"]
            try:
                resp = rt.api("POST", "/api/command", payload={"action": action, **step["params"]})
            except Exception as e:
                failed.append({"action": action, "message": type(e).__name__})
                break
            text = str(resp.get("text") or "") if isinstance(resp, dict) else ""
            if _takeover_bad(resp):
                failed.append({"action": action, "message": text[:200] or "后端请求失败"})
                break
            applied.append({"action": action, "status": "ok", "message": text[:200]})
        if failed:
            for item in reversed(applied):
                rev = _takeover_reverse(item["action"], baseline, name)
                if rev:
                    try:
                        rt.api("POST", "/api/command", payload=rev)
                    except Exception:
                        pass  # best-effort 补偿：失败不覆盖原始失败原因
            return _takeover_out(msg_id, "apply", "PARTIAL_FAILURE",
                                 {"handle": handle, "pid": pid, "applied": applied, "failed": failed})
        started = time.strftime("%Y-%m-%dT%H:%M:%S")
        state["active_handle"] = handle
        state["records"][handle] = {
            "handle": handle, "pid": pid, "profile": profile, "guard": guard,
            "status": "active", "baseline": baseline, "applied": applied,
            "started_at": started, "command_line": name,
        }
        rt._takeover_state_save(state)
        return _takeover_out(msg_id, "apply", "OK", {
            "handle": handle, "pid": pid, "applied": applied, "failed": [],
            "guard": guard, "started_at": started,
        })
    except Exception:
        return _takeover_out(msg_id, "apply", "ERROR")
    finally:
        lock.__exit__(None, None, None)


def _takeover_release(msg_id: Any, args: dict, rt: Runtime) -> dict:
    handle = args["handle"]
    state = rt._takeover_state_load()
    rec = state.get("records", {}).get(handle)
    if rec is None or rec.get("status") == "released":
        return _takeover_out(msg_id, "release", "OK", {
            "handle": handle, "pid": (rec or {}).get("pid"), "reverted": [],
            "guard_stopped": False, "restored_baseline": (rec or {}).get("baseline") or {},
        })  # 重复 release 幂等
    baseline = rec.get("baseline") or _takeover_baseline(rec.get("pid"), "")
    name = rec.get("command_line") or ""
    reverted: list[dict] = []
    for item in reversed(rec.get("applied", [])):
        rev = _takeover_reverse(item.get("action"), baseline, name)
        if not rev:
            continue
        try:
            resp = rt.api("POST", "/api/command", payload=rev)
            status = "failed" if _takeover_bad(resp) else "ok"
        except Exception:
            status = "failed"
        reverted.append({"action": item.get("action"), "status": status})
    rec["status"] = "released"
    if state.get("active_handle") == handle:
        state["active_handle"] = None
    rt._takeover_state_save(state)
    return _takeover_out(msg_id, "release", "OK", {
        "handle": handle, "pid": rec.get("pid"), "reverted": reverted,
        "guard_stopped": any(r["action"] == "mem_guard" and r["status"] == "ok" for r in reverted),
        "restored_baseline": baseline,
    })


_LOCAL_CHAT_PORTS = (18090, 8081, 8080, 18091, 8082)


def _http_json(host: str, port: int, method: str, path: str, body: dict | None = None,
               headers: dict | None = None, timeout: float = 8.0):
    """极简 HTTP 调用：只用标准库，返回 (status, json_or_None, raw_text)。"""
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn.request(method, path, body=data, headers=hdrs)
        r = conn.getresponse()
        raw = r.read().decode("utf-8", "replace")
        try:
            js = json.loads(raw)
        except ValueError:
            js = None
        return r.status, js, raw
    finally:
        conn.close()


def _read_model_key(root) -> str:
    try:
        return (Path(root) / ".model_key").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


_PROBE_CACHE: dict = {}
_PROBE_TTL = 15.0


def _probe_model_servers(root, timeout: float = 2.5) -> list:
    """找出本机真正在服务模型的端口：必须带 key 还能列出模型才算数。

    为什么要探测而不是读配置：端口散在内核 LlamaPort（缺省 8080）、应用
    LLAMA_BASE（缺省 8080）、pf --port 三处，而 8080 这台机器上被 DeepSeek
    Harness 占着。AI 没法点界面改配置，只能按"谁能真的列出模型"来判断。

    两个性能坑（实测代价 6 s，已被下面两招削掉）：
      1. 顺序探测 5 个端口，8080 被别的服务占着时会一直等到超时；
      2. 同一次 ensure 里探两遍（自己一次、_warm_model 里再一次）。
    所以：并行探 + 命中结果短 TTL 缓存。只缓存"探到了"的结果——
    没探到就说明可能刚起，不能拿缓存把它挡住。
    """
    cache_key = str(root)
    hit = _PROBE_CACHE.get(cache_key)
    if hit and (time.time() - hit[0]) < _PROBE_TTL:
        return hit[1]
    key = _read_model_key(root)
    hdr = {"Authorization": "Bearer " + key} if key else {}

    def _one(port):
        try:
            st, js, _ = _http_json("127.0.0.1", port, "GET", "/v1/models",
                                   headers=hdr, timeout=timeout)
        except OSError:
            return None
        if st != 200 or not isinstance(js, dict):
            return None
        ids = [m.get("id") for m in (js.get("data") or [])
               if isinstance(m, dict) and m.get("id")]
        return (port, ids) if ids else None

    ports = list(_LOCAL_CHAT_PORTS)
    found = []
    if not ports:
        return found
    with cf.ThreadPoolExecutor(max_workers=len(ports)) as ex:
        for res in ex.map(_one, ports):
            if res:
                found.append(res)
    found.sort(key=lambda x: ports.index(x[0]))
    if found:
        _PROBE_CACHE[cache_key] = (time.time(), found)
    return found


def _llama_error_fields(js, raw: str = "") -> dict:
    """把 llama-server 的错误体翻成结构化字段，能直接指导调用方下一步。

    实测（2026-12-16）：prompt 超窗时 llama-server 返回 HTTP 400，
    body 形如
      {"error":{"code":400,"type":"exceed_context_size_error",
                "message":"request (8302 tokens) exceeds the available context size (8192 tokens), try increasing it",
                "n_prompt_tokens":8302,"n_ctx":8192}}
    以前这里只回 raw[:500]，调用方看不出是"超窗"还是"模型挂了"。
    """
    if not isinstance(js, dict):
        return {}
    err = js.get("error")
    if not isinstance(err, dict):
        return {}
    etype = err.get("type")
    out: dict = {}
    if etype:
        out["error_type"] = etype
    if etype == "exceed_context_size_error":
        n = err.get("n_prompt_tokens")
        c = err.get("n_ctx")
        if isinstance(n, int):
            out["n_prompt_tokens"] = n
        if isinstance(c, int):
            out["n_ctx"] = c
        if isinstance(n, int) and isinstance(c, int):
            out["hint"] = ("提示词 %d tokens 超过模型上下文窗口 %d tokens。"
                           "把输入缩短到 %d tokens 以内，或把 models-preset.local.ini 里该模型的 c "
                           "调大后重启模型。" % (n, c, c))
        else:
            out["hint"] = ("提示词超过模型上下文窗口：缩短输入，或调大预设里的 c 后重启模型。")
    return out


def _execute_local_chat(msg_id: Any, payload: dict, policy: Policy) -> dict:
    """本地推理：MCP 自己找模型端口并直连，不经过桌面应用。

    这样即使应用没开、或应用的 LOCAL 配置指错端口，AI 仍然能推理——
    "完全 MCP 形态"要求的是不依赖界面，那就不能把最后一跳交给界面配置。
    """
    root = direct_bus.resolve_root(policy.root) or policy.root or "."
    want_port = payload.get("port")
    cands = _probe_model_servers(root)
    if want_port:
        hit = [c for c in cands if c[0] == int(want_port)]
        if not hit:
            # 指定的端口没在服务：别静默换端口，调用方会以为用的是自己想的那台
            return {"ok": False, "channel": "mcp-local",
                    "error": "端口 %s 上没有可用的模型服务（/v1/models 未返回模型）。"
                             "本机在服务的端口：%s" % (want_port, [c[0] for c in cands] or "无")}
        cands = hit
    if not cands:
        return {"ok": False, "channel": "mcp-local",
                "error": "本机没有可用的本地模型服务。先调 pf_model_load 加载一个模型"
                         "（缺省端口 8081），再回来对话。",
                "probed_ports": list(_LOCAL_CHAT_PORTS)}

    port, ids = cands[0]
    model = payload.get("model") or ids[0]
    if model not in ids:
        model = ids[0]
    key = _read_model_key(root)
    hdr = {"Authorization": "Bearer " + key} if key else {}
    body = {
        "model": model,
        "messages": payload.get("messages") or [],
        "temperature": payload.get("temperature", 0.6),
        "max_tokens": payload.get("max_tokens", 512),
        "stream": False,          # MCP 通道一次成型，不做流式
    }
    try:
        st, js, raw = _http_json("127.0.0.1", port, "POST", "/v1/chat/completions",
                                 body=body, headers=hdr, timeout=float(payload.get("_timeout") or 180))
    except OSError as e:
        out = {"ok": False, "channel": "mcp-local", "port": port, "error": str(e)}
        if isinstance(e, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            # 实测（2026-12-16）：显卡驱动复位（nvlddmkm 153）后连接会被直接重置；
            # 裸的 "Connection reset by peer" 看不出原因，给一句能执行的提示。
            out["error_type"] = "connection_reset"
            out["hint"] = ("与模型服务的连接被对端重置：模型进程可能已退出或显卡驱动刚复位。"
                           "先调 pf_model_ensure 确认服务还活着（会自动拉起），再重试。")
        return out
    if st != 200 or not isinstance(js, dict):
        out = {"ok": False, "channel": "mcp-local", "port": port, "status": st,
               "error": (raw or "")[:500]}
        out.update(_llama_error_fields(js, raw))
        return out
    ch = (js.get("choices") or [{}])[0] or {}
    msg = ch.get("message") or {}
    content = (msg.get("content") or "").strip()
    reasoning = (msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
    out = {
        "ok": True,
        "channel": "mcp-local",
        "port": port,
        "model": model,
        "content": content,
        "reasoning": reasoning,
        "finish_reason": ch.get("finish_reason"),
        "usage": js.get("usage") or {},
        "available_ports": [c[0] for c in cands],
    }
    if not content and reasoning:
        # Qwen3 这类推理模型会把 token 先花在思考上。不提示的话，
        # 调用方只会看到 content 是空串，误以为推理失败。
        out["hint"] = ("模型把 token 都花在思考里，正文被挤空。"
                       "加大 max_tokens（如 1024）就能拿到正文；"
                       "不需要思考链时可以换非推理模型。")
    return out


def _warm_model(root, port: int, model: str | None = None, timeout: float = 300.0) -> dict:
    """把模型真正拉进显存。

    llama.cpp router 是懒加载：拉起 router 只要几秒，但第一次推理要等模型
    读进显存（这台机器 8B 约 17s）。所以 pf_model_load 只说"router 起来了"
    会让调用方以为随时能用，第一次调用白等十几秒。
    这里补一次 max_tokens=1 的请求，把"加载完成"变成可验证的事实。
    """
    ids = []
    for p, got in _probe_model_servers(root):
        if p == port:
            ids = got
            break
    if not ids:
        return {"resident": False, "error": "端口 %d 还没列出模型" % port}
    use = model if (model and model in ids) else ids[0]
    key = _read_model_key(root)
    hdr = {"Authorization": "Bearer " + key} if key else {}
    t0 = time.perf_counter()
    try:
        st, js, raw = _http_json("127.0.0.1", port, "POST", "/v1/chat/completions",
                                 body={"model": use, "max_tokens": 1, "temperature": 0,
                                       "messages": [{"role": "user", "content": "好"}],
                                       "stream": False},
                                 headers=hdr, timeout=timeout)
    except OSError as e:
        return {"resident": False, "error": str(e)}
    sec = round(time.perf_counter() - t0, 2)
    if st != 200:
        return {"resident": False, "warmup_sec": sec,
                "error": "预热请求 HTTP %s：%s" % (st, (raw or "")[:200])}
    return {"resident": True, "warmup_sec": sec, "model": use}


def _execute_bench(msg_id: Any, payload: dict, policy: Policy) -> dict:
    """本地推理基准：同一段 prompt 跑 N 轮，量端到端吞吐。

    为什么要有这个工具：说"性能调到极致"得先能量。没有基线，改 gpu layers、
    ctx、batch 之后只能说"好像快了"，那不叫数据。这里给的是端到端吞吐
    （completion_tokens / 总耗时，含 prompt 处理），不是纯 decode 速度，
    横向对比够用，绝对值别拿去做宣传。
    """
    root = direct_bus.resolve_root(policy.root) or policy.root or "."
    cands = _probe_model_servers(root)
    want = payload.get("port")
    if want:
        hit = [c for c in cands if c[0] == int(want)]
        if not hit:
            return {"ok": False, "error": "端口 %s 上没有可用的模型服务。先 pf_model_load。"
                                          % want,
                    "available_ports": [c[0] for c in cands]}
        cands = hit
    if not cands:
        return {"ok": False, "error": "本机没有可用的本地模型服务。先 pf_model_load（缺省端口 8081）。",
                "probed_ports": list(_LOCAL_CHAT_PORTS)}
    port, ids = cands[0]
    model = payload.get("model") or ids[0]
    if model not in ids:
        model = ids[0]
    key = _read_model_key(root)
    hdr = {"Authorization": "Bearer " + key} if key else {}
    prompt = (payload.get("prompt") or
              "用三句话解释内存带宽对本地大模型推理速度的影响。")
    runs = max(1, min(int(payload.get("runs") or 3), 10))
    max_tokens = max(8, min(int(payload.get("max_tokens") or 128), 2048))
    timeout = float(payload.get("_timeout") or 240)

    results = []
    cold_sec = None

    def _one(body: dict):
        t0 = time.perf_counter()
        st, js, raw = _http_json("127.0.0.1", port, "POST", "/v1/chat/completions",
                                 body=body, headers=hdr, timeout=timeout)
        return time.perf_counter() - t0, st, js, raw

    # 先热身：llama.cpp 是懒加载，第一个请求要等模型进显存（实测这台机器
    # 8B 冷启动约 17s）。不把冷启动单独记账，就会把它算进吞吐——
    # 实测踩过：同一模型冷启动测出 1.75 tok/s，热态其实 48 tok/s，
    # 拿错数据去调参只会越调越糟。
    if payload.get("warmup", True):
        try:
            el, st, _, _ = _one({"model": model, "max_tokens": 1, "temperature": 0,
                                 "messages": [{"role": "user", "content": "好"}],
                                 "stream": False})
            if st == 200:
                cold_sec = round(el, 2)
        except OSError:
            pass

    for i in range(runs):
        body = {"model": model, "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens, "temperature": 0, "stream": False}
        try:
            elapsed, st, js, raw = _one(body)
        except OSError as e:
            return {"ok": False, "port": port, "error": "第 %d 轮失败：%s" % (i + 1, e),
                    "cold_start_sec": cold_sec, "runs_done": results}
        if st != 200 or not isinstance(js, dict):
            out = {"ok": False, "port": port, "status": st,
                   "error": "第 %d 轮 HTTP %s：%s" % (i + 1, st, (raw or "")[:300]),
                   "cold_start_sec": cold_sec, "runs_done": results}
            out.update(_llama_error_fields(js, raw))
            return out
        u = js.get("usage") or {}
        comp = int(u.get("completion_tokens") or 0)
        prm = int(u.get("prompt_tokens") or 0)
        results.append({
            "run": i + 1,
            "sec": round(elapsed, 3),
            "prompt_tokens": prm,
            "completion_tokens": comp,
            "tps": round(comp / elapsed, 2) if elapsed > 0 and comp else 0.0,
        })

    # 某轮耗时远超其他轮，多半是模型实例被驱逐后又重载了。
    # 这种数字不能当吞吐用，标出来而不是悄悄平均掉。
    med_sec = sorted(r["sec"] for r in results)[len(results) // 2]
    for r in results:
        r["suspect_reload"] = bool(med_sec > 0 and r["sec"] > med_sec * 3)

    tps = sorted(r["tps"] for r in results)
    mid = tps[len(tps) // 2]
    return {
        "ok": True,
        "channel": "mcp-local",
        "port": port,
        "model": model,
        "max_tokens": max_tokens,
        "cold_start_sec": cold_sec,
        "runs": results,
        "summary": {
            "tps_median": mid,
            "tps_min": tps[0],
            "tps_max": tps[-1],
            "sec_median": med_sec,
        },
        "note": ("tps = completion_tokens / 端到端耗时（含 prompt 处理），已先热身，"
                 "冷启动时间单独记在 cold_start_sec。suspect_reload=true 说明该轮"
                 "疑似模型被驱逐重载，不可当吞吐用。"),
    }


# ---------------------------------------------------------------- GPU 争抢体检

def _run(cmd: list, timeout: float = 15.0) -> tuple[int, str]:
    """跑个外部命令并吞掉异常，返回 (returncode, stdout)。"""
    import subprocess
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
        return p.returncode, (p.stdout or "").strip()
    except Exception as e:                       # 命令不存在 / 超时都不该让工具崩
        return -1, "%s: %s" % (type(e).__name__, e)


def _gpu_stats() -> dict:
    q = ("memory.used,memory.total,utilization.gpu,clocks.sm,temperature.gpu,"
         "power.draw,enforced.power.limit")
    rc, out = _run(["nvidia-smi", "--query-gpu=" + q, "--format=csv,noheader,nounits"], 12)
    if rc != 0 or not out:
        return {"error": out or "nvidia-smi 不可用"}
    p = [x.strip() for x in out.splitlines()[0].split(",")]
    try:
        return {"vram_used_mb": int(p[0]), "vram_total_mb": int(p[1]),
                "util_pct": int(p[2]), "sm_mhz": int(p[3]),
                "temp_c": int(p[4]), "power_w": float(p[5]),
                "power_limit_w": float(p[6])}
    except (ValueError, IndexError):
        return {"raw": out}


def _cuda_apps() -> list:
    """列出占着 CUDA 的进程。只认真正持有显存的，窗口类 [N/A] 的不算。"""
    rc, out = _run(["nvidia-smi", "--query-compute-apps=pid,process_name,used_memory",
                    "--format=csv,noheader,nounits"], 12)
    if rc != 0:
        return []
    apps = []
    for line in out.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        mem = parts[2]
        if mem in ("[N/A]", "N/A", ""):
            continue                      # 只是挂了显示上下文，不占算力
        try:
            mem_mb = int(mem)
        except ValueError:
            continue
        apps.append({"pid": int(parts[0]),
                     "exe": parts[1].split("\\")[-1],
                     "path": parts[1],
                     "vram_mb": mem_mb})
    return apps


def _driver_resets(window_min: int) -> dict:
    """读 Windows 系统日志里的 nvlddmkm Event 153（显卡驱动复位）。

    AI 看不到事件查看器，但"驱动刚复位过"恰恰是本地推理数字不可信的头号原因，
    所以把它做成可读信号。
    """
    ps = (
        "$t=(Get-Date).AddMinutes(-%d); "
        "Get-WinEvent -FilterHashtable @{LogName='System';ProviderName='nvlddmkm';"
        "StartTime=$t} -ErrorAction SilentlyContinue | "
        "Select-Object -First 20 | ForEach-Object { "
        "'{0}|{1}' -f $_.TimeCreated.ToString('HH:mm:ss'), $_.Id }"
    ) % int(window_min)
    rc, out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], 25)
    if rc != 0:
        return {"available": False, "error": out[:200]}
    items = [{"time": x.split("|")[0], "id": x.split("|")[1]}
             for x in out.splitlines() if "|" in x]
    return {"available": True, "count": len(items), "events": items[:10],
            "window_min": int(window_min)}


def _execute_contention(msg_id: Any, args: dict, policy: Policy) -> dict:
    """GPU 争抢体检：回答"现在这口气氛能不能信"。"""
    try:
        window = int(args.get("window_min") or 120)
    except (TypeError, ValueError):
        window = 120
    inc_events = args.get("include_events")
    if isinstance(inc_events, str):
        inc_events = inc_events.strip().lower() not in ("0", "false", "no", "")

    stats = _gpu_stats()
    apps = _cuda_apps()
    events = _driver_resets(window) if inc_events is not False else {"available": False,
                                                                    "skipped": True}

    reasons = []
    if apps:
        reasons.append("有 %d 个进程正占着显存（%s）" % (
            len(apps), ", ".join("%s(%dMB)" % (a["exe"], a["vram_mb"]) for a in apps[:4])))
    if isinstance(events, dict) and events.get("count"):
        reasons.append("最近 %d 分钟内有 %d 次显卡驱动复位（nvlddmkm 153）"
                       % (window, events["count"]))
    if isinstance(stats, dict) and stats.get("vram_total_mb"):
        total = stats["vram_total_mb"]
        used = stats.get("vram_used_mb", 0) or 0
        free = total - used
        # 绝对阈值 800 MB 对 8 GB 卡太松：实测只剩 933 MB 时还报 clean，
        # 而那时任何 4B 以上的模型都起不来。按 15% 相对阈值兜住这种"看起来还有"。
        if free < max(800, int(total * 0.15)):
            reasons.append("空闲显存只剩 %d MB（总 %d MB），模型随时可能被驱逐" % (free, total))
        if not apps and used > 2048:
            # compute-apps 有时拿不到明细（别的会话提交、驱动统计口径不同），
            # 这时候显存却在实实在在被占着，不能因为列表是空的就判 clean。
            reasons.append("显存已用 %d MB，但 CUDA 进程明细拿不到（可能是其他会话提交的占用）"
                           % used)

    verdict = "clean" if not reasons else (
        "driver_reset" if isinstance(events, dict) and events.get("count") else "contended")
    advice = {
        "clean": "当前没有别的 CUDA 进程占卡，基准数据可信。",
        "contended": "有别的进程在占显存，此时测的吞吐不是这台机器的上限；"
                     "要对比参数请先让它们退出，或用 pf_bench 记录并标注。",
        "driver_reset": "刚发生过显卡驱动复位，进程可能已被强制重建；"
                        "先重跑 pf_model_ensure 确认服务还活着，再采信任何吞吐数字。",
    }[verdict]

    return {
        "ok": True,
        "verdict": verdict,
        "reasons": reasons,
        "advice": advice,
        "gpu": stats,
        "cuda_apps": apps,
        "driver_resets": events,
        "note": "判定只覆盖可观测信号：显存占用、CUDA 计算进程、驱动复位事件。"
                "CPU 侧抢电（Dynamic Boost 压低 GPU 功耗上限）也会让吞吐掉 30%，"
                "那属于 pf_processes 与规则引擎的范围。",
    }


# ---------------------------------------------------------------- 模型常驻

def _preset_sections(root) -> dict:
    """读出 preset 里所有 [模型名] → gguf 路径。多来源合并，后者不覆盖前者。"""
    root_p = Path(root)
    files = list(root_p.glob("versions/*/models-preset.ini"))
    for name in ("models-preset.local.ini", "models-preset.ini"):
        p = root_p / name
        if p.exists():
            files.append(p)
    out: dict[str, str] = {}
    for p in files:
        try:
            section = None
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if s.startswith("[") and s.endswith("]"):
                    section = s[1:-1].strip()
                    continue
                if not section or section.startswith("*"):
                    continue
                if s.lower().startswith("model") and "=" in s:
                    out.setdefault(section, s.split("=", 1)[1].strip())
        except OSError:
            continue
    return out


def _preset_model_path(root, model: str | None) -> str | None:
    """从内核的 models-preset.ini 里找出某个模型对应的 gguf 路径。

    只为算显存预算服务：不知道文件多大就没法判断"塞不塞得下"。
    """
    if model:
        return _preset_sections(root).get(model)
    secs = _preset_sections(root)
    return next(iter(secs.values()), None)


def _vram_free_mb() -> int | None:
    q = "memory.free"
    rc, out = _run([r"C:\Windows\System32\nvidia-smi.exe",
                    "--query-gpu=" + q, "--format=csv,noheader,nounits"], 12)
    if rc != 0:                                   # 非标准安装位置时退回 PATH
        rc, out = _run(["nvidia-smi", "--query-gpu=" + q,
                        "--format=csv,noheader,nounits"], 12)
    try:
        return int(out.splitlines()[0].strip())
    except (IndexError, ValueError):
        return None


def _file_mb(path) -> float | None:
    """文件大小的 MB 数；拿不到就返回 None（不抛，让调用方决定怎么降级）。"""
    try:
        return Path(path).stat().st_size / 1048576
    except OSError:
        return None


def _vram_need_mb(root, model: str | None, ctx: int = 8192) -> tuple[int | None, str]:
    """估算加载该模型需要的显存：权重 + 计算缓冲 + KV cache。

    系数偏保守（权重×1.12 + 320MB 缓冲），宁可高估——低估的代价是
    起一半 OOM，比"明确说放不下"糟得多。
    """
    path = _preset_model_path(root, model)
    if not path:
        return None, "preset 里找不到模型 %s 的文件路径" % (model or "(未指定)")
    size_mb = _file_mb(path)
    if size_mb is None:
        return None, "模型文件不可读：%s" % path
    kv = 220 * max(1, int(ctx) // 8192)
    return int(size_mb * 1.12) + 320 + kv, path


def _engine_status(root) -> dict:
    """推理引擎到底在不在。

    本机出现过"引擎被训练守护改名成 *.disabled_by_train_*"的情况，
    这时 start_router 只会吐一句"未找到 llama-server.exe"，
    对调用方毫无信息量。这里提前把真实原因找出来。
    """
    exe = None
    try:
        cfg = json.loads((Path(root) / "config" / "inference.local.json")
                         .read_text(encoding="utf-8"))
        exe = (cfg.get("llama_cpp") or {}).get("server_exe")
    except (OSError, ValueError):
        pass
    if not exe:
        return {"present": False, "reason": "配置里没有 server_exe"}
    p = Path(exe)
    if p.exists():
        return {"present": True, "exe": str(p), "size": p.stat().st_size}
    hit = None
    try:
        hit = next(iter(sorted(p.parent.glob(p.name + ".disabled_by_train*"))), None)
    except OSError:
        pass
    if hit:
        return {"present": False, "exe": str(p), "disabled_as": hit.name,
                "reason": "推理引擎被训练守护改名禁用（%s），正在给训练让显存" % hit.name}
    return {"present": False, "exe": str(p), "reason": "推理引擎文件不存在"}


def _ps_exe() -> str:
    """这台机器的 PATH 里没有 powershell/pwsh，必须挑一个绝对路径。"""
    for p in (r"C:\Tools\PowerShell7\pwsh.EXE",
              r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"):
        if Path(p).exists():
            return p
    return "powershell"


def _training_active() -> dict:
    """本机现在有没有在训练。

    这台机器上训练会独占 6~7 GB 显存，并且有人（训练侧的守护）会把
    llama-server.exe 改名禁用给训练让路。判断"训练在不在跑"是决定
    能不能自愈引擎、能不能起推理的前提。
    """
    try:
        code, out = _run([_ps_exe(), "-NoProfile", "-Command",
                          "Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='cmd.exe'\" | "
                          "Where-Object { $_.CommandLine -match 'train_offload|train_.*\\.py' } | "
                          "Select-Object -First 1 ProcessId,CommandLine | ConvertTo-Json -Compress"],
                         timeout=20)
    except OSError:
        return {"active": None, "reason": "查不到进程表"}
    out = (out or "").strip()
    if not out or out in ("null", "[]"):
        return {"active": False}
    try:
        js = json.loads(out)
    except ValueError:
        return {"active": True, "raw": out[:200]}
    if isinstance(js, list):
        js = js[0] if js else {}
    if not isinstance(js, dict) or not js.get("ProcessId"):
        return {"active": False}
    return {"active": True, "pid": js.get("ProcessId"),
            "cmd": (js.get("CommandLine") or "")[:160]}


def _repair_engine(root, eng: dict) -> dict:
    """把被改名禁用的引擎改回本名。

    只在"确认没有训练在跑"时由调用方触发：引擎被禁用是别人给训练让路的行为，
    训练还在跑的时候去改回来，等于跟对方抢显存。
    """
    src = eng.get("disabled_as")
    dst = eng.get("exe")
    if not src or not dst:
        return {"ok": False, "error": "没有可修复的禁用文件"}
    srcp = Path(dst).parent / src
    if not srcp.exists():
        return {"ok": False, "error": "禁用文件已不在：%s" % srcp}
    try:
        srcp.rename(dst)
    except OSError as e:
        return {"ok": False, "error": "改名失败（可能被占用）：%s" % e}
    _PROBE_CACHE.clear()
    return {"ok": True, "renamed": src, "to": Path(dst).name}


def _execute_model_ensure(msg_id: Any, payload: dict, rt: Runtime) -> dict:
    """幂等保证"服务在跑 + 模型已驻留"。

    和 pf_model_load 的区别：那个是"启动"，每次调都要等冷启动；
    这个先探测——已经在服务就直接返回，AI 每次会话开头调一次就够，
    不该为"确认能用"再付一次 12 秒。
    """
    policy = rt.policy
    root = direct_bus.resolve_root(policy.root) or policy.root or "."
    want_port = payload.get("port")
    want_model = payload.get("model")
    warm = payload.get("warm")
    if isinstance(warm, str):
        warm = warm.strip().lower() not in ("0", "false", "no", "")
    warm = True if warm is None else bool(warm)
    t0 = time.time()

    cands = _probe_model_servers(root)
    if want_port:
        hit = [c for c in cands if c[0] == int(want_port)]
        if hit:
            cands = hit
        elif cands:
            return {"ok": False,
                    "error": "指定端口 %s 没有模型服务，但本机在服务的是 %s。"
                             "不静默换端口：请显式指定或去掉 port。" % (
                                 want_port, [c[0] for c in cands])}
    if cands:
        port, ids = cands[0]
        model = want_model if (want_model and want_model in ids) else ids[0]
        data = {"ok": True, "already_running": True, "resident": True,
                "port": port, "model": model, "models": ids,
                "endpoint": "http://127.0.0.1:%d/v1" % port,
                "api_key_file": str(Path(root) / ".model_key"),
                "took_sec": round(time.time() - t0, 2)}
        if warm:
            _wr = _warm_model(root, port, model, timeout=60)
            data["warm_ok"] = bool(_wr.get("resident"))
            if _wr.get("error"):
                data["warm_error"] = _wr["error"]
        data["next"] = "直接 pf_chat(target=local) 或多轮 pf_bench 量吞吐。"
        return data

    # 引擎不在就没必要往下走：先把真实原因讲清楚
    eng = _engine_status(root)
    repaired = None
    if not eng.get("present") and eng.get("disabled_as"):
        # 被改名禁用 = 有人给训练让路。能不能自愈取决于训练此刻在不在跑：
        #   repair_engine=true  → 强制改回来（调用方明确知道训练已停）
        #   repair_engine=false → 一律不改
        #   缺省（不传）        → 查进程表：没训练才自愈，训练在跑就老实等着
        want = payload.get("repair_engine")
        if isinstance(want, str):
            want = want.strip().lower() not in ("0", "false", "no", "")
        if want is None:
            tr = _training_active()
            allow = tr.get("active") is False
            repair_reason = ("没有训练在跑，这条禁用是残留" if allow
                             else "训练在跑（%s），不跟它抢显存" % tr.get("cmd", "")[:80]
                             if tr.get("active") else "查不到训练状态，保守不动")
        else:
            allow = bool(want)
            repair_reason = "调用方要求修复"
        if allow:
            repaired = _repair_engine(root, eng)
            if repaired.get("ok"):
                eng = _engine_status(root)
            else:
                repaired["reason"] = repair_reason
        else:
            repaired = {"ok": False, "skipped": True, "reason": repair_reason}
    if not eng.get("present"):
        out = {
            "ok": False,
            "error": "推理引擎不可用：%s" % eng.get("reason"),
            "engine": eng,
            "advice": ("这是保训练的行为，不是故障。等训练跑完（或你决定让推理优先）后，"
                       "把 %s 改回本名即可恢复，不需要重装。" % eng.get("disabled_as"))
            if eng.get("disabled_as") else
                      "检查 config/inference.local.json 的 llama_cpp.server_exe 是否指向真实存在的文件。",
        }
        if repaired:
            out["repair"] = repaired
            if repaired.get("reason"):
                out["advice"] = "引擎没恢复：%s。训练结束后再调一次本工具即可自动恢复。" % repaired["reason"]
        return out

    # 没有任何在服务的模型：才真正拉起。
    # 但先把账算清：8GB 卡上同时跑训练和 8B 推理是不可能的（实测训练峰值 6.38G），
    # 硬起只会 OOM 或把对方的显存挤掉，所以不够就明确拒绝并给替代路径。
    free = _vram_free_mb()
    need, mpath = _vram_need_mb(root, want_model)
    if free is not None and need is not None and free < need + 512:
        fits = []
        for nm, pth in _preset_sections(root).items():
            sz = _file_mb(pth)
            if sz is None:
                continue
            n = int(sz * 1.12) + 320
            if n + 512 <= free:
                fits.append({"model": nm, "need_mb": n})
        fits.sort(key=lambda x: x["need_mb"])
        bad = {
            "ok": False,
            "error": "显存不够：%s 约需 %d MB，当前只剩 %d MB（留 512 MB 余量仍不足）。"
                     "硬起会 OOM 或挤掉别的进程的显存，所以没有启动。"
                     % (want_model or Path(mpath).name, need, free),
            "free_mb": free, "need_mb": need, "model_file": mpath,
            "fitting_models": fits[:5],
            "advice": "等占卡进程退出后再调用；或改用 fitting_models 里最小的那个。"
                      "要查是谁占着卡，调 pf_gpu_contention。",
        }
        if repaired:
            bad["repair"] = repaired
        return bad

    port = int(want_port or 18090)
    _p = {"action": "start_router", "port": port, "timeout_sec": 180}
    if want_model:
        _p["model"] = want_model
    data = rt.command_direct(_p, timeout=240)
    _PROBE_CACHE.pop(str(root), None)   # 刚起过服务：缓存里的"没有"必须立刻失效
    if not data.get("ok"):
        return {"ok": False, "error": data.get("error") or "内核没能启动 router",
                "detail": data}
    out = {"ok": True, "already_running": False, "port": port,
           "endpoint": "http://127.0.0.1:%d/v1" % port,
           "api_key_file": str(Path(root) / ".model_key")}
    if repaired:
        out["repair"] = repaired
    if warm:
        _wr = _warm_model(root, port, want_model, timeout=float(payload.get("_timeout") or 300))
        out["resident"] = bool(_wr.get("resident"))
        if "warmup_sec" in _wr:
            out["warmup_sec"] = _wr["warmup_sec"]
        if _wr.get("error"):
            out["warmup_error"] = _wr["error"]
    out["took_sec"] = round(time.time() - t0, 2)
    out["next"] = "直接 pf_chat(target=local)；raw HTTP 需带 Authorization: Bearer <api_key_file 内容>"
    return out


def _execute_cluster_plan(msg_id: Any, payload: dict) -> dict:
    """均级调度账本：纯计算，不依赖应用/内核是否在跑（语义见 cluster.py）。"""
    try:
        return cluster.level_plan(payload.get("devices"), drop_below=payload.get("drop_below") or 0.0)
    except ValueError as e:
        return {"ok": False, "error": str(e)}


def _execute_cluster_route(msg_id: Any, payload: dict) -> dict:
    """最早完成时间路由：纯计算，不依赖应用/内核是否在跑（语义见 cluster.route_plan）。"""
    try:
        return cluster.route_plan(payload.get("nodes"),
                                  prompt_tokens=payload.get("prompt_tokens") or 0,
                                  max_tokens=payload.get("max_tokens", 128))
    except ValueError as e:
        return {"ok": False, "error": str(e)}


def _execute_cluster_status(msg_id: Any, args: dict, policy: Policy) -> dict:
    """读根目录 cluster-peers.json → 均级账本（只读文件，不联网）。"""
    root = direct_bus.resolve_root(policy.root)
    if root is None:
        return {"ok": False, "error": "定位不到 PowerFocus 根目录（可用 POWERFOCUS_ROOT 指定）"}
    pf = root / "cluster-peers.json"
    try:
        raw = json.loads(pf.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {"ok": False,
                "error": "cluster-peers.json 不存在：先按 docs/cluster-fusion-research-20261216.md 建节点表"}
    except (OSError, ValueError) as e:
        return {"ok": False, "error": "cluster-peers.json 解析失败: %s" % e}
    if isinstance(raw, dict):
        raw = raw.get("peers") or []
    if not isinstance(raw, list) or not raw:
        return {"ok": False, "error": "cluster-peers.json 没有节点"}
    devices = [{"name": str(p.get("name")), "score": p.get("score")}
               for p in raw
               if isinstance(p, dict) and p.get("name") not in (None, "")
               and p.get("score") is not None]
    if not devices:
        return {"ok": False, "error": "cluster-peers.json 没有可用节点（需要 name / score）"}
    try:
        out = cluster.level_plan(devices)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    out["peers"] = [{"name": p.get("name"), "base_url": p.get("base_url"),
                     "model": p.get("model"), "score": p.get("score")}
                    for p in raw if isinstance(p, dict)]
    return out


def _execute_cluster_bench(msg_id: Any, payload: dict, policy: Policy) -> dict:
    """给 cluster-peers.json 每台节点实测速并写回 score/prefill_tps（写工具，需 nonce 确认）。"""
    root = direct_bus.resolve_root(policy.root)
    if root is None:
        return {"ok": False, "error": "定位不到 PowerFocus 根目录（可用 POWERFOCUS_ROOT 指定）"}
    path = root / "cluster-peers.json"
    if not path.exists():
        return {"ok": False, "error": "cluster-peers.json 不存在：先建节点表"}
    try:
        return cluster_bench.bench_file(
            path,
            prompt=payload.get("prompt") or cluster_bench.DEFAULT_PROMPT,
            max_tokens=int(payload.get("max_tokens") or cluster_bench.DEFAULT_MAX_TOKENS),
            timeout=float(payload.get("timeout") or 120.0),
        )
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def _execute_rules_list(msg_id: Any, args: dict, policy: Policy, rt: Runtime) -> dict:
    """规则清单：直读内核目录里的 rules.json / rules_state.json。

    为什么不走 /api：应用侧没有规则只读接口，而规则文件本身就在本机。
    直读还有个好处——桌面应用没启动时照样能读到，两条通道结果完全一致。
    """
    root = direct_bus.resolve_root(policy.root)
    if root is None:
        return _tool_result(msg_id, {"ok": False, "error": "定位不到 PowerFocus 根目录（可用 POWERFOCUS_ROOT 指定）"}, True)
    kernel = direct_bus.resolve_kernel(root)
    if kernel is None:
        return _tool_result(msg_id, {"ok": False, "error": "定位不到当前内核版本目录"}, True)

    rule_file = kernel / "rules.json"
    state_file = kernel / "rules_state.json"
    try:
        cfg = json.loads(rule_file.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return _tool_result(msg_id, {"ok": False, "error": "rules.json 不存在，规则引擎未部署"}, True)
    except (OSError, ValueError) as e:
        return _tool_result(msg_id, {"ok": False, "error": "rules.json 解析失败: %s" % e}, True)

    try:
        st = json.loads(state_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        st = {}   # 状态文件缺失只代表引擎还没跑过，不影响规则定义本身

    fires = st.get("fire_counts") or {}
    active: dict = {}
    for a in (st.get("rules_active") or []):
        if not isinstance(a, dict):
            continue
        active.setdefault(a.get("rule"), []).append(
            {"pid": a.get("pid"), "seconds": a.get("seconds")})

    rules = []
    for r in (cfg.get("rules") or []):
        if not isinstance(r, dict):
            continue
        name = r.get("name")
        rules.append({
            "name": name,
            "enabled": bool(r.get("enabled")),
            "desc": r.get("desc"),
            "fires": fires.get(name, 0),
            "active": active.get(name, []),
        })

    return _tool_result(msg_id, {
        "ok": True,
        "kernel": kernel.name,
        "running": st.get("running"),
        "heartbeat": st.get("time"),
        "foreground_pid": st.get("foreground_pid"),
        "count": len(rules),
        "rules": rules,
    })


def _execute_takeover(msg_id: Any, args: dict, policy: Policy, rt: Runtime,
                      params: dict | None = None) -> dict:
    t = TOOL_BY_NAME["pf_train_takeover"]
    args = args if isinstance(args, dict) else {}
    mode = args.get("mode")

    # 校验必须早于豁免：mode 缺省/大小写变体由 _validate 拒绝，-32602 不进业务 code
    check = {k: v for k, v in args.items() if k != "_mcp_confirm"}
    bad = _validate(t, check)
    if bad:
        return _err(msg_id, -32602, bad)
    pid = args.get("pid")
    if mode == "release":
        if not args.get("handle"):
            return _err(msg_id, -32602, "缺少必填参数: handle")
    elif not isinstance(pid, int) or isinstance(pid, bool) or pid < 1:
        return _err(msg_id, -32602, "dry_run/apply 必须有 pid（>=1）")

    # 静态 true 不是服务端签发的 nonce，归 nonce 类拒绝
    cv = args.get("_mcp_confirm")
    if cv is not None and not isinstance(cv, str):
        return _takeover_out(msg_id, mode, "NONCE_INVALID")

    if not policy.permits(t):
        _audit(t.name, t.risk, args, False, 0, "policy_denied")
        return _takeover_out(msg_id, mode, "POLICY_DENIED")

    clean = {k: v for k, v in args.items()
             if k in t.schema["properties"] and k != "_mcp_confirm"}
    digest = rt.args_digest(t.name, clean)

    if mode == "dry_run":  # 唯一豁免：校验通过后不 mint、不 POST、不写 state
        return _takeover_preview(msg_id, args, rt)

    confirm = _extract_confirm(args, params or {})
    if not confirm:
        nonce = rt.mint_nonce(t.name, digest)
        _audit(t.name, t.risk, args, False, 0, "nonce_issued")
        return _ok(msg_id, {
            "ok": False, "mode": mode, "code": "INPUT_REQUIRED",
            "message": _TAKEOVER_MSG["INPUT_REQUIRED"], "nonce": nonce,
            "confirm": {"nonce": nonce, "expiresInSec": int(NONCE_TTL), "field": "_mcp_confirm"},
            "data": {},
        })
    good, _ = rt.consume_nonce(confirm, t.name, digest)
    if not good:
        _audit(t.name, t.risk, args, False, 0, "nonce_rejected")
        return _takeover_out(msg_id, mode, "NONCE_INVALID")

    _audit(t.name, t.risk, args, True, 0, "")
    if mode == "apply":
        return _takeover_apply(msg_id, args, rt)
    return _takeover_release(msg_id, args, rt)


def _execute_train_status(msg_id: Any, args: dict, policy: Policy, rt: Runtime,
                          params: dict | None = None) -> dict:
    args = args if isinstance(args, dict) else {}
    handle, pid = args.get("handle"), args.get("pid")
    state = rt._takeover_state_load()
    key = handle or (state.get("active_handle") if pid is None else None)
    rec = state.get("records", {}).get(key) if key else None
    if rec is None and pid is not None:
        for h, item in state.get("records", {}).items():
            if str(item.get("pid")) == str(pid):
                rec, key = item, h
                break
    if rec is None:
        return _ok(msg_id, {"ok": True, "state": "idle",
                            "message": "当前无接管记录", "data": {}})

    data = {
        "handle": key, "pid": rec.get("pid"),
        "command_line": rec.get("command_line") or None,  # 后端无真实命令行，只用进程名
        "applied_actions": [a.get("action") for a in rec.get("applied", []) if isinstance(a, dict)],
        "guard_alive": rt._guard_alive(),
        "started_at": rec.get("started_at"),
        "baseline": rec.get("baseline") or {},
    }
    inner = rec.get("status", "idle")
    if inner in ("idle", "released"):
        return _ok(msg_id, {"ok": True, "state": "idle", "message": "接管已释放", "data": data})
    if inner != "active":
        return _ok(msg_id, {"ok": True, "state": inner, "message": "状态查询完成", "data": data})

    # 守护按内存阈值工作、不盯 pid，只能借 status 查询懒检测目标退出
    try:
        procs = rt.api("GET", "/api/processes", query={"q": str(rec.get("pid"))})
    except RuntimeError:
        return _ok(msg_id, {"ok": True, "state": "error", "message": "状态查询失败", "data": data})
    if _takeover_match_pid(procs, rec.get("pid")) is not None:
        return _ok(msg_id, {"ok": True, "state": "active", "message": "接管中", "data": data})
    try:
        resp = rt.api("POST", "/api/command", payload={"action": "mem_guard", "op": "stop"})
    except Exception:
        resp = None
    if resp is None or _takeover_bad(resp):
        return _ok(msg_id, {"ok": True, "state": "error", "message": "守护停止失败", "data": data})
    rec["status"] = "target_exited"
    if state.get("active_handle") == key:
        state["active_handle"] = None
    rt._takeover_state_save(state)
    return _ok(msg_id, {"ok": True, "state": "target_exited",
                        "message": "目标进程已退出，守护已停止", "data": data})


def capabilities(policy: Policy) -> dict:
    return {
        "tools": {"listChanged": False, "available": len(visible_tools(policy))},
        "resources": {"subscribe": False, "listChanged": False},
        "prompts": {"listChanged": False},
    }


def server_instructions(policy: Policy) -> str:
    info = version_info()
    mode = "只读（默认）" if not policy.allow_write else "已开放写操作（需 _mcp_confirm）"
    if policy.allow_install:
        mode += " + 安装类"
    return (
        "PowerFocus 是本机 Windows 算力与进程调度控制台。当前策略：%s。"
        "所有工具只作用于本机已授权的进程，不访问外部系统。"
        "调用前请确认应用已启动（本机 127.0.0.1 服务在线）。"
        "写操作默认不暴露，且每次都需要一次性确认 nonce；REA 逆向引擎能力在本发行物中不提供。"
        "MCP 版本 %s，对标应用版本 %s，协议 %s。"
        % (mode, info.get("mcp_version", __version__),
           info.get("target_app_version", APP_VERSION), DEFAULT_PROTOCOL)
    )


def _params_of(msg: dict) -> dict:
    """畸形消息防护：params 可能是 list / None / 字符串，一律退化为空对象。
    旧 mcp-server.py 在 method 或 params 畸形时会崩掉整个 stdio 进程（B28/F11）。"""
    p = msg.get("params")
    return p if isinstance(p, dict) else {}


def initialize_result(msg: dict, msg_id: Any, policy: Policy) -> dict:
    """兼容 2024-11-05 ~ 2025-06-18 客户端的握手；新规范已退役但仍在弃用窗口内。"""
    req_pv = str(_params_of(msg).get("protocolVersion") or DEFAULT_PROTOCOL)
    pv = req_pv if req_pv in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
    return _ok(msg_id, {
        "protocolVersion": pv,
        "capabilities": capabilities(policy),
        "serverInfo": {"name": SERVER_NAME, "version": __version__},
        "instructions": server_instructions(policy),
    })


def discover_result(msg_id: Any, policy: Policy) -> dict:
    """MCP 2026-07-28 的可选能力发现 RPC（无状态，不建立会话）。"""
    info = version_info()
    return _ok(msg_id, {
        "protocolVersion": DEFAULT_PROTOCOL,
        "protocolVersions": list(SUPPORTED_PROTOCOLS),
        "serverInfo": {"name": SERVER_NAME, "version": __version__,
                       "appVersion": info.get("target_app_version", APP_VERSION)},
        "capabilities": capabilities(policy),
        "instructions": server_instructions(policy),
        "policy": {"allowWrite": policy.allow_write, "allowInstall": policy.allow_install,
                   "defaultReadOnly": True, "reaProxyExposed": False},
        "transport": "stdio",
        "stateless": True,
        # 如实声明：确认流使用 input_required / inputResponses，
        # 但未实现 server-initiated elicitation / sampling 等完整 MRTR 能力
        "mrtr": "confirm-only",
    })


def tools_list_result(msg_id: Any, policy: Policy) -> dict:
    tools = [tool_descriptor(t) for t in visible_tools(policy)]
    return _ok(msg_id, {
        "tools": tools,
        # 2026-07-28 SEP-2549：列表结果给缓存提示，顺序已按 name 排序保证确定性
        "ttlMs": 60000,
        "cacheScope": "server",
    })


def handle(msg: Any, policy: Policy | None = None, rt: Runtime | None = None) -> dict | None:
    """纯分发函数：不读取 stdin、不写 stdout，便于单元测试。

    无状态核心：不要求先 initialize，任何请求都可独立到达。
    """
    policy = policy or Policy()
    rt = rt or Runtime(policy)
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return None
    msg_id = msg.get("id")
    if msg_id is None:  # 通知（含 notifications/initialized）不响应
        return None
    method = str(msg.get("method") or "")

    if method == "initialize":
        return initialize_result(msg, msg_id, policy)
    if method == "server/discover":
        return discover_result(msg_id, policy)
    if method == "ping":
        return _ok(msg_id, {})
    if method == "tools/list":
        return tools_list_result(msg_id, policy)
    if method == "tools/call":
        params = _params_of(msg)
        name = params.get("name")
        args = params.get("arguments") or {}
        # 专用执行器自带策略判定（POLICY_DENIED 需对外可达），先于通用白名单检查接线
        if name == "pf_train_takeover":
            return _execute_takeover(msg_id, args, policy, rt, params)
        if name == "pf_train_status":
            return _execute_train_status(msg_id, args, policy, rt, params)
        if name == "pf_rules_list":
            return _execute_rules_list(msg_id, args, policy, rt)
        t = TOOL_BY_NAME.get(str(name))
        if t is None:
            return _err(msg_id, -32602, "Unknown tool: %s" % name)
        if not policy.permits(t):
            # 未启用的能力等同于不存在，不泄露工具存在性
            return _err(msg_id, -32602, "Unknown tool: %s" % name)
        return execute_tool(msg_id, t, args, policy, rt, params)
    if method.startswith("notifications/"):
        return None
    return _err(msg_id, -32601, "Method not found: %s" % method)


# ---------------------------------------------------------------- stdio 入口

def emit(obj: dict) -> None:
    # default=str：任何意外类型也只退化成文本，绝不因序列化异常污染 stdout 协议流
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def main() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    policy = Policy()
    rt = Runtime(policy)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            emit(_err(None, -32700, "Parse error"))
            continue
        try:
            resp = handle(msg, policy, rt)
        except Exception:
            # 协议输出保持干净，异常细节只进 stderr
            sys.stderr.write(traceback.format_exc())
            resp = _err(msg.get("id") if isinstance(msg, dict) else None,
                        -32603, "Internal error")
        if resp is not None:
            emit(resp)


if __name__ == "__main__":
    main()
