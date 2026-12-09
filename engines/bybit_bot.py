#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bybit_bot.py — Bybit Futures Copy-Trading Paper Engine (compatible with CEX 6-seat MOM pool)."""
import argparse
import fcntl
import json
import hl_notify
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

BASE_DIR = "/home/opc/okx-paper-copy"
CONTAINER = os.environ.get("BP_CONTAINER", "muse-chromium")
LOCK_FILE = "/tmp/bybit_cdp.lock"

LEADER_CODE = os.environ.get("LEADER_CODE", "").strip()  # e.g. BY_285054800
LEADER_UID = LEADER_CODE[3:] if LEADER_CODE.startswith("BY_") else LEADER_CODE
LEADER_MARK = os.environ.get("BYBIT_LEADER_MARK", "").strip()
LEADER_NAME = os.environ.get("LEADER_NAME", LEADER_CODE).strip()
INITIAL_CAPITAL = float(os.environ.get("INITIAL_CAPITAL", "1000.0"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "45"))

TAKER_FEE_RATE = 0.00055   # Bybit USDT perp taker 0.055%
SLIPPAGE_RATE = 0.0005     # 5 bps simulated slippage
MAX_GROSS_EXPOSURE = float(os.environ.get("MAX_GROSS_EXPOSURE", "3.0"))
MAX_LEVER = float(os.environ.get("MAX_LEVER", "3.0"))
STOP_LOSS_RATIO = float(os.environ.get("STOP_LOSS_RATIO", "0.20"))
STOP_LOSS_PRICE_PCT = float(os.environ.get("STOP_LOSS_PRICE_PCT", "0.05"))  # adverse price-move stop (primary since 2026-12-10); margin-ratio stop is the fallback
LIQ_LOSS_RATIO = float(os.environ.get("LIQ_LOSS_RATIO", "0.90"))
MAX_ENTRY_DRIFT = 0.05     # Ignore pre-existing positions drifted >5% on first poll

# === Funding fee model (added 2026-12-10) ===
# Settles REAL historical funding rates at each 8h boundary (00/08/16 UTC).
# Booked as a realized cash flow at settlement time (how exchanges book it):
# cash_balance and total_realized_pnl move immediately, the cumulative amount
# is kept in pos["funding_paid"], and a FUNDING record goes to the trades log.
# If a historical rate cannot be fetched, last_funding_ts is NOT advanced and
# a throttled warning is logged -- funding is never estimated.
FUNDING_INTERVAL_MS = 8 * 3600 * 1000
_FUNDING_WARN_AT = {}


def _funding_warn(msg):
    _now = int(time.time() * 1000)
    if _now - _FUNDING_WARN_AT.get(msg, 0) >= 600000:
        _FUNDING_WARN_AT[msg] = _now
        print("[%s] funding warn: %s" % (now_iso(), msg), flush=True)


def _funding_rates(symbol, start_ms, end_ms):
    """Return {funding_ts_ms: rate} from Bybit v5 funding-history, or None."""
    try:
        url = ("https://api.bybit.com/v5/market/funding-history?category=linear&symbol=%s&startTime=%d&endTime=%d&limit=200"
               % (symbol, int(start_ms), int(end_ms)))
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read().decode("utf-8"))
        if d.get("retCode") != 0:
            return None
        out = {}
        for x in (d.get("result") or {}).get("list") or []:
            try:
                out[int(x["fundingRateTimestamp"])] = float(x["fundingRate"])
            except Exception:
                continue
        return out if out else None
    except Exception:
        return None


def _settle_funding(state):
    now_ms = int(time.time() * 1000)
    cache = {}
    for _k, _pos in list(state.get("open_positions", {}).items()):
        if _pos.get("hidden"):
            continue
        if "last_funding_ts" not in _pos:
            _pos["last_funding_ts"] = now_ms
            _pos.setdefault("funding_paid", 0.0)
            continue
        _last = int(_pos.get("last_funding_ts") or now_ms)
        _b = (_last // FUNDING_INTERVAL_MS + 1) * FUNDING_INTERVAL_MS
        if _b > now_ms:
            continue
        _sym = _pos.get("symbol") or _k.rsplit("_", 1)[0]
        if not _sym:
            continue
        if _sym not in cache:
            cache[_sym] = _funding_rates(_sym, _last, now_ms)
        _rates = cache[_sym]
        if not _rates:
            _funding_warn("no funding rates for %s; settlement deferred" % _sym)
            continue
        _norm = {}
        for _ts, _r in _rates.items():
            _bb = (int(_ts) // FUNDING_INTERVAL_MS) * FUNDING_INTERVAL_MS
            _norm[_bb if int(_ts) - _bb <= 300000 else int(_ts)] = _r
        while _b <= now_ms:
            _rate = _norm.get(_b)
            if _rate is None:
                _funding_warn("missing funding rate %s @ %d; settlement deferred" % (_sym, _b))
                break
            _notional = float(_pos.get("notional") or 0.0)
            _cost = _notional * _rate if _pos.get("side") == "long" else -_notional * _rate
            _pos["funding_paid"] = round(float(_pos.get("funding_paid") or 0.0) + _cost, 6)
            _pos["last_funding_ts"] = _b
            state["cash_balance"] = round(float(state["cash_balance"]) - _cost, 4)
            state["total_realized_pnl"] = round(float(state.get("total_realized_pnl") or 0.0) - _cost, 4)
            state["total_funding"] = round(float(state.get("total_funding") or 0.0) + _cost, 6)
            append_trade({
                "event": "FUNDING", "ts": now_iso(), "sub_id": _k,
                "inst_id": _pos.get("inst_id"), "side": _pos.get("side"),
                "rate": _rate, "amount": round(_cost, 6),
                "notional": round(_notional, 4), "funding_ts": _b,
            })
            print("[%s] FUNDING %s %s rate=%.6f cost=%+.4fU" % (
                now_iso(), _pos.get("inst_id"), _pos.get("side"), _rate, _cost), flush=True)
            _b += FUNDING_INTERVAL_MS


STATE_FILE = os.path.join(BASE_DIR, f"state_{LEADER_CODE}.json")
TRADES_FILE = os.path.join(BASE_DIR, f"trades_{LEADER_CODE}.jsonl")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"

CDP_POS_SCRIPT = r"""
import base64, json, os, socket, struct, subprocess, sys, time
PORT = int(os.environ.get("CDP_PORT", "9222"))
MARK = sys.argv[1]
TARGET_URL = "https://www.bybit.com/zh-MY/copyTrade/"

def http_req(path, method="GET"):
    p = subprocess.run(["curl", "-s", "-X", method, "--max-time", "15", "http://127.0.0.1:%d%s" % (PORT, path)],
                       capture_output=True, text=True, timeout=25)
    return p.stdout

def ws_connect(wsurl):
    hp, path = wsurl[5:].split("/", 1)
    h, port = hp.split(":")
    s = socket.create_connection((h, int(port)), timeout=30)
    k = base64.b64encode(os.urandom(16)).decode()
    s.sendall(("GET /%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, hp, k)).encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        c = s.recv(4096)
        if not c: raise SystemExit("ws closed")
        buf += c
    return s

def ws_send(s, payload):
    d = payload.encode(); m = os.urandom(4); n = len(d); h = b"\x81"
    if n < 126: h += bytes([0x80|n])
    elif n < 65536: h += bytes([0x80|126]) + struct.pack(">H", n)
    else: h += bytes([0x80|127]) + struct.pack(">Q", n)
    s.sendall(h + m + bytes(b ^ m[i%4] for i,b in enumerate(d)))

def _rd(s, n):
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c: raise EOFError
        b += c
    return b

def ws_recv(s):
    h = _rd(s, 2); ln = h[1] & 0x7F
    if ln == 126: ln = struct.unpack(">H", _rd(s, 2))[0]
    elif ln == 127: ln = struct.unpack(">Q", _rd(s, 8))[0]
    return _rd(s, ln).decode("utf-8", "ignore")

def eval_js(wsurl, expr, timeout=30):
    s = ws_connect(wsurl)
    ws_send(s, json.dumps({"id": 1, "method": "Runtime.evaluate",
                           "params": {"expression": expr, "returnByValue": True, "awaitPromise": True}}))
    t0 = time.time()
    while time.time() - t0 < timeout:
        msg = json.loads(ws_recv(s))
        if msg.get("id") == 1:
            return ((msg.get("result") or {}).get("result") or {}).get("value")
    raise SystemExit("cdp timeout")

tabs = json.loads(http_req("/json/list") or "[]")
btabs = [t for t in tabs if t.get("type") == "page" and "bybit.com" in (t.get("url") or "") and t.get("webSocketDebuggerUrl")]
if not btabs:
    tgt = json.loads(http_req("/json/new?" + TARGET_URL, method="PUT") or "{}")
    ws = tgt.get("webSocketDebuggerUrl")
    if not ws: raise SystemExit("no ws")
    for _ in range(20):
        time.sleep(2.5)
        st = eval_js(ws, "(function(){var b=document.body?document.body.innerText:'';return JSON.stringify({rs:document.readyState,len:b.length});})()")
        if isinstance(st, str):
            d = json.loads(st)
            if d.get("rs") == "complete" and d.get("len", 0) > 4000:
                break
else:
    ws = btabs[-1]["webSocketDebuggerUrl"]

js = "(async function(mk){var r=await fetch('/x-api/fapi/beehive/public/v1/common/position/list?leaderMark='+encodeURIComponent(mk),{credentials:'include'});return await r.text();})(%s)" % json.dumps(MARK)
out = eval_js(ws, js, timeout=30)
sys.stdout.write(out or "{}")
"""


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_leader_mark():
    if LEADER_MARK:
        return LEADER_MARK
    for fp in (os.path.join(BASE_DIR, "multi_scout.json"), os.path.join(BASE_DIR, "bybit_leaders_raw.json")):
        try:
            d = json.load(open(fp, "r", encoding="utf-8"))
            rows = (d.get("bybit") or {}).get("items") if "bybit" in d else d.get("rows")
            for r in (rows or []):
                if str(r.get("uid") or "") == LEADER_UID and r.get("mark"):
                    return str(r["mark"])
        except Exception:
            pass
    return ""


OBSERVATION_DAYS = 7
OBSERVATION_MULT = 0.5


def _obs_until_iso():
    return datetime.fromtimestamp(time.time() + OBSERVATION_DAYS * 86400, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _observation_factor(state):
    # Books created after 2026-12-10 run their first OBSERVATION_DAYS at
    # OBSERVATION_MULT sizing, then automatically return to full size.
    # Pre-existing states carry no observation_until: never throttled
    # retroactively. The deadline lives in state, so it is visible on the panel.
    ou = state.get("observation_until")
    if ou and now_iso() < ou:
        return OBSERVATION_MULT
    return 1.0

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
        "observation_until": _obs_until_iso(),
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


def fetch_market_prices():
    """Fetch USDT perpetual mark/last prices from OKX SWAP + Bitget (914) + Gate (1038) for full coin coverage."""
    prices = {}
    # 1) OKX SWAP (major pairs, fast)
    try:
        req = urllib.request.Request("https://www.okx.com/api/v5/market/tickers?instType=SWAP", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8) as r:
            for it in (json.loads(r.read().decode("utf-8")).get("data") or []):
                inst = str(it.get("instId") or "")
                px = float(it.get("last") or 0.0)
                if inst.endswith("-USDT-SWAP") and px > 0:
                    prices[inst.replace("-USDT-SWAP", "USDT")] = px
    except Exception:
        pass
    # 2) Bitget USDT-FUTURES (914 pairs, markPrice)
    try:
        req = urllib.request.Request("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8) as r:
            for it in (json.loads(r.read().decode("utf-8")).get("data") or []):
                sym = str(it.get("symbol") or "").upper()
                px = float(it.get("markPrice") or it.get("lastPr") or 0.0)
                if sym and px > 0:
                    prices.setdefault(sym, px)
    except Exception:
        pass
    # 3) Gate USDT futures (1038 pairs, mark_price)
    try:
        req = urllib.request.Request("https://api.gateio.ws/api/v4/futures/usdt/tickers", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8) as r:
            for it in (json.loads(r.read().decode("utf-8")) or []):
                sym = str(it.get("contract") or "").replace("_", "").upper()
                px = float(it.get("mark_price") or it.get("last") or 0.0)
                if sym and px > 0:
                    prices.setdefault(sym, px)
    except Exception:
        pass
    return prices


def fetch_bybit_positions(mark):
    if not mark:
        raise RuntimeError("missing BYBIT_LEADER_MARK for " + LEADER_CODE)
    with open(LOCK_FILE, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        p = subprocess.run(
            ["sudo", "-n", "docker", "exec", "-i", CONTAINER, "python3", "-", mark],
            input=CDP_POS_SCRIPT,
            capture_output=True,
            text=True,
            timeout=90,
        )
    if p.returncode != 0 or not (p.stdout or "").strip():
        raise RuntimeError("cdp pos fetch rc=%s err=%s" % (p.returncode, (p.stderr or "")[-200:]))
    j = json.loads(p.stdout)
    if j.get("retCode") != 0:
        raise RuntimeError("bybit retCode=%s msg=%s" % (j.get("retCode"), j.get("retMsg")))
    res = j.get("result") or {}
    if res.get("openTradeInfoProtection") not in (0, None):
        raise RuntimeError("leader enabled openTradeInfoProtection=%s" % res.get("openTradeInfoProtection"))
    return res.get("data") or []


def _by_mgn_mode(p):
    # Bybit beehive payloads mirror v5 field names on some versions; probe the
    # known candidates. Unknown -> None (position keeps isolated-style stops).
    tm = p.get("tradeMode")
    if tm is not None:
        try:
            return "isolated" if int(tm) == 1 else "cross"
        except Exception:
            pass
    if p.get("marginMode"):
        return str(p.get("marginMode")).lower()
    if p.get("isIsolated") is not None:
        return "isolated" if p.get("isIsolated") else "cross"
    return None


def parse_leader_map(raw_pos, prices):
    leader_map = {}
    for p in raw_pos:
        sym = str(p.get("symbol") or "").upper()
        qty = abs(float(p.get("sizeX") or 0.0)) / 1e8
        if not sym or qty <= 0:
            continue
        side = "long" if str(p.get("side") or "").lower() == "buy" else "short"
        entry = float(p.get("entryPrice") or p.get("positionEntryPrice") or 0.0)
        mark_px = float(prices.get(sym) or entry or 0.0)
        raw_lev = max(1.0, float(p.get("leverageE2") or 100.0) / 100.0)
        lever = min(raw_lev, MAX_LEVER)
        pos_margin = max(
            float(p.get("positionBalanceE8") or 0.0) / 1e8,
            float(p.get("minPositionCostE8") or 0.0) / 1e8,
            (qty * mark_px / raw_lev) if (mark_px > 0 and raw_lev > 0) else 0.0,
        )
        key = f"{sym}_{side}"
        leader_map[key] = {
            "key": key,
            "symbol": sym,
            "side": side,
            "qty": qty,
            "entry": entry,
            "mark": mark_px,
            "raw_lever": raw_lev,
            "lever": lever,
            "pos_margin": pos_margin,
            "mgn_mode": _by_mgn_mode(p),
            "notional": qty * mark_px,
        }
    return leader_map


def calc_upl(side, entry, cur_px, notional):
    if entry <= 0 or cur_px <= 0:
        return 0.0
    if side == "long":
        return notional * (cur_px - entry) / entry
    return notional * (entry - cur_px) / entry


def step(state, mark):
    prices = fetch_market_prices()
    open_map = state["open_positions"]
    leader_ok = True
    leader_err = None
    leader_map = {}
    try:
        raw_pos = fetch_bybit_positions(mark)
        leader_map = parse_leader_map(raw_pos, prices)
    except Exception as e:
        leader_ok = False
        leader_err = str(e)[:180]

    ignored = set(state.get("ignored_baseline") or [])
    if leader_ok:
        if not state.get("baseline_initialized"):
            for k in leader_map.keys():
                ignored.add(k)
            state["baseline_initialized"] = True
        ignored = {k for k in ignored if k in leader_map}
        state["ignored_baseline"] = sorted(ignored)

    # 0. Funding settlement (real historical rates only; never estimated)
    _settle_funding(state)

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
        _ep = float(pos["entry_px"] or 0)
        _adv = 0.0
        if _ep > 0 and cur_px > 0:
            _adv = (_ep - cur_px) / _ep if pos["side"] == "long" else (cur_px - _ep) / _ep
        if STOP_LOSS_PRICE_PCT > 0 and _adv >= STOP_LOSS_PRICE_PCT:
            close_reason = "price_stop"
        elif pos.get("leader_mgn_mode") != "cross" and -upl >= margin * LIQ_LOSS_RATIO:
            close_reason = "liq_stop"
        elif pos.get("leader_mgn_mode") != "cross" and -upl >= margin * STOP_LOSS_RATIO:
            close_reason = "stop_loss_20pct"
        elif leader_ok and lp is None:
            close_reason = "leader_close"

        if close_reason:
            exit_px = cur_px * (1 - SLIPPAGE_RATE) if pos["side"] == "long" else cur_px * (1 + SLIPPAGE_RATE)
            gross = calc_upl(pos["side"], float(pos["entry_px"]), exit_px, float(pos["notional"]))
            close_fee = float(pos["notional"]) * TAKER_FEE_RATE
            open_fee = float(pos.get("open_fee") or 0.0)
            returned = max(0.0, margin + gross - close_fee)
            # Accounting identity: delta_cash == returned - margin - open_fee == net_pnl (even on gap liquidation)
            net = returned - margin - open_fee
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
            if close_reason in ("stop_loss_20pct", "liq_stop", "price_stop") and lp is not None:
                ignored.add(k)
                state["ignored_baseline"] = sorted(ignored)
            print(f"[{now_iso()}] CLOSE {pos['inst_id']} {pos['side']} net={net:+.2f}U ({close_reason})", flush=True)
            hl_notify.send_trade_alert(
                "BY模拟", LEADER_NAME, "CLOSE", pos["inst_id"], pos["side"],
                [
                    f"**开仓价 → 平仓价**：`{float(pos.get('entry_px') or 0):.4f}` → `{float(exit_px):.4f}`",
                    f"**净盈亏**：`{net:+.2f} U`（原因：`{close_reason}`）",
                    f"**最新现金**：`{float(state.get('cash_balance') or 0):.2f} U`",
                ],
                color=("green" if net >= 0 else "red"),
                base_dir=BASE_DIR,
            )

    if not leader_ok:
        eq = float(state["cash_balance"]) + sum(
            max(0.0, float(p["margin"]) + float(p.get("last_upl") or 0.0)) for p in open_map.values()
        )
        state["last_equity"] = round(eq, 4)
        state["peak_equity"] = round(max(float(state.get("peak_equity") or eq), eq), 4)
        dd = ((state["peak_equity"] - eq) / state["peak_equity"] * 100.0) if state["peak_equity"] > 0 else 0.0
        state["max_drawdown_pct"] = round(max(float(state.get("max_drawdown_pct") or 0.0), dd), 2)
        state["last_poll_at"] = now_iso()
        state["last_error"] = leader_err
        try:
            import cex_circuit_breaker as _ccb
            _ccb.check_and_enforce(
                state,
                exchange_tag="BY模拟",
                leader_code=LEADER_CODE,
                leader_name=state.get("leader_name") or LEADER_NAME,
                fee_rate=TAKER_FEE_RATE,
                slip_rate=SLIPPAGE_RATE,
                append_trade_fn=append_trade,
                base_dir=BASE_DIR,
            )
        except Exception as _cbe:
            print(f"[{now_iso()}] circuit_breaker err: {_cbe}", flush=True)
        save_state(state)
        print(f"[{now_iso()}] leader fetch err (own risk still ran): {leader_err}", flush=True)
        return

    # 2. Open new positions (normalized weight * _mom_size_mult, strictly capped)
    total_leader_m = sum(lp["pos_margin"] for lp in leader_map.values() if lp["pos_margin"] > 0)
    n_pos = max(len(leader_map), 1)
    for k, lp in ([] if state.get('halted') else leader_map.items()):
        if k in open_map or k in ignored:
            continue
        cur_px = lp["mark"]
        if cur_px <= 0:
            continue
        cur_eq = float(state["cash_balance"]) + sum(
            float(p["margin"]) + float(p.get("last_upl") or 0.0) for p in open_map.values()
        )
        # Allocate target 15% total budget (3% max total SL risk at 20% SL) weighted by margin share, max 8% single base
        if total_leader_m > 0 and lp["pos_margin"] > 0:
            w = lp["pos_margin"] / total_leader_m
            base_margin = min(cur_eq * 0.15 * w, cur_eq * 0.08)
        else:
            base_margin = cur_eq * min(0.08, 0.15 / n_pos)
        mom_m = _mom_size_mult(LEADER_CODE)
        my_margin = base_margin * mom_m * _observation_factor(state)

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
            "leader_mgn_mode": lp.get("mgn_mode"),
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
            "BY模拟", LEADER_NAME, "OPEN", inst_fmt, lp["side"],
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
    try:
        import cex_circuit_breaker as _ccb
        _ccb.check_and_enforce(
            state,
            exchange_tag="BY模拟",
            leader_code=LEADER_CODE,
            leader_name=state.get("leader_name") or LEADER_NAME,
            fee_rate=TAKER_FEE_RATE,
            slip_rate=SLIPPAGE_RATE,
            append_trade_fn=append_trade,
            base_dir=BASE_DIR,
        )
    except Exception as _cbe:
        print(f"[{now_iso()}] circuit_breaker err: {_cbe}", flush=True)
    if not open_map:
        try:
            import okx_pool_engine as _ope
            _ope.apply_pending_skim(LEADER_CODE, state)
        except Exception:
            pass
    save_state(state)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-probe", default="", help="Probe a Bybit leaderMark once and print parsed positions")
    args = ap.parse_args()
    if args.dry_probe:
        prices = fetch_market_prices()
        raw = fetch_bybit_positions(args.dry_probe)
        lmap = parse_leader_map(raw, prices)
        print(json.dumps({"prices_loaded": len(prices), "positions": list(lmap.values())}, ensure_ascii=False, indent=2))
        return 0

    if not LEADER_CODE:
        print("LEADER_CODE env required", file=sys.stderr)
        return 2
    mark = resolve_leader_mark()
    if not mark:
        print("Cannot resolve BYBIT_LEADER_MARK for " + LEADER_CODE, file=sys.stderr)
        return 3
    state = load_state()
    print(f"[{now_iso()}] bybit_bot start {LEADER_CODE} ({LEADER_NAME}) init={state['initial_capital']}U poll={POLL_SECONDS}s", flush=True)
    while True:
        try:
            step(state, mark)
        except Exception as e:
            state["last_error"] = str(e)[:180]
            state["last_poll_at"] = now_iso()
            save_state(state)
            print(f"[{now_iso()}] ERR: {e}", flush=True)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
