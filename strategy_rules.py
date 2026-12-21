"""Owner-approved NEXUS rules v1 (2026-10-27). No orders or inferred clearances."""
import math
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from historical_probe import decision, timestamp_ns

LEGACY_VERSION = 'nexus_rules_20261027_v1'
PREVIOUS_VERSION = 'nexus_rules_20261105_v2'
VERSION = 'nexus_rules_20261105_v3'
NY = ZoneInfo('America/New_York')


def number(value):
    if isinstance(value, bool):
        raise ValueError('boolean is not a financial number')
    value = float(value)
    if not math.isfinite(value):
        raise ValueError('finite number required')
    return value


def financial_quality(current_revenue, prior_revenue, operating_income, prior_operating_income):
    revenue, prior, income, old_income = map(number, (current_revenue, prior_revenue, operating_income, prior_operating_income))
    if prior <= 0 or revenue <= 0:
        raise ValueError('positive comparable revenue required')
    return {'pass': revenue > prior and (income > 0 or income > old_income),
            'revenue_growth_pct': 100*(revenue/prior-1),
            'operating_income': income, 'prior_operating_income': old_income}


def earnings_clear(earnings_date, at):
    """Exclude announcement session and its three preceding US sessions."""
    import exchange_calendars as xcals
    day = date.fromisoformat(earnings_date)
    today = at.astimezone(NY).date()
    if day < today:
        raise ValueError('next earnings date is stale')
    cal = xcals.get_calendar('XNYS', start=str(today-timedelta(days=14)), end=str(day+timedelta(days=14)))
    # A non-session announcement is still excluded on its calendar day; count
    # the three actual market sessions preceding it, not three calendar days.
    sessions = cal.sessions_in_range(str(today-timedelta(days=14)), str(day))
    before = [s.date() for s in sessions if s.date() < day]
    if len(before) < 3:
        raise ValueError('earnings session calendar incomplete')
    return not before[-3] <= today <= day


def technical_levels(bars, at):
    """Frozen daily lows/highs, previous 20/60 completed regular sessions only."""
    import exchange_calendars as xcals
    today = at.astimezone(NY).date()
    cal = xcals.get_calendar('XNYS', start=str(today-timedelta(days=130)), end=str(today))
    expected = [s.date().isoformat() for s in cal.sessions if s.date() < today][-60:]
    rows = {}
    for b in bars:
        day = date.fromisoformat(b['date']).isoformat()
        if day >= today.isoformat():
            continue
        if day in rows:
            raise ValueError('duplicate daily bar')
        low, high, close = map(number, (b['low'], b['high'], b['close']))
        if not 0 < low <= close <= high:
            raise ValueError('invalid daily OHLC')
        rows[day] = {'low':low,'high':high,'close':close}
    if len(expected) != 60 or any(day not in rows for day in expected):
        raise ValueError('60 completed US sessions required; no missing bars')
    return {'stop_price': min(rows[d]['low'] for d in expected[-20:]),
            'target_price': max(rows[d]['high'] for d in expected),
            'price_date': expected[-1], 'previous_close': rows[expected[-1]]['close'],
            'rules_version':VERSION}


def checked(record, at, required=True):
    """A semantic review must carry archived evidence; UNKNOWN never passes."""
    if required and record.get('value') is not True:
        raise ValueError('official assertion not verified')
    for field in ('source','evidence_sha256','excerpt','rationale'):
        if not isinstance(record.get(field),str) or not record[field].strip():
            raise ValueError('official review missing '+field)
    if not record['source'].startswith('https://'):
        raise ValueError('official HTTPS source required')
    if not timestamp_ns(record['published_at']) <= timestamp_ns(record['checked_at']) <= timestamp_ns(at.isoformat()):
        raise ValueError('official review is future or checked after decision')
    return {'status':'PASS','source':record['source'],'rationale':record['rationale'],
            'checked_at':record['checked_at'],'evidence_sha256':record['evidence_sha256']}


def quoted_earnings_date(record):
    day=date.fromisoformat(record['date'])
    spellings=(day.isoformat(),day.strftime('%B ')+str(day.day)+day.strftime(', %Y'),
               day.strftime('%b ')+str(day.day)+day.strftime(', %Y'),f'{day.month}/{day.day}/{day.year}')
    if not any(s in record['excerpt'] for s in spellings):
        raise ValueError('announced earnings date missing from official quote')
    return day.isoformat()



def earnings_review(record, at):
    result=checked(record,at)
    if record.get('date'):
        if record.get('next_date_unannounced') is True:
            raise ValueError('announced date cannot use recent-results exception')
        if not earnings_clear(quoted_earnings_date(record),at):
            raise ValueError('inside 3-session earnings exclusion window')
        return {**result,'policy':'ANNOUNCED_DATE_3_SESSION_EXCLUSION'}
    if record.get('next_date_unannounced') is not True:
        raise ValueError('unannounced next earnings needs explicit human confirmation')
    last=quoted_earnings_date({**record,'date':record.get('last_earnings_date')})
    age=(at.astimezone(NY).date()-date.fromisoformat(last)).days
    if not 0<=age<=60:
        raise ValueError('last announced results outside 60-calendar-day window')
    if date.fromisoformat(last)>datetime_from_publication(record['published_at']):
        raise ValueError('last results date is later than its evidence publication')
    return {**result,'policy':'UNANNOUNCED_NEXT_DATE_LAST_RESULTS_60D',
            'last_earnings_date':last,'elapsed_calendar_days':age,
            'next_earnings_date':None}


def datetime_from_publication(value):
    from datetime import datetime
    return datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(NY).date()


def build_plan(row, bars, financials, review, at, prepared_at, technical_source):
    """Numeric checks plus separate source-backed qualitative clearances."""
    decision(at.isoformat())
    if timestamp_ns(prepared_at) > timestamp_ns(at.isoformat()):
        raise ValueError('plan preparation missed decision')
    if row['symbol'] != review['symbol'] or row['symbol'] != financials['symbol']:
        raise ValueError('review identity mismatch')
    if review.get('rules_version') != VERSION:
        raise ValueError('official review needs current approved rules')
    if review.get('financial_evidence_sha256') != financials['evidence_sha256']:
        raise ValueError('review does not cover latest retrieved financials')
    q = financial_quality(*(financials[k] for k in ('revenue','prior_revenue','operating_income','prior_operating_income')))
    if not q['pass']:
        raise ValueError('financial quality failed')
    if timestamp_ns(financials['checked_at']) > timestamp_ns(at.isoformat()):
        raise ValueError('financials checked after decision')
    levels = technical_levels(bars, at)
    # scanner.candidate_metrics serializes the same close at four decimals.
    # Only that exact rounding is allowed; never use it as the threshold basis.
    prior = levels['previous_close']
    if row.get('price_date') != levels['price_date'] or number(row.get('close')) not in (prior, round(prior, 4)):
        raise ValueError('previous close evidence mismatch')
    guidance = checked(review['guidance_not_lowered'],at)
    decline = checked(review['decline_explanation_verified'],at)
    checked(review['no_material_business_impairment'],at)
    earning = earnings_review(review['next_earnings'],at)
    if row['signal'] not in ('反発確認','反発初動'):
        raise ValueError('unrecognized signal')
    if number(row['avg_dollar_volume_20']) < 2_000_000 or number(row['close']) < 2:
        raise ValueError('original liquidity/price rule failed')
    evidence_check = {'status':'PASS','source':technical_source,
                      'rationale':'Frozen prior-session scan; original signal and liquidity thresholds',
                      'checked_at':prepared_at}
    checks = {'fundamentals':{**guidance,'rationale':str(q)+'; '+guidance['rationale']},
              'earnings':earning,'decline_cause':decline,
              'liquidity':dict(evidence_check),'signal':dict(evidence_check),
              'stop':{**evidence_check,'rationale':'Minimum low of prior 20 completed US sessions'},
              'target':{**evidence_check,'rationale':'Maximum high of prior 60 completed US sessions'}}
    return {'symbol':row['symbol'],'signal':row['signal'],'decision_time_jst':at.isoformat(),
            'prepared_at':prepared_at,'stop_price':levels['stop_price'],'target_price':levels['target_price'],
            'checks':checks,'rules_version':VERSION,'financials':financials,
            'official_review':review,'technical_levels':levels}


def rebound_entry_clear(entry_price, previous_close):
    """Reject new entries at or below -3% versus comparable prior close."""
    from decimal import Decimal
    entry, close = map(number, (entry_price, previous_close))
    if entry <= 0 or close <= 0:
        raise ValueError('positive comparable prices required')
    return Decimal(str(entry)) * 100 > Decimal(str(close)) * 97


def plan_previous_close(plan, at):
    """Require the prospectively validated prior-session close on the frozen plan."""
    import exchange_calendars as xcals
    day = at.astimezone(NY).date()
    cal = xcals.get_calendar('XNYS', start=str(day-timedelta(days=14)), end=str(day))
    dates = [s.date().isoformat() for s in cal.sessions if s.date() < day]
    levels = plan.get('technical_levels') or {}
    if not dates or levels.get('price_date') != dates[-1] or 'previous_close' not in levels:
        raise ValueError('previous close evidence missing or wrong session')
    prior = number(levels['previous_close'])
    if prior <= 0:
        raise ValueError('positive previous close required')
    return prior
