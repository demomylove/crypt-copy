#!/usr/bin/env python3
"""US Stock Free Public Signal Radar (SEC EDGAR Official API)
1. 13F Superinvestor Resonance: Tracks latest + prior quarter 13F-HR equity holdings of 10 top investors.
2. Form 4 Insider Buying: Scans latest real open-market purchases (code='P', >= $50K) by executives/directors.
Zero API keys, zero subscription fees.
"""
import json
import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_JSON = os.path.join(BASE_DIR, "us_radar.json")
UA = {"User-Agent": "USStockRadar/1.0 (quant-research@example.com)"}

SUPERINVESTORS = [
    ("Berkshire (巴菲特)", "0001067983"),
    ("H&H (段永平)", "0001759760"),
    ("Himalaya (李录)", "0001709323"),
    ("Pershing (阿克曼)", "0001336528"),
    ("Baillie Gifford (柏基)", "0001088875"),
    ("Appaloosa (泰珀)", "0001656456"),
    ("Third Point (勒布)", "0001040273"),
    ("Bridgewater (桥水)", "0001350694"),
    ("Coatue (拉方特)", "0001135730"),
    ("Duquesne (德鲁肯米勒)", "0001536411"),
]


def http_get(url, timeout=12):
    time.sleep(0.14)  # Respect SEC EDGAR 10 req/s guideline
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _strip_ns(tag):
    return tag.split("}", 1)[-1] if "}" in tag else tag


def fetch_13f_holdings(cik_padded, accession):
    cik_num = str(int(cik_padded))
    acc_nodash = accession.replace("-", "")
    idx_url = f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc_nodash}/index.json"
    idx = json.loads(http_get(idx_url))
    items = idx.get("directory", {}).get("item", [])
    xml_candidates = [
        x["name"] for x in items
        if x["name"].lower().endswith(".xml") and "primary_doc" not in x["name"].lower()
    ]
    if not xml_candidates:
        return {}

    # Pick the largest non-primary XML (usually the 13F information table)
    xml_candidates.sort(
        key=lambda n: int(next((x.get("size") or 0 for x in items if x["name"] == n), 0) or 0),
        reverse=True,
    )
    raw = http_get(f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc_nodash}/{xml_candidates[0]}")
    root = ET.fromstring(raw)

    holdings = {}
    for elem in root.iter():
        if _strip_ns(elem.tag).lower() != "infotable":
            continue
        fields = {}
        for ch in elem:
            k = _strip_ns(ch.tag).lower()
            if k == "shrsprnamt":
                for sub in ch:
                    fields[_strip_ns(sub.tag).lower()] = (sub.text or "").strip()
            else:
                fields[k] = (ch.text or "").strip()
        if fields.get("putcall"):  # Skip options; pure stock/ETF resonance only
            continue
        cusip = fields.get("cusip", "").upper()
        if not cusip:
            continue
        val = float(fields.get("value") or 0.0)
        shrs = float(fields.get("sshprnamt") or 0.0)
        name = fields.get("nameofissuer", "").strip()
        if cusip in holdings:
            holdings[cusip]["value"] += val
            holdings[cusip]["shares"] += shrs
        else:
            holdings[cusip] = {"cusip": cusip, "issuer": name, "value": val, "shares": shrs}
    return holdings


def scan_13f_resonance():
    fund_summaries = []
    by_cusip = defaultdict(lambda: {"cusip": "", "issuer": "", "holders": [], "total_weight_pct": 0.0, "new_or_add": 0})

    for label, cik in SUPERINVESTORS:
        try:
            sub = json.loads(http_get(f"https://data.sec.gov/submissions/CIK{cik}.json"))
            rec = sub.get("filings", {}).get("recent", {})
            forms = rec.get("form") or []
            accs = rec.get("accessionNumber") or []
            dates = rec.get("filingDate") or []
            r_dates = rec.get("reportDate") or []
            f13 = [(dates[i], r_dates[i], accs[i]) for i, fm in enumerate(forms) if fm == "13F-HR"]
            if not f13:
                continue
            cur_fdate, cur_rdate, cur_acc = f13[0]
            cur_h = fetch_13f_holdings(cik, cur_acc)
            prev_h = fetch_13f_holdings(cik, f13[1][2]) if len(f13) >= 2 else {}
            tot_val = sum(h["value"] for h in cur_h.values()) or 1.0

            top5 = sorted(cur_h.values(), key=lambda x: x["value"], reverse=True)[:5]
            fund_summaries.append({
                "fund": label,
                "cik": cik,
                "filing_date": cur_fdate,
                "report_date": cur_rdate,
                "positions_count": len(cur_h),
                "top5": [
                    {"issuer": x["issuer"], "weight_pct": round(x["value"] / tot_val * 100.0, 2)}
                    for x in top5
                ],
            })

            for cusip, h in cur_h.items():
                wt = round(h["value"] / tot_val * 100.0, 2)
                if wt < 0.3:  # Ignore tiny dust positions (<0.3% of fund)
                    continue
                prev = prev_h.get(cusip)
                if not prev:
                    action = "NEW"
                elif h["shares"] > prev["shares"] * 1.05:
                    action = "ADD"
                elif h["shares"] < prev["shares"] * 0.95:
                    action = "TRIM"
                else:
                    action = "HOLD"

                rec_c = by_cusip[cusip]
                rec_c["cusip"] = cusip
                if len(h["issuer"]) > len(rec_c["issuer"]):
                    rec_c["issuer"] = h["issuer"]
                rec_c["holders"].append({
                    "fund": label,
                    "weight_pct": wt,
                    "action": action,
                    "report_date": cur_rdate,
                })
                rec_c["total_weight_pct"] = round(rec_c["total_weight_pct"] + wt, 2)
                if action in ("NEW", "ADD"):
                    rec_c["new_or_add"] += 1
        except Exception as e:
            fund_summaries.append({"fund": label, "cik": cik, "error": str(e)[:120]})

    resonance = [v for v in by_cusip.values() if len(v["holders"]) >= 2]
    for r in resonance:
        r["holder_count"] = len(r["holders"])
        r["avg_weight_pct"] = round(r["total_weight_pct"] / r["holder_count"], 2)
        r["holders"].sort(key=lambda x: x["weight_pct"], reverse=True)
    resonance.sort(key=lambda x: (x["holder_count"], x["new_or_add"], x["avg_weight_pct"]), reverse=True)
    return fund_summaries, resonance[:25]


def _scan_form4_openinsider(days=7, min_usd=50000.0, limit=25):
    """Fast 7-day SEC Form 4 open-market purchase (code='P') index with official sec.gov links."""
    vl = int(max(min_usd / 1000.0, 1))
    u = (
        f"http://openinsider.com/screener?s=&o=&pl=&ph=&ll=&lh=&fd={int(days)}&fdr=&td=0&tdr="
        f"&fdlyl=&fdlyh=&daysago=&xp=1&vl={vl}&vh=&ocl=&och=&sic1=-1&sicl=100&sich=9999&grp=0"
        f"&nfl=&nfh=&nil=&nih=&nol=&noh=&v2l=&v2h=&oc2l=&oc2h=&sortcol=0&cnt=80&page=1"
    )
    req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
    html = urllib.request.urlopen(req, timeout=12).read().decode("utf-8", errors="replace")
    tb = re.search(r'<table[^>]*class="tinytable"[^>]*>(.*?)</table>', html, re.S)
    if not tb:
        return []
    trs = re.findall(r"<tr[^>]*>(.*?)</tr>", tb.group(1), re.S)[1:]
    buys, seen = [], set()
    for r in trs:
        tds = re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)
        if len(tds) < 13:
            continue
        def _clean(x):
            x = re.sub(r"<[^>]+>", "", x)
            return re.sub(r"\s+", " ", x.replace("&nbsp;", " ")).strip()
        tx_date = _clean(tds[2])[:10]
        tk_m = re.search(r">([A-Z][A-Z0-9.\-]{0,9})</a>", tds[3])
        ticker = tk_m.group(1).upper() if tk_m else re.sub(r".*>", "", _clean(tds[3])).strip().upper()
        issuer = _clean(tds[4])
        insider = _clean(tds[5])
        title = _clean(tds[6]) or "Insider"
        ttype = _clean(tds[7])
        if not ttype.startswith("P"):
            continue
        try:
            avg_px = float(re.sub(r"[^0-9.]", "", _clean(tds[8])) or 0.0)
            shrs = float(re.sub(r"[^0-9.]", "", _clean(tds[9])) or 0.0)
            val = float(re.sub(r"[^0-9.]", "", _clean(tds[12])) or 0.0)
        except Exception:
            continue
        if not ticker or val < min_usd or avg_px <= 0 or shrs <= 0:
            continue
        hrefs = re.findall(r'href="(https?://www\.sec\.gov/[^"]+)"', r)
        sec_url = hrefs[0].replace("http://", "https://", 1) if hrefs else ""
        key = (ticker, insider, tx_date, round(val))
        if key in seen:
            continue
        seen.add(key)
        buys.append({
            "ticker": ticker,
            "issuer": issuer,
            "insider": insider,
            "title": title,
            "tx_date": tx_date,
            "shares": round(shrs, 2),
            "avg_price": round(avg_px, 2),
            "total_usd": round(val, 2),
            "sec_url": sec_url,
        })
    buys.sort(key=lambda x: x["total_usd"], reverse=True)
    return buys[:limit]


def scan_form4_insiders(max_entries=60, min_usd=50000.0):
    try:
        fast = _scan_form4_openinsider(days=7, min_usd=min_usd, limit=25)
        if fast:
            return fast
    except Exception as e:
        print(f"Form 4 7d index fallback to SEC Atom: {e}")
    url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&CIK=&type=4&company=&dateb=&owner=include&start=0&count={max_entries}&output=atom"
    raw = http_get(url)
    root = ET.fromstring(raw)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entries = root.findall("a:entry", ns)

    buys = []
    seen_acc = set()
    for ent in entries:
        link_el = ent.find("a:link", ns)
        if link_el is None:
            continue
        href = link_el.attrib.get("href", "")
        m = re.search(r"/Archives/edgar/data/(\d+)/(\d+)/", href)
        if not m:
            continue
        cik_num, acc_nodash = m.group(1), m.group(2)
        if acc_nodash in seen_acc:
            continue
        seen_acc.add(acc_nodash)
        try:
            idx = json.loads(http_get(f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc_nodash}/index.json", timeout=8))
            xml_files = [
                x["name"] for x in idx.get("directory", {}).get("item", [])
                if x["name"].lower().endswith(".xml") and "xsl" not in x["name"].lower()
            ]
            if not xml_files:
                continue
            f4_raw = http_get(f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc_nodash}/{xml_files[0]}", timeout=8)
            f4 = ET.fromstring(f4_raw)
            ticker = (f4.findtext(".//issuerTradingSymbol") or "").strip().upper()
            issuer_name = (f4.findtext(".//issuerName") or "").strip()
            owner_name = (f4.findtext(".//rptOwnerName") or "").strip()
            title = (f4.findtext(".//officerTitle") or "").strip()
            is_dir = (f4.findtext(".//isDirector") or "").strip().lower() in ("1", "true")
            if not title and is_dir:
                title = "Director"

            total_shrs = 0.0
            total_val = 0.0
            tx_date = ""
            for tx in f4.findall(".//nonDerivativeTransaction"):
                code = (tx.findtext(".//transactionCoding/transactionCode") or "").strip().upper()
                ad = (tx.findtext(".//transactionAmounts/transactionAcquiredDisposedCode/value") or "").strip().upper()
                if code != "P" or ad != "A":
                    continue
                shrs = float(tx.findtext(".//transactionAmounts/transactionShares/value") or 0.0)
                px = float(tx.findtext(".//transactionAmounts/transactionPricePerShare/value") or 0.0)
                if shrs > 0 and px > 0:
                    total_shrs += shrs
                    total_val += shrs * px
                    tx_date = (tx.findtext(".//transactionDate/value") or tx_date).strip()

            if total_val >= min_usd and ticker:
                buys.append({
                    "ticker": ticker,
                    "issuer": issuer_name,
                    "insider": owner_name,
                    "title": title or "Insider",
                    "tx_date": tx_date,
                    "shares": round(total_shrs, 2),
                    "avg_price": round(total_val / total_shrs, 2),
                    "total_usd": round(total_val, 2),
                    "sec_url": href,
                })
        except Exception:
            continue

    buys.sort(key=lambda x: x["total_usd"], reverse=True)
    return buys[:20]



def scan_13d_activists(days=14, max_pages=3):
    """SEC Schedule 13D (>5% activist stake, must be filed within 5-10 business days)."""
    from datetime import timedelta
    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=days)
    rows, seen = [], set()
    for page in range(max_pages):
        url = ("https://efts.sec.gov/LATEST/search-index?forms=SCHEDULE%2013D,SCHEDULE%2013D/A"
               f"&dateRange=custom&startdt={start}&enddt={end}&from={page * 100}")
        try:
            d = json.loads(http_get(url, timeout=12))
        except Exception:
            break
        hits = (d.get("hits") or {}).get("hits") or []
        if not hits:
            break
        for h in hits:
            src = h.get("_source") or {}
            adsh = src.get("adsh") or ""
            if not adsh or adsh in seen:
                continue
            seen.add(adsh)
            names = src.get("display_names") or []
            if not names:
                continue
            subj = names[0]
            filer = names[1] if len(names) > 1 else ""
            m_t = re.search(r"\(([A-Z][A-Z0-9.\-]{0,9})(?:,[^)]*)?\)\s*\(CIK", subj)
            m_c = re.search(r"CIK (\d+)", subj)
            ticker = m_t.group(1) if m_t else ""
            subj_cik = str(int(m_c.group(1))) if m_c else ""
            fname = (h.get("_id") or "").split(":", 1)[-1]
            sec_url = (f"https://www.sec.gov/Archives/edgar/data/{subj_cik}/{adsh.replace('-', '')}/{fname}"
                       if subj_cik and fname else "")
            rows.append({
                "file_date": src.get("file_date") or "",
                "form": src.get("form") or "",
                "is_initial": (src.get("form") or "").strip().upper() == "SCHEDULE 13D",
                "ticker": ticker,
                "company": re.sub(r"\s*\(.*$", "", subj).strip(),
                "filer": re.sub(r"\s*\(CIK.*$", "", filer).strip(),
                "sec_url": sec_url,
            })
        if len(hits) < 100:
            break
    rows = [r for r in rows if r["ticker"]]
    rows.sort(key=lambda r: (not r["is_initial"], r["file_date"]), reverse=False)
    rows.sort(key=lambda r: r["file_date"], reverse=True)
    rows.sort(key=lambda r: not r["is_initial"])
    return rows[:40]


COT_CONTRACTS = [
    ("标普500 E-mini", "gpe5-46if", "E-MINI S&P 500 -", "tff"),
    ("纳指100 E-mini", "gpe5-46if", "NASDAQ MINI -", "tff"),
    ("CME 比特币", "gpe5-46if", "BITCOIN - CHICAGO MERCANTILE", "tff"),
    ("美债10年", "gpe5-46if", "UST 10Y NOTE -", "tff"),
    ("美元指数", "gpe5-46if", "USD INDEX -", "tff"),
    ("黄金", "6dca-aqww", "GOLD - COMMODITY EXCHANGE", "legacy"),
    ("WTI原油", "6dca-aqww", "WTI-PHYSICAL - NEW YORK MERCANTILE", "legacy"),
]


def scan_cftc_cot(weeks=156):
    """CFTC Commitments of Traders weekly: speculator net position, WoW change and 3y COT index."""
    import urllib.parse
    from datetime import timedelta
    since = (datetime.now(timezone.utc) - timedelta(weeks=weeks)).strftime("%Y-%m-%d")
    out = []
    for label, ds, pat, kind in COT_CONTRACTS:
        where = f"market_and_exchange_names like '{pat}%' AND report_date_as_yyyy_mm_dd >= '{since}'"
        q = urllib.parse.urlencode({"$where": where, "$order": "report_date_as_yyyy_mm_dd DESC", "$limit": 2000})
        try:
            req = urllib.request.Request(f"https://publicreporting.cftc.gov/resource/{ds}.json?{q}",
                                         headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read())
        except Exception as e:
            out.append({"label": label, "error": str(e)[:80]})
            continue
        if not data:
            out.append({"label": label, "error": "no data"})
            continue
        by_name = defaultdict(list)
        for row in data:
            by_name[row.get("market_and_exchange_names") or ""].append(row)
        name = max(by_name, key=lambda n: float(by_name[n][0].get("open_interest_all") or 0))
        hist = sorted(by_name[name], key=lambda x: x.get("report_date_as_yyyy_mm_dd") or "", reverse=True)

        def net(row):
            if kind == "tff":
                lv = float(row.get("lev_money_positions_long") or 0) - float(row.get("lev_money_positions_short") or 0)
                am = float(row.get("asset_mgr_positions_long") or 0) - float(row.get("asset_mgr_positions_short") or 0)
                return lv, am
            nc = float(row.get("noncomm_positions_long_all") or 0) - float(row.get("noncomm_positions_short_all") or 0)
            return nc, None

        cur_spec, cur_am = net(hist[0])
        prev_spec = net(hist[1])[0] if len(hist) > 1 else cur_spec
        series = [net(x)[0] for x in hist]
        lo, hi = min(series), max(series)
        cot_idx = round((cur_spec - lo) / (hi - lo) * 100.0, 1) if hi > lo else 50.0
        oi = float(hist[0].get("open_interest_all") or 0)
        signal = "投机盘极端拥挤多头(警惕反转)" if cot_idx >= 90 else ("投机盘极端拥挤空头(潜在逼空)" if cot_idx <= 10 else "中性")
        out.append({
            "label": label,
            "market": name,
            "report_date": (hist[0].get("report_date_as_yyyy_mm_dd") or "")[:10],
            "kind": kind,
            "spec_role": "杠杆基金(Lev Money)" if kind == "tff" else "非商业投机盘",
            "spec_net": int(cur_spec),
            "spec_net_chg": int(cur_spec - prev_spec),
            "spec_net_pct_oi": round(cur_spec / oi * 100.0, 1) if oi else 0.0,
            "asset_mgr_net": int(cur_am) if cur_am is not None else None,
            "open_interest": int(oi),
            "cot_index_3y": cot_idx,
            "weeks": len(series),
            "signal": signal,
        })
    return out


def main():
    t0 = time.time()
    funds, resonance = scan_13f_resonance()
    insiders = scan_form4_insiders(max_entries=60, min_usd=50000.0)
    try:
        activists = scan_13d_activists(days=14)
    except Exception as e:
        print(f"13D scan failed: {e}")
        activists = []
    try:
        cot = scan_cftc_cot()
    except Exception as e:
        print(f"COT scan failed: {e}")
        cot = []
    out = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_sec": round(time.time() - t0, 1),
        "superinvestors": funds,
        "resonance_13f": resonance,
        "insider_buys_form4": insiders,
        "activist_13d": activists,
        "cftc_cot": cot,
    }
    tmp = OUT_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUT_JSON)

    print(f"=== SEC 13F Superinvestor Resonance (Top 12, {len(funds)} funds scanned) ===")
    for i, r in enumerate(resonance[:12], 1):
        h_str = ", ".join(f"{h['fund'].split()[0]}({h['weight_pct']}%/{h['action']})" for h in r["holders"][:4])
        print(f"{i:2d}. {r['issuer'][:26]:26s} | {r['holder_count']}家共持 (新进/加仓:{r['new_or_add']}) | 均重:{r['avg_weight_pct']:5.2f}% | {h_str}")

    print(f"\n=== SEC Form 4 Open-Market Insider Buys >= $50K (found {len(insiders)}) ===")
    for i, b in enumerate(insiders[:10], 1):
        print(f"{i:2d}. {b['ticker']:6s} {b['issuer'][:24]:24s} | ${b['total_usd']:11,.0f} @ ${b['avg_price']:7.2f} | {b['tx_date']} | {b['insider'][:18]} ({b['title'][:18]})")


    print(f"\n=== SEC Schedule 13D Activist Stakes (last 14d, {len(activists)}) ===")
    for i, a in enumerate(activists[:10], 1):
        print(f"{i:2d}. {a['file_date']} {('新举牌' if a['is_initial'] else '增减持'):4s} {a['ticker']:6s} {a['company'][:26]:26s} <- {a['filer'][:30]}")

    print(f"\n=== CFTC COT Weekly Positioning ({len(cot)}) ===")
    for c in cot:
        if c.get("error"):
            print(f"  {c['label']}: ERR {c['error']}")
            continue
        print(f"  {c['label']:12s} {c['report_date']} 净头寸 {c['spec_net']:>+10,} (周变 {c['spec_net_chg']:>+9,}, 占OI {c['spec_net_pct_oi']:>+5.1f}%) COT指数 {c['cot_index_3y']:5.1f} | {c['signal']}")

if __name__ == "__main__":
    main()
