"""Reuse public citations as leads for a fresh review, never transfer a verdict."""
from datetime import datetime
from pathlib import Path
import re

from entry_schedule import NY, session_date, session_slots
from historical_probe import timestamp_ns
from paper_engine import digest
from review_intake import load_confirmed_review, NAMES
from review_workflow import read, write_verified


def evidence(root, sha):
    if not re.fullmatch('[0-9a-f]{64}', sha):
        raise ValueError('invalid SEC digest')
    record = read(root/'official_evidence'/(sha+'.json'))
    if digest(record) != sha:
        raise ValueError('invalid SEC receipt')
    return record


def compare(previous, current, old_task, task, packet, root, now):
    # Only acquisition-specific fields can vary. Compare the full filing list
    # separately because SEC submissions hashes include the retrieval time.
    volatile = {'checked_at', 'evidence_sha256', 'submissions_sha256', 'official_documents'}
    def facts(f):
        return {k:v for k,v in f.items() if k not in volatile}
    if facts(previous) != facts(current):
        return {'status':'FINANCIAL_CHANGE'}
    if task['errors'] or old_task['errors']:
        return {'status':'COLLECTION_INCOMPLETE'}
    def filings(item):
        sec = item['sec']
        receipt = evidence(root, sec['submissions_sha256'])
        url = f"https://data.sec.gov/submissions/CIK{int(current['cik']):010d}.json"
        if (receipt['source'] != url or sec['source'] != url or
                sec['symbol'] != current['symbol'] or int(sec['cik']) != int(current['cik']) or
                timestamp_ns(receipt['retrieved_at']) > timestamp_ns(now.isoformat())):
            raise ValueError('SEC identity/time mismatch')
        return receipt['payload']['accepted_filings'], timestamp_ns(receipt['retrieved_at'])
    before, _ = filings(old_task)
    after, observed = filings(task)
    stamp = timestamp_ns(packet['reviewed_at'])
    if not after or observed <= stamp:
        return {'status':'FRESH_DISCLOSURES_REQUIRED'}
    # SEC's rolling submissions list may drop the oldest filing. Require
    # overlap and exact equality throughout the currently visible range.
    oldest = min(timestamp_ns(x['accepted_at']) for x in after.values())
    visible = {k:v for k,v in before.items() if timestamp_ns(v['accepted_at']) >= oldest}
    if visible != after or any(timestamp_ns(x['accepted_at']) > stamp for x in after.values()):
        return {'status':'DISCLOSURE_CHANGE'}
    def sources(item):
        result = {}
        for ref in item['documents']:
            if not ref.get('evidence_sha256'):
                if ref.get('status') == 'DEFERRED_SOURCE_BUDGET':
                    continue
                raise ValueError('missing document')
            sha = ref['evidence_sha256']
            if not re.fullmatch('[0-9a-f]{64}',sha):
                raise ValueError('invalid document hash')
            doc = read(root/'official_documents'/(sha+'.json'))
            if (digest(doc) != sha or doc['source'] != ref['source'] or
                    doc['published_at'] != ref['published_at'] or
                    timestamp_ns(doc['retrieved_at']) > timestamp_ns(now.isoformat())):
                raise ValueError('source receipt mismatch')
            result[(doc['source'],doc['published_at'],digest(doc['text']))] = doc['text']
        return result
    docs = sources(task)
    if docs.keys() != sources(old_task).keys() or any(timestamp_ns(k[1]) > stamp for k in docs):
        return {'status':'SOURCE_CHANGE'}
    leads = {}
    for name in NAMES:
        a = packet['assertions'][name]
        if a['value'] is not True or not any(k[:2] == (a['source'],a['published_at'])
                                            and a['excerpt'] in text for k,text in docs.items()):
            return {'status':'CITATION_CHANGE'}
        leads[name] = {'source':a['source'],'published_at':a['published_at'],'excerpt':a['excerpt']}
    return {'status':'CURRENT_CITATIONS_VERIFIED','citations':leads,
            'previous_packet_sha256':digest(packet),'submissions_sha256':task['sec']['submissions_sha256']}


def refresh(research, queue, now, root=Path('input')):
    root = Path(root)
    day = session_date(datetime.fromisoformat(research['decision_time_jst']))
    if (research.get('snapshot_sha256') != digest({k:v for k,v in research.items() if k!='snapshot_sha256'})):
        raise ValueError('research proof invalid')
    if not queue or queue.get('reference_only') or queue.get('research_sha256') != research['snapshot_sha256']:
        return {}
    prior = sorted(p for p in (root/'research').glob('????-??-??.json') if p.stem < day)
    if not prior:
        return {}
    pending = {t['symbol']:t for t in queue['results']
               if re.fullmatch(r'[A-Z][A-Z0-9.]{0,14}',t['symbol'])}
    rows = {}
    for path in reversed(prior):
        # The last packet for a given issuer may predate yesterday's universe.
        # Never skip a changed or invalid newer approval to find a cleaner one.
        inbox = root/'review_inbox'/path.stem
        symbols = [s for s in pending if (inbox/(s+'.json')).is_file()]
        if not symbols:
            continue
        try:
            old = read(path)
            if old['snapshot_sha256'] != digest({k:v for k,v in old.items() if k!='snapshot_sha256'}):
                raise ValueError('invalid historical snapshot')
            old_queue = read(root/'review_tasks'/path.name)
            if old_queue['research_sha256'] != old['snapshot_sha256']:
                raise ValueError('invalid historical queue')
            old_tasks = {i['symbol']:i for i in old_queue['results']}
            at = datetime.fromisoformat(old['decision_time_jst'])
            if session_date(at) != path.stem:
                raise ValueError('wrong prior date')
            expiry = session_slots(at.astimezone(NY).date())[-1]
        except (KeyError,TypeError,ValueError,OSError,AttributeError,IndexError):
            for symbol in symbols:
                pending.pop(symbol)
                rows[symbol] = {'status':'RECHECK_REQUIRED','prior_session':path.stem}
            continue
        for symbol in symbols:
            task = pending.pop(symbol)
            try:
                packet = read(inbox/(symbol+'.json'))
                if not packet.get('approval_scope'):
                    continue
                f = old['financials'][symbol]
                load_confirmed_review(symbol,f,expiry,expiry,root,session_scope=True)
                rows[symbol] = compare(f,research['financials'][symbol],old_tasks[symbol],task,packet,root,now)
            except (KeyError,TypeError,ValueError,OSError,AttributeError,IndexError):
                rows[symbol] = {'status':'RECHECK_REQUIRED'}
            rows[symbol]['prior_session'] = path.stem
        if not pending:
            break
    write_verified(root/'review_reports'/day/'citation_checks.json',
                   {'research_sha256':research['snapshot_sha256'],'checked_at':now.isoformat(),
                    'queue_sha256':digest(queue),'results':rows,'may_register':False})
    return rows


def pending_stage(now, root=Path('input')):
    """Inspect a fresh checkout before market open. Never repair past slots."""
    from entry_schedule import next_slot, plan_path
    at = next_slot(now)
    day = session_date(at)
    if at != session_slots(at.astimezone(NY).date())[0]:
        return None
    path = root/'research'/(day+'.json')
    if not path.exists():
        return 'PREPARE'
    research = read(path)
    if research.get('snapshot_sha256') != digest({k:v for k,v in research.items() if k!='snapshot_sha256'}):
        raise ValueError('invalid research')
    report_path = root/'review_reports'/(day+'.json')
    report = read(report_path) if report_path.exists() else {}
    if report.get('research_sha256') != research['snapshot_sha256']:
        return 'INTAKE'
    plan = read(plan_path(root,at)) if plan_path(root,at).exists() else {}
    if (plan.get('sha256') != digest({k:v for k,v in plan.items() if k!='sha256'})
            or plan.get('decision_time_jst') != at.isoformat()):
        return 'PLAN'
    connected = {i['symbol']:i['official_review']['review_packet_sha256'] for i in plan['plans']}
    audit = {i['symbol']:i for i in plan.get('audit',[]) if 'symbol' in i}
    results = {i['symbol']:i for i in report['results']}
    for row in research['rows']:
        s = row['symbol']
        if row.get('secondary_status') != '二次調査候補' or not re.fullmatch('[A-Z][A-Z0-9.]{0,14}',s):
            continue
        item = results.get(s,{})
        inbox = root/'review_inbox'/day/(s+'.json')
        source = root/'source_assessments'/day/(s+'.json')
        if item.get('status') == 'PASS':
            if not inbox.exists() or digest(read(inbox)) != item['packet_sha256']:
                return 'INTAKE'
            if connected.get(s) == item['packet_sha256']:
                continue
            if (s in connected or s not in audit or audit[s].get('reason') == 'official guidance, decline and earnings evidence missing'
                    or timestamp_ns(read(inbox)['reviewed_at']) > timestamp_ns(plan['prepared_at'])):
                return 'PLAN'
        elif s in connected:
            return 'PLAN'
        elif source.exists() and not inbox.exists():
            record = read(source)
            # A signed record may reach main after a more recent scan has
            # reported an unsigned placeholder. Receipt identity beats clock order.
            if (record.get('reviewed_at') and record.get('symbol') == s
                    and record.get('research_sha256') == research['snapshot_sha256']
                    and record.get('reviewer_id') != 'unassigned'
                    and timestamp_ns(record['reviewed_at']) <= timestamp_ns(now.isoformat())
                    and item.get('assessment_sha256') != digest(record)):
                return 'INTAKE'
    if report.get('unreviewed_unheld') and not (root/'review_tasks'/(day+'.json')).exists():
        return 'COLLECT'
    auto = report.get('automated_review') or {}
    if report.get('unreviewed_unheld') and (not auto or auto.get('status') == 'PROVIDER_INTERRUPTED'):
        return 'REVIEW'
    if any(i.get('reason') in ('DAILY_REVIEW_BUDGET_DEFERRED','GEMINI_PROVIDER_DEFERRED',
                               'GEMINI_PROVIDER_COOLDOWN','GEMINI_HTTP_429','CHECKPOINT_NEAR_DEFERRED')
           for i in auto.get('results',[])) and report.get('unreviewed_unheld'):
        from zoneinfo import ZoneInfo
        from gemini_review import DAILY_REQUEST_LIMIT
        usage = root/'gemini_usage.json'
        today = now.astimezone(ZoneInfo('America/Los_Angeles')).date().isoformat()
        if usage.exists() and len(read(usage)['days'].get(today,[])) >= DAILY_REQUEST_LIMIT:
            return None
        return 'REVIEW'
    return None


def recover(now, root=Path('input'), command=None):
    """Bounded, read-only supervision. Delegate writes to existing workflows."""
    import os, json, subprocess
    from datetime import timedelta
    from entry_schedule import next_slot
    from cycle_recovery import scan_busy
    command = command or subprocess.run
    at = next_slot(now)
    stage = pending_stage(now,root)
    if not stage:
        return 'NO_PENDING_STAGE'
    review = stage in ('COLLECT','REVIEW')
    if at - now < timedelta(minutes=50 if review else 8):
        return 'PROTECT_CHECKPOINT'
    if scan_busy(command=command):
        return 'SCAN_ACTIVE'
    if stage == 'PREPARE':
        from cycle_recovery import recover_preparation
        return recover_preparation(now,root,command=command)
    repo = os.environ['GITHUB_REPOSITORY']
    workflow = 'source-review.yml' if review else 'scan.yml'
    for name in dict.fromkeys(['source-review.yml',workflow]):
        response = command(['gh','api',f'repos/{repo}/actions/workflows/{name}/runs?branch=main&per_page=30'],
                           check=True,text=True,stdout=subprocess.PIPE)
        runs = json.loads(response.stdout)['workflow_runs']
        if name == 'source-review.yml' and any(r['status'] != 'completed' for r in runs):
            return 'REVIEW_ACTIVE'
        # A completed assessment push only collected signed packets. It never
        # attempted semantic requests, so it cannot consume the REVIEW retry.
        if stage == 'REVIEW' and name == 'source-review.yml':
            runs = [r for r in runs if r.get('event') != 'push' or r.get('conclusion') != 'success']
        if any(name == workflow and datetime.fromisoformat(r['created_at'].replace('Z','+00:00'))
               > now-timedelta(minutes=20) for r in runs):
            return 'RECENT_ATTEMPT'
    command(['git','fetch','origin','main'],check=True)
    def revision(ref):
        return command(['git','rev-parse',ref],check=True,text=True,stdout=subprocess.PIPE).stdout.strip()
    if revision('HEAD') != revision('FETCH_HEAD'):
        return 'MAIN_ADVANCED'
    args = ['gh','workflow','run',workflow,'--ref','main']
    command(args + ([] if review else ['-f','phase=cycle']),check=True)
    return stage+'_DISPATCHED'


if __name__ == '__main__':
    from entry_schedule import JST
    print(recover(datetime.now(JST)))
