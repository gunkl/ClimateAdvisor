/* Issue #1230 R5/R6fe: the new dashboard's Status tab, assembled from the shared parts.

   What is happening now and what do I need to do?
     - "For you" / "CA next": the status payload's next_action / next_automation_action / next_automation_time
       (the operation timeline is authoritative for them since R3b; nothing here recomputes them);
     - the reading cards (one per thermostat with the zone's other indoor sensors as short lines, Room steering with
       the bedroom sensor's reading, Outdoor · Today, doors / windows with the fan, occupancy with the comfort score),
       from the status payload's readings now (Issue #1870), redrawn on every status poll;
     - the temperature chart: the shared module chart_v2.js;
     - "Next 24 hours": the operation timeline's steps (chart_v2.js renderPlanList), with the nat-vent cycling range;
     - "Tonight in the bedroom" on GET /api/climate_advisor/night_strategy (nd_night_card.js);
     - the briefing, collapsed, with Regenerate and Send.
   Issue #1939: the Room steering card (who steers the thermostat now, from the status payload's `steering`), and
   every summary card with a detail section elsewhere is one link to it (ND.cardLink); the chart, Next 24 hours and
   Tonight in the bedroom stay plain. Each card is a reading plus one or two short lines, and never repeats what
   another card shows.
   Banners, the health line and the Actions menu are in nd_core.js. Everything here is display only. */
(function () {
  'use strict';
  var loaded = false, card = null, pollCount = 0;

  function esc(s) { return ND.esc(s); }
  function sym() { return ND.sym(ND.unit); }

  // ---------- reading cards ----------
  function latestReading(cd, sid) {
    var arr = ((cd || {}).actual_indoor_sensors || {})[sid];
    return arr && arr.length ? arr[arr.length - 1] : null;
  }
  // Issue #1870: a sensor card shows the status payload's reading now ({temp, time: when it was read}); the chart's last
  // point (up to 30 minutes old, an hourly mean on the week / month ranges, or the end of a past window) only when the
  // sensor has no reading now. Which sensors get a card comes from the payload too (indoor_sensors_meta, named like the
  // chart names them), so the cards are the same before the chart data arrives, after it, and on every range.
  function sensorReading(d, cd, sid) {
    var now = (d || {}).indoor_sensors_now;
    if (now && now[sid] != null) return { temp: now[sid], time: d.indoor_sensors_now_at };
    return latestReading(cd, sid);
  }
  function sensorMetas(d, cd) {
    var live = (d || {}).indoor_sensors_meta;
    if (live && live.length) return live;
    // a payload without the sensors (an older Climate Advisor, or a failed read): the chart's sensors that have a reading
    return ((cd || {}).indoor_sensors || []).filter(function (m) { return latestReading(cd, m.id); });
  }
  // The weather service's figure for this hour: the status payload's (live) when it sends the field, else the
  // chart's newest logged one.
  function serviceFigure(d, cd) {
    return d && Object.prototype.hasOwnProperty.call(d, 'weather_service_now') ? d.weather_service_now : serviceNow(cd);
  }
  function serviceNow(cd) {
    if (!cd) return null;
    var log = cd.state_log || [];
    for (var i = log.length - 1; i >= 0; i--) {
      var v = log[i].pred_outdoor != null ? log[i].pred_outdoor : log[i].pred_outdoor_avg;
      if (v != null) return v;
    }
    var f = cd.forecast_outdoor || [];
    return f.length ? f[0].temp : null;
  }
  // ---------- plain words for the reading cards (Issue #1399) ----------
  // Every line on a card says what it is: no bare state tokens ("active", "idle", "inactive") and no signed gap shown
  // with a unit as if it were a reading. Exposed as ND.statusWords for the browser tests. Issue #1341: every sentence is
  // a catalog message (dashboard.status.*); the helpers return plain text and the card sinks isolate the numbers.
  var S = 'dashboard.status.';
  function t(key, params) { return ND.t(S + key, params); }
  function num(v, max) { return CAI18N.fmt.number(Number(v), { maximumFractionDigits: max == null ? 1 : max, useGrouping: false }); }
  function cap(s) { s = String(s == null ? '' : s); return s.charAt(0).toUpperCase() + s.slice(1); }
  // A backend code word (day type, occupancy) as a catalog word; an unlisted one is shown as sent.
  function word(group, code, fallbackCap) {
    if (code === 'unknown') return ND.t('common.unknown');
    var k = S + group + '_' + String(code == null ? '' : code).toLowerCase().replace(/[^a-z0-9]+/g, '_');
    if (code != null && code !== '' && CAI18N.has(k)) return ND.t(k);
    return fallbackCap ? cap(code) : String(code == null ? '' : code);
  }
  // Issue #1939: the outdoor card's one line, "Forecast 41.7°F · corrected 39.9°F" (the corrected figure once the
  // Standard model (v4) is shown). Both values are already in the display unit.
  function forecastLine(svc, corr, u) {
    return t('outdoor_forecast', { forecast: ND.num(svc, 1) + u, has_corrected: corr != null ? 'yes' : 'no',
      corrected: corr != null ? ND.num(corr, 1) + u : '' });
  }
  // Tomorrow against today (the classifier's trend: a gap, never a reading). The sideways arrow mirrors in RTL.
  function trendWords(dir, mag) {
    var m = ND.num(Math.round(Math.abs(mag || 0) * 10) / 10, 1);
    if (dir === 'warming') return '↑ ' + t('trend_warmer', { n: m });
    if (dir === 'cooling') return '↓ ' + t('trend_cooler', { n: m });
    return (ND.rtl() ? '←' : '→') + ' ' + t('trend_same');
  }
  // automation_status as a phrase: "following today's plan", "cooling with outside air (nat-vent)", or the status's
  // own phrase ("paused — door/window open", "grace period (manual) — 20 min ...").
  // Branches on the payload's stable `status_code` (never on the English text). The message itself (`automation_status_msg`)
  // is the status in the viewer's language; the prose field (backend language) is all there is when the backend sent no
  // message (a plain-text status): it is shown as sent.
  function wireText(w) { return w == null ? '' : CAI18N.tw(w); }
  // Issue #1985: while a thermostat is really off with nobody home, the warning triangle on its card says what
  // nothing protects, so the line leaves its own "no protection from ..." out (never the same words twice).
  function awayOffWarnings(d) {
    return /^away_(full_off|restart_off|off_outage)/.test(d.status_code || '') ? (d.away_off_warnings || []) : [];
  }
  function awayOffTriangle(d) {
    var w = awayOffWarnings(d);
    return w.length ? ' ' + ND.warnIcon(w.map(wireText).join('\n')) : '';
  }
  function withoutGap(w) {
    if (!w || typeof w !== 'object' || !w.params) return w;
    var p = {};
    Object.keys(w.params).forEach(function (k) { p[k] = k === 'gap' && /^status\.hold\.full_off_/.test(w.key) ? 'none' : withoutGap(w.params[k]); });
    return Object.assign({}, w, { params: p });
  }
  function automationPhrase(d) {
    d = d || {};
    var code = d.status_code, shown = awayOffWarnings(d).length && d.automation_status_msg
      ? wireText(withoutGap(d.automation_status_msg)) : ND.text(d, 'automation_status');
    var act = /^active(?:_(away|vacation|guest))?$/.exec(code || '');
    if (act) { // "active" plus the fan requests that ride on it (with_fan_requests) is still "following the plan"
      var w = d.automation_status_msg, rest = w && w.key === 'status.auto.with_fan_requests' && w.params ? wireText(w.params.requests) : '';
      return t('phrase_following', { plan: act[1] || 'today', rest: rest });
    }
    if (code === 'disabled') return t('phrase_disabled');
    if (code === 'nat_vent' || code === 'nat_vent_soft_start') return t('phrase_natvent', { status: shown });
    if (!shown || shown === 'unknown') return t('phrase_unknown');
    return shown;
  }
  // A fan status as a sentence: "Whole-house fan is off", "HVAC fan is running (manual override)". Branches on the
  // payload's `<field>_code`; a status with rate-limit / blind-indoor notes (or a code this page does not know) is the
  // backend's own message after the name.
  var FAN_SENTENCE = {
    disabled: 'fan_unmanaged', inactive: 'fan_off', active: 'fan_running', active_unconfirmed: 'fan_unconfirmed',
    running_manual_override: 'fan_running_manual', off_manual_override: 'fan_off_manual', running_untracked: 'fan_running_untracked',
    running_thermostat: 'fan_running_thermostat', running_fireplace: 'fan_running_fireplace', nat_vent_idle: 'fan_resting'
  };
  var FAN_HELD = { // #1876: why a window-cooling session's fan is off although the room is at its switch-on point
    humid_air: 'fan_held_humid_air', outdoor_air: 'fan_held_outdoor_air', fireplace: 'fan_held_fireplace',
    fan_off_hold: 'fan_held_fan_off_hold', outdoor_warmer: 'fan_held_outdoor_warmer', toggle_floor: 'fan_held_toggle_floor',
    other: 'fan_held_other'
  };
    function fanSentence(name, d, field) {
    d = d || {};
    var code = d[field + '_code'], w = d[field + '_msg'], key = FAN_SENTENCE[code];
    var plain = !(w && w.key === 'status.fan_status.compound');
    // #1876: a window-cooling session waiting for its fan (a night start, or between runs) says where the fan starts
    // (A-F4) only when the cycling rule is what keeps the fan off; otherwise name what holds it
    if (code === 'nat_vent_idle' && plain && FAN_HELD[d.nat_vent_fan_held]) return t(FAN_HELD[d.nat_vent_fan_held], { name: name });
    if (code === 'nat_vent_idle' && plain && d.nat_vent_on_threshold != null) {
      return t('fan_ready', { name: name, on: num(Math.round(d.nat_vent_on_threshold), 0) + sym() });
    }
    if (key && plain) return t(key, { name: name, rest: '' });
    return t('fan_line', { name: name, status: ND.text(d, field) || t('fan_unknown') });
  }
  // What the thermostat is doing, in one line: "Heating to 68°F · idle now", "Keeping between 66°F and 74°F", with
  // "Climate Advisor wants 70°F" when the thermostat disagrees with CA (#266, #402, #1194 d). Returns HTML.
  var ACTION_KEYS = { heating: 'act_heating', cooling: 'act_cooling', idle: 'act_idle', fan: 'act_fan', drying: 'act_drying', preheating: 'act_preheating', defrosting: 'act_defrosting' };
  function hvacSentence(d, u, isolate) { // isolate: wrap the numbers in <bdi> (the card sink); the plain form is what tests read
    var fmt = isolate ? ND.iso : esc;
    var mode = d.hvac_mode, sp = d.current_setpoint, want = '', set;
    function T(v) { return num(v, 1) + u; }
    function R(v) { return num(Math.round(v), 0) + u; }
    if (mode === 'heat_cool' && (d.target_temp_low != null || d.target_temp_high != null)) {
      var lo = d.target_temp_low != null ? R(d.target_temp_low) : '—';
      var hi = d.target_temp_high != null ? R(d.target_temp_high) : '—';
      set = t('hvac_between', { lo: lo, hi: hi });
      if (d.ca_target_heat != null && d.ca_target_cool != null && d.target_temp_low != null && d.target_temp_high != null &&
        (Math.abs(d.target_temp_low - d.ca_target_heat) > 1 || Math.abs(d.target_temp_high - d.ca_target_cool) > 1)) {
        want = R(d.ca_target_heat) + '–' + R(d.ca_target_cool);
      }
    } else if (mode === 'off') {
      set = t('hvac_off');
    } else {
      var spText = sp != null ? T(sp) : null;
      set = mode === 'heat' && spText ? t('hvac_heating_to', { temp: spText }) : mode === 'cool' && spText ? t('hvac_cooling_to', { temp: spText })
        : mode === 'fan_only' ? t('hvac_fan_only') : mode === 'dry' ? t('hvac_drying') : spText ? t('hvac_set_to', { temp: spText })
        : mode ? t('hvac_mode', { mode: CAI18N.has('common.mode.' + mode) ? ND.t('common.mode.' + mode) : String(mode) }) : t('hvac_mode_unknown');
      if (sp != null) {
        var ro = d.remote_offset;
        var ca = (ro && ro.expected_setpoint != null && ro.mode === mode) ? ro.expected_setpoint
          : mode === 'cool' ? d.ca_target_cool : mode === 'heat' ? d.ca_target_heat : null;
        if (ca != null && Math.abs(sp - ca) > 1) want = R(ca);
      }
    }
    var act = ACTION_KEYS[d.hvac_action] ? t(ACTION_KEYS[d.hvac_action]) : (d.hvac_action && d.hvac_action !== 'off' ? t('act_other', { action: d.hvac_action }) : '');
    return fmt(set) + (act ? ' · ' + fmt(act) : '') + (want ? ' <span class="sub">' + fmt(t('hvac_wants', { want: want })) + '</span>' : '');
  }
  // Issue #1956: Radiant overshoot control (alpha) lets the stored heat coast, from the status payload's `coast_adjusted`
  // ({reason: overshoot | bedtime, lowered_by (display delta), until}): one short line on the thermostat card, else ''.
  function coastSentence(d, u) {
    var c = (d || {}).coast_adjusted;
    if (!c || !c.reason) return '';
    if (c.reason === 'bedtime') return t('coast_bedtime');
    var delta = c.lowered_by != null ? num(c.lowered_by, 1) + u : '—';
    return c.until ? t('coast_overshoot', { delta: delta, time: ND.fmtTime(c.until) }) : t('coast_overshoot_open', { delta: delta });
  }
  function lockoutMatters(d) {
    var key = String(((d || {}).zone_lockout_status_msg || {}).key || '');
    var side = /\.cool_/.test(key) ? 'cool' : /\.heat_/.test(key) ? 'heat' : '';
    return !((side === 'cool' && d.hvac_mode === 'heat') || (side === 'heat' && d.hvac_mode === 'cool'));
  }
  function fanLines(d) {
    var out = '';
    if (d.whf_status != null) out += '<div class="n">' + ND.iso(fanSentence(t('name_whf'), d, 'whf_status')) + '</div>';
    if (d.hvac_fan_status != null) out += '<div class="n">' + ND.iso(fanSentence(t('name_hvac_fan'), d, 'hvac_fan_status')) + '</div>';
    if (d.whf_status == null && d.hvac_fan_status == null) out += '<div class="n">' + ND.iso(fanSentence(t('name_fan'), d, 'fan_status')) + '</div>';
    if (d.fan_remote_timer_hours != null) {
      out += '<div class="n">' + ND.iso(d.fan_remote_timer_ends
        ? t('fan_timer_ends', { hours: num(d.fan_remote_timer_hours, 1), time: ND.fmtTime(d.fan_remote_timer_ends) })
        : t('fan_timer', { hours: num(d.fan_remote_timer_hours, 1) })) + '</div>';
    }
    if (d.fan_remote_speed != null) out += '<div class="n">' + ND.iso(t('fan_remote_speed', { speed: word('fan_speed', d.fan_remote_speed) })) + '</div>';
    return out;
  }
  // ---------- the Room steering card (Issue #1939) ----------
  // Who steers the thermostat now, from the status payload's `steering` ({state, rooms, push, reading, target, until,
  // reason}; null when the zone has no room that can steer, and then there is no card). Returns plain text (tests read
  // it): `value` the rooms' names, the bedroom, "Main sensor" or "Paused"; `push` {up, text} while rooms or the bedroom
  // push the thermostat (▲ warmer, ▼ cooler); `line` the rooms' reading against their target, "during sleep, until
  // 6:30 AM", or why the rooms do not steer (the Rooms section's own reasons, shortened where they are long).
  var STEER_REASON = {
    automation_off: 'dashboard.rooms.steer.reason.automation_off', observe_only: 'dashboard.rooms.steer.reason.observe_only',
    thermostat_mode: 'dashboard.rooms.steer.reason.thermostat_mode', occupant_change: 'dashboard.rooms.steer.reason.occupant_change',
    override: 'dashboard.rooms.steer.reason.override', away: 'dashboard.rooms.steer.reason.away',
    door_window_pause: 'dashboard.rooms.steer.reason.door_window_pause', fan: 'dashboard.rooms.steer.reason.fan',
    window_open: 'dashboard.rooms.steer.reason.window_open', debounce: 'dashboard.rooms.steer.reason.debounce',
    fireplace: 'dashboard.rooms.steer.reason.fireplace', stand_down: 'dashboard.rooms.steer.reason.stand_down',
    no_reading: 'dashboard.rooms.steer.reason.no_reading', ending: 'dashboard.rooms.steer.reason.ending',
    bedroom_sensor: 'dashboard.rooms.steer.reason.bedroom_sensor', no_room_now: 'dashboard.rooms.steer.reason.no_room_now',
    no_room_counts: 'dashboard.status.steer_reason_no_room_counts', starting: 'dashboard.status.steer_reason_starting',
    fireplace_room: 'dashboard.status.steer_reason_fireplace_room'
  };
  function clockOf(hms) { // "06:30:00" (the zone's wake-up time) as a time of day in the viewer's format
    var m = /^(\d{1,2}):(\d{2})/.exec(hms || '');
    if (!m) return '';
    var dt = new Date(); dt.setHours(+m[1], +m[2], 0, 0);
    return CAI18N.fmt.time(dt);
  }
  function steerWords(st, u) {
    if (!st || !st.state) return null;
    var on = st.state === 'rooms' || st.state === 'bedroom';
    var names = (st.rooms || []).filter(Boolean);
    var value = st.state === 'rooms' ? (names.length ? CAI18N.fmt.list(names, 'unit') : t('steer_rooms'))
      : st.state === 'bedroom' ? (names[0] || t('steer_bedroom'))
      : t(st.state === 'paused' ? 'steer_paused' : 'steer_main');
    var push = null;
    if (on && st.push != null && Math.round(Math.abs(st.push) * 10) !== 0) {
      var up = st.push > 0;
      push = { up: up, text: (up ? '+' : '−') + num(Math.abs(st.push), 1) + u };
    }
    var line = '';
    if (st.state === 'rooms') {
      if (st.reading != null && st.target != null) {
        line = t('steer_rooms_line', { many: names.length > 1 ? 'yes' : 'no', reading: num(st.reading, 1) + u, target: num(st.target, 1) + u });
      }
    } else if (st.state === 'bedroom') {
      var until = clockOf(st.until);
      line = t('steer_bedroom_line', { has_until: until ? 'yes' : 'no', until: until });
    } else if (st.reason) {
      line = cap(ND.t(STEER_REASON[st.reason] || 'dashboard.rooms.steer.reason.stand_down'));
    }
    return { state: st.state, on: on, value: value, push: push, line: line };
  }
  function steerNote(sw) { // the card's line as HTML: the push in red ▲ / blue ▼, then the line
    var push = sw.push ? '<span class="push ' + (sw.push.up ? 'up' : 'down') + '"><span aria-hidden="true">' + (sw.push.up ? '▲' : '▼') +
      '</span> ' + ND.bdi(sw.push.text) + '<span class="sr-only"> ' + esc(t('steer_push_sr', { dir: sw.push.up ? 'up' : 'down' })) + '</span></span>' : '';
    if (!push && !sw.line) return '';
    return '<div class="n" id="status-steering-line">' + push + (push && sw.line ? ' · ' + ND.iso(sw.line) : ND.iso(cap(sw.line))) + '</div>';
  }
  ND.statusWords = { lockoutMatters: lockoutMatters, forecastLine: forecastLine, steerWords: steerWords, trendWords: trendWords, automationPhrase: automationPhrase, awayOffTriangle: awayOffTriangle, fanSentence: fanSentence, hvacSentence: hvacSentence, coastSentence: coastSentence };
  // label is plain text (escaped here); value and notes are trusted HTML built by the callers. `link` ({tab, target,
  // place[, filter]}): the card is one link to that section (Issue #1939, ND.cardLink); without it a plain card.
  function tile(id, label, value, notes, title, link, aside) {
    var inner = '<div class="l" title="' + esc(label) + '">' + esc(label) + '</div><div class="v">' + value + '</div>' + (notes || '');
    if (link) return ND.cardLink(Object.assign({ id: id, title: title, html: inner, aside: aside }, link));
    return '<div class="tile" id="' + id + '"' + (title ? ' title="' + esc(title) + '"' : '') + '>' + inner + '</div>';
  }
  // Where each card leads (Issue #1939): the section that has its detail.
  function go(tab, target, placeKey, filter) { return { tab: tab, target: target, place: ND.t(placeKey), filter: filter }; }
  var GO = {
    ran: function () { return go('analysis', 'an-d-ran', 'dashboard.core.analysis_control'); },
    acc: function () { return go('analysis', 'an-d-acc', 'dashboard.core.analysis_pa'); },
    days: function () { return go('analysis', 'an-d-days', 'dashboard.core.analysis_days'); },
    rooms: function () { return go('analysis', 'analysis-rooms', 'dashboard.rooms.title'); },
    events: function () { return go('debug', 'debug-events', 'dashboard.core.debug_events', 'doors_fan'); },
    plan: function () { return go('status', 'status-plan', 'dashboard.core.plan_title'); },
    night: function () { return go('status', 'status-slot-night', 'dashboard.core.night_title'); }
  };
  // A sensor's role: the backend's `role_msg` (status.sensor_role.*) in the viewer's language; `role_code` is thermostat |
  // finer_sensor | bedroom_sensor | room_sensor | ca_reading.
  function roleText(m) { return ND.text(m, 'role'); }

  function renderCards() {
    var d = ND.status, grid = ND.$('status-grid');
    if (!d || !grid) return;
    var cd = window.CAChartV2 ? CAChartV2.data() : null;
    var u = sym();
    function temp1(v) { return v != null ? ND.bdi(ND.num(v, 1) + u) : '—'; }
    var indoor = temp1(d.indoor_temp);
    var sw = steerWords(d.steering, u);
    // Issue #1939: the Room steering card says who steers and the push; the thermostat card no longer repeats the rooms'
    // or the bedroom sensor's offset sentence (a remote main sensor's sentence stays: that card does not show it).
    var ro = d.remote_offset, roShown = ro && ro.text && !(sw && (ro.context === 'rooms' || ro.context === 'sleep'));
    var hvacNote = '<div class="n" id="status-hvac-line">' + hvacSentence(d, u, true) + '</div>' +
      (roShown ? '<div class="n remote-offset-line">' + esc(ND.text(d.remote_offset, 'text')) + '</div>' : '') +
      // Issue #1694: the humid-overcool sentence beside the remote loop's own (shown once when it is the only one)
      (d.remote_offset && d.remote_offset.overcool && d.remote_offset.overcool.text && d.remote_offset.overcool.text !== d.remote_offset.text
        ? '<div class="n overcool-line">' + esc(ND.text(d.remote_offset.overcool, 'text')) + '</div>' : '');
    var coast = coastSentence(d, u);
    if (coast) hvacNote += '<div class="n" id="status-coast-line">' + ND.iso(coast) + '</div>';
    // What is happening now, and why: the Status sentence rides on the hallway (thermostat) card. The header health
    // line only says whether automation is on; this says what it is doing (nat-vent, a grace period, a pause).
    // Issue #1939: "following today's plan" is not said: CA next shows the plan's next step.
    var following = /^active(?:_(?:away|vacation|guest))?$/.test(d.status_code || '');
    var statusLine = following ? '' : '<div class="n" id="status-automation-line">' + ND.iso(t('automation_line', { phrase: automationPhrase(d) })) + '</div>';
    var warning = awayOffTriangle(d); // on the thermostat's card, beside its link (a tap on it must not follow the link)
    // Issue #1699: an outdoor lockout or the season setting takes a side away ("Cooling off: outdoor 3 °C (below 16 °C)").
    // Shown only when it matters now: not a cooling lock while the thermostat heats, nor a heating lock while it cools
    // (the chart's target band still says which edge is advice). Branches on the message key, never its text.
    if (d.zone_lockout_status && lockoutMatters(d)) statusLine += '<div class="n" id="status-zone-lockout">' + ND.iso(ND.text(d, 'zone_lockout_status')) + '</div>';
    // Issue #1676: the thermostat reads falsely high after a heating stop; say so, and which sensor CA reads meanwhile.
    var recal = d.thermostat_recalibration || null;
    if (recal) {
      statusLine += '<div class="n" id="status-thermostat-recal">' + esc(recal.name
        ? t('thermostat_recal_reading', { name: recal.name }) : t('thermostat_recal_no_alt')) + '</div>';
    }
    // Issue #1545: thermal learning is excluded (the Thermal learning switch is off or in its after-heat tail, or the
    // Enable Learning option is off); the models keep what they know and learn nothing new. One line per cause.
    var tl = d.thermal_learning || null;
    if (tl && tl.excluded) {
      var tlWhen = function (iso) { var dt = new Date(iso); return isNaN(dt) ? '' : CAI18N.fmt.dateTime(dt); };
      var tlReasons = tl.reasons || [];
      if (tlReasons.indexOf('learning_off') >= 0) {
        statusLine += '<div class="n" id="status-thermal-learning-off">' + esc(t('thermal_learning_off')) + '</div>';
      }
      if (tlReasons.indexOf('paused') >= 0) {
        statusLine += '<div class="n" id="status-thermal-learning">' + (tl.tail_until
          ? esc(t('thermal_learning_tail', { time: tlWhen(tl.tail_until) }))
          : esc(t('thermal_learning_paused', { since: tl.paused_since ? tlWhen(tl.paused_since) : '' }))) + '</div>';
      }
    }
    // Issue #1545: a fireplace burns: what Climate Advisor does about it (the hold itself is the status line above).
    var fp = d.fireplace || null;
    if (fp && fp.on) {
      statusLine += '<div class="n" id="status-fireplace">' + esc(t(fp.circulating ? 'fireplace_on_circulating'
        : 'fireplace_on', { whf: fp.whf ? 'yes' : 'no' })) + '</div>';
      if (fp.signal_unavailable) {
        statusLine += '<div class="n" id="status-fireplace-signal">' + esc(t('fireplace_signal_unavailable')) + '</div>';
      }
    } else if (fp && fp.learning_masked) {
      statusLine += '<div class="n" id="status-fireplace-tail">' + esc(t('fireplace_tail')) + '</div>';
    }
    // Issue #1587 step 4: a blower balancing test runs the furnace blower on its own for a few minutes
    var bt = d.blower_test || null;
    if (bt && bt.until) {
      var btUntil = new Date(bt.until);
      statusLine += '<div class="n" id="status-blower-test">' + esc(t('blower_test', { time: isNaN(btUntil) ? '' : CAI18N.fmt.time(btUntil) })) + '</div>';
    }
    // Issue #1587 step 5: Climate Advisor runs the blower on its own to even out the rooms (30 minutes at most)
    var bb = d.blower_balancing || null;
    if (bb && bb.until) {
      var bbUntil = new Date(bb.until);
      statusLine += '<div class="n" id="status-blower-balancing">' + esc(t('blower_balancing', { time: isNaN(bbUntil) ? '' : CAI18N.fmt.time(bbUntil) })) + '</div>';
    }
    // Five cards (owner feedback after #1939: too many cards): one per thermostat, Room steering, Outdoor · Today,
    // Doors & windows · Fan, Occupancy · Comfort. The zone's other indoor sensors are short lines on the thermostat card;
    // the bedroom sensor's reading is a line on the Room steering card (on the thermostat card when there is none).
    var cards = [];
    var metas = sensorMetas(d, cd);
    var bedLine = '';
    // One indoor sensor as one short line: "Indoor sensor 68.2°F", "Bedroom 67.1°F · read during sleep". `reads`:
    // now | sleep | no (which sensor Climate Advisor reads is the Room steering card's to say when there is one).
    function sensorLine(id, m, name, r, reads) {
      var head = t('sensor_head', { name: m.name, role: roleText(m) });
      return '<div class="n sensor-line" id="' + id + '" title="' + esc(r.time ? head + ' · ' + t('logged_at', { time: ND.fmtTime(r.time) }) : head) + '">' +
        ND.iso(t('sensor_line', { name: name, temp: r.temp != null ? ND.num(r.temp, 1) + u : '—', reads: reads })) + '</div>';
    }
    if (!metas.length) {
      cards.push(tile('status-card-hallway', t('card_indoor_hvac'), indoor, hvacNote + statusLine +
        (d.sleep_indoor_sensor_active && !sw ? '<div class="n" id="status-sleep-sensor">' + esc(t('reads_bedroom_sleep')) + '</div>' : ''), '', GO.ran(), warning));
    } else {
      var holder = metas.filter(function (m) { return m.role_code === 'thermostat'; })[0] || metas.filter(function (m) { return m.primary; })[0] || metas[0];
      var hr = sensorReading(d, cd, holder.id) || {};
      var tenth = function (v) { return Math.round(Number(v) * 10); };
      var lines = '', more = [];
      metas.forEach(function (m, i) {
        if (m === holder) return;
        if (m.role_code === 'thermostat') { more.push(m); return; } // a second thermostat keeps its own card
        var r = sensorReading(d, cd, m.id) || {}, isBed = m.role_code === 'bedroom_sensor';
        var reads = sw ? 'no' : (recal && recal.entity ? m.id === recal.entity
          : isBed ? !!d.sleep_indoor_sensor_active : (m.primary && !d.sleep_indoor_sensor_active)) ? 'now' : isBed ? 'sleep' : 'no';
        if (isBed) {
          // on the Room steering card; while the bedroom steers, that card already names it: only the reading
          bedLine = sw && sw.state === 'bedroom'
            ? '<div class="n" id="status-bedroom-line">' + ND.iso(t('steer_reading_now', { temp: r.temp != null ? ND.num(r.temp, 1) + u : '—' })) + '</div>'
            : sensorLine('status-bedroom-line', m, t('steer_bedroom'), r, reads);
          return;
        }
        // the same reading as the thermostat's says nothing new
        if (r.temp != null && hr.temp != null && tenth(r.temp) === tenth(hr.temp)) return;
        var name = m.primary ? t('indoor_sensor') : m.role_code === 'finer_sensor' ? cap(roleText(m)) : m.name;
        lines += sensorLine('status-sensor-line-' + i, m, name, r, reads);
      });
      cards.push(tile('status-card-hallway', t('sensor_head', { name: holder.name, role: roleText(holder) }), temp1(hr.temp),
        hvacNote + lines + (sw ? '' : bedLine) + statusLine, hr.time ? t('logged_at', { time: ND.fmtTime(hr.time) }) : '', GO.ran(), warning));
      if (!sw) bedLine = '';
      more.forEach(function (m, k) {
        var r = sensorReading(d, cd, m.id) || {};
        cards.push(tile('status-card-thermostat-' + (k + 2), t('sensor_head', { name: m.name, role: roleText(m) }), temp1(r.temp), '',
          r.time ? t('logged_at', { time: ND.fmtTime(r.time) }) : '', GO.ran()));
      });
    }
    // Room steering (Issue #1939): only for a zone with rooms that can steer; the bedroom sensor's reading rides here
    if (sw) cards.push(tile('status-card-steering', t('card_steering'), esc(sw.value), steerNote(sw) + bedLine, '', Object.assign(GO.rooms(), { cls: sw.on ? 'steer-on' : '' })));
    // Outdoor · Today: the outdoor sensor, the weather service's figure (and the corrected forecast once v4 is shown),
    // the day type with tomorrow, and how long the system ran. One link: Analysis › Days (today's row and its detail).
    // Prediction accuracy stays on the Analysis tab; the forecast line's tooltip explains the corrected figure.
    var svc = serviceFigure(d, cd), v4 = (cd || {}).v4 || {};
    var corr = v4.ready && v4.corrected_outdoor && v4.corrected_outdoor.future && v4.corrected_outdoor.future.length ? v4.corrected_outdoor.future[0].temp : null;
    var outNote = '';
    if (svc != null) {
      outNote += '<div class="n" id="status-outdoor-forecast"' + (corr != null ? ' title="' + esc(t('corrected_title')) + '"' : '') + '>' + ND.iso(forecastLine(svc, corr, u)) + '</div>';
    }
    var dayCode = String(d.day_type || '').toLowerCase();
    outNote += '<div class="n" id="status-today-line">' + ND.iso(t('today_line', {
      day: /^(cold|cool|mild|warm|hot)$/.test(dayCode) ? dayCode : 'other',
      word: d.day_type ? word('day_type', d.day_type, true) : ND.t('common.unknown'),
      trend: trendWords(d.trend_direction, d.trend_magnitude) })) + '</div>';
    if (d.hvac_runtime_today != null) outNote += '<div class="n" id="status-ran-today">' + ND.iso(t('ran_today', { n: Math.round(d.hvac_runtime_today) })) + '</div>';
    // Issue #1691: while the humid-air guard blocks fan starts, say so (and the dew points) on the outdoor card.
    // Issue #1867: while the zone's "Outdoor air not suitable" entity is on, say so on the same card.
    if (d.outdoor_air_block && d.outdoor_air_block.text) outNote += '<div class="n" id="status-outdoor-air">' + esc(ND.text(d.outdoor_air_block, 'text')) + '</div>';
    if (d.humid_air_guard && d.humid_air_guard.text) outNote += '<div class="n" id="status-humid-air">' + esc(ND.text(d.humid_air_guard, 'text')) + '</div>';
    cards.push(tile('status-card-outdoor', t('card_outdoor_today'), temp1(d.outdoor_temp), outNote, '', GO.days()));
    // Doors, windows and the fan. A contact sensor that is not responding has its own banner (name, last reading, what
    // it is treated as), so the card does not repeat it (Issue #1939).
    var hasContacts = d.contact_sensors && d.contact_sensors.length > 0;
    cards.push(tile('status-card-doors', t('card_doors_fan'),
      hasContacts ? esc(cap(ND.text(d, 'contact_status') || ND.t('common.unknown'))) : esc(t('no_sensors')), fanLines(d), '', GO.events()));
    // Occupancy with the comfort score
    cards.push(tile('status-card-occupancy', t('card_occupancy'), esc(word('occupancy', d.occupancy_mode || 'home', true)),
      '<div class="n">' + ND.iso(t('comfort_score', { score: Math.round((d.compliance_score || 0) * 100) / 100 })) + '</div>' +
      (d.arrival_window && d.arrival_window.text ? '<div class="n" id="status-arrival">' + esc(ND.text(d.arrival_window, 'text')) + '</div>' : ''), '', GO.days()));
    ND.setHtml(grid, cards.join(''));
  }

  // Issue #1939: "For you" leads to where its advice comes from: window and door advice to Analysis › Days (the windows
  // rows), the bedtime window advice to Tonight in the bedroom, anything else (comfortable, a time-of-use hold, waiting
  // for the forecast) to Next 24 hours. "CA next" leads to Next 24 hours. Branches on the advice's code, never its text.
  function forYouGo(code) {
    code = String(code || '');
    if (/before_bed|tonight/.test(code)) return GO.night();
    if (/window|door|close_up|blinds|open|keep_closed|outdoor_not_cooler/.test(code)) return GO.days();
    return GO.plan();
  }
  ND.statusForYouGo = forYouGo;
  function renderNext() {
    var d = ND.status, host = ND.$('status-next');
    if (!d || !host) return;
    var forYou = ND.text(d, 'next_action') || t('none');
    var caNext = ND.text(d, 'next_automation_action') || t('none');
    var caTime = ND.text(d, 'next_automation_time') || '—';
    ND.setHtml(host,
      ND.cardLink(Object.assign({ id: 'status-for-you-card', html: '<div class="l">' + esc(ND.t('dashboard.core.for_you')) +
        '</div><div class="v" id="status-for-you">' + esc(forYou) + '</div>' }, forYouGo(d.next_action_code))) +
      ND.cardLink(Object.assign({ id: 'status-ca-next-card', html: '<div class="l">' + esc(ND.t('dashboard.core.ca_next')) +
        '</div><div class="v" id="status-ca-next">' + esc(caNext) + '</div><div class="n" id="status-ca-next-time">' + esc(caTime) + '</div>' }, GO.plan())));
  }

  // ---------- plan list ----------
  function natVentLine() { // the nat-vent cycling range belongs to the plan list
    var d = ND.status;
    if (!d || !d.nat_vent_active || d.nat_vent_off_threshold == null || d.nat_vent_on_threshold == null) return '';
    var u = sym();
    return ND.iso(t(d.nat_vent_ac_assist ? 'natvent_assist' : 'natvent_savings',
      { off: num(Math.round(d.nat_vent_off_threshold), 0) + u, on: num(Math.round(d.nat_vent_on_threshold), 0) + u }));
  }

  // ---------- night card ----------
  // The 503 body's `reason` is a code ('no_night_in_view', 'v4_off'); anything else is the plain "no plan yet".
  function noNight(e) {
    var r = e && e.body && e.body.reason;
    return t(r === 'no_night_in_view' ? 'night_none_day' : r === 'v4_off' ? 'night_v4_off' : 'night_none');
  }
  function setNight(mode, data, msg) { // mode: live | sample | empty | error
    var host = ND.$('night-card');
    ND.$('night-sample-badge').hidden = mode !== 'sample';
    if (mode === 'empty' || mode === 'error') {
      card = null;
      host.innerHTML = '<div class="' + (mode === 'error' ? 'err' : 'empty') + '" id="night-empty">' + esc(msg) + '</div>';
      return;
    }
    if (card) { card.update(data); return; }
    host.innerHTML = '';
    card = window.NDNightCard.mount(host, data, { unit: ND.unit });
  }
  function loadNight() {
    return ND.api('night_strategy').then(function (p) {
      var data = p && p.options ? window.NDNightCard.fromStrategy(p) : null;
      if (!data || !data.nights.length) setNight('empty', null, t('night_none'));
      else setNight('live', data);
    }).catch(function (e) {
      if (e.status === 503 || e.message === 'HTTP 503') { setNight('empty', null, noNight(e)); return; }
      if (e.status === 404 || e.message === 'HTTP 404') { // an install without the endpoint: the approved mock, labelled as a sample
        return fetch(window.CAPage ? window.CAPage.url('nd_night_sample.json') : 'nd_night_sample.json').then(function (r) { return r.json(); }).then(function (d) { setNight('sample', d); })
          .catch(function () { setNight('error', null, t('night_load_failed')); });
      }
      setNight('error', null, t('night_load_failed_why', { error: e.message }));
    });
  }

  // ---------- briefing ----------
  function loadBriefing() {
    return ND.api('briefing').then(function (b) {
      ND.$('status-briefing-text').textContent = (b && ND.text(b, 'briefing')) || t('briefing_none');
    }).catch(function (e) {
      ND.$('status-briefing-text').textContent = t('briefing_failed', { error: e.message });
    });
  }
  function initBriefing() {
    ND.$('status-briefing-regenerate').addEventListener('click', function (e) {
      // Regenerate: refresh the plan shown here, no push or email
      ND.runAction('send_briefing', { notify: false }, e.currentTarget);
    });
    ND.$('status-briefing-send').addEventListener('click', function (e) {
      ND.runAction('send_briefing', undefined, e.currentTarget);
    });
  }

  // ---------- the week's schedule (Issue #2004) ----------
  // A zone that follows a Home Assistant schedule gets a switch on the "Next 24 hours" card: the list, one day or the
  // week (ca_week_view.js). Any other zone's card stays as it is.
  var week = null, weekHead = null;
  function planHead(calendar, view) {
    var h = ND.$('status-plan-h'), key = calendar ? 'dashboard.week.coming' : 'dashboard.core.plan_title';
    h.setAttribute('data-i18n', key);
    h.textContent = calendar ? ND.t('dashboard.week.coming') : ND.t('dashboard.core.plan_title');
    var sub = ND.$('status-plan').querySelector('.card-head .sub');
    sub.hidden = view !== 'list';
    sub.style.flexBasis = calendar ? '100%' : ''; // on its own line, so the switch keeps its place in every view
  }
  // The list has no days to mark, so its line carries every problem.
  function allProblems(times) {
    return Object.assign({}, times, { problems: times.problems.map(function (p) { return { days: [], msg: p.msg }; }) });
  }
  function renderWeek() {
    var data = ND.extra && ND.extra.schedule_week, host = ND.$('status-week'), from = ND.$('status-sleep-source');
    var times = data ? ND.extra.sleep_times : null; // Issue #2055: where the wake-up time and bedtime come from
    if (data) data = Object.assign({}, data, { sleep_times: times });
    if (data || ND.extraOk) {
      // tooltip ids are numbered afresh, so compare without them: an open tooltip survives the minute's refresh
      var line = times ? window.CAWeekView.source(allProblems(times)) : '', same = line.replace(/wi-tip-\d+/g, '');
      if (from._was !== same) { window.CAWarn.hide(); from.innerHTML = line; from._was = same; }
    }
    if (!data) {
      if (!week || !ND.extraOk) return; // a failed read keeps what is shown
      week = null; weekHead.remove(); host.textContent = '';
      ND.$('status-plan-24h').hidden = false;
      planHead(false, 'list');
      return;
    }
    if (week) { week.update(data); return; }
    weekHead = document.createElement('div');
    ND.$('status-plan-h').after(weekHead);
    planHead(true, 'list');
    week = window.CAWeekView.render(host, data, {
      head: weekHead, list: ND.$('status-plan-24h'), onView: function (v) { planHead(true, v); }
    });
  }
  // a link to "Next 24 hours" shows that, whichever view was open
  document.addEventListener('click', function (e) {
    if (week && e.target.closest && e.target.closest('[data-go="status-plan"]')) week.show('list');
  }, true);

  // ---------- loading ----------
  function reloadPlan() { loadBriefing(); CAChartV2.loadTimeline(); loadNight(); CAChartV2.load(); }
  function loadAll() { loaded = true; reloadPlan(); }

  ND.on('init', function () {
    CAChartV2.init({
      zone: function () { return ND.zone; },
      api: function (path) { return ND.api(path); },
      onData: function () { renderCards(); }
    });
    CAChartV2.mountPlan(ND.$('status-plan-list'), { extra: natVentLine });
    initBriefing();
  });
  ND.on('status', function (s) {
    CAChartV2.setStatus(s);
    renderNext(); renderCards();
    CAChartV2.renderPlanList(ND.$('status-plan-list'), { extra: natVentLine });
  });
  ND.on('extra', renderWeek);
  ND.on('zone', function () { if (loaded) loadAll(); });
  ND.on('refresh', function () { if (loaded) loadAll(); });
  ND.on('state-changed', function () { if (loaded) setTimeout(loadAll, 1200); });
  // re-plan and briefing actions change the plan, the briefing and the chart
  ND.on('action', function (a) { if (loaded && (a === 'force_reclassify' || a === 'send_briefing')) setTimeout(reloadPlan, 1200); });
  ND.on('poll', function () { // status polls every minute: the plan every minute, the chart, night plan and briefing every fifth
    pollCount++;
    if (!loaded) return;
    CAChartV2.loadTimeline();
    if (pollCount % 5 === 0) { CAChartV2.load(); loadNight(); loadBriefing(); }
  });

  function show() {
    if (!loaded) loadAll();
    else { CAChartV2.redraw(); CAChartV2.loadTimeline(); }
  }
  ND.register('status', { show: show });
})();
