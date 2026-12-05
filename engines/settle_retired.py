
#!/usr/bin/env python3
# settle_retired.py - settle all open paper positions of a retired leader at current market prices,
# using bot.py's own close accounting (adverse slippage, taker fee on notional, net = gross - close_fee - open_fee).
# Usage: python3 settle_retired.py <leader_code> [--execute]   (default: dry-run)
import json, os, re, sys, shutil, urllib.request
from datetime import datetime, timezone

BASE = "/home/opc/okx-paper-copy"
code = sys.argv[1]
execute = "--execute" in sys.argv

bot_src = open(os.path.join(BASE, "bot.py")).read()
TAKER = float(re.search(r"TAKER_FEE_RATE\s*=\s*([0-9.]+)", bot_src).group(1))
SLIP = float(re.search(r"SLIPPAGE_RATE\s*=\s*([0-9.]+)", bot_src).group(1))
print("TAKER_FEE_RATE=%s SLIPPAGE_RATE=%s" % (TAKER, SLIP))

sf = os.path.join(BASE, "state.json" if code == "B74FC756C8EE894B" else f"state_{code}.json")
tf = os.path.join(BASE, "trades.jsonl" if code == "B74FC756C8EE894B" else f"trades_{code}.jsonl")
st = json.load(open(sf))
ops = st.get("open_positions") or {}
if isinstance(ops, list): ops = {p["sub_id"]: p for p in ops}
print("leader:", st.get("leader_name"), "open:", len(ops), "cash:", st.get("cash_balance"), "realized:", st.get("total_realized_pnl"))
if not ops:
    print("NOTHING TO SETTLE"); sys.exit(0)

def last_price(inst):
    req = urllib.request.Request("https://www.okx.com/api/v5/market/ticker?instId=" + inst, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return float(json.loads(r.read())["data"][0]["last"])

prices = {}
for p in ops.values():
    inst = p.get("inst_id")
    if inst and inst not in prices:
        prices[inst] = last_price(inst)
print("prices:", prices)

now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
cash = float(st["cash_balance"]); realized = float(st["total_realized_pnl"]); fees = float(st["total_fees"])
wins = int(st.get("wins") or 0); losses = int(st.get("losses") or 0)
new_trades, new_closed, tot_net = [], [], 0.0
for sub_id, p in ops.items():
    inst = p.get("inst_id"); entry = float(p["entry_px"]); margin = float(p["margin"]); notional = float(p["notional"])
    if inst and inst in prices:
        mkt = prices[inst]
        close_px = mkt * (1 - SLIP) if p["side"] == "long" else mkt * (1 + SLIP)
    else:
        close_px = float(p["last_px"])  # hidden/no-market fallback: frozen last price
    direction = 1.0 if p["side"] == "long" else -1.0
    gross = notional * (close_px / entry - 1.0) * direction
    close_fee = notional * TAKER
    net = gross - close_fee - float(p.get("open_fee") or 0)
    cash += margin + gross - close_fee; realized += net; fees += close_fee; tot_net += net
    if net >= 0: wins += 1
    else: losses += 1
    roi = (net / margin * 100.0) if margin > 0 else 0.0
    new_trades.append({"event": "CLOSE", "subPosId": sub_id, "sub_id": sub_id, "inst_id": inst or "隐藏币种",
                       "side": p["side"], "lever": p["lever"], "margin": round(margin, 4), "notional": round(notional, 4),
                       "entry_px": entry, "close_px": round(close_px, 6), "net_pnl": round(net, 4),
                       "roi_on_margin_pct": round(roi, 2), "opened_at": p["opened_at"], "closed_at": now,
                       "settle_note": "retired settlement 2026-12-03"})
    new_closed.append({"subPosId": sub_id, "inst_id": inst or "隐藏币种", "side": p["side"], "lever": p["lever"],
                       "margin": round(margin, 4), "net_pnl": round(net, 4), "event": "CLOSE", "closed_at": now})
    print("  %-16s %-5s x%-4.0f margin=%7.2f entry=%.4f close=%.4f net=%+8.2f" % (inst, p["side"], p["lever"], margin, entry, close_px, net))
print("TOTAL net=%+.2f -> cash=%.2f realized=%.2f fees=%.2f W/L=%d/%d" % (tot_net, cash, realized, fees, wins, losses))

if not execute:
    print("DRY-RUN (no writes)"); sys.exit(0)
shutil.copy(sf, sf + ".pre-settle-20261203.bak")
if os.path.exists(tf): shutil.copy(tf, tf + ".pre-settle-20261203.bak")
with open(tf, "a") as f:
    for r in new_trades: f.write(json.dumps(r, ensure_ascii=False) + "\n")
st.setdefault("closed", []).extend(new_closed)
st["open_positions"] = {}
st["cash_balance"] = round(cash, 4); st["total_realized_pnl"] = round(realized, 4); st["total_fees"] = round(fees, 4)
st["wins"] = wins; st["losses"] = losses; st["last_equity"] = round(cash, 4)
st["settled_at"] = now; st["lifecycle_status"] = "retired_settled"
tmp = sf + ".tmp"; json.dump(st, open(tmp, "w"), ensure_ascii=False); os.replace(tmp, sf)
print("SETTLED AND WRITTEN")
