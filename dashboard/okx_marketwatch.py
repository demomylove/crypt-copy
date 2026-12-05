#!/usr/bin/env python3
"""15s OKX perpetual market monitor: 5m spike, extreme funding rate, and target price alerts."""
import collections
import datetime
import json
import os
import sys
import time
import urllib.parse
import urllib.request

CONFIG_PATH = os.environ.get("OKX_MW_CONFIG", "/home/opc/okx-copywatch/market_config.json")
COPYWATCH_CONFIG = "/home/opc/okx-copywatch/config.json"
STATE_OUT = "/home/opc/muse-workspace/okx-market.json"
EVENTS_LOG = "/home/opc/muse-workspace/okx-market-events.jsonl"
API_BASE = "https://www.okx.com/api/v5"


def now_cst_str():
    dt = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    return dt.strftime("%Y-%m-%d %H:%M:%S +08:00")


def fmt_px(val):
    try:
        v = float(val)
        if v >= 1000:
            return f"{v:,.2f}"
        if v >= 10:
            return f"{v:.3f}".rstrip("0").rstrip(".")
        return f"{v:.5f}".rstrip("0").rstrip(".")
    except Exception:
        return str(val or "-")


def okx_get(path, params):
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"{API_BASE}/{path}?{qs}", headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if str(data.get("code")) != "0":
        raise RuntimeError(f"OKX API error: {data}")
    return data.get("data") or []


def get_webhook(cfg):
    wh = (cfg.get("feishu_webhook") or "").strip()
    if not wh and os.path.isfile(COPYWATCH_CONFIG):
        try:
            with open(COPYWATCH_CONFIG, "r", encoding="utf-8") as f:
                wh = (json.load(f).get("feishu_webhook") or "").strip()
        except Exception:
            pass
    return wh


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


def log_event(ev):
    os.makedirs(os.path.dirname(EVENTS_LOG), exist_ok=True)
    with open(EVENTS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def write_state(snapshot):
    os.makedirs(os.path.dirname(STATE_OUT), exist_ok=True)
    tmp = STATE_OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, STATE_OUT)


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def main():
    if "--test-webhook" in sys.argv:
        cfg = load_config()
        wh = get_webhook(cfg)
        syms = [s["instId"].replace("-USDT-SWAP", "") for s in cfg.get("symbols", [])]
        ok = send_feishu(
            wh,
            "⚡ OKX 极端行情与价格监控已上线",
            "turquoise",
            [
                f"**监控合约**：{', '.join(syms)}",
                f"**5 分钟急涨急跌**：BTC/ETH ±2%，其他 ±3%（冷却 15 分钟）",
                f"**极端资金费率**：单期超过 ±{cfg.get('funding_abs_pct', 0.05)}%",
                f"**轮询频率**：每 {cfg.get('interval_sec', 15)} 秒 · {now_cst_str()}",
            ],
        )
        print("WEBHOOK_TEST_OK" if ok else "WEBHOOK_TEST_FAILED")
        sys.exit(0 if ok else 2)

    history = {}          # instId -> deque([(ts, price)])
    cooldowns = {}        # alert_key -> last_sent_ts
    funding_cache = {}    # instId -> {"rate": float, "next_ts": str}
    last_funding_fetch = 0.0

    while True:
        try:
            cfg = load_config()
            interval = max(int(cfg.get("interval_sec", 15)), 5)
            spike_cd = int(cfg.get("spike_cooldown_sec", 900))
            funding_cd = int(cfg.get("funding_cooldown_sec", 7200))
            funding_thr = float(cfg.get("funding_abs_pct", 0.05)) / 100.0
            webhook = get_webhook(cfg)
            symbols = cfg.get("symbols") or []

            now_ts = time.time()
            need_funding = (now_ts - last_funding_fetch) >= 120

            # Batch fetch all SWAP tickers in 1 HTTP call
            all_tickers = okx_get("market/tickers", {"instType": "SWAP"})
            tmap = {t.get("instId"): t for t in all_tickers}

            snapshot = {"updated_at": now_cst_str(), "markets": []}

            for item in symbols:
                inst = item["instId"]
                spike_pct = float(item.get("spike_5m_pct", 3.0))
                above = item.get("above")
                below = item.get("below")
                tk = tmap.get(inst)
                if not tk:
                    continue

                last_px = float(tk.get("last") or 0)
                open24 = float(tk.get("open24h") or 0)
                chg24 = ((last_px - open24) / open24 * 100.0) if open24 > 0 else 0.0

                dq = history.setdefault(inst, collections.deque())
                dq.append((now_ts, last_px))
                while dq and (now_ts - dq[0][0]) > 310:
                    dq.popleft()

                # 1. 5-minute spike check
                if len(dq) >= 2 and (now_ts - dq[0][0]) >= 60:
                    base_px = dq[0][1]
                    if base_px > 0:
                        chg5 = (last_px - base_px) / base_px * 100.0
                        if abs(chg5) >= spike_pct:
                            ck = f"spike:{inst}"
                            if now_ts - cooldowns.get(ck, 0) >= spike_cd:
                                cooldowns[ck] = now_ts
                                up = chg5 > 0
                                icon = "🚀" if up else "💥"
                                label = "5分钟急涨" if up else "5分钟急跌"
                                color = "green" if up else "red"
                                lines = [
                                    f"**合约**：`{inst}`",
                                    f"**5 分钟变动**：**{chg5:+.2f}%**（`{fmt_px(base_px)}` → `{fmt_px(last_px)}`）",
                                    f"**24h 涨跌幅**：`{chg24:+.2f}%`",
                                    f"**时间**：{now_cst_str()}",
                                ]
                                log_event({"t": now_cst_str(), "type": "SPIKE_5M", "instId": inst, "chg5_pct": round(chg5, 2), "last": last_px})
                                try:
                                    send_feishu(webhook, f"{icon} {label} | {inst} ({chg5:+.2f}%)", color, lines)
                                except Exception as we:
                                    print("webhook spike err:", we, flush=True)

                # 2. Target price breakout check
                if above is not None and last_px >= float(above):
                    ck = f"above:{inst}:{above}"
                    if now_ts - cooldowns.get(ck, 0) >= 3600:
                        cooldowns[ck] = now_ts
                        lines = [
                            f"**合约**：`{inst}`",
                            f"**向上突破目标价**：`{fmt_px(above)}`（当前价 `{fmt_px(last_px)}`）",
                            f"**24h 涨跌幅**：`{chg24:+.2f}%`",
                            f"**时间**：{now_cst_str()}",
                        ]
                        log_event({"t": now_cst_str(), "type": "BREAK_ABOVE", "instId": inst, "target": above, "last": last_px})
                        try:
                            send_feishu(webhook, f"🎯 突破上线 | {inst} ≥ {fmt_px(above)}", "green", lines)
                        except Exception as we:
                            print("webhook above err:", we, flush=True)

                if below is not None and last_px <= float(below):
                    ck = f"below:{inst}:{below}"
                    if now_ts - cooldowns.get(ck, 0) >= 3600:
                        cooldowns[ck] = now_ts
                        lines = [
                            f"**合约**：`{inst}`",
                            f"**向下跌破目标价**：`{fmt_px(below)}`（当前价 `{fmt_px(last_px)}`）",
                            f"**24h 涨跌幅**：`{chg24:+.2f}%`",
                            f"**时间**：{now_cst_str()}",
                        ]
                        log_event({"t": now_cst_str(), "type": "BREAK_BELOW", "instId": inst, "target": below, "last": last_px})
                        try:
                            send_feishu(webhook, f"🎯 跌破下线 | {inst} ≤ {fmt_px(below)}", "red", lines)
                        except Exception as we:
                            print("webhook below err:", we, flush=True)

                # 3. Funding rate check (every 2 min)
                if need_funding:
                    try:
                        fr_data = okx_get("public/funding-rate", {"instId": inst})
                        if fr_data:
                            fr = float(fr_data[0].get("fundingRate") or 0)
                            funding_cache[inst] = {"rate": fr, "pct": round(fr * 100.0, 4)}
                            if abs(fr) >= funding_thr:
                                ck = f"funding:{inst}"
                                if now_ts - cooldowns.get(ck, 0) >= funding_cd:
                                    cooldowns[ck] = now_ts
                                    mood = "多头极度拥挤（费率偏高）" if fr > 0 else "空头极度拥挤（费率偏负）"
                                    lines = [
                                        f"**合约**：`{inst}` · 当前价 `{fmt_px(last_px)}`",
                                        f"**当前资金费率**：**{fr*100:+.4f}%**（{mood}）",
                                        f"**告警阈值**：`±{funding_thr*100:.2f}%`",
                                        f"**时间**：{now_cst_str()}",
                                    ]
                                    log_event({"t": now_cst_str(), "type": "FUNDING_EXTREME", "instId": inst, "funding_pct": round(fr*100, 4)})
                                    try:
                                        send_feishu(webhook, f"⚠️ 资金费率极端 | {inst} ({fr*100:+.4f}%)", "orange", lines)
                                    except Exception as we:
                                        print("webhook funding err:", we, flush=True)
                    except Exception:
                        pass

                snapshot["markets"].append({
                    "instId": inst,
                    "last": last_px,
                    "chg24h_pct": round(chg24, 2),
                    "funding_pct": funding_cache.get(inst, {}).get("pct"),
                    "spike_5m_pct": spike_pct,
                    "above": above,
                    "below": below,
                })

            if need_funding:
                last_funding_fetch = now_ts

            write_state(snapshot)
            time.sleep(interval)
        except Exception as e:
            print(f"[{now_cst_str()}] market loop err: {e}", flush=True)
            time.sleep(15)


if __name__ == "__main__":
    main()
