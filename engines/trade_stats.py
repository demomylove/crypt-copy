"""Normalize paper events. A partial exit realizes PnL but never ends a position."""
import json
from collections import defaultdict


def load(path):
    try:
        with open(path, encoding='utf-8') as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []


def kind(row):
    ev = str(row.get('action') or row.get('event') or '').upper()
    if ev in ('CIRCUIT_BREAKER','SETTLE','LIQUIDATION','LIQUIDATED','PRICE_STOP','TAKE_PROFIT','STOP_LOSS'):
        return 'CLOSE'
    return ev


def normalize(row):
    row = dict(row)
    ev = row['event'] = kind(row)
    if row.get('ts'):
        row.setdefault('closed_at' if ev == 'CLOSE' else 'opened_at', row['ts'])
    if not row.get('notional') and row.get('margin') and row.get('lever'):
        row['notional'] = float(row['margin']) * float(row['lever'])
    return row


def completed(rows):
    # First collect all fees, including catch-up settlements posted after exit.
    fees = defaultdict(float)
    starts = {}
    partials = defaultdict(float)
    closed = []
    for r in rows:
        symbol = (r.get('inst_id'), r.get('side'))
        ev = kind(r)
        if ev == 'OPEN':
            if r.get('signal_type') != 'add':
                starts[symbol] = r.get('opened_at') or r.get('ts')
            continue
        if ev == 'FUNDING':
            start = r.get('position_opened_at') or starts.get(symbol)
            fees[symbol, start] += float(r.get('amount') or 0)
            continue
        if ev != 'CLOSE':
            continue
        start = r.get('opened_at') or starts.get(symbol)
        key = symbol, start
        net = float(r.get('net_pnl', r.get('pnl', 0)) or 0)
        if r.get('reason') == 'leader_partial_reduce' or str(r.get('sub_id')).endswith('_part'):
            partials[key] += net
        else:
            closed.append((key, r, net + partials.pop(key, 0)))
            starts.pop(symbol, None)
    return [dict(r, net_pnl=round(net - fees[key], 8)) for key, r, net in closed]


def summary(rows):
    pnl = [r['net_pnl'] for r in completed(rows)]
    gains = sum(x for x in pnl if x >= 0)
    losses = -sum(x for x in pnl if x < 0)
    wins = sum(x >= 0 for x in pnl)
    return dict(n_closed=len(pnl), wins=wins, losses=len(pnl) - wins,
                n_exits=sum(kind(r) == 'CLOSE' for r in rows),
                win_rate_pct=round(100 * wins / len(pnl), 2) if pnl else None,
                profit_factor=round(gains / losses, 3) if losses else None,
                expectancy=round(sum(pnl) / len(pnl), 4) if pnl else None)
