"""Claude Code runs of the widget never overlap, and never outlive a timeout.

Claude Code rotates its OAuth refresh token on use. Two Claude Code processes
refreshing the same expired login at once can sign the user out, so every
widget run that may refresh it takes one named mutex, and a worker that times
out takes the Claude Code it started down with it.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import claude_integration
import cli_process
import providers as p
from runtime import PollRunner

USAGE = {'type': 'control_response', 'response': {'subtype': 'success', 'request_id': 'usage', 'response': {
    'subscription_type': 'pro', 'rate_limits_available': True,
    'rate_limits': {'five_hour': {'utilization': 16, 'resets_at': '2099-01-01T00:00:00+00:00'},
                    'seven_day': {'utilization': 39, 'resets_at': '2099-01-02T00:00:00+00:00'}}}}}
NO_LIMITS = {'type': 'control_response', 'response': {'subtype': 'success', 'response': {
    'rate_limits_available': False, 'rate_limits': None}}}


def reply(body):
    return SimpleNamespace(stdout=json.dumps(body).encode(), returncode=0)


class OwnLockName(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {cli_process.CLAUDE_LOCK_ENV: f'Local\\AIUsageWidget.test.{uuid.uuid4().hex}'})
        env.start()
        self.addCleanup(env.stop)

    def hold(self):
        """Hold the lock on another thread until the returned event is set."""
        taken, release = threading.Event(), threading.Event()

        def holder():
            with cli_process.claude_lock(1) as held:
                self.assertTrue(held)
                taken.set()
                release.wait(10)

        thread = threading.Thread(target=holder, daemon=True)
        thread.start()
        self.assertTrue(taken.wait(5))
        self.addCleanup(thread.join, 5)
        self.addCleanup(release.set)
        return release


@unittest.skipUnless(sys.platform == 'win32', 'named mutex')
class ClaudeLockTests(OwnLockName):
    def test_a_second_holder_is_refused_until_the_first_lets_go(self):
        release = self.hold()
        with cli_process.claude_lock(0) as held:
            self.assertFalse(held)
        release.set()
        with cli_process.claude_lock(5) as held:
            self.assertTrue(held)

    def test_other_processes_see_the_same_lock(self):
        script = ('import cli_process, sys, time\n'
                  'with cli_process.claude_lock(1) as held:\n'
                  '    print(held, flush=True); time.sleep(30)\n')
        child = subprocess.Popen([sys.executable, '-B', '-c', script], stdout=subprocess.PIPE,
                                 cwd=str(Path(cli_process.__file__).parent), env=dict(os.environ))
        try:
            self.assertEqual(child.stdout.readline().strip(), b'True')
            with cli_process.claude_lock(0) as held:
                self.assertFalse(held)
        finally:
            child.kill()
            child.wait(5)
            child.stdout.close()
        # Windows lets go of a dead holder's mutex: nobody is locked out.
        with cli_process.claude_lock(5) as held:
            self.assertTrue(held)


class QueryTests(OwnLockName):
    def fetch(self, *answers, ready=(True, 'ok')):
        calls = []

        def run(args, **kwargs):
            calls.append([str(a) for a in args[1:]])
            return answers[len(calls) - 1]

        check = Mock(return_value=ready)
        with patch.object(p, '_claude_cli_executable', return_value=Path('claude.exe')), \
                patch.object(cli_process, 'run', side_effect=run), \
                patch.object(claude_integration, 'claude_ready', check):
            snap = p.fetch_claude_cli()
        return snap, calls, check

    def test_a_good_answer_needs_no_version_check(self):
        snap, calls, check = self.fetch(reply(USAGE))
        self.assertTrue(snap.ok)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], '-p')
        check.assert_not_called()
        self.assertEqual(snap.internal['outcome'], 'ok')
        self.assertEqual(set(snap.internal['timings']), {'wait', 'usage'})

    def test_signed_out_is_reported_as_login(self):
        snap, calls, check = self.fetch(reply(NO_LIMITS), reply({'loggedIn': False}))
        self.assertEqual([c[0] for c in calls], ['-p', 'auth'])
        self.assertEqual(snap.internal['outcome'], 'login')
        self.assertTrue(snap.internal['requires_login'])
        check.assert_not_called()

    def test_no_answer_asks_whether_claude_code_is_too_old(self):
        snap, calls, check = self.fetch(SimpleNamespace(stdout=b'', returncode=1), reply({'loggedIn': True}),
                                        ready=(False, 'Claude Code 2.1.80 이상이 필요합니다. 현재 2.1.10.'))
        check.assert_called_once()
        self.assertEqual(snap.internal['outcome'], 'version')
        self.assertIn('2.1.80', snap.error)

    @unittest.skipUnless(sys.platform == 'win32', 'named mutex')
    def test_a_busy_lock_starts_no_claude_code(self):
        self.hold()
        with patch.object(p, 'CLAUDE_LOCK_WAIT', 0.2):
            snap, calls, _ = self.fetch()
        self.assertEqual(calls, [])
        self.assertFalse(snap.ok)
        self.assertEqual(snap.internal['outcome'], 'busy')

    def test_every_step_fits_inside_the_worker_deadline(self):
        # Room after the budget for Python to start and a timed-out step to end.
        self.assertLessEqual(p.CLAUDE_CLI_BUDGET, p.CLAUDE_WORKER_TIMEOUT - 3)
        self.assertLess(p.CLAUDE_LOCK_WAIT + p.CLAUDE_AUTH_TIMEOUT, p.CLAUDE_CLI_BUDGET)

    def test_the_log_line_names_the_outcome_and_steps_only(self):
        snap, _, _ = self.fetch(reply(NO_LIMITS), reply({'loggedIn': False}))
        line = p.describe_claude_query(snap, 4.04)
        self.assertTrue(line.startswith('Claude usage query finished in 4.0s: login ('), line)
        self.assertIn('usage ', line)
        self.assertIn('auth ', line)
        timeout = p.error_snapshot('claude', 'Claude', 'x', '')
        self.assertEqual(p.describe_claude_query(timeout, 30.0), 'Claude usage query finished in 30.0s: worker failed')


@unittest.skipUnless(sys.platform == 'win32', 'job objects')
class WorkerTreeTests(unittest.TestCase):
    def test_ending_a_worker_also_ends_what_it_started(self):
        # A timeout ends the worker through the same call as this cancel.
        from claude_activity import WindowsProcesses
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'child.pid'
            worker = Path(directory) / 'worker.py'
            worker.write_text(
                'import subprocess, sys, time\n'
                'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])\n'
                f'open({str(marker)!r}, "w").write(str(child.pid))\n'
                'time.sleep(600)\n', encoding='utf-8')
            # Generous limits: two Python starts take seconds on a busy PC.
            runner = PollRunner(worker=worker, timeouts={'claude': 600})
            self.addCleanup(runner.close)
            self.assertTrue(runner.start('claude', time.monotonic()))
            self.assertTrue(runner.slots['claude'].job.grouped)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if marker.exists() and marker.read_text():
                    break
                time.sleep(0.05)
            child = int(marker.read_text())
            processes = WindowsProcesses()
            self.assertIsNotNone(processes.created(child))
            runner.cancel('claude')
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                self.assertEqual(runner.poll(time.monotonic()), [])
                if not runner.slots and processes.created(child) is None:
                    break
                time.sleep(0.05)
            self.assertFalse(runner.slots)
            self.assertIsNone(processes.created(child), "the worker's child outlived it")

    def test_without_a_job_the_tree_is_ended_by_pid(self):
        # Some hosts refuse to put a process in a job; the tree must still go.
        api = Mock()
        api.CreateJobObjectW.return_value = 0
        process = Mock()
        ended = threading.Event()
        with patch.object(cli_process, '_kernel32', return_value=api), \
                patch.object(cli_process, 'kill_tree', side_effect=lambda p: ended.set()) as kill_tree:
            job = cli_process.ProcessJob(process)
            self.assertFalse(job.grouped)
            job.kill()
            self.assertTrue(ended.wait(5))
        kill_tree.assert_called_once_with(process)
        process.kill.assert_not_called()  # taskkill /T needs the parent alive to find its children

    def test_claude_gets_a_longer_limit_than_other_services(self):
        runner = PollRunner()
        self.assertEqual(runner.timeout_for('claude'), p.CLAUDE_WORKER_TIMEOUT)
        self.assertEqual(runner.timeout_for('cursor'), runner.timeout)


if __name__ == '__main__':
    unittest.main()
