#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hl_criteria.py — Single source of truth for Hyperliquid new-candidate hard quality gates.
Shared by both hl_leader_scan.py and hl_pool_refresh.py so criteria can never drift apart.
"""

import statistics
from collections import deque

NEW_MIN_EQUITY = 20000.0
NEW_MAX_EFF_LEV = 10.0
NEW_MAX_MARGIN_RATIO = 0.80
NEW_MAX_DD_30D = 0.35
NEW_MIN_CALMAR_30D = 1.5
NEW_MAX_OPD = 30.0
NEW_MAX_INACTIVE_H = 72.0
NEW_MAX_HIP3_PCT = 0.70
NEW_MIN_CLOSED = 5
NEW_MIN_ROI_30D = 0.20
NEW_MAX_ROI_30D_BLOWOFF = 8.0
NEW_MIN_MEDIAN_HOLD_MIN = 10.0  # followability: median hold below this is uncatchable for polling copy (aligned with cex_criteria.MIN_MEDIAN_HOLD_MIN)
NEW_MIN_HOLD_SAMPLES = 5        # paired FIFO closes needed before the median-hold metric is evaluable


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
    median_hold_min=None,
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
    # Followability (aligned with cex_criteria.followability_reasons): a trader whose
    # median hold is only a few minutes cannot be mirrored by polling-based copy --
    # by the time the copy opens, the edge is gone. median_hold_min=None means the
    # metric was not evaluable (too few paired fills): pass, never reject on no data.
    if median_hold_min is not None and median_hold_min < NEW_MIN_MEDIAN_HOLD_MIN:
        reasons.append(f"med_hold={median_hold_min:.1f}min<{NEW_MIN_MEDIAN_HOLD_MIN:.0f}min")
    if last_trade_h > NEW_MAX_INACTIVE_H:
        reasons.append(f"inactive={last_trade_h:.0f}h>{NEW_MAX_INACTIVE_H:.0f}h")
    if hip3_pct > NEW_MAX_HIP3_PCT:
        reasons.append(f"hip3={hip3_pct*100:.0f}%>{NEW_MAX_HIP3_PCT*100:.0f}%")
    if n_closed < NEW_MIN_CLOSED:
        reasons.append(f"closed={n_closed}<{NEW_MIN_CLOSED}")

    return len(reasons) == 0, reasons, round(calmar_30d, 2)


def median_hold_minutes(fills):
    """Median position holding time (minutes) from Hyperliquid userFills.

    Pairs opening and closing fills per coin with FIFO lot matching. Each
    fill's signed delta is side-driven (B = buy/+sz, A = sell/-sz) and the
    lot queue is reconciled against the fill's startPosition.

    Window-edge rule ("clean episodes"): the fills window almost always
    opens mid-position for active traders, and that pre-window lot's age is
    unknown. Lots are therefore only pairable while the coin is "clean" --
    i.e. after an observed flat point (a fill with startPosition==0, or the
    tracked position returning to zero). Fills consumed against unknown-age
    lots yield no sample, and a data gap (startPosition mismatch) marks the
    coin unclean until the next flat point. This measures only position
    episodes whose full lifecycle is inside the window; a genuine scalper
    flattens constantly, so the screen still fires on exactly the accounts
    it exists to catch.

    Ordering: fills sharing one timestamp arrive in arbitrary order
    (their tids are hashes, not sequence numbers), so each same-time
    group is applied in startPosition-chain order -- next is always the
    fill whose startPosition equals the running position. A group that
    cannot be chained enters through the reconcile path; unknown-age
    lots yield no samples, so ordering ambiguity can only ever cost
    samples (conservative "not evaluable"), never fabricate durations.

    Spot coins ("XXX/USDC" pairs and "@n" spot indices) are skipped: no
    open/close semantics. Each (lot, closing-fill) consumption is one
    duration sample.

    Returns (median_minutes, n_samples); median is None when fewer than
    NEW_MIN_HOLD_SAMPLES paired closes exist -- metric not evaluable, and
    callers must treat that as pass-with-annotation, never as a rejection.
    """
    by_coin = {}
    for f in fills or []:
        coin = str(f.get("coin") or "")
        if not coin or "/" in coin or coin.startswith("@"):
            continue
        try:
            t = int(f.get("time") or 0)
            sz = float(f.get("sz") or 0.0)
        except Exception:
            continue
        if t <= 0 or sz <= 0:
            continue
        side = str(f.get("side") or "")
        if side == "B":
            delta = sz
        elif side == "A":
            delta = -sz
        else:
            continue
        sp = f.get("startPosition")
        try:
            sp = float(sp) if sp is not None else None
        except Exception:
            sp = None
        by_coin.setdefault(coin, []).append((t, delta, sp))

    durations = []
    for evs in by_coin.values():
        evs.sort(key=lambda x: x[0])
        lots = deque()  # entries: [open_time_ms or None, qty_remaining]
        pos = 0.0
        clean = False

        def apply_fill(t, delta, sp):
            nonlocal pos, clean
            if sp is not None and sp == 0.0:
                # Observed flat before this fill: everything from here is
                # fully observable. (Reconcile any tracked drift away.)
                if pos != 0.0:
                    lots.clear()
                    pos = 0.0
                clean = True
            elif sp is not None and abs(sp - pos) > max(1e-8, 1e-6 * max(1.0, abs(pos), abs(sp))):
                # Window truncation / data gap: realign to the exchange-
                # reported pre-fill position (unknown age) and distrust
                # pairing until the next flat point.
                lots.clear()
                if sp != 0.0:
                    lots.append([None, abs(sp)])
                pos = sp
                clean = False
            if pos == 0.0 or (delta > 0) == (pos > 0):
                lots.append([t if clean else None, abs(delta)])
                pos += delta
            else:
                # Closing (possibly flipping): consume lots FIFO.
                remaining = abs(delta)
                while remaining > 1e-12 and lots:
                    lot_t, lot_q = lots[0]
                    take = min(lot_q, remaining)
                    if lot_t is not None and take > 0:
                        durations.append((t - lot_t) / 60000.0)
                    lot_q -= take
                    remaining -= take
                    if lot_q <= 1e-12:
                        lots.popleft()
                    else:
                        lots[0][1] = lot_q
                pos += delta
                if remaining > 1e-12:
                    # Flip remainder opens a fresh lot at this fill.
                    lots.append([t if clean else None, remaining])
            if pos == 0.0:
                clean = True

        i = 0
        while i < len(evs):
            j = i
            while j < len(evs) and evs[j][0] == evs[i][0]:
                j += 1
            group = list(evs[i:j])
            while group:
                pick = None
                for k, (gt, gdelta, gsp) in enumerate(group):
                    if gsp is None or abs(gsp - pos) <= max(1e-8, 1e-6 * max(1.0, abs(pos), abs(gsp))):
                        pick = k
                        break
                if pick is None:
                    pick = 0
                gt, gdelta, gsp = group.pop(pick)
                apply_fill(gt, gdelta, gsp)
            i = j
    if len(durations) < NEW_MIN_HOLD_SAMPLES:
        return None, len(durations)
    return round(statistics.median(durations), 1), len(durations)
