/* Issue #1230 R2/R6fe: chart v2, the new dashboard's chart module.

   The page loads chart.umd.min.js + hammer + the zoom plugin, then this file, and carries the chart markup
   (temp-chart, out-chart, activity-chart, chart-key, chart-hover-panel ...). A page adapts it through the host object passed to CAChartV2.init():

     CAChartV2.init({
       zone():      the selected zone's entry id, or null
       api(path):   Promise of parsed JSON for /api/climate_advisor/<path> (zone param added by the page's helper);
                    a rejected promise carries .message ('HTTP 503' ...)
       onData(cd):  called after every successful chart_data load and draw (the page refreshes its own cards)
     })

   Then: loadChart(beforeTs), setStatus(statusPayload), data(), loadTimeline(), timeline(), renderPlanList(el, opts).
   The operation timeline (R3) is read-only here: the plan overlay (markers and path) and the "Next 24 hours" list
   draw what GET /api/climate_advisor/timeline returns; nothing is recomputed. Display only: nothing here decides
   anything. The inline onclick handlers of the chart markup call the window.* functions exported at the bottom. */
(function () {
  'use strict';

  let _host = {
    zone: function () { return null; },
    api: function () { return Promise.reject(new Error('CAChartV2 host not set')); },
    onData: function () {},
  };

  function unitSymbol(unit) {
    return unit === 'celsius' ? '°C' : '°F';
  }

  // Escapes & < > " ': the output goes into quoted attributes as well as element text (CAI18N.esc, i18n.js loads first).
  function escapeHtml(text) { return window.CAI18N.esc(text); }

  // ---- i18n (Issue #1341) ----
  // EN is the English text of every chart string; its keys are the catalog keys `dashboard.chart.<id>`
  // (frontend/i18n/dashboard/en.json, kept identical by tests/test_chart_i18n.py). Until the catalogs have loaded
  // (or when a catalog fails to load) English renders from this table through the small renderer below (the same ICU
  // subset as docs/i18n-spec.md); any other language is rendered by CAI18N.tw from the catalog.
  /* EN-BEGIN */
  const EN = {
    "lead.hours": "{n, number} h",
    "lead.days": "{n, plural, one {# day} other {# days}}",
    "cap.v4_running": "The Standard model is switched off (Settings → Prediction engine)",
    "cap.outdoor_sensor": "No outdoor sensor configured (Settings → Sensors)",
    "cap.fan": "No fan configured (Settings → Equipment)",
    "cap.door_sensors": "No door or window sensors configured (Settings → Sensors)",
    "cap.occupancy": "No home, vacation or guest switch configured (Settings → Occupancy)",
    "cap.humidity_indoor": "No indoor humidity source found (Settings → Sensors)",
    "cap.humidity_outdoor": "No outdoor humidity source found (Settings → Sensors)",
    "series.ca_reading": "CA reading",
    "series.ca_reading_role": "the reading Climate Advisor uses",
    "series.climate_advisor_reading": "Climate Advisor reading",
    "series.humidity": "Humidity",
    "series.indoor_humidity": "Indoor humidity",
    "series.indoor_humidity_role": "relative humidity of the room Climate Advisor reads",
    "series.no_humidity": "No humidity reading recorded in this view",
    "series.feels": "Feels-like",
    "series.indoor_feels": "Indoor feels-like",
    "series.indoor_feels_role": "heat index, shown only at {hi} and up",
    "series.indoor_feels_empty": "Indoor feels-like only shows as a heat index ({hi} and up)",
    "series.v3_role": "v3's prediction of the reading Climate Advisor uses; left of Now, what it predicted 4 h earlier",
    "series.schedule_short": "Schedule estimate",
    "series.schedule_label": "Schedule estimate (learning)",
    "series.schedule_role": "shown while the main prediction engine is still learning",
    "series.schedule_note": "Not needed: the main engine has a usable fit",
    "series.why_v4_off": "The Standard model is switched off (Settings, Prediction engine)",
    "series.why_v4_no_data": "The Standard model has no data for this zone yet (it is still learning this house)",
    "series.engine_name": "{engine} {name}",
    "series.engine_v4": "Standard model (v4)",
    "series.engine_emitter": "Radiator / underfloor model",
    "series.v4_hist_role": "past predictions only (from its backtest); the Standard model does not forecast {name} yet",
    "series.no_plan": "No plan {name}",
    "series.no_plan_note": "No “if Climate Advisor did nothing” line for {name} yet",
    "series.out_sensor_short": "Outdoor sensor",
    "series.out_sensor": "Sensor",
    "series.out_service_short": "Service",
    "series.out_service": "Service forecast",
    "series.out_corrected_short": "Corrected",
    "series.out_corrected": "CA-corrected forecast",
    "series.out_humidity_short": "Outdoor humidity",
    "series.out_humidity_role": "outdoor relative humidity; right of Now, the forecast",
    "series.out_feels_short": "Outdoor feels-like",
    "series.out_feels_role": "heat index at {hi} and up, wind chill at {lo} and below with wind; right of Now, the forecast",
    "series.out_feels_empty": "Feels-like only shows as a heat index ({hi} and up) or wind chill ({lo} and below with wind)",
    "band.sensor_sleep": "{name}, sleep",
    "band.named": "Band ({names})",
    "band.plain": "Band",
    "band.target": "Target band",
    "empty.not_in_view": "Nothing to draw in this view (it has data at other times): scroll or change the range",
    "empty.events_none": "No overrides or re-classifications recorded in the loaded time",
    "empty.strip_none": "{row, select, heating {No heating recorded or planned in the loaded time} cooling {No cooling recorded or planned in the loaded time} fan {No fan recorded or planned in the loaded time} natvent {No nat-vent recorded or planned in the loaded time} windows {No windows open recorded or planned in the loaded time} windowsplan {No windows plan recorded or planned in the loaded time} away {No away / vacation recorded or planned in the loaded time} override {No override / grace recorded or planned in the loaded time} other {No {name} recorded or planned in the loaded time}}",
    "empty.plan_outside": "The plan covers Now and the next days: not in this view",
    "empty.no_plan": "No plan yet",
    "empty.no_steps": "No plan steps to show",
    "empty.v4_other_leads": "No predictions made {lead} earlier in this view: choose {others} under “Past prediction lines”",
    "empty.no_band": "No target band recorded or scheduled in the loaded time",
    "empty.no_target": "No target recorded or scheduled in the loaded time",
    "empty.no_readings": "No readings from {name} in the loaded time",
    "empty.no_data": "No data for this line in the loaded time",
    "lead.help": "Left of Now, each prediction line shows what was predicted that many hours earlier for each moment, so you can see how well it called it. This changes only the past part of the lines; from Now on they stay the same.",
    "lead.btn_title": "Left of Now, show what was predicted {lead} earlier for each moment",
    "lead.btn_title_none": "No predictions made {lead} earlier in this view",
    "lead.btn": "{lead} earlier",
    "lead.btn_none": "{lead} earlier (none in view)",
    "lead.subhelp": "how far ahead the prediction looked; changes only the lines left of Now",
    "lead.note_view": "{lead} earlier: none in this view; choose {others}",
    "lead.none_span": "No past predictions in this view; there are some from {first} to {last}",
    "lead.none_view": "No past predictions in this view",
    "lead.none_yet": "No past predictions to show yet",
    "lead.label": "Past prediction lines: predicted",
    "role.word.primary": "main prediction",
    "role.word.shadow": "comparison",
    "role.word.other": "not selected in Settings",
    "role.head.primary": "Main",
    "role.head.shadow": "Comparison",
    "role.head.other": "Not selected",
    "role.aria.primary": "Main prediction",
    "role.aria.shadow": "Comparison",
    "role.aria.other": "Not selected in Settings",
    "role.line": "{head} · {engine}",
    "role.aria_line": "{head}: {engine}",
    "aria.what_schedule": "schedule estimate while the main engine is still learning",
    "aria.what_v3": "v3 prediction",
    "aria.what_emitter": "Radiator / underfloor model forecast with plan",
    "aria.what_hist": "Standard model past predictions only",
    "aria.what_base": "Standard model forecast if Climate Advisor did nothing",
    "aria.what_plan": "Standard model forecast with plan",
    "aria.pred_role": "{label}, {what} ({role})",
    "aria.pred": "{label}, {what}",
    "aria.why": "{label}: {why}",
    "notset.item": "{labels}: {why}",
    "engines.label": "Engines",
    "engines.none_shadow": "No comparison engine",
    "engines.shadow": "Comparison: {engine}",
    "engines.line": "Main prediction: {primary} · {comparison} — change it in {link}.",
    "engines.settings_link": "Settings → Prediction engine",
    "engines.scores": "{link}.",
    "engines.notice": "{notice}.",
    "engines.scores_link": "How each engine has scored",
    "row.prediction": "Prediction",
    "row.forecast_plan": "Forecast with plan",
    "row.forecast_base": "Forecast if Climate Advisor did nothing",
    "row.past_only": "Past predictions only",
    "row.while_learning": "While learning",
    "learn.error": "The Standard model’s lines could not be read this time; they come back on the next refresh",
    "learn.still": "The Standard model is still learning: {names}",
    "learn.still_house": "The Standard model is still learning this house",
    "learn.item_role": "{name} ({role})",
    "learn.title": "No Standard model lines yet for: {names}",
    "ov.target": "Target",
    "ov.thermostat_set": "Thermostat set",
    "ov.plan": "Plan",
    "ov.plan_title": "What Climate Advisor will do (circles) and what you are asked to do (diamonds), from the plan",
    "ov.events": "Events",
    "ds.band": "Target Band",
    "ds.restart_low": "Restarts below",
    "ds.restart_high": "Restarts above",
    "ds.band_advisory": "Target Band ({family, select, cool {cooling} other {heating}} edge advisory: {reason, select, equipment {no equipment} outdoor_lockout {outdoor lockout} season {Heating and cooling allowed setting} other {unavailable}})",
    "ds.plan_path": "Plan path",
    "strip.heating.label": "Heating",
    "strip.heating.short": "Heating",
    "strip.cooling.label": "Cooling",
    "strip.cooling.short": "Cooling",
    "strip.fan.label": "Fan",
    "strip.fan.short": "Fan",
    "strip.natvent.label": "Nat-vent",
    "strip.natvent.short": "Nat-vent",
    "strip.windows.label": "Windows open",
    "strip.windows.short": "Windows",
    "strip.windowsplan.label": "Windows plan",
    "strip.windowsplan.short": "Win plan",
    "strip.away.label": "Away / Vacation",
    "strip.away.short": "Away",
    "strip.override.label": "Override / grace",
    "strip.override.short": "Override",
    "strip.none_in_view": "None in this view: scroll or change the range",
    "strip.legend_solid": "Solid: what happened",
    "strip.legend_faded": "Faded: what the plan expects",
    "strip.legend_aria": "Solid: what happened · Faded: what the plan expects",
    "strip.aria": "Heating, cooling, fan, ventilation and window activity over time",
    "group.indoor": "Indoor",
    "group.indoor_aria": "Indoor lines",
    "group.predicted": "Predicted",
    "group.predicted_aria": "Prediction lines",
    "group.outdoor": "Outdoor",
    "group.outdoor_aria": "Outdoor lines",
    "group.overlays": "Overlays",
    "group.overlays_aria": "Overlays",
    "group.activity": "Activity",
    "group.activity_aria": "Activity strips",
    "key.lines": "Lines",
    "key.showing": "Showing: {lines}",
    "key.nothing": "nothing",
    "key.hide_title": "Hide the lines and sensors key",
    "key.show_title": "Choose which lines and sensors the chart shows",
    "key.count": "({n, number})",
    "key.count_open": "({n, number} shown)",
    "key.hide": "▾ Hide",
    "key.edit": "▸ Edit",
    "draw.now": "NOW",
    "draw.classify": "Classify",
    "draw.override": "Override",
    "event.classification_change": "classification change",
    "event.override": "override",
    "event.hvac_action_change": "hvac action change",
    "event.setpoint_change": "setpoint change",
    "event.occupancy_change": "occupancy change",
    "event.occupancy_setback": "occupancy setback",
    "event.linked_zone_change": "linked zone change",
    "event.heating_output_change": "heating output change",
    "readout.now": "Now · {time}",
    "readout.end_week": "{weekday} {time} (end of view)",
    "readout.end_date": "{date}, {time} (end of view)",
    "readout.value": "{name}: {value}",
    "readout.band_value": "{lo, number}–{hi, number}{unit}",
    "readout.miss_title": "{name} minus what was read",
    "readout.rough": "rough",
    "readout.rough_title": "Past the hourly forecast: from the daily high and low",
    "readout.actor_you": "You",
    "readout.actor_ca": "CA",
    "readout.plan_step": "{actor} {time}: {text}",
    "readout.plan_tag": "plan",
    "readout.may_help": "may help",
    "readout.sliver": "about {mins, number} min of {total, number} min {what, select, heating {heating} other {cooling}}",
    "readout.sliver_win": "about {mins, number} min of {total, number} min {what, select, heating {heating} other {cooling}}, {start}–{end}",
    "readout.plan_value": "{label}{who}: {text}",
    "readout.state_heating": "Heating",
    "readout.state_cooling": "Cooling",
    "readout.state_fan": "Fan-Only",
    "readout.state_sched_fan": "Sched fan",
    "readout.hint_touch": "Tap the chart to pin a time",
    "readout.hint_mouse": "Hover the chart for any time; click to pin",
    "readout.pinned_touch": "Pinned · tap to release",
    "readout.pinned_click": "Pinned · click to release",
    "readout.none": "No readings at this time.",
    "chart.title": "Temperature ({unit})",
    "table.time": "Time",
    "table.thermostat": "Thermostat",
    "table.col": "{name} ({unit})",
    "table.caption": "Temperatures in {unit}, every {n, plural, one {# minute} other {# minutes}}. Rows after now are predictions.",
    "table.caption_hum": "Temperatures in {unit}, humidity in %, every {n, plural, one {# minute} other {# minutes}}. Rows after now are predictions.",
    "table.state_heating": "heating",
    "table.state_cooling": "cooling",
    "table.state_fan": "fan",
    "table.copied": "Copied",
    "table.copy": "Copy table",
    "plan.reminder": "Reminder at {time}",
    "plan.you_title": "You do this",
    "plan.ca_title": "Climate Advisor does this",
    "plan.later_head": "Later: an outlook from the forecast, updated as the forecast changes",
    "plan.day_sum": "{n, plural, one {# step} other {# steps}}",
    "plan.day_sum_you": "{n, plural, one {# step} other {# steps}} · {you, number} for you",
    "plan.now": "Now",
    "plan.loading": "Loading the plan...",
    "plan.none": "The plan appears after Climate Advisor has classified the day.",
    "plan.error": "The plan could not be loaded. It will be retried.",
    "plan.empty": "Nothing is planned for the next 24 hours."
  };
  /* EN-END */
  const _CAT = 'dashboard.chart.';
  function _lang() { return window.CAI18N && window.CAI18N.lang ? window.CAI18N.lang : 'en'; }
  function _isRtl() { return !!(window.CAI18N && window.CAI18N.dir === 'rtl'); }
  // A pointing glyph in a message (the "▸" of "▸ Edit") mirrors in right-to-left pages; "▾" (down) never does.
  function _flipGlyph(html) { return html.replace(/▸/g, '<span class="dir-flip">▸</span>'); }
  // Locale for Intl calls: English keeps the browser's own locale (as before), any other language its own.
  function _loc() { const l = _lang(); return l === 'en' ? [] : l; }
  // A date/time through CAI18N.fmt.intl: HA's zone (CAI18N.timeZone) and 12/24 h setting, like every other time on the
  // dashboard.
  function _dtf(opts, loc) {
    const I = window.CAI18N;
    if (I && I.fmt && I.fmt.intl) { const f = I.fmt.intl(opts, loc || _loc()); if (f) return f; }
    return new Intl.DateTimeFormat(loc || _loc(), opts);
  }
  function _fmtT(ms, opts, loc) { return _dtf(opts, loc).format(new Date(ms)); }
  // A stable calendar-day key for a moment, in the displayed zone.
  function _dayKey(ms) { return _fmtT(ms, { year: 'numeric', month: 'numeric', day: 'numeric' }, ['en-US']); }
  // A dynamic Latin name inside right-to-left text: isolate it (what the Python renderer does for ar).
  function _iso(s) { return s && window.CAI18N && window.CAI18N.iso ? window.CAI18N.iso(s) : s; }
  function _enNum(n, skel) {
    const d = skel === '::.0' ? 1 : skel === '::.00' ? 2 : skel === '::precision-integer' ? 0 : null;
    if (skel === '::percent') return Math.round(n * 100) + '%';
    return n.toLocaleString('en', d == null ? { maximumFractionDigits: 3 } : { minimumFractionDigits: d, maximumFractionDigits: d });
  }
  // The English decoder for typed wire params (CAI18N.tw does it for the other languages).
  function _enVal(v) {
    if (v && typeof v === 'object' && v.$t) {
      if (v.$t === 'temp') {
        const x = v.unit === 'celsius' ? (v.f - 32) * 5 / 9 : v.f;
        return (v.d ? x.toFixed(v.d) : String(Math.round(x))) + (v.unit === 'celsius' ? '°C' : '°F');
      }
      if (v.$t === 'list') return (v.items || []).map(_enVal).join(v.style === 'or' ? ' or ' : ', ');
      if (v.$t === 'msg') return _fmtEn(EN[String(v.key).slice(_CAT.length)] || '', v.params);
    }
    return v;
  }
  function _fmtEn(msg, p, hash) {
    let out = '', i = 0;
    while (i < msg.length) {
      const c = msg[i];
      if (c === "'") {
        if (msg[i + 1] === "'") { out += "'"; i += 2; continue; }
        if (msg[i + 1] === '{' || msg[i + 1] === '}') { const j = msg.indexOf("'", i + 2); out += msg.slice(i + 1, j < 0 ? msg.length : j); i = j < 0 ? msg.length : j + 1; continue; }
      } else if (c === '#' && hash !== undefined) { out += hash; i++; continue; }
      else if (c === '{') {
        let d = 1, j = i + 1;
        while (j < msg.length && d) { if (msg[j] === '{') d++; else if (msg[j] === '}') d--; j++; }
        out += _argEn(msg.slice(i + 1, j - 1), p || {}); i = j; continue;
      }
      out += c; i++;
    }
    return out;
  }
  function _argEn(body, p) {
    const m = /^\s*(\w+)\s*(?:,\s*(\w+)\s*(?:,([\s\S]*))?)?$/.exec(body);
    if (!m) return '';
    const v = _enVal(p[m[1]]), type = m[2], rest = m[3] || '';
    if (!type) return String(v);
    if (type === 'number') return _enNum(Number(v), rest.trim());
    const opts = {};
    const re = /\s*(=?\w+)\s*\{/g;
    let mm;
    while ((mm = re.exec(rest))) {
      let d = 1, j = re.lastIndex;
      while (j < rest.length && d) { if (rest[j] === '{') d++; else if (rest[j] === '}') d--; j++; }
      opts[mm[1]] = rest.slice(re.lastIndex, j - 1);
      re.lastIndex = j;
    }
    if (type === 'plural') {
      const n = Number(v);
      const k = ('=' + n) in opts ? '=' + n : n === 1 && 'one' in opts ? 'one' : 'other';
      return _fmtEn(opts[k] || '', p, _enNum(n, ''));
    }
    return _fmtEn(opts[String(v)] !== undefined ? opts[String(v)] : (opts.other || ''), p);   // select: '#' is literal inside it
  }
  // Render message `id` with params (numbers as numbers; temperatures, lists and nested messages as wire objects).
  // The catalogs load after the page: until CAI18N.ready has resolved, everything renders from EN (silently), and the
  // chart is drawn again once the catalogs are in (init below).
  let _catReady = false, _catHooked = false;
  function _hookReady() {
    if (_catHooked || !window.CAI18N || !window.CAI18N.ready || !window.CAI18N.ready.then) return;
    _catHooked = true;
    window.CAI18N.ready.then(() => { _catReady = true; _renderPlans(); if (_lastChartData) drawChart(_lastChartData); });
  }
  function _t(id, p) {
    _hookReady();
    if (_lang() !== 'en' && _catReady) {
      try {
        const r = window.CAI18N.tw({ key: _CAT + id, params: p });
        if (r && r !== _CAT + id) return r;
      } catch (_e) { /* fall back to the English text */ }
    }
    return _fmtEn(EN[id] || id, p);
  }
  // The occupant-facing name of an engine id: v4 is shown as "Standard model (v4)" (the id itself never changes).
  // The radiator / underfloor model (id "emitter", Issue #1775 phase 3) has its own name the same way.
  // The names come from CAI18N.engineName once the catalogs are in; until then (and in English, which _t renders from
  // its own EN table) the same text is read from that table.
  function _engLabel(id) {
    if (id !== 'v4' && id !== 'emitter') return id;
    _hookReady();
    if (_lang() !== 'en' && _catReady) {
      try { return window.CAI18N.engineName(id); } catch (_e) { /* fall back to the English text */ }
    }
    return _fmtEn(EN['series.engine_' + id], {});
  }
  // A nested message as a wire param; a temperature; a list.
  function _m(id, p) { return { $t: 'msg', key: _CAT + id, params: p || {} }; }
  function _tp(f) { return { $t: 'temp', f: f, unit: _unitSym() === '°C' ? 'celsius' : 'fahrenheit', d: 0 }; }
  function _lst(items, style) { return { $t: 'list', items: items, style: style || 'and' }; }
  // A message whose params include markup: `rich` maps a param name to ready HTML (already escaped); the rest is
  // escaped. Returns safe HTML.
  function _tH(id, p, rich) {
    const q = Object.assign({}, p), toks = {};
    Object.keys(rich || {}).forEach((k, i) => { toks[k] = '' + i + ''; q[k] = toks[k]; });
    let html = escapeHtml(_t(id, q));
    Object.keys(toks).forEach(k => { html = html.split(toks[k]).join(rich[k]); });
    return html;
  }
  // Text the backend may send with a `<field>_msg` wire sibling (Issue #1341 D3): render it, else the English field.
  function _bk(o, f) {
    if (!o) return '';
    const I = window.CAI18N;
    if (I && I.text) { try { return I.text(o, f); } catch (_e) { /* English field */ } }   // has-key check: a missing key never shows raw
    return o[f] == null ? '' : o[f];
  }
  // Numbers: English keeps toFixed / String exactly; other languages get their separators.
  function _num(v, d) {
    if (_lang() === 'en' || !window.CAI18N) return v.toFixed(d);
    return window.CAI18N.fmt.number(v, { minimumFractionDigits: d, maximumFractionDigits: d });
  }
  function _numPlain(v) {
    if (_lang() === 'en' || !window.CAI18N) return String(v);
    return window.CAI18N.fmt.number(v, { maximumFractionDigits: 6, useGrouping: false });
  }


  function _copyText(text) {
    const fallback = () => {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
    };
    try {
      // writeText returns a promise that rejects without a secure context / permission (an HA iframe panel): use the
      // textarea fallback then, instead of leaving an unhandled rejection.
      const p = navigator.clipboard.writeText(text);
      if (p && typeof p.catch === 'function') p.catch(fallback);
    } catch (_e) {
      fallback();
    }
  }

  // --- Chart v2 (Issue #1230 R2) ---
  //
  // Occupant view: one readable chart on the Status tab. Indoor and outdoor are two charts on one time axis, every
  // indoor sensor (hallway, bedroom, the thermostat's finer sensor) has its own line so a line never jumps when
  // Climate Advisor swaps the sensor it reads, today's prediction (v3) sits beside v4's lines (whichever the occupant
  // selected in Settings is the main line, the other is an optional line), and a compact grouped key switches each line on or off. Choices are remembered in
  // this browser, per zone. The chart is display only: nothing here decides anything.
  //
  // Series catalog: _buildSeries() is the single list the charts, the key, the hover readout and the table view all
  // read, so a line can never be drawn without a key entry, a hover value and a table column (or the reverse).

  // Colours the chart still needs from the older palette: the heat / cool target line.
  const CHART_COLORS = {
    hvac_heating:  'rgba(239, 83, 80, 0.75)',    // red
    hvac_cooling:  'rgba(66, 165, 250, 0.60)',   // light blue
    target:        'rgba(255, 193, 7, 0.95)',    // amber/gold: the unified effective target
  };

  // Target line mode coloring: collapses both the historical vocabulary (state_log[].hvac: "heating"/"cooling"/...)
  // and the forecast vocabulary (predicted_activity[].hvac_mode: "heat"/"cool"/"off") to one {heat, cool, null} value.
  function _normalizeTargetMode(raw) {
    const s = (raw || '').toLowerCase();
    if (s === 'heating' || s === 'heat') return 'heat';
    if (s === 'cooling' || s === 'cool') return 'cool';
    return null;
  }

  function _targetModeColor(mode) {
    if (mode === 'heat') return CHART_COLORS.hvac_heating;
    if (mode === 'cool') return CHART_COLORS.hvac_cooling;
    return CHART_COLORS.target;
  }

  const CHART_RANGES = ['6h', '12h', '24h', '3d', '7d', '30d', '1y'];
  // Ahead: the forecast right of NOW. Never under a day, so the "now" view shows at least 24 h of future on every
  // range; a remembered shorter choice (the old '12h' button) reads back as 24h.
  const CHART_AHEADS = ['24h', '48h', '5d', '7d'];   // Issue #1483: v4's line runs up to a week, as far as the forecast
  const MIN_AHEAD_H = 24;
  const CHART_LEADS = ['1h', '4h', '12h', '24h', '48h', '72h', '120h'];   // Issue #1483: and 2, 3 and 5 days
  // a look-ahead in words: '4h' -> '4 h', '48h' -> '2 days' (whole days from 2 days on)
  function _leadW(l) {
    const h = parseInt(l, 10);
    return h >= 48 && h % 24 === 0 ? _m('lead.days', { n: h / 24 }) : _m('lead.hours', { n: h });
  }
  function _leadTxt(l) {
    const h = parseInt(l, 10);
    return h >= 48 && h % 24 === 0 ? _t('lead.days', { n: h / 24 }) : _t('lead.hours', { n: h });
  }
  // Issue #1483: past the last real hourly forecast hour v4's line runs on the daily highs and lows: drawn fainter
  function _fade(color, alpha) {
    const m = /^#([0-9a-f]{6})$/i.exec(String(color).trim());
    if (m) {
      const n = parseInt(m[1], 16);
      return 'rgba(' + (n >> 16) + ',' + ((n >> 8) & 255) + ',' + (n & 255) + ',' + alpha + ')';
    }
    const r = /^rgba?\(([^)]+)\)$/i.exec(String(color).trim());
    if (r) return 'rgba(' + r[1].split(',').slice(0, 3).join(',') + ',' + alpha + ')';
    return color;
  }
  const CHART_HOURS = { '6h': 6, '12h': 12, '24h': 24, '48h': 48, '3d': 72, '5d': 120, '7d': 168, '30d': 720, '1y': 8760 };
  const CHART_PREFS_KEY = 'ca_chart_v2';
  // One line pattern per sensor (solid, dash-dot, dotted, long dash, short dash): identity is never colour alone.
  const SENSOR_DASH = [[], [8, 3, 2, 3], [2, 3], [10, 4], [4, 4]];
  const OUT_PX = 44;                  // fixed left axis width so the indoor and outdoor plot areas line up
  const RIGHT_PX = 40;                // fixed right gutter on BOTH charts: the humidity % axis (Issue #1414)
  // Issue #1414: humidity and feels-like are ordinary series (ind:/out:humidity, ind:/out:feelslike); the old overlay
  // ids are moved to the indoor lines when the prefs are read (and re-saved once).
  const OLD_OVERLAY_IDS = { 'ov:humidity': 'ind:humidity', 'ov:feelslike': 'ind:feelslike' };
  const HUM_FEELS_IDS = ['ind:humidity', 'ind:feelslike', 'out:humidity', 'out:feelslike'];

  let _tempChart = null;          // Chart.js instance: indoor chart (canvas #temp-chart)
  let _outChart = null;           // Chart.js instance: outdoor chart (canvas #out-chart)
  let _chartRange = '24h';        // past: how much history is in view
  let _chartAhead = '24h';        // ahead: how much future is in view
  let _chartLead = '4h';          // how long before each moment the v4 lines were made (left of NOW)
  let _lastChartData = null;      // cache for redraws
  let _lastStatus = null;         // last /status payload (the reading cards read both)
  let _chartZoomed = false;       // track zoom state
  let _zoomWin = null;            // {min, max} ms when zoomed, else null
  let _windowOffset = 0;          // ms scroll offset from "now at the centre of the window"
  let _dataWindowStart = null;    // earliest ts (ms) of currently loaded chart data
  let _dataWindowEnd   = null;    // latest ts (ms) of currently loaded chart data
  let _isHistoricalView = false;  // true when _lastChartData came from a before_ts fetch
  let _touchStartX = 0;           // touch start x for swipe navigation
  let _touchStartY = 0;
  let _touchStartAt = 0;
  let _multiTouch = false;        // a pinch is in progress: never read it as a swipe or a tap
  let _lastTouchAt = 0;           // mouse events synthesised after a tap are ignored
  let _chartPrefs = null;
  let _chartPrefsZone = '\u0000';
  let _cursorMs = null;           // hover / pinned readout time (ms); null = the readout rests on NOW (Issue #1408)
  let _readoutHeld = 0;           // tallest readout height (px) reached (NOW, hover or pin); 0 = not held
  let _readoutFresh = false;      // the hold was just released: size to the new content, not the old one
  let _readoutHeldW = 0;          // the readout's width when the height was held (a width change re-flows the grid)
  let _downX = null, _downY = null; // mousedown point: a click pins, a drag (zoom) does not
  let _cursorPinned = false;
  let _series = [];               // the catalog of the last draw
  let _v4Learning = [];           // indoor sensors v4 has nothing for yet (named on one muted line in the key)
  let _tableView = false;

  function _hoursOf(preset) { return CHART_HOURS[preset] || 24; }
  function _parseTs(ts) { return new Date(ts).getTime(); }

  // ---- remembered choices (per browser, per zone) ----
  function _prefsKey() { return CHART_PREFS_KEY + ':' + (_host.zone() || 'default'); }

  function _readPrefs() {
    const prefs = { on: {}, range: '24h', ahead: '24h', lead: '4h', table: false, keyOpen: false };
    try {
      let raw = window.localStorage.getItem(_prefsKey());
      // Issue #1454: a single-zone page now names its zone too, so its choices saved before then (under ':default')
      // are read once and re-saved under the zone.
      if (!raw && _host.zone()) {
        raw = window.localStorage.getItem(CHART_PREFS_KEY + ':default');
        if (raw) prefs.migrated = true;
      }
      if (!raw) return prefs;
      const p = JSON.parse(raw);
      if (p && typeof p === 'object') {
        if (p.on && typeof p.on === 'object') {
          Object.keys(p.on).forEach(k => { if (typeof p.on[k] === 'boolean') prefs.on[k] = p.on[k]; });
          // Issue #1414: the old humidity / feels-like overlay choices become the indoor lines' choices.
          Object.keys(OLD_OVERLAY_IDS).forEach(k => {
            if (!(k in prefs.on)) return;
            const nk = OLD_OVERLAY_IDS[k];
            if (typeof prefs.on[nk] !== 'boolean') prefs.on[nk] = prefs.on[k];
            delete prefs.on[k];
            prefs.migrated = true;
          });
        }
        if (CHART_RANGES.includes(p.range)) prefs.range = p.range;
        if (CHART_AHEADS.includes(p.ahead)) prefs.ahead = p.ahead;
        else if (p.ahead !== undefined) prefs.migrated = true; // e.g. a stored '12h': 24h, re-saved on load
        if (CHART_LEADS.includes(p.lead)) prefs.lead = p.lead;
        prefs.table = p.table === true;
        prefs.keyOpen = p.keyOpen === true;
        _migrateEnginePrefs(prefs.on, p.model);
      }
    } catch (_e) { /* storage blocked or corrupt: start from the defaults */ }
    return prefs;
  }

  function _writePrefs() {
    try { window.localStorage.setItem(_prefsKey(), JSON.stringify(_chartPrefs)); } catch (_e) { /* private window */ }
  }

  function _ensurePrefs() {
    const zone = String(_host.zone() || 'default');
    if (_chartPrefs !== null && _chartPrefsZone === zone) return;
    _chartPrefs = _readPrefs();
    _chartPrefsZone = zone;
    if (_chartPrefs.migrated) { delete _chartPrefs.migrated; _writePrefs(); }
    _chartRange = _chartPrefs.range;
    _chartAhead = _chartPrefs.ahead;
    _chartLead = _chartPrefs.lead;
    _tableView = _chartPrefs.table;
    _windowOffset = 0;
    _zoomWin = null;
    _chartZoomed = false;
    _syncRangeButtons();
    _syncTableToggle();
    _syncKeyOpen();
  }

  // The baseline ("no plan") and the humidity / feels-like lines start off (DP-1, Issue #1414). Of the indoor readings only the CA reading
  // starts on (it follows whichever sensor CA reads); every chip choice is remembered per browser, per zone.
  // Prediction engines (Settings -> Prediction engine): the PRIMARY engine's line is the main prediction, the optional
  // SHADOW engine's line is drawn for comparison, and any other engine's lines start off but stay in the key. While
  // the primary has no usable fit the main line is the plain schedule estimate (never the other engine).
  function _engines() {
    const pe = _lastChartData && _lastChartData.prediction_engines;
    return pe && typeof pe.primary === 'string' ? pe : { primary: 'v3', shadow: 'none', fallback: false, text: '' }; // an older backend: v3 is the line
  }
  function _shown(engine) { const e = _engines(); return e.primary === engine || e.shadow === engine; }
  function _v4HasData() { return !!(_lastChartData && _lastChartData.v4 && _lastChartData.v4.ready === true); }
  function _emitterHasData() { return !!(_lastChartData && _lastChartData.emitter && _lastChartData.emitter.ready === true); }
  function _defaultOn(id) {
    if (id === 'v3') return _shown('v3');
    if (id === 'schedule') return !!_engines().fallback && _engines().primary !== 'v3';
    if (id.startsWith('v4:') || id === 'out:corrected') return _shown('v4') && _v4HasData();
    if (id.startsWith('emitter:')) return _shown('emitter') && _emitterHasData();
    if (id.startsWith('base:')) return false;
    if (HUM_FEELS_IDS.includes(id)) return false;   // Issue #1414: humidity and feels-like lines start off
    if (id === 'ind:_ca') return true;
    // Each sensor's own line starts off: the CA reading is the one indoor line until you pick others (unless it has no data).
    if (id.startsWith('ind:')) return !((_lastChartData && _lastChartData.actual_indoor) || []).length;
    return true;
  }

  // Engine lines are remembered by ROLE (primary / shadow / other), not by engine, so switching engines in Settings
  // keeps the viewer's choices: "the main line off" stays off whichever engine is the main one. Stored keys are
  // 'role:<role>:<line>' with <line> = '_ca' for the CA-reading line (v3's only line), the sensor id for a v4 sensor
  // line, or 'out:corrected'. A v4 sensor line with no choice of its own follows its role's '_ca' choice.
  function _engineOf(id) { return id === 'v3' ? 'v3' : (id.startsWith('v4:') || id === 'out:corrected') ? 'v4' : id.startsWith('emitter:') ? 'emitter' : null; }
  function _roleOf(engine, e) { return e.primary === engine ? 'primary' : e.shadow === engine ? 'shadow' : 'other'; }
  function _roleLine(id) { return id === 'v3' ? '_ca' : id === 'out:corrected' ? id : id.startsWith('emitter:') ? id.slice(8) : id.slice(3); }
  function _prefId(id, e) {
    const engine = _engineOf(id);
    return engine ? 'role:' + _roleOf(engine, e || _engines()) + ':' + _roleLine(id) : id;
  }
  // Older stores kept engine ids ('v3', 'v4:<sensor>', 'out:corrected') plus the pairing they were made under
  // ('model': '<primary>+<shadow>'): move them to their role then; without a pairing they cannot be placed, so drop them.
  function _migrateEnginePrefs(on, model) {
    const m = typeof model === 'string' ? model.split('+') : null;
    Object.keys(on).forEach(k => {
      if (!_engineOf(k)) return;
      if (m && m.length === 2) {
        const nk = _prefId(k, { primary: m[0], shadow: m[1] });
        if (typeof on[nk] !== 'boolean') on[nk] = on[k];
      }
      delete on[k];
    });
  }

  // Issue #1430: prediction lines listed by engine role (the main engine and its schedule estimate, then the comparison,
  // then any other), the same order as the key's Main / Comparison blocks; other lines keep their place. Display only.
  function _byRole(S) {
    const e = _engines();
    const rank = s => s.id === 'schedule' ? 0 : { primary: 0, shadow: 1, other: 2 }[_roleOf(_engineOf(s.id) || 'v4', e)];
    // the prediction lines, stably sorted by role, go back into the slots the prediction lines had
    const pred = S.map((s, i) => [s, i]).filter(x => x[0].group === 'predicted')
      .sort((a, b) => rank(a[0]) - rank(b[0]) || a[1] - b[1]).map(x => x[0]);
    let k = 0;
    return S.map(s => s.group === 'predicted' ? pred[k++] : s);
  }

  function _isOn(id) {
    const on = _chartPrefs ? _chartPrefs.on : {};
    const k = _prefId(id);
    let v = on[k];
    if (typeof v !== 'boolean' && id.startsWith('v4:')) v = on['role:' + _roleOf('v4', _engines()) + ':_ca'];
    return typeof v === 'boolean' ? v : _defaultOn(id);
  }

  function _cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || '#888';
  }

  // ---- time window ----
  function _baseWindow() {
    const centre = Date.now() + _windowOffset;
    const aheadH = Math.max(MIN_AHEAD_H, _hoursOf(_chartAhead));
    return { min: centre - _hoursOf(_chartRange) * 3600000, max: centre + aheadH * 3600000 };
  }
  function _viewWindow() { return _zoomWin || _baseWindow(); }
  // Scroll by half a view (the visible span, so a zoomed view scrolls in proportion).
  function _scrollStep() { const w = _baseWindow(); return (w.max - w.min) / 2; }

  // Smallest preset covering a span (a scrolled fetch must cover the whole window, past and ahead).
  function _coveringRange(spanHours) {
    for (const r of CHART_RANGES) { if (_hoursOf(r) >= spanHours) return r; }
    return '1y';
  }

  function _getDataMinTs(data) {
    const sources = [data.state_log, data.actual_indoor, data.actual_outdoor].filter(Boolean);
    let min = null;
    for (const arr of sources) {
      for (const e of arr) {
        const t = new Date(e.ts || e.time).getTime();
        if (!isNaN(t) && (min === null || t < min)) min = t;
      }
    }
    return min;
  }

  // Latest timestamp across historical and prediction arrays, so the user can scroll forward into the forecast.
  function _getDataMaxTs(data) {
    const sources = [
      data.state_log, data.actual_indoor, data.actual_outdoor,
      data.predicted_indoor, data.forecast_outdoor,
    ].filter(Boolean);
    let max = null;
    for (const arr of sources) {
      for (const e of arr) {
        const t = new Date(e.ts || e.time).getTime();
        if (!isNaN(t) && (max === null || t > max)) max = t;
      }
    }
    return max;
  }

  // Shift the window by direction (+1 / -1) x half a view. When the view drifts before the loaded data, re-fetch
  // anchored to its right edge; when it comes back near the present, drop the anchor and re-fetch live.
  function shiftChartWindow(direction) {
    _zoomWin = null;
    _chartZoomed = false;
    const resetBtn = document.getElementById('chart-zoom-reset');
    if (resetBtn) resetBtn.classList.remove('visible');
    const step = _scrollStep();
    _windowOffset += direction * step;
    const maxOffset = (_dataWindowEnd !== null) ? Math.max(0, _dataWindowEnd - Date.now()) : 0;
    if (_windowOffset > maxOffset) _windowOffset = maxOffset;
    const { min: vpStart, max: vpEnd } = _baseWindow();
    if (_dataWindowStart !== null && vpStart < _dataWindowStart) {
      loadChart(vpEnd);
      return;
    }
    if (_isHistoricalView && _dataWindowEnd !== null && vpEnd > _dataWindowEnd) {
      if (vpEnd >= Date.now() - step) {
        _windowOffset = 0;
        loadChart();
      } else {
        loadChart(vpEnd);
      }
      return;
    }
    if (_windowOffset < 0 && _windowOffset >= -step / 2 && _dataWindowEnd !== null) {
      _windowOffset = 0;
      loadChart();
      return;
    }
    if (_lastChartData) drawChart(_lastChartData);
  }

  function chartGoNow() {
    _windowOffset = 0;
    _zoomWin = null;
    _chartZoomed = false;
    const resetBtn = document.getElementById('chart-zoom-reset');
    if (resetBtn) resetBtn.classList.remove('visible');
    loadChart();
  }

  // ---- the series catalog ----
  function _medianStep(pts) {
    const d = [];
    for (let i = 1; i < pts.length; i++) {
      const g = pts[i].x - pts[i - 1].x;
      if (g > 0) d.push(g);
    }
    if (!d.length) return 30 * 60000;
    d.sort((a, b) => a - b);
    return d[d.length >> 1];
  }

  // Gaps are shown as gaps: a null point breaks the line where readings are missing for a few steps.
  function _withGaps(pts, step) {
    const limit = Math.max(3.5 * step, 100 * 60000);
    const out = [];
    for (let i = 0; i < pts.length; i++) {
      if (i > 0 && pts[i].x - pts[i - 1].x > limit) out.push({ x: pts[i - 1].x + 1, y: null });
      out.push(pts[i]);
    }
    return out;
  }

  // A break (ms) ends the line just before that moment: the next point starts a new segment (Issue #1400: the CA
  // reading swaps sensor at bedtime / wake-up, and no segment may cross a swap).
  function _withBreaks(data, breaks) {
    if (!breaks || !breaks.length || data.length < 2) return data;
    const marks = breaks.filter(b => !isNaN(b) && b > data[0].x && b <= data[data.length - 1].x).sort((a, b) => a - b);
    if (!marks.length) return data;
    const out = [];
    let k = 0;
    for (const p of data) {
      while (k < marks.length && marks[k] <= p.x) { out.push({ x: marks[k] - 1, y: null }); k++; }
      out.push(p);
    }
    return out;
  }

  function _mkSeries(def, pts) {
    const sorted = pts.filter(p => p.y != null && !isNaN(p.x)).sort((a, b) => a.x - b.x);
    const step = _medianStep(sorted);
    return Object.assign({
      width: 2, dash: [], chart: 'in', kind: 'line', disabledReason: '',
    }, def, { raw: sorted, data: _withBreaks(_withGaps(sorted, step), def.breaks), tol: Math.max(45 * 60000, 1.5 * step) });
  }

  // ---- what this zone has set up (Issue #1459) ----
  //
  // Occupant view: a chart-key control is switchable, and its choice remembered, whenever the home CAN have that line;
  // time, weather and the current view never lock it (an empty view only says why it is empty). It is locked only when
  // the home cannot have it as set up, and then the reason says where to set it up. chart_data.capabilities carries those
  // install facts; an older backend without it locks nothing (every capability counts as available).
  const CAP_LOCK_IDS = ['v4_running', 'outdoor_sensor', 'fan', 'door_sensors', 'occupancy', 'humidity_indoor', 'humidity_outdoor'];
  // the strips a home without the equipment can never have (no chip and no row then; the key names them once)
  const STRIP_CAP = { fan: 'fan', natvent: 'fan', windows: 'door_sensors', windowsplan: 'door_sensors', away: 'occupancy' };
  function _capLock(cd, name) {
    const c = cd && cd.capabilities;
    return c && typeof c === 'object' && c[name] === false && CAP_LOCK_IDS.includes(name) ? _t('cap.' + name) : '';
  }
  function _stripLock(r) { return STRIP_CAP[r] ? _capLock(_lastChartData, STRIP_CAP[r]) : ''; }

  // disabledReason = locked: the home cannot have this line as set up (Issue #1459). note = why it has nothing to draw
  // yet (v4 still learning, no no-plan line yet, schedule estimate not needed): the chip stays switchable.
  function _buildSeries(cd) {
    const nowMs = Date.now();
    const S = [];
    const metas = cd.indoor_sensors || [];
    const v4 = cd.v4 || {};
    const v4Ready = v4.ready === true;
    const state = cd.state_log || [];
    // Every line that follows the reading CA uses (actual, v3, v4) is broken at its sensor swaps (Issue #1400).
    const caBreaks = (cd.ca_swaps || ((v4.breaks || {})._ca) || []).map(_parseTs); // top-level: any engine (older: v4's)

    // Indoor: one actual line per sensor, then the CA reading (follows the sensor CA reads).
    metas.forEach((m, i) => {
      const pts = ((cd.actual_indoor_sensors || {})[m.id] || []).map(p => ({ x: _parseTs(p.time), y: p.temp }));
      const mname = _iso(_bk(m, 'name'));
      S.push(_mkSeries({ id: 'ind:' + m.id, group: 'indoor', short: mname, label: mname, role: _bk(m, 'role'),
        color: 'ink', dash: SENSOR_DASH[i % SENSOR_DASH.length], sensor: m.id, kind: 'actual' }, pts));
    });
    const caPts = (cd.actual_indoor || []).map(p => ({ x: _parseTs(p.time), y: p.temp }));
    S.push(_mkSeries({ id: 'ind:_ca', group: 'indoor', short: _t('series.ca_reading'), label: _t('series.ca_reading'),
      role: _t('series.ca_reading_role'), color: 'ink', dash: [1, 3], width: 1.5, sensor: '_ca', kind: 'actual', breaks: caBreaks }, caPts));

    // Issue #1414: humidity (right % axis) and feels-like (left temperature axis), indoor and outdoor, as ordinary
    // lines. Past from the chart log rows that carry the value (a row without it is a gap, never a guess); outdoor
    // future from the forecast lists. Feels-like is absent unless it is a real heat index / wind chill.
    const logPts = key => state.filter(e => e[key] != null).map(e => ({ x: _parseTs(e.ts), y: e[key] })).filter(p => p.x <= nowMs);
    const fcPts = list => (list || []).map(p => ({ x: _parseTs(p.ts), y: p.value })).filter(p => p.y != null && p.x > nowMs);
    const hiF = _tp(80), lowF = _tp(50);
    S.push(_mkSeries({ id: 'ind:humidity', group: 'indoor', short: _t('series.indoor_humidity'), label: _t('series.humidity'), role: _t('series.indoor_humidity_role'),
      color: 'hum', width: 1.5, axis: 'yRight', unit: '%', kind: 'actual', emptyReason: _t('series.no_humidity'),
      disabledReason: _capLock(cd, 'humidity_indoor') }, logPts('humidity')));
    S.push(_mkSeries({ id: 'ind:feelslike', group: 'indoor', short: _t('series.indoor_feels'), label: _t('series.feels'), role: _t('series.indoor_feels_role', { hi: hiF }),
      color: 'feels', dash: [3, 3], width: 1.5, kind: 'actual',
      emptyReason: _t('series.indoor_feels_empty', { hi: hiF }),
      disabledReason: _capLock(cd, 'humidity_indoor') }, logPts('feelslike')));

    // Predicted: v3's prediction of the CA reading: the 4 h-ahead snapshots logged earlier, then the live forecast.
    // Issue #1430: labelled by what it predicts; the key's Main / Comparison block names the engine and its role.
    const histPredIndoor = state.map(e => ({ x: _parseTs(e.ts), y: e.pred_indoor != null ? e.pred_indoor : e.pred_indoor_avg != null ? e.pred_indoor_avg : null }))
      .filter(p => p.y != null && p.x <= nowMs);
    const futPredIndoor = (cd.predicted_indoor || []).map(p => ({ x: _parseTs(p.ts), y: p.temp })).filter(p => p.x > nowMs);
    S.push(_mkSeries({ id: 'v3', group: 'predicted', short: 'v3', label: _t('series.climate_advisor_reading'), role: _t('series.v3_role'),
      color: 'v3', dash: [7, 4], width: 2, missVs: 'ind:_ca', kind: 'pred', breaks: caBreaks }, [...histPredIndoor, ...futPredIndoor]));

    // The schedule estimate: the main line while the primary engine is still learning.
    const sched = (cd.schedule_estimate || []).map(p => ({ x: _parseTs(p.ts), y: p.temp })).filter(p => p.x > nowMs);
    S.push(_mkSeries({ id: 'schedule', group: 'predicted', short: _t('series.schedule_short'), label: _t('series.schedule_label'),
      role: _t('series.schedule_role'), color: 'base', dash: [4, 3], width: 2, missVs: 'ind:_ca', kind: 'pred',
      note: sched.length ? '' : _t('series.schedule_note') }, sched));

    // v4: drawn whenever it has data; there is no accuracy gate (which model is the main line is the occupant's setting).
    // Issue #1459: only capabilities.v4_running=false locks the v4 lines; "no data yet" is a note, the chip stays switchable
    const v4Lock = _capLock(cd, 'v4_running');
    const why = (v4Lock || v4Ready) ? '' : (_engines().engines || []).some(x => x.id === 'v4' && !x.running)
      ? _t('series.why_v4_off') : _t('series.why_v4_no_data');
    // 0.9.6 Lane F: a v4 chip only for a sensor v4 has something for (past, forecast or no-plan line); the sensors v4
    // has not learned yet are named on one muted line instead (_v4Learning). A sensor with past predictions only (the
    // backtest) and no forecast gets one chip, on the key's "Past predictions only" row (Issue #1430: no no-plan chip
    // for it, the no-plan line is a forecast and could never draw anything).
    _v4Learning = [];
    // v4.past only covers the fetched window; past_span.sensors lists every line with a past prediction anywhere, so a
    // short or scrolled view does not take a sensor's chips away (they are disabled "not in this view" instead).
    const spanSensors = (v4.past_span && v4.past_span.sensors) || [];
    const roughAfter = v4.hourly_until ? _parseTs(v4.hourly_until) : null;   // Issue #1483
    metas.forEach((m, i) => {
      const dash = SENSOR_DASH[i % SENSOR_DASH.length];
      const byLead = (v4.past || {})[m.id] || {};
      const pastAny = CHART_LEADS.some(l => (byLead[l] || []).length > 0);
      const futRaw = (v4.future || {})[m.id] || [];
      const baseRaw = (v4.baseline || {})[m.id] || [];
      const pastElsewhere = spanSensors.includes(m.id);
      if (!v4Ready || (!pastAny && !pastElsewhere && !futRaw.length && !baseRaw.length)) { _v4Learning.push(m); return; }
      const histOnly = !futRaw.length && !baseRaw.length;
      const label = _iso(_bk(m, 'name'));
      const past = (byLead[_chartLead] || []).map(p => ({ x: _parseTs(p.ts), y: p.temp }));
      const fut = futRaw.map(p => ({ x: _parseTs(p.ts), y: p.temp }));
      S.push(_mkSeries({ id: 'v4:' + m.id, group: 'predicted', sub: 'plan', short: _t('series.engine_name', { engine: _engLabel('v4'), name: label }), label, color: 'plan', dash,
        width: 2.5, sensor: m.id, missVs: 'ind:' + m.id, kind: 'pred', disabledReason: v4Lock, note: why, histOnly, pastElsewhere, roughAfter,
        role: histOnly ? _t('series.v4_hist_role', { name: label }) : '' }, v4Ready ? [...past, ...fut] : []));
      if (histOnly) return;   // Issue #1430: no no-plan line (a forecast) for a sensor v4 has only past predictions for
      const base = baseRaw.map(p => ({ x: _parseTs(p.ts), y: p.temp }));
      S.push(_mkSeries({ id: 'base:' + m.id, group: 'predicted', sub: 'base', short: _t('series.no_plan', { name: label }), label, color: 'base', dash,
        width: 2, sensor: m.id, kind: 'pred', roughAfter,
        disabledReason: v4Lock, note: why || (base.length ? '' : _t('series.no_plan_note', { name: label })) }, v4Ready ? base : []));
    });

    // v4's line for the reading Climate Advisor uses (Issue #1400): the only line of a _ca-only model, and the one to
    // compare with today's (v3) line. It follows the sensor CA reads, so it is broken at every swap (v4.breaks._ca).
    if ((v4.sensors || []).includes('_ca')) {
      const caName = _t('series.climate_advisor_reading');
      const past = (((v4.past || {})._ca || {})[_chartLead] || []).map(p => ({ x: _parseTs(p.ts), y: p.temp }));
      const fut = ((v4.future || {})._ca || []).map(p => ({ x: _parseTs(p.ts), y: p.temp }));
      S.push(_mkSeries({ id: 'v4:_ca', group: 'predicted', sub: 'plan', short: _t('series.engine_name', { engine: _engLabel('v4'), name: caName }), label: caName, color: 'plan', dash: [],
        width: 2.5, sensor: '_ca', missVs: 'ind:_ca', kind: 'pred', disabledReason: v4Lock, note: why, breaks: caBreaks, roughAfter },
        v4Ready ? [...past, ...fut] : []));
      const base = ((v4.baseline || {})._ca || []).map(p => ({ x: _parseTs(p.ts), y: p.temp }));
      S.push(_mkSeries({ id: 'base:_ca', group: 'predicted', sub: 'base', short: _t('series.no_plan', { name: caName }), label: caName, color: 'base', dash: [],
        width: 2, sensor: '_ca', kind: 'pred', disabledReason: v4Lock, note: why, breaks: caBreaks, roughAfter }, v4Ready ? base : []));
    }

    // The radiator / underfloor model's line for the reading Climate Advisor uses (Issue #1775, phase 3): drawn while it is
    // the primary or comparison engine, from its own ``emitter`` block (the v4 block's shape, one line: _ca). Its own dash
    // so it reads apart from v4's when both are shown.
    const em = cd.emitter || {};
    const emReady = em.ready === true;
    if ((em.sensors || []).includes('_ca')) {
      const caName = _t('series.climate_advisor_reading');
      const past = (((em.past || {})._ca || {})[_chartLead] || []).map(p => ({ x: _parseTs(p.ts), y: p.temp }));
      const fut = ((em.future || {})._ca || []).map(p => ({ x: _parseTs(p.ts), y: p.temp }));
      S.push(_mkSeries({ id: 'emitter:_ca', group: 'predicted', sub: 'eplan', short: _t('series.engine_name', { engine: _engLabel('emitter'), name: caName }), label: caName, color: 'plan', dash: [9, 3, 2, 3],
        width: 2.5, sensor: '_ca', missVs: 'ind:_ca', kind: 'pred', breaks: caBreaks, roughAfter: em.hourly_until ? _parseTs(em.hourly_until) : null },
        emReady ? [...past, ...fut] : []));
    }

    // Outdoor chart: the sensor, the weather service, and v4's corrected forecast.
    const outPts = (cd.actual_outdoor || []).map(p => ({ x: _parseTs(p.time), y: p.temp }));
    // Issue #1459: a home with no outdoor sensor never has this line: no chip (noChip), never drawn (locked)
    const outLock = _capLock(cd, 'outdoor_sensor');
    S.push(_mkSeries({ id: 'out:sensor', group: 'outdoor', short: _t('series.out_sensor_short'), label: _t('series.out_sensor'), color: 'out', width: 2, chart: 'out', kind: 'actual',
      disabledReason: outLock, noChip: !!outLock }, outPts));
    const histSvc = state.map(e => ({ x: _parseTs(e.ts), y: e.pred_outdoor != null ? e.pred_outdoor : e.pred_outdoor_avg != null ? e.pred_outdoor_avg : null }))
      .filter(p => p.y != null && p.x <= nowMs);
    const futSvc = (cd.forecast_outdoor || []).map(p => ({ x: _parseTs(p.ts), y: p.temp })).filter(p => p.x > nowMs);
    S.push(_mkSeries({ id: 'out:service', group: 'outdoor', short: _t('series.out_service_short'), label: _t('series.out_service'), color: 'svc', dash: [2, 3], width: 2,
      chart: 'out', missVs: 'out:sensor', kind: 'pred' }, [...histSvc, ...futSvc]));
    const co = v4.corrected_outdoor || {};
    const corr = [...(co.past || []), ...(co.future || [])].map(p => ({ x: _parseTs(p.ts), y: p.temp }));
    S.push(_mkSeries({ id: 'out:corrected', group: 'outdoor', short: _t('series.out_corrected_short'), label: _t('series.out_corrected'), color: 'svc', width: 2.5,
      chart: 'out', missVs: 'out:sensor', kind: 'pred', disabledReason: v4Lock, note: why,
      roughAfter: v4.hourly_until ? _parseTs(v4.hourly_until) : null }, v4Ready ? corr : []));
    // Outdoor humidity / feels-like (Issue #1414): dashed, so they never read as the indoor lines of the same colour.
    S.push(_mkSeries({ id: 'out:humidity', group: 'outdoor', short: _t('series.out_humidity_short'), label: _t('series.humidity'), role: _t('series.out_humidity_role'),
      color: 'hum', dash: [8, 4], width: 1.5, chart: 'out', axis: 'yRight', unit: '%', kind: 'actual',
      emptyReason: _t('series.no_humidity'), disabledReason: _capLock(cd, 'humidity_outdoor') }, [...logPts('outdoor_humidity'), ...fcPts(cd.outdoor_humidity_forecast)]));
    S.push(_mkSeries({ id: 'out:feelslike', group: 'outdoor', short: _t('series.out_feels_short'), label: _t('series.feels'),
      role: _t('series.out_feels_role', { hi: hiF, lo: lowF }),
      color: 'feels', dash: [8, 3, 2, 3], width: 1.5, chart: 'out', kind: 'actual',
      emptyReason: _t('series.out_feels_empty', { hi: hiF, lo: lowF }) },
      [...logPts('outdoor_feelslike'), ...fcPts(cd.outdoor_feelslike_forecast)]));
    return S;
  }

  function _seriesById(id) { return _series.find(s => s.id === id) || null; }

  // ---- reading helpers ----
  function _valueAt(s, ms) {
    const pts = s.data;
    const n = pts.length;
    if (!n) return null;
    const tol = s.tol;
    if (ms < pts[0].x) return (pts[0].x - ms <= tol) ? pts[0].y : null;
    if (ms > pts[n - 1].x) return (ms - pts[n - 1].x <= tol && pts[n - 1].y != null) ? pts[n - 1].y : null;
    let lo = 0, hi = n - 1;
    while (lo < hi - 1) {
      const mid = (lo + hi) >> 1;
      if (pts[mid].x <= ms) lo = mid; else hi = mid;
    }
    const a = pts[lo], b = pts[hi];
    if (a.y == null || b.y == null) return null;       // inside a gap
    if (ms === a.x || b.x === a.x) return a.y;
    if (b.x - a.x > tol * 2) {
      const d0 = ms - a.x, d1 = b.x - ms;
      return Math.min(d0, d1) <= tol / 2 ? (d0 <= d1 ? a.y : b.y) : null;
    }
    return a.y + ((ms - a.x) / (b.x - a.x)) * (b.y - a.y);
  }

  // A past band row is the band in effect from its time until the next row: hold it flat and change at the next
  // row, never a slope between rows (a 30-minute Away recorded on one row drew a triangle, not a block).
  function _stepHeld(pts) {
    const sorted = pts.slice().sort((a, b) => a.x - b.x);
    const out = [];
    sorted.forEach((p, i) => {
      const prev = sorted[i - 1];
      if (prev && prev.y !== p.y) out.push({ x: p.x, y: prev.y });
      out.push(p);
    });
    return out;
  }

  function _fmt(v, digits) { return v == null ? '—' : _num(v, digits == null ? 1 : digits); }
  function _fmtSigned(v) { return (v > 0 ? '+' : v < 0 ? '−' : '') + _num(Math.abs(v), 1); }
  function _unitSym() { return unitSymbol(_lastChartData ? _lastChartData.unit : (_lastStatus ? _lastStatus.unit : null)); }

  // ---- the key (compact, grouped, independent toggles) ----
  function _swatch(s) {
    const color = 'var(--c-' + s.color + ')';
    const dash = (s.dash || []).join(' ');
    return '<svg class="key-sw" width="30" height="10" aria-hidden="true"><line x1="2" y1="5" x2="28" y2="5" stroke="' + color +
      '" stroke-width="' + Math.min(3, s.width) + '"' + (dash ? ' stroke-dasharray="' + dash + '"' : '') + ' stroke-linecap="round"/></svg>';
  }

  function _chip(id, inner, opts) {
    const o = opts || {};
    const on = _isOn(id) && !o.disabled;
    return '<button type="button" class="key-chip' + (on ? ' on' : '') + (o.noData ? ' no-data' : '') + '" data-series="' + escapeHtml(id) +
      '" aria-pressed="' + (on ? 'true' : 'false') + '"' + (o.disabled ? ' disabled' : '') +
      (o.title ? ' title="' + escapeHtml(o.title) + '"' : '') + (o.aria ? ' aria-label="' + escapeHtml(o.aria) + '"' : '') + '>' + inner + '</button>';
  }

  function _group(id, inner) {
    return '<div class="key-group" role="group" aria-label="' + escapeHtml(_t('group.' + id + '_aria')) + '"><span class="key-group-label">' + escapeHtml(_t('group.' + id)) + '</span>' +
      '<div class="key-chips">' + inner + '</div></div>';
  }

  const STRIP_ROWS = [
    // `short` is the label on the strip itself (the plot starts about 44 px from the edge); `label` names the key chip.
    // Both are catalog messages (strip.<id>.label / .short), filled in by _stripText() on every read.
    { id: 'heating', color: 'rgba(239,83,80,0.85)' },
    { id: 'cooling', color: 'rgba(66,165,250,0.85)' },
    { id: 'fan', color: 'rgba(38,166,154,0.85)' },
    { id: 'natvent', color: 'rgba(102,187,106,0.85)' },
    { id: 'windows', color: 'rgba(56,142,60,0.85)' },
    { id: 'windowsplan', color: 'rgba(156,204,101,0.9)' },
    // Chart-log context fields (Issue #1230 R2): rows without them draw nothing.
    { id: 'away', color: 'rgba(171,71,188,0.85)' },
    { id: 'override', color: 'rgba(255,112,67,0.9)' },
  ];
  function _stripText() {
    STRIP_ROWS.forEach(r => { r.label = _t('strip.' + r.id + '.label'); r.short = _t('strip.' + r.id + '.short'); });
  }

  function _stripOn(id) { return _isOn('strip:' + id); }

  // The comfort band applies to whichever sensor Climate Advisor was reading (chart_log band_sensor): say which.
  function _sensorLabel(sid) {
    const m = ((_lastChartData || {}).indoor_sensors || []).find(x => x.id === sid);
    // m.role_code is the backend's stable sensor role (thermostat | finer_sensor | bedroom_sensor | room_sensor | ca_reading)
    return m ? (m.role_code === 'bedroom_sensor' ? _t('band.sensor_sleep', { name: _iso(_bk(m, 'name')) }) : _iso(_bk(m, 'name'))) : null;
  }

  function _bandLabelAt(ms) {
    const log = ((_lastChartData || {}).state_log || []).filter(e => e.band_sensor);
    if (!log.length) return null;
    let best = null, bestD = Infinity;
    log.forEach(e => { const d = Math.abs(_parseTs(e.ts) - Math.min(ms, Date.now())); if (d < bestD) { bestD = d; best = e; } });
    return best && bestD < 3 * 3600000 ? _sensorLabel(best.band_sensor) : null;
  }

  function _bandLabelInView() {
    const w = _viewWindow();
    const names = [];
    ((_lastChartData || {}).state_log || []).forEach(e => {
      if (!e.band_sensor) return;
      const t = _parseTs(e.ts);
      if (t < w.min || t > w.max) return;
      const n = _sensorLabel(e.band_sensor);
      if (n && !names.includes(n)) names.push(n);
    });
    return names.length ? _t('band.named', { names: names.join(' / ') }) : _t('band.target');
  }

  // ---- what a chip would draw (0.9.6 Lane F, Issue #1459) ----
  //
  // Occupant view: a chip whose line has nothing in the current view says why, on hover (title) and for screen readers
  // (aria-label), in the faint no-data style: no data at all, or data only at other times ("scroll or change the
  // range"). Issue #1459: it is NOT disabled for that: it can still be switched on (say, feels-like ahead of a hot day)
  // and the choice is kept; it draws once there is something in view. Only a lock (_chipLock: the home cannot have the
  // line as set up) disables a chip. The test reads the datasets actually handed to Chart.js, the data that is drawn.
  function _ptsDraw(pts, win) {
    for (let i = 0; i < pts.length; i++) {
      const p = pts[i];
      if (p.y == null || isNaN(p.x)) continue;
      if (p.x >= win.min && p.x <= win.max) return true;
      const q = pts[i + 1];
      if (q && q.y != null && p.x < win.min && q.x > win.max) return true;   // one segment spans the whole view
    }
    return false;
  }
  function _ptsAny(pts) { return pts.some(p => p.y != null && !isNaN(p.x)); }
  function _chipDatasets(id) {
    const out = [];
    [_tempChart, _outChart].forEach(ch => { if (ch) ch.data.datasets.forEach(d => { if (d.caId === id) out.push(d); }); });
    return out;
  }
  const _notInView = () => _t('empty.not_in_view');
  // Issue #1459: why a chip is LOCKED (the home cannot have its line as set up), or ''. Only this disables a chip.
  function _chipLock(id, s) {
    if (s) return s.disabledReason || '';
    return id.startsWith('strip:') ? _stripLock(id.slice(6)) : '';
  }
  // Why a switchable chip's line has nothing in this view: '' = draws something; null = not known yet (no chart drawn
  // yet). Never a reason to disable the chip (Issue #1459).
  function _chipEmpty(id, s) {
    const win = _viewWindow();
    if (id.startsWith('strip:')) {
      const r = id.slice(6);
      if (r === 'events') {
        const ev = ((_lastChartData || {}).state_log || []).filter(e => e.event === 'override' || e.event === 'classification_change')
          .map(e => _parseTs(e.ts));
        if (ev.some(t => t >= win.min && t <= win.max)) return '';
        return ev.length ? _notInView() : _t('empty.events_none');
      }
      const segs = _stripSegs[r] || [];
      if (segs.some(g => g.b > win.min && g.a < win.max)) return '';
      const row = STRIP_ROWS.find(x => x.id === r);
      return segs.length ? _notInView() : _t('empty.strip_none', { row: r, name: row ? row.label.toLowerCase() : r });
    }
    if (id === 'ov:plan') {
      const steps = _planSteps(5 * 86400000).filter(p => p._ms > Date.now());
      const path = _planPath();
      if (steps.some(p => p._ms >= win.min && p._ms <= win.max) || _ptsDraw(path, win)) return '';
      return steps.length || path.length ? _t('empty.plan_outside')
        : (_timelineState === 'none' ? _t('empty.no_plan') : _t('empty.no_steps'));
    }
    if (!_tempChart && !_outChart) return null;
    const dss = _chipDatasets(id);
    if (dss.some(d => _ptsDraw(d.data || [], win))) return '';
    if (s && s.sub === 'plan') {
      // a v4 line whose past exists only for other look-aheads in this view
      const byLead = (((_lastChartData || {}).v4 || {}).past || {})[s.sensor] || {};
      const others = CHART_LEADS.filter(l => l !== _chartLead &&
        _ptsDraw((byLead[l] || []).map(p => ({ x: _parseTs(p.ts), y: p.temp })), win));
      if (others.length) return _t('empty.v4_other_leads', { lead: _leadW(_chartLead), others: _lst(others.map(_leadW), 'or') });
    }
    if (s && s.note) return s.note;   // not yet: v4 learning, no no-plan line yet, schedule estimate not needed (#1459)
    if (dss.some(d => _ptsAny(d.data || [])) || (s && s.pastElsewhere)) return _notInView();
    if (s && s.emptyReason) return s.emptyReason;   // humidity / feels-like: why there is nothing (Issue #1414)
    if (id === 'ov:band') return _t('empty.no_band');
    if (id === 'ov:target') return _t('empty.no_target');
    if (s && s.kind === 'actual') return _t('empty.no_readings', { name: s.label });
    return _t('empty.no_data');
  }

  // The past-lead row: the look-ahead buttons (Issue #1230 R2). Issue #1459: always choosable (locked only when v4 is
  // switched off: capabilities.v4_running=false); when the chosen look-ahead has nothing in view the row says "none in
  // this view" (0.9.6 Lane F: "in this view" vs "yet"). The payload's v4.past only holds the fetched window;
  // v4.past_span (every past prediction this zone has) tells the two apart. An older backend without it: "yet" only for
  // a live view.
  function _leadRowHtml(v4, ready, lock) {
    const win = _viewWindow();
    const pastPts = l => Object.values((v4 && v4.past) || {}).flatMap(byLead => ((byLead || {})[l] || []))
      .map(p => ({ x: _parseTs(p.ts), y: p.temp }));
    const leadInView = l => ready && _ptsDraw(pastPts(l), win);
    const anyInView = CHART_LEADS.some(leadInView);
    const leadTxt = _leadTxt;
    const leadHelp = _t('lead.help');
    const btns = '<div class="seg" role="group" aria-labelledby="chart-lead-label" aria-describedby="chart-lead-help">' +
      CHART_LEADS.map(l => {
        const has = leadInView(l);
        const on = l === _chartLead && !lock;
        return '<button type="button" class="seg-btn' + (on ? ' on' : '') + (has || lock ? '' : ' no-data') + '" data-lead="' + l +
          '" aria-pressed="' + (on ? 'true' : 'false') + '"' + (lock ? ' disabled' : '') +
          ' title="' + escapeHtml(lock || _t(has ? 'lead.btn_title' : 'lead.btn_title_none', { lead: _leadW(l) })) + '">' +
          escapeHtml(_t(has || lock ? 'lead.btn' : 'lead.btn_none', { lead: _leadW(l) })) + '</button>';
      }).join('') +
      '</div><span class="key-sub" id="chart-lead-help">' + escapeHtml(lock || _t('lead.subhelp')) + '</span>';
    let note = '';
    if (lock) {
      // locked: the help line already says why
    } else if (anyInView) {
      if (!leadInView(_chartLead)) {
        note = _t('lead.note_view', { lead: _leadW(_chartLead), others: _lst(CHART_LEADS.filter(leadInView).map(_leadW), 'or') });
        note = '<span class="key-sub" id="chart-lead-empty" data-lead-empty="view">' + escapeHtml(note) + '</span>';
      }
    } else {
      const span = v4 && v4.past_span;
      const loaded = ready && CHART_LEADS.some(l => pastPts(l).length > 0);
      const fmtDay = iso => _fmtT(iso, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
      let msg, state;
      if (span && span.first && span.last) {
        msg = _t('lead.none_span', { first: fmtDay(span.first), last: fmtDay(span.last) });
        state = 'view';
      } else if (loaded || (v4 && !('past_span' in v4) && _isHistoricalView)) {
        msg = _t('lead.none_view');
        state = 'view';
      } else {
        msg = _t('lead.none_yet');
        state = 'yet';
      }
      note = '<span class="key-sub" id="chart-lead-empty" data-lead-empty="' + state + '">' + escapeHtml(msg) + '</span>';
    }
    const inner = btns + note;
    return '<div class="key-row" id="chart-lead-row" title="' + escapeHtml(leadHelp) + '">' +
      '<span class="key-sub" id="chart-lead-label">' + escapeHtml(_t('lead.label')) + '</span>' + inner + '</div>';
  }

  function renderKey(cd, S) {
    const body = document.getElementById('chart-key-body');
    if (!body) return;
    const v4 = cd.v4 || null;
    const block = {};
    // blockOf: why a chip's line is empty in this view (it stays switchable); lockOf: why it is locked (Issue #1459)
    const blockOf = (id, s) => { if (!(id in block)) block[id] = _chipEmpty(id, s); return block[id]; };
    const lockOf = (id, s) => _chipLock(id, s);
    const sw = s => _swatch(s);
    const eng = _engines();
    // Issue #1430: a prediction chip's accessible name says what the line is and which role its engine has.
    const predAria = s => {
      const engine = s.id === 'schedule' ? null : s.id === 'v3' ? 'v3' : s.id.startsWith('emitter:') ? 'emitter' : 'v4';
      const what = _t(s.id === 'schedule' ? 'aria.what_schedule'
        : s.id === 'v3' ? 'aria.what_v3'
        : s.id.startsWith('emitter:') ? 'aria.what_emitter'
        : s.histOnly ? 'aria.what_hist'
        : s.sub === 'base' ? 'aria.what_base' : 'aria.what_plan');
      return engine ? _t('aria.pred_role', { label: s.label, what: what, role: _t('role.word.' + _roleOf(engine, eng)) })
        : _t('aria.pred', { label: s.label, what: what });
    };
    const chipFor = s => {
      const lock = lockOf(s.id, s);
      const why = lock || blockOf(s.id, s);
      return _chip(s.id, sw(s) + '<span>' + escapeHtml(s.label) + '</span>', {
        noData: why == null ? s.raw.length === 0 : !!why, disabled: !!lock, title: why || s.role || '',
        aria: why ? _t('aria.why', { label: s.group === 'predicted' ? predAria(s) : s.label, why: why }) : (s.group === 'predicted' ? predAria(s) : s.label),
      });
    };
    // an overlay or strip chip: the same rule, with the reason on hover and in its accessible name
    const ovChip = (id, inner, label, title) => {
      const lock = lockOf(id, null);
      const why = lock || blockOf(id, null);
      return _chip(id, inner, { noData: !!why, disabled: !!lock, title: why || title || '', aria: why ? _t('aria.why', { label: label, why: why }) : '' });
    };
    // Issue #1459: lines and strips this home can never have get no chip; one muted line per group says where to set
    // them up, so a missing chip is never a mystery.
    const notSetUp = (idAttr, items) => {
      const byWhy = {};
      items.forEach(([label, why]) => { (byWhy[why] = byWhy[why] || []).push(label); });
      const txt = Object.keys(byWhy).map(w => _t('notset.item', { labels: _lst(byWhy[w]), why: w })).join(' \u00b7 ');
      return txt ? '<span class="key-sub key-not-set-up" ' + idAttr + '>' + escapeHtml(txt) + '</span>' : '';
    };
    const ind = S.filter(s => s.group === 'indoor');
    const indoorHtml = ind.filter(s => s.id !== 'ind:_ca' || s.raw.length > 0).map(chipFor).join('');
    const v3 = S.find(s => s.id === 'v3');
    const sched = S.find(s => s.id === 'schedule');
    const plan = S.filter(s => s.sub === 'plan');
    const base = S.filter(s => s.sub === 'base');
    const shadowW = eng.shadow && eng.shadow !== 'none' ? _m('engines.shadow', { engine: _engLabel(eng.shadow) }) : _m('engines.none_shadow');
    // Issue #1934: page links carry the dashboard's ?v= (CAPage), so the next page loads its files with the same version
    const pageUrl = (p) => (window.CAPage ? window.CAPage.url(p) : p);
    const settingsLink = '<a href="' + escapeHtml(pageUrl('new_dashboard.html#settings')) + '">' + escapeHtml(_t('engines.settings_link')) + '</a>';
    const scoresLink = '<a href="' + escapeHtml(pageUrl('prediction_accuracy.html')) + '">' + escapeHtml(_t('engines.scores_link')) + '</a>';
    let predHtml = '<div class="key-row" id="chart-main-model"><span class="key-sub">' + escapeHtml(_t('engines.label')) + '</span><span>' +
      _tH('engines.line', { primary: _engLabel(eng.primary), comparison: shadowW }, { link: settingsLink }) +
      (eng.text ? ' ' + escapeHtml(_bk(eng, 'text')) + '.' : '') + ' ' + _tH('engines.scores', {}, { link: scoresLink }) + '</span></div>';
    const ready = !!(v4 && v4.ready);
    // Issue #1430: the prediction rows are grouped by ROLE, in the order Settings gives: the main engine's block first
    // ("Main · <engine>"), then the comparison engine's ("Comparison · <engine>"), then any engine that is neither
    // (its lines start off but stay in the key). The lines themselves (ids, colours, dashes) do not depend on this.
    const row = (label, chips) => chips ? '<div class="key-row"><span class="key-sub">' + escapeHtml(label) + '</span>' + chips + '</div>' : '';
    const engineRows = {};
    engineRows.v3 = row(_t('row.prediction'), chipFor(v3));
    let v4Rows = '';
    if (plan.length) {
      v4Rows += row(_t('row.forecast_plan'), plan.filter(s => !s.histOnly).map(chipFor).join(''));
      v4Rows += row(_t('row.forecast_base'), base.map(chipFor).join(''));
      v4Rows += row(_t('row.past_only'), plan.filter(s => s.histOnly).map(chipFor).join(''));
      v4Rows += _leadRowHtml(v4, ready, _capLock(cd, 'v4_running'));
    }
    // One muted line for the sensors v4 has nothing for yet (no chips for them: they would draw nothing).
    const v4Off = (eng.engines || []).some(x => x.id === 'v4' && !x.running) || !!_capLock(cd, 'v4_running');
    if (_v4Learning.length || (!ready && _shown('v4'))) {
      // the sensor's role when it says which one ("thermostat", "bedroom sensor"), else its name
      const KNOWN = ['thermostat', 'bedroom_sensor', 'finer_sensor'];
      const names = [...new Set(_v4Learning.map(m => KNOWN.includes(m.role_code) ? _bk(m, 'role') : _bk(m, 'name')))];
      // v4.reason says why there is nothing at all: switched off, a failed read (back on the next refresh), or learning
      const reason = (v4 && v4.reason) || '';
      const text = !ready && (v4Off || reason === 'not_running') ? _t('series.why_v4_off')
        : !ready && reason === 'error' ? _t('learn.error')
        : names.length ? _t('learn.still', { names: _lst(names.map(_iso)) }) : _t('learn.still_house');
      const title = _t('learn.title', { names: _lst(_v4Learning.map(m => m.role ? _t('learn.item_role', { name: _iso(_bk(m, 'name')), role: _bk(m, 'role') }) : _iso(_bk(m, 'name')))) });
      v4Rows += '<div class="key-row key-learning" id="chart-v4-learning"' + (_v4Learning.length ? ' title="' + escapeHtml(title) + '"' : '') +
        '><span class="key-sub">' + escapeHtml(text) + '</span></div>';
    }
    engineRows.v4 = v4Rows;
    // The radiator / underfloor model (Issue #1775, phase 3): its one line, and the look-ahead row when v4 shows none.
    const emitterS = S.filter(s => s.sub === 'eplan');
    if (emitterS.length) {
      engineRows.emitter = row(_t('row.forecast_plan'), emitterS.map(chipFor).join('')) +
        (plan.length ? '' : _leadRowHtml(cd.emitter || null, !!(cd.emitter && cd.emitter.ready), ''));
    }
    const ROLE_HEAD = { primary: [' id="chart-role-main"'], shadow: [' id="chart-role-comparison"'], other: [''] };
    const order = [eng.primary, eng.shadow].concat(['v3', 'v4', 'emitter']).filter((x, i, a) => x in engineRows && a.indexOf(x) === i);
    order.forEach(engine => {
      const role = _roleOf(engine, eng);
      // the schedule estimate is the main line while the main engine is still learning: it sits in the Main block
      const extra = role === 'primary' && sched && sched.raw.length > 0 ? row(_t('row.while_learning'), chipFor(sched)) : '';
      const inner = engineRows[engine] + extra;
      if (!inner) return;
      const h = ROLE_HEAD[role];
      predHtml += '<div class="key-role"' + h[0] + ' data-engine="' + escapeHtml(engine) +
        '" data-role="' + role + '" role="group" aria-label="' + escapeHtml(_t('role.aria_line', { head: _t('role.aria.' + role), engine: _engLabel(engine) })) + '"><span class="key-role-label">' +
        escapeHtml(_t('role.line', { head: _t('role.head.' + role), engine: _engLabel(engine) })) + '</span>' + inner + '</div>';
    });
    const outS = S.filter(s => s.group === 'outdoor');
    const outHtml = outS.filter(s => !s.noChip).map(chipFor).join('') +
      notSetUp('id="chart-out-not-set-up"', outS.filter(s => s.noChip).map(s => [s.short, s.disabledReason]));
    const ovSw = (color, dash, w) => '<svg class="key-sw" width="30" height="10" aria-hidden="true"><line x1="2" y1="5" x2="28" y2="5" stroke="' + color + '" stroke-width="' + w + '"' + (dash ? ' stroke-dasharray="' + dash + '"' : '') + ' stroke-linecap="round"/></svg>';
    const bandLabel = _bandLabelInView();
    const overlays =
      ovChip('ov:band', '<svg class="key-sw" width="30" height="10" aria-hidden="true"><rect x="2" y="1" width="26" height="8" rx="2" fill="var(--c-band)" stroke="var(--c-bandline)" stroke-dasharray="3 2"/></svg><span>' + escapeHtml(bandLabel) + '</span>', bandLabel) +
      ovChip('ov:target', ovSw('var(--c-target)', '', 3) + '<span>' + escapeHtml(_t('ov.target')) + '</span>', _t('ov.target')) +
      ovChip('ov:plan', '<svg class="key-sw" width="30" height="10" aria-hidden="true"><circle cx="8" cy="5" r="3.5" fill="var(--c-plan)"/><path d="M22 0 L27 5 L22 10 L17 5 Z" fill="var(--c-target)" stroke="var(--c-ink)" stroke-width="1"/></svg><span>' + escapeHtml(_t('ov.plan')) + '</span>',
        _t('ov.plan'), _t('ov.plan_title'));
    const stripChips = STRIP_ROWS.filter(r => !_stripLock(r.id)).map(r => ovChip('strip:' + r.id,
      '<svg class="key-sw" width="14" height="10" aria-hidden="true"><rect x="1" y="1" width="12" height="8" rx="2" fill="' + r.color + '"/></svg><span>' + escapeHtml(r.label) + '</span>', r.label)).join('') +
      ovChip('strip:events', '<svg class="key-sw" width="14" height="10" aria-hidden="true"><line x1="7" y1="0" x2="7" y2="10" stroke="#f44336" stroke-width="1.5" stroke-dasharray="3 2"/></svg><span>' + escapeHtml(_t('ov.events')) + '</span>', _t('ov.events')) +
      notSetUp('id="chart-strips-not-set-up"', STRIP_ROWS.filter(r => _stripLock(r.id)).map(r => [r.label, _stripLock(r.id)]));
    body.innerHTML =
      _group('indoor', indoorHtml) +
      _group('predicted', predHtml) +
      _group('outdoor', outHtml) +
      _group('overlays', overlays) +
      _group('activity', stripChips);

    const note = document.getElementById('chart-v4-note');
    if (note) {
      const show = !!eng.fallback && !!eng.text;
      // Issue #1529: several unusable refits in a row while the learned model stays in use: say so, and which model
      const stale = !show && !!eng.notice;
      note.hidden = !(show || stale);
      if (show) {
        note.textContent = _bk(eng, 'text') + (eng.control && eng.control.text ? ' ' + _bk(eng.control, 'text') : '');
        note.setAttribute('data-engine-state', eng.fitting ? 'fitting' : 'learning');
      } else if (stale) {
        note.textContent = _t('engines.notice', { notice: _bk(eng, 'notice') });
        note.setAttribute('data-engine-state', 'stale');
      }
    }
    // The one-line summary of what is drawn (shown while the key is folded): the lines on, then the overlays on.
    // (an on line with nothing in view draws nothing, so it is not listed; a locked one is never drawn)
    _keyShown = _byRole(S).filter(s => _isOn(s.id) && !s.disabledReason && !blockOf(s.id, s) && s.raw.length > 0).map(s => s.short)
      .concat([...body.querySelectorAll('[data-series^="ov:"][aria-pressed="true"]:not(.no-data)')].map(b => b.textContent.trim()));
    _renderKeySummary();
  }

  let _keyShown = [];
  function _renderKeySummary() {
    const key = document.getElementById('chart-key');
    const sum = key && key.querySelector('summary');
    if (!sum) return;
    const n = _keyShown.length;
    const text = key.open ? _t('key.lines') : _t('key.showing', { lines: n ? _keyShown.join(' · ') : _t('key.nothing') });
    sum.setAttribute('aria-expanded', key.open ? 'true' : 'false');
    sum.title = key.open ? _t('key.hide_title') : _t('key.show_title');
    sum.innerHTML = '<span class="key-sum-text">' + escapeHtml(text) + '</span> <span id="chart-key-count">' + escapeHtml(_t(key.open ? 'key.count_open' : 'key.count', { n: n })) + '</span>' +
      '<span class="key-sum-act" aria-hidden="true">' + _flipGlyph(escapeHtml(_t(key.open ? 'key.hide' : 'key.edit'))) + '</span>';
  }

  // ---- drawing ----
  let _stripHasData = {};
  let _stripSegs = {};

  function _spanMs(w) { return w.max - w.min; }

  function _xTick(ms) {
    const w = _viewWindow();
    const span = _spanMs(w);
    if (span <= 36 * 3600000) return _clock(ms);
    // (ticks rarely fall on a whole hour: the hour alone would read up to an hour early)
    if (span <= 8 * 86400000) return _fmtT(ms, { weekday: 'short' }) + ' ' + _clock(ms);
    return _fmtT(ms, { month: 'short', day: 'numeric' });
  }

  function _xScaleOptions(win, showTicks, gridColor, textColor) {
    return {
      type: 'linear', min: win.min, max: win.max,
      grid: { color: gridColor },
      ticks: { color: textColor, maxTicksLimit: 8, display: showTicks, callback: _xTick },
    };
  }

  function _baseOptions(win, opts) {
    return {
      responsive: true, maintainAspectRatio: false, animation: false,
      layout: { padding: { 'right': opts.padRight || 0, top: opts.padTop || 0 } }, // Chart.js pads canvas sides physically (the stack is always ltr)
      elements: { point: { hoverRadius: 0 } },
      interaction: { mode: 'index', intersect: false },
      plugins: {
        // Direction: the time axis runs left to right in every language (the usual choice for charts in right-to-left
        // apps; the axes, the NOW line and the plan markers keep their pixel positions). Chart.js's own legend and
        // tooltip are off (the key and the readout are HTML and follow the page direction); the rtl flags are set so
        // they would lay out correctly if one is ever switched on.
        legend: { display: false, rtl: _isRtl(), textDirection: _isRtl() ? 'rtl' : 'ltr' },
        tooltip: { enabled: false, rtl: _isRtl(), textDirection: _isRtl() ? 'rtl' : 'ltr' },
        zoom: {
          zoom: {
            drag: { enabled: true, backgroundColor: 'rgba(33,150,243,0.12)' },
            pinch: { enabled: true },
            mode: 'x',
            onZoomComplete({ chart }) { _onZoomed(chart); },
          },
          pan: { enabled: false },
        },
      },
      scales: opts.scales,
    };
  }

  // Shared plugin: shaded future and the NOW line on both charts; event markers and the "Now" label on the indoor one.
  function _annotationPlugin(isIndoor, log) {
    return {
      id: 'caAnnotations',
      beforeDatasetsDraw(chart) {
        const xs = chart.scales.x, ys = chart.scales.y;
        if (!xs || !ys) return;
        const x0 = Math.max(xs.left, xs.getPixelForValue(Date.now()));
        if (x0 >= xs.right) return;
        const ctx = chart.ctx;
        ctx.save();
        ctx.fillStyle = 'rgba(128,128,128,0.07)';
        ctx.fillRect(x0, ys.top, xs.right - x0, ys.bottom - ys.top);
        ctx.restore();
      },
      afterDraw(chart) {
        const ctx = chart.ctx, xs = chart.scales.x, ys = chart.scales.y;
        if (!xs || !ys) return;
        const textColor = _cssVar('--text-secondary');
        const nowX = xs.getPixelForValue(Date.now());
        if (nowX >= xs.left && nowX <= xs.right) {
          ctx.save();
          ctx.strokeStyle = 'rgba(128,128,128,0.6)';
          ctx.lineWidth = 1.5;
          ctx.setLineDash([4, 4]);
          ctx.beginPath(); ctx.moveTo(nowX, ys.top); ctx.lineTo(nowX, ys.bottom); ctx.stroke();
          ctx.setLineDash([]);
          if (isIndoor) {
            ctx.fillStyle = textColor; ctx.font = '10px sans-serif'; ctx.textAlign = 'center'; ctx.direction = _isRtl() ? 'rtl' : 'ltr';
            ctx.fillText(_t('draw.now'), nowX, ys.top - 4);
          }
          ctx.restore();
        }
        if (isIndoor) _drawPlanMarkers(ctx, xs, ys);
        if (isIndoor) _drawRestartLabels(chart, ctx, xs, ys);
        if (!isIndoor || !_stripOn('events')) return;
        log.forEach(e => {
          if (!e.event || !['override', 'classification_change'].includes(e.event)) return;
          const evtX = xs.getPixelForValue(_parseTs(e.ts));
          if (evtX < xs.left || evtX > xs.right) return;
          const color = e.event === 'override' ? '#f44336' : '#9e9e9e';
          ctx.save();
          ctx.strokeStyle = color; ctx.lineWidth = 1.5; ctx.setLineDash([4, 3]);
          ctx.beginPath(); ctx.moveTo(evtX, ys.top); ctx.lineTo(evtX, ys.bottom); ctx.stroke();
          ctx.setLineDash([]);
          ctx.fillStyle = color; ctx.font = '9px sans-serif'; ctx.textAlign = 'center'; ctx.direction = _isRtl() ? 'rtl' : 'ltr';
          ctx.fillText(_t(e.event === 'classification_change' ? 'draw.classify' : 'draw.override'), evtX, ys.top + 10);
          ctx.restore();
        });
      },
    };
  }

  // Issue #1985: each restart line says what it is, at the start of its last stretch in view.
  function _drawRestartLabels(chart, ctx, xs, ys) {
    chart.data.datasets.filter(d => /^restart_/.test(d.caPart || '') && !d.hidden).forEach(d => {
      let from = null, to = null, y = null;
      d.data.forEach((p, i) => {
        if (p.y == null || p.x > xs.max) return;
        if (from == null || (d.data[i - 1] && d.data[i - 1].y == null)) from = p.x;
        to = p.x; y = p.y;
      });
      if (from == null) return;
      const x0 = Math.max(xs.left, xs.getPixelForValue(from)) + 4;
      ctx.save();
      ctx.font = '10px sans-serif'; ctx.textAlign = 'left'; ctx.fillStyle = _cssVar('--text-secondary');
      if (xs.getPixelForValue(to) - x0 >= ctx.measureText(d.label).width) {
        ctx.fillText(d.label, x0, ys.getPixelForValue(y) + (d.caPart === 'restart_low' ? -5 : 12));
      }
      ctx.restore();
    });
  }

  function _isolated(pts, i) {
    const p = pts && pts[i];
    if (!p || p.y == null) return false;
    const a = pts[i - 1], b = pts[i + 1];
    return (!a || a.y == null) && (!b || b.y == null);
  }

  function _dsFor(s) {
    const color = _cssVar('--c-' + s.color);
    return {
      caId: s.id,
      label: s.id.startsWith('v4:') || s.id === 'v3' ? _t('series.engine_name', { engine: _engLabel(s.id.slice(0, 2)), name: s.label }) : s.id.startsWith('emitter:') ? _t('series.engine_name', { engine: _engLabel('emitter'), name: s.label }) : s.id.startsWith('base:') ? _t('series.no_plan', { name: s.label }) : s.label,
      type: 'line', data: s.data,
      borderColor: color, backgroundColor: 'transparent',
      borderWidth: s.width, borderDash: s.dash, borderCapStyle: s.dash.length && s.dash[0] <= 2 ? 'round' : 'butt',
      // a lone point between gaps (e.g. one daily mean in view) has no segment: draw it as a dot so it is visible
      pointRadius: c => _isolated(c.dataset.data, c.dataIndex) ? 2.5 : 0, pointStyle: 'circle', pointBackgroundColor: color,
      pointBorderWidth: 0, tension: 0.2, spanGaps: false, yAxisID: s.axis || 'y',
      hidden: !_isOn(s.id) || !!s.disabledReason || s.raw.length === 0,
      order: s.kind === 'actual' ? 3 : 2,
      // Issue #1483: past the real hourly forecast the line is fainter (a solid line also dashed): rougher, as said
      segment: s.roughAfter ? {
        borderColor: c => c.p0.parsed.x >= s.roughAfter ? _fade(color, 0.45) : undefined,
        borderDash: c => c.p0.parsed.x >= s.roughAfter ? (s.dash.length ? s.dash : [6, 4]) : undefined,
      } : undefined,
    };
  }

  function drawChart(chartData) {
    if (!chartData) return;
    _stripText();   // the strip names are catalog messages: read them in the language now in force
    _lastChartData = chartData;
    _ensurePrefs();
    const canvas = document.getElementById('temp-chart');
    const outCanvas = document.getElementById('out-chart');
    if (!canvas || !outCanvas) return;
    if (_tempChart) { _tempChart.destroy(); _tempChart = null; }
    if (_outChart) { _outChart.destroy(); _outChart = null; }

    const S = _buildSeries(chartData);
    _series = S;
    _stripSegs = _stripSegments(chartData);
    _stripHasData = {};
    STRIP_ROWS.forEach(r => { _stripHasData[r.id] = (_stripSegs[r.id] || []).length > 0; });
    renderKey(chartData, S);

    const win = _viewWindow();
    const gridColor = _cssVar('--chart-grid');
    const textColor = _cssVar('--text-secondary');
    const log = chartData.state_log || [];
    const nowMs = Date.now();

    // ---- indoor chart datasets ----
    const datasets = S.filter(s => s.chart === 'in').map(_dsFor);

    // Target band (Issue #514: past from the immutable per-cycle snapshot, future from the live schedule)
    const bandOn = _isOn('ov:band');
    // Issue #1406: a row carrying hold_lower/hold_upper is drawn as that hold (a past time-of-use bank as what the
    // thermostat held, the same band the live chart drew); older rows and ordinary rows keep lower/upper.
    const _histHold = e => e.hold_lower != null && e.hold_upper != null;
    const histBandUpper = log.map(e => ({ x: _parseTs(e.ts), y: e.band_off ? null : _histHold(e) ? e.hold_upper : e.upper, off: !!e.band_off })).filter(p => (p.y != null || p.off) && p.x <= nowMs);
    const histBandLower = log.map(e => ({ x: _parseTs(e.ts), y: e.band_off ? null : _histHold(e) ? e.hold_lower : e.lower, off: !!e.band_off })).filter(p => (p.y != null || p.off) && p.x <= nowMs);
    const futBandUpper = (chartData.target_band || []).map(e => ({ x: _parseTs(e.ts), y: e.upper })).filter(p => p.x > nowMs);
    const futBandLower = (chartData.target_band || []).map(e => ({ x: _parseTs(e.ts), y: e.lower })).filter(p => p.x > nowMs);
    // Issue #1985: with every thermostat completely off no band is kept: null points break the line (and its fill), in the
    // past rows and from now until the next hour that has one (an arrival).
    if (chartData.band_off) { histBandUpper.push({ x: nowMs, y: null }); histBandLower.push({ x: nowMs, y: null }); }
    const bandUpper = [..._stepHeld(histBandUpper), ...futBandUpper].sort((a, b) => a.x - b.x);
    const bandLower = [..._stepHeld(histBandLower), ...futBandLower].sort((a, b) => a.x - b.x);
    if (bandUpper.length > 0 || bandLower.length > 0) {
      // Issue #1544: the edge this zone cannot serve (no cooling equipment, a lockout, the season) is advice, not a
      // promise: drawn sparser, and the band's name says which edge and why.
      const adv = chartData.band_advisory || null;
      const advUpper = !!(adv && adv.family === 'cool');
      const advLower = !!(adv && adv.family === 'heat');
      datasets.push({ caId: 'ov:band', caPart: 'upper', label: _t('ds.band'), type: 'line', data: bandUpper, borderColor: _cssVar('--c-bandline'), borderWidth: 1,
        borderDash: advUpper ? [1, 6] : [3, 3], backgroundColor: _cssVar('--c-band'), fill: '+1', pointRadius: 0, tension: 0, yAxisID: 'y', hidden: !bandOn, order: 5 });
      datasets.push({ caId: 'ov:band', caPart: 'lower', label: '_target_band_lower', type: 'line', data: bandLower, borderColor: _cssVar('--c-bandline'), borderWidth: 1,
        borderDash: advLower ? [1, 6] : [3, 3], backgroundColor: 'transparent', fill: false, pointRadius: 0, tension: 0, yAxisID: 'y', hidden: !bandOn, order: 6 });
      if (adv) datasets[datasets.length - 2].label = _t('ds.band_advisory', { family: adv.family, reason: adv.reason });
    }

    // Issue #1985: off, but started again past a safe temperature: a line at each such temperature where there is no band
    // (past rows carry theirs; from now to the next hour with a band, an arrival, or the end of the view).
    const restartNow = chartData.band_off ? chartData.restart_limits || {} : {};
    const restartEnd = futBandUpper.length ? Math.min(...futBandUpper.map(p => p.x)) : Math.max(win.max, nowMs);
    [['restart_low', 'hold_lower', 'lower'], ['restart_high', 'hold_upper', 'upper']].forEach(([part, key, side]) => {
      const pts = log.map(e => ({ x: _parseTs(e.ts), y: e.band_off && e[key] != null ? e[key] : null })).filter(p => p.x <= nowMs);
      if (restartNow[side] != null) pts.push({ x: nowMs, y: restartNow[side] }, { x: restartEnd, y: restartNow[side] });
      if (!pts.some(p => p.y != null)) return;
      datasets.push({ caId: 'ov:band', caPart: part, label: _t('ds.' + part), type: 'line', data: _stepHeld(pts), borderColor: _cssVar('--text-secondary'), borderWidth: 1.5,
        borderDash: [8, 5], backgroundColor: 'transparent', fill: false, pointRadius: 0, tension: 0, spanGaps: false, yAxisID: 'y', hidden: !bandOn, order: 5 });
    });

    // The plan path (R3 timeline): where the house is predicted to go under the plan, from NOW on.
    const planPathPts = _planPath();
    if (planPathPts.length) {
      datasets.push({ caId: 'ov:plan', label: _t('ds.plan_path'), type: 'line', data: planPathPts, borderColor: _cssVar('--c-plan'), borderWidth: 3,
        borderDash: [1, 5], borderCapStyle: 'round', pointRadius: 0, tension: 0.2, spanGaps: false, yAxisID: 'y', hidden: !_isOn('ov:plan'), order: 1 });
    }

    // The unified effective target line (Phase 3c): past from effective_target_history, future from the forecast;
    // null-target points stay in the series so a stretch with no target is a gap, never a bridged line (Issue #800).
    const histEffTarget = (chartData.effective_target_history || []).map(e => ({ x: _parseTs(e.ts), y: e.target })).filter(p => p.x <= nowMs);
    const futEffTarget = (chartData.effective_target_forecast || []).map(e => ({ x: _parseTs(e.ts), y: e.target })).filter(p => p.x > nowMs);
    const mergedEffTarget = [...histEffTarget, ...futEffTarget].sort((a, b) => a.x - b.x);
    const targetModeTimeline = [
      ...log.map(e => ({ x: _parseTs(e.ts), mode: _normalizeTargetMode(e.hvac) })),
      ...(chartData.predicted_activity || []).map(e => ({ x: _parseTs(e.ts), mode: _normalizeTargetMode(e.hvac_mode) })),
    ].sort((a, b) => a.x - b.x);
    function _targetModeAt(xMs) {
      let mode = null;
      for (const entry of targetModeTimeline) { if (entry.x > xMs) break; mode = entry.mode; }
      return mode;
    }
    const setpointVisible = _isOn('ov:target');
    datasets.push({
      caId: 'ov:target', label: _t('ov.target'), type: 'line', data: mergedEffTarget, borderColor: _cssVar('--c-target'),
      segment: { borderColor: (segCtx) => _targetModeColor(_targetModeAt(segCtx.p1.parsed.x)) },
      borderWidth: 4, pointRadius: 0, tension: 0, spanGaps: false, yAxisID: 'y',
      hidden: !setpointVisible || !mergedEffTarget.some(p => p.y != null), order: 8,
    });
    // Issue #1194 (d): while the remote-sensor outer loop holds an offset, "Target" is the room's comfort target and
    // this dashed line is what the thermostat was COMMANDED to (target + offset). Absent when no offset ever applied.
    const commandedPts = (chartData.commanded_setpoint_history || [])
      .map(e => ({ x: _parseTs(e.ts), y: e.target }))
      .filter(p => p.x <= nowMs);
    const _hasCommanded = commandedPts.some(p => p.y != null);
    const _cmdLegend = document.getElementById('legend-thermostat-set');
    if (_cmdLegend) _cmdLegend.style.display = _hasCommanded ? '' : 'none';
    if (_hasCommanded) {
      datasets.push({
        caId: 'ov:target', label: _t('ov.thermostat_set'), type: 'line', data: commandedPts, borderColor: _cssVar('--c-target'),
        borderWidth: 2, borderDash: [6, 4], pointRadius: 0, tension: 0, spanGaps: false, yAxisID: 'y', hidden: !setpointVisible, order: 8,
      });
    }

    // The right % axis: always RIGHT_PX wide on both charts (so their plot areas line up), its labels shown only
    // while a humidity line on that chart is drawn (Issue #1414). It reads the dataset's live `hidden`, so a toggle
    // (toggleSeries -> update) shows or blanks the labels without a rebuild. Fixed 0-100% (Issue #1463, owner decision):
    // relative humidity reads on one scale on both charts, so a 2-point change is drawn as the small change it is
    // instead of being stretched to the full chart height by an auto-fitted axis.
    const rightAxis = lim => ({ position: 'right', display: true, min: 0, max: 100, grid: { display: false }, border: { display: false },
      ticks: { color: textColor, maxTicksLimit: lim, callback(v) { return this.chart.data.datasets.some(d => d.yAxisID === 'yRight' && !d.hidden) ? _numPlain(v) + '%' : ''; } },
      afterFit(sc) { sc.width = RIGHT_PX; } });
    const indoorScales = {
      x: _xScaleOptions(win, false, gridColor, textColor),
      y: { position: 'left', grid: { color: gridColor }, ticks: { color: textColor, callback: v => _numPlain(v) + '°' }, afterFit(sc) { sc.width = OUT_PX; } },
      yRight: rightAxis(11),
    };
    try {
      _tempChart = new Chart(canvas, {
        type: 'line', data: { datasets },
        options: _baseOptions(win, { scales: indoorScales, padTop: 14 }),
        plugins: [_annotationPlugin(true, log)],
      });
    } catch (err) {
      console.error('Chart init failed:', err);
      _tempChart = null;
    }

    // ---- outdoor chart ----
    const outDatasets = S.filter(s => s.chart === 'out').map(_dsFor);
    const outScales = {
      x: _xScaleOptions(win, true, gridColor, textColor),
      y: { position: 'left', grid: { color: gridColor }, ticks: { color: textColor, maxTicksLimit: 4, callback: v => _numPlain(v) + '°' }, afterFit(sc) { sc.width = OUT_PX; } },
      yRight: rightAxis(4),   // takes the RIGHT_PX gutter the old right padding held: the plot areas stay aligned
    };
    try {
      _outChart = new Chart(outCanvas, {
        type: 'line', data: { datasets: outDatasets },
        options: _baseOptions(win, { scales: outScales }),
        plugins: [_annotationPlugin(false, log)],
      });
    } catch (err) {
      console.error('Outdoor chart init failed:', err);
      _outChart = null;
    }

    const title = document.getElementById('chart-title');
    if (title) title.textContent = _t('chart.title', { unit: _unitSym() });
    const hasAnything = S.some(s => s.raw.length > 0);
    const empty = document.getElementById('chart-empty');
    if (empty) empty.hidden = hasAnything;
    drawStrips();
    renderKey(chartData, S);   // again, now that the datasets exist: a chip with nothing to draw in view is disabled
    _applyTableView();
    _refreshReadout();
  }

  // Both charts always show the same time span.
  function _applyWindow() {
    const win = _viewWindow();
    [_tempChart, _outChart].forEach(ch => {
      if (!ch) return;
      ch.options.scales.x.min = win.min;
      ch.options.scales.x.max = win.max;
      ch.update('none');
    });
    drawStrips();
    if (_lastChartData) renderKey(_lastChartData, _series);   // which chips can draw depends on the view
    _applyTableView();
    _refreshReadout();
  }

  function _onZoomed(chart) {
    const xs = chart.scales.x;
    _zoomWin = { min: xs.min, max: xs.max };
    _chartZoomed = true;
    const btn = document.getElementById('chart-zoom-reset');
    if (btn) btn.classList.add('visible');
    _applyWindow();
  }

  function resetChartZoom() {
    [_tempChart, _outChart].forEach(ch => { if (ch) { try { ch.resetZoom('none'); } catch (_e) { /* not zoomed */ } } });
    _zoomWin = null;
    _chartZoomed = false;
    const btn = document.getElementById('chart-zoom-reset');
    if (btn) btn.classList.remove('visible');
    _applyWindow();
  }

  // ---- activity strips ----
  function _hvacOf(e) { return (e.hvac || '').toLowerCase(); }

  // Issue #1436: solid = what happened (the chart log), faded = what the plan expects (the operation timeline's
  // `strips`, timeline_surfaces.strip_spans: window periods, nat-vent sessions, predicted runs, the setback and the
  // override the plan holds). Nothing right of NOW comes from chart_data.predicted_activity any more: that older
  // hour-by-hour predictor ignored the plan's close time and drew Nat-vent and Win plan all night.
  function _stripSegments(cd) {
    const log = (cd.state_log || []).slice().sort((a, b) => _parseTs(a.ts) - _parseTs(b.ts));
    const tests = {
      heating: e => _hvacOf(e) === 'heating',
      cooling: e => _hvacOf(e) === 'cooling',
      fan: e => e.fan_running === true || _hvacOf(e) === 'fan' || (e.fan_running === undefined && e.nat_vent_active === undefined && !!e.fan),
      natvent: e => !!e.nat_vent_active,
      windows: e => !!e.windows_open,
      // what the plan said at the time (windows_planned, #1436); older rows only have the classifier's live flag
      windowsplan: e => (typeof e.windows_planned === 'boolean' ? e.windows_planned : !!e.windows_recommended),
      away: e => e.occupancy === 'away' || e.occupancy === 'vacation',
      override: e => e.override === true,
    };
    const now = Date.now();
    const plan = (_timelineState === 'ok' && _timeline && Array.isArray(_timeline.strips)) ? _timeline.strips : [];
    const out = {};
    STRIP_ROWS.forEach(r => {
      const segs = [];
      const push = (a, b, future, step) => {
        if (!(b > a)) return;
        const last = segs[segs.length - 1];
        if (!future && last && !last.future && a <= last.b + 1) last.b = Math.max(last.b, b);
        else segs.push({ a, b, future, step: step || null });
      };
      // The past: a row's state holds from its time until the next row (rows are written at every change and every
      // 30 minutes, Issue #1425), never centred on the poll, and never beyond NOW (the last row holds up to 30 min).
      log.forEach((e, i) => {
        if (!tests[r.id](e)) return;
        const ts = _parseTs(e.ts);
        if (isNaN(ts) || ts >= now) return;
        const next = i < log.length - 1 ? _parseTs(log[i + 1].ts) : ts + 1800000;
        push(ts, Math.min(next, now), false);
      });
      // The plan, right of NOW: one segment per plan span, carrying the step its hover names.
      plan.forEach(sp => {
        if (!sp || sp.row !== r.id) return;
        const a = Math.max(_parseTs(sp.start), now), b = _parseTs(sp.end);
        if (isNaN(a) || isNaN(b)) return;
        // A run's bar is its expected minutes (owner decision); its hover covers the whole run window.
        const wa = sp.window_start ? _parseTs(sp.window_start) : NaN, wb = sp.window_end ? _parseTs(sp.window_end) : NaN;
        push(a, b, true, { text: _bk(sp, 'text'), short: _bk(sp, 'text_short') || _bk(sp, 'text'), kind: sp.kind || '',
          at: sp.step_ts ? _parseTs(sp.step_ts) : null, actor: sp.actor || 'ca', confidence: sp.confidence || 'ok',
          winA: isNaN(wa) ? null : wa, winB: isNaN(wb) ? null : wb, minutes: sp.minutes == null ? null : sp.minutes });
      });
      out[r.id] = segs;
    });
    return out;
  }

  // The plan span a faded strip draws at `ms` for each strip that is on (Issue #1436: the hover names the plan step).
  const RUN_MIN_PX = 3;   // the narrowest a run's sliver is drawn (owner decision): visible, never longer in the payload
  function _msPerPx() {
    const xs = _tempChart && _tempChart.scales ? _tempChart.scales.x : null;
    return xs && xs.right > xs.left ? (xs.max - xs.min) / (xs.right - xs.left) : 0;
  }
  // { row, step, sliver } for each strip that is on: `sliver` is the run sliver under the cursor (its drawn width
  // included), or null when the cursor is elsewhere in the run's window.
  function _stripPlanAt(ms) {
    if (!(ms > Date.now())) return [];
    const found = [];
    const minMs = RUN_MIN_PX * _msPerPx();
    STRIP_ROWS.forEach(r => {
      if (!_stripOn(r.id)) return;
      const segs = (_stripSegs[r.id] || []).filter(g => g.future);
      const hit = g => g.a <= ms && ms < (g.step && g.step.kind === 'run' ? Math.max(g.b, g.a + minMs) : g.b);
      let sg = segs.find(hit), sliver = sg || null;
      if (!sg) sg = segs.find(g => g.step && g.step.winA != null && g.step.winA <= ms && ms < g.step.winB);
      if (sg && sg.step) found.push({ row: r, step: sg.step, sliver: sliver && sliver.step && sliver.step.kind === 'run' ? sliver : null });
    });
    return found;
  }

  // "about 1 min of 12 min cooling, 6:05 PM–8:35 PM": the sliver's real minutes and the run's total, so a sliver drawn
  // wider than its minutes is never read as a longer run.
  function _runSliverText(row, step, sliver) {
    const mins = Math.max(1, Math.round((sliver.b - sliver.a) / 60000));
    const total = Math.max(1, Math.round(step.minutes || 0));
    const what = row.id === 'heating' ? 'heating' : 'cooling';
    return step.winA != null && step.winB != null
      ? _t('readout.sliver_win', { mins: mins, total: total, what: what, start: _clock(step.winA), end: _clock(step.winB) })
      : _t('readout.sliver', { mins: mins, total: total, what: what });
  }

  // Issue #1436: one line under the strips says what solid and faded mean (both dashboards: the module adds it).
  function _stripLegend(wrap, rows) {
    let el = document.getElementById('chart-strip-legend');
    if (!el) {
      el = document.createElement('p');
      el.id = 'chart-strip-legend';
      el.className = 'strip-legend';
      el.innerHTML = '<span class="strip-legend-sw strip-legend-solid" aria-hidden="true"></span>' + escapeHtml(_t('strip.legend_solid')) +
        ' \u00b7 <span class="strip-legend-sw strip-legend-faded" aria-hidden="true"></span>' + escapeHtml(_t('strip.legend_faded'));
      el.setAttribute('aria-label', _t('strip.legend_aria'));
      wrap.appendChild(el);
    }
    el.hidden = !rows.length;
  }

  function drawStrips() {
    const canvas = document.getElementById('activity-chart');
    if (!canvas) return;
    // A strip row comes and goes with its data (owner decision, #1459 review): it is drawn when it is switched on and has
    // something in the loaded time, as before #1459. Its switch stays clickable and remembered either way (#1459); a
    // strip the home cannot have (no fan, no door/window sensors, no occupancy switches) never has a row.
    const rows = STRIP_ROWS.filter(r => _stripOn(r.id) && !_stripLock(r.id) && (_stripSegs[r.id] || []).length > 0);
    const empty = {};
    const wrap = canvas.parentElement;
    wrap.style.display = rows.length ? '' : 'none';
    _stripLegend(wrap, rows);
    window.__test_strips = { rows: rows.map(r => r.id), segs: _stripSegs, empty };   // test hook (tests/ui/strips-plan.spec.js)
    const base = _t('strip.aria');
    const emptyIds = Object.keys(empty);
    canvas.setAttribute('aria-label', emptyIds.length ? base + '. ' + emptyIds.map(id => STRIP_ROWS.find(r => r.id === id).label + ': ' + empty[id]).join('. ') : base);
    if (!rows.length) return;
    const xs = _tempChart && _tempChart.scales && _tempChart.scales.x ? _tempChart.scales.x : null;
    const win = _viewWindow();
    const rangeMin = xs ? xs.min : win.min, rangeMax = xs ? xs.max : win.max;
    const dpr = window.devicePixelRatio || 1;
    const W = wrap.clientWidth;
    const rowH = 12, gap = 3;
    const H = rows.length * rowH + (rows.length - 1) * gap;
    canvas.style.width = W + 'px';
    canvas.style.height = H + 'px';
    canvas.width = W * dpr;
    canvas.height = H * dpr;
    const ctx = canvas.getContext('2d');
    ctx.scale(dpr, dpr);
    const plotLeft = !xs ? OUT_PX : xs.left;
    const plotRight = !xs ? W - RIGHT_PX : xs.right;
    const plotW = plotRight - plotLeft;
    const span = rangeMax - rangeMin;
    const xPx = ms => plotLeft + ((ms - rangeMin) / span) * plotW;
    const labelColor = _cssVar('--text-secondary');
    ctx.clearRect(0, 0, W, H);
    ctx.font = '9px sans-serif';
    ctx.textBaseline = 'middle';
    ctx.direction = _isRtl() ? 'rtl' : 'ltr';   // bidi base for the labels; the strips themselves stay left to right
    rows.forEach((r, i) => {
      const y = i * (rowH + gap);
      ctx.fillStyle = _cssVar('--chart-track');
      ctx.fillRect(plotLeft, y, plotW, rowH);
      ctx.fillStyle = r.color;
      (_stripSegs[r.id] || []).forEach(sg => {
        const a = Math.max(rangeMin, sg.a), b = Math.min(rangeMax, sg.b);
        if (b <= rangeMin || a >= rangeMax) return;
        ctx.globalAlpha = sg.future ? 0.4 : 1;
        // Owner decision (#1436): a run is one sliver per expected on-period; a sliver gets a MINIMUM visible width at
        // draw time only (the payload keeps the true minutes, and the hover says them).
        const minW = sg.future && sg.step && sg.step.kind === 'run' ? RUN_MIN_PX : 1;
        ctx.fillRect(xPx(a), y, Math.max(minW, xPx(b) - xPx(a)), rowH);
      });
      ctx.globalAlpha = 1;
      ctx.fillStyle = labelColor;
      if (empty[r.id]) {
        // nothing in view: say why inside the empty track (clipped to it)
        ctx.save();
        ctx.beginPath(); ctx.rect(plotLeft, y, plotW, rowH); ctx.clip();
        ctx.textAlign = 'left';
        ctx.fillText(empty[r.id] === _notInView() ? _t('strip.none_in_view') : empty[r.id], plotLeft + 4, y + rowH / 2);
        ctx.restore();
      }
      ctx.textAlign = 'right';
      ctx.fillText(r.short, plotLeft - 4, y + rowH / 2);
    });
    const nowX = xPx(Date.now());
    if (nowX >= plotLeft && nowX <= plotRight) {
      ctx.strokeStyle = 'rgba(128,128,128,0.6)';
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(nowX, 0); ctx.lineTo(nowX, H); ctx.stroke();
      ctx.setLineDash([]);
    }
  }

  // ---- hover readout and the touch pin ----
  function _setCursor(ms, pinned) {
    _cursorMs = ms;
    _cursorPinned = !!pinned;
    const line = document.getElementById('chart-cursor');
    const xs = _tempChart && _tempChart.scales ? _tempChart.scales.x : null;
    if (line && xs) {
      const px = xs.getPixelForValue(ms);
      if (px >= xs.left && px <= xs.right) {
        line.hidden = false;
        line.style.insetInlineStart = px + 'px'; // inside the always-ltr chart stack: the canvas pixel
        line.classList.toggle('pinned', !!pinned);
        window.__test_cursorPx = px;
      } else {
        line.hidden = true;
      }
    }
    _renderReadout(ms);
  }

  // The pointer left the chart (or a pin was released, or Esc): the readout goes back to resting on NOW. Its height is
  // kept (the tallest it has reached), so entering and leaving the chart never makes the content below it jump.
  function _clearCursor() {
    _cursorMs = null;
    _cursorPinned = false;
    window.__test_cursorPx = null;
    const line = document.getElementById('chart-cursor');
    if (line) line.hidden = true;
    _renderRest();
  }

  // Re-render whatever the readout shows (a hover/pin, or NOW) after the chart data, the window or the lines changed.
  function _refreshReadout() {
    if (_cursorMs != null) _setCursor(_cursorMs, _cursorPinned);
    else _renderRest();
  }

  // Issue #1408: with the pointer off the chart the readout is not blank; it shows what a hover at NOW would. When NOW
  // is outside the visible range (scrolled into history, or zoomed elsewhere) it shows the right edge of the view.
  function _restPoint() {
    const now = Date.now();
    const win = _viewWindow();
    if (now >= win.min && now <= win.max) return { ms: now, label: _t('readout.now', { time: _clock(now) }) };
    const ms = win.max;
    return { ms: ms, label: Math.abs(ms - now) < 6 * 86400000
      ? _t('readout.end_week', { weekday: _fmtT(ms, { weekday: 'short' }), time: _clock(ms) })
      : _t('readout.end_date', { date: _fmtT(ms, { month: 'short', day: 'numeric' }), time: _clock(ms) }) };
  }

  function _renderRest() {
    const r = _restPoint();
    _renderReadout(r.ms, r.label);
  }

  function _releaseReadoutHeight() {
    _readoutHeld = 0;
    _readoutFresh = true;
    const panel = document.getElementById('chart-hover-panel');
    if (panel) panel.style.minHeight = '';
  }

  // Hold the readout at the tallest height it has reached, so moving between points with fewer rows, or between a
  // hover and NOW, does not make the content below the chart jump up and down. Released when the lines shown change
  // (a key toggle) or the readout's width changes, then re-held at the new content's height. prevH is the height of
  // what was on screen just before this render (it may have been rendered while the panel could not be measured).
  function _holdReadoutHeight(panel, prevH) {
    const h = Math.max(panel.offsetHeight, prevH || 0);
    _readoutHeldW = panel.offsetWidth;
    if (h > _readoutHeld) { _readoutHeld = h; panel.style.minHeight = h + 'px'; }
  }

  function _chpItem(color, text) {
    return '<div class="chp-item"><span class="chp-dot" style="background:' + color + '"></span><span>' + text + '</span></div>';
  }

  function _readoutRow(label, items) {
    return items ? '<div class="chp-row"><span class="chp-row-label">' + label + '</span>' + items + '</div>' : '';
  }

  // restLabel: the readout is resting (pointer off the chart, nothing pinned) at NOW or the view's right edge; the
  // label replaces the hovered time and a short hint keeps hover and pin discoverable. Same rows as a hover.
  function _renderReadout(ms, restLabel) {
    const panel = document.getElementById('chart-hover-panel');
    if (!panel) return;
    const sym = '°';
    const isPast = ms <= Date.now();
    const lines = { indoor: '', predicted: '', outdoor: '' };
    _byRole(_series).forEach(s => {
      if (!_isOn(s.id) || s.disabledReason || s.raw.length === 0) return;
      const v = _valueAt(s, ms);
      if (v == null) return;
      let miss = '';
      if (isPast && s.missVs) {
        const ref = _seriesById(s.missVs);
        const a = ref ? _valueAt(ref, ms) : null;
        if (a != null) miss = ' <span class="chp-miss" title="' + escapeHtml(_t('readout.miss_title', { name: s.short })) + '">(' + _fmtSigned(v - a) + ')</span>';
      }
      // a series' own unit ('%' for humidity, Issue #1414), else the temperature degree sign
      // Issue #1483: a v4 value past the real hourly forecast says it is built on the daily highs and lows
      const rough = s.roughAfter && ms > s.roughAfter ? ' <span class="plan-qual" title="' + escapeHtml(_t('readout.rough_title')) + '">' + escapeHtml(_t('readout.rough')) + '</span>' : '';
      const item = _chpItem('var(--c-' + s.color + ')', _tH('readout.value', { name: s.short }, { value: '<strong>' + escapeHtml(_fmt(v, 1) + (s.unit || sym)) + '</strong>' }) + miss + rough);
      lines[s.group] += item;
    });
    const log = (_lastChartData && _lastChartData.state_log) || [];
    // Overlay values (the target and the commanded setpoint) come from their chart datasets.
    let overlay = '';
    if (_tempChart) {
      _tempChart.data.datasets.forEach(ds => {
        if (ds.caId !== 'ov:target' || ds.hidden || !ds.data || !ds.data.length) return;
        const s = { data: ds.data, tol: 90 * 60000 };
        const v = _valueAt(s, ms);
        if (v == null) return;
        overlay += _chpItem('var(--c-target)', _tH('readout.value', { name: ds.label }, { value: '<strong>' + escapeHtml(_numPlain(Math.round(v) || 0) + sym) + '</strong>' }));
      });
    }
    if (_tempChart && _isOn('ov:band')) {
      const up = _tempChart.data.datasets.find(d => d.caId === 'ov:band' && d.caPart === 'upper');
      const lo = _tempChart.data.datasets.find(d => d.caId === 'ov:band' && d.caPart === 'lower');
      const hi = up ? _valueAt({ data: up.data, tol: 90 * 60000 }, ms) : null;
      const lw = lo ? _valueAt({ data: lo.data, tol: 90 * 60000 }, ms) : null;
      if (hi != null && lw != null) {
        const who = _bandLabelAt(ms);
        overlay += _chpItem('var(--c-bandline)', _tH('readout.value', { name: who ? _t('band.named', { names: who }) : _t('band.plain') },
          { value: '<strong>' + escapeHtml(_t('readout.band_value', { lo: Math.round(lw) || 0, hi: Math.round(hi) || 0, unit: sym })) + '</strong>' }));
      }
    }
    if (_tempChart && _isOn('ov:band')) _tempChart.data.datasets.filter(d => /^restart_/.test(d.caPart || '')).forEach(d => {
      const v = _valueAt({ data: d.data, tol: 90 * 60000 }, ms);
      if (v != null) overlay += _chpItem('var(--text-secondary)', _tH('readout.value', { name: d.label }, { value: '<strong>' + escapeHtml(_num(v, 1) + sym) + '</strong>' }));
    });
    const planStep = ms >= Date.now() - 60000 ? _planNear(ms) : null;   // NOW itself (a minute's slack) counts as ahead
    if (planStep) overlay += _chpItem(planStep.actor === 'you' ? 'var(--c-target)' : 'var(--c-plan)',
      _tH('readout.plan_step', { actor: _t(planStep.actor === 'you' ? 'readout.actor_you' : 'readout.actor_ca'), time: _clock(planStep._ms) },
        { text: '<strong>' + escapeHtml(_bk(planStep, 'text_short') || _bk(planStep, 'text')) + '</strong>' }));
    // Issue #1436: right of NOW each faded strip names the plan step it draws ("Win plan: 7:14 PM: close the windows ...")
    let activity = '';
    // (the step's time and who acts beside it, its sentence without the time, as the plan overlay's line does, #1399)
    _stripPlanAt(ms).forEach(({ row, step, sliver }) => {
      const who = step.at == null ? '' : ' \u00b7 ' + _t(step.actor === 'you' ? 'readout.actor_you' : 'readout.actor_ca') + ' ' + _clock(step.at);
      const said = sliver ? _runSliverText(row, step, sliver) : step.short;
      activity += _chpItem(row.color, _tH('readout.plan_value', { who: who },
        { label: escapeHtml(row.short) + ' <span class="chp-plan-tag">' + escapeHtml(_t('readout.plan_tag')) + '</span>', text: '<strong>' + escapeHtml(said) + '</strong>' }) +
        (step.confidence === 'low' ? ' <span class="plan-qual">' + escapeHtml(_t('readout.may_help')) + '</span>' : ''));
    });
    let closest = null, minDiff = Infinity;
    log.forEach(e => {
      const diff = Math.abs(_parseTs(e.ts) - ms);
      if (diff < minDiff) { minDiff = diff; closest = e; }
    });
    let stateHtml = '';
    if (closest && minDiff < 3 * 3600000) {
      const hvacColors = { heating: '#ef5350', cooling: '#42a5f5', fan: '#66bb6a' };
      const hvacText = { heating: _t('readout.state_heating'), cooling: _t('readout.state_cooling'), fan: _t('readout.state_fan') };
      const hv = _hvacOf(closest);
      if (hvacColors[hv]) stateHtml += '<div class="chp-item"><span class="chp-state" style="background:' + hvacColors[hv] + '">' + hvacText[hv] + '</span></div>';
      if (closest.fan && hv !== 'fan') stateHtml += '<div class="chp-item"><span class="chp-state" style="background:#66bb6a">' + escapeHtml(_t('readout.state_sched_fan')) + '</span></div>';
      // Issue #1665: each event code (a bucketed row carries a list) as its word; an unknown code is shown spaced out
      if (closest.event) {
        const evWords = [...new Set([].concat(closest.event).map(String))].map(ev => EN['event.' + ev] !== undefined ? _t('event.' + ev) : ev.replace(/_/g, ' '));
        const evText = _lang() !== 'en' && window.CAI18N && window.CAI18N.fmt ? window.CAI18N.fmt.list(evWords) : evWords.join(', ');
        stateHtml += '<div class="chp-item" style="color:var(--text-secondary);font-size:0.73rem">' + escapeHtml(evText) + '</div>';
      }
    }
    const when = restLabel ? escapeHtml(restLabel)
      : _fmtT(ms, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
    const touchOnly = window.matchMedia && window.matchMedia('(hover: none)').matches;
    const pin = restLabel
      ? '<span class="chp-hint">' + escapeHtml(_t(touchOnly ? 'readout.hint_touch' : 'readout.hint_mouse')) + '</span>'
      : _cursorPinned ? '<button type="button" class="chp-clear" onclick="clearChartPin()">' + escapeHtml(_t(touchOnly ? 'readout.pinned_touch' : 'readout.pinned_click')) + '</button>' : '';
    const body = _readoutRow(escapeHtml(_t('group.indoor')), lines.indoor) + _readoutRow(escapeHtml(_t('group.predicted')), lines.predicted) + _readoutRow(escapeHtml(_t('group.outdoor')), lines.outdoor) +
      _readoutRow(escapeHtml(_t('group.overlays')), overlay) + _readoutRow(escapeHtml(_t('group.activity')), activity) + (stateHtml ? '<div class="chp-row">' + stateHtml + '</div>' : '');
    const prevH = _readoutFresh ? 0 : panel.offsetHeight;
    _readoutFresh = false;
    panel.dataset.mode = restLabel ? 'rest' : (_cursorPinned ? 'pinned' : 'hover');
    // Resting on a moment with nothing to read (a stretch with no data in view) still says which moment it is.
    const grid = body || (restLabel && _lastChartData ? '<div class="chp-row chp-none">' + escapeHtml(_t('readout.none')) + '</div>' : '');
    panel.innerHTML = grid ? '<div class="chp-time">' + when + pin + '</div><div class="chp-grid">' + grid + '</div>' : '';
    _holdReadoutHeight(panel, prevH);
  }

  function clearChartPin() { _clearCursor(); }

  function _msAtClientX(clientX) {
    const canvas = document.getElementById('temp-chart');
    const xs = _tempChart && _tempChart.scales ? _tempChart.scales.x : null;
    if (!canvas || !xs) return null;
    const r = canvas.getBoundingClientRect();
    const px = clientX - r.left;
    window.__test_cursorPx = px;
    if (px < xs.left || px > xs.right) return null;
    return xs.getValueForPixel(px);
  }

  // Test hook: simulate a hover at canvas-relative x pixel (used by the browser tests)
  window.__triggerHoverAt = function(canvasX) {
    const xs = _tempChart && _tempChart.scales ? _tempChart.scales.x : null;
    if (!xs) return;
    _setCursor(xs.getValueForPixel(canvasX), false);
  };

  function _initChartInteraction() {
    const stack = document.getElementById('chart-stack');
    if (!stack || stack.dataset.wired === '1') return;
    stack.dataset.wired = '1';
    stack.addEventListener('mousemove', e => {
      if (Date.now() - _lastTouchAt < 700 || _cursorPinned) return;   // a synthesised mouse event after a tap
      const ms = _msAtClientX(e.clientX);
      if (ms == null) { if (_cursorMs != null) _clearCursor(); return; }   // an axis gutter: back to NOW
      _setCursor(ms, false);
    });
    stack.addEventListener('mouseleave', () => { if (!_cursorPinned) _clearCursor(); });
    ['temp-chart', 'out-chart', 'activity-chart'].forEach(id => {
      const c = document.getElementById(id);
      if (c) c.addEventListener('mouseleave', () => { if (!_cursorPinned && _cursorMs != null) _clearCursor(); });
    });
    // Desktop pin: a click freezes the readout on that moment; the next click (or Esc) lets go. A drag (zoom select)
    // is not a click, and the mouse events a browser synthesises after a tap are left to the touch pin below.
    stack.addEventListener('mousedown', e => { _downX = e.clientX; _downY = e.clientY; });
    stack.addEventListener('click', e => {
      if (Date.now() - _lastTouchAt < 700) return;
      const dragged = _downX != null && (Math.abs(e.clientX - _downX) > 5 || Math.abs(e.clientY - _downY) > 5);
      _downX = _downY = null;
      if (dragged) return;
      if (_cursorPinned) { _clearCursor(); const ms = _msAtClientX(e.clientX); if (ms != null) _setCursor(ms, false); return; }
      const ms = _msAtClientX(e.clientX);
      if (ms != null) _setCursor(ms, true);
    });
    stack.addEventListener('touchstart', e => {
      _multiTouch = e.touches.length > 1;
      if (e.touches.length === 1) {
        _touchStartX = e.touches[0].clientX;
        _touchStartY = e.touches[0].clientY;
        _touchStartAt = Date.now();
      }
    }, { passive: true });
    stack.addEventListener('touchend', e => {
      _lastTouchAt = Date.now();
      if (_multiTouch) { if (e.touches.length === 0) _multiTouch = false; return; }
      const t = e.changedTouches[0];
      const dx = t.clientX - _touchStartX, dy = t.clientY - _touchStartY;
      if (Math.abs(dx) <= 10 && Math.abs(dy) <= 10 && Date.now() - _touchStartAt < 600) {
        // tap: pin the readout at this time; tapping the same spot again lets go
        const ms = _msAtClientX(t.clientX);
        if (ms == null) return;
        const xs = _tempChart.scales.x;
        if (_cursorPinned && _cursorMs != null && Math.abs(xs.getPixelForValue(_cursorMs) - xs.getPixelForValue(ms)) < 14) _clearCursor();
        else _setCursor(ms, true);
      } else if (Math.abs(dx) > 30 && Math.abs(dx) > Math.abs(dy) * 1.5) {
        shiftChartWindow(dx > 0 ? -1 : 1);
      }
    }, { passive: true });
    stack.addEventListener('keydown', e => {
      const xs = _tempChart && _tempChart.scales ? _tempChart.scales.x : null;
      if (!xs) return;
      if (e.key === 'Escape') { _clearCursor(); return; }
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      const step = (xs.max - xs.min) / 60;
      const from = _cursorMs != null ? _cursorMs : Date.now();
      _setCursor(Math.min(xs.max, Math.max(xs.min, from + (e.key === 'ArrowRight' ? step : -step))), true);
    });
    const key = document.getElementById('chart-key');
    if (key) {
      key.addEventListener('click', e => {
        const chip = e.target.closest('[data-series]');
        if (chip && !chip.disabled) { toggleSeries(chip.dataset.series); return; }
        const lead = e.target.closest('[data-lead]');
        if (lead && !lead.disabled) setChartLead(lead.dataset.lead);
      });
      key.addEventListener('toggle', _onKeyToggle);
    }
    window.addEventListener('resize', () => {
      clearTimeout(_initChartInteraction._t);
      _initChartInteraction._t = setTimeout(() => {
        _syncKeyOpen();
        // Only a width change re-flows the readout's grid; a height-only resize (a phone's address bar) keeps the hold.
        const hp = document.getElementById('chart-hover-panel');
        if (hp && hp.offsetWidth !== _readoutHeldW) _releaseReadoutHeight();
        if (_lastChartData) drawChart(_lastChartData);
      }, 150);
    });
    if (window.matchMedia) {
      const mq = window.matchMedia('(prefers-color-scheme: dark)');
      if (mq.addEventListener) mq.addEventListener('change', () => { if (_lastChartData) drawChart(_lastChartData); });
    }
    _syncKeyOpen();
  }

  // The key folds into a one-line "Showing: ..." summary at every width: folded on a first visit, then open or folded
  // as the person left it (remembered with the line choices). It sits above the chart's box, so the chart keeps its size.
  function _syncKeyOpen() {
    const key = document.getElementById('chart-key');
    if (!key) return;
    const open = !!(_chartPrefs && _chartPrefs.keyOpen);
    if (key.open !== open) key.open = open;
    _renderKeySummary();
  }
  function _onKeyToggle() {
    const key = document.getElementById('chart-key');
    _renderKeySummary();
    if (!key) return;
    _ensurePrefs();
    if (_chartPrefs.keyOpen === key.open) return;
    _chartPrefs.keyOpen = key.open;
    _writePrefs();
  }

  // ---- toggles and controls ----
  function toggleSeries(id) {
    _ensurePrefs();
    _chartPrefs.on[_prefId(id)] = !_isOn(id);
    _writePrefs();
    if (id.startsWith('strip:')) {
      drawStrips();
      if (id === 'strip:events' && _tempChart) _tempChart.draw();
      renderKey(_lastChartData, _series);
      return;
    }
    // Keep the chart objects: flip the dataset(s) and let the axes re-fit.
    const on = _isOn(id);
    [_tempChart, _outChart].forEach(ch => {
      if (!ch) return;
      ch.data.datasets.forEach(d => {
        if (d.caId !== id) return;
        const s = _seriesById(id);
        const hasData = s ? (s.raw.length > 0 && !s.disabledReason) : (d.data && d.data.length > 0);
        d.hidden = !on || !hasData;
      });
      ch.update('none');
    });
    renderKey(_lastChartData, _series);
    _applyTableView();
    _releaseReadoutHeight();   // the rows changed: size to the new content, then hold that
    _refreshReadout();
  }

  function toggleOverlay(name) {
    const map = { comfort_band: 'ov:band', setpoint: 'ov:target', plan: 'ov:plan' };
    if (map[name]) toggleSeries(map[name]);
  }

  function _syncRangeButtons() {
    document.querySelectorAll('.range-btn').forEach(b => {
      const on = b.dataset.range === _chartRange;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    document.querySelectorAll('.ahead-btn').forEach(b => {
      const on = b.dataset.ahead === _chartAhead;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  function setChartRange(range, btn) {
    _ensurePrefs();
    _chartRange = range;
    _chartPrefs.range = range;
    _writePrefs();
    _windowOffset = 0;
    _zoomWin = null;
    _chartZoomed = false;
    _syncRangeButtons();
    const resetBtn = document.getElementById('chart-zoom-reset');
    if (resetBtn) resetBtn.classList.remove('visible');
    loadChart();
  }

  function setChartAhead(ahead) {
    if (!CHART_AHEADS.includes(ahead)) return;
    _ensurePrefs();
    _chartAhead = ahead;
    _chartPrefs.ahead = ahead;
    _writePrefs();
    _zoomWin = null;
    _chartZoomed = false;
    _syncRangeButtons();
    const resetBtn = document.getElementById('chart-zoom-reset');
    if (resetBtn) resetBtn.classList.remove('visible');
    if (_isHistoricalView) loadChart(); else if (_lastChartData) drawChart(_lastChartData);
  }

  function setChartLead(lead) {
    if (!CHART_LEADS.includes(lead)) return;
    _ensurePrefs();
    _chartLead = lead;
    _chartPrefs.lead = lead;
    _writePrefs();
    if (_lastChartData) drawChart(_lastChartData);
  }

  // ---- table view (what the chart shows, as an accessible table) ----
  function toggleTableView() {
    _ensurePrefs();
    _tableView = !_tableView;
    _chartPrefs.table = _tableView;
    _writePrefs();
    _syncTableToggle();
    _applyTableView();
  }

  function _syncTableToggle() {
    const btn = document.getElementById('chart-table-toggle');
    if (btn) { btn.setAttribute('aria-pressed', _tableView ? 'true' : 'false'); btn.classList.toggle('active', _tableView); }
  }

  function _tableStep(spanMs) {
    const h = spanMs / 3600000;
    if (h <= 36) return 1800000;
    if (h <= 96) return 3600000;
    if (h <= 384) return 3 * 3600000;
    if (h <= 2400) return 12 * 3600000;
    return 86400000;
  }

  // The visible window as rows: one row per step, one column per visible line (nothing hidden is exported).
  function buildTableModel() {
    const win = _viewWindow();
    const step = _tableStep(win.max - win.min);
    const cols = _byRole(_series).filter(s => _isOn(s.id) && !s.disabledReason && s.raw.length > 0);
    const rows = [];
    const first = Math.ceil(win.min / step) * step;
    const log = ((_lastChartData && _lastChartData.state_log) || []);
    for (let t = first; t <= win.max; t += step) {
      let state = '';
      let best = null, bestD = step;
      for (const e of log) { const d = Math.abs(_parseTs(e.ts) - t); if (d < bestD) { bestD = d; best = e; } }
      if (best) state = _hvacOf(best);
      rows.push({ t, cells: cols.map(s => _valueAt(s, t)), state });
    }
    return { cols, rows, step };
  }

  function _applyTableView() {
    const wrap = document.getElementById('chart-table-wrap');
    const stack = document.getElementById('chart-stack');
    if (!wrap || !stack) return;
    wrap.hidden = !_tableView;
    stack.style.display = _tableView ? 'none' : '';
    const hover = document.getElementById('chart-hover-panel');
    if (hover) hover.style.display = _tableView ? 'none' : '';
    if (!_tableView || !_lastChartData) return;
    const m = buildTableModel();
    const sym = _unitSym();
    const fmtT = t => _fmtT(t, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    const head = '<tr><th scope="col">' + escapeHtml(_t('table.time')) + '</th>' + m.cols.map(c => '<th scope="col">' + escapeHtml(_t('table.col', { name: c.short, unit: c.unit || sym })) + '</th>').join('') + '<th scope="col">' + escapeHtml(_t('table.thermostat')) + '</th></tr>';
    // Issue #1659: any other hvac_action (idle, off, drying, ...) shows its common.hvac_action word, not the code.
    const stateTxt = st => ({ heating: 1, cooling: 1, fan: 1 })[st] ? _t('table.state_' + st)
      : (st && _lang() !== 'en' && _catReady && window.CAI18N.has('common.hvac_action.' + st)
        ? window.CAI18N.t('common.hvac_action.' + st) : st);
    const body = m.rows.map(r => '<tr' + (r.t > Date.now() ? ' class="future"' : '') + '><th scope="row">' + escapeHtml(fmtT(r.t)) + '</th>' +
      r.cells.map(v => '<td>' + (v == null ? '—' : _num(v, 1)) + '</td>').join('') + '<td>' + escapeHtml(stateTxt(r.state || '')) + '</td></tr>').join('');
    wrap.querySelector('table').innerHTML = '<caption>' + escapeHtml(_t(m.cols.some(c => c.unit === '%') ? 'table.caption_hum' : 'table.caption', { unit: sym, n: Math.round(m.step / 60000) })) + '</caption><thead>' + head + '</thead><tbody>' + body + '</tbody>';
  }

  function copyChartTable() {
    const m = buildTableModel();
    const sym = _unitSym();
    const lines = [['Time'].concat(m.cols.map(c => c.short + ' (' + (c.unit || sym) + ')'), ['Thermostat']).join('\t')];
    m.rows.forEach(r => lines.push([new Date(r.t).toISOString()].concat(r.cells.map(v => v == null ? '' : v.toFixed(1)), [r.state || '']).join('\t')));
    _copyText(lines.join('\n'));
    const btn = document.getElementById('chart-table-copy');
    if (btn) { btn.textContent = _t('table.copied'); setTimeout(() => { btn.textContent = _t('table.copy'); }, 1500); }
  }

  window.__chartState = function() {
    return {
      range: _chartRange, ahead: _chartAhead, lead: _chartLead, zoomed: _chartZoomed, zoomWin: _zoomWin, table: _tableView,
      offset: _windowOffset, cursor: _cursorMs, pinned: _cursorPinned, prefs: _chartPrefs,
      // disabled = locked (the home cannot have it, Issue #1459); note = why it has nothing yet (still switchable)
      series: _series.map(s => ({ id: s.id, n: s.raw.length, on: _isOn(s.id), disabled: s.disabledReason, note: s.note || '' })),
      win: _viewWindow(),
    };
  };


  async function loadChart(beforeTs = null) {
    _ensurePrefs();
    try {
      // A scrolled (historical) fetch must cover the whole window, past and ahead; a live one needs only the past.
      const fetchRange = beforeTs ? _coveringRange(_hoursOf(_chartRange) + _hoursOf(_chartAhead)) : _chartRange;
      let url = `chart_data?range=${fetchRange}`;
      if (beforeTs) url += `&before_ts=${Math.round(beforeTs)}`;
      const data = await _host.api(url);
      _dataWindowStart = _getDataMinTs(data);
      _dataWindowEnd   = _getDataMaxTs(data);
      _isHistoricalView = (beforeTs !== null);
      _lastChartData   = data;
      drawChart(data);
      _host.onData(data);
    } catch (e) {
      console.error('Chart load failed:', e);
    }
  }

  // ---- plan: the operation timeline (R3) as an overlay and as the "Next 24 hours" list ----
  //
  // Occupant view: the chart's right-hand side shows what Climate Advisor will do (round markers) and what the
  // occupant is asked to do (diamond markers; hollow when the step only may help), and the list under it says the
  // same in words. Both read GET /api/climate_advisor/timeline; nothing here recomputes the plan.
  const PLAN_HORIZON_MS = 24 * 3600000;
  // Issue #1483: past the first 24 h the plan's outlook (to the forecast's end, at most a week) is listed one folded
  // row per later day; which days the occupant opened is kept across the list's re-renders.
  const PLAN_OUTLOOK_MS = 7 * 24 * 3600000;
  const _planOpenDays = new Set();
  const PLAN_HIDE_KINDS = ['briefing_send'];   // the daily briefing send is how the occupant is reading this
  let _timeline = null;            // last /timeline payload, or null
  let _timelineState = 'idle';     // idle | ok | none (no plan yet, HTTP 503) | error
  let _planMounts = [];            // [{ el, extra }]

  function _planSteps(horizonMs) {
    if (!_timeline || !Array.isArray(_timeline.steps)) return [];
    const now = Date.now();
    return _timeline.steps
      .map(s => Object.assign({}, s, { _ms: _parseTs(s.ts) }))
      .filter(s => !isNaN(s._ms) && s._ms > now - 10 * 60000 && s._ms <= now + horizonMs &&
        !PLAN_HIDE_KINDS.includes(s.kind) && !(s.meta && s.meta.status === 'done'))
      .sort((a, b) => a._ms - b._ms);
  }

  // The plan path for the chart: the hallway/CA line of the timeline from NOW on. A v4 path is drawn only when v4 has
  // data (the same availability as the v4 lines).
  function _planPath() {
    if (!_timeline || !Array.isArray(_timeline.path) || !_timeline.path.length) return [];
    const v4ok = !!(_lastChartData && _lastChartData.v4 && _lastChartData.v4.ready === true);
    const pts = _timeline.path.filter(p => p && p.temp_f != null && (p.model !== 'v4' || v4ok));
    if (!pts.length) return [];
    const sensors = [...new Set(pts.map(p => p.sensor || '_ca'))];
    const pick = sensors.includes('_ca') ? '_ca' : sensors[0];
    const now = Date.now();
    // Both payloads are in the display unit; if they ever disagree (a stale cache across a unit change) follow the chart.
    const chartUnit = _lastChartData && _lastChartData.unit, tlUnit = _timeline.unit;
    const conv = (chartUnit && tlUnit && chartUnit !== tlUnit)
      ? (chartUnit === 'celsius' ? v => (v - 32) * 5 / 9 : v => v * 9 / 5 + 32) : v => v;
    return pts.filter(p => (p.sensor || '_ca') === pick).map(p => ({ x: _parseTs(p.ts), y: conv(p.temp_f) }))
      .filter(p => !isNaN(p.x) && p.x >= now - 30 * 60000).sort((a, b) => a.x - b.x);
  }

  function _planHas() { return _planSteps(5 * 86400000).length > 0 || _planPath().length > 0; }

  function _drawPlanMarkers(ctx, xs, ys) {
    if (!_isOn('ov:plan')) return;
    const steps = _planSteps(5 * 86400000);
    if (!steps.length) return;
    const now = Date.now();
    const caColor = _cssVar('--c-plan'), youColor = _cssVar('--c-target'), ink = _cssVar('--c-ink');
    steps.forEach(s => {
      if (s._ms <= now) return;
      const x = xs.getPixelForValue(s._ms);
      if (x < xs.left || x > xs.right) return;
      const you = s.actor === 'you', low = s.confidence === 'low';
      ctx.save();
      ctx.strokeStyle = ink; ctx.globalAlpha = 0.18; ctx.lineWidth = 1; ctx.setLineDash([2, 3]);
      ctx.beginPath(); ctx.moveTo(x, ys.top + 12); ctx.lineTo(x, ys.bottom); ctx.stroke();
      ctx.globalAlpha = 1; ctx.setLineDash([]);
      const y = ys.top + 8;
      ctx.lineWidth = 1.5; ctx.strokeStyle = you ? ink : caColor; ctx.fillStyle = you ? youColor : caColor;
      ctx.beginPath();
      if (you) { ctx.moveTo(x, y - 6); ctx.lineTo(x + 6, y); ctx.lineTo(x, y + 6); ctx.lineTo(x - 6, y); ctx.closePath(); }
      else ctx.arc(x, y, 4.5, 0, Math.PI * 2);
      if (low) { ctx.fillStyle = _cssVar('--card-bg'); }
      ctx.fill(); ctx.stroke();
      ctx.restore();
    });
  }

  function _planNear(ms) {
    if (!_isOn('ov:plan')) return null;
    let best = null, bd = 20 * 60000 + 1;
    _planSteps(5 * 86400000).forEach(s => { const d = Math.abs(s._ms - ms); if (d < bd) { bd = d; best = s; } });
    return best;
  }

  // the time of day: English as before; other languages through CAI18N (honours the user's 12/24 h setting)
  function _clock(ms) {
    if (_lang() !== 'en' && window.CAI18N) return window.CAI18N.fmt.time(ms);
    return _fmtT(ms, { hour: 'numeric', minute: '2-digit' }, []);   // English: the browser locale, in the dashboard zone
  }

  function _planRowHtml(s, now) {
    const you = s.actor === 'you', low = s.confidence === 'low';
    const held = !!(s.meta && s.meta.status === 'held');   // a held step (a hold or the live direction veto) is not a "may help" offer
    const sameDay = _dayKey(s._ms) === _dayKey(now);
    const day = sameDay ? '' : '<span class="plan-day">' + escapeHtml(_fmtT(s._ms, { weekday: 'short' })) + '</span> ';
    const lead = you && s.lead_minutes > 0 && s._ms - s.lead_minutes * 60000 > now
      ? '<span class="plan-note">' + escapeHtml(_t('plan.reminder', { time: _clock(s._ms - s.lead_minutes * 60000) })) + '</span>' : '';
    return '<li class="plan-row ' + (you ? 'plan-you' : 'plan-ca') + (low ? ' plan-low' : '') + (held ? ' plan-held' : '') + '" data-kind="' + escapeHtml(s.kind || '') + '" data-actor="' + escapeHtml(s.actor || '') + '">' +
      '<span class="plan-time">' + day + '<span class="plan-clock">' + escapeHtml(_clock(s._ms)) + '</span></span>' +
      '<span class="plan-actor" title="' + escapeHtml(_t(you ? 'plan.you_title' : 'plan.ca_title')) + '">' +
        '<svg width="12" height="12" viewBox="-7 -7 14 14" aria-hidden="true">' + (you
          ? '<path d="M0 -6 L6 0 L0 6 L-6 0 Z" fill="' + (low ? 'none' : 'var(--c-target)') + '" stroke="var(--c-ink)" stroke-width="1.5"/>'
          : '<circle r="4.5" fill="' + (low ? 'none' : 'var(--c-plan)') + '" stroke="var(--c-plan)" stroke-width="1.5"/>') + '</svg>' +
        escapeHtml(_t(you ? 'readout.actor_you' : 'readout.actor_ca')) + '</span>' +
      '<span class="plan-text">' + escapeHtml(_bk(s, 'text_short') || _bk(s, 'text')) + (low && !held ? ' <span class="plan-qual">' + escapeHtml(_t('readout.may_help')) + '</span>' : '') + lead + '</span></li>';
  }

  // Issue #1483: the steps after the first 24 h, one folded row per local day: "Wed, Nov 11 · 5 steps · 1 for you".
  // The outlook is rebuilt from the newest forecast every cycle (only the first 48 h are the plan's promise).
  function _planLaterHtml(now) {
    const later = _planSteps(PLAN_OUTLOOK_MS).filter(s => s._ms > now + PLAN_HORIZON_MS);
    if (!later.length) return '';
    const days = [];
    later.forEach(s => {
      const key = _dayKey(s._ms);
      let g = days.find(x => x.key === key);
      if (!g) { g = { key, label: _fmtT(s._ms, { weekday: 'short', month: 'short', day: 'numeric' }), steps: [] }; days.push(g); }
      g.steps.push(s);
    });
    const rows = days.map(g => {
      const you = g.steps.filter(s => s.actor === 'you').length;
      const sum = you ? _t('plan.day_sum_you', { n: g.steps.length, you: you }) : _t('plan.day_sum', { n: g.steps.length });
      return '<li class="plan-later" data-day="' + escapeHtml(g.key) + '"><details' + (_planOpenDays.has(g.key) ? ' open' : '') + '>' +
        '<summary><span class="plan-later-day">' + escapeHtml(g.label) + '</span><span class="plan-later-sum"> ' + escapeHtml(sum) + '</span></summary>' +
        '<ul class="plan-list">' + g.steps.map(s => _planRowHtml(s, now)).join('') + '</ul></details></li>';
    }).join('');
    return '<li class="plan-later-head">' + escapeHtml(_t('plan.later_head')) + '</li>' + rows;
  }

  // Issue #1404: a time-of-use bank holding the house right now opens the list ("Now"), in the same words as the
  // Status line, so the list says what the thermostat is told and when the band returns.
  function _planHoldRowHtml() {
    const h = _timeline && _timeline.current_hold;
    if (!h || !_bk(h, 'text')) return '';
    return '<li class="plan-row plan-ca plan-now" data-kind="tou_bank" data-actor="ca">' +
      '<span class="plan-time">' + escapeHtml(_t('plan.now')) + '</span>' +
      '<span class="plan-actor" title="' + escapeHtml(_t('plan.ca_title')) + '">' +
        '<svg width="12" height="12" viewBox="-7 -7 14 14" aria-hidden="true"><circle r="4.5" fill="var(--c-plan)" stroke="var(--c-plan)" stroke-width="1.5"/></svg>' + escapeHtml(_t('readout.actor_ca')) + '</span>' +
      '<span class="plan-text">' + escapeHtml(_bk(h, 'text')) + '</span></li>';
  }

  // Render the "Next 24 hours" list into `el`. opts.extra() may return extra HTML for the foot (the page's own
  // facts, for example the nat-vent cycling range); it is escaped by the caller.
  function renderPlanList(el, opts) {
    if (!el) return;
    const o = opts || {};
    const now = Date.now();
    const extra = typeof o.extra === 'function' ? (o.extra() || '') : '';
    let body;
    if (_timelineState === 'idle') {
      body = '<li class="plan-empty">' + escapeHtml(_t('plan.loading')) + '</li>';
    } else if (_timelineState === 'none') {
      body = '<li class="plan-empty">' + escapeHtml(_t('plan.none')) + '</li>';
    } else if (_timelineState === 'error') {
      body = '<li class="plan-empty">' + escapeHtml(_t('plan.error')) + '</li>';
    } else {
      const steps = _planSteps(PLAN_HORIZON_MS);
      const hold = _planHoldRowHtml();
      body = (steps.length || hold) ? hold + steps.map(s => _planRowHtml(s, now)).join('')
        : '<li class="plan-empty">' + escapeHtml(_t('plan.empty')) + '</li>';
      body += _planLaterHtml(now);
    }
    el.innerHTML = body;
    el.querySelectorAll('.plan-later details').forEach(dt => dt.addEventListener('toggle', () => {
      const key = dt.parentNode.getAttribute('data-day');
      if (dt.open) _planOpenDays.add(key); else _planOpenDays.delete(key);
    }));
    const foot = el.parentNode && el.parentNode.querySelector('.plan-foot');
    if (foot) foot.innerHTML = extra;
  }

  function mountPlan(el, opts) {
    if (!el) return;
    _planMounts = _planMounts.filter(m => m.el !== el);
    _planMounts.push({ el: el, opts: opts || {} });
    renderPlanList(el, opts);
  }

  function _renderPlans() { _planMounts.forEach(m => renderPlanList(m.el, m.opts)); }

  async function loadTimeline() {
    try {
      const d = await _host.api('timeline');
      if (d && Array.isArray(d.steps)) { _timeline = d; _timelineState = 'ok'; }
      else { _timeline = null; _timelineState = 'none'; }
    } catch (e) {
      _timeline = null;
      _timelineState = (e && e.status === 503) || /503/.test(String(e && e.message)) ? 'none' : 'error';
    }
    _renderPlans();
    if (_lastChartData) drawChart(_lastChartData);   // the overlay and its key chip read the same plan
    return _timeline;
  }

  function init(host) {
    _host = Object.assign(_host, host || {});
    window.setChartRange = setChartRange;
    window.setChartAhead = setChartAhead;
    window.setChartLead = setChartLead;
    window.resetChartZoom = resetChartZoom;
    window.toggleOverlay = toggleOverlay;
    window.toggleSeries = toggleSeries;
    window.shiftChartWindow = shiftChartWindow;
    window.chartGoNow = chartGoNow;
    window.toggleTableView = toggleTableView;
    window.copyChartTable = copyChartTable;
    window.clearChartPin = clearChartPin;
    _initChartInteraction();
    _hookReady();   // draws again in the chosen language once the catalogs are loaded (nothing to do in English)
  }

  window.CAChartV2 = {
    init: init,
    load: loadChart,
    setStatus: function (s) { _lastStatus = s; },
    data: function () { return _lastChartData; },
    redraw: function () { if (_lastChartData) drawChart(_lastChartData); },
    loadTimeline: loadTimeline,
    timeline: function () { return _timeline; },
    mountPlan: mountPlan,
    renderPlanList: renderPlanList,
  };
})();
