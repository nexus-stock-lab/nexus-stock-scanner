"""Read-only main watchdog. Dispatch the existing paper-only cycle, never trade.

All times come from entry_schedule. A workflow success alone is not completion:
the frozen plan, receipt and (where applicable) paper ledger must agree.
"""
import csv
import json
import os
import math
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from cycle_recovery import scan_busy
from entry_schedule import (JST, NY, SIP_DELAY, next_slot, plan_path,
                            receipt_path, registration_expires, session_slots,
                            session_date)
from paper_engine import digest

PREPARATION_LEAD = timedelta(hours=6)
COMPLETE = {'NO_VERIFIED_PLANS', 'VERIFIED_INPUT_READY'}
TERMINAL_PRICES = {'REFERENCE_OBSERVED', 'NO_ELIGIBLE_SIP_TRADE', 'ENTRY_DECLINE_BLOCKED'}


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def checked_plan(root, at, now):
    path = plan_path(root, at)
    if not path.is_file():
        return None
    p = read(path)
    if (p['decision_time_jst'] != at.isoformat()
            or datetime.fromisoformat(p['prepared_at']) > min(at, now)
            or p['sha256'] != digest({k: v for k, v in p.items() if k != 'sha256'})
            or not isinstance(p['plans'], list)):
        raise ValueError('invalid frozen plan: ' + at.isoformat())
    return p


def checked_receipt(root, at, plan):
    """Verify persisted completion; corruption is a hold, never a rewrite."""
    path = receipt_path(root, at)
    if not path.is_file():
        return None
    r = read(path)
    if (r.get('sha256') != digest({k: v for k, v in r.items() if k != 'sha256'})
            or r.get('decision_time_jst') != at.isoformat()
            or not plan or r.get('plan_sha256') != digest(plan)):
        raise ValueError('receipt/plan proof mismatch: ' + at.isoformat())
    report = r['report']
    status = report.get('status')
    if report.get('decision_time_jst') != at.isoformat():
        raise ValueError('receipt decision mismatch: ' + at.isoformat())
    observed = datetime.fromisoformat(r['observed_at'])
    if observed < at + SIP_DELAY:
        raise ValueError('receipt precedes data window: ' + at.isoformat())
    expired = status == 'REGISTRATION_WINDOW_EXPIRED'
    if expired:
        if observed < registration_expires(at) or report.get('registered') != 0:
            raise ValueError('invalid expired receipt')
    elif status not in COMPLETE or observed >= registration_expires(at):
        raise ValueError('receipt does not prove timely completion: ' + at.isoformat())
    audit = report.get('entry_audit', [])
    registered = [a for a in audit if a.get('status') == 'REGISTERED']
    if (report.get('registered') != len(registered)
            or report.get('may_register') is not bool(registered)):
        raise ValueError('receipt registration count mismatch')
    if status == 'VERIFIED_INPUT_READY':
        prices = report.get('prices', [])
        if not prices or any(p.get('status') not in TERMINAL_PRICES for p in prices):
            raise ValueError('receipt has unresolved prices')
        audited = {a.get('symbol') for a in audit if a.get('status') in ('REGISTERED', 'BLOCKED')
                   and a.get('decision_time_jst') == at.isoformat()}
        if any(p.get('status') == 'REFERENCE_OBSERVED' and p.get('symbol') not in audited for p in prices):
            raise ValueError('verified price missing entry decision')
    elif registered:
        raise ValueError('unpriced receipt claims registration')
    for price in report.get('prices', []):
        if price.get('status') in ('REFERENCE_OBSERVED', 'ENTRY_DECLINE_BLOCKED'):
            if not all(price.get(k) for k in ('price', 'source', 'market_time', 'retrieved_at')):
                raise ValueError('verified price missing provenance')
    ledger_path = root/'trades.csv'
    if not ledger_path.is_file():
        raise ValueError('paper ledger unavailable for receipt verification')
    with ledger_path.open(encoding='utf-8-sig', newline='') as f:
        ledger = {row['trade_id']: row for row in csv.DictReader(f)}
    expected = {p['symbol']: p for p in plan['plans']}
    ids = {a['trade_id'] for a in registered}
    actual_ids = {tid for tid in ledger if tid.endswith('-' + at.isoformat())}
    if ids != actual_ids:
        raise ValueError('receipt/ledger registration mismatch: ' + at.isoformat())
    if expired:
        return {'status':'EXPIRED_NO_REGISTRATION','registered':0,'may_register':False}
    price_by_symbol = {p['symbol']:p for p in report.get('prices', [])}
    for a in registered:
        trade = ledger[a['trade_id']]
        if (trade['symbol'] != a['symbol'] or a['symbol'] not in expected
                or trade['plan_sha256'] != digest(expected[a['symbol']])
                or not math.isclose(float(trade['rr_at_entry']), float(a['rr']), rel_tol=1e-9)
                or float(a['rr']) < 1.5
                or not math.isclose(float(trade['entry_price']), float(price_by_symbol[a['symbol']]['price']), rel_tol=1e-9)
                or trade['quote_source'] != price_by_symbol[a['symbol']]['source']
                or not at <= datetime.fromisoformat(trade['registered_at_jst']) < registration_expires(at)):
            raise ValueError('receipt/ledger plan identity mismatch')
    return {'status': 'RECEIPT_VERIFIED', 'registered': len(registered),
            'result': status, 'price_count': len(report.get('prices', [])),
            'prices': [{k:p[k] for k in ('symbol','status','price','source','market_time','retrieved_at','reason') if k in p} for p in report.get('prices', [])],
            'entry_audit': audit, 'may_register': report['may_register']}


def needs_review_connection(root, at, plan, now):
    """Reuse the pre-open review continuity detector, not a second reviewer."""
    if at == session_slots(at.astimezone(NY).date())[0]:
        from review_continuity import pending_stage
        return pending_stage(now, root) in ('PLAN', 'INTAKE')
    # Later slots: a new explicit approval may be newer than the frozen plan.
    planned = {p['symbol'] for p in plan['plans']}
    audit = {r.get('symbol'): r for r in plan.get('audit', [])}
    prepared = datetime.fromisoformat(plan['prepared_at'])
    for path in (root/'review_inbox'/session_date(at)).glob('*.json'):
        packet = read(path)
        symbol = packet.get('symbol')
        if symbol in audit and audit[symbol].get('status') != 'ALREADY_OPEN':
            if datetime.fromisoformat(packet['reviewed_at']) > prepared and now < at:
                return True
        if symbol in planned:
            prior = next(p for p in plan['plans'] if p['symbol'] == symbol)
            if prior.get('official_review', {}).get('review_packet_sha256') != digest(packet):
                return True
    return False


def inspect(now, root=Path('input'), relay_slot=None, preparation_only=False):
    """Select at most one normal workflow, with no creation of past plans."""
    root = Path(root)
    slots = session_slots(now.astimezone(NY).date())
    result = {'observed_at': now.isoformat(), 'paper_only': True,
              'phase': None, 'reason': 'OUTSIDE_CHECKPOINT_WINDOW', 'checkpoints': []}
    if not slots or now < slots[0] - PREPARATION_LEAD:
        return result
    day = session_date(slots[0])
    research = root/'research'/f'{day}.json'
    if not research.is_file():
        result.update(phase='prepare' if now < slots[0] else ('cycle' if now < slots[-1] and not preparation_only else None),
                      reason='MISSING_CURRENT_RESEARCH', next_checkpoint_jst=next_slot(now).isoformat())
        return result
    snapshot = read(research)
    if (snapshot.get('snapshot_sha256') != digest({k:v for k,v in snapshot.items() if k != 'snapshot_sha256'})
            or session_date(datetime.fromisoformat(snapshot['decision_time_jst'])) != day):
        raise ValueError('invalid current session research')
    future = next((a for a in slots if now < a), None)
    for at in slots:
        # Only the next prospective checkpoint and past checkpoints in this session.
        if now < at and at != future:
            break
        p = checked_plan(root, at, now)
        verified = checked_receipt(root, at, p)
        item = {'checkpoint_jst': at.isoformat(), 'plan_count': len(p['plans']) if p else None}
        result['checkpoints'].append(item)
        if verified:
            item.update(verified)
        elif now < at:
            item['status'] = 'PLAN_SAVED' if p is not None else 'MISSING_PROSPECTIVE_PLAN'
            if result['phase'] is None and (p is None or needs_review_connection(root, at, p, now)):
                result.update(phase='cycle', reason='PREPARE_NEXT_CHECKPOINT', next_checkpoint_jst=at.isoformat())
        elif now >= registration_expires(at):
            item['status'] = 'EXPIRED_WITHOUT_RECEIPT'
        elif p is None:
            item['status'] = 'MISSED_PREDECISION_PLAN_NO_RETROACTIVE_ENTRY'
        elif now < at + SIP_DELAY:
            item['status'] = 'WAIT_APPROVED_DELAY'
            if result['phase'] is None:
                result.update(phase='cycle', reason='CHECKPOINT_LAUNCH_MISSING', next_checkpoint_jst=at.isoformat())
        else:
            item['status'] = 'DUE_WITHOUT_RECEIPT'
            if result['phase'] is None:
                result.update(phase='cycle', reason='RECOVER_DUE_CHECKPOINT', next_checkpoint_jst=at.isoformat())
    # A very early existing sleeper can renew itself without waiting for cron.
    if not result['phase'] and future is not None and relay_slot == future.isoformat():
        result.update(phase='cycle', reason='RENEW_CHECKPOINT_WAKE', next_checkpoint_jst=future.isoformat())
    # Preserve existing post-close paper-position tracking. Entry recovery
    # stops when the window expires; tracking never creates a past entry.
    if not result['phase'] and now >= slots[-1] + timedelta(minutes=15) + SIP_DELAY:
        ledger = root/'trades.csv'
        if ledger.exists():
            with ledger.open(encoding='utf-8-sig', newline='') as stream:
                close = slots[-1] + timedelta(minutes=15)
                if any(row['status'] == 'OPEN' and datetime.fromisoformat(
                        row.get('tracked_through_jst') or row['entry_time_jst']) < close
                        for row in csv.DictReader(stream)):
                    result.update(phase='track', reason='POST_CLOSE_TRACKING_DUE')
    if preparation_only and result['phase'] != 'prepare':
        result['phase'] = None
    if not result['phase']:
        result['reason'] = 'NO_RECOVERY_REQUIRED'
    return result


def api_runs(workflow, command):
    repo = os.environ['GITHUB_REPOSITORY']
    response = command(['gh','api',f'repos/{repo}/actions/workflows/{workflow}/runs?branch=main&per_page=100',
                        '--paginate','--slurp'], check=True, text=True, stdout=subprocess.PIPE)
    pages = json.loads(response.stdout)
    if not isinstance(pages, list) or not pages:
        raise ValueError('missing Actions workflow inventory')
    return [run for page in pages for run in page['workflow_runs']]


def recover(now, root=Path('input'), command=subprocess.run, *, clock=None, relay_slot=None, preparation_only=False):
    """Run inside the one short GitHub dispatch concurrency group.

    Inspect checkout, active scan work and review lock before dispatch. Recheck
    remote revision last; a newer main is never overwritten or treated as stale.
    """
    result = inspect(now, root, relay_slot, preparation_only)
    if not result['phase']:
        result['dispatch'] = 'NOT_REQUIRED'
        return result
    if scan_busy(command=command):
        result['dispatch'] = 'SCAN_ALREADY_ACTIVE'
        return result
    if any(r['status'] != 'completed' for r in api_runs('source-review.yml', command)):
        result['dispatch'] = 'SOURCE_REVIEW_ALREADY_ACTIVE'
        return result
    command(['git','fetch','--depth=1','origin','main'], check=True)
    def revision(ref):
        return command(['git','rev-parse',ref], check=True, text=True,
                       stdout=subprocess.PIPE).stdout.strip()
    if revision('HEAD') != revision('FETCH_HEAD'):
        result['dispatch'] = 'MAIN_ADVANCED_RECHECK_REQUIRED'
        return result
    # One final inventory prevents a queued scan seen between the first check
    # and remote fetch from receiving a duplicate dispatch.
    if scan_busy(command=command):
        result['dispatch'] = 'SCAN_ALREADY_ACTIVE'
        return result
    if clock is not None:
        result = inspect(clock(), root, relay_slot, preparation_only)
        if not result['phase']:
            result['dispatch'] = 'NO_LONGER_REQUIRED'
            return result
    args = ['gh','workflow','run','scan.yml','--ref','main','-f','phase='+result['phase']]
    if result['reason'] in ('CHECKPOINT_LAUNCH_MISSING', 'RECOVER_DUE_CHECKPOINT'):
        args += ['-f', 'checkpoint_jst='+result['next_checkpoint_jst']]
    command(args, check=True)
    result['dispatch'] = 'DISPATCHED'
    return result


def wait_for_checkpoint(at, root=Path('input'), clock=lambda: datetime.now(JST), sleep=None):
    """Wait only for a real, already-frozen slot; never create a past plan."""
    import time
    sleep = sleep or time.sleep
    now = clock()
    if (at not in session_slots(at.astimezone(NY).date()) or now < at
            or checked_plan(root, at, now) is None):
        raise ValueError('checkpoint must be real, reached and prospectively frozen')
    while (remaining := (at + SIP_DELAY - clock()).total_seconds()) > 0:
        sleep(min(remaining, 30))


def main():
    result = recover(datetime.now(JST), clock=lambda: datetime.now(JST),
                     relay_slot=os.getenv('NEXUS_RELAY_SLOT'),
                     preparation_only=os.getenv('NEXUS_PREPARATION_ONLY') == 'true')
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    print(rendered, flush=True)
    if summary := os.getenv('GITHUB_STEP_SUMMARY'):
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write('## Checkpoint watchdog (remote main, paper only)\n\n```json\n' + rendered + '\n```\n')


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['--wait']:
        wait_for_checkpoint(datetime.fromisoformat(os.environ['CHECKPOINT_JST']))
    else:
        main()
