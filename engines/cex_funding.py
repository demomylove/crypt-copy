"""Replay held intervals from paper fills. Network workers only write rate cache.
The trading process alone changes cash and writes a recoverable event outbox.
"""
import io
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import trade_stats

HOUR = 3600000
DAY = 24 * HOUR
# Deployment of the original funding model. Do not restate earlier strategies.
START = int(datetime(2026,12,9,17,tzinfo=timezone.utc).timestamp() * 1000)
_worker = None
_retry = {}
_blocked = {}


def millis(ts):
    return int(datetime.fromisoformat(ts.replace('Z','+00:00')).timestamp() * 1000)


def _get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent':'paper-accounting/1.0'}), timeout=8) as r:
        return r.read()


def _rates(venue, symbol, day, now):
    date = datetime.fromtimestamp(day/1000, timezone.utc)
    if venue == 'BN' and date.strftime('%Y%m') < datetime.fromtimestamp(now/1000, timezone.utc).strftime('%Y%m'):
        key = f'{symbol}-fundingRate-{date:%Y-%m}'
        url = f'https://data.binance.vision/data/futures/um/monthly/fundingRate/{symbol}/{key}.zip'
        try:
            with zipfile.ZipFile(io.BytesIO(_get(url))) as z:
                lines = z.read(z.namelist()[0]).decode().splitlines()
            return [(int(t),float(r)) for t,_,r,*_ in (line.split(',') for line in lines[1:])]
        except (OSError, ValueError, zipfile.BadZipFile):
            pass
    if _blocked.get(venue,0) > time.time():
        return []
    # A day fits in one response even at hourly frequency.
    query = f'symbol={symbol}&startTime={day}&endTime={min(day+DAY-1,now)}&limit=200'
    if venue == 'BN':
        data = json.loads(_get('https://fapi.binance.com/fapi/v1/fundingRate?' + query))
        return [(int(r['fundingTime']),float(r['fundingRate'])) for r in data]
    data = json.loads(_get('https://api.bybit.com/v5/market/funding/history?category=linear&' + query))
    if data['retCode'] != 0:
        raise ValueError('Bybit retCode %s' % data['retCode'])
    return [(int(r['fundingRateTimestamp']),float(r['fundingRate'])) for r in data['result']['list']]


def _refresh(jobs):
    for path,(venue,symbol,day) in jobs.items():
        if _retry.get(path,0) > time.time():
            continue
        now = int(time.time()*1000)
        _retry[path] = time.time()+900
        try:
            rates = _rates(venue,symbol,day,now)
            # Require an actual record for the date. Never synthesize missing rates.
            rates = {t:r for t,r in rates if day<=t<day+DAY and math.isfinite(r)}
            if not rates:
                continue
            path.parent.mkdir(exist_ok=True)
            tmp = path.with_suffix(f'.{os.getpid()}.tmp')
            tmp.write_text(json.dumps({'rates':rates, 'through':min(now-300000,day+DAY-1)}))
            tmp.replace(path)
        except urllib.error.HTTPError as exc:
            if exc.code in (403,451,429):
                _blocked[venue] = time.time() + (3600*6 if exc.code != 429 else 900)
            print(f'funding {venue} {symbol}: HTTP {exc.code}, pending', flush=True)
        except Exception as exc:
            print(f'funding {venue} {symbol}: {exc}, pending', flush=True)


def intervals(rows, state, now):
    opened = {}
    for raw in rows:
        r = trade_stats.normalize(raw)
        key = (r.get('inst_id'),r.get('side'))
        if r['event']=='OPEN':
            opened[key]=r
        elif r['event']=='CLOSE' and key in opened:
            yield opened.pop(key), millis(r['closed_at'])
    for p in state['open_positions'].values():
        yield p, now+1


def settle(state, trades, venue, now=None, fetch=True):
    global _worker
    now = now or int(time.time()*1000)
    rows = trade_stats.load(trades)
    out = state.setdefault('funding_outbox', [])
    seen = {(r.get('inst_id'), r.get('side'), int(r['funding_ts']))
            for r in rows+out if trade_stats.kind(r)=='FUNDING' and r.get('funding_ts')}
    jobs = {}
    pending = []
    for p,end in intervals(rows, state, now):
        name,side = p['inst_id'],p['side']
        sym = name.replace('-USDT-SWAP','USDT')
        if not re.fullmatch(r'[\w-]+',sym):
            raise ValueError('invalid funding symbol')
        start = max(START, millis(p['opened_at']))
        # Only query dates crossing a possible hourly settlement. Charge actual timestamps.
        first = (start//HOUR+1)*HOUR
        if first >= end:
            continue
        for day in range(first//DAY*DAY,end,DAY):
            through = min(day+DAY-1, (end-1)//HOUR*HOUR)
            path = Path(trades).parent / 'funding_cache' / f'{venue}_{sym}_{day}.json'
            try:
                data = json.loads(path.read_text())
            except (OSError,ValueError):
                data = {}
            if data.get('through',0) < through or not data.get('rates'):
                pending.append(dict(symbol=sym,side=side,opened_at=p['opened_at'],day_ms=day,through=through))
                jobs[path]=(venue,sym,day)
            for ts,rate in sorted(data.get('rates',{}).items()):
                t = int(ts)
                if not (day<=t<day+DAY and start<t<end and t<=data['through']):
                    continue
                if (name,side,t) in seen:
                    continue
                notional = float(p['notional'])
                amount = round(notional*float(rate)*(1 if side=='long' else -1),8)
                if not math.isfinite(amount):
                    raise ValueError('invalid funding amount')
                seen.add((name,side,t))
                event = dict(event='FUNDING', action='FUNDING', inst_id=name, side=side,
                             event_id=f'{venue}:{name}:{side}:{t}', funding_ts=t,
                             position_opened_at=p['opened_at'], amount=amount, notional=notional,
                             rate=rate, ts=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
                out.append(event)
                state['cash_balance'] -= amount
                state['total_realized_pnl'] -= amount
                state['total_funding'] = round(state.get('total_funding',0)+amount,8)
                if end == now+1:
                    p['funding_paid'] = round(p.get('funding_paid',0)+amount,8)
                    p['last_funding_ts'] = max(p.get('last_funding_ts',0),t)
    state['funding_pending'] = len(pending)
    state['funding_windows'] = pending
    state['funding_status'] = 'pending' if pending else 'ok'
    if fetch and any(_retry.get(p,0)<=time.time() for p in jobs) and (_worker is None or not _worker.is_alive()):
        _worker = threading.Thread(target=_refresh,args=(jobs,),daemon=True)
        _worker.start()


def flush(state, trades, append):
    # Called only AFTER the state with the cash delta and outbox has been replaced.
    if state.get('funding_outbox'):
        written = {row.get('event_id') for row in trade_stats.load(trades)}
        for event in state['funding_outbox']:
            if event['event_id'] not in written:
                append(event)
        state['funding_outbox'] = []
