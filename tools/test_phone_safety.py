"""Regression checks; all phone operations use an in-memory fake device."""
import hashlib
import gc
import ctypes
import datetime as dt
import sqlite3
import sys
import tempfile
import threading
import unittest
import warnings
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mediaviewer.phone import FolderDevice, WpdDevice, PhoneLibrary
from mediaviewer.library import Library
from mediaviewer.ios_search import ios_basket_manifest
from mediaviewer.phonefind import JournalPhoneFinder, ios_trash_manifest, iphone_photo_pairs
from mediaviewer.journal import Journal
from mediaviewer import wpd


class Connection:
    def __init__(self, mode='success'):
        self.mode = mode
        self.sent = []
        self.hashed = False
        self.rows = {
            'storage': dict(name='Internal Storage', folder=True, size=0),
            'month': dict(name='202603_a', folder=True, size=0),
            'fresh': dict(name='IMG_1.DNG', folder=False, size=30000),
        }

    def children(self, parent):
        if self.sent and self.mode == 'disconnect':
            raise OSError('device disconnected')
        return {'DEVICE': ['storage'], 'storage': ['month'],
                'month': [k for k in self.rows if k not in ('month', 'storage')]}[parent]

    def one_strict(self, oid):
        if self.sent and self.mode == 'property_error':
            raise OSError('cannot read properties')
        return self.rows[oid]

    def properties_strict(self, ids):
        return {oid: self.one_strict(oid) for oid in ids}

    def device_info(self):
        return {'serial': 'different' if self.mode == 'wrong_device' else 'serial1'}

    def identity(self, oid):
        return ('changed' if self.hashed and self.mode == 'identity_changed' else 'stable', 'month')

    def sha1(self, oid, size):
        self.hashed = True
        return 'wrong' if self.mode == 'hash_mismatch' else 'expected'

    def delete(self, ids):
        self.sent.extend(ids)
        if self.mode == 'command_error':
            raise OSError('delete failed')
        if self.mode != 'remains':
            del self.rows[ids[0]]
        if self.mode == 'renumbered':
            self.rows['new-id'] = dict(name='IMG_1.DNG', folder=False, size=30000)
        if self.mode == 'reused':
            self.rows[ids[0]] = dict(name='OTHER.DNG', folder=False, size=30000)
        if self.mode == 'original_revealed':
            self.rows['original'] = dict(name='IMG_1.PNG', folder=False, size=45000)

    def reopen(self):
        return Connection() if self.mode == 'returns_on_reopen' else self


REL = 'Internal Storage/202603_a/IMG_1.DNG'
EDITED_REL = 'Internal Storage/202603_a/IMG_E1.JPG'
ORIGINAL_REL = 'Internal Storage/202603_a/IMG_1.PNG'


class IOSCheckManifestTests(unittest.TestCase):
    def test_builds_basket_manifest_from_current_marked_files(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / 'renamed-1.png'
            exif = Image.Exif()
            exif[0x8769] = {36867: '2026:03:01 16:31:43', 36881: '+05:30'}
            Image.new('RGB', (32, 32)).save(path, exif=exif)
            expected_sha1 = Library._sha1(path)
            (root / 'renamed-2.png').write_bytes(b'keep this')

            def connect():
                conn = sqlite3.connect(root / 'test.db')
                conn.row_factory = sqlite3.Row
                return conn

            library = SimpleNamespace(connect=connect, local_path=lambda rel: root / rel, _sha1=Library._sha1,
                                      trash_selection=lambda: {'ids': [1], 'token': 'basket'})
            with closing(library.connect()) as conn, conn:
                conn.execute('CREATE TABLE media(id, path, status, size, mtime, ts, ts_source, sha1, parent_id)')
                for mid, status in ((1, 2), (2, 1)):
                    path = root / f'renamed-{mid}.png'
                    conn.execute('''INSERT INTO media(id, path, status, size, mtime, ts, ts_source, sha1)
                                    VALUES(?, ?, ?, ?, ?, ?, 'exif', ?)''',
                                 (mid, path.name, status, path.stat().st_size, path.stat().st_mtime,
                                  dt.datetime(2026, 3, 1, 16, 31, 43, tzinfo=dt.UTC).timestamp(), '0' * 40))
            result = ios_trash_manifest(library, [1])
            self.assertEqual(result['format'], 'mediaviewer-ios-basket-v2')
            self.assertEqual(result['windows'], [{
                'from': '2026-03-01T07:01:00Z', 'to': '2026-03-01T15:01:00Z', 'kind': 'image',
                'captures': [{'filenames': ['renamed-1.png'], 'sha1': [expected_sha1],
                              'size': (root / 'renamed-1.png').stat().st_size}],
            }])
            self.assertEqual(result['search'][0]['digests'], expected_sha1)
            self.assertEqual(len(result['search'][0]['stages']), 4)
            first_query, = result['search'][0]['stages'][0]['queries']
            self.assertEqual(('2026-03-01T11:00:00Z', '2026-03-01T11:02:00Z'),
                             (first_query['from'], first_query['to']))
            from mediaviewer.app import IOSDeletionList

            self.assertEqual(IOSDeletionList.model_validate(result).model_dump(by_alias=True, exclude_none=True), result)
            fast = ios_trash_manifest(library, [1], include_sizes=True)
            self.assertEqual(f"|{(root / 'renamed-1.png').stat().st_size}|", fast.pop('fastSizes'))
            self.assertEqual(result, fast)
            with self.assertRaises(RuntimeError):
                ios_trash_manifest(library, [1, 2])
            (root / 'renamed-1.png').write_bytes(b'file changed after indexing')
            with self.assertRaises(RuntimeError):
                ios_trash_manifest(library, [1])

    def test_progressive_search_reuses_ranges_and_can_stop_before_expansion(self):
        captures = [{'filenames': [f'renamed-{index}.png'], 'sha1': [letter * 40]}
                    for index, letter in enumerate('abcde')]
        early, late, cached, ambiguous, outside = (capture['sha1'][0] for capture in captures)
        day = dt.date(2026, 3, 1)
        next_day = day + dt.timedelta(days=1)
        capture_time = int(dt.datetime.combine(day, dt.time(15, 11, 12), tzinfo=dt.UTC).timestamp())
        capture_minute = capture_time - 12
        later_noon = int(dt.datetime.combine(next_day, dt.time(12)).timestamp())
        manifest = ios_basket_manifest(zip(captures, [day, next_day, next_day, day, day]),
                                       {early: capture_time, cached: capture_time + 120,
                                        ambiguous: capture_time, outside: capture_time - 4 * 3600})
        group, = manifest['search']
        stages = group['stages']
        self.assertNotIn(late, {target['sha1'] for target in stages[0]['targets']})
        self.assertEqual('final', stages[-1]['pass'])
        for stage, radius in zip(stages, (60, 3600, 2 * 3600, 4 * 3600), strict=True):
            target = next(target for target in stage['targets'] if target['sha1'] == early)
            ranges = [q for q in stage['queries'] if q['id'] in target['ranges'].split('|')]
            self.assertEqual(capture_minute - radius, dt.datetime.fromisoformat(ranges[0]['from']).timestamp())
            self.assertEqual(capture_minute + radius, dt.datetime.fromisoformat(ranges[-1]['to']).timestamp())

        # A match for one target can be cached while probing another target's first window.
        photos = [(capture_time, early), (capture_time + 2, '0' * 40), (capture_time + 1, cached),
                  (capture_time, ambiguous), (capture_time + 1, ambiguous),
                  (capture_time + 3, outside), (later_noon + 3 * 3600, late)]
        pending = set(group['digests'].split('|'))
        queried = set()
        read_indices = []
        hits = []
        result = {}
        for stage, search_pass in enumerate(stages):
            for query in search_pass['queries']:
                range_id = query['id']
                if range_id in queried or pending.isdisjoint(query['needed'].split('|')):
                    continue
                queried.add(range_id)
                lower, upper = (dt.datetime.fromisoformat(query[key]).timestamp() for key in ('from', 'to'))
                for index, (taken, digest) in enumerate(photos):
                    if lower <= taken < upper:
                        read_indices.append(index)
                        if digest in pending:
                            hits.append((range_id, digest))
            for target in search_pass['targets']:
                digest = target['sha1']
                if digest in pending:
                    count = sum(sha == digest and range_id in target['ranges'].split('|') for range_id, sha in hits)
                    if count:
                        result[digest] = (stage, count)
                        pending.remove(digest)
        self.assertEqual({early: (0, 1), cached: (1, 1), ambiguous: (0, 2), late: (3, 1)}, result)
        self.assertEqual(sorted(read_indices), list(range(len(photos))))

    def test_exports_selected_pair_with_verified_hashes_without_touching_device(self):
        root = SimpleNamespace(title='Photos', journal=SimpleNamespace(fingerprints=lambda: []))
        finder = JournalPhoneFinder(root, None)
        finder._set(phase='done')
        finder.rows = [dict(id=1, ts=1772323200, ts_source='exif'), dict(id=2), dict(id=3)]
        finder.found = {1: EDITED_REL, 2: ORIGINAL_REL, 3: REL}
        finder.extra = {1: [ORIGINAL_REL], 2: [EDITED_REL]}
        finder.verified_hashes = {1: 'a' * 40, 2: 'b' * 40, 3: 'c' * 40}

        check = finder.ios_manifest([1])
        self.assertEqual(check, {
            'format': 'mediaviewer-ios-check-v1',
            'captures': [{'filenames': ['IMG_1.PNG', 'IMG_E1.JPG'],
                          'sha1': ['a' * 40, 'b' * 40]}],
        })
        self.assertEqual(finder.ios_manifest([1, 2, 3], for_deletion=True), {
            'format': 'mediaviewer-ios-delete-v3', 'windows': [
                {'from': '2026-02-21T00:00:00Z', 'to': '2026-03-04T00:00:00Z', 'captures': check['captures']},
                {'from': '', 'to': '', 'captures': [{'filenames': ['IMG_1.DNG'], 'sha1': ['c' * 40]}]},
            ],
        })
        del finder.verified_hashes[2]
        self.assertEqual(finder.ios_manifest([1])['captures'][0]['sha1'], ['a' * 40])
        with self.assertRaises(RuntimeError):
            finder.ios_manifest([2], for_deletion=True)


def device(rel=REL):
    d = WpdDevice.__new__(WpdDevice)
    d._ids = {rel: ('stale-id', 30000, 'old-parent')}
    d._lock = threading.Lock()
    d.device_id = 'fake'
    d.name = 'test phone'
    d.serial = 'serial1'
    d.broken = False
    return d


class PhoneSafetyTests(unittest.TestCase):
    def test_enumeration_hresult_error_is_not_an_empty_directory(self):
        c = wpd.Connection.__new__(wpd.Connection)
        enum = SimpleNamespace(**{'_IEnumPortableDeviceObjectIDs__com_Next': lambda *args: -2147467259})
        c.content = SimpleNamespace(EnumObjects=lambda *args: enum)
        with self.assertRaises(RuntimeError):
            c.children('month')

    def test_strict_property_error_propagates(self):
        c = wpd.Connection.__new__(wpd.Connection)
        c.keys = None
        def fail(*args):
            raise OSError('offline')
        c.props = SimpleNamespace(GetValues=fail)
        with self.assertRaises(OSError):
            c.one_strict('fresh')

    def test_driver_delete_result_requires_success_for_every_object(self):
        def result_collection(codes):
            def count(pointer):
                ctypes.cast(pointer, ctypes.POINTER(ctypes.c_ulong)).contents.value = len(codes)
                return 0

            def get(index, pointer):
                value = ctypes.cast(pointer, ctypes.POINTER(wpd.port.tag_inner_PROPVARIANT)).contents
                value.vt = 10
                wpd._union(value).scode = codes[index]
                return 0

            return SimpleNamespace(**{'_IPortableDevicePropVariantCollection__com_GetCount': count,
                                      '_IPortableDevicePropVariantCollection__com_GetAt': get})

        wpd._check_delete_result(0, result_collection([0, 0]), 2)
        with self.assertRaisesRegex(RuntimeError, '80070005'):
            wpd._check_delete_result(1, result_collection([0, -2147024891]), 2)
        with self.assertRaisesRegex(RuntimeError, '00000001'):
            wpd._check_delete_result(1, result_collection([0, 0]), 2)
        with self.assertRaisesRegex(RuntimeError, 'неполный'):
            wpd._check_delete_result(0, result_collection([0]), 2)
        with self.assertRaisesRegex(RuntimeError, 'не вернул'):
            wpd._check_delete_result(0, None, 2)

    def test_no_hash_means_no_deletion(self):
        c = Connection()
        self.assertIsNotNone(device()._delete_one(c, REL, None))
        self.assertFalse(c.sent)

    def test_identity_change_after_hash_means_no_deletion(self):
        c = Connection('identity_changed')
        self.assertIsNotNone(device()._delete_one(c, REL, 'expected'))
        self.assertFalse(c.sent)

    def test_different_phone_means_no_deletion(self):
        c = Connection('wrong_device')
        with patch.object(wpd, 'Connection', return_value=c):
            self.assertIsNotNone(device().delete([REL], {REL: 'expected'})[REL])
        self.assertFalse(c.sent)

    def test_phone_mode_does_not_delete_unverified_main_or_companions(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = PhoneLibrary.__new__(PhoneLibrary)
            lib.root = Path(tmp)
            lib._sizes = {REL: 30000}
            lib.device = device()
            main = dict(id=1, parent_id=None, path=REL, size=30000, sha1=None, match='cloud', match_ref=None)
            child = dict(main, id=2, parent_id=1, path='Internal Storage/202603_a/IMG_1.MOV')
            c = Connection()
            with patch.object(wpd, 'Connection', return_value=c):
                removed, errors, freed = lib._remove([main, child])
            self.assertEqual(removed, [])
            self.assertEqual(freed, 0)
            self.assertEqual(len(errors), 2)
            self.assertFalse(c.sent)

    def test_confirmation_rejects_changed_selection_before_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'photos'
            root.mkdir()
            lib = Library(root, Path(tmp) / 'data')
            old = lib.trash_selection()
            with lib.connect() as c:
                c.execute("INSERT INTO media(path,kind,size,status) VALUES('new.jpg','image',30000,2)")
            with patch.object(lib, '_remove') as remove:
                with self.assertRaises(RuntimeError):
                    lib.empty_trash(expected_ids=old['ids'], expected_token=old['token'])
                remove.assert_not_called()
            c.close()
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", ResourceWarning)
                gc.collect()

    def test_success_uses_fresh_identity(self):
        d, c = device(), Connection()
        self.assertIsNone(d._delete_one(c, REL, 'expected'))
        self.assertEqual(c.sent, ['fresh'])
        self.assertNotIn(REL, d._ids)

    def test_usb_deletes_only_the_selected_edit_even_when_the_original_is_visible(self):
        for original in ('IMG_1.PNG', 'img_o1.heic'):
            with self.subTest(original=original):
                d, c = device(EDITED_REL), Connection()
                c.rows['fresh']['name'] = 'IMG_E1.JPG'
                c.rows['original'] = dict(name=original, folder=False, size=45000)
                c.rows['sidecar'] = dict(name='IMG_1.AAE', folder=False, size=1000)
                self.assertIsNone(d._delete_one(c, EDITED_REL, 'expected'))
                self.assertEqual(c.sent, ['fresh'])
                self.assertIn('original', c.rows)
                self.assertIn('sidecar', c.rows)

    def test_usb_confirms_selected_path_when_original_is_revealed_after_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            d, c = device(EDITED_REL), Connection('original_revealed')
            c.rows['fresh']['name'] = 'IMG_E1.JPG'
            d.journal = Journal(Path(tmp) / 'journal.db')
            with patch.object(wpd, 'Connection', return_value=c):
                self.assertIsNone(d.delete([EDITED_REL], {EDITED_REL: 'expected'})[EDITED_REL])
            self.assertEqual(c.sent, ['fresh'])
            self.assertIn('original', c.rows)
            self.assertEqual(d.journal.phone_history()[0]['status'], 'confirmed')

    def test_pairing_requires_one_original_and_one_edit_from_same_capture(self):
        self.assertEqual(iphone_photo_pairs([(ORIGINAL_REL, 10), (EDITED_REL, 11)]),
                         {ORIGINAL_REL: EDITED_REL, EDITED_REL: ORIGINAL_REL})
        self.assertFalse(iphone_photo_pairs([(ORIGINAL_REL, 10), (EDITED_REL, 30)]))
        self.assertFalse(iphone_photo_pairs([(ORIGINAL_REL, 10), (EDITED_REL, 11),
                                             (ORIGINAL_REL.replace('IMG_', 'IMG_O'), None)]))

    def test_phone_library_shows_the_edit_and_original_independently(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'phone'
            root.mkdir()
            Image.new('RGB', (32, 32)).save(root / 'IMG_1.PNG')
            Image.new('RGB', (32, 32), 'red').save(root / 'IMG_E1.JPG')
            fake = FolderDevice(root)
            files = [(rel, size, mtime, 12345678) for rel, size, mtime, _ in fake.list_files()]
            lib = PhoneLibrary(fake, Path(tmp) / 'data')
            with closing(lib.connect()) as db, db:
                db.execute("INSERT INTO media(id,path,kind,ext) VALUES(1,'IMG_E1.JPG','image','.jpg')")
                db.execute("INSERT INTO media(path,kind,ext,parent_id) VALUES('IMG_1.PNG','image','.png',1)")
            with patch.object(fake, 'list_files', return_value=files):
                lib._scan()
            items = lib.list_items()
            self.assertEqual({item['p'] for item in items}, {'IMG_1.PNG', 'IMG_E1.JPG'})
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', ResourceWarning)
                gc.collect()

    def test_phone_journal_usb_deletes_only_the_selected_path(self):
        from fastapi.testclient import TestClient
        from mediaviewer import app as app_module

        with tempfile.TemporaryDirectory() as tmp:
            d, c = device(EDITED_REL), Connection()
            c.rows['fresh']['name'] = 'IMG_E1.JPG'
            c.rows['original'] = dict(name='IMG_1.PNG', folder=False, size=45000)
            journal = Journal(Path(tmp) / 'journal.db')
            lib = SimpleNamespace(title='Photos', journal=journal)
            finder = JournalPhoneFinder(lib, Path(tmp))
            finder.device = d
            finder.rows = [dict(id=1, name='Edit', size=30000, sha1='expected'),
                           dict(id=2, name='Original', size=45000, sha1='also verified')]
            finder.found = {1: EDITED_REL, 2: ORIGINAL_REL}
            finder.extra = {1: [ORIGINAL_REL], 2: [EDITED_REL]}
            finder._set(phase='done')
            with (patch.object(app_module, '_lib', lib), patch.object(app_module, '_journal_finder', finder),
                  patch.object(wpd, 'Connection', return_value=c), TestClient(app_module.app) as client):
                response = client.post('/api/phone-journal/delete', json={'ids': [1], 'token': finder.token})
                self.assertEqual(response.status_code, 200, response.text)
                finder._thread.join(timeout=3)
                self.assertFalse(finder.running)
            self.assertEqual(c.sent, ['fresh'])
            self.assertIn('original', c.rows)
            self.assertEqual({item['id']: item['state'] for item in finder.snapshot()['items']},
                             {1: 'deleted', 2: 'found'})
            self.assertEqual(journal.stats(lib.title)['totals'][0]['files'], 1)

    def test_error_or_remaining_file_is_never_success(self):
        for mode in ('disconnect', 'property_error', 'remains', 'renumbered', 'command_error'):
            with self.subTest(mode=mode):
                d, c = device(), Connection(mode)
                self.assertIsNotNone(d._delete_one(c, REL, 'expected'))
                self.assertTrue(d.broken)
                self.assertIn(REL, d._ids)
                self.assertIsNotNone(d._delete_one(c, REL, 'expected'))
                self.assertEqual(len(c.sent), 1)

    def test_reused_object_id_does_not_confuse_confirmation(self):
        self.assertIsNone(device()._delete_one(Connection('reused'), REL, 'expected'))

    def test_file_missing_only_in_write_session_is_unconfirmed(self):
        d, c = device(), Connection('returns_on_reopen')
        error = d._delete_one(c, REL, 'expected')
        self.assertNotIn('fresh', c.rows)
        self.assertIn('файл всё ещё находится на телефоне', error)
        self.assertTrue(d.broken)

    def test_hash_mismatch_cannot_delete(self):
        c = Connection('hash_mismatch')
        self.assertIsNotNone(device()._delete_one(c, REL, 'expected'))
        self.assertFalse(c.sent)

    def test_missing_parent_is_not_absence_confirmation(self):
        c = Connection()
        c.rows['month']['name'] = 'different'
        d = device()
        self.assertIsNotNone(d._delete_one(c, REL, 'expected'))
        self.assertFalse(c.sent)

    def test_already_missing_is_not_counted_as_deleted(self):
        c = Connection()
        del c.rows['fresh']
        self.assertIsNotNone(device()._delete_one(c, REL, 'expected'))
        self.assertFalse(c.sent)

    def test_attempts_are_persisted_with_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = device()
            d.journal = Journal(Path(tmp) / 'journal.db')
            with patch.object(wpd, 'Connection', return_value=Connection('disconnect')):
                self.assertIsNotNone(d.delete([REL], {REL: 'expected'})[REL])
            row = d.journal.phone_history()[0]
            self.assertEqual(row['status'], 'unconfirmed')
            self.assertIn('disconnected', row['error'])
            self.assertEqual(row['path'], REL)
            self.assertEqual(row['sha1'], 'expected')

    def test_success_and_unfinished_attempt_are_distinct(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = device()
            d.journal = Journal(Path(tmp) / 'journal.db')
            with patch.object(wpd, 'Connection', return_value=Connection()):
                self.assertIsNone(d.delete([REL], {REL: 'expected'})[REL])
            self.assertEqual(d.journal.phone_history()[0]['status'], 'confirmed')
            d.journal.begin_phone_delete('phone', 'pending-file', 'hash')
            self.assertEqual(d.journal.phone_history()[0]['status'], 'pending')

    def test_connection_failure_is_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = device()
            d.journal = Journal(Path(tmp) / 'journal.db')
            with patch.object(wpd, 'Connection', side_effect=OSError('offline')):
                self.assertIsNotNone(d.delete([REL])[REL])
            self.assertEqual(d.journal.phone_history()[0]['status'], 'unconfirmed')

    def test_journal_search_filters_source_date_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'journal.db')
            base = dict(name='2026-03-29 12-00-00.DNG', path='a', source='folder', sha1='expected', size=30000, ts=1774785600, ts_source='exif')
            journal.record([base, base, dict(base, source='other', sha1='other'),
                            dict(base, name='2026-03-30 12-00-00.DNG', sha1='next'), dict(base, sha1=None)])
            lib = SimpleNamespace(journal=journal, title='folder', status={'version': 0})
            finder = JournalPhoneFinder(lib, Path(tmp), '2026-03-29')
            self.assertEqual(len(finder.rows), 1)
            self.assertEqual(finder.skipped, 1)
            self.assertFalse(finder._search_by_date())
            with self.assertRaises(RuntimeError):
                finder.delete_selected([finder.rows[0]['id']])
            finder.status['phase'] = 'error'
            self.assertEqual(finder.snapshot()['items'][0]['state'], 'unchecked')

    def test_latest_journal_scope_keeps_the_whole_batch_for_current_folder(self):
        from fastapi.testclient import TestClient
        from mediaviewer import app as app_module

        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'journal.db')
            first = dict(name='2026-03-29 12-00-00.PNG', path='first', source='folder', sha1='first', size=30000)
            second = dict(first, name='2026-02-01 09-00-00.PNG', path='second', sha1='second')
            missing = dict(first, path='missing', sha1=None)
            with patch('mediaviewer.journal.time.time', side_effect=[1000, 1001, 1002]):
                journal.record([dict(first, path='older', sha1='older')])
                journal.record([first, second, missing])
                journal.record([dict(first, source='other', path='other', sha1='other')])
            lib = SimpleNamespace(kind='folder', title='folder', journal=journal, finder=None, status={'version': 0})
            with (patch.object(app_module, '_lib', lib), patch.object(app_module, '_journal_finder', None),
                  patch.object(JournalPhoneFinder, 'start') as start, TestClient(app_module.app) as client):
                invalid = client.post('/api/phone-journal/search', json={'latest': True, 'date': '2026-03-29'})
                self.assertEqual(invalid.status_code, 400)
                start.assert_not_called()
                response = client.post('/api/phone-journal/search', json={'latest': True})
                self.assertEqual(response.status_code, 200, response.text)
                start.assert_called_once()
                snapshot = client.get('/api/phone-journal').json()
            self.assertEqual(snapshot['status']['journal_scope'], 'latest')
            self.assertEqual(snapshot['status']['deletion_batch_at'], 1001)
            self.assertEqual(snapshot['status']['deletion_batch_files'], 3)
            self.assertEqual(snapshot['status']['skipped'], 1)
            self.assertEqual([r['name'] for r in snapshot['items']], [first['name'], second['name']])

    def test_latest_journal_scope_without_records_never_searches_phone(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp) / 'journal.db')
            lib = SimpleNamespace(title='new folder', journal=journal, status={'version': 0})
            finder = JournalPhoneFinder(lib, Path(tmp), latest=True)
            with patch.object(WpdDevice, 'list_devices') as devices:
                finder._run()
            devices.assert_not_called()
            self.assertEqual(finder.status['phase'], 'done')
            self.assertEqual(finder.status['deletion_batch_files'], 0)
            self.assertIn('нет записей', finder.status['message'])


if __name__ == '__main__':
    unittest.main()
