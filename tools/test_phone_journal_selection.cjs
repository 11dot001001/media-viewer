const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
const journal = source.slice(source.indexOf('const J = {'), source.indexOf('function renderVideoFrames('));

test('offers QR in the trash toolbar while the journal is closed', () => {
  const view = {};
  const renderTrash = source.slice(source.indexOf('let iosDeletedTimer ='), source.indexOf('let MAP ='));
  vm.runInNewContext(renderTrash + '\nrenderTrash();', {
    $: () => view, S: { items: [], source: { kind: 'folder' }, trashTarget: 'recycle', journal: 0, stats: {} },
    J: { open: false }, sortList: items => items, plural: String, fmtSize: String, PHONE_ICON: '',
    findRunning: () => false, journalPhoneHTML: () => '<details></details>',
    statsCardHTML: () => '', emptyHTML: () => '', attachLazy() {},
  });
  assert.match(view.innerHTML, /data-act="trash-ios-handoff"[^>]*>Открыть на iPhone по QR<\/button>[\s\S]*<details>/);
});

test('marks only basket items confirmed by an iPhone receipt', async () => {
  const phonePoll = source.slice(source.indexOf('let iosDeletedTimer ='), source.indexOf('function renderTrash('));
  const tile = source.slice(source.indexOf('function isIOSFavorite('), source.indexOf('function daysHTML('));
  const items = [{ id: 21, st: 2, ph: 'old USB result' }, { id: 23, st: 2 }];
  let rendered = 0, refreshedStats = 0, latest = 10;
  const context = vm.createContext({
    S: { root: 'photos', view: 'trash', source: { kind: 'folder' }, items, selected: new Set(),
      iosDeleted: { source: null, ids: new Set() } },
    api: async url => {
      assert.equal(url, '/api/trash/ios-deleted');
      return { source: 'photos', ids: [21], latest };
    },
    renderTrash() { rendered++; }, loadStats() { refreshedStats++; }, setTimeout: () => 1,
    fileName: () => 'IMG.HEIC', thumbUrl: () => '/thumb', phoneThumbUrl: () => '/phone-thumb',
    fmtSize: String, esc: String, PHONE_ICON: '',
  });
  vm.runInContext(phonePoll + tile, context);
  await vm.runInContext('refreshTrashIOSDeletions()', context);
  assert.equal(rendered, 1);
  assert.match(vm.runInContext('tileHTML(S.items[0])', context), /Удалено с iPhone/);
  assert.doesNotMatch(vm.runInContext('tileHTML(S.items[0])', context), /Есть на телефоне/);
  assert.doesNotMatch(vm.runInContext('tileHTML(S.items[1])', context), /Удалено с iPhone/);
  latest = 20;
  await vm.runInContext('refreshTrashIOSDeletions()', context);
  assert.equal(refreshedStats, 2);
  assert.equal(rendered, 1);
  vm.runInContext("S.root = 'other photos'", context);
  assert.doesNotMatch(vm.runInContext('tileHTML(S.items[0])', context), /Удалено с iPhone/);
});

test('adds confirmed QR bytes to phone totals and shows them in cleanup history', async () => {
  const statistics = source.slice(source.indexOf('function statTotals('), source.indexOf('let findTimer ='));
  const stats = { source: 'photos', totals: [
    { source: 'photos', what: 'phone', bytes: 1000, files: 10 },
    { source: 'photos', what: 'ios_photos', bytes: 400, files: 3, sessions: 1, unknown_size_files: 0 },
  ], history: [{ what: 'ios_photos', bytes: 400, files: 3, at: 1, unknown_size_files: 0 }] };
  let modal;
  const context = vm.createContext({
    S: { stats, source: { kind: 'folder' } }, fmtSize: bytes => `${bytes} Б`, plural: (n, item) => `${n} ${item}`,
    loadStats() {}, confirmModal: (_title, html) => { modal = html; }, esc: String,
  });
  vm.runInContext(statistics, context);
  const card = vm.runInContext('statsCardHTML()', context);
  assert.match(card, /Освобождено на телефоне<\/div><div class="stat-v">1400 Б/);
  assert.match(card, /13 объект · 400 Б по QR/);
  await vm.runInContext('statsModal()', context);
  assert.match(modal, /<td>1400 Б<\/td><td>13<\/td>/);
  assert.match(modal, /iPhone → «Удалены недавно»<\/td>\s*<td>400 Б<\/td>/);
  stats.totals[1].unknown_size_files = 1;
  assert.match(vm.runInContext('statsCardHTML()', context), /≥ 1400 Б/);
});

test('puts Favorites in the phone menu and displays hearts only in the matching library', () => {
  const dialog = source.slice(source.indexOf('async function phoneDialog('), source.indexOf('async function confirmCopy('));
  assert.match(dialog, /phoneIOSFavorites[^>]*>♥ Импортировать «Избранное» с iPhone/);
  assert.doesNotMatch(source.slice(source.indexOf('function renderTrash('), source.indexOf('let MAP =')), /ios-favorites-qr/);
  const tile = source.slice(source.indexOf('function isIOSFavorite('), source.indexOf('function daysHTML('));
  const context = vm.createContext({
    S: { root: 'photos', view: 'grid', selected: new Set(), iosFavorites: { source: 'photos', ids: new Set([9]) } },
    fileName: () => 'renamed.HEIC', thumbUrl: () => '/thumb', fmtSize: String, esc: String,
  });
  vm.runInContext(tile, context);
  assert.match(vm.runInContext('tileHTML({ id: 9, st: 0 })', context), /ios-favorite/);
  assert.doesNotMatch(vm.runInContext('tileHTML({ id: 10, st: 0 })', context), /ios-favorite/);
  assert.doesNotMatch(vm.runInContext("S.root = 'another folder'; tileHTML({ id: 9, st: 0 })", context), /ios-favorite/);
});

test('shows every favorited frame in series previews and counts them on a collapsed series', () => {
  const tile = source.slice(source.indexOf('function isIOSFavorite('), source.indexOf('function daysHTML('));
  const series = source.slice(source.indexOf('function renderSeries('), source.indexOf('function dupGroups('));
  const frames = Array.from({ length: 42 }, (_, i) => ({ id: i + 1, s: 7, st: 0, t: i }));
  const view = {};
  const context = vm.createContext({ frames,
    S: { root: 'photos', view: 'series', selected: new Set(), series: new Map([[7, frames]]),
      iosFavorites: { source: 'photos', ids: new Set([2, 42]) } },
    $: () => view, seriesOrder: () => [7], seriesDone: () => false, seriesColor: () => '#fff',
    fileName: () => 'photo.HEIC', thumbUrl: () => '/thumb', fmtSize: String, fmtDT: String, esc: String,
    plural: n => `${n} кадра`,
  });
  vm.runInContext(tile + series + '\nrenderSeries();', context);
  assert.match(view.innerHTML, /2 кадра из серии в «Избранном» iPhone/);
  assert.match(view.innerHTML, /data-id="42"[\s\S]*class="bdg ios-favorite"/);
  assert.doesNotMatch(view.innerHTML, /data-id="41"/);
  assert.match(vm.runInContext('tileHTML(frames[0], { stack: true })', context), /♥ 2/);
  assert.doesNotMatch(vm.runInContext('tileHTML(frames[0])', context), /ios-favorite/);
});

test('refreshes hearts during series review while retaining frame decisions', () => {
  const favorite = source.slice(source.indexOf('function isIOSFavorite('), source.indexOf('function iosFavoriteBadge('));
  const review = source.slice(source.indexOf('function showReview('), source.indexOf('function toggleFrame('));
  const badgeVisibility = new Map(), label = {};
  const badge = { classList: { toggle: (cls, hidden) => badgeVisibility.set(cls, hidden) } };
  const frame = { dataset: { id: '42' }, classList: { toggle() {} } };
  const ids = new Set([42]);
  const decisions = new Map([[42, 2]]);
  const grid = { style: {} };
  const control = { classList: { remove() {}, toggle() {} } };
  const context = vm.createContext({
    S: { root: 'photos', iosFavorites: { source: 'photos', ids } },
    R: { mode: 'series', sid: 7, items: [{ id: 42, t: 0, sb: true, qc: 1, qf: 2 }], dec: decisions },
    $$: selector => selector === '#rGrid .rf' ? [frame] : [],
    $: selector => ({ '.ios-favorite': badge, '.state': label, '#rGrid': grid })[selector] || control,
    seriesOrder: () => [7], seriesDone: () => false, plural: String, fmtDT: String, fmtTime: String,
    setZoom() {},
  });
  vm.runInContext(favorite + review + '\nshowReview();', context);
  assert.match(grid.innerHTML, /class="best-tag"[\s\S]*class="rf-photo-tags"[\s\S]*♥ Избранное[\s\S]*class="eyes-tag"/);
  assert.doesNotMatch(grid.innerHTML.slice(grid.innerHTML.indexOf('class="rf-bar"')), /ios-favorite/);
  assert.equal(badgeVisibility.get('hidden'), false);
  assert.equal(label.textContent, '✕ удалить');
  ids.clear();
  vm.runInContext('refreshReview()', context);
  assert.equal(badgeVisibility.get('hidden'), true);
  assert.equal(decisions.get(42), 2);
});

test('selects confirmed matches once per active search without deleting anything', async () => {
  const requests = [], listeners = new Map();
  const inputs = [{ dataset: { journalId: '2' }, checked: true }];
  const controls = {
    '#journalSelectedCount': {}, '#journalSelectAll': {}, '#journalClearSelection': {}, '#journalDelete': {},
    '#journalIOSCheck': {}, '#journalIOSDeleteList': {}, '#journalIOSQR': {},
  };
  let response;
  const context = vm.createContext({
    S: { root: 'photos', source: { kind: 'folder' } },
    document: { addEventListener(name, handler) { listeners.set(name, handler); } },
    $: selector => controls[selector] || null, $$: () => inputs,
    api: async (url, body) => { requests.push([url, body]); return response; },
    clearTimeout() {}, setTimeout() {}, loadStats() {}, findRunning: () => false,
    esc: String, fmtSize: String, toast: message => assert.fail(message),
  });
  vm.runInContext(journal, context);
  const run = script => vm.runInContext(script, context);
  const found = Array.from({ length: 101 }, (_, index) => ({ id: index + 1, state: 'found' }));
  const items = [...found, { id: 102, state: 'not_found' }, { id: 103, state: 'unconfirmed' }];
  async function load(token, phase, results = items, active = true) {
    response = { active, status: { token, phase }, items: results };
    await run('loadJournalPhone()');
  }

  await load('search-1', 'verify');
  assert.equal(run('J.selected.size'), 0);
  await load('search-1', 'done');
  assert.equal(run('J.selected.size'), 101);
  assert.equal(run('J.selected.has(101)'), true, 'matches beyond the first page are selected');
  assert.equal(run('J.selected.has(102) || J.selected.has(103)'), false);

  run("J.open = true; J.filter = 'found'");
  const html = run('journalPhoneHTML()');
  assert.match(html, /Выбрано 101 из 101/);
  assert.match(html, /data-journal-id="1" checked/);

  inputs[0].checked = false;
  listeners.get('change')({ target: inputs[0] });
  assert.equal(controls['#journalSelectedCount'].textContent, 'Выбрано 100 из 101');
  await load('search-1', 'done');
  assert.equal(run('J.selected.has(2)'), false, 'polling preserves manual deselection');
  run('selectJournalFiles(false)');
  assert.equal(controls['#journalDelete'].disabled, true);
  assert.equal(controls['#journalIOSCheck'].disabled, true);
  assert.equal(controls['#journalIOSDeleteList'].disabled, true);
  assert.equal(controls['#journalIOSQR'].disabled, true);
  await load('search-1', 'done');
  assert.equal(run('J.selected.size'), 0, 'clearing all persists for the same search');
  run('selectJournalFiles(true)');
  assert.equal(inputs[0].checked, true);

  await load('search-1', 'deleting');
  await load('search-1', 'done', [{ id: 2, state: 'found' }, { id: 3, state: 'deleted' }]);
  assert.equal(run('J.selected.size'), 0, 'the deletion result does not select remaining matches again');
  await load('saved-search', 'done', items, false);
  assert.equal(run('J.selected.size'), 0, 'saved read-only results cannot be selected');
  await load('search-2', 'done', [{ id: 9, state: 'found' }]);
  assert.equal(run('J.selected.has(9)'), true);
  assert(requests.every(([url, body]) => url === '/api/phone-journal' && body === undefined));
});

test('exports iPhone lists for the current selection without issuing delete', async () => {
  const requests = [], downloads = [], dialogs = [];
  const manifest = { format: 'mediaviewer-ios-check-v1', captures: [] };
  const context = vm.createContext({
    S: { root: 'photos' }, Blob,
    document: {
      addEventListener() {},
      createElement: () => ({ click() { downloads.push(this.download); } }),
    },
    URL: {
      createObjectURL(blob) { assert.equal(blob.type, 'application/json'); return 'blob:manifest'; },
      revokeObjectURL() {},
    },
    api: async (url, body) => {
      requests.push([url, JSON.stringify(body)]);
      return url.endsWith('/ios-handoff') ? { qr: 'data:image/png;base64,test', expires_in: 600 } : manifest;
    },
    esc: String, confirmModal: async (...args) => { dialogs.push(args); },
    clearTimeout() {}, setTimeout() {}, loadStats() {}, toast: message => assert.fail(message),
  });
  vm.runInContext(journal, context);
  await vm.runInContext(`
    J.source = S.root;
    J.data = { active: true, status: { token: 'current', phase: 'done' },
      items: [{ id: 1, state: 'found' }, { id: 2, state: 'found' }, { id: 3, state: 'unconfirmed' }] };
    J.selected = new Set([2, 3]);
    downloadJournalIOSList();
  `, context);
  await vm.runInContext('downloadJournalIOSList(true)', context);
  await vm.runInContext('showJournalIOSQR()', context);
  const selection = '{"ids":[2],"token":"current"}';
  assert.deepEqual(requests, [
    ['/api/phone-journal/ios-check', selection], ['/api/phone-journal/ios-deletion-list', selection],
    ['/api/phone-journal/ios-handoff', selection],
  ]);
  assert.deepEqual(downloads, ['Media Viewer — сверка iPhone.json', 'Media Viewer — список для удаления из Фото.json']);
  assert.match(dialogs[0][1], /data:image\/png;base64,test/);
});

test('can upload a prepared deletion list without a phone search', async () => {
  const requests = [], dialogs = [], submit = {};
  const manifest = { format: 'mediaviewer-ios-delete-v3', windows: [{ captures: [{}] }] };
  const input = { files: [{ text: async () => JSON.stringify(manifest) }], addEventListener() {} };
  const context = vm.createContext({
    S: { root: 'photos' }, document: { addEventListener() {} },
    $: selector => selector === '#journalIOSFile' ? input : submit,
    api: async (url, body) => {
      requests.push([url, JSON.stringify(body)]);
      return { qr: 'data:image/png;base64,test', expires_in: 600 };
    },
    esc: String, confirmModal: async (...args) => { dialogs.push(args); return true; },
    loadStats() {},
    toast: message => assert.fail(message),
  });
  vm.runInContext(journal, context);
  await vm.runInContext('showJournalIOSQR()', context);
  assert.deepEqual(requests, [['/api/phone-journal/ios-handoff-file', JSON.stringify(manifest)]]);
  assert.match(dialogs[0][1], /type="file"/);
  assert.match(dialogs[1][1], /data:image\/png;base64,test/);
  assert.equal(submit.disabled, false);
});

test('makes QR from the current basket without asking for a file', async () => {
  const requests = [], dialogs = [];
  let removed = false, refreshed = false;
  const context = vm.createContext({
    S: { root: 'photos', items: [{ id: 21, st: 2 }, { id: 22, st: 1 }, { id: 23, st: 2 }] },
    document: { addEventListener() {} },
    api: async (url, body) => {
      requests.push([url, JSON.stringify(body)]);
      return { qr: 'data:image/png;base64,test', expires_in: 600, count: 2 };
    },
    esc: String, plural: String, confirmModal: async (...args) => { dialogs.push(args); },
    loadStats() { refreshed = true; },
    toast: (_, error) => {
      assert.equal(error, false);
      return { remove() { removed = true; } };
    },
  });
  vm.runInContext(journal, context);
  await vm.runInContext('showTrashIOSQR()', context);
  assert.deepEqual(requests, [['/api/trash/ios-handoff', '{"source":"photos","ids":[21,23]}']]);
  assert.equal(removed, true);
  assert.equal(refreshed, true);
  assert.equal(dialogs.length, 1);
  assert.match(dialogs[0][1], /data:image\/png;base64,test/);
  assert.doesNotMatch(dialogs[0][1], /type="file"/);
});
