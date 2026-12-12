#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hl_approval.py — Audited whitelist approval operations for Hyperliquid paper-copy leaders.

Allowed actions (strict whitelist — NEVER auto-resets capital or bypasses 8% halt):
- drain      : Set active leader to lifecycle status 'draining' (reduce-only until flat).
- retire     : Permanently retire a flat (0 open positions) leader & archive to retired_leaders.json.
- add_backup : Activate a freshly scanned, passed backup candidate from hl_leader_scan.json.
"""

import fcntl
import math
import re
import json
import os
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import hl_ledger
import hl_notify

CST = timezone(timedelta(hours=8))
MAX_ACTIVE_LEADERS = 6
PROBATION_RATIO = 0.75
SINGLE_SLOT_CAP_RATIO = 0.25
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
    if action not in ("drain", "retire", "force_retire", "add_backup"):
        return 400, {"ok": False, "error": f"不支持的操作类型: {action}"}
    if not code or not code.startswith("HL_") or code == "HL_RESONANCE":
        return 400, {"ok": False, "error": f"无效的 Hyperliquid 单人交易员代码: {code}"}

    if not re.fullmatch(r'HL_[A-Za-z0-9_]+', code):
        return 400, {"ok": False, "error": "交易员代码无效"}
    # Always lock the seat before the shared pool. Refresh config inside both locks.
    with open(os.path.join(base_dir, f".hl_lock_{code}"), "a+") as seat:
        fcntl.flock(seat, fcntl.LOCK_EX)
        with open(os.path.join(base_dir, ".hl_pool.lock"), "a+") as pool:
            fcntl.flock(pool, fcntl.LOCK_EX)
            _recover_retirement(base_dir)
            return _execute_locked(base_dir, action, code, remote_addr, push_feishu)


def _recover_retirement(base_dir):
    # SQLite commits the final state, close events and sweep intent together.
    # Publish config (cash + status + receipt) in one replace. Replay is safe.
    for code, entry in hl_ledger.pending_retirements(base_dir):
        path = os.path.join(base_dir, "hl_leaders.json")
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
        target = next(x for x in cfg["leaders"] if x["code"] == code)
        q = cfg.setdefault("retired_capital_queue", [])
        if not any(r.get("from_code") == code and r.get("claimed_by") == "central_pool" for r in q):
            cfg["pool_cash"] = round(float(cfg["pool_cash"]) + entry["amount"], 2)
            q.append(entry)
        target.update(status="retired", retired_at=entry["retired_at"])
        _write_json_atomic(path, cfg)
        rp = os.path.join(base_dir, "retired_leaders.json")
        if os.path.exists(rp):
            with open(rp, encoding="utf-8") as f:
                retired = list(json.load(f))
        else:
            retired = []
        if code not in retired:
            _write_json_atomic(rp, retired + [code])
        hl_ledger.finish_retirement(base_dir, code)


def recover_retirements(base_dir):
    with open(os.path.join(base_dir, ".hl_pool.lock"), "a+") as pool:
        try:
            fcntl.flock(pool, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        _recover_retirement(base_dir)


def _execute_locked(base_dir, action, code, remote_addr, push_feishu):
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

    if action in ("retire", "force_retire"):
        target = next((x for x in leaders if x.get("code") == code), None)
        if (not target and code in retired_set) or (target and target.get("status") == "retired"):
            return 200, {"ok": True, "message": f"{code} 已在退役名单中"}
        if not target:
            return 404, {"ok": False, "error": f"未找到交易员 {code}"}

        st_path = os.path.join(base_dir, f"state_{code}.json")
        tr_path = os.path.join(base_dir, f"trades_{code}.jsonl")
        if remote_addr == "auto_drain" and target.get("status") != "draining":
            return 409, {"ok": False, "error": "席位不在只减仓状态"}

        # Fetch prices only for explicit force_retire
        mids = {}
        if action == "force_retire":
            try:
                _req = urllib.request.Request(
                    "https://api.hyperliquid.xyz/info",
                    data=json.dumps({"type": "allMids"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "User-Agent": "hl-approval/1.0", "Connection": "close"},
                )
                with urllib.request.urlopen(_req, timeout=8) as _r:
                    mids = json.loads(_r.read().decode("utf-8")) or {}
            except Exception:
                mids = {}

        force_closed_summary = []
        close_events = []
        st = hl_ledger.load_state(base_dir, code, st_path, tr_path) or _read_json(st_path, {})
        if not st or st.get("leader_code") != code or st.get("cash_balance") is None or not isinstance(st.get("open_positions"), dict):
            return 409, {"ok": False, "error": "未取得完整账本，暂停结算"}
        open_pos = st["open_positions"]
        open_n = len(open_pos)
        if open_n > 0 and action == "retire":
            return 400, {
                "ok": False,
                "error": f"{target.get('name', code)} 当前仍有 {open_n} 笔在持仓位，禁止直接退役；请先点「切只减仓(draining)」后再点「强平退役」或等持仓归零。",
            }
        if open_n > 0 and action == "force_retire":
            fee_rate = float(cfg.get("taker_fee_rate", 0.00045))
            slip_bps = float(cfg.get("slippage_bps", 5.0))
            slip_f = slip_bps / 10000.0
            close_events = []
            # Validate prices for all open positions before mutating
            close_prices = {}
            for sub_id, p in open_pos.items():
                coin = str(p.get("hl_coin") or str(p.get("inst_id") or "").split("-")[0]).strip()
                ref_px = float(mids.get(coin) or 0.0)
                if ref_px <= 0:
                    ref_px = float(p.get("last_px") or 0.0)
                if ref_px <= 0:
                    return 502, {"ok": False, "error": f"无法获取 {coin} 最新行情价，已中止强平退役"}
                close_prices[sub_id] = ref_px
            for sub_id in list(open_pos.keys()):
                p = st["open_positions"].pop(sub_id, None)
                if not p:
                    continue
                ref_px = close_prices[sub_id]
                side = p.get("side", "long")
                qty = float(p.get("qty") or 0.0)
                if qty <= 0 and float(p.get("entry_px") or 0.0) > 0:
                    qty = float(p.get("notional") or 0.0) / float(p["entry_px"])
                close_px = ref_px * (1.0 - slip_f) if side == "long" else ref_px * (1.0 + slip_f)
                entry_px = float(p.get("entry_px") or 0.0)
                gross_pnl = qty * (close_px - entry_px) if side == "long" else qty * (entry_px - close_px)
                close_notional = qty * close_px
                close_fee = close_notional * fee_rate
                open_fee = float(p.get("open_fee") or 0.0)
                margin = float(p.get("margin") or 0.0)
                raw_returned = margin + gross_pnl - close_fee
                if raw_returned < 0.0:
                    actual_net_pnl = -margin - open_fee
                    returned_cash = 0.0
                else:
                    actual_net_pnl = gross_pnl - open_fee - close_fee
                    returned_cash = raw_returned
                st["cash_balance"] = round(float(st.get("cash_balance") or 0.0) + returned_cash, 4)
                st["total_fees"] = round(float(st.get("total_fees") or 0.0) + close_fee, 6)
                st["total_realized_pnl"] = round(float(st.get("total_realized_pnl") or 0.0) + actual_net_pnl, 4)
                if actual_net_pnl >= 0:
                    st["wins"] = int(st.get("wins", 0)) + 1
                else:
                    st["losses"] = int(st.get("losses", 0)) + 1
                roi_pct = (actual_net_pnl / margin * 100.0) if margin > 0 else 0.0
                close_events.append({
                    "event": "CLOSE",
                    "sub_id": sub_id,
                    "inst_id": p.get("inst_id"),
                    "side": side,
                    "lever": p.get("lever"),
                    "qty": round(qty, 8),
                    "margin": round(margin, 4),
                    "notional": round(float(p.get("notional") or 0.0), 4),
                    "close_notional": round(close_notional, 4),
                    "entry_px": round(entry_px, 8),
                    "close_px": round(close_px, 8),
                    "net_pnl": round(actual_net_pnl, 4),
                    "roi_on_margin_pct": round(roi_pct, 2),
                    "opened_at": p.get("opened_at"),
                    "closed_at": _utc_now_iso(),
                    "reason": "manual_force_retire",
                    "rule_version": cfg.get("rule_version", "v2.5-revB"),
                })
                force_closed_summary.append(f"{p.get('inst_id')} {side.upper()} {actual_net_pnl:+.2f}U")
            eq_final = round(float(st.get("cash_balance") or 0.0), 4)
            st["last_equity"] = eq_final
            if eq_final > float(st.get("peak_equity") or 0.0):
                st["peak_equity"] = eq_final
            peak = float(st.get("peak_equity") or eq_final)
            if peak > 0:
                dd = (peak - eq_final) / peak * 100.0
                if dd > float(st.get("max_drawdown_pct") or 0.0):
                    st["max_drawdown_pct"] = round(dd, 2)
        target["status"] = "retired"
        target["retired_at"] = _utc_now_iso()
        cfg["leaders"] = leaders

        # Record remaining flat cash + cumulative slot_history into retired_capital_queue
        rem_cash = round(float(st["cash_balance"]), 4)
        if not math.isfinite(rem_cash) or rem_cash < 0 or cfg.get("pool_cash") is None:
            return 409, {"ok": False, "error": "结算余额异常"}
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
        receipt = {
            "from_code": code, "from_name": target.get("name") or code,
            "amount": rem_cash, "original_slot_capital": orig_slot_cap,
            "inherited_pnl": round(rem_cash - orig_slot_cap, 4),
            "slot_history": slot_hist, "retired_at": target["retired_at"],
            "claimed_by": "central_pool",
        }
        st.update(lifecycle_status="retired", retired_at=target["retired_at"],
                  last_poll_at=_utc_now_iso(), last_equity=rem_cash)
        hl_ledger.commit_ledger(base_dir, code, st, new_events=close_events,
                                state_path=st_path, trades_path=tr_path, retirement=receipt)
        _recover_retirement(base_dir)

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
        fc_note = ("，已市价强平：" + "、".join(force_closed_summary)) if force_closed_summary else ""
        msg = f"已正式退役并归档 {target.get('name', code)} ({code}){fc_note}，封存净值 {eq_str} 已回流中央现金池（历史账本与流水完整保留）。"
        _append_audit(base_dir, {
            "ts": _utc_now_iso(), "action": action, "code": code,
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
        return 200, {"ok": True, "action": action, "code": code, "message": msg}

    # action == "add_backup"
    if code in retired_set or any(x.get("code") == code and x.get("status") == "retired" for x in leaders):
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

    # Central MOM pool allocation: probation = (Pool NAV / MAX_ACTIVE_LEADERS) * 0.75, strictly from pool_cash
    avail_cash = round(float(cfg.get("pool_cash") or 0.0), 2)
    active_eq = 0.0
    for _al in existing_active:
        _ast = _read_json(os.path.join(base_dir, f"state_{_al['code']}.json"), {})
        active_eq += float(_ast["last_equity"] if _ast.get("last_equity") is not None else _al.get("initial_capital") or 1000.0)
    if avail_cash >= 50.0:
        pool_nav = active_eq + avail_cash
        target_cap = round((pool_nav / MAX_ACTIVE_LEADERS) * PROBATION_RATIO, 2)
        init_cap = round(min(avail_cash, max(target_cap, min(avail_cash, 100.0))), 2)
        cfg["pool_cash"] = round(avail_cash - init_cap, 2)
    else:
        return 409, {"ok": False, "error": "母池可用余额不足 50 U，未分配席位"}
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
