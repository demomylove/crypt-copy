#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
macro_weekly_report.py — 宏观周报飞书推送（只读本地 JSON，不额外请求外网）
- CFTC COT：7 个合约投机盘净头寸 / 周变化 / 3 年 COT 指数，极端拥挤(>=90 或 <=10)置顶高亮
- Polymarket：宏观相关热门盘口概率（美联储 / 比特币 / 宏观事件）
数据来源：us_radar.json（us-sec-radar）、global_scout.json（global-scout）
用法：python3 macro_weekly_report.py [--dry]
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import hl_notify  # noqa: E402

US_RADAR = "/home/opc/us-stock-radar/us_radar.json"
GLOBAL_SCOUT = os.path.join(BASE_DIR, "global_scout.json")
CST = timezone(timedelta(hours=8))
MACRO_KEYS = ("fed ", "fomc", "interest rate", "rate cut", "rate hike", "bitcoin", "btc", "ethereum", "recession",
              "inflation", "cpi", "tariff", "s&p", "nasdaq", "gold", "oil", "trump", "shutdown", "treasury")
MAX_STALE_H = 36.0


def read_json(p):
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def age_h(iso):
    try:
        dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
    except Exception:
        return 9999.0


def fmt_k(v):
    v = float(v or 0)
    a = abs(v)
    if a >= 1e9:
        return f"{v / 1e9:.2f}B"
    if a >= 1e6:
        return f"{v / 1e6:.2f}M"
    if a >= 1e3:
        return f"{v / 1e3:.0f}K"
    return f"{v:.0f}"


def build():
    us = read_json(US_RADAR)
    gs = read_json(GLOBAL_SCOUT)
    lines, warn = [], []
    color = "blue"

    cot = [c for c in (us.get("cftc_cot") or []) if not c.get("error")]
    if age_h(us.get("updated_at") or "") > MAX_STALE_H * 4:
        warn.append(f"⚠️ SEC/COT 数据已 {age_h(us.get('updated_at') or ''):.0f}h 未更新")
    if cot:
        ext = [c for c in cot if c["cot_index_3y"] >= 90 or c["cot_index_3y"] <= 10]
        if ext:
            color = "orange"
        lines.append(f"**📊 CFTC COT 周报**（报告日 {cot[0]['report_date']}，投机盘净头寸 · 3年COT指数）")
        for c in sorted(cot, key=lambda x: abs(x["cot_index_3y"] - 50), reverse=True):
            idx = c["cot_index_3y"]
            mark = "🔴 极端拥挤多头" if idx >= 90 else ("🟢 极端拥挤空头" if idx <= 10 else "⚪ 中性")
            lines.append(
                f"- **{c['label']}**：净 `{c['spec_net']:+,}`（周变 `{c['spec_net_chg']:+,}`，占OI `{c['spec_net_pct_oi']:+.1f}%`）"
                f" · COT指数 `{idx:.0f}` {mark}"
            )
        if ext:
            lines.append("")
            lines.append("**解读**：指数≥90 = 投机盘多头历史极端拥挤（反转风险）；≤10 = 空头极端拥挤（潜在逼空）。仅作仓位择时参考，非交易信号。")
    else:
        lines.append("**📊 CFTC COT**：暂无数据")

    pm = gs.get("polymarket") or {}
    if age_h(gs.get("updated_at") or "") > MAX_STALE_H:
        warn.append(f"⚠️ Polymarket 数据已 {age_h(gs.get('updated_at') or ''):.0f}h 未更新")
    hot = [m for m in (pm.get("hot_markets") or []) if any(k in (m.get("question") or "").lower() for k in MACRO_KEYS)]
    lines.append("")
    lines.append("**🔮 Polymarket 宏观盘口**（市场共识概率 · 24h 成交额）")
    if hot:
        for m in hot[:6]:
            p = m.get("prob0_pct")
            lines.append(f"- `{p if p is not None else '-'}%` {m.get('outcome0', 'Yes')} · {str(m['question'])[:60]} · {fmt_k(m.get('volume24h'))}")
    else:
        lines.append("- 近 24h 热门盘口中暂无宏观相关")

    if warn:
        lines.append("")
        lines.extend(warn)
        color = "red" if color == "blue" else color
    lines.append("")
    lines.append(f"时间：{datetime.now(CST).strftime('%Y-%m-%d %H:%M CST')}")
    return lines, color


def main():
    dry = "--dry" in sys.argv
    lines, color = build()
    title = "🌍 宏观周报 | COT 持仓拥挤度 + Polymarket 共识"
    if dry:
        print(title)
        print("\n".join(lines))
        return
    ok = hl_notify.send_card(
        title, lines, color=color,
        buttons=[("🇺🇸 打开美股/COT 面板", f"{hl_notify.DASHBOARD_URL}/#tab=us", "primary"),
                 ("🔭 打开招人雷达", f"{hl_notify.DASHBOARD_URL}/#tab=radar", "default")],
        base_dir=BASE_DIR,
    )
    print(f"Feishu push: {'OK' if ok else 'FAILED'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
