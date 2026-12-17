/* Issue #1353 (R3a PR 5): the Rooms panel on the Analysis tab - how each room of the zone compares with the main sensor
   and which register (or radiator / floor-loop valve) to adjust. Reads GET rooms and the status payload (display only:
   Climate Advisor never moves a register or damper). It leads with one "Steering:" sentence (who sets the thermostat
   now), then the rooms that need a change first; the steering setup, the blower's learning and how it is worked out
   sit behind disclosures. The section stays hidden for a zone with no rooms. Every sentence is a catalog message
   (dashboard.rooms.*). */
(function () {
  'use strict';
  var $ = ND.$, esc = ND.esc, I = window.CAI18N;
  function T(key, params) { return I.t('dashboard.rooms.' + key, params); }
  var seq = 0, shown = false, last = null;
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
  // The gap between the room and the main sensor while heating or cooling ("runs 2.3°F cooler"), with the hours seen.
  // "Offset" is kept for the room's own Target offset only.
  function gapText(block, p, season) {
    var r = Math.round((block.offset || 0) * 10) / 10 || 0;
    var dir = Math.abs(r) < 0.5 ? 'same' : r < 0 ? 'cooler' : 'warmer';
    return T('gap', { dir: dir, gap: ND.num(Math.abs(r), 1) + sym(p), season: season, duration: dur(block.hours) });
  }
  // Issue #1353 step 4: why a room is off, when the short and long runs tell (from the payload's ranked suggestions).
  // Literal keys, so the catalog checker sees them used.
  var PATTERN_KEYS = { grows_on_long_runs: 'pattern.grows_on_long_runs', steady: 'pattern.steady' };
  function patternFor(room, season, p) {
    var hit = (p.suggestions || []).filter(function (s) { return s.room === room.name && s.season === season && PATTERN_KEYS[s.pattern]; })[0];
    return hit ? T(PATTERN_KEYS[hit.pattern]) : '';
  }
  function isAct(block) { return !!block && (block.advice === 'open_more' || block.advice === 'close_a_bit'); }
  function adviceCell(room, p) {
    var lines = ['heating', 'cooling'].filter(function (s) { return room[s]; }).map(function (s) {
      var block = room[s], act = isAct(block);
      var text = esc(T('advice_line', { season: T('season.' + s), advice: adviceText(block, p, s) }));
      var why = block.advice === 'learning' ? '' : gapText(block, p, s);
      var pattern = act ? patternFor(room, s, p) : '';
      return '<div' + (act ? ' class="act"' : '') + '>' + (act ? '<strong>' + text + '</strong>' : text)
        + (why ? '<span class="why">' + esc(why) + (pattern ? ' ' + esc(pattern) : '') + '</span>' : '') + '</div>';
    });
    if (!lines.length) return '<span class="st-na">' + esc(T('advice.none')) + '</span>';
    return lines.join('');
  }
  // rooms that need a change come first, then the rooms with data, then the rooms with none (stable within each)
  function rank(room) { return isAct(room.heating) || isAct(room.cooling) ? 0 : room.heating || room.cooling ? 1 : 2; }
  function demandCell(room) {
    var known = ['heat_needed', 'cool_needed', 'satisfied'].indexOf(room.state) >= 0;
    var cls = room.state === 'heat_needed' ? 'st-heat' : room.state === 'cool_needed' ? 'st-cool' : room.state === 'satisfied' ? 'st-ok' : 'st-na';
    var out = '<span class="' + cls + '">' + esc(T('demand.' + (known ? room.state : 'unavailable'))) + '</span>';
    // Issue #1587 (step 2): a room not in use is judged with the wider empty-room margin; the comfort score is the
    // time outside its own target today (shown only when there is some).
    if (room.in_use === false) out += '<span class="why">' + esc(T('not_in_use')) + '</span>';
    if (room.minutes_outside_target > 0) out += '<span class="why">' + esc(T('outside_today', { duration: I.fmt.duration(room.minutes_outside_target * 60) })) + '</span>';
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
  // The blower in one line (what it does right now), its live notes, and what it has learned behind a disclosure.
  function blower(p) {
    var b = p.blower_balance;
    if (!b) return '';
    var title = '<strong>' + esc(T('blower.title')) + ':</strong> ';
    if (!b.learning) return '<div class="rooms-blower" id="rooms-blower"><p class="blower-line">' + title + esc(T('blower.off')) + '</p></div>';
    var verdicts = b.verdicts || {}, out = '<div class="rooms-blower" id="rooms-blower">';
    var seen = Object.keys(verdicts).filter(function (k) { return verdicts[k].runs > 0; });
    var line = b.context && verdicts[b.context]
      ? T('blower.now', { situation: blowerSituation(b.context), verdict: blowerVerdict(verdicts[b.context], b, p) })
      : T('blower.none');
    out += '<p class="blower-line" id="rooms-blower-line">' + title + esc(line) + '</p>';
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
    var helps = seen.filter(function (k) { return verdicts[k].verdict === 'helps'; }).length;
    out += '<details class="sub-d" id="rooms-blower-learned"><summary>' + esc(T('blower.learned', { helps: helps, n: seen.length })) + '</summary>'
      + '<div class="note">' + esc(T('blower.intro')) + '</div>';
    // Issue #1587 step 5: Climate Advisor's balancing runs (on by default; off: it only learns)
    if (b.runs === false) out += '<div class="note" id="rooms-blower-runs">' + esc(T('blower.runs_off')) + '</div>';
    else if (b.runs === true) out += '<div class="note" id="rooms-blower-runs">' + esc(T('blower.runs_on')) + '</div>';
    if (!seen.length) return out + '<div class="empty">' + esc(T('blower.none')) + '</div></details></div>';
    return out + '<ul class="rooms-blower-list small">' + seen.map(function (k) {
      return '<li data-situation="' + esc(k) + '">' + esc(T('blower.item', { situation: blowerSituation(k), verdict: blowerVerdict(verdicts[k], b, p) })) + '</li>';
    }).join('') + '</ul></details></div>';
  }

  // Issue #1903: room steering. Display only. Literal keys, so the catalog checker sees them used.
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
  var STEER_NOTE_KEYS = { frozen: 'steer.note.frozen', waiting: 'steer.note.waiting' };
  var DRIVES_KEYS = { heat: 'steer.drives.heat', cool: 'steer.drives.cool', both: 'steer.drives.both' };
  var PRIORITY_KEYS = { high: 'steer.priority.high', normal: 'steer.priority.normal', low: 'steer.priority.low' };
  var STATUS_KEYS = { counts: 'steer.status.counts', not_counted: 'steer.status.not_counted', not_now: 'steer.status.not_now', other_group: 'steer.status.other_group', fireplace: 'steer.status.fireplace' };
  var GROUP_OF_DRIVES = { heat: ['heating'], cool: ['cooling'], both: ['heating', 'cooling'] };
  // where a room stands in the group in view (the one steering, or the loop's mode); with none, in any group it steers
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
  function capWord(limit) { return limit === 'cap' ? 'cap' : limit === 'band_edge' ? 'edge' : 'none'; }
  function nameOf(p, id) { var r = (p.rooms || []).filter(function (x) { return x.id === id; })[0]; return r ? r.name : id; }
  function wakeTime(p) {
    var m = /^(\d{1,2}):(\d\d)/.exec(p.wake_time || '');
    return m ? I.fmt.time(new Date(2000, 0, 1, +m[1], +m[2])) : '';
  }

  // Who steers the thermostat right now, in one sentence built from the same numbers the Status tab shows (the room
  // steering snapshot, and the bedroom / remote sensor loop in the status payload), so the two never disagree.
  // Returns {who: rooms|bedroom|remote|away|main, text, why} or null (nothing to say: no steering room, no sensor loop).
  function steerNow(p) {
    var s = p.steering, st = ND.status || {}, ro = st.remote_offset || null;
    var pushedRo = !!(ro && ro.expected_setpoint != null && ro.offset_applied != null);
    function roParams() {
      var off = Number(ro.offset_applied) || 0;
      return { pushed: pushedRo ? 'yes' : 'no', setting: temp(pushedRo ? ro.commanded : (ro.comfort_target != null ? ro.comfort_target : st.current_setpoint), p),
        n: ND.num(Math.abs(off), 1) + sym(p), dir: (ro.mode === 'cool' || off < 0) ? 'below' : 'above', target: temp(ro.comfort_target, p),
        cap: ro.state === 'clamped' ? capWord(ro.clamp_limit) : 'none' };
    }
    if (s && s.active) {
      var grp = (s.groups || {})[s.group || 'heating'] || {};
      var names = (grp.used_ids || []).map(function (id) { return nameOf(p, id); });
      var off = Number(s.offset) || 0, pushed = Math.round(off * 10) !== 0;
      var text = T('steer.now.rooms', { names: names.length ? I.fmt.list(names) : '—', pushed: pushed ? 'yes' : 'no', setting: temp(s.setpoint, p),
        n: ND.num(Math.abs(off), 1) + sym(p), dir: off < 0 ? 'below' : 'above', target: temp(s.comfort_target, p), cap: s.loop_state === 'clamped' ? 'cap' : 'none' });
      var why = [];
      if (grp.average != null && grp.target != null) {
        var d = grp.average - grp.target;
        why.push(T('steer.why.rooms', { reading: temp(grp.average, p), target: temp(grp.target, p), dir: Math.abs(d) < 0.05 ? 'at' : d < 0 ? 'below' : 'above' }));
      }
      if (STEER_NOTE_KEYS[s.loop_state]) why.push(T(STEER_NOTE_KEYS[s.loop_state]));
      return { who: 'rooms', text: text, why: why, used: grp.used_ids || [] };
    }
    var sleeping = st.sleep_indoor_sensor_active === true || (ro && ro.context === 'sleep' && ro.state !== 'inactive') || (s && s.reason === 'bedroom_sensor');
    if (sleeping) {
      var cur = st.current_setpoint != null ? st.current_setpoint : s ? s.setpoint : null;
      var bp = ro ? roParams() : { pushed: 'no', setting: temp(cur, p), n: '', dir: 'above', target: temp(cur, p), cap: 'none' };
      var wt = wakeTime(p);
      // no setting known yet (the status payload has not arrived): say who steers, without numbers
      return { who: 'bedroom', text: ro || cur != null ? T('steer.now.bedroom', bp) : T('steer.reason.bedroom_sensor'), why: s ? [T('steer.why.sleep', { has_time: wt ? 'yes' : 'no', time: wt })] : [] };
    }
    if (ro && pushedRo) {
      return { who: 'remote', text: T('steer.now.remote', Object.assign(roParams(), { label: ND.text(ro, 'context_label') || '—' })), why: [] };
    }
    if (!s) return null;
    if (s.reason === 'away') {
      var set = st.current_setpoint != null ? st.current_setpoint : s.setpoint;
      return { who: 'away', off: true, text: T('steer.now.away', { has_setting: set != null ? 'yes' : 'no', setting: temp(set, p) }), why: [T('steer.why.away')] };
    }
    return { who: 'main', off: true, text: T('steer.now.main', { reason: reasonText(s) }), why: [] };
  }
  function steerNowHtml(now) {
    if (!now) return '';
    return '<div class="steer-now' + (now.off ? ' off' : '') + '" id="rooms-steer-now" role="status" data-who="' + now.who + '"><span class="lab">' + esc(T('steer.lab')) + '</span> '
      + esc(now.text) + now.why.map(function (w) { return '<span class="why">' + esc(w) + '</span>'; }).join('') + '</div>';
  }

  // One chart: the thermostat setting over the last 24 hours, held flat from each point to the next (a setting changes
  // in steps), shaded where the rooms were pushing it. A point with no recorded push (before 1.0.46) is left unshaded
  // and the note says so; unknown is never read as "not pushed".
  function steerChart(s, p) {
    var h = s.history || {}, points = (h.points || []).filter(function (pt) { return pt.setpoint != null; }), hours = h.hours || 24;
    if (!points.length) return '<div class="empty" id="rooms-steer-history">' + esc(T('steer.history_none', { hours: hours })) + '</div>';
    var W = 600, H = 84, L = 34, B = 16, t0 = Date.parse(h.start), t1 = Date.parse(h.end), dt = (t1 - t0) || 1;
    var vals = points.map(function (pt) { return pt.setpoint; });
    var lo = Math.min.apply(null, vals), hi = Math.max.apply(null, vals);
    var pad = Math.max(1, (hi - lo) * 0.15), ylo = lo - pad, yhi = hi + pad;
    function X(ts) { return L + Math.max(0, Math.min(1, (Date.parse(ts) - t0) / dt)) * (W - L); }
    function Y(v) { return 4 + (yhi - v) / (yhi - ylo) * (H - B - 8); }
    var shade = '', d = '', gap = false;
    points.forEach(function (pt, i) {
      var x0 = X(pt.ts), x1 = i + 1 < points.length ? X(points[i + 1].ts) : W, y = Y(pt.setpoint).toFixed(1);
      if (pt.push == null) gap = true;
      else if (Math.round(pt.push * 10) !== 0) shade += '<rect x="' + x0.toFixed(1) + '" y="0" width="' + Math.max(1, x1 - x0).toFixed(1) + '" height="' + (H - B) + '" fill="var(--c1)" opacity=".2"/>';
      d += (i ? ' V' + y : 'M' + x0.toFixed(1) + ' ' + y) + ' H' + x1.toFixed(1);
    });
    var grid = [hi, lo].filter(function (v, i, a) { return a.indexOf(v) === i; }).map(function (v) {
      var y = Y(v).toFixed(1);
      return '<line x1="' + L + '" x2="' + W + '" y1="' + y + '" y2="' + y + '" stroke="var(--rule)"/><text x="0" y="' + (+y + 3) + '" font-size="10" fill="var(--muted)">' + esc(temp(v, p)) + '</text>';
    }).join('');
    var axis = '<text x="' + L + '" y="' + (H - 3) + '" font-size="10" fill="var(--muted)">' + esc(I.fmt.time(new Date(t0))) + '</text>'
      + '<text x="' + W + '" y="' + (H - 3) + '" font-size="10" fill="var(--muted)" text-anchor="end">' + esc(I.fmt.time(new Date(t1))) + '</text>';
    var aria = T('steer.chart_setpoint_label', { hours: hours, low: temp(lo, p), high: temp(hi, p) });
    return '<figure class="steer-chart" id="rooms-steer-history"><figcaption class="small">' + esc(T('steer.chart_setpoint_title', { hours: hours }))
      + ' · ' + esc(T('steer.range', { low: temp(lo, p), high: temp(hi, p) })) + '</figcaption>'
      + '<svg viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none" style="direction:ltr" role="img" aria-label="' + esc(aria) + '">' + shade + grid
      + '<path fill="none" stroke="var(--ink)" stroke-width="1.6" vector-effect="non-scaling-stroke" d="' + d + '"/>' + axis + '</svg>'
      + '<div class="small" id="rooms-steer-legend"><span class="sw"></span> ' + esc(T('steer.legend')) + '</div>'
      + (gap ? '<div class="small" id="rooms-steer-history-gap">' + esc(T('steer.history_gap')) + '</div>' : '') + '</figure>';
  }
  // While room steering is off: each group's combined reading and target, as plain lines (while it is on, the steering
  // sentence carries the group in charge).
  function groupReadings(s, p) {
    var g = s.groups || {};
    return ['heating', 'cooling'].filter(function (k) { return g[k] && ((g[k].active_ids || []).length || g[k].target != null); }).map(function (k) {
      var x = g[k];
      return '<p class="small" data-group="' + k + '">' + esc(x.average != null ? T('steer.reading', { group: k, reading: temp(x.average, p), target: temp(x.target, p) })
        : T('steer.reading_none', { group: k, target: temp(x.target, p) })) + '</p>';
    }).join('');
  }
  // Steering setup and the last 24 hours, behind a disclosure. While room steering is off there is no "right now"
  // column: one line says why no room steers, so nothing reads as active.
  function steering(p) {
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
        + '<td>' + esc(inUse) + '</td><td>' + bdi(signed(set.target_offset == null ? 0 : set.target_offset, p)) + '</td>'
        + (on ? '<td' + (status === 'counts' ? ' class="st-ok"' : '') + '>' + esc(T(STATUS_KEYS[status])) + '</td>' : '') + '</tr>';
    }).join('');
    return '<details class="sub-d" id="rooms-steering"><summary>' + esc(T('steer.title')) + ' <span class="cnt">' + esc(T('steer.count', { n: (s.rooms || []).length })) + '</span></summary>'
      + '<div class="scroll-x"><table class="rooms-table rooms-steer-table"><caption class="sr-only">' + esc(T('steer.caption')) + '</caption>'
      + '<thead><tr>' + head + '</tr></thead><tbody>' + rows + '</tbody></table></div>'
      + (on ? '' : '<p class="note" id="rooms-steer-off">' + esc(T('steer.off_note', { reason: reasonText(s) })) + '</p>' + groupReadings(s, p))
      + '<p class="small">' + esc(T('steer.offset_def')) + '</p>'
      + steerChart(s, p) + '</details>';
  }

  // The panel's HTML for one payload (also what the node tests read).
  function html(p) {
    var rooms = (p.rooms || []).map(function (r, i) { return { r: r, i: i }; })
      .sort(function (a, b) { return rank(a.r) - rank(b.r) || a.i - b.i; }).map(function (x) { return x.r; });
    var anyData = rooms.some(function (r) { return r.heating || r.cooling; });
    var now = steerNow(p);
    var head = ['room', 'now', 'demand', 'advice', 'trend'].map(function (c) { return '<th scope="col"' + (c === 'trend' ? ' class="trend-cell"' : '') + '>' + esc(T('col.' + c)) + '</th>'; }).join('');
    var body = rooms.map(function (r) {
      var tag = '', cls = '';
      if (now && now.who === 'bedroom' && p.bedroom_room_id && r.id === p.bedroom_room_id) { tag = '<span class="tag bed">' + esc(T('tag.bedroom')) + '</span>'; cls = 'in-charge'; }
      else if (now && now.who === 'rooms' && now.used.indexOf(r.id) >= 0) { tag = '<span class="tag">' + esc(T('tag.steering')) + '</span>'; cls = 'steering-now'; }
      return '<tr data-room="' + esc(r.id) + '"' + (cls ? ' class="' + cls + ' has-tag"' : '') + '><th scope="row" class="rn">' + esc(r.name) + (tag ? '<br>' + tag : '') + '</th>'
        + '<td class="now">' + bdi(temp(r.temperature, p)) + '</td><td class="today">' + demandCell(r) + '</td>'
        + '<td class="advice-cell">' + adviceCell(r, p) + '</td>'
        + '<td class="trend-cell">' + sparkline(r, p) + '</td></tr>';
    }).join('');
    return steerNowHtml(now)
      + (anyData ? '' : '<div class="note" role="status">' + esc(T('empty_all', { needed: dur(p.min_hours) })) + '</div>')
      + '<div class="scroll-x"><table class="rooms-table rooms-main"><caption class="sr-only">' + esc(T(valveZone(p) ? 'caption_valve' : 'caption')) + '</caption>'
      + '<thead><tr>' + head + '</tr></thead><tbody>' + body + '</tbody></table></div>'
      + blower(p)
      + steering(p);
  }
  function render(p) {
    var section = $('analysis-rooms');
    var has = !!(p && p.rooms && p.rooms.length);
    section.hidden = !has;
    shown = has;
    last = has ? p : null;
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

  ND.rooms = { load: load, html: html, render: render, sparkline: sparkline, blower: blower, steering: steering, steerNow: steerNow };
  ND.on('zone', function () { shown = false; last = null; $('analysis-rooms').hidden = true; load(); });
  ND.on('refresh', load);
  ND.on('state-changed', load);
  ND.on('poll', load);
  // the steering sentence reads the status payload too (the bedroom / remote sensor loop): redraw when it changes
  ND.on('status', function () { if (last && ND.active === 'analysis') render(last); });
})();
