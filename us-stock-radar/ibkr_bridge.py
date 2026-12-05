#!/usr/bin/env python3
"""Safe IBKR Paper Trading API Bridge (ib_async) — strictly enforces Paper (DU*) accounts only."""
import argparse
import sys
from ib_async import IB, Stock, MarketOrder


def connect_paper(host="127.0.0.1", port=4002, client_id=19):
    ib = IB()
    ib.connect(host, port, clientId=client_id, timeout=10)
    accts = ib.managedAccounts()
    if not accts or not all(a.startswith("DU") for a in accts):
        ib.disconnect()
        raise RuntimeError(f"SAFETY ABORT: Expected Paper account (DU*), got {accts}")
    return ib, accts[0]


def main():
    ap = argparse.ArgumentParser(description="IBKR Paper API Bridge")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4002)
    ap.add_argument("--status", action="store_true", help="Print Paper account NAV, cash, and positions")
    ap.add_argument("--buy", nargs=2, metavar=("SYMBOL", "QTY"), help="Dry-run or submit Paper Market BUY")
    ap.add_argument("--confirm", action="store_true", help="Actually submit the Paper order")
    args = ap.parse_args()

    ib, acct = connect_paper(args.host, args.port)
    try:
        if args.status or not args.buy:
            print(f"Connected Paper Account: {acct}")
            vals = {v.tag: f"{v.value} {v.currency}" for v in ib.accountSummary(acct) if v.tag in ("NetLiquidation", "TotalCashValue", "BuyingPower", "UnrealizedPnL")}
            for k, v in vals.items():
                print(f"  {k}: {v}")
            pos = ib.positions(acct)
            print(f"Open Positions ({len(pos)}):")
            for p in pos:
                print(f"  {p.contract.symbol}: qty={p.position} avgCost={p.avgCost}")
        if args.buy:
            sym, qty = args.buy[0].upper(), float(args.buy[1])
            c = Stock(sym, "SMART", "USD")
            ib.qualifyContracts(c)
            if not args.confirm:
                print(f"[DRY-RUN] Would BUY {qty} {sym} (conId={c.conId}) on Paper {acct}. Pass --confirm to submit.")
            else:
                trade = ib.placeOrder(c, MarketOrder("BUY", qty))
                ib.sleep(2)
                print(f"[SUBMITTED] {sym} qty={qty} status={trade.orderStatus.status}")
    finally:
        ib.disconnect()


if __name__ == "__main__":
    main()
