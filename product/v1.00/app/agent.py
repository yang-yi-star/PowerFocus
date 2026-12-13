"""PowerFocus 内置智能体（v1）。

定位：让本地模型能"看"这台机器并给出可执行动作，而不是只能聊天。
边界（写死在代码里，不靠提示词自觉）：
  - 自动执行的只有只读工具：快照、进程、模型、场景、审计；
  - 任何改动系统的动作只能走 propose_action，由界面渲染成按钮，
    必须用户点击才会真正通过 /api/command 下发；
  - kernel 侧的破坏性动作（kill / stress）不在工具表里，模型无法提出。
"""
from __future__ import annotations

import json
import time

MAX_ROUNDS = 5
MAX_TOOL_CALLS = 10
MAX_RESULT_CHARS = 4000

# 只读工具：模型调用后立即执行
READ_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_snapshot",
            "description": "读取当前整机快照：CPU、内存、前台应用、进程数、已载入的本地模型、GPU 显存与温度。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_processes",
            "description": "按 CPU 或内存排序列出占用最高的进程。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "返回条数，1-30，默认 10"},
                    "sort": {"type": "string", "enum": ["cpu", "mem"], "description": "排序方式，默认 cpu"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_process",
            "description": "按进程名（不含 .exe）或 PID 查找进程，返回匹配项及其 CPU、内存、优先级。",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "进程名或 PID"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_models",
            "description": "读取本地模型路由状态：可用模型、已载入模型、llama-server 是否在跑、云端是否已配置。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_scenes",
            "description": "列出可用的调度场景（推理 / 游戏 / 放松）及各自的电源与优先级组合。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "tail_audit",
            "description": "读取最近的审计事件，用于回答“刚才谁动了什么”。",
            "parameters": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "description": "条数，1-40，默认 10"}},
            },
        },
    },
]

# 建议类工具：只登记建议，不执行
PROPOSE_TOOL = {
    "type": "function",
    "function": {
        "name": "propose_action",
        "description": (
            "提出一个改动系统的动作，交给用户点确认执行。你不能自己执行它，"
            "用户点击后应用才会真正下发。只提一个明确的动作，并说清为什么。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "focus", "unfocus", "set_power_plan", "trim_memory",
                        "apply_scene", "start_router", "stop_router",
                    ],
                    "description": "动作名；focus 需要 process_name 与 level",
                },
                "process_name": {"type": "string", "description": "目标进程名，不含 .exe"},
                "pid": {"type": "integer", "description": "目标 PID，可选"},
                "level": {"type": "string", "enum": ["high", "mid", "low"], "description": "focus 的优先级档位"},
                "plan": {"type": "string", "enum": ["high", "balanced"], "description": "set_power_plan 的电源方案"},
                "scene": {"type": "string", "description": "apply_scene 的场景名"},
                "model": {"type": "string", "description": "start_router 的模型 key"},
                "reason": {"type": "string", "description": "为什么要做这件事，一句话"},
            },
            "required": ["action", "reason"],
        },
    },
}

TOOL_SCHEMAS = READ_TOOLS + [PROPOSE_TOOL]
TOOL_NAMES = {t["function"]["name"] for t in TOOL_SCHEMAS}
PROPOSE_ACTIONS = set(PROPOSE_TOOL["function"]["parameters"]["properties"]["action"]["enum"])

AGENT_SYSTEM = (
    "你是这台 Windows 电脑的算力调度助手。先用工具看真实数据，再回答，不要凭印象猜。"
    "能用数字说话就用数字（CPU%、内存 MB、显存 MB）。"
    "需要改动系统时只调用 propose_action 提建议，一次只提一个最该做的，并说明原因；"
    "不要声称你已经执行了它。回答用中文，简洁，不超过 6 行。"
)


def _trim(obj) -> str:
    s = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return s if len(s) <= MAX_RESULT_CHARS else s[:MAX_RESULT_CHARS] + "…(截断)"


def validate_proposal(args: dict) -> tuple[bool, str]:
    """动作白名单与必要参数校验。返回 (ok, 说明)。"""
    if not isinstance(args, dict):
        return False, "参数必须是对象"
    action = str(args.get("action") or "")
    if action not in PROPOSE_ACTIONS:
        return False, "动作不在允许范围: %s" % action
    if action == "focus":
        if not str(args.get("process_name") or "").strip() and not args.get("pid"):
            return False, "focus 需要 process_name 或 pid"
        if str(args.get("level") or "") not in ("high", "mid", "low"):
            return False, "focus 的 level 必须是 high/mid/low"
    if action == "apply_scene" and not str(args.get("scene") or "").strip():
        return False, "apply_scene 需要 scene"
    if action == "set_power_plan" and str(args.get("plan") or "") not in ("high", "balanced"):
        return False, "set_power_plan 的 plan 必须是 high/balanced"
    return True, ""


def build_messages(history: list) -> list:
    msgs = [{"role": "system", "content": AGENT_SYSTEM}]
    for m in history[-20:]:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = m.get("content")
        if not isinstance(content, str):
            continue
        msgs.append({"role": role, "content": content[:8000]})
    return msgs


async def run(messages, call_model, execute, max_rounds: int = MAX_ROUNDS) -> dict:
    """工具调用循环。

    call_model(payload) -> 上游 chat/completions 的 JSON
    execute(name, args) -> dict（只读工具的实现）
    """
    started = time.time()
    steps: list[dict] = []
    proposals: list[dict] = []
    convo = build_messages(messages)
    calls = 0
    reply = ""
    for _ in range(max_rounds):
        payload = {
            "messages": convo,
            "tools": TOOL_SCHEMAS,
            "tool_choice": "auto",
            "stream": False,
        }
        data = await call_model(payload)
        msg = (((data or {}).get("choices") or [{}])[0].get("message") or {})
        content = msg.get("content") or ""
        tool_calls = msg.get("tool_calls") or []
        if content:
            reply = content.strip()
        if not tool_calls:
            return {"reply": reply or "（模型没有给出回答）",
                    "steps": steps, "proposals": proposals,
                    "rounds": len(steps), "elapsed_ms": int((time.time() - started) * 1000)}
        convo.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
        for call in tool_calls:
            calls += 1
            if calls > MAX_TOOL_CALLS:
                convo.append({"role": "tool", "tool_call_id": call.get("id", ""),
                              "content": "工具调用次数已达上限，请直接回答。"})
                continue
            fn = ((call.get("function") or {}).get("name") or "")
            raw = (call.get("function") or {}).get("arguments") or "{}"
            try:
                args = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except Exception:
                args = {}
            if fn not in TOOL_NAMES:
                convo.append({"role": "tool", "tool_call_id": call.get("id", ""),
                              "content": "未知工具: %s" % fn})
                steps.append({"tool": fn, "ok": False, "summary": "未知工具"})
                continue
            if fn == "propose_action":
                ok, why = validate_proposal(args)
                if ok:
                    proposals.append({"action": args.get("action"),
                                      "args": args, "reason": args.get("reason", "")})
                convo.append({"role": "tool", "tool_call_id": call.get("id", ""),
                              "content": "已登记为待确认动作，等用户点击。" if ok else why})
                steps.append({"tool": fn, "ok": ok,
                              "summary": ("建议：" + str(args.get("action"))) if ok else why})
                continue
            try:
                result = await execute(fn, args)
                ok = not (isinstance(result, dict) and result.get("error"))
                summary = _summarize(fn, args, result)
            except Exception as exc:  # 工具失败不能把整轮打挂
                result, ok, summary = {"error": str(exc)[:200]}, False, "工具执行失败"
            convo.append({"role": "tool", "tool_call_id": call.get("id", ""),
                          "content": _trim(result)})
            steps.append({"tool": fn, "ok": ok, "summary": summary})
    return {"reply": reply or "（这轮没有得出结论，可以再问一次）",
            "steps": steps, "proposals": proposals,
            "rounds": len(steps), "elapsed_ms": int((time.time() - started) * 1000),
            "truncated": True}


def _summarize(fn: str, args: dict, result) -> str:
    """给界面看的短摘要，不把整页数据塞进气泡。"""
    if not isinstance(result, dict):
        return "已读取"
    if fn == "get_snapshot":
        return "CPU %s%% · 内存 %s%% · 进程 %s 个" % (
            result.get("cpu", "?"), result.get("mem_percent", "?"), result.get("process_count", "?"))
    if fn == "list_processes":
        return "看了占用最高的 %s 个进程" % len(result.get("items") or [])
    if fn == "find_process":
        return "找到 %s 个匹配进程" % len(result.get("items") or [])
    if fn == "get_models":
        return "已载入模型 %s 个" % len(result.get("loaded") or [])
    if fn == "get_scenes":
        return "场景 %s 个" % len(result.get("items") or result.get("scenes") or [])
    if fn == "tail_audit":
        return "最近 %s 条审计" % len(result.get("items") or [])
    return "已读取"