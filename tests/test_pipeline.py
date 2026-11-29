"""Positive and negative end-to-end tests. All fictional trades stay in temp dirs."""
import contextlib
import csv
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from datetime import timedelta
from pathlib import Path

from daily_runner import freeze_research, prepare_plans, reconcile, track_positions, update_scenarios
from paper_engine import run, digest
from strategy_rules import VERSION
from test_strategy_rules import AT, inputs
from test_price_policy import history

class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.old=os.getcwd();os.chdir(self.temp.name)
        Path('output').mkdir();Path('input').mkdir()
        # Public SEC transport only; the production cutoff check still executes.
        self.sec=patch('official_data.public_json',return_value={'cik':1,'filings':{'recent':{
            'accessionNumber':[],'acceptanceDateTime':[],'form':[],'reportDate':[]}}})
        self.sec_mock=self.sec.start();self.addCleanup(self.sec.stop)
    def tearDown(self):
        os.chdir(self.old);self.temp.cleanup()
    def prepare(self):
        row,bars,financials,review=inputs();row['secondary_status']='二次調査候補'
        with Path('output/secondary_review.csv').open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=list(row));w.writeheader();w.writerow(row)
        snapshot=freeze_research(AT-timedelta(hours=1))
        snapshot['market_data']={'TEST':{'symbol':'TEST','retrieved_at':(AT-timedelta(hours=1)).isoformat(),'bars':bars}}
        snapshot['financials']={'TEST':financials}
        document={'source':'https://www.sec.gov/Archives/edgar/data/1/000000000126000001/report.htm',
                  'issuer_symbol':'TEST','issuer_cik':'1','official_source_verified':True,
                  'retrieved_at':(AT-timedelta(hours=2)).isoformat(),'published_at':(AT-timedelta(hours=3)).isoformat(),
                  'text':'confirmed next earnings November 10, 2026'}
        sha=digest(document);Path('input/official_documents').mkdir()
        Path('input/official_documents',sha+'.json').write_text(json.dumps(document))
        for name in ('guidance_not_lowered','decline_explanation_verified','no_material_business_impairment','next_earnings'):
            review[name]['evidence_sha256']=sha
            review[name]['published_at']=document['published_at']
            review[name]['source']=document['source']
        Path('input/official_reviews.json').write_text(json.dumps({AT.date().isoformat():{'TEST':review}}))
        snapshot['snapshot_sha256']=digest({k:v for k,v in snapshot.items() if k!='snapshot_sha256'})
        Path('input/research/2026-10-23.json').write_text(json.dumps(snapshot))
        return prepare_plans(AT-timedelta(minutes=5))
    def enter(self):
        self.assertEqual(len(self.prepare()['plans']),1)
        now=AT+timedelta(minutes=16)
        status=reconcile(now,fetch_probe=lambda *a:history(),calendar=lambda at:{'open':True},clock=lambda:now,fetch_corporate=lambda *a:{'clear':True})
        self.assertEqual(status['status'],'VERIFIED_INPUT_READY')
        with contextlib.redirect_stdout(io.StringIO()):run(now)
        rows=list(csv.DictReader(Path('input/trades.csv').read_text().splitlines()))
        self.assertEqual(len(rows),1)
        return rows
    def test_human_approval_to_plan_and_entry(self):
        from approve_review import approve
        from review_intake import NAMES
        self.prepare();root=Path('input')
        review=json.loads((root/'official_reviews.json').read_text())[AT.date().isoformat()]['TEST']
        packet={'kind':'CONFIRMED_SOURCE_REVIEW','symbol':'TEST','rules_version':VERSION,
            'decision_time_jst':AT.isoformat(),'financial_evidence_sha256':review['financial_evidence_sha256'],
            'reviewed_at':(AT-timedelta(hours=1)).isoformat(),'reviewer_id':'draft',
            'assertions':{name:review[name] for name in NAMES}}
        draft={'kind':'SOURCE_REVIEW_DRAFT','packet':packet};key=digest(draft)
        (root/'review_drafts').mkdir();(root/'review_drafts'/(key+'.json')).write_text(json.dumps(draft))
        (root/'official_reviews.json').unlink()
        approve(key,'human-owner',AT-timedelta(minutes=10),root)
        plans=prepare_plans(AT-timedelta(minutes=5));self.assertEqual(len(plans['plans']),1)
        now=AT+timedelta(minutes=16)
        status=reconcile(now,fetch_probe=lambda *a:history(),calendar=lambda at:{'open':True},
            clock=lambda:now,fetch_corporate=lambda *a:{'clear':True})
        self.assertEqual(status['status'],'VERIFIED_INPUT_READY')
        with contextlib.redirect_stdout(io.StringIO()):run(now)
        rows=list(csv.DictReader((root/'trades.csv').read_text().splitlines()))
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['status'],'OPEN')

    def test_new_disclosure_blocks_otherwise_valid_entry(self):
        self.prepare();now=AT+timedelta(minutes=16)
        self.sec_mock.return_value={'cik':1,'filings':{'recent':{'accessionNumber':['new'],
            'acceptanceDateTime':[AT.isoformat()],'form':['8-K'],'reportDate':['2026-10-23']}}}
        status=reconcile(now,fetch_probe=lambda *a:history(),calendar=lambda at:{'open':True},
            clock=lambda:now,fetch_corporate=lambda *a:{'clear':True})
        self.assertEqual(status['status'],'NO_VERIFIED_PLANS')
        self.assertEqual(status['disclosure_checks'][0]['status'],'BLOCKED_NEW_DISCLOSURES')
        self.assertEqual(json.loads(Path('output/verified_evidence.json').read_text())['plans'],[])
        self.assertFalse(Path('input/trades.csv').exists())

    def test_entry_track_target_statistics_and_replay(self):
        rows=self.enter();now=AT+timedelta(hours=1)
        def fetch(symbol,start,end,*args):
            return {'symbol':symbol,'start':start.isoformat(),'end':end.isoformat(),
                    'complete':True,'feed':'sip','retrieved_at':now.isoformat(),'pages':[],
                    'trades':[{'t':(AT+timedelta(minutes=1)).isoformat(),'p':125,'c':['@'],'z':'C','x':'V','i':2}]}
        report=track_positions(now,fetch_interval=fetch,fetch_corporate=lambda *a:{'clear':True,'pages':[]})
        self.assertEqual(report['positions'][0]['status'],'HISTORY_READY')
        with contextlib.redirect_stdout(io.StringIO()):run(now);run(now)
        stats=json.loads(Path('output/trade_report.json').read_text())['statistics']['total']
        self.assertEqual((stats['registered'],stats['closed'],stats['wins']),(1,1,1))
        self.assertGreater(stats['expectancy_r'],1.5)
        archive=json.loads(Path('input/evidence.json').read_text())['stream_archive'][0]['stream']
        self.assertEqual(archive['trade_count'],1)
        self.assertEqual(archive['selected_exit_trades'][0]['price'],125)
        self.assertNotIn('trades',archive)
    def test_unconfirmed_guidance_prevents_plan_and_registration(self):
        self.prepare()
        p=Path('input/official_reviews.json');reviews=json.loads(p.read_text())
        reviews[AT.date().isoformat()]['TEST']['guidance_not_lowered']['value']=False
        p.write_text(json.dumps(reviews))
        plans=prepare_plans(AT-timedelta(minutes=1))
        self.assertFalse(plans['plans'])
        now=AT+timedelta(minutes=16)
        reconcile(now,fetch_probe=lambda *a:history(),calendar=lambda at:{'open':True},clock=lambda:now,fetch_corporate=lambda *a:{'clear':True})
        with contextlib.redirect_stdout(io.StringIO()):run(now)
        self.assertEqual(json.loads(Path('output/trade_report.json').read_text())['statistics']['total']['registered'],0)

    def test_confirmed_inbox_automatically_connects_to_plan_and_invalid_packet_cannot_fallback(self):
        self.prepare()
        old=Path('input/official_reviews.json')
        review=json.loads(old.read_text())[AT.date().isoformat()]['TEST']
        from review_intake import NAMES
        packet={'kind':'CONFIRMED_SOURCE_REVIEW','symbol':'TEST','rules_version':VERSION,
                'decision_time_jst':AT.isoformat(),'financial_evidence_sha256':review['financial_evidence_sha256'],
                'reviewed_at':review['guidance_not_lowered']['checked_at'],'reviewer_id':'fixture',
                'assertions':{name:review[name] for name in NAMES}}
        folder=Path('input/review_inbox')/AT.date().isoformat();folder.mkdir(parents=True)
        path=folder/'TEST.json';path.write_text(json.dumps(packet))
        plans=prepare_plans(AT-timedelta(minutes=5))
        self.assertEqual(len(plans['plans']),1)
        self.assertEqual(plans['plans'][0]['official_review']['review_packet_sha256'],digest(packet))
        packet['kind']='SHADOW_ONLY';path.write_text(json.dumps(packet))
        self.assertFalse(prepare_plans(AT-timedelta(minutes=5))['plans'])
    def test_corporate_action_never_creates_synthetic_exit(self):
        rows=self.enter();now=AT+timedelta(hours=1)
        report=track_positions(now,fetch_interval=lambda *a:self.fail('must not query after unresolved corporate action'),
                               fetch_corporate=lambda *a:{'clear':False,'actions':[{'kind':'split'}]})
        self.assertEqual(report['positions'][0]['status'],'BLOCKED')
        with contextlib.redirect_stdout(io.StringIO()):run(now)
        self.assertEqual(json.loads(Path('output/trade_report.json').read_text())['statistics']['total']['open'],1)

    def test_confirmed_split_tracks_and_preserves_raw_exit_after_restart(self):
        from test_corporate_actions import action,corporate
        self.enter();now=AT+timedelta(days=3,minutes=30)
        def fetch(symbol,start,end,*args):
            stamp=start+timedelta(seconds=1)
            price=62.5 if stamp.date().isoformat()>='2026-10-26' else 100
            return {'symbol':symbol,'start':start.isoformat(),'end':end.isoformat(),
                    'complete':True,'feed':'sip','retrieved_at':now.isoformat(),'pages':[],
                    'trades':[{'t':stamp.isoformat(),'p':price,'c':['@'],'z':'C','x':'V','i':1}]}
        report=track_positions(now,fetch_interval=fetch,
                              fetch_corporate=lambda s,e,end,*a:corporate([action()],end,now))
        self.assertEqual(report['positions'][0]['status'],'HISTORY_READY')
        self.assertTrue(report['positions'][0]['split_adjusted'])
        with contextlib.redirect_stdout(io.StringIO()):run(now);run(now)
        rows=list(csv.DictReader(Path('input/trades.csv').read_text().splitlines()))
        self.assertEqual(rows[0]['exit_reason'],'TARGET')
        self.assertEqual(float(rows[0]['exit_price']),62.5)
        self.assertEqual(float(rows[0]['exit_equivalent_price']),125)
        self.assertEqual(float(rows[0]['exit_share_factor']),2)

    def test_tracking_accepts_actual_retrieval_after_invocation_clock(self):
        self.enter();started=AT+timedelta(hours=1);observed=started+timedelta(seconds=3)
        def fetch(symbol,start,end,*args):
            return {'symbol':symbol,'start':start.isoformat(),'end':end.isoformat(),
                    'complete':True,'feed':'sip','retrieved_at':observed.isoformat(),'pages':[],
                    'trades':[{'t':(AT+timedelta(minutes=1)).isoformat(),'p':125,
                               'c':['@'],'z':'C','x':'V','i':1}]}
        report=track_positions(started,fetch_interval=fetch,
                               fetch_corporate=lambda *a:{'clear':True},clock=lambda:observed)
        self.assertEqual(report['positions'][0]['status'],'HISTORY_READY')
        with contextlib.redirect_stdout(io.StringIO()):run(observed)
        rows=list(csv.DictReader(Path('input/trades.csv').read_text().splitlines()))
        self.assertEqual(rows[0]['exit_reason'],'TARGET')

    def test_ordinary_cash_dividend_tracks_closes_and_remains_outside_price_return(self):
        from test_cash_dividends import cash
        from test_corporate_actions import corporate
        self.enter();now=AT+timedelta(days=3,minutes=30)
        def fetch(symbol,start,end,*args):
            stamp=start+timedelta(seconds=1);price=125 if stamp.date().isoformat()>='2026-10-26' else 100
            return {'symbol':symbol,'start':start.isoformat(),'end':end.isoformat(),
                    'complete':True,'feed':'sip','retrieved_at':now.isoformat(),'pages':[],
                    'trades':[{'t':stamp.isoformat(),'p':price,'c':['@'],'z':'C','x':'V','i':1}]}
        report=track_positions(now,fetch_interval=fetch,
                              fetch_corporate=lambda s,e,end,*a:corporate([cash()],end,now))
        self.assertEqual(report['positions'][0]['status'],'HISTORY_READY')
        self.assertFalse(report['positions'][0]['split_adjusted'])
        with contextlib.redirect_stdout(io.StringIO()):run(now);run(now)
        report=json.loads(Path('output/trade_report.json').read_text())
        self.assertAlmostEqual(report['statistics']['total']['mean_return_pct'],25)
        cash_report=json.loads(Path('output/dividend_report.json').read_text())
        self.assertEqual(cash_report['positions'][0]['declared_gross_usd_per_entry_unit'],'0.25')
        self.assertFalse(cash_report['payment_verified'])

    def test_verified_ordinary_dividend_on_entry_date_passes_preflight(self):
        from test_cash_dividends import cash
        from test_corporate_actions import corporate
        self.prepare();now=AT+timedelta(minutes=16)
        status=reconcile(now,fetch_probe=lambda *a:history(),calendar=lambda at:{'open':True},clock=lambda:now,
            fetch_corporate=lambda s,e,end,*a:corporate([cash(ex='2026-10-23')],end,now))
        self.assertEqual(status['status'],'VERIFIED_INPUT_READY')
        with contextlib.redirect_stdout(io.StringIO()):run(now)
        rows=list(csv.DictReader(Path('input/trades.csv').read_text().splitlines()))
        self.assertEqual(len(rows),1)
        self.assertFalse(rows[0].get('dividend_records_json'))

    def prepare_impairment(self):
        checked=AT+timedelta(minutes=2)
        document={'source':'https://www.sec.gov/Archives/edgar/data/1/000000000126000002/impairment.htm',
                  'issuer_symbol':'TEST','issuer_cik':'1','official_source_verified':True,
                  'retrieved_at':(AT+timedelta(minutes=1)).isoformat(),'published_at':AT.isoformat(),
                  'text':'Officially confirmed material impairment'}
        sha=digest(document)
        Path('input/official_documents',sha+'.json').write_text(json.dumps(document))
        review={'symbol':'TEST','rules_version':VERSION,'no_material_business_impairment':{
                'value':False,'source':document['source'],'evidence_sha256':sha,'excerpt':document['text'],
                'rationale':'Fixture official confirmation','published_at':document['published_at'],
                'checked_at':checked.isoformat()}}
        p=Path('input/official_reviews.json');reviews=json.loads(p.read_text())
        reviews['impairment']={'TEST':review};p.write_text(json.dumps(reviews))
        update_scenarios({},AT+timedelta(hours=1),Path('input'))

    def test_official_impairment_exits_at_first_trade_after_confirmation(self):
        self.enter();self.prepare_impairment();now=AT+timedelta(hours=1)
        def fetch(symbol,start,end,*args):
            return {'symbol':symbol,'start':start.isoformat(),'end':end.isoformat(),
                    'complete':True,'feed':'sip','retrieved_at':now.isoformat(),'pages':[],
                    'trades':[{'t':(AT+timedelta(minutes=m)).isoformat(),'p':100-m,
                               'c':['@'],'z':'C','x':'V','i':m} for m in (1,3)]}
        track_positions(now,fetch_interval=fetch,fetch_corporate=lambda *a:{'clear':True,'pages':[]})
        with contextlib.redirect_stdout(io.StringIO()):run(now)
        rows=list(csv.DictReader(Path('input/trades.csv').read_text().splitlines()))
        self.assertEqual(rows[0]['exit_reason'],'SCENARIO_DETERIORATION')
        self.assertEqual(rows[0]['exit_price'],'97.0')
        self.assertEqual(rows[0]['exit_time_jst'],(AT+timedelta(minutes=3)).isoformat())

    def late_impairment(self):
        rows=self.enter()
        rows[0]['tracked_through_jst']=(AT+timedelta(minutes=10)).isoformat()
        with Path('input/trades.csv').open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
        self.prepare_impairment()
        return rows

    def test_late_impairment_replays_to_first_confirmed_trade(self):
        self.late_impairment();now=AT+timedelta(hours=1);starts=[]
        def fetch(symbol,start,end,*args):
            starts.append(start)
            return {'symbol':symbol,'start':start.isoformat(),'end':end.isoformat(),
                    'complete':True,'feed':'sip','retrieved_at':now.isoformat(),'pages':[],
                    'trades':[{'t':(AT+timedelta(minutes=m)).isoformat(),'p':100-m,
                               'c':['@'],'z':'C','x':'V','i':m} for m in (1,3)]}
        report=track_positions(now,fetch_interval=fetch,fetch_corporate=lambda *a:{'clear':True,'pages':[]})
        self.assertEqual(starts[0],AT)
        self.assertTrue(report['positions'][0]['scenario_replay'])
        with contextlib.redirect_stdout(io.StringIO()):run(now);run(now)
        rows=list(csv.DictReader(Path('input/trades.csv').read_text().splitlines()))
        self.assertEqual(rows[0]['exit_price'],'97.0')
        self.assertEqual(rows[0]['exit_time_jst'],(AT+timedelta(minutes=3)).isoformat())
        self.assertEqual(rows[0]['exit_reason'],'SCENARIO_DETERIORATION')
        archived=json.loads(Path('input/evidence.json').read_text())['stream_archive']
        self.assertTrue(any('scenario_replay' in r['stream'] for r in archived))

    def test_late_impairment_missing_history_keeps_original_cursor(self):
        rows=self.late_impairment();old_cursor=rows[0]['tracked_through_jst'];now=AT+timedelta(hours=1)
        def broken(*args):raise ValueError('incomplete pagination fixture')
        report=track_positions(now,fetch_interval=broken,fetch_corporate=lambda *a:{'clear':True,'pages':[]})
        self.assertEqual(report['positions'][0]['status'],'BLOCKED')
        with contextlib.redirect_stdout(io.StringIO()):run(now)
        row=list(csv.DictReader(Path('input/trades.csv').read_text().splitlines()))[0]
        self.assertEqual(row['status'],'OPEN');self.assertEqual(row['tracked_through_jst'],old_cursor)

    def test_conflicting_provider_interval_is_archived_without_advancing_cursor(self):
        rows=self.enter();before=Path('input/trades.csv').read_bytes()
        now=AT+timedelta(hours=1)
        def conflicting(symbol,start,end,*args):
            common={'i':7,'x':'V','z':'C','c':['@']}
            return {'symbol':symbol,'start':start.isoformat(),'end':end.isoformat(),
                    'complete':True,'feed':'sip','retrieved_at':now.isoformat(),
                    'trades':[{**common,'t':(start+timedelta(seconds=1)).isoformat(),'p':100},
                              {**common,'t':(start+timedelta(seconds=2)).isoformat(),'p':101}]}
        report=track_positions(now,fetch_interval=conflicting,
                               fetch_corporate=lambda *a:{'clear':True,'pages':[]})
        self.assertEqual(report['positions'][0]['status'],'BLOCKED')
        reason=report['positions'][0]['reason']
        self.assertIn('conflicting trade identity; rejected interval evidence:',reason)
        archived=Path(reason.split('rejected interval evidence: ')[1])
        self.assertEqual(len(json.loads(archived.read_text())['trades']),2)
        self.assertEqual(Path('input/trades.csv').read_bytes(),before)

    def test_finra_id_collision_advances_only_without_ambiguous_exit(self):
        self.enter()
        now = AT + timedelta(minutes=19)
        def interval(price):
            def fetch(symbol,start,end,*args):
                common={'i':7,'x':'D','z':'C','c':['@']}
                return {'symbol':symbol,'start':start.isoformat(),'end':end.isoformat(),
                        'complete':True,'feed':'sip','retrieved_at':now.isoformat(),
                        'trades':[{**common,'t':(start+timedelta(seconds=1)).isoformat(),'p':100},
                                  {**common,'t':(start+timedelta(seconds=2)).isoformat(),'p':price}]}
            return fetch
        corporate=lambda *a:{'clear':True,'pages':[]}
        blocked=track_positions(now,fetch_interval=interval(200),fetch_corporate=corporate)
        self.assertIn('ambiguous FINRA trade at exit',blocked['positions'][0]['reason'])
        ready=track_positions(now,fetch_interval=interval(101),fetch_corporate=corporate)
        self.assertEqual(ready['positions'][0]['status'],'HISTORY_READY')
        with contextlib.redirect_stdout(io.StringIO()):run(now)
        row=list(csv.DictReader(Path('input/trades.csv').read_text().splitlines()))[0]
        self.assertEqual(row['status'],'OPEN')
        self.assertEqual(row['tracked_through_jst'],(now-timedelta(minutes=16)).isoformat())

    def test_bounded_replay_resumes_without_restarting_again(self):
        self.late_impairment();now=AT+timedelta(hours=1)
        def empty(symbol,start,end,*args):
            return {'symbol':symbol,'start':start.isoformat(),'end':end.isoformat(),
                    'complete':True,'feed':'sip','retrieved_at':now.isoformat(),'pages':[],'trades':[]}
        from unittest.mock import patch
        with patch.dict(os.environ,{'NEXUS_TRACK_CHUNKS_PER_RUN':'1'}):
            track_positions(now,fetch_interval=empty,fetch_corporate=lambda *a:{'clear':True,'pages':[]})
            with contextlib.redirect_stdout(io.StringIO()):run(now)
            row=list(csv.DictReader(Path('input/trades.csv').read_text().splitlines()))[0]
            self.assertEqual(row['tracked_through_jst'],(AT+timedelta(minutes=5)).isoformat())
            self.assertEqual(len(row['tracked_scenario_sha256']),64)
            starts=[]
            def first(symbol,start,end,*args):
                starts.append(start)
                return {**empty(symbol,start,end,*args),'trades':[{
                    't':(AT+timedelta(minutes=6)).isoformat(),'p':99,'c':['@'],'z':'C','x':'V','i':6}]}
            report=track_positions(now,fetch_interval=first,fetch_corporate=lambda *a:{'clear':True,'pages':[]})
            self.assertEqual(starts[0],AT+timedelta(minutes=5))
            self.assertFalse(report['positions'][0]['scenario_replay'])
            with contextlib.redirect_stdout(io.StringIO()):run(now)
        row=list(csv.DictReader(Path('input/trades.csv').read_text().splitlines()))[0]
        self.assertEqual(row['exit_price'],'99.0')

    def test_known_impairment_survives_intervals_with_no_trades(self):
        self.enter();self.prepare_impairment()
        now=AT+timedelta(minutes=21)
        def empty(symbol,start,end,*args):
            return {'symbol':symbol,'start':start.isoformat(),'end':end.isoformat(),
                    'complete':True,'feed':'sip','retrieved_at':now.isoformat(),'pages':[],'trades':[]}
        track_positions(now,fetch_interval=empty,fetch_corporate=lambda *a:{'clear':True,'pages':[]})
        with contextlib.redirect_stdout(io.StringIO()):run(now)
        now=AT+timedelta(hours=1)
        def first(symbol,start,end,*args):
            return {'symbol':symbol,'start':start.isoformat(),'end':end.isoformat(),
                    'complete':True,'feed':'sip','retrieved_at':now.isoformat(),'pages':[],
                    'trades':[{'t':(AT+timedelta(minutes=6)).isoformat(),'p':99,
                               'c':['@'],'z':'C','x':'V','i':6}]}
        report=track_positions(now,fetch_interval=first,fetch_corporate=lambda *a:{'clear':True,'pages':[]})
        self.assertEqual(report['positions'][0]['status'],'HISTORY_READY')
        with contextlib.redirect_stdout(io.StringIO()):run(now)
        rows=list(csv.DictReader(Path('input/trades.csv').read_text().splitlines()))
        self.assertEqual(rows[0]['exit_reason'],'SCENARIO_DETERIORATION')
        self.assertEqual(rows[0]['exit_time_jst'],(AT+timedelta(minutes=6)).isoformat())
