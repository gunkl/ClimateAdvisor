// Issue #1930: the Rooms card for any Home Assistant dashboard (frontend/ca_rooms_card.js). Runs the shipped card in a
// vm with a small fake DOM and a fake `hass`: the card picker entry, the stub config, the files it loads (in order, from
// its own folder, with the version), the catalog for the viewer's language, the service call, drawing into its shadow
// root, the plain errors, the refresh limits and the zone editor. ca_warn.js and ca_rooms_view.js are stand-ins here
// (the real renderer has its own checks); intl-messageformat.iife.js and i18n.js are the shipped files.
// Usage: node tests/rooms_card_1930.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { FRONTEND } from './i18n_node_shim.mjs';

let n = 0;
async function check(name, fn) {
  try { await fn(); n++; } catch (e) { console.error('FAIL ' + name + ': ' + (e && e.stack || e)); process.exit(1); }
}
const flush = async (k = 12) => { for (let i = 0; i < k; i++) await new Promise((r) => setImmediate(r)); };
const catalog = (lang) => JSON.parse(fs.readFileSync(path.join(FRONTEND, 'i18n', 'dashboard', lang + '.json'), 'utf8'));
const EN = catalog('en');
const K = (name) => 'dashboard.rooms_card.' + name; // message keys, built so no line reads like a credential
const ORIGIN = 'http://ha.local';
const CARD_URL = ORIGIN + '/climate_advisor/frontend/ca_rooms_card.js?v=1.0.58';

// ---------- a very small DOM ----------
function makeDom(sb, hooks) {
  class Node {
    constructor(tag) {
      this.tagName = String(tag || '').toUpperCase(); this.children = []; this.attrs = {}; this.listeners = {};
      this._text = ''; this.hidden = false; this.className = ''; this.parentNode = null; this.id = '';
    }
    appendChild(c) { this.children.push(c); c.parentNode = this; if (this === sb.document.head && hooks.onHead) hooks.onHead(c); return c; }
    set textContent(v) { this.children.forEach((c) => { c.parentNode = null; }); this.children = []; this._text = String(v); }
    get textContent() { return this._text + this.children.map((c) => c.textContent).join(''); }
    setAttribute(k, v) { this.attrs[k] = String(v); if (this === sb.document.documentElement) hooks.htmlAttr(k, v); }
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
    hasAttribute(k) { return k in this.attrs; }
    removeAttribute(k) { delete this.attrs[k]; }
    addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
    dispatchEvent(e) { (this.listeners[e.type] || []).forEach((f) => f(e)); return true; }
    get rootNode() { let x = this; while (x.parentNode) x = x.parentNode; return x; }
    find(pred) { if (pred(this)) return this; for (const c of this.children) { const r = c.find(pred); if (r) return r; } return null; }
  }
  class HTMLElement extends Node {
    constructor() { super(''); }
    attachShadow() { this.shadowRoot = new Node('#shadow-root'); this.shadowRoot.host = this; return this.shadowRoot; }
  }
  const registry = new Map();
  sb.HTMLElement = HTMLElement;
  sb.customElements = {
    define(name, cls) { if (registry.has(name)) throw new Error('already defined ' + name); registry.set(name, cls); },
    get(name) { return registry.get(name); },
  };
  sb.CustomEvent = class CustomEvent { constructor(type, init) { this.type = type; Object.assign(this, init || {}); } };
  sb.document = {
    head: new Node('head'),
    documentElement: new Node('html'),
    createElement(tag) {
      const Cls = registry.get(tag);
      if (Cls) { const el = new Cls(); el.tagName = tag.toUpperCase(); return el; }
      return new Node(tag);
    },
  };
}

// ---------- one page ----------
function boot(opts = {}) {
  const loads = [];       // script URLs in the order the card added them
  const fetched = [];     // catalog URLs
  const htmlAttrs = [];   // anything written to the page's <html>
  const timers = [];      // fake setTimeout / setInterval
  const views = [];       // stand-in renderer calls
  const sb = {
    console: { warn() {}, log() {}, error() {} },
    URL, URLSearchParams, AbortController,
    setTimeout: (fn, ms) => { const t = { fn, ms, kind: 'timeout', done: false }; timers.push(t); return t; },
    clearTimeout: (t) => { if (t) t.done = true; },
    setInterval: (fn, ms) => { const t = { fn, ms, kind: 'interval', done: false }; timers.push(t); return t; },
    clearInterval: (t) => { if (t) t.done = true; },
    __clock: { now: 1_800_000_000_000 },
    fetch: async (url) => {
      fetched.push(url);
      const prefix = ORIGIN + '/climate_advisor/frontend/';
      const rel = url.startsWith(prefix) ? url.slice(prefix.length).split('?')[0] : '';
      const file = rel ? path.join(FRONTEND, rel) : '';
      if (!file || !fs.existsSync(file)) return { ok: false, status: 404, json: async () => ({}) };
      return { ok: true, status: 200, json: async () => JSON.parse(fs.readFileSync(file, 'utf8')) };
    },
  };
  sb.window = sb;
  sb.globalThis = sb;
  makeDom(sb, {
    htmlAttr: (k, v) => htmlAttrs.push([k, v]),
    onHead: (script) => {
      loads.push(script.src);
      Promise.resolve().then(() => {
        const name = new URL(script.src).pathname.split('/').pop();
        if ((opts.failFiles || []).includes(name)) { script.onerror(); return; }
        if (name === 'ca_warn.js') sb.CAWarn = { icon: () => '', info: () => '', mark: () => '' };
        else if (name === 'ca_rooms_view.js') {
          sb.CARoomsView = {
            render(container, payload, o) {
              const call = { container, payload, opts: o, updates: [] };
              views.push(call);
              const p = sb.document.createElement('div');
              p.textContent = 'rooms: ' + payload.rooms.map((r) => r.name).join(', ');
              container.appendChild(p);
              return { update(next, o2) { call.updates.push([next, o2]); } };
            },
          };
        } else if (name === 'ca_week_view.js') {
          sb.CAWeekView = {
            render(container, week, o) {
              const call = { container, payload: week, opts: o, updates: [] };
              views.push(call);
              return { update(next) { call.updates.push(next); } };
            },
          };
        } else vm.runInContext(fs.readFileSync(path.join(FRONTEND, name), 'utf8'), sb, { filename: name });
        script.onload();
      });
    },
  });
  vm.createContext(sb);
  vm.runInContext('Date.now = function () { return __clock.now; };', sb);
  const src = fs.readFileSync(path.join(FRONTEND, 'ca_rooms_card.js'), 'utf8').split('import.meta.url').join(JSON.stringify(CARD_URL));
  vm.runInContext(src, sb, { filename: 'ca_rooms_card.js' });
  return { sb, loads, fetched, htmlAttrs, timers, views };
}

const ZONE = '01ZONEAAAA';
const OTHER = '01ZONEBBBB';
function fakeHass(over = {}) {
  const calls = [];
  const hass = Object.assign({
    locale: { language: 'en' },
    language: 'en',
    themes: { darkMode: false },
    services: { climate_advisor: { get_rooms: {}, force_reclassify: {} } },
    devices: {
      dev1: { id: 'dev1', config_entries: [ZONE], primary_config_entry: ZONE },
      dev2: { id: 'dev2', config_entries: [OTHER], primary_config_entry: OTHER },
      devx: { id: 'devx', config_entries: ['someone_else'] },
    },
    entities: {
      'sensor.aa_other_integration': { entity_id: 'sensor.aa_other_integration', platform: 'met', device_id: 'devx' },
      'sensor.office_comfort_demand': { platform: 'climate_advisor', device_id: 'dev1', translation_key: 'room_comfort_demand' },
      'sensor.office_comfort_delta': { platform: 'climate_advisor', device_id: 'dev1', translation_key: 'room_comfort_delta' },
      'sensor.zone_status': { platform: 'climate_advisor', device_id: 'dev1', translation_key: 'status' },
      'sensor.upstairs_den_comfort_demand': { platform: 'climate_advisor', device_id: 'dev2', translation_key: 'room_comfort_demand' },
    },
    states: {
      'sensor.office_comfort_demand': { last_updated: 't0' },
      'sensor.office_comfort_delta': { last_updated: 't0' },
      'sensor.zone_status': { last_updated: 't0' },
      'sensor.upstairs_den_comfort_demand': { last_updated: 't0' },
    },
    calls,
    callWS: async (msg) => {
      calls.push(msg);
      if (over.answer) return over.answer(msg);
      return { context: {}, response: { unit: 'fahrenheit', rooms: [{ id: 'office', name: 'Office' }] } };
    },
  }, over);
  delete hass.answer;
  return hass;
}
function withStates(hass, changes) {
  return Object.assign({}, hass, { states: Object.assign({}, hass.states, changes) });
}
function makeCard(page, config, hass) {
  const card = page.sb.document.createElement('climate-advisor-rooms-card');
  card.setConfig(config);
  if (hass) card.hass = hass;
  return card;
}
const text = (card) => card.shadowRoot.find((x) => x.tagName === 'HA-CARD').textContent;
const msgOf = (card) => card.shadowRoot.find((x) => /(^| )msg( |$)/.test(x.className));

// ---------- checks ----------
await check('the card and its editor are defined, and the card picker lists the card', async () => {
  const page = boot();
  assert.ok(page.sb.customElements.get('climate-advisor-rooms-card'));
  assert.ok(page.sb.customElements.get('climate-advisor-rooms-card-editor'));
  const entry = page.sb.customCards.find((c) => c.type === 'climate-advisor-rooms-card');
  assert.equal(entry.name, 'Climate Advisor rooms');
  assert.ok(entry.description.length > 10);
  const Card = page.sb.customElements.get('climate-advisor-rooms-card');
  assert.equal(Card.getConfigElement().tagName, 'CLIMATE-ADVISOR-ROOMS-CARD-EDITOR');
});

await check('the stub config picks the first Climate Advisor zone (never another integration\'s device)', async () => {
  const page = boot();
  const Card = page.sb.customElements.get('climate-advisor-rooms-card');
  assert.deepEqual({ ...Card.getStubConfig(fakeHass()) }, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE });
  assert.deepEqual({ ...Card.getStubConfig({ entities: {}, devices: {} }) }, { type: 'custom:climate-advisor-rooms-card', entry_id: '' });
});

await check('the files load once, in order, from the card\'s own folder with its version; English only for en', async () => {
  const page = boot();
  const card = makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE }, fakeHass());
  await flush();
  const base = ORIGIN + '/climate_advisor/frontend/';
  assert.deepEqual(page.loads, ['intl-messageformat.iife.js', 'i18n.js', 'ca_warn.js', 'ca_rooms_view.js'].map((f) => base + f + '?v=1.0.58'));
  // Issue #1934: the catalogs carry the card's version too, so an update never shows a stale translation
  assert.deepEqual(page.fetched, ['i18n/index.json', 'i18n/dashboard/en.json', 'i18n/common/en.json'].map((f) => base + f + '?v=1.0.58'));
  assert.deepEqual(page.htmlAttrs, [], 'the card never changes Home Assistant\'s own <html lang/dir>');
  // a second card on the same page loads nothing again
  makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE }, fakeHass());
  await flush();
  assert.equal(page.loads.length, 4);
  assert.match(text(card), /Rooms/);
});

await check('the catalog follows Home Assistant\'s language (de, zh-TW to zh-Hant, an unknown one to English)', async () => {
  for (const [hassLang, want] of [['de', 'de'], ['zh-TW', 'zh-Hant'], ['xx', null]]) {
    const page = boot();
    const card = makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE },
      fakeHass({ locale: { language: hassLang }, language: hassLang }));
    await flush();
    const cats = page.fetched.filter((u) => u.includes('/i18n/dashboard/')).map((u) => u.split('?')[0].split('/').pop());
    assert.deepEqual(cats, want ? ['en.json', want + '.json'] : ['en.json'], hassLang);
    assert.equal(page.sb.CAI18N.lang, want || 'en');
    const title = catalog(want || 'en')['dashboard.rooms.title'];
    assert.ok(text(card).startsWith(title), text(card));
  }
});

await check('the service is called with the zone and return_response, and the renderer draws into the shadow root', async () => {
  const page = boot();
  const hass = fakeHass();
  const card = makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE }, hass);
  await flush();
  assert.deepEqual(hass.calls.map((c) => ({ ...c, service_data: { ...c.service_data } })), [{
    type: 'call_service', domain: 'climate_advisor', service: 'get_rooms',
    service_data: { entry_id: ZONE }, return_response: true,
  }]);
  assert.equal(page.views.length, 1);
  const v = page.views[0];
  assert.equal(v.container.rootNode, card.shadowRoot, 'drawn inside the card\'s own shadow root');
  assert.equal(v.payload.rooms[0].name, 'Office');
  assert.equal(v.opts.unit, 'fahrenheit');
  assert.equal(v.opts.styleRoot, card.shadowRoot);
  assert.match(text(card), /rooms: Office/);
  assert.equal(msgOf(card).hidden, true);
  assert.equal(card.getCardSize(), 6);
});

await check('the theme: Home Assistant\'s colours map onto the renderer\'s names, and dark mode switches the palette', async () => {
  const page = boot();
  const card = makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE }, fakeHass({ themes: { darkMode: true } }));
  await flush();
  const css = card.shadowRoot.children.find((c) => c.tagName === 'STYLE').textContent;
  for (const [mine, ha] of [['--ink', '--primary-text-color'], ['--panel', '--card-background-color'],
    ['--rule', '--divider-color'], ['--muted', '--secondary-text-color'], ['--bg', '--primary-background-color']]) {
    assert.match(css, new RegExp(mine + ':[^;]*var\\(' + ha), mine);
  }
  assert.ok(card.hasAttribute('dark'));
  assert.match(css, /:host\(\[dark\]\)/);
  card.hass = fakeHass({ themes: { darkMode: false } });
  assert.ok(!card.hasAttribute('dark'));
});

await check('plain errors: no zone chosen, Climate Advisor not loaded, zone not found, any other failure', async () => {
  let page = boot();
  let card = makeCard(page, { type: 'custom:climate-advisor-rooms-card' }, fakeHass());
  await flush();
  assert.equal(msgOf(card).textContent, EN[K('choose_zone')]);

  page = boot();
  const noCa = fakeHass({ services: { light: { turn_on: {} } } });
  card = makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE }, noCa);
  await flush();
  assert.equal(msgOf(card).textContent, EN[K('not_loaded')]);
  assert.equal(noCa.calls.length, 0, 'no call to a service that is not there');

  page = boot();
  card = makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: 'gone' }, fakeHass({
    answer: () => { throw { code: 'service_validation_error', message: 'x', translation_key: 'unknown_zone' }; },
  }));
  await flush();
  assert.equal(msgOf(card).textContent, EN[K('unknown_zone')]);
  assert.equal(page.views.length, 0);

  page = boot();
  card = makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE }, fakeHass({
    answer: () => { throw { code: 'home_assistant_error', message: 'boom' }; },
  }));
  await flush();
  assert.equal(msgOf(card).textContent, 'The rooms could not be loaded: boom');

  page = boot({ failFiles: ['ca_rooms_view.js'] });
  card = makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE }, fakeHass());
  await flush();
  assert.equal(msgOf(card).textContent, EN[K('files_failed')]);

  page = boot({ failFiles: ['i18n.js'] });
  card = makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE }, fakeHass());
  await flush();
  assert.match(msgOf(card).textContent, /^Climate Advisor could not load this card\./, 'readable even without the catalogs');
  assert.throws(() => card.setConfig(null));
});

await check('refresh: on a room sensor change at most once a minute (with one catch-up), every 5 minutes, not on other entities', async () => {
  const page = boot();
  let hass = fakeHass();
  const card = makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE }, hass);
  card.connectedCallback();
  await flush();
  const calls = () => hass.calls.length;
  assert.equal(calls(), 1);
  const every = page.timers.filter((t) => t.kind === 'interval' && !t.done);
  assert.deepEqual(every.map((t) => t.ms), [300000]);

  card.hass = hass = Object.assign(withStates(hass, {}), { calls: hass.calls }); // first look: remembers the readings
  card.hass = withStates(hass, { 'sensor.zone_status': { last_updated: 't1' }, 'sensor.upstairs_den_comfort_demand': { last_updated: 't1' } });
  await flush();
  assert.equal(calls(), 1, 'another zone\'s room or a non-room entity changing fetches nothing');

  card.hass = withStates(hass, { 'sensor.office_comfort_demand': { last_updated: 't2' } });
  await flush();
  assert.equal(calls(), 1, 'within the minute: no fetch yet');
  const later = page.timers.filter((t) => t.kind === 'timeout' && t.ms > 50000 && !t.done);
  assert.equal(later.length, 1, 'one catch-up when the minute is up');
  page.sb.__clock.now += 60000;
  later[0].fn();
  await flush();
  assert.equal(calls(), 2);
  assert.equal(page.views.length, 1, 'drawn once, then updated in place');
  assert.equal(page.views[0].updates.length, 1);

  page.sb.__clock.now += 61000;
  card.hass = withStates(hass, { 'sensor.office_comfort_delta': { last_updated: 't3' } });
  await flush();
  assert.equal(calls(), 3, 'after a minute a room change fetches at once');

  page.sb.__clock.now += 300000;
  every[0].fn();
  await flush();
  assert.equal(calls(), 4, 'the 5-minute refresh');
  card.disconnectedCallback();
  assert.ok(every[0].done, 'the timer stops when the card leaves the page');
});

await check('changing the zone fetches the new zone at once and draws afresh', async () => {
  const page = boot();
  const hass = fakeHass();
  const card = makeCard(page, { type: 'custom:climate-advisor-rooms-card', entry_id: ZONE }, hass);
  await flush();
  card.setConfig({ type: 'custom:climate-advisor-rooms-card', entry_id: OTHER });
  await flush();
  assert.deepEqual(hass.calls.map((c) => c.service_data.entry_id), [ZONE, OTHER]);
  assert.equal(page.views.length, 2);
});

await check('the editor lists the Climate Advisor zones and sends the chosen one', async () => {
  const page = boot();
  const ed = page.sb.document.createElement('climate-advisor-rooms-card-editor');
  ed.setConfig({ type: 'custom:climate-advisor-rooms-card', entry_id: ZONE });
  const hass = fakeHass({
    answer: (msg) => msg.type === 'config_entries/get'
      ? [{ entry_id: ZONE, domain: 'climate_advisor', title: 'Downstairs', state: 'loaded' },
        { entry_id: OTHER, domain: 'climate_advisor', title: 'Upstairs', state: 'setup_error' }]
      : null,
  });
  ed.hass = hass;
  await flush();
  assert.deepEqual(hass.calls.filter((c) => c.type === 'config_entries/get').map((c) => ({ ...c })), [{ type: 'config_entries/get', domain: 'climate_advisor' }]);
  const select = ed.shadowRoot.find((x) => x.tagName === 'SELECT');
  const opts = select.children.map((o) => [o.value, o.textContent, !!o.selected]);
  assert.deepEqual(opts, [[ZONE, 'Downstairs', true], [OTHER, 'Upstairs (not running)', false]]);
  assert.equal(ed.shadowRoot.find((x) => x.tagName === 'LABEL').textContent, EN[K('editor_zone')]);
  const sent = [];
  ed.addEventListener('config-changed', (e) => sent.push(e));
  select.value = OTHER;
  select.dispatchEvent({ type: 'change' });
  assert.equal(sent.length, 1);
  assert.deepEqual({ ...sent[0].detail.config }, { type: 'custom:climate-advisor-rooms-card', entry_id: OTHER });
  assert.ok(sent[0].bubbles && sent[0].composed);
});

await check('the editor says so when there are no zones, or the list cannot be read', async () => {
  let page = boot();
  let ed = page.sb.document.createElement('climate-advisor-rooms-card-editor');
  ed.setConfig({ type: 'custom:climate-advisor-rooms-card' });
  ed.hass = fakeHass({ answer: () => [] });
  await flush();
  assert.ok(ed.shadowRoot.textContent.includes(EN[K('editor_no_zones')]));
  page = boot();
  ed = page.sb.document.createElement('climate-advisor-rooms-card-editor');
  ed.setConfig({ type: 'custom:climate-advisor-rooms-card' });
  ed.hass = fakeHass({ answer: () => { throw { code: 'unauthorized' }; } });
  await flush();
  assert.match(ed.shadowRoot.textContent, /The list of zones could not be loaded/);
});

await check('Issue #2004: the schedule card asks its own service, loads only its own renderer and follows schedule helpers', async () => {
  const page = boot();
  const TYPE = 'climate-advisor-schedule-card';
  assert.equal(page.sb.customCards.find((c) => c.type === TYPE).name, 'Climate Advisor schedule');
  const Card = page.sb.customElements.get(TYPE);
  assert.equal(Card.getConfigElement().tagName, 'CLIMATE-ADVISOR-SCHEDULE-CARD-EDITOR');
  assert.deepEqual({ ...Card.getStubConfig(fakeHass()) }, { type: 'custom:' + TYPE, entry_id: ZONE });
  let week = { days: [] };
  const hass = fakeHass({ services: { climate_advisor: { get_schedule_week: {} } }, answer: () => ({ response: { week, sleep_times: { problems: [] } } }) });
  hass.entities['schedule.morning'] = { platform: 'schedule' };
  hass.states['schedule.morning'] = { last_updated: 't0' };
  const card = page.sb.document.createElement(TYPE);
  card.setConfig({ type: 'custom:' + TYPE, entry_id: ZONE });
  card.hass = hass;
  await flush();
  assert.equal(hass.calls[0].service, 'get_schedule_week');
  assert.deepEqual(page.loads.map((u) => u.split('/').pop().split('?')[0]), ['intl-messageformat.iife.js', 'i18n.js', 'ca_warn.js', 'ca_week_view.js']);
  assert.deepEqual({ ...page.views[0].payload }, { days: [], sleep_times: { problems: [] } }); // Issue #2055
  assert.equal(page.views[0].opts.styleRoot, card.shadowRoot);
  assert.equal(page.views[0].opts.head.rootNode, card.shadowRoot);
  assert.ok(text(card).startsWith(EN['dashboard.week.title']));
  // editing the schedule helper brings a fresh copy; a room sensor does not
  card.hass = withStates(hass, {});
  page.sb.__clock.now += 61000;
  card.hass = withStates(hass, { 'sensor.office_comfort_demand': { last_updated: 't1' } });
  await flush();
  assert.equal(hass.calls.length, 1);
  week = null; // the zone's last schedule was taken away
  card.hass = withStates(hass, { 'schedule.morning': { last_updated: 't1' } });
  await flush();
  assert.equal(hass.calls.length, 2);
  assert.equal(msgOf(card).textContent, EN['dashboard.week.no_schedules']);
  // a failure names the schedule, not the rooms; both cards share a page
  const broken = page.sb.document.createElement(TYPE);
  broken.setConfig({ entry_id: ZONE });
  broken.hass = fakeHass({ services: { climate_advisor: { get_schedule_week: {} } }, answer: () => { throw { message: 'boom' }; } });
  makeCard(page, { entry_id: ZONE }, fakeHass());
  await flush();
  assert.equal(msgOf(broken).textContent, 'The schedule could not be loaded: boom');
  assert.equal(page.loads.length, 5, 'the shared files are loaded once for both cards');
});

console.log('rooms_card_1930: ' + n + ' checks passed');
