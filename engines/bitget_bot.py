#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bitget_bot.py — Bitget Futures Copy-Trading Paper Engine (direct HTTP, compatible with CEX 6-seat MOM pool)."""
import argparse
import json
import hl_notify
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

BASE_DIR = "/home/opc/okx-paper-copy"
LEADER_CODE = os.environ.get("LEADER_CODE", "").strip()  # e.g. BG_9377263927
LEADER_UID = LEADER_CODE[3:] if LEADER_CODE.startswith("BG_") else LEADER_CODE
LEADER_NAME = os.environ.get("LEADER_NAME", LEADER_CODE).strip()
INITIAL_CAPITAL = float(os.environ.get("INITIAL_CAPITAL", "1000.0"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "45"))

TAKER_FEE_RATE = 0.0006    # Bitget USDT-FUTURES taker 0.06%
SLIPPAGE_RATE = 0.0005     # 5 bps simulated slippage
MAX_GROSS_EXPOSURE = float(os.environ.get("MAX_GROSS_EXPOSURE", "3.0"))
MAX_LEVER = float(os.environ.get("MAX_LEVER", "3.0"))
STOP_LOSS_RATIO = float(os.environ.get("STOP_LOSS_RATIO", "0.20"))
LIQ_LOSS_RATIO = float(os.environ.get("LIQ_LOSS_RATIO", "0.90"))

STATE_FILE = os.path.join(BASE_DIR, f"state_{LEADER_CODE}.json")
TRADES_FILE = os.path.join(BASE_DIR, f"trades_{LEADER_CODE}.jsonl")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        st.setdefault("ignored_baseline", [])
        st.setdefault("baseline_initialized", False)
        return st
    return {
        "leader_code": LEADER_CODE,
        "leader_name": LEADER_NAME,
        "started_at": now_iso(),
        "initial_capital": INITIAL_CAPITAL,
        "original_slot_capital": INITIAL_CAPITAL,
        "cash_balance": INITIAL_CAPITAL,
        "peak_equity": INITIAL_CAPITAL,
        "max_drawdown_pct": 0.0,
        "total_realized_pnl": 0.0,
        "total_fees": 0.0,
        "wins": 0,
        "losses": 0,
        "open_positions": {},
        "ignored_baseline": [],
        "baseline_initialized": False,
        "last_poll_at": None,
        "last_equity": INITIAL_CAPITAL,
        "last_error": None,
    }


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def append_trade(rec):
    with open(TRADES_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _mom_size_mult(code):
    try:
        p = json.load(open(os.path.join(BASE_DIR, "okx_pool.json"), "r", encoding="utf-8"))
        for sl in p.get("slots") or []:
            if sl.get("leader_code") == code and sl.get("status") == "ACTIVE":
                m = float(sl.get("effective_mult") or 1.0)
                return max(0.25, min(m, 1.5))
    except Exception:
        pass
    return 1.0


def fetch_bitget_prices():
    """Fetch native Bitget USDT-FUTURES mark prices (914 pairs) with OKX SWAP fallback."""
    prices = {}
    try:
        req = urllib.request.Request(
            "https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES",
            headers={"User-Agent": UA},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            for it in (json.loads(r.read().decode("utf-8")).get("data") or []):
                sym = str(it.get("symbol") or "").upper()
                px = float(it.get("markPrice") or it.get("lastPr") or 0.0)
                if sym and px > 0:
                    prices[sym] = px
    except Exception:
        pass
    if len(prices) < 50:
        try:
            req = urllib.request.Request(
                "https://www.okx.com/api/v5/market/tickers?instType=SWAP",
                headers={"User-Agent": UA},
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                for it in (json.loads(r.read().decode("utf-8")).get("data") or []):
                    inst = str(it.get("instId") or "")
                    px = float(it.get("last") or 0.0)
                    if inst.endswith("-USDT-SWAP") and px > 0:
                        prices.setdefault(inst.replace("-USDT-SWAP", "USDT"), px)
        except Exception:
            pass
    return prices


def fetch_bitget_positions(uid):
    req = urllib.request.Request(
        "https://www.bitget.com/v1/trigger/trace/order/currentList",
        data=json.dumps({"languageType": 0, "pageNo": 1, "pageSize": 50, "traderUid": str(uid)}).encode("utf-8"),
        headers={
            "User-Agent": UA,
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json",
            "Origin": "https://www.bitget.com",
            "Referer": "https://www.bitget.com/copy-trading/futures-trader-v1/" + str(uid),
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as r:
        j = json.loads(r.read().decode("utf-8", "ignore"))
    code = str(j.get("code") or "")
    if code == "30066":
        raise RuntimeError("leader enabled open position protection (code 30066)")
    if code != "00000":
        raise RuntimeError(f"bitget currentList code={code} msg={j.get('msg')}")
    return (j.get("data") or {}).get("items") or []


def parse_leader_map(raw_items, prices):
    """Aggregate multiple Bitget sub-orders on the same (symbol, side) cleanly.
    Verified visually on Bitget UI: position == 1 is LONG, position == 2 is SHORT.
    """
    agg = {}
    for it in raw_items:
        if it.get("hideFlag"):
            continue
        sym = str(it.get("productName") or (str(it.get("leftSymbol") or "") + "USDT")).upper()
        pos_code = int(it.get("position") or 0)
        if pos_code == 1:
            side = "long"
        elif pos_code == 2:
            side = "short"
        else:
            continue
        qty = abs(float(it.get("openDealCount") or 0.0))
        entry = float(it.get("openAvgPrice") or 0.0)
        raw_lev = max(1.0, float(it.get("openLevel") or 1.0))
        margin = float(it.get("openMarginCount") or 0.0)
        if not sym or qty <= 0:
            continue
        key = f"{sym}_{side}"
        cur = agg.get(key)
        if cur is None:
            agg[key] = {
                "key": key,
                "symbol": sym,
                "side": side,
                "qty": qty,
                "entry_num": entry * qty,
                "pos_margin": margin,
                "raw_lever": raw_lev,
                "sub_orders": 1,
            }
        else:
            cur["qty"] += qty
            cur["entry_num"] += entry * qty
            cur["pos_margin"] += margin
            cur["raw_lever"] = max(cur["raw_lever"], raw_lev)
            cur["sub_orders"] += 1

    out = {}
    for key, cur in agg.items():
        qty = cur["qty"]
        entry = cur["entry_num"] / qty if qty > 0 else 0.0
        mark_px = float(prices.get(cur["symbol"]) or entry or 0.0)
        lever = min(cur["raw_lever"], MAX_LEVER)
        out[key] = {
            "key": key,
            "symbol": cur["symbol"],
            "side": cur["side"],
            "qty": round(qty, 8),
            "entry": round(entry, 8),
            "mark": round(mark_px, 8),
            "raw_lever": cur["raw_lever"],
            "lever": lever,
            "pos_margin": round(cur["pos_margin"], 4),
            "notional": round(qty * mark_px, 4),
            "sub_orders": cur["sub_orders"],
        }
    return out


def calc_upl(side, entry, cur_px, notional):
    if entry <= 0 or cur_px <= 0:
        return 0.0
    if side == "long":
        return notional * (cur_px - entry) / entry
    return notional * (entry - cur_px) / entry


def step(state):
    prices = fetch_bitget_prices()
    raw_items = fetch_bitget_positions(LEADER_UID)
    leader_map = parse_leader_map(raw_items, prices)
    open_map = state["open_positions"]
    ignored = set(state.get("ignored_baseline") or [])

    # On first poll of a brand-new book, ignore ALL pre-existing positions (align with HL/Bybit/Binance/OKX)
    if not state.get("baseline_initialized"):
        for k in leader_map.keys():
            ignored.add(k)
        state["baseline_initialized"] = True

    ignored = {k for k in ignored if k in leader_map}
    state["ignored_baseline"] = sorted(ignored)

    # 1. Update open positions, stop-loss, liq, and leader close
    for k in list(open_map.keys()):
        pos = open_map[k]
        sym = pos.get("symbol") or str(pos.get("inst_id") or "").replace("-USDT-SWAP", "USDT")
        lp = leader_map.get(k)
        cur_px = float(prices.get(sym) or (lp["mark"] if lp else 0.0) or pos.get("last_px") or pos["entry_px"])
        pos["last_px"] = cur_px
        upl = calc_upl(pos["side"], float(pos["entry_px"]), cur_px, float(pos["notional"]))
        pos["last_upl"] = round(upl, 4)

        margin = float(pos["margin"])
        close_reason = None
        if -upl >= margin * LIQ_LOSS_RATIO:
            close_reason = "liq_stop"
        elif -upl >= margin * STOP_LOSS_RATIO:
            close_reason = "stop_loss_20pct"
        elif lp is None:
            close_reason = "leader_close"

        if close_reason:
            exit_px = cur_px * (1 - SLIPPAGE_RATE) if pos["side"] == "long" else cur_px * (1 + SLIPPAGE_RATE)
            gross = calc_upl(pos["side"], float(pos["entry_px"]), exit_px, float(pos["notional"]))
            close_fee = float(pos["notional"]) * TAKER_FEE_RATE
            if close_reason == "liq_stop":
                net = -margin * LIQ_LOSS_RATIO - close_fee
            else:
                net = gross - close_fee - float(pos.get("open_fee") or 0.0)
            returned = max(0.0, margin + gross - close_fee)
            state["cash_balance"] = round(float(state["cash_balance"]) + returned, 4)
            state["total_fees"] = round(float(state["total_fees"]) + close_fee, 6)
            state["total_realized_pnl"] = round(float(state["total_realized_pnl"]) + net, 4)
            if net >= 0:
                state["wins"] = int(state.get("wins", 0)) + 1
            else:
                state["losses"] = int(state.get("losses", 0)) + 1
            append_trade({
                "event": "CLOSE",
                "sub_id": k,
                "inst_id": pos["inst_id"],
                "side": pos["side"],
                "lever": pos["lever"],
                "margin": round(margin, 4),
                "notional": round(float(pos["notional"]), 4),
                "entry_px": pos["entry_px"],
                "close_px": round(exit_px, 8),
                "net_pnl": round(net, 4),
                "roi_on_margin_pct": round((net / margin) * 100.0, 2) if margin > 0 else 0.0,
                "opened_at": pos.get("opened_at"),
                "closed_at": now_iso(),
                "reason": close_reason,
            })
            open_map.pop(k, None)
            if close_reason in ("stop_loss_20pct", "liq_stop") and lp is not None:
                ignored.add(k)
                state["ignored_baseline"] = sorted(ignored)
            print(f"[{now_iso()}] CLOSE {pos['inst_id']} {pos['side']} net={net:+.2f}U ({close_reason})", flush=True)
            hl_notify.send_trade_alert(
                "BG模拟", LEADER_NAME, "CLOSE", pos["inst_id"], pos["side"],
                [
                    f"**开仓价 → 平仓价**：`{float(pos.get('entry_px') or 0):.4f}` → `{float(exec_px):.4f}`",
                    f"**净盈亏**：`{net:+.2f} U`（原因：`{close_reason}`）",
                    f"**最新现金**：`{float(state.get('cash_balance') or 0):.2f} U`",
                ],
                color=("green" if net >= 0 else "red"),
                base_dir=BASE_DIR,
            )

    # 2. Open new positions (15% total / 8% single margin budget * _mom_size_mult, 3x max lever)
    total_leader_m = sum(lp["pos_margin"] for lp in leader_map.values() if lp["pos_margin"] > 0)
    n_pos = max(len(leader_map), 1)
    for k, lp in leader_map.items():
        if k in open_map or k in ignored:
            continue
        cur_px = lp["mark"]
        if cur_px <= 0:
            continue
        cur_eq = float(state["cash_balance"]) + sum(
            float(p["margin"]) + float(p.get("last_upl") or 0.0) for p in open_map.values()
        )
        if total_leader_m > 0 and lp["pos_margin"] > 0:
            w = lp["pos_margin"] / total_leader_m
            base_margin = min(cur_eq * 0.15 * w, cur_eq * 0.08)
        else:
            base_margin = cur_eq * min(0.08, 0.15 / n_pos)
        mom_m = _mom_size_mult(LEADER_CODE)
        my_margin = base_margin * mom_m

        cur_notional = sum(float(p["margin"]) * float(p.get("lever") or 1.0) for p in open_map.values())
        max_notional = cur_eq * MAX_GROSS_EXPOSURE
        room = max_notional - cur_notional
        max_m_by_notional = room / lp["lever"] if lp["lever"] > 0 else 0.0
        my_margin = max(10.0, min(my_margin, float(state["cash_balance"]) * 0.35, max_m_by_notional))
        if room <= 10.0 * lp["lever"] or float(state["cash_balance"]) < my_margin + 1.0:
            continue

        entry_px = cur_px * (1 + SLIPPAGE_RATE) if lp["side"] == "long" else cur_px * (1 - SLIPPAGE_RATE)
        my_notional = my_margin * lp["lever"]
        open_fee = my_notional * TAKER_FEE_RATE
        state["cash_balance"] = round(float(state["cash_balance"]) - (my_margin + open_fee), 4)
        state["total_fees"] = round(float(state["total_fees"]) + open_fee, 6)
        inst_fmt = lp["symbol"].replace("USDT", "-USDT-SWAP") if lp["symbol"].endswith("USDT") else lp["symbol"]
        open_map[k] = {
            "sub_id": k,
            "symbol": lp["symbol"],
            "inst_id": inst_fmt,
            "side": lp["side"],
            "lever": lp["lever"],
            "margin": round(my_margin, 4),
            "notional": round(my_notional, 4),
            "entry_px": round(entry_px, 8),
            "leader_open_px": lp["entry"],
            "open_fee": round(open_fee, 6),
            "last_px": round(cur_px, 8),
            "last_upl": 0.0,
            "opened_at": now_iso(),
            "hidden": False,
        }
        append_trade({
            "event": "OPEN",
            "sub_id": k,
            "inst_id": inst_fmt,
            "side": lp["side"],
            "lever": lp["lever"],
            "margin": round(my_margin, 4),
            "notional": round(my_notional, 4),
            "entry_px": round(entry_px, 8),
            "leader_open_px": lp["entry"],
            "opened_at": now_iso(),
            "mom_mult": mom_m,
        })
        print(f"[{now_iso()}] OPEN {inst_fmt} {lp['side']} {lp['lever']}x margin={my_margin:.2f}U (mult={mom_m:.2f}x)", flush=True)
        hl_notify.send_trade_alert(
            "BG模拟", LEADER_NAME, "OPEN", inst_fmt, lp["side"],
            [
                f"**杠杆 / 保证金**：`{lp['lever']:.1f}x` · `{my_margin:.2f} U`（倍率 `{mom_m:.2f}x`）",
                f"**入场价**：`{float(entry_px):.4f}`（带单员 `{float(lp.get('entry') or 0):.4f}`）",
            ],
            base_dir=BASE_DIR,
        )

    # 3. Finalize equity & drawdown
    eq = float(state["cash_balance"]) + sum(
        max(0.0, float(p["margin"]) + float(p.get("last_upl") or 0.0)) for p in open_map.values()
    )
    state["last_equity"] = round(eq, 4)
    state["peak_equity"] = round(max(float(state.get("peak_equity") or eq), eq), 4)
    dd = ((state["peak_equity"] - eq) / state["peak_equity"] * 100.0) if state["peak_equity"] > 0 else 0.0
    state["max_drawdown_pct"] = round(max(float(state.get("max_drawdown_pct") or 0.0), dd), 2)
    state["last_poll_at"] = now_iso()
    state["last_error"] = None
    save_state(state)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-probe", default="", help="Probe a Bitget traderUid once and print parsed positions")
    args = ap.parse_args()
    if args.dry_probe:
        prices = fetch_bitget_prices()
        raw = fetch_bitget_positions(args.dry_probe)
        lmap = parse_leader_map(raw, prices)
        print(json.dumps({"prices_loaded": len(prices), "positions": list(lmap.values())}, ensure_ascii=False, indent=2))
        return 0

    if not LEADER_CODE:
        print("LEADER_CODE env required", file=sys.stderr)
        return 2
    state = load_state()
    print(f"[{now_iso()}] bitget_bot start {LEADER_CODE} ({LEADER_NAME}) init={state['initial_capital']}U poll={POLL_SECONDS}s", flush=True)
    while True:
        try:
            step(state)
        except Exception as e:
            state["last_error"] = str(e)[:180]
            state["last_poll_at"] = now_iso()
            save_state(state)
            print(f"[{now_iso()}] ERR: {e}", flush=True)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
