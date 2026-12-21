"""Stage research before decision, collect SIP history afterwards; never auto-PASS research.

No order API, posting or notification client. Only existing candidate rules are used.
"""
import argparse
import csv
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

from historical_probe import timestamp_ns
from market_calendar import JST, latest_due_decision, next_decision, session_at
from paper_engine import digest, run, settle, instant, validate_ledger, scenario_replay_request
from public_price import public_reference
from price_policy import history_candidate
from strategy_rules import VERSION, build_plan, technical_levels, rebound_entry_clear, plan_previous_close
from official_data import collect_financials, load_ticker_map, public_json, verify_review_documents
from market_provider import verified_reference, probe_entry_price, corporate_state, collect_interval, normalized_stream
from price_policy import NoEligibleTrade
from review_intake import load_confirmed_review
from disclosure_guard import fetch_disclosures
from corporate_actions import prepare_corporate_history, split_replay_request

PENDING = ('Official guidance/decline-cause review where evidence is missing',)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix+'.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def freeze_research(now, root=Path('input'), out=Path('output'), collect_official=False):
    """Immutable date-keyed research snapshot, not an approved plan or fill."""
    from entry_schedule import next_slot, session_date
    # Use the same prospective v3 session as the review and rolling planner.
    # JST midnight must not switch an active NY session to tomorrow's bars.
    at = next_slot(now)
    date = session_date(at)
    path = root/'research'/f'{date}.json'
    if path.exists():
        return json.loads(path.read_text())
    if collect_official and out == Path('output') and (out/'all_scored.csv').exists() and (out/'universe.csv').exists():
        from daily_fallback import configured
        if configured():
            import pandas as pd
            import scanner, review
            stocks = pd.read_csv(out/'universe.csv', keep_default_na=False)
            scored = pd.read_csv(out/'all_scored.csv', keep_default_na=False).to_dict('records')
            current, restored = scanner.restore_histories(stocks, scored, at, now)
            if not current and not scored:
                raise ValueError('no completed prior-session prices; research not frozen')
            if restored:
                data = pd.DataFrame(current)
                data[(data.signal != 'none') & data.liquidity_flag & data.price_flag].sort_values(
                    'priority', ascending=False).to_csv(out/'candidates.csv', index=False)
                review.main(inspect=False)
    with (out/'secondary_review.csv').open(encoding='utf-8-sig', newline='') as src:
        rows = list(csv.DictReader(src))
    seen = set()
    for row in rows:
        if row['symbol'] in seen:
            raise ValueError('duplicate research symbol')
        seen.add(row['symbol'])
    value = {'prepared_at': now.isoformat(), 'decision_time_jst': at.isoformat(),
             'kind': 'RESEARCH_ONLY', 'source_sha256': digest(rows), 'rows': rows,
             'pending_rule_definitions': list(PENDING)}
    value['market_data'] = {}
    value['financials'] = {}
    value['financial_audit'] = []
    value['issuer_ir'] = {}
    eligible = [r for r in rows if r.get('secondary_status')=='二次調査候補']
    for row in eligible:
        bars_path=out/'daily_bars'/(digest_symbol(row['symbol'])+'.json')
        if bars_path.exists():
            value['market_data'][row['symbol']]=json.loads(bars_path.read_text())
    if collect_official and eligible:
        # A morning/manual run can still have only the penultimate session.
        # Do not freeze an unusable immutable snapshot and prevent a later retry.
        ready=[]; rejected=[]; refreshed=[]
        for row in eligible:
            symbol=row['symbol']
            try:
                technical_levels(value['market_data'].get(symbol,{}).get('bars',[]),at)
                ready.append(symbol)
            except ValueError as exc:
                md=value['market_data'].get(symbol,{})
                if row.get('price_date') and 'no missing bars' in str(exc):
                    from bar_repair import refresh_missing
                    try:
                        updated, fresh=refresh_missing(row,md,at,now)
                    except ValueError as failure:
                        exc=failure
                    else:
                        row.update(updated)
                        value['market_data'][symbol]=fresh
                        refreshed.append({'symbol':symbol,'signal':row['signal'],'status':row['secondary_status']})
                        if row['secondary_status']=='二次調査候補':
                            ready.append(symbol)
                        continue
                rejected.append({'symbol':symbol,'reason':str(exc),
                    **daily_bar_gaps(value['market_data'].get(symbol,{}).get('bars',[]),at)})
        write_json(out/'preparation_status.json',{
            'decision_time_jst':at.isoformat(),
            'status':'BAR_HISTORY_READY' if ready else 'NO_COMPLETE_BAR_HISTORY_RETRY_REQUIRED',
            'ready_symbols':ready,'rejected':rejected,'refreshed':refreshed,
            'may_register':False})
        if refreshed:
            value['source_sha256']=digest(rows)
            eligible=[row for row in eligible if row['secondary_status']=='二次調査候補']
        if not ready and eligible:
            raise ValueError('no candidate has complete prior-session bars; research not frozen; rerun prepare after data is available')
    monitored=list(eligible)
    ledger_path=root/'trades.csv'
    if ledger_path.exists():
        known={r['symbol'] for r in monitored}
        for trade in csv.DictReader(ledger_path.read_text(encoding='utf-8-sig').splitlines()):
            if trade['status']=='OPEN' and trade['symbol'] not in known:
                monitored.append({'symbol':trade['symbol']});known.add(trade['symbol'])
    if collect_official and monitored:
        try:
            mapping=load_ticker_map(public_json)
        except Exception:
            mapping=None
            value['financial_audit'].append({'status':'SEC_MAPPING_UNAVAILABLE'})
        if mapping is not None:
            for row in monitored:
                try:
                    collected=datetime.now(JST)
                    if collected >= at:
                        upcoming = next_slot(collected)
                        if session_date(upcoming) != date:
                            raise ValueError('official data collection missed session')
                        at = upcoming
                    value['financials'][row['symbol']]=collect_financials(row['symbol'],at,collected,root,ticker_map=mapping)
                except Exception as exc:
                    audit = {'symbol':row['symbol'],'status':'UNVERIFIED','reason':type(exc).__name__}
                    if type(exc) is ValueError:
                        audit['detail'] = str(exc)[:200]
                    value['financial_audit'].append(audit)
                from issuer_ir import collect_issuer_ir
                value['issuer_ir'][row['symbol']]=collect_issuer_ir(row['symbol'],at,datetime.now(JST),root)
    if collect_official:
        write_json(out/'issuer_ir_status.json',{'mode':'IR_RESEARCH_ONLY','may_register':False,
                   'results':list(value['issuer_ir'].values())})
        update_scenarios(value['financials'],datetime.now(JST),root)
    completed = datetime.now(JST) if collect_official else now
    at = next_slot(completed)
    if session_date(at) != date:
        raise ValueError('preparation missed session; no retrospective research snapshot')
    value['decision_time_jst'] = at.isoformat()
    value['prepared_at'] = completed.isoformat()
    value['snapshot_sha256']=digest({k:v for k,v in value.items() if k!='snapshot_sha256'})
    write_json(path, value)
    return value


def daily_bar_gaps(bars, at):
    """Diagnostic only: never fills missing candles or relaxes technical_levels."""
    import exchange_calendars as xcals
    from zoneinfo import ZoneInfo
    day = at.astimezone(ZoneInfo('America/New_York')).date()
    cal = xcals.get_calendar('XNYS',start=str(day-timedelta(days=130)),end=str(day))
    expected = [s.date().isoformat() for s in cal.sessions if s.date()<day][-60:]
    available = {b.get('date') for b in bars if isinstance(b,dict)}
    return {'required_last_session':expected[-1] if expected else None,
            'missing_20_sessions':[d for d in expected[-20:] if d not in available],
            'missing_60_sessions':[d for d in expected if d not in available],
            'bars_sha256':digest(bars)}


def digest_symbol(symbol):
    import hashlib
    return hashlib.sha256(symbol.encode()).hexdigest()


def prepare_plans(now, root=Path('input'), out=Path('output'),at=None,rolling=False,publish=True):
    from entry_schedule import session_date,plan_path
    at=at or next_decision(now)
    if now>at:raise ValueError('cannot prepare a past checkpoint')
    day=session_date(at) if rolling else at.date().isoformat()
    path=root/'research'/f'{day}.json'
    report={'decision_time_jst':at.isoformat(),'rules_version':VERSION,'plans':[],'audit':[],
            'prepared_at':now.isoformat()}
    if not path.exists():
        report['audit'].append({'status':'NO_PREDECISION_RESEARCH'})
    else:
        research=json.loads(path.read_text())
        expected=research.get('snapshot_sha256')
        if not expected or digest({k:v for k,v in research.items() if k!='snapshot_sha256'})!=expected:
            raise ValueError('research snapshot proof mismatch')
        from review_workflow import run as run_source_reviews
        run_source_reviews(path,now,root,promote=True)
        reviews_path=root/'official_reviews.json'
        reviews=json.loads(reviews_path.read_text()) if reviews_path.exists() else {}
        held=set()
        if (root/'trades.csv').exists():
            with (root/'trades.csv').open(encoding='utf-8-sig',newline='') as ledger:
                held={trade['symbol'] for trade in csv.DictReader(ledger) if trade['status']=='OPEN'}
        for row in research['rows']:
            if row.get('secondary_status')!='二次調査候補':
                continue
            symbol=row['symbol']
            if symbol in held:
                report['audit'].append({'symbol':symbol,'status':'ALREADY_OPEN',
                                        'reason':'Open paper position; no new entry plan'})
                continue
            try:
                review=load_confirmed_review(symbol,research['financials'].get(symbol,{}),at,now,root,session_scope=rolling)
                if review is None and not rolling:
                    review=reviews.get(at.date().isoformat(),{}).get(symbol)
                if not review:
                    raise ValueError('official guidance, decline and earnings evidence missing')
                verify_review_documents(review,root,financials=research['financials'][symbol])
                md=research['market_data'][symbol]
                if md['symbol']!=symbol or timestamp_ns(md['retrieved_at'])>timestamp_ns(now.isoformat()):
                    raise ValueError('daily bars provenance mismatch')
                technical_source=f"{path}#daily-bars:{symbol}"
                supplement=root/'bar_repairs'/day/(symbol+'.json')
                if supplement.exists():
                    from bar_repair import repaired_candidate
                    row,md=repaired_candidate(row,md,research['snapshot_sha256'],supplement,at,now)
                    technical_source=f"{path}#daily-bars:{symbol} + {supplement}"
                elif rolling and row.get('price_date') and daily_bar_gaps(md['bars'],at)['missing_60_sessions']:
                    from bar_repair import refresh_missing
                    retry=root/'bar_refresh'/day/(symbol+'.json')
                    if not retry.exists():
                        updated,fresh=refresh_missing(row,md,at,now)
                        write_json(retry,{'research_sha256':expected,'market_data':fresh})
                    packet=json.loads(retry.read_text())
                    from bar_repair import refreshed_row
                    md=packet['market_data']
                    row=refreshed_row(row,md,at)
                    if (packet['research_sha256']!=expected or md['symbol']!=symbol or
                        row['symbol']!=symbol or timestamp_ns(md['retrieved_at'])>timestamp_ns(datetime.now(JST).isoformat())
                        or timestamp_ns(md['retrieved_at'])>timestamp_ns(at.isoformat())):
                        raise ValueError('invalid refresh receipt')
                    if row['secondary_status']!='二次調査候補':
                        raise ValueError('refreshed signal blocked: '+row['risk_flags'])
                    technical_source=str(retry)
                plan=build_plan(row,md['bars'],research['financials'][symbol],review,at,
                                now.isoformat(),technical_source)
                report['plans'].append(plan)
            except (ValueError,KeyError,TypeError,OSError) as exc:
                report['audit'].append({'symbol':symbol,'status':'BLOCKED','reason':str(exc)})
    report['sha256']=digest({k:v for k,v in report.items() if k!='sha256'})
    # Candidate plans may be refreshed before the decision; never after it.
    if publish:
        write_json(plan_path(root,at) if rolling else root/'plans'/f'{at.date().isoformat()}.json',report)
        write_json(out/'plan_status.json',report)
    return report



def scheduled_finalize(now, root=Path('input'), out=Path('output')):
    """A delayed evening schedule must never become tomorrow's plan."""
    local=now.astimezone(JST)
    at=local.replace(hour=23,minute=45,second=0,microsecond=0)
    if local.hour<12:at-=timedelta(days=1)
    if not at-timedelta(minutes=10)<=local<=at:
        report={'decision_time_jst':at.isoformat(),'status':'MISSED_PREDECISION_FINALIZE',
                'observed_at':local.isoformat(),'plans_changed':False,
                'reason':'Scheduled finalization arrived after decision; no retrospective or next-day plan'}
        write_json(out/'plan_status.json',report)
        return report
    return prepare_plans(now,root,out)


def reconcile(now, root=Path('input'), out=Path('output'), fetch_probe=probe_entry_price, calendar=session_at, clock=None, fetch_corporate=corporate_state, disclosure_fetcher=fetch_disclosures,at=None,rolling=False):
    from entry_schedule import session_date,plan_path
    at = at or latest_due_decision(now)
    out.mkdir(exist_ok=True, parents=True)
    # Never reuse an earlier invocation's validated evidence file.
    (out/'verified_evidence.json').unlink(missing_ok=True)
    report = {'decision_time_jst': at.isoformat(), 'paper_only': True,
              'pending_evidence': list(PENDING), 'prices': [], 'registered': None}
    try:
        session = calendar(at)
        report['session'] = session
        if not session['open']:
            report['status'] = 'NON_TRADING_SESSION'
            return report
        path = root/'research'/f'{session_date(at) if rolling else at.date().isoformat()}.json'
        if not path.exists():
            report['status'] = 'NO_PREDECISION_RESEARCH'
            return report
        research = json.loads(path.read_text())
        same_decision=(session_date(datetime.fromisoformat(research['decision_time_jst']))==session_date(at)) if rolling else research['decision_time_jst']==at.isoformat()
        if research['kind'] != 'RESEARCH_ONLY' or timestamp_ns(research['prepared_at']) > timestamp_ns(at.isoformat()) or not same_decision:
            raise ValueError('research was not frozen before decision')
        if (not research.get('snapshot_sha256') or
                research['snapshot_sha256']!=digest({k:v for k,v in research.items() if k!='snapshot_sha256'})):
            raise ValueError('research snapshot proof mismatch')
        if digest(research['rows']) != research['source_sha256']:
            raise ValueError('research snapshot hash mismatch')
        # This is an acquisition diagnostic budget, never an entry eligibility rule.
        candidates = [r for r in research['rows'] if r.get('secondary_status') == '二次調査候補']
        report['research_candidates'] = len(candidates)
        frozen_path=plan_path(root,at) if rolling else root/'plans'/f'{at.date().isoformat()}.json'
        frozen=json.loads(frozen_path.read_text()) if frozen_path.exists() else None
        plans=[]
        if frozen is not None:
            if (frozen.get('rules_version')!=VERSION or frozen['decision_time_jst']!=at.isoformat()
                    or timestamp_ns(frozen['prepared_at'])>timestamp_ns(at.isoformat())
                    or frozen.get('sha256')!=digest({k:v for k,v in frozen.items() if k!='sha256'})):
                raise ValueError('plan snapshot is invalid or late')
            plans=frozen['plans']
        report['plan_audit']=frozen.get('audit',[]) if frozen else [{'status':'NO_PREDECISION_PLANS'}]
        # Every approved plan is priced; the diagnostic budget only limits the
        # remaining unapproved research candidates, never trade eligibility.
        report['disclosure_checks']=[]
        fresh=[]
        for plan in plans:
            check=disclosure_fetcher(plan,at,root,clock or (lambda:datetime.now(JST)))
            report['disclosure_checks'].append({'symbol':plan['symbol'],**check})
            if check.get('status')=='NO_NEW_SEC_FILINGS_OBSERVED':
                fresh.append(plan)
            else:
                report['plan_audit'].append({'symbol':plan['symbol'],'status':'BLOCKED',
                                            'reason':check.get('status','DISCLOSURE_CHECK_MISSING')})
        plans=fresh
        approved={p['symbol']:p for p in plans}
        ordered=[r for r in candidates if r['symbol'] in approved]+[r for r in candidates if r['symbol'] not in approved]
        budget = int(os.getenv('NEXUS_PRICE_DIAGNOSTIC_LIMIT', '30'))
        if not 1 <= budget <= 200:
            raise ValueError('diagnostic budget must be 1..200')
        quotes=[]
        requested=([r for r in ordered if r['symbol'] in approved] if rolling else ordered[:max(budget,len(approved))])
        for row in requested:
            symbol = row['symbol']
            try:
                result = fetch_probe(symbol, at, now, os.getenv('ALPACA_DATA_KEY',''), os.getenv('ALPACA_DATA_SECRET',''))
            except (OSError, ValueError) as exc:
                report['prices'].append({'symbol':symbol,'status':'SIP_ACQUISITION_RETRY',
                                         'reason':type(exc).__name__})
                continue
            result['retrieved_at'] = (clock() if clock else datetime.now(JST)).isoformat()
            raw = root/'market_evidence'/f'{digest(result)}.json'
            write_json(raw, result)
            item = {'symbol': symbol, 'status': result['status'], 'evidence_uri': str(raw)}
            if result['status'] in ('HISTORY_RECEIVED', 'PUBLIC_PRICE_RECEIVED'):
                try:
                    normalize = public_reference if result['status'] == 'PUBLIC_PRICE_RECEIVED' else verified_reference
                    quote = normalize(result, result['retrieved_at'], str(raw))
                    # Preserve verified quote provenance even when an entry rule blocks it.
                    item.update(price=quote['price'], market_time=quote['market_time'],
                                source=quote['source'], retrieved_at=quote['retrieved_at'],
                                reference_age_seconds=quote['reference_age_seconds'],
                                provider_verified=True)
                    if symbol in approved:
                        # Use the exact same validated daily history used to prepare
                        # this frozen plan (including any predecision repair).
                        prior = plan_previous_close(approved[symbol], at)
                        item.update(previous_close=prior,
                                    previous_close_date=approved[symbol]['technical_levels']['price_date'])
                        if not rebound_entry_clear(quote['price'], prior):
                            item.update(status='ENTRY_DECLINE_BLOCKED',
                                        reason='entry decline at or below -3% versus previous close')
                            report['prices'].append(item)
                            continue
                        ca=fetch_corporate(symbol,at,at,os.getenv('ALPACA_DATA_KEY',''),os.getenv('ALPACA_DATA_SECRET',''))
                        ca_path=root/'market_evidence'/f'{digest(ca)}.json'
                        write_json(ca_path,ca)
                        if ca.get('clear') is not True:
                            history=prepare_corporate_history(ca,symbol,at,at,
                                clock() if clock else datetime.now(JST),str(ca_path))
                            if history is None or history['events']:
                                raise ValueError('corporate-action tracking preflight not clear')
                            quote['corporate_history_sha256']=history['sha256']
                        quote['corporate_evidence_uri']=str(ca_path)
                        quotes.append(quote)
                    item.update(status='REFERENCE_OBSERVED', price=quote['price'], market_time=quote['market_time'],
                                source=quote['source'], retrieved_at=quote['retrieved_at'],
                                reference_age_seconds=quote['reference_age_seconds'],
                                provider_verified=True, reason='Reference price verified; entry still requires approved evidence-bearing plan')
                except NoEligibleTrade as exc:
                    item.update(status='NO_ELIGIBLE_SIP_TRADE',reason=str(exc))
                except Exception as exc:
                    item.update(status='BLOCKED', reason=str(exc) if isinstance(exc,ValueError) else type(exc).__name__)
            elif result['status']=='NO_TRADES' and result.get('complete_pagination') is True:
                item.update(status='NO_ELIGIBLE_SIP_TRADE',reason='complete SIP history has no trades')
            report['prices'].append(item)
        report['price_diagnostics_deferred'] = max(0, len(candidates)-len(requested))
        write_json(out/'verified_evidence.json',{'plans':plans,'quotes':quotes,'streams':{}})
        report['verified_quote_count'] = len(quotes)
        report['status'] = 'VERIFIED_INPUT_READY' if plans else 'NO_VERIFIED_PLANS'
        return report
    except (ValueError, KeyError, TypeError, OSError) as exc:
        report.update(status='BLOCKED', reason=str(exc))
        return report
    finally:
        write_json(out/'daily_status.json', report)


def update_scenarios(financials, now, root):
    """Keep the earliest verified post-entry deterioration; stale reviews cannot overwrite it."""
    path=root/'trades.csv'
    if not path.exists():
        return []
    ledger=list(csv.DictReader(path.read_text(encoding='utf-8-sig').splitlines()))
    event_path=root/'scenario_exits.json'
    events=json.loads(event_path.read_text()) if event_path.exists() else {}
    reviews_path=root/'official_reviews.json'
    reviews=json.loads(reviews_path.read_text()) if reviews_path.exists() else {}
    audit=[]
    for trade in ledger:
        if trade['status']!='OPEN':
            continue
        if trade['trade_id'] in events:
            event=events[trade['trade_id']]
            audit.append({'trade_id':trade['trade_id'],'status':'VERIFIED_EXIT_TRIGGER',
                          'trigger':event.get('trigger','EXISTING_VERIFIED_TRIGGER'),'checked_at':event['checked_at']})
            continue
        entered=timestamp_ns(trade['entry_time_jst'])
        candidates=[]
        f=financials.get(trade['symbol'])
        if f and f.get('quality',{}).get('pass') is False:
            try:
                if f['symbol']!=trade['symbol']:
                    raise ValueError('financial identity mismatch')
                if not timestamp_ns(f['published_at'])<=timestamp_ns(f['checked_at'])<=timestamp_ns(now.isoformat()):
                    raise ValueError('future or inconsistent financial evidence')
                sha=f['evidence_sha256']
                if len(sha)!=64 or any(c not in '0123456789abcdef' for c in sha):
                    raise ValueError('invalid financial evidence hash')
                proof=root/'official_evidence'/f'{sha}.json'
                document=json.loads(proof.read_text())
                if digest(document)!=sha or document['source']!=f['source']:
                    raise ValueError('financial evidence provenance mismatch')
                if timestamp_ns(document['retrieved_at'])>timestamp_ns(now.isoformat()):
                    raise ValueError('financial source acquired in future')
                from strategy_rules import financial_quality
                quality=financial_quality(*(f[k] for k in ('revenue','prior_revenue','operating_income','prior_operating_income')))
                if quality['pass']:
                    raise ValueError('financial deterioration flag disagrees with numbers')
                candidates.append({'verified':True,'source':f['source'],'evidence_uri':str(proof),
                    'published_at':f['published_at'],'checked_at':now.isoformat(),
                    'trigger':'QUARTERLY_FINANCIALS',
                    'rationale':'Approved quarterly revenue/operating-income condition no longer passes'})
            except (ValueError,KeyError,TypeError,OSError) as exc:
                audit.append({'trade_id':trade['trade_id'],'status':'UNVERIFIED_FINANCIAL_EXIT','reason':str(exc)})
        for by_symbol in reviews.values():
            review=by_symbol.get(trade['symbol'],{})
            if review and review.get('symbol')!=trade['symbol']:
                audit.append({'trade_id':trade['trade_id'],'status':'UNVERIFIED_REVIEW_EXIT','reason':'review identity mismatch'})
                continue
            for name, reason in (
                    ('guidance_not_lowered','Official review confirms revenue guidance lowered'),
                    ('no_material_business_impairment','Official review confirms material business impairment')):
                record=review.get(name)
                if not record or record.get('value') is not False:
                    continue
                try:
                    # Reviews already known before entry must never override a newer event.
                    if timestamp_ns(record['checked_at'])<=entered:
                        continue
                    if review.get('rules_version')!=VERSION:
                        raise ValueError('review strategy version mismatch')
                    verify_review_documents(review,root,names=(name,))
                    from strategy_rules import checked
                    checked(record,now,required=False)
                    candidates.append({'verified':True,'source':record['source'],
                        'evidence_uri':str(root/'official_documents'/f"{record['evidence_sha256']}.json"),
                        'published_at':record['published_at'],'checked_at':record['checked_at'],
                        'trigger':name,'rationale':reason})
                except (ValueError,KeyError,TypeError,OSError) as exc:
                    audit.append({'trade_id':trade['trade_id'],'status':'UNVERIFIED_REVIEW_EXIT','reason':str(exc)})
        candidates=[e for e in candidates if entered<timestamp_ns(e['checked_at'])<=timestamp_ns(now.isoformat())]
        if candidates:
            event=min(candidates,key=lambda e:timestamp_ns(e['checked_at']))
            cursor=trade.get('tracked_through_jst') or trade['entry_time_jst']
            event['requires_historical_reconciliation']=timestamp_ns(event['checked_at'])<timestamp_ns(cursor)
            event['recorded_at']=now.isoformat()
            events[trade['trade_id']]=event
            audit.append({'trade_id':trade['trade_id'],'status':'VERIFIED_EXIT_TRIGGER',
                          'trigger':event['trigger'],'checked_at':event['checked_at']})
    write_json(event_path,events)
    write_json(root/'scenario_exit_audit.json',{'generated_at':now.isoformat(),'events':audit})
    return audit


def refresh_scenarios(now, root=Path('input'), out=Path('output')):
    path=root/'trades.csv'
    if not path.exists():
        return
    rows=[t for t in csv.DictReader(path.read_text(encoding='utf-8-sig').splitlines()) if t['status']=='OPEN']
    if not rows:
        return
    financials={};audit=[]
    try:
        mapping=load_ticker_map(public_json)
    except Exception:
        mapping=None
    for row in rows:
        try:
            if mapping is None:
                raise ValueError('SEC mapping unavailable')
            f=collect_financials(row['symbol'],now,now,root,ticker_map=mapping)
            financials[row['symbol']]=f
            audit.append({'symbol':row['symbol'],'financial_status':'PASS' if f['quality']['pass'] else 'FAILED',
                          'guidance_status':'Requires archived official review'})
        except Exception as exc:
            audit.append({'symbol':row['symbol'],'financial_status':'UNVERIFIED','reason':type(exc).__name__})
    exit_audit=update_scenarios(financials,now,root)
    write_json(out/'scenario_exit_status.json',{'generated_at':now.isoformat(),'events':exit_audit})
    write_json(out/'scenario_monitoring.json',audit)


def track_positions(now, root=Path('input'), out=Path('output'), fetch_interval=collect_interval, fetch_corporate=corporate_state, clock=None):
    """Bounded, resumable complete history replay; gaps never advance the cursor."""
    path=root/'trades.csv'
    ledger=list(csv.DictReader(path.read_text(encoding='utf-8-sig').splitlines())) if path.exists() else []
    validate_ledger(ledger,now)
    incoming_path=out/'verified_evidence.json'
    incoming=json.loads(incoming_path.read_text()) if incoming_path.exists() else {'plans':[],'quotes':[],'streams':{}}
    report={'positions':[],'rules_version':VERSION,'generated_at':now.isoformat()}
    scenario_path=root/'scenario_exits.json'
    scenarios=json.loads(scenario_path.read_text()) if scenario_path.exists() else {}
    limit=int(os.getenv('NEXUS_TRACK_CHUNKS_PER_RUN','1000'))
    if not 1<=limit<=3000:
        raise ValueError('tracking chunk budget must be 1..3000')
    key,secret=os.getenv('ALPACA_DATA_KEY',''),os.getenv('ALPACA_DATA_SECRET','')
    open_count=sum(t['status']=='OPEN' for t in ledger)
    quota=max(1,limit//max(open_count,1))
    for trade in ledger:
        if trade['status']!='OPEN':
            continue
        try:
            start=instant(trade.get('tracked_through_jst') or trade['entry_time_jst'])
            scenario=scenarios.get(trade['trade_id'])
            replay=scenario_replay_request(trade,scenario,now)
            if replay is not None:
                start=instant(trade['entry_time_jst'])
            available=now-timedelta(minutes=16)
            if available<=start:
                report['positions'].append({'trade_id':trade['trade_id'],'status':'AWAITING_DELAYED_DATA'})
                continue
            if limit<=0:
                report['positions'].append({'trade_id':trade['trade_id'],'status':'DEFERRED_BUDGET','tracked_through':start.isoformat()})
                continue
            ca=fetch_corporate(trade['symbol'],instant(trade['entry_time_jst']),available,key,secret)
            ca_path=root/'market_evidence'/f'{digest(ca)}.json'
            write_json(ca_path,ca)
            observed=clock() if clock else now
            split=prepare_corporate_history(ca,trade['symbol'],instant(trade['entry_time_jst']),available,observed,str(ca_path))
            corporate_replay=split_replay_request(trade,split)
            if corporate_replay is not None:
                start=instant(trade['entry_time_jst'])
            events=[]; chunks=[]; cursor=start; used=0
            import exchange_calendars as xcals
            cal=xcals.get_calendar('XNYS',start=str(start.date()-timedelta(days=7)),end=str(available.date()+timedelta(days=7)))
            # No unbounded catch-up or skipping. A large backlog remains visible.
            while cursor<available and limit>0 and used<quota:
                relevant=cal.schedule[cal.schedule['close']>cursor]
                next_open=relevant.iloc[0]['open'].to_pydatetime() if not relevant.empty else available+timedelta(days=1)
                if cursor<next_open-timedelta(microseconds=1):
                    jump=min(next_open-timedelta(microseconds=1),available)
                    gap={'coverage_start':cursor.isoformat(),'coverage_end':jump.isoformat(),
                         'source':'exchange_calendars XNYS','version':cal.__class__.__module__,
                         'reason':'No regular-hours trades while exchange closed'}
                    gap_path=root/'market_evidence'/f'{digest(gap)}.json'
                    write_json(gap_path,gap);chunks.append(str(gap_path));cursor=jump
                    if cursor>=available:
                        break
                end=min(cursor+timedelta(minutes=5),available)
                raw=fetch_interval(trade['symbol'],cursor,end,now,key,secret)
                proof={'symbol':trade['symbol'],'start':raw['start'],'end':raw['end'],
                       'retrieved_at':raw['retrieved_at'],'feed':'sip',
                       'sha256_raw_response':digest(raw),'raw_trade_count':len(raw['trades']),
                       'query':'https://data.alpaca.markets/v2/stocks/'+trade['symbol']+'/trades',
                       'pagination_complete':raw['complete'],'corporate_evidence':str(ca_path)}
                proof_path=root/'market_evidence'/f'{digest(proof)}.json'
                try:
                    stream=normalized_stream(raw,ca,str(proof_path))
                except ValueError as exc:
                    # A hash alone cannot explain a conflicting provider ID.
                    # Keep the exact public-data interval for diagnosis/retry,
                    # but never pass it to settlement or advance the cursor.
                    failed_path=root/'market_evidence'/f'{digest(raw)}.json'
                    write_json(failed_path,raw)
                    raise ValueError(str(exc)+'; rejected interval evidence: '+str(failed_path)) from exc
                # Store exact selected exit evidence; source data for non-exit
                # prints are attested by a hash/range rather than bloating git.
                if any(event.get('ambiguous_trade_identity') for event in stream['trades']):
                    raw_path = root/'market_evidence'/f'{digest(raw)}.json'
                    write_json(raw_path,raw)
                write_json(proof_path,proof)
                events.extend(stream['trades']);chunks.append(str(proof_path));cursor=end;limit-=1;used+=1
                trial={**stream,'coverage_start':start.isoformat(),'trades':events}
                if split is not None:
                    trial['split_history']=split
                if corporate_replay is not None:
                    trial['corporate_replay']=corporate_replay
                if replay is not None:
                    trial['scenario_replay']=replay
                if trade['trade_id'] in scenarios:
                    trial['scenario_exit']=scenarios[trade['trade_id']]
                observed=clock() if clock else now
                closed,audit=settle([trade],{trade['trade_id']:trial},observed)
                blocked=[a for a in audit if a['status']=='BLOCKED']
                if blocked:
                    raise ValueError(blocked[0].get('reason',blocked[0]['status']))
                if closed[0]['status']=='CLOSED':
                    break
            if cursor>start:
                incoming['streams'][trade['trade_id']]={'coverage_start':start.isoformat(),'coverage_end':cursor.isoformat(),
                    'complete':True,'corporate_actions_clear':ca['clear'] is True,'source':'Alpaca historical SIP',
                    'evidence_uri':','.join(chunks),'trades':events}
                if split is not None:
                    incoming['streams'][trade['trade_id']]['split_history']=split
                if corporate_replay is not None:
                    incoming['streams'][trade['trade_id']]['corporate_replay']=corporate_replay
                if replay is not None:
                    incoming['streams'][trade['trade_id']]['scenario_replay']=replay
                if trade['trade_id'] in scenarios:
                    incoming['streams'][trade['trade_id']]['scenario_exit']=scenarios[trade['trade_id']]
            report['positions'].append({'trade_id':trade['trade_id'],'status':'HISTORY_READY',
                                        'tracked_through':cursor.isoformat(),'backlog_seconds':max(0,(available-cursor).total_seconds()),
                                        'scenario_replay':replay is not None,
                                        'corporate_replay':corporate_replay is not None,
                                        'split_adjusted':bool(split and split['events']),
                                        'ordinary_dividends_observed':len(split.get('cash_dividends',[])) if split else 0})
        except Exception as exc:
            # Raw HTTP error bodies/headers are deliberately excluded from logs.
            report['positions'].append({'trade_id':trade['trade_id'],'status':'BLOCKED',
                                        'reason':str(exc) if isinstance(exc,ValueError) else type(exc).__name__})
    write_json(incoming_path,incoming)
    write_json(out/'tracking_status.json',report)
    return report


def phone_summary(out=Path('output')):
    report = json.loads((out/'trade_report.json').read_text())
    daily = json.loads((out/'daily_status.json').read_text()) if (out/'daily_status.json').exists() else {}
    total = report['statistics']['total']
    lines = ['# NEXUS 仮想30トレード', '',
             f"登録 **{total['registered']}/30**・保有 {total['open']}・決済 {total['closed']}", '',
             '**仮想検証のみ。公式根拠・価格の確認がそろった計画だけを登録します。**', '',
             '通常取引中の米国時間9:45〜15:45に1時間ごと判定。事前計画とSIP・IEXの履歴を照合し、取得できない場合は当日の通常取引価格を確認します。価格の遅延は最大20分です。', '',
             'Alpaca SIP認証付き取得は2026-10-27にAAPLで成功。取消・訂正前の取引は除外します。', '',
             f"今回の状態: `{daily.get('status', 'RESEARCH_PREPARED')}`", '',
             '承認済み: 売上前年同期比プラス＋営業利益黒字/改善、決算前3営業日回避、20営業日安値ストップ、60営業日高値目標。公式見通し・下落理由が不明なら保留。', '',
             '勝率: '+('未集計' if total['win_rate_pct'] is None else f"{total['win_rate_pct']:.1f}%"),
             '期待値R: '+('未集計' if total['expectancy_r'] is None else f"{total['expectancy_r']:.3f}"), '',
             '## 今回取得した仮想基準価格の候補', '',
             '|銘柄|取得状態|価格|取引時刻|', '|---|---|---:|---|']
    for item in daily.get('prices', []):
        lines.append(f"|{item['symbol']}|{item['status']}|{item.get('price','—')}|{item.get('market_time','—')}|")
    if daily.get('price_diagnostics_deferred'):
        lines += ['', f"診断予算により未取得 {daily['price_diagnostics_deferred']}銘柄。見送り・不合格とは扱いません。"]
    ir_file=out/'issuer_ir_status.json'
    if ir_file.exists():
        ir=json.loads(ir_file.read_text());items=ir.get('results',[])
        lines += ['', '## 公式IR資料の収集', '',
                  '資料の取得だけでは判定合格にしません。現在の専用取得先はIREN・APLD・NBISのみです。', '',
                  f"保存資料 {sum(len(r.get('documents',[])) for r in items)}件・IR取得先未対応 {sum(r.get('status')=='IR_SOURCE_NOT_CONFIGURED' for r in items)}銘柄"]
    plan_file=out/'plan_status.json'
    if plan_file.exists():
        plan_report=json.loads(plan_file.read_text())
        lines += ['',f"準備済みの正式計画: {len(plan_report['plans'])}件",'', '|銘柄|計画を作れなかった理由|','|---|---|']
        for item in plan_report['audit']:
            lines.append(f"|{item.get('symbol','全体')}|{item.get('reason',item['status'])}|")
    if daily.get('plan_audit'):
        lines += ['', '## 正式計画の確認待ち', '', '|銘柄|理由|','|---|---|']
        for item in daily['plan_audit']:
            lines.append(f"|{item.get('symbol','全体')}|{item.get('reason',item['status'])}|")
    tracking_file=out/'tracking_status.json'
    if tracking_file.exists():
        tracking=json.loads(tracking_file.read_text())['positions']
        if any(item.get('split_adjusted') for item in tracking):
            lines += ['', '確認済み分割・併合は登録時の株式単位へ換算して比較します。実際の取引価格は別に保存します。']
        lines += ['', '## 保有追跡', '', '|取引|状態|未追跡秒数・理由|','|---|---|---|']
        for item in tracking:
            lines.append(f"|{item['trade_id']}|{item['status']}|{item.get('reason',('履歴を再検証中 / ' if item.get('scenario_replay') else '')+str(item.get('backlog_seconds','—')))}|")
    scenario_file=out/'scenario_exit_status.json'
    if scenario_file.exists():
        lines += ['', '## 業績・事業シナリオの撤退確認', '', '|取引|確認状態|内容|','|---|---|---|']
        for item in json.loads(scenario_file.read_text())['events']:
            lines.append(f"|{item['trade_id']}|{item['status']}|{item.get('reason',item.get('trigger','—'))}|")
    monitoring_file=out/'scenario_monitoring.json'
    if monitoring_file.exists():
        lines += ['', '## 保有銘柄の公式資料確認', '', '|銘柄|四半期数値|見通し・未取得理由|','|---|---|---|']
        for item in json.loads(monitoring_file.read_text()):
            lines.append(f"|{item['symbol']}|{item['financial_status']}|{item.get('reason',item.get('guidance_status','未確認'))}|")
    ai_file=out/'gemini_review_status.json'
    if ai_file.exists():
        ai=json.loads(ai_file.read_text())
        lines += ['', '## Gemini文章判定（検証専用・登録へ未接続）', '',
                  f"状態: {ai['status']} / 検証回答 {len([r for r in ai['results'] if r['status']=='SHADOW_RESPONSE_VALIDATED'])}件 / 未確認・保留 {ai['deferred_or_unreviewed']}件",
                  'AI回答だけでは合格にしません。公式レビュー・仮想台帳への自動反映は無効です。']
    lines += ['', '価格候補の取得成功はエントリー合格ではありません。未確認の仮想約定は作りません。', '',
              '実売買・X投稿・外部通知の機能はありません。']
    dividends=report.get('declared_dividends',{}).get('positions',[])
    if dividends:
        lines += ['', '## 通常配当の別記録（入金未確認）', '',
                  '宣言された税引前金額を登録時の1単位あたりで記録します。実際の受取額ではなく、勝率・期待値Rへは加えません。', '',
                  '|銘柄|確認済USD小計/登録時単位|通貨未確認件数|入金確認|','|---|---:|---:|---|']
        for item in dividends:
            lines.append(f"|{item['symbol']}|{item['verified_usd_subtotal_per_entry_unit'] or '—'}|{item['currency_unverified_records']}|未確認|")
    (out/'summary.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')


def recover_missing_research(now, *, clock=None):
    """Reuse the normal scan on the current NY session when prepare was missed."""
    from entry_schedule import next_slot, session_date
    from review_workflow import current_research_path, connected_run
    if session_date(next_slot(now)) != session_date(now) or current_research_path(now).is_file():
        return
    clock = clock or (lambda: datetime.now(JST))
    for step in ('scanner.py', 'review.py'):
        subprocess.run([sys.executable, step], check=True, timeout=1800)
    observed = clock()
    if session_date(next_slot(observed)) != session_date(now):
        return
    research = freeze_research(observed, collect_official=True)
    path = Path('input/research') / (session_date(datetime.fromisoformat(research['decision_time_jst'])) + '.json')
    connected_run(path, clock(), collect=True, promote=True, allow_automated=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('prepare','finalize','reconcile','track','cycle'))
    args = parser.parse_args()
    now = datetime.now(JST)
    Path('output').mkdir(exist_ok=True)
    Path('input/research').mkdir(parents=True, exist_ok=True)
    Path('input/market_evidence').mkdir(parents=True, exist_ok=True)
    (Path('output')/'verified_evidence.json').unlink(missing_ok=True)
    if args.phase == 'prepare':
        research=freeze_research(now,collect_official=True)
        from review_workflow import connected_run
        from entry_schedule import session_date
        connected_run(Path('input/research')/(session_date(datetime.fromisoformat(research['decision_time_jst']))+'.json'),
                      datetime.now(JST), collect=True, promote=True, allow_automated=True, preparing=True)
        from gemini_review import shadow_reviews
        shadow_reviews(research,datetime.now(JST),Path('input'),Path('output'),
                       enabled=os.getenv('NEXUS_GEMINI_SHADOW_ENABLED')=='true')
        from rolling_runner import prepare_next
        prepare_next(datetime.now(JST),clock=lambda:datetime.now(JST))
    elif args.phase=='cycle':
        from review_workflow import connected_run, current_research_path
        try:
            recover_missing_research(now)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            print(json.dumps({'status':'RESEARCH_PREPARATION_RETRY_REQUIRED','reason':str(exc)}))
        observed = datetime.now(JST)
        current = current_research_path(observed)
        if current.exists():
            try:
                connected_run(current,observed,collect=False,promote=True,allow_automated=False)
            except (ValueError, OSError) as exc:
                print(json.dumps({'status':'AUTOMATED_REVIEW_RETRY_REQUIRED','reason':type(exc).__name__}))
        from rolling_runner import cycle
        result=cycle(datetime.now(JST),clock=lambda:datetime.now(JST))
        from issuer_ir import recheck_issuer_sources
        next_plan=result['next_preparation']
        if next_plan.get('plans'):
            at=datetime.fromisoformat(next_plan['decision_time_jst'])
            reports=[]
            for plan in next_plan['plans']:
                observed=datetime.now(JST)
                if at-observed<timedelta(minutes=3):
                    break
                reports.append(recheck_issuer_sources(plan['symbol'],at,observed,Path('input'),
                                                     cik=plan['financials']['cik']))
            write_json(Path('output/issuer_ir_status.json'),{'mode':'IR_RESEARCH_ONLY',
                       'may_register':False,'results':reports})
    elif args.phase == 'finalize':
        if os.getenv('NEXUS_EVENT_SCHEDULE')=='35 14 * * 1-5':
            scheduled_finalize(now)
        else:
            prepare_plans(now)
    elif args.phase == 'reconcile':
        reconcile(now)
    else:
        (Path('output')/'verified_evidence.json').unlink(missing_ok=True)
    refresh_scenarios(datetime.now(JST))
    tracking=track_positions(datetime.now(JST),clock=lambda:datetime.now(JST))
    print(json.dumps({'tracking':tracking},ensure_ascii=False))
    run(datetime.now(JST))
    status_path=Path('output/daily_status.json')
    if status_path.exists():
        status=json.loads(status_path.read_text())
        trade_report=json.loads(Path('output/trade_report.json').read_text())
        status['registered']=sum(a['status']=='REGISTERED' for a in trade_report['entry_audit'])
        write_json(status_path,status)
    phone_summary()


if __name__ == '__main__':
    main()
