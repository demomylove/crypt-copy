#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
global_scout.py — 全球低相关招人渠道扫描（零 API Key、零订阅费）
1. Polymarket 预测市场聪明钱：Data API v2 月度/历史盈利榜 + 头部钱包实时持仓 + 24h 热门宏观事件盘口
2. Drift (Solana) 链上金库：直连 Solana Mainnet RPC 解码 drift-vaults 程序全部 Vault 账户
输出：/home/opc/okx-paper-copy/global_scout.json
"""
import base64
import hashlib
import json
import os
import struct
import time
import urllib.request
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_JSON = os.path.join(BASE_DIR, "global_scout.json")
UA = {"User-Agent": "Mozilla/5.0 (global-scout/1.0)"}

PM_DATA = "https://data-api.polymarket.com"
PM_GAMMA = "https://gamma-api.polymarket.com"
SOLANA_RPC = os.environ.get("SOLANA_RPC", "https://api.mainnet-beta.solana.com")
DRIFT_VAULTS_PROGRAM = "vAuLTsyrvSfZRuRB3XgvkPwNGgYSs9YRYymVebLKoxR"
B58_ALPH = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http_json(url, data=None, timeout=15, retries=2):
    last = None
    for i in range(retries + 1):
        try:
            hdr = dict(UA)
            body = None
            if data is not None:
                body = json.dumps(data).encode("utf-8")
                hdr["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=body, headers=hdr)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
            time.sleep(1.5 * (i + 1) if "429" in str(e) else 0.6)
    raise last


def b58encode(b):
    n = int.from_bytes(b, "big")
    s = ""
    while n:
        n, r = divmod(n, 58)
        s = B58_ALPH[r] + s
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + s


# ---------------------------------------------------------------- Polymarket
def scan_polymarket(top_n=25, min_volume=50000.0):
    out = {"ok": False, "updated_at": utc_now(), "items": [], "hot_markets": [], "note": ""}
    try:
        month = (http_json(f"{PM_DATA}/v2/leaderboard?time_period=month&sort_by=pnl&limit=200") or {}).get("data") or []
        alltime = (http_json(f"{PM_DATA}/v2/leaderboard?time_period=all&sort_by=pnl&limit=500") or {}).get("data") or []
    except Exception as e:
        out["note"] = f"排行榜拉取失败: {str(e)[:80]}"
        return out

    all_map = {str(x.get("user_id") or "").lower(): x for x in alltime}
    cands = []
    for x in month:
        uid = str(x.get("user_id") or "").lower()
        pnl_m = float(x.get("pnl") or 0.0)
        vol_m = float(x.get("volume") or 0.0)
        a = all_map.get(uid) or {}
        pnl_all = float(a.get("pnl") or 0.0) if a else None
        vol_all = float(a.get("volume") or 0.0) if a else None
        if pnl_m <= 0 or vol_m < min_volume:
            continue
        if pnl_all is not None and pnl_all <= 0:
            continue
        edge_m = pnl_m / vol_m if vol_m > 0 else 0.0
        edge_all = (pnl_all / vol_all) if (pnl_all and vol_all) else None
        # 一致性评分：月度+历史双盈利、收益/成交额效率（剔除刷量与单把梭哈）
        score = min(40.0, edge_m * 200.0) + (25.0 if pnl_all and pnl_all > 0 else 10.0)
        score += min(20.0, (edge_all or 0.0) * 150.0)
        score += min(15.0, (vol_m / 1_000_000.0) * 5.0)
        cands.append({
            "address": uid,
            "name": x.get("user_name") or (uid[:6] + ".." + uid[-4:]),
            "x_username": x.get("x_username") or "",
            "verified": bool(x.get("verified")),
            "rank_month": int(x.get("rank") or 0),
            "pnl_month": round(pnl_m, 0),
            "volume_month": round(vol_m, 0),
            "edge_month_pct": round(edge_m * 100.0, 2),
            "pnl_all": round(pnl_all, 0) if pnl_all is not None else None,
            "volume_all": round(vol_all, 0) if vol_all is not None else None,
            "edge_all_pct": round(edge_all * 100.0, 2) if edge_all is not None else None,
            "score": round(score, 1),
            "url": f"https://polymarket.com/profile/{uid}",
        })
    cands.sort(key=lambda c: c["score"], reverse=True)
    cands = cands[:top_n]

    # 头部钱包实时持仓（前 10 名，限速）
    for c in cands[:10]:
        try:
            pos = (http_json(f"{PM_DATA}/v2/positions?user={c['address']}&limit=50") or {}).get("data") or []
            live = [p for p in pos if float(p.get("current_size") or 0) > 0]
            val = sum(float(p.get("current_size") or 0) * float(p.get("current_price") or 0) for p in live)
            top = max(live, key=lambda p: float(p.get("current_size") or 0) * float(p.get("current_price") or 0), default=None)
            c["open_positions"] = len(live)
            c["open_value"] = round(val, 0)
            if top:
                c["top_position"] = {
                    "title": top.get("title") or top.get("market_title") or top.get("slug") or "",
                    "outcome": top.get("outcome") or "",
                    "value": round(float(top.get("current_size") or 0) * float(top.get("current_price") or 0), 0),
                    "avg_price": float(top.get("avg_price") or 0),
                    "current_price": float(top.get("current_price") or 0),
                }
            time.sleep(0.25)
        except Exception:
            continue

    # 24h 热门宏观/事件盘口（市场共识概率雷达）
    try:
        mk = http_json(f"{PM_GAMMA}/markets?active=true&closed=false&order=volume24hr&ascending=false&limit=15") or []
        for m in mk:
            try:
                prices = json.loads(m.get("outcomePrices") or "[]")
                outcomes = json.loads(m.get("outcomes") or "[]")
            except Exception:
                prices, outcomes = [], []
            yes = float(prices[0]) if prices else None
            out["hot_markets"].append({
                "question": m.get("question") or "",
                "outcome0": outcomes[0] if outcomes else "Yes",
                "prob0_pct": round(yes * 100.0, 1) if yes is not None else None,
                "volume24h": round(float(m.get("volume24hr") or 0), 0),
                "liquidity": round(float(m.get("liquidityNum") or m.get("liquidity") or 0), 0),
                "end_date": (m.get("endDate") or "")[:10],
                "url": f"https://polymarket.com/event/{m.get('slug') or ''}",
            })
    except Exception:
        pass

    out["ok"] = True
    out["scanned_month"] = len(month)
    out["scanned_all"] = len(alltime)
    out["items"] = cands
    out["note"] = (f"口径：月度盈利榜 {len(month)} 人 × 历史榜 {len(alltime)} 人交叉；"
                   f"要求月度&历史双盈利、月成交额 ≥ ${min_volume:,.0f}，按收益效率(PnL/成交额)+一致性打分")
    return out


# ---------------------------------------------------------------- Drift Vaults (Solana)
def _i64(d, o):
    return struct.unpack_from("<q", d, o)[0]


def _u64(d, o):
    return struct.unpack_from("<Q", d, o)[0]


def _u32(d, o):
    return struct.unpack_from("<I", d, o)[0]


def scan_drift_vaults(top_n=25, min_net_deposits=5000.0):
    out = {"ok": False, "updated_at": utc_now(), "items": [], "note": ""}
    disc = hashlib.sha256(b"account:Vault").digest()[:8]
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "getProgramAccounts",
        "params": [DRIFT_VAULTS_PROGRAM, {"encoding": "base64", "filters": [{"memcmp": {"offset": 0, "bytes": b58encode(disc)}}]}],
    }
    try:
        res = http_json(SOLANA_RPC, data=payload, timeout=30).get("result") or []
    except Exception as e:
        out["note"] = f"Solana RPC 拉取失败: {str(e)[:80]}"
        return out

    now = time.time()
    rows = []
    other_mkt = 0
    for acc in res:
        try:
            d = base64.b64decode(acc["account"]["data"][0])
            if len(d) < 472:
                continue
            spot_idx = struct.unpack_from("<H", d, 468)[0]
            if spot_idx != 0:  # 仅统计 USDC 计价金库（6 位小数，可直接美元化）
                other_mkt += 1
                continue
            name = d[8:40].rstrip(b" \0").decode("utf-8", errors="replace").strip()
            manager = b58encode(d[72:104])
            init_ts = _i64(d, 344)
            net_dep = _i64(d, 352) / 1e6
            mgr_net_dep = _i64(d, 360) / 1e6
            tot_dep = _u64(d, 368) / 1e6
            tot_wd = _u64(d, 376) / 1e6
            mgr_profit_share = _u64(d, 408) / 1e6
            max_tokens = _u64(d, 328) / 1e6
            mgmt_fee = _i64(d, 336) / 1e6
            profit_share = _u32(d, 460) / 1e6
            hurdle = _u32(d, 464) / 1e6
            permissioned = bool(d[471])
            age_days = (now - init_ts) / 86400.0 if 1.5e9 < init_ts < now + 86400 else None
            if net_dep < min_net_deposits or permissioned:
                continue
            # 管理人只有在储户盈利(超过高水位)时才能计提业绩分成 → 反推储户已兑现累计盈利
            implied_profit = (mgr_profit_share / profit_share) if profit_share > 0 else 0.0
            skin = (mgr_net_dep / net_dep * 100.0) if net_dep > 0 else 0.0
            score = 0.0
            score += min(35.0, (implied_profit / max(net_dep, 1.0)) * 100.0)          # 已兑现盈利 / 当前净入金
            score += min(25.0, (net_dep / 1_000_000.0) * 12.0)                        # 资金规模（市场投票）
            score += min(20.0, (age_days or 0.0) / 365.0 * 20.0)                      # 运行时长
            score += min(20.0, max(skin, 0.0) * 1.0)                                  # 管理人跟投比例
            tier = "S" if score >= 70 else ("A" if score >= 55 else ("B" if score >= 40 else "C"))
            rows.append({
                "name": name,
                "address": acc["pubkey"],
                "manager": manager,
                "net_deposits": round(net_dep, 0),
                "total_deposits": round(tot_dep, 0),
                "total_withdraws": round(tot_wd, 0),
                "manager_net_deposits": round(mgr_net_dep, 0),
                "manager_skin_pct": round(skin, 1),
                "implied_realized_profit": round(implied_profit, 0),
                "manager_profit_share_paid": round(mgr_profit_share, 0),
                "profit_share_pct": round(profit_share * 100.0, 1),
                "management_fee_pct": round(mgmt_fee * 100.0, 2),
                "hurdle_pct": round(hurdle * 100.0, 2),
                "max_capacity": round(max_tokens, 0),
                "age_days": round(age_days, 0) if age_days is not None else None,
                "score": round(score, 1),
                "tier": tier,
                "url": f"https://app.drift.trade/vaults/strategy-vaults/{acc['pubkey']}",
            })
        except Exception:
            continue

    rows.sort(key=lambda r: r["score"], reverse=True)
    out["ok"] = True
    out["total_scanned"] = len(res)
    out["usdc_passed"] = len(rows)
    out["non_usdc_skipped"] = other_mkt
    out["items"] = rows[:top_n]
    out["note"] = (f"口径：Solana 主网 RPC 直读 drift-vaults 程序 {len(res)} 只金库账户；仅 USDC 计价、公开可申购、"
                   f"净入金 ≥ ${min_net_deposits:,.0f}；已兑现盈利 = 管理人累计业绩分成 ÷ 分成比例（链上快照，暂无净值曲线）")
    return out


def main():
    t0 = time.time()
    prev = {}
    try:
        with open(OUT_JSON, "r", encoding="utf-8") as f:
            prev = json.load(f)
    except Exception:
        pass
    pm = scan_polymarket()
    if not pm.get("ok") and prev.get("polymarket", {}).get("ok"):
        pm = dict(prev["polymarket"], stale=True, note=pm.get("note"))
    dv = scan_drift_vaults()
    if not dv.get("ok") and prev.get("drift_vaults", {}).get("ok"):
        dv = dict(prev["drift_vaults"], stale=True, note=dv.get("note"))
    out = {"updated_at": utc_now(), "elapsed_sec": round(time.time() - t0, 1), "polymarket": pm, "drift_vaults": dv}
    tmp = f"{OUT_JSON}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUT_JSON)

    print(f"=== Polymarket 聪明钱 ({len(pm.get('items') or [])}) ===")
    for i, c in enumerate((pm.get("items") or [])[:10], 1):
        tp = (c.get("top_position") or {}).get("title", "")[:36]
        print(f"{i:2d}. {c['name'][:18]:18s} 月盈 ${c['pnl_month']:>11,.0f} 效率 {c['edge_month_pct']:5.2f}% 历史 ${c['pnl_all'] or 0:>12,.0f} 分 {c['score']:5.1f} | {tp}")
    print(f"\n=== Polymarket 24h 热门盘口 ({len(pm.get('hot_markets') or [])}) ===")
    for m in (pm.get("hot_markets") or [])[:6]:
        print(f"  {m['prob0_pct']}% {m['outcome0']} | ${m['volume24h']:,.0f} | {m['question'][:60]}")
    print(f"\n=== Drift 金库 ({dv.get('usdc_passed', 0)} / {dv.get('total_scanned', 0)}) ===")
    for i, v in enumerate((dv.get("items") or [])[:10], 1):
        print(f"{i:2d}. [{v['tier']} {v['score']:5.1f}] {v['name'][:24]:24s} 净入金 ${v['net_deposits']:>12,.0f} 已兑现盈利 ${v['implied_realized_profit']:>10,.0f} 跟投 {v['manager_skin_pct']:5.1f}% 运行 {v['age_days']}天")
    print(f"\nelapsed={out['elapsed_sec']}s")


if __name__ == "__main__":
    main()
