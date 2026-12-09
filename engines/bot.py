#!/usr/bin/env python3
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta

try:
    from hook_unmask import attach_inst_ids   # 反推服务：只读 unmask.json
except Exception:
    attach_inst_ids = None

LEADER_CODE = os.environ.get("LEADER_CODE", "B74FC756C8EE894B")
LEADER_NAME = os.environ.get("LEADER_NAME", "0xleek.eth")
INITIAL_CAPITAL = float(os.environ.get("INITIAL_CAPITAL", "1000.0"))
MAX_GROSS_EXPOSURE = float(os.environ.get("MAX_GROSS_EXPOSURE", "3.0"))
# 模拟真实交易所的强平：保证金率（浮亏/保证金 的反向）触顶即砍仓
LIQ_LOSS_RATIO = float(os.environ.get("LIQ_LOSS_RATIO", "0.90"))
STOP_LOSS_RATIO = float(os.environ.get("STOP_LOSS_RATIO", "0.20"))   # 浮亏达保证金 20% -> 主动止损平仓
MAX_LEVER = float(os.environ.get("MAX_LEVER", "20"))   # 杠杆上限（默认 20，2026-12-10 由 0=不限收紧）；超出直接拒绝开仓
STOP_LOSS_PRICE_PCT = float(os.environ.get("STOP_LOSS_PRICE_PCT", "0.05"))   # 币价反向百分比止损（默认 5%，2026-12-10 起为主口径；0=关闭；hidden 仓豁免）
_stop_price_cache = {}
LIQ_FEE_RATE = float(os.environ.get("LIQ_FEE_RATE", "0.00125"))    # 强平罚息（真实约 0.125% 名义）
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "30"))
FEISHU_WEBHOOK = os.environ.get("FEISHU_WEBHOOK", "").strip()
REPORT_HOURS_CST = [9, 21]
TAKER_FEE_RATE = 0.0005

MISSED_KEEP_DAYS = int(os.environ.get("MISSED_KEEP_DAYS", "7"))


def missed_write(rec):
    """按日切分的 missed 日志：同一 subPosId 同一天只记一次，自动清理超过 MISSED_KEEP_DAYS 天的文件。"""
    day = (rec.get("ts") or "")[:10] or time.strftime("%Y-%m-%d")
    path = os.path.join(BASE_DIR, "missed-%s.jsonl" % day)
    key = str(rec.get("subPosId") or "")
    seen = _MISSED_SEEN.setdefault(day, set())
    if key and key in seen:
        return False
    if key:
        seen.add(key)
    with open(path, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    # 每写一次顺便清理过期文件（成本极低）
    try:
        cutoff = time.time() - MISSED_KEEP_DAYS * 86400
        for fn in os.listdir(BASE_DIR):
            if fn.startswith("missed-") and fn.endswith(".jsonl"):
                fp = os.path.join(BASE_DIR, fn)
                if os.path.getmtime(fp) < cutoff:
                    os.remove(fp)
                    _MISSED_SEEN.pop(fn[7:17], None)
    except Exception:
        pass
    return True


_MISSED_SEEN = {}

SLIPPAGE_RATE = 0.0005

# === Funding fee model (added 2026-12-10) ===
# Settles REAL historical funding rates at each 8h boundary (00/08/16 UTC).
# Booked as a realized cash flow at settlement time (how exchanges book it):
# cash_balance and total_realized_pnl move immediately, the cumulative amount
# is kept in pos["funding_paid"], and a FUNDING record goes to the trades log.
# If a historical rate cannot be fetched, last_funding_ts is NOT advanced and
# a throttled warning is logged -- funding is never estimated.
FUNDING_INTERVAL_MS = 8 * 3600 * 1000
_FUNDING_WARN_AT = {}


def _funding_warn(msg):
    _now = int(time.time() * 1000)
    if _now - _FUNDING_WARN_AT.get(msg, 0) >= 600000:
        _FUNDING_WARN_AT[msg] = _now
        print("[%s] funding warn: %s" % (now_iso(), msg), flush=True)


def _funding_rates(inst_id, start_ms, end_ms):
    """Return {funding_ts_ms: rate} from OKX funding-rate-history, or None."""
    try:
        d = fetch_json("https://www.okx.com/api/v5/public/funding-rate-history?instId=%s&limit=100" % inst_id, timeout=10)
        if d.get("code") != "0":
            return None
        out = {}
        for it in d.get("data") or []:
            try:
                ts = int(it.get("fundingTime") or 0)
                rv = it.get("realizedRate")
                if rv in (None, ""):
                    rv = it.get("fundingRate")
                if ts:
                    out[ts] = float(rv)
            except Exception:
                continue
        return out if out else None
    except Exception:
        return None


def _settle_funding(state):
    now_ms = int(time.time() * 1000)
    cache = {}
    for _k, _pos in list(state.get("open_positions", {}).items()):
        if _pos.get("hidden"):
            continue
        if "last_funding_ts" not in _pos:
            _pos["last_funding_ts"] = now_ms
            _pos.setdefault("funding_paid", 0.0)
            continue
        _last = int(_pos.get("last_funding_ts") or now_ms)
        _b = (_last // FUNDING_INTERVAL_MS + 1) * FUNDING_INTERVAL_MS
        if _b > now_ms:
            continue
        _sym = _pos.get("inst_id")
        if not _sym:
            continue
        if _sym not in cache:
            cache[_sym] = _funding_rates(_sym, _last, now_ms)
        _rates = cache[_sym]
        if not _rates:
            _funding_warn("no funding rates for %s; settlement deferred" % _sym)
            continue
        _norm = {}
        for _ts, _r in _rates.items():
            _bb = (int(_ts) // FUNDING_INTERVAL_MS) * FUNDING_INTERVAL_MS
            _norm[_bb if int(_ts) - _bb <= 300000 else int(_ts)] = _r
        while _b <= now_ms:
            _rate = _norm.get(_b)
            if _rate is None:
                _funding_warn("missing funding rate %s @ %d; settlement deferred" % (_sym, _b))
                break
            _notional = float(_pos.get("notional") or 0.0)
            _cost = _notional * _rate if _pos.get("side") == "long" else -_notional * _rate
            _pos["funding_paid"] = round(float(_pos.get("funding_paid") or 0.0) + _cost, 6)
            _pos["last_funding_ts"] = _b
            state["cash_balance"] = round(float(state["cash_balance"]) - _cost, 4)
            state["total_realized_pnl"] = round(float(state.get("total_realized_pnl") or 0.0) - _cost, 4)
            state["total_funding"] = round(float(state.get("total_funding") or 0.0) + _cost, 6)
            append_trade({
                "event": "FUNDING", "ts": now_iso(), "sub_id": _k, "subPosId": _k,
                "inst_id": _pos.get("inst_id"), "side": _pos.get("side"),
                "rate": _rate, "amount": round(_cost, 6),
                "notional": round(_notional, 4), "funding_ts": _b,
            })
            print("[%s] FUNDING %s %s rate=%.6f cost=%+.4fU" % (
                now_iso(), _pos.get("inst_id"), _pos.get("side"), _rate, _cost), flush=True)
            _b += FUNDING_INTERVAL_MS


BASE_DIR = "/home/opc/okx-paper-copy"
# 多交易员并行：LEADER_CODE 为主账本时沿用原名，其余按代码分文件（2026-11-30）
_MAIN_CODE = "B74FC756C8EE894B"
if LEADER_CODE == _MAIN_CODE:
    STATE_FILE = os.path.join(BASE_DIR, "state.json")
    TRADES_FILE = os.path.join(BASE_DIR, "trades.jsonl")
else:
    STATE_FILE = os.path.join(BASE_DIR, "state_%s.json" % LEADER_CODE)
    TRADES_FILE = os.path.join(BASE_DIR, "trades_%s.jsonl" % LEADER_CODE)
CST = timezone(timedelta(hours=8))


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_cst_str():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST")


def fetch_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def send_feishu(title, color, lines):
    if not FEISHU_WEBHOOK:
        return False
    payload = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": color,
            },
            "elements": [
                {"tag": "markdown", "content": "\n".join(lines)}
            ],
        },
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        FEISHU_WEBHOOK,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            resp = json.loads(r.read().decode())
            ok = resp.get("code") == 0 or resp.get("StatusCode") == 0
            print("[%s] FEISHU push ok=%s resp=%s" % (now_iso(), ok, resp), flush=True)
            return ok
    except Exception as e:
        print("[%s] FEISHU push ERR: %s" % (now_iso(), e), flush=True)
        return False


def get_leader_positions():
    url = "https://www.okx.com/api/v5/copytrading/public-current-subpositions?instType=SWAP&uniqueCode=%s" % LEADER_CODE
    d = fetch_json(url)
    if d.get("code") != "0":
        raise RuntimeError("OKX API error: %s" % d)
    return d.get("data") or []


def get_leader_history(limit=20):
    url = "https://www.okx.com/api/v5/copytrading/public-subpositions-history?instType=SWAP&uniqueCode=%s&limit=%d" % (LEADER_CODE, limit)
    d = fetch_json(url)
    return d.get("data") or []


def get_leader_invest():
    url = "https://www.okx.com/api/v5/copytrading/public-stats?instType=SWAP&uniqueCode=%s&lastDays=3" % LEADER_CODE
    d = fetch_json(url)
    arr = d.get("data") or []
    if arr and float(arr[0].get("investAmt") or 0) > 0:
        return float(arr[0]["investAmt"])
    return 159712.0


def get_mark_price(inst_id):
    url = "https://www.okx.com/api/v5/market/ticker?instId=%s" % inst_id
    d = fetch_json(url)
    arr = d.get("data") or []
    if not arr:
        raise RuntimeError("No ticker for %s" % inst_id)
    return float(arr[0]["last"])


OBSERVATION_DAYS = 7
OBSERVATION_MULT = 0.5


def _obs_until_iso():
    return datetime.fromtimestamp(time.time() + OBSERVATION_DAYS * 86400, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _observation_factor(state):
    # Books created after 2026-12-10 run their first OBSERVATION_DAYS at
    # OBSERVATION_MULT sizing, then automatically return to full size.
    # Pre-existing states carry no observation_until: never throttled
    # retroactively. The deadline lives in state, so it is visible on the panel.
    ou = state.get("observation_until")
    if ou and now_iso() < ou:
        return OBSERVATION_MULT
    return 1.0

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            s = json.load(f)
        s.setdefault("last_report_slot", "")
        return s
    return {
        "leader_code": LEADER_CODE,
        "leader_name": LEADER_NAME,
        "started_at": now_iso(),
        "observation_until": _obs_until_iso(),
        "initial_capital": INITIAL_CAPITAL,
        "cash_balance": INITIAL_CAPITAL,
        "peak_equity": INITIAL_CAPITAL,
        "max_drawdown_pct": 0.0,
        "total_realized_pnl": 0.0,
        "total_fees": 0.0,
        "wins": 0,
        "losses": 0,
        "open_positions": {},
        "last_poll_at": None,
        "last_equity": INITIAL_CAPITAL,
        "last_error": None,
        "last_report_slot": "",
    }


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def append_trade(record):
    with open(TRADES_FILE, "a") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def compute_upl(pos, cur_px):
    entry = pos["entry_px"]
    notional = pos["notional"]
    if pos["side"] == "long":
        return notional * (cur_px - entry) / entry
    return notional * (entry - cur_px) / entry


def send_progress_card(state, title_prefix="OKX 模拟盘进度播报"):
    init = state["initial_capital"]
    eq = state["last_equity"]
    roi = (eq - init) / init * 100.0
    lines = [
        "**跟踪交易员**：%s (`%s`)" % (state["leader_name"], state["leader_code"]),
        "**当前权益**：`%.2f U`（初始 `%.0f U`，收益率 **%+.2f%%**）" % (eq, init, roi),
        "**已实现盈亏**：`%+.2f U` ｜ **累计手续费**：`%.2f U` ｜ **最大回撤**：`%.2f%%`" % (
            state["total_realized_pnl"], state["total_fees"], state["max_drawdown_pct"]
        ),
        "**平仓战绩**：%d 盈 / %d 亏 ｜ **当前持仓**：%d 笔" % (
            state["wins"], state["losses"], len(state["open_positions"])
        ),
    ]
    for p in state["open_positions"].values():
        label = p["inst_id"] if p["inst_id"] else "隐藏币种"
        lines.append("• `%s` %s %.0fx｜保证金 `%.2f U`｜浮盈 `%+.2f U` (`%+.2f%%`)" % (
            label, p["side"], p["lever"], p["margin"], p["last_upl"],
            (p["last_upl"] / p["margin"] * 100.0) if p["margin"] > 0 else 0.0
        ))
    lines.append("⏱ %s" % now_cst_str())
    color = "green" if roi >= 0 else "red"
    return send_feishu("%s · %s" % (title_prefix, state["leader_name"]), color, lines)



def _mom_size_mult(code):
    try:
        p = json.load(open("/home/opc/okx-paper-copy/okx_pool.json", "r", encoding="utf-8"))
        for sl in p.get("slots") or []:
            if sl.get("leader_code") == code and sl.get("status") == "ACTIVE":
                m = float(sl.get("effective_mult") or 1.0)
                return max(0.25, min(m, 1.5))
    except Exception:
        pass
    return 1.0

def step(state):
    leader_pos_list = get_leader_positions()
    leader_map = {p["subPosId"]: p for p in leader_pos_list if p.get("subPosId")}
    open_map = state["open_positions"]
    if attach_inst_ids is not None:
        try:
            attach_inst_ids(open_map)
        except Exception:
            pass

    # -1. 先用本轮最新行情刷新所有在途持仓的 last_upl，确保强平与硬止损不滞后一轮
    for _sid, _p in open_map.items():
        if _p.get("hidden"):
            _lp = leader_map.get(_sid)
            if _lp and _lp.get("uplRatio") not in (None, ""):
                _lr = float(_lp["uplRatio"])
                _base = float(_p.get("upl_baseline") or 0.0)
                _p["upl_ratio"] = _lr
                _p["last_upl"] = round(_p["margin"] * (_lr - _base), 4)
        elif _p.get("inst_id"):
            try:
                _cpx = get_mark_price(_p["inst_id"])
                _p["last_px"] = _cpx
                _p["last_upl"] = round(compute_upl(_p, _cpx), 4)
            except Exception:
                pass

    # 0. 模拟强平（真实交易所行为：浮亏吃掉保证金 90% 即被砍，不会让你扛到负净值）
    for sub_id in list(open_map.keys()):
        _pos = open_map.get(sub_id)
        if not _pos or _pos.get("margin", 0) <= 0:
            continue
        if _pos.get("leader_mgn_mode") == "cross":
            continue  # cross-margin leader: no per-position liquidation; equity breaker governs (2026-12-10)
        _loss = -float(_pos.get("last_upl") or 0.0)
        if _loss < _pos["margin"] * LIQ_LOSS_RATIO:
            continue
        open_map.pop(sub_id)
        _inst = _pos.get("inst_id") or "隐藏币种"
        # 强平口径：亏掉 (LIQ_LOSS_RATIO × 保证金) + 强平罚息
        _gross = -_pos["margin"] * LIQ_LOSS_RATIO
        _liq_fee = _pos["notional"] * LIQ_FEE_RATE
        _net = _gross - _liq_fee - _pos["open_fee"]
        state["cash_balance"] += _pos["margin"] + _gross - _liq_fee
        state["total_realized_pnl"] += _net
        state["total_fees"] += _liq_fee
        state["losses"] += 1
        append_trade({
            "event": "LIQUIDATED", "sub_id": sub_id, "inst_id": _inst,
            "side": _pos["side"], "lever": _pos["lever"],
            "margin": round(_pos["margin"], 4), "notional": round(_pos["notional"], 4),
            "entry_px": _pos.get("entry_px", 0), "liq_px": round(_pos.get("last_px") or 0, 6),
            "net_pnl": round(_net, 4),
            "roi_on_margin_pct": round((_net / _pos["margin"]) * 100.0, 2) if _pos["margin"] else 0.0,
            "opened_at": _pos["opened_at"], "closed_at": now_iso(),
        })
        print("[%s] LIQUIDATED %s %s net_pnl=%+.2fU (浮亏 %.0f%% 保证金) balance=%.2fU" % (
            now_iso(), _inst, _pos["side"], _net, LIQ_LOSS_RATIO * 100, state["cash_balance"]), flush=True)
        send_feishu(
            "💀 模拟强平 · %s %s" % (_inst.replace("-USDT-SWAP", ""), _pos["side"].upper()),
            "red",
            [
                "**交易员**：%s" % state["leader_name"],
                "**合约 / 杠杆**：`%s` %s %.0fx" % (_inst, _pos["side"], _pos["lever"]),
                "**触发线**：浮亏达保证金 `%.0f%%`（真实交易所同等口径）" % (LIQ_LOSS_RATIO * 100),
                "**强平亏损**：**%+.2f U**（含罚息 %.2f U）" % (_net, _liq_fee),
                "**当前现金**：`%.2f U` ｜ **战绩**：%d 盈 / %d 亏" % (
                    state["cash_balance"], state["wins"], state["losses"]),
                "⏱ %s" % now_cst_str(),
            ],
        )

    # 0. Funding settlement (real historical rates only; never estimated)
    _settle_funding(state)

    # 0.5 主动止损：浮亏达保证金的 STOP_LOSS_RATIO -> 主动平掉（仍在带单员持仓中也平）
    for sub_id in list(open_map.keys()):
        _pos = open_map.get(sub_id)
        if not _pos or _pos.get("_stopped"):
            continue
        # 3a) 币价反向百分比止损（与杠杆无关，真正可执行的价位口径）
        if STOP_LOSS_PRICE_PCT > 0 and not _pos.get("hidden"):  # hidden: entry is leader cost (display only); price-stop vs leader cost would misfire+loop; hidden risk via uplRatio guards
            _ent = float(_pos.get("entry_px") or 0)
            _cur = float(_pos.get("last_px") or _pos.get("cur_px") or 0)
            if _cur <= 0:
                try:
                    _cur = float(get_mark_price(_pos.get("inst_id") or ""))
                except Exception:
                    _cur = 0.0
            if _ent > 0 and _cur > 0:
                _adv = (_ent - _cur) / _ent if _pos["side"] == "long" else (_cur - _ent) / _ent
                if _adv >= STOP_LOSS_PRICE_PCT:
                    _inst0 = _pos.get("inst_id") or "隐藏币种"
                    _close_fee0 = _pos["notional"] * TAKER_FEE_RATE
                    _net0 = _pos["last_upl"] - _close_fee0 - _pos["open_fee"]
                    state["cash_balance"] += _pos["margin"] + _pos["last_upl"] - _close_fee0
                    state["total_realized_pnl"] += _net0
                    state["total_fees"] += _close_fee0
                    if _net0 >= 0: state["wins"] += 1
                    else: state["losses"] += 1
                    open_map.pop(sub_id, None)
                    state.setdefault("closed", []).append({
                        "subPosId": sub_id, "inst_id": _inst0, "side": _pos["side"],
                        "lever": _pos["lever"], "margin": round(_pos["margin"], 4),
                        "net_pnl": round(_net0, 4), "event": "PRICE_STOP", "closed_at": now_iso(),
                    })
                    append_trade({"event": "PRICE_STOP", "subPosId": sub_id, "sub_id": sub_id,
                                  "inst_id": _inst0, "side": _pos["side"], "lever": _pos["lever"],
                                  "margin": round(_pos["margin"], 4), "entry_px": _ent, "close_px": round(_cur, 8),
                                  "net_pnl": round(_net0, 4), "reason": "币价反向 %.2f%%" % (STOP_LOSS_PRICE_PCT * 100),
                                  "ts": now_iso()})
                    print("[%s] PRICE_STOP %s 币价反向 %.3f%% >= %.3f%% net=%+.4f" % (
                        now_iso(), sub_id, _adv * 100, STOP_LOSS_PRICE_PCT * 100, _net0), flush=True)
                    send_feishu("⛔ 币价止损 · %s %s" % (_inst0.replace("-USDT-SWAP", ""), _pos["side"].upper()), "red", [
                        "**币价反向**：`%.2f%%`（阈值 %.2f%%）" % (_adv * 100, STOP_LOSS_PRICE_PCT * 100),
                        "**入场/现价**：`%s` → `%s`" % (_ent, round(_cur, 8)),
                        "**净盈亏**：`%+.2f U`" % _net0])
                    continue
        if _pos.get("leader_mgn_mode") == "cross":
            continue  # cross-margin leader: margin-ratio stop n/a; price stop above + equity breaker govern (2026-12-10)
        _loss = -float(_pos.get("last_upl") or 0.0)
        if _loss < _pos["margin"] * STOP_LOSS_RATIO:
            continue
        _inst = _pos.get("inst_id") or "隐藏币种"
        _close_fee = _pos["notional"] * TAKER_FEE_RATE
        _net = _pos["last_upl"] - _close_fee - _pos["open_fee"]
        state["cash_balance"] += _pos["margin"] + _pos["last_upl"] - _close_fee
        state["total_realized_pnl"] += _net
        state["total_fees"] += _close_fee
        if _net >= 0:
            state["wins"] += 1
        else:
            state["losses"] += 1
        open_map.pop(sub_id, None)
        state.setdefault("closed", []).append({
            "subPosId": sub_id, "inst_id": _inst, "side": _pos["side"],
            "lever": _pos["lever"], "margin": round(_pos["margin"], 4),
            "net_pnl": round(_net, 4), "event": "STOP_LOSS", "closed_at": now_iso(),
        })
        rec = {"event": "STOP_LOSS", "subPosId": sub_id, "sub_id": sub_id,
               "inst_id": _inst, "side": _pos["side"], "lever": _pos["lever"],
               "margin": round(_pos["margin"], 4), "notional": round(_pos["notional"], 4),
               "entry_px": _pos.get("entry_px", 0), "close_px": 0,
               "net_pnl": round(_net, 4), "roi_on_margin_pct": round((_net / _pos["margin"]) * 100, 2),
               "reason": "浮亏达保证金 %.0f%%" % (STOP_LOSS_RATIO * 100), "ts": now_iso()}
        append_trade(rec)
        print("[%s] STOP_LOSS %s 浮亏 %.2f >= 保证金 %.0f%%，已主动平仓，净 %+.2f" % (
            now_iso(), sub_id, -_pos["last_upl"], STOP_LOSS_RATIO * 100, _net), flush=True)
        send_feishu("⛔ 主动止损 · %s %s" % (_inst.replace("-USDT-SWAP", ""), _pos["side"].upper()), "red", [
            "**交易员**：%s" % state["leader_name"],
            "**合约 / 杠杆**：`%s` %s %.0fx" % (_inst, _pos["side"], _pos["lever"]),
            "**触发线**：浮亏达保证金 `%.0f%%`" % (STOP_LOSS_RATIO * 100),
            "**本笔净亏**：**%+.2f U**（保证金 %.2f U，占 %.1f%%）" % (_net, _pos["margin"], -_net / _pos["margin"] * 100),
            "**当前现金**：`%.2f U` ｜ **战绩**：%d 盈 / %d 亏" % (state["cash_balance"], state["wins"], state["losses"]),
            "⏱ %s" % now_cst_str(),
        ])

    # 1. Close disappeared positions (fetch price FIRST, pop ONLY when settling so timeout never loses margin)
    for sub_id in list(open_map.keys()):
        if sub_id not in leader_map:
            pos = open_map.get(sub_id)
            if not pos:
                continue
            inst_id = pos.get("inst_id") or ""
            close_px = 0.0
            if pos.get("hidden"):
                # Look up exact realized pnlRatio & instId from history; subtract upl_baseline to avoid counting pre-copy PnL
                gross_pnl = pos.get("last_upl", 0.0)
                _base_r = float(pos.get("upl_baseline") or 0.0)
                try:
                    for h in get_leader_history(20):
                        if h.get("subPosId") == sub_id:
                            inst_id = h.get("instId") or inst_id
                            pr = float(h.get("pnlRatio") or 0.0)
                            gross_pnl = pos["margin"] * (pr - _base_r)
                            close_px = float(h.get("closeAvgPx") or 0.0)
                            break
                except Exception:
                    pass
                # Deduct round-trip slippage estimate
                gross_pnl -= pos["notional"] * SLIPPAGE_RATE * 2
            else:
                mkt_px = get_mark_price(inst_id)
                close_px = mkt_px * (1 - SLIPPAGE_RATE) if pos["side"] == "long" else mkt_px * (1 + SLIPPAGE_RATE)
                gross_pnl = compute_upl(pos, close_px)

            # === 幂等闸门：同一个 subPosId 只允许结算一次 ===
            _done = {c.get("subPosId") or c.get("sub_id") for c in (state.get("closed") or [])}
            if sub_id in _done:
                open_map.pop(sub_id, None)
                print("[%s] SKIP 重复结算 %s（已在 closed 中）" % (now_iso(), sub_id), flush=True)
                continue
            open_map.pop(sub_id, None)
            close_fee = pos["notional"] * TAKER_FEE_RATE
            net_pnl = gross_pnl - close_fee - pos["open_fee"]
            state["cash_balance"] += pos["margin"] + gross_pnl - close_fee
            state["total_realized_pnl"] += net_pnl
            state["total_fees"] += close_fee
            if net_pnl >= 0:
                state["wins"] += 1
            else:
                state["losses"] += 1
            roi_m = (net_pnl / pos["margin"]) * 100.0 if pos["margin"] > 0 else 0.0
            label = inst_id if inst_id else "隐藏币种"
            rec = {
                "event": "CLOSE",
                "subPosId": sub_id,
                "sub_id": sub_id,
                "inst_id": label,
                "side": pos["side"],
                "lever": pos["lever"],
                "margin": round(pos["margin"], 4),
                "notional": round(pos["notional"], 4),
                "entry_px": pos.get("entry_px", 0),
                "close_px": round(close_px, 6),
                "net_pnl": round(net_pnl, 4),
                "roi_on_margin_pct": round(roi_m, 2),
                "opened_at": pos["opened_at"],
                "closed_at": now_iso(),
            }
            append_trade(rec)

            # 记入 closed，供幂等闸门与对账使用
            state.setdefault("closed", []).append({
                "subPosId": sub_id, "inst_id": label, "side": pos["side"],
                "lever": pos["lever"], "margin": round(pos["margin"], 4),
                "net_pnl": round(net_pnl, 4), "event": "CLOSE", "closed_at": now_iso(),
            })
            print("[%s] CLOSE %s %s net_pnl=%+.2fU balance=%.2fU" % (
                now_iso(), label, pos["side"], net_pnl, state["cash_balance"]
            ), flush=True)
            send_feishu(
                "模拟盘平仓 · %s %s" % (label.replace("-USDT-SWAP", ""), pos["side"].upper()),
                "green" if net_pnl >= 0 else "red",
                [
                    "**交易员**：%s" % state["leader_name"],
                    "**合约 / 杠杆**：`%s` %s %.0fx" % (label, pos["side"], pos["lever"]),
                    "**单笔净盈亏**：**%+.2f U**（保证金收益率 `%+.1f%%`）" % (net_pnl, roi_m),
                    "**当前现金**：`%.2f U` ｜ **累计战绩**：%d 盈 / %d 亏" % (
                        state["cash_balance"], state["wins"], state["losses"]
                    ),
                    "⏱ %s" % now_cst_str(),
                ],
            )

    # 1.9 首轮存量基线过滤：仅对全新上岗账本忽略全部存量旧仓（不惊动已在跑的老账本）
    _ignored_base = set(state.get("ignored_baseline") or [])
    if not state.get("baseline_initialized"):
        if not open_map and not state.get("last_poll_at"):
            for _sid in leader_map.keys():
                _ignored_base.add(_sid)
        state["baseline_initialized"] = True
    _ignored_base = {k for k in _ignored_base if k in leader_map}
    state["ignored_baseline"] = sorted(_ignored_base)

    # 2. Open new positions
    leader_invest = None
    _closed_ids = {c.get("subPosId") or c.get("sub_id") for c in (state.get("closed") or [])}
    # 按保证金从大到小开仓：敞口额度优先给带单员的大仓，避免字典顺序抢走额度
    for sub_id, lp in ([] if state.get("halted") else sorted(leader_map.items(),
                             key=lambda kv: -float(kv[1].get("margin") or 0))):
        if sub_id not in open_map and sub_id not in _closed_ids and sub_id not in _ignored_base:
            if leader_invest is None:
                leader_invest = get_leader_invest()
            inst_id = (lp.get("instId") or "").strip()
            hidden = (inst_id == "")
            side = lp.get("posSide") or "long"
            lever = float(lp.get("lever") or 10)
            if MAX_LEVER > 0 and lever > MAX_LEVER:
                missed_write({"event": "SKIP", "subPosId": sub_id, "inst_id": inst_id or "(hidden)",
                              "side": side, "lever": lever, "reason": "lever>%g 超出上限" % MAX_LEVER,
                              "ts": now_iso()})
                print("[%s] SKIP %s 杠杆 %gx 超上限 %gx" % (now_iso(), sub_id, lever, MAX_LEVER), flush=True)
                continue
            leader_margin = float(lp.get("margin") or 0)
            # 带单员当前 uplRatio（隐藏仓唯一可信的实时盈亏源）
            leader_upl_ratio = float(lp.get("uplRatio") or 0.0)

            # 反推档位：probable（高置信但次名贴身）按 unhook 给的 size_scale 减仓
            try:
                from hook_unmask import size_scale_of
                size_scale = size_scale_of(sub_id)
            except Exception:
                size_scale = 1.0

            # === 硬闸门：隐藏仓必须反推出币种才能跟（必须在扣任何钱之前）===
            # 不知道押的是什么币，就不该在账本里押钱、更不该扣手续费。
            if hidden:
                try:
                    from hook_unmask import unmask_record
                    _rec = unmask_record(sub_id) or {}
                except Exception:
                    _rec = {}
                _inst = (_rec.get("instId") or "").strip()
                _st = _rec.get("status")
                if not _inst or _st not in ("ok", "probable"):
                    # 记账但不占资金：写入 missed 日志，推一次飞书，绝不开仓
                    _miss = {
                        "ts": now_iso(), "subPosId": sub_id, "reason": "instId 未知" if not _inst else ("status=%s" % _st),
                        "leader_margin": leader_margin, "lever": lever, "side": side,
                        "unmask_status": _st, "unmask_inst": _inst,
                    }
                    _logged_new = True
                    try:
                        _logged_new = bool(missed_write(_miss))
                    except Exception:
                        pass
                    if _logged_new:
                        print("[%s] SKIP %s 隐藏仓但币种未解出(%s)，已跳过并记 missed (当日后续去重静默)" % (
                            now_iso(), sub_id, _miss["reason"]), flush=True)
                    continue
                # 解出了币种：把反推结果当真实标的用（entry_px 用反推开仓均价）
                inst_id = _inst
                _px = float(_rec.get("openAvgPx") or 0)
                if _px > 0:
                    lp = dict(lp); lp["instId"] = inst_id; lp["openAvgPx"] = _px

            cur_eq = state["cash_balance"] + sum(p["margin"] + p.get("last_upl", 0) for p in open_map.values())
            ratio = (cur_eq / leader_invest) if leader_invest > 0 else 0.006
            my_margin = leader_margin * ratio if leader_margin > 0 else cur_eq * 0.05
            if hidden and size_scale and size_scale < 1.0:
                my_margin = my_margin * size_scale
            _mom_m = _mom_size_mult(LEADER_CODE)
            if _mom_m != 1.0:
                my_margin = my_margin * _mom_m
            _obs_f = _observation_factor(state)
            if _obs_f != 1.0:
                my_margin = my_margin * _obs_f
            # === 敞口上限：先算已有总名义，再限制新单名义，防止高杠杆多仓叠加爆仓 ===
            cur_notional = sum(p["margin"] * float(p.get("lever") or 1) for p in open_map.values())
            max_notional = cur_eq * MAX_GROSS_EXPOSURE
            room = max_notional - cur_notional
            max_m_by_notional = room / lever if lever > 0 else 0.0
            my_margin = max(5.0, min(my_margin, state["cash_balance"] * 0.40, max_m_by_notional))
            if room <= 5.0 * lever:
                print("[%s] SKIP %s gross exposure full %.0f/%.0f U (%.1fx)" % (
                    now_iso(), inst_id or "HIDDEN", cur_notional, max_notional, MAX_GROSS_EXPOSURE), flush=True)
                continue
            if state["cash_balance"] < my_margin + 1.0:
                print("[%s] SKIP %s insufficient cash=%.2f" % (now_iso(), inst_id or "HIDDEN", state["cash_balance"]), flush=True)
                continue

            if hidden:
                _mgn_mode = None
                mkt_px = 0.0
                # display/ledger only: book leader cost (unmask openAvgPx); PnL still via uplRatio baseline
                entry_px = float(lp.get("openAvgPx") or 0)
                # 从「我们跟上的那一刻」开始计盈亏：baseline = 当时他的 uplRatio
                init_upl = 0.0
            else:
                mkt_px = get_mark_price(inst_id)
                entry_px = mkt_px * (1 + SLIPPAGE_RATE) if side == "long" else mkt_px * (1 - SLIPPAGE_RATE)
                init_upl = 0.0
                _mgn_mode = lp.get("mgnMode")

            my_notional = my_margin * lever
            if not (inst_id or "").strip():
                # 兜底：走到这里还币种为空，绝不扣钱、绝不开仓
                print("[%s] SKIP %s inst_id 为空，拒绝开仓扣费" % (now_iso(), sub_id), flush=True)
                try:
                    missed_write({"ts": now_iso(), "subPosId": sub_id,
                                  "reason": "inst_id 空（扣费前兜底拦截）"})
                except Exception:
                    pass
                continue
            open_fee = my_notional * TAKER_FEE_RATE
            state["cash_balance"] -= (my_margin + open_fee)
            state["total_fees"] += open_fee
            pos = {
                "sub_id": sub_id,
                "inst_id": inst_id,
                "hidden": hidden,
                "side": side,
                "lever": lever,
                "margin": round(my_margin, 4),
                "notional": round(my_notional, 4),
                "entry_px": round(entry_px, 6),
                "leader_open_px": lp.get("openAvgPx"),
                "leader_mgn_mode": _mgn_mode,
                "open_fee": round(open_fee, 4),
                "last_px": mkt_px,
                "last_upl": round(init_upl, 4),
                "size_scale": size_scale if hidden else 1.0,
                "upl_baseline": round(leader_upl_ratio, 8),
                "leader_margin": leader_margin,
                "opened_at": now_iso(),
            }
            open_map[sub_id] = pos
            append_trade({"event": "OPEN", **pos})
            label = inst_id if inst_id else "隐藏币种(平仓揭晓)"
            print("[%s] OPEN %s %s %.0fx margin=%.2fU notional=%.2fU hidden=%s" % (
                now_iso(), label, side, lever, my_margin, my_notional, hidden
            ), flush=True)
            send_feishu(
                "模拟盘开仓 · %s %s" % (label.replace("-USDT-SWAP", ""), side.upper()),
                "blue",
                [
                    "**交易员**：%s" % state["leader_name"],
                    "**合约 / 杠杆**：`%s` %s %.0fx" % (label, side, lever),
                    "**模拟保证金 / 名义仓位**：`%.2f U` / `%.2f U`（带单员保证金 `%.0f U`）" % (
                        my_margin, my_notional, leader_margin
                    ),
                    "**剩余可用现金**：`%.2f U`" % state["cash_balance"],
                    "⏱ %s" % now_cst_str(),
                ],
            )

    # 3. Mark-to-market & drawdown
    total_upl = 0.0
    locked_margin = 0.0
    for sub_id, pos in open_map.items():
        if pos.get("hidden"):
            lp = leader_map.get(sub_id)
            if lp and lp.get("uplRatio") not in (None, ""):
                _lr = float(lp["uplRatio"])
                _base = float(pos.get("upl_baseline") or 0.0)
                # 只赚「跟上之后」的增量，不继承他开仓后已经跑掉的盈亏
                upl = pos["margin"] * (_lr - _base)
                pos["upl_ratio"] = _lr
                pos["last_upl"] = round(upl, 4)
            else:
                upl = pos.get("last_upl", 0.0)
        else:
            try:
                cur_px = get_mark_price(pos["inst_id"])
                upl = compute_upl(pos, cur_px)
                pos["last_px"] = cur_px
                pos["last_upl"] = round(upl, 4)
            except Exception:
                upl = pos.get("last_upl", 0.0)
        total_upl += upl
        locked_margin += pos["margin"]

    equity = state["cash_balance"] + locked_margin + total_upl
    state["last_equity"] = round(equity, 4)
    if equity > state["peak_equity"]:
        state["peak_equity"] = round(equity, 4)
    if state["peak_equity"] > 0:
        dd_pct = ((state["peak_equity"] - equity) / state["peak_equity"]) * 100.0
        if dd_pct > state["max_drawdown_pct"]:
            state["max_drawdown_pct"] = round(dd_pct, 2)
    state["last_poll_at"] = now_iso()
    state["last_error"] = None
    try:
        import cex_circuit_breaker as _ccb
        _ccb.check_and_enforce(
            state,
            exchange_tag="OKX模拟",
            leader_code=LEADER_CODE,
            leader_name=state.get("leader_name") or LEADER_NAME,
            fee_rate=TAKER_FEE_RATE,
            slip_rate=SLIPPAGE_RATE,
            append_trade_fn=append_trade,
            base_dir=BASE_DIR,
        )
    except Exception as _cbe:
        print("[%s] circuit_breaker err: %s" % (now_iso(), _cbe), flush=True)

    # 4. Scheduled daily progress report (09:00 and 21:00 CST)
    now_cst = datetime.now(CST)
    if now_cst.hour in REPORT_HOURS_CST and now_cst.minute < 5:
        slot = now_cst.strftime("%Y-%m-%d-%H")
        if state.get("last_report_slot") != slot:
            if send_progress_card(state):
                state["last_report_slot"] = slot

    if not open_map:
        try:
            import okx_pool_engine as _ope
            _ope.apply_pending_skim(LEADER_CODE, state)
        except Exception:
            pass

    save_state(state)


def main():
    state = load_state()
    if "--report-now" in sys.argv:
        ok = send_progress_card(state, "OKX 模拟盘进度播报")
        sys.exit(0 if ok else 1)
    print("[%s] Starting OKX Paper Copy Bot -> %s (%s), capital=%.1fU, feishu=%s" % (
        now_iso(), LEADER_NAME, LEADER_CODE, INITIAL_CAPITAL, bool(FEISHU_WEBHOOK)
    ), flush=True)
    save_state(state)
    while True:
        try:
            step(state)
        except Exception as e:
            state["last_error"] = "%s %s" % (now_iso(), e)
            save_state(state)
            print("[%s] ERROR: %s" % (now_iso(), e), flush=True)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
