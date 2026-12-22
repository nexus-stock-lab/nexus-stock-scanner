import json
import os
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from review_continuity import compare, pending_stage, recover
from review_workflow import write_verified, read
from entry_schedule import plan_path, session_date, next_slot
from test_strategy_rules import AT
from paper_engine import digest
from review_intake import NAMES


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = AT-timedelta(hours=2)
        self.day = session_date(AT)
        self.f = dict(symbol='TEST',cik=1,revenue=123,evidence_sha256='a'*64)
        self.url='https://data.sec.gov/submissions/CIK0000000001.json'
        self.stamp=(self.now-timedelta(days=1)).isoformat()

    def task(self, text='verified excerpt', new=False):
        doc = dict(source='https://www.sec.gov/example',published_at=self.stamp,
                   retrieved_at=self.now.isoformat(),text=text)
        write_verified(self.root/'official_documents'/(digest(doc)+'.json'),doc)
        accepted = self.now.isoformat() if new else self.stamp
        sec = dict(source=self.url,retrieved_at=self.now.isoformat(),
                   payload={'accepted_filings':{'a':{'accepted_at':accepted}}})
        write_verified(self.root/'official_evidence'/(digest(sec)+'.json'),sec)
        return dict(errors=[],sec=dict(source=self.url,symbol='TEST',cik=1,submissions_sha256=digest(sec)),
                    documents=[dict(source=doc['source'],published_at=self.stamp,evidence_sha256=digest(doc))])

    def check(self, **kwargs):
        packet = dict(reviewed_at=self.stamp,assertions={k:dict(source='https://www.sec.gov/example',
                      published_at=self.stamp,value=True,excerpt='verified excerpt') for k in NAMES})
        return compare(self.f,dict(self.f,evidence_sha256='b'*64,**kwargs.pop('facts',{})),
                       self.task(),self.task(**kwargs),packet,self.root,self.now)

    def test_reuse_has_no_decisions(self):
        result = self.check()
        self.assertEqual(set(result['citations']),set(NAMES))
        self.assertNotIn('value',json.dumps(result))
        self.assertFalse((self.root/'review_inbox').exists())

    def test_changes_stop_citation_reuse(self):
        self.assertEqual(self.check(new=True)['status'],'DISCLOSURE_CHANGE')
        self.assertEqual(self.check(text='revised')['status'],'SOURCE_CHANGE')
        self.assertEqual(self.check(facts={'revenue':124})['status'],'FINANCIAL_CHANGE')

    def test_stages_and_expiry(self):
        r = {'rows':[{'symbol':'TEST','secondary_status':'二次調査候補'}]}
        r['snapshot_sha256']=digest(r)
        write_verified(self.root/'research'/(self.day+'.json'),r)
        self.assertEqual(pending_stage(self.now,self.root),'INTAKE')
        p=self.root/'review_reports'/(self.day+'.json')
        report=dict(research_sha256=r['snapshot_sha256'],results=[],unreviewed_unheld=['TEST'])
        write_verified(p,report)
        self.assertEqual(pending_stage(self.now,self.root),'PLAN')
        at=next_slot(self.now)
        plan={'plans':[],'decision_time_jst':at.isoformat()}
        plan['sha256']=digest(plan)
        write_verified(plan_path(self.root,at),plan)
        self.assertEqual(pending_stage(self.now,self.root),'COLLECT')
        write_verified(self.root/'review_tasks'/(self.day+'.json'),{})
        self.assertEqual(pending_stage(self.now,self.root),'REVIEW')
        record=dict(symbol='TEST',reviewer_id='codex-delegated',
                    research_sha256=r['snapshot_sha256'],reviewed_at=self.now.isoformat())
        write_verified(self.root/'source_assessments'/self.day/'TEST.json',record)
        report['observed_at']=self.now.isoformat()
        report['results']=[dict(symbol='TEST',status='INSUFFICIENT_EVIDENCE')]
        write_verified(p,report)
        self.assertEqual(pending_stage(self.now,self.root),'INTAKE')
        report['results'][0]['assessment_sha256']=digest(record)
        write_verified(p,report)
        self.assertEqual(pending_stage(self.now,self.root),'REVIEW')
        report['results']=[dict(symbol='TEST',status='PASS',packet_sha256=digest({}))]
        write_verified(p,report)
        self.assertEqual(pending_stage(self.now,self.root),'INTAKE')
        write_verified(self.root/'review_inbox'/self.day/'TEST.json',{})
        self.assertEqual(pending_stage(self.now,self.root),'PLAN')
        plan.pop('sha256')
        plan.update(plans=[dict(symbol='TEST',official_review=dict(review_packet_sha256='old'))],
                    audit=[dict(symbol='TEST',reason='prior audit')])
        plan['sha256']=digest(plan)
        write_verified(plan_path(self.root,at),plan)
        self.assertEqual(pending_stage(self.now,self.root),'PLAN')
        self.assertIsNone(pending_stage(AT,self.root))

    @patch.dict(os.environ,GITHUB_REPOSITORY='test/repo')
    @patch('cycle_recovery.scan_busy',return_value=False)
    @patch('review_continuity.pending_stage',return_value='REVIEW')
    def test_dispatch_once_and_protect_checkpoint(self,stage,busy):
        calls=[]
        def command(args,**kw):
            calls.append(args)
            return SimpleNamespace(stdout='{"workflow_runs":[]}')
        self.assertEqual(recover(self.now,self.root,command),'REVIEW_DISPATCHED')
        self.assertEqual(calls[-1],['gh','workflow','run','source-review.yml','--ref','main'])
        busy.return_value=True
        self.assertEqual(recover(self.now,self.root,command),'SCAN_ACTIVE')
        self.assertEqual(recover(AT-timedelta(minutes=15),self.root,command),'PROTECT_CHECKPOINT')
        self.assertEqual(sum(x[:2]==['gh','workflow'] for x in calls),1)

    @patch.dict(os.environ,GITHUB_REPOSITORY='test/repo')
    @patch('cycle_recovery.scan_busy',return_value=False)
    @patch('review_continuity.pending_stage',return_value='REVIEW')
    def test_direct_intake_does_not_suppress_semantic_retry(self,stage,busy):
        run = dict(event='push',status='completed',conclusion='success',created_at=self.now.isoformat())
        dispatched=[]
        def command(args,**kw):
            if args[:2]==['gh','workflow']:
                dispatched.append(args)
            return SimpleNamespace(stdout=json.dumps({'workflow_runs':[run]}))
        self.assertEqual(recover(self.now,self.root,command),'REVIEW_DISPATCHED')
        run['event']='workflow_dispatch'
        self.assertEqual(recover(self.now,self.root,command),'RECENT_ATTEMPT')
        run.update(event='push',status='in_progress')
        self.assertEqual(recover(self.now,self.root,command),'REVIEW_ACTIVE')
        self.assertEqual(len(dispatched),1)

    @patch.dict(os.environ,GITHUB_REPOSITORY='test/repo')
    @patch('cycle_recovery.scan_busy',return_value=False)
    def test_missing_next_snapshot_recovers_before_first_slot(self,busy):
        calls=[]
        def command(args,**kw):
            calls.append(args)
            return SimpleNamespace(stdout='{"workflow_runs":[]}')
        self.assertEqual(recover(self.now,self.root,command),'PREPARE_DISPATCHED')
        self.assertEqual(calls[-1], ['gh','workflow','run','cycle-recovery.yml','--ref','main','-f','watchdog=true'])
        self.assertIsNone(pending_stage(AT,self.root))
