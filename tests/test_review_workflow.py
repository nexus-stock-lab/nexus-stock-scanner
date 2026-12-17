"""Isolated workflow tests. No real issuer is approved by these fixtures."""
import copy
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from paper_engine import digest
from review_workflow import inventory, run, write_verified
from review_intake import NAMES, DELEGATION
from strategy_rules import VERSION
from test_strategy_rules import AT, inputs


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.root=Path(self.temp.name)
        self.now=AT-timedelta(minutes=5)
        self.financials=inputs()[2]
        self.financials.update(symbol='TEST',cik='1',quality={'pass':True})
        self.research={'decision_time_jst':AT.isoformat(),'financials':{'TEST':self.financials},'rows':[]}
        self.seal()
    def tearDown(self): self.temp.cleanup()
    def seal(self):
        self.research['snapshot_sha256']=digest({k:v for k,v in self.research.items() if k!='snapshot_sha256'})
    def assessment(self, value=True):
        doc={'source':'https://www.sec.gov/Archives/edgar/data/1/000000000126000001/review.htm',
             'issuer_symbol':'TEST','issuer_cik':'1','official_source_verified':True,
             'published_at':(AT-timedelta(hours=3)).isoformat(),
             'retrieved_at':(AT-timedelta(hours=2)).isoformat(),
             'text':'confirmed next earnings November 10, 2026'}
        sha=digest(doc)
        write_verified(self.root/'official_documents'/(sha+'.json'),doc)
        assertions=copy.deepcopy({n:inputs()[3][n] for n in NAMES})
        stamp=(AT-timedelta(hours=1)).isoformat()
        for item in assertions.values():
            item.update(value=value,source=doc['source'],evidence_sha256=sha,
                        published_at=doc['published_at'],checked_at=stamp,rationale='Fixture explicit semantic review')
        record={'kind':'SOURCE_ASSESSMENT','symbol':'TEST','rules_version':VERSION,
                'research_sha256':self.research['snapshot_sha256'],
                'financial_evidence_sha256':self.financials['evidence_sha256'],
                'reviewed_at':stamp,'reviewer_id':'codex-delegated','delegation_id':DELEGATION,
                'assertions':assertions}
        day=AT.astimezone(__import__('zoneinfo').ZoneInfo('America/New_York')).date().isoformat()
        self.path=self.root/'source_assessments'/day/'TEST.json'
        write_verified(self.path,record)
        return record
    def run_report(self,promote=False,now=None):
        return inventory(self.research,now or self.now,self.root,promote)
    def test_all_financial_passes_including_missing_rows_are_inventoried(self):
        for s in ('AAA','ZZZ'):
            self.research['financials'][s]={**self.financials,'symbol':s}
        self.seal();r=self.run_report()
        self.assertEqual(r['financial_pass_count'],3)
        self.assertEqual(r['counts']['INSUFFICIENT_EVIDENCE'],3)

    def test_focus_caps_work_and_prior_unselected_candidates_get_first_turn(self):
        self.research['rows'] = [{'symbol': s, 'secondary_status': '二次調査候補'}
                                 for s in ('AAA', 'BBB', 'CCC', 'DDD')]
        for symbol in ('AAA', 'BBB', 'CCC', 'DDD'):
            self.research['financials'][symbol] = {**self.financials, 'symbol': symbol}
        yesterday = (AT - timedelta(days=1)).date().isoformat()
        write_verified(self.root/'review_reports'/(yesterday+'.json'), {
            'direct_review_focus': ['AAA', 'BBB', 'CCC'],
            'results': [{'symbol': s, 'status': 'INSUFFICIENT_EVIDENCE'}
                        for s in ('AAA', 'BBB', 'CCC', 'DDD', 'TEST')],
        })
        self.seal()
        report = self.run_report()
        self.assertEqual(report['financial_pass_count'], 5)
        self.assertEqual(report['direct_review_focus'], ['DDD', 'AAA', 'BBB'])
        self.assertEqual(report['pending_review_queue'], ['DDD','AAA','BBB','CCC','TEST'])
    def test_resume_skips_held_and_reviewed_holds_without_dropping_inventory(self):
        for symbol in ('AAA','ZZZ'):
            self.research['financials'][symbol] = dict(self.financials, symbol=symbol)
        self.seal()
        ledger = self.root/'trades.csv'
        ledger.write_text('symbol,status\nAAA,OPEN\nZZZ,CLOSED\n')
        self.assessment(None)
        report = self.run_report()
        self.assertEqual(report['direct_review_focus'], ['ZZZ'])
        self.assertEqual(report['reviewed_unheld_holds'], ['TEST'])
        self.assertEqual(report['held_pending'], ['AAA'])
        self.assertEqual(len(report['pending_review_queue']), 3)
        ledger.write_text('symbol,status\nAAA,OPEN\nZZZ,OPEN\n')
        self.assertEqual(self.run_report()['unreviewed_unheld'], [])

    def test_unknown_never_creates_an_approval(self):
        self.assessment(None);r=self.run_report(True)
        self.assertEqual(r['counts']['INSUFFICIENT_EVIDENCE'],1)
        self.assertFalse((self.root/'review_inbox').exists())
    def test_inventory_refresh_preserves_review_diagnostic_for_same_snapshot(self):
        research_path = self.root/'research.json'
        diagnostic = {'results': [{'symbol': 'TEST', 'status': 'HELD',
                                  'reason': 'GEMINI_HTTP_503'}]}
        write_verified(research_path, self.research)
        run(research_path, self.now, self.root, promote=True, automated_review=diagnostic)

        refreshed = run(research_path, self.now, self.root, promote=True)
        self.assertEqual(refreshed['automated_review'], diagnostic)
        self.assertEqual(refreshed['saved_count'], 0)

        self.research['rows'] = [{'symbol': 'TEST'}]
        self.seal()
        write_verified(research_path, self.research)
        refreshed = run(research_path, self.now, self.root, promote=True)
        self.assertNotIn('automated_review', refreshed)
    def test_supported_false_is_fail_without_approval(self):
        self.assessment(False);r=self.run_report(True)
        self.assertEqual(r['counts']['FAIL'],1)
        self.assertEqual(r['saved_count'],0)
    def test_explicit_valid_pass_saves_exact_linc_schema_and_reads_back(self):
        self.assessment();r=self.run_report(True)
        self.assertEqual(r['saved_count'],1)
        self.assertEqual(r['local_readback_count'],1)
        self.assertEqual(r['remote_verified_count'],0)
        packet=json.loads(Path(r['results'][0]['saved_path']).read_text())
        self.assertEqual(packet['kind'],'DELEGATED_SOURCE_REVIEW')
        self.assertNotIn('research_sha256',packet)
        self.assertEqual(packet['reviewed_at'],(AT-timedelta(hours=1)).isoformat())
        self.assertFalse((self.root/'trades.csv').exists())
    def test_broken_issuer_does_not_block_next_issuer(self):
        self.research['financials']['AAA']={'symbol':'AAA','quality':{'pass':True}}
        self.seal();self.assessment();r=self.run_report(True)
        self.assertEqual([x['status'] for x in r['results']],['INSUFFICIENT_EVIDENCE','PASS'])
    def test_old_research_binding_and_shadow_cannot_promote(self):
        for field,value in (('research_sha256','x'*64),('kind','SHADOW_ONLY'),('reviewer_id','gemini')):
            record=self.assessment();record[field]=value;write_verified(self.path,record)
            self.assertEqual(self.run_report(True)['saved_count'],0)
    def test_fabricated_evidence_and_future_time_are_rejected(self):
        record=self.assessment();record['assertions'][NAMES[0]]['evidence_sha256']='a'*64
        write_verified(self.path,record)
        self.assertEqual(self.run_report(True)['counts']['INSUFFICIENT_EVIDENCE'],1)
        record=self.assessment();record['reviewed_at']=(AT+timedelta(hours=1)).isoformat()
        write_verified(self.path,record)
        self.assertEqual(self.run_report(True)['saved_count'],0)
    def test_no_retrospective_promotion(self):
        self.assessment();r=self.run_report(True,AT+timedelta(minutes=1))
        self.assertEqual(r['saved_count'],0)
        self.assertIn('past decision',r['results'][0]['reasons'][0])
    def test_tampered_snapshot_is_rejected(self):
        self.research['rows']=[{'symbol':'INJECTED'}]
        with self.assertRaisesRegex(ValueError,'proof mismatch'):self.run_report()

    def test_connected_collection_covers_all_passes_and_isolates_sec_failure(self):
        from review_workflow import connected_run
        self.research['financials']['AAA']={**self.financials,'symbol':'AAA'}
        self.seal()
        research_path=self.root/'research.json';write_verified(research_path,self.research)
        calls=[]
        def sec(symbol,at,now,root):
            calls.append(('SEC',symbol))
            if symbol=='AAA':raise OSError('fictional outage')
            return {'cik':'1','official_documents':[]}
        def ir(symbol,at,now,root):
            calls.append(('IR',symbol));return {'documents':[], 'status':'IR_SOURCE_NOT_CONFIGURED'}
        ledger=self.root/'trades.csv';ledger.write_text('protected fixture')
        result=connected_run(research_path,self.now,self.root,self.root/'output',collect=True,
                             clock=lambda:self.now,sec_collector=sec,ir_collector=ir)
        self.assertEqual(len(calls),4)
        self.assertEqual(result['review']['financial_pass_count'],2)
        self.assertEqual(result['review']['counts']['INSUFFICIENT_EVIDENCE'],2)
        self.assertEqual(result['review']['saved_count'],0)
        self.assertEqual(ledger.read_text(),'protected fixture')
        pending=json.loads(next((self.root/'source_assessments').rglob('AAA.json')).read_text())
        self.assertIsNone(pending['reviewed_at'])
        self.assertEqual(pending['reviewer_id'],'unassigned')
        self.assertEqual(set(pending['assertions']),set(NAMES))

    def test_connected_explicit_review_is_preserved_and_promoted(self):
        from unittest.mock import patch
        from review_workflow import connected_run
        self.assessment();original=self.path.read_bytes()
        path=self.root/'research.json';write_verified(path,self.research)
        with patch.dict('os.environ', {'GITHUB_EVENT_NAME':'push',
                                        'GITHUB_WORKFLOW':'NEXUS Official Source Review',
                                        'NEXUS_AUTOMATED_REVIEW_ENABLED':'true'}), \
             patch('automated_review.run', side_effect=AssertionError('direct intake called Gemini')):
            result=connected_run(path,self.now,self.root,self.root/'output',collect=True,
                                 clock=lambda:self.now,
                                 sec_collector=lambda *a:{'cik':'1','official_documents':[]},
                                 ir_collector=lambda *a:{'documents':[]})
        self.assertEqual(result['review']['saved_count'],1)
        self.assertEqual(self.path.read_bytes(),original)
        from review_intake import load_confirmed_review
        actual=load_confirmed_review('TEST',self.financials,AT,self.now,self.root)
        self.assertEqual(actual['reviewer_id'],'codex-delegated')

    def test_past_collection_never_fetches_or_manufactures_current_approval(self):
        from review_workflow import connected_run
        path=self.root/'research.json';write_verified(path,self.research)
        from entry_schedule import session_slots,NY
        closed=session_slots(AT.astimezone(NY).date())[-1]+timedelta(seconds=1)
        result=connected_run(path,closed,self.root,self.root/'out',collect=True,
                             clock=lambda:closed,
                             sec_collector=lambda *a:self.fail('past SEC collection'),
                             ir_collector=lambda *a:self.fail('past IR collection'))
        self.assertIn('PAST_DECISION',result['collection']['results'][0]['errors'][0])
        self.assertEqual(result['review']['saved_count'],0)

    def test_unsigned_record_cannot_smuggle_supported_assertions(self):
        record=self.assessment();record.update(reviewer_id='unassigned',reviewed_at=None)
        write_verified(self.path,record)
        self.assertEqual(self.run_report(True)['saved_count'],0)
        self.assertIn('unsigned',self.run_report()['results'][0]['reasons'][0])

    def test_explicit_linc_session_scope_can_only_cover_future_existing_slots(self):
        from entry_schedule import session_slots, NY
        record=self.assessment()
        expiry=session_slots(AT.astimezone(NY).date())[-1]
        record.update(approval_scope='US_REGULAR_SESSION',decision_time_jst=expiry.isoformat())
        write_verified(self.path,record)
        report=self.run_report(True,AT+timedelta(minutes=1))
        self.assertEqual(report['saved_count'],1)
        packet=json.loads(Path(report['results'][0]['saved_path']).read_text())
        self.assertEqual(packet['approval_scope'],'US_REGULAR_SESSION')
        self.assertEqual(packet['decision_time_jst'],expiry.isoformat())

    def test_session_assessment_cannot_change_expiry_or_roll_to_next_day(self):
        from entry_schedule import session_slots, NY
        record=self.assessment()
        expiry=session_slots(AT.astimezone(NY).date())[-1]
        record.update(approval_scope='US_REGULAR_SESSION',decision_time_jst=(expiry+timedelta(hours=1)).isoformat())
        write_verified(self.path,record)
        self.assertEqual(self.run_report(True)['saved_count'],0)
        record['decision_time_jst']=expiry.isoformat();write_verified(self.path,record)
        self.assertEqual(self.run_report(True,expiry+timedelta(seconds=1))['saved_count'],0)


    def test_closed_packet_is_auditable_but_not_active(self):
        from entry_schedule import session_slots, NY
        expiry=session_slots(AT.astimezone(NY).date())[-1]
        record=self.assessment()
        record.update(approval_scope='US_REGULAR_SESSION',decision_time_jst=expiry.isoformat())
        write_verified(self.path,record)
        path=Path(self.run_report(True)['results'][0]['saved_path'])
        original=path.read_bytes()
        for when in (expiry,expiry+timedelta(days=1)):
            report=self.run_report(True,when)
            self.assertEqual(report['counts']['PASS'],1)
            self.assertEqual(report['active_pass_count'],0)
            self.assertEqual(report['saved_count'],0)
            self.assertTrue(report['results'][0]['historical_only'])
            self.assertFalse(report['may_register'])
            self.assertEqual(path.read_bytes(),original)
        path.write_text('{}')
        self.assertEqual(self.run_report(True,expiry)['counts']['PASS'],0)

    def test_session_key_survives_jst_midnight(self):
        from datetime import datetime
        from review_workflow import current_research_path
        self.assertEqual(current_research_path(datetime.fromisoformat('2026-11-13T01:00:00+09:00'),self.root).name,'2026-11-12.json')

    def test_new_disclosure_blocks_old_approval(self):
        self.assessment()
        from entry_schedule import session_date
        write_verified(self.root/'review_tasks'/(session_date(AT)+'.json'),{'results':[{'symbol':'TEST','documents':[{'published_at':(self.now+timedelta(seconds=1)).isoformat()}]}]})
        r=self.run_report(True)
        self.assertEqual(r['saved_count'],0)
        self.assertIn('New official disclosure',r['results'][0]['reasons'][0])

    def test_unchanged_sources_preserve_partial_review_and_only_queue_gap(self):
        from review_workflow import collect_assessments
        a=self.assessment();a['assertions'][NAMES[1]]={'value':None,'rationale':'Specific causal evidence missing'};write_verified(self.path,a)
        old=self.path.read_bytes()
        kw=dict(clock=lambda:self.now,sec_collector=lambda *a:{'cik':'1','official_documents':[]},ir_collector=lambda *a:{'documents':[],'status':'IR_SOURCE_NOT_CONFIGURED'})
        collect_assessments(self.research,self.now,self.root,**kw)
        q=collect_assessments(self.research,self.now,self.root,**kw)['results'][0]
        self.assertFalse(q['source_content_changed'])
        self.assertEqual([x['name'] for x in q['unresolved_items']],[NAMES[1]])
        self.assertEqual(self.path.read_bytes(),old)

    def test_bad_assessment_does_not_abort_next_issuer(self):
        from review_workflow import collect_assessments
        from entry_schedule import session_date
        self.research['financials']['AAA']={**self.financials,'symbol':'AAA'};self.seal()
        p=self.root/'source_assessments'/session_date(AT)/'AAA.json';write_verified(p,[])
        q=collect_assessments(self.research,self.now,self.root,clock=lambda:self.now,sec_collector=lambda *a:{'cik':'1','official_documents':[]},ir_collector=lambda *a:{'documents':[]})
        self.assertEqual(len(q['results']),2)
        self.assertIn('ASSESSMENT_INVALID',str(q['results'][0]['errors']))
        self.assertEqual(json.loads(p.read_text()),[])


if __name__=='__main__': unittest.main()

class SavedResearchReuseTests(unittest.TestCase):
    def test_selects_current_or_latest_saved_without_rewriting(self):
        from datetime import datetime
        from review_workflow import select_review_research, current_research_path
        now=datetime.fromisoformat('2026-11-13T13:10:00+09:00')
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            def save(day):
                value={'decision_time_jst':day+'T23:45:00+09:00','prepared_at':day+'T20:00:00+09:00'}
                value['snapshot_sha256']=digest(value)
                path=root/'research'/(day+'.json');write_verified(path,value)
                return path
            old=save('2026-11-12');before=old.read_bytes()
            save('2026-11-11');save('2026-11-16')
            self.assertEqual(select_review_research(now,root),old)
            self.assertEqual(old.read_bytes(),before)
            current=save('2026-11-13')
            self.assertEqual(select_review_research(now,root),current_research_path(now,root))
            self.assertEqual(current,current_research_path(now,root))

    def test_prior_research_collects_now_but_cannot_promote_or_change_ledger(self):
        from datetime import datetime
        from unittest.mock import patch
        from review_workflow import connected_run
        now=datetime.fromisoformat('2026-11-13T13:10:00+09:00')
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);path=root/'research'/'2026-11-12.json'
            financials={**inputs()[2],'symbol':'TEST','cik':'1','quality':{'pass':True}}
            value={'decision_time_jst':'2026-11-12T23:45:00+09:00','financials':{'TEST':financials},'rows':[]}
            value['snapshot_sha256']=digest(value);write_verified(path,value)
            ledger=root/'trades.csv';ledger.write_text('protected fixture');before=path.read_bytes()
            calls=[]
            def sec(symbol,at,observed,root):
                calls.append(at);self.assertGreater(at,now)
                return {'cik':'1','official_documents':[]}
            def ir(*a):return {'documents':[]}
            # Verify the promotion boundary even when a caller requests --promote.
            with patch('review_workflow.run',return_value={'decision_time_jst':value['decision_time_jst'],'financial_pass_count':1,'counts':{},'saved_count':0,'results':[]}) as run:
                status=connected_run(path,now,root,root/'out',collect=True,promote=True,reuse_research=True,clock=lambda:now,sec_collector=sec,ir_collector=ir)
                self.assertIs(run.call_args.args[3],False)
            self.assertEqual(len(calls),1)
            self.assertEqual(status['research_mode'],'PRIOR_RESEARCH_REFERENCE_ONLY')
            self.assertFalse(status['promotion_enabled'])
            self.assertTrue(status['collection']['reference_only'])
            self.assertFalse((root/'review_tasks'/path.name).exists())
            self.assertFalse((root/'source_assessments'/path.stem).exists())
            self.assertTrue(list((root/'source_review_runs'/path.stem).glob('*.json')))
            self.assertEqual(status['research_sha256'],value['snapshot_sha256'])
            self.assertEqual(ledger.read_text(),'protected fixture')
            self.assertEqual(path.read_bytes(),before)
            self.assertFalse((root/'research'/'2026-11-13.json').exists())

    def test_no_research_does_not_invent_snapshot_and_tampering_is_rejected(self):
        from datetime import datetime
        from review_workflow import select_review_research,current_research_path
        now=datetime.fromisoformat('2026-11-13T13:10:00+09:00')
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            self.assertEqual(select_review_research(now,root),current_research_path(now,root))
            self.assertFalse(root.joinpath('research').exists())
            write_verified(current_research_path(now,root),{'snapshot_sha256':'forged'})
            with self.assertRaisesRegex(ValueError,'proof mismatch'):select_review_research(now,root)
