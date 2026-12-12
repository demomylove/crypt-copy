#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""okx_pool_engine.py — OKX 固定总本金池 + 5 席位资金继承 + 自动轮换闭环引擎"""
import fcntl
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = "/home/opc/okx-paper-copy"
POOL_FILE = os.path.join(BASE_DIR, "okx_pool.json")
ROTATE_STATE_FILE = os.path.join(BASE_DIR, "rotate_state.json")
RETIRED_FILE = os.path.join(BASE_DIR, "retired_leaders.json")
AUDIT_FILE = os.path.join(BASE_DIR, "okx_actions_audit.jsonl")
WEBHOOK_ENV = os.path.join(BASE_DIR, "webhook.env")

SLOT_COUNT = 6
SLOT_ORIGINAL_CAP = 1000.0
TOTAL_FIXED_CAP = SLOT_COUNT * SLOT_ORIGINAL_CAP  # 6000.0 U
PROBATION_RATIO = 0.75           # 新人试岗初始拨款 = 母池均额 × 0.75
SINGLE_SLOT_CAP_RATIO = 0.25     # 单席空仓净值超母池 25% 自动收割回中央池
COOLDOWN_DAYS = 30
VOLUNTARY_COOLDOWN_DAYS = 3
CHALLENGER_MIN_AGE_DAYS = 14.0     # 在岗满14天才参与末位挑战者考核
CHALLENGER_SILENT_DAYS = 7.0       # 或连续7天0持仓0平仓视为沉默躺平
CHALLENGER_MAX_TERM_ROI = 2.0      # 末位本任收益 < +2.0% 视为平庸
CHALLENGER_MIN_SCORE = 65.0        # 挑战者必须 S/A 档且综合分 >= 65
CHALLENGER_WEEKLY_DAYS = 7         # 每周最多提醒 1 席
NEW_SEAT_GRACE_HOURS = 72

# Auto-rotate candidate admission rules (strict, quality-first)
AUTO_MIN_CALMAR = 2.0
AUTO_MAX_DD = 0.35
AUTO_MIN_PUB_RATE = 0.80
AUTO_MIN_COPY_PNL = 0.01  # must be strictly positive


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


def _load_webhook():
    url = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if url:
        return url
    try:
        for ln in open(WEBHOOK_ENV, "r", encoding="utf-8"):
            ln = ln.strip()
            if ln.startswith("FEISHU_WEBHOOK="):
                return ln.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


def push_feishu(title, lines, color="blue"):
    wh = _load_webhook()
    if not wh:
        return False
    card = {
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": title}, "template": color},
            "elements": [{"tag": "markdown", "content": "\n".join(lines)}],
        },
    }
    try:
        req = urllib.request.Request(
            wh,
            data=json.dumps(card, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200
    except Exception:
        return False


def _state_file(code):
    if code == "B74FC756C8EE894B":
        return os.path.join(BASE_DIR, "state.json")
    return os.path.join(BASE_DIR, f"state_{code}.json")


def init_or_load_pool():
    """Bootstrap okx_pool.json from current live OKX state without losing any existing equity."""
    pool = read_json(POOL_FILE, None)
    if isinstance(pool, dict) and isinstance(pool.get("slots"), list) and len(pool["slots"]) == SLOT_COUNT:
        return pool

    # Discover current active OKX leaders and recently retired leaders to seed 5 slots accurately
    import okx_approval
    active_items = []
    for code, fp, st in okx_approval._all_okx_state_files():
        svc_active = False
        for s in okx_approval._find_services_for_code(code):
            if s.startswith("okx-paper-"):
                rc, out, _ = okx_approval._user_systemctl(["is-active", s])
                if rc == 0 and out == "active":
                    svc_active = True
                    break
        if svc_active:
            active_items.append({
                "code": code,
                "name": st.get("leader_name") or code,
                "eq": float(st["last_equity"] if st.get("last_equity") is not None else st.get("initial_capital") or SLOT_ORIGINAL_CAP),
            })

    # Seed active slots first
    slots = []
    idx = 1
    for a in active_items[:SLOT_COUNT]:
        slots.append({
            "slot_id": idx,
            "status": "ACTIVE",
            "original_capital": SLOT_ORIGINAL_CAP,
            "capital": round(float(a.get("eq") or SLOT_ORIGINAL_CAP), 2),
            "term_initial": SLOT_ORIGINAL_CAP,
            "leader_code": a["code"],
            "leader_name": a["name"],
            "assigned_at": utc_now(),
            "history": [],
        })
        idx += 1

    # Seed remaining slots as IDLE using real remaining cash of recently retired OKX leaders (0xleek, huge77788)
    seed_retired = [
        ("B74FC756C8EE894B", "0xleek.eth"),
    ]
    used_ret = set()
    for code, fallback_name in seed_retired:
        if idx > SLOT_COUNT:
            break
        sf = _state_file(code)
        st = read_json(sf, {})
        eq = round(float(st["last_equity"] if st.get("last_equity") is not None else SLOT_ORIGINAL_CAP), 2) if st else SLOT_ORIGINAL_CAP
        nm = st.get("leader_name") or fallback_name
        pnl = round(eq - SLOT_ORIGINAL_CAP, 2)
        slots.append({
            "slot_id": idx,
            "status": "IDLE",
            "original_capital": SLOT_ORIGINAL_CAP,
            "capital": eq,
            "term_initial": eq,
            "leader_code": None,
            "leader_name": None,
            "assigned_at": None,
            "history": [{"code": code, "name": nm, "pnl": pnl, "retired_at": utc_now()}],
        })
        used_ret.add(code)
        idx += 1

    while idx <= SLOT_COUNT:
        slots.append({
            "slot_id": idx,
            "status": "IDLE",
            "original_capital": SLOT_ORIGINAL_CAP,
            "capital": SLOT_ORIGINAL_CAP,
            "term_initial": SLOT_ORIGINAL_CAP,
            "leader_code": None,
            "leader_name": None,
            "assigned_at": None,
            "history": [],
        })
        idx += 1

    cooldowns = {}
    until_ts = int((datetime.now(timezone.utc) + timedelta(days=COOLDOWN_DAYS)).timestamp())
    for c in used_ret:
        cooldowns[c] = until_ts

    pool = {
        "version": 1,
        "total_fixed_capital": TOTAL_FIXED_CAP,
        "slot_count": SLOT_COUNT,
        "auto_rotate": True,
        "cooldown_days": COOLDOWN_DAYS,
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "last_rotate_at": None,
        "last_rotate_summary": "已初始化 6,000 U 固定资金池 (6席)",
        "cooldowns": cooldowns,
        "slots": slots,
    }
    atomic_write_json(POOL_FILE, pool)
    return pool


def sync_pool():
    """Sync live equities from state_*.json into okx_pool.json and return computed summary."""
    pool = init_or_load_pool()
    pool_cash = round(float(pool.get("pool_cash") or 0.0), 2)
    total_eq = 0.0
    active_count = 0

    active_slots_ref = []
    for sl in pool["slots"]:
        if sl.get("status") == "ACTIVE" and sl.get("leader_code"):
            st = read_json(_state_file(sl["leader_code"]), {})
            if st and "last_equity" in st:
                sl["capital"] = round(float(st["last_equity"] if st.get("last_equity") is not None else sl["capital"]), 2)
                sl["leader_name"] = st.get("leader_name") or sl.get("leader_name")
            cur_eq = float(sl["capital"])
            term_init = float(sl.get("term_initial") or SLOT_ORIGINAL_CAP)
            mdd = float(st.get("max_drawdown_pct") or 0.0) if st else 0.0
            peak = float(st.get("peak_equity") or max(term_init, cur_eq)) if st else max(term_init, cur_eq)
            cur_dd = ((peak - cur_eq) / peak * 100.0) if peak > 0 else 0.0
            # Equity curve moving average (keep last 20 samples)
            hist_eq = list(sl.get("eq_hist") or [])
            if not hist_eq or abs(hist_eq[-1] - cur_eq) >= 0.01:
                hist_eq.append(round(cur_eq, 2))
                hist_eq = hist_eq[-20:]
            sl["eq_hist"] = hist_eq
            eq_ma = round(sum(hist_eq) / len(hist_eq), 2) if len(hist_eq) >= 3 else round(term_init, 2)
            # Winner Raise + Equity Curve Trading (优胜涨薪 + 均线/回撤降权)
            term_roi_pct = ((cur_eq - term_init) / term_init * 100.0) if term_init > 0 else 0.0
            n_closed = (int(st.get("wins") or 0) + int(st.get("losses") or 0)) if st else 0
            below_ma_underwater = (term_roi_pct < 0.0 and len(hist_eq) >= 5 and cur_eq < eq_ma * 0.98)
            c_dd_limit = 15.0 if term_roi_pct >= 15.0 else 6.0
            if term_roi_pct <= -3.0 or cur_dd >= c_dd_limit or below_ma_underwater:
                ec_mult = 0.50
                perf_tier = "C"
                perf_reason = "亏损/回撤降权(0.50x)"
            elif (term_roi_pct >= 8.0 and cur_dd <= 3.0 and n_closed >= 3) or (term_roi_pct >= 15.0 and cur_dd <= 8.0):
                ec_mult = 1.40
                perf_tier = "S"
                perf_reason = "S级优胜涨薪(1.40x)"
            elif term_roi_pct >= 15.0:
                ec_mult = 1.00
                perf_tier = "B"
                perf_reason = "高盈利高位保盈(1.00x)"
            elif (term_roi_pct >= 3.0 and cur_dd <= 2.5 and n_closed >= 2) or (term_roi_pct >= 5.0 and cur_dd <= 6.0):
                ec_mult = 1.20
                perf_tier = "A"
                perf_reason = "A级优胜涨薪(1.20x)"
            elif n_closed < 3 and abs(term_roi_pct) < 3.0:
                ec_mult = 0.75
                perf_tier = "NEW"
                perf_reason = "新人试岗(0.75x)"
            else:
                ec_mult = 1.00
                perf_tier = "B"
                perf_reason = "正常权重(1.00x)"
            sl["eq_ma"] = eq_ma
            sl["ec_mult"] = ec_mult
            sl["perf_tier"] = perf_tier
            sl["perf_reason"] = perf_reason
            sl["term_roi_pct"] = round(term_roi_pct, 2)
            vol_p = max(cur_dd * 1.5, min(mdd, 12.0) * 0.5, 4.0)
            if perf_tier == "NEW":
                vol_p = max(vol_p, 6.0)
            sl["vol_proxy"] = round(vol_p, 2)
            active_slots_ref.append(sl)
            total_eq += cur_eq
            active_count += 1
        else:
            sl["status"] = "IDLE"
            sl["ec_mult"] = 1.0
            sl["rp_mult"] = 1.0
            sl["effective_mult"] = 1.0
            sl["perf_tier"] = "IDLE"
            sl["perf_reason"] = "空席"
            # Sweep legacy idle-slot balance into central pool_cash (strict conservation)
            rem_idle = round(float(sl.get("capital") or 0.0), 2)
            if rem_idle > 0:
                pool_cash = round(pool_cash + rem_idle, 2)
                sl["capital"] = 0.0
                sl["term_initial"] = 0.0

    # Risk Parity fine-tune [0.70, 1.20] + Winner Raise floor guarantee (hard cap 1.50x)
    if active_slots_ref:
        inv_vols = [1.0 / max(float(sl.get("vol_proxy") or 4.0), 4.0) for sl in active_slots_ref]
        sum_iv = sum(inv_vols) or 1.0
        n_act = len(active_slots_ref)
        for sl, iv in zip(active_slots_ref, inv_vols):
            rp = (iv / sum_iv) * n_act
            rp_clamped = round(max(0.70, min(rp, 1.20)), 2)
            ec = float(sl.get("ec_mult") or 1.0)
            pt = sl.get("perf_tier") or "B"
            tr = float(sl.get("term_roi_pct") or 0.0)
            if pt in ("S", "A"):
                eff = round(max(ec, min(ec * rp_clamped, 1.40)), 2)
            elif pt == "NEW":
                eff = 0.75
            elif pt == "B" and tr >= 15.0:
                eff = 1.00
            elif pt == "B" and tr <= 0.0:
                eff = round(max(0.75, min(ec * rp_clamped, 1.00)), 2)
            else:
                eff = round(max(0.25, min(ec * rp_clamped, 1.15)), 2)
            sl["rp_mult"] = rp_clamped
            sl["effective_mult"] = eff

    total_eq = round(total_eq + pool_cash, 2)

    # Flat-position profit skim (single-writer safe): only enqueue pending_skims; owning bot deducts its own RAM state & credits pool_cash under flock
    cap_limit = round(total_eq * SINGLE_SLOT_CAP_RATIO, 2)
    pending_skims = dict(pool.get("pending_skims") or {})
    for sl in active_slots_ref:
        code_k = sl.get("leader_code")
        cur_eq = float(sl.get("capital") or 0.0)
        if not code_k:
            continue
        if cur_eq > cap_limit * 1.02:
            sf = _state_file(code_k)
            st = read_json(sf, {})
            if st and not (st.get("open_positions") or {}):
                skim = round(cur_eq - cap_limit, 2)
                if skim >= 10.0 and float(st.get("cash_balance") or 0.0) >= skim:
                    pending_skims[code_k] = {"amount": skim, "cap_limit": cap_limit, "requested_at": utc_now()}
        else:
            pending_skims.pop(code_k, None)
    pool["pending_skims"] = pending_skims

    pool["pool_cash"] = round(pool_cash, 2)
    pool["capital_model"] = "mom_central_pool_v2"
    # Clean expired cooldowns
    now_ts = int(time.time())
    cd = pool.get("cooldowns") or {}
    pool["cooldowns"] = {k: v for k, v in cd.items() if int(v) > now_ts}
    pool["updated_at"] = utc_now()
    atomic_write_json(POOL_FILE, pool)

    fixed = float(pool.get("total_fixed_capital") or TOTAL_FIXED_CAP)
    tot_pnl = round(total_eq - fixed, 2)
    tot_roi = round(tot_pnl / fixed * 100.0, 2) if fixed > 0 else 0.0
    return {
        **pool,
        "total_equity": round(total_eq, 2),
        "total_pnl": tot_pnl,
        "total_roi_pct": tot_roi,
        "pool_cash": round(pool_cash, 2),
        "idle_cash": round(pool_cash, 2),
        "active_slots": active_count,
        "idle_slots": SLOT_COUNT - active_count,
    }


def apply_pending_skim(code, state):
    """Called ONLY by the owning bot process while flat, so state_*.json has a single writer and pool_cash is strictly conserved."""
    if not code or not isinstance(state, dict) or (state.get("open_positions") or {}):
        return 0.0
    lock_path = os.path.join(BASE_DIR, ".okx_pool.lock")
    with open(lock_path, "a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            pool = read_json(POOL_FILE, None)
            if not isinstance(pool, dict):
                return 0.0
            ps = dict(pool.get("pending_skims") or {})
            req = ps.get(code)
            if not isinstance(req, dict):
                return 0.0
            cash = float(state.get("cash_balance") or 0.0)
            cap_limit = float(req.get("cap_limit") or 0.0)
            skim = round(min(float(req.get("amount") or 0.0), max(0.0, cash - cap_limit)), 2) if cap_limit > 0 else round(float(req.get("amount") or 0.0), 2)
            if skim < 10.0 or cash < skim:
                ps.pop(code, None)
                pool["pending_skims"] = ps
                atomic_write_json(POOL_FILE, pool)
                return 0.0
            new_cash = round(cash - skim, 4)
            state["cash_balance"] = new_cash
            state["last_equity"] = new_cash
            state["peak_equity"] = round(min(float(state.get("peak_equity") or new_cash), new_cash), 4)
            state["skimmed_to_pool"] = round(float(state.get("skimmed_to_pool") or 0.0) + skim, 2)
            pool["pool_cash"] = round(float(pool.get("pool_cash") or 0.0) + skim, 2)
            for sl in pool.get("slots") or []:
                if sl.get("leader_code") == code and sl.get("status") == "ACTIVE":
                    sl["capital"] = round(new_cash, 2)
                    break
            ps.pop(code, None)
            pool["pending_skims"] = ps
            pool["updated_at"] = utc_now()
            atomic_write_json(POOL_FILE, pool)
            return skim
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def set_auto_rotate(enabled: bool):
    pool = init_or_load_pool()
    pool["auto_rotate"] = bool(enabled)
    pool["updated_at"] = utc_now()
    atomic_write_json(POOL_FILE, pool)
    return sync_pool()


def record_retire_in_pool(code, settled_eq, leader_name=""):
    pool = init_or_load_pool()
    settled_pnl = -1.0
    for sl in pool["slots"]:
        if sl.get("leader_code") == code:
            term_init = float(sl.get("term_initial") or SLOT_ORIGINAL_CAP)
            final_eq = round(float(settled_eq if settled_eq is not None else sl.get("capital", term_init)), 2)
            pnl = round(final_eq - term_init, 2)
            settled_pnl = pnl
            hist = list(sl.get("history") or [])
            hist.append({
                "code": code,
                "name": leader_name or sl.get("leader_name") or code,
                "pnl": pnl,
                "retired_at": utc_now(),
            })
            pool["pool_cash"] = round(float(pool.get("pool_cash") or 0.0) + final_eq, 2)
            sl["status"] = "IDLE"
            sl["capital"] = 0.0
            sl["term_initial"] = 0.0
            sl["leader_code"] = None
            sl["leader_name"] = None
            sl["assigned_at"] = None
            sl["history"] = hist[-10:]
            break
    cd = pool.get("cooldowns") or {}
    cd_days = VOLUNTARY_COOLDOWN_DAYS if settled_pnl >= -0.01 else int(pool.get("cooldown_days") or COOLDOWN_DAYS)
    cd[code] = int((datetime.now(timezone.utc) + timedelta(days=cd_days)).timestamp())
    pool["cooldowns"] = cd
    pool["updated_at"] = utc_now()
    atomic_write_json(POOL_FILE, pool)
    return pool


def claim_idle_slot_for_promote(code, nick):
    """Find an IDLE slot, assign leader to it with its real inherited capital, and return (slot, err)."""
    pool = init_or_load_pool()
    for sl in pool["slots"]:
        if sl.get("status") == "ACTIVE" and sl.get("leader_code") == code:
            return sl, None
    idle_slots = [sl for sl in pool["slots"] if sl.get("status") == "IDLE"]
    if not idle_slots:
        return None, f"固定资金池 {SLOT_COUNT}/{SLOT_COUNT} 席位已满，请先淘汰席位释放资金"
    # Central MOM pool allocation: probation allocation = (Pool NAV / SLOT_COUNT) * 0.75, capped by real pool_cash
    sl = idle_slots[0]
    avail_cash = round(float(pool.get("pool_cash") or 0.0) + sum(float(x.get("capital") or 0.0) for x in idle_slots), 2)
    for x in idle_slots:
        x["capital"] = 0.0
    active_eq = sum(float(x.get("capital") or 0.0) for x in pool["slots"] if x.get("status") == "ACTIVE")
    pool_nav = active_eq + avail_cash
    target_cap = round((pool_nav / SLOT_COUNT) * PROBATION_RATIO, 2)
    cap = round(min(avail_cash, max(target_cap, min(avail_cash, 100.0))), 2)
    if cap < 50.0:
        return None, f"中央母池可用现金不足 ({avail_cash:.2f} U)，无法拨款开新席位"
    pool["pool_cash"] = round(avail_cash - cap, 2)
    sl["status"] = "ACTIVE"
    sl["leader_code"] = code
    sl["leader_name"] = nick
    sl["capital"] = cap
    sl["original_capital"] = cap
    sl["term_initial"] = cap
    sl["assigned_at"] = utc_now()
    cd = pool.get("cooldowns") or {}
    cd.pop(code, None)
    pool["cooldowns"] = cd
    pool["updated_at"] = utc_now()
    atomic_write_json(POOL_FILE, pool)
    return sl, None


def pick_auto_candidates(pool):
    """Return ordered list of qualified candidates for automatic replacement."""
    rot = read_json(ROTATE_STATE_FILE, {})
    active_codes = {sl.get("leader_code") for sl in pool["slots"] if sl.get("status") == "ACTIVE" and sl.get("leader_code")}
    cooldown_codes = set((pool.get("cooldowns") or {}).keys())
    retired_codes = set(str(x) for x in read_json(RETIRED_FILE, []))
    resurrect_codes = {str(x.get("code") or "") for x in (rot.get("resurrect") or [])}
    _ms_res = read_json(os.path.join(BASE_DIR, "multi_scout.json"), {})
    for _it in ((_ms_res.get("binance") or {}).get("items") or []):
        if _it.get("id") and float(_it.get("calmar") or 0) >= 2.0 and float(_it.get("copier_pnl") or 0) > 0:
            resurrect_codes.add("BN_" + str(_it["id"]))
    for _it in ((_ms_res.get("bybit") or {}).get("items") or []):
        if _it.get("uid") and _it.get("mark") and _it.get("position_show") and float(_it.get("calmar") or 0) >= 2.0 and float(_it.get("follower_pnl") or 0) > 0:
            resurrect_codes.add("BY_" + str(_it["uid"]))
    for _it in ((_ms_res.get("bitget") or {}).get("items") or []):
        if _it.get("id") and _it.get("position_show") and float(_it.get("calmar") or 0) >= 2.0 and float(_it.get("copier_pnl") or 0) > 0:
            resurrect_codes.add("BG_" + str(_it["id"]))
    for _it in ((_ms_res.get("gate") or {}).get("items") or []):
        if _it.get("uid") and _it.get("position_show") and float(_it.get("calmar") or 0) >= 2.0 and float(_it.get("follower_pnl") or 0) > 0:
            resurrect_codes.add("GT_" + str(_it["uid"]))
    for _it in ((_ms_res.get("gate") or {}).get("items") or []):
        if _it.get("uid") and _it.get("position_show") and float(_it.get("calmar") or 0) >= 2.0 and float(_it.get("follower_pnl") or 0) > 0:
            resurrect_codes.add("GT_" + str(_it["uid"]))

    seen = set()
    qualified = []
    # Prefer viable_list first, then top list
    for item in (rot.get("viable_list") or []) + (rot.get("top") or []):
        c = str(item.get("code") or "")
        if not c or c in seen or c in active_codes or c in cooldown_codes:
            continue
        if c in retired_codes and c not in resurrect_codes:
            continue
        seen.add(c)
        calmar = float(item.get("calmar") or 0.0)
        dd = float(item.get("dd") or 1.0)
        pub = float(item.get("pub_rate") or 0.0)
        cpnl = float(item.get("copyPnl") or 0.0)
        if calmar >= AUTO_MIN_CALMAR and dd <= AUTO_MAX_DD and pub >= AUTO_MIN_PUB_RATE and cpnl >= AUTO_MIN_COPY_PNL:
            qualified.append({
                "code": c,
                "nick": item.get("nick") or c,
                "tier": item.get("tier") or "C",
                "score": float(item.get("score") or 0.0),
                "calmar": calmar,
                "dd": dd,
                "copyPnl": cpnl,
            })
    # Also merge Binance 90D strict candidates from multi_scout.json (code = BN_<id>)
    ms = read_json(os.path.join(BASE_DIR, "multi_scout.json"), {})
    for it in ((ms.get("binance") or {}).get("items") or []):
        pid = str(it.get("id") or "")
        c = f"BN_{pid}" if pid else ""
        if not c or c in seen or c in active_codes or c in cooldown_codes:
            continue
        if c in retired_codes and c not in resurrect_codes:
            continue
        seen.add(c)
        calmar = float(it.get("calmar") or 0.0)
        dd = float(it.get("mdd_90d") or 100.0) / 100.0
        cpnl = float(it.get("copier_pnl") or 0.0)
        aum = float(it.get("aum") or 0.0)
        if calmar >= AUTO_MIN_CALMAR and dd <= AUTO_MAX_DD and cpnl > 0 and aum >= 50000:
            qualified.append({
                "code": c,
                "nick": f"[BN] {it.get('name') or pid}",
                "exchange": "Binance",
                "tier": "S" if calmar >= 20 and cpnl >= 50000 else ("A" if calmar >= 5 else "B"),
                "score": min(calmar, 100.0),
                "calmar": calmar,
                "dd": dd,
                "copyPnl": cpnl,
            })
    # Merge Bybit verified public-position candidates (code = BY_<uid>, AUM >= 5K, days >= 30)
    for it in ((ms.get("bybit") or {}).get("items") or []):
        uid = str(it.get("uid") or "")
        mk = str(it.get("mark") or "")
        if not uid or not mk or not it.get("position_show"):
            continue
        c = f"BY_{uid}"
        if c in seen or c in active_codes or c in cooldown_codes:
            continue
        if c in retired_codes and c not in resurrect_codes:
            continue
        seen.add(c)
        calmar = float(it.get("calmar") or 0.0)
        dd = float(it.get("mdd") or 100.0) / 100.0
        cpnl = float(it.get("follower_pnl") or 0.0)
        aum = float(it.get("aum") or 0.0)
        days = int(it.get("days") or 0)
        if calmar >= AUTO_MIN_CALMAR and dd <= AUTO_MAX_DD and cpnl > 0 and aum >= 5000 and days >= 30:
            qualified.append({
                "code": c,
                "nick": f"[BY] {it.get('name') or uid}",
                "exchange": "Bybit",
                "tier": "S" if calmar >= 20 and cpnl >= 50000 else ("A" if calmar >= 5 else "B"),
                "score": min(calmar, 100.0),
                "calmar": calmar,
                "dd": dd,
                "copyPnl": cpnl,
            })

    # Merge Bitget verified public-position candidates (code = BG_<id>, AUM >= 5K)
    for it in ((ms.get("bitget") or {}).get("items") or []):
        uid = str(it.get("id") or "")
        if not uid or not it.get("position_show"):
            continue
        c = f"BG_{uid}"
        if c in seen or c in active_codes or c in cooldown_codes:
            continue
        if c in retired_codes and c not in resurrect_codes:
            continue
        seen.add(c)
        calmar = float(it.get("calmar") or 0.0)
        dd = float(it.get("mdd_30d") or 100.0) / 100.0
        cpnl = float(it.get("copier_pnl") or 0.0)
        aum = float(it.get("aum") or 0.0)
        if calmar >= AUTO_MIN_CALMAR and dd <= AUTO_MAX_DD and cpnl > 0 and aum >= 5000:
            qualified.append({
                "code": c,
                "nick": f"[BG] {it.get('name') or uid}",
                "exchange": "Bitget",
                "tier": "S" if calmar >= 20 and cpnl >= 50000 else ("A" if calmar >= 5 else "B"),
                "score": min(calmar, 100.0),
                "calmar": calmar,
                "dd": dd,
                "copyPnl": cpnl,
            })

    # Merge Gate verified public-position candidates (code = GT_<uid>, AUM >= 5K, days >= 30)
    for it in ((ms.get("gate") or {}).get("items") or []):
        uid = str(it.get("uid") or "")
        if not uid or not it.get("position_show"):
            continue
        c = f"GT_{uid}"
        if c in seen or c in active_codes or c in cooldown_codes:
            continue
        if c in retired_codes and c not in resurrect_codes:
            continue
        seen.add(c)
        calmar = float(it.get("calmar") or 0.0)
        dd = float(it.get("mdd") or 100.0) / 100.0
        cpnl = float(it.get("follower_pnl") or 0.0)
        aum = float(it.get("aum") or 0.0)
        days = int(it.get("days") or 0)
        if calmar >= AUTO_MIN_CALMAR and dd <= AUTO_MAX_DD and cpnl > 0 and aum >= 5000 and days >= 30:
            qualified.append({
                "code": c,
                "nick": f"[GT] {it.get('name') or uid}",
                "exchange": "Gate",
                "tier": "S" if calmar >= 20 and cpnl >= 50000 else ("A" if calmar >= 5 else "B"),
                "score": min(calmar, 100.0),
                "calmar": calmar,
                "dd": dd,
                "copyPnl": cpnl,
            })

    qualified.sort(key=lambda x: (x.get("calmar") or 0.0, x.get("copyPnl") or 0.0), reverse=True)
    return qualified


def eval_challenger_swap(active_list, backups_list, now_dt=None):
    """Weekly Challenger Swap Advisor (advisory only, max 1 seat/week):
    Flags the weakest incumbent (age >= 14d with term ROI < +2%, or silent >= 10d with 0 trades)
    when the backup pool has an S/A-tier public-position challenger (score >= 65).
    """
    now_dt = now_dt or datetime.now(timezone.utc)
    eligible = []
    silent_list = []
    for a in (active_list or []):
        code = str(a.get("code") or "")
        if not code:
            continue
        st_f = read_json(_state_file(code), {})
        age_days = 0.0
        st_at = str(a.get("started_at") or st_f.get("started_at") or "")
        if st_at:
            try:
                dt = datetime.fromisoformat(st_at.replace("Z", "+00:00"))
                age_days = max(0.0, (now_dt - dt).total_seconds() / 86400.0)
            except Exception:
                pass
        term_init = float(a.get("term_initial") or st_f.get("initial_capital") or 1000.0)
        eq = float(a["eq"] if a.get("eq") is not None else st_f.get("last_equity", term_init))
        term_roi = ((eq - term_init) / term_init * 100.0) if term_init > 0 else 0.0
        n_open = int(a.get("n_open") or 0)
        n_close = int(a.get("n_close") or 0)
        item = {
            "slot_id": a.get("slot_id"),
            "code": code,
            "name": a.get("name") or code,
            "exchange": a.get("exchange") or "OKX",
            "age_days": round(age_days, 1),
            "term_roi_pct": round(term_roi, 2),
            "eq": round(eq, 2),
            "n_open": n_open,
            "n_close": n_close,
            "cur_dd_pct": float(a.get("cur_dd_pct") or 0.0),
        }
        if age_days >= CHALLENGER_MIN_AGE_DAYS:
            eligible.append(item)
        elif age_days >= CHALLENGER_SILENT_DAYS and n_open == 0 and n_close == 0:
            silent_list.append(item)

    # Pick strongest S/A public-position challenger from backups
    top_ch = None
    for b in (backups_list or []):
        if b.get("tier") in ("S", "A") and float(b.get("score") or 0.0) >= CHALLENGER_MIN_SCORE and float(b.get("pub_pct") or 0.0) >= 100.0:
            top_ch = {
                "code": b.get("code"),
                "nick": b.get("nick") or b.get("code"),
                "exchange": b.get("exchange") or "OKX",
                "tier": b.get("tier"),
                "score": float(b.get("score") or 0.0),
                "calmar": float(b.get("calmar") or 0.0),
                "dd_pct": float(b.get("dd_pct") or 0.0),
                "copy_pnl": float(b.get("copy_pnl") or 0.0),
            }
            break

    base = {
        "triggered": False,
        "eligible_count": len(eligible),
        "active_count": len(active_list or []),
        "min_age_days": int(CHALLENGER_MIN_AGE_DAYS),
        "silent_days": int(CHALLENGER_SILENT_DAYS),
        "max_term_roi_pct": CHALLENGER_MAX_TERM_ROI,
        "weekly_limit": 1,
        "incumbent": None,
        "challenger": top_ch,
        "reason": "",
    }
    if not top_ch:
        base["reason"] = "候补池暂无 S/A 档公开持仓挑战者"
        return base

    weak = None
    weak_reason = ""
    if eligible:
        eligible.sort(key=lambda x: (x["term_roi_pct"], -x["cur_dd_pct"]))
        cand_w = eligible[0]
        if cand_w["term_roi_pct"] < CHALLENGER_MAX_TERM_ROI:
            weak = cand_w
            weak_reason = f"在岗 {cand_w['age_days']}天 末位平庸（本任 {cand_w['term_roi_pct']:+.2f}% < +{CHALLENGER_MAX_TERM_ROI:.0f}%）"
    if weak is None and silent_list:
        silent_list.sort(key=lambda x: -x["age_days"])
        weak = silent_list[0]
        weak_reason = f"在岗 {weak['age_days']}天 连续沉默（0 持仓 / 0 平仓）"

    if weak is None:
        base["reason"] = f"当前 {len(eligible)}/{len(active_list or [])} 席满 {int(CHALLENGER_MIN_AGE_DAYS)}天考核期，暂无平庸末位席位"
        return base

    base["triggered"] = True
    base["incumbent"] = weak
    base["reason"] = weak_reason
    return base


def run_auto_rotate(dry=False, force=False):
    """Run one full cycle of auto-retire + auto-promote under fixed total capital."""
    import okx_approval

    pool_summary = sync_pool()
    if not force and not pool_summary.get("auto_rotate", True):
        return {"ok": True, "skipped": True, "reason": "auto_rotate is OFF", "actions": []}

    snap = okx_approval.build_rotation_snapshot()
    actions = []

    # Step 1: Auto-retire any active seat that hits hard stop, or soft stop after 72h grace period
    now_dt = datetime.now(timezone.utc)
    for a in snap.get("active") or []:
        if a.get("status") in ("hard", "warn") and a.get("alerts"):
            real_alerts = [x for x in a["alerts"] if x != "服务未运行"]
            if not real_alerts:
                continue
            # Check seat age from state_*.json started_at
            st_f = read_json(_state_file(a["code"]), {})
            age_h = 9999.0
            st_at = str(st_f.get("started_at") or "")
            if st_at:
                try:
                    dt = datetime.fromisoformat(st_at.replace("Z", "+00:00"))
                    age_h = max(0.0, (now_dt - dt).total_seconds() / 3600.0)
                except Exception:
                    pass
            if a.get("status") != "hard" and age_h < NEW_SEAT_GRACE_HOURS:
                if dry:
                    actions.append({
                        "type": "grace_skip(dry)",
                        "code": a["code"],
                        "name": a["name"],
                        "age_hours": round(age_h, 1),
                        "alerts": real_alerts,
                    })
                continue
            if dry:
                actions.append({"type": "retire(dry)", "code": a["code"], "name": a["name"], "alerts": real_alerts})
            else:
                sc, res = okx_approval.execute_action("retire", a["code"], nick=a["name"], remote_addr="auto_rotate")
                actions.append({"type": "retire", "code": a["code"], "name": a["name"], "alerts": real_alerts, "ok": res.get("ok")})

    # Step 2: Auto-fill IDLE slots from qualified candidate pool with inherited capital
    pool = sync_pool()
    idle_slots = [sl for sl in pool["slots"] if sl.get("status") == "IDLE"]
    if idle_slots:
        cands = pick_auto_candidates(pool)
        for sl, cand in zip(idle_slots, cands):
            if dry:
                actions.append({
                    "type": "promote(dry)",
                    "slot_id": sl["slot_id"],
                    "capital": sl["capital"],
                    "code": cand["code"],
                    "nick": cand["nick"],
                    "calmar": cand["calmar"],
                })
            else:
                sc, res = okx_approval.execute_action("promote", cand["code"], nick=cand["nick"], remote_addr="auto_rotate")
                actions.append({
                    "type": "promote",
                    "slot_id": sl["slot_id"],
                    "capital": sl["capital"],
                    "code": cand["code"],
                    "nick": cand["nick"],
                    "ok": res.get("ok"),
                })

    pool_after = sync_pool()
    summary_txt = f"{len(actions)} 项动作" if actions else "无换人动作（席位与候选池已检查）"
    if not dry:
        p_raw = read_json(POOL_FILE, {})
        p_raw["last_rotate_at"] = utc_now()
        p_raw["last_rotate_summary"] = summary_txt
        atomic_write_json(POOL_FILE, p_raw)

        if actions:
            lines = [
                f"**固定总本金**：`{pool_after['total_fixed_capital']:.0f} U` ｜ **当前总权益**：`{pool_after['total_equity']:.2f} U ({pool_after['total_roi_pct']:+.2f}%)`",
                f"**在跑席位**：`{pool_after['active_slots']}/{SLOT_COUNT}` ｜ **空闲现金**：`{pool_after['idle_cash']:.2f} U`",
                "",
            ]
            for act in actions:
                if act["type"] == "retire":
                    lines.append(f"- 🛑 **自动淘汰** `{act['name']}` ({act['code']}) — {', '.join(act['alerts'])}")
                elif act["type"] == "promote":
                    lines.append(f"- 🚀 **自动补位** `Slot #{act['slot_id']}` 继承 `{act['capital']:.2f} U` → `{act['nick']}` ({act['code']})")
            push_feishu("🔁 CEX 固定资金池自动轮换执行", lines, "green")

        # Step 3: Weekly Challenger Swap Advisory (max 1 Feishu reminder per 7 days, never auto-retires)
        ch = eval_challenger_swap(snap.get("active") or [], snap.get("backups") or [])
        if ch.get("triggered"):
            p_raw2 = read_json(POOL_FILE, {})
            last_ch_ts = int(p_raw2.get("last_challenger_push_ts") or 0)
            now_s = int(time.time())
            if now_s - last_ch_ts >= CHALLENGER_WEEKLY_DAYS * 86400:
                inc = ch["incumbent"]
                chg = ch["challenger"]
                push_feishu(
                    "⚔️ CEX 末位挑战者换防建议（每周限1席 · 需人工确认）",
                    [
                        f"**建议让位**：`Slot #{inc.get('slot_id')}` [{inc['exchange']}] **{inc['name']}** — {ch['reason']}",
                        f"**推荐挑战者**：[{chg['exchange']}] **{chg['nick']}**（**{chg['tier']}档 {chg['score']:.1f}分** · Calmar {chg['calmar']:.2f} · 回撤 {chg['dd_pct']:.1f}% · copyPnl {chg['copy_pnl']:+.0f}U）",
                        "**动作说明**：系统不自动强踢未违纪员工，请前往看板 CEX 轮换监控区人工确认是否换防。",
                    ],
                    "purple",
                )
                p_raw2["last_challenger_push_ts"] = now_s
                p_raw2["last_challenger_push_at"] = utc_now()
                atomic_write_json(POOL_FILE, p_raw2)

    return {"ok": True, "dry": dry, "summary": summary_txt, "actions": actions, "pool": pool_after}


if __name__ == "__main__":
    if "--dry" in sys.argv:
        print(json.dumps(run_auto_rotate(dry=True, force=True), ensure_ascii=False, indent=2))
    elif "--run" in sys.argv:
        print(json.dumps(run_auto_rotate(dry=False, force=False), ensure_ascii=False, indent=2))
    elif "--force-run" in sys.argv:
        print(json.dumps(run_auto_rotate(dry=False, force=True), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(sync_pool(), ensure_ascii=False, indent=2))
