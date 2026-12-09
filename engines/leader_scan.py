#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""leader_scan.py — 带单员四层筛选器（2026-12-01 重构版）

第1层 时长与总收益       leadDays>=120、pnlRatio>=0.25
第2层 收益质量           Calmar = pnl / max(真实回撤, 0.02)   回撤自己从 pnlRatios 重算
第3层 收益来源结构       100x 杠杆占比 <= 30%、单笔保证金中位 >= 100U、微单(<200U)占比 <= 60%
第4层 跟单者实证         copyPnl > 0、保证金/自有本金 <= 40%
硬排除  含美股代币、当前全隐藏(反推成本高)
"""
import json, statistics, sys, time, urllib.request

try:
    import cex_criteria as _cc
except Exception:
    _cc = None

API = "https://www.okx.com/api/v5/copytrading"
UA = {"User-Agent": "Mozilla/5.0 leader-scan/2.0"}
# 只列「真正会在周末/夜间停牌的股票类代币」，不含 XAG/XAU（金属 24/5 连续报价）
STOCK = ("NVDA", "TSLA", "AAPL", "MSFT", "MSTR", "SOXL", "SPY", "QQQ", "IWM",
         "META", "AMZN", "GOOGL", "PLTR", "HOOD", "IBIT", "TSLL", "NFLX", "AMD",
         "INTC", "MU", "QCOM", "TSM", "ORCL", "CRCL", "SNDK", "MRVL", "ARM",
         "NBIS", "WDC", "GLW", "SAMSUNG", "SKHYNIX", "COAI", "CRWV", "SMCI")


def get(u, tries=3):
    for i in range(tries):
        try:
            return json.loads(urllib.request.urlopen(
                urllib.request.Request(u, headers=UA), timeout=15).read())
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(1.2)


def f(v, d=0.0):
    try:
        return float(v) if v not in (None, "") else d
    except Exception:
        return d


def ranks_all():
    out = []
    for pg in range(1, 20):
        j = get("%s/public-lead-traders?instType=SWAP&page=%d" % (API, pg))
        r = ((j.get("data") or [{}])[0].get("ranks") or [])
        if not r:
            break
        out += r
        time.sleep(0.15)
    return out


def true_dd(pnl_ratios):
    """从日序列重算最大回撤（峰值到谷值的等比回吐）"""
    if not pnl_ratios:
        return None
    seq = []
    for x in pnl_ratios:
        if isinstance(x, dict):
            seq.append(f(x.get("pnlRatio")))
        else:
            seq.append(f(x))
    if len(seq) < 3:
        return None
    peak, dd = seq[0], 0.0
    for v in seq:
        peak = max(peak, v)
        if peak > 0:
            dd = max(dd, (peak - v) / (1.0 + peak))
    return dd


def card(code):
    try:
        j = get("https://www.okx.com/priapi/v5/ecotrade/public/trade-data"
                "?uniqueName=%s&latestNum=10&instType=SWAP" % code)
        d = (j.get("data") or [{}])[0]
        m = {}
        for grp in ("heads", "centers", "tails"):
            for it in (d.get(grp) or []):
                m[it.get("title")] = it.get("value")
        return {
            "own": f(m.get("Lead trader investment (USDT)")),
            "aum": f(m.get("AUM")),
            "copyPnl": f(m.get("Current copy trader PnL (USDT)")),
            "cop": int(f(m.get("Copy traders"))),
            "avgPos": f(m.get("Average position value")),
            "profitShare": f(m.get("Profit-sharing ratio")),
            "winRate": f(m.get("Win rate")),
        }
    except Exception as e:
        return {"err": str(e)[:60]}


def history(code, pages=3, limit=20):
    out = []
    for pg in range(1, pages + 1):
        j = get("%s/public-subpositions-history?instType=SWAP&uniqueCode=%s&limit=%d&page=%d"
                % (API, code, limit, pg))
        d = j.get("data") or []
        if d and isinstance(d[0], dict) and "subPositions" in d[0] and "subPosId" not in d[0]:
            d = d[0]["subPositions"]
        d = [x for x in d if isinstance(x, dict) and x.get("subPosId")]
        out += d
        if len(d) < limit:
            break
        time.sleep(0.15)
    return out


def current(code):
    try:
        j = get("%s/public-current-subpositions?instType=SWAP&uniqueCode=%s" % (API, code))
        return j.get("data") or []
    except Exception:
        return []


def main():
    rk = ranks_all()
    print("[scan] 榜单 %d 人" % len(rk), flush=True)

    # 第1层
    c1 = []
    for t in rk:
        ld = int(f(t.get("leadDays")))
        pr = f(t.get("pnlRatio"))
        if ld >= 120 and pr >= 0.25:
            c1.append(t)
    print("[scan] 第1层通过 %d 人（leadDays>=120 且 pnl>=25%%）" % len(c1), flush=True)

    rows = []
    for t in c1:
        code = t.get("uniqueCode")
        insts = t.get("traderInsts") or []
        c = card(code)
        dd = true_dd(t.get("pnlRatios"))
        pr = f(t.get("pnlRatio"))
        calmar = pr / max(dd, 0.02) if dd is not None else None

        h = history(code)
        cur = current(code)
        marg = [f(x.get("margin")) for x in h if f(x.get("margin")) > 0]
        lev = [int(f(x.get("lever"))) for x in h]
        n100 = sum(1 for x in lev if x >= 100)
        micro = sum(1 for x in marg if x < 200)

        holds = []
        for x in h:
            try:
                _ot = float(x.get("openTime") or 0)
                _ct = float(x.get("closeTime") or 0)
                if _ct > _ot > 0:
                    holds.append((_ct - _ot) / 60000.0)
            except Exception:
                pass
        med_hold = statistics.median(holds) if holds else None
        closes_pd = None
        if holds:
            _ots = [float(x.get("openTime") or 0) for x in h if float(x.get("openTime") or 0) > 0]
            _cts = [float(x.get("closeTime") or 0) for x in h if float(x.get("closeTime") or 0) > 0]
            if _ots and _cts:
                _span = (max(_cts) - min(_ots)) / 86400000.0
                if _span >= 1.0:
                    closes_pd = len(holds) / _span

        curm = sum(f(p.get("margin")) for p in cur)
        hidden = sum(1 for p in cur if not p.get("instId"))
        own = c.get("own")

        row = {
            "code": code, "name": t.get("nickName"), "leadDays": int(f(t.get("leadDays"))),
            "pnl": pr, "dd": dd, "calmar": calmar, "insts": insts,
            "copyPnl": c.get("copyPnl"), "cop": c.get("cop"), "avgPos": c.get("avgPos"),
            "own": own, "aum": c.get("aum"), "cardWin": c.get("winRate"),
            "hist": len(h), "med_hold_min": (round(med_hold, 1) if med_hold is not None else None), "closes_per_day": (round(closes_pd, 1) if closes_pd is not None else None), "lev100_pct": (n100 / len(lev)) if lev else None,
            "marg_med": statistics.median(marg) if marg else None,
            "micro_pct": (micro / len(marg)) if marg else None,
            "cur_n": len(cur), "cur_margin": curm, "cur_hidden": hidden,
            "cur_over_own": (curm / own) if own else None,
            "cur_insts": sorted(set(p.get("instId") for p in cur if p.get("instId")))[:6],
        }
        # 判定
        rej = []
        if c.get("copyPnl") is not None and c["copyPnl"] < 0:
            rej.append("copyPnl<0")
        if row["lev100_pct"] is not None and row["lev100_pct"] > 0.30:
            rej.append("100x>30%")
        if row["marg_med"] is not None and row["marg_med"] < 100:
            rej.append("margin_med<100U")
        if row["cur_over_own"] is not None and row["cur_over_own"] > 0.40:
            rej.append("over_own>40%")
        if _cc is not None:
            for _fr in _cc.followability_reasons(med_hold, closes_pd):
                rej.append(_fr)
        if row["hist"] == 0:
            rej.append("no_hist")
        if len(cur) > 0 and hidden == len(cur):
            rej.append("all_hidden")
        if len(cur) == 0:
            rej.append("empty")
        # 股票类代币：隐藏持仓时周末停牌会让反推回归失效，必须在「当前仓 + 历史仓」里都排除
        touch = set()
        for x in cur + h:
            iid = x.get("instId") or ""
            if iid:
                touch.add(iid.replace("-USDT-SWAP", "").replace("-USDC-SWAP", ""))
        stock_hit = sorted(touch & set(STOCK))
        if stock_hit:
            rej.append("stock:" + "/".join(stock_hit[:3]))
        row["rej"] = rej
        row["verdict"] = "PASS" if not rej else "REJ:" + ",".join(rej)
        rows.append(row)
        print("[scan] %-24s %s calmar=%s copyPnl=%s hist=%d cur=%d %s" % (
            str(row.get("name"))[:24], row["verdict"],
            ("%.2f" % calmar) if calmar else "-", row["copyPnl"], row["hist"],
            row["cur_n"], ",".join(rej)), flush=True)
        time.sleep(0.2)

    json.dump(rows, open("/home/opc/okx-paper-copy/leader_scan.json", "w"), ensure_ascii=False, indent=1)
    passed = [r for r in rows if r["verdict"] == "PASS"]
    passed.sort(key=lambda r: -(r["calmar"] or 0))
    print("\n[scan] === 通过 %d 人 ===" % len(passed), flush=True)
    for r in passed:
        print("  %-24s calmar %.2f pnl %.1f%% dd %.1f%% copyPnl %+.1fU own %.0f cur %d 仓位 %.0f%% insts %s" % (
            str(r["name"])[:24], r["calmar"] or 0, r["pnl"] * 100,
            (r["dd"] or 0) * 100, r["copyPnl"] or 0, r["own"] or 0, r["cur_n"],
            (r["cur_over_own"] or 0) * 100, ",".join(x.replace("-USDT-SWAP", "") for x in r["cur_insts"])), flush=True)


if __name__ == "__main__":
    main()
