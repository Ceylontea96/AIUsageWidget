import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import urllib.response
import zipfile
from email.message import Message
from pathlib import Path
from unittest.mock import patch

import updater as u


def zip_bytes(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buffer.getvalue()


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class IsolatedTemp:
    """Point tempfile at a scratch folder so cleanup never touches the real one."""

    def __enter__(self):
        self.directory = tempfile.TemporaryDirectory()
        self.previous = tempfile.tempdir
        tempfile.tempdir = self.directory.name
        return Path(self.directory.name)

    def __exit__(self, *exc):
        tempfile.tempdir = self.previous
        self.directory.cleanup()


def write(root, files):
    for name, text in files.items():
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')


DIGEST = 'a' * 64


def package(files):
    """`files` with the list every release carries, which names itself too."""
    return {**files, u.MANIFEST: json.dumps({'version': '9.0.0', 'files': sorted([*files, u.MANIFEST])})}


def contents(root):
    return {p.relative_to(root).as_posix(): p.read_text(encoding='utf-8') for p in Path(root).rglob('*') if p.is_file()}


class UpdaterTests(unittest.TestCase):
    def test_check_every_is_thirty_minutes(self):
        self.assertEqual(u.CHECK_EVERY, 30 * 60)

    def test_version_compare(self):
        self.assertTrue(u.is_newer('3.1.1', '3.1.0'))
        self.assertFalse(u.is_newer('3.1.0', '3.1.0'))
        self.assertFalse(u.is_newer('3.0.9', '3.1.0'))
        self.assertEqual(u.parse_version('3.1'), (3, 1, 0))

    def test_feed_url_ignores_comments(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'feed_url.txt'
            path.write_text('# comment\nhttps://example.com/latest.json\n', encoding='utf-8')
            self.assertEqual(u.load_feed_url(directory), 'https://example.com/latest.json')
            path.write_text('# only comment\n', encoding='utf-8')
            self.assertEqual(u.load_feed_url(directory), '')

    def test_pending_update_requires_newer_https_zip(self):
        feed = 'https://example.com/latest.json'
        offer = lambda version, **fields: {'version': version, 'sha256': DIGEST, **fields}
        self.assertIsNone(u.pending_update(offer('9.0.0')))
        self.assertIsNone(u.pending_update(offer('0.0.1', zip='https://example.com/a.zip'), local='3.1.0'))
        got = u.pending_update(offer('9.0.0'), feed=feed)
        self.assertEqual(got['zip'], 'https://example.com/AIUsageWidget.zip')
        self.assertIsNone(u.pending_update(offer('9.0.0', zip='http://example.com/a.zip')))

    def test_safe_extract_skips_zip_slip(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / 'a.zip'
            dest = Path(directory) / 'out'
            with zipfile.ZipFile(archive, 'w') as zf:
                zf.writestr('usage_widget.py', 'ok')
                zf.writestr('../escape.py', 'bad')
            u.safe_extract(archive, dest)
            self.assertTrue((dest / 'usage_widget.py').is_file())
            self.assertFalse((Path(directory) / 'escape.py').is_file())

    def test_fetch_latest_rejects_non_https(self):
        with self.assertRaises(u.FeedError):
            u.fetch_latest('http://example.com/latest.json')

    def test_a_failed_check_is_not_the_same_as_no_newer_version(self):
        def check(answer):
            with patch.object(u, '_open', side_effect=answer if isinstance(answer, Exception) else None,
                              return_value=None if isinstance(answer, Exception) else FakeResponse(answer)):
                return u.fetch_latest('https://example.com/latest.json')
        feed = lambda **fields: json.dumps(fields).encode()
        self.assertIsNone(check(feed(version=u.APP_VERSION)))
        self.assertIsNone(check(feed(version='0.0.1')))
        self.assertEqual(check(feed(version='99.0.0', sha256=DIGEST))['version'], '99.0.0')
        for answer in (OSError('offline'), b'', b'<html>', b'[]', feed(notes=[]),
                       feed(version='99.0.0', sha256=DIGEST, zip='http://example.com/a.zip'),
                       feed(version='99.0.0')):
            with self.subTest(answer=answer), self.assertRaises(u.FeedError):
                check(answer)
        # Neither "up to date" nor something to install.
        for version in ('oops', 'v', '9oops.0.0', '9.0.0-beta', '9.0', '9.0.0.1', '٩.0.0', 9):
            with self.subTest(version=version), self.assertRaises(u.FeedError):
                check(feed(version=version, sha256=DIGEST))

    def test_this_version_is_one_every_widget_accepts(self):
        self.assertRegex(u.APP_VERSION, f'^(?:{u.VERSION_FORMAT.pattern})$')

    def test_a_name_without_a_file_is_not_an_archive_member(self):
        for name in ('', '.', './'):
            with self.subTest(name=name):
                self.assertIsNone(u._relative_name(name))

    def test_update_confirm_text_lists_short_notes(self):
        text = u.update_confirm_text({
            'version': '9.9.9',
            'notes': '체크표시를 흰색으로 바꿈 / 초록 `↑ 업데이트` 배지',
        })
        self.assertIn('새 버전 9.9.9', text)
        self.assertIn('· 체크표시를 흰색으로 바꿈', text)
        self.assertIn('· 초록 ↑ 업데이트 배지', text)
        self.assertTrue(text.endswith('이 파일을 받고 위젯을 다시 시작할까요?'))
        self.assertEqual(u.note_lines('a / b / c / d'), ['a', 'b', 'c'])
        self.assertNotIn('·', u.update_confirm_text({'version': '1.0.0'}))

    def test_long_changelog_items_show_only_their_summary(self):
        # What 3.12.0's feed carried: whole changelog items, details and all.
        notes = ('사용 중 막대와 칩 위를 지나는 빛이 더 부드럽게 흐릅니다. 초당 30번 그리던 것을 60번 그려, '
                 '한 번에 최대 12px씩 건너뛰던 빛이 6px씩 움직입니다. / Cursor를 쓰는 동안의 사용량 조회 '
                 '간격을 2초에서 5초로 늘렸습니다. Cursor는 공개 사용량 API가 없어 / Claude 사용 감지를 '
                 '가볍게 했습니다. 이 PC에서 한 번 확인하는 비용이 약 1.4ms에서 0.7ms로 줄었습니다.')
        self.assertEqual(u.note_lines(notes), [
            '사용 중 막대와 칩 위를 지나는 빛이 더 부드럽게 흐릅니다.',
            'Cursor를 쓰는 동안의 사용량 조회 간격을 2초에서 5초로 늘렸습니다.',
            'Claude 사용 감지를 가볍게 했습니다.',
        ])

    def test_a_sentence_ends_only_before_a_space(self):
        self.assertEqual(u.first_sentence('3.11.10에서 약 1.4ms 걸리던 조회를 고쳤습니다. 자세한 설명'),
                         '3.11.10에서 약 1.4ms 걸리던 조회를 고쳤습니다.')
        self.assertEqual(u.first_sentence('마침표가 없는 짧은 안내'), '마침표가 없는 짧은 안내')

    def test_an_overlong_summary_is_cut_to_one_line(self):
        line = u.first_sentence('가' * 200 + '.')
        self.assertEqual(len(line), u.NOTE_CHARS)
        self.assertTrue(line.endswith('…'))

    def test_launch_after_update_prefers_exe(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            self.assertEqual(u.launch_after_update(target).name, 'start_usage_widget.vbs')
            (target / u.LAUNCHER_EXE).write_bytes(b'MZ')
            self.assertEqual(u.launch_after_update(target).name, u.LAUNCHER_EXE)


class FeedTrustTests(unittest.TestCase):
    FEED = 'https://github.com/Owner/Repo/releases/latest/download/latest.json'

    def test_archive_must_come_from_the_feed_repository(self):
        same = 'https://github.com/owner/repo/releases/download/v9.0.0/AIUsageWidget.zip'
        other_repo = 'https://github.com/owner/fork/releases/download/v9.0.0/AIUsageWidget.zip'
        other_host = 'https://example.com/AIUsageWidget.zip'
        offer = lambda url: u.pending_update({'version': '9.0.0', 'zip': url, 'sha256': DIGEST}, feed=self.FEED)
        self.assertEqual(offer(same)['zip'], same)
        self.assertIsNone(offer(other_repo))
        self.assertIsNone(offer(other_host))

    def test_checksum_is_passed_on_and_missing_or_malformed_ones_rejected(self):
        digest = 'A' * 64
        got = u.pending_update({'version': '9.0.0', 'sha256': digest}, feed=self.FEED)
        self.assertEqual(got['sha256'], digest.lower())
        self.assertIsNone(u.pending_update({'version': '9.0.0'}, feed=self.FEED))
        self.assertIsNone(u.pending_update({'version': '9.0.0', 'sha256': 'abc'}, feed=self.FEED))

    def fetch(self, hops):
        """Open the feed's address where each address in `hops` redirects to the next one."""
        asked = []

        def answer(handler, req):
            asked.append(req.full_url)
            step = hops.index(req.full_url) + 1
            headers = Message()
            if step < len(hops):
                headers['Location'] = hops[step]
            response = urllib.response.addinfourl(io.BytesIO(b'file'), headers, req.full_url, 302 if step < len(hops) else 200)
            response.msg = ''
            return response

        with patch.object(urllib.request.HTTPSHandler, 'https_open', answer), \
                patch.object(urllib.request.HTTPHandler, 'http_open', answer):
            try:
                with u._open(hops[0], 5) as response:
                    return response.read(), asked
            except urllib.error.HTTPError as exc:
                exc.close()
                return None, asked

    def test_redirects_may_change_the_host_but_not_leave_https(self):
        # The first is how GitHub really serves a release file.
        github = [self.FEED, 'https://github.com/Owner/Repo/releases/download/v9.0.0/latest.json',
                  'https://release-assets.example.com/latest.json']
        self.assertEqual(self.fetch(github), (b'file', github))
        plain = [self.FEED, 'http://example.com/latest.json']
        self.assertEqual(self.fetch(plain), (None, [self.FEED]))


class DownloadTests(unittest.TestCase):
    def download(self, payload, sha256=None):
        with patch.object(u, '_open', return_value=FakeResponse(payload)):
            return u.download_and_stage('https://example.com/AIUsageWidget.zip',
                                        sha256=hashlib.sha256(payload).hexdigest() if sha256 is None else sha256)

    def test_matching_checksum_is_staged(self):
        with IsolatedTemp():
            staged = self.download(zip_bytes(package({'usage_widget.py': 'ok'})))
            self.assertEqual((staged / 'usage_widget.py').read_text(), 'ok')

    def test_an_incomplete_package_is_refused_before_the_widget_ends(self):
        whole = package({'usage_widget.py': 'ok', 'runtime.py': 'ok'})
        for missing in whole:
            with self.subTest(missing=missing), IsolatedTemp() as temp:
                with self.assertRaisesRegex(RuntimeError, '업데이트 파일'):
                    self.download(zip_bytes({name: text for name, text in whole.items() if name != missing}))
                self.assertEqual(list(temp.iterdir()), [])

    def test_wrong_checksum_is_refused_and_cleaned_up(self):
        payload = zip_bytes({'usage_widget.py': 'ok'})
        with IsolatedTemp() as temp:
            for digest in ('0' * 64, ''):
                with self.assertRaisesRegex(RuntimeError, '배포된 파일과 다릅니다'):
                    self.download(payload, sha256=digest)
            self.assertEqual(list(temp.glob(u.STAGE_PREFIX + '*')), [])

    def test_broken_archive_is_explained(self):
        with IsolatedTemp():
            with self.assertRaisesRegex(RuntimeError, '손상'):
                self.download(b'not a zip')

    def test_unpacked_size_is_limited(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / 'big.zip'
            with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zf:
                zf.writestr('usage_widget.py', 'x' * 5000)
            with self.assertRaisesRegex(RuntimeError, '너무 큽니다'):
                u.safe_extract(archive, Path(directory) / 'out', limit=1000)


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.root = Path(self._dir.name)
        self.source, self.target, self.backup = (self.root / name for name in ('source', 'target', 'backup'))
        for path in (self.source, self.target, self.backup):
            path.mkdir()

    def tearDown(self):
        self._dir.cleanup()

    def test_overwrites_adds_and_removes_only_obsolete_package_files(self):
        write(self.target, {'usage_widget.py': 'old', 'gone.py': 'old', 'mine.txt': 'user file',
                            u.MANIFEST: json.dumps({'files': ['usage_widget.py', 'gone.py']})})
        write(self.source, package({'usage_widget.py': 'new', 'assets/icons/new.png': 'png'}))
        removed = u.apply_update(self.source, self.target, self.backup)
        self.assertEqual(removed, 1)
        self.assertEqual((self.target / 'usage_widget.py').read_text(), 'new')
        self.assertEqual((self.target / 'assets/icons/new.png').read_text(), 'png')
        self.assertFalse((self.target / 'gone.py').exists())
        # Never listed by a package, so never ours to remove.
        self.assertEqual((self.target / 'mine.txt').read_text(), 'user file')
        written = json.loads((self.target / u.MANIFEST).read_text())['files']
        self.assertIn('assets/icons/new.png', written)
        self.assertNotIn('gone.py', written)

    def test_the_package_manifest_is_used_but_never_drops_a_shipped_file(self):
        write(self.target, {'kept.py': 'old', u.MANIFEST: json.dumps({'files': ['kept.py']})})
        write(self.source, {'usage_widget.py': 'new', 'kept.py': 'new',
                            u.MANIFEST: json.dumps({'files': ['usage_widget.py']})})
        self.assertEqual(u.apply_update(self.source, self.target, self.backup), 0)
        self.assertEqual((self.target / 'kept.py').read_text(), 'new')

    def test_manifest_cannot_reach_outside_the_install(self):
        outside = self.root / 'outside.py'
        outside.write_text('keep')
        write(self.target, {u.MANIFEST: json.dumps({'files': ['../outside.py', str(outside)]})})
        write(self.source, package({'usage_widget.py': 'new'}))
        u.apply_update(self.source, self.target, self.backup)
        self.assertEqual(outside.read_text(), 'keep')

    def test_an_incomplete_package_changes_nothing(self):
        installed = package({'usage_widget.py': 'old', 'runtime.py': 'old'})
        whole = package({'usage_widget.py': 'new', 'runtime.py': 'new'})
        broken = {'nothing at all': None, 'an empty folder': {},
                  'a list without files': {**whole, u.MANIFEST: '{"files": []}'},
                  'a damaged list': {**whole, u.MANIFEST: '{"files": ['},
                  'a list without the widget': {**whole, u.MANIFEST: '{"files": ["runtime.py"]}'}}
        broken.update({f'no {gone}': {name: text for name, text in whole.items() if name != gone} for gone in whole})
        write(self.target, installed)
        with IsolatedTemp() as temp:
            keep = temp / (u.BACKUP_PREFIX + 'earlier')
            write(keep, {u.BACKUP_OWNER: str(self.target.resolve()), 'runtime.py': 'original'})
            for number, (name, files) in enumerate(broken.items()):
                source = self.root / f'staged-{number}'
                if files is not None:
                    source.mkdir()
                    write(source, files)
                with self.subTest(name):
                    self.assertFalse(u.run_apply(self.target, source, 1, None, pause=0,
                                                 wait=lambda pid: True, launch=lambda folder: None))
                    self.assertEqual(contents(self.target), installed)
                    self.assertTrue((keep / 'runtime.py').is_file(), 'originals of an earlier failure stay')

    def test_a_package_that_disappears_while_it_is_copied_is_rolled_back(self):
        installed = package({'a.py': 'old', 'gone.py': 'old', 'usage_widget.py': 'old'})
        write(self.target, installed)
        write(self.source, package({'a.py': 'new', 'usage_widget.py': 'new'}))
        real = os.replace

        def replace(src, dst):
            real(src, dst)
            (self.source / 'usage_widget.py').unlink(missing_ok=True)

        with patch.object(u.os, 'replace', side_effect=replace), self.assertRaises(FileNotFoundError):
            u.apply_update(self.source, self.target, self.backup)
        self.assertEqual(contents(self.target), installed)

    def test_two_installs_can_update_at_once(self):
        with IsolatedTemp() as temp:
            staged, folders = [], []
            for name in ('a', 'b'):
                staged.append(temp / (u.STAGE_PREFIX + name) / 'files')
                write(staged[-1], package({'usage_widget.py': 'new'}))
                folders.append(self.root / name)
                write(folders[-1], package({'usage_widget.py': 'old'}))
            for source, folder in zip(staged, folders):
                self.assertTrue(u.run_apply(folder, source, 1, None, pause=0,
                                            wait=lambda pid: True, launch=lambda target: None))
                self.assertFalse(source.parent.exists(), 'each removes what it downloaded')
                self.assertEqual((folder / 'usage_widget.py').read_text(), 'new')

    def test_failure_restores_every_file_as_it_was(self):
        write(self.target, {'a.py': 'old a', 'gone.py': 'old',
                            u.MANIFEST: json.dumps({'files': ['a.py', 'gone.py']})})
        (self.target / 'z.py').mkdir()   # the last file cannot be written
        write(self.source, package({'a.py': 'new a', 'b.py': 'new b', 'usage_widget.py': 'new', 'z.py': 'new z'}))
        with self.assertRaises(OSError):
            u.apply_update(self.source, self.target, self.backup)
        self.assertEqual((self.target / 'a.py').read_text(), 'old a')
        self.assertEqual((self.target / 'gone.py').read_text(), 'old')
        self.assertFalse((self.target / 'b.py').exists())
        self.assertEqual(sorted(p.name for p in self.target.iterdir()), sorted(['a.py', 'gone.py', 'z.py', u.MANIFEST]))

    def test_a_locked_file_is_not_reported_as_lost(self):
        write(self.target, {'a.py': 'old a', 'b.py': 'old b'})
        write(self.source, package({'a.py': 'new a', 'b.py': 'new b', 'usage_widget.py': 'new'}))
        real = os.replace

        def replace(src, dst):
            if Path(dst).name == 'b.py':
                raise PermissionError('in use')
            real(src, dst)

        with patch.object(u.os, 'replace', side_effect=replace), self.assertRaises(PermissionError):
            u.apply_update(self.source, self.target, self.backup)
        self.assertEqual({p.name: p.read_text() for p in self.target.iterdir()}, {'a.py': 'old a', 'b.py': 'old b'})

    def test_a_backup_someone_still_needs_outlives_later_attempts(self):
        write(self.source, package({'usage_widget.py': 'new'}))
        run = lambda target: u.run_apply(target, self.source, 1, None, attempts=1, pause=0,
                                         wait=lambda pid: True, launch=lambda folder: None)
        other = self.root / 'other'
        other.mkdir()
        with IsolatedTemp() as temp:
            backups = lambda: len(list(temp.glob(u.BACKUP_PREFIX + '*')))
            with patch.object(u, 'apply_update', side_effect=u.RollbackIncomplete(['a.py'])):
                self.assertFalse(run(self.target))
            with patch.object(u, 'apply_update', side_effect=PermissionError('locked')):
                self.assertFalse(run(self.target))
            self.assertEqual(backups(), 1, 'a later failure keeps it')
            self.assertTrue(run(other))
            self.assertEqual(backups(), 1, 'so does an update of another folder')
            self.assertTrue(run(self.target))
            self.assertEqual(backups(), 0, 'an update that made this folder whole does not need it')

    def test_helper_retries_then_always_restarts_the_widget(self):
        write(self.source, {'usage_widget.py': 'new'})
        launched = []
        with IsolatedTemp() as temp, patch.object(u, 'apply_update', side_effect=PermissionError('locked')) as apply:
            for name, age in (('abandoned', u.STAGE_ABANDONED + 60), ('waiting', 60)):
                staged = temp / (u.STAGE_PREFIX + name)
                staged.mkdir()
                os.utime(staged, (time.time() - age,) * 2)
            applied = u.run_apply(self.target, self.source, 1, None, pause=0,
                                  wait=lambda pid: True, launch=launched.append)
            self.assertFalse(applied)
            self.assertEqual(apply.call_count, u.APPLY_ATTEMPTS)
            self.assertEqual(launched, [self.target])
            self.assertEqual([path.name for path in temp.iterdir()], [u.STAGE_PREFIX + 'waiting'])

    def test_backup_is_kept_when_a_rollback_could_not_finish(self):
        write(self.source, {'usage_widget.py': 'new'})
        with IsolatedTemp() as temp, patch.object(u, 'apply_update', side_effect=u.RollbackIncomplete(['a.py'])):
            u.run_apply(self.target, self.source, 1, None, attempts=1, pause=0,
                        wait=lambda pid: True, launch=lambda target: None)
            self.assertEqual(len(list(temp.glob(u.BACKUP_PREFIX + '*'))), 1)

    def test_start_apply_runs_a_copy_outside_the_install(self):
        with IsolatedTemp() as temp, patch.object(u.subprocess, 'Popen') as popen:
            u.start_apply(self.source, self.target, log=self.root / 'update.log')
            command = popen.call_args.args[0]
            script = temp / u.APPLY_SCRIPT
            self.assertEqual(script.read_bytes(), Path(u.__file__).read_bytes())
            self.assertEqual(command[:4], [sys.executable, '-B', str(script), 'apply'])
            self.assertEqual(command[command.index('--wait-pid') + 1], str(os.getpid()))
            self.assertEqual(command[command.index('--target') + 1], str(self.target))

    def test_helper_script_applies_as_a_standalone_process(self):
        write(self.source, package({'usage_widget.py': 'new'}))
        write(self.target, {'usage_widget.py': 'old'})
        finished = subprocess.Popen([sys.executable, '-c', 'pass'])
        finished.wait()
        log = self.root / 'update.log'
        scratch = self.root / 'tmp'
        scratch.mkdir()
        env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch))
        result = subprocess.run(
            [sys.executable, '-B', u.__file__, 'apply', '--target', str(self.target),
             '--source', str(self.source), '--wait-pid', str(finished.pid), '--log', str(log)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((self.target / 'usage_widget.py').read_text(), 'new')
        self.assertIn('applied', log.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
