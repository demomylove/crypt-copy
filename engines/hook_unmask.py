#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hook_unmask.py — 让 bot.py 读到反推出来的真实币种（只读 unmask.json，不动任何交易逻辑）

在 bot.py 里的用法（3 行，加在 open_positions 结算/推送之前即可）：
    from hook_unmask import attach_inst_ids
    attach_inst_ids(state["open_positions"])
"""
import json, os

UNMASK = os.environ.get("UNMASK_MAP") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "unmask.json")


def load():
    try:
        with open(UNMASK) as f:
            return json.load(f)
    except Exception:
        return {}


def size_scale_of(sub_id, default=1.0):
    """反推档位对应的仓位缩放：ok=1.0、probable=0.5、low_confidence=0（不该跟）"""
    rec = (load() or {}).get(sub_id) or {}
    v = rec.get("size_scale")
    try:
        return float(v) if v is not None else float(default)
    except Exception:
        return float(default)


def attach_inst_ids(open_positions):
    """把 unmask.json 里解析出的 inst_id 补进模拟盘的 open_positions（原地修改，幂等）。"""
    m = load()
    n = 0
    for sid, pos in (open_positions or {}).items():
        rec = m.get(sid) or {}
        inst = rec.get("instId")
        if not inst:
            continue
        changed = False
        # 显示用：entry_px 为空时补上反推开仓价（hidden 标记不动，结算仍走官方 pnlRatio）
        px = rec.get("openAvgPx")
        if px and not pos.get("entry_px"):
            pos["entry_px"] = float(px)
            pos["leader_open_px"] = str(px)
            changed = True
        if pos.get("inst_id") != inst:
            pos["inst_id"] = inst
            pos["inst_id_source"] = "unmask"
            pos["unmask_conf"] = rec.get("conf")
            pos["unmask_open_avg_px"] = rec.get("openAvgPx")
            pos["unmask_sz"] = rec.get("sz")
            # probable 档（高置信但次名贴身）→ 账本按 size_scale 减仓
            pos["unmask_status"] = rec.get("status")
            pos["unmask_size_scale"] = rec.get("size_scale", 1.0)
            n += 1
        elif changed:
            n += 1
    return n


def unmask_record(sub_id):
    """返回该 subPosId 的反推记录（没有则 {}）。给 bot.py 的硬闸门用。"""
    try:
        return (load() or {}).get(str(sub_id)) or {}
    except Exception:
        return {}
