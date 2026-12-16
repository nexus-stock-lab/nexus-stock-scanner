from datetime import datetime
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import json

import pandas as pd
import scanner
from daily_fallback import histories, normalize, prior_dates, NY, SOURCE
from strategy_rules import technical_levels


@patch.dict(os.environ, ALPACA_DATA_KEY='test', ALPACA_DATA_SECRET='test')
class DailyFallback(unittest.TestCase):
    at = datetime.fromisoformat('2026-12-16T23:45:00+09:00')
    now = datetime.fromisoformat('2026-12-16T18:00:00+09:00')

    def setUp(self):
        self.days = prior_dates(self.at.astimezone(NY).date())
        self.rows = [dict(t=str(d)+'T05:00:00Z', l=8, h=16, c=10, v=300000) for d in self.days]
        self.rows[-1].update(c=10.3, v=650000)

    def test_refresh_before_selection_and_preserve_fresh(self):
        stocks = pd.DataFrame([dict(symbol=s, name='Sample', exchange='NASDAQ') for s in ['AAA','BBB','CCC',float('nan'),None]])
        fresh = dict(symbol='AAA',price_date='2026-12-15')
        stale = dict(symbol='BBB',price_date='2026-12-14')
        pages = [dict(bars={'BBB':self.rows[:-1]},next_page_token='next'),
                 dict(bars={'BBB':self.rows[-1:],'CCC':self.rows[:-1]})]
        with TemporaryDirectory() as folder, patch.object(scanner,'OUT',Path(folder)), patch(
                'daily_fallback.get_json',side_effect=pages) as request:
            scored, n = scanner.restore_histories(stocks,[fresh,stale],self.at,self.now)
            self.assertEqual(request.call_args.args[1]['symbols'],'BBB,CCC')
            self.assertEqual(n,1)
            self.assertEqual(scored[0],fresh)
            self.assertEqual(scored[1]['signal'],'反発初動')
            md=json.loads(next(Path(folder).glob('daily_bars/*.json')).read_text())
            self.assertEqual(md['source'],SOURCE)
            self.assertEqual(technical_levels(md['bars'],self.at)['price_date'],'2026-12-15')

    def test_literal_na_ticker_is_not_a_float(self):
        from unittest.mock import Mock
        header = "Symbol|Security Name|Test Issue|ETF\n"
        other = "ACT Symbol|Security Name|Test Issue|ETF|Exchange\n"
        with TemporaryDirectory() as folder, patch.object(scanner,'OUT',Path(folder)), patch(
                'scanner.requests.get', side_effect=[Mock(text=header+'NA|Example|N|N\n'),
                                                     Mock(text=other+'XYZ|Other|N|N|N\n')]):
            frame, _ = scanner.universe()
            self.assertEqual(list(frame.symbol), ['NA','XYZ'])

    def test_no_partial_or_mixed_history(self):
        for rows in [self.rows[:-1],self.rows[:-2]+self.rows[-1:],self.rows+self.rows[-1:],
                     self.rows+[dict(self.rows[-1],t='2026-12-16T05:00:00Z')],
                     self.rows[:-1]+[dict(self.rows[-1],c=float('nan'))]]:
            with self.assertRaises(ValueError):
                normalize(rows,self.days)

    def test_no_current_sip_or_wrong_issuer(self):
        with patch('daily_fallback.get_json',return_value={'bars':{'WRONG':self.rows}}) as get:
            self.assertFalse(list(histories(['TEST'],self.at,datetime.fromisoformat('2026-12-15T21:01:00+00:00'))))
            get.assert_not_called()
            self.assertFalse(list(histories(['TEST'],self.at,self.now)))
            self.assertEqual(get.call_args.args[1]['end'],'2026-12-15T21:00:00+00:00')
