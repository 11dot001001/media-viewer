// Run: node tools/test_video_preview.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
const timers = new Map(), listeners = new Map(), requests = [], revoked = [];
let timerId = 0, objectId = 0, fail = false, pending = false;
const classes = new Set();
const container = { append(image) { image.attached = true; } };
const tile = {
  dataset: { id: '7' }, isConnected: true,
  matches: () => true,
  classList: { add: c => classes.add(c), remove: c => classes.delete(c) },
};
const state = {
  root: 'photos', source: { kind: 'folder' }, tools: { ffmpeg: true },
  byId: new Map([[7, { id: 7, k: 'v', v: 123 }]]),
};
const context = vm.createContext({
  S: state, $: () => container, AbortController,
  matchMedia: () => ({ matches: false }),
  document: {
    hidden: false,
    createElement: () => ({ remove() { this.attached = false; } }),
    addEventListener: (name, fn) => listeners.set(name, fn),
  },
  window: { addEventListener: (name, fn) => listeners.set(name, fn) },
  Image: class { async decode() {} },
  URL: { createObjectURL: () => `blob:${++objectId}`, revokeObjectURL: url => revoked.push(url) },
  setTimeout: fn => { timers.set(++timerId, fn); return timerId; },
  clearTimeout: id => timers.delete(id),
  fetch: async (url, options) => {
    requests.push({ url, signal: options.signal });
    if (pending) return new Promise((_, reject) => options.signal.addEventListener('abort', () => reject(new Error('Aborted'))));
    return { ok: !fail, blob: async () => ({}) };
  },
});
vm.runInContext(source.slice(source.indexOf('let videoHover = null;')), context);
const run = code => vm.runInContext(code, context);
context.tile = tile;
async function tick() {
  const [id, fn] = timers.entries().next().value;
  timers.delete(id);
  await fn();
}

(async () => {
  run('startVideoHover(tile)');
  assert.equal(requests.length, 0, 'brief hover must not load frames');
  run('stopVideoHover()');
  assert.equal(timers.size, 0);

  run('startVideoHover(tile)');
  await tick();
  assert.match(requests[0].url, /\/7\/0\?v=123$/);
  assert(classes.has('video-previewing'));
  assert.equal(timers.size, 1, 'only schedule another frame after the previous one loads');
  await tick();
  assert.match(requests[1].url, /\/7\/1\?v=123$/);
  assert(revoked.includes('blob:1'));
  listeners.get('scroll')();
  assert.equal(classes.size, 0);
  assert.equal(timers.size, 0);
  assert(requests[1].signal.aborted);
  assert(revoked.includes('blob:2'));

  fail = true;
  run('startVideoHover(tile)');
  await tick();
  assert.equal(classes.size, 0, 'failed frame must preserve the original cover');
  assert.equal(timers.size, 0, 'do not retry an unavailable preview');
  fail = false;

  pending = true;
  run('startVideoHover(tile)');
  const loading = tick();
  run('stopVideoHover()');
  await loading;
  assert.equal(classes.size, 0, 'late requests must not revive a stopped preview');
  assert.equal(timers.size, 0);

  state.source.kind = 'phone';
  run('startVideoHover(tile)');
  assert.equal(timers.size, 0, 'hover must not download a phone file');
  state.source.kind = 'folder';
  state.byId.get(7).k = 'i';
  run('startVideoHover(tile)');
  assert.equal(timers.size, 0, 'photos must not request video frames');
  console.log('Video hover preview checks passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
