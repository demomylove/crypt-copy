#!/usr/bin/env python3
"""
Hyperliquid Paper Copy-Trading Engine (v2.3 - Unified Transactional Ledger)

Upgrades in v2.3:
- Unified SQLite WAL transactional commit (hl_ledger.py): state + trade events commit atomically
  in one transaction, then materialize JSON/JSONL projections for okx-sjc dashboard.
- Unified pre-trade health guard (can_increase_risk): rejects new opens/adds on stale price_ts (>30s).
- Fast independent price fetch (timeout=4s, retries=1) for allMids & metaAndAssetCtxs.
"""

import json
import os
import signal
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import hl_ledger
import hl_approval
import trade_stats
import hl_notify
import hl_risk

BASE_DIR = os.environ.get("HL_PAPER_DIR", "/home/opc/okx-paper-copy")
CONFIG_PATH = os.environ.get("HL_CONFIG_PATH", os.path.join(BASE_DIR, "hl_leaders.json"))
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
CST = timezone(timedelta(hours=8))

RUNNING = True


def _handle_sig(_signum, _frame):
    global RUNNING
    RUNNING = False


signal.signal(signal.SIGTERM, _handle_sig)
signal.signal(signal.SIGINT, _handle_sig)


def utc_now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cst_now_str():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M CST")


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts} UTC] {msg}", flush=True)


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def atomic_write_json(path, data):
    hl_ledger.atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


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


def send_feishu(title, body_lines, color="red", buttons=None):
    return hl_notify.send_card(title, body_lines, color=color, buttons=buttons, base_dir=BASE_DIR)


def hl_post(payload, timeout=10, retries=3):
    body = json.dumps(payload).encode("utf-8")
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                HL_INFO_URL,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "hl-paper-copy/2.3",
                    "Connection": "close",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(2.0 if "429" in str(e) else 0.5)
    raise last_err



# === HIP-3 multi-dex support (patched 2026-12-04) ===
# clearinghouseState / allMids / metaAndAssetCtxs without a "dex" field only
# cover the main perp dex; HIP-3 builder dexes (xyz, flx, ...) must be queried
# per-dex and merged, otherwise HIP-3 positions are invisible to the bot.
_HL_DEX_CACHE = {"names": None, "ts": 0.0}


def _hl_dex_names():
    """Return active Hyperliquid dexes to query (default: main '' + 'xyz' HIP-3).
    Avoids blind-polling 10+ idle builder dexes that trigger HTTP 429 rate limits.
    """
    now = time.time()
    if _HL_DEX_CACHE["names"] is not None and now - _HL_DEX_CACHE["ts"] < 3600:
        return _HL_DEX_CACHE["names"]
    env_dexes = os.environ.get("HL_ACTIVE_DEXES", "xyz").strip()
    names = [""]
    for d in env_dexes.split(","):
        d = d.strip()
        if d and d not in names:
            names.append(d)
    _HL_DEX_CACHE["names"] = names
    _HL_DEX_CACHE["ts"] = now
    return names


def fetch_all_dex_state(addr, timeout=10):
    """clearinghouseState merged across main dex and active builder dexes.

    Records `_failed_dexes` when any builder dex call fails so callers NEVER
    misinterpret a transient 429/timeout as a leader close.
    """
    merged_positions = []
    failed_dexes = set()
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
            failed_dexes.add(dex)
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
        "_failed_dexes": failed_dexes,
    }


def _all_mids_all_dexes():
    """allMids merged across all dexes (HIP-3 keys look like 'xyz:STRC')."""
    merged = {}
    last_err = None
    for dex in _hl_dex_names():
        payload = {"type": "allMids"}
        if dex:
            payload["dex"] = dex
        try:
            raw = hl_post(payload, timeout=4, retries=1)
            for k, v in (raw or {}).items():
                merged[k] = v
        except Exception as e:
            last_err = e
            if not dex:
                raise
    if not merged and last_err is not None:
        raise last_err
    return merged


def _meta_ctxs_all_dexes():
    """metaAndAssetCtxs merged across all dexes, returned as [meta, ctxs]."""
    universe_all = []
    ctxs_all = []
    last_err = None
    for dex in _hl_dex_names():
        payload = {"type": "metaAndAssetCtxs"}
        if dex:
            payload["dex"] = dex
        try:
            raw = hl_post(payload, timeout=4, retries=1)
            if isinstance(raw, list) and len(raw) >= 2:
                universe_all.extend((raw[0] or {}).get("universe") or [])
                ctxs_all.extend(raw[1] or [])
        except Exception as e:
            last_err = e
            if not dex:
                raise
    if not universe_all and last_err is not None:
        raise last_err
    return [{"universe": universe_all}, ctxs_all]

def fetch_market_prices():
    """Fast fault-tolerant independent price fetch (timeout=4s, retries=1 per source)."""
    mid_prices = {}
    mark_prices = {}
    err_mids, err_meta = None, None

    try:
        all_mids_raw = _all_mids_all_dexes()
        for k, v in (all_mids_raw or {}).items():
            try:
                px = float(v)
                if px > 0:
                    mid_prices[k] = px
            except Exception:
                pass
    except Exception as e:
        err_mids = e
        log(f"allMids fetch failed (continuing to metaAndAssetCtxs): {e}")

    try:
        meta_ctxs = _meta_ctxs_all_dexes()
        if isinstance(meta_ctxs, list) and len(meta_ctxs) >= 2:
            universe = (meta_ctxs[0] or {}).get("universe") or []
            ctxs = meta_ctxs[1] or []
            for u, c in zip(universe, ctxs):
                name = u.get("name")
                mpx = float(c.get("markPx") or 0.0)
                mid_c = float(c.get("midPx") or 0.0)
                if name and mpx > 0:
                    mark_prices[name] = mpx
                if name and name not in mid_prices and (mid_c > 0 or mpx > 0):
                    mid_prices[name] = mid_c if mid_c > 0 else mpx
    except Exception as e:
        err_meta = e
        log(f"metaAndAssetCtxs fetch failed: {e}")

    for k, v in mid_prices.items():
        if k not in mark_prices:
            mark_prices[k] = v
    for k, v in mark_prices.items():
        if k not in mid_prices:
            mid_prices[k] = v

    if not mark_prices and not mid_prices:
        raise RuntimeError(f"Both price sources failed: allMids={err_mids}; meta={err_meta}")
    return mark_prices, mid_prices, time.time()


def coin_to_inst_id(coin):
    if ":" in coin or coin.startswith("@"):
        return coin
    return f"{coin}-USDT-SWAP"


def apply_slippage(px, side, is_open, slippage_bps):
    slip = slippage_bps / 10000.0
    buying = (side == "long" and is_open) or (side == "short" and not is_open)
    return px * (1.0 + slip) if buying else px * (1.0 - slip)


def pos_qty(p):
    q = float(p.get("qty") or 0.0)
    if q > 0:
        return q
    ep = float(p.get("entry_px") or 0.0)
    ntl = float(p.get("notional") or 0.0)
    q = (ntl / ep) if ep > 0 else 0.0
    if q > 0:
        p["qty"] = round(q, 8)
    return q


def calc_upl_qty(side, qty, entry_px, mark_px):
    if qty <= 0 or entry_px <= 0 or mark_px <= 0:
        return 0.0
    if side == "long":
        return qty * (mark_px - entry_px)
    return qty * (entry_px - mark_px)


def init_state(leader_cfg, cfg):
    init_cap = float(leader_cfg.get("initial_capital", cfg.get("default_initial_capital", 1000.0)))
    return {
        "source": "hyperliquid",
        "version": 2.4,
        "lifecycle_status": leader_cfg.get("status", "active"),
        "leader_code": leader_cfg["code"],
        "leader_name": leader_cfg["name"],
        "leader_address": leader_cfg["address"],
        "started_at": utc_now_iso(),
        "initial_capital": round(init_cap, 4),
        "original_slot_capital": round(float(leader_cfg.get("original_slot_capital") or init_cap), 4),
        "inherited_pnl": round(float(leader_cfg.get("inherited_pnl") if leader_cfg.get("inherited_pnl") is not None else (init_cap - float(leader_cfg.get("original_slot_capital") or init_cap))), 4),
        "inherited_from": leader_cfg.get("inherited_from"),
        "slot_history": list(leader_cfg.get("slot_history") or []),
        "cash_balance": round(init_cap, 4),
        "peak_equity": round(init_cap, 4),
        "max_drawdown_pct": 0.0,
        "total_realized_pnl": 0.0,
        "total_fees": 0.0,
        "wins": 0,
        "losses": 0,
        "open_positions": {},
        "ignored_baseline": {},
        "ignored_baseline_qty": {},
        "stopped_coins": {},
        "halted": False,
        "halt_reason": None,
        "baseline_initialized": False,
        "last_poll_at": None,
        "last_price_ts": None,
        "last_equity": round(init_cap, 4),
        "last_error": None,
    }


def finalize_equity(state):
    locked = sum(max(0.0, p["margin"] + p["last_upl"]) for p in state["open_positions"].values())
    eq_final = max(0.0, state["cash_balance"] + locked)
    state["last_equity"] = round(eq_final, 4)
    if eq_final > float(state.get("peak_equity") or 0.0):
        state["peak_equity"] = round(eq_final, 4)
    peak = float(state.get("peak_equity") or eq_final)
    if peak > 0:
        dd = (peak - eq_final) / peak * 100.0
        if dd > float(state.get("max_drawdown_pct") or 0.0):
            state["max_drawdown_pct"] = round(dd, 2)
    return eq_final


def can_increase_risk(state, cfg, now_ts, price_ts):
    if state.get("halted"):
        return False, "halted"
    lc = state.get("lifecycle_status", "active")
    if lc in ("draining", "retired"):
        return False, lc
    max_price_age = float(cfg.get("max_price_age_sec", 30.0))
    if price_ts is None or (now_ts - float(price_ts)) > max_price_age:
        return False, "stale_price"
    return True, "ok"


def parse_leader_positions(hl_state, mark_prices, mid_prices):
    ms = hl_state.get("marginSummary") or {}
    leader_eq = float(ms.get("accountValue") or 0.0)
    positions = {}
    total_leader_margin = 0.0
    total_leader_notional = 0.0

    for item in hl_state.get("assetPositions") or []:
        p = item.get("position") or {}
        szi = float(p.get("szi") or 0.0)
        if szi == 0.0:
            continue
        coin = str(p.get("coin") or "").strip()
        if not coin:
            continue
        side = "long" if szi > 0 else "short"
        pos_val = abs(float(p.get("positionValue") or 0.0))
        lev_obj = p.get("leverage") or {}
        lever = max(1.0, float(lev_obj.get("value") or 1.0))
        margin_used = float(p.get("marginUsed") or (pos_val / lever if lever > 0 else pos_val))
        entry_px = float(p.get("entryPx") or 0.0)
        exec_px = float(mid_prices.get(coin) or mark_prices.get(coin) or 0.0)
        if exec_px <= 0 and abs(szi) > 0 and pos_val > 0:
            exec_px = pos_val / abs(szi)
        if exec_px <= 0:
            continue

        total_leader_margin += margin_used
        total_leader_notional += pos_val
        positions[coin] = {
            "coin": coin,
            "inst_id": coin_to_inst_id(coin),
            "side": side,
            "lever": lever,
            "qty": abs(szi),
            "margin": margin_used,
            "notional": pos_val,
            "leader_open_px": entry_px,
            "mid_px": exec_px,
        }

    return leader_eq, total_leader_margin, total_leader_notional, positions


def _commit(state, events, state_path, trades_path):
    finalize_equity(state)
    state["last_poll_at"] = utc_now_iso()
    hl_ledger.commit_ledger(
        BASE_DIR, state["leader_code"], state, new_events=events, state_path=state_path, trades_path=trades_path
    )


def close_position(state, state_path, trades_path, sub_id, exec_ref_px, cfg, reason="leader_close"):
    p = state["open_positions"].pop(sub_id, None)
    if not p:
        return
    fee_rate = float(cfg.get("taker_fee_rate", 0.00045))
    slip_bps = float(cfg.get("slippage_bps", 5.0))
    qty = pos_qty(p)
    close_px = apply_slippage(exec_ref_px, p["side"], is_open=False, slippage_bps=slip_bps)
    gross_pnl = calc_upl_qty(p["side"], qty, float(p["entry_px"]), close_px)
    close_notional = qty * close_px
    close_fee = close_notional * fee_rate
    open_fee = float(p.get("open_fee") or 0.0)
    raw_returned = p["margin"] + gross_pnl - close_fee
    if raw_returned < 0.0:
        actual_net_pnl = -p["margin"] - open_fee
        returned_cash = 0.0
    else:
        actual_net_pnl = gross_pnl - open_fee - close_fee
        returned_cash = raw_returned

    state["cash_balance"] = round(state["cash_balance"] + returned_cash, 4)
    state["total_fees"] = round(state["total_fees"] + close_fee, 6)
    state["total_realized_pnl"] = round(state["total_realized_pnl"] + actual_net_pnl, 4)
    if actual_net_pnl >= 0:
        state["wins"] = int(state.get("wins", 0)) + 1
    else:
        state["losses"] = int(state.get("losses", 0)) + 1

    roi_pct = (actual_net_pnl / p["margin"] * 100.0) if p["margin"] > 0 else 0.0
    ev = {
        "event": "CLOSE",
        "sub_id": sub_id,
        "inst_id": p["inst_id"],
        "side": p["side"],
        "lever": p["lever"],
        "qty": round(qty, 8),
        "margin": round(p["margin"], 4),
        "notional": round(p["notional"], 4),
        "close_notional": round(close_notional, 4),
        "entry_px": round(float(p["entry_px"]), 8),
        "close_px": round(close_px, 8),
        "net_pnl": round(actual_net_pnl, 4),
        "roi_on_margin_pct": round(roi_pct, 2),
        "opened_at": p["opened_at"],
        "closed_at": utc_now_iso(),
        "reason": reason,
        "rule_version": cfg.get("rule_version", hl_risk.DEFAULT_RULE_VERSION),
    }
    _commit(state, [ev], state_path, trades_path)
    log(
        f"[{state['leader_code']}] CLOSE {p['inst_id']} {p['side'].upper()} qty={qty:.6f} "
        f"entry={float(p['entry_px']):.4f} close={close_px:.4f} net_pnl={actual_net_pnl:+.2f}U ({roi_pct:+.1f}%) reason={reason}"
    )
    hl_notify.send_trade_alert(
        "HL模拟", state.get("leader_name") or state["leader_code"], "CLOSE", p["inst_id"], p["side"],
        [
            f"**开仓价 → 平仓价**：`{float(p['entry_px']):.4f}` → `{close_px:.4f}`",
            f"**净盈亏**：`{actual_net_pnl:+.2f} U`（`{roi_pct:+.1f}%` · 原因：`{reason}`）",
            f"**最新净值**：`{float(state.get('last_equity') or 0):.2f} U`",
        ],
        color=("green" if actual_net_pnl >= 0 else "red"),
        base_dir=BASE_DIR,
    )


def fetch_latest_leader_add_px(addr, coin, side, lookback_sec=600):
    """
    Fetch the volume-weighted average execution price of the leader's recent same-coin
    same-side increase fills ('Open Long' / 'Open Short') within lookback_sec, so scale-in
    entry-cost checks reference the actual new trade rather than historical average entryPx.
    """
    if not addr or not coin:
        return None
    target_dir = "Open Long" if str(side).lower() == "long" else "Open Short"
    start_ms = int((time.time() - float(lookback_sec)) * 1000)
    try:
        fills = hl_post(
            {"type": "userFillsByTime", "user": addr, "startTime": start_ms},
            timeout=6,
            retries=1,
        )
    except Exception:
        return None
    tot_sz = 0.0
    tot_val = 0.0
    for f in (fills or []):
        if str(f.get("coin") or "") != str(coin):
            continue
        if str(f.get("dir") or "") != target_dir:
            continue
        px = float(f.get("px") or 0.0)
        sz = abs(float(f.get("sz") or 0.0))
        if px > 0 and sz > 0:
            tot_sz += sz
            tot_val += px * sz
    return (tot_val / tot_sz) if tot_sz > 0 else None


def open_position(state, state_path, trades_path, lp, target_margin, my_lever, cfg, price_ts=None, leader_base_qty=0.0, ref_open_px=None):
    eff_pts = price_ts if price_ts is not None else state.get("last_price_ts")
    allow, reason = can_increase_risk(state, cfg, time.time(), eff_pts)
    if not allow:
        log(f"[{state['leader_code']}] BLOCK OPEN {lp.get('coin')} ({reason})")
        return False
    fee_rate = float(cfg.get("taker_fee_rate", 0.00045))
    slip_bps = float(cfg.get("slippage_bps", 5.0))
    min_margin = float(cfg.get("min_margin_usd", 5.0))
    sl_pct = float(cfg.get("single_pos_stop_loss_pct", -20.0))

    entry_px = apply_slippage(lp["mid_px"], lp["side"], is_open=True, slippage_bps=slip_bps)
    if entry_px <= 0:
        return False
    max_chase = float(cfg.get("max_entry_chase_pct", 1.5))
    max_adverse = float(cfg.get("max_entry_adverse_pct", -3.0))
    eff_ref_px = float(ref_open_px) if (ref_open_px is not None and float(ref_open_px) > 0) else lp.get("leader_open_px")
    ref_src = "leader_wave_add_px" if (leader_base_qty and float(leader_base_qty) > 0) else "leader_entry_px"
    cost_ok, drift_pct, cost_reason = hl_risk.check_entry_cost_drift(
        lp["side"], eff_ref_px, entry_px,
        max_chase_pct=max_chase, max_adverse_pct=max_adverse,
    )
    if not cost_ok:
        if not (leader_base_qty and float(leader_base_qty) > 0):
            state.setdefault("cost_skipped_coins", {})[lp["coin"]] = lp["side"]
        hl_risk.record_cost_reject(BASE_DIR, {
            "code": state["leader_code"],
            "signal_type": "baseline_wave_open" if (leader_base_qty and float(leader_base_qty) > 0) else "new_open",
            "coin": lp["coin"],
            "side": lp["side"],
            "ref_px": float(eff_ref_px or 0.0),
            "ref_source": ref_src,
            "exec_px": round(entry_px, 8),
            "drift_pct": drift_pct,
            "reason": cost_reason,
            "rule_version": cfg.get("rule_version", hl_risk.DEFAULT_RULE_VERSION),
        })
        log(
            f"[{state['leader_code']}] BLOCK OPEN {lp['coin']} (entry_cost_guard: {cost_reason}, "
            f"leader={float(eff_ref_px or 0):.4f}, entry={entry_px:.4f})"
        )
        return False

    with hl_ledger.risk_allocation_lock(BASE_DIR):
        capped_m, cap_reason, _cap_det = hl_risk.cap_margin_by_risk(
            BASE_DIR,
            state,
            lp.get("coin"),
            lp.get("side"),
            target_margin,
            my_lever,
            cfg,
            sl_pct=sl_pct,
            open_fee_rate=fee_rate,
            close_fee_rate=fee_rate,
            open_slip_bps=slip_bps,
            close_slip_bps=slip_bps,
        )
        if capped_m < min_margin:
            if cap_reason:
                log(f"[{state['leader_code']}] BLOCK OPEN {lp.get('coin')} ({cap_reason}: req={target_margin:.2f}U -> {capped_m:.2f}U)")
            return False
        if cap_reason and capped_m < target_margin - 0.01:
            log(f"[{state['leader_code']}] SCALE OPEN {lp.get('coin')} ({cap_reason}: {target_margin:.2f}U -> {capped_m:.2f}U)")
        target_margin = capped_m

        notional = target_margin * my_lever
        open_fee = notional * fee_rate
        if state["cash_balance"] < target_margin + open_fee:
            target_margin = state["cash_balance"] / (1.0 + my_lever * fee_rate)
            if target_margin < min_margin:
                return False
            notional = target_margin * my_lever
            open_fee = notional * fee_rate

        qty = notional / entry_px
        sub_id = f"hl_{lp['coin']}_{int(time.time() * 1000)}"
        now_iso = utc_now_iso()
        pos = {
            "sub_id": sub_id,
            "hl_coin": lp["coin"],
            "inst_id": lp["inst_id"],
            "hidden": False,
            "side": lp["side"],
            "lever": round(my_lever, 2),
            "qty": round(qty, 8),
            "margin": round(target_margin, 4),
            "notional": round(notional, 4),
            "entry_px": round(entry_px, 8),
            "leader_open_px": str(round(float(eff_ref_px or lp["leader_open_px"]), 8)),
            "leader_base_qty": round(float(leader_base_qty or 0.0), 8),
            "open_fee": round(open_fee, 4),
            "last_px": round(lp["mid_px"], 8),
            "last_upl": 0.0,
            "opened_at": now_iso,
        }

        state["cash_balance"] = round(state["cash_balance"] - target_margin - open_fee, 4)
        state["total_fees"] = round(state["total_fees"] + open_fee, 6)
        state["open_positions"][sub_id] = pos

        ev = dict(pos)
        ev["event"] = "OPEN"
        ev["signal_type"] = "new_open"
        ev["entry_drift_pct"] = drift_pct
        ev["rule_version"] = cfg.get("rule_version", hl_risk.DEFAULT_RULE_VERSION)
        _commit(state, [ev], state_path, trades_path)
    log(
        f"[{state['leader_code']}] OPEN {lp['inst_id']} {lp['side'].upper()} {my_lever:.1f}x "
        f"qty={qty:.6f} margin={target_margin:.2f}U entry={entry_px:.4f} (leader={lp['leader_open_px']:.4f}, drift={drift_pct:+.2f}%)"
    )
    hl_notify.send_trade_alert(
        "HL模拟", state.get("leader_name") or state["leader_code"], "OPEN", lp["inst_id"], lp["side"],
        [
            f"**杠杆 / 保证金**：`{my_lever:.1f}x` · `{target_margin:.2f} U`",
            f"**入场价**：`{entry_px:.4f}`（带单员 `{float(lp['leader_open_px']):.4f}` · 偏离 `{drift_pct:+.2f}%`）",
        ],
        base_dir=BASE_DIR,
    )
    return True


def add_to_position(state, state_path, trades_path, sid, lp, add_margin, cfg, price_ts=None):
    eff_pts = price_ts if price_ts is not None else state.get("last_price_ts")
    allow, reason = can_increase_risk(state, cfg, time.time(), eff_pts)
    if not allow:
        log(f"[{state['leader_code']}] BLOCK ADD {lp.get('coin')} ({reason})")
        return False
    p = state["open_positions"].get(sid)
    if not p:
        return False
    fee_rate = float(cfg.get("taker_fee_rate", 0.00045))
    slip_bps = float(cfg.get("slippage_bps", 5.0))
    min_margin = float(cfg.get("min_margin_usd", 5.0))
    my_lever = float(p["lever"])
    sl_pct = float(cfg.get("single_pos_stop_loss_pct", -20.0))
    coin = lp.get("coin") or p.get("hl_coin")

    add_px = apply_slippage(lp["mid_px"], p["side"], is_open=True, slippage_bps=slip_bps)
    if add_px <= 0:
        return False

    # Prefer recent actual scale-in fill price over historical average entryPx
    recent_add_px = lp.get("recent_add_px")
    if recent_add_px is None and state.get("leader_address"):
        recent_add_px = fetch_latest_leader_add_px(state.get("leader_address"), coin, p["side"])

    if recent_add_px and float(recent_add_px) > 0:
        ref_px = float(recent_add_px)
        ref_src = "recent_fill"
        max_add_chase = float(cfg.get("max_entry_chase_pct", 1.5))
        max_add_adv = float(cfg.get("max_entry_adverse_pct", -3.0))
    else:
        ref_px = float(lp.get("leader_open_px") or 0.0)
        ref_src = "leader_avg_entry"
        max_add_chase = max(float(cfg.get("max_entry_chase_pct", 1.5)) * 2.0, 3.0)
        max_add_adv = min(float(cfg.get("max_entry_adverse_pct", -3.0)) * 2.0, -6.0)

    add_drift = 0.0
    if ref_px > 0:
        add_cost_ok, add_drift, add_cost_reason = hl_risk.check_entry_cost_drift(
            p["side"], ref_px, add_px,
            max_chase_pct=max_add_chase, max_adverse_pct=max_add_adv,
        )
        if not add_cost_ok:
            hl_risk.record_cost_reject(BASE_DIR, {
                "code": state["leader_code"],
                "signal_type": "add",
                "coin": coin,
                "side": p["side"],
                "ref_px": round(ref_px, 8),
                "ref_source": ref_src,
                "exec_px": round(add_px, 8),
                "drift_pct": add_drift,
                "reason": add_cost_reason,
                "rule_version": cfg.get("rule_version", hl_risk.DEFAULT_RULE_VERSION),
            })
            log(
                f"[{state['leader_code']}] BLOCK ADD {coin} "
                f"(entry_cost_guard[{ref_src}]: {add_cost_reason}, ref={ref_px:.4f}, add={add_px:.4f})"
            )
            return False

    with hl_ledger.risk_allocation_lock(BASE_DIR):
        capped_add, cap_reason, _cap_det = hl_risk.cap_margin_by_risk(
            BASE_DIR,
            state,
            coin,
            p["side"],
            add_margin,
            my_lever,
            cfg,
            sl_pct=sl_pct,
            open_fee_rate=fee_rate,
            close_fee_rate=fee_rate,
            open_slip_bps=slip_bps,
            close_slip_bps=slip_bps,
        )
        if capped_add < min_margin:
            if cap_reason:
                log(f"[{state['leader_code']}] BLOCK ADD {coin} ({cap_reason}: req={add_margin:.2f}U -> {capped_add:.2f}U)")
            return False
        if cap_reason and capped_add < add_margin - 0.01:
            log(f"[{state['leader_code']}] SCALE ADD {coin} ({cap_reason}: {add_margin:.2f}U -> {capped_add:.2f}U)")
        add_margin = capped_add
        add_notional = add_margin * my_lever
        add_fee = add_notional * fee_rate
        if state["cash_balance"] < add_margin + add_fee:
            add_margin = state["cash_balance"] / (1.0 + my_lever * fee_rate)
            if add_margin < min_margin:
                return False
            add_notional = add_margin * my_lever
            add_fee = add_notional * fee_rate

        old_qty = pos_qty(p)
        old_ntl = float(p["notional"])
        add_qty = add_notional / add_px
        new_qty = old_qty + add_qty
        new_ntl = old_ntl + add_notional
        new_entry = (new_ntl / new_qty) if new_qty > 0 else add_px

        p["qty"] = round(new_qty, 8)
        p["margin"] = round(float(p["margin"]) + add_margin, 4)
        p["notional"] = round(new_ntl, 4)
        p["entry_px"] = round(new_entry, 8)
        p["open_fee"] = round(float(p.get("open_fee") or 0.0) + add_fee, 4)
        p["last_px"] = round(lp["mid_px"], 8)
        p["last_upl"] = round(calc_upl_qty(p["side"], new_qty, new_entry, lp["mid_px"]), 4)

        state["cash_balance"] = round(state["cash_balance"] - add_margin - add_fee, 4)
        state["total_fees"] = round(state["total_fees"] + add_fee, 6)

        ev = {
            "event": "OPEN",
            "signal_type": "add",
            "sub_id": f"{sid}_add_{int(time.time())}",
            "inst_id": p["inst_id"],
            "hidden": False,
            "side": p["side"],
            "lever": p["lever"],
            "qty": round(add_qty, 8),
            "margin": round(add_margin, 4),
            "notional": round(add_notional, 4),
            "entry_px": round(add_px, 8),
            "leader_open_px": str(round(ref_px if ref_px > 0 else lp["mid_px"], 8)),
            "ref_source": ref_src,
            "entry_drift_pct": add_drift,
            "open_fee": round(add_fee, 4),
            "last_px": round(lp["mid_px"], 8),
            "last_upl": 0.0,
            "opened_at": utc_now_iso(),
            "reason": "leader_add",
            "rule_version": cfg.get("rule_version", hl_risk.DEFAULT_RULE_VERSION),
        }
        _commit(state, [ev], state_path, trades_path)
    log(
        f"[{state['leader_code']}] ADD {p['inst_id']} {p['side'].upper()} +{add_margin:.2f}U (+{add_qty:.6f}) "
        f"@ {add_px:.4f} (ref[{ref_src}]={ref_px:.4f}, drift={add_drift:+.2f}%) -> qty={new_qty:.6f} avg_entry={new_entry:.4f}"
    )
    return True


def run_own_risk_checks(state, state_path, trades_path, mark_prices, mid_prices, cfg, leader_eq=None):
    single_sl_pct = float(cfg.get("single_pos_stop_loss_pct", -20.0))
    for sid, p in list(state["open_positions"].items()):
        coin = p.get("hl_coin") or p.get("inst_id", "").replace("-USDT-SWAP", "")
        mark_px = float(mark_prices.get(coin) or mid_prices.get(coin) or 0.0)
        if mark_px <= 0:
            continue
        qty = pos_qty(p)
        p["last_px"] = round(mark_px, 8)
        p["last_upl"] = round(calc_upl_qty(p["side"], qty, float(p["entry_px"]), mark_px), 4)
        roi_pct = (p["last_upl"] / p["margin"] * 100.0) if p["margin"] > 0 else 0.0

        if roi_pct <= single_sl_pct:
            exec_px = float(mid_prices.get(coin) or mark_px)
            pnl_before = float(state.get("total_realized_pnl") or 0.0)
            entry_ref = float(p["entry_px"])
            margin_ref = float(p["margin"])
            lever_ref = float(p["lever"])
            side_ref = p["side"]
            state.setdefault("stopped_coins", {})[coin] = side_ref
            close_position(state, state_path, trades_path, sid, exec_px, cfg, reason=f"pos_hard_sl({roi_pct:.1f}%)")
            net_pnl = float(state.get("total_realized_pnl") or 0.0) - pnl_before
            real_roi = (net_pnl / margin_ref * 100.0) if margin_ref > 0 else roi_pct
            code_ref = state.get("leader_code")
            send_feishu(
                f"⛔ [HL 单仓硬止损] {state['leader_name']} · {coin} {side_ref.upper()} ({cst_now_str()})",
                [
                    f"入场 → 触发价：{entry_ref:.4f} → {exec_px:.4f}（保证金 {margin_ref:.2f} U，{lever_ref:.1f}x）",
                    f"本笔净盈亏：{net_pnl:+.2f} U（{real_roi:+.1f}%）｜触发线：{single_sl_pct:.0f}%",
                    f"平仓后净值：{float(state.get('last_equity') or state['cash_balance']):.2f} U（现金 {state['cash_balance']:.2f} U）",
                    "防重入锁：已锁定该币种同方向，带单员平仓/反手前不会重复跟入。",
                ],
                color="orange",
                buttons=[
                    ("⏳ 切只减仓", hl_notify.action_url("drain", code_ref), "default"),
                    ("📊 打开看板", hl_notify.action_url(), "primary"),
                ],
            )

    locked = sum(max(0.0, p["margin"] + p["last_upl"]) for p in state["open_positions"].values())
    eq_check = max(0.0, state["cash_balance"] + locked)
    init_cap = float(state.get("initial_capital") or 1000.0)
    peak_eq = max(float(state.get("peak_equity") or eq_check), eq_check)
    cur_dd_pct = ((peak_eq - eq_check) / peak_eq * 100.0) if peak_eq > 0 else 0.0

    hard_ratio = float(cfg.get("hard_stop_equity_ratio", 0.92))
    peak_dd_stop = float(cfg.get("peak_dd_stop_pct", 8.0))
    leader_min_eq = float(cfg.get("leader_min_equity", 30000.0))
    target_rule_ver = str(cfg.get("rule_version") or hl_risk.DEFAULT_RULE_VERSION)
    rule_eff_at = cfg.get("rule_effective_at")

    halt_reasons = []
    if eq_check < init_cap * hard_ratio:
        halt_reasons.append(f"净值跌破硬止损({eq_check:.2f}U < {init_cap*hard_ratio:.0f}U)")
    if cur_dd_pct >= peak_dd_stop:
        halt_reasons.append(f"峰值回撤熔断({cur_dd_pct:.1f}% >= {peak_dd_stop:.0f}%)")
    if leader_eq is not None and 0 <= leader_eq < leader_min_eq:
        halt_reasons.append(f"带单员链上权益骤降({leader_eq:,.0f}U < {leader_min_eq:,.0f}U)")

    if halt_reasons and not state.get("halted"):
        is_legacy = hl_risk.is_legacy_pre_rule_breach(state, cfg)
        reason_str = " / ".join(halt_reasons)
        if is_legacy:
            reason_str = f"[pre_rule_legacy_dd] {reason_str}"
        for sid, p in list(state["open_positions"].items()):
            coin = p.get("hl_coin") or p.get("inst_id", "").replace("-USDT-SWAP", "")
            mpx = float(mid_prices.get(coin) or mark_prices.get(coin) or p.get("last_px") or 0.0)
            close_position(state, state_path, trades_path, sid, mpx, cfg, reason="circuit_breaker")
        state["halted"] = True
        state["halt_reason"] = reason_str
        state["halted_at"] = utc_now_iso()
        state["halt_legacy_transition"] = bool(is_legacy)
        state["rule_version"] = target_rule_ver
        if rule_eff_at:
            state["rule_effective_at"] = rule_eff_at
        _commit(state, [], state_path, trades_path)
        log(f"[{state['leader_code']}] CIRCUIT BREAKER TRIGGERED: {reason_str}")
        extra_note = (
            "说明：该账户在规则切换前已存在历史回撤，此熔断属于旧净值路径触及新线（pre_rule_legacy_dd），不计入新规则验证样本。"
            if is_legacy
            else "动作：已自动平掉全部仓位并锁定停止新开仓，恢复需人工审批。"
        )
        code_ref = state.get("leader_code")
        short_nm = str(state.get("leader_name") or code_ref).replace("[HL] ", "")
        send_feishu(
            f"🚨 [HL 模拟盘盘中自动熔断] {state['leader_name']} ({cst_now_str()})",
            [
                f"原因：{reason_str}",
                f"规则版本：{target_rule_ver}｜平仓后净值：{state['cash_balance']:.2f} U（初始 {init_cap:.0f} U）",
                extra_note,
            ],
            color="red",
            buttons=[
                (f"🗑 审批退役 {short_nm}", hl_notify.action_url("retire", code_ref), "danger"),
                ("📊 打开看板与替补池", hl_notify.action_url(), "primary"),
            ],
        )
    else:
        state["rule_version"] = target_rule_ver
        if rule_eff_at:
            state["rule_effective_at"] = rule_eff_at


def update_leader(leader_cfg, cfg, mark_prices, mid_prices, price_ts=None, now_ts=None):
    code = leader_cfg["code"]
    import fcntl as _fcntl
    _lock_path = os.path.join(BASE_DIR, f".hl_lock_{code}")
    with open(_lock_path, "a+") as _lf:
        _fcntl.flock(_lf.fileno(), _fcntl.LOCK_EX)
        try:
            # A manual drain can complete while the current poll waits for this lock.
            live_cfg = read_json(CONFIG_PATH, {})
            current = next((x for x in live_cfg.get("leaders", []) if x.get("code") == code), None)
            if current and current.get("status") == "retired":
                return
            if current:
                leader_cfg = current
            elif leader_cfg.get("status") != "draining":
                return
            drained = _update_leader_locked(leader_cfg, cfg, mark_prices, mid_prices, price_ts=price_ts, now_ts=now_ts)
        finally:
            _fcntl.flock(_lf.fileno(), _fcntl.LOCK_UN)
    if drained and current:
        status, result = hl_approval.execute_action(BASE_DIR, "retire", code, remote_addr="auto_drain", push_feishu=False)
        if status != 200:
            log(f"[{code}] drain settlement deferred: {result}")
        elif result.get("action"):
            log(result["message"])
            send_feishu(f"✅ [HL 模拟盘安全清仓退役] {code} ({cst_now_str()})", [result["message"]])


def _update_leader_locked(leader_cfg, cfg, mark_prices, mid_prices, price_ts=None, now_ts=None):
    code = leader_cfg["code"]
    addr = leader_cfg["address"]
    state_path = os.path.join(BASE_DIR, f"state_{code}.json")
    trades_path = os.path.join(BASE_DIR, f"trades_{code}.jsonl")
    hist_path = os.path.join(BASE_DIR, f"history_{code}.json")

    now_ts = now_ts if now_ts is not None else time.time()
    price_ts = price_ts if price_ts is not None else now_ts

    state = hl_ledger.load_state(BASE_DIR, code, state_path, trades_path)
    is_brand_new = False
    if not state or state.get("leader_code") != code:
        state = init_state(leader_cfg, cfg)
        is_brand_new = True
    else:
        state["version"] = 2.5
        state["leader_name"] = leader_cfg["name"]
        state["leader_address"] = addr
        if leader_cfg.get("inherited_from") and not state.get("inherited_from"):
            state["inherited_from"] = leader_cfg.get("inherited_from")
        if leader_cfg.get("original_slot_capital") and not state.get("original_slot_capital"):
            state["original_slot_capital"] = round(float(leader_cfg.get("original_slot_capital")), 4)
        if leader_cfg.get("inherited_pnl") is not None and state.get("inherited_pnl") is None:
            state["inherited_pnl"] = round(float(leader_cfg.get("inherited_pnl")), 4)
        if leader_cfg.get("slot_history") and not state.get("slot_history"):
            state["slot_history"] = list(leader_cfg.get("slot_history") or [])
        if state.get("lifecycle_status") == "retired":
            return
        cfg_status = leader_cfg.get("status", "active")
        state["lifecycle_status"] = cfg_status
        state.setdefault("ignored_baseline", {})
        state.setdefault("ignored_baseline_qty", {})
        state.setdefault("stopped_coins", {})
        state.setdefault("halted", False)
        state.setdefault("halt_reason", None)
        state.setdefault("baseline_initialized", True)

    if state.get("lifecycle_status") == "draining" and not state["open_positions"]:
        if is_brand_new:
            _commit(state, [], state_path, trades_path)
        return True
    state["last_price_ts"] = price_ts

    # STEP 0 (ALWAYS FIRST): Independent own-position valuation, SL & circuit breaker
    run_own_risk_checks(state, state_path, trades_path, mark_prices, mid_prices, cfg, leader_eq=None)

    try:
        hl_state = fetch_all_dex_state(addr, timeout=10)
    except Exception as e:
        state["last_error"] = str(e)[:160]
        _commit(state, [], state_path, trades_path)
        log(f"[{code}] leader poll error (own risk still ran): {e}")
        return

    failed_dexes = set(hl_state.get("_failed_dexes") or ())
    leader_eq, leader_margin_tot, leader_ntl_tot, l_positions = parse_leader_positions(hl_state, mark_prices, mid_prices)
    if leader_eq > 0 and not failed_dexes:
        state["leader_own_capital"] = round(leader_eq, 2)
        state["leader_margin_ratio"] = round(leader_margin_tot / leader_eq, 4)
        state["leader_eff_lever"] = round(leader_ntl_tot / leader_eq, 2)
    run_own_risk_checks(state, state_path, trades_path, mark_prices, mid_prices, cfg, leader_eq=(None if failed_dexes else leader_eq))

    if (is_brand_new or not state.get("baseline_initialized")) and cfg.get("ignore_initial_positions", True):
        state["ignored_baseline"] = {c: lp["side"] for c, lp in l_positions.items()}
        state["ignored_baseline_qty"] = {c: float(lp.get("qty") or 0.0) for c, lp in l_positions.items()}
        state["baseline_initialized"] = True
        if state["ignored_baseline"]:
            log(f"[{code}] New leader initialized: ignoring pre-existing positions {state['ignored_baseline']}")
    else:
        state["baseline_initialized"] = True
        state.setdefault("ignored_baseline_qty", {})
        for c in list((state.get("ignored_baseline") or {}).keys()):
            if c in l_positions and c not in state["ignored_baseline_qty"]:
                state["ignored_baseline_qty"][c] = float(l_positions[c].get("qty") or 0.0)

    failed_dexes = set(hl_state.get("_failed_dexes") or ())

    def _coin_dex(c):
        return c.split(":", 1)[0] if (isinstance(c, str) and ":" in c) else ""

    for lock_key in ("ignored_baseline", "stopped_coins", "cost_skipped_coins"):
        locked_map = state.get(lock_key) or {}
        for c in list(locked_map.keys()):
            if _coin_dex(c) in failed_dexes:
                continue
            if c not in l_positions or l_positions[c]["side"] != locked_map[c]:
                locked_map.pop(c, None)
                if lock_key == "ignored_baseline":
                    (state.get("ignored_baseline_qty") or {}).pop(c, None)

    coin_to_sid = {}
    for sid, p in list(state["open_positions"].items()):
        c = p.get("hl_coin") or p.get("inst_id", "").replace("-USDT-SWAP", "")
        coin_to_sid[c] = sid

    # 1) Leader close / flip exits (never false-close if that coin's builder dex failed this poll)
    for coin, sid in list(coin_to_sid.items()):
        p = state["open_positions"].get(sid)
        if not p:
            continue
        if _coin_dex(coin) in failed_dexes:
            continue
        exec_px = float(mid_prices.get(coin) or mark_prices.get(coin) or p.get("last_px") or 0.0)
        if coin not in l_positions:
            close_position(state, state_path, trades_path, sid, exec_px, cfg, reason="leader_close")
            coin_to_sid.pop(coin, None)
        elif l_positions[coin]["side"] != p["side"]:
            close_position(state, state_path, trades_path, sid, exec_px, cfg, reason="leader_flip")
            coin_to_sid.pop(coin, None)
        else:
            base_q = float(p.get("leader_base_qty") or 0.0)
            cur_q = float(l_positions[coin].get("qty") or 0.0)
            if base_q > 0 and cur_q <= base_q * 1.005:
                close_position(state, state_path, trades_path, sid, exec_px, cfg, reason="leader_wave_close")
                coin_to_sid.pop(coin, None)
                state.setdefault("ignored_baseline", {})[coin] = l_positions[coin]["side"]
                state.setdefault("ignored_baseline_qty", {})[coin] = cur_q

    # 1.5) Winner Raise / Performance Multiplier (优胜涨薪 · 严守止损/敞口硬上限)
    eq_perf = finalize_equity(state)
    init_perf = float(state.get("initial_capital") or 1000.0)
    roi_perf = ((eq_perf - init_perf) / init_perf * 100.0) if init_perf > 0 else 0.0
    peak_perf = max(float(state.get("peak_equity") or eq_perf), eq_perf)
    cdd_perf = ((peak_perf - eq_perf) / peak_perf * 100.0) if peak_perf > 0 else 0.0
    n_closed_perf = len(trade_stats.completed(hl_ledger.load_events(BASE_DIR, code)))
    state["completed_trades"] = n_closed_perf
    c_dd_lim = 15.0 if roi_perf >= 15.0 else 6.0
    if not cfg.get("perf_raise_enabled", True):
        perf_mult, perf_tier, perf_reason = 1.0, "B", "已关闭动态涨薪"
    elif roi_perf <= -3.0 or cdd_perf >= c_dd_lim:
        perf_mult, perf_tier, perf_reason = 0.50, "C", "回撤/浮亏降权(0.50x)"
    elif (roi_perf >= 8.0 and cdd_perf <= 3.0 and n_closed_perf >= 3) or (roi_perf >= 15.0 and cdd_perf <= 8.0):
        perf_mult, perf_tier, perf_reason = 1.40, "S", "S级优胜涨薪(1.40x)"
    elif roi_perf >= 15.0:
        perf_mult, perf_tier, perf_reason = 1.00, "B", "高盈利高位保盈(1.00x)"
    elif roi_perf >= 3.0 and cdd_perf <= 2.5 and n_closed_perf >= 2:
        perf_mult, perf_tier, perf_reason = 1.20, "A", "A级优胜涨薪(1.20x)"
    elif n_closed_perf < 3 and abs(roi_perf) < 3.0:
        perf_mult, perf_tier, perf_reason = 0.75, "NEW", "新人试岗(0.75x)"
    else:
        perf_mult, perf_tier, perf_reason = 1.00, "B", "正常权重(1.00x)"
    state["perf_mult"] = perf_mult
    state["perf_tier"] = perf_tier
    state["perf_reason"] = perf_reason

    # 2) Sync new opens, scale-ins, and partial reduces (re-read live time.time() AFTER leader HTTP call)
    allow_risk, risk_reason = can_increase_risk(state, cfg, time.time(), price_ts)
    if leader_eq > 0:
        eq_now = finalize_equity(state)
        max_lever = float(leader_cfg.get("max_lever", cfg.get("default_max_lever", 3.0)))
        max_single_pct = float(cfg.get("max_single_margin_pct", 0.15))
        max_total_pct = float(cfg.get("max_total_margin_pct", 0.30))
        eff_single_pct = max(0.06, min(max_single_pct * perf_mult, 0.22))
        eff_total_pct = max(0.15, min(max_total_pct * perf_mult, 0.40))
        rebal_th = float(cfg.get("rebalance_threshold", 0.15))

        for coin, lp in l_positions.items():
            if (
                coin in (state.get("stopped_coins") or {})
                or coin in (state.get("cost_skipped_coins") or {})
            ):
                continue
            if coin in (state.get("ignored_baseline") or {}) and coin not in coin_to_sid:
                cur_q = float(lp.get("qty") or 0.0)
                base_map = state.setdefault("ignored_baseline_qty", {})
                base_q = float(base_map.get(coin) or cur_q)
                if cur_q < base_q:
                    base_map[coin] = cur_q
                    continue
                delta_q = cur_q - base_q
                delta_ntl = delta_q * float(lp.get("mid_px") or 0.0)
                if base_q > 0 and cur_q >= base_q * 1.03 and delta_ntl >= 500.0 and allow_risk:
                    wave_frac = min(1.0, delta_q / cur_q) if cur_q > 0 else 0.0
                    eff_margin = lp["margin"] * wave_frac
                    ratio = eff_margin / leader_eq
                    desired_margin = min(eq_now * ratio * perf_mult, eq_now * eff_single_pct)
                    my_lever = min(lp["lever"], max_lever)
                    cur_locked_margin = sum(x["margin"] for x in state["open_positions"].values())
                    room = max(0.0, eq_now * eff_total_pct - cur_locked_margin)
                    alloc = min(desired_margin, room, state["cash_balance"])
                    if alloc >= float(cfg.get("min_margin_usd", 5.0)):
                        ref_px = fetch_latest_leader_add_px(addr, coin, lp["side"], lookback_sec=600) or lp["mid_px"]
                        opened = open_position(
                            state, state_path, trades_path, lp, alloc, my_lever, cfg,
                            price_ts=price_ts, leader_base_qty=base_q, ref_open_px=ref_px,
                        )
                        if opened:
                            state["ignored_baseline"].pop(coin, None)
                            base_map.pop(coin, None)
                            log(f"[{code}] UNLOCK BASELINE WAVE {coin} {lp['side'].upper()} base={base_q:.6f} -> cur={cur_q:.6f} (+{delta_q:.6f}, ~{delta_ntl:.0f}U)")
                        else:
                            base_map[coin] = cur_q
                continue
            eff_leader_margin = lp["margin"]
            if coin in coin_to_sid:
                _p = state["open_positions"].get(coin_to_sid[coin])
                _bq = float((_p or {}).get("leader_base_qty") or 0.0)
                _cq = float(lp.get("qty") or 0.0)
                if _bq > 0 and _cq > 0:
                    eff_leader_margin = lp["margin"] * max(0.0, (_cq - _bq) / _cq)
            ratio = eff_leader_margin / leader_eq
            desired_margin = min(eq_now * ratio * perf_mult, eq_now * eff_single_pct)
            my_lever = min(lp["lever"], max_lever)

            if coin not in coin_to_sid:
                if not allow_risk:
                    continue
                cur_locked_margin = sum(p["margin"] for p in state["open_positions"].values())
                room = max(0.0, eq_now * eff_total_pct - cur_locked_margin)
                alloc = min(desired_margin, room, state["cash_balance"])
                open_position(state, state_path, trades_path, lp, alloc, my_lever, cfg, price_ts=price_ts)
            else:
                sid = coin_to_sid[coin]
                p = state["open_positions"].get(sid)
                if not p or p["margin"] <= 0:
                    continue
                if desired_margin > p["margin"] * (1.0 + rebal_th):
                    if not allow_risk:
                        continue
                    cur_locked_margin = sum(x["margin"] for x in state["open_positions"].values())
                    total_room = max(0.0, eq_now * eff_total_pct - cur_locked_margin)
                    single_room = max(0.0, eq_now * eff_single_pct - p["margin"])
                    add_m = min(desired_margin - p["margin"], single_room, total_room, state["cash_balance"])
                    add_to_position(state, state_path, trades_path, sid, lp, add_m, cfg, price_ts=price_ts)
                elif desired_margin < p["margin"] * (1.0 - rebal_th):
                    reduce_frac = max(0.0, min(1.0, 1.0 - desired_margin / p["margin"]))
                    if reduce_frac >= 0.85:
                        close_position(state, state_path, trades_path, sid, lp["mid_px"], cfg, reason="leader_reduce_full")
                    elif reduce_frac >= rebal_th:
                        fee_rate = float(cfg.get("taker_fee_rate", 0.00045))
                        slip_bps = float(cfg.get("slippage_bps", 5.0))
                        qty = pos_qty(p)
                        close_px = apply_slippage(lp["mid_px"], p["side"], is_open=False, slippage_bps=slip_bps)
                        part_qty = qty * reduce_frac
                        part_margin = p["margin"] * reduce_frac
                        part_notional = p["notional"] * reduce_frac
                        part_open_fee = float(p.get("open_fee") or 0.0) * reduce_frac
                        gross_pnl = calc_upl_qty(p["side"], part_qty, float(p["entry_px"]), close_px)
                        close_notional = part_qty * close_px
                        close_fee = close_notional * fee_rate
                        raw_ret = part_margin + gross_pnl - close_fee
                        if raw_ret < 0.0:
                            net_pnl = -part_margin - part_open_fee
                            returned = 0.0
                        else:
                            net_pnl = gross_pnl - part_open_fee - close_fee
                            returned = raw_ret

                        p["qty"] = round(qty - part_qty, 8)
                        p["margin"] = round(p["margin"] - part_margin, 4)
                        p["notional"] = round(p["notional"] - part_notional, 4)
                        p["open_fee"] = round(float(p.get("open_fee") or 0.0) - part_open_fee, 4)
                        mpx = float(mark_prices.get(coin) or lp["mid_px"])
                        p["last_px"] = round(mpx, 8)
                        p["last_upl"] = round(calc_upl_qty(p["side"], p["qty"], float(p["entry_px"]), mpx), 4)

                        state["cash_balance"] = round(state["cash_balance"] + returned, 4)
                        state["total_fees"] = round(state["total_fees"] + close_fee, 6)
                        state["total_realized_pnl"] = round(state["total_realized_pnl"] + net_pnl, 4)
                        if net_pnl >= 0:
                            state["wins"] = int(state.get("wins", 0)) + 1
                        else:
                            state["losses"] = int(state.get("losses", 0)) + 1

                        roi_pct = (net_pnl / part_margin * 100.0) if part_margin > 0 else 0.0
                        ev = {
                            "event": "CLOSE",
                            "sub_id": f"{sid}_part",
                            "inst_id": p["inst_id"],
                            "side": p["side"],
                            "lever": p["lever"],
                            "qty": round(part_qty, 8),
                            "margin": round(part_margin, 4),
                            "notional": round(part_notional, 4),
                            "close_notional": round(close_notional, 4),
                            "entry_px": round(float(p["entry_px"]), 8),
                            "close_px": round(close_px, 8),
                            "net_pnl": round(net_pnl, 4),
                            "roi_on_margin_pct": round(roi_pct, 2),
                            "opened_at": p["opened_at"],
                            "closed_at": utc_now_iso(),
                            "reason": "leader_partial_reduce",
                        }
                        _commit(state, [ev], state_path, trades_path)
                        log(f"[{code}] PARTIAL CLOSE {p['inst_id']} {reduce_frac*100:.0f}% net_pnl={net_pnl:+.2f}U")
                        hl_notify.send_trade_alert(
                            "HL模拟", state.get("leader_name") or code, "PARTIAL", p["inst_id"], p["side"],
                            [f"**减仓比例**：`{reduce_frac*100:.0f}%` · 本次净盈亏 `{net_pnl:+.2f} U`"],
                            color=("green" if net_pnl >= 0 else "orange"),
                            base_dir=BASE_DIR,
                        )

    state["last_error"] = None if allow_risk or risk_reason in ("halted", "draining", "retired") else risk_reason
    _commit(state, [], state_path, trades_path)

    hist = {
        "ts": int(time.time() * 1000),
        "code": code,
        "source": "hyperliquid",
        "meta": {
            "uniqueCode": code,
            "nickName": leader_cfg["name"],
            "address": addr,
            "traderInsts": [lp["inst_id"] for lp in l_positions.values()],
        },
        "capital": {"ownCapital": round(leader_eq, 2)},
        "open_count": len(l_positions),
        "open_margin_total": round(leader_margin_tot, 2),
        "open_notional_total": round(leader_ntl_tot, 2),
        "margin_over_own_capital": round(leader_margin_tot / leader_eq, 4) if leader_eq > 0 else None,
        "closed": n_closed_perf,
        "stats_all": {},
    }
    atomic_write_json(hist_path, hist)
    return state.get("lifecycle_status") == "draining" and not state["open_positions"]


def collect_run_targets(cfg):
    """Return configured active/draining leaders PLUS any orphan SQLite accounts that still hold open positions."""
    targets = []
    seen = set()
    for l in (cfg.get("leaders") or []):
        code = l.get("code")
        if not code or l.get("status") == "retired":
            continue
        seen.add(code)
        targets.append(l)

    # Orphan protection: never abandon an account removed from config while it still has open_positions
    all_states = hl_ledger.load_all_states(BASE_DIR)
    for code, st in all_states.items():
        if code in seen:
            continue
        if st.get("source") != "hyperliquid":
            continue
        if len(st.get("open_positions") or {}) > 0 and st.get("leader_address"):
            log(f"[{code}] Orphan open positions detected outside hl_leaders.json -> auto-attaching in DRAINING mode!")
            targets.append({
                "code": code,
                "name": st.get("leader_name") or code,
                "address": st["leader_address"],
                "status": "draining",
                "initial_capital": float(st.get("initial_capital") or 1000.0),
                "max_lever": float(cfg.get("default_max_lever", 5.0)),
            })
            seen.add(code)
    return targets


def main():
    log(f"Starting hl_paper_bot v2.4 (dir={BASE_DIR}, config={CONFIG_PATH})")
    price_fail_streak = 0
    while RUNNING:
        try:
            hl_approval.recover_retirements(BASE_DIR)
        except Exception as exc:
            log(f"Retirement projection pending: {exc}")
        cfg = read_json(CONFIG_PATH, {})
        leaders = collect_run_targets(cfg)
        poll_sec = max(5, int(cfg.get("poll_interval_sec", 15)))
        if not leaders:
            time.sleep(poll_sec)
            continue

        t0 = time.time()
        try:
            mark_prices, mid_prices, price_ts = fetch_market_prices()
            price_fail_streak = 0
        except Exception as e:
            price_fail_streak += 1
            log(f"market prices fetch error (streak={price_fail_streak}): {e}")
            if price_fail_streak == 5:
                send_feishu(f"⚠️ [HL 行情中断告警] ({cst_now_str()})", [f"连续 {price_fail_streak} 轮获取行情失败：{str(e)[:120]}"])
            time.sleep(poll_sec)
            continue

        for leader_cfg in leaders:
            if not RUNNING:
                break
            try:
                update_leader(leader_cfg, cfg, mark_prices, mid_prices, price_ts=price_ts)
            except Exception as e:
                log(f"[{leader_cfg.get('code')}] unexpected error: {e}")
            time.sleep(0.25)

        elapsed = time.time() - t0
        sleep_left = max(1.0, poll_sec - elapsed)
        for _ in range(int(sleep_left)):
            if not RUNNING:
                break
            time.sleep(1.0)

    log("hl_paper_bot v2.3 stopped cleanly.")


if __name__ == "__main__":
    main()
