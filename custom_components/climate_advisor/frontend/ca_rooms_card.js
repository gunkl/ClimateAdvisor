// Issue #1930: the Rooms section as a card for any Home Assistant dashboard (type: custom:climate-advisor-rooms-card).
// Loaded by Home Assistant on every page (the integration registers it with add_extra_js_url, ?v=<version>). The card
// asks the read-only service climate_advisor.get_rooms for one zone's Rooms data and draws it with the same renderer
// as the Analysis tab (ca_rooms_view.js), inside its own shadow root. Plain JS, no build step, no outside libraries.
// It loads, once per page and from its own folder: intl-messageformat.iife.js, i18n.js (with the dashboard catalog in
// the viewer's Home Assistant language, else English), ca_warn.js and ca_rooms_view.js.
(function () {
  'use strict';

  var CARD = 'climate-advisor-rooms-card';
  var EDITOR = 'climate-advisor-rooms-card-editor';
  var DOMAIN = 'climate_advisor';
  var REFRESH_MS = 5 * 60 * 1000; // a fresh copy every 5 minutes
  var MIN_GAP_MS = 60 * 1000; // and never more than once a minute, however often the rooms' sensors change

  // The card's own address gives the folder the other files live in and the version that busts the browser cache.
  var SELF = new URL(import.meta.url);
  var BASE = new URL('.', SELF).href;
  var VERSION = SELF.searchParams.get('v') || '';

  // Only for the one message shown when the translation files themselves could not be loaded.
  var FALLBACK = {
    files_failed: 'Climate Advisor could not load this card. Reload the page; after an update, restart Home Assistant.'
  };
  var KEY = {
    loading: 'dashboard.rooms_card.loading',
    choose_zone: 'dashboard.rooms_card.choose_zone',
    not_loaded: 'dashboard.rooms_card.not_loaded',
    unknown_zone: 'dashboard.rooms_card.unknown_zone',
    failed: 'dashboard.rooms_card.failed',
    files_failed: 'dashboard.rooms_card.files_failed',
    title: 'dashboard.rooms.title',
    zone: 'dashboard.rooms_card.editor_zone',
    no_zones: 'dashboard.rooms_card.editor_no_zones',
    zone_off: 'dashboard.rooms_card.editor_zone_not_running',
    zones_failed: 'dashboard.rooms_card.editor_zones_failed'
  };

  function t(name, params) {
    var I = window.CAI18N;
    if (I && I.has && I.has(KEY[name])) return I.t(KEY[name], params);
    return FALLBACK[name] || '';
  }

  function fileUrl(name) {
    return BASE + name + (VERSION ? '?v=' + encodeURIComponent(VERSION) : '');
  }

  function loadScript(name) {
    return new Promise(function (resolve, reject) {
      var s = document.createElement('script');
      s.src = fileUrl(name);
      s.async = false;
      s.onload = function () { resolve(); };
      s.onerror = function () { reject(new Error('could not load ' + name)); };
      document.head.appendChild(s);
    });
  }

  function hassLanguage(hass) {
    return (hass && ((hass.locale && hass.locale.language) || hass.language)) || 'en';
  }

  // Once per page, whatever the number of cards: the shared files, then the catalog, in order.
  function loadFiles(hass) {
    if (window.__caRoomsCardFiles) return window.__caRoomsCardFiles;
    // i18n.js running in Home Assistant's own page must leave the page's <html lang/dir> alone.
    window.CAI18N_EMBEDDED = true;
    var p = Promise.resolve()
      .then(function () { return window.IntlMessageFormat ? null : loadScript('intl-messageformat.iife.js'); })
      .then(function () { return window.CAI18N ? null : loadScript('i18n.js'); })
      .then(function () {
        // Issue #1934: the catalogs carry the card's version too, so an update never shows a stale translation
        return window.CAI18N.init({ base: BASE + 'i18n/', areas: ['dashboard', 'common'], language: hassLanguage(hass), version: VERSION });
      })
      .then(function () { return window.CAWarn ? null : loadScript('ca_warn.js'); })
      .then(function () { return window.CARoomsView ? null : loadScript('ca_rooms_view.js'); })
      .then(function () {
        if (!window.CARoomsView || typeof window.CARoomsView.render !== 'function') throw new Error('no renderer');
      });
    window.__caRoomsCardFiles = p;
    // A failed load is tried again by the next card that asks (after a page reload the files may be there).
    p.catch(function () { if (window.__caRoomsCardFiles === p) window.__caRoomsCardFiles = null; });
    return p;
  }

  // The zone (config entry) of the first Climate Advisor entity Home Assistant knows about, else ''.
  function firstZone(hass) {
    var ents = (hass && hass.entities) || {};
    var devs = (hass && hass.devices) || {};
    var ids = Object.keys(ents).sort();
    for (var i = 0; i < ids.length; i++) {
      var e = ents[ids[i]];
      if (!e || e.platform !== DOMAIN || !e.device_id) continue;
      var d = devs[e.device_id];
      if (!d) continue;
      if (d.primary_config_entry) return d.primary_config_entry;
      if (d.config_entries && d.config_entries.length) return d.config_entries[0];
    }
    return '';
  }

  // Home Assistant's theme colours, mapped onto the names the Rooms renderer uses (the dashboard's own names). The
  // neutrals follow the theme; the meaning colours (steering blue, heat red, ok green, warning amber) keep the
  // dashboard's two tested palettes, picked by the theme's dark mode.
  var STYLE = [
    ':host {',
    '  display: block;',
    '  --bg: var(--primary-background-color, #f6f6f4);',
    '  --panel: var(--ha-card-background, var(--card-background-color, #ffffff));',
    '  --card-bg: var(--panel);',
    '  --ink: var(--primary-text-color, #0b0b0b);',
    '  --ink2: var(--secondary-text-color, #52514e);',
    '  --muted: var(--secondary-text-color, #6b6a66);',
    '  --rule: var(--divider-color, #e4e3df);',
    '  --line: var(--rule);',
    '  --chip: var(--secondary-background-color, #f1f0ec);',
    '  --s1: #1a64ba; --on-s1: #ffffff; --s2: #b3461a; --heat: #c93a39;',
    '  --warn: #8a4600; --warnbg: #fff4e5; --ok: #17703f; --okbg: #e8f5ec; --bad: #a8261e; --badbg: #fdecea;',
    '  --infobg: #eaf2fc; --band: #2a78d614; --primary-light: var(--infobg);',
    '  --c1: #1a64ba; --c2: #b3461a; --c3: #17703f; --c4: #8a6500; --c5: #b03a6b;',
    '  --cold: #0e8f9e; --warm: #c25e0a;',
    '  color: var(--ink);',
    '  font-family: var(--ha-font-family-body, var(--paper-font-body1_-_font-family, inherit));',
    '}',
    ':host([dark]) {',
    '  --s1: #5aa0f0; --on-s1: #08121f; --s2: #f08a5d; --heat: #e66767;',
    '  --warn: #f0a63c; --warnbg: #3a2a12; --ok: #4cc38a; --okbg: #14301f; --bad: #f2867f; --badbg: #3a1a18;',
    '  --infobg: #14263d; --band: #3987e51f;',
    '  --c1: #5aa0f0; --c2: #f08a5d; --c3: #4cc38a; --c4: #e0b030; --c5: #e57fa8;',
    '  --cold: #4cc7d4; --warm: #ff9a4a;',
    '}',
    'ha-card { padding: 16px; overflow: hidden; }',
    '.head { font-size: var(--ha-card-header-font-size, 1.25rem); font-weight: 500; margin-block: 0 12px; }',
    '.msg { color: var(--muted); padding-block: 8px; line-height: 1.4; }',
    '.msg.err { color: var(--ink); }',
    '.view { min-width: 0; }'
  ].join('\n');

  function errorCode(err, hass) {
    var svc = hass && hass.services;
    if (svc && !(svc[DOMAIN] && svc[DOMAIN].get_rooms)) return 'not_loaded';
    if (err && err.translation_key === 'unknown_zone') return 'unknown_zone';
    if (err && err.code === 'not_found') return 'not_loaded';
    return 'failed';
  }

  class ClimateAdvisorRoomsCard extends HTMLElement {
    constructor() {
      super();
      this._root = this.attachShadow({ mode: 'open' });
      var style = document.createElement('style');
      style.textContent = STYLE;
      this._card = document.createElement('ha-card');
      this._head = document.createElement('div');
      this._head.className = 'head';
      this._msg = document.createElement('div');
      this._msg.className = 'msg';
      this._body = document.createElement('div');
      this._body.className = 'view';
      this._card.appendChild(this._head);
      this._card.appendChild(this._msg);
      this._card.appendChild(this._body);
      this._root.appendChild(style);
      this._root.appendChild(this._card);
      this._config = null;
      this._hass = null;
      this._view = null;
      this._payload = null;
      this._last = 0;
      this._busy = false;
      this._timer = null;
      this._later = null;
      this._sig = null;
      this._watch = null;
    }

    static getConfigElement() { return document.createElement(EDITOR); }

    static getStubConfig(hass) { return { type: 'custom:' + CARD, entry_id: firstZone(hass) }; }

    setConfig(config) {
      if (!config || typeof config !== 'object') throw new Error('Invalid configuration');
      var changed = !this._config || this._config.entry_id !== config.entry_id;
      this._config = Object.assign({}, config);
      if (changed) {
        this._payload = null;
        this._dropView();
        this._watch = null;
        this._sig = null;
        this._last = 0;
        if (this._hass) this._refresh(true);
      }
    }

    set hass(hass) {
      var first = !this._hass;
      this._hass = hass;
      if (hass && hass.themes && typeof hass.themes.darkMode === 'boolean') {
        if (hass.themes.darkMode) this.setAttribute('dark', ''); else this.removeAttribute('dark');
      }
      if (!this._config) return;
      if (first) { this._refresh(true); return; }
      var sig = this._roomsSignature(hass);
      if (this._sig !== null && sig !== this._sig) this._refresh(false);
      this._sig = sig;
    }

    get hass() { return this._hass; }

    getCardSize() {
      var n = this._payload && Array.isArray(this._payload.rooms) ? this._payload.rooms.length : 3;
      return 4 + 2 * n;
    }

    getGridOptions() { return { columns: 12, min_columns: 6 }; }

    connectedCallback() {
      var self = this;
      if (!this._timer) this._timer = setInterval(function () { self._refresh(false); }, REFRESH_MS);
      if (this._hass && this._config && !this._payload) this._refresh(false);
    }

    disconnectedCallback() {
      if (this._timer) { clearInterval(this._timer); this._timer = null; }
      if (this._later) { clearTimeout(this._later); this._later = null; }
    }

    // The last change time of the zone's room sensors (comfort demand and comfort gap), as one string.
    _roomsSignature(hass) {
      var id = this._config && this._config.entry_id;
      var ents = hass && hass.entities, devs = hass && hass.devices, states = (hass && hass.states) || {};
      if (!id || !ents || !devs) return '';
      if (!this._watch || this._watch.ents !== ents || this._watch.id !== id) {
        var list = [];
        Object.keys(ents).forEach(function (eid) {
          var e = ents[eid];
          var d = e && e.device_id ? devs[e.device_id] : null;
          if (!e || e.platform !== DOMAIN || !/^room_/.test(e.translation_key || '')) return;
          if (!d || !d.config_entries || d.config_entries.indexOf(id) < 0) return;
          list.push(eid);
        });
        list.sort();
        this._watch = { ents: ents, id: id, list: list };
      }
      return this._watch.list.map(function (eid) { return (states[eid] && states[eid].last_updated) || ''; }).join('|');
    }

    _show(text, isError) {
      this._msg.textContent = text;
      this._msg.className = isError ? 'msg err' : 'msg';
      this._msg.hidden = !text;
    }

    _dropView() {
      this._view = null;
      this._body.textContent = '';
    }

    _refresh(force) {
      var self = this, hass = this._hass, config = this._config;
      if (!hass || !config) return;
      var now = Date.now();
      if (!force && now - this._last < MIN_GAP_MS) {
        // Too soon: one catch-up fetch when the minute is up, so a change is never lost.
        if (!this._later) {
          this._later = setTimeout(function () { self._later = null; self._refresh(false); }, MIN_GAP_MS - (now - this._last));
        }
        return;
      }
      if (this._busy) return;
      this._busy = true;
      this._last = now;
      var entryId = config.entry_id;
      loadFiles(hass).then(function () {
        self._head.textContent = t('title');
        if (!entryId) { self._payload = null; self._dropView(); self._show(t('choose_zone'), true); return null; }
        if (!self._payload) self._show(t('loading'), false);
        var svc = hass.services;
        if (svc && !(svc[DOMAIN] && svc[DOMAIN].get_rooms)) throw { code: 'not_found' };
        return hass.callWS({
          type: 'call_service', domain: DOMAIN, service: 'get_rooms',
          service_data: { entry_id: entryId }, return_response: true
        }).then(function (res) {
          if (!self._config || self._config.entry_id !== entryId) return; // the zone changed while this was on its way
          var payload = res && res.response;
          if (!payload || typeof payload !== 'object') throw new Error('empty answer');
          self._draw(payload);
        });
      }, function () {
        self._dropView();
        self._show(t('files_failed'), true);
        return null;
      }).catch(function (err) {
        var code = errorCode(err, hass);
        self._payload = null;
        self._dropView();
        var reason = (err && err.message) || String(err || '');
        self._show(code === 'failed' ? t('failed', { reason: reason }) : t(code), true);
      }).then(function () { self._busy = false; });
    }

    _draw(payload) {
      var opts = { unit: payload.unit || 'fahrenheit', styleRoot: this._root };
      this._payload = payload;
      this._show('', false);
      if (this._view && typeof this._view.update === 'function') {
        this._view.update(payload, opts);
      } else {
        this._body.textContent = '';
        this._view = window.CARoomsView.render(this._body, payload, opts) || null;
      }
    }
  }

  // The card's settings: which zone to show, from Home Assistant's list of Climate Advisor zones.
  class ClimateAdvisorRoomsCardEditor extends HTMLElement {
    constructor() {
      super();
      this._root = this.attachShadow({ mode: 'open' });
      var style = document.createElement('style');
      style.textContent = [
        ':host { display: block; }',
        'label { display: block; font-size: 0.875rem; color: var(--secondary-text-color); margin-block-end: 4px; }',
        'select { inline-size: 100%; padding: 8px; font: inherit; color: var(--primary-text-color);',
        '  background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: 4px; }',
        '.msg { color: var(--secondary-text-color); padding-block: 8px; }'
      ].join('\n');
      this._label = document.createElement('label');
      this._select = document.createElement('select');
      this._select.id = 'zone';
      this._label.setAttribute('for', 'zone');
      this._msg = document.createElement('div');
      this._msg.className = 'msg';
      this._root.appendChild(style);
      this._root.appendChild(this._label);
      this._root.appendChild(this._select);
      this._root.appendChild(this._msg);
      var self = this;
      this._select.addEventListener('change', function () { self._pick(self._select.value); });
      this._config = {};
      this._entries = null;
      this._loading = false;
      this._error = false;
    }

    setConfig(config) {
      this._config = Object.assign({}, config || {});
      this._render();
    }

    set hass(hass) {
      this._hass = hass;
      if (this._entries || this._loading) return;
      this._loading = true;
      var self = this;
      loadFiles(hass).catch(function () { return null; }).then(function () {
        return hass.callWS({ type: 'config_entries/get', domain: DOMAIN });
      }).then(function (entries) {
        self._entries = (Array.isArray(entries) ? entries : []).filter(function (e) { return e && e.domain === DOMAIN; });
        self._error = false;
      }, function () {
        self._entries = null;
        self._error = true;
      }).then(function () {
        self._loading = false;
        self._render();
      });
    }

    _pick(entryId) {
      if (entryId === (this._config.entry_id || '')) return;
      this._config = Object.assign({}, this._config, { entry_id: entryId });
      this.dispatchEvent(new CustomEvent('config-changed', { detail: { config: this._config }, bubbles: true, composed: true }));
    }

    _render() {
      this._label.textContent = t('zone');
      this._select.textContent = '';
      var entries = this._entries || [];
      var current = this._config.entry_id || '';
      var known = false;
      if (!current) this._select.appendChild(this._option('', '', true));
      entries.forEach(function (e) {
        var name = e.title || e.entry_id;
        var text = e.state && e.state !== 'loaded' ? t('zone_off', { name: name }) : name;
        if (e.entry_id === current) known = true;
        this._select.appendChild(this._option(e.entry_id, text, e.entry_id === current));
      }, this);
      if (current && !known) this._select.appendChild(this._option(current, current, true));
      this._select.disabled = !entries.length;
      var note = this._error ? t('zones_failed') : this._entries && !entries.length ? t('no_zones') : '';
      this._msg.textContent = note;
      this._msg.hidden = !note;
    }

    _option(value, text, selected) {
      var o = document.createElement('option');
      o.value = value;
      o.textContent = text;
      if (selected) o.selected = true;
      return o;
    }
  }

  if (!customElements.get(CARD)) customElements.define(CARD, ClimateAdvisorRoomsCard);
  if (!customElements.get(EDITOR)) customElements.define(EDITOR, ClimateAdvisorRoomsCardEditor);

  // The card picker lists the card under its own name (Home Assistant shows these words as given).
  window.customCards = window.customCards || [];
  if (!window.customCards.some(function (c) { return c && c.type === CARD; })) {
    window.customCards.push({
      type: CARD,
      name: 'Climate Advisor rooms',
      description: "Each room's temperature over the last 24 hours, which room is steering, and register advice.",
      preview: false
    });
  }
})();
