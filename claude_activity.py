"""Tell whether Claude Code is working right now, from session state only.

Claude Code keeps one small file per live session, `<config>/sessions/<pid>.json`,
with a `status` of busy, waiting or idle. It is read every 0.25 s. That file is
not a documented interface, so `claude agents --json`, the supported way to read
session state from outside Claude Code, checks it: once for each Claude Code
version, when the first real session of that version shows up, and again if
a live session's file stays unreadable. If the files cannot be trusted the
monitor polls `claude agents --json` every 5 s instead, backing off while that
command fails but never giving up, and it returns to the files once they read
cleanly again. If neither works, Claude simply shows no activity; quota
polling is unaffected. Every change of mode is logged.

Only `<digits>.json` files are opened, and only their state fields are read.
The `.key` files beside them and every conversation transcript stay closed.

The widget's own `claude` runs (usage polls, version checks, logins, and the
check above) are Claude Code sessions too. They are recognised as descendants
of the widget process, matched by PID and creation time so a reused PID cannot
pass, and never count. `entrypoint` is not used for this: it follows the
environment a process inherits, so it cannot tell who started a session.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import cli_process
from codex_activity import LOG

SCAN_INTERVAL = 0.25
# Two scans must agree a session stopped before the bar drops, so a scheduling
# hiccup cannot flicker it.
END_GRACE = 0.5
AGENTS_INTERVAL = 5.0
AGENTS_TIMEOUT = 5.0
# A failing `claude agents --json` is retried at doubling gaps up to this.
AGENTS_BACKOFF_MAX = 60.0
# Claude Code rewrites a session file in milliseconds. A file that stays
# unreadable this long, for a process that is still running, is a changed
# format rather than a write in progress or a crashed session's leftover.
PARSE_BROKEN_S = 5.0
# How often agents mode looks again at files it stopped trusting.
FILE_RETRY_S = 30.0
# `agents --json` that could not stand in for unreadable session files is
# asked again only after this long. Asking every five seconds started a
# Claude Code process each time for the same answer.
PARSE_RECHECK_S = 1800.0
# A check that found another of the widget's Claude Code runs under way (the
# usage query) waits this long before it tries again.
BUSY_RETRY_S = 10.0
# What run_agents_json returns when the widget's Claude lock was taken.
AGENTS_BUSY = 'busy'
MAX_SESSION_BYTES = 16384
MAX_ANCESTRY = 16
# A session file keeps its size when its state changes: busy and idle are both
# four letters, and the times beside them keep their digit count. An unchanged
# size and write time only prove an unchanged file once that time is older
# than any two writes the file system could stamp alike.
SETTLED_NS = 1_000_000_000

STATUSES = frozenset({'busy', 'waiting', 'idle'})
STATES = frozenset({'working', 'blocked', 'done', 'failed', 'stopped'})
_SESSION_FILE = re.compile(r'^(\d{1,10})\.json$')

FAST = 'fast'
AGENTS = 'agents'
UNAVAILABLE = 'unavailable'


def claude_config_dir() -> Path:
    override = os.environ.get('CLAUDE_CONFIG_DIR')
    return Path(override) if override else Path.home() / '.claude'


class WindowsProcesses:
    """Creation time and parent of a process, or None once it is gone."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self._ctypes, self._wt = ctypes, wintypes
        self._k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        self._k32.OpenProcess.restype = wintypes.HANDLE
        self._k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        self._k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]

    def created(self, pid):
        """FILETIME of the process start, the same number Claude Code stores as procStart."""
        ct, wt = self._ctypes, self._wt
        handle = self._k32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            times = [wt.FILETIME() for _ in range(4)]
            if not self._k32.GetProcessTimes(handle, *(ct.byref(t) for t in times)):
                return None
            return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        finally:
            self._k32.CloseHandle(handle)

    def parents(self):
        """pid -> parent pid for every running process, from one snapshot."""
        ct, wt = self._ctypes, self._wt

        class Entry(ct.Structure):
            _fields_ = [('dwSize', wt.DWORD), ('cntUsage', wt.DWORD), ('th32ProcessID', wt.DWORD),
                        ('th32DefaultHeapID', ct.c_size_t), ('th32ModuleID', wt.DWORD),
                        ('cntThreads', wt.DWORD), ('th32ParentProcessID', wt.DWORD),
                        ('pcPriClassBase', ct.c_long), ('dwFlags', wt.DWORD), ('szExeFile', ct.c_wchar * 260)]

        snapshot = self._k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if not snapshot or snapshot == wt.HANDLE(-1).value:
            return {}
        result = {}
        try:
            entry = Entry()
            entry.dwSize = ct.sizeof(Entry)
            ok = self._k32.Process32FirstW(snapshot, ct.byref(entry))
            while ok:
                result[entry.th32ProcessID] = entry.th32ParentProcessID
                ok = self._k32.Process32NextW(snapshot, ct.byref(entry))
        finally:
            self._k32.CloseHandle(snapshot)
        return result


def run_agents_json():
    """`claude agents --json` as a list, None when it is missing or fails.

    It runs only in the widget's Claude lock and never waits for it: while the
    usage query holds it the answer is AGENTS_BUSY and the caller asks later.
    Two Claude Code processes of the widget then never refresh the shared
    Claude login at the same moment.
    """
    from claude_integration import resolve_claude_executable
    exe = resolve_claude_executable()
    if exe is None:
        return None
    with cli_process.claude_lock(0) as held:
        if not held:
            return AGENTS_BUSY
        try:
            done = cli_process.run([str(exe), 'agents', '--json'], timeout=AGENTS_TIMEOUT)
            data = json.loads(done.stdout.decode('utf-8', 'replace')) if done.returncode == 0 else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
    return data if isinstance(data, list) else None


def _active(entry):
    return entry.get('status') == 'busy' or entry.get('state') == 'working'


def _session_shape_ok(entry):
    """The fields this monitor relies on, with the types it expects."""
    status, state = entry.get('status'), entry.get('state')
    return (isinstance(entry.get('pid'), int)
            and (status is None or status in STATUSES)
            and (state is None or state in STATES)
            and (status is not None or state is not None))


class ClaudeActivityMonitor:
    def __init__(self, root=None, processes=None, agents=None, own=None, spawn=None):
        self.root = Path(root) if root else claude_config_dir() / 'sessions'
        if processes is None and sys.platform == 'win32':
            processes = WindowsProcesses()
        self.processes = processes
        self.agents = agents or run_agents_json
        pid = os.getpid() if own is None else own[0]
        self.own = (pid, own[1] if own is not None else (processes.created(pid) if processes else None))
        self.spawn = spawn or (lambda job: threading.Thread(target=job, daemon=True, name='claude-agents').start())
        self.mode = FAST if processes is not None else UNAVAILABLE
        self.last_scan = float('-inf')
        self.last_active = float('-inf')
        self.validated_version = None
        # file name -> when it was first found unreadable
        self.parse_failures = {}
        self._agents_reason = None
        self._files_retry_at = float('-inf')
        self._agents_failures = 0
        self._own_cache = {}
        # file name -> ((write time, size), fields) of its last good read, once settled
        self._settled = {}
        self._lock = threading.Lock()
        self._busy = False
        self._agents_result = None
        self._agents_at = float('-inf')
        self._agents_active = False
        self._checks_after = float('-inf')
        self._parse_recheck_at = float('-inf')
        # Live Claude Code sessions the widget did not start, from the last scan.
        self.external_sessions = None
        self.was_visual = False

    # -- state -----------------------------------------------------------
    def visual_active(self, now):
        return now - self.last_active < END_GRACE

    def poll(self, now):
        if self.mode == UNAVAILABLE or now - self.last_scan < SCAN_INTERVAL:
            return
        self.last_scan = now
        if self.mode == FAST:
            active = self._scan_files(now)
        else:
            active = self._poll_agents(now)
        if active:
            self.last_active = now
        visual = self.visual_active(now)
        if visual != self.was_visual:
            LOG.debug('[Claude] activity %s (%s)', 'ACTIVE' if visual else 'IDLE', self.mode)
            self.was_visual = visual

    # -- fast path -------------------------------------------------------
    def _read_sessions(self):
        """(sessions, broken) for every `<digits>.json`; nothing else is opened.

        A file is opened again only if its size or write time moved since its
        last good read, or that time was not yet settled then. Reading and
        parsing every file four times a second was most of this scan's cost.
        """
        sessions, broken = [], []
        try:
            names = [entry.name for entry in os.scandir(self.root) if entry.is_file()]
        except OSError:
            return sessions, broken
        settled, now = {}, time.time_ns()
        for name in names:
            match = _SESSION_FILE.match(name)
            if not match:
                continue
            path = self.root / name
            try:
                # os.stat asks the file itself; a listing's copy can lag behind a write.
                info = os.stat(path)
            except OSError:
                broken.append(name)
                continue
            stamp = (info.st_mtime_ns, info.st_size)
            known = self._settled.get(name)
            if known is not None and known[0] == stamp:
                fields = known[1]
            else:
                try:
                    with open(path, 'rb') as handle:
                        entry = json.loads(handle.read(MAX_SESSION_BYTES).decode('utf-8'))
                except (OSError, ValueError):
                    broken.append(name)
                    continue
                if not isinstance(entry, dict) or not _session_shape_ok(entry) or entry['pid'] != int(match.group(1)):
                    broken.append(name)
                    continue
                fields = {key: entry.get(key) for key in ('pid', 'status', 'state', 'kind', 'version', 'procStart')}
            if now - info.st_mtime_ns > SETTLED_NS:
                settled[name] = (stamp, fields)
            sessions.append(dict(fields))
        self._settled = settled
        return sessions, broken

    def _alive(self, session):
        """The session's own process, checked by creation time so a reused PID fails."""
        created = self.processes.created(session['pid'])
        if created is None:
            return False
        stamp = session.get('procStart')
        return stamp is None or str(stamp) == str(created)

    def _is_own(self, pid, parents):
        """True when `pid` descends from the widget process."""
        own_pid, own_created = self.own
        child_created = self.processes.created(pid)
        for _ in range(MAX_ANCESTRY):
            if pid == own_pid:
                return own_created is None or child_created == own_created
            parent = parents.get(pid)
            if not parent or parent == pid:
                return False
            parent_created = self.processes.created(parent)
            # A parent that started after its child is a reused PID, not the real parent.
            if parent_created is None or child_created is None or parent_created > child_created:
                return False
            pid, child_created = parent, parent_created
        return False

    def _broken_live(self, broken):
        """Unreadable files whose process is still running."""
        names = []
        for name in broken:
            match = _SESSION_FILE.match(name)
            if match and self.processes.created(int(match.group(1))) is not None:
                names.append(name)
        return names

    def _set_mode(self, mode, why):
        if mode != self.mode:
            LOG.debug('[Claude] activity mode %s -> %s (%s)', self.mode, mode, why)
            self.mode = mode

    def _scan_files(self, now):
        # Apply a finished check first, or its version still looks unchecked
        # and a second identical check would start.
        self._take_check_result()
        if self.mode != FAST:
            return False
        sessions, broken = self._read_sessions()
        broken = self._broken_live(broken)
        for name in list(self.parse_failures):
            if name not in broken:
                del self.parse_failures[name]
        for name in broken:
            self.parse_failures.setdefault(name, now)
        checks_allowed = now >= self._checks_after
        if (checks_allowed and now >= self._parse_recheck_at
                and any(now - first >= PARSE_BROKEN_S for first in self.parse_failures.values())):
            LOG.debug('[Claude] a live session file stayed unreadable %.0fs; checking with agents --json',
                      PARSE_BROKEN_S)
            self.parse_failures.clear()
            self._start_check(None, reason='parse')
        live = [s for s in sessions if self._alive(s)]
        # Who started a process never changes while it lives, so each session is
        # judged once; the process snapshot is only taken for a new one.
        keys = {(s['pid'], str(s.get('procStart'))) for s in live}
        self._own_cache = {k: v for k, v in self._own_cache.items() if k in keys}
        fresh = [s for s in live if (s['pid'], str(s.get('procStart'))) not in self._own_cache]
        if fresh:
            parents = self.processes.parents()
            for s in fresh:
                self._own_cache[(s['pid'], str(s.get('procStart')))] = self._is_own(s['pid'], parents)
        mine = [s for s in live if not self._own_cache[(s['pid'], str(s.get('procStart')))]]
        self.external_sessions = len(mine)
        if mine:
            version = mine[0].get('version')
            if version != self.validated_version and checks_allowed:
                self._start_check(mine, reason='version')
        return any(_active(s) for s in mine)

    # -- agents --json ----------------------------------------------------
    def _start_check(self, sessions, reason):
        with self._lock:
            if self._busy:
                return
            self._busy = True
        version = sessions[0].get('version') if sessions else None

        def job():
            outcome = 'unsupported'
            try:
                result = self.agents()
                if result == AGENTS_BUSY:
                    outcome = 'busy'
                    return
                outcome = self._compare(sessions, result)
                if outcome == 'retry':
                    time.sleep(1.0)
                    fresh, _ = self._read_sessions()
                    result = self.agents()
                    if result == AGENTS_BUSY:
                        outcome = 'busy'
                        return
                    outcome = self._compare(fresh or sessions, result)
            except Exception:
                LOG.exception('[Claude] agents --json check failed')
            finally:
                with self._lock:
                    self._agents_result = (reason, version, outcome)
                    self._busy = False

        self.spawn(job)

    @staticmethod
    def _compare(sessions, agents):
        """ok / inconclusive / mismatch / retry / unsupported, by shape rather than value.

        The two reads are a few hundred ms apart, so a status may legitimately
        change between them; a disagreement earns one retry before it counts.
        """
        if agents is None:
            return 'unsupported'
        if not sessions:
            return 'inconclusive'
        listed = {a.get('pid'): a for a in agents if isinstance(a, dict)}
        shared = [s for s in sessions if s['pid'] in listed]
        if not shared:
            # Not listing a session is the command's choice, not a broken file.
            return 'inconclusive'
        for session in shared:
            if not _session_shape_ok(listed[session['pid']]):
                return 'mismatch'
        for session in shared:
            if listed[session['pid']].get('status') != session.get('status'):
                return 'retry'
        return 'ok'

    def _take_check_result(self):
        with self._lock:
            result, self._agents_result = self._agents_result, None
        if result is None:
            return
        reason, version, outcome = result
        if reason == 'poll':
            # An agents-mode poll that finished after the switch back to files.
            return
        LOG.debug('[Claude] agents --json check (%s): %s', reason, outcome)
        if outcome == 'busy':
            # The widget's usage query was running; ask again once it is done.
            self._checks_after = self.last_scan + BUSY_RETRY_S
            return
        if reason == 'version' and outcome in ('ok', 'inconclusive', 'unsupported'):
            # Readable files with nothing to compare against are still trusted,
            # and asking again every scan would only spawn more processes.
            self.validated_version = version
        elif reason == 'parse' and outcome == 'unsupported':
            # Nothing better to switch to: keep reading whatever files do parse.
            self._parse_recheck_at = self.last_scan + PARSE_RECHECK_S
            LOG.debug('[Claude] agents --json unavailable; staying on session files, asking again in %.0f min',
                      PARSE_RECHECK_S / 60)
        elif outcome in ('mismatch', 'retry') or (reason == 'parse' and outcome != 'ok'):
            self._agents_reason = reason
            self._files_retry_at = self.last_scan
            self._agents_failures = 0
            self._set_mode(AGENTS, 'session files not trusted after %s check' % reason)

    def _files_readable_again(self, now):
        """In agents mode entered for unreadable files, go back once they read."""
        if self._agents_reason != 'parse' or now - self._files_retry_at < FILE_RETRY_S:
            return False
        self._files_retry_at = now
        _, broken = self._read_sessions()
        if self._broken_live(broken):
            return False
        self.parse_failures.clear()
        self.validated_version = None
        self._agents_reason = None
        self._set_mode(FAST, 'session files read cleanly again')
        return True

    def _agents_interval(self):
        if not self._agents_failures:
            return AGENTS_INTERVAL
        return min(AGENTS_BACKOFF_MAX, AGENTS_INTERVAL * 2 ** self._agents_failures)

    def _poll_agents(self, now):
        if self._files_readable_again(now):
            return self._scan_files(now)
        with self._lock:
            result = self._agents_result
            if result is not None and result[0] == 'poll':
                self._agents_result = None
                self._agents_active = result[2]
            due = not self._busy and now - self._agents_at >= self._agents_interval()
            if due:
                self._busy = True
                self._agents_at = now
        if due:
            def job():
                agents, active = None, False
                try:
                    agents = self.agents()
                    if agents == AGENTS_BUSY:
                        # The widget's usage query holds the Claude lock: keep
                        # the last answer and ask at the next interval. Not a
                        # failure, so the backoff stays where it was.
                        active = self._agents_active
                        return
                    if agents is not None and self.processes is not None:
                        parents = self.processes.parents()
                        active = any(_active(a) for a in agents if isinstance(a, dict)
                                     and not (isinstance(a.get('pid'), int) and self._is_own(a['pid'], parents)))
                except Exception:
                    LOG.exception('[Claude] agents --json poll failed')
                    agents = None
                finally:
                    with self._lock:
                        self._agents_result = ('poll', None, active)
                        self._busy = False
                # A failing command is retried later rather than switched off for good.
                if agents is None:
                    if not self._agents_failures:
                        LOG.debug('[Claude] agents --json failed; retrying with backoff')
                    self._agents_failures += 1
                elif self._agents_failures:
                    LOG.debug('[Claude] agents --json works again after %d failures', self._agents_failures)
                    self._agents_failures = 0
            self.spawn(job)
        return self._agents_active
