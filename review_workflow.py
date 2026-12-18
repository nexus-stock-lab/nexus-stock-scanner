"""Complete financial-pass review inventory; never infer semantic approval.

SOURCE_ASSESSMENT files are explicit reviewer attestations, not AI shadow output.
Unknown/invalid issuers are isolated. Only the existing intake can clear a pass.
This module never calls prices, plans, orders, schedules or ledger writes. Holdings are read only for routing.
"""
import argparse
import csv
import json
import re
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from historical_probe import timestamp_ns
from official_data import verify_review_documents
from paper_engine import digest
from review_intake import NAMES, DELEGATION, load_confirmed_review, unique_object
from strategy_rules import VERSION, checked, earnings_review, financial_quality


def read(path):
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_object)


def write_verified(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    if read(temporary) != value:
        raise ValueError('saved JSON readback mismatch')
    temporary.replace(path)
    if read(path) != value:
        raise ValueError('persisted JSON readback mismatch')



def current_research_path(now, root=Path('input')):
    """Select the next existing checkpoint's US session, never the JST calendar day."""
    from entry_schedule import next_slot,session_date
    return Path(root)/'research'/(session_date(next_slot(now))+'.json')



def select_review_research(now, root=Path('input')):
    """Reuse immutable research without starting a price scan or rebinding it."""
    expected = current_research_path(now, root)
    def validated(path):
        research = read(path)
        if research.get('snapshot_sha256') != digest({k:v for k,v in research.items() if k!='snapshot_sha256'}):
            raise ValueError('research snapshot proof mismatch: '+str(path))
        return research
    if expected.exists():
        validated(expected)
        return expected
    target_day = expected.stem
    candidates = []
    for path in sorted((Path(root)/'research').glob('*.json')):
        research = validated(path)
        day = datetime.fromisoformat(research['decision_time_jst']).astimezone(ZoneInfo('America/New_York')).date().isoformat()
        prepared = research.get('prepared_at')
        if day <= target_day and (not prepared or timestamp_ns(prepared) <= timestamp_ns(now.isoformat())):
            candidates.append((day, str(path), path))
    return max(candidates)[2] if candidates else expected


def require_current_disclosures(symbol, reviewed_at, root, day):
    path=Path(root)/'review_tasks'/(day+'.json')
    if not path.exists():return
    for item in read(path).get('results',[]):
        if item.get('symbol')!=symbol:continue
        for doc in item.get('documents',[]):
            if doc.get('published_at') and timestamp_ns(doc['published_at'])>timestamp_ns(reviewed_at):
                raise ValueError('New official disclosure after review: explicit re-review required')


REVIEW_FOCUS_LIMIT = 3


def prior_unresolved(root, day):
    """Carry forward work order only. Decisions remain bound to current evidence."""
    earlier = sorted(path for path in (Path(root)/'review_reports').glob('????-??-??.json')
                     if path.stem < str(day))
    if not earlier:
        return {}
    try:
        prior = read(earlier[-1])
        focused = set(prior.get('direct_review_focus', []))
        return {row['symbol']: int(row['symbol'] in focused) for row in prior.get('results', [])
                if row.get('status') == 'INSUFFICIENT_EVIDENCE'}
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def review_priority(research, carry, symbol):
    rows = research.get('rows', [])
    for index, row in enumerate(rows):
        if row['symbol'] == symbol:
            return (row.get('secondary_status') != '二次調査候補', carry.get(symbol, 2), index)
    return (True, carry.get(symbol, 2), len(rows))


def inventory(research, now, root=Path('input'), promote=False):
    """Review every financial PASS, independent of row order, R:R or AI budget.

    Past-day reports are allowed; retrospective promotion is never allowed.
    Numeric validation is unchanged and does not repair source extraction errors.
    """
    root = Path(root)
    if research.get('snapshot_sha256') != digest({k:v for k,v in research.items() if k!='snapshot_sha256'}):
        raise ValueError('research snapshot proof mismatch')
    at = datetime.fromisoformat(research['decision_time_jst'])
    day = at.astimezone(ZoneInfo('America/New_York')).date().isoformat()
    report = {'kind':'SOURCE_REVIEW_REPORT', 'research_sha256':research['snapshot_sha256'],
              'decision_time_jst':at.isoformat(), 'observed_at':now.isoformat(),
              'rules_version':VERSION, 'results':[], 'saved_count':0,
              'local_readback_count':0, 'remote_verified_count':0,
              'remote_verification':'NOT_PERFORMED_BY_THIS_LOCAL_PROCESS'}
    from entry_schedule import session_slots
    slots = session_slots(at.astimezone(ZoneInfo('America/New_York')).date())
    closed = bool(slots and now >= slots[-1])
    if closed:
        promote = False
        report.update(session_status='CLOSED', may_register=False)
    reviewed_holds = set()
    for symbol, financials in sorted(research.get('financials', {}).items()):
        if financials.get('quality', {}).get('pass') is not True:
            continue
        result = {'symbol':symbol, 'status':'INSUFFICIENT_EVIDENCE',
                  'financial_evidence_sha256':financials.get('evidence_sha256'),
                  'reasons':[], 'assertions':{},
                  'official_documents':financials.get('official_documents', []),
                  'issuer_ir':research.get('issuer_ir', {}).get(symbol, {})}
        report['results'].append(result)
        try:
            if not re.fullmatch(r'[A-Z][A-Z0-9.]{0,14}', symbol) or financials.get('symbol') != symbol:
                raise ValueError('financial issuer identity mismatch')
            quality = financial_quality(*(financials[k] for k in
                       ('revenue','prior_revenue','operating_income','prior_operating_income')))
            if not quality['pass']:
                raise ValueError('recorded financial PASS disagrees with existing numeric rule')
            # An inbox packet is already an explicit attestation; revalidate it.
            packet_path = root/'review_inbox'/day/(symbol+'.json')
            if packet_path.exists():
                packet = read(packet_path)
                require_current_disclosures(symbol,packet['reviewed_at'],root,day)
                reviewed = datetime.fromisoformat(packet['reviewed_at'])
                if reviewed > now:
                    raise ValueError('review is future')
                validation_at=at
                scoped=bool(packet.get('approval_scope'))
                if closed:
                    # Audit the already saved receipt at its original expiry.
                    # Never use this path for a new assessment or for planning.
                    validation_at = slots[-1] if scoped else at
                    result.update(historical_only=True, may_register=False,
                                  approval_expired_at=validation_at.isoformat())
                elif scoped:
                    from entry_schedule import next_slot, session_date
                    validation_at=next_slot(now)
                    if session_date(validation_at)!=day:raise ValueError('no future checkpoint in this session')
                review = load_confirmed_review(symbol,financials,validation_at,
                                               validation_at if closed else now,root,session_scope=scoped)
                earnings_review(review['next_earnings'],validation_at)
                result.update(status='PASS', packet_sha256=digest(packet),
                              assertions=packet['assertions'], reasons=['Existing intake and earnings policy verified'])
                continue
            path = root/'source_assessments'/day/(symbol+'.json')
            batch_path = root/'source_assessments'/(day+'.json')
            if path.exists():
                assessment = read(path)
            elif batch_path.exists():
                assessment = read(batch_path).get(symbol)
            else:
                assessment = None
            if assessment is None:
                result['reasons'] = ['No explicit source assessment: '+', '.join(NAMES)]
                continue
            result['assessment_sha256'] = digest(assessment)
            if assessment.get('reviewer_id') == 'unassigned':
                if (assessment.get('kind') != 'SOURCE_ASSESSMENT' or assessment.get('symbol') != symbol or
                    assessment.get('research_sha256') != research['snapshot_sha256'] or
                    assessment.get('financial_evidence_sha256') != financials['evidence_sha256'] or
                    assessment.get('reviewed_at') is not None or
                    set(assessment.get('assertions',{})) != set(NAMES) or
                    any(x.get('value') is not None for x in assessment['assertions'].values())):
                    raise ValueError('unsigned assessment cannot contain a decision')
                result['assertions'] = assessment['assertions']
                result['reasons'] = [name+': '+str(item.get('rationale','審査未完了'))
                                     for name,item in assessment['assertions'].items()]
                continue
            if (assessment.get('kind') != 'SOURCE_ASSESSMENT' or
                assessment.get('symbol') != symbol or assessment.get('rules_version') != VERSION or
                assessment.get('research_sha256') != research['snapshot_sha256'] or
                assessment.get('financial_evidence_sha256') != financials['evidence_sha256'] or
                (assessment.get('reviewer_id'),assessment.get('delegation_id')) not in (
                    ('codex-delegated',DELEGATION),
                    ('gemini-delegated','owner_20261120_official_paper_automation'))):
                raise ValueError('assessment identity, research binding or reviewer invalid')
            if assessment.get('reviewer_id')=='gemini-delegated':
                from automated_review import verify_proof
                from entry_schedule import next_slot
                verify_proof(assessment,financials,next_slot(now),now,root)
            stamp = assessment['reviewed_at']
            require_current_disclosures(symbol,stamp,root,day)
            if timestamp_ns(stamp) > timestamp_ns(now.isoformat()):
                raise ValueError('assessment time is future')
            assertions = assessment['assertions']
            if set(assertions) != set(NAMES):
                raise ValueError('assessment requires all four assertion states')
            result['assertions'] = assertions
            rejected, unknown = [], []
            for name in NAMES:
                item = assertions[name]
                if not isinstance(item, dict) or not isinstance(item.get('rationale'), str) or not item['rationale'].strip():
                    raise ValueError('assertion requires an explicit reason: '+name)
                value = item.get('value')
                if value is None:
                    unknown.append(name+': '+item['rationale'])
                    continue
                if type(value) is not bool or item.get('checked_at') != stamp:
                    raise ValueError('invalid assertion state or check time: '+name)
                checked(item, now, required=False)
                verify_review_documents({'symbol':symbol, name:item}, root,
                                        names=(name,), financials=financials)
                if value is False:
                    rejected.append(name+': '+item['rationale'])
            if rejected:
                result.update(status='FAIL', reasons=rejected+unknown)
                continue
            if unknown:
                reviewed_holds.add(symbol)
                result['reasons'] = unknown
                continue
            # Reuse the exact LINC packet schema, without generating timestamps,
            # quotations, hashes, decisions or semantic answers for the reviewer.
            packet = {k:assessment[k] for k in ('symbol','rules_version','financial_evidence_sha256',
                       'reviewed_at','reviewer_id','delegation_id','assertions')}
            packet.update(kind='DELEGATED_SOURCE_REVIEW', decision_time_jst=at.isoformat())
            if assessment.get('reviewer_id')=='gemini-delegated':
                packet['automated_evidence_sha256']=assessment['automated_evidence_sha256']
            validation_at = at
            scoped = assessment.get('approval_scope') is not None
            if scoped:
                from entry_schedule import next_slot, session_date, session_review_covers
                packet.update(approval_scope=assessment['approval_scope'],
                              decision_time_jst=assessment.get('decision_time_jst'))
                validation_at = next_slot(now)
                if session_date(validation_at) != day or not session_review_covers(packet,validation_at):
                    raise ValueError('no future checkpoint in explicitly approved session')
            elif now > at:
                raise ValueError('past decision: no retrospective approval; retain research only')
            # Validate in a temporary intake before touching the real inbox.
            with tempfile.TemporaryDirectory() as folder:
                staging = Path(folder)
                for name in ('official_documents','issuer_ir_sources','automated_reviews'):
                    if (root/name).exists():
                        (staging/name).symlink_to((root/name).resolve(), target_is_directory=True)
                candidate = staging/'review_inbox'/(day if scoped else at.date().isoformat())/(symbol+'.json')
                write_verified(candidate, packet)
                validated = load_confirmed_review(symbol, financials, validation_at, now, staging,session_scope=scoped)
                earnings_review(validated['next_earnings'], validation_at)
            result.update(status='PASS', packet_sha256=digest(packet), reasons=['All four explicit assertions validated'])
            if promote:
                write_verified(packet_path, packet)
                result['saved_path'] = str(packet_path)
                report['saved_count'] += 1
                report['local_readback_count'] += 1
        except Exception as exc:
            # An issuer failure cannot prevent later issuers from being reviewed.
            result.update(status='INSUFFICIENT_EVIDENCE', reasons=[type(exc).__name__+': '+str(exc)])
    report['counts'] = {status:sum(r['status']==status for r in report['results'])
                        for status in ('PASS','FAIL','INSUFFICIENT_EVIDENCE')}
    report['financial_pass_count'] = len(report['results'])
    carry = prior_unresolved(root, day)
    pending = sorted((row['symbol'] for row in report['results']
                      if row['status'] == 'INSUFFICIENT_EVIDENCE'),
                     key=lambda symbol: review_priority(research, carry, symbol))
    # Route work separately from eligibility: neither existing holdings nor
    # explicitly reviewed holds should consume the next unreviewed batch.
    ledger = root/'trades.csv'
    held = set()
    if ledger.exists():
        with ledger.open(encoding='utf-8-sig', newline='') as stream:
            held = {row['symbol'] for row in csv.DictReader(stream) if row['status']=='OPEN'}
    unreviewed = [s for s in pending if s not in held and s not in reviewed_holds]
    report['unreviewed_unheld'] = unreviewed
    report['reviewed_unheld_holds'] = [s for s in pending if s in reviewed_holds and s not in held]
    report['held_pending'] = [s for s in pending if s in held]
    report['direct_review_focus'] = unreviewed[:REVIEW_FOCUS_LIMIT]
    report['pending_review_queue'] = pending
    if closed:
        report['historical_pass_count'] = report['counts']['PASS']
        report['active_pass_count'] = 0
        report['pending_review_queue'] = []
        report['direct_review_focus'] = []
    else:
        report['active_pass_count'] = report['counts']['PASS']
    return report


def run(research_path, now, root=Path('input'), promote=False, *, automated_review=None):
    research = read(Path(research_path))
    report = inventory(research, now, root, promote)
    day = datetime.fromisoformat(report['decision_time_jst']).astimezone(ZoneInfo('America/New_York')).date()
    path = Path(root)/'review_reports'/(str(day)+'.json')
    # Inventory is also refreshed by the planner. Preserve diagnostics from
    # the last actual review of this snapshot, independently of eligibility.
    if automated_review is None and path.exists():
        try:
            previous = read(path)
        except ValueError:
            previous = {}
        if previous.get('research_sha256') == report['research_sha256']:
            automated_review = previous.get('automated_review')
    if automated_review is not None:
        report['automated_review'] = automated_review
    from codex_queue import publish
    try:
        publish(research,report,str(day),now,root)
    except (KeyError,TypeError,ValueError,OSError,AttributeError) as exc:
        report['codex_queue_error'] = type(exc).__name__
    write_verified(path, report)
    return report


def collect_assessments(research, now, root=Path('input'), *, sec_collector=None,
                        ir_collector=None, clock=None, reference_only=False, intake_only=False):
    """Collect every financial PASS and publish an explicit four-item work queue.

    The Work reviewer supplies semantic decisions. Collection never claims to be
    that reviewer, never promotes shadow output, and never overwrites an attestation.
    Collection receipts are separate from the immutable financial snapshot.
    """
    from official_data import collect_company_documents
    from issuer_ir import collect_issuer_ir
    root = Path(root)
    if research.get('snapshot_sha256') != digest({k:v for k,v in research.items() if k!='snapshot_sha256'}):
        raise ValueError('research snapshot proof mismatch')
    at = datetime.fromisoformat(research['decision_time_jst'])
    day = at.astimezone(ZoneInfo('America/New_York')).date().isoformat()
    sec_collector = sec_collector or collect_company_documents
    ir_collector = ir_collector or collect_issuer_ir
    clock = clock or (lambda: datetime.now(now.tzinfo))
    from entry_schedule import next_slot,session_slots
    collection_at=next_slot(now) if reference_only else at
    slots=session_slots(collection_at.astimezone(ZoneInfo('America/New_York')).date())
    deadline=slots[-1] if slots else at
    latest_path=root/'review_tasks'/(day+'.json')
    read_queue_sha=None
    try:
        previous=read(latest_path) if latest_path.exists() else {}
        read_queue_sha=previous.get('research_sha256')
        prior={x['symbol']:x for x in previous.get('results',[])}
    except (ValueError,OSError,KeyError,TypeError):prior={}
    queue = {'kind':'SOURCE_REVIEW_QUEUE', 'research_sha256':research['snapshot_sha256'],
             'decision_time_jst':at.isoformat(), 'started_at':now.isoformat(),
             'may_register':False, 'reference_only':reference_only,
             'collection_deadline_jst':deadline.isoformat(), 'results':[]}
    for symbol, financials in sorted(research.get('financials', {}).items()):
        if financials.get('quality', {}).get('pass') is not True:
            continue
        if intake_only and symbol in prior and read_queue_sha==research['snapshot_sha256']:
            assessment_path=root/'source_assessments'/day/(symbol+'.json')
            try:
                pending=assessment_path.exists() and read(assessment_path).get('reviewer_id')=='unassigned'
            except (ValueError,OSError,AttributeError):
                pending=False
            if pending:
                queue['results'].append(prior[symbol])
                continue
        item = {'symbol':symbol, 'documents':[], 'errors':[]}
        queue['results'].append(item)
        current = clock()
        if current > deadline:
            item['errors'].append('PAST_DECISION_NO_RETROSPECTIVE_COLLECTION_OR_APPROVAL')
        else:
            for name, collector in (('sec',sec_collector), ('issuer_ir',ir_collector)):
                try:
                    receipt = collector(symbol,deadline,clock(),root)
                    if name == 'sec' and int(receipt['cik']) != int(financials['cik']):
                        raise ValueError('SEC issuer identity changed; fresh financial research required')
                    item[name] = receipt
                    item['documents'].extend(receipt.get('official_documents' if name=='sec' else 'documents', []))
                except Exception as exc:
                    # No raw provider response, contact header or credential in logs.
                    item['errors'].append(name+':'+type(exc).__name__)
        item['documents'] = financials.get('official_documents', []) + item['documents']
        item['assertion_names'] = list(NAMES)
        item['status'] = 'EXPLICIT_SEMANTIC_REVIEW_REQUIRED'
        content=[]
        for receipt in item['documents']:
            sha=receipt.get('evidence_sha256')
            if not sha:continue
            try:
                doc=read(root/'official_documents'/(sha+'.json'))
                content.append((doc['source'],doc.get('raw_sha256') or digest(doc.get('text',''))))
            except (ValueError,OSError,KeyError):item['errors'].append('DOCUMENT_ARCHIVE_INVALID:'+sha)
        item['source_content_sha256']=digest(sorted(set(content)))
        item['source_content_changed']=prior.get(symbol,{}).get('source_content_sha256')!=item['source_content_sha256']
        assessment=None
        try:
            candidate=root/'source_assessments'/day/(symbol+'.json')
            batchfile=root/'source_assessments'/(day+'.json')
            assessment=read(candidate) if candidate.exists() else read(batchfile).get(symbol) if batchfile.exists() else None
            if assessment is not None and not isinstance(assessment,dict):raise ValueError('invalid assessment object')
        except (ValueError,OSError,AttributeError):
            item['errors'].append('ASSESSMENT_INVALID_REPAIR_REQUIRED');assessment=None
        assertions=(assessment or {}).get('assertions',{})
        if not isinstance(assertions,dict):assertions={}
        assertions={k:v for k,v in assertions.items() if isinstance(v,dict)}
        binding=bool(assessment and assessment.get('research_sha256')==research['snapshot_sha256'] and
                     assessment.get('financial_evidence_sha256')==financials.get('evidence_sha256'))
        item['unresolved_items']=[{'name':name,'reason':assertions.get(name,{}).get('rationale','Explicit official-source review required'),
            'action':'WORK_REVIEW_CHANGED_SOURCES' if item['source_content_changed'] else 'RESOLVE_EXISTING_EVIDENCE_GAP'}
            for name in NAMES if not binding or assertions.get(name,{}).get('value') is None]
        ir=item.get('issuer_ir',{})
        item['collection_blockers']=list(ir.get('audit',[]))
        if ir.get('status'):item['collection_blockers'].append({'status':ir['status']})
        reviewed=(assessment or {}).get('reviewed_at')
        item['requires_revalidation_of_known_items']=bool(reviewed and any(
            d.get('published_at') and timestamp_ns(d['published_at'])>timestamp_ns(reviewed) for d in item['documents']))
        if not binding and assessment:item['errors'].append('ASSESSMENT_BINDING_STALE_REVIEW_REQUIRED')
        path = root/'source_assessments'/day/(symbol+'.json')
        if reference_only:
            item['assessment_status'] = 'HISTORICAL_REFERENCE_ONLY'
            continue
        if path.exists() or assessment is not None:
            item['assessment_status'] = 'EXISTING_ATTESTATION_PRESERVED'
            continue
        # A truthful incomplete SOURCE_ASSESSMENT, not a fabricated reviewer signature.
        stamp = clock().isoformat()
        pending = {'kind':'SOURCE_ASSESSMENT', 'symbol':symbol, 'rules_version':VERSION,
                   'research_sha256':research['snapshot_sha256'],
                   'financial_evidence_sha256':financials.get('evidence_sha256'),
                   'reviewed_at':None, 'generated_at':stamp, 'reviewer_id':'unassigned',
                   'assertions':{name:{'value':None, 'rationale':'公式資料の明示的な定性審査が未完了。収集だけでは承認しない。'} for name in NAMES}}
        write_verified(path,pending)
        item['assessment_status'] = 'PENDING_CREATED'
    queue['completed_at'] = clock().isoformat()
    queue['financial_pass_count'] = len(queue['results'])
    queue['financial_collection_gaps']=research.get('financial_audit',[])
    queue['human_review_required']=True
    queue['next_checkpoint_jst']=next_slot(clock()).isoformat()
    sha = digest(queue)
    write_verified(root/'source_review_runs'/day/(sha+'.json'),queue)
    # A later collection belongs in the append-only run history. Never
    # replace the documents against which a closed session was reviewed.
    if not reference_only and clock() < deadline:
        write_verified(latest_path,queue)
    return queue


def connected_run(research_path, now, root=Path('input'), out=Path('output'),
                  *, collect=False, promote=True, clock=None, reuse_research=False,
                  allow_automated=True, preparing=False, **collectors):
    """Review-only entry point; no prices, plan construction, fills or ledger writes."""
    research = read(Path(research_path))
    target_day=current_research_path(now,root).stem
    research_day=datetime.fromisoformat(research['decision_time_jst']).astimezone(ZoneInfo('America/New_York')).date().isoformat()
    reference_only=reuse_research and research_day != target_day
    if reference_only:promote=False
    import os
    automatic=None
    # An assessment push runs the existing direct intake without waiting for Gemini.
    direct_intake = (os.getenv('GITHUB_EVENT_NAME') == 'push'
                     and os.getenv('GITHUB_WORKFLOW') == 'NEXUS Official Source Review')
    queue = collect_assessments(research,now,root,clock=clock,reference_only=reference_only,intake_only=direct_intake,**collectors) if collect else None
    use_provider = (allow_automated and not reference_only and not direct_intake
                    and os.getenv('NEXUS_AUTOMATED_REVIEW_ENABLED')=='true')
    if queue and not use_provider and not reference_only and research_day == target_day:
        from review_continuity import refresh
        try:
            refresh(research,queue,clock() if clock else datetime.now(now.tzinfo),root)
        except (ValueError,KeyError,TypeError,OSError,AttributeError,IndexError) as exc:
            print('Citation refresh failed, proceeding with explicit intake:',type(exc).__name__)
    if use_provider:
        from automated_review import run as automated_run
        if queue is None:
            saved_queue=Path(root)/'review_tasks'/(research_day+'.json')
            queue=read(saved_queue) if saved_queue.exists() else None
        try:
            automatic=automated_run(research,now,root,queue=queue,clock=clock,preparing=preparing)
        except (ValueError,KeyError,TypeError,OSError,TimeoutError) as exc:
            # Always allow separately signed packets through normal validation.
            automatic={'status':'PROVIDER_INTERRUPTED','reason':type(exc).__name__,'results':[]}
        write_verified(Path(out)/'automated_review_status.json',automatic)
    completed = clock() if clock else datetime.now(now.tzinfo)
    report = run(research_path,completed,root,promote,automated_review=automatic)
    status = {'kind':'CONNECTED_SOURCE_REVIEW_STATUS', 'observed_at':completed.isoformat(),
              'research_path':str(research_path),'research_sha256':research['snapshot_sha256'],
              'research_mode':'PRIOR_RESEARCH_REFERENCE_ONLY' if reference_only else 'CURRENT_RESEARCH',
              'promotion_enabled':promote, 'target_session_date':target_day,
              'collection':queue, 'review':report,
              'semantic_review':'AUTOMATED_SOURCE_ONLY_SINGLE_PASS' if automatic else 'EXPLICIT_WORK_REVIEWER_REQUIRED_FOR_PENDING_ITEMS',
              'automated_review':automatic,
              'ledger_writes':0, 'orders':0}
    write_verified(Path(out)/'source_review_status.json',status)
    lines = ['# 公式資料審査', '',
             '財務通過: '+str(report['financial_pass_count'])+' / '+str(report['counts']),
             '承認保存（ローカル）: '+str(report['saved_count']),
             '調査: '+str(research_path)+' / '+status['research_mode'],
             '過去調査の再利用時は当日承認への転用を禁止。新しい調査への明示的な再審査が必要。' if reference_only else '',
             'GitHub再取得の証明は source_review_persistence.json を確認。', '',
             '未審査・根拠不足は承認しません。以下を Work の審査担当が確認します。', '']
    for result in report['results']:
        lines.extend(['## '+result['symbol']+' — '+result['status'],
                      *['- '+reason for reason in result['reasons']], ''])
    Path(out).mkdir(parents=True,exist_ok=True)
    (Path(out)/'source_review_summary.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    return status


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('research', type=Path, nargs='?')
    parser.add_argument('--collect', action='store_true')
    parser.add_argument('--reuse-research', action='store_true', help='Reuse latest saved research as reference only when current research is absent; never scan or promote past research')
    parser.add_argument('--out', type=Path, default=Path('output'))
    parser.add_argument('--root', type=Path, default=Path('input'))
    parser.add_argument('--promote', action='store_true', help='Save only explicitly reviewed and intake-validated PASS packets')
    args = parser.parse_args()
    now = datetime.now(ZoneInfo('Asia/Tokyo'))
    if args.research is None:
        args.research = select_review_research(now,args.root) if args.reuse_research else current_research_path(now,args.root)
    if not args.research.exists():
        args.out.mkdir(parents=True,exist_ok=True)
        write_verified(args.out/'source_review_status.json', {'status':'CURRENT_RESEARCH_MISSING', 'research_path':str(args.research), 'orders':0, 'ledger_writes':0})
        (args.out/'source_review_summary.md').write_text('# 公式資料審査\n\n当日分の財務調査が未保存です。過去日の承認は作りません。\n',encoding='utf-8')
        raise SystemExit(0)
    report = connected_run(args.research, now, args.root, args.out, collect=args.collect, promote=args.promote, reuse_research=args.reuse_research)['review']
    print(json.dumps({k:report[k] for k in ('financial_pass_count','counts','saved_count','local_readback_count','remote_verified_count')}, ensure_ascii=False))
