/* Issue #1230 R5: Settings tab. Read-only: it reads /config (and the new read-only
   /settings_extra for changed-from-default, TOU schedules, rooms (#1911) and GitHub status) and sends the owner to Home
   Assistant's own options flow to change anything. No write path exists here. */
(function () {
  'use strict';
  var $ = ND.$, esc = ND.esc, C = null, X = null, AI = null, loaded = false, cfgErr = null, loadedAt = 0;
  var DESC_KEY = 'climate_advisor_nd_show_desc';

  // Issue #1341: catalog text (settings.*). T() renders through CAI18N; every result is escaped (esc) or set with
  // textContent. iso() isolates a dynamic Latin name (entity id, repo, model) inside RTL text.
  function T(key, params) { return CAI18N.t('settings.' + key, params); }
  var iso = CAI18N.iso;
  // The backend's `<field>_msg` wire sibling when present (rendered in the viewer's language), else its English field.
  function W(wire, plain) { var r = wire ? CAI18N.tw(wire) : ''; return r && (!wire.key || r !== wire.key) ? r : plain; }
  function numText(v) { return CAI18N.fmt.number(Number(v), { maximumFractionDigits: 6, useGrouping: false }); }

  var G = [
    ['comfort', ['comfort_heat', 'comfort_cool', 'sleep_heat', 'sleep_cool', 'setback_heat', 'setback_cool', 'safety_heat', 'safety_cool', 'wake_time', 'sleep_time', 'cool_lockout_outdoor_temp', 'heat_lockout_outdoor_temp', 'hvac_season']],
    ['equipment', ['climate_entity', 'weather_entity', 'temp_unit', 'heating_system', 'heating_output_entity', 'second_climate_entity', 'second_heating_system', 'heat_source', 'backup_takeover_delay_seconds', 'backup_takeover', 'backup_takeover_margin_f', 'fan_mode', 'fan_entity', 'fan_remote_entity', 'fan_state_entity', 'fan_state_feedback', 'hvac_fan_restrict_mode', 'fan_min_runtime_per_hour', 'nat_vent_soft_start_enabled', 'humid_air_guard_enabled', 'humid_air_guard_ceiling_f', 'outdoor_air_block_entity', 'ventilation_entity', 'ventilation_outdoor_air_entity', 'ventilation_level_entity']],
    ['sensors', ['indoor_temp_source', 'main_sensor_location', 'second_main_sensor_location', 'outdoor_temp_source', 'thermostat_companion_sensor', 'thermostat_recalibration_guard', 'sleep_indoor_temp_entity', 'indoor_humidity_entity', 'sleep_indoor_humidity_entity', 'outdoor_humidity_entity', 'door_window_sensors', 'sensor_polarity_inverted', 'fireplace_entity', 'fireplace_room_sensor', 'fireplace_off_when_away', 'fireplace_blower_circulation', 'fireplace_heat_hold']],
    // Issue #1911: the zone's room settings, followed in the same card by each room's own settings (renderRooms)
    ['rooms', ['room_idle_margin_f', 'blower_balance_learning', 'blower_balance_runs', 'blower_balance_start_spread_f', 'blower_trials_when_home']],
    ['occupancy', ['home_toggle_entity', 'home_toggle_invert', 'vacation_toggle_entity', 'vacation_toggle_invert', 'vacation_heat', 'vacation_cool', 'guest_toggle_entity', 'guest_toggle_invert', 'away_strategy_main', 'away_strategy_second']],
    ['timing', ['sensor_debounce_seconds', 'welcome_home_debounce_seconds', 'override_confirm_seconds', 'manual_grace_seconds', 'automation_grace_seconds', 'comfort_mode_switch_min_interval_s', 'comfort_family_recency_window_min']],
    ['notify', ['briefing_time', 'briefing_notifications_enabled', 'notify_service', 'push_briefing', 'email_briefing', 'push_door_window_pause', 'email_door_window_pause', 'push_occupancy_home', 'email_occupancy_home', 'push_entity_health', 'email_entity_health', 'manual_grace_notify', 'automation_grace_notify', 'push_grace_expired', 'email_grace_expired', 'push_grace_repause', 'email_grace_repause', 'push_fireplace', 'email_fireplace', 'push_hvac_output_stall', 'push_override_self_resolved', 'email_override_self_resolved', 'push_indoor_blind_fan', 'email_indoor_blind_fan']],
    ['learning', ['primary_engine', 'shadow_engine', 'emitter_overshoot_control', 'learning_enabled', 'weather_bias_enabled', 'adaptive_setback_enabled', 'max_setback_depth_f', 'default_tou_lead_minutes']],
    ['daytypes', ['threshold_hot', 'threshold_warm', 'threshold_mild', 'threshold_cool', 'comfort_deadband_hot_f', 'comfort_deadband_warm_f', 'comfort_deadband_mild_f', 'comfort_deadband_cool_f', 'comfort_deadband_cold_f', 'aggressive_savings', 'humid_overcool_enabled', 'energy_rate', 'heat_power_kw', 'cool_power_kw']],
    ['ai', ['ai_enabled', 'ai_auto_requests_per_day', 'ai_manual_requests_per_day', 'ai_investigator_enabled', 'ai_investigator_requests_per_day', 'ai_task_entity']]
  ];

  // A number with its explicit `unit` (the API field `unit` is the temperature symbol, `time_unit` is "min" / "s" for the time settings;
  // callers pass whichever the row has; the unit is never parsed out of a label).
  function withUnit(v, unit) {
    var mins = function (m) { return m >= 120 && m % 60 === 0 ? T('value.hours', { n: m / 60 }) : T('value.minutes', { n: m }); };
    if (unit === 'min') return mins(v);
    if (unit === 's') return v >= 120 ? mins(v / 60) : T('value.seconds', { n: v });
    if (unit === 'fahrenheit' || unit === '°F') return numText(v) + '°F';
    if (unit === 'celsius' || unit === '°C') return numText(v) + '°C';
    return numText(v) + (unit ? ' ' + unit : '');
  }
  // An enum-like setting (engine, fan mode, unit, ...): the stored code as its catalog word (settings.enum.<key>.<code>);
  // anything else (an entity id) is shown as stored.
  function enumText(key, v) {
    var k = 'enum.' + key + '.' + v;
    if (typeof v === 'string' && !CAI18N.has('settings.' + k) && /^second_/.test(key)) {
      k = 'enum.' + key.replace(/^second_/, '') + '.' + v;  // Issue #1546: a second thermostat's setting, the main one's words
    }
    return typeof v === 'string' && CAI18N.has('settings.' + k) ? T(k) : null;
  }
  function fmt(s) {
    var v = effectiveEngine(s);
    if (s.value_msg) { var vm = CAI18N.tw(s.value_msg); if (vm && vm !== s.value_msg.key) return vm; }
    var en = enumText(s.key, v); if (en != null) return en;
    if (v === true) return T('value.on'); if (v === false) return T('value.off'); if (v == null || v === '') return T('value.not_set');
    if (Array.isArray(v)) return v.length ? v.join(', ') : T('value.none');
    if (typeof v === 'object') return JSON.stringify(v);
    if (typeof v === 'number') return withUnit(v, s.unit || s.time_unit);
    return String(v) + (s.unit ? (s.unit === 'fahrenheit' || s.unit === '°F' ? '°F' : ' ' + s.unit) : '');
  }
  // Issue #1775: the engine actually in use. The server sends it as `effective` on primary_engine / shadow_engine
  // (prediction_engines.primary_id / shadow_id); the stored `value` is kept (it applies again when the heating system
  // is switched back). `same`: the saved comparison is the saved prediction engine itself, so no comparison line is drawn
  // (the heating system has nothing to do with it).
  var CUR = {};
  function effectiveEngine(s) { return s.effective != null ? s.effective : s.value; }
  // A stored id this version does not know (a later release's engine) gets no "applies again" note: it never will.
  function sameAsPrimary(s) {
    var p = CUR.primary_engine;
    return s.key === 'shadow_engine' && s.effective === 'none' && s.value !== 'none' && !!p && s.value === p.value;
  }
  // Issues #1838 / #1546: a setting that means nothing for this zone (the main sensor location without a main sensor of
  // its own, the extra thermostat's settings without one) is not shown. Python decides (`applies: false` in the
  // settings payload, indoor_temp.settings_row_applies); this tab keeps no copy of the rule.
  function applies(s) { return s.applies !== false; }
  function labelOf(s) { return W(s.label_msg, s.label || s.key); }
  function descOf(s) { return W(s.description_msg, s.description || ''); }
  function defaultText(key, s) {
    var c = X && X.changed && X.changed[key]; if (!c) return '';
    var d = c.default, txt;
    if (d === true) txt = T('value.on'); else if (d === false) txt = T('value.off');
    else if (typeof d === 'number') txt = withUnit(d, c.unit || s.unit || s.time_unit);
    else txt = (enumText(key, d) || String(d)) + (c.unit ? ' ' + c.unit : '');
    return T('default_value', { value: txt });
  }

  function render() {
    var host = $('set-groups');
    if (!C) { host.innerHTML = '<div class="err">' + esc(T('load_failed', { error: cfgErr || T('no_data') })) + '</div>'; $('set-count').textContent = ''; return; }
    var q = ($('set-search').value || '').toLocaleLowerCase(CAI18N.lang), showDesc = $('set-desc').checked, onlyChanged = $('set-changed').checked;
    var by = {}, used = {}, groups = [], total = 0;
    C.forEach(function (s) { by[s.key] = s; });
    // Rows that do not apply are dropped here, so they are not counted in the "other" group either.
    Object.keys(by).forEach(function (k) { if (!applies(by[k])) delete by[k]; });
    CUR = by;
    function add(id, keys) {
      var rows = keys.filter(function (k) { return by[k]; }).map(function (k) { used[k] = 1; return by[k]; }).filter(function (s) {
        if (!applies(s)) return false;
        if (onlyChanged && !(X && X.changed && X.changed[s.key])) return false;
        return !q || (labelOf(s) + ' ' + fmt(s) + ' ' + descOf(s)).toLocaleLowerCase(CAI18N.lang).indexOf(q) >= 0;
      });
      // Issue #1911: the rooms group also carries each room's own settings (not settings rows: never "changed")
      var rooms = id === 'rooms' && !onlyChanged ? roomBlocks(q) : [];
      if (rows.length || rooms.length) { groups.push({ id: id, title: T('group.' + id + '.title'), blurb: T('group.' + id + '.blurb'), rows: rows, rooms: rooms }); total += rows.length; }
    }
    G.forEach(function (g) { add(g[0], g[1]); });
    add('other', Object.keys(by).filter(function (k) { return !used[k]; }));
    host.innerHTML = groups.map(function (g) {
      return '<section class="card" id="settings-' + g.id + '" tabindex="-1" style="padding:10px 12px;gap:4px"><h2 style="font-size:15px">' + esc(g.title) + '</h2><div class="sub">' + esc(g.blurb) + '</div>' +
        // Issue #1881: safety notices have no switch; say so once, under the notifications blurb.
        (g.id === 'notify' ? '<div class="sub">' + esc(T('group.notify.safety_always_on')) + '</div>' : '') +
        g.rows.map(function (s) {
          var def = defaultText(s.key, s);
          var eff = effectiveEngine(s), engNote = eff !== s.value && enumText(s.key, s.value) != null ? T(sameAsPrimary(s) ? 'engine_in_use_same' : 'engine_in_use', { engine: iso(enumText(s.key, eff) || String(eff)), stored: iso(enumText(s.key, s.value) || String(s.value)) }) : '';
          return '<div style="border-top:1px solid var(--rule);padding:6px 0"><div style="display:flex;justify-content:space-between;gap:12px;font-size:13px"><span>' + esc(labelOf(s)) +
            (def ? ' <span class="badge changed">' + esc(T('badge_changed')) + '</span>' : '') + '</span><span class="num" style="font-weight:600;text-align:end;word-break:break-word"><bdi>' + esc(fmt(s)) + '</bdi></span></div>' +
            (def ? '<div class="sub" style="text-align:end">' + esc(def) + '</div>' : '') +
            (engNote ? '<div class="sub" style="text-align:end">' + esc(engNote) + '</div>' : '') +
            (showDesc && descOf(s) ? '<div class="sub" style="margin-top:2px;line-height:1.4">' + esc(descOf(s)) + '</div>' : '') + '</div>';
        }).join('') +
        (g.rooms.length ? '<h3 style="font-size:14px;margin:10px 0 0">' + esc(T('rooms.heading')) + '</h3>' + g.rooms.join('') : '') + '</section>';
    }).join('') || '<div class="empty">' + esc(T('no_match')) + '</div>';
    $('set-jump').innerHTML = groups.map(function (g) { return '<a class="chip-link" href="#settings/' + g.id + '">' + esc(g.title) + '<span class="n">' + (g.rows.length + g.rooms.length) + '</span></a>'; }).join('');
    var nChanged = X && X.changed ? Object.keys(X.changed).length : null;
    $('set-count').textContent = nChanged != null ? T('count_changed', { shown: total, total: C.length, changed: nChanged }) : T('count', { shown: total, total: C.length });
    $('set-changed').disabled = !X;
    renderTou(); renderWeek(); renderPeriods(); renderIntegrations();
  }

  // Issue #1911: each room's own settings (the stored list `rooms`, sent read-only by settings_extra with every field
  // already resolved to the value in force), one block per room. Nothing is shown for a zone with no rooms.
  var PRIORITY_WORD = { high: 'dashboard.rooms.steer.priority.high', normal: 'dashboard.rooms.steer.priority.normal', low: 'dashboard.rooms.steer.priority.low' };
  function roomLines(r) {
    var steers = T('rooms.advice_only');
    if (r.drives) {
      steers = T('rooms.steers_value', {
        drives: r.drives, when: r.when || 'always',
        start: r.schedule_start ? touClock(r.schedule_start) : T('value.not_set'), end: r.schedule_end ? touClock(r.schedule_end) : T('value.not_set')
      });
    }
    var off = Number(r.target_offset) || 0;
    var offset = off === 0 ? T('rooms.offset_none') : T('rooms.offset_value', { dir: off > 0 ? 'warmer' : 'cooler', offset: withUnit(Math.abs(off), r.unit) });
    return [
      [T('rooms.sensor'), r.sensor || T('value.not_set')],
      [T('rooms.steers'), steers],
      [CAI18N.t('dashboard.rooms.steer.col.offset'), offset],
      [CAI18N.t('dashboard.rooms.steer.col.priority'), CAI18N.t(PRIORITY_WORD[r.priority] || PRIORITY_WORD.normal)],
      [T('rooms.in_use'), r.in_use_entity || T('rooms.in_use_always')],
      [T('rooms.balance'), T(r.balance === false ? 'value.off' : 'value.on')],
      [T('rooms.balance_entity'), r.balance_entity || T('rooms.not_used')],
      [T('rooms.fireplace'), T('rooms.fireplace_value', { has: r.fireplace === true ? 'yes' : 'no' })]
    ];
  }
  function roomBlocks(q) {
    var list = X && Array.isArray(X.rooms) ? X.rooms : [];
    return list.map(function (r) {
      var name = r.name || T('tou.unnamed'), lines = roomLines(r);
      var text = name + ' ' + lines.map(function (l) { return l[0] + ' ' + l[1]; }).join(' ');
      if (q && text.toLocaleLowerCase(CAI18N.lang).indexOf(q) < 0) return null;
      return '<div class="set-room" style="border-top:1px solid var(--rule);padding:6px 0"><div style="font-size:13px;font-weight:600"><bdi>' + esc(name) + '</bdi></div>' +
        lines.map(function (l) {
          return '<div style="display:flex;justify-content:space-between;gap:12px;font-size:13px;padding-top:2px"><span>' + esc(l[0]) +
            '</span><span class="num" style="font-weight:600;text-align:end;word-break:break-word"><bdi>' + esc(l[1]) + '</bdi></span></div>';
        }).join('') + '</div>';
    }).filter(function (h) { return h; });
  }

  // Weekday names from Intl (2024-01-01 is a Monday); the schedule's own day order is kept. The first weekday of the
  // week matters only to an editor; this tab is read-only, so there is no week layout to order.
  var DAY_CODES = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
  function dayName(code) {
    var i = DAY_CODES.indexOf(code);
    if (code === 'all') return T('tou.every_day');
    if (i < 0) return code;
    try { return new Intl.DateTimeFormat(CAI18N.lang, { weekday: 'short', timeZone: 'UTC' }).format(new Date(Date.UTC(2024, 0, 1 + i))); } catch (e) { return code; }
  }
  // Day names are joined with the language's own list separator (a list of items, not a sentence).
  function touDays(days) {
    var names = days.map(dayName);
    try { return new Intl.ListFormat(CAI18N.lang, { type: 'unit', style: 'short' }).format(names); } catch (e) { return names.join(', '); }
  }
  // "HH:MM[:SS]" -> the viewer's clock (24 h unless the user's Home Assistant profile says 12 h)
  function touClock(hhmmss) {
    var m = /^(\d{1,2}):(\d{2})/.exec(String(hhmmss || ''));
    if (!m) return String(hhmmss || '').slice(0, 5);
    var d = new Date(2000, 0, 1, Number(m[1]), Number(m[2]));
    var loc = CAI18N.locale;
    if (loc && loc.time_format === '12') return CAI18N.fmt.wallTime(hhmmss) || String(hhmmss).slice(0, 5); // Issue #1982: wall clock, not shifted
    try { return new Intl.DateTimeFormat(CAI18N.lang, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(d); } catch (e) { return String(hhmmss).slice(0, 5); }
  }

  function renderTou() {
    var sec = $('set-tou');
    sec.hidden = !X;
    if (!X) return;
    var list = X.schedules || [];
    $('set-tou-body').innerHTML = list.length ? '<div class="scroll-x"><table style="min-width:880px"><thead><tr><th>' + esc(T('tou.name')) + '</th><th>' + esc(T('tou.days')) + '</th><th>' + esc(T('tou.window')) + '</th><th>' + esc(T('tou.cost')) + '</th><th>' + esc(CAI18N.t('settings.tou_applies_to')) + '</th><th>' + esc(CAI18N.t('settings.tou_condition')) + '</th><th>' + esc(CAI18N.t('settings.tou_preheat_max')) + '</th><th>' + esc(CAI18N.t('settings.tou_precool_min')) + '</th><th>' + esc(CAI18N.t('settings.tou_during_period')) + '</th><th>' + esc(CAI18N.t('settings.tou_lower_by')) + '</th></tr></thead><tbody>' + list.map(function (s) {
      return '<tr><td><bdi>' + esc(s.name || T('tou.unnamed')) + '</bdi></td><td>' + esc(touDays(s.days || [])) + '</td><td class="num"><bdi>' + esc(touClock(s.start)) + '–' + esc(touClock(s.end)) +
        '</bdi></td><td>' + esc(s.cost_tag === 'high' ? T('tou.cost_high') : s.cost_tag === 'low' ? T('tou.cost_low') : s.cost_tag || '') +
        // Issues #1558/#1565: which days it pre-conditions on, and the entity that enables it (blank = always)
        '</td><td>' + esc(s.applies_to === 'cool' ? CAI18N.t('settings.tou_applies.cool') : s.applies_to === 'heat' ? CAI18N.t('settings.tou_applies.heat') : CAI18N.t('settings.tou_applies.both')) +
        '</td><td><bdi>' + esc(s.condition_entity || '—') + '</bdi></td>' +
        // Issue #1984: the schedule's pre-heat / pre-cool limits, already in the zone's unit (blank = no limit)
        '<td class="num">' + esc(s.preheat_max != null ? withUnit(s.preheat_max, s.unit) : '—') + '</td><td class="num">' + esc(s.precool_min != null ? withUnit(s.precool_min, s.unit) : '—') + '</td>' +
        // Issue #1984 (part B): what happens during the period, and a Lower period's amount (already in the zone's unit)
        '<td>' + esc(s.during_period === 'lower' ? CAI18N.t('settings.tou_during.lower') : s.during_period === 'off' ? CAI18N.t('settings.tou_during.off') : CAI18N.t('settings.tou_during.normal')) + '</td><td class="num">' + esc(s.lower_by != null ? withUnit(s.lower_by, s.unit) : '—') + '</td></tr>';
    }).join('') + '</tbody></table></div>' : '<div class="empty">' + esc(T('tou.none')) + '</div>';
  }

  // Issues #2004/#2008: the next 7 days, today first: awake hours and the comfort periods that apply, in the zone's own
  // clock times as the server sends them. A list of days, so it reads the same on a phone. Hidden without a schedule.
  function weekTimes(p) { return p.all_day ? T('week.all_day') : touClock(p.start) + '–' + touClock(p.end); }
  function weekMinute() { return X.schedule_week.minute + Math.floor((Date.now() - loadedAt) / 60000); }
  function weekColor(i) { return 'var(--c' + [3, 5, 4, 1, 2][i % 5] + ')'; } // blue and orange last: they read as cooling and heating
  function weekSwatch(i) { return '<span class="wk-sw" aria-hidden="true" style="background:' + weekColor(i) + '"></span>'; }
  function weekDate(iso_) {
    var d = new Date(iso_ + 'T12:00:00Z');
    return new Intl.DateTimeFormat(CAI18N.lang, { weekday: 'short', day: 'numeric', month: 'short', timeZone: 'UTC' }).format(d);
  }
  function weekClock(m) { return touClock(('0' + Math.floor(m / 60) % 24).slice(-2) + ':' + ('0' + m % 60).slice(-2)); }
  function weekBar(day, minute) {
    var side = 'inset-inline-start:', pct = function (m) { return (m / 14.4).toFixed(2) + '%'; };
    return '<div class="wk-bar" aria-hidden="true">' + day.strip.map(function (s) {
      var asleep = s.what === 'sleep';
      return '<i' + (asleep ? ' class="sleep"' : '') + ' style="' + side + pct(s.from) + ';width:' + pct(s.to - s.from) + (asleep ? '' : ';background:' + weekColor(s.what)) + '"></i>';
    }).join('') + (minute == null ? '' : '<b style="' + side + pct(minute) + '"></b>') + '</div>';
  }
  function renderWeek() {
    var w = X && X.schedule_week, list = (X && X.comfort_periods) || [];
    $('set-week').hidden = !w;
    if (!w) { $('set-week-body').innerHTML = ''; return; }
    var nameOf = function (i) { var p = list[i] || {}; return p.name || p.entity || T('tou.unnamed'); };
    var now = Math.min(weekMinute(), 1439);
    $('set-week-body').innerHTML = '<div class="wk-axis" aria-hidden="true"><div>' + [0, 360, 720, 1080, 1440].map(function (m) { return '<span>' + esc(weekClock(m)) + '</span>'; }).join('') + '</div></div><ol class="wk">' + w.days.map(function (d, n) {
      var today = n === 0;
      return '<li class="wk-day' + (today ? ' today' : '') + '"' + (today ? ' aria-current="date"' : '') + '><div class="wk-name">' + esc(weekDate(d.date)) +
        (today ? '<div class="sub">' + esc(T('week.today', { time: weekClock(now) })) + '</div>' : '') + '</div>' + weekBar(d, today ? now : null) +
        '<ul class="wk-list">' + (d.awake.length ? '<li class="sub">' + esc(T('week.awake', { times: CAI18N.fmt.list(d.awake.map(weekTimes)) })) + '</li>' : '') +
        d.periods.map(function (p) {
          var t = list[p.period] || {};
          return '<li>' + weekSwatch(p.period) + '<strong><bdi>' + esc(nameOf(p.period)) + '</bdi></strong> <bdi>' + esc(weekTimes(p)) + '</bdi> · ' +
            esc(T('week.temps', { heat: withUnit(t.heat, t.unit), cool: withUnit(t.cool, t.unit) })) + '</li>';
        }).join('') +
        d.taken.map(function (p) {
          return '<li class="sub">' + esc(p.by === 'sleep' ? T('week.taken_by_sleep', { period: iso(nameOf(p.period)), times: iso(weekTimes(p)) }) :
            T('week.taken_by', { period: iso(nameOf(p.period)), times: iso(weekTimes(p)), winner: iso(nameOf(p.by)) })) + '</li>';
        }).join('') + '</ul></li>';
    }).join('') + '</ol>' + w.untimed.map(function (u) {
      var who = { period: iso(nameOf(u.period)) }, text = u.reason === 'on_off' ? T('week.on_off', who) : u.reason === 'empty' ? T('week.empty', who) : T('week.unreadable', who);
      return '<div class="sub" style="margin-top:4px">' + esc(text) + (u.reason === 'unreadable' ? ' ' + ND.warnIcon(T('week.unreadable_effect')) : '') + '</div>';
    }).join('') + '<div class="sub" style="margin-top:8px">' + esc(T('week.foot')) + ' <a href="/config/helpers" target="_blank" rel="noopener">' + esc(T('week.open_helpers')) + '</a></div>';
  }
  // The current time moves on while the tab stays open; past midnight the days themselves are out of date.
  function tickWeek() {
    if (ND.active !== 'settings' || document.hidden || !X || !X.schedule_week) return;
    if (weekMinute() >= 1440) load(); else if (!$('set-week-body').contains(document.activeElement)) renderWeek();
  }

  // Issue #2004: comfort periods in priority order, temperatures already in the zone's unit. Hidden without any.
  function renderPeriods() {
    var list = (X && X.comfort_periods) || [];
    $('set-periods').hidden = !list.length;
    $('set-periods-body').innerHTML = '<div class="scroll-x"><table><thead><tr><th>' + [T('tou.name'), T('periods.entity'), T('periods.heat'), T('periods.cool')].map(esc).join('</th><th>') + '</th></tr></thead><tbody>' + list.map(function (p) {
      return '<tr><td><bdi>' + esc(p.name || T('tou.unnamed')) + '</bdi></td><td><bdi>' + esc(p.entity) + '</bdi></td><td class="num">' + esc(withUnit(p.heat, p.unit)) + '</td><td class="num">' + esc(withUnit(p.cool, p.unit)) + '</td></tr>';
    }).join('') + '</tbody></table></div>';
  }

  var AI_STATUS = { active: 1, disabled: 1, circuit_open: 1, inactive: 1, error: 1 };
  var AI_BREAKER = { closed: 1, open: 1, half_open: 1 };
  function renderIntegrations() {
    var h = '';
    if (X && X.github) {
      var g = X.github;
      h += '<div class="kv"><div>' + esc(T('github.title')) + '</div><div class="num" style="font-weight:600">' + esc(T(g.configured ? 'github.set_up' : 'github.not_set_up')) + '</div><div class="raw">' +
        esc(g.configured ? T('github.configured', { repo: iso(g.repo), token: g.token_set ? 'set' : 'missing' }) :
        (g.repo ? T('github.repo_no_token', { repo: iso(g.repo) }) : T('github.add_token'))) + '</div></div>';
    }
    var a = AI && AI.status;
    if (a) {
      // status and breaker state are codes from the AI client (claude_api.py); an unknown code is shown as sent
      var st = a.status || 'unknown', br = a.circuit_breaker_state || 'closed';
      var stText = AI_STATUS[st] ? T('ai.status.' + st) : String(st).toUpperCase();
      var brText = AI_BREAKER[br] ? T('ai.breaker.' + br) : String(br);
      var params = { requests: a.total_requests || 0, errors: a.error_count || 0, breaker: brText };
      h += '<div class="kv"><div>' + esc(T('ai.title')) + '</div><div class="num" style="font-weight:600">' + esc(stText) + '</div><div class="raw">' +
        esc(T('ai.line', params)) + '</div></div>';
    }
    $('set-int-body').innerHTML = h || '<div class="empty">' + esc(T('integrations.unavailable')) + '</div>';
    $('set-foot').textContent = T(X ? 'foot.full' : 'foot.basic');
  }

  async function load() {
    var r = await Promise.allSettled([ND.api('config'), ND.api('settings_extra'), ND.api('ai_status')]);
    C = r[0].status === 'fulfilled' ? (r[0].value.settings || []) : null; cfgErr = r[0].status === 'rejected' ? r[0].reason.message : null;
    X = r[1].status === 'fulfilled' ? r[1].value : null; AI = r[2].status === 'fulfilled' ? r[2].value : null;
    loaded = true; loadedAt = Date.now(); render();
  }

  function init() {
    var d = ND.ls.get(DESC_KEY); $('set-desc').checked = d === '1';
    $('set-search').addEventListener('input', render);
    $('set-desc').addEventListener('change', function () { ND.ls.set(DESC_KEY, this.checked ? '1' : '0'); render(); });
    $('set-changed').addEventListener('change', render);
    setInterval(tickWeek, 60000);
  }
  ND.register('settings', { show: function () { load(); }, refresh: load });
  ND.on('init', init);
  ND.on('zone', function () { loaded = false; if (ND.active === 'settings') load(); });
  ND.on('refresh', function () { if (ND.active === 'settings') load(); });
  ND.SETTING_GROUPS = G;
})();
