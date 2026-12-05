#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hl_criteria.py — Single source of truth for Hyperliquid new-candidate hard quality gates.
Shared by both hl_leader_scan.py and hl_pool_refresh.py so criteria can never drift apart.
"""

NEW_MIN_EQUITY = 20000.0
NEW_MAX_EFF_LEV = 10.0
NEW_MAX_MARGIN_RATIO = 0.80
NEW_MAX_DD_30D = 0.35
NEW_MIN_CALMAR_30D = 1.5
NEW_MAX_OPD = 30.0
NEW_MAX_INACTIVE_H = 168.0
NEW_MAX_HIP3_PCT = 0.70
NEW_MIN_CLOSED = 5
NEW_MIN_ROI_30D = 0.20
NEW_MAX_ROI_30D_BLOWOFF = 8.0


def evaluate_new_candidate(
    *,
    live_eq,
    eff_lev,
    margin_ratio,
    dd_30d,
    roi_30d=None,
    pnl_7d=None,
    pnl_30d=None,
    pnl_long=None,
    weekly_seg_pnls=None,
    min_roi_30d=None,
    orders_per_day,
    last_trade_h,
    hip3_pct,
    n_closed,
    max_coins=None,
    n_coins=None,
):
    """
    Evaluate all shared hard quality gates for a new Hyperliquid trader candidate.
    Returns (passed: bool, reasons: list[str], calmar_30d: float).
    """
    reasons = []
    if live_eq < NEW_MIN_EQUITY:
        reasons.append(f"live_eq={live_eq:.0f}<{NEW_MIN_EQUITY:.0f}")
    if eff_lev > NEW_MAX_EFF_LEV:
        reasons.append(f"eff_lev={eff_lev:.1f}x>{NEW_MAX_EFF_LEV:.0f}x")
    if margin_ratio > NEW_MAX_MARGIN_RATIO:
        reasons.append(f"margin_ratio={margin_ratio*100:.0f}%>{NEW_MAX_MARGIN_RATIO*100:.0f}%")
    if max_coins is not None and n_coins is not None and n_coins > max_coins:
        reasons.append(f"coins={n_coins}>{max_coins}")

    if dd_30d is None:
        reasons.append("no_drawdown_data")
        calmar_30d = 0.0
    else:
        if dd_30d > NEW_MAX_DD_30D:
            reasons.append(f"dd30d={dd_30d*100:.1f}%>{NEW_MAX_DD_30D*100:.0f}%")
        if roi_30d is not None:
            calmar_30d = float(roi_30d) / max(float(dd_30d), 0.03)
            if calmar_30d < NEW_MIN_CALMAR_30D:
                reasons.append(f"calmar={calmar_30d:.2f}<{NEW_MIN_CALMAR_30D}")
        else:
            calmar_30d = 0.0

    # Multi-window PnL consistency (anti momentum-chasing): every window must be profitable.
    # pnl_long is the long-window PnL (90d when available; callers pass allTime PnL as fallback
    # because Hyperliquid exposes no native 90d window).
    if pnl_7d is not None and pnl_7d <= 0:
        reasons.append(f"pnl7d={pnl_7d:.0f}<=0")
    if pnl_30d is not None and pnl_30d <= 0:
        reasons.append(f"pnl30d={pnl_30d:.0f}<=0")
    if pnl_long is not None and pnl_long <= 0:
        reasons.append(f"pnl_long={pnl_long:.0f}<=0")
    _min_roi = NEW_MIN_ROI_30D if min_roi_30d is None else float(min_roi_30d)
    if roi_30d is not None and roi_30d < _min_roi:
        reasons.append(f"roi30d={roi_30d*100:.0f}%<{_min_roi*100:.0f}%")
    if roi_30d is not None and roi_30d > NEW_MAX_ROI_30D_BLOWOFF:
        reasons.append(f"blowoff:roi30d={roi_30d*100:.0f}%>{NEW_MAX_ROI_30D_BLOWOFF*100:.0f}%")
    # Stability: reject only if EVERY weekly segment of the 30d curve lost money.
    if weekly_seg_pnls is not None and len(weekly_seg_pnls) >= 2 and all(p < 0 for p in weekly_seg_pnls):
        reasons.append("weekly_all_loss")

    if orders_per_day > NEW_MAX_OPD:
        reasons.append(f"freq={orders_per_day:.1f}/d>{NEW_MAX_OPD:.0f}")
    if last_trade_h > NEW_MAX_INACTIVE_H:
        reasons.append(f"inactive={last_trade_h:.0f}h>{NEW_MAX_INACTIVE_H:.0f}h")
    if hip3_pct > NEW_MAX_HIP3_PCT:
        reasons.append(f"hip3={hip3_pct*100:.0f}%>{NEW_MAX_HIP3_PCT*100:.0f}%")
    if n_closed < NEW_MIN_CLOSED:
        reasons.append(f"closed={n_closed}<{NEW_MIN_CLOSED}")

    return len(reasons) == 0, reasons, round(calmar_30d, 2)
