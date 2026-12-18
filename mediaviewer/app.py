"""HTTP API + раздача интерфейса."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Literal
from contextlib import closing
from datetime import datetime

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from . import ai, events, gemma, matching, media, ocr, people, quality, trash
from .ios_handoff import BASKET_SHORTCUT_NAME, FAVORITES_REPORT, SHORTCUT_NAME, create_handoff, favorite_shortcut_name, favorites_progress
from .journal import Journal
from .library import Library
from .phone import FolderDevice, PhoneLibrary, WpdDevice, PHONE_IO_LOCK
from .phonefind import PhoneFinder, JournalPhoneFinder, ios_trash_manifest

BASE = Path(__file__).resolve().parent.parent
STATIC = BASE / "static"
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
RECENT_FILE = DATA / "recent.json"

# Модели по смыслу (категории, поиск, красота кадра): работает одна, выбранная на странице «AI»
MODELS = {ai.MODEL: ai.Manager(DATA), ai.GEMMA: gemma.manager(DATA)}
FACES = ai.faces_manager(DATA)  # модели лиц: оценка кадра
OCR = ocr.OcrManager(DATA)  # текст на снимках: распознавание Windows, ставятся только пакеты winrt


def semantic() -> ai.Manager:
    return MODELS[ai.active_model(DATA)]

app = FastAPI(title="Media Viewer")
app.add_middleware(GZipMiddleware, minimum_size=2048)


@app.middleware("http")
async def no_stale_ui(request, call_next):
    """Интерфейс (app.js, style.css) браузер должен перепроверять: иначе после обновления остаётся старая версия."""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response
app.mount("/static", StaticFiles(directory=STATIC), name="static")

_lib: Library | None = None
_journal_finder: JournalPhoneFinder | None = None


def lib() -> Library:
    if _lib is None:
        raise HTTPException(409, "Папка не открыта")
    return _lib


def _recent() -> list[str]:
    try:
        return json.loads(RECENT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _push_recent(path: str) -> None:
    items = [path] + [p for p in _recent() if p.lower() != path.lower()]
    RECENT_FILE.write_text(json.dumps(items[:10], ensure_ascii=False), encoding="utf-8")


def open_library(path: str) -> Library:
    global _lib
    p = Path(path).expanduser()
    if not p.is_dir():
        raise HTTPException(400, f"Папка не найдена: {path}")
    if _lib is not None:
        if _lib.kind == "folder" and _lib.root == p.resolve():
            _lib.start_scan()
            return _lib
        _lib.stop()
    _lib = Library(p, DATA)
    _lib.start_scan()
    _push_recent(str(_lib.root))
    return _lib


# ---------------------------------------------------------------- модели

class OpenReq(BaseModel):
    path: str


class PhoneReq(BaseModel):
    name: str | None = None
    path: str | None = None  # parsing name устройства из /api/phones
    folder: str | None = None  # папка вместо телефона (для проверки и карт памяти)
    roots: list[str] | None = None  # с какими папками сверять (None — со всеми)


class RefsReq(BaseModel):
    roots: list[str] | None = None  # None — все папки


class StatusReq(BaseModel):
    ids: list[int]
    status: int


class SettingsReq(BaseModel):
    series_gap: float | None = None
    series_dist: int | None = None
    series_keep: str | None = None


# ---------------------------------------------------------------- маршруты

@app.get("/")
def index():
    # к ссылкам на app.js и style.css добавляем версию файла — браузер не возьмёт старую копию из кэша
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for name in ("app.js", "events.js", "stats.js", "style.css"):
        v = int((STATIC / name).stat().st_mtime)
        html = html.replace(f"/static/{name}\"", f"/static/{name}?v={v}\"")
    return Response(html, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/api/state")
def state():
    s = _lib.settings() if _lib else None
    return {
        "root": _lib.title if _lib else None,
        "source": {"kind": _lib.kind, "title": _lib.title} if _lib else None,
        "journal": _lib.journal.count() if _lib else 0,
        "recent": _recent(),
        "scan": dict(_lib.status, scanning=_lib.scanning) if _lib else None,
        "settings": s.__dict__ if s else None,
        "trash_target": _lib.trash_target() if _lib else None,
        "tools": {"ffmpeg": bool(media.FFMPEG), "heif": media.HEIF_OK, "raw": media.rawpy is not None},
        "ai": {"ready": semantic().ready(), "labels": _ai_labels()},
    }


@app.get("/api/scan")
def scan_status():
    return dict(lib().status, scanning=lib().scanning)


@app.post("/api/open")
def api_open(req: OpenReq):
    open_library(req.path)
    return state()


@app.get("/api/phones")
def phones():
    try:
        return {"devices": WpdDevice.list_devices()}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"Не удалось получить список устройств: {e}") from e


@app.post("/api/open-phone")
def api_open_phone(req: PhoneReq):
    global _lib
    if req.folder:
        if not Path(req.folder).is_dir():
            raise HTTPException(400, f"Папка не найдена: {req.folder}")
        device = FolderDevice(Path(req.folder), req.name)
    elif req.path:
        device = WpdDevice(req.path, req.name)
    else:
        raise HTTPException(400, "Не указано устройство")
    if _lib is not None:
        _lib.stop()
    _lib = PhoneLibrary(device, DATA)
    _lib.set_ref_roots(req.roots)
    _lib.start_scan()
    return state()


class FindReq(BaseModel):
    everywhere: bool = False
    wide: bool = False  # поиск по дате с окном ±26 ч для не найденных


class JournalFindReq(BaseModel):
    date: str | None = None
    latest: bool = False


class JournalSelectionReq(BaseModel):
    ids: list[int]
    token: str


class TrashIOSHandoffReq(BaseModel):
    ids: list[int]
    source: str


class IOSCapture(BaseModel):
    filenames: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)
    sha1: list[Annotated[str, Field(pattern=r'^[0-9a-f]{40}$')]] = Field(min_length=1)
    size: int | None = Field(default=None, ge=0, le=2**63 - 1)


class IOSWindow(BaseModel):
    start: str = Field(alias='from')
    to: str
    captures: list[IOSCapture] = Field(min_length=1)
    kind: Literal['image', 'video', ''] | None = None


IOSHashList = Annotated[str, Field(pattern=r'^[0-9a-f]{40}(\|[0-9a-f]{40})*$')]


class IOSSearchRange(BaseModel):
    id: str = Field(pattern=r'^\d+$')
    start: str = Field(alias='from')
    to: str
    needed: IOSHashList


class IOSSearchTarget(BaseModel):
    sha1: str = Field(pattern=r'^[0-9a-f]{40}$')
    name: str
    ranges: str = Field(pattern=r'^\d+(\|\d+)*$')


class IOSSearchStage(BaseModel):
    queries: list[IOSSearchRange]
    targets: list[IOSSearchTarget]
    stage: Literal['narrow', 'final'] = Field(alias='pass')


class IOSSearchGroup(BaseModel):
    kind: Literal['image', 'video', '']
    digests: IOSHashList
    stages: list[IOSSearchStage]


class IOSDeletionList(BaseModel):
    format: Literal['mediaviewer-ios-delete-v3', 'mediaviewer-ios-basket-v1', 'mediaviewer-ios-basket-v2']
    windows: list[IOSWindow] = Field(min_length=1)
    search: list[IOSSearchGroup] | None = None


@app.post('/api/phone-journal/search')
def journal_phone_search(req: JournalFindReq):
    global _journal_finder
    lb = lib()
    if lb.kind != 'folder':
        raise HTTPException(409, 'Откройте папку, из которой удалялись файлы')
    if req.latest and req.date:
        raise HTTPException(400, 'Выберите дату съёмки или последнее удаление')
    if (_journal_finder and _journal_finder.running) or (lb.finder and lb.finder.running):
        raise HTTPException(409, 'Дождитесь завершения операции с телефоном')
    if req.date:
        try:
            datetime.strptime(req.date, '%Y-%m-%d')
        except ValueError:
            raise HTTPException(400, 'Дата должна быть в формате ГГГГ-ММ-ДД')
    if not PHONE_IO_LOCK.acquire(blocking=False):
        raise HTTPException(409, 'Телефон занят другой операцией')
    try:
        _journal_finder = JournalPhoneFinder(lb, DATA, req.date, latest=req.latest)
        _journal_finder.start()
    finally:
        PHONE_IO_LOCK.release()
    return {'started': True}


@app.get('/api/phone-journal')
def journal_phone_state():
    if _journal_finder and _journal_finder.lib.title == lib().title:
        return {**_journal_finder.snapshot(), 'active': True}
    path = DATA / 'phone-journal-search.json'
    if path.exists():
        saved = json.loads(path.read_text(encoding='utf-8'))
        if saved.get('source') == lib().title:
            return {**saved, 'active': False}
    return {'status': {'phase': 'idle'}, 'items': [], 'active': False}


@app.get('/api/phone-journal/thumb/{mid}')
def journal_phone_thumb(mid: int, phone: bool = False):
    data = (_journal_finder.thumbs.get(mid) if _journal_finder else None) if phone else lib().journal.thumb(mid)
    if not data:
        raise HTTPException(404)
    return Response(data, media_type='image/jpeg', headers={'Cache-Control': 'no-store'})


def _journal_selection(req):
    if not _journal_finder or _journal_finder.lib is not lib():
        raise HTTPException(409, 'Повторите поиск в текущей папке')
    if req.token != _journal_finder.token:
        raise HTTPException(409, 'Результаты поиска изменились. Обновите страницу и проверьте выбор заново')
    return _journal_finder


@app.post('/api/phone-journal/delete')
def journal_phone_delete(req: JournalSelectionReq):
    finder = _journal_selection(req)
    if not PHONE_IO_LOCK.acquire(blocking=False):
        raise HTTPException(409, 'Телефон занят другой операцией')
    try:
        finder.delete_selected(req.ids)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    finally:
        PHONE_IO_LOCK.release()
    return {'started': True}


@app.post('/api/phone-journal/ios-check')
def journal_phone_ios_check(req: JournalSelectionReq):
    return _journal_ios_manifest(req, for_deletion=False)


@app.post('/api/phone-journal/ios-deletion-list')
def journal_phone_ios_deletion_list(req: JournalSelectionReq):
    return _journal_ios_manifest(req, for_deletion=True)


@app.post('/api/phone-journal/ios-handoff')
def journal_phone_ios_handoff(req: JournalSelectionReq):
    library = lib()
    return _ios_handoff(_journal_ios_manifest(req, for_deletion=True), library)


@app.post('/api/phone-journal/ios-handoff-file')
def journal_phone_ios_handoff_file(req: IOSDeletionList):
    if req.format == 'mediaviewer-ios-basket-v2' and req.search is None:
        raise HTTPException(422, 'В списке отсутствует план поиска по времени съёмки')
    return _ios_handoff(req.model_dump(by_alias=True, exclude_none=True))


@app.post('/api/trash/ios-handoff')
def trash_ios_handoff(req: TrashIOSHandoffReq):
    library = lib()
    if library.kind != 'folder' or req.source != str(library.root):
        raise HTTPException(409, 'Папка в Media Viewer изменилась. Обновите Корзину отбора')
    try:
        compact = (DATA / f'{BASKET_SHORTCUT_NAME}.shortcut').is_file()
        manifest = ios_trash_manifest(library, req.ids, compact=compact)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    if _lib is not library:
        raise HTTPException(409, 'Папка в Media Viewer изменилась. Обновите Корзину отбора')
    handoff = _ios_handoff(manifest, library)
    return {**handoff, 'count': sum(len(window['captures']) for window in manifest['windows'])}


@app.post('/api/phone/ios-favorites-qr')
def ios_favorites_qr():
    if not (DATA / f'{favorite_shortcut_name(DATA)}.shortcut').is_file():
        raise HTTPException(503, 'Подписанная команда для «Избранного» недоступна')
    try:
        return create_handoff({}, DATA / f'{SHORTCUT_NAME}.shortcut', favorites_path=DATA / FAVORITES_REPORT)
    except OSError as e:
        raise HTTPException(409, f'Не удалось открыть ссылку для iPhone. {e}') from e


@app.get('/api/phone/ios-favorites')
def ios_favorites_report():
    report = DATA / FAVORITES_REPORT
    if not report.is_file():
        raise HTTPException(404, 'Сначала отправьте хэши с iPhone')
    return FileResponse(report, filename=FAVORITES_REPORT, media_type='application/json',
                        headers={'Cache-Control': 'no-store'})


@app.get('/api/phone/ios-favorites-progress')
def ios_favorites_progress(token: Annotated[str, Query(pattern=r'^[A-Za-z0-9_-]{32}$')]):
    return favorites_progress(token)


@app.get('/api/phone/ios-favorites-matches')
def ios_favorites_matches():
    return lib().ios_favorites.snapshot()


def _ios_handoff(manifest, library=None):
    origin = library or _lib
    try:
        return create_handoff(manifest, DATA / f'{SHORTCUT_NAME}.shortcut',
                              journal=origin.journal if origin else None, source=origin.title if origin else None)
    except (ValueError, OverflowError) as e:
        raise HTTPException(422, 'Некорректный диапазон времени в списке iPhone') from e
    except OSError as e:
        raise HTTPException(409, f'Не удалось открыть ссылку для iPhone. {e}') from e


def _journal_ios_manifest(req, *, for_deletion):
    if not PHONE_IO_LOCK.acquire(blocking=False):
        raise HTTPException(409, 'Дождитесь завершения операции с телефоном')
    try:
        finder = _journal_selection(req)
        return finder.ios_manifest(req.ids, for_deletion=for_deletion)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    finally:
        PHONE_IO_LOCK.release()


@app.get('/api/phone-journal/history')
def journal_phone_history():
    return lib().journal.phone_history()


@app.post("/api/phone-find")
def phone_find_start(req: FindReq | None = None):
    if _journal_finder and _journal_finder.running:
        raise HTTPException(409, 'Дождитесь завершения поиска или удаления по журналу')
    lb = lib()
    if lb.kind != "folder":
        raise HTTPException(409, "Поиск на телефоне — из корзины папки облака")
    if lb.finder is None or not lb.finder.running:
        lb.finder = PhoneFinder(lb, DATA, everywhere=bool(req and req.everywhere), wide=bool(req and req.wide))
        lb.finder.start()
    return lb.finder.status


@app.get("/api/stats")
def stats():
    """Сколько места освобождено: по всем папкам и история текущей."""
    j = _lib.journal if _lib is not None else Journal(DATA / "journal.db")
    res = j.stats(_lib.title if _lib is not None else None)
    res["source"] = _lib.title if _lib is not None else None
    res["folder_size"] = _lib.status.get("folder_size") if _lib is not None else None
    return res


@app.get("/api/phone-thumb/{mid}")
def phone_thumb(mid: int):
    lb = lib()
    data = lb.finder.thumbs.get(mid) if lb.finder else None
    if not data:
        raise HTTPException(404)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/phone-find")
def phone_find_status():
    lb = lib()
    return lb.finder.status if lb.finder else {"phase": "idle"}


@app.post("/api/phone/allow-copy")
def allow_copy():
    lb = lib()
    if lb.kind != "phone":
        raise HTTPException(409, "Открыт не телефон")
    lb.allow_copy = True
    lb.start_scan()
    return scan_status()


@app.get("/api/refs")
def refs():
    selected = _lib.ref_roots() if _lib is not None and _lib.kind == "phone" else None
    roots = [dict(r, selected=selected is None or r["root"] in selected)
             for r in matching.library_roots(DATA)]
    return {"roots": roots, "journal": Journal(DATA / "journal.db").count()}


@app.post("/api/refs")
def set_refs(req: RefsReq):
    lb = lib()
    if lb.kind != "phone":
        raise HTTPException(409, "Сверка доступна только для телефона")
    if lb.scanning:
        raise HTTPException(409, "Дождитесь окончания сканирования")
    lb.set_ref_roots(req.roots)
    return lb.rematch(premark=True)


@app.post("/api/rescan")
def api_rescan():
    lib().start_scan()
    return scan_status()


@app.get("/api/pick-folder")
def pick_folder():
    """Нативный диалог выбора папки (в отдельном процессе, чтобы не мешать серверу)."""
    code = (
        "import tkinter as tk, tkinter.filedialog as fd\n"
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
        "print(fd.askdirectory(title='Выберите папку с фото и видео', mustexist=True) or '')\n"
    )
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, env=env, timeout=600)
    path = r.stdout.decode("utf-8", "ignore").strip()
    return {"path": str(Path(path)) if path else None}


@app.get("/api/items")
def items():
    # json.dumps напрямую: стандартная сериализация FastAPI на десятках тысяч записей в разы медленнее
    return Response(json.dumps(lib().list_items(), ensure_ascii=False), media_type="application/json")


class EventEditReq(BaseModel):
    root: str
    mode: Literal['events', 'trips'] = 'events'
    action: Literal['rename', 'merge', 'split', 'move', 'reset']
    groups: list[str]
    ids: list[int] = Field(default_factory=list)
    name: str = Field(default='', max_length=120)
    target: str | None = None


@app.get('/api/events')
def event_list(mode: Literal['events', 'trips'] = 'events'):
    library = lib()
    with closing(library.connect()) as c:
        settings = events.preferences(c)
    return dict(root=library.title, groups=events.listing(library, mode), preferences=settings)


class EventPreferencesReq(BaseModel):
    root: str
    min_count: int = Field(default=10, ge=2, le=10000)
    occasion_day: str = ''
    occasion_name: str = Field(default='', max_length=80)


@app.post('/api/event-settings')
def event_settings(req: EventPreferencesReq):
    library = lib()
    if req.root != library.title:
        raise HTTPException(409, 'Открыта другая медиатека.')
    if req.occasion_day:
        try:
            date = datetime.strptime('2000-' + req.occasion_day, '%Y-%m-%d')
        except ValueError as e:
            raise HTTPException(400, 'Проверьте день и месяц памятной даты.') from e
        req.occasion_day = date.strftime('%m-%d')
        if not req.occasion_name.strip():
            raise HTTPException(400, 'Введите название памятной даты.')
    settings = dict(min_count=req.min_count, occasion_day=req.occasion_day,
                    occasion_name=req.occasion_name.strip() if req.occasion_day else '')
    events.save_preferences(library, settings)
    return settings


@app.post('/api/events')
def event_edit(req: EventEditReq):
    library = lib()
    if req.root != library.title:
        raise HTTPException(409, 'Открыта другая медиатека. Обновите список.')
    if req.action != 'merge' and len(req.groups) != 1:
        raise HTTPException(400, 'Выберите одно событие.')
    if req.action in ('rename', 'merge', 'split') and not req.name.strip():
        raise HTTPException(400, 'Введите название события.')
    try:
        return events.edit(library, req.mode, req.action, req.groups, req.ids, req.name.strip(), req.target)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e


@app.get("/api/item/{mid}")
def item(mid: int):
    d = lib().item(mid)
    if not d:
        raise HTTPException(404)
    return d


# Вместо 404 (браузер пишет каждую в консоль): пустая плитка. Не кэшируется — миниатюра может появиться позже.
NO_THUMB = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"/>'


@app.get("/api/thumb/{mid}")
def thumb(mid: int):
    data = lib().thumb(mid)
    if data is None:
        return Response(NO_THUMB, media_type="image/svg+xml", headers={"Cache-Control": "no-store"})
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "max-age=31536000, immutable"})


@app.get("/api/video-frame/{mid}/{slot}")
def video_preview_frame(mid: int, slot: int):
    if not 0 <= slot < 8:
        raise HTTPException(400)
    library = lib()
    info = library.item(mid)
    if not info or info.get("kind") != "video":
        raise HTTPException(404)
    if not media.FFMPEG:
        raise HTTPException(503, "FFmpeg недоступен")
    res = library.file_for_view(mid)
    if not res or not res[0].exists():
        raise HTTPException(404)
    path = res[0]
    import hashlib
    import io
    stamp = path.stat()
    key = hashlib.sha256(f"{path}:{stamp.st_mtime_ns}:{stamp.st_size}:{slot}".encode()).hexdigest()
    cache = DATA / "video-frames"
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / f"{key}.jpg"
    if target.exists():
        return FileResponse(target, media_type="image/jpeg")
    at = max(0, float(info.get("duration") or 0)) * (slot + 0.5) / 8
    try:
        frame = media.video_frame(path, at, size=240)
    except (OSError, subprocess.TimeoutExpired):
        frame = None
    if frame is None:
        raise HTTPException(422, "Не удалось прочитать кадр")
    buf = io.BytesIO()
    frame.save(buf, format="JPEG", quality=80)
    payload = buf.getvalue()
    target.write_bytes(payload)
    return Response(payload, media_type="image/jpeg")


@app.get("/api/file/{mid}")
def file(mid: int):
    try:
        res = lib().file_for_view(mid)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"Не удалось открыть файл: {e}") from e
    if not res or not res[0].exists():
        raise HTTPException(404)
    path, _ = res
    return FileResponse(path, headers={"Cache-Control": "max-age=3600"})


@app.post("/api/status")
def set_status(req: StatusReq):
    if req.status not in (0, 1, 2):
        raise HTTPException(400)
    lib().set_status(req.ids, req.status)
    return {"ok": True}


@app.post("/api/settings")
def set_settings(req: SettingsReq):
    lib().save_settings(req.model_dump())
    lib().regroup()
    return {"settings": lib().settings().__dict__}


class EmptyReq(BaseModel):
    phone: bool = False
    ids: list[int]
    source: str
    token: str


@app.get('/api/trash/selection')
def trash_selection():
    return lib().trash_selection()


@app.get('/api/trash/ios-deleted')
def trash_ios_deleted():
    library = lib()
    ids = library.trash_ios_deleted_ids() if library.kind == 'folder' else []
    return {'source': str(library.root), 'ids': ids, 'latest': library.journal.last_ios_cleanup(library.title)}


@app.post("/api/trash/empty")
def empty_trash(req: EmptyReq | None = None):
    lb = lib()
    if req is None or req.source != str(lb.root):
        raise HTTPException(409, 'Источник изменился. Обновите страницу и подтвердите удаление заново')
    if _journal_finder and _journal_finder.running:
        raise HTTPException(409, 'Дождитесь завершения операции по журналу')
    if not PHONE_IO_LOCK.acquire(blocking=False):
        raise HTTPException(409, 'Телефон занят другой операцией')
    try:
        return lb.empty_trash(phone=req.phone, expected_ids=req.ids, expected_token=req.token)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    finally:
        PHONE_IO_LOCK.release()


@app.post("/api/reveal/{mid}")
def reveal(mid: int):
    p = lib().abs_path(mid)
    if p:
        trash.reveal(p)
    return {"ok": True}


@app.post("/api/open-external/{mid}")
def open_external(mid: int):
    p = lib().abs_path(mid)
    if p:
        trash.open_external(p)
    return {"ok": True}


# ---------------------------------------------------------------- нейросеть (страница «AI»)

def _ai_labels() -> list[dict]:
    return [{"key": k, "label": lbl} for k, lbl, _, _ in ai.LABELS]


def _job(job, counts: dict) -> dict:
    return dict(job.status if job else {"phase": "idle"}, running=bool(job and job.running), **counts)


def _ai_state() -> dict:
    models = {k: m.info() for k, m in MODELS.items()}
    res = dict(models[semantic().name], models=models)  # выбранная модель — в корне ответа, все — в models
    res["labels"] = _ai_labels()
    res["faces"] = FACES.info()
    if _lib is not None:
        res["analysis"] = _job(_lib.analyzer, ai.counts(_lib))
        res["quality"] = _job(_lib.rater, quality.counts(_lib))
        res["reading"] = _job(_lib.reader, ocr.counts(_lib))
    res["ocr"] = OCR.info()
    return res


class ModelReq(BaseModel):
    model: str | None = None  # без модели — выбранная модель по смыслу


def _manager(req: ModelReq | None) -> ai.Manager:
    if req and req.model == ai.FACES:
        return FACES
    if req and req.model == "ocr":
        return OCR
    return MODELS.get(req.model) if req and req.model in MODELS else semantic()


@app.get("/api/ai")
def ai_state():
    return _ai_state()


@app.post("/api/ai/install")
def ai_install(req: ModelReq | None = None):
    m = _manager(req)
    if any(o.busy() for o in (*MODELS.values(), FACES, OCR) if o is not m):
        raise HTTPException(409, "Дождитесь окончания другой установки")
    m.install()
    return _ai_state()


@app.post("/api/ai/remove")
def ai_remove(req: ModelReq | None = None):
    m = _manager(req)
    lb = _lib
    job = None if lb is None else lb.rater if m is FACES else lb.analyzer
    if job is not None and job.running and job.manager is m:
        raise HTTPException(409, "Сначала остановите анализ")
    try:
        m.remove()
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    return _ai_state()


@app.post("/api/ai/model")
def ai_model(req: ModelReq):
    """Выбрать модель по смыслу. Результаты анализа другой модели остаются в индексе — вернуться можно без пересчёта."""
    if req.model not in MODELS:
        raise HTTPException(400, "Неизвестная модель")
    lb = _lib
    if lb is not None and lb.analyzer is not None and lb.analyzer.running:
        raise HTTPException(409, "Сначала остановите анализ")
    ai.set_active_model(DATA, req.model)
    for key, m in MODELS.items():
        if key != req.model:
            m.unload()  # не держать в видеопамяти модель, которой больше не пользуемся
    if lb is not None:
        lb.ai_model = req.model
        lb.ai_version += 1
        lb.regroup()  # у моделей своя красота кадра — ★ в сериях выбираются заново
    return _ai_state()


@app.post("/api/ai/analyze")
def ai_analyze():
    lb = lib()
    m = semantic()
    if not m.ready():
        raise HTTPException(409, "Сначала скачайте модель")
    if lb.scanning:
        raise HTTPException(409, "Дождитесь окончания сканирования папки")
    if lb.analyzer is None or (lb.analyzer.manager is not m and not lb.analyzer.running):
        lb.analyzer = ai.Analyzer(lb, m)
    lb.analyzer.start()
    return _ai_state()


@app.post("/api/ai/stop")
def ai_stop():
    lb = lib()
    if lb.analyzer is not None:
        lb.analyzer.cancel()
    return _ai_state()


class SearchReq(BaseModel):
    q: str


@app.post("/api/ai/search")
def ai_search(req: SearchReq):
    q = req.q.strip()
    if not q:
        return {"hits": []}
    try:
        return {"hits": ai.search(lib(), semantic(), q)}
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e


@app.post("/api/ai/rate")
def ai_rate():
    lb = lib()
    if not FACES.ready():
        raise HTTPException(409, "Сначала скачайте модели лиц")
    if lb.scanning:
        raise HTTPException(409, "Дождитесь окончания сканирования папки")
    if lb.rater is None:
        lb.rater = quality.Rater(lb, FACES)
    lb.rater.start()
    return _ai_state()


@app.post("/api/ai/rate-stop")
def ai_rate_stop():
    lb = lib()
    if lb.rater is not None:
        lb.rater.cancel()
    return _ai_state()


@app.get("/api/ai/similar/{mid}")
def ai_similar(mid: int):
    try:
        return {"hits": ai.similar(lib(), mid)}
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e


@app.post("/api/ai/similar-image")
async def ai_similar_image(request: Request):
    """Поиск по картинке: тело запроса — сам файл (перетащили в окно)."""
    data = await request.body()
    if not data or len(data) > 60 * 1024 * 1024:
        raise HTTPException(400, "Пустой или слишком большой файл")
    try:
        # модель может грузиться пару секунд — не держим остальные запросы
        return {"hits": await run_in_threadpool(ai.similar_to_image, lib(), semantic(), data)}
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e


# ---------------------------------------------------------------- люди (страница «Люди»)

def _people_job_check() -> None:
    lb = lib()
    if lb.rater is not None and lb.rater.running:
        raise HTTPException(409, "Дождитесь окончания оценки кадров")


@app.get("/api/people")
def people_list():
    return people.groups(lib())


@app.get("/api/people/faces/{key}")
def people_faces(key: str):
    return {"faces": people.face_list(lib(), key)}


class PersonReq(BaseModel):
    key: str
    name: str | None = None


@app.post("/api/people/name")
def people_name(req: PersonReq):
    _people_job_check()
    if not (req.name or "").strip():
        raise HTTPException(400, "Пустое имя")
    people.set_name(lib(), req.key, req.name)
    return people.groups(lib())


@app.post("/api/people/hide")
def people_hide(req: PersonReq):
    _people_job_check()
    people.hide(lib(), req.key)
    return people.groups(lib())


@app.post("/api/people/unhide")
def people_unhide():
    _people_job_check()
    people.unhide_all(lib())
    return people.groups(lib())


class FacesReq(BaseModel):
    ids: list[int]


@app.post("/api/people/exclude")
def people_exclude(req: FacesReq):
    _people_job_check()
    people.exclude(lib(), req.ids)
    return people.groups(lib())


@app.get("/api/face/{fid}")
def face(fid: int):
    data = people.face_crop(lib(), fid)
    if data is None:
        return Response(NO_THUMB, media_type="image/svg+xml", headers={"Cache-Control": "no-store"})
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})


# ---------------------------------------------------------------- текст на снимках

@app.post("/api/ai/ocr")
def ai_ocr():
    lb = lib()
    if not OCR.ready():
        raise HTTPException(409, "Сначала установите распознавание текста")
    if lb.scanning:
        raise HTTPException(409, "Дождитесь окончания сканирования папки")
    if lb.reader is None:
        lb.reader = ocr.Reader(lb, OCR)
    lb.reader.start()
    return _ai_state()


@app.post("/api/ai/ocr-stop")
def ai_ocr_stop():
    lb = lib()
    if lb.reader is not None:
        lb.reader.cancel()
    return _ai_state()


@app.post("/api/ocr/search")
def ocr_search(req: SearchReq):
    return {"hits": ocr.search(lib(), req.q)}
