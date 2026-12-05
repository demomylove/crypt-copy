#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fast_unmask.py — 首分钟判据：用「45–60 秒成交量脉冲 + 方向性动量」把隐藏持仓缩到 1 个币种。

思路（与截面回归完全独立，故可互相验证）：
  他在 T0 市价开 100,000 U 名义仓 →  目标币在开仓后 60 秒内会出现一次量能脉冲，
  且价格朝 posSide 不利方向瞬间移动。脉冲强度用「本窗口成交量 / 该币 24h 平均同长度成交量」衡量，
  方向用「本窗口收益率 / 该币 1 分钟收益率标准差」衡量，两者相乘取 top1。

用法：
  python3 fast_unmask.py --selftest                 # 实盘扫一遍，验证耗时与链路
  python3 fast_unmask.py --sub 4143997785858441216 # 对指定持仓立刻跑一次
  python3 fast_unmask.py --window 45 --top 12       # 调窗口与候选数
输出：JSON 一行，含 top5、置信度、耗时。
"""
import argparse, json, math, sys, time, urllib.request, concurrent.futures as cf

BASE = "https://www.okx.com"
TICK = BASE + "/api/v5/market/tickers?instType=SWAP"
CANDLE = BASE + "/api/v5/market/candles?instId=%s&bar=1m&limit=40"
SUBPOS = BASE + "/api/v5/copytrading/public-current-subpositions?instType=SWAP&uniqueCode="
UA = {"User-Agent": "Mozilla/5.0"}


def get(url, timeout=6):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


HIST = BASE + "/api/v5/copytrading/public-subpositions-history?instType=SWAP&uniqueCode=%s"
_HIST_CACHE = {"ts": 0, "set": set()}


def history_coins(code):
    """他历史成交过的币种集合（先验；一天缓存一次）。"""
    if time.time() - _HIST_CACHE["ts"] < 86400 and _HIST_CACHE["set"]:
        return _HIST_CACHE["set"]
    try:
        st = set()
        for x in get(HIST % code)["data"]:
            if x.get("instId"):
                st.add(x["instId"])
        if st:
            _HIST_CACHE.update(ts=time.time(), set=st)
    except Exception:
        pass
    return _HIST_CACHE["set"]


def tickers():
    d = get(TICK)["data"]
    out = {}
    for x in d:
        iid = x["instId"]
        if not iid.endswith("-USDT-SWAP"):
            continue
        try:
            last = float(x["last"] or 0)
            vc = float(x.get("volCcy24h") or 0)
            out[iid] = {"last": last, "vol_usd": vc * last if vc else 0.0}
        except Exception:
            continue
    return out


def sigma1m(iid):
    """该币 1 分钟对数收益的标准差（用最近 60 根 1m 收盘）。"""
    try:
        d = get(CANDLE % iid)["data"]
        cl = [float(r[4]) for r in d][::-1]
        r = [math.log(cl[i + 1] / cl[i]) for i in range(len(cl) - 1) if cl[i] > 0]
        if len(r) < 10:
            return None
        m = sum(r) / len(r)
        return math.sqrt(sum((x - m) ** 2 for x in r) / len(r)) or None
    except Exception:
        return None


def pos_side(sub_id, code):
    try:
        for p in get(SUBPOS + code)["data"]:
            if p.get("subPosId") == sub_id:
                return p.get("posSide"), float(p.get("margin") or 0), int(p.get("lever") or 1)
    except Exception:
        pass
    return None, 0.0, 1


def run(window=40, top=12, code="B74FC756C8EE894B", side="short", notional=100000.0):
    t_start = time.time()
    s0 = tickers()
    time.sleep(window)
    s1 = tickers()
    t_snap = time.time() - t_start

    # 1) 量能脉冲 + 收益率，初筛
    cand = []
    for iid, a in s1.items():
        b = s0.get(iid)
        if not b or a["last"] <= 0 or b["last"] <= 0:
            continue
        dv = (a["vol_usd"] - b["vol_usd"]) if a["vol_usd"] >= b["vol_usd"] else 0.0
        if dv < 40000 or a["vol_usd"] < 2e6:   # 他的单是 10 万 U 名义，40s 内不可能完全看不见
            continue
        # 24h 平均同长度成交量
        base = a["vol_usd"] / (86400.0 / window)
        spike = dv / base if base > 0 else 0.0
        ret = math.log(a["last"] / b["last"])
        cand.append({"instId": iid, "spike": spike, "ret": ret, "dv_usd": dv, "last": a["last"]})
    if not cand:
        return {"ok": False, "err": "no candidates", "elapsed": round(time.time() - t_start, 1)}

    # 2) 方向对齐：short 开仓 → 价格下压 → ret<0；long 开仓 → ret>0
    want = -1.0 if side == "short" else 1.0
    for c in cand:
        c["dir"] = 1.0 if c["ret"] * want > 0 else 0.0
    cand.sort(key=lambda c: -c["spike"])
    short_list = cand[:max(top * 3, 30)]

    # 3) 量能显著性 + 历史币先验
    prior = history_coins(code)
    a_exp = {c["instId"]: (s1[c["instId"]]["vol_usd"] / (86400.0 / window)) for c in short_list}
    # 4) 用 1m 波动率做标准化（并发拉 K 线）
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        sig = dict(zip([c["instId"] for c in short_list], ex.map(sigma1m, [c["instId"] for c in short_list])))
    for c in short_list:
        s = sig.get(c["instId"])
        c["sigma"] = s
        c["z"] = (abs(c["ret"]) / s) if s else 0.0
        exp = a_exp.get(c["instId"], 0.0)
        c["zvol"] = (c["dv_usd"] - exp) / math.sqrt(exp) if exp > 1 else 0.0
        # 三分量连续打分（避免饱和并列）：
        #   s_vol  本窗口成交额相对他的名义仓位（100k U）→ 匹配度
        #   s_z    收益率相对该币 1m 波动的显著性
        #   s_spk  量能脉冲相对 24h 自身均值的倍数
        # 方向不符的乘 0.12 硬惩罚，但仍保留可排序性
        s_vol = min(1.0, max(c["zvol"], 0.0) / 8.0)
        s_prior = 1.0 if c["instId"] in prior else 0.35
        s_z = min(1.0, c["z"] / 2.5)
        s_spk = min(1.0, math.log1p(max(c["spike"] - 1.0, 0.0)) / math.log1p(8.0))
        c["dir"] = 1.0 if c["ret"] * want > 0 else 0.0
        raw = 0.40 * s_vol + 0.30 * s_z + 0.15 * s_prior + 0.15 * s_spk
        c["score"] = raw * (1.0 if c["dir"] else 0.12)
        c["prior"] = s_prior>=1.0
    short_list.sort(key=lambda c: -c["score"])
    top5 = short_list[:3]
    best = top5[0] if top5 else None
    gap = (best["score"] - top5[1]["score"]) if len(top5) > 1 else 0.0
    conf = 0.0
    if best:
        # 归一化置信度：方向对 + 波动显著 + 与次名有差距
        conf = min(1.0, 0.35 * best["dir"] + 0.30 * min(best["z"] / 3.0, 1.0)
                   + 0.35 * min(gap / 1.5, 1.0)) if best["dir"] else 0.0
    return {
        "ok": True, "elapsed": round(time.time() - t_start, 1), "snapshot": round(t_snap, 1),
        "window": window, "side": side, "n_cand": len(cand),
        "instId": best["instId"] if best else None, "conf": round(conf, 3), "gap": round(gap, 3),
        "mode": "shortlist", "prior_size": len(prior),
        "shortlist": [{"instId": c["instId"], "score": round(c["score"], 3), "spike": round(c["spike"], 2),
                      "ret_bp": round(c["ret"] * 1e4, 1), "z_px": round(c["z"], 2), "z_vol": round(c["zvol"], 1),
                      "dv_usd": int(c["dv_usd"]), "in_history": bool(c.get("prior"))}
                     for c in top5],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--window", type=int, default=40)
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--code", default="B74FC756C8EE894B")
    ap.add_argument("--sub", default=None, help="指定 subPosId，自动读方向/保证金")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--regress", action="store_true", help="先验收窄回归快路径")
    a = ap.parse_args()
    side, margin, lever = "short", 0.0, 1
    if a.sub:
        side, margin, lever = pos_side(a.sub, a.code)
        if not side:
            print(json.dumps({"ok": False, "err": "subPos not found"})); return
    if a.regress and a.sub:
        print(json.dumps(run_regress(a.sub, a.code, window=a.window, interval=2.5), ensure_ascii=False))
        return
    notional = (margin * lever) if margin else 100000.0
    r = run(a.window, a.top, a.code, side, notional)
    r["notional"] = round(notional, 0)
    print(json.dumps(r, ensure_ascii=False))


if __name__ == "__main__":
    main()


# ---------------- 先验收窄回归（真正有分辨力的 <60s 路径） ----------------
MARK = BASE + "/api/v5/public/mark-price?instType=SWAP"


def run_regress(sub_id, code, window=60, interval=2.5, min_pts=16):
    """把候选集从 542 收窄到「他历史做过的币」再跑同一套截面回归：
    候选少了，需要的点数就少 → 首次判定从 270s 压到 window 秒。"""
    t0 = time.time()
    prior = set(history_coins(code))
    while True:
        try:
            pos = [p for p in get(SUBPOS + code)["data"] if p.get("subPosId") == sub_id]
            if not pos:
                return {"ok": False, "err": "closed", "elapsed": round(time.time() - t0, 1)}
            side, margin, lever = pos[0].get("posSide"), float(pos[0].get("margin") or 0), int(pos[0].get("lever") or 1)
            break
        except Exception as e:
            return {"ok": False, "err": "subpos:%s" % e}
    want = -1.0 if side == "short" else 1.0
    samples, u = [], []
    while time.time() - t0 < window or len(samples) < min_pts:
        ti = time.time()
        try:
            mk = {x["instId"]: float(x["markPx"]) for x in get(MARK)["data"]
                  if x["instId"].endswith("-USDT-SWAP") and (not prior or x["instId"] in prior)}
            cur = [p for p in get(SUBPOS + code)["data"] if p.get("subPosId") == sub_id]
            if not cur:
                break
            samples.append(mk)
            u.append(float(cur[0].get("uplRatio") or 0))
        except Exception:
            pass
        time.sleep(max(0, interval - (time.time() - ti)))
    if len(samples) < 10:
        return {"ok": False, "err": "too few points", "n": len(samples), "elapsed": round(time.time() - t0, 1)}
    du = [(u[i + 1] - u[i]) * want for i in range(len(u) - 1)]
    rows = []
    for iid in samples[0]:
        ser = [s.get(iid) for s in samples]
        if any(v is None or v <= 0 for v in ser) or len(set(ser)) < 0.5 * len(ser):
            continue
        r = [math.log(ser[i + 1] / ser[i]) for i in range(len(ser) - 1)]
        if any(abs(x) > 0.05 for x in r):
            continue
        n = len(r)
        mr, mu = sum(r) / n, sum(du) / n
        cr = sum((r[i] - mr) * (du[i] - mu) for i in range(n))
        vr = sum((x - mr) ** 2 for x in r)
        vu = sum((x - mu) ** 2 for x in du)
        if vr <= 0 or vu <= 0:
            continue
        c = cr / math.sqrt(vr * vu)
        rows.append((c, iid, ser[-1]))
    if not rows:
        return {"ok": False, "err": "no rows", "elapsed": round(time.time() - t0, 1)}
    rows.sort(key=lambda x: -abs(x[0]))
    best = rows[0]
    gap = abs(best[0]) - abs(rows[1][0]) if len(rows) > 1 else 0
    openpx = best[2] / (1 + best[0] * (u[-1] * want)) if best[0] != 0 else None
    ok = abs(best[0]) >= 0.85 and gap >= 0.35
    return {"ok": True, "mode": "prior-regress", "elapsed": round(time.time() - t0, 1),
            "n_pts": len(samples), "n_cand": len(rows), "interval": interval,
            "prior_size": len(prior), "instId": best[1], "corr": round(best[0], 4),
            "gap": round(gap, 3), "decided": bool(ok),
            "runner": rows[1][1] if len(rows) > 1 else None,
            "runner_corr": round(rows[1][0], 4) if len(rows) > 1 else None,
            "top5": [{"instId": r[1], "corr": round(r[0], 4)} for r in rows[:5]]}
