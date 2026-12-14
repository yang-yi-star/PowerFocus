# -*- coding: utf-8 -*-
"""pf —— PowerFocus 命令行。不开界面，直接在终端调度本机算力。

设计原则
========
1. **一条命令只做一件事**，参数用平白的名字，不用 JSON。
2. 所有动作最终都落到内核的 action 白名单，不新造语义。
3. 客户端侧再做一次白名单校验：写错的动作名不会被发进内核。
4. 输出给人看，也给 AI 看（`--json` 出机器可读）。

用法
====
    pf                      # 等同 pf status
    pf status               # 整机 + 调度 + 模型服务状态
    pf procs [关键词]       # 进程表（按内存）
    pf models               # 模型注册表与档位
    pf load Qwen3-8B        # 加载模型开推理服务（默认端口 8081）
    pf unload               # 停掉推理服务
    pf chat "你好" --model Qwen3-8B
    pf boost <gguf路径|模型名> [--profile safe_8k] [--apply]
    pf focus <进程名或PID>  # 聚焦（GodMode）
    pf unfocus
    pf trim                 # 内存回收
    pf scenes               # 场景列表
    pf scene gaming         # 应用场景
    pf health               # 内核存活与通道

    pf rules                # 规则总览（引擎状态、触发次数、生效进程）
    pf rules templates      # 列出可用的停用模板
    pf rules use <名字>      # 启用某条模板
    pf rules add --name 压下载 --process "Thunder|aria2c" --on-start --action demote
    pf rules add --name 推理前置 --process llama-server --cpu-gt 3 --action focus --mode godmode
    pf rules add --name X --process Y --on-start --action focus --mode aggressive
    pf rules rm --name X    # 删除
    # add 会先算「这条规则现在会命中几个进程」，命中面过大直接中止（防正则写宽压错人）

端口说明：内核历史上把推理服务端口默认成 8080，而 8080 常被别的程序占着
（本机是 DeepSeek Harness）。所以 pf 默认用 8081，可用 --port 覆盖。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp" / "powerfocus_mcp"))
import direct  # noqa: E402
import train  # noqa: E402

# Windows 控制台默认 GBK，中文进程名会变乱码；统一按 UTF-8 输出。
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

DEFAULT_PORT = int(os.environ.get("POWERFOCUS_LLAMA_PORT") or 8081)
MODEL_KEY_FILE = ROOT / ".model_key"

# 只放行这些 action：写错的名字不会被下发内核
WRITABLE = {
    "status", "focus", "unfocus", "set_priority", "set_power_plan",
    "trim_memory", "set_io_priority", "set_net_qos", "apply_scene",
    "list_scenes", "list_apps", "request_power", "release_power",
    "list_requests", "mem_guard", "router_status", "list_model_profiles",
    "model_identity", "start_router", "stop_router", "boost_model",
    "suspend_process", "resume_process",
    # 规则引擎（阶段四）：启停、清单、重载
    "start_rules", "stop_rules", "list_rules", "apply_rules",
}


# ---------------------------------------------------------------- 基础

def kernel():
    d = direct.DirectKernel.discover(os.environ.get("POWERFOCUS_ROOT"))
    if d is None:
        die("找不到 PowerFocus 内核目录。请设置 POWERFOCUS_ROOT 指向安装目录。")
    return d


def die(msg: str, code: int = 2):
    print(msg, file=sys.stderr)
    raise SystemExit(code)


def act(cmd: dict, timeout: float = 30.0, quiet: bool = False):
    """下发一条内核动作，返回回执文本。"""
    action = str(cmd.get("action") or "")
    if action not in WRITABLE:
        die("拒绝执行：动作 '%s' 不在白名单内。" % action)
    d = kernel()
    ok, text = d.call(cmd, timeout=timeout)
    if not quiet:
        print(text.strip())
    return ok, text


def out(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- 推理服务

def model_key() -> str:
    try:
        return MODEL_KEY_FILE.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""


def http_json(port: int, path: str, payload: dict | None = None, timeout: float = 20.0):
    url = "http://127.0.0.1:%d%s" % (port, path)
    headers = {"Authorization": "Bearer " + model_key()} if model_key() else {}
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST" if body else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def port_busy(port: int) -> bool:
    try:
        conn = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-NetTCPConnection -LocalPort %d -State Listen -ErrorAction SilentlyContinue)"
             " | Select-Object -First 1 -ExpandProperty OwningProcess" % port],
            capture_output=True, text=True, timeout=10)
        return bool(conn.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


# ---------------------------------------------------------------- 子命令

def cmd_status(args):
    d = kernel()
    info = d.describe()
    st = d.status()
    print("内核   %s  %s" % (info["kernel"], "在线" if info["kernel_alive"] else "离线"))
    if st:
        print("时间   %s" % st.get("time", "-"))
        plan = str(st.get("power_plan") or "")
        if "高性能" in plan:
            plan = "高性能"
        elif "平衡" in plan:
            plan = "平衡"
        if plan:
            print("电源   %s" % plan)
        if st.get("target_name"):
            print("聚焦   %s (PID %s) %s" % (st.get("target_name"), st.get("target_pid"),
                                            st.get("focus_mode") or ""))
        else:
            print("聚焦   无")
        top = st.get("top_cpu") or []
        if top:
            brief = ", ".join("%s %s%%" % (t.get("name"), t.get("cpu_pct")) for t in top[:3])
            print("忙     %s" % brief)
    ok, text = d.call({"action": "router_status", "port": args.port}, timeout=15)
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else "-"
    print("模型   %s" % first)
    if args.json:
        out({"kernel": info, "snapshot": st, "router": text})


def cmd_procs(args):
    d = kernel()
    items = d.processes(limit=200)
    q = (args.query or "").strip().lower()
    if q:
        items = [i for i in items if q in str(i["name"]).lower() or q == str(i["pid"])]
    if args.json:
        out(items)
        return
    print("%-28s %-8s %10s" % ("进程", "PID", "内存MB"))
    for i in items[:args.limit]:
        print("%-28s %-8s %10s" % (i["name"][:28], i["pid"], i["mem_mb"]))


def cmd_models(args):
    act({"action": "list_model_profiles"}, timeout=30)


def cmd_load(args):
    port = args.port
    if port_busy(port):
        die("端口 %d 已被占用。换一个：pf load %s --port 8082" % (port, args.model or ""))
    cmd = {"action": "start_router", "port": port, "timeout_sec": 120}
    if args.model:
        cmd["model"] = args.model
    ok, text = act(cmd, timeout=180)
    if not ok:
        print("\n模型没起来。用 `pf models` 看可用模型名，再 `pf load <名字>`。")
        sys.exit(2)
    print("\n已就绪：http://127.0.0.1:%d/v1   （鉴权用 %s）" % (port, MODEL_KEY_FILE))
    try:
        data = http_json(port, "/v1/models", timeout=10)
        ids = [m.get("id") for m in data.get("data", [])]
        print("可调用模型：%s" % ", ".join(ids))
    except (urllib.error.URLError, OSError, ValueError) as e:
        print("（列举模型失败：%s）" % e)


def cmd_unload(args):
    act({"action": "stop_router"}, timeout=60)


def cmd_chat(args):
    port = args.port
    payload = {
        "model": args.model,
        "messages": [{"role": "user", "content": args.text}],
        "max_tokens": args.max_tokens,
        "temperature": args.temperature,
    }
    try:
        r = http_json(port, "/v1/chat/completions", payload, timeout=args.timeout)
    except urllib.error.HTTPError as e:
        die("模型服务返回 %s：%s" % (e.code, e.read().decode("utf-8", "replace")[:300]))
    except (urllib.error.URLError, OSError) as e:
        die("连不上 %d 端口的模型服务（%s）。先执行：pf load %s" % (port, e, args.model))
    msg = r["choices"][0]["message"]
    body = (msg.get("content") or "").strip()
    think = (msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
    if think and args.show_think:
        print("[思考]\n%s\n" % think)
    if body:
        print(body)
    elif think:
        # Qwen3 这类推理模型会把 token 先花在思考上，正文可能被挤空。
        # 与其只报“没有正文”，不如把思考末尾给出来，并说清原因。
        print("[正文被思考挤空，以下为思考末尾；加大 --max-tokens 可改善]")
        print(think[-800:])
    else:
        print("（模型没有返回内容）")
    u = r.get("usage") or {}
    print("\n[token] prompt=%s completion=%s" % (u.get("prompt_tokens"), u.get("completion_tokens")))


def cmd_boost(args):
    cmd = {"action": "boost_model", "model": args.model}
    if args.profile:
        cmd["profile"] = args.profile
    if args.ctx:
        cmd["ctx"] = args.ctx
    if args.apply:
        cmd["apply"] = True
    act(cmd, timeout=180)


def cmd_focus(args):
    cmd = {"action": "focus"}
    if str(args.target).isdigit():
        cmd["pid"] = int(args.target)
    else:
        cmd["process_name"] = args.target
    if args.mode:
        cmd["mode"] = args.mode
    act(cmd, timeout=40)


def cmd_unfocus(args):
    act({"action": "unfocus"}, timeout=30)


def cmd_trim(args):
    act({"action": "trim_memory"}, timeout=60)


def cmd_scenes(args):
    act({"action": "list_scenes"}, timeout=20)


def _rule_file(d):
    return d.kernel / "rules.json"


def _load_rules(d):
    p = _rule_file(d)
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except OSError as e:
        die("读不到规则文件 %s（%s）" % (p, e))
    except ValueError as e:
        die("规则文件不是合法 JSON，先修好再动：%s" % e)


def _save_rules(d, cfg):
    p = _rule_file(d)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def cores_hint(pct: float) -> str:
    """把「整机百分比」翻译成人能理解的核数，避免手填时踩坑。"""
    cores = os.cpu_count() or 1
    per = 100.0 / cores
    return "%.1f%% 在这台 %d 核机器上约等于吃满 %.2f 核" % (pct, cores, pct / per)


def build_rule_from_args(args) -> dict:
    """把命令行参数收成一条规则；任何不自洽的组合直接拒绝，不写盘。"""
    name = (args.name or "").strip()
    if not name:
        die("规则必须有名字：--name")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,48}", name):
        die("规则名只能用字母数字 _ . -，3~48 字符（当前 %r）" % name)

    proc = (args.process or "").strip()
    if not proc:
        die("规则必须写 --process（进程名，支持正则），否则无从匹配")
    try:
        re.compile(proc)
    except re.error as e:
        die("--process 不是合法正则：%s" % e)

    action = args.action
    if action not in ("focus", "demote", "ecoqos", "trim", "power"):
        die("--action 只能是 focus / demote / ecoqos / trim / power")

    when = {"process_name": proc}
    if args.on_start:
        when["on_start"] = True
        if args.cpu_gt or args.mem_gt:
            print("提示：on_start 不看 CPU/内存（新进程首次采样必然是 0），"
                  "--cpu-gt / --mem-gt 已忽略")
    else:
        if args.cpu_gt is not None:
            when["cpu_gt_pct"] = args.cpu_gt
        if args.mem_gt is not None:
            when["mem_gt_mb"] = args.mem_gt
        if not args.cpu_gt and not args.mem_gt:
            die("非 on_start 规则至少要有一个判定条件：--cpu-gt 或 --mem-gt")
        when["for_seconds"] = args.for_seconds if args.for_seconds is not None else 3
        print("阈值说明：" + cores_hint(when.get("cpu_gt_pct", 0)))

    then = {"action": action}
    if action == "focus":
        then["mode"] = args.mode or "gentle"
    if action == "demote":
        then["level"] = args.level or "below_normal"

    rule = {"name": name, "enabled": not args.disabled, "when": when, "then": then}
    if args.desc:
        rule["desc"] = args.desc

    if args.until_cpu_lt is not None:
        rule["until"] = {"cpu_lt_pct": args.until_cpu_lt,
                         "for_seconds": args.until_seconds if args.until_seconds is not None else 15}
    elif not args.on_start:
        print("提示：没写 --until-cpu-lt，这条规则的效果会一直保持到进程退出（on_start 常见用法，"
              "CPU 规则一般要写还原条件）")
    return rule


def blast_radius(d, pattern: str) -> list:
    """这条规则现在会命中哪些进程——写规则前先看清影响面，别加完才发现压错了。"""
    try:
        items = d.processes(limit=800)
    except Exception:
        return []
    rx = re.compile(pattern)
    return [i for i in items if rx.search(str(i.get("name") or ""))]


def cmd_rules_add(args):
    d = kernel()
    cfg = _load_rules(d)
    rules = cfg.setdefault("rules", [])
    new = build_rule_from_args(args)

    # 影响面预演：命中多的多半是正则写宽了
    hit = blast_radius(d, new["when"]["process_name"])
    if hit:
        head = ", ".join("%s(%s)" % (h.get("name"), h.get("pid")) for h in hit[:6])
        print("影响面：当前命中 %d 个进程 — %s%s" % (
            len(hit), head, " …" if len(hit) > 6 else ""))
        if len(hit) >= 8:
            print("警告：命中面偏大，正则可能写宽了（例如 node 会命中所有 node 进程）。"
                  "确认无误可加 --force 直接写入")
            if not args.force:
                die("已中止，未写入任何规则")
    else:
        print("影响面：当前没有匹配的进程（规则会等它下次启动）")

    exist = [r for r in rules if r.get("name") == new["name"]]
    if exist and not args.force:
        die("已有同名规则 %s，要覆盖请加 --force" % new["name"])
    if exist:
        rules[:] = [r for r in rules if r.get("name") != new["name"]]

    # 落盘前做一次引擎同类校验：on_start 必须带 process_name（这里必带），
    # 且同一进程不要在两条 on_start 规则里打架（后者会覆盖前者，属隐性坑）
    if new["when"].get("on_start"):
        for r in rules:
            w = r.get("when") or {}
            if w.get("on_start") and str(w.get("process_name")) == new["when"]["process_name"]:
                print("警告：%s 已经对同一进程名做了 on_start，两条会互相覆盖" % r.get("name"))

    rules.append(new)
    _save_rules(d, cfg)
    print("已写入规则 %s -> %s" % (new["name"], _rule_file(d)))

    if not args.no_reload:
        act({"action": "apply_rules"}, timeout=30)
    print("动作：%s%s" % (new["then"]["action"],
                       ("  " + new["then"].get("mode", "") + new["then"].get("level", "")).rstrip()))


def cmd_rules_rm(args):
    d = kernel()
    cfg = _load_rules(d)
    rules = cfg.get("rules") or []
    keep = [r for r in rules if r.get("name") != args.name]
    if len(keep) == len(rules):
        die("没有名为 %s 的规则" % args.name)
    cfg["rules"] = keep
    _save_rules(d, cfg)
    print("已删除规则 %s（剩 %d 条）" % (args.name, len(keep)))
    if not args.no_reload:
        act({"action": "apply_rules"}, timeout=30)


def cmd_rules_templates(args):
    """模板 = rules.json 里 enabled:false 的那几条，直接 use 就能启用一份副本。"""
    d = kernel()
    cfg = _load_rules(d)
    tpl = [r for r in (cfg.get("rules") or []) if not r.get("enabled")]
    if not tpl:
        print("当前没有模板（enabled:false 的规则）。用 pf rules add 自建一条。")
        return
    for r in tpl:
        print("  %-26s %s" % (r.get("name"), r.get("desc") or ""))
    print("\n启用：pf rules use <名字>")


def cmd_rules_use(args):
    d = kernel()
    cfg = _load_rules(d)
    rules = cfg.get("rules") or []
    hit = [r for r in rules if r.get("name") == args.name]
    if not hit:
        die("没有名为 %s 的规则或模板" % args.name)
    hit[0]["enabled"] = True
    _save_rules(d, cfg)
    print("已启用 %s" % args.name)
    if not args.no_reload:
        act({"action": "apply_rules"}, timeout=30)


def cmd_rules(args):
    """规则引擎：show 看总览，start/stop/reload 直接下发给内核。"""
    d = kernel()
    op = getattr(args, "op", "show")
    if op == "add":
        return cmd_rules_add(args)
    if op == "rm":
        if not args.name:
            die("删除规则要指定 --name")
        return cmd_rules_rm(args)
    if op == "templates":
        return cmd_rules_templates(args)
    if op == "use":
        if not args.name:
            die("启用模板要指定 --name")
        return cmd_rules_use(args)
    if op == "start":
        act({"action": "start_rules"}, timeout=40)
        return
    if op == "stop":
        act({"action": "stop_rules"}, timeout=40)
        return
    if op == "reload":
        act({"action": "apply_rules"}, timeout=30)
        return

    # show：规则定义 + 引擎运行状态 + 触发计数 + 当前生效项
    rule_file = d.kernel / "rules.json"
    state_file = d.kernel / "rules_state.json"
    try:
        cfg = json.loads(rule_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        die("读不到规则文件 %s（%s）" % (rule_file, e))
    try:
        st = json.loads(state_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        st = {}

    running = st.get("running")
    print("引擎   %s   规则文件 %s" % (
        "运行中" if running else ("已停止" if running is False else "状态未知"),
        rule_file.name))
    if st.get("time"):
        print("心跳   %s   前台 PID %s" % (st.get("time"), st.get("foreground_pid") or "-"))

    fires = st.get("fire_counts") or {}
    active = {}
    for a in (st.get("rules_active") or []):
        active.setdefault(a.get("rule"), []).append(a)

    print("")
    for r in (cfg.get("rules") or []):
        name = r.get("name")
        flag = "启用" if r.get("enabled") else "停用"
        cnt = fires.get(name, 0)
        live = active.get(name) or []
        line = "  %-24s %s  触发 %s 次" % (name, flag, cnt)
        if live:
            line += "  生效中: " + ", ".join(
                "PID %s(%ss)" % (x.get("pid"), x.get("seconds")) for x in live)
        print(line)
        if r.get("desc"):
            print("      %s" % r["desc"])
    if args.json:
        out({"rules": cfg.get("rules"), "state": st})


def cmd_scene(args):
    act({"action": "apply_scene", "scene": args.name}, timeout=90)


# ---------------------------------------------------------------- 训练接管
# 实现集中在 mcp/powerfocus_mcp/train.py：命令行与 MCP 共用一份，
# 避免「命令行能接管、AI 调不动」的两套逻辑漂移。

TRAIN_PROFILES = train.PROFILES


def kernel_caller(d, timeout: float = 60.0):
    """把 DirectKernel.call(cmd, timeout) 适配成 train 模块要的 call(action, **kw)。"""
    def call(action: str, **kw):
        cmd = {"action": action}
        cmd.update({k: v for k, v in kw.items() if k != "timeout"})
        return d.call(cmd, timeout=float(kw.get("timeout") or timeout))
    return call


def cmd_train(args):
    pid = int(args.pid)
    d = kernel()
    name = train.proc_name(d.processes(limit=400), pid)
    if not name:
        die("找不到 PID %d 的进程（可能已退出）。先用 pf procs 确认。" % pid)
    call = kernel_caller(d)

    if args.release:
        print("释放 PID %d（%s）的训练接管…" % (pid, name))
        r = train.release(call, pid, on_message=print)
        if not r.get("ok"):
            die(r.get("message") or "释放失败")
        print("已还原：优先级 %s，IO %s%s" % (
            r.get("priority"), r.get("io_priority"),
            ("，" + r["guard_note"]) if r.get("guard_note") else ""))
        return

    lvl = train.authorized_level(d.kernel, name)
    print("目标   PID %s  %s" % (pid, name))
    print("档位   %s" % args.profile)
    for k, v in train.plan(pid, name, args.profile, lvl):
        print("  %-14s %s" % (k, v))

    if not args.apply:
        print("\n这是预演，什么都没改。确认后加 --apply 执行。")
        return

    print()
    train.apply(call, pid, name, args.profile, lvl, on_message=print)
    print("\n接管已生效。训练结束后执行：pf train --pid %d --release" % pid)


def cmd_health(args):
    d = kernel()
    info = d.describe()
    if args.json:
        out(info)
        return
    print("根目录   %s" % info["root"])
    print("内核     %s（%s）" % (info["kernel"], "在线" if info["kernel_alive"] else "离线"))
    print("令牌     %s" % ("已就位" if info["token_present"] else "缺失"))
    print("总线     %s" % info["bus_in"])


# ---------------------------------------------------------------- 入口

def build_parser():
    p = argparse.ArgumentParser(
        prog="pf", description="PowerFocus 命令行：不开界面调度本机算力",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help="推理服务端口（默认 8081）")
    sub = p.add_subparsers(dest="cmd")

    def add_port(sp):
        """子命令里也能写 --port；SUPPRESS 保证不覆盖写在命令前面的 --port。"""
        sp.add_argument("--port", type=int, default=argparse.SUPPRESS,
                        help="推理服务端口（默认 8081）")

    s = sub.add_parser("status", help="整机状态")
    add_port(s)
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("procs", help="进程表")
    s.add_argument("query", nargs="?", help="名称子串或 PID")
    s.add_argument("--limit", type=int, default=25)
    s.set_defaults(func=cmd_procs)

    sub.add_parser("models", help="模型注册表与档位").set_defaults(func=cmd_models)

    s = sub.add_parser("load", help="加载模型开推理服务")
    s.add_argument("model", nargs="?", help="模型名（如 Qwen3-8B），省略则由内核按默认加载")
    add_port(s)
    s.set_defaults(func=cmd_load)

    s = sub.add_parser("unload", help="停止推理服务")
    add_port(s)
    s.set_defaults(func=cmd_unload)

    s = sub.add_parser("chat", help="向本地模型发一句话")
    s.add_argument("text")
    s.add_argument("--model", default="Qwen3-8B")
    s.add_argument("--max-tokens", type=int, default=1024)
    s.add_argument("--temperature", type=float, default=0.7)
    s.add_argument("--timeout", type=float, default=300)
    s.add_argument("--show-think", action="store_true", help="显示思考过程")
    add_port(s)
    s.set_defaults(func=cmd_chat)

    s = sub.add_parser("boost", help="按档案调参（默认 dry-run）")
    s.add_argument("model", help="gguf 绝对路径或 preset 名")
    s.add_argument("--profile", help="档位名，如 safe_8k")
    s.add_argument("--ctx", type=int, help="上下文长度")
    s.add_argument("--apply", action="store_true", help="真正执行（会重启模型服务）")
    s.set_defaults(func=cmd_boost)

    s = sub.add_parser("focus", help="聚焦进程")
    s.add_argument("target", help="进程名或 PID")
    s.add_argument("--mode", default="godmode", help="godmode / gentle")
    s.set_defaults(func=cmd_focus)

    sub.add_parser("unfocus", help="解除聚焦").set_defaults(func=cmd_unfocus)
    sub.add_parser("trim", help="内存回收").set_defaults(func=cmd_trim)
    sub.add_parser("scenes", help="场景列表").set_defaults(func=cmd_scenes)

    s = sub.add_parser("scene", help="应用场景")
    s.add_argument("name", help="inference / gaming / relax")
    s.set_defaults(func=cmd_scene)

    s = sub.add_parser("train", help="训练接管：优先/IO/内存守卫（默认预演）")
    s.add_argument("--pid", type=int, required=True, help="训练进程 PID")
    s.add_argument("--profile", default="max", choices=list(TRAIN_PROFILES))
    s.add_argument("--apply", action="store_true", help="真正执行（不加只预演）")
    s.add_argument("--release", action="store_true", help="结束训练，还原原设置")
    s.set_defaults(func=cmd_train)

    sub.add_parser("health", help="内核存活与通道").set_defaults(func=cmd_health)

    s = sub.add_parser("rules", help="规则引擎：总览 / 启停 / 重载 / 增删规则")
    s.add_argument("op", nargs="?", default="show",
                   choices=["show", "start", "stop", "reload", "add", "rm", "templates", "use"])
    s.add_argument("--json", action="store_true", help="show 时输出机器可读")
    # add 用参数；op=add 时才校验必填
    s.add_argument("--name", help="规则名（add/rm/use）")
    s.add_argument("--process", help="进程名，支持正则（add）")
    s.add_argument("--on-start", dest="on_start", action="store_true",
                   help="进程一启动就执行，不看 CPU（add）")
    s.add_argument("--cpu-gt", dest="cpu_gt", type=float, help="CPU 百分比阈值（整机口径）")
    s.add_argument("--mem-gt", dest="mem_gt", type=float, help="内存 MB 阈值")
    s.add_argument("--for-seconds", dest="for_seconds", type=float, help="条件要持续多少秒（默认 3）")
    s.add_argument("--action", choices=["focus", "demote", "ecoqos", "trim", "power"],
                   help="命中后做什么（add）")
    s.add_argument("--mode", choices=["gentle", "aggressive", "godmode"], help="focus 的档位")
    s.add_argument("--level", choices=["idle", "below_normal"], help="demote 的目标")
    s.add_argument("--until-cpu-lt", dest="until_cpu_lt", type=float,
                   choices=None, help="CPU 低于此值时还原")
    s.add_argument("--until-seconds", dest="until_seconds", type=float,
                   help="还原条件要持续多少秒（默认 15）")
    s.add_argument("--desc", help="这条规则干什么用的")
    s.add_argument("--disabled", action="store_true", help="写入但不启用")
    s.add_argument("--force", action="store_true", help="同名覆盖")
    s.add_argument("--no-reload", dest="no_reload", action="store_true", help="不通知内核重载")
    s.set_defaults(func=cmd_rules)
    return p


def main(argv=None):
    p = build_parser()
    args = p.parse_args(argv)
    if not getattr(args, "cmd", None):
        args.func = cmd_status  # 不带子命令 = pf status
    try:
        args.func(args)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())