/* Issue #1230 R5 - new dashboard shell: auth, zone-aware API helpers, tabs, banners, health line, Actions menu.
   Auth and zone handling: HA token from the parent window or localStorage 'hassTokens', one 401 retry, the stored
   zone key shared with the accuracy page, entry_id on every call. */
(function () {
  'use strict';

  var ND = window.ND = { unit: 'fahrenheit', status: null, zone: null, active: null, mods: {}, handlers: {} };
  var ZONE_KEY = 'climate_advisor_selected_zone'; // shared with the accuracy page
  var TABS = ['status', 'analysis', 'debug', 'settings'];
  var HA_CONFIG_URL = '/config/integrations/integration/climate_advisor';
  ND.TABS = TABS;
  ND.HA_CONFIG_URL = HA_CONFIG_URL;

  // ---------- small helpers ----------
  ND.$ = function (id) { return document.getElementById(id); };
  // Issue #1341: text comes from the catalog (CAI18N, loaded before this file); the helpers below are thin wrappers so
  // every module shares one escaper, one formatter set and one way to show an API prose field.
  var I = window.CAI18N;
  ND.esc = I.esc;
  ND.t = function (key, params) { return I.t(key, params); };
  ND.th = function (key, params) { return I.th(key, params); }; // safe HTML: string params in <bdi>
  ND.text = function (obj, field) { return I.text(obj, field); }; // `<field>_msg` when sent, else the prose field
  ND.bdi = function (s) { return '<bdi>' + I.esc(s) + '</bdi>'; };
  // HTML from plain sentence text: escaped, with every number (a temperature, a time, a percentage) in <bdi> so it
  // keeps its own direction inside right-to-left text. The sentence helpers return plain text (tests read it); the
  // card sinks run it through here.
  var NUM_TOKEN = /[+−-]?\p{Nd}+(?:[.,:]\p{Nd}+)*(?:\s?[AaPp]\.?[Mm]\.?)?(?:\s?°\s?[CF])?(?:\s?[–-]\s?\p{Nd}+(?:[.,]\p{Nd}+)*(?:\s?°\s?[CF])?)?%?/gu;
  ND.iso = function (text) {
    text = String(text == null ? '' : text);
    var out = '', last = 0, m;
    NUM_TOKEN.lastIndex = 0;
    while ((m = NUM_TOKEN.exec(text))) { // split first, escape after: an entity such as &#39; must never be cut by a <bdi>
      out += I.esc(text.slice(last, m.index)) + '<bdi>' + I.esc(m[0]) + '</bdi>';
      last = m.index + m[0].length;
    }
    return out + I.esc(text.slice(last));
  };
  ND.rtl = function () { return document.documentElement.getAttribute('dir') === 'rtl'; };
  ND.ls = {
    get: function (k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set: function (k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
    del: function (k) { try { localStorage.removeItem(k); } catch (e) { /* private mode */ } }
  };
  ND.on = function (ev, fn) { (ND.handlers[ev] = ND.handlers[ev] || []).push(fn); };
  ND.emit = function (ev, arg) { (ND.handlers[ev] || []).forEach(function (fn) { try { fn(arg); } catch (e) { console.error(e); } }); };
  ND.sym = function (u) { return u === 'celsius' || u === '°C' ? '°C' : '°F'; };
  ND.isC = function () { return ND.sym(ND.unit) === '°C'; };
  // internal records keep degrees F (suffix _f); show them in the install's unit
  ND.fToDisp = function (f) { return f == null ? null : (ND.isC() ? (f - 32) * 5 / 9 : f); };
  ND.dFToDisp = function (f) { return f == null ? null : (ND.isC() ? f * 5 / 9 : f); };
  ND.num = function (v, d) {
    if (v == null || isNaN(v)) return '—';
    var n = d == null ? 1 : d;
    return I.fmt.number(Number(v), { minimumFractionDigits: n, maximumFractionDigits: n, useGrouping: false });
  };
  ND.fmtTime = function (iso) {
    if (!iso) return '—';
    var d = new Date(iso);
    return isNaN(d) ? String(iso) : I.fmt.time(d);
  };
  ND.fmtDateTime = function (iso) {
    if (!iso) return '—';
    var d = new Date(iso);
    return isNaN(d) ? String(iso) : I.fmt.dateTime(d);
  };
  ND.toast = function (msg, kind) {
    var t = ND.$('toast');
    t.textContent = kind === 'err' ? ND.t('dashboard.core.toast_error', { message: msg }) : msg;
    t.hidden = false;
    clearTimeout(ND._toastT);
    ND._toastT = setTimeout(function () { t.hidden = true; }, kind === 'err' ? 7000 : 3500);
  };
  ND.download = function (content, filename, mime) {
    var blob = new Blob([content], { type: mime || 'text/plain' });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url; a.download = filename; a.style.display = 'none';
    document.body.appendChild(a); a.click();
    setTimeout(function () { document.body.removeChild(a); URL.revokeObjectURL(url); }, 1000);
  };
  ND.copy = function (text) {
    try {
      navigator.clipboard.writeText(text).then(function () { ND.toast(ND.t('dashboard.core.copied')); }, function () { fallbackCopy(text); });
    } catch (e) { fallbackCopy(text); }
  };
  function fallbackCopy(text) {
    var ta = document.createElement('textarea');
    ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); ND.toast(ND.t('dashboard.core.copied')); } catch (e) { ND.toast(ND.t('dashboard.core.copy_failed'), 'err'); }
    document.body.removeChild(ta);
  }
  // ---------- warnings (Issue #1928) ----------
  // One warning look across the dashboard. A note about one item is ND.warnIcon(text) placed next to that item: a small
  // triangle with "!" in a real button; hovering, focusing or tapping it shows the text in a tooltip (Escape or a tap
  // elsewhere closes it; one open at a time). A banner that needs the viewer to act stays a banner and starts with the
  // decorative ND.warnMark(). Never add a new warning box (tests/test_warning_triangle_1928.py). Issue #1930: the
  // helper lives in ca_warn.js (loaded before this file) so the Rooms view and its Home Assistant card share it.
  ND.warnMark = function () { return window.CAWarn.mark(); };
  ND.warnIcon = function (text) { return window.CAWarn.icon(text); };
  // ---------- the card is the link (Issue #1939) ----------
  // A summary card whose detail lives in a section elsewhere is one link to that section: the whole card is a real <a>
  // (keyboard focusable, focus ring), a small chevron top-right, the destination's name shown on hover, and an
  // accessible name that says where it goes. Never an underlined text link inside the card. Clicking it switches tab
  // when needed, opens the section if it is a closed <details>, scrolls it into view and briefly highlights it; it
  // pushes a history entry, so Back returns to where the card was at the same scroll position.
  //   o.tab     the tab the section is on (status | analysis | debug | settings)
  //   o.target  the section element's id
  //   o.place   the section's name (plain text: the hover label and the accessible name)
  //   o.html    the card's own markup (trusted: .l / .v / .n blocks, built by the caller)
  //   o.id, o.cls, o.title  the card's id, extra classes, tooltip; o.filter  a view filter for the target (Debug's
  //   event log: 'doors_fan', 'manual')
  //   o.aside   a control that belongs to the card, such as its warning triangle: beside the link, in the card's corner
  // The card must not hold another interactive element (a button or link inside a link is invalid, and a tap on it would
  // follow the link): that is what `aside` is for.
  var CHEVRON = '<svg class="go-chev" viewBox="0 0 20 20" width="18" height="18" aria-hidden="true" focusable="false"><path d="M7 4l6 6-6 6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  ND.cardLink = function (o) {
    var e = I.esc;
    var link = '<a class="tile tile-link' + (o.cls ? ' ' + e(o.cls) : '') + '"' + (o.id ? ' id="' + e(o.id) + '"' : '') +
      ' href="#' + e(o.tab) + '/' + e(o.target) + '" data-go-tab="' + e(o.tab) + '" data-go="' + e(o.target) + '"' +
      (o.filter ? ' data-go-filter="' + e(o.filter) + '"' : '') + (o.title ? ' title="' + e(o.title) + '"' : '') + '>' +
      '<span class="go-chev-w dir-arrow">' + CHEVRON + '</span>' + o.html +
      '<span class="go-dest" aria-hidden="true">' + e(o.place) + '</span>' +
      '<span class="sr-only">' + e(ND.t('dashboard.core.card_opens', { place: o.place, tab: o.tab })) + '</span></a>';
    return o.aside ? '<div class="tile-wrap">' + link + '<span class="tile-aside">' + o.aside + '</span></div>' : link;
  };
  // Re-render a host only when its markup changed, keeping keyboard focus on the card that had it (the Status cards are
  // redrawn on every status poll; a card link that is focused stays focused).
  ND.setHtml = function (host, html) {
    // a tooltip's id is new on every call: it is no change, and redrawing would close the open tooltip
    var same = String(html).replace(/wi-tip-\d+/g, 'wi-tip');
    if (!host || host._ndHtml === same) return;
    var a = document.activeElement, fid = a && a.id && host.contains && host.contains(a) ? a.id : null;
    host.innerHTML = html;
    host._ndHtml = same;
    var again = fid ? ND.$(fid) : null;
    if (again) { try { again.focus({ preventScroll: true }); } catch (e) { /* not focusable */ } }
  };
  // Go to a section (a card link's click): a history entry first (Back returns here, scrolled where it was), then the
  // tab, then the section opened, scrolled to and highlighted.
  ND.goTo = function (tab, target, filter) {
    try {
      history.replaceState(Object.assign({}, history.state || {}, { ndScroll: window.scrollY }), '', location.hash || '#' + (ND.active || 'status'));
      history.pushState({ ndGo: target }, '', '#' + tab + '/' + target);
    } catch (e) { /* no history in this frame: still go */ }
    if (filter) ND.emit('go-filter', { tab: tab, target: target, filter: filter });
    ND.showTab(tab, target, true);
  };
  // Bring a section into view: open it (a closed <details>, or the one it sits in), scroll to it, focus it and flash
  // it once. A section that is still hidden (the Rooms section until its data arrives) is retried for a few seconds.
  ND.reveal = function (el, tries) {
    if (typeof el === 'string') el = ND.$(el);
    tries = tries || 0;
    if (!el) return;
    if (el.hidden || !el.getClientRects().length) {
      if (tries < 30) setTimeout(function () { ND.reveal(el, tries + 1); }, 120);
      return;
    }
    var d = el.tagName === 'DETAILS' ? el : el.closest('details');
    if (d && !d.open) d.open = true;
    el.scrollIntoView({ block: 'start' });
    // the tab's own data can still arrive above the section and push it down: follow it while the viewer has not scrolled
    var y = window.scrollY;
    [500, 1200].forEach(function (ms) {
      setTimeout(function () {
        if (Math.abs(window.scrollY - y) > 1 || Math.abs(el.getBoundingClientRect().top) < 40) return;
        el.scrollIntoView({ block: 'start' }); y = window.scrollY;
      }, ms);
    });
    if (!el.hasAttribute('tabindex')) el.setAttribute('tabindex', '-1');
    try { el.focus({ preventScroll: true }); } catch (e) { /* not focusable */ }
    el.classList.remove('go-flash');
    void el.offsetWidth; // restart the animation
    el.classList.add('go-flash');
    clearTimeout(el._goT);
    el._goT = setTimeout(function () { el.classList.remove('go-flash'); }, 1800);
  };
  ND.md = function (text) { // the report renderer: escaped lines, pipe tables, **bold**
    function esc(s) { return ND.esc(s); }
    function inline(s) { return s.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>'); }
    var lines = String(text || '').split('\n'), out = [], i = 0;
    while (i < lines.length) {
      var t = lines[i].trim();
      if (t.charAt(0) === '|' && t.charAt(t.length - 1) === '|' && t.length > 2) {
        var tl = [];
        while (i < lines.length && lines[i].trim().charAt(0) === '|') { tl.push(lines[i]); i++; }
        var html = '<table>', head = true;
        tl.forEach(function (l) {
          if (/^\|[\s\-:|]+\|$/.test(l.trim())) { head = false; return; }
          var cells = l.split('|').slice(1, -1).map(function (c) { return inline(esc(c.trim())); });
          html += '<tr>' + cells.map(function (c) { return head ? '<th>' + c + '</th>' : '<td>' + c + '</td>'; }).join('') + '</tr>';
        });
        out.push(html + '</table>');
      } else { out.push(inline(esc(lines[i]))); i++; }
    }
    return out.join('<br>');
  };

  // ---------- auth ----------
  // HA's <home-assistant> element is normally the parent (the panel frame); Issue #1491: also look in the top window,
  // in case this page ends up one frame deeper (CAI18N.hass() tries the parent, then the top window). Without it the
  // only fallback is localStorage 'hassTokens', which the iOS app (external auth) never writes.
  function haAuth() {
    var h = I.hass();
    return h && h.auth ? h.auth : null;
  }
  async function getToken() {
    var auth = haAuth();
    if (auth) {
      if (auth.data && auth.data.expires && auth.data.expires - Date.now() < 300000) {
        try { await auth.refreshAccessToken(); } catch (e) { /* refresh failed */ }
      }
      if (auth.data && auth.data.access_token) return auth.data.access_token;
    }
    try {
      var stored = localStorage.getItem('hassTokens');
      if (stored) { var tk = JSON.parse(stored); if (tk && tk.access_token) return tk.access_token; }
    } catch (e) { /* unavailable */ }
    return null;
  }
  async function refreshToken() {
    var auth = haAuth();
    if (auth) {
      try { await auth.refreshAccessToken(); if (auth.data && auth.data.access_token) return auth.data.access_token; } catch (e) { /* ignore */ }
    }
    return null;
  }
  ND.getToken = getToken;
  ND.isAdmin = function () {
    var h = I.hass();
    return !h || !h.user || h.user.is_admin !== false;
  };

  // ---------- API (zone-aware) ----------
  ND.withZone = function (path) {
    if (!ND.zone) return path;
    return path + (path.indexOf('?') >= 0 ? '&' : '?') + 'entry_id=' + encodeURIComponent(ND.zone);
  };
  // Issue #1454: every request names a zone. With none known yet (first load, nothing stored) the zone list comes from
  // GET zones (names no zone by design, raises nothing) and a zone is picked first; with no zone loaded at all
  // (Climate Advisor still starting) the request is not sent. An unscoped request raises the "Ambiguous zone
  // selection" Repairs card (owner's rule, Issue #1418), so the dashboard never sends one.
  ND.STARTING = 'Climate Advisor is starting';
  function startingError() { var e = new Error(ND.STARTING); e.status = 503; e.starting = true; return e; } // internal: the page shows dashboard.core.starting_retry
  ND.scopedPath = async function (path) {
    if (!ND.zone) await ND.ensureZone();
    if (!ND.zone) throw startingError();
    return ND.withZone(path);
  };
  async function request(path, opts, parse) {
    opts = opts || {};
    // zoneless: only GET zones (refreshZones below), the one view that names no zone by design
    if (!opts.zoneless) path = await ND.scopedPath(path);
    var token = await getToken();
    var headers = Object.assign({}, opts.headers || {});
    if (token) headers.Authorization = 'Bearer ' + token;
    var resp = await fetch('/api/climate_advisor/' + path, Object.assign({ credentials: 'same-origin' }, opts, { headers: headers }));
    if (resp.status === 401) {
      var fresh = await refreshToken();
      if (fresh && fresh !== token) {
        headers.Authorization = 'Bearer ' + fresh;
        resp = await fetch('/api/climate_advisor/' + path, Object.assign({ credentials: 'same-origin' }, opts, { headers: headers }));
      } else { throw new Error('HTTP 401'); }
    }
    if (!resp.ok) {
      var msg = 'HTTP ' + resp.status, b = null;
      try {
        b = await resp.json();
        if (b) {
          var wire = (b.error_msg && ND.text(b, 'error')) || (b.message_msg && ND.text(b, 'message'));
          if (wire) msg = wire;
          else if (b.message) msg = b.message;
          else if (b.error) msg = b.error;
        }
      } catch (e) { /* ignore */ }
      var err = new Error(msg); err.status = resp.status; err.body = b; // callers tell 'no plan yet' (503) from a failure
      throw err;
    }
    return parse ? resp.json() : resp;
  }
  ND.api = function (path, opts) { return request(path, opts, true); };
  ND.post = function (path, body) {
    return request(path, Object.assign({ method: 'POST', headers: { 'Content-Type': 'application/json' } },
      body !== undefined ? { body: JSON.stringify(body) } : {}), true);
  };
  ND.stream = function (path, body) { // ai_investigate (server-sent events)
    return request(path, { method: 'POST', headers: { Accept: 'text/event-stream', 'Content-Type': 'application/json' }, body: JSON.stringify(body) }, false);
  };

  // ---------- zone ----------
  var zoneSig = null;
  function renderZones(zones, count) {
    var wrap = ND.$('zone-wrap'), sel = ND.$('zone-select');
    if (!zones || !zones.length) { // none loaded (still starting): keep the zone, it is listed again once it is up
      wrap.hidden = true; sel.textContent = ''; zoneSig = null;
      return false;
    }
    if (count <= 1) { // Issue #1454: one zone is still named on every request; only the picker is hidden
      wrap.hidden = true; sel.textContent = ''; zoneSig = null;
      if (ND.zone === zones[0].entry_id) return false;
      ND.zone = zones[0].entry_id; ND.ls.set(ZONE_KEY, ND.zone);
      return true;
    }
    var sig = zones.map(function (z) { return z.entry_id; }).join(',');
    var changed = false;
    // Issue #1418: re-pick even when the zone list is unchanged, so a missing or unlisted ND.zone is always corrected
    // (left null, every later request went out unscoped and came back with the first zone's data).
    if (!ND.zone || !zones.some(function (z) { return z.entry_id === ND.zone; })) {
      ND.zone = zones[0].entry_id; ND.ls.set(ZONE_KEY, ND.zone); changed = true;
    }
    if (sig !== zoneSig) {
      zoneSig = sig;
      sel.innerHTML = zones.map(function (z) {
        return '<option value="' + ND.esc(z.entry_id) + '">' + ND.esc(z.title || z.entry_id) + '</option>';
      }).join('');
    }
    sel.value = ND.zone;
    wrap.hidden = false;
    return changed;
  }

  // The zone list from GET zones (Issue #1454). renderZones() keeps a listed zone, re-picks an unlisted one, and keeps
  // the zone while the list is empty (still starting).
  ND.refreshZones = async function () {
    var d = await request('zones', { zoneless: true }, true);
    var zones = d && Array.isArray(d.zones) ? d.zones : [];
    renderZones(zones, zones.length);
    return zones;
  };
  var zonePending = null;
  ND.ensureZone = function () { // one zone-list request shared by everything that fires before a zone is known
    if (ND.zone) return Promise.resolve(ND.zone);
    if (!zonePending) {
      zonePending = ND.refreshZones().catch(function () { return null; })
        .then(function () { zonePending = null; return ND.zone; });
    }
    return zonePending;
  };

  // ---------- status, health, banners ----------
  // Issue #1454: a failed status call (a 503 while Home Assistant restarts, a 404 before the views are registered, a
  // network error) re-reads the zone list and retries the SAME zone after a back-off, then shows "Climate Advisor is
  // starting"; the minute poll keeps trying. Before, the 503 retry dropped the zone and raised the Repairs card.
  ND.STATUS_BACKOFF_MS = [2000, 5000, 10000];
  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  ND.loadStatus = async function (attempt) {
    attempt = attempt || 0;
    try {
      var data = await ND.api('status');
      if (data.zone_selection_required) { // not expected (the request named a zone): re-pick from the list, retry
        renderZones(data.zones, data.zone_count);
        if (attempt < ND.STATUS_BACKOFF_MS.length) return ND.loadStatus(attempt + 1);
        return null;
      }
      renderZones(data.zones, data.zone_count);
      var recovered = ND._statusDown || attempt > 0;
      ND._statusDown = false;
      await settleLanguage(data.language); // first good status: the backend language is the third language candidate
      ND.status = data;
      ND.unit = data.unit || ND.unit;
      renderHealth(data);
      ND.renderBanners();
      ND.emit('status', data);
      if (recovered && !ND._booting) ND.emit('refresh'); // the tab's own loads failed while Climate Advisor was starting
      return data;
    } catch (e) {
      if (e.status === 400 || e.status === 401 || e.message === 'HTTP 401') return statusFailed(ND.t('dashboard.core.status_failed', { error: e.message }));
      var before = ND.zone;
      try { await ND.refreshZones(); } catch (e2) { /* zones not served yet: still starting */ }
      if (attempt < ND.STATUS_BACKOFF_MS.length) {
        if (!ND.status) { ND.$('health-text').textContent = ND.t('dashboard.core.connecting'); }
        // a stored zone that is no longer listed was just re-picked: retry it now; the same zone waits
        await wait(ND.zone !== before && ND.zone ? 0 : ND.STATUS_BACKOFF_MS[attempt]);
        return ND.loadStatus(attempt + 1);
      }
      var starting = e.starting || !e.status || e.status === 404 || e.status >= 500;
      return statusFailed(starting ? ND.t('dashboard.core.starting_retry') : ND.t('dashboard.core.status_failed', { error: e.message }));
    }
  };
  // The language is resolved before the first render from ?lang=, the parent's hass.language, then (here) the status
  // payload's `language`, then the browser. Called once, with the first status payload; a changed result re-fills the
  // static markup (the first init() ran without the status language).
  var langSettled = false;
  async function settleLanguage(statusLanguage) {
    if (langSettled) return;
    langSettled = true;
    var before = I.lang;
    try { await I.init({ statusLanguage: statusLanguage }); } catch (e) { /* init always resolves */ }
    if (I.lang !== before) I.apply(document);
  }
  function statusFailed(text) {
    ND._statusDown = true;
    ND.status = null;
    ND.$('health-text').textContent = text;
    ND.$('health').className = 'health bad';
    ND.renderBanners();
    return null;
  }
  function renderHealth(s) {
    var ok = s.coordinator_healthy !== false;
    ND.$('health').className = 'health ' + (ok ? 'ok' : 'bad');
    ND.$('health-text').textContent = ND.t('dashboard.core.health_line', {
      health: ok ? 'ok' : 'bad', version: s.version ? String(s.version) : 'none', automation: s.automation_enabled ? 'on' : 'off'
    });
    ND.$('menu-toggle-automation').textContent = ND.t(s.automation_enabled ? 'dashboard.core.menu_pause' : 'dashboard.core.menu_resume');
  }

  // A banner part is plain text, or {h: html} when it carries names/values that need <bdi> isolation (ND.th output).
  function banner(level, title, text, actions, tabs, id) {
    var key = id || (title && title.h != null ? title.h : title);
    return { id: key, level: level, title: title, text: text || '', actions: actions || [], tabs: tabs || null };
  }
  function H(html) { return { h: html }; }
  function part(x) { return x && x.h != null ? x.h : ND.esc(x); }
  var B = 'dashboard.banner.';
  // The weather source is told by its config key (a code in the payload); the old friendly-name match is the fallback
  // for a payload without config_key (waits on the backend: entity_health_issues role code).
  function isWeatherIssue(i) { return i.config_key ? i.config_key === 'weather_entity' : /weather/i.test(i.friendly_name || ''); }
  var ISSUE_STATUS = { missing: B + 'status_missing', unavailable: B + 'status_unavailable' };
  var TREATED = { open: B + 'treated_open', closed: B + 'treated_closed' };
  ND.buildBanners = function (s, extra) {
    var b = [];
    if (s.coordinator_healthy === false) {
      b.push(banner('bad', ND.t(B + 'unavailable_title'), ND.t(B + 'unavailable_text', {
        known: s.stale_since ? 'yes' : 'no', since: s.stale_since ? ND.fmtTime(s.stale_since) : '',
        error: s.last_error || ND.t(B + 'unknown_error')
      })));
    }
    if (s.automation_enabled === false) {
      b.push(banner('warn', ND.t(B + 'off_title'), ND.t(B + 'off_text'),
        [{ label: ND.t(B + 'off_action'), act: 'toggle_automation' }]));
    }
    if (s.manual_override_active || s.grace_active) {
      var graceOnly = !s.manual_override_active && !s.fan_override_active && s.grace_active;
      b.push(banner('info', ND.t(graceOnly ? B + 'grace_title' : B + 'override_title'),
        ND.t(B + 'override_text'), [{ label: ND.t(graceOnly ? B + 'grace_action' : B + 'override_action'), act: 'cancel_override' }]));
    }
    if (s.fan_override_active || s.fan_off_hold_active) {
      var fanHold = !s.fan_override_active && s.fan_off_hold_active;
      b.push(banner('info', ND.t(fanHold ? B + 'fan_hold_title' : B + 'fan_override_title'), '',
        [{ label: ND.t(fanHold ? B + 'fan_hold_action' : B + 'fan_override_action'), act: 'cancel_fan_override' }]));
    }
    if (s.paused_by_door) {
      b.push(banner('warn', ND.t(B + 'paused_title'), ND.text(s, 'pause_suppressed_classification_text'), [{ label: ND.t(B + 'paused_action'), act: 'resume_from_pause' }]));
    }
    if (s.occupancy_mode === 'vacation' || s.occupancy_mode === 'away') {
      b.push(banner('info', ND.t(s.occupancy_mode === 'vacation' ? B + 'vacation_title' : B + 'away_title'),
        // Issue #1985: not while a thermostat set to Off leaves nothing on those temperatures; the Status tile says what is
        /^(arrival|away_(full_off|full_off_outage|off_hold|off_outage|restart_off|restart_on))$/.test(s.status_code || '') ? '' :
          ND.t(B + 'occupancy_text', { mode: s.occupancy_mode })));
    }
    (s.entity_health_issues || []).forEach(function (i) {
      var name = i.friendly_name || i.entity_id, st = i.status || 'unavailable';
      var stText = ISSUE_STATUS[st] ? ND.t(ISSUE_STATUS[st]) : st;
      var who = i.entity_id || i.friendly_name || '';
      var detail = ND.text(i, 'detail');
      b.push(banner('warn', H(ND.th(isWeatherIssue(i) ? B + 'weather_problem' : B + 'sensor_problem', { name: name })),
        H(ND.th(detail ? B + 'entity_issue_detail' : B + 'entity_issue', { entity: who, status: stText, detail: detail }))));
    });
    (s.contact_sensors || []).filter(function (c) { return c.unreadable; }).forEach(function (c) {
      b.push(banner('warn', H(ND.th(B + 'sensor_problem', { name: c.friendly_name })),
        H(ND.th(B + 'contact_unreadable', {
          last: TREATED[c.last_reading] ? ND.t(TREATED[c.last_reading]) : (c.last_reading || ND.t('dashboard.core.never')), treated: TREATED[c.treated_as] ? ND.t(TREATED[c.treated_as]) : String(c.treated_as)
        }))));
    });
    (s.invariant_violations || []).concat(s.hvac_control_issues || []).forEach(function (v) {
      b.push(banner('bad', ND.t(B + 'problem_title'), ND.text(v, 'detail')));
    });
    var ps = s.promise_summary;
    if (ps && ps.total_hits) {
      b.push(banner('info', ND.t(B + 'promises_title', { n: ps.total_hits }),  // Issue #1490 (was mislabelled '24 h')
        H((ps.promises || []).map(function (p) {
          return ND.th(B + 'promise_item', { label: String(ND.text(p, 'label') || p.promise).replace(/^\d+: /, ''), hits: p.hits });
        }).join(' · ')),
        [{ label: ND.t(B + 'promises_action'), href: '#analysis' }], ['status'], 'promises'));
    }
    if (extra && extra.reload_needed) {
      b.push(banner('warn', ND.t(B + 'reload_title'), ND.t(B + 'reload_text'),
        [{ label: ND.t(B + 'reload_action'), href: HA_CONFIG_URL, blank: true }]));
    }
    return b;
  };
  ND.renderBanners = function () {
    var host = ND.$('banners');
    var list = ND.status ? ND.buildBanners(ND.status, ND.extra) : [];
    list = list.filter(function (b) { return !b.tabs || b.tabs.indexOf(ND.active) >= 0; });
    var sig = JSON.stringify(list);
    if (sig === ND._bannerSig) return;
    ND._bannerSig = sig;
    host.innerHTML = '';
    list.forEach(function (b) {
      var el = document.createElement('div');
      el.className = 'banner ' + b.level;
      el.setAttribute('role', b.level === 'bad' ? 'alert' : 'status');
      // warn / bad banners need the viewer to act: they stay banners and start with the shared triangle (Issue #1928)
      el.innerHTML = (b.level === 'info' ? '' : ND.warnMark()) + '<div class="b-text"><strong>' + part(b.title) + '</strong>' + (b.text ? ' ' + part(b.text) : '') + '</div>';
      b.actions.forEach(function (a) {
        var c;
        if (a.href) {
          c = document.createElement('a'); c.href = a.href; c.className = 'btn small'; c.textContent = a.label;
          c.style.cssText = 'display:inline-flex;align-items:center;text-decoration:none;color:var(--ink)';
          if (a.blank) { c.target = '_blank'; c.rel = 'noopener'; }
        } else {
          c = document.createElement('button'); c.type = 'button'; c.className = 'btn small'; c.textContent = a.label;
          c.addEventListener('click', function () { ND.runAction(a.act, null, c); });
        }
        el.appendChild(c);
      });
      host.appendChild(el);
    });
  };
  ND.loadExtra = async function () { // settings_extra: reload-needed flag (404 until the view is registered)
    try { ND.extra = await ND.api('settings_extra'); ND.extraOk = true; } catch (e) { ND.extra = null; ND.extraOk = false; }
    ND.renderBanners();
    ND.emit('extra');
    return ND.extra;
  };

  // ---------- actions (POSTs) ----------
  ND.runAction = async function (action, body, btn) {
    if (btn) btn.disabled = true;
    try {
      var data = await ND.post(action, body);
      ND.toast(ND.text(data, 'message') || ND.t('dashboard.core.done'));
      ND.emit('action', action);
      if (action === 'toggle_automation' || action === 'cancel_override' || action === 'cancel_fan_override' || action === 'resume_from_pause') ND.emit('state-changed');
      setTimeout(function () { ND.loadStatus(); }, 700);
      return data;
    } catch (e) {
      ND.toast(e.message, 'err');
      return null;
    } finally { if (btn) btn.disabled = false; }
  };
  function initMenu() {
    var btn = ND.$('actions-btn'), menu = ND.$('actions-menu');
    function close(focus) { menu.hidden = true; btn.setAttribute('aria-expanded', 'false'); if (focus) btn.focus(); }
    function open() { menu.hidden = false; btn.setAttribute('aria-expanded', 'true'); var f = menu.querySelector('button'); if (f) f.focus(); }
    btn.addEventListener('click', function () { menu.hidden ? open() : close(); });
    btn.addEventListener('keydown', function (e) { if (e.key === 'ArrowDown') { e.preventDefault(); open(); } });
    menu.addEventListener('keydown', function (e) {
      var items = Array.prototype.slice.call(menu.querySelectorAll('button')), i = items.indexOf(document.activeElement);
      if (e.key === 'Escape') { e.preventDefault(); close(true); }
      else if (e.key === 'ArrowDown') { e.preventDefault(); items[(i + 1) % items.length].focus(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); items[(i - 1 + items.length) % items.length].focus(); }
      else if (e.key === 'Tab') close();
    });
    document.addEventListener('click', function (e) { if (!menu.hidden && !menu.contains(e.target) && !btn.contains(e.target)) close(); });
    menu.addEventListener('click', function (e) {
      var it = e.target.closest('button[data-action]');
      if (!it) return;
      close(true);
      var a = it.getAttribute('data-action');
      if (a === 'refresh') { ND.loadStatus(); ND.loadExtra(); ND.emit('refresh'); ND.toast(ND.t('dashboard.core.refreshed')); }
      else ND.runAction(a);
    });
  }

  // ---------- tabs (deep-linkable: #analysis, #settings/comfort) ----------
  ND.register = function (name, mod) { ND.mods[name] = mod; };
  ND.showTab = function (name, section, noHash) {
    if (TABS.indexOf(name) < 0) name = 'status';
    var prev = ND.active;
    ND.active = name;
    TABS.forEach(function (t) {
      var on = t === name, b = ND.$('tab-btn-' + t);
      b.setAttribute('aria-selected', on ? 'true' : 'false'); b.tabIndex = on ? 0 : -1;
      ND.$('panel-' + t).hidden = !on;
    });
    if (!noHash) {
      var h = '#' + name + (section ? '/' + section : '');
      if (location.hash !== h) { try { history.replaceState(null, '', h); } catch (e) { location.hash = h; } }
    }
    ND.renderBanners();
    var mod = ND.mods[name];
    if (mod && mod.show && prev !== name && !ND._booting) mod.show();
    if (section) {
      // #tab/section names the element `tab-section` (#settings/comfort) or, for a card link (Issue #1939), the id
      setTimeout(function () { ND.reveal(ND.$(name + '-' + section) || ND.$(section)); }, 50);
    }
  };
  function parseHash() {
    var h = (location.hash || '').replace(/^#/, '').split('/');
    return { tab: TABS.indexOf(h[0]) >= 0 ? h[0] : null, section: h[1] || null };
  }
  // Card links (one delegated listener) and Back to the entry a card link left: put the page back where it was (the
  // tab itself follows the #hash). Wired once at start-up, with the tabs.
  function initCardLinks() {
    document.addEventListener('click', function (e) {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      var a = e.target && e.target.closest ? e.target.closest('a[data-go]') : null;
      if (!a) return;
      e.preventDefault();
      ND.goTo(a.getAttribute('data-go-tab'), a.getAttribute('data-go'), a.getAttribute('data-go-filter'));
    });
    window.addEventListener('popstate', function (e) {
      var y = e.state && e.state.ndScroll;
      if (typeof y !== 'number') return;
      [60, 350].forEach(function (ms) { setTimeout(function () { window.scrollTo(0, y); }, ms); });
    });
  }
  function initTabs() {
    var btns = TABS.map(function (t) { return ND.$('tab-btn-' + t); });
    btns.forEach(function (b, i) {
      b.addEventListener('click', function () { ND.showTab(b.getAttribute('data-tab')); });
      b.addEventListener('keydown', function (e) {
        var n = -1;
        var fwd = ND.rtl() ? 'ArrowLeft' : 'ArrowRight', back = ND.rtl() ? 'ArrowRight' : 'ArrowLeft'; // keys follow reading direction
        if (e.key === fwd) n = (i + 1) % btns.length;
        else if (e.key === back) n = (i - 1 + btns.length) % btns.length;
        else if (e.key === 'Home') n = 0;
        else if (e.key === 'End') n = btns.length - 1;
        if (n >= 0) { e.preventDefault(); btns[n].focus(); ND.showTab(TABS[n]); }
      });
    });
    window.addEventListener('hashchange', function () {
      var p = parseHash();
      if (p.tab) ND.showTab(p.tab, p.section, true);
    });
  }

  // ---------- zone select ----------
  function initZone() {
    ND.$('zone-select').addEventListener('change', function (e) {
      ND.zone = e.target.value; ND.ls.set(ZONE_KEY, ND.zone);
      ND.loadStatus(); ND.loadExtra();
      ND.emit('zone');
    });
  }

  // ---------- return tab (Issue #1491) ----------
  // The accuracy page opens in this same frame; its "Back to dashboard" goes to entry.html, which carries no #tab.
  // A link that leaves the dashboard remembers its tab for this browsing session; the next boot with no #tab opens
  // it. Every boot (and a back/forward cache restore) clears it, so it is used at most once.
  var RETURN_KEY = 'climate_advisor_return_tab';
  ND.rememberReturnTab = function (tab) { try { sessionStorage.setItem(RETURN_KEY, tab); } catch (e) { /* private mode */ } };
  function takeReturnTab() {
    var t = null;
    try { t = sessionStorage.getItem(RETURN_KEY); sessionStorage.removeItem(RETURN_KEY); } catch (e) { t = null; }
    return TABS.indexOf(t) >= 0 ? t : null;
  }
  window.addEventListener('pageshow', function (ev) { if (ev.persisted) takeReturnTab(); });

  // ---------- boot ----------
  ND.start = async function () {
    ND._booting = true;
    try { localStorage.removeItem('climate_advisor_dashboard'); } catch (e) { /* private mode */ } // an older version's classic/new choice (Issue #1762)
    try { await I.ready; } catch (e) { /* init always resolves */ }
    I.apply(document); // the static markup, in the viewer's language, before the first render
    ND.zone = ND.ls.get(ZONE_KEY) || null;
    initMenu(); initTabs(); initCardLinks(); initZone();
    ND.emit('init');
    var p = parseHash(), back = takeReturnTab(), fromBack = !p.tab && !!back;
    if (fromBack) p.tab = back;
    ND.showTab(p.tab || 'status', p.section, !fromBack); // a returned-to tab writes its #hash, as a click would
    var token = null;
    for (var i = 0; i < 20 && !token; i++) { token = await getToken(); if (!token) await new Promise(function (r) { setTimeout(r, 250); }); }
    await ND.loadStatus();
    ND.loadExtra();
    ND._booting = false;
    ND.emit('ready');
    var mod = ND.mods[ND.active];
    if (mod && mod.show) mod.show();
    if (p.section) ND.showTab(ND.active, p.section, true);
    (function poll() {
      setTimeout(async function () {
        await ND.loadStatus(); ND.loadExtra();
        ND.emit('poll');
        poll();
      }, 60000);
    })();
  };
})();
