#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hl_leader_scan.py — Hyperliquid 带单员四层自动筛选器

第1层 本金与多周期收益  accountValue >= 50k、7d>0、30d>=30k、allTime>0、30d ROI >= 20%
第2层 收益质量          从 portfolio 30d 净值曲线自算真实最大回撤 <= 35%、Calmar >= 1.5
第3层 链上成交体检      日均订单 <= 30（排除高频/做市）、72h 内活跃、HIP-3/股票标的占比 <= 30%
第4层 实盘仓位纪律      实时权益 >= 50k、当前有效杠杆 <= 10x、保证金占比 <= 80%

默认只读输出 /home/opc/okx-paper-copy/hl_leader_scan.json；
加 --apply-top N 可将综合排名前 N 写入 hl_leaders.json（保留原有风控参数）。
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from datetime import datetime, timezone

import hl_criteria

BASE_DIR = os.environ.get("HL_PAPER_DIR", "/home/opc/okx-paper-copy")
OUT_PATH = os.path.join(BASE_DIR, "hl_leader_scan.json")
LEADERS_PATH = os.path.join(BASE_DIR, "hl_leaders.json")
RETIRED_PATH = os.path.join(BASE_DIR, "retired_leaders.json")
LB_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
INFO_URL = "https://api.hyperliquid.xyz/info"


def utc_now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path, data):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_retired_codes():
    """Leader codes this paper system has already retired (retired_leaders.json,
    shared with hl_rebalance.py). A retired trader must never be re-admitted."""
    try:
        with open(RETIRED_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return set()
    codes = set()
    for x in raw or []:
        if isinstance(x, str) and x.strip():
            codes.add(x.strip())
        elif isinstance(x, dict):
            c = x.get("code") or x.get("leader_code")
            if c:
                codes.add(str(c).strip())
    return codes


RETIRED_CODES = load_retired_codes()


def hl_post(payload, timeout=12, retries=4):
    body = json.dumps(payload).encode("utf-8")
    last_err = None
    for i in range(retries):
        try:
            req = urllib.request.Request(
                INFO_URL,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "hl-leader-scan/1.0",
                    "Connection": "close",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if i + 1 < retries:
                backoff = (2.5 * (i + 1)) if "429" in str(e) else 0.8
                time.sleep(backoff)
    raise last_err



# === HIP-3 multi-dex support (patched 2026-12-04) ===
# clearinghouseState / allMids / metaAndAssetCtxs without a "dex" field only
# cover the main perp dex; HIP-3 builder dexes (xyz, flx, ...) must be queried
# per-dex and merged, otherwise HIP-3 positions are invisible to the bot.
_HL_DEX_CACHE = {"names": None, "ts": 0.0}


def _hl_dex_names():
    now = time.time()
    if _HL_DEX_CACHE["names"] is not None and now - _HL_DEX_CACHE["ts"] < 3600:
        return _HL_DEX_CACHE["names"]
    names = [""]
    try:
        raw = hl_post({"type": "perpDexs"}, timeout=8, retries=1)
        for entry in raw or []:
            if entry and entry.get("name"):
                names.append(entry["name"])
    except Exception:
        pass
    _HL_DEX_CACHE["names"] = names
    _HL_DEX_CACHE["ts"] = now
    return names


def fetch_all_dex_state(addr, timeout=10):
    """clearinghouseState merged across the main dex and all builder dexes.

    assetPositions are concatenated; marginSummary accountValue / totalNtlPos /
    totalMarginUsed are summed across dexes. A failure on the main dex raises
    (same semantics as the previous single-dex call); a failure on a builder
    dex skips that dex.
    """
    merged_positions = []
    sums = {"accountValue": 0.0, "totalNtlPos": 0.0, "totalMarginUsed": 0.0}
    for dex in _hl_dex_names():
        payload = {"type": "clearinghouseState", "user": addr}
        if dex:
            payload["dex"] = dex
        try:
            st = hl_post(payload, timeout=timeout)
        except Exception:
            if not dex:
                raise
            continue
        merged_positions.extend(st.get("assetPositions") or [])
        ms = st.get("marginSummary") or {}
        for k in sums:
            try:
                sums[k] += float(ms.get(k) or 0.0)
            except Exception:
                pass
    return {
        "assetPositions": merged_positions,
        "marginSummary": {k: str(v) for k, v in sums.items()},
    }

def fetch_leaderboard(timeout=45):
    """拉取完整排行榜（US 机房直连全量约 39MB，支持超时截断兜底）"""
    tmp = f"/tmp/hl_lb_scan_{os.getpid()}.json"
    try:
        subprocess.run(
            ["curl", "-sS", "--max-time", str(timeout), "-o", tmp, LB_URL],
            capture_output=True,
            check=False,
        )
        with open(tmp, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass

    try:
        return json.loads(text).get("leaderboardRows") or []
    except Exception:
        idx = text.rfind("    },\n")
        if idx <= 0:
            raise RuntimeError("Failed to parse leaderboard JSON")
        return json.loads(text[: idx + 5] + "\n  ]\n}").get("leaderboardRows") or []


WR_SHRINK_M = 20.0  # Bayesian prior strength (pseudo-trades) for win-rate shrinkage in score


def get_win(row, period):
    for p, v in row.get("windowPerformances") or []:
        if p == period:
            return (
                float(v.get("pnl") or 0.0),
                float(v.get("roi") or 0.0),
                float(v.get("vlm") or 0.0),
            )
    return 0.0, 0.0, 0.0


def calc_drawdown_from_portfolio(portfolio_data, period="month"):
    """从 portfolio 接口的 pnlHistory + accountValueHistory 计算真实交易最大回撤（剔除充提现干扰）"""
    if not isinstance(portfolio_data, list):
        return None
    target = None
    for item in portfolio_data:
        if isinstance(item, list) and len(item) == 2 and item[0] == period:
            target = item[1]
            break
    if not isinstance(target, dict):
        return None
    pnl_hist = target.get("pnlHistory") or []
    val_hist = target.get("accountValueHistory") or []
    if len(pnl_hist) < 3:
        return None

    # Build timestamp -> accountValue map for denominator reference
    val_map = {}
    eq_vals = []
    for pt in val_hist:
        try:
            v = float(pt[1])
            if v > 0:
                val_map[pt[0]] = v
                eq_vals.append(v)
        except Exception:
            pass
    if not eq_vals:
        return None
    median_eq = sorted(eq_vals)[len(eq_vals) // 2]

    peak_pnl = None
    peak_eq_ref = median_eq
    max_dd = 0.0
    for pt in pnl_hist:
        try:
            ts, pnl = pt[0], float(pt[1])
        except Exception:
            continue
        eq = val_map.get(ts, median_eq)
        if peak_pnl is None or pnl > peak_pnl:
            peak_pnl = pnl
            peak_eq_ref = max(eq, median_eq * 0.5, 1.0)
        else:
            dd = (peak_pnl - pnl) / max(peak_eq_ref, 1.0)
            if dd > max_dd:
                max_dd = dd
    return round(min(max_dd, 1.0), 4)


def calc_weekly_seg_pnls(portfolio_data, period="month"):
    """Split the period's cumulative pnlHistory into 7-day segments.
    Returns per-segment PnL deltas (oldest first), or None if <2 segments can be formed."""
    if not isinstance(portfolio_data, list):
        return None
    target = None
    for item in portfolio_data:
        if isinstance(item, list) and len(item) == 2 and item[0] == period:
            target = item[1]
            break
    if not isinstance(target, dict):
        return None
    pts = []
    for pt in (target.get("pnlHistory") or []):
        try:
            pts.append((int(pt[0]), float(pt[1])))
        except Exception:
            continue
    if len(pts) < 8:
        return None
    pts.sort()
    t0 = pts[0][0]
    week_ms = 7 * 86400 * 1000
    buckets = {}
    for ts, cum in pts:
        buckets[(ts - t0) // week_ms] = cum
    keys = sorted(buckets)
    if len(keys) < 2:
        return None
    segs = []
    prev = 0.0
    for k in keys:
        segs.append(buckets[k] - prev)
        prev = buckets[k]
    return segs


def inspect_trader(row, now_ms, channel="roi"):
    addr = row.get("ethAddress", "")
    name = row.get("displayName") or f"0x{addr[2:6]}..{addr[-4:]}"
    wp, wr, _ = get_win(row, "week")
    mp, mr, mv = get_win(row, "month")
    ap, ar, av = get_win(row, "allTime")
    pnl_eff = (ap / av) if av > 0 else 0.0

    reasons = []

    # Layer 2: portfolio drawdown
    try:
        port = hl_post({"type": "portfolio", "user": addr}, timeout=12)
        dd_30d = calc_drawdown_from_portfolio(port, "month")
    except Exception as e:
        return None, f"portfolio_err:{str(e)[:40]}"

    # Layer 3: userFills behavior (most recent up to 2000 fills, filtered to last 30 days)
    # Note: userFillsByTime(startTime=30d) truncates oldest-first at 2000 fills and falsely flags active traders as inactive.
    try:
        start_30d = int(now_ms - 30 * 86400 * 1000)
        raw_fills = hl_post({"type": "userFills", "user": addr}, timeout=12) or []
        fills = [f for f in raw_fills if int(f.get("time") or 0) >= start_30d]
    except Exception as e:
        return None, f"fills_err:{str(e)[:40]}"
    if not fills:
        return None, "no_fills_30d"

    times = [f["time"] for f in fills if "time" in f]
    if not times:
        return None, "no_fill_times"
    t_min, t_max = min(times), max(times)
    span_days = max((t_max - t_min) / 86400000.0, 0.05) if len(raw_fills) >= 1990 else 30.0
    last_trade_h = (now_ms - t_max) / 3600000.0
    oids = set(f.get("oid") for f in fills)
    orders_per_day = len(oids) / span_days
    cutoff_7d_ms = now_ms - 7 * 86400 * 1000
    open_oids_7d = {
        f.get("oid") for f in fills
        if int(f.get("time") or 0) >= cutoff_7d_ms and str(f.get("dir") or "").startswith("Open")
    }
    opens_7d = len(open_oids_7d)
    opens_per_day_7d = opens_7d / 7.0
    taker_pct = sum(1 for f in fills if f.get("crossed")) / len(fills)
    hip3_pct = sum(1 for f in fills if ":" in str(f.get("coin", ""))) / len(fills)

    # Closed PnL win rate & profit factor (aggregated by oid)
    oid_pnl = {}
    for f in fills:
        cp = float(f.get("closedPnl") or 0.0)
        if cp != 0.0:
            oid = f.get("oid")
            oid_pnl[oid] = oid_pnl.get(oid, 0.0) + cp
    wins = [v for v in oid_pnl.values() if v > 0]
    losses = [v for v in oid_pnl.values() if v < 0]
    n_closed = len(wins) + len(losses)
    win_rate = (len(wins) / n_closed) if n_closed > 0 else 0.0
    sum_w = sum(wins)
    sum_l = abs(sum(losses))
    profit_factor = (sum_w / sum_l) if sum_l > 0 else (9.9 if sum_w > 0 else 0.0)
    med_hold_min, hold_samples = hl_criteria.median_hold_minutes(fills)
    top_coins = [c for c, _ in Counter(f.get("coin") for f in fills).most_common(4)]

    # Layer 4: live clearinghouseState
    try:
        st = fetch_all_dex_state(addr, timeout=12)
    except Exception as e:
        return None, f"state_err:{str(e)[:40]}"
    ms = st.get("marginSummary") or {}
    live_eq = float(ms.get("accountValue") or 0.0)
    live_ntl = float(ms.get("totalNtlPos") or 0.0)
    live_margin = float(ms.get("totalMarginUsed") or 0.0)
    eff_lev = (live_ntl / live_eq) if live_eq > 0 else 99.0
    margin_ratio = (live_margin / live_eq) if live_eq > 0 else 1.0

    weekly_segs = calc_weekly_seg_pnls(port, "month")

    # Unified single-source-of-truth quality check (shared with hl_pool_refresh.py)
    passed_ok, reasons, calmar_30d = hl_criteria.evaluate_new_candidate(
        live_eq=live_eq,
        eff_lev=eff_lev,
        margin_ratio=margin_ratio,
        dd_30d=dd_30d,
        roi_30d=mr,
        pnl_7d=wp,
        pnl_30d=mp,
        pnl_long=ap,
        weekly_seg_pnls=weekly_segs,
        min_roi_30d=(0.10 if channel == "low_freq_alpha" else hl_criteria.NEW_MIN_ROI_30D),
        orders_per_day=orders_per_day,
        median_hold_min=med_hold_min,
        last_trade_h=last_trade_h,
        hip3_pct=hip3_pct,
        n_closed=n_closed,
    )

    # Paper-retired blacklist: a trader retired by this system must never pass again
    # (on 2026-12-02 cbb9 passed a scan hours after being retired by the paper system).
    _a = addr.lower()
    if f"HL_{_a[2:6]}{_a[-4:]}" in RETIRED_CODES:
        reasons.append("retired_by_paper")
    if opens_7d < 2:
        reasons.append(f"low_opens7d={opens_7d}<2")

    # Composite copy-friendliness score
    maker_score = (1.0 - taker_pct) * 2.0
    # Sweet-spot 7d new-open frequency score (rewards 0.5-6.0 new opens/day; 0 opens -> 0 pts instead of max pts)
    if opens_per_day_7d <= 0.0:
        freq_score = 0.0
    elif opens_per_day_7d < 0.5:
        freq_score = 4.0 * (opens_per_day_7d / 0.5)
    elif opens_per_day_7d <= 6.0:
        freq_score = 4.0
    else:
        freq_score = max(0.0, 4.0 - (opens_per_day_7d - 6.0) * 0.4)
    lev_score = max(0.0, 2.0 - eff_lev / 5.0)
    # Bayesian shrinkage of win rate toward 0.5 (prior strength WR_SHRINK_M pseudo-trades):
    # a 32/32 trader scores ~0.81 instead of 1.0, so tiny samples cannot crush steady large-sample traders.
    win_rate_adj = (len(wins) + 0.5 * WR_SHRINK_M) / (n_closed + WR_SHRINK_M) if n_closed > 0 else 0.5
    score = min(calmar_30d, 15.0) + maker_score + freq_score + lev_score + win_rate_adj * 2.0

    info = {
        "code": f"HL_{addr[2:6]}{addr[-4:]}",
        "name": f"[HL] {name}",
        "address": addr,
        "channel": channel,
        "pnl_efficiency": round(pnl_eff, 4),
        "live_equity": round(live_eq, 2),
        "eff_leverage": round(eff_lev, 2),
        "margin_ratio": round(margin_ratio, 4),
        "pnl_7d": round(wp, 2),
        "pnl_30d": round(mp, 2),
        "roi_30d": round(mr, 4),
        "pnl_all": round(ap, 2),
        "dd_30d": dd_30d,
        "opens_7d": opens_7d,
        "calmar_30d": round(calmar_30d, 2),
        "orders_per_day": round(orders_per_day, 1),
        "median_hold_min": med_hold_min,
        "hold_samples": hold_samples,
        "last_trade_h": round(last_trade_h, 1),
        "taker_pct": round(taker_pct, 3),
        "hip3_pct": round(hip3_pct, 3),
        "closed_orders": n_closed,
        "win_rate": round(win_rate, 3),
        "win_rate_adj": round(win_rate_adj, 3),
        "weekly_segs": ([round(float(s), 2) for s in weekly_segs] if weekly_segs else None),
        "profit_factor": round(min(profit_factor, 99.9), 2),
        "top_coins": top_coins,
        "score": round(score, 2),
        "passed": len(reasons) == 0,
        "reject_reasons": reasons,
    }
    return info, None


def main():
    ap = argparse.ArgumentParser(description="Hyperliquid 4-layer lead trader scanner")
    ap.add_argument("--top-candidates", type=int, default=100, help="Layer-1 candidates to deep-inspect")
    ap.add_argument("--apply-top", type=int, default=0, help="If >0, update hl_leaders.json with top N passed")
    args = ap.parse_args()

    t0 = time.time()
    print(f"[{utc_now_iso()}] Fetching Hyperliquid leaderboard...", flush=True)
    rows = fetch_leaderboard()
    print(f"Loaded {len(rows)} leaderboard rows.", flush=True)

    # Layer 1 dual-channel filter:
    # Channel A (multi-window consistency funnel): acct>=50k, 7d>0, 30d>0, allTime>0, 30dROI>=20% (hard pass/fail gates live in hl_criteria)
    # Channel B (Low-freq Alpha, Kopyon-style): acct>=100k, allTime>=100k, 30d>=20k, PnL/Vol>=1%
    ch_a, ch_b = [], []
    for r in rows:
        acct = float(r.get("accountValue") or 0.0)
        wp, _, wv = get_win(r, "week")
        mp, mr, mv = get_win(r, "month")
        ap_v, _, av = get_win(r, "allTime")
        if acct >= hl_criteria.NEW_MIN_EQUITY and wp > 0 and wv > 0 and mp > 0 and ap_v > 0 and mr >= hl_criteria.NEW_MIN_ROI_30D:
            ch_a.append((mr, r))
        if acct >= 100000.0 and wv > 0 and ap_v >= 100000.0 and mp >= 20000.0 and av > 0 and mr >= 0.10:
            eff = ap_v / av
            if eff >= 0.01:
                ch_b.append((eff, r))

    ch_a.sort(key=lambda x: -x[0])
    ch_b.sort(key=lambda x: -x[0])
    half = max(10, args.top_candidates // 2)
    candidates = []
    seen_addr = set()
    # Interleave Channel B (low-freq alpha) first so high-efficiency swing traders are prioritized
    for _, r in ch_b[:half]:
        a = r.get("ethAddress", "")
        if a and a not in seen_addr:
            seen_addr.add(a)
            candidates.append(("low_freq_alpha", r))
    for _, r in ch_a[: args.top_candidates]:
        if len(candidates) >= args.top_candidates:
            break
        a = r.get("ethAddress", "")
        if a and a not in seen_addr:
            seen_addr.add(a)
            candidates.append(("roi", r))

    print(
        f"Layer-1 passed: ChA(roi)={len(ch_a)}, ChB(low_freq_alpha)={len(ch_b)} -> inspecting {len(candidates)}...",
        flush=True,
    )

    now_ms = int(time.time() * 1000)
    passed = []
    rejected = []
    errors = 0

    for idx, (ch, r) in enumerate(candidates, 1):
        info, err = inspect_trader(r, now_ms, channel=ch)
        if err:
            errors += 1
            print(f"  [{idx}/{len(candidates)}] {r.get('ethAddress','')[:10]} ERR: {err}", flush=True)
            continue
        if info["passed"]:
            passed.append(info)
            tag = "PASS"
        else:
            rejected.append(info)
            tag = "FAIL(" + ",".join(info["reject_reasons"]) + ")"
        dd_str = f"{info['dd_30d']*100:4.1f}%" if info['dd_30d'] is not None else "  N/A"
        print(
            f"  [{idx}/{len(candidates)}] {info['name']:22s} | eq={info['live_equity']:>9,.0f} "
            f"| 30dROI={info['roi_30d']*100:5.1f}% | dd={dd_str} "
            f"| cal={info['calmar_30d']:5.2f} | {info['orders_per_day']:4.1f}/d | lev={info['eff_leverage']:4.1f}x | {tag}",
            flush=True,
        )
        time.sleep(0.9)

    passed.sort(key=lambda x: -x["score"])
    rejected.sort(key=lambda x: -x["score"])

    now_ts = int(time.time())
    scan_id = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("scan_%Y%m%d_%H%M%S")
    result = {
        "scan_id": scan_id,
        "scan_ts": now_ts,
        "status": "ok",
        "scanned_at": utc_now_iso(),
        "elapsed_sec": round(time.time() - t0, 1),
        "leaderboard_rows": len(rows),
        "layer1_passed": len(ch_a) + len(ch_b),
        "layer1_ch_a": len(ch_a),
        "layer1_ch_b": len(ch_b),
        "inspected": len(candidates),
        "errors": errors,
        "passed_count": len(passed),
        "passed": passed,
        "rejected": rejected[:20],
    }
    atomic_write_json(OUT_PATH, result)
    print(f"\nSaved scan report -> {OUT_PATH} (scan_id={scan_id}, passed={len(passed)}, rejected={len(rejected)}, err={errors})", flush=True)

    if passed:
        print("\n=== TOP RECOMMENDED HYPERLIQUID TRADERS ===")
        for i, x in enumerate(passed[:10], 1):
            print(
                f"{i:2d}. {x['name']:24s} {x['address']} | score={x['score']:5.2f} "
                f"| eq={x['live_equity']:,.0f} | 30dROI={x['roi_30d']*100:.1f}% | dd={(x['dd_30d'] or 0)*100:.1f}% "
                f"| calmar={x['calmar_30d']:.2f} | {x['orders_per_day']:.1f}/d | lev={x['eff_leverage']:.1f}x | coins={','.join(x['top_coins'])}"
            )

    if args.apply_top > 0 and passed:
        # Safe rotation: move replaced leaders to "draining" instead of deleting them while they may hold positions
        cfg = {}
        if os.path.exists(LEADERS_PATH):
            with open(LEADERS_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        top_new = passed[: args.apply_top]
        top_codes = {x["code"] for x in top_new}
        merged = []
        seen_c = set()
        for old in (cfg.get("leaders") or []):
            c = old.get("code")
            if not c or old.get("status") == "retired":
                continue
            seen_c.add(c)
            if c in top_codes:
                old["status"] = "active"
                merged.append(old)
            else:
                old["status"] = "draining"
                merged.append(old)
        for x in top_new:
            if x["code"] not in seen_c:
                merged.append({
                    "code": x["code"],
                    "name": x["name"],
                    "address": x["address"],
                    "status": "active",
                    "initial_capital": float(cfg.get("default_initial_capital", 1000.0)),
                    "max_lever": float(cfg.get("default_max_lever", 5.0)),
                })
                seen_c.add(x["code"])
        cfg["leaders"] = merged
        atomic_write_json(LEADERS_PATH, cfg)
        print(f"Safely rotated {LEADERS_PATH}: active={len(top_new)}, total_managed={len(merged)} (old demoted to draining).", flush=True)


if __name__ == "__main__":
    main()
