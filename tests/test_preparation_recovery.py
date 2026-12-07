import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cycle_recovery import recover_preparation
from entry_schedule import JST


class PreparationRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.now = datetime(2026, 12, 7, 21, 0, tzinfo=JST)
        self.calls = []
        self.pages = [{'workflow_runs': []}]
        self.remote = 128
        self.env = patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo')
        self.env.start()
        self.addCleanup(self.env.stop)

    def command(self, args, **kwargs):
        self.calls.append(args)
        if args[:2] == ['gh', 'api']:
            return SimpleNamespace(stdout=json.dumps(self.pages))
        return SimpleNamespace(returncode=self.remote if args[:2] == ['git', 'cat-file'] else 0)

    def run_recovery(self):
        return recover_preparation(self.now, self.root, command=self.command)

    def test_missing_research_dispatches_existing_prepare_only(self):
        self.assertEqual(self.run_recovery(), 'PREPARATION_DISPATCHED')
        self.assertEqual(self.calls[-1], ['gh','workflow','run','scan.yml','--ref','main','-f','phase=prepare'])

    def test_saved_research_never_calls_actions(self):
        path = self.root/'research'/'2026-12-07.json'
        path.parent.mkdir()
        path.write_text('{}')
        self.assertEqual(self.run_recovery(), 'RESEARCH_ALREADY_SAVED')
        self.assertEqual(self.calls, [])

    def test_all_active_states_and_pages_suppress_duplicate(self):
        for status in ('queued','in_progress','waiting','pending','requested'):
            self.calls.clear()
            self.pages = [{'workflow_runs': [{'status':'completed'}]},
                          {'workflow_runs': [{'status':status}]}]
            self.assertEqual(self.run_recovery(), 'RESEARCH_ALREADY_RUNNING')
            self.assertEqual(len(self.calls), 1)

    def test_remote_snapshot_saved_since_checkout_suppresses_duplicate(self):
        self.remote = 0
        self.assertEqual(self.run_recovery(), 'RESEARCH_ALREADY_SAVED_REMOTE')
        self.assertFalse(any(args[:3] == ['gh','workflow','run'] for args in self.calls))

    def test_after_first_checkpoint_cannot_prepare_retrospectively(self):
        self.now = datetime(2026, 12, 7, 23, 46, tzinfo=JST)
        self.assertEqual(self.run_recovery(), 'PREPARATION_WINDOW_CLOSED')
        self.assertEqual(self.calls, [])

    def test_api_failure_cannot_dispatch(self):
        def failure(*args, **kwargs):
            raise subprocess.CalledProcessError(1, 'gh')
        with self.assertRaises(subprocess.CalledProcessError):
            recover_preparation(self.now, self.root, command=failure)
        self.assertEqual(self.calls, [])

    def test_malformed_inventory_cannot_dispatch(self):
        self.pages = []
        with self.assertRaises(ValueError):
            self.run_recovery()
        self.assertEqual(len(self.calls), 1)

    def test_remote_lookup_failure_cannot_dispatch(self):
        self.remote = 1
        with self.assertRaises(RuntimeError):
            self.run_recovery()
        self.assertFalse(any(args[:3] == ['gh','workflow','run'] for args in self.calls))


if __name__ == '__main__':
    unittest.main()
