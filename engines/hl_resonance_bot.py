#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hl_resonance_bot.py (v2.3 - Unified Transactional Ledger & Pre-Trade Health Gate)

Upgrades in v2.3:
1. Unified SQLite WAL ledger (hl_ledger.py): state + trade events commit atomically in a single
   SQLite transaction, then materialize JSON/JSONL projections for okx-sjc dashboard.
2. Unified pre-trade health guard `can_increase_risk(state, cfg, now_ts, price_ts)` enforced at
   ALL entry points (both run_risk_tick and run_cycle):
   - Blocks fills & new orders on halted, stale price (>30s), degraded pool, or stale pool (>120s).
   - Clears pending_orders immediately upon entering pool-degraded mode (strict no-new-risk rule).
3. True response-time timestamps: `fetch_pool_raw` records `fetched_at = time.time()` at the moment
   each individual trader response arrives (not later at batch-processing time).
4. Fast independent price fetches (timeout=4s, retries=1 per source) to protect the 5s risk loop.
"""

import json
import os
import signal
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import hl_ledger
import hl_notify
import hl_risk

BASE_DIR = os.environ.get("HL_PAPER_DIR", "/home/opc/okx-paper-copy")
CONFIG_PATH = os.environ.get("HL_RES_CONFIG", os.path.join(BASE_DIR, "hl_resonance_config.json"))
INFO_URL = "https://api.hyperliquid.xyz/info"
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


def send_feishu(title, lines, color="blue", buttons=None):
    return hl_notify.send_card(title, lines, color=color, buttons=buttons, base_dir=BASE_DIR)


def hl_post(payload, timeout=10, retries=3):
    body = json.dumps(payload).encode("utf-8")
    last_err = None
    for i in range(retries):
        try:
            req = urllib.request.Request(
                INFO_URL,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "hl-resonance-bot/2.3",
                    "Connection": "close",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if i + 1 < retries:
                time.sleep(2.0 if "429" in str(e) else 0.6)
    raise last_err



# === HIP-3 multi-dex support (patched 2026-12-04) ===
# clearinghouseState / allMids / metaAndAssetCtxs without a "dex" field only
# cover the main perp dex; HIP-3 builder dexes (xyz, flx, ...) must be queried
# per-dex and merged, otherwise HIP-3 positions are invisible to the bot.
_HL_DEX_CACHE = {"names": None, "ts": 0.0}


def _hl_dex_names():
    """Return active Hyperliquid dexes to query (default: main '' + 'xyz' HIP-3)."""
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
    """clearinghouseState merged across the main dex and all builder dexes.

    assetPositions are concatenated; marginSummary accountValue / totalNtlPos /
    totalMarginUsed are summed across dexes. A failure on the main dex raises
    (same semantics as the previous single-dex call); a failure on a builder
    dex skips that dex.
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


def init_state(cfg):
    init_cap = float(cfg.get("initial_capital", 1000.0))
    return {
        "source": "hyperliquid_resonance",
        "version": 2.3,
        "leader_code": cfg.get("code", "HL_RESONANCE"),
        "leader_name": cfg.get("name", "[HL] 共振优价 v2"),
        "started_at": utc_now_iso(),
        "initial_capital": round(init_cap, 4),
        "cash_balance": round(init_cap, 4),
        "peak_equity": round(init_cap, 4),
        "max_drawdown_pct": 0.0,
        "total_realized_pnl": 0.0,
        "total_fees": 0.0,
        "wins": 0,
        "losses": 0,
        "open_positions": {},
        "pending_orders": {},
        "cooldowns": {},
        "raw_prev_positions": {},
        "trader_last_votes": {},
        "trader_last_ok_ts": {},
        "fresh_opens": {},
        "consensus_snapshot": {},
        "filtered_stock": {},
        "pool_healthy": False,
        "last_healthy_pool_ts": 0.0,
        "halted": False,
        "halt_reason": None,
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


def _commit(state, events, state_path, trades_path):
    finalize_equity(state)
    state["last_poll_at"] = utc_now_iso()
    hl_ledger.commit_ledger(
        BASE_DIR, state["leader_code"], state, new_events=events, state_path=state_path, trades_path=trades_path
    )


def can_increase_risk(state, cfg, now_ts, price_ts):
    """
    Unified pre-trade gate enforced at ALL entry/fill points (both run_risk_tick and run_cycle).
    Strict degradation rule: if market price or trader pool is degraded/stale, block all new risk.
    """
    if state.get("halted"):
        return False, "halted"
    max_price_age = float(cfg.get("max_price_age_sec", 30.0))
    if price_ts is None or (now_ts - float(price_ts)) > max_price_age:
        return False, "stale_price"
    if not state.get("pool_healthy", False):
        return False, "pool_degraded"
    max_pool_age = float(cfg.get("max_pool_age_sec", 120.0))
    last_pool_ts = float(state.get("last_healthy_pool_ts") or 0.0)
    if last_pool_ts <= 0 or (now_ts - last_pool_ts) > max_pool_age:
        return False, "stale_pool"
    return True, "ok"


def close_position(state, state_path, trades_path, sub_id, exec_ref_px, cfg, reason, now_ts):
    p = state["open_positions"].pop(sub_id, None)
    if not p:
        return False
    fee_rate = float(cfg.get("taker_fee_rate", 0.00045))
    slip = float(cfg.get("close_slippage_bps", 5.0)) / 10000.0
    qty = pos_qty(p)
    close_px = exec_ref_px * (1.0 - slip) if p["side"] == "long" else exec_ref_px * (1.0 + slip)
    gross_pnl = calc_upl_qty(p["side"], qty, float(p["entry_px"]), close_px)
    close_notional = qty * close_px
    close_fee = close_notional * fee_rate
    open_fee = float(p.get("open_fee") or 0.0)
    raw_returned = p["margin"] + gross_pnl - close_fee
    if raw_returned < 0.0:
        actual_net_pnl = -p["margin"] - open_fee
        returned = 0.0
    else:
        actual_net_pnl = gross_pnl - open_fee - close_fee
        returned = raw_returned

    state["cash_balance"] = round(state["cash_balance"] + returned, 4)
    state["total_fees"] = round(state["total_fees"] + close_fee, 6)
    state["total_realized_pnl"] = round(state["total_realized_pnl"] + actual_net_pnl, 4)
    if actual_net_pnl >= 0:
        state["wins"] = int(state.get("wins", 0)) + 1
    else:
        state["losses"] = int(state.get("losses", 0)) + 1

    cd_sec = int(cfg.get("cooldown_sec", 43200))
    coin = p.get("hl_coin") or p["inst_id"].replace("-USDT-SWAP", "")
    state.setdefault("cooldowns", {})[coin] = now_ts + cd_sec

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
        f"[RESONANCE-v2.3] CLOSE {p['inst_id']} {p['side'].upper()} qty={qty:.6f} "
        f"entry={float(p['entry_px']):.4f} close={close_px:.4f} net_pnl={actual_net_pnl:+.2f}U ({roi_pct:+.1f}%) reason={reason}"
    )
    hl_notify.send_trade_alert(
        "HL共振", "HL聪明钱共振", "CLOSE", p["inst_id"], p["side"],
        [
            f"**开仓价 → 平仓价**：`{float(p['entry_px']):.4f}` → `{close_px:.4f}`",
            f"**净盈亏**：`{actual_net_pnl:+.2f} U`（`{roi_pct:+.1f}%` · 原因：`{reason}`）",
        ],
        color=("green" if actual_net_pnl >= 0 else "red"),
        base_dir=BASE_DIR,
    )
    return True


def run_own_risk_checks(state, state_path, trades_path, mark_prices, mid_prices, cfg, now_ts):
    sl_pct = float(cfg.get("stop_loss_margin_pct", -20.0))
    tr_act = float(cfg.get("trailing_activate_pct", 12.0))
    tr_retrace = float(cfg.get("trailing_retrace_pct", 8.0))

    for sid, p in list(state["open_positions"].items()):
        coin = p.get("hl_coin") or p["inst_id"].replace("-USDT-SWAP", "")
        mark_px = float(mark_prices.get(coin) or mid_prices.get(coin) or 0.0)
        if mark_px <= 0:
            continue
        qty = pos_qty(p)
        p["last_px"] = round(mark_px, 8)
        p["last_upl"] = round(calc_upl_qty(p["side"], qty, float(p["entry_px"]), mark_px), 4)
        roi_pct = (p["last_upl"] / p["margin"] * 100.0) if p["margin"] > 0 else 0.0
        peak_roi = max(float(p.get("peak_roi_pct") or 0.0), roi_pct)
        p["peak_roi_pct"] = round(peak_roi, 2)

        exec_px = float(mid_prices.get(coin) or mark_px)
        if roi_pct <= sl_pct:
            pnl_before = float(state.get("total_realized_pnl") or 0.0)
            entry_ref, margin_ref, lever_ref, side_ref = float(p["entry_px"]), float(p["margin"]), float(p["lever"]), p["side"]
            if close_position(state, state_path, trades_path, sid, exec_px, cfg, f"hard_sl({roi_pct:.1f}%)", now_ts):
                net_pnl = float(state.get("total_realized_pnl") or 0.0) - pnl_before
                real_roi = (net_pnl / margin_ref * 100.0) if margin_ref > 0 else roi_pct
                send_feishu(
                    f"⛔ [HL 共振单仓硬止损] {coin} {side_ref.upper()} ({cst_now_str()})",
                    [
                        f"入场 → 触发价：{entry_ref:.4f} → {exec_px:.4f}（保证金 {margin_ref:.2f} U，{lever_ref:.1f}x）",
                        f"本笔净盈亏：{net_pnl:+.2f} U（{real_roi:+.1f}%）｜触发线：{sl_pct:.0f}%",
                        f"平仓后净值：{float(state.get('last_equity') or state['cash_balance']):.2f} U（现金 {state['cash_balance']:.2f} U）",
                    ],
                    color="orange",
                    buttons=[("📊 打开看板", hl_notify.action_url(), "primary")],
                )
        elif peak_roi >= tr_act and (peak_roi - roi_pct) >= tr_retrace:
            pnl_before = float(state.get("total_realized_pnl") or 0.0)
            entry_ref, margin_ref, lever_ref, side_ref = float(p["entry_px"]), float(p["margin"]), float(p["lever"]), p["side"]
            if close_position(state, state_path, trades_path, sid, exec_px, cfg, f"dyn_trail_tp(peak={peak_roi:.1f}%,now={roi_pct:.1f}%)", now_ts):
                net_pnl = float(state.get("total_realized_pnl") or 0.0) - pnl_before
                real_roi = (net_pnl / margin_ref * 100.0) if margin_ref > 0 else roi_pct
                send_feishu(
                    f"🎯 [HL 共振移动止盈] {coin} {side_ref.upper()} ({cst_now_str()})",
                    [
                        f"入场 → 触发价：{entry_ref:.4f} → {exec_px:.4f}（保证金 {margin_ref:.2f} U，{lever_ref:.1f}x）",
                        f"本笔净盈亏：{net_pnl:+.2f} U（{real_roi:+.1f}%）｜峰值 {peak_roi:.1f}% → 回落至 {roi_pct:.1f}%",
                        f"平仓后净值：{float(state.get('last_equity') or state['cash_balance']):.2f} U（现金 {state['cash_balance']:.2f} U）",
                    ],
                    color="green",
                    buttons=[("📊 打开看板", hl_notify.action_url(), "primary")],
                )

    locked = sum(max(0.0, p["margin"] + p["last_upl"]) for p in state["open_positions"].values())
    eq_check = max(0.0, state["cash_balance"] + locked)
    init_cap = float(state.get("initial_capital") or 1000.0)
    peak_eq = max(float(state.get("peak_equity") or eq_check), eq_check)
    cur_dd_pct = ((peak_eq - eq_check) / peak_eq * 100.0) if peak_eq > 0 else 0.0

    hard_ratio = float(cfg.get("hard_stop_equity_ratio", 0.92))
    peak_dd_stop = float(cfg.get("peak_dd_stop_pct", 8.0))
    target_rule_ver = str(cfg.get("rule_version") or hl_risk.DEFAULT_RULE_VERSION)
    rule_eff_at = cfg.get("rule_effective_at")
    halt_reasons = []
    if eq_check < init_cap * hard_ratio:
        halt_reasons.append(f"净值跌破硬止损({eq_check:.2f}U < {init_cap*hard_ratio:.0f}U)")
    if cur_dd_pct >= peak_dd_stop:
        halt_reasons.append(f"峰值回撤熔断({cur_dd_pct:.1f}% >= {peak_dd_stop:.0f}%)")

    if halt_reasons and not state.get("halted"):
        is_legacy = hl_risk.is_legacy_pre_rule_breach(state, cfg)
        reason_str = " / ".join(halt_reasons)
        if is_legacy:
            reason_str = f"[pre_rule_legacy_dd] {reason_str}"
        for sid, p in list(state["open_positions"].items()):
            coin = p.get("hl_coin") or p["inst_id"].replace("-USDT-SWAP", "")
            exec_px = float(mid_prices.get(coin) or mark_prices.get(coin) or p.get("last_px") or 0.0)
            close_position(state, state_path, trades_path, sid, exec_px, cfg, "circuit_breaker", now_ts)
        state["pending_orders"] = {}
        state["halted"] = True
        state["halt_reason"] = reason_str
        state["halted_at"] = utc_now_iso()
        state["halt_legacy_transition"] = bool(is_legacy)
        state["rule_version"] = target_rule_ver
        if rule_eff_at:
            state["rule_effective_at"] = rule_eff_at
        _commit(state, [], state_path, trades_path)
        log(f"[RESONANCE-v2.5] CIRCUIT BREAKER TRIGGERED: {reason_str}")
        extra_note = (
            "说明：该账户在规则切换前已存在历史回撤，此熔断属于旧净值路径触及新线（pre_rule_legacy_dd），不计入新规则验证样本。"
            if is_legacy
            else "动作：已自动平掉全部持仓、撤销挂单并锁定停跟，恢复需人工审批。"
        )
        send_feishu(
            f"🚨 [HL 共振模拟盘自动熔断] ({cst_now_str()})",
            [
                f"原因：{reason_str}",
                f"规则版本：{target_rule_ver}｜平仓后净值：{state['cash_balance']:.2f} U（初始 {init_cap:.0f} U）",
                extra_note,
            ],
            color="red",
            buttons=[("📊 打开看板查看", hl_notify.action_url(), "danger")],
        )
    else:
        state["rule_version"] = target_rule_ver
        if rule_eff_at:
            state["rule_effective_at"] = rule_eff_at


def fetch_pool_raw(cfg):
    """Fetch each trader state and record the EXACT arrival timestamp `fetched_at` per response."""
    pool = cfg.get("signal_pool") or []
    results = []
    for trader in pool:
        if not RUNNING:
            break
        addr = trader.get("address")
        nm = trader.get("name") or addr[:8]
        try:
            st = fetch_all_dex_state(addr, timeout=10)
            results.append((nm, addr, st, None, time.time()))
        except Exception as e:
            results.append((nm, addr, None, str(e), time.time()))
        time.sleep(0.35)
    return results


def poll_consensus(cfg, mid_prices, state, now_ts, pool_raw=None):
    if pool_raw is None:
        pool_raw = fetch_pool_raw(cfg)

    max_coins = int(cfg.get("max_trader_coins", 6))
    min_weight = float(cfg.get("min_weight_of_equity", 0.20))
    fresh_win = int(cfg.get("fresh_window_sec", 21600))
    cache_ttl = float(cfg.get("vote_cache_ttl_sec", 300.0))

    raw_prev_map = state.setdefault("raw_prev_positions", {})
    if not raw_prev_map and state.get("trader_prev_positions"):
        raw_prev_map.update(state["trader_prev_positions"])
    last_votes_map = state.setdefault("trader_last_votes", {})
    last_ok_ts_map = state.setdefault("trader_last_ok_ts", {})
    fresh_map = state.setdefault("fresh_opens", {})
    has_baseline = len(raw_prev_map) > 0

    live_votes = {}
    hold_votes = {}
    total_pool_eq = 0.0
    total_pool_margin = 0.0
    ok_cnt = 0
    fail_cnt = 0
    skipped_baskets = 0
    oldest_ok_ts = None

    def add_vote(target, coin, side, nm, entry_px, val):
        bucket = target.setdefault(coin, {"long": [], "short": [], "entries": {"long": [], "short": []}})
        if nm not in bucket[side]:
            bucket[side].append(nm)
            if entry_px > 0 and val > 0:
                bucket["entries"][side].append((nm, entry_px, val))

    for item in pool_raw:
        if len(item) >= 5:
            nm, _addr, st, err, fetched_at = item[:5]
        else:
            nm, _addr, st, err = item[:4]
            fetched_at = now_ts

        if err is None and st is not None and st.get("_failed_dexes"):
            err = "partial dex state unavailable: " + ",".join(sorted(st["_failed_dexes"]))
        if err is not None or st is None:
            fail_cnt += 1
            last_ok = float(last_ok_ts_map.get(nm) or 0.0)
            if last_ok > 0 and (now_ts - last_ok) <= cache_ttl:
                for c, v in (last_votes_map.get(nm) or {}).items():
                    add_vote(hold_votes, c, v["side"], nm, v.get("entry_px", 0.0), v.get("val", 0.0))
            else:
                if nm in last_votes_map:
                    last_votes_map[nm] = {}
            continue

        ok_cnt += 1
        last_ok_ts_map[nm] = float(fetched_at)
        if oldest_ok_ts is None or float(fetched_at) < oldest_ok_ts:
            oldest_ok_ts = float(fetched_at)

        ms = st.get("marginSummary") or {}
        eq = float(ms.get("accountValue") or 0.0)
        if eq <= 0:
            last_votes_map[nm] = {}
            raw_prev_map[nm] = {}
            continue

        raw_pos = [
            x["position"] for x in (st.get("assetPositions") or [])
            if float((x.get("position") or {}).get("szi") or 0.0) != 0.0
        ]
        if len(raw_pos) > max_coins:
            skipped_baskets += 1
            last_votes_map[nm] = {}
            continue

        total_pool_eq += eq
        total_pool_margin += float(ms.get("totalMarginUsed") or 0.0)

        prev_raw = raw_prev_map.get(nm)
        cur_raw_sides = {}
        cur_qualified_votes = {}

        for p in raw_pos:
            coin = str(p.get("coin") or "").strip()
            if not coin or ":" in coin or coin.startswith("@"):
                continue
            szi = float(p.get("szi") or 0.0)
            side = "long" if szi > 0 else "short"

            # Raw baseline recorded BEFORE price check
            cur_raw_sides[coin] = side

            if coin not in mid_prices:
                continue

            val = abs(float(p.get("positionValue") or 0.0))
            weight = val / eq
            if weight < min_weight:
                continue

            entry_px = float(p.get("entryPx") or 0.0)
            add_vote(live_votes, coin, side, nm, entry_px, val)
            add_vote(hold_votes, coin, side, nm, entry_px, val)
            cur_qualified_votes[coin] = {"side": side, "entry_px": entry_px, "val": val}

            if has_baseline and prev_raw is not None and prev_raw.get(coin) != side:
                f_coin = fresh_map.setdefault(coin, {})
                f_coin[nm] = {"side": side, "ts": float(fetched_at)}
                log(f"[RESONANCE-v2.3] FRESH SIGNAL {nm} -> {coin} {side.upper()} (weight={weight*100:.0f}% eq)")

        raw_prev_map[nm] = cur_raw_sides
        last_votes_map[nm] = cur_qualified_votes

    for coin in list(fresh_map.keys()):
        entries = fresh_map[coin]
        for nm in list(entries.keys()):
            e = entries[nm]
            still_open = (raw_prev_map.get(nm) or {}).get(coin) == e.get("side")
            if (now_ts - float(e.get("ts") or 0)) > fresh_win or not still_open:
                entries.pop(nm, None)
        if not entries:
            fresh_map.pop(coin, None)

    return ok_cnt, fail_cnt, skipped_baskets, total_pool_eq, total_pool_margin, live_votes, hold_votes, oldest_ok_ts


_COST_REJECT_SEEN = set()


def fill_limit_order(state, state_path, trades_path, order, cfg, now_ts, price_ts):
    allow, reason = can_increase_risk(state, cfg, now_ts, price_ts)
    if not allow:
        log(f"[RESONANCE-v2.5] BLOCK FILL {order.get('coin')} ({reason})")
        return False

    coin = order["coin"]
    side = order["side"]
    max_same_side = int(cfg.get("max_same_side_positions", 2))
    cur_same_side = sum(1 for p in state["open_positions"].values() if p.get("side") == side)
    if cur_same_side >= max_same_side:
        return False

    # Pre-fill signal re-verification (guards against faded consensus during 5s risk tick)
    snap = state.get("consensus_snapshot")
    if isinstance(snap, dict) and (snap or order.get("verified_at")):
        cur_sig = snap.get(coin)
        if not cur_sig or cur_sig.get("side") != side:
            log(f"[RESONANCE-v2.5] BLOCK FILL {coin} (signal_no_longer_valid)")
            return False
        max_pool_age = float(cfg.get("max_pool_age_sec", 120.0))
        ver_ts = float(order.get("verified_at") or 0.0)
        if ver_ts > 0 and (now_ts - ver_ts) > max_pool_age:
            log(f"[RESONANCE-v2.5] BLOCK FILL {coin} (order_verification_stale)")
            return False

    limit_px = float(order["limit_px"])
    if limit_px <= 0:
        return False

    is_stock = order.get("mode") == "stock"
    max_c = float(cfg.get("stock_max_profit_drift_pct", 5.0)) if is_stock else float(cfg.get("fresh_max_profit_drift_pct", 3.0))
    max_a = float(cfg.get("stock_max_loss_drift_pct", -8.0)) if is_stock else float(cfg.get("fresh_max_loss_drift_pct", -5.0))
    min_cnt = int(cfg.get("min_stock_consensus", 3)) if is_stock else int(cfg.get("min_fresh_consensus", 2))

    sup_entries = order.get("supporter_entries")
    fill_drift_pct = 0.0
    if sup_entries:
        c_ok, c_info = hl_risk.evaluate_per_supporter_cost(
            side, sup_entries, limit_px, min_count=min_cnt, max_chase_pct=max_c, max_adverse_pct=max_a
        )
        fill_drift_pct = c_info.get("avg_drift_pct", 0.0)
        if not c_ok:
            hl_risk.record_cost_reject(BASE_DIR, {
                "code": state.get("leader_code", "HL_RESONANCE"),
                "signal_type": f"prefill_{order.get('mode', 'stock')}",
                "coin": coin,
                "side": side,
                "ref_px": c_info.get("avg_entry", 0.0),
                "exec_px": round(limit_px, 8),
                "drift_pct": fill_drift_pct,
                "reason": c_info.get("reason"),
                "rule_version": cfg.get("rule_version", hl_risk.DEFAULT_RULE_VERSION),
            })
            log(f"[RESONANCE-v2.5] BLOCK FILL {coin} (per_supporter_cost: {c_info.get('reason')})")
            return False
    elif float(order.get("avg_entry") or 0.0) > 0:
        c_ok, fill_drift_pct, c_rsn = hl_risk.check_entry_cost_drift(side, order["avg_entry"], limit_px, max_chase_pct=max_c, max_adverse_pct=max_a)
        if not c_ok:
            hl_risk.record_cost_reject(BASE_DIR, {
                "code": state.get("leader_code", "HL_RESONANCE"),
                "signal_type": f"prefill_{order.get('mode', 'stock')}",
                "coin": coin,
                "side": side,
                "ref_px": float(order["avg_entry"]),
                "exec_px": round(limit_px, 8),
                "drift_pct": fill_drift_pct,
                "reason": c_rsn,
                "rule_version": cfg.get("rule_version", hl_risk.DEFAULT_RULE_VERSION),
            })
            log(f"[RESONANCE-v2.5] BLOCK FILL {coin} (entry_cost_guard: {c_rsn})")
            return False

    trigger_px = float(order["trigger_px"])
    lever = float(cfg.get("leverage", 3.0))
    maker_fee = float(cfg.get("maker_fee_rate", 0.00015))
    taker_fee = float(cfg.get("taker_fee_rate", 0.00045))
    close_slip = float(cfg.get("close_slippage_bps", 5.0))
    sl_pct = float(cfg.get("stop_loss_margin_pct", -20.0))
    margin_pct = float(cfg.get("stock_margin_per_trade_pct", 0.10)) if is_stock else float(cfg.get("margin_per_trade_pct", 0.15))
    max_tot_pct = float(cfg.get("max_total_margin_pct", 0.30))

    with hl_ledger.risk_allocation_lock(BASE_DIR):
        locked_val = sum(max(0.0, p["margin"] + p["last_upl"]) for p in state["open_positions"].values())
        eq_now = max(0.0, state["cash_balance"] + locked_val)
        cur_margin = sum(p["margin"] for p in state["open_positions"].values())
        room = max(0.0, eq_now * max_tot_pct - cur_margin)
        req_margin = min(eq_now * margin_pct, room, state["cash_balance"])
        target_margin, cap_reason, _cap_det = hl_risk.cap_margin_by_risk(
            BASE_DIR,
            state,
            coin,
            side,
            req_margin,
            lever,
            cfg,
            sl_pct=sl_pct,
            open_fee_rate=maker_fee,
            close_fee_rate=taker_fee,
            open_slip_bps=0.0,
            close_slip_bps=close_slip,
        )
        if target_margin < 10.0:
            if cap_reason:
                log(f"[RESONANCE-v2.5] BLOCK FILL {coin} ({cap_reason}: req={req_margin:.2f}U -> {target_margin:.2f}U)")
            return False
        if cap_reason and target_margin < req_margin - 0.01:
            log(f"[RESONANCE-v2.5] SCALE FILL {coin} ({cap_reason}: {req_margin:.2f}U -> {target_margin:.2f}U)")

        notional = target_margin * lever
        open_fee = notional * maker_fee
        if state["cash_balance"] < target_margin + open_fee:
            target_margin = state["cash_balance"] / (1.0 + lever * maker_fee)
            notional = target_margin * lever
            open_fee = notional * maker_fee

        qty = notional / limit_px
        sub_id = f"res2_{coin}_{int(now_ts * 1000)}"
        now_iso = utc_now_iso()
        pos = {
            "sub_id": sub_id,
            "hl_coin": coin,
            "inst_id": f"{coin}-USDT-SWAP",
            "hidden": False,
            "side": side,
            "lever": round(lever, 2),
            "qty": round(qty, 8),
            "margin": round(target_margin, 4),
            "notional": round(notional, 4),
            "entry_px": round(limit_px, 8),
            "leader_open_px": str(round(trigger_px, 8)),
            "open_fee": round(open_fee, 4),
            "last_px": round(limit_px, 8),
            "last_upl": 0.0,
            "peak_roi_pct": 0.0,
            "opened_at": now_iso,
            "trigger_mode": order.get("mode", "stock"),
            "supporters": order.get("supporters") or [],
        }
        state["cash_balance"] = round(state["cash_balance"] - target_margin - open_fee, 4)
        state["total_fees"] = round(state["total_fees"] + open_fee, 6)
        state["open_positions"][sub_id] = pos

        ev = dict(pos)
        ev["event"] = "OPEN"
        ev["signal_type"] = order.get("mode", "stock")
        ev["entry_drift_pct"] = fill_drift_pct
        ev["rule_version"] = cfg.get("rule_version", hl_risk.DEFAULT_RULE_VERSION)
        _commit(state, [ev], state_path, trades_path)
    log(
        f"[RESONANCE-v2.5] LIMIT FILLED ({pos['trigger_mode']}) {pos['inst_id']} {side.upper()} {lever:.1f}x "
        f"qty={qty:.6f} limit={limit_px:.4f} (vs trigger={trigger_px:.4f}, drift={fill_drift_pct:+.2f}%) margin={target_margin:.2f}U"
    )
    hl_notify.send_trade_alert(
        "HL共振", "HL聪明钱共振", "OPEN", pos["inst_id"], side,
        [
            f"**杠杆 / 保证金**：`{lever:.1f}x` · `{target_margin:.2f} U`（模式：`{pos['trigger_mode']}`）",
            f"**限价成交**：`{limit_px:.4f}`（触发价 `{trigger_px:.4f}` · 偏离 `{fill_drift_pct:+.2f}%`）",
        ],
        base_dir=BASE_DIR,
    )
    return True


def _load_or_init_state(cfg, state_path, trades_path):
    code = cfg.get("code", "HL_RESONANCE")
    state = hl_ledger.load_state(BASE_DIR, code, state_path, trades_path)
    if not state or state.get("leader_code") != code:
        return init_state(cfg)
    state["leader_name"] = cfg.get("name", "[HL] 共振优价 v2")
    state["version"] = 2.5
    state.setdefault("pending_orders", {})
    state.setdefault("cooldowns", {})
    state.setdefault("raw_prev_positions", {})
    state.setdefault("trader_last_votes", {})
    state.setdefault("trader_last_ok_ts", {})
    state.setdefault("fresh_opens", {})
    state.setdefault("pool_healthy", False)
    state.setdefault("last_healthy_pool_ts", 0.0)
    state.setdefault("halted", False)
    state.setdefault("halt_reason", None)
    return state


def run_risk_tick(cfg, mark_prices, mid_prices, price_ts=None, now_ts=None):
    """Fast 5s own-risk & gated limit-fill tick."""
    code = cfg.get("code", "HL_RESONANCE")
    state_path = os.path.join(BASE_DIR, f"state_{code}.json")
    trades_path = os.path.join(BASE_DIR, f"trades_{code}.jsonl")
    state = _load_or_init_state(cfg, state_path, trades_path)
    now_ts = now_ts if now_ts is not None else time.time()
    price_ts = price_ts if price_ts is not None else now_ts
    state["last_price_ts"] = price_ts

    # 1) Own risk checks (only when price is reasonably fresh, or always mark-to-market if non-stale)
    max_price_age = float(cfg.get("max_price_age_sec", 30.0))
    if (now_ts - float(price_ts)) <= max_price_age:
        run_own_risk_checks(state, state_path, trades_path, mark_prices, mid_prices, cfg, now_ts)

    # 2) Unified pre-trade health gate before checking any pending limit order fills
    allow, reason = can_increase_risk(state, cfg, now_ts, price_ts)
    if not allow:
        if reason in ("pool_degraded", "halted") and state.get("pending_orders"):
            log(f"[RESONANCE-v2.3] Clearing {len(state['pending_orders'])} pending orders ({reason})")
            state["pending_orders"] = {}
        _commit(state, [], state_path, trades_path)
        return state

    if state.get("pending_orders"):
        ttl_sec = int(cfg.get("limit_ttl_sec", 1800))
        open_coins = {p.get("hl_coin") or p["inst_id"].replace("-USDT-SWAP", "") for p in state["open_positions"].values()}
        cds = state.get("cooldowns") or {}
        pending_sorted = sorted(
            list(state["pending_orders"].items()),
            key=lambda kv: (-int(kv[1].get("priority", 0)), float(kv[1].get("created_ts") or 0)),
        )
        for coin, order in pending_sorted:
            mid_px = float(mid_prices.get(coin) or 0.0)
            side = order["side"]
            if coin in open_coins or (coin in cds and now_ts < float(cds[coin] or 0)):
                state["pending_orders"].pop(coin, None)
                continue
            if now_ts - float(order.get("created_ts") or 0) > ttl_sec:
                log(f"[RESONANCE-v2.3] LIMIT EXPIRED {coin} {side.upper()} limit={order['limit_px']:.4f}")
                state["pending_orders"].pop(coin, None)
                continue
            hit = (side == "long" and mid_px > 0 and mid_px <= float(order["limit_px"])) or (
                side == "short" and mid_px > 0 and mid_px >= float(order["limit_px"])
            )
            if hit:
                if fill_limit_order(state, state_path, trades_path, order, cfg, now_ts, price_ts):
                    state["pending_orders"].pop(coin, None)
                    open_coins.add(coin)

    _commit(state, [], state_path, trades_path)
    return state


def run_cycle(cfg, mark_prices, mid_prices, pool_raw=None, now_ts=None, price_ts=None):
    code = cfg.get("code", "HL_RESONANCE")
    state_path = os.path.join(BASE_DIR, f"state_{code}.json")
    trades_path = os.path.join(BASE_DIR, f"trades_{code}.jsonl")
    hist_path = os.path.join(BASE_DIR, f"history_{code}.json")

    state = _load_or_init_state(cfg, state_path, trades_path)
    now_ts = now_ts if now_ts is not None else time.time()
    price_ts = price_ts if price_ts is not None else now_ts
    state["last_price_ts"] = price_ts

    # STEP 0 (ALWAYS FIRST): Own risk checks (each trade commits atomically to SQLite)
    max_price_age = float(cfg.get("max_price_age_sec", 30.0))
    if (now_ts - float(price_ts)) <= max_price_age:
        run_own_risk_checks(state, state_path, trades_path, mark_prices, mid_prices, cfg, now_ts)

    ok_cnt, fail_cnt, skipped_baskets, pool_eq, pool_margin, live_votes, hold_votes, oldest_ok_ts = poll_consensus(
        cfg, mid_prices, state, now_ts, pool_raw=pool_raw
    )
    min_pool_ok = max(5, len(cfg.get("signal_pool") or []) // 2)
    if ok_cnt < min_pool_ok:
        # Strict degradation mode: mark unhealthy + cancel pending orders so risk_tick cannot fill them
        state["pool_healthy"] = False
        if state.get("pending_orders"):
            log(f"[RESONANCE-v2.3] Pool degraded: cancelling {len(state['pending_orders'])} pending orders")
            state["pending_orders"] = {}
        state["last_error"] = f"pool degraded ({ok_cnt} ok / {fail_cnt} fail); new risk paused"
        _commit(state, [], state_path, trades_path)
        log(f"[RESONANCE-v2.3] {state['last_error']}")
        return

    # Pool healthy: record true oldest response timestamp as conservative freshness bound
    state["pool_healthy"] = True
    state["last_healthy_pool_ts"] = float(oldest_ok_ts if oldest_ok_ts is not None else now_ts)

    cds = state["cooldowns"]
    for c in list(cds.keys()):
        if now_ts >= float(cds[c] or 0):
            cds.pop(c, None)

    # 1) Consensus-lost exit (distinguish pool membership removal vs organic trader exits)
    pool_names = {t.get("name") for t in (cfg.get("signal_pool") or [])}
    open_coins = set()
    for sid, p in list(state["open_positions"].items()):
        coin = p.get("hl_coin") or p["inst_id"].replace("-USDT-SWAP", "")
        votes = hold_votes.get(coin) or {"long": [], "short": []}
        same_n = len(votes[p["side"]])
        opp_n = len(votes["short" if p["side"] == "long" else "long"])
        if same_n == 0 or opp_n > same_n:
            exec_px = float(mid_prices.get(coin) or mark_prices.get(coin) or p.get("last_px") or 0.0)
            removed = [s for s in (p.get("supporters") or []) if s not in pool_names]
            if removed:
                reason = f"pool_change_exit({same_n}v{opp_n},removed={','.join(removed)})"
            else:
                reason = f"consensus_lost({same_n}v{opp_n})"
            close_position(state, state_path, trades_path, sid, exec_px, cfg, reason, now_ts)
        else:
            open_coins.add(coin)

    # Unified gate before placing or filling any new risk
    allow, risk_reason = can_increase_risk(state, cfg, now_ts, price_ts)
    if not allow:
        state["last_error"] = None if risk_reason == "halted" else risk_reason
        _commit(state, [], state_path, trades_path)
        return

    min_fresh = int(cfg.get("min_fresh_consensus", 2))
    min_stock = int(cfg.get("min_stock_consensus", 3))
    dip_bps = float(cfg.get("dip_bps", 10.0))
    ttl_sec = int(cfg.get("limit_ttl_sec", 1800))
    max_same_side = int(cfg.get("max_same_side_positions", 2))
    max_prof_drift = float(cfg.get("stock_max_profit_drift_pct", 5.0))
    max_loss_drift = float(cfg.get("stock_max_loss_drift_pct", -8.0))
    fresh_max_prof = float(cfg.get("fresh_max_profit_drift_pct", 3.0))
    fresh_max_loss = float(cfg.get("fresh_max_loss_drift_pct", -5.0))

    fresh_map = state.get("fresh_opens") or {}
    qualifying = {}
    filtered_stock = {}

    def calc_weighted_entry(entries_list):
        tot_w = sum(w for _, w in entries_list if w > 0)
        return (sum(px * w for px, w in entries_list if w > 0) / tot_w) if tot_w > 0 else 0.0

    def signed_drift_pct(side_s, avg_e, mark):
        if avg_e <= 0 or mark <= 0:
            return 0.0
        return ((mark - avg_e) / avg_e * 100.0) if side_s == "long" else ((avg_e - mark) / avg_e * 100.0)

    day_key = utc_now_iso()[:10]

    def _log_res_reject(coin_r, side_r, mode_r, info_r, mark_r):
        k = (day_key, coin_r, side_r, mode_r, info_r.get("reason"))
        if k not in _COST_REJECT_SEEN:
            _COST_REJECT_SEEN.add(k)
            hl_risk.record_cost_reject(BASE_DIR, {
                "code": state.get("leader_code", "HL_RESONANCE"),
                "signal_type": mode_r,
                "coin": coin_r,
                "side": side_r,
                "ref_px": info_r.get("avg_entry", 0.0),
                "exec_px": round(mark_r, 8),
                "drift_pct": info_r.get("avg_drift_pct", 0.0),
                "qualified_count": info_r.get("qualified_count", 0),
                "reason": info_r.get("reason"),
                "rule_version": cfg.get("rule_version", hl_risk.DEFAULT_RULE_VERSION),
            })

    for coin, votes in live_votes.items():
        l_sup, s_sup = votes["long"], votes["short"]
        l_n, s_n = len(l_sup), len(s_sup)
        mark_px = float(mark_prices.get(coin) or mid_prices.get(coin) or 0.0)
        l_entries_all = (votes.get("entries") or {}).get("long") or []
        s_entries_all = (votes.get("entries") or {}).get("short") or []

        f_entries = fresh_map.get(coin) or {}
        fl_sup = [nm for nm, e in f_entries.items() if e.get("side") == "long" and nm in l_sup]
        fs_sup = [nm for nm, e in f_entries.items() if e.get("side") == "short" and nm in s_sup]

        if len(fl_sup) >= min_fresh and (l_n - s_n) >= min_fresh:
            fl_set = set(fl_sup)
            fl_entries = [e for e in l_entries_all if (len(e) >= 3 and e[0] in fl_set) or len(e) == 2]
            ok_c, info_c = hl_risk.evaluate_per_supporter_cost(
                "long", fl_entries, mark_px, min_count=min_fresh, max_chase_pct=fresh_max_prof, max_adverse_pct=fresh_max_loss
            )
            if ok_c:
                qualifying[coin] = {
                    "side": "long", "count": l_n, "fresh_count": info_c["qualified_count"], "mode": "fresh",
                    "avg_entry": info_c["avg_entry"], "drift_pct": info_c["avg_drift_pct"],
                    "supporters": info_c["qualified_supporters"] or l_sup,
                    "supporter_entries": info_c["qualified_entries"],
                }
            else:
                filtered_stock[coin] = {"side": "long", "mode": "fresh", "count": l_n, "avg_entry": info_c["avg_entry"], "mark": round(mark_px, 6), "drift_pct": info_c["avg_drift_pct"], "reason": info_c["reason"]}
                _log_res_reject(coin, "long", "fresh", info_c, mark_px)
        elif len(fs_sup) >= min_fresh and (s_n - l_n) >= min_fresh:
            fs_set = set(fs_sup)
            fs_entries = [e for e in s_entries_all if (len(e) >= 3 and e[0] in fs_set) or len(e) == 2]
            ok_c, info_c = hl_risk.evaluate_per_supporter_cost(
                "short", fs_entries, mark_px, min_count=min_fresh, max_chase_pct=fresh_max_prof, max_adverse_pct=fresh_max_loss
            )
            if ok_c:
                qualifying[coin] = {
                    "side": "short", "count": s_n, "fresh_count": info_c["qualified_count"], "mode": "fresh",
                    "avg_entry": info_c["avg_entry"], "drift_pct": info_c["avg_drift_pct"],
                    "supporters": info_c["qualified_supporters"] or s_sup,
                    "supporter_entries": info_c["qualified_entries"],
                }
            else:
                filtered_stock[coin] = {"side": "short", "mode": "fresh", "count": s_n, "avg_entry": info_c["avg_entry"], "mark": round(mark_px, 6), "drift_pct": info_c["avg_drift_pct"], "reason": info_c["reason"]}
                _log_res_reject(coin, "short", "fresh", info_c, mark_px)
        elif l_n >= min_stock and (l_n - s_n) >= min_stock:
            ok_c, info_c = hl_risk.evaluate_per_supporter_cost(
                "long", l_entries_all, mark_px, min_count=min_stock, max_chase_pct=max_prof_drift, max_adverse_pct=max_loss_drift
            )
            if ok_c:
                qualifying[coin] = {
                    "side": "long", "count": info_c["qualified_count"], "fresh_count": len(fl_sup), "mode": "stock",
                    "avg_entry": info_c["avg_entry"], "drift_pct": info_c["avg_drift_pct"],
                    "supporters": info_c["qualified_supporters"] or l_sup,
                    "supporter_entries": info_c["qualified_entries"],
                }
            else:
                filtered_stock[coin] = {"side": "long", "mode": "stock", "count": l_n, "avg_entry": info_c["avg_entry"], "mark": round(mark_px, 6), "drift_pct": info_c["avg_drift_pct"], "reason": info_c["reason"]}
                _log_res_reject(coin, "long", "stock", info_c, mark_px)
        elif s_n >= min_stock and (s_n - l_n) >= min_stock:
            ok_c, info_c = hl_risk.evaluate_per_supporter_cost(
                "short", s_entries_all, mark_px, min_count=min_stock, max_chase_pct=max_prof_drift, max_adverse_pct=max_loss_drift
            )
            if ok_c:
                qualifying[coin] = {
                    "side": "short", "count": info_c["qualified_count"], "fresh_count": len(fs_sup), "mode": "stock",
                    "avg_entry": info_c["avg_entry"], "drift_pct": info_c["avg_drift_pct"],
                    "supporters": info_c["qualified_supporters"] or s_sup,
                    "supporter_entries": info_c["qualified_entries"],
                }
            else:
                filtered_stock[coin] = {"side": "short", "mode": "stock", "count": s_n, "avg_entry": info_c["avg_entry"], "mark": round(mark_px, 6), "drift_pct": info_c["avg_drift_pct"], "reason": info_c["reason"]}
                _log_res_reject(coin, "short", "stock", info_c, mark_px)

    # Update live consensus snapshot BEFORE pending fill re-verification
    state["consensus_snapshot"] = qualifying

    def sig_priority(sig):
        return (100 + int(sig.get("count", 0))) if sig.get("mode") == "fresh" else int(sig.get("count", 0))

    pending_sorted = sorted(
        list(state["pending_orders"].items()),
        key=lambda kv: (-int(kv[1].get("priority", 0)), float(kv[1].get("created_ts") or 0)),
    )
    for coin, order in pending_sorted:
        mid_px = float(mid_prices.get(coin) or 0.0)
        side = order["side"]
        if coin in open_coins or coin in cds:
            state["pending_orders"].pop(coin, None)
            continue
        if now_ts - float(order.get("created_ts") or 0) > ttl_sec:
            log(f"[RESONANCE-v2.5] LIMIT EXPIRED {coin} {side.upper()} limit={order['limit_px']:.4f}")
            state["pending_orders"].pop(coin, None)
            continue
        q = qualifying.get(coin)
        if not q or q["side"] != side:
            log(f"[RESONANCE-v2.5] LIMIT CANCELLED (consensus faded) {coin} {side.upper()}")
            state["pending_orders"].pop(coin, None)
            continue
        order["mode"] = q["mode"]
        order["priority"] = sig_priority(q)
        order["supporters"] = q["supporters"]
        order["avg_entry"] = float(q.get("avg_entry") or 0.0)
        order["supporter_entries"] = list(q.get("supporter_entries") or [])
        order["verified_at"] = float(now_ts)
        hit = (side == "long" and mid_px > 0 and mid_px <= float(order["limit_px"])) or (
            side == "short" and mid_px > 0 and mid_px >= float(order["limit_px"])
        )
        if hit:
            if fill_limit_order(state, state_path, trades_path, order, cfg, now_ts, price_ts):
                state["pending_orders"].pop(coin, None)
                open_coins.add(coin)

    ranked_signals = sorted(qualifying.items(), key=lambda kv: (-sig_priority(kv[1]), kv[0]))
    for coin, sig in ranked_signals:
        if coin in open_coins or coin in state["pending_orders"] or coin in cds:
            continue
        side = sig["side"]
        new_prio = sig_priority(sig)
        open_same = sum(1 for p in state["open_positions"].values() if p.get("side") == side)
        if open_same >= max_same_side:
            continue
        same_pendings = [(c, o) for c, o in state["pending_orders"].items() if o.get("side") == side]
        if open_same + len(same_pendings) >= max_same_side:
            if same_pendings:
                weak_coin, weak_order = min(same_pendings, key=lambda kv: int(kv[1].get("priority", 0)))
                if new_prio > int(weak_order.get("priority", 0)):
                    state["pending_orders"].pop(weak_coin, None)
                    log(f"[RESONANCE-v2.5] EVICT PENDING {weak_coin} for {coin} ({sig['mode']}, prio={new_prio})")
                else:
                    continue
            else:
                continue
        mid_px = float(mid_prices.get(coin) or 0.0)
        if mid_px <= 0:
            continue
        limit_px = mid_px * (1.0 - dip_bps / 10000.0) if side == "long" else mid_px * (1.0 + dip_bps / 10000.0)
        state["pending_orders"][coin] = {
            "coin": coin,
            "side": side,
            "mode": sig["mode"],
            "priority": new_prio,
            "trigger_px": round(mid_px, 8),
            "limit_px": round(limit_px, 8),
            "avg_entry": float(sig.get("avg_entry") or 0.0),
            "supporters": sig["supporters"],
            "supporter_entries": list(sig.get("supporter_entries") or []),
            "verified_at": float(now_ts),
            "created_ts": now_ts,
            "created_at": utc_now_iso(),
        }
        log(
            f"[RESONANCE-v2.3] NEW LIMIT ({sig['mode']},{sig['count']}人,prio={new_prio}) {coin} {side.upper()} "
            f"trigger={mid_px:.4f} -> limit={limit_px:.4f} (-{dip_bps:.0f}bp)"
        )

    state["consensus_snapshot"] = qualifying
    state["filtered_stock"] = filtered_stock
    state["skipped_baskets"] = skipped_baskets
    state["last_error"] = None
    _commit(state, [], state_path, trades_path)

    hist = {
        "ts": int(time.time() * 1000),
        "code": code,
        "source": "hyperliquid_resonance",
        "meta": {"uniqueCode": code, "nickName": state["leader_name"], "pool_size": ok_cnt - skipped_baskets},
        "capital": {"ownCapital": round(pool_eq, 2)},
        "open_count": len(state["open_positions"]),
        "pending_count": len(state["pending_orders"]),
        "margin_over_own_capital": round(pool_margin / pool_eq, 4) if pool_eq > 0 else None,
        "closed": int(state.get("wins", 0)) + int(state.get("losses", 0)),
        "stats_all": {},
    }
    atomic_write_json(hist_path, hist)


_POOL_LOCK = threading.Lock()
_POOL_BOX = {"seq": 0, "ts": 0.0, "raw": None}


def _pool_collector_loop():
    while RUNNING:
        cfg = read_json(CONFIG_PATH, {})
        poll_sec = max(15, int(cfg.get("poll_interval_sec", 30)))
        t0 = time.time()
        try:
            raw = fetch_pool_raw(cfg)
            with _POOL_LOCK:
                _POOL_BOX["seq"] += 1
                _POOL_BOX["ts"] = time.time()
                _POOL_BOX["raw"] = raw
        except Exception as e:
            log(f"Background pool collector error: {e}")
        sleep_left = max(1.0, poll_sec - (time.time() - t0))
        for _ in range(int(sleep_left)):
            if not RUNNING:
                break
            time.sleep(1.0)


def main():
    log(f"Starting hl_resonance_bot v2.3 (dir={BASE_DIR}, config={CONFIG_PATH})")
    collector = threading.Thread(target=_pool_collector_loop, name="hl-pool-collector", daemon=True)
    collector.start()

    price_fail_streak = 0
    last_consumed_seq = 0
    risk_interval_sec = 5

    while RUNNING:
        cfg = read_json(CONFIG_PATH, {})
        t0 = time.time()
        try:
            mark_prices, mid_prices, price_ts = fetch_market_prices()
            price_fail_streak = 0
        except Exception as e:
            price_fail_streak += 1
            log(f"market prices fetch error (streak={price_fail_streak}): {e}")
            if price_fail_streak == 6:
                send_feishu(f"⚠️ [HL 共振行情中断告警] ({cst_now_str()})", [f"连续 {price_fail_streak} 轮获取行情失败：{str(e)[:120]}"])
            time.sleep(risk_interval_sec)
            continue

        new_pool_raw = None
        with _POOL_LOCK:
            if _POOL_BOX["seq"] > last_consumed_seq and _POOL_BOX["raw"] is not None:
                new_pool_raw = _POOL_BOX["raw"]
                last_consumed_seq = _POOL_BOX["seq"]

        try:
            if new_pool_raw is not None:
                run_cycle(cfg, mark_prices, mid_prices, pool_raw=new_pool_raw, price_ts=price_ts)
            else:
                run_risk_tick(cfg, mark_prices, mid_prices, price_ts=price_ts)
        except Exception as e:
            log(f"Main loop error: {e}")

        sleep_left = max(1.0, risk_interval_sec - (time.time() - t0))
        for _ in range(int(sleep_left)):
            if not RUNNING:
                break
            time.sleep(1.0)
    log("hl_resonance_bot v2.3 stopped cleanly.")


if __name__ == "__main__":
    main()
