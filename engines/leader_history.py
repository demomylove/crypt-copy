#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
leader_history.py — 带单员本地历史记录器

只读 OKX 公开接口，为每个带单员在本地逐笔记录：
  - 开仓：首次在 current-subpositions 出现 → 记 open_snapshot（含 margin/lever/side/instId/uplRatio/openAvgPx）
  - 持仓中：每次轮询更新样本（uplRatio / mark 变化），用于事后算持仓时长与波动
  - 平仓：subPosId 从 current 消失 → 记 close，尽量从 public-subpositions-history 补官方 pnlRatio
           若官方历史为空（如 btctangying），则用最后一次持仓快照的 uplRatio 作为估算收益并标记 estimated=1

输出：
  history_<uniqueCode>.jsonl   逐事件（open / tick / close）
  history_<uniqueCode>.json    聚合统计（实时刷新，供面板读取）

不写任何账本、不推飞书、不下单。可安全与 bot.py / unmask_provider.py 并行。
"""
import json
import os
import sys
import time
import urllib.request
import urllib.error

BASE = os.environ.get("HIST_BASE", os.path.dirname(os.path.abspath(__file__)))
API = "https://www.okx.com/api/v5/copytrading"
POLL = int(os.environ.get("HIST_POLL", "30"))
LEADERS = [x.strip() for x in os.environ.get("HIST_LEADERS", "").split(",") if x.strip()]

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux aarch64) okx-leader-history/1.0", "Accept": "application/json"}


def _get(url, timeout=12, retries=2):
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:            # noqa: BLE001
            last = e
            if i < retries:
                time.sleep(1.0 + i)
    raise last


def _f(v, d=0.0):
    try:
        if v is None or v == "":
            return d
        return float(v)
    except (TypeError, ValueError):
        return d


def _i(v, d=0):
    try:
        if v is None or v == "":
            return d
        return int(v)
    except (TypeError, ValueError):
        return d


# ---------------------------------------------------------------- 接口

def fetch_current(code):
    """当前持仓列表（可能隐藏 instId）"""
    j = _get("%s/public-current-subpositions?instType=SWAP&uniqueCode=%s" % (API, code))
    if str(j.get("code")) != "0":
        raise RuntimeError("api code=%s msg=%s" % (j.get("code"), j.get("msg")))
    return j.get("data") or []


def fetch_history(code, limit=20, pages=3):
    """官方平仓历史；部分交易员返回空列表（未公开）"""
    out = []
    for pg in range(1, pages + 1):
        j = _get("%s/public-subpositions-history?instType=SWAP&uniqueCode=%s&limit=%d&page=%d"
                 % (API, code, limit, pg))
        if str(j.get("code")) != "0":
            break
        d = j.get("data") or []
        # 形态 A: data 本身是记录列表；形态 B: data[0].subPositions
        if d and isinstance(d[0], dict) and "subPosId" not in d[0] and "subPositions" in d[0]:
            d = d[0].get("subPositions") or []
        d = [x for x in d if isinstance(x, dict) and x.get("subPosId")]
        out.extend(d)
        if len(d) < limit:
            break
    return out


def fetch_leader_meta(code):
    """榜单口径：aum / leadDays / pnlRatio / 自有带单本金"""
    meta = {"uniqueCode": code}
    for pg in range(1, 20):
        try:
            j = _get("%s/public-lead-traders?instType=SWAP&page=%d" % (API, pg))
        except Exception:                 # noqa: BLE001
            break
        ranks = ((j.get("data") or [{}])[0].get("ranks") or [])
        for t in ranks:
            if t.get("uniqueCode") == code:
                meta.update({
                    "nickName": t.get("nickName"),
                    "leadDays": _i(t.get("leadDays")),
                    "pnlRatio": _f(t.get("pnlRatio")),
                    "aum": _f(t.get("aum")),
                    "copyTraderNum": _i(t.get("copyTraderNum")),
                    "winRatio": _f(t.get("winRatio")),
                    "traderInsts": t.get("traderInsts"),
                })
                return meta
        if not ranks:
            break
    return meta


def fetch_own_capital(code):
    """trade-data 卡：Lead trader investment = 自有带单本金（关键字段）"""
    try:
        j = _get("https://www.okx.com/priapi/v5/ecotrade/public/trade-data"
                 "?uniqueName=%s&latestNum=10&instType=SWAP" % code)
        d = (j.get("data") or [{}])[0]
        out = {}
        for grp in ("heads", "centers", "tails"):
            for it in (d.get(grp) or []):
                out[it.get("title")] = it.get("value")
        return {
            "ownCapital": _f(out.get("Lead trader investment (USDT)")),
            "aum": _f(out.get("AUM")),
            "profitShare": _f(out.get("Profit-sharing ratio")),
            "copyPnl": _f(out.get("Current copy trader PnL (USDT)")),
            "copyTraders": _i(out.get("Copy traders")),
            "winRateCard": _f(out.get("Win rate")),
            "daysProfit": _i(out.get("Days w/ profit")),
            "daysLoss": _i(out.get("Days w/ loss")),
            "avgPositionValue": _f(out.get("Average position value")),
        }
    except Exception as e:                # noqa: BLE001
        return {"error": str(e)}


# ---------------------------------------------------------------- 存储

def paths(code):
    return (os.path.join(BASE, "history_%s.jsonl" % code),
            os.path.join(BASE, "history_%s.json" % code))


def jload(p, d):
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:                     # noqa: BLE001
        return d


def jsave(p, obj):
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def append(rec_path, ev):
    with open(rec_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- 单轮

def norm_pos(p):
    """把 OKX 持仓原始字段标准化成快照"""
    margin = _f(p.get("margin"))
    lever = _f(p.get("lever"))
    inst = p.get("instId") or ""
    return {
        "subPosId": str(p.get("subPosId") or ""),
        "instId": inst,
        "hidden": not bool(inst),
        "posSide": p.get("posSide") or "",
        "lever": lever,
        "margin": margin,
        "upl": _f(p.get("upl")),
        "uplRatio": _f(p.get("uplRatio")),
        "openAvgPx": _f(p.get("openAvgPx")),
        "markPx": _f(p.get("markPx")),
        "mgnMode": p.get("mgnMode") or "",
        "notional": margin * lever if margin > 0 and lever > 0 else 0.0,
        "cTime": _i(p.get("cTime")),
        "uTime": _i(p.get("uTime")),
    }


def step(code, st):
    """一次采样：返回统计对象"""
    rec_path, agg_path = paths(code)
    st.setdefault("open", {})       # subPosId -> 首快照
    st.setdefault("last", {})       # subPosId -> 最新快照
    st.setdefault("ticks", {})      # subPosId -> 采样次数
    st.setdefault("closed", 0)
    st.setdefault("closed_est", 0)
    st.setdefault("results", [])    # 已平仓明细（官方补全后写回）

    cur = fetch_current(code)
    now = int(time.time() * 1000)
    cur_ids = set()

    for p in cur:
        s = norm_pos(p)
        sid = s["subPosId"]
        if not sid:
            continue
        cur_ids.add(sid)
        if sid not in st["open"]:
            ev = {"ev": "open", "ts": now}
            ev.update(s)
            append(rec_path, ev)
            st["open"][sid] = s
            st["ticks"][sid] = 1
        else:
            st["ticks"][sid] = st["ticks"].get(sid, 0) + 1
        st["last"][sid] = s

    # 平仓检测
    gone = [sid for sid in list(st["open"].keys()) if sid not in cur_ids]
    if gone:
        hist = {}
        try:
            for h in fetch_history(code):
                hist[str(h.get("subPosId"))] = h
        except Exception:                 # noqa: BLE001
            pass
        for sid in gone:
            o = st["open"].pop(sid)
            l = st["last"].pop(sid, o)
            n = st["ticks"].pop(sid, 1)
            h = hist.get(sid)
            est = 0
            if h:
                pnl_ratio = _f(h.get("pnlRatio"))
                inst = h.get("instId") or o["instId"]
                close_px = _f(h.get("closeAvgPx"))
                ctime = _i(h.get("closeTime"))
            else:
                pnl_ratio = l["uplRatio"]
                inst = o["instId"]
                close_px = l["markPx"]
                ctime = now
                est = 1
                st["closed_est"] += 1
            hold_h = max(0.0, (ctime - o["cTime"]) / 3600000.0) if o["cTime"] else 0.0
            ev = {
                "ev": "close", "ts": now, "subPosId": sid, "instId": inst,
                "posSide": o["posSide"], "lever": o["lever"], "margin": o["margin"],
                "openAvgPx": _f(h.get("openAvgPx")) if h else o["openAvgPx"],
                "closeAvgPx": close_px, "pnlRatio": pnl_ratio,
                "pnl_usd": o["margin"] * pnl_ratio,
                "hold_h": hold_h, "samples": n,
                "estimated": est, "official": 1 if h else 0,
                "closeTime": ctime, "openTime": o["cTime"],
            }
            append(rec_path, ev)
            st["closed"] += 1
            st["results"].append(ev)

    # 聚合
    opens = list(st["open"].values())
    tot_m = sum(x["margin"] for x in opens)
    tot_n = sum(x["notional"] for x in opens)
    metas = st.get("meta") or {}
    own = _f((st.get("capital") or {}).get("ownCapital"))
    res = st["results"]
    off = [r for r in res if r.get("official")]
    est_r = [r for r in res if not r.get("official")]

    def _stat(vals):
        if not vals:
            return {}
        v = sorted(vals)
        n = len(v)
        return {"n": n, "min": round(v[0], 6), "med": round(v[n // 2], 6),
                "max": round(v[-1], 6), "mean": round(sum(v) / n, 6)}

    agg = {
        "ts": now,
        "code": code,
        "meta": metas,
        "capital": st.get("capital") or {},
        "open_count": len(opens),
        "open_margin_total": round(tot_m, 2),
        "open_notional_total": round(tot_n, 2),
        "margin_over_own_capital": round(tot_m / own, 4) if own > 0 else None,
        "open": [dict(x, samples=st["ticks"].get(x["subPosId"], 0)) for x in opens],
        "closed": st["closed"],
        "closed_official": len(off),
        "closed_estimated": len(est_r),
        "stats_official": {
            "margin": _stat([r["margin"] for r in off]),
            "hold_h": _stat([r["hold_h"] for r in off]),
            "pnlRatio": _stat([r["pnlRatio"] for r in off]),
            "win_rate": round(sum(1 for r in off if r["pnlRatio"] > 0) / len(off), 4) if off else None,
        },
        "stats_all": {
            "hold_h": _stat([r["hold_h"] for r in res]),
            "pnlRatio": _stat([r["pnlRatio"] for r in res]),
            "win_rate": round(sum(1 for r in res if r["pnlRatio"] > 0) / len(res), 4) if res else None,
            "pnl_usd_sum": round(sum(r["pnl_usd"] for r in res), 2),
        },
        "recent_closed": res[-12:],
    }
    jsave(agg_path, agg)
    return agg


def main():
    if not LEADERS:
        print("HIST_LEADERS 为空，退出", file=sys.stderr)
        return 2
    print("[hist] start leaders=%s poll=%ss base=%s" % (LEADERS, POLL, BASE), flush=True)
    states = {}
    for code in LEADERS:
        # 恢复已有状态（防止重启丢 open 记录）
        agg_path = paths(code)[1]
        prev = jload(agg_path, {})
        st = {"open": {}, "last": {}, "ticks": {}, "closed": 0,
              "closed_est": 0, "results": []}
        for o in (prev.get("open") or []):
            st["open"][o["subPosId"]] = o
            st["last"][o["subPosId"]] = o
            st["ticks"][o["subPosId"]] = o.get("samples", 1)
        for r in (prev.get("recent_closed") or []):
            st["results"].append(r)
        st["closed"] = prev.get("closed", 0)
        st["closed_est"] = prev.get("closed_estimated", 0)
        # 元信息每 6h 刷一次
        try:
            st["meta"] = fetch_leader_meta(code)
            st["capital"] = fetch_own_capital(code)
        except Exception as e:            # noqa: BLE001
            st["meta"] = {"uniqueCode": code, "error": str(e)}
            st["capital"] = {}
        states[code] = st
        print("[hist] %s meta=%s ownCapital=%s" % (
            code, (st["meta"] or {}).get("nickName"), (st["capital"] or {}).get("ownCapital")), flush=True)

    last_meta = time.time()
    while True:
        t0 = time.time()
        for code, st in states.items():
            try:
                if time.time() - last_meta > 6 * 3600:
                    st["meta"] = fetch_leader_meta(code)
                    st["capital"] = fetch_own_capital(code)
                a = step(code, st)
                print("[hist] %s open=%d closed=%d(est %d) margin=%s/own=%s" % (
                    code, a["open_count"], a["closed"], a["closed_estimated"],
                    a["open_margin_total"], a["margin_over_own_capital"]), flush=True)
            except Exception as e:        # noqa: BLE001
                print("[hist] %s ERR %s" % (code, e), flush=True)
        last_meta = time.time() if time.time() - last_meta > 6 * 3600 else last_meta
        dt = POLL - (time.time() - t0)
        time.sleep(max(2.0, dt))


if __name__ == "__main__":
    sys.exit(main() or 0)
