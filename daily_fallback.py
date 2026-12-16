"""Replace incomplete daily histories with one consistent adjusted source."""
import logging
import os
from datetime import timedelta
from functools import lru_cache

import exchange_calendars as xcals
import numpy as np
import pandas as pd

from entry_schedule import NY
from historical_probe import SYMBOL
from market_provider import get_json

SOURCE = 'Alpaca historical SIP; 1Day adjustment=all'


@lru_cache(maxsize=8)
def prior_dates(day):
    start = day - timedelta(days=390)
    cal = xcals.get_calendar('XNYS', start=str(start), end=str(day))
    return tuple(d.date() for d in cal.sessions if d.date() < day)[-252:]


def configured():
    return bool(os.getenv('ALPACA_DATA_KEY') and os.getenv('ALPACA_DATA_SECRET'))


def normalize(rows, dates):
    frame = pd.DataFrame(rows)
    idx = pd.to_datetime(frame['t'], utc=True, format='mixed').dt.tz_convert(NY)
    frame.index = pd.DatetimeIndex(idx).tz_localize(None).normalize()
    if (not frame.index.is_monotonic_increasing or not frame.index.is_unique
            or not set(frame.index.date).issubset(dates)
            or tuple(frame.index.date[-60:]) != dates[-60:]):
        raise ValueError('invalid daily session coverage')
    frame = frame[['l','h','c','v']].astype(float)
    frame.columns = ['Low','High','Close','Volume']
    if (not np.isfinite(frame.values).all() or (frame.Low <= 0).any()
            or (frame.Volume < 0).any() or (frame.Low > frame.Close).any()
            or (frame.Close > frame.High).any()):
        raise ValueError('invalid daily prices')
    return frame


def histories(symbols, at, now):
    """Only completed prior sessions; never request the live SIP window."""
    if not configured():
        return
    dates = prior_dates(at.astimezone(NY).date())
    close = xcals.get_calendar('XNYS', start=str(dates[0]), end=str(dates[-1])).session_close(str(dates[-1]))
    if now < close + timedelta(minutes=16):
        return
    names = sorted({s for s in symbols if isinstance(s, str) and SYMBOL.fullmatch(s)})
    for offset in range(0, len(names), 36):
        block = names[offset:offset+36]
        params = dict(symbols=','.join(block), timeframe='1Day', adjustment='all',
                      feed='sip', start=str(dates[0]), end=close.isoformat(),
                      sort='asc', limit=10000, asof='-')
        collected = {s: [] for s in block}
        try:
            tokens = set()
            while True:
                data = get_json('/v2/stocks/bars', params,
                                os.environ['ALPACA_DATA_KEY'], os.environ['ALPACA_DATA_SECRET'])
                for symbol, rows in data['bars'].items():
                    collected[symbol].extend(rows)
                token = data.get('next_page_token')
                if not token:
                    break
                if token in tokens or len(tokens) >= 10:
                    raise ValueError('daily pagination failed')
                tokens.add(token)
                params['page_token'] = token
        except Exception as exc:
            logging.warning('Historical daily batch unavailable: %s (%s)', type(exc).__name__, getattr(exc,'code',''))
            if getattr(exc,'code',0) in (401,403,429):
                return
            continue
        for symbol, rows in collected.items():
            if not rows:
                continue
            try:
                yield symbol, normalize(rows, dates)
            except (KeyError, ValueError, TypeError, OverflowError):
                logging.warning('Rejected incomplete daily data for %s', symbol)
