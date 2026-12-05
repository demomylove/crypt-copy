#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hl_notify.py — Shared Feishu Interactive Card notifier with deep-link approval buttons.
Works with standard Feishu Custom Webhook Bots (no self-built app required).
"""

import json
import os
import time
import urllib.parse
import urllib.request

BASE_DIR = os.environ.get("HL_PAPER_DIR", "/home/opc/okx-paper-copy")
DASHBOARD_URL = os.environ.get("HL_DASHBOARD_URL", "https://okx-sjc.aistudiohub.org").rstrip("/")


def get_feishu_webhook(base_dir=None):
    w = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if w:
        return w
    d = base_dir or BASE_DIR
    try:
        with open(os.path.join(d, "webhook.env"), "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln.startswith("FEISHU_WEBHOOK="):
                    return ln.split("=", 1)[1].strip().strip("'\"")
    except Exception:
        pass
    return ""


def action_url(action=None, code=None):
    """Build deep-link URL to the authenticated dashboard approval panel."""
    if action and code:
        q = urllib.parse.urlencode({"hl_action": action, "code": code})
        return f"{DASHBOARD_URL}/?{q}#hl-rot-card"
    return f"{DASHBOARD_URL}/#hl-rot-card"


def build_card_payload(title, lines, color="blue", buttons=None):
    """
    Build a Feishu interactive card payload compatible with Custom Webhook Bots.
    buttons: list of (label, url, btn_type) where btn_type in ('primary', 'danger', 'default').
    """
    elements = [
        {"tag": "markdown", "content": "\n".join(str(x) for x in (lines or []))}
    ]
    if buttons:
        actions = []
        for item in buttons:
            label, url = item[0], item[1]
            btype = item[2] if len(item) >= 3 else "default"
            actions.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": str(label)},
                "type": btype,
                "url": str(url),
            })
        elements.append({"tag": "action", "actions": actions})

    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": str(title)},
                "template": str(color),
            },
            "elements": elements,
        },
    }


def send_card(title, lines, color="blue", buttons=None, base_dir=None, retries=(3.0, 8.0, 0.0)):
    """
    Send interactive card via Feishu webhook with rate-limit retry (11232/11233/9499).
    Returns True on success, False otherwise.
    """
    webhook = get_feishu_webhook(base_dir=base_dir)
    if not webhook:
        return False
    payload = build_card_payload(title, lines, color=color, buttons=buttons)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    for attempt, wait_s in enumerate(retries, 1):
        try:
            req = urllib.request.Request(
                webhook,
                data=data,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                j = json.loads(r.read().decode("utf-8"))
            if j.get("code") == 0 or j.get("StatusCode") == 0:
                return True
            if j.get("code") in (11232, 11233, 9499) and wait_s > 0:
                time.sleep(wait_s)
                continue
            print(f"[hl_notify] rejected attempt={attempt}: {j}", flush=True)
            return False
        except Exception as e:
            print(f"[hl_notify] error attempt={attempt}: {e}", flush=True)
            if wait_s > 0:
                time.sleep(wait_s)
    return False


def send_trade_alert(venue_tag, trader_name, action, inst_id, side, detail_lines, color=None, base_dir=None):
    """Non-blocking Feishu card push for paper-copy position changes (OPEN/CLOSE/PARTIAL)."""
    import threading
    from datetime import datetime, timezone, timedelta

    act_u = str(action or "").upper()
    if act_u == "OPEN":
        icon, act_zh, def_col = "🟢", "模拟开仓", "green"
    elif act_u in ("PARTIAL", "REDUCE"):
        icon, act_zh, def_col = "🟠", "模拟减仓", "orange"
    else:
        icon, act_zh, def_col = "🔴", "模拟平仓", "red"
    side_zh = "做多 🟢" if str(side).lower() in ("long", "buy") else ("做空 🔴" if str(side).lower() in ("short", "sell") else str(side))
    now_cst = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S +08:00")
    title = f"{icon} [{venue_tag}] {act_zh} | {trader_name} · {inst_id}"
    lines = [
        f"**席位**：{trader_name}（`{venue_tag}`）",
        f"**合约 / 方向**：`{inst_id}` · **{side_zh}**",
        *list(detail_lines or []),
        f"**时间**：{now_cst}",
    ]
    col = color or def_col

    def _run():
        try:
            send_card(title, lines, color=col, base_dir=base_dir or "/home/opc/okx-paper-copy")
        except Exception as e:
            print(f"[hl_notify] trade_alert err: {e}", flush=True)

    threading.Thread(target=_run, daemon=True).start()
