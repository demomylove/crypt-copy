#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""okx_approval.py — OKX 固定资金池席位快照 + 一键人工/自动审批（淘汰结算 / 继承资金上岗）"""
import glob
import fcntl
import json
import math
import os
import re
import subprocess
from datetime import datetime, timezone

BASE_DIR = "/home/opc/okx-paper-copy"
USER_UNIT_DIR = os.path.expanduser("~/.config/systemd/user")
RETIRED_FILE = os.path.join(BASE_DIR, "retired_leaders.json")
ROTATE_STATE_FILE = os.path.join(BASE_DIR, "rotate_state.json")
AUDIT_FILE = os.path.join(BASE_DIR, "okx_actions_audit.jsonl")

MIN_SAMPLE_FOR_EVAL = 5
HARD_STOP_EQUITY = 0.85
PEAK_DD_STOP = 0.15
UNMASK_GROUP = {"811846999954962957", "37D18BE54F98F099"}


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _user_systemctl(args):
    env = dict(os.environ)
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    r = subprocess.run(
        ["systemctl", "--user"] + list(args),
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
        check=False,
    )
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def _find_services_for_code(code):
    units = []
    if not os.path.isdir(USER_UNIT_DIR):
        return units
    for fp in sorted(glob.glob(os.path.join(USER_UNIT_DIR, "okx-*.service"))):
        try:
            txt = open(fp, "r", encoding="utf-8").read()
        except Exception:
            continue
        if f"LEADER_CODE={code}" in txt or f"({code})" in txt or code in txt:
            name = os.path.basename(fp)
            if name.startswith("okx-paper-") or name.startswith("okx-unmask"):
                units.append(name)
    return units


def _state_file_for_code(code):
    if code == "B74FC756C8EE894B":
        return os.path.join(BASE_DIR, "state.json")
    return os.path.join(BASE_DIR, f"state_{code}.json")


def _all_okx_state_files():
    paths = [os.path.join(BASE_DIR, "state.json")] + sorted(
        glob.glob(os.path.join(BASE_DIR, "state_*.json"))
    )
    out = []
    for fp in paths:
        if not os.path.exists(fp):
            continue
        b = os.path.basename(fp)
        if b.startswith("unmask_state") or ".pre-reset." in b or ".bak" in b:
            continue
        st = read_json(fp, {})
        code = str(st.get("leader_code") or "")
        if not code or code in UNMASK_GROUP or code.startswith("HL_") or str(st.get("source") or "").startswith("hyperliquid"):
            continue
        out.append((code, fp, st))
    return out



def _mom_score_100(calmar, dd_pct, copy_pnl, pub_pct=100.0, aum=None, copiers=None, days=None, win_rate=None, window_days=90):
    """v2 Unified 100-point MOM score (5-CEX normalized):
    - Public position is a gate (no free 15pts bonus; hidden <50% penalized x0.55 & capped C)
    - Period-adjusted Calmar (28): 30d discounted x0.65 vs 90d x1.0
    - Drawdown control (17): floor at 3% to avoid over-rewarding 0% fake DD
    - Copier Real PnL (25): harsh discount <$500, log ramp $500 -> $100K
    - Market Scale (15): AUM(8) + Copiers(7, caps 1-2 copier self-trades <= 1.5pts)
    - Longevity & Steady WinRate (15): Days(10, 180d=full) + WinRate(5, 55-88% optimal)
    """
    pub = float(pub_pct if pub_pct is not None else 100.0)
    cal = max(float(calmar or 0.0), 0.0)
    eff_cal = cal * (0.65 if (window_days or 90) <= 35 else 1.0)
    c_pts = min(eff_cal / 12.0, 1.0) * 28.0

    dd = max(float(dd_pct or 0.0), 0.0)
    dd_eff = max(dd, 3.0)
    d_pts = max(0.0, 1.0 - min(dd_eff, 35.0) / 35.0) * 17.0

    cp = float(copy_pnl or 0.0)
    if cp <= 0.0:
        p_pts = 0.0
    elif cp < 500.0:
        p_pts = (cp / 500.0) * 4.0
    else:
        lo = math.log10(500.0)
        p_pts = 4.0 + min((math.log10(cp) - lo) / (5.0 - lo), 1.0) * 21.0

    # Market scale: AUM (8) + Copiers (7)
    if aum is None:
        aum_pts = 4.5
    else:
        av = max(float(aum or 0.0), 0.0)
        if av < 5000.0:
            aum_pts = (av / 5000.0) * 2.0
        else:
            lo_a = math.log10(5000.0)
            hi_a = math.log10(200000.0)
            aum_pts = 2.0 + min((math.log10(av) - lo_a) / (hi_a - lo_a), 1.0) * 6.0

    if copiers is None:
        cop_pts = 3.5
    else:
        cn = max(int(copiers or 0), 0)
        if cn == 0:
            cop_pts = 0.0
        elif cn <= 2:
            cop_pts = 1.0 if cn == 1 else 1.5
        else:
            cop_pts = min(math.log10(cn + 1.0) / math.log10(51.0), 1.0) * 7.0

    # Longevity (10) + Steady WinRate (5)
    d_val = float(days) if (days is not None and float(days) > 0) else float(window_days or 90)
    day_pts = min(d_val / 180.0, 1.0) * 10.0

    if win_rate is None or float(win_rate or 0) <= 0:
        wr_pts = 3.0
    else:
        wr = float(win_rate)
        if 55.0 <= wr <= 88.0:
            wr_pts = 5.0
        elif wr > 88.0:
            wr_pts = 3.5 if wr > 95.0 else 4.5
        elif wr >= 45.0:
            wr_pts = 2.0 + (wr - 45.0) / 10.0 * 3.0
        else:
            wr_pts = max(0.0, wr / 45.0 * 2.0)

    raw_sc = c_pts + d_pts + p_pts + aum_pts + cop_pts + day_pts + wr_pts
    if pub < 50.0:
        raw_sc *= 0.55
    elif pub < 100.0:
        raw_sc *= (0.85 + 0.15 * (pub / 100.0))
    sc = round(max(0.0, min(raw_sc, 100.0)), 1)

    cop_ok_s = (copiers is None) or (int(copiers or 0) >= 5)
    if cp < 0.0 or pub < 50.0:
        tier = "C"
    elif sc >= 78.0 and cp >= 5000.0 and pub >= 80.0 and cop_ok_s:
        tier = "S"
    elif sc >= 62.0 and cp >= 1000.0 and pub >= 80.0:
        tier = "A"
    elif sc >= 45.0 and cp >= 0.0:
        tier = "B"
    else:
        tier = "C"
    return sc, tier

def build_rotation_snapshot():
    import okx_pool_engine
    retired_list = read_json(RETIRED_FILE, [])
    retired_set = set(str(x) for x in retired_list if not str(x).startswith("HL_"))
    rot = read_json(ROTATE_STATE_FILE, {})
    top_map = {str(x.get("code") or ""): x for x in (rot.get("top") or [])}
    resurrect_set = {str(x.get("code") or "") for x in (rot.get("resurrect") or [])}
    ms = read_json(os.path.join(BASE_DIR, "multi_scout.json"), {})
    for _it in ((ms.get("binance") or {}).get("items") or []):
        _pid = str(_it.get("id") or "")
        if not _pid: continue
        _c = f"BN_{_pid}"
        _cal = float(_it.get("calmar") or 0.0)
        _dd = float(_it.get("mdd_90d") or 0.0)
        _cp = float(_it.get("copier_pnl") or 0.0)
        _sc, _tr = _mom_score_100(_cal, _dd, _cp, 100.0)
        top_map.setdefault(_c, {"code": _c, "nick": f"[BN] {_it.get('name') or _pid}", "tier": _tr, "score": _sc, "copyPnl": _cp})
        if _cal >= 2.0 and _dd <= 35.0 and _cp > 0:
            resurrect_set.add(_c)
    for _it in ((ms.get("bybit") or {}).get("items") or []):
        _uid = str(_it.get("uid") or "")
        if not _uid or not _it.get("position_show") or not _it.get("mark"): continue
        _c = f"BY_{_uid}"
        _cal = float(_it.get("calmar") or 0.0)
        _dd = float(_it.get("mdd") or 0.0)
        _cp = float(_it.get("follower_pnl") or 0.0)
        _sc, _tr = _mom_score_100(_cal, _dd, _cp, 100.0)
        top_map.setdefault(_c, {"code": _c, "nick": f"[BY] {_it.get('name') or _uid}", "tier": _tr, "score": _sc, "copyPnl": _cp})
        if _cal >= 2.0 and _dd <= 35.0 and _cp > 0:
            resurrect_set.add(_c)
    for _it in ((ms.get("bitget") or {}).get("items") or []):
        _uid = str(_it.get("id") or "")
        if not _uid or not _it.get("position_show"): continue
        _c = f"BG_{_uid}"
        _cal = float(_it.get("calmar") or 0.0)
        _dd = float(_it.get("mdd_30d") or 15.0)
        _cp = float(_it.get("copier_pnl") or 0.0)
        _sc, _tr = _mom_score_100(_cal, _dd, _cp, 100.0)
        top_map.setdefault(_c, {"code": _c, "nick": f"[BG] {_it.get('name') or _uid}", "tier": _tr, "score": _sc, "copyPnl": _cp})
    for _it in ((ms.get("gate") or {}).get("items") or []):
        _uid = str(_it.get("uid") or "")
        if not _uid or not _it.get("position_show"): continue
        _c = f"GT_{_uid}"
        _cal = float(_it.get("calmar") or 0.0)
        _dd = float(_it.get("mdd") or 15.0)
        _cp = float(_it.get("follower_pnl") or 0.0)
        _sc, _tr = _mom_score_100(_cal, _dd, _cp, 100.0)
        top_map.setdefault(_c, {"code": _c, "nick": f"[GT] {_it.get('name') or _uid}", "tier": _tr, "score": _sc, "copyPnl": _cp})
        if _cal >= 2.0 and _dd <= 35.0 and _cp > 0:
            resurrect_set.add(_c)

    pool = okx_pool_engine.read_json(okx_pool_engine.POOL_FILE, None)
    slot_by_code = {}
    cooldown_codes = set()
    recalled_set = set()
    if isinstance(pool, dict):
        now_ts_chk = int(datetime.now(timezone.utc).timestamp())
        cooldown_codes = {k for k, v in (pool.get("cooldowns") or {}).items() if int(v) > now_ts_chk}
        recalled_set = {str(x) for x in (pool.get("recalled_candidates") or [])}
        for sl in pool.get("slots") or []:
            if sl.get("leader_code"):
                slot_by_code[sl["leader_code"]] = sl

    active = []
    retired = []
    running_codes = set()

    for code, fp, st in _all_okx_state_files():
        init_c = float(st.get("initial_capital") or 1000.0)
        orig_c = float(st.get("original_slot_capital") or init_c)
        eq = float(st["last_equity"] if st.get("last_equity") is not None else init_c)
        peak = float(st.get("peak_equity") or max(init_c, eq))
        roi_pct = round((eq - orig_c) / orig_c * 100.0, 2) if orig_c > 0 else 0.0
        cur_dd_pct = round((peak - eq) / peak * 100.0, 2) if peak > 0 else 0.0
        max_dd_pct = round(float(st.get("max_drawdown_pct") or cur_dd_pct), 2)
        wins = int(st.get("wins") or 0)
        losses = int(st.get("losses") or 0)
        n_close = wins + losses
        n_open = len(st.get("open_positions") or {})
        name = st.get("leader_name") or code
        svcs = _find_services_for_code(code)
        svc_active = False
        for s in svcs:
            if s.startswith("okx-paper-"):
                rc, out, _ = _user_systemctl(["is-active", s])
                if rc == 0 and out == "active":
                    svc_active = True

        top_info = top_map.get(code) or {}
        copy_pnl = top_info.get("copyPnl")

        if code in retired_set and not svc_active:
            retired.append({
                "code": code,
                "name": name,
                "eq": round(eq, 2),
                "pnl": round(eq - init_c, 2),
                "roi_pct": round((eq - init_c) / init_c * 100.0, 2) if init_c > 0 else 0.0,
                "max_dd_pct": max_dd_pct,
                "wins": wins,
                "losses": losses,
                "resurrect": code in resurrect_set,
                "recalled": code in recalled_set,
                "in_cooldown": code in cooldown_codes,
                "tier": top_info.get("tier") or "-",
                "copy_pnl": round(float(copy_pnl), 1) if copy_pnl is not None else None,
            })
            continue

        running_codes.add(code)
        alerts = []
        status = "ok"
        if eq < init_c * HARD_STOP_EQUITY:
            alerts.append(f"净值跌破85%({eq:.0f}U)")
            status = "hard"
        if cur_dd_pct >= PEAK_DD_STOP * 100.0:
            alerts.append(f"峰值回撤{cur_dd_pct:.1f}%≥15%")
            status = "hard" if status == "hard" else "warn"
        if n_close >= MIN_SAMPLE_FOR_EVAL and wins == 0:
            alerts.append(f"已平{n_close}笔全败(0W/{losses}L)")
            status = "hard" if status == "hard" else "warn"
        if copy_pnl is not None and float(copy_pnl) <= 0:
            alerts.append(f"带单员copyPnl转负({float(copy_pnl):.0f}U)")
            status = "hard" if status == "hard" else "warn"
        if not svc_active:
            alerts.append("服务未运行")
            status = "warn" if status == "ok" else status

        sl = slot_by_code.get(code) or {}
        active.append({
            "slot_id": sl.get("slot_id"),
            "exchange": "Binance" if code.startswith("BN_") else ("Bybit" if code.startswith("BY_") else ("Bitget" if code.startswith("BG_") else "OKX")),
            "code": code,
            "name": name,
            "term_initial": round(init_c, 2),
            "orig_capital": round(orig_c, 2),
            "eq": round(eq, 2),
            "roi_pct": roi_pct,
            "cur_dd_pct": cur_dd_pct,
            "max_dd_pct": max_dd_pct,
            "n_open": n_open,
            "n_close": n_close,
            "wins": wins,
            "losses": losses,
            "svc_active": svc_active,
            "tier": top_info.get("tier") or "-",
            "copy_pnl": round(float(copy_pnl), 1) if copy_pnl is not None else None,
            "status": status,
            "alerts": alerts,
        })

    seen_ret = {r["code"] for r in retired}
    for code in sorted(retired_set):
        if code in seen_ret or code in running_codes:
            continue
        top_info = top_map.get(code) or {}
        retired.append({
            "code": code,
            "name": top_info.get("nick") or code,
            "eq": None,
            "pnl": None,
            "roi_pct": None,
            "max_dd_pct": None,
            "wins": 0,
            "losses": 0,
            "resurrect": code in resurrect_set,
            "recalled": code in recalled_set,
            "in_cooldown": code in cooldown_codes,
            "tier": top_info.get("tier") or "-",
            "copy_pnl": round(float(top_info["copyPnl"]), 1) if top_info.get("copyPnl") is not None else None,
        })

    backups = []
    seen_bk = set()
    for item in (rot.get("viable_list") or []) + (rot.get("top") or []):
        c = str(item.get("code") or "")
        if not c or c in running_codes or c in seen_bk or (c in retired_set and c not in recalled_set and (c not in resurrect_set or c in cooldown_codes)):
            continue
        seen_bk.add(c)
        backups.append({
            "exchange": "OKX",
            "code": c,
            "nick": item.get("nick") or c,
            "tier": item.get("tier") or "C",
            "score": round(float(item.get("score") or 0.0), 1),
            "calmar": round(float(item.get("calmar") or 0.0), 2),
            "dd_pct": round(float(item.get("dd") or 0.0) * 100.0, 1),
            "copy_pnl": round(float(item.get("copyPnl") or 0.0), 1),
            "pub_pct": round(float(item.get("pub_rate") or 0.0) * 100.0, 0),
            "cur": int(item.get("cur") or 0),
            "aum": None,
            "copiers": None,
            "days": 90,
            "win_rate": None,
            "window_days": 90,
            "viable": any(str(v.get("code") or "") == c for v in (rot.get("viable_list") or [])),
        })
        if len(backups) >= 6:
            break

    # Merge Binance 90D strict candidates into unified CEX backup pool
    for it in ((ms.get("binance") or {}).get("items") or []):
        pid = str(it.get("id") or "")
        c = f"BN_{pid}" if pid else ""
        if not c or c in running_codes or c in seen_bk or (c in retired_set and c not in recalled_set and (c not in resurrect_set or c in cooldown_codes)):
            continue
        seen_bk.add(c)
        calmar = float(it.get("calmar") or 0.0)
        cpnl = float(it.get("copier_pnl") or 0.0)
        tier = "S" if (calmar >= 20 and cpnl >= 50000) else ("A" if calmar >= 5 else "B")
        backups.append({
            "exchange": "Binance",
            "code": c,
            "nick": f"[BN] {it.get('name') or pid}",
            "tier": tier,
            "score": round(min(calmar, 99.9), 1),
            "calmar": round(calmar, 2),
            "dd_pct": round(float(it.get("mdd_90d") or 0.0), 1),
            "copy_pnl": round(cpnl, 0),
            "pub_pct": 100.0,
            "cur": int(it.get("copiers") or 0),
            "aum": float(it.get("aum") or 0.0),
            "copiers": int(it.get("copiers") or 0),
            "days": 90,
            "win_rate": float(it.get("win_rate") or 0.0) if it.get("win_rate") else None,
            "window_days": 90,
            "viable": True,
        })
        if len(backups) >= 12:
            break

    # Merge Bybit verified public-position (openTradeInfoProtection==0) candidates into unified CEX backup pool
    for it in ((ms.get("bybit") or {}).get("items") or []):
        uid = str(it.get("uid") or "")
        mk = str(it.get("mark") or "")
        if not uid or not mk or not it.get("position_show"):
            continue
        c = f"BY_{uid}"
        if c in running_codes or c in seen_bk or (c in retired_set and c not in recalled_set and (c not in resurrect_set or c in cooldown_codes)):
            continue
        seen_bk.add(c)
        calmar = float(it.get("calmar") or 0.0)
        fpnl = float(it.get("follower_pnl") or 0.0)
        tier = "S" if (calmar >= 20 and fpnl >= 50000) else ("A" if calmar >= 5 else "B")
        backups.append({
            "exchange": "Bybit",
            "code": c,
            "nick": f"[BY] {it.get('name') or uid}",
            "tier": tier,
            "score": round(min(calmar, 99.9), 1),
            "calmar": round(calmar, 2),
            "dd_pct": round(float(it.get("mdd") or 0.0), 1),
            "copy_pnl": round(fpnl, 0),
            "pub_pct": 100.0,
            "cur": int(it.get("cop") or 0),
            "aum": float(it.get("aum") or 0.0),
            "copiers": int(it.get("cop") or 0),
            "days": int(it.get("days") or 30),
            "win_rate": float(it.get("win_rate") or 0.0),
            "window_days": 30,
            "viable": True,
            "mark": mk,
        })
        if len(backups) >= 24:
            break

    # Merge Bitget verified public-position (currentList code==00000) candidates into unified CEX backup pool
    for it in ((ms.get("bitget") or {}).get("items") or []):
        uid = str(it.get("id") or "")
        if not uid or not it.get("position_show") or float(it.get("aum") or 0.0) < 5000.0 or float(it.get("copier_pnl") or 0.0) < 200.0:
            continue
        c = f"BG_{uid}"
        if c in running_codes or c in seen_bk or (c in retired_set and c not in recalled_set and (c not in resurrect_set or c in cooldown_codes)):
            continue
        seen_bk.add(c)
        calmar = float(it.get("calmar") or 0.0)
        cpnl = float(it.get("copier_pnl") or 0.0)
        tier = "S" if (calmar >= 20 and cpnl >= 50000) else ("A" if calmar >= 5 else "B")
        backups.append({
            "exchange": "Bitget",
            "code": c,
            "nick": f"[BG] {it.get('name') or uid}",
            "tier": tier,
            "score": round(min(calmar, 99.9), 1),
            "calmar": round(calmar, 2),
            "dd_pct": round(float(it.get("mdd_30d") or 15.0), 1),
            "copy_pnl": round(cpnl, 0),
            "pub_pct": 100.0,
            "cur": int(it.get("copiers") or 0),
            "aum": float(it.get("aum") or 0.0),
            "copiers": int(it.get("copiers") or 0),
            "days": 30,
            "win_rate": float(it.get("win_rate") or 0.0),
            "window_days": 30,
            "viable": True,
        })
        if len(backups) >= 32:
            break

    # Merge Gate verified public-position candidates into unified CEX backup pool
    for it in ((ms.get("gate") or {}).get("items") or []):
        uid = str(it.get("uid") or "")
        if not uid or not it.get("position_show"):
            continue
        c = f"GT_{uid}"
        if c in running_codes or c in seen_bk or (c in retired_set and c not in recalled_set and (c not in resurrect_set or c in cooldown_codes)):
            continue
        seen_bk.add(c)
        calmar = float(it.get("calmar") or 0.0)
        fpnl = float(it.get("follower_pnl") or 0.0)
        tier = "S" if (calmar >= 20 and fpnl >= 50000) else ("A" if calmar >= 5 else "B")
        backups.append({
            "exchange": "Gate",
            "code": c,
            "nick": f"[GT] {it.get('name') or uid}",
            "tier": tier,
            "score": round(min(calmar, 99.9), 1),
            "calmar": round(calmar, 2),
            "dd_pct": round(float(it.get("mdd") or 15.0), 1),
            "copy_pnl": round(fpnl, 0),
            "pub_pct": 100.0,
            "cur": int(it.get("cop") or 0),
            "aum": float(it.get("aum") or 0.0),
            "copiers": int(it.get("cop") or 0),
            "days": int(it.get("days") or 30),
            "win_rate": float(it.get("win_rate") or 0.0),
            "window_days": 30,
            "viable": True,
        })
        if len(backups) >= 40:
            break

    for rc_code in sorted(recalled_set):
        if not rc_code or rc_code in running_codes or rc_code in seen_bk:
            continue
        seen_bk.add(rc_code)
        ti = top_map.get(rc_code) or {}
        ex = "Binance" if rc_code.startswith("BN_") else ("Bybit" if rc_code.startswith("BY_") else ("Bitget" if rc_code.startswith("BG_") else ("Gate" if rc_code.startswith("GT_") else "OKX")))
        backups.append({
            "exchange": ex,
            "code": rc_code,
            "nick": ti.get("nick") or rc_code,
            "tier": ti.get("tier") or "B",
            "score": round(float(ti.get("score") or 0.0), 1),
            "calmar": round(float(ti.get("calmar") or 0.0), 2),
            "dd_pct": round(float(ti.get("dd") or 0.0) * 100.0, 1) if float(ti.get("dd") or 0.0) <= 1.0 else round(float(ti.get("dd") or 0.0), 1),
            "copy_pnl": round(float(ti.get("copyPnl") or 0.0), 1),
            "pub_pct": round(float(ti.get("pub_rate") or 1.0) * 100.0, 0),
            "cur": int(ti.get("cur") or 0),
            "aum": None,
            "copiers": None,
            "days": 90,
            "win_rate": None,
            "window_days": 90,
            "viable": False,
            "recalled": True,
        })

    for b in backups:
        if b.get("code") in recalled_set:
            b["recalled"] = True
        sc, tr = _mom_score_100(
            b.get("calmar"), b.get("dd_pct"), b.get("copy_pnl"), b.get("pub_pct"),
            aum=b.get("aum"), copiers=b.get("copiers"), days=b.get("days"),
            win_rate=b.get("win_rate"), window_days=b.get("window_days", 90),
        )
        b["score"] = sc
        b["tier"] = tr
    _tier_rank = {"S": 0, "A": 1, "B": 2, "C": 3}
    backups.sort(key=lambda x: (_tier_rank.get(x.get("tier"), 9), -(x.get("score") or 0.0), -(x.get("copy_pnl") or 0.0)))

    pool_summary = okx_pool_engine.sync_pool()
    sl_live = {sl.get("leader_code"): sl for sl in (pool_summary.get("slots") or []) if sl.get("leader_code")}
    for a in active:
        slm = sl_live.get(a["code"]) or {}
        a["slot_id"] = slm.get("slot_id") or a.get("slot_id")
        a["eq_ma"] = slm.get("eq_ma")
        a["ec_mult"] = slm.get("ec_mult", 1.0)
        a["rp_mult"] = slm.get("rp_mult", 1.0)
        a["effective_mult"] = slm.get("effective_mult", 1.0)
        a["perf_tier"] = slm.get("perf_tier", "B")
        a["perf_reason"] = slm.get("perf_reason", "")
    return {
        "updated_at": utc_now(),
        "max_active": okx_pool_engine.SLOT_COUNT,
        "pool": pool_summary,
        "scan_ts": rot.get("ts") or "",
        "scan_total": rot.get("total") or 0,
        "tier_count": rot.get("tier_count") or {},
        "ladder": rot.get("ladder") or "",
        "dry_streak": rot.get("dry_streak") or 0,
        "active": active,
        "backups": backups,
        "retired": retired,
        "challenger": okx_pool_engine.eval_challenger_swap(active, backups),
    }


def _audit(rec):
    rec["ts"] = utc_now()
    with open(AUDIT_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _retired_membership(code, retired):
    # HL and CEX share this file. Serialize the read/modify/replace operation.
    with open(os.path.join(BASE_DIR, ".hl_pool.lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows = []
        if os.path.exists(RETIRED_FILE):
            with open(RETIRED_FILE, encoding="utf-8") as f:
                rows = list(json.load(f))
        if (code in rows) != retired:
            atomic_write_json(RETIRED_FILE, rows + [code] if retired else [c for c in rows if c != code])


def execute_action(action, code, nick="", remote_addr="unknown"):
    import okx_pool_engine
    code = str(code or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,40}", code) or code.startswith("HL_"):
        return 400, {"ok": False, "error": f"invalid okx leader code: {code}"}

    if action == "recall":
        pool = okx_pool_engine.init_or_load_pool()
        cd = dict(pool.get("cooldowns") or {})
        cd.pop(code, None)
        pool["cooldowns"] = cd
        rc = [str(x) for x in (pool.get("recalled_candidates") or []) if str(x) != code]
        rc.append(code)
        pool["recalled_candidates"] = rc
        okx_pool_engine.atomic_write_json(okx_pool_engine.POOL_FILE, pool)
        res = {"ok": True, "action": "recall", "code": code, "nick": nick or code, "message": f"已将 {nick or code} 回收进候选池（已解除冷却，参与统一评分择优）"}
        _audit({**res, "remote": remote_addr})
        return 200, res

    if action == "retire":
        stopped = []
        for svc in _find_services_for_code(code):
            rc, out, err = _user_systemctl(["disable", "--now", svc])
            stopped.append({"service": svc, "rc": rc, "err": err})

        settle_out = ""
        sf = _state_file_for_code(code)
        if os.path.exists(sf):
            r = subprocess.run(
                ["/usr/bin/python3", os.path.join(BASE_DIR, "settle_retired.py"), code, "--execute"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            settle_out = (r.stdout or "").strip()[-300:]

        st_after = read_json(sf, {})
        settled_eq = float(st_after.get("last_equity")) if st_after and "last_equity" in st_after else None
        leader_nm = nick or st_after.get("leader_name") or code

        _retired_membership(code, True)

        okx_pool_engine.record_retire_in_pool(code, settled_eq, leader_name=leader_nm)
        _pl = okx_pool_engine.read_json(okx_pool_engine.POOL_FILE, None)
        if isinstance(_pl, dict) and code in (_pl.get("recalled_candidates") or []):
            _pl["recalled_candidates"] = [x for x in _pl["recalled_candidates"] if x != code]
            okx_pool_engine.atomic_write_json(okx_pool_engine.POOL_FILE, _pl)

        res = {"ok": True, "action": "retire", "code": code, "settled_eq": settled_eq, "stopped": stopped, "settle": settle_out}
        _audit({**res, "remote": remote_addr})
        return 200, res

    if action == "promote":
        if not nick:
            rot = read_json(ROTATE_STATE_FILE, {})
            for x in (rot.get("viable_list") or []) + (rot.get("top") or []):
                if str(x.get("code") or "") == code:
                    nick = x.get("nick") or code
                    break
        nick = (nick or code).strip()

        sl, err_msg = okx_pool_engine.claim_idle_slot_for_promote(code, nick)
        if err_msg:
            return 409, {"ok": False, "error": err_msg}

        inherited_cap = round(float(sl.get("term_initial") or okx_pool_engine.SLOT_ORIGINAL_CAP), 2)
        orig_cap = round(float(sl.get("original_capital") or okx_pool_engine.SLOT_ORIGINAL_CAP), 2)

        _retired_membership(code, False)
        _pl = okx_pool_engine.read_json(okx_pool_engine.POOL_FILE, None)
        if isinstance(_pl, dict) and code in (_pl.get("recalled_candidates") or []):
            _pl["recalled_candidates"] = [x for x in _pl["recalled_candidates"] if x != code]
            okx_pool_engine.atomic_write_json(okx_pool_engine.POOL_FILE, _pl)

        # Pre-seed fresh state file with inherited capital + slot_history so bot.py and dashboard stay 100% consistent
        sf = _state_file_for_code(code)
        if os.path.exists(sf):
            os.replace(sf, f"{sf}.pre-reset.{int(datetime.now(timezone.utc).timestamp())}")
        init_state = {
            "leader_code": code,
            "leader_name": nick,
            "started_at": utc_now(),
            "slot_id": sl.get("slot_id"),
            "original_slot_capital": orig_cap,
            "slot_history": sl.get("history") or [],
            "initial_capital": inherited_cap,
            "cash_balance": inherited_cap,
            "peak_equity": inherited_cap,
            "max_drawdown_pct": 0.0,
            "total_realized_pnl": 0.0,
            "total_fees": 0.0,
            "wins": 0,
            "losses": 0,
            "open_positions": {},
            "last_poll_at": None,
            "last_equity": inherited_cap,
            "last_error": None,
            "last_report_slot": "",
        }
        atomic_write_json(sf, init_state)

        raw_slug = re.sub(r"[^a-z0-9]+", "", nick.lower())
        code_tail = re.sub(r"[^a-z0-9]+", "", code.lower())[-10:]
        slug = code_tail if (raw_slug in ("", "bn", "by", "bg", "okx") or len(raw_slug) <= 3) else f"{raw_slug[:10]}-{code_tail[-4:]}"
        unit_name = f"okx-paper-{slug}.service"
        unit_path = os.path.join(USER_UNIT_DIR, unit_name)
        os.makedirs(USER_UNIT_DIR, exist_ok=True)
        by_mark = ""
        if code.startswith("BY_"):
            ms_now = read_json(os.path.join(BASE_DIR, "multi_scout.json"), {})
            for _it in ((ms_now.get("bybit") or {}).get("items") or []):
                if f"BY_{_it.get('uid')}" == code and _it.get("mark"):
                    by_mark = str(_it["mark"])
                    break
        bot_script = "bybit_bot.py" if code.startswith("BY_") else ("bitget_bot.py" if code.startswith("BG_") else ("gate_bot.py" if code.startswith("GT_") else ("binance_bot.py" if code.startswith("BN_") else "bot.py")))
        poll_sec = 45 if (code.startswith("BY_") or code.startswith("BG_") or code.startswith("GT_")) else 30
        extra_env = f"\nEnvironment=BYBIT_LEADER_MARK={by_mark}" if by_mark else ""
        unit_body = f"""[Unit]
Description=CEX paper copy -> {nick} ({code}) [Slot #{sl.get('slot_id')}]
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/opc/okx-paper-copy
EnvironmentFile=/home/opc/okx-paper-copy/webhook.env
Environment=LEADER_CODE={code}
Environment={json.dumps('LEADER_NAME=' + nick.replace('%','%%'), ensure_ascii=False)}
Environment=INITIAL_CAPITAL={inherited_cap:.2f}
Environment=POLL_SECONDS={poll_sec}{extra_env}
ExecStart=/usr/bin/python3 /home/opc/okx-paper-copy/{bot_script}
Restart=always
RestartSec=20
StandardOutput=append:/home/opc/okx-paper-copy/bot_{code}.log
StandardError=append:/home/opc/okx-paper-copy/bot_{code}.log

[Install]
WantedBy=default.target
"""
        with open(unit_path, "w", encoding="utf-8") as f:
            f.write(unit_body)

        _user_systemctl(["daemon-reload"])
        rc, out, err = _user_systemctl(["enable", "--now", unit_name])
        res = {
            "ok": rc == 0,
            "action": "promote",
            "slot_id": sl.get("slot_id"),
            "inherited_capital": inherited_cap,
            "code": code,
            "nick": nick,
            "service": unit_name,
            "err": err,
        }
        _audit({**res, "remote": remote_addr})
        return (200 if rc == 0 else 500), res

    return 400, {"ok": False, "error": f"unsupported action: {action}"}


if __name__ == "__main__":
    print(json.dumps(build_rotation_snapshot(), ensure_ascii=False, indent=2))
