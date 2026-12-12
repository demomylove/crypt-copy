#!/usr/bin/env python3
"""Read-only dark-theme OKX Resonance, My Copy Trading & Market Dashboard."""
import base64
import sys
import hmac
import gzip
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import time
import urllib.request

_engines = os.path.join(os.path.dirname(__file__), '..', 'engines')
sys.path.insert(0, _engines if os.path.isfile(os.path.join(_engines, 'trade_stats.py')) else '/home/opc/okx-paper-copy')
import trade_stats

PORT = int(os.environ.get("OKX_WEB_PORT", "9128"))
BIND = "127.0.0.1"
PASS_FILE = "/home/opc/okx-copywatch/web-password"
USER = "okx"

COPYWATCH_JSON = "/home/opc/muse-workspace/okx-copywatch.json"
MARKET_JSON = "/home/opc/muse-workspace/okx-market.json"
MY_ACC_JSON = "/home/opc/muse-workspace/okx-my-account.json"
CW_EVENTS = "/home/opc/muse-workspace/okx-copywatch-events.jsonl"
MW_EVENTS = "/home/opc/muse-workspace/okx-market-events.jsonl"
PAPER_STATE = "/home/opc/okx-paper-copy/state.json"
PAPER_TRADES = "/home/opc/okx-paper-copy/trades.jsonl"
HL_MY_WALLET = os.environ.get("HL_USER_ADDRESS", "0xfb9cB0450a330e520512A3483b8408BFe41b4568")
_HL_MY_VAULTS_CACHE = {"ts": 0.0, "data": None}
_HL_MY_VAULTS_LOCK = threading.Lock()


def _hl_info_post(payload, timeout=10):
    req = urllib.request.Request(
        "https://api.hyperliquid.xyz/info",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "okx-web-dashboard/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_hl_my_vaults(force=False):
    now_t = time.time()
    with _HL_MY_VAULTS_LOCK:
        if not force and _HL_MY_VAULTS_CACHE["data"] is not None and (now_t - _HL_MY_VAULTS_CACHE["ts"]) < 30.0:
            return _HL_MY_VAULTS_CACHE["data"]
    user = HL_MY_WALLET
    try:
        equities = _hl_info_post({"type": "userVaultEquities", "user": user}, timeout=10)
        if not isinstance(equities, list):
            equities = []

        def _fetch_one(item):
            addr = str(item.get("vaultAddress") or "")
            eq_fallback = float(item.get("equity") or 0.0)
            lock_fallback = int(item.get("lockedUntilTimestamp") or 0)
            detail = {}
            if addr:
                try:
                    detail = _hl_info_post({"type": "vaultDetails", "vaultAddress": addr, "user": user}, timeout=10) or {}
                except Exception:
                    detail = {}
            fs = detail.get("followerState") or {}
            equity = float(fs.get("vaultEquity") if fs.get("vaultEquity") is not None else eq_fallback)
            pnl = float(fs.get("pnl") or 0.0)
            all_time_pnl = float(fs.get("allTimePnl") or 0.0)
            apr = detail.get("apr")
            apr_f = float(apr) if apr is not None else None
            lock_until = int(fs.get("lockupUntil") or lock_fallback or 0)
            entry_time = int(fs.get("vaultEntryTime") or 0)
            days_following = int(fs.get("daysFollowing") or 0)
            return {
                "name": str(detail.get("name") or (addr[:6] + "..." + addr[-4:])),
                "vaultAddress": addr,
                "equity": equity,
                "pnl": pnl,
                "allTimePnl": all_time_pnl,
                "apr": apr_f,
                "daysFollowing": days_following,
                "vaultEntryTime": entry_time,
                "lockupUntil": lock_until,
                "isClosed": bool(detail.get("isClosed", False)),
            }

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=5) as ex:
            vaults = list(ex.map(_fetch_one, equities)) if equities else []
        vaults.sort(key=lambda x: x["equity"], reverse=True)
        total_eq = sum(v["equity"] for v in vaults)
        total_pnl = sum(v["pnl"] for v in vaults)
        total_all_pnl = sum(v["allTimePnl"] for v in vaults)
        res = {
            "ok": True,
            "user": user,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(now_t)),
            "updated_ts": int(now_t * 1000),
            "total_equity": total_eq,
            "total_pnl": total_pnl,
            "total_all_time_pnl": total_all_pnl,
            "vaults": vaults,
        }
        with _HL_MY_VAULTS_LOCK:
            _HL_MY_VAULTS_CACHE["ts"] = time.time()
            _HL_MY_VAULTS_CACHE["data"] = res
        return res
    except Exception as e:
        return {"ok": False, "user": user, "error": str(e), "vaults": []}


with open(PASS_FILE, "r", encoding="utf-8") as _f:
    PASSWORD = _f.read().strip()

EXPECTED_AUTH = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def read_tail_jsonl(path, n=25):
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()[-n:]
        out = []
        for ln in reversed(lines):
            ln = ln.strip()
            if ln:
                try:
                    out.append(json.loads(ln))
                except Exception:
                    pass
        return out
    except Exception:
        return []


HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>多交易所跟单模拟盘 · MOM 绩效看板</title>
<style>
  :root {
    --bg: #0f131d;
    --surface-nav: rgba(23, 28, 37, 0.92);
    --card: #171c25;
    --card-elev: #1b2029;
    --card-hover: #222836;
    --border: rgba(148, 163, 184, 0.16);
    --border-strong: rgba(173, 198, 255, 0.28);
    --text: #dfe2f0;
    --muted: #94a3b8;
    --green: #4ae176;
    --red: #f87171;
    --purple: #c084fc;
    --blue: #4d8eff;
    --primary-hi: #adc6ff;
    --orange: #ffb95f;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: var(--bg);
    color: var(--text);
    font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    min-height: 100vh;
    -webkit-font-smoothing: antialiased;
  }
  /* Stitch Sticky Command Bar */
  .top-nav {
    position: sticky;
    top: 0;
    z-index: 60;
    background: var(--surface-nav);
    backdrop-filter: blur(12px);
    -webkit-backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--border);
  }
  .top-nav-inner {
    max-width: 1480px;
    margin: 0 auto;
    padding: 10px 20px;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
  }
  .brand-wrap { display: flex; align-items: center; gap: 10px; flex-shrink: 0; }
  .brand-icon {
    width: 28px; height: 28px; border-radius: 8px;
    background: rgba(77, 142, 255, 0.14);
    border: 1px solid rgba(173, 198, 255, 0.30);
    display: inline-flex; align-items: center; justify-content: center;
    color: var(--primary-hi); font-size: 14px; font-weight: 700;
  }
  h1 { font-size: 16px; font-weight: 600; letter-spacing: -0.01em; display: flex; align-items: center; gap: 8px; color: var(--text); }
  .live-pill {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 3px 9px; border-radius: 999px;
    background: rgba(74, 225, 118, 0.10);
    border: 1px solid rgba(74, 225, 118, 0.25);
    color: var(--green); font-size: 11px; font-weight: 500;
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--green); box-shadow: 0 0 8px var(--green); display: inline-block; }
  .main-tabs {
    display: flex; align-items: center; gap: 4px; overflow-x: auto;
    scrollbar-width: none; -ms-overflow-style: none;
  }
  .main-tabs::-webkit-scrollbar { display: none; }
  .main-tab {
    background: transparent;
    border: none;
    border-bottom: 2px solid transparent;
    border-radius: 0;
    color: var(--muted);
    padding: 8px 11px 7px;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    white-space: nowrap;
    transition: color .15s, border-color .15s;
  }
  .main-tab:hover { color: var(--text); border-bottom-color: rgba(173, 198, 255, 0.35); }
  .main-tab.active {
    color: var(--primary-hi);
    border-bottom-color: var(--blue);
    font-weight: 600;
  }
  .meta { color: var(--muted); font-size: 12px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .user-chip { display: inline-flex; align-items: center; gap: 6px; background: #1e2433; border: 1px solid var(--border); padding: 3px 9px 3px 5px; border-radius: 999px; font-size: 12px; color: var(--text); }
  button {
    background: #1f2533;
    color: var(--text);
    border: 1px solid var(--border);
    padding: 6px 11px;
    border-radius: 8px;
    cursor: pointer;
    font-size: 12px;
    font-weight: 500;
    transition: border-color .15s, background .15s;
  }
  button:hover { border-color: var(--border-strong); background: #262d3d; }
  .main-wrap { max-width: 1480px; margin: 0 auto; padding: 18px 20px 36px; }
  .tab-pane { display: none; }
  .tab-pane.active { display: block; animation: paneFade .16s ease-out; }
  @keyframes paneFade { from { opacity: 0.4; transform: translateY(3px); } to { opacity: 1; transform: translateY(0); } }

  .grid-4 { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 14px; margin-bottom: 16px; }
  .top-hero { display: grid; grid-template-columns: 1.55fr 1fr; gap: 14px; margin-bottom: 18px; align-items: stretch; }
  .top-hero .grid-4 { grid-template-columns: repeat(2, minmax(0, 1fr)); margin-bottom: 0; }
  .pie-wrap { display: flex; align-items: center; gap: 16px; margin-top: 8px; }
  .pie-leg { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 6px; font-size: 12px; }
  .pie-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-variant-numeric: tabular-nums; }
  .pie-dot { width: 9px; height: 9px; border-radius: 3px; flex-shrink: 0; display: inline-block; }
  @media (max-width: 1080px) { .top-hero { grid-template-columns: 1fr; } .top-nav-inner { padding: 10px 14px; } .main-wrap { padding: 14px; } }
  @media (max-width: 640px) { .top-hero .grid-4 { grid-template-columns: 1fr; } .pie-wrap { flex-direction: column; align-items: flex-start; } .live-pill { display: none; } }

  .paper-cols-3 { display: flex; flex-direction: column; gap: 14px; margin-bottom: 16px; }
  .paper-col { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
  .paper-row-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
  .paper-col-head { font-size: 13px; font-weight: 600; padding: 7px 12px; border-radius: 8px; background: #141923; border: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; }
  @media (max-width: 900px) { .paper-row-grid { grid-template-columns: 1fr; } }

  .card {
    background: var(--card-elev);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px 18px;
    transition: border-color .15s;
  }
  .top-hero .card:hover { border-color: var(--border-strong); }
  .kpi-label { color: var(--muted); font-size: 12px; margin-bottom: 6px; font-weight: 500; }
  .kpi-val { font-size: 24px; font-weight: 700; letter-spacing: -0.02em; font-variant-numeric: tabular-nums; font-family: ui-monospace, "JetBrains Mono", SFMono-Regular, Menlo, monospace; }
  .kpi-sub { color: var(--muted); font-size: 12px; margin-top: 6px; }
  .section-title { font-size: 15px; font-weight: 600; margin: 16px 0 10px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; color: var(--text); }
  .tab-pane > .section-title:first-child { margin-top: 2px; }

  .res-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 12px; }
  .res-card { background: linear-gradient(135deg, rgba(168,85,247,0.12), var(--card-elev)); border: 1px solid rgba(192,132,252,0.30); border-radius: 12px; padding: 14px; }
  .copy-card { background: linear-gradient(135deg, rgba(77,142,255,0.10), var(--card-elev)); border: 1px solid rgba(173,198,255,0.22); border-radius: 12px; padding: 14px; }

  .badge { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; font-variant-numeric: tabular-nums; }
  .b-long { background: rgba(74, 225, 118, 0.14); color: var(--green); border: 1px solid rgba(74, 225, 118, 0.25); }
  .b-short { background: rgba(248, 113, 113, 0.14); color: var(--red); border: 1px solid rgba(248, 113, 113, 0.25); }
  .b-purple { background: rgba(192, 132, 252, 0.16); color: #e9d5ff; border: 1px solid rgba(192, 132, 252, 0.28); }
  .b-blue { background: rgba(77, 142, 255, 0.14); color: var(--primary-hi); border: 1px solid rgba(173, 198, 255, 0.25); }
  .b-yellow { background: rgba(255, 185, 95, 0.14); color: var(--orange); border: 1px solid rgba(255, 185, 95, 0.28); }

  .avatar { width: 28px; height: 28px; border-radius: 50%; object-fit: cover; border: 1px solid rgba(148,163,184,0.28); flex-shrink: 0; background: #1e293b; }
  .avatar-sm { width: 20px; height: 20px; border-radius: 50%; object-fit: cover; border: 1px solid rgba(148,163,184,0.28); flex-shrink: 0; background: #1e293b; }
  .avatar-fb { display: inline-flex; align-items: center; justify-content: center; border-radius: 50%; font-weight: 700; color: #fff; background: linear-gradient(135deg,#6366f1,#a855f7); flex-shrink: 0; }
  .row-flex { display: flex; align-items: center; gap: 8px; }

  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 10px 10px; border-bottom: 1px solid rgba(148, 163, 184, 0.10); font-variant-numeric: tabular-nums; }
  thead th { background: rgba(15, 19, 29, 0.50); color: var(--muted); font-weight: 500; font-size: 11.5px; letter-spacing: 0.01em; white-space: nowrap; }
  tbody tr:hover { background: rgba(38, 42, 52, 0.50); }
  .up { color: var(--green); } .down { color: var(--red); } .warn { color: var(--orange); font-weight: 600; }

  .mk-grid { display: grid; grid-template-columns: 260px 1fr; gap: 12px; }
  @media (max-width: 900px) { .mk-grid { grid-template-columns: 1fr; } }
  .mk-list { max-height: 520px; overflow-y: auto; }
  .mk-item { display: flex; justify-content: space-between; align-items: center; padding: 9px 10px; border-radius: 9px; cursor: pointer; font-size: 13px; border: 1px solid transparent; }
  .mk-item:hover { background: #1a2233; }
  .mk-item.active { background: #1a2233; border-color: var(--blue); }
  .mk-item .sym { font-weight: 700; }
  .mk-item .px { text-align: right; font-variant-numeric: tabular-nums; }
  .mk-item .chg { font-size: 11px; }
  .chart-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; margin-bottom: 10px; }
  .chart-px { font-size: 26px; font-weight: 800; font-variant-numeric: tabular-nums; letter-spacing: -.5px; }
  .chart-meta { color: var(--muted); font-size: 12px; display: flex; gap: 14px; flex-wrap: wrap; margin-top: 2px; }
  .tf-btns { display: flex; gap: 5px; flex-wrap: wrap; }
  .tf-btns button { padding: 4px 10px; font-size: 12px; border-radius: 7px; }
  .tf-btns button.on { background: var(--blue); border-color: var(--blue); color: #fff; font-weight: 700; }
  .chart-svg { width: 100%; display: block; }
  .ohlc-line { color: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; margin-top: 6px; min-height: 15px; }
  .two-col { display: grid; grid-template-columns: 1.3fr 1fr; gap: 14px; margin-top: 14px; }
  @media (max-width: 900px) { .two-col { grid-template-columns: 1fr; } }
  .ev-item { padding: 8px 0; border-bottom: 1px solid rgba(148,163,184,0.10); font-size: 13px; }
  .ev-item:last-child { border-bottom: none; }
  .ev-time { color: var(--muted); font-size: 11px; margin-right: 6px; }
  .trader-box { padding: 10px 0; border-bottom: 1px solid rgba(148,163,184,0.10); font-size: 13px; }
  .trader-box:last-child { border-bottom: none; }
  .pill { display: inline-block; background: #1e2636; border: 1px solid var(--border); border-radius: 6px; padding: 2px 7px; margin: 4px 4px 0 0; font-size: 12px; }
  .empty { color: var(--muted); font-size: 13px; padding: 14px 0; text-align: center; }
</style>
</head>
<body>
<header class="top-nav">
  <div class="top-nav-inner">
    <div class="brand-wrap">
      <span class="brand-icon">📈</span>
      <h1>多交易所跟单模拟盘 &amp; MOM 绩效看板</h1>
      <span class="live-pill"><span class="dot"></span>实时运行中</span>
    </div>
    <nav class="main-tabs" id="mainTabs" role="tablist">
      <button class="main-tab active" data-tab="overview" onclick="switchMainTab('overview')">📊 总览 &amp; 评比</button>
      <button class="main-tab" data-tab="cex" onclick="switchMainTab('cex')">🏦 CEX (5所)</button>
      <button class="main-tab" data-tab="dex" onclick="switchMainTab('dex')">⚡ DEX 单人</button>
      <button class="main-tab" data-tab="vault" onclick="switchMainTab('vault')">🏛️ HL 金库</button>
      <button class="main-tab" data-tab="us" onclick="switchMainTab('us')">🇺🇸 美股 IBKR</button>
      <button class="main-tab" data-tab="radar" onclick="switchMainTab('radar')">🔭 招人雷达</button>
      <button class="main-tab" data-tab="positions" onclick="switchMainTab('positions')">🧾 持仓 &amp; 流水</button>
    </nav>
    <div class="meta">
      <span id="userChip"></span>
      <span id="updated">加载中...</span>
      <button onclick="refreshAccount()" title="刷新我的实盘账户">🔄 账户</button>
      <button onclick="loadAll()" title="立即刷新全盘数据" style="border-color:rgba(173,198,255,0.30);color:var(--primary-hi);">⚡ 刷新</button>
    </div>
  </div>
</header>

<main class="main-wrap">
  <section class="tab-pane active" data-pane="overview">
<div class="top-hero">
  <div class="grid-4" id="kpis"></div>
  <div class="card" id="posPieCard" style="display:flex;flex-direction:column;justify-content:space-between;">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">
      <div class="kpi-label" style="margin:0;font-weight:600;color:var(--text);">🍩 全盘持仓结构</div>
      <div style="display:flex;gap:4px;">
        <button class="btn pie-tab" data-mode="coin" onclick="setPosPieMode('coin')" style="padding:2px 7px;font-size:11px;border-color:#60a5fa;color:#93c5fd;">按币种</button>
        <button class="btn pie-tab" data-mode="side" onclick="setPosPieMode('side')" style="padding:2px 7px;font-size:11px;">多空比</button>
        <button class="btn pie-tab" data-mode="group" onclick="setPosPieMode('group')" style="padding:2px 7px;font-size:11px;">按板块</button>
      </div>
    </div>
    <div id="posPieBody" class="pie-wrap"><div class="empty" style="padding:20px 0;">加载中…</div></div>
    <div id="posPieFoot" class="kpi-sub" style="margin-top:8px;padding-top:6px;border-top:1px solid var(--border);font-size:11px;">计算敞口中…</div>
  </div>
</div>


<div class="section-title" style="margin-top:14px;" id="mom-eval-sec">🎯 实盘毕业准入 · 实盘折损 · BTC 基准对照 <span id="momEvalBadge" class="badge b-blue">加载中</span></div>
<div class="card" style="margin-top:6px;">
  <div id="momEvalSummary" style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;padding-bottom:10px;border-bottom:1px solid var(--border);font-size:12px;">
    <span style="color:var(--muted)">计算毕业标准与实盘折损中…</span>
  </div>
  <div id="momBenchChart" style="margin:10px 0 12px 0;"></div>
  <div style="overflow-x:auto;">
    <table>
      <thead>
        <tr>
          <th>席位</th>
          <th>板块</th>
          <th>模拟本任盈亏</th>
          <th>实盘折损</th>
          <th>折实盘净盈亏</th>
          <th>运行 / 闭合</th>
          <th>最大回撤</th>
          <th>Calmar</th>
          <th>实盘准入（30天 · 20笔 · 回撤≤8% · Calmar≥1.5）</th>
        </tr>
      </thead>
      <tbody id="momEvalRows"><tr><td colspan="9" class="empty">加载中…</td></tr></tbody>
    </table>
  </div>
</div>

<div class="section-title" style="margin-top:14px;" id="perf-board-sec">🏆 全员绩效评比榜（CEX + DEX + 共振 + 金库横向 PK · 含优胜涨薪） <span id="perfBoardBadge" class="badge b-blue">加载中</span></div>
<div class="card" style="overflow-x:auto;margin-top:6px;">
  <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px;">
    <div style="font-size:11px;color:var(--muted);">
      <b>优胜涨薪实盘规则</b> · CEX：本任 ≥+15% 且当前回撤 ≤8% → <b>S级 1.50x</b>；≥+5% 且回撤 ≤6% → <b>A级 1.25x+</b>；高盈利(≥+15%)回撤8~15% → <b>B级保盈 1.00x</b>；亏3%/普通回撤8%(高盈15%)/水下破均线2% → <b>C级 0.50x</b> ｜ DEX(HL)：≥+8% 且≥3平仓回撤≤3% → <b>S级 1.50x</b>；≥+3% 且≥2平仓回撤≤2.5% → <b>A级 1.25x</b>；亏2%/回撤4% → <b>C级 0.60x</b>（仍受硬止损/总敞口上限约束）
    </div>
    <div id="perfFilterBar" style="display:flex;gap:6px;flex-wrap:wrap;">
      <button class="btn perf-flt" data-flt="all" onclick="setPerfFilter('all')" style="padding:3px 9px;font-size:11px;border-color:#60a5fa;color:#93c5fd;">全部</button>
      <button class="btn perf-flt" data-flt="cex" onclick="setPerfFilter('cex')" style="padding:3px 9px;font-size:11px;">🏦 CEX单人</button>
      <button class="btn perf-flt" data-flt="dex" onclick="setPerfFilter('dex')" style="padding:3px 9px;font-size:11px;">⚡ DEX单人</button>
      <button class="btn perf-flt" data-flt="res" onclick="setPerfFilter('res')" style="padding:3px 9px;font-size:11px;">🎯 共振</button>
      <button class="btn perf-flt" data-flt="vault" onclick="setPerfFilter('vault')" style="padding:3px 9px;font-size:11px;">🏛️ 金库</button>
    </div>
  </div>
  <table>
    <thead>
      <tr>
        <th>排名</th>
        <th>员工 / 板块</th>
        <th>绩效档位</th>
        <th>实盘倍率 (涨薪/降权)</th>
        <th title="基准50 + 本任ROI×2.5 + min(Calmar,10)×1.8 - max(MDD-2,0)×1.2 - 磨损%×5，封顶0~100">绩效分</th>
        <th>实时净值 / 本任 ROI</th>
        <th>已实现 / 浮盈</th>
        <th>最大 / 当前回撤</th>
        <th>胜负 / 磨损</th>
        <th>在岗</th>
      </tr>
    </thead>
    <tbody id="perfBoardRows"><tr><td colspan="10" class="empty">加载中…</td></tr></tbody>
  </table>
</div>

<div class="section-title">🧪 1,000 U 模拟盘跟单监控 <span id="paperBadge" class="badge b-blue">加载中</span></div>
<div class="paper-cols-3" id="paperKpis"></div>

<div class="card" id="paperNav" style="margin-top:10px"></div>

<div class="section-title">🤝 我的跟单（OKX Copy Trading）</div>
<div class="res-grid" id="mycopy"></div>


  </section>

  <section class="tab-pane" data-pane="cex">
<div class="section-title" style="margin-top:16px;" id="okx-rot-card">🏦 CEX 交易员轮换、替补与退役监控（OKX + Binance + Bybit + Bitget + Gate 五所联合池） <span id="okxRotBadge" class="badge b-blue">加载中</span></div>
<div class="card" style="overflow-x:auto;margin-bottom:14px;">
  <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px;">
    <div id="okxChallengerBar" style="display:none;width:100%;font-size:12px;margin-bottom:6px;padding:8px 12px;border-radius:6px;background:rgba(167,139,250,0.12);border:1px solid rgba(167,139,250,0.45);color:#e9d5ff;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;"></div>
    <div id="okxPoolBar" style="width:100%;font-size:12px;margin-bottom:6px;padding:8px 10px;border-radius:6px;background:#161d2b;border:1px solid var(--border);display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">
      <span id="okxPoolSummary" style="color:var(--text);">🏦 CEX 固定总资金池加载中…</span>
      <span style="display:flex;align-items:center;gap:6px;">
        <button id="okxAutoToggleBtn" class="btn" style="padding:3px 9px;font-size:11px;">自动轮换: 加载中</button>
        <button id="okxRunRotateBtn" class="btn" style="padding:3px 9px;font-size:11px;border-color:#34d399;color:#6ee7b7;">⚡ 立即执行轮换</button>
      </span>
    </div>
    <div style="font-size:12px;color:var(--muted);">
      淘汰红线：净值&lt;85% · 峰值回撤≥15% · 已平满5笔全败 · 带单员copyPnl≤0 ｜ 每日 08:20 CST 自动体检 + 分档扫描（不自动强平，需人工确认）
    </div>
    <div style="display:flex;align-items:center;gap:8px;">
      <span id="okxRescanMsg" style="font-size:11px;color:var(--muted);"></span>
      <button id="okxRescanBtn" class="btn" style="padding:4px 10px;font-size:11px;border-color:#fbbf24;color:#fde68a;">🔄 手动扫描OKX</button>
    </div>
  </div>
  <table>
    <thead><tr><th>在跑席位</th><th>体检状态</th><th>实时净值 / ROI</th><th>当前/最大回撤</th><th>持仓 / 胜负</th><th>MOM仓位(均线×风平)</th><th>带单员 copyPnl</th><th>预警明细</th><th>人工审批</th></tr></thead>
    <tbody id="okxRotRows"><tr><td colspan="9" class="empty">加载中…</td></tr></tbody>
  </table>
  <div style="font-size:12px;font-weight:600;color:var(--muted);margin:12px 0 6px;" id="okxBackupTitle">🎯 CEX 联合替补候选池（OKX + Binance + Bybit + Bitget + Gate · 按档位/Calmar 筛选）</div>
  <table>
    <thead><tr><th>候选交易员</th><th>档位 / 评分</th><th>Calmar</th><th>回撤</th><th>copyPnl</th><th>公开率</th><th>当前持仓</th><th>人工审批</th></tr></thead>
    <tbody id="okxBackupRows"><tr><td colspan="8" class="empty">加载中…</td></tr></tbody>
  </table>
  <details id="okxRetiredDetails" style="margin-top:12px;">
    <summary id="okxRetiredTitle" style="cursor:pointer;list-style:none;display:inline-flex;align-items:center;gap:8px;padding:5px 10px;border-radius:6px;background:#161d2b;border:1px solid var(--border);font-size:12px;font-weight:600;color:var(--muted);user-select:none;">
      <span>📦 CEX 已退役名单（历史存档 · 支持复评回收）</span>
      <span id="okxRetiredCount" class="badge">加载中</span>
      <span style="font-size:11px;color:#93c5fd;">点击展开/折叠 ▾</span>
    </summary>
    <table style="margin-top:8px;">
      <thead><tr><th>退役交易员</th><th>最终权益 / 盈亏</th><th>最大回撤</th><th>胜 / 负</th><th>当前档位 / copyPnl</th><th>复评状态</th><th>操作</th></tr></thead>
      <tbody id="okxRetiredRows"><tr><td colspan="7" class="empty">暂无退役记录</td></tr></tbody>
    </table>
  </details>
</div>

  </section>

  <section class="tab-pane" data-pane="dex">
<div class="section-title" style="margin-top:16px;" id="hl-rot-card">🔄 DEX 交易员轮换与退出监控（Hyperliquid / 链上） <span id="hlRotBadge" class="badge b-blue">加载中</span></div>
<div class="card" style="overflow-x:auto;">
  <div id="hlRotRules" style="font-size:12px;color:var(--muted);margin-bottom:8px;">
    <b>v2.5-revB</b> · 自动熔断：净值&lt;92% 或 账户总额峰值回撤≥8% · 单仓硬止损 -20%（3x上限 · 单仓≤15% / 总仓≤30% / 计划止损风险≤6% · 建仓成本偏离 [-3%,+1.5%]）｜ 跨账户单币同向：全部活跃账户合权益 × 2.5% 风险 / 35% 名义（跨进程原子锁） ｜ 每日 08:15 串行链：扫描 → 体检 → 周日换池 (CST)
  </div>
  <div id="hlApproveBar" style="display:none;margin-bottom:10px;padding:10px 12px;border-radius:8px;background:#24191b;border:1px solid #f87171;font-size:13px;"></div>
  <div id="hlPoolSummary" style="font-size:12px;margin-bottom:8px;padding:6px 10px;border-radius:6px;background:#161d2b;border:1px solid var(--border);color:#cbd5e1;">🏦 HL 单人中央母池加载中…</div>
  <div id="hlPortExp" style="font-size:12px;margin-bottom:8px;padding:6px 10px;border-radius:6px;background:#161d2b;border:1px solid var(--border);color:var(--muted);">📊 HL 组合总敞口计算中…</div>
  <table>
    <thead><tr><th>席位</th><th>体检状态</th><th>实时净值 / ROI</th><th>当前回撤</th><th>持仓 / 平仓</th><th>带单员链上权益</th><th>有效杠杆</th><th>日均单量</th><th>预警 / 退出明细</th><th>人工审批</th></tr></thead>
    <tbody id="hlRotRows"><tr><td colspan="10" class="empty">加载中…</td></tr></tbody>
  </table>
  <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin:10px 0 6px;">
    <div style="font-size:12px;font-weight:600;color:var(--muted);" id="hlBackupTitle">🎯 DEX 联合替补候选池（HL四层扫描 + Hyperdash中户聪明钱 · 统一100分制 S/A/B/C 分档）</div>
    <div style="display:flex;align-items:center;gap:8px;">
      <span id="hlRescanMsg" style="font-size:11px;color:var(--muted);"></span>
      <button id="hlRescanBtn" class="btn" style="padding:4px 10px;font-size:11px;border-color:#60a5fa;color:#93c5fd;">🔄 手动扫描(100人)</button>
    </div>
  </div>
  <table>
    <thead><tr><th>候选交易员</th><th title="满分23 = Calmar(上限15) + Maker友好(2) + 低频(2) + 低杠杆(2) + 胜率(2)">综合评分</th><th>链上权益</th><th>30d ROI</th><th>真实回撤</th><th>Calmar</th><th>日均单量</th><th>有效杠杆</th><th>主做币种</th><th>人工审批</th></tr></thead>
    <tbody id="hlBackupRows"><tr><td colspan="10" class="empty">加载中…</td></tr></tbody>
  </table>
</div>

  </section>

  <section class="tab-pane" data-pane="vault">
<div class="section-title" style="margin-top:16px;" id="hl-my-vaults-card">💰 我的 Hyperliquid 实盘金库持仓 <span id="hlMyVaultBadge" class="badge b-long">加载中</span></div>
<div class="card" style="overflow-x:auto;margin-bottom:14px;">
  <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;margin-bottom:10px;">
    <div style="display:flex;flex-wrap:wrap;align-items:center;gap:14px;font-size:12px;">
      <span style="color:var(--muted);">主地址 <code id="hlMyVaultUser" style="color:#cbd5e1;">0xfb9c...4568</code></span>
      <span>总净值 <b id="hlMyVaultTotalEq" style="font-size:14px;color:#f8fafc;">--</b></span>
      <span>当前盈亏 <b id="hlMyVaultTotalPnl" style="font-size:13px;">--</b></span>
      <span>累计盈亏 <b id="hlMyVaultTotalAllPnl" style="font-size:13px;">--</b></span>
    </div>
    <div style="display:flex;align-items:center;gap:8px;">
      <span id="hlMyVaultMsg" style="font-size:11px;color:var(--muted);"></span>
      <button id="hlMyVaultRefreshBtn" class="btn" style="padding:4px 10px;font-size:11px;border-color:#4ade80;color:#86efac;">🔄 刷新实盘金库</button>
    </div>
  </div>
  <table>
    <thead><tr><th>金库名称</th><th>当前净值 (USDC)</th><th>占比</th><th>当前盈亏 (PnL)</th><th>历史累计盈亏</th><th>官方 APR</th><th>持仓天数</th><th>锁定期 / 解锁时间 (UTC+8)</th></tr></thead>
    <tbody id="hlMyVaultRows"><tr><td colspan="8" class="empty">加载中…</td></tr></tbody>
  </table>
</div>

<div class="section-title" style="margin-top:16px;" id="hl-vaults-card">🏦 Hyperliquid 金库稳健排行筛选（长周期排雷） <span id="hlVaultBadge" class="badge b-blue">加载中</span></div>
<div class="card" style="overflow-x:auto;margin-bottom:14px;">
  <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px;">
    <div style="font-size:12px;color:var(--muted);">
      严筛口径：开放存入 · TVL≥50K · 存活≥30d · 管理者自投≥5%(HLP除外) · 30d回撤≤30% · 历史回撤≤45% · 按<b>v2综合评分(卡玛25+夏普18+低回撤22+TVL15+存活10+30d动量10)</b>排序
    </div>
    <div style="display:flex;align-items:center;gap:8px;">
      <span id="hlVaultMsg" style="font-size:11px;color:var(--muted);"></span>
      <button id="hlVaultRescanBtn" class="btn" style="padding:4px 10px;font-size:11px;border-color:#60a5fa;color:#93c5fd;">🔄 刷新金库排行</button>
    </div>
  </div>
  <div style="margin-bottom:12px;padding:10px;border:1px solid rgba(148,163,184,0.16);border-radius:10px;background:rgba(15,23,42,0.45);">
    <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:6px;margin-bottom:6px;">
      <div style="font-size:12px;font-weight:600;color:#e2e8f0;">🛡️ 在位 6 金库体检与一键换库 <span style="font-weight:400;color:var(--muted);">（用户金库 1 天 / HLP 4 天锁定期，建议低频按预警审批换库；HLP 固定压舱石）</span></div>
      <span id="hlVaultSwapMsg" style="font-size:11px;color:#93c5fd;"></span>
    </div>
    <div id="hlVaultPoolSummary" style="font-size:12px;margin-bottom:8px;padding:6px 10px;border-radius:6px;background:#161d2b;border:1px solid var(--border);color:#cbd5e1;">🏦 HL 金库中央母池加载中…</div>
    <table>
      <thead><tr><th>席位</th><th>体检状态</th><th>净值 / ROI</th><th>回撤</th><th>TVL / 变化</th><th>30D / 榜内</th><th>预警明细</th><th>一键换库</th></tr></thead>
      <tbody id="hlVaultSeatRows"><tr><td colspan="8" class="empty">加载中…</td></tr></tbody>
    </table>
  </div>
  <table>
    <thead><tr><th>#</th><th>金库名称</th><th>TVL</th><th>存活</th><th>官方APR</th><th>历史累计</th><th>历史年化(CAGR)</th><th>历史回撤</th><th>v2评分 / 卡玛</th><th>历史夏普</th><th>30d收益/回撤</th><th>管理者%</th><th>杠杆/浮盈</th><th>当前持仓</th></tr></thead>
    <tbody id="hlVaultRows"><tr><td colspan="14" class="empty">加载中…</td></tr></tbody>
  </table>
</div>

  </section>

  <section class="tab-pane" data-pane="us">
<div class="section-title" style="margin-top:16px;" id="us-stock-card">🇺🇸 美股 13F 大佬共振 &amp; IBKR 模拟盘（SEC 官方免费源） <span id="usStockBadge" class="badge b-blue">加载中</span></div>
<div class="card" style="overflow-x:auto;margin-bottom:14px;">
  <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px;">
    <div style="display:flex;gap:6px;flex-wrap:wrap;">
      <button class="btn us-tab" data-tab="ibkr" style="padding:4px 10px;font-size:12px;border-color:#60a5fa;color:#93c5fd;">🏦 IBKR 模拟盘持仓 / 挂单</button>
      <button class="btn us-tab" data-tab="r13f" style="padding:4px 10px;font-size:12px;">🔥 13F 顶级大佬共振池</button>
      <button class="btn us-tab" data-tab="form4" style="padding:4px 10px;font-size:12px;">🕵️ Form 4 高管真金增持</button>
      <button class="btn us-tab" data-tab="d13" style="padding:4px 10px;font-size:12px;">🎯 13D 机构举牌(5%+)</button>
      <button class="btn us-tab" data-tab="cot" style="padding:4px 10px;font-size:12px;">📊 CFTC COT 期货大户持仓</button>
    </div>
    <div id="usStockMeta" style="font-size:11px;color:var(--muted);"></div>
  </div>
  <div id="usStockKpi" style="display:flex;flex-wrap:wrap;gap:14px;font-size:12px;margin-bottom:8px;padding:8px 10px;border:1px solid rgba(148,163,184,0.16);border-radius:8px;background:rgba(15,23,42,0.45);"></div>
  <table id="usStockTable">
    <thead id="usStockHead"></thead>
    <tbody id="usStockBody"><tr><td class="empty">加载中…</td></tr></tbody>
  </table>
</div>

  </section>

  <section class="tab-pane" data-pane="radar">
<div class="section-title" style="margin-top:16px;" id="multi-scout-card">🔭 全渠道交易员招人雷达（OKX · Binance · Bitget · Bybit · Gate · HL 严选 · Hyperdash · HL 金库 · Drift · Polymarket） <span id="scoutBadge" class="badge b-blue">加载中</span></div>
<div class="card" style="overflow-x:auto;margin-bottom:14px;">
  <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px;">
    <div style="display:flex;gap:6px;flex-wrap:wrap;">
      <button class="btn scout-tab" data-tab="okx" style="padding:4px 10px;font-size:12px;">🔵 OKX 公开榜</button>
      <button class="btn scout-tab" data-tab="binance" style="padding:4px 10px;font-size:12px;border-color:#fbbf24;color:#fde68a;">🟡 Binance 90D 严选</button>
      <button class="btn scout-tab" data-tab="bitget" style="padding:4px 10px;font-size:12px;">🩵 Bitget 合约榜</button>
      <button class="btn scout-tab" data-tab="bybit" style="padding:4px 10px;font-size:12px;">🟠 Bybit 榜单</button>
      <button class="btn scout-tab" data-tab="gate" style="padding:4px 10px;font-size:12px;">🟩 Gate 合约榜</button>
      <button class="btn scout-tab" data-tab="hl_strict" style="padding:4px 10px;font-size:12px;">🧬 HL 四层严选</button>
      <button class="btn scout-tab" data-tab="hyperdash" style="padding:4px 10px;font-size:12px;">⚡ Hyperdash 中户聪明钱</button>
      <button class="btn scout-tab" data-tab="hl_vault" style="padding:4px 10px;font-size:12px;">🏦 HL 金库榜</button>
      <button class="btn scout-tab" data-tab="drift" style="padding:4px 10px;font-size:12px;">🟣 Drift(Solana) 金库</button>
      <button class="btn scout-tab" data-tab="polymarket" style="padding:4px 10px;font-size:12px;">🔮 Polymarket 聪明钱</button>
    </div>
    <div style="display:flex;align-items:center;gap:8px;">
      <span id="scoutMsg" style="font-size:11px;color:var(--muted);"></span>
      <button id="scoutRescanBtn" class="btn" style="padding:4px 10px;font-size:11px;border-color:#60a5fa;color:#93c5fd;">🔄 立即扫描四渠道</button>
    </div>
  </div>
  <div id="scoutNote" style="font-size:12px;color:var(--muted);margin-bottom:8px;"></div>
  <table id="scoutTable">
    <thead id="scoutHead"></thead>
    <tbody id="scoutBody"><tr><td colspan="10" class="empty">加载中…</td></tr></tbody>
  </table>
</div>

  </section>

  <section class="tab-pane" data-pane="positions">
    <div class="section-title">🧾 全盘模拟盘当前持仓 &amp; 开平仓流水</div>
<div class="two-col" style="margin-top:0; margin-bottom:14px;">
  <div class="card" style="overflow-x:auto;">
    <div style="font-size:13px;font-weight:600;margin-bottom:8px;">📌 模拟盘当前持仓</div>
    <table>
      <thead><tr><th>合约</th><th>方向 / 杠杆</th><th>保证金 / 名义 / 敞口</th><th>入场价 / 偏差</th><th>实时浮盈亏</th><th>账本</th><th>占他本金</th></tr></thead>
      <tbody id="paperPos"></tbody>
    </table>
  </div>
  <div class="card" style="overflow-x:auto;">
    <div style="font-size:13px;font-weight:600;margin-bottom:8px;">🧾 模拟盘开平仓流水</div>
    <div id="paperTrades"></div>
  </div>
</div>

  </section>
</main>
<script>

// ================= Main Tab Switcher (URL Hash + LocalStorage) =================
const _MAIN_TABS = ['overview', 'cex', 'dex', 'vault', 'us', 'radar', 'positions'];
function switchMainTab(tabId, skipScroll) {
  if (!_MAIN_TABS.includes(tabId)) tabId = 'overview';
  document.querySelectorAll('#mainTabs .main-tab').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.tab === tabId);
  });
  document.querySelectorAll('.tab-pane').forEach(pane => {
    pane.classList.toggle('active', pane.dataset.pane === tabId);
  });
  try { localStorage.setItem('mom_dash_tab', tabId); } catch (_) {}
  try {
    if (location.hash !== '#tab=' + tabId) history.replaceState(null, '', '#tab=' + tabId);
  } catch (_) {}
  if (!skipScroll) window.scrollTo({ top: 0, behavior: 'instant' });
}
(function initMainTab() {
  const m = (location.hash || '').match(/tab=([a-z]+)/);
  let saved = '';
  try { saved = localStorage.getItem('mom_dash_tab') || ''; } catch (_) {}
  switchMainTab((m && m[1]) || saved || 'overview', true);
  window.addEventListener('hashchange', () => {
    const hm = (location.hash || '').match(/tab=([a-z]+)/);
    if (hm && hm[1]) switchMainTab(hm[1], false);
  });
  window.addEventListener('keydown', (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const tag = (document.activeElement && document.activeElement.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
    const idx = Number(e.key) - 1;
    if (idx >= 0 && idx < _MAIN_TABS.length) switchMainTab(_MAIN_TABS[idx], false);
  });
})();

const fmt = (n, d=2) => {
  if (n === null || n === undefined || n === '') return '-';
  const v = Number(n);
  if (Number.isNaN(v)) return n;
  return Math.abs(v) >= 1000 ? v.toLocaleString('en-US', {maximumFractionDigits: d}) : Number(v.toFixed(d)).toString();
};


// ================= K 线图 =================
async function selectInst(inst) {
  window.__curInst = inst;
  document.querySelectorAll('.mk-item').forEach(x =>
    x.classList.toggle('active', x.dataset.inst === inst));
  document.getElementById('chSym').textContent = inst;
  await loadKlines(inst, window.__bar || '15m');
}

async function loadKlines(inst, bar) {
  const svg = document.getElementById('chSvg');
  const pxEl = document.getElementById('chPx');
  const metaEl = document.getElementById('chMeta');
  const ohlcEl = document.getElementById('chOhlc');
  const m = (window.__mkts || []).find(x => x.instId === inst) || {};
  try {
    const r = await fetch(`/api/klines?inst=${encodeURIComponent(inst)}&bar=${bar}&limit=120`);
    const d = await r.json();
    const ks = d.klines || [];
    if (!ks.length) { svg.innerHTML = '<text x="450" y="170" fill="#8b949e" text-anchor="middle" font-size="13">暂无 K 线数据</text>'; return; }
    window.__kl = ks;
    const posList = ((window.__overview || {}).paper_positions || {})[inst] || [];
    drawCandles(svg, ks, posList);
    const last = ks[ks.length - 1];
    const prev = ks[ks.length - 2] || last;
    const up = last.c >= prev.c;
    pxEl.textContent = fmt(last.c, 4);
    pxEl.className = 'chart-px ' + (up ? 'up' : 'down');
    const chg = Number(m.chg24h_pct || ((last.c - ks[0].c) / ks[0].c * 100));
    const fr = m.funding_pct;
    metaEl.innerHTML = `
      <span class="${chg >= 0 ? 'up' : 'down'}">24h ${chg >= 0 ? '+' : ''}${Number(chg).toFixed(2)}%</span>
      <span class="${fr !== null && Math.abs(fr) >= 0.05 ? 'warn' : ''}">资金费率 ${fr === null || fr === undefined ? '-' : (fr >= 0 ? '+' : '') + fr + '%'}</span>
      <span>周期 ${bar}</span>
      <span>${ks.length} 根</span>`;
    ohlcEl.innerHTML = `<span class="${up ? 'up' : 'down'}">开 ${fmt(last.o,4)} · 高 ${fmt(last.h,4)} · 低 ${fmt(last.l,4)} · 收 ${fmt(last.c,4)}</span>`;
  } catch (e) {
    svg.innerHTML = '<text x="450" y="170" fill="#ef4444" text-anchor="middle" font-size="13">K 线加载失败</text>';
  }
}

function drawCandles(svg, ks, posList) {
  const W = 900, H = 340, PL = 8, PR = 62, PT = 12, PB = 26;
  const iw = W - PL - PR, ih = H - PT - PB;
  const volH = 54;
  const priceH = ih - volH - 8;
  const hi = Math.max(...ks.map(k => k.h)), lo = Math.min(...ks.map(k => k.l));
  const pad = (hi - lo) * 0.06 || hi * 0.001;
  const top = hi + pad, bot = lo - pad;
  const Y = v => PT + (top - v) / (top - bot) * priceH;
  const bw = iw / ks.length;
  const cw = Math.max(1.2, bw * 0.62);
  const maxV = Math.max(...ks.map(k => k.v)) || 1;
  const GREEN = '#22c55e', RED = '#ef4444', MUTED = '#8b949e';
  let out = '';

  // 横向网格 + 右侧价格刻度
  for (let i = 0; i <= 4; i++) {
    const v = bot + (top - bot) * i / 4;
    const y = Y(v);
    out += `<line x1="${PL}" y1="${y}" x2="${W - PR}" y2="${y}" stroke="#222a3a" stroke-width="1"/>`;
    out += `<text x="${W - PR + 6}" y="${y + 4}" fill="${MUTED}" font-size="11">${fmt(v, 2)}</text>`;
  }
  // 时间轴（4 个刻度）
  for (let i = 0; i < 4; i++) {
    const id = Math.floor((ks.length - 1) * i / 3);
    const k = ks[id];
    const d = new Date(k.ts);
    const lbl = window.__bar === '1D'
      ? `${d.getMonth() + 1}/${d.getDate()}`
      : `${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`;
    out += `<text x="${PL + iw * i / 3}" y="${H - 8}" fill="${MUTED}" font-size="10" text-anchor="middle">${lbl}</text>`;
  }
  // K 线 + 成交量
  ks.forEach((k, i) => {
    const x = PL + bw * i + bw / 2;
    const isUp = k.c >= k.o;
    const col = isUp ? GREEN : RED;
    const yO = Y(k.o), yC = Y(k.c);
    const yT = Math.min(yO, yC), yB = Math.max(yO, yC);
    out += `<line x1="${x}" y1="${Y(k.h)}" x2="${x}" y2="${Y(k.l)}" stroke="${col}" stroke-width="1"/>`;
    out += `<rect x="${x - cw / 2}" y="${yT}" width="${cw}" height="${Math.max(1, yB - yT)}" fill="${col}"/>`;
    const vh = k.v / maxV * volH;
    out += `<rect x="${x - cw / 2}" y="${PT + priceH + 8 + (volH - vh)}" width="${cw}" height="${vh}" fill="${col}" opacity="0.35"/>`;
  });
  // ===== 持仓开仓价横线（我的模拟盘持仓）=====
  (posList || []).forEach(p => {
    const y = Y(p.entry_px);
    if (y < PT || y > PT + priceH) return;          // 超出可视区间就跳过
    const isLong = p.side === 'long';
    const col = isLong ? GREEN : RED;
    const tag = `${p.book.replace('.eth','')} ${isLong ? '多' : '空'}${Math.round(p.lever)}x` + (p.n > 1 ? ` ×${p.n}` : '');
    const tw = Math.max(74, tag.length * 7 + 14);
    out += `<line x1="${PL}" y1="${y}" x2="${W - PR}" y2="${y}" stroke="${col}" stroke-width="1.2" stroke-dasharray="7 4" opacity="0.75"/>`;
    out += `<rect x="${PL + 2}" y="${y - 9}" width="${tw}" height="17" fill="${col}" opacity="0.9" rx="3"/>`;
    out += `<text x="${PL + 8}" y="${y + 4}" fill="#0b0e14" font-size="11" font-weight="700">${tag} ${fmt(p.entry_px, 2)}</text>`;
  });

  // 最新价虚线
  const last = ks[ks.length - 1];
  const ly = Y(last.c);
  const lc = last.c >= last.o ? GREEN : RED;
  out += `<line x1="${PL}" y1="${ly}" x2="${W - PR}" y2="${ly}" stroke="${lc}" stroke-width="1" stroke-dasharray="4 3" opacity="0.8"/>`;
  out += `<rect x="${W - PR}" y="${ly - 9}" width="${PR - 2}" height="18" fill="${lc}" rx="3"/>`;
  out += `<text x="${W - PR + 4}" y="${ly + 4}" fill="#0b0e14" font-size="11" font-weight="700">${fmt(last.c, 2)}</text>`;

  // ===== 十字光标层（默认隐藏，鼠标移入显示）=====
  out += `<g id="crossG" style="display:none;pointer-events:none;">
            <line id="crossV" y1="${PT}" y2="${PT + ih}" stroke="#8b949e" stroke-width="1" stroke-dasharray="3 3" opacity="0.85"/>
            <line id="crossH" x1="${PL}" x2="${W - PR}" stroke="#8b949e" stroke-width="1" stroke-dasharray="3 3" opacity="0.85"/>
            <rect id="crossTag" width="${PR - 2}" height="17" fill="#8b949e" rx="3"/>
            <text id="crossTagT" fill="#0b0e14" font-size="11" font-weight="700"></text>
          </g>`;
  out += `<rect id="hitArea" x="${PL}" y="${PT}" width="${iw}" height="${ih}" fill="transparent" style="cursor:crosshair;"/>`;
  svg.innerHTML = out;
  bindCrosshair(svg, ks, {PL, PT, iw, ih, W, H, PR, bw, Y, top, bot});
}

function bindCrosshair(svg, ks, g) {
  const area = svg.querySelector('#hitArea');
  const cg = svg.querySelector('#crossG');
  if (!area || !cg) return;
  const v = svg.querySelector('#crossV'), h = svg.querySelector('#crossH');
  const tag = svg.querySelector('#crossTag'), tagT = svg.querySelector('#crossTagT');
  const ohlcEl = document.getElementById('chOhlc');
  const baseHtml = ohlcEl.innerHTML;
  area.onmousemove = ev => {
    const r = svg.getBoundingClientRect();
    const x = (ev.clientX - r.left) / r.width * g.W;
    const y = (ev.clientY - r.top) / r.height * g.H;
    if (x < g.PL || x > g.PL + g.iw || y < g.PT || y > g.PT + g.ih) { area.onmouseleave(); return; }
    const i = Math.min(ks.length - 1, Math.max(0, Math.floor((x - g.PL) / g.bw)));
    const k = ks[i];
    const xc = g.PL + g.bw * i + g.bw / 2;
    cg.style.display = '';
    v.setAttribute('x1', xc); v.setAttribute('x2', xc);
    h.setAttribute('y1', y); h.setAttribute('y2', y);
    const pv = g.bot + (g.top - g.bot) * (1 - (y - g.PT) / (g.ih));
    tag.setAttribute('x', g.W - g.PR); tag.setAttribute('y', Math.max(g.PT, y - 8.5));
    tagT.setAttribute('x', g.W - g.PR + 5); tagT.setAttribute('y', Math.max(g.PT, y - 8.5) + 12.5);
    tagT.textContent = fmt(pv, 2);
    const up = k.c >= k.o;
    const d = new Date(k.ts);
    const ts = `${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')} ${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`;
    ohlcEl.innerHTML = `<span class="${up?'up':'down'}">${ts} 开 ${fmt(k.o,4)} 高 ${fmt(k.h,4)} 低 ${fmt(k.l,4)} 收 ${fmt(k.c,4)}</span> <span style="color:var(--muted)">量 ${fmt(k.v,0)}</span>`;
  };
  area.onmouseleave = () => { cg.style.display = 'none'; ohlcEl.innerHTML = baseHtml; };
}

const avatarHtml = (url, name, size=28) => {
  const ch = (name || '?').trim().charAt(0).toUpperCase();
  const cls = size <= 22 ? 'avatar-sm' : 'avatar';
  if (url) {
    return `<img class="${cls}" src="${url}" alt="${ch}" referrerpolicy="no-referrer" onerror="this.outerHTML='<span class=avatar-fb style=width:${size}px;height:${size}px;font-size:${Math.round(size*0.48)}px>${ch}</span>'">`;
  }
  return `<span class="avatar-fb" style="width:${size}px;height:${size}px;font-size:${Math.round(size*0.48)}px">${ch}</span>`;
};

async function loadAll() {
  const res = await fetch('/api/overview');
  const d = await res.json();
  document.getElementById('updated').textContent = '更新: ' + (d.market.updated_at || d.copywatch.updated_at || '-');

  const acc = d.account || {};
  const prof = acc.profile || {};
  if (prof.nickName) {
    document.getElementById('userChip').innerHTML = `<span class="user-chip">${avatarHtml(prof.portLink, prof.nickName, 20)}<span>${prof.nickName}</span></span>`;
  }

  // KPIs
  const tradingEq = Number(acc.trading_total_eq_usd || 0);
  const savingsAmt = (acc.savings_balances || []).reduce((s, x) => s + Number(x.amt || 0), 0);
  const totalUsd = tradingEq + savingsAmt;
  const copiedList = acc.copied_lead_traders || [];
  const copySubpos = acc.copy_subpositions || [];
  const copyTotalPnl = copiedList.reduce((s, x) => s + Number(x.copyTotalPnl || 0), 0);
  const resCount = (d.copywatch.resonance_signals || []).length;
  const poolSize = d.copywatch.pool_size || (d.copywatch.traders || []).length;

  // 最顶部全盘总盈亏 KPI（替代原 OKX 个人账户第一行）
  const _pBooks = (d.paper_books && d.paper_books.length) ? d.paper_books : [];
  let _totEq = 0, _totInit = 0, _totOrig = 0, _totUpl = 0, _totRlz = 0, _totFees = 0, _totOpen = 0;
  let _cexEq = 0, _cexInit = 0, _cexOrig = 0, _cexN = 0;
  let _dexPnl = 0, _resPnl = 0, _vltPnl = 0, _hlInit = 0, _hlN = 0;
  for (const b of _pBooks) {
    const code = String(b.leader_code || '');
    const src = String(b.source || '');
    const init = Number(b.initial_capital || 1000);
    const orig = Number(b.original_slot_capital || init);
    const eq = Number(b.last_equity ?? init);
    const ops = Object.values(b.open_positions || {});
    const upl = ops.reduce((s, x) => s + Number(x.last_upl || 0), 0);
    const rlz = Number(b.total_realized_pnl != null ? b.total_realized_pnl : ((b._perf || {}).realized || 0));
    _totEq += eq; _totInit += init; _totOrig += orig;
    _totUpl += upl; _totRlz += rlz; _totFees += Number(b.total_fees || 0); _totOpen += ops.length;
    if (code.startsWith('HL_VAULT_') || src === 'hyperliquid_vault') {
      _vltPnl += (eq - init); _hlInit += init; _hlN++;
    } else if (code === 'HL_RESONANCE' || src === 'hyperliquid_resonance') {
      _resPnl += (eq - init); _hlInit += init; _hlN++;
    } else if (code.startsWith('HL_') || src === 'hyperliquid') {
      _dexPnl += (eq - init); _hlInit += init; _hlN++;
    } else {
      _cexEq += eq; _cexInit += init; _cexOrig += orig; _cexN++;
    }
  }
  const _mp = d.mother_pools || {};
  const _poolCashTot = Number(_mp.total_cash || 0);
  const _poolFixedTot = Number(_mp.total_fixed || _totOrig || 19000);
  const _cexCash = Number(_mp.cex_cash || 0);
  const _cexFixed = Number(_mp.cex_fixed || 6000);
  const _hlCash = Number(_mp.hl_cash || 0) + Number(_mp.vault_cash || 0);
  const _totTermPnl = _totEq - _totInit;
  const _totTermRoi = _totInit > 0 ? (_totTermPnl / _totInit * 100) : 0;
  const _grandEq = _totEq + _poolCashTot;
  const _totCumPnl = _grandEq - _poolFixedTot;
  const _totCumRoi = _poolFixedTot > 0 ? (_totCumPnl / _poolFixedTot * 100) : 0;
  const _cexTermPnl = _cexEq - _cexInit;
  const _cexPoolEq = _cexEq + _cexCash;
  const _cexPoolPnl = _cexPoolEq - _cexFixed;
  const _cexPoolRoi = _cexFixed > 0 ? (_cexPoolPnl / _cexFixed * 100) : 0;
  const _hlTermPnl = _dexPnl + _resPnl + _vltPnl;
  const _hlTermRoi = _hlInit > 0 ? (_hlTermPnl / _hlInit * 100) : 0;

  document.getElementById('kpis').innerHTML = `
    <div class="card">
      <div class="kpi-label">💰 模拟盘全盘总盈亏（含中央池）${_pBooks.some(b=>b.funding_pending)?'<span class="badge b-yellow">暂估 · 资金费待核</span>':''}</div>
      <div class="kpi-val ${_totCumPnl>=0?'up':'down'}">${_totCumPnl>=0?'+':''}${fmt(_totCumPnl, 2)} U <span style="font-size:14px;">(${_totCumRoi>=0?'+':''}${fmt(_totCumRoi,2)}%)</span></div>
      <div class="kpi-sub">总本金 <b>${fmt(_poolFixedTot, 0)} U</b> → 总权益 <b>${fmt(_grandEq, 2)} U</b>（含中央现金 ${fmt(_poolCashTot, 2)} U）· ${_pBooks.length} 席 / ${_totOpen} 仓</div>
    </div>
    <div class="card">
      <div class="kpi-label">📈 现役本任总盈亏</div>
      <div class="kpi-val ${_totTermPnl>=0?'up':'down'}">${_totTermPnl>=0?'+':''}${fmt(_totTermPnl, 2)} U <span style="font-size:14px;">(${_totTermRoi>=0?'+':''}${fmt(_totTermRoi,2)}%)</span></div>
      <div class="kpi-sub">本任本金 <b>${fmt(_totInit, 2)} U</b> · 已实现 <span class="${_totRlz>=0?'up':'down'}">${_totRlz>=0?'+':''}${fmt(_totRlz,2)}</span> · 浮盈 <span class="${_totUpl>=0?'up':'down'}">${_totUpl>=0?'+':''}${fmt(_totUpl,2)}</span> · 费 ${fmt(_totFees,2)} U</div>
    </div>
    <div class="card">
      <div class="kpi-label">🏦 CEX 母池（${_cexN} 席）</div>
      <div class="kpi-val ${_cexPoolPnl>=0?'up':'down'}">${_cexPoolPnl>=0?'+':''}${fmt(_cexPoolPnl, 2)} U <span style="font-size:14px;">(${_cexPoolRoi>=0?'+':''}${fmt(_cexPoolRoi,2)}%)</span></div>
      <div class="kpi-sub">母池权益 <b>${fmt(_cexPoolEq, 2)} U</b>（现金池 ${fmt(_cexCash, 2)} U · 本任 <span class="${_cexTermPnl>=0?'up':'down'}">${_cexTermPnl>=0?'+':''}${fmt(_cexTermPnl,2)}</span>）</div>
    </div>
    <div class="card">
      <div class="kpi-label">⚡ DEX + 共振 + 金库（${_hlN} 席）</div>
      <div class="kpi-val ${_hlTermPnl>=0?'up':'down'}">${_hlTermPnl>=0?'+':''}${fmt(_hlTermPnl, 2)} U <span style="font-size:14px;">(${_hlTermRoi>=0?'+':''}${fmt(_hlTermRoi,2)}%)</span></div>
      <div class="kpi-sub">DEX <span class="${_dexPnl>=0?'up':'down'}">${_dexPnl>=0?'+':''}${fmt(_dexPnl,1)}</span> · 共振 <span class="${_resPnl>=0?'up':'down'}">${_resPnl>=0?'+':''}${fmt(_resPnl,1)}</span> · 金库 <span class="${_vltPnl>=0?'up':'down'}">${_vltPnl>=0?'+':''}${fmt(_vltPnl,1)}</span>${_hlCash>0?' · 池现金 '+fmt(_hlCash,1)+' U':''}</div>
    </div>
  `;

  // 🍩 全盘持仓结构饼图（按币种 / 多空比 / 按板块）
  window._posPieMode = window._posPieMode || 'coin';
  window._posPieBooks = _pBooks;
  window.setPosPieMode = function(m) {
    window._posPieMode = m || 'coin';
    document.querySelectorAll('.pie-tab').forEach(btn => {
      const on = btn.dataset.mode === window._posPieMode;
      btn.style.borderColor = on ? '#60a5fa' : '';
      btn.style.color = on ? '#93c5fd' : '';
    });
    if (typeof window.renderPosPie === 'function') window.renderPosPie();
  };
  window.renderPosPie = function() {
    const bodyEl = document.getElementById('posPieBody');
    const footEl = document.getElementById('posPieFoot');
    if (!bodyEl) return;
    const books = window._posPieBooks || [];
    const mode = window._posPieMode || 'coin';
    let totEq = 0, totNtl = 0, totMargin = 0, longNtl = 0, shortNtl = 0;
    const byCoin = {}, byGrp = {};
    const normCoin = raw => {
      let s = String(raw || 'OTHER').trim();
      s = s.replace(/^xyz:/i, '').replace(/-USDT-SWAP$/i, '').replace(/-USD$/i, '').replace(/USDT$/i, '');
      return s || String(raw || 'OTHER');
    };
    for (const b of books) {
      const code = String(b.leader_code || '');
      const src = String(b.source || '');
      totEq += Number(b.last_equity ?? b.initial_capital ?? 1000);
      const grp = (code.startsWith('HL_VAULT_') || src === 'hyperliquid_vault') ? 'HL 金库'
        : ((code === 'HL_RESONANCE' || src === 'hyperliquid_resonance') ? 'HL 共振'
        : ((code.startsWith('HL_') || src === 'hyperliquid') ? 'DEX 单人' : 'CEX 单人'));
      for (const p of Object.values(b.open_positions || {})) {
        const coin = normCoin(p.hl_coin || p.symbol || p.inst_id);
        const side = String(p.side || '').toLowerCase();
        const m = Number(p.margin || 0);
        const lev = Number(p.lever || 1);
        const ntl = Math.abs(Number(p.notional || (m * lev)));
        if (ntl <= 0) continue;
        totNtl += ntl; totMargin += m;
        if (side === 'long') longNtl += ntl; else shortNtl += ntl;
        const c = byCoin[coin] || (byCoin[coin] = { val: 0, l: 0, s: 0 });
        c.val += ntl;
        if (side === 'long') c.l += ntl; else c.s += ntl;
        byGrp[grp] = (byGrp[grp] || 0) + ntl;
      }
    }
    if (totNtl <= 0) {
      bodyEl.innerHTML = '<div class="empty" style="padding:20px 0;width:100%;">当前全盘空仓（0 敞口）</div>';
      if (footEl) footEl.textContent = '总权益 ' + fmt(totEq, 0) + ' U · 保证金占用 0.0% · 100% 现金';
      return;
    }
    const palette = ['#60a5fa', '#f59e0b', '#34d399', '#a78bfa', '#f472b6', '#22d3ee', '#94a3b8'];
    let slices = [];
    if (mode === 'side') {
      if (longNtl > 0) slices.push({ label: '做多 LONG', val: longNtl, color: '#34d399', tag: '' });
      if (shortNtl > 0) slices.push({ label: '做空 SHORT', val: shortNtl, color: '#f87171', tag: '' });
    } else if (mode === 'group') {
      const gColors = { 'CEX 单人': '#60a5fa', 'HL 金库': '#a78bfa', 'DEX 单人': '#34d399', 'HL 共振': '#f59e0b' };
      slices = Object.entries(byGrp).sort((a, b) => b[1] - a[1]).map(([k, v], i) => ({
        label: k, val: v, color: gColors[k] || palette[i % palette.length], tag: ''
      }));
    } else {
      const arr = Object.entries(byCoin).sort((a, b) => b[1].val - a[1].val);
      const top = arr.slice(0, 6);
      const restVal = arr.slice(6).reduce((s, x) => s + x[1].val, 0);
      slices = top.map(([k, o], i) => {
        const tag = o.l > 0 && o.s > 0 ? '多空' : (o.l > 0 ? '多' : '空');
        return { label: k, val: o.val, color: palette[i % palette.length], tag };
      });
      if (restVal > 0) slices.push({ label: '其他(' + (arr.length - 6) + '币)', val: restVal, color: '#64748b', tag: '' });
    }

    const r = 46, cx = 64, cy = 64, circ = 2 * Math.PI * r;
    let offset = 0;
    const segs = slices.map(sl => {
      const frac = sl.val / totNtl;
      const len = frac * circ;
      const seg = `<circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${sl.color}" stroke-width="18" stroke-dasharray="${len.toFixed(2)} ${(circ - len).toFixed(2)}" stroke-dashoffset="${(-offset).toFixed(2)}" transform="rotate(-90 ${cx} ${cy})"><title>${sl.label}: $${fmt(sl.val,0)} (${fmt(frac*100,1)}%)</title></circle>`;
      offset += len;
      return seg;
    }).join('');

    const levAll = totEq > 0 ? (totNtl / totEq) : 0;
    const svg = `<svg width="128" height="128" viewBox="0 0 128 128" style="flex-shrink:0;">
      <circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="#1e293b" stroke-width="18"></circle>
      ${segs}
      <text x="${cx}" y="${cy - 4}" text-anchor="middle" fill="#e2e8f0" font-size="12" font-weight="700">$${fmt(totNtl/1000, 1)}K</text>
      <text x="${cx}" y="${cy + 12}" text-anchor="middle" fill="#94a3b8" font-size="10">${fmt(levAll, 2)}x 权益</text>
    </svg>`;

    const leg = slices.map(sl => {
      const pct = sl.val / totNtl * 100;
      const tSpan = sl.tag ? `<span style="font-size:10px;padding:0 4px;border-radius:3px;margin-left:4px;background:${sl.tag==='多'?'rgba(52,211,153,0.16)':(sl.tag==='空'?'rgba(248,113,113,0.16)':'rgba(148,163,184,0.18)')};color:${sl.tag==='多'?'#6ee7b7':(sl.tag==='空'?'#fca5a5':'#cbd5e1')};">${sl.tag}</span>` : '';
      return `<div class="pie-row">
        <span style="display:flex;align-items:center;gap:6px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
          <span class="pie-dot" style="background:${sl.color};"></span>
          <b style="color:var(--text);">${sl.label}</b>${tSpan}
        </span>
        <span style="color:var(--muted);white-space:nowrap;font-variant-numeric:tabular-nums;"><b>${fmt(pct,1)}%</b> · $${fmt(sl.val,0)}</span>
      </div>`;
    }).join('');

    bodyEl.innerHTML = svg + '<div class="pie-leg">' + leg + '</div>';
    const netPct = totEq > 0 ? ((longNtl - shortNtl) / totEq * 100) : 0;
    const mPct = totEq > 0 ? (totMargin / totEq * 100) : 0;
    if (footEl) {
      footEl.innerHTML = `多 <b class="up">${fmt(longNtl/totNtl*100,1)}%</b> · 空 <b class="down">${fmt(shortNtl/totNtl*100,1)}%</b> · 净敞口 <b class="${netPct>=0?'up':'down'}">${netPct>=0?'净多 +':'净空 '}${fmt(netPct,1)}%</b> · 保证金占用 <b>${fmt(mPct,1)}%</b>`;
    }
  };
  window.renderPosPie();

  // My Copy Trading
  const myCopyHtml = [];
  for (const c of copiedList) {
    const tp = Number(c.copyTotalPnl || 0);
    const td = Number(c.todayPnl || 0);
    const upl = Number(c.upl || 0);
    const ratio = c.profitSharingRatio ? (Number(c.profitSharingRatio)*100).toFixed(0) + '%' : '-';
    myCopyHtml.push(`<div class="copy-card">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <div class="row-flex">
          ${avatarHtml(c.portLink, c.nickName, 32)}
          <div>
            <b style="font-size:15px;">${c.nickName}</b>
            <div style="font-size:11px;color:var(--muted);">ID: ${c.uniqueCode} · 分润 ${ratio}</div>
          </div>
        </div>
        <span class="badge b-blue">跟单中</span>
      </div>
      <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin-top:12px;font-size:12px;">
        <div><div style="color:var(--muted)">累计盈亏</div><b class="${tp>=0?'up':'down'}">${tp>=0?'+':''}$${fmt(tp,2)}</b></div>
        <div><div style="color:var(--muted)">今日盈亏</div><b class="${td>=0?'up':'down'}">${td>=0?'+':''}$${fmt(td,2)}</b></div>
        <div><div style="color:var(--muted)">未实现/保证金</div><b>$${fmt(upl,2)} / $${fmt(c.margin,2)}</b></div>
      </div>
    </div>`);
  }
  for (const p of copySubpos) {
    const isLong = p.posSide === 'long';
    myCopyHtml.push(`<div class="copy-card">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <b>${p.instId}</b>
        <span class="badge ${isLong?'b-long':'b-short'}">${isLong?'跟单做多 🟢':'跟单做空 🔴'} ${fmt(p.lever,0)}x</span>
      </div>
      <div style="font-size:12px;color:#cbd5e1;margin-top:8px;">开仓均价 <code>${fmt(p.openAvgPx,4)}</code> · 仓位 <code>${fmt(p.subPos,4)}</code> · 保证金 $${fmt(p.margin,2)}</div>
    </div>`);
  }
  document.getElementById('mycopy').innerHTML = myCopyHtml.length ? myCopyHtml.join('') : '<div class="card empty">当前暂无活跃跟单</div>';

  // Markets —— 左列表 + 右 K 线（仿行情 App）
  const mkts = d.market.markets || [];
  window.__mkts = mkts;
  window.__overview = d;
  const mkList = document.getElementById('mkList');
  if (mkList) {
  if (!mkts.length) {
    mkList.innerHTML = '<div class="empty" style="padding:12px;color:var(--muted)">行情数据未就绪（okx_marketwatch 未写入）</div>';
  } else {
    mkList.innerHTML = mkts.map(m => {
      const chg = Number(m.chg24h_pct || 0);
      const cls = chg >= 0 ? 'up' : 'down';
      const fr = m.funding_pct;
      const frTxt = (fr === null || fr === undefined) ? '-' : '费率 ' + (fr >= 0 ? '+' : '') + fr + '%';
      const sym = m.instId.replace('-USDT-SWAP', '');
      return `<div class="mk-item" data-inst="${m.instId}">
        <div>
          <div class="sym">${sym}</div>
          <div class="chg ${fr !== null && Math.abs(fr) >= 0.05 ? 'warn' : 'down'}" style="color:var(--muted)">${frTxt}</div>
        </div>
        <div class="px">
          <div class="${cls}">${fmt(m.last, 4)}</div>
          <div class="chg ${cls}">${chg >= 0 ? '+' : ''}${chg}%</div>
        </div>
      </div>`;
    }).join('');
    mkList.querySelectorAll('.mk-item').forEach(el => {
      el.onclick = () => selectInst(el.dataset.inst);
    });
    if (!window.__curInst) window.__curInst = mkts[0].instId;
    selectInst(window.__curInst);
  }
  document.querySelectorAll('#tfBtns button').forEach(b => {
    b.onclick = () => {
      document.querySelectorAll('#tfBtns button').forEach(x => x.classList.remove('on'));
      b.classList.add('on');
      window.__bar = b.dataset.bar;
      loadKlines(window.__curInst, window.__bar);
    };
  });
  }

  // Paper Copy-Trading Panel —— 多账本并行（2026-11-30）
  const books = (d.paper_books && d.paper_books.length) ? d.paper_books
              : ((d.paper_state && d.paper_state.initial_capital) ? [d.paper_state] : []);
  if (books.length === 0) {
    document.getElementById('paperBadge').textContent = '未运行';
    document.getElementById('paperKpis').innerHTML = '<div class="card empty">未读取到模拟盘状态</div>';
    document.getElementById('paperPos').innerHTML = '<tr><td colspan="7" class="empty">无账本</td></tr>';
    document.getElementById('paperTrades').innerHTML = '<div class="empty">无流水</div>';
  } else {
    renderBooks(books);
  }

  // OKX 交易员轮换、替补与退役监控
  window.okxApproveAction = function(action, code, nick) {
    const label = action === 'retire' ? ('淘汰并市价结算 ' + (nick || code)) : (action === 'recall' ? ('回收 ' + (nick || code) + ' 进候选池（参与统一评分择优）') : ('上岗补位 ' + (nick || code) + ' (继承空闲席位资金)'));
    if (!confirm('确认执行 OKX 人工审批：' + label + '？')) return;
    const msg = document.getElementById('okxRescanMsg');
    if (msg) msg.textContent = '正在执行：' + label + '…';
    fetch('/api/okx_action', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action, code, nick})
    }).then(r => r.json()).then(res => {
      if (msg) msg.textContent = res.ok ? ('✅ 已完成：' + label) : ('❌ 失败：' + (res.error || res.err || 'unknown'));
      loadOkxRotation();
      if (typeof load === 'function') setTimeout(load, 1500);
    }).catch(e => {
      if (msg) msg.textContent = '❌ 请求失败：' + e;
    });
  };

  function loadOkxRotation() {
    fetch('/api/okx_rotation').then(r => r.json()).then(d => {
      const badge = document.getElementById('okxRotBadge');
      const rRows = document.getElementById('okxRotRows');
      const bRows = document.getElementById('okxBackupRows');
      const tRows = document.getElementById('okxRetiredRows');
      const msg = document.getElementById('okxRescanMsg');
      if (!badge || !rRows) return;
      const act = d.active || [];
      const bks = d.backups || [];
      const ret = d.retired || [];
      const retCnt = document.getElementById('okxRetiredCount');
      if (retCnt) {
        const resCnt = ret.filter(x => x.resurrect).length;
        retCnt.textContent = ret.length + ' 人' + (resCnt ? ' · 可回收 ' + resCnt : '');
      }
      const pool = d.pool || null;
      const chBar = document.getElementById('okxChallengerBar');
      const ch = d.challenger || null;
      if (chBar && ch) {
        if (ch.triggered && ch.incumbent && ch.challenger) {
          const inc = ch.incumbent, cg = ch.challenger;
          const escInc = String(inc.name || inc.code).replace(/'/g, '');
          chBar.style.display = 'flex';
          chBar.style.background = 'rgba(167,139,250,0.14)';
          chBar.style.borderColor = 'rgba(167,139,250,0.55)';
          chBar.innerHTML = `<span>⚔️ <b>末位挑战者换防建议（每周限1席）</b>：现役 <b>${inc.name}</b>（${ch.reason}）可考虑让位给 <b>[${cg.exchange}] ${cg.nick}</b>（<span class="badge b-long">${cg.tier}档 ${Number(cg.score||0).toFixed(1)}</span> · Calmar ${Number(cg.calmar||0).toFixed(2)} · copyPnl +${fmt(cg.copy_pnl,0)}U）</span>
            <button class="btn" style="padding:3px 9px;font-size:11px;border-color:#c084fc;color:#e9d5ff;" onclick="okxApproveAction('retire','${inc.code}','${escInc}')">淘汰末位腾席</button>`;
        } else {
          chBar.style.display = 'flex';
          chBar.style.background = '#141a26';
          chBar.style.borderColor = 'var(--border)';
          chBar.style.color = 'var(--muted)';
          const topTxt = ch.challenger ? (` · 候补头号挑战者：[${ch.challenger.exchange}] ${ch.challenger.nick} (${ch.challenger.tier}档 ${Number(ch.challenger.score||0).toFixed(1)})`) : '';
          chBar.innerHTML = `<span>⚔️ <b>末位挑战者守卫</b>：满${ch.min_age_days||14}天末位&lt;+${ch.max_term_roi_pct||2}%（或沉默${ch.silent_days||10}天）遇 S/A 挑战者提醒（每周限1席 · 人工审批）｜${ch.reason || '状态正常'}${topTxt}</span>`;
        }
      }
      const pSum = document.getElementById('okxPoolSummary');
      const tBtn = document.getElementById('okxAutoToggleBtn');
      if (pool && pSum) {
        const roiCls = (pool.total_roi_pct || 0) >= 0 ? 'up' : 'down';
        const idleChips = (pool.slots || []).filter(s => s.status === 'IDLE').map(s => `Slot#${s.slot_id}:${Number(s.capital||0).toFixed(0)}U`).join(' · ');
        pSum.innerHTML = `🏦 <b>CEX 中央母池</b>（总本金 ${Number(pool.total_fixed_capital||6000).toFixed(0)} U · 新人0.75x试岗 · 单席>25%空仓收割）｜ 总权益 <b class="${roiCls}">${Number(pool.total_equity||0).toFixed(2)} U (${(pool.total_roi_pct>=0?'+':'')}${Number(pool.total_roi_pct||0).toFixed(2)}%)</b> ｜ 在跑 ${pool.active_slots||0}/${pool.slot_count||6} 席 · 中央现金池 <b>${Number(pool.pool_cash ?? pool.idle_cash ?? 0).toFixed(2)} U</b>`;
      }
      if (pool && tBtn) {
        const on = !!pool.auto_rotate;
        tBtn.dataset.enabled = on ? '1' : '0';
        tBtn.textContent = on ? '🤖 自动轮换: ON' : '⏸️ 自动轮换: OFF';
        tBtn.style.borderColor = on ? '#34d399' : '#64748b';
        tBtn.style.color = on ? '#6ee7b7' : '#94a3b8';
      }
      const warns = act.filter(x => x.status !== 'ok').length;
      const maxA = d.max_active || 6; badge.textContent = '在跑 ' + act.length + '/' + maxA + ' · 预警 ' + warns + ' · 替补 ' + bks.length + ' · 退役 ' + ret.length;
      badge.className = 'badge ' + (warns > 0 ? 'b-short' : 'b-long');
      if (msg && d.scan_ts && !msg.textContent.startsWith('✅') && !msg.textContent.startsWith('正在')) {
        msg.textContent = '扫描于 ' + d.scan_ts + ' (' + (d.ladder || '') + ')';
      }

      rRows.innerHTML = act.length ? act.map(a => {
        const stBadge = a.status === 'hard' ? '<span class="badge b-short">高危淘汰</span>'
          : (a.status === 'warn' ? '<span class="badge b-yellow">预警</span>' : '<span class="badge b-long">正常</span>');
        const roiCls = (a.roi_pct || 0) >= 0 ? 'up' : 'down';
        const cp = a.copy_pnl !== null && a.copy_pnl !== undefined
          ? `<span class="${a.copy_pnl>=0?'up':'down'}">${a.copy_pnl>=0?'+':''}${Number(a.copy_pnl).toFixed(0)} U</span>` : '-';
        const alTxt = (a.alerts || []).length ? a.alerts.join(' · ') : '<span style="color:var(--muted)">无预警</span>';
        const escN = String(a.name || a.code).replace(/'/g, '');
        return `<tr>
          <td><span class="badge ${a.exchange==='Binance'?'b-yellow':(a.exchange==='Bybit'?'b-short':((a.exchange==='Bitget'||a.exchange==='Gate')?'b-long':'b-blue'))}">${a.exchange||'OKX'}</span> <b>${a.name}</b><div style="font-size:11px;color:var(--muted)">${a.code}</div></td>
          <td>${stBadge}</td>
          <td><b>${Number(a.eq||0).toFixed(2)} U</b> <span class="${roiCls}">(${(a.roi_pct>=0?'+':'')}${Number(a.roi_pct||0).toFixed(2)}%)</span></td>
          <td>${Number(a.cur_dd_pct||0).toFixed(1)}% / ${Number(a.max_dd_pct||0).toFixed(1)}%</td>
          <td>${a.n_open} 仓 / ${a.wins}W-${a.losses}L</td>
          <td><span class="badge ${(a.effective_mult||1)>1.05?'b-long':((a.effective_mult||1)<0.95?'b-short':'b-blue')}">${Number(a.effective_mult||1).toFixed(2)}x${(a.effective_mult||1)>1.05?' ↑':((a.effective_mult||1)<0.95?' ↓':'')}</span><div style="font-size:10px;color:var(--muted)">${a.perf_tier||'B'}档 · 绩效${Number(a.ec_mult||1).toFixed(2)}×风平${Number(a.rp_mult||1).toFixed(2)}</div></td>
          <td>${cp}</td>
          <td style="font-size:12px;color:${a.status==='ok'?'var(--muted)':'#fca5a5'}">${alTxt}</td>
          <td><button class="btn" style="padding:3px 8px;font-size:11px;border-color:#f87171;color:#fca5a5;" onclick="okxApproveAction('retire','${a.code}','${escN}')">淘汰结算</button></td>
        </tr>`;
      }).join('') : '<tr><td colspan="8" class="empty">暂无在跑 OKX 席位</td></tr>';

      bRows.innerHTML = bks.length ? bks.map(b => {
        const tCls = b.tier === 'S' ? 'b-long' : (b.tier === 'A' ? 'b-blue' : 'b-yellow');
        const cpCls = (b.copy_pnl || 0) >= 0 ? 'up' : 'down';
        const escN = String(b.nick || b.code).replace(/'/g, '');
        return `<tr>
          <td><span class="badge ${b.exchange==='Binance'?'b-yellow':(b.exchange==='Bybit'?'b-short':((b.exchange==='Bitget'||b.exchange==='Gate')?'b-long':'b-blue'))}">${b.exchange||'OKX'}</span> <b>${b.nick}</b>${b.recalled ? ' <span class="badge b-blue">♻️ 回收</span>' : ''}${b.viable ? ' <span class="badge b-long">推荐</span>' : ''}<div style="font-size:11px;color:var(--muted)">${b.code}</div></td>
          <td><span class="badge ${tCls}">${b.tier}档</span> ${Number(b.score||0).toFixed(1)}</td>
          <td><b>${Number(b.calmar||0).toFixed(2)}</b></td>
          <td>${Number(b.dd_pct||0).toFixed(1)}%</td>
          <td class="${cpCls}">${(b.copy_pnl>=0?'+':'')}${Number(b.copy_pnl||0).toFixed(0)} U</td>
          <td>${Number(b.pub_pct||0).toFixed(0)}%</td>
          <td>${b.cur}</td>
          <td><button class="btn" style="padding:3px 8px;font-size:11px;border-color:#34d399;color:#6ee7b7;" onclick="okxApproveAction('promote','${b.code}','${escN}')">上岗(继承)</button></td>
        </tr>`;
      }).join('') : '<tr><td colspan="8" class="empty">暂无可用替补候选</td></tr>';

      tRows.innerHTML = ret.length ? ret.map(r => {
        const eqStr = r.eq !== null && r.eq !== undefined
          ? `${Number(r.eq).toFixed(2)} U (<span class="${r.pnl>=0?'up':'down'}">${r.pnl>=0?'+':''}${Number(r.pnl).toFixed(2)} U</span>)` : '无本地账本';
        const cpStr = r.copy_pnl !== null && r.copy_pnl !== undefined
          ? `${r.tier}档 / ${(r.copy_pnl>=0?'+':'')}${Number(r.copy_pnl).toFixed(0)} U` : (r.tier || '-');
        const resBadge = r.recalled ? '<span class="badge b-blue">✅ 已在候选池</span>' : (r.resurrect ? '<span class="badge b-long">♻️ 可回收</span>' : '<span class="badge">已归档</span>');
        const escN = String(r.name || r.code).replace(/'/g, '');
        return `<tr>
          <td><b>${r.name}</b><div style="font-size:11px;color:var(--muted)">${r.code}</div></td>
          <td>${eqStr}</td>
          <td>${r.max_dd_pct !== null && r.max_dd_pct !== undefined ? Number(r.max_dd_pct).toFixed(1) + '%' : '-'}</td>
          <td>${r.wins}W / ${r.losses}L</td>
          <td>${cpStr}</td>
          <td>${resBadge}</td>
          <td>${r.recalled ? '<span class="badge b-blue">已在候选池</span>' : `<button class="btn" style="padding:3px 8px;font-size:11px;border-color:#60a5fa;color:#93c5fd;" onclick="okxApproveAction('recall','${r.code}','${escN}')">回收进候选池</button>`}</td>
        </tr>`;
      }).join('') : '<tr><td colspan="7" class="empty">暂无 OKX 退役记录</td></tr>';
    }).catch(() => {});
  }
  if (!window.__okxRotInit) {
    window.__okxRotInit = true;
    loadOkxRotation();
    setInterval(loadOkxRotation, 60000);
    const _okxScanBtn = document.getElementById('okxRescanBtn');
  if (_okxScanBtn) {
    _okxScanBtn.addEventListener('click', () => {
      const msg = document.getElementById('okxRescanMsg');
      _okxScanBtn.disabled = true;
      if (msg) msg.textContent = '正在后台扫描 OKX 榜单…';
      fetch('/api/okx_rescan', { method: 'POST' })
        .then(r => r.json())
        .then(res => {
          if (msg) msg.textContent = res.message || '已触发扫描，约 20 秒后刷新';
          setTimeout(() => { loadOkxRotation(); _okxScanBtn.disabled = false; }, 25000);
        })
        .catch(() => { _okxScanBtn.disabled = false; });
    });
  }

  const _okxToggleBtn = document.getElementById('okxAutoToggleBtn');
  if (_okxToggleBtn) {
    _okxToggleBtn.addEventListener('click', () => {
      const nextOn = _okxToggleBtn.dataset.enabled !== '1';
      fetch('/api/okx_pool_toggle', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({enabled: nextOn})
      }).then(r => r.json()).then(() => loadOkxRotation());
    });
  }
  const _okxRunBtn = document.getElementById('okxRunRotateBtn');
  if (_okxRunBtn) {
    _okxRunBtn.addEventListener('click', () => {
      if (!confirm('确认立即执行一次 OKX 自动轮换（淘汰达标预警席位 + 空闲资金自动补位）？')) return;
      const msg = document.getElementById('okxRescanMsg');
      _okxRunBtn.disabled = true;
      if (msg) msg.textContent = '⚡ 正在执行自动轮换…';
      fetch('/api/okx_pool_rotate', { method: 'POST' })
        .then(r => r.json())
        .then(res => {
          if (msg) msg.textContent = res.ok ? ('✅ 轮换完成：' + (res.summary || '')) : ('❌ 失败：' + (res.error || ''));
          loadOkxRotation();
          if (typeof load === 'function') setTimeout(load, 1500);
          _okxRunBtn.disabled = false;
        }).catch(() => { _okxRunBtn.disabled = false; });
    });
  }
  }

  // 我的 Hyperliquid 实盘金库持仓
  function loadHlMyVaults(force = false) {
    const btn = document.getElementById('hlMyVaultRefreshBtn');
    const msg = document.getElementById('hlMyVaultMsg');
    if (force && btn) { btn.disabled = true; btn.textContent = '⏳ 刷新中…'; }
    fetch('/api/hl_my_vaults' + (force ? '?force=1' : '')).then(r => r.json()).then(d => {
      const tb = document.getElementById('hlMyVaultRows');
      const badge = document.getElementById('hlMyVaultBadge');
      const userEl = document.getElementById('hlMyVaultUser');
      const eqEl = document.getElementById('hlMyVaultTotalEq');
      const pnlEl = document.getElementById('hlMyVaultTotalPnl');
      const allPnlEl = document.getElementById('hlMyVaultTotalAllPnl');
      if (!tb || !badge) return;
      if (!d || !d.ok) {
        badge.className = 'badge b-short';
        badge.textContent = '查询失败';
        tb.innerHTML = '<tr><td colspan="8" class="empty">实盘金库查询失败: ' + ((d && d.error) || '未知错误') + '</td></tr>';
        return;
      }
      const vaults = d.vaults || [];
      const u = String(d.user || '');
      if (userEl && u.length > 10) {
        userEl.textContent = u.slice(0, 6) + '...' + u.slice(-4);
        userEl.title = u;
      }
      const totalEq = Number(d.total_equity || 0);
      const totalPnl = Number(d.total_pnl || 0);
      const totalAllPnl = Number(d.total_all_time_pnl || 0);
      const baseEq = totalEq - totalPnl;
      const totalPnlPct = baseEq > 0 ? (totalPnl / baseEq * 100) : 0;
      if (eqEl) eqEl.textContent = totalEq.toFixed(4) + ' USDC';
      if (pnlEl) {
        pnlEl.textContent = (totalPnl >= 0 ? '+' : '') + totalPnl.toFixed(4) + ' (' + (totalPnlPct >= 0 ? '+' : '') + totalPnlPct.toFixed(2) + '%)';
        pnlEl.style.color = totalPnl >= 0 ? 'var(--green)' : 'var(--red)';
      }
      if (allPnlEl) {
        allPnlEl.textContent = (totalAllPnl >= 0 ? '+' : '') + totalAllPnl.toFixed(4) + ' USDC';
        allPnlEl.style.color = totalAllPnl >= 0 ? 'var(--green)' : 'var(--red)';
      }
      badge.className = 'badge b-long';
      badge.textContent = vaults.length + ' 个实盘金库 · ' + totalEq.toFixed(2) + ' USDC';
      if (msg && d.updated_ts) {
        const dt = new Date(d.updated_ts + 8 * 3600 * 1000);
        const pad = n => String(n).padStart(2, '0');
        msg.textContent = '更新于 ' + pad(dt.getUTCHours()) + ':' + pad(dt.getUTCMinutes()) + ':' + pad(dt.getUTCSeconds()) + ' UTC+8';
      }
      if (!vaults.length) {
        tb.innerHTML = '<tr><td colspan="8" class="empty">当前主地址暂无实盘金库存款</td></tr>';
        return;
      }
      const nowMs = Date.now();
      const fmtCST = ms => {
        if (!ms) return '-';
        const dt = new Date(ms + 8 * 3600 * 1000);
        const pad = n => String(n).padStart(2, '0');
        return dt.getUTCFullYear() + '-' + pad(dt.getUTCMonth() + 1) + '-' + pad(dt.getUTCDate()) + ' ' + pad(dt.getUTCHours()) + ':' + pad(dt.getUTCMinutes());
      };
      tb.innerHTML = vaults.map(v => {
        const eq = Number(v.equity || 0);
        const share = totalEq > 0 ? (eq / totalEq * 100) : 0;
        const pnl = Number(v.pnl || 0);
        const allPnl = Number(v.allTimePnl || 0);
        const aprStr = v.apr != null ? ((Number(v.apr) * 100).toFixed(2) + '%') : '-';
        const addr = String(v.vaultAddress || '');
        const url = 'https://app.hyperliquid.xyz/vaults/' + encodeURIComponent(addr);
        const lockMs = Number(v.lockupUntil || 0);
        const leftMs = lockMs - nowMs;
        let lockBadge = '<span class="badge b-long">已解锁</span>';
        if (leftMs > 0) {
          const leftH = Math.floor(leftMs / 3600000);
          const leftM = Math.floor((leftMs % 3600000) / 60000);
          lockBadge = '<span class="badge b-yellow">锁定 ' + leftH + 'h ' + leftM + 'm</span>';
        }
        return `<tr>
          <td><a href="${url}" target="_blank" rel="noopener" style="color:#93c5fd;text-decoration:none;font-weight:600;">${v.name || addr}</a><div style="font-size:11px;color:var(--muted);font-family:monospace;">${addr ? addr.slice(0,6)+'...'+addr.slice(-4) : ''}</div></td>
          <td style="font-family:monospace;font-weight:600;">${eq.toFixed(4)}</td>
          <td style="font-family:monospace;">${share.toFixed(1)}%</td>
          <td style="font-family:monospace;color:${pnl>=0?'var(--green)':'var(--red)'};">${pnl>=0?'+':''}${pnl.toFixed(4)}</td>
          <td style="font-family:monospace;color:${allPnl>=0?'var(--green)':'var(--red)'};">${allPnl>=0?'+':''}${allPnl.toFixed(4)}</td>
          <td style="font-family:monospace;">${aprStr}</td>
          <td style="font-family:monospace;">${v.daysFollowing || 0} 天</td>
          <td>${lockBadge} <span style="font-size:11px;color:var(--muted);font-family:monospace;">${fmtCST(lockMs)}</span></td>
        </tr>`;
      }).join('');
    }).catch(() => {
      const tb = document.getElementById('hlMyVaultRows');
      if (tb) tb.innerHTML = '<tr><td colspan="8" class="empty">请求 /api/hl_my_vaults 失败</td></tr>';
    }).finally(() => {
      if (btn) { btn.disabled = false; btn.textContent = '🔄 刷新实盘金库'; }
    });
  }
  if (!window.__hlMyVaultsInit) {
    window.__hlMyVaultsInit = true;
    const _rBtn = document.getElementById('hlMyVaultRefreshBtn');
    if (_rBtn) _rBtn.addEventListener('click', () => loadHlMyVaults(true));
    loadHlMyVaults(false);
    setInterval(() => loadHlMyVaults(false), 60000);
  }

  // Hyperliquid 金库体检与一键换库
  let _hlVaultActiveAddrs = new Set();
  function loadHlVaultRotation() {
    fetch('/api/hl_vault_rotation').then(r => r.json()).then(d => {
      const tb = document.getElementById('hlVaultSeatRows');
      if (!tb || !d || !Array.isArray(d.seats)) return;
      const vpSum = document.getElementById('hlVaultPoolSummary');
      if (vpSum) {
        const fixed = Number(d.total_fixed_capital || 6000);
        const pc = Number(d.pool_cash || 0);
        const actEq = d.seats.reduce((acc, x) => acc + Number(x.equity || 0), 0);
        const totEq = actEq + pc;
        const roi = fixed > 0 ? ((totEq - fixed) / fixed * 100) : 0;
        const rCls = roi >= 0 ? 'up' : 'down';
        vpSum.innerHTML = `🏦 <b>HL 金库中央母池</b>（总本金 ${fixed.toFixed(0)} U · 换库0.75x试岗 · 单库>25%收割）｜ 总权益 <b class="${rCls}">${totEq.toFixed(2)} U (${roi>=0?'+':''}${roi.toFixed(2)}%)</b> ｜ 在跑 ${d.seats.length}/6 席 · 中央现金池 <b>${pc.toFixed(2)} U</b>`;
      }
      _hlVaultActiveAddrs = new Set((d.active_addresses || []).map(a => String(a).toLowerCase()));
      const backups = d.backups || [];
      const optHtml = backups.length
        ? backups.map(b => `<option value="${b.address}">#${b.rank} [${b.vault_tier||'-'} ${Number(b.vault_score||0).toFixed(0)}分] ${b.name} (卡玛${b.all_calmar} / 30d ${b.m_ret_pct>=0?'+':''}${b.m_ret_pct}%)</option>`).join('')
        : '<option value="">暂无可用替补</option>';
      tb.innerHTML = d.seats.map(s => {
        const badge = s.severity === 'pinned' ? '<span class="badge b-blue">⚓ 压舱石</span>'
          : s.severity === 'retire' ? '<span class="badge b-short">🔴 建议换库</span>'
          : s.severity === 'warn' ? '<span class="badge" style="background:rgba(251,191,36,0.18);color:#fde68a;">🟡 预警</span>'
          : '<span class="badge b-long">🟢 健康</span>';
        const tvl = Number(s.live_tvl || 0);
        const tvlStr = tvl >= 1e6 ? ('$' + (tvl/1e6).toFixed(2) + 'M') : ('$' + (tvl/1e3).toFixed(0) + 'K');
        const tvlChg = (s.tvl_chg_pct >= 0 ? '+' : '') + Number(s.tvl_chg_pct || 0).toFixed(1) + '%';
        const mretStr = (s.m_ret_pct === null || s.m_ret_pct === undefined) ? '-' : ((s.m_ret_pct >= 0 ? '+' : '') + Number(s.m_ret_pct).toFixed(1) + '%');
        const rkStr = s.rank_pos ? ('榜#' + s.rank_pos) : '榜外';
        const ctrl = s.pinned
          ? '<span style="font-size:11px;color:var(--muted);">固定免轮换</span>'
          : `<div style="display:flex;gap:4px;align-items:center;">
               <select id="vswap_${s.code}" style="max-width:170px;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:6px;padding:2px 4px;font-size:11px;">${optHtml}</select>
               <button class="btn" style="padding:2px 8px;font-size:11px;border-color:#60a5fa;color:#93c5fd;" onclick="window.doHlVaultSwap('${s.code}','${(s.name||'').replace(/'/g,'')}')">🔄 换库</button>
             </div>`;
        return `<tr>
          <td><b>${s.name}</b></td>
          <td>${badge}</td>
          <td class="${s.roi_pct>=0?'up':'down'}">${Number(s.equity).toFixed(2)} U (${s.roi_pct>=0?'+':''}${Number(s.roi_pct).toFixed(2)}%)</td>
          <td>${Number(s.max_dd_pct||0).toFixed(2)}%</td>
          <td>${tvlStr} <span style="font-size:11px;color:var(--muted);">(${tvlChg})</span></td>
          <td>${mretStr} / ${rkStr}</td>
          <td style="font-size:11px;color:var(--muted);">${(s.reasons||[]).join(' · ')}</td>
          <td>${ctrl}</td>
        </tr>`;
      }).join('');
    }).catch(() => {});
  }
  window.doHlVaultSwap = function(code, oldName) {
    const sel = document.getElementById('vswap_' + code);
    const msg = document.getElementById('hlVaultSwapMsg');
    if (!sel || !sel.value) { alert('暂无可选的过线替补金库'); return; }
    const newAddr = sel.value;
    const label = sel.options[sel.selectedIndex] ? sel.options[sel.selectedIndex].text : newAddr;
    if (!confirm('确认将 ' + oldName + ' 替换为：\n' + label + '\n（将继承当前模拟盘净值并重新开始记录）？')) return;
    if (msg) msg.textContent = '正在执行换库…';
    fetch('/api/hl_vault_swap', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code: code, new_address: newAddr })
    }).then(r => r.json()).then(res => {
      if (msg) msg.textContent = res.ok ? (res.message || '换库成功') : ('失败：' + (res.error || '未知错误'));
      if (res.ok) {
        loadHlVaultRotation();
        setTimeout(() => { loadHlVaultRotation(); loadHlVaults(); }, 15000);
      }
    }).catch(e => { if (msg) msg.textContent = '请求失败'; });
  }
  if (!window.__hlVaultRotInit) {
    window.__hlVaultRotInit = true;
    loadHlVaultRotation();
    setInterval(loadHlVaultRotation, 60000);
  }

  // Hyperliquid 金库稳健排行筛选
  function loadHlVaults() {
    fetch('/api/hl_vaults').then(r => r.json()).then(d => {
      const el = document.getElementById('hlVaultRows');
      const badge = document.getElementById('hlVaultBadge');
      const msg = document.getElementById('hlVaultMsg');
      if (!el || !badge) return;
      if (!d || !Array.isArray(d.vaults)) {
        el.innerHTML = '<tr><td colspan="14" class="empty">首次全量扫描中，请约 30 秒后刷新…</td></tr>';
        return;
      }
      badge.textContent = '扫描 ' + (d.total_scanned || 0) + ' 个 · 过线 ' + (d.passed_count || d.vaults.length);
      if (msg && d.updated_at) msg.textContent = '更新于 ' + d.updated_at.replace('T',' ').replace('Z',' UTC');
      if (!d.vaults.length) {
        el.innerHTML = '<tr><td colspan="14" class="empty">暂无过线金库</td></tr>';
        return;
      }
      const pf = (v, dec=1, sign=false) => {
        if (v === null || v === undefined || Number.isNaN(Number(v))) return '-';
        const n = Number(v) * 100;
        return (sign && n >= 0 ? '+' : '') + n.toFixed(dec) + '%';
      };
      el.innerHTML = d.vaults.map((v, idx) => {
        const tvl = Number(v.tvl || 0);
        const tvlStr = tvl >= 1e6 ? ('$' + (tvl/1e6).toFixed(2) + 'M') : ('$' + (tvl/1e3).toFixed(0) + 'K');
        const cagr = Number(v.cagr || 0);
        const aret = Number(v.a_ret || 0);
        const mret = Number(v.m_ret || 0);
        const upnl = Number(v.upnl_pct || 0);
        const posStr = (v.pos_count || 0) > 0
          ? (v.pos_count + ' (' + (v.pos_coins || []).slice(0,3).join(',') + ')')
          : '空仓';
        const url = 'https://app.hyperliquid.xyz/vaults/' + encodeURIComponent(v.address || '');
        return `<tr>
          <td>${idx + 1}</td>
          <td><a href="${url}" target="_blank" style="color:#93c5fd;text-decoration:none;font-weight:600;">${v.name || '-'}</a>${_hlVaultActiveAddrs.has(String(v.address||'').toLowerCase()) ? ' <span class="badge b-long" style="font-size:10px;padding:1px 5px;">在位</span>' : ''}</td>
          <td>${tvlStr}</td>
          <td>${Math.round(v.age_days || 0)}d</td>
          <td>${pf(v.apr, 1, false)}</td>
          <td class="${aret>=0?'up':'down'}">${pf(aret, 1, true)}</td>
          <td class="${cagr>=0?'up':'down'}"><b>${pf(cagr, 1, true)}</b></td>
          <td>${pf(v.a_dd, 1, false)}</td>
          <td>${v.vault_tier ? `<span class="badge ${v.vault_tier==='S'?'b-long':(v.vault_tier==='A'?'b-blue':'b-short')}" style="font-size:10px;padding:1px 5px;margin-right:3px;">${v.vault_tier}</span><b>${Number(v.vault_score||0).toFixed(1)}</b> <span style="font-size:11px;color:var(--muted);">(${Number(v.all_calmar || 0).toFixed(2)})</span>` : `<b>${Number(v.all_calmar || 0).toFixed(2)}</b>`}</td>
          <td>${Number(v.a_sharpe || 0).toFixed(2)}</td>
          <td><span class="${mret>=0?'up':'down'}">${pf(mret, 1, true)}</span> / ${pf(v.m_dd, 1, false)}</td>
          <td>${pf(v.leader_frac, 0, false)}</td>
          <td>${Number(v.lev || 0).toFixed(1)}x / <span class="${upnl>=0?'up':'down'}">${pf(upnl, 1, true)}</span></td>
          <td style="font-size:11px;color:var(--muted);">${posStr}</td>
        </tr>`;
      }).join('');
    }).catch(() => {});
  }
  let _usStockData = null;
  let _usStockTab = 'ibkr';
  function renderUsStock() {
    const d = _usStockData;
    const badge = document.getElementById('usStockBadge');
    const meta = document.getElementById('usStockMeta');
    const kpi = document.getElementById('usStockKpi');
    const th = document.getElementById('usStockHead');
    const tb = document.getElementById('usStockBody');
    if (!d || !tb || !th) return;
    const ib = d.ibkr || {};
    const rd = d.radar || {};
    const pos = ib.positions || [];
    const ords = ib.open_orders || [];
    const r13f = rd.resonance_13f || [];
    const f4 = rd.insider_buys_form4 || [];
    if (badge) {
      const ok = !!ib.connected;
      badge.className = 'badge ' + (ok ? 'b-long' : 'b-short');
      badge.textContent = ok
        ? `IBKR ${ib.account || 'Paper'} · 净值 ${Number(ib.net_liquidation||0).toLocaleString()} ${ib.base_currency||'HKD'} · 持仓 ${pos.length} / 挂单 ${ords.length}`
        : `IBKR 未连接 · 13F 共振 ${r13f.length} 只`;
    }
    if (meta) {
      meta.textContent = `SEC 扫描: ${(rd.updated_at || '-').replace('T',' ').replace('Z',' UTC')} ｜ IBKR 同步: ${(ib.updated_at || '-').replace('T',' ').replace('Z',' UTC')}`;
    }
    if (kpi) {
      const roi = Number(ib.roi_pct || 0);
      const perCcy = {};
      for (const p of pos) {
        const c = p.currency || '未知';
        perCcy[c] = (perCcy[c] || 0) + Number(p.unrealized_pnl || 0);
      }
      const upnlText = Object.entries(perCcy).map(([ccy,v]) => `${v>=0?'+':''}${v.toFixed(2)} ${ccy}`).join(' / ') || '—';
      kpi.innerHTML = `
        <span>模拟盘账号: <b>${ib.account || '-'}</b></span>
        <span>净值: <b>${Number(ib.net_liquidation||0).toLocaleString()} ${ib.base_currency||'HKD'}</b> (≈ $${Number(ib.net_liquidation_usd||0).toLocaleString()})</span>
        <span>现金: <b>${Number(ib.total_cash||0).toLocaleString()} ${ib.base_currency||'HKD'}</b></span>
        <span>持仓浮盈合计 <b>${upnlText}</b></span>
        <span>累计 ROI: <b class="${roi>=0?'up':'down'}">${roi>=0?'+':''}${roi.toFixed(2)}%</b></span>
        <span>目标篮子: <b>${(ib.target_basket||[]).length} 只 (1.0x无杠杆)</b></span>`;
    }
    if (_usStockTab === 'ibkr') {
      th.innerHTML = '<tr><th>代码</th><th>板块 / 来源</th><th>状态</th><th>数量</th><th>均价 / 参考价</th><th>市值 (USD)</th><th>浮盈 / ROI</th></tr>';
      const rows = [];
      pos.forEach(p => {
        const u = Number(p.unrealized_pnl || 0);
        const r = Number(p.roi_pct || 0);
        rows.push(`<tr>
          <td><b>${p.symbol}</b></td>
          <td><span class="badge b-blue">${p.sleeve || '13F共振'}</span></td>
          <td><span class="badge b-long">已持仓</span></td>
          <td>${p.qty}</td>
          <td>$${Number(p.avg_cost||0).toFixed(2)} / $${Number(p.mkt_price||0).toFixed(2)}</td>
          <td>$${Number(p.mkt_value||0).toLocaleString()}</td>
          <td class="${u>=0?'up':'down'}"><b>${u>=0?'+':''}$${u.toFixed(2)} (${r>=0?'+':''}${r.toFixed(2)}%)</b></td>
        </tr>`);
      });
      const bmap = {};
      (ib.target_basket || []).forEach(t => { bmap[t.symbol] = t; });
      ords.forEach(o => {
        const bt = bmap[o.symbol] || {};
        const px = Number(bt.ref_price || 0);
        const est = px * Number(o.qty || 0);
        rows.push(`<tr>
          <td><b>${o.symbol}</b></td>
          <td><span class="badge b-blue">${bt.sleeve || '13F共振'}</span>${bt.holders ? ` <span style="font-size:11px;color:var(--muted);">${bt.holders}家共持</span>` : ''}</td>
          <td><span class="badge b-yellow">${o.action} · ${o.status}</span></td>
          <td>${o.qty} 股</td>
          <td>~$${px.toFixed(2)} (${o.order_type}/${o.tif})</td>
          <td>~$${Math.round(est).toLocaleString()}</td>
          <td style="color:var(--muted);font-size:11px;">待美股开盘成交</td>
        </tr>`);
      });
      tb.innerHTML = rows.length ? rows.join('') : '<tr><td colspan="7" class="empty">暂无持仓或挂单</td></tr>';
    } else if (_usStockTab === 'r13f') {
      th.innerHTML = '<tr><th>#</th><th>公司名称</th><th>共持大佬数</th><th>新进 / 加仓</th><th>平均权重</th><th>持仓机构明细</th></tr>';
      tb.innerHTML = r13f.length ? r13f.slice(0, 15).map((r, i) => {
        const hs = (r.holders || []).map(h => {
          const tag = (h.action === 'NEW' || h.action === 'ADD') ? `<b style="color:#4ade80;">${h.action}</b>` : h.action;
          return `${(h.fund||'').split(' ')[0]}(${h.weight_pct}%/${tag})`;
        }).join(' · ');
        return `<tr>
          <td>${i+1}</td>
          <td><b>${r.issuer || '-'}</b> <span style="font-size:10px;color:var(--muted);">${r.cusip||''}</span></td>
          <td><span class="badge b-long">${r.holder_count} 家</span></td>
          <td>${r.new_or_add > 0 ? `<span class="badge b-blue">+${r.new_or_add} 新进/加仓</span>` : '-'}</td>
          <td><b>${Number(r.avg_weight_pct||0).toFixed(2)}%</b></td>
          <td style="font-size:11px;color:var(--muted);">${hs}</td>
        </tr>`;
      }).join('') : '<tr><td colspan="6" class="empty">暂无 13F 共振数据</td></tr>';
    } else if (_usStockTab === 'd13') {
      const d13 = rd.activist_13d || [];
      th.innerHTML = '<tr><th>披露日</th><th>类型</th><th>代码</th><th>被举牌公司</th><th>举牌方（持股 ≥5%）</th></tr>';
      tb.innerHTML = d13.length ? d13.map(a => `<tr>
        <td>${a.file_date || '-'}</td>
        <td>${a.is_initial ? '<span class="badge b-long">首次举牌</span>' : '<span class="badge b-blue">增减持修订</span>'}</td>
        <td><b>${a.ticker}</b></td>
        <td><a href="${a.sec_url||'#'}" target="_blank" style="color:#93c5fd;text-decoration:none;">${a.company||'-'}</a></td>
        <td style="font-size:11px;color:var(--muted);">${a.filer||'-'}</td>
      </tr>`).join('') : '<tr><td colspan="5" class="empty">近 14 天暂无 13D 举牌数据（等待下次 SEC 扫描）</td></tr>';
    } else if (_usStockTab === 'cot') {
      const cot = rd.cftc_cot || [];
      th.innerHTML = '<tr><th>合约</th><th>报告日</th><th>投机盘口径</th><th>净头寸</th><th>周变化</th><th>净头寸/OI</th><th>资管净头寸</th><th>3年COT指数</th><th>信号</th></tr>';
      tb.innerHTML = cot.length ? cot.map(c => c.error ? `<tr><td><b>${c.label}</b></td><td colspan="8" style="color:#fca5a5;">${c.error}</td></tr>` : `<tr>
        <td><b>${c.label}</b><div style="font-size:10px;color:var(--muted)">${c.market||''}</div></td>
        <td>${c.report_date}</td>
        <td style="font-size:11px;color:var(--muted);">${c.spec_role}</td>
        <td class="${c.spec_net>=0?'up':'down'}"><b>${c.spec_net>=0?'+':''}${Number(c.spec_net).toLocaleString()}</b></td>
        <td class="${c.spec_net_chg>=0?'up':'down'}">${c.spec_net_chg>=0?'+':''}${Number(c.spec_net_chg).toLocaleString()}</td>
        <td>${c.spec_net_pct_oi>=0?'+':''}${Number(c.spec_net_pct_oi).toFixed(1)}%</td>
        <td>${c.asset_mgr_net===null||c.asset_mgr_net===undefined?'-':((c.asset_mgr_net>=0?'+':'')+Number(c.asset_mgr_net).toLocaleString())}</td>
        <td><b style="color:${c.cot_index_3y>=90?'#f87171':(c.cot_index_3y<=10?'#4ade80':'inherit')}">${Number(c.cot_index_3y).toFixed(1)}</b></td>
        <td style="font-size:11px;">${c.signal}</td>
      </tr>`).join('') : '<tr><td colspan="9" class="empty">暂无 COT 数据（等待下次 SEC 扫描）</td></tr>';
    } else {
      th.innerHTML = '<tr><th>代码</th><th>公司名称</th><th>买入金额 (USD)</th><th>成交均价 / 股数</th><th>交易日期</th><th>高管 / 股东</th></tr>';
      tb.innerHTML = f4.length ? f4.map(b => `<tr>
        <td><b>${b.ticker}</b></td>
        <td><a href="${b.sec_url||'#'}" target="_blank" style="color:#93c5fd;text-decoration:none;">${b.issuer||'-'}</a></td>
        <td class="up"><b>$${Number(b.total_usd||0).toLocaleString()}</b></td>
        <td>$${Number(b.avg_price||0).toFixed(2)} × ${Number(b.shares||0).toLocaleString()}</td>
        <td>${b.tx_date || '-'}</td>
        <td style="font-size:11px;color:var(--muted);">${b.insider||'-'} (${b.title||'-'})</td>
      </tr>`).join('') : '<tr><td colspan="6" class="empty">近 2 日暂无 ≥$50K 公开市场高管买入</td></tr>';
    }
  }
  function loadUsStock() {
    fetch('/api/us_stock').then(r => r.json()).then(d => { _usStockData = d; renderUsStock(); }).catch(() => {});
  }
  if (!window.__usStockInit) {
    window.__usStockInit = true;
    document.querySelectorAll('.us-tab').forEach(btn => {
      btn.addEventListener('click', () => {
        _usStockTab = btn.dataset.tab || 'ibkr';
        document.querySelectorAll('.us-tab').forEach(b => { b.style.borderColor = ''; b.style.color = ''; });
        btn.style.borderColor = '#60a5fa'; btn.style.color = '#93c5fd';
        renderUsStock();
      });
    });
    loadUsStock();
    setInterval(loadUsStock, 120000);
  }
  if (!window.__hlVaultsInit) {
    window.__hlVaultsInit = true;
    loadHlVaults();
    setInterval(loadHlVaults, 180000);
    const _vrBtn = document.getElementById('hlVaultRescanBtn');
  if (_vrBtn) {
    _vrBtn.addEventListener('click', () => {
      const msg = document.getElementById('hlVaultMsg');
      _vrBtn.disabled = true;
      if (msg) msg.textContent = '正在后台刷新全网金库…';
      fetch('/api/hl_vaults_rescan', { method: 'POST' })
        .then(r => r.json())
        .then(res => {
          if (msg) msg.textContent = res.message || '已触发刷新，约 30 秒后自动更新';
          setTimeout(() => { loadHlVaults(); _vrBtn.disabled = false; }, 35000);
        })
        .catch(() => { _vrBtn.disabled = false; });
    });
  }
  }

  // 多渠道交易员招人雷达（Binance / Hyperdash / Bybit）
  let _scoutData = null;
  let _scoutTab = 'binance';
  function renderScoutTab(tab) {
    _scoutTab = tab;
    document.querySelectorAll('.scout-tab').forEach(b => {
      const act = b.dataset.tab === tab;
      b.style.borderColor = act ? '#fbbf24' : 'var(--border)';
      b.style.color = act ? '#fde68a' : 'var(--muted)';
    });
    const head = document.getElementById('scoutHead');
    const body = document.getElementById('scoutBody');
    const note = document.getElementById('scoutNote');
    if (!_scoutData || !head || !body) return;
    const fmtK = v => Math.abs(v) >= 1e6 ? ('$' + (v/1e6).toFixed(2) + 'M') : ('$' + (v/1e3).toFixed(1) + 'K');

    if (tab === 'binance') {
      const b = _scoutData.binance || {};
      const items = b.items || [];
      note.textContent = '口径：90天周期 · 跟单者总盈亏>0 · 最大回撤≤30% · AUM≥$20K · 存活≥30d · 按 90d Calmar 排序（全网 ' + (b.total_scanned||0) + ' 人）';
      head.innerHTML = '<tr><th>#</th><th>交易员 (直达Binance)</th><th>90d ROI</th><th>90d 回撤</th><th>Calmar</th><th>夏普</th><th>跟单者总盈亏</th><th>带单规模 AUM</th><th>存活</th><th>跟单人数</th></tr>';
      body.innerHTML = items.length ? items.map((x, i) => `<tr>
        <td>${i+1}</td>
        <td><a href="${x.url}" target="_blank" style="color:#fde68a;text-decoration:none;font-weight:600;">${x.name}</a></td>
        <td class="up"><b>+${Number(x.roi_90d).toFixed(1)}%</b></td>
        <td>${Number(x.mdd_90d).toFixed(1)}%</td>
        <td><b>${Number(x.calmar).toFixed(2)}</b></td>
        <td>${Number(x.sharpe).toFixed(2)}</td>
        <td class="up">+${fmtK(x.copier_pnl)}</td>
        <td>${fmtK(x.aum)}</td>
        <td>${x.age_days}d</td>
        <td>${x.copiers}/${x.max_copiers}</td>
      </tr>`).join('') : '<tr><td colspan="10" class="empty">暂无过线交易员</td></tr>';
    } else if (tab === 'bitget') {
      const g = _scoutData.bitget || {};
      const items = g.items || [];
      note.innerHTML = '口径：Bitget 直连公开合约榜 · 30d回撤≤35% · 30d/总ROI≥15% · 跟单盈利>0（采样 ' + (g.sampled||0) + ' 人 · 公开持仓 ' + (g.verified_open_count||0) + ' 人）· <span style="color:#67e8f9;">' + (g.note || '公开持仓已入 CEX 联合候补池') + '</span>';
      head.innerHTML = '<tr><th>#</th><th>交易员 (直达Bitget)</th><th>Calmar</th><th>30d / 总ROI</th><th>30d回撤</th><th>跟单者盈亏</th><th>AUM</th><th>胜率 / 笔数</th><th>持仓状态</th></tr>';
      body.innerHTML = items.length ? items.map((x, i) => `<tr>
        <td>${i+1}</td>
        <td><a href="${x.url}" target="_blank" style="color:#67e8f9;text-decoration:none;font-weight:600;">${x.name}</a><div style="font-size:10px;color:var(--muted)">UID ${x.id} · ${x.copiers||0}人跟单</div></td>
        <td><b>${x.calmar!=null?Number(x.calmar).toFixed(2):'-'}</b></td>
        <td class="up"><b>+${Number(x.roi_30d!=null?x.roi_30d:x.roi).toFixed(1)}%</b><div style="font-size:10px;color:var(--muted)">总+${Number(x.roi||0).toFixed(0)}%</div></td>
        <td class="${Number(x.mdd_30d||0)>20?'warn':''}">${x.mdd_30d!=null?(Number(x.mdd_30d).toFixed(1)+'%'):'-'}</td>
        <td class="up"><b>+${fmtK(x.copier_pnl)}</b></td>
        <td>${x.aum?fmtK(x.aum):'-'}</td>
        <td>${Number(x.win_rate||0).toFixed(1)}% / ${x.trades||0}</td>
        <td>${x.position_show?'<span class="badge b-long">公开('+(x.open_pos_cnt||0)+'仓)</span>':'<span class="badge">隐藏</span>'}</td>
      </tr>`).join('') : '<tr><td colspan="9" class="empty">暂无过线交易员</td></tr>';
    } else if (tab === 'hyperdash') {
      const h = _scoutData.hyperdash || {};
      const items = h.items || [];
      note.textContent = '口径：Hyperliquid 链上中户聪明钱 · 权益 $50K~$5M · 周/月/历史三正 · 月收益≥10% · 剔除超高频（全网扫描 ' + (h.total_scanned||0) + ' 地址，点击直达 Hyperdash 尽调）';
      head.innerHTML = '<tr><th>#</th><th>聪明钱地址 (直达Hyperdash)</th><th>链上权益</th><th>7d ROI</th><th>30d ROI</th><th>30d 盈利</th><th>历史 ROI</th><th>历史总盈利</th><th>30d换手</th></tr>';
      body.innerHTML = items.length ? items.map((x, i) => `<tr>
        <td>${i+1}</td>
        <td><a href="${x.url}" target="_blank" style="color:#93c5fd;text-decoration:none;font-weight:600;">${x.name}</a><div style="font-size:10px;color:var(--muted)">${x.address.slice(0,10)}..${x.address.slice(-4)}</div></td>
        <td>${fmtK(x.equity)}</td>
        <td class="up">+${Number(x.roi_7d).toFixed(1)}%</td>
        <td class="up"><b>+${Number(x.roi_30d).toFixed(1)}%</b></td>
        <td class="up">+${fmtK(x.pnl_30d)}</td>
        <td class="up">+${Number(x.roi_all).toFixed(1)}%</td>
        <td class="up">+${fmtK(x.pnl_all)}</td>
        <td>${Number(x.turnover_30d).toFixed(1)}x</td>
      </tr>`).join('') : '<tr><td colspan="9" class="empty">暂无过线地址</td></tr>';
    } else if (tab === 'gate') {
      const gt = _scoutData.gate || {};
      const items = gt.items || [];
      const tsTxt = gt.updated_at ? (' · 同步于 ' + String(gt.updated_at).replace('T',' ').replace('Z',' UTC')) : '';
      const scanTxt = gt.total_scanned ? (' · 扫描 ' + gt.total_scanned + ' 人 / 严选过线 ' + (gt.passed_count != null ? gt.passed_count : items.length) + ' 人') : '';
      note.innerHTML = (gt.note ? '<span style="color:var(--muted);">ℹ️ ' + gt.note + '</span>' : '') + tsTxt + scanTxt + ' · <a href="https://www.gate.com/copytrading" target="_blank" style="color:#6ee7b7;">打开 Gate 带单广场 ↗</a>';
      head.innerHTML = '<tr><th>#</th><th>交易员</th><th>Calmar</th><th>30d ROI</th><th>最大回撤</th><th>胜率</th><th>跟单者盈亏</th><th>AUM</th><th>天数 / 人数</th><th>持仓状态</th></tr>';
      body.innerHTML = items.length ? items.map((x, i) => `<tr>
        <td>${i+1}</td>
        <td><a href="${x.url||'https://www.gate.com/copytrading'}" target="_blank" style="color:#6ee7b7;"><b>${x.name}</b></a><div style="font-size:10px;color:var(--muted)">UID ${x.uid || '-'}</div></td>
        <td><b>${Number(x.calmar || (x.roi_30d / Math.max(Number(x.mdd||0), 5))).toFixed(2)}</b></td>
        <td class="up">+${Number(x.roi_30d||0).toFixed(1)}%</td>
        <td class="${Number(x.mdd||0)>20?'warn':''}">${Number(x.mdd||0).toFixed(2)}%</td>
        <td>${Number(x.win_rate||0).toFixed(1)}%</td>
        <td class="${Number(x.follower_pnl||0)>=0?'up':'down'}">${Number(x.follower_pnl||0)>=0?'+':''}${fmtK(x.follower_pnl||0)}</td>
        <td>${fmtK(x.aum||0)}</td>
        <td>${Number(x.days||0)}天 / ${Number(x.cop||0)}人</td>
        <td>${x.position_show?'<span class="badge b-long">公开('+(x.open_pos_cnt||0)+'仓)</span>':'<span class="badge">隐藏/空</span>'}</td>
      </tr>`).join('') : '<tr><td colspan="10" class="empty">暂无 Gate 过线数据</td></tr>';
    } else if (tab === 'drift') {
      const v = _scoutData.drift_vaults || {};
      const items = v.items || [];
      note.innerHTML = (v.note || '') + (v.updated_at ? ' · ' + String(v.updated_at).replace('T',' ').replace('Z',' UTC') : '') + (v.stale ? ' · <span style="color:#fca5a5;">⚠️ 本轮拉取失败，显示上次快照</span>' : '');
      head.innerHTML = '<tr><th>#</th><th>金库名称 (直达Drift)</th><th>档位 / 评分</th><th>当前净入金</th><th>已兑现累计盈利</th><th>业绩分成 / 管理费</th><th>管理人净入金占比</th><th>运行天数</th></tr>';
      body.innerHTML = items.length ? items.map((x, i) => `<tr>
        <td>${i+1}</td>
        <td><a href="${x.url}" target="_blank" style="color:#93c5fd;"><b>${x.name}</b></a><div style="font-size:10px;color:var(--muted)">${x.address}</div></td>
        <td><span class="badge ${x.tier==='S'?'b-long':(x.tier==='A'?'b-blue':'b-yellow')}">${x.tier}档</span> ${Number(x.score||0).toFixed(1)}</td>
        <td>${fmtK(x.net_deposits||0)}</td>
        <td class="up">+${fmtK(x.implied_realized_profit||0)}</td>
        <td>${Number(x.profit_share_pct||0).toFixed(0)}% / ${Number(x.management_fee_pct||0).toFixed(1)}%</td>
        <td class="${Number(x.manager_skin_pct||0)<0?'warn':''}">${Number(x.manager_skin_pct||0).toFixed(1)}%${Number(x.manager_skin_pct||0)<0?' <span style="font-size:10px;color:var(--muted)">(已提走分成)</span>':''}</td>
        <td>${x.age_days ?? '-'} 天</td>
      </tr>`).join('') : '<tr><td colspan="8" class="empty">暂无 Drift 金库数据</td></tr>';
    } else if (tab === 'polymarket') {
      const pm = _scoutData.polymarket || {};
      const items = pm.items || [];
      const hot = (pm.hot_markets || []).slice(0, 8);
      const hotTxt = hot.length ? '<div style="margin-top:6px;display:flex;flex-wrap:wrap;gap:6px;">' + hot.map(m => `<a href="${m.url}" target="_blank" style="text-decoration:none;"><span class="badge b-blue">${m.prob0_pct!==null?m.prob0_pct+'% ':''}${m.outcome0} · ${String(m.question).slice(0,46)} · 24h ${fmtK(m.volume24h||0)}</span></a>`).join('') + '</div>' : '';
      note.innerHTML = (pm.note || '') + (pm.updated_at ? ' · ' + String(pm.updated_at).replace('T',' ').replace('Z',' UTC') : '') + (pm.stale ? ' · <span style="color:#fca5a5;">⚠️ 本轮拉取失败，显示上次快照</span>' : '') + '<div style="margin-top:6px;"><b>🔥 24h 热门宏观/事件盘口（市场共识概率）</b></div>' + hotTxt;
      head.innerHTML = '<tr><th>#</th><th>钱包 (直达Polymarket)</th><th>评分</th><th>月度盈利</th><th>月度效率</th><th>历史盈利</th><th>月成交额</th><th>当前持仓</th><th>最大单笔持仓</th></tr>';
      body.innerHTML = items.length ? items.map((x, i) => {
        const tp = x.top_position || null;
        return `<tr>
        <td>${i+1}</td>
        <td><a href="${x.url}" target="_blank" style="color:#93c5fd;"><b>${x.name}</b></a><div style="font-size:10px;color:var(--muted)">${x.address.slice(0,10)}..${x.address.slice(-4)}</div></td>
        <td><b>${Number(x.score||0).toFixed(1)}</b></td>
        <td class="up">+${fmtK(x.pnl_month||0)}</td>
        <td>${Number(x.edge_month_pct||0).toFixed(1)}%</td>
        <td class="${Number(x.pnl_all||0)>=0?'up':'down'}">${x.pnl_all===null?'-':((x.pnl_all>=0?'+':'')+fmtK(x.pnl_all))}</td>
        <td>${fmtK(x.volume_month||0)}</td>
        <td>${x.open_positions!==undefined ? (x.open_positions + ' 笔 / ' + fmtK(x.open_value||0)) : '-'}</td>
        <td style="font-size:11px;color:var(--muted);">${tp ? (String(tp.title).slice(0,40) + ' · ' + tp.outcome + ' @' + Number(tp.avg_price).toFixed(2) + '→' + Number(tp.current_price).toFixed(2)) : '-'}</td>
      </tr>`; }).join('') : '<tr><td colspan="9" class="empty">暂无 Polymarket 数据</td></tr>';
    } else if (tab === 'okx') {
      const o = _scoutData.okx || {};
      const items = o.items || [];
      note.innerHTML = '口径：OKX 永续合约公开跟单榜（扫描 ' + (o.total_scanned || items.length) + ' 人 · 过线 ' + items.length + ' 人' + (o.updated_at ? ' · 同步于 ' + o.updated_at : '') + '）';
      head.innerHTML = '<tr><th>#</th><th>交易员</th><th>档位 / 评分</th><th>Calmar</th><th>最大回撤</th><th>跟单者盈亏</th><th>公开率</th><th>当前持仓</th></tr>';
      body.innerHTML = items.length ? items.map((x, i) => `<tr>
        <td>${i+1}</td>
        <td><a href="https://www.okx.com/copy-trading/account/${x.code}?tab=swap" target="_blank" style="color:#93c5fd;"><b>${x.nick || x.code}</b></a><div style="font-size:10px;color:var(--muted)">${x.code}</div></td>
        <td><span class="badge ${x.tier==='S'?'b-long':(x.tier==='A'?'b-blue':'b-yellow')}">${x.tier||'B'}档</span> ${Number(x.score||0).toFixed(1)}</td>
        <td><b>${Number(x.calmar||0).toFixed(2)}</b></td>
        <td class="${Number(x.dd||0)*100>20?'warn':''}">${(Number(x.dd||0)*100).toFixed(1)}%</td>
        <td class="${Number(x.copyPnl||0)>=0?'up':'down'}">${Number(x.copyPnl||0)>=0?'+':''}${fmtK(x.copyPnl||0)}</td>
        <td>${(Number(x.pub_rate||0)*100).toFixed(0)}%</td>
        <td>${Number(x.cur||0)} 仓</td>
      </tr>`).join('') : '<tr><td colspan="8" class="empty">暂无 OKX 公开榜数据</td></tr>';
    } else if (tab === 'hl_strict') {
      const h = _scoutData.hl_strict || {};
      const items = h.items || [];
      note.innerHTML = '口径：Hyperliquid 官方排行榜四层严选（全网扫描 ' + (h.total_scanned || 0) + ' 地址 · 过线 ' + items.length + ' 人 · 权益 ≥ $20K · 回撤 ≤ 35% · Calmar ≥ 1.5 · 活跃 ≤ 72h' + (h.updated_at ? ' · ' + String(h.updated_at).replace('T',' ').replace('Z',' UTC') : '') + '）';
      head.innerHTML = '<tr><th>#</th><th>链上地址 (直达Hyperdash)</th><th>综合评分</th><th>链上权益</th><th>30d ROI</th><th>30d 回撤</th><th>Calmar</th><th>杠杆 / 日均单</th><th>最近交易</th></tr>';
      body.innerHTML = items.length ? items.map((x, i) => `<tr>
        <td>${i+1}</td>
        <td><a href="https://hyperdash.info/trader/${x.address}" target="_blank" style="color:#93c5fd;"><b>${x.name || x.code}</b></a><div style="font-size:10px;color:var(--muted)">${x.address}</div></td>
        <td><b>${Number(x.score||0).toFixed(1)}</b></td>
        <td>${fmtK(x.live_equity||0)}</td>
        <td class="${Number(x.roi_30d||0)>=0?'up':'down'}">${Number(x.roi_30d||0)>=0?'+':''}${(Number(x.roi_30d||0)*100).toFixed(1)}%</td>
        <td class="${Number(x.dd_30d||0)*100>20?'warn':''}">${(Number(x.dd_30d||0)*100).toFixed(1)}%</td>
        <td><b>${Number(x.calmar_30d||0).toFixed(2)}</b></td>
        <td>${Number(x.eff_leverage||0).toFixed(1)}x / ${Number(x.orders_per_day||0).toFixed(1)}/d</td>
        <td>${Number(x.last_trade_h||0).toFixed(1)}h 前</td>
      </tr>`).join('') : '<tr><td colspan="9" class="empty">暂无 HL 四层严选数据</td></tr>';
    } else if (tab === 'hl_vault') {
      const v = _scoutData.hl_vault || {};
      const items = v.items || [];
      note.innerHTML = '口径：Hyperliquid 链上公开金库精选（全网扫描 ' + (v.total_scanned || 0) + ' 金库 · 过线 ' + items.length + ' 只 · 统一 v2 100分制' + (v.updated_at ? ' · ' + String(v.updated_at).replace('T',' ').replace('Z',' UTC') : '') + '）';
      head.innerHTML = '<tr><th>#</th><th>金库名称 (直达HL)</th><th>档位 / 评分</th><th>TVL</th><th>30d 收益</th><th>30d 回撤</th><th>历史 Calmar</th><th>管理人出资</th><th>运行天数</th></tr>';
      body.innerHTML = items.length ? items.map((x, i) => `<tr>
        <td>${i+1}</td>
        <td><a href="https://app.hyperliquid.xyz/vaults/${x.address}" target="_blank" style="color:#93c5fd;"><b>${x.name}</b></a><div style="font-size:10px;color:var(--muted)">${x.address}</div></td>
        <td><span class="badge ${x.vault_tier==='S'?'b-long':(x.vault_tier==='A'?'b-blue':'b-yellow')}">${x.vault_tier||'B'}档</span> ${Number(x.vault_score||0).toFixed(1)}</td>
        <td>${fmtK(x.tvl||0)}</td>
        <td class="${Number(x.m_ret||0)>=0?'up':'down'}">${Number(x.m_ret||0)>=0?'+':''}${(Number(x.m_ret||0)*100).toFixed(1)}%</td>
        <td class="${Number(x.m_dd||0)*100>15?'warn':''}">${(Number(x.m_dd||0)*100).toFixed(1)}%</td>
        <td><b>${Number(x.all_calmar||0).toFixed(2)}</b></td>
        <td>${(Number(x.leader_frac||0)*100).toFixed(1)}%</td>
        <td>${Number(x.age_days||0).toFixed(0)} 天</td>
      </tr>`).join('') : '<tr><td colspan="9" class="empty">暂无 HL 金库过线数据</td></tr>';
    } else {
      const y = _scoutData.bybit || {};
      const items = y.items || [];
      const tsTxt = y.updated_at ? (' · 同步于 ' + String(y.updated_at).replace('T',' ').replace('Z',' UTC')) : '';
      const scanTxt = y.total_scanned ? (' · 扫描 ' + y.total_scanned + ' 人 / 严选过线 ' + (y.passed_count != null ? y.passed_count : items.length) + ' 人') : '';
      const noteColor = y.ok ? 'var(--muted)' : '#fca5a5';
      note.innerHTML = (y.note ? '<span style="color:' + noteColor + ';">' + (y.ok ? 'ℹ️ ' : '⚠️ ') + y.note + '</span>' : '') + tsTxt + scanTxt + ' · <a href="https://www.bybit.com/copyTrade/" target="_blank" style="color:#93c5fd;">打开 Bybit 带单广场 ↗</a>';
      head.innerHTML = '<tr><th>#</th><th>交易员</th><th>Calmar</th><th>30d ROI</th><th>最大回撤</th><th>胜率</th><th>跟单者盈亏</th><th>AUM</th><th>天数 / 跟单人数</th></tr>';
      body.innerHTML = items.length ? items.map((x, i) => `<tr>
        <td>${i+1}</td>
        <td><a href="${x.url}" target="_blank" style="color:#93c5fd;"><b>${x.name}</b></a><div style="font-size:10px;color:var(--muted)">UID ${x.uid || '-'}</div></td>
        <td><b>${Number(x.calmar || (x.roi_30d / Math.max(Number(x.mdd||0), 5))).toFixed(2)}</b></td>
        <td class="up">+${Number(x.roi_30d||0).toFixed(1)}%</td>
        <td class="${Number(x.mdd||0)>20?'warn':''}">${Number(x.mdd||0).toFixed(2)}%</td>
        <td>${Number(x.win_rate||0).toFixed(1)}%</td>
        <td class="${Number(x.follower_pnl||0)>=0?'up':'down'}">${Number(x.follower_pnl||0)>=0?'+':''}${fmtK(x.follower_pnl||0)}</td>
        <td>${fmtK(x.aum||0)}</td>
        <td>${Number(x.days||0)}天 / ${Number(x.cop||0)}人</td>
      </tr>`).join('') : '<tr><td colspan="9" class="empty">暂无 Bybit 过线数据</td></tr>';
    }
  }
  function loadMultiScout() {
    fetch('/api/multi_scout').then(r => r.json()).then(d => {
      _scoutData = d;
      const badge = document.getElementById('scoutBadge');
      const msg = document.getElementById('scoutMsg');
      if (badge) {
        const ok = ((d.okx||{}).items||[]).length;
        const bn = ((d.binance||{}).items||[]).length;
        const bg = ((d.bitget||{}).items||[]).length;
        const by = ((d.bybit||{}).items||[]).length;
        const gt = ((d.gate||{}).items||[]).length;
        const hs = ((d.hl_strict||{}).items||[]).length;
        const hd = ((d.hyperdash||{}).items||[]).length;
        const hv = ((d.hl_vault||{}).items||[]).length;
        const dr = ((d.drift_vaults||{}).items||[]).length;
        const pmc = ((d.polymarket||{}).items||[]).length;
        badge.textContent = 'OKX ' + ok + ' · BN ' + bn + ' · BG ' + bg + ' · BY ' + by + ' · GT ' + gt + ' · HL严选 ' + hs + ' · HD ' + hd + ' · HL金库 ' + hv + ' · Drift ' + dr + ' · Poly ' + pmc;
      }
      if (msg && d.updated_at) msg.textContent = '更新于 ' + d.updated_at.replace('T',' ').replace('Z',' UTC');
      renderScoutTab(_scoutTab);
    }).catch(() => {});
  }
  if (!window.__scoutInit) {
    window.__scoutInit = true;
    document.querySelectorAll('.scout-tab').forEach(b => b.addEventListener('click', () => renderScoutTab(b.dataset.tab)));
    const _scBtn = document.getElementById('scoutRescanBtn');
  if (_scBtn) {
    _scBtn.addEventListener('click', () => {
      const msg = document.getElementById('scoutMsg');
      _scBtn.disabled = true;
      if (msg) msg.textContent = '正在扫描 Binance + Bitget + Hyperdash + Bybit…';
      fetch('/api/multi_scout_rescan', { method: 'POST' })
        .then(r => r.json())
        .then(() => setTimeout(() => { loadMultiScout(); _scBtn.disabled = false; }, 12000))
        .catch(() => { _scBtn.disabled = false; });
    });
  }
    loadMultiScout();
    setInterval(loadMultiScout, 300000);
  }

  // Hyperliquid 交易员轮换与退出监控 —— 只读本地快照 + 实时净值叠加
  window.__loadHlRotation = function loadHlRotation() {
    fetch('/api/hl_rotation').then(r => r.json()).then(h => {
      const badge = document.getElementById('hlRotBadge');
      const rowsEl = document.getElementById('hlRotRows');
      const bkEl = document.getElementById('hlBackupRows');
      const bkTitle = document.getElementById('hlBackupTitle');
      if (!h || !h.active) {
        badge.textContent = '未生成快照';
        rowsEl.innerHTML = '<tr><td colspan="9" class="empty">等待 hl_rebalance 首次运行</td></tr>';
        bkEl.innerHTML = '<tr><td colspan="8" class="empty">暂无扫描数据</td></tr>';
        return;
      }
      const stMap = {
        ok: ['b-long', '🟢 全部健康'],
        soft: ['b-yellow', h.scan_failed ? '⚠️ 扫描失败/预警' : '🟡 存在软预警'],
        hard: ['b-short', '🔴 触发硬退出']
      };
      const stInfo = stMap[h.overall] || ['b-blue', '未知'];
      badge.className = 'badge ' + stInfo[0];
      const hpSum = document.getElementById('hlPoolSummary');
      if (hpSum) {
        const fixed = Number(h.total_fixed_capital || 6000);
        const pc = Number(h.pool_cash || 0);
        const actEq = (h.active || []).reduce((acc, x) => acc + Number(x.eq || 0), 0);
        const totEq = actEq + pc;
        const roi = fixed > 0 ? ((totEq - fixed) / fixed * 100) : 0;
        const rCls = roi >= 0 ? 'up' : 'down';
        hpSum.innerHTML = `🏦 <b>HL 单人中央母池</b>（总本金 ${fixed.toFixed(0)} U · 新人0.75x试岗 · 单席>25%空仓收割）｜ 总权益 <b class="${rCls}">${totEq.toFixed(2)} U (${roi>=0?'+':''}${roi.toFixed(2)}%)</b> ｜ 在跑 ${(h.active||[]).length}/6 席 · 中央现金池 <b>${pc.toFixed(2)} U</b>`;
      }
      const retTxt = (h.retired_hl && h.retired_hl.length) ? (' · 已退役 ' + h.retired_hl.length) : '';
      const scanTag = h.scan_failed
        ? ' · 扫描失败(已禁替补/换池)'
        : (h.scan_id ? (' · ' + h.scan_id + (h.scan_stale ? '(过期)' : '')) : '');
      badge.textContent = stInfo[1] + ' · ' + (h.checked_at || '-') + retTxt + scanTag;

      // Combined HL Portfolio Exposure (Single + Resonance merged)
      const peEl = document.getElementById('hlPortExp');
      const pe = h.portfolio_exposure || {};
      if (peEl) {
        const items = pe.items || [];
        const teq = Number(pe.total_equity || 0);
        const tntl = Number(pe.total_notional || 0);
        const tsl = Number(pe.total_sl_risk || 0);
        const grossX = teq > 0 ? (tntl / teq) : 0;
        const tslPct = teq > 0 ? (tsl / teq * 100) : 0;
        if (!items.length) {
          peEl.innerHTML = '📊 <b>HL 组合总敞口 & 止损风险</b>（单人 + 共振合并，总权益 ' + teq.toFixed(0) + ' U · 上限 单币同向风险≤2.5% / 名义≤35%）：当前全部空仓';
        } else {
          const chips = items.map(it => {
            const pct = teq > 0 ? (it.notional / teq * 100) : 0;
            const rPct = teq > 0 ? (Number(it.sl_risk || 0) / teq * 100) : 0;
            const cls = (pct >= 35 || rPct >= 2.5) ? 'down' : ((pct >= 25 || rPct >= 1.8) ? 'warn' : (it.side === 'long' ? 'up' : 'down'));
            return '<span class="badge ' + (it.side === 'long' ? 'b-long' : 'b-short') + '" style="margin-right:4px;">'
              + it.coin + ' ' + it.side.toUpperCase() + '</span><b class="' + cls + '">' + Math.round(it.notional).toLocaleString()
              + ' U</b> (' + pct.toFixed(0) + '%名义 · 计划止损 <b>' + Number(it.sl_risk || 0).toFixed(1) + ' U</b>/' + rPct.toFixed(2) + '% · ' + it.books + '本)';
          }).join(' &nbsp;｜&nbsp; ');
          peEl.innerHTML = '📊 <b>HL 组合总敞口 & 止损风险</b>（' + (pe.book_count || 0) + '本合权益 ' + teq.toFixed(0)
            + ' U · 总名义 ' + Math.round(tntl).toLocaleString() + ' U / ' + grossX.toFixed(2) + 'x · 合计计划止损 <b>' + tsl.toFixed(1) + ' U</b> / ' + tslPct.toFixed(2) + '%）： ' + chips;
        }
      }

      rowsEl.innerHTML = h.active.length ? h.active.map(r => {
        const sBadge = r.halted
          ? '<span class="badge b-short">🛑 已熔断</span>'
          : (r.lifecycle_status === 'draining'
            ? '<span class="badge b-yellow">⏳ 只减仓</span>'
            : (r.status === 'hard'
              ? '<span class="badge b-short">🔴 需处理</span>'
              : (r.status === 'soft' ? '<span class="badge b-yellow">🟡 软预警</span>' : '<span class="badge b-long">🟢 正常</span>')));
        const roi = Number(r.roi_pct || 0);
        const roiCls = roi >= 0 ? 'up' : 'down';
        const ddCls = Number(r.cur_dd_pct || 0) >= 10 ? 'down' : (Number(r.cur_dd_pct || 0) >= 5 ? 'warn' : '');
        const levCls = Number(r.eff_lev || 0) > 10 ? 'warn' : '';
        const alerts = [].concat(
          (r.hard_alerts || []).map(x => '<span class="down">[硬退] ' + x + '</span>'),
          (r.soft_alerts || []).map(x => '<span class="warn">[软警] ' + x + '</span>')
        );
        const stoppedEntries = Object.entries(r.stopped_coins || {});
        if (stoppedEntries.length) {
          alerts.push('<span class="warn">🔒 止损防重入锁: ' + stoppedEntries.map(([c, s]) => c + ' ' + String(s).toUpperCase()).join(', ') + '</span>');
        }
        const shRot = Array.isArray(r.slot_history) ? r.slot_history : [];
        if (shRot.length) {
          const shTxt = shRot.map(x => String(x.name || x.code).replace('[HL] ', '') + ' ' + (Number(x.pnl || 0) >= 0 ? '+' : '') + Number(x.pnl || 0).toFixed(2) + 'U').join(' → ');
          alerts.push('<span style="color:var(--muted)">继承前任亏损: ' + shTxt + '</span>');
        }
        const detail = alerts.length ? alerts.join('<br>') : '<span style="color:var(--muted)">指标正常 · ' + (r.evaluable ? '已满考核期' : '观察期 ' + r.age_days + 'd') + '</span>';
        const leq = r.leader_eq != null ? Number(r.leader_eq).toLocaleString() + ' U' : '-';
        const rNameEsc = String(r.name || r.code).replace(/'/g, '');
        const actBtn = (r.n_open || 0) === 0
          ? `<button class="btn" style="padding:3px 8px;font-size:11px;border-color:#f87171;color:#fca5a5;" onclick="window.__openHlApprove('retire','${r.code}','${rNameEsc}','空仓退役归档，保留全部历史账本与流水')">🗑 退役</button>`
          : (r.lifecycle_status !== 'draining'
            ? `<button class="btn" style="padding:3px 8px;font-size:11px;border-color:#facc15;color:#fde047;" onclick="window.__openHlApprove('drain','${r.code}','${rNameEsc}','切换为只减仓(draining)，不再新开/加仓，持仓归零后自动退役')">⏳ 切只减仓</button>`
            : `<button class="btn" style="padding:3px 8px;font-size:11px;border-color:#f87171;color:#fca5a5;" onclick="window.__openHlApprove('force_retire','${r.code}','${rNameEsc}','按最新市价强制平掉全部剩余持仓，结清现金回流中央母池并立即退役（不可撤销）')">⚡ 强平退役</button>`);
        return '<tr>'
          + '<td><b>' + (r.name || r.code) + '</b></td>'
          + '<td>' + sBadge + '</td>'
          + '<td class="' + roiCls + '">' + Number(r.eq || 0).toFixed(2) + ' U (' + (roi >= 0 ? '+' : '') + roi.toFixed(2) + '%)</td>'
          + '<td class="' + ddCls + '">' + Number(r.cur_dd_pct || 0).toFixed(1) + '%</td>'
          + '<td>' + (r.n_open || 0) + ' / ' + (r.n_close || 0) + '</td>'
          + '<td>' + leq + '</td>'
          + '<td class="' + levCls + '">' + Number(r.eff_lev || 0).toFixed(1) + 'x</td>'
          + '<td>' + Number(r.freq_day || 0).toFixed(1) + ' /d</td>'
          + '<td style="font-size:12px;">' + detail + '</td>'
          + '<td>' + actBtn + '</td>'
          + '</tr>';
      }).join('') : '<tr><td colspan="10" class="empty">当前无运行中的 Hyperliquid 账本</td></tr>';

      const bks = h.backups || [];
      const rs = h.rescan || {};
      const rsBtn = document.getElementById('hlRescanBtn');
      const rsMsg = document.getElementById('hlRescanMsg');
      if (rsBtn) {
        if (rs.running) {
          rsBtn.disabled = true;
          rsBtn.textContent = '⏳ 扫描中…';
          if (rsMsg) rsMsg.textContent = rs.last_msg || '正在深筛 100 名候选（预计 2-3 分钟）…';
          if (!window.__hlRescanPoll) {
            window.__hlRescanPoll = setInterval(() => {
              fetch('/api/hl_rotation').then(x => x.json()).then(nx => {
                if (!nx || !nx.rescan || !nx.rescan.running) {
                  clearInterval(window.__hlRescanPoll);
                  window.__hlRescanPoll = null;
                  load();
                }
              }).catch(() => {});
            }, 6000);
          }
        } else {
          rsBtn.disabled = false;
          rsBtn.textContent = '🔄 手动扫描(100人)';
          if (rsMsg && rs.last_msg) rsMsg.textContent = rs.last_msg;
        }
        rsBtn.onclick = async () => {
          rsBtn.disabled = true;
          rsBtn.textContent = '⏳ 启动扫描…';
          if (rsMsg) rsMsg.textContent = '正在启动 100 人深度扫描…';
          try {
            const resp = await fetch('/api/hl_rescan', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
            const j = await resp.json();
            if (rsMsg) rsMsg.textContent = j.message || j.error || '';
            setTimeout(() => load(), 1200);
          } catch (err) {
            if (rsMsg) rsMsg.textContent = '启动失败: ' + err;
            rsBtn.disabled = false;
            rsBtn.textContent = '🔄 手动扫描(100人)';
          }
        };
      }
      const ucq = h.unclaimed_capital_queue || [];
      const nextCapSlot = ucq.length ? ucq[0] : null;
      const capSlotTxt = nextCapSlot
        ? (' · 下一替补将继承 ' + Number(nextCapSlot.amount || 0).toFixed(2) + ' U (自 ' + (nextCapSlot.from_name || nextCapSlot.from_code) + ')')
        : '';
      bkTitle.textContent = h.scan_failed
        ? '🎯 四层扫描替补候选池（⚠️ 上游扫描失败，已禁用今日替补推荐与周日换池）'
        : ('🎯 四层扫描替补候选池（扫描 ' + (h.scan_rows || 0) + ' 人 · 过线 ' + (h.scan_passed_total || 0) + ' 人 · 可补位 ' + bks.length + ' 人' + capSlotTxt + '）');
      bkEl.innerHTML = bks.length ? bks.map((b, idx) => {
        const bNameEsc = String(b.name || b.code).replace(/'/g, '');
        const capHint = nextCapSlot
          ? ('将继承已退役席位 ' + String(nextCapSlot.from_name || nextCapSlot.from_code).replace(/'/g, '') + ' 剩余本金 ' + Number(nextCapSlot.amount || 0).toFixed(2) + ' U（原始 ' + Number(nextCapSlot.original_slot_capital || 1000).toFixed(0) + ' U），按 v2.5-revB 运行')
          : '从最新扫描过线池启用为新席位（v2.5-revB：3x上限/单仓15%/成本闸门/8%熔断，忽略存量旧仓）';
        const scVal = Number(b.score_100 !== undefined ? b.score_100 : (b.score || 0));
        const tier = b.tier || (scVal >= 80 ? 'S' : (scVal >= 65 ? 'A' : (scVal >= 50 ? 'B' : 'C')));
        const scCls = tier === 'S' ? 'b-green' : (tier === 'A' ? 'b-blue' : 'b-amber');
        const srcBadge = b.source === 'Hyperdash' ? '<span class="badge b-blue">Hyperdash</span> ' : '<span class="badge">HL扫描</span> ';
        const nameHtml = b.hyperdash_url
          ? `<a href="${b.hyperdash_url}" target="_blank" style="color:#93c5fd;text-decoration:none;font-weight:600;">${b.name || b.code}</a>`
          : `<b>${b.name || b.code}</b>`;
        const ddTxt = (b.dd_30d !== null && b.dd_30d !== undefined) ? ((Number(b.dd_30d) * 100).toFixed(1) + '%') : '-';
        const calTxt = (b.calmar_30d !== null && b.calmar_30d !== undefined) ? Number(b.calmar_30d).toFixed(2) : '-';
        const levTxt = (b.eff_leverage !== null && b.eff_leverage !== undefined) ? (Number(b.eff_leverage).toFixed(1) + 'x') : '-';
        const addBtn = h.scan_failed
          ? '<span style="color:var(--muted);font-size:11px;">已禁用</span>'
          : `<button class="btn" style="padding:3px 8px;font-size:11px;border-color:#4ade80;color:#86efac;" onclick="window.__openHlApprove('add_backup','${b.code}','${bNameEsc}','${capHint}')">➕ 启用替补</button>`;
        return '<tr>'
          + '<td>' + srcBadge + nameHtml + '</td>'
          + '<td><span class="badge ' + scCls + '">' + tier + '档</span> ' + scVal.toFixed(1) + '</td>'
          + '<td>' + Number(b.live_equity || 0).toLocaleString() + ' U</td>'
          + '<td class="up">+' + (Number(b.roi_30d || 0) * 100).toFixed(1) + '%</td>'
          + '<td>' + ddTxt + '</td>'
          + '<td><b>' + calTxt + '</b></td>'
          + '<td>' + Number(b.orders_per_day || 0).toFixed(1) + ' /d</td>'
          + '<td>' + levTxt + '</td>'
          + '<td style="font-size:12px;">' + ((b.top_coins || []).join(', ') || '-') + '</td>'
          + '<td>' + addBtn + '</td>'
          + '</tr>';
      }).join('') : '<tr><td colspan="10" class="empty">' + (h.scan_failed ? '上游每日扫描失败，已禁用替补推荐' : '暂无新替补候选（当前过线交易员均已在跑，等待次日 08:15 扫描）') + '</td></tr>';

      // Deep-link from Feishu interactive card buttons (?hl_action=retire&code=HL_xxx)
      if (!window.__hlDeepLinkHandled) {
        window.__hlDeepLinkHandled = true;
        const qs = new URLSearchParams(window.location.search);
        const qa = qs.get('hl_action');
        const qc = qs.get('code');
        if (qa && qc) {
          const hitA = (h.active || []).find(x => x.code === qc);
          const hitB = (h.backups || []).find(x => x.code === qc);
          const nm = (hitA && hitA.name) || (hitB && hitB.name) || qc;
          const descMap = {
            retire: '飞书跳转审批：正式退役并归档（需 0 持仓，保留历史账本）',
            drain: '飞书跳转审批：切换为只减仓(draining)，不再新开/加仓',
            force_retire: '按最新市价强制平掉全部剩余持仓，结清现金回流中央母池并立即退役（不可撤销）',
            add_backup: '飞书跳转审批：从最新扫描过线池启用该替补（v2.5-revA）'
          };
          window.__openHlApprove(qa, qc, nm, descMap[qa] || '请确认是否执行该人工审批操作');
          const el = document.getElementById('hl-rot-card');
          if (el) el.scrollIntoView({behavior: 'smooth', block: 'start'});
        }
      }
    }).catch(e => {
      document.getElementById('hlRotRows').innerHTML = '<tr><td colspan="10" class="empty">读取失败: ' + e + '</td></tr>';
    });
  };
  window.__loadHlRotation();

  window.__loadMomEval = function loadMomEval() {
    fetch('/api/mom_eval').then(r => r.json()).then(d => {
      const badge = document.getElementById('momEvalBadge');
      const sumEl = document.getElementById('momEvalSummary');
      const chartEl = document.getElementById('momBenchChart');
      const rowsEl = document.getElementById('momEvalRows');
      if (!d || !d.summary) return;
      const sm = d.summary;
      const cnt = sm.counts || {};
      if (badge) {
        badge.className = 'badge ' + ((cnt.ready || 0) > 0 ? 'b-long' : 'b-blue');
        badge.textContent = '🟢 可实盘 ' + (cnt.ready || 0) + ' · 🟡 考核中 ' + (cnt.eval || 0) + ' · 🔴 未过线 ' + (cnt.fail || 0);
      }
      if (sumEl) {
        const pCls = sm.paper_pnl >= 0 ? 'up' : 'down';
        const lCls = sm.live_adj_pnl >= 0 ? 'up' : 'down';
        const aCls = sm.alpha_vs_btc_pct >= 0 ? 'up' : 'down';
        sumEl.innerHTML = `
          <div>
            ${sm.funding_pending ? `<span class="badge b-yellow">暂估 · ${sm.funding_books} 席资金费待核，共 ${sm.funding_pending} 个持仓时段</span>` : ''}
            <b>模拟总净值</b> <span class="${pCls}">${fmt(sm.paper_eq, 2)} U (${sm.paper_pnl>=0?'+':''}${fmt(sm.paper_pnl,2)} U / ${sm.paper_roi_pct>=0?'+':''}${fmt(sm.paper_roi_pct,2)}%)</span>
            &nbsp;｜&nbsp;
            <b>折实盘净值</b> <span class="${lCls}">${fmt(sm.live_adj_eq, 2)} U (${sm.live_adj_pnl>=0?'+':''}${fmt(sm.live_adj_pnl,2)} U / ${sm.live_adj_roi_pct>=0?'+':''}${fmt(sm.live_adj_roi_pct,2)}%)</span>
            <span style="color:var(--muted);font-size:11px;">（已扣分成 ${fmt(sm.profit_share_usd,2)} U + 滑点缓冲 ${fmt(sm.slip_buffer_usd,2)} U）</span>
          </div>
          <div style="font-size:12px;">
            ${sm.exposure ? `<div>跟单敞口（不含金库） · 总名义 ${fmt(sm.exposure.gross,2)} U · 净多空 ${fmt(sm.exposure.net,2)} U · CEX 最大单席占比 ${fmt(sm.exposure.largest_cex_pct,1)}%</div>` : ''}
            <b>同期对照（${sm.bench_points || 0} 点）</b>：MOM <span class="${sm.mom_chg_pct>=0?'up':'down'}">${sm.mom_chg_pct>=0?'+':''}${fmt(sm.mom_chg_pct,2)}%</span>
            · BTC <span class="${sm.btc_chg_pct>=0?'up':'down'}">${sm.btc_chg_pct>=0?'+':''}${fmt(sm.btc_chg_pct,2)}%</span>
            · 相对 BTC 超额 Alpha <b class="${aCls}">${sm.alpha_vs_btc_pct>=0?'+':''}${fmt(sm.alpha_vs_btc_pct,2)}%</b>
          </div>`;
      }
      if (chartEl) {
        const ser = d.series || [];
        if (ser.length < 2) {
          const p0 = ser[0];
          chartEl.innerHTML = '<div style="font-size:11px;color:var(--muted);padding:6px 10px;background:rgba(255,255,255,0.02);border-radius:6px;">📈 BTC 基准对照曲线已启动（每 30 分钟自动采样），当前首点：'
            + (p0 ? (p0.cst + ' · MOM=' + fmt(p0.total_eq, 2) + ' U · BTC=' + fmt(p0.btc_px, 1)) : '等待首次采样') + '，满 2 个采样点后自动绘出对比折线。</div>';
        } else {
          const W = 760, H = 120, padL = 42, padR = 14, padT = 10, padB = 20;
          const vals = [];
          ser.forEach(x => { vals.push(x.mom, x.live, x.btc); });
          let vmin = Math.min(...vals), vmax = Math.max(...vals);
          if (vmax - vmin < 0.2) { vmin -= 0.2; vmax += 0.2; }
          const sx = i => padL + (i / (ser.length - 1)) * (W - padL - padR);
          const sy = v => padT + (1 - (v - vmin) / (vmax - vmin)) * (H - padT - padB);
          const poly = key => ser.map((x, i) => sx(i).toFixed(1) + ',' + sy(x[key]).toFixed(1)).join(' ');
          const y100 = sy(100.0);
          const last = ser[ser.length - 1];
          chartEl.innerHTML = `<div style="display:flex;justify-content:space-between;align-items:center;font-size:11px;color:var(--muted);margin-bottom:4px;">
            <span>归一化收益曲线（起点 = 100.0）</span>
            <span><span style="color:#4ade80;">━━ MOM母池 (${last.mom.toFixed(2)})</span> &nbsp; <span style="color:#a78bfa;">╌╌ 折实盘 (${last.live.toFixed(2)})</span> &nbsp; <span style="color:#fb923c;">━━ BTC现货 (${last.btc.toFixed(2)})</span></span>
          </div>
          <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:125px;background:rgba(255,255,255,0.015);border-radius:6px;">
            <line x1="${padL}" y1="${y100.toFixed(1)}" x2="${W-padR}" y2="${y100.toFixed(1)}" stroke="rgba(255,255,255,0.12)" stroke-dasharray="3,3"/>
            <text x="4" y="${(padT+8).toFixed(1)}" fill="#94a3b8" font-size="9">${vmax.toFixed(1)}</text>
            <text x="4" y="${(H-padB).toFixed(1)}" fill="#94a3b8" font-size="9">${vmin.toFixed(1)}</text>
            <polyline fill="none" stroke="#fb923c" stroke-width="1.6" points="${poly('btc')}"/>
            <polyline fill="none" stroke="#a78bfa" stroke-width="1.5" stroke-dasharray="4,3" points="${poly('live')}"/>
            <polyline fill="none" stroke="#4ade80" stroke-width="2.0" points="${poly('mom')}"/>
            <text x="${padL}" y="${H-4}" fill="#94a3b8" font-size="9">${ser[0].cst}</text>
            <text x="${W-padR-55}" y="${H-4}" fill="#94a3b8" font-size="9">${last.cst}</text>
          </svg>`;
        }
      }
      if (rowsEl) {
        const seats = d.seats || [];
        rowsEl.innerHTML = seats.length ? seats.map(r => {
          const pCls = r.term_pnl >= 0 ? 'up' : 'down';
          const lCls = r.live_adj_pnl >= 0 ? 'up' : 'down';
          const ddCls = r.max_dd_pct > 8 ? 'down' : (r.max_dd_pct >= 5 ? 'warn' : '');
          const gCls = r.grad_status === 'ready' ? 'b-long' : (r.grad_status === 'fail' ? 'b-short' : 'b-yellow');
          return `<tr>
            <td><b>${r.name}</b></td>
            <td><span class="badge b-blue">${r.group}</span></td>
            <td class="${pCls}">${r.term_pnl>=0?'+':''}${fmt(r.term_pnl,2)} U (${r.term_roi_pct>=0?'+':''}${fmt(r.term_roi_pct,2)}%)</td>
            <td style="color:var(--muted);font-size:11px;">-${fmt(r.friction,2)} U <span style="opacity:0.75;">(${r.lock_note})</span></td>
            <td class="${lCls}"><b>${r.live_adj_pnl>=0?'+':''}${fmt(r.live_adj_pnl,2)} U</b> (${r.live_adj_roi_pct>=0?'+':''}${fmt(r.live_adj_roi_pct,2)}%)</td>
            <td title="完整交易胜率 ${r.win_rate_pct ?? '—'}% · 盈利因子 ${r.profit_factor ?? '—'} · 单笔期望 ${r.expectancy ?? '—'} U">${fmt(r.days,1)}天 / ${r.group==='HL金库'?'—':(r.n_closed+' 笔完整 / '+r.n_exits+' 次退出')}</td>
            <td class="${ddCls}">${fmt(r.max_dd_pct,1)}%</td>
            <td>${fmt(r.calmar,2)}</td>
            <td><span class="badge ${gCls}">${r.grad_label}</span> <span style="color:var(--muted);font-size:11px;">${r.grad_note}</span></td>
          </tr>`;
        }).join('') : '<tr><td colspan="9" class="empty">暂无活跃席位</td></tr>';
      }
    }).catch(e => {
      const el = document.getElementById('momEvalRows');
      if (el) el.innerHTML = '<tr><td colspan="9" class="empty">读取失败: ' + e + '</td></tr>';
    });
  };
  window.__loadMomEval();

  window.__openHlApprove = function(action, code, name, hint) {
    const bar = document.getElementById('hlApproveBar');
    if (!bar) return;
    const lblMap = {retire: '🗑 正式退役', drain: '⏳ 切只减仓', force_retire: '⚡ 强平并退役', add_backup: '➕ 启用替补'};
    const lbl = lblMap[action] || action;
    bar.style.display = 'block';
    bar.style.borderColor = action === 'add_backup' ? '#4ade80' : (action === 'drain' ? '#facc15' : '#f87171');
    bar.style.background = action === 'add_backup' ? '#13241b' : '#24191b';
    bar.innerHTML = `<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">
      <div><b>人工审批确认：${lbl} · ${name} (${code})</b><div style="color:var(--muted);font-size:12px;margin-top:2px;">${hint || ''}</div></div>
      <div style="display:flex;gap:8px;align-items:center;">
        <button id="hlConfirmBtn" class="btn" style="border-color:#4ade80;color:#86efac;">✅ 确认执行</button>
        <button id="hlCancelBtn" class="btn">取消</button>
      </div>
    </div><div id="hlApproveMsg" style="margin-top:6px;font-size:12px;"></div>`;
    document.getElementById('hlCancelBtn').onclick = () => {
      bar.style.display = 'none';
      if (window.location.search) history.replaceState(null, '', window.location.pathname + window.location.hash);
    };
    document.getElementById('hlConfirmBtn').onclick = async () => {
      const btn = document.getElementById('hlConfirmBtn');
      const msgEl = document.getElementById('hlApproveMsg');
      btn.disabled = true; btn.textContent = '执行中…';
      try {
        const res = await fetch('/api/hl_action', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({action, code})
        });
        const j = await res.json();
        if (res.ok && j.ok) {
          msgEl.innerHTML = '<span class="up">✅ ' + (j.message || '执行成功') + '（已同步回推飞书）</span>';
          if (window.location.search) history.replaceState(null, '', window.location.pathname + '#hl-rot-card');
          setTimeout(() => { bar.style.display = 'none'; load(); if (window.__loadHlRotation) window.__loadHlRotation(); }, 1200);
        } else {
          msgEl.innerHTML = '<span class="down">❌ ' + (j.error || '执行失败') + '</span>';
          btn.disabled = false; btn.textContent = '✅ 确认执行';
        }
      } catch (err) {
        msgEl.innerHTML = '<span class="down">❌ 请求异常: ' + err + '</span>';
        btn.disabled = false; btn.textContent = '✅ 确认执行';
      }
    };
  };
  // 带单员仓位纪律：保证金 / 自有带单本金
  function leaderLine(a) {
    const lh = a.ps._leader || {};
    const own = Number((lh.capital || {}).ownCapital || a.ps.leader_own_capital || 0);
    const mr = (lh.margin_over_own_capital !== null && lh.margin_over_own_capital !== undefined)
      ? lh.margin_over_own_capital
      : a.ps.leader_margin_ratio;
    if (!own || mr === null || mr === undefined) {
      const lc = String(a.ps.leader_code || '');
      const fixedEx = lc.startsWith('BY_') ? 'Bybit' : (lc.startsWith('BG_') ? 'Bitget' : (lc.startsWith('GT_') ? 'Gate' : ''));
      return `<div class="kpi-sub" style="color:var(--muted)">${fixedEx ? ('定额比例跟单（15%总预算/8%单笔 · ' + fixedEx + ' 不公开自有本金）') : '带单员本金 待同步'}</div>`;
    }
    const pct = Number(mr) * 100;
    const cls = pct >= 60 ? 'down' : (pct >= 30 ? 'warn' : 'up');
    const closed = Number(lh.closed || 0);
    const st = (lh.stats_all || {});
    const hr = (st.hold_h || {}).med;
    const pr = (st.pnlRatio || {}).med;
    const extra = closed > 0
      ? ` · 已记 ${closed} 平仓 · 中位持仓 ${hr!=null?fmt(hr,1)+'h':'-'} / 中位收益 ${pr!=null?fmt(pr*100,2)+'%':'-'}`
      : ` · 本地平仓样本 0（等他下次平仓）`;
    return `<div class="kpi-sub">带单员仓位 <b class="${cls}">${fmt(pct,1)}%</b> 本金 · 自有 ${fmt(own,0)} U${extra}</div>`;
  }

  // 该仓位占带单员自有本金的比例
  function mkShare(myMargin, a) {
    const lh = a.ps._leader || {};
    const own = Number((lh.capital || {}).ownCapital || 0);
    const myScale = own > 0 ? (a.eq / own) : 0;
    if (!own || myScale <= 0) return '<span style="color:var(--muted)">-</span>';
    // 反推带单员该笔保证金 = 我的保证金 / 缩放比
    const theirs = Number(myMargin || 0) / myScale;
    const pct = theirs / own * 100;
    const cls = pct >= 40 ? 'down' : (pct >= 20 ? 'warn' : '');
    return `<span class="${cls}">${fmt(pct,1)}%</span><br><span style="color:var(--muted);font-size:11px">他 ${fmt(theirs,0)} U</span>`;
  }

  window._perfFilter = window._perfFilter || 'all';
  window.setPerfFilter = function(f) {
    window._perfFilter = f || 'all';
    document.querySelectorAll('.perf-flt').forEach(btn => {
      const on = btn.dataset.flt === window._perfFilter;
      btn.style.borderColor = on ? '#60a5fa' : '';
      btn.style.color = on ? '#93c5fd' : '';
    });
    if (typeof window.renderPerfBoard === 'function') window.renderPerfBoard();
  };
  window.renderPerfBoard = function() {
    const all = window._perfBoardAll || [];
    const flt = window._perfFilter || 'all';
    const items = flt === 'all' ? all : all.filter(x => x.grp === flt);
    const badge = document.getElementById('perfBoardBadge');
    const tbody = document.getElementById('perfBoardRows');
    if (!tbody) return;
    const sCnt = all.filter(x => x.tier === 'S').length;
    const aCnt = all.filter(x => x.tier === 'A').length;
    const cCnt = all.filter(x => x.tier === 'C' || x.tier === 'HALT').length;
    const totTermPnl = all.reduce((s, x) => s + x.a.termPnl, 0);
    if (badge) {
      badge.textContent = `全员 ${all.length} 席 · S级 ${sCnt} / A级 ${aCnt} / 降权预警 ${cCnt} · 本任合计 ${totTermPnl>=0?'+':''}${fmt(totTermPnl,2)} U`;
      badge.className = 'badge ' + (totTermPnl >= 0 ? 'b-long' : 'b-short');
    }
    const tierMeta = (t, fixed) => {
      if (t === 'S') return [fixed ? '🌟 S级优秀' : '🌟 S级涨薪', 'b-long'];
      if (t === 'A') return [fixed ? '🟢 A级优秀' : '🟢 A级涨薪', 'b-long'];
      if (t === 'C') return [fixed ? '🟠 C级偏弱' : '🟠 C级降权', 'b-short'];
      if (t === 'HALT') return ['🔴 已熔断', 'b-short'];
      if (t === 'NEW') return ['🟡 新人观察', 'b-yellow'];
      return ['🔵 B级正常', 'b-blue'];
    };
    tbody.innerHTML = items.length ? items.map((x, idx) => {
      const rank = idx === 0 ? '🥇 #1' : (idx === 1 ? '🥈 #2' : (idx === 2 ? '🥉 #3' : ('#' + (idx + 1))));
      const [tLbl, tCls] = tierMeta(x.tier, x.grp === 'vault' || x.grp === 'res');
      const mCls = x.mult > 1.05 ? 'b-long' : (x.mult < 0.95 ? 'b-short' : 'b-blue');
      const mArr = x.mult > 1.05 ? ' ↑' : (x.mult < 0.95 ? ' ↓' : '');
      const roiCls = x.a.termRoi >= 0 ? 'up' : 'down';
      const rlzCls = x.realized >= 0 ? 'up' : 'down';
      const uplCls = x.a.upl >= 0 ? 'up' : 'down';
      const ddCls = x.mdd >= 8 ? 'down' : (x.mdd >= 4 ? 'warn' : '');
      const scCls = x.score >= 65 ? 'up' : (x.score < 45 ? 'down' : '');
      const cumNote = (x.a.origCap !== x.a.init)
        ? `<div style="font-size:10px;color:var(--muted)">席位累计 ${x.a.cumPnl>=0?'+':''}${fmt(x.a.cumPnl,2)}U (${x.a.roi>=0?'+':''}${fmt(x.a.roi,1)}%)</div>` : '';
      const wlStr = x.nClosed > 0
        ? `${x.wins}W-${x.losses}L (${fmt(x.wins/x.nClosed*100,0)}%)` : `${x.a.openVals.length}持仓 / 0平仓`;
      const ageStr = x.ageDays >= 1 ? `${fmt(x.ageDays,1)}天` : `${fmt(x.ageDays*24,0)}小时`;
      return `<tr>
        <td><b>${rank}</b></td>
        <td><span class="badge ${x.grpCls}">${x.grpLbl}</span> <b>${x.ps.leader_name || '-'}</b>${x.ps.halted?' <span class="badge b-short">熔断</span>':''}</td>
        <td><span class="badge ${tCls}">${tLbl}</span></td>
        <td><span class="badge ${mCls}">${x.mult.toFixed(2)}x${mArr}</span><div style="font-size:10px;color:var(--muted)">${x.reason || '-'}</div></td>
        <td><b class="${scCls}">${fmt(x.score,1)}</b>${x.tier==='NEW'?'<div style="font-size:10px;color:var(--muted)">样本积累中</div>':''}</td>
        <td><b>${fmt(x.a.eq,2)} U</b> <span class="${roiCls}">(${x.a.termRoi>=0?'+':''}${fmt(x.a.termRoi,2)}%)</span>${cumNote}</td>
        <td><span class="${rlzCls}">${x.realized>=0?'+':''}${fmt(x.realized,2)}</span> / <span class="${uplCls}">${x.a.upl>=0?'+':''}${fmt(x.a.upl,2)}</span></td>
        <td><span class="${ddCls}">${fmt(x.mdd,2)}%</span> / ${fmt(x.curDd,1)}%</td>
        <td>${wlStr}<div style="font-size:10px;color:var(--muted)">费 ${fmt(x.fees,2)}U (${fmt(x.feePct,2)}%)</div></td>
        <td style="color:var(--muted);font-size:12px;">${ageStr}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="10" class="empty">该板块暂无活跃账本</td></tr>';
  };

  function renderBooks(list) {
    const agg = list.map(ps => {
      const init = Number(ps.initial_capital || 1000);
      const origCap = Number(ps.original_slot_capital || init);
      const eq = Number(ps.last_equity ?? init);
      const openVals = Object.values(ps.open_positions || {});
      const termPnl = eq - init;
      const cumPnl = eq - origCap;
      return {
        ps, init, origCap, eq,
        termPnl, cumPnl,
        roi: origCap > 0 ? cumPnl / origCap * 100 : 0,
        termRoi: init > 0 ? termPnl / init * 100 : 0,
        openVals,
        locked: openVals.reduce((a, x) => a + Number(x.margin || 0), 0),
        upl: openVals.reduce((a, x) => a + Number(x.last_upl || 0), 0),
        notional: openVals.reduce((a, x) => a + Number(x.notional || 0), 0),
        perf: ps._perf || {},
        unmask: ps._unmask || {},
        hidden: openVals.filter(x => x.hidden).length,
        is_unmask: !!ps.is_unmask,
        unmask_label: ps.unmask_label || '',
        unmask_note: ps.unmask_note || ''
      };
    }).sort((a,b) => b.termRoi - a.termRoi);

    const totOpen = agg.reduce((a,x)=>a+x.openVals.length,0);
    const totNotional = agg.reduce((a,x)=>a+x.openVals.reduce((b,p)=>b+Number(p.notional||0),0),0);
    const totEq = agg.reduce((a,x)=>a+x.eq,0);
    document.getElementById('paperBadge').textContent =
      `${list.length} 本并行账本 · 持仓 ${totOpen} 笔 · 总名义 ${fmt(totNotional,0)} U (${fmt(totNotional/totEq,2)}x 权益)`;

    const cardHtml = a => {
      const ps = a.ps;
      const isHl = String(ps.leader_code || '').startsWith('HL_') || String(ps.source || '').startsWith('hyperliquid');
      const isRes = (ps.leader_code === 'HL_RESONANCE' || ps.source === 'hyperliquid_resonance');
      const stoppedList = Object.entries(ps.stopped_coins || {});
      let statusChip = `<span style="color:var(--muted);font-size:11px">${a.is_unmask ? (a.unmask_label || '隐藏币种 · v2 反推') : (a.hidden ? '隐藏·反推' : '公开币种')}</span>`;
      if (ps.halted) {
        statusChip = `<span class="badge b-short">🛑 已熔断</span>`;
      } else if (ps.lifecycle_status === 'draining') {
        statusChip = `<span class="badge b-yellow">⏳ 只减仓</span>`;
      } else if (stoppedList.length) {
        statusChip = `<span class="badge b-yellow">🔒 止损锁 ${stoppedList.map(([c, s]) => c + ' ' + String(s).toUpperCase()).join(',')}</span>`;
      } else if (isRes) {
        statusChip = ps.pool_healthy === false
          ? `<span class="badge b-short">⚠️ 池降级</span>`
          : `<span class="badge b-long">🟢 池健康</span>`;
      }
      const mdd = Number(ps.max_drawdown_pct || 0);
      const mddCls = mdd >= 12 ? 'down' : (mdd >= 6 ? 'warn' : '');
      const wlTxt = `${ps.wins || 0}胜/${ps.losses || 0}负`;
      let extraLine = leaderLine(a);
      if (a.unmask_note) {
        extraLine += `<div class="kpi-sub" style="color:var(--orange)">${a.unmask_note}</div>`;
      }
      if (isHl) {
        const rv = ps.rule_version ? `<span style="color:var(--muted)">[${ps.rule_version}]</span>` : '';
        const parts = [`最大回撤 <b class="${mddCls}">${fmt(mdd,2)}%</b>`, `战绩 ${wlTxt}`];
        if (rv) parts.push(rv);
        if (ps.halted && ps.halt_reason) {
          parts.push(`<span class="down">${ps.halt_reason}</span>`);
        } else if (isRes) {
          const pendN = Object.keys(ps.pending_orders || {}).length;
          const nowS = Date.now() / 1000;
          const cdCoins = Object.entries(ps.cooldowns || {}).filter(([, ts]) => Number(ts) > nowS).map(([c]) => c);
          parts.push(`挂单 ${pendN}` + (cdCoins.length ? ` · 冷却 ${cdCoins.join(',')}` : ''));
        }
        extraLine = `<div class="kpi-sub">${parts.join(' · ')}</div>`;
        if (!isRes && !String(ps.leader_code || '').startsWith('HL_VAULT_') && Number(ps.leader_own_capital || 0) > 0) {
          const hOwn = Number(ps.leader_own_capital);
          const hPct = Number(ps.leader_margin_ratio || 0) * 100;
          const hLev = Number(ps.leader_eff_lever || 0);
          const hCls = hPct >= 60 ? 'down' : (hPct >= 30 ? 'warn' : 'up');
          extraLine += `<div class="kpi-sub">带单员仓位 <b class="${hCls}">${fmt(hPct,1)}%</b> 本金 · 链上自有 ${fmt(hOwn,0)} U · ${fmt(hLev,1)}x</div>`;
        }
        const sh = Array.isArray(ps.slot_history) ? ps.slot_history : [];
        if (sh.length) {
          const histChips = sh.map(h => {
            const p = Number(h.pnl || 0);
            const nm = String(h.name || h.code || '-').replace('[HL] ', '');
            return `<span class="${p>=0?'up':'down'}">${nm} ${p>=0?'+':''}${fmt(p,2)}U</span>`;
          }).join(' → ');
          extraLine += `<div class="kpi-sub" style="font-size:11px;color:var(--muted);">席位交接亏损记录(原始 ${fmt(a.origCap,0)}U)：${histChips}</div>`;
        }
      }
      const skimPart = Number(ps.skimmed_to_pool || 0) > 0
        ? ` · 已收割回池 <span class="up">+${fmt(ps.skimmed_to_pool,2)} U</span>`
        : '';
      const legacyPart = (a.origCap !== a.init)
        ? ` · <span style="color:var(--muted)">席位史 ${a.cumPnl>=0?'+':''}${fmt(a.cumPnl,0)}U</span>`
        : '';
      return `
      <div class="card" style="${ps.halted ? 'border-color:rgba(248,113,113,0.45);' : ''}">
        <div class="kpi-label" style="display:flex;justify-content:space-between;align-items:center;gap:6px;"><span>${(() => { const nm = String(ps.leader_name || "-"); const lc = String(ps.leader_code || ""); return (!nm.startsWith("[") && !lc.startsWith("HL_") && !lc.startsWith("BN_") && !lc.startsWith("BY_") && !lc.startsWith("BG_") && !lc.startsWith("GT_")) ? ("[OKX] " + nm) : nm; })()}</span>${statusChip}</div>
        <div class="kpi-val ${a.termRoi>=0?'up':'down'}">${fmt(a.eq,2)} U</div>
        <div class="kpi-sub"><b class="${a.termPnl>=0?'up':'down'}">${a.termPnl>=0?'+':''}${fmt(a.termPnl,2)} U (${a.termRoi>=0?'+':''}${fmt(a.termRoi,2)}%)</b> · 浮盈 <span class="${a.upl>=0?'up':'down'}">${a.upl>=0?'+':''}${fmt(a.upl,2)} U</span>${skimPart}${legacyPart}</div>
        <div class="kpi-sub">名义 ${fmt(a.notional,0)} U · <b class="${a.notional/a.eq>3?'warn':''}">${fmt(a.notional/Math.max(a.eq,1),2)}x 权益</b> · 保证金 ${fmt(a.locked,0)} U</div>
        <div class="kpi-sub">入场滑点 <span class="${(a.perf.slip_u||0)<0?'up':((a.perf.slip_u||0)>0?'down':'')}">${(a.perf.slip_u||0)<0?('省 '+fmt(-a.perf.slip_u,2)):((a.perf.slip_u||0)>0?('亏 '+fmt(a.perf.slip_u,2)):'0.00')} U (${(a.perf.slip_bp||0)>0?'+':''}${fmt(a.perf.slip_bp,1)} bp/${a.perf.slip_n}笔)</span></div>
        ${extraLine}
      </div>`;
    };

    const isHlVault = a => (String(a.ps.leader_code || '').startsWith('HL_VAULT_') || a.ps.source === 'hyperliquid_vault');
    const isHlRes = a => (a.ps.leader_code === 'HL_RESONANCE' || a.ps.source === 'hyperliquid_resonance');
    const isHlSingle = a => (!isHlRes(a) && !isHlVault(a) && (String(a.ps.leader_code || '').startsWith('HL_') || a.ps.source === 'hyperliquid'));
    const isUnmask = a => !!a.is_unmask;
    const cols = [
      { title: '⚡ DEX 单人 (HL)', items: agg.filter(a => isHlSingle(a) && !isUnmask(a)) },
      { title: '🏦 CEX 单人 (OKX+BN)', items: agg.filter(a => !isHlSingle(a) && !isHlRes(a) && !isHlVault(a) && !isUnmask(a)) },
      { title: '🎯 HL 共振策略', items: agg.filter(isHlRes) },
      { title: '🏦 HL 金库模拟持仓', items: agg.filter(isHlVault) }
    ];
    document.getElementById('paperKpis').innerHTML = cols.map(col => {
      const avgRoi = col.items.length ? col.items.reduce((s, x) => s + x.roi, 0) / col.items.length : 0;
      const rCls = avgRoi >= 0 ? 'up' : 'down';
      const body = col.items.length ? col.items.map(cardHtml).join('') : '<div class="card empty">暂无账本</div>';
      return `<div class="paper-col">
        <div class="paper-col-head"><span>${col.title} (${col.items.length})</span><span class="${rCls}" style="font-size:12px;">均 ${avgRoi>=0?'+':''}${fmt(avgRoi,2)}%</span></div>
        <div class="paper-row-grid">${body}</div>
      </div>`;
    }).join('');

    // 🏆 全员绩效评比榜（横向 PK）
    const nowMs = Date.now();
    window._perfBoardAll = agg.map(a => {
      const ps = a.ps || {};
      const grp = isHlVault(a) ? 'vault' : (isHlRes(a) ? 'res' : (isHlSingle(a) ? 'dex' : 'cex'));
      const grpLbl = grp === 'cex' ? 'CEX' : (grp === 'dex' ? 'DEX' : (grp === 'res' ? '共振' : '金库'));
      const grpCls = grp === 'cex' ? 'b-blue' : (grp === 'dex' ? 'b-long' : (grp === 'res' ? 'b-yellow' : ''));
      const mdd = Number(ps.max_drawdown_pct || 0);
      const peak = Math.max(Number(ps.peak_equity || a.eq), a.eq);
      const curDd = peak > 0 ? Math.max(0, (peak - a.eq) / peak * 100) : 0;
      const wins = Number(ps.wins || 0), losses = Number(ps.losses || 0);
      const nClosed = wins + losses;
      const fees = Number(ps.total_fees || 0);
      const feePct = a.init > 0 ? (fees / a.init * 100) : 0;
      const realized = Number(ps.total_realized_pnl != null ? ps.total_realized_pnl : (a.perf.realized || 0));
      const startStr = ps.started_at || ps.created_at || '';
      const startMs = startStr ? Date.parse(startStr) : NaN;
      const ageDays = Number.isFinite(startMs) ? Math.max(0, (nowMs - startMs) / 86400000) : 0;
      const mult = Number(ps._pool_mult != null ? ps._pool_mult : (ps.perf_mult != null ? ps.perf_mult : 1.0));
      const rawTier = String(ps._perf_tier || ps.perf_tier || '').toUpperCase();
      let tier = rawTier;
      if (!tier) {
        if (ps.halted) tier = 'HALT';
        else if (a.termRoi >= 8 && curDd <= 4) tier = 'S';
        else if (a.termRoi >= 2.5 && curDd <= 3.5) tier = 'A';
        else if (a.termRoi <= -2.5 || curDd >= 5) tier = 'C';
        else if (ageDays < 1.5 && nClosed === 0 && Math.abs(a.termRoi) < 1.0) tier = 'NEW';
        else tier = 'B';
      }
      if (ps.halted) tier = 'HALT';
      const calmar = a.termRoi / Math.max(mdd, 2.0);
      const rawScore = 50 + Math.max(-35, Math.min(45, a.termRoi * 2.5))
        + Math.max(-8, Math.min(18, calmar * 1.8))
        - Math.max(0, mdd - 2.0) * 1.2
        - feePct * 5.0
        - (ps.halted ? 25 : 0);
      const score = Math.max(0, Math.min(100, rawScore));
      return {
        a, ps, grp, grpLbl, grpCls, mdd, curDd, wins, losses, nClosed,
        fees, feePct, realized, ageDays, mult, tier,
        reason: ps._perf_reason || ps.perf_reason || (grp === 'res' || grp === 'vault' ? '固定权重(1.0x)' : ''),
        score
      };
    }).sort((x, y) => (y.score - x.score) || (y.a.termRoi - x.a.termRoi));
    if (typeof window.renderPerfBoard === 'function') window.renderPerfBoard();

    const rows = [];
    agg.forEach(a => {
      const name = a.ps.leader_name || '-';
      if (!a.openVals.length) {
        const stoppedTxt = Object.entries(a.ps.stopped_coins || {}).map(([c, s]) => `${c} ${String(s).toUpperCase()}`).join(', ');
        const flatNote = a.ps.halted
          ? `🛑 已熔断空仓${a.ps.halt_reason ? '（' + a.ps.halt_reason + '）' : ''}`
          : (stoppedTxt ? `当前空仓 · 🔒 止损防重入锁：${stoppedTxt}` : '当前空仓');
        rows.push(`<tr><td colspan="7" class="empty">${name}：${flatNote}</td></tr>`);
        return;
      }
      // 聚合同币种同方向同杠杆
      const g = {};
      a.openVals.forEach(p => {
        const k = `${p.inst_id}|${p.side}|${p.lever}`;
        const o = g[k] || (g[k] = {p, n: 0, m: 0, u: 0});
        o.n++; o.m += Number(p.margin || 0); o.u += Number(p.last_upl || 0);
      });
      Object.values(g).sort((x,y)=>y.m-x.m).forEach(o => {
        const p = o.p, u = o.u, m = o.m;
        const ur = m > 0 ? u / m * 100 : 0;
        const side = (p.side || '').toUpperCase();
        const cls = side === 'LONG' ? 'b-long' : 'b-short';
        const inst = p.inst_id || '隐藏币种';
        const ep = Number(p.entry_px || 0) > 0 ? fmt(p.entry_px, 4) : '-';
        // 反推置信度（隐藏仓）
        let uTags = '';
        if (p.hidden) {
          const um = (a.unmask || {})[p.sub_id] || null;
          if (um && um.conf) {
            const c = Number(um.conf);
            const cCls = c >= 0.95 ? 'b-long' : (c >= 0.80 ? 'b-blue' : 'b-short');
            uTags = ` <span class="badge ${cCls}" title="corr ${um.corr} · gap ${um.gap} · 同号率 ${fmt((um.hit||0)*100,1)}% · ${um.points}点/${um.windowSec}s · 张数 ${fmt(um.sz,0)}">反推 ${fmt(c*100,1)}%</span>`;
            uTags += ` <span style="color:var(--muted);font-size:11px">次名 ${(um.second||'').replace('-USDT-SWAP','')||'-'} ${fmt((um.secondConf||0)*100,0)}% · gap ${fmt(um.gap,2)}</span>`;
          }
        }
        const nExp = (Number(p.notional||0)*o.n) / Math.max(a.eq, 1);
        const nCls = nExp > 3 ? 'warn' : '';
        // 滑点偏差（vs 带单员开仓价）
        let devTd = '-';
        const lp = Number(p.leader_open_px || 0), mp = Number(p.entry_px || 0);
        if (lp > 0 && mp > 0 && Math.abs(mp - lp) / lp <= 0.20) {
          let dv = (mp - lp) / lp * 10000;
          if (String(p.side).toLowerCase() === 'short') dv = -dv;
          const dCls = dv >= 0 ? 'up' : 'down';
          devTd = `<span class="${dCls}">${dv>=0?'+':''}${fmt(dv,1)} bp</span>`;
        }
        rows.push(`<tr>
          <td><b>${inst}</b> <span style="color:var(--muted);font-size:11px">${o.n>1?'×'+o.n:''}</span>${uTags}</td>
          <td><span class="badge ${cls}">${side} ${fmt(p.lever,0)}x</span></td>
          <td>${fmt(m,2)} U <span style="color:var(--muted)">/ ${fmt(p.notional*o.n,0)} U</span><br><span class="${nCls}" style="font-size:11px">${fmt(nExp,2)}x 权益</span></td>
          <td>${ep}<br><span style="font-size:11px">${devTd}</span></td>
          <td class="${u>=0?'up':'down'}"><b>${u>=0?'+':''}${fmt(u,2)} U</b> (${ur>=0?'+':''}${fmt(ur,2)}%)</td>
          <td style="color:var(--muted)">${name}</td>
          <td>${mkShare(p.margin * o.n, a)}</td>
        </tr>`);
      });
    });
    document.getElementById('paperPos').innerHTML = rows.length ? rows.join('')
      : '<tr><td colspan="7" class="empty">所有账本当前空仓</td></tr>';

    // 净值迷你曲线（三本账本叠加）
    const navEl = document.getElementById('paperNav');
    if (navEl) {
      const W = 720, H = 90, PAD = 6;
      const series = agg.filter(a => (a.perf.nav || []).length >= 2);
      let allMin = Infinity, allMax = -Infinity;
      series.forEach(a => a.perf.nav.forEach(pt => {
        allMin = Math.min(allMin, pt.eq); allMax = Math.max(allMax, pt.eq);
      }));
      if (!isFinite(allMin)) { allMin = 1000; allMax = 1001; }
      if (allMax - allMin < 2) { const mid=(allMax+allMin)/2; allMin=mid-1; allMax=mid+1; }
      const colors = ['#4a9eff','#2ecc71','#f39c12','#e74c3c','#9b59b6'];
      let svg = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:${H}px">`;
      // 初始线 1000
      const y0 = H - PAD - (1000 - allMin) / (allMax - allMin) * (H - 2*PAD);
      if (y0 > 0 && y0 < H) svg += `<line x1="${PAD}" y1="${y0}" x2="${W-PAD}" y2="${y0}" stroke="#444" stroke-dasharray="3,3"/>`;
      series.forEach((a, idx) => {
        const pts = a.perf.nav;
        const coords = pts.map((pt, i) => {
          const x = PAD + (pts.length > 1 ? i/(pts.length-1) : 0) * (W - 2*PAD);
          const y = H - PAD - (pt.eq - allMin) / (allMax - allMin) * (H - 2*PAD);
          return `${x.toFixed(1)},${y.toFixed(1)}`;
        }).join(' ');
        svg += `<polyline points="${coords}" fill="none" stroke="${colors[idx%colors.length]}" stroke-width="1.8"/>`;
      });
      svg += '</svg>';
      const legend = series.map((a,idx) =>
        `<span style="font-size:11px;margin-right:10px"><span style="display:inline-block;width:8px;height:8px;background:${colors[idx%colors.length]};border-radius:2px"></span> ${a.ps.leader_name} ${fmt(a.eq,2)}U</span>`
      ).join('');
      navEl.innerHTML = svg + `<div style="margin-top:4px">${legend}<span style="font-size:11px;color:var(--muted)">· 区间 ${fmt(allMin,1)}~${fmt(allMax,1)} U</span></div>`;
    }

    const evs = [];
    agg.forEach(a => (a.ps._trades || []).forEach(t => evs.push(Object.assign({_book_name: a.ps.leader_name || a.ps.leader_code}, t))));
    evs.sort((x,y) => String(y.closed_at||y.opened_at||'').localeCompare(String(x.closed_at||x.opened_at||'')));
    const fmtReason = r => {
      const s = String(r || '');
      if (!s) return '';
      if (s.includes('circuit_breaker')) return ' <span class="badge b-short">🛑 熔断平仓</span>';
      if (s.includes('pos_hard_sl') || s.includes('hard_sl')) return ` <span class="badge b-short">⛔ 硬止损 ${s.replace(/^(pos_)?hard_sl/, '')}</span>`;
      if (s.includes('trail_tp')) return ` <span class="badge b-long">🎯 移动止盈</span>`;
      if (s.includes('consensus_lost') || s.includes('pool_change')) return ` <span class="badge b-yellow">共振退出</span>`;
      if (s.includes('leader_reduce') || s.includes('partial')) return ` <span class="badge b-yellow">减仓</span>`;
      if (s.includes('leader_close') || s.includes('leader_flip')) return ` <span class="badge b-blue">跟随平仓</span>`;
      return ` <span style="color:var(--muted);font-size:11px">[${s}]</span>`;
    };
    document.getElementById('paperTrades').innerHTML = evs.length ? evs.slice(0, 18).map(t => {
      const ev = t.action || t.event || 'EVENT';
      const inst = t.inst_id || '隐藏币种';
      const tm = (t.closed_at || t.ts || t.opened_at || '').slice(5, 16).replace('T', ' ');
      if (ev === 'FUNDING') return `<div class="ev-item"><span class="ev-time">${tm}</span> 资金费 · ${inst} · ${fmt(-Number(t.amount),6)} U</div>`;
      const who = t.leader_name || t.leader || t._book_name || '-';
      if (ev === 'CLOSE' || ev === 'close') {
        const np = Number(t.net_pnl || t.pnl || 0);
        return `<div class="ev-item"><span class="ev-time">${tm}</span><span class="badge ${np>=0?'b-long':'b-short'}">平仓</span> <b>${who}</b> <b>${inst}</b> ${(t.side||'').toUpperCase()} · 净盈亏 <b class="${np>=0?'up':'down'}">${np>=0?'+':''}${fmt(np,2)} U</b> (${fmt(t.roi_on_margin_pct,1)}%)${fmtReason(t.reason)}</div>`;
      }
      return `<div class="ev-item"><span class="ev-time">${tm}</span><span class="badge b-blue">开仓</span> <b>${who}</b> <b>${inst}</b> ${(t.side||'').toUpperCase()} ${fmt(t.lever,0)}x · 保证金 ${fmt(t.margin,2)} U</div>`;
    }).join('') : '<div class="empty">暂无模拟盘交易流水</div>';
  }
  if (false) {
    const init = Number(ps.initial_capital || 1000);
    const eq = Number(ps.last_equity ?? init);
    const diff = eq - init;
    const roi = init > 0 ? (diff / init * 100) : 0;
    const cash = Number(ps.cash_balance || 0);
    const openVals = Object.values(ps.open_positions || {});
    const locked = openVals.reduce((a, x) => a + Number(x.margin || 0), 0);
    const totalUpl = openVals.reduce((a, x) => a + Number(x.last_upl || 0), 0);
    const rpnl = Number(ps.total_realized_pnl || 0);
    const fees = Number(ps.total_fees || 0);
    const peak = Number(ps.peak_equity || eq);
    const mdd = Number(ps.max_drawdown_pct || 0);
    document.getElementById('paperBadge').textContent = `${ps.leader_name || '-'} · ${openVals.length} 笔持仓`;
    document.getElementById('paperKpis').innerHTML = `
      <div class="card">
        <div class="kpi-label">模拟盘当前权益 (初始 ${fmt(init,0)} U)</div>
        <div class="kpi-val ${diff>=0?'up':'down'}">${fmt(eq,2)} U</div>
        <div class="kpi-sub">${diff>=0?'+':''}${fmt(diff,2)} U (${roi>=0?'+':''}${fmt(roi,2)}%)</div>
      </div>
      <div class="card">
        <div class="kpi-label">实时浮盈 / 占用保证金</div>
        <div class="kpi-val ${totalUpl>=0?'up':'down'}">${totalUpl>=0?'+':''}${fmt(totalUpl,2)} U</div>
        <div class="kpi-sub">保证金 ${fmt(locked,2)} U · 现金 ${fmt(cash,2)} U</div>
      </div>
      <div class="card">
        <div class="kpi-label">已实现盈亏 / 战绩</div>
        <div class="kpi-val ${rpnl>=0?'up':'down'}">${rpnl>=0?'+':''}${fmt(rpnl,2)} U</div>
        <div class="kpi-sub">${ps.wins||0} 盈 / ${ps.losses||0} 亏 · 手续费 ${fmt(fees,2)} U</div>
      </div>
      <div class="card">
        <div class="kpi-label">历史峰值 / 最大回撤</div>
        <div class="kpi-val">${fmt(peak,2)} U</div>
        <div class="kpi-sub">最大回撤 <span class="warn">${fmt(mdd,2)}%</span> · 轮询 ${(ps.last_poll_at||'').slice(11,19)}Z</div>
      </div>`;
    document.getElementById('paperPos').innerHTML = openVals.length ? openVals.map(p => {
      const m = Number(p.margin || 0);
      const u = Number(p.last_upl || 0);
      const ur = m > 0 ? (u / m * 100) : 0;
      const side = (p.side || '').toUpperCase();
      const cls = side === 'LONG' ? 'b-long' : 'b-short';
      const inst = p.inst_id || '隐藏币种';
      const ep = Number(p.entry_px || 0) > 0 ? fmt(p.entry_px, 4) : '-';
      return `<tr>
        <td><b>${inst}</b></td>
        <td><span class="badge ${cls}">${side} ${fmt(p.lever,0)}x</span></td>
        <td>${fmt(m,2)} U <span style="color:var(--muted)">/ ${fmt(p.notional,0)} U</span></td>
        <td>${ep}</td>
        <td class="${u>=0?'up':'down'}"><b>${u>=0?'+':''}${fmt(u,2)} U</b> (${ur>=0?'+':''}${fmt(ur,2)}%)</td>
        <td style="color:var(--muted)">${(p.opened_at||'').slice(5,16).replace('T',' ')}</td>
      </tr>`;
    }).join('') : '<tr><td colspan="6" class="empty">当前空仓，等待带单员开仓</td></tr>';
    document.getElementById('paperTrades').innerHTML = pt.length ? pt.slice(0, 12).map(t => {
      const ev = t.action || t.event || 'EVENT';
      const inst = t.inst_id || '隐藏币种';
      const tm = (t.closed_at || t.ts || t.opened_at || '').slice(5, 16).replace('T', ' ');
      if (ev === 'FUNDING') return `<div class="ev-item"><span class="ev-time">${tm}</span> 资金费 · ${inst} · ${fmt(-Number(t.amount),6)} U</div>`;
      if (ev === 'CLOSE') {
        const np = Number(t.net_pnl || 0);
        return `<div class="ev-item"><span class="ev-time">${tm}</span><span class="badge ${np>=0?'b-long':'b-short'}">平仓</span> <b>${inst}</b> ${(t.side||'').toUpperCase()} · 净盈亏 <b class="${np>=0?'up':'down'}">${np>=0?'+':''}${fmt(np,2)} U</b> (${fmt(t.roi_on_margin_pct,1)}%)</div>`;
      }
      return `<div class="ev-item"><span class="ev-time">${tm}</span><span class="badge b-blue">开仓</span> <b>${inst}</b> ${(t.side||'').toUpperCase()} ${fmt(t.lever,0)}x · 保证金 ${fmt(t.margin,2)} U</div>`;
    }).join('') : '<div class="empty">暂无模拟盘交易流水</div>';
  }

}

async function refreshAccount() {
  document.getElementById('updated').textContent = '正在刷新个人账户...';
  await fetch('/api/refresh-account', {method: 'POST'});
  await loadAll();
}

loadAll();
setInterval(loadAll, 20000);
</script>
</body>
</html>
"""


def _leader_hist(code):
    """读取 leader_history.py 产出的 history_<code>.json（带 30s 内存缓存）"""
    import time as _t
    now = _t.time()
    hit = _LEADER_HIST_CACHE.get(code)
    if hit and now - hit[0] < 30:
        return hit[1]
    d = read_json("/home/opc/okx-paper-copy/history_%s.json" % code, {})
    _LEADER_HIST_CACHE[code] = (now, d)
    return d


_LEADER_HIST_CACHE = {}


UNMASK_GROUP = {}
UNMASK_GROUP_LABEL = "隐藏币种 · v2 反推"
UNMASK_GROUP_NOTES = {
}


def _retired_codes():
    """已下线的带单员 uniqueCode：账本文件留着归档，但不再计入面板"""
    try:
        return set(read_json("/home/opc/okx-paper-copy/retired_leaders.json", {}) or {})
    except Exception:
        return set()


def _all_paper_books():
    """多交易员并行账本：state.json + state_<uniqueCode>.json（2026-11-30）"""
    import glob as _glob
    out = []
    paths = ["/home/opc/okx-paper-copy/state.json"] + sorted(
        _glob.glob("/home/opc/okx-paper-copy/state_*.json"))
    retired = _retired_codes()
    _pool_raw = read_json("/home/opc/okx-paper-copy/okx_pool.json", {}) or {}
    _pool_by_code = {
        sl.get("leader_code"): sl
        for sl in (_pool_raw.get("slots") or [])
        if sl.get("status") == "ACTIVE" and sl.get("leader_code")
    }
    for fp in paths:
        base = os.path.basename(fp)
        if base.startswith("unmask_state"):
            continue
        if ".pre-reset." in base or ".bak" in base:
            continue
        st = read_json(fp, {})
        if not st or "leader_code" not in st:
            continue
        code = st.get("leader_code", "")
        if code in retired and code not in UNMASK_GROUP:
            continue
        tp = ("/home/opc/okx-paper-copy/trades.jsonl" if base == "state.json"
              else "/home/opc/okx-paper-copy/trades_%s.jsonl" % code)
        st["_file"] = base
        if code in UNMASK_GROUP:
            st["is_unmask"] = True
            st["unmask_label"] = UNMASK_GROUP_LABEL
            if code in UNMASK_GROUP_NOTES:
                st["unmask_note"] = UNMASK_GROUP_NOTES[code]
        st["_trades"] = [trade_stats.normalize(t) for t in read_tail_jsonl(tp, 60)]
        # 反推置信度（只对隐藏币种账本有意义）
        _umf = ("/home/opc/okx-paper-copy/unmask.json" if code == "B74FC756C8EE894B"
                else "/home/opc/okx-paper-copy/unmask_%s.json" % code)
        um = read_json(_umf, {})
        if isinstance(um, dict):
            st["_unmask"] = {k: v for k, v in um.items() if isinstance(v, dict)}
        # 时延滑点成本 + 净值曲线（从完整 trades 文件算）
        st["_perf"] = _perf_stats(tp, float(st.get("initial_capital") or 1000.0),
                                  float(st.get("last_equity") or 0))
        if code.startswith(("BN_", "BY_", "HL_")) and not code.startswith("HL_VAULT_"):
            st["wins"], st["losses"] = st["_perf"]["wins"], st["_perf"]["losses"]
        # 注入优胜涨薪实盘倍率与绩效档位（CEX 取自 okx_pool.json，HL 取自 state.perf_mult）
        if code in _pool_by_code:
            _sl = _pool_by_code[code]
            st["_pool_mult"] = float(_sl.get("effective_mult") or 1.0)
            st["_perf_tier"] = _sl.get("perf_tier") or "B"
            st["_perf_reason"] = _sl.get("perf_reason") or ""
        elif "perf_mult" in st:
            st["_pool_mult"] = float(st.get("perf_mult") or 1.0)
            st["_perf_tier"] = st.get("perf_tier") or "B"
            st["_perf_reason"] = st.get("perf_reason") or ""
        else:
            st["_pool_mult"] = 1.0
            st["_perf_tier"] = ""
            st["_perf_reason"] = "固定权重(1.0x)"
        # 带单员本地历史（仓占本金比例、持仓时长、真实收益分布）
        st["_leader"] = _leader_hist(code)
        out.append(st)
    return out


def _perf_stats(trades_path, init, cur_eq):
    """返回 {slip_u, slip_bp, nav_pts:[...], realized, n_close}"""
    import json as _json
    rows = []
    try:
        with open(trades_path, "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln:
                    try: rows.append(_json.loads(ln))
                    except Exception: pass
    except Exception:
        rows = []
    opens = {}
    slip_u = 0.0
    slip_bp_n = 0
    slip_bp_sum = 0.0
    eq = init
    nav = [{"eq": round(eq, 2)}]
    realized = 0.0
    n_close = 0
    for r in rows:
        r = trade_stats.normalize(r)
        ev = r["event"]
        if ev == "OPEN":
            opens[r.get("sub_id")] = r
            try:
                lp = float(r.get("leader_open_px") or 0)
                mp = float(r.get("entry_px") or 0)
                # 合理区间校验：带单员开仓价与我的入场价偏离 >20% 视为脏数据（OKX 隐藏单常给空/异常值）
                if lp > 0 and mp > 0 and abs(mp - lp) / lp <= 0.20:
                    dev = (mp - lp) / lp
                    if (r.get("side") or "").lower() == "short":
                        dev = -dev
                    slip_bp_sum += dev * 10000.0
                    slip_bp_n += 1
                    slip_u += dev * float(r.get("notional") or 0)
            except Exception:
                pass
        elif ev == "FUNDING":
            cost = float(r.get("amount") or 0)
            eq -= cost
            realized -= cost
            nav.append({"eq":round(eq,2), "t":r.get("ts")})
        elif ev == "CLOSE":
            n_close += 1
            try:
                pnl = float(r.get("net_pnl", r.get("pnl", 0)) or 0)
            except Exception:
                pnl = 0.0
            realized += pnl
            eq += pnl
            nav.append({"eq": round(eq, 2), "t": r.get("closed_at") or r.get("opened_at")})
    stats = trade_stats.summary(rows)
    nav.append({"eq": round(cur_eq if cur_eq is not None else eq, 2), "t": "now"})
    return {"slip_u": round(slip_u, 2),
            "slip_bp": round(slip_bp_sum / slip_bp_n, 1) if slip_bp_n else 0.0,
            "slip_n": slip_bp_n,
            "realized": round(realized, 2),
            "n_close": stats["n_closed"], **stats,
            "nav": nav[-60:]}


_KL_CACHE = {}
KL_TTL = 20          # 秒：同一根未收盘 K 线不必重复拉
KL_HIST = 200        # 最多回看的 K 线根数


def fetch_klines(inst, bar="15m", limit=120):
    """OKX 公共 K 线：返回 [{ts,o,h,l,c,v}]，按时间升序。带 20 秒内存缓存。"""
    key = (inst, bar, limit)
    t = _KL_CACHE.get(key)
    if t and time.time() - t[0] < KL_TTL:
        return t[1]
    out = []
    try:
        u = ("https://www.okx.com/api/v5/market/candles?instId=%s&bar=%s&limit=%d"
             % (inst, bar, min(int(limit), KL_HIST)))
        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
        d = json.loads(urllib.request.urlopen(req, timeout=8).read())
        for row in (d.get("data") or []):
            out.append({"ts": int(row[0]), "o": float(row[1]), "h": float(row[2]),
                        "l": float(row[3]), "c": float(row[4]), "v": float(row[5])})
        out.reverse()          # OKX 返回倒序，翻成升序
    except Exception as e:
        print("[klines] %s %s" % (inst, e), flush=True)
        out = []
    _KL_CACHE[key] = (time.time(), out)
    return out


KOPYON_CACHE = {"t": 0.0, "rows": []}
KOPYON_TTL = 300
KOPYON_JSONL = "/home/opc/okx-copywatch/kopyon_top.jsonl"


def _kp_stat(r, k, default=0):
    v = (r.get("statistics") or {}).get(k)
    return v if v is not None else default


def kopyon_top(n=10, min_trades=30, max_dd=0.30, min_calmar=1.5, max_lev=15.0):
    """拉 Kopyon 公开榜单，按我们的四层标准过滤，返回 Top N。只读，不参与任何交易决策。"""
    now = time.time()
    if KOPYON_CACHE["rows"] and now - KOPYON_CACHE["t"] < KOPYON_TTL:
        rows = KOPYON_CACHE["rows"]
    else:
        rows = []
        try:
            import urllib.request as _ur
            req = _ur.Request("https://app.kopyon.com/api/traders?limit=100&sort=calmar_ratio&dir=desc",
                              headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            with _ur.urlopen(req, timeout=12) as r:
                rows = (json.loads(r.read().decode()) or {}).get("rows") or []
            KOPYON_CACHE["t"] = now
            KOPYON_CACHE["rows"] = rows
        except Exception as e:
            return {"error": str(e)[:120], "rows": [], "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    good = []
    for r in rows:
        t = _kp_stat(r, "total_trades")
        pnl = _kp_stat(r, "total_pnl")
        dd = _kp_stat(r, "max_drawdown", 1)
        cal = _kp_stat(r, "calmar_ratio")
        lev = _kp_stat(r, "avg_leverage_used")
        if t < min_trades or pnl <= 0 or dd >= max_dd or cal < min_calmar or lev > max_lev:
            continue
        good.append({
            "username": r.get("username"), "exchange": r.get("exchange"),
            "uid": r.get("id"), "trades": t,
            "win_rate": round(_kp_stat(r, "win_rate"), 3),
            "pnl": round(pnl, 0),
            "dd": round(dd, 4),
            "calmar": round(cal, 2),
            "sharpe": round(_kp_stat(r, "sharpe_ratio"), 2),
            "lev": round(lev, 1),
            "assets": round(_kp_stat(r, "total_assets"), 0),
            "active": r.get("is_active"),
        })
    good.sort(key=lambda x: -x["calmar"])
    out = {"rows": good[:n], "total_scanned": len(rows), "passed": len(good),
           "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    return out


def market_rows():
    """实时行情 + 资金费率：优先用 okx-market.json，缺资金费率就现补 mark-price"""
    mk = (read_json(MARKET_JSON, {}) or {}).get("markets") or []
    rows = []
    for m in mk:
        inst = m.get("instId") or ""
        if not inst:
            continue
        rows.append({
            "instId": inst,
            "last": m.get("last"),
            "chg24h_pct": m.get("chg24h_pct"),
            "funding_pct": m.get("funding_pct"),
            "spike_5m_pct": m.get("spike_5m_pct"),
            "above": m.get("above"),
            "below": m.get("below"),
        })
    return rows


def _chart_positions():
    """给 K 线图用的持仓横线：{instId: [{book, side, lever, entry_px, margin, hidden}]}"""
    out = {}
    books = [("/home/opc/okx-paper-copy/state.json", "0xleek.eth")]
    retired = set()
    try:
        retired = set(json.load(open("/home/opc/okx-paper-copy/retired_leaders.json")))
    except Exception:
        pass
    import glob as _g
    for fp in sorted(_g.glob("/home/opc/okx-paper-copy/state_*.json")):
        b = os.path.basename(fp)
        if b.startswith("unmask_state") or ".pre-" in b or ".bak" in b:
            continue
        _code = b[len("state_"):-len(".json")]
        if _code in retired and _code not in UNMASK_GROUP:      # 已退役带单员的封存账本
            continue
        try:
            _st = json.load(open(fp))
            books.append((fp, _st.get("leader_name") or b))
        except Exception:
            pass
    for fp, nm in books:
        try:
            st = json.load(open(fp))
        except Exception:
            continue
        for _sid, p in (st.get("open_positions") or {}).items():
            inst = (p.get("inst_id") or "").strip()
            px = float(p.get("entry_px") or 0)
            if not inst or px <= 0:
                continue
            out.setdefault(inst, []).append({
                "book": nm, "side": p.get("side"), "lever": p.get("lever"),
                "entry_px": px, "margin": round(float(p.get("margin") or 0), 2),
                "hidden": bool(p.get("hidden")),
            })
    # 同一账本、同方向、同杠杆的多笔合并成一条（按保证金加权均价），避免十几条线糊在一起
    merged = {}
    for inst, lst in out.items():
        agg = {}
        for p in lst:
            k = (p["book"], p["side"], p["lever"])
            a = agg.setdefault(k, {"book": p["book"], "side": p["side"], "lever": p["lever"],
                                   "hidden": p["hidden"], "margin": 0.0, "_w": 0.0, "n": 0})
            a["margin"] += p["margin"]
            a["_w"] += p["entry_px"] * p["margin"]
            a["n"] += 1
        rows = []
        for a in agg.values():
            a["entry_px"] = round(a["_w"] / a["margin"], 8) if a["margin"] else 0
            a.pop("_w", None)
            rows.append(a)
        rows.sort(key=lambda x: -x["margin"])
        merged[inst] = rows
    return merged


_HL_RESCAN_LOCK = threading.Lock()
_HL_RESCAN_STATE = {"running": False, "started_at": None, "finished_at": None, "last_rc": None, "last_msg": ""}


def _start_hl_rescan(top_n=100):
    with _HL_RESCAN_LOCK:
        if _HL_RESCAN_STATE["running"]:
            return False, "已有扫描任务在运行中，请稍候（预计 2-3 分钟）"
        _HL_RESCAN_STATE["running"] = True
        _HL_RESCAN_STATE["started_at"] = time.strftime("%H:%M:%S")
        _HL_RESCAN_STATE["finished_at"] = None
        _HL_RESCAN_STATE["last_rc"] = None
        _HL_RESCAN_STATE["last_msg"] = f"正在深度扫描 Top {top_n} 候选（预计 2-3 分钟）…"

    def _worker():
        rc = 1
        msg = ""
        try:
            r1 = subprocess.run(
                ["/usr/bin/python3", "/home/opc/okx-paper-copy/hl_leader_scan.py", "--top-candidates", str(top_n)],
                capture_output=True, text=True, timeout=360, check=False,
            )
            if r1.returncode == 0:
                r2 = subprocess.run(
                    ["/usr/bin/python3", "/home/opc/okx-paper-copy/hl_rebalance.py", "--dry"],
                    capture_output=True, text=True, timeout=60, check=False,
                )
                rc = r2.returncode
                msg = f"手动扫描完成 ({time.strftime('%H:%M:%S')})" if rc == 0 else f"扫描成功但体检刷新失败(rc={rc})"
            else:
                rc = r1.returncode
                subprocess.run(
                    ["/usr/bin/python3", "/home/opc/okx-paper-copy/hl_rebalance.py", "--dry", "--scan-failed"],
                    capture_output=True, text=True, timeout=60, check=False,
                )
                msg = f"手动扫描失败(rc={rc})，已保持体检并禁用替补"
        except Exception as e:
            msg = f"手动扫描异常: {str(e)[:80]}"
        finally:
            with _HL_RESCAN_LOCK:
                _HL_RESCAN_STATE["running"] = False
                _HL_RESCAN_STATE["finished_at"] = time.strftime("%H:%M:%S")
                _HL_RESCAN_STATE["last_rc"] = rc
                _HL_RESCAN_STATE["last_msg"] = msg

    threading.Thread(target=_worker, daemon=True).start()
    return True, f"已启动手动扫描 Top {top_n}，完成后将自动刷新替补池"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _authed(self):
        auth = self.headers.get("Authorization", "")
        return hmac.compare_digest(auth, EXPECTED_AUTH)

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        ae = (self.headers.get("Accept-Encoding") or "") if hasattr(self, "headers") else ""
        use_gz = ("gzip" in ae) and len(raw) >= 1024 and (not extra or "Content-Encoding" not in extra)
        if use_gz:
            raw = gzip.compress(raw, compresslevel=5)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _require_auth(self):
        if not self._authed():
            self._send(401, "Unauthorized", "text/plain", {"WWW-Authenticate": 'Basic realm="OKX Monitor Dashboard"'})
            return False
        return True

    def do_GET(self):
        if not self._require_auth():
            return
        p = urlparse(self.path).path
        if p in ("/", "/index.html"):
            return self._send(200, HTML, "text/html; charset=utf-8")
        if p == "/api/klines":
            q = parse_qs(urlparse(self.path).query)
            inst = (q.get("inst") or ["BTC-USDT-SWAP"])[0]
            bar = (q.get("bar") or ["15m"])[0]
            lim = int((q.get("limit") or ["120"])[0])
            kl = fetch_klines(inst, bar, lim)
            return self._send(200, json.dumps({"instId": inst, "bar": bar, "klines": kl},
                                              ensure_ascii=False))
        if p == "/api/okx_rotation":
            now_t = time.time()
            cached = getattr(Handler, "_okx_rot_cache", None)
            if cached and (now_t - cached[0]) < 5.0:
                return self._send(200, cached[1])
            import sys as _sys
            if "/home/opc/okx-paper-copy" not in _sys.path:
                _sys.path.insert(0, "/home/opc/okx-paper-copy")
            import okx_approval
            body_s = json.dumps(okx_approval.build_rotation_snapshot(), ensure_ascii=False)
            Handler._okx_rot_cache = (now_t, body_s)
            return self._send(200, body_s)
        if p == "/api/multi_scout":
            data = read_json("/home/opc/okx-paper-copy/multi_scout.json", {})
            if not isinstance(data, dict):
                data = {}
            rot = read_json("/home/opc/okx-paper-copy/rotate_state.json", {})
            data["okx"] = {
                "ok": bool(rot.get("top")),
                "updated_at": rot.get("ts") or "",
                "total_scanned": int(rot.get("total") or 0),
                "items": list(rot.get("top") or []),
            }
            hls = read_json("/home/opc/okx-paper-copy/hl_leader_scan.json", {})
            data["hl_strict"] = {
                "ok": hls.get("status") == "ok",
                "updated_at": hls.get("scanned_at") or "",
                "total_scanned": int(hls.get("leaderboard_rows") or 0),
                "scan_id": hls.get("scan_id") or "",
                "items": list(hls.get("passed") or []),
            }
            hlv = read_json("/home/opc/okx-paper-copy/hl_vault_rank.json", {})
            gsc = read_json("/home/opc/okx-paper-copy/global_scout.json", {})
            if isinstance(gsc, dict):
                data["drift_vaults"] = gsc.get("drift_vaults") or {}
                data["polymarket"] = gsc.get("polymarket") or {}
            data["hl_vault"] = {
                "ok": bool(hlv.get("vaults")),
                "updated_at": hlv.get("updated_at") or "",
                "total_scanned": int(hlv.get("total_scanned") or 0),
                "items": list(hlv.get("vaults") or []),
            }
            return self._send(200, json.dumps(data, ensure_ascii=False))
        if p == "/api/mom_eval":
            now_t = time.time()
            cached = getattr(Handler, "_mom_eval_cache", None)
            if cached and (now_t - cached[0]) < 15.0:
                return self._send(200, cached[1])
            import sys as _sys
            if "/home/opc/okx-paper-copy" not in _sys.path:
                _sys.path.insert(0, "/home/opc/okx-paper-copy")
            import mom_eval
            body_s = json.dumps(mom_eval.build_eval_snapshot(), ensure_ascii=False)
            Handler._mom_eval_cache = (now_t, body_s)
            return self._send(200, body_s)
        if p == "/api/hl_vaults":
            data = read_json("/home/opc/okx-paper-copy/hl_vault_rank.json", {"vaults": []})
            return self._send(200, json.dumps(data, ensure_ascii=False))
        if p == "/api/hl_my_vaults":
            q = parse_qs(urlparse(self.path).query)
            force = (q.get("force") or ["0"])[0] in ("1", "true", "yes")
            return self._send(200, json.dumps(fetch_hl_my_vaults(force=force), ensure_ascii=False))
        if p == "/api/hl_vault_rotation":
            import sys as _sys
            if "/home/opc/okx-paper-copy" not in _sys.path:
                _sys.path.insert(0, "/home/opc/okx-paper-copy")
            import hl_vault_monitor
            return self._send(200, json.dumps(hl_vault_monitor.build_vault_rotation_snapshot(), ensure_ascii=False))
        if p == "/api/us_stock":
            data = {
                "radar": read_json("/home/opc/us-stock-radar/us_radar.json", {}),
                "ibkr": read_json("/home/opc/us-stock-radar/ibkr_paper_state.json", {}),
            }
            return self._send(200, json.dumps(data, ensure_ascii=False))
        if p == "/api/kopyon":
            q = parse_qs(urlparse(self.path).query)
            try:
                nn = int((q.get("n") or ["10"])[0])
            except Exception:
                nn = 10
            return self._send(200, json.dumps(kopyon_top(nn), ensure_ascii=False))
        if p == "/api/hl_rotation":
            snap = read_json("/home/opc/okx-paper-copy/hl_rebalance.json", {})
            if isinstance(snap, dict):
                act_list = list(snap.get("active") or [])
                seen_codes = {r.get("code") for r in act_list if r.get("code")}
                # Ensure any active leader in hl_leaders.json (e.g., freshly added backup) appears immediately
                lcfg = read_json("/home/opc/okx-paper-copy/hl_leaders.json", {})
                snap["pool_cash"] = round(float(lcfg.get("pool_cash") or 0.0), 2)
                snap["total_fixed_capital"] = float(lcfg.get("total_fixed_capital") or 6000.0)
                retired_s = _retired_codes()
                scan_d = read_json("/home/opc/okx-paper-copy/hl_leader_scan.json", {})
                scan_by_code = {x.get("code"): x for x in (scan_d.get("passed") or []) if x.get("code")}
                for ld in (lcfg.get("leaders") or []):
                    lc = ld.get("code")
                    if not lc or ld.get("status") == "retired" or lc in retired_s or lc in seen_codes:
                        continue
                    sc = scan_by_code.get(lc) or {}
                    act_list.append({
                        "code": lc,
                        "name": ld.get("name") or lc,
                        "address": ld.get("address") or "",
                        "lifecycle_status": ld.get("status", "active"),
                        "halted": False,
                        "eq": round(float(ld.get("initial_capital") or 1000.0), 2),
                        "roi_pct": 0.0,
                        "cur_dd_pct": 0.0,
                        "n_open": 0,
                        "n_close": 0,
                        "age_days": 0.0,
                        "leader_eq": round(float(sc.get("live_equity") or 0.0), 0) if sc.get("live_equity") else None,
                        "eff_lev": round(float(sc.get("eff_leverage") or 0.0), 1),
                        "freq_day": round(float(sc.get("orders_per_day") or 0.0), 1),
                        "status": "ok",
                        "hard_alerts": [],
                        "soft_alerts": [],
                        "evaluable": False,
                    })
                    seen_codes.add(lc)
                ms_eq = {}
                _msd = read_json("/home/opc/okx-paper-copy/multi_scout.json", {})
                for _it in ((_msd.get("hyperdash") or {}).get("items") or []):
                    _a = str(_it.get("address") or "")
                    if _a.startswith("0x") and len(_a) >= 12:
                        ms_eq[f"HL_{_a[2:10].lower()}"] = float(_it.get("equity") or 0.0)
                for _r in act_list:
                    if not _r.get("leader_eq") and _r.get("code") in ms_eq and ms_eq[_r["code"]] > 0:
                        _r["leader_eq"] = round(ms_eq[_r["code"]], 0)
                snap["active"] = [r for r in act_list if r.get("code") not in retired_s]
                snap["unclaimed_capital_queue"] = [
                    x for x in (lcfg.get("retired_capital_queue") or [])
                    if not x.get("claimed_by") and float(x.get("amount") or 0.0) > 0
                ]
            if isinstance(snap, dict) and isinstance(snap.get("active"), list):
                for r in snap["active"]:
                    code = r.get("code")
                    if not code:
                        continue
                    st = read_json(f"/home/opc/okx-paper-copy/state_{code}.json", {})
                    if st:
                        init_c = float(st.get("initial_capital") or 1000.0)
                        orig_c = float(st.get("original_slot_capital") or init_c)
                        eq_v = float(st["last_equity"] if st.get("last_equity") is not None else init_c)
                        peak_v = float(st.get("peak_equity") or eq_v)
                        r["eq"] = round(eq_v, 2)
                        r["roi_pct"] = round((eq_v - orig_c) / orig_c * 100.0, 2) if orig_c > 0 else 0.0
                        r["cur_dd_pct"] = round((peak_v - eq_v) / peak_v * 100.0, 2) if peak_v > 0 else 0.0
                        r["slot_history"] = st.get("slot_history") or []
                        r["n_open"] = len(st.get("open_positions") or {})
                        r["n_close"] = len(trade_stats.completed(trade_stats.load(f"/home/opc/okx-paper-copy/trades_{code}.jsonl")))
                        r["lifecycle_status"] = st.get("lifecycle_status", r.get("lifecycle_status", "active"))
                        r["halted"] = bool(st.get("halted", False))
                        r["halt_reason"] = st.get("halt_reason")
                        r["stopped_coins"] = st.get("stopped_coins") or {}
                        le_st = float(st.get("last_leader_equity") or st.get("leader_equity") or 0.0)
                        if le_st > 0:
                            r["leader_eq"] = round(le_st, 0)
                        if r["halted"] and r.get("status") != "hard":
                            r["status"] = "hard"
                            ha = list(r.get("hard_alerts") or [])
                            hr = f"[已自动熔断] {r['halt_reason'] or '触发熔断'}"
                            if hr not in ha:
                                ha.insert(0, hr)
                            r["hard_alerts"] = ha
            # Combined HL portfolio exposure across all non-retired HL single + resonance books
            if isinstance(snap, dict):
                hl_books = [b for b in _all_paper_books() if str(b.get("leader_code") or "").startswith("HL_")]
                tot_eq = sum(float(b.get("last_equity") or 0.0) for b in hl_books)
                exp_agg = {}
                for b in hl_books:
                    bcode = b.get("leader_code")
                    for _sid, pos in (b.get("open_positions") or {}).items():
                        coin = pos.get("hl_coin") or str(pos.get("inst_id") or "").replace("-USDT-SWAP", "")
                        side = str(pos.get("side") or "").lower()
                        ntl = abs(float(pos.get("notional") or 0.0))
                        margin = max(0.0, float(pos.get("margin") or 0.0))
                        upl = float(pos.get("last_upl") or 0.0)
                        if not coin or not side or ntl <= 0:
                            continue
                        cur_val = max(0.0, margin + upl)
                        exit_cost = ntl * (0.00045 + 0.0005)
                        sl_exit = max(0.0, margin * 0.80 - exit_cost)
                        sl_risk = max(0.0, cur_val - sl_exit)
                        rec = exp_agg.setdefault((coin, side), {"coin": coin, "side": side, "notional": 0.0, "sl_risk": 0.0, "books": set()})
                        rec["notional"] += ntl
                        rec["sl_risk"] += sl_risk
                        rec["books"].add(bcode)
                exp_items = sorted(
                    [{"coin": v["coin"], "side": v["side"], "notional": round(v["notional"], 2), "sl_risk": round(v["sl_risk"], 2), "books": len(v["books"])} for v in exp_agg.values()],
                    key=lambda x: -x["notional"],
                )
                snap["portfolio_exposure"] = {
                    "book_count": len(hl_books),
                    "total_equity": round(tot_eq, 2),
                    "total_notional": round(sum(x["notional"] for x in exp_items), 2),
                    "total_sl_risk": round(sum(x["sl_risk"] for x in exp_items), 2),
                    "items": exp_items,
                }
                # Merge Hyperdash smart-money pool into HL backups & compute unified v2 100-pt S/A/B/C score
                import math as _math

                def _dex_score_100(cal30, dd30_pct, eq, roi30_pct, pnl30, all_pos, elev, opd):
                    # 1) 30d Calmar (28 pts, 15 = full)
                    cal_pts = min(max(float(cal30 or 0.0), 0.0) / 15.0, 1.0) * 28.0
                    # 2) Drawdown control (20 pts, 3% floor -> 35% zero)
                    dd_eff = max(float(dd30_pct if dd30_pct is not None else 25.0), 3.0)
                    dd_pts = max(0.0, 1.0 - min(dd_eff, 35.0) / 35.0) * 20.0
                    # 3) On-chain equity scale (17 pts, $20K -> $1M log ramp)
                    eq_v = max(float(eq or 0.0), 0.0)
                    if eq_v < 20000.0:
                        eq_pts = (eq_v / 20000.0) * 3.0
                    else:
                        lo_e, hi_e = _math.log10(20000.0), _math.log10(1000000.0)
                        eq_pts = 3.0 + min((_math.log10(eq_v) - lo_e) / (hi_e - lo_e), 1.0) * 14.0
                    # 4) Profit consistency: 30d real PnL (8) + 30d/All-time dual positive (7)
                    pnl_v = float(pnl30 or 0.0)
                    pnl_pts = (min(max(_math.log10(max(pnl_v, 1000.0)) - 3.0, 0.0) / 2.7, 1.0) * 8.0) if pnl_v > 0 else 0.0
                    r30_pts = min(max(float(roi30_pct or 0.0), 0.0) / 80.0, 1.0) * 4.0
                    all_pts = 3.0 if all_pos is True else (1.5 if all_pos is None else 0.0)
                    prof_pts = pnl_pts + r30_pts + all_pts
                    # 5) Execution friendliness (20 pts: low lever 12 + low freq 8; no free constant)
                    lev_pts = 6.0 if elev is None else max(0.0, 1.0 - min(max(float(elev), 0.0), 12.0) / 12.0) * 12.0
                    opd_v = float(opd or 0.0)
                    freq_pts = 8.0 if opd_v <= 12.0 else max(0.0, 1.0 - min(opd_v - 12.0, 28.0) / 28.0) * 8.0
                    sc = round(max(0.0, min(cal_pts + dd_pts + eq_pts + prof_pts + lev_pts + freq_pts, 100.0)), 1)
                    if sc >= 80.0 and eq_v >= 50000.0 and dd_eff <= 20.0:
                        tr = "S"
                    elif sc >= 65.0 and dd_eff <= 28.0:
                        tr = "A"
                    elif sc >= 48.0:
                        tr = "B"
                    else:
                        tr = "C"
                    return sc, tr

                active_codes = {r.get("code") for r in (snap.get("active") or []) if r.get("code")}
                active_addrs = {str(r.get("address") or "").strip().lower() for r in (snap.get("active") or []) if r.get("address")}
                ret_s = _retired_codes()
                merged_bks = []
                seen_bk = set()
                seen_addrs = set(active_addrs)
                for b in (snap.get("backups") or []):
                    bc = b.get("code")
                    ba = str(b.get("address") or "").strip().lower()
                    if not bc or bc in active_codes or bc in ret_s or bc in seen_bk or (ba and ba in seen_addrs):
                        continue
                    seen_bk.add(bc)
                    if ba:
                        seen_addrs.add(ba)
                    b2 = dict(b)
                    b2["source"] = b2.get("source") or "HL扫描"
                    roi30 = float(b2.get("roi_30d") or 0.0) * 100.0
                    dd30 = float(b2.get("dd_30d")) * 100.0 if b2.get("dd_30d") is not None else 25.0
                    cal = float(b2.get("calmar_30d") or 0.0)
                    eq = float(b2.get("live_equity") or 0.0)
                    pnl30 = float(b2.get("pnl_30d") or 0.0)
                    pnl_all_v = b2.get("pnl_all")
                    all_pos = (float(pnl_all_v) > 0) if pnl_all_v is not None else None
                    elev = b2.get("eff_leverage")
                    opd = b2.get("orders_per_day")
                    sc100, tr = _dex_score_100(cal, dd30, eq, roi30, pnl30, all_pos, elev, opd)
                    b2["score_100"] = sc100
                    b2["score"] = sc100
                    b2["tier"] = tr
                    merged_bks.append(b2)

                ms_hd = read_json("/home/opc/okx-paper-copy/multi_scout.json", {})
                for it in ((ms_hd.get("hyperdash") or {}).get("items") or []):
                    addr = str(it.get("address") or "").strip()
                    if not addr.startswith("0x") or len(addr) < 12:
                        continue
                    hc = f"HL_{addr[2:10].lower()}"
                    al = addr.lower()
                    if hc in active_codes or hc in ret_s or hc in seen_bk or al in seen_addrs:
                        continue
                    seen_bk.add(hc)
                    seen_addrs.add(al)
                    eq = float(it.get("equity") or 0.0)
                    r30 = float(it.get("roi_30d") or 0.0)
                    r7 = float(it.get("roi_7d") or 0.0)
                    rall = float(it.get("roi_all") or 0.0)
                    to30 = float(it.get("turnover_30d") or 0.0)
                    dd30_f = it.get("dd_30d")
                    dd30_pct = float(dd30_f) * 100.0 if dd30_f is not None else 25.0
                    cal30 = float(it.get("calmar_30d") or 0.0)
                    elev = it.get("eff_leverage")
                    pnl30 = float(it.get("pnl_30d") or 0.0)
                    all_pos = (rall > 0) if it.get("roi_all") is not None else None
                    sc100, tier = _dex_score_100(cal30, dd30_pct, eq, r30, pnl30, all_pos, elev, to30 / 30.0)
                    merged_bks.append({
                        "code": hc,
                        "address": addr,
                        "name": f"[HL] {addr[:6]}..{addr[-4:]}",
                        "source": "Hyperdash",
                        "hyperdash_url": it.get("url") or f"https://hyperdash.info/trader/{addr}",
                        "live_equity": round(eq, 0),
                        "roi_30d": round(r30 / 100.0, 4),
                        "roi_all": round(rall / 100.0, 4),
                        "dd_30d": dd30_f,
                        "calmar_30d": it.get("calmar_30d"),
                        "orders_per_day": round(to30 / 30.0, 1),
                        "eff_leverage": it.get("eff_leverage"),
                        "top_coins": [f"7d+{r7:.0f}%", f"历史+{rall:.0f}%"],
                        "score_100": sc100,
                        "score": sc100,
                        "tier": tier,
                    })

                _tr = {"S": 0, "A": 1, "B": 2, "C": 3}
                merged_bks.sort(key=lambda x: (_tr.get(x.get("tier"), 9), -(x.get("score_100") or 0.0)))
                snap["backups"] = merged_bks[:15]
                if merged_bks and snap.get("scan_failed"):
                    snap["scan_failed"] = False
                with _HL_RESCAN_LOCK:
                    snap["rescan"] = dict(_HL_RESCAN_STATE)
            return self._send(200, json.dumps(snap, ensure_ascii=False))
        if p == "/api/overview":
            _cw = read_json(COPYWATCH_JSON, {}) or {}
            _cw_slim = {
                "pool_size": _cw.get("pool_size") or len(_cw.get("traders") or []),
                "resonance_min_traders": _cw.get("resonance_min_traders", 2),
                "resonance_signals": [{"ok": 1}] * len(_cw.get("resonance_signals") or []),
            }
            _drop_keys = ("trader_prev_positions", "raw_prev_positions", "trader_last_votes",
                          "trader_last_ok_ts", "fresh_opens", "filtered_stock")
            _books = []
            for _b in _all_paper_books():
                if isinstance(_b, dict):
                    _books.append({k: v for k, v in _b.items() if k not in _drop_keys})
                else:
                    _books.append(_b)
            _op = read_json("/home/opc/okx-paper-copy/okx_pool.json", {}) or {}
            _hlp = read_json("/home/opc/okx-paper-copy/hl_leaders.json", {}) or {}
            _vp = read_json("/home/opc/okx-paper-copy/hl_vault_config.json", {}) or {}
            _cex_cash = round(float(_op.get("pool_cash") or 0.0), 2)
            _hl_cash = round(float(_hlp.get("pool_cash") or 0.0), 2)
            _vlt_cash = round(float(_vp.get("pool_cash") or 0.0), 2)
            _cex_fixed = float(_op.get("total_fixed_capital") or 6000.0)
            _hl_fixed = float(_hlp.get("total_fixed_capital") or 6000.0)
            _vlt_fixed = float(_vp.get("total_fixed_capital") or 6000.0)
            _res_fixed = 1000.0
            _mother_pools = {
                "cex_fixed": _cex_fixed, "cex_cash": _cex_cash,
                "hl_fixed": _hl_fixed, "hl_cash": _hl_cash,
                "vault_fixed": _vlt_fixed, "vault_cash": _vlt_cash,
                "res_fixed": _res_fixed,
                "total_fixed": round(_cex_fixed + _hl_fixed + _vlt_fixed + _res_fixed, 2),
                "total_cash": round(_cex_cash + _hl_cash + _vlt_cash, 2),
            }
            payload = {
                "copywatch": _cw_slim,
                "market": dict(read_json(MARKET_JSON, {}) or {}, markets=market_rows()),
                "account": read_json(MY_ACC_JSON, {}),
                "copywatch_events": [],
                "market_events": [],
                "paper_state": read_json(PAPER_STATE, {}),
                "paper_trades": read_tail_jsonl(PAPER_TRADES, 30),
                "paper_books": _books,
                "paper_positions": _chart_positions(),
                "mother_pools": _mother_pools,
            }
            return self._send(200, json.dumps(payload, ensure_ascii=False))
        return self._send(404, '{"error":"not found"}')

    def do_POST(self):
        if not self._require_auth():
            return
        p = urlparse(self.path).path
        if p == "/api/refresh-account":
            r = subprocess.run(["/usr/bin/python3", "/home/opc/okx-copywatch/okx_my_account.py"],
                               capture_output=True, text=True, timeout=15, check=False)
            return self._send(200, json.dumps({"ok": r.returncode == 0}))
        if p == "/api/okx_rescan":
            subprocess.Popen(["/usr/bin/python3", "-u", "/home/opc/okx-paper-copy/leader_rotate.py"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return self._send(200, json.dumps({"ok": True, "message": "已触发 OKX 榜单扫描，约 20 秒后刷新"}, ensure_ascii=False))
        if p == "/api/okx_pool_toggle":
            Handler._okx_rot_cache = None
            try:
                clen = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(min(clen, 4096)) if clen > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                body = {}
            import sys as _sys
            if "/home/opc/okx-paper-copy" not in _sys.path:
                _sys.path.insert(0, "/home/opc/okx-paper-copy")
            import okx_pool_engine
            pool = okx_pool_engine.set_auto_rotate(bool(body.get("enabled", True)))
            return self._send(200, json.dumps({"ok": True, "pool": pool}, ensure_ascii=False))
        if p == "/api/okx_pool_rotate":
            Handler._okx_rot_cache = None
            import sys as _sys
            if "/home/opc/okx-paper-copy" not in _sys.path:
                _sys.path.insert(0, "/home/opc/okx-paper-copy")
            import okx_pool_engine
            res = okx_pool_engine.run_auto_rotate(dry=False, force=True)
            return self._send(200, json.dumps(res, ensure_ascii=False))
        if p == "/api/okx_action":
            Handler._okx_rot_cache = None
            try:
                clen = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(min(clen, 16384)) if clen > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
            except Exception as e:
                return self._send(400, json.dumps({"ok": False, "error": f"invalid json: {e}"}, ensure_ascii=False))
            import sys as _sys
            if "/home/opc/okx-paper-copy" not in _sys.path:
                _sys.path.insert(0, "/home/opc/okx-paper-copy")
            import okx_approval
            status_code, res = okx_approval.execute_action(
                body.get("action"),
                body.get("code"),
                nick=body.get("nick", ""),
                remote_addr=str(self.client_address[0] if self.client_address else "unknown"),
            )
            return self._send(status_code, json.dumps(res, ensure_ascii=False))
        if p == "/api/multi_scout_rescan":
            subprocess.Popen(["/usr/bin/python3", "-u", "/home/opc/okx-paper-copy/multi_channel_scout.py"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return self._send(200, json.dumps({"ok": True, "message": "已触发三渠道扫描"}, ensure_ascii=False))
        if p == "/api/hl_vaults_rescan":
            subprocess.Popen(["/usr/bin/python3", "-u", "/home/opc/okx-paper-copy/hl_vault_monitor.py", "--scan-only"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return self._send(200, json.dumps({"ok": True, "message": "已触发后台金库扫描，约 30 秒后刷新"}, ensure_ascii=False))
        if p == "/api/hl_vault_swap":
            try:
                clen = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(min(clen, 16384)) if clen > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
            except Exception as e:
                return self._send(400, json.dumps({"ok": False, "error": f"invalid json: {e}"}, ensure_ascii=False))
            import sys as _sys
            if "/home/opc/okx-paper-copy" not in _sys.path:
                _sys.path.insert(0, "/home/opc/okx-paper-copy")
            import hl_vault_monitor
            sc, res = hl_vault_monitor.swap_vault_slot(body.get("code"), body.get("new_address"), body.get("new_name"))
            if res.get("ok"):
                subprocess.Popen(["/usr/bin/python3", "-u", "/home/opc/okx-paper-copy/hl_vault_monitor.py", "--update-only"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return self._send(sc, json.dumps(res, ensure_ascii=False))
        if p == "/api/hl_rescan":
            started, msg = _start_hl_rescan(100)
            return self._send(200 if started else 409, json.dumps({"ok": started, "message": msg}, ensure_ascii=False))
        if p == "/api/hl_action":
            try:
                clen = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(min(clen, 16384)) if clen > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
            except Exception as e:
                return self._send(400, json.dumps({"ok": False, "error": f"invalid json: {e}"}, ensure_ascii=False))
            import sys as _sys
            if "/home/opc/okx-paper-copy" not in _sys.path:
                _sys.path.insert(0, "/home/opc/okx-paper-copy")
            import hl_approval
            status_code, res = hl_approval.execute_action(
                "/home/opc/okx-paper-copy",
                body.get("action"),
                body.get("code"),
                remote_addr=str(self.client_address[0] if self.client_address else "unknown"),
                push_feishu=True,
            )
            return self._send(status_code, json.dumps(res, ensure_ascii=False))
        return self._send(404, '{"error":"not found"}')


if __name__ == "__main__":
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"okx-web dashboard on {BIND}:{PORT}", flush=True)
    srv.serve_forever()


