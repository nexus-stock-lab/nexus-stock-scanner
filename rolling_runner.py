"""Prospective hourly paper entry; no broker orders or retrospective plans."""
import json
from pathlib import Path
from entry_schedule import NY,SIP_DELAY,registration_expires,next_slot,session_date,session_slots,plan_path,receipt_path
from daily_runner import prepare_plans,reconcile,write_json
from paper_engine import run,digest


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
        complete=not retry_disclosures and not stale_reference and (report.get('status') in (
                  'NO_VERIFIED_PLANS', 'REGISTRATION_WINDOW_EXPIRED') or
                  (report.get('status')=='VERIFIED_INPUT_READY' and
                   all(p.get('status') in ('REFERENCE_OBSERVED','NO_ELIGIBLE_SIP_TRADE','ENTRY_DECLINE_BLOCKED')
                       for p in report.get('prices',[]))))
        if complete:
            receipt={'decision_time_jst':at.isoformat(),'plan_sha256':digest(frozen),
                     'observed_at':now.isoformat(),'report':report}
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
