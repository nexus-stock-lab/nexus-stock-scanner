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
