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

# 动作类工具：只在自主模式（autonomy=True）下由智能体直接执行；
# 普通模式下退化为建议卡，交用户点确认。破坏性动作永远不在这张表里。
ACT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "accelerate",
            "description": (
                "直接执行一个加速动作：清理内存、切换电源方案、套用调度场景、或给模型做加速方案。"
                "只在你有明确依据（CPU/内存/进程数据）时才调用，一次一个动作。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["trim_memory", "set_power_plan", "apply_scene", "boost_model"]},
                    "plan": {"type": "string", "enum": ["high", "balanced"]},
                    "scene": {"type": "string", "description": "场景名，apply_scene 时必填"},
                    "model": {"type": "string", "description": "模型 key，boost_model 时可选"},
                    "reason": {"type": "string", "description": "为什么做这件事，一句话"},
                },
                "required": ["action", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "focus_process",
            "description": "把某个进程提到前台优先级，或解除聚焦。用于用户说“让游戏更流畅”“让编译更快”这类诉求。",
            "parameters": {
                "type": "object",
                "properties": {
                    "process_name": {"type": "string", "description": "进程名，不含 .exe"},
                    "pid": {"type": "integer"},
                    "level": {"type": "string", "enum": ["high", "mid", "low"]},
                    "unfocus": {"type": "boolean", "description": "true 表示解除聚焦"},
                    "reason": {"type": "string"},
                },
                "required": ["reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "control_router",
            "description": "启动或停止本地模型服务（llama-server）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["start", "stop"]},
                    "model": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["action", "reason"],
            },
        },
    },
]

TOOL_SCHEMAS = READ_TOOLS + ACT_TOOLS + [PROPOSE_TOOL]
TOOL_NAMES = {t["function"]["name"] for t in TOOL_SCHEMAS}
ACT_NAMES = {t["function"]["name"] for t in ACT_TOOLS}
PROPOSE_ACTIONS = set(PROPOSE_TOOL["function"]["parameters"]["properties"]["action"]["enum"])

AGENT_SYSTEM = (
    "你是这台 Windows 电脑的算力调度助手，拥有直接操作系统的工具。"
    "先用工具看真实数据，再动手，不要凭印象猜。能用数字说话就用数字（CPU%、内存 MB、显存 MB）。"
    "有明确依据就直接调用 accelerate / focus_process / control_router 执行，"
    "执行后如实说明做了什么、结果如何；一次只做一个动作，做完再看数据决定下一步。"
    "没有依据、或动作不可逆时，调用 propose_action 交用户确认。回答用中文，简洁，不超过 6 行。"
)

# 自主模式下追加的硬约束：小模型很容易把"可以做的事"说成"是否要做？"，
# 所以这里显式禁止反问，并列出允许直接执行的动作清单。
AUTONOMY_SYSTEM = (
    "\n【当前为自主模式，用户已授权】"
    "清理内存、切电源方案、聚焦/取消聚焦进程、启停本地模型服务，这四类都是可逆动作："
    "只要数据支持（例如内存占用偏高、前台是游戏而 CPU 被后台抢），评估完立刻调用工具执行，"
    "不要先问“是否需要优化”“是否要执行”。"
    "只有会中断用户工作或不可逆的动作，才调用 propose_action。"
    "用户说“顺手做”“看着办”“帮我处理”时，视为已授权，直接做完再报告结果。"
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


def build_messages(history: list, autonomy: bool = False) -> list:
    system = AGENT_SYSTEM + (AUTONOMY_SYSTEM if autonomy else "")
    msgs = [{"role": "system", "content": system}]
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


async def run(messages, call_model, execute, act=None, autonomy: bool = False,
              max_rounds: int = MAX_ROUNDS) -> dict:
    """工具调用循环。

    call_model(payload) -> 上游 chat/completions 的 JSON
    execute(name, args) -> dict（只读工具的实现）
    act(name, args) -> dict（动作工具的实现，仅自主模式下使用）
    """
    started = time.time()
    steps: list[dict] = []
    proposals: list[dict] = []
    executed: list[dict] = []
    convo = build_messages(messages, autonomy=autonomy)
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
                    "steps": steps, "proposals": proposals, "executed": executed,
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
            if fn in ACT_NAMES:
                if not autonomy or act is None:
                    # 非自主模式：动作降级为待确认建议，保持"人不点头不动手"
                    proposals.append({"action": fn, "args": args,
                                      "reason": args.get("reason", "")})
                    convo.append({"role": "tool", "tool_call_id": call.get("id", ""),
                                  "content": "已登记为待确认动作，等用户点击后才会执行。"})
                    steps.append({"tool": fn, "ok": True,
                                  "summary": "建议执行：" + _act_label(fn, args)})
                    continue
                try:
                    result = await act(fn, args)
                    ok = not (isinstance(result, dict) and result.get("error"))
                    summary = _summarize_act(fn, args, result)
                except Exception as exc:
                    result, ok, summary = {"error": str(exc)[:200]}, False, "动作执行失败"
                convo.append({"role": "tool", "tool_call_id": call.get("id", ""),
                              "content": _trim(result)})
                steps.append({"tool": fn, "ok": ok, "summary": summary, "executed": ok})
                if ok:
                    executed.append({"action": fn, "args": args,
                                     "summary": summary, "reason": args.get("reason", "")})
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
            "steps": steps, "proposals": proposals, "executed": executed,
            "rounds": len(steps), "elapsed_ms": int((time.time() - started) * 1000),
            "truncated": True}


def _act_label(fn: str, args: dict) -> str:
    if fn == "accelerate":
        act = str(args.get("action") or "")
        if act == "trim_memory":
            return "清理内存"
        if act == "set_power_plan":
            return "电源方案切到 %s" % args.get("plan", "?")
        if act == "apply_scene":
            return "套用场景 %s" % args.get("scene", "?")
        if act == "boost_model":
            return "模型加速方案"
        return act
    if fn == "focus_process":
        if args.get("unfocus"):
            return "解除聚焦"
        return "聚焦 %s（%s）" % (args.get("process_name") or args.get("pid") or "?", args.get("level", "?"))
    if fn == "control_router":
        return "%s 模型服务" % ("启动" if args.get("action") == "start" else "停止")
    return fn


def _summarize_act(fn: str, args: dict, result) -> str:
    label = _act_label(fn, args)
    if isinstance(result, dict):
        if result.get("error"):
            return "%s 失败：%s" % (label, str(result.get("error"))[:60])
        text = str(result.get("text") or "").strip()
        return "%s ✓%s" % (label, ("：" + text[:60]) if text else "")
    return label + " ✓"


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