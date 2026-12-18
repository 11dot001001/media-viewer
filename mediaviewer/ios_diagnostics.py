"""Run a private, read-only iPhone diagnostic over the local network."""

from __future__ import annotations

import argparse
import html
import json
import re
import sqlite3
import threading
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, time as midnight, timedelta, timezone
from hashlib import file_digest, sha1
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import urlopen

import qrcode

from . import ios_handoff
from .library import STATUS_REJECT

NAME = 'Media Viewer - Diagnostics'
FORMAT = 'mediaviewer-ios-diagnostics-v1'
DEVICE_PHASES = frozenset({
    'run.start', 'run.done',
    'control.find.start', 'control.find.done', 'control.batch.start', 'control.batch.done',
    'control.single.start', 'control.single.done', 'control.outputs',
    'basket.find.start', 'basket.find.done', 'basket.filter.start', 'basket.filter.done',
    'basket.size.start', 'basket.size.done', 'basket.date.start', 'basket.date.done',
    'basket.hash.start', 'basket.hash.done',
    'favorites.find.start', 'favorites.find.done',
    'favorites.hash.start', 'favorites.hash.done',
    'favorites.single.start', 'favorites.single.done',
})


def _counter(value):
    if not isinstance(value, str):
        raise ValueError('Expected a decimal count')
    value = value.translate(str.maketrans('', '', ' \u00a0\u202f'))
    if not re.fullmatch(r'[0-9]{1,6}', value):
        raise ValueError('Expected a decimal count')
    return int(value)


class DiagnosticRequest(ios_handoff._HandoffRequest):
    def do_GET(self):
        parts = urlsplit(self.path).path.split('/')
        base = ['', 'iphone', self.server.token]
        if parts == base + ['shortcut']:
            return super().do_GET()
        if parts in (base, base + ['diagnostics']) and self.server.lookup(self.server.token) is not None:
            if parts[-1] == 'diagnostics':
                self.server.open_run()
                return self._respond(json.dumps(self.server.config).encode(), 'application/json')

            self.server.note('page.open')
            url = self.server.url
            run = 'shortcuts://run-shortcut?' + urlencode({
                'name': NAME, 'input': 'text', 'text': url + '/diagnostics',
            }, quote_via=quote)
            page = f'''<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Media Viewer — диагностика</title><style>body{{margin:8vh auto;padding:24px;max-width:28rem;
font:1rem/1.6 system-ui;color:#162338;background:#f1f5fa}}a{{color:#204991}}</style>
<main><h1>Диагностика Media Viewer</h1><p>Команда отправляет только ход проверки и счётчики.</p>
<p><a href="{html.escape(url, quote=True)}/shortcut">Установить команду</a></p>
<p><a href="{html.escape(run, quote=True)}">Запустить диагностику</a></p></main></html>'''
            return self._respond(page.encode(), 'text/html; charset=utf-8')
        return self._respond(b'Not found', 'text/plain', 404)

    def do_POST(self):
        if urlsplit(self.path).path != f'/iphone/{self.server.token}/diagnostics' or not self.server.run_open:
            return self._respond(b'Not found', 'text/plain', 404)
        try:
            length = int(self.headers.get('Content-Length', 0))
            if not 0 < length <= 2048:
                raise ValueError('Invalid event size')
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict) or set(body) != {'phase', 'count', 'extra'}:
                raise ValueError('Invalid event format')
            phase = body['phase']
            if not isinstance(phase, str) or phase not in DEVICE_PHASES:
                raise ValueError('Unknown phase')
            self.server.note(phase, _counter(body['count']), _counter(body['extra']))
        except ValueError:
            return self._respond(b'{"error":"Invalid diagnostic event"}', 'application/json', 400)
        return self._respond(b'{"ok":true}', 'application/json')


class DiagnosticServer(ios_handoff._HandoffServer):
    def __init__(self, address, shortcut, config, log):
        super().__init__(address, shortcut)
        self.RequestHandlerClass = DiagnosticRequest
        self.config = config
        self.log = log
        self.started_at = time.monotonic()
        self.run_open = False
        self.log_lock = threading.Lock()
        self.url = self.publish({})
        self.token = self.url.rsplit('/', 1)[-1]
        self.note('qr.ready')

    def open_run(self):
        self.run_open = True
        self.note('device.connected')

    def note(self, phase, count=0, extra=0):
        with self.log_lock:
            event = {'at': datetime.now(timezone.utc).isoformat(), 'seconds': round(time.monotonic() - self.started_at, 3),
                     'phase': phase, 'count': count, 'extra': extra}
            with self.log.open('a', encoding='utf-8') as output:
                output.write(json.dumps(event) + '\n')


def _basket_day(data_dir, base_url):
    with urlopen(f'{base_url}/api/trash/selection', timeout=5) as response:
        source = json.load(response)['source']
    index = data_dir / 'libraries' / sha1(source.lower().encode()).hexdigest()[:12] / 'index.db'
    with closing(sqlite3.connect(index.resolve().as_uri() + '?mode=ro', uri=True)) as connection:
        rows = connection.execute('''SELECT ts, size FROM media WHERE parent_id IS NULL AND status = ?
                                     AND ts IS NOT NULL AND ts_source != 'mtime' ''', (STATUS_REJECT,)).fetchall()
    by_day = [(datetime.fromtimestamp(stamp, timezone.utc).date(), size) for stamp, size in rows]
    if not by_day:
        return {'mode': 'favorites'}
    day, count = Counter(day for day, size in by_day).most_common(1)[0]
    start = datetime.combine(day, midnight())
    end = datetime.combine(day + timedelta(days=1), midnight())
    sizes = {size for capture_day, size in by_day if capture_day == day and size}
    utc_format = '%Y-%m-%dT%H:%M:%SZ'
    return {'mode': 'both', 'from': start.astimezone(timezone.utc).strftime(utc_format),
            'to': end.astimezone(timezone.utc).strftime(utc_format), 'targets': count,
            'sizes': '|' + '|'.join(map(str, sorted(sizes))) + '|'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', type=Path, default=Path('data'))
    parser.add_argument('--basket-url', default='http://127.0.0.1:8765')
    parser.add_argument('--sample', type=int, choices=range(1, 51), default=16)
    parser.add_argument('--favorites-only', action='store_true')
    parser.add_argument('--control', type=Path, help='Local copy of a known photo for the SHA-1 control')
    parser.add_argument('--qr', required=True, type=Path)
    parser.add_argument('--log', required=True, type=Path)
    args = parser.parse_args()
    shortcut = args.data / f'{NAME}.shortcut'
    if not shortcut.read_bytes().startswith(b'AEA1'):
        raise ValueError('Expected the signed diagnostic shortcut')
    config = {'format': FORMAT, 'sample': str(args.sample), 'mode': 'favorites', 'controlName': ''}
    if not args.favorites_only:
        config.update(_basket_day(args.data, args.basket_url))
    if args.control:
        with args.control.open('rb') as original:
            config.update(controlName=args.control.stem, controlSHA1=file_digest(original, 'sha1').hexdigest())
    args.log.parent.mkdir(parents=True, exist_ok=True)
    with args.log.open('x', encoding='utf-8'):
        pass
    previous_name = ios_handoff.SHORTCUT_NAME
    ios_handoff.SHORTCUT_NAME = NAME
    try:
        with DiagnosticServer(ios_handoff._lan_address(), shortcut, config, args.log) as server:
            qrcode.make(server.url, box_size=8).save(args.qr, format='PNG')
            args.log.with_suffix('.url').write_text(server.url, encoding='ascii')
            timer = threading.Timer(2 * 60 * 60, server.shutdown)
            timer.daemon = True
            timer.start()
            try:
                server.serve_forever()
            finally:
                timer.cancel()
    finally:
        ios_handoff.SHORTCUT_NAME = previous_name


if __name__ == '__main__':
    main()
