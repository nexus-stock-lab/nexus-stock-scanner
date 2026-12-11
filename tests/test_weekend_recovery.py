import json
import unittest
from unittest.mock import patch, Mock
from datetime import datetime,timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
import exchange_calendars as xcals
from bar_repair import refresh_missing,refreshed_row
from rolling_runner import cycle
from entry_schedule import next_slot,plan_path,receipt_path

class WeekendTests(unittest.TestCase):
    def test_monday_gap_refresh_rejects_stale_and_weak_signal(self):
        now=datetime.fromisoformat('2026-12-12T08:00:00+09:00')
        at=next_slot(now)
        self.assertEqual(at.isoformat(),'2026-12-14T23:45:00+09:00')
        dates=xcals.get_calendar('XNYS',start='2025-11-01',end='2026-12-11').sessions[-251:]
        frame=pd.DataFrame(dict(High=15.,Low=9.,Close=10.,Volume=500000),index=dates)
        row=dict(symbol='TEST',name='Sample',exchange='NASDAQ',price_date='2026-12-10',signal='反発初動',secondary_status='二次調査候補')
        with patch('scanner.yf.download',return_value=frame):
            updated,md=refresh_missing(row,{},at,now)
        self.assertEqual(updated['price_date'],'2026-12-11')
        self.assertEqual(updated['signal'],'none')
        self.assertNotEqual(updated['secondary_status'],row['secondary_status'])
        md['bars'].pop()
        with self.assertRaises(ValueError):refreshed_row(row,md,at)

    def test_sec_clear_alone_does_not_imply_registration(self):
        at=datetime.fromisoformat('2026-12-14T23:45:00+09:00')
        with TemporaryDirectory() as folder:
            root=Path(folder);p=plan_path(root,at);p.parent.mkdir(parents=True);p.write_text('{}')
            report=dict(status='VERIFIED_INPUT_READY',prices=[dict(symbol=s,status='REFERENCE_OBSERVED') for s in 'AB'],
                disclosure_checks=[dict(symbol=s,status='NO_NEW_SEC_FILINGS_OBSERVED',may_register=False) for s in 'AB'])
            audit=[dict(symbol=s,decision_time_jst=at.isoformat(),status=status) for s,status in zip('AB',['REGISTERED','BLOCKED'])]
            cycle(at+timedelta(minutes=18),root,root,prepare_fn=Mock(return_value={}),
                  reconcile_fn=Mock(return_value=report),run_fn=Mock(return_value={'entry_audit':audit}))
            saved=json.loads(receipt_path(root,at).read_text())['report']
            self.assertEqual(saved['registered'],1)
            self.assertEqual([c['may_register'] for c in saved['disclosure_checks']],[True,False])
