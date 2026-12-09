#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hl_pool_refresh.py — Weekly auto-hygiene & replenishment for the 13-trader HL resonance pool.

Usage:
  python3 hl_pool_refresh.py          # Check pool, drop drifted/inactive members, refill to 13, push Feishu on changes
  python3 hl_pool_refresh.py --dry    # Preview only, do not modify hl_resonance_config.json or push Feishu
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import hl_criteria

BASE_DIR = os.environ.get("HL_PAPER_DIR", "/home/opc/okx-paper-copy")
RES_CFG_PATH = os.path.join(BASE_DIR, "hl_resonance_config.json")
SCAN_PATH = os.path.join(BASE_DIR, "hl_leader_scan.json")
SCOUT_PATH = os.path.join(BASE_DIR, "multi_scout.json")
RETIRED_PATH = os.path.join(BASE_DIR, "retired_leaders.json")
LB_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
INFO_URL = "https://api.hyperliquid.xyz/info"
CST = timezone(timedelta(hours=8))

TARGET_POOL_SIZE = 13
MAX_SAME_TOP_COIN = 3
MIN_EQUITY_KEEP = 30000.0
MIN_EQUITY_NEW = 50000.0
MAX_COINS_KEEP = 6
MAX_COINS_NEW = 5
MAX_OPD_KEEP = 35.0
MAX_OPD_NEW = 30.0
MAX_LEV_KEEP = 12.0
MAX_LEV_NEW = 10.0
MAX_HIP3_KEEP = 0.40
MAX_HIP3_NEW = 0.30
MAX_SILENT_HOURS_KEEP = 336.0  # 14 days
MAX_SILENT_HOURS_NEW = 168.0   # 7 days


def now_cst_str():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M CST")


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def atomic_write_json(path, data):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_retired_codes():
    """Leader codes this paper system has already retired (retired_leaders.json,
    shared with hl_rebalance.py). Retired traders must never re-enter the pool."""
    raw = read_json(RETIRED_PATH, []) or []
    codes = set()
    for x in raw:
        if isinstance(x, str) and x.strip():
            codes.add(x.strip())
        elif isinstance(x, dict):
            c = x.get("code") or x.get("leader_code")
            if c:
                codes.add(str(c).strip())
    return codes


RETIRED_CODES = load_retired_codes()


def is_retired_addr(addr):
    """Map a full address to its leader code (same derivation as hl_leader_scan.py)
    and check it against the paper-retired blacklist."""
    if not addr:
        return False
    a = str(addr).lower()
    return f"HL_{a[2:6]}{a[-4:]}" in RETIRED_CODES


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
                    "User-Agent": "hl-pool-refresh/1.0",
                    "Connection": "close",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if i + 1 < retries:
                time.sleep(2.5 * (i + 1) if "429" in str(e) else 0.8)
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

def calc_drawdown_from_portfolio(portfolio_data, period="month"):
    """Same real-trading drawdown formula as hl_leader_scan.py (strips deposit/withdraw noise)."""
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
    peak_pnl, peak_eq_ref, max_dd = None, median_eq, 0.0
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


def check_trader(addr, is_new=False, roi_30d=None, pnl_7d=None, pnl_30d=None, pnl_long=None):
    st = fetch_all_dex_state(addr)
    time.sleep(0.45)
    ms = st.get("marginSummary") or {}
    eq = float(ms.get("accountValue") or 0.0)
    ntl = float(ms.get("totalNtlPos") or 0.0)
    margin_used = float(ms.get("totalMarginUsed") or 0.0)
    lev = (ntl / eq) if eq > 0 else 99.0
    margin_ratio = (margin_used / eq) if eq > 0 else 1.0
    pos = [x["position"] for x in (st.get("assetPositions") or []) if float(x["position"].get("szi") or 0.0) != 0.0]
    n_coins = len(pos)
    top_coin = None
    if pos:
        top_p = max(pos, key=lambda p: abs(float(p.get("positionValue") or 0.0)))
        top_coin = str(top_p.get("coin") or "").strip() or None

    # Quick early-exit for new candidates before extra API calls
    if is_new and (
        eq < hl_criteria.NEW_MIN_EQUITY
        or n_coins > MAX_COINS_NEW
        or lev > hl_criteria.NEW_MAX_EFF_LEV
        or margin_ratio > hl_criteria.NEW_MAX_MARGIN_RATIO
    ):
        ok_q, reasons_q, _ = hl_criteria.evaluate_new_candidate(
            live_eq=eq, eff_lev=lev, margin_ratio=margin_ratio, dd_30d=0.0, roi_30d=roi_30d,
            orders_per_day=0.0, last_trade_h=0.0, hip3_pct=0.0, n_closed=hl_criteria.NEW_MIN_CLOSED,
            max_coins=MAX_COINS_NEW, n_coins=n_coins,
        )
        return False, reasons_q, {"eq": round(eq), "coins": n_coins, "lev": round(lev, 1), "margin_ratio": round(margin_ratio, 4), "top_coin": top_coin}

    dd_30d = None
    if is_new:
        port = hl_post({"type": "portfolio", "user": addr})
        time.sleep(0.45)
        dd_30d = calc_drawdown_from_portfolio(port, "month")
        weekly_segs = calc_weekly_seg_pnls(port, "month")

    start_30d = int((time.time() - 30 * 86400) * 1000)
    raw_fills = hl_post({"type": "userFills", "user": addr}) or []
    fills = [f for f in raw_fills if int(f.get("time") or 0) >= start_30d]
    time.sleep(0.45)
    opd, last_h, hip3, n_closed = 0.0, 9999.0, 0.0, 0
    if fills:
        times = [f["time"] for f in fills if "time" in f]
        if times:
            span_days = max((max(times) - min(times)) / 86400000.0, 0.05) if len(raw_fills) >= 1990 else 30.0
            last_h = (time.time() * 1000 - max(times)) / 3600000.0
            oids = set(f.get("oid") for f in fills)
            opd = len(oids) / span_days
        hip3 = sum(1 for f in fills if ":" in str(f.get("coin", ""))) / len(fills)
        closed_oids = {f.get("oid") for f in fills if float(f.get("closedPnl") or 0.0) != 0.0}
        n_closed = len(closed_oids)
    med_hold_min, hold_samples = hl_criteria.median_hold_minutes(fills)

    if is_new:
        # Delegate 100% of new-candidate hard checks to shared hl_criteria.evaluate_new_candidate
        passed, reasons, calmar_30d = hl_criteria.evaluate_new_candidate(
            live_eq=eq,
            eff_lev=lev,
            margin_ratio=margin_ratio,
            dd_30d=dd_30d,
            roi_30d=roi_30d,
            pnl_7d=pnl_7d,
            pnl_30d=pnl_30d,
            pnl_long=pnl_long,
            weekly_seg_pnls=weekly_segs,
            orders_per_day=opd,
            median_hold_min=med_hold_min,
            last_trade_h=last_h,
            hip3_pct=hip3,
            n_closed=n_closed,
            max_coins=MAX_COINS_NEW,
            n_coins=n_coins,
        )
        return passed, reasons, {
            "eq": round(eq), "coins": n_coins, "lev": round(lev, 1), "margin_ratio": round(margin_ratio, 4),
            "opd": round(opd, 1), "last_h": round(last_h, 1), "top_coin": top_coin,
            "dd_30d": dd_30d, "calmar_30d": calmar_30d,
            "med_hold_min": med_hold_min, "hold_samples": hold_samples,
        }

    # Existing-member retention check (wider tolerance than new-candidate bar)
    reasons = []
    if eq < MIN_EQUITY_KEEP:
        reasons.append(f"eq={eq:,.0f}<{MIN_EQUITY_KEEP:,.0f}")
    if n_coins > MAX_COINS_KEEP:
        reasons.append(f"coins={n_coins}>{MAX_COINS_KEEP}")
    if lev > MAX_LEV_KEEP:
        reasons.append(f"lev={lev:.1f}x>{MAX_LEV_KEEP:.0f}x")
    if opd > MAX_OPD_KEEP:
        reasons.append(f"freq={opd:.1f}/d>{MAX_OPD_KEEP:.0f}")
    if hip3 > MAX_HIP3_KEEP:
        reasons.append(f"hip3={hip3*100:.0f}%>{MAX_HIP3_KEEP*100:.0f}%")
    if last_h > MAX_SILENT_HOURS_KEEP:
        reasons.append(f"silent={last_h/24:.0f}d>{MAX_SILENT_HOURS_KEEP/24:.0f}d")

    return len(reasons) == 0, reasons, {
        "eq": round(eq), "coins": n_coins, "lev": round(lev, 1), "margin_ratio": round(margin_ratio, 4),
        "opd": round(opd, 1), "last_h": round(last_h, 1), "top_coin": top_coin,
        "med_hold_min": med_hold_min, "hold_samples": hold_samples,
    }


def fetch_lb_candidates(exclude_addrs, need_n, coin_slots=None):
    coin_slots = coin_slots if coin_slots is not None else {}
    tmp = f"/tmp/hl_lb_pool_ref_{os.getpid()}.json"
    try:
        subprocess.run(["curl", "-sS", "--max-time", "45", "-o", tmp, LB_URL], capture_output=True, check=True)
        rows = json.load(open(tmp)).get("leaderboardRows") or []
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass

    def gw(r, p):
        for k, v in (r.get("windowPerformances") or []):
            if k == p:
                return float(v.get("pnl") or 0), float(v.get("roi") or 0), float(v.get("vlm") or 0)
        return 0.0, 0.0, 0.0

    exclude_lc = {a.lower() for a in exclude_addrs}
    max_roi = float(getattr(hl_criteria, "NEW_MAX_ROI_30D_BLOWOFF", 3.0))
    cands = []
    for r in rows:
        addr = r.get("ethAddress")
        if not addr or addr.lower() in exclude_lc or is_retired_addr(addr):
            continue
        acct = float(r.get("accountValue") or 0)
        wp, _, wv = gw(r, "week")
        mp, mr, _ = gw(r, "month")
        ap, _, av = gw(r, "allTime")
        if acct >= 60000 and wv > 0 and mp >= 25000 and ap >= 50000 and 0.15 <= mr <= max_roi and av > 0:
            eff = ap / av
            if eff >= 0.002 and av < 5_000_000_000:
                cands.append((mr * min(eff * 100, 5.0), r))
    cands.sort(key=lambda x: -x[0])

    added = []
    for _, r in cands[:60]:
        if len(added) >= need_n:
            break
        addr = r.get("ethAddress")
        wp, _, _ = gw(r, "week")
        mp, mr, _ = gw(r, "month")
        ap, _, _ = gw(r, "allTime")
        try:
            ok, _, stats = check_trader(addr, is_new=True, roi_30d=mr, pnl_7d=wp, pnl_30d=mp, pnl_long=ap)
        except Exception:
            continue
        if ok:
            tc = stats.get("top_coin")
            if tc and coin_slots.get(tc, 0) >= MAX_SAME_TOP_COIN:
                continue  # prevent single-coin赛道 crowding
            if tc:
                coin_slots[tc] = coin_slots.get(tc, 0) + 1
            nm = r.get("displayName") or f"0x{addr[2:6]}..{addr[-4:]}"
            added.append({"name": nm, "address": addr, "stats": stats})
    return added


def get_feishu_webhook():
    w = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if w:
        return w
    try:
        with open(os.path.join(BASE_DIR, "webhook.env"), "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln.startswith("FEISHU_WEBHOOK="):
                    return ln.split("=", 1)[1].strip().strip("'\"")
    except Exception:
        pass
    return ""


def send_feishu(title, lines):
    webhook = get_feishu_webhook()
    if not webhook:
        return False
    payload = {"msg_type": "text", "content": {"text": f"{title}\n" + "\n".join(lines)}}
    req = urllib.request.Request(
        webhook,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status == 200


def main():
    ap = argparse.ArgumentParser(description="Weekly HL resonance pool refresh")
    ap.add_argument("--dry", action="store_true", help="Dry run only")
    args = ap.parse_args()

    cfg = read_json(RES_CFG_PATH, {})
    cur_pool = cfg.get("signal_pool") or []
    kept, dropped = [], []
    coin_slots = {}

    print(f"[{now_cst_str()}] Checking {len(cur_pool)} traders in resonance pool...", flush=True)
    for t in cur_pool:
        addr = t["address"]
        if is_retired_addr(addr):
            dropped.append((t, ["retired_by_paper"]))
            print(f"  DROP {t['name']:18s} | retired_by_paper", flush=True)
            continue
        try:
            ok, reasons, stats = check_trader(addr, is_new=False)
        except Exception as e:
            print(f"  KEEP (err) {t['name']}: {e}", flush=True)
            kept.append(t)
            continue
        if ok:
            kept.append(t)
            tc = stats.get("top_coin")
            if tc:
                coin_slots[tc] = coin_slots.get(tc, 0) + 1
            print(f"  OK   {t['name']:18s} | eq={stats['eq']:>8,} | coins={stats['coins']} | top={tc or '-'} | lev={stats['lev']}x | {stats['opd']}/d", flush=True)
        else:
            dropped.append((t, reasons))
            print(f"  DROP {t['name']:18s} | {','.join(reasons)}", flush=True)

    need = max(0, TARGET_POOL_SIZE - len(kept))
    added = []
    exclude = {t["address"] for t in kept} | {t["address"] for t, _ in dropped}

    if need > 0:
        # 1) Try passed list from fresh (<=2h) & valid hl_leader_scan.json first
        scan = read_json(SCAN_PATH, {})
        scan_fresh = (
            scan.get("status") == "ok"
            and (time.time() - float(scan.get("scan_ts") or 0.0)) <= 7200.0
        )
        if scan_fresh:
            print(f"Using fresh scan batch: {scan.get('scan_id')}", flush=True)
            for x in (scan.get("passed") or []):
                if len(added) >= need:
                    break
                addr = x.get("address")
                if not addr or addr in exclude or is_retired_addr(addr):
                    continue
                try:
                    ok, _, stats = check_trader(addr, is_new=True, roi_30d=x.get("roi_30d"))
                except Exception:
                    continue
                if ok:
                    tc = stats.get("top_coin")
                    if tc and coin_slots.get(tc, 0) >= MAX_SAME_TOP_COIN:
                        continue
                    if tc:
                        coin_slots[tc] = coin_slots.get(tc, 0) + 1
                    nm = (x.get("name") or "").replace("[HL] ", "") or f"0x{addr[2:6]}..{addr[-4:]}"
                    added.append({"name": nm, "address": addr, "stats": stats})
                    exclude.add(addr)
        else:
            print("Scan batch missing or stale (>2h); falling back directly to full leaderboard with identical quality gates.", flush=True)

        # 2) Try fresh (<=12h) Hyperdash candidates from multi_scout.json before full leaderboard
        if len(added) < need:
            scout = read_json(SCOUT_PATH, {})
            hd = scout.get("hyperdash") or {}
            hd_ts = 0.0
            try:
                upd = scout.get("updated_at")
                if upd:
                    hd_ts = datetime.strptime(upd, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            except Exception:
                hd_ts = 0.0
            hd_fresh = bool(hd.get("ok")) and (time.time() - hd_ts) <= 43200.0
            if hd_fresh:
                hd_items = hd.get("items") or []
                print(f"Using fresh Hyperdash scout candidates: {len(hd_items)} items", flush=True)
                exclude_lc = {a.lower() for a in exclude}
                for x in hd_items:
                    if len(added) >= need:
                        break
                    addr = (x.get("address") or "").strip()
                    if not addr or addr.lower() in exclude_lc or is_retired_addr(addr):
                        continue
                    raw_roi = x.get("roi_30d")
                    roi_ratio = (float(raw_roi) / 100.0) if raw_roi is not None else None
                    try:
                        ok, _, stats = check_trader(
                            addr,
                            is_new=True,
                            roi_30d=roi_ratio,
                            pnl_30d=x.get("pnl_30d"),
                            pnl_long=x.get("pnl_all"),
                        )
                    except Exception:
                        continue
                    if ok:
                        tc = stats.get("top_coin")
                        if tc and coin_slots.get(tc, 0) >= MAX_SAME_TOP_COIN:
                            continue
                        if tc:
                            coin_slots[tc] = coin_slots.get(tc, 0) + 1
                        nm = (x.get("name") or "").replace("[HL] ", "") or f"0x{addr[2:6]}..{addr[-4:]}"
                        added.append({"name": nm, "address": addr, "stats": stats, "source": "hyperdash"})
                        exclude.add(addr)
                        exclude_lc.add(addr.lower())
            else:
                print("Hyperdash scout missing or stale (>12h); skipping to full leaderboard.", flush=True)

        # 3) Refill remainder from full leaderboard if still short
        if len(added) < need:
            added.extend(fetch_lb_candidates(exclude, need - len(added), coin_slots))

    new_pool = kept + [{"name": a["name"], "address": a["address"]} for a in added]
    changed = bool(dropped or added)
    print(f"Result: kept={len(kept)}, dropped={len(dropped)}, added={len(added)}, final={len(new_pool)}", flush=True)

    if changed and not args.dry:
        cfg["signal_pool"] = new_pool
        cfg["name"] = f"[HL] 共振优价 v2 ({len(new_pool)}人方向池)"
        atomic_write_json(RES_CFG_PATH, cfg)
        lines = [f"池规模：{len(cur_pool)} -> {len(new_pool)} 人"]
        if dropped:
            lines.append("淘汰：")
            for t, r in dropped:
                lines.append(f"- {t['name']} ({','.join(r)})")
        if added:
            lines.append("补位：")
            for a in added:
                st = a["stats"]
                lines.append(f"+ {a['name']} (权益 {st['eq']:,}U, {st['coins']}币, {st['lev']}x, {st['opd']}/d)")
        ok = send_feishu(f"[Hyperliquid 共振池周度换血] {now_cst_str()}", lines)
        print(f"Updated {RES_CFG_PATH} | Feishu: {'OK' if ok else 'SKIP/ERR'}", flush=True)
    else:
        print(f"No write (changed={changed}, dry={args.dry}).", flush=True)


if __name__ == "__main__":
    main()
