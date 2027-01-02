/* Issue #1930: the Rooms section, one renderer for the dashboard's Analysis tab (nd_rooms.js) and the Home Assistant
   dashboard card (climate-advisor-rooms-card). Display only: Climate Advisor never moves a register, valve or damper.

   window.CARoomsView.render(container, payload, {unit, styleRoot}) draws the section into `container` and returns
   {update(payload, opts)}; `payload` is the GET /api/climate_advisor/rooms body (the climate_advisor.get_rooms
   service answers the same). `unit` overrides payload.unit; `styleRoot` is where the scoped styles (and the tooltip
   styles from ca_warn.js) go: a card's shadow root; by default the container's own root node. No heading is drawn:
   the host shows its own "Rooms" title. CARoomsView.html(payload, opts) returns the markup (the node tests read it).
   Depends only on window.CAI18N, window.CAWarn (ca_warn.js) and CSS custom properties: the dashboard's tokens when they
   exist, Home Assistant's theme variables otherwise.

   What it draws: one shared 24-hour timeline (a row of heating or cooling runs, then one strip per room: below / in /
   above its own target, with a thin line under it while that room steered, red for a warmer push and blue for a cooler
   one, darker for a bigger push), a meter of where each room sits in its target now with its 24-hour average, the key
   under the chart, the table (between runs over 24 hours and 7 days, while heating or cooling over 7 days, hours
   steered), the suggestions (rooms needing a change first, the Steering pill on the room steering now, a warning
   triangle when the change would likely overheat or overcool the room while the system runs), and the collapsed
   sections: running the blower on its own, damper and valve signals, steering setup with the thermostat setting over
   24 hours, and how this is worked out. Fields a backend older than #1930 does not send are shown as unknown or as
   still learning. Every sentence is a catalog message (dashboard.rooms.*). */
(function () {
  'use strict';
  var root = window;
  var P = 'dashboard.rooms.';
  function I() { return root.CAI18N; }
  function T(key, params) { return I().t(P + key, params); }
  function esc(s) { return I().esc(s == null ? '' : String(s)); }
  function W() { return root.CAWarn; }

  // ------------------------------------------------------------------------------------------------ numbers
  function isC(ctx) { return ctx.unit === 'celsius' || ctx.unit === '°C'; }
  function num(v, d) { return I().fmt.number(Number(v), { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false }); }
  function r1(v) { return Math.round(Number(v) * 10) / 10 || 0; }
  function sym(ctx) { return isC(ctx) ? '°C' : '°F'; }
  function temp(v, ctx) { return v == null || isNaN(v) ? '—' : num(v, 1) + sym(ctx); }
  function delta(v, ctx) { return v == null || isNaN(v) ? '—' : num(Math.abs(r1(v)), 1) + sym(ctx); }
  // a signed difference: a zero (or a tiny negative that rounds to zero) is shown without a sign, never "-0.0"
  function signed(v, ctx) { if (v == null) return '—'; var r = r1(v); return (r > 0 ? '+' : '') + num(r, 1) + sym(ctx); }
  // a duration; none at all reads "0 min" (the shared formatter never goes below one minute)
  function durS(secs) { return secs >= 30 ? I().fmt.duration(Math.round(secs)) : I().t('common.duration.min', { n: 0 }); }
  function dur(hours) { return durS((Number(hours) || 0) * 3600); }
  function bdi(text) { return '<bdi>' + esc(text) + '</bdi>'; }
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function f1(v) { return (Math.round(v * 100) / 100).toFixed(2); }
  // Issue #1982: a "06:30:00" setting is already Home Assistant's wall clock; shown as written, never shifted by a zone
  function clock(hhmm) { return I().fmt.wallTime(hhmm) || ''; }
  // Issue #1982: an instant from the API, in Home Assistant's zone like the rest of the dashboard (CAI18N.fmt.time);
  // the ISO string itself is passed so that with no zone known the wall clock it carries is shown, not the browser's
  function at(iso) { return typeof iso === 'string' && isFinite(Date.parse(iso)) ? I().fmt.time(iso) : ''; }
  function valveZone(p) { return p.heating_system === 'radiators' || p.heating_system === 'underfloor'; }
  // Issue #2009: one heater without ducts. Nothing to turn per room while heating; its cooling may still have registers.
  function oneHeater(p) { return p.heating_system === 'room_heater'; }
  function hasRegisters(p) { return !oneHeater(p) || p.rooms.some(function (r) { return !!r.cooling; }); }

  // Literal keys, so the catalog checker sees them used.
  var SEASON_KEYS = { heating: 'season.heating', cooling: 'season.cooling' };
  var DEMAND_KEYS = { heat_needed: 'demand.heat_needed', cool_needed: 'demand.cool_needed', satisfied: 'demand.satisfied' };
  var ADVICE_KEYS = {
    open_more: 'advice.open_more', close_a_bit: 'advice.close_a_bit', balanced: 'advice.balanced',
    open_more_valve: 'advice.open_more_valve', close_a_bit_valve: 'advice.close_a_bit_valve',
    cooler_is_normal: 'advice.cooler_is_normal', warmer_is_normal: 'advice.warmer_is_normal'
  };
  var PATTERN_KEYS = { grows_on_long_runs: 'pattern.grows_on_long_runs', steady: 'pattern.steady' };
  var CAUTION_KEYS = { overheat: 'caution.overheat', overcool: 'caution.overcool' };
  var KEY_ITEMS = { below: 'key.below', in: 'key.in', above: 'key.above', unknown: 'key.unknown' };

  // ------------------------------------------------------------------------------------------------ the 24 hours
  function windowOf(p) {
    var d = p.day || {}, t0 = Date.parse(d.start), t1 = Date.parse(d.end);
    if (isFinite(t0) && isFinite(t1) && t1 > t0) return { t0: t0, t1: t1 };
    var now = Date.now();
    return { t0: now - 864e5, t1: now, guessed: true };
  }
  function pct(ts, w) { var t = Date.parse(ts); return isFinite(t) ? clamp((t - w.t0) / (w.t1 - w.t0) * 100, 0, 100) : null; }
  // a piece of a bar placed by time; the bars run left to right in every language (direction: ltr on the bar)
  function piece(cls, from, to, w, extra, minWidth) {
    var a = pct(from, w), b = pct(to, w);
    if (a == null || b == null || b < a) return '';
    return '<i class="' + cls + '" style="inset-inline-start:' + f1(a) + '%;width:' + f1(Math.max(b - a, minWidth || 0)) + '%' +
      (extra && extra.style ? ';' + extra.style : '') + '"' + (extra && extra.title ? ' title="' + esc(extra.title) + '"' : '') + '></i>';
  }
  function runSeason(p) {
    var runs = p.heating_runs || [], heat = false, cool = false;
    runs.forEach(function (r) { if (r.season === 'cooling') cool = true; else heat = true; });
    if (heat && cool) return 'both';
    if (cool) return 'cooling';
    if (heat) return 'heating';
    return p.zone_hvac_action === 'cooling' ? 'cooling' : 'heating';
  }
  // the season the between-runs rows are named after: the one running now, else the one that ran in the last 24 hours
  function mainSeason(p) {
    if (p.zone_hvac_action === 'heating' || p.zone_hvac_action === 'cooling') return p.zone_hvac_action;
    var s = runSeason(p);
    return s === 'both' ? 'heating' : s;
  }
  function whereNow(room) {
    var t = room.target, v = room.temperature;
    if (!t || t.low == null || t.high == null || v == null) return null;
    return v < t.low ? 'below' : v > t.high ? 'above' : 'in';
  }
  function stripHtml(room, w) {
    var segs = room.strip || [];
    var off = room.in_use === false ? ' car-off' : '';
    if (!segs.length || w.guessed) {
      return '<div class="car-strip car-unk' + off + '" role="img" aria-label="' + esc(T('tl.strip_unknown', { room: room.name })) + '"></div>';
    }
    var secs = { below: 0, in: 0, above: 0 };
    var body = segs.map(function (s) {
      var where = KEY_ITEMS[s.where] ? s.where : 'unknown';
      var len = (Date.parse(s.to) - Date.parse(s.from)) / 1000;
      if (secs[where] != null && len > 0) secs[where] += len;
      return where === 'unknown' ? '' : piece('car-s-' + where, s.from, s.to, w);
    }).join('');
    var label = T('tl.strip_label', { room: room.name, below: durS(secs.below), inside: durS(secs.in), above: durS(secs.above) });
    return '<div class="car-strip' + off + '" role="img" aria-label="' + esc(label) + '">' + body + '</div>';
  }
  // the steering line: red while that room pushed the thermostat warmer, blue cooler; stronger for a bigger push
  function steerLine(room, w, ctx) {
    var segs = (room.steered && room.steered.segments) || [];
    if (!segs.length || w.guessed) return '<div class="car-stl" aria-hidden="true"></div>';
    var full = isC(ctx) ? 1.1 : 2;
    return '<div class="car-stl" aria-hidden="true">' + segs.map(function (s) {
      var push = Number(s.push) || 0, warm = push >= 0;
      var title = T('tl.steer_seg', { from: at(s.from), to: at(s.to), n: delta(push, ctx), dir: warm ? 'warmer' : 'cooler' });
      var op = (0.35 + Math.min(Math.abs(push), full) / full * 0.65).toFixed(2);
      return piece(warm ? 'car-pw' : 'car-pc', s.from, s.to, w, { title: title, style: 'opacity:' + op }, 0.4);
    }).join('') + '</div>';
  }
  function meter(room, ctx) {
    var t = room.target;
    if (!t || t.low == null || t.high == null) return '';
    var pad = Math.max((t.high - t.low) * 0.35, isC(ctx) ? 1 : 2), lo = t.low - pad, hi = t.high + pad;
    function at(v) { return clamp((v - lo) / (hi - lo) * 100, 0, 100); }
    var where = whereNow(room);
    var label = T('tl.meter_label', { room: room.name, temp: temp(room.temperature, ctx), low: temp(t.low, ctx), high: temp(t.high, ctx),
      has_avg: room.avg_24h != null ? 'yes' : 'no', avg: temp(room.avg_24h, ctx) });
    return '<div class="car-meter" role="img" aria-label="' + esc(label) + '"><span class="car-zone" style="inset-inline-start:' + f1(at(t.low)) + '%;width:' + f1(at(t.high) - at(t.low)) + '%"></span>'
      + (room.avg_24h != null ? '<span class="car-avg" style="inset-inline-start:' + f1(at(room.avg_24h)) + '%"></span>' : '')
      + (room.temperature != null ? '<span class="car-dot car-d-' + (where || 'in') + '" style="inset-inline-start:' + f1(at(room.temperature)) + '%"></span>' : '')
      + '</div>';
  }
  function axis(w) {
    var labels = [0, 1, 2, 3].map(function (k) {
      return '<span' + (k % 2 ? ' class="car-q"' : '') + '>' + esc(I().fmt.hour(new Date(w.t0 + k * (w.t1 - w.t0) / 4))) + '</span>';
    });
    labels.push('<span>' + esc(T('tl.now')) + '</span>');
    return '<div class="car-axis">' + labels.join('') + '</div>';
  }

  // ------------------------------------------------------------------------------------------------ who steers now
  // From the payload's steering_now (who steers, the room ids, the numbers); a backend without it: from the steering
  // snapshot (rooms steering, or the bedroom sensor at night). Null when no room steers (away, main sensor, remote).
  function steerInfo(p) {
    var n = p.steering_now, s = p.steering;
    if (n) {
      if (n.who !== 'rooms' && n.who !== 'bedroom') return null;
      var ids = (n.room_ids || []).slice();
      if (!ids.length && n.who === 'bedroom' && p.bedroom_room_id) ids = [p.bedroom_room_id];
      return { who: n.who, ids: ids, setting: n.setting, push: n.push, reading: n.reading, target: n.target, until: n.until, group: s && s.group };
    }
    if (s && s.active) {
      var grp = (s.groups || {})[s.group || 'heating'] || {};
      return { who: 'rooms', ids: grp.used_ids || [], setting: s.setpoint, push: s.offset, reading: grp.average, target: grp.target, group: s.group };
    }
    if (s && s.reason === 'bedroom_sensor' && p.bedroom_room_id) {
      return { who: 'bedroom', ids: [p.bedroom_room_id], setting: null, push: null, reading: null, target: null, until: p.wake_time };
    }
    return null;
  }
  function nameOf(p, id) { var r = (p.rooms || []).filter(function (x) { return x.id === id; })[0]; return r ? r.name : id; }
  function steerTip(info, p, ctx) {
    var push = info.push == null ? null : Number(info.push);
    var common = {
      has_reading: info.reading != null && info.target != null ? 'yes' : 'no', reading: temp(info.reading, ctx), target: temp(info.target, ctx),
      pushed: info.setting == null ? 'unknown' : push != null && r1(push) !== 0 ? 'yes' : 'no', setting: temp(info.setting, ctx),
      n: delta(push, ctx), pdir: push != null && push < 0 ? 'below' : 'above'
    };
    if (info.who === 'bedroom') {
      var until = clock(info.until);
      return T('steer.tip.bedroom', Object.assign(common, { has_until: until ? 'yes' : 'no', until: until }));
    }
    var d = info.reading != null && info.target != null ? info.reading - info.target : 0;
    return T('steer.tip.rooms', Object.assign(common, {
      names: I().fmt.list(info.ids.map(function (id) { return nameOf(p, id); })), count: info.ids.length,
      group: info.group === 'cooling' || info.group === 'heating' ? info.group : 'none',
      dir: Math.abs(d) < 0.05 ? 'at' : d < 0 ? 'below' : 'above'
    }));
  }
  function pill(info, p, ctx) {
    return W().tip('<span class="car-pill">' + esc(T('pill')) + '</span>', T('pill_label'), steerTip(info, p, ctx));
  }

  // ------------------------------------------------------------------------------------------------ the table
  function learnCell(text) { return '<span class="car-lrn">' + esc(T('val.learning')) + '</span>' + W().info(text); }
  function betweenCell(b, span, p, ctx) {
    if (!b) return learnCell(T('learn.none'));
    if (b.learning || b.gap == null) {
      return learnCell(T('learn.between', { seen: dur(b.hours), has_needed: span === 'd7' && p.min_hours ? 'yes' : 'no', needed: dur(p.min_hours) }));
    }
    var g = r1(b.gap);
    if (g === 0) return '<span class="car-g">' + esc(T('val.in_target')) + '</span>';
    return '<span class="' + (g < 0 ? 'car-c' : 'car-w') + '">' + bdi(T('val.gap', { dir: g < 0 ? 'below' : 'above', gap: delta(g, ctx) })) + '</span>';
  }
  function whileCell(block, season, p, ctx) {
    var hours = block ? Number(block.hours) || 0 : 0;
    if (!block || block.offset == null || hours < (p.min_hours || 0)) {
      return learnCell(T('learn.while', { seen: dur(hours), season: season, needed: dur(p.min_hours) }));
    }
    var g = r1(block.offset);
    if (Math.abs(g) < 0.5) return '<span class="car-g">' + esc(T('val.same')) + '</span>';
    return '<span class="' + (g < 0 ? 'car-c' : 'car-w') + '">' + bdi(T('val.diff', { dir: g < 0 ? 'cooler' : 'warmer', gap: delta(g, ctx) })) + '</span>';
  }
  function steeredCell(room) {
    var s = room.steered;
    if (!s || (!(s.h24_hours > 0) && !(s.d7_hours > 0))) return '<span class="car-mute">—</span>';
    return '<span class="car-sb">' + bdi(dur(s.h24_hours)) + '</span> / ' + bdi(dur(s.d7_hours));
  }
  function tableSeasons(rooms, p) {
    var s = ['heating', 'cooling'].filter(function (k) { return rooms.some(function (r) { return r[k]; }); });
    return s.length ? s : [mainSeason(p)];
  }
  function table(rooms, p, ctx) {
    var season = mainSeason(p);
    function row(label, sub, cell) {
      return '<tr><th scope="row">' + esc(label) + (sub ? '<span class="car-rs">' + esc(sub) + '</span>' : '') + '</th>'
        + rooms.map(function (r) { return '<td>' + cell(r) + '</td>'; }).join('') + '</tr>';
    }
    var body = ['h24', 'd7'].map(function (span) {
      return row(T('tbl.between', { season: season, span: span }), '', function (r) { return betweenCell((r.between_runs || {})[span], span, p, ctx); });
    }).concat(tableSeasons(rooms, p).map(function (s) {
      return row(T('tbl.while', { season: s }), T('tbl.while_sub'), function (r) { return whileCell(r[s], s, p, ctx); });
    })).concat([row(T('tbl.steered'), '', steeredCell)]).join('');
    return '<div class="car-scroll"><table class="car-tbl"><caption class="car-sr">' + esc(T('tbl.caption')) + '</caption><thead><tr><td></td>'
      + rooms.map(function (r) { return '<th scope="col">' + esc(r.name) + '</th>'; }).join('') + '</tr></thead><tbody>' + body + '</tbody></table></div>';
  }

  // ------------------------------------------------------------------------------------------------ suggestions
  function isAct(block) { return !!block && (block.advice === 'open_more' || block.advice === 'close_a_bit'); }
  function rank(room) { return isAct(room.heating) || isAct(room.cooling) ? 0 : 1; }
  function patternFor(room, season, p) {
    var hit = (p.suggestions || []).filter(function (s) { return (s.room_id === room.id || s.room === room.name) && s.season === season && PATTERN_KEYS[s.pattern]; })[0];
    return hit ? T(PATTERN_KEYS[hit.pattern]) : '';
  }
  function learnTip(room, p) {
    var d7 = (room.between_runs || {}).d7;
    return d7 ? T('learn.between', { seen: dur(d7.hours), has_needed: p.min_hours ? 'yes' : 'no', needed: dur(p.min_hours) }) : T('learn.none');
  }
  // one season's advice: the words, and (for a change) the warning triangle and the reason
  function seasonAdvice(room, season, p, ctx) {
    var block = room[season], code = block.advice;
    if (!ADVICE_KEYS[code]) return { words: '<span class="car-mute">' + esc(T('still_learning')) + '</span>' + W().info(learnTip(room, p)), why: '' };
    if (code === 'balanced') return { words: '<span class="car-mute">' + esc(T(ADVICE_KEYS.balanced)) + '</span>', why: '' };
    var act = isAct(block), valve = act && season === 'heating' && valveZone(p);
    var text = esc(T(ADVICE_KEYS[code + (valve ? '_valve' : '')]));
    var g = Number(block.offset) || 0;
    if (CAUTION_KEYS[block.caution]) text += W().icon(T(CAUTION_KEYS[block.caution], { season: season, gap: delta(g, ctx) }));
    var why = [], d7 = (room.between_runs || {}).d7;
    if (d7 && d7.gap != null && r1(d7.gap) !== 0) why.push(T('reason.between', { dir: d7.gap < 0 ? 'below' : 'above', season: season, gap: delta(d7.gap, ctx) }));
    if (block.offset != null && (Number(block.hours) || 0) >= (p.min_hours || 0)) {
      var r = r1(g);
      why.push(T('gap', { dir: Math.abs(r) < 0.5 ? 'same' : r < 0 ? 'cooler' : 'warmer', gap: delta(r, ctx), season: season, duration: dur(block.hours) }));
    }
    var pattern = patternFor(room, season, p);
    if (pattern) why.push(pattern);
    return { words: text, why: why.map(function (x) { return '<span>' + esc(x) + '</span>'; }).join(' '), act: act };
  }
  function suggestion(room, p, ctx, info) {
    var seasons = ['heating', 'cooling'].filter(function (s) { return room[s]; });
    var steering = info && info.ids.indexOf(room.id) >= 0;
    var name = '<b>' + esc(room.name) + '</b>', head = name, lines = '';
    // "Room: advice", the punctuation from the catalog; the name and the advice are markup
    function withName(adv) { return esc(T('room_line', { room: '\u0001', advice: '\u0000' })).replace('\u0001', name).replace('\u0000', adv); }
    if (!seasons.length) {
      head = withName('<span class="car-mute">' + esc(T('still_learning')) + '</span>' + W().info(learnTip(room, p)));
    } else if (seasons.length === 1) {
      var one = seasonAdvice(room, seasons[0], p, ctx);
      head = withName(one.act ? '<span class="car-act">' + one.words + '</span>' : one.words);
      if (one.why) lines += '<span class="car-ar">' + one.why + '</span>';
    } else { // both seasons have data: one line each
      seasons.forEach(function (s) {
        var a = seasonAdvice(room, s, p, ctx);
        lines += '<span class="car-ar2' + (a.act ? ' car-act' : '') + '">' + esc(T('advice_line', { season: T(SEASON_KEYS[s]), advice: '\u0000' })).replace('\u0000', a.words) + '</span>';
        if (a.why) lines += '<span class="car-ar">' + a.why + '</span>';
      });
    }
    return '<li class="car-ai" data-room="' + esc(room.id) + '"><span class="car-at">' + head + '</span>'
      + (steering ? pill(info, p, ctx) : '') + lines + '</li>';
  }

  // ------------------------------------------------------------------------------------------------ blower (#1587)
  // Does running the furnace blower on its own even out the rooms, per situation. The payload's blower_balance is null
  // for a zone without a forced-air thermostat. A situation key is "<season>|<closed|open>|<since>".
  var SINCE = { after_run: 'after_run', under_30: 'under_30', '30_120': 'mid', longer: 'longer' };
  function blowerChange(f, ctx) { return f == null ? '—' : num(Math.abs(isC(ctx) ? f * 5 / 9 : f), 1) + sym(ctx); }
  function blowerSituation(key) {
    var parts = String(key || '').split('|');
    return T('blower.situation', { season: parts[0] || '', windows: parts[1] || '', since: SINCE[parts[2]] || 'longer' });
  }
  function blowerVerdict(v, b, ctx) {
    var text = v.verdict === 'helps' ? T('blower.helps', { change: blowerChange(v.mean_f, ctx) })
      : v.verdict === 'no_help' ? T('blower.no_help')
      : T('blower.unknown', { runs: v.runs || 0, needed: b.runs_needed || 5 });
    return v.vacation_only ? T('blower.vacation', { verdict: text }) : text;
  }
  function blower(p, ctx) {
    var b = p.blower_balance;
    if (!b) return '';
    var verdicts = b.verdicts || {};
    var line = !b.learning ? T('blower.off')
      : b.hvac_running ? T('blower.now_hvac', { mode: b.hvac_running }) : b.context && verdicts[b.context]
      ? T('blower.now', { situation: blowerSituation(b.context), verdict: blowerVerdict(verdicts[b.context], b, ctx) })
      : T('blower.none');
    var out = '<details class="car-d" id="rooms-blower"><summary>' + esc(T('blower.title')) + ' <span class="car-sum" id="rooms-blower-line">· ' + esc(line) + '</span></summary><div class="car-body">';
    if (!b.learning) return out + '</div></details>';
    var seen = Object.keys(verdicts).filter(function (k) { return verdicts[k].runs > 0; });
    if (b.trial && b.trial.until) {
      out += '<p class="car-note" role="status">' + esc(T('blower.testing', { time: at(b.trial.until) })) + '</p>';
    }
    if (b.balancing && b.balancing.until) {
      out += '<p class="car-note" role="status" id="rooms-blower-balancing">' + esc(T('blower.balancing', { time: at(b.balancing.until) })) + '</p>';
    } else if (b.would_help === true) {
      out += '<p class="car-note" role="status" id="rooms-blower-would-help">' + esc(T('blower.would_help')) + '</p>';
    }
    out += '<p class="car-note">' + esc(T('blower.intro')) + '</p>';
    // one sentence, by the Blower Tests While Home switch
    out += '<p class="car-note" id="rooms-blower-learns">' + esc(T(b.home_tests === true ? 'blower.learns_home' : 'blower.learns_away')) + '</p>';
    // Issue #1587 step 5: Climate Advisor's balancing runs (on by default; off: it only learns)
    if (b.runs === false) out += '<p class="car-note" id="rooms-blower-runs">' + esc(T('blower.runs_off')) + '</p>';
    else if (b.runs === true) out += '<p class="car-note" id="rooms-blower-runs">' + esc(T('blower.runs_on')) + '</p>';
    out += '<p class="car-note" id="rooms-blower-change">' + esc(T('blower.change')) + '</p>';
    if (!seen.length) return out + '<p class="car-note">' + esc(T('blower.none')) + '</p></div></details>';
    var helps = seen.filter(function (k) { return verdicts[k].verdict === 'helps'; }).length;
    return out + '<p class="car-note" id="rooms-blower-learned">' + esc(T('blower.learned', { helps: helps, n: seen.length })) + '</p><ul class="car-list">' + seen.map(function (k) {
      return '<li data-situation="' + esc(k) + '">' + esc(T('blower.item', { situation: blowerSituation(k), verdict: blowerVerdict(verdicts[k], b, ctx) })) + '</li>';
    }).join('') + '</ul></div></details>';
  }

  // Under the closed blower section, so it is seen without opening it: while this season's learning is unfinished and
  // blower tests run only while away, how to learn faster (gone once learned, or once tests at home are on).
  function blowerHint(p) {
    var b = p.blower_balance;
    if (!b || !b.learning || !b.home_tests_hint) return '';
    return '<p class="car-note" id="rooms-blower-hint">' + esc(T('blower.home_tests_hint', { count: b.home_tests_hint })) + '</p>';
  }

  // ------------------------------------------------------------------------------------------------ room steering (#1903)
  var STEER_REASON_KEYS = {
    automation_off: 'steer.reason.automation_off', observe_only: 'steer.reason.observe_only',
    thermostat_mode: 'steer.reason.thermostat_mode', occupant_change: 'steer.reason.occupant_change',
    override: 'steer.reason.override', away: 'steer.reason.away', door_window_pause: 'steer.reason.door_window_pause',
    fan: 'steer.reason.fan', window_open: 'steer.reason.window_open', debounce: 'steer.reason.debounce',
    fireplace: 'steer.reason.fireplace', stand_down: 'steer.reason.stand_down', no_reading: 'steer.reason.no_reading',
    ending: 'steer.reason.ending', bedroom_sensor: 'steer.reason.bedroom_sensor', no_room_now: 'steer.reason.no_room_now',
    no_room_counts: 'steer.reason.no_room_counts', starting: 'steer.reason.starting',
    fireplace_room: 'steer.reason.fireplace_room'
  };
  var DRIVES_KEYS = { heat: 'steer.drives.heat', cool: 'steer.drives.cool', both: 'steer.drives.both' };
  var PRIORITY_KEYS = { high: 'steer.priority.high', normal: 'steer.priority.normal', low: 'steer.priority.low' };
  var STATUS_KEYS = { counts: 'steer.status.counts', not_counted: 'steer.status.not_counted', not_now: 'steer.status.not_now', other_group: 'steer.status.other_group', fireplace: 'steer.status.fireplace' };
  var GROUP_OF_DRIVES = { heat: ['heating'], cool: ['cooling'], both: ['heating', 'cooling'] };
  function roomStatus(room, s) {
    var mine = GROUP_OF_DRIVES[room.drives] || [];
    var groups = s.group ? [s.group] : mine;
    if (s.group && mine.indexOf(s.group) < 0) return 'other_group';
    var g = s.groups || {};
    if (groups.some(function (k) { return g[k] && (g[k].used_ids || []).indexOf(room.id) >= 0; })) return 'counts';
    // Issue #1920: the fireplace room, left out while the fire burns and its heat fades
    if (groups.some(function (k) { return g[k] && (g[k].excluded_ids || []).indexOf(room.id) >= 0; })) return 'fireplace';
    if (groups.some(function (k) { return g[k] && (g[k].active_ids || []).indexOf(room.id) >= 0; })) return 'not_counted';
    return 'not_now';
  }
  function reasonText(s) { return T(STEER_REASON_KEYS[s.reason] || 'steer.reason.stand_down'); }
  // The thermostat setting over the last 24 hours, held flat from each point to the next, shaded where the rooms were
  // pushing it. A point with no recorded push (before 1.0.46) is left unshaded and the note says so.
  function steerChart(s, ctx) {
    var h = s.history || {}, points = (h.points || []).filter(function (pt) { return pt.setpoint != null; }), hours = h.hours || 24;
    if (!points.length) return '<p class="car-note" id="rooms-steer-history">' + esc(T('steer.history_none', { hours: hours })) + '</p>';
    var Wd = 600, H = 84, L = 34, B = 16, t0 = Date.parse(h.start), t1 = Date.parse(h.end), dt = (t1 - t0) || 1;
    var vals = points.map(function (pt) { return pt.setpoint; });
    var lo = Math.min.apply(null, vals), hi = Math.max.apply(null, vals);
    var pad = Math.max(1, (hi - lo) * 0.15), ylo = lo - pad, yhi = hi + pad;
    function X(ts) { return L + clamp((Date.parse(ts) - t0) / dt, 0, 1) * (Wd - L); }
    function Y(v) { return 4 + (yhi - v) / (yhi - ylo) * (H - B - 8); }
    var shade = '', d = '', gap = false;
    points.forEach(function (pt, i) {
      var x0 = X(pt.ts), x1 = i + 1 < points.length ? X(points[i + 1].ts) : Wd, y = Y(pt.setpoint).toFixed(1);
      if (pt.push == null) gap = true;
      else if (Math.round(pt.push * 10) !== 0) shade += '<rect x="' + x0.toFixed(1) + '" y="0" width="' + Math.max(1, x1 - x0).toFixed(1) + '" height="' + (H - B) + '" class="car-shade"/>';
      d += (i ? ' V' + y : 'M' + x0.toFixed(1) + ' ' + y) + ' H' + x1.toFixed(1);
    });
    var grid = [hi, lo].filter(function (v, i, a) { return a.indexOf(v) === i; }).map(function (v) {
      var y = Y(v).toFixed(1);
      return '<line x1="' + L + '" x2="' + Wd + '" y1="' + y + '" y2="' + y + '" class="car-grid"/><text x="0" y="' + (+y + 3) + '">' + esc(temp(v, ctx)) + '</text>';
    }).join('');
    var ax = '<text x="' + L + '" y="' + (H - 3) + '">' + esc(at(h.start)) + '</text>'
      + '<text x="' + Wd + '" y="' + (H - 3) + '" text-anchor="end">' + esc(at(h.end)) + '</text>';
    var aria = T('steer.chart_setpoint_label', { hours: hours, low: temp(lo, ctx), high: temp(hi, ctx) });
    return '<figure class="car-chart" id="rooms-steer-history"><figcaption class="car-note">' + esc(T('steer.chart_setpoint_title', { hours: hours }))
      + ' · ' + esc(T('steer.range', { low: temp(lo, ctx), high: temp(hi, ctx) })) + '</figcaption>'
      + '<svg viewBox="0 0 ' + Wd + ' ' + H + '" preserveAspectRatio="none" role="img" aria-label="' + esc(aria) + '">' + shade + grid
      + '<path class="car-line" vector-effect="non-scaling-stroke" d="' + d + '"/>' + ax + '</svg>'
      + '<p class="car-note" id="rooms-steer-legend"><span class="car-sw"></span> ' + esc(T('steer.legend')) + '</p>'
      + (gap ? '<p class="car-note" id="rooms-steer-history-gap">' + esc(T('steer.history_gap')) + '</p>' : '') + '</figure>';
  }
  function groupReadings(s, ctx) {
    var g = s.groups || {};
    return ['heating', 'cooling'].filter(function (k) { return g[k] && ((g[k].active_ids || []).length || g[k].target != null); }).map(function (k) {
      var x = g[k];
      return '<p class="car-note" data-group="' + k + '">' + esc(x.average != null ? T('steer.reading', { group: k, reading: temp(x.average, ctx), target: temp(x.target, ctx) })
        : T('steer.reading_none', { group: k, target: temp(x.target, ctx) })) + '</p>';
    }).join('');
  }
  function steering(p, ctx) {
    var s = p.steering;
    if (!s) return '';
    var byId = {};
    (p.rooms || []).forEach(function (r) { byId[r.id] = r; });
    var on = !!s.active;
    var cols = [T('steer.col.room'), T('steer.col.steers'), T('steer.col.priority'), T('steer.col.in_use'), T('steer.col.offset')];
    if (on) cols.push(T('steer.col.counts'));
    var head = cols.map(function (label) { return '<th scope="col">' + esc(label) + '</th>'; }).join('');
    var rows = (s.rooms || []).map(function (r) {
      var room = byId[r.id] || {}, set = room.settings || {};
      var inUse = room.in_use === true ? T('steer.in_use.yes') : room.in_use === false ? T('steer.in_use.no') : '—';
      var status = roomStatus(r, s);
      return '<tr data-room="' + esc(r.id) + '"' + (on ? ' data-status="' + status + '"' : '') + '><th scope="row">' + esc(room.name || r.id) + '</th>'
        + '<td>' + esc(DRIVES_KEYS[r.drives] ? T(DRIVES_KEYS[r.drives]) : '—') + '</td>'
        + '<td>' + esc(T(PRIORITY_KEYS[set.priority] || 'steer.priority.normal')) + '</td>'
        + '<td>' + esc(inUse) + '</td><td>' + bdi(signed(set.target_offset == null ? 0 : set.target_offset, ctx)) + '</td>'
        + (on ? '<td' + (status === 'counts' ? ' class="car-g"' : '') + '>' + esc(T(STATUS_KEYS[status])) + '</td>' : '') + '</tr>';
    }).join('');
    return '<details class="car-d" id="rooms-steering"><summary>' + esc(T('steer.title')) + ' <span class="car-sum">· ' + esc(T('steer.count', { n: (s.rooms || []).length })) + '</span></summary><div class="car-body">'
      + '<div class="car-scroll"><table class="car-tbl car-steer"><caption class="car-sr">' + esc(T('steer.caption')) + '</caption>'
      + '<thead><tr>' + head + '</tr></thead><tbody>' + rows + '</tbody></table></div>'
      + (on ? '' : '<p class="car-note" id="rooms-steer-off">' + esc(T('steer.off_note', { reason: reasonText(s) })) + '</p>' + groupReadings(s, ctx))
      + '<p class="car-note">' + esc(T('steer.offset_def')) + '</p>'
      + steerChart(s, ctx) + '</div></details>';
  }

  // ------------------------------------------------------------------------------------------------ damper signals
  // What each room's comfort demand sensor and the zone's steering / blower entities say now (the entities a damper
  // automation reads). Climate Advisor never moves a damper.
  var WOULD_KEYS = { open: 'sig.would.open', valve_up: 'sig.would.valve_up', hold: 'sig.would.hold' };
  function signals(rooms, p, ctx, info) {
    var s = p.steering, b = p.blower_balance, tiles = [];
    function tile(id, label, value, cls, sub) {
      return '<div class="car-tile" data-signal="' + id + '"><span class="car-mute">' + esc(label) + '</span><b class="' + (cls || '') + '">' + value + '</b>'
        + (sub ? '<span class="car-mute">' + esc(sub) + '</span>' : '') + '</div>';
    }
    function onOff(v) { return v === true ? esc(T('sig.on')) : v === false ? esc(T('sig.off')) : '—'; }
    if (s) {
      ['heating', 'cooling'].forEach(function (k) {
        var g = (s.groups || {})[k];
        if (!g || !((g.active_ids || []).length || g.target != null)) return;
        var known = typeof g.demand === 'boolean';
        tiles.push(tile(k, T(k === 'heating' ? 'sig.heat_demand' : 'sig.cool_demand'), known ? onOff(g.demand) : bdi(temp(g.average, ctx)), known && g.demand ? (k === 'heating' ? 'car-w' : 'car-c') : '',
          T('sig.group_sub', { has_reading: g.average != null ? 'yes' : 'no', reading: temp(g.average, ctx), target: temp(g.target, ctx) })));
      });
      var sub = s.active ? I().fmt.list(((s.groups || {})[s.group || 'heating'] || {}).used_ids ? ((s.groups || {})[s.group || 'heating'].used_ids).map(function (id) { return nameOf(p, id); }) : [])
        : info && info.who === 'bedroom' ? T('steer.reason.bedroom_sensor') : reasonText(s);
      tiles.push(tile('steering', T('sig.steering_active'), onOff(!!s.active), '', sub));
    }
    if (b && b.learning) tiles.push(tile('blower', T('sig.blower'), onOff(b.would_help === true), '', ''));
    var registers = hasRegisters(p); // without any, no damper column and no damper words (Issue #2009)
    var asking = rooms.filter(function (r) { return r.state === 'heat_needed' || r.state === 'cool_needed'; }).length;
    var rows = rooms.map(function (r) {
      var st = r.state, known = !!DEMAND_KEYS[st], where = whereNow(r), t = r.target;
      var off = where === 'below' ? T('val.gap', { dir: 'below', gap: delta(t.low - r.temperature, ctx) })
        : where === 'above' ? T('val.gap', { dir: 'above', gap: delta(r.temperature - t.high, ctx) })
        : where === 'in' ? T('val.in_target') : '—';
      var would = st === 'heat_needed' ? (valveZone(p) ? 'valve_up' : oneHeater(p) ? 'hold' : 'open') : st === 'cool_needed' ? 'open' : 'hold';
      return '<tr data-room="' + esc(r.id) + '"><th scope="row">' + esc(r.name) + '</th>'
        + '<td><span class="' + (st === 'heat_needed' ? 'car-w' : st === 'cool_needed' ? 'car-c' : st === 'satisfied' ? 'car-g' : 'car-mute') + '">' + esc(T(known ? DEMAND_KEYS[st] : 'demand.unavailable')) + '</span></td>'
        + '<td>' + bdi(off) + '</td>'
        + (!registers ? '' : '<td>' + (known ? '<span class="car-tag' + (would === 'hold' ? '' : ' car-tag-on') + '">' + esc(T(WOULD_KEYS[would])) + '</span>' : '—') + '</td>') + '</tr>';
    }).join('');
    var cols = [T('sig.col.room'), T('sig.col.demand'), T('sig.col.off_by')].concat(registers ? [T('sig.col.would')] : []).map(function (c) { return '<th scope="col">' + esc(c) + '</th>'; }).join('');
    return '<details class="car-d" id="rooms-signals"><summary>' + esc(T(registers ? 'sig.title' : 'sig.title_rooms')) + ' <span class="car-sum">· ' + esc(T('sig.sum', { asking: asking })) + '</span></summary><div class="car-body">'
      + '<p class="car-note">' + esc(T(registers ? 'sig.intro' : 'sig.intro_rooms')) + '</p>'
      + (tiles.length ? '<div class="car-tiles">' + tiles.join('') + '</div>' : '')
      + '<div class="car-scroll"><table class="car-tbl car-sig"><caption class="car-sr">' + esc(T(registers ? 'sig.caption' : 'sig.caption_rooms')) + '</caption><thead><tr>' + cols + '</tr></thead><tbody>' + rows + '</tbody></table></div>'
      + '</div></details>';
  }

  // ------------------------------------------------------------------------------------------------ the section
  function ctxOf(p, opts) { return { unit: (opts && opts.unit) || p.unit || 'fahrenheit' }; }
  function html(p, opts) {
    if (!p || !p.rooms || !p.rooms.length) return '';
    var ctx = ctxOf(p, opts), w = windowOf(p), info = steerInfo(p);
    var rooms = p.rooms;
    var steerIds = info ? info.ids : [];
    var season = runSeason(p);
    var runs = (p.heating_runs || []).map(function (r) { return piece(r.season === 'cooling' ? 'car-run car-run-c' : 'car-run', r.from, r.to, w, null, 0.6); }).join('');
    var tl = '<div class="car-tl"><span class="car-lbl">' + esc(T('tl.runs', { season: season })) + '</span><div class="car-runs" aria-hidden="true">' + runs + '</div>'
      + '<span class="car-lbl">' + esc(T('tl.in_target')) + '</span><span class="car-lbl car-end">' + esc(T('tl.now')) + '</span>'
      + rooms.map(function (r) {
        var where = whereNow(r);
        return '<div class="car-nm' + (steerIds.indexOf(r.id) >= 0 ? ' car-sn' : '') + '" data-room="' + esc(r.id) + '"><span>' + esc(r.name) + '</span>'
          + (r.in_use === false ? '<span class="car-nu">' + esc(T('not_in_use')) + '</span>' : '') + '</div>'
          + '<div class="car-bar">' + stripHtml(r, w) + steerLine(r, w, ctx) + '</div>'
          + '<div class="car-mini">' + meter(r, ctx) + '</div>'
          + '<span class="car-t' + (where === 'below' ? ' car-c' : where === 'above' ? ' car-w' : '') + '">' + bdi(temp(r.temperature, ctx)) + '</span>';
      }).join('')
      + '<span></span>' + axis(w) + '<span></span><span></span></div>';
    var anyUnknown = rooms.some(function (r) { return !(r.strip || []).length || r.strip.some(function (s) { return !KEY_ITEMS[s.where] || s.where === 'unknown'; }); });
    var key = ['below', 'in', 'above'].concat(anyUnknown ? ['unknown'] : []).map(function (k) {
      return '<span><i class="car-k car-s-' + k + '"></i>' + esc(T(KEY_ITEMS[k])) + '</span>';
    });
    key.push('<span><i class="car-k car-k-run' + (season === 'cooling' ? ' car-run-c' : '') + '"></i>' + esc(T('tl.runs', { season: season })) + '</span>');
    if (p.steering || rooms.some(function (r) { return r.steered; })) {
      key.push('<span><i class="car-k car-k-line car-pw"></i>' + esc(T('key.steer_warm')) + '</span>');
      key.push('<span><i class="car-k car-k-line car-pc"></i>' + esc(T('key.steer_cool')) + '</span>');
      key.push('<span>' + esc(T('key.steer_dark')) + '</span>');
    }
    if (rooms.some(function (r) { return r.avg_24h != null; })) key.push('<span><i class="car-k car-k-avg"></i>' + esc(T('key.avg')) + '</span>');
    if (rooms.some(function (r) { return r.in_use === false; })) key.push('<span>' + esc(T('key.not_in_use')) + '</span>');
    var order = rooms.map(function (r, i) { return { r: r, i: i }; })
      .sort(function (a, b) { return rank(a.r) - rank(b.r) || a.i - b.i; }).map(function (x) { return x.r; });
    return '<div class="car" data-unit="' + esc(ctx.unit) + '">' + tl + '<div class="car-key">' + key.join('') + '</div>'
      + table(rooms, p, ctx)
      + '<ul class="car-adj" aria-label="' + esc(T('adv.label')) + '">' + order.map(function (r) { return suggestion(r, p, ctx, info); }).join('') + '</ul>'
      + '<p class="car-note" id="rooms-advice-note">' + esc((oneHeater(p) ? [T('advice_note_one_heater')] : []).concat(hasRegisters(p) ? [T(valveZone(p) ? 'advice_note_valve' : 'advice_note')] : []).join(' ')) + '</p>'
      + blower(p, ctx) + blowerHint(p) + signals(rooms, p, ctx, info) + steering(p, ctx)
      + '<details class="car-d" id="rooms-how"><summary>' + esc(T('how_summary')) + '</summary><div class="car-body"><p class="car-note" id="rooms-how-text">'
      + esc(T('how_between', { needed: dur(p.min_hours), limit: delta(p.limit, ctx) })) + '</p></div></details></div>';
  }

  // ------------------------------------------------------------------------------------------------ styles
  // Scoped to .car. Colours come from the dashboard's tokens, else Home Assistant's theme variables, else a default.
  var CSS = '.car{--car-ink:var(--ink,var(--primary-text-color,#0b0b0b));--car-ink2:var(--ink2,var(--secondary-text-color,#52514e));' +
    '--car-mute:var(--muted,var(--secondary-text-color,#6b6a66));--car-rule:var(--rule,var(--divider-color,#e4e3df));' +
    '--car-chip:var(--chip,var(--secondary-background-color,#f1f0ec));--car-panel:var(--panel,var(--card-background-color,#fff));' +
    '--car-ok:var(--ok,var(--success-color,#17703f));--car-okbg:var(--okbg,rgba(46,139,87,.22));--car-cold:var(--cold,#0e8f9e);' +
    '--car-warm:var(--warm,var(--c2,#c25e0a));--car-heat:var(--heat,var(--error-color,#c93a39));--car-steer:var(--s1,#1a64ba);--car-on-steer:var(--on-s1,var(--panel,#fff));' +
    'color:var(--car-ink);font-size:14px;line-height:1.45;display:flex;flex-direction:column;gap:10px;min-width:0}' +
    '.car *{box-sizing:border-box;min-width:0}' +
    '.car-sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}' +
    '.car-mute{color:var(--car-mute)}.car-c{color:var(--car-cold);font-weight:600}.car-w{color:var(--car-warm);font-weight:600}.car-g{color:var(--car-ok);font-weight:600}' +
    '.car-tl{display:grid;grid-template-columns:minmax(4.5em,9em) minmax(0,1fr) minmax(44px,90px) auto;gap:5px 10px;align-items:center}' +
    '.car-lbl{font-size:11px;color:var(--car-mute);line-height:1.2}.car-end{text-align:end}' +
    '.car-nm{font-weight:600;overflow-wrap:anywhere;padding-inline-start:8px;border-inline-start:4px solid transparent;line-height:1.25}' +
    '.car-nm.car-sn{border-inline-start-color:var(--car-steer)}' +
    '.car-nu{display:block;font-weight:400;font-size:11px;color:var(--car-mute)}' +
    '.car-bar,.car-runs,.car-axis,.car-meter{direction:ltr}' +
    '.car-strip{position:relative;height:8px;border-radius:3px;overflow:hidden;background:var(--car-chip)}' +
    '.car-strip i,.car-runs i,.car-stl i{position:absolute;top:0;bottom:0}' +
    '.car-strip.car-off{opacity:.35;filter:grayscale(1)}' +
    '.car-s-below{background:var(--car-cold)}.car-s-in{background:var(--car-okbg)}.car-s-above{background:var(--car-warm)}.car-s-unknown{background:var(--car-chip)}' +
    '.car-stl{position:relative;height:4px;margin-top:2px}.car-stl i{border-radius:2px}' +
    '.car-pw{background:var(--car-heat)}.car-pc{background:var(--car-steer)}' +
    '.car-runs{position:relative;height:6px}.car-run{background:var(--car-heat);border-radius:2px}.car-run-c{background:var(--car-steer)}' +
    '.car-meter{position:relative;height:6px;border-radius:3px;background:var(--car-chip)}' +
    '.car-zone{position:absolute;top:0;bottom:0;background:var(--car-okbg);border-inline:2px solid var(--car-ok)}' +
    '.car-avg{position:absolute;top:-2px;bottom:-2px;width:2px;background:var(--car-mute);transform:translateX(-50%)}' +
    '.car-dot{position:absolute;top:-2.5px;width:11px;height:11px;border-radius:50%;border:2px solid var(--car-panel);transform:translateX(-50%);background:var(--car-ok)}' +
    '.car-d-below{background:var(--car-cold)}.car-d-above{background:var(--car-warm)}' +
    '.car-t{font-weight:600;text-align:end;white-space:nowrap;font-variant-numeric:tabular-nums}' +
    '.car-axis{display:flex;justify-content:space-between;gap:4px;font-size:10.5px;color:var(--car-mute);white-space:nowrap}' +
    '.car-key{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12px;color:var(--car-mute)}' +
    '.car-k{display:inline-block;width:12px;height:12px;border-radius:3px;vertical-align:-2px;margin-inline-end:5px}' +
    '.car-k-run{height:5px;vertical-align:2px;background:var(--car-heat)}.car-k-line{height:4px;vertical-align:2px}.car-k-avg{width:3px;background:var(--car-mute)}' +
    '.car-scroll{overflow-x:auto}' +
    '.car-tbl{border-collapse:collapse;width:100%;font-size:13px}' +
    '.car-tbl th,.car-tbl td{text-align:start;vertical-align:top;padding:6px 8px;border-bottom:1px solid var(--car-rule);overflow-wrap:break-word}' +
    '.car-tbl thead th{font-size:12px;color:var(--car-ink2);font-weight:600}' +
    '.car-tbl tbody th{font-weight:600;min-width:9em}' +
    '.car-tbl:not(.car-steer):not(.car-sig) td{white-space:nowrap}' +
    '.car-tbl:not(.car-steer):not(.car-sig) tbody th{position:sticky;inset-inline-start:0;z-index:1;background:var(--car-panel)}' +
    '.car-rs{display:block;font-weight:400;font-size:11.5px;color:var(--car-mute)}' +
    '.car-lrn{color:var(--car-mute)}.car-sb{color:var(--car-steer);font-weight:600}' +
    '.car-adj{margin:0;padding:0;list-style:none}' +
    '.car-ai{display:flex;flex-wrap:wrap;align-items:center;gap:2px 10px;padding:6px 0;border-top:1px solid var(--car-rule)}' +
    '.car-at{flex:1 1 auto}.car-act{font-weight:600}' +
    '.car-ai>.wi-tipw{margin-inline-start:auto}' +
    '.car-ar,.car-ar2{flex:0 0 100%}.car-ar{font-size:12.5px;color:var(--car-mute)}' +
    '.car-pill{display:inline-block;font-size:12px;font-weight:600;padding:1px 9px;border-radius:99px;background:var(--car-steer);color:var(--car-on-steer);white-space:nowrap}' +
    '.car-note{margin:0;font-size:13px;color:var(--car-ink2)}' +
    '.car-d{border-top:1px solid var(--car-rule);padding-top:6px}' +
    '.car-d>summary{cursor:pointer;min-height:36px;display:flex;flex-wrap:wrap;align-items:center;gap:2px 6px;font-weight:600;font-size:14px}' +
    '.car-sum{font-weight:400;font-size:12.5px;color:var(--car-mute)}' +
    '.car-body{display:flex;flex-direction:column;gap:8px;padding:4px 0 8px}' +
    '.car-list{margin:0;padding-inline-start:20px;font-size:13px}' +
    '.car-tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:8px}' +
    '.car-tile{background:var(--car-chip);border-radius:10px;padding:8px 10px;font-size:12px}' +
    '.car-tile b{display:block;font-size:17px}.car-tile>span{display:block}' +
    '.car-tag{display:inline-block;font-size:12px;font-weight:600;padding:1px 9px;border-radius:99px;background:var(--car-chip);color:var(--car-mute);white-space:nowrap}' +
    '.car-tag-on{color:var(--car-warm)}' +
    '.car-chart{margin:0;max-width:640px}.car-chart svg{display:block;width:100%;height:84px;direction:ltr}' +
    '.car-chart text{font-size:10px;fill:var(--car-mute)}.car-grid{stroke:var(--car-rule)}' +
    '.car-line{fill:none;stroke:var(--car-ink);stroke-width:1.6}.car-shade{fill:var(--car-steer);opacity:.2}' +
    '.car-sw{display:inline-block;width:10px;height:10px;border-radius:2px;vertical-align:-1px;background:var(--car-steer);opacity:.45}' +
    '@media (max-width:520px){.car-tl{grid-template-columns:minmax(4.5em,7em) minmax(0,1fr) minmax(36px,60px) auto;gap:5px 8px}.car-q{visibility:hidden}.car-tbl tbody th{min-width:7em}}';

  // The styles go once into the root that holds the container: the page's head, or a card's shadow root.
  function injectStyles(target) {
    if (!target || typeof target.querySelector !== 'function') return;
    var host = target.head || target; // a Document puts them in <head>
    if (target.querySelector('style[data-ca-rooms]')) return;
    var st = (target.ownerDocument || target).createElement ? (target.ownerDocument || target).createElement('style') : document.createElement('style');
    st.setAttribute('data-ca-rooms', '');
    st.textContent = (W() && W().css ? W().css : '') + CSS;
    host.appendChild(st);
    if (W() && W().follow) W().follow(target);
  }

  function render(container, payload, opts) {
    opts = opts || {};
    injectStyles(opts.styleRoot || opts.root || (container.getRootNode ? container.getRootNode() : document));
    var last = null;
    function update(p, more) {
      if (more) opts = Object.assign({}, opts, more);
      last = p;
      var open = [];
      if (container.querySelectorAll) {
        container.querySelectorAll('details[open][id]').forEach(function (d) { open.push(d.id); });
      }
      if (W() && W().hide) W().hide();
      container.innerHTML = html(p, opts);
      open.forEach(function (id) {
        var d = container.querySelector('#' + id);
        if (d) d.open = true;
      });
    }
    update(payload);
    return { update: update, payload: function () { return last; } };
  }

  root.CARoomsView = { render: render, html: html, injectStyles: injectStyles, css: CSS, steerInfo: steerInfo };
})();
