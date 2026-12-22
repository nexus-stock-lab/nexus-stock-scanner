"""Prospective hourly paper entry; no broker orders or retrospective plans."""
import json
import csv
from datetime import datetime
from pathlib import Path
from entry_schedule import NY,SIP_DELAY,registration_expires,next_slot,session_date,session_slots,plan_path,receipt_path
from daily_runner import prepare_plans,reconcile,write_json
from paper_engine import run,digest,validate_ledger


def prepare_next(now,root=Path('input'),out=Path('output'),clock=None):
    at=next_slot(now)
    if session_date(at)!=session_date(now) and not (root/'research'/f'{session_date(at)}.json').is_file():
        return {'status':'WAIT_NEXT_US_SESSION','next_checkpoint_jst':at.isoformat()}
    report=prepare_plans(now,root,out,at=at,rolling=True,publish=False)
    completed=clock() if clock else now
    if completed>at:
        # Never publish a plan whose actual preparation completed after cutoff.
        raise ValueError('plan preparation completed after checkpoint; no retrospective plan')
    report['prepared_at']=completed.isoformat()
    report['sha256']=digest({k:v for k,v in report.items() if k!='sha256'})
    write_json(plan_path(root,at),report)
    write_json(out/'plan_status.json',report)
    return report


def restore_saved_registration(root, at, frozen, report, now):
    """A retry may see a previously committed fill but no receipt. Recover
    its audit from the validated paper ledger and original quote, never fill
    again or substitute a new price for the existing entry."""
    path = root/'trades.csv'
    if not path.is_file():
        return
    with path.open(encoding='utf-8-sig', newline='') as stream:
        ledger = list(csv.DictReader(stream))
    previous = [row for row in ledger if row['trade_id'].endswith('-'+at.isoformat())]
    if not previous:
        return
    audit = report.setdefault('entry_audit', [])
    recorded = {row.get('trade_id') for row in audit if row.get('status')=='REGISTERED'}
    missing = [row for row in previous if row['trade_id'] not in recorded]
    if not missing:
        return
    validate_ledger(ledger, now)
    archive = json.loads((root/'evidence.json').read_text())
    quotes = {digest(q):q for q in archive['quotes']}
    planned = {p['symbol']:digest(p) for p in frozen['plans']}
    for row in missing:
        symbol = row['symbol']
        if row['plan_sha256'] != planned.get(symbol):
            raise ValueError('saved registration does not match frozen plan')
        quote = quotes[row['entry_evidence_sha256']]
        if quote['symbol'] != symbol or datetime.fromisoformat(quote['decision_time_jst']) != at:
            raise ValueError('saved registration does not match archived price')
        audit[:] = [a for a in audit if a.get('symbol')!=symbol]
        audit.append({'symbol':symbol,'status':'REGISTERED','trade_id':row['trade_id'],
                      'decision_time_jst':at.isoformat(),'rr':float(row['rr_at_entry']),
                      'recovered_existing_registration':True})
        report['prices'] = [p for p in report.get('prices',[]) if p['symbol']!=symbol]
        report['prices'].append({'symbol':symbol,'status':'REFERENCE_OBSERVED',
                                 'price':quote['price'],'source':quote['source'],
                                 'market_time':quote['market_time'],'retrieved_at':quote['retrieved_at'],
                                 'evidence_uri':quote['evidence_uri'],'provider_verified':True,
                                 'reason':'Existing registration verified against archived entry evidence'})
    report['status']='VERIFIED_INPUT_READY'


def cycle(now,root=Path('input'),out=Path('output'),clock=None,
          prepare_fn=prepare_next,reconcile_fn=reconcile,run_fn=run):
    """Process pre-existing plans in chronological order, then prepare the future.

    Missing earlier plans are skipped, never reconstructed using known prices.
    Session review approval and evidence hashes remain mandatory at every slot.
    """
    results=[];missing=[]
    for at in session_slots(now.astimezone(NY).date()):
        if now<at+SIP_DELAY:continue
        if not plan_path(root,at).exists():
            missing.append(at.isoformat());continue
        frozen=json.loads(plan_path(root,at).read_text())
        saved_receipt=receipt_path(root,at)
        if saved_receipt.exists():
            receipt=json.loads(saved_receipt.read_text())
            if (receipt.get('sha256')!=digest({k:v for k,v in receipt.items() if k!='sha256'})
                    or receipt.get('plan_sha256')!=digest(frozen)):
                raise ValueError('checkpoint receipt or reconciled plan changed')
            continue
        observed = clock() if clock else now
        if observed >= registration_expires(at):
            report = {'status':'REGISTRATION_WINDOW_EXPIRED', 'decision_time_jst':at.isoformat(),
                      'registered':0, 'prices':[]}
        else:
            report=reconcile_fn(observed,root,out,at=at,rolling=True,clock=clock)
        results.append(report)
        if report.get('status')=='VERIFIED_INPUT_READY':
            outcome=run_fn(clock() if clock else now,root=root,out=out)
            if outcome is not None:
                priced={item['symbol'] for item in report['prices'] if item['status']=='REFERENCE_OBSERVED'}
                report['entry_audit']=[row for row in outcome['entry_audit']
                                       if row.get('decision_time_jst')==at.isoformat() and row['symbol'] in priced]
                report['registered']=sum(row['status']=='REGISTERED' for row in report['entry_audit'])
        if report.get('status') != 'REGISTRATION_WINDOW_EXPIRED':
            restore_saved_registration(root,at,frozen,report,clock() if clock else now)
        registered={row['symbol'] for row in report.get('entry_audit',[]) if row['status']=='REGISTERED'}
        for check in report.get('disclosure_checks',[]):
            check['sec_clear']=check.get('status')=='NO_NEW_SEC_FILINGS_OBSERVED'
            check['registered']=check.get('symbol') in registered
            check['may_register']=check['registered']
        report['registered']=len(registered)
        report['may_register']=bool(registered)
        retry_disclosures=any(item.get('status')=='BLOCKED_DISCLOSURE_ACQUISITION'
                              for item in report.get('disclosure_checks',[]))
        stale_reference = any(row.get('reason') == 'market price exceeds approved 20-minute delay or is in the future'
                              for row in report.get('entry_audit', []))
        audited = {row['symbol'] for row in report.get('entry_audit', [])
                   if row.get('status') in ('REGISTERED','BLOCKED')}
        priced = {p['symbol'] for p in report.get('prices', [])}
        cleared = {p['symbol'] for p in report.get('disclosure_checks', [])
                   if p.get('status') == 'NO_NEW_SEC_FILINGS_OBSERVED'}
        complete_prices = (bool(priced) and cleared <= priced and
                           all(p.get('status') in ('REFERENCE_OBSERVED','NO_ELIGIBLE_SIP_TRADE','ENTRY_DECLINE_BLOCKED')
                               and (p.get('status') != 'REFERENCE_OBSERVED' or p['symbol'] in audited)
                               for p in report.get('prices',[])))
        complete=not retry_disclosures and not stale_reference and (report.get('status') in (
                  'NO_VERIFIED_PLANS', 'REGISTRATION_WINDOW_EXPIRED') or
                  (report.get('status')=='VERIFIED_INPUT_READY' and complete_prices))
        if complete:
            receipt={'decision_time_jst':at.isoformat(),'plan_sha256':digest(frozen),
                     'observed_at':observed.isoformat(),'report':report}
            receipt['sha256']=digest(receipt)
            write_json(saved_receipt,receipt)
    try:
        upcoming=prepare_fn(clock() if clock else now,root,out,clock=clock)
    except (ValueError, OSError) as exc:
        upcoming={'status':'PREPARATION_RETRY_REQUIRED','reason':str(exc)}
    result={'mode':'HOURLY_REGULAR_SESSION','paper_only':True,
            'observed_at':now.isoformat(),'reconciliations':results,
            'missing_predecision_plans':missing,'next_preparation':upcoming}
    write_json(out/'cycle_status.json',result)
    return result
