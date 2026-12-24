"""Wake the existing cycle after a saved plan, independently of cron delivery."""
import json
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from entry_schedule import JST, NY, SIP_DELAY, registration_expires, plan_path, receipt_path, session_date, session_slots, next_slot
from paper_engine import digest

RETRY_DELAY = timedelta(minutes=8)
EARLY_WAKE = timedelta(minutes=25)


def recover_preparation(now, root=Path('input'), *, command=subprocess.run):
    """Dispatch the existing prepare before the first slot, never a past session.

    Check all active main scans and remote research; a stale checkout must not
    turn a completed scan into a second broad-universe scan. API failures abort.
    """
    at = next_slot(now)
    day = at.astimezone(NY).date()
    slots = session_slots(day)
    if not slots or now >= slots[0]:
        return 'PREPARATION_WINDOW_CLOSED'
    path = Path(root)/'research'/f'{day}.json'
    if path.is_file():
        return 'RESEARCH_ALREADY_SAVED'
    import exchange_calendars as xcals
    cal = xcals.get_calendar('XNYS', start=str(day-timedelta(days=14)), end=str(day))
    previous = cal.schedule.loc[cal.schedule.index.date < day].iloc[-1]
    if now < previous['close'].to_pydatetime():
        return 'PRIOR_SESSION_NOT_CLOSED'
    repo = os.environ['GITHUB_REPOSITORY']
    response = command(['gh','api',f'repos/{repo}/actions/workflows/scan.yml/runs?branch=main&per_page=100',
                        '--paginate','--slurp'],check=True,text=True,stdout=subprocess.PIPE)
    pages = json.loads(response.stdout)
    if not isinstance(pages,list) or not pages:
        raise ValueError('invalid workflow-run inventory')
    runs = [run for page in pages for run in page['workflow_runs']]
    if any(run['status'] != 'completed' for run in runs):
        return 'RESEARCH_ALREADY_RUNNING'
    command(['git','fetch','origin','main'],check=True)
    remote_path = 'input/research/'+f'{day}.json'
    found = command(['git','cat-file','-e','FETCH_HEAD:'+remote_path],
                    stderr=subprocess.DEVNULL,check=False)
    if found.returncode == 0:
        return 'RESEARCH_ALREADY_SAVED_REMOTE'
    if found.returncode != 128:
        raise RuntimeError('remote research existence check failed')
    command(['gh','workflow','run','scan.yml','--ref','main','-f','phase=prepare'],check=True)
    return 'PREPARATION_DISPATCHED'


def recovery_slot(now, upstream_started, root=Path('input'), *, review_completed=False):
    day = now.astimezone(NY).date()
    slots = session_slots(day)
    # After the final live window, early research belongs to the next NY
    # session. Never skip a still-reconcilable checkpoint to follow it.
    if not any(at <= now < registration_expires(at) and plan_path(root,at).exists()
               and not receipt_path(root,at).exists() for at in slots):
        day = next_slot(now).astimezone(NY).date()
        slots = session_slots(day)
    if not slots or not (root/'research'/f'{day}.json').is_file():
        return None
    targets = [at for at in slots if now < registration_expires(at)
               and not receipt_path(root, at).exists()]
    pending_reviews = {p.stem for p in (root/'review_inbox'/day.isoformat()).glob('*.json')}
    next_prospective = next((at for at in slots if now < at), None)
    had_plan = False
    for at in slots:
        path = plan_path(root, at)
        plan = json.loads(path.read_text()) if path.is_file() else None
        if review_completed and at == next_prospective:
            planned = {item['symbol'] for item in (plan or {}).get('plans', [])}
            if pending_reviews - planned:
                return at, now
        if plan is None:
            continue
        if (isinstance(plan.get('plans'), list) and plan['decision_time_jst'] == at.isoformat()
                and datetime.fromisoformat(plan['prepared_at']) <= min(now, at)
                and plan.get('sha256') == digest({k:v for k,v in plan.items() if k != 'sha256'})):
            had_plan = True
            if at in targets:
                if review_completed and now < at:
                    continue  # The scan's own wake job watches already-prepared future plans.
                due = at + SIP_DELAY
                if due - now > timedelta(hours=5, minutes=30):
                    return at, at - EARLY_WAKE
                if upstream_started < due:
                    return at, due
                retry = upstream_started + RETRY_DELAY
                if retry < registration_expires(at):
                    return at, retry
    if not review_completed and (had_plan or pending_reviews):
        # A failed cycle can leave the next slot without a prepared plan. Wake
        # before that cutoff once, even if the cron event never arrives.
        for at in slots:
            wake = at - EARLY_WAKE
            if upstream_started < wake and now < at:
                return at, wake
    return None


def bounded_wake(now, wake):
    """Relay through a fresh cycle instead of abandoning an early plan."""
    return min(wake, now + timedelta(hours=4)) if wake - now > timedelta(hours=5, minutes=30) else wake


def dispatch_time(now, at, wake):
    # Start a cycle at the checkpoint even without cron. Its successor still
    # observes the normal delayed-data window; never price a future slot.
    if now < at and wake == at + SIP_DELAY:
        wake = at
    return bounded_wake(now, wake)


def scan_busy(command=subprocess.run):
    """Ignore sleeping wake jobs, but not queued or running scan work."""
    repo = os.environ['GITHUB_REPOSITORY']
    def pages(path):
        result = command(['gh','api',f'repos/{repo}/actions/{path}',
                          '--paginate','--slurp'], check=True, text=True, stdout=subprocess.PIPE)
        data = json.loads(result.stdout)
        if not isinstance(data, list) or not data:
            raise ValueError('missing Actions inventory')
        return data
    for page in pages('workflows/scan.yml/runs?branch=main&per_page=100'):
        for run in page['workflow_runs']:
            if run['status'] == 'completed' or str(run['id']) == os.getenv('GITHUB_RUN_ID'):
                continue
            # A workflow waiting for the serialized wake job can report pending
            # even after its scan completed. Inspect the actual scan job before
            # deciding that any paper-processing work is active. An absent job
            # still blocks dispatch (the workflow may not have started yet).
            jobs = [job for part in pages(f"runs/{run['id']}/jobs?per_page=100")
                    for job in part['jobs'] if job['name'] == 'scan']
            if not jobs or any(j['status'] != 'completed' for j in jobs):
                return True
    return False


def main(started):
    upstream_started = datetime.fromisoformat(started.replace('Z', '+00:00'))
    now = datetime.now(JST)
    if os.getenv('GITHUB_EVENT_NAME') == 'workflow_run' or os.getenv('RECOVERY_ONLY') == 'true':
        preparation = recover_preparation(now)
        print(preparation, flush=True)
        if preparation in ('PREPARATION_DISPATCHED','RESEARCH_ALREADY_RUNNING') or os.getenv('RECOVERY_ONLY') == 'true':
            return
    target = recovery_slot(now, upstream_started,
                           review_completed=os.getenv('GITHUB_EVENT_NAME') == 'workflow_run')
    if target is None:
        print('NO_PENDING_PLAN_IN_CURRENT_SESSION')
        return
    at, wake = target
    due = at + SIP_DELAY
    relay = dispatch_time(now, at, wake)
    if relay < wake:
        print(f'CHECKPOINT_DISPATCH_TARGET: {relay.isoformat()}', flush=True)
        wake = relay
    print(f'Waiting for existing checkpoint {at.isoformat()} until {wake.isoformat()}', flush=True)
    while (remaining := (wake - datetime.now(JST)).total_seconds()) > 0:
        time.sleep(min(remaining, 60))
    # Read the latest main after waiting: cron or another cycle may have finished.
    subprocess.run(['git', 'fetch', 'origin', 'main'], check=True)
    saved = str(receipt_path(Path('input'), at))
    if subprocess.run(['git', 'cat-file', '-e', f'FETCH_HEAD:{saved}'],
                      stderr=subprocess.DEVNULL).returncode == 0:
        print('CHECKPOINT_ALREADY_RECONCILED')
        return
    now = datetime.now(JST)
    expires = at if wake < at else registration_expires(at)
    if now >= expires or (session_date(now) != session_date(at) and next_slot(now) != at):
        print('CHECKPOINT_WAKE_EXPIRED')
        return
    if scan_busy():
        print('CHECKPOINT_SCAN_ALREADY_ACTIVE')
        return
    # All automated checkpoint wakes pass through the same short, serialized
    # remote-state gate as scheduled recovery. The sleeping job never writes.
    args = ['gh', 'workflow', 'run', 'cycle-recovery.yml', '--ref', 'main', '-f', 'watchdog=true']
    if now < at:
        args += ['-f','relay_slot='+at.isoformat()]
    subprocess.run(args, check=True)


if __name__ == '__main__':
    import sys
    main(sys.argv[1])
