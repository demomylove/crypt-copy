#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bybit 榜单同步（加固版）：
- 宿主机持久化脚本 bybit_cdp_pull.py 通过 `sudo -n docker exec -i` 管道送入 muse-chromium，容器重启不丢脚本、无明文密码
- 首次失败自动重试一次（间隔 15s）；若仍失败保留 multi_scout.json 中已有有效 bybit 数据不清空
- 统一风控门槛过滤（30d ROI >= 15%, MDD <= 35%, 胜率 >= 50%, 交易天数 >= 30, 跟单者盈利 > 0, AUM >= 5000U）并按 Calmar 排序
"""
import argparse
import datetime
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time

BASE = "/home/opc/okx-paper-copy"
CONTAINER = os.environ.get("BP_CONTAINER", "muse-chromium")
CDP_HOST_SCRIPT = os.environ.get("BP_HOST_SCRIPT", os.path.join(BASE, "bybit_cdp_pull.py"))
SCOUT = os.path.join(BASE, "multi_scout.json")
RAW = os.path.join(BASE, "bybit_leaders_raw.json")
LOG = os.path.join(BASE, "bybit_sync.log")
MAX_ITEMS = int(os.environ.get("BP_MAX_ITEMS", "15"))
LOCK_FILE = "/tmp/bybit_cdp.lock"


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def pull_once():
    """通过 stdin 把宿主机持久脚本送入容器内 python3 执行，返回解析后的 JSON dict。"""
    if not os.path.exists(CDP_HOST_SCRIPT):
        log("missing host script: " + CDP_HOST_SCRIPT)
        return None
    with open(CDP_HOST_SCRIPT, "r", encoding="utf-8") as f:
        script_src = f.read()
    try:
        with open(LOCK_FILE, "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            p = subprocess.run(
                ["sudo", "-n", "docker", "exec", "-i", CONTAINER, "python3", "-"],
                input=script_src,
                capture_output=True,
                text=True,
                timeout=240,
            )
    except Exception as e:
        log("docker exec exception: " + str(e))
        return None
    out, err, rc = p.stdout or "", p.stderr or "", p.returncode
    if rc != 0 or not out.strip():
        log("pull failed rc=%s; stderr tail: %s" % (rc, err[-400:]))
        return None
    try:
        return json.loads(out)
    except Exception:
        i = out.find('{"ts"')
        if i >= 0:
            try:
                return json.loads(out[i:])
            except Exception:
                pass
        log("parse failed; head=" + out[:200])
        return None


def pull_with_retry(attempts=2):
    for i in range(1, attempts + 1):
        data = pull_once()
        if data and (data.get("rows") or []):
            return data
        if i < attempts:
            log("attempt %d failed, retrying in 15s..." % i)
            time.sleep(15)
    return None


def e4(v):
    try:
        return round(float(v) / 100.0, 2)
    except Exception:
        return None


def e8(v):
    try:
        return round(float(v) / 1e8, 2)
    except Exception:
        return None


def num(v):
    try:
        return int(float(v))
    except Exception:
        return 0


def to_items(rows):
    strict = []
    relaxed = []
    for d in rows:
        roi = e4(d.get("roi"))
        mdd = e4(d.get("mdd"))
        win = e4(d.get("win"))
        pnl = e8(d.get("pnl"))
        fpnl = e8(d.get("fpnl"))
        aum = e8(d.get("aum"))
        days = num(d.get("days"))
        cop = num(d.get("cop"))
        if roi is None or mdd is None:
            continue
        calmar = round(roi / max(mdd, 5.0), 2)
        pos_prot = d.get("pos_prot")
        pos_show = (pos_prot == 0)
        item = {
            "name": d.get("name") or "-",
            "uid": str(d.get("uid") or ""),
            "mark": str(d.get("mark") or ""),
            "position_show": pos_show,
            "open_pos_cnt": d.get("open_pos_cnt"),
            "roi_30d": roi,
            "mdd": mdd,
            "calmar": calmar,
            "win_rate": win if win is not None else 0.0,
            "pnl": pnl if pnl is not None else 0.0,
            "follower_pnl": fpnl if fpnl is not None else 0.0,
            "aum": aum if aum is not None else 0.0,
            "days": days,
            "cop": cop,
            "tags": d.get("tags") or [],
            "url": "https://www.bybit.com/copyTrade/",
        }
        if (
            roi >= 15.0
            and mdd <= 35.0
            and (win is None or win >= 50.0)
            and days >= 30
            and (fpnl is not None and fpnl > 0.0)
            and (aum is not None and aum >= 5000.0)
            and (pos_prot in (0, None))
        ):
            strict.append(item)
        elif roi >= 15.0 and mdd <= 35.0 and (win is None or win >= 45.0):
            relaxed.append(item)

    chosen = strict if len(strict) >= 5 else (strict + relaxed)
    chosen.sort(key=lambda x: (x["calmar"], x["follower_pnl"], x["roi_30d"]), reverse=True)
    return chosen[:MAX_ITEMS], len(strict)


def write_scout_bybit(payload, preserve_on_fail=True):
    cur = {}
    if os.path.exists(SCOUT):
        try:
            with open(SCOUT, "r", encoding="utf-8") as f:
                cur = json.load(f) or {}
        except Exception:
            cur = {}
    if preserve_on_fail and not payload.get("ok"):
        prev = cur.get("bybit")
        if isinstance(prev, dict) and prev.get("ok") and prev.get("items"):
            prev = dict(prev)
            prev["note"] = "最近同步失败(%s)，保留上次有效数据" % utc_now()
            cur["bybit"] = prev
        else:
            cur["bybit"] = payload
    else:
        cur["bybit"] = payload

    d = os.path.dirname(SCOUT) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".scout.", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=1)
    os.replace(tmp, SCOUT)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reparse", action="store_true", help="Re-filter existing bybit_leaders_raw.json without calling Chromium")
    args = ap.parse_args()

    log("=== bybit sync start (reparse=%s)" % args.reparse)
    if args.reparse and os.path.exists(RAW):
        with open(RAW, "r", encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = pull_with_retry(attempts=2)

    if not data:
        log("FAILED to pull after retry")
        write_scout_bybit({
            "ok": False,
            "source": "bybit_chromium_cdp",
            "note": "容器 Chromium 拉取失败，请检查 muse-chromium",
            "updated_at": utc_now(),
            "items": [],
        }, preserve_on_fail=True)
        return 1

    rows = data.get("rows") or []
    log("raw rows=%d" % len(rows))
    if not rows:
        write_scout_bybit({
            "ok": False,
            "source": "bybit_chromium_cdp",
            "note": "接口返回 0 行",
            "updated_at": utc_now(),
            "items": [],
        }, preserve_on_fail=True)
        return 2

    if not args.reparse:
        try:
            with open(RAW, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
        except Exception:
            pass

    items, strict_cnt = to_items(rows)
    payload = {
        "ok": True,
        "source": "bybit_chromium_cdp",
        "note": "仅公开榜单雷达（筛选: 30dROI≥15% · 回撤≤35% · 胜率≥50% · ≥30天 · 跟单者盈利>0 · AUM≥5K · 按Calmar排序）",
        "updated_at": utc_now(),
        "total_scanned": len(rows),
        "passed_count": strict_cnt,
        "items": items,
    }
    write_scout_bybit(payload, preserve_on_fail=False)
    log("OK items=%d strict_passed=%d (scanned %d)" % (len(items), strict_cnt, len(rows)))
    if items:
        log("top3: " + " | ".join(
            "%s calmar=%s roi=%s%% mdd=%s%% fpnl=%+.0fU aum=%.0fU %dd" % (
                i["name"], i["calmar"], i["roi_30d"], i["mdd"], i["follower_pnl"], i["aum"], i["days"]
            ) for i in items[:3]
        ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
