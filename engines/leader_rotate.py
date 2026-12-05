# -*- coding: utf-8 -*-
"""leader_rotate.py — OKX 交易员轮换闭环（参考 HF 模型评测的 5 件套）
   1. 历史榜单快照   scan_history.jsonl   （HF: 每次 eval 落档，可回溯）
   2. 多基准相对评估 multi-benchmark     （HF: 不是单一 leaderboard）
   3. 能力分档       tier S/A/B/C        （HF: 分类型给分，不混排）
   4. 退役复评       resurrection        （HF: 老模型在跑，定期复审）
   5. 零通过告警     dry_streak alert    （HF: 指标全烂时说明标准有问题）
只读 + 生成记录，不自动改服务（淘汰需人工确认，避免杀正在跑的仓）。
"""
import json, os, glob, sys, time, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
D = lambda *p: os.path.join(BASE, *p)

LIST_FILE    = "scan_history.jsonl"
STATE_FILE   = "rotate_state.json"
RETIRED_FILE = "retired_leaders.json"
SCAN_JSON    = "leader_scan.json"
LOG          = D("leader_rotate.log")

# ── 判据门限（分档用）──
T_S = dict(copyPnl=5000, calmar=3.0, dd=0.35, hist=20, pub_min=0.9)
T_A = dict(copyPnl=500, calmar=1.5, dd=0.55, hist=10, pub_min=0.6)
T_B = dict(copyPnl=0, calmar=0.9, dd=0.75, hist=5, pub_min=0.3)
DRY_STREAK_ALERT = 3   # 连续 3 次扫描 0 人通过 → 推「标准过严」

# 美股/指数/商品代币黑名单：闭市报价停滞 → 隐藏仓无法反推，且跟我们这边的行情源不同步
STOCK = ("NVDA", "TSLA", "AAPL", "MSFT", "MSTR", "COIN", "SOXL", "SPY", "QQQ", "IWM",
         "META", "AMZN", "GOOGL", "PLTR", "HOOD", "IBIT", "TSLL", "NFLX", "AMD", "INTC",
         "MU", "QCOM", "TSM", "ORCL", "CRCL", "SNDK", "MRVL", "ARM", "NBIS", "WDC", "GLW",
         "SAMSUNG", "SKHYNIX", "COAI", "CRWV", "SMCI", "SPCX")
RESURRECT_DAYS = 21    # 退役满 21 天可参与复评
MIN_PUB_FOR_ROTATE = 0.5  # 当前持仓公开率下限（否则重演 IS.K 那种盲仓空转）

# ── 候选人池宽度（用户 2026-12-03 要求：OKX 单人候选放宽到 6 位）──
L1_MIN_DAYS   = 90     # 第1层：带单天数下限（原 120）
L1_MIN_PNL    = 0.15   # 第1层：累计收益率下限（原 0.25）
WANT_CANDIDATES = 4    # 目标候选数（OKX 侧宁缺毋滥：先跑 3~4 位，不硬凑 6）
COPY_LEVER_CAP = 5     # 跟单端强制杠杆上限：带单员杠杆高于此值不跟（写进 service 的 MAX_LEVER）
# 放宽梯次：0=严格(live) 1=允许空仓等信号 2=允许低公开率 3=允许历史含股票代币
RELAX_LADDER = [
    dict(name="L0 严格", extra_pub=0.0, allow_empty=False, allow_stock=False),
    dict(name="L1 允许空仓等信号", extra_pub=0.0, allow_empty=True, allow_stock=False),
    dict(name="L2 允许空仓+股票(需100%公开)", extra_pub=0.0, allow_empty=True, allow_stock=True),
    dict(name="L3 允许股票(需100%公开)+空仓", extra_pub=0.0, allow_empty=True, allow_stock=True),
]


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def push_feishu(title, lines, color="blue"):
    """复用 rebalance.py 的推送实现；失败只记日志不影响主流程。"""
    try:
        import rebalance as R
        R.push_feishu(title, lines, color)
        return True
    except Exception as e:
        log("feishu push failed: %s" % e)
        return False


def jload(p, d=None):
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return d


def jsave(p, obj):
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def fetch(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# ── 2/3. 多基准 + 能力分档 ──────────────────────────────
def tier_of(r):
    """按 copyPnl/calmar/dd/hist/public_rate 五项打分，返回 (tier, score, flaws)"""
    cp = float(r.get("copyPnl") or 0)
    cal = float(r.get("calmar") or 0)
    dd = float(r.get("dd") or 0)          # 0-1
    hist = int(r.get("hist") or 0)
    pub = float(r.get("pub_rate") or 0)   # 0-1
    flaws = []
    # A（有条件）：copyPnl 只进 score，但补「高杠杆刷单」硬门槛：
    #   100x 占比 > 30% 或 微单(<200U) 占比 > 60%  → 直接判 C（Herzi 正是靠这条出局）
    hi_lev = float(r.get("hi_lev_ratio") or 0)     # 100x 笔数 / 总笔数
    micro = float(r.get("micro_ratio") or 0)       # 保证金<200U 笔数 / 总笔数
    if hi_lev > 0.30:
        flaws.append("100x占比%.0f%%>30%%" % (hi_lev * 100))
    if micro > 0.60:
        flaws.append("微单占比%.0f%%>60%%" % (micro * 100))
    if cal < T_B["calmar"]:
        flaws.append("calmar<0.9")
    if dd > T_B["dd"]:
        flaws.append("dd>75%")
    if hist < T_B["hist"]:
        flaws.append("hist<%d" % T_B["hist"])
    if pub < T_B["pub_min"]:
        flaws.append("公开率<30%")
    sh = r.get("stock_hits") or []
    # B 方案：股票代币不再一律排除；只有「含股票且当前仓未全公开」才记缺陷
    if sh and pub < 0.999:
        flaws.append("stock+隐藏:" + "/".join(sh[:3]))
    # 五维归一化打分（每维 20 分）
    s_cp = 20 * min(1.0, max(0.0, cp / T_S["copyPnl"]))
    s_ca = 20 * min(1.0, max(0.0, cal / T_S["calmar"]))
    s_dd = 20 * min(1.0, max(0.0, (T_B["dd"] - dd) / (T_B["dd"] - 0.0)))
    s_hi = 20 * min(1.0, max(0.0, hist / float(T_S["hist"])))
    s_pu = 20 * min(1.0, max(0.0, pub / max(T_S["pub_min"], 1e-6)))
    score = s_cp + s_ca + s_dd + s_hi + s_pu
    if cal >= T_S["calmar"] and dd <= T_S["dd"] and hist >= T_S["hist"] and pub >= T_S["pub_min"]:
        t = "S"
    elif cal >= T_A["calmar"] and dd <= T_A["dd"] and hist >= T_A["hist"] and pub >= T_A["pub_min"]:
        t = "A"
    elif not flaws:
        t = "B"
    else:
        t = "C"
    # 硬降级一：高杠杆刷单（100x>30% 或 微单>60%）→ 不论 calmar 多高都判 C
    _hard_lev = any(k.startswith("100x占比") or k.startswith("微单占比") for k in flaws)
    if _hard_lev:
        t = "C"
        score = min(score, 40.0)
    # 硬降级二：含股票代币 且 当前仓未全公开（此时才需反推，会踩收盘停牌）
    if sh and pub < 0.999:
        t = "C"
        score = min(score, 40.0)
    return t, round(score, 1), flaws


# ── 1. 榜单快照 → scan_history.jsonl ─────────────────
def snapshot_leaderboard():
    rows, page = [], 1
    while page <= 20:
        try:
            d = fetch("https://www.okx.com/api/v5/copytrading/public-lead-traders?instType=SWAP&page=%d" % page)
        except Exception as e:
            log("榜单 page %d 失败: %s" % (page, e)); break
        r = (d.get("data") or [{}])[0].get("ranks") or []
        if not r:
            break
        rows += r
        page += 1
    log("榜单快照 %d 人" % len(rows))
    return rows


def enrich(row):
    """补齐 copyPnl / own / 当前持仓公开率"""
    code = row.get("uniqueCode")
    out = dict(code=code, nick=row.get("nickName"), days=int(row.get("leadDays") or 0),
               pnl=float(row.get("pnlRatio") or 0), cop=int(row.get("copyTraderNum") or 0),
               dd=0.0, calmar=0.0, copyPnl=0.0, own=0.0, hist=0, pub_rate=0.0,
               cur=0, cur_hidden=0, source="live")
    ser = []
    for x in (row.get("pnlRatios") or []):
        try:
            ser.append((int(x["beginTs"]), float(x["pnlRatio"])))
        except Exception:
            pass
    ser.sort()
    vals = [v for _, v in ser]
    peak, mdd = -9e9, 0.0
    for v in vals:
        peak = max(peak, v)
        mdd = max(mdd, peak - v)
    out["dd"] = round(mdd, 4)
    out["calmar"] = round(out["pnl"] / max(mdd, 0.02), 2)
    # trade-data 卡
    try:
        d = fetch("https://www.okx.com/priapi/v5/ecotrade/public/trade-data?uniqueName=%s&latestNum=10&instType=SWAP" % code)
        t = {x.get("title"): x.get("value") for x in ((d.get("data") or [{}])[0].get("tails") or [])}
        out["own"] = float(t.get("Lead trader investment (USDT)") or 0)
        out["copyPnl"] = float(t.get("Current copy trader PnL (USDT)") or 0)
    except Exception:
        pass
    # 当前持仓公开率
    try:
        d = fetch("https://www.okx.com/api/v5/copytrading/public-current-subpositions?instType=SWAP&uniqueCode=%s" % code)
        arr = d.get("data") or []
        out["cur"] = len(arr)
        out["cur_hidden"] = sum(1 for p in arr if not (p.get("instId") or "").strip())
        out["pub_rate"] = round(1.0 - out["cur_hidden"] / float(len(arr)), 3) if arr else 0.0
        cur_insts = [(p.get("instId") or "").strip().upper() for p in arr if (p.get("instId") or "").strip()]
    except Exception:
        cur_insts = []
    # 历史笔数 + 历史币种（含美股代币则标记）
    hist_insts, stock_hits = [], []
    try:
        d = fetch("https://www.okx.com/api/v5/copytrading/public-subpositions-history?instType=SWAP&uniqueCode=%s&limit=20&page=1" % code)
        for it in (d.get("data") or []):
            ii = (it.get("instId") or "").strip().upper()
            if ii:
                hist_insts.append(ii)
        out["hist"] = len(d.get("data") or [])
        _rows = d.get("data") or []
        if _rows:
            _hi = sum(1 for x in _rows if float(x.get("lever") or 0) >= 100)
            _mi = sum(1 for x in _rows if float(x.get("margin") or 0) < 200)
            out["hi_lev_ratio"] = round(_hi / float(len(_rows)), 3)
            out["micro_ratio"] = round(_mi / float(len(_rows)), 3)
    except Exception:
        pass
    cur_insts = locals().get("cur_insts") or []
    for ii in set(hist_insts + cur_insts):
        base = ii.split("-")[0]
        if base in STOCK:
            stock_hits.append(base)
    out["stock_hits"] = sorted(set(stock_hits))
    out["stock_ratio"] = round(len(stock_hits) / float(max(len(set(hist_insts + cur_insts)), 1)), 3)
    return out


def build_pool():
    rows = snapshot_leaderboard()
    cand = [r for r in rows
            if int(r.get("leadDays") or 0) >= L1_MIN_DAYS and float(r.get("pnlRatio") or 0) >= L1_MIN_PNL]
    log("第1层通过 %d 人" % len(cand))
    out = []
    for r in cand:
        e = enrich(r)
        t, score, flaws = tier_of(e)
        e["tier"], e["score"], e["flaws"] = t, score, flaws
        out.append(e)
    out.sort(key=lambda x: ({"S": 0, "A": 1, "B": 2, "C": 3}[x["tier"]], -x["score"]))
    return out


# ── 4. 退役复评 ────────────────────────────────────
def resurrection(pool, retired):
    out = []
    byc = {x["code"]: x for x in pool}
    for code in retired:
        if code in byc:
            e = byc[code]
            if e["tier"] in ("S", "A", "B") and e["pub_rate"] >= MIN_PUB_FOR_ROTATE:
                out.append(e)
    return out


# ── 5. 零通过 streak ───────────────────────────────
def dry_streak():
    """读 scan_history.jsonl 尾部，数连续多少次 viable==0"""
    if not os.path.exists(D(LIST_FILE)):
        return 0
    n = 0
    for ln in reversed(open(D(LIST_FILE)).read().strip().split("\n")):
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
        except Exception:
            continue
        if rec.get("viable", 0) > 0:
            break
        n += 1
    return n


def pick_candidates(pool, want=None, exclude=None):
    """阶梯放宽，凑够 want 位候选。返回 (list, 阶梯名)。
       严格档永远先跑；不足才降级，且每档都排除已跟/已退役的 code。"""
    want = want or WANT_CANDIDATES
    exclude = set(exclude or [])
    for step in RELAX_LADDER:
        min_pub = max(0.0, MIN_PUB_FOR_ROTATE + step["extra_pub"])
        out = []
        for e in pool:
            if e["code"] in exclude:
                continue
            if e["tier"] not in ("S", "A", "B"):
                continue
            if e["pub_rate"] < min_pub:
                continue
            if not step["allow_empty"] and e["cur"] <= 0:
                continue
            if not step["allow_stock"] and (e.get("stock_hits") or []) and e["pub_rate"] < 0.999:
                continue
            out.append(e)
        if len(out) >= want or step is RELAX_LADDER[-1]:
            return out[:want], step["name"]
    return [], "NONE"


def main():
    retired = jload(D(RETIRED_FILE), []) or []
    pool = build_pool()
    # 已在跑的账本（不重复推荐）
    running = set()
    for fp in glob.glob(D("state_*.json")):
        bn = os.path.basename(fp)
        if bn.startswith("state_HL_") or ".pre-" in bn or ".bak" in bn or ".retired" in bn:
            continue
        try:
            running.add(json.load(open(fp)).get("leader_code"))
        except Exception:
            pass
    try:
        running.add(json.load(open(D("state.json"))).get("leader_code"))
    except Exception:
        pass
    running.discard(None)
    # viable = 有实时公开持仓 且 tier<=B 且公开率>=50%
    viable, ladder_used = pick_candidates(pool, exclude=running)
    snap = dict(ts=time.strftime("%Y-%m-%d %H:%M:%S"), total=len(pool),
                tier_count={t: sum(1 for e in pool if e["tier"] == t) for t in "SABC"},
                viable=len(viable), ladder=ladder_used, want=WANT_CANDIDATES,
                running=sorted(running), retired=len(retired),
                top=[{k: e[k] for k in ("code", "nick", "tier", "score", "calmar", "dd", "copyPnl", "pub_rate", "cur")} for e in pool[:12]],
                viable_list=[{k: e[k] for k in ("code", "nick", "tier", "score", "calmar", "dd", "copyPnl", "pub_rate", "cur", "hist")} for e in viable[:5]])
    with open(D(LIST_FILE), "a") as f:
        f.write(json.dumps(snap, ensure_ascii=False) + "\n")
    streak = dry_streak()
    snap["dry_streak"] = streak
    res = resurrection(pool, retired)
    snap["resurrect"] = [{k: e[k] for k in ("code", "nick", "tier", "score", "pub_rate", "cur")} for e in res[:5]]
    jsave(D(STATE_FILE), snap)
    log("tier S/A/B/C = %s | viable=%d/%d (档位 %s) | dry_streak=%d | resurrect=%d" % (
        "/".join(str(snap["tier_count"][t]) for t in "SABC"), len(viable), WANT_CANDIDATES,
        ladder_used, streak, len(res)))
    if viable:
        for e in viable[:5]:
            log("  [%s %5.1f] %-22s calmar %5.2f  dd %4.1f%%  copyPnl %+9.1f  公开率 %3.0f%%  持仓 %d" % (
                e["tier"], e["score"], (e["nick"] or "")[:22], e["calmar"], e["dd"] * 100,
                e["copyPnl"], e["pub_rate"] * 100, e["cur"]))
    else:
        log("  (无可用候选 —— 四档全放宽后仍不足)")
    for e in res:
        log("  ♻️ 复评可回收 [%s] %s copyPnl %+.1f 公开率 %.0f%%" % (e["tier"], e["nick"], e["copyPnl"], e["pub_rate"] * 100))
    if streak >= DRY_STREAK_ALERT:
        log("⚠️ 连续 %d 次扫描无可用候选 —— 筛选标准可能过严，建议放宽 copyPnl/calmar" % streak)

    # ── 飞书卡片（追加到每日体检之后，不单独刷屏）──
    tc = snap["tier_count"]
    lines = ["**扫描**：%d 人 → 第1层 %d 人 → tier `S%d/A%d/B%d/C%d`" % (
        snap["total"], snap["total"], tc["S"], tc["A"], tc["B"], tc["C"]),
        "**目标候选**：%d 位（宁缺毋滥）｜当前档位 `%s`" % (WANT_CANDIDATES, ladder_used),
        "**已在跑**：%d 本" % len(running), ""]
    if viable:
        lines.append("**可用候选**")
        for e in viable:
            lines.append("`%s` %-20s Calmar `%.2f` 回撤 `%.1f%%` copyPnl `%+.0f` 公开率 `%.0f%%` 持仓 `%d`" % (
                e["tier"], (e["nick"] or "")[:20], e["calmar"], e["dd"] * 100,
                e["copyPnl"], e["pub_rate"] * 100, e["cur"]))
    else:
        lines.append("**可用候选**：无（阶梯全放宽后仍不足）")
    if res:
        lines.append("")
        lines.append("**♻️ 退役复评可回收**")
        for e in res[:3]:
            lines.append("`%s` %-20s copyPnl `%+.0f` 公开率 `%.0f%%`" % (
                e["tier"], (e["nick"] or "")[:20], e["copyPnl"], e["pub_rate"] * 100))
    if streak >= DRY_STREAK_ALERT:
        lines.append("")
        lines.append("⚠️ **连续 %d 次无可用候选** —— OKX 侧隐藏仓/高杠杆刷榜占比高，建议维持现有本数而非硬凑" % streak)
    lines.append("")
    lines.append("_回复「跟 <交易员>」或「执行淘汰 <交易员>」；本脚本不自动改服务。_")
    push_feishu("🔄 交易员轮换扫描", lines, "orange" if (not viable or streak >= DRY_STREAK_ALERT) else "green")
    return snap


if __name__ == "__main__":
    s = main()
    print(json.dumps(s, ensure_ascii=False, indent=2)[:1800])
