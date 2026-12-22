"""Hourly entries use fictional evidence only, under temporary directories."""
import contextlib
import csv
import io
import json
import unittest
from datetime import date,timedelta,timezone
from unittest.mock import Mock, patch
from pathlib import Path

from entry_schedule import session_slots,next_slot,session_date,plan_path
from rolling_runner import cycle,prepare_next
from cycle_recovery import recovery_slot
from entry_schedule import SIP_DELAY, receipt_path
from daily_runner import prepare_plans,reconcile,recover_missing_research
from market_provider import probe_entry_history
from approve_review import approve
from review_intake import load_confirmed_review
from paper_engine import digest,run,register
import test_review_intake as review_fixtures
from test_strategy_rules import AT
from test_price_policy import history


class ScheduleTests(unittest.TestCase):
    def test_dst_midnight_early_close_and_weekend(self):
        winter=session_slots(date(2026,11,5));summer=session_slots(date(2026,7,6))
        self.assertEqual((len(winter),winter[0].hour,winter[-1].hour),(7,23,5))
        self.assertEqual((len(summer),summer[0].hour,summer[-1].hour),(7,22,4))
        self.assertEqual(session_date(winter[-1]),'2026-11-05')
        self.assertEqual(len(session_slots(date(2026,11,27))),4)
        self.assertEqual(session_slots(date(2026,11,7)),[])
        self.assertEqual(session_slots(date(2026,12,25)),[])
    def test_next_slot_never_selects_a_known_past_price(self):
        self.assertEqual(next_slot(AT),AT+timedelta(hours=1))
        self.assertGreater(next_slot(session_slots(date(2026,10,23))[-1]),AT+timedelta(days=2))

    def test_cycle_recovers_missing_current_research_with_existing_scans(self):
        from tempfile import TemporaryDirectory
        now = AT - timedelta(hours=2)
        with TemporaryDirectory() as directory:
            research = Path(directory) / f'{session_date(now)}.json'
            with patch('review_workflow.current_research_path', return_value=research), \
                    patch('daily_runner.subprocess.run') as command, \
                    patch('daily_runner.freeze_research', return_value={'decision_time_jst': AT.isoformat()}) as freeze, \
                    patch('review_workflow.connected_run') as collect:
                recover_missing_research(now, clock=lambda:now)
                self.assertEqual([call.args[0][-1] for call in command.call_args_list], ['scanner.py', 'review.py'])
                freeze.assert_called_once_with(now, collect_official=True)
                self.assertFalse(collect.call_args.kwargs['allow_automated'])
                research.touch()
                recover_missing_research(now, clock=lambda:now)
                self.assertEqual(command.call_count, 2)


class RollingTests(unittest.TestCase):
    def setUp(self):
        self.f=review_fixtures.ReviewIntakeTests();self.f.setUp();self.addCleanup(self.f.tearDown)
        self.root=self.f.root;self.out=self.root/'output';self.out.mkdir()
        self.f.path.unlink()
        self.expiry=session_slots(AT.date())[-1]
        self.packet={**self.f.packet,'approval_scope':'US_REGULAR_SESSION','decision_time_jst':self.expiry.isoformat()}
        row={**self.f.row,'secondary_status':'二次調査候補'}
        research={'kind':'RESEARCH_ONLY','decision_time_jst':AT.isoformat(),
                  'prepared_at':self.f.now.isoformat(),'rows':[row],'source_sha256':digest([row]),
                  'financials':{'TEST':self.f.financials},'market_data':{'TEST':{
                      'symbol':'TEST','retrieved_at':self.f.now.isoformat(),'bars':self.f.bars}}}
        research['snapshot_sha256']=digest(research)
        folder=self.root/'research';folder.mkdir()
        (folder/(AT.date().isoformat()+'.json')).write_text(json.dumps(research))
    def approve(self):
        draft={'kind':'SOURCE_REVIEW_DRAFT','packet':self.packet};key=digest(draft)
        folder=self.root/'review_drafts';folder.mkdir(exist_ok=True)
        (folder/(key+'.json')).write_text(json.dumps(draft))
        return approve(key,'fixture-owner',self.f.now,self.root)
    def plan(self,at):
        return prepare_plans(self.f.now,self.root,self.out,at=at,rolling=True)
    def test_open_position_skips_entry_without_revoking_source_approval(self):
        self.approve()
        ledger=self.root/'trades.csv'
        ledger.write_text('symbol,status\nTEST,OPEN\n')
        report=self.plan(AT)
        self.assertFalse(report['plans'])
        self.assertEqual(report['audit'][0]['status'],'ALREADY_OPEN')
        self.assertEqual(ledger.read_text(),'symbol,status\nTEST,OPEN\n')
        ledger.write_text('symbol,status\nTEST,CLOSED\n')
        self.assertEqual(len(self.plan(AT)['plans']),1)
    def test_explicit_daily_approval_survives_jst_midnight_but_not_next_session(self):
        self.approve();at=AT+timedelta(hours=1)
        report=self.plan(at)
        self.assertEqual(len(report['plans']),1)
        self.assertTrue(plan_path(self.root,at).exists())
        self.assertEqual(report['plans'][0]['official_review']['review_packet_sha256'],digest(json.loads(self.f.path.read_text())))
        self.assertIsNone(load_confirmed_review('TEST',self.f.financials,AT+timedelta(days=3),self.f.now,self.root,session_scope=True))
    def test_exact_time_approval_cannot_silently_gain_daily_scope(self):
        self.packet.pop('approval_scope');self.packet['decision_time_jst']=AT.isoformat();self.approve()
        self.assertEqual(self.plan(AT+timedelta(hours=1))['plans'],[])
    def test_changed_financial_hash_or_approval_after_slot_cannot_make_plan(self):
        self.approve()
        self.f.financials['evidence_sha256']='c'*64
        with self.assertRaisesRegex(ValueError,'financial evidence'):
            load_confirmed_review('TEST',self.f.financials,AT,self.f.now,self.root,session_scope=True)
        with self.assertRaises(ValueError):self.plan(self.f.now-timedelta(minutes=1))
    def test_invalid_daily_expiry_is_rejected_without_approval(self):
        self.packet['decision_time_jst']=AT.isoformat()
        with self.assertRaises(ValueError):self.approve()
        self.assertFalse(self.f.path.exists())
    def test_owner_delegated_review_is_truthfully_identified_and_source_checked(self):
        self.approve()
        packet=json.loads(self.f.path.read_text())
        packet.update(kind='DELEGATED_SOURCE_REVIEW',reviewer_id='codex-delegated',
                      delegation_id='owner_20261107_paper_only')
        self.f.path.write_text(json.dumps(packet))
        report=self.plan(AT+timedelta(hours=1))
        self.assertEqual(report['plans'][0]['official_review']['review_kind'],'DELEGATED_SOURCE_REVIEW')
        for key,value in [('delegation_id','unapproved'),('reviewer_id','owner')]:
            bad={**packet,key:value};self.f.path.write_text(json.dumps(bad))
            self.assertEqual(self.plan(AT+timedelta(hours=1))['plans'],[])
        packet['assertions']['decline_explanation_verified']['value']=False
        self.f.path.write_text(json.dumps(packet))
        self.assertEqual(self.plan(AT+timedelta(hours=1))['plans'],[])
    def test_hourly_entry_uses_verified_slot_price_after_midnight(self):
        self.approve();at=AT+timedelta(hours=1);self.plan(at);now=at+timedelta(minutes=19)
        row=dict(t=(at-timedelta(seconds=1)).astimezone(timezone.utc).isoformat(),p=100,c=['@'],z='C',i=1,x='V')
        evidence=history([row]);evidence['decision_time_jst']=at.isoformat()
        result=reconcile(now,self.root,self.out,at=at,rolling=True,fetch_probe=lambda *a:evidence,
            clock=lambda:now,fetch_corporate=lambda *a:{'clear':True},
            disclosure_fetcher=lambda *a:{'status':'NO_NEW_SEC_FILINGS_OBSERVED'})
        self.assertEqual(result['status'],'VERIFIED_INPUT_READY')
        with contextlib.redirect_stdout(io.StringIO()):run(now,root=self.root,out=self.out)
        rows=list(csv.DictReader((self.root/'trades.csv').read_text().splitlines()))
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['entry_time_jst'],at.isoformat())
        self.assertEqual(rows[0]['entry_price'],'100.0')
        incoming=json.loads((self.out/'verified_evidence.json').read_text())
        ledger,audit=register(rows,incoming['plans'],incoming['quotes'],now)
        self.assertEqual(len(ledger),1)
        later={**incoming['plans'][0],'decision_time_jst':(at+timedelta(hours=1)).isoformat()}
        closed=[{**rows[0],'status':'CLOSED'}]
        ledger,audit=register(closed,[later],[],now+timedelta(hours=1))
        self.assertEqual(len(ledger),1)
        self.assertIn('already registered',audit[0]['reason'])

    def test_paid_sip_unavailable_uses_iex_in_same_window_and_registers_through_engine(self):
        self.approve()
        at = AT + timedelta(hours=1)
        self.plan(at)
        now = at + SIP_DELAY
        row = dict(t=(at-timedelta(seconds=1)).astimezone(timezone.utc).isoformat(), p=100,
                   c=['@'], z='C', i=1, x='V')
        evidence = {**history([row]), 'decision_time_jst':at.isoformat(), 'feed':'iex'}
        upstream = Mock(side_effect=[{'status':'HTTP_ERROR','http_status':403}, evidence])
        result = reconcile(now, self.root, self.out, at=at, rolling=True,
            fetch_probe=lambda *args:probe_entry_history(*args, fetch_history=upstream), clock=lambda:now,
            fetch_corporate=lambda *args:{'clear':True},
            disclosure_fetcher=lambda *args:{'status':'NO_NEW_SEC_FILINGS_OBSERVED'})
        self.assertEqual(upstream.call_args.kwargs, {'feed':'iex'})
        self.assertEqual(result['prices'][0]['source'], 'Alpaca historical IEX')
        with contextlib.redirect_stdout(io.StringIO()):
            run(now,root=self.root,out=self.out)
        rows = list(csv.DictReader((self.root/'trades.csv').read_text().splitlines()))
        self.assertEqual([(r['symbol'],r['quote_source']) for r in rows], [('TEST','Alpaca historical IEX')])

    def test_public_price_registers_at_observation_and_round_trips(self):
        from public_price import BASE
        import requests
        self.approve()
        at = AT + timedelta(hours=1)
        self.plan(at)
        now = at + timedelta(minutes=27)
        meta = {'symbol':'TEST', 'currency':'USD', 'regularMarketPrice':100,
                'regularMarketTime':int((now-timedelta(minutes=20)).timestamp())}
        response = Mock(status_code=200)
        response.json.return_value = {'chart':{'error':None, 'result':[{'meta':meta}]}}
        with patch('market_provider.probe_entry_history', return_value={'status':'NO_TRADES'}), \
                patch.object(requests.sessions.Session, 'request', return_value=response):
            result = reconcile(now, self.root, self.out, at=at, rolling=True, clock=lambda:now,
                fetch_corporate=lambda *a:{'clear':True},
                disclosure_fetcher=lambda *a:{'status':'NO_NEW_SEC_FILINGS_OBSERVED'})
        self.assertEqual(result['prices'][0]['source'], BASE + 'TEST')
        with contextlib.redirect_stdout(io.StringIO()):
            run(now, root=self.root, out=self.out)
            run(now+timedelta(days=1), root=self.root, out=self.out)
        rows = list(csv.DictReader((self.root/'trades.csv').read_text().splitlines()))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['entry_time_jst'], now.isoformat())
        self.assertEqual(rows[0]['tracked_through_jst'], now.isoformat())
        incoming = json.loads((self.out/'verified_evidence.json').read_text())
        for late in (now+timedelta(microseconds=1), at+timedelta(hours=2)):
            rows, audit = register([], incoming['plans'], incoming['quotes'], late)
            self.assertFalse(rows)
            self.assertEqual(audit[0]['status'], 'BLOCKED')

    def test_decline_block_preserves_quote_source_and_never_registers(self):
        self.approve();at=AT+timedelta(hours=1)
        self.plan(at);now=at+timedelta(minutes=19)
        row=dict(t=(at-timedelta(seconds=1)).astimezone(timezone.utc).isoformat(),
                 p=97,c=['@'],z='C',i=1,x='V')
        evidence={**history([row]),'decision_time_jst':at.isoformat()}
        result=reconcile(now,self.root,self.out,at=at,rolling=True,
            fetch_probe=lambda *a:evidence,clock=lambda:now,
            fetch_corporate=lambda *a:self.fail('blocked entry cannot reach registration preflight'),
            disclosure_fetcher=lambda *a:{'status':'NO_NEW_SEC_FILINGS_OBSERVED'})
        item=result['prices'][0]
        self.assertEqual(item['status'],'ENTRY_DECLINE_BLOCKED')
        self.assertTrue(item['source'])
        self.assertEqual(item['previous_close'],self.f.bars[-1]['close'])
        self.assertEqual(result['verified_quote_count'],0)
        incoming=json.loads((self.out/'verified_evidence.json').read_text())
        self.assertFalse(incoming['quotes'])
        with contextlib.redirect_stdout(io.StringIO()):run(now,root=self.root,out=self.out)
        rows=list(csv.DictReader((self.root/'trades.csv').read_text().splitlines()))
        self.assertFalse(rows)

    def test_new_validated_review_wakes_cycle_when_no_plan_has_ever_been_created(self):
        self.approve()
        now = AT - timedelta(hours=2)
        at, wake = recovery_slot(now, now, self.root)
        self.assertEqual(at, next_slot(now))
        self.assertEqual(wake, at - timedelta(minutes=25))
        self.assertEqual(recovery_slot(now, now, self.root, review_completed=True), (at, now))
        frozen = {'plans': [{'symbol': 'TEST'}], 'decision_time_jst': at.isoformat(),
                  'prepared_at': now.isoformat()}
        frozen['sha256'] = digest(frozen)
        path = plan_path(self.root, at)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(frozen))
        self.assertIsNone(recovery_slot(now, now, self.root, review_completed=True))
        (self.f.path.parent/'NEW.json').write_text('{}')
        self.assertEqual(recovery_slot(now, now, self.root, review_completed=True), (at, now))
    def test_new_disclosure_and_missing_price_never_create_verified_entry(self):
        self.approve();at=AT+timedelta(hours=1);self.plan(at);now=at+timedelta(minutes=20)
        result=reconcile(now,self.root,self.out,at=at,rolling=True,
            fetch_probe=Mock(side_effect=AssertionError('vetoed plan must not request a price')),
            clock=lambda:now,disclosure_fetcher=lambda *a:{'status':'BLOCKED_NEW_DISCLOSURES'})
        self.assertEqual(result['status'],'NO_VERIFIED_PLANS')
        result=reconcile(now,self.root,self.out,at=at,rolling=True,
            fetch_probe=lambda *a:{'status':'MISSING_CREDENTIALS'},clock=lambda:now,
            disclosure_fetcher=lambda *a:{'status':'NO_NEW_SEC_FILINGS_OBSERVED'})
        self.assertEqual(json.loads((self.out/'verified_evidence.json').read_text())['quotes'],[])
        with contextlib.redirect_stdout(io.StringIO()):run(now,root=self.root,out=self.out)
        self.assertEqual(list(csv.DictReader((self.root/'trades.csv').read_text().splitlines())),[])
    def test_missing_plan_is_not_backfilled_and_completed_slot_is_not_requeried(self):
        self.approve();self.plan(AT)
        now=AT+timedelta(hours=1,minutes=10)
        reconcile_mock=Mock(return_value={'status':'NO_VERIFIED_PLANS'})
        prepare_mock=Mock(return_value={'status':'fixture'})
        cycle(now,self.root,self.out,reconcile_fn=reconcile_mock,prepare_fn=prepare_mock)
        self.assertEqual(reconcile_mock.call_count,1)
        self.assertFalse(plan_path(self.root,AT+timedelta(hours=1)).exists())
        cycle(now,self.root,self.out,reconcile_fn=reconcile_mock,prepare_fn=prepare_mock)
        self.assertEqual(reconcile_mock.call_count,1)
    def test_late_plan_completion_removes_unusable_checkpoint(self):
        self.approve()
        with self.assertRaisesRegex(ValueError,'completed after checkpoint'):
            prepare_next(self.f.now,self.root,self.out,clock=lambda:AT+timedelta(seconds=1))
        self.assertFalse(plan_path(self.root,AT).exists())

    def test_missing_cron_and_failed_wake_recover_without_reopening_old_sessions(self):
        self.approve()
        self.plan(AT)
        due=AT+SIP_DELAY
        self.assertEqual(recovery_slot(due+timedelta(minutes=4),self.f.now,self.root),(AT,due))
        self.assertEqual(recovery_slot(due+timedelta(minutes=4),due,self.root),
                         (AT,due+timedelta(minutes=8)))
        later=AT+timedelta(hours=1)
        retry=due+timedelta(minutes=8)
        self.assertEqual(recovery_slot(retry,retry,self.root),(AT,retry+timedelta(minutes=8)))
        from entry_schedule import registration_expires
        self.assertNotEqual(recovery_slot(registration_expires(AT),retry,self.root)[0],AT)
        path=receipt_path(self.root,AT)
        path.parent.mkdir(parents=True)
        path.touch()
        self.assertNotEqual(recovery_slot(due,self.f.now,self.root),(AT,due))
        self.assertIsNone(recovery_slot(AT+timedelta(days=1),self.f.now,self.root))

    def test_temporary_sec_failure_does_not_close_slot_and_next_plan_is_prepared(self):
        self.approve();self.plan(AT)
        now=AT+SIP_DELAY
        reconcile_mock=Mock(return_value={'status':'NO_VERIFIED_PLANS','disclosure_checks':[
            {'status':'BLOCKED_DISCLOSURE_ACQUISITION'}]})
        cycle(now,self.root,self.out,reconcile_fn=reconcile_mock)
        self.assertFalse(receipt_path(self.root,AT).exists())
        self.assertTrue(plan_path(self.root,AT+timedelta(hours=1)).exists())
        reconcile_mock.return_value={'status':'NO_VERIFIED_PLANS','disclosure_checks':[
            {'status':'BLOCKED_NEW_DISCLOSURES'}]}
        cycle(now+timedelta(minutes=8),self.root,self.out,reconcile_fn=reconcile_mock)
        self.assertTrue(receipt_path(self.root,AT).exists())

    def test_complete_history_without_eligible_trade_closes_only_that_slot(self):
        self.approve();self.plan(AT)
        now=AT+SIP_DELAY
        def observed(*args,**kwargs):
            row=dict(t=(AT-timedelta(seconds=1)).astimezone(timezone.utc).isoformat(),p=100,
                     c=['I'],z='C',i=1,x='V')
            return reconcile(*args,**kwargs, fetch_probe=lambda *a:history([row]),
                             disclosure_fetcher=lambda *a:{'status':'NO_NEW_SEC_FILINGS_OBSERVED'})
        with contextlib.redirect_stdout(io.StringIO()):
            cycle(now,self.root,self.out,clock=lambda:now,reconcile_fn=observed)
        receipt=json.loads(receipt_path(self.root,AT).read_text())
        self.assertEqual(receipt['report']['prices'][0]['status'],'NO_ELIGIBLE_SIP_TRADE')
        self.assertEqual(receipt['report']['registered'],0)
        self.assertTrue(plan_path(self.root,AT+timedelta(hours=1)).exists())

    def test_late_refresh_preserves_preexisting_plan(self):
        self.approve();self.plan(AT)
        saved=plan_path(self.root,AT).read_bytes()
        with self.assertRaises(ValueError):
            prepare_next(self.f.now,self.root,self.out,clock=lambda:AT+timedelta(seconds=1))
        self.assertEqual(plan_path(self.root,AT).read_bytes(),saved)

    def test_retry_restores_existing_registration_proof_without_new_fill(self):
        self.approve();at=AT+timedelta(hours=1);self.plan(at);now=at+timedelta(minutes=19)
        row=dict(t=(at-timedelta(seconds=1)).astimezone(timezone.utc).isoformat(),p=100,c=['@'],z='C',i=1,x='V')
        evidence={**history([row]),'decision_time_jst':at.isoformat()}
        def checked(*args,**kwargs):
            return reconcile(*args,**kwargs,fetch_probe=lambda *a:evidence,
                fetch_corporate=lambda *a:{'clear':True},
                disclosure_fetcher=lambda *a:{'status':'NO_NEW_SEC_FILINGS_OBSERVED'})
        checked(now,self.root,self.out,at=at,rolling=True,clock=lambda:now)
        with contextlib.redirect_stdout(io.StringIO()):
            run(now,root=self.root,out=self.out)
        before=(self.root/'trades.csv').read_bytes()
        self.assertFalse(receipt_path(self.root,at).exists())
        with contextlib.redirect_stdout(io.StringIO()):
            cycle(now,self.root,self.out,clock=lambda:now,reconcile_fn=checked)
        receipt=json.loads(receipt_path(self.root,at).read_text())
        self.assertEqual(receipt['report']['registered'],1)
        self.assertTrue(receipt['report']['entry_audit'][0]['recovered_existing_registration'])
        self.assertEqual((self.root/'trades.csv').read_bytes(),before)
        from checkpoint_watchdog import checked_receipt
        self.assertEqual(checked_receipt(self.root,at,json.loads(plan_path(self.root,at).read_text()))['registered'],1)

    def test_unresolved_entry_audit_does_not_publish_complete_receipt(self):
        self.approve(); self.plan(AT)
        now=AT+SIP_DELAY
        cycle(now,self.root,self.out,reconcile_fn=Mock(return_value={
            'status':'VERIFIED_INPUT_READY','prices':[{'symbol':'TEST','status':'REFERENCE_OBSERVED'}]}),
            run_fn=Mock(return_value={'entry_audit':[]}),prepare_fn=Mock(return_value={}))
        self.assertFalse(receipt_path(self.root,AT).exists())
