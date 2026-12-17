"""Run with python3 -B -m unittest discover -s tests from the engine directory."""
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import binance_bot as bn
import cex_circuit_breaker as cb
import cex_funding as fund
import hl_approval as app
import hl_ledger as ledger
import hl_paper_bot as hl
import hl_resonance_bot as hlr
import hl_risk
import mom_eval
import trade_stats


class PaperTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name)
        self.path = self.base/'hl_leaders.json'
        self.trades = self.base/'trades_BN_fake.jsonl'
        self.leader = dict(code='HL_fake',name='test',address='example',status='draining',initial_capital=750)
        self.cfg = dict(pool_cash=100,leaders=[self.leader])
        self.path.write_text(json.dumps(self.cfg))
        self.st = dict(leader_code='HL_fake',open_positions={},cash_balance=740,last_equity=740,initial_capital=750,lifecycle_status='draining',peak_equity=750)
        ledger.commit_ledger(td.name,'HL_fake',self.st)

    def retire(self,code='HL_fake'):
        return app.execute_action(str(self.base),'retire',code,push_feishu=False)

    def test_repeated_retire(self):
        with ThreadPoolExecutor(4) as pool:
            for status, _ in pool.map(self.retire, ['HL_fake']*4):
                self.assertEqual(status,200)
        cfg = json.loads(self.path.read_text())
        self.assertEqual(cfg['pool_cash'],840)
        self.assertEqual(len(cfg['retired_capital_queue']),1)
        self.assertEqual(cfg['leaders'][0]['status'],'retired')

    def test_resume_after_config_replace(self):
        with patch.object(ledger,'finish_retirement',side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.retire()
        app.recover_retirements(str(self.base))
        self.assertEqual(json.loads(self.path.read_text())['pool_cash'],840)
        self.assertEqual(ledger.pending_retirements(str(self.base)),[])

    def test_resume_after_sqlite(self):
        with patch.object(app,'_write_json_atomic',side_effect=OSError('interrupted')):
            with self.assertRaises(OSError): self.retire()
        self.assertEqual(json.loads(self.path.read_text())['pool_cash'],100)
        app.recover_retirements(str(self.base))
        self.assertEqual(json.loads(self.path.read_text())['pool_cash'],840)

    def test_drain(self):
        with patch.object(hl,'BASE_DIR',str(self.base)),patch.object(hl,'CONFIG_PATH',self.path),patch.object(hl,'send_feishu'):
            hl.update_leader(self.leader,self.cfg,{}, {})
            hl.update_leader(self.leader,self.cfg,{}, {})
        self.assertEqual(json.loads(self.path.read_text())['pool_cash'],840)
        self.assertEqual(ledger.load_state(str(self.base),'HL_fake')['lifecycle_status'],'retired')

    def test_open_position_not_retired(self):
        self.st['open_positions']['a']={'margin':20}
        ledger.commit_ledger(str(self.base),'HL_fake',self.st)
        self.assertEqual(self.retire()[0],400)
        self.assertEqual(json.loads(self.path.read_text()),self.cfg)

    def test_force_retire_once(self):
        self.st['open_positions']['a']=dict(margin=10,qty=1,last_px=101,entry_px=100,inst_id='BTC',opened_at='2026-12-10T00:00:00Z',side='long')
        ledger.commit_ledger(str(self.base),'HL_fake',self.st)
        with patch.object(app.urllib.request,'urlopen',side_effect=OSError('offline')):
            for _ in range(2): self.assertEqual(app.execute_action(str(self.base),'force_retire','HL_fake',push_feishu=False)[0],200)
        self.assertEqual(len(ledger.load_events(str(self.base),'HL_fake')),1)
        self.assertAlmostEqual(json.loads(self.path.read_text())['pool_cash'],850.90)

    def test_insufficient_pool(self):
        self.cfg['pool_cash']=1
        self.path.write_text(json.dumps(self.cfg))
        (self.base/'hl_leader_scan.json').write_text(json.dumps(dict(status='ok',scan_ts=time.time(),passed=[dict(code='HL_new',address='sample')])))
        with patch.object(app,'_check_live_72h_activity',return_value=(True,'')):
            self.assertEqual(app.execute_action(str(self.base),'add_backup','HL_new',push_feishu=False)[0],409)
        self.assertEqual(json.loads(self.path.read_text()),self.cfg)

    def test_zero(self):
        self.assertTrue(cb.evaluate_trigger(dict(initial_capital=1000,last_equity=0,cash_balance=1000))[0])
        self.st.update(cash_balance=0,last_equity=0)
        ledger.commit_ledger(str(self.base),'HL_fake',self.st)
        self.retire()
        self.assertEqual(json.loads(self.path.read_text())['pool_cash'],100)

    def test_outage(self):
        for price,remaining in [(99,1),(90,0),(None,1)]:
            state = dict(self.st,initial_capital=750,leader_code='BN_fake',total_fees=0,total_realized_pnl=0,baseline_initialized=True,ignored_baseline=['ABC_long'],open_positions={'BTCUSDT_long':dict(side='long',notional=50,margin=10,lever=5,entry_px=100,inst_id='BTC-USDT-SWAP',opened_at=bn.now_iso())})
            with patch.object(bn,'TRADES_FILE',str(self.trades)),patch.object(bn,'STATE_FILE',str(self.base/'bn.json')),patch.object(bn,'fetch_leader',side_effect=TimeoutError('test timeout')),patch.object(bn,'fetch_market_prices',return_value={'BTCUSDT':price}),patch.object(bn.hl_notify,'send_trade_alert'),patch('okx_pool_engine.apply_pending_skim'):
                bn.step(state)
            self.assertEqual(len(state['open_positions']),remaining)
            self.assertIn('ABC_long',state['ignored_baseline'])
            if not remaining: self.assertIn('BTCUSDT_long',state['ignored_baseline'])
            self.assertEqual(state['last_error'],'test timeout')

    def test_partial_close(self):
        p=dict(event='CLOSE',inst_id='ANT',side='short',opened_at='t',reason='leader_partial_reduce',net_pnl=-2)
        rows=[p]*6
        self.assertEqual(trade_stats.summary(rows)['n_closed'],0)
        rows.append(dict(p,reason='leader_close',net_pnl=10))
        s=trade_stats.summary(rows)
        self.assertEqual((s['n_closed'],s['losses'],s['expectancy'],s['n_exits']),(1,1,-2,7))

    def test_funding_late_recovery(self):
        p=dict(action='OPEN',inst_id='BTC-USDT-SWAP',side='long',margin=20,lever=5,ts='2026-12-11T01:13:04Z')
        c=dict(p,action='CLOSE',ts='2026-12-11T08:01:01Z',net_pnl=1)
        self.trades.write_text(json.dumps(p)+'\n'+json.dumps(c)+'\n')
        self.st['total_realized_pnl']=0
        now = fund.millis('2026-12-11T14:00:00Z')
        def replay(): fund.settle(self.st,self.trades,'BN',now,fetch=False)
        replay()
        self.assertEqual(self.st['funding_pending'],1)
        day = now//fund.DAY*fund.DAY
        cache=self.base/'funding_cache';cache.mkdir()
        (cache/f'BN_BTCUSDT_{day}.json').write_text(json.dumps(dict(through=now,rates={day:0.2,day+4*fund.HOUR:0.001,day+8*fund.HOUR:0.002,day+12*fund.HOUR:-0.3})))
        replay(); replay()
        self.assertAlmostEqual(self.st['cash_balance'],739.7)
        self.assertEqual(self.st['funding_pending'],0)
        def append(row):
            with self.trades.open('a') as f: f.write(json.dumps(row)+'\n')
        append(self.st['funding_outbox'][0])
        fund.flush(self.st,self.trades,append)
        replay()
        rows=trade_stats.load(self.trades)
        self.assertEqual(len(rows),4)
        self.assertAlmostEqual(trade_stats.summary(rows)['expectancy'],0.7)
        self.assertAlmostEqual(self.st['cash_balance'],739.7)

    def test_vault_already_net(self):
        item=dict(group='HL金库',code='HL_VAULT_1',state=dict(initial_capital=1000,last_equity=1090,total_fees=10))
        with patch.object(mom_eval,'BASE_DIR',str(self.base)):
            e=mom_eval.evaluate_book(item,mom_eval._utc_now())
        self.assertEqual((e['friction'],e['live_adj_pnl']),(0,90))

    def test_cross_account_risk_fails_closed_on_ledger_error(self):
        state = dict(leader_code="HL_test", cash_balance=1000, initial_capital=1000, open_positions={})
        with patch.object(hl_risk.hl_ledger, "load_all_states", side_effect=OSError("db unavailable")):
            with self.assertRaisesRegex(RuntimeError, "cross-account risk ledger unavailable"):
                hl_risk.cap_margin_by_risk(str(self.base), state, "BTC", "long", 100, 3, {})

    def test_resonance_partial_dex_failure_preserves_cached_vote(self):
        now = time.time()
        state = {
            "raw_prev_positions": {"leader": {"BTC": "long"}},
            "trader_last_votes": {"leader": {"BTC": {"side": "long", "entry_px": 100.0, "val": 1000.0}}},
            "trader_last_ok_ts": {"leader": now - 5},
        }
        partial = {
            "assetPositions": [],
            "marginSummary": {"accountValue": "20000"},
            "_failed_dexes": {"xyz"},
        }
        result = hlr.poll_consensus(
            {"signal_pool": [{"name": "leader"}]},
            {},
            state,
            now,
            pool_raw=[("leader", "0xabc", partial, None, now)],
        )
        ok_cnt, fail_cnt, _, _, _, _, hold_votes, _ = result
        self.assertEqual((ok_cnt, fail_cnt), (0, 1))
        self.assertEqual(hold_votes["BTC"]["long"], ["leader"])
        self.assertEqual(state["raw_prev_positions"]["leader"], {"BTC": "long"})

    def test_calmar_is_continuous_at_minimum_window(self):
        now = datetime(2026, 12, 17, tzinfo=timezone.utc)
        values = []
        with patch.object(mom_eval, "BASE_DIR", str(self.base)):
            for days in (29.9, 30.0):
                state = {
                    "initial_capital": 1000,
                    "last_equity": 1010,
                    "peak_equity": 1010,
                    "max_drawdown_pct": 5,
                    "started_at": (now - timedelta(days=days)).isoformat(),
                    "last_poll_at": now.isoformat(),
                }
                result = mom_eval.evaluate_book(
                    {"group": "HL单人", "code": f"HL_calmar_{days}", "state": state},
                    now,
                )
                values.append(result["calmar"])
        self.assertLess(abs(values[1] - values[0]), 0.05)

    def test_stale_book_cannot_graduate(self):
        now = datetime(2026, 12, 17, tzinfo=timezone.utc)
        state = {
            "initial_capital": 1000,
            "last_equity": 1100,
            "peak_equity": 1100,
            "max_drawdown_pct": 1,
            "started_at": (now - timedelta(days=45)).isoformat(),
            "last_poll_at": (now - timedelta(hours=1)).isoformat(),
        }
        with patch.object(mom_eval, "BASE_DIR", str(self.base)):
            result = mom_eval.evaluate_book(
                {"group": "HL单人", "code": "HL_stale", "state": state},
                now,
            )
        self.assertNotEqual(result["grad_status"], "ready")
        self.assertIn("数据过期", result["grad_note"])
