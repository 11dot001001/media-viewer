"""Serve temporary iPhone lists without exposing the Media Viewer API on the LAN."""

from __future__ import annotations

import base64
import html
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import qrcode

from .ios_search import add_day_catalogs, add_native_date_bounds, size_keys

SHORTCUT_NAME = 'Media Viewer Wi-Fi v12'
PREVIOUS_SHORTCUT_NAME = 'Media Viewer Wi-Fi v11'
FAVORITES_SHORTCUT_NAME = 'Media Viewer - Favorites v5'
PREVIOUS_FAVORITES_SHORTCUT_NAME = 'Media Viewer - Favorites v4'
BASKET_SHORTCUT_NAME = 'Media Viewer - Basket'
FAVORITES_REPORT = 'iphone-favorites-sha1.json'
EXPIRY_SECONDS = 10 * 60
RECEIPT_SECONDS = 60 * 60
FAVORITES_BODY_LIMIT = 8 * 1024 * 1024
FAVORITES_BATCH_SIZE = 24
BASKET_BODY_LIMIT = 2 * 1024 * 1024
SHA1 = re.compile(r'[0-9a-f]{40}')
LAN_RANGES = tuple(map(ipaddress.IPv4Network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))
_server = None
_server_lock = threading.Lock()


@dataclass
class _SharedList:
    deadline: float
    payload: bytes
    source: str | None
    allowed: dict
    shortcut: Path
    shortcut_name: str
    receipt_deadline: float = 0
    favorites_path: Path | None = None
    favorites_digests: list[str] = field(default_factory=list)
    favorites_sizes: list[int] | None = None
    favorites_total: int | None = None
    favorites_complete: bool = False
    favorites_read: tuple[int, int, str] | None = None
    favorites_retry_until: int = 0
    favorites_skipped: int = 0
    favorites_skip_sizes: bool = False
    basket_targets: dict = field(default_factory=dict)
    basket_names: dict = field(default_factory=dict)


def _lan_address():
    # Prefer the physical adapter on Windows, where VPNs can own the default route.
    if sys.platform == 'win32':
        command = (
            "Get-NetAdapter -Physical | Where-Object Status -eq 'Up' | ForEach-Object { "
            "Get-NetIPConfiguration -InterfaceIndex $_.ifIndex } | Where-Object IPv4DefaultGateway | "
            "Sort-Object { $_.NetIPv4Interface.InterfaceMetric } | ForEach-Object { $_.IPv4Address.IPAddress }"
        )
        try:
            output = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                                    capture_output=True, text=True, timeout=6, check=True,
                                    creationflags=subprocess.CREATE_NO_WINDOW).stdout
            for line in output.splitlines():
                try:
                    address = ipaddress.IPv4Address(line.strip())
                except ipaddress.AddressValueError:
                    continue
                if any(address in network for network in LAN_RANGES):
                    return str(address)
        except (OSError, subprocess.SubprocessError):
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(('192.0.2.1', 9))
        address = ipaddress.IPv4Address(probe.getsockname()[0])
    if not any(address in network for network in LAN_RANGES):
        raise OSError('Не найден адрес компьютера в локальной сети.')
    return str(address)


class _HandoffRequest(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *_):
        pass  # The URL contains the token for a private list.

    def _respond(self, body, content_type, status=200, filename=None):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        if filename:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        request = urlsplit(self.path)
        path = request.path.split('/')
        if len(path) not in (3, 4) or path[:2] != ['', 'iphone']:
            return self._respond(b'Not found', 'text/plain', 404)
        base = f'{self.server.base_url}/iphone/{path[2]}'
        kind = path[3] if len(path) == 4 else ''
        if kind == 'favorites-error':
            message = parse_qs(request.query).get('errorMessage', [''])[0]
            return self._favorites_retry(path[2], base, 'PHPhotosErrorDomain' in message)
        if kind not in ('', 'manifest', 'download', 'shortcut', 'favorites'):
            return self._respond(b'Not found', 'text/plain', 404)
        entry = self.server.lookup_entry(path[2], delivered=kind == 'manifest', favorites=kind == 'favorites')
        if entry is None and kind in ('', 'favorites', 'shortcut'):
            entry = self.server.favorites_entry(path[2])
        if entry is None:
            return self._respond('Ссылка недействительна или истекла. Откройте новый QR-код в Media Viewer.'
                                 .encode(), 'text/plain; charset=utf-8', 404)
        if kind == 'favorites':
            logging.getLogger('uvicorn.error').warning('iPhone Favorites opened')
            plan = self.server.favorites_plan(path[2])
            return self._respond(json.dumps(plan or {}).encode(), 'application/json', 200 if plan else 404)
        if kind in ('manifest', 'download'):
            if entry.favorites_path is not None:
                return self._respond(b'Not found', 'text/plain', 404)
            filename = 'Media Viewer - Photos.json' if kind == 'download' else None
            return self._respond(entry.payload, 'application/json', filename=filename)
        shortcut = entry.shortcut
        if kind == 'shortcut':
            try:
                signed = shortcut.read_bytes()
            except OSError:
                return self._respond(b'Not found', 'text/plain', 404)
            if not signed.startswith(b'AEA1'):
                return self._respond(b'Not found', 'text/plain', 404)
            return self._respond(signed, 'application/x-apple-shortcut', filename=f'{entry.shortcut_name}.shortcut')
        favorites = entry.favorites_path is not None
        input_route = 'favorites' if favorites else 'manifest'
        run = 'shortcuts://run-shortcut?' + urlencode(
            {'name': entry.shortcut_name, 'input': 'text', 'text': f'{base}/{input_route}'}, quote_via=quote)
        if favorites:
            run = _favorites_run_url(base, entry.shortcut_name)
        safe_url = html.escape(base, quote=True)
        install = (f'<p><a href="{safe_url}/shortcut">Установить {html.escape(entry.shortcut_name)}</a></p>'
                   if shortcut.is_file() else '')
        intro = ('Media Viewer сверит фотографии из «Избранного» с медиатекой и отметит совпадения сердечком.' if favorites else
                 'Команда покажет выбранные снимки и запросит подтверждение на iPhone.')
        transfer_note = ('для отправки хэшей в Media Viewer.' if favorites else
                         'для сверки SHA‑1 и отправки отчёта в Media Viewer.' if entry.basket_targets else
                         'для отправки отчёта в Media Viewer.')
        delete_note = '' if favorites else '<li><b>Удаление крупных объёмов данных</b> — для удаления больших подборок снимков.</li>'
        download = '' if favorites or entry.basket_targets else f'<p><a href="{safe_url}/download">Скачать JSON</a></p>'
        resume = (f'<form method="post" action="{safe_url}/favorites-resume">'
                  '<p><button>Продолжить после ошибки «Фото»</button></p></form>' if favorites and entry.favorites_read else '')
        document = f'''<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Media Viewer</title>
<style>body{{margin:5vh auto 0;padding:24px;max-width:28rem;font:1rem system-ui;color:#162338;background:#f1f5fa}}
a{{color:#204991}} a.primary{{display:block;background:#204991;color:white;text-align:center;padding:15px;
border-radius:12px;text-decoration:none;font-weight:600}} p,li{{line-height:1.55}}
.setup{{background:#fff;border:1px solid #c9d6e8;border-radius:12px;padding:14px 16px;margin:16px 0}}
.setup h2{{font-size:1rem;margin:0}} .setup p{{margin:6px 0}} .setup ul{{margin:6px 0 0;padding-left:20px}}</style>
<main><h1>Media Viewer</h1><p>{intro}</p>
<section class="setup" aria-labelledby="setup-title">
<h2 id="setup-title">Перед первым запуском</h2>
<p>Откройте <b>Настройки → Приложения → Быстрые команды → Дополнения</b> и проверьте параметры.</p>
<ul>
<li><b>Передача крупных объёмов данных</b> — {transfer_note}</li>
{delete_note}
</ul>
</section>
<a class="primary" href="{html.escape(run, quote=True)}">Открыть команду на iPhone</a>
{install}{download}{resume}</main></html>'''
        self._respond(document.encode(), 'text/html; charset=utf-8')

    def do_POST(self):
        path = urlsplit(self.path).path.split('/')
        if len(path) == 4 and path[:2] == ['', 'iphone'] and path[3] == 'favorites':
            return self._receive_favorites(path[2])
        if len(path) == 4 and path[:2] == ['', 'iphone'] and path[3] == 'favorites-resume':
            return self._favorites_retry(path[2], f'{self.server.base_url}/iphone/{path[2]}', True)
        if len(path) == 4 and path[:2] == ['', 'iphone'] and path[3] == 'basket-match':
            return self._match_basket(path[2])
        if len(path) != 4 or path[:2] != ['', 'iphone'] or path[3] != 'receipt':
            return self._respond(b'Not found', 'text/plain', 404)
        entry = self.server.receipt_entry(path[2])
        if entry is None:
            return self._respond(b'{"error":"Receipt link expired or not opened"}', 'application/json', 404)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length <= 0 or length > len(entry.allowed) * 41 + 512:
                raise ValueError('Формат отчёта не распознан')
            body = json.loads(self.rfile.read(length))
            value = body.get('sha1') if isinstance(body, dict) else None
            if not isinstance(value, str) or not value.startswith('|') or not value.endswith('|'):
                raise ValueError('Формат отчёта не распознан')
            digests = value[1:-1].split('|')
            targets = [entry.allowed[digest] for digest in digests if digest in entry.allowed]
            if len(targets) != len(digests) or len({idx for idx, _, _ in targets}) != len(digests):
                raise ValueError('Отчёт содержит неизвестные или повторяющиеся снимки')
            items = [(idx, name, digest) for (idx, name, _), digest in zip(targets, digests)]
            sizes = {digest: size for (_, _, size), digest in zip(targets, digests) if size is not None}
            count = self.server.journal.record_ios_deletion(
                entry.source, path[2], items, sizes=sizes)
        except ValueError as e:
            return self._respond(json.dumps({'error': str(e)}, ensure_ascii=False).encode(), 'application/json', 409)
        self._respond(json.dumps({'recorded': count}).encode(), 'application/json')

    def _match_basket(self, key):
        logger = logging.getLogger('uvicorn.error')
        entry = self.server.basket_entry(key)
        if entry is None:
            logger.warning('iPhone basket match rejected: expired or unopened session')
            return self._respond(b'{"status":"error","error":"Basket link expired or not opened"}',
                                 'application/json', 404)
        try:
            length = int(self.headers.get('Content-Length', 0))
            if not 0 < length <= BASKET_BODY_LIMIT:
                raise ValueError('Некорректный размер списка SHA-1')
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict) or set(body) != {'group', 'stage', 'photos', 'sha1'}:
                raise ValueError('Некорректный формат сверки')
            group, stage = (_decimal_count(body[field]) for field in ('group', 'stage'))
            hashes = body['sha1']
            if str(group) not in entry.basket_targets or not 1 <= stage <= 4 or not isinstance(hashes, str):
                raise ValueError('Неизвестная группа поиска')
            if body['photos'] == '' and hashes == '':
                logger.warning('iPhone basket group %d stage %d started', group + 1, stage)
                return self._respond(b'{"status":"ok"}', 'application/json')
            photo_count = _decimal_count(body['photos'])
            digests = hashes.splitlines()
            if any(not SHA1.fullmatch(digest) for digest in digests):
                raise ValueError('В списке есть недействительный SHA-1')
            result = _basket_matches(entry.basket_targets[str(group)], entry.basket_names, digests)
            logger.warning(
                'iPhone basket group %d stage %d: photos=%d sha1=%d matched=%d ambiguous=%d',
                group + 1, stage, photo_count, len(digests), len(result['matches']), result['ambiguous'])
        except ValueError as e:
            logger.warning('iPhone basket match rejected: invalid request')
            return self._respond(json.dumps({'status': 'error', 'error': str(e)}, ensure_ascii=False).encode(),
                                 'application/json', 400)
        self._respond(json.dumps(result, ensure_ascii=False).encode(), 'application/json')

    def _receive_favorites(self, key):
        logger = logging.getLogger('uvicorn.error')
        if not self.server.favorites_entry(key):
            logger.warning('iPhone Favorites rejected: expired or unopened session')
            return self._respond(b'{"status":"error","error":"Favorites link expired or not opened"}',
                                 'application/json', 404)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= FAVORITES_BODY_LIMIT:
                raise ValueError('Некорректный размер отчёта')
            body = json.loads(self.rfile.read(length))
            if isinstance(body, dict) and set(body) == {'offset', 'count', 'phase'}:
                offset, count = (_decimal_count(body[field]) for field in ('offset', 'count'))
                self.server.note_favorites_read(key, offset, count, body['phase'])
                return self._respond(b'{"status":"ok"}', 'application/json')
            if not isinstance(body, dict) or not isinstance(body.get('sha1'), str):
                raise ValueError('Ожидался список SHA‑1')
            digests = body['sha1'].split('\n') if body['sha1'] else []
            if any(not SHA1.fullmatch(digest) for digest in digests):
                raise ValueError('В списке есть недействительный SHA‑1')
            sizes = None
            fields = set(body)
            scheduled = fields == {'sha1', 'offset', 'total', 'sizes', 'request'}
            if scheduled:
                if body['request'] != 'schedule' or body['sha1'] != '' or body['sizes'] != '':
                    raise ValueError('Некорректный запрос плана выгрузки')
                fields.remove('request')
            if fields == {'sha1'}:
                offset, total = 0, len(digests)
            elif fields in ({'sha1', 'offset', 'total'}, {'sha1', 'offset', 'total', 'sizes'}):
                offset, total = (_decimal_count(body[name]) for name in ('offset', 'total'))
                if 'sizes' in body:
                    raw = body['sizes']
                    if not isinstance(raw, str):
                        raise ValueError('Ожидался список размеров файлов')
                    items = raw.splitlines()
                    if len(items) != len(digests) or any(not re.fullmatch(r'[0-9]{1,16}', s) for s in items):
                        raise ValueError('Размеры файлов не соответствуют списку SHA‑1')
                    sizes = list(map(int, items))
            else:
                raise ValueError('Некорректный формат отчёта SHA‑1')
            count = self.server.record_favorites(key, digests, offset, total, sizes)
        except ValueError as e:
            logger.warning('iPhone Favorites rejected: %s', e.args[0] if type(e) is ValueError else type(e).__name__)
            return self._respond(json.dumps({'status': 'error', 'error': str(e)}, ensure_ascii=False).encode(),
                                 'application/json', 409)
        except OSError:
            return self._respond(b'{"status":"error","error":"Could not save the export"}', 'application/json', 500)
        response = {'recorded': count}
        if sizes is not None:
            response['status'] = 'ok'
            logger.warning('iPhone Favorites: %d / %d processed', count, total)
        if scheduled:
            batches = self.server.favorites_batches(key)
            logger.warning('iPhone Favorites planned %d batches from offset %d', len(batches), count)
            response.update(state='ready' if batches else 'done', batches=batches)
        self._respond(json.dumps(response).encode(), 'application/json')

    def _favorites_retry(self, key, base, photos_error):
        entry = self.server.favorites_entry(key)
        if entry is None:
            return self._respond('Ссылка на выгрузку истекла. Откройте свежий QR.'.encode(), 'text/plain; charset=utf-8', 404)
        # A non-Photos failure must not mark any asset as unreadable.
        message = self.server.retry_favorites(key) if photos_error else 'Выгрузка остановилась. Можно продолжить с сохранённого места.'
        run = html.escape(_favorites_run_url(base, entry.shortcut_name), quote=True)
        page = f'''<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Избранное iPhone</title>
<h1>Избранное iPhone</h1><p>{html.escape(message)}</p><p><a href="{run}">Продолжить выгрузку</a></p></html>'''
        return self._respond(page.encode(), 'text/html; charset=utf-8')


class _HandoffServer(ThreadingHTTPServer):
    def __init__(self, address, shortcut, journal=None):
        super().__init__((address, 0), _HandoffRequest)
        self.base_url = f'http://{address}:{self.server_port}'
        self.shortcut = shortcut
        self.journal = journal
        self._lists = {}
        self._lock = threading.Lock()

    def publish(self, manifest, source=None, *, favorites_path=None):
        if manifest.get('format') in ('mediaviewer-ios-basket-v2', 'mediaviewer-ios-basket-probe-v2'):
            add_native_date_bounds(manifest)
        if manifest.get('format') == 'mediaviewer-ios-basket-v2':
            add_day_catalogs(manifest)
        payload = json.dumps(manifest, ensure_ascii=False).encode()
        key = secrets.token_urlsafe(24)
        now = time.monotonic()
        captures = (capture for window in manifest.get('windows', []) for capture in window.get('captures', []))
        allowed = ({digest: (i, capture['filenames'][0], capture.get('size') if len(capture['sha1']) == 1 else None)
                    for i, capture in enumerate(captures) for digest in capture['sha1']}
                   if source else {})
        shortcut, shortcut_name = self.shortcut, SHORTCUT_NAME
        basket_targets = {}
        basket_names = {}
        if manifest.get('format') == 'mediaviewer-ios-basket-v3':
            shortcut_name = BASKET_SHORTCUT_NAME
            shortcut = shortcut.with_name(f'{shortcut_name}.shortcut')
            basket_targets = {group['id']: group['targets'] for group in manifest['groups']}
            basket_names = {digest: capture['filenames'][0] for window in manifest['windows']
                            for capture in window['captures'] for digest in capture['sha1']}
        if shortcut.name == f'{SHORTCUT_NAME}.shortcut' and not shortcut.is_file():
            previous = shortcut.with_name(f'{PREVIOUS_SHORTCUT_NAME}.shortcut')
            if previous.is_file():
                shortcut, shortcut_name = previous, PREVIOUS_SHORTCUT_NAME
        if favorites_path is not None:
            shortcut_name = favorite_shortcut_name(shortcut.parent)
            shortcut = self.shortcut.with_name(f'{shortcut_name}.shortcut')
        with self._lock:
            self._lists = {k: entry for k, entry in self._lists.items() if max(entry.deadline, entry.receipt_deadline) > now}
            self._lists[key] = _SharedList(now + EXPIRY_SECONDS, payload, source, allowed, shortcut, shortcut_name,
                                           favorites_path=favorites_path, basket_targets=basket_targets,
                                           basket_names=basket_names)
        return f'{self.base_url}/iphone/{key}'

    def lookup_entry(self, key, *, delivered=False, favorites=False):
        with self._lock:
            entry = self._lists.get(key)
            now = time.monotonic()
            if entry is None or entry.deadline <= now:
                return None
            if favorites and entry.favorites_path is None:
                return None
            if (delivered and (entry.allowed or entry.basket_targets)) or favorites:
                entry.receipt_deadline = now + RECEIPT_SECONDS
            return entry

    def lookup(self, key):
        entry = self.lookup_entry(key)
        return entry.payload if entry else None

    def receipt_entry(self, key):
        with self._lock:
            entry = self._lists.get(key)
            return entry if self.journal is not None and entry and entry.allowed and entry.receipt_deadline > time.monotonic() else None

    def basket_entry(self, key):
        with self._lock:
            entry = self._lists.get(key)
            return entry if entry and entry.basket_targets and entry.receipt_deadline > time.monotonic() else None

    def _favorites_entry(self, key):
        entry = self._lists.get(key)
        return entry if entry and entry.favorites_path is not None and entry.receipt_deadline > time.monotonic() else None

    def favorites_entry(self, key):
        with self._lock:
            return self._favorites_entry(key)

    def favorites_plan(self, key):
        with self._lock:
            entry = self._favorites_entry(key)
            if entry is None:
                return None
            count = len(entry.favorites_digests)
            anchor = next((index for index in range(count, 0, -1) if entry.favorites_digests[index - 1]), 0)
            return {'format': 'mediaviewer-ios-favorites-v1', 'offset': str(count),
                    'retryUntil': str(max(count, entry.favorites_retry_until)),
                    'skipSizes': 'yes' if entry.favorites_skip_sizes else 'no',
                    'skipped': str(entry.favorites_skipped), 'anchor': str(anchor),
                    'anchorSHA1': entry.favorites_digests[anchor - 1] if anchor else ''}

    def favorites_batches(self, key):
        with self._lock:
            entry = self._favorites_entry(key)
            if entry is None or entry.favorites_total is None:
                return []
            offset = len(entry.favorites_digests)
            total = entry.favorites_total
            retry_until = min(total, max(offset, entry.favorites_retry_until))
        ranges = [(index, index + 1) for index in range(offset, retry_until)]
        ranges.extend((index, min(total, index + FAVORITES_BATCH_SIZE))
                      for index in range(retry_until, total, FAVORITES_BATCH_SIZE))
        # Send both boundaries and counts as text. Shortcuts only converts the list indexes to numbers.
        return [{'offset': str(start), 'first': str(start + 1), 'last': str(end), 'count': str(end - start)}
                for start, end in ranges]

    def note_favorites_read(self, key, offset, count, phase):
        with self._lock:
            entry = self._favorites_entry(key)
            if (entry is None or entry.favorites_total is None or entry.favorites_complete
                    or offset != len(entry.favorites_digests) or not 1 <= count <= FAVORITES_BATCH_SIZE
                    or offset + count > entry.favorites_total or phase not in ('hash', 'sizes')):
                raise ValueError('Не совпал этап чтения. Продолжите со страницы QR.')
            entry.favorites_read = offset, count, phase
            entry.receipt_deadline = time.monotonic() + RECEIPT_SECONDS
        logging.getLogger('uvicorn.error').warning('iPhone Favorites reading %s at %d, count %d', phase, offset + 1, count)

    def retry_favorites(self, key):
        with self._lock:
            entry = self._favorites_entry(key)
            if entry is None or entry.favorites_read is None:
                return 'Выгрузку можно продолжить с сохранённого места.'
            offset, count, phase = entry.favorites_read
            if phase == 'sizes':
                entry.favorites_skip_sizes = True
                message = 'Фото не отдало размер файла. Продолжим выгрузку SHA‑1 без размеров.'
            elif count > 1:
                entry.favorites_retry_until = offset + count
                message = f'Фото прервало чтение. Повторим эту пачку по одному снимку с позиции {offset + 1}.'
            else:
                self._append_favorites(entry, [''], entry.favorites_total, [0], skipped=1)
                message = f'Снимок на позиции {offset + 1} не прочитался отдельно. Он пропущен, остальные можно выгрузить.'
            entry.favorites_read = None
            entry.receipt_deadline = time.monotonic() + RECEIPT_SECONDS
        logging.getLogger('uvicorn.error').warning('iPhone Favorites recovery: %s at %d, count %d', phase, offset + 1, count)
        return message

    def favorites_progress(self, key):
        with self._lock:
            entry = self._favorites_entry(key)
            if entry is None:
                return {'recorded': 0, 'total': None, 'complete': False, 'started': False}
            result = {'recorded': len(entry.favorites_digests) - entry.favorites_skipped,
                      'total': entry.favorites_total, 'complete': entry.favorites_complete, 'started': True}
            if entry.favorites_skipped:
                result['skipped'] = entry.favorites_skipped
            return result

    def record_favorites(self, key, digests, offset, total, sizes=None):
        end = offset + len(digests)
        if not 0 <= offset <= end <= total <= FAVORITES_BODY_LIMIT // 41:
            raise ValueError('Некорректный диапазон отчёта')
        with self._lock:
            entry = self._favorites_entry(key)
            if entry is None:
                raise ValueError('Ссылка на выгрузку истекла')
            if entry.favorites_total is not None and (entry.favorites_total != total or
                    (entry.favorites_sizes is None) != (sizes is None)):
                raise ValueError('Параметры выгрузки изменились. Откройте новый QR.')
            recorded = len(entry.favorites_digests)
            if offset < recorded or entry.favorites_complete:
                if (end > recorded or entry.favorites_digests[offset:end] != digests or
                        (sizes is not None and entry.favorites_sizes[offset:end] != sizes)):
                    raise ValueError('По этому QR уже получен другой отчёт. Откройте новый QR.')
                entry.receipt_deadline = time.monotonic() + RECEIPT_SECONDS
                return end
            if offset != recorded:
                raise ValueError('Следующая часть отчёта пришла не по порядку')
            if digests and entry.favorites_read is not None and len(digests) != entry.favorites_read[1]:
                raise ValueError('Количество SHA‑1 не совпало с размером пачки')
            if digests or total == 0:
                self._append_favorites(entry, digests, total, sizes)
                entry.favorites_read = None
            else:
                entry.favorites_total = total
                if sizes is not None and entry.favorites_sizes is None:
                    entry.favorites_sizes = []
            entry.receipt_deadline = time.monotonic() + RECEIPT_SECONDS
            return end

    def _append_favorites(self, entry, digests, total, sizes, *, skipped=0):
        combined = entry.favorites_digests + digests
        combined_sizes = None if sizes is None else (entry.favorites_sizes or []) + sizes
        skipped_total = entry.favorites_skipped + skipped
        if len(combined) == total:
            valid = [index for index, digest in enumerate(combined) if digest]
            valid_sizes = None if combined_sizes is None else [combined_sizes[index] for index in valid]
            self._save_favorites(entry.favorites_path, [combined[index] for index in valid], valid_sizes,
                                 skipped=skipped_total)
            entry.favorites_complete = True
        entry.favorites_total = total
        entry.favorites_digests = combined
        entry.favorites_sizes = combined_sizes
        entry.favorites_skipped = skipped_total

    @staticmethod
    def _save_favorites(path, digests, sizes=None, *, skipped=0):
        payload = {'algorithm': 'SHA-1', 'collection': 'iPhone Favorites', 'count': len(digests),
                   'received_at': datetime.now(timezone.utc).isoformat(), 'sha1': digests}
        if sizes is not None:
            payload['sizes'] = sizes
        if skipped:
            payload['skipped'] = skipped
        report = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False)
        temporary = Path(report.name)
        try:
            with report:
                json.dump(payload, report, indent=2)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _decimal_count(value):
    if not isinstance(value, str):
        raise ValueError('Некорректный номер части отчёта')
    value = value.translate(str.maketrans('', '', ' \u00a0\u202f'))
    if not re.fullmatch(r'[0-9]{1,6}', value):
        raise ValueError('Некорректный номер части отчёта')
    return int(value)


def _basket_matches(targets, names, digests):
    indices = {}
    for index, digest in enumerate(digests, 1):
        if digest in targets:
            indices.setdefault(digest, []).append(index)
    matches = []
    missing = []
    ambiguous = 0
    for digest, size in targets.items():
        hits = indices.get(digest, [])
        if len(hits) == 1:
            matches.append({'index': str(hits[0]), 'digest': digest, 'name': names[digest]})
        elif hits:
            ambiguous += 1
        else:
            missing.append(size)
    # Older installed shortcuts expect the error key. An empty list passes zero
    # items to their If action instead of passing one empty text item.
    return {'status': 'ok', 'matched': str(len(matches)), 'matches': matches, 'missingSizes': size_keys(missing),
            'missing': len(missing), 'ambiguous': ambiguous, 'error': []}


def favorites_progress(token):
    return (_server.favorites_progress(token) if _server else
            {'recorded': 0, 'total': None, 'complete': False, 'started': False})


def favorite_shortcut_name(directory):
    names = (FAVORITES_SHORTCUT_NAME, PREVIOUS_FAVORITES_SHORTCUT_NAME, 'Media Viewer - Favorites v3')
    return next((name for name in names if (directory / f'{name}.shortcut').is_file()), 'Media Viewer - Favorites v2')


def _favorites_run_url(base, shortcut_name):
    return 'shortcuts://x-callback-url/run-shortcut?' + urlencode({
        'name': shortcut_name, 'input': 'text', 'text': f'{base}/favorites',
        'x-error': f'{base}/favorites-error',
    }, quote_via=quote)


def create_handoff(manifest, shortcut, *, journal=None, source=None, favorites_path=None):
    global _server
    address = _lan_address()
    with _server_lock:
        if _server is not None and _server.server_address[0] != address:
            _server.shutdown()
            _server.server_close()
            _server = None
        if _server is None:
            _server = _HandoffServer(address, shortcut, journal)
            threading.Thread(target=_server.serve_forever, daemon=True, name='iphone-handoff').start()
        elif journal is not None and _server.journal is None:
            _server.journal = journal
        url = _server.publish(manifest, source, favorites_path=favorites_path)
    image = io.BytesIO()
    qrcode.make(url, box_size=8).save(image, format='PNG')
    return {'url': url, 'expires_in': EXPIRY_SECONDS,
            'qr': 'data:image/png;base64,' + base64.b64encode(image.getvalue()).decode('ascii')}
