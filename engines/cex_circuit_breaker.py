#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cex_circuit_breaker.py — Shared tiered equity & peak-drawdown circuit breaker for CEX paper-copy bots.

Rules (applied to OKX / Binance / Bybit paper bots):
1. Hard capital floor: equity < initial_capital * 0.90 (-10% on term capital) -> close all & halt.
2. Normal peak drawdown (peak ROI < +20%): drawdown from peak >= 10% -> close all & halt.
3. Big-profit trailing lock (peak ROI >= +20%): drawdown from peak >= 20% -> close all & halt.
"""

import os
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))

FLOOR_CAPITAL_RATIO = float(os.environ.get("CEX_FLOOR_CAPITAL_RATIO", "0.90"))
NORMAL_PEAK_DD_PCT = float(os.environ.get("CEX_NORMAL_PEAK_DD_PCT", "10.0"))
PROFIT_TIER_ROI_PCT = float(os.environ.get("CEX_PROFIT_TIER_ROI_PCT", "20.0"))
PROFIT_PEAK_DD_PCT = float(os.environ.get("CEX_PROFIT_PEAK_DD_PCT", "20.0"))


def _utc_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cst_str():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M CST")


def evaluate_trigger(state):
    """Return (triggered: bool, reason: str or None)."""
    init_cap = float(state.get("initial_capital") or 1000.0)
    eq = state.get("last_equity")
    if eq is None:
        eq = state.get("cash_balance")
    eq = float(init_cap if eq is None else eq)
    peak = float(state.get("peak_equity") or max(init_cap, eq))
    floor_eq = init_cap * FLOOR_CAPITAL_RATIO

    if init_cap > 0 and eq < floor_eq:
        return True, f"本金熔断(净值 {eq:.2f}U < 90%底线 {floor_eq:.2f}U)"

    if peak > 0 and init_cap > 0:
        pk_roi_pct = (peak - init_cap) / init_cap * 100.0
        dd_pct = (peak - eq) / peak * 100.0
        dd_limit = PROFIT_PEAK_DD_PCT if pk_roi_pct >= PROFIT_TIER_ROI_PCT else NORMAL_PEAK_DD_PCT
        if dd_pct >= dd_limit:
            lbl = "大浮盈移动止盈" if pk_roi_pct >= PROFIT_TIER_ROI_PCT else "峰值回撤熔断"
            return True, f"{lbl}(峰值 {peak:.2f}U -> {eq:.2f}U, 回撤 {dd_pct:.2f}% >= {dd_limit:.0f}%)"

    return False, None


def check_and_enforce(
    state,
    *,
    exchange_tag,
    leader_code,
    leader_name,
    fee_rate=0.0005,
    slip_rate=0.0005,
    append_trade_fn=None,
    base_dir="/home/opc/okx-paper-copy",
    push_feishu=True,
):
    """
    Evaluate circuit breaker on current MTM state. If triggered (or already halted with residual positions),
    close all open positions cleanly, set halted=True + halt_reason, and push Feishu alert.
    Returns True if halted.
    """
    already_halted = bool(state.get("halted"))
    open_map = state.get("open_positions") or {}

    if already_halted:
        if not open_map:
            return True
        reason = str(state.get("halt_reason") or "账户已熔断")
    else:
        triggered, reason = evaluate_trigger(state)
        if not triggered:
            return False

    closed_notes = []
    for sub_id in list(open_map.keys()):
        pos = open_map.pop(sub_id, None)
        if not pos:
            continue
        margin = float(pos.get("margin") or 0.0)
        notional = float(pos.get("notional") or 0.0)
        side = str(pos.get("side") or "long").lower()
        entry_px = float(pos.get("entry_px") or 0.0)
        last_px = float(pos.get("last_px") or entry_px)
        open_fee = float(pos.get("open_fee") or 0.0)
        inst_id = pos.get("inst_id") or pos.get("symbol") or sub_id

        if pos.get("hidden") or entry_px <= 0 or last_px <= 0:
            close_px = last_px
            gross_pnl = float(pos.get("last_upl") or 0.0) - notional * slip_rate
        else:
            close_px = last_px * (1.0 - slip_rate) if side == "long" else last_px * (1.0 + slip_rate)
            qty = notional / entry_px
            gross_pnl = qty * (close_px - entry_px) if side == "long" else qty * (entry_px - close_px)

        close_fee = notional * fee_rate
        returned = max(0.0, margin + gross_pnl - close_fee)
        net = returned - margin - open_fee

        state["cash_balance"] = round(float(state.get("cash_balance") or 0.0) + returned, 4)
        state["total_fees"] = round(float(state.get("total_fees") or 0.0) + close_fee, 6)
        state["total_realized_pnl"] = round(float(state.get("total_realized_pnl") or 0.0) + net, 4)
        if net >= 0:
            state["wins"] = int(state.get("wins") or 0) + 1
        else:
            state["losses"] = int(state.get("losses") or 0) + 1

        roi_pct = (net / margin * 100.0) if margin > 0 else 0.0
        rec = {
            "event": "CIRCUIT_BREAKER",
            "action": "CLOSE",
            "sub_id": sub_id,
            "inst_id": inst_id,
            "side": side,
            "lever": pos.get("lever"),
            "margin": round(margin, 4),
            "notional": round(notional, 4),
            "entry_px": round(entry_px, 8),
            "close_px": round(close_px, 8),
            "net_pnl": round(net, 4),
            "roi_on_margin_pct": round(roi_pct, 2),
            "reason": reason,
            "closed_at": _utc_iso(),
            "ts": _utc_iso(),
        }
        if append_trade_fn is not None:
            try:
                append_trade_fn(rec)
            except Exception:
                pass
        closed_notes.append(f"{inst_id} {side.upper()} {net:+.2f}U")

    final_eq = round(float(state.get("cash_balance") or 0.0), 4)
    state["last_equity"] = final_eq
    peak = float(state.get("peak_equity") or final_eq)
    if peak > 0:
        dd_now = (peak - final_eq) / peak * 100.0
        state["max_drawdown_pct"] = round(max(float(state.get("max_drawdown_pct") or 0.0), dd_now), 2)

    state["halted"] = True
    state["halt_reason"] = reason
    if not state.get("halted_at"):
        state["halted_at"] = _utc_iso()

    print(f"[{_utc_iso()}] CIRCUIT_BREAKER [{exchange_tag}] {leader_name} ({leader_code}): {reason} -> final_eq={final_eq:.2f}U closed={closed_notes}", flush=True)

    if push_feishu and not already_halted:
        try:
            import hl_notify
            lines = [
                f"**交易员**：{leader_name} (`{leader_code}`)",
                f"**触发原因**：{reason}",
                f"**强平明细**：{'、'.join(closed_notes) if closed_notes else '当前空仓，已直接锁定'}",
                f"**封存现金**：`{final_eq:.2f} U`（峰值 `{peak:.2f} U`）",
                f"时间：{_cst_str()}（账户已锁定，不再开新仓）",
            ]
            hl_notify.send_card(
                f"🛑 [{exchange_tag} 熔断] {leader_name}",
                lines,
                color="red",
                buttons=[("📊 打开看板处理", hl_notify.action_url(), "primary")],
                base_dir=base_dir,
            )
        except Exception:
            pass

    return True
