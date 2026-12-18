import unittest
from subprocess import CompletedProcess, CalledProcessError
from unittest.mock import patch

from git_persistence import publish


class PublicationTests(unittest.TestCase):
    def test_race_rebases_committed_outputs_and_retries_without_force(self):
        calls=[]
        pushes=iter([CompletedProcess([],1,'','! [rejected] HEAD -> main (fetch first)'),
                     CompletedProcess([],0,'','')])
        def invoke(*args, **kw):
            calls.append(args)
            if args[0]=='push':return next(pushes)
            return CompletedProcess([],0,'saved-commit\n','')
        with patch('git_persistence.git',side_effect=invoke):
            self.assertEqual(publish('main',pause=lambda _:None),'saved-commit')
        self.assertEqual(sum(c[0]=='pull' for c in calls),2)
        self.assertEqual(sum(c[0]=='push' for c in calls),2)
        self.assertFalse(any('force' in arg for call in calls for arg in call))

    def test_permission_failure_is_not_retried(self):
        def invoke(*args,**kw):
            return CompletedProcess([],1,'','HTTP 403') if args[0]=='push' else CompletedProcess([],0,'','')
        with patch('git_persistence.git',side_effect=invoke) as mocked:
            with self.assertRaisesRegex(RuntimeError,'not a fast-forward race'):
                publish('main',pause=lambda _:self.fail('no retry'))
        self.assertEqual(sum(c.args[0]=='push' for c in mocked.call_args_list),1)

    def test_rebase_conflict_stops_before_push(self):
        def invoke(*args,**kw):
            if args[0]=='pull':raise CalledProcessError(1,args)
            return CompletedProcess([],0,'','')
        with patch('git_persistence.git',side_effect=invoke) as mocked:
            with self.assertRaises(CalledProcessError):publish('main')
        self.assertFalse(any(c.args[0]=='push' for c in mocked.call_args_list))

    def test_retry_budget_is_bounded(self):
        def invoke(*args,**kw):
            return CompletedProcess([],1,'','[rejected]') if args[0]=='push' else CompletedProcess([],0,'','')
        with patch('git_persistence.git',side_effect=invoke) as mocked:
            with self.assertRaisesRegex(RuntimeError,'bounded retries'):
                publish('main',pause=lambda _:None)
        self.assertEqual(sum(c.args[0]=='push' for c in mocked.call_args_list),3)

    def test_failed_readback_retries_fetch_without_republishing(self):
        def invoke(*args,**kw):
            return CompletedProcess([],int(args[0]=='fetch'),'saved','')
        with patch('git_persistence.git',side_effect=invoke) as mocked:
            with self.assertRaisesRegex(RuntimeError,'readback failed'):
                publish('main',pause=lambda _:None)
        self.assertEqual(sum(c.args[0]=='push' for c in mocked.call_args_list),1)
        self.assertEqual(sum(c.args[0]=='fetch' for c in mocked.call_args_list),3)

    def test_lost_push_ack_checks_remote_before_any_retry(self):
        for status in (0, 1, 128):
            calls = []
            def invoke(*args, **kwargs):
                calls.append(args[0])
                if args[0] == 'push' and calls.count('push') == 1:
                    return CompletedProcess([], 1, '', 'HTTP 503')
                if args[0] == 'merge-base' and calls.count('push') == 1:
                    return CompletedProcess([], status, '', '')
                return CompletedProcess([], 0, 'saved', '')
            with patch('git_persistence.git', side_effect=invoke):
                if status == 128:
                    with self.assertRaisesRegex(RuntimeError, 'readback failed'):
                        publish('main', pause=lambda _: None)
                else:
                    self.assertEqual(publish('main', pause=lambda _: None), 'saved')
            self.assertEqual(calls.count('push'), 2 if status == 1 else 1)
            self.assertEqual(calls[calls.index('push')+1:][:2], ['fetch','merge-base'])

    def test_transient_pull_then_fetch(self):
        calls = []
        def invoke(*args, **kwargs):
            calls.append(args[0])
            if args[0] == 'pull' and calls.count('pull') == 1:
                raise CalledProcessError(1, args, stderr='connection timed out')
            if args[0] == 'fetch' and calls.count('fetch') == 1:
                return CompletedProcess([], 1, '', 'The requested URL returned error: 429')
            return CompletedProcess([], 0, 'saved', '')
        with patch('git_persistence.git', side_effect=invoke):
            self.assertEqual(publish('main', pause=lambda _: None), 'saved')
        self.assertEqual([calls.count(k) for k in ('pull','push','fetch')], [2,1,2])
