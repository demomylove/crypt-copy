#!/usr/bin/env python3
"""Hyperliquid Vault Screener & 3-Vault 1000U Paper Trading Engine (sjc)."""
import concurrent.futures
import contextlib
import fcntl
import json
import math
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

BASE_DIR = "/home/opc/okx-paper-copy"
RANK_FILE = os.path.join(BASE_DIR, "hl_vault_rank.json")
CONFIG_FILE = os.path.join(BASE_DIR, "hl_vault_config.json")
PROBATION_RATIO = 0.75
SINGLE_SLOT_CAP_RATIO = 0.25
STATS_URL = "https://stats-data.hyperliquid.xyz/Mainnet/vaults"
INFO_URL = "https://api.hyperliquid.xyz/info"
UA = "Mozilla/5.0"

DEFAULT_VAULTS = [
    {
        "code": "HL_VAULT_1",
        "name": "[HL金库] Cold Process",
        "vault_name": "Cold Process",
        "address": "0xc3b1bf1f1e6fb8161ef4dc2f34e2c56f70b94b11",
        "initial_capital": 1000.0,
    },
    {
        "code": "HL_VAULT_2",
        "name": "[HL金库] FuturAI-Medium",
        "vault_name": "FuturAI Labs - High Sharpe, Medium",
        "address": "0x53375ca9a649f337d83d0834fec0db97640a2a06",
        "initial_capital": 1000.0,
    },
    {
        "code": "HL_VAULT_3",
        "name": "[HL金库] +convexity",
        "vault_name": "+convexity",
        "address": "0x5661a070eb13c7c55ac3210b2447d4bea426cbf5",
        "initial_capital": 1000.0,
    },
]


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextlib.contextmanager
def _vault_lock():
    lock_path = os.path.join(BASE_DIR, ".hl_vault.lock")
    with open(lock_path, "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def http_get_json(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def http_post_json(url, payload, timeout=15, retries=3):
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            data=body,
            headers={"User-Agent": UA, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries - 1:
                time.sleep(1.5 * (2 ** attempt))
                continue
            raise


def calc_series_metrics(pnl_hist, val_hist):
    """Return (cum_ret, max_dd, sharpe, wealth_index)."""
    if not pnl_hist or not val_hist or len(pnl_hist) < 2:
        return None, None, None, 1.0
    val_map = {int(ts): float(v) for ts, v in val_hist}
    pts = []
    for ts, p in pnl_hist:
        t = int(ts)
        if t in val_map:
            pts.append((t, float(p), val_map[t]))
    if len(pts) < 2:
        return None, None, None, 1.0
    pts.sort(key=lambda x: x[0])

    wealth = 1.0
    peak = 1.0
    max_dd = 0.0
    rets = []
    for i in range(1, len(pts)):
        dpnl = pts[i][1] - pts[i - 1][1]
        base = pts[i - 1][2]
        if base <= 100:
            continue
        r = max(-0.99, min(dpnl / base, 5.0))
        rets.append(r)
        wealth *= (1.0 + r)
        if wealth > peak:
            peak = wealth
        dd = (peak - wealth) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

    cum_ret = wealth - 1.0
    if len(rets) < 4:
        return cum_ret, max_dd, 0.0, wealth
    mean_r = sum(rets) / len(rets)
    var = sum((x - mean_r) ** 2 for x in rets) / max(len(rets) - 1, 1)
    std_r = math.sqrt(var)
    dt_days = max((pts[-1][0] - pts[0][0]) / 86400000.0, 1.0)
    periods_per_year = (len(rets) / dt_days) * 365.0
    sharpe = (mean_r / std_r) * math.sqrt(periods_per_year) if std_r > 1e-9 else 0.0
    return cum_ret, max_dd, sharpe, wealth


def calc_vault_score_100(v):
    """v2 Unified 100-point Vault Quality Score:
    - Age-discounted Calmar (25): discounts <90d vaults to prevent CAGR compounding distortion
    - Historical Sharpe (18): 3.5 = full
    - Historical Drawdown Control (22): 3% floor -> 40% zero
    - TVL Capacity Scale (15): $50K -> $5M log ramp
    - Longevity (10): 365d = full
    - Recent 30d Momentum Consistency (10): rewards live positive 30d return
    """
    age = max(float(v.get("age_days") or 1.0), 1.0)
    age_fac = min(age / 90.0, 1.0)
    cal = max(float(v.get("all_calmar") or 0.0), 0.0)
    eff_cal = cal * (0.5 + 0.5 * age_fac)
    cal_pts = min(eff_cal / 15.0, 1.0) * 25.0

    sh = max(float(v.get("a_sharpe") or 0.0), 0.0)
    sh_pts = min(sh / 3.5, 1.0) * 18.0

    dd_pct = max(float(v.get("a_dd") if v.get("a_dd") is not None else 0.45) * 100.0, 3.0)
    dd_pts = max(0.0, 1.0 - min(dd_pct, 40.0) / 40.0) * 22.0

    tvl = max(float(v.get("tvl") or 0.0), 0.0)
    if tvl < 50000.0:
        tvl_pts = (tvl / 50000.0) * 3.0
    else:
        lo_t, hi_t = math.log10(50000.0), math.log10(5000000.0)
        tvl_pts = 3.0 + min((math.log10(tvl) - lo_t) / (hi_t - lo_t), 1.0) * 12.0

    age_pts = min(age / 365.0, 1.0) * 10.0

    m_ret = v.get("m_ret")
    if m_ret is None:
        mom_pts = 4.0
    else:
        mp = float(m_ret) * 100.0
        if mp >= 0.0:
            mom_pts = 5.0 + min(mp / 20.0, 1.0) * 5.0
        else:
            mom_pts = max(0.0, 4.0 + mp / 10.0 * 4.0)

    sc = round(max(0.0, min(cal_pts + sh_pts + dd_pts + tvl_pts + age_pts + mom_pts, 100.0)), 1)
    if sc >= 78.0 and tvl >= 200000.0 and dd_pct <= 25.0:
        tr = "S"
    elif sc >= 65.0 and dd_pct <= 32.0:
        tr = "A"
    elif sc >= 50.0:
        tr = "B"
    else:
        tr = "C"
    return sc, tr


def enrich_vault(v):
    addr = v["address"]
    time.sleep(0.6)
    try:
        details = http_post_json(INFO_URL, {"type": "vaultDetails", "vaultAddress": addr})
        state = http_post_json(INFO_URL, {"type": "clearinghouseState", "user": addr})
    except Exception as e:
        return {**v, "error": str(e)}

    if not isinstance(details, dict):
        return {**v, "error": "empty details"}

    allow_dep = bool(details.get("allowDeposits", False))
    leader_frac = float(details.get("leaderFraction") or 0.0)
    commission = float(details.get("leaderCommission") or 0.1)

    port = {k: d for k, d in (details.get("portfolio") or [])}
    m_ret, m_dd, m_sharpe, _ = (None, None, None, 1.0)
    a_ret, a_dd, a_sharpe, a_wealth = (None, None, None, 1.0)
    if "month" in port:
        m_ret, m_dd, m_sharpe, _ = calc_series_metrics(
            port["month"].get("pnlHistory"), port["month"].get("accountValueHistory")
        )
    if "allTime" in port:
        a_ret, a_dd, a_sharpe, a_wealth = calc_series_metrics(
            port["allTime"].get("pnlHistory"), port["allTime"].get("accountValueHistory")
        )

    age = max(float(v.get("age_days") or 1.0), 1.0)
    a_ret_val = a_ret if a_ret is not None else 0.0
    cagr = ((1.0 + a_ret_val) ** (365.0 / age) - 1.0) if (1.0 + a_ret_val) > 0 else -1.0
    all_calmar = cagr / max(a_dd if a_dd is not None else 1.0, 0.01)

    ms = (state or {}).get("marginSummary") or {}
    acct_val = float(ms.get("accountValue") or 0.0)
    ntl_pos = float(ms.get("totalNtlPos") or 0.0)
    lev = ntl_pos / acct_val if acct_val > 0 else 0.0

    upnl = 0.0
    pos_list = []
    for ap in (state or {}).get("assetPositions") or []:
        p = ap.get("position") or {}
        szi = float(p.get("szi") or 0.0)
        if abs(szi) > 0:
            up = float(p.get("unrealizedPnl") or 0.0)
            upnl += up
            pos_val = abs(float(p.get("positionValue") or 0.0))
            pos_list.append({
                "coin": p.get("coin", ""),
                "side": "long" if szi > 0 else "short",
                "val": round(pos_val, 2),
                "upnl": round(up, 2),
            })
    pos_list.sort(key=lambda x: -x["val"])
    upnl_pct = (upnl / acct_val) if acct_val > 0 else 0.0

    return {
        **v,
        "allow_dep": allow_dep,
        "leader_frac": round(leader_frac, 4),
        "commission": round(commission, 4),
        "m_ret": round(m_ret, 4) if m_ret is not None else None,
        "m_dd": round(m_dd, 4) if m_dd is not None else None,
        "m_sharpe": round(m_sharpe, 2) if m_sharpe is not None else None,
        "a_ret": round(a_ret_val, 4),
        "cagr": round(cagr, 4),
        "a_dd": round(a_dd, 4) if a_dd is not None else None,
        "all_calmar": round(all_calmar, 2),
        "a_sharpe": round(a_sharpe, 2) if a_sharpe is not None else None,
        "a_wealth": round(a_wealth, 6),
        "lev": round(lev, 2),
        "upnl_pct": round(upnl_pct, 4),
        "pos_count": len(pos_list),
        "top_positions": pos_list[:3],
        "pos_coins": [x["coin"] for x in pos_list[:5]],
    }


def scan_vault_rankings():
    now_ms = int(time.time() * 1000)
    raw = http_get_json(STATS_URL, timeout=30)
    candidates = []
    for item in raw:
        s = item.get("summary") or {}
        if s.get("isClosed"):
            continue
        rel = s.get("relationship") or {}
        if rel.get("type") == "child":
            continue
        tvl = float(s.get("tvl") or 0.0)
        created = int(s.get("createTimeMillis") or 0)
        age_days = (now_ms - created) / 86400000.0 if created > 0 else 0.0
        apr = float(item.get("apr") or 0.0)
        if tvl < 50000 or age_days < 30 or apr <= 0:
            continue
        pnls = {k: v for k, v in (item.get("pnls") or [])}
        m_series = pnls.get("month") or []
        m_pnl_last = float(m_series[-1]) if m_series else 0.0
        if m_pnl_last <= 0:
            continue
        candidates.append({
            "name": s.get("name", ""),
            "address": s.get("vaultAddress", ""),
            "tvl": round(tvl, 2),
            "age_days": round(age_days, 1),
            "apr": round(apr, 4),
            "m_pnl": round(m_pnl_last, 2),
        })

    candidates.sort(key=lambda x: x["tvl"], reverse=True)
    enriched = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        for res in ex.map(enrich_vault, candidates[:60]):
            if "error" not in res:
                enriched.append(res)

    passed = []
    for v in enriched:
        if not v["allow_dep"]:
            continue
        is_hlp = "hyperliquidity provider" in v["name"].lower() or "(hlp)" in v["name"].lower()
        if not is_hlp and v["leader_frac"] < 0.05:
            continue
        m_dd = v["m_dd"] if v["m_dd"] is not None else 1.0
        a_dd = v["a_dd"] if v["a_dd"] is not None else 1.0
        if m_dd > 0.30 or a_dd > 0.45:
            continue
        sc, tr = calc_vault_score_100(v)
        v["vault_score"] = sc
        v["vault_tier"] = tr
        passed.append(v)

    passed.sort(key=lambda x: (x.get("vault_score", 0.0), x.get("all_calmar", -999)), reverse=True)
    out = {
        "updated_at": utc_now(),
        "total_scanned": len(raw),
        "pre_filtered": len(candidates),
        "passed_count": len(passed),
        "vaults": passed[:30],
    }
    if len(candidates) >= 5 and len(enriched) < max(3, len(candidates) // 2):
        print(f"[{utc_now()}] rank scan skipped overwrite (rate limited): enriched={len(enriched)}/{len(candidates)}", flush=True)
        return out
    atomic_write_json(RANK_FILE, out)
    print(f"[{utc_now()}] rank scan ok: total={len(raw)} pre={len(candidates)} passed={len(passed)}", flush=True)
    return out


def ensure_config():
    cfg = read_json(CONFIG_FILE, None)
    if not cfg or not isinstance(cfg.get("vaults"), list) or not cfg["vaults"]:
        cfg = {"vaults": DEFAULT_VAULTS}
        atomic_write_json(CONFIG_FILE, cfg)
    return cfg


def update_paper_vaults():
    cfg = ensure_config()
    for vc in cfg["vaults"]:
        code = vc["code"]
        addr = vc["address"]
        init_cap = float(vc.get("initial_capital") or 1000.0)
        st_path = os.path.join(BASE_DIR, f"state_{code}.json")
        st = read_json(st_path, {})

        time.sleep(1.5)
        try:
            details = http_post_json(INFO_URL, {"type": "vaultDetails", "vaultAddress": addr})
            time.sleep(0.5)
            state = http_post_json(INFO_URL, {"type": "clearinghouseState", "user": addr})
        except Exception as e:
            print(f"[{utc_now()}] update {code} failed: {e}", flush=True)
            continue

        if not isinstance(details, dict):
            continue

        port = {k: d for k, d in (details.get("portfolio") or [])}
        all_t = port.get("allTime") if isinstance(port.get("allTime"), dict) else None
        if not all_t or not (all_t.get("accountValueHistory") or []):
            if st:
                st["stale"] = True
                st["stale_reason"] = "missing_portfolio_allTime"
                with _vault_lock():
                    atomic_write_json(st_path, st)
            continue
        a_ret, a_dd, a_sharpe, wealth_now = calc_series_metrics(
            all_t.get("pnlHistory"), all_t.get("accountValueHistory")
        )
        ms = (state or {}).get("marginSummary") or {}
        live_av = float(ms.get("accountValue") or 0.0)
        _raw_comm = details.get("leaderCommission")
        commission = float(_raw_comm) if _raw_comm is not None else 0.1

        if not st or "entry_wealth" not in st or str(st.get("vault_address") or "").lower() != str(addr).lower():
            st = {
                "source": "hyperliquid_vault",
                "version": 1.0,
                "leader_code": code,
                "leader_name": vc["name"],
                "vault_name": vc.get("vault_name") or details.get("name") or vc["name"],
                "vault_address": addr,
                "started_at": utc_now(),
                "initial_capital": init_cap,
                "original_slot_capital": init_cap,
                "entry_wealth": round(wealth_now, 8),
                "entry_tvl": round(live_av, 2),
                "commission_rate": commission,
                "cash_balance": init_cap,
                "last_equity": init_cap,
                "peak_equity": init_cap,
                "max_drawdown_pct": 0.0,
                "total_realized_pnl": 0.0,
                "total_fees": 0.0,
                "wins": 0,
                "losses": 0,
                "open_positions": {},
            }

        entry_w = float(st.get("entry_wealth") or 1.0)
        gross_ratio = (wealth_now / entry_w) if entry_w > 0 else 1.0
        gross_eq = init_cap * gross_ratio
        # Apply 10% leader commission on net profit above initial capital
        profit = max(0.0, gross_eq - init_cap)
        fee = profit * commission
        net_eq = round(gross_eq - fee, 2)

        peak = max(float(st.get("peak_equity") or init_cap), net_eq)
        dd_pct = round((peak - net_eq) / peak * 100.0, 2) if peak > 0 else 0.0
        max_dd_pct = max(float(st.get("max_drawdown_pct") or 0.0), dd_pct)

        # Map live vault positions proportionally into paper open_positions (top 5 by notional)
        scale = (net_eq / live_av) if live_av > 100 else 0.0
        open_pos = {}
        raw_pos = []
        for ap in (state or {}).get("assetPositions") or []:
            p = ap.get("position") or {}
            szi = float(p.get("szi") or 0.0)
            if abs(szi) <= 0:
                continue
            pval = abs(float(p.get("positionValue") or 0.0))
            raw_pos.append((pval, p))
        raw_pos.sort(key=lambda x: -x[0])

        prev_pos = st.get("open_positions") or {}
        total_margin = 0.0
        total_upl = 0.0
        for _, p in raw_pos[:5]:
            coin = p.get("coin", "")
            szi = float(p.get("szi") or 0.0)
            side = "long" if szi > 0 else "short"
            raw_val = abs(float(p.get("positionValue") or 0.0))
            mark_px = (raw_val / abs(szi)) if abs(szi) > 0 else float(p.get("entryPx") or 0.0)
            pos_key = f"{coin}_{side}"
            prev = prev_pos.get(pos_key) or {}
            # Use the mark price when our paper vault first entered this position
            my_entry_px = float(prev.get("entry_px") or mark_px)
            pos_val = raw_val * scale
            margin_used = float(p.get("marginUsed") or 0.0) * scale
            my_szi = szi * scale
            upl = (mark_px - my_entry_px) * my_szi
            lev_obj = p.get("leverage") or {}
            lev_val = float(lev_obj.get("value") or (pos_val / margin_used if margin_used > 0 else 1.0))
            total_margin += margin_used
            total_upl += upl
            open_pos[pos_key] = {
                "inst_id": f"{coin}-USD",
                "side": side,
                "lever": round(lev_val, 1),
                "margin": round(margin_used, 2),
                "notional": round(pos_val, 2),
                "entry_px": round(my_entry_px, 6),
                "last_upl": round(upl, 2),
                "leader_pct": round((pos_val / max(net_eq, 1.0)) * 100.0, 1),
            }

        st["leader_name"] = vc["name"]
        st["last_equity"] = net_eq
        st["cash_balance"] = round(max(0.0, net_eq - total_margin), 2)
        st["peak_equity"] = round(peak, 2)
        st["max_drawdown_pct"] = round(max_dd_pct, 2)
        st["total_fees"] = round(fee, 4)
        st["total_realized_pnl"] = round(net_eq - init_cap - total_upl, 2)
        st["open_positions"] = open_pos
        st["vault_tvl"] = round(live_av, 2)
        st["vault_pos_count"] = len(raw_pos)
        st["vault_apr"] = round(float(details.get("apr") or 0.0) * 100.0, 1)
        st["vault_leader_frac"] = round(float(details.get("leaderFraction") or 0.0) * 100.0, 1)
        st["vault_allow_dep"] = bool(details.get("allowDeposits", True))
        if "month" in port:
            m_ret_v, m_dd_v, _, _ = calc_series_metrics(
                port["month"].get("pnlHistory"), port["month"].get("accountValueHistory")
            )
            st["vault_m_ret"] = round(m_ret_v * 100.0, 2)
            st["vault_m_dd"] = round(m_dd_v * 100.0, 2)
        st["commission_rate"] = commission
        st["vault_leader_address"] = str(details.get("leader") or "")
        st["last_wealth"] = round(wealth_now, 8)
        st["stale"] = False
        st.pop("stale_reason", None)
        st["updated_at"] = utc_now()
        with _vault_lock():
            _live_cfg = ensure_config()
            _cur_vc = next((x for x in (_live_cfg.get("vaults") or []) if x.get("code") == code), None)
            if _cur_vc and str(_cur_vc.get("address") or "").lower() == str(addr).lower():
                atomic_write_json(st_path, st)

        # Keep an empty or nav-point trades file if absent so _perf_stats works cleanly
        tr_path = os.path.join(BASE_DIR, f"trades_{code}.jsonl")
        if not os.path.exists(tr_path):
            open(tr_path, "a", encoding="utf-8").close()

    with _vault_lock():
        _cfg = ensure_config()
        _vs = _cfg.get("vaults") or []
        _pc = round(float(_cfg.get("pool_cash") or 0.0), 2)
        _eqs = {}
        for _v in _vs:
            _c = _v["code"]
            _s = read_json(os.path.join(BASE_DIR, f"state_{_c}.json"), {})
            _eqs[_c] = float(_s["last_equity"]) if (_s and _s.get("last_equity") is not None) else float(_v.get("initial_capital") if _v.get("initial_capital") is not None else 1000.0)
        _nav = sum(_eqs.values()) + _pc
        _cap_lim = round(_nav * SINGLE_SLOT_CAP_RATIO, 2)
        _cfg_dirty = False
        for _v in _vs:
            _c = _v["code"]
            if _c in PINNED_VAULT_CODES:
                continue
            _cur_eq = _eqs.get(_c, 0.0)
            if _cur_eq > _cap_lim * 1.02:
                _skim = round(_cur_eq - _cap_lim, 2)
                if _skim >= 10.0:
                    _sp = os.path.join(BASE_DIR, f"state_{_c}.json")
                    _s = read_json(_sp, {})
                    if _s and not _s.get("stale") and _s.get("last_wealth"):
                        _s["initial_capital"] = round(_cap_lim, 2)
                        _s["entry_wealth"] = _s["last_wealth"]
                        _s["last_equity"] = round(_cap_lim, 2)
                        _s["cash_balance"] = round(max(0.0, _cap_lim - sum(float(p.get("margin") or 0.0) for p in (_s.get("open_positions") or {}).values())), 2)
                        _s["peak_equity"] = round(min(float(_s.get("peak_equity") or _cap_lim), _cap_lim), 2)
                        _s["skimmed_to_pool"] = round(float(_s.get("skimmed_to_pool") or 0.0) + _skim, 2)
                        atomic_write_json(_sp, _s)
                        _v["initial_capital"] = round(_cap_lim, 2)
                        _pc = round(_pc + _skim, 2)
                        _cfg_dirty = True
        if _cfg_dirty:
            _cfg["pool_cash"] = _pc
            atomic_write_json(CONFIG_FILE, _cfg)

    print("[%s] updated %d paper vaults" % (utc_now(), len(cfg["vaults"])), flush=True)


PINNED_VAULT_CODES = {"HL_VAULT_4"}  # HLP official market-making anchor
SWAP_LOG_FILE = os.path.join(BASE_DIR, "hl_vault_swap_log.jsonl")


def build_vault_rotation_snapshot():
    cfg = ensure_config()
    rk = read_json(RANK_FILE, {"vaults": []})
    ranked = rk.get("vaults") or []
    rank_by_addr = {str(v.get("address") or "").lower(): (i + 1, v) for i, v in enumerate(ranked)}
    active_addrs = {str(v.get("address") or "").lower() for v in cfg.get("vaults") or []}

    seats = []
    for vc in cfg.get("vaults") or []:
        code = vc["code"]
        addr = str(vc.get("address") or "")
        addr_lc = addr.lower()
        st = read_json(os.path.join(BASE_DIR, f"state_{code}.json"), {})
        init_cap = float(st["initial_capital"]) if (st and st.get("initial_capital") is not None) else (float(vc["initial_capital"]) if vc.get("initial_capital") is not None else 1000.0)
        eq = float(st["last_equity"]) if (st and st.get("last_equity") is not None) else init_cap
        roi_pct = round((eq - init_cap) / init_cap * 100.0, 2) if init_cap > 0 else 0.0
        mdd = float(st.get("max_drawdown_pct") or 0.0)
        entry_tvl = float(st.get("entry_tvl") or 0.0)
        live_tvl = float(st.get("vault_tvl") or entry_tvl)
        tvl_chg_pct = round((live_tvl - entry_tvl) / entry_tvl * 100.0, 1) if entry_tvl > 0 else 0.0
        leader_frac = st.get("vault_leader_frac")
        allow_dep = st.get("vault_allow_dep", True)
        rk_idx, rk_obj = rank_by_addr.get(addr_lc, (None, None))
        m_ret = st.get("vault_m_ret")
        if m_ret is None and rk_obj is not None:
            m_ret = round(float(rk_obj.get("m_ret") or 0.0) * 100.0, 2)
        pinned = code in PINNED_VAULT_CODES

        reasons = []
        severity = "pinned" if pinned else "ok"
        if mdd >= 8.0:
            severity = "warn" if pinned else "retire"
            reasons.append(f"模拟回撤 {mdd:.1f}% >= 8%")
        if entry_tvl > 0 and tvl_chg_pct <= -40.0:
            severity = "warn" if pinned else "retire"
            reasons.append(f"TVL骤降 {tvl_chg_pct:.1f}%")
        if not pinned and leader_frac is not None and float(leader_frac) < 3.0:
            severity = "retire"
            reasons.append(f"主理人自投 {float(leader_frac):.1f}% < 3%")
        if allow_dep is False:
            if severity in ("ok", "pinned"):
                severity = "warn"
            reasons.append("已关闭存入")
        if not pinned and m_ret is not None and float(m_ret) < 0 and rk_idx is None:
            if severity == "ok":
                severity = "warn"
            reasons.append(f"30D转负({float(m_ret):+.1f}%)且跌出榜")
        if pinned:
            reasons.insert(0, "官方做市压舱石 · 免轮换")
        elif not reasons:
            reasons.append("指标健康" + (f" · 稳健榜#{rk_idx}" if rk_idx else " · 观察中"))

        seats.append({
            "code": code,
            "name": vc.get("name") or code,
            "vault_name": vc.get("vault_name") or vc.get("name") or code,
            "address": addr,
            "pinned": pinned,
            "equity": round(eq, 2),
            "initial_capital": round(init_cap, 2),
            "roi_pct": roi_pct,
            "max_dd_pct": round(mdd, 2),
            "live_tvl": round(live_tvl, 2),
            "tvl_chg_pct": tvl_chg_pct,
            "leader_frac": leader_frac,
            "m_ret_pct": m_ret,
            "rank_pos": rk_idx,
            "severity": severity,
            "reasons": reasons,
            "updated_at": st.get("updated_at"),
        })

    backups = []
    for i, v in enumerate(ranked):
        a = str(v.get("address") or "")
        if not a or a.lower() in active_addrs:
            continue
        backups.append({
            "rank": i + 1,
            "name": v.get("name") or a[:12],
            "address": a,
            "tvl": float(v.get("tvl") or 0.0),
            "cagr_pct": round(float(v.get("cagr") or 0.0) * 100.0, 1),
            "all_calmar": round(float(v.get("all_calmar") or 0.0), 2),
            "vault_score": float(v.get("vault_score") or calc_vault_score_100(v)[0]),
            "vault_tier": v.get("vault_tier") or calc_vault_score_100(v)[1],
            "a_dd_pct": round(float(v.get("a_dd") or 0.0) * 100.0, 1),
            "m_ret_pct": round(float(v.get("m_ret") or 0.0) * 100.0, 1),
        })

    return {
        "updated_at": rk.get("updated_at") or utc_now(),
        "lockup_note": "HL 用户金库锁定期 1 天（HLP 官方金库 4 天），换库走中央母池 0.75x 试岗拨款，建议低频按预警人工审批换库",
        "pool_cash": round(float(cfg.get("pool_cash") or 0.0), 2),
        "total_fixed_capital": float(cfg.get("total_fixed_capital") or 6000.0),
        "seats": seats,
        "backups": backups,
        "active_addresses": sorted(active_addrs),
    }


def swap_vault_slot(code, new_address, new_name=None):
    code = str(code or "").strip()
    new_address = str(new_address or "").strip()
    if code in PINNED_VAULT_CODES:
        return 400, {"ok": False, "error": f"{code} 为 HLP 压舱石，禁止轮换"}
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", new_address):
        return 400, {"ok": False, "error": "无效的 42 位以太坊金库地址"}

    rk = read_json(RANK_FILE, {"vaults": []})
    rk_match = next((rv for rv in (rk.get("vaults") or []) if str(rv.get("address") or "").lower() == new_address.lower()), None)
    if not rk_match:
        return 400, {"ok": False, "error": "目标金库不在最新过线候选榜（hl_vault_rank.json）中，拒绝换库"}
    if rk_match.get("allow_dep") is False:
        return 400, {"ok": False, "error": "目标金库已关闭存入，拒绝换库"}

    with _vault_lock():
        cfg = ensure_config()
        vaults = cfg.get("vaults") or []
        target = None
        for v in vaults:
            if v.get("code") == code:
                target = v
            elif str(v.get("address") or "").lower() == new_address.lower():
                return 409, {"ok": False, "error": f"目标金库已在席位 {v.get('code')} 中"}
        if target is None:
            return 404, {"ok": False, "error": f"未找到席位 {code}"}
        if str(target.get("address") or "").lower() == new_address.lower():
            return 400, {"ok": False, "error": f"{code} 当前已是该金库，禁止同库重置"}

        full_name = (rk_match.get("name") or new_name or new_address[:10]).strip()
        short_name = full_name[:22]

        # Central MOM pool conservation: preserve exact 0.0 equity (never treat 0.0 as falsy!)
        st_path = os.path.join(BASE_DIR, f"state_{code}.json")
        old_st = read_json(st_path, {})
        old_eq = round(
            float(old_st["last_equity"]) if (isinstance(old_st, dict) and old_st.get("last_equity") is not None)
            else (float(target["initial_capital"]) if target.get("initial_capital") is not None else 1000.0),
            2,
        )
        other_eq = 0.0
        for v in vaults:
            if v.get("code") == code:
                continue
            ost = read_json(os.path.join(BASE_DIR, f"state_{v['code']}.json"), {})
            oeq = float(ost["last_equity"]) if (isinstance(ost, dict) and ost.get("last_equity") is not None) else (float(v["initial_capital"]) if v.get("initial_capital") is not None else 1000.0)
            other_eq += oeq
        avail_cash = round(float(cfg.get("pool_cash") or 0.0) + old_eq, 2)
        pool_nav = other_eq + avail_cash
        n_slots = max(len(vaults), 1)
        target_cap = round((pool_nav / n_slots) * PROBATION_RATIO, 2)
        new_cap = round(min(avail_cash, max(target_cap, min(avail_cash, 100.0))), 2) if avail_cash > 0 else 0.0
        cfg["pool_cash"] = round(avail_cash - new_cap, 2)
        cfg["capital_model"] = "mom_central_pool_v2"
        cfg.setdefault("total_fixed_capital", 6000.0)

        old_info = {
            "ts": utc_now(),
            "code": code,
            "old_name": target.get("name"),
            "old_address": target.get("address"),
            "old_equity": old_eq,
            "new_capital": new_cap,
            "pool_cash_after": cfg["pool_cash"],
            "new_name": f"[HL金库] {short_name}",
            "new_address": new_address,
        }

        # Archive old state instead of deleting history, then seed clean fresh state BEFORE committing config
        if os.path.exists(st_path):
            arch_dir = os.path.join(BASE_DIR, "vault_history")
            os.makedirs(arch_dir, exist_ok=True)
            shutil.copy2(st_path, os.path.join(arch_dir, f"state_{code}_{int(time.time())}.json"))

        fresh_st = {
            "source": "hyperliquid_vault",
            "version": 1.1,
            "leader_code": code,
            "leader_name": f"[HL金库] {short_name}",
            "vault_name": full_name,
            "vault_address": new_address,
            "started_at": utc_now(),
            "initial_capital": new_cap,
            "original_slot_capital": new_cap,
            "cash_balance": new_cap,
            "last_equity": new_cap,
            "peak_equity": new_cap,
            "max_drawdown_pct": 0.0,
            "total_realized_pnl": 0.0,
            "total_fees": 0.0,
            "wins": 0,
            "losses": 0,
            "open_positions": {},
        }
        atomic_write_json(st_path, fresh_st)

        target["name"] = f"[HL金库] {short_name}"
        target["vault_name"] = full_name
        target["address"] = new_address
        target["initial_capital"] = new_cap
        atomic_write_json(CONFIG_FILE, cfg)

        with open(SWAP_LOG_FILE, "a", encoding="utf-8") as lf:
            lf.write(json.dumps(old_info, ensure_ascii=False) + "\n")

    return 200, {
        "ok": True,
        "message": f"已将 {code} 换库为 {short_name}（旧库回池 {old_eq:.2f} U → 试岗拨款 {new_cap:.2f} U · 中央现金池 {cfg['pool_cash']:.2f} U）",
        "swap": old_info,
    }


def main():
    if "--scan-only" in sys.argv:
        scan_vault_rankings()
        return
    if "--update-only" in sys.argv:
        update_paper_vaults()
        return
    if "--once" in sys.argv:
        update_paper_vaults()
        scan_vault_rankings()
        return

    # If RANK_FILE already exists, fresh (<3600s) and valid (>=5 vaults), skip immediate startup scan
    last_scan = 0.0
    try:
        if os.path.exists(RANK_FILE):
            age_s = time.time() - os.path.getmtime(RANK_FILE)
            rk = read_json(RANK_FILE, {})
            if age_s < 3600 and len(rk.get("vaults") or []) >= 5:
                last_scan = os.path.getmtime(RANK_FILE)
    except Exception:
        pass
    while True:
        try:
            update_paper_vaults()
        except Exception as e:
            print(f"[{utc_now()}] paper loop error: {e}", flush=True)
        now = time.time()
        if now - last_scan >= 3600:
            try:
                scan_vault_rankings()
                last_scan = now
            except Exception as e:
                print(f"[{utc_now()}] rank scan error: {e}", flush=True)
        time.sleep(300)


if __name__ == "__main__":
    main()
