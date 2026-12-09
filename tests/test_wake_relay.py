import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch
from cycle_recovery import bounded_wake, scan_busy, recovery_slot, JST, SIP_DELAY
from pathlib import Path
from tempfile import TemporaryDirectory
from paper_engine import digest
from entry_schedule import plan_path


class WakeTests(unittest.TestCase):
    def test_dec8_early_plan_reaches_reconciliation_without_cron(self):
        start = datetime.fromisoformat('2026-12-08T16:59:44+09:00')
        at = start.replace(hour=23,minute=45,second=0)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'research').mkdir()
            (root/'research/2026-12-08.json').write_text('{}')
            data = dict(plans=[{'symbol':'TEST'}], decision_time_jst=at.isoformat(),
                        prepared_at=start.isoformat())
            data['sha256'] = digest(data)
            path = plan_path(root,at)
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(data))
            slot, wake = recovery_slot(start,start,root)
            self.assertEqual(slot,at)
            relay = bounded_wake(start,wake)
            self.assertLess(start,relay)
            self.assertLess(relay, start+timedelta(minutes=340))
            self.assertLess(relay,wake)
            resumed = relay + timedelta(minutes=4)
            self.assertEqual(recovery_slot(resumed,relay,root),(at,at+SIP_DELAY))
            self.assertEqual(bounded_wake(resumed,at+SIP_DELAY),at+SIP_DELAY)
            self.assertEqual(bounded_wake(resumed,resumed),resumed)

    @patch.dict('os.environ',GITHUB_REPOSITORY='example/test',GITHUB_RUN_ID='1')
    def test_active_scan_blocks_dispatch_but_waiters_do_not(self):
        for state,expected in [('queued',True),('in_progress',True),('completed',False)]:
            def call(args,**kw):
                pages = [{'workflow_runs':[dict(id=1,status='in_progress')]},
                         {'workflow_runs':[dict(id=2,status='in_progress')]}]
                if '/jobs?' in args[2]:
                    self.assertIn('/2/jobs?',args[2])
                    pages = [{'jobs':[dict(name='scan',status=state),
                                      dict(name='wake_checkpoint',status='in_progress')]}]
                return Mock(stdout=json.dumps(pages))
            self.assertEqual(scan_busy(call),expected)
