#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""unmask_v2_provider.py — 隐藏仓反推 v2 守护版（unmask 实验组专用，新文件，不改 v1）

与 v1 (unmask_provider.py) 的区别：
  - 一轮采样、多仓共享：25s 一轮同时拉全市场 markPx + 本带单员全部持仓 uplRatio，
    对每笔未解隐藏仓滚动打分（v1 是逐仓串行采样 6 分钟）。
  - 判别用 v2 口径：斜率约束残差比 rr（主判别）+ topK 联合回归偏相关 + Spearman
    + 历史币先验 tie-break；数学原语复用 unmask_v2_proto.py（不改原型）。
  - 分级窗口：≥6 轮（约 2.5 分钟）先出「早判」，结论封顶 probable；≥10 轮满窗可升 ok。
    bot.py 的 missed 只是按日去重的日志、每轮重试，所以早判只是加速，不是防永久跳过。
  - 记录稳定性：status=ok 后冻结（防 bot 已跟入后标的翻转）；probable 仅允许
    同币更新分数或被 ok 覆盖，不横跳换币。
  - 原始采样逐轮追加落盘 unmask_v2_samples_<code>.jsonl，供平仓后对答案。
  - 不发飞书（无 webhook 配置）。
输出 map 格式与 hook_unmask.py 兼容：subPosId -> {instId, status(ok/probable/low_confidence),
size_scale(1.0/0.5/0.0), openAvgPx, sz, conf, scores{...}, resolvedAt, closed}

环境变量：LEADER_CODE（必填）/ LEADER_NAME / UNMASK_MAP（必填）
          POLL_SECONDS=25 / SAMPLES_JSONL（默认 BASE/unmask_v2_samples_<code>.jsonl）
"""
import json, math, os, sys, time, urllib.request
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from unmask_v2_proto import mean, var, corr, ranks, ols_single, ols_multi, MIN_VOL, TOPK

BASE_DIR = "/home/opc/okx-paper-copy"
LEADER_CODE = os.environ.get("LEADER_CODE", "")
LEADER_NAME = os.environ.get("LEADER_NAME", LEADER_CODE)
OUT_MAP = os.environ.get("UNMASK_MAP") or ""
POLL = float(os.environ.get("POLL_SECONDS", "25"))
SAMPLES_JSONL = os.environ.get("SAMPLES_JSONL") or os.path.join(
    BASE_DIR, "unmask_v2_samples_%s.jsonl" % LEADER_CODE)

BUF_MAX = 48            # 采样缓冲轮数（48 x 25s ≈ 20 分钟）
FULL_MIN_ROUNDS = 10    # 满窗最少轮数（可出 ok）
EARLY_MIN_ROUNDS = 6    # 早判最少轮数（封顶 probable）
FULL_MIN_STEPS = 8
EARLY_MIN_STEPS = 4
CLOSED_KEEP_SEC = 6 * 3600

CST = timezone(timedelta(hours=8))
H = {"User-Agent": "Mozilla/5.0"}
SUB = "https://www.okx.com/api/v5/copytrading/public-current-subpositions?instType=SWAP&uniqueCode=%s"
MK = "https://www.okx.com/api/v5/public/mark-price?instType=SWAP"
TK = "https://www.okx.com/api/v5/market/tickers?instType=SWAP"
INS = "https://www.okx.com/api/v5/public/instruments?instType=SWAP"
HIST = "https://www.okx.com/api/v5/copytrading/public-subpositions-history?instType=SWAP&uniqueCode=%s&limit=50"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(*a):
    print("[%s] %s" % (datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S CST"),
                       " ".join(str(x) for x in a)), flush=True)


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


# ---------------- v2 打分（改编自 unmask_v2_proto.score_position，加窗口分级） ----------------

def score_v2(rounds, sid, prior, vol24h, min_rounds, min_steps, cap=None):
    """rounds: [{ts, pos:{sid:{uplRatio,margin,lever,posSide}}, mk:{instId:px}}]
    返回 None（数据不足）或 {verdict, top1{...}, rr_ratio, top3, rounds, steps}"""
    idx = [i for i, r in enumerate(rounds) if sid in r["pos"]]
    if len(idx) < min_rounds:
        return None
    last = rounds[idx[-1]]["pos"][sid]
    side = (last.get("posSide") or "long").lower()
    s = -1.0 if side == "short" else 1.0
    lever = float(last.get("lever") or 0)
    u = [float(rounds[i]["pos"][sid]["uplRatio"]) for i in idx]
    mg = [float(rounds[i]["pos"][sid]["margin"]) for i in idx]
    beta_exp = mean(u) + s * lever

    steps = []
    for k in range(len(idx) - 1):
        if mg[k] > 0 and abs(mg[k + 1] - mg[k]) / mg[k] > 0.01:
            continue
        steps.append(k)
    if len(steps) < min_steps:
        return None
    du = [u[k + 1] - u[k] for k in steps]
    vdu = var(du)
    if vdu <= 0:
        return None

    insts = set(rounds[idx[0]]["mk"].keys())
    for i in idx[1:]:
        insts &= set(rounds[i]["mk"].keys())
    rows, series = [], {}
    for iid in insts:
        if vol24h and vol24h.get(iid, 0) < MIN_VOL:
            continue
        ser = [float(rounds[i]["mk"][iid]) for i in idx]
        if len(set(ser)) < 0.5 * len(ser):
            continue
        dx = [math.log(ser[k + 1] / ser[k]) for k in steps]
        if any(abs(x) > 0.05 for x in dx):
            continue
        series[iid] = dx
        p = corr(dx, du)
        sp = corr(ranks(dx), ranks(du))
        b, a, _ = ols_single(dx, du)
        resid_c = [du[t] - beta_exp * dx[t] for t in range(len(du))]
        mc = mean(resid_c)
        rr = var([x - mc for x in resid_c]) / vdu
        rows.append({"instId": iid, "pearson": p, "pearson_signed": p * s,
                     "spearman_signed": sp * s, "slope": b,
                     "slope_err": abs(b - beta_exp) / lever if lever else 9.9,
                     "rr": rr, "in_prior": iid in prior})
    if not rows:
        return None

    rows.sort(key=lambda r: r["rr"])
    topk = rows[:TOPK]
    X = [series[r["instId"]] for r in topk]
    beta_j, _ = ols_multi(X, du)
    for j, r in enumerate(topk):
        r["beta_joint"] = beta_j[j + 1] if beta_j else None
        others = [X[m] for m in range(len(X)) if m != j]
        if others and beta_j:
            _, ry = ols_multi(others, du)
            _, rx = ols_multi(others, X[j])
            r["partial_corr"] = corr(ry, rx) * s if ry and rx else None
        else:
            r["partial_corr"] = r["pearson_signed"]

    tiebreak = False
    if len(rows) >= 2 and rows[1]["rr"] / max(rows[0]["rr"], 1e-9) < 1.5 \
            and rows[0]["in_prior"] != rows[1]["in_prior"] and rows[1]["in_prior"]:
        rows[0], rows[1] = rows[1], rows[0]
        tiebreak = True
    t1 = rows[0]
    rr_ratio = (rows[1]["rr"] / t1["rr"]) if len(rows) > 1 and t1["rr"] > 0 else 99.0
    pc1 = t1.get("partial_corr") or 0.0
    if (t1["rr"] <= 0.06 and pc1 >= 0.65 and t1["slope_err"] <= 0.40
            and rr_ratio >= 2.5 and t1["spearman_signed"] >= 0.80):
        verdict = "ok"
    elif (t1["rr"] <= 0.18 and pc1 >= 0.45 and t1["slope_err"] <= 0.60
            and rr_ratio >= 1.8):
        verdict = "probable"
    else:
        verdict = "low_confidence"
    if cap and verdict == "ok":
        verdict = cap

    def slim(r):
        return {"instId": r["instId"], "rr": round(r["rr"], 4),
                "pearson": round(r["pearson"], 4),
                "spearman_s": round(r["spearman_signed"], 4),
                "slope": round(r["slope"], 2), "slope_err": round(r["slope_err"], 3),
                "beta_joint": (round(r["beta_joint"], 2) if r.get("beta_joint") is not None else None),
                "partial_corr": (round(r["partial_corr"], 4) if r.get("partial_corr") is not None else None),
                "in_prior": r["in_prior"]}

    return {"verdict": verdict, "top1": slim(t1), "rr_ratio": round(rr_ratio, 2),
            "top3": [slim(r) for r in rows[:3]], "tiebreak": tiebreak,
            "rounds": len(idx), "steps": len(steps), "beta_exp": round(beta_exp, 2),
            "side": side, "lever": lever}


# ---------------- 守护主循环 ----------------

class Provider:
    def __init__(self):
        self.rounds = []
        self.prior = set()
        self.vol24h = {}
        self.instruments = {}
        self.map = jload(OUT_MAP, {})
        self.last_meta_refresh = 0.0

    def refresh_meta(self):
        try:
            hist = fetch(HIST % LEADER_CODE).get("data") or []
            self.prior = {h.get("instId") for h in hist if h.get("instId")}
        except Exception as e:
            log("history refresh err:", e)
        try:
            tk = fetch(TK).get("data") or []
            self.vol24h = {x["instId"]: float(x["last"]) * float(x["volCcy24h"])
                           for x in tk if x["instId"].endswith("-USDT-SWAP")}
        except Exception as e:
            log("tickers refresh err:", e)
        try:
            ins = fetch(INS).get("data") or []
            self.instruments = {x["instId"]: (float(x["ctVal"]), float(x["lotSz"]))
                                for x in ins if x.get("ctVal") and x.get("lotSz")}
        except Exception as e:
            log("instruments refresh err:", e)
        self.last_meta_refresh = time.time()
        log("meta refreshed: prior=%d coins, vol=%d, instruments=%d"
            % (len(self.prior), len(self.vol24h), len(self.instruments)))

    def geometry(self, inst, side, lever, margin, upl_ratio, mark):
        """复刻 v1 几何校验：由 mark + uplRatio 反推 openAvgPx 与张数。"""
        try:
            if not mark or not lever:
                return 0.0, 0.0
            open_px = mark / (1 - upl_ratio / lever) if side == "short" \
                else mark / (1 + upl_ratio / lever)
            ct, lot = self.instruments.get(inst, (0.01, 1.0))
            notional = margin * lever
            sz_raw = notional / (open_px * ct) if open_px else 0
            sz = round(sz_raw / lot) * lot if lot else round(sz_raw)
            return round(open_px, 8), sz
        except Exception:
            return 0.0, 0.0

    def sample_round(self):
        mk = {x["instId"]: float(x["markPx"]) for x in fetch(MK)["data"]
              if x["instId"].endswith("-USDT-SWAP")}
        raw = leader_positions()
        pos = {}
        for p in raw:
            pos[p["subPosId"]] = {
                "uplRatio": float(p.get("uplRatio") or 0),
                "margin": float(p.get("margin") or 0),
                "lever": float(p.get("lever") or 0),
                "posSide": p.get("posSide"),
                "instId": p.get("instId") or "",
            }
        rnd = {"ts": int(time.time() * 1000), "pos": pos, "mk": mk}
        self.rounds.append(rnd)
        if len(self.rounds) > BUF_MAX:
            self.rounds = self.rounds[-BUF_MAX:]
        try:
            with open(SAMPLES_JSONL, "a") as f:
                f.write(json.dumps(rnd, ensure_ascii=False) + "\n")
        except Exception as e:
            log("samples append err:", e)
        return raw

    def update_map(self, raw):
        live = {p["subPosId"]: p for p in raw}
        hidden = {sid: p for sid, p in live.items()
                  if not (p.get("instId") or "").strip()}
        changed = False
        now = time.time()

        for sid, p in hidden.items():
            rec = self.map.get(sid) or {}
            if rec.get("status") == "ok" and not rec.get("closed"):
                continue  # ok 已冻结
            n_rounds = sum(1 for r in self.rounds if sid in r["pos"])
            if n_rounds >= FULL_MIN_ROUNDS:
                res = score_v2(self.rounds, sid, self.prior, self.vol24h,
                               FULL_MIN_ROUNDS, FULL_MIN_STEPS)
                window = "full"
            elif n_rounds >= EARLY_MIN_ROUNDS:
                res = score_v2(self.rounds, sid, self.prior, self.vol24h,
                               EARLY_MIN_ROUNDS, EARLY_MIN_STEPS, cap="probable")
                window = "early"
            else:
                continue
            if not res:
                continue
            verdict = res["verdict"]
            inst = res["top1"]["instId"]
            # 稳定性策略：probable 不横跳换币（同币可更新分数；ok 可覆盖换币）
            if rec.get("status") == "probable" and verdict == "probable" \
                    and rec.get("instId") and rec["instId"] != inst:
                continue
            side = (p.get("posSide") or "long").lower()
            lever = float(p.get("lever") or 0)
            margin = float(p.get("margin") or 0)
            last_mk = self.rounds[-1]["mk"].get(inst, 0.0) if self.rounds else 0.0
            last_u = self.rounds[-1]["pos"].get(sid, {}).get("uplRatio", 0.0) \
                if self.rounds else 0.0
            open_px, sz = self.geometry(inst, side, lever, margin, last_u, last_mk)
            new_rec = {
                "subPosId": sid, "instId": inst, "side": side, "lever": lever,
                "margin": margin, "openAvgPx": open_px, "sz": sz,
                "conf": abs(res["top1"]["pearson"]),
                "status": verdict,
                "size_scale": 1.0 if verdict == "ok" else (0.5 if verdict == "probable" else 0.0),
                "engine": "v2", "window": window,
                "scores": {"rr": res["top1"]["rr"], "rr_ratio": res["rr_ratio"],
                           "partial_corr": res["top1"]["partial_corr"],
                           "spearman_s": res["top1"]["spearman_s"],
                           "slope_err": res["top1"]["slope_err"],
                           "beta_exp": res["beta_exp"], "tiebreak": res["tiebreak"],
                           "top3": res["top3"]},
                "rounds": res["rounds"], "steps": res["steps"],
                "closed": False,
                "resolvedAt": now_iso(),
            }
            if rec.get("status") != verdict or rec.get("instId") != inst \
                    or rec.get("window") != window:
                log("RESOLVE %s -> %s %s (window=%s rr=%s ratio=%s pc=%s rounds=%d)"
                    % (sid, inst, verdict, window, res["top1"]["rr"],
                       res["rr_ratio"], res["top1"]["partial_corr"], res["rounds"]))
            self.map[sid] = new_rec
            changed = True

        # 已平仓标记与清理
        for sid in list(self.map.keys()):
            rec = self.map[sid]
            if sid not in live:
                if not rec.get("closed"):
                    rec["closed"] = True
                    rec["closedAt"] = now_iso()
                    rec["closed_ts"] = now
                    changed = True
                    log("CLOSED %s (was %s %s)" % (sid, rec.get("instId"), rec.get("status")))
                elif now - float(rec.get("closed_ts") or now) > CLOSED_KEEP_SEC:
                    del self.map[sid]
                    changed = True
            elif rec.get("closed"):
                rec["closed"] = False
                rec.pop("closedAt", None)
                rec.pop("closed_ts", None)
                changed = True

        if changed:
            jsave(OUT_MAP, self.map)

    def run(self):
        if not LEADER_CODE or not OUT_MAP:
            log("FATAL: LEADER_CODE / UNMASK_MAP 未设置")
            sys.exit(2)
        log("unmask v2 provider start: leader=%s (%s) map=%s poll=%ss samples=%s"
            % (LEADER_NAME, LEADER_CODE, OUT_MAP, POLL, SAMPLES_JSONL))
        self.refresh_meta()
        while True:
            t0 = time.time()
            try:
                if t0 - self.last_meta_refresh > 3600:
                    self.refresh_meta()
                raw = self.sample_round()
                self.update_map(raw)
                n_hid = sum(1 for p in raw if not (p.get("instId") or "").strip())
                log("round ok: %d pos (%d hidden), buffer=%d rounds, map=%d entries"
                    % (len(raw), n_hid, len(self.rounds), len(self.map)))
            except Exception as e:
                log("round err:", e)
            time.sleep(max(0.0, POLL - (time.time() - t0)))


if __name__ == "__main__":
    Provider().run()
