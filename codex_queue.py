"""Durable work list for the delegated reviewer. Contains no transferable votes."""
import re
from pathlib import Path

from entry_schedule import session_date, next_slot
from paper_engine import digest
from review_workflow import read, write_verified
from review_intake import NAMES


def publish(research, report, day, now, root=Path('input')):
    folder = Path(root)/'review_reports'/day
    path = folder/'codex_queue.json'
    if (report.get('session_status') == 'CLOSED' or session_date(next_slot(now)) != day):
        if path.exists():
            write_verified(path, {'day':day,'status':'CLOSED','items':[],'may_register':False})
        return
    snapshot = research['snapshot_sha256']
    if snapshot != report['research_sha256']:
        raise ValueError('review queue snapshot mismatch')
    def optional(p):
        try:
            obj = read(p)
            return obj if obj.get('research_sha256') == snapshot else {}
        except (ValueError,OSError,AttributeError):
            return {}
    tasks = optional(Path(root)/'review_tasks'/(day+'.json'))
    if tasks.get('reference_only'):
        return
    collected = {i['symbol']:i for i in tasks.get('results',[]) if isinstance(i,dict) and 'symbol' in i}
    matches = optional(folder/'citation_checks.json')
    # Never attach a previous collection's citations after the current queue changed.
    leads = matches.get('results',{}) if tasks and matches.get('queue_sha256') == digest(tasks) else {}
    old = optional(path)
    first_seen = {i['symbol']:i['queued_at'] for i in old.get('items',[])
                  if isinstance(i,dict) and 'symbol' in i and 'queued_at' in i}
    prior = {i['symbol']:i.get('reason') for i in (report.get('automated_review') or {}).get('results',[])
             if isinstance(i,dict) and 'symbol' in i}
    rows = []
    for symbol in report['unreviewed_unheld']:
        if not re.fullmatch(r'[A-Z][A-Z0-9.]{0,14}',symbol):
            continue
        task = collected.get(symbol,{})
        lead = leads.get(symbol,{})
        refs = [i for i in task.get('documents',[]) if i.get('evidence_sha256')]
        item = dict(symbol=symbol, queued_at=first_seen.get(symbol,now.isoformat()),
                    financial_evidence_sha256=research['financials'][symbol].get('evidence_sha256'),
                    source_assessment=f'input/source_assessments/{day}/{symbol}.json',
                    submission_sha256=task.get('sec',{}).get('submissions_sha256'),
                    documents=list(dict.fromkeys(i['evidence_sha256'] for i in refs)),
                    evidence_status=lead.get('status','REVIEW_CURRENT_SOURCES'),
                    provider_reason=prior.get(symbol))
        if lead.get('status')=='CURRENT_CITATIONS_VERIFIED':
            item['public_citations'] = lead['citations']
        rows.append(item)
    rows.sort(key=lambda i:(i['symbol'] not in leads,i['queued_at']))
    write_verified(path,dict(day=day,research_sha256=snapshot,required_assertions=list(NAMES),
                             status='CODEX_REVIEW_REQUIRED' if rows else 'NO_UNREVIEWED_UNHELD',
                             items=rows,may_register=False))
    report['codex_pending_count']=len(rows)
    report['codex_queue_path']=str(path)
