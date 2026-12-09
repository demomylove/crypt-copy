#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""binance_bot.py — Binance Futures Copy-Trading Paper Engine (compatible with CEX 6-seat MOM pool)."""
import json
import hl_notify
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

BASE_DIR = "/home/opc/okx-paper-copy"
LEADER_CODE = os.environ.get("LEADER_CODE", "").strip()  # e.g. BN_5221328836951983617
PORTFOLIO_ID = LEADER_CODE[3:] if LEADER_CODE.startswith("BN_") else LEADER_CODE
LEADER_NAME = os.environ.get("LEADER_NAME", LEADER_CODE).strip()
INITIAL_CAPITAL = float(os.environ.get("INITIAL_CAPITAL", "1000.0"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "30"))
MAX_GROSS_EXPOSURE = float(os.environ.get("MAX_GROSS_EXPOSURE", "3.0"))
MAX_LEVER = float(os.environ.get("MAX_LEVER", "5.0"))
TAKER_FEE_RATE = 0.0005
SLIPPAGE_RATE = 0.0005
STOP_LOSS_PCT = -0.20  # -20% on position margin
STOP_LOSS_PRICE_PCT = float(os.environ.get("STOP_LOSS_PRICE_PCT", "0.05"))  # adverse price-move stop (primary since 2026-12-10); margin stop is the fallback
MAX_ENTRY_DRIFT = 0.05  # skip legacy positions already drifted >5% on first sight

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


_VISION_CACHE = {}


def _vision_month(symbol, yy, mm):
    key = (symbol, yy, mm)
    ent = _VISION_CACHE.get(key)
    now_ms = int(time.time() * 1000)
    if ent is not None and (ent[0] is not None or now_ms - ent[1] < 3600000):
        return ent[0]
    rows = None
    try:
        import io as _io
        import zipfile as _zf
        fn = "%s-fundingRate-%04d-%02d" % (symbol, yy, mm)
        u = "https://data.binance.vision/data/futures/um/monthly/fundingRate/%s/%s.zip" % (symbol, fn)
        req = urllib.request.Request(u, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            blob = r.read()
        z = _zf.ZipFile(_io.BytesIO(blob))
        text = z.read(z.namelist()[0]).decode("utf-8", "replace")
        rows = {}
        for line in text.strip().splitlines()[1:]:
            parts = line.split(",")
            if len(parts) >= 3:
                try:
                    rows[int(parts[0])] = float(parts[2])
                except Exception:
                    continue
        if not rows:
            rows = None
    except Exception:
        rows = None
    _VISION_CACHE[key] = (rows, now_ms)
    return rows


def _funding_rates(symbol, start_ms, end_ms):
    """Return {funding_ts_ms: rate} from Binance official sources, or None."""
    try:
        url = ("https://fapi.binance.com/fapi/v1/fundingRate?symbol=%s&startTime=%d&endTime=%d&limit=1000"
               % (symbol, int(start_ms), int(end_ms)))
        arr = _http_json(url, timeout=10)
        if isinstance(arr, list) and arr:
            out = {}
            for x in arr:
                try:
                    out[int(x["fundingTime"])] = float(x["fundingRate"])
                except Exception:
                    continue
            if out:
                return out
    except Exception:
        pass
    try:
        out = {}
        t0 = datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc)
        t1 = datetime.fromtimestamp(end_ms / 1000.0, tz=timezone.utc)
        y, m = t0.year, t0.month
        while (y, m) <= (t1.year, t1.month):
            rows = _vision_month(symbol, y, m)
            if rows:
                out.update(rows)
            m += 1
            if m > 12:
                m = 1
                y += 1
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
        _sym = _k.rsplit("_", 1)[0]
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
                "ts": now_iso(), "action": "FUNDING", "sub_id": _k,
                "inst_id": _pos.get("inst_id"), "side": _pos.get("side"),
                "rate": _rate, "amount": round(_cost, 6),
                "notional": round(_notional, 4), "funding_ts": _b,
            })
            print("[%s] FUNDING %s %s rate=%.6f cost=%+.4fU" % (
                now_iso(), _pos.get("inst_id"), _pos.get("side"), _rate, _cost), flush=True)
            _b += FUNDING_INTERVAL_MS


STATE_FILE = os.path.join(BASE_DIR, f"state_{LEADER_CODE}.json")
TRADES_FILE = os.path.join(BASE_DIR, f"trades_{LEADER_CODE}.jsonl")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                s = json.load(f)
            if isinstance(s, dict) and "open_positions" in s:
                s.setdefault("ignored_baseline", [])
                return s
        except Exception:
            pass
    return {
        "source": "binance",
        "leader_code": LEADER_CODE,
        "leader_name": LEADER_NAME,
        "started_at": now_iso(),
        "observation_until": _obs_until_iso(),
        "initial_capital": INITIAL_CAPITAL,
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


def _http_json(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_leader():
    pos_url = f"https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-data/positions?portfolioId={PORTFOLIO_ID}"
    det_url = f"https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/detail?portfolioId={PORTFOLIO_ID}"
    pj = _http_json(pos_url)
    if not isinstance(pj, dict) or pj.get("code") != "000000" or pj.get("success") is False or not isinstance(pj.get("data"), list):
        raise RuntimeError(f"binance positions api error: code={pj.get('code') if isinstance(pj, dict) else None} msg={pj.get('message') if isinstance(pj, dict) else pj}")
    dj = _http_json(det_url)
    if not isinstance(dj, dict) or dj.get("code") != "000000" or dj.get("success") is False or not isinstance(dj.get("data"), dict):
        raise RuntimeError(f"binance detail api error: code={dj.get('code') if isinstance(dj, dict) else None}")
    dd = dj.get("data") or {}
    margin_bal = float(dd.get("marginBalance") or dd.get("aumAmount") or 0.0)
    raw_pos = []
    for p in pj["data"]:
        amt = float(p.get("positionAmount") or 0.0)
        if abs(amt) <= 0:
            continue
        raw_pos.append(p)
    return margin_bal, raw_pos


def calc_upl(side, entry, cur_px, notional):
    if entry <= 0 or cur_px <= 0:
        return 0.0
    if side == "long":
        return notional * (cur_px - entry) / entry
    return notional * (entry - cur_px) / entry


def step(state):
    margin_bal, raw_pos = fetch_leader()
    open_map = state["open_positions"]
    ignored = set(state.get("ignored_baseline") or [])

    leader_map = {}
    for p in raw_pos:
        sym = str(p.get("symbol") or "")
        amt = float(p.get("positionAmount") or 0.0)
        pside = str(p.get("positionSide") or "").upper()
        if pside == "LONG":
            side = "long"
        elif pside == "SHORT":
            side = "short"
        else:
            side = "long" if amt > 0 else "short"
        key = f"{sym}_{side}"
        leader_map[key] = {
            "key": key,
            "symbol": sym,
            "side": side,
            "entry": float(p.get("entryPrice") or 0.0),
            "mark": float(p.get("markPrice") or 0.0),
            "notional": abs(float(p.get("notionalValue") or 0.0)),
            "raw_lever": max(1.0, float(p.get("leverage") or 1.0)),
            "mgn_mode": "isolated" if p.get("isolated") else "cross",
            "lever": min(max(1.0, float(p.get("leverage") or 1.0)), MAX_LEVER),
        }

    # On very first poll of a brand-new book, ignore ALL pre-existing legacy positions (align with HL/Bybit)
    if not state.get("baseline_initialized"):
        for k in leader_map.keys():
            ignored.add(k)
        state["baseline_initialized"] = True

    # Drop ignored keys once leader closes them
    ignored = {k for k in ignored if k in leader_map}
    state["ignored_baseline"] = sorted(ignored)
    if margin_bal > 0:
        state["leader_own_capital"] = round(margin_bal, 2)
        _lmu = sum(lp["notional"] / max(lp["raw_lever"], 1.0) for lp in leader_map.values())
        state["leader_margin_ratio"] = round(_lmu / margin_bal, 4)

    # 0. Funding settlement (real historical rates only; never estimated)
    _settle_funding(state)

    # 1. Update open positions & check stop-loss / leader close
    for k in list(open_map.keys()):
        pos = open_map[k]
        lp = leader_map.get(k)
        cur_px = lp["mark"] if (lp and lp["mark"] > 0) else float(pos.get("last_px") or pos["entry_px"])
        pos["last_px"] = cur_px
        upl = calc_upl(pos["side"], float(pos["entry_px"]), cur_px, float(pos["notional"]))
        pos["last_upl"] = round(upl, 4)

        close_reason = None
        _ep = float(pos["entry_px"] or 0)
        _adv = 0.0
        if _ep > 0 and cur_px > 0:
            _adv = (_ep - cur_px) / _ep if pos["side"] == "long" else (cur_px - _ep) / _ep
        if k not in leader_map:
            close_reason = "leader_close"
        elif STOP_LOSS_PRICE_PCT > 0 and _adv >= STOP_LOSS_PRICE_PCT:
            close_reason = "price_stop"
        elif float(pos["margin"]) > 0 and pos.get("leader_mgn_mode") != "cross" and (upl / float(pos["margin"])) <= STOP_LOSS_PCT:
            close_reason = "stop_loss"

        if close_reason:
            close_px = cur_px * (1 - SLIPPAGE_RATE) if pos["side"] == "long" else cur_px * (1 + SLIPPAGE_RATE)
            gross = calc_upl(pos["side"], float(pos["entry_px"]), close_px, float(pos["notional"]))
            close_fee = float(pos["notional"]) * TAKER_FEE_RATE
            net = gross - close_fee - float(pos.get("open_fee") or 0.0)
            state["cash_balance"] += float(pos["margin"]) + gross - close_fee
            state["total_realized_pnl"] += net
            state["total_fees"] += close_fee
            if net >= 0:
                state["wins"] = int(state.get("wins") or 0) + 1
            else:
                state["losses"] = int(state.get("losses") or 0) + 1
            append_trade({
                "ts": now_iso(),
                "action": "CLOSE",
                "reason": close_reason,
                "inst_id": pos["inst_id"],
                "side": pos["side"],
                "lever": pos["lever"],
                "margin": pos["margin"],
                "entry_px": pos["entry_px"],
                "close_px": round(close_px, 6),
                "net_pnl": round(net, 4),
            })
            del open_map[k]
            if close_reason in ("stop_loss", "price_stop"):
                ignored.add(k)
                state["ignored_baseline"] = sorted(ignored)
            print(f"[{now_iso()}] CLOSE {pos['inst_id']} {pos['side']} net={net:+.2f}U reason={close_reason}", flush=True)
            hl_notify.send_trade_alert(
                "BN模拟", LEADER_NAME, "CLOSE", pos["inst_id"], pos["side"],
                [
                    f"**开仓价 → 平仓价**：`{float(pos.get('entry_px') or 0):.4f}` → `{float(close_px):.4f}`",
                    f"**净盈亏**：`{net:+.2f} U`（原因：`{close_reason}`）",
                    f"**最新现金**：`{float(state.get('cash_balance') or 0):.2f} U`",
                ],
                color=("green" if net >= 0 else "red"),
                base_dir=BASE_DIR,
            )

    # 2. Open new positions
    for k, lp in ([] if state.get('halted') else leader_map.items()):
        if k in open_map or k in ignored:
            continue
        cur_px = lp["mark"] or lp["entry"]
        if cur_px <= 0:
            continue
        cur_eq = float(state["cash_balance"]) + sum(float(p["margin"]) + float(p.get("last_upl") or 0.0) for p in open_map.values())
        leader_margin = lp["notional"] / max(lp.get("raw_lever") or lp["lever"], 1.0)
        ratio = (cur_eq / margin_bal) if margin_bal > 100 else 0.05
        my_margin = leader_margin * ratio if leader_margin > 0 else cur_eq * 0.05
        mom_m = _mom_size_mult(LEADER_CODE)
        my_margin *= mom_m
        my_margin *= _observation_factor(state)

        cur_notional = sum(float(p["margin"]) * float(p.get("lever") or 1.0) for p in open_map.values())
        max_notional = cur_eq * MAX_GROSS_EXPOSURE
        room = max_notional - cur_notional
        max_m_by_notional = room / lp["lever"] if lp["lever"] > 0 else 0.0
        my_margin = max(5.0, min(my_margin, float(state["cash_balance"]) * 0.40, max_m_by_notional))
        if room <= 5.0 * lp["lever"] or float(state["cash_balance"]) < my_margin + 1.0:
            continue

        entry_px = cur_px * (1 + SLIPPAGE_RATE) if lp["side"] == "long" else cur_px * (1 - SLIPPAGE_RATE)
        my_notional = my_margin * lp["lever"]
        open_fee = my_notional * TAKER_FEE_RATE
        state["cash_balance"] -= (my_margin + open_fee)
        state["total_fees"] += open_fee
        inst_fmt = lp["symbol"].replace("USDT", "-USDT-SWAP") if lp["symbol"].endswith("USDT") else lp["symbol"]
        open_map[k] = {
            "sub_id": k,
            "inst_id": inst_fmt,
            "hidden": False,
            "side": lp["side"],
            "lever": round(lp["lever"], 1),
            "margin": round(my_margin, 4),
            "notional": round(my_notional, 4),
            "entry_px": round(entry_px, 6),
            "last_px": round(cur_px, 6),
            "leader_open_px": lp["entry"],
            "leader_mgn_mode": lp["mgn_mode"],
            "open_fee": round(open_fee, 4),
            "last_upl": 0.0,
            "opened_at": now_iso(),
        }
        append_trade({
            "ts": now_iso(),
            "action": "OPEN",
            "inst_id": inst_fmt,
            "side": lp["side"],
            "lever": round(lp["lever"], 1),
            "margin": round(my_margin, 4),
            "entry_px": round(entry_px, 6),
            "leader_open_px": lp["entry"],
            "mom_mult": mom_m,
        })
        print(f"[{now_iso()}] OPEN {inst_fmt} {lp['side']} {lp['lever']}x margin={my_margin:.2f}U (mom={mom_m:.2f}x)", flush=True)
        hl_notify.send_trade_alert(
            "BN模拟", LEADER_NAME, "OPEN", inst_fmt, lp["side"],
            [
                f"**杠杆 / 保证金**：`{lp['lever']:.1f}x` · `{my_margin:.2f} U`（倍率 `{mom_m:.2f}x`）",
                f"**入场价**：`{float(entry_px):.4f}`（带单员 `{float(lp.get('entry') or 0):.4f}`）",
            ],
            base_dir=BASE_DIR,
        )

    # 3. Recompute equity & drawdown
    eq = float(state["cash_balance"]) + sum(float(p["margin"]) + float(p.get("last_upl") or 0.0) for p in open_map.values())
    peak = max(float(state.get("peak_equity") or INITIAL_CAPITAL), eq)
    dd = ((peak - eq) / peak * 100.0) if peak > 0 else 0.0
    state["last_equity"] = round(eq, 4)
    state["peak_equity"] = round(peak, 4)
    state["max_drawdown_pct"] = round(max(float(state.get("max_drawdown_pct") or 0.0), dd), 2)
    state["last_poll_at"] = now_iso()
    state["last_error"] = None
    try:
        import cex_circuit_breaker as _ccb
        _ccb.check_and_enforce(
            state,
            exchange_tag="BN模拟",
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
    if not PORTFOLIO_ID:
        print("LEADER_CODE required", flush=True)
        sys.exit(1)
    state = load_state()
    print(f"[{now_iso()}] binance_bot started: {LEADER_NAME} ({LEADER_CODE}) init={state['initial_capital']}", flush=True)
    while True:
        try:
            step(state)
        except Exception as e:
            state["last_error"] = str(e)
            print(f"[{now_iso()}] poll err: {e}", flush=True)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
