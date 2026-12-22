"""The watchdog never creates evidence or paper trades; tests use temp fixtures."""
import csv
import json
import os
import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from checkpoint_watchdog import inspect, recover, checked_receipt, wait_for_checkpoint
from entry_schedule import SIP_DELAY, session_slots, plan_path, receipt_path, registration_expires
from paper_engine import digest


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.at = session_slots(date(2026, 12, 22))[0]
        self.now = self.at - timedelta(hours=2)
        self.ledger = self.root/'trades.csv'
        self.ledger.write_text('trade_id,symbol,status,plan_sha256,rr_at_entry,registered_at_jst,tracked_through_jst,entry_price,quote_source\n')
        mock = patch('review_continuity.pending_stage', return_value=None)
        self.stage = mock.start()
        self.addCleanup(mock.stop)

    def write(self, path, data, key):
        data[key] = digest(data)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return data

    def research(self):
        return self.write(self.root/'research/2026-12-22.json',
                          {'decision_time_jst': self.at.isoformat()}, 'snapshot_sha256')

    def plan(self, at=None, plans=None):
        at = at or self.at
        return self.write(plan_path(self.root, at),
                          {'decision_time_jst':at.isoformat(), 'prepared_at':self.now.isoformat(),
                           'plans':plans or [], 'audit':[]}, 'sha256')

    def receipt(self, plan, at=None, report=None):
        at = at or self.at
        value = {'decision_time_jst':at.isoformat(), 'status':'NO_VERIFIED_PLANS',
                 'registered':0, 'may_register':False, 'prices':[]}
        value.update(report or {})
        return self.write(receipt_path(self.root, at),
                          {'decision_time_jst':at.isoformat(), 'plan_sha256':digest(plan),
                           'observed_at':(at+SIP_DELAY).isoformat(), 'report':value}, 'sha256')

    def test_missing_research_detected_without_upstream_event(self):
        r = inspect(self.now, self.root)
        self.assertEqual((r['phase'],r['reason']), ('prepare','MISSING_CURRENT_RESEARCH'))
        self.assertIsNone(inspect(self.at-timedelta(hours=7),self.root)['phase'])
        self.assertIsNone(inspect(self.now+timedelta(days=4),self.root)['phase'])

    def test_missing_plan_and_zero_approved_plan_execute(self):
        self.research()
        self.assertEqual(inspect(self.now,self.root)['reason'],'PREPARE_NEXT_CHECKPOINT')
        self.plan()
        self.assertIsNone(inspect(self.now,self.root)['phase'])
        self.assertEqual(inspect(self.at,self.root)['reason'],'CHECKPOINT_LAUNCH_MISSING')
        self.assertEqual(inspect(self.at+SIP_DELAY,self.root)['reason'],'RECOVER_DUE_CHECKPOINT')

    def test_new_review_and_early_relay(self):
        self.research()
        self.plan()
        self.stage.return_value = 'INTAKE'
        self.assertEqual(inspect(self.now,self.root)['reason'],'PREPARE_NEXT_CHECKPOINT')
        self.stage.return_value = None
        self.assertIsNone(inspect(self.now,self.root, 'other')['phase'])
        self.assertEqual(inspect(self.now,self.root,self.at.isoformat())['reason'],'RENEW_CHECKPOINT_WAKE')

    def test_missed_plan_never_backfilled(self):
        self.research()
        r = inspect(self.at+SIP_DELAY,self.root)
        self.assertEqual(r['checkpoints'][0]['status'],'MISSED_PREDECISION_PLAN_NO_RETROACTIVE_ENTRY')
        self.assertEqual(r['next_checkpoint_jst'],(self.at+timedelta(hours=1)).isoformat())
        self.assertFalse(plan_path(self.root,self.at).exists())

    def test_receipt_and_next_plan_prevent_duplicates(self):
        self.research()
        plan = self.plan()
        self.plan(self.at+timedelta(hours=1))
        self.receipt(plan)
        r = inspect(self.at+SIP_DELAY,self.root)
        self.assertIsNone(r['phase'])
        self.assertEqual(r['checkpoints'][0]['status'],'RECEIPT_VERIFIED')
        self.assertEqual(r['checkpoints'][0]['registered'],0)

    def test_expired_checkpoint_cannot_be_registered(self):
        self.research()
        self.plan()
        self.plan(self.at+timedelta(hours=1))
        r=inspect(registration_expires(self.at),self.root)
        self.assertEqual(r['checkpoints'][0]['status'],'EXPIRED_WITHOUT_RECEIPT')
        self.assertNotEqual(r.get('next_checkpoint_jst'),self.at.isoformat())

    def test_tampered_receipt_is_not_completion(self):
        self.research()
        p=self.plan()
        r=self.receipt(p)
        r['report']['registered']=1
        receipt_path(self.root,self.at).write_text(json.dumps(r))
        with self.assertRaisesRegex(ValueError,'proof mismatch'):
            checked_receipt(self.root,self.at,p)

    def test_quote_audit_ledger_and_rr(self):
        self.research()
        frozen={'symbol':'TEST'}
        p=self.plan(plans=[frozen])
        tid='TEST-'+self.at.isoformat()
        quote={'symbol':'TEST','status':'REFERENCE_OBSERVED','price':100,'source':'fixture',
               'market_time':self.at.isoformat(),'retrieved_at':(self.at+SIP_DELAY).isoformat()}
        audit={'symbol':'TEST','status':'REGISTERED','trade_id':tid,
               'decision_time_jst':self.at.isoformat(),'rr':2}
        report={'status':'VERIFIED_INPUT_READY','registered':1,'may_register':True,
                'prices':[quote],'entry_audit':[audit]}
        self.receipt(p,report=report)
        with self.assertRaisesRegex(ValueError,'ledger registration mismatch'):
            checked_receipt(self.root,self.at,p)
        with self.ledger.open('a') as f:
            f.write(f'{tid},TEST,OPEN,{digest(frozen)},2,{(self.at+SIP_DELAY).isoformat()},,100,fixture\n')
        result=checked_receipt(self.root,self.at,p)
        self.assertEqual(result['registered'],1)
        self.assertEqual(result['entry_audit'][0]['rr'],2)
        self.assertEqual(result['prices'][0]['price'],100)

    def test_verified_price_without_entry_audit_is_not_complete(self):
        p=self.plan(plans=[{'symbol':'TEST'}])
        self.receipt(p,report={'status':'VERIFIED_INPUT_READY',
                     'prices':[{'symbol':'TEST','status':'REFERENCE_OBSERVED'}]})
        with self.assertRaisesRegex(ValueError,'missing entry decision'):
            checked_receipt(self.root,self.at,p)

    def test_wait_for_existing_frozen_checkpoint_only(self):
        self.plan()
        t=[self.at]
        def sleep(seconds): t[0]+=timedelta(seconds=seconds)
        wait_for_checkpoint(self.at,self.root,clock=lambda:t[0],sleep=sleep)
        self.assertEqual(t[0],self.at+SIP_DELAY)
        with self.assertRaisesRegex(ValueError,'prospectively frozen'):
            wait_for_checkpoint(self.at+timedelta(hours=1),self.root,clock=lambda:t[0],sleep=sleep)

    @patch.dict(os.environ,GITHUB_REPOSITORY='test/repo')
    @patch('checkpoint_watchdog.scan_busy')
    @patch('checkpoint_watchdog.api_runs',return_value=[])
    def test_serial_gate_rechecks_active_scan_and_latest_main(self,review,busy):
        commands=[]
        revision=['same','same']
        def command(args,**kw):
            commands.append(args)
            return SimpleNamespace(stdout=revision[1 if args[-1]=='FETCH_HEAD' else 0])
        busy.side_effect=[True]
        self.assertEqual(recover(self.now,self.root,command)['dispatch'],'SCAN_ALREADY_ACTIVE')
        busy.side_effect=[False,True]
        self.assertEqual(recover(self.now,self.root,command)['dispatch'],'SCAN_ALREADY_ACTIVE')
        busy.side_effect=[False,False]
        self.assertEqual(recover(self.now,self.root,command)['dispatch'],'DISPATCHED')
        self.assertEqual(commands[-1],['gh','workflow','run','scan.yml','--ref','main','-f','phase=prepare'])
        busy.side_effect=[False]
        revision[1]='updated'
        self.assertEqual(recover(self.now,self.root,command)['dispatch'],'MAIN_ADVANCED_RECHECK_REQUIRED')
        self.assertEqual(sum(x[:2]==['gh','workflow'] for x in commands),1)
        busy.side_effect=[False]
        review.return_value=[{'status':'in_progress'}]
        self.assertEqual(recover(self.now,self.root,command)['dispatch'],'SOURCE_REVIEW_ALREADY_ACTIVE')

    @patch.dict(os.environ,GITHUB_REPOSITORY='test/repo')
    @patch('checkpoint_watchdog.scan_busy',return_value=False)
    @patch('checkpoint_watchdog.api_runs',return_value=[])
    def test_due_dispatch_has_exact_frozen_checkpoint(self,review,busy):
        self.research(); self.plan()
        calls=[]
        def command(args,**kw):
            calls.append(args)
            return SimpleNamespace(stdout='same')
        self.assertEqual(recover(self.at,self.root,command)['dispatch'],'DISPATCHED')
        self.assertEqual(calls[-1][-4:],['-f','phase=cycle','-f','checkpoint_jst='+self.at.isoformat()])

    def test_postclose_preserves_paper_tracking(self):
        self.research()
        last=session_slots(date(2026,12,22))[-1]
        with self.ledger.open('a') as f:
            f.write(f'old,TEST,OPEN,,,,{self.at.isoformat()}\n')
        result=inspect(registration_expires(last),self.root)
        self.assertEqual(result['reason'],'POST_CLOSE_TRACKING_DUE')
