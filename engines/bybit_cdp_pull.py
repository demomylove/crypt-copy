#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 muse-chromium 容器内运行：复用单个常驻 Bybit 标签页（自动清理多余标签页），
分页拉取 300 位带单员（含 leaderMark），并对过线候选逐一校验 position/list 的 openTradeInfoProtection == 0。
"""
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import time

PORT = int(os.environ.get("CDP_PORT", "9222"))
TARGET_URL = os.environ.get("BP_TARGET", "https://www.bybit.com/zh-MY/copyTrade/")
API = (
    "/x-api/fapi/beehive/public/v1/common/dynamic-leader-list"
    "?pageSize=50&userTag=&dataDuration=DATA_DURATION_THIRTY_DAY&leaderTag=&code=&leaderLevel="
    "&sortType=LEADER_SORT_TYPE_SORT_ROI&pageNo="
)
MAXPAGE = int(os.environ.get("BP_MAXPAGE", "6"))


def http_req(path, method="GET"):
    url = "http://127.0.0.1:%d%s" % (PORT, path)
    p = subprocess.run(
        ["curl", "-s", "-X", method, "--max-time", "20", url],
        capture_output=True,
        text=True,
        timeout=40,
    )
    return p.stdout


def ws_connect(wsurl):
    host_port, path = wsurl[5:].split("/", 1)
    host, port = host_port.split(":")
    s = socket.create_connection((host, int(port)), timeout=120)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((
        "GET /%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, host_port, key)
    ).encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        c = s.recv(4096)
        if not c:
            raise SystemExit("ws handshake closed")
        buf += c
    return s


def ws_send(s, payload):
    data = payload.encode()
    mask = os.urandom(4)
    n = len(data)
    hdr = b"\x81"
    if n < 126:
        hdr += bytes([0x80 | n])
    elif n < 65536:
        hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
    else:
        hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
    s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))


def _rd(s, n):
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c:
            raise EOFError
        b += c
    return b


def ws_recv(s):
    h = _rd(s, 2)
    ln = h[1] & 0x7F
    if ln == 126:
        ln = struct.unpack(">H", _rd(s, 2))[0]
    elif ln == 127:
        ln = struct.unpack(">Q", _rd(s, 8))[0]
    return _rd(s, ln).decode("utf-8", "ignore")


class CDP:
    def __init__(self, wsurl):
        self.s = ws_connect(wsurl)
        self.i = 0

    def cmd(self, method, params=None, timeout=90):
        self.i += 1
        mid = self.i
        ws_send(self.s, json.dumps({"id": mid, "method": method, "params": params or {}}))
        t0 = time.time()
        while time.time() - t0 < timeout:
            msg = json.loads(ws_recv(self.s))
            if msg.get("id") == mid:
                return msg
        raise SystemExit("cdp timeout on %s" % method)

    def eval(self, expr, timeout=90):
        r = self.cmd(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
            timeout,
        )
        res = (r.get("result") or {}).get("result") or {}
        if (r.get("result") or {}).get("exceptionDetails"):
            return {"__err": str((r["result"]["exceptionDetails"] or {}).get("text"))}
        return res.get("value")


def get_or_open_bybit_tab():
    tabs = []
    try:
        tabs = json.loads(http_req("/json/list") or "[]")
    except Exception:
        tabs = []
    bybit_tabs = [
        t for t in tabs
        if t.get("type") == "page" and "bybit.com" in (t.get("url") or "") and t.get("webSocketDebuggerUrl")
    ]
    # Close duplicate leaked bybit tabs, keep only the newest one
    if len(bybit_tabs) > 1:
        for old_t in bybit_tabs[:-1]:
            if old_t.get("id"):
                http_req("/json/close/" + old_t["id"])
        print("[cleanup] closed %d duplicate bybit tabs" % (len(bybit_tabs) - 1), file=sys.stderr)
        bybit_tabs = [bybit_tabs[-1]]

    if bybit_tabs:
        tgt = bybit_tabs[0]
        print("[reuse tab]", tgt.get("url", "")[:80], file=sys.stderr)
        return tgt, True

    body = http_req("/json/new?" + TARGET_URL, method="PUT")
    tgt = json.loads(body)
    print("[new tab]", tgt.get("url", "")[:80], file=sys.stderr)
    return tgt, False


def main():
    tgt, reused = get_or_open_bybit_tab()
    ws = tgt.get("webSocketDebuggerUrl")
    if not ws:
        raise SystemExit("no ws url")
    c = CDP(ws)
    c.cmd("Page.enable")
    c.cmd("Runtime.enable")

    if not reused:
        for i in range(24):
            time.sleep(2.5)
            st = c.eval("(function(){var b=document.body?document.body.innerText:'';return JSON.stringify({rs:document.readyState,len:b.length,deny:/Access Denied/.test(b)});})()")
            if isinstance(st, str):
                try:
                    d = json.loads(st)
                except Exception:
                    d = {}
                print("[wait]", i, d, file=sys.stderr)
                if d.get("deny"):
                    print("AKAMAI DENIED", file=sys.stderr)
                    return 5
                if d.get("rs") == "complete" and d.get("len", 0) > 4000:
                    break

    js_pull = (
        "(async function(){var out=[];for(var p=1;p<=%d;p++){try{var r=await fetch('%s'+p,{credentials:'include'});"
        "var j=await r.json();var d=(j.result||{}).leaderDetails||[];out=out.concat(d);"
        "if(((j.result||{}).totalPageCount||1)<=p)break;}catch(e){break;}}"
        "window.__BP=out;return out.length;})()" % (MAXPAGE, API)
    )
    n = c.eval(js_pull, timeout=120)
    print("[fetched]", n, file=sys.stderr)
    data = c.eval("JSON.stringify(window.__BP||[])", timeout=60)
    if not isinstance(data, str):
        print("dump failed", file=sys.stderr)
        return 6
    rows = json.loads(data)
    print("[rows]", len(rows), file=sys.stderr)

    # Probe position/list on quality pre-filtered leaders (up to 35) to verify openTradeInfoProtection == 0
    probe_marks = []
    for d in rows:
        try:
            roi = float(d.get("roiE4") or 0) / 100.0
            mdd = float(d.get("maxDrawDownE4") or 9999) / 100.0
            win = float(d.get("winRateE4") or 0) / 100.0
            days = int(float(d.get("tradingDays") or 0))
            fpnl = float(d.get("followerPnlE8") or 0) / 1e8
            aum = float(d.get("aumE8") or 0) / 1e8
            mk = d.get("leaderMark") or ""
        except Exception:
            continue
        if mk and roi >= 15.0 and mdd <= 35.0 and win >= 50.0 and days >= 30 and fpnl > 0 and aum >= 5000:
            calmar = roi / max(mdd, 5.0)
            probe_marks.append((calmar, mk))
    probe_marks.sort(reverse=True)
    marks_to_probe = [m for _, m in probe_marks[:35]]

    pos_info = {}
    if marks_to_probe:
        js_probe = (
            "(async function(marks){var res={};for(var i=0;i<marks.length;i++){var mk=marks[i];"
            "try{var r=await fetch('/x-api/fapi/beehive/public/v1/common/position/list?leaderMark='+encodeURIComponent(mk),{credentials:'include'});"
            "var j=await r.json();var rr=j.result||{};res[mk]={prot:rr.openTradeInfoProtection,cnt:(rr.data||[]).length,rc:j.retCode};"
            "}catch(e){res[mk]={prot:-1,cnt:0,rc:-1};}"
            "await new Promise(function(ok){setTimeout(ok,180);});}return JSON.stringify(res);})(%s)"
            % json.dumps(marks_to_probe)
        )
        p_raw = c.eval(js_probe, timeout=120)
        if isinstance(p_raw, str):
            try:
                pos_info = json.loads(p_raw)
            except Exception:
                pos_info = {}
        print("[probed_pos]", len(pos_info), file=sys.stderr)

    slim = []
    for d in rows:
        mk = d.get("leaderMark") or ""
        pi = pos_info.get(mk)
        slim.append({
            "uid": d.get("leaderUserId"),
            "mark": mk,
            "name": d.get("nickName"),
            "roi": d.get("roiE4"),
            "mdd": d.get("maxDrawDownE4"),
            "win": d.get("winRateE4"),
            "aum": d.get("aumE8"),
            "days": d.get("tradingDays"),
            "pnl": d.get("leaderPnlE8"),
            "fpnl": d.get("followerPnlE8"),
            "cop": d.get("currentFollowerCount"),
            "tags": [t.get("title") for t in (d.get("userTag") or [])],
            "pos_prot": pi.get("prot") if isinstance(pi, dict) else None,
            "open_pos_cnt": pi.get("cnt") if isinstance(pi, dict) else None,
        })
    sys.stdout.write(json.dumps({"ts": int(time.time()), "count": len(slim), "rows": slim}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
