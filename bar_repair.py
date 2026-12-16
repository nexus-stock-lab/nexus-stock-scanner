"""Apply a verified last-session supplement without mutating frozen research."""
import json
from types import SimpleNamespace
import pandas as pd
from scanner import candidate_metrics
from review import preliminary
from strategy_rules import technical_levels
from historical_probe import timestamp_ns

def repaired_candidate(row,md,snapshot,path,at,now):
    x=json.loads(path.read_text());s=row['symbol']
    if (x['symbol']!=s or x['snapshot_sha256']!=snapshot or
        x['source']!='https://stockanalysis.com/stocks/'+s.lower()+'/history/' or
        not timestamp_ns(md['retrieved_at'])<=timestamp_ns(x['retrieved_at'])<=timestamp_ns(now.isoformat())):
        raise ValueError('daily supplement provenance mismatch')
    rows=x['rows'];d,_,h,l,c,adj,v=rows[0];bars=md['bars']
    if (len(rows)!=21 or c!=adj or d<=bars[-1]['date'] or
        [a[0] for a in rows[1:]]!=[a['date'] for a in reversed(bars[-20:])] or
        any(abs(a[5]-b['close'])>.011 or not a[6]>0 for a,b in zip(rows[1:],reversed(bars[-20:]))) or not v>0):
        raise ValueError('inconsistent daily supplement')
    bars=bars+[dict(date=d,low=l,high=h,close=c)]
    if technical_levels(bars,at)['price_date']!=d:raise ValueError('wrong supplement session')
    f=pd.DataFrame(bars).set_index('date').rename(columns=str.title)
    f['Volume']=pd.Series({a[0]:a[6] for a in rows});f.index=pd.to_datetime(f.index)
    current=candidate_metrics(SimpleNamespace(**row),f)
    flags=preliminary(current)
    if current['signal']=='none':flags.append('反発シグナルなし')
    if flags:raise ValueError(f"{d} 日足補完済み: "+'、'.join(flags)+f" (出来高倍率 {current['volume_ratio']:.2f})")
    return {**row,**current},{**md,'bars':bars}


def refresh_missing(row, md, at, now):
    """Refetch just this issuer before freeze; never mix adjustment bases."""
    import math
    import requests
    from scanner import completed_daily_prices, yf
    from entry_schedule import NY
    from datetime import datetime, timezone
    symbol = row['symbol']
    ticker = symbol.replace('.', '-')
    errors = []
    from daily_fallback import histories, SOURCE
    for host in (SOURCE, 'yfinance', 'query2.finance.yahoo.com'):
        try:
            if host == SOURCE:
                frame = next(frame for _, frame in histories([symbol], at, now))
            elif host == 'yfinance':
                frame = yf.download([ticker], period='1y', interval='1d', auto_adjust=True,
                                    threads=False, progress=False, timeout=6)
                if isinstance(frame.columns, pd.MultiIndex):
                    frame = frame.xs(ticker, axis=1, level=1)
            else:
                url = f'https://{host}/v8/finance/chart/{ticker}'
                response = requests.get(url, params={'range':'1y','interval':'1d',
                    'includePrePost':'false'}, timeout=6)
                response.raise_for_status()
                result = response.json()['chart']['result'][0]
                meta = result['meta']
                if meta['symbol'] != ticker or meta['currency'] != 'USD' or meta['exchangeTimezoneName'] != 'America/New_York':
                    raise ValueError('chart identity')
                idx = pd.to_datetime(result['timestamp'],unit='s',utc=True).tz_convert(NY)
                frame = pd.DataFrame(result['indicators']['quote'][0],index=idx).rename(columns=str.title)
                factor = pd.Series(result['indicators']['adjclose'][0]['adjclose'],index=idx)/frame.Close
                for key in ('High','Low','Close'):
                    frame[key] *= factor
            frame = completed_daily_prices(frame,now).dropna(subset=['High','Low','Close','Volume'])
            if not frame.index.is_monotonic_increasing or len(frame)<max(240,len(md.get('bars',[]))-2):
                raise ValueError('incomplete history')
            if frame.index[-1].date() >= at.astimezone(NY).date():
                raise ValueError('future candle')
            if not all(math.isfinite(v) and v>=0 for v in frame.Volume):
                raise ValueError('invalid volume')
            bars = [dict(date=str(d.date()),low=float(b.Low),high=float(b.High),close=float(b.Close))
                    for d,b in frame.iterrows()]
            technical_levels(bars,at)
            fresh = dict(symbol=symbol, source=host+' adjusted daily',bars=bars,
                volumes=[float(v) for v in frame.Volume],
                retrieved_at=datetime.now(timezone.utc).isoformat(), previous_price_date=row.get('price_date'))
            return refreshed_row(row,fresh,at),fresh
        except Exception as exc:
            errors.append(host+':'+type(exc).__name__)
    raise ValueError('daily refresh failed: '+','.join(errors))


def refreshed_row(row, fresh, at):
    import math
    bars=fresh['bars']
    levels=technical_levels(bars,at)
    if (len(bars)<240 or levels['price_date']!=bars[-1]['date'] or
        fresh['symbol']!=row['symbol'] or len(fresh['volumes'])!=len(bars) or
        not all(math.isfinite(v) and v>=0 for v in fresh['volumes'])):
        raise ValueError('invalid refreshed history')
    frame=pd.DataFrame(bars).set_index('date').rename(columns=str.title)
    frame.index=pd.to_datetime(frame.index)
    if not frame.index.is_monotonic_increasing:
        raise ValueError('unordered bars')
    frame['Volume']=fresh['volumes']
    metrics=candidate_metrics(SimpleNamespace(**row),frame)
    flags=preliminary(metrics)
    if metrics['signal']=='none':
        flags.append('反発シグナルなし')
    updated={**row, **{k:str(v) for k,v in metrics.items() if k in row}, 'risk_flags':'、'.join(flags)}
    if flags:
        updated['secondary_status']='要確認（注意あり）'
    return updated
