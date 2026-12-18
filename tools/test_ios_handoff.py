"""Exercise the QR handoff using an isolated loopback listener."""

import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen
from unittest.mock import patch

from mediaviewer import ios_handoff
from mediaviewer.ios_search import add_day_catalogs, compact_basket_manifest, ios_basket_manifest
from mediaviewer.journal import Journal
from mediaviewer.library import Library
from tools.build_iphone_check import encode_photo_predicate, validate_control_flow


class IOSHandoffTests(unittest.TestCase):
    def test_compact_basket_finds_by_digest_without_the_old_range_id(self):
        present, duplicate, missing, unrelated = (char * 40 for char in 'abcd')
        files = [(dict(filenames=[f'renamed-{i}.HEIC'], sha1=[digest]), date(2026, 3, 1))
                 for i, digest in enumerate((present, duplicate, missing))]
        noon = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc).timestamp()
        plan = compact_basket_manifest(files, {present: noon, duplicate: noon + 15, missing: noon + 140},
                                       {present: 10, duplicate: 20, missing: 30})
        group, = plan['groups']
        self.assertEqual('2026-03-01T11:59:00Z', group['stages'][0]['slices'][0]['from'])
        all_slices = sorted((bounds for stage in group['stages'][:-1] for bounds in stage['slices']),
                            key=lambda bounds: bounds['from'])
        for left, right in zip(all_slices, all_slices[1:]):
            gap = datetime.fromisoformat(right['from']) - datetime.fromisoformat(left['to'])
            self.assertEqual(timedelta(milliseconds=1), gap)

        with ios_handoff._HandoffServer('127.0.0.1', Path('unused')) as server:
            url = server.publish(plan, 'basket')
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            body = json.dumps({'group': '0', 'stage': '1', 'photos': '4',
                               'sha1': '\n'.join((unrelated, duplicate, present, duplicate))}).encode()
            match = Request(url + '/basket-match', body, {'Content-Type': 'application/json'})
            try:
                with self.assertRaises(HTTPError) as unopened:
                    urlopen(match, timeout=5)
                self.assertEqual(404, unopened.exception.code)
                with urlopen(url + '/manifest', timeout=5) as response:
                    self.assertEqual(plan, json.load(response))
                empty_body = json.dumps({'group': '0', 'stage': '1', 'photos': '0', 'sha1': ''}).encode()
                empty_request = Request(url + '/basket-match', empty_body, {'Content-Type': 'application/json'})
                with urlopen(empty_request, timeout=5) as response:
                    empty_result = json.load(response)
                self.assertEqual({'status': 'ok', 'matched': '0', 'matches': [], 'missingSizes': '|10|20|30|',
                                  'missing': 3, 'ambiguous': 0, 'error': []}, empty_result)
                with urlopen(match, timeout=5) as response:
                    result = json.load(response)
                self.assertEqual('ok', result['status'])
                self.assertEqual('1', result['matched'])
                self.assertEqual([{'index': '3', 'digest': present, 'name': 'renamed-0.HEIC'}], result['matches'])
                self.assertEqual(1, result['ambiguous'])
                self.assertEqual('|30|', result['missingSizes'])
            finally:
                server.shutdown()
                worker.join()

    def test_shortcut_build_rejects_unclosed_otherwise_branch(self):
        def branch(group, mode):
            return {'WFWorkflowActionIdentifier': 'is.workflow.actions.conditional',
                    'WFWorkflowActionParameters': {'GroupingIdentifier': group, 'WFControlFlowMode': mode}}

        actions = [branch('outer', 0), branch('outer', 1), branch('inner', 0), branch('inner', 2)]
        with self.assertRaisesRegex(ValueError, 'unclosed control group'):
            validate_control_flow({'WFWorkflowActions': actions})
        validate_control_flow({'WFWorkflowActions': [*actions, branch('outer', 2)]})

    def test_shortcut_build_keeps_native_date_adjustment(self):
        origin = {'Value': {'Type': 'ActionOutput', 'OutputUUID': 'day-midnight'},
                  'WFSerializationType': 'WFTextTokenAttachment'}
        seconds = {'Value': {'Type': 'ActionOutput', 'OutputUUID': 'numeric-offset'},
                   'WFSerializationType': 'WFTextTokenAttachment'}
        params = {'MediaViewerDateOrigin': origin, 'MediaViewerSeconds': seconds}
        encode_photo_predicate({'WFWorkflowActions': [
            {'WFWorkflowActionIdentifier': 'is.workflow.actions.adjustdate', 'WFWorkflowActionParameters': params},
        ]})
        self.assertEqual(origin['Value'], params['WFDate']['Value']['attachmentsByRange']['{0, 1}'])
        self.assertEqual({'Value': {'Magnitude': seconds['Value'], 'Unit': 'sec'},
                          'WFSerializationType': 'WFQuantityFieldValue'}, params['WFDuration'])
        self.assertEqual({'Value': {'Operation': 'Add', 'Unit': 'Second', 'Value': seconds['Value']},
                          'WFSerializationType': 'WFTimeOffsetValue'}, params['WFAdjustOffsetPicker'])

    def test_basket_handoff_supplies_disjoint_offsets_from_a_utc_midnight(self):
        date_range = {'from': '2024-01-30T23:59:59Z', 'to': '2024-01-31T00:00:02Z'}
        manifest = {'format': 'mediaviewer-ios-basket-probe-v2', 'windows': [date_range.copy()],
                    'search': [{'stages': [{'queries': [date_range.copy()]}]}]}
        with ios_handoff._HandoffServer('127.0.0.1', Path('unused')) as server:
            token = server.publish(manifest).rsplit('/', 1)[-1]
            saved = json.loads(server.lookup(token))
        window, = saved['windows']
        self.assertEqual(window, saved['search'][0]['stages'][0]['queries'][0])
        self.assertEqual('2024-01-30T00:00:00Z', window['utcDay'])
        self.assertEqual(86_399, window['fromDaySecond'])
        self.assertLess(window['throughDaySecond'], 86_402)
        self.assertAlmostEqual(3, window['throughDaySecond'] - window['fromDaySecond'], places=5)

    def test_basket_search_groups_captures_by_minute_and_reuses_queries(self):
        seconds = (19, 20, 21, 26, 27, 29, 59, 60)
        captures = [({'filenames': [f'IMG_{second}.HEIC'], 'sha1': [f'{second:040x}']}, date(2024, 1, 29))
                    for second in seconds]
        minute = datetime(2024, 1, 29, 10, 35, tzinfo=timezone.utc).timestamp()
        times = {f'{second:040x}': minute + second for second in seconds}
        group, = ios_basket_manifest(captures, times)['search']
        stages = group['stages']
        first_queries = stages[0]['queries']
        self.assertEqual('2024-01-29T10:34:00Z', first_queries[0]['from'])
        self.assertEqual('2024-01-29T10:37:00Z', first_queries[-1]['to'])
        self.assertEqual(3, len(first_queries))
        self.assertEqual(1, len({target['ranges'] for target in stages[0]['targets'][:-1]}))

        final_ranges = {query['id']: query for query in stages[-1]['queries']}
        for stage in stages:
            for query in stage['queries']:
                final = final_ranges[query['id']]
                self.assertEqual((final['from'], final['to']), (query['from'], query['to']))
        ordered_ranges = list(final_ranges.values())
        for left, right in zip(ordered_ranges, ordered_ranges[1:]):
            self.assertLessEqual(left['to'], right['from'])
        for stage, expected_seconds in zip(stages, (120, 7200, 14_400, 28_800), strict=True):
            for target in stage['targets']:
                accepted = [final_ranges[index] for index in target['ranges'].split('|')]
                start = datetime.fromisoformat(accepted[0]['from'])
                end = datetime.fromisoformat(accepted[-1]['to'])
                self.assertEqual(expected_seconds, (end - start).total_seconds())

    def test_calendar_catalogs_share_midnight_without_expanding_the_search(self):
        midnight = datetime(2024, 1, 30).astimezone()

        def stamp(minutes):
            return (midnight + timedelta(minutes=minutes)).isoformat()

        first = {'id': '0', 'from': stamp(-2), 'to': stamp(-1)}
        second = {'id': '1', 'from': stamp(-1), 'to': stamp(2)}
        group = {'stages': [{'queries': [second.copy()]}, {'queries': [first, second]}]}
        add_day_catalogs({'search': [group]})

        self.assertEqual(['2024-01-29', '2024-01-30'], second['days'])
        self.assertEqual(second['days'], group['stages'][0]['queries'][0]['days'])
        before, after = group['catalog'].values()
        self.assertEqual({'1438': '0', '1439': '1'}, before['minutes'])
        self.assertEqual({'0': '1', '1': '1'}, after['minutes'])
        self.assertEqual('202401300000' + midnight.strftime('%z'), after['localStart'])
        self.assertEqual({'202401300000' + midnight.strftime('%z'): '1',
                          '202401300001' + midnight.strftime('%z'): '1'}, after['localMinutes'])
        self.assertEqual(before['to'], after['from'])

    def test_published_basket_uses_calendar_lookup_and_preserves_old_second_ranges(self):
        midnight = datetime(2024, 1, 29).astimezone()
        instant = (midnight + timedelta(hours=13, minutes=35, seconds=31)).timestamp()
        digest = 'a' * 40
        capture = {'filenames': ['IMG_1.HEIC'], 'sha1': [digest]}
        manifest = ios_basket_manifest([(capture, midnight.date())], {digest: instant})
        with ios_handoff._HandoffServer('127.0.0.1', Path('unused')) as server:
            token = server.publish(manifest).rsplit('/', 1)[-1]
            published = json.loads(server.lookup(token))
            group, = published['search']
            query, = group['stages'][0]['queries']
            self.assertEqual(['2024-01-29'], query['days'])
            minutes = group['catalog']['2024-01-29']['minutes']
            self.assertEqual(480, len(minutes))
            self.assertEqual(query['id'], minutes[str(13 * 60 + 35)])

            old_capture = {'sha1': digest, 'name': 'IMG_1.HEIC', 'ranges': '0'}
            old_query = {'id': '0', 'from': (midnight + timedelta(seconds=1)).isoformat(),
                         'to': (midnight + timedelta(seconds=4)).isoformat(), 'needed': digest}
            stage = {'queries': [old_query], 'targets': [old_capture], 'pass': 'final'}
            manifest['search'] = [{'kind': 'image', 'digests': digest, 'stages': [stage]}]
            token = server.publish(manifest).rsplit('/', 1)[-1]
            old_group, = json.loads(server.lookup(token))['search']
            self.assertNotIn('catalog', old_group)
            self.assertEqual(old_query['from'], old_group['stages'][0]['queries'][0]['from'])

    def test_only_the_token_exposes_the_selected_list_and_install_file(self):
        with tempfile.TemporaryDirectory() as folder:
            shortcut = Path(folder) / 'command.shortcut'
            shortcut.write_bytes(b'AEA1 test binary')
            with ios_handoff._HandoffServer('127.0.0.1', shortcut) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                self.addCleanup(thread.join, 2)
                try:
                    manifest = {'format': 'mediaviewer-ios-delete-v3', 'windows': [{'captures': ['IMG_1.HEIC']}]}
                    url = server.publish(manifest)
                    with urlopen(url, timeout=3) as page:
                        document = page.read().decode()
                        name = quote(ios_handoff.SHORTCUT_NAME, safe='')
                        self.assertIn(f'shortcuts://run-shortcut?name={name}&', document)
                        self.assertIn(quote(url + '/manifest', safe=''), document)
                        launch_at = document.index('Открыть команду на iPhone')
                        self.assertLess(document.index('Передача крупных объёмов данных'), launch_at)
                        self.assertLess(document.index('Удаление крупных объёмов данных'), launch_at)
                        self.assertNotIn('IMG_1.HEIC', document)
                    with urlopen(url + '/manifest', timeout=3) as response:
                        self.assertEqual('no-store', response.headers['Cache-Control'])
                        self.assertEqual(manifest, json.load(response))
                    with urlopen(url + '/download', timeout=3) as response:
                        self.assertIn('attachment', response.headers['Content-Disposition'])
                        self.assertEqual(manifest, json.load(response))
                    with urlopen(url + '/shortcut', timeout=3) as response:
                        self.assertEqual(shortcut.read_bytes(), response.read())
                    for denied in ('/api/state', '/iphone/wrong-token/manifest', url + '/anything'):
                        with self.assertRaises(HTTPError) as error:
                            urlopen(server.base_url + denied if denied.startswith('/') else denied, timeout=3)
                        self.assertEqual(404, error.exception.code)
                finally:
                    server.shutdown()

    def test_receipt_records_only_selected_captures_and_counts_each_once(self):
        source = 'Photo library'
        first, edit, second, unrelated = (letter * 40 for letter in 'abcd')
        manifest = {'windows': [{'captures': [
            {'filenames': ['IMG_1.HEIC', 'IMG_E1.HEIC'], 'sha1': [first, edit], 'size': 1000},
            {'filenames': ['IMG_2.HEIC'], 'sha1': [second], 'size': 2048},
        ]}]}
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / 'journal.db')
            journal.record_cleanup(source, 'phone', 3, 1024, 'USB')
            journal.record([{'source': source, 'name': 'IMG_E1.HEIC', 'sha1': edit, 'size': 512}])
            with ios_handoff._HandoffServer('127.0.0.1', Path('unused'), journal) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with patch.object(ios_handoff.time, 'monotonic', return_value=100):
                        url = server.publish(manifest, source)

                    def receipt(*digests, base=url):
                        body = json.dumps({'sha1': '|' + '|'.join(digests) + '|'}).encode()
                        request = Request(base + '/receipt', body, {'Content-Type': 'application/json'})
                        with urlopen(request, timeout=3) as response:
                            return json.load(response)

                    with patch.object(ios_handoff.time, 'monotonic', return_value=110):
                        with urlopen(url + '/download', timeout=3) as response:
                            self.assertEqual(manifest, json.load(response))
                        with self.assertRaises(HTTPError) as error:
                            receipt(first)
                        self.assertEqual(404, error.exception.code)
                        with urlopen(url + '/manifest', timeout=3) as response:
                            self.assertEqual(manifest, json.load(response))

                    # The receipt stays usable after the QR no longer serves its manifest.
                    with patch.object(ios_handoff.time, 'monotonic', return_value=710):
                        for rejected in [(), (unrelated,), (first, edit), (first, first)]:
                            with self.assertRaises(HTTPError) as error:
                                receipt(*rejected)
                            self.assertEqual(409, error.exception.code)
                        another_url = server.publish({'windows': [{'captures': [
                            {'filenames': ['IMG_3.HEIC'], 'sha1': [unrelated]},
                        ]}]}, 'Another folder')
                        with urlopen(another_url + '/manifest', timeout=3) as response:
                            response.read()
                        with self.assertRaises(HTTPError) as error:
                            receipt(second, base=another_url)
                        self.assertEqual(409, error.exception.code)
                        self.assertEqual([], journal.phone_history())
                        self.assertEqual({'recorded': 1}, receipt(edit))
                        self.assertEqual({'recorded': 1}, receipt(edit))
                        self.assertEqual({'recorded': 2}, receipt(first, second))

                    with patch.object(ios_handoff.time, 'monotonic', return_value=3710):
                        with self.assertRaises(HTTPError) as error:
                            receipt(second)
                        self.assertEqual(404, error.exception.code)
                finally:
                    server.shutdown()
                    thread.join(timeout=3)

            self.assertEqual([('IMG_2.HEIC', second), ('IMG_1.HEIC', edit)],
                             [(row['path'], row['sha1']) for row in journal.phone_history()])
            self.assertTrue(all(row['status'] == 'ios_recently_deleted' for row in journal.phone_history()))
            self.assertEqual([2048, None], [row['size'] for row in journal.phone_history()])
            stats = journal.stats(source)
            by_type = {row['what']: row for row in stats['totals']}
            self.assertEqual((2, 2560, 2, 0), tuple(by_type['ios_photos'][key]
                             for key in ('files', 'bytes', 'sessions', 'unknown_size_files')))
            self.assertEqual([512, 2048], sorted(row['bytes'] for row in stats['history'] if row['what'] == 'ios_photos'))
            self.assertEqual((3, 1024), tuple(by_type['phone'][key] for key in ('files', 'bytes')))
            self.assertEqual(source, by_type['ios_photos']['source'])

    def test_old_qr_receipts_recover_sizes_by_digest_in_the_same_folder(self):
        source = 'Photo library'
        first, second = 'a' * 40, 'b' * 40
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'journal.db'
            with closing(sqlite3.connect(path)) as c:
                c.execute('''CREATE TABLE phone_deletions(id INTEGER PRIMARY KEY, at REAL, finished REAL,
                             device TEXT, path TEXT, sha1 TEXT, status TEXT NOT NULL, error TEXT)''')
            journal = Journal(path)
            journal.record_ios_deletion(source, 'old-qr', [(0, 'old-name.JPG', first), (1, 'same-name.JPG', second)])
            journal.record([{'source': source, 'name': 'renamed.JPG', 'sha1': first, 'size': 2048},
                            {'source': source, 'name': 'same-name.JPG', 'sha1': first, 'size': 2048},
                            {'source': 'Another folder', 'name': 'same-name.JPG', 'sha1': second, 'size': 8192}])
            history = journal.stats(source)['history']
            self.assertEqual(1, len(history))
            self.assertEqual((2, 2048, 1), tuple(history[0][key] for key in ('files', 'bytes', 'unknown_size_files')))
            journal.record([{'source': source, 'name': 'different-name.JPG', 'sha1': second, 'size': 8192}])
            self.assertEqual(10240, journal.stats(source)['history'][0]['bytes'])
            self.assertEqual(0, journal.stats(source)['history'][0]['unknown_size_files'])

    def test_basket_badge_matches_receipt_source_and_current_file_contents(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            root = base / 'photos'
            root.mkdir()
            library = Library.__new__(Library)
            library.root = root
            library.db_path = base / 'index.db'
            library.journal = Journal(base / 'journal.db')
            fixtures = (
                (1, 'IMG_1.HEIC', b'reported file', 2),
                (2, 'other/IMG_1.HEIC', b'same name, different content', 2),
                (3, 'IMG_2.HEIC', b'reported in a different folder', 2),
                (4, 'IMG_3.HEIC', b'reported but no longer marked', 0),
            )
            digests = {}
            for mid, relative, content, status in fixtures:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                digests[mid] = Library._sha1(path)
            with closing(library.connect()) as connection, connection:
                connection.execute('CREATE TABLE media(id, path, status, parent_id)')
                connection.executemany('INSERT INTO media(id, path, status) VALUES (?, ?, ?)',
                                       [(mid, relative, status) for mid, relative, _, status in fixtures])
            library.journal.record_ios_deletion(library.title, 'basket', [(0, 'IMG_1.HEIC', digests[1]),
                                                                        (1, 'IMG_3.HEIC', digests[4])])
            library.journal.record_ios_deletion('Another folder', 'other', [(0, 'IMG_2.HEIC', digests[3])])
            self.assertEqual([1], library.trash_ios_deleted_ids())
            (root / 'IMG_1.HEIC').write_bytes(b'changed after the receipt')
            self.assertEqual([], library.trash_ios_deleted_ids())

    def test_existing_qr_keeps_its_shortcut_when_a_new_signature_arrives(self):
        with tempfile.TemporaryDirectory() as folder:
            previous = Path(folder, f'{ios_handoff.PREVIOUS_SHORTCUT_NAME}.shortcut')
            current = Path(folder, f'{ios_handoff.SHORTCUT_NAME}.shortcut')
            previous.write_bytes(b'AEA1 previous')
            with ios_handoff._HandoffServer('127.0.0.1', current) as server:
                original = server.publish({}).rsplit('/', 1)[-1]
                current.write_bytes(b'AEA1 current')
                updated = server.publish({}).rsplit('/', 1)[-1]
                self.assertEqual(previous, server.lookup_entry(original).shortcut)
                self.assertEqual(current, server.lookup_entry(updated).shortcut)

    def test_favorites_qr_saves_only_valid_hashes_and_isolated_from_delete_receipts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shortcut = root / f'{ios_handoff.FAVORITES_SHORTCUT_NAME}.shortcut'
            shortcut.write_bytes(b'AEA1 favorites')
            report = root / ios_handoff.FAVORITES_REPORT
            journal = Journal(root / 'journal.db')
            with ios_handoff._HandoffServer('127.0.0.1', root / 'delete.shortcut', journal) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    favorites = server.publish({}, favorites_path=report)
                    deletion = server.publish({})

                    def send(body, url=favorites + '/favorites'):
                        request = Request(url, json.dumps(body).encode(), {'Content-Type': 'application/json'})
                        with urlopen(request, timeout=3) as response:
                            return json.load(response)

                    digest = 'a' * 40
                    with self.assertRaises(HTTPError) as error:
                        send({'sha1': digest})
                    self.assertEqual(404, error.exception.code)
                    with urlopen(favorites, timeout=3) as page:
                        self.assertIn('Media%20Viewer%20-%20Favorites', page.read().decode())
                    with urlopen(favorites + '/shortcut', timeout=3) as response:
                        self.assertEqual(shortcut.read_bytes(), response.read())
                    for endpoint in (deletion + '/favorites', favorites + '/manifest', favorites + '/download'):
                        with self.assertRaises(HTTPError) as error:
                            urlopen(endpoint, timeout=3)
                        self.assertEqual(404, error.exception.code)
                    with urlopen(favorites + '/favorites', timeout=3) as response:
                        self.assertEqual('mediaviewer-ios-favorites-v1', json.load(response)['format'])
                    with self.assertRaises(HTTPError) as error:
                        send({'sha1': digest}, favorites + '/receipt')
                    self.assertEqual(404, error.exception.code)
                    for invalid in ({'sha1': 'not a hash'}, {'sha1': digest, 'photo': 'extra data'}):
                        with self.assertRaises(HTTPError) as error:
                            send(invalid)
                        self.assertEqual(409, error.exception.code)
                    self.assertFalse(report.exists())
                    payload = {'sha1': f'{digest}\n{digest}'}
                    self.assertEqual({'recorded': 2}, send(payload))
                    saved = report.read_bytes()
                    self.assertEqual([digest, digest], json.loads(saved)['sha1'])
                    self.assertEqual({'recorded': 2}, send(payload))
                    self.assertEqual(saved, report.read_bytes())
                    self.assertEqual([], journal.phone_history())

                    scheduled_url = server.publish({}, favorites_path=report) + '/favorites'
                    with urlopen(scheduled_url, timeout=3) as response:
                        response.read()
                    scheduled = send({'sha1': '', 'sizes': '', 'offset': '0', 'total': '1260',
                                      'request': 'schedule'}, scheduled_url)
                    self.assertEqual('ready', scheduled['state'])
                    self.assertEqual(53, len(scheduled['batches']))
                    self.assertEqual({'offset': '0', 'first': '1', 'last': '24', 'count': '24'}, scheduled['batches'][0])
                    self.assertEqual({'offset': '1248', 'first': '1249', 'last': '1260', 'count': '12'}, scheduled['batches'][-1])
                    for left, right in zip(scheduled['batches'], scheduled['batches'][1:]):
                        self.assertEqual(int(left['last']) + 1, int(right['first']))
                    first = scheduled['batches'][0]
                    self.assertEqual({'status': 'ok'}, send({'offset': first['offset'], 'count': first['count'],
                                                          'phase': 'hash'}, scheduled_url))
                    accepted = send({'sha1': '\n'.join([digest] * 24), 'sizes': '\n'.join(['4100000'] * 24),
                                     'offset': '0', 'total': '1260'}, scheduled_url)
                    self.assertEqual({'recorded': 24, 'status': 'ok'}, accepted)
                    self.assertEqual(saved, report.read_bytes())

                    next_url = server.publish({}, favorites_path=report)
                    with urlopen(next_url + '/favorites', timeout=3) as response:
                        response.read()
                    upload = next_url + '/favorites'
                    token = next_url.rsplit('/', 1)[-1]
                    self.assertTrue(server.favorites_progress(token)['started'])
                    self.assertEqual({'recorded': 0}, send({'sha1': '', 'offset': '0', 'total': '3'}, upload))
                    part = {'sha1': digest, 'offset': '0', 'total': '3'}
                    self.assertEqual({'recorded': 1}, send(part, upload))
                    self.assertEqual({'recorded': 1}, send(part, upload))
                    self.assertEqual(saved, report.read_bytes())
                    self.assertEqual({'recorded': 1, 'total': 3, 'complete': False, 'started': True},
                                     server.favorites_progress(token))
                    with self.assertRaises(HTTPError) as error:
                        send({'sha1': digest, 'offset': '2', 'total': '3'}, upload)
                    self.assertEqual(409, error.exception.code)
                    final = {'sha1': f'{digest}\n{digest}', 'offset': '1', 'total': '3'}
                    self.assertEqual({'recorded': 3}, send(final, upload))
                    self.assertEqual([digest] * 3, json.loads(report.read_bytes())['sha1'])
                    self.assertTrue(server.favorites_progress(token)['complete'])

                    sized = server.publish({}, favorites_path=report) + '/favorites'
                    with urlopen(sized, timeout=3) as response:
                        response.read()
                    self.assertEqual({'recorded': 0, 'status': 'ok'},
                                     send({'sha1': '', 'sizes': '', 'offset': '0', 'total': '2'}, sized))
                    part = {'sha1': digest, 'offset': '0', 'total': '2'}
                    with self.assertRaises(HTTPError) as error:
                        send({**part, 'sizes': '4100000\n2500000'}, sized)
                    self.assertEqual(409, error.exception.code)
                    self.assertEqual({'recorded': 1, 'status': 'ok'}, send({**part, 'sizes': '4100000\n'}, sized))
                    self.assertNotIn('sizes', json.loads(report.read_bytes()))
                    self.assertEqual({'recorded': 2, 'status': 'ok'},
                                     send({**part, 'offset': '1', 'sizes': '2500000'}, sized))
                    self.assertEqual([4100000, 2500000], json.loads(report.read_bytes())['sizes'])

                    recover = server.publish({}, favorites_path=report)
                    upload = recover + '/favorites'
                    with urlopen(upload, timeout=3) as response:
                        response.read()
                    send({'sha1': '', 'sizes': '', 'offset': '0', 'total': '3'}, upload)
                    send({'sha1': digest, 'sizes': '4100000', 'offset': '0', 'total': '3'}, upload)
                    send({'offset': '1', 'count': '2', 'phase': 'hash'}, upload)
                    failure = recover + '/favorites-error?errorMessage=PHPhotosErrorDomain%20-1'
                    with urlopen(failure, timeout=3) as response:
                        self.assertIn(b'x-callback-url', response.read())
                    with urlopen(upload, timeout=3) as response:
                        plan = json.load(response)
                    self.assertEqual(('1', '3', '1', digest), (plan['offset'], plan['retryUntil'],
                                     plan['anchor'], plan['anchorSHA1']))
                    narrowed = send({'sha1': '', 'sizes': '', 'offset': '1', 'total': '3',
                                     'request': 'schedule'}, upload)
                    self.assertEqual([{'offset': '1', 'first': '2', 'last': '2', 'count': '1'},
                                      {'offset': '2', 'first': '3', 'last': '3', 'count': '1'}], narrowed['batches'])
                    send({'offset': '1', 'count': '1', 'phase': 'hash'}, upload)
                    # A Photos error for the isolated file skips only that position.
                    for _ in range(2):
                        with urlopen(failure, timeout=3) as response:
                            response.read()
                    with urlopen(upload, timeout=3) as response:
                        plan = json.load(response)
                    self.assertEqual(('2', '1'), (plan['offset'], plan['skipped']))
                    send({'offset': '2', 'count': '1', 'phase': 'sizes'}, upload)
                    with urlopen(failure, timeout=3) as response:
                        response.read()
                    with urlopen(upload, timeout=3) as response:
                        self.assertEqual('yes', json.load(response)['skipSizes'])
                    send({'sha1': 'b' * 40, 'sizes': '0', 'offset': '2', 'total': '3'}, upload)
                    saved_report = json.loads(report.read_bytes())
                    self.assertEqual([digest, 'b' * 40], saved_report['sha1'])
                    self.assertEqual(1, saved_report['skipped'])
                    recovery_token = recover.rsplit('/', 1)[-1]
                    self.assertEqual({'recorded': 2, 'total': 3, 'complete': True, 'started': True, 'skipped': 1},
                                     server.favorites_progress(recovery_token))
                finally:
                    server.shutdown()
                    thread.join(timeout=3)

    def test_completed_favorites_mark_renamed_exact_copies_and_reuse_local_hashes(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            root = base / 'photos'
            root.mkdir()
            library = Library(root, base / 'data')
            entries = [('renamed.HEIC', b'favorite'), ('same-size.HEIC', b'not same'), ('other-size.HEIC', b'large image')]
            with closing(library.connect()) as conn, conn:
                for mid, (name, data) in enumerate(entries, 1):
                    path = root / name
                    path.write_bytes(data)
                    stat = path.stat()
                    conn.execute('INSERT INTO media(id,path,kind,size,mtime) VALUES (?, ?, ?, ?, ?)',
                                 (mid, name, 'image', stat.st_size, stat.st_mtime))
            report = library.data_dir / ios_handoff.FAVORITES_REPORT
            favorite = Library._sha1(root / 'renamed.HEIC')
            other = Library._sha1(root / 'same-size.HEIC')

            def finish(digests, sizes):
                ios_handoff._HandoffServer._save_favorites(report, digests, sizes)
                library.ios_favorites.snapshot()
                library.ios_favorites._job.join(timeout=3)
                snapshot = library.ios_favorites.snapshot()
                self.assertEqual('done', snapshot['phase'])
                return snapshot['ids']

            with patch.object(library, '_sha1', wraps=Library._sha1) as digest:
                self.assertEqual([1], finish([favorite], [8]))
                self.assertEqual({'renamed.HEIC', 'same-size.HEIC'}, {args[0].name for args, _ in digest.call_args_list})
                digest.reset_mock()
                self.assertEqual([2], finish([other], [8]))
                self.assertEqual([], finish([], []))
                digest.assert_not_called()

    def test_expired_tokens_get_no_manifest(self):
        with ios_handoff._HandoffServer('127.0.0.1', Path('unused')) as server:
            with patch.object(ios_handoff.time, 'monotonic', return_value=100):
                url = server.publish({'sample': 1})
            token = url.rsplit('/', 1)[-1]
            with patch.object(ios_handoff.time, 'monotonic', return_value=699):
                self.assertEqual({'sample': 1}, json.loads(server.lookup(token)))
            with patch.object(ios_handoff.time, 'monotonic', return_value=700):
                self.assertIsNone(server.lookup(token))
