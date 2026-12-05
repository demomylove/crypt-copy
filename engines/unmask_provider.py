#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
unmask_provider.py — 0xleek.eth 隐藏持仓币种反推 + 飞书推送（只读，不改 bot.py）

原理：OKX 隐藏 instId/openAvgPx/markPx，但公开 margin/upl/uplRatio/posSide/lever。
      short: uplRatio = (open-mark)/open*lever  =>  d(uplRatio) = -lever*d(log mark)
      因此 corr(d uplRatio, d log mark) 对正确标的恒为 ∓1，与币价/张数无关。
      用全市场 markPx 采样 6 分钟，截面回归取 top1，再用 tick/lot 约束做几何校验。

输出：unmask.json (subPosId -> 解析结果)、unmask.jsonl (追加流水)、飞书卡片。

用法:
  python3 unmask_provider.py --once --dry-run          # 只解析当前持仓，打印不推送
  python3 unmask_provider.py --once                    # 解析当前持仓并推送
  python3 unmask_provider.py --daemon                  # 常驻：新单出现即解析并推送
  python3 unmask_provider.py --daemon --announce-existing   # 启动时把已有持仓也推一遍
"""
import json, math, os, sys, time, argparse, threading, urllib.request
from datetime import datetime, timezone, timedelta

BASE_DIR = "/home/opc/okx-paper-copy"
LEADER_CODE = os.environ.get("LEADER_CODE", "B74FC756C8EE894B")
LEADER_NAME = os.environ.get("LEADER_NAME", "0xleek.eth")
MAX_CONCURRENT = int(os.environ.get("UNMASK_MAX_CONCURRENT", "1"))
# 高置信但次名贴得很近：仍写主表，但账本按 size_scale 减半仓
PROBABLE_CONF = float(os.environ.get("UNMASK_PROBABLE_CONF", "0.99"))
PROBABLE_GAP = float(os.environ.get("UNMASK_PROBABLE_GAP", "0.10"))
PROBABLE_SIZE_SCALE = float(os.environ.get("UNMASK_PROBABLE_SCALE", "0.5"))
ANNOUNCE_ONLY_LATEST = os.environ.get("UNMASK_ONLY_LATEST", "0") == "1"  # 同时解码的持仓数上限（控速）
_SEM = threading.Semaphore(MAX_CONCURRENT)
FEISHU_WEBHOOK = os.environ.get("FEISHU_WEBHOOK", "").strip()
POLL = int(os.environ.get("POLL_SECONDS", "20"))

OUT_MAP = os.environ.get("UNMASK_MAP") or os.path.join(BASE_DIR, "unmask.json")
_BASE_EXIT = os.path.splitext(os.path.basename(OUT_MAP))[0]
OUT_JSONL = os.path.join(BASE_DIR, _BASE_EXIT.replace("unmask", "unmask") + ".jsonl")
FAST_JSONL = os.environ.get("UNMASK_FAST_LOG") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "unmask_fast.jsonl")
STATE = os.environ.get("UNMASK_STATE") or os.path.join(BASE_DIR, "unmask_state.json")
NOTIFIED = os.environ.get("UNMASK_NOTIFIED") or (STATE.replace(".json", "_notified.json"))
CST = timezone(timedelta(hours=8))
H = {"User-Agent": "Mozilla/5.0"}

SUB = "https://www.okx.com/api/v5/copytrading/public-current-subpositions?instType=SWAP&uniqueCode=%s"
MK = "https://www.okx.com/api/v5/public/mark-price?instType=SWAP"
TK = "https://www.okx.com/api/v5/market/tickers?instType=SWAP"
INS = "https://www.okx.com/api/v5/public/instruments?instType=SWAP"
HIST = "https://www.okx.com/api/v5/copytrading/public-subpositions-history?instType=SWAP&uniqueCode=%s&limit=50"

_lock = threading.Lock()


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_cst():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST")


def log(*a):
    print("[%s]" % now_cst(), *a, flush=True)


def fetch(url, timeout=15):
    req = urllib.request.Request(url, headers=H)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def jload(p, d):
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return d


def jsave(p, o):
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(o, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def leader_positions():
    d = fetch(SUB % LEADER_CODE)
    if d.get("code") != "0":
        raise RuntimeError("OKX: %s" % d.get("msg"))
    return d.get("data") or []


# ---------------- 飞书 ----------------

def send_feishu(title, color, lines, dry=False):
    payload = {"msg_type": "interactive",
               "card": {"header": {"title": {"tag": "plain_text", "content": title}, "template": color},
                        "elements": [{"tag": "markdown", "content": "\n".join(lines)}]}}
    body = json.dumps(payload, ensure_ascii=False)
    if dry:
        log("DRY-RUN 卡片:", body)
        return True
    if not FEISHU_WEBHOOK:
        log("未配置 FEISHU_WEBHOOK"); return False
    try:
        req = urllib.request.Request(FEISHU_WEBHOOK, data=body.encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            resp = json.loads(r.read().decode())
        ok = resp.get("code") == 0 or resp.get("StatusCode") == 0
        log("FEISHU ok=%s" % ok)
        return ok
    except Exception as e:
        log("FEISHU ERR:", e); return False


# ---------------- 反推引擎 ----------------

def corr(a, b):
    n = len(a); ma = sum(a) / n; mb = sum(b) / n
    ca = sum((a[i] - ma) * (b[i] - mb) for i in range(n))
    va = sum((x - ma) ** 2 for x in a); vb = sum((x - mb) ** 2 for x in b)
    return ca / math.sqrt(va * vb) if va > 0 and vb > 0 else 0.0


def rank_series(samples, pos, min_vol):
    """samples: [(ts, {instId: markPx})]；pos: 该持仓的 uplRatio 序列（与 samples 对齐）"""
    side = (pos.get("posSide") or "short").lower()
    want = -1.0 if side in ("short",) else 1.0
    u = [float(x) * 100 for x in pos["u"]]
    du = [u[k + 1] - u[k] for k in range(len(u) - 1)]
    rows = []
    for iid in samples[0][1]:
        ser = [s[1].get(iid) for s in samples]
        if any(v is None for v in ser):
            continue
        if min_vol and min_vol.get(iid, 0) < 2e6:
            continue
        if len(set(ser)) < 0.5 * len(ser):        # 报价停滞（闭市股票代币）
            continue
        r = [math.log(ser[k + 1] / ser[k]) for k in range(len(ser) - 1)]
        if any(abs(x) > 0.05 for x in r):          # 坏点
            continue
        c = corr(r, du)
        hit = sum(1 for i in range(len(r)) if (r[i] > 0) != (du[i] > 0)) / len(r)
        rows.append({"instId": iid, "corr": c, "sign": c * want, "hit": hit})
    rows.sort(key=lambda x: -abs(x["sign"]))
    return rows


def infer(sub_id, margin, lever, side, minutes, interval, say_prefix, dry):
    """采样 + 反推 + 几何校验，返回结果 dict"""
    t0 = time.time()
    try:
        tick = fetch(TK)["data"]
        min_vol = {x["instId"]: float(x["last"]) * float(x["volCcy24h"]) for x in tick if x["instId"].endswith("-USDT-SWAP")}
    except Exception:
        min_vol = {}
    samples, u = [], []
    deadline = time.time() + minutes * 60
    closed = False
    hist_top = []
    while time.time() < deadline:
        ti = time.time()
        try:
            mk = {x["instId"]: float(x["markPx"]) for x in fetch(MK)["data"] if x["instId"].endswith("-USDT-SWAP")}
            cur = [p for p in leader_positions() if p.get("subPosId") == sub_id]
            if not cur:
                closed = True
                log("subPos %s 已平仓，结束采样(%d 点)" % (sub_id, len(samples)))
                break
            c = cur[0]
            samples.append((int(time.time() * 1000), mk))
            u.append(c.get("uplRatio"))
            if len(samples) % 6 == 0:
                log("  采样 %d 点 uplRatio=%s" % (len(samples), c.get("uplRatio")))
            # 早锁：点 ≥16、top1 连续 3 次一致、领先次名 ≥0.30
            if len(samples) >= 16 and len(samples) % 4 == 0:
                _r = rank_series(samples, {"u": u, "posSide": side}, min_vol)
                if len(_r) >= 2:
                    hist_top.append((_r[0]["instId"], abs(_r[0]["sign"]), abs(_r[1]["sign"])))
                    if (len(hist_top) >= 3
                            and len({h[0] for h in hist_top[-3:]}) == 1
                            and hist_top[-1][1] - hist_top[-1][2] >= 0.30):
                        log("  早锁命中：%s（%d 点 / %ds，gap %.3f）"
                            % (_r[0]["instId"], len(samples), int(time.time() - t0),
                               hist_top[-1][1] - hist_top[-1][2]))
                        break
        except Exception as e:
            log("采样异常:", e)
        time.sleep(max(0, interval - (time.time() - ti)))
    if len(samples) < 8:
        return {"subPosId": sub_id, "status": "insufficient", "points": len(samples)}

    rows = rank_series(samples, {"u": u, "posSide": side}, min_vol)
    if not rows:
        return {"subPosId": sub_id, "status": "no_candidate", "points": len(samples)}
    top = rows[0]; second = rows[1] if len(rows) > 1 else {"instId": "-", "sign": 0.0}
    conf = abs(top["sign"]); gap = abs(top["sign"]) - abs(second["sign"])
    inst = top["instId"]

    # 几何校验：openAvgPx、张数、lot/tick 约束
    mark = samples[-1][1].get(inst, 0.0)
    ur = float(u[-1])
    open_px = mark / (1 - ur / lever) if side == "short" else mark / (1 + ur / lever)
    notional = margin * lever
    ct, lot, tick_sz = 0.01, 1.0, 0.01
    try:
        for x in fetch(INS)["data"]:
            if x["instId"] == inst:
                ct, lot, tick_sz = float(x["ctVal"]), float(x["lotSz"]), float(x["tickSz"]); break
    except Exception:
        pass
    sz_raw = notional / (open_px * ct) if open_px else 0
    sz = round(sz_raw / lot) * lot if lot else round(sz_raw)
    err = abs(sz * ct * open_px - notional) / notional * 100 if notional else 0

    res = {"subPosId": sub_id, "instId": inst, "side": side, "lever": lever, "margin": margin,
           "openAvgPx": round(open_px, 8), "sz": sz, "szRaw": round(sz_raw, 3), "ctVal": ct,
           "nameValue": round(sz * ct * open_px, 2), "nameErrPct": round(err, 3),
           "conf": round(conf, 4), "corr": round(top["corr"], 4), "hit": round(top["hit"], 3),
           "gap": round(gap, 4), "second": second["instId"], "secondConf": round(abs(second["sign"]), 4),
           "points": len(samples), "windowSec": round(time.time() - t0), "closed": closed,
           "status": ("ok" if conf >= 0.90 and gap >= 0.20 else
                      ("probable" if conf >= PROBABLE_CONF and gap >= PROBABLE_GAP else "low_confidence")),
           "size_scale": (1.0 if (conf >= 0.90 and gap >= 0.20) else
                          (PROBABLE_SIZE_SCALE if (conf >= PROBABLE_CONF and gap >= PROBABLE_GAP) else 0.0)),
           "resolvedAt": now_iso()}

    color = "green" if res["status"] == "ok" else ("orange" if res["status"] == "probable" else "grey")
    stars = {"ok": "🟢", "probable": "🟡", "low_confidence": "🟠"}.get(res["status"], "🟠")
    lines = [
        "**%s 反推币种：`%s`**" % (stars, inst),
        "",
        "- 方向 / 杠杆：`%s` / `%sx`" % (side, lever),
        "- 置信度 corr：**%.3f**（次名 %s %.3f，差距 %.3f）" % (top["corr"], second["instId"], abs(second["sign"]), gap),
        "- 同号率：%.1f%%　采样：%d 点 / %d 秒" % (top["hit"] * 100, len(samples), res["windowSec"]),
        "- 反推开仓价：**%s**" % ("%.6g" % open_px),
        "- 张数：**%s 张**（ctVal %s，约 %s U 名义，取整误差 %.2f%%）" % (sz, ct, res["nameValue"], err),
        "- 他的保证金：%s USDT　子仓位：`%s`" % (margin, sub_id),
        "",
        "> %s" % ("六分钟内可判定：|corr|≥0.94 且领先次名≥0.25 即锁仓。" if res["status"] == "ok"
                  else ("高置信但次名贴身：按 %.0f%% 仓位跟随（probable）。" % (PROBABLE_SIZE_SCALE * 100)
                        if res["status"] == "probable" else "置信不足，仅记模拟盘，勿上真单。")),
    ]
    if closed:
        lines.append("> ⚠️ 采样期间该仓位已平仓，结果为平仓前快照。")
    log(">>> %s | %s" % (inst, json.dumps({k: res[k] for k in ("conf", "gap", "openAvgPx", "sz", "status")}, ensure_ascii=False)))
    threading.Thread(target=send_feishu, args=("%s · 隐藏单破译" % LEADER_NAME, color, lines, dry), daemon=True).start()
    return res


# ---------------- 首分钟快路径（先验收窄回归，影子模式） ----------------

def fast_hint(sub_id, side, margin, lever):
    """61s 内给「疑似币种」，与慢路径对账，连续 3 次一致才升为主卡片。"""
    try:
        import fast_unmask as F
        r = F.run_regress(sub_id, LEADER_CODE, window=60, interval=2.5)
    except Exception as e:
        log("快路径异常:", e); return
    if not r.get("ok"):
        log("快路径失败:", r.get("err")); return
    inst, corr, gap = r.get("instId"), abs(r.get("corr") or 0), r.get("gap") or 0
    confident = bool(inst) and corr >= 0.80 and gap >= 0.25
    rec = {"ts": now_iso(), "subPosId": sub_id, "instId": inst, "corr": r.get("corr"), "gap": gap,
           "n_pts": r.get("n_pts"), "n_cand": r.get("n_cand"), "elapsed": r.get("elapsed"),
           "confident": confident, "side": side, "top5": r.get("top5")}
    with open(FAST_JSONL, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    log("快路径 %s | corr %.3f | gap %.3f | %ds/%d点 | %s"
        % (inst, corr, gap, r.get("elapsed"), r.get("n_pts"), "已决" if confident else "存疑"))
    if confident:
        send_feishu("%s · 60秒疑似" % LEADER_NAME, "blue", [
            "**疑似 `%s`**（待 %s 慢扫确认）" % (inst, "回归"),
            "",
            "- 60 秒内相关度 corr：%.3f，领先次名 %.3f" % (corr, gap),
            "- 候选集：先验收窄至 %d 个，本次入榜 %d 个" % (r.get("prior_size") or 0, r.get("n_cand") or 0),
            "- 次名：`%s` corr %.3f" % (r.get("runner"), abs(r.get("runner_corr") or 0)),
            "- 点位：%d 点 / %s 秒（%ss 间隔）" % (r.get("n_pts") or 0, r.get("elapsed"), r.get("interval")),
            "- 说明：影子期卡片仅供对账，慢扫结果才作数",
        ], False)


# ---------------- 平仓后验证（真值验收闭环） ----------------

def verify_closed(dry=False):
    """被跟踪的 subPosId 消失后，去历史接口取官方公布的 instId，与预测对账。"""
    st = jload(STATE, {})
    preds = jload(OUT_MAP, {})
    ver = st.setdefault("verified", {})
    live = {p.get("subPosId") for p in leader_positions()}
    hist = None
    for sid, res in preds.items():
        if sid in live or sid in ver:
            continue
        if res.get("status") not in ("ok", "probable", "low_confidence"):
            continue
        if hist is None:
            try:
                hist = {x.get("subPosId"): x for x in fetch(HIST % LEADER_CODE).get("data") or []}
            except Exception as e:
                log("历史接口异常:", e); return
        h = hist.get(sid)
        if not h or not h.get("instId"):
            log("subPos %s 已消失，官方历史尚未公布，下轮重试" % sid)
            continue
        pred, real = res.get("instId"), h.get("instId")
        ok = (pred == real)
        ver[sid] = {"pred": pred, "real": real, "ok": ok, "predConf": res.get("conf"),
                    "pnlRatio": h.get("pnlRatio"), "side": h.get("posSide"),
                    "openAvgPxReal": h.get("openAvgPx"), "openAvgPxPred": res.get("openAvgPx"),
                    "ts": now_iso()}
        jsave(STATE, st)
        # ---- 推送去重闸门：同一 subPosId 只推一次（防止状态被并发覆盖后反复推）----
        _nf = jload(NOTIFIED, {})
        if sid in _nf:
            log("验收 sid=%s 已推送过，跳过重复卡片" % sid)
            continue
        _nf[sid] = now_iso()
        jsave(NOTIFIED, _nf)
        n = len(ver); hit = sum(1 for x in ver.values() if x["ok"])
        lines = [
            "**%s `%s`**" % ("✅ 预测命中" if ok else "❌ 预测偏差", real),
            "",
            "- 预测 / 真值：`%s` / `%s`" % (pred, real),
            "- 当时置信度 corr：%.3f" % float(res.get("conf") or 0),
            "- 官方开仓价：%s（预测 %s）" % (h.get("openAvgPx"), res.get("openAvgPx")),
            "- 该笔收益率 pnlRatio：%s" % h.get("pnlRatio"),
            "- 累计命中：**%d/%d** = %.0f%%" % (hit, n, hit / n * 100),
        ]
        log("验收 sid=%s pred=%s real=%s ok=%s 累计 %d/%d" % (sid, pred, real, ok, hit, n))
        send_feishu("%s · 平仓验收" % LEADER_NAME, "green" if ok else "red", lines, dry)


# ---------------- 调度 ----------------

def handle(sub, dry, minutes, interval, announce):
    sub_id = sub.get("subPosId")
    side = (sub.get("posSide") or "").lower()
    lever = float(sub.get("lever") or 0)
    margin = float(sub.get("margin") or 0)
    log("新持仓 subPosId=%s side=%s lever=%sx margin=%s" % (sub_id, side, lever, margin))
    # 影子快路径：60s 先给疑似币种（与慢扫并行，不阻塞）
    # 控速：同时只解 MAX_CONCURRENT 笔，避免 14 笔并发触发 OKX 429
    _SEM.acquire()
    try:
        threading.Thread(target=fast_hint, args=(sub_id, side, margin, lever), daemon=True).start()
        res = infer(sub_id, margin, lever, side, minutes, interval, "", dry)
    finally:
        _SEM.release()
    with _lock:
        m = jload(OUT_MAP, {})
        m[sub_id] = res
        jsave(OUT_MAP, m)
        with open(OUT_JSONL, "a") as f:
            f.write(json.dumps(res, ensure_ascii=False) + "\n")
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--minutes", type=float, default=6.0)
    ap.add_argument("--interval", type=float, default=10.0)
    ap.add_argument("--announce-existing", action="store_true")
    a = ap.parse_args()

    st = jload(STATE, {"seen": {}, "baselined": False})
    pos = leader_positions()
    hidden = [p for p in pos if not p.get("instId")]
    visible = [p for p in pos if p.get("instId")]
    log("leader=%s 持仓 %d 笔（隐藏 %d / 公开 %d）feishu=%s" % (LEADER_NAME, len(pos), len(hidden), len(visible), bool(FEISHU_WEBHOOK)))
    for v in visible:
        log("  公开: %s %s %sx margin=%s" % (v.get("instId"), v.get("posSide"), v.get("lever"), v.get("margin")))

    if a.once:
        targets = hidden or visible
        if not targets:
            log("当前无持仓"); return
        for t in targets[:1]:
            if t.get("instId"):
                res = {"subPosId": t.get("subPosId"), "instId": t["instId"], "side": t.get("posSide"),
                       "lever": t.get("lever"), "margin": t.get("margin"), "conf": 1.0, "status": "visible",
                       "resolvedAt": now_iso()}
                jsave(OUT_MAP, {**jload(OUT_MAP, {}), t["subPosId"]: res})
                log("公开持仓，无需反推:", t["instId"])
                send_feishu("%s · 新单(公开)" % LEADER_NAME, "blue",
                            ["**%s** `%s` %sx" % (t.get("posSide"), t["instId"], t.get("lever"))], a.dry_run)
            else:
                handle(t, a.dry_run, a.minutes, a.interval, a.announce_existing)
        return

    # daemon
    running = set()
    _last_beat = 0.0
    _last_seen_ids = None
    while True:
        try:
            pos = leader_positions()
            # ---- 心跳：每 10 分钟一行，空仓也能看出进程活着 ----
            if time.time() - _last_beat > 600:
                _h = [p for p in pos if not p.get("instId")]
                log("心跳 leader=%s 持仓 %d 笔（隐藏 %d / 公开 %d）"
                    % (LEADER_NAME, len(pos), len(_h), len(pos) - len(_h)))
                _last_beat = time.time()
            # ---- 他的持仓集合发生变化时立刻提一句（新开/平掉）----
            _ids = frozenset(p.get("subPosId") for p in pos)
            if _last_seen_ids is not None and _ids != _last_seen_ids:
                _new_ids = [i for i in (_ids - _last_seen_ids) if i]
                _gone_ids = [i for i in (_last_seen_ids - _ids) if i]
                if _new_ids:
                    log("他新开 %d 笔: %s" % (len(_new_ids), ",".join(_new_ids)))
                    if not a.dry_run:
                        send_feishu("%s · 新开仓 %d 笔" % (LEADER_NAME, len(_new_ids)), "blue",
                                    ["- 新 subPosId：`%s`" % "`, `".join(_new_ids[:5]),
                                     "- 总数：%d 笔（隐藏 %d）" % (len(pos), len(_h))], False)
                if _gone_ids:
                    log("他平掉 %d 笔: %s" % (len(_gone_ids), ",".join(_gone_ids)))
            _last_seen_ids = _ids
            for p in pos:
                sid = p.get("subPosId")
                if sid in running:
                    continue
                new = sid not in st["seen"]
                st["seen"][sid] = {"instId": p.get("instId") or "", "first_seen": now_iso()}
                jsave(STATE, st)
                if (not st.get("baselined") or ANNOUNCE_ONLY_LATEST) and not a.announce_existing:
                    running.add(sid); continue           # 首轮只登记不推送；ONLY_LATEST 模式只解新开仓
                if p.get("instId"):
                    res = {"subPosId": sid, "instId": p["instId"], "side": p.get("posSide"),
                           "lever": p.get("lever"), "margin": p.get("margin"), "conf": 1.0,
                           "status": "visible", "resolvedAt": now_iso()}
                    with _lock:
                        m = jload(OUT_MAP, {}); m[sid] = res; jsave(OUT_MAP, m)
                        open(OUT_JSONL, "a").write(json.dumps(res, ensure_ascii=False) + "\n")
                    send_feishu("%s · 新单(公开)" % LEADER_NAME, "blue",
                                ["**%s** `%s` %sx" % (p.get("posSide"), p["instId"], p.get("lever")),
                                 "- 保证金：%s USDT" % p.get("margin")], a.dry_run)
                    running.add(sid)
                elif new or a.announce_existing:
                    if ANNOUNCE_ONLY_LATEST and not new:
                        # 只解最新开的那笔（subPosId 最大）：老仓会被 OKX 429 限流并让新仓排队
                        continue
                    running.add(sid)
                    threading.Thread(target=handle, args=(p, a.dry_run, a.minutes, a.interval, a.announce_existing), daemon=True).start()
            st["baselined"] = True
            jsave(STATE, st)
            verify_closed(a.dry_run)
            # 清理已平仓的 running 标记
            live = {p.get("subPosId") for p in pos}
            running &= live
        except Exception as e:
            log("主循环异常:", e)
        time.sleep(POLL)


if __name__ == "__main__":
    main()
