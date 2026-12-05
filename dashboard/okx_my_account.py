#!/usr/bin/env python3
"""Read-only OKX personal balance, positions & copy-trading query using IP-whitelisted V5 API."""
import base64
import datetime
import hashlib
import hmac
import json
import os
import sys
import urllib.request

CRED_FILE = os.environ.get("OKX_RO_FILE", "/home/opc/okx-copywatch/okx-readonly.json")
OUT_FILE = "/home/opc/muse-workspace/okx-my-account.json"
BASE = "https://www.okx.com"


def okx_signed_get(cred, path):
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    prehash = f"{ts}GET{path}"
    sig = base64.b64encode(
        hmac.new(cred["secret_key"].encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256).digest()
    ).decode("utf-8")
    req = urllib.request.Request(
        BASE + path,
        headers={
            "OK-ACCESS-KEY": cred["api_key"],
            "OK-ACCESS-SIGN": sig,
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": cred["passphrase"],
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if str(data.get("code")) != "0":
        raise RuntimeError(f"OKX API {path} error: {data}")
    return data.get("data") or []


def safe_get(cred, path):
    try:
        return okx_signed_get(cred, path)
    except Exception:
        return []


def main():
    with open(CRED_FILE, "r", encoding="utf-8") as f:
        cred = json.load(f)
    if not cred.get("passphrase") or cred["passphrase"] == "FILL_YOUR_PASSPHRASE":
        print("ERROR: passphrase not set in", CRED_FILE)
        sys.exit(1)

    now_cst = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S +08:00")
    trading = okx_signed_get(cred, "/api/v5/account/balance")
    funding = okx_signed_get(cred, "/api/v5/asset/balances")
    positions = okx_signed_get(cred, "/api/v5/account/positions")
    savings = safe_get(cred, "/api/v5/finance/savings/balance")
    copied_traders = safe_get(cred, "/api/v5/copytrading/current-lead-traders?instType=SWAP")
    copy_positions = safe_get(cred, "/api/v5/copytrading/current-subpositions?instType=SWAP")
    copy_cfg = safe_get(cred, "/api/v5/copytrading/config")

    t0 = trading[0] if trading else {}
    profile = copy_cfg[0] if copy_cfg else {}
    result = {
        "updated_at": now_cst,
        "profile": {
            "nickName": profile.get("nickName", ""),
            "portLink": profile.get("portLink", ""),
            "uniqueCode": profile.get("uniqueCode", ""),
        },
        "trading_total_eq_usd": t0.get("totalEq"),
        "trading_details": [
            {"ccy": d.get("ccy"), "eq": d.get("eq"), "availBal": d.get("availBal"), "eqUsd": d.get("eqUsd"), "upl": d.get("upl")}
            for d in (t0.get("details") or [])
            if float(d.get("eqUsd") or 0) >= 0.01
        ],
        "funding_balances": [
            {"ccy": b.get("ccy"), "bal": b.get("bal"), "availBal": b.get("availBal")}
            for b in funding
            if float(b.get("bal") or 0) > 1e-6
        ],
        "savings_balances": [
            {"ccy": s.get("ccy"), "amt": s.get("amt"), "earnings": s.get("earnings")}
            for s in savings
            if float(s.get("amt") or 0) > 1e-6
        ],
        "open_positions": [
            {
                "instId": p.get("instId"),
                "posSide": p.get("posSide"),
                "pos": p.get("pos"),
                "avgPx": p.get("avgPx"),
                "markPx": p.get("markPx"),
                "lever": p.get("lever"),
                "upl": p.get("upl"),
                "uplRatio": p.get("uplRatio"),
                "margin": p.get("margin"),
            }
            for p in positions
            if float(p.get("pos") or 0) != 0
        ],
        "copied_lead_traders": [
            {
                "nickName": c.get("nickName"),
                "uniqueCode": c.get("uniqueCode"),
                "portLink": c.get("portLink", ""),
                "copyTotalPnl": c.get("copyTotalPnl"),
                "todayPnl": c.get("todayPnl"),
                "upl": c.get("upl"),
                "margin": c.get("margin"),
                "profitSharingRatio": c.get("profitSharingRatio"),
                "beginCopyTime": c.get("beginCopyTime"),
            }
            for c in copied_traders
        ],
        "copy_subpositions": copy_positions,
    }

    os.makedirs(os.path.dirname(OUT_FILE), exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
