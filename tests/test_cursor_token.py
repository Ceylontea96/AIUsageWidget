"""Cursor 3.30+ stores its access token with Electron safeStorage.

Every fixture here is built on the spot with this user's DPAPI and a fresh
random key; no real Cursor data is read.
"""
import base64
import ctypes
import gc
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cursor_token
import providers as p

# A JWT-shaped fake whose payload carries an exp far in the future.
FAKE_JWT = 'e30.' + base64.urlsafe_b64encode(b'{"exp":4102444800}').decode().rstrip('=') + '.sig'


def seal(token, key):
    nonce = os.urandom(12)
    blob = b'v10' + nonce + cursor_token.aes_gcm(key, nonce, token.encode())
    return cursor_token.PREFIX + base64.b64encode(blob).decode()


def write_local_state(path, key):
    sealed = b'DPAPI' + cursor_token.dpapi(key, protect=True)
    path.write_text(json.dumps({'os_crypt': {'encrypted_key': base64.b64encode(sealed).decode()}}),
                    encoding='utf-8')


class AesGcmTests(unittest.TestCase):
    # NIST GCM test case 14: 256-bit zero key, zero IV, one zero block.
    KEY, IV, PLAIN = bytes(32), bytes(12), bytes(16)
    CIPHER = bytes.fromhex('cea7403d4d606b6e074ec5d3baf39d18')
    TAG = bytes.fromhex('d0d1c8a799996bf0265b98b5d48ab919')

    def test_matches_nist_vector(self):
        self.assertEqual(cursor_token.aes_gcm(self.KEY, self.IV, self.PLAIN), self.CIPHER + self.TAG)
        self.assertEqual(cursor_token.aes_gcm(self.KEY, self.IV, self.CIPHER, self.TAG), self.PLAIN)

    def test_wrong_tag_is_refused(self):
        with self.assertRaises(OSError):
            cursor_token.aes_gcm(self.KEY, self.IV, self.CIPHER, bytes(16))

    def test_repeated_calls_make_no_new_ctypes_types(self):
        def structures():
            gc.collect()
            return sum(1 for o in gc.get_objects() if isinstance(o, type)
                       and issubclass(o, ctypes.Structure) and o.__module__ == cursor_token.__name__)
        cursor_token.dpapi(cursor_token.dpapi(b'x', True), False)
        before = structures()
        for _ in range(10):
            cursor_token.aes_gcm(self.KEY, self.IV, self.CIPHER, self.TAG)
            cursor_token.dpapi(cursor_token.dpapi(b'x', True), False)
        self.assertEqual(structures(), before)


class DecodeTokenTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.key = os.urandom(32)
        self.state = Path(self.dir.name) / 'Local State'
        write_local_state(self.state, self.key)

    def test_round_trip(self):
        self.assertEqual(cursor_token.decode_token(seal(FAKE_JWT, self.key), self.state), FAKE_JWT)

    def test_plain_token_passes_through(self):
        self.assertEqual(cursor_token.decode_token(FAKE_JWT, self.state), FAKE_JWT)

    def test_other_key_fails(self):
        with self.assertRaises(OSError):
            cursor_token.decode_token(seal(FAKE_JWT, os.urandom(32)), self.state)

    def test_unknown_blob_version_fails(self):
        value = cursor_token.PREFIX + base64.b64encode(b'v11' + bytes(40)).decode()
        with self.assertRaises(ValueError):
            cursor_token.decode_token(value, self.state)


class CursorAuthTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name) / 'Cursor'
        (root / 'User' / 'globalStorage').mkdir(parents=True)
        self.key = os.urandom(32)
        write_local_state(root / 'Local State', self.key)
        self.db = root / 'User' / 'globalStorage' / 'state.vscdb'
        p._CURSOR_MEM.clear()
        self.addCleanup(p._CURSOR_MEM.clear)
        plan = patch.dict(p._PLAN_MEM, {'name': '', 'until': 0.0, 'login': ''})
        plan.start()
        self.addCleanup(plan.stop)

    def store(self, token):
        con = sqlite3.connect(self.db)
        con.execute('CREATE TABLE IF NOT EXISTS ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)')
        con.executemany('INSERT INTO ItemTable VALUES (?, ?)',
                        [('cursorAuth/accessToken', token), ('cursorAuth/stripeMembershipType', 'pro')])
        con.commit()
        con.close()

    def load(self):
        with patch.dict(os.environ, {'APPDATA': self.dir.name}):
            auth = p.CursorAuth()
            auth.load()
            return auth

    def test_encrypted_token_is_decoded(self):
        self.store(seal(FAKE_JWT, self.key))
        auth = self.load()
        self.assertEqual(auth.access_token, FAKE_JWT)
        self.assertEqual(p.jwt_exp(auth.access_token), 4102444800.0)

    def test_older_plain_token_still_works(self):
        self.store(FAKE_JWT)
        self.assertEqual(self.load().access_token, FAKE_JWT)

    def test_undecodable_token_reports_login(self):
        self.store(seal(FAKE_JWT, os.urandom(32)))
        with self.assertRaisesRegex(RuntimeError, '해독'):
            self.load()

    def test_the_plan_name_follows_the_login(self):
        # Both ways a new login arrives without a new worker process.
        for refused in (True, False):
            with self.subTest(refused=refused):
                p._CURSOR_MEM.clear()
                p._PLAN_MEM.update(name='', until=0.0, login='')
                valid, asked = {'token-a', 'token-b'}, []

                def server(method, url, headers, body):
                    token = headers['Authorization'].removeprefix('Bearer ')
                    asked.append((url.rsplit('/', 1)[1], token))
                    if token not in valid:
                        return 401, {}
                    if url.endswith('GetPlanInfo'):
                        return 200, {'planInfo': {'planName': f'Plan of {token}'}}
                    return 200, {'planUsage': {'autoPercentUsed': 10, 'apiPercentUsed': 10}}

                def read():
                    with patch.dict(os.environ, {'APPDATA': self.dir.name}), patch.object(p, 'http_json', server):
                        return p.fetch_cursor().plan

                self.store('token-a')
                self.assertEqual([read(), read()], ['Plan of token-a'] * 2)
                self.assertEqual(asked.count(('GetPlanInfo', 'token-a')), 1, 'one login asks once')
                self.store('token-b')
                if refused:
                    valid.remove('token-a')
                else:
                    p._CURSOR_MEM['loaded_at'] -= 601
                self.assertEqual(read(), 'Plan of token-b')

    def test_cursor_files_are_left_unchanged(self):
        self.store(seal(FAKE_JWT, self.key))
        files = [self.db, self.db.parent.parent.parent / 'Local State']
        before = [f.read_bytes() for f in files]
        self.load()
        self.assertEqual([f.read_bytes() for f in files], before)


if __name__ == '__main__':
    unittest.main()
