#!/usr/bin/env python3
# settle_hl_retired.py - settle all open HL paper positions of a retired leader at current
# Hyperliquid mark prices, replicating hl_paper_bot.close_position accounting exactly:
# adverse slippage (cfg slippage_bps), taker fee (cfg taker_fee_rate) on close notional,
# net = gross - open_fee - close_fee; margin floored at zero like the bot.
# State is committed through hl_ledger.commit_ledger (SQLite is source of truth,
# JSON/JSONL are projections) just like the bot and hl_approval retire path.
# Usage: python3 settle_hl_retired.py <leader_code e.g. HL_291c4d59> [--execute]  (default: dry-run)
import json, os, sys, shutil, urllib.request
from datetime import datetime, timezone

BASE = "/home/opc/okx-paper-copy"
sys.path.insert(0, BASE)
code = sys.argv[1]
execute = "--execute" in sys.argv

cfg = json.load(open(os.path.join(BASE, "hl_leaders.json")))
FEE = float(cfg.get("taker_fee_rate", 0.00045))
SLIP_BPS = float(cfg.get("slippage_bps", 5.0))
print("taker_fee_rate=%s slippage_bps=%s" % (FEE, SLIP_BPS))

sf = os.path.join(BASE, f"state_{code}.json")
tf = os.path.join(BASE, f"trades_{code}.jsonl")
st = json.load(open(sf))
ops = st.get("open_positions") or {}
print("leader:", st.get("leader_name"), "open:", len(ops), "cash:", st.get("cash_balance"),
      "realized:", st.get("total_realized_pnl"), "lifecycle:", st.get("lifecycle_status"))
if not ops:
    print("NOTHING TO SETTLE"); sys.exit(0)

def mark_prices(coins):
    body = json.dumps({"type": "metaAndAssetCtxs"}).encode()
    req = urllib.request.Request("https://api.hyperliquid.xyz/info", data=body,
                                 headers={"Content-Type": "application/json", "User-Agent": "hl-settle/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        meta, ctxs = json.loads(r.read())
    out = {}
    for u, c in zip(meta["universe"], ctxs):
        if u["name"] in coins:
            out[u["name"]] = float(c["markPx"])
    return out

prices = mark_prices({p.get("hl_coin") for p in ops.values()})
print("mark prices:", prices)

def apply_slippage(px, side, is_open):
    slip = SLIP_BPS / 10000.0
    buying = (side == "long" and is_open) or (side == "short" and not is_open)
    return px * (1.0 + slip) if buying else px * (1.0 - slip)

now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
cash = float(st["cash_balance"]); realized = float(st["total_realized_pnl"]); fees = float(st["total_fees"])
wins = int(st.get("wins") or 0); losses = int(st.get("losses") or 0)
events, tot_net = [], 0.0
for sub_id, p in ops.items():
    entry = float(p["entry_px"]); margin = float(p["margin"]); notional = float(p["notional"])
    qty = float(p.get("qty") or 0.0) or (notional / entry if entry > 0 else 0.0)
    coin = p.get("hl_coin")
    if coin in prices:
        close_px = apply_slippage(prices[coin], p["side"], is_open=False)
    else:
        close_px = float(p["last_px"])  # fallback: frozen last price
    gross = qty * (close_px - entry) if p["side"] == "long" else qty * (entry - close_px)
    close_notional = qty * close_px
    close_fee = close_notional * FEE
    open_fee = float(p.get("open_fee") or 0.0)
    raw_returned = margin + gross - close_fee
    if raw_returned < 0.0:
        net = -margin - open_fee; returned = 0.0
    else:
        net = gross - open_fee - close_fee; returned = raw_returned
    cash += returned; realized += net; fees += close_fee; tot_net += net
    if net >= 0: wins += 1
    else: losses += 1
    roi = (net / margin * 100.0) if margin > 0 else 0.0
    events.append({
        "event": "CLOSE", "sub_id": sub_id, "inst_id": p["inst_id"], "side": p["side"],
        "lever": p["lever"], "qty": round(qty, 8), "margin": round(margin, 4),
        "notional": round(notional, 4), "close_notional": round(close_notional, 4),
        "entry_px": round(entry, 8), "close_px": round(close_px, 8),
        "net_pnl": round(net, 4), "roi_on_margin_pct": round(roi, 2),
        "opened_at": p["opened_at"], "closed_at": now, "reason": "retired_settlement",
        "rule_version": cfg.get("rule_version", "v2.5-revB"),
    })
    print("  %-16s %-5s x%-4.0f margin=%7.2f entry=%.6f mark->close=%.6f gross=%+8.2f fee=%.4f net=%+8.2f"
          % (p["inst_id"], p["side"], p["lever"], margin, entry, close_px, gross, close_fee, net))

eq = round(cash, 4)
peak = float(st.get("peak_equity") or 0.0)
dd = round((peak - eq) / peak * 100.0, 2) if peak > 0 else 0.0
print("TOTAL net=%+.2f -> cash/equity=%.4f realized=%.4f fees=%.4f W/L=%d/%d max_dd=%.2f%%"
      % (tot_net, eq, round(realized, 4), round(fees, 6), wins, losses, max(dd, float(st.get("max_drawdown_pct") or 0.0))))

if not execute:
    print("DRY-RUN (no writes)"); sys.exit(0)

shutil.copy(sf, sf + ".pre-settle-20261203.bak")
if os.path.exists(tf): shutil.copy(tf, tf + ".pre-settle-20261203.bak")

st["open_positions"] = {}
st["cash_balance"] = round(cash, 4)
st["total_realized_pnl"] = round(realized, 4)
st["total_fees"] = round(fees, 6)
st["wins"] = wins; st["losses"] = losses
st["last_equity"] = eq
if eq > peak: st["peak_equity"] = eq
st["max_drawdown_pct"] = max(dd, float(st.get("max_drawdown_pct") or 0.0))
st["settled_at"] = now
st["lifecycle_status"] = "retired_settled"

import hl_ledger
hl_ledger.commit_ledger(BASE, code, st, new_events=events, state_path=sf, trades_path=tf)
print("SETTLED AND WRITTEN via hl_ledger.commit_ledger")
