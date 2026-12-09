#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cex_criteria.py — CEX quality gates ported from hl_criteria (2026-12-10).
Same yardsticks as the HL side: multi-window PnL consistency (7d / 30d /
all-time must all be positive), blowoff exclusion, Bayesian-shrunk win rate.
Used by selection (rebalance.pool_scan) and health checks (rebalance.eval_book).
Advisory only: it flags/filters candidates, never disposes of live books.
"""

BLOWOFF_ROI_30D = 8.0      # 30d ROI above 800% = blowoff, exclude (HL: NEW_MAX_ROI_30D_BLOWOFF)
BAYES_M = 20.0             # Bayesian shrinkage strength (HL scoring uses m=20)
BAYES_PRIOR = 0.5
MIN_BAYES_WR = 0.45        # warn when shrunk win rate below this (needs >= 10 closed)
MIN_MEDIAN_HOLD_MIN = 10.0  # median hold below this is uncatchable for 25-60s polling copy
MAX_CLOSES_PER_DAY = 60.0   # sustained close rate above this is machine scalping


def bayesian_winrate(wins, n, m=BAYES_M, prior=BAYES_PRIOR):
    if n <= 0:
        return prior
    return (wins + m * prior) / (n + m)


def window_consistency_reasons(pnl_7d, pnl_30d, pnl_all):
    """All three windows must be positive; values may be amounts or ratios (sign only)."""
    reasons = []
    if pnl_7d is not None and pnl_7d <= 0:
        reasons.append("7d window non-positive (%.4g)" % pnl_7d)
    if pnl_30d is not None and pnl_30d <= 0:
        reasons.append("30d window non-positive (%.4g)" % pnl_30d)
    if pnl_all is not None and pnl_all <= 0:
        reasons.append("all-time window non-positive (%.4g)" % pnl_all)
    return reasons


def followability_reasons(median_hold_min, closes_per_day):
    """Poll intervals are 25-60s; a leader whose median hold is only a few
    minutes, or who closes dozens of positions a day, cannot be mirrored
    faithfully -- by the time the copy opens, the edge is gone."""
    reasons = []
    if median_hold_min is not None and median_hold_min < MIN_MEDIAN_HOLD_MIN:
        reasons.append("scalper: median hold %.1fmin < %.0fmin" % (median_hold_min, MIN_MEDIAN_HOLD_MIN))
    if closes_per_day is not None and closes_per_day > MAX_CLOSES_PER_DAY:
        reasons.append("freq: %.0f closes/day > %.0f" % (closes_per_day, MAX_CLOSES_PER_DAY))
    return reasons
