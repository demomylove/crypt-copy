#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 muse-chromium 容器内运行：复用常驻 Gate 标签页（www.gate.com/copytrading），
页内同源 fetch 拉取带单榜（/apiw/v2/copy/leader/list，cycle=month 按 ROI 排序，多页去重），
再对预筛候选逐一查 /apiw/v2/copy/leader/position 校验公开持仓。
输出 slim rows JSON 到 stdout，由宿主机 gate_sync.py 过滤入库。
"""
import json
import os
import socket
import struct
import subprocess
import sys
import time

PORT = int(os.environ.get("CDP_PORT", "9222"))
TARGET_URL = os.environ.get("GP_TARGET", "https://www.gate.com/copytrading")
CYCLE = os.environ.get("GP_CYCLE", "month")
LIST_API = (
    "/apiw/v2/copy/leader/list?page={p}&page_size=50&trader_name=&private_type=0"
    "&is_curated=0&status=running&label_ids=&order_by=profit_rate&sort_by=desc"
    "&cycle=" + CYCLE + "&sub_website_id=0"
)
MAXPAGE = int(os.environ.get("GP_MAXPAGE", "6"))
GP_PROBE_ROI = float(os.environ.get("GP_PROBE_ROI", "0.5"))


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
    key = "dGhlIHNhbXBsZSBub25jZQ=="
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


def get_or_open_gate_tab():
    tabs = []
    try:
        tabs = json.loads(http_req("/json/list") or "[]")
    except Exception:
        tabs = []
    gate_tabs = [
        t for t in tabs
        if t.get("type") == "page" and "gate.com" in (t.get("url") or "") and t.get("webSocketDebuggerUrl")
    ]
    if len(gate_tabs) > 1:
        for old_t in gate_tabs[:-1]:
            if old_t.get("id"):
                http_req("/json/close/" + old_t["id"])
        gate_tabs = [gate_tabs[-1]]
    if gate_tabs:
        return gate_tabs[0], True
    body = http_req("/json/new?" + TARGET_URL, method="PUT")
    tgt = json.loads(body)
    return tgt, False


def main():
    tgt, reused = get_or_open_gate_tab()
    ws = tgt.get("webSocketDebuggerUrl")
    if not ws:
        raise SystemExit("no ws url")
    c = CDP(ws)
    c.cmd("Page.enable")
    c.cmd("Runtime.enable")

    if not reused:
        for i in range(24):
            time.sleep(2.5)
            st = c.eval("(function(){var b=document.body?document.body.innerText:'';return JSON.stringify({rs:document.readyState,len:b.length,deny:/Access Denied/i.test(b),title:document.title});})()")
            if isinstance(st, str):
                try:
                    d = json.loads(st)
                except Exception:
                    d = {}
                print("[wait]", i, d, file=sys.stderr)
                if d.get("deny"):
                    print("AKAMAI DENIED", file=sys.stderr)
                    return 5
                if d.get("rs") == "complete" and d.get("len", 0) > 3000 and "404" not in (d.get("title") or ""):
                    break
        else:
            print("page never loaded", file=sys.stderr)
            return 5

    js_pull = (
        "(async function(){var out=[];var seen={};var dbg=[];"
        "var U='%s';"
        "for(var p=1;p<=%d;p++){var ok=false;"
        "for(var att=0;att<4&&!ok;att++){"
        "try{var r=await fetch(U.replace('{p}',p),{credentials:'include'});"
        "var j=await r.json();"
        "if(j.code!==0){dbg.push('p'+p+'a'+att+':'+j.code+'|'+j.message);await new Promise(function(ok2){setTimeout(ok2,1200);});continue;}"
        "ok=true;var d=(j.data||{}).list||[];dbg.push('p'+p+':n='+d.length);"
        "for(var i=0;i<d.length;i++){var it=d[i];var k=String(it.leader_id);"
        "if(!seen[k]){seen[k]=1;out.push(it);}}"
        "var pc=(j.data||{}).pagecount||1;if(pc<=p)break;"
        "}catch(e){dbg.push('err:'+(e&&e.message||e));await new Promise(function(ok2){setTimeout(ok2,1200);});}}"
        "if(!ok)break;}"
        "window.__GP=out;return JSON.stringify({n:out.length,dbg:dbg.slice(0,12)});})()" % (LIST_API, MAXPAGE)
    )
    n = c.eval(js_pull, timeout=120)
    print("[fetched]", n, file=sys.stderr)
    data = c.eval("JSON.stringify(window.__GP||[])", timeout=60)
    if not isinstance(data, str):
        print("dump failed", file=sys.stderr)
        return 6
    rows = json.loads(data)
    print("[rows]", len(rows), file=sys.stderr)

    probe_ids = []
    for d in rows:
        try:
            roi = float(d.get("profit_rate") or 0) * 100.0
            mdd = float(d.get("max_drawdown") or 9) * 100.0
            win = float(d.get("win_rate") or 0) * 100.0
            days = int(float(d.get("leading_days") or 0))
            fpnl = float(d.get("follow_profit") or 0)
            acc = float(d.get("lead_trade_acc") or 0)
        except Exception:
            continue
        if roi >= GP_PROBE_ROI and mdd <= 35.0 and win >= 45.0 and days >= 30 and fpnl > 0 and acc >= 5000:
            probe_ids.append(int(d.get("leader_id") or 0))
    probe_ids = probe_ids[:30]

    pos_info = {}
    if probe_ids:
        js_probe = (
            "(async function(ids){var res={};for(var i=0;i<ids.length;i++){var id=ids[i];"
            "try{var r=await fetch('/apiw/v2/copy/leader/position?leader_id='+id+'&sub_website_id=0',{credentials:'include'});"
            "var j=await r.json();var arr=j.data||[];res[id]={cnt:arr.length,prot:arr.length?0:1};"
            "}catch(e){res[id]={cnt:-1,prot:-1};}"
            "await new Promise(function(ok){setTimeout(ok,150);});}return JSON.stringify(res);})(%s)"
            % json.dumps(probe_ids)
        )
        p_raw = c.eval(js_probe, timeout=150)
        if isinstance(p_raw, str):
            try:
                pos_info = json.loads(p_raw)
            except Exception:
                pos_info = {}
        print("[probed_pos]", len(pos_info), file=sys.stderr)

    slim = []
    for d in rows:
        lid = d.get("leader_id")
        pi = pos_info.get(str(lid)) or pos_info.get(lid) or {}
        uinfo = d.get("user_info") or {}
        nick = uinfo.get("nick") or uinfo.get("nickname") or "-"
        tags = [t.get("label_name") for t in ((d.get("label_info") or {}).get("text") or []) if t.get("label_name")]
        try:
            roi = round(float(d.get("profit_rate") or 0) * 100.0, 2)
            mdd = round(float(d.get("max_drawdown") or 0) * 100.0, 2)
            win = round(float(d.get("win_rate") or 0) * 100.0, 2)
            pnl = round(float(d.get("profit") or 0), 2)
            fpnl = round(float(d.get("follow_profit") or 0), 2)
            aum = round(float(d.get("aum") or 0) or float(d.get("lead_trade_acc") or 0), 2)
        except Exception:
            continue
        slim.append({
            "uid": lid,
            "name": nick,
            "roi": roi,
            "mdd": mdd,
            "win": win,
            "aum": aum,
            "days": int(float(d.get("leading_days") or 0)),
            "pnl": pnl,
            "fpnl": fpnl,
            "cop": int(float(d.get("curr_follow_num") or 0)),
            "tags": tags,
            "pos_prot": pi.get("prot"),
            "open_pos_cnt": pi.get("cnt"),
        })
    sys.stdout.write(json.dumps({"ts": int(time.time()), "count": len(slim), "rows": slim}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
