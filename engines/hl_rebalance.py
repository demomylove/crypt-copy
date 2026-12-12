#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hl_rebalance.py — Hyperliquid 模拟盘交易员轮换与退出预警器（只读，不自动强切）

用法:
  python3 hl_rebalance.py            # 每日检查：有熔断/预警或周日才推飞书
  python3 hl_rebalance.py --weekly   # 强制发送周度排位与替补建议
  python3 hl_rebalance.py --dry      # 只打印，不推飞书
"""

import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import hl_notify
import trade_stats

BASE_DIR = os.environ.get("HL_PAPER_DIR", "/home/opc/okx-paper-copy")
LEADERS_PATH = os.path.join(BASE_DIR, "hl_leaders.json")
SCAN_PATH = os.path.join(BASE_DIR, "hl_leader_scan.json")
RETIRED_PATH = os.path.join(BASE_DIR, "retired_leaders.json")
OUT_JSON_PATH = os.path.join(BASE_DIR, "hl_rebalance.json")
INFO_URL = "https://api.hyperliquid.xyz/info"
CST = timezone(timedelta(hours=8))

# ---- 退出与预警阈值（对齐 PLAYBOOK-RULES + HL 链上排雷）----
HARD_STOP_EQUITY_RATIO = 0.92   # 净值跌破初始 92% (-8%)
PEAK_DD_STOP_PCT = 8.0          # 账户总额峰值回撤 >= 8%
LEADER_MIN_EQUITY = 15000.0     # 带单员链上权益跌破 1.5 万 U（对齐 hl_leaders.json）
DRIFT_MAX_FREQ = 40.0           # 频率飙升 > 40 单/天
DRIFT_MAX_EFF_LEV = 15.0        # 有效杠杆 > 15x
DRIFT_MAX_HIP3_PCT = 0.75       # HIP-3/股票标的占比 > 75%（对齐 hl_criteria 70% + 5% 缓冲）

STREAK_LOSS_N = 3               # 连续亏损 >= 3 笔
STREAK_LOSS_DD_PCT = 5.0        # 且净值距初始/峰值回撤 > 5%
SILENT_DAYS = 7                # 14 天 0 新开仓
SLIP_WARN_BP = 30.0             # 近 10 笔平均滑点 > 30 bps
MIN_AGE_DAYS_EVAL = 14          # 满 14 天或满 10 笔才参与周度排名
MIN_TRADES_EVAL = 10


def now_cst():
    return datetime.now(CST)


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def read_jsonl(path):
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln:
                    try:
                        rows.append(json.loads(ln))
                    except Exception:
                        pass
    except Exception:
        pass
    return rows


def hl_post(payload, timeout=12, retries=5):
    body = json.dumps(payload).encode("utf-8")
    last_err = None
    for i in range(retries):
        if i == 0:
            time.sleep(0.35)
        try:
            req = urllib.request.Request(
                INFO_URL,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "hl-rebalance/1.0",
                    "Connection": "close",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if i + 1 < retries:
                wait = min(20.0, 2.5 * (2 ** i)) if "429" in str(e) else (1.0 * (i + 1))
                time.sleep(wait)
    raise last_err


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def get_feishu_webhook():
    w = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if w:
        return w
    try:
        with open(os.path.join(BASE_DIR, "webhook.env"), "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln.startswith("FEISHU_WEBHOOK="):
                    return ln.split("=", 1)[1].strip().strip("'\"")
    except Exception:
        pass
    return ""


def send_feishu(title, lines, color="blue", buttons=None):
    return hl_notify.send_card(title, lines, color=color, buttons=buttons, base_dir=BASE_DIR)


def evaluate_leader(leader_cfg):
    code = leader_cfg["code"]
    name = leader_cfg["name"]
    addr = leader_cfg["address"]
    st = read_json(os.path.join(BASE_DIR, f"state_{code}.json"), {})
    trades = read_jsonl(os.path.join(BASE_DIR, f"trades_{code}.jsonl"))

    init_cap = float(st.get("initial_capital") or leader_cfg.get("initial_capital") or 1000.0)
    eq = float(st["last_equity"] if st.get("last_equity") is not None else init_cap)
    peak = float(st.get("peak_equity") or eq)
    roi_pct = (eq - init_cap) / init_cap * 100.0 if init_cap > 0 else 0.0
    cur_dd_pct = (peak - eq) / peak * 100.0 if peak > 0 else 0.0
    max_dd_pct = float(st.get("max_drawdown_pct") or cur_dd_pct)
    started_dt = parse_iso(st.get("started_at"))
    age_days = ((datetime.now(timezone.utc) - started_dt).total_seconds() / 86400.0) if started_dt else 0.0

    hard_alerts = []
    drift_alerts = []
    soft_alerts = []

    # 1) Paper equity & drawdown checks (auto-enforced by hl_paper_bot circuit breaker)
    if st.get("halted"):
        hard_alerts.append(f"[已自动熔断] {st.get('halt_reason') or '账户已锁定停跟'}")
    else:
        if eq < init_cap * HARD_STOP_EQUITY_RATIO:
            hard_alerts.append(f"[引擎熔断线] 净值跌破硬止损({eq:.1f}U < {init_cap*HARD_STOP_EQUITY_RATIO:.0f}U)")
        if cur_dd_pct >= PEAK_DD_STOP_PCT or max_dd_pct >= PEAK_DD_STOP_PCT:
            hard_alerts.append(f"[引擎熔断线] 峰值回撤超线(当前{cur_dd_pct:.1f}% / 最大{max_dd_pct:.1f}% >= {PEAK_DD_STOP_PCT:.0f}%)")

    # 2) Trades-based checks: streak loss, silence, slippage
    closes = trade_stats.completed(trades)
    opens = [t for t in trades if (t.get("event") or "").upper() == "OPEN"]
    streak = 0
    for c in reversed(closes):
        if float(c.get("net_pnl") or 0.0) < 0:
            streak += 1
        else:
            break
    if streak >= STREAK_LOSS_N and cur_dd_pct >= STREAK_LOSS_DD_PCT:
        soft_alerts.append(f"连亏{streak}笔且回撤{cur_dd_pct:.1f}%")

    if opens:
        last_open_dt = parse_iso(opens[-1].get("opened_at"))
        if last_open_dt:
            silent_d = (datetime.now(timezone.utc) - last_open_dt).total_seconds() / 86400.0
            if silent_d >= SILENT_DAYS and not st.get("open_positions"):
                soft_alerts.append(f"已静默{silent_d:.0f}天无新开仓")
    elif age_days >= SILENT_DAYS:
        soft_alerts.append(f"上线{age_days:.0f}天无开仓")

    # Slippage on recent opens (skip very first snapshot sync if started within 2 min)
    slip_bps = []
    for o in opens[-10:]:
        odt = parse_iso(o.get("opened_at"))
        if started_dt and odt and abs((odt - started_dt).total_seconds()) < 120:
            continue
        lp = float(o.get("leader_open_px") or 0)
        mp = float(o.get("entry_px") or 0)
        if lp > 0 and mp > 0 and abs(mp - lp) / lp <= 0.15:
            dev = (mp - lp) / lp
            if (o.get("side") or "").lower() == "short":
                dev = -dev
            slip_bps.append(dev * 10000.0)
    avg_slip = sum(slip_bps) / len(slip_bps) if slip_bps else 0.0
    if len(slip_bps) >= 5 and avg_slip > SLIP_WARN_BP:
        soft_alerts.append(f"近{len(slip_bps)}笔均值滑点偏高({avg_slip:.1f}bp)")

    # 3) On-chain leader health & style drift
    leader_eq = None
    eff_lev = 0.0
    freq_day = 0.0
    hip3_pct = 0.0
    try:
        hls = hl_post({"type": "clearinghouseState", "user": addr})
        ms = hls.get("marginSummary") or {}
        leader_eq = float(ms.get("accountValue") or 0.0)
        ntl = float(ms.get("totalNtlPos") or 0.0)
        eff_lev = (ntl / leader_eq) if leader_eq > 0 else 0.0
        if leader_eq < LEADER_MIN_EQUITY:
            hard_alerts.append(f"[引擎熔断线] 带单员链上权益骤降({leader_eq:,.0f}U < {LEADER_MIN_EQUITY:,.0f}U)")
        if eff_lev > DRIFT_MAX_EFF_LEV:
            drift_alerts.append(f"[建议切只减仓] 杠杆漂移({eff_lev:.1f}x > {DRIFT_MAX_EFF_LEV:.0f}x)")
    except Exception as e:
        soft_alerts.append(f"链上状态拉取失败({str(e)[:30]})")

    try:
        start_30d = int((time.time() - 30 * 86400) * 1000)
        raw_fills = hl_post({"type": "userFills", "user": addr}) or []
        fills = [f for f in raw_fills if int(f.get("time") or 0) >= start_30d]
        if fills:
            times = [f["time"] for f in fills if "time" in f]
            if times:
                span_days = max((max(times) - min(times)) / 86400000.0, 0.05) if len(raw_fills) >= 1990 else 30.0
                oids = set(f.get("oid") for f in fills)
                freq_day = len(oids) / span_days
                hip3_pct = sum(1 for f in fills if ":" in str(f.get("coin", ""))) / len(fills)
                if freq_day > DRIFT_MAX_FREQ:
                    drift_alerts.append(f"[建议切只减仓] 频率漂移({freq_day:.1f}单/天 > {DRIFT_MAX_FREQ:.0f})")
                if hip3_pct > DRIFT_MAX_HIP3_PCT:
                    drift_alerts.append(f"[建议切只减仓] HIP-3/股票标的占比过高({hip3_pct*100:.0f}%)")
    except Exception:
        pass

    all_hard = hard_alerts + drift_alerts
    return {
        "code": code,
        "name": name,
        "address": addr,
        "lifecycle_status": st.get("lifecycle_status") or leader_cfg.get("status", "active"),
        "halted": bool(st.get("halted")),
        "eq": round(eq, 2),
        "roi_pct": round(roi_pct, 2),
        "cur_dd_pct": round(cur_dd_pct, 2),
        "n_open": len(st.get("open_positions") or {}),
        "n_close": len(closes),
        "age_days": round(age_days, 1),
        "leader_eq": round(leader_eq, 0) if leader_eq is not None else None,
        "eff_lev": round(eff_lev, 1),
        "freq_day": round(freq_day, 1),
        "hip3_pct": round(hip3_pct, 3),
        "avg_slip_bp": round(avg_slip, 1),
        "status": "hard" if all_hard else ("soft" if soft_alerts else "ok"),
        "hard_alerts": all_hard,
        "engine_halt_alerts": hard_alerts,
        "drift_alerts": drift_alerts,
        "soft_alerts": soft_alerts,
        "evaluable": (age_days >= MIN_AGE_DAYS_EVAL or len(closes) >= MIN_TRADES_EVAL),
    }


def main():
    ap = argparse.ArgumentParser(description="Hyperliquid paper-copy rotation & exit monitor")
    ap.add_argument("--weekly", action="store_true", help="Force weekly ranking report")
    ap.add_argument("--dry", action="store_true", help="Print only, do not send Feishu webhook")
    ap.add_argument("--scan-failed", action="store_true", help="Upstream scan failed: still check existing accounts, disable backups, alert")
    args = ap.parse_args()

    cfg = read_json(LEADERS_PATH, {})
    leaders = [x for x in (cfg.get("leaders") or []) if x.get("status") != "retired"]
    retired = set(read_json(RETIRED_PATH, []) or [])
    active_codes = {x["code"] for x in leaders}

    results = []
    for l in leaders:
        results.append(evaluate_leader(l))
        time.sleep(0.5)

    # Strict tiering: evaluable (ranked) FIRST, observing (unranked) SECOND
    ranked = sorted([r for r in results if r["evaluable"]], key=lambda x: -x["roi_pct"])
    observing = sorted([r for r in results if not r["evaluable"]], key=lambda x: -x["roi_pct"])
    ordered = ranked + observing

    any_hard = any(r["hard_alerts"] for r in ordered)
    any_soft = any(r["soft_alerts"] for r in ordered)
    is_sunday = (now_cst().weekday() == 6)
    should_push = args.weekly or is_sunday or any_hard or any_soft or args.scan_failed

    # Backup candidates strictly validated against scan batch freshness (<= 2h)
    scan = read_json(SCAN_PATH, {})
    scan_ts = float(scan.get("scan_ts") or 0.0)
    scan_stale = args.scan_failed or not (scan.get("status") == "ok" and scan_ts > 0 and (time.time() - scan_ts) <= 7200.0)
    backups = [] if scan_stale else [
        x for x in (scan.get("passed") or [])
        if x.get("code") not in active_codes and x.get("code") not in retired
    ][:10]

    tag = "🚨 熔断/漂移预警" if any_hard else ("⚠️ 扫描失败/软预警" if (args.scan_failed or any_soft) else "📊 周度评估")
    title = f"[Hyperliquid 模拟盘 {tag}] {now_cst().strftime('%Y-%m-%d %H:%M CST')}"
    lines = []
    if args.scan_failed:
        lines.append("⚠️ 上游每日扫描失败：已照常完成在跑账户体检，但禁用今日替补推荐与周日换池。")

    def fmt_row(prefix, r):
        status = "🔴硬退" if r["hard_alerts"] else ("🟡软警" if r["soft_alerts"] else "🟢正常")
        lc = f"[{r['lifecycle_status']}]" if r.get("lifecycle_status") != "active" else ""
        leq = f"{r['leader_eq']:,.0f}U" if r["leader_eq"] is not None else "-"
        lines.append(
            f"{prefix} {status}{lc} {r['name']} | 净值 {r['eq']:.2f}U ({r['roi_pct']:+.2f}%) "
            f"| 回撤 {r['cur_dd_pct']:.1f}% | 持仓 {r['n_open']} / 平仓 {r['n_close']} "
            f"| 链上 {leq} / {r['eff_lev']}x / {r['freq_day']}单/天"
        )
        for a in r["hard_alerts"]:
            lines.append(f"   ↳ {a}")
        for a in r["soft_alerts"]:
            lines.append(f"   ↳ [软预警] {a}")

    if ranked:
        lines.append("【正式排位（满 14 天或 10 平仓）】")
        for i, r in enumerate(ranked, 1):
            fmt_row(f"{i}.", r)
    if observing:
        lines.append("【观察期（样本未满，暂不参与末位轮换）】")
        for r in observing:
            fmt_row("-", r)

    lines.append("")
    if args.scan_failed:
        lines.append("替补池：上游扫描失败，已禁用今日替补推荐。")
    elif scan_stale:
        lines.append(f"替补池：扫描批次过期或未完成（scan_id={scan.get('scan_id') or '-'}），暂不推荐替补。")
    elif backups:
        lines.append(f"替补候选（批次 {scan.get('scan_id')}）：")
        for b in backups:
            lines.append(
                f"- {b['name']} ({b['code']}) | 权益 {b['live_equity']:,.0f}U | 30dROI {b['roi_30d']*100:.1f}% "
                f"| 回撤 {(b.get('dd_30d') or 0)*100:.1f}% | Calmar {b['calmar_30d']} | {','.join(b.get('top_coins') or [])}"
            )
    else:
        lines.append(f"替补池（批次 {scan.get('scan_id')}）：暂无新过线候选。")

    print(title)
    print("\n".join(lines))

    snap = {
        "checked_at": now_cst().strftime("%Y-%m-%d %H:%M CST"),
        "overall": "hard" if any_hard else ("soft" if (any_soft or args.scan_failed) else "ok"),
        "rules": {
            "hard_stop_equity_pct": int(HARD_STOP_EQUITY_RATIO * 100),
            "peak_dd_stop_pct": PEAK_DD_STOP_PCT,
            "leader_min_equity": int(LEADER_MIN_EQUITY),
            "drift_max_freq": int(DRIFT_MAX_FREQ),
            "drift_max_eff_lev": int(DRIFT_MAX_EFF_LEV),
            "drift_max_hip3_pct": int(DRIFT_MAX_HIP3_PCT * 100),
            "streak_loss_n": STREAK_LOSS_N,
            "streak_loss_dd_pct": STREAK_LOSS_DD_PCT,
            "silent_days": SILENT_DAYS,
            "slip_warn_bp": SLIP_WARN_BP,
            "min_age_days": MIN_AGE_DAYS_EVAL,
            "min_trades": MIN_TRADES_EVAL,
            "schedule": "每日 08:15 串行链：扫描 → 体检 → 周日换池 (CST)",
        },
        "active": ordered,
        "ranked_count": len(ranked),
        "observing_count": len(observing),
        "scan_id": None if args.scan_failed else scan.get("scan_id"),
        "scan_failed": bool(args.scan_failed),
        "scan_stale": scan_stale,
        "scan_at": scan.get("scanned_at"),
        "scan_rows": scan.get("leaderboard_rows", 0),
        "scan_passed_total": scan.get("passed_count", 0),
        "backups": backups,
        "retired_hl": sorted([c for c in retired if str(c).startswith("HL_")]),
    }
    tmp_out = f"{OUT_JSON_PATH}.tmp.{os.getpid()}"
    with open(tmp_out, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, indent=2)
    os.replace(tmp_out, OUT_JSON_PATH)

    if should_push and not args.dry:
        card_color = "red" if any_hard else ("orange" if (args.scan_failed or any_soft) else "green")
        btns = []
        for r in ordered:
            if r.get("halted") or r.get("hard_alerts"):
                short_nm = str(r.get("name") or r.get("code")).replace("[HL] ", "")
                if (r.get("n_open") or 0) == 0:
                    btns.append((f"🗑 退役 {short_nm}", hl_notify.action_url("retire", r["code"]), "danger"))
                elif r.get("lifecycle_status") != "draining":
                    btns.append((f"⏳ 切只减仓 {short_nm}", hl_notify.action_url("drain", r["code"]), "default"))
            if len(btns) >= 2:
                break
        if backups and not args.scan_failed:
            b0 = backups[0]
            bnm = str(b0.get("name") or b0.get("code")).replace("[HL] ", "")
            btns.append((f"➕ 启用替补 {bnm}", hl_notify.action_url("add_backup", b0["code"]), "primary"))
        btns.append(("📊 打开审批面板", hl_notify.action_url(), "default"))
        ok = send_feishu(title, lines, color=card_color, buttons=btns)
        print(f"Feishu push: {'OK' if ok else 'FAILED'}")
    else:
        print(f"Skip Feishu push (should_push={should_push}, dry={args.dry}).")


if __name__ == "__main__":
    main()
