"""Fixed-host GET-only Alpaca adapter. No broker API or order operation."""
import json
import math
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import Request, HTTPRedirectHandler, build_opener
from zoneinfo import ZoneInfo

from historical_probe import SYMBOL, probe, timestamp_ns
from price_policy import ELIGIBLE, KNOWN, NoEligibleTrade, history_candidate, require_fresh_market_price
from market_calendar import session_at

NANO = 1_000_000_000
NY = ZoneInfo('America/New_York')


def get_json(path, params, key, secret):
    allowed = path == '/v1/corporate-actions' or (path.startswith('/v2/stocks/') and
              path.endswith('/trades') and SYMBOL.fullmatch(path[len('/v2/stocks/'):-len('/trades')]))
    if path == '/v2/stocks/bars':
        symbols = params.get('symbols', '').split(',')
        allowed = (params.get('timeframe') == '1Day' and params.get('feed') == 'sip'
                   and params.get('adjustment') == 'all' and len(symbols) <= 36
                   and all(SYMBOL.fullmatch(s) for s in symbols))
    if not allowed:
        raise ValueError('unsupported historical data GET')
    if not key or not secret:
        raise ValueError('Alpaca data credentials missing')
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs):
            return None
    request = Request('https://data.alpaca.markets'+path+'?'+urlencode(params),method='GET',
                      headers={'APCA-API-KEY-ID':key,'APCA-API-SECRET-KEY':secret,'Accept':'application/json'})
    with build_opener(NoRedirect()).open(request,timeout=30) as response:
        return json.load(response)


def eligible(row):
    update = row.get('u')
    if update in ('canceled','incorrect'):
        return False
    if update not in (None,'corrected'):
        raise ValueError('unknown correction state')
    tape, conditions = row.get('z'), row.get('c')
    if tape not in ELIGIBLE or not isinstance(conditions,list) or not conditions:
        raise ValueError('missing sale conditions/tape')
    if any(not isinstance(c,str) or c not in KNOWN for c in conditions):
        raise ValueError('unknown sale condition')
    if not set(conditions) <= ELIGIBLE[tape]:
        return False
    if 'i' not in row or not row.get('x'):
        raise ValueError('missing trade identity')
    price = float(row['p'])
    if isinstance(row['p'],bool) or not math.isfinite(price) or price <= 0:
        raise ValueError('invalid market price')
    return True


def verified_reference(result, retrieved_at, evidence_uri):
    quote = history_candidate(result,retrieved_at,evidence_uri)
    at = datetime.fromisoformat(quote['decision_time_jst'])
    if not session_at(at)['open']:
        raise ValueError('decision outside regular trading session')
    quote.update(provider_verified=True,
                 provider_validation=quote['source']+'; complete pagination; sale/update conditions; XNYS regular session',
                 warning='Paper reference as observed at retrieval; later vendor revisions may differ.')
    return quote


def probe_entry_history(symbol, at, now, key, secret, fetch_history=probe):
    """Use verified SIP first, then independently check the same window on IEX."""
    primary = fetch_history(symbol, at, now, key, secret)
    if primary['status'] == 'MISSING_CREDENTIALS':
        return primary
    if primary['status'] == 'HISTORY_RECEIVED':
        try:
            history_candidate(primary, now.isoformat(), 'archived after probe')
        except (ValueError, KeyError, TypeError):
            pass
        else:
            return primary
    alternative = fetch_history(symbol, at, now, key, secret, feed='iex')
    if alternative['status'] == 'HISTORY_RECEIVED':
        try:
            history_candidate(alternative, now.isoformat(), 'archived after probe')
        except (NoEligibleTrade, ValueError, KeyError, TypeError):
            pass
        else:
            return {**alternative, 'primary': primary}
    return {**primary, 'alternative': alternative}


def probe_entry_price(symbol, at, now, key, secret):
    from public_price import fetch_public_price
    try:
        history = probe_entry_history(symbol, at, now, key, secret)
        if history['status'] == 'HISTORY_RECEIVED':
            candidate = history_candidate(history, now.isoformat(), 'pending archive')
            require_fresh_market_price(candidate['market_time'], datetime.now(timezone.utc))
            return history
    except (OSError, ValueError, KeyError, TypeError) as exc:
        history = {'status':'HISTORY_UNAVAILABLE', 'reason':str(exc)}
    try:
        public = fetch_public_price(symbol, at)
        return {**public, 'historical_probe':history}
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        return {'status':'PRICE_ACQUISITION_RETRY', 'reason':str(exc), 'historical_probe':history}


def corporate_state(symbol, entry, end, key, secret, fetch=get_json):
    """Any potentially effective corporate action requires explicit reconciliation.

    This collector flags actions; the split adapter may reconcile supported splits.
    No adjusted market prints or dividend cash flows are invented. The provider
    may report actions late; archive the as-observed response and its timestamp.
    """
    entry_day = entry.astimezone(NY).date()
    end_day = end.astimezone(NY).date()
    params={'symbols':symbol,'start':str(entry_day-timedelta(days=365)), 'end':str(end_day),
            'data_quality':'all','limit':1000,'sort':'asc'}
    pages, tokens, actions = [],set(),[]
    for _ in range(20):
        payload=fetch('/v1/corporate-actions',params,key,secret)
        data=payload.get('corporate_actions')
        if not isinstance(data,dict):
            raise ValueError('corporate-action schema not verified')
        pages.append(payload)
        for kind, rows in data.items():
            if not isinstance(rows,list):
                raise ValueError('invalid corporate-action records')
            for row in rows:
                if not isinstance(row,dict):
                    raise ValueError('invalid corporate action')
                symbols={str(v) for k,v in row.items() if k=='symbol' or k.endswith('_symbol')}
                if symbol not in symbols:
                    raise ValueError('corporate-action symbol mismatch')
                effective=row.get('ex_date') or row.get('effective_date') or row.get('process_date')
                if not effective or entry_day <= datetime.fromisoformat(effective).date() <= end_day:
                    actions.append({'kind':kind,**row})
        token=payload.get('next_page_token')
        if not token:
            return {'clear':not actions,'actions':actions,'pages':pages,'asof':end.isoformat(),
                    'complete':True,'source':'https://data.alpaca.markets/v1/corporate-actions',
                    'retrieved_at':datetime.now(timezone.utc).isoformat(),
                    'warning':'Corporate-action publication may lag. Reported actions require verified split-basis reconciliation or a hold.'}
        if not isinstance(token,str) or token in tokens:
            raise ValueError('invalid corporate-action page token')
        tokens.add(token);params={**params,'page_token':token}
    raise ValueError('corporate-action history pagination incomplete')


def collect_interval(symbol,start,end,now,key,secret,max_pages=20,fetch=get_json,clock=None):
    """Inclusive provider query; consumer uses (start,end] to avoid boundary replay."""
    if not SYMBOL.fullmatch(symbol) or not start < end <= now-timedelta(minutes=16):
        raise ValueError('invalid or too-recent history interval')
    iso=lambda dt:dt.astimezone(timezone.utc).isoformat().replace('+00:00','Z')
    params={'start':iso(start),'end':iso(end),'feed':'sip','sort':'asc','limit':10000,'asof':'-'}
    pages, seen_tokens, rows = [],set(),[]
    previous=None
    for _ in range(max_pages):
        payload=fetch('/v2/stocks/'+symbol+'/trades',params,key,secret)
        if payload.get('symbol')!=symbol or not isinstance(payload.get('trades'),list):
            raise ValueError('invalid history response')
        pages.append(payload)
        for row in payload['trades']:
            stamp=timestamp_ns(row['t'])
            if not timestamp_ns(params['start']) <= stamp <= timestamp_ns(params['end']) or (previous is not None and stamp<previous):
                raise ValueError('out-of-range or unordered history')
            previous=stamp
            if isinstance(row['p'],bool) or not math.isfinite(float(row['p'])) or float(row['p'])<=0:
                raise ValueError('invalid history price')
            rows.append(row)
        token=payload.get('next_page_token')
        if not token:
            return {'symbol':symbol,'start':iso(start),'end':iso(end),'pages':pages,
                    'trades':rows,'complete':True,'retrieved_at':(clock() if clock else datetime.now(timezone.utc)).isoformat(),'feed':'sip'}
        if not isinstance(token,str) or token in seen_tokens:
            raise ValueError('repeated or invalid page token')
        seen_tokens.add(token);params={**params,'page_token':token}
    raise ValueError('trade history pagination incomplete; cursor unchanged')


def normalized_stream(raw, corporate, evidence_uri):
    if raw.get('complete') is not True or raw.get('feed')!='sip' or not evidence_uri:
        raise ValueError('complete archived SIP history required')
    start,end=timestamp_ns(raw['start']),timestamp_ns(raw['end'])
    by_time={};seen={}
    import exchange_calendars as xcals
    first=datetime.fromisoformat(raw['start']).astimezone(NY).date()
    last=datetime.fromisoformat(raw['end']).astimezone(NY).date()
    cal=xcals.get_calendar('XNYS',start=str(first-timedelta(days=7)),end=str(last+timedelta(days=7)))
    for row in raw['trades']:
        stamp=timestamp_ns(row['t'])
        if not start <= stamp <= end:
            raise ValueError('history outside coverage')
        if stamp==start or not eligible(row):
            continue
        dt=datetime.fromisoformat(row['t'].replace('Z','+00:00'))
        day=dt.astimezone(NY).date().isoformat()
        if not cal.is_session(day):
            continue
        session=cal.schedule.loc[day]
        if not timestamp_ns(session['open'].isoformat()) <= stamp < timestamp_ns(session['close'].isoformat()):
            continue
        identity=(day,str(row['i']),row['x'],row['z'])
        siblings = seen.setdefault(identity, {})
        observation = (stamp, float(row['p']))
        if observation in siblings:
            continue
        # UTP FINRA IDs are scoped by sub-market center, a field absent
        # from Alpaca's historical trades. Preserve the competing prints.
        if siblings and (row['x'], row['z']) != ('D', 'C'):
            raise ValueError('conflicting trade identity')
        q={'symbol':raw['symbol'],'kind':'trade','market_time':row['t'],
                        'retrieved_at':raw['retrieved_at'],'price':float(row['p']),
                        'source':'Alpaca historical SIP','evidence_uri':evidence_uri,
                        'trade_id':row['i'],'exchange':row['x'],'tape':row['z'],'update_state':row.get('u')}
        if siblings:
            for previous in siblings.values():
                previous['ambiguous_trade_identity'] = True
            q['ambiguous_trade_identity'] = True
        siblings[observation] = q
        # Preserve every distinct actual print. Settlement decides whether a
        # same-time group is harmless or makes the exit price unknowable.
        by_time.setdefault(stamp,[]).append(q)
    return {'coverage_start':raw['start'],'coverage_end':raw['end'],'complete':True,
            'corporate_actions_clear':corporate.get('clear') is True,
            'source':'Alpaca historical SIP','evidence_uri':evidence_uri,
            'trades':[q for t in sorted(by_time) for q in by_time[t]]}
