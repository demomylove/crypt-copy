#!/usr/bin/env python3
import json, os

BASE = "/home/opc/okx-paper-copy"
with open(os.path.join(BASE, "state.json")) as f:
    s = json.load(f)

init = s["initial_capital"]
eq = s["last_equity"]
roi = (eq - init) / init * 100
lname, lcode = s["leader_name"], s["leader_code"]
started, polled = s["started_at"], s["last_poll_at"]
cash, rpnl, fees, mdd = s["cash_balance"], s["total_realized_pnl"], s["total_fees"], s["max_drawdown_pct"]
wins, losses, open_pos = s["wins"], s["losses"], s["open_positions"]

print(f"=== OKX 模拟盘看板 ({lname} / {lcode}) ===")
print(f"启动时间: {started} | 最近轮询: {polled}")
print(f"初始本金: {init:.2f} U | 当前权益: {eq:.2f} U ({roi:+.2f}%) | 可用现金: {cash:.2f} U")
print(f"已实现盈亏: {rpnl:+.2f} U | 累计手续费: {fees:.2f} U | 最大回撤: {mdd:.2f}%")
print(f"平仓战绩: {wins} 盈 / {losses} 亏 | 当前持仓: {len(open_pos)} 笔")
if s.get("last_error"):
    print("最近报错:", s["last_error"])
for p in open_pos.values():
    ii, sd, lv, mg, ep, cp, up = p["inst_id"], p["side"], p["lever"], p["margin"], p["entry_px"], p["last_px"], p["last_upl"]
    print(f"  [持仓] {ii} {sd} {lv:.0f}x | margin={mg:.2f}U | entry={ep} cur={cp} | upl={up:+.2f}U")
tf = os.path.join(BASE, "trades.jsonl")
if os.path.exists(tf):
    lines = [json.loads(l) for l in open(tf) if l.strip()]
    closed = [x for x in lines if x.get("event") == "CLOSE"]
    if closed:
        print(f"最近平仓 ({len(closed)} 笔):")
        for c in closed[-10:]:
            print("  %s %s %s | net_pnl=%+.2fU (%+.1f%%)" % (c["closed_at"], c["inst_id"], c["side"], c["net_pnl"], c["roi_on_margin_pct"]))
