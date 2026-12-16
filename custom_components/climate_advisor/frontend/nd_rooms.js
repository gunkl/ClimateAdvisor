/* Issue #1353 (R3a PR 5): the Rooms panel on the Analysis tab - how each room of the zone compares with the main sensor
   and which register (or radiator / floor-loop valve) to adjust. Reads only GET rooms (display only: Climate Advisor never moves a register or damper).
   The section stays hidden for a zone with no rooms. Every sentence is a catalog message (dashboard.rooms.*). */
(function () {
  'use strict';
  var $ = ND.$, esc = ND.esc, I = window.CAI18N;
  function T(key, params) { return I.t('dashboard.rooms.' + key, params); }
  var seq = 0, shown = false;
  function sym(p) { return ND.sym(p && p.unit); }
  // a temperature or a difference in the zone's unit as the API sent it (already converted); differences carry a sign
  function temp(v, p) { return v == null ? '—' : ND.num(v, 1) + sym(p); }
  // a zero (or a tiny negative that rounds to zero) is shown without a sign: never "-0.0"
  function signed(v, p) { if (v == null) return '—'; var r = Math.round(v * 10) / 10 || 0; return (r > 0 ? '+' : '') + ND.num(r, 1) + sym(p); }
  function dur(hours) { return I.fmt.duration(Math.round(hours * 3600)); }
  function bdi(text) { return '<bdi>' + esc(text) + '</bdi>'; }

  // A radiators / underfloor zone (the zone's own setting, sent by the API; never guessed) turns a valve, not a register,
  // so its heating advice says valve. Cooling and forced air keep the register words.
  function valveZone(p) { return p.heating_system === 'radiators' || p.heating_system === 'underfloor'; }
  function adviceText(block, p, season) {
    if (block.advice === 'learning') return T('advice.learning', { hours: dur(block.hours), needed: dur(p.min_hours) });
    var valve = season === 'heating' && valveZone(p) && (block.advice === 'open_more' || block.advice === 'close_a_bit');
    return T('advice.' + block.advice + (valve ? '_valve' : ''));
  }
  function seasonCell(block, p) {
    if (!block) return '<span class="empty">—</span>';
    return esc(T('cell', { offset: signed(block.offset, p), duration: dur(block.hours) }));
  }
  function adviceCell(room, p) {
    var lines = ['heating', 'cooling'].filter(function (s) { return room[s]; }).map(function (s) {
      var block = room[s], act = block.advice === 'open_more' || block.advice === 'close_a_bit';
      var text = esc(T('advice_line', { season: T('season.' + s), advice: adviceText(block, p, s) }));
      return '<li' + (act ? ' class="act"' : '') + '>' + (act ? '<strong>' + text + '</strong>' : text) + '</li>';
    });
    if (!lines.length) return '<span class="empty">' + esc(T('advice.none')) + '</span>';
    return '<ul class="rooms-advice">' + lines.join('') + '</ul>';
  }
  function demandCell(room) {
    var known = ['heat_needed', 'cool_needed', 'satisfied'].indexOf(room.state) >= 0;
    var cls = room.state === 'heat_needed' ? 'st-heat' : room.state === 'cool_needed' ? 'st-cool' : room.state === 'satisfied' ? 'st-ok' : 'st-na';
    var out = '<span class="' + cls + '">' + esc(T('demand.' + (known ? room.state : 'unavailable'))) + '</span>';
    // Issue #1587 (step 2): a room not in use is judged with the wider empty-room margin; the comfort score is the
    // time outside its own target today (shown only when there is some).
    if (room.in_use === false) out += '<div class="why">' + esc(T('not_in_use')) + '</div>';
    if (room.minutes_outside_target > 0) out += '<div class="why">' + esc(T('outside_today', { duration: I.fmt.duration(room.minutes_outside_target * 60) })) + '</div>';
    return out;
  }
  // the room's temperature series as a small line; gaps (null) break it. Time runs left to right in every language.
  function sparkline(room, p) {
    var vals = room.trend || [], W = 120, H = 28, pts = vals.filter(function (v) { return v != null; });
    if (!pts.length) return '<span class="empty">' + esc(T('trend_none')) + '</span>';
    var lo = Math.min.apply(null, pts), hi = Math.max.apply(null, pts), span = hi - lo || 1, n = vals.length;
    var segs = [], cur = [];
    vals.forEach(function (v, i) {
      if (v == null) { if (cur.length) segs.push(cur); cur = []; return; }
      var x = n > 1 ? 1 + i * (W - 2) / (n - 1) : W / 2, y = H - 2 - (v - lo) / span * (H - 4);
      cur.push(x.toFixed(1) + ',' + y.toFixed(1));
    });
    if (cur.length) segs.push(cur);
    var label = T('trend_label', { room: room.name, days: p.window_days, low: temp(lo, p), high: temp(hi, p) });
    var body = segs.map(function (s) {
      if (s.length === 1) { var xy = s[0].split(','); return '<circle cx="' + xy[0] + '" cy="' + xy[1] + '" r="1.5" fill="currentColor"/>'; }
      return '<polyline fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" points="' + s.join(' ') + '"/>';
    }).join('');
    return '<svg class="spark" viewBox="0 0 ' + W + ' ' + H + '" width="' + W + '" height="' + H + '" role="img" aria-label="' + esc(label) + '" style="direction:ltr">' + body + '</svg>';
  }

  // Issue #1353 step 4: the one or two register changes to make first (the payload ranks them), with why the room is off
  // when the short and long runs tell (a gap that grows on long runs, or one that stays the same).
  // Literal keys, so the catalog checker sees them used.
  var PATTERN_KEYS = { grows_on_long_runs: 'pattern.grows_on_long_runs', steady: 'pattern.steady' };
  function suggestions(p) {
    var list = (p.suggestions || []).map(function (s) {
      var line = esc(T('top_item', { room: s.room, season: T('season.' + s.season), advice: adviceText(s, p, s.season), offset: signed(s.offset, p) }));
      var whyKey = PATTERN_KEYS[s.pattern];
      var why = whyKey ? '<div class="why">' + esc(T(whyKey)) + '</div>' : '';
      return '<li>' + line + why + '</li>';
    });
    if (!list.length) return '';
    return '<div class="rooms-top"><strong>' + esc(T('top_title')) + '</strong><ol>' + list.join('') + '</ol></div>';
  }

  // Issue #1587 step 4: does running the furnace blower on its own even out the rooms, per situation (learned from every
  // blower-only run and from short tests while away). Display only; the payload's blower_balance is null for a zone
  // without a forced-air thermostat. A situation key is "<season>|<closed|open>|<after_run|under_30|30_120|longer>".
  var SINCE = { after_run: 'after_run', under_30: 'under_30', '30_120': 'mid', longer: 'longer' };
  function blowerChange(f, p) {
    if (f == null) return '—';
    var v = Math.abs(ND.sym(p.unit) === '°C' ? f * 5 / 9 : f);
    return ND.num(v, 1) + sym(p);
  }
  function blowerSituation(key) {
    var parts = String(key || '').split('|');
    return T('blower.situation', { season: parts[0] || '', windows: parts[1] || '', since: SINCE[parts[2]] || 'longer' });
  }
  function blowerVerdict(v, b, p) {
    var text = v.verdict === 'helps' ? T('blower.helps', { change: blowerChange(v.mean_f, p) })
      : v.verdict === 'no_help' ? T('blower.no_help')
      : T('blower.unknown', { runs: v.runs || 0, needed: b.runs_needed || 5 });
    return v.vacation_only ? T('blower.vacation', { verdict: text }) : text;
  }
  function blower(p) {
    var b = p.blower_balance;
    if (!b) return '';
    var out = '<div class="rooms-blower" id="rooms-blower"><strong>' + esc(T('blower.title')) + '</strong>';
    if (!b.learning) return out + '<div class="note">' + esc(T('blower.off')) + '</div></div>';
    out += '<div class="note">' + esc(T('blower.intro')) + '</div>';
    // Issue #1587 step 5: Climate Advisor's balancing runs (on by default; off: it only learns)
    if (b.runs === false) out += '<div class="note" id="rooms-blower-runs">' + esc(T('blower.runs_off')) + '</div>';
    else if (b.runs === true) out += '<div class="note" id="rooms-blower-runs">' + esc(T('blower.runs_on')) + '</div>';
    if (b.trial && b.trial.until) {
      var until = new Date(b.trial.until);
      out += '<div class="note" role="status">' + esc(T('blower.testing', { time: isNaN(until) ? '' : I.fmt.time(until) })) + '</div>';
    }
    if (b.balancing && b.balancing.until) {
      var bUntil = new Date(b.balancing.until);
      out += '<div class="note" role="status" id="rooms-blower-balancing">' + esc(T('blower.balancing', { time: isNaN(bUntil) ? '' : I.fmt.time(bUntil) })) + '</div>';
    } else if (b.would_help === true) {
      out += '<div class="note" role="status" id="rooms-blower-would-help">' + esc(T('blower.would_help')) + '</div>';
    }
    var verdicts = b.verdicts || {};
    if (b.context && verdicts[b.context]) {
      out += '<div>' + esc(T('blower.now', { situation: blowerSituation(b.context), verdict: blowerVerdict(verdicts[b.context], b, p) })) + '</div>';
    }
    var seen = Object.keys(verdicts).filter(function (k) { return verdicts[k].runs > 0; });
    if (!seen.length) return out + '<div class="empty">' + esc(T('blower.none')) + '</div></div>';
    return out + '<ul class="rooms-blower-list">' + seen.map(function (k) {
      return '<li data-situation="' + esc(k) + '">' + esc(T('blower.item', { situation: blowerSituation(k), verdict: blowerVerdict(verdicts[k], b, p) })) + '</li>';
    }).join('') + '</ul></div>';
  }

  // The panel's HTML for one payload (also what the node tests read).
  function html(p) {
    var rooms = p.rooms || [];
    var anyData = rooms.some(function (r) { return r.heating || r.cooling; });
    var head = ['room', 'now', 'demand'].map(function (c) { return '<th scope="col">' + esc(T('col.' + c)) + '</th>'; }).join('')
      + '<th scope="col">' + esc(T('col.advice')) + '</th>'
      + '<th scope="col">' + esc(T('col.offset_heating')) + '</th><th scope="col">' + esc(T('col.offset_cooling')) + '</th>'
      + '<th scope="col">' + esc(T('col.trend')) + '</th>';
    var rows = rooms.map(function (r) {
      return '<tr data-room="' + esc(r.id) + '"><th scope="row">' + esc(r.name) + '</th>'
        + '<td>' + bdi(temp(r.temperature, p)) + '</td><td>' + demandCell(r) + '</td>'
        + '<td class="advice-cell">' + adviceCell(r, p) + '</td>'
        + '<td>' + seasonCell(r.heating, p) + '</td><td>' + seasonCell(r.cooling, p) + '</td>'
        + '<td class="trend-cell">' + sparkline(r, p) + '</td></tr>';
    }).join('');
    return (anyData ? '' : '<div class="note" role="status">' + esc(T('empty_all', { needed: dur(p.min_hours) })) + '</div>')
      + suggestions(p)
      + '<div class="scroll-x"><table class="rooms-table"><caption class="sr-only">' + esc(T(valveZone(p) ? 'caption_valve' : 'caption')) + '</caption>'
      + '<thead><tr>' + head + '</tr></thead><tbody>' + rows + '</tbody></table></div>'
      + blower(p);
  }
  function render(p) {
    var section = $('analysis-rooms');
    var has = !!(p && p.rooms && p.rooms.length);
    section.hidden = !has;
    shown = has;
    if (!has) return;
    $('an-rooms-note').textContent = T(valveZone(p) ? 'advice_note_valve' : 'advice_note');
    $('an-rooms-sub').textContent = T('sub', { days: p.window_days });
    $('an-rooms-how').textContent = T('how', { limit: temp(p.limit, p), needed: dur(p.min_hours) });
    $('an-rooms').innerHTML = html(p);
  }
  async function load() {
    if (ND.active !== 'analysis') return;
    var mine = ++seq;
    try {
      var p = await ND.api('rooms');
      if (mine === seq) render(p);
    } catch (e) {
      if (mine !== seq) return;
      if (e.status === 404 || e.status === 503 || e.starting || !shown) { if (!shown) $('analysis-rooms').hidden = true; return; }
      $('an-rooms').innerHTML = '<div class="err">' + esc(T('load_failed', { error: e.message })) + '</div>';
    }
  }

  ND.rooms = { load: load, html: html, render: render, sparkline: sparkline, suggestions: suggestions, blower: blower };
  ND.on('zone', function () { shown = false; $('analysis-rooms').hidden = true; load(); });
  ND.on('refresh', load);
  ND.on('state-changed', load);
  ND.on('poll', load);
})();
