"""Read the timestamped regular-market price from the public Yahoo chart feed."""
from datetime import datetime, timezone

from price_policy import require_fresh_market_price

import requests

from historical_probe import SYMBOL, timestamp_ns
from market_calendar import session_at

POLICY = 'public_regular_market_20m_v1'
BASE = 'https://query1.finance.yahoo.com/v8/finance/chart/'


def fetch_public_price(symbol, at, get=requests.get):
    if not SYMBOL.fullmatch(symbol):
        raise ValueError('invalid market symbol')
    url = BASE + symbol
    response = get(url, params={'range':'1d', 'interval':'1m', 'includePrePost':'false'},
                   headers={'User-Agent':'Mozilla/5.0'}, timeout=10, allow_redirects=False)
    if response.status_code != 200:
        raise ValueError(f'public price HTTP {response.status_code}')
    chart = response.json()['chart']
    if chart['error'] is not None or len(chart['result']) != 1:
        raise ValueError('ambiguous public quote response')
    meta = chart['result'][0]['meta']
    return dict(status='PUBLIC_PRICE_RECEIVED', symbol=symbol, decision_time_jst=at.isoformat(),
                source=url, meta=meta)


def validate_times(at, market_time, retrieved_at, now):
    session = session_at(at)
    market = timestamp_ns(market_time)
    retrieved = timestamp_ns(retrieved_at)
    current = timestamp_ns(now.isoformat())
    if not (session['open'] and timestamp_ns(session['market_open']) <= market
            <= timestamp_ns(session['market_close'])):
        raise ValueError('public price outside decision regular session')
    require_fresh_market_price(market_time, now)
    if not (timestamp_ns(at.isoformat()) <= retrieved <= current and market <= retrieved):
        raise ValueError('public price is stale or timestamps are inconsistent')


def public_reference(result, retrieved_at, evidence_uri):
    from historical_probe import decision
    from paper_engine import positive
    at = decision(result['decision_time_jst'])
    meta = result['meta']
    if (meta['symbol'] != result['symbol'] or meta['currency'] != 'USD'
            or result['source'] != BASE + result['symbol']):
        raise ValueError('public quote identity or currency mismatch')
    stamp = meta['regularMarketTime']
    if type(stamp) is not int or not 0 < stamp < 253402300800:
        raise ValueError('missing regular-market timestamp')
    market_time = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
    validate_times(at, market_time, retrieved_at, datetime.fromisoformat(retrieved_at))
    return dict(symbol=result['symbol'], kind='regular_market_price', entry_policy=POLICY,
                decision_time_jst=at.isoformat(), market_time=market_time, retrieved_at=retrieved_at,
                price=positive(meta['regularMarketPrice']), source=result['source'], evidence_uri=evidence_uri,
                reference_age_seconds=(timestamp_ns(retrieved_at)-timestamp_ns(market_time))/1e9,
                provider_verified=True)
