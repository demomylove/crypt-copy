#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 muse-chromium 容器内运行：连 CDP，对常驻 gate.com 标签页执行 JS 表达式（stdin 传入），打印结果。
用法: echo '<js expr>' | python3 gate_cdp_eval.py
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


def http_req(path, method="GET"):
    p = subprocess.run(
        ["curl", "-s", "-X", method, "--max-time", "15", "http://127.0.0.1:%d%s" % (PORT, path)],
        capture_output=True, text=True, timeout=30,
    )
    return p.stdout


def ws_connect(wsurl):
    host_port, path = wsurl[5:].split("/", 1)
    host, port = host_port.split(":")
    s = socket.create_connection((host, int(port)), timeout=60)
    key = base64.b64encode(os.urandom(16)).decode()
    req = ("GET /%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
           "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, host_port, key))
    s.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        c = s.recv(4096)
        if not c:
            sys.exit("ws handshake closed")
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
            sys.exit("ws closed")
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


_JS = os.environ.get("GATE_CDP_JS", "")


def main():
    js = _JS or sys.stdin.read().strip()
    if not js:
        sys.exit("empty js")
    tabs = json.loads(http_req("/json/list") or "[]")
    tgt = [t for t in tabs if t.get("type") == "page" and "gate.com" in (t.get("url") or "") and t.get("webSocketDebuggerUrl")]
    if not tgt:
        print("NO_GATE_TAB")
        return 1
    s = ws_connect(tgt[0]["webSocketDebuggerUrl"])
    ws_send(s, json.dumps({"id": 1, "method": "Runtime.evaluate",
                           "params": {"expression": js, "returnByValue": True, "awaitPromise": True}}))
    t0 = time.time()
    while time.time() - t0 < 50:
        msg = json.loads(ws_recv(s))
        if msg.get("id") == 1:
            val = ((msg.get("result") or {}).get("result") or {}).get("value")
            print(val if val is not None else "")
            return 0
    print("CDP_TIMEOUT")
    return 1


if __name__ == "__main__":
    sys.exit(main())
