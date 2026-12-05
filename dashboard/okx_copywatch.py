#!/usr/bin/env python3
"""OKX Swap Lead Trader monitor: individual alerts + Top 10 resonance signals via Feishu webhook."""
import datetime
import json
import os
import sys
import time
import urllib.parse
import urllib.request

CONFIG_PATH = os.environ.get("OKX_CW_CONFIG", "/home/opc/okx-copywatch/config.json")
STATE_OUT = "/home/opc/muse-workspace/okx-copywatch.json"
MY_ACC_PATH = "/home/opc/muse-workspace/okx-my-account.json"
EVENTS_LOG = "/home/opc/muse-workspace/okx-copywatch-events.jsonl"
API_BASE = "https://www.okx.com/api/v5/copytrading"


def now_cst_str():
    dt = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    return dt.strftime("%Y-%m-%d %H:%M:%S +08:00")


def fmt_num(val, digits=2):
    try:
        v = float(val)
        if abs(v) >= 1000:
            return f"{v:,.{digits}f}"
        return f"{v:.{digits}f}".rstrip("0").rstrip(".") or "0"
    except Exception:
        return str(val or "-")


def okx_get(path, params):
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        f"{API_BASE}/{path}?{qs}",
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if str(data.get("code")) != "0":
        raise RuntimeError(f"OKX API error: {data}")
    return data.get("data") or []


def fetch_top_traders(limit=10):
    data = okx_get("public-lead-traders", {"instType": "SWAP", "sortType": "overview", "limit": str(limit)})
    ranks = (data[0].get("ranks") or []) if data else []
    return [
        {"name": r.get("nickName") or r.get("uniqueCode"), "uniqueCode": str(r.get("uniqueCode")), "portLink": r.get("portLink", "")}
        for r in ranks
        if r.get("uniqueCode")
    ]


def send_feishu(webhook, title, color, lines):
    if not webhook:
        return False
    card = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": color,
            },
            "elements": [
                {"tag": "markdown", "content": "\n".join(lines)},
            ],
        },
    }
    req = urllib.request.Request(
        webhook,
        data=json.dumps(card, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    return resp.status == 200 and '"code":0' in body.replace(" ", "")


def pos_key(p):
    return p.get("subPosId") or f"{p.get('instId')}:{p.get('posSide')}:{p.get('openTime')}"


def side_zh(side):
    return {"long": "做多 🟢", "short": "做空 🔴", "net": "单向"}.get(str(side).lower(), str(side))


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def load_my_followed():
    """Read actively copied OKX lead traders from okx-my-account.json."""
    try:
        with open(MY_ACC_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        out = []
        for c in (d.get("copied_lead_traders") or []):
            uc = str(c.get("uniqueCode") or "").strip()
            if uc:
                out.append({
                    "name": c.get("nickName") or uc,
                    "uniqueCode": uc,
                    "portLink": c.get("portLink", ""),
                })
        return out
    except Exception:
        return []


def write_state(snapshot):
    os.makedirs(os.path.dirname(STATE_OUT), exist_ok=True)
    tmp = STATE_OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, STATE_OUT)


def log_event(ev):
    os.makedirs(os.path.dirname(EVENTS_LOG), exist_ok=True)
    with open(EVENTS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def main():
    if "--test-webhook" in sys.argv:
        cfg = load_config()
        wh = cfg.get("feishu_webhook", "").strip()
        if not wh:
            print("NO_WEBHOOK_CONFIGURED")
            sys.exit(1)
        ok = send_feishu(
            wh,
            "🔥 OKX 带单共振监控已上线",
            "purple",
            [
                f"**单人秒推关注**：{', '.join(t['name'] for t in cfg.get('traders', []))}",
                f"**共振监控池**：排行榜 Top {cfg.get('auto_top_n', 10)} + 个人关注名单",
                f"**共振阈值**：≥ {cfg.get('resonance_min_traders', 2)} 位带单员同币种同方向",
                f"**轮询频率**：每 {cfg.get('interval_sec', 20)} 秒 · {now_cst_str()}",
            ],
        )
        print("WEBHOOK_TEST_OK" if ok else "WEBHOOK_TEST_FAILED")
        sys.exit(0 if ok else 2)

    prev_map = {}           # uniqueCode -> {pos_key: pos_dict}
    initialized = set()
    prev_resonance = {}     # (instId, posSide) -> set(uniqueCode)
    cached_top = []
    last_top_fetch = 0.0

    while True:
        try:
            cfg = load_config()
            interval = max(int(cfg.get("interval_sec", 20)), 10)
            webhook = (cfg.get("feishu_webhook") or "").strip()
            only_followed = bool(cfg.get("only_alert_followed", True))
            alert_res_feishu = bool(cfg.get("alert_resonance_feishu", False))
            followed_live = load_my_followed()
            if only_followed:
                # Strictly alert ONLY actively copied OKX traders (fallback to cfg.traders only if live file unavailable)
                direct_traders = followed_live if followed_live else (cfg.get("traders") or [])
            else:
                direct_traders = list(cfg.get("traders") or []) + [
                    f for f in followed_live if f["uniqueCode"] not in {str(t["uniqueCode"]).strip() for t in (cfg.get("traders") or [])}
                ]
            direct_codes = {str(t["uniqueCode"]).strip() for t in direct_traders}
            auto_top_n = int(cfg.get("auto_top_n", 10))
            min_res = max(int(cfg.get("resonance_min_traders", 2)), 2)

            if auto_top_n > 0 and (time.time() - last_top_fetch > 21600 or not cached_top):
                try:
                    cached_top = fetch_top_traders(auto_top_n)
                    last_top_fetch = time.time()
                except Exception as te:
                    print(f"[{now_cst_str()}] fetch_top_traders err: {te}", flush=True)

            # Merge followed (direct_alert=True) + top N (direct_alert=False)
            pool = {}
            for t in direct_traders:
                c = str(t["uniqueCode"]).strip()
                pool[c] = {"name": t.get("name") or c, "uniqueCode": c, "direct_alert": True, "portLink": t.get("portLink", "")}
            for t in cached_top:
                c = str(t["uniqueCode"]).strip()
                if c not in pool:
                    pool[c] = {"name": t.get("name") or c, "uniqueCode": c, "direct_alert": False, "portLink": t.get("portLink", "")}
                elif t.get("portLink") and not pool[c].get("portLink"):
                    pool[c]["portLink"] = t.get("portLink", "")

            snapshot = {
                "updated_at": now_cst_str(),
                "pool_size": len(pool),
                "resonance_min_traders": min_res,
                "resonance_signals": [],
                "traders": [],
            }

            # (instId, posSide) -> {uniqueCode: {"name": ..., "pos": ...}}
            buckets = {}

            for code, t in pool.items():
                name = t["name"]
                direct_alert = t["direct_alert"]
                try:
                    cur_list = okx_get("public-current-subpositions", {"instType": "SWAP", "uniqueCode": code})
                    hist_list = okx_get("public-subpositions-history", {"instType": "SWAP", "uniqueCode": code, "limit": "3"}) if direct_alert else []
                except Exception as e:
                    snapshot["traders"].append({"name": name, "uniqueCode": code, "error": str(e)})
                    continue

                cur_map = {pos_key(p): p for p in cur_list}

                # Populate resonance buckets
                for p in cur_list:
                    inst = p.get("instId") or ""
                    side = str(p.get("posSide") or "").lower()
                    if inst and side:
                        bk = (inst, side)
                        buckets.setdefault(bk, {})[code] = {"name": name, "portLink": t.get("portLink", ""), "pos": p}

                # Individual alerts only for direct_alert traders
                if direct_alert and code in initialized:
                    old_map = prev_map.get(code, {})
                    for k, p in cur_map.items():
                        if k not in old_map:
                            lines = [
                                f"**带单员**：{name} (`{code}`)",
                                f"**合约**：`{p.get('instId')}` · **{side_zh(p.get('posSide'))}** · `{fmt_num(p.get('lever'), 0)}x`",
                                f"**开仓均价**：`{fmt_num(p.get('openAvgPx'), 4)}`",
                                f"**持仓量 / 保证金**：`{fmt_num(p.get('subPos'), 4)}` / `{fmt_num(p.get('margin'), 2)} USDT`",
                                f"**时间**：{now_cst_str()}",
                            ]
                            log_event({"t": now_cst_str(), "trader": name, "action": "OPEN", "pos": p})
                            try:
                                send_feishu(webhook, f"🟢 OKX 新开仓 | {name} · {p.get('instId')}", "green", lines)
                            except Exception as we:
                                print("webhook err:", we, flush=True)
                        else:
                            old_p = old_map[k]
                            try:
                                old_sz = float(old_p.get("subPos") or 0)
                                new_sz = float(p.get("subPos") or 0)
                            except Exception:
                                old_sz = new_sz = 0
                            if abs(new_sz - old_sz) > 1e-8:
                                act = "加仓" if new_sz > old_sz else "减仓"
                                color = "blue" if new_sz > old_sz else "orange"
                                icon = "🔵" if new_sz > old_sz else "🟠"
                                lines = [
                                    f"**带单员**：{name} (`{code}`)",
                                    f"**合约**：`{p.get('instId')}` · **{side_zh(p.get('posSide'))}** · `{fmt_num(p.get('lever'), 0)}x`",
                                    f"**仓位变化**：`{fmt_num(old_sz, 4)}` → `{fmt_num(new_sz, 4)}`",
                                    f"**开仓均价**：`{fmt_num(old_p.get('openAvgPx'), 4)}` → `{fmt_num(p.get('openAvgPx'), 4)}`",
                                    f"**保证金**：`{fmt_num(p.get('margin'), 2)} USDT`",
                                    f"**时间**：{now_cst_str()}",
                                ]
                                log_event({"t": now_cst_str(), "trader": name, "action": act, "old": old_p, "new": p})
                                try:
                                    send_feishu(webhook, f"{icon} OKX {act} | {name} · {p.get('instId')}", color, lines)
                                except Exception as we:
                                    print("webhook err:", we, flush=True)

                    hist_by_id = {pos_key(h): h for h in hist_list}
                    for k, old_p in old_map.items():
                        if k not in cur_map:
                            h = hist_by_id.get(k) or {}
                            pnl = h.get("pnl")
                            pnl_ratio = h.get("pnlRatio")
                            close_px = h.get("closeAvgPx")
                            pnl_str = f"`{fmt_num(pnl, 2)} USDT` ({fmt_num(float(pnl_ratio)*100, 2)}%)" if pnl is not None and pnl_ratio is not None else "待同步"
                            lines = [
                                f"**带单员**：{name} (`{code}`)",
                                f"**合约**：`{old_p.get('instId')}` · **{side_zh(old_p.get('posSide'))}** · `{fmt_num(old_p.get('lever'), 0)}x`",
                                f"**开仓均价 → 平仓均价**：`{fmt_num(old_p.get('openAvgPx'), 4)}` → `{fmt_num(close_px, 4)}`",
                                f"**已实现盈亏**：{pnl_str}",
                                f"**时间**：{now_cst_str()}",
                            ]
                            log_event({"t": now_cst_str(), "trader": name, "action": "CLOSE", "old": old_p, "history": h})
                            try:
                                send_feishu(webhook, f"🔴 OKX 平仓 | {name} · {old_p.get('instId')}", "red", lines)
                            except Exception as we:
                                print("webhook err:", we, flush=True)

                prev_map[code] = cur_map
                initialized.add(code)
                snapshot["traders"].append({
                    "name": name,
                    "uniqueCode": code,
                    "direct_alert": direct_alert,
                    "portLink": t.get("portLink", ""),
                    "current_count": len(cur_list),
                    "current_positions": cur_list,
                    "recent_history": hist_list[:3],
                })
                time.sleep(0.15)

            # Evaluate resonance signals (>= min_res distinct traders on same instId + posSide)
            active_resonance = {}
            for (inst, side), members in sorted(buckets.items()):
                if len(members) >= min_res:
                    codes_set = set(members.keys())
                    active_resonance[(inst, side)] = codes_set
                    detail_list = []
                    lines = [
                        f"**合约**：`{inst}` · **{side_zh(side)}**",
                        f"**共振人数**：**{len(members)} 位**（监控池共 {len(pool)} 位）",
                        "**参与带单员明细**：",
                    ]
                    for mcode, info in members.items():
                        p = info["pos"]
                        mname = info["name"]
                        px = fmt_num(p.get("openAvgPx"), 4)
                        lev = fmt_num(p.get("lever"), 0)
                        mgn = fmt_num(p.get("margin"), 2)
                        lines.append(f"- **{mname}**：`{lev}x` · 均价 `{px}` · 保证金 `{mgn} USDT`")
                        detail_list.append({"name": mname, "uniqueCode": mcode, "portLink": info.get("portLink", ""), "openAvgPx": p.get("openAvgPx"), "lever": p.get("lever"), "margin": p.get("margin")})
                    lines.append(f"**时间**：{now_cst_str()}")

                    sig_obj = {"instId": inst, "posSide": side, "count": len(members), "traders": detail_list}
                    snapshot["resonance_signals"].append(sig_obj)

                    prev_set = prev_resonance.get((inst, side), set())
                    # Alert when newly hitting threshold OR a new trader joins the resonance
                    if not prev_set or (codes_set - prev_set):
                        tag = "新共振" if not prev_set else f"共振升级 ({len(prev_set)}→{len(codes_set)}人)"
                        log_event({"t": now_cst_str(), "action": "RESONANCE", "tag": tag, "signal": sig_obj})
                        if alert_res_feishu:
                            try:
                                send_feishu(webhook, f"🔥 OKX {tag} | {inst} {side_zh(side)} ({len(members)}人)", "purple", lines)
                            except Exception as we:
                                print("webhook resonance err:", we, flush=True)

            prev_resonance = active_resonance
            write_state(snapshot)
            time.sleep(interval)
        except Exception as e:
            print(f"[{now_cst_str()}] loop error: {e}", flush=True)
            time.sleep(20)


if __name__ == "__main__":
    main()
