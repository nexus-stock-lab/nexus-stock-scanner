"""Bounded fast-forward publication of already staged Actions outputs.

Never force-push, resolve conflicts, or regenerate research/plans on retry.
"""
import os
import subprocess
import time


def git(*args, check=True):
    return subprocess.run(['git', *args], check=check, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def transient(error):
    message = error.lower()
    if any(x in message for x in ('403', '401', 'permission denied', 'authentication failed',
                                  'conflict', 'protected branch', 'remote rejected')):
        return False
    return any(x in message for x in (
        'timed out', 'connection reset', 'failed to connect', 'could not resolve host',
        'remote end hung up', 'unexpected disconnect', 'empty reply from server',
        'http 429', 'http 500', 'http 502', 'http 503', 'http 504',
        'returned error: 429', 'returned error: 500', 'returned error: 502',
        'returned error: 503', 'returned error: 504'))


def verify_remote(branch, saved, attempts=3, pause=time.sleep, uncertain=False):
    for attempt in range(attempts):
        fetched = git('fetch', 'origin', branch, check=False)
        if fetched.returncode == 0:
            status = git('merge-base', '--is-ancestor', saved, 'FETCH_HEAD', check=False).returncode
            if status == 0:
                print('Remote commit verified:', saved)
                return True
            if uncertain and status == 1:
                return False
        elif fetched.stderr and not transient(fetched.stderr):
            break
        if attempt+1 < attempts:
            pause(attempt+1)
    raise RuntimeError('GitHub readback failed after push')


def publish(branch, attempts=3, pause=time.sleep):
    if not branch or branch.startswith('-'):
        raise ValueError('explicit branch required')
    git('check-ref-format', 'refs/heads/'+branch)
    for attempt in range(attempts):
        # Other workflow outputs may still be unstaged. Preserve them while
        # replaying only the committed output; conflicts require human review.
        try:
            git('pull', '--rebase', '--autostash', 'origin', branch)
        except subprocess.CalledProcessError as exc:
            if attempt+1 >= attempts or not transient(exc.stderr or ''):
                raise
            pause(attempt+1)
            continue
        saved = git('rev-parse', 'HEAD').stdout.strip()
        pushed = git('push', 'origin', 'HEAD:refs/heads/'+branch, check=False)
        error = pushed.stdout+pushed.stderr
        if pushed.returncode == 0 or transient(error):
            # Lost acknowledgement: never replay until a successful fetch
            # establishes whether the committed output is already on main.
            if verify_remote(branch, saved, attempts, pause, uncertain=bool(pushed.returncode)):
                return saved
        elif not any(marker in error for marker in ('[rejected]', 'non-fast-forward', 'fetch first')):
            raise RuntimeError('GitHub publication failed; not a fast-forward race')
        if attempt+1 < attempts:
            pause(attempt+1)
    raise RuntimeError('GitHub publication still races after bounded retries; outputs not verified')


if __name__ == '__main__':
    print(publish(os.environ['BRANCH']))
