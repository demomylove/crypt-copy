#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hl_risk.py — Shared risk budget & cross-account exposure guard (v2.5-revA).

Used by both hl_paper_bot.py and hl_resonance_bot.py to enforce:
1. Per-account total planned stop-loss risk cap (default <= 6% of account equity, including cost buffer).
2. Remaining circuit-breaker headroom cap (scales down or pauses new risk as equity approaches the 8% halt floor).
3. Cross-account same-(coin, side) planned SL-risk cap (<= 2.5% of combined active HL equity) and notional cap (<= 35%).
4. Rule version tagging & legacy pre-rule drawdown attribution (no silent mixing of old/new rule cohorts).
"""

import json
import os
from datetime import datetime, timezone
import hl_ledger

DEFAULT_RULE_VERSION = "v2.5-revB"


def state_equity(state):
    locked = sum(
        max(0.0, float(p.get("margin") or 0.0) + float(p.get("last_upl") or 0.0))
        for p in (state.get("open_positions") or {}).values()
    )
    return max(0.0, float(state.get("cash_balance") or 0.0) + locked)


def position_remaining_sl_risk(pos, sl_pct=20.0, close_fee_rate=0.00045, close_slip_bps=5.0):
    """
    Remaining planned dollar loss from CURRENT mark valuation down to this position's stop-loss,
    including estimated close fee + slippage buffer.
    - If pos is already at a floating loss, cur_val is already reduced (no double-counting against eq_now).
    - If pos is at a floating profit, cur_val includes the profit that would be given back to SL
      (correctly consuming peak-drawdown headroom).
    """
    margin = max(0.0, float(pos.get("margin") or 0.0))
    if margin <= 0:
        return 0.0
    lever = max(1.0, float(pos.get("lever") or 1.0))
    notional = abs(float(pos.get("notional") or (margin * lever)))
    upl = float(pos.get("last_upl") or 0.0)
    cur_val = max(0.0, margin + upl)
    sl_frac = abs(float(sl_pct)) / 100.0
    exit_cost = notional * (float(close_fee_rate) + float(close_slip_bps) / 10000.0)
    sl_exit_val = max(0.0, margin * (1.0 - sl_frac) - exit_cost)
    return max(0.0, cur_val - sl_exit_val)


def new_margin_risk_per_dollar(
    sl_pct=20.0,
    lever=3.0,
    open_fee_rate=0.00045,
    close_fee_rate=0.00045,
    open_slip_bps=5.0,
    close_slip_bps=5.0,
):
    """Planned loss per $1 of new margin (SL% + round-trip fee & slippage cost buffer)."""
    sl_frac = abs(float(sl_pct)) / 100.0
    cost_frac = max(1.0, float(lever)) * (
        float(open_fee_rate)
        + float(close_fee_rate)
        + (float(open_slip_bps) + float(close_slip_bps)) / 10000.0
    )
    return max(0.01, sl_frac + cost_frac)


def compute_account_risk_budget(
    state,
    cfg,
    *,
    sl_pct=20.0,
    close_fee_rate=0.00045,
    close_slip_bps=5.0,
):
    """Compute available incremental planned SL risk for this single account."""
    eq_now = state_equity(state)
    init_cap = float(state.get("initial_capital") or 1000.0)
    peak_eq = max(float(state.get("peak_equity") or eq_now), eq_now)

    hard_ratio = float(cfg.get("hard_stop_equity_ratio", 0.92))
    peak_dd_stop = float(cfg.get("peak_dd_stop_pct", 8.0))
    max_tot_sl_pct = float(cfg.get("max_total_sl_risk_pct", 0.06))
    halt_buf_pct = float(cfg.get("halt_headroom_buffer_pct", 0.01))

    floor_eq = max(init_cap * hard_ratio, peak_eq * (1.0 - peak_dd_stop / 100.0))
    raw_headroom = max(0.0, eq_now - floor_eq)
    usable_headroom = max(0.0, raw_headroom - eq_now * halt_buf_pct)

    open_rem_risk = sum(
        position_remaining_sl_risk(p, sl_pct=sl_pct, close_fee_rate=close_fee_rate, close_slip_bps=close_slip_bps)
        for p in (state.get("open_positions") or {}).values()
    )

    room_by_sl_cap = max(0.0, eq_now * max_tot_sl_pct - open_rem_risk)
    room_by_headroom = max(0.0, usable_headroom - open_rem_risk)
    avail_risk_usd = min(room_by_sl_cap, room_by_headroom)

    return {
        "eq_now": round(eq_now, 4),
        "peak_eq": round(peak_eq, 4),
        "floor_eq": round(floor_eq, 4),
        "raw_headroom": round(raw_headroom, 4),
        "usable_headroom": round(usable_headroom, 4),
        "open_rem_risk": round(open_rem_risk, 4),
        "room_by_sl_cap": round(room_by_sl_cap, 4),
        "room_by_headroom": round(room_by_headroom, 4),
        "avail_risk_usd": round(avail_risk_usd, 4),
    }


def _load_retired_set(base_dir):
    try:
        with open(os.path.join(base_dir, "retired_leaders.json"), "r", encoding="utf-8") as f:
            return set(json.load(f) or [])
    except Exception:
        return set()


def load_active_hl_states(base_dir, current_state=None):
    """Load all non-retired HL_* states from SQLite, overlaying in-memory current_state."""
    retired = _load_retired_set(base_dir)
    states = {}
    if base_dir:
        try:
            for code, st in (hl_ledger.load_all_states(base_dir) or {}).items():
                if not str(code).startswith("HL_"):
                    continue
                if code in retired or (st or {}).get("lifecycle_status") == "retired":
                    continue
                states[code] = st
        except Exception as exc:
            raise RuntimeError("cross-account risk ledger unavailable; rejecting new risk") from exc
    if current_state and current_state.get("leader_code"):
        ccode = str(current_state["leader_code"])
        if ccode.startswith("HL_") and ccode not in retired and current_state.get("lifecycle_status") != "retired":
            states[ccode] = current_state
    return states


def compute_cross_account_coin_side(base_dir, current_state, coin, side, cfg, default_sl_pct=20.0):
    """
    Aggregate combined HL portfolio equity and same-(coin, side) notional + planned SL risk
    across all active HL accounts (direct copy + resonance).
    """
    coin_u = str(coin or "").strip()
    side_l = str(side or "").strip().lower()
    states = load_active_hl_states(base_dir, current_state=current_state)

    portfolio_eq = 0.0
    cur_notional = 0.0
    cur_sl_risk = 0.0
    books = set()

    for code, st in states.items():
        portfolio_eq += state_equity(st)
        for _sid, p in (st.get("open_positions") or {}).items():
            p_coin = str(p.get("hl_coin") or str(p.get("inst_id") or "").replace("-USDT-SWAP", "")).strip()
            p_side = str(p.get("side") or "").strip().lower()
            if p_coin == coin_u and p_side == side_l:
                margin = max(0.0, float(p.get("margin") or 0.0))
                lever = max(1.0, float(p.get("lever") or 1.0))
                ntl = abs(float(p.get("notional") or (margin * lever)))
                cur_notional += ntl
                cur_sl_risk += position_remaining_sl_risk(p, sl_pct=default_sl_pct)
                books.add(code)

    if current_state and portfolio_eq <= 0:
        portfolio_eq = state_equity(current_state)

    max_sl_pct = float(cfg.get("cross_max_coin_side_sl_risk_pct", 0.025))
    max_ntl_pct = float(cfg.get("cross_max_coin_side_notional_pct", 0.35))

    avail_sl_risk = max(0.0, portfolio_eq * max_sl_pct - cur_sl_risk)
    avail_notional = max(0.0, portfolio_eq * max_ntl_pct - cur_notional)

    return {
        "portfolio_eq": round(portfolio_eq, 4),
        "coin": coin_u,
        "side": side_l,
        "cur_notional": round(cur_notional, 4),
        "cur_sl_risk": round(cur_sl_risk, 4),
        "books": len(books),
        "max_sl_risk_usd": round(portfolio_eq * max_sl_pct, 4),
        "max_notional_usd": round(portfolio_eq * max_ntl_pct, 4),
        "avail_sl_risk_usd": round(avail_sl_risk, 4),
        "avail_notional_usd": round(avail_notional, 4),
    }


def cap_margin_by_risk(
    base_dir,
    state,
    coin,
    side,
    requested_margin,
    lever,
    cfg,
    *,
    sl_pct=20.0,
    open_fee_rate=0.00045,
    close_fee_rate=0.00045,
    open_slip_bps=5.0,
    close_slip_bps=5.0,
):
    """
    Cap a candidate new/added margin by:
      1) Per-account total planned SL-risk cap (<= 6% eq)
      2) Per-account remaining circuit-breaker headroom (floor + 1% buffer)
      3) Cross-account same-(coin, side) SL-risk cap (<= 2.5% portfolio eq)
      4) Cross-account same-(coin, side) notional cap (<= 35% portfolio eq)
    Returns (capped_margin: float, cap_reason: str | None, details: dict).
    """
    req = max(0.0, float(requested_margin or 0.0))
    lev = max(1.0, float(lever or 1.0))

    rpd = new_margin_risk_per_dollar(
        sl_pct=sl_pct,
        lever=lev,
        open_fee_rate=open_fee_rate,
        close_fee_rate=close_fee_rate,
        open_slip_bps=open_slip_bps,
        close_slip_bps=close_slip_bps,
    )
    acct = compute_account_risk_budget(
        state, cfg, sl_pct=sl_pct, close_fee_rate=close_fee_rate, close_slip_bps=close_slip_bps
    )
    cross = compute_cross_account_coin_side(
        base_dir, state, coin, side, cfg, default_sl_pct=abs(float(sl_pct))
    )

    m_sl_cap = acct["room_by_sl_cap"] / rpd
    m_headroom = acct["room_by_headroom"] / rpd
    m_cross_sl = cross["avail_sl_risk_usd"] / rpd
    m_cross_ntl = cross["avail_notional_usd"] / lev

    limits = [
        ("sl_risk_cap", m_sl_cap),
        ("headroom_cap", m_headroom),
        ("cross_coin_sl_cap", m_cross_sl),
        ("cross_coin_notional_cap", m_cross_ntl),
    ]
    tightest_reason = None
    capped = req
    for name, lim in limits:
        if lim < capped:
            capped = max(0.0, lim)
            tightest_reason = name

    details = {
        "requested_margin": round(req, 4),
        "capped_margin": round(capped, 4),
        "risk_per_dollar": round(rpd, 5),
        "cap_reason": tightest_reason,
        "account": acct,
        "cross": cross,
    }
    return capped, tightest_reason, details


def is_legacy_pre_rule_breach(state, cfg):
    """
    Return True if this account has not yet been stamped with the current rule_version
    (meaning any immediate breach on first tick after rule tightening comes from its
    pre-upgrade legacy equity path, NOT from trading under the new rule).
    """
    target_ver = str(cfg.get("rule_version") or DEFAULT_RULE_VERSION)
    prev_ver = state.get("rule_version")
    return (prev_ver is not None and str(prev_ver) != target_ver) or (
        prev_ver is None and float(state.get("total_realized_pnl") or 0.0) != 0.0
    ) or (
        prev_ver is None and float(state.get("max_drawdown_pct") or 0.0) > 0.0
    )


def check_entry_cost_drift(side, leader_entry_px, exec_px, *, max_chase_pct=1.5, max_adverse_pct=-3.0):
    """
    Directional entry-cost guard comparing our execution price vs leader's entryPx.
    drift_pct > 0 means we are CHASING (paying a worse price than leader).
    drift_pct < 0 means we are getting a BETTER price than leader (or catching a knife if too deep).
    Returns (ok: bool, drift_pct: float, reason: str).
    """
    try:
        le = float(leader_entry_px or 0.0)
        ex = float(exec_px or 0.0)
    except Exception:
        return False, 0.0, "invalid_entry_px"
    if le <= 0.0 or ex <= 0.0:
        return False, 0.0, "invalid_entry_px"

    s = str(side or "").strip().lower()
    if s == "long":
        drift_pct = (ex - le) / le * 100.0
    elif s == "short":
        drift_pct = (le - ex) / le * 100.0
    else:
        return False, 0.0, f"invalid_side:{side}"

    if drift_pct > float(max_chase_pct):
        return False, round(drift_pct, 3), f"chase_too_high({drift_pct:+.2f}%>+{float(max_chase_pct):.1f}%)"
    if drift_pct < float(max_adverse_pct):
        return False, round(drift_pct, 3), f"adverse_drift_too_deep({drift_pct:+.2f}%<{float(max_adverse_pct):.1f}%)"
    return True, round(drift_pct, 3), "ok"


def evaluate_per_supporter_cost(
    side,
    entries,
    exec_px,
    *,
    min_count=2,
    max_chase_pct=3.0,
    max_adverse_pct=-5.0,
):
    """
    Validate BOTH individual supporters AND weighted-average group cost so a single
    whale's position cannot mask out-of-band cost drift among other supporters.

    entries: list of (name, entry_px, weight_val) or (entry_px, weight_val).
    Returns (ok: bool, info: dict).
    """
    parsed = []
    for item in (entries or []):
        if len(item) >= 3:
            nm, epx, w = str(item[0]), float(item[1] or 0.0), float(item[2] or 0.0)
        elif len(item) == 2:
            nm, epx, w = "", float(item[0] or 0.0), float(item[1] or 0.0)
        else:
            continue
        if epx > 0 and w > 0:
            parsed.append((nm, epx, w))

    if not parsed:
        return False, {
            "qualified_supporters": [],
            "rejected_supporters": [],
            "avg_entry": 0.0,
            "avg_drift_pct": 0.0,
            "reason": "no_valid_supporter_entries",
        }

    qualified = []
    rejected = []
    tot_w = 0.0
    tot_ew = 0.0
    for nm, epx, w in parsed:
        ok_i, dr_i, rsn_i = check_entry_cost_drift(
            side, epx, exec_px, max_chase_pct=max_chase_pct, max_adverse_pct=max_adverse_pct
        )
        if ok_i:
            qualified.append((nm, epx, w, dr_i))
            tot_w += w
            tot_ew += epx * w
        else:
            rejected.append({"name": nm, "entry_px": epx, "drift_pct": dr_i, "reason": rsn_i})

    # Weighted average over ALL supporters (and over qualified supporters if any)
    all_w = sum(w for _, _, w in parsed)
    all_avg = (sum(epx * w for _, epx, w in parsed) / all_w) if all_w > 0 else 0.0
    qual_avg = (tot_ew / tot_w) if tot_w > 0 else all_avg

    if len(qualified) < int(min_count):
        _, all_dr, _ = check_entry_cost_drift(
            side, all_avg, exec_px, max_chase_pct=max_chase_pct, max_adverse_pct=max_adverse_pct
        )
        return False, {
            "qualified_supporters": [x[0] for x in qualified if x[0]],
            "qualified_count": len(qualified),
            "rejected_supporters": rejected,
            "avg_entry": round(all_avg, 6),
            "avg_drift_pct": all_dr,
            "reason": f"insufficient_cost_qualified_supporters({len(qualified)}<{min_count})",
        }

    avg_ok, avg_dr, avg_rsn = check_entry_cost_drift(
        side, qual_avg, exec_px, max_chase_pct=max_chase_pct, max_adverse_pct=max_adverse_pct
    )
    return avg_ok, {
        "qualified_supporters": [x[0] for x in qualified if x[0]],
        "qualified_count": len(qualified),
        "qualified_entries": [(x[0], x[1], x[2]) for x in qualified],
        "rejected_supporters": rejected,
        "avg_entry": round(qual_avg, 6),
        "avg_drift_pct": avg_dr,
        "reason": "ok" if avg_ok else f"group_avg_{avg_rsn}",
    }


def record_cost_reject(base_dir, record):
    """Append structured entry-cost rejection record to hl_cost_rejects.jsonl for forward audit."""
    if not base_dir:
        return
    try:
        rec = dict(record or {})
        rec.setdefault("ts", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        path = os.path.join(base_dir, "hl_cost_rejects.jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
