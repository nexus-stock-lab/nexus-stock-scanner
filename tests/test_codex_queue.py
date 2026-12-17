from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from codex_queue import publish
from entry_schedule import next_slot,session_date
from review_continuity import refresh
from review_workflow import read,write_verified
from paper_engine import digest
from test_strategy_rules import AT


class CodexQueueTests(TestCase):
    def setUp(self):
        t=TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        self.now=AT-timedelta(minutes=5)
        self.day=session_date(next_slot(self.now))
        self.r={'decision_time_jst':AT.isoformat(),
                'financials':{s:{'evidence_sha256':'a'*64} for s in ['AAA','BBB']}}
        self.r['snapshot_sha256']=digest(self.r)
        self.report={'unreviewed_unheld':['AAA','BBB'],'research_sha256':self.r['snapshot_sha256']}
        self.folder=self.root/'review_reports'/self.day
        self.path=self.folder/'codex_queue.json'
        self.tasks={'research_sha256':self.r['snapshot_sha256'],'results':[{'symbol':'BBB'}]}
        write_verified(self.root/'review_tasks'/(self.day+'.json'),self.tasks)

    def test_provider_failure_restarts_without_losing_queue_or_minting_approval(self):
        self.report['automated_review']={'results':[dict(symbol='AAA',reason='GEMINI_HTTP_429')]}
        publish(self.r,self.report,self.day,self.now,self.root)
        first=read(self.path)
        self.assertEqual(first['items'][0]['provider_reason'],'GEMINI_HTTP_429')
        self.assertFalse(first['may_register'])
        self.report['unreviewed_unheld']=['BBB']
        publish(self.r,self.report,self.day,self.now+timedelta(seconds=1),self.root)
        self.assertEqual(read(self.path)['items'],first['items'][1:])
        self.assertFalse((self.root/'review_inbox').exists())
        self.report['session_status']='CLOSED'
        publish(self.r,self.report,self.day,self.now,self.root)
        self.assertEqual(read(self.path)['items'],[])

    def test_priority_requires_matching_collection(self):
        write_verified(self.folder/'citation_checks.json',dict(research_sha256=self.r['snapshot_sha256'],
            queue_sha256=digest(self.tasks),results={'BBB':dict(status='CURRENT_CITATIONS_VERIFIED',citations={})}))
        publish(self.r,self.report,self.day,self.now,self.root)
        self.assertEqual(read(self.path)['items'][0]['symbol'],'BBB')
        write_verified(self.root/'review_tasks'/(self.day+'.json'),dict(self.tasks,changed=True))
        publish(self.r,self.report,self.day,self.now,self.root)
        self.assertNotIn('public_citations',read(self.path)['items'][1])

    def test_missing_intervening_candidate_does_not_erase_lead(self):
        for ago in [1,2]:
            at=AT-timedelta(days=ago)
            day=session_date(at)
            old={'decision_time_jst':at.isoformat(),'financials':{'BBB':{}}}
            old['snapshot_sha256']=digest(old)
            write_verified(self.root/'research'/(day+'.json'),old)
            write_verified(self.root/'review_tasks'/(day+'.json'),
                           dict(self.tasks,research_sha256=old['snapshot_sha256']))
        write_verified(self.root/'review_inbox'/day/'BBB.json',{'approval_scope':'US_REGULAR_SESSION'})
        with patch('review_continuity.load_confirmed_review') as validate, \
             patch('review_continuity.compare',return_value={'status':'SOURCE_CHANGE'}):
            result=refresh(self.r,self.tasks,self.now,self.root)
        validate.assert_called_once()
        self.assertEqual(result['BBB'],dict(status='SOURCE_CHANGE',prior_session=day))
