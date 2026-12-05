#!/usr/bin/env python3
"""US Stock 13F Superinvestor Resonance + Form 4 Auto-Paper Engine for IBKR (DU* Paper Only).
- Resolves SEC 13F CUSIPs natively via IBKR reqContractDetails
- Deduplicates dual-class shares (e.g., GOOG / GOOGL -> 1 slot)
- Allocates 80% of Paper NAV equal-weight across Top 8 distinct 13F Resonance stocks (10% each, 1.0x unleveraged)
- Optionally allocates up to 2x 5% (10%) to non-fund Form 4 open-market insider buys >= $100K
- Strictly idempotent: counts existing positions + open/PreSubmitted orders to prevent double orders
- Writes /home/opc/us-stock-radar/ibkr_paper_state.json for dashboard integration
"""
import argparse
import json
import math
import os
import re
import time
import urllib.request
from datetime import datetime, timezone
from ib_async import IB, Contract, Stock, MarketOrder

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RADAR_JSON = os.path.join(BASE_DIR, "us_radar.json")
STATE_JSON = os.path.join(BASE_DIR, "ibkr_paper_state.json")
INITIAL_CAP_HKD = 1000000.0
FX_USD_HKD_FALLBACK = 7.78
TOP_N_13F = 8
WEIGHT_13F_EACH = 0.10     # 8 * 10% = 80%
MAX_FORM4_SLOTS = 2
WEIGHT_FORM4_EACH = 0.05   # up to 2 * 5% = 10% (min 10% cash reserve)


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _finite_pos(v):
    try:
        f = float(v)
        return f if (math.isfinite(f) and f > 0) else 0.0
    except Exception:
        return 0.0


def fetch_yahoo_price(symbol):
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=5d&interval=1d"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        d = json.loads(urllib.request.urlopen(req, timeout=6).read())
        meta = d["chart"]["result"][0]["meta"]
        return _finite_pos(meta.get("regularMarketPrice") or meta.get("chartPreviousClose"))
    except Exception:
        return 0.0


def get_stock_price(ib, contract):
    # 1) Try IBKR delayed snapshot
    try:
        t = ib.reqMktData(contract, "", True, False)
        ib.sleep(0.55)
        for attr in ("last", "close", "bid", "ask"):
            px = _finite_pos(getattr(t, attr, None))
            if px > 0:
                return px
    except Exception:
        pass
    # 2) Try IBKR 5-day daily historical bar (works on weekends)
    try:
        bars = ib.reqHistoricalData(
            contract,
            endDateTime="",
            durationStr="5 D",
            barSizeSetting="1 day",
            whatToShow="TRADES",
            useRTH=True,
            formatDate=1,
        )
        if bars:
            px = _finite_pos(bars[-1].close)
            if px > 0:
                return px
    except Exception:
        pass
    # 3) Fallback Yahoo Finance
    return fetch_yahoo_price(contract.symbol)


def issuer_family_key(issuer_name):
    s = re.sub(r"[^A-Z0-9 ]", " ", (issuer_name or "").upper())
    toks = [t for t in s.split() if t not in ("INC", "CORP", "CORPORATION", "CO", "CLASS", "CL", "A", "B", "C", "COM", "ORD", "PLC", "LTD", "NV", "HOLDINGS", "GROUP", "NEW", "DEL")]
    return " ".join(toks[:2]) if toks else s.strip()


def connect_paper(host="127.0.0.1", port=4002, client_id=25):
    ib = IB()
    ib.connect(host, port, clientId=client_id, timeout=12)
    accts = ib.managedAccounts()
    if not accts or not all(a.startswith("DU") for a in accts):
        ib.disconnect()
        raise RuntimeError(f"SAFETY ABORT: Expected Paper account (DU*), got {accts}")
    ib.reqMarketDataType(3)  # Free delayed data
    return ib, accts[0]


def resolve_target_basket(ib, radar, nav_usd):
    targets = []
    seen_sym = set()
    seen_fam = set()

    # 1) Top 8 distinct 13F Superinvestor Resonance equities
    for r in (radar.get("resonance_13f") or []):
        if len(targets) >= TOP_N_13F:
            break
        fam = issuer_family_key(r.get("issuer"))
        if fam in seen_fam:
            continue
        cusip = (r.get("cusip") or "").strip().upper()
        if not cusip:
            continue
        try:
            cds = ib.reqContractDetails(Contract(secType="STK", secIdType="CUSIP", secId=cusip, exchange="SMART", currency="USD"))
        except Exception:
            cds = []
        if not cds:
            continue
        con = cds[0].contract
        sym = con.symbol.upper()
        if sym in seen_sym:
            continue
        px = get_stock_price(ib, con)
        if px <= 0:
            continue
        seen_sym.add(sym)
        seen_fam.add(fam)
        target_usd = round(nav_usd * WEIGHT_13F_EACH, 2)
        target_qty = int(target_usd // px)
        if target_qty <= 0:
            continue
        targets.append({
            "symbol": sym,
            "con_id": con.conId,
            "primary_exchange": con.primaryExchange,
            "issuer": r.get("issuer"),
            "cusip": cusip,
            "sleeve": "13F共振",
            "holders": int(r.get("holder_count") or 0),
            "new_or_add": int(r.get("new_or_add") or 0),
            "avg_weight_pct": float(r.get("avg_weight_pct") or 0.0),
            "ref_price": round(px, 2),
            "target_weight_pct": round(WEIGHT_13F_EACH * 100.0, 1),
            "target_usd": target_usd,
            "target_qty": target_qty,
            "contract": con,
        })

    # 2) Up to 2 high-conviction Form 4 non-fund open-market buys >= $100K, price >= $5
    f4_added = 0
    for b in (radar.get("insider_buys_form4") or []):
        if f4_added >= MAX_FORM4_SLOTS:
            break
        if float(b.get("total_usd") or 0.0) < 100000.0:
            continue
        _apx = float(b.get("avg_price") or 0.0)
        if _apx < 5.0 or _apx > 5000.0:
            continue
        iss_u = (b.get("issuer") or "").upper()
        if any(w in iss_u for w in ("FUND", "TRUST", "ETF", "REIT", "INCOME")):
            continue
        sym = (b.get("ticker") or "").strip().upper()
        if not sym or sym in seen_sym:
            continue
        try:
            con = Stock(sym, "SMART", "USD")
            q = ib.qualifyContracts(con)
            if not q:
                continue
            con = q[0]
        except Exception:
            continue
        px = get_stock_price(ib, con)
        if px < 5.0:
            continue
        seen_sym.add(sym)
        f4_added += 1
        target_usd = round(nav_usd * WEIGHT_FORM4_EACH, 2)
        target_qty = int(target_usd // px)
        if target_qty <= 0:
            continue
        targets.append({
            "symbol": sym,
            "con_id": con.conId,
            "primary_exchange": con.primaryExchange,
            "issuer": b.get("issuer"),
            "cusip": "",
            "sleeve": "Form4增持",
            "holders": 1,
            "new_or_add": 1,
            "avg_weight_pct": 0.0,
            "ref_price": round(px, 2),
            "target_weight_pct": round(WEIGHT_FORM4_EACH * 100.0, 1),
            "target_usd": target_usd,
            "target_qty": target_qty,
            "contract": con,
        })
    return targets


def read_account_snapshot(ib, acct):
    summ = {v.tag: (v.value, v.currency) for v in ib.accountSummary(acct)}
    nav_val = float((summ.get("NetLiquidation") or ("0", "HKD"))[0])
    base_ccy = (summ.get("NetLiquidation") or ("0", "HKD"))[1]
    cash_val = float((summ.get("TotalCashValue") or ("0", base_ccy))[0])
    bp_val = float((summ.get("BuyingPower") or ("0", base_ccy))[0])
    upnl_val = float((summ.get("UnrealizedPnL") or ("0", base_ccy))[0])
    rpnl_val = float((summ.get("RealizedPnL") or ("0", base_ccy))[0])
    fx = FX_USD_HKD_FALLBACK
    nav_usd = nav_val / fx if base_ccy == "HKD" else nav_val

    port_items = ib.portfolio(acct)
    pos_list = []
    pos_map = {}
    for pi in port_items:
        sym = pi.contract.symbol.upper()
        qty = float(pi.position or 0.0)
        if qty == 0:
            continue
        avg_c = float(pi.averageCost or 0.0)
        m_px = float(pi.marketPrice or avg_c)
        m_val = float(pi.marketValue or (qty * m_px))
        upnl = float(pi.unrealizedPNL or 0.0)
        cost_basis = abs(qty * avg_c)
        roi_p = round(upnl / cost_basis * 100.0, 2) if cost_basis > 0 else 0.0
        pos_list.append({
            "symbol": sym,
            "currency": pi.contract.currency,
            "qty": qty,
            "avg_cost": round(avg_c, 2),
            "mkt_price": round(m_px, 2),
            "mkt_value": round(m_val, 2),
            "unrealized_pnl": round(upnl, 2),
            "roi_pct": roi_p,
        })
        pos_map[sym] = qty

    ib.reqAllOpenOrders()
    ib.sleep(1.0)
    open_trades = ib.openTrades()
    orders_list = []
    pending_map = {}
    for tr in open_trades:
        st = tr.orderStatus.status
        if st in ("Filled", "Cancelled", "ApiCancelled", "Inactive"):
            continue
        sym = tr.contract.symbol.upper()
        act = tr.order.action.upper()
        rem = float(tr.orderStatus.remaining or tr.order.totalQuantity or 0.0)
        signed = rem if act == "BUY" else -rem
        pending_map[sym] = pending_map.get(sym, 0.0) + signed
        orders_list.append({
            "order_id": tr.order.orderId,
            "symbol": sym,
            "action": act,
            "qty": float(tr.order.totalQuantity or 0.0),
            "remaining": rem,
            "order_type": tr.order.orderType,
            "tif": tr.order.tif,
            "status": st,
        })

    return {
        "account": acct,
        "base_currency": base_ccy,
        "fx_usd_hkd": fx,
        "net_liquidation": round(nav_val, 2),
        "net_liquidation_usd": round(nav_usd, 2),
        "total_cash": round(cash_val, 2),
        "buying_power": round(bp_val, 2),
        "unrealized_pnl": round(upnl_val, 2),
        "realized_pnl": round(rpnl_val, 2),
        "initial_capital": INITIAL_CAP_HKD if base_ccy == "HKD" else round(INITIAL_CAP_HKD / fx, 2),
        "roi_pct": round((nav_val - INITIAL_CAP_HKD) / INITIAL_CAP_HKD * 100.0, 2) if base_ccy == "HKD" else 0.0,
        "positions": pos_list,
        "open_orders": orders_list,
        "_pos_map": pos_map,
        "_pending_map": pending_map,
    }


def save_state(state_obj):
    tmp = STATE_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state_obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_JSON)


def main():
    ap = argparse.ArgumentParser(description="IBKR Paper 13F Resonance Rebalancer & Sync")
    ap.add_argument("--rebalance", action="store_true", help="Compute target basket and submit delta orders")
    ap.add_argument("--dry", action="store_true", help="Dry-run rebalance without placing orders")
    ap.add_argument("--sync", action="store_true", help="Read-only sync of IBKR Paper state to JSON")
    ap.add_argument("--client-id", type=int, default=25)
    args = ap.parse_args()

    prev = {}
    if os.path.exists(STATE_JSON):
        try:
            prev = json.load(open(STATE_JSON, encoding="utf-8"))
        except Exception:
            prev = {}

    radar = {}
    if os.path.exists(RADAR_JSON):
        radar = json.load(open(RADAR_JSON, encoding="utf-8"))

    ib = None
    try:
        ib, acct = connect_paper(client_id=args.client_id)
        snap = read_account_snapshot(ib, acct)
        pos_map = snap.pop("_pos_map")
        pending_map = snap.pop("_pending_map")

        actions = []
        target_clean = prev.get("target_basket") or []
        last_rebal = prev.get("last_rebalance_at")

        if args.rebalance:
            targets = resolve_target_basket(ib, radar, snap["net_liquidation_usd"])
            target_syms = {t["symbol"] for t in targets}
            target_clean = [{k: v for k, v in t.items() if k != "contract"} for t in targets]

            # 1) Buy/adjust target symbols
            for t in targets:
                sym = t["symbol"]
                cur_q = pos_map.get(sym, 0.0)
                pend_q = pending_map.get(sym, 0.0)
                eff_q = cur_q + pend_q
                delta = int(t["target_qty"] - eff_q)
                delta_usd = abs(delta) * t["ref_price"]
                if delta == 0 or delta_usd < max(1500.0, t["target_usd"] * 0.20):
                    actions.append(f"SKIP {sym}: eff={eff_q:.0f} target={t['target_qty']} (delta={delta})")
                    continue
                side = "BUY" if delta > 0 else "SELL"
                qty = abs(delta)
                if args.dry:
                    actions.append(f"DRY {side} {qty} {sym} @ ~${t['ref_price']:.2f} (~${qty*t['ref_price']:,.0f})")
                else:
                    order = MarketOrder(side, qty, tif="DAY")
                    order.outsideRth = False
                    tr = ib.placeOrder(t["contract"], order)
                    ib.sleep(0.4)
                    actions.append(f"SUBMIT {side} {qty} {sym} @ ~${t['ref_price']:.2f} status={tr.orderStatus.status}")

            # 2) Trim positions no longer in target basket
            for sym, cur_q in pos_map.items():
                if sym in target_syms or cur_q <= 0:
                    continue
                pend_q = pending_map.get(sym, 0.0)
                rem_sell = int(cur_q + pend_q)
                if rem_sell <= 0:
                    continue
                if args.dry:
                    actions.append(f"DRY SELL {rem_sell} {sym} (exit removed from basket)")
                else:
                    con = Stock(sym, "SMART", "USD")
                    ib.qualifyContracts(con)
                    tr = ib.placeOrder(con, MarketOrder("SELL", rem_sell, tif="DAY"))
                    ib.sleep(0.4)
                    actions.append(f"SUBMIT SELL {rem_sell} {sym} status={tr.orderStatus.status}")

            if not args.dry:
                ib.sleep(1.0)
                snap = read_account_snapshot(ib, acct)
                snap.pop("_pos_map", None)
                snap.pop("_pending_map", None)
                last_rebal = utc_now()

        # Enrich positions with sleeve tag from target_basket
        sleeve_by_sym = {t["symbol"]: t.get("sleeve", "13F共振") for t in target_clean}
        for p in snap["positions"]:
            p["sleeve"] = sleeve_by_sym.get(p["symbol"], "其他")

        out = {
            "connected": True,
            "updated_at": utc_now(),
            "last_rebalance_at": last_rebal,
            "last_error": None,
            **snap,
            "target_basket": target_clean,
            "last_actions": actions or prev.get("last_actions") or [],
        }
        if not args.dry:
            save_state(out)

        print(f"IBKR Paper {acct} | NAV={out['net_liquidation']:,.2f} {out['base_currency']} (~${out['net_liquidation_usd']:,.0f} USD) | Pos={len(out['positions'])} | OpenOrders={len(out['open_orders'])}")
        for a in actions:
            print(" ", a)
    except Exception as e:
        out = dict(prev)
        out["connected"] = False
        out["updated_at"] = utc_now()
        out["last_error"] = str(e)[:200]
        if not args.dry:
            save_state(out)
        print("ERROR:", e)
        raise
    finally:
        if ib and ib.isConnected():
            ib.disconnect()


if __name__ == "__main__":
    main()
