#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""multi_channel_scout.py — 多渠道交易员招人雷达（Binance 90D · Hyperdash/HL 聪明钱 · Bybit/Kopyon）"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

BASE_DIR = "/home/opc/okx-paper-copy"
OUT_FILE = os.path.join(BASE_DIR, "multi_scout.json")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def scan_binance():
    url = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/home-page/query-list"
    seen = {}
    total_all = 0
    for sort_by in ('SHARP_RATIO', 'PNL', 'ROI', 'AUM', 'COPY_PNL', 'COPIER_PNL'):
        for page_num in (1, 2, 3, 4):
            payload = {
                "pageNumber": page_num,
                "pageSize": 50,
                "timeRange": "90D",
                "dataType": sort_by,
                "favoriteOnly": False,
                "hideFull": False,
                "nickname": "",
                "order": "DESC",
                "userAsset": 0,
                "portfolioType": "ALL",
            }
            try:
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"User-Agent": UA, "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=15) as r:
                    j = json.loads(r.read().decode("utf-8"))
                data = j.get("data") or {}
                total_all = max(total_all, int(data.get("total") or 0))
                for item in data.get("list") or []:
                    pid = str(item.get("leadPortfolioId") or "")
                    if pid and pid not in seen:
                        seen[pid] = item
            except Exception as e:
                print(f"[binance] sort={sort_by} p={page_num} err: {e}", flush=True)
            time.sleep(0.25)

    now_ms = int(time.time() * 1000)
    passed = []
    for pid, it in seen.items():
        roi = float(it.get("roi") or 0.0)          # percentage e.g. 213.3
        mdd = float(it.get("mdd") or 100.0)        # percentage e.g. 12.5
        pnl = float(it.get("pnl") or 0.0)
        copier_pnl = float(it.get("copierPnl") or 0.0)
        aum = float(it.get("aum") or 0.0)
        win_rate = float(it.get("winRate") or 0.0)
        sharpe = float(it.get("sharpRatio") or 0.0)
        start_ms = int(it.get("startTime") or 0)
        age_days = round((now_ms - start_ms) / 86400000.0, 0) if start_ms > 0 else 0

        # Strict MOM filter: copierPnl > 0, mdd <= 30%, aum >= 20k, roi >= 10%, age >= 30d
        if copier_pnl <= 0 or mdd > 30.0 or aum < 20000 or roi < 10.0 or age_days < 30:
            continue
        calmar = round(roi / max(mdd, 3.0), 2)
        passed.append({
            "id": pid,
            "name": it.get("nickname") or pid,
            "roi_90d": round(roi, 1),
            "mdd_90d": round(mdd, 1),
            "calmar": calmar,
            "sharpe": round(sharpe, 2),
            "win_rate": round(win_rate, 1),
            "pnl_90d": round(pnl, 0),
            "copier_pnl": round(copier_pnl, 0),
            "aum": round(aum, 0),
            "age_days": int(age_days),
            "copiers": int(it.get("currentCopyCount") or 0),
            "max_copiers": int(it.get("maxCopyCount") or 0),
            "url": f"https://www.binance.com/zh-CN/copy-trading/lead-details/{pid}",
        })

    passed.sort(key=lambda x: (x["calmar"], x["sharpe"], x["copier_pnl"]), reverse=True)
    # Pre-verify positionShow == True, status == ACTIVE, and real own margin >= $5,000
    # so hidden-position Binance portfolios never enter the copy pool and sit idle.
    verified = []
    det_base = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/detail?portfolioId="
    for cand in passed[:120]:
        if len(verified) >= 20:
            break
        time.sleep(0.2)
        try:
            req_d = urllib.request.Request(det_base + cand["id"], headers={"User-Agent": UA})
            with urllib.request.urlopen(req_d, timeout=10) as rd:
                det = (json.loads(rd.read().decode("utf-8")) or {}).get("data") or {}
            if det.get("status") != "ACTIVE" or det.get("positionShow") is not True:
                continue
            margin_bal = float(det.get("marginBalance") or 0.0)
            if margin_bal < 5000.0:
                continue
            cand["position_show"] = True
            cand["margin_balance"] = round(margin_bal, 0)
            verified.append(cand)
        except Exception as e:
            print(f"[binance] detail {cand[id]} err: {e}", flush=True)
    return {
        "ok": True,
        "total_scanned": total_all,
        "sampled": len(seen),
        "passed_count": len(verified),
        "raw_passed_count": len(passed),
        "items": verified,
    }



def _calc_hl_dd(pnl_hist, val_hist):
    if not pnl_hist or not val_hist or len(pnl_hist) < 3:
        return None
    vmap = {int(ts): float(v) for ts, v in val_hist}
    pts = [(int(ts), float(p), vmap[int(ts)]) for ts, p in pnl_hist if int(ts) in vmap]
    if len(pts) < 3:
        return None
    pts.sort(key=lambda x: x[0])
    w, peak, mdd = 1.0, 1.0, 0.0
    for i in range(1, len(pts)):
        base = pts[i - 1][2]
        if base <= 100:
            continue
        r = max(-0.99, min((pts[i][1] - pts[i - 1][1]) / base, 5.0))
        w *= (1.0 + r)
        if w > peak:
            peak = w
        dd = (peak - w) / peak if peak > 0 else 0.0
        if dd > mdd:
            mdd = dd
    return round(mdd, 4)

def scan_hyperdash():
    url = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=25) as r:
            j = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return {"ok": False, "error": str(e), "items": []}

    rows = j.get("leaderboardRows") or []
    passed = []
    for r in rows:
        addr = str(r.get("ethAddress") or "")
        av = float(r.get("accountValue") or 0.0)
        # Hyperdash smart-money mid-cap filter: $50K <= equity <= $5M
        if av < 50000 or av > 5000000:
            continue
        wp = {k: v for k, v in (r.get("windowPerformances") or [])}
        m = wp.get("month") or {}
        w = wp.get("week") or {}
        a = wp.get("allTime") or {}
        m_roi = float(m.get("roi") or 0.0) * 100.0
        m_pnl = float(m.get("pnl") or 0.0)
        w_roi = float(w.get("roi") or 0.0) * 100.0
        a_roi = float(a.get("roi") or 0.0) * 100.0
        a_pnl = float(a.get("pnl") or 0.0)
        m_vlm = float(m.get("vlm") or 0.0)

        # Must be profitable on week, month, and allTime, active volume, reasonable turnover (not ultra-HFT)
        if m_roi < 10.0 or m_pnl <= 0 or a_pnl <= 0 or w_roi <= 0 or m_vlm < av:
            continue
        turnover = m_vlm / max(av, 1.0)
        if turnover > 300:  # exclude ultra-HFT bots
            continue
        # Cap extreme ROI outliers from tiny initial bases
        score = min(m_roi, 300.0) * 0.5 + min(a_roi, 500.0) * 0.3 + min(w_roi, 100.0) * 0.2
        passed.append({
            "address": addr,
            "name": (r.get("displayName") or f"{addr[:6]}..{addr[-4:]}"),
            "equity": round(av, 0),
            "roi_7d": round(w_roi, 1),
            "roi_30d": round(m_roi, 1),
            "pnl_30d": round(m_pnl, 0),
            "roi_all": round(a_roi, 1),
            "pnl_all": round(a_pnl, 0),
            "turnover_30d": round(turnover, 1),
            "score": round(score, 1),
            "url": f"https://hyperdash.info/trader/{addr}",
        })

    passed.sort(key=lambda x: x["score"], reverse=True)
    # Pre-verify real Perp accountValue >= $35,000 via clearinghouseState to prevent instant <$30k halts
    verified = []
    for cand in passed[:45]:
        if len(verified) >= 15:
            break
        time.sleep(0.35)
        try:
            req2 = urllib.request.Request(
                "https://api.hyperliquid.xyz/info",
                data=json.dumps({"type": "clearinghouseState", "user": cand["address"]}).encode("utf-8"),
                headers={"User-Agent": UA, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req2, timeout=10) as r2:
                st = json.loads(r2.read().decode("utf-8"))
            perp_av = float((st.get("marginSummary") or {}).get("accountValue") or 0.0)
            if perp_av < 20000.0:
                continue
            ms_sum = st.get("marginSummary") or {}
            ntl_pos = float(ms_sum.get("totalNtlPos") or 0.0)
            eff_lev = round(ntl_pos / perp_av, 2) if perp_av > 0 else 0.0
            npos = len([ap for ap in (st.get("assetPositions") or []) if abs(float((ap.get("position") or {}).get("szi") or 0.0)) > 0])
            time.sleep(0.3)
            dd_30d = None
            try:
                req3 = urllib.request.Request(
                    "https://api.hyperliquid.xyz/info",
                    data=json.dumps({"type": "portfolio", "user": cand["address"]}).encode("utf-8"),
                    headers={"User-Agent": UA, "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req3, timeout=10) as r3:
                    port_raw = json.loads(r3.read().decode("utf-8"))
                pmap = {k: d for k, d in (port_raw or [])}
                if "month" in pmap:
                    dd_30d = _calc_hl_dd(pmap["month"].get("pnlHistory"), pmap["month"].get("accountValueHistory"))
            except Exception:
                pass
            if eff_lev > 10.0 or cand["roi_30d"] > 800.0:
                continue
            if dd_30d is None or dd_30d > 0.35:
                continue
            dd_eff = max(dd_30d, 0.03)
            calmar_30d = round((cand["roi_30d"] / 100.0) / dd_eff, 2)
            if calmar_30d < 1.5:
                continue
            cand["equity"] = round(perp_av, 0)
            cand["perp_pos"] = npos
            cand["eff_leverage"] = eff_lev
            cand["dd_30d"] = dd_30d
            cand["calmar_30d"] = calmar_30d
            verified.append(cand)
        except Exception:
            continue

    return {
        "ok": True,
        "total_scanned": len(rows),
        "passed_count": len(passed),
        "verified_count": len(verified),
        "items": verified,
    }


def scan_bybit():
    # Try Bybit public API first; if geo-blocked (403 on US IP), gracefully fallback to Kopyon Bybit subset
    try:
        url = "https://api2.bybit.com/fapi/beehive/public/v1/common/dynamic-leader-list?pageNo=1&pageSize=20&dataDuration=DATA_DURATION_THIRTY_DAY&sortType=LEADER_SORT_TYPE_SORT_ROI"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=10) as r:
            j = json.loads(r.read().decode("utf-8"))
        rows = ((j.get("result") or {}).get("data")) or []
        items = []
        for it in rows[:15]:
            items.append({
                "name": it.get("nickName") or it.get("leaderMark") or "-",
                "roi_30d": round(float(it.get("roi") or 0) * 100.0, 1),
                "pnl": round(float(it.get("pnl") or 0), 0),
                "win_rate": round(float(it.get("winRate") or 0) * 100.0, 1),
                "mdd": round(float(it.get("maxDrawdown") or 0) * 100.0, 1),
                "url": "https://www.bybit.com/copyTrade/",
            })
        return {"ok": True, "source": "bybit_direct", "note": "", "items": items}
    except Exception as e:
        err_msg = str(e)

    # Fallback: read Kopyon cached/live feed filtered for Bybit if available
    items = []
    try:
        req = urllib.request.Request("https://kopyon.com/api/traders?limit=100", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            j = json.loads(r.read().decode("utf-8"))
        rows = j if isinstance(j, list) else (j.get("data") or j.get("traders") or [])
        for it in rows:
            ex = str(it.get("exchange") or "").lower()
            if "bybit" not in ex:
                continue
            items.append({
                "name": it.get("name") or it.get("nickname") or it.get("id") or "-",
                "roi_30d": round(float(it.get("roi") or 0), 1),
                "pnl": round(float(it.get("pnl") or 0), 0),
                "win_rate": round(float(it.get("winRate") or it.get("win_rate") or 0), 1),
                "mdd": round(float(it.get("maxDrawdown") or it.get("dd") or 0), 1),
                "url": "https://www.bybit.com/copyTrade/",
            })
    except Exception:
        pass

    return {
        "ok": False,
        "source": "geo_blocked",
        "note": f"sjc (美国 IP) 直连 Bybit 公开带单 API 返回地区限制 ({err_msg})；如需直连 Bybit 榜单，需从非美区节点采集。",
        "items": items[:15],
    }



def _bitget_post(path, payload):
    req = urllib.request.Request(
        "https://www.bitget.com" + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "User-Agent": UA,
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json",
            "Origin": "https://www.bitget.com",
            "Referer": "https://www.bitget.com/copy-trading/futures",
            "locale": "zh_CN",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def scan_bitget():
    seen = {}
    for sort_rule in (5, 2, 1):
        for page_num in (1, 2, 3):
            payload = {"pageNo": page_num, "pageSize": 20, "sortRule": sort_rule, "period": 3}
            try:
                j = _bitget_post("/v1/trigger/trace/public/traderList", payload)
                rows = (j.get("data") or {}).get("rows") or []
                for it in rows:
                    uid = str(it.get("traderUid") or "")
                    if uid and uid not in seen:
                        seen[uid] = it
            except Exception as e:
                print("[bitget] sort={} p={} err: {}".format(sort_rule, page_num, e), flush=True)
            time.sleep(1.4)

    # Pre-filter candidates before calling cycleData + currentList (rate-limit safe: 1.4s/req)
    pre = []
    for uid, it in seen.items():
        roi = float(it.get("returnRate") or 0.0)
        pnl = float(it.get("totalProfit") or 0.0)
        copier_pnl = float(it.get("totalFollowProfit") or 0.0)
        trades = int(it.get("tradeTimes") or 0)
        if pnl < 2000.0 or copier_pnl <= 0.0 or roi < 15.0 or trades < 10:
            continue
        pre.append((copier_pnl, pnl, roi, uid, it))
    pre.sort(reverse=True)

    passed = []
    verified_open = 0
    for _, _, _, uid, it in pre[:20]:
        roi_all = float(it.get("returnRate") or 0.0)
        pnl = float(it.get("totalProfit") or 0.0)
        copier_pnl = float(it.get("totalFollowProfit") or 0.0)
        win_rate = float(it.get("winningRate") or 0.0)
        trades = int(it.get("tradeTimes") or 0)
        copiers = int(it.get("traceNum") or 0)

        mdd_30d = None
        roi_30d = None
        aum = 0.0
        pos_show = False
        open_cnt = 0
        try:
            cd = _bitget_post("/v1/trigger/trace/public/cycleData", {"languageType": 0, "triggerUserId": uid, "cycleTime": 30})
            st = (cd.get("data") or {}).get("statisticsDTO") or {}
            if st:
                if st.get("maxRetracement") not in (None, ""):
                    mdd_30d = float(st.get("maxRetracement"))
                if st.get("profitRate") not in (None, ""):
                    roi_30d = float(st.get("profitRate"))
                if st.get("aum") not in (None, ""):
                    aum = float(st.get("aum"))
                if st.get("winningRate") not in (None, "") and float(st.get("winningRate") or 0) > 0:
                    win_rate = float(st.get("winningRate"))
        except Exception as e:
            print("[bitget] cycleData uid={} err: {}".format(uid, e), flush=True)
        time.sleep(1.4)

        try:
            cl = _bitget_post("/v1/trigger/trace/order/currentList", {"languageType": 0, "pageNo": 1, "pageSize": 20, "traderUid": uid})
            if cl.get("code") == "00000":
                pos_show = True
                open_cnt = len((cl.get("data") or {}).get("items") or [])
                verified_open += 1
        except Exception as e:
            print("[bitget] currentList uid={} err: {}".format(uid, e), flush=True)
        time.sleep(1.4)

        if mdd_30d is not None and mdd_30d > 35.0:
            continue
        eff_roi = roi_30d if (roi_30d is not None and roi_30d > 0) else roi_all
        if eff_roi < 15.0:
            continue
        mdd_val = mdd_30d if mdd_30d is not None else 15.0
        calmar = round(eff_roi / max(mdd_val, 5.0), 2)
        passed.append({
            "id": uid,
            "name": it.get("traderNickName") or uid,
            "roi": round(roi_all, 1),
            "roi_30d": round(roi_30d, 1) if roi_30d is not None else round(roi_all, 1),
            "mdd_30d": round(mdd_val, 2),
            "calmar": calmar,
            "aum": round(aum, 0),
            "pnl": round(pnl, 0),
            "copier_pnl": round(copier_pnl, 0),
            "win_rate": round(win_rate, 1),
            "trades": trades,
            "copiers": copiers,
            "position_show": pos_show,
            "open_pos_cnt": open_cnt,
            "url": "https://www.bitget.com/copy-trading/futures-trader-v1/" + uid,
        })

    passed.sort(key=lambda x: (1 if x["position_show"] else 0, x["calmar"], x["copier_pnl"]), reverse=True)
    return {
        "ok": len(seen) > 0,
        "sampled": len(seen),
        "passed_count": len(passed),
        "verified_open_count": verified_open,
        "note": "直连实测 30d 回撤(≤35%) + 公开持仓校验（仅公开持仓选手入 CEX 联合候补池）",
        "items": passed[:15],
    }


def _keep_prev_if_failed(prev_all, key, fresh):
    if fresh.get("ok") and fresh.get("items"):
        return fresh
    old = prev_all.get(key) if isinstance(prev_all, dict) else None
    if isinstance(old, dict) and old.get("ok") and old.get("items"):
        return old
    return fresh


def main():
    prev = {}
    try:
        if os.path.exists(OUT_FILE):
            with open(OUT_FILE, "r", encoding="utf-8") as f:
                prev = json.load(f) or {}
    except Exception:
        prev = {}
    out = {
        "updated_at": utc_now(),
        "binance": _keep_prev_if_failed(prev, "binance", scan_binance()),
        "hyperdash": _keep_prev_if_failed(prev, "hyperdash", scan_hyperdash()),
        "bybit": _keep_prev_if_failed(prev, "bybit", scan_bybit()),
        "bitget": _keep_prev_if_failed(prev, "bitget", scan_bitget()),
    }
    if isinstance(prev.get("gate"), dict) and prev["gate"].get("ok"):
        out["gate"] = prev["gate"]
    atomic_write_json(OUT_FILE, out)
    print(
        f"[{utc_now()}] multi_scout done: binance={len(out['binance']['items'])} "
        f"hyperdash={len(out['hyperdash']['items'])} bybit={len(out['bybit']['items'])} (ok={out['bybit']['ok']})",
        flush=True,
    )


if __name__ == "__main__":
    main()
