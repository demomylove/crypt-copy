#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hl_approval.py — Audited whitelist approval operations for Hyperliquid paper-copy leaders.

Allowed actions (strict whitelist — NEVER auto-resets capital or bypasses 8% halt):
- drain      : Set active leader to lifecycle status 'draining' (reduce-only until flat).
- retire     : Permanently retire a flat (0 open positions) leader & archive to retired_leaders.json.
- add_backup : Activate a freshly scanned, passed backup candidate from hl_leader_scan.json.
"""

import json
import os
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import hl_ledger
import hl_notify

CST = timezone(timedelta(hours=8))
MAX_ACTIVE_LEADERS = 6
SCAN_MAX_AGE_SEC = 26 * 3600  # daily scan window + 2h margin


def _utc_now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cst_now_str():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M CST")


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json_atomic(path, data):
    hl_ledger.atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def _check_live_72h_activity(addr, max_inactive_h=72.0):
    """Verify candidate has real on-chain fills & at least 1 Open fill within max_inactive_h."""
    try:
        req = urllib.request.Request(
            "https://api.hyperliquid.xyz/info",
            data=json.dumps({"type": "userFills", "user": addr}).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "hl-approval/1.0", "Connection": "close"},
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            fills = json.loads(r.read().decode("utf-8")) or []
    except Exception:
        return True, ""
    if not fills:
        return False, "链上无任何历史成交记录，拒绝启用"
    now_ms = int(time.time() * 1000)
    last_h = (now_ms - int(fills[0].get("time") or 0)) / 3600000.0
    if last_h > max_inactive_h:
        return False, f"链上已静默 {last_h:.0f}h（超过 {max_inactive_h:.0f}h 上限），疑似躺平老仓，拒绝启用"
    cutoff_ms = now_ms - int(max_inactive_h * 3600 * 1000)
    opens = [x for x in fills if int(x.get("time") or 0) >= cutoff_ms and str(x.get("dir") or "").startswith("Open")]
    if not opens:
        return False, f"近 {max_inactive_h:.0f}h 无任何新开仓（仅平仓/减仓），拒绝启用"
    return True, ""


def _append_audit(base_dir, record):
    path = os.path.join(base_dir, "hl_actions_audit.jsonl")
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def execute_action(base_dir, action, code, *, remote_addr="dashboard", push_feishu=True):
    """
    Execute a whitelisted manual approval action.
    Returns (http_status: int, result_dict: dict).
    """
    action = str(action or "").strip().lower()
    code = str(code or "").strip()
    if action not in ("drain", "retire", "add_backup"):
        return 400, {"ok": False, "error": f"不支持的操作类型: {action}"}
    if not code or not code.startswith("HL_") or code == "HL_RESONANCE":
        return 400, {"ok": False, "error": f"无效的 Hyperliquid 单人交易员代码: {code}"}

    leaders_path = os.path.join(base_dir, "hl_leaders.json")
    retired_path = os.path.join(base_dir, "retired_leaders.json")
    scan_path = os.path.join(base_dir, "hl_leader_scan.json")
    rebal_path = os.path.join(base_dir, "hl_rebalance.json")

    cfg = _read_json(leaders_path, {})
    leaders = list(cfg.get("leaders") or [])
    retired = list(_read_json(retired_path, []) or [])
    retired_set = set(retired)

    if action == "drain":
        target = next((x for x in leaders if x.get("code") == code), None)
        if not target:
            return 404, {"ok": False, "error": f"未在 hl_leaders.json 中找到 {code}"}
        if target.get("status") == "retired" or code in retired_set:
            return 400, {"ok": False, "error": f"{code} 已退役，无法切只减仓"}
        if target.get("status") == "draining":
            return 200, {"ok": True, "message": f"{target.get('name', code)} 已处于只减仓(draining)状态"}

        target["status"] = "draining"
        cfg["leaders"] = leaders
        _write_json_atomic(leaders_path, cfg)

        st_path = os.path.join(base_dir, f"state_{code}.json")
        tr_path = os.path.join(base_dir, f"trades_{code}.jsonl")
        st = hl_ledger.load_state(base_dir, code, st_path, tr_path)
        if st:
            st["lifecycle_status"] = "draining"
            hl_ledger.commit_ledger(base_dir, code, st, new_events=[], state_path=st_path, trades_path=tr_path)

        msg = f"已将 {target.get('name', code)} ({code}) 切换为只减仓(draining)，不再新开/加仓，持仓归零后将自动退役。"
        _append_audit(base_dir, {
            "ts": _utc_now_iso(), "action": "drain", "code": code,
            "name": target.get("name"), "remote": remote_addr, "message": msg,
        })
        if push_feishu:
            hl_notify.send_card(
                f"✅ [HL 人工审批] 切只减仓 · {target.get('name', code)}",
                [msg, f"时间：{_cst_now_str()}"],
                color="orange",
                buttons=[("📊 打开看板", hl_notify.action_url(), "default")],
                base_dir=base_dir,
            )
        return 200, {"ok": True, "action": "drain", "code": code, "message": msg}

    if action == "retire":
        target = next((x for x in leaders if x.get("code") == code), None)
        if not target and code in retired_set:
            return 200, {"ok": True, "message": f"{code} 已在退役名单中"}
        if not target:
            return 404, {"ok": False, "error": f"未找到交易员 {code}"}

        st_path = os.path.join(base_dir, f"state_{code}.json")
        tr_path = os.path.join(base_dir, f"trades_{code}.jsonl")
        st = hl_ledger.load_state(base_dir, code, st_path, tr_path) or _read_json(st_path, {})
        open_n = len((st or {}).get("open_positions") or {})
        if open_n > 0:
            return 400, {
                "ok": False,
                "error": f"{target.get('name', code)} 当前仍有 {open_n} 笔在持仓位，禁止直接退役；请先点「切只减仓(draining)」待持仓归零后再退役。",
            }

        target["status"] = "retired"
        target["retired_at"] = _utc_now_iso()
        cfg["leaders"] = leaders

        # Record remaining flat cash + cumulative slot_history into retired_capital_queue
        rem_cash = round(float((st or {}).get("cash_balance") or (st or {}).get("last_equity") or 0.0), 4)
        start_cap = round(float(target.get("initial_capital") or (st or {}).get("initial_capital") or 1000.0), 4)
        orig_slot_cap = round(float(target.get("original_slot_capital") or (st or {}).get("original_slot_capital") or start_cap), 4)
        prev_hist = list(target.get("slot_history") or (st or {}).get("slot_history") or [])
        this_term = {
            "code": code,
            "name": target.get("name") or code,
            "start_eq": start_cap,
            "end_eq": rem_cash,
            "pnl": round(rem_cash - start_cap, 4),
            "wins": int((st or {}).get("wins") or 0),
            "losses": int((st or {}).get("losses") or 0),
            "halt_reason": (st or {}).get("halt_reason"),
            "retired_at": target["retired_at"],
        }
        slot_hist = prev_hist + [this_term]
        q = list(cfg.get("retired_capital_queue") or [])
        if rem_cash > 0 and not any(x.get("from_code") == code for x in q):
            q.append({
                "from_code": code,
                "from_name": target.get("name") or code,
                "amount": rem_cash,
                "original_slot_capital": orig_slot_cap,
                "inherited_pnl": round(rem_cash - orig_slot_cap, 4),
                "slot_history": slot_hist,
                "retired_at": target["retired_at"],
                "claimed_by": None,
            })
            cfg["retired_capital_queue"] = q

        _write_json_atomic(leaders_path, cfg)

        if code not in retired_set:
            retired.append(code)
            _write_json_atomic(retired_path, retired)

        if st:
            st["lifecycle_status"] = "retired"
            st["retired_at"] = _utc_now_iso()
            hl_ledger.commit_ledger(base_dir, code, st, new_events=[], state_path=st_path, trades_path=tr_path)

        # Immediately reflect in hl_rebalance.json snapshot
        reb = _read_json(rebal_path, {})
        if isinstance(reb, dict):
            if isinstance(reb.get("active"), list):
                reb["active"] = [r for r in reb["active"] if r.get("code") != code]
            rhl = set(reb.get("retired_hl") or [])
            rhl.add(code)
            reb["retired_hl"] = sorted(rhl)
            _write_json_atomic(rebal_path, reb)

        eq_str = f"{float((st or {}).get('last_equity') or 0):.2f} U" if st else "-"
        msg = f"已正式退役并归档 {target.get('name', code)} ({code})，封存净值 {eq_str}（历史账本与流水完整保留）。"
        _append_audit(base_dir, {
            "ts": _utc_now_iso(), "action": "retire", "code": code,
            "name": target.get("name"), "equity": (st or {}).get("last_equity"),
            "remote": remote_addr, "message": msg,
        })
        if push_feishu:
            hl_notify.send_card(
                f"✅ [HL 人工审批] 已退役 · {target.get('name', code)}",
                [msg, f"时间：{_cst_now_str()}"],
                color="green",
                buttons=[("📊 查看看板与替补池", hl_notify.action_url(), "primary")],
                base_dir=base_dir,
            )
        return 200, {"ok": True, "action": "retire", "code": code, "message": msg}

    # action == "add_backup"
    if code in retired_set:
        return 400, {"ok": False, "error": f"{code} 属于已退役交易员，不允许通过替补一键重开"}
    existing_active = [x for x in leaders if x.get("status") != "retired"]
    if any(x.get("code") == code for x in existing_active):
        return 400, {"ok": False, "error": f"{code} 已在活跃列表中"}
    if len(existing_active) >= MAX_ACTIVE_LEADERS:
        return 400, {"ok": False, "error": f"活跃席位已达上限 ({MAX_ACTIVE_LEADERS})，请先退役旧交易员"}

    scan = _read_json(scan_path, {})
    scan_ts = float(scan.get("scan_ts") or 0.0)
    cand = None
    if scan.get("status") == "ok" and scan_ts > 0 and (time.time() - scan_ts) <= SCAN_MAX_AGE_SEC:
        cand = next((x for x in (scan.get("passed") or []) if x.get("code") == code), None)

    # Fallback: allow freshly scouted Hyperdash smart-money candidates from multi_scout.json
    if not cand:
        ms = _read_json(os.path.join(base_dir, "multi_scout.json"), {})
        for it in ((ms.get("hyperdash") or {}).get("items") or []):
            addr = str(it.get("address") or "").strip()
            if not addr.startswith("0x") or len(addr) < 12:
                continue
            h_code = f"HL_{addr[2:10].lower()}"
            if h_code == code:
                cand = {
                    "code": h_code,
                    "address": addr,
                    "name": f"[HL] {addr[:6]}..{addr[-4:]}",
                    "source": "hyperdash",
                }
                break

    if not cand or not cand.get("address"):
        return 404, {"ok": False, "error": f"{code} 不在最新扫描或 Hyperdash 聪明钱替补名单中"}
    cand_addr_l = str(cand.get("address") or "").strip().lower()
    dup_active = next((x for x in existing_active if str(x.get("address") or "").strip().lower() == cand_addr_l), None)
    if dup_active:
        return 400, {"ok": False, "error": f"地址 {cand['address'][:10]}.. 已在活跃席位 {dup_active.get('code')} 中，禁止重复上岗"}

    act_ok, act_err = _check_live_72h_activity(cand["address"], max_inactive_h=72.0)
    if not act_ok:
        return 400, {"ok": False, "error": f"{code} {act_err}"}

    INHERIT_CAPITAL = False  # 2026-12-03 user decision: per-trader 1000 accounting, no capital inheritance
    # Inherit remaining capital + cumulative loss history from oldest unclaimed retired slot
    q = list(cfg.get("retired_capital_queue") or [])
    inherited_slot = next((x for x in q if INHERIT_CAPITAL and not x.get("claimed_by") and x.get("status") != "written_off" and float(x.get("amount") or 0.0) > 0), None)
    if inherited_slot is not None:
        init_cap = round(float(inherited_slot["amount"]), 4)
        orig_slot_cap = round(float(inherited_slot.get("original_slot_capital") or 1000.0), 4)
        inherited_pnl = round(init_cap - orig_slot_cap, 4)
        inherited_from = inherited_slot.get("from_code")
        slot_history = list(inherited_slot.get("slot_history") or [])
        if not slot_history and inherited_from:
            slot_history = [{
                "code": inherited_from,
                "name": inherited_slot.get("from_name") or inherited_from,
                "start_eq": orig_slot_cap,
                "end_eq": init_cap,
                "pnl": inherited_pnl,
                "retired_at": inherited_slot.get("retired_at"),
            }]
        inherited_slot["claimed_by"] = code
        inherited_slot["claimed_at"] = _utc_now_iso()
        cfg["retired_capital_queue"] = q
    else:
        init_cap = round(float(cfg.get("default_initial_capital", 1000.0)), 4)
        orig_slot_cap = init_cap
        inherited_pnl = 0.0
        inherited_from = None
        slot_history = []

    new_entry = {
        "code": code,
        "name": cand.get("name") or code,
        "address": cand["address"],
        "status": "active",
        "initial_capital": init_cap,
        "original_slot_capital": orig_slot_cap,
        "inherited_pnl": inherited_pnl,
        "inherited_from": inherited_from,
        "slot_history": slot_history,
        "max_lever": float(cfg.get("default_max_lever", 3.0)),
        "added_from_scan": scan.get("scan_id"),
        "added_at": _utc_now_iso(),
    }
    leaders.append(new_entry)
    cfg["leaders"] = leaders
    _write_json_atomic(leaders_path, cfg)

    # Immediately reflect in hl_rebalance.json (remove from backups AND append to active)
    reb = _read_json(rebal_path, {})
    if isinstance(reb, dict):
        if isinstance(reb.get("backups"), list):
            reb["backups"] = [b for b in reb["backups"] if b.get("code") != code]
        act = list(reb.get("active") or [])
        if not any(r.get("code") == code for r in act):
            act.append({
                "code": code,
                "name": new_entry["name"],
                "address": new_entry["address"],
                "lifecycle_status": "active",
                "halted": False,
                "eq": round(new_entry["initial_capital"], 2),
                "roi_pct": 0.0,
                "cur_dd_pct": 0.0,
                "n_open": 0,
                "n_close": 0,
                "age_days": 0.0,
                "leader_eq": round(float(cand.get("live_equity") or 0.0), 0),
                "eff_lev": round(float(cand.get("eff_leverage") or 0.0), 1),
                "freq_day": round(float(cand.get("orders_per_day") or 0.0), 1),
                "hip3_pct": round(float(cand.get("hip3_pct") or 0.0), 3),
                "avg_slip_bp": 0.0,
                "status": "ok",
                "hard_alerts": [],
                "soft_alerts": [],
                "evaluable": False,
            })
            reb["active"] = act
        _write_json_atomic(rebal_path, reb)

    cap_desc = (
        f"继承已退役席位 {inherited_from} 剩余本金 {init_cap:.2f} U（原始席位本金 {orig_slot_cap:.0f} U）"
        if inherited_from
        else f"新席位本金 {init_cap:.2f} U"
    )
    msg = (
        f"已从批次 {scan.get('scan_id')} 启用新替补 {new_entry['name']} ({code})，"
        f"{cap_desc}，按 {cfg.get('rule_version', 'v2.5-revA')} 规则运行（杠杆上限 {new_entry['max_lever']:.0f}x，忽略存量旧仓）。"
    )
    _append_audit(base_dir, {
        "ts": _utc_now_iso(), "action": "add_backup", "code": code,
        "name": new_entry["name"], "scan_id": scan.get("scan_id"),
        "initial_capital": init_cap, "inherited_from": inherited_from,
        "original_slot_capital": orig_slot_cap,
        "remote": remote_addr, "message": msg,
    })
    if push_feishu:
        hl_notify.send_card(
            f"✅ [HL 人工审批] 已启用替补 · {new_entry['name']}",
            [msg, f"时间：{_cst_now_str()}"],
            color="green",
            buttons=[("📊 打开看板查看", hl_notify.action_url(), "primary")],
            base_dir=base_dir,
        )
    return 200, {"ok": True, "action": "add_backup", "code": code, "message": msg}
