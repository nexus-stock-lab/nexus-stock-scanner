"""A queued wake-only workflow is not an active paper scan."""
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from cycle_recovery import scan_busy


class ScanBusyTests(unittest.TestCase):
    def check(self, runs, jobs):
        def command(args, **kwargs):
            endpoint = args[2]
            if '/workflows/scan.yml/runs?' in endpoint:
                payload = [{'workflow_runs': runs}]
            else:
                run_id = int(endpoint.split('/runs/')[1].split('/')[0])
                payload = [{'jobs': jobs[run_id]}]
            return SimpleNamespace(stdout=json.dumps(payload))
        with patch.dict(os.environ, {'GITHUB_REPOSITORY': 'test/repo', 'GITHUB_RUN_ID': '999'}):
            return scan_busy(command)

    def test_pending_wake_after_completed_scan_is_not_busy(self):
        self.assertFalse(self.check(
            [{'id': 403, 'status': 'pending'}, {'id': 402, 'status': 'in_progress'}],
            {403: [{'name': 'scan', 'status': 'completed'},
                   {'name': 'wake_checkpoint', 'status': 'pending'}],
             402: [{'name': 'scan', 'status': 'completed'},
                   {'name': 'wake_checkpoint', 'status': 'in_progress'}]}))

    def test_pending_new_scan_without_job_inventory_is_busy(self):
        self.assertTrue(self.check([{'id': 404, 'status': 'pending'}], {404: []}))

    def test_queued_scan_is_busy_even_with_completed_old_scan(self):
        self.assertTrue(self.check(
            [{'id': 403, 'status': 'pending'}, {'id': 404, 'status': 'queued'}],
            {403: [{'name': 'scan', 'status': 'completed'},
                   {'name': 'wake_checkpoint', 'status': 'pending'}],
             404: [{'name': 'scan', 'status': 'queued'}]}))

    def test_in_progress_scan_still_blocks_duplicate_dispatch(self):
        self.assertTrue(self.check([{'id': 404, 'status': 'in_progress'}],
            {404: [{'name': 'scan', 'status': 'in_progress'}]}))
