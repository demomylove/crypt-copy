#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fast_patrol.py — 每 180 秒对「当前隐藏持仓」跑一次 61 秒先验收窄回归，攒影子对账样本。

只读 OKX 公开接口 + 写 unmask_fast.jsonl，不推飞书、不下单、不改 unmask.json。
"""
import json, os, time, sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "unmask_fast.jsonl")
MAP = os.path.join(HERE, "unmask.json")
PERIOD = int(os.environ.get("PATROL_PERIOD", "180"))


def log(*a):
    print("[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), " ".join(str(x) for x in a)), flush=True)


def newest_sub():
    try:
        m = json.load(open(MAP))
    except Exception:
        return None, None
    if not m:
        return None, None
    sid = max(m, key=lambda k: m[k].get("ts") or "")
    rec = m[sid] or {}
    if rec.get("status") not in ("ok", "low_confidence"):
        return None, None
    # 只对 12 小时内还有效的预测做巡检
    try:
        t = time.mktime(time.strptime(rec.get("ts", "")[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
        if time.time() - t > 12 * 3600:
            return None, None
    except Exception:
        pass
    return sid, rec


def main():
    sys.path.insert(0, HERE)
    import fast_unmask as F
    log("patrol start, period=%ds" % PERIOD)
    while True:
        t0 = time.time()
        sid, rec = newest_sub()
        if sid:
            try:
                r = F.run_regress(sid, os.environ.get("LEADER_CODE", "B74FC756C8EE894B"),
                                  window=60, interval=2.5)
                r.update(tag="patrol", ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                         subPosId=sid, prev_pred=rec.get("instId"))
                r["agree"] = (r.get("instId") == rec.get("instId"))
                with open(OUT, "a") as f:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
                log("patrol %s -> %s corr=%s gap=%s n=%s agree=%s ela=%ss" % (
                    sid[-6:], r.get("instId"), r.get("corr"), r.get("gap"),
                    r.get("n_pts"), r.get("agree"), r.get("elapsed")))
            except Exception as e:
                log("patrol err:", e)
        else:
            log("no active hidden position, idle")
        time.sleep(max(5, PERIOD - (time.time() - t0)))


if __name__ == "__main__":
    main()
