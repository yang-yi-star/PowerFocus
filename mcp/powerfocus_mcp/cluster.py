# -*- coding: utf-8 -*-
"""PowerFocus 多设备算力融合 · 均级调度（Level-Even Scheduling）纯函数层。

来源（2026-12-16 调研，详见 docs/cluster-fusion-research-20261216.md）：
用户提出的「5 / 15 / 100 / 150 取平均 → 不足的补一个平均数 → 统一算这个级别」，
在数学上等价于：

    U   = mean(c_i)                  # 统一等级
    缺口_i = max(0, U - c_i)          # 需要别人补的
    盈余_i = max(0, c_i - U)          # 能补别人的
    恒等式: Σ缺口_i == Σ盈余_i        # 因为 U 是均值，账必然平
    w_i = c_i / Σ c_j                # water-filling：让各设备同时完工的工作份额

「补齐」不是凭空加算力，而是把缺口设备名下的那份工作交给盈余设备执行；
对外则表现为所有设备按同一个 U 级标准交付。弱设备可选按 drop_below 剔除
（Prima.cpp/Halda 的实证：6 台设备可能比 3 台慢）。

本模块只做纯计算：不联网、不起进程、不读写文件，可被只读 MCP 工具直接调用。
"""
from __future__ import annotations

from typing import Any, Iterable

__all__ = ["level_plan", "route_plan"]


def _as_devices(devices: Iterable[Any]) -> list[dict[str, Any]]:
    if not isinstance(devices, (list, tuple)) or len(devices) == 0:
        raise ValueError("devices 不能为空，至少给一台设备的 {name, score}")
    out: list[dict[str, Any]] = []
    for i, d in enumerate(devices):
        if not isinstance(d, dict):
            raise ValueError("devices[%d] 必须是对象 {name, score}" % i)
        raw_name = d.get("name")
        name = str(raw_name).strip() if raw_name not in (None, "") else "dev%d" % (i + 1)
        if not name:
            name = "dev%d" % (i + 1)
        try:
            score = float(d.get("score"))
        except (TypeError, ValueError):
            raise ValueError("devices[%d].score 必须是数字" % i)
        if score != score or score in (float("inf"), float("-inf")):
            raise ValueError("devices[%d].score 必须是有限数字" % i)
        if score <= 0:
            raise ValueError("devices[%d].score 必须 > 0" % i)
        out.append({"name": name, "score": score})
    names = [d["name"] for d in out]
    if len(set(names)) != len(names):
        raise ValueError("devices.name 不能重复")
    return out


def level_plan(devices: Iterable[Any], drop_below: float = 0.0) -> dict[str, Any]:
    """均级调度账本。

    devices: [{name, score}]，score 为同一基准下的实测算力（如 decode tok/s），> 0。
    drop_below: 0~1。score < drop_below × 当前平均分的设备剔除出池，再重算 U；
                0（默认）表示不剔除。
    """
    devs = _as_devices(devices)
    try:
        drop = float(drop_below or 0.0)
    except (TypeError, ValueError):
        raise ValueError("drop_below 必须是 0~1 之间的数字")
    if drop < 0.0 or drop >= 1.0:
        raise ValueError("drop_below 取值范围 [0, 1)")

    excluded: list[dict[str, Any]] = []
    active = list(devs)
    while drop > 0 and len(active) > 1:
        mean0 = sum(d["score"] for d in active) / len(active)
        keep_mask = [d["score"] >= drop * mean0 for d in active]
        if all(keep_mask):
            break
        for d, keep in zip(active, keep_mask):
            if not keep:
                excluded.append({
                    "name": d["name"],
                    "score": round(d["score"], 4),
                    "reason": "score < drop_below(%.2f) × 平均(%.2f)" % (drop, mean0),
                })
        active = [d for d, keep in zip(active, keep_mask) if keep]

    n = len(active)
    total = sum(d["score"] for d in active)
    level = total / n

    rows: list[dict[str, Any]] = []
    for d in active:
        s = d["score"]
        if abs(s - level) < 1e-9:
            role = "balanced"
        elif s > level:
            role = "supplier"
        else:
            role = "receiver"
        rows.append({
            "name": d["name"],
            "score": round(s, 4),
            "level_units": round(s / level, 4),      # 相当于几个「平均级」
            "work_share": round(s / total, 6),       # water-filling：让其同时完工
            "deficit": round(max(0.0, level - s), 4),
            "surplus": round(max(0.0, s - level), 4),
            "role": role,
        })

    deficits = sum(max(0.0, level - d["score"]) for d in active)
    surpluses = sum(max(0.0, d["score"] - level) for d in active)
    return {
        "ok": True,
        "policy": "level-even",
        "level": round(level, 4),                 # 统一等级 U，与 score 同单位
        "n_active": n,
        "aggregate": round(total, 4),             # 并行可加时 = 集群总吞吐
        "n_excluded": len(excluded),
        "conservation": {
            "deficit_total": round(deficits, 4),
            "surplus_total": round(surpluses, 4),
            "balanced": abs(deficits - surpluses) < 1e-6,
        },
        "devices": rows,
        "excluded": excluded,
        "note": ("U = 活跃设备平均分；每台设备领 1 个 U 级名额：低于 U 的缺口由高于 U 的盈余补齐，"
                 "合计量恒等于 Σscore。work_share 是让各设备同时完工的分配比例（water-filling）。"),
    }


# ---------------------------------------------------------------- 路由（最早完成时间）

# 没给 prefill 速度时的缺省假设：prefill 吞吐 ≈ decode 的 30 倍（本机 Qwen3-8B 实测约 40 倍）。
DEFAULT_PREFILL_RATIO = 30.0


def route_plan(nodes: Iterable[Any], prompt_tokens: int | float = 0,
               max_tokens: int | float = 128) -> dict[str, Any]:
    """按「预计完成时间」给候选节点排序（最早完成者胜）。

    nodes: [{name, score, prefill_tps?, queue_sec?}]
      - score: 实测 decode 速度（tok/s），必须 > 0
      - prefill_tps: 实测 prefill 速度（tok/s）；缺省按 score × 30 估算
      - queue_sec: 该节点当前排队/在途预计耗时（秒），缺省 0
    估算公式：
      est = queue_sec + prompt_tokens / prefill_tps + max_tokens / score
    """
    if not isinstance(nodes, (list, tuple)) or len(nodes) == 0:
        raise ValueError("nodes 不能为空，至少给一台设备")
    try:
        p_tok = float(prompt_tokens or 0)
    except (TypeError, ValueError):
        raise ValueError("prompt_tokens 必须是数字")
    try:
        m_tok = float(max_tokens)
    except (TypeError, ValueError):
        raise ValueError("max_tokens 必须是数字")
    if p_tok < 0:
        raise ValueError("prompt_tokens 不能为负")
    if m_tok <= 0:
        raise ValueError("max_tokens 必须 > 0")

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, n in enumerate(nodes):
        if not isinstance(n, dict):
            raise ValueError("nodes[%d] 必须是对象 {name, score}" % i)
        name = str(n.get("name") or "node%d" % (i + 1)).strip() or "node%d" % (i + 1)
        if name in seen:
            raise ValueError("nodes.name 不能重复")
        seen.add(name)
        try:
            score = float(n.get("score"))
        except (TypeError, ValueError):
            raise ValueError("nodes[%d].score 必须是数字" % i)
        if score != score or score <= 0 or score in (float("inf"), float("-inf")):
            raise ValueError("nodes[%d].score 必须 > 0" % i)
        raw_prefill = n.get("prefill_tps", n.get("prefill"))
        if raw_prefill in (None, ""):
            prefill = score * DEFAULT_PREFILL_RATIO
        else:
            try:
                prefill = float(raw_prefill)
            except (TypeError, ValueError):
                raise ValueError("nodes[%d].prefill_tps 必须是数字" % i)
            if prefill != prefill or prefill <= 0 or prefill in (float("inf"), float("-inf")):
                raise ValueError("nodes[%d].prefill_tps 必须 > 0" % i)
        try:
            queue = float(n.get("queue_sec") or 0.0)
        except (TypeError, ValueError):
            raise ValueError("nodes[%d].queue_sec 必须是数字" % i)
        if queue != queue or queue < 0:
            raise ValueError("nodes[%d].queue_sec 不能为负" % i)
        prefill_sec = p_tok / prefill
        decode_sec = m_tok / score
        total = queue + prefill_sec + decode_sec
        rows.append({
            "name": name,
            "score": round(score, 4),
            "prefill_tps": round(prefill, 4),
            "queue_sec": round(queue, 4),
            "prefill_sec": round(prefill_sec, 4),
            "decode_sec": round(decode_sec, 4),
            "est_total_sec": round(total, 4),
        })

    rows.sort(key=lambda r: (r["est_total_sec"], r["name"]))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return {
        "ok": True,
        "policy": "earliest-finish",
        "best": rows[0]["name"],
        "prompt_tokens": round(p_tok, 2),
        "max_tokens": round(m_tok, 2),
        "ranking": rows,
    }