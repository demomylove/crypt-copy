#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rebalance.py — 多交易员并行虚拟账本的淘汰/轮换预警器（只读，不自动执行淘汰）

用法:
  python3 rebalance.py            # 每日统计 + 淘汰预警（推飞书）
  python3 rebalance.py --weekly   # 周日排序表 + 补位候选推荐（推飞书）
  python3 rebalance.py --dry      # 只打印，不推飞书
规则见 PLAYBOOK-RULES（本文件头部常量）。
"""
import json, os, sys, glob, time, urllib.request
from datetime import datetime, timezone, timedelta

try:
    import cex_criteria as _cc
except Exception:
    _cc = None

BASE_DIR = "/home/opc/okx-paper-copy"
CST = timezone(timedelta(hours=8))
FEISHU_WEBHOOK = os.environ.get("FEISHU_WEBHOOK", "").strip()

# ---- 淘汰阈值（与对话中确认的规则一致）----
MIN_SAMPLE_FOR_EVAL = 5       # 满 5 笔参与评估（2026-12-03 由 10 下调）
HARD_STOP_EQUITY = 0.85       # 净值跌破初始 85% -> 永久淘汰
PEAK_DD_STOP = 0.15           # 从历史峰值回撤 15% -> 淘汰预警（与硬止损互补）
STREAK_LOSS_N = 3             # 连续亏损笔数
STREAK_LOSS_DD = 0.08         # 且累计跌幅 > 8%
UNMASK_HITRATE_MIN = 0.85     # 反推命中率下限
UNMASK_CONSEC_MISS = 3        # 反推连错 3 笔
SILENT_DAYS = 30              # 30 天 0 新开仓 -> 淘汰
MODEL_DRIFT_N = 5             # 风格漂移持续 5 笔 -> 淘汰
COPY_PNL_DROP = 0.5           # 带单员 copyPnl 从入场快照下跌 50% -> 淘汰预警
COPY_PNL_NEG = 0.0            # 或直接转负（<= 0）-> 淘汰预警
WEEKLY_MIN_AGE_DAYS = 14      # 比较名次的硬门槛：跑满 14 天
WEEKLY_MIN_TRADES = 10        # 或满 10 笔

# ---- 补位候选筛选 ----
POOL_MIN_DAYS = 120
POOL_MIN_PNL = 0.25
POOL_MIN_COP = 20
POOL_TOP_N = 3


def now_cst():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST")


def fetch_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def push_feishu(title, lines, color="blue"):
    if not FEISHU_WEBHOOK:
        print("[feishu] no webhook"); return False
    card = {"msg_type": "interactive", "card": {
        "header": {"title": {"tag": "plain_text", "content": title},
                   "template": color},
        "elements": [{"tag": "markdown", "content": "\n".join(lines)}]}}
    data = json.dumps(card, ensure_ascii=False).encode("utf-8")
    waits = (10, 25, 0)
    for attempt, wait_s in enumerate(waits, 1):
        req = urllib.request.Request(FEISHU_WEBHOOK, data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                j = json.loads(r.read().decode())
            ok = (j.get("StatusCode") == 0 or j.get("code") == 0)
            if ok:
                print("[feishu] ok=True (attempt=%d)" % attempt)
                return True
            code = j.get("code")
            print("[feishu] ok=False attempt=%d resp=%s" % (attempt, j))
            if code in (11232, 11233, 9499) and wait_s > 0:
                time.sleep(wait_s)
                continue
            return False
        except Exception as e:
            print("[feishu] ERR attempt=%d %s" % (attempt, e))
            if wait_s > 0:
                time.sleep(wait_s)
    return False


def _retired_codes():
    """已下线的带单员：账本归档但不再纳入淘汰评估"""
    try:
        return set(json.load(open(os.path.join(BASE_DIR, "retired_leaders.json"))))
    except Exception:
        return set()


_CP_CACHE = {}


def fetch_copy_pnl(code):
    """OKX trade-data 卡的 Current copy trader PnL (USDT)；30 分钟内不重复请求"""
    t = _CP_CACHE.get(code)
    if t and time.time() - t[0] < 1800:
        return t[1]
    val = None
    try:
        u = ("https://www.okx.com/priapi/v5/ecotrade/public/trade-data"
             "?uniqueName=%s&latestNum=10&instType=SWAP" % code)
        d = fetch_json(u)
        card = (d.get("data") or [{}])[0]
        for grp in ("tails", "heads", "centers"):
            for it in (card.get(grp) or []):
                if "copy trader pnl" in str(it.get("title", "")).lower():
                    val = float(str(it.get("value", "0")).replace(",", ""))
                    break
            if val is not None:
                break
    except Exception:
        val = None
    _CP_CACHE[code] = (time.time(), val)
    return val


def load_books():
    """返回 [{code,name,state_file,...}]，主账本 state.json + 各 state_<code>.json"""
    books = []
    paths = [os.path.join(BASE_DIR, "state.json")] + sorted(glob.glob(os.path.join(BASE_DIR, "state_*.json")))
    for p in paths:
        base = os.path.basename(p)
        if base in ("unmask_state.json",) or base.startswith("state_HL_"): continue
        if ".pre-" in base or ".bak" in base: continue
        try:
            st = json.load(open(p))
        except Exception as e:
            print("skip %s: %s" % (base, e)); continue
        if "leader_code" not in st: continue
        code = st["leader_code"]
        if str(code).startswith("HL_") or code in _retired_codes(): continue
        tpath = os.path.join(BASE_DIR, "trades.jsonl") if base == "state.json" \
            else os.path.join(BASE_DIR, "trades_%s.jsonl" % code)
        trades = []
        if os.path.exists(tpath):
            for ln in open(tpath):
                ln = ln.strip()
                if ln:
                    try: trades.append(json.loads(ln))
                    except Exception: pass
        # 带单员 copyPnl 快照（入场时记在 state；实时值现拉）
        st["_copy_pnl_base"] = st.get("copy_pnl_base")
        st["_copy_pnl_now"] = fetch_copy_pnl(code)
        # 反推命中（只对隐藏币种账本）
        unmask_ver = {}
        for cand in ("unmask.json", "unmask_%s.json" % code):
            fp = os.path.join(BASE_DIR, cand)
            if os.path.exists(fp) and base != "state.json" and cand == "unmask.json":
                continue
            if os.path.exists(fp):
                try:
                    m = json.load(open(fp))
                    if isinstance(m, dict):
                        for sid, rec in m.items():
                            if isinstance(rec, dict) and rec.get("verified"):
                                unmask_ver[sid] = rec["verified"]
                        vmap = m.get("verified") if isinstance(m.get("verified"), dict) else {}
                        unmask_ver.update(vmap)
                except Exception: pass
        books.append(dict(code=code, name=st.get("leader_name", code), path=p, st=st,
                          trades=trades, ver=unmask_ver))
    return books


def eval_book(b):
    """返回 (metrics, [触发原因列表])"""
    st = b["st"]; trades = b["trades"]
    init = float(st.get("initial_capital") or 1000.0)
    eq = float(st.get("last_equity") or init)
    nav = eq / init
    closed = [t for t in trades if str(t.get("event", "")).lower() in ("close", "settle", "stop_loss", "price_stop", "liquidated", "liquidation", "take_profit") or t.get("net_pnl") is not None or t.get("pnl") is not None]  # 2026-12-03: recognize STOP_LOSS etc + net_pnl
    n = len(closed)
    # 连亏
    streak = 0; streak_dd = 0.0
    for t in reversed(closed):
        p = t.get("net_pnl", t.get("pnl"))
        try: p = float(p)
        except Exception: p = 0.0
        if p < 0:
            streak += 1; streak_dd += abs(p) / init
        else:
            break
    # 反推命中
    ver = b["ver"]
    hh = sum(1 for v in ver.values() if v.get("ok"))
    tot = len(ver)
    consec_miss = 0
    for k in sorted(ver.keys()):
        if not ver[k].get("ok"): consec_miss += 1
        else: consec_miss = 0
    # 静默天数
    last_open = st.get("last_open_ts") or st.get("started_at")
    silent = None
    try:
        t0 = datetime.strptime(last_open, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        silent = (datetime.now(timezone.utc) - t0).days
    except Exception: pass
    age_days = None
    try:
        t0 = datetime.strptime(st.get("started_at", ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        age_days = (datetime.now(timezone.utc) - t0).days
    except Exception: pass

    m = dict(code=b["code"], name=b["name"], nav=round(nav, 4), eq=round(eq, 2),
             closed=n, wins=st.get("wins", 0), losses=st.get("losses", 0),
             dd_pct=st.get("max_drawdown_pct"), open_n=len(st.get("open_positions") or {}),
             streak=streak, streak_dd=round(streak_dd, 4),
             hit=("%d/%d" % (hh, tot)) if tot else "-",
             hitrate=round(hh / tot, 4) if tot else None,
             consec_miss=consec_miss, silent_days=silent, age_days=age_days,
             realize=st.get("total_realized_pnl"))

    hits = []
    if nav < HARD_STOP_EQUITY:
        hits.append("净值 %.1fU 跌破硬止损线 %.0fU(-15%%)" % (eq, init * HARD_STOP_EQUITY))
    # A. 峰值回撤线：抓住「从高位崩下来」而初始本金还没亏到 85% 的情况
    _peak = float(st.get("peak_equity") or init)
    if _peak > 0:
        _pdd = (_peak - eq) / _peak
        m["peak_dd"] = round(_pdd, 4)
        if _pdd >= PEAK_DD_STOP:
            hits.append("从峰值 %.0fU 回撤 %.1f%%（超 %.0f%% 线）" % (
                _peak, _pdd * 100, PEAK_DD_STOP * 100))
    if n >= MIN_SAMPLE_FOR_EVAL:
        if streak >= STREAK_LOSS_N and streak_dd > STREAK_LOSS_DD:
            hits.append("连亏 %d 笔且累计 -%.1f%%" % (streak, streak_dd * 100))
        if tot and m["hitrate"] is not None and (m["hitrate"] < UNMASK_HITRATE_MIN or consec_miss >= UNMASK_CONSEC_MISS):
            hits.append("反推命中率 %s / 连错 %d" % (m["hit"], consec_miss))
    # A2. quanbai fast-track: closed>=5 and wins==0 (added 2026-12-03)
    if n >= 5 and st.get("wins", 0) == 0 and st.get("losses", 0) >= 5:
        hits.append("已平 %d 笔 0 胜 %d 负（全败预警）" % (n, st.get("losses", 0)))
    # B. Multi-window consistency + Bayesian win rate (2026-12-10, ported from HL gates; warn-only)
    _now = datetime.now(timezone.utc)
    _p7 = _p30 = _pall = 0.0
    _w = 0
    for t in closed:
        try:
            _p = float(t.get("net_pnl", t.get("pnl")))
        except Exception:
            continue
        _pall += _p
        if _p > 0:
            _w += 1
        _ts = t.get("closed_at") or t.get("ts")
        _dt = None
        try:
            _dt = datetime.strptime(_ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except Exception:
            pass
        if _dt is not None:
            _age = (_now - _dt).days
            if _age <= 7:
                _p7 += _p
            if _age <= 30:
                _p30 += _p
    m["pnl_7d"] = round(_p7, 2)
    m["pnl_30d"] = round(_p30, 2)
    m["pnl_all"] = round(_pall, 2)
    if _cc is not None and n >= MIN_SAMPLE_FOR_EVAL and (age_days is None or age_days >= 7):
        for _r in _cc.window_consistency_reasons(_p7, _p30, _pall):
            hits.append("multi-window inconsistent: " + _r)
        _bwr = _cc.bayesian_winrate(_w, n)
        m["bayes_wr"] = round(_bwr, 3)
        if n >= 10 and _bwr < _cc.MIN_BAYES_WR:
            hits.append("Bayesian win rate %.2f (%dW/%d closed, m=20 shrunk) below %.2f" % (_bwr, _w, n, _cc.MIN_BAYES_WR))
    if silent is not None and silent >= SILENT_DAYS:
        hits.append("静默 %d 天无新开仓" % silent)
    # 第 7 条：带单员给跟单者赚的钱是否在恶化（筛选阶段 copyPnl>0 的留场对应判据）
    cp_now = st.get("_copy_pnl_now")
    cp_base = st.get("_copy_pnl_base")
    if cp_now is not None:
        m["copy_pnl_now"] = round(cp_now, 2)
        if cp_now <= COPY_PNL_NEG:
            hits.append("带单员 copyPnl 已转负 %.0fU（跟单者整体在亏钱）" % cp_now)
        elif cp_base is not None and float(cp_base) > 0:
            m["copy_pnl_base"] = round(float(cp_base), 2)
            drop = (float(cp_base) - cp_now) / float(cp_base)
            m["copy_pnl_drop"] = round(drop, 4)
            if drop >= COPY_PNL_DROP:
                hits.append("带单员 copyPnl 从 %.0fU 回落到 %.0fU（-%.0f%%，超 %.0f%% 阈值）" % (
                    float(cp_base), cp_now, drop * 100, COPY_PNL_DROP * 100))
        else:
            # 没有入场快照（老账本）：只建立基线，不评估
            m["copy_pnl_base"] = None
    return m, hits


def score(m):
    """同口径排序键：净值增幅 / max(最大回撤,2%)"""
    nav_ret = m["nav"] - 1.0
    dd = max((m["dd_pct"] or 0.0) / 100.0, 0.02)
    return nav_ret / dd


def daily(dry=False):
    books = load_books()
    if not books:
        print("no books"); return
    lines = ["**%s**" % now_cst(), ""]
    alerts = []
    for b in books:
        m, hits = eval_book(b)
        _cp = ""
        if m.get("copy_pnl_now") is not None:
            _cp = " · 带单员copyPnl %+.0fU" % m["copy_pnl_now"]
            if m.get("copy_pnl_drop") is not None:
                _cp += "(%+.0f%%)" % (-m["copy_pnl_drop"] * 100)
        lines.append("`%s` 净值 **%.2fU**(%+.2f%%) 已平%d笔 W/L=%d/%d 回撤%.2f%% 持仓%d 反推%s%s" % (
            m["name"], m["eq"], (m["nav"] - 1) * 100, m["closed"], m["wins"], m["losses"],
            m["dd_pct"] or 0, m["open_n"], m["hit"], _cp))
        for h in hits:
            alerts.append((m["name"], h))
    if alerts:
        lines.append("")
        for nm, h in alerts:
            lines.append("⚠️ **淘汰预警** `%s`：%s" % (nm, h))
        lines.append("")
        lines.append("_回复「执行淘汰 <交易员>」确认存档；本脚本不会自动清账本。_")
        color = "orange"
    else:
        lines.append("")
        lines.append("✅ 无淘汰预警（样本不足时不评估）")
        color = "green"
    print("\n".join(lines))
    if not dry:
        push_feishu("📊 跟单账本每日体检", lines, color)


def weekly(dry=False):
    books = load_books()
    ms = []
    for b in books:
        m, hits = eval_book(b)
        m["hits"] = hits
        ms.append(m)
    eligible = [m for m in ms if (m["age_days"] or 0) >= WEEKLY_MIN_AGE_DAYS or m["closed"] >= WEEKLY_MIN_TRADES]
    bench = sorted(eligible, key=lambda x: -score(x))
    lines = ["**%s**" % now_cst(), "", "**本周同口径排名**（净值增幅 / max(回撤,2%)）"]
    for i, m in enumerate(bench, 1):
        lines.append("%d. `%s` 净值%.2fU(%+.2f%%) 排名分 **%.2f** 已平%d笔 回撤%.2f%%" % (
            i, m["name"], m["eq"], (m["nav"] - 1) * 100, score(m), m["closed"], m["dd_pct"] or 0))
    wait = [m for m in ms if m not in eligible]
    if wait:
        lines.append("")
        lines.append("_未满 14 天/10 笔，暂不参与排名：%s_" % "、".join("`%s`" % m["name"] for m in wait))
    if len(bench) >= 2:
        lines.append("")
        lines.append("末位：`%s` -> 建议淘汰并补位" % bench[-1]["name"])
    # 候选池
    try:
        pool = pool_scan()
        if pool:
            lines.append("")
            lines.append("**补位候选**（≥%d天 / ≥%.0f%% / 跟单≥%d / 回撤>0 / 纯加密 / 优先实时公开币种）" % (
                POOL_MIN_DAYS, POOL_MIN_PNL * 100, POOL_MIN_COP))
            for c in pool:
                lines.append("- `%s` %dd %+.1f%% dd%.1f%% cop%d 公开%s %s" % (
                    c["nick"], c["days"], c["pnl"], c["mdd"], c["cop"],
                    "是" if c["public"] else "否", c["code"]))
    except Exception as e:
        lines.append("_候选池扫描失败：%s_" % e)
    print("\n".join(lines))
    if not dry:
        push_feishu("🏁 跟单账本周榜 + 补位候选", lines, "blue")


def pool_scan():
    ranks = []
    for pg in range(1, 20):
        d = fetch_json("https://www.okx.com/api/v5/copytrading/public-lead-traders?instType=SWAP&page=%d" % pg)
        r = (d.get("data") or [{}])[0].get("ranks") or []
        if not r: break
        ranks += r
    out = []
    for t in ranks[:60]:   # 前排足够，避免过多请求
        try:
            days = int(t.get("leadDays", 0)); pnl = float(t.get("pnlRatio", 0))
        except Exception:
            continue
        if days < POOL_MIN_DAYS or pnl < POOL_MIN_PNL: continue
        cop = int(t.get("copyTraderNum") or 0)
        if cop < POOL_MIN_COP: continue
        ser = []
        for x in (t.get("pnlRatios") or []):
            try: ser.append((int(x["beginTs"]), float(x["pnlRatio"])))
            except Exception: pass
        ser.sort(); vals = [v for _, v in ser]
        peak = -9e9; mdd = 0.0
        for v in vals:
            peak = max(peak, v); mdd = max(mdd, peak - v)
        if mdd <= 0.01: continue
        insts = [str(i).upper() for i in (t.get("traderInsts") or [])]
        # 排除含股票/指数/外汇代币的混合型（这类隐藏持仓连币种都反推不出来）
        if any(not i.endswith("-USDT-SWAP") for i in insts): continue
        STOCK = ("NVDA", "TSLA", "AAPL", "MSFT", "MSTR", "COIN", "SOXL", "SPY", "QQQ",
                 "XAG", "XAU", "GOLD", "SILVER", "META", "AMZN", "GOOGL", "PLTR", "HOOD")
        if any(i.split("-")[0] in STOCK for i in insts):
            print("[pool] skip %s: 含股票代币" % t.get("nickName"))
            continue
        # Multi-window consistency + blowoff exclusion (2026-12-10, ported from HL gates)
        if _cc is not None and len(vals) >= 30:
            _vend = vals[-1]
            _ts_end = ser[-1][0]
            def _ago(days):
                _tgt = _ts_end - days * 86400000
                _v = vals[0]
                for _ts2, _vv in ser:
                    if _ts2 <= _tgt:
                        _v = _vv
                    else:
                        break
                return _v
            _r7 = (1.0 + _vend) / (1.0 + _ago(7)) - 1.0
            _r30 = (1.0 + _vend) / (1.0 + _ago(30)) - 1.0
            _win_reasons = _cc.window_consistency_reasons(_r7, _r30, _vend)
            if _r30 > _cc.BLOWOFF_ROI_30D:
                _win_reasons.append("blowoff: 30d ROI %.0f%% > %.0f%%" % (_r30 * 100, _cc.BLOWOFF_ROI_30D * 100))
            if _win_reasons:
                print("[pool] skip %s: %s" % (t.get("nickName"), "; ".join(_win_reasons)))
                continue
        code = t.get("uniqueCode")
        pub = False
        try:
            d2 = fetch_json("https://www.okx.com/api/v5/copytrading/public-current-subpositions?instType=SWAP&uniqueCode=%s" % code)
            arr = d2.get("data") or []
            pub = bool(arr) and all(p.get("instId") for p in arr)
        except Exception: pass
        # Followability gate (2026-12-10): median hold / close-rate from recent history
        if _cc is not None:
            try:
                _hd = fetch_json("https://www.okx.com/api/v5/copytrading/public-subpositions-history?instType=SWAP&uniqueCode=%s&limit=20" % code)
                _ha = _hd.get("data") or []
                if _ha and isinstance(_ha[0], dict) and "subPositions" in _ha[0]:
                    _ha = _ha[0]["subPositions"]
                _holds = []
                for _x in _ha:
                    try:
                        _ot = float(_x.get("openTime") or 0)
                        _ct = float(_x.get("closeTime") or 0)
                        if _ct > _ot > 0:
                            _holds.append((_ct - _ot) / 60000.0)
                    except Exception:
                        pass
                if _holds:
                    _holds.sort()
                    _med = _holds[len(_holds) // 2] if len(_holds) % 2 == 1 else (_holds[len(_holds) // 2 - 1] + _holds[len(_holds) // 2]) / 2.0
                    _ots = [float(_x.get("openTime") or 0) for _x in _ha if float(_x.get("openTime") or 0) > 0]
                    _cts = [float(_x.get("closeTime") or 0) for _x in _ha if float(_x.get("closeTime") or 0) > 0]
                    _cpd = None
                    if _ots and _cts:
                        _span = (max(_cts) - min(_ots)) / 86400000.0
                        if _span >= 1.0:
                            _cpd = len(_holds) / _span
                    _frs = _cc.followability_reasons(_med, _cpd)
                    if _frs:
                        print("[pool] skip %s: %s" % (t.get("nickName"), "; ".join(_frs)))
                        continue
            except Exception:
                pass
        out.append(dict(nick=t.get("nickName"), code=code, days=days, pnl=round(pnl * 100, 1),
                        mdd=round(mdd * 100, 1), cop=cop, public=pub,
                        calmar=round(pnl / mdd, 1)))
    out.sort(key=lambda x: -x["calmar"])
    return out[:POOL_TOP_N]


if __name__ == "__main__":
    dry = "--dry" in sys.argv
    if "--weekly" in sys.argv: weekly(dry)
    else: daily(dry)
