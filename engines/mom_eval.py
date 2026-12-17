#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mom_eval.py — Read-only MOM Graduation Gate, Live-Friction Discount, and BTC Benchmark Recorder.

Read-only over paper ledgers & mother pools; never mutates any bot state.
CLI:
  python3 mom_eval.py --record   # append 1 benchmark point to mom_benchmark.jsonl
  python3 mom_eval.py --dump     # print current evaluation summary JSON
"""

import math
import glob
import trade_stats
import json
import os
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = "/home/opc/okx-paper-copy"
BENCH_FILE = os.path.join(BASE_DIR, "mom_benchmark.jsonl")
CST = timezone(timedelta(hours=8))

# Graduation Gate thresholds (Paper-to-Live)
GRAD_MIN_DAYS = 30.0
GRAD_MIN_TRADES = 20
GRAD_MAX_DD_PCT = 8.0
GRAD_MIN_CALMAR = 1.5
MAX_STATE_AGE_SEC = 300.0

# Live-friction assumptions by segment
CEX_PROFIT_SHARE = 0.15       # 15% typical CEX copy-trading profit share
EXTRA_SLIP_FEE_MULT = 0.50    # +5 bps extra dynamic slippage buffer (~0.5x taker fee paid)


def _utc_now():
    return datetime.now(timezone.utc)


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _parse_iso(ts_str):
    if not ts_str:
        return None
    s = str(ts_str).strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _fetch_btc_eth_mids():
    try:
        req = urllib.request.Request(
            "https://api.hyperliquid.xyz/info",
            data=json.dumps({"type": "allMids"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "mom-eval/1.0", "Connection": "close"},
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            mids = json.loads(r.read().decode("utf-8")) or {}
        btc = float(mids.get("BTC") or 0.0)
        eth = float(mids.get("ETH") or 0.0)
        return btc, eth
    except Exception:
        return 0.0, 0.0


def _collect_all_active_books():
    """Return (books: list[dict], pools: dict) across CEX, HL Single, HL Resonance, HL Vault."""
    ret = set(_read_json(os.path.join(BASE_DIR, "retired_leaders.json"), []) or [])
    okx_pool = _read_json(os.path.join(BASE_DIR, "okx_pool.json"), {}) or {}
    hl_cfg = _read_json(os.path.join(BASE_DIR, "hl_leaders.json"), {}) or {}
    v_cfg = _read_json(os.path.join(BASE_DIR, "hl_vault_config.json"), {}) or {}

    books = []

    # 1. CEX active books
    cex_active_eq = 0.0
    active_codes = {s["leader_code"] for s in okx_pool.get("slots", []) if s.get("status") == "ACTIVE" and s.get("leader_code")}
    for p in sorted(glob.glob(os.path.join(BASE_DIR, "state_*.json"))):
        st = _read_json(p, {})
        code = str(st.get("leader_code") or "")
        if not code or code.startswith("HL_") or code in ret or code not in active_codes:
            continue
        eq = float(st["last_equity"] if st.get("last_equity") is not None else st.get("initial_capital") or 1000.0)
        cex_active_eq += eq
        books.append({"group": "CEX", "code": code, "state": st})

    # 2. HL Single + HL Resonance from SQLite
    hl_active_eq = 0.0
    res_eq = 1000.0
    db_path = os.path.join(BASE_DIR, "hl_ledger.db")
    conn = sqlite3.connect(db_path) if os.path.exists(db_path) else None
    try:
        for l in (hl_cfg.get("leaders") or []):
            if l.get("status") == "retired":
                continue
            code = l.get("code")
            st = None
            if conn:
                row = conn.execute("SELECT state_json FROM ledger_states WHERE code=?", (code,)).fetchone()
                if row:
                    st = json.loads(row[0])
            if not st:
                st = _read_json(os.path.join(BASE_DIR, f"state_{code}.json"), {})
            if not st:
                continue
            eq = float(st["last_equity"] if st.get("last_equity") is not None else l.get("initial_capital") or 1000.0)
            hl_active_eq += eq
            books.append({"group": "HL单人", "code": code, "state": st, "meta": l})

        res_st = None
        if conn:
            row = conn.execute("SELECT state_json FROM ledger_states WHERE code='HL_RESONANCE'").fetchone()
            if row:
                res_st = json.loads(row[0])
        if not res_st:
            res_st = _read_json(os.path.join(BASE_DIR, "state_HL_RESONANCE.json"), {})
        if res_st:
            res_eq = float(res_st["last_equity"] if res_st.get("last_equity") is not None else 1000.0)
            books.append({"group": "HL共振", "code": "HL_RESONANCE", "state": res_st})
    finally:
        if conn:
            conn.close()

    # 3. HL Vault Paper
    vault_active_eq = 0.0
    for v in (v_cfg.get("vaults") or []):
        code = v.get("code")
        st = _read_json(os.path.join(BASE_DIR, f"state_{code}.json"), {})
        if not st:
            continue
        eq = float(st["last_equity"] if st.get("last_equity") is not None else v.get("initial_capital") or 1000.0)
        vault_active_eq += eq
        books.append({"group": "HL金库", "code": code, "state": st, "meta": v})

    cex_cash = round(float(okx_pool.get("pool_cash") or 0.0), 2)
    hl_cash = round(float(hl_cfg.get("pool_cash") or 0.0), 2)
    vlt_cash = round(float(v_cfg.get("pool_cash") or 0.0), 2)

    cex_fixed = float(okx_pool.get("total_fixed_capital") or 6000.0)
    hl_fixed = float(hl_cfg.get("total_fixed_capital") or 6000.0)
    vlt_fixed = float(v_cfg.get("total_fixed_capital") or 6000.0)
    res_fixed = 1000.0

    pools = {
        "cex_eq": round(cex_active_eq + cex_cash, 2),
        "cex_cash": cex_cash,
        "cex_fixed": cex_fixed,
        "hl_eq": round(hl_active_eq + hl_cash, 2),
        "hl_cash": hl_cash,
        "hl_fixed": hl_fixed,
        "res_eq": round(res_eq, 2),
        "res_fixed": res_fixed,
        "vault_eq": round(vault_active_eq + vlt_cash, 2),
        "vault_cash": vlt_cash,
        "vault_fixed": vlt_fixed,
        "total_eq": round(cex_active_eq + cex_cash + hl_active_eq + hl_cash + res_eq + vault_active_eq + vlt_cash, 2),
        "total_fixed": round(cex_fixed + hl_fixed + res_fixed + vlt_fixed, 2),
        "total_cash": round(cex_cash + hl_cash + vlt_cash, 2),
    }
    return books, pools


def evaluate_book(item, now_utc):
    grp = item["group"]
    code = item["code"]
    st = item["state"]
    meta = item.get("meta") or {}

    name = st.get("leader_name") or meta.get("name") or code
    init_cap = float(st.get("initial_capital") or meta.get("initial_capital") or 1000.0)
    eq = float(st["last_equity"] if st.get("last_equity") is not None else init_cap)
    peak = float(st.get("peak_equity") or max(init_cap, eq))
    max_dd = float(st.get("max_drawdown_pct") or 0.0)
    cur_dd = ((peak - eq) / peak * 100.0) if peak > 0 else 0.0
    eff_dd = round(max(max_dd, cur_dd), 2)

    rows = trade_stats.load(os.path.join(BASE_DIR, f"trades_{code}.jsonl"))
    stats = trade_stats.summary(rows)
    n_closed = stats["n_closed"]
    pending = int(st.get("funding_pending", 0))
    total_fees = float(st.get("total_fees") or 0.0)
    halted = bool(st.get("halted", False))

    started_dt = _parse_iso(st.get("started_at") or meta.get("added_at"))
    days = round(max(0.0, (now_utc - started_dt).total_seconds() / 86400.0), 1) if started_dt else 0.0

    term_pnl = eq - init_cap
    term_roi_pct = (term_pnl / init_cap * 100.0) if init_cap > 0 else 0.0

    # Live-friction discount by segment
    is_hlp = ("HLP" in str(name).upper()) or bool(meta.get("pinned"))
    if grp == "CEX":
        ps_rate = CEX_PROFIT_SHARE
        slip_buf = total_fees * EXTRA_SLIP_FEE_MULT
        lock_note = "15%分成+滑点"
    elif grp == "HL金库":
        ps_rate = 0.0  # hl_vault_monitor already reports net equity
        slip_buf = 0.0
        lock_note = "0%费·4天锁" if is_hlp else "已扣分成·1天锁"
    else:
        ps_rate = 0.0
        slip_buf = total_fees * EXTRA_SLIP_FEE_MULT
        lock_note = "0%分成+滑点"

    profit_share = max(0.0, term_pnl) * ps_rate
    friction = profit_share + slip_buf
    live_adj_pnl = term_pnl - friction
    live_adj_roi = (live_adj_pnl / init_cap * 100.0) if init_cap > 0 else 0.0

    # Annualize consistently so crossing the minimum evaluation window cannot jump the score.
    growth = 1.0 + live_adj_roi / 100.0
    if days > 0 and init_cap > 0 and growth > 0:
        log_growth = math.log(growth) * 365.0 / days
        annualized_roi = math.expm1(max(-20.0, min(20.0, log_growth))) * 100.0
    elif growth <= 0:
        annualized_roi = -100.0
    else:
        annualized_roi = live_adj_roi
    calmar = round(annualized_roi / max(eff_dd, 1.0), 2)

    # Graduation Gate evaluation
    is_vault = (grp == "HL金库")
    checks_fail = []
    checks_wait = []
    if halted:
        checks_fail.append("已熔断")
    if eff_dd > GRAD_MAX_DD_PCT:
        checks_fail.append(f"回撤{eff_dd:.1f}%>{GRAD_MAX_DD_PCT:.0f}%")
    if days >= 14.0 and live_adj_roi <= -3.0:
        checks_fail.append(f"折实盘{live_adj_roi:+.1f}%≤-3%")

    if pending:
        checks_wait.append(f"资金费待核 {pending} 个时段")
    if st.get("last_error") or st.get("stale") or st.get("lifecycle_status") == "draining":
        checks_wait.append("数据异常或只减仓")
    last_seen = _parse_iso(st.get("last_poll_at") or st.get("updated_at") or meta.get("updated_at"))
    if last_seen is None:
        checks_wait.append("缺少有效数据时间戳")
    else:
        age_sec = (now_utc - last_seen).total_seconds()
        if age_sec > MAX_STATE_AGE_SEC or age_sec < -60.0:
            checks_wait.append(f"数据过期({age_sec:.0f}秒)")
    if days < GRAD_MIN_DAYS:
        checks_wait.append(f"{days:.1f}/{GRAD_MIN_DAYS:.0f}天")
    if (not is_vault) and n_closed < GRAD_MIN_TRADES:
        checks_wait.append(f"{n_closed}/{GRAD_MIN_TRADES}笔")
    if live_adj_pnl <= 0:
        checks_wait.append("未盈利")
    if calmar < GRAD_MIN_CALMAR:
        checks_wait.append(f"Calmar {calmar:.2f}<{GRAD_MIN_CALMAR:.1f}")

    if checks_fail:
        grad_status = "fail"
        grad_label = "🔴 未过线"
        grad_note = " · ".join(checks_fail)
    elif not checks_wait:
        grad_status = "ready"
        grad_label = "🟢 可实盘"
        grad_note = "全部指标达标"
    else:
        grad_status = "eval"
        grad_label = "🟡 考核中"
        grad_note = " · ".join(checks_wait[:3])

    return {
        "group": grp,
        "code": code,
        "name": name,
        "init_cap": round(init_cap, 2),
        "eq": round(eq, 2),
        "term_pnl": round(term_pnl, 2),
        "term_roi_pct": round(term_roi_pct, 2),
        "profit_share": round(profit_share, 2),
        "slip_buf": round(slip_buf, 2),
        "friction": round(friction, 2),
        "live_adj_pnl": round(live_adj_pnl, 2),
        "live_adj_roi_pct": round(live_adj_roi, 2),
        "lock_note": lock_note,
        "days": days,
        **stats,
        "funding_pending": pending,
        "max_dd_pct": eff_dd,
        "calmar": calmar,
        "halted": halted,
        "grad_status": grad_status,
        "grad_label": grad_label,
        "grad_note": grad_note,
    }


def _load_benchmark_series(limit=240):
    if not os.path.exists(BENCH_FILE):
        return []
    rows = []
    try:
        with open(BENCH_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return []
    return rows[-limit:]


def record_benchmark_point():
    now_utc = _utc_now()
    books, pools = _collect_all_active_books()
    evals = [evaluate_book(b, now_utc) for b in books]
    tot_friction = round(sum(x["friction"] for x in evals), 2)
    live_adj_tot_eq = round(pools["total_eq"] - tot_friction, 2)
    btc_px, eth_px = _fetch_btc_eth_mids()
    pt = {
        "ts": int(now_utc.timestamp()),
        "iso": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cst": now_utc.astimezone(CST).strftime("%m-%d %H:%M"),
        "btc_px": round(btc_px, 2),
        "eth_px": round(eth_px, 2),
        "total_eq": pools["total_eq"],
        "live_adj_eq": live_adj_tot_eq,
        "cex_eq": pools["cex_eq"],
        "hl_eq": pools["hl_eq"],
        "vault_eq": pools["vault_eq"],
        "total_fixed": pools["total_fixed"],
    }
    with open(BENCH_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(pt, ensure_ascii=False) + "\n")
    return pt


def exposure(books):
    # Vault mappings are truncated to the five largest holdings. Exclude them.
    gross, net, cex = 0., 0., {}
    by_asset = {}
    for b in books:
        if b["group"] == "HL金库":
            continue
        for p in b["state"].get("open_positions", {}).values():
            n = abs(float(p.get("notional") or 0))
            asset = str(p.get("inst_id") or "?").replace("-USDT-SWAP", "")
            signed = n if p.get("side") == "long" else -n
            gross += n
            net += signed
            by_asset[asset] = by_asset.get(asset, 0) + signed
            if b["group"] == "CEX":
                cex[b["code"]] = cex.get(b["code"], 0) + n
    top = max(cex, key=cex.get) if cex else None
    return dict(gross=round(gross, 2), net=round(net, 2),
                by_asset={k:round(v, 2) for k,v in by_asset.items()},
                largest_cex=top, largest_cex_pct=round(cex[top] / sum(cex.values()) * 100, 1) if sum(cex.values()) else 0)


def build_eval_snapshot():
    now_utc = _utc_now()
    books, pools = _collect_all_active_books()
    evals = [evaluate_book(b, now_utc) for b in books]
    evals.sort(key=lambda x: ({"ready": 0, "eval": 1, "fail": 2}.get(x["grad_status"], 9), -x["live_adj_roi_pct"]))

    tot_ps = round(sum(x["profit_share"] for x in evals), 2)
    tot_slip = round(sum(x["slip_buf"] for x in evals), 2)
    tot_friction = round(tot_ps + tot_slip, 2)
    live_adj_tot_eq = round(pools["total_eq"] - tot_friction, 2)
    paper_pnl = round(pools["total_eq"] - pools["total_fixed"], 2)
    live_adj_pnl = round(live_adj_tot_eq - pools["total_fixed"], 2)

    counts = {
        "ready": sum(1 for x in evals if x["grad_status"] == "ready"),
        "eval": sum(1 for x in evals if x["grad_status"] == "eval"),
        "fail": sum(1 for x in evals if x["grad_status"] == "fail"),
    }

    series = _load_benchmark_series(240)
    norm_series = []
    alpha_vs_btc_pct = 0.0
    btc_chg_pct = 0.0
    mom_chg_pct = 0.0
    if series:
        b0_eq = float(series[0].get("total_eq") or 19000.0)
        b0_live = float(series[0].get("live_adj_eq") or b0_eq)
        b0_btc = float(series[0].get("btc_px") or 0.0)
        for pt in series:
            eq_i = (float(pt.get("total_eq") or b0_eq) / b0_eq * 100.0) if b0_eq > 0 else 100.0
            lv_i = (float(pt.get("live_adj_eq") or b0_live) / b0_eq * 100.0) if b0_eq > 0 else 100.0
            btc_p = float(pt.get("btc_px") or 0.0)
            btc_i = (btc_p / b0_btc * 100.0) if (b0_btc > 0 and btc_p > 0) else 100.0
            norm_series.append({
                "cst": pt.get("cst") or "",
                "mom": round(eq_i, 3),
                "live": round(lv_i, 3),
                "btc": round(btc_i, 3),
                "btc_px": btc_p,
                "total_eq": pt.get("total_eq"),
            })
        if norm_series:
            mom_chg_pct = round(norm_series[-1]["mom"] - 100.0, 2)
            btc_chg_pct = round(norm_series[-1]["btc"] - 100.0, 2)
            alpha_vs_btc_pct = round(mom_chg_pct - btc_chg_pct, 2)

    return {
        "updated_at": now_utc.astimezone(CST).strftime("%Y-%m-%d %H:%M:%S CST"),
        "gates": {
            "min_days": GRAD_MIN_DAYS,
            "min_trades": GRAD_MIN_TRADES,
            "max_dd_pct": GRAD_MAX_DD_PCT,
            "min_calmar": GRAD_MIN_CALMAR,
        },
        "summary": {
            "total_fixed": pools["total_fixed"],
            "paper_eq": pools["total_eq"],
            "funding_pending": sum(e["funding_pending"] for e in evals),
            "funding_books": sum(e["funding_pending"] > 0 for e in evals),
            "exposure": exposure(books),
            "paper_pnl": paper_pnl,
            "paper_roi_pct": round(paper_pnl / pools["total_fixed"] * 100.0, 2) if pools["total_fixed"] > 0 else 0.0,
            "profit_share_usd": tot_ps,
            "slip_buffer_usd": tot_slip,
            "total_friction_usd": tot_friction,
            "live_adj_eq": live_adj_tot_eq,
            "live_adj_pnl": live_adj_pnl,
            "live_adj_roi_pct": round(live_adj_pnl / pools["total_fixed"] * 100.0, 2) if pools["total_fixed"] > 0 else 0.0,
            "counts": counts,
            "mom_chg_pct": mom_chg_pct,
            "btc_chg_pct": btc_chg_pct,
            "alpha_vs_btc_pct": alpha_vs_btc_pct,
            "bench_points": len(norm_series),
        },
        "series": norm_series,
        "seats": evals,
    }


if __name__ == "__main__":
    if "--record" in sys.argv:
        pt = record_benchmark_point()
        print("RECORDED:", json.dumps(pt, ensure_ascii=False))
    else:
        snap = build_eval_snapshot()
        print(json.dumps(snap, ensure_ascii=False, indent=2))
